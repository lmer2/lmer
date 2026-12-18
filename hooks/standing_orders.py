#!/usr/bin/env python3
"""SessionStart hook: hand a Ratchet its standing orders back after a compaction (issue 818).

Wired with matcher ``compact`` for claude (``agent-files/claude/settings.json``) and
codex (``agent-files/codex/requirements.toml``). It writes the block that
``GET /api/assistant/instructions/resend`` serves as SessionStart
``additionalContext``. Both harnesses put that in the model's context as system
(claude) or developer (codex) text, never as a user turn. JSON, not plain
stdout, because codex reads stdout starting with ``[`` or ``{`` as JSON, and the
pointer line starts with ``[``. When the read fails, the context is
:data:`POINTER`.

It writes nothing unless this is a Ratchet session's own harness:

- ``LMER_SESSION_KIND`` is ``assistant`` (worker runs stay silent), no
  ``LMER_FANOUT_CHILD``, and the platform URL and credential are set;
- on claude, the activity hook's check: the hook's parent is the supervisor's
  own child, or a shell that child ran it through;
- on codex, the supervisor runs ``codex app-server`` through the npm wrapper, so
  past any shells the first process must be the supervisor's child, or a child
  of a ``node`` the supervisor started. A harness nested under a Ratchet's tool
  shell has the Ratchet's harness as its parent instead and is refused.

Stdlib only; always exits 0; the settings entries carry a timeout.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import urllib.request

# activity.py's own helpers, private there: one definition of the process-tree check for both hooks.
from activity import SHELLS, _exe_of, _parent_of, _truthy, run_by_session_harness

ROUTE = "/api/assistant/instructions/resend"
#: The same line ``lmer_platform.standing_orders.POINTER`` serves; a test keeps them equal.
POINTER = ("[lmer platform] Your context was compacted. Re-read your standing orders now: "
           "lmer-ctl orders get")
#: One budget for the whole read, under the 10 s the settings give the hook: a slow reply
#: ends in the pointer line, never in the harness killing the hook with nothing written.
DEADLINE_SECONDS = 6
MAX_REPLY_BYTES = 64 * 1024
MAX_SHELLS = 8


def run_by_codex_backend(supervisor_pid: int, start: int, *, parent_of=_parent_of, exe_of=_exe_of) -> bool:
    pid = start
    for _ in range(MAX_SHELLS):
        if pid <= 1 or os.path.basename(exe_of(pid)) not in SHELLS:
            break
        pid = parent_of(pid)
    if pid <= 1:
        return False
    parent = parent_of(pid)
    if parent == supervisor_pid:
        return True
    return parent > 1 and os.path.basename(exe_of(parent)) == "node" and parent_of(parent) == supervisor_pid


def is_ratchet_harness(environ, parent: int) -> bool:
    if environ.get("LMER_SESSION_KIND") != "assistant" or _truthy(environ.get("LMER_FANOUT_CHILD")):
        return False
    if not ((environ.get("LMER_PLATFORM_URL") or "").strip() and (environ.get("LMER_PLATFORM_SECRET") or "").strip()):
        return False
    try:
        supervisor = int(environ.get("LMER_SUPERVISOR_PID") or "")
        harness = environ.get("LMER_HARNESS") or "claude"
        if harness == "claude":
            return run_by_session_harness(supervisor, parent)
        if harness == "codex":
            return run_by_codex_backend(supervisor, parent)
    except (OSError, ValueError, IndexError):
        pass
    return False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the credential to wherever it points."""

    def redirect_request(self, *args, **kwargs):
        return None


def _read(environ, opener) -> str:
    request = urllib.request.Request(
        environ["LMER_PLATFORM_URL"].strip().rstrip("/") + ROUTE,
        headers={"Authorization": f"Bearer {environ['LMER_PLATFORM_SECRET'].strip()}"})
    try:
        with opener.open(request, timeout=DEADLINE_SECONDS) as reply:
            raw = reply.read(MAX_REPLY_BYTES + 1)
        text = json.loads(raw.decode("utf-8")).get("text") if len(raw) <= MAX_REPLY_BYTES else None
    except Exception:  # noqa: BLE001 - any failure means "re-read it yourself", never an error body
        return POINTER
    return text if isinstance(text, str) and text.strip() else POINTER


def fetch(environ, *, opener=None, deadline: float = DEADLINE_SECONDS) -> str:
    """The platform's block, or :data:`POINTER` when it cannot be had within *deadline* seconds.

    A socket timeout bounds each read, not the whole reply; the thread's join bounds the whole.
    """
    opener = opener or urllib.request.build_opener(_NoRedirect())
    got: list = []
    worker = threading.Thread(target=lambda: got.append(_read(environ, opener)), daemon=True)
    worker.start()
    worker.join(deadline)
    return got[0] if got else POINTER


def output(text: str) -> str:
    return json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}})


def main(environ=None, stdin=None, stdout=None) -> int:
    environ = os.environ if environ is None else environ
    try:
        payload = json.load(stdin or sys.stdin)
        if not isinstance(payload, dict) or payload.get("source") != "compact":
            return 0
        if not is_ratchet_harness(environ, os.getppid()):
            return 0
        (stdout or sys.stdout).write(output(fetch(environ)) + "\n")
    except Exception:  # noqa: BLE001 - a hook must never fail the harness
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
