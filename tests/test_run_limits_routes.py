"""Run limits on the platform's start routes (issue #764).

A request admitted under grants is taken by the project's assistant, which then
starts runs for it; the spawns are real fake-lmer sessions. For resume and
answer only the run-record lookup is stood in: the route's request binding, its
action receipt and the spawn path are the real ones.
"""
from __future__ import annotations

import threading
import time

import pytest
from fastapi.testclient import TestClient

from lmer_platform import api, channel_routes, grants, lifecycle, project_requests, project_threads, projects, run_limits
from lmer_platform import config as cfg
from lmer_platform import spawn, store
from lmer_platform.spawn import RunLimitReached
from tests.test_assistant_mentions import SLACK_USER, body
from tests.test_platform_project_transports import _link, _post, transport_host  # noqa: F401
from tests.test_platform_projects import fleet  # noqa: F401
from tests.test_project_review_requests import credential

CHANNEL = "C0123ABCD"
PEOPLE = [{"key": "robin", "name": "Robin", "slack": [SLACK_USER]}]
COLLABORATOR = ["converse", "time", "answer", "steer", "start"]


@pytest.fixture(autouse=True)
def roomy_host(monkeypatch):
    """A host cap above the person's limits, so the person's limit is what answers."""
    monkeypatch.setattr(projects, "worker_limit", lambda _cap: 10)


def _taken_request(host, fleet, scopes):
    """A mention from robin admitted to a fresh project and taken by its assistant."""
    client, _transports, _component = host
    store.write_json(cfg.config_path(), {"people": PEOPLE})
    project = projects.create("Example")
    channel_routes.replace(project["id"], [CHANNEL])
    projects.reconcile(fleet)
    grants.add("robin", "any", scopes, known=["robin"])
    request = body("slack", threaded=True)
    project_threads.choose_unbound(_link(request), project["id"])
    identity = _post(client, request)["request_id"]
    assert project_requests.get(identity)["person"] == "robin"
    headers = credential(project["id"])
    taken = client.post("/api/assistant/pending", headers=headers)
    assert taken.status_code == 200, taken.text
    return client, headers, identity


def _spawn(client, headers, target):
    return client.post("/api/sessions", headers=headers, json={
        "taskdef": "chat", "target": target, "repo_url": "https://forge.test/example/repository"})


def _refused_actions(identity, path="/api/sessions"):
    with projects.database() as db:
        return [row["state"] for row in db.execute(
            "SELECT state FROM request_actions WHERE request_id=? AND path=? ORDER BY rowid", (identity, path))]


def test_a_start_past_the_total_is_refused_with_the_runs_and_retries_once_one_is_shut_down(transport_host, fleet):
    client, headers, identity = _taken_request(transport_host, fleet, COLLABORATOR)
    run_limits.set_limits("robin", {"per_channel": None, "total": 1}, known=["robin"])

    first = _spawn(client, headers, "first-run")
    assert first.status_code == 201, first.text
    worker = first.json()["session_id"]
    assert [run["session"] for run in run_limits.live_owned("robin")] == [worker]

    refused = _spawn(client, headers, "second-run")
    assert refused.status_code == 429, refused.text
    detail = refused.json()["detail"]
    assert isinstance(detail, dict), detail
    assert (detail["code"], detail["limit"], detail["allowed"], detail["person"]) == \
        ("run_limit_reached", "total", 1, "robin")
    assert [run["session"] for run in detail["runs"]] == [worker]
    assert "refused" in _refused_actions(identity), "a refusal before any effect must leave the request retryable"
    assert [run["session"] for run in run_limits.live_owned("robin")] == [worker], "nothing else started"

    lifecycle.exit_session(worker)
    assert spawn.wait_for_exit_recorded(worker)
    retried = _spawn(client, headers, "second-run")
    assert retried.status_code == 201, retried.text


def test_a_request_stamped_operator_is_not_checked(transport_host, fleet):
    client, headers, _identity = _taken_request(transport_host, fleet, COLLABORATOR + ["operator"])
    run_limits.set_limits("robin", {"per_channel": 0, "total": 0}, known=["robin"])
    started = _spawn(client, headers, "operator-run")
    assert started.status_code == 201, started.text
    assert [run["session"] for run in run_limits.live_owned("robin")] == [started.json()["session_id"]]


