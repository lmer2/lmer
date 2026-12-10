"""The operator task list: who may file and clear, and what reaches the assistant."""
import json
import re
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from hooks.start import render_taskdef_template
from lmer_platform import api, assistant, assistant_conversation, config, ctl, operator_tasks, projects, runs, store
from lmer_platform import project_context as scope
from tests.conftest import strip_lmer_env
from tests.test_platform_projects import fleet  # noqa: F401
from tests.test_project_review_requests import actions, credential, delivered
from tests.test_platform_project_transports import transport_host  # noqa: F401

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture
def host(fleet):  # noqa: F811
    projects.migrate()
    alpha, beta = [projects.create(name) for name in ("Example Alpha", "Example Beta")]
    projects.reconcile(fleet)
    operator = {"Authorization": f"Bearer {config.ensure_secret(fleet)}"}
    with TestClient(api.create_app(fleet, config.ensure_secret(fleet))) as http:
        yield http, operator, alpha, beta


def pending(project_id):
    with scope.bound(project_id):
        return [note for note in assistant.read_state().pending if note.kind.startswith("operator_task")]


def test_assistant_files_and_operator_lists_in_merge_first_order(host):
    http, operator, alpha, _beta = host
    ratchet = credential(alpha["id"])
    first = http.post("/api/assistant/tasks", json={"title": "Re-test scenario 6", "kind": "retest"}, headers=ratchet)
    second = http.post("/api/assistant/tasks", json={
        "title": "Merge !12", "kind": "merge", "state": "reviewed · green",
        "description": "Closes #34.",
    }, headers=ratchet)
    assert first.status_code == second.status_code == 201
    assert second.json()["id"].startswith("t-")
    listed = http.get("/api/assistant/tasks", params={"workspace_id": alpha["id"]}, headers=operator)
    assert listed.status_code == 200
    assert [task["title"] for task in listed.json()["tasks"]] == ["Merge !12", "Re-test scenario 6"]
    assert http.get("/api/assistant", params={"workspace_id": alpha["id"]}, headers=operator).json()["operator_tasks"] == 2
    project_row = next(row for row in http.get("/api/projects", headers=operator).json()["projects"]
                       if row["id"] == alpha["id"])
    assert project_row["assistant"]["operator_tasks"] == 2


def test_tasks_are_per_project(host):
    http, operator, alpha, beta = host
    http.post("/api/assistant/tasks", json={"title": "Only in alpha"}, headers=credential(alpha["id"]))
    assert http.get("/api/assistant/tasks", params={"workspace_id": beta["id"]}, headers=operator).json() == {"tasks": []}
    crossed = http.post("/api/assistant/tasks", params={"workspace_id": beta["id"]},
                        json={"title": "Into beta"}, headers=credential(alpha["id"]))
    assert crossed.status_code == 409
    with scope.bound(beta["id"]):
        assert operator_tasks.listing() == []


def test_only_the_assistant_files_and_only_the_operator_clears(host):
    http, operator, alpha, _beta = host
    ratchet = credential(alpha["id"])
    workspace = {"workspace_id": alpha["id"]}
    refused = http.post("/api/assistant/tasks", params=workspace, json={"title": "From the operator"}, headers=operator)
    assert refused.status_code == 403
    task = http.post("/api/assistant/tasks", json={"title": "Merge !12"}, headers=ratchet).json()
    assert http.post(f"/api/assistant/tasks/{task['id']}/clear", json={}, headers=ratchet).status_code == 403
    assert http.post(f"/api/assistant/tasks/{task['id']}/note", json={"note": "x"}, headers=ratchet).status_code == 403
    assert http.patch(f"/api/assistant/tasks/{task['id']}", params=workspace, json={"state": "x"},
                      headers=operator).status_code == 403
    assert http.delete(f"/api/assistant/tasks/{task['id']}", params=workspace, headers=operator).status_code == 403
    with scope.bound(alpha["id"]):
        assert [row["id"] for row in operator_tasks.listing()] == [task["id"]]


