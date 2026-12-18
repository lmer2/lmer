"""The compaction hook (issue 818): who it speaks for, what it prints, how it is wired."""
import importlib.util
import json
import os
import subprocess
import sys
import shutil
import threading
import time
import tomllib
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from lmer_platform import standing_orders

REPO_ROOT = Path(__file__).parent.parent
HOOK = REPO_ROOT / "hooks" / "standing_orders.py"
CLAUDE_SETTINGS = REPO_ROOT / "agent-files" / "claude" / "settings.json"
CODEX_REQUIREMENTS = REPO_ROOT / "agent-files" / "codex" / "requirements.toml"
COMMAND = "python3 /Agents/global/hooks/standing_orders.py"

# hooks/ is not a package, and the hook imports its sibling activity.py by name.
sys.path.insert(0, str(HOOK.parent))
try:
    _spec = importlib.util.spec_from_file_location("lmer_standing_orders_hook", HOOK)
    hook = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(hook)
finally:
    sys.path.remove(str(HOOK.parent))

# Stands in for one harness process: runs the rest of argv as its child.
WRAP = [sys.executable, "-c", "import subprocess, sys; sys.exit(subprocess.run(sys.argv[1:]).returncode)"]
# The npm wrapper codex is installed as: a node process running the native binary as its child.
NODE = ["node", "-e", "process.exitCode = require('child_process').spawnSync(process.argv[1], "
        "process.argv.slice(2), {stdio: 'inherit'}).status"]
# A shell that stays a process (a lone command would be exec'd in its place).
SHELL = ["sh", "-c", '"$@"; exit $?', "sh"]
BLOCK = "## Standing orders, re-sent after a compaction (platform)\n> Always rebase"
COMPACT = {"hook_event_name": "SessionStart", "source": "compact", "session_id": "s1"}
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


@pytest.fixture
def platform():
    """A fake platform: answers the route with *reply* and records what it was asked."""
    seen, reply = [], {"status": 200, "body": json.dumps({"text": BLOCK, "form": "full"}).encode()}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - the stdlib's name
            seen.append((self.path, self.headers.get("Authorization")))
            self.send_response(reply["status"])
            for name, value in reply.get("headers", {}).items():
                self.send_header(name, value)
            self.end_headers()
            try:
                if reply.get("drip"):
                    # One byte at a time, each well inside the socket timeout, the whole far past the hook's.
                    for byte in reply["body"]:
                        self.wfile.write(bytes([byte]))
                        self.wfile.flush()
                        time.sleep(reply["drip"])
                else:
                    self.wfile.write(reply["body"])
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield {"url": f"http://127.0.0.1:{server.server_port}/", "seen": seen, "reply": reply}
    server.shutdown()


def run(payload, env, layers=1, chain=None):
    """The hook under *chain* (default: *layers* harness processes); this test process plays the supervisor."""
    base = {key: value for key, value in os.environ.items() if not key.startswith("LMER_")}
    base["LMER_SUPERVISOR_PID"] = str(os.getpid())
    base.update(env)
    chain = WRAP * layers if chain is None else chain
    return subprocess.run([*chain, sys.executable, str(HOOK)], input=json.dumps(payload),
                          capture_output=True, text=True, env=base, timeout=60)


