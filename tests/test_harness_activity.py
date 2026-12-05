"""The supervisor's normalised harness activity: bounds, debounce and sources."""
import json
import math
import os
import random
import re
from pathlib import Path

import pytest

from lmer_cli import harness_activity as activity
from lmer_cli.codex_delivery import RUNTIME_INTERVAL
from lmer_cli.supervisor import OutputBuffer

STALE = activity.DEFAULT_STALE_SECONDS


def claim(state, since=100.0, **extra):
    return {"schema": 1, "harness": "claude", "source": "claude-hooks", "state": state, "since": since, **extra}


def file_state(document, idle, now=200.0):
    return activity.file_reading(document, idle_seconds=idle, stale_after=STALE, now=now)


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


class FakeCodex:
    def __init__(self, observation=None):
        self.observation = observation

    def activity_observation(self):
        return None if self.observation is None else dict(self.observation)


def write(path, document):
    path.write_text(json.dumps(document))


# --- file-sourced claims and the stale bound -------------------------------------------

def test_working_claim_stands_at_exactly_the_stale_bound():
    reading = file_state(claim("working"), idle=STALE)
    assert reading.state == "working" and reading.source == "claude-hooks"


def test_working_claim_past_the_stale_bound_is_unconfirmed_not_working():
    reading = file_state(claim("working"), idle=STALE + 0.1)
    assert reading.state == "unknown" and reading.reason == "unconfirmed"
    # Dated from when the bound expired, so the debounce measures from then.
    assert reading.since == pytest.approx(200.0 - 0.1)


def test_waiting_is_not_aged_because_a_dialog_is_a_still_screen():
    reading = file_state(claim("waiting", waiting_on="approval"), idle=STALE * 10)
    assert (reading.state, reading.waiting_on) == ("waiting", "approval")


def test_a_claim_with_no_output_yet_is_unconfirmed():
    assert file_state(claim("working"), idle=None).reason == "unconfirmed"


def test_idle_claims_are_not_aged():
    assert file_state(claim("idle"), idle=10_000).state == "idle"


def test_the_stale_bound_is_configurable():
    reading = activity.file_reading(claim("working"), idle_seconds=11, stale_after=10, now=200.0)
    assert reading.reason == "unconfirmed"


@pytest.mark.parametrize("document", [
    {"schema": 2, "state": "working", "since": 1.0},
    {"schema": True, "state": "working", "since": 1.0},
    {"schema": 1, "state": "unknown", "since": 1.0},
    {"schema": 1, "state": "busy", "since": 1.0},
    {"schema": 1, "state": "working"},
    {"schema": 1, "state": "working", "since": float("nan")},
    {"schema": 1, "state": "working", "since": True},
])
def test_documents_that_cannot_be_trusted_read_unreadable(document):
    reading = file_state(document, idle=0)
    assert reading.state == "unknown" and reading.reason == "unreadable"


def test_absent_document_is_not_reported():
    assert file_state(None, idle=0).reason == "not-reported"


def test_unknown_waiting_target_is_dropped():
    assert file_state(claim("waiting", waiting_on="coffee"), idle=0).waiting_on is None


def test_a_since_from_the_future_is_refused_not_clamped():
    # A wall-clock stamp in a monotonic field would otherwise date every read "now"
    # and hold the debounce forever.
    assert file_state(claim("idle", since=1.7e9), idle=0, now=200.0).reason == "unreadable"
    assert file_state(claim("idle", since=200.5), idle=0, now=200.0).since == 200.0


def test_a_number_past_float_range_is_unreadable_not_a_crash():
    assert file_state(claim("idle", since=10 ** 400), idle=0).reason == "unreadable"


def test_read_file_refuses_a_fifo_and_oversize(tmp_path):
    fifo = tmp_path / "activity.json"
    os.mkfifo(fifo)
    with pytest.raises(activity._Unreadable):
        activity.read_file(fifo)
    big = tmp_path / "big.json"
    big.write_text(" " * (activity.MAX_FILE_BYTES + 1))
    with pytest.raises(activity._Unreadable):
        activity.read_file(big)
    assert activity.read_file(tmp_path / "missing.json") is None


