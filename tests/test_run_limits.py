"""Run limits per person (issue #764): limits, ownership and counting.

Liveness is the registry's; these tests stand it in with a set of live
session ids, so no process is started.
"""
from __future__ import annotations

import pytest

from lmer_platform import channel_routes, containers, grants, projects, registry, run_limits, store
from tests.conftest import strip_lmer_env

ALPHA_CHANNEL, BETA_CHANNEL = "C0ALPHA001", "C0BETA0001"
PEOPLE = ("robin", "sam")
COLLABORATOR = ["converse", "time", "answer", "steer", "start"]


@pytest.fixture
def aside(monkeypatch):
    """Session ids whose registry entry was set aside as corrupt."""
    ids: set = set()

    def set_aside_ids():
        return set(ids)

    monkeypatch.setattr(registry, "set_aside_ids", set_aside_ids)
    return ids


@pytest.fixture
def runtime(monkeypatch):
    """What the container runtime says per session: ``True`` a container exists,
    ``False`` none does. Unlisted sessions, or ``unavailable``, cannot be asked."""
    known: dict = {}

    def has_container(session_id):
        if known.get("unavailable") or session_id not in known:
            raise containers.DiscoveryError("no container runtime")
        return known[session_id]

    monkeypatch.setattr(containers, "has_container", has_container)
    return known


@pytest.fixture
def live(monkeypatch, aside, runtime):
    """The live session ids the registry reports; ``"unreadable"`` in it makes a
    strict listing fail and a lenient one come back empty, as a failed listing does."""
    alive: set = set()

    def list_sessions(*, live_only=True, strict=False):
        assert live_only, "run limits count live sessions only"
        if "unreadable" in alive:
            if strict:
                raise store.StoreError("sessions directory unreadable")
            return []
        return [{"id": session, "live": True, "task": {"taskdef": "develop", "target": f"t-{session}"},
                 "run": {"host": "git.example.org", "project": "group/repo", "slug": f"run-{session}"}}
                for session in sorted(alive)]

    monkeypatch.setattr(registry, "list_sessions", list_sessions)
    return alive


@pytest.fixture
def platform(tmp_path, monkeypatch, live):
    strip_lmer_env(monkeypatch)
    monkeypatch.setattr(store, "PLATFORM_DIR", str(tmp_path / "platform"))
    projects.migrate()
    alpha, beta = projects.create("alpha"), projects.create("beta")
    channel_routes.replace(alpha["id"], [ALPHA_CHANNEL])
    channel_routes.replace(beta["id"], [BETA_CHANNEL])
    grants.add("robin", "any", COLLABORATOR, known=PEOPLE)
    return alpha["id"], beta["id"]


def _request(project, channel=ALPHA_CHANNEL, *, person="robin", scopes=COLLABORATOR, identity="r1"):
    return {"id": identity, "person": person, "scopes": scopes, "transport": "slack",
            "conversation": channel, "project_id": project}


def _start(live, session, request):
    """What a start that passed does: the session is alive and owned."""
    owner = run_limits.owner_for(request)
    assert run_limits.refusal(owner) is None
    run_limits.record(session, owner)
    live.add(session)


def test_no_limit_is_the_default_and_never_refuses(platform, live):
    alpha, _ = platform
    assert run_limits.limits_of("robin") == {"per_channel": None, "total": None}
    for index in range(5):
        _start(live, f"s-{index}", _request(alpha))
    assert len(run_limits.live_owned("robin")) == 5


