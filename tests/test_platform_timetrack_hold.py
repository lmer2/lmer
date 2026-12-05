"""The "working away" hold and extend-only activity in the tracker (issue #753, D29, D31).

The same isolated platform as ``test_platform_timetrack``: an injected clock, a
real projects database and a mirror defining ``tracker-x`` (one required,
patterned field). Grace is the default 15 minutes, the minimum entry 60 s.
"""
from datetime import timedelta

import pytest

from lmer_platform import timesheet_store
from lmer_platform.timetrack import (
    AUTO, HELD, MANUAL, NOTED, REFRESHED, REFUSED, RELEASED, SPLIT, STARTED, STOPPED, SWITCHED,
    is_idle,
)
from lmer_timesheet import Away
from tests.test_platform_projects import fleet  # noqa: F401
from tests.test_platform_timetrack import (  # noqa: F401
    PERSON, T0, _entries, _manual, _project, _run, clock, docs, mirror, platform, tracker, webshop,
)

NOTE = "reviewing PRs"


def _at(minutes):
    return T0 + timedelta(minutes=minutes)


def _activity(tracker, workspace, minutes, **values):
    return tracker.note_activity(PERSON, workspace, at=_at(minutes), **values)


def _running(tracker):
    return tracker.status(PERSON)["running"]


# --- holding a running automatic entry -------------------------------------------

def test_a_held_entry_outlives_the_grace_and_counts_up_to_its_limit(tracker, docs, clock):
    assert _activity(tracker, docs, 0).outcome == STARTED
    result = tracker.hold(PERSON, docs, note=NOTE, minutes=30, at=_at(5))
    assert result.outcome == HELD
    assert result.timer.hold.until == _at(35)

    assert tracker.close_idle(_at(34)) == []
    # The limit counts as activity; the grace runs from there.
    assert tracker.close_idle(_at(49)) == []
    assert _running(tracker)["hold"] is None
    (closed,) = tracker.close_idle(_at(50))
    assert closed.outcome == STOPPED
    (entry,) = _entries()
    assert (entry.start, entry.end, entry.trigger.stop) == (_at(0), _at(35), "idle")
    assert entry.away == [Away(start=_at(5), end=_at(35), note=NOTE)]


def test_back_ends_the_hold_and_the_entry_carries_on(tracker, docs):
    _activity(tracker, docs, 0)
    tracker.hold(PERSON, docs, note=NOTE, minutes=60, at=_at(5))
    result = tracker.release_hold(PERSON, docs, at=_at(20))
    assert result.outcome == RELEASED
    assert result.timer.hold is None and result.timer.last_activity == _at(20)
    assert tracker.close_idle(_at(34)) == []
    tracker.close_idle(_at(35))
    (entry,) = _entries()
    assert entry.end == _at(20)
    assert entry.away == [Away(start=_at(5), end=_at(20), note=NOTE)]


def test_back_with_nothing_held_is_only_noted(tracker, docs):
    assert tracker.release_hold(PERSON, at=_at(0)).outcome == NOTED
    _activity(tracker, docs, 0)
    assert tracker.release_hold(PERSON, at=_at(1)).outcome == NOTED


@pytest.mark.parametrize("may_start", [True, False])
def test_counted_activity_on_the_held_project_ends_the_hold(tracker, docs, may_start):
    _activity(tracker, docs, 0)
    tracker.hold(PERSON, docs, note=NOTE, minutes=60, at=_at(5))
    result = _activity(tracker, docs, 25, may_start=may_start)
    assert result.outcome == REFRESHED
    assert result.timer.hold is None and result.timer.last_activity == _at(25)
    assert result.timer.away == (Away(start=_at(5), end=_at(25), note=NOTE),)


def test_a_stop_during_a_hold_ends_the_entry_then(tracker, docs):
    _activity(tracker, docs, 0)
    tracker.hold(PERSON, docs, note=NOTE, minutes=60, at=_at(5))
    assert tracker.stop(PERSON, docs, at=_at(40), trigger="manual").outcome == STOPPED
    (entry,) = _entries()
    assert (entry.end, entry.away) == (_at(40), [Away(start=_at(5), end=_at(40), note=NOTE)])


