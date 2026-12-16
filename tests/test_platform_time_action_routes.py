"""The routes that count as a person's work (issue #753, spec §3, D29).

The real app over the time API's isolated platform (a real tracker on an
injected clock, a real projects database), with an :class:`ActivityConsumer`
registered and driven by ``tick``. What must hold: a counted route, once it
succeeded, queues one action for the default person on its project; a refusal,
a read or poll, and every other credential queue nothing.
"""
import os
import threading
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute

from lmer_platform import (
    api, comms, operator_tasks, projects, registry, runs, session_io, store, timetrack_activity,
)
from lmer_platform import config as cfg
from lmer_platform import project_context as scope
from lmer_platform.people import Registry
from lmer_platform.timetrack import NOTED, REFRESHED, STARTED
from lmer_platform.timetrack_activity import ActivityConsumer
from tests.test_platform_projects import fleet  # noqa: F401
from tests.test_platform_time_api import (  # noqa: F401
    PERSON, T0, client, clock, docs, mirror, platform, tracker,
)
from tests.test_project_review_requests import credential

#: Generous: bounds a hold that starts in a fraction of a second on a loaded host.
HOLD_SECONDS = 10.0


@pytest.fixture
def activity(platform, tracker, clock):
    consumer = ActivityConsumer(platform, tracker, Registry.from_config(platform), now=clock)
    timetrack_activity.register_activity(consumer)
    yield consumer
    consumer.stop()
    timetrack_activity.register_activity(None)


def _task(workspace_id, title, description=""):
    with scope.bound(workspace_id):
        return operator_tasks.add({"title": title, "description": description})


def _outcomes(activity):
    return [decision.result.outcome if decision.result else decision.reason for decision in activity.tick()]


def _running(tracker):
    return tracker.status(PERSON)["running"]


# --- the table ------------------------------------------------------------------

def test_every_counted_route_is_served_and_none_is_a_read(client):
    served = {(method, route.path) for route in client.app.routes if isinstance(route, APIRoute)
              for method in route.methods}
    assert set(api._ACTION_ROUTES) <= served
    assert not [key for key in api._ACTION_ROUTES if key[0] in ("GET", "HEAD")]


@pytest.mark.parametrize("data, typing", [
    ("y", True), ("\r", True), ("1", True), ("\x1b[I", False), ("\x1b[O", False), ("\x1b[A", False),
    ("\x1b]11;rgb:0000/0000/0000\x07", False), ("", False), ("\x1b[A\r", True),
    ("\x1bP1$r0 q\x1b\\", False), ("\x1b_app\x1b\\", False),
])
def test_escape_only_input_is_not_typing(data, typing):
    assert api._is_typing(data) is typing


# --- task clear and note (Part 1) ---------------------------------------------------

def test_clearing_a_task_starts_time_on_its_project(client, activity, docs, tracker):
    task = _task(docs, "Merge !12", "after review")
    reply = client.post(f"/api/assistant/tasks/{task['id']}/clear", params={"workspace_id": docs}, json={})
    assert reply.status_code == 200, reply.text
    assert _outcomes(activity) == [STARTED]
    assert _running(tracker)["workspace_id"] == docs


def test_a_task_note_counts_and_reading_the_list_does_not(client, activity, docs, tracker, clock):
    task = _task(docs, "Rotate the token")
    client.get("/api/assistant/tasks", params={"workspace_id": docs})
    assert _outcomes(activity) == []
    reply = client.post(f"/api/assistant/tasks/{task['id']}/note", params={"workspace_id": docs},
                        json={"note": "done on staging"})
    assert reply.status_code == 200, reply.text
    assert _outcomes(activity) == [STARTED]


def test_a_refused_clear_counts_nothing(client, activity, docs):
    reply = client.post("/api/assistant/tasks/t-missing/clear", params={"workspace_id": docs}, json={})
    assert reply.status_code == 404
    assert _outcomes(activity) == []


def test_count_actions_off_counts_no_task(client, activity, docs, tracker):
    store.write_json(cfg.config_path(), {**(store.read_json(cfg.config_path()) or {}), "time_count_actions": False})
    task = _task(docs, "Merge !12")
    assert client.post(f"/api/assistant/tasks/{task['id']}/clear", params={"workspace_id": docs},
                       json={}).status_code == 200
    assert _outcomes(activity) == ["time_count_actions is off"]
    assert _running(tracker) is None


