"""Packaging and resource-resolution tests for ``lmer_cli.resources`` (D3)."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import sys
import types

import pytest

from lmer_cli import resources

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_checkout_resources_resolve_expected_paths(monkeypatch):
    monkeypatch.delenv("LMER_RESOURCES_DIR", raising=False)
    root = resources.resources_root()
    assert root == REPO_ROOT
    assert resources.agents_md_path().is_file()
    assert resources.rules_dir().is_dir()
    assert resources.taskdef_dir().is_dir()
    assert resources.prompts_dir().is_dir()
    assert resources.agent_files_dir().is_dir()
    assert resources.hooks_dir().is_dir()
    assert resources.libexec_dir().is_dir()
    assert resources.lmer_docs_dir().is_dir()
    assert resources.git_askpass_path().is_file()
    assert os.access(resources.git_askpass_path(), os.X_OK)


def test_env_override_takes_precedence_over_checkout(tmp_path, monkeypatch):
    monkeypatch.setenv("LMER_RESOURCES_DIR", str(tmp_path))
    assert resources.resources_root() == tmp_path
    assert resources.taskdef_dir() == tmp_path / "taskdef"


def test_wheel_and_legacy_fallback_order(tmp_path, monkeypatch):
    monkeypatch.delenv("LMER_RESOURCES_DIR", raising=False)
    monkeypatch.setattr(resources, "_checkout_root", lambda: None)
    wheel_dir = tmp_path / "wheel_resources"
    wheel_dir.mkdir()
    legacy_dir = tmp_path / "legacy_global"
    legacy_dir.mkdir()

    monkeypatch.setattr(resources, "_wheel_resources_dir", lambda: wheel_dir)
    monkeypatch.setattr(resources, "_LEGACY_GLOBAL_ROOT", legacy_dir)
    assert resources.resources_root() == wheel_dir

    monkeypatch.setattr(resources, "_wheel_resources_dir", lambda: None)
    assert resources.resources_root() == legacy_dir

    monkeypatch.setattr(resources, "_LEGACY_GLOBAL_ROOT", tmp_path / "missing_global")
    with pytest.raises(FileNotFoundError, match="LMER_RESOURCES_DIR"):
        resources.resources_root()


def test_setup_build_py_copies_resources_and_preserves_permissions(tmp_path, monkeypatch):
    """Verify ``setup._copy_resources`` bundles lmer_resources with execute bits intact."""
    fake_setuptools = types.ModuleType("setuptools")
    fake_setuptools.setup = lambda **_kwargs: None
    fake_command = types.ModuleType("setuptools.command")
    fake_build_py_mod = types.ModuleType("setuptools.command.build_py")

    class _FakeBuildPy:
        def __init__(self) -> None:
            self.editable_mode = False
            self.build_lib = ""

        def run(self) -> None:
            pass

    fake_build_py_mod.build_py = _FakeBuildPy
    fake_command.build_py = fake_build_py_mod
    fake_sdist_mod = types.ModuleType("setuptools.command.sdist")
    fake_sdist_mod.sdist = type("_FakeSdist", (), {})
    fake_command.sdist = fake_sdist_mod
    fake_setuptools.command = fake_command

    monkeypatch.setitem(sys.modules, "setuptools", fake_setuptools)
    monkeypatch.setitem(sys.modules, "setuptools.command", fake_command)
    monkeypatch.setitem(sys.modules, "setuptools.command.build_py", fake_build_py_mod)
    monkeypatch.setitem(sys.modules, "setuptools.command.sdist", fake_sdist_mod)

    spec = importlib.util.spec_from_file_location("lmer_setup_test", REPO_ROOT / "setup.py")
    assert spec is not None and spec.loader is not None
    setup_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(setup_mod)

    build_lib = tmp_path / "build_lib"
    setup_mod._copy_resources(REPO_ROOT, build_lib)

    pkg = build_lib / "lmer_resources"
    assert (pkg / "__init__.py").is_file()
    assert (pkg / "AGENTS.md").is_file()
    askpass = pkg / "bin" / "lmer-git-askpass"
    assert askpass.is_file()
    assert os.access(askpass, os.X_OK)
    assert (pkg / "rules" / "git.md").is_file()
    assert (pkg / "taskdef" / "base-task.jinja2").is_file()
    assert (pkg / "prompts" / "non-interactive.md").is_file()
    assert (pkg / "agent-files" / "claude" / "settings.json").is_file()
    assert (pkg / "hooks" / "install.sh").is_file()
    assert (pkg / "libexec" / "claude-runner.sh").is_file()
    assert (pkg / "lmer-docs").is_dir()
    assert not list(pkg.rglob("__pycache__"))
    assert not list(pkg.rglob("*.pyc"))
