"""An HTTP request waits for ``projects.operation()`` only so long (#744 item 1A).

The lock serializes admission, moves and control, and some holds last a whole
launch or stop. A request that waits for it now gives up after
:data:`projects.ROUTE_OPERATION_WAIT_SECONDS` with a retryable 503 that applied
nothing; background callers still wait as long as it takes.
"""
import json
import subprocess
import sys
import threading
import time

from fastapi.testclient import TestClient
import pytest

from lmer_cli import assistant_mentions
from lmer_platform import api, client as platform_client, config, ctl, projects, runs, store
from tests.test_platform_ctl import Local
from tests.test_platform_projects import fleet  # noqa: F401

#: Generous: these bound a wait of a fraction of a second on a loaded host.
SLACK_SECONDS = 10.0


@pytest.fixture
def client(fleet):
    projects.migrate()
    app = api.create_app(fleet, config.ensure_secret(fleet), state_builder=lambda *_a, **_k: {
        "runs": [row.to_dict() for row in runs.list_tracked()], "sessions": [], "attention": [],
    })
    with TestClient(app, headers={"Authorization": f"Bearer {config.ensure_secret(fleet)}"}) as client:
        yield client


@pytest.fixture
def held():
    """Hold ``operation()`` in another thread until the test lets go."""
    entered, release = threading.Event(), threading.Event()

    def hold():
        with projects.operation():
            entered.set()
            release.wait(60)

    thread = threading.Thread(target=hold, daemon=True)
    thread.start()
    assert entered.wait(SLACK_SECONDS)
    yield release
    release.set()
    thread.join(SLACK_SECONDS)


def test_a_bounded_wait_gives_up_while_another_thread_holds_it(client, held):
    started = time.monotonic()
    with pytest.raises(projects.OperationBusy):
        with projects.operation(wait=0.2):
            pytest.fail("entered a held operation")
    assert 0.2 <= time.monotonic() - started < SLACK_SECONDS
    assert not projects.operation_held()