# --- extend-only routes -------------------------------------------------------------

def test_a_project_settings_save_only_extends(client, activity, docs, tracker, clock):
    assert client.patch(f"/api/projects/{docs}", json={"name": "Docs"}).status_code == 200
    assert _outcomes(activity) == [NOTED]
    assert _running(tracker) is None

    task = _task(docs, "Merge !12")
    client.post(f"/api/assistant/tasks/{task['id']}/clear", params={"workspace_id": docs}, json={})
    _outcomes(activity)
    clock.now = T0 + timedelta(minutes=10)
    assert client.patch(f"/api/projects/{docs}", json={"name": "Docs site"}).status_code == 200
    assert _outcomes(activity) == [REFRESHED]
    assert _running(tracker)["last_activity"] == "2026-10-01T09:10:00Z"


def test_a_refused_edit_of_the_running_timer_counts_nothing(client, activity, docs, tracker, clock):
    task = _task(docs, "Merge !12")
    client.post(f"/api/assistant/tasks/{task['id']}/clear", params={"workspace_id": docs}, json={})
    _outcomes(activity)
    clock.now = T0 + timedelta(minutes=5)
    assert client.patch("/api/time/current", json={"title": "x" * 201}).status_code == 422
    assert _outcomes(activity) == []


def test_editing_the_running_timer_extends_it(client, activity, docs, tracker, clock):
    task = _task(docs, "Merge !12")
    client.post(f"/api/assistant/tasks/{task['id']}/clear", params={"workspace_id": docs}, json={})
    _outcomes(activity)
    clock.now = T0 + timedelta(minutes=5)
    assert client.patch("/api/time/current", json={"title": "Review"}).status_code == 200
    assert _outcomes(activity) == [REFRESHED]


def test_a_refused_route_and_reads_count_nothing(client, activity, docs):
    assert client.patch("/api/projects/w-missing", json={"name": "x"}).status_code >= 400
    for path in ("/api/projects", "/api/time/status", f"/api/assistant/tasks?workspace_id={docs}",
                 "/api/time/settings"):
        assert client.get(path).status_code == 200, path
    assert _outcomes(activity) == []


def test_another_credential_counts_nothing(client, activity, docs, platform):
    projects.reconcile(platform)
    ratchet = credential(docs)
    reply = client.post("/api/assistant/handoff", json={"handoff": "carry on"}, headers=ratchet)
    assert reply.status_code == 200, reply.text
    assert _outcomes(activity) == []
    assert client.post("/api/assistant/handoff", params={"workspace_id": docs},
                       json={"handoff": "carry on"}).status_code == 200
    assert _outcomes(activity) == [NOTED]


# --- typing into a session ------------------------------------------------------------

@pytest.fixture
def typed(monkeypatch):
    sent = []
    monkeypatch.setattr(session_io, "send_input",
                        lambda session_id, data, **_kw: sent.append(data) or {"bytes_written": len(data)})
    return sent


def test_typing_into_a_session_counts_once_per_window(client, activity, docs, typed, tracker, clock):
    projects.bind_session("s-docs1", docs)
    for data in ("\x1b[I", "y"):
        reply = client.post("/api/sessions/s-docs1/input", json={"data": data})
        assert reply.status_code == 200, reply.text
    assert typed == ["\x1b[I", "y"]
    assert _outcomes(activity) == [STARTED]
    clock.now = T0 + timedelta(seconds=10)
    client.post("/api/sessions/s-docs1/input", json={"data": "\r"})
    assert _outcomes(activity) == []
    clock.now = T0 + timedelta(seconds=40)
    client.post("/api/sessions/s-docs1/input", json={"data": "\r"})
    assert _outcomes(activity) == [REFRESHED]


# --- every counted route, through the real app (review of !512) ------------------------

RUN = {"host": "forge.test", "project": "team/app", "slug": "fix-12"}
RUN_KEY = "forge.test/team/app/fix-12"
SESSION = "s-docs-run"


