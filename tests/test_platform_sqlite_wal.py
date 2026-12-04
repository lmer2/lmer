"""The platform's SQLite files run in WAL mode, so reads and commits stop excluding each other.

Regression cover for the lockouts where a run starting or stopping convoyed the
daemon behind one commit until plain reads failed with ``database is locked``.
"""
from contextlib import closing
import sqlite3
import subprocess
import sys
import time

import pytest

from lmer_platform import assistant_history, ingress_store, projects, sqlite_wal, store, timesheet_store
from tests.conftest import strip_lmer_env

#: Opens and closes *path* from another process: the close that deletes an
#: unlocked ``-wal``/``-shm``.
_OTHER_PROCESS = (
    "import sqlite3, sys\n"
    "db = sqlite3.connect(sys.argv[1])\n"
    "db.execute('SELECT count(*) FROM sqlite_master').fetchone()\n"
    "db.close()\n"
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    strip_lmer_env(monkeypatch)


@pytest.fixture
def platform_root(tmp_path, monkeypatch):
    root = tmp_path / "platform"
    monkeypatch.setattr(store, "PLATFORM_DIR", str(root))
    return root


def _mode(path):
    with closing(sqlite3.connect(path)) as db:
        return db.execute("PRAGMA journal_mode").fetchone()[0]


def _fresh(path):
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE t (v INTEGER)")
        db.commit()


def test_prepare_switches_a_file_to_wal_and_relaxes_sync(tmp_path):
    path = tmp_path / "x.sqlite3"
    _fresh(path)
    with closing(sqlite3.connect(path, timeout=30)) as db:
        assert sqlite_wal.prepare(db) is True
        assert db.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL
        assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
    assert _mode(path) == "wal"


def test_prepare_durable_keeps_full_sync(tmp_path):
    path = tmp_path / "x.sqlite3"
    _fresh(path)
    with closing(sqlite3.connect(path, timeout=30)) as db:
        assert sqlite_wal.prepare(db, durable=True) is True
        assert db.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL


def test_prepare_is_a_no_op_on_a_file_already_in_wal(tmp_path):
    path = tmp_path / "x.sqlite3"
    _fresh(path)
    for _ in range(2):
        with closing(sqlite3.connect(path, timeout=5)) as db:
            assert sqlite_wal.prepare(db) is True
            assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 5000


def test_a_commit_is_not_blocked_by_an_open_reader(tmp_path):
    """The convoy itself: rollback-journal mode makes a commit wait out every reader."""
    path = tmp_path / "x.sqlite3"
    _fresh(path)
    with closing(sqlite3.connect(path, timeout=30)) as db:
        sqlite_wal.prepare(db)
    with closing(sqlite3.connect(path, isolation_level=None)) as reader, \
            closing(sqlite3.connect(path, timeout=0.2, isolation_level=None)) as writer:
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM t").fetchall()  # holds a read snapshot open
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("INSERT INTO t VALUES (1)")
        writer.execute("COMMIT")  # would raise 'database is locked' in DELETE mode
        assert reader.execute("SELECT count(*) FROM t").fetchone()[0] == 0  # its snapshot
        reader.execute("COMMIT")
        assert reader.execute("SELECT count(*) FROM t").fetchone()[0] == 1


def test_the_switch_gives_up_quickly_when_the_file_is_busy(tmp_path):
    """A file mid-transaction elsewhere stays in its old mode; no 30 s stall."""
    path = tmp_path / "x.sqlite3"
    _fresh(path)
    with closing(sqlite3.connect(path, isolation_level=None)) as other, \
            closing(sqlite3.connect(path, timeout=30)) as db:
        other.execute("BEGIN")
        other.execute("SELECT * FROM t").fetchall()
        started = time.monotonic()
        assert sqlite_wal.prepare(db) is False
        assert time.monotonic() - started < 5
        assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
        other.execute("COMMIT")
        assert db.execute("SELECT count(*) FROM t").fetchone()[0] == 0  # still usable
    assert _mode(path) == "delete"
    with closing(sqlite3.connect(path, timeout=30)) as db:
        assert sqlite_wal.prepare(db) is True  # the next connection switches it


def test_projects_database_runs_in_wal(platform_root):
    with projects.database() as db:
        db.execute("SELECT 1").fetchone()
    assert _mode(projects.path()) == "wal"


def test_ingress_database_runs_in_wal(platform_root):
    with ingress_store.database() as db:
        db.execute("SELECT 1").fetchone()
    assert _mode(platform_root / "ingress.sqlite3") == "wal"


def test_timesheet_database_runs_in_wal(platform_root):
    with timesheet_store.database() as db:
        db.execute("SELECT 1").fetchone()
    assert _mode(platform_root / timesheet_store.DB_FILE) == "wal"


def test_assistant_history_database_runs_in_wal(tmp_path):
    with assistant_history._database(directory=tmp_path) as db:
        db.execute("SELECT 1").fetchone()
    assert _mode(tmp_path / "assistant-history.sqlite3") == "wal"


@pytest.mark.parametrize("open_store, synchronous", [
    (lambda root: projects.database(), 1),
    (lambda root: ingress_store.database(), 2),
    (lambda root: timesheet_store.database(), 2),
    (lambda root: assistant_history._database(directory=root), 1),
], ids=["projects", "ingress", "timesheet", "assistant_history"])
def test_only_the_stores_that_exist_to_be_durable_pay_for_full_sync(platform_root, open_store, synchronous):
    """ingress holds mentions Slack will not redeliver; timesheet holds entries the UI showed as saved."""
    with open_store(platform_root) as db:
        assert db.execute("PRAGMA synchronous").fetchone()[0] == synchronous


def test_create_private_never_closes_a_descriptor_for_a_visible_file(tmp_path, monkeypatch):
    """The first-creation race: another thread may connect the moment the path appears.

    Any descriptor ``create_private`` closed for the published path would drop
    that connection's fcntl locks, and another process closing the file would
    then delete the ``-wal``/``-shm`` under it.
    """
    path = tmp_path / "x.sqlite3"
    connections = []

    def connect_other_thread():
        db = sqlite3.connect(path, isolation_level=None)
        db.execute("PRAGMA journal_mode = WAL").fetchone()
        db.execute("SELECT count(*) FROM sqlite_master").fetchone()
        connections.append(db)

    real_close = sqlite_wal.os.close

    def close(fd):
        if path.exists() and not connections:
            connect_other_thread()  # the race: it connects before this close
        real_close(fd)

    monkeypatch.setattr(sqlite_wal.os, "close", close)
    sqlite_wal.create_private(path)
    monkeypatch.setattr(sqlite_wal.os, "close", real_close)
    if not connections:
        connect_other_thread()  # it connects once the file is published
    with closing(connections[0]):
        subprocess.run([sys.executable, "-c", _OTHER_PROCESS, str(path)], check=True)
        assert path.with_name(path.name + "-wal").exists()
        assert path.with_name(path.name + "-shm").exists()


def test_create_private_publishes_the_path_only_by_its_link(tmp_path, monkeypatch):
    """The property behind the test above, whatever API a regression closes through:
    nothing creates the published path before the link that publishes it."""
    path = tmp_path / "x.sqlite3"
    seen = []
    real_link = sqlite_wal.os.link

    def link(src, dst):
        seen.append(path.exists())
        real_link(src, dst)

    monkeypatch.setattr(sqlite_wal.os, "link", link)
    sqlite_wal.create_private(path)
    assert seen == [False]
    assert path.exists()


def test_create_private_keeps_the_file_a_racing_caller_published(tmp_path, monkeypatch):
    path = tmp_path / "x.sqlite3"
    real_link = sqlite_wal.os.link

    def link(src, dst):
        path.write_bytes(b"winner")  # another caller publishes first
        real_link(src, dst)

    monkeypatch.setattr(sqlite_wal.os, "link", link)
    sqlite_wal.create_private(path)
    assert path.read_bytes() == b"winner"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["x.sqlite3"]  # no temp left behind


def test_create_private_makes_a_0600_file_and_never_opens_an_existing_one(tmp_path, monkeypatch):
    path = tmp_path / "sub" / "x.sqlite3"
    sqlite_wal.create_private(path)
    assert path.exists() and (path.stat().st_mode & 0o777) == 0o600
    opened = []
    real = sqlite_wal.os.open
    monkeypatch.setattr(sqlite_wal.os, "open", lambda *a, **k: opened.append(a) or real(*a, **k))
    sqlite_wal.create_private(path)
    assert opened == []


@pytest.mark.parametrize("open_store", [
    lambda root: (projects.database, projects.path()),
    lambda root: (ingress_store.database, root / "ingress.sqlite3"),
    lambda root: (timesheet_store.database, root / timesheet_store.DB_FILE),
    lambda root: (lambda: assistant_history._database(directory=root), root / "assistant-history.sqlite3"),
], ids=["projects", "ingress", "timesheet", "assistant_history"])
def test_another_process_closing_does_not_delete_the_wal_under_a_live_connection(platform_root, open_store):
    """The ``disk I/O error`` regression: a store's own entry point must not drop this process's locks.

    Each ``database()`` call used to ``os.close(os.open(path))``, which released
    every fcntl lock a live connection here held on the file, so another process
    closing its connection deleted the ``-wal``/``-shm`` still in use.
    """
    database, path = open_store(platform_root)
    with database() as db:
        db.execute("SELECT 1").fetchone()
    with closing(sqlite3.connect(path)) as live:
        live.execute("SELECT count(*) FROM sqlite_master").fetchone()  # this process holds the file
        with database() as db:  # the store's entry point, as another thread would call it
            db.execute("SELECT 1").fetchone()
        subprocess.run([sys.executable, "-c", _OTHER_PROCESS, str(path)], check=True)
        assert path.with_name(path.name + "-wal").exists()
        assert path.with_name(path.name + "-shm").exists()


def test_a_timesheet_read_writes_nothing(platform_root):
    """Every database() call used to DELETE FROM an empty prompts table: a real write per status read."""
    path = platform_root / timesheet_store.DB_FILE
    with timesheet_store.database() as db:
        db.execute("SELECT 1").fetchone()
    with closing(sqlite3.connect(path)) as held:  # keeps the WAL so its growth is visible
        held.execute("SELECT count(*) FROM sqlite_master").fetchone()
        wal = path.with_name(path.name + "-wal")
        before = wal.stat().st_size
        for _ in range(5):
            with timesheet_store.database() as db:
                db.execute("SELECT count(*) FROM outbox").fetchone()
        assert wal.stat().st_size == before


def test_legacy_prompts_still_migrate(platform_root):
    with timesheet_store.database() as db:
        db.execute("INSERT INTO prompts (person, workspace_id, project_key, missing, at) "
                   "VALUES ('p', 'w', 'k', 'm', 'now')")
    with timesheet_store.database() as db:
        assert db.execute("SELECT count(*) FROM prompts").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM key_prompts WHERE person='p'").fetchone()[0] == 1
