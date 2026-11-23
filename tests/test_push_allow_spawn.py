"""Tests for spawn-time push allow-list verification (#196)."""

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from hooks.start import check_task_context
from lmer_cli import cli, push_allow
from lmer_cli.push_allow import (
    PUSH_ALLOW_WARNING_ENV,
    check_spawn_push_allow,
)
from lmer_platform import config as cfg
from lmer_platform import spawn, store
from lmer_cli.user_harnesses import HARNESSES_DIR_ENV, clear_user_harness_cache
from tests.conftest import strip_lmer_env
from tests.test_lmer_cli_slack_target import _make_main_mocks


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    strip_lmer_env(monkeypatch)
    for key in (
        "LMER_PUSH_ALLOW_LIST",
        "LMER_PUSH_ALLOW_WARNING",
        "LMER_REPO_URL",
        "LMER_TASK",
        "LMER_TASKDEF",
        "LMER_TASKDEF_PATHS",
    ):
        monkeypatch.delenv(key, raising=False)


class TestCheckSpawnPushAllow:
    def test_allows_matching_env_entry_and_ssh_or_https(self):
        res = check_spawn_push_allow(
            "https://oauth2:glpat-secret123@git.example.com/group/project.git",
            taskdef="develop",
            allow_list="git.example.com/group",
        )
        assert res.allowed is True
        assert res.configured is True
        assert res.push_delivering is True
        assert res.granted_by == "git.example.com/group"
        assert res.granted_source == "LMER_PUSH_ALLOW_LIST"
        assert res.warning is None
        assert "glpat-secret123" not in res.target_display

    def test_allows_matching_trusted_taskdef_push_allow(self, tmp_path):
        td_root = tmp_path / "taskdefs"
        td_dir = td_root / "customdev"
        td_dir.mkdir(parents=True)
        (td_dir / "task.yaml").write_text("push_allow:\n  - git.example.com/team/repo\n")

        res = check_spawn_push_allow(
            "git@git.example.com:team/repo.git",
            taskdef="customdev",
            allow_list="",
            taskdef_paths=[td_root],
        )
        assert res.allowed is True
        assert res.configured is True
        assert res.granted_by == "git.example.com/team/repo"
        assert str(td_dir / "task.yaml") in (res.granted_source or "")

    def test_denies_when_unlisted_and_scrubs_credentials(self):
        res = check_spawn_push_allow(
            "https://oauth2:super-secret@git.example.com/org/other.git",
            taskdef="develop",
            allow_list="gitlab.other.com",
        )
        assert res.allowed is False
        assert res.configured is True
        assert res.push_delivering is True
        assert res.example_entry == "git.example.com/org/other"
        assert res.warning is not None
        assert "super-secret" not in res.warning
        assert "https://git.example.com/org/other.git" in res.warning
        assert "Add 'git.example.com/org/other' to LMER_PUSH_ALLOW_LIST" in res.warning

    def test_tag_only_grant_does_not_authorize_branch_spawn(self):
        res = check_spawn_push_allow(
            "https://git.example.com/org/repo.git",
            taskdef="develop",
            allow_list="git.example.com/org/repo|refs/tags/*",
        )
        assert res.allowed is False
        assert res.configured is True

    def test_unset_allow_list_marks_unconfigured(self):
        res = check_spawn_push_allow(
            "https://git.example.com/org/repo.git",
            taskdef="develop",
            allow_list="",
        )
        assert res.allowed is False
        assert res.configured is False
        assert res.push_delivering is True
        assert "LMER_PUSH_ALLOW_LIST is not set" in (res.warning or "")

    def test_ipv6_target_produces_bracketed_example_entry(self):
        res = check_spawn_push_allow(
            "https://[2001:db8::1]/group/project.git",
            taskdef="develop",
            allow_list="git.example.com",
        )
        assert res.allowed is False
        assert res.example_entry == "[2001:db8::1]/group/project"


