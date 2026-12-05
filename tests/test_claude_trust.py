"""Tests for the folder pre-trust helpers (issues #415, #716).

Claude Code keys folder trust per resolved project path in ~/.claude.json.
The container's path is never the host path the user trusted, so lmer injects
the entry itself at every session start — for claude's cwd and, since Claude
Code 2.1.326 prompts for them too, every folder the runner adds with
--add-dir. These tests cover the helpers directly and their wiring into
claude-runner.sh.
"""
import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

from tests._claude_runner_harness import run_claude_runner, skip_if_npm_claude_present


REPO_ROOT = Path(__file__).parent.parent
HELPER = REPO_ROOT / "libexec" / "claude-trust.sh"
RUNNER = REPO_ROOT / "libexec" / "claude-runner.sh"


def _pretrust(
    config: Path, workspace: str, *add_dirs: str, env: dict | None = None
) -> subprocess.CompletedProcess:
    """Source the helper and run claude_pretrust_workspace against a temp config."""
    script = f'source "{HELPER}"\nclaude_pretrust_workspace "$@"\n'
    return subprocess.run(
        ["bash", "-c", script, "pretrust", str(config), workspace, *add_dirs],
        capture_output=True,
        text=True,
        timeout=30,
        env=None if env is None else {**os.environ, **env},
    )