def test_a_person_at_their_channel_limit_is_refused_there_and_not_elsewhere(platform, live):
    alpha, beta = platform
    run_limits.set_limits("robin", {"per_channel": 2, "total": 5}, known=PEOPLE)
    _start(live, "s-1", _request(alpha))
    _start(live, "s-2", _request(alpha))

    refused = run_limits.refusal(run_limits.owner_for(_request(alpha)))
    assert refused["code"] == "run_limit_reached"
    assert (refused["limit"], refused["allowed"], refused["person"]) == ("channel", 2, "robin")
    assert [run["session"] for run in refused["runs"]] == ["s-1", "s-2"]
    assert refused["runs"][0]["run"] == "git.example.org/group/repo/run-s-1"
    assert refused["message"] == "robin has 2 live runs in this channel (limit 2)."

    assert run_limits.refusal(run_limits.owner_for(_request(beta, BETA_CHANNEL))) is None


def test_a_person_at_their_total_limit_is_refused_everywhere(platform, live):
    alpha, beta = platform
    run_limits.set_limits("robin", {"per_channel": 5, "total": 2}, known=PEOPLE)
    _start(live, "s-1", _request(alpha))
    _start(live, "s-2", _request(beta, BETA_CHANNEL))

    for project, channel in ((alpha, ALPHA_CHANNEL), (beta, BETA_CHANNEL), (alpha, "C0OTHER001")):
        refused = run_limits.refusal(run_limits.owner_for(_request(project, channel)))
        assert (refused["limit"], refused["allowed"]) == ("total", 2)
        assert {run["project_id"] for run in refused["runs"]} == {project}
        assert len(refused["runs"]) + refused["elsewhere"] == 2


def test_the_channel_limit_is_named_first_when_both_are_reached(platform, live):
    alpha, _ = platform
    run_limits.set_limits("robin", {"per_channel": 1, "total": 1}, known=PEOPLE)
    _start(live, "s-1", _request(alpha))
    assert run_limits.refusal(run_limits.owner_for(_request(alpha)))["limit"] == "channel"


def test_zero_means_none_may_start(platform):
    alpha, _ = platform
    run_limits.set_limits("robin", {"per_channel": None, "total": 0}, known=PEOPLE)
    refused = run_limits.refusal(run_limits.owner_for(_request(alpha)))
    assert refused["message"] == "robin may not start runs in total (limit 0)."
    assert refused["runs"] == []


def test_a_request_stamped_operator_is_never_refused_but_still_owns_its_run(platform, live):
    alpha, _ = platform
    run_limits.set_limits("robin", {"per_channel": 0, "total": 0}, known=PEOPLE)
    owner = run_limits.owner_for(_request(alpha, scopes=COLLABORATOR + ["operator"]))
    assert run_limits.refusal(owner) is None
    run_limits.record("s-op", owner)
    live.add("s-op")
    assert [run["session"] for run in run_limits.live_owned("robin")] == ["s-op"]


def _owner_rows():
    with projects.reader() as db:
        return [row["session"] for row in db.execute("SELECT session FROM session_owners ORDER BY session")]


def test_only_live_sessions_count_and_ended_rows_go_at_the_next_recorded_start(platform, live):
    alpha, _ = platform
    run_limits.set_limits("robin", {"per_channel": None, "total": 1}, known=PEOPLE)
    _start(live, "s-1", _request(alpha))
    assert run_limits.refusal(run_limits.owner_for(_request(alpha))) is not None

    live.discard("s-1")
    assert run_limits.live_owned("robin") == []
    assert run_limits.refusal(run_limits.owner_for(_request(alpha))) is None
    assert _owner_rows() == ["s-1"], "a check prunes nothing"
    _start(live, "s-2", _request(alpha))
    assert _owner_rows() == ["s-2"]


def test_an_unreadable_registry_refuses_to_count_and_drops_no_row(platform, live):
    alpha, _ = platform
    run_limits.set_limits("robin", {"per_channel": None, "total": 2}, known=PEOPLE)
    _start(live, "s-1", _request(alpha))
    live.add("unreadable")
    with pytest.raises(store.StoreError):
        run_limits.refusal(run_limits.owner_for(_request(alpha)))
    run_limits.record("s-2", run_limits.owner_for(_request(alpha)))
    assert _owner_rows() == ["s-1", "s-2"], "a failed listing must not read as every run having ended"


