"""One ``conversations.replies`` budget per Slack bot token, shared host-wide (#687).

Slack limits each method per app and workspace, so every process holding the
bot token spends one allowance. The record is a file under the Slack registry
directory, so the daemon, its connectors and a host ``lmer`` draw on the same
one. See docs/COMMS.md, "The conversations.replies budget".
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import logging
import math
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Mapping, Optional

from slack_chat.registry import _registry_dir

logger = logging.getLogger(__name__)

BUDGET_ENV = "LMER_SLACK_REPLIES_BUDGET"
RESERVE_ENV = "LMER_SLACK_REPLIES_RESERVE"
DEFAULT_BUDGET = 40
DEFAULT_RESERVE = 10
MAX_BUDGET = 1000
BUDGETED_METHODS = frozenset({"conversations.replies"})

#: A caller a person or a launch is waiting on: thread reads, the held-thread
#: check, connect, recovery. It may spend the whole budget.
FOREGROUND = "foreground"
#: A connector's poll. It leaves the reserve to foreground callers.
BACKGROUND = "background"
CLASSES = (FOREGROUND, BACKGROUND)
#: The longest a foreground caller waits for a token before it is told Slack is
#: rate limited, as it would be by a 429.
FOREGROUND_WAIT_SECONDS = 5.0
WINDOW_SECONDS = 60.0
#: A background wait is cut into slices so a stopping connector is not held.
_SLICE_SECONDS = 1.0


class Exhausted(Exception):
    """No token within the caller's wait; *retry_after* is when one is due."""

    def __init__(self, retry_after: float, *, cancelled: bool = False):
        self.retry_after = retry_after
        self.cancelled = cancelled
        super().__init__(f"conversations.replies budget exhausted; a call is due in {retry_after:.1f}s")


_unusable_lock = threading.Lock()
_unusable = False
_unreadable = False


def report_usable(error: Optional[BaseException] = None) -> None:
    """Log the record turning unusable (*error*) or usable again, once per change in this process."""
    global _unusable
    with _unusable_lock:
        if (error is not None) == _unusable:
            return
        _unusable = error is not None
    if error is not None:
        logger.warning("slack_budget_unavailable error=%s: conversations.replies calls are not capped "
                       "until the budget record can be used again", type(error).__name__)
    else:
        logger.warning("slack_budget_recovered: conversations.replies calls are capped again")


def _report_unreadable(error: BaseException) -> None:
    """Log a record that could not be read, once per process."""
    global _unreadable
    with _unusable_lock:
        if _unreadable:
            return
        _unreadable = True
    logger.warning("slack_budget_unreadable error=%s: the record reads as empty and the next call "
                   "replaces it", type(error).__name__)


def token_hash(token: str) -> str:
    """Names a token's files without writing the token anywhere."""
    return hashlib.sha256(token.strip().encode("utf-8")).hexdigest()[:16]


def limits(environ: Mapping[str, str]) -> tuple:
    """``(budget, reserve)`` in calls a minute, clamped so the reserve leaves room."""
    def whole(name, default, low, high):
        raw = (environ.get(name) or "").strip()
        try:
            value = float(raw) if raw else default
        except ValueError:
            value = default
        if not math.isfinite(value):
            value = default
        return int(min(high, max(low, value)))

    budget = whole(BUDGET_ENV, DEFAULT_BUDGET, 1, MAX_BUDGET)
    return budget, whole(RESERVE_ENV, DEFAULT_RESERVE, 0, budget - 1)


def directory() -> Path:
    return _registry_dir("slack") / "budget"


class Budget:
    """The calls made on one bot token in the last minute, across this host.

    A sliding window, not a refilling bucket: a bucket that holds a minute's
    worth lets one minute see that plus its refill, twice the budget.
    """

    def __init__(self, token: str, *, environ: Optional[Mapping[str, str]] = None,
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep,
                 root: Optional[Path] = None):
        self.budget, self.reserve = limits(os.environ if environ is None else environ)
        self._clock = clock
        self._sleep = sleep
        self._root = root
        self._name = token_hash(token)

    @property
    def path(self) -> Path:
        return (self._root or directory()) / f"{self._name}.json"

    @contextlib.contextmanager
    def _locked(self):
        path = self.path
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield path
        finally:
            os.close(fd)

    @staticmethod
    def _load(path: Path, now: float) -> dict:
        try:
            raw = json.loads(path.read_text()).get("calls", {})
            calls = {name: [float(at) for at in raw.get(name, [])] for name in CLASSES}
        except FileNotFoundError:
            calls = {name: [] for name in CLASSES}
        except Exception as exc:
            # Any failure, a crafted file included, reads as a fresh host; the next save replaces it.
            _report_unreadable(exc)
            calls = {name: [] for name in CLASSES}
        since = now - WINDOW_SECONDS
        # A call stamped after *now* means the clock stepped back. Kept, it would
        # block for as long as the step, so it is forgotten.
        return {name: [at for at in times if since < at <= now] for name, times in calls.items()}

    @staticmethod
    def _save(path: Path, calls: dict) -> None:
        # No fsync: a record lost in a crash only forgets the last minute.
        fd, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump({"calls": calls}, stream, separators=(",", ":"))
            os.replace(temporary, path)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary)

    def try_take(self, priority: str = FOREGROUND) -> float:
        """Record a call if *priority* may make one now: 0, or the seconds until it may."""
        limit = self.budget - (self.reserve if priority == BACKGROUND else 0)
        with self._locked() as path:
            now = self._clock()
            calls = self._load(path, now)
            made = sorted(at for times in calls.values() for at in times)
            if len(made) < limit:
                calls[priority].append(now)
                self._save(path, calls)
                return 0.0
        return max(made[len(made) - limit] + WINDOW_SECONDS - now, 0.001)

    def acquire(self, priority: str = FOREGROUND, *, cancelled: Optional[Callable[[], bool]] = None) -> None:
        """Wait for a token. Foreground gives up past its wait; background waits until *cancelled*."""
        waited = 0.0
        while True:
            due = self.try_take(priority)
            if due <= 0:
                return
            if priority == FOREGROUND:
                if waited + due > FOREGROUND_WAIT_SECONDS:
                    raise Exhausted(due)
                step = due
            else:
                if cancelled is not None and cancelled():
                    raise Exhausted(due, cancelled=True)
                step = min(due, _SLICE_SECONDS)
            self._sleep(step)
            waited += step

    def recent(self) -> dict:
        """Calls made per class in the last minute, by every process on this host."""
        with self._locked() as path:
            calls = self._load(path, self._clock())
        return {name: len(times) for name, times in calls.items()}