def test_read_file_refuses_a_symlink(tmp_path):
    target = tmp_path / "real.json"
    write(target, claim("working"))
    link = tmp_path / "activity.json"
    link.symlink_to(target)
    with pytest.raises(activity._Unreadable):
        activity.read_file(link)


# --- codex ------------------------------------------------------------------------------

def observed(kind, flags=(), observed=100.0, since=90.0, failed=None, seen=()):
    return {"type": kind, "flags": tuple(flags), "observed": observed, "since": since, "failed": failed,
            "seen": ((kind, tuple(flags), observed), *seen)}


@pytest.mark.parametrize("kind,flags,state,waiting_on,reason", [
    ("active", (), "working", None, None),
    ("active", ("waitingOnApproval",), "waiting", "approval", None),
    ("active", ("waitingOnUserInput",), "waiting", "input", None),
    ("idle", (), "idle", None, None),
    ("systemError", (), "unknown", None, "harness-error"),
    ("notLoaded", (), "unknown", None, "not-reported"),
    (None, (), "unknown", None, "not-reported"),
])
def test_codex_status_mapping(kind, flags, state, waiting_on, reason):
    reading = activity.codex_reading(observed(kind, flags), now=100.0)
    assert (reading.state, reading.waiting_on, reading.reason) == (state, waiting_on, reason)
    assert reading.source == "codex-app-server"


def test_codex_observation_stands_at_three_intervals_and_is_stale_past_it():
    bound = 3 * RUNTIME_INTERVAL
    assert activity.CODEX_STALE_SECONDS == bound == 15.0
    assert activity.codex_reading(observed("active"), now=100.0 + bound).state == "working"
    late = activity.codex_reading(observed("active"), now=100.0 + bound + 0.1)
    assert (late.state, late.reason) == ("unknown", "stale")


def test_a_failed_codex_retry_keeps_the_last_status_and_ages_from_the_last_success():
    # A retry that fails says nothing new about the thread: the status seen at 100
    # stands until the bound, and staleness is dated from that success, not the failure.
    assert activity.codex_reading(observed("active", failed=101.0), now=101.0).state == "working"
    assert activity.codex_reading(observed("active", failed=101.0), now=115.0).state == "working"
    late = activity.codex_reading(observed("active", failed=114.5), now=115.1)
    assert (late.state, late.reason, late.since) == ("unknown", "stale", 115.0)


def test_no_codex_observation_yet_is_not_reported():
    assert activity.codex_reading(None, now=1.0).reason == "not-reported"


# --- debounce ---------------------------------------------------------------------------

def test_a_blip_shorter_than_the_hold_keeps_the_previous_state_and_its_timer():
    debounce = activity.Debouncer(5.0)
    working = activity.Reading("working", since=100.0, source="claude-hooks")
    assert debounce.apply(working, 110.0) is working
    blip = activity.Reading("idle", since=111.0, source="claude-hooks")
    assert debounce.apply(blip, 112.0) is working
    # Working again, with a new since from the harness: the timer does not restart.
    again = activity.Reading("working", since=112.5, source="claude-hooks")
    shown = debounce.apply(again, 113.0)
    assert shown.state == "working" and shown.since == 100.0


def test_a_change_held_for_the_hold_is_reported():
    debounce = activity.Debouncer(5.0)
    debounce.apply(activity.Reading("working", since=100.0), 101.0)
    idle = activity.Reading("idle", since=110.0)
    assert debounce.apply(idle, 114.9).state == "working"
    assert debounce.apply(idle, 115.0) is idle


def test_a_change_that_came_and_went_between_reads_never_shows():
    debounce = activity.Debouncer(5.0)
    debounce.apply(activity.Reading("idle", since=100.0), 101.0)
    # working came and went between reads; the next read sees idle again, recently.
    shown = debounce.apply(activity.Reading("idle", since=130.0), 131.0)
    # No flip. Nothing was held back, so this is indistinguishable from the harness
    # starting a new idle period, and the timer takes the harness's own start.
    assert shown.state == "idle" and shown.since == 130.0


def test_zero_hold_reports_every_change():
    debounce = activity.Debouncer(0)
    debounce.apply(activity.Reading("working", since=100.0), 101.0)
    assert debounce.apply(activity.Reading("idle", since=101.0), 101.0).state == "idle"


