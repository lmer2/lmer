// pi extension: publish what pi is doing to the lmer supervisor.
//
// Loaded by pi-runner.sh with `-e`; it does nothing unless the supervisor named an
// activity file in LMER_ACTIVITY_FILE. It writes the document the supervisor reads, ages and
// normalises (src/lmer_cli/harness_activity.py; format in docs/SESSION-ACTIVITY.md):
//
//   agent_start                   -> working
//   ui_prompt_start               -> waiting (input)
//   ui_prompt_end                 -> working while a run is live, else idle
//   agent_settled                 -> idle   (pi's "will not continue" event; fires on abort too)
//   session_start / _shutdown     -> idle
//
// agent_end is deliberately not idle: pi may still retry, compact or take a queued
// message after it. Times are CLOCK_MONOTONIC seconds, the clock the supervisor
// reads (process.hrtime is uv_hrtime, which is CLOCK_MONOTONIC on Linux).
// Every failure is swallowed: a status side channel must never break the harness.

import fs from "node:fs";
import path from "node:path";

const SCHEMA = 1;
const SOURCE = "pi-extension";

function monotonicSeconds() {
  return Number(process.hrtime.bigint()) / 1e9;
}

function truthy(value) {
  return ["1", "true", "yes"].includes(String(value || "").trim().toLowerCase());
}

export function createActivity(file, { now = monotonicSeconds } = {}) {
  let current = null;
  let running = false;

  function publish(state, waitingOn = null, event = null) {
    const at = now();
    const same = current && current.state === state && current.waiting_on === waitingOn;
    current = {
      schema: SCHEMA, harness: "pi", source: SOURCE, state, waiting_on: waitingOn,
      since: same ? current.since : at, updated: at, event,
    };
    try {
      const temporary = path.join(path.dirname(file), `.activity-${process.pid}-${Math.random().toString(36).slice(2)}`);
      fs.writeFileSync(temporary, JSON.stringify(current), { mode: 0o600 });
      fs.renameSync(temporary, file);
    } catch {
      // nothing to report to: the reader treats an absent or old file as unknown
    }
  }

  return {
    agentStart() { running = true; publish("working", null, "agent_start"); },
    agentSettled() { running = false; publish("idle", null, "agent_settled"); },
    promptStart() { publish("waiting", "input", "ui_prompt_start"); },
    promptEnd() { publish(running ? "working" : "idle", null, "ui_prompt_end"); },
    sessionStart() { running = false; publish("idle", null, "session_start"); },
    sessionShutdown() { running = false; publish("idle", null, "session_shutdown"); },
    get current() { return current; },
  };
}

export default function (pi, env = process.env) {
  const file = env.LMER_ACTIVITY_FILE;
  // Taken, not shared: a harness pi runs in its bash tool (a nested claude, say)
  // would otherwise inherit the path and write over pi's state.
  delete env.LMER_ACTIVITY_FILE;
  if (!file || truthy(env.LMER_FANOUT_CHILD)) return;
  const activity = createActivity(file);
  pi.on("session_start", async () => activity.sessionStart());
  pi.on("agent_start", async () => activity.agentStart());
  pi.on("ui_prompt_start", async () => activity.promptStart());
  pi.on("ui_prompt_end", async () => activity.promptEnd());
  pi.on("agent_settled", async () => activity.agentSettled());
  pi.on("session_shutdown", async () => activity.sessionShutdown());
}
