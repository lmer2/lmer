"""Tests for spawn-time push allow-list verification (#196)."""

import json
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

    @pytest.mark.parametrize(
        "taskdef,entry",
        [
            # The review's table (MR !500): every row names the repository, so
            # the launch must start whatever refs the entry limits it to.
            ("develop", "gitlab.example.com/group/project|refs/heads/lmer/*"),
            ("develop", "gitlab.example.com/group/project|refs/heads/fix/*"),
            ("release", "gitlab.example.com/group/project|refs/tags/*"),
            ("develop", "gitlab.example.com/group/project|refs/heads/main"),
        ],
    )
    def test_ref_limited_grant_allows_launch_with_advisory(self, taskdef, entry):
        res = check_spawn_push_allow(
            "https://gitlab.example.com/group/project.git",
            taskdef=taskdef,
            allow_list=entry,
        )
        assert res.allowed is True
        assert res.granted_by == entry
        ref_pattern = entry.split("|", 1)[1]
        assert res.warning is not None
        assert ref_pattern in res.warning
        assert "gate-push will refuse" in res.warning

    def test_branch_wide_grant_has_no_advisory_even_beside_a_limited_one(self):
        res = check_spawn_push_allow(
            "https://gitlab.example.com/group/project.git",
            taskdef="release",
            allow_list=(
                "gitlab.example.com/group/project|refs/tags/*,"
                "gitlab.example.com/group/project"
            ),
        )
        assert res.allowed is True
        assert res.granted_by == "gitlab.example.com/group/project"
        assert res.warning is None

    def test_ref_limited_grant_for_another_repo_still_refuses(self):
        res = check_spawn_push_allow(
            "https://gitlab.example.com/group/project.git",
            taskdef="develop",
            allow_list="gitlab.example.com/group/other|refs/tags/*",
        )
        assert res.allowed is False
        assert res.configured is True

    def test_malformed_entry_never_grants_at_spawn(self):
        res = check_spawn_push_allow(
            "https://gitlab.example.com/group/project.git",
            taskdef="develop",
            allow_list="gitlab.example.com/group/project|a|b",
        )
        assert res.allowed is False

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


class TestPushDeliveryDeclaration:
    def _taskdef(self, tmp_path, name, body):
        root = tmp_path / "taskdefs"
        (root / name).mkdir(parents=True)
        (root / name / "task.yaml").write_text(body)
        return root

    def test_declared_true_makes_unknown_name_push_delivering(self, tmp_path):
        root = self._taskdef(tmp_path, "implement", "push_delivery: true\n")
        assert push_allow.task_delivers_push("implement", [root]) is True
        res = check_spawn_push_allow(
            "https://git.example.com/org/repo.git",
            taskdef="implement",
            allow_list="git.example.com/other",
            taskdef_paths=[root],
        )
        assert res.push_delivering is True
        assert res.allowed is False

    def test_declared_false_opts_out_a_canonical_name(self, tmp_path):
        root = self._taskdef(tmp_path, "develop", "push_delivery: false\n")
        assert push_allow.task_delivers_push("develop", [root]) is False

    def test_non_boolean_declaration_falls_back_to_names(self, tmp_path):
        root = self._taskdef(tmp_path, "develop", "push_delivery: 'no'\n")
        assert push_allow.task_delivers_push("develop", [root]) is True
        root2 = self._taskdef(tmp_path / "b", "implement", "push_delivery: 1\n")
        assert push_allow.task_delivers_push("implement", [root2]) is False

    def test_undeclared_uses_canonical_names(self):
        assert push_allow.task_delivers_push("followup", []) is True
        assert push_allow.task_delivers_push("review", []) is False

    def test_shipped_release_taskdef_declares_push_delivery(self):
        # This checkout's taskdef tree, not builtin_taskdef_root(): that may
        # resolve to an installed copy that predates the change under test.
        repo_taskdefs = Path(__file__).resolve().parents[1] / "taskdef"
        data, _ = push_allow._load_trusted_manifest("release", [repo_taskdefs])
        assert data is not None
        assert data.get(push_allow.PUSH_DELIVERY_KEY) is True


