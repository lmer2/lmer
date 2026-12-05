"""Forget dismisses registry-only crashed cards durably (#631, the rest of #515).

#527 hid a *tracked* forgotten run's retained dead sessions. These tests cover
the two cards it could not reach: a run this orchestrator never tracked, whose
crashed launch the registry still holds, and a session whose registry entry
names no run at all (the fleet's dash row). In every case the registry entry is
evidence and must survive, a live session stays visible, and the session's log
and transcript stay readable.
"""

import base64
import multiprocessing
import os
import time

import pytest
from fastapi.testclient import TestClient

from lmer_platform import api, connectors, daemon, registry, runs, session_io, store
from lmer_platform import config as cfg
from tests.conftest import strip_lmer_env
from tests.timing_budgets import SETTLE

SECRET = "test-secret-value"
DEAD_PID = 2**22
RUN = ("gitlab.example.com", "group/project", "develop-2")
RUN_BODY = {"host": RUN[0], "project": RUN[1], "slug": RUN[2]}
POLLS = 3


@pytest.fixture(autouse=True)
def _clean_lmer_env(monkeypatch):
    strip_lmer_env(monkeypatch)


@pytest.fixture
def platform_root(tmp_path, monkeypatch):
    root = tmp_path / "platform"
    monkeypatch.setattr(store, "PLATFORM_DIR", str(root))
    return root


@pytest.fixture
def client(platform_root, monkeypatch):
    """The real state builder, so ``attention`` is what the fleet view counts."""
    monkeypatch.setattr(connectors, "_CONNECTORS", None)
    app = api.create_app(cfg.load(), SECRET, state_builder=api.build_state)
    return TestClient(app, headers={"Authorization": f"Bearer {SECRET}"})


def _dead(session_id, run=None):
    registry.register(session_id, pid=DEAD_PID, run=dict(run) if run else None)


def _plant_log(session_id, data):
    log = session_io.session_log_path(session_id)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_bytes(data)


def _session_ids(state):
    return {(row.get("session") or {}).get("id") for row in state["runs"]}


def _polls(client):
    """The fleet view, read several times plus a forced rescan: a dismissal that
    only held for one read would be the #515 regression again."""
    states = [client.get("/api/state").json() for _ in range(POLLS)]
    rescan = client.post("/api/rescan")
    assert rescan.status_code == 200, rescan.text
    states.append(client.get("/api/state").json())
    return states


# --- the index ---------------------------------------------------------------

def test_forgetting_an_untracked_run_tombstones_it_when_the_registry_holds_it(platform_root):
    _dead("s-dead", RUN_BODY)

    result = runs.forget(*RUN)

    assert result == runs.ForgetResult(False, 1)
    assert not result, "an untracked run must not read as forgotten"
    assert runs.run_key(*RUN) in runs.forgotten_keys()
    assert runs.filter_forgotten(registry.list_sessions(live_only=False)) == []
    assert registry.read_session("s-dead") is not None, "crash evidence was deleted"


def test_forgetting_an_unknown_run_leaves_nothing_behind(platform_root):
    assert runs.forget(*RUN) == runs.ForgetResult(False, 0)
    assert runs.forgotten_keys() == set()


def test_a_live_untracked_session_stays_visible_until_it_dies(platform_root):
    registry.register("s-live", pid=os.getpid(), run=dict(RUN_BODY))

    assert runs.forget(*RUN) == runs.ForgetResult(False, 0)
    assert [e["id"] for e in runs.filter_forgotten(registry.list_sessions(live_only=False))] \
        == ["s-live"]

    registry.update("s-live", pid=DEAD_PID)
    assert runs.filter_forgotten(registry.list_sessions(live_only=False)) == []


def test_forgetting_a_tracked_run_counts_its_retained_dead_sessions(platform_root):
    runs.track(*RUN)
    _dead("s-dead", RUN_BODY)

    assert runs.forget(*RUN) == runs.ForgetResult(True, 1)