def test_the_first_reading_is_reported_immediately():
    reading = activity.Reading("working", since=100.0)
    assert activity.Debouncer(5.0).apply(reading, 100.0) is reading


# --- the reporter: what /healthz serves -------------------------------------------------

def test_reporter_ages_a_stale_claim_to_unknown_at_bound_plus_hold(tmp_path):
    path = tmp_path / "activity.json"
    clock = Clock(1000.0)
    reporter = activity.ActivityReporter(file_path=path, stale_after=60, debounce=5, clock=clock)
    write(path, claim("working", since=990.0))
    # Expires 60 s after the last output (999), and may be served D past that.
    assert reporter.report(1.0) == {
        "state": "working", "waiting_on": None, "seconds": 10.0, "source": "claude-hooks", "reason": None,
        "valid_for": 64.0,
    }
    # The terminal goes quiet at t=1000 (an Esc interrupt fires no Stop hook).
    clock.now = 1064.9
    assert reporter.report(64.9)["state"] == "working"
    clock.now = 1065.0
    assert reporter.report(65.0) == {
        "state": "unknown", "waiting_on": None, "seconds": None, "source": "claude-hooks",
        "reason": "unconfirmed", "valid_for": None,
    }


def test_reporter_seconds_restart_for_the_next_work_period(tmp_path):
    path = tmp_path / "activity.json"
    clock = Clock(1000.0)
    reporter = activity.ActivityReporter(file_path=path, stale_after=60, debounce=5, clock=clock)
    write(path, claim("working", since=900.0))
    assert reporter.report(0)["seconds"] == 100.0
    write(path, claim("idle", since=1000.0))
    clock.now = 1010.0
    assert reporter.report(0)["state"] == "idle"
    write(path, claim("working", since=1010.0))
    clock.now = 1020.0
    report = reporter.report(0)
    assert report["state"] == "working" and report["seconds"] == 10.0


def test_reporter_without_a_file_or_with_a_bad_one(tmp_path):
    assert activity.ActivityReporter(stale_after=60, debounce=0).report(0)["reason"] == "not-reported"
    path = tmp_path / "activity.json"
    reporter = activity.ActivityReporter(file_path=path, stale_after=60, debounce=0)
    assert reporter.report(0)["reason"] == "not-reported"
    path.write_text("{torn")
    assert reporter.report(0)["reason"] == "unreadable"


def test_reporter_uses_the_codex_adapter_instead_of_any_file(tmp_path):
    clock = Clock(100.0)
    codex = FakeCodex(observed("active", observed=99.0, since=40.0))
    reporter = activity.ActivityReporter(file_path=tmp_path / "x.json", codex=codex,
                                         stale_after=60, debounce=5, clock=clock)
    # Observed at 99: stands to 99 + 15, and may be served D past that.
    assert reporter.report(None) == {
        "state": "working", "waiting_on": None, "seconds": 60.0, "source": "codex-app-server", "reason": None,
        "valid_for": 19.0,
    }
    codex.observation = observed("active", ("waitingOnApproval",), observed=100.0, since=100.0,
                                 seen=[("active", (), 99.0)])
    clock.now = 104.0
    assert reporter.report(None)["state"] == "working"
    codex.observation["observed"] = 105.0
    clock.now = 105.0
    report = reporter.report(None)
    assert (report["state"], report["waiting_on"], report["seconds"]) == ("waiting", "approval", 5.0)


@pytest.mark.parametrize("raw,expected", [
    ("", 60.0), ("  ", 60.0), ("30", 30.0), ("0", 0.0), ("-1", 60.0), ("nan", 60.0), ("soon", 60.0), ("inf", 60.0),
])
def test_seconds_setting(raw, expected):
    assert activity.seconds_setting("X", 60.0, {"X": raw}) == expected


def test_defaults_come_from_the_environment(monkeypatch):
    monkeypatch.setenv(activity.STALE_ENV, "12")
    monkeypatch.setenv(activity.DEBOUNCE_ENV, "0")
    reporter = activity.ActivityReporter()
    assert reporter.stale_after == 12.0 and reporter._debouncer.hold == 0.0


def test_prepare_activity_file_is_a_private_fresh_directory():
    path = activity.prepare_activity_file()
    try:
        assert path.name == "activity.json" and not path.exists()
        assert path.parent.stat().st_mode & 0o777 == 0o700
    finally:
        path.parent.rmdir()


