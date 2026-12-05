"""The operator task list: things Ratchet needs the operator to do, blocking nothing.

A task is not a question. A question blocks its asker until it is answered; a
task is a note Ratchet files ("merge !12", "re-test on staging") and keeps
working. The operator clears it from the chat pane, optionally with a note, and
that clear reaches Ratchet as a spooled digest (:func:`digest`), the same path
every other event takes to it.

One file per project, under that project's assistant directory, because each
project has its own Ratchet and a task names that Ratchet's work. A cleared or
withdrawn task is deleted: the platform event log and the digest are its record.
"""
from __future__ import annotations

import secrets
import unicodedata
from typing import Callable, Optional

from lmer_cli.runref import REFERENCE_PREFIX
from lmer_timesheet import SessionRef

from . import store
from .project_context import assistant_dir
from .transcripts import scrub_credentials

FILE_NAME = "operator-tasks.json"
MAX_TASKS = 50
MAX_TITLE_CHARS = 120
MAX_STATE_CHARS = 120
MAX_DESCRIPTION_CHARS = 4000
# The digest that carries a note is capped at assistant.MAX_NOTE_CHARS (2000);
# this leaves room for its prefix and a full-length title.
MAX_NOTE_CHARS = 1800
KINDS = ("merge", "retest", "credential", "switch", "decision", "other")
#: The digest kinds a clear and a note spool to the assistant.
CLEARED = "operator_task_cleared"
NOTED = "operator_task_note"
# Embeddings, overrides and isolates: they reorder the text around them.
BIDI_CONTROLS = frozenset("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")

#: Called with the task inside the store lock, just before the file is written;
#: raising there leaves the file as it was.
Commit = Optional[Callable[[dict], None]]


class TaskError(ValueError):
    def __init__(self, message: str, *, status: int = 400):
        super().__init__(message)
        self.status = status


def _path():
    return assistant_dir() / FILE_NAME


def _read() -> list:
    blob = store.read_json(_path()) or {}
    tasks = blob.get("tasks")
    return [task for task in tasks if isinstance(task, dict) and task.get("id")] if isinstance(tasks, list) else []


def _write(tasks: list) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    store.write_json(path, {"tasks": tasks})


def _bounded(text: str, *, field: str, limit: int) -> str:
    # Scrubbed before it is measured, so a mask that lengthens the text cannot
    # carry it past the limit.
    text = scrub_credentials(text)
    if len(text) > limit:
        raise TaskError(f"{field} is longer than {limit} characters")
    return text


def _line(value: object, *, field: str, limit: int, required: bool = False) -> Optional[str]:
    if value is not None and not isinstance(value, str):
        raise TaskError(f"{field} must be a string")
    text = " ".join((value or "").split())
    if not text:
        if required:
            raise TaskError(f"{field} is required")
        return None
    # A bidi override or zero-width character would make a title read
    # differently from what is stored, next to a button that acts on it.
    if not text.isprintable():
        raise TaskError(f"{field} may hold no control, format or other non-printing characters")
    return _bounded(text, field=field, limit=limit)


def _text(value: object, *, field: str, limit: int) -> Optional[str]:
    # Free text the operator types or Ratchet pipes in: emoji joined by a
    # zero-width joiner and CRLF line ends are ordinary here. Terminal control
    # characters and the bidi controls are not.
    if value is None:
        return None
    if not isinstance(value, str):
        raise TaskError(f"{field} must be a string")
    text = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    if any(char in BIDI_CONTROLS or (unicodedata.category(char) == "Cc" and char not in "\n\t") for char in text):
        raise TaskError(f"{field} may hold no control characters but newline and tab, and no bidi controls")
    return _bounded(text, field=field, limit=limit) or None


def _kind(value: object) -> str:
    if value is None:
        return "other"
    if value not in KINDS:
        raise TaskError(f"kind must be one of: {', '.join(KINDS)}")
    return value


def _ordered(tasks: list) -> list:
    # Merge-ready work first: "can I merge this yet" is the question the list exists for.
    return sorted(tasks, key=lambda task: (task.get("kind") != "merge", task.get("created_at") or ""))


def listing() -> list:
    return _ordered(_read())


def count() -> Optional[int]:
    """How many tasks are open; ``None`` when the file cannot be read."""
    try:
        return len(_read())
    except store.StoreError:
        return None


