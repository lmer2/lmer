"""The platform's send-now (issue #783): routes, scope, and what reaches the supervisor."""
from __future__ import annotations

import socket
import time

import pytest
from fastapi.testclient import TestClient

from lmer_cli import comms as bus
from lmer_cli import send_now as supervisor_send_now
from lmer_cli import supervisor
from lmer_cli.harness import send_now_profile
from lmer_platform import api, assistant, authority, comms, config, projects, session_io, store
from tests.conftest import strip_lmer_env
from tests.test_platform_comms import BUS_TOKEN, SECRET, auth, bearer, live_session
from tests.test_platform_project_transports import transport_host  # noqa: F401
from tests.test_platform_projects import fleet  # noqa: F401
from tests.test_run_limits_routes import COLLABORATOR, _spawn, _taken_request


@pytest.fixture(autouse=True)
def _clean_lmer_env(monkeypatch):
    strip_lmer_env(monkeypatch)


@pytest.fixture
def platform_root(tmp_path, monkeypatch):
    root = tmp_path / "platform"
    monkeypatch.setattr(store, "PLATFORM_DIR", str(root))
    return root


@pytest.fixture
def client(platform_root):
    return TestClient(api.create_app(config.load(), SECRET))


class Plane:
    """A supervisor app with a bus and a send-now press, on a loopback port."""

    def __init__(self, tmp_path, *, press=None, queued=None, with_send_now=True):
        self.log = bus.MessageLog("s-bus-1", str(tmp_path / "messages.jsonl"))
        self.sink: list[bytes] = []
        self.presses = 0
        self.outcome = press or {"pressed": True, "released": True}

        def write_input(data: bytes) -> int:
            self.sink.append(bytes(data))
            return len(data)

        def do_press():
            self.presses += 1
            return self.outcome

        self.output = supervisor.OutputBuffer(limit=4096)
        app = supervisor._build_fastapi_app(
            self.output, write_input, BUS_TOKEN, comms=self.log,
            send_now=do_press if with_send_now else None, queued=queued,
        )
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self._thread, self._shutdown = supervisor._start_fastapi_server(app, "127.0.0.1", self.port)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.02)

    def stop(self):
        self._shutdown()
        self._thread.join(timeout=3)


@pytest.fixture
def make_plane(tmp_path, platform_root):
    planes = []

    def make(**kwargs):
        plane = Plane(tmp_path, **kwargs)
        planes.append(plane)
        return plane

    yield make
    for plane in planes:
        plane.stop()


def _grant(monkeypatch, *scopes):
    monkeypatch.setattr(authority, "for_session", lambda _session: tuple(scopes))