@pytest.mark.parametrize("name", [activity.STALE_ENV, activity.DEBOUNCE_ENV])
def test_cli_env_dict_passes_the_bounds_into_the_container(name):
    source = (Path(__file__).parent.parent / "src" / "lmer_cli" / "cli.py").read_text()
    pattern = re.compile(rf"""["']{name}["']\s*:\s*os\.environ\.get\(\s*["']{name}["']\s*\)""")
    assert pattern.search(source), f"{name} entry missing from cli.py container env dict"


def session(tmp_path, now=1000.0, stale_after=60, debounce=5):
    """A reporter wired to a real output buffer the way the supervisor wires it."""
    clock = Clock(now)
    output = OutputBuffer(clock=clock, long_gap=stale_after)
    path = tmp_path / "activity.json"
    reporter = activity.ActivityReporter(file_path=path, stale_after=stale_after, debounce=debounce,
                                         clock=clock, long_gaps=output.long_gaps)
    return clock, output, path, lambda: reporter.report(output.idle_seconds)


def test_an_expired_claim_is_not_revived_by_output_alone(tmp_path):
    clock, output, path, report = session(tmp_path)
    write(path, {**claim("working", since=990.0), "updated": 995.0})
    output.append(b"drawing")
    assert report()["state"] == "working"
    clock.now = 4600.0
    assert report()["reason"] == "unconfirmed"
    # A resize redraw: output again, but the harness has written nothing new.
    output.append(b"redraw")
    clock.now = 4601.0
    assert report()["state"] == "unknown"
    clock.now = 4700.0
    assert report()["state"] == "unknown"
    # The harness writes again: a new work period, reported after the debounce.
    write(path, {**claim("working", since=4700.0), "updated": 4700.0})
    clock.now = 4705.0
    result = report()
    assert result["state"] == "working" and result["seconds"] == 5.0


def test_expiry_holds_when_nobody_read_during_the_quiet_stretch(tmp_path):
    # An interrupted turn (Esc fires no hook), nobody looking for ten minutes, then
    # the operator opens the run and the attach redraws before the first poll.
    clock, output, path, report = session(tmp_path, now=2000.0)
    write(path, {**claim("working", since=2000.0), "updated": 2000.0})
    output.append(b"turn output")
    clock.now = 2600.0
    output.append(b"attach redraw")
    clock.now = 2600.2
    result = report()
    assert (result["state"], result["reason"]) == ("unknown", "unconfirmed")


def test_a_hook_that_beats_a_long_idle_redraw_does_not_inherit_the_idle(tmp_path):
    clock, output, path, report = session(tmp_path, now=1000.0)
    output.append(b"prompt")
    clock.now = 1600.0
    # The new turn's hook writes before the TUI's first redraw after ten idle minutes.
    write(path, {**claim("working", since=1600.0), "updated": 1600.0})
    clock.now = 1600.1
    output.append(b"redraw")
    clock.now = 1606.0
    assert report()["state"] == "working"


def test_a_later_write_restarts_the_quiet_count(tmp_path):
    clock, output, path, report = session(tmp_path)
    output.append(b"x")
    write(path, {**claim("working", since=1000.0), "updated": 1000.0})
    assert report()["state"] == "working"
    # Tool hooks keep writing while the terminal is still: the claim is renewed.
    for at in (1030.0, 1060.0, 1090.0):
        clock.now = at
        write(path, {**claim("working", since=1000.0), "updated": at})
        assert report()["state"] == "working"
    clock.now = 1150.1
    assert report()["state"] == "working"   # quiet for 60.1 s, inside the hold
    clock.now = 1155.1
    assert report()["reason"] == "unconfirmed"


def test_a_return_to_the_old_document_waits_out_the_hold(tmp_path):
    clock, output, path, report = session(tmp_path)
    output.append(b"x")
    good = {**claim("working", since=900.0), "updated": 1000.0}
    write(path, good)
    assert report()["state"] == "working"
    path.write_text("{torn")
    clock.now = 1001.0
    assert report()["reason"] == "unreadable"   # unknown with no date is shown at once
    write(path, good)
    clock.now = 1002.0
    output.append(b"x")
    assert report()["state"] == "unknown"
    # Timed from when it was read again, not from when unknown was first shown.
    clock.now = 1006.9
    output.append(b"x")
    assert report()["state"] == "unknown"
    clock.now = 1007.0
    output.append(b"x")
    assert report()["state"] == "working"


