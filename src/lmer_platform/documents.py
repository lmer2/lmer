"""Documents a session offers the operator (issue #702).

A session puts a file in ``<upload store>/documents/`` with ``lmer-signal offer``;
this module lists those files for a run's strip, serves one to the viewer, and
keeps the operator's seen/hidden marks. The layout is shared with the CLI through
:mod:`ask_channel.documents_layout`. Behaviour and the safety rules are written up
in docs/RUN-DOCUMENTS.md.

The store is bind-mounted ``rw`` into a container an agent drives, so every path
below the store is walked by descriptor with ``O_NOFOLLOW`` and every file is
``fstat``-ed as what was opened, as :func:`lmer_platform.uploads.open_stored`
does. The marks live beside the store, outside the mount, so the container
cannot write them.
"""
from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path
from typing import Optional

from ask_channel import documents_layout as layout

from . import projects, registry, runs, store, transcripts, uploads
from .session_io import SessionNotFound

_OPEN_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_OPEN_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
MARKS_SUFFIX = ".documents-marks.json"
MAX_VERSION_CHARS = 96
#: Directory entries read from one store's folder per listing, whatever their names.
MAX_SCAN = 4 * layout.MAX_DOCUMENTS
TEXT_TYPE = "text/plain; charset=utf-8"
BINARY_TYPE = "application/octet-stream"
#: On every response of the document routes, errors and refusals included.
PROTECTIVE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "sandbox; default-src 'none'",
}
_ROUTE = re.compile(r"/api/sessions/[^/]+/documents(?:/|$)")

#: Extension → what the strip draws. A hint for the icon and the highlighter
#: only: what the viewer may render is decided from the bytes when it is read.
_KIND_HINTS = {
    "markdown": (".md", ".markdown"),
    "image": (".png", ".jpg", ".jpeg", ".gif", ".webp"),
    "json": (".json",),
    "pdf": (".pdf",),
    "code": (
        ".py", ".js", ".mjs", ".cjs", ".ts", ".vue", ".yaml", ".yml", ".toml", ".sh", ".bash",
        ".sql", ".diff", ".patch", ".css", ".html", ".xml", ".svg", ".go", ".rs", ".ini", ".cfg",
        ".conf", ".jinja2", ".j2",
    ),
}


class ProtectiveHeaders:
    """ASGI middleware: :data:`PROTECTIVE_HEADERS` on every response of the document
    routes, including the guard's 401 and every error, where the route sets none."""

    _RAW = [(key.lower().encode(), value.encode()) for key, value in PROTECTIVE_HEADERS.items()]

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not _ROUTE.search(scope.get("path", "")):
            await self.app(scope, receive, send)
            return

        async def send_protected(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                present = {key.lower() for key, _ in headers}
                headers += [(key, value) for key, value in self._RAW if key not in present]
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_protected)


class DocumentError(RuntimeError):
    status = 400


class DocumentNotFound(DocumentError):
    status = 404


@dataclass(frozen=True)
class Offered:
    session: str
    name: str
    bytes: int
    mtime_ns: int
    inode: int = 0
    ctime_ns: int = 0

    @property
    def version(self) -> str:
        # The inode and ctime are what the container cannot set back: an offer is
        # a rename (a new inode), and restoring an mtime with utime moves ctime.
        return f"{self.bytes}-{self.mtime_ns}-{self.inode}-{self.ctime_ns}"


def kind_hint(name: str) -> str:
    lower = name.lower()
    if lower == "dockerfile" or lower.startswith("dockerfile."):
        return "code"
    for kind, extensions in _KIND_HINTS.items():
        if lower.endswith(extensions):
            return kind
    return "text" if lower.endswith((".txt", ".log", ".csv")) else "file"


def _open_documents(store_dir: Path) -> Optional[int]:
    """Descriptor on ``<store>/documents``, or ``None`` if there is none to read."""
    try:
        store_fd = os.open(store_dir, _OPEN_DIR)
    except OSError:
        return None
    try:
        return os.open(layout.DOCUMENTS_DIRNAME, _OPEN_DIR, dir_fd=store_fd)
    except OSError:
        return None
    finally:
        os.close(store_fd)


