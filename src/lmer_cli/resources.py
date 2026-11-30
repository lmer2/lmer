"""Locate bundled or checkout ``lmer`` static resources without hardcoding ``/Agents/global``.

Resolution order for :func:`resources_root`:

1. ``LMER_RESOURCES_DIR`` environment override (when non-empty).
2. Active source / editable checkout root (``pyproject.toml`` with
   ``project.name == "lmer"`` above this module).
3. Installed wheel data package (``importlib.resources.files("lmer_resources")``).
4. Legacy ``/Agents/global`` fallback when present on disk.

This module uses the Python standard library only so thin CLI entry points and
resource consumers stay fast to import.
"""

from __future__ import annotations

import importlib.resources
import os
from pathlib import Path
import tomllib
from typing import Optional

_LEGACY_GLOBAL_ROOT = Path("/Agents/global")


def _is_lmer_checkout(candidate: Path) -> bool:
    pyproject = candidate / "pyproject.toml"
    if not pyproject.is_file():
        return False
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return False
    if data.get("project", {}).get("name") != "lmer":
        return False
    return (candidate / "taskdef").is_dir() or (candidate / "AGENTS.md").is_file()


def _checkout_root() -> Optional[Path]:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if _is_lmer_checkout(parent):
            return parent
    return None


def _wheel_resources_dir() -> Optional[Path]:
    try:
        traversable = importlib.resources.files("lmer_resources")
    except (ImportError, ModuleNotFoundError, FileNotFoundError):
        return None
    candidate = Path(str(traversable))
    if candidate.is_dir():
        return candidate
    return None


def resources_root() -> Path:
    """Return the root directory containing ``lmer`` static resources."""
    override = os.environ.get("LMER_RESOURCES_DIR", "").strip()
    if override:
        return Path(override)

    checkout = _checkout_root()
    if checkout is not None:
        return checkout

    wheel_dir = _wheel_resources_dir()
    if wheel_dir is not None:
        return wheel_dir

    if _LEGACY_GLOBAL_ROOT.is_dir():
        return _LEGACY_GLOBAL_ROOT

    raise FileNotFoundError(
        "Unable to locate lmer resources (set LMER_RESOURCES_DIR or install the lmer wheel)"
    )


def resource_path(*parts: str) -> Path:
    """Resolve a path relative to :func:`resources_root`."""
    return resources_root().joinpath(*parts)


def agents_md_path() -> Path:
    """Return the path to bundled/checkout ``AGENTS.md``."""
    return resources_root() / "AGENTS.md"


def rules_dir() -> Path:
    """Return the path to bundled/checkout ``rules/``."""
    return resources_root() / "rules"


def taskdef_dir() -> Path:
    """Return the path to bundled/checkout ``taskdef/``."""
    return resources_root() / "taskdef"


def prompts_dir() -> Path:
    """Return the path to bundled/checkout ``prompts/``."""
    return resources_root() / "prompts"


def agent_files_dir() -> Path:
    """Return the path to bundled/checkout ``agent-files/``."""
    return resources_root() / "agent-files"


def hooks_dir() -> Path:
    """Return the path to bundled/checkout ``hooks/``."""
    return resources_root() / "hooks"


def libexec_dir() -> Path:
    """Return the path to bundled/checkout ``libexec/``."""
    return resources_root() / "libexec"


def lmer_docs_dir() -> Path:
    """Return the path to bundled/checkout ``lmer-docs/``."""
    return resources_root() / "lmer-docs"


def git_askpass_path() -> Path:
    """Return the path to the POSIX ``lmer-git-askpass`` helper script."""
    root = resources_root()
    in_bin = root / "bin" / "lmer-git-askpass"
    if in_bin.exists():
        return in_bin
    flat = root / "lmer-git-askpass"
    if flat.exists():
        return flat
    return in_bin