def test_a_session_with_no_run_is_dismissed_by_id(platform_root):
    _dead("s-orphan", {"slug": "chat-orphan"})
    _dead("s-other", {"slug": "legacy"})

    assert runs.forget_session("s-orphan") == runs.ForgetResult(False, 1)

    kept = runs.filter_forgotten(registry.list_sessions(live_only=False))
    assert [e["id"] for e in kept] == ["s-other"]
    assert registry.read_session("s-orphan") is not None, "crash evidence was deleted"


def test_a_session_that_names_a_run_is_forgotten_as_that_run(platform_root):
    runs.track(*RUN)
    _dead("s-dead", RUN_BODY)

    assert runs.forget_session("s-dead") == runs.ForgetResult(True, 1)
    assert runs.get_tracked(*RUN) is None
    assert runs.forgotten_session_ids() == set(), "the run tombstone covers it"


def test_a_dismissed_dash_session_that_later_names_a_run_is_that_runs_card(platform_root):
    """Dismissed while live and identity-less, then it committed a run that is
    tracked and crashed: the stale id tombstone must not hide that crash."""
    registry.register("s-early", pid=os.getpid(), run={"slug": "early"})
    assert runs.forget_session("s-early") == runs.ForgetResult(False, 0)

    registry.update("s-early", run=dict(RUN_BODY), pid=DEAD_PID)
    runs.track(*RUN, session_id="s-early")

    assert [e["id"] for e in runs.filter_forgotten(registry.list_sessions(live_only=False))] \
        == ["s-early"]


def test_forgetting_an_unknown_session_is_none(platform_root):
    assert runs.forget_session("s-nobody") is None


def test_a_session_dismissal_survives_later_index_writes(platform_root):
    _dead("s-orphan", {"slug": "orphan"})
    runs.forget_session("s-orphan")

    runs.track("h", "p", "other")
    runs.forget("h", "p", "other")
    runs.note_session(*RUN, "s-x")

    assert runs.forgotten_session_ids() == {"s-orphan"}


# --- writers in separate processes (!485 review) -------------------------------
#
# ``lmer platform forget`` writes the index in its own process beside the daemon,
# so a thread lock alone lets two processes each write back a stale read. The
# first writer is held inside its read-modify-write, after its read, while two
# other processes try to dismiss a different session and to track a run. Every
# change must survive, which means the others waited for the first.

def _paused(read_flag, go_flag, target, *args):
    """Run *target*, held after its index read until *go_flag* appears."""
    real = runs._snapshot

    def snapshot_then_wait():
        blob = real()
        read_flag.touch()
        deadline = time.monotonic() + SETTLE
        while not go_flag.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        return blob

    runs._snapshot = snapshot_then_wait
    target(*args)


def _paused_session_forget(session_id, read_flag, go_flag):
    _paused(read_flag, go_flag, runs.forget_session, session_id)


def _without_flock(outcome, target, *args):
    """Run *target* where ``flock`` fails ENOLCK; write what happened to *outcome*."""
    import errno
    import fcntl

    def no_locks(_fd, _op):
        raise OSError(errno.ENOLCK, "no locks available")

    fcntl.flock = no_locks
    try:
        target(*args)
    except store.StoreError:
        outcome.write_text("refused")
    else:
        outcome.write_text("succeeded")


def _child_main(root, started, target, args):
    """A child's entry point: point it at the test's state, say it is about to
    write (*started*), then run *target*."""
    store.PLATFORM_DIR = root
    if started is not None:
        started.touch()
    target(*args)


def _child(target, *args, started=None):
    """Run *target* in a fresh (``spawn``) process sharing this test's state.

    Spawned rather than forked: the pytest process is multi-threaded, and a fork
    of one can deadlock the child on a lock some other thread held.
    """
    process = multiprocessing.get_context("spawn").Process(
        target=_child_main, args=(store.PLATFORM_DIR, started, target, args),
    )
    process.start()
    return process


