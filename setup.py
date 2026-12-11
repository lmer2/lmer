"""Build helper for bundling top-level ``lmer`` resources into wheels."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil

from setuptools import setup
from setuptools.command.build_py import build_py as _build_py
from setuptools.command.sdist import sdist as _sdist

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

_UI_BUNDLE_DIR = "ui-bundle"
_UI_STAMP = "lmer-ui-bundle.json"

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


def _load_dist_ui_tools(repo_root: Path):
    """``ci/check_dist_ui.py``, which owns the digests; ``None`` without it."""
    path = repo_root / "ci" / "check_dist_ui.py"
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("lmer_check_dist_ui", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _ui_bundle_refusal(repo_root: Path, version: str) -> str | None:
    """Why ``ui-bundle/`` must not be packaged into this build, or ``None`` to package it.

    It must be stamped for this version, hold exactly what its stamp's digest
    says, and, where the UI sources are present (a checkout), have been built
    from exactly those sources. An sdist carries no ``web/``, and its stamp is
    taken as is. So a bundle a developer built before changing or pulling
    ``web/`` is never shipped, and nor is one built for another version.
    """
    bundle = repo_root / _UI_BUNDLE_DIR
    stamp_path = bundle / _UI_STAMP
    if not stamp_path.is_file():
        return "it has no stamp"
    tools = _load_dist_ui_tools(repo_root)
    if tools is None:
        return "ci/check_dist_ui.py is missing"
    try:
        stamp = json.loads(stamp_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "its stamp is unreadable"
    if not isinstance(stamp, dict):
        return "its stamp is not an object"
    if stamp.get("version") != version:
        return f"it is for version {stamp.get('version')!r}, this build is {version!r}"
    if not (bundle / "index.html").is_file() or stamp.get("digest") != tools.dir_digest(bundle):
        return "its files do not match its stamp"
    web = repo_root / "web"
    if web.is_dir() and stamp.get("web") != tools.web_sources_digest(web):
        return "it was built from other web/ sources than this tree's"
    return None


def _copy_ui_bundle(repo_root: Path, build_lib: Path, version: str) -> bool:
    """Package the control UI ``ci/build_ui_bundle.py`` built, if it is this tree's (issue 798).

    The build dir's previous copy goes first: setuptools reuses ``build/lib``,
    so a UI packaged once would otherwise outlive the bundle it came from.
    """
    target = build_lib / "lmer_resources" / "ui"
    if target.exists():
        shutil.rmtree(target)
    if not (repo_root / _UI_BUNDLE_DIR).is_dir():
        return False
    refusal = _ui_bundle_refusal(repo_root, version)
    if refusal:
        print(f"lmer: not packaging {_UI_BUNDLE_DIR}/: {refusal}")
        return False
    _copy_tree(repo_root / _UI_BUNDLE_DIR, target)
    return True


def _prune_refused_bundle(repo_root: Path, release_tree: Path, version: str) -> None:
    """Remove ``ui-bundle/`` from an sdist's release tree unless it is this tree's."""
    if not (repo_root / _UI_BUNDLE_DIR).is_dir():
        return
    refusal = _ui_bundle_refusal(repo_root, version)
    if refusal:
        print(f"lmer: leaving {_UI_BUNDLE_DIR}/ out of the sdist: {refusal}")
        shutil.rmtree(release_tree / _UI_BUNDLE_DIR, ignore_errors=True)


class BuildPyWithResources(_build_py):
    """Extend setuptools ``build_py`` to bundle ``lmer_resources`` into wheels."""

    def run(self) -> None:
        super().run()
        if getattr(self, "editable_mode", False):
            return
        repo_root = Path(__file__).resolve().parent
        _copy_resources(repo_root, Path(self.build_lib))
        _copy_ui_bundle(repo_root, Path(self.build_lib), self.distribution.get_version())


class SdistWithCheckedUI(_sdist):
    """Leave a refused ``ui-bundle/`` out of the sdist.

    A wheel built from an sdist has no ``web/`` to check the bundle against, so
    the check that the bundle is this tree's has to happen here, while it can.
    """

    def make_release_tree(self, base_dir, files) -> None:
        super().make_release_tree(base_dir, files)
        _prune_refused_bundle(Path(__file__).resolve().parent, Path(base_dir),
                              self.distribution.get_version())


setup(cmdclass={"build_py": BuildPyWithResources, "sdist": SdistWithCheckedUI})