def test_working_never_outlives_both_bounds_whatever_the_debounce_holds(tmp_path):
    path = tmp_path / "activity.json"
    clock = Clock(1000.0)
    reporter = activity.ActivityReporter(file_path=path, stale_after=60, debounce=5, clock=clock)
    write(path, {**claim("working", since=990.0), "updated": 1000.0})
    reporter.report(0.0)
    # Something keeps the debounce from letting go.
    reporter._debouncer.apply = lambda raw, now: activity.Reading("working", since=990.0, source="claude-hooks")
    clock.now = 1065.0
    assert reporter.report(65.0)["state"] == "working"
    clock.now = 1065.1
    assert reporter.report(65.1)["reason"] == "unconfirmed"


def test_codex_working_never_outlives_its_bound_plus_the_hold():
    clock = Clock(100.0)
    codex = FakeCodex(observed("active", observed=100.0, since=90.0))
    reporter = activity.ActivityReporter(codex=codex, debounce=5, clock=clock)
    assert reporter.report(None)["state"] == "working"
    reporter._debouncer.apply = lambda raw, now: activity.Reading("working", since=90.0, source="codex-app-server")
    clock.now = 120.0
    assert reporter.report(None)["state"] == "working"
    clock.now = 120.1
    assert reporter.report(None)["reason"] == "stale"


def test_a_failing_report_answers_unknown_instead_of_raising(tmp_path):
    reporter = activity.ActivityReporter(file_path=tmp_path / "a.json", stale_after=60, debounce=0)
    def boom(*_):
        raise RuntimeError("bug")
    reporter._raw = boom
    assert reporter.report(0)["reason"] == "unreadable"


# --- expiry is dated from the first gap that qualifies ------------------------------

def shown_working_then_quiet(tmp_path):
    """A turn shown as working at 1000, then the terminal goes quiet (an Esc)."""
    clock, output, path, report = session(tmp_path, now=1000.0)
    write(path, {**claim("working", since=1000.0), "updated": 1000.0})
    output.append(b"turn")
    assert report()["state"] == "working"
    return clock, output, report


def test_a_running_gap_does_not_mask_an_earlier_expiry(tmp_path):
    clock, output, report = shown_working_then_quiet(tmp_path)
    clock.now = 1100.0
    output.append(b"redraw")    # nobody read between the Esc and this redraw
    for at in (1161.0, 1164.9, 1165.1):
        clock.now = at
        assert (report()["state"], report()["reason"]) == ("unknown", "unconfirmed"), at


def test_a_second_long_gap_does_not_replace_the_first(tmp_path):
    clock, output, report = shown_working_then_quiet(tmp_path)
    for redraw in (1100.0, 1162.0):
        clock.now = redraw
        output.append(b"redraw")
    clock.now = 1163.0
    assert (report()["state"], report()["reason"]) == ("unknown", "unconfirmed")


def test_redraws_just_past_the_bound_never_bring_working_back(tmp_path):
    clock, output, report = shown_working_then_quiet(tmp_path)
    served = []
    for k in range(1, 6):
        clock.now = 1000.0 + 62.0 * k
        output.append(b"redraw")
        clock.now += 61.0
        served.append((clock.now, report()["state"]))
    assert all(state == "unknown" for _, state in served), served


def reference_expiry(outputs, written, stale_after):
    """When a claim last renewed at *written* first expired, from the whole output history."""
    marks = sorted(outputs)
    for start, end in zip(marks, marks[1:] + [math.inf]):
        quiet_from = max(start, written)
        if end > written and end - quiet_from > stale_after:
            return quiet_from + stale_after
    return math.inf


