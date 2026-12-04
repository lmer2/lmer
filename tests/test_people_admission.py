"""Admission of Slack and Matrix mentions from grants (issue #754, T5).

Transport clients are fakes; no Slack workspace or Matrix homeserver is contacted.
What must hold once the first grant is saved: a mention is admitted only from a
registered person whose grant reaches the place and its project, and carries
that person's scopes as a stamp; nobody else gets an answer; a person with a
grant elsewhere gets one line naming their places; a reply under Ratchet's DM
still needs the DM env list and carries the scopes the person holds there.
"""
from __future__ import annotations

import pytest

from lmer_cli import dm_parents
from lmer_platform import channel_routes, grants, people, project_requests, project_threads, projects, store
from lmer_platform import config as cfg
from tests.test_assistant_mentions import MATRIX_USER, ROOM, SLACK_USER, body
from tests.test_platform_project_transports import _link, _next, _post, transport_host  # noqa: F401
from tests.test_platform_projects import fleet  # noqa: F401

CHANNEL = "C0123ABCD"
OTHER_CHANNEL = "C0OTHER001"
CONVERSATION = {"slack": CHANNEL, "matrix": ROOM}
SENDER = {"slack": SLACK_USER, "matrix": MATRIX_USER}
PEOPLE = [{"key": "robin", "name": "Robin", "slack": [SLACK_USER], "matrix": [MATRIX_USER]},
          {"key": "sam", "name": "Sam", "slack": ["U0SAM00001"]}]
TRANSPORTS = pytest.mark.parametrize("transport", ["slack", "matrix"])


@pytest.fixture
def host(transport_host):
    client, transports, _component = transport_host
    store.write_json(cfg.config_path(), {"people": PEOPLE})
    alpha, beta = projects.create("Example Alpha"), projects.create("Example Beta")
    channel_routes.replace(alpha["id"], [CHANNEL, ROOM])
    channel_routes.replace(beta["id"], [OTHER_CHANNEL])
    return client, transports, alpha["id"], beta["id"]


def _grant(person, place="channel", scopes=("converse",), channel=None):
    grants.add(person, place, list(scopes), channel=channel, known=[person["key"] for person in PEOPLE])


def _mention(transport, text="help with this", *, suffix="next"):
    return _next(body(transport), text=text, suffix=suffix)


def _queued_note(workspace_id):
    state = projects.get(workspace_id)["assistant_state"]
    return [note for note in state["pending"] if note["kind"] == "conversation_request"]


@TRANSPORTS
def test_before_the_first_grant_mentions_follow_the_env_lists_and_carry_no_stamp(host, transport):
    client, _transports, alpha, _beta = host
    result = _post(client, _mention(transport))
    assert (result["status"], result["workspace_id"]) == ("accepted", alpha)
    row = project_requests.get(result["request_id"])
    assert row["scopes"] is None and row["person"] is None
    assert _queued_note(alpha)[0]["data"]["instruction"].startswith(f"[{transport} · {SENDER[transport]}]")


@TRANSPORTS
def test_a_granted_person_is_admitted_with_the_stamp_and_without_the_env_list(host, transport, monkeypatch):
    client, _transports, alpha, _beta = host
    monkeypatch.delenv("LMER_SLACK_DM_ALLOWED_USERS")
    monkeypatch.delenv("LMER_MATRIX_ALLOWED_USERS")
    _grant("robin", channel=CONVERSATION[transport], scopes=("converse", "time"))

    result = _post(client, _mention(transport))
    assert (result["status"], result["workspace_id"]) == ("accepted", alpha)
    row = project_requests.get(result["request_id"])
    assert (row["person"], row["scopes"]) == ("robin", ["converse", "time"])
    data = _queued_note(alpha)[0]["data"]
    assert data["instruction"].startswith(f"[{transport} · robin · authority=converse+time] ")
    assert (data["person"], data["scopes"]) == ("robin", ["converse", "time"])


@TRANSPORTS
@pytest.mark.parametrize("who", ["stranger", "registered without a grant"])
def test_no_grant_means_silence(host, transport, who, caplog):
    client, transports, alpha, _beta = host
    _grant("sam", place="any")  # grants are active, but not for this sender
    if who == "stranger":
        store.write_json(cfg.config_path(), {"people": PEOPLE[1:]})
    caplog.set_level("INFO", logger="lmer_platform.mention_routing")

    result = _post(client, _mention(transport))
    assert (result["status"], result["reason"]) == ("ignored", "no_grant")
    assert transports[transport].posts == []
    assert projects.status(alpha)["pending"] == 0
    assert "allow_list=grants" in caplog.text and "help with this" not in caplog.text


