"""The outcome of one ``gate-push`` invocation as a record and a verdict line.

A piped or backgrounded ``gate-push`` loses its exit status (#706), so the
outcome has to be readable from what the command leaves behind. One record is
built per push attempt and used for three things:

* the final stdout line (:func:`verdict_line`), so ``tail`` shows the outcome;
* the run-state gate receipt's ``data.push`` (durable; #222 adds its typed
  ``reason``/``subject`` beside these fields);
* a session-scoped JSONL file (:func:`append_session_record`) that the stop
  hook ``hooks/signal_guard.py`` reads instead of matching command text, so
  the hook works without a run context.

The receipt and the session file get the same dict, so they cannot disagree.
The hook imports no project code: the file location and field names below
are mirrored there, along with the ownership checks on the read side.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

from lmer_cli.container.clone_and_exec import _scrub_credentials
from lmer_cli.private_tmp import open_private, owned_dir
from work_repo.utils import redact_secrets

PUSHED = "pushed"
BLOCKED = "blocked"
FAILED = "failed"
RESULTS = (PUSHED, BLOCKED, FAILED)

#: Directory of the per-session result files; the test suite redirects it.
RESULTS_DIR_ENV = "LMER_GATE_PUSH_RESULTS_DIR"
#: Default directory, suffixed ``-<euid>`` (one owner-only directory per uid).
DEFAULT_RESULTS_DIR = "/tmp/lmer-gate-push"
RESULT_FILE_TEMPLATE = "{session}.jsonl"
SESSION_ENV = "LMER_SESSION_ID"


def _clean(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    return redact_secrets(_scrub_credentials(str(value)))


def _one_line(value) -> str:
    """*value* with control characters and line breaks collapsed to spaces."""
    text = "".join(" " if ord(ch) < 32 or 127 <= ord(ch) < 160 else ch
                   for ch in str(value))
    return " ".join(text.split())


def timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def build(result: str, *, ref: Optional[str], remote: str,
          sha: Optional[str] = None, detail: Optional[str] = None,
          exit_code: int, dest: Iterable[str] = ()) -> dict:
    """The record for one push attempt. Credentials never reach it.

    *dest* is the push URLs the remote resolved to. A remote name means
    something different in each checkout, so the stop hook matches a retry
    on ``ref`` and ``dest``, not on ``remote``.
    """
    if result not in RESULTS:
        raise ValueError(f"unknown push result {result!r}")
    record = {
        "result": result,
        "ref": _clean(ref),
        "remote": _clean(remote),
        "exit_code": exit_code,
        "ts": timestamp(),
    }
    urls = sorted({_clean(url) for url in dest if url})
    if urls:
        record["dest"] = urls
    if sha:
        record["sha"] = sha
    if detail:
        record["detail"] = _clean(detail)
    return record


def verdict_line(record: dict) -> str:
    """``GATE-PUSH: PUSHED refs/heads/x -> origin @ <sha>`` and friends.

    Always one physical line, so ``tail -1`` cannot show the end of a
    multi-line detail instead of the verdict. The record keeps the full text.
    """
    parts = [f"GATE-PUSH: {str(record['result']).upper()}"]
    if record.get("ref"):
        parts.append(f"{record['ref']} -> {record.get('remote')}")
    if record.get("sha"):
        parts.append(f"@ {record['sha']}")
    if record.get("detail"):
        parts.append(f"({record['detail']})")
    return _one_line(" ".join(parts))


def results_dir() -> Path:
    override = os.environ.get(RESULTS_DIR_ENV, "").strip()
    return Path(override or f"{DEFAULT_RESULTS_DIR}-{os.geteuid()}")


def session_result_path(session: Optional[str] = None) -> Optional[Path]:
    """This session's result file, or ``None`` outside a session."""
    session = (session if session is not None
               else os.environ.get(SESSION_ENV, "")).strip()
    if not session or "/" in session or session in (".", ".."):
        return None
    return results_dir() / RESULT_FILE_TEMPLATE.format(session=session)


def append_session_record(record: dict) -> bool:
    """Append *record* to this session's result file; never raises.

    The name is predictable, so the file goes through the #262 helpers: an
    owner-only directory, and an open that refuses a symlink, a FIFO and a
    file someone else owns.
    """
    try:
        path = session_result_path()
        if path is None or owned_dir(path.parent, create=True) is None:
            return False
        line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
        descriptor = open_private(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
        try:
            os.write(descriptor, line)
        finally:
            os.close(descriptor)
        return True
    except (OSError, ValueError, TypeError):
        return False
