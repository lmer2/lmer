"""Send-now: deliver a queued message at once, only when the screen says one is queued.

A message typed into a busy harness waits in its queue. Some harnesses have a key
that delivers it now (issue #783). The supervisor presses that key only while the
harness's own "queued" hint is on screen, judged from :class:`ScreenModel`, a
terminal emulator fed with the session's output. Behaviour per harness, the hint
table and the cost: ``docs/SEND-NOW.md``.
"""

from __future__ import annotations

import logging
import queue
import re
import threading
import time
from typing import Callable, Optional

# An image whose venv predates the pyte pin keeps its supervisor running, with
# every screen question answered "unknown".
try:
    import pyte
except ImportError:
    pyte = None

from .harness import SEND_NOW_KEY, SEND_NOW_REFUSE, SEND_NOW_SUBMIT, SendNowProfile, send_now_profile

logger = logging.getLogger(__name__)

#: Bottom rows the composer's closing rule is looked for in.
MARKER_ROWS = 8
#: Claude's composer rules are this across the whole width (its dialogs use ``╌``).
RULE_CHAR = "─"
#: Output chunks (4 KiB each from the PTY loop) the screen may fall behind by.
FEED_QUEUE_CHUNKS = 256
#: Bytes parsed per hold of the screen lock, so a check is never stuck behind a burst.
FEED_SLICE_BYTES = 16 * 1024
#: How long a check waits for the parser to catch up with what was output.
SETTLE_SECONDS = 1.0
LOCKED_SETTLE_SECONDS = 0.2
SUBMIT_SETTLE_SECONDS = 0.1
QUEUED_WATCH_SECONDS = 10.0
RELEASE_WATCH_SECONDS = 5.0
WATCH_INTERVAL_SECONDS = 0.25

REFUSED_CODE = "send_now_refused"
SCREEN_UNKNOWN = "screen state unknown: lmer cannot see whether a message is queued"
COMPOSER_BUSY = ("the queued line is showing, but the composer is not showing the queued placeholder "
                 "(text typed at the terminal, or a dialog up), so the key could act on something else")
#: Sequences after which the screen is whole again: a clear, the alternate
#: screen, a full reset. Only these end the unknown state an overflow causes.
_REDRAW_MARKERS = (b"\x1b[2J", b"\x1b[?1049h", b"\x1bc")
_RESIZE = object()
_STOP = object()


def _new_screen(rows: int, cols: int):
    if pyte is None:
        # New code on a venv older than the pin: send-now refuses as "unknown".
        logger.warning("send_now_screen_unavailable: pyte is not installed; send-now will refuse")
        return None, None
    screen = pyte.Screen(max(cols, 1), max(rows, 1))
    return screen, pyte.ByteStream(screen)


