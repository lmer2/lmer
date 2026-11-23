"""Tests for portable bin/ script shebangs and venv bootstrap (#560)."""

import importlib.machinery
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

from lmer_cli import venv_bootstrap

REPO_ROOT = Path(__file__).resolve().parent.parent
BIN_SCRIPTS = (
    "gate-check",
    "gate-commit",
    "gate-push",
    "gate-checkpoint",
    "gitlab-pipeline",
)


class TestPortableShebangs:
    @pytest.mark.parametrize("name", BIN_SCRIPTS)
    def test_bin_script_uses_env_python_shebang_and_is_executable(self, name):
        script = REPO_ROOT / "bin" / name
        assert script.is_file()
        assert os.access(script, os.X_OK)
        first_line = script.read_text(encoding="utf-8").splitlines()[0]
        assert first_line == "#!/usr/bin/env python3"
        assert "/Agents/global" not in first_line

    @pytest.mark.parametrize("name", BIN_SCRIPTS)
    def test_bin_script_direct_help_runs_cleanly(self, name):
        script = REPO_ROOT / "bin" / name
        env = {**os.environ}
        env.pop("_LMER_VENV_REEXEC", None)
        proc = subprocess.run(
            [str(script), "--help"],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc.returncode == 0, proc.stderr

    def test_module_import_does_not_reexec(self, monkeypatch):
        called = False

        def fail_execv(*_args, **_kwargs):
            nonlocal called
            called = True
            raise AssertionError("execv must not run when importing script as module")

        monkeypatch.setattr(os, "execv", fail_execv)
        path = REPO_ROOT / "bin" / "gate-push"
        loader = importlib.machinery.SourceFileLoader("gate_push_test_import", str(path))
        spec = importlib.util.spec_from_loader("gate_push_test_import", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        assert hasattr(mod, "gate_push")
        assert called is False


class TestVenvResolution:
    def _make_exec_file(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(0o755)

    def test_finds_local_repo_venv(self, tmp_path, monkeypatch):
        monkeypatch.delenv("LMER_PYTHON", raising=False)
        repo = tmp_path / "repo"
        script = repo / "bin" / "gate-check"
        self._make_exec_file(script)
        py = repo / ".venv" / "bin" / "python3"
        self._make_exec_file(py)
        assert venv_bootstrap.find_repo_venv_python(str(script)) == str(py)

    def test_resolves_main_repo_venv_from_git_worktree(self, tmp_path, monkeypatch):
        monkeypatch.delenv("LMER_PYTHON", raising=False)
        main_repo = tmp_path / "main"
        git_wt = main_repo / ".git" / "worktrees" / "wt1"
        git_wt.mkdir(parents=True)
        (git_wt / "commondir").write_text("../..\n")
        py = main_repo / ".venv" / "bin" / "python3"
        self._make_exec_file(py)

        wt_repo = main_repo / ".worktrees" / "wt1"
        wt_repo.mkdir(parents=True)
        (wt_repo / ".git").write_text(f"gitdir: {git_wt}\n")
        script = wt_repo / "bin" / "gate-check"
        self._make_exec_file(script)

        assert venv_bootstrap.find_repo_venv_python(str(script)) == str(py)

    def test_skips_broken_symlink_venv_and_uses_lmer_python(self, tmp_path, monkeypatch):
        repo = tmp_path / "repo"
        script = repo / "bin" / "gate-check"
        self._make_exec_file(script)
        broken = repo / ".venv" / "bin" / "python3"
        broken.parent.mkdir(parents=True)
        broken.symlink_to("/nonexistent/host/python3")

        fallback_py = tmp_path / "container-venv" / "bin" / "python3"
        self._make_exec_file(fallback_py)
        monkeypatch.setenv("LMER_PYTHON", str(fallback_py))

        assert venv_bootstrap.find_repo_venv_python(str(script)) == str(fallback_py)

    def test_ensure_repo_venv_noop_when_already_in_target_prefix(self, tmp_path, monkeypatch):
        repo = tmp_path / "repo"
        script = repo / "bin" / "gate-check"
        self._make_exec_file(script)
        py = repo / ".venv" / "bin" / "python3"
        self._make_exec_file(py)
        monkeypatch.setattr(sys, "prefix", str(repo / ".venv"))
        monkeypatch.delenv("_LMER_VENV_REEXEC", raising=False)
        monkeypatch.setattr(
            os, "execv", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("unexpected execv"))
        )
        venv_bootstrap.ensure_repo_venv(str(script))
