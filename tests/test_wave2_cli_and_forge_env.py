"""Wave 2 CLI routing and host-only ``~/.lmer/.env`` forge fallback tests."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import MagicMock, patch

from github_reviewer import cli as gh_cli
from gitlab_reviewer.client import GitLabClient
from lmer_cli import env_sources, gitlab_pipeline, main as lmer_main, runtime, tokens


def _configure_host_env_file(tmp_path: Path, monkeypatch, content: str) -> Path:
    state = tmp_path / ".lmer"
    state.mkdir()
    env_file = state / ".env"
    env_file.write_text(content, encoding="utf-8")
    monkeypatch.setattr(runtime, "_LMER_STATE_DIR", state)
    monkeypatch.delenv("LMER_ENV_ISOLATED", raising=False)
    monkeypatch.delenv("CLAUDE_CONTAINER", raising=False)
    monkeypatch.setattr(env_sources, "CONTAINER_ENV_MARKER", tmp_path / "no-container")
    return env_file


def test_gitlab_client_and_tokens_use_host_env_fallback_without_mutating_environ(tmp_path, monkeypatch):
    _configure_host_env_file(
        tmp_path,
        monkeypatch,
        "GITLAB_HOST=git.example.com\n"
        "GITLAB_TOKEN_git_example_com=glpat-host-specific\n"
        "GITLAB_TOKEN=glpat-generic\n"
        "LMER_GITLAB_TOKEN_HOST=git.example.com\n",
    )
    for var in ("GITLAB_HOST", "GITLAB_TOKEN_git_example_com", "GITLAB_TOKEN", "LMER_GITLAB_TOKEN_HOST"):
        monkeypatch.delenv(var, raising=False)

    # Library use (the platform daemon, the CI baseline) never reads the file.
    assert tokens._env_or_host_fallback("GITLAB_HOST") is None
    assert tokens._get_gitlab_token("git.example.com") is None

    # The forge CLI boundary opts in (D5).
    tokens.enable_host_env_fallback()
    client = GitLabClient()
    assert client.host == "git.example.com"
    assert client.token == "glpat-host-specific"
    assert "GITLAB_HOST" not in os.environ
    assert "GITLAB_TOKEN_git_example_com" not in os.environ


def test_tokens_scoping_preserved_across_host_env_fallback(tmp_path, monkeypatch):
    _configure_host_env_file(
        tmp_path,
        monkeypatch,
        "GITLAB_TOKEN=glpat-generic-only\n"
        "LMER_GITLAB_TOKEN_HOST=git.allowed.com\n"
        "LMER_WORK_REPO=https://git.allowed.com/group/work.git\n"
        "GH_TOKEN_github_com=ghp-host-token\n",
    )
    for var in ("GITLAB_TOKEN", "LMER_GITLAB_TOKEN_HOST", "LMER_WORK_REPO", "GH_TOKEN_github_com", "GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    tokens.enable_host_env_fallback()

    # LMER_* keys are outside D5's scope: the file's issuing host is not read,
    # so the generic token stays refused for every host.
    assert tokens._get_gitlab_token("git.allowed.com") is None

    monkeypatch.setenv("LMER_GITLAB_TOKEN_HOST", "git.allowed.com")
    assert tokens._get_gitlab_token("git.allowed.com") == "glpat-generic-only"
    assert tokens._get_gitlab_token("git.other.com") is None
    assert gh_cli._resolve_token("github.com") == "ghp-host-token"


def test_github_and_pipeline_respect_container_isolation_and_empty_export(tmp_path, monkeypatch):
    _configure_host_env_file(
        tmp_path,
        monkeypatch,
        "GITLAB_HOST=git.example.com\n"
        "GITLAB_TOKEN_git_example_com=glpat-fallback\n"
        "GITHUB_TOKEN=ghp-fallback\n"
        "GH_TOKEN=ghp-fallback-primary\n",
    )
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GITLAB_HOST", raising=False)
    tokens.enable_host_env_fallback()

    assert gh_cli._resolve_token("github.com") == "ghp-fallback-primary"

    # Explicit empty export blocks fallback for GH_TOKEN while GITHUB_TOKEN unset still checked
    monkeypatch.setenv("GH_TOKEN", "")
    assert gh_cli._resolve_token("github.com") == "ghp-fallback"
    monkeypatch.setenv("GITHUB_TOKEN", "")
    assert gh_cli._resolve_token("github.com") is None

    # Isolation blocks host fallback even when vars are unset
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("LMER_ENV_ISOLATED", "1")
    tokens.enable_host_env_fallback()
    assert gh_cli._resolve_token("github.com") is None
    assert tokens._env_or_host_fallback("GITLAB_HOST") is None

    # Container blocks host fallback
    monkeypatch.delenv("LMER_ENV_ISOLATED", raising=False)
    monkeypatch.setenv("CLAUDE_CONTAINER", "true")
    tokens.enable_host_env_fallback()
    assert gh_cli._resolve_token("github.com") is None
    assert tokens._get_gitlab_token("git.example.com") is None


def test_gitlab_pipeline_main_uses_host_env_fallback(tmp_path, monkeypatch, capsys):
    _configure_host_env_file(
        tmp_path,
        monkeypatch,
        "GITLAB_HOST=git.example.com\n"
        "GITLAB_TOKEN_git_example_com=glpat-pipeline-test\n",
    )
    monkeypatch.delenv("GITLAB_HOST", raising=False)
    monkeypatch.delenv("GITLAB_TOKEN_git_example_com", raising=False)

    mock_client = MagicMock()
    mock_client.get_project_id.return_value = 99
    mock_client.get_pipeline.return_value = {"id": 42, "status": "success", "web_url": "https://git.example.com/p/42"}
    mock_client.get_jobs.return_value = []

    with patch.object(gitlab_pipeline, "GitLabPipelineClient", return_value=mock_client) as cls:
        rc = lmer_main.main(["gitlab", "pipeline", "group/project", "42", "--expect-status", "success"])
    assert rc == 0
    cls.assert_called_once_with("git.example.com", "glpat-pipeline-test")
    assert "Pipeline 42: success" in capsys.readouterr().out


def test_wave2_route_targets_import_cleanly():
    for module_name, attr_name, _accepts in (
        *lmer_main._SINGLE_ROUTES.values(),
        *(
            target
            for group, verbs in lmer_main._GROUP_ROUTES.items()
            for target in verbs.values()
        ),
    ):
        mod = __import__(module_name, fromlist=[attr_name])
        assert callable(getattr(mod, attr_name)), f"{module_name}:{attr_name} not callable"