def _servable(info: os.stat_result) -> bool:
    # A second link is a file that also lives elsewhere, such as under .lmer-private.
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= layout.MAX_DOCUMENT_BYTES


def _scan(session_id: str, store_dir: Path) -> dict:
    """``{name: Offered}`` for one store."""
    directory = _open_documents(store_dir)
    if directory is None:
        return {}
    offered = {}
    try:
        with os.scandir(directory) as entries:
            for entry in islice(entries, MAX_SCAN):
                if not layout.valid_name(entry.name):
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if _servable(info):
                    offered[entry.name] = Offered(
                        session_id, entry.name, info.st_size, info.st_mtime_ns, info.st_ino, info.st_ctime_ns,
                    )
    finally:
        os.close(directory)
    if len(offered) > layout.MAX_DOCUMENTS:
        newest = sorted(offered.values(), key=lambda doc: doc.mtime_ns, reverse=True)
        offered = {doc.name: doc for doc in newest[: layout.MAX_DOCUMENTS]}
    return offered


def _open_markers(store_dir: Path) -> Optional[int]:
    directory = _open_documents(store_dir)
    if directory is None:
        return None
    try:
        return os.open(layout.WITHDRAWN_DIRNAME, _OPEN_DIR, dir_fd=directory)
    except OSError:
        return None
    finally:
        os.close(directory)


def _has_marker(markers: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=markers, follow_symlinks=False)
    except OSError:
        return False
    return True


def store_of(session_id: str) -> Optional[Path]:
    """The upload store *session_id* wrote into, live or ended, or ``None``."""
    try:
        entry = registry.read_session(session_id)
        return uploads.readable_store(session_id, entry)
    except (registry.RegistryError, uploads.UploadError):
        return None


def _run_sessions(session_id: str) -> list:
    """The run's sessions, newest first.

    :func:`transcripts.sessions_for_run` sees live and crashed sessions; the
    projects database also remembers sessions that exited cleanly, which the
    registry forgets. Without it a spec offered before a question would vanish
    once the session that asked exited and the answer started a new one.
    """
    try:
        found = set(transcripts.sessions_for_run(session_id))
    except SessionNotFound as exc:
        raise DocumentNotFound(str(exc)) from exc
    keys = {projects.session_run(session_id)}
    tracked = runs.run_for_session(session_id)
    if tracked is not None:
        keys.add(runs.run_key(*tracked))
    for key in keys - {None}:
        found.update(projects.sessions_of_run(key))
    # Session ids start with their start time, in both formats this host has used.
    return sorted(found, key=lambda sid: ("".join(filter(str.isdigit, sid))[:14], sid), reverse=True)


def _stores_for(session_id: str) -> list:
    """``(session, store)`` for every session of the run, newest session first."""
    seen_paths = set()
    found = []
    for other in _run_sessions(session_id):
        path = store_of(other)
        if path is None or path in seen_paths:
            continue
        seen_paths.add(path)
        found.append((other, path))
    return found


def marks_path(store_dir: Path) -> Path:
    return store_dir.parent / f"{store_dir.name}{MARKS_SUFFIX}"


def _read_marks(store_dir: Path) -> dict:
    try:
        data = store.read_json(marks_path(store_dir)) or {}
    except store.StoreError:
        return {}
    marks = data.get("marks")
    return marks if isinstance(marks, dict) else {}


def _iso(mtime_ns: int) -> Optional[str]:
    # The container sets the mtime; one a datetime cannot hold is no time at all.
    try:
        return datetime.fromtimestamp(mtime_ns / 1e9, tz=timezone.utc).strftime(store.TS_FORMAT)
    except (ValueError, OverflowError, OSError):
        return None


