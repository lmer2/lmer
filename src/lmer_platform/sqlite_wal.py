"""Write-ahead logging for the platform's SQLite files.

Why, and how to deploy, back up and roll back: docs/PLATFORM-QUICKSTART.md,
"Platform SQLite files".
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
import sqlite3
import tempfile

from . import store

logger = logging.getLogger(__name__)

#: How long the one-time switch to WAL may wait for the file's other
#: connections before giving up until the next connection tries.
SWITCH_TIMEOUT_MS = 1000


def create_private(path: Path) -> None:
    """Create *path* empty and mode 0600 if it does not exist.

    Never open a database file outside SQLite: closing any descriptor drops this
    process's fcntl locks on it, so the file is made and closed under a private
    name and only then linked into place.
    """
    if path.exists():
        return
    store.ensure_state_dir(path.parent)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".new")
    try:
        os.close(fd)
        os.link(tmp, path)
    except FileExistsError:
        pass
    finally:
        os.unlink(tmp)


def prepare(db: sqlite3.Connection, *, durable: bool = False) -> bool:
    """Put *db*'s file in WAL mode and set this connection's sync level.

    *durable* keeps ``synchronous = FULL``, so a commit survives a power loss;
    otherwise ``NORMAL``. Returns whether the file is in WAL mode; a lock never
    raises, and a file that could not be switched now keeps its old mode.
    """
    try:
        mode = str(db.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        if mode != "wal":
            busy_timeout_ms = int(db.execute("PRAGMA busy_timeout").fetchone()[0])
            db.execute(f"PRAGMA busy_timeout = {SWITCH_TIMEOUT_MS}")
            try:
                mode = str(db.execute("PRAGMA journal_mode = WAL").fetchone()[0]).lower()
            finally:
                db.execute(f"PRAGMA busy_timeout = {busy_timeout_ms}")
            if mode == "wal":
                logger.info("platform_sqlite_wal_enabled")
    except sqlite3.OperationalError as exc:
        logger.info("platform_sqlite_wal_deferred error=%s", exc)
        return False
    if mode != "wal":
        return False
    db.execute(f"PRAGMA synchronous = {'FULL' if durable else 'NORMAL'}")
    return True