class TestSendNowRoute:
    def test_the_operator_presses(self, client, make_plane):
        plane = make_plane()
        session = live_session(plane)
        resp = client.post(f"/api/sessions/{session}/send-now", headers=auth())
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"session": session, "pressed": True, "released": True}
        assert plane.presses == 1

    def test_a_refusal_is_a_409_with_its_reason(self, client, make_plane):
        reason = send_now_profile("codex").reason
        plane = make_plane(press=supervisor_send_now.refusal(reason))
        session = live_session(plane)
        resp = client.post(f"/api/sessions/{session}/send-now", headers=auth())
        assert resp.status_code == 409
        assert resp.json() == {"code": "send_now_refused", "reason": reason,
                               "detail": f"send-now refused: {reason}"}

    def test_the_assistant_needs_steer_on_a_worker(self, client, make_plane, monkeypatch):
        plane = make_plane()
        session = live_session(plane)
        minted = config.mint_assistant_credential()
        _grant(monkeypatch, "answer", "confirm")
        refused = client.post(f"/api/sessions/{session}/send-now", headers=bearer(minted))
        assert refused.status_code == 403
        assert "does not grant the assistant steer (it grants answer+confirm)" in refused.json()["detail"]
        assert plane.presses == 0
        _grant(monkeypatch, "steer")
        assert client.post(f"/api/sessions/{session}/send-now", headers=bearer(minted)).status_code == 200
        assert plane.presses == 1

    def test_a_connector_may_not(self, client, make_plane):
        plane = make_plane()
        session = live_session(plane)
        credential = config.mint_connector_credential("slack-bridge", "slack")
        resp = client.post(f"/api/sessions/{session}/send-now", headers=bearer(credential))
        assert resp.status_code == 403
        assert plane.presses == 0

    def test_a_supervisor_without_a_screen_model_says_so(self, client, make_plane):
        plane = make_plane(with_send_now=False)
        session = live_session(plane)
        resp = client.post(f"/api/sessions/{session}/send-now", headers=auth())
        assert resp.status_code == 409
        assert "cannot send now" in resp.json()["detail"]

    def test_an_image_without_the_route_is_too_old(self, monkeypatch):
        monkeypatch.setattr(session_io, "control_endpoint", lambda _s: object())
        monkeypatch.setattr(session_io, "_post", lambda *_a, **_k: session_io._ControlReply(404, {"detail": "Not Found"}))
        with pytest.raises(session_io.SendNowUnsupported, match="image is too old for send-now"):
            session_io.send_now("s-old")

    def test_the_press_gets_a_longer_budget_than_a_write(self, monkeypatch):
        seen = {}

        def post(_endpoint, path, body, *, timeout):
            seen.update(path=path, timeout=timeout)
            return session_io._ControlReply(200, {"pressed": True})

        monkeypatch.setattr(session_io, "control_endpoint", lambda _s: object())
        monkeypatch.setattr(session_io, "_post", post)
        assert session_io.send_now("s-1") == {"pressed": True}
        assert seen == {"path": "/send-now", "timeout": session_io.SEND_NOW_TIMEOUT_SECONDS}
        assert session_io.SEND_NOW_TIMEOUT_SECONDS > session_io.CONTROL_TIMEOUT_SECONDS


class TestSendWithNow:
    def test_the_message_reaches_the_bus_stamped(self, client, make_plane):
        plane = make_plane()
        session = live_session(plane)
        resp = client.post(f"/api/sessions/{session}/comms", json={
            "kind": "message", "text": "stop and read the review", "now": True,
        }, headers=auth())
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["message"]["meta"][bus.META_SEND_NOW] is True
        assert body["send_now"] == {"accepted": True}
        assert b"stop and read the review" in b"".join(plane.sink)

    def test_without_now_nothing_is_stamped(self, client, make_plane):
        plane = make_plane()
        session = live_session(plane)
        body = client.post(f"/api/sessions/{session}/comms", json={"kind": "message", "text": "hi"},
                           headers=auth()).json()
        assert bus.META_SEND_NOW not in body["message"]["meta"]
        assert "send_now" not in body

    def test_a_caller_cannot_set_the_stamp_through_meta(self, client, make_plane):
        plane = make_plane()
        session = live_session(plane)
        body = client.post(f"/api/sessions/{session}/comms", json={
            "kind": "message", "text": "hi", "meta": {bus.META_SEND_NOW: True, "keep": 1},
        }, headers=auth()).json()
        assert bus.META_SEND_NOW not in body["message"]["meta"]
        assert body["message"]["meta"]["keep"] == 1
        assert "send_now" not in body

    @pytest.mark.parametrize("extra, detail", [
        ({"kind": "note"}, "only a message can be sent now"),
        ({"ref": "r-1"}, "send-now does not take a ref"),
        ({"now": "yes"}, "'now' must be true or false"),
    ])
    def test_refused_shapes_send_nothing(self, client, make_plane, extra, detail):
        plane = make_plane()
        session = live_session(plane)
        resp = client.post(f"/api/sessions/{session}/comms", json={
            "kind": "message", "text": "x", "now": True, **extra,
        }, headers=auth())
        assert resp.status_code == 400
        assert resp.json()["detail"] == detail
        assert plane.log.read_since(0)[0] == []

    def test_the_assistant_needs_steer_for_now(self, client, make_plane, monkeypatch):
        plane = make_plane()
        session = live_session(plane)
        minted = config.mint_assistant_credential()
        _grant(monkeypatch, "answer")
        resp = client.post(f"/api/sessions/{session}/comms", json={"kind": "message", "text": "x", "now": True},
                           headers=bearer(minted))
        assert resp.status_code == 403
        assert plane.log.read_since(0)[0] == []
        _grant(monkeypatch, "steer")
        resp = client.post(f"/api/sessions/{session}/comms", json={
            "kind": "message", "text": "x", "now": True, "scope": ["steer"],
        }, headers=bearer(minted))
        assert resp.status_code == 200, resp.text
        assert resp.json()["send_now"] == {"accepted": True}

    def test_a_connector_may_not_send_now(self, client, make_plane):
        plane = make_plane()
        session = live_session(plane)
        credential = config.mint_connector_credential("slack-bridge", "slack")
        resp = client.post(f"/api/sessions/{session}/comms", json={"kind": "message", "text": "x", "now": True},
                           headers=bearer(credential))
        assert resp.status_code == 403
        assert plane.log.read_since(0)[0] == []
        assert plane.sink == []

    def test_the_assistant_needs_no_steer_on_its_own_session(self, client, make_plane, monkeypatch):
        """``_require_send_now``'s assistant-kind branch: Ratchet's own session needs no grant."""
        plane = make_plane()
        session = live_session(plane, kind=api.ASSISTANT_KIND)
        minted = config.mint_assistant_credential()
        _grant(monkeypatch)
        resp = client.post(f"/api/sessions/{session}/comms", json={"kind": "message", "text": "x", "now": True},
                           headers=bearer(minted))
        assert resp.status_code == 200, resp.text
        assert resp.json()["send_now"] == {"accepted": True}
        resp = client.post(f"/api/sessions/{session}/send-now", headers=bearer(minted))
        assert resp.status_code == 200, resp.text
        assert plane.presses == 1

    def test_an_image_that_ignores_it_is_reported(self, client, make_plane, monkeypatch):
        plane = make_plane()
        session = live_session(plane)
        append = plane.log.append

        def older_image(*args, send_now=False, **kwargs):
            return append(*args, **kwargs)

        monkeypatch.setattr(plane.log, "append", older_image)
        body = client.post(f"/api/sessions/{session}/comms", json={"kind": "message", "text": "x", "now": True},
                           headers=auth()).json()
        assert body["send_now"]["accepted"] is False
        assert "image is too old for send-now; delivered as a plain send" in body["send_now"]["reason"]


