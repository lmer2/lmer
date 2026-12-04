"""Unlocking and locking the host scope by direct message (issue #754, T17).

The unlock is checked before admission: a host holder's code or `lock` never
becomes a request, is audited without its text, and is announced on the
platform and on the person's other transport. Transport clients are fakes.
"""
from __future__ import annotations

import asyncio
import os
import threading
import time
from types import SimpleNamespace

import pytest

from fastapi.testclient import TestClient

from lmer_cli import assistant_mentions
from lmer_platform import api, config, host_unlock, ingress, ingress_store, project_requests, projects, store, totp
from tests.test_assistant_mentions import DM, MATRIX_USER, ROOM, SLACK_USER, body
from tests.test_people_admission import _grant, host  # noqa: F401
from tests.test_platform_project_transports import _next, _post, transport_host  # noqa: F401
from tests.test_platform_projects import fleet  # noqa: F401

TRANSPORTS = pytest.mark.parametrize("transport", ["slack", "matrix"])
OTHER_ID = {"slack": MATRIX_USER, "matrix": SLACK_USER}


@pytest.fixture(autouse=True)
def fresh_unlocks(monkeypatch):
    unlocks = host_unlock.Unlocks()
    monkeypatch.setattr(host_unlock, "UNLOCKS", unlocks)
    return unlocks


@pytest.fixture
def sent(monkeypatch):
    messages = []
    monkeypatch.setattr(host_unlock.thread_access, "send_dm",
                        lambda recipient, text, **_kw: messages.append((recipient, text)) or {})
    return messages


