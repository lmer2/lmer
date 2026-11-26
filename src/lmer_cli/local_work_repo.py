"""A work repo kept on this host as a bare git repository, owned by the platform (#726).

No session sees the repository's files: the platform serves git-upload-pack
and git-receive-pack for it on a unix socket (lmer_platform.work_git), and a
session's /work remote is an ``ext::`` bridge to that socket. A hosted
``LMER_WORK_REPO`` never touches any of this. Layout, limits and migration:
docs/LOCAL-WORK-REPO.md.
"""

from __future__ import annotations

import os
import re
import socket
import subprocess
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urlsplit

from lmer_cli.container.clone_and_exec import (
    LOCAL_WORK_BRIDGE_URL as CONTAINER_URL,
    LOCAL_WORK_SOCKET_DIR as CONTAINER_SOCKET_DIR,
    LOCAL_WORK_SOCKET_NAME as SOCKET_NAME,
)
from lmer_cli.runtime import lmer_state_dir

DEFAULT_PATH = "~/.lmer/work.git"
INIT_COMMAND = "lmer work-repo init"
SERVE_COMMAND = "lmer platform run"
#: Under the platform's state dir, which is owner-only. Only the socket
#: directory is mounted into sessions; the served-repo record, a host path,
#: stays beside it.
WORK_GIT_DIRNAME = "work-git"
SOCKET_DIRNAME = "socket"
SERVED_FILE = "served-repo"

# Re-applied by every init (and forced by the platform's server): git checks
# each object a session sends, and no push force-moves a branch. Only the
# branch HEAD names cannot be rewritten at all (git's own denyDeleteCurrent
# refuses deleting it); another branch can be deleted and re-created with other
# history, and a tag can be moved.
INIT_CONFIG = (
    ("receive.fsckObjects", "true"),
    ("transfer.fsckObjects", "true"),
    ("receive.denyNonFastForwards", "true"),
)

_SCP_LIKE = re.compile(r"^(?:[^@/]+@)?[^:/]+:")
# podman's -v grammar splits on ':' and options on ','; the platform container
# helper mounts a repo outside ~/.lmer by its path.
_MOUNT_UNSAFE = (":", ",")


class LocalWorkRepoError(ValueError):
    """A local work-repo value or directory that cannot be used."""


def local_path(value: Optional[str]) -> Optional[Path]:
    """The host path a ``LMER_WORK_REPO`` value names, or None for a hosted URL.

    Accepts an absolute path, ``~``/``~/...`` paths and ``file:///abs`` URLs.
    A relative path is refused rather than resolved against whatever directory
    ``lmer`` happened to start in, and so is ``~user`` (the platform-container
    helper could not expand it).
    """
    v = (value or "").strip()
    if not v:
        return None
    if v.lower().startswith("file://"):
        parts = urlsplit(v)
        if parts.netloc not in ("", "localhost"):
            raise LocalWorkRepoError(
                f"LMER_WORK_REPO={v!r} names a host ({parts.netloc}); a local "
                "work repo is file:///absolute/path"
            )
        path = unquote(parts.path)
        if not path.startswith("/"):
            raise LocalWorkRepoError(f"LMER_WORK_REPO={v!r} has no absolute path")
        return Path(os.path.normpath(path))
    if v.startswith("~"):
        if v != "~" and not v.startswith("~/"):
            raise LocalWorkRepoError(f"LMER_WORK_REPO={v!r}: use ~/... or an absolute path")
        return Path(os.path.normpath(os.path.expanduser(v)))
    if v.startswith("/"):
        return Path(os.path.normpath(v))
    if "://" in v or _SCP_LIKE.match(v):
        return None
    raise LocalWorkRepoError(
        f"LMER_WORK_REPO={v!r} is a relative path; use an absolute path, "
        "~/... or file:///..."
    )


def host_url(path: Path) -> str:
    """The ``file://`` URL the platform's own git is given for *path*.

    ``file://`` rather than the bare path, so ``--depth`` applies to the
    mirror's clone. Percent-encoded, because git decodes file URLs.
    """
    return Path(path).as_uri()


def work_git_dir(platform_dir: Optional[Path] = None) -> Path:
    """The platform's directory for the local work repo's git server."""
    base = Path(platform_dir) if platform_dir is not None else lmer_state_dir() / "platform"
    return base / WORK_GIT_DIRNAME


