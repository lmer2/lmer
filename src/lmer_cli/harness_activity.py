"""What a session's harness is doing right now, normalised.

Each harness integration reports its own signal: Claude's hooks and pi's extension
write the activity file named by :data:`ACTIVITY_FILE_ENV`, and Codex's thread
status comes from its app-server adapter
(:meth:`lmer_cli.codex_delivery.CodexDelivery.activity_observation`). The
supervisor turns whichever applies into one value, ``work`` on ``/healthz``,
which the platform carries to every surface. Contract, file format and bounds:
``docs/SESSION-ACTIVITY.md``.

Two rules keep the value honest. A harness-written ``working`` has no closing
event the supervisor can rely on (an Esc interrupt fires no Claude ``Stop``; a
crashed writer writes nothing), so it stands only while the supervisor's own
output clock says the terminal has drawn something within :data:`STALE_ENV`
seconds. Expiry is judged from the supervisor's own record of output gaps, not
from when somebody asked: the first quiet stretch longer than the bound after
the harness last wrote expires the claim, and dates it, even if nobody read
``/healthz`` during it, and only a new write from the harness revives it. And a
new state is reported only once it has held for :data:`DEBOUNCE_ENV` seconds, so
a blip neither flips the indicator nor restarts its timer.

Each ``working`` or ``waiting`` value carries ``valid_for``: how many seconds it
may still be shown without a newer reading, so that a page holding it across
missed polls never shows it past the bound this module would have applied.

Every time here is ``CLOCK_MONOTONIC``: the writers run in the same container,
so their clock is this one, and an NTP step cannot age a reading.
"""

from __future__ import annotations

import json
import logging
import math
import os
import stat
import tempfile
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Mapping, Optional, Sequence

from .codex_delivery import STATUS_FRESH_SECONDS

logger = logging.getLogger(__name__)

#: Where a file-reporting integration writes, set by the supervisor for its child.
ACTIVITY_FILE_ENV = "LMER_ACTIVITY_FILE"
ACTIVITY_FILENAME = "activity.json"

STALE_ENV = "LMER_ACTIVITY_STALE_SECONDS"
DEFAULT_STALE_SECONDS = 60.0
DEBOUNCE_ENV = "LMER_ACTIVITY_DEBOUNCE_SECONDS"
DEFAULT_DEBOUNCE_SECONDS = 5.0

SCHEMA_VERSION = 1
#: The longest elapsed time the platform passes on; beyond it the number is dropped.
MAX_SECONDS = 30 * 24 * 3600
MAX_FILE_BYTES = 16 * 1024
MAX_NAME_CHARS = 32

WORKING, WAITING, IDLE, UNKNOWN = "working", "waiting", "idle", "unknown"
STATES = (WORKING, WAITING, IDLE, UNKNOWN)
#: The states a harness may claim; ``unknown`` is only ever concluded here.
CLAIMS = (WORKING, WAITING, IDLE)
WAITING_ON = ("approval", "input")

NOT_REPORTED = "not-reported"
UNREADABLE = "unreadable"
UNCONFIRMED = "unconfirmed"
STALE = "stale"
HARNESS_ERROR = "harness-error"
REASONS = (NOT_REPORTED, UNREADABLE, UNCONFIRMED, STALE, HARNESS_ERROR)

#: How far ahead of the reader's clock a harness-written ``since`` may be before it
#: is refused: the writer read the same clock a moment earlier.
FUTURE_SLACK_SECONDS = 1.0

CODEX_SOURCE = "codex-app-server"
CODEX_STALE_SECONDS = STATUS_FRESH_SECONDS
#: How many long output gaps the supervisor keeps (``OutputBuffer.long_gaps``).
LONG_GAP_HISTORY = 64


