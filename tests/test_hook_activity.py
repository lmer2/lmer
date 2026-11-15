"""Claude's activity hook: event mapping, work periods, ownership and wiring."""
import fcntl
import importlib.util
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from lmer_cli import harness_activity

REPO_ROOT = Path(__file__).parent.parent
HOOK = REPO_ROOT / "hooks" / "activity.py"
SETTINGS = REPO_ROOT / "agent-files" / "claude" / "settings.json"

# hooks/ is not a package: load the script itself, under a name nothing else uses.
_spec = importlib.util.spec_from_file_location("lmer_activity_hook", HOOK)
hook = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hook)


# Stands in for a harness: runs the rest of argv as its child and exits with it.
WRAP = [sys.executable, "-c",
        "import subprocess, sys; sys.exit(subprocess.run(sys.argv[1:]).returncode)"]


def run(path, payload, *argv, env=None, harness=None):
    """The hook as the supervisor's harness would run it: this test process plays
    the supervisor, and *harness* (a wrapper chain) the process tree under it."""
    base = {k: v for k, v in os.environ.items() if not k.startswith("LMER_")}
    base["LMER_SUPERVISOR_PID"] = str(os.getpid())
    base.update(env if env is not None else {"LMER_ACTIVITY_FILE": str(path)})
    return subprocess.run(
        [*(WRAP if harness is None else harness), sys.executable, str(HOOK), *argv],
        input=json.dumps(payload), capture_output=True, text=True, env=base, timeout=60,
    )


def event(name, session="s-1", **extra):
    return {"hook_event_name": name, "session_id": session, **extra}


def doc(path):
    return json.loads(path.read_text())


@pytest.mark.parametrize("payload,argv,expected", [
    (event("UserPromptSubmit"), (), ("working", None)),
    (event("PreToolUse", tool_name="Bash"), (), ("working", None)),
    (event("PreToolUse", tool_name="AskUserQuestion"), (), ("waiting", "input")),
    (event("PostToolUse", tool_name="AskUserQuestion"), (), ("working", None)),
    (event("Stop"), (), ("idle", None)),
    (event("SessionStart", source="startup"), (), ("idle", None)),
    (event("SessionStart", source="clear"), (), ("idle", None)),
    (event("Notification", notification_type="permission_prompt"), ("waiting-approval",), ("waiting", "approval")),
    (event("Notification", notification_type="elicitation_dialog"), ("waiting-input",), ("waiting", "input")),
    (event("Notification", notification_type="idle_prompt"), ("idle",), ("idle", None)),
])
def test_each_event_maps_to_its_state_and_prints_nothing(tmp_path, payload, argv, expected):
    path = tmp_path / "activity.json"
    result = run(path, payload, *argv)
    assert result.returncode == 0 and result.stdout == "" and result.stderr == ""
    written = doc(path)
    assert (written["state"], written["waiting_on"]) == expected
    assert written["schema"] == 1 and written["source"] == "claude-hooks"
    assert path.stat().st_mode & 0o777 == 0o600


def test_unmapped_events_write_nothing(tmp_path):
    path = tmp_path / "activity.json"
    assert hook.record(str(path), event("SubagentStop"), [], now=1.0) is False
    assert not path.exists()


def test_a_compaction_mid_turn_leaves_the_turn_working(tmp_path):
    path = str(tmp_path / "activity.json")
    hook.record(path, event("UserPromptSubmit"), [], now=10.0)
    assert hook.record(path, event("SessionStart", source="compact"), [], now=20.0) is False
    assert (doc(Path(path))["state"], doc(Path(path))["since"]) == ("working", 10.0)


def test_a_prompt_after_an_interrupted_turn_starts_a_new_period(tmp_path):
    # Esc fires no hook, so the file still says working when the next prompt arrives.
    path = str(tmp_path / "activity.json")
    hook.record(path, event("UserPromptSubmit"), [], now=1000.0)
    hook.record(path, event("PreToolUse", tool_name="Bash"), [], now=1010.0)
    hook.record(path, event("UserPromptSubmit"), [], now=1300.0)
    assert (doc(Path(path))["since"], doc(Path(path))["updated"]) == (1300.0, 1300.0)
    hook.record(path, event("SessionStart", source="resume"), [], now=1400.0)
    hook.record(path, event("SessionStart", source="clear"), [], now=1500.0)
    assert (doc(Path(path))["state"], doc(Path(path))["since"]) == ("idle", 1500.0)