@TRANSPORTS
def test_a_grant_elsewhere_gets_one_line_naming_the_places(host, transport):
    client, transports, alpha, beta = host
    _grant("robin", channel=OTHER_CHANNEL)
    request = _mention(transport)

    result = _post(client, request)
    assert result["status"] == "refused"
    assert projects.status(alpha)["pending"] == projects.status(beta)["pending"] == 0
    [(_where, _root, text)] = transports[transport].posts
    assert "You can reach Ratchet in" in text
    assert (f"<#{OTHER_CHANNEL}>" if transport == "slack" else OTHER_CHANNEL) in text
    assert project_threads.ownership(_link(request), None) == [], "a refused request claims no thread"

    assert _post(client, request)["status"] == "duplicate"
    assert len(transports[transport].posts) == 1, "a replayed event posts nothing more"


@TRANSPORTS
def test_naming_another_project_does_not_carry_the_grant_there(host, transport):
    client, transports, alpha, beta = host
    _grant("robin", channel=CONVERSATION[transport])
    result = _post(client, _mention(transport, "example beta please deploy"))
    assert result["status"] == "refused"
    assert projects.status(beta)["pending"] == 0
    assert len(transports[transport].posts) == 1


def test_an_any_channel_grant_reaches_each_channels_own_project(host):
    client, _transports, alpha, beta = host
    _grant("robin", place="any", scopes=("converse", "steer"))
    first = _post(client, _mention("slack", suffix="first"))
    other = _next(body("slack"), suffix="second")
    other["conversation"] = OTHER_CHANNEL
    other["event"] = {**other["event"], "channel": OTHER_CHANNEL}
    second = _post(client, other)
    assert (first["workspace_id"], second["workspace_id"]) == (alpha, beta)
    assert project_requests.get(second["request_id"])["scopes"] == ["converse", "steer"]


def _dm_reply(fleet, alpha, transport):
    projects.reconcile(fleet)
    session = projects.status(alpha)["session_id"]
    request = _next(body(transport, threaded=True, dm=True, mention=False), text="following up")
    dm_parents.remember({"conversation": {"permalink": _link(request), "recipient": SENDER[transport]}}, session)
    return request


@TRANSPORTS
def test_a_dm_reply_still_needs_the_env_list_once_grants_are_active(host, fleet, transport, monkeypatch):
    client, _transports, alpha, _beta = host
    _grant("robin", place="any", scopes=("converse",))
    monkeypatch.setenv("LMER_SLACK_DM_ALLOWED_USERS" if transport == "slack" else "LMER_MATRIX_ALLOWED_USERS", "")
    result = _post(client, _dm_reply(fleet, alpha, transport))
    assert (result["status"], result["reason"]) == ("ignored", "denied")


@TRANSPORTS
def test_a_dm_reply_carries_the_scopes_the_person_holds_in_its_project(host, fleet, transport):
    client, _transports, alpha, _beta = host
    _grant("robin", channel=CONVERSATION[transport], scopes=("converse", "answer"))
    result = _post(client, _dm_reply(fleet, alpha, transport))
    assert (result["status"], result["workspace_id"]) == ("accepted", alpha)
    assert project_requests.get(result["request_id"])["scopes"] == ["converse", "answer"]


@TRANSPORTS
def test_a_dm_reply_without_scopes_in_its_project_is_refused_silently(host, fleet, transport):
    client, transports, alpha, _beta = host
    _grant("robin", channel=OTHER_CHANNEL)  # reaches beta only
    result = _post(client, _dm_reply(fleet, alpha, transport))
    assert result["status"] == "refused"
    assert transports[transport].posts == []
    assert projects.status(alpha)["pending"] == 0


# --- review of slice 1: the paths a refusal or a handoff could slip through ---------

def _admitted(client, transport, alpha):
    request = _mention(transport)
    result = _post(client, request)
    assert (result["status"], result["workspace_id"]) == ("accepted", alpha)
    return request, result["request_id"]