def test_a_callers_own_send_now_meta_never_reaches_an_older_image():
    """Review finding: an older supervisor keeps any meta key, so the daemon drops it."""
    assert api._caller_meta({"send_now": True, "keep": 1}, "message") == {"keep": 1}


class TestQueuedStatus:
    @pytest.mark.parametrize("value, expected", [(True, True), (False, False), (None, None), ("yes", None)])
    def test_queued_rides_with_the_activity_reading(self, value, expected):
        activity = session_io._activity_of({"idle_seconds": 1.0, "queued": value})
        assert activity["queued"] is expected

    def test_an_image_without_it_reads_unknown(self):
        assert session_io._activity_of({"idle_seconds": 1.0})["queued"] is None

    def test_the_supervisor_reports_it(self, client, make_plane):
        plane = make_plane(queued=lambda: True)
        session = live_session(plane)
        plane.output.append(b"working")
        assert session_io.session_activity(session)["queued"] is True


def test_a_legacy_digest_carries_only_the_assistants_own_send_now_notes(platform_root, monkeypatch):
    """#783 review: the operator's own --now note is its message's record, not news for Ratchet."""
    assert not projects.enabled()
    spooled = []
    monkeypatch.setattr(assistant, "notify", lambda note, kind="event", data=None: spooled.append(note) or True)
    hub = comms.CommsHub()

    def note(regarding, mine):
        return comms.FleetEvent(cursor=1, session="s-1", session_kind="worker", message={
            "id": f"n-{regarding}", "kind": "note", "text": f"Sent {regarding} now.",
            "source": {"channel": "platform", "ref": f"send-now:{regarding}"},
            "meta": {"regarding": regarding, "send_now_outcome": {"pressed": True}, "for_assistant": mine},
        })

    hub.queue_digest(note("m-operator", False))
    assert hub.flush_digests() == 0
    hub.queue_digest(note("m-ratchet", True))
    assert hub.flush_digests() == 1
    assert "m-ratchet" in spooled[0] and "m-operator" not in spooled[0]