class ScreenModel:
    """What the session's terminal shows right now, fed from its output.

    :meth:`feed` never blocks: it is called from the PTY forwarding loop. Bytes
    are parsed on a thread of their own. If parsing falls more than
    :data:`FEED_QUEUE_CHUNKS` behind, the screen is marked unknown rather than
    wrong until the harness redraws it whole, in output sent after the drop.
    That may never come: Claude Code clears its screen only at start and on
    some resizes, so a session can stay unknown (``/healthz`` ``queued: null``).
    """

    def __init__(self, rows: int = 24, cols: int = 80, *, queue_chunks: int = FEED_QUEUE_CHUNKS,
                 start: bool = True):
        self._screen, self._stream = _new_screen(rows, cols)
        self._screen_lock = threading.Lock()
        self._count = threading.Condition()
        self._queue: "queue.Queue" = queue.Queue(maxsize=queue_chunks)
        self._fed = 0
        self._parsed = 0
        self._unknown = False
        self._drops = 0
        self._size = (max(rows, 1), max(cols, 1))
        self._thread: Optional[threading.Thread] = None
        if start and self.available:
            self._thread = threading.Thread(target=self._run, name="lmer-supervisor-screen", daemon=True)
            self._thread.start()

    @property
    def available(self) -> bool:
        return self._screen is not None

    def feed(self, data: bytes) -> None:
        if not self.available or not data:
            return
        self._enqueue(bytes(data))

    def resize(self, rows: int, cols: int) -> None:
        if self.available:
            with self._count:
                self._size = (max(rows, 1), max(cols, 1))
            self._enqueue(_RESIZE)

    def close(self) -> None:
        if self._thread is not None:
            # Blocking put: the worker drains the queue, so the sentinel always lands.
            self._queue.put((-1, _STOP))
            self._thread.join(timeout=2.0)

    def _enqueue(self, item) -> None:
        with self._count:
            try:
                # Stamped with the drops so far: only a redraw sent after the
                # last drop can make the screen whole again.
                self._queue.put_nowait((self._drops, item))
            except queue.Full:
                if not self._unknown:
                    logger.warning("send_now_screen_overflow: screen state unknown until the next full redraw")
                self._unknown = True
                self._drops += 1
                return
            self._fed += 1

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item[1] is _STOP:
                return
            try:
                self._apply(item)
            except Exception:
                logger.exception("send_now_screen_parse_failed")
                with self._count:
                    self._unknown = True
            with self._count:
                self._parsed += 1
                self._count.notify_all()

    def _apply(self, stamped) -> None:
        drops, data = stamped
        with self._count:
            unknown = self._unknown
            current = drops == self._drops
            rows, cols = self._size
        if data is _RESIZE:
            with self._screen_lock:
                self._screen.resize(rows, cols)
            return
        if unknown:
            start = min((i for i in (data.find(m) for m in _REDRAW_MARKERS) if i >= 0), default=-1)
            if start < 0 or not current:
                return
            with self._screen_lock:
                self._screen.resize(rows, cols)
                self._screen.reset()
                # A dropped chunk may have cut an escape sequence the old parser is inside.
                self._stream = pyte.ByteStream(self._screen)
            with self._count:
                if drops != self._drops:
                    return
                self._unknown = False
            data = data[start:]
        for offset in range(0, len(data), FEED_SLICE_BYTES):
            with self._screen_lock:
                self._stream.feed(data[offset:offset + FEED_SLICE_BYTES])

    def _settled(self, timeout: float) -> bool:
        """Whether everything fed so far has been parsed, waiting up to *timeout*."""
        deadline = time.monotonic() + timeout
        with self._count:
            target = self._fed
            while self._parsed < target:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._count.wait(remaining)
            return not self._unknown

    def snapshot(self, settle: float = SETTLE_SECONDS) -> Optional[list]:
        """Every row of the screen, or ``None`` when what it shows cannot be known."""
        if not self.available or not self._settled(settle):
            return None
        with self._screen_lock:
            return list(self._screen.display)


def _row(line: str) -> str:
    # Claude draws a no-break space after its composer prompt. Only the right is
    # trimmed: where a row starts is part of what the frame looks like.
    return line.replace("\xa0", " ").rstrip()


def _is_rule(line: str) -> bool:
    """A row of ``─`` across the full width from column 0, as Claude's composer rules are.

    Indented rules (a dialog's command box, a line typed in the composer) are not.
    """
    return bool(line) and line == RULE_CHAR * len(line)


def _frame_bottom(lines: list) -> Optional[int]:
    """The index of the lower of the bottom-most pair of full-width rules near
    the screen's foot, with one row between them; ``None`` when there is no such frame."""
    first = max(0, len(lines) - MARKER_ROWS)
    for index in range(len(lines) - 1, first - 1, -1):
        if _is_rule(lines[index]):
            if index >= 2 and _is_rule(lines[index - 2]) and not _is_rule(lines[index - 1]):
                return index
            return None
    return None


def _composer_row(lines: list) -> Optional[str]:
    """The row inside the composer frame (:func:`_frame_bottom`), or ``None``.

    The row is returned as it starts at column 0, so an indented row (a
    dialog's, or composer continuation text) never equals the marker.
    """
    bottom = _frame_bottom(lines)
    return None if bottom is None else _row(lines[bottom - 1])


