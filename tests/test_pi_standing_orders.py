"""pi's standing-orders extension (issue 818), driven in node against a fake extension API."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from lmer_platform import standing_orders
from tests.test_harness_runners import _skip_if_real_binary, run_harness_runner

REPO_ROOT = Path(__file__).parent.parent
EXTENSION = REPO_ROOT / "libexec" / "pi-standing-orders.js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")

# Registers the extension against a fake `pi` and a fake fetch (its reply named by
# `mode`), then fires the events named in `steps`, recording what `context` returns.
DRIVER = r"""
const [extension, spec] = process.argv.slice(1);
const { env, mode, steps } = JSON.parse(spec);
const handlers = {};
const pi = { on(name, handler) { handlers[name] = handler; } };
const calls = [];
const reply = (body, ok = true) => ({ ok, text: async () => JSON.stringify(body) });
async function fakeFetch(url, options) {
  calls.push({ url, auth: options.headers.Authorization, timed: options.signal instanceof AbortSignal,
               redirect: options.redirect });
  if (mode === "throw") throw new Error("unreachable s3cret");
  if (mode === "500") return reply({ detail: "boom" }, false);
  if (mode === "blank") return reply({ text: "  " });
  if (mode === "huge") return reply({ text: "x".repeat(70 * 1024) });
  if (mode === "same") return reply({ text: "BLOCK", form: "full" });
  return reply({ text: `BLOCK${calls.length}`, form: "full" });
}
const mod = await import(extension);
mod.default(pi, env, fakeFetch);
const out = { registered: Object.keys(handlers).sort(), contexts: [], calls, pointer: mod.POINTER };
const history = [{ role: "user", content: "hello", timestamp: 1 }];
for (const step of steps) {
  if (step === "tick") {
    await new Promise((done) => setTimeout(done, 20));
  } else if (step === "context") {
    const result = await handlers.context?.({ messages: history.slice() }, {});
    out.contexts.push(result === undefined ? null : result.messages);
  } else {
    await handlers[step]?.({}, {});
  }
}
console.log(JSON.stringify(out));
"""

RATCHET = {"LMER_SESSION_KIND": "assistant", "LMER_PLATFORM_URL": "http://platform:8000/",
           "LMER_PLATFORM_SECRET": "s3cret"}


def drive(*steps, env=None, mode="ok"):
    spec = json.dumps({"env": RATCHET if env is None else env, "mode": mode, "steps": list(steps)})
    result = subprocess.run(["node", "--input-type=module", "-e", DRIVER, "--", EXTENSION.as_uri(), spec],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _system(messages):
    return [(m["role"], m["content"]) for m in messages if m["role"] == "system"]


def test_after_a_compaction_every_request_carries_the_block_as_a_system_message():
    out = drive("context", "session_compact", "context", "context")
    assert out["registered"] == ["before_agent_start", "context", "session_compact", "session_start"]
    assert out["calls"] == [{"url": "http://platform:8000/api/assistant/instructions/resend",
                             "auth": "Bearer s3cret", "timed": True, "redirect": "error"}]
    before, first, second = out["contexts"]
    assert before is None
    for messages in (first, second):
        assert messages[0]["role"] == "system" and messages[0]["content"] == "BLOCK1"
        assert messages[1:] == [{"role": "user", "content": "hello", "timestamp": 1}]


def test_each_run_after_a_compaction_reads_the_orders_again():
    out = drive("before_agent_start", "context", "session_compact", "context", "before_agent_start", "context")
    assert len(out["calls"]) == 2
    assert [_system(messages) if messages else None for messages in out["contexts"]] == [
        None, [("system", "BLOCK1")], [("system", "BLOCK2")]]


def test_unchanged_orders_send_the_same_message_on_every_run():
    # Byte-identical, timestamp included: what keeps the provider's cache of the conversation.
    out = drive("session_compact", "context", "tick", "before_agent_start", "context", "tick",
                "before_agent_start", "context", mode="same")
    assert len(out["calls"]) == 3
    first, second, third = (messages[0] for messages in out["contexts"])
    assert first == second == third and first["content"] == "BLOCK"


def test_a_new_session_drops_the_block():
    out = drive("session_compact", "session_start", "before_agent_start", "context")
    assert (out["contexts"], len(out["calls"])) == ([None], 1)


@pytest.mark.parametrize("mode", ["throw", "500", "blank", "huge"])
def test_a_failed_read_carries_the_pointer(mode):
    [messages] = drive("session_compact", "context", mode=mode)["contexts"]
    assert _system(messages) == [("system", standing_orders.POINTER)]


@pytest.mark.parametrize("change", [
    {"LMER_SESSION_KIND": "worker"}, {"LMER_SESSION_KIND": None}, {"LMER_FANOUT_CHILD": "1"},
    {"LMER_PLATFORM_URL": None}, {"LMER_PLATFORM_SECRET": ""}, {"LMER_PLATFORM_SECRET": "  \n"},
    {"LMER_PLATFORM_URL": " "}])
def test_anything_but_a_ratchet_registers_nothing(change):
    env = {key: value for key, value in {**RATCHET, **change}.items() if value is not None}
    out = drive("session_compact", "context", env=env)
    assert (out["registered"], out["calls"], out["contexts"]) == ([], [], [None])


def test_the_pointer_is_the_platforms_own():
    assert drive()["pointer"] == standing_orders.POINTER


@_skip_if_real_binary("pi")
def test_the_runner_loads_it_after_the_activity_extension(tmp_path):
    _, argv, _ = run_harness_runner("pi", tmp_path)
    loaded = [argv[index + 1] for index, arg in enumerate(argv) if arg == "-e"]
    assert [re.sub(r".*/", "", path) for path in loaded] == ["pi-activity.js", "pi-standing-orders.js"]
    assert Path(loaded[1]).resolve() == EXTENSION.resolve()
