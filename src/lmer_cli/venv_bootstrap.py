"""Portable virtual-environment bootstrap for ``bin/`` scripts (issue #560).

``bin/`` scripts use ``#!/usr/bin/env python3``. Whatever interpreter that
resolves to, :func:`ensure_repo_venv` makes sure the script ends up running
under one that can actually import what the script needs:

1. If the current interpreter can import the probe module (with the
   checkout's ``src/`` on ``sys.path``), nothing happens.
2. Otherwise each candidate interpreter is *probed* in a subprocess, in
   order, and the script re-execs into the first one whose probe succeeds.
   A venv whose ``python3`` merely exists is never trusted on that basis
   alone: a host-built ``.venv`` seen through a bind mount, or one missing a
   dependency, exists but cannot run the script.
3. When no candidate passes, the script keeps running under the current
   interpreter, so the user sees the original ``ImportError`` instead of
   a different one from a venv that was guessed.
"""

from __future__ import annotations

import importlib
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Iterable, Optional

_REEXEC_GUARD_ENV = "_LMER_VENV_REEXEC"

#: Module every gate script imports first; probing it proves the
#: interpreter has the gate dependencies (``yaml`` and friends).
DEFAULT_PROBE_MODULE = "lmer_cli.gates"

#: The container's operational venv. Module-level so tests can hide it.
CONTAINER_VENV = Path("/Agents/global/.venv")

#: Name of the console script lmer installs (``uv tool install``, ``pip``).
LMER_CONSOLE_SCRIPT = "lmer"

_PROBE_TIMEOUT_SECONDS = 30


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


def _is_executable(path: str) -> bool:
    return os.path.isfile(path) and os.access(path, os.X_OK)


def _usable_venv_python(venv_dir: Path) -> Optional[str]:
    """Return an executable Python under *venv_dir*, skipping broken symlinks."""
    for name in ("python3", "python"):
        candidate = str(venv_dir / "bin" / name)
        if _is_executable(candidate):
            return candidate
    return None


def _resolve_interpreter(value: str) -> Optional[str]:
    """Resolve an interpreter given as a path or a bare command name."""
    value = value.strip()
    if not value:
        return None
    if os.sep not in value:
        found = shutil.which(value)
        return found if found and _is_executable(found) else None
    return value if _is_executable(value) else None


def _console_script_python(name: str = LMER_CONSOLE_SCRIPT) -> Optional[str]:
    """Return the interpreter that owns the ``lmer`` console script on PATH.

    ``uv tool install --editable ~/Agents/global`` puts ``~/.local/bin/lmer``
    on PATH as a symlink into ``~/.local/share/uv/tools/lmer/bin/lmer``; pip
    and pipx installs write a script whose shebang names the venv python. The
    shebang is read first (it names the exact interpreter); failing that, the
    sibling ``python3`` beside the resolved script is used.
    """
    script = shutil.which(name)
    if not script:
        return None
    real = os.path.realpath(script)
    try:
        with open(real, "rb") as handle:
            first = handle.readline(512)
            second = handle.readline(512)
    except OSError:
        first = b""
        second = b""
    if first.startswith(b"#!"):
        parts = first[2:].decode("utf-8", "replace").strip().split()
        if parts:
            interp = parts[0]
            if os.path.basename(interp) == "env" and len(parts) > 1:
                interp = parts[1]
            # (#742) Pip/uv #!/bin/sh trampolines wrap the real interpreter on line 2;
            # never return /bin/sh itself as a Python interpreter.
            if os.path.basename(interp) not in {"sh", "bash", "dash", "ash"}:
                resolved = _resolve_interpreter(interp)
                if resolved:
                    return resolved
            else:
                line2 = second.decode("utf-8", "replace").strip()
                if "exec" in line2:
                    tokens = line2.replace("'''", " ").replace("'", " ").replace('"', " ").split()
                    for idx, tok in enumerate(tokens[:-1]):
                        if tok == "exec":
                            cand = tokens[idx + 1]
                            if os.path.basename(cand).startswith("python"):
                                resolved = _resolve_interpreter(cand)
                                if resolved:
                                    return resolved
                            break
    return _usable_venv_python(Path(real).parent.parent)