def _wait_for(flag, timeout=SETTLE):
    deadline = time.monotonic() + timeout
    while not flag.exists():
        assert time.monotonic() < deadline, f"timed out waiting for {flag.name}"
        time.sleep(0.01)


def test_concurrent_processes_cannot_lose_each_others_index_writes(platform_root, tmp_path):
    _dead("s-a", {"slug": "orphan-a"})
    _dead("s-b", {"slug": "orphan-b"})
    read_flag, go_flag = tmp_path / "a-read", tmp_path / "go"

    first = _child(_paused_session_forget, "s-a", read_flag, go_flag)
    _wait_for(read_flag)
    second = _child(runs.forget_session, "s-b", started=tmp_path / "b-started")
    third = _child(runs.track, *RUN, started=tmp_path / "c-started")
    _wait_for(tmp_path / "b-started")
    _wait_for(tmp_path / "c-started")
    time.sleep(1)
    waited = second.is_alive() and third.is_alive()
    go_flag.touch()
    for process in (first, second, third):
        process.join(SETTLE)
        assert process.exitcode == 0

    assert waited, "a second process wrote the index while the first held it"
    assert runs.forgotten_session_ids() == {"s-a", "s-b"}
    assert runs.get_tracked(*RUN) is not None, "the concurrent adopt was lost"
    shown = {e["id"] for e in runs.filter_forgotten(registry.list_sessions())}
    assert not shown & {"s-a", "s-b"}, "a dismissed card came back"


def test_a_first_write_into_a_missing_directory_cannot_lose_a_concurrent_one(platform_root, tmp_path):
    """The platform directory does not exist when A takes its lock and reads an
    empty index. B creates the directory and tracks its run while A is held. A
    must not then publish its stale read over B's commit (second !485 review)."""
    assert not platform_root.exists()
    other = (RUN[0], RUN[1], "develop-3")
    read_flag, go_flag = tmp_path / "a-read", tmp_path / "go"

    first = _child(_paused, read_flag, go_flag, runs.track, *RUN)
    _wait_for(read_flag)
    second = _child(runs.track, *other, started=tmp_path / "b-started")
    _wait_for(tmp_path / "b-started")
    time.sleep(1)
    waited = second.is_alive()
    go_flag.touch()
    for process in (first, second):
        process.join(SETTLE)
        assert process.exitcode == 0

    assert waited, "a second process wrote the index while the first held it"
    assert runs.get_tracked(*RUN) is not None
    assert runs.get_tracked(*other) is not None, "the concurrent adopt was lost"


def test_without_flock_no_dismissal_reports_success_and_is_then_lost(platform_root, tmp_path):
    """Where ``flock`` fails, each writer is refused rather than run unlocked: a
    dismissal that reports success must be one that survives."""
    _dead("s-a", {"slug": "orphan-a"})
    _dead("s-b", {"slug": "orphan-b"})
    outcomes = {sid: tmp_path / f"{sid}.outcome" for sid in ("s-a", "s-b")}

    children = [_child(_without_flock, outcomes[sid], runs.forget_session, sid)
                for sid in outcomes]
    for process in children:
        process.join(SETTLE)
        assert process.exitcode == 0

    reported = {sid: path.read_text() for sid, path in outcomes.items()}
    assert reported == {"s-a": "refused", "s-b": "refused"}
    assert runs.forgotten_session_ids() == set()


def test_cli_forget_says_nothing_was_recorded_when_the_lock_fails(platform_root, capsys, monkeypatch):
    import errno
    import fcntl

    _dead("s-orphan", {"slug": "orphan"})
    store.ensure_state_dir(platform_root)

    def no_locks(_fd, _op):
        raise OSError(errno.ENOLCK, "no locks available")

    with monkeypatch.context() as patch:
        patch.setattr(fcntl, "flock", no_locks)
        assert daemon.main(["forget", "--session", "s-orphan"]) == 1
    assert "nothing forgotten" in capsys.readouterr().err
    assert runs.forgotten_session_ids() == set()


