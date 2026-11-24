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


def _fake_python(path: Path, exit_code: int) -> Path:
    """Write a stand-in interpreter whose import probe exits with *exit_code*."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\nexit {exit_code}\n")
    path.chmod(0o755)
    return path


@pytest.fixture
def isolated_bootstrap(tmp_path, monkeypatch):
    """Hide every ambient candidate: no LMER_PYTHON, no container venv, no lmer on PATH."""
    monkeypatch.delenv("LMER_PYTHON", raising=False)
    monkeypatch.delenv("_LMER_VENV_REEXEC", raising=False)
    monkeypatch.setattr(venv_bootstrap, "CONTAINER_VENV", tmp_path / "no-container-venv")
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    repo = tmp_path / "repo"
    script = repo / "bin" / "gate-check"
    script.parent.mkdir(parents=True)
    script.write_text("#!/usr/bin/env python3\n")
    script.chmod(0o755)
    return script


class TestProbedSelection:
    """A venv is chosen because it can import the script's modules, not because it exists."""

    def test_skips_existing_venv_that_cannot_import(self, tmp_path, monkeypatch, isolated_bootstrap):
        script = isolated_bootstrap
        _fake_python(script.parent.parent / ".venv" / "bin" / "python3", exit_code=1)
        good = _fake_python(tmp_path / "container" / "bin" / "python3", exit_code=0)
        monkeypatch.setenv("LMER_PYTHON", str(good))
        assert venv_bootstrap.find_repo_venv_python(str(script)) == str(good)

    def test_returns_none_when_no_candidate_can_import(self, isolated_bootstrap):
        script = isolated_bootstrap
        _fake_python(script.parent.parent / ".venv" / "bin" / "python3", exit_code=1)
        assert venv_bootstrap.find_repo_venv_python(str(script)) is None

    def test_bare_lmer_python_name_resolved_on_path(self, tmp_path, monkeypatch, isolated_bootstrap):
        script = isolated_bootstrap
        bindir = tmp_path / "path-bin"
        good = _fake_python(bindir / "python3", exit_code=0)
        monkeypatch.setenv("PATH", str(bindir))
        monkeypatch.setenv("LMER_PYTHON", "python3")
        assert venv_bootstrap.find_repo_venv_python(str(script)) == str(good)

    def test_probe_imports_with_checkout_src_on_path(self, tmp_path):
        src = tmp_path / "repo" / "src"
        (src / "probe_pkg_560").mkdir(parents=True)
        (src / "probe_pkg_560" / "__init__.py").write_text("")
        assert venv_bootstrap.interpreter_can_import(sys.executable, "probe_pkg_560", str(src))
        assert not venv_bootstrap.interpreter_can_import(
            sys.executable, "probe_pkg_560_missing", str(src)
        )


class TestUvToolHostInstall:
    """#560 reporter's host: ``uv tool install --editable ~/Agents/global``, no checkout .venv."""

    def _uv_tool_layout(self, tmp_path: Path) -> tuple[Path, Path]:
        tool_bin = tmp_path / "home" / ".local" / "share" / "uv" / "tools" / "lmer" / "bin"
        tool_python = _fake_python(tool_bin / "python", exit_code=0)
        tool_lmer = tool_bin / "lmer"
        tool_lmer.write_text(f"#!{tool_python}\nfrom lmer_cli.cli import main\nmain()\n")
        tool_lmer.chmod(0o755)
        local_bin = tmp_path / "home" / ".local" / "bin"
        local_bin.mkdir(parents=True)
        (local_bin / "lmer").symlink_to(tool_lmer)
        return local_bin, tool_python

    def test_resolves_uv_tool_interpreter_from_lmer_on_path(self, tmp_path, monkeypatch, isolated_bootstrap):
        script = isolated_bootstrap
        local_bin, tool_python = self._uv_tool_layout(tmp_path)
        monkeypatch.setenv("PATH", str(local_bin))
        assert venv_bootstrap.find_repo_venv_python(str(script)) == str(tool_python)

    def test_falls_back_to_sibling_python_without_usable_shebang(self, tmp_path, monkeypatch, isolated_bootstrap):
        script = isolated_bootstrap
        local_bin, _tool_python = self._uv_tool_layout(tmp_path)
        tool_bin = (local_bin / "lmer").resolve().parent
        (tool_bin / "lmer").write_text("#!/nonexistent/python\n")
        sibling = _fake_python(tool_bin / "python3", exit_code=0)
        monkeypatch.setenv("PATH", str(local_bin))
        assert venv_bootstrap.find_repo_venv_python(str(script)) == str(sibling)

    def test_ensure_repo_venv_reexecs_into_uv_tool_python(self, tmp_path, monkeypatch, isolated_bootstrap):
        script = isolated_bootstrap
        local_bin, tool_python = self._uv_tool_layout(tmp_path)
        monkeypatch.setenv("PATH", str(local_bin))
        monkeypatch.setattr(venv_bootstrap, "_current_interpreter_can_import", lambda _m: False)
        calls = []

        def fake_execv(path, argv):
            calls.append((path, argv, os.environ.get("_LMER_VENV_REEXEC")))
            raise SystemExit(0)

        monkeypatch.setattr(os, "execv", fake_execv)
        with pytest.raises(SystemExit):
            venv_bootstrap.ensure_repo_venv(str(script))
        assert calls and calls[0][0] == str(tool_python)
        assert calls[0][2] == "1"