def candidate_interpreters(script_file: str) -> list[str]:
    """Return candidate interpreters for a ``bin/`` script, in preference order.

      1. ``<repo_root>/.venv`` beside the invoking script.
      2. Main checkout ``.venv`` when invoked from a linked git worktree.
      3. ``$LMER_PYTHON``, when set (a path, or a bare name looked up on PATH).
      4. Container default ``/Agents/global/.venv``.
      5. The interpreter owning the ``lmer`` console script on PATH (host
         installs made with ``uv tool install`` / ``pip``).

    Only existence is checked here; :func:`find_repo_venv_python` probes.
    """
    repo_root = Path(script_file).resolve().parent.parent
    found: list[Optional[str]] = [_usable_venv_python(repo_root / ".venv")]
    main_root = _worktree_main_repo_root(repo_root)
    if main_root is not None:
        found.append(_usable_venv_python(main_root / ".venv"))
    found.append(_resolve_interpreter(os.environ.get("LMER_PYTHON") or ""))
    found.append(_usable_venv_python(CONTAINER_VENV))
    found.append(_console_script_python())

    result: list[str] = []
    seen: set[str] = set()
    for interp in found:
        if not interp:
            continue
        key = os.path.abspath(interp)
        if key in seen:
            continue
        seen.add(key)
        result.append(interp)
    return result


def _src_dir(script_file: str) -> str:
    return str(Path(script_file).resolve().parent.parent / "src")


def _current_interpreter_can_import(module: str) -> bool:
    """Import *module* in this process; the script imports it next anyway."""
    try:
        importlib.import_module(module)
    except Exception:  # noqa: BLE001 - any import failure means "cannot run"
        return False
    return True


def interpreter_can_import(interpreter: str, module: str, src_dir: str) -> bool:
    """Return True when *interpreter* can import *module* with *src_dir* first on sys.path."""
    code = f"import sys; sys.path.insert(0, {src_dir!r}); import {module}"
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONHOME",)}
    try:
        proc = subprocess.run(
            [interpreter, "-c", code],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _same_interpreter(interpreter: str) -> bool:
    """True when *interpreter* belongs to the environment already running."""
    return os.path.abspath(os.path.dirname(os.path.dirname(interpreter))) == os.path.abspath(
        sys.prefix
    )


def find_repo_venv_python(
    script_file: str,
    probe_module: str = DEFAULT_PROBE_MODULE,
    candidates: Optional[Iterable[str]] = None,
) -> Optional[str]:
    """Return the first candidate interpreter that can import *probe_module*."""
    src_dir = _src_dir(script_file)
    if candidates is None:
        candidates = candidate_interpreters(script_file)
    for interp in candidates:
        if _same_interpreter(interp):
            continue
        if interpreter_can_import(interp, probe_module, src_dir):
            return interp
    return None


def ensure_repo_venv(script_file: str, probe_module: str = DEFAULT_PROBE_MODULE) -> None:
    """Re-exec *script_file* under an interpreter that can import *probe_module*.

    No-op when the current interpreter already can. Falls through to the
    current interpreter when no candidate passes its probe or every exec fails.
    """
    if os.environ.pop(_REEXEC_GUARD_ENV, None) == "1":
        # Already re-exec'd once. The guard is cleared so processes this
        # script spawns (pytest, hooks, nested bin/ scripts) bootstrap afresh.
        return
    if _current_interpreter_can_import(probe_module):
        return
    src_dir = _src_dir(script_file)
    for interp in candidate_interpreters(script_file):
        if _same_interpreter(interp):
            continue
        if not interpreter_can_import(interp, probe_module, src_dir):
            continue
        os.environ[_REEXEC_GUARD_ENV] = "1"
        try:
            os.execv(interp, [interp, *sys.argv])
        except OSError:
            os.environ.pop(_REEXEC_GUARD_ENV, None)
            continue