def test_the_lock_sidecar_goes_with_a_removed_session(platform_root):
    _dead("s-gone")
    registry.update("s-gone", note="x")
    sidecar = store.lock_path(registry.session_path("s-gone"))
    assert sidecar.exists()

    assert registry.remove("s-gone", force=True)

    assert not sidecar.exists()


def test_re_adopting_an_untracked_forgotten_run_brings_it_back(platform_root):
    _dead("s-dead", RUN_BODY)
    runs.forget(*RUN)

    runs.track(*RUN)

    assert runs.forgotten_keys() == set()
    assert [e["id"] for e in runs.filter_forgotten(registry.list_sessions(live_only=False))] \
        == ["s-dead"]


# --- the fleet view over the API --------------------------------------------

def test_an_untracked_crashed_card_stays_dismissed_across_polls(client):
    """The #631 reproduction, end to end."""
    _dead("s-dead", RUN_BODY)
    _plant_log("s-dead", b"Selected task: develop\nclone failed\n")
    before = client.get("/api/state").json()
    assert before["totals"]["attention"] == 1
    messages_before = client.get("/api/sessions/s-dead/messages")

    reply = client.post("/api/runs/forget", json=RUN_BODY)

    assert reply.status_code == 200, reply.text
    assert reply.json() == {"forgotten": False, "dismissed": 1}
    for state in _polls(client):
        assert state["totals"]["attention"] == 0
        assert "s-dead" not in _session_ids(state)
    assert registry.read_session("s-dead") is not None
    served = client.get("/api/sessions/s-dead/log")
    assert served.status_code == 200, served.text
    assert b"clone failed" in base64.b64decode(served.json()["data"])
    messages_after = client.get("/api/sessions/s-dead/messages")
    assert messages_after.status_code == messages_before.status_code
    assert messages_after.json() == messages_before.json()


def test_an_identity_less_crashed_card_is_dismissed_by_its_session(client):
    """The live identity-less case: host and project show as a dash, so no run key
    reaches the card and only the session form can."""
    _dead("s-orphan", {"slug": "chat-orphan"})
    _dead("s-other", {"slug": "legacy"})
    _plant_log("s-orphan", b"Local path does not exist: /tmp/orphan-checkout\n")
    row = next(r for r in client.get("/api/state").json()["runs"]
               if (r.get("session") or {}).get("id") == "s-orphan")
    assert (row["host"], row["project"], row["state"]) == ("—", "—", "crashed")

    reply = client.post("/api/sessions/s-orphan/forget", json={})

    assert reply.status_code == 200, reply.text
    assert reply.json() == {"forgotten": False, "dismissed": 1}
    for state in _polls(client):
        ids = _session_ids(state)
        assert "s-orphan" not in ids
        assert "s-other" in ids, "an unrelated dead card went with it"
    assert registry.read_session("s-orphan") is not None
    served = client.get("/api/sessions/s-orphan/log")
    assert served.status_code == 200, served.text
    assert b"Local path does not exist" in base64.b64decode(served.json()["data"])


def test_a_live_session_stays_in_the_fleet_view_after_forget(client):
    registry.register("s-live", pid=os.getpid(), run=dict(RUN_BODY))

    reply = client.post("/api/runs/forget", json=RUN_BODY)

    assert reply.json() == {"forgotten": False, "dismissed": 0}
    for state in _polls(client):
        assert "s-live" in _session_ids(state)


def test_the_original_515_contract_holds_for_a_tracked_run(client):
    """#515 as reported: a forgotten tracked run whose launch crashed. Its card
    stays gone, an unrelated tracked run and a live session stay."""
    runs.track(*RUN)
    _dead("s-dead", RUN_BODY)
    other = ("gitlab.example.com", "group/project", "keep-me")
    runs.track(*other)
    _dead("s-keep", {"host": other[0], "project": other[1], "slug": other[2]})
    registry.register("s-live", pid=os.getpid(),
                      run={"host": RUN[0], "project": RUN[1], "slug": "live-one"})

    reply = client.post("/api/runs/forget", json=RUN_BODY)

    assert reply.json() == {"forgotten": True, "dismissed": 1}
    for state in _polls(client):
        ids = _session_ids(state)
        assert "s-dead" not in ids
        assert {"s-keep", "s-live"} <= ids
        assert not any(r["slug"] == RUN[2] for r in state["runs"])
    assert registry.read_session("s-dead") is not None