@pytest.fixture
def worker(docs):
    """A session in Docs whose run the platform tracks."""
    with scope.bound(docs):
        runs.track(RUN["host"], RUN["project"], RUN["slug"])
    projects.bind_session(SESSION, docs, RUN_KEY)
    registry.register(SESSION, kind="worker", pid=os.getpid(), run=dict(RUN))
    return SESSION


def _route(client, method, path):
    return next(route for route in client.app.routes if isinstance(route, APIRoute)
                and route.path == path and method in route.methods)


def _request(client, method, path, docs):
    url = (path.replace("{session_id}", SESSION).replace("{workspace_id}", docs)
           .replace("{thread_id}", "t-1").replace("{reference_id}", "r-1").replace("{name}", "notes.md")
           .replace("{request_id}", "q-1").replace("{order_id}", "o-1"))
    # An order id binds no project of its own, so the request names one.
    params = {"workspace_id": docs} if "{" not in path.replace("{order_id}", "") and "/runs/" not in path else None
    body = dict(RUN) if "/runs/" in path else {}
    return client.request(method, url, params=params, json=body)


# A request id must name a conversation request the platform holds; these two are
# covered by the explicit park and release tests in tests/test_project_review_requests.py.
TABLE = [key for key in api._ACTION_ROUTES if "{request_id}" not in key[1]]


@pytest.mark.parametrize("method, path", TABLE, ids=[f"{m} {p}" for m, p in TABLE])
def test_each_counted_route_starts_or_extends_as_decided_and_counts_nothing_refused(
        client, activity, docs, worker, tracker, monkeypatch, method, path):
    kind, may_start = api._ACTION_ROUTES[(method, path)]
    route = _route(client, method, path)
    monkeypatch.setattr(route.dependant, "call", lambda **_kw: {})
    reply = _request(client, method, path, docs)
    assert reply.status_code < 300, reply.text
    [outcome] = _outcomes(activity)
    if may_start:
        assert outcome == STARTED
        assert _running(tracker)["identity"]["run"] == RUN_KEY, "the run is the session's"
    else:
        assert outcome == NOTED and _running(tracker) is None

    def refuse(**_kw):
        raise HTTPException(status_code=409, detail="refused by the handler")
    monkeypatch.setattr(route.dependant, "call", refuse)
    assert _request(client, method, path, docs).status_code == 409
    assert _outcomes(activity) == []


def test_an_extend_only_route_refreshes_a_running_timer(client, activity, docs, worker, tracker, clock,
                                                       monkeypatch):
    tracker.start(PERSON, docs, at=T0, trigger="activity")
    clock.now = T0 + timedelta(minutes=5)
    route = _route(client, "POST", "/api/sessions/{session_id}/documents/{name}/marks")
    monkeypatch.setattr(route.dependant, "call", lambda **_kw: {})
    _request(client, "POST", "/api/sessions/{session_id}/documents/{name}/marks", docs)
    assert _outcomes(activity) == [REFRESHED]
    assert _running(tracker)["identity"] is None, "extend-only never sets a run"


def _started(session_id):
    spawn = SimpleNamespace(session_id=session_id, to_dict=lambda: {"session_id": session_id})
    return SimpleNamespace(session=spawn, host=None, project=None, slug=None, uid=None,
                           to_dict=lambda: {"session": session_id})


@pytest.mark.parametrize("path, launcher", [("/api/runs/answer", "answer_run"), ("/api/runs/resume", "resume_run")])
def test_answer_and_resume_credit_the_session_they_start(client, activity, docs, worker, tracker,
                                                         monkeypatch, path, launcher):
    new_run = {"host": "forge.test", "project": "team/app", "slug": "fix-12-review"}
    with scope.bound(docs):
        runs.track(new_run["host"], new_run["project"], new_run["slug"])
    projects.bind_session("s-new", docs, "forge.test/team/app/fix-12-review")
    registry.register("s-new", kind="worker", pid=os.getpid(), run=new_run)
    monkeypatch.setattr(api, launcher, lambda *_a, **_k: _started("s-new"))
    reply = client.post(path, json={**RUN, "answer": "yes", "direction": "go on"})
    assert reply.status_code == 202, reply.text
    assert _outcomes(activity) == [STARTED]
    assert _running(tracker)["identity"]["run"] == "forge.test/team/app/fix-12-review", \
        "the new execution, not the run that was continued"


