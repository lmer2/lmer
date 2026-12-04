"""The people and grants routes (issue #754, T4).

What must hold: only the operator credential writes people and grants, whatever
an assistant's request carries (G7); Ratchet may read them; a lookup returns
only what the transport confirmed; and the reply says which host allow lists
still decide anything once the first grant is saved.
"""
from __future__ import annotations

import os
import sqlite3

import pytest

from lmer_platform import channel_routes, grants, people_lookup, projects, registry, run_limits, store
from lmer_platform import config as cfg
from tests.test_people_lookup import ALICE, IMPOSTOR, FakeSlack
from tests.test_platform_projects import fleet  # noqa: F401
from tests.test_platform_time_api import OTHER, PERSON, _bearer, _detail, docs, mirror, webshop  # noqa: F401
from tests.test_platform_time_settings_api import asked, client, platform, ratchet, tracking  # noqa: F401
from tests.test_platform_project_transports import transport_host  # noqa: F401
from tests.test_platform_time_api import PEOPLE

CHANNEL = "C0WEBSHOP1"
FULL = ["converse", "time", "answer", "steer", "start", "lifecycle", "operator"]


def _stored():
    return store.read_json(cfg.config_path())


def _grant(client, **body):
    response = client.post("/api/grants", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def test_the_access_view_lists_people_grants_and_env_lists(client, webshop, monkeypatch):
    monkeypatch.setenv("LMER_SLACK_DM_ALLOWED_USERS", "U0ALEX")
    before = client.get("/api/access").json()
    assert before["projects_mode"] and not before["grants_active"]
    assert [person["key"] for person in before["people"]] == [PERSON, OTHER]
    assert {row["name"]: (row["set"], row["status"]) for row in before["env_lists"]} == {
        "LMER_SLACK_DM_ALLOWED_USERS": (True, "governs"),
        "LMER_MATRIX_ALLOWED_USERS": (False, "governs"),
        "LMER_MATRIX_OPERATOR_USERS": (False, "governs"),
    }

    channel_routes.replace(webshop, [CHANNEL])
    after = _grant(client, person=PERSON, place="channel", channel=CHANNEL, scopes=FULL)
    assert after["grants_active"]
    [grant] = after["grants"]
    assert (grant["person"], grant["project_id"], grant["routed"], grant["scopes"]) == (PERSON, webshop, True, FULL)
    assert {row["name"]: row["status"] for row in after["env_lists"]} == {
        "LMER_SLACK_DM_ALLOWED_USERS": "dm_only",
        "LMER_MATRIX_ALLOWED_USERS": "dm_only",
        "LMER_MATRIX_OPERATOR_USERS": "ignored",
    }


def test_grants_change_and_go_through_the_api(client):
    grant = _grant(client, person=OTHER, place="any", scopes="converse")["grants"][0]
    changed = client.patch(f"/api/grants/{grant['id']}", json={"scopes": ["converse", "time"]})
    assert changed.json()["grants"][0]["scopes"] == ["converse", "time"]
    assert client.delete(f"/api/grants/{grant['id']}").json()["grants"] == []


def test_a_grant_for_someone_not_in_the_registry_is_refused(client):
    detail = _detail(client.post("/api/grants", json={"person": "sam", "place": "any", "scopes": ["converse"]}), 404)
    assert "people registry" in detail["message"]
    assert not grants.active()


def test_removing_a_person_drops_their_grants_by_either_route(client):
    _grant(client, person=OTHER, place="any", scopes=["converse"])
    reply = client.delete(f"/api/people/{OTHER}").json()
    assert OTHER not in [person["key"] for person in reply["people"]]
    assert reply["grants"] == []

    _grant(client, person=PERSON, place="any", scopes=["converse"])
    assert client.delete(f"/api/time/people/{PERSON}").status_code == 200
    assert grants.listing() == []


def test_people_add_and_edit_write_the_one_registry(client):
    reply = client.post("/api/people", json={"key": "sam", "name": "Sam", "slack": ["U0SAM12345"]}).json()
    assert {"key": "sam", "name": "Sam", "slack": ["U0SAM12345"], "matrix": [], "track_time": False, "totp": False,
            "host_stopped": False, "limits": {"per_channel": None, "total": None}, "live_runs": 0} in reply["people"]
    client.patch("/api/people/sam", json={"matrix": ["@sam:example.org"]})
    assert {"key": "sam", "name": "Sam", "slack": ["U0SAM12345"], "matrix": ["@sam:example.org"],
            "track_time": False} in _stored()["people"]


def test_a_lookup_returns_only_what_slack_confirmed(client, monkeypatch):
    fake = FakeSlack([IMPOSTOR, ALICE])
    monkeypatch.setattr(people_lookup, "_slack_client", lambda env: fake)
    found = client.post("/api/people/lookup", json={"transport": "slack", "query": "alice"})
    assert found.json()["account"] == {"transport": "slack", "id": "U0ALICE123", "handle": "alice", "name": "Alice A"}

    monkeypatch.setattr(people_lookup, "_slack_client", lambda env: FakeSlack([IMPOSTOR]))
    detail = _detail(client.post("/api/people/lookup", json={"transport": "slack", "query": "alice"}), 404)
    assert detail["code"] == "lookup_not_found"


WRITES = [
    ("POST", "/api/people", {"key": "sam"}),
    ("PATCH", f"/api/people/{OTHER}", {"name": "B"}),
    ("DELETE", f"/api/people/{OTHER}", None),
    ("POST", "/api/people/lookup", {"transport": "slack", "query": "alice"}),
    ("POST", "/api/grants", {"person": OTHER, "place": "any", "scopes": ["converse"]}),
    ("PUT", f"/api/people/{OTHER}/limits", {"per_channel": 1, "total": 2}),
]


@pytest.mark.parametrize("method, path, body", WRITES)
def test_an_assistant_never_writes_people_or_grants(client, ratchet, method, path, body):
    headers, _session = ratchet
    people_before, grants_before = _stored().get("people"), grants.listing()
    detail = _detail(client.request(method, path, json=body, headers=headers), 403)
    assert detail["code"] == "access_operator_only"
    assert (_stored().get("people"), grants.listing()) == (people_before, grants_before)


@pytest.mark.parametrize("method", ["PATCH", "DELETE"])
def test_an_assistant_never_changes_an_existing_grant(client, ratchet, method):
    grant = _grant(client, person=OTHER, place="any", scopes=["converse"])["grants"][0]
    headers, _session = ratchet
    detail = _detail(client.request(method, f"/api/grants/{grant['id']}", json={"scopes": FULL}, headers=headers), 403)
    assert detail["code"] == "access_operator_only"
    assert grants.listing()[0]["scopes"] == ["converse"]


@pytest.mark.parametrize("method, path, body", WRITES)
def test_a_connector_never_writes_people_or_grants(client, method, path, body):
    connector = cfg.mint_connector_credential("slack-bridge", "slack")
    detail = _detail(client.request(method, path, json=body, headers=_bearer(connector)), 403)
    assert detail["code"] == "access_operator_only"


def test_ratchet_may_read_people_and_grants(client, ratchet):
    _grant(client, person=OTHER, place="any", scopes=["converse"])
    headers, _session = ratchet
    reply = client.get("/api/access", headers=headers)
    assert reply.status_code == 200, reply.text
    assert [grant["person"] for grant in reply.json()["grants"]] == [OTHER]


def test_grants_refuse_without_projects_mode(client, monkeypatch):
    monkeypatch.setattr(projects, "enabled", lambda: False)
    detail = _detail(client.post("/api/grants", json={"person": OTHER, "place": "any", "scopes": ["converse"]}), 409)
    assert detail["code"] == "projects_required"


# --- review of slice 1 ----------------------------------------------------------------

def test_a_connector_cannot_read_people_or_grants(client):
    connector = cfg.mint_connector_credential("slack-bridge", "slack")
    assert _detail(client.get("/api/access", headers=_bearer(connector)), 403)["code"] == "access_operator_only"


def test_an_assistant_reads_only_grants_reaching_its_project_and_no_ids(client, ratchet, webshop, docs):
    other_channel = "C0DOCS0001"
    channel_routes.replace(webshop, [CHANNEL])
    channel_routes.replace(docs, [other_channel])
    _grant(client, person=PERSON, place="channel", channel=CHANNEL, scopes=["converse"])
    _grant(client, person=OTHER, place="channel", channel=other_channel, scopes=["converse"])
    headers, _session = ratchet  # the webshop assistant

    reply = client.get("/api/access", headers=headers).json()
    assert [grant["person"] for grant in reply["grants"]] == [PERSON]
    assert reply["people"] == [{"key": PERSON, "name": "Alex", "slack": [], "matrix": [], "track_time": True,
                                "totp": False, "host_stopped": False, "limits": {"per_channel": None, "total": None},
                                "live_runs": None}]
    assert reply["orphaned_grants"] == []
    assert reply["default_person"] is None, "whom the operator credential acts for is the operator's view"


def test_a_person_added_again_starts_without_the_grants_a_hand_edit_left(client):
    _grant(client, person=OTHER, place="any", scopes=["converse"])
    stored = _stored()
    store.write_json(cfg.config_path(), {**stored, "people": [p for p in stored["people"] if p["key"] != OTHER]})
    assert client.get("/api/access").json()["orphaned_grants"] == [grants.listing()[0]["id"]]

    client.post("/api/people", json={"key": OTHER, "name": "Someone else"})
    assert grants.listing() == []


def test_once_grants_are_active_an_assistant_cannot_attach_the_asker_to_a_person(asked):
    http, headers, _session, _request_id = asked([PEOPLE[1]])
    grants.add(OTHER, "any", ["converse"], known=[OTHER])
    before = _stored()

    for body in ({"key": "sam", "name": "Sam"}, {"key": OTHER}):
        detail = _detail(http.post("/api/time/me", json=body, headers=headers), 403)
        assert detail["code"] == "access_operator_only"
    assert _stored() == before


# --- review of !514 ---------------------------------------------------------------------

def test_health_carries_only_whether_grants_decide(client, monkeypatch):
    monkeypatch.setenv("LMER_SLACK_DM_ALLOWED_USERS", "U0ALEX")
    assert client.get("/api/health").json()["access"] == {"grants_active": False}
    _grant(client, person=OTHER, place="any", scopes=["converse"])
    assert client.get("/api/health").json()["access"] == {
        "grants_active": True, "dm_only": ["LMER_SLACK_DM_ALLOWED_USERS"], "host_stopped": []}


def test_health_stays_live_when_the_projects_database_cannot_be_read(client, monkeypatch):
    def unreadable():
        raise sqlite3.DatabaseError("file is not a database")

    monkeypatch.setattr(grants, "active", unreadable)
    reply = client.get("/api/health")
    assert reply.status_code == 200
    assert reply.json()["access"] == {"grants_active": "unknown"}


def test_adding_a_listed_key_again_keeps_that_persons_grants(client):
    _grant(client, person=OTHER, place="any", scopes=["converse"])
    assert client.post("/api/people", json={"key": OTHER}).status_code >= 400
    assert [grant["person"] for grant in grants.listing()] == [OTHER]


def test_orphaned_grants_go_only_with_an_add_that_passes_and_before_it_is_written(client, monkeypatch):
    _grant(client, person=OTHER, place="any", scopes=["converse"])
    stored = _stored()
    store.write_json(cfg.config_path(), {**stored, "people": [p for p in stored["people"] if p["key"] != OTHER]})
    taken_id = next(p for p in stored["people"] if p["key"] == PERSON)["slack"][0]

    refused = client.post("/api/people", json={"key": OTHER, "slack": [taken_id]})  # the id is someone else's
    assert refused.status_code >= 400
    assert [grant["person"] for grant in grants.listing()] == [OTHER], "a refused add touches no grant"

    def unwritable(*_args, **_kwargs):
        raise store.StoreError("disk full")

    monkeypatch.setattr(cfg, "write_json", unwritable)
    assert client.post("/api/people", json={"key": OTHER}).status_code >= 400
    assert grants.listing() == [], "dropped before the write, so the failed add leaves nobody holding them"


def test_with_a_broken_people_list_adding_a_listed_key_again_keeps_its_grants(client):
    _grant(client, person=OTHER, place="any", scopes=["converse"])
    stored = _stored()
    shared = next(p for p in stored["people"] if p["key"] == PERSON)["slack"][0]
    broken = [{**p, "slack": [shared]} if p["key"] == OTHER else p for p in stored["people"]]
    store.write_json(cfg.config_path(), {**stored, "people": broken})  # two people share one id
    view = client.get("/api/access").json()
    assert view["people_problems"] and view["orphaned_grants"] == [], "a broken list makes nobody an orphan"

    refused = client.post("/api/people", json={"key": OTHER})
    assert refused.status_code == 409, refused.text
    assert [grant["person"] for grant in grants.listing()] == [OTHER]
    assert client.post("/api/time/people", json={"key": OTHER}).status_code == 409
    assert [grant["person"] for grant in grants.listing()] == [OTHER]


# --- run limits (#764) ----------------------------------------------------------------

def _limits(client, key, body, status=200):
    response = client.put(f"/api/people/{key}/limits", json=body)
    assert response.status_code == status, response.text
    return response.json()


def test_the_operator_sets_reads_and_clears_run_limits(client):
    reply = _limits(client, OTHER, {"per_channel": 2, "total": 0})
    row = next(person for person in reply["people"] if person["key"] == OTHER)
    assert (row["limits"], row["live_runs"]) == ({"per_channel": 2, "total": 0}, 0)
    assert client.get("/api/access").json()["people"][1]["limits"] == {"per_channel": 2, "total": 0}

    cleared = _limits(client, OTHER, {"per_channel": None, "total": None})
    assert next(person for person in cleared["people"] if person["key"] == OTHER)["limits"] == \
        {"per_channel": None, "total": None}


@pytest.mark.parametrize("body", [{"per_channel": None, "total": -1}, {"per_channel": None, "total": "2"},
                                  {"per_channel": None, "total": True}, {"total": 2}, {}])
def test_a_limit_that_is_not_a_whole_number_or_null_is_refused(client, body):
    assert _limits(client, OTHER, body, status=400)["detail"]["code"] == "limit_invalid"


def test_limits_for_someone_not_in_the_registry_are_refused(client):
    assert _limits(client, "nobody", {"per_channel": None, "total": 1}, status=404)["detail"]["code"] == "person_unknown"


def test_ratchet_reads_the_limits_of_the_people_it_sees(client, ratchet):
    _grant(client, person=OTHER, place="any", scopes=["converse"])
    _limits(client, OTHER, {"per_channel": 1, "total": 3})
    headers, _session = ratchet
    [row] = client.get("/api/access", headers=headers).json()["people"]
    assert (row["key"], row["limits"], row["live_runs"]) == (OTHER, {"per_channel": 1, "total": 3}, None)


def test_removing_a_person_drops_their_limits(client):
    _limits(client, OTHER, {"per_channel": None, "total": 3})
    assert client.delete(f"/api/people/{OTHER}").status_code == 200
    assert client.post("/api/people", json={"key": OTHER}).status_code == 200
    row = next(person for person in client.get("/api/access").json()["people"] if person["key"] == OTHER)
    assert row["limits"] == {"per_channel": None, "total": None}


def test_a_reused_key_never_inherits_the_runs_of_the_person_removed(client, monkeypatch):
    monkeypatch.setattr(registry, "list_sessions",
                        lambda *, live_only=True, strict=False: [{"id": "s-old", "live": True, "pid": os.getpid()}])
    owner = {"person": OTHER, "transport": "slack", "conversation": CHANNEL, "project_id": projects.GENERAL,
             "request_id": "r-old", "operator": False}
    run_limits.record("s-old", owner)
    assert next(person for person in client.get("/api/access").json()["people"] if person["key"] == OTHER)[
        "live_runs"] == 1
    assert client.delete(f"/api/people/{OTHER}").status_code == 200
    # A leftover row, as a hand edit could leave one, goes when the key is added fresh too.
    run_limits.record("s-old", owner)
    assert client.post("/api/people", json={"key": OTHER}).status_code == 200
    row = next(person for person in client.get("/api/access").json()["people"] if person["key"] == OTHER)
    assert row["live_runs"] == 0
    assert run_limits.live_owned(OTHER) == []


def test_the_access_view_names_the_person_the_operator_acts_for(client):
    reply = client.get("/api/access").json()
    assert reply["default_person"] == PERSON
    assert all(row["track_time"] is True for row in reply["people"]), "listed before the flag: tracked"