def run_key(value) -> Optional[str]:
    """The run key a task is for (#753, D30), as written: the key or its
    ``lmer://run/`` link; ``None`` for none. Only its shape is checked here."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if not isinstance(value, str):
        raise TaskError("run must be a run key: host/project/<uid or slug>")
    key = value.strip()
    if key.startswith(REFERENCE_PREFIX):
        key = key[len(REFERENCE_PREFIX):]
    try:
        SessionRef(run=key)
    except ValueError as exc:
        raise TaskError(f"run: {exc}") from None
    return key


def add(body: dict, *, commit: Commit = None) -> dict:
    title = _line(body.get("title"), field="title", limit=MAX_TITLE_CHARS, required=True)
    task = {
        "id": f"t-{secrets.token_hex(4)}",
        "title": title,
        "description": _text(body.get("description"), field="description", limit=MAX_DESCRIPTION_CHARS),
        "kind": _kind(body.get("kind")),
        "state": _line(body.get("state"), field="state", limit=MAX_STATE_CHARS),
    }
    run = run_key(body.get("run"))
    if run:
        task["run"] = run
    path = _path()
    with store.mutating(path):
        tasks = _read()
        if len(tasks) >= MAX_TASKS:
            raise TaskError(
                f"the task list is full at {MAX_TASKS}; withdraw the tasks that no longer apply, "
                "or tell the operator the list is full",
                status=409,
            )
        now = store.utc_now_iso()
        task.update(created_at=now, updated_at=now)
        if commit:
            commit(task)
        _write(tasks + [task])
    store.append_event("operator_task_filed", note=task["title"], data={"task_id": task["id"], "kind": task["kind"]})
    return task


def update(task_id: str, body: dict, *, commit: Commit = None) -> dict:
    changes = {}
    if "title" in body:
        changes["title"] = _line(body.get("title"), field="title", limit=MAX_TITLE_CHARS, required=True)
    if "description" in body:
        changes["description"] = _text(body.get("description"), field="description", limit=MAX_DESCRIPTION_CHARS)
    if "kind" in body:
        changes["kind"] = _kind(body.get("kind"))
    if "state" in body:
        changes["state"] = _line(body.get("state"), field="state", limit=MAX_STATE_CHARS)
    if "run" in body:
        changes["run"] = run_key(body.get("run"))
    if not changes:
        raise TaskError("nothing to update: give title, description, kind, state or run")
    path = _path()
    with store.mutating(path):
        tasks = _read()
        task = _find(tasks, task_id)
        task.update(changes, updated_at=store.utc_now_iso())
        if "run" in task and not task["run"]:
            del task["run"]
        if commit:
            commit(task)
        _write(tasks)
    return task


def remove(task_id: str, *, by: str, commit: Commit = None) -> dict:
    """Delete a task; *by* is ``operator`` (cleared) or ``assistant`` (withdrawn).

    An operator's clear spools its digest from *commit*, so a refused spool
    leaves the task where it was rather than losing both. The attempt is
    written to the task before the spool: when the spool lands but the delete
    does not, the operator's retry spools a digest marked as a possible repeat
    (:func:`digest`) rather than a second clear that reads as new.
    """
    path = _path()
    with store.mutating(path):
        tasks = _read()
        task = _find(tasks, task_id)
        if commit and by == "operator":
            before = dict(task)
            task["clear_attempts"] = int(task.get("clear_attempts") or 0) + 1
            _write(tasks)
            try:
                commit(task)
            except Exception:
                task.clear()
                task.update(before)
                try:
                    _write(tasks)
                except store.StoreError:
                    pass  # the retry's digest then says "may", which stays true
                raise
        elif commit:
            commit(task)
        _write([other for other in tasks if other is not task])
    event = "operator_task_cleared" if by == "operator" else "operator_task_withdrawn"
    store.append_event(event, note=task["title"], data={"task_id": task["id"]})
    return task


def get(task_id: str) -> dict:
    return _find(_read(), task_id)


def note_text(value: object, *, required: bool) -> Optional[str]:
    note = _text(value, field="note", limit=MAX_NOTE_CHARS)
    if required and not note:
        raise TaskError("note is required")
    return note


def digest(task: dict, note: Optional[str], *, cleared: bool, workspace_id: Optional[str]) -> tuple:
    """The (note, kind, data) to spool to the assistant for a clear or a note."""
    verb = "cleared" if cleared else "sent a note on"
    text = f'Operator {verb} task {task["id"]}: "{task["title"]}"'
    repeat = cleared and int(task.get("clear_attempts") or 0) > 1
    if repeat:
        text += " (retry: may repeat)"
    if note:
        text += f" — note: {note}"
    data = {"workspace_id": workspace_id, "task_id": task["id"], "title": task["title"], "note": note}
    if repeat:
        data["repeat"] = True
    return text, CLEARED if cleared else NOTED, data


def _find(tasks: list, task_id: str) -> dict:
    for task in tasks:
        if task.get("id") == task_id:
            return task
    raise TaskError(f"no open task {task_id}", status=404)
