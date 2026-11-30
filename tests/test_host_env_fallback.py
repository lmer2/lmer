"""Host-only scoped ``~/.lmer/.env`` fallback tests (D5)."""

from __future__ import annotations

from pathlib import Path
import subprocess

from lmer_cli import env_sources, push_allow

REPO_ROOT = Path(__file__).resolve().parent.parent


def _extract_pre_push_hook() -> str:
    text = (REPO_ROOT / "hooks" / "install.sh").read_text(encoding="utf-8")
    start = text.index("cat > \"$GLOBAL_DIR/.git/hooks/pre-push\" << 'EOF'\n")
    body = text.split("cat > \"$GLOBAL_DIR/.git/hooks/pre-push\" << 'EOF'\n", 1)[1]
    assert start >= 0
    return body.split("\nEOF\n", 1)[0]


def test_host_env_fallback_reads_only_requested_keys_without_mutating_environ(tmp_path, monkeypatch):
    state = tmp_path / ".lmer"
    state.mkdir()
    (state / ".env").write_text(
        "LMER_PUSH_ALLOW_LIST=group/proj|refs/heads/*\n"
        "UNRELATED_TOKEN=secret-should-not-appear\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("LMER_PUSH_ALLOW_LIST", raising=False)
    monkeypatch.delenv("LMER_ENV_ISOLATED", raising=False)
    monkeypatch.delenv("CLAUDE_CONTAINER", raising=False)
    monkeypatch.setenv("LMER_STATE_DIR", str(state))
    monkeypatch.setattr(env_sources, "CONTAINER_ENV_MARKER", tmp_path / "no-container")

    found = env_sources.host_env_fallback(("LMER_PUSH_ALLOW_LIST", "MISSING_KEY"))
    assert set(found) == {"LMER_PUSH_ALLOW_LIST"}
    assert found["LMER_PUSH_ALLOW_LIST"] == ("group/proj|refs/heads/*", state / ".env")
    import os
    assert "LMER_PUSH_ALLOW_LIST" not in os.environ
    assert "UNRELATED_TOKEN" not in os.environ


def test_exported_empty_string_prevents_host_env_fallback(tmp_path, monkeypatch):
    state = tmp_path / ".lmer"
    state.mkdir()
    (state / ".env").write_text("LMER_PUSH_ALLOW_LIST=group/proj\n", encoding="utf-8")
    monkeypatch.setenv("LMER_PUSH_ALLOW_LIST", "")
    monkeypatch.setenv("LMER_STATE_DIR", str(state))
    monkeypatch.delenv("LMER_ENV_ISOLATED", raising=False)
    monkeypatch.delenv("CLAUDE_CONTAINER", raising=False)
    monkeypatch.setattr(env_sources, "CONTAINER_ENV_MARKER", tmp_path / "no-container")

    assert env_sources.host_env_fallback(("LMER_PUSH_ALLOW_LIST",)) == {}
    entries, source = push_allow.env_allow_source()
    assert entries == []
    assert source == "LMER_PUSH_ALLOW_LIST"


def test_container_and_isolated_block_host_env_fallback(tmp_path, monkeypatch):
    state = tmp_path / ".lmer"
    state.mkdir()
    (state / ".env").write_text("LMER_PUSH_ALLOW_LIST=group/proj\n", encoding="utf-8")
    monkeypatch.delenv("LMER_PUSH_ALLOW_LIST", raising=False)
    monkeypatch.setenv("LMER_STATE_DIR", str(state))

    # Isolated
    monkeypatch.setenv("LMER_ENV_ISOLATED", "1")
    monkeypatch.delenv("CLAUDE_CONTAINER", raising=False)
    monkeypatch.setattr(env_sources, "CONTAINER_ENV_MARKER", tmp_path / "no-container")
    assert env_sources.host_env_fallback(("LMER_PUSH_ALLOW_LIST",)) == {}

    # Container via env var
    monkeypatch.delenv("LMER_ENV_ISOLATED", raising=False)
    monkeypatch.setenv("CLAUDE_CONTAINER", "true")
    assert env_sources.host_env_fallback(("LMER_PUSH_ALLOW_LIST",)) == {}

    # Container via marker file
    monkeypatch.delenv("CLAUDE_CONTAINER", raising=False)
    marker = tmp_path / "container-environment"
    marker.write_text("CLAUDE_CONTAINER=true\n")
    monkeypatch.setattr(env_sources, "CONTAINER_ENV_MARKER", marker)
    assert env_sources.host_env_fallback(("LMER_PUSH_ALLOW_LIST",)) == {}


def test_push_allow_source_uses_host_env_file_with_attribution(tmp_path, monkeypatch):
    state = tmp_path / ".lmer"
    state.mkdir()
    (state / ".env").write_text(
        'LMER_PUSH_ALLOW_LIST="git.20c.com/agents/global|refs/heads/feat/*"\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("LMER_PUSH_ALLOW_LIST", raising=False)
    monkeypatch.delenv("LMER_ENV_ISOLATED", raising=False)
    monkeypatch.delenv("CLAUDE_CONTAINER", raising=False)
    monkeypatch.setenv("LMER_STATE_DIR", str(state))
    monkeypatch.setattr(env_sources, "CONTAINER_ENV_MARKER", tmp_path / "no-container")

    entries, source = push_allow.env_allow_source()
    assert entries == ["git.20c.com/agents/global|refs/heads/feat/*"]
    assert source == f"{state / '.env'} (LMER_PUSH_ALLOW_LIST)"


def test_pre_push_hook_host_env_fallback_parity(tmp_path):
    """``hooks/install.sh`` pre-push mirrors host-only ~/.lmer/.env fallback."""
    if Path("/etc/container-environment").exists():
        # Hook checks fixed /etc/container-environment path on container hosts.
        return
    hook = tmp_path / "pre-push"
    hook.write_text(_extract_pre_push_hook(), encoding="utf-8")
    hook.chmod(0o755)
    state = tmp_path / "state"
    state.mkdir()
    (state / ".env").write_text(
        'export LMER_PUSH_ALLOW_LIST="git.20c.com/agents/global|refs/heads/feat/*"\n',
        encoding="utf-8",
    )

    base_env = {"PATH": "/usr/bin:/bin", "LMER_STATE_DIR": str(state), "HOME": str(tmp_path)}
    stdin_payload = "refs/heads/feat/x abcdef1 refs/heads/feat/x 0000000\n"

    # Host mode: allowed from ~/.lmer/.env
    ok = subprocess.run(
        ["sh", str(hook), "origin", "git@git.20c.com:agents/global.git"],
        input=stdin_payload,
        text=True,
        capture_output=True,
        env=base_env,
        check=False,
    )
    assert ok.returncode == 0, ok.stderr

    # Isolated mode: blocked
    isolated = subprocess.run(
        ["sh", str(hook), "origin", "git@git.20c.com:agents/global.git"],
        input=stdin_payload,
        text=True,
        capture_output=True,
        env={**base_env, "LMER_ENV_ISOLATED": "1"},
        check=False,
    )
    assert isolated.returncode != 0

    # Explicit empty export wins: blocked
    empty_export = subprocess.run(
        ["sh", str(hook), "origin", "git@git.20c.com:agents/global.git"],
        input=stdin_payload,
        text=True,
        capture_output=True,
        env={**base_env, "LMER_PUSH_ALLOW_LIST": ""},
        check=False,
    )
    assert empty_export.returncode != 0

    # Container env blocks host fallback
    in_container = subprocess.run(
        ["sh", str(hook), "origin", "git@git.20c.com:agents/global.git"],
        input=stdin_payload,
        text=True,
        capture_output=True,
        env={**base_env, "CLAUDE_CONTAINER": "true"},
        check=False,
    )
    assert in_container.returncode != 0


def test_ordinary_push_forwards_host_allow_list_to_child_only(tmp_path, monkeypatch):
    """``ordinary_push`` forwards host ``~/.lmer/.env`` allow-list for older pre-push hooks."""
    import os
    from types import SimpleNamespace
    from lmer_cli import gate_cli

    state = tmp_path / ".lmer"
    state.mkdir()
    (state / ".env").write_text("LMER_PUSH_ALLOW_LIST=git.20c.com\n", encoding="utf-8")
    monkeypatch.delenv("LMER_PUSH_ALLOW_LIST", raising=False)
    monkeypatch.delenv("LMER_ENV_ISOLATED", raising=False)
    monkeypatch.delenv("CLAUDE_CONTAINER", raising=False)
    monkeypatch.setenv("LMER_STATE_DIR", str(state))
    monkeypatch.setattr(env_sources, "CONTAINER_ENV_MARKER", tmp_path / "no-container")

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if cmd[:2] == ["git", "branch"]:
            return SimpleNamespace(returncode=0, stdout="feat/test\n")
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(gate_cli.subprocess, "run", fake_run)
    rc = gate_cli.ordinary_push(None, "origin").returncode
    assert rc == 0
    assert "LMER_PUSH_ALLOW_LIST" not in os.environ
    push_calls = [k for cmd, k in calls if cmd[:2] == ["git", "push"]]
    assert len(push_calls) == 1
    assert push_calls[0]["env"]["LMER_PUSH_ALLOW_LIST"] == "git.20c.com"

    # Explicit empty export or isolated mode must not forward ~/.lmer/.env.
    monkeypatch.setenv("LMER_ENV_ISOLATED", "1")
    assert gate_cli._push_child_env() is None
    base = {"GIT_TERMINAL_PROMPT": "0", "LMER_PUSH_ALLOW_LIST": ""}
    monkeypatch.delenv("LMER_ENV_ISOLATED", raising=False)
    assert gate_cli._push_child_env(base) is base