def test_a_connector_is_refused_on_every_route(host):
    http, _operator, alpha, _beta = host
    task = http.post("/api/assistant/tasks", json={"title": "Merge !12"}, headers=credential(alpha["id"])).json()
    connector = {"Authorization": f"Bearer {config.mint_connector_credential('example-bridge', 'slack')}"}
    one = f"/api/assistant/tasks/{task['id']}"
    writer = "only the project's assistant may file or change tasks"
    clearer = "only the operator may clear a task or send a note on it"
    for method, url, detail in (
        ("get", "/api/assistant/tasks", "the task list is for the operator and the assistant"),
        ("post", "/api/assistant/tasks", writer),
        ("patch", one, writer),
        ("delete", one, writer),
        ("post", f"{one}/clear", clearer),
        ("post", f"{one}/note", clearer),
    ):
        refused = http.request(method, url, params={"workspace_id": alpha["id"]},
                               json={"title": "From a bridge", "note": "n"}, headers=connector)
        assert (refused.status_code, refused.json()["detail"]) == (403, detail), (method, url)
    with scope.bound(alpha["id"]):
        assert operator_tasks.listing() == [task]
    assert pending(alpha["id"]) == []


def test_operator_clear_spools_one_digest_with_the_note_and_shows_in_chat_history(host):
    http, operator, alpha, _beta = host
    task = http.post("/api/assistant/tasks", json={"title": "Merge !12"}, headers=credential(alpha["id"])).json()
    cleared = http.post(f"/api/assistant/tasks/{task['id']}/clear", params={"workspace_id": alpha["id"]},
                        json={"note": "merged, rebase the follow-up"}, headers=operator)
    assert cleared.status_code == 200, cleared.text
    (note,) = pending(alpha["id"])
    assert note.kind == operator_tasks.CLEARED
    assert note.data == {"workspace_id": alpha["id"], "task_id": task["id"], "title": "Merge !12",
                         "note": "merged, rebase the follow-up"}
    assert "merged, rebase the follow-up" in note.note and task["id"] in note.note
    assert operator_tasks.CLEARED in assistant_conversation.DIGEST_KINDS
    with scope.bound(alpha["id"]):
        assert operator_tasks.listing() == []
        history = assistant_conversation.events()
    assert any(row.message["meta"].get("digest_kind") == operator_tasks.CLEARED for row in history)
    again = http.post(f"/api/assistant/tasks/{task['id']}/clear", params={"workspace_id": alpha["id"]},
                      json={}, headers=operator)
    assert again.status_code == 404
    assert len(pending(alpha["id"])) == 1


def test_operator_note_keeps_the_task_and_needs_text(host):
    http, operator, alpha, _beta = host
    task = http.post("/api/assistant/tasks", json={"title": "Add a deploy token"}, headers=credential(alpha["id"])).json()
    url = f"/api/assistant/tasks/{task['id']}/note"
    assert http.post(url, params={"workspace_id": alpha["id"]}, json={"note": "  "}, headers=operator).status_code == 400
    sent = http.post(url, params={"workspace_id": alpha["id"]}, json={"note": "done tomorrow"}, headers=operator)
    assert sent.status_code == 200
    (note,) = pending(alpha["id"])
    assert note.kind == operator_tasks.NOTED and note.data["note"] == "done tomorrow"
    with scope.bound(alpha["id"]):
        assert [row["id"] for row in operator_tasks.listing()] == [task["id"]]


def test_assistant_updates_and_withdraws_without_a_digest(host):
    http, _operator, alpha, _beta = host
    ratchet = credential(alpha["id"])
    task = http.post("/api/assistant/tasks", json={"title": "Merge !12"}, headers=ratchet).json()
    updated = http.patch(f"/api/assistant/tasks/{task['id']}", json={"state": "pipeline green"}, headers=ratchet)
    assert updated.status_code == 200 and updated.json()["state"] == "pipeline green"
    assert http.patch(f"/api/assistant/tasks/{task['id']}", json={}, headers=ratchet).status_code == 400
    assert http.delete(f"/api/assistant/tasks/{task['id']}", headers=ratchet).status_code == 200
    assert http.delete(f"/api/assistant/tasks/{task['id']}", headers=ratchet).status_code == 404
    assert pending(alpha["id"]) == []
    types = [event["type"] for event in store.read_events()]
    assert "operator_task_filed" in types and "operator_task_withdrawn" in types