def context(done):
    """What the harness adds to the model's context, or None when the hook wrote nothing."""
    assert done.returncode == 0 and done.stderr == "", done.stderr
    if not done.stdout:
        return None
    output = json.loads(done.stdout)
    assert list(output) == ["hookSpecificOutput"] and output["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    return output["hookSpecificOutput"]["additionalContext"]


def ratchet(platform, **extra):
    return {"LMER_SESSION_KIND": "assistant", "LMER_PLATFORM_URL": platform["url"],
            "LMER_PLATFORM_SECRET": "s3cret", **extra}


def test_a_compacted_ratchet_gets_the_platforms_block(platform):
    assert context(run(COMPACT, ratchet(platform))) == BLOCK
    assert platform["seen"] == [("/api/assistant/instructions/resend", "Bearer s3cret")]


def test_padded_settings_still_reach_the_platform(platform):
    padded = ratchet(platform, LMER_PLATFORM_URL=f" {platform['url']}\n", LMER_PLATFORM_SECRET="s3cret\n")
    assert context(run(COMPACT, padded)) == BLOCK
    assert platform["seen"] == [("/api/assistant/instructions/resend", "Bearer s3cret")]


@pytest.mark.parametrize("payload", [
    {**COMPACT, "source": "startup"}, {**COMPACT, "source": "resume"}, {**COMPACT, "source": "clear"},
    {"hook_event_name": "SessionStart"}, [], "compact"])
def test_only_a_compaction_starts_it(platform, payload):
    assert context(run(payload, ratchet(platform))) is None
    assert platform["seen"] == []


@pytest.mark.parametrize("change", [
    {"LMER_SESSION_KIND": "worker"}, {"LMER_SESSION_KIND": ""}, {"LMER_FANOUT_CHILD": "1"},
    {"LMER_PLATFORM_SECRET": ""}, {"LMER_PLATFORM_SECRET": " "}, {"LMER_PLATFORM_URL": ""},
    {"LMER_HARNESS": "agy"}, {"LMER_HARNESS": "pi"}, {"LMER_SUPERVISOR_PID": "not-a-pid"}])
def test_anything_but_a_ratchets_own_harness_stays_silent(platform, change):
    assert context(run(COMPACT, ratchet(platform, **change))) is None
    assert platform["seen"] == []


@pytest.mark.parametrize("chain", [WRAP * 2, [*WRAP, *SHELL, *WRAP]], ids=["direct", "via-tool-shell"])
def test_a_harness_nested_under_a_claude_ratchet_stays_silent(platform, chain):
    assert context(run(COMPACT, ratchet(platform), chain=chain)) is None


def test_claude_accepts_a_shell_between_it_and_the_hook(platform):
    assert context(run(COMPACT, ratchet(platform), chain=[*WRAP, *SHELL])) == BLOCK


@needs_node
@pytest.mark.parametrize(("chain", "speaks"), [
    (WRAP, True),                               # native codex started by the supervisor
    ([*NODE, *WRAP], True),                     # the npm wrapper, then native codex
    ([*NODE, *WRAP, *SHELL], True),             # ... running the hook through a shell
    ([*NODE, *WRAP, *WRAP], False),             # a harness the Ratchet runs directly
    ([*NODE, *WRAP, *SHELL, *NODE, *WRAP], False),  # a nested npm codex in the tool shell
    ([*NODE, *NODE, *WRAP], False),             # a node that is not the supervisor's child
], ids=["native", "npm", "npm-shell", "nested", "nested-npm", "deep-node"])
def test_codex_accepts_only_its_own_backend(platform, chain, speaks):
    got = context(run(COMPACT, ratchet(platform, LMER_HARNESS="codex"), chain=chain))
    assert got == (BLOCK if speaks else None)


@pytest.mark.parametrize(("status", "body"), [
    (500, b'{"detail": "boom s3cret"}'), (200, b"not json"), (200, b'{"text": "  "}'), (200, b'{"text": 7}'),
    (200, b'{"text": "' + b"x" * (70 * 1024) + b'"}')])
def test_a_failed_read_gives_the_pointer_and_never_the_reply(platform, status, body):
    platform["reply"].update(status=status, body=body)
    assert context(run(COMPACT, ratchet(platform))) == standing_orders.POINTER


def test_a_redirect_is_not_followed_with_the_credential(platform):
    platform["reply"].update(status=302, body=b"", headers={"Location": platform["url"] + "elsewhere"})
    assert context(run(COMPACT, ratchet(platform))) == standing_orders.POINTER
    assert platform["seen"] == [("/api/assistant/instructions/resend", "Bearer s3cret")]


def test_a_trickling_reply_ends_in_the_pointer_before_the_hook_is_killed(platform):
    platform["reply"].update(drip=0.5)
    started = time.monotonic()
    got = context(run(COMPACT, ratchet(platform)))
    elapsed = time.monotonic() - started
    assert got == standing_orders.POINTER
    # The settings give the hook 10 s; the harness discards the output of a hook it kills.
    assert hook.DEADLINE_SECONDS <= elapsed < 9.5, elapsed


def test_an_unreachable_platform_gives_the_pointer():
    done = run(COMPACT, {"LMER_SESSION_KIND": "assistant", "LMER_PLATFORM_URL": "http://127.0.0.1:9",
                         "LMER_PLATFORM_SECRET": "s3cret"})
    assert context(done) == standing_orders.POINTER


def test_the_pointer_reaches_codex_wrapped_in_json():
    # Codex reads stdout starting with "[" or "{" as JSON; the pointer starts with "[".
    assert json.loads(hook.output(standing_orders.POINTER))["hookSpecificOutput"]["additionalContext"] == (
        standing_orders.POINTER)


def test_the_pointer_is_the_platforms_own():
    assert hook.POINTER == standing_orders.POINTER


def test_claude_runs_it_after_a_compaction_only():
    groups = json.loads(CLAUDE_SETTINGS.read_text())["hooks"]["SessionStart"]
    wired = [group for group in groups if any(entry["command"] == COMMAND for entry in group["hooks"])]
    assert [(group.get("matcher"), group["hooks"]) for group in wired] == [
        ("compact", [{"type": "command", "command": COMMAND, "timeout": 10}])]


def test_codex_runs_it_after_a_compaction_only():
    groups = tomllib.loads(CODEX_REQUIREMENTS.read_text())["hooks"]["SessionStart"]
    assert [(group.get("matcher"), group["hooks"]) for group in groups] == [
        ("compact", [{"type": "command", "command": COMMAND, "timeout": 10}])]
