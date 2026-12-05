"""Grant storage and the scopes a grant reaches (issue #754, T3).

Channels are given as ids and Matrix room ids, so nothing contacts a transport.
"""
from __future__ import annotations

import sqlite3

import pytest

from lmer_platform import channel_routes, daemon, grants, project_requests, projects, store
from tests.conftest import strip_lmer_env

ALPHA_CHANNEL, BETA_CHANNEL = "C0ALPHA001", "C0BETA0001"
ROOM = "!room:example.org"
PEOPLE = ("alex", "sam", "robin")
FULL = ["converse", "time", "answer", "steer", "start", "lifecycle", "operator"]


@pytest.fixture
def platform(tmp_path, monkeypatch):
    strip_lmer_env(monkeypatch)
    monkeypatch.setattr(store, "PLATFORM_DIR", str(tmp_path / "platform"))
    projects.migrate()
    alpha, beta = projects.create("alpha"), projects.create("beta")
    channel_routes.replace(alpha["id"], [ALPHA_CHANNEL])
    channel_routes.replace(beta["id"], [BETA_CHANNEL])
    return alpha["id"], beta["id"]


def _examples():
    grants.add("alex", "any", FULL + ["host"], known=PEOPLE)
    grants.add("sam", "channel", FULL, channel=BETA_CHANNEL, known=PEOPLE)
    grants.add("robin", "channel", "converse", channel=ALPHA_CHANNEL, known=PEOPLE)


def test_grants_are_off_until_the_first_save_and_stay_on_after_the_last_goes(platform):
    assert not grants.active()
    grant = grants.add("robin", "channel", ["converse"], channel=ALPHA_CHANNEL, known=PEOPLE)
    assert grants.active()
    grants.remove(grant["id"])
    assert grants.listing() == []
    assert grants.active(), "deleting every grant must not bring the env lists back"


def test_grants_need_projects_mode(tmp_path, monkeypatch):
    strip_lmer_env(monkeypatch)
    monkeypatch.setattr(store, "PLATFORM_DIR", str(tmp_path / "platform"))
    assert not grants.active()
    with pytest.raises(projects.ProjectError) as refused:
        grants.add("robin", "any", ["converse"], known=PEOPLE)
    assert refused.value.code == "projects_required"


def test_the_three_example_grants_reach_exactly_their_project(platform):
    alpha, beta = platform
    _examples()

    assert grants.scopes_for("alex", "slack", ALPHA_CHANNEL, alpha) == tuple(FULL + ["host"])
    assert grants.scopes_for("alex", "slack", BETA_CHANNEL, beta) == tuple(FULL + ["host"])
    assert grants.scopes_for("alex", "matrix", ROOM, projects.GENERAL) == tuple(FULL + ["host"])

    assert grants.scopes_for("sam", "slack", BETA_CHANNEL, beta) == tuple(FULL)
    assert grants.scopes_for("sam", "slack", ALPHA_CHANNEL, alpha) == ()

    assert grants.scopes_for("robin", "slack", ALPHA_CHANNEL, alpha) == ("converse",)
    assert grants.scopes_for("robin", "slack", BETA_CHANNEL, beta) == ()


def test_a_mention_admitted_to_another_project_carries_nothing(platform):
    alpha, beta = platform
    _examples()
    # Named another project, or a thread another project's run owns: the
    # channel routes to alpha, so the grant does not reach the request.
    assert grants.scopes_for("robin", "slack", ALPHA_CHANNEL, beta) == ()
    assert grants.scopes_for("alex", "slack", ALPHA_CHANNEL, beta) == ()
    assert grants.scopes_for("robin", "slack", ALPHA_CHANNEL, None) == ()


def test_an_unrouted_channel_grant_reaches_general_and_follows_a_later_route(platform):
    alpha, _pdb = platform
    grant = grants.add("robin", "channel", ["converse"], channel="C0NEW00001", known=PEOPLE)
    assert (grant["project_id"], grant["routed"]) == (projects.GENERAL, False)
    assert grants.scopes_for("robin", "slack", "C0NEW00001", projects.GENERAL) == ("converse",)

    channel_routes.replace(alpha, [ALPHA_CHANNEL, "C0NEW00001"])
    assert grants.listing("robin")[0]["project_id"] == alpha
    assert grants.scopes_for("robin", "slack", "C0NEW00001", alpha) == ("converse",)
    assert grants.scopes_for("robin", "slack", "C0NEW00001", projects.GENERAL) == ()


def test_scopes_in_a_project_union_any_and_routed_channel_grants(platform):
    alpha, beta = platform
    grants.add("sam", "channel", ["converse"], channel=ALPHA_CHANNEL, known=PEOPLE)
    grants.add("sam", "channel", ["steer"], channel=BETA_CHANNEL, known=PEOPLE)
    grants.add("sam", "any", ["time"], known=PEOPLE)

    assert grants.scopes_in("sam", alpha) == ("converse", "time")
    assert grants.scopes_in("sam", beta) == ("time", "steer")
    assert grants.scopes_in("sam", projects.GENERAL) == ("time",)
    assert grants.scopes_in("nobody", alpha) == ()
    assert grants.scopes_in("sam", None) == ()