def test_activity_on_another_project_switches_and_ends_the_held_entry_there(tracker, docs, webshop):
    _activity(tracker, docs, 0)
    tracker.hold(PERSON, docs, note=NOTE, minutes=60, at=_at(5))
    tracker.start(PERSON, webshop, at=_at(20), trigger="manual", fields={"task_id": "abc"})
    switched = _activity(tracker, docs, 30)
    assert switched.outcome == NOTED  # a manual timer on webshop overrides automatic
    (entry,) = _entries()
    assert (entry.end, entry.trigger.stop) == (_at(20), "switch")
    assert entry.away == [Away(start=_at(5), end=_at(20), note=NOTE)]


def test_message_activity_on_another_project_switches(tracker, docs, platform):
    other = _project("Other")
    _activity(tracker, docs, 0)
    tracker.hold(PERSON, docs, note=NOTE, minutes=60, at=_at(5))
    assert _activity(tracker, other, 20).outcome == SWITCHED
    (entry,) = _entries()
    assert (entry.end, entry.trigger.stop) == (_at(20), "switch")
    assert entry.away == [Away(start=_at(5), end=_at(20), note=NOTE)]
    assert _running(tracker)["hold"] is None


def test_holding_again_replaces_the_hold_from_now(tracker, docs):
    _activity(tracker, docs, 0)
    tracker.hold(PERSON, docs, note=NOTE, minutes=15, at=_at(5))
    result = tracker.hold(PERSON, docs, note="call with acme", minutes=60, at=_at(10))
    assert result.timer.hold.until == _at(70) and result.timer.hold.note == "call with acme"
    assert result.timer.away == (Away(start=_at(5), end=_at(10), note=NOTE),)


def test_an_edit_during_a_hold_ends_it_and_splits_at_the_edit(tracker, docs, clock):
    _activity(tracker, docs, 0)
    tracker.update_running(PERSON, title="triage")
    tracker.hold(PERSON, docs, note=NOTE, minutes=60, at=_at(5))
    clock.now = _at(20)
    result = tracker.update_running(PERSON, title="review")
    assert result.outcome == SPLIT
    (entry,) = _entries()
    assert entry.end == _at(20)
    assert entry.away == [Away(start=_at(5), end=_at(20), note=NOTE)]
    assert result.timer.hold is None and result.timer.away == ()


def test_status_reports_the_hold_and_idles_after_it(tracker, docs, clock):
    _activity(tracker, docs, 0)
    tracker.hold(PERSON, docs, note=NOTE, minutes=30, at=_at(5))
    clock.now = _at(10)
    running = _running(tracker)
    assert running["hold"] == {"start": "2026-10-01T09:05:00Z", "until": "2026-10-01T09:35:00Z",
                               "note": NOTE}
    assert running["idle_at"] == "2026-10-01T09:50:00Z"


# --- holding with nothing running --------------------------------------------------

def test_a_hold_with_nothing_running_starts_a_held_automatic_entry(tracker, docs):
    result = tracker.hold(PERSON, docs, note=NOTE, minutes=60, at=_at(0))
    assert result.outcome == STARTED
    timer = result.timer
    assert (timer.mode, timer.start_trigger, timer.hold.until) == (AUTO, "manual", _at(60))
    tracker.close_idle(_at(75))
    (entry,) = _entries()
    assert (entry.start, entry.end, entry.trigger.start) == (_at(0), _at(60), "manual")


def test_a_hold_that_starts_an_entry_needs_a_project_and_its_required_fields(tracker, webshop):
    assert tracker.hold(PERSON, None, note=NOTE, minutes=30, at=_at(0)).outcome == REFUSED
    refused = tracker.hold(PERSON, webshop, note=NOTE, minutes=30, at=_at(0))
    assert refused.outcome == REFUSED and refused.missing == ("task_id",)
    started = tracker.hold(PERSON, webshop, note=NOTE, minutes=30, at=_at(0), fields={"task_id": "abc"})
    assert started.outcome == STARTED and started.timer.fields == {"task_id": "abc"}


def test_a_hold_after_an_idle_timer_starts_a_new_entry(tracker, docs):
    _activity(tracker, docs, 0)
    result = tracker.hold(PERSON, docs, note=NOTE, minutes=30, at=_at(40))
    assert result.outcome == STARTED and result.timer.start == _at(40)
    # The idle one ended at its last activity: a zero-length sliver, kept locally.
    assert result.entry.end == _at(0) and result.kept


# --- what a hold refuses -------------------------------------------------------------

@pytest.mark.parametrize("note, minutes", [("", 30), ("   ", 30), (NOTE, 45), (NOTE, True), ("x" * 201, 30)])
def test_a_hold_needs_a_note_and_one_of_the_lengths(tracker, docs, note, minutes):
    _activity(tracker, docs, 0)
    assert tracker.hold(PERSON, docs, note=note, minutes=minutes, at=_at(1)).outcome == REFUSED