def test_a_bounded_wait_gives_up_while_another_process_holds_it(client):
    lock = store.platform_dir() / "project-operations.lock"
    holder = subprocess.Popen(
        [sys.executable, "-c", (
            "import fcntl, os, sys, time\n"
            "fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX)\n"
            "print('held', flush=True)\n"
            "time.sleep(60)\n"), str(lock)],
        stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        with pytest.raises(projects.OperationBusy):
            with projects.operation(wait=0.2):
                pytest.fail("entered an operation another process holds")
        # The bounded attempt left no lock or descriptor behind for this thread.
        assert not projects.operation_held()
    finally:
        holder.kill()
        holder.wait()
    with projects.operation(wait=SLACK_SECONDS):
        assert projects.operation_held()


def test_a_hold_this_thread_already_has_is_reentered_at_once(client, held):
    held.set()
    with projects.operation():
        with projects.operation(wait=0):
            assert projects.operation_held()


def test_an_unbounded_caller_still_waits_for_the_holder(client, held):
    threading.Timer(0.3, held.set).start()
    started = time.monotonic()
    with projects.operation():
        assert time.monotonic() - started >= 0.25


def test_a_route_arriving_while_it_is_held_is_a_retryable_503_that_applied_nothing(client, held, monkeypatch):
    monkeypatch.setattr(projects, "ROUTE_OPERATION_WAIT_SECONDS", 0.2)
    started = time.monotonic()
    refused = client.post("/api/projects", json={"name": "Alpha"})
    assert time.monotonic() - started < SLACK_SECONDS
    assert (refused.status_code, refused.headers.get("retry-after")) == (503, "2"), refused.text
    detail = refused.json()["detail"]
    assert (detail["code"], detail["retryable"]) == ("project_operation_busy", True)
    assert [row["name"] for row in projects.listing()] == ["General"]

    held.set()
    assert client.post("/api/projects", json={"name": "Alpha"}).status_code == 201


def test_ctl_resends_a_busy_change_and_it_applies_once(client, fleet, held, monkeypatch, capsys):
    monkeypatch.setattr(projects, "ROUTE_OPERATION_WAIT_SECONDS", 0.2)
    slept = []

    def sleep(seconds):
        slept.append(seconds)
        held.set()

    monkeypatch.setattr(ctl, "_sleep", sleep)
    monkeypatch.setenv(ctl.ENV_PLATFORM_URL, "http://testserver")
    monkeypatch.setenv(ctl.ENV_PLATFORM_CREDENTIAL, config.ensure_secret(fleet))
    code = ctl.main(["--workspace-id", projects.GENERAL, "orders", "set", "Busy orders"],
                    transport=Local(client))
    _out, err = capsys.readouterr()
    assert code == 0, err
    assert slept == [float(projects.BUSY_RETRY_AFTER_SECONDS)]
    assert json.loads(client.get("/api/assistant/instructions",
                                 params={"workspace_id": projects.GENERAL}).text)["instructions"] == "Busy orders"


def test_ctl_spells_the_busy_code_the_daemon_sends():
    assert ctl.PROJECT_OPERATION_BUSY == projects.OperationBusy().code


def test_ctl_does_not_resend_a_busy_reply_that_is_not_retryable():
    class Reply:
        status_code = 503
        headers = {"retry-after": "2"}
        text = json.dumps({"detail": {"code": "project_operation_busy", "retryable": False}})

    assert ctl._retry_after(Reply(), (ctl.PROJECT_OPERATION_BUSY,)) is None


def test_ctl_resends_a_busy_reply_from_any_change_but_a_rate_limited_one_only_from_spawn(monkeypatch):
    class Reply:
        status_code = 503
        headers = {"retry-after": "2"}

        def __init__(self, code):
            self.text = json.dumps({"detail": {"code": code, "retryable": True}})

    calls = []

    def answer(code):
        def send():
            calls.append(code)
            return Reply(code)
        return send

    monkeypatch.setattr(ctl, "_sleep", lambda _seconds: None)
    for code, expected in [(ctl.PROJECT_OPERATION_BUSY, ctl.BUSY_ATTEMPTS), (ctl.THREAD_CHECK_RATE_LIMITED, 1)]:
        calls.clear()
        _response, attempts, _elapsed = ctl._resending_rate_limited(answer(code), (ctl.PROJECT_OPERATION_BUSY,))
        assert attempts == expected == len(calls), code


class _Busy:
    """The daemon's busy 503 as it sends it at the shipped constants."""

    status_code = 503
    headers = {"retry-after": str(projects.BUSY_RETRY_AFTER_SECONDS)}

    def __init__(self, retryable=True):
        self.text = json.dumps({"detail": {"code": "project_operation_busy", "retryable": retryable}})

    def json(self):
        return json.loads(self.text)


class _Applied:
    status_code = 200
    headers = {}
    text = json.dumps({"status": "queued"})

    def json(self):
        return json.loads(self.text)


def _daemon(replies, now):
    """A send whose every answer takes the daemon's real bounded wait on the fake clock."""
    calls = []

    def send(*_args, **_kwargs):
        calls.append(1)
        now[0] += projects.ROUTE_OPERATION_WAIT_SECONDS + 0.02
        return replies[min(len(calls), len(replies)) - 1]
    return send, calls


def test_ctl_resends_a_busy_change_at_the_shipped_bound(monkeypatch):
    """Each busy answer arrives after the daemon's full wait; the resend must still fit."""
    now, slept = [0.0], []
    monkeypatch.setattr(ctl, "_clock", lambda: now[0])
    monkeypatch.setattr(ctl, "_sleep", lambda seconds: slept.append(seconds) or now.__setitem__(0, now[0] + seconds))
    send, calls = _daemon([_Busy(), _Applied()], now)
    response, attempts, _elapsed = ctl._resending_rate_limited(send, (ctl.PROJECT_OPERATION_BUSY,))
    assert (response.status_code, attempts, slept) == (200, 2, [float(projects.BUSY_RETRY_AFTER_SECONDS)])

    slept.clear()
    send, calls = _daemon([_Busy()], now)
    response, attempts, _elapsed = ctl._resending_rate_limited(send, (ctl.PROJECT_OPERATION_BUSY,))
    assert (response.status_code, attempts, len(calls)) == (503, ctl.BUSY_ATTEMPTS, ctl.BUSY_ATTEMPTS)
    assert slept == [float(projects.BUSY_RETRY_AFTER_SECONDS)] * (ctl.BUSY_ATTEMPTS - 1)


def test_a_busy_refusal_raised_past_the_door_is_not_retryable(client, monkeypatch):
    """Only the route's own acquire knows nothing ran; a busy raised later must not invite a resend."""
    def busy_inside_the_handler(*_args, **_kwargs):
        raise projects.OperationBusy()

    monkeypatch.setattr(projects, "create", busy_inside_the_handler)
    refused = client.post("/api/projects", json={"name": "Alpha"})
    assert refused.status_code == 503, refused.text
    assert refused.json()["detail"]["retryable"] is False
    assert "retry-after" not in refused.headers
    assert ctl._retry_after(refused, (ctl.PROJECT_OPERATION_BUSY,)) is None


def test_a_mention_forwarded_while_the_daemon_is_busy_is_sent_again_not_dropped(fleet, monkeypatch):
    config.ensure_secret(fleet)
    monkeypatch.setattr(config, "load", lambda: fleet)
    now, slept = [0.0], []
    monkeypatch.setattr(assistant_mentions, "_sleep", lambda seconds: slept.append(seconds), raising=False)
    send, calls = _daemon([_Busy(), _Applied()], now)
    monkeypatch.setattr(platform_client, "request", send)

    assert assistant_mentions.forward("slack", "C1", {"ts": "1.0"}) == {"status": "queued"}
    assert (len(calls), slept) == (2, [float(projects.BUSY_RETRY_AFTER_SECONDS)])


def test_a_mention_forward_against_a_busy_daemon_gives_up_near_the_old_60_s(fleet, monkeypatch):
    """The Matrix listener stops syncing while it forwards (#752), so the resend must not stretch that."""
    config.ensure_secret(fleet)
    monkeypatch.setattr(config, "load", lambda: fleet)
    now = [0.0]
    monkeypatch.setattr(assistant_mentions, "_sleep", lambda seconds: now.__setitem__(0, now[0] + seconds), raising=False)
    send, calls = _daemon([_Busy()], now)
    monkeypatch.setattr(platform_client, "request", send)

    with pytest.raises(platform_client.PlatformError):
        assistant_mentions.forward("matrix", "!room:example.org", {"event_id": "$1"})
    bound, pause = projects.ROUTE_OPERATION_WAIT_SECONDS, projects.BUSY_RETRY_AFTER_SECONDS
    assert len(calls) == 2
    assert now[0] <= 2 * bound + pause + 0.1, now[0]


def test_a_mention_refused_busy_without_retryable_is_not_sent_again(fleet, monkeypatch):
    config.ensure_secret(fleet)
    monkeypatch.setattr(config, "load", lambda: fleet)
    monkeypatch.setattr(assistant_mentions, "_sleep", lambda _seconds: pytest.fail("slept"), raising=False)
    send, calls = _daemon([_Busy(retryable=False)], [0.0])
    monkeypatch.setattr(platform_client, "request", send)

    with pytest.raises(platform_client.PlatformError):
        assistant_mentions.forward("slack", "C1", {"ts": "1.0"})
    assert len(calls) == 1