class TestCurrentEnvValue:
    def test_file_default_is_reread_from_the_file(self, tmp_path, monkeypatch):
        from lmer_cli import env_sources

        env_file = tmp_path / ".env"
        env_file.write_text("LMER_PUSH_ALLOW_LIST=git.example.com/old\n")
        monkeypatch.setenv("LMER_PUSH_ALLOW_LIST", "git.example.com/old")
        monkeypatch.delenv(env_sources.DEFAULT_SOURCES_ENV, raising=False)
        env_sources.remember_env_defaults({"LMER_PUSH_ALLOW_LIST": ".env (test)"})
        env_file.write_text("LMER_PUSH_ALLOW_LIST=git.example.com/new\n")
        candidates = [("test", env_file)]
        assert env_sources.current_env_value(
            "LMER_PUSH_ALLOW_LIST", candidates
        ) == "git.example.com/new"
        env_file.write_text("OTHER=1\n")
        assert env_sources.current_env_value(
            "LMER_PUSH_ALLOW_LIST", candidates
        ) is None

    def test_export_keeps_precedence(self, tmp_path, monkeypatch):
        from lmer_cli import env_sources

        env_file = tmp_path / ".env"
        env_file.write_text("LMER_PUSH_ALLOW_LIST=git.example.com/file\n")
        monkeypatch.delenv(env_sources.DEFAULT_SOURCES_ENV, raising=False)
        monkeypatch.setenv("LMER_PUSH_ALLOW_LIST", "git.example.com/exported")
        assert env_sources.current_env_value(
            "LMER_PUSH_ALLOW_LIST", [("test", env_file)]
        ) == "git.example.com/exported"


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


    def test_daemon_file_default_is_reread_from_env_file(
        self, tmp_path, monkeypatch
    ):
        """A value the platform daemon took from .env at startup must not pin
        the list: the file as it is now decides, for the check and the
        container copy alike (review of MR !500)."""
        from lmer_cli import env_sources

        (tmp_path / ".env").write_text(
            "LMER_PUSH_ALLOW_LIST=git.example.com/org/allowed\n"
        )
        stale = "git.example.com/other"
        sources = json.dumps({
            "LMER_PUSH_ALLOW_LIST": [
                ".env (lmer state dir)", env_sources._digest(stale)
            ]
        })
        rc, captured_env, mock_create = self._run_cli(
            ["develop", "https://git.example.com/org/allowed.git"],
            tmp_path,
            monkeypatch,
            env_extra={
                "LMER_PUSH_ALLOW_LIST": stale,
                env_sources.DEFAULT_SOURCES_ENV: sources,
            },
        )
        assert rc == 0
        mock_create.assert_called_once()
        assert captured_env["LMER_PUSH_ALLOW_LIST"] == "git.example.com/org/allowed"

    def test_ref_limited_grant_starts_with_notice(self, tmp_path, monkeypatch):
        rc, captured_env, mock_create = self._run_cli(
            ["develop", "https://git.example.com/org/repo.git"],
            tmp_path,
            monkeypatch,
            env_extra={"LMER_PUSH_ALLOW_LIST": "git.example.com/org/repo|refs/heads/main"},
        )
        assert rc == 0
        mock_create.assert_called_once()
        assert "refs/heads/main" in captured_env[PUSH_ALLOW_WARNING_ENV]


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


    def test_platform_refusal_names_the_override(self, tmp_path, monkeypatch):
        config = self._config(tmp_path, monkeypatch)
        monkeypatch.setenv("LMER_PUSH_ALLOW_LIST", "git.example.com/other/repo")
        req = spawn.SpawnRequest(
            taskdef="develop",
            target="https://git.example.com/org/unlisted/-/issues/1",
            repo_url="https://git.example.com/org/unlisted.git",
        )
        with pytest.raises(spawn.SpawnError, match="allow_unlisted_push"):
            spawn.spawn_session(config, req)

    def test_platform_check_rereads_env_file_default(self, tmp_path, monkeypatch):
        """The daemon's startup copy must not decide the platform check."""
        from lmer_cli import env_sources

        config = self._config(tmp_path, monkeypatch)
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".env").write_text(
            "LMER_PUSH_ALLOW_LIST=git.example.com/org/unlisted\n"
        )
        monkeypatch.setenv("LMER_PUSH_ALLOW_LIST", "git.example.com/other/repo")
        monkeypatch.delenv(env_sources.DEFAULT_SOURCES_ENV, raising=False)
        env_sources.remember_env_defaults(
            {"LMER_PUSH_ALLOW_LIST": ".env (working directory)"}
        )
        req = spawn.SpawnRequest(
            taskdef="develop",
            target="https://git.example.com/org/unlisted/-/issues/1",
            repo_url="https://git.example.com/org/unlisted.git",
        )
        monkeypatch.setattr(
            spawn.subprocess, "Popen",
            lambda *a, **k: (_ for _ in ()).throw(OSError("stop before launch")),
        )
        # Past the allow-list check (which would raise "not on allow list").
        with pytest.raises(spawn.SpawnError, match="stop before launch"):
            spawn.spawn_session(config, req)

    def test_flag_is_reserved_in_extra_args(self, tmp_path, monkeypatch):
        config = self._config(tmp_path, monkeypatch)
        req = spawn.SpawnRequest(
            taskdef="develop",
            target="https://git.example.com/org/unlisted/-/issues/1",
            repo_url="https://git.example.com/org/unlisted.git",
            extra_args=("--allow-unlisted-push",),
        )
        with pytest.raises(spawn.SpawnError, match="not allowed in extra_args"):
            spawn.spawn_session(config, req)

    def test_non_boolean_override_is_refused(self, tmp_path, monkeypatch):
        config = self._config(tmp_path, monkeypatch)
        req = spawn.SpawnRequest(
            taskdef="develop",
            target="https://git.example.com/org/unlisted/-/issues/1",
            repo_url="https://git.example.com/org/unlisted.git",
            allow_unlisted_push="false",
        )
        with pytest.raises(spawn.SpawnError, match="allow_unlisted_push must be"):
            spawn.spawn_session(config, req)

    def test_resume_and_answer_requests_carry_a_boolean_override(self):
        from lmer_platform.answer import AnswerError, AnswerRequest
        from lmer_platform.resume import ResumeError, ResumeRequest

        resumed = ResumeRequest(
            host="h", project="p", slug="s", allow_unlisted_push=True
        ).validate()
        assert resumed.allow_unlisted_push is True
        answered = AnswerRequest(
            host="h", project="p", slug="s", answer="ok", allow_unlisted_push=True
        ).validate()
        assert answered.allow_unlisted_push is True
        with pytest.raises(ResumeError):
            ResumeRequest(
                host="h", project="p", slug="s", allow_unlisted_push="yes"
            ).validate()
        with pytest.raises(AnswerError):
            AnswerRequest(
                host="h", project="p", slug="s", answer="ok",
                allow_unlisted_push="yes",
            ).validate()

    def test_platform_spawn_cli_accepts_override(self):
        from lmer_platform import daemon

        args = daemon.build_arg_parser().parse_args(
            ["spawn", "develop", "t", "--allow-unlisted-push"]
        )
        assert args.allow_unlisted_push is True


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