def _send_now_actions(identity, session):
    with projects.database() as db:
        return [row["state"] for row in db.execute(
            "SELECT state FROM request_actions WHERE request_id=? AND path=? ORDER BY rowid",
            (identity, f"/api/sessions/{session}/send-now"))]


@pytest.mark.parametrize("refusal", [
    session_io.SendNowRefused("nothing queued on screen: claude is not showing a queued message"),
    session_io.SendNowUnsupported("session s cannot send now (no screen model)"),
    session_io.ControlUnavailable("session s has exited: there is no process left to type into"),
], ids=["refused", "unsupported", "dead-worker"])
def test_a_refusal_inside_a_request_stays_retryable(transport_host, fleet, monkeypatch, refusal):  # noqa: F811
    """#783 review round 2: Ratchet's send-now inside a conversation request.

    A refusal pressed nothing, so its action ends ``refused``, not uncertain, and
    the next send-now in the same request reaches the supervisor.
    """
    client, headers, identity = _taken_request(transport_host, fleet, COLLABORATOR)
    started = _spawn(client, headers, "busy-worker")
    assert started.status_code == 201, started.text
    worker = started.json()["session_id"]
    _grant(monkeypatch, "steer")
    calls = []

    def send_now(session):
        calls.append(session)
        if len(calls) == 1:
            raise refusal
        return {"pressed": True, "released": True}

    monkeypatch.setattr(session_io, "send_now", send_now)
    first = client.post(f"/api/sessions/{worker}/send-now", headers=headers)
    assert first.status_code == 409, first.text
    assert _send_now_actions(identity, worker) == ["refused"]
    second = client.post(f"/api/sessions/{worker}/send-now", headers=headers)
    assert second.status_code == 200, second.text
    assert second.json()["pressed"] is True
    assert calls == [worker, worker]
    assert _send_now_actions(identity, worker) == ["complete"]


def test_a_second_send_now_after_a_press_in_one_request_replays(transport_host, fleet, monkeypatch):  # noqa: F811
    """docs/SEND-NOW.md: the request action is keyed on route and body, so a press is not repeated."""
    client, headers, _identity = _taken_request(transport_host, fleet, COLLABORATOR)
    started = _spawn(client, headers, "busy-worker")
    assert started.status_code == 201, started.text
    worker = started.json()["session_id"]
    _grant(monkeypatch, "steer")
    calls = []
    monkeypatch.setattr(session_io, "send_now", lambda session: calls.append(session) or
                        {"pressed": True, "released": True})
    first = client.post(f"/api/sessions/{worker}/send-now", headers=headers)
    second = client.post(f"/api/sessions/{worker}/send-now", headers=headers)
    assert (first.status_code, second.status_code) == (200, 200)
    assert second.json() == first.json()
    assert calls == [worker]


def test_now_to_a_session_without_a_bus_inside_a_request_stays_retryable(transport_host, fleet,  # noqa: F811
                                                                         monkeypatch):
    """#783 review round 3: a --now the bus never took is refused, not uncertain."""
    client, headers, identity = _taken_request(transport_host, fleet, COLLABORATOR)
    started = _spawn(client, headers, "busy-worker")
    assert started.status_code == 201, started.text
    worker = started.json()["session_id"]
    _grant(monkeypatch, "steer")
    posts = []

    def no_bus(self, session, **_kwargs):
        posts.append(session)
        raise comms.NoBus(session)

    monkeypatch.setattr(comms.CommsHub, "post", no_bus)
    message = {"kind": "message", "text": "stop", "now": True, "scope": ["steer"]}
    for _attempt in range(2):
        refused = client.post(f"/api/sessions/{worker}/comms", json=message, headers=headers)
        assert refused.status_code == 409, refused.text
        assert "too old for send-now" in refused.json()["detail"]
    assert posts == [worker, worker], "the retry reached the bus again"
    with projects.database() as db:
        assert [row["state"] for row in db.execute(
            "SELECT state FROM request_actions WHERE request_id=? AND path=?",
            (identity, f"/api/sessions/{worker}/comms"))] == ["refused"]