class TestEnsureRepoVenvFallback:
    def test_no_reexec_when_current_interpreter_can_import(self, monkeypatch, isolated_bootstrap):
        script = isolated_bootstrap
        _fake_python(script.parent.parent / ".venv" / "bin" / "python3", exit_code=0)
        monkeypatch.setattr(
            os, "execv", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("unexpected execv"))
        )
        venv_bootstrap.ensure_repo_venv(str(script), probe_module="json")

    def test_keeps_current_interpreter_when_nothing_passes(self, monkeypatch, isolated_bootstrap):
        script = isolated_bootstrap
        _fake_python(script.parent.parent / ".venv" / "bin" / "python3", exit_code=1)
        monkeypatch.setattr(venv_bootstrap, "_current_interpreter_can_import", lambda _m: False)
        monkeypatch.setattr(
            os, "execv", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("unexpected execv"))
        )
        venv_bootstrap.ensure_repo_venv(str(script))
        assert "_LMER_VENV_REEXEC" not in os.environ

    def test_tries_next_candidate_when_exec_fails(self, tmp_path, monkeypatch, isolated_bootstrap):
        script = isolated_bootstrap
        first = _fake_python(script.parent.parent / ".venv" / "bin" / "python3", exit_code=0)
        second = _fake_python(tmp_path / "other" / "bin" / "python3", exit_code=0)
        monkeypatch.setenv("LMER_PYTHON", str(second))
        monkeypatch.setattr(venv_bootstrap, "_current_interpreter_can_import", lambda _m: False)
        tried = []

        def fake_execv(path, _argv):
            tried.append(path)
            if path == str(first):
                raise OSError("exec format error")
            raise SystemExit(0)

        monkeypatch.setattr(os, "execv", fake_execv)
        with pytest.raises(SystemExit):
            venv_bootstrap.ensure_repo_venv(str(script))
        assert tried == [str(first), str(second)]

    def test_reexec_guard_is_cleared_for_child_processes(self, monkeypatch, isolated_bootstrap):
        monkeypatch.setenv("_LMER_VENV_REEXEC", "1")
        venv_bootstrap.ensure_repo_venv(str(isolated_bootstrap))
        assert "_LMER_VENV_REEXEC" not in os.environ


def test_broken_checkout_venv_falls_back_end_to_end(tmp_path):
    """Reviewer repro: a checkout .venv without deps must not be re-exec'd into.

    The script is launched by an interpreter that lacks ``yaml`` (a bare
    ``--without-pip`` venv); the checkout's ``.venv`` is equally bare.
    ``LMER_PYTHON`` names the test interpreter, which has every dependency.
    """
    repo = tmp_path / "repo"
    (repo / "bin").mkdir(parents=True)
    (repo / "src").symlink_to(REPO_ROOT / "src")
    script = repo / "bin" / "gate-check"
    script.write_text((REPO_ROOT / "bin" / "gate-check").read_text(encoding="utf-8"))
    script.chmod(0o755)

    for venv_dir in (repo / ".venv", tmp_path / "bare"):
        subprocess.run(
            [sys.executable, "-m", "venv", "--without-pip", str(venv_dir)],
            check=True,
            capture_output=True,
        )
    bare_python = tmp_path / "bare" / "bin" / "python3"
    missing = subprocess.run(
        [str(bare_python), "-c", "import yaml"], capture_output=True, check=False
    )
    if missing.returncode == 0:
        pytest.skip("base interpreter ships yaml; cannot build a dependency-less venv")

    env = {**os.environ, "LMER_PYTHON": sys.executable}
    env.pop("_LMER_VENV_REEXEC", None)
    env.pop("PYTHONPATH", None)
    proc = subprocess.run(
        [str(bare_python), str(script), "--help"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert "ModuleNotFoundError" not in proc.stderr