def test_since_holds_through_a_work_period_and_restarts_after_it(tmp_path):
    path = str(tmp_path / "activity.json")
    hook.record(path, event("UserPromptSubmit"), [], now=10.0)
    hook.record(path, event("PreToolUse", tool_name="Bash"), [], now=20.0)
    hook.record(path, event("PostToolUse", tool_name="Bash"), [], now=30.0)
    assert doc(Path(path))["since"] == 10.0 and doc(Path(path))["updated"] == 30.0
    hook.record(path, event("Stop"), [], now=40.0)
    assert (doc(Path(path))["state"], doc(Path(path))["since"]) == ("idle", 40.0)
    hook.record(path, event("UserPromptSubmit"), [], now=50.0)
    assert (doc(Path(path))["state"], doc(Path(path))["since"]) == ("working", 50.0)


def test_waiting_and_working_are_separate_periods(tmp_path):
    path = str(tmp_path / "activity.json")
    hook.record(path, event("UserPromptSubmit"), [], now=10.0)
    hook.record(path, event("Notification"), ["waiting-approval"], now=20.0)
    assert doc(Path(path))["since"] == 20.0
    hook.record(path, event("PostToolUse"), [], now=25.0)
    assert (doc(Path(path))["state"], doc(Path(path))["since"]) == ("working", 25.0)


@pytest.mark.parametrize("nested", [
    pytest.param(WRAP, id="same-executable"),
    # Claude's auto-updater can leave a nested claude on another executable.
    pytest.param(["timeout", "30"], id="other-executable"),
])
def test_a_nested_harness_cannot_write_its_parents_file(tmp_path, nested):
    path = tmp_path / "activity.json"
    assert run(path, event("UserPromptSubmit")).returncode == 0
    assert doc(path)["state"] == "working"
    # supervisor -> harness -> a nested harness -> hook
    result = run(path, event("Stop", session="nested"), harness=[*WRAP, *nested])
    assert result.returncode == 0 and result.stdout == ""
    assert doc(path)["state"] == "working"


@pytest.mark.parametrize("script", ['exec "$0" "$@"', '"$0" "$@"; exit $?'], ids=["exec", "child"])
def test_a_shell_between_the_harness_and_its_hook_is_fine(tmp_path, script):
    path = tmp_path / "activity.json"
    shell = [*WRAP, "/bin/sh", "-c", script]
    assert run(path, event("Stop"), harness=shell).returncode == 0
    assert doc(path)["state"] == "idle"


def test_a_new_session_id_in_the_same_tui_keeps_writing(tmp_path):
    path = tmp_path / "activity.json"
    run(path, event("UserPromptSubmit", session="before"))
    run(path, event("SessionStart", session="after", source="clear"))
    assert (doc(path)["state"], doc(path)["session_id"]) == ("idle", "after")


@pytest.mark.parametrize("extra", [{"LMER_HARNESS": "pi"}, {"LMER_SUPERVISOR_PID": ""}, {"LMER_SUPERVISOR_PID": "1"}])
def test_another_harness_or_no_known_supervisor_writes_nothing(tmp_path, extra):
    path = tmp_path / "activity.json"
    base = {k: v for k, v in os.environ.items() if not k.startswith("LMER_")}
    env = {"LMER_ACTIVITY_FILE": str(path), "LMER_SUPERVISOR_PID": str(os.getpid()), **extra}
    result = run(path, event("Stop"), env=env)
    assert result.returncode == 0 and not path.exists()


def test_ancestry_rule_on_a_described_tree():
    # supervisor 10 -> session claude 20 -> bash 30 (its Bash tool) -> nested claude 40 -> sh 50
    parents = {50: 40, 40: 30, 30: 20, 20: 10, 10: 1}
    exes = {50: "/bin/sh", 40: "/versions/2.1.323", 30: "/usr/bin/bash", 20: "/versions/2.1.318"}

    def rule(start, supervisor=10, exes=exes):
        return hook.run_by_session_harness(supervisor, start, parent_of=parents.__getitem__, exe_of=exes.__getitem__)

    assert rule(20) is True       # the session's own claude ran the hook
    assert rule(30) is True       # through one shell layer
    assert rule(40) is False      # a nested claude, whatever its executable
    assert rule(50) is False      # a shell under the nested claude
    assert rule(30, exes={**exes, 30: "/usr/bin/timeout"}) is False   # only a shell may sit between
    assert rule(30, supervisor=99) is False
    assert rule(1) is False


def test_fan_out_children_and_sessions_without_a_reader_write_nothing(tmp_path):
    path = tmp_path / "activity.json"
    result = run(path, event("Stop"), env={
        "LMER_ACTIVITY_FILE": str(path), "LMER_FANOUT_CHILD": "1", "LMER_SUPERVISOR_PID": str(os.getpid())})
    assert result.returncode == 0 and not path.exists()
    result = run(path, event("Stop"), env={"LMER_SUPERVISOR_PID": str(os.getpid())})
    assert result.returncode == 0 and not path.exists()


