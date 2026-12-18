"""Sending one operator message to every running assistant (issue 782)."""
import socket
import time

import pytest

from lmer_cli import comms as bus_comms
from lmer_cli import supervisor
from lmer_platform import broadcast, comms, config, projects, rotate_requests, store
from lmer_platform import project_context as scope
from tests.test_platform_comms import BUS_TOKEN, BusPlane, bearer
from tests.test_platform_projects import fleet  # noqa: F401
from tests.test_platform_rotate_all import AnsweringPlane, ClosedPlane, _on_a_bus, _running_session, client  # noqa: F401

TEXT = "usage limit resets at 21:00\nhold new runs until then"


class RelayFailingPlane(BusPlane):
    """A real supervisor whose harness write fails after the bus stored the record."""

    def __init__(self, tmp_path, session):
        super().__init__(tmp_path, session)
        self.stop()

        def write_input(_data: bytes) -> int:
            raise OSError("pty gone")

        def submit(_text):
            raise RuntimeError("harness write failed")  # OSError is caught as a receipt; this is the 500

        relay = supervisor._InboundRelay(self.log, submit, "claude")
        app = supervisor._build_fastapi_app(
            supervisor.OutputBuffer(limit=4096), write_input, BUS_TOKEN, comms=self.log, inbound_relay=relay)
        self._thread, self._shutdown = supervisor._start_fastapi_server(app, "127.0.0.1", self.port)
        _wait_for_port(self.port)


def _wait_for_port(port):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.02)


def _records(plane):
    records, _ = plane.log.read_since(0)
    return records


def _comparable(record):
    """A record without what differs between any two posts: id, sequence, time."""
    raw = record.to_dict()
    for key in ("id", "seq", "at"):
        raw.pop(key)
    return raw


def _ids(made):
    return [project["id"] for project in made]


def _two_running(client, tmp_path, names=("Orchard", "Lantern")):
    made = [client.post("/api/projects", json={"name": name}).json() for name in names]
    sessions = [_running_session(project["id"]) for project in made]
    planes = [BusPlane(tmp_path, session) for session in sessions]
    for plane, session in zip(planes, sessions):
        _on_a_bus(plane, session)
    return made, sessions, planes


def test_a_broadcast_arrives_exactly_as_a_message_typed_into_that_chat(client, tmp_path):
    made, sessions, planes = _two_running(client, tmp_path)
    try:
        typed = client.post(f"/api/sessions/{sessions[0]}/comms",
                            json={"kind": "message", "text": TEXT, "workspace_id": made[0]["id"]})
        assert typed.status_code == 200, typed.text

        reply = client.post("/api/assistant/broadcast", json={"text": TEXT, "workspace_ids": _ids(made)})
        assert reply.status_code == 200, reply.text
        outcomes = {t["project_name"]: t for t in reply.json()["targets"]}
        assert outcomes["Orchard"]["outcome"] == outcomes["Lantern"]["outcome"] == broadcast.DELIVERED

        typed_record, sent_record = _records(planes[0])
        assert sent_record.id == outcomes["Orchard"]["message_id"]
        assert _comparable(sent_record) == _comparable(typed_record)
        assert sent_record.source.channel == "platform" and sent_record.source.author == "operator"
        assert bus_comms.relay_label(sent_record) == bus_comms.relay_label(typed_record)

        [other] = _records(planes[1])
        assert other.id == outcomes["Lantern"]["message_id"]
        assert other.text == TEXT
        assert {k: v for k, v in _comparable(other).items() if k != "session"} == {
            k: v for k, v in _comparable(typed_record).items() if k != "session"}
    finally:
        for plane in planes:
            plane.stop()


