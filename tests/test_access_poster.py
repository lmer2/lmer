"""The daemon's answer about a connected thread's poster (issue #754, T12)."""
from __future__ import annotations

from lmer_cli import comms
from lmer_platform import api, channel_routes, grants, open_threads, projects, session_threads
from lmer_platform import config as cfg
from tests.test_platform_projects import fleet  # noqa: F401
from tests.test_platform_time_api import OTHER, PERSON, SLACK_ID, _bearer, _detail, docs, mirror, webshop  # noqa: F401
from tests.test_platform_time_settings_api import client, platform, ratchet, tracking  # noqa: F401

CHANNEL, ROOT = "C0WEBSHOP1", "1700000002.000000"
SESSION = "s-worker-1"
PERMALINK = f"https://example.slack.com/archives/{CHANNEL}/p1700000002000000"


def _ask(client, sender, **extra):
    body = {"transport": "slack", "sender": sender, "conversation": CHANNEL, "root": ROOT, "session": SESSION, **extra}
    reply = client.post("/api/access/poster", json=body)
    assert reply.status_code == 200, reply.text
    return reply.json()


def test_before_grants_the_poster_is_not_decided(client):
    assert _ask(client, SLACK_ID) == {"active": False, "person": None, "scopes": [], "open": False}


def test_a_granted_poster_carries_their_scopes_in_the_runs_project(client, webshop):
    channel_routes.replace(webshop, [CHANNEL])
    projects.bind_session(SESSION, webshop)
    grants.add(PERSON, "channel", ["converse", "operator"], channel=CHANNEL, known=[PERSON, OTHER])

    assert _ask(client, SLACK_ID) == {"active": True, "person": PERSON, "scopes": ["converse", "operator"],
                                      "open": False}
    assert _ask(client, "U0STRANGER") == {"active": True, "person": None, "scopes": [], "open": False}


def test_a_run_in_another_project_gets_nothing_from_the_channel_grant(client, webshop, docs):
    channel_routes.replace(webshop, [CHANNEL])
    projects.bind_session(SESSION, docs)  # the run is docs'; the channel routes to webshop
    grants.add(PERSON, "channel", ["converse"], channel=CHANNEL, known=[PERSON])
    assert _ask(client, SLACK_ID)["scopes"] == []


# A connection record as the connectors keep it: a link to a reply inside the
# thread resolves to the thread's root, which is what the connector asks about.
RECORD = {"channel": "slack", "key": {"channel": CHANNEL, "thread_ts": ROOT},
          "permalink": f"https://example.slack.com/archives/{CHANNEL}/p1700000100000200", "label": "x"}


def test_an_open_connection_is_reported_by_its_resolved_thread(client, webshop):
    projects.bind_session(SESSION, webshop)
    grants.add(PERSON, "any", ["converse"], known=[PERSON])
    open_threads.mark(SESSION, RECORD)
    assert _ask(client, "U0STRANGER")["open"] is True
    open_threads.clear(SESSION, RECORD)
    assert _ask(client, "U0STRANGER")["open"] is False


def test_only_the_operator_asks(client, ratchet):
    body = {"transport": "slack", "sender": SLACK_ID, "conversation": CHANNEL, "root": ROOT, "session": SESSION}
    connector = cfg.mint_connector_credential("slack-bridge", "slack")
    assert _detail(client.post("/api/access/poster", json=body, headers=_bearer(connector)), 403)["code"] == (
        "access_operator_only")
    headers, _session = ratchet
    assert _detail(client.post("/api/access/poster", json=body, headers=headers), 403)["code"] == "access_operator_only"


def test_only_the_operator_opens_a_thread_to_people_without_a_grant(client, ratchet):
    headers, session = ratchet
    refused = client.post(f"/api/sessions/{session}/threads", json={"permalink": PERMALINK, "open": True},
                          headers=headers)
    assert refused.status_code == 403 and "only the operator" in refused.text


def test_callers_cannot_put_a_person_stamp_on_their_own_posts():
    kept = api._caller_meta({comms.META_PERSON: "alex", comms.META_PERSON_AUTHORITY: "operator", "x": 1}, "message")
    assert kept == {"x": 1}


def test_a_short_question_is_refused(client):
    assert _detail(client.post("/api/access/poster", json={"transport": "slack"}), 400)["code"] == "access_poster_invalid"


def test_a_session_this_daemon_does_not_know_holds_the_post(client, webshop):
    """A container's own session id is not the platform's: no guess at the
    run's project (General's grants) once grants decide."""
    grants.add(PERSON, "any", ["converse", "operator"], known=[PERSON])
    body = {"transport": "slack", "sender": SLACK_ID, "conversation": CHANNEL, "root": ROOT}
    refused = client.post("/api/access/poster", json={**body, "session": "20260824-165230-2-31245"})
    assert _detail(refused, 409)["code"] == "access_poster_session_unknown"


def test_a_shell_launched_run_is_not_decided_by_grants(client, webshop):
    """No platform session is a run launched from a shell: grants do not apply
    to it, by the operator's decision, so its posts relay as before (#754)."""
    grants.add(PERSON, "any", ["converse", "operator"], known=[PERSON])
    body = {"transport": "slack", "sender": SLACK_ID, "conversation": CHANNEL, "root": ROOT}
    for extra in ({"session": None}, {"session": ""}, {}):
        reply = client.post("/api/access/poster", json={**body, **extra})
        assert reply.status_code == 200, reply.text
        assert reply.json() == {"active": False, "person": None, "scopes": [], "open": False}


def test_before_grants_a_poster_is_answered_without_a_session(client):
    body = {"transport": "slack", "sender": SLACK_ID, "conversation": CHANNEL, "root": ROOT}
    assert client.post("/api/access/poster", json=body).json() == {
        "active": False, "person": None, "scopes": [], "open": False}


def test_the_threads_route_hands_open_to_the_connect(client, webshop, monkeypatch):
    projects.bind_session(SESSION, webshop)
    asked = []
    monkeypatch.setattr(session_threads, "connect",
                        lambda session_id, permalink, *, by, open_=False: asked.append(open_) or dict(RECORD))
    monkeypatch.setattr(api, "_note_check", lambda *_a, **_k: None)
    for body in ({"permalink": PERMALINK, "open": True}, {"permalink": PERMALINK}):
        reply = client.post(f"/api/sessions/{SESSION}/threads", json=body)
        assert reply.status_code == 201, reply.text
    assert asked == [True, False]


def test_a_run_off_the_channels_route_hears_people_granted_on_every_channel(client, webshop, docs):
    """Plan T12: an any-channel grant covers every conversation, routed or not;
    a grant on the channel still reaches only the project it routes to."""
    channel_routes.replace(webshop, [CHANNEL])
    projects.bind_session(SESSION, docs)
    grants.add(PERSON, "any", ["converse", "operator"], known=[PERSON, OTHER])
    grants.add(PERSON, "channel", ["steer"], channel=CHANNEL, known=[PERSON, OTHER])
    assert _ask(client, SLACK_ID)["scopes"] == ["converse", "operator"]