@pytest.mark.parametrize("body, reason", [
    ({}, "title is required"),
    ({"title": "   "}, "title is required"),
    ({"title": 7}, "must be a string"),
    ({"title": "x" * 121}, "longer than 120"),
    ({"title": "ok", "kind": "urgent"}, "kind must be one of"),
    ({"title": "ok", "description": "d" * 4001}, "longer than 4000"),
])
def test_filing_validates_fields(host, body, reason):
    http, _operator, alpha, _beta = host
    response = http.post("/api/assistant/tasks", json=body, headers=credential(alpha["id"]))
    assert response.status_code == 400 and reason in response.json()["detail"]


def test_the_list_is_capped_rather_than_dropping(host, monkeypatch):
    http, _operator, alpha, _beta = host
    monkeypatch.setattr(operator_tasks, "MAX_TASKS", 2)
    ratchet = credential(alpha["id"])
    for title in ("one", "two"):
        assert http.post("/api/assistant/tasks", json={"title": title}, headers=ratchet).status_code == 201
    full = http.post("/api/assistant/tasks", json={"title": "three"}, headers=ratchet)
    assert full.status_code == 409
    assert "withdraw the tasks that no longer apply" in full.json()["detail"]
    with scope.bound(alpha["id"]):
        assert [row["title"] for row in operator_tasks.listing()] == ["one", "two"]


def test_titles_are_one_line_and_scrubbed(host):
    http, _operator, alpha, _beta = host
    token = "glpat-" + "A1b2C3d4E5f6G7h8I9j0"
    task = http.post("/api/assistant/tasks", json={"title": f"Merge\n  !12 {token}"},
                     headers=credential(alpha["id"])).json()
    assert "\n" not in task["title"] and token not in task["title"]


def test_a_note_the_digest_cannot_carry_is_refused_and_the_task_stays(host):
    http, operator, alpha, _beta = host
    ratchet = credential(alpha["id"])
    task = http.post("/api/assistant/tasks", json={"title": "t" * operator_tasks.MAX_TITLE_CHARS}, headers=ratchet).json()
    url = f"/api/assistant/tasks/{task['id']}/clear"
    long = http.post(url, params={"workspace_id": alpha["id"]},
                     json={"note": "n" * (operator_tasks.MAX_NOTE_CHARS + 1)}, headers=operator)
    assert long.status_code == 400
    assert pending(alpha["id"]) == []
    with scope.bound(alpha["id"]):
        assert [row["id"] for row in operator_tasks.listing()] == [task["id"]]
    full = http.post(url, params={"workspace_id": alpha["id"]},
                     json={"note": "n" * operator_tasks.MAX_NOTE_CHARS}, headers=operator)
    assert full.status_code == 200, full.text
    (note,) = pending(alpha["id"])
    assert note.data["note"] == "n" * operator_tasks.MAX_NOTE_CHARS


def test_a_refused_spool_leaves_the_task(host, monkeypatch):
    http, operator, alpha, _beta = host
    task = http.post("/api/assistant/tasks", json={"title": "Merge !12"}, headers=credential(alpha["id"])).json()

    def refuse(*_args, **_kwargs):
        raise assistant.AssistantError("the assistant inbox is full")

    monkeypatch.setattr(assistant, "notify", refuse)
    cleared = http.post(f"/api/assistant/tasks/{task['id']}/clear", params={"workspace_id": alpha["id"]},
                        json={}, headers=operator)
    assert cleared.status_code >= 400
    with scope.bound(alpha["id"]):
        assert [row["id"] for row in operator_tasks.listing()] == [task["id"]]