def test_working_is_never_served_past_the_first_expiry_plus_the_hold_on_random_histories(tmp_path):
    """Every served "working", and the time it says it stays valid, against a full-history reference."""
    rng = random.Random(509)
    for trial in range(300):
        clock, output, path, report = session(tmp_path / str(trial), now=0.0)
        (tmp_path / str(trial)).mkdir()
        events, at = [], 0.0
        while at < 900:
            at += rng.choice((0.4, 3, 20, 59, 61, 75, 140))
            events.append((at, rng.choice(("output", "output", "write", "read", "read"))))
        output.append(b"start")
        outputs, written = [0.0], None
        for at, kind in events:
            if kind == "output":
                outputs.append(at)
        for at, kind in events:
            clock.now = at
            if kind == "output":
                output.append(b"x")
            elif kind == "write":
                written = at
                write(path, {**claim("working", since=written if trial % 2 else 0.0), "updated": at})
            elif written is not None:
                work = report()
                if work["state"] == "working":
                    limit = reference_expiry(outputs, written, 60) + 5
                    assert at <= limit + 1e-9, (trial, at, limit)
                    assert at + work["valid_for"] <= limit + 1e-9, (trial, at, work, limit)


# --- a new period from the harness replaces the shown one ----------------------------

def hook_turn(tmp_path, *, prompt_after, reads=10.0):
    """The real Claude hook: a turn from 1000, Esc at 1100, a new prompt *prompt_after* later."""
    from tests.test_hook_activity import hook

    clock, output, path, report = session(tmp_path, now=1000.0)
    hook.record(str(path), {"hook_event_name": "UserPromptSubmit"}, [], now=1000.0)
    at = 1000.0
    while at < 1100.0:
        output.append(b"spinner")
        if (at - 1000.0) % reads == 0:
            assert report()["state"] == "working"
        at += 0.5
        clock.now = at
    prompt = 1100.0 + prompt_after
    clock.now = prompt
    hook.record(str(path), {"hook_event_name": "UserPromptSubmit"}, [], now=prompt)
    output.append(b"new turn")
    return clock, output, report, prompt


@pytest.mark.parametrize("prompt_after", [3.0, 50.0])
def test_a_prompt_after_an_esc_restarts_the_timer_while_someone_is_watching(tmp_path, prompt_after):
    clock, output, report, prompt = hook_turn(tmp_path, prompt_after=prompt_after)
    for age in (1.0, 15.0):
        clock.now = prompt + age
        output.append(b"spinner")
        work = report()
        assert (work["state"], work["seconds"]) == ("working", age)


def test_a_prompt_inside_the_hold_after_expiry_still_starts_a_new_period(tmp_path):
    clock, output, path, report = session(tmp_path, now=1000.0)
    from tests.test_hook_activity import hook

    hook.record(str(path), {"hook_event_name": "UserPromptSubmit"}, [], now=1000.0)
    output.append(b"turn")
    assert report()["state"] == "working"
    clock.now = 1062.0
    assert report()["state"] == "working"   # expired at 1060; the debounce holds unknown back
    hook.record(str(path), {"hook_event_name": "UserPromptSubmit"}, [], now=1063.0)
    clock.now = 1063.0
    output.append(b"new turn")
    clock.now = 1064.0
    assert (report()["state"], report()["seconds"]) == ("working", 1.0)


# --- a candidate is timed from when it was first seen --------------------------------

def test_a_return_after_a_long_unknown_waits_out_the_hold():
    debounce = activity.Debouncer(5.0)
    working = activity.Reading("working", since=900.0, source="claude-hooks")
    unreadable = activity.unknown(activity.UNREADABLE)
    assert debounce.apply(working, 1000.0) is working
    for at in range(1001, 1101):
        assert debounce.apply(unreadable, float(at)).state == "unknown"
    # The old document again: timed from now, not from when unknown was first shown.
    assert debounce.apply(working, 1101.0).state == "unknown"
    assert debounce.apply(unreadable, 1102.0).state == "unknown"   # no flip on the blip
    assert debounce.apply(working, 1103.0).state == "unknown"
    assert debounce.apply(working, 1107.9).state == "unknown"      # its first-seen time reset at 1102
    assert debounce.apply(working, 1108.0) is working


# --- how long a reading may be held ---------------------------------------------------