def test_garbage_on_stdin_or_a_missing_directory_never_fails_the_hook(tmp_path):
    path = tmp_path / "gone" / "activity.json"
    base = {k: v for k, v in os.environ.items() if not k.startswith("LMER_")}
    result = subprocess.run([sys.executable, str(HOOK)], input="not json", capture_output=True,
                            text=True, env={**base, "LMER_ACTIVITY_FILE": str(path)}, timeout=60)
    assert result.returncode == 0 and result.stdout == ""
    result = run(path, event("Stop"))
    assert result.returncode == 0 and result.stdout == ""


def test_writers_take_the_lock_and_give_up_rather_than_wait_on_it(tmp_path):
    path = tmp_path / "activity.json"
    hook.record(str(path), event("UserPromptSubmit"), [], now=1.0)
    lock = os.open(str(path) + ".lock", os.O_WRONLY | os.O_CREAT, 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        # A stuck writer holds the lock: this one drops its update instead of stalling the tool call.
        assert hook.record(str(path), event("Stop"), [], now=2.0) is False
        assert doc(path)["state"] == "working"
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        os.close(lock)
    assert hook.record(str(path), event("Stop"), [], now=3.0) is True
    assert doc(path)["state"] == "idle"
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".activity-")]


def test_concurrent_writers_never_tear_the_file(tmp_path):
    path = str(tmp_path / "activity.json")
    events = [event("PreToolUse", tool_name="Bash"), event("PostToolUse", tool_name="Bash")] * 16
    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(lambda e: hook.record(path, e, [], now=5.0), events))
    assert doc(Path(path))["state"] == "working"


@pytest.mark.parametrize("fifo_at", ["activity.json", "activity.json.lock"])
def test_a_fifo_in_place_of_the_file_or_its_lock_cannot_hang_the_hook(tmp_path, fifo_at):
    path = tmp_path / "activity.json"
    os.mkfifo(tmp_path / fifo_at)
    result = run(path, event("PreToolUse", tool_name="Bash"))
    assert result.returncode == 0 and result.stdout == ""


def test_the_supervisor_reads_what_the_hook_writes(tmp_path):
    path = tmp_path / "activity.json"
    hook.record(str(path), event("Notification"), ["waiting-approval"], now=100.0)
    reading = harness_activity.file_reading(
        harness_activity.read_file(path), idle_seconds=1.0, stale_after=60, now=103.0)
    assert (reading.state, reading.waiting_on, reading.source, reading.since) == (
        "waiting", "approval", "claude-hooks", 100.0)
    assert hook.ACTIVITY_FILE_ENV == harness_activity.ACTIVITY_FILE_ENV
    assert hook.SCHEMA == harness_activity.SCHEMA_VERSION


def _activity_entries(settings, event_name):
    return [
        (group.get("matcher"), entry["command"])
        for group in settings["hooks"].get(event_name, [])
        for entry in group["hooks"]
        if "hooks/activity.py" in entry["command"]
    ]


def test_every_settings_entry_bounds_the_hook():
    settings = json.loads(SETTINGS.read_text(encoding="utf-8"))
    entries = [entry for groups in settings["hooks"].values() for group in groups for entry in group["hooks"]
               if "hooks/activity.py" in entry["command"]]
    assert len(entries) == 8
    assert all(isinstance(entry.get("timeout"), int) and 0 < entry["timeout"] <= 10 for entry in entries)


@pytest.mark.parametrize("event_name", ["UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop", "SessionStart"])
def test_settings_run_the_hook_on_every_tool_and_turn_event(event_name):
    settings = json.loads(SETTINGS.read_text(encoding="utf-8"))
    entries = _activity_entries(settings, event_name)
    # Unmatched, so every tool counts; no argv, so the payload decides.
    assert entries == [(None, "python3 /Agents/global/hooks/activity.py")]


def test_settings_route_each_notification_to_its_state():
    settings = json.loads(SETTINGS.read_text(encoding="utf-8"))
    routed = {}
    for matcher, command in _activity_entries(settings, "Notification"):
        state = command.split()[-1]
        assert state in hook.ARGV_STATES
        for kind in matcher.split("|"):
            routed[kind] = state
    assert routed == {
        "permission_prompt": "waiting-approval", "worker_permission_prompt": "waiting-approval",
        "elicitation_dialog": "waiting-input", "elicitation_url_dialog": "waiting-input",
        "idle_prompt": "idle",
    }