@pytest.mark.parametrize("title", ["Merge ‮!12", "Merge​ !12", "Merge \x07!12"])
def test_a_title_that_would_read_differently_is_refused(host, title):
    http, _operator, alpha, _beta = host
    response = http.post("/api/assistant/tasks", json={"title": title}, headers=credential(alpha["id"]))
    assert response.status_code == 400 and "non-printing" in response.json()["detail"]


def test_a_refusal_inside_a_conversation_request_stays_retryable(transport_host, fleet):  # noqa: F811
    client, _transports, _component = transport_host
    _project, _request, identity, headers = delivered(transport_host, fleet)
    headers = {**headers, "X-Lmer-Request-Id": identity}
    missing = client.delete("/api/assistant/tasks/t-00000000", headers=headers)
    assert missing.status_code == 404
    invalid = client.post("/api/assistant/tasks", json={"title": ""}, headers=headers)
    assert invalid.status_code == 400
    assert {row["state"] for row in actions(identity)} == {"refused"}
    filed = client.post("/api/assistant/tasks", json={"title": "Merge !12"}, headers=headers)
    assert filed.status_code == 201, filed.text


@pytest.mark.parametrize("note, stored", [
    ("merged, thanks 🤷\u200d♂️", "merged, thanks 🤷\u200d♂️"),
    ("ok 👨\u200d💻", "ok 👨\u200d💻"),
    ("line1\r\nline2\rline3", "line1\nline2\nline3"),
    ("\ufeffhi", "\ufeffhi"),
])
def test_ordinary_typed_notes_are_taken(host, note, stored):
    http, operator, alpha, _beta = host
    task = http.post("/api/assistant/tasks", json={"title": "Merge !12"}, headers=credential(alpha["id"])).json()
    sent = http.post(f"/api/assistant/tasks/{task['id']}/note", params={"workspace_id": alpha["id"]},
                     json={"note": note}, headers=operator)
    assert sent.status_code == 200, sent.text
    assert sent.json()["note"] == stored


@pytest.mark.parametrize("note", ["merged \u202e!21", "ok \u2066x\u2069", "done \x1b[2J", "bell \x07"])
def test_notes_refuse_bidi_and_terminal_controls(host, note):
    http, operator, alpha, _beta = host
    task = http.post("/api/assistant/tasks", json={"title": "Merge !12"}, headers=credential(alpha["id"])).json()
    refused = http.post(f"/api/assistant/tasks/{task['id']}/note", params={"workspace_id": alpha["id"]},
                        json={"note": note}, headers=operator)
    assert refused.status_code == 400 and "control" in refused.json()["detail"]
    assert pending(alpha["id"]) == []


@pytest.mark.parametrize("route", ["clear", "note"])
def test_a_digest_that_was_not_stored_is_an_error_and_the_task_stays(host, monkeypatch, route):
    http, operator, alpha, _beta = host
    task = http.post("/api/assistant/tasks", json={"title": "Merge !12"}, headers=credential(alpha["id"])).json()
    with monkeypatch.context() as patch:
        patch.setattr(assistant, "_write_state", lambda _state: False)
        answer = http.post(f"/api/assistant/tasks/{task['id']}/{route}", params={"workspace_id": alpha["id"]},
                           json={"note": "merged"}, headers=operator)
    assert answer.status_code == 503 and "could not be stored" in answer.json()["detail"]
    assert pending(alpha["id"]) == []
    with scope.bound(alpha["id"]):
        (left,) = operator_tasks.listing()
    assert left == task, "a refused spool leaves the task as it was, unmarked"


def test_without_projects_mode_a_clear_whose_digest_was_not_stored_fails_too(fleet, monkeypatch):  # noqa: F811
    assert not projects.enabled()
    task = operator_tasks.add({"title": "Merge !12"})
    operator = {"Authorization": f"Bearer {config.ensure_secret(fleet)}"}
    with TestClient(api.create_app(fleet, config.ensure_secret(fleet))) as http:
        with monkeypatch.context() as patch:
            patch.setattr(assistant, "_write_state", lambda _state: False)
            refused = http.post(f"/api/assistant/tasks/{task['id']}/clear", json={}, headers=operator)
        assert refused.status_code == 503, refused.text
        assert [row["id"] for row in operator_tasks.listing()] == [task["id"]]
        cleared = http.post(f"/api/assistant/tasks/{task['id']}/clear", json={}, headers=operator)
        assert cleared.status_code == 200, cleared.text
    (note,) = [note for note in assistant.read_state().pending if note.kind == operator_tasks.CLEARED]
    assert "repeat" not in note.data and "retry" not in note.note
    assert operator_tasks.listing() == []