def seconds_setting(name: str, default: float, environ: Optional[Mapping] = None) -> float:
    """A non-negative number of seconds from the environment, else *default*."""
    raw = ((os.environ if environ is None else environ).get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value < 0:
        logger.warning("%s=%r is not a non-negative number of seconds; using %s", name, raw, default)
        return default
    return value


@dataclass(frozen=True)
class Reading:
    """One normalised state. ``since`` is when it began, on the monotonic clock.

    ``expires`` is when an unexpired file-written ``working`` claim will expire if
    the terminal draws nothing more; it is not part of the state.
    """

    state: str
    since: Optional[float] = None
    waiting_on: Optional[str] = None
    source: Optional[str] = None
    reason: Optional[str] = None
    expires: Optional[float] = None

    @property
    def key(self) -> tuple:
        return (self.state, self.waiting_on, self.reason)


def unknown(reason: str, *, source: Optional[str] = None, since: Optional[float] = None) -> Reading:
    return Reading(UNKNOWN, since=since, source=source, reason=reason)


def _name(value) -> Optional[str]:
    if isinstance(value, str) and value.strip():
        return value.strip()[:MAX_NAME_CHARS]
    return None


def _number(value) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        value = float(value)
    except OverflowError:  # a JSON integer past float range
        return None
    return value if math.isfinite(value) else None


class _Unreadable(Exception):
    pass


def read_file(path: Path) -> Optional[dict]:
    """The activity document at *path*, ``None`` when there is none.

    Raises :class:`_Unreadable` for anything present that cannot be used. Opened
    descriptor-first and regular files only: the file is written by the harness,
    and a FIFO or symlink there must not stall or redirect ``/healthz``.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _Unreadable(str(exc)) from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise _Unreadable("not a regular file")
        raw = os.read(fd, MAX_FILE_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > MAX_FILE_BYTES:
        raise _Unreadable("oversized")
    try:
        document = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise _Unreadable("not JSON") from exc
    if not isinstance(document, dict):
        raise _Unreadable("not an object")
    return document


def file_reading(
    document: Optional[dict],
    *,
    idle_seconds: Optional[float],
    stale_after: float,
    now: float,
    long_gaps: Sequence[tuple] = (),
) -> Reading:
    """Normalise a harness-written document, ageing ``working`` against the output clock.

    *idle_seconds* is the quiet stretch still running; *long_gaps* are the
    finished ones longer than *stale_after*, as ``(start, end)``, oldest first
    (:meth:`lmer_cli.supervisor.OutputBuffer.long_gaps`). A ``working`` claim
    has expired once the terminal has been quiet for longer than *stale_after*
    counted from the later of a gap's start and the harness's last write
    (``updated``): the write is itself a sign of life, and a hook that fires
    before a long-idle TUI's first redraw must not inherit the idle. The claim
    expired in the *first* gap that qualifies, and is dated from it: a later gap
    says nothing about when it ended. Neither answer depends on when somebody
    asked. A full history (:data:`LONG_GAP_HISTORY`) whose oldest gap began
    after the write may have lost the first one, and dates it from the write.

    ``waiting`` is not aged: a dialog is a still screen, and the operator most
    needs to see it.
    """
    if document is None:
        return unknown(NOT_REPORTED)
    source = _name(document.get("source")) or _name(document.get("harness"))
    schema = document.get("schema")
    state = document.get("state")
    since = _number(document.get("since"))
    if (not isinstance(schema, int) or isinstance(schema, bool) or not 1 <= schema <= SCHEMA_VERSION
            or state not in CLAIMS or since is None or since > now + FUTURE_SLACK_SECONDS):
        return unknown(UNREADABLE, source=source)
    waiting_on = document.get("waiting_on") if state == WAITING else None
    if waiting_on not in WAITING_ON:
        waiting_on = None
    if state == WORKING:
        if idle_seconds is None:
            return unknown(UNCONFIRMED, source=source, since=now)
        updated = _number(document.get("updated"))
        if updated is None or updated < since or updated > now + FUTURE_SLACK_SECONDS:
            updated = since
        written = min(updated, now)
        if len(long_gaps) >= LONG_GAP_HISTORY and long_gaps[0][0] > written:
            # The history overflowed since the write, so its first long gap may be
            # gone. The kept ones prove it expired; date it the earliest it could.
            return unknown(UNCONFIRMED, source=source, since=written + stale_after)
        for start, end in (*long_gaps, (now - idle_seconds, now)):
            quiet_from = max(start, written)
            if end - quiet_from > stale_after:
                return unknown(UNCONFIRMED, source=source, since=quiet_from + stale_after)
        expires = max(now - idle_seconds, written) + stale_after
        return Reading(state, since=min(since, now), source=source, expires=expires)
    return Reading(state, since=min(since, now), waiting_on=waiting_on, source=source)


def codex_reading(observation: Optional[dict], *, now: float) -> Reading:
    """Normalise the Codex adapter's last thread-status observation.

    Staleness is dated from the last *successful* observation: a failed attempt
    says nothing new about the thread, and dating from it would push the verdict
    forward on every retry. Within :data:`CODEX_STALE_SECONDS` of that success
    the status it saw stands, failed retries or not.
    """
    if observation is None:
        return unknown(NOT_REPORTED, source=CODEX_SOURCE)
    observed = _number(observation.get("observed"))
    since = _number(observation.get("since"))
    if observed is None or since is None:
        return unknown(UNREADABLE, source=CODEX_SOURCE)
    if now - observed > CODEX_STALE_SECONDS:
        return unknown(STALE, source=CODEX_SOURCE, since=observed + CODEX_STALE_SECONDS)
    return _codex_status(observation.get("type"), observation.get("flags") or (), since)


def _codex_status(kind, flags, since: float) -> Reading:
    if kind == "active":
        if "waitingOnApproval" in flags:
            return Reading(WAITING, since=since, waiting_on="approval", source=CODEX_SOURCE)
        if "waitingOnUserInput" in flags:
            return Reading(WAITING, since=since, waiting_on="input", source=CODEX_SOURCE)
        return Reading(WORKING, since=since, source=CODEX_SOURCE)
    if kind == "idle":
        return Reading(IDLE, since=since, source=CODEX_SOURCE)
    if kind == "systemError":
        return unknown(HARNESS_ERROR, source=CODEX_SOURCE, since=since)
    return unknown(NOT_REPORTED, source=CODEX_SOURCE, since=since)


def codex_last_seen(observation: Optional[dict], key: tuple) -> float:
    """When the adapter last saw the thread in a status that reads as *key*, else ``-inf``.

    From the observation's ``seen`` history as well as its current status, so a
    state the debounce still shows is aged from the last observation that
    reported it, however much later the next one came.
    """
    if observation is None:
        return -math.inf
    entries = ((observation.get("type"), observation.get("flags"), observation.get("observed")),
               *(observation.get("seen") or ()))
    latest = -math.inf
    for entry in entries:
        if not isinstance(entry, (tuple, list)) or len(entry) != 3:
            continue
        kind, flags, observed = entry
        observed = _number(observed)
        if observed is not None and _codex_status(kind, flags or (), observed).key == key:
            latest = max(latest, observed)
    return latest


class Debouncer:
    """Report a new state only once it has held for *hold* seconds.

    "Held" is measured from the raw state's own ``since``, so a change is judged
    by when it happened rather than by when somebody asked, and a blip that came
    and went between two reads never shows. A candidate dated from before
    the shown state was adopted cannot have held since then (the raw state at
    that moment was the shown one), so it reappeared later: it is timed from
    when it was first read, and that time is forgotten as soon as it is gone.
    Without that, a return to an old document (``working`` after a stretch of
    unreadable reads, say) would pass the hold at once on its old ``since``,
    and flip straight back on the next unreadable read.

    A newer ``since`` for the state already shown is the harness starting a new
    period (a prompt after an interrupted turn, a Codex thread seen again after
    an outage), and the shown value takes it, so the timer restarts. The
    exception is a blip: when a different state the harness claimed was held
    back since the last read of the shown one, the newer ``since`` is that
    blip's aftermath and the timer carries on. A held-back ``unknown`` is not a
    blip: it is this module's own conclusion that the old claim lapsed. A blip
    nobody read leaves nothing to tell it from a new period, so the timer takes
    the newer start then too.

    An ``unknown`` with no date (not reported, unreadable) is shown at once:
    there is nothing to measure, and showing unknown is the safe direction.
    """

    def __init__(self, hold: float):
        self.hold = hold
        self._shown: Optional[Reading] = None
        self._changed: float = -math.inf
        # The newest ``since`` of the shown state's raw readings, absorbed or taken.
        self._period: Optional[float] = None
        self._pending: Optional[tuple] = None   # (key, first read at) of a held-back candidate
        self._blip = False

    def _take(self, raw: Reading, now: float) -> Reading:
        self._shown, self._changed, self._period = raw, now, raw.since
        self._pending, self._blip = None, False
        return raw

    def apply(self, raw: Reading, now: float) -> Reading:
        shown = self._shown
        if shown is None or self.hold <= 0:
            return self._take(raw, now)
        if raw.key == shown.key:
            if raw.since is not None and (self._period is None or raw.since > self._period):
                if not self._blip:
                    shown = replace(shown, since=raw.since)
                self._period = raw.since
            if raw.source != shown.source:
                shown = replace(shown, source=raw.source)
            self._shown, self._pending, self._blip = shown, None, False
            return shown
        if raw.since is None:
            return self._take(raw, now)
        if self._pending is None or self._pending[0] != raw.key:
            self._pending = (raw.key, now)
        start = raw.since if raw.since >= self._changed else self._pending[1]
        if now - start >= self.hold:
            return self._take(raw, now)
        if raw.state != UNKNOWN:
            self._blip = True
        return shown


def to_wire(reading: Reading, now: float, valid_until: Optional[float] = None) -> dict:
    """The ``work`` value. ``valid_for`` rounds down, so it never extends the bound."""
    seconds = valid_for = None
    if reading.state != UNKNOWN and reading.since is not None:
        seconds = round(max(0.0, now - reading.since), 1)
    if reading.state in (WORKING, WAITING) and valid_until is not None and math.isfinite(valid_until):
        valid_for = math.floor(max(0.0, valid_until - now) * 10) / 10
    return {
        "state": reading.state,
        "waiting_on": reading.waiting_on,
        "seconds": seconds,
        "source": reading.source,
        "reason": reading.reason,
        "valid_for": valid_for,
    }


class ActivityReporter:
    """The supervisor's ``work`` value for one session."""

    def __init__(
        self,
        *,
        file_path: Optional[Path] = None,
        codex=None,
        stale_after: Optional[float] = None,
        debounce: Optional[float] = None,
        clock: Callable[[], float] = time.monotonic,
        long_gaps: Optional[Callable[[], Sequence[tuple]]] = None,
    ):
        self.file_path = file_path
        self.codex = codex
        self.long_gaps = long_gaps
        self.stale_after = seconds_setting(STALE_ENV, DEFAULT_STALE_SECONDS) if stale_after is None else stale_after
        hold = seconds_setting(DEBOUNCE_ENV, DEFAULT_DEBOUNCE_SECONDS) if debounce is None else debounce
        self._debouncer = Debouncer(hold)
        self._clock = clock
        self._lock = threading.Lock()
        self._warned = False

    def _raw(self, idle_seconds: Optional[float], now: float) -> tuple:
        """The undebounced reading, and the Codex observation it came from (``None`` if not Codex)."""
        if self.codex is not None:
            observation = self.codex.activity_observation()
            return codex_reading(observation, now=now), observation
        return self._file_raw(idle_seconds, now), None

    def _file_raw(self, idle_seconds: Optional[float], now: float) -> Reading:
        if self.file_path is None:
            return unknown(NOT_REPORTED)
        try:
            document = read_file(self.file_path)
        except _Unreadable as exc:
            self._warn(f"activity file {self.file_path} unreadable: {exc}")
            return unknown(UNREADABLE)
        long_gaps = self.long_gaps() if self.long_gaps is not None else ()
        return file_reading(document, idle_seconds=idle_seconds, stale_after=self.stale_after,
                            now=now, long_gaps=long_gaps)

    def _warn(self, text: str) -> None:
        if not self._warned:
            self._warned = True
            logger.warning("%s", text)

    def _valid_until(self, shown: Reading, raw: Reading, codex_age: Optional[float], now: float):
        """The last moment *shown* could still be served if nothing new arrived, or ``None``.

        Only the staleness bounds count. A state the debounce is holding back is
        not one: it would end the shown value within the hold, and a page told so
        would blank the chip between "Working" and the "Idle" its next poll brings.
        ``None`` for a file-written ``waiting``, which is not aged.
        """
        hold = self._debouncer.hold
        if codex_age is not None:
            return now - codex_age + CODEX_STALE_SECONDS + hold if math.isfinite(codex_age) else now
        if shown.state != WORKING:
            return None
        if raw.reason == UNCONFIRMED and raw.since is not None:
            return raw.since + hold
        if raw.state == WORKING and raw.expires is not None:
            return raw.expires + hold
        return None

    def waiting_on_now(self, idle_seconds: Optional[float]) -> Optional[str]:
        """What the harness waits on right now, undebounced, or ``None`` if not waiting.

        For send-now (docs/SEND-NOW.md), which must not press a key into a dialog
        opened a moment ago. A report that cannot be read counts as waiting; one
        the harness never wrote (``not-reported``) does not, so a harness without
        activity reporting has no dialog guard (docs/SEND-NOW.md).
        """
        with self._lock:
            try:
                raw, _ = self._raw(idle_seconds, self._clock())
            except Exception as exc:
                self._warn(f"activity report failed: {exc!r}")
                return "an unreadable activity report"
        if raw.state == UNKNOWN and raw.reason == UNREADABLE:
            return "an unreadable activity report"
        if raw.state != WAITING:
            return None
        return raw.waiting_on or "a prompt"

    def report(self, idle_seconds: Optional[float]) -> dict:
        with self._lock:
            now = self._clock()
            try:
                raw, observation = self._raw(idle_seconds, now)
                shown = self._debouncer.apply(raw, now)
                # Aged from the last observation that saw the shown state: a newer
                # one that saw something else must not give it a new budget.
                codex_age = None if self.codex is None else now - codex_last_seen(observation, shown.key)
            except Exception as exc:  # /healthz is a liveness probe; this is a decoration on it
                self._warn(f"activity report failed: {exc!r}")
                return to_wire(unknown(UNREADABLE), now)
            # The debounce may hold a reading, never past both bounds together.
            hold = self._debouncer.hold
            if codex_age is not None:
                if shown.state in (WORKING, WAITING) and codex_age > CODEX_STALE_SECONDS + hold:
                    shown = unknown(STALE, source=CODEX_SOURCE)
            elif (shown.state == WORKING and raw.reason == UNCONFIRMED
                    and (raw.since is None or now - raw.since > hold)):
                shown = unknown(UNCONFIRMED, source=shown.source)
            return to_wire(shown, now, self._valid_until(shown, raw, codex_age, now))


def prepare_activity_file() -> Optional[Path]:
    """A fresh private directory for the child's activity file, or ``None``."""
    try:
        directory = Path(tempfile.mkdtemp(prefix="lmer-activity-"))
    except OSError as exc:
        logger.warning("could not create an activity directory: %s", exc)
        return None
    return directory / ACTIVITY_FILENAME