def listing(session_id: str) -> dict:
    """The run's strip: what is on offer across its sessions, with the operator's marks.

    The newest session that has a name, as a file or as a withdrawal marker,
    decides that name.
    """
    decided: dict = {}
    newer_markers: list = []
    try:
        for owner, store_dir in _stores_for(session_id):
            marks = _read_marks(store_dir)
            for name, document in _scan(owner, store_dir).items():
                if name in decided:
                    continue
                withdrawn = any(_has_marker(markers, name) for markers in newer_markers)
                decided[name] = None if withdrawn else (document, marks.get(name))
            markers = _open_markers(store_dir)
            if markers is not None:
                newer_markers.append(markers)
    finally:
        for markers in newer_markers:
            os.close(markers)
    shown, hidden = [], []
    for value in decided.values():
        if value is None:
            continue
        document, mark = value
        mark = mark if isinstance(mark, dict) else {}
        # Cleared: the operator is done with this version (#724). Unlike hidden it
        # is not listed anywhere; a changed re-offer is a new version and returns.
        if mark.get("cleared") == document.version:
            continue
        row = {
            "session": document.session,
            "name": document.name,
            "bytes": document.bytes,
            "changed": _iso(document.mtime_ns),
            "version": document.version,
            "kind": kind_hint(document.name),
            "seen": mark.get("seen") == document.version,
            "hidden": mark.get("hidden") == document.version,
        }
        (hidden if row["hidden"] else shown).append(row)
    order = {"key": lambda row: (row["changed"] or "", row["name"]), "reverse": True}
    shown.sort(**order)
    hidden.sort(**order)
    return {"documents": shown, "hidden": hidden, "hidden_count": len(hidden)}


def _owned_store(session_id: str) -> Path:
    path = store_of(session_id)
    if path is None:
        raise DocumentNotFound(f"session {session_id!r} has no upload store on this host")
    return path


def read(session_id: str, name: str) -> tuple:
    """``(bytes, content type, inline)`` of one document in *session_id*'s own store.

    Re-reads the type from the bytes on every call: the session can replace the
    file through its mount at any moment.
    """
    if not layout.valid_name(name):
        raise DocumentNotFound(f"no document named {name!r}")
    directory = _open_documents(_owned_store(session_id))
    if directory is None:
        raise DocumentNotFound("this session offers no documents")
    try:
        try:
            descriptor = os.open(name, _OPEN_FILE, dir_fd=directory)
        except OSError as exc:
            raise DocumentNotFound(f"{name!r} is no longer offered ({exc.strerror})") from exc
    finally:
        os.close(directory)
    info = os.fstat(descriptor)
    if not _servable(info):
        os.close(descriptor)
        raise DocumentNotFound(f"{name!r} is not a document this platform serves")
    with os.fdopen(descriptor, "rb") as handle:
        raw = handle.read(layout.MAX_DOCUMENT_BYTES + 1)
    if len(raw) > layout.MAX_DOCUMENT_BYTES:
        raise DocumentNotFound(f"{name!r} grew past the document size limit")
    signature = uploads._signature_kind(raw[: uploads.HEAD_BYTES])
    if signature is not None and signature.inline:
        return raw, signature.content_type, True
    if signature is None and uploads._is_text(raw):
        return raw, TEXT_TYPE, False
    return raw, BINARY_TYPE, False


def mark(
    session_id: str, name: str, *, seen: object = None, hidden: object = None,
    cleared: object = None, clear_hidden: bool = False,
) -> dict:
    """Record that the operator saw, hid or cleared one version of a document in *session_id*'s store."""
    if not layout.valid_name(name):
        raise DocumentNotFound(f"no document named {name!r}")
    for value in (seen, hidden, cleared):
        if value is not None and (not isinstance(value, str) or not 0 < len(value) <= MAX_VERSION_CHARS):
            raise DocumentError("a version is a short string, as the listing gave it")
    store_dir = _owned_store(session_id)
    offered = _scan(session_id, store_dir)
    if name not in offered:
        raise DocumentNotFound(f"{name!r} is no longer offered")
    path = marks_path(store_dir)
    with store.mutating(path):
        try:
            data = store.read_json(path) or {}
        except store.StoreError:
            data = {}
        marks = data.get("marks") if isinstance(data.get("marks"), dict) else {}
        # Marks for documents that are gone would only accumulate.
        marks = {key: value for key, value in marks.items() if key in offered and isinstance(value, dict)}
        entry = dict(marks.get(name) or {})
        if seen is not None:
            entry["seen"] = seen
        if hidden is not None:
            entry["hidden"] = hidden
        if cleared is not None:
            entry["cleared"] = cleared
        if clear_hidden:
            entry.pop("hidden", None)
        marks[name] = entry
        store.write_json(path, {"marks": marks})
    return entry