def test_a_clear_retried_after_the_delete_failed_says_it_may_repeat(host, monkeypatch):
    http, operator, alpha, _beta = host
    task = http.post("/api/assistant/tasks", json={"title": "Merge !12"}, headers=credential(alpha["id"])).json()
    url = f"/api/assistant/tasks/{task['id']}/clear"
    real = operator_tasks._write

    def delete_fails(tasks):
        if not any(row["id"] == task["id"] for row in tasks):
            raise store.StoreError("disk full")
        real(tasks)

    with monkeypatch.context() as patch:
        patch.setattr(operator_tasks, "_write", delete_fails)
        failed = http.post(url, params={"workspace_id": alpha["id"]}, json={}, headers=operator)
    assert failed.status_code == 503
    (first,) = pending(alpha["id"])
    assert "repeat" not in first.data
    retried = http.post(url, params={"workspace_id": alpha["id"]}, json={"note": "merged"}, headers=operator)
    assert retried.status_code == 200, retried.text
    _first, second = pending(alpha["id"])
    assert second.data["repeat"] is True and "(retry: may repeat)" in second.note
    with scope.bound(alpha["id"]):
        assert operator_tasks.listing() == []


def test_an_unreadable_list_is_not_reported_as_empty(host):
    http, operator, alpha, _beta = host
    with scope.bound(alpha["id"]):
        path = operator_tasks._path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # A newer build's file: refused on every read and left as it is.
    path.write_text(json.dumps({"schema": store.SCHEMA_VERSION + 1, "tasks": []}))
    workspace = {"workspace_id": alpha["id"]}
    assert http.get("/api/assistant", params=workspace, headers=operator).json()["operator_tasks"] is None
    listed = http.get("/api/assistant/tasks", params=workspace, headers=operator)
    assert listed.status_code == 503 and "unavailable" in listed.json()["detail"]


def test_ctl_and_the_strip_take_the_server_s_own_limits():
    """Spelled in ``ctl`` and in the strip rather than imported, so pinned here."""
    assert ctl.TASK_KINDS == operator_tasks.KINDS
    strip = (REPO / "web" / "src" / "components" / "OperatorTasks.vue").read_text()
    assert re.findall(r"^const NOTE_LIMIT = (\d+)$", strip, flags=re.M) == [str(operator_tasks.MAX_NOTE_CHARS)]


@pytest.mark.parametrize("reachable", [True, False])
def test_ratchet_reads_the_task_section_only_with_the_platform_reachable(monkeypatch, reachable):
    strip_lmer_env(monkeypatch)
    monkeypatch.setenv("LMER_TASKDEF_ROOT", str(assistant.taskdef_dir().parent))
    if reachable:
        monkeypatch.setenv("LMER_PLATFORM_URL", "http://host.containers.internal:8600")
    rendered = render_taskdef_template(assistant.taskdef_dir() / "instructions.txt",
                                       extra_context={"instructions_file": "/x"})
    sections = [section for section in re.split(r"^## ", rendered, flags=re.M)
                if section.startswith("Tasks for the operator")]
    assert len(sections) == (1 if reachable else 0)
    if reachable:
        prose = " ".join(sections[0].split())
        assert "covers both \"I did it\" and \"this no longer matters\"" in prose
        assert "check the effect itself" in prose
        assert "For a decision or a re-test, the note is the effect; a clear with no note there is a dismissal" in prose
        assert "counts as merged once it does; check again before you call it dismissed" in prose
        assert "Any other clear whose effect you cannot verify is a dismissal" in prose
        assert "withdraw what no longer applies, or tell the operator the list is full" in prose