def _chain(self_dev: str, global_dir, agents_dir, workspace_dir) -> dict:
    """Run claude_add_dir_chain and return what it decided."""
    script = (
        f'source "{HELPER}"\n'
        'CLAUDE_GLOBAL_AGENT_FILES="unset-by-chain"\n'
        'claude_add_dir_chain "$@" >/dev/null\n'
        'printf "%s\\n" "$ADD_DIR_BRANCH" "$CLAUDE_GLOBAL_AGENT_FILES" "${ADD_DIRS[@]}"\n'
    )
    result = subprocess.run(
        ["bash", "-c", script, "chain", self_dev, str(global_dir), str(agents_dir), str(workspace_dir)],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    branch, agent_files, *dirs = result.stdout.splitlines()
    return {"branch": branch, "agent_files": agent_files, "dirs": dirs}


def test_seeds_config_when_absent(tmp_path):
    """No host config at all: seed trust *and* onboarding, or the wizard blocks."""
    config = tmp_path / ".claude.json"

    result = _pretrust(config, "/workspace")

    assert result.returncode == 0, result.stderr
    data = json.loads(config.read_text())
    assert data["projects"]["/workspace"]["hasTrustDialogAccepted"] is True
    assert data["hasCompletedOnboarding"] is True


def test_seeded_config_is_private(tmp_path):
    """Claude writes credentials into this file once it starts using it."""
    config = tmp_path / ".claude.json"

    _pretrust(config, "/workspace")

    assert stat.S_IMODE(config.stat().st_mode) == 0o600


def test_merges_into_existing_config(tmp_path):
    """An existing config keeps every other key — it is the user's real config."""
    config = tmp_path / ".claude.json"
    config.write_text(
        json.dumps(
            {
                "numStartups": 7,
                "oauthAccount": {"accountUuid": "abc"},
                "projects": {
                    "/home/u/proj": {
                        "hasTrustDialogAccepted": True,
                        "allowedTools": ["Bash(ls:*)"],
                    }
                },
            }
        )
    )

    _pretrust(config, "/workspace")

    data = json.loads(config.read_text())
    assert data["projects"]["/workspace"]["hasTrustDialogAccepted"] is True
    assert data["numStartups"] == 7
    assert data["oauthAccount"] == {"accountUuid": "abc"}
    assert data["projects"]["/home/u/proj"]["allowedTools"] == ["Bash(ls:*)"]


def test_does_not_add_onboarding_to_existing_config(tmp_path):
    """Onboarding state is the user's; only a config we create gets one."""
    config = tmp_path / ".claude.json"
    config.write_text(json.dumps({"numStartups": 1}))

    _pretrust(config, "/workspace")

    data = json.loads(config.read_text())
    assert "hasCompletedOnboarding" not in data


def test_is_idempotent(tmp_path):
    """Runs on every container start, so a second run must change nothing."""
    config = tmp_path / ".claude.json"
    config.write_text(json.dumps({"projects": {}}))

    _pretrust(config, "/workspace")
    first = config.read_text()
    _pretrust(config, "/workspace")

    assert config.read_text() == first


def test_already_trusted_config_is_not_rewritten(tmp_path):
    """The host config is bind-mounted rw into every running container at once.

    Rewriting it on each start races the other sessions' claudes over a 73 KB
    non-atomic truncate. Stable *content* is not enough — the file must not be
    touched at all, which the compact-vs-pretty formatting here proves.
    """
    config = tmp_path / ".claude.json"
    config.write_text(
        '{"projects":{"/workspace":{"hasTrustDialogAccepted":true}},"oauthAccount":{"a":1}}'
    )
    before = config.read_bytes()

    result = _pretrust(config, "/workspace")

    assert config.read_bytes() == before
    assert "already trusted" in result.stdout


def test_recovers_from_a_zero_byte_config(tmp_path):
    """A failed write must not latch the dialog back on forever.

    jq reads empty input as no output, which the merge path cannot tell from
    invalid JSON — so an empty config takes the seed path instead.
    """
    config = tmp_path / ".claude.json"
    config.touch()
    config.chmod(0o644)

    _pretrust(config, "/workspace")

    data = json.loads(config.read_text())
    assert data["projects"]["/workspace"]["hasTrustDialogAccepted"] is True
    assert data["hasCompletedOnboarding"] is True
    assert stat.S_IMODE(config.stat().st_mode) == 0o600


def test_preserves_the_mode_of_an_existing_config(tmp_path):
    """umask governs what we create; it must not restyle what we merge into."""
    config = tmp_path / ".claude.json"
    config.write_text(json.dumps({"numStartups": 1}))
    config.chmod(0o644)

    _pretrust(config, "/workspace")

    assert stat.S_IMODE(config.stat().st_mode) == 0o644


def test_unwritable_target_warns_without_shell_noise(tmp_path):
    """The friendly warning is the whole message, not a trailer after bash's."""
    config = tmp_path / "config-is-a-directory"
    config.mkdir()

    result = _pretrust(config, "/workspace")

    assert result.returncode == 0
    assert "Is a directory" not in result.stdout + result.stderr


def test_normalizes_trailing_slash(tmp_path):
    """Claude matches the project key exactly — '/workspace/' would miss."""
    config = tmp_path / ".claude.json"

    _pretrust(config, "/workspace/")

    data = json.loads(config.read_text())
    assert list(data["projects"]) == ["/workspace"]


def test_uses_resolved_path(tmp_path):
    """The key claude looks up is the realpath, not the symlink we were given."""
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    config = tmp_path / ".claude.json"

    _pretrust(config, str(link))

    data = json.loads(config.read_text())
    assert list(data["projects"]) == [str(real.resolve())]


def test_leaves_invalid_json_untouched(tmp_path):
    """Better to show the dialog than to destroy a config we cannot parse."""
    config = tmp_path / ".claude.json"
    config.write_text("not json")

    result = _pretrust(config, "/workspace")

    assert result.returncode == 0
    assert config.read_text() == "not json"
    assert "leaving it untouched" in result.stdout


@skip_if_npm_claude_present
def test_runner_pretrusts_its_workspace(tmp_path):
    """End to end: a container with no host config still launches unblocked."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = tmp_path / "claude.json"

    result = run_claude_runner(
        tmp_path,
        {"LMER_CLAUDE_CONFIG_FILE": str(config)},
        cwd=workspace,
    )

    assert "--dangerously-skip-permissions" not in result.argv
    data = json.loads(config.read_text())
    assert data["projects"][str(workspace.resolve())]["hasTrustDialogAccepted"] is True
    assert data["hasCompletedOnboarding"] is True


@skip_if_npm_claude_present
def test_runner_merges_existing_config(tmp_path):
    """A host config that trusts other paths gains the workspace, loses nothing."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = tmp_path / "claude.json"
    config.write_text(
        json.dumps({"projects": {"/home/u/proj": {"hasTrustDialogAccepted": True}}})
    )

    run_claude_runner(
        tmp_path,
        {"LMER_CLAUDE_CONFIG_FILE": str(config)},
        cwd=workspace,
    )

    data = json.loads(config.read_text())
    assert data["projects"][str(workspace.resolve())]["hasTrustDialogAccepted"] is True
    assert data["projects"]["/home/u/proj"]["hasTrustDialogAccepted"] is True


def test_runner_sources_the_helper():
    """Source guard: the wiring is what makes the helper reach a session.

    The end-to-end test below can only reach the add-dir branches outside a
    self-dev container, so the hand-off from chain to pre-trust is pinned here
    too.
    """
    runner = RUNNER.read_text()
    assert "claude-trust.sh" in runner
    assert "claude_add_dir_chain " in runner
    assert 'claude_pretrust_workspace "$CLAUDE_CONFIG_FILE" "$(pwd -P)" "${ADD_DIRS[@]}"' in runner
    assert 'EXTRA_ARGS+=(--add-dir "$add_dir")' in runner


# --- #716: every --add-dir folder needs its own trust record ---------------


def test_trusts_every_added_dir(tmp_path):
    """2.1.326 prompts for an added folder with no record of its own."""
    config = tmp_path / ".claude.json"

    _pretrust(config, "/workspace", "/Agents/global", "/opt/extra")

    projects = json.loads(config.read_text())["projects"]
    assert set(projects) == {"/workspace", "/Agents/global", "/opt/extra"}
    assert all(entry["hasTrustDialogAccepted"] is True for entry in projects.values())


def test_added_dirs_cost_one_write(tmp_path):
    """The host config is shared by every container: one merge, not one per path."""
    config = tmp_path / ".claude.json"
    config.write_text(json.dumps({"numStartups": 3}))
    shim_dir = tmp_path / "shim"
    shim_dir.mkdir()
    calls = tmp_path / "jq-calls"
    shim = shim_dir / "jq"
    shim.write_text(
        "#!/bin/bash\n"
        f'printf "%s\\n" "$*" >> "{calls}"\n'
        f'exec "{shutil.which("jq")}" "$@"\n'
    )
    shim.chmod(0o755)

    result = _pretrust(
        config, "/workspace", "/Agents/global",
        env={"PATH": f"{shim_dir}:{os.environ['PATH']}"},
    )

    merges = [line for line in calls.read_text().splitlines() if "reduce" in line]
    assert len(merges) == 1, calls.read_text()
    assert "/workspace" in merges[0] and "/Agents/global" in merges[0]
    assert result.stdout.count("Pre-trusted for claude") == 1, result.stdout
    data = json.loads(config.read_text())
    assert data["numStartups"] == 3
    assert data["projects"]["/Agents/global"]["hasTrustDialogAccepted"] is True


def test_all_trusted_added_dirs_are_not_rewritten(tmp_path):
    """The read-before-write guard covers the added folders too."""
    config = tmp_path / ".claude.json"
    config.write_text(
        '{"projects":{"/workspace":{"hasTrustDialogAccepted":true},'
        '"/Agents/global":{"hasTrustDialogAccepted":true}}}'
    )
    before = config.read_bytes()

    result = _pretrust(config, "/workspace", "/Agents/global")

    assert config.read_bytes() == before
    assert "already trusted" in result.stdout


def test_trusted_workspace_does_not_cover_an_untrusted_added_dir(tmp_path):
    """The #716 state exactly: cwd trusted by #415, the added folder not."""
    config = tmp_path / ".claude.json"
    config.write_text('{"projects":{"/workspace":{"hasTrustDialogAccepted":true}}}')

    _pretrust(config, "/workspace", "/Agents/global")

    data = json.loads(config.read_text())
    assert data["projects"]["/Agents/global"]["hasTrustDialogAccepted"] is True
    assert data["projects"]["/workspace"]["hasTrustDialogAccepted"] is True


def test_added_dirs_are_resolved_and_deduplicated(tmp_path):
    """An added folder that is the cwd under another spelling is one key."""
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    config = tmp_path / ".claude.json"

    result = _pretrust(config, str(real), f"{link}/", str(real), "")

    key = str(real.resolve())
    assert list(json.loads(config.read_text())["projects"]) == [key]
    assert result.stdout.strip() == f"✅ Pre-trusted for claude: {key}"


def test_option_shaped_path_cannot_rewrite_the_config(tmp_path):
    """An option-shaped path reaches jq as a positional, never as an option.

    realpath cannot resolve this one, so the raw string is what reaches jq.
    Without the ``--`` after ``--args``, jq 1.6 refuses ``-n/missing/x`` as an
    unknown option and the folder stays untrusted; only a bare ``-n`` would be
    read as ``--null-input`` and drop every key, and realpath resolves that one.
    """
    config = tmp_path / ".claude.json"
    config.write_text(json.dumps({"oauthAccount": {"a": 1}}))

    _pretrust(config, "/workspace", "-n/missing/x")

    data = json.loads(config.read_text())
    assert data["oauthAccount"] == {"a": 1}
    assert data["projects"]["-n/missing/x"]["hasTrustDialogAccepted"] is True


def test_chain_self_dev_adds_nothing(tmp_path):
    """Self-dev: /workspace is the lmer checkout, so no copy of the install."""
    (tmp_path / "global").mkdir()
    (tmp_path / "agents").mkdir()

    got = _chain("1", tmp_path / "global", tmp_path / "agents", tmp_path)

    assert got == {"branch": "self-dev", "agent_files": "unset-by-chain", "dirs": []}


def test_chain_prefers_the_global_install(tmp_path):
    """LMER_GLOBAL_DIR wins over the mounted /Agents/global."""
    global_dir = tmp_path / "global"
    global_dir.mkdir()
    (tmp_path / "agents").mkdir()

    got = _chain("0", global_dir, tmp_path / "agents", tmp_path)

    assert got == {
        "branch": "global",
        "agent_files": f"{global_dir}/agent-files/claude",
        "dirs": [str(global_dir)],
    }


def test_chain_falls_back_to_the_mounted_rules(tmp_path):
    """No global install: the /Agents/global branch Ratchet's sessions take."""
    agents_dir = tmp_path / "agents"
    agents_dir.mkdir()

    got = _chain("0", tmp_path / "no-global", agents_dir, tmp_path)

    assert got == {
        "branch": "agents",
        "agent_files": f"{agents_dir}/agent-files/claude",
        "dirs": [str(agents_dir)],
    }


def test_chain_adds_the_workspace_when_it_carries_the_rules(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "AGENTS.md").write_text("rules\n")

    got = _chain("0", tmp_path / "no-global", tmp_path / "no-agents", workspace)

    assert got == {"branch": "workspace", "agent_files": "unset-by-chain", "dirs": [str(workspace)]}


def test_chain_adds_nothing_without_rules(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    got = _chain("0", tmp_path / "no-global", tmp_path / "no-agents", workspace)

    assert got == {"branch": "none", "agent_files": "unset-by-chain", "dirs": []}


@skip_if_npm_claude_present
def test_runner_trusts_every_folder_it_adds(tmp_path):
    """End to end: each --add-dir in claude's argv has a trust record.

    Which branch runs depends on the host: a self-dev container (this repo at
    /workspace) adds nothing, anywhere else LMER_GLOBAL_DIR is taken. The test
    names the branch before checking the outcome; the chain tests above cover
    the rest.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    global_dir = tmp_path / "global"
    global_dir.mkdir()
    config = tmp_path / "claude.json"

    result = run_claude_runner(
        tmp_path,
        {"LMER_CLAUDE_CONFIG_FILE": str(config), "LMER_GLOBAL_DIR": str(global_dir)},
        cwd=workspace,
    )

    argv = result.argv
    added = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--add-dir"]
    if "Self-development mode" in result.output:
        assert added == []
    else:
        assert "Global LMER installation found" in result.output, result.output
        assert added == [str(global_dir)]
    projects = json.loads(config.read_text())["projects"]
    for path in [str(workspace.resolve()), *added]:
        assert projects[str(Path(path).resolve())]["hasTrustDialogAccepted"] is True


@skip_if_npm_claude_present
def test_runner_trusts_the_mounted_rules_folder(tmp_path):
    """The launch path #716 was confirmed on: a worker whose workspace is not
    the lmer repository, with no ~/.lmer, gets --add-dir /Agents/global.

    A container-only smoke test: /Agents/global is hardcoded in the runner, so
    the branch it is named for runs only inside an lmer container, never in
    CI. Elsewhere it checks the branch it got instead;
    test_chain_falls_back_to_the_mounted_rules covers the decision everywhere.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = tmp_path / "claude.json"

    result = run_claude_runner(
        tmp_path,
        {"LMER_CLAUDE_CONFIG_FILE": str(config), "LMER_GLOBAL_DIR": str(tmp_path / "no-global")},
        cwd=workspace,
    )

    argv = result.argv
    added = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--add-dir"]
    if "Self-development mode" in result.output:
        assert added == []
    elif "Global rules mounted at /Agents/global" in result.output:
        assert added == ["/Agents/global"]
    else:
        assert not Path("/Agents/global").is_dir()
    projects = json.loads(config.read_text())["projects"]
    for path in [str(workspace.resolve()), *added]:
        assert projects[str(Path(path).resolve())]["hasTrustDialogAccepted"] is True


@skip_if_npm_claude_present
def test_runner_keeps_an_add_dir_path_with_a_space_whole(tmp_path):
    """An --add-dir folder whose path has a space reaches claude as one argument.

    A missing interpreter fails the self-dev probe, so the global branch runs
    on any host, including a self-dev container.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    global_dir = tmp_path / "global rules"
    global_dir.mkdir()

    result = run_claude_runner(
        tmp_path,
        {"LMER_GLOBAL_DIR": str(global_dir), "LMER_PYTHON": str(tmp_path / "no-python3")},
        cwd=workspace,
    )

    assert "Global LMER installation found" in result.output, result.output
    argv = result.argv
    added = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--add-dir"]
    assert added == [str(global_dir)], argv


@skip_if_npm_claude_present
def test_runner_keeps_a_user_agents_md_path_with_a_space_whole(tmp_path):
    """The user AGENTS.md under a LMER_GLOBAL_DIR with a space reaches claude as
    one --append-system-prompt-file argument. The runner reads a fixed
    /workspace/AGENTS.md first, so a copy pointed elsewhere reaches the
    user-only branch on any host."""
    lib = tmp_path / "lib"
    lib.mkdir()
    for name in ("claude-trust.sh", "claude-agent-files.sh"):
        shutil.copy(RUNNER.parent / name, lib / name)
    runner = lib / "claude-runner.sh"
    text = RUNNER.read_text()
    assert text.count('"/workspace/AGENTS.md"') == 2
    runner.write_text(text.replace('"/workspace/AGENTS.md"', f'"{tmp_path / "none" / "AGENTS.md"}"'))
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    argv_file = tmp_path / "argv.txt"
    fake_claude = fake_bin / "claude"
    fake_claude.write_text(f'#!/bin/bash\nprintf "%s\\n" "$@" > "{argv_file}"\n')
    fake_claude.chmod(0o755)
    global_dir = tmp_path / "global rules"
    global_dir.mkdir()
    (global_dir / "AGENTS.md").write_text("# rules\n")

    proc = subprocess.run(
        ["bash", str(runner)],
        env={
            "PATH": f"{fake_bin}:/usr/bin:/bin",
            "HOME": str(tmp_path),
            "LMER_GLOBAL_DIR": str(global_dir),
            "LMER_PYTHON": str(tmp_path / "no-python3"),
            "LMER_CLAUDE_CONFIG_FILE": str(tmp_path / "claude.json"),
            "LMER_SETTINGS_LOCAL_FILE": str(tmp_path / "no-settings.local.json"),
            "LMER_MCP_LOCAL_FILE": str(tmp_path / "no-mcp.local.json"),
        },
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )

    argv = argv_file.read_text().splitlines() if argv_file.exists() else []
    assert "AGENTS.md system prompt: user" in proc.stdout + proc.stderr, proc.stdout + proc.stderr
    flag = argv.index("--append-system-prompt-file")
    assert argv[flag + 1] == str(global_dir / "AGENTS.md"), argv


@skip_if_npm_claude_present
def test_lone_runner_copy_warns_and_still_launches(tmp_path):
    """Legacy image-baked copy: no sibling claude-trust.sh, so no chain."""
    lone = tmp_path / "lone"
    lone.mkdir()
    lone_runner = lone / "claude-runner.sh"
    shutil.copy(RUNNER, lone_runner)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    argv_file = tmp_path / "argv.txt"
    fake_claude = fake_bin / "claude"
    fake_claude.write_text(f'#!/bin/bash\nprintf "%s\\n" "$@" > "{argv_file}"\n')
    fake_claude.chmod(0o755)
    global_dir = tmp_path / "global"
    global_dir.mkdir()

    proc = subprocess.run(
        ["bash", str(lone_runner)],
        env={
            "PATH": f"{fake_bin}:/usr/bin:/bin",
            "HOME": str(tmp_path),
            "LMER_GLOBAL_DIR": str(global_dir),
            "LMER_CLAUDE_CONFIG_FILE": str(tmp_path / "claude.json"),
            "LMER_SETTINGS_LOCAL_FILE": str(tmp_path / "no-settings.local.json"),
            "LMER_MCP_LOCAL_FILE": str(tmp_path / "no-mcp.local.json"),
        },
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )

    combined = proc.stdout + proc.stderr
    assert "claude-trust.sh not found" in combined
    assert "claude_add_dir_chain: command not found" not in combined
    assert "claude_pretrust_workspace: command not found" not in combined
    assert argv_file.exists()
    assert "--add-dir" not in argv_file.read_text().splitlines()