def background_shells(profile: SendNowProfile, lines: Optional[list]) -> Optional[int]:
    """How many shells the harness's footer says run in the background; ``None`` when unknown.

    Read from the rows below the composer frame, where transcript text does not
    reach, as one `` · ``-separated part matching ``profile.shells_segment``
    (Claude: ``⏸ manual mode on · 1 shell · ↓ to manage``). ``0`` when the frame
    is there and no part counts shells; ``None`` with no pattern, no screen, or
    no frame (a dialog in its place).
    """
    if not profile.shells_segment or lines is None:
        return None
    bottom = _frame_bottom(lines)
    if bottom is None:
        return None
    for line in lines[bottom + 1:]:
        for part in _row(line).split(" · "):
            match = re.fullmatch(profile.shells_segment, part.strip())
            if match:
                return int(match.group(1))
    return 0


def shells_now(profile: SendNowProfile, screen: Optional[ScreenModel],
               settle: float = SETTLE_SECONDS) -> Optional[int]:
    """:func:`background_shells` on the screen now; ``None`` when it cannot be read."""
    if not profile.shells_segment or screen is None:
        return None
    return background_shells(profile, screen.snapshot(settle))


def hint_shown(profile: SendNowProfile, lines: list) -> bool:
    """A row is the harness's queued line, ignoring its indent.

    Output can draw the same row (``echo`` the text and Claude shows it as a
    tool result), so this alone never means queued; see :func:`is_queued`.
    """
    return bool(profile.queued_hint) and any(_row(line).strip() == profile.queued_hint for line in lines)


def observed_queued(profile: SendNowProfile, lines: list) -> bool:
    """Whether a message is queued, as an observation (status, the watch, notes).

    The queued row is shown and the composer is not an empty prompt: it shows
    the placeholder, holds typed text, or is replaced by a dialog. An echoed
    queued row above an empty composer is not a queue. Pressing needs more:
    :func:`is_queued`.
    """
    if not hint_shown(profile, lines):
        return False
    return not profile.empty_composer or _composer_row(lines) != profile.empty_composer


def is_queued(profile: SendNowProfile, lines: list) -> bool:
    """The press guard: the queued line is shown, and the composer row is the queued placeholder.

    The composer row is the guard: it is the frame Claude draws at the foot of
    the screen, matched from column 0 between full-width rules, which a quote in
    the transcript, a dialog or composer text does not form.
    """
    if not hint_shown(profile, lines):
        return False
    return not profile.queued_marker or _composer_row(lines) == profile.queued_marker


def _footer_offers(lines: list, hint: str) -> bool:
    """*hint* ends the last non-blank row, the harness's footer."""
    for line in reversed(lines):
        if line.strip():
            return bool(hint) and line.rstrip().endswith(hint)
    return False


def queued_now(profile: SendNowProfile, screen: ScreenModel,
               settle: float = SETTLE_SECONDS) -> Optional[bool]:
    """Whether the screen shows a message queued (:func:`observed_queued`); ``None`` when unknown."""
    if not profile.queued_hint:
        return None
    lines = screen.snapshot(settle)
    return None if lines is None else observed_queued(profile, lines)


def wait_queued(profile: SendNowProfile, screen: ScreenModel, *, present: bool, timeout: float,
                interval: float = WATCH_INTERVAL_SECONDS) -> Optional[bool]:
    """Whether the screen came to show *present* within *timeout*.

    ``None`` when the last reading before the deadline could not be made: what
    the screen shows then is not known, whatever earlier readings said.
    """
    deadline = time.monotonic() + timeout
    while True:
        reading = queued_now(profile, screen, settle=interval)
        if reading is present:
            return True
        if time.monotonic() >= deadline:
            return None if reading is None else False
        time.sleep(interval)


def refusal(reason: str) -> dict:
    return {"pressed": False, "code": REFUSED_CODE, "reason": reason}


