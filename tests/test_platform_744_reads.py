"""Pure reads of the projects database take no write lock (#744 item 2).

Under WAL a ``BEGIN IMMEDIATE`` no longer blocks readers, but it still queues
behind, and blocks, every writer. These lookups only read, so each must run on
:func:`lmer_platform.projects.reader`.
"""
import json
from types import SimpleNamespace

import pytest

from lmer_platform import channel_routes, peers, project_context, project_requests, projects, store
from tests.conftest import strip_lmer_env
from tests.sqlite_statements import counting

PERMALINK = "https://example.slack.com/archives/C0123456789/p1700000000000100"


@pytest.fixture
def platform(tmp_path, monkeypatch):
    strip_lmer_env(monkeypatch)
    monkeypatch.setattr(store, "PLATFORM_DIR", str(tmp_path / "platform"))
    projects.migrate()
    # Ownership has its own write rules (item 3, tested separately).
    monkeypatch.setattr(project_requests, "_current", lambda row: row["ownership"])
    return counting(monkeypatch)


def _request(identity, state, **fields):
    row = {"id": identity, "transport": "slack", "conversation": "C0123456789", "root": "1700000000.000100",
           "sender": "U1", "payload": {"permalink": PERMALINK}, "ownership": [], **fields}
    with projects.database() as db:
        project_requests._insert(db, row, state, projects.GENERAL)
    return project_requests.get(identity)


def test_request_lookups_take_no_write_lock(platform):
    row = _request("r1", "invalid", error="gone")
    with projects.database() as db:
        db.execute("INSERT INTO request_actions VALUES ('a1','r1','POST','/x','uncertain',NULL,NULL)")
    platform.reset()
    assert project_requests._uncertain_actions("r1") == [{"method": "POST", "path": "/x", "state": "uncertain"}]
    assert project_requests._parked("r1") is False
    assert project_requests.recovery(row)["released"] is True
    assert project_requests._unavailable(row, "why")["data"]["request_id"] == "r1"
    assert [found["id"] for found in project_requests._for_thread(
        project_requests.project_threads.key(PERMALINK), projects.GENERAL)] == ["r1"]
    assert project_requests._handoff_ids("base", projects.GENERAL, "other")[0] is None
    assert [listed["id"] for listed in project_requests.listing()] == ["r1"]
    assert platform.write_transactions == 0


def test_active_writes_only_to_bind(platform):
    assert project_requests.active(projects.GENERAL) is None
    assert platform.write_transactions == 0

    _request("r1", "queued")
    platform.reset()
    assert project_requests.active(projects.GENERAL) == "r1"
    assert platform.write_transactions == 1

    platform.reset()
    assert project_requests.active(projects.GENERAL) == "r1"
    assert platform.write_transactions == 0
    assert project_requests.bound(projects.GENERAL) == "r1"


def test_active_decides_the_bind_again_inside_its_write(platform, monkeypatch):
    """A bind that landed between the read and the write is kept, not doubled."""
    _request("r1", "queued")
    _request("r2", "queued")
    original = projects.database

    def racing():
        monkeypatch.setattr(projects, "database", original)
        with original() as db:
            db.execute("INSERT INTO request_context VALUES (?,?)", (projects.GENERAL, "r2"))
        return original()

    monkeypatch.setattr(projects, "database", racing)
    assert project_requests.active(projects.GENERAL) == "r2"
    with projects.reader() as db:
        assert db.execute("SELECT count(*) FROM request_context").fetchone()[0] == 1


def test_route_peer_and_time_key_lookups_take_no_write_lock(platform):
    with projects.database() as db:
        db.execute("INSERT INTO channel_routes VALUES ('slack','C1',?,'#ops')", (projects.GENERAL,))
        db.execute("INSERT INTO peer_receipts VALUES (?,'ref1','f','delivered',?)",
                   (projects.GENERAL, json.dumps({"ok": True})))
    platform.reset()
    assert channel_routes.project_for("slack", "C1") == projects.GENERAL
    assert channel_routes._known("#ops") == ("slack", "C1", "#ops")
    assert [row["label"] for row in channel_routes.listing()] == ["#ops"]
    with project_context.bound(projects.GENERAL):
        receipt = peers.receipt(SimpleNamespace(kind="assistant", session_id="s1"), "ref1")
    assert receipt == {"ref": "ref1", "state": "delivered", "result": {"ok": True}}
    assert projects.time_keys() == {projects.GENERAL: "general"}
    assert platform.write_transactions == 0
