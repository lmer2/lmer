#!/usr/bin/env python3
"""Claude Code hook: publish what the harness is doing to the supervisor.

Claude Code runs this on the hook events wired in ``agent-files/claude/settings.json``
with the event's JSON on stdin. It records one of ``working``, ``waiting`` or
``idle`` in the file named by ``LMER_ACTIVITY_FILE``, which the in-container
supervisor reads, ages and normalises (:mod:`lmer_cli.harness_activity`). Format:
``docs/SESSION-ACTIVITY.md``.

==========================  ===================
Event                       State
==========================  ===================
UserPromptSubmit            working
PreToolUse                  working, or waiting for input on ``AskUserQuestion``
PostToolUse                 working
Notification (argv state)   waiting / idle, by the matcher that ran it
Stop, SessionStart          idle (not after a compaction: the turn goes on)
==========================  ===================

``UserPromptSubmit`` and ``SessionStart`` always begin a new period, so an
interrupted turn's timer (Esc fires no hook) never carries into the next one.
Tool events continue the period they find.

The file belongs to the harness the supervisor started. Every ``claude`` run
inside the container inherits ``LMER_ACTIVITY_FILE``, and a nested ``claude -p``
reaching its own ``Stop`` must not mark the session it runs under idle. So a
hook writes only when the process that ran it is the supervisor's own child, or
a shell that child ran it through: position in the process tree, which the
supervisor owns, and not which binary runs (Claude's auto-updater can leave a
nested ``claude`` on a different executable from the session's). A nested
harness sits at least one process further down and fails closed. Session ids
are no help: ``/clear`` and ``/resume`` change them in the same TUI, and a
nested ``--resume`` can claim any. Where the ancestry cannot be read, nothing is
written. Fan-out children and sessions of another harness are skipped outright.

Constraints: stdlib only, prints nothing (a ``UserPromptSubmit`` hook's stdout
is added to the model's context), always exits 0, never blocks the harness: the
lock wait is bounded, the file is opened descriptor-first as a regular file
only, and the settings entries carry a timeout as the last guard.
"""

from __future__ import annotations

import os
import sys
import time

# json, fcntl and stat are imported inside the functions that use them. This hook
# runs before and after every tool call in every Claude session, and in most of
# them (no activity file, a fan-out child, another harness) it returns before
# needing any of them; importing them up front roughly doubled that common path.

ACTIVITY_FILE_ENV = "LMER_ACTIVITY_FILE"
FANOUT_CHILD_ENV = "LMER_FANOUT_CHILD"
HARNESS_ENV = "LMER_HARNESS"
SUPERVISOR_PID_ENV = "LMER_SUPERVISOR_PID"
SCHEMA = 1
SOURCE = "claude-hooks"
#: States a Notification entry names on its command line (its matcher chose it).
ARGV_STATES = {
    "idle": ("idle", None),
    "waiting-approval": ("waiting", "approval"),
    "waiting-input": ("waiting", "input"),
}
INPUT_TOOLS = ("AskUserQuestion",)
#: Events that start a new work period even when the state is unchanged.
NEW_PERIOD_EVENTS = ("UserPromptSubmit", "SessionStart")
#: The one process layer Claude may put between itself and a hook command.
SHELLS = ("sh", "bash", "dash")
LOCK_WAIT_SECONDS = 0.5
MAX_FILE_BYTES = 16 * 1024


def _truthy(value) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes")


def state_for(event, payload: dict, argv: list):
    """``(state, waiting_on)`` for this invocation, or ``None`` to write nothing."""
    if argv and argv[0] in ARGV_STATES:
        return ARGV_STATES[argv[0]]
    if event in ("UserPromptSubmit", "PostToolUse"):
        return ("working", None)
    if event == "PreToolUse":
        if payload.get("tool_name") in INPUT_TOOLS:
            return ("waiting", "input")
        return ("working", None)
    if event == "SessionStart" and payload.get("source") == "compact":
        return None  # auto-compaction fires mid-turn; the turn carries on
    if event in ("Stop", "SessionStart"):
        return ("idle", None)
    return None