def test_a_broadcast_never_carries_send_now(client, tmp_path):
    made, sessions, planes = _two_running(client, tmp_path)
    try:
        reply = client.post("/api/assistant/broadcast", json={
            "text": TEXT, "workspace_ids": _ids(made), "now": True, "meta": {bus_comms.META_SEND_NOW: True},
        })
        assert reply.status_code == 200, reply.text
        assert all("send_now" not in target for target in reply.json()["targets"])
        for plane in planes:
            [record] = _records(plane)
            assert bus_comms.META_SEND_NOW not in record.meta
    finally:
        for plane in planes:
            plane.stop()


def test_the_body_cannot_set_any_part_of_the_stamp(client, tmp_path):
    made, sessions, planes = _two_running(client, tmp_path)
    try:
        reply = client.post("/api/assistant/broadcast", json={
            "text": TEXT, "workspace_ids": _ids(made), "workspace_id": made[1]["id"],
            "author": "someone else", "channel": "uber-lmer", "kind": "command",
            "ref": "forged", "scope": ["steer"], "meta": {"authority": "steer", "credential": "assistant"},
        })
        assert reply.status_code == 200, reply.text
        # A project named in the body does not redirect anything: each bus gets exactly its own one.
        assert [len(_records(plane)) for plane in planes] == [1, 1]
        [record] = _records(planes[0])
        assert record.kind == bus_comms.KIND_MESSAGE
        assert (record.source.channel, record.source.author, record.source.ref) == ("platform", "operator", None)
        assert record.meta.get("credential") == "operator"
        assert bus_comms.META_AUTHORITY not in record.meta
    finally:
        for plane in planes:
            plane.stop()


def test_only_ticked_running_projects_are_sent_to(client, tmp_path):
    made, sessions, planes = _two_running(client, tmp_path)
    quarry = client.post("/api/projects", json={"name": "Quarry"}).json()
    _running_session(quarry["id"])
    assert client.post("/api/assistant/stop", json={"workspace_id": quarry["id"]}).status_code == 200
    try:
        listed = client.get("/api/assistant/broadcast")
        assert listed.status_code == 200, listed.text
        assert listed.json()["text_limit"] == bus_comms.MAX_TEXT_CHARS[bus_comms.KIND_MESSAGE]
        assert {t["project_name"]: t["running"] for t in listed.json()["targets"]} == {
            "General": False, "Orchard": True, "Lantern": True, "Quarry": False}

        # Quarry is ticked but stopped: ticking never posts to a project that is not running.
        reply = client.post("/api/assistant/broadcast",
                            json={"text": TEXT, "workspace_ids": [made[1]["id"], quarry["id"]]})
        assert reply.status_code == 200, reply.text
        outcomes = {t["project_name"]: (t["outcome"], t["message_id"]) for t in reply.json()["targets"]}
        assert outcomes["Orchard"] == (broadcast.NOT_SELECTED, None)
        assert outcomes["Quarry"] == (broadcast.NOT_RUNNING, None)
        assert outcomes["General"] == (broadcast.NOT_RUNNING, None)
        assert outcomes["Lantern"][0] == broadcast.DELIVERED
        assert _records(planes[0]) == []
        assert [r.id for r in _records(planes[1])] == [outcomes["Lantern"][1]]
        # Nothing was started, stopped or queued.
        assert projects.status(quarry["id"])["running"] is False
    finally:
        for plane in planes:
            plane.stop()


@pytest.mark.parametrize("make_plane, outcome, detail", [
    (lambda: AnsweringPlane(404, "Not Found"), broadcast.NOT_REACHED, "this session has no message bus"),
    (lambda: AnsweringPlane(400, "text refused"), broadcast.FAILED, "text refused"),
    # Nothing listens, so no connection was ever made: certainly not on the bus.
    (ClosedPlane, broadcast.FAILED, "cannot reach the session's control plane"),
    # A 500 may follow the append (the relay fails after the store), so it is never "not sent".
    (lambda: AnsweringPlane(500, "relay failed"), broadcast.UNCERTAIN, "may or may not have it"),
], ids=["no-bus", "refused", "gone", "server-error"])
def test_each_way_a_broadcast_can_miss_is_reported(client, make_plane, outcome, detail):
    orchard = client.post("/api/projects", json={"name": "Orchard"}).json()
    session = _running_session(orchard["id"])
    plane = make_plane()
    try:
        _on_a_bus(plane, session)
        body = client.post("/api/assistant/broadcast", json={"text": TEXT, "workspace_ids": [orchard["id"]]}).json()
    finally:
        plane.stop()
    [target] = [t for t in body["targets"] if t["project_name"] == "Orchard"]
    assert (target["outcome"], target["message_id"]) == (outcome, None), target
    assert detail in target["detail"], target