def test_a_task_carries_the_run_it_is_for(host):
    """Issue #753 (D30): the run whose time a clear or note credits, set by whoever files it."""
    http, _operator, alpha, _beta = host
    ratchet = credential(alpha["id"])
    key = "forge.test/team/app/fix-12"
    with scope.bound(alpha["id"]):
        runs.track("forge.test", "team/app", "fix-12")
    filed = http.post("/api/assistant/tasks", json={"title": "Merge !12", "run": f"lmer://run/{key}"},
                      headers=ratchet)
    assert filed.status_code == 201, filed.text
    assert filed.json()["run"] == key
    bad = http.post("/api/assistant/tasks", json={"title": "x", "run": "not a key"}, headers=ratchet)
    assert bad.status_code == 400
    cleared = http.patch(f"/api/assistant/tasks/{filed.json()['id']}", json={"run": ""}, headers=ratchet)
    assert cleared.status_code == 200 and "run" not in cleared.json()
    plain = http.post("/api/assistant/tasks", json={"title": "Rotate the token"}, headers=ratchet).json()
    assert "run" not in plain


def test_ratchet_knows_what_the_strip_s_time_button_asks(monkeypatch):
    """Issue 797: the strip's message and Ratchet's instructions are one contract."""
    strip_lmer_env(monkeypatch)
    monkeypatch.setenv("LMER_TASKDEF_ROOT", str(assistant.taskdef_dir().parent))
    monkeypatch.setenv("LMER_PLATFORM_URL", "http://host.containers.internal:8600")
    rendered = render_taskdef_template(assistant.taskdef_dir() / "instructions.txt",
                                       extra_context={"instructions_file": "/x"})
    prose = " ".join(rendered.split())
    strip = (REPO / "web" / "src" / "components" / "OperatorTasks.vue").read_text()
    sent = re.search(r"return `(I'm working on task \$\{task\.id\} now\$\{run\}\. [^`]+)`", strip)
    assert sent, "the strip no longer composes the message its instructions quote"
    assert "const run = task.run ? ` (run ${task.run})` : ''" in strip
    quoted = sent.group(1).replace("${task.id}", "<id>").replace("${run}", " (run <run key>)")
    assert f"`{quoted}`" in prose
    # The title is Ratchet's own filing text; it never comes back as the operator's words.
    assert "task.title" not in sent.group(1)
    assert "With a timer running on your project, `lmer-ctl time set --title '<title>'`" in prose
    assert ("With none running, or `running_elsewhere`, `lmer-ctl time start --project "
            "\"$LMER_WORKSPACE_ID\" --title '<title>'`") in prose
    assert "a `per_issue` value comes from the operator, never from a recent one" in prose
    # Review round 1 on the MR: what the click authorises, by id, quoting, and whom it acts for.
    assert ("It asks one thing: point their time at task `<id>`. Take the task by that id from "
            "`lmer-ctl task list`, and do nothing else on the strength of this message: a spawn, a stop, "
            "a merge or an answer still needs the operator's own words.") in prose
    assert "Single-quote it, with each `'` written as `'\\''`." in prose
    assert ("Pass `--record <record id>` on every `lmer-ctl time` call for this message, "
            "a retry after `missing` included.") in prose
    # The platform's s-... session id, not the work-record id in LMER_SESSION_ID.
    assert ("in `lmer-ctl comms <session_id>`, where `<session_id>` is the `session_id` in "
            "`lmer-ctl me` (not `$LMER_SESSION_ID`, which names your work record); after several "
            "clicks, the latest record carrying that same message.") in prose
    assert 'lmer-ctl comms "$LMER_SESSION_ID"' not in prose
    assert "since the button's" not in prose, "a conditional --record acts for an open request's sender"
    assert "A missing handler field (a tracker task id) follows the rules above." in prose
    missing_rules = prose.index("A start refused with `time_refused` and a `missing` list")
    assert missing_rules < prose.index("follows the rules above"), "the rules it points at moved"