def test_a_spawn_credits_the_session_it_started(client, activity, docs, worker, tracker, monkeypatch):
    monkeypatch.setattr(api, "spawn_session", lambda *_a, **_k: _started(SESSION).session)
    reply = client.post("/api/sessions", params={"workspace_id": docs},
                        json={"taskdef": "develop", "repo": "https://forge.test/team/app.git"})
    assert reply.status_code == 201, reply.text
    assert _outcomes(activity) == [STARTED]
    assert _running(tracker)["identity"]["run"] == RUN_KEY


def test_a_filed_answer_counts_unless_it_names_its_author(client, activity, docs, worker, tracker,
                                                          monkeypatch):
    monkeypatch.setattr(session_io, "require_session", lambda *_a, **_k: None)
    monkeypatch.setattr(api.ask, "answer_question", lambda *_a, **_k: {"question_id": "q-1", "answered_at": "x"})
    monkeypatch.setattr(comms.ensure_hub(), "supports", lambda *_a: False, raising=False)
    url = f"/api/sessions/{SESSION}/ask/q-1/answer"
    assert client.post(url, json={"answer": "1", "author": "@sam:example.org"}).status_code == 200
    assert _outcomes(activity) == []
    assert client.post(url, json={"answer": "1"}).status_code == 200
    assert _outcomes(activity) == [STARTED]


def test_a_project_time_settings_save_only_extends(client, activity, docs):
    assert client.patch("/api/time/project", json={"project": docs, "clients": ["acme"]}).status_code == 200
    assert _outcomes(activity) == [NOTED]


def test_a_call_naming_another_principal_counts_nothing(client, activity, docs, worker, monkeypatch):
    """The Matrix bridge acts for its sender with the shared secret (X-Lmer-Principal)."""
    route = _route(client, "POST", "/api/sessions/{session_id}/wind-down")
    monkeypatch.setattr(route.dependant, "call", lambda **_kw: {})
    monkeypatch.setattr(api, "answer_run", lambda *_a, **_k: _started(SESSION))
    bridge = {"X-Lmer-Principal": "@sam:example.org"}
    assert client.post(f"/api/sessions/{SESSION}/wind-down", headers=bridge, json={}).status_code < 300
    assert client.post("/api/runs/answer", headers=bridge, json={**RUN, "answer": "yes"}).status_code == 202
    assert _outcomes(activity) == []


def test_clearing_a_task_filed_for_a_run_credits_that_run(client, activity, docs, worker, tracker):
    with scope.bound(docs):
        task = operator_tasks.add({"title": "Merge !12", "run": f"lmer://run/{RUN_KEY}"})
    assert task["run"] == RUN_KEY
    assert client.post(f"/api/assistant/tasks/{task['id']}/clear", params={"workspace_id": docs},
                       json={}).status_code == 200
    assert _outcomes(activity) == [STARTED]
    assert _running(tracker)["identity"]["run"] == RUN_KEY


def test_a_tasks_text_names_no_run(client, activity, docs, worker, tracker):
    task = _task(docs, f"Do not charge {RUN_KEY}", "see https://forge.test/team/app/-/issues/12")
    client.post(f"/api/assistant/tasks/{task['id']}/clear", params={"workspace_id": docs}, json={})
    assert _outcomes(activity) == [STARTED]
    assert _running(tracker)["identity"] is None


def test_a_task_names_its_run_by_alias_or_by_slug(client, activity, docs, tracker):
    uid = "0123456789abcdef0123456789abcdef"
    with scope.bound(docs):
        run = runs.track("forge.test", "team/app", "fix-13", uid=uid)
    assert run.key.endswith(uid)
    with scope.bound(docs):
        task = operator_tasks.add({"title": "Merge !13", "run": "forge.test/team/app/fix-13"})
    reply = client.post(f"/api/assistant/tasks/{task['id']}/clear", params={"workspace_id": docs}, json={})
    assert reply.status_code == 200, reply.text
    assert _outcomes(activity) == [STARTED]
    assert _running(tracker)["identity"]["run"] == run.key, "the slug spelling of a uid-keyed run"