class TestCliSpawnPushAllowGate:
    def _run_cli(self, argv, tmp_path, monkeypatch, env_extra=None):
        captured_env: dict = {}
        monkeypatch.chdir(tmp_path)
        env_patch = {
            "LMER_IMAGE": "lmer-test-image:latest",
            "LMER_WORK_REPO": "https://git.example.com/work/repo.git",
            **(env_extra or {}),
        }
        with patch.dict(os.environ, env_patch):
            with _make_main_mocks(captured_env=captured_env):
                with patch(
                    "lmer_cli.cli.resolve.normalize_repo_url",
                    side_effect=lambda raw, *_a, **_kw: (raw, None),
                ), patch(
                    "lmer_cli.cli.create_container",
                    return_value=(0, "fake-container", "lmer-test"),
                ) as mock_create:
                    rc = cli.main(argv)
        return rc, captured_env, mock_create

    def test_refuses_develop_when_configured_allow_list_misses_target(
        self, tmp_path, monkeypatch, capsys
    ):
        rc, _, mock_create = self._run_cli(
            ["develop", "https://git.example.com/org/unlisted.git"],
            tmp_path,
            monkeypatch,
            env_extra={"LMER_PUSH_ALLOW_LIST": "git.example.com/other"},
        )
        out = capsys.readouterr().out
        assert rc == 2
        mock_create.assert_not_called()
        assert "Push target not on allow list" in out
        assert "--allow-unlisted-push" in out

    def test_allow_unlisted_push_proceeds_with_warning_in_env(
        self, tmp_path, monkeypatch, capsys
    ):
        rc, captured_env, mock_create = self._run_cli(
            [
                "develop",
                "https://git.example.com/org/unlisted.git",
                "--allow-unlisted-push",
            ],
            tmp_path,
            monkeypatch,
            env_extra={"LMER_PUSH_ALLOW_LIST": "git.example.com/other"},
        )
        out = capsys.readouterr().out
        assert rc == 0
        mock_create.assert_called_once()
        assert PUSH_ALLOW_WARNING_ENV in captured_env
        assert "git.example.com/org/unlisted" in captured_env[PUSH_ALLOW_WARNING_ENV]
        assert "git.example.com/org/unlisted" in out

    def test_read_only_task_warns_instead_of_refusing(
        self, tmp_path, monkeypatch
    ):
        rc, captured_env, mock_create = self._run_cli(
            ["review", "https://git.example.com/org/unlisted.git"],
            tmp_path,
            monkeypatch,
            env_extra={"LMER_PUSH_ALLOW_LIST": "git.example.com/other"},
        )
        assert rc == 0
        mock_create.assert_called_once()
        assert PUSH_ALLOW_WARNING_ENV in captured_env

    def test_forwards_host_exported_push_allow_list_and_clears_warning(
        self, tmp_path, monkeypatch
    ):
        rc, captured_env, mock_create = self._run_cli(
            ["develop", "https://git.example.com/org/allowed.git"],
            tmp_path,
            monkeypatch,
            env_extra={"LMER_PUSH_ALLOW_LIST": "git.example.com/org/allowed"},
        )
        assert rc == 0
        mock_create.assert_called_once()
        assert captured_env["LMER_PUSH_ALLOW_LIST"] == "git.example.com/org/allowed"
        assert captured_env.get(PUSH_ALLOW_WARNING_ENV) is None


class TestPlatformSpawnPushAllowGate:
    def _config(self, tmp_path, monkeypatch):
        root = tmp_path / "platform"
        monkeypatch.setattr(store, "PLATFORM_DIR", str(root))
        harnesses = tmp_path / "harnesses"
        harnesses.mkdir(exist_ok=True)
        monkeypatch.setenv(HARNESSES_DIR_ENV, str(harnesses))
        clear_user_harness_cache()
        fake = tmp_path / "fake-lmer"
        fake.write_text("#!/bin/sh\nexit 0\n")
        fake.chmod(0o755)
        return cfg.load({"lmer_bin": str(fake)})

    def test_spawn_session_refuses_unlisted_develop_before_creating_state(
        self, tmp_path, monkeypatch
    ):
        config = self._config(tmp_path, monkeypatch)
        monkeypatch.setenv("LMER_PUSH_ALLOW_LIST", "git.example.com/other/repo")
        req = spawn.SpawnRequest(
            taskdef="develop",
            target="https://git.example.com/org/unlisted/-/issues/1",
            repo_url="https://git.example.com/org/unlisted.git",
        )
        with pytest.raises(spawn.SpawnError, match="Push target not on allow list"):
            spawn.spawn_session(config, req)
        assert not (store.platform_dir() / "sessions").exists()

    def test_spawn_session_allows_with_allow_unlisted_push_and_passes_flag(
        self, tmp_path, monkeypatch
    ):
        config = self._config(tmp_path, monkeypatch)
        monkeypatch.setenv("LMER_PUSH_ALLOW_LIST", "git.example.com/other/repo")
        req = spawn.SpawnRequest(
            taskdef="develop",
            target="https://git.example.com/org/unlisted/-/issues/1",
            repo_url="https://git.example.com/org/unlisted.git",
            allow_unlisted_push=True,
        )
        captured: dict = {}

        def fake_popen(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["env"] = kwargs["env"]
            raise OSError("stop before launch")

        monkeypatch.setattr(spawn.subprocess, "Popen", fake_popen)
        with pytest.raises(spawn.SpawnError, match="stop before launch"):
            spawn.spawn_session(config, req)
        assert "--allow-unlisted-push" in captured["cmd"]
        assert "git.example.com/org/unlisted" in captured["env"][PUSH_ALLOW_WARNING_ENV]


class TestStartHookPushWarning:
    def test_check_task_context_surfaces_push_allow_warning(self, monkeypatch, capsys):
        monkeypatch.setenv("LMER_TASK", "review")
        monkeypatch.setenv(
            PUSH_ALLOW_WARNING_ENV,
            "Push target not on allow list: https://oauth2:glpat-secret999@git.example.com/org/r.git",
        )
        check_task_context()
        out = capsys.readouterr().out
        assert "Push allow-list notice:" in out
        assert "glpat-secret999" not in out
        assert "git.example.com/org/r.git" in out
