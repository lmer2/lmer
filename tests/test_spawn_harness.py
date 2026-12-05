"""Tests for spawn-harness (lmer_cli.container.spawn_harness).

Covers config parsing, agent resolution UX, child-env composition (including
the structural no-grandchildren strip and the non-interactive marker), prompt
composition (including the in-band non-interactive notice), harness selection
from the child env, end-to-end child execution against stub binaries
(argv/env capture, output redirection, exit-code mirroring, timeout), and the
bin/ wrapper.
"""

import argparse
import builtins
import json
import os
import shlex
import signal
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from lmer_cli.container import spawn_harness
from lmer_cli.container.spawn_harness import (
    NONINTERACTIVE_NOTICE,
    build_child_env,
    load_agents_config,
    parse_env_pairs,
    resolve_agent,
    resolve_prompt,
    select_harness,
)
from lmer_cli.harness import HARNESSES, NONINTERACTIVE_ENV, build_exec_argv

BIN_WRAPPER = Path(__file__).parent.parent / "bin" / "spawn-harness"

#: Stands in for a real token. In-process runs never read the real source
#: (conftest ``_isolate_container_environ``); subprocess runs that spawn a stub
#: child pass this so they never fall back to it.
FAKE_OAUTH_TOKEN = "fixture-oauth-token-not-real"

CONFIG = {
    "opus-review": {"env": {"LMER_LLM_NAME": "opus", "LMER_REASONING_EFFORT": "max"}},
    "sol-review": {"env": {"LMER_HARNESS": "codex", "LMER_LLM_NAME": "gpt-5.6-sol"}},
    "second-pass": {"env": {"LMER_LLM_NAME": "opus"}, "prompt": "Second pass framing."},
}


#: The real process-tree walk, for the tests that assert on it.
REAL_FANOUT_CHILD_ANCESTOR = spawn_harness.fanout_child_ancestor


@pytest.fixture(autouse=True)
def no_fanout_child_ancestor(monkeypatch):
    """In-process runs ignore the real process tree, so the suite also passes
    when it runs inside a fan-out child. Subprocess runs of the wrapper still
    walk it."""
    monkeypatch.setattr(spawn_harness, "fanout_child_ancestor", lambda: None)


def _config_env(config=CONFIG):
    return {"LMER_SPAWN_AGENTS_CONFIG": json.dumps(config)}


def _wait_for_pid_file(pid_file: Path, timeout: float = 15) -> int:
    """The pid a stub child recorded, waiting for *content* (issue #142).

    ``echo $$ > file`` truncates before writing, so waiting on ``exists()``
    alone can read ``""`` and die in ``int("")``.
    """
    deadline = time.monotonic() + timeout
    recorded = ""
    while time.monotonic() < deadline:
        if pid_file.exists():
            recorded = pid_file.read_text().strip()
            if recorded:
                break
        time.sleep(0.05)
    assert recorded, (
        f"stub child never recorded its pid in {pid_file} "
        f"(exists={pid_file.exists()})"
    )
    return int(recorded)


class TestLoadAgentsConfig:
    def test_absent_and_blank_yield_empty(self):
        assert load_agents_config({}) == {}
        assert load_agents_config({"LMER_SPAWN_AGENTS_CONFIG": "  "}) == {}

    def test_valid_config_parses(self):
        assert load_agents_config(_config_env()) == CONFIG

    def test_host_input_name_is_not_read(self):
        """The unscoped pair is ambient in the container (issue #283): reading
        it as a fallback would put the outer session's selection back."""
        assert load_agents_config({"LMER_AGENTS_CONFIG": json.dumps(CONFIG)}) == {}

    def test_invalid_json_exits_2(self, capsys):
        with pytest.raises(SystemExit) as exc:
            load_agents_config({"LMER_SPAWN_AGENTS_CONFIG": "{nope"})
        assert exc.value.code == 2
        assert "not valid JSON" in capsys.readouterr().err

    @pytest.mark.parametrize(
        "payload",
        [
            '["a"]',
            '{"a": "text"}',
            '{"a": {"env": ["not-a-map"]}}',
            '{"a": {"env": {}, "prompt": 5}}',
        ],
    )
    def test_wrong_shapes_exit_2(self, payload):
        with pytest.raises(SystemExit) as exc:
            load_agents_config({"LMER_SPAWN_AGENTS_CONFIG": payload})
        assert exc.value.code == 2


class TestResolveAgent:
    def test_known_name_resolves(self):
        assert resolve_agent("opus-review", CONFIG) is CONFIG["opus-review"]

    def test_unknown_name_lists_available(self, capsys):
        with pytest.raises(SystemExit) as exc:
            resolve_agent("nope", CONFIG)
        assert exc.value.code == 2
        err = capsys.readouterr().err
        assert "nope" in err
        assert "opus-review, second-pass, sol-review" in err

    def test_no_agents_configured_points_at_launch_flag(self, capsys):
        with pytest.raises(SystemExit) as exc:
            resolve_agent("any", {})
        assert exc.value.code == 2
        assert "--agents" in capsys.readouterr().err


class TestParseEnvPairs:
    def test_pairs_parse_last_wins(self):
        assert parse_env_pairs(["A=1", "B=x=y", "A=2"]) == {"A": "2", "B": "x=y"}

    @pytest.mark.parametrize("bad", ["NOEQUALS", "=value"])
    def test_malformed_pair_exits_2(self, bad):
        with pytest.raises(SystemExit) as exc:
            parse_env_pairs([bad])
        assert exc.value.code == 2


class TestBuildChildEnv:
    def test_overlay_precedence(self):
        child = build_child_env(
            {"KEEP": "parent", "OVERRIDE": "parent", "CLI": "parent"},
            {"OVERRIDE": "preset", "CLI": "preset"},
            {"CLI": "cli"},
        )
        assert child["KEEP"] == "parent"
        assert child["OVERRIDE"] == "preset"
        assert child["CLI"] == "cli"

    def test_fanout_vars_stripped_no_grandchildren(self):
        # Both spellings: the scoped pair spawn-harness reads, and the
        # host-input pair a child would otherwise hand to a nested `lmer`.
        child = build_child_env(
            {
                "LMER_SPAWN_AGENTS": "a,b",
                "LMER_SPAWN_AGENTS_CONFIG": "{}",
                "LMER_AGENTS": "a,b",
                "LMER_AGENTS_CONFIG": "{}",
            },
            {"LMER_SPAWN_AGENTS": "sneaky", "LMER_AGENTS": "sneaky"},
            {},
        )
        assert "LMER_SPAWN_AGENTS" not in child
        assert "LMER_SPAWN_AGENTS_CONFIG" not in child
        assert "LMER_AGENTS" not in child
        assert "LMER_AGENTS_CONFIG" not in child

    def test_child_is_marked_non_interactive(self):
        """Children carry LMER_NONINTERACTIVE=1 — nobody is attached to answer."""
        child = build_child_env({}, {}, {})
        assert child["LMER_NONINTERACTIVE"] == "1"

    @pytest.mark.parametrize("source", ["parent", "agent", "cli"])
    def test_non_interactive_cannot_be_unset(self, source):
        """No overlay turns it off: a child harness process has no human, period."""
        off = {"LMER_NONINTERACTIVE": "0"}
        envs = {
            "parent": (off, {}, {}),
            "agent": ({}, off, {}),
            "cli": ({}, {}, off),
        }[source]
        assert build_child_env(*envs)["LMER_NONINTERACTIVE"] == "1"

    def test_non_interactive_env_uses_shared_constant(self):
        """The name is the registry constant, so host and container cannot drift."""
        assert NONINTERACTIVE_ENV == "LMER_NONINTERACTIVE"
        assert NONINTERACTIVE_ENV in build_child_env({}, {}, {})