def test_one_event_records_the_outcomes_and_not_the_text(client, tmp_path):
    made, sessions, planes = _two_running(client, tmp_path, names=("Orchard",))
    try:
        body = client.post("/api/assistant/broadcast", json={"text": TEXT, "workspace_ids": _ids(made)}).json()
    finally:
        planes[0].stop()
    [event] = [e for e in store.read_events() if e.get("type") == "assistant_broadcast_sent"]
    assert event["data"]["broadcast"] == body["broadcast"]
    assert event["data"]["chars"] == len(TEXT)
    assert TEXT not in str(event) and "21:00" not in str(event)
    assert {(t["session_id"], t["outcome"]) for t in event["data"]["targets"]} >= {
        (sessions[0], broadcast.DELIVERED)}


@pytest.mark.parametrize("payload", [
    {"workspace_ids": "ALL"}, {"text": "   \n", "workspace_ids": "ALL"}, {"text": 42, "workspace_ids": "ALL"},
    {"text": "x" * (broadcast.MAX_TEXT_CHARS + 1), "workspace_ids": "ALL"},
    # Under the limit as typed, over it once the bus writes each control out as \\xNN.
    {"text": "x" * 16000 + "\a" * 200, "workspace_ids": "ALL"},
    {"text": TEXT}, {"text": TEXT, "workspace_ids": []}, {"text": TEXT, "workspace_ids": None},
    {"text": TEXT, "workspace_ids": "all"}, {"text": TEXT, "workspace_ids": [1]},
])
def test_an_unusable_request_is_a_400_and_sends_nothing(client, tmp_path, payload):
    made, sessions, planes = _two_running(client, tmp_path, names=("Orchard",))
    try:
        if payload.get("workspace_ids") == "ALL":
            payload = {**payload, "workspace_ids": _ids(made)}
        reply = client.post("/api/assistant/broadcast", json=payload)
        assert reply.status_code == 400, reply.text
        assert _records(planes[0]) == []
    finally:
        planes[0].stop()


def test_a_lone_surrogate_is_a_400_not_a_500(client):
    client.post("/api/projects", json={"name": "Orchard"})
    reply = client.post("/api/assistant/broadcast", content=b'{"text": "\\ud800x", "workspace_ids": ["x"]}',
                        headers={"content-type": "application/json"})
    assert reply.status_code == 400, reply.text


def test_only_the_operator_in_person_may_broadcast(client, tmp_path):
    made, sessions, planes = _two_running(client, tmp_path, names=("Orchard",))
    try:
        with scope.bound(made[0]["id"]):
            assistant_token = config.active_assistant_credential()
        connector = config.mint_connector_credential("slack-bridge", "slack")
        refused = [bearer(assistant_token), bearer(connector),
                   {"X-Lmer-Principal": "@someone:matrix.example.net"}]
        for headers in refused:
            assert client.get("/api/assistant/broadcast", headers=headers).status_code == 403
            reply = client.post("/api/assistant/broadcast", headers=headers,
                                json={"text": TEXT, "workspace_ids": _ids(made)})
            assert reply.status_code == 403, reply.text
        assert _records(planes[0]) == []
        # The same client without a principal is the operator, and is let through.
        assert client.post("/api/assistant/broadcast",
                           json={"text": TEXT, "workspace_ids": _ids(made)}).status_code == 200
        assert len(_records(planes[0])) == 1
    finally:
        planes[0].stop()