def _parent_of(pid: int) -> int:
    with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as stream:
        # The command name may contain spaces and parentheses; the fields after the
        # last ")" are fixed: state, then the parent pid.
        return int(stream.read().rsplit(")", 1)[1].split()[1])


def _exe_of(pid: int) -> str:
    return os.readlink(f"/proc/{pid}/exe")


def run_by_session_harness(supervisor_pid: int, start: int, *, parent_of=_parent_of, exe_of=_exe_of) -> bool:
    """Whether *start*, the process that ran this hook, is the supervisor's own
    child or a shell that child ran the hook through."""
    if start <= 1:
        return False
    parent = parent_of(start)
    if parent == supervisor_pid:
        return True
    if parent <= 1 or os.path.basename(exe_of(start)) not in SHELLS:
        return False
    return parent_of(parent) == supervisor_pid


def _read(path: str) -> dict:
    import json  # deferred: see the note at the imports
    import stat

    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return {}
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return {}
        raw = os.read(fd, MAX_FILE_BYTES + 1)
    except OSError:
        return {}
    finally:
        os.close(fd)
    try:
        current = json.loads(raw.decode("utf-8")) if len(raw) <= MAX_FILE_BYTES else None
    except (UnicodeDecodeError, ValueError):
        return {}
    return current if isinstance(current, dict) else {}


def _write(path: str, document: dict) -> None:
    import json  # deferred: see the note at the imports

    directory = os.path.dirname(path) or "."
    temporary = os.path.join(directory, f".activity-{os.getpid()}-{time.monotonic_ns()}")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(document, stream)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _lock(fd: int, wait: float) -> bool:
    """Take the writers' lock within *wait* seconds, or give up."""
    import fcntl  # deferred: see the note at the imports

    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.01)


def record(path: str, payload: dict, argv: list, *, now: float) -> bool:
    """Update the activity file. ``True`` when a document was written."""
    event = payload.get("hook_event_name")
    chosen = state_for(event, payload, argv)
    if chosen is None:
        return False
    state, waiting_on = chosen
    session = payload.get("session_id") if isinstance(payload.get("session_id"), str) else None
    lock_fd = os.open(path + ".lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        # Parallel tool calls fire their hooks concurrently, and each one reads
        # the previous state to decide whether the work period continues. A
        # writer that cannot get the lock in time drops its update: the next
        # event writes again, and a tool call must never wait on this.
        if not _lock(lock_fd, LOCK_WAIT_SECONDS):
            return False
        current = _read(path)
        same = (current.get("state"), current.get("waiting_on")) == (state, waiting_on)
        since = current.get("since")
        if (not same or event in NEW_PERIOD_EVENTS
                or isinstance(since, bool) or not isinstance(since, (int, float))):
            since = now
        _write(path, {
            "schema": SCHEMA, "harness": "claude", "source": SOURCE,
            "state": state, "waiting_on": waiting_on, "since": since, "updated": now,
            "event": event if isinstance(event, str) else None,
            "session_id": session,
        })
        return True
    finally:
        os.close(lock_fd)


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    try:
        path = os.environ.get(ACTIVITY_FILE_ENV)
        harness = os.environ.get(HARNESS_ENV)
        if not path or _truthy(os.environ.get(FANOUT_CHILD_ENV)) or (harness and harness != "claude"):
            return 0
        try:
            supervisor = int(os.environ.get(SUPERVISOR_PID_ENV) or "")
            if not run_by_session_harness(supervisor, os.getppid()):
                return 0
        except (OSError, ValueError, IndexError):
            return 0
        import json  # deferred: see the note at the imports

        try:
            payload = json.load(sys.stdin)
        except ValueError:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        record(path, payload, argv, now=time.monotonic())
    except Exception:  # A status side channel must never fail the harness's hook.
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
