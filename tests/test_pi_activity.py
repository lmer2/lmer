"""pi's activity extension, driven in node against a fake extension API, and its runner wiring."""
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from lmer_cli import harness_activity
from tests.test_harness_runners import _skip_if_real_binary, run_harness_runner

REPO_ROOT = Path(__file__).parent.parent
EXTENSION = REPO_ROOT / "libexec" / "pi-activity.js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")

# Registers the extension against a fake `pi`, then fires the events named on argv
# in order, printing the document after each one.
DRIVER = r"""
import fs from "node:fs";
const [extension, file, ...events] = process.argv.slice(1);
const handlers = {};
const pi = { on(name, handler) { handlers[name] = handler; } };
const mod = await import(extension);
const env = { LMER_ACTIVITY_FILE: file, LMER_FANOUT_CHILD: process.env.FAKE_FANOUT || "" };
mod.default(pi, env);
const out = { registered: Object.keys(handlers).sort(), documents: [], inherited: env.LMER_ACTIVITY_FILE ?? null };
for (const name of events) {
  await handlers[name]?.({}, {});
  out.documents.push(fs.existsSync(file) ? JSON.parse(fs.readFileSync(file, "utf8")) : null);
}
out.clock = Number(process.hrtime.bigint()) / 1e9;
console.log(JSON.stringify(out));
"""


def drive(tmp_path, *events, fanout=""):
    file = tmp_path / "activity.json"
    env = {**os.environ, "FAKE_FANOUT": fanout}
    result = subprocess.run(
        ["node", "--input-type=module", "-e", DRIVER, "--", EXTENSION.as_uri(), str(file), *events],
        capture_output=True, text=True, timeout=60, env=env,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout), file


def states(out):
    return [(d["state"], d["waiting_on"], d["event"]) for d in out["documents"]]


def test_a_run_is_working_until_pi_settles(tmp_path):
    out, file = drive(tmp_path, "session_start", "agent_start", "agent_settled")
    assert out["registered"] == sorted([
        "agent_settled", "agent_start", "session_shutdown", "session_start", "ui_prompt_end", "ui_prompt_start",
    ])
    assert states(out) == [
        ("idle", None, "session_start"), ("working", None, "agent_start"), ("idle", None, "agent_settled"),
    ]
    assert file.stat().st_mode & 0o777 == 0o600
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".activity-")]


def test_a_prompt_inside_a_run_waits_and_then_resumes_working(tmp_path):
    out, _ = drive(tmp_path, "agent_start", "ui_prompt_start", "ui_prompt_end", "agent_settled")
    assert states(out) == [
        ("working", None, "agent_start"), ("waiting", "input", "ui_prompt_start"),
        ("working", None, "ui_prompt_end"), ("idle", None, "agent_settled"),
    ]
    working, _, resumed, _ = out["documents"]
    # A new period after the prompt, not the first run's timer.
    assert resumed["since"] >= working["since"]


def test_a_prompt_outside_a_run_returns_to_idle(tmp_path):
    out, _ = drive(tmp_path, "ui_prompt_start", "ui_prompt_end")
    assert states(out)[-1] == ("idle", None, "ui_prompt_end")


def test_since_holds_across_repeated_states(tmp_path):
    out, _ = drive(tmp_path, "agent_start", "agent_start")
    first, second = out["documents"]
    assert second["since"] == first["since"] and second["updated"] >= first["updated"]


def test_shutdown_is_idle(tmp_path):
    out, _ = drive(tmp_path, "agent_start", "session_shutdown")
    assert states(out)[-1] == ("idle", None, "session_shutdown")


def test_pis_own_children_do_not_inherit_the_file(tmp_path):
    out, _ = drive(tmp_path, "agent_start")
    assert out["inherited"] is None


def test_fan_out_children_register_nothing(tmp_path):
    out, file = drive(tmp_path, "agent_start", fanout="1")
    assert out["registered"] == [] and not file.exists()


def test_the_supervisor_reads_what_the_extension_writes_on_its_own_clock(tmp_path):
    before = time.monotonic()
    out, file = drive(tmp_path, "agent_start")
    after = time.monotonic()
    # Same CLOCK_MONOTONIC as the supervisor, or "seconds" would be nonsense.
    assert before <= out["clock"] <= after
    reading = harness_activity.file_reading(
        harness_activity.read_file(file), idle_seconds=0.5, stale_after=60, now=after)
    assert (reading.state, reading.source) == ("working", "pi-extension")
    assert before <= reading.since <= after


@_skip_if_real_binary("pi")
class TestRunnerWiring:
    def test_loads_the_extension_when_the_supervisor_names_a_file(self, tmp_path):
        _, argv, _ = run_harness_runner("pi", tmp_path, env={"LMER_ACTIVITY_FILE": str(tmp_path / "a.json")})
        extension = argv[argv.index("-e") + 1]
        assert extension.endswith("/pi-activity.js")
        assert Path(extension).resolve() == EXTENSION.resolve()

    def test_loaded_even_before_the_supervisor_names_a_file(self, tmp_path):
        # The runner runs before the supervisor exports LMER_ACTIVITY_FILE.
        _, argv, _ = run_harness_runner("pi", tmp_path)
        assert argv[argv.index("-e") + 1].endswith("/pi-activity.js")


# The extension's own document builder, on an injected clock: prints each document it
# publishes, so a test can replay them at the moments they were written.
TIMED_DRIVER = r"""
const [extension, file, ...steps] = process.argv.slice(1);
const { createActivity } = await import(extension);
let at = 0;
const activity = createActivity(file, { now: () => at });
const out = [];
for (const step of steps) {
  const [method, moment] = step.split("@");
  at = Number(moment);
  activity[method]();
  out.push([at, activity.current]);
}
console.log(JSON.stringify(out));
"""


def pi_writes(tmp_path, *steps):
    result = subprocess.run(
        ["node", "--input-type=module", "-e", TIMED_DRIVER, "--", EXTENSION.as_uri(),
         str(tmp_path / "scratch.json"), *(f"{method}@{at}" for at, method in steps)],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    documents = json.loads(result.stdout)
    assert [d["event"] for _, d in documents] == [e for e in (
        {"agentStart": "agent_start", "agentSettled": "agent_settled"}[m] for _, m in steps)]
    return [(at, lambda path, d=d: path.write_text(json.dumps(d))) for at, d in documents]


def test_worst_case_pi_when_it_never_settles_is_stale_bound_plus_hold(tmp_path):
    """pi dies or its extension stops mid-run: no agent_settled, so the claim's bound ends it."""
    from tests.test_harness_activity import file_harness_run, worst_on_screen

    writes = pi_writes(tmp_path, (1000.0, "agentStart"))
    worst = worst_on_screen(lambda phase: file_harness_run(tmp_path, writes, output_until=1100.0, phase=phase),
                            stopped=1100.0)
    assert 64.0 < worst <= 65.0


def test_worst_case_pi_after_it_settles_is_hold_plus_the_page_limit(tmp_path):
    """agent_settled (an Esc included) writes idle: D of debounce, then the page's own hold."""
    from tests.test_harness_activity import file_harness_run, page_hold_seconds, worst_on_screen

    writes = pi_writes(tmp_path, (1000.0, "agentStart"), (1100.0, "agentSettled"))
    worst = worst_on_screen(lambda phase: file_harness_run(tmp_path, writes, output_until=1100.0, phase=phase),
                            stopped=1100.0)
    assert 39.0 < worst <= 5.0 + page_hold_seconds() == 40.0