def test_an_unexpected_failure_on_one_project_keeps_the_others_and_the_receipt(client, tmp_path, monkeypatch):
    made, sessions, planes = _two_running(client, tmp_path)
    real_post = comms.CommsHub.post
    calls = []

    def flaky(self, session_id, **kw):
        calls.append(session_id)
        if len(calls) == 1:
            kw["before_send"]()
            raise OSError("disk full after the request went out")
        return real_post(self, session_id, **kw)

    monkeypatch.setattr(comms.CommsHub, "post", flaky)
    try:
        reply = client.post("/api/assistant/broadcast", json={"text": TEXT, "workspace_ids": _ids(made)})
    finally:
        for plane in planes:
            plane.stop()
    assert reply.status_code == 200, reply.text
    outcomes = sorted(t["outcome"] for t in reply.json()["targets"] if t["running"])
    assert outcomes == [broadcast.DELIVERED, broadcast.UNCERTAIN]
    [event] = [e for e in store.read_events() if e.get("type") == "assistant_broadcast_sent"]
    assert sorted(t["outcome"] for t in event["data"]["targets"] if t["session_id"] in sessions) == outcomes


def test_a_record_the_bus_stored_is_never_reported_not_sent(client, tmp_path):
    """The supervisor appends, then its relay to the harness fails: a 500 to the poster."""
    orchard = client.post("/api/projects", json={"name": "Orchard"}).json()
    session = _running_session(orchard["id"])
    plane = RelayFailingPlane(tmp_path, session)
    try:
        _on_a_bus(plane, session)
        body = client.post("/api/assistant/broadcast", json={"text": TEXT, "workspace_ids": [orchard["id"]]}).json()
        stored = _records(plane)
    finally:
        plane.stop()
    [target] = [t for t in body["targets"] if t["project_name"] == "Orchard"]
    assert [record.text for record in stored] == [TEXT]
    assert target["outcome"] == broadcast.UNCERTAIN, target


def test_a_post_that_never_left_is_reported_not_sent(client, tmp_path, monkeypatch):
    made, sessions, planes = _two_running(client, tmp_path, names=("Orchard",))
    # The session's registry entry is gone between listing and posting: the
    # endpoint lookup fails before any request is made.
    monkeypatch.setattr(broadcast, "targets", lambda: [
        {**target, "session_id": "s-gone"} if target["running"] else target
        for target in rotate_requests.targets()])
    try:
        body = client.post("/api/assistant/broadcast", json={"text": TEXT, "workspace_ids": _ids(made)}).json()
    finally:
        planes[0].stop()
    [target] = [t for t in body["targets"] if t["project_name"] == "Orchard"]
    assert target["outcome"] == broadcast.FAILED, target
    assert _records(planes[0]) == []


def test_a_stamp_that_fails_sends_nothing_and_says_so(client, tmp_path):
    made, sessions, planes = _two_running(client, tmp_path, names=("Orchard",))
    try:
        hub = comms.ensure_hub()
        target = next(t for t in broadcast.targets() if t["running"])

        def broken(_session):
            raise RuntimeError("no stamp")

        result = broadcast._post(hub, target, "b1", TEXT, broken)
    finally:
        planes[0].stop()
    assert result["outcome"] == broadcast.FAILED
    assert _records(planes[0]) == []


def test_text_at_the_limit_is_judged_by_the_bus_rule(client, tmp_path):
    made, sessions, planes = _two_running(client, tmp_path, names=("Orchard",))
    try:
        # A trailing newline the bus trims does not count against the limit.
        text = "x" * broadcast.MAX_TEXT_CHARS + "\n"
        reply = client.post("/api/assistant/broadcast", json={"text": text, "workspace_ids": _ids(made)})
        assert reply.status_code == 200, reply.text
        assert [t["outcome"] for t in reply.json()["targets"] if t["running"]] == [broadcast.DELIVERED]
    finally:
        planes[0].stop()