class TestSelectHarness:
    def test_agent_explicit_harness_wins_over_model_hint(self):
        overlay = {"LMER_HARNESS": "codex", "LMER_LLM_NAME": "opus"}
        harness = select_harness(dict(overlay), overlay)
        assert harness.name == "codex"

    def test_agent_explicit_harness_normalized(self):
        overlay = {"LMER_HARNESS": " Codex "}
        assert select_harness(dict(overlay), overlay).name == "codex"

    def test_overlay_model_hint_selects_harness(self):
        for model, expected in (("gpt-5.2", "codex"), ("sonnet", "claude")):
            overlay = {"LMER_LLM_NAME": model}
            assert select_harness(dict(overlay), overlay).name == expected

    def test_inherited_model_never_reroutes_env_less_agent(self):
        # A session launched --harness pi with LMER_LLM_NAME=sonnet (a
        # legitimate keys-via-API setup): an agent with an empty overlay
        # must run pi — the inherited model hint must not outrank the
        # inherited explicit harness the operator already chose over it.
        child_env = {"LMER_HARNESS": "pi", "LMER_LLM_NAME": "sonnet"}
        assert select_harness(child_env, {}).name == "pi"
        # Same-harness child: the parent's model is valid there — kept.
        assert child_env["LMER_LLM_NAME"] == "sonnet"

    def test_model_hint_beats_inherited_parent_harness(self):
        # The container always carries the PARENT session's resolved
        # LMER_HARNESS; a model-only agent preset must still get the harness
        # its model implies, not the orchestrator's.
        child_env = {"LMER_HARNESS": "codex", "LMER_LLM_NAME": "opus"}
        assert select_harness(child_env, {"LMER_LLM_NAME": "opus"}).name == "claude"

    def test_inherited_parent_harness_used_without_hint(self):
        # No agent config at all → the child runs the session's own harness.
        assert select_harness({"LMER_HARNESS": "pi"}, {}).name == "pi"

    def test_default_is_claude(self):
        assert select_harness({}, {}).name == "claude"

    def test_selected_name_written_back_to_child_env(self):
        child_env = {"LMER_HARNESS": "codex", "LMER_LLM_NAME": "opus"}
        select_harness(child_env, {"LMER_LLM_NAME": "opus"})
        assert child_env["LMER_HARNESS"] == "claude"

    def test_unknown_agent_harness_exits_2(self, capsys):
        with pytest.raises(SystemExit) as exc:
            select_harness({"LMER_HARNESS": "not-a-harness"}, {"LMER_HARNESS": "not-a-harness"})
        assert exc.value.code == 2
        assert "not-a-harness" in capsys.readouterr().err

    def test_foreign_inherited_model_dropped_for_cross_harness_child(self):
        # Harness-only agent from a claude session running fable: the child
        # must not get `codex --model fable` — the inherited claude-family
        # model is dropped so the codex child runs its default model.
        parent = {"LMER_HARNESS": "claude", "LMER_LLM_NAME": "fable"}
        overlay = {"LMER_HARNESS": "codex"}
        child_env = {**parent, **overlay}
        assert select_harness(child_env, overlay, parent).name == "codex"
        assert "LMER_LLM_NAME" not in child_env

    def test_inherited_model_matching_child_harness_kept(self):
        # The inherited model implies the selected harness — native, kept.
        parent = {"LMER_HARNESS": "claude", "LMER_LLM_NAME": "gpt-5.2"}
        overlay = {"LMER_HARNESS": "codex"}
        child_env = {**parent, **overlay}
        select_harness(child_env, overlay, parent)
        assert child_env["LMER_LLM_NAME"] == "gpt-5.2"

    def test_hintless_inherited_model_kept(self):
        # A model implying no harness (custom registry name) is ambiguous —
        # never dropped.
        parent = {"LMER_HARNESS": "pi", "LMER_LLM_NAME": "my-custom-model"}
        overlay = {"LMER_HARNESS": "codex"}
        child_env = {**parent, **overlay}
        select_harness(child_env, overlay, parent)
        assert child_env["LMER_LLM_NAME"] == "my-custom-model"

    def test_overlay_model_always_kept(self):
        # The agent chose its model explicitly — the drop only guards the
        # inherited case.
        parent = {"LMER_HARNESS": "claude", "LMER_LLM_NAME": "fable"}
        overlay = {"LMER_HARNESS": "codex", "LMER_LLM_NAME": "gpt-5.6-sol"}
        child_env = {**parent, **overlay}
        select_harness(child_env, overlay, parent)
        assert child_env["LMER_LLM_NAME"] == "gpt-5.6-sol"

    def test_session_harness_child_keeps_session_model(self, capsys):
        # A --harness pi session running an Anthropic model via API keys:
        # a child re-pinned to pi by its overlay still runs the session's
        # model — same-harness children inherit the parent's working setup.
        parent = {"LMER_HARNESS": "pi", "LMER_LLM_NAME": "sonnet"}
        overlay = {"LMER_HARNESS": "pi"}
        child_env = {**parent, **overlay}
        assert select_harness(child_env, overlay, parent).name == "pi"
        assert child_env["LMER_LLM_NAME"] == "sonnet"


class TestWarnMissingCredentials:
    """Spawn-time complement of the launch-time credential warning (issue
    #131): a --env reroute can select a harness the launch computation never
    saw, whose credential files were never mounted — that must warn (on
    stderr, never error), while the session's own harness stays exempt."""

    def _exists(self, monkeypatch, present):
        monkeypatch.setattr(
            spawn_harness.os.path, "exists", lambda p: p in present
        )

    def test_rerouted_child_with_no_mounted_creds_warns(self, monkeypatch, capsys):
        self._exists(monkeypatch, set())
        spawn_harness.warn_missing_credentials(
            "sol", HARNESSES["codex"], {"LMER_HARNESS": "claude"}
        )
        err = capsys.readouterr().err
        assert "agent 'sol' runs on codex" in err
        assert "/home/developer/.codex/auth.json" in err
        assert "may fail to authenticate" in err

    def test_session_harness_child_is_exempt(self, monkeypatch, capsys):
        self._exists(monkeypatch, set())
        spawn_harness.warn_missing_credentials(
            "opus-review", HARNESSES["claude"], {"LMER_HARNESS": "claude"}
        )
        assert capsys.readouterr().err == ""

    def test_any_mounted_cred_file_silences(self, monkeypatch, capsys):
        self._exists(monkeypatch, {"/home/developer/.pi/agent/auth.json"})
        spawn_harness.warn_missing_credentials(
            "pi-agent", HARNESSES["pi"], {"LMER_HARNESS": "claude"}
        )
        assert capsys.readouterr().err == ""


class TestResolvePrompt:
    """The four prompt cases, unit-tested directly (not just end-to-end)."""

    def _ns(self, prompt=None, prompt_file=None):
        return argparse.Namespace(prompt=prompt, prompt_file=prompt_file)

    def test_caller_prompt_alone(self):
        assert (
            spawn_harness.resolve_prompt(self._ns(prompt="task"), {})
            == f"{NONINTERACTIVE_NOTICE}\n\ntask"
        )

    def test_preamble_alone(self):
        agent = {"prompt": "canned persona"}
        assert (
            spawn_harness.resolve_prompt(self._ns(), agent)
            == f"{NONINTERACTIVE_NOTICE}\n\ncanned persona"
        )

    def test_preamble_prepended_to_caller_prompt(self):
        agent = {"prompt": "persona"}
        assert (
            spawn_harness.resolve_prompt(self._ns(prompt="task"), agent)
            == f"{NONINTERACTIVE_NOTICE}\n\npersona\n\ntask"
        )

    def test_prompt_file_combined_with_preamble(self, tmp_path):
        path = tmp_path / "p.md"
        path.write_text("from file")
        agent = {"prompt": "persona"}
        result = spawn_harness.resolve_prompt(self._ns(prompt_file=str(path)), agent)
        assert result == f"{NONINTERACTIVE_NOTICE}\n\npersona\n\nfrom file"

    def test_no_prompt_and_no_preamble_exits_2(self):
        with pytest.raises(SystemExit) as exc:
            spawn_harness.resolve_prompt(self._ns(), {})
        assert exc.value.code == 2

    def test_empty_caller_prompt_rejected_even_with_preamble(self):
        with pytest.raises(SystemExit) as exc:
            spawn_harness.resolve_prompt(self._ns(prompt="  "), {"prompt": "persona"})
        assert exc.value.code == 2

    def test_unreadable_prompt_file_exits_2(self, tmp_path):
        with pytest.raises(SystemExit) as exc:
            spawn_harness.resolve_prompt(
                self._ns(prompt_file=str(tmp_path / "nope.md")), {}
            )
        assert exc.value.code == 2

    @pytest.mark.parametrize(
        "ns_kwargs, agent",
        [
            ({"prompt": "task"}, {}),
            ({}, {"prompt": "persona"}),
            ({"prompt": "task"}, {"prompt": "persona"}),
        ],
    )
    def test_notice_leads_every_prompt_shape(self, ns_kwargs, agent):
        """The rule must reach the child whatever the prompt is composed from.

        LMER_NONINTERACTIVE marks the process, but no path renders an env value
        into a model's context — and a claude child gets no AGENTS.md at all
        (it execs the binary with no runner script). The prompt is the only
        channel every harness reads the same way (#137).
        """
        result = spawn_harness.resolve_prompt(self._ns(**ns_kwargs), agent)
        assert result.startswith(NONINTERACTIVE_NOTICE)

    def test_notice_states_the_rule_not_just_the_flag(self):
        """A bare "you are non-interactive" would leave the agent to infer the rule."""
        assert "no human is attached" in NONINTERACTIVE_NOTICE.lower()
        assert "Do not end your turn asking for approval" in NONINTERACTIVE_NOTICE
        assert "do not perform the gated action" in NONINTERACTIVE_NOTICE
        assert "is still approval" in NONINTERACTIVE_NOTICE

    def test_notice_does_not_rescue_an_empty_prompt(self):
        """Emptiness is judged on the caller's/preset's text, never on the notice."""
        with pytest.raises(SystemExit) as exc:
            spawn_harness.resolve_prompt(self._ns(prompt=""), {})
        assert exc.value.code == 2

    def test_notice_shields_a_dash_leading_prompt(self):
        """Side effect worth pinning: the notice removes the leading-dash hazard.

        ``build_exec_argv`` rejects a prompt starting with ``-`` for a harness
        with no ``--`` sentinel (pi), because the child CLI would parse it as
        flags. With the notice leading, the composed prompt never starts with a
        dash, so the child sees prompt text — the guard stays in place for
        direct callers, it just cannot trip on this path any more.
        """
        composed = spawn_harness.resolve_prompt(self._ns(prompt="--version"), {})
        assert not composed.lstrip().startswith("-")
        argv, _ = build_exec_argv(HARNESSES["pi"], composed, unattended=True)
        assert argv[-1] == composed


