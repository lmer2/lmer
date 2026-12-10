"""``lmer-ctl send --now`` and ``lmer-ctl send-now`` (issue #783)."""
import json

import pytest

from lmer_platform import ctl
from tests.test_platform_ctl import BASE_URL, Recorder, Reply, build, ok, refused
from tests.conftest import strip_lmer_env


@pytest.fixture(autouse=True)
def _clean_lmer_env(monkeypatch):
    strip_lmer_env(monkeypatch)


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv(ctl.ENV_PLATFORM_URL, BASE_URL)
    monkeypatch.setenv(ctl.ENV_PLATFORM_CREDENTIAL, "test-secret")


def test_send_now_posts_to_its_route():
    call = build("send-now", "s-1")
    assert (call.method, call.path) == ("POST", "/api/sessions/s-1/send-now")


def test_send_with_now_asks_for_it_in_the_message():
    call = build("send", "s-1", "stop and read the review", "--now", "--scope", "steer")
    assert call.path == "/api/sessions/s-1/comms"
    assert call.body == {"kind": "message", "text": "stop and read the review", "scope": "steer", "now": True}


def test_send_without_now_sends_no_now_key():
    assert "now" not in build("send", "s-1", "carry on").body


@pytest.mark.parametrize("extra, words", [
    (("--no-newline",), "raw keystrokes (--no-newline) are not one"),
    (("--ref", "r-1"), "does not reach a peer project's session"),
    (("--generation", "3"), "does not reach a peer project's session"),
])
def test_now_is_refused_where_it_cannot_apply(configured, capsys, extra, words):
    transport = Recorder()
    error = refused(["send", "s-1", "x", "--now", *extra], transport, capsys)
    assert words in error["detail"]
    assert transport.calls == []


def test_a_refusal_prints_the_reason(configured, capsys):
    body = {"code": "send_now_refused", "reason": "nothing queued on screen",
            "detail": "send-now refused: nothing queued on screen"}
    error = refused(["send-now", "s-1"], Recorder(Reply(409, json.dumps(body))), capsys)
    assert error["status"] == 409
    assert error["body"]["reason"] == "nothing queued on screen"


def test_a_press_prints_the_outcome(configured, capsys):
    reply = {"session": "s-1", "pressed": True, "released": True}
    transport = Recorder(Reply(200, json.dumps(reply)))
    assert ok(["send-now", "s-1"], transport, capsys) == reply
    assert transport.calls[0]["method"] == "POST"
    assert transport.calls[0]["url"].endswith("/api/sessions/s-1/send-now")