def check(profile: SendNowProfile, screen: ScreenModel, waiting_on: Callable[[], Optional[str]],
          settle: float = SETTLE_SECONDS) -> Optional[str]:
    """``None`` when the key may be pressed for a queued message now, else why not.

    The activity is read after the screen, so neither is older than the other
    by the settle.
    """
    if profile.mode != SEND_NOW_KEY:
        return profile.reason
    lines = screen.snapshot(settle)
    waiting = waiting_on()
    if waiting:
        return f"the harness is waiting on {waiting}: a dialog or question is up"
    if lines is None:
        return SCREEN_UNKNOWN
    if is_queued(profile, lines):
        return None
    # profile.reason only when nothing is queued: the turn took the message.
    return COMPOSER_BUSY if observed_queued(profile, lines) else profile.reason


def press(
    profile: SendNowProfile,
    screen: ScreenModel,
    *,
    write_lock,
    write: Callable[[bytes], int],
    waiting_on: Callable[[], Optional[str]],
    release_timeout: float = RELEASE_WATCH_SECONDS,
) -> dict:
    """Press *profile*'s key if the screen shows a queued message, then watch it go.

    The check and the key are one step under the PTY write lock, so nothing typed
    in between can change what the key acts on. The parser is let catch up
    first, so the lock is not held while it does.
    """
    if profile.mode == SEND_NOW_KEY:
        queued_now(profile, screen)
    with write_lock:
        reason = check(profile, screen, waiting_on, settle=LOCKED_SETTLE_SECONDS)
        if reason is not None:
            return refusal(reason)
        write(profile.key)
    # None: the screen could not be read afterwards, so neither is known.
    released = wait_queued(profile, screen, present=False, timeout=release_timeout)
    # Claude moves a running foreground shell to the background, and its turn may
    # then end while the shell still runs (docs/SEND-NOW.md).
    return {"pressed": True, "released": released, "background_shells": shells_now(profile, screen)}


def submit_key(profile: SendNowProfile, screen: Optional[ScreenModel]) -> tuple[Optional[bytes], bool]:
    """``(key, footer_read)``: the key to submit a ``--now`` message with, ``None`` for Enter.

    ``footer_read`` is false when the screen could not be read, so a note never
    claims what the footer showed when nobody saw it.
    """
    if profile.mode != SEND_NOW_SUBMIT or screen is None:
        return None, False
    # Called under the PTY write lock after the text is typed, just before the
    # terminator, so a short settle. agy's hint is not probed live.
    lines = screen.snapshot(settle=SUBMIT_SETTLE_SECONDS)
    if lines is None:
        return None, False
    return (profile.key if _footer_offers(lines, profile.submit_hint) else None), True


def shells_text(harness: str, shells: Optional[int]) -> str:
    """What a note adds when shells run in the background after a press; ``""`` when none or unknown."""
    if not shells:
        return ""
    count = "1 shell" if shells == 1 else f"{shells} shells"
    return (f" {harness} shows {count} running in the background (a running command is moved "
            "there, not stopped): its turn can end while it runs, so the session is not finished "
            "while activity.background_shells is above 0.")


def queued_text(message_id: str, harness: str, session: Optional[str]) -> str:
    verb = f"lmer-ctl send-now {session}" if session else "lmer-ctl send-now on this session"
    return (
        f"Your message {message_id} is queued in {harness} behind the running turn. "
        f"{verb} delivers it now."
    )


