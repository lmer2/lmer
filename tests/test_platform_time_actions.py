"""Actions in the control UI count as activity (issue #753, D29, D30, D32).

:meth:`ActivityConsumer.note_action` on the same isolated platform as
``test_platform_timetrack_activity``: a real tracker, projects database and
tracked-runs index, an injected clock, and the consumer's pass run with
``tick``. The routes that call it are covered in
``test_platform_time_action_routes``.
"""
from datetime import timedelta

import pytest

from lmer_platform import config as cfg
from lmer_platform import meta, projects, runs, store
from lmer_platform.people import Registry
from lmer_platform.timetrack import NOTED, REFRESHED, STARTED
from lmer_platform.timetrack_activity import ACTION_TERMINAL, TERMINAL_THROTTLE_SECONDS, ActivityConsumer
from tests.test_platform_projects import fleet  # noqa: F401
from tests.test_platform_timetrack_activity import (  # noqa: F401
    ISSUE_12, PERSON, T0, _entries, _timer, _unregister, _worker, activity, alpha, beta, clock,
    platform, tracker,
)

def _act(activity, clock, kind="task_clear", *, minutes=0, **values):
    clock.now = T0 + timedelta(minutes=minutes)
    values.setdefault("may_start", True)
    queued = activity.note_action(kind, **values)
    return queued, activity.tick()


# --- a task credits the run it was filed for (D30) --------------------------------------

def test_a_task_filed_for_a_run_starts_time_for_that_run(activity, clock, alpha):
    _worker("s-alpha1", alpha, "fix-12", target=ISSUE_12)
    meta.write("forge.test", "team/app", "fix-12", title="Fix 12")
    queued, [decision] = _act(activity, clock, workspace_id=alpha, run="forge.test/team/app/fix-12")
    assert queued and decision.result.outcome == STARTED
    timer = _timer()
    assert (timer.workspace_id, timer.title, timer.issues) == (alpha, "Fix 12", (ISSUE_12,))
    assert timer.identity.run == "forge.test/team/app/fix-12"


def test_a_task_without_a_run_is_run_less_and_still_counts(activity, clock, alpha):
    _worker("s-alpha1", alpha, "fix-12", target=ISSUE_12)
    _queued, [decision] = _act(activity, clock, workspace_id=alpha)
    assert decision.result.outcome == STARTED and decision.runs == ()
    assert _timer().identity is None


def test_a_task_never_credits_another_projects_run(activity, clock, alpha, beta):
    _worker("s-beta1", beta, "fix-12", target=ISSUE_12)
    _queued, [decision] = _act(activity, clock, workspace_id=alpha, run="forge.test/team/app/fix-12")
    assert decision.workspace_id == alpha and decision.runs == ()
    assert _timer().identity is None


# --- start or extend (D29) --------------------------------------------------------

def test_an_extend_only_action_starts_nothing(activity, clock, alpha):
    queued, [decision] = _act(activity, clock, "run_meta", workspace_id=alpha, may_start=False)
    assert queued and decision.result.outcome == NOTED
    assert _timer() is None


def test_an_extend_only_action_refreshes_the_running_timer(activity, clock, alpha):
    _act(activity, clock, workspace_id=alpha)
    _queued, [decision] = _act(activity, clock, "run_meta", minutes=10, workspace_id=alpha, may_start=False)
    assert decision.result.outcome == REFRESHED
    assert _timer().last_activity == T0 + timedelta(minutes=10)


def test_a_session_action_credits_the_sessions_run_and_project(activity, clock, alpha):
    session = _worker("s-alpha1", alpha, "fix-12", target=ISSUE_12)
    _queued, [decision] = _act(activity, clock, ACTION_TERMINAL, session=session)
    assert decision.workspace_id == alpha
    assert _timer().identity.run == "forge.test/team/app/fix-12"


def test_an_assistant_sessions_action_is_run_less(activity, clock, alpha):
    session = _worker("s-assist", alpha, "assistant-run", kind="assistant")
    _queued, [decision] = _act(activity, clock, ACTION_TERMINAL, session=session)
    assert decision.result.outcome == STARTED and decision.runs == ()
    assert _timer().identity is None