def test_a_hold_names_the_running_timers_project_only(tracker, docs, webshop):
    _activity(tracker, docs, 0)
    result = tracker.hold(PERSON, webshop, note=NOTE, minutes=30, at=_at(1))
    assert result.outcome == REFUSED and "not on this project" in result.reasons[0]
    assert tracker.hold(PERSON, None, note=NOTE, minutes=30, at=_at(1)).outcome == HELD


def test_automatic_tracking_off_refuses_a_hold_of_automatic_time(tracker, docs, webshop):
    _activity(tracker, docs, 0)
    tracker.set_automatic(PERSON, False)
    refused = tracker.hold(PERSON, docs, note=NOTE, minutes=30, at=_at(1))
    assert refused.outcome == REFUSED and "manual timer" in refused.reasons[0]
    tracker.stop(PERSON, None, at=_at(2), trigger="manual")
    assert tracker.hold(PERSON, docs, note=NOTE, minutes=30, at=_at(3)).outcome == REFUSED
    _manual(tracker, webshop, _at(4), fields={"task_id": "abc"})
    assert tracker.hold(PERSON, webshop, note=NOTE, minutes=30, at=_at(5)).outcome == HELD


def test_a_manual_timer_only_records_the_span(tracker, webshop):
    _manual(tracker, webshop, _at(0), fields={"task_id": "abc"})
    result = tracker.hold(PERSON, webshop, note=NOTE, minutes=15, at=_at(5))
    assert result.outcome == HELD and result.timer.mode == MANUAL
    assert result.timer.last_activity == _at(0)
    assert not is_idle(result.timer, _at(300), 15)
    tracker.stop(PERSON, webshop, at=_at(60), trigger="manual")
    (entry,) = _entries()
    assert entry.end == _at(60)
    assert entry.away == [Away(start=_at(5), end=_at(20), note=NOTE)]


def test_a_short_held_entry_is_kept_with_its_span(tracker, docs):
    tracker.hold(PERSON, docs, note=NOTE, minutes=15, at=_at(0))
    tracker.release_hold(PERSON, at=_at(0) + timedelta(seconds=30))
    tracker.close_idle(_at(20))
    assert _entries() == []
    (kept,) = tracker.kept_entries(PERSON)
    assert kept["away"] == [{"start": "2026-10-01T09:00:00Z", "end": "2026-10-01T09:00:30Z",
                             "note": NOTE}]


# --- extend-only activity (D29) ------------------------------------------------------

def test_extend_only_never_starts(tracker, docs):
    result = _activity(tracker, docs, 0, may_start=False)
    assert result.outcome == NOTED and result.timer is None
    with timesheet_store.database() as db:
        assert db.execute("SELECT COUNT(*) FROM timers").fetchone()[0] == 0


def test_extend_only_never_switches(tracker, docs, platform):
    other = _project("Other")
    _activity(tracker, docs, 0)
    result = _activity(tracker, other, 5, may_start=False)
    assert result.outcome == NOTED and result.timer.workspace_id == docs
    assert _entries() == []


def test_extend_only_refreshes_without_taking_a_run(tracker, docs):
    _activity(tracker, docs, 0)
    result = _activity(tracker, docs, 10, may_start=False, runs=(_run("develop-issue-1"),))
    assert result.outcome == REFRESHED
    assert result.timer.last_activity == _at(10)
    assert result.timer.identity is None and result.timer.sessions == ()


# --- review fixes: a hold never outlives automatic tracking or tracking itself --------

def test_turning_automatic_tracking_off_ends_a_hold_at_that_moment(tracker, docs, clock):
    _activity(tracker, docs, 0)
    tracker.hold(PERSON, docs, note=NOTE, minutes=120, at=_at(0))
    clock.now = _at(5)
    tracker.set_automatic(PERSON, False)
    assert _running(tracker)["hold"] is None
    tracker.close_idle(_at(140))
    (entry,) = _entries()
    assert entry.end == _at(5), "no held time after automatic tracking went off"
    assert entry.away == [Away(start=_at(0), end=_at(5), note=NOTE)]


def test_a_stop_after_automatic_tracking_went_off_mid_hold_keeps_the_held_time(tracker, docs, clock):
    _activity(tracker, docs, 0)
    tracker.hold(PERSON, docs, note=NOTE, minutes=120, at=_at(0))
    clock.now = _at(5)
    tracker.set_automatic(PERSON, False)
    tracker.stop(PERSON, None, at=_at(130), trigger="manual")
    (entry,) = _entries()
    assert (entry.start, entry.end) == (_at(0), _at(5))