def test_the_operator_s_own_start_is_neither_checked_nor_owned(transport_host, fleet):
    client, _headers, _identity = _taken_request(transport_host, fleet, COLLABORATOR)
    run_limits.set_limits("robin", {"per_channel": 0, "total": 0}, known=["robin"])
    project = projects.listing()[-1]["id"]
    started = client.post("/api/sessions", json={"taskdef": "chat", "target": "operator-start", "workspace_id": project,
                                                  "repo_url": "https://forge.test/example/repository"})
    assert started.status_code == 201, started.text
    with projects.reader() as db:
        assert db.execute("SELECT COUNT(*) FROM session_owners").fetchone()[0] == 0


REFUSAL = {"code": "run_limit_reached", "message": "robin has 1 live run in total (limit 1).", "person": "robin",
           "limit": "total", "allowed": 1, "runs": []}


@pytest.mark.parametrize("route, name", [("/api/runs/resume", "resume_run"), ("/api/runs/answer", "answer_run")])
def test_resume_and_answer_answer_the_refusal_as_a_structured_429(fleet, monkeypatch, route, name):
    def refuse(*_args, **_kwargs):
        raise RunLimitReached(dict(REFUSAL))

    monkeypatch.setattr(api, name, refuse)
    app = api.create_app(fleet, cfg.ensure_secret(fleet), state_builder=lambda *_a, **_k: {"runs": []})
    with TestClient(app, headers={"Authorization": f"Bearer {cfg.ensure_secret(fleet)}"}) as client:
        response = client.post(route, json={"host": "git.example.org", "project": "group/repo", "slug": "a-run",
                                            "answer": "yes"})
    assert response.status_code == 429, response.text
    assert response.json()["detail"] == REFUSAL


@pytest.mark.parametrize("route, name", [("/api/runs/resume", "resume_run"), ("/api/runs/answer", "answer_run")])
def test_a_resume_or_answer_past_the_limit_is_refused_and_stays_retryable(transport_host, fleet, monkeypatch,
                                                                         route, name):
    client, headers, identity = _taken_request(transport_host, fleet, COLLABORATOR)
    run_limits.set_limits("robin", {"per_channel": None, "total": 1}, known=["robin"])
    first = _spawn(client, headers, "first-run")
    assert first.status_code == 201, first.text

    def continue_run(config, request):
        # The run-record lookup stood in; what follows is the start these routes make.
        return spawn.spawn_session(config, spawn.SpawnRequest(
            workspace_id=request.workspace_id, taskdef="chat", target="continued-run",
            repo_url="https://forge.test/example/repository"))

    monkeypatch.setattr(api, name, continue_run)
    refused = client.post(route, headers=headers, json={"host": "git.example.org", "project": "group/repo",
                                                        "slug": "a-run", "answer": "yes"})
    assert refused.status_code == 429, refused.text
    detail = refused.json()["detail"]
    assert (detail["code"], detail["person"], detail["limit"]) == ("run_limit_reached", "robin", "total")
    assert [run["session"] for run in detail["runs"]] == [first.json()["session_id"]]
    # These routes never take preflight(), so only the refusal's own mark keeps the request retryable.
    assert _refused_actions(identity, route) == ["refused"]
    assert len(run_limits.live_owned("robin")) == 1, "nothing else started"


def test_two_starts_at_the_limit_cannot_both_pass(transport_host, fleet, monkeypatch):
    _client, _headers, identity = _taken_request(transport_host, fleet, COLLABORATOR)
    run_limits.set_limits("robin", {"per_channel": None, "total": 1}, known=["robin"])
    row = project_requests.get(identity)
    held = []
    real_refusal, real_record = run_limits.refusal, run_limits.record

    def refusal(owner):
        held.append(projects.operation_held())
        return real_refusal(owner)

    def record(session, owner):
        held.append(projects.operation_held())
        # A window for the other start, were the check and the record not under one lock.
        time.sleep(0.5)
        real_record(session, owner)

    monkeypatch.setattr(run_limits, "refusal", refusal)
    monkeypatch.setattr(run_limits, "record", record)
    outcomes = []

    def start(target):
        token = project_requests._ACTION.set({"id": f"race-{target}", "effect": None, "row": row})
        try:
            result = spawn.spawn_session(fleet, spawn.SpawnRequest(
                workspace_id=row["project_id"], taskdef="chat", target=target,
                repo_url="https://forge.test/example/repository"))
            outcomes.append(("started", result.session_id))
        except RunLimitReached as exc:
            outcomes.append(("refused", exc.refusal["code"]))
        finally:
            project_requests._ACTION.reset(token)

    threads = [threading.Thread(target=start, args=(f"race-{index}",)) for index in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert sorted(kind for kind, _value in outcomes) == ["refused", "started"], outcomes
    assert held and all(held), "the check and the record must both run inside the project operation"
    assert len(run_limits.live_owned("robin")) == 1