class AfterSubmit:
    """What follows a relayed message being typed in: the ``--now`` press, or the queued note.

    Runs on a thread of its own so neither the poster's request nor the relay
    lock waits on the watch. *post_note* appends one bus note; it is keyed on
    the message id, so a message gets at most one. Its last argument says
    whether the message was the assistant's: only those notes go to its feed.
    """

    def __init__(
        self,
        harness: str,
        session: Optional[str],
        screen: Optional[ScreenModel],
        *,
        write_lock,
        write: Callable[[bytes], int],
        waiting_on: Callable[[], Optional[str]],
        post_note: Callable[[str, str, dict], None],
        queued_timeout: float = QUEUED_WATCH_SECONDS,
        release_timeout: float = RELEASE_WATCH_SECONDS,
    ):
        self.harness = harness
        self.session = session
        self.screen = screen
        self.profile = send_now_profile(harness)
        self._write_lock = write_lock
        self._write = write
        self._waiting_on = waiting_on
        self._post_note = post_note
        self.queued_timeout = queued_timeout
        self.release_timeout = release_timeout

    def submitted(self, message_id: str, *, now: bool, from_assistant: bool,
                  submit_key_used: Optional[bytes] = None,
                  footer_read: bool = False) -> Optional[threading.Thread]:
        if not (now or from_assistant):
            return None
        thread = threading.Thread(
            target=self._watch, args=(message_id, now, submit_key_used, from_assistant, footer_read),
            name="lmer-supervisor-send-now", daemon=True,
        )
        thread.start()
        return thread

    def _note(self, message_id: str, text: str, outcome: dict, for_assistant: bool) -> None:
        try:
            self._post_note(message_id, text, outcome, for_assistant)
        except Exception:
            logger.exception("send_now_note_failed id=%s", message_id)

    def _watch(self, message_id: str, now: bool, submit_key_used: Optional[bytes],
               from_assistant: bool = False, footer_read: bool = False) -> None:
        def note(text: str, outcome: dict) -> None:
            self._note(message_id, text, outcome, from_assistant)

        profile = self.profile
        if now and profile.mode == SEND_NOW_REFUSE:
            note(f"Did not send {message_id} now: {profile.reason}.",
                 {"pressed": False, "reason": profile.reason})
            return
        if now and profile.mode == SEND_NOW_SUBMIT:
            if submit_key_used:
                text = (f"Sent {message_id} with {self.harness}'s send-immediately key: its "
                        "footer was offering it (not verified live).")
            elif footer_read:
                text = (f"Sent {message_id} with Enter: {self.harness} was not showing its "
                        "send-immediately hint (not verified live).")
            else:
                text = (f"Sent {message_id} with Enter: lmer got no reading of {self.harness}'s screen, "
                        "so it could not use the send-immediately key.")
            note(text, {"pressed": bool(submit_key_used)})
            return
        if not profile.queued_hint:
            return
        queued = wait_queued(profile, self.screen, present=True, timeout=self.queued_timeout)
        if not now:
            if queued:
                note(queued_text(message_id, self.harness, self.session),
                     {"queued_in_harness": True})
            return
        if queued is None:
            note(f"Did not send {message_id} now: {SCREEN_UNKNOWN}.",
                 {"pressed": False, "code": REFUSED_CODE, "reason": SCREEN_UNKNOWN})
            return
        if not queued:
            note(f"{message_id} was not queued: {self.harness} took it at once.",
                 {"pressed": False, "reason": "not queued: the harness took it at once"})
            return
        try:
            outcome = press(profile, self.screen, write_lock=self._write_lock, write=self._write,
                            waiting_on=self._waiting_on, release_timeout=self.release_timeout)
        except OSError as exc:
            note(f"Did not send {message_id} now: the key could not be written ({exc}).",
                 {"pressed": False, "reason": f"write failed: {exc}"})
            return
        if not outcome["pressed"] and outcome["reason"] == profile.reason:
            # The queued line itself was gone under the lock: the turn ended and took it.
            note(f"{message_id} was taken by {self.harness} before the key was needed.",
                 {"pressed": False, "reason": "not queued: the harness took it before the key was needed"})
            return
        if outcome["pressed"]:
            text = f"Sent {message_id} now: {self.harness} showed it queued, and lmer pressed its send-now key."
            if outcome["released"] is None:
                text += " lmer could not read the screen afterwards."
            elif not outcome["released"]:
                text += " The queued line was still showing afterwards."
            text += shells_text(self.harness, outcome.get("background_shells"))
        else:
            text = f"Your message {message_id} is queued in {self.harness}; send-now was refused: {outcome['reason']}."
        note(text, {"queued_in_harness": True, **outcome})