def test_a_live_dash_session_stays_visible_after_session_forget(client):
    registry.register("s-early", pid=os.getpid(), run={"slug": "early"})

    reply = client.post("/api/sessions/s-early/forget", json={})

    assert reply.json() == {"forgotten": False, "dismissed": 0}
    for state in _polls(client):
        assert "s-early" in _session_ids(state)


def test_the_session_route_forwards_a_named_untracked_run(client):
    _dead("s-dead", RUN_BODY)

    reply = client.post("/api/sessions/s-dead/forget", json={})

    assert reply.json() == {"forgotten": False, "dismissed": 1}
    assert runs.run_key(*RUN) in runs.forgotten_keys()
    assert runs.forgotten_session_ids() == set()


@pytest.mark.parametrize("run, expected", [
    ({"slug": "orphan"}, ("session", "s-x")),
    (RUN_BODY, ("run", RUN)),
])
def test_the_session_route_drops_the_dismissed_sessions_connections(
    client, monkeypatch, run, expected
):
    """#412's drop, made by the session form too, under whichever key the
    session's thread records are filed."""
    dropped = []

    class _Connectors:
        def drop_run(self, identity):
            dropped.append(("run", tuple(identity)))
            return 0

        def drop_session(self, session_id):
            dropped.append(("session", session_id))
            return 0

    monkeypatch.setattr(connectors, "ensure_connectors", lambda: _Connectors())
    _dead("s-x", run)

    assert client.post("/api/sessions/s-x/forget", json={}).status_code == 200
    assert dropped == [expected]


def test_forgetting_an_unknown_session_over_the_api_is_404(client):
    assert client.post("/api/sessions/s-nobody/forget", json={}).status_code == 404


def test_the_session_forget_route_is_listed(client):
    assert "/api/sessions/{id}/forget" in client.get("/api").text


# --- the CLI ----------------------------------------------------------------

def test_cli_forget_reports_a_dismissed_untracked_card(platform_root, capsys):
    _dead("s-dead", RUN_BODY)

    assert daemon.main(["forget", "/".join(RUN)]) == 0
    assert "dismissed 1 crashed session card" in capsys.readouterr().out
    assert registry.read_session("s-dead") is not None


def test_cli_forget_of_nothing_still_exits_nonzero(platform_root, capsys):
    assert daemon.main(["forget", "/".join(RUN)]) == 1
    assert "not tracked" in capsys.readouterr().err


def test_cli_forget_by_session(platform_root, capsys):
    _dead("s-orphan", {"slug": "orphan"})

    assert daemon.main(["forget", "--session", "s-orphan"]) == 0
    assert "dismissed 1 crashed session card" in capsys.readouterr().out
    assert runs.forgotten_session_ids() == {"s-orphan"}


def test_cli_forget_by_a_live_session_says_when_its_card_goes(platform_root, capsys):
    registry.register("s-early", pid=os.getpid(), run={"slug": "early"})

    assert daemon.main(["forget", "--session", "s-early"]) == 0
    assert "is live; its card goes when it ends" in capsys.readouterr().out


def test_cli_forget_by_unknown_session_exits_nonzero(platform_root, capsys):
    assert daemon.main(["forget", "--session", "s-nobody"]) == 1
    assert "no session s-nobody" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["forget"], ["forget", "/".join(RUN), "--session", "s-x"]])
def test_cli_forget_takes_exactly_one_of_run_or_session(platform_root, capsys, argv):
    assert daemon.main(argv) == 2
    assert "exactly one" in capsys.readouterr().err
