"""Portable virtual-environment bootstrap for ``bin/`` scripts (issue #560)."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Optional

_REEXEC_GUARD_ENV = "_LMER_VENV_REEXEC"


def _worktree_main_repo_root(repo_root: Path) -> Optional[Path]:
    """Return the main checkout root when *repo_root* is a linked worktree."""
    dot_git = repo_root / ".git"
    if not dot_git.is_file():
        return None
    try:
        content = dot_git.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not content.startswith("gitdir:"):
        return None
    raw_gitdir = content.split(":", 1)[1].strip()
    gitdir = Path(raw_gitdir)
    if not gitdir.is_absolute():
        gitdir = repo_root / gitdir
    gitdir = gitdir.resolve()
    commondir_file = gitdir / "commondir"
    if commondir_file.is_file():
        try:
            rel_common = commondir_file.read_text(encoding="utf-8").strip()
            return (gitdir / rel_common).resolve().parent
        except OSError:
            pass
    if gitdir.parent.name == "worktrees":
        return gitdir.parent.parent.parent
    return None


def _usable_venv_python(venv_dir: Path) -> Optional[str]:
    """Return a working Python binary under *venv_dir*, skipping broken symlinks."""
    for name in ("python3", "python"):
        candidate = venv_dir / "bin" / name
        candidate_str = str(candidate)
        if os.path.exists(candidate_str) and os.access(candidate_str, os.X_OK):
            return candidate_str
    return None


def find_repo_venv_python(script_file: str) -> Optional[str]:
    """Find the preferred usable venv interpreter for a script in ``bin/``.

    Search order:
      1. ``<repo_root>/.venv`` beside the invoking script.
      2. Main checkout ``.venv`` when invoked from a linked git worktree.
      3. Venv owning ``$LMER_PYTHON``, when set.
      4. Container default ``/Agents/global/.venv``.
    """
    repo_root = Path(script_file).resolve().parent.parent
    candidates: list[Path] = [repo_root / ".venv"]
    main_root = _worktree_main_repo_root(repo_root)
    if main_root is not None:
        candidates.append(main_root / ".venv")
    lmer_python = (os.environ.get("LMER_PYTHON") or "").strip()
    if lmer_python:
        candidates.append(Path(lmer_python).parent.parent)
    candidates.append(Path("/Agents/global/.venv"))

    seen: set[Path] = set()
    for venv_dir in candidates:
        normalized = Path(os.path.abspath(str(venv_dir)))
        if normalized in seen:
            continue
        seen.add(normalized)
        python_bin = _usable_venv_python(venv_dir)
        if python_bin is not None:
            return python_bin
    return None


def ensure_repo_venv(script_file: str) -> None:
    """Re-exec *script_file* inside the discovered lmer venv when needed."""
    if os.environ.get(_REEXEC_GUARD_ENV) == "1":
        return
    target = find_repo_venv_python(script_file)
    if target is None:
        return
    target_venv = os.path.abspath(os.path.dirname(os.path.dirname(target)))
    if os.path.abspath(sys.prefix) == target_venv:
        return
    os.environ[_REEXEC_GUARD_ENV] = "1"
    try:
        os.execv(target, [target, *sys.argv])
    except OSError:
        return
