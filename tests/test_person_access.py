"""The connectors' question to the daemon about a poster (issue #754, T13)."""
from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from lmer_cli import comms, person_access
from lmer_platform import client as platform_client
from lmer_platform import ctl, grants, projects, store
from tests.conftest import strip_lmer_env


def _reply(status, body=None):
    return SimpleNamespace(status_code=status, json=lambda: body or {})


@pytest.fixture
def daemon(monkeypatch):
    calls = []
    state = {"reply": _reply(200, {"active": True, "person": "robin", "scopes": ["steer", "converse"], "open": False})}
    monkeypatch.setattr(person_access, "local_endpoint", lambda: object())
    monkeypatch.setattr(person_access, "_grants_active", lambda: True)

    def request(endpoint, call, *, timeout):
        calls.append(call)
        if isinstance(state["reply"], Exception):
            raise state["reply"]
        return state["reply"]

    monkeypatch.setattr(platform_client, "request", request)
    return state, calls


def test_a_granted_poster_comes_back_canonical(daemon):
    _state, calls = daemon
    access = person_access.poster("slack", "U1", "C1", "1.0", "s1")
    assert (access.person, access.scopes, access.stamp) == ("robin", ("converse", "steer"), "converse+steer")
    assert access.relayed and not access.answers_operator_only
    assert calls[0].body == {"transport": "slack", "sender": "U1", "conversation": "C1", "root": "1.0", "session": "s1"}


@pytest.mark.parametrize("reply", [_reply(200, {"active": False}), _reply(404)])
def test_before_grants_or_on_an_older_daemon_nothing_changes(daemon, reply):
    daemon[0]["reply"] = reply
    assert person_access.poster("slack", "U1", "C1", "1.0", "s1") is None


def test_a_host_without_a_platform_changes_nothing(monkeypatch):
    monkeypatch.setattr(person_access, "local_endpoint", lambda: None)
    assert person_access.poster("slack", "U1", "C1", "1.0", "s1") is None


@pytest.mark.parametrize("reply", [_reply(500), platform_client.TransportError("down")])
def test_a_daemon_that_cannot_answer_holds_the_post(daemon, reply):
    daemon[0]["reply"] = reply
    with pytest.raises(person_access.PosterUnknown):
        person_access.poster("slack", "U1", "C1", "1.0", "s1")


@pytest.mark.parametrize("session", [None, ""])
def test_a_shell_launched_run_relays_as_before_once_grants_decide(daemon, session):
    """No platform session is a run launched from a shell: grants do not apply
    to it (#754), so nothing is asked and a 409 never holds its posts."""
    state, calls = daemon
    state["reply"] = _reply(409)
    assert person_access.poster("slack", "U1", "C1", "1.0", session) is None
    assert calls == []


@pytest.mark.parametrize("reply", [
    SimpleNamespace(status_code=200, json=lambda: (_ for _ in ()).throw(ValueError("not json"))),
    _reply(200, ["a list"]),
])
def test_an_answer_that_is_not_a_json_object_holds_the_post(daemon, reply):
    daemon[0]["reply"] = reply
    with pytest.raises(person_access.PosterUnknown):
        person_access.poster("slack", "U1", "C1", "1.0", "s1")


@pytest.mark.parametrize("asked, scopes, binds", [
    ("lifecycle", ("answer",), False), ("lifecycle", ("lifecycle",), True),
    ("steer", ("answer",), False), ("scope", ("steer",), True),
    ("confirm", ("answer",), True), ("answer", ("steer",), False),
])
def test_a_question_asked_with_a_kind_binds_only_from_the_scope_that_carries_it(asked, scopes, binds):
    question = {"meta": {comms.META_QUESTION_SCOPE: asked}}
    assert person_access.Access("robin", scopes, False).may_answer(question) is binds


def test_a_long_hold_is_warned_once_per_hold(caplog):
    now = [0.0]
    holds = person_access.Holds("slack_connector", clock=lambda: now[0])
    with caplog.at_level(logging.INFO, logger=person_access.__name__):
        for moment in (0.0, 299.0, 301.0, 900.0):
            now[0] = moment
            holds.held(RuntimeError("down"))
        holds.clear()
        now[0] = 1000.0
        holds.held(RuntimeError("down"))
    warned = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert warned == ["slack_connector_inbound_held_long seconds=301 reason=down"]


def test_an_open_connection_relays_someone_without_scopes_as_unverified():
    access = person_access.Access(None, (), True)
    assert access.relayed and access.meta() == {"person": "unverified", "person_authority": "none"}
    assert not person_access.Access(None, (), False).relayed