def test_valid_for_covers_only_the_staleness_bounds(tmp_path):
    clock, output, path, report = session(tmp_path, now=1000.0)
    write(path, {**claim("working", since=990.0), "updated": 1000.0})
    output.append(b"x")
    assert report()["valid_for"] == 65.0
    clock.now = 1061.0
    assert (report()["state"], report()["valid_for"]) == ("working", 4.0)   # expired at 1060, held
    write(path, {**claim("waiting", since=1061.0, waiting_on="input"), "updated": 1061.0})
    clock.now = 1070.0
    output.append(b"x")
    assert (report()["state"], report()["valid_for"]) == ("waiting", None)   # a dialog is not aged
    write(path, {**claim("working", since=1070.0), "updated": 1070.0})
    clock.now = 1080.0
    output.append(b"x")
    assert report()["state"] == "working"
    # Idle is held back by the debounce; the shown working is not stale, so no bound.
    write(path, {**claim("idle", since=1081.0), "updated": 1081.0})
    clock.now = 1082.0
    assert (report()["state"], report()["valid_for"]) == ("working", None)


@pytest.mark.parametrize("stale_after,debounce,spacing,gaps", [
    (0.01, 5, 0.02, 400),   # a tiny bound: 64 gaps span about a second
    (60, 5000, 61, 100),    # a long hold: the kept gaps start long after the write
], ids=["tiny-bound", "long-hold"])
def test_an_overflowed_gap_history_dates_the_expiry_from_the_write(tmp_path, stale_after, debounce, spacing, gaps):
    """Past LONG_GAP_HISTORY gaps since the write the first one is gone: fail closed, from the write."""
    clock, output, path, report = session(tmp_path, stale_after=stale_after, debounce=debounce)
    write(path, {**claim("working", since=1000.0), "updated": 1000.0})
    output.append(b"prompt")
    assert report()["state"] == "working"
    for n in range(1, gaps + 1):
        clock.now = 1000.0 + n * spacing
        output.append(b"redraw")
    kept = output.long_gaps()
    assert len(kept) == activity.LONG_GAP_HISTORY and kept[0][0] > 1000.0
    # The claim's true deadline on screen is the write plus N plus D; this read is past it.
    assert clock.now > 1000.0 + stale_after + debounce
    work = report()
    assert (work["state"], work["reason"]) == ("unknown", "unconfirmed")


def test_a_full_gap_history_from_before_the_write_does_not_move_its_expiry(tmp_path):
    clock, output, path, report = session(tmp_path, now=0.0)
    for n in range(activity.LONG_GAP_HISTORY + 4):
        clock.now = n * 61.0
        output.append(b"redraw")
    written = clock.now
    write(path, {**claim("working", since=written), "updated": written})
    clock.now = written + 30.0
    output.append(b"spinner")
    clock.now = written + 89.0
    assert len(output.long_gaps()) == activity.LONG_GAP_HISTORY
    work = report()
    # Quiet since the spinner at +30: 59 s, inside the bound, so the claim stands.
    assert (work["state"], work["valid_for"]) == ("working", 6.0)


def test_a_held_codex_working_is_aged_from_the_last_observation_that_saw_it():
    """An outage nobody polled, then a recovery that sees idle: the old "Working" gets no new budget."""
    clock = Clock(1000.0)
    codex = FakeCodex(observed("active", observed=1000.0, since=1000.0))
    reporter = activity.ActivityReporter(codex=codex, debounce=5, clock=clock)
    assert reporter.report(None)["state"] == "working"
    codex.observation = observed("idle", observed=1120.0, since=1120.0, seen=[("active", (), 1000.0)])
    for now in (1121.0, 1124.9):
        clock.now = now
        work = reporter.report(None)
        assert (work["state"], work["reason"], work["valid_for"]) == ("unknown", "stale", None)
    clock.now = 1125.1
    assert reporter.report(None)["state"] == "idle"


def test_valid_for_of_a_held_codex_working_counts_from_its_last_sighting():
    clock = Clock(1100.0)
    codex = FakeCodex(observed("active", observed=1100.0, since=1000.0))
    reporter = activity.ActivityReporter(codex=codex, debounce=5, clock=clock)
    assert reporter.report(None)["valid_for"] == 20.0
    codex.observation = observed("idle", observed=1105.0, since=1105.0, seen=[("active", (), 1100.0)])
    clock.now = 1106.0
    work = reporter.report(None)
    # Held by the debounce, and valid to 1100 + 15 + 5, not to 1105 + 15 + 5.
    assert (work["state"], work["valid_for"]) == ("working", 14.0)