@TRANSPORTS
def test_a_handoff_to_a_project_the_sender_cannot_reach_leaves_the_thread_where_it_is(host, transport):
    client, _transports, alpha, beta = host
    _grant("robin", channel=CONVERSATION[transport])
    request, _identity = _admitted(client, transport, alpha)
    before = project_threads.ownership(_link(request), None)

    with pytest.raises(projects.ProjectError) as refused:
        project_requests.release_thread(_link(request), workspace_id=alpha, to=beta, reason="theirs")
    assert (refused.value.code, refused.value.status) == ("handoff_refused", 403)
    assert project_threads.ownership(_link(request), None) == before
    assert projects.status(beta)["pending"] == 0


@TRANSPORTS
def test_a_handoff_carries_the_senders_scopes_in_the_target(host, transport):
    client, _transports, alpha, beta = host
    _grant("robin", place="any", scopes=("converse", "steer"))
    request, _identity = _admitted(client, transport, alpha)

    result = project_requests.release_thread(_link(request), workspace_id=alpha, to=beta, reason="theirs")
    handed = project_requests.get(result["request_id"])
    assert (handed["project_id"], handed["person"], handed["scopes"]) == (beta, "robin", ["converse", "steer"])
    assert _queued_note(beta)[0]["data"]["instruction"].startswith(f"[{transport} · robin · authority=converse+steer]")


@TRANSPORTS
def test_a_refused_request_is_never_acted_on_listed_or_handed_off(host, transport):
    client, _transports, alpha, beta = host
    _grant("robin", channel=OTHER_CHANNEL)
    request = _mention(transport)
    refused = _post(client, request)
    assert refused["status"] == "refused"

    with pytest.raises(projects.ProjectError) as denied:
        project_requests.authorize(refused["request_id"], alpha)
    assert denied.value.code == "request_refused"
    assert project_requests.listing(alpha) == []
    assert [row["id"] for row in project_requests.listing(alpha, include_refused=True)] == [refused["request_id"]]
    with pytest.raises(projects.ProjectError) as unclaimed:
        project_requests.release_thread(_link(request), workspace_id=alpha, to=beta, reason="theirs")
    assert unclaimed.value.status == 403 and "holds no claim" in str(unclaimed.value)
    assert projects.status(beta)["pending"] == 0


@TRANSPORTS
def test_a_thread_owned_by_another_projects_run_carries_nothing_from_the_channel_grant(host, fleet, transport):
    client, transports, alpha, beta = host
    _grant("robin", channel=CONVERSATION[transport])
    projects.reconcile(fleet)
    request = body(transport, threaded=True)
    project_threads.remember(projects.status(beta)["session_id"], _link(request))

    result = _post(client, request)
    assert result["status"] == "refused"
    assert projects.status(beta)["pending"] == projects.status(alpha)["pending"] == 0


def _reply(request, text, suffix, digit):
    """A later message in the thread with its own identity on either transport."""
    reply = _next(request, text=text, suffix=suffix)
    if reply["transport"] == "slack":
        reply["event"] = {**reply["event"], "ts": f"170000000{digit}.000001"}
    return reply


@TRANSPORTS
def test_a_choice_needs_a_project_the_sender_reaches_and_can_be_made_again(host, fleet, transport):
    client, _transports, alpha, beta = host
    _grant("robin", channel=CONVERSATION[transport])
    projects.reconcile(fleet)
    request = body(transport, threaded=True)
    for project in (alpha, beta):
        project_threads.remember(projects.status(project)["session_id"], _link(request))
    first = _post(client, request)
    assert first["status"] == "project_required"

    wrong = _post(client, _reply(request, f"project {first['request_id']} {beta}", "wrong", "7"))
    assert wrong["status"] == "refused"
    assert project_requests.get(first["request_id"])["state"] == "choice", "they may still choose again"

    right = _post(client, _reply(request, f"project {first['request_id']} {alpha}", "right", "8"))
    assert right["workspace_id"] == alpha
    original = project_requests.get(first["request_id"])
    assert (original["person"], original["scopes"]) == ("robin", ["converse"])


def test_a_request_prepared_before_the_first_grant_is_retried_not_admitted_unscoped(host):
    _client, _transports, alpha, _beta = host
    _grant("robin", place="any")
    payload = {"entry": "mention", "source": {"channel": "slack", "author": SLACK_USER, "ref": "1.0"},
               "sender": SLACK_USER, "conversation": CHANNEL, "root": "1.0", "permalink": "https://x/1",
               "message": {"id": "1.0", "sender": SLACK_USER, "text": "hi", "clipped": False}, "backlog": []}
    with pytest.raises(project_requests.ThreadError) as retried:
        project_requests.admit("race", payload, None, access=None)
    assert retried.value.status == 503
    assert projects.status(alpha)["pending"] == 0