def test_ending_tracking_mid_hold_credits_the_held_time_up_to_then(tracker, docs):
    _activity(tracker, docs, 0)
    tracker.hold(PERSON, docs, note=NOTE, minutes=120, at=_at(10))
    tracker.stop_running([PERSON], at=_at(60))
    (entry,) = _entries()
    assert entry.end == _at(60)
    assert entry.away == [Away(start=_at(10), end=_at(60), note=NOTE)]


# --- an assistant's edit keeps the person's hold (review of !512) ----------------------

def test_an_assistants_retitle_keeps_the_hold_in_place(tracker, docs, clock):
    _activity(tracker, docs, 0)
    tracker.hold(PERSON, docs, note=NOTE, minutes=60, at=_at(0))
    clock.now = _at(0) + timedelta(seconds=20)
    result = tracker.update_running(PERSON, title="#604", by_person=False)
    assert result.outcome != SPLIT and result.timer.hold.until == _at(60)


def test_an_assistants_retitle_after_time_accrued_splits_and_the_new_part_stays_held(tracker, docs, clock):
    _activity(tracker, docs, 0)
    tracker.update_running(PERSON, title="triage")
    tracker.hold(PERSON, docs, note=NOTE, minutes=60, at=_at(5))
    clock.now = _at(10)
    result = tracker.update_running(PERSON, title="#604", by_person=False)
    assert result.outcome == SPLIT
    (entry,) = _entries()
    assert entry.end == _at(5) and entry.away == [], "the old part ends where the hold began"
    assert result.timer.hold.start == _at(5) and result.timer.hold.until == _at(65)
    assert tracker.close_idle(_at(70)) == []
    tracker.close_idle(_at(80))
    assert _entries()[-1].end == _at(65)
    assert _entries()[-1].away == [Away(start=_at(5), end=_at(65), note=NOTE)]


def test_a_manual_timer_split_by_an_assistant_keeps_the_span_so_far(tracker, webshop, clock):
    _manual(tracker, webshop, _at(0), fields={"task_id": "abc"}, title="triage")
    tracker.hold(PERSON, webshop, note=NOTE, minutes=60, at=_at(5))
    clock.now = _at(10)
    result = tracker.update_running(PERSON, title="#604", by_person=False)
    (entry,) = _entries()
    assert entry.away == [Away(start=_at(5), end=_at(10), note=NOTE)]
    assert result.timer.hold.start == _at(10)


def test_the_persons_own_edit_ends_the_hold(tracker, docs, clock):
    _activity(tracker, docs, 0)
    tracker.hold(PERSON, docs, note=NOTE, minutes=60, at=_at(0))
    clock.now = _at(0) + timedelta(seconds=20)
    assert tracker.update_running(PERSON, title="#604").timer.hold is None


# --- round 2: a carried hold never outlives its limit ------------------------------

def test_an_assistants_split_after_a_manual_hold_ran_out_leaves_a_readable_timer(tracker, webshop, clock):
    _manual(tracker, webshop, _at(0), fields={"task_id": "abc"}, title="triage")
    tracker.hold(PERSON, webshop, note=NOTE, minutes=60, at=_at(5))
    clock.now = _at(90)
    result = tracker.update_running(PERSON, title="#604", by_person=False)
    assert result.outcome == SPLIT and result.timer.hold is None
    (entry,) = _entries()
    assert entry.away == [Away(start=_at(5), end=_at(65), note=NOTE)]
    assert _running(tracker)["hold"] is None
    assert tracker.release_hold(PERSON, at=_at(91)).outcome == NOTED
    assert tracker.stop(PERSON, webshop, at=_at(95), trigger="manual").outcome == STOPPED


def test_the_persons_manual_start_on_a_held_manual_timer_ends_the_hold(tracker, webshop, clock):
    _manual(tracker, webshop, _at(0), fields={"task_id": "abc"}, title="triage")
    tracker.hold(PERSON, webshop, note=NOTE, minutes=60, at=_at(5))
    result = _manual(tracker, webshop, _at(20), title="#604", fields={"task_id": "abc"})
    assert result.outcome == SPLIT and result.timer.hold is None
    (entry,) = _entries()
    assert entry.away == [Away(start=_at(5), end=_at(20), note=NOTE)]