@pytest.mark.parametrize("argv, body", [
    (["threads", "connect", "s1", "https://x.slack.com/archives/C1/p1"], {"permalink": "https://x.slack.com/archives/C1/p1"}),
    (["threads", "connect", "--open", "s1", "https://x.slack.com/archives/C1/p1"],
     {"permalink": "https://x.slack.com/archives/C1/p1", "open": True}),
])
def test_threads_connect_sends_open_only_when_asked(argv, body):
    args = ctl.create_parser().parse_args(argv)
    assert args.call(args).body == body


def test_an_unreadable_secret_holds_the_post_rather_than_switching_grants_off(monkeypatch):
    def unreadable():
        raise PermissionError("secret: permission denied")

    monkeypatch.setattr(person_access, "local_endpoint", unreadable)
    monkeypatch.setattr(projects, "grants_active_on_disk", lambda: True)
    with pytest.raises(person_access.PosterUnknown):
        person_access.poster("slack", "U1", "C1", "1.0", "s1")


def test_a_scope_this_connector_does_not_know_gives_nothing(daemon):
    daemon[0]["reply"] = _reply(200, {"active": True, "person": "robin", "scopes": ["converse", "teleport"]})
    assert person_access.poster("slack", "U1", "C1", "1.0", "s1").scopes == ("converse",)


@pytest.mark.parametrize("operator_only, scopes, may", [
    (False, ("converse",), False), (False, ("answer",), True),
    (True, ("answer",), False), (True, ("operator",), True),
])
def test_may_answer_follows_the_question(operator_only, scopes, may):
    question = {"meta": {"operator_only": True}} if operator_only else {"meta": {}}
    assert person_access.Access("robin", scopes, False).may_answer(question) is may


def test_before_grants_no_daemon_is_asked(monkeypatch):
    """Spec section 7: before the first grant, today's behaviour holds, so a
    stopped daemon holds nothing. Read from the platform's own state."""
    monkeypatch.setattr(person_access, "local_endpoint", lambda: object())
    monkeypatch.setattr(projects, "grants_active_on_disk", lambda: False)
    monkeypatch.setattr(platform_client, "request", lambda *_a, **_k: pytest.fail("the daemon was asked"))
    assert person_access.poster("slack", "U1", "C1", "1.0", None) is None


def test_grants_state_that_cannot_be_read_holds_the_post(monkeypatch):
    def unreadable():
        raise OSError("database is locked")

    monkeypatch.setattr(person_access, "local_endpoint", lambda: object())
    monkeypatch.setattr(projects, "grants_active_on_disk", unreadable)
    with pytest.raises(person_access.PosterUnknown):
        person_access.poster("slack", "U1", "C1", "1.0", "s1")


@pytest.mark.parametrize("content", [None, "", "  \n"])
def test_once_grants_decide_a_missing_or_empty_secret_holds_the_post(monkeypatch, tmp_path, content):
    """The grants state is read first: before grants the secret does not
    matter; after, no usable secret holds rather than relaying unstamped."""
    secret = tmp_path / "platform.secret"
    if content is not None:
        secret.write_text(content, encoding="utf-8")
    monkeypatch.setenv("LMER_PLATFORM_SECRET_FILE", str(secret))
    monkeypatch.setattr(projects, "grants_active_on_disk", lambda: False)
    assert person_access.poster("slack", "U1", "C1", "1.0", "s1") is None
    monkeypatch.setattr(projects, "grants_active_on_disk", lambda: True)
    with pytest.raises(person_access.PosterUnknown, match="missing or empty"):
        person_access.poster("slack", "U1", "C1", "1.0", "s1")


@pytest.fixture
def granted_platform(tmp_path, monkeypatch):
    strip_lmer_env(monkeypatch)
    monkeypatch.setattr(store, "PLATFORM_DIR", str(tmp_path / "platform"))
    projects.migrate()
    grants.add("robin", "any", ["converse"], known=["robin"])
    return projects.path()


def test_the_grants_read_leaves_a_database_from_another_build_as_it_is(granted_platform, monkeypatch):
    """A connector on another build than its daemon must not rewrite the
    database's schema version, as a full projects connection does."""
    with closing(sqlite3.connect(granted_platform)) as db:
        db.execute("PRAGMA user_version = 1")
    monkeypatch.setattr(person_access, "local_endpoint", lambda: object())
    monkeypatch.setattr(platform_client, "request", lambda *_a, **_k: _reply(
        200, {"active": True, "person": "robin", "scopes": ["converse"], "open": False}))
    assert person_access.poster("slack", "U1", "C1", "1.0", "s1").person == "robin"
    with closing(sqlite3.connect(granted_platform)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