def host_socket_dir(platform_dir: Optional[Path] = None) -> Path:
    """The host directory holding the git socket; the one mounted into sessions."""
    return work_git_dir(platform_dir) / SOCKET_DIRNAME


def served_repo(platform_dir: Optional[Path] = None) -> Optional[Path]:
    """The repo the platform's git server recorded that it serves, or None."""
    try:
        text = (work_git_dir(platform_dir) / SERVED_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return Path(text) if text else None


def serving_problem(repo: Path, platform_dir: Optional[Path] = None) -> Optional[str]:
    """Why sessions cannot use *repo* through the platform right now, or None."""
    sock = host_socket_dir(platform_dir) / SOCKET_NAME
    if not socket_answers(sock):
        return (
            f"a local work repo is served to sessions by the platform, and nothing "
            f"answers on {sock}; start `{SERVE_COMMAND}` (with LMER_WORK_REPO={repo})"
        )
    served = served_repo(platform_dir)
    if served is None or os.path.realpath(served) != os.path.realpath(repo):
        return (
            f"the platform serves {served or 'an unrecorded repo'}, but LMER_WORK_REPO "
            f"names {repo}; point both at the same repo and restart the platform"
        )
    return None


def socket_answers(socket_path: Path, timeout: float = 2.0) -> bool:
    """Whether something accepts connections on *socket_path* right now."""
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(timeout)
    try:
        probe.connect(str(socket_path))
    except OSError:
        return False
    finally:
        probe.close()
    return True


def _git(path: Path, *args: str, timeout: float = 60) -> subprocess.CompletedProcess:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    return subprocess.run(
        ["git", f"--git-dir={path}", *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
    )


def _is_bare_repo(path: Path) -> bool:
    if not (path / "HEAD").is_file():
        return False
    try:
        result = _git(path, "rev-parse", "--is-bare-repository")
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and result.stdout.strip() == "true"


def _refuse_unmountable(path: Path) -> None:
    bad = [c for c in _MOUNT_UNSAFE if c in str(path)]
    if bad:
        raise LocalWorkRepoError(
            f"local work repo path {path} contains {' '.join(repr(c) for c in bad)}, "
            "which a podman bind mount cannot carry; choose another path"
        )


def check(path: Path) -> None:
    """Refuse a path a launch or the platform cannot use. Never creates anything."""
    path = Path(path)
    _refuse_unmountable(path)
    if not path.exists():
        raise LocalWorkRepoError(
            f"local work repo {path} does not exist; create it with "
            f"`{INIT_COMMAND} {path}`"
        )
    if not _is_bare_repo(path):
        raise LocalWorkRepoError(
            f"{path} is not a bare git repository; a local work repo is created "
            f"with `{INIT_COMMAND}`"
        )


def init(path: Path) -> bool:
    """Create the bare repo at *path*, or re-apply its settings. True when created.

    Idempotent: an existing bare repo keeps its history and its hooks (only
    git's inert ``*.sample`` files are removed). A non-empty directory that is
    not a bare repo is refused.
    """
    path = Path(path)
    _refuse_unmountable(path)
    created = False
    if path.exists() and not path.is_dir():
        raise LocalWorkRepoError(f"{path} exists and is not a directory")
    if path.exists() and any(path.iterdir()):
        if not _is_bare_repo(path):
            raise LocalWorkRepoError(
                f"{path} is not empty and not a bare git repository; refusing to "
                "initialise a work repo there"
            )
    else:
        path.mkdir(parents=True, exist_ok=True)
        # --initial-branch needs git 2.28; symbolic-ref works everywhere.
        for args in (("init", "--bare", "--quiet"), ("symbolic-ref", "HEAD", "refs/heads/main")):
            result = _git(path, *args)
            if result.returncode != 0:
                raise LocalWorkRepoError(f"git {args[0]} failed in {path}: {result.stderr.strip()}")
        created = True
    for key, value in INIT_CONFIG:
        result = _git(path, "config", key, value)
        if result.returncode != 0:
            raise LocalWorkRepoError(f"git config {key} failed in {path}: {result.stderr.strip()}")
    hooks = path / "hooks"
    if hooks.is_dir():
        for sample in hooks.glob("*.sample"):
            sample.unlink()
    path.chmod(0o700)
    return created