def _make_stub(
    tmp_path,
    binary,
    exit_code=0,
    sleep=None,
    self_kill=None,
    stderr_text=None,
    stdout_text=None,
    stdin_target_file=None,
):
    """Drop a stub harness binary recording argv/env, return its record files.

    ``stdout_text`` replaces the default ``"<binary> stdout"`` answer — the
    degenerate-output tests need a child that prints nothing at all (``""``),
    only whitespace, or a terse-but-real answer.
    """
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)
    argv_file = tmp_path / f"{binary}-argv.txt"
    env_file = tmp_path / f"{binary}-env.txt"
    stub = fake_bin / binary
    answer = f"{binary} stdout\n" if stdout_text is None else stdout_text
    lines = [
        "#!/bin/bash",
        f'printf "%s\\n" "$@" > "{argv_file}"',
        f'env > "{env_file}"',
    ]
    if stdin_target_file:
        lines.append(
            f"readlink /proc/self/fd/0 > {shlex.quote(str(stdin_target_file))}"
        )
    if answer:
        lines.append(f'printf "%s" {shlex.quote(answer)}')
    if stderr_text:
        lines.append(f'echo "{stderr_text}" >&2')
    if sleep:
        lines.append(f"sleep {sleep}")
    if self_kill:
        lines.append(f"kill -{self_kill} $$")
    lines.append(f"exit {exit_code}")
    stub.write_text("\n".join(lines) + "\n")
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return fake_bin, argv_file, env_file


def _run_main(tmp_path, args, config=CONFIG, extra_env=None, stub="claude", **stub_kwargs):
    """Run spawn_harness.main() in-process with a stubbed binary on PATH."""
    fake_bin, argv_file, env_file = _make_stub(tmp_path, stub, **stub_kwargs)
    env = {
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "LMER_SPAWN_AGENTS": ",".join(config),
        **_config_env(config),
        **(extra_env or {}),
    }
    with pytest.MonkeyPatch.context() as mp:
        for key in list(spawn_harness.os.environ):
            if key.startswith("LMER_"):
                mp.delenv(key, raising=False)
        for key, value in env.items():
            mp.setenv(key, value)
        with pytest.raises(SystemExit) as exc:
            spawn_harness.main(args)
    return exc.value.code, argv_file, env_file


