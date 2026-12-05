"""``project_threads.ownership()`` writes only when the observed owners changed (#744 item 3).

It runs on every request ``authorize``, ``admit`` and ``recovery``; before, each
call opened one write transaction per connector record and one per standing
project thread, whether or not anything was new.
"""
import json

import pytest

from lmer_platform import connectors, project_threads, projects, store
from tests.conftest import strip_lmer_env
from tests.sqlite_statements import counting

LINK = "https://example.slack.com/archives/C0123456789/p1700000000000100"
STANDING = [f"https://example.slack.com/archives/C0123456789/p17000000000{i:05d}" for i in range(3)]


class _Connectors:
    def __init__(self, records):
        self.records = records

    def sessions(self):
        return self.records


@pytest.fixture
def platform(tmp_path, monkeypatch):
    strip_lmer_env(monkeypatch)
    monkeypatch.setattr(store, "PLATFORM_DIR", str(tmp_path / "platform"))
    projects.migrate()
    beta = projects.create("Beta")["id"]
    with projects.database() as db:
        db.execute("UPDATE projects SET settings=? WHERE id=?", (json.dumps({"threads": STANDING}), projects.GENERAL))
    projects.bind_session("s1", projects.GENERAL)
    projects.bind_session("s2", beta)
    attached = _Connectors({"s1": [{"permalink": LINK, "id": "c1"}], "s2": [{"permalink": STANDING[0], "id": "c2"}]})
    monkeypatch.setattr(connectors, "ensure_connectors", lambda: attached)
    return {"beta": beta, "connectors": attached, "statements": counting(monkeypatch)}


def _rows():
    with projects.reader() as db:
        return sorted(tuple(row) for row in db.execute("SELECT thread,owner,project_id,run_key FROM thread_owners"))


def test_the_first_read_records_every_owner_in_one_write(platform):
    statements = platform["statements"]
    owners = project_threads.ownership(LINK)
    assert [row["owner"] for row in owners] == [f"project:{projects.GENERAL}"]
    assert statements.write_transactions == 1
    assert _rows() == sorted([
        (project_threads.key(LINK), f"project:{projects.GENERAL}", projects.GENERAL, None),
        (project_threads.key(STANDING[0]), f"project:{platform['beta']}", platform["beta"], None),
        *[(project_threads.key(link), f"project:{projects.GENERAL}", projects.GENERAL, None) for link in STANDING],
    ])


def test_an_unchanged_read_writes_nothing(platform):
    statements = platform["statements"]
    project_threads.ownership(LINK)
    statements.reset()
    for _ in range(3):
        project_threads.ownership(LINK)
        project_threads.authorize(LINK, projects.GENERAL)
    assert statements.write_transactions == 0


def test_a_connector_record_that_changed_owner_is_rewritten(platform):
    statements = platform["statements"]
    project_threads.ownership(LINK)
    with projects.database() as db:
        db.execute("UPDATE thread_owners SET project_id=? WHERE thread=?", (platform["beta"], project_threads.key(LINK)))
    statements.reset()
    assert [row["project_id"] for row in project_threads.ownership(LINK)] == [projects.GENERAL]
    assert statements.write_transactions == 1


def test_a_standing_thread_never_replaces_an_existing_row(platform):
    project_threads.ownership(LINK)
    key = project_threads.key(STANDING[1])
    with projects.database() as db:
        db.execute("UPDATE thread_owners SET run_key='kept' WHERE thread=? AND owner=?",
                   (key, f"project:{projects.GENERAL}"))
    project_threads.ownership(LINK)
    assert (key, f"project:{projects.GENERAL}", projects.GENERAL, "kept") in _rows()


def test_a_new_connector_record_is_added(platform):
    statements = platform["statements"]
    project_threads.ownership(LINK)
    platform["connectors"].records["s2"].append({"permalink": LINK, "id": "c3"})
    statements.reset()
    assert sorted(row["project_id"] for row in project_threads.ownership(LINK)) == sorted(
        [projects.GENERAL, platform["beta"]])
    assert statements.write_transactions == 1