def test_filing_a_task_for_a_run_stores_its_key_and_refuses_one_the_project_does_not_track(
        client, activity, docs, platform):
    projects.reconcile(platform)
    ratchet = credential(docs)
    uid = "0123456789abcdef0123456789abcdef"
    with scope.bound(docs):
        run = runs.track("forge.test", "team/app", "fix-13", uid=uid)
    filed = client.post("/api/assistant/tasks", headers=ratchet,
                        json={"title": "Merge !13", "run": "lmer://run/forge.test/team/app/fix-13"})
    assert filed.status_code == 201, filed.text
    assert filed.json()["run"] == run.key
    refused = client.post("/api/assistant/tasks", headers=ratchet,
                          json={"title": "x", "run": "forge.test/team/app/nothing-here"})
    assert refused.status_code == 400 and "not tracked in this project" in refused.text


def test_a_whitespace_run_clears_it_like_an_empty_one(client, docs, platform):
    projects.reconcile(platform)
    ratchet = credential(docs)
    with scope.bound(docs):
        runs.track("forge.test", "team/app", "fix-14")
    filed = client.post("/api/assistant/tasks", headers=ratchet,
                        json={"title": "Merge !14", "run": "forge.test/team/app/fix-14"})
    assert filed.status_code == 201, filed.text
    cleared = client.patch(f"/api/assistant/tasks/{filed.json()['id']}", headers=ratchet, json={"run": "   "})
    assert cleared.status_code == 200, cleared.text
    assert "run" not in cleared.json()
    plain = client.post("/api/assistant/tasks", headers=ratchet, json={"title": "Rotate", "run": " "})
    assert plain.status_code == 201, plain.text
    assert "run" not in plain.json()


def test_a_slug_two_executions_share_is_ambiguous_not_untracked(client, docs, platform):
    projects.reconcile(platform)
    ratchet = credential(docs)
    with scope.bound(docs):
        runs.track("forge.test", "team/app", "fix-15", uid="0123456789abcdef0123456789abcdef")
        runs.track("forge.test", "team/app", "fix-15", uid="fedcba9876543210fedcba9876543210")
    refused = client.post("/api/assistant/tasks", headers=ratchet,
                          json={"title": "Merge !15", "run": "forge.test/team/app/fix-15"})
    assert refused.status_code == 400
    assert "ambiguous" in refused.text and "name the uid" in refused.text


def test_a_busy_refusal_never_counts_as_activity(client, activity, docs, monkeypatch):
    task = _task(docs, "Merge !16")
    monkeypatch.setattr(projects, "ROUTE_OPERATION_WAIT_SECONDS", 0.2)
    entered, release = threading.Event(), threading.Event()

    def hold():
        with projects.operation():
            entered.set()
            release.wait(HOLD_SECONDS * 6)

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    try:
        assert entered.wait(HOLD_SECONDS)
        reply = client.post(f"/api/assistant/tasks/{task['id']}/clear", params={"workspace_id": docs}, json={})
    finally:
        release.set()
        holder.join(HOLD_SECONDS)
    assert reply.status_code == 503, reply.text
    assert reply.json()["detail"]["code"] == "project_operation_busy"
    assert _outcomes(activity) == []


@pytest.mark.parametrize("refused", [False, True], ids=["pressed", "refused"])
def test_send_now_counts_a_press_and_not_a_refusal(client, activity, docs, worker, tracker, monkeypatch, refused):
    """#783 review: a refused send-now is not the operator's work and starts no timer."""
    monkeypatch.setattr(api.session_io, "require_session", lambda _session: None)

    def send_now(_session):
        if refused:
            raise api.session_io.SendNowRefused("nothing queued on screen")
        return {"pressed": True, "released": True}

    monkeypatch.setattr(api.session_io, "send_now", send_now)
    reply = client.post(f"/api/sessions/{SESSION}/send-now")
    if refused:
        assert reply.status_code == 409
        assert reply.json() == {"code": "send_now_refused", "reason": "nothing queued on screen",
                                "detail": "send-now refused: nothing queued on screen"}
        assert _outcomes(activity) == []
        assert _running(tracker) is None
    else:
        assert reply.status_code == 200, reply.text
        assert _outcomes(activity) == [STARTED]
        assert api._ACTION_ROUTES[("POST", "/api/sessions/{session_id}/send-now")] == ("send_now", True)
