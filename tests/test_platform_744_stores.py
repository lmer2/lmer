"""The timesheet and ingress stores build their schema once per file version (#744 item 4).

Before, every connection ran the whole ``CREATE ... IF NOT EXISTS`` script and,
for the timesheet, the column checks inside a ``BEGIN IMMEDIATE``: reads
included, so every status read took the store's write lock.
"""
from contextlib import closing
import hashlib
import inspect
import sqlite3

import pytest

from lmer_platform import ingress_store, store, timesheet_store
from tests.conftest import strip_lmer_env
from tests.sqlite_statements import counting


@pytest.fixture
def platform(tmp_path, monkeypatch):
    strip_lmer_env(monkeypatch)
    root = tmp_path / "platform"
    monkeypatch.setattr(store, "PLATFORM_DIR", str(root))
    return root, counting(monkeypatch)


def _version(path):
    with closing(sqlite3.connect(path)) as db:
        return db.execute("PRAGMA user_version").fetchone()[0]


def test_timesheet_reads_take_no_write_lock_and_build_nothing(platform):
    root, statements = platform
    timesheet_store.outbox_status()
    assert _version(root / timesheet_store.DB_FILE) == timesheet_store.TIMESHEET_SCHEMA
    statements.reset()
    for _ in range(3):
        assert timesheet_store.outbox_status()["depth"] == 0
        assert timesheet_store.pending() == []
    assert statements.write_transactions == 0
    assert statements.schema_statements == 0


def test_a_timesheet_write_builds_nothing_once_the_schema_is_recorded(platform):
    _root, statements = platform
    timesheet_store.outbox_status()
    statements.reset()
    timesheet_store.mark_failed(1, "no row")
    assert statements.write_transactions == 1
    assert statements.schema_statements == 0


def test_a_timesheet_reader_refuses_a_write(platform):
    with timesheet_store.reader() as db, pytest.raises(sqlite3.OperationalError):
        db.execute("DELETE FROM outbox")


def test_a_version_0_timesheet_file_that_lost_its_tables_is_rebuilt_on_the_next_open(platform):
    root, _statements = platform
    timesheet_store.outbox_status()
    with closing(sqlite3.connect(root / timesheet_store.DB_FILE)) as db:
        db.execute("DROP TABLE outbox")
        db.execute("PRAGMA user_version = 0")
        db.commit()
    assert timesheet_store.outbox_status()["depth"] == 0


def test_a_file_that_kept_its_version_is_not_rebuilt_until_the_version_is_reset(platform):
    """What docs/PLATFORM-QUICKSTART.md "Schema versions" tells an operator to do."""
    root, _statements = platform
    timesheet_store.outbox_status()
    with closing(sqlite3.connect(root / timesheet_store.DB_FILE)) as db:
        db.execute("DROP TABLE outbox")
        db.commit()
    with pytest.raises(sqlite3.OperationalError, match="no such table: outbox"):
        timesheet_store.outbox_status()
    with closing(sqlite3.connect(root / timesheet_store.DB_FILE)) as db:
        db.execute("PRAGMA user_version = 0")
    assert timesheet_store.outbox_status()["depth"] == 0


def test_a_prompt_an_older_daemon_commits_as_a_read_begins_is_read_migrated(platform, monkeypatch):
    """The legacy check is part of the snapshot: no timer is read without its prompt."""
    root, _statements = platform
    timesheet_store.outbox_status()
    connect = timesheet_store._connect
    fired = []

    def older_daemon_commits(statement):
        if statement.strip() == "BEGIN" and not fired:
            fired.append(statement)
            with closing(sqlite3.connect(root / timesheet_store.DB_FILE)) as other:
                other.execute("INSERT INTO timers (person, workspace_id, project_key, start, last_activity,"
                              " mode, start_trigger) VALUES ('p', 'w', 'k', 'now', 'now', 'auto', 'chat')")
                other.execute("INSERT INTO prompts VALUES ('p', 'w', 'k', 'm', 'now')")
                other.commit()

    def traced():
        db = connect()
        db.set_trace_callback(older_daemon_commits)
        return db

    monkeypatch.setattr(timesheet_store, "_connect", traced)
    with timesheet_store.reader() as db:
        read = [db.execute(f"SELECT count(*) FROM {table} WHERE person='p'").fetchone()[0]
                for table in ("timers", "prompts", "key_prompts")]
    assert fired, "the probe never ran"
    assert read == [1, 0, 1]


def test_prompts_an_older_daemon_writes_later_still_reach_a_reader(platform):
    root, _statements = platform
    timesheet_store.outbox_status()
    with closing(sqlite3.connect(root / timesheet_store.DB_FILE)) as db:
        db.execute("INSERT INTO prompts VALUES ('p', 'w', 'k', 'm', 'now')")
        db.commit()
    with timesheet_store.reader() as db:
        assert db.execute("SELECT count(*) FROM prompts").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM key_prompts WHERE person='p'").fetchone()[0] == 1


def test_ingress_reads_take_no_write_lock_and_build_nothing(platform):
    root, statements = platform
    ingress_store.receive("slack", "C1", {"ts": "1.0"})
    assert _version(root / "ingress.sqlite3") == ingress_store.INGRESS_SCHEMA
    statements.reset()
    for _ in range(3):
        assert [row["conversation"] for row in ingress_store.pending("slack")] == ["C1"]
        assert ingress_store.cursor("acct") == {"since": None, "rooms": []}
    assert statements.write_transactions == 0
    assert statements.schema_statements == 0


# The schema numbers have to move with the schema, as tests/test_platform_projects_db.py
# pins for projects and assistant_history: bump the number, then update the hash.
TIMESHEET_FINGERPRINT = "2e6b03580a562d7b036911f93e04062a6440c628f747bbfce4b071053eabe1ff"
INGRESS_FINGERPRINT = "a1f328bf6b0e5f641be5ed8ce2788936a8d88fdb87a84f885aeef8318cd9585f"


def test_the_timesheet_schema_number_moves_with_its_ddl():
    source = "".join(timesheet_store._SCHEMA) + repr(timesheet_store._ADDED_COLUMNS) \
        + inspect.getsource(timesheet_store._add_columns) \
        + inspect.getsource(timesheet_store._ensure_schema)
    assert hashlib.sha256(source.encode()).hexdigest() == TIMESHEET_FINGERPRINT, (
        "timesheet_store._SCHEMA, _ADDED_COLUMNS, _add_columns or _ensure_schema changed: "
        "bump TIMESHEET_SCHEMA, "
        "then update this fingerprint"
    )
    assert timesheet_store.TIMESHEET_SCHEMA == 2


def test_the_ingress_schema_number_moves_with_its_ddl():
    source = "".join(ingress_store._SCHEMA) + inspect.getsource(ingress_store._ensure_schema)
    assert hashlib.sha256(source.encode()).hexdigest() == INGRESS_FINGERPRINT, (
        "ingress_store._SCHEMA or _ensure_schema changed: bump INGRESS_SCHEMA, then update this fingerprint"
    )
    assert ingress_store.INGRESS_SCHEMA == 1