def test_the_refusal_lists_only_this_project_s_runs_and_counts_the_rest(platform, live):
    alpha, beta = platform
    run_limits.set_limits("robin", {"per_channel": None, "total": 2}, known=PEOPLE)
    _start(live, "s-alpha", _request(alpha))
    _start(live, "s-beta", _request(beta, BETA_CHANNEL))
    refused = run_limits.refusal(run_limits.owner_for(_request(alpha, "C0OTHER001")))
    assert [run["session"] for run in refused["runs"]] == ["s-alpha"]
    assert refused["elsewhere"] == 1
    assert refused["message"] == "robin has 2 live runs in total (limit 2)."


def test_a_resume_for_another_person_moves_the_run_to_them(platform, live):
    alpha, _ = platform
    grants.add("sam", "any", COLLABORATOR, known=PEOPLE)
    _start(live, "s-1", _request(alpha))
    # The first session exits; the resume for sam's request is a new session.
    live.discard("s-1")
    _start(live, "s-2", _request(alpha, person="sam", identity="r2"))
    assert run_limits.live_owned("robin") == []
    assert [run["session"] for run in run_limits.live_owned("sam")] == ["s-2"]


@pytest.mark.parametrize("request_", [
    None,
    {"id": "r1", "person": None, "scopes": None, "transport": "slack", "conversation": ALPHA_CHANNEL,
     "project_id": "p"},
    {"id": "r1", "person": "robin", "scopes": None, "transport": "slack", "conversation": ALPHA_CHANNEL,
     "project_id": "p"},
], ids=["no-request", "no-person", "admitted-before-grants"])
def test_a_start_with_no_person_behind_it_has_no_owner(platform, request_):
    run_limits.set_limits("robin", {"per_channel": 0, "total": 0}, known=PEOPLE)
    assert run_limits.owner_for(request_) is None
    assert run_limits.refusal(None) is None


def test_nothing_is_owned_before_grants_are_active(tmp_path, monkeypatch, live):
    strip_lmer_env(monkeypatch)
    monkeypatch.setattr(store, "PLATFORM_DIR", str(tmp_path / "platform"))
    projects.migrate()
    assert run_limits.owner_for(_request(projects.GENERAL)) is None


@pytest.mark.parametrize("body", [
    {"per_channel": -1, "total": None}, {"per_channel": None, "total": 1.5}, {"per_channel": None, "total": "3"},
    {"per_channel": None, "total": True}, {"per_channel": None, "total": run_limits.MAX_LIMIT + 1},
    {"per_channel": "", "total": None}, {"total": 3}, {}, {"per_channel": 1, "total": 2, "other": 1}, ["total"],
], ids=["negative", "fraction", "string", "bool", "too-large", "empty-string", "field-left-out", "empty",
        "extra-field", "not-an-object"])
def test_limits_must_be_whole_numbers_or_null(platform, body):
    with pytest.raises(projects.ProjectError) as refused:
        run_limits.set_limits("robin", body, known=PEOPLE)
    assert refused.value.code == "limit_invalid"


def test_limits_need_a_listed_person(platform):
    with pytest.raises(projects.ProjectError) as refused:
        run_limits.set_limits("nobody", {"per_channel": None, "total": 1}, known=PEOPLE)
    assert (refused.value.code, refused.value.status) == ("person_unknown", 404)


def test_null_for_both_clears_the_limits(platform):
    run_limits.set_limits("robin", {"per_channel": 1, "total": 2}, known=PEOPLE)
    assert run_limits.all_limits() == {"robin": {"per_channel": 1, "total": 2}}
    run_limits.set_limits("robin", {"per_channel": None, "total": None}, known=PEOPLE)
    assert run_limits.all_limits() == {}