def test_codex_last_seen_matches_the_reading_not_the_raw_status():
    observation = observed("idle", observed=130.0, since=130.0, seen=[
        ("active", ("waitingOnApproval",), 120.0), ("active", (), 110.0), "junk", ("active", ()),
        ("active", ("somethingElse",), "soon"),
    ])
    assert activity.codex_last_seen(observation, activity.Reading("working").key) == 110.0
    assert activity.codex_last_seen(observation, activity.Reading("waiting", waiting_on="approval").key) == 120.0
    assert activity.codex_last_seen(observation, activity.Reading("idle").key) == 130.0
    assert activity.codex_last_seen(observation, activity.Reading("waiting", waiting_on="input").key) == -math.inf
    assert activity.codex_last_seen(None, activity.Reading("working").key) == -math.inf


# --- end to end: how long "Working" can stay on screen after the harness stopped ------

ACTIVITY_JS = Path(__file__).parent.parent / "web" / "src" / "activity.js"
POLL_SECONDS = 10.0


def page_hold_seconds():
    """The page's own limit on holding a reading, ``MAX_READING_AGE_MS`` in activity.js."""
    match = re.search(r"export const MAX_READING_AGE_MS = (\d+)\b", ACTIVITY_JS.read_text())
    assert match, "MAX_READING_AGE_MS moved; update this mirror of readingLifetimeMs"
    return int(match.group(1)) / 1000


def on_screen_until(read_at, work):
    """When the page stops showing *work* if no newer reading arrives (readingLifetimeMs)."""
    hold = page_hold_seconds()
    if work.get("valid_for") is not None:
        hold = min(hold, work["valid_for"])
    return read_at + hold


def worst_on_screen(run, stopped):
    """The latest moment any poll phase leaves "Working" on screen, measured from *stopped*.

    Each served "working" is assumed to be the last reading that arrives, so this is
    the worst case with every later poll failing; with polls arriving it ends sooner.
    """
    latest = -math.inf
    for phase in [i * 0.5 for i in range(int(POLL_SECONDS / 0.5))]:
        for read_at, work in run(phase):
            if work["state"] == "working":
                latest = max(latest, on_screen_until(read_at, work))
    return latest - stopped


def file_harness_run(tmp_path, writes, *, output_until, phase):
    """Replay timed writes (callables) and output to 1100, polling every 10 s from *phase*."""
    clock, output, path, report = session(tmp_path / f"p{phase}", now=990.0)
    (tmp_path / f"p{phase}").mkdir()
    output.append(b"prompt")
    pending = sorted(writes, key=lambda w: w[0])
    served, at, next_read = [], 990.0, 1000.0 + phase
    while at <= 1300.0:
        clock.now = at
        while pending and pending[0][0] <= at:
            pending.pop(0)[1](path)
        if at <= output_until:
            output.append(b"spinner")
        if at >= next_read:
            served.append((at, report()))
            next_read += POLL_SECONDS
        at = round(at + 0.1, 1)
    return served


def claude_writes(*events):
    from tests.test_hook_activity import hook

    return [(at, lambda path, name=name, at=at: hook.record(str(path), {"hook_event_name": name}, [], now=at))
            for at, name in events]


def test_worst_case_claude_after_an_esc_is_stale_bound_plus_hold(tmp_path):
    """Esc fires no hook: "Working" lasts until the claim's bound, N + D = 65 s after the last sign of life."""
    writes = claude_writes((1000.0, "UserPromptSubmit"), (1050.0, "PreToolUse"), (1099.0, "PostToolUse"))
    worst = worst_on_screen(lambda phase: file_harness_run(tmp_path, writes, output_until=1100.0, phase=phase),
                            stopped=1100.0)
    assert 64.0 < worst <= 65.0


def test_worst_case_claude_after_a_stop_is_hold_plus_the_page_limit(tmp_path):
    """Stop writes idle: the debounce holds "Working" D, then a page whose polls fail holds it 35 s."""
    writes = claude_writes((1000.0, "UserPromptSubmit"), (1100.0, "Stop"))
    worst = worst_on_screen(lambda phase: file_harness_run(tmp_path, writes, output_until=1100.0, phase=phase),
                            stopped=1100.0)
    assert 39.0 < worst <= 5.0 + page_hold_seconds() == 40.0