def _enroll(key="robin"):
    enrollments = totp.Enrollments()
    secret = enrollments.begin(key, f"{key}@lmer")["secret"]
    enrollments.confirm(key, totp.code_at(secret, int(time.time() // totp.STEP_SECONDS) - 1))
    return secret


def _current(secret):
    return totp.code_at(secret, int(time.time() // totp.STEP_SECONDS))


def _dm(transport, host_fixture, text, *, suffix="next"):
    _client, transports, _alpha, _beta = host_fixture
    if transport == "matrix":
        transports["matrix"].direct_rooms.add(ROOM)
        return _next(body("matrix", dm=True, mention=False), text=text, suffix=suffix)
    return _next(body("slack", dm=True), text=text, suffix=suffix)


def _audit():
    return [(row["person"], row["event"], row["via"]) for row in host_unlock.audit_rows()]


def _requests():
    with projects.reader() as db:
        return db.execute("SELECT COUNT(*) FROM requests").fetchone()[0]


# --- the unlock state -------------------------------------------------------------------

def test_an_unlock_lapses_when_idle_and_a_request_keeps_it_open():
    now = [0.0]
    unlocks = host_unlock.Unlocks(clock=lambda: now[0])
    unlocks.unlock("robin", "slack")
    now[0] = host_unlock.IDLE_SECONDS - 1
    unlocks.touch("robin")
    now[0] += host_unlock.IDLE_SECONDS - 1
    assert unlocks.unlocked("robin"), "a request inside the idle window keeps it open"
    now[0] += 2
    assert not unlocks.unlocked("robin")
    assert unlocks.lapsed() == [("robin", "slack")], "listed until its lapse is recorded"
    unlocks.forget_lapsed("robin")
    assert unlocks.lapsed() == []


def test_twelve_hours_is_the_most_however_active():
    """Touched every 20 minutes, never idle: open a second before twelve hours,
    closed at twelve hours."""
    twelve_hours = 12 * 60 * 60  # the spec's figure, not the constant under test
    now = [0.0]
    unlocks = host_unlock.Unlocks(clock=lambda: now[0])
    unlocks.unlock("robin", "slack")
    while now[0] + 20 * 60 < twelve_hours - 1:
        now[0] += 20 * 60
        unlocks.touch("robin")
    now[0] = twelve_hours - 1
    assert unlocks.unlocked("robin")
    now[0] = twelve_hours
    assert not unlocks.unlocked("robin")


def test_the_limits_are_measured_on_a_monotonic_clock():
    assert host_unlock.Unlocks()._clock is time.monotonic


def test_lock_ends_it_and_a_new_daemon_starts_locked():
    unlocks = host_unlock.Unlocks()
    unlocks.unlock("robin", "slack")
    assert unlocks.peek("robin") == ("open", "slack")
    unlocks.lock("robin")
    assert not unlocks.unlocked("robin") and unlocks.peek("robin") is None
    unlocks.unlock("robin", "slack")
    assert not host_unlock.Unlocks().unlocked("robin")


# --- the direct message ----------------------------------------------------------------

@TRANSPORTS
def test_a_host_holders_code_unlocks_and_is_never_admitted(host, transport, sent):
    client = host[0]
    _grant("robin", "any", scopes=("converse", "host"))
    secret = _enroll()
    result = _post(client, _dm(transport, host, _current(secret)))
    assert result["status"] == "host_unlocked"
    assert host_unlock.UNLOCKS.unlocked("robin")
    assert _requests() == 0, "the code never became a request"
    assert _audit() == [("robin", "unlocked", transport)]
    events = [event for event in store.read_events() if event["type"] == "host_unlocked"]
    assert events and events[-1]["data"] == {"person": "robin", "via": transport}
    assert [recipient for recipient, _text in sent] == [OTHER_ID[transport]]


@TRANSPORTS
def test_a_wrong_or_used_code_is_refused_and_audited(host, transport, sent):
    client = host[0]
    _grant("robin", "any", scopes=("converse", "host"))
    secret = _enroll()
    code = _current(secret)
    assert _post(client, _dm(transport, host, code))["status"] == "host_unlocked"
    host_unlock.UNLOCKS.lock("robin")
    assert _post(client, _dm(transport, host, code, suffix="again"))["status"] == "host_used"
    assert not host_unlock.UNLOCKS.unlocked("robin")
    assert _audit()[0] == ("robin", "unlock_reused", transport)
    assert _post(client, _dm(transport, host, "000000" if code != "000000" else "111111",
                             suffix="wrong"))["status"] == "host_refused"
    assert _audit()[0] == ("robin", "unlock_refused", transport)


@TRANSPORTS
def test_lock_ends_the_unlock_at_once(host, transport, sent):
    client = host[0]
    _grant("robin", "any", scopes=("converse", "host"))
    host_unlock.UNLOCKS.unlock("robin", transport)
    assert _post(client, _dm(transport, host, " Lock "))["status"] == "host_locked"
    assert not host_unlock.UNLOCKS.unlocked("robin")
    assert _audit() == [("robin", "locked", transport)]


@TRANSPORTS
def test_someone_without_host_gets_ordinary_dm_handling(host, transport, sent):
    client = host[0]
    _grant("robin", "any", scopes=("converse",))
    _enroll()
    assert _post(client, _dm(transport, host, "123456"))["status"] == "ignored"
    assert _audit() == [] and not sent


def test_a_threaded_dm_reply_is_not_an_unlock(host, sent):
    client = host[0]
    _grant("robin", "any", scopes=("converse", "host"))
    secret = _enroll()
    threaded = body("slack", threaded=True, dm=True)
    threaded = _next(threaded, text=_current(secret))
    assert not _post(client, threaded)["status"].startswith("host_")
    assert not host_unlock.UNLOCKS.unlocked("robin")


def test_a_lapse_is_audited_and_announced(host, sent):
    _grant("robin", "any", scopes=("converse", "host"))
    now = [0.0]
    unlocks = host_unlock.Unlocks(clock=lambda: now[0])
    unlocks.unlock("robin", "slack")
    now[0] = host_unlock.IDLE_SECONDS
    assert host_unlock.sweep(unlocks) == ["robin"]
    assert _audit() == [("robin", "lapsed", "slack")]
    assert [event["data"] for event in store.read_events() if event["type"] == "host_lapsed"] == [
        {"person": "robin", "via": "slack"}]
    assert [recipient for recipient, _text in sent] == [MATRIX_USER]


def test_the_ingress_store_forgets_an_unlock_message_once_handled(host, sent):
    _client, transports, _alpha, _beta = host
    _grant("robin", "any", scopes=("converse", "host"))
    secret = _enroll()
    event = _dm("slack", host, _current(secret))["event"]
    identity = ingress_store.receive("slack", DM, event)
    component = ingress.Ingress(env={**os.environ, assistant_mentions.ENABLED_ENV: "true"})
    asyncio.run(component._replay("slack", transports["slack"]))
    assert host_unlock.UNLOCKS.unlocked("robin")
    with ingress_store.reader() as db:
        assert db.execute("SELECT event FROM inbox WHERE id=?", (identity,)).fetchone()[0] is None
    assert project_requests.listing() == []


# --- review round: throttling, ordering, lapses, Matrix I/O --------------------------------

def test_too_many_wrong_codes_stop_codes_being_checked_and_each_is_announced(host, sent):
    client = host[0]
    _grant("robin", "any", scopes=("converse", "host"))
    secret = _enroll()
    right = _current(secret)
    wrong = [code for code in (f"{n:06d}" for n in range(1000)) if code != right][:host_unlock.WRONG_LIMIT]
    for index, code in enumerate(wrong):
        assert _post(client, _dm("slack", host, code, suffix=f"w{index}"))["status"] == "host_refused"
    assert _post(client, _dm("slack", host, right, suffix="right"))["status"] == "host_blocked"
    assert not host_unlock.UNLOCKS.unlocked("robin")
    events = [event["type"] for event in store.read_events() if event["type"].startswith("host_")]
    assert events.count("host_unlock_refused") == host_unlock.WRONG_LIMIT and "host_stopped" in events
    assert len(sent) == host_unlock.WRONG_LIMIT + 1, "each wrong code and the stop reach the holder"


def test_a_run_of_wrong_codes_never_pushes_an_unlock_out_of_the_audit_view(host):
    _grant("robin", "any", scopes=("converse", "host"))
    host_unlock.audit("robin", "unlocked", via="slack")
    for _guess in range(host_unlock.AUDIT_LIMIT + 10):
        host_unlock.audit("robin", "unlock_refused", via="slack")
    rows = host_unlock.audit_rows()
    assert [row["event"] for row in rows].count("unlock_refused") == host_unlock.AUDIT_REFUSAL_LIMIT
    assert rows[-1]["event"] == "unlocked"


def test_an_unlock_whose_audit_row_cannot_be_written_does_not_happen(host, sent, monkeypatch):
    client = host[0]
    _grant("robin", "any", scopes=("converse", "host"))
    secret = _enroll()

    def broken(person, event, **_kw):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(host_unlock, "audit", broken)
    assert _post(client, _dm("slack", host, _current(secret)))["status"] == "host_unrecorded"
    assert not host_unlock.UNLOCKS.unlocked("robin")
    assert [text for _recipient, text in sent] == [host_unlock._SAID["unlock_unrecorded"][1]]


def test_a_lapse_whose_row_fails_stays_for_the_next_sweep_and_others_are_recorded(host, sent, monkeypatch):
    _grant("robin", "any", scopes=("converse", "host"))
    now = [0.0]
    unlocks = host_unlock.Unlocks(clock=lambda: now[0])
    unlocks.unlock("alex", "slack")
    unlocks.unlock("robin", "slack")
    now[0] = host_unlock.IDLE_SECONDS
    real = host_unlock.audit

    def audit(person, event, **kwargs):
        if person == "alex":
            raise RuntimeError("database is locked")
        return real(person, event, **kwargs)

    monkeypatch.setattr(host_unlock, "audit", audit)
    assert host_unlock.sweep(unlocks) == ["robin"]
    assert unlocks.lapsed() == [("alex", "slack")], "kept for the next sweep"
    monkeypatch.setattr(host_unlock, "audit", real)
    assert host_unlock.sweep(unlocks) == ["alex"]


def test_a_lapse_no_sweep_saw_is_recorded_before_a_lock_or_a_new_unlock(host, sent, monkeypatch):
    client = host[0]
    _grant("robin", "any", scopes=("converse", "host"))
    secret = _enroll()
    now = [time.time()]
    unlocks = host_unlock.Unlocks(clock=lambda: now[0])
    monkeypatch.setattr(host_unlock, "UNLOCKS", unlocks)
    unlocks.unlock("robin", "slack")
    now[0] += host_unlock.IDLE_SECONDS
    assert _post(client, _dm("slack", host, "lock"))["status"] == "host_locked"
    unlocks.unlock("robin", "matrix")
    now[0] += host_unlock.IDLE_SECONDS
    assert _post(client, _dm("slack", host, _current(secret), suffix="again"))["status"] == "host_unlocked"
    assert [event for _person, event, _via in reversed(_audit())] == ["lapsed", "lapsed", "unlocked"]


def test_matrix_room_checks_wait_until_the_sender_holds_host(host, sent, monkeypatch):
    client, transports, _alpha, _beta = host
    _grant("robin", "any", scopes=("converse",))
    checked = []
    real = transports["matrix"].is_direct_room
    monkeypatch.setattr(transports["matrix"], "is_direct_room", lambda room: checked.append(room) or real(room))
    monkeypatch.setattr(host_unlock.dm_parents, "known_conversation",
                        lambda *_a: pytest.fail("the DM registry was read for someone without host"))
    for index, word in enumerate(("lock", "123456")):
        _post(client, _dm("matrix", host, word, suffix=f"m{index}"))
    assert checked == [], "no homeserver call for someone without host"
    assert _audit() == []


def test_an_admitted_request_keeps_an_unlock_open(host, sent, monkeypatch):
    client = host[0]
    _grant("robin", "any", scopes=("converse", "host"))
    now = [0.0]
    unlocks = host_unlock.Unlocks(clock=lambda: now[0])
    monkeypatch.setattr(host_unlock, "UNLOCKS", unlocks)
    unlocks.unlock("robin", "slack")
    now[0] = host_unlock.IDLE_SECONDS - 1
    mention = _next(body("slack"), text="<@UBOT> status please", suffix="mention")
    assert _post(client, mention)["status"] == "accepted"
    now[0] += host_unlock.IDLE_SECONDS - 1
    assert unlocks.unlocked("robin")


def test_the_daemon_sweeps_lapsed_unlocks_while_it_runs(fleet, monkeypatch):
    swept = []
    monkeypatch.setattr(api, "HOST_SWEEP_SECONDS", 0.01)
    monkeypatch.setattr(host_unlock, "sweep", lambda *_a: swept.append(1) or [])
    app = api.create_app(fleet, config.ensure_secret(fleet), state_builder=lambda *_a, **_k: {"runs": []})
    with TestClient(app):
        deadline = time.monotonic() + 5
        while not swept and time.monotonic() < deadline:
            time.sleep(0.01)
    assert swept


# --- review round 2: rows before changes, final outcomes, ends ----------------------------

def test_a_lock_whose_row_cannot_be_written_leaves_the_unlock_for_the_replay(host, sent, monkeypatch):
    client = host[0]
    _grant("robin", "any", scopes=("converse", "host"))
    host_unlock.UNLOCKS.unlock("robin", "slack")
    real = host_unlock.audit

    def broken(person, event, **_kw):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(host_unlock, "audit", broken)
    with pytest.raises(Exception):
        client.post("/api/assistant/requests", json=_dm("slack", host, "lock"))
    assert host_unlock.UNLOCKS.unlocked("robin"), "still open, so the replay has something to end"
    monkeypatch.setattr(host_unlock, "audit", real)
    assert _post(client, _dm("slack", host, "lock"))["status"] == "host_locked"
    assert _audit() == [("robin", "locked", "slack")]


def test_a_right_code_whose_row_fails_is_final_and_never_replayed_as_a_wrong_one(host, sent, monkeypatch):
    _client, transports, _alpha, _beta = host
    _grant("robin", "any", scopes=("converse", "host"))
    secret = _enroll()
    real = host_unlock.audit

    def audit(person, event, **kwargs):
        if event == "unlocked":
            raise RuntimeError("database is locked")
        return real(person, event, **kwargs)

    monkeypatch.setattr(host_unlock, "audit", audit)
    event = _dm("slack", host, _current(secret))["event"]
    identity = ingress_store.receive("slack", DM, event)
    component = ingress.Ingress(env={**os.environ, assistant_mentions.ENABLED_ENV: "true"})
    for _replay in range(3):
        asyncio.run(component._replay("slack", transports["slack"]))
    assert not host_unlock.UNLOCKS.unlocked("robin")
    assert _audit() == [], "no wrong code, no stop"
    assert [text for _recipient, text in sent] == [host_unlock._SAID["unlock_unrecorded"][1]], (
        "told once that the right code could not be recorded, never alarmed")
    assert not host_unlock.stopped("robin")
    with ingress_store.reader() as db:
        assert db.execute("SELECT event FROM inbox WHERE id=?", (identity,)).fetchone()[0] is None


def test_a_removed_person_s_unlock_ends_as_its_own_event_and_is_announced(host, sent):
    _grant("robin", "any", scopes=("converse", "host"))
    host_unlock.UNLOCKS.unlock("robin", "slack")
    host_unlock.forget("robin")
    assert not host_unlock.UNLOCKS.unlocked("robin")
    assert _audit() == [("robin", "ended_removed", "slack")]
    assert [event["type"] for event in store.read_events()][-1] == "host_ended_removed"


def test_lock_from_someone_whose_host_is_gone_ends_the_unlock_and_is_never_a_request(host, sent):
    client = host[0]
    _grant("robin", "any", scopes=("converse",))
    host_unlock.UNLOCKS.unlock("robin", "slack")  # left open, as if host went without ending it
    assert _post(client, _dm("slack", host, "lock"))["status"] == "host_locked"
    assert not host_unlock.UNLOCKS.unlocked("robin") and _audit() == [("robin", "locked", "slack")]
    assert _post(client, _dm("slack", host, "lock", suffix="again"))["status"] == "ignored"
    assert _requests() == 0


# --- review round 3: unrecorded is told, resends are not guesses, one lapse ----------------

def test_a_right_code_that_could_not_be_recorded_is_reported_to_the_holder(host, sent, monkeypatch):
    client = host[0]
    _grant("robin", "any", scopes=("converse", "host"))
    secret = _enroll()
    real = host_unlock.audit

    def audit(person, event, **kwargs):
        if event == "unlocked":
            raise RuntimeError("database is locked")
        return real(person, event, **kwargs)

    monkeypatch.setattr(host_unlock, "audit", audit)
    assert _post(client, _dm("slack", host, _current(secret)))["status"] == "host_unrecorded"
    events = [event for event in store.read_events() if event["type"] == "host_unlock_unrecorded"]
    assert events and events[-1]["data"] == {"person": "robin", "via": "slack"}
    ((recipient, text),) = sent
    assert recipient == MATRIX_USER
    assert "right" in text and "still locked" in text and "next code" in text


def test_resending_an_accepted_code_is_not_a_guess(host, sent):
    client = host[0]
    _grant("robin", "any", scopes=("converse", "host"))
    secret = _enroll()
    code = _current(secret)
    assert _post(client, _dm("slack", host, code))["status"] == "host_unlocked"
    announced = len(sent)
    for index in range(host_unlock.WRONG_LIMIT + 1):
        assert _post(client, _dm("slack", host, code, suffix=f"r{index}"))["status"] == "host_used"
    assert not host_unlock.stopped("robin")
    assert len(sent) == announced, "no wrong-code alarm"
    assert not [event for event in store.read_events() if event["type"] in ("host_unlock_refused", "host_stopped")]
    assert [event for _person, event, _via in _audit()].count("unlock_reused") == host_unlock.WRONG_LIMIT + 1


def test_an_unswept_lapse_is_recorded_once_even_when_the_new_unlock_is_not(host, sent, monkeypatch):
    client = host[0]
    _grant("robin", "any", scopes=("converse", "host"))
    secret = _enroll()
    now = [0.0]
    unlocks = host_unlock.Unlocks(clock=lambda: now[0])
    monkeypatch.setattr(host_unlock, "UNLOCKS", unlocks)
    unlocks.unlock("robin", "matrix")
    now[0] = host_unlock.IDLE_SECONDS
    real = host_unlock.audit

    def audit(person, event, **kwargs):
        if event == "unlocked":
            raise RuntimeError("database is locked")
        return real(person, event, **kwargs)

    monkeypatch.setattr(host_unlock, "audit", audit)
    assert _post(client, _dm("slack", host, _current(secret)))["status"] == "host_unrecorded"
    monkeypatch.setattr(host_unlock, "audit", real)
    assert host_unlock.sweep(unlocks) == []
    assert [event for _person, event, _via in _audit()] == ["lapsed"]


# --- the wrong-code stop lasts until the operator clears it (spec section 9, amended) -------

@pytest.fixture
def clock(monkeypatch):
    """Host unlock's clocks, moved by hand: the wall clock its audit and window
    use, and the unlocks' own clock (which held the count before the stop was kept)."""
    now = [time.time()]
    monkeypatch.setattr(host_unlock, "_wall", lambda: now[0], raising=False)
    monkeypatch.setattr(host_unlock, "UNLOCKS", host_unlock.Unlocks(clock=lambda: now[0]))
    return now


def _wrong_codes(client, host_fixture, secret, count, *, start=0):
    right = _current(secret)
    wrong = [code for code in (f"{n:06d}" for n in range(1000)) if code != right]
    for index in range(start, start + count):
        assert _post(client, _dm("slack", host_fixture, wrong[index], suffix=f"w{index}"))["status"] == "host_refused"


def test_a_stop_outlasts_its_window_and_a_right_code_is_not_even_checked(host, sent, clock, monkeypatch):
    client = host[0]
    _grant("robin", "any", scopes=("converse", "host"))
    secret = _enroll()
    _wrong_codes(client, host, secret, host_unlock.WRONG_LIMIT)
    clock[0] += host_unlock.WRONG_WINDOW_SECONDS + 60
    checked = []
    monkeypatch.setattr(totp, "check", lambda *args, **_kw: checked.append(args) or totp.OK)
    assert _post(client, _dm("slack", host, _current(secret), suffix="right"))["status"] == "host_blocked"
    assert checked == [], "a code sent during a stop is not checked"
    assert not host_unlock.UNLOCKS.unlocked("robin")


def test_a_restart_keeps_the_stop(host, sent, monkeypatch):
    client = host[0]
    _grant("robin", "any", scopes=("converse", "host"))
    secret = _enroll()
    _wrong_codes(client, host, secret, host_unlock.WRONG_LIMIT)
    monkeypatch.setattr(host_unlock, "UNLOCKS", host_unlock.Unlocks())  # what a restart leaves
    assert _post(client, _dm("slack", host, _current(secret), suffix="right"))["status"] == "host_blocked"
    assert not host_unlock.UNLOCKS.unlocked("robin")


def test_a_restart_does_not_reset_the_count(host, sent, monkeypatch):
    client = host[0]
    _grant("robin", "any", scopes=("converse", "host"))
    secret = _enroll()
    _wrong_codes(client, host, secret, host_unlock.WRONG_LIMIT - 1)
    monkeypatch.setattr(host_unlock, "UNLOCKS", host_unlock.Unlocks())
    _wrong_codes(client, host, secret, 1, start=host_unlock.WRONG_LIMIT - 1)
    assert _post(client, _dm("slack", host, _current(secret), suffix="right"))["status"] == "host_blocked"


def test_the_operator_is_told_of_a_stop_and_the_holder_what_to_do(host, sent):
    client = host[0]
    _grant("robin", "any", scopes=("converse", "host"))
    secret = _enroll()
    _wrong_codes(client, host, secret, host_unlock.WRONG_LIMIT)
    events = [event for event in store.read_events() if event["type"] == "host_stopped"]
    assert len(events) == 1 and events[0]["data"] == {"person": "robin", "via": "slack"}
    assert "People and access" in events[0]["note"]
    assert client.get("/api/health").json()["access"]["host_stopped"] == ["robin"]
    assert "Ask the operator" in sent[-1][1] and sent[-1][0] == MATRIX_USER
    assert [event for _person, event, _via in _audit()][:2] == ["stopped", "unlock_refused"]

    assert client.delete("/api/people/robin/host-stop").status_code == 200
    assert client.get("/api/health").json()["access"]["host_stopped"] == []
    assert [event["type"] for event in store.read_events()][-1] == "host_stop_cleared"
    assert "checked again" in sent[-1][1]
    assert _post(client, _dm("slack", host, _current(secret), suffix="right"))["status"] == "host_unlocked"


def test_a_clear_whose_row_cannot_be_written_leaves_the_stop(host, sent, monkeypatch):
    client = host[0]
    _grant("robin", "any", scopes=("converse", "host"))
    secret = _enroll()
    _wrong_codes(client, host, secret, host_unlock.WRONG_LIMIT)
    told = len(sent)
    real = host_unlock.audit

    def audit(person, event, **kw):
        if event == "stop_cleared":
            raise OSError("disk full")
        return real(person, event, **kw)

    monkeypatch.setattr(host_unlock, "audit", audit)
    with pytest.raises(OSError):
        host_unlock.clear_stop("robin")
    assert host_unlock.stopped("robin") and len(sent) == told


def test_a_slack_and_a_matrix_code_at_the_same_moment_are_checked_one_after_the_other(host, sent, monkeypatch):
    """At one wrong code from the limit, two codes checked at once must not both
    get past the stop: the second waits for the first, then meets the stop."""
    client = host[0]
    _grant("robin", "any", scopes=("converse", "host"))
    secret = _enroll()
    _wrong_codes(client, host, secret, host_unlock.WRONG_LIMIT - 1)
    right = _current(secret)
    wrong = [code for code in (f"{n:06d}" for n in range(1000)) if code != right]
    real, calls, inside, second = totp.check, [], threading.Event(), threading.Event()

    def check(person, code, now=None):
        calls.append(code)
        if len(calls) == 1:
            inside.set()
            second.wait(2.0)  # the other transport's chance to reach the check
        else:
            second.set()
        return real(person, code, now)

    monkeypatch.setattr(totp, "check", check)
    results = {}
    slack_event = _dm("slack", host, wrong[host_unlock.WRONG_LIMIT], suffix="race-slack")["event"]
    matrix_event = _dm("matrix", host, right, suffix="race-matrix")["event"]
    direct = SimpleNamespace(is_direct_room=lambda _room: True)
    first = threading.Thread(target=lambda: results.update(
        slack=host_unlock.intercept("slack", DM, slack_event, os.environ)))
    first.start()
    assert inside.wait(5.0)
    other = threading.Thread(target=lambda: results.update(
        matrix=host_unlock.intercept("matrix", ROOM, matrix_event, os.environ, client=direct)))
    other.start()
    first.join(10.0)
    other.join(10.0)
    assert len(calls) == 1, "the second code was not checked while the first was"
    assert results == {"slack": {"status": "host_refused"}, "matrix": {"status": "host_blocked"}}
    assert not host_unlock.UNLOCKS.unlocked("robin")


# --- review round 3: the count, removal, the lock around ends, unchecked codes ----------------

def test_an_unlock_between_wrong_codes_does_not_restart_the_count(host, sent):
    """Spec section 9: five wrong codes within 15 minutes, whatever came between."""
    client = host[0]
    _grant("robin", "any", scopes=("converse", "host"))
    secret = _enroll()
    _wrong_codes(client, host, secret, host_unlock.WRONG_LIMIT - 1)
    assert _post(client, _dm("matrix", host, _current(secret), suffix="holder"))["status"] == "host_unlocked"
    _wrong_codes(client, host, secret, 1, start=host_unlock.WRONG_LIMIT - 1)
    assert host_unlock.stopped("robin")
    assert [event for _person, event, _via in _audit()][0] == "stopped"


def test_removing_a_person_clears_their_stop_and_count_so_a_re_added_key_starts_clean(host, sent):
    client = host[0]
    _grant("robin", "any", scopes=("converse", "host"))
    secret = _enroll()
    _wrong_codes(client, host, secret, host_unlock.WRONG_LIMIT)
    assert client.get("/api/health").json()["access"]["host_stopped"] == ["robin"]
    assert client.delete("/api/people/robin").status_code == 200
    assert client.get("/api/health").json()["access"]["host_stopped"] == []
    assert not host_unlock.stopped("robin") and host_unlock._wrong_codes("robin") == 0
    assert ("robin", "codes_reset", "removed") in _audit()


def test_a_re_added_key_does_not_inherit_wrong_codes_short_of_a_stop(host, sent):
    client = host[0]
    _grant("robin", "any", scopes=("converse", "host"))
    secret = _enroll()
    _wrong_codes(client, host, secret, host_unlock.WRONG_LIMIT - 1)
    host_unlock.forget("robin")
    assert host_unlock._wrong_codes("robin") == 0
    host_unlock.audit("robin", "unlock_refused", via="slack")
    assert not host_unlock.stopped("robin")


def test_a_code_removed_while_a_right_one_is_checked_opens_nothing(host, sent, monkeypatch):
    client = host[0]
    _grant("robin", "any", scopes=("converse", "host"))
    secret = _enroll()
    real = totp.check

    def check(person, code, now=None):
        result = real(person, code, now)
        totp.remove(person)  # the operator's DELETE …/totp lands between the check and the unlock
        return result

    monkeypatch.setattr(totp, "check", check)
    assert _post(client, _dm("slack", host, _current(secret)))["status"] == "host_withdrawn"
    assert not host_unlock.UNLOCKS.unlocked("robin")
    assert "unlocked" not in [event for _person, event, _via in _audit()]


def test_a_sweep_that_saw_a_lapse_already_recorded_by_a_code_check_records_nothing(sent):
    now = [0.0]
    unlocks = host_unlock.Unlocks(clock=lambda: now[0])
    unlocks.unlock("robin", "slack")
    # The sweep's snapshot is from before a code check recorded the lapse and unlocked again.
    unlocks.lapsed = lambda: [("robin", "slack")]
    assert host_unlock.sweep(unlocks) == []
    assert unlocks.unlocked("robin") and _audit() == [] and sent == []


def test_ending_an_unlock_waits_for_a_code_check_in_flight():
    unlocks = host_unlock.Unlocks()
    unlocks.unlock("robin", "slack")
    with host_unlock._CHECKING:
        ender = threading.Thread(target=host_unlock.end, args=("robin", "ended_code_removed", unlocks))
        ender.start()
        ender.join(0.5)
        assert ender.is_alive(), "end() runs only once the code check is done"
        assert unlocks.unlocked("robin")
    ender.join(10.0)
    assert not unlocks.unlocked("robin")


@pytest.mark.parametrize("failing", ["stopped", "_wrong_codes"])
def test_a_code_that_could_not_be_checked_is_final_and_never_counted(host, sent, monkeypatch, failing):
    client = host[0]
    _grant("robin", "any", scopes=("converse", "host"))
    secret = _enroll()

    def broken(*_args, **_kw):
        raise OSError("database is locked")

    monkeypatch.setattr(host_unlock, failing, broken)
    assert _post(client, _dm("slack", host, _current(secret)))["status"] == "host_unchecked"
    assert not host_unlock.UNLOCKS.unlocked("robin") and _audit() == []
    ((recipient, text),) = sent
    assert recipient == MATRIX_USER and "could not be checked" in text