def test_removing_a_person_drops_their_limits_and_their_runs(platform, live):
    alpha, _ = platform
    run_limits.set_limits("robin", {"per_channel": None, "total": 3}, known=PEOPLE)
    _start(live, "s-1", _request(alpha))
    run_limits.remove_person("robin")
    assert run_limits.all_limits() == {}
    assert run_limits.live_owned("robin") == [], "whoever is added under the key must not inherit robin's runs"
    assert _owner_rows() == []


def test_a_set_aside_run_counts_and_stays_while_the_runtime_cannot_say(platform, live, aside, runtime):
    alpha, _ = platform
    runtime["unavailable"] = True
    run_limits.set_limits("robin", {"per_channel": None, "total": 1}, known=PEOPLE)
    _start(live, "s-1", _request(alpha))
    # read_json moves a corrupt entry aside, so the listing no longer has it.
    live.discard("s-1")
    aside.add("s-1")
    for _check in range(2):
        refused = run_limits.refusal(run_limits.owner_for(_request(alpha)))
        assert refused is not None and refused["limit"] == "total"
        assert refused["runs"] == [{"session": "s-1", "transport": "slack", "conversation": ALPHA_CHANNEL,
                                    "project_id": alpha, "run": None, "taskdef": None, "target": None,
                                    "entry_unreadable": True}]
    run_limits.record("s-2", run_limits.owner_for(_request(alpha, scopes=COLLABORATOR + ["operator"])))
    assert _owner_rows() == ["s-1", "s-2"], "a set-aside session has not ended"
    assert run_limits.live_counts() == {"robin": 1}


def test_a_set_aside_run_with_no_container_left_has_ended_and_stops_counting(platform, live, aside, runtime):
    alpha, _ = platform
    run_limits.set_limits("robin", {"per_channel": None, "total": 1}, known=PEOPLE)
    _start(live, "s-1", _request(alpha))
    live.discard("s-1")
    aside.add("s-1")
    runtime["s-1"] = False
    assert run_limits.refusal(run_limits.owner_for(_request(alpha))) is None
    assert _owner_rows() == [], "its owner row is retired with it"


def test_a_set_aside_run_whose_container_is_still_there_keeps_counting(platform, live, aside, runtime):
    alpha, _ = platform
    run_limits.set_limits("robin", {"per_channel": None, "total": 1}, known=PEOPLE)
    _start(live, "s-1", _request(alpha))
    live.discard("s-1")
    aside.add("s-1")
    runtime["s-1"] = True
    refused = run_limits.refusal(run_limits.owner_for(_request(alpha)))
    assert [run["session"] for run in refused["runs"]] == ["s-1"]
    run_limits.record("s-2", run_limits.owner_for(_request(alpha, scopes=COLLABORATOR + ["operator"])))
    assert _owner_rows() == ["s-1", "s-2"]

    # The container goes: the next recorded start retires the row.
    runtime["s-1"] = False
    live.add("s-2")
    run_limits.record("s-3", run_limits.owner_for(_request(alpha, scopes=COLLABORATOR + ["operator"])))
    assert _owner_rows() == ["s-2", "s-3"]


@pytest.mark.parametrize("listed, expected", [("abc123\n", True), ("", False)])
def test_has_container_asks_the_runtime_for_that_session_only(monkeypatch, listed, expected):
    asked = []

    def query(args, **_kwargs):
        asked.append(args)
        return listed

    monkeypatch.setattr(containers, "_runtime", lambda: "podman")
    monkeypatch.setattr(containers, "_query", query)
    assert containers.has_container("s-1") is expected
    assert asked[0][:3] == ["podman", "ps", "-a"]
    assert f"label={containers.LABEL_PLATFORM_SESSION}=s-1" in asked[0]


def test_has_container_cannot_say_without_a_runtime(monkeypatch):
    def missing():
        raise containers.DiscoveryError("no container runtime")

    monkeypatch.setattr(containers, "_runtime", missing)
    with pytest.raises(containers.DiscoveryError):
        containers.has_container("s-1")