def test_a_stale_default_person_does_not_empty_the_access_registry(host):
    store.write_json(cfg.config_path(), {"people": PEOPLE, "default_person": "gone"})
    registry = people.Registry.for_access(cfg.load())
    assert registry.person_for_sender("slack", SLACK_USER) == "robin"


# --- review of !514: handoffs with no person, widening, choices, refused content ---------

SAM = "U0SAM00001"


@TRANSPORTS
def test_an_operator_handoff_of_a_thread_with_no_request_is_unscoped_not_refused(host, transport):
    _client, _transports, alpha, beta = host
    _grant("robin", place="any")  # grants are active
    link = _link(body(transport, threaded=True))
    project_threads.choose_unbound(link, alpha)

    result = project_requests.release_thread(link, workspace_id=alpha, to=beta, reason="theirs", by="operator")
    handed = project_requests.get(result["request_id"])
    assert (handed["project_id"], handed["person"], handed["scopes"]) == (beta, None, None)


@TRANSPORTS
def test_a_run_claimed_thread_hands_off_unscoped(host, fleet, transport):
    _client, _transports, alpha, beta = host
    _grant("robin", place="any")
    projects.reconcile(fleet)
    link = _link(body(transport, threaded=True))
    project_threads.remember(projects.status(alpha)["session_id"], link)

    result = project_requests.release_thread(link, workspace_id=alpha, to=beta, reason="theirs")
    assert project_requests.get(result["request_id"])["scopes"] is None


@TRANSPORTS
def test_a_request_from_before_the_first_grant_hands_off_unscoped(host, transport):
    client, _transports, alpha, beta = host
    request, identity = _admitted(client, transport, alpha)
    assert project_requests.get(identity)["scopes"] is None
    _grant("robin", place="any")

    result = project_requests.release_thread(_link(request), workspace_id=alpha, to=beta, reason="theirs")
    assert project_requests.get(result["request_id"])["scopes"] is None


@TRANSPORTS
def test_a_handoff_never_carries_more_than_the_request_it_hands_on(host, transport):
    client, _transports, alpha, beta = host
    _grant("robin", place="any", scopes=("converse",))
    _grant("robin", channel=OTHER_CHANNEL, scopes=("converse", "steer", "start", "operator"))  # reaches beta
    request, identity = _admitted(client, transport, alpha)
    assert project_requests.get(identity)["scopes"] == ["converse"]

    result = project_requests.release_thread(_link(request), workspace_id=alpha, to=beta, reason="theirs")
    handed = project_requests.get(result["request_id"])
    assert (handed["person"], handed["scopes"]) == ("robin", ["converse"])


def test_a_handoff_carries_the_person_of_the_request_being_served(host):
    client, _transports, alpha, beta = host
    store.write_json(cfg.config_path(), {"people": PEOPLE})
    _grant("robin", place="any", scopes=("converse", "steer"))
    _grant("sam", place="any", scopes=("converse",))
    first = _next(body("slack", threaded=True), text="robin asks", suffix="robin")
    first["event"] = {**first["event"], "ts": "1700000007.000001"}
    robin = _post(client, first)
    later = _next(body("slack", threaded=True), text="sam asks", suffix="sam")
    later["event"] = {**later["event"], "ts": "1700000008.000001", "user": SAM}
    assert _post(client, later)["status"] == "accepted"

    result = project_requests.release_thread(_link(first), workspace_id=alpha, to=beta, reason="theirs",
                                             bound=robin["request_id"])
    handed = project_requests.get(result["request_id"])
    assert (handed["person"], handed["scopes"]) == ("robin", ["converse", "steer"])
    # The whole handoff is robin's request: never sam's words under robin's stamp.
    assert handed["sender"] == SLACK_USER and handed["payload"]["sender"] == SLACK_USER
    assert handed["payload"]["message"]["text"] == "robin asks"
    assert handed["payload"]["handoff"]["from_request"] == robin["request_id"]


def _named(text, transport="slack", suffix="named"):
    return _reply(body(transport), text, suffix, "9")