def test_places_name_any_channel_first(platform):
    _examples()
    grants.add("robin", "channel", ["converse"], channel=BETA_CHANNEL, known=PEOPLE)
    assert grants.places_of("robin") == [ALPHA_CHANNEL, BETA_CHANNEL]
    assert grants.places_of("alex") == ["any channel"]
    assert grants.places_of("nobody") == []
    assert grants.has_grant("robin") and not grants.has_grant("nobody")


def test_update_replaces_scopes_and_remove_person_drops_every_grant(platform):
    alpha, _pdb = platform
    grant = grants.add("robin", "channel", ["converse"], channel=ALPHA_CHANNEL, known=PEOPLE)
    grants.add("robin", "any", ["time"], known=PEOPLE)

    updated = grants.update(grant["id"], ["converse", "answer", "steer"])
    assert updated["scopes"] == ["converse", "answer", "steer"]
    assert grants.scopes_in("robin", alpha) == ("converse", "time", "answer", "steer")

    assert grants.remove_person("robin") == 2
    assert grants.listing() == []


@pytest.mark.parametrize("person, place, scopes, channel, code", [
    ("stranger", "any", ["converse"], None, "grant_invalid"),
    ("robin", "dm", ["converse"], None, "grant_invalid"),
    ("robin", "any", [], None, "grant_invalid"),
    ("robin", "any", ["converse", "admin"], None, "grant_invalid"),
    ("robin", "any", ["converse"], ALPHA_CHANNEL, "grant_invalid"),
])
def test_invalid_grants_are_refused(platform, person, place, scopes, channel, code):
    with pytest.raises(projects.ProjectError) as refused:
        grants.add(person, place, scopes, channel=channel, known=PEOPLE)
    assert refused.value.code == code
    assert not grants.active(), "a refused save must not switch grants on"


def test_a_second_grant_for_the_same_place_is_refused(platform):
    grants.add("robin", "channel", ["converse"], channel=ALPHA_CHANNEL, known=PEOPLE)
    with pytest.raises(projects.ProjectError) as refused:
        grants.add("robin", "channel", ["steer"], channel=ALPHA_CHANNEL, known=PEOPLE)
    assert refused.value.code == "grant_exists"


@pytest.mark.parametrize("action", ["update", "remove"])
def test_an_unknown_grant_is_not_found(platform, action):
    with pytest.raises(projects.ProjectError) as refused:
        grants.update(999, ["converse"]) if action == "update" else grants.remove(999)
    assert refused.value.code == "grant_not_found"


def _schema_one(path):
    """A projects.sqlite3 as schema 1 left it: no grants table, no person or
    scopes on requests, one project and one retained request."""
    statements = [part for part in projects._SCHEMA.split(";")
                  if part.strip() and "TABLE IF NOT EXISTS grants" not in part and "host_audit" not in part]
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        for statement in statements:
            db.execute(statement)
        db.execute("INSERT INTO metadata VALUES ('migrated','1')")
        db.execute("INSERT INTO projects (id,name,name_key,color) VALUES ('p1','Old','old','red')")
        db.execute("INSERT INTO requests (id,transport,conversation,root,sender,payload,state,project_id,ownership) "
                   "VALUES ('r1','slack','C0OLD00001','1.0','U0OLD00001','{}','queued','p1','[]')")
        db.execute("PRAGMA user_version = 1")
    with sqlite3.connect(path) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(requests)")}
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "scopes" not in columns and "grants" not in tables, "the fixture must start before schema 2"


def test_a_schema_one_file_gains_grants_and_request_columns_and_keeps_its_rows(tmp_path, monkeypatch):
    strip_lmer_env(monkeypatch)
    monkeypatch.setattr(store, "PLATFORM_DIR", str(tmp_path / "platform"))
    _schema_one(projects.path())

    with projects.reader() as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(requests)")}
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        version = db.execute("PRAGMA user_version").fetchone()[0]
    assert {"person", "scopes"} <= columns and {"grants", "host_audit"} <= tables
    assert version == projects.PROJECTS_SCHEMA
    old = project_requests.get("r1")
    assert (old["state"], old["person"], old["scopes"]) == ("queued", None, None)
    assert not grants.active()


def test_a_database_restored_from_before_the_first_grant_reads_inactive(platform):
    grants.add("robin", "any", ["converse"], known=PEOPLE)
    assert grants.active()
    with sqlite3.connect(projects.path()) as db:  # a backup from before the first grant, restored in place
        db.execute("DELETE FROM metadata WHERE key='grants_active'")
        db.execute("DELETE FROM grants")
    assert not grants.active(), "the env lists decide again, as the restored file says"


def test_the_startup_notice_names_what_each_set_list_still_decides(platform, monkeypatch):
    monkeypatch.setenv("LMER_SLACK_DM_ALLOWED_USERS", "U0ALEX")
    monkeypatch.setenv("LMER_MATRIX_OPERATOR_USERS", "@alex:example.org")
    assert daemon._access_notice() == "", "before the first grant the lists work as they always did"

    grants.add("robin", "any", ["converse"], known=PEOPLE)
    notice = daemon._access_notice()
    assert "LMER_SLACK_DM_ALLOWED_USERS now decide direct messages only" in notice
    assert "LMER_MATRIX_OPERATOR_USERS is ignored, except in the threads of runs launched from a shell" in notice
    assert "LMER_MATRIX_ALLOWED_USERS" not in notice, "an unset list is not named"
