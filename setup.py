"""Build helper for bundling top-level ``lmer`` resources into wheels."""

from __future__ import annotations

import os
from pathlib import Path
import shutil

from setuptools import setup
from setuptools.command.build_py import build_py as _build_py

_RESOURCE_FILES: tuple[tuple[str, str], ...] = (
    ("AGENTS.md", "AGENTS.md"),
    ("bin/lmer-git-askpass", "bin/lmer-git-askpass"),
)

_RESOURCE_DIRS: tuple[str, ...] = (
    "rules",
    "taskdef",
    "prompts",
    "agent-files",
    "hooks",
    "libexec",
    "lmer-docs",
)

_SKIP_NAMES = {"__pycache__", ".pytest_cache", ".DS_Store", ".git", ".mypy_cache"}
_SKIP_SUFFIXES = (".pyc", ".pyo")


def _should_skip(name: str) -> bool:
    return name in _SKIP_NAMES or name.endswith(_SKIP_SUFFIXES)


def _copy_tree(src_dir: Path, dst_dir: Path) -> None:
    if not src_dir.is_dir():
        return
    for root, dirs, files in os.walk(src_dir):
        dirs[:] = sorted(d for d in dirs if not _should_skip(d))
        rel = Path(root).relative_to(src_dir)
        target_root = dst_dir / rel
        target_root.mkdir(parents=True, exist_ok=True)
        for filename in sorted(files):
            if _should_skip(filename):
                continue
            src_file = Path(root) / filename
            if src_file.is_symlink() and not src_file.exists():
                continue
            shutil.copy2(src_file, target_root / filename)


def _copy_resources(repo_root: Path, build_lib: Path) -> None:
    pkg_dir = build_lib / "lmer_resources"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    init_file = pkg_dir / "__init__.py"
    if not init_file.exists():
        init_file.write_text(
            '"""Bundled static resources shipped inside the lmer wheel."""\n',
            encoding="utf-8",
        )

    for src_rel, dst_rel in _RESOURCE_FILES:
        src_path = repo_root / src_rel
        if src_path.is_file():
            dst_path = pkg_dir / dst_rel
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_path, dst_path)

    for dir_name in _RESOURCE_DIRS:
        _copy_tree(repo_root / dir_name, pkg_dir / dir_name)


class BuildPyWithResources(_build_py):
    """Extend setuptools ``build_py`` to bundle ``lmer_resources`` into wheels."""

    def run(self) -> None:
        super().run()
        if getattr(self, "editable_mode", False):
            return
        repo_root = Path(__file__).resolve().parent
        _copy_resources(repo_root, Path(self.build_lib))


setup(cmdclass={"build_py": BuildPyWithResources})