def test_a_run_key_action_finds_the_runs_home(activity, clock, alpha):
    _worker("s-alpha1", alpha, "fix-12", target=ISSUE_12)
    _queued, [decision] = _act(activity, clock, "run_resume", run="forge.test/team/app/fix-12")
    assert decision.workspace_id == alpha and decision.result.outcome == STARTED
    assert _timer().identity.run == "forge.test/team/app/fix-12"


def test_an_action_with_no_project_counts_nothing(activity, clock, platform):
    _queued, [decision] = _act(activity, clock, "run_resume", run="forge.test/team/app/unknown")
    assert decision.result is None and "no project" in decision.reason
    assert _timer() is None


# --- once, and only when switched on ------------------------------------------------

def test_terminal_input_counts_once_per_session_per_window(activity, clock, alpha):
    session = _worker("s-alpha1", alpha, "fix-12")
    other = _worker("s-alpha2", alpha, "fix-13")
    assert _act(activity, clock, ACTION_TERMINAL, session=session)[0]
    assert not _act(activity, clock, ACTION_TERMINAL, session=session, minutes=0.25)[0]
    assert _act(activity, clock, ACTION_TERMINAL, session=other, minutes=0.25)[0]
    later = TERMINAL_THROTTLE_SECONDS / 60
    assert _act(activity, clock, ACTION_TERMINAL, session=session, minutes=later)[0]


def test_other_kinds_are_not_throttled(activity, clock, alpha):
    assert _act(activity, clock, workspace_id=alpha)[0]
    assert _act(activity, clock, workspace_id=alpha)[0]


def test_count_actions_off_counts_nothing(activity, clock, alpha):
    store.write_json(cfg.config_path(), {"time_count_actions": False})
    _queued, [decision] = _act(activity, clock, workspace_id=alpha)
    assert decision.result is None and decision.reason == "time_count_actions is off"
    assert _timer() is None


def test_with_no_default_person_nothing_is_queued(platform, tracker, clock, alpha):
    consumer = ActivityConsumer(platform, tracker, Registry(), now=clock)
    try:
        assert consumer.note_action("task_clear", may_start=True, workspace_id=alpha) is False
    finally:
        consumer.stop()


def test_a_failure_inside_never_reaches_the_route(activity, clock, alpha, monkeypatch):
    monkeypatch.setattr(activity, "_now", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    assert activity.note_action("task_clear", may_start=True, workspace_id=alpha) is False


def test_queueing_an_action_reads_no_setting(activity, clock, alpha, monkeypatch):
    """The routes queue on the event loop, terminal frames included: the switch is
    read on the consumer's thread only."""
    reads = []
    monkeypatch.setattr("lmer_platform.timetrack_activity.time_settings", lambda: reads.append(1) or {})
    assert activity.note_action(ACTION_TERMINAL, may_start=True, session="s-x") is True
    assert reads == []


@pytest.mark.parametrize("may_start", [True, False])
def test_an_action_writes_an_entry_like_a_message(activity, clock, alpha, tracker, may_start):
    _act(activity, clock, workspace_id=alpha)
    _act(activity, clock, "run_meta", minutes=5, workspace_id=alpha, may_start=may_start)
    tracker.close_idle(T0 + timedelta(minutes=30))
    (entry,) = _entries()
    assert (entry.start, entry.end) == (T0, T0 + timedelta(minutes=5))
    assert projects.get(alpha)


def test_a_task_filed_with_an_old_key_credits_the_run_after_it_was_rekeyed(activity, clock, alpha):
    """Round 2 of !512: an alias resolves before the home is checked."""
    uid = "0123456789abcdef0123456789abcdef"
    _worker("s-alpha1", alpha, "fix-12", target=ISSUE_12)
    old_key = "forge.test/team/app/fix-12"
    runs.begin_transition("forge.test", "team/app", "fix-12", uid)
    projects.rekey(old_key, f"forge.test/team/app/{uid}")
    _queued, [decision] = _act(activity, clock, workspace_id=alpha, run=old_key)
    assert decision.result.outcome == STARTED
    assert _timer().identity.run == f"forge.test/team/app/{uid}"