class TestMainEndToEnd:
    def test_claude_child_runs_with_model_and_effort(self, tmp_path):
        code, argv_file, env_file = _run_main(
            tmp_path, ["opus-review", "--prompt", "review the diff"]
        )
        assert code == 0
        argv = argv_file.read_text().splitlines()
        # The child keeps its transcript under a known id (#647 Q6), so
        # --no-session-persistence gives way to --session-id <uuid>.
        assert argv[:2] + argv[4:9] == [
            "-p",
            "--dangerously-skip-permissions",
            "--model",
            "opus",
            "--effort",
            "max",
            "--",
        ]
        assert argv[2] == "--session-id" and str(uuid.UUID(argv[3])) == argv[3]
        # The prompt is the notice plus the caller's text; the stub writes argv
        # one entry per line, so the notice's own newlines land as extra lines.
        assert "\n".join(argv[9:]) == f"{NONINTERACTIVE_NOTICE}\n\nreview the diff"
        env_lines = env_file.read_text().splitlines()
        assert "LMER_LLM_NAME=opus" in env_lines
        # The marker must survive all the way to the spawned process, not just
        # to build_child_env's return value.
        assert f"{NONINTERACTIVE_ENV}=1" in env_lines
        # Line-anchored on purpose: in CI the child inherits variables like
        # CI_MERGE_REQUEST_DESCRIPTION whose *text* mentions LMER_AGENTS —
        # only actual fan-out variables must be absent.
        assert not any(
            line.startswith(
                (
                    "LMER_SPAWN_AGENTS=",
                    "LMER_SPAWN_AGENTS_CONFIG=",
                    "LMER_AGENTS=",
                    "LMER_AGENTS_CONFIG=",
                )
            )
            for line in env_lines
        )

    def test_codex_child_selected_by_preset_env(self, tmp_path):
        code, argv_file, _ = _run_main(
            tmp_path, ["sol-review", "--prompt", "p"], stub="codex"
        )
        assert code == 0
        argv = argv_file.read_text().splitlines()
        assert argv[0] == "exec"
        assert "--dangerously-bypass-approvals-and-sandbox" in argv
        assert argv[-1] == "p"
        # The notice reaches a cross-harness child too — it rides the prompt,
        # which every harness passes through identically.
        assert NONINTERACTIVE_NOTICE.splitlines()[0] in argv

    def test_pi_child_of_non_pi_parent_renders_its_registry(self, tmp_path):
        """A pi child exec'd directly by a non-pi parent must get the merged
        registry pi actually reads: pi-runner.sh (which renders it at session
        start) never runs on this path, and the host overlay is mounted at the
        side path ``models.host.json``."""
        agent_dir = tmp_path / ".pi" / "agent"
        agent_dir.mkdir(parents=True)
        (agent_dir / "models.host.json").write_text(
            json.dumps(
                {
                    "providers": {
                        "fixture-local": {
                            "baseUrl": "http://127.0.0.1:8080/v1",
                            "apiKey": "local",
                            "models": [{"id": "fixture-model"}],
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        config = {"pi-review": {"env": {"LMER_HARNESS": "pi"}}}
        code, _, _ = _run_main(
            tmp_path,
            ["pi-review", "--prompt", "p"],
            config=config,
            extra_env={"LMER_HARNESS": "claude"},
            stub="pi",
        )
        assert code == 0
        written = json.loads((agent_dir / "models.json").read_text(encoding="utf-8"))
        assert written["providers"]["fixture-local"]["models"] == [
            {"id": "fixture-model"}
        ]

    def test_agy_child_of_non_agy_parent_seeds_writable_config(self, tmp_path):
        """An agy child exec'd directly by a non-agy parent must get writable
        copies of mounted .host files so agy settings save/onboarding never hits
        EBUSY, plus completed onboarding/pre-trust state and file-token env."""
        cli_dir = tmp_path / ".gemini" / "antigravity-cli"
        cli_dir.mkdir(parents=True)
        (cli_dir / "settings.host.json").write_text('{"colorScheme":"dark"}\n')
        (cli_dir / "jetski_state.host.pbtxt").write_text("post_onboarding: true\n")
        (cli_dir / "onboarding.host.json").write_text(
            '{"consumerOnboardingComplete":true,"enterpriseOnboardingComplete":false,"extra":1}\n'
        )
        (cli_dir / "antigravity-oauth-token.host").write_text('{"token":"secret"}\n')
        (cli_dir / "credential-user-scope.host").write_text("consumer\n")

        config = {"agy-review": {"env": {"LMER_HARNESS": "agy"}}}
        code, _, env_file = _run_main(
            tmp_path,
            ["agy-review", "--prompt", "p"],
            config=config,
            extra_env={"LMER_HARNESS": "claude"},
            stub="agy",
        )
        assert code == 0
        settings = json.loads((cli_dir / "settings.json").read_text())
        assert settings["colorScheme"] == "dark"
        assert settings["enableTerminalSandbox"] is False
        assert settings["allowNonWorkspaceAccess"] is True
        assert settings["toolPermission"] == "always-proceed"
        assert os.path.realpath(os.getcwd()) in settings["trustedWorkspaces"]
        assert stat.S_IMODE((cli_dir / "settings.json").stat().st_mode) == 0o600
        onboarding = json.loads((cli_dir / "cache" / "onboarding.json").read_text())
        assert onboarding == {
            "consumerOnboardingComplete": True,
            "enterpriseOnboardingComplete": True,
            "onboardingComplete": True,
            "extra": 1,
        }
        assert stat.S_IMODE((cli_dir / "cache" / "onboarding.json").stat().st_mode) == 0o600
        assert (cli_dir / "jetski_state.pbtxt").read_text() == "post_onboarding: true\n"
        oauth = cli_dir / "antigravity-oauth-token"
        assert oauth.read_text() == '{"token":"secret"}\n'
        assert stat.S_IMODE(oauth.stat().st_mode) == 0o600
        assert (tmp_path / ".config" / "antigravity" / "credential-user-scope").read_text() == "consumer\n"
        env_lines = env_file.read_text().splitlines()
        assert "AGY_CLI_DISABLE_AUTO_UPDATE=true" in env_lines
        assert "AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1" in env_lines

    def test_prepare_agy_config_creates_defaults_when_host_files_absent(self, tmp_path):
        spawn_harness.prepare_agy_config("codex", {"HOME": str(tmp_path)})
        cli_dir = tmp_path / ".gemini" / "antigravity-cli"
        onboarding = json.loads((cli_dir / "cache" / "onboarding.json").read_text())
        assert onboarding == {
            "consumerOnboardingComplete": True,
            "enterpriseOnboardingComplete": True,
            "onboardingComplete": True,
        }
        settings = json.loads((cli_dir / "settings.json").read_text())
        assert settings["colorScheme"] == "terminal"
        assert settings["enableTerminalSandbox"] is False
        assert settings["allowNonWorkspaceAccess"] is True
        assert settings["toolPermission"] == "always-proceed"
        assert os.path.realpath(os.getcwd()) in settings["trustedWorkspaces"]

    def test_prepare_agy_config_refreshes_persistent_config_seeds(self, tmp_path):
        cli_dir = tmp_path / ".gemini" / "antigravity-cli"
        cli_dir.mkdir(parents=True)
        ag_dir = tmp_path / ".config" / "antigravity"
        ag_dir.mkdir(parents=True)
        (ag_dir / "credential-user-scope").write_text("first-account\n")
        (ag_dir / "plugin-secrets.json").write_text('{"k":"old"}\n')
        (cli_dir / "credential-user-scope.host").write_text("second-account\n")
        (cli_dir / "plugin-secrets.host.json").write_text('{"k":"rotated"}\n')
        (cli_dir / "settings.host.json").write_text('{"from":"host"}\n')
        (cli_dir / "settings.json").write_text('{"from":"session"}\n')

        spawn_harness.prepare_agy_config("codex", {"HOME": str(tmp_path)})

        assert (ag_dir / "credential-user-scope").read_text() == "second-account\n"
        assert (ag_dir / "plugin-secrets.json").read_text() == '{"k":"rotated"}\n'
        assert stat.S_IMODE((ag_dir / "plugin-secrets.json").stat().st_mode) == 0o600
        assert not list(ag_dir.glob(".tmp.*"))
        # Per-container ~/.gemini seeds stay seed-once.
        settings = json.loads((cli_dir / "settings.json").read_text())
        assert settings["from"] == "session"

    def test_prepare_agy_config_noop_when_parent_is_agy(self, tmp_path):
        cli_dir = tmp_path / ".gemini" / "antigravity-cli"
        cli_dir.mkdir(parents=True)
        (cli_dir / "settings.host.json").write_text('{"from":"host"}\n')
        spawn_harness.prepare_agy_config("agy", {"HOME": str(tmp_path)})
        assert not (cli_dir / "settings.json").exists()

    def test_child_stdin_is_devnull(self, tmp_path, monkeypatch):
        real_popen = spawn_harness.subprocess.Popen
        popen_kwargs = {}

        def record_popen(*args, **kwargs):
            popen_kwargs.update(kwargs)
            return real_popen(*args, **kwargs)

        monkeypatch.setattr(spawn_harness.subprocess, "Popen", record_popen)
        code, _, _ = _run_main(
            tmp_path, ["sol-review", "--prompt", "p"], stub="codex"
        )

        assert code == 0
        assert "stdin" in popen_kwargs
        assert popen_kwargs["stdin"] == subprocess.DEVNULL

    def test_child_fd_zero_is_devnull_when_parent_stdin_is_an_open_pipe(
        self, tmp_path
    ):
        stdin_target_file = tmp_path / "child-stdin-target.txt"
        original_stdin = os.dup(0)
        read_fd, write_fd = os.pipe()
        try:
            os.dup2(read_fd, 0)
            os.close(read_fd)
            read_fd = None
            assert os.readlink("/proc/self/fd/0").startswith("pipe:[")

            code, _, _ = _run_main(
                tmp_path,
                ["sol-review", "--prompt", "p"],
                stub="codex",
                stdin_target_file=stdin_target_file,
            )
        finally:
            os.dup2(original_stdin, 0)
            os.close(original_stdin)
            os.close(write_fd)
            if read_fd is not None:
                os.close(read_fd)

        assert code == 0
        assert stdin_target_file.read_text().strip() == "/dev/null"

    def test_env_flag_overrides_preset_env(self, tmp_path):
        code, _, env_file = _run_main(
            tmp_path,
            ["opus-review", "--prompt", "p", "--env", "LMER_REVIEW_ON_MR=0"],
        )
        assert code == 0
        assert "LMER_REVIEW_ON_MR=0" in env_file.read_text().splitlines()

    def test_output_captures_child_stdout(self, tmp_path, capsys):
        out = tmp_path / "result.md"
        code, _, _ = _run_main(
            tmp_path, ["opus-review", "--prompt", "p", "--output", str(out)]
        )
        assert code == 0
        assert out.read_text() == "claude stdout\n"
        assert "claude stdout" not in capsys.readouterr().out

    def test_prompt_file(self, tmp_path):
        prompt = tmp_path / "prompt.md"
        prompt.write_text("from a file")
        code, argv_file, _ = _run_main(
            tmp_path, ["opus-review", "--prompt-file", str(prompt)]
        )
        assert code == 0
        assert argv_file.read_text().splitlines()[-1] == "from a file"

    def test_child_exit_code_mirrored(self, tmp_path):
        code, _, _ = _run_main(
            tmp_path, ["opus-review", "--prompt", "p"], exit_code=3
        )
        assert code == 3

    def test_timeout_kills_child_and_exits_124(self, tmp_path, capsys):
        code, _, _ = _run_main(
            tmp_path,
            ["opus-review", "--prompt", "p", "--timeout", "0.2"],
            sleep=30,
        )
        assert code == spawn_harness.TIMEOUT_EXIT_CODE == 124
        assert "timed out" in capsys.readouterr().err

    def test_model_hint_beats_parent_harness_end_to_end(self, tmp_path):
        # Realistic container env: the parent session's LMER_HARNESS is set
        # (say codex); a model-only preset must still run claude.
        code, argv_file, env_file = _run_main(
            tmp_path,
            ["opus-review", "--prompt", "p"],
            extra_env={"LMER_HARNESS": "codex"},
        )
        assert code == 0
        assert argv_file.read_text().splitlines()[0] == "-p"
        assert "LMER_HARNESS=claude" in env_file.read_text().splitlines()

    def test_foreign_parent_model_not_passed_to_cross_harness_child(self, tmp_path):
        # Harness-only preset from a claude session running fable: the codex
        # child must get neither `--model fable` (it would die at spawn) nor
        # the inherited LMER_LLM_NAME in its environment.
        config = {"codex-agent": {"env": {"LMER_HARNESS": "codex"}}}
        code, argv_file, env_file = _run_main(
            tmp_path,
            ["codex-agent", "--prompt", "p"],
            config=config,
            extra_env={"LMER_HARNESS": "claude", "LMER_LLM_NAME": "fable"},
            stub="codex",
        )
        assert code == 0
        argv = argv_file.read_text().splitlines()
        assert "--model" not in argv
        assert "fable" not in argv
        env_lines = env_file.read_text().splitlines()
        assert not any(line.startswith("LMER_LLM_NAME=") for line in env_lines)

    def test_unwritable_output_exits_2(self, tmp_path, capsys):
        code, _, _ = _run_main(
            tmp_path,
            [
                "opus-review",
                "--prompt",
                "p",
                "--output",
                str(tmp_path / "no-such-dir" / "out.md"),
            ],
        )
        assert code == 2
        assert "Cannot write --output" in capsys.readouterr().err

    def test_missing_harness_binary_exits_2(self, tmp_path, capsys):
        # Stub only claude on PATH; the sol-review agent needs codex.
        code, _, _ = _run_main(tmp_path, ["sol-review", "--prompt", "p"])
        assert code == 2
        assert "Cannot run 'codex'" in capsys.readouterr().err

    def test_signal_killed_child_maps_to_128_plus_n(self, tmp_path):
        code, _, _ = _run_main(
            tmp_path, ["opus-review", "--prompt", "p"], self_kill="TERM"
        )
        assert code == 128 + 15

    def test_failed_child_writes_footer_with_stderr_tail(self, tmp_path):
        # A dead child's output file must explain itself — the error lives
        # in the child's stderr, which the caller's shell may never surface.
        out = tmp_path / "result.md"
        code, _, _ = _run_main(
            tmp_path,
            ["opus-review", "--prompt", "p", "--output", str(out)],
            exit_code=3,
            stderr_text="No API key found for acme-coding",
        )
        assert code == 3
        content = out.read_text()
        assert "[spawn-harness] child FAILED: exit code 3" in content
        assert "No API key found for acme-coding" in content

    def test_successful_child_gets_no_footer(self, tmp_path):
        out = tmp_path / "result.md"
        code, _, _ = _run_main(
            tmp_path,
            ["opus-review", "--prompt", "p", "--output", str(out)],
            stderr_text="benign diagnostics",
        )
        assert code == 0
        assert out.read_text() == "claude stdout\n"

    def test_timed_out_child_writes_footer(self, tmp_path):
        out = tmp_path / "result.md"
        code, _, _ = _run_main(
            tmp_path,
            ["opus-review", "--prompt", "p", "--output", str(out), "--timeout", "0.2"],
            sleep=30,
        )
        assert code == 124
        assert "[spawn-harness] child FAILED: timed out after 0.2s" in out.read_text()

    def test_child_stderr_passes_through(self, tmp_path, capsys):
        code, _, _ = _run_main(
            tmp_path,
            ["opus-review", "--prompt", "p"],
            stderr_text="live diagnostics",
        )
        assert code == 0
        assert "live diagnostics" in capsys.readouterr().err

    def test_heartbeat_ticks_while_child_runs(self, tmp_path, capsys):
        code, _, _ = _run_main(
            tmp_path,
            ["opus-review", "--prompt", "p", "--heartbeat", "0.2"],
            sleep=1,
        )
        assert code == 0
        assert "still running" in capsys.readouterr().err

    def test_heartbeat_zero_disables_ticks(self, tmp_path, capsys):
        code, _, _ = _run_main(
            tmp_path,
            ["opus-review", "--prompt", "p", "--heartbeat", "0"],
            sleep=0.5,
        )
        assert code == 0
        assert "still running" not in capsys.readouterr().err

    def test_preset_prompt_prepended_to_supplied_prompt(self, tmp_path):
        code, argv_file, _ = _run_main(
            tmp_path, ["second-pass", "--prompt", "review the diff"]
        )
        assert code == 0
        # The stub records one argv element per line; the multi-line prompt
        # is the tail of the file.
        recorded = argv_file.read_text()
        assert recorded.endswith("Second pass framing.\n\nreview the diff\n")

    def test_preset_prompt_alone_suffices(self, tmp_path):
        code, argv_file, _ = _run_main(tmp_path, ["second-pass"])
        assert code == 0
        assert argv_file.read_text().endswith("Second pass framing.\n")

    def test_unknown_effort_warns_and_omits_flag(self, tmp_path, capsys):
        config = {"weird": {"env": {"LMER_REASONING_EFFORT": "turbo"}}}
        code, argv_file, _ = _run_main(
            tmp_path, ["weird", "--prompt", "p"], config=config
        )
        assert code == 0
        assert "--effort" not in argv_file.read_text().splitlines()
        assert "turbo" in capsys.readouterr().err


class TestClassifyDegenerateOutput:
    """The pure detection half (issue #139) — byte-level signals only."""

    @pytest.mark.parametrize(
        "content, expected_fragment",
        [
            ("", "empty"),
            ("   \n\n\t\n", "whitespace only"),
            ("ok\n", "below the"),
            ("done.\n", "below the"),
            ("n/a\n", "below the"),
        ],
    )
    def test_degenerate_shapes_are_named(self, content, expected_fragment):
        reason = spawn_harness.classify_degenerate_output(content)
        assert reason is not None
        assert expected_fragment in reason

    @pytest.mark.parametrize(
        "content",
        [
            # The floor exists to catch stubs, not terse answers: this is the
            # canonical short-but-real review result and must survive.
            "no findings\n",
            "No findings.\n",
            "LGTM — nothing blocking.\n",
        ],
    )
    def test_usable_output_is_not_flagged(self, content):
        assert spawn_harness.classify_degenerate_output(content) is None

    @pytest.mark.parametrize(
        "content",
        [
            # The #137 shape itself. Detecting it means deciding that prose is
            # an incomplete answer, and nothing distinguishes these from a
            # terse real answer without guessing at phrasing — a child can halt
            # for any number of reasons, worded any number of ways. Left to
            # #153 (harness result envelope) and #138 (hook-side session
            # signal); asserted here so re-adding a prose heuristic is a
            # deliberate act with a failing test, not a quiet drift back.
            "I found a problem in auth.py.\n\nShall I proceed with this fix? (yes/no)\n",
            "Analysis complete.\n\nDo you want me to apply the patch?\n",
            "Report body.\n\n**Shall I proceed?**\n",
            "Which of these should I prioritize?\n",
            "Ready to deploy? (y/n)\n",
            # ...and the terse real answers those heuristics collided with.
            "Looks fine. Should we also check the retry path?\n",
            "The remaining puzzle: why does the cache miss on retry?\n",
            "Given the trade-offs above, should we proceed?\n",
        ],
    )
    def test_prose_is_never_judged(self, content):
        assert len(content.strip()) > spawn_harness.DEGENERATE_MIN_CHARS
        assert spawn_harness.classify_degenerate_output(content) is None

    def test_floor_spares_the_canonical_terse_answer(self):
        # Guards the floor against being raised past the answer the issue
        # names explicitly: "no findings" is 11 characters.
        assert len("no findings") > spawn_harness.DEGENERATE_MIN_CHARS


class TestDegenerateOutputEndToEnd:
    """A child exiting 0 with nothing usable must not pass as success."""

    def test_empty_output_warns_and_footers_without_changing_exit_code(
        self, tmp_path, capsys
    ):
        out = tmp_path / "result.md"
        code, _, _ = _run_main(
            tmp_path,
            ["opus-review", "--prompt", "p", "--output", str(out)],
            stdout_text="",
        )
        # Warn only — the child genuinely exited 0 and a fan-out that treated a
        # terse answer as a hard failure would be worse than the bug.
        assert code == 0
        err = capsys.readouterr().err
        assert "opus-review" in err
        assert "no usable output" in err
        assert str(out) in err
        content = out.read_text()
        assert "[spawn-harness] child produced NO USABLE OUTPUT" in content
        assert "empty" in content
        # Distinguishable from a dead child: the orchestrator scans for the
        # FAILED marker to tell "agent died" from "agent returned nothing".
        assert "child FAILED" not in content

    def test_whitespace_only_output_is_flagged(self, tmp_path, capsys):
        out = tmp_path / "result.md"
        code, _, _ = _run_main(
            tmp_path,
            ["opus-review", "--prompt", "p", "--output", str(out)],
            stdout_text="   \n\n\t\n",
        )
        assert code == 0
        assert "whitespace only" in capsys.readouterr().err
        assert "NO USABLE OUTPUT" in out.read_text()

    def test_terse_but_valid_output_is_left_alone(self, tmp_path, capsys):
        out = tmp_path / "result.md"
        code, _, _ = _run_main(
            tmp_path,
            ["opus-review", "--prompt", "p", "--output", str(out)],
            stdout_text="no findings\n",
        )
        assert code == 0
        assert "NO USABLE OUTPUT" not in capsys.readouterr().err
        # Untouched: no footer, no reformatting of the agent's own answer.
        assert out.read_text() == "no findings\n"

    def test_halt_shaped_output_is_left_alone(self, tmp_path, capsys):
        # #137's exact output, end to end: content above the floor is the
        # child's business, so nothing warns and nothing is appended. The
        # feature no longer claims to catch this — see #153 / #138.
        halted = "Found one issue in auth.py.\n\nShall I proceed with this fix? (yes/no)\n"
        out = tmp_path / "result.md"
        code, _, _ = _run_main(
            tmp_path,
            ["opus-review", "--prompt", "p", "--output", str(out)],
            stdout_text=halted,
        )
        assert code == 0
        err = capsys.readouterr().err
        assert "NO USABLE OUTPUT" not in err
        assert "approval question" not in err
        assert out.read_text() == halted

    def test_failed_child_keeps_only_the_failure_footer(self, tmp_path, capsys):
        # A dead child with an empty output file is a failure, not a
        # degenerate success — one marker, not both.
        out = tmp_path / "result.md"
        code, _, _ = _run_main(
            tmp_path,
            ["opus-review", "--prompt", "p", "--output", str(out)],
            exit_code=3,
            stdout_text="",
        )
        assert code == 3
        content = out.read_text()
        assert "[spawn-harness] child FAILED: exit code 3" in content
        assert "NO USABLE OUTPUT" not in content
        assert "no usable output" not in capsys.readouterr().err

    @pytest.mark.parametrize(
        "stdout_text, expected_fragment",
        [
            ("", "stdout is empty"),
            ("   \n\n\t\n", "stdout is whitespace only"),
            ("ok\n", "below the"),
        ],
    )
    def test_without_output_the_stream_is_checked_too(
        self, tmp_path, capsys, stdout_text, expected_fragment
    ):
        """Issue #152: the skip used to be silent."""
        code, _, _ = _run_main(
            tmp_path, ["opus-review", "--prompt", "p"], stdout_text=stdout_text
        )
        assert code == 0
        err = capsys.readouterr().err
        assert "no usable output" in err
        assert expected_fragment in err
        # Nothing to append a footer to, and the warning says which case it is.
        assert "no file to mark" in err

    def test_an_uncaptured_real_answer_is_not_warned_about(self, tmp_path, capsys):
        """Why this is a tee and not a notice on every uncaptured run."""
        code, _, _ = _run_main(
            tmp_path, ["opus-review", "--prompt", "p"], stdout_text="no findings\n"
        )
        assert code == 0
        assert "no usable output" not in capsys.readouterr().err

    def test_an_uncaptured_failure_is_not_also_called_degenerate(
        self, tmp_path, capsys
    ):
        """A non-zero exit already announced itself."""
        code, _, _ = _run_main(
            tmp_path, ["opus-review", "--prompt", "p"], exit_code=3, stdout_text=""
        )
        assert code == 3
        assert "no usable output" not in capsys.readouterr().err

    def test_the_tee_forwards_the_child_bytes_unchanged(self, tmp_path, capfd):
        """capfd, not capsys: the bytes that reach fd 1, through the real
        `sys.stdout.buffer` write. Multi-byte and no trailing newline, because
        both are ways a pass-through rewrites an answer."""
        answer = "reviewed — ✅ no findings, naïve as that sounds"
        code, _, _ = _run_main(
            tmp_path, ["opus-review", "--prompt", "p"], stdout_text=answer
        )
        assert code == 0
        captured = capfd.readouterr()
        assert answer in captured.out
        assert "no usable output" not in captured.err

    def test_unreadable_output_does_not_accuse_the_agent(self, tmp_path, capsys):
        missing = tmp_path / "vanished.md"
        assert spawn_harness.warn_degenerate_output("opus-review", str(missing)) is None
        err = capsys.readouterr().err
        assert "cannot re-read --output" in err
        assert "no usable output" not in err

    def test_footer_append_failure_warns_and_still_reports_the_reason(
        self, tmp_path, capsys, monkeypatch
    ):
        # The sibling of test_unreadable_output_...: if appending the footer
        # raised, the exception would escape run_child after the child already
        # exited 0 and change the mirrored exit code — the one contract this
        # feature promises to leave alone.
        out = tmp_path / "result.md"
        out.write_text("")
        real_open = builtins.open

        def refuse_appends(path, mode="r", *args, **kwargs):
            if "a" in mode:
                raise OSError("read-only file system")
            return real_open(path, mode, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", refuse_appends)
        reason = spawn_harness.warn_degenerate_output("opus-review", str(out))
        assert reason is not None
        err = capsys.readouterr().err
        assert "no usable output" in err
        assert "cannot append the no-usable-output footer" in err


class _UnwritableOutput:
    """An output handle that fails the way a full filesystem does.

    ``fileno`` stays real — the child's stdout is redirected to the fd, so the
    subprocess must still receive a genuine file — while *our* footer writes
    (``fail_writes``) or the final ``close`` (``fail_close``) raise. That is
    what ``run_child`` sees on a full or read-only filesystem, without a
    ``chmod`` a root-run suite would ignore.
    """

    def __init__(self, handle, fail_writes=True, fail_close=False):
        self._handle = handle
        self._fail_writes = fail_writes
        self._fail_close = fail_close

    def fileno(self):
        return self._handle.fileno()

    def write(self, *args):
        if self._fail_writes:
            raise OSError("No space left on device")
        return self._handle.write(*args)

    def writelines(self, *args):
        if self._fail_writes:
            raise OSError("No space left on device")
        return self._handle.writelines(*args)

    def flush(self):
        if self._fail_writes:
            raise OSError("No space left on device")
        return self._handle.flush()

    def close(self):
        self._handle.close()
        if self._fail_close:
            raise OSError("No space left on device")


def _unwritable_output(monkeypatch, output, **kwargs):
    """Hand run_child an output handle that cannot be written (or closed)."""
    real_open = builtins.open

    def wrap(path, mode="r", *args, **more):
        handle = real_open(path, mode, *args, **more)
        if str(path) == str(output) and "w" in mode:
            return _UnwritableOutput(handle, **kwargs)
        return handle

    monkeypatch.setattr(builtins, "open", wrap)


class TestFooterWriteFailuresKeepTheExitCode:
    """The mirrored exit code is the one contract spawn-harness promises its
    callers, and a fan-out caller needs it most on the paths where the child
    died. Our own inability to append a footer must therefore warn and get out
    of the way, never replace the code with a traceback (issue #151)."""

    def test_failed_child_keeps_its_own_code(self, tmp_path, capsys, monkeypatch):
        out = tmp_path / "result.md"
        _unwritable_output(monkeypatch, out)
        code, _, _ = _run_main(
            tmp_path,
            ["opus-review", "--prompt", "p", "--output", str(out)],
            exit_code=3,
            stderr_text="No API key found for acme-coding",
        )
        assert code == 3
        assert "cannot append the failure footer" in capsys.readouterr().err

    def test_timed_out_child_still_reports_124(self, tmp_path, capsys, monkeypatch):
        out = tmp_path / "result.md"
        _unwritable_output(monkeypatch, out)
        code, _, _ = _run_main(
            tmp_path,
            ["opus-review", "--prompt", "p", "--output", str(out), "--timeout", "0.2"],
            sleep=30,
        )
        assert code == spawn_harness.TIMEOUT_EXIT_CODE
        assert "cannot append the failure footer" in capsys.readouterr().err

    def test_interrupt_still_maps_to_128_plus_sigint(
        self, tmp_path, capsys, monkeypatch
    ):
        # The guard here wraps only the footer write: the KeyboardInterrupt
        # still has to unwind into SystemExit(128 + SIGINT), so a swallowed
        # interrupt would show up as a 0/3 exit instead of 130.
        out = tmp_path / "result.md"
        _unwritable_output(monkeypatch, out)
        real_wait = subprocess.Popen.wait
        interrupted = []

        def interrupt_first_wait(self, timeout=None):
            if not interrupted:
                interrupted.append(True)
                raise KeyboardInterrupt
            return real_wait(self, timeout=timeout)

        monkeypatch.setattr(subprocess.Popen, "wait", interrupt_first_wait)
        code, _, _ = _run_main(
            tmp_path,
            ["opus-review", "--prompt", "p", "--output", str(out)],
            sleep=30,
        )
        assert code == 128 + signal.SIGINT
        err = capsys.readouterr().err
        assert "interrupted — child killed" in err
        assert "cannot append the failure footer" in err

    def test_close_failure_after_a_footer_keeps_the_childs_code(
        self, tmp_path, capsys, monkeypatch
    ):
        # A buffered handle can hold a doomed write until close() drains it, so
        # the close is guarded too — otherwise the same ENOSPC clobbers the
        # exit code one line past the footer guard.
        out = tmp_path / "result.md"
        _unwritable_output(monkeypatch, out, fail_writes=False, fail_close=True)
        code, _, _ = _run_main(
            tmp_path,
            ["opus-review", "--prompt", "p", "--output", str(out)],
            exit_code=3,
        )
        assert code == 3
        assert "cannot close --output" in capsys.readouterr().err
        # The footer itself wrote fine — only the close failed.
        assert "[spawn-harness] child FAILED: exit code 3" in out.read_text()

    def test_close_failure_on_the_success_path_keeps_zero(
        self, tmp_path, capsys, monkeypatch
    ):
        out = tmp_path / "result.md"
        _unwritable_output(monkeypatch, out, fail_writes=False, fail_close=True)
        code, _, _ = _run_main(
            tmp_path, ["opus-review", "--prompt", "p", "--output", str(out)]
        )
        assert code == 0
        err = capsys.readouterr().err
        assert "cannot close --output" in err
        assert "no usable output" not in err


def _write_container_environ(path: Path, **env: str) -> None:
    path.write_bytes(
        b"\0".join(f"{key}={value}".encode() for key, value in env.items()) + b"\0"
    )


class TestCredentialEnvRestore:
    """A claude shell strips CLAUDE_CODE_OAUTH_TOKEN, so the child takes it from
    the container's initial environment (issue #588)."""

    def _container_has_token(self, tmp_path, monkeypatch):
        environ = tmp_path / "container-environ"
        _write_container_environ(
            environ, PATH="/usr/bin", CLAUDE_CODE_OAUTH_TOKEN=FAKE_OAUTH_TOKEN
        )
        monkeypatch.setattr(spawn_harness, "CONTAINER_ENVIRON", environ)

    def test_claude_declares_only_the_oauth_token(self):
        assert HARNESSES["claude"].credential_env == ("CLAUDE_CODE_OAUTH_TOKEN",)
        assert HARNESSES["codex"].credential_env == ()
        assert HARNESSES["pi"].credential_env == ()

    def test_stripped_shell_token_reaches_the_child_by_env_only(
        self, tmp_path, monkeypatch, capsys
    ):
        self._container_has_token(tmp_path, monkeypatch)
        monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
        code, argv_file, env_file = _run_main(
            tmp_path, ["opus-review", "--prompt", "p"]
        )
        assert code == 0
        assert (
            f"CLAUDE_CODE_OAUTH_TOKEN={FAKE_OAUTH_TOKEN}"
            in env_file.read_text().splitlines()
        )
        assert FAKE_OAUTH_TOKEN not in argv_file.read_text()
        captured = capsys.readouterr()
        assert "CLAUDE_CODE_OAUTH_TOKEN taken from the container environment" in captured.err
        assert FAKE_OAUTH_TOKEN not in captured.err + captured.out

    def test_shell_and_spawn_values_win(self, tmp_path, monkeypatch):
        self._container_has_token(tmp_path, monkeypatch)
        _, _, env_file = _run_main(
            tmp_path,
            ["opus-review", "--prompt", "p"],
            extra_env={"CLAUDE_CODE_OAUTH_TOKEN": "from-shell"},
        )
        assert "CLAUDE_CODE_OAUTH_TOKEN=from-shell" in env_file.read_text().splitlines()
        _, _, env_file = _run_main(
            tmp_path,
            ["opus-review", "--prompt", "p", "--env", "CLAUDE_CODE_OAUTH_TOKEN=from-env"],
        )
        assert "CLAUDE_CODE_OAUTH_TOKEN=from-env" in env_file.read_text().splitlines()
        config = {"preset-token": {"env": {"CLAUDE_CODE_OAUTH_TOKEN": "from-preset"}}}
        _, _, env_file = _run_main(
            tmp_path, ["preset-token", "--prompt", "p"], config=config
        )
        assert "CLAUDE_CODE_OAUTH_TOKEN=from-preset" in env_file.read_text().splitlines()

    def test_an_empty_shell_value_counts_as_stripped(self, tmp_path, monkeypatch):
        self._container_has_token(tmp_path, monkeypatch)
        _, _, env_file = _run_main(
            tmp_path,
            ["opus-review", "--prompt", "p"],
            extra_env={"CLAUDE_CODE_OAUTH_TOKEN": ""},
        )
        assert (
            f"CLAUDE_CODE_OAUTH_TOKEN={FAKE_OAUTH_TOKEN}"
            in env_file.read_text().splitlines()
        )

    def test_an_explicit_overlay_blank_stays_blank(self, tmp_path, monkeypatch):
        self._container_has_token(tmp_path, monkeypatch)
        monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
        _, _, env_file = _run_main(
            tmp_path, ["opus-review", "--prompt", "p", "--env", "CLAUDE_CODE_OAUTH_TOKEN="]
        )
        assert "CLAUDE_CODE_OAUTH_TOKEN=" in env_file.read_text().splitlines()
        config = {"blank-token": {"env": {"CLAUDE_CODE_OAUTH_TOKEN": ""}}}
        _, _, env_file = _run_main(
            tmp_path, ["blank-token", "--prompt", "p"], config=config
        )
        assert "CLAUDE_CODE_OAUTH_TOKEN=" in env_file.read_text().splitlines()

    def test_cross_harness_child_never_gets_the_token(self, tmp_path, monkeypatch):
        self._container_has_token(tmp_path, monkeypatch)
        monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
        _, _, env_file = _run_main(
            tmp_path, ["sol-review", "--prompt", "p"], stub="codex"
        )
        assert FAKE_OAUTH_TOKEN not in env_file.read_text()

    def test_unreadable_source_warns_and_leaves_the_child_on_its_old_auth(
        self, tmp_path, monkeypatch, capsys
    ):
        monkeypatch.setattr(spawn_harness, "CONTAINER_ENVIRON", tmp_path)  # a directory
        monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
        code, _, env_file = _run_main(tmp_path, ["opus-review", "--prompt", "p"])
        assert code == 0
        assert "CLAUDE_CODE_OAUTH_TOKEN not restored" in capsys.readouterr().err
        assert not any(
            line.startswith("CLAUDE_CODE_OAUTH_TOKEN=")
            for line in env_file.read_text().splitlines()
        )


class TestMainValidation:
    def _main(self, args, environ):
        with pytest.MonkeyPatch.context() as mp:
            for key in list(spawn_harness.os.environ):
                if key.startswith("LMER_"):
                    mp.delenv(key, raising=False)
            for key, value in environ.items():
                mp.setenv(key, value)
            with pytest.raises(SystemExit) as exc:
                spawn_harness.main(args)
        return exc.value.code

    def test_missing_agent_name_exits_2(self):
        assert self._main([], _config_env()) == 2

    def test_missing_prompt_exits_2(self):
        assert self._main(["opus-review"], _config_env()) == 2

    def test_empty_prompt_exits_2(self):
        assert self._main(["opus-review", "--prompt", "  "], _config_env()) == 2

    def test_unreadable_prompt_file_exits_2(self, tmp_path):
        missing = tmp_path / "nope.md"
        code = self._main(
            ["opus-review", "--prompt-file", str(missing)], _config_env()
        )
        assert code == 2

    def test_list_prints_agents_with_harness_summary(self, capsys):
        assert self._main(["--list"], _config_env()) == 0
        out = capsys.readouterr().out
        assert "opus-review" in out and "harness=claude" in out and "model=opus" in out
        assert "sol-review" in out and "harness=codex" in out

    def test_list_without_config_is_friendly(self, capsys):
        assert self._main(["--list"], {}) == 0
        assert "No agents configured" in capsys.readouterr().out


class TestPidFileHandshake:
    """The handshake the SIGTERM test depends on (issue #142)."""

    def test_an_existing_but_empty_file_is_not_a_pid_yet(self, tmp_path):
        pid_file = tmp_path / "child.pid"
        pid_file.touch()  # the window `>` opens
        writer = subprocess.Popen(
            ["bash", "-c", f'sleep 0.4; echo 4321 > "{pid_file}"'])
        try:
            assert _wait_for_pid_file(pid_file, timeout=15) == 4321
        finally:
            writer.wait(timeout=15)

    def test_nothing_recorded_fails_naming_the_file(self, tmp_path):
        pid_file = tmp_path / "child.pid"
        pid_file.write_text("   ")
        with pytest.raises(AssertionError, match="never recorded its pid"):
            _wait_for_pid_file(pid_file, timeout=0.2)


class TestInterruptKillsChild:
    """SIGTERM/SIGINT on spawn-harness must not orphan the detached child
    process group: start_new_session detaches it from terminal signal
    delivery, so a cancelled fan-out has to kill the group itself."""

    def test_sigterm_kills_child_process_group(self, tmp_path):
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        pid_file = tmp_path / "child.pid"
        stub = fake_bin / "claude"
        stub.write_text(f'#!/bin/bash\necho $$ > "{pid_file}"\nsleep 30\n')
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)

        wrapper = subprocess.Popen(
            [str(BIN_WRAPPER), "opus-review", "--prompt", "p"],
            env={
                "PATH": f"{fake_bin}:/usr/bin:/bin",
                "HOME": str(tmp_path),
                "LMER_PYTHON": sys.executable,
                "CLAUDE_CODE_OAUTH_TOKEN": FAKE_OAUTH_TOKEN,
                **_config_env(),
            },
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            child_pid = _wait_for_pid_file(pid_file)

            wrapper.send_signal(signal.SIGTERM)
            _, stderr = wrapper.communicate(timeout=15)
            assert wrapper.returncode == 128 + signal.SIGTERM
            assert "interrupted — child killed" in stderr

            # The whole child process group must be gone (SIGKILL is
            # asynchronous — poll briefly before judging).
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    os.kill(child_pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            with pytest.raises(ProcessLookupError):
                os.kill(child_pid, 0)
        finally:
            if wrapper.poll() is None:
                wrapper.kill()
                wrapper.wait()


class TestBinWrapper:
    def test_wrapper_is_executable(self):
        assert BIN_WRAPPER.stat().st_mode & stat.S_IEXEC

    def test_wrapper_runs_module(self, tmp_path):
        result = subprocess.run(
            [str(BIN_WRAPPER), "--list"],
            capture_output=True,
            text=True,
            env={
                "PATH": "/usr/bin:/bin",
                "HOME": str(tmp_path),
                "LMER_PYTHON": sys.executable,
                **_config_env(),
            },
        )
        assert result.returncode == 0
        assert "opus-review" in result.stdout


class TestNestedFanout:
    """A fan-out child cannot run children of its own."""

    def test_the_marker_refuses_even_with_agents_configured(self, tmp_path, capsys):
        code, argv_file, _ = _run_main(
            tmp_path, ["opus-review", "--prompt", "p"], extra_env={"LMER_FANOUT_CHILD": "1"},
        )
        assert code == 2
        err = capsys.readouterr().err
        assert "nested fan-out is disabled" in err and "LMER_FANOUT_CHILD is set" in err
        assert "No agents configured" not in err
        assert not argv_file.exists(), "a child ran"

    def test_a_falsy_marker_alone_does_not_refuse(self, tmp_path):
        code, argv_file, _ = _run_main(
            tmp_path, ["opus-review", "--prompt", "p"], extra_env={"LMER_FANOUT_CHILD": "0"},
        )
        assert code == 0 and argv_file.exists()

    def test_a_child_that_clears_the_marker_is_refused_by_its_ancestry(self, tmp_path):
        # The real door: the wrapper runs a stub child, which unsets the
        # marker, re-adds a config and runs the wrapper again.
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        inner = tmp_path / "inner.txt"
        stub = fake_bin / "claude"
        config = shlex.quote(json.dumps(CONFIG))
        stub.write_text(
            "#!/bin/bash\n"
            f"env -u LMER_FANOUT_CHILD LMER_SPAWN_AGENTS_CONFIG={config} "
            f"{shlex.quote(str(BIN_WRAPPER))} opus-review --prompt q "
            f"> /dev/null 2> {shlex.quote(str(inner))}\n"
            f'echo "inner exit $?" >> {shlex.quote(str(inner))}\n'
            "echo outer answer, long enough\n"
        )
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
        result = subprocess.run(
            [str(BIN_WRAPPER), "opus-review", "--prompt", "p"],
            capture_output=True, text=True, timeout=120,
            env={
                "PATH": f"{fake_bin}:/usr/bin:/bin", "HOME": str(tmp_path),
                "LMER_PYTHON": sys.executable, "CLAUDE_CODE_OAUTH_TOKEN": FAKE_OAUTH_TOKEN,
                **_config_env(),
            },
        )
        assert result.returncode == 0, result.stderr
        text = inner.read_text()
        assert "inner exit 2" in text, text
        assert "nested fan-out is disabled" in text, text
        assert "above it was started with LMER_FANOUT_CHILD set" in text, text
        assert "No agents configured" not in text

    @pytest.mark.parametrize("launch", [
        # A shell whose command text names spawn-harness and its module, as an
        # orchestrator's Bash tool call does.
        lambda wrapper: ["bash", "-c", f"{wrapper} opus-review --prompt p  "
                         "# python3 -m lmer_cli.container.spawn_harness; spawn-harness"],
        # A wrapper that forks spawn-harness as its first argument.
        lambda wrapper: ["bash", "-c", f"echo opus-review | xargs -I@ {wrapper} @ --prompt p"],
    ], ids=["shell-text-names-the-module", "forking-wrapper"])
    def test_a_first_level_launch_is_never_refused(self, tmp_path, launch):
        # The real door, from a top-level session: no ancestor carries the
        # marker, however the commands above spawn-harness are phrased.
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        stub = fake_bin / "claude"
        stub.write_text("#!/bin/bash\necho first-level answer, long enough\n")
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
        env = {
            "PATH": f"{fake_bin}:/usr/bin:/bin", "HOME": str(tmp_path),
            "LMER_PYTHON": sys.executable, "CLAUDE_CODE_OAUTH_TOKEN": FAKE_OAUTH_TOKEN,
            **_config_env(),
        }
        result = subprocess.run(launch(shlex.quote(str(BIN_WRAPPER))), capture_output=True,
                                text=True, timeout=120, env=env)
        assert "nested fan-out is disabled" not in result.stderr, result.stderr
        assert result.returncode == 0, result.stderr
        assert "first-level answer" in result.stdout

    def test_outside_a_child_there_is_no_fanout_child_ancestor(self):
        assert REAL_FANOUT_CHILD_ANCESTOR() is None

    @staticmethod
    def _tree(marker):
        """A marked (or unmarked) process whose own child clears the marker,
        and that grandchild's pid."""
        env = {"PATH": "/usr/bin:/bin"}
        if marker is not None:
            env["LMER_FANOUT_CHILD"] = marker
        process = subprocess.Popen(
            # The grandchild prints its pid only once it runs without the marker.
            ["bash", "-c", "env -u LMER_FANOUT_CHILD bash -c 'echo $$; exec sleep 30' & wait"],
            env=env, stdout=subprocess.PIPE, text=True,
        )
        return process, int(process.stdout.readline())

    @pytest.mark.parametrize("marker, marked", [("1", True), ("true", True), ("0", False), (None, False)])
    def test_the_walk_finds_the_ancestor_started_with_the_marker(self, marker, marked):
        process, grandchild = self._tree(marker)
        try:
            found = REAL_FANOUT_CHILD_ANCESTOR(grandchild)
            assert found == (process.pid if marked else None)
        finally:
            os.kill(grandchild, signal.SIGKILL)
            process.wait(timeout=15)

    def test_an_ancestor_environment_this_process_cannot_read_counts_as_unmarked(self, monkeypatch):
        """Another user's process, or one that set PR_SET_DUMPABLE to 0, denies
        its ``/proc/<pid>/environ``; the walk passes it rather than failing."""
        process, grandchild = self._tree("1")
        unreadable = f"/proc/{process.pid}/environ"
        read_bytes = Path.read_bytes

        def denied(path):
            if str(path) == unreadable:
                raise PermissionError(13, "Permission denied", unreadable)
            return read_bytes(path)

        monkeypatch.setattr(Path, "read_bytes", denied)
        try:
            assert REAL_FANOUT_CHILD_ANCESTOR(grandchild) is None
        finally:
            os.kill(grandchild, signal.SIGKILL)
            process.wait(timeout=15)


class TestStdoutTally:
    """The streaming half of the classifier's inputs (issue #152): same answer,
    same verdict, captured or streamed."""

    @staticmethod
    def _tally(chunks):
        tally = spawn_harness._StdoutTally()
        for chunk in chunks:
            tally.feed(chunk)
        tally.finish()
        return tally

    @pytest.mark.parametrize(
        "content",
        [
            "",
            "   \n\n\t\n",
            "ok\n",
            "n/a",
            "no findings\n",
            "a         b\n",
            "  padded answer that is long enough  \n",
        ],
    )
    def test_counts_match_the_file_path(self, content):
        tally = self._tally([content.encode()])
        assert tally.total == len(content)
        assert tally.stripped == len(content.strip())
        assert spawn_harness.classify_degenerate_counts(
            tally.total, tally.stripped
        ) == spawn_harness.classify_degenerate_output(content)

    def test_interior_whitespace_counts_as_the_file_counts_it(self):
        """`a         b` is 11 stripped characters — a real answer by the floor's
        own rule — so counting non-whitespace ones would call it a stub."""
        tally = self._tally([b"a         b"])
        assert tally.stripped == 11
        assert spawn_harness.classify_degenerate_counts(
            tally.total, tally.stripped
        ) is None

    def test_chunk_boundaries_do_not_change_the_verdict(self):
        content = "   leading and trailing space   "
        whole = self._tally([content.encode()])
        split = self._tally([content[:5].encode(), content[5:].encode()])
        assert (split.total, split.stripped) == (whole.total, whole.stripped)

    def test_a_multibyte_character_split_across_reads_is_one_character(self):
        raw = "✅ ok".encode()
        split = self._tally([raw[:1], raw[1:]])
        assert (split.total, split.stripped) == (len("✅ ok"), len("✅ ok"))

    def test_it_is_not_done_until_the_stream_ended(self):
        """`done` separates "the answer" from "some of the answer"."""
        tally = spawn_harness._StdoutTally()
        tally.feed(b"partial")
        assert not tally.done
        tally.finish()
        assert tally.done


class _FakeStream:
    """A `proc.stdout` stand-in that hands out fixed chunks, then EOF."""

    def __init__(self, chunks):
        self._chunks = list(chunks)
        self.reads = 0
        self.closed = False

    def read1(self, _size):
        self.reads += 1
        return self._chunks.pop(0) if self._chunks else b""

    def close(self):
        self.closed = True


class TestTeeSurvivesADeadReader:
    """What happens when *our* stdout goes away mid-run (issue #152 follow-up).

    The contract: forwarding may fail, draining may not. With a pipe between the
    child and our stdout, nothing else reads `proc.stdout` — the child blocks once
    the buffer fills and `--timeout` has no default.
    """

    def test_a_broken_pipe_does_not_stop_the_drain(self, monkeypatch, capsys):
        chunks = [b"first chunk ", b"second chunk ", b"third chunk"]
        stream = _FakeStream(chunks)
        monkeypatch.setattr(
            spawn_harness,
            "_write_stdout_bytes",
            lambda data: (_ for _ in ()).throw(BrokenPipeError(32, "Broken pipe")),
        )
        tally = spawn_harness._StdoutTally()

        spawn_harness._pump_stdout(stream, tally)

        # Every chunk plus the EOF read: the child is never blocked.
        assert stream.reads == len(chunks) + 1
        assert stream.closed
        # And the answer was still measured.
        assert tally.done
        assert tally.total == sum(len(chunk) for chunk in chunks)
        err = capsys.readouterr().err
        assert "cannot forward the child's stdout" in err
        # Once, not once per chunk.
        assert err.count("cannot forward") == 1

    @pytest.mark.parametrize(
        "failure",
        [
            # A dead descriptor.
            BrokenPipeError(32, "Broken pipe"),
            OSError(9, "Bad file descriptor"),
            # A closed stream *object*, which is not an OSError at all. Its own
            # door into the same room: before this was caught, the exception
            # escaped, and while `finally: stream.close()` kept the hang away, it
            # skipped `_abandon_stdout` — the call that stops the interpreter's
            # shutdown flush from replacing the child's exit code with 120.
            ValueError("I/O operation on closed file"),
        ],
    )
    def test_every_write_failure_is_a_drain_not_a_crash(
        self, monkeypatch, capsys, failure
    ):
        stream = _FakeStream([b"first ", b"second"])

        def explode(_data):
            raise failure

        monkeypatch.setattr(spawn_harness, "_write_stdout_bytes", explode)
        tally = spawn_harness._StdoutTally()

        spawn_harness._pump_stdout(stream, tally)

        assert stream.reads == 3, "the drain stopped, so the child could block"
        assert stream.closed
        assert tally.done, "no verdict is possible if the tally never finished"
        assert "cannot forward the child's stdout" in capsys.readouterr().err

    def test_a_child_still_reports_its_answer_when_forwarding_fails(
        self, tmp_path, monkeypatch, capsys
    ):
        """End to end: the exit code is still the child's, and the check runs."""
        monkeypatch.setattr(
            spawn_harness,
            "_write_stdout_bytes",
            lambda data: (_ for _ in ()).throw(BrokenPipeError(32, "Broken pipe")),
        )
        code, _, _ = _run_main(
            tmp_path, ["opus-review", "--prompt", "p"], stdout_text="no findings\n"
        )
        assert code == 0
        err = capsys.readouterr().err
        assert "cannot forward the child's stdout" in err
        # A real answer, so no degenerate warning — the check ran, it just passed.
        assert "no usable output" not in err

    def test_a_degenerate_answer_is_still_caught_when_forwarding_fails(
        self, tmp_path, monkeypatch, capsys
    ):
        monkeypatch.setattr(
            spawn_harness,
            "_write_stdout_bytes",
            lambda data: (_ for _ in ()).throw(BrokenPipeError(32, "Broken pipe")),
        )
        code, _, _ = _run_main(
            tmp_path, ["opus-review", "--prompt", "p"], stdout_text="ok\n"
        )
        assert code == 0
        assert "no usable output" in capsys.readouterr().err

    def test_a_real_dead_pipe_leaves_the_child_s_exit_code_alone(self, tmp_path):
        """The whole failure in the shape it happens in: two of its three parts —
        the child blocking on a full pipe buffer, and CPython's shutdown flush
        exiting 120 — only exist in a real process."""
        fake_bin, _, _ = _make_stub(
            tmp_path,
            "claude",
            # Past the 64 KiB pipe buffer the child would block on.
            stdout_text="padding line that is long enough to matter\n" * 40000,
        )
        env = {
            "PATH": f"{fake_bin}:/usr/bin:/bin",
            "HOME": str(tmp_path),
            "PYTHONPATH": str(BIN_WRAPPER.parent.parent / "src"),
            "LMER_SPAWN_AGENTS": ",".join(CONFIG),
            "CLAUDE_CODE_OAUTH_TOKEN": FAKE_OAUTH_TOKEN,
            **_config_env(CONFIG),
        }
        read_fd, write_fd = os.pipe()
        os.close(read_fd)  # the consumer is gone: `spawn-harness … | head`
        try:
            proc = subprocess.Popen(
                [
                    sys.executable, "-m", "lmer_cli.container.spawn_harness",
                    "opus-review", "--prompt", "p", "--heartbeat", "0",
                ],
                env=env, stdout=write_fd, stderr=subprocess.PIPE,
            )
        finally:
            os.close(write_fd)
        try:
            _, err = proc.communicate(timeout=60)
        except subprocess.TimeoutExpired:  # pragma: no cover - the bug itself
            proc.kill()
            proc.communicate()
            raise AssertionError(
                "spawn-harness hung: nothing drained the child's stdout, so it "
                "blocked once the pipe buffer filled"
            )
        stderr = err.decode(errors="replace")
        # Not 120 from a failed shutdown flush, and not the child's EPIPE death.
        assert proc.returncode == 0, f"rc={proc.returncode}\n{stderr}"
        assert "cannot forward the child's stdout" in stderr
        assert "Exception ignored" not in stderr

    def test_an_unfinished_tally_produces_no_verdict(self, capsys):
        """A prefix is not an answer: the bounded join can leave the counters mid-feed,
        and judging that reports "missing" about a child that answered in full."""
        tally = spawn_harness._StdoutTally()
        tally.feed(b"")  # nothing decoded yet, and crucially not finished

        assert spawn_harness.warn_degenerate_stream("opus-review", tally) is None
        err = capsys.readouterr().err
        assert "check was skipped" in err
        assert "no usable output" not in err