@pytest.mark.parametrize("cause", ["two names", "not the owner", "ownership conflict"])
def test_a_choice_prompt_names_only_projects_the_person_reaches_from_here(host, fleet, cause):
    client, transports, alpha, beta = host
    example = projects.create("Example")
    _grant("robin", channel=CHANNEL)  # reaches alpha, the channel's project
    projects.reconcile(fleet)
    if cause == "two names":
        projects.update(alpha, {"name": "Example Alpha"})
        request = _named("example alpha hi")
    else:
        request = body("slack", threaded=True)
        owners = [beta] if cause == "not the owner" else [alpha, beta]
        for project in owners:
            project_threads.remember(projects.status(project)["session_id"], _link(request))
        if cause == "not the owner":
            request = _next(request, text="example hi", suffix="choice")
    result = _post(client, request)
    assert result["status"] == "project_required", result
    [(_where, _root, text)] = transports["slack"].posts
    assert example["id"] not in text and beta not in text
    assert alpha in text


def test_with_no_reachable_project_a_choice_is_the_wrong_place_line(host, fleet):
    client, transports, alpha, beta = host
    _grant("robin", channel=OTHER_CHANNEL)  # beta's channel only
    projects.reconcile(fleet)
    request = body("slack", threaded=True)
    for project in (alpha, beta):
        project_threads.remember(projects.status(project)["session_id"], _link(request))
    assert _post(client, request)["status"] == "refused"
    [(_where, _root, text)] = transports["slack"].posts
    assert "You can reach" in text and alpha not in text


def test_a_refused_request_keeps_no_text_or_backlog(host):
    client, _transports, _alpha, _beta = host
    _grant("robin", channel=OTHER_CHANNEL)
    refused = _post(client, _mention("slack", "the secret plan"))
    row = project_requests.get(refused["request_id"])
    assert row["payload"]["message"]["text"] == "" and row["payload"]["backlog"] == []
    assert "the secret plan" not in repr(row)


def test_refused_requests_do_not_push_a_live_one_out_of_the_listing(host, monkeypatch):
    client, _transports, alpha, _beta = host
    _grant("robin", channel=CHANNEL)
    live = _post(client, _mention("slack", suffix="live"))
    _grant("sam", channel=OTHER_CHANNEL)
    for index in range(3):
        noise = _reply(body("slack"), "hi", f"noise{index}", str(index))
        noise["event"] = {**noise["event"], "user": SAM}
        assert _post(client, noise)["status"] == "refused"
    monkeypatch.setattr(project_requests, "_LISTING_LIMIT", 2)
    assert [row["id"] for row in project_requests.listing(alpha)] == [live["request_id"]]


@TRANSPORTS
def test_an_operator_handoff_that_carries_nothing_is_stamped_none(host, transport):
    client, _transports, alpha, beta = host
    _grant("robin", channel=CONVERSATION[transport])  # reaches alpha only
    request, _identity = _admitted(client, transport, alpha)

    result = project_requests.release_thread(_link(request), workspace_id=alpha, to=beta, reason="theirs",
                                             by="operator")
    handed = project_requests.get(result["request_id"])
    assert (handed["person"], handed["scopes"]) == ("robin", [])
    assert _queued_note(beta)[0]["data"]["instruction"].startswith(f"[{transport} · robin · authority=none]")


def test_a_repeated_handoff_with_grants_active_finds_the_first(host):
    """A lost response is retried without a binding: the first handoff cleared it."""
    client, _transports, alpha, beta = host
    store.write_json(cfg.config_path(), {"people": PEOPLE})
    _grant("robin", place="any", scopes=("converse", "steer"))
    _grant("sam", place="any", scopes=("converse",))
    first = _next(body("slack", threaded=True), text="robin asks", suffix="robin")
    first["event"] = {**first["event"], "ts": "1700000007.000001"}
    robin = _post(client, first)
    later = _next(body("slack", threaded=True), text="sam asks", suffix="sam")
    later["event"] = {**later["event"], "ts": "1700000008.000001", "user": SAM}
    assert _post(client, later)["status"] == "accepted"

    handed = project_requests.release_thread(_link(first), workspace_id=alpha, to=beta, reason="theirs",
                                             bound=robin["request_id"])
    again = project_requests.release_thread(_link(first), workspace_id=alpha, to=beta, reason="theirs")
    assert again.get("duplicate") is True
    assert again["request_id"] == handed["request_id"]
