"""Launch ``lmer platform`` inside a container using ``core`` + OCI overlay addons.

Replaces the standalone bash helper (``scripts/platform-container-run.sh``)
with a first-class ``lmer platform --container`` workflow built on:

- the minimal ``core`` target of ``Containerfile`` (Python 3.14 + git + venv),
- the ``service`` OCI addon (``podman-remote`` symlinked to ``podman``), and
- the ``platform`` OCI addon (prebuilt Vue UI bundle + container entrypoint).

Just like the host daemon, the containerized platform starts session containers
**beside** itself through the host's Podman socket — never nested. Because the
spawned ``lmer`` builds ``podman create -v <host-path>:...`` arguments evaluated
by the host's daemon, ``$HOME/.lmer`` and the Podman socket must be bind-mounted
at their identical host paths with ``HOME`` set to the host's home directory and
``--network=host`` enabled. See ``docs/PLATFORM-CONTAINER.md`` for the full
contract.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
from typing import Mapping, Optional, Sequence

from lmer_cli.addons import (
    ADDON_PULL_ENV,
    ADDON_PULL_POLICIES,
    build_addon_mounts,
    ensure_addons,
    local_addon_image,
    resolve_addon_tag,
    resolve_addons,
)
from lmer_cli.build import ensure_image, image_exists, resolve_image_tag
from lmer_cli.cli import apply_env_file_defaults, default_env_file_candidates
from lmer_cli.local_work_repo import (
    LocalWorkRepoError,
    local_path as local_work_repo_path,
)
from lmer_cli.runtime import (
    INSTALL_MODE_ENV,
    read_env_file_defaults,
    RUNTIME_ENV,
    _is_selinux_enforcing,
    lmer_state_dir,
    repo_root_path,
)
from lmer_cli.util import TRUTHY_VALUES, get_bool_env

from .release_channel import (
    NEXT_RELEASE,
    NEXT_RELEASE_CORE_TAG,
    RELEASE_CHANNEL_ENV,
    RELEASE_CHANNELS,
    ReleaseChannelError,
    next_release_registry,
    pin_next_release,
    resolve_release_channel,
)

__all__ = [
    "ContainerRunError",
    "ContainerRunPlan",
    "DEFAULT_CONTAINER_NAME",
    "PLATFORM_ENTRYPOINT",
    "build_container_command",
    "main",
    "parse_container_args",
    "run_platform_container",
]

DEFAULT_CONTAINER_NAME = "lmer-platform"
PLATFORM_ENTRYPOINT = "/opt/addons/platform/bin/entrypoint"

# Host env vars forwarded *by name* (`--env NAME`, never value) when non-empty.
FORWARD_EXTRA: tuple[str, ...] = (
    "LMER_WORK_REPO",
    "LMER_WORK_REPO_TOKEN",
    "GITLAB_TOKEN",
    "LMER_GITLAB_TOKEN_HOST",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "AGY_ADC_AUTH",
    "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_CLOUD_QUOTA_PROJECT",
    "GOOGLE_CLOUD_LOCATION",
    "GOOGLE_GEMINI_BASE_URL",
    "LMER_IMAGE",
    "LMER_IMAGE_VARIANT",
    "LMER_REGISTRY",
    "LMER_ADDONS",
    "LMER_NO_ADDONS",
    "LMER_ADDON_REGISTRY",
    "LMER_ADDON_PULL",
    "LMER_ADDON_SOURCE",
    "LMER_CLONE_CACHE",
    "LMER_CLONE_CACHE_DIR",
    "LMER_MOUNT_UV_CACHE",
    "LMER_TASKDEF_PATHS",
    "LMER_PRESETS_FILE",
    "UV_CACHE_DIR",
    "XDG_CACHE_HOME",
    "SSH_AUTH_SOCK",
    "LMER_HOST",
)

# Host paths for UI assets must not shadow the bundle inside the platform addon
# unless the operator passes them explicitly via `--env NAME`.
FORWARD_BLOCKED: frozenset[str] = frozenset({
    "LMER_PLATFORM_UI_DIST",
    "LMER_PLATFORM_WEB_DIR",
})

# Path-carrying LMER_PLATFORM_* variables: forwarded only if the host path is
# covered by one of the container's path-identical mounts.
FORWARD_PATH_CHECKED: frozenset[str] = frozenset({
    "LMER_PLATFORM_SECRET_FILE",
    "LMER_PLATFORM_WORK_REPO_MIRROR",
})

# Host credential / git paths checked in-process before spawning sessions or
# read by the platform's own git/transcript readers. Mounted read-only at the
# identical path whenever present under HOST_HOME.
CREDENTIAL_HOST_PATHS: tuple[str, ...] = (
    ".claude",
    ".claude.json",
    ".codex",
    ".pi",
    ".gemini",
    ".config/antigravity",
    ".config/gcloud",
    ".ssh",
    ".gitconfig",
)

_RESOURCE_OR_BASELINE_RE = re.compile(
    r"^LMER_(?:.+_)?(MEMORY|CPUS|GPU|GATE_CI_BASELINE)$"
)

_RUN_OPTION_NAMES = frozenset({"--bind", "--port", "--log-level"})

# Narrow allowlist loaded from .env only for host-side container build/pull
# behavior (not forwarded into the container env list).
_HOST_BUILD_ENV_VARS: tuple[str, ...] = (
    RUNTIME_ENV,
    "LMER_REGISTRY",
    "LMER_ADDON_REGISTRY",
    "LMER_ADDON_PULL",
    "LMER_ADDON_SOURCE",
    "LMER_NO_AUTO_BUILD",
    "LMER_NO_PREWARM",
    "LMER_PREWARM_TIMEOUT",
    "LMER_ROOT_USERNS",
    "LMER_CONTAINER_USER",
    RELEASE_CHANNEL_ENV,
)


class ContainerRunError(Exception):
    """Raised when container prerequisites or arguments cannot be satisfied."""


@dataclass
class ContainerRunPlan:
    """Resolved container invocation and operator advisory notes."""

    argv: list[str]
    notes: list[str] = field(default_factory=list)
    runtime: str = "podman"
    image: str = ""
    container_name: Optional[str] = None
    detached: bool = True
    addons: list[tuple[str, str]] = field(default_factory=list)
    socket_path: str = ""
    subcommand: str = "run"


def _split_at_double_dash(argv: Sequence[str]) -> tuple[list[str], list[str]]:
    tokens = list(argv)
    if "--" in tokens:
        idx = tokens.index("--")
        return tokens[:idx], tokens[idx + 1 :]
    return tokens, []


def _extract_subcommand(passthrough: Sequence[str]) -> Optional[str]:
    """Return the first non-option subcommand token in *passthrough*, if any."""
    skip_next = False
    value_flags = {
        "--workspace-id", "--bind", "--port", "--log-level", "--repo",
        "--preset", "--agents", "--harness", "--ports", "--channel", "--note",
        "--slot", "--home-revision", "--taskdef", "--prompt", "--session",
    }
    for tok in passthrough:
        if skip_next:
            skip_next = False
            continue
        if tok.startswith("-"):
            if "=" not in tok and tok in value_flags:
                skip_next = True
            continue
        return tok
    return None


def _build_container_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lmer platform --container",
        description=(
            "Run the lmer orchestrator platform inside the core container image "
            "with the platform and service OCI overlay addons."
        ),
    )
    parser.add_argument(
        "--container",
        action="store_true",
        default=True,
        help="Run the platform daemon inside its container",
    )
    parser.add_argument(
        "--image",
        help="Core runtime image reference (default: resolved core variant tag)",
    )
    parser.add_argument(
        "--name",
        default=None,
        help=f"Container name when detached (default: {DEFAULT_CONTAINER_NAME})",
    )
    parser.add_argument(
        "--runtime",
        default=None,
        help="Container runtime override (podman only)",
    )
    parser.add_argument(
        "--socket",
        default=None,
        help="Host Podman socket path (default: auto-detected rootless/rootful socket)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--foreground",
        action="store_true",
        help="Run in the foreground with --rm instead of detached",
    )
    mode.add_argument(
        "--detach",
        action="store_true",
        help="Run detached in the background (default for `run`)",
    )
    parser.add_argument(
        "--mount-ro",
        action="append",
        default=[],
        metavar="PATH",
        help="Extra host path to bind-mount read-only at the identical path",
    )
    parser.add_argument(
        "--mount-rw",
        action="append",
        default=[],
        metavar="PATH",
        help="Extra host path to bind-mount read-write at the identical path",
    )
    parser.add_argument(
        "--env",
        action="append",
        default=[],
        metavar="NAME",
        dest="extra_env",
        help="Forward one additional host environment variable by name",
    )
    parser.add_argument(
        "--runtime-arg",
        action="append",
        default=[],
        metavar="ARG",
        dest="runtime_args",
        help="Extra flag passed to podman before the image (repeatable)",
    )
    parser.add_argument(
        "-n", "--print",
        action="store_true",
        dest="print_only",
        help="Print the podman command that would run, and exit",
    )
    parser.add_argument(
        "--no-build",
        action="store_true",
        help="Do not auto-build or pull missing core/addon images",
    )
    parser.add_argument(
        "--addon-pull",
        choices=ADDON_PULL_POLICIES,
        default=None,
        help=f"Freshness policy for addon provisioning (env: {ADDON_PULL_ENV})",
    )
    parser.add_argument(
        "--local",
        type=Path,
        default=None,
        metavar="PATH",
        help="Path to local checkout when building core/addon images from installed CLI",
    )
    parser.add_argument(
        "--release-channel",
        choices=RELEASE_CHANNELS,
        default=None,
        help=(
            "Which build to run: 'release' (default: this lmer's own version) or "
            "'next-release' (core, platform addon and sessions pinned to the "
            f"commit next-release-core names; needs LMER_REGISTRY) (env: {RELEASE_CHANNEL_ENV})"
        ),
    )
    return parser


def parse_container_args(argv: Sequence[str]) -> tuple[argparse.Namespace, list[str]]:
    """Parse ``--container`` flags, preserving platform args and ``--`` suffix."""
    before_dash, after_dash = _split_at_double_dash(argv)
    parser = _build_container_arg_parser()
    # Extract --runtime-arg before parse_known_args so dash-prefixed values
    # such as `--runtime-arg --memory=2g` are accepted without requiring `=`.
    runtime_args: list[str] = []
    filtered: list[str] = []
    idx = 0
    while idx < len(before_dash):
        tok = before_dash[idx]
        if tok == "--runtime-arg":
            if idx + 1 >= len(before_dash):
                parser.error("argument --runtime-arg: expected one argument")
            runtime_args.append(before_dash[idx + 1])
            idx += 2
        elif tok.startswith("--runtime-arg="):
            runtime_args.append(tok.split("=", 1)[1])
            idx += 1
        else:
            filtered.append(tok)
            idx += 1
    ns, extra = parser.parse_known_args(filtered)
    ns.runtime_args = runtime_args
    passthrough = [*extra, *after_dash]
    subcmd = _extract_subcommand(passthrough)
    if subcmd is None and any(
        tok.split("=", 1)[0] in _RUN_OPTION_NAMES for tok in passthrough
    ):
        passthrough = ["run", *passthrough]
    return ns, passthrough


def _expand_tilde(value: str, host_home: str) -> str:
    if value == "~":
        return host_home
    if value.startswith("~/"):
        return f"{host_home.rstrip('/')}/{value[2:]}"
    return value


def _resolve_local_work_repo_path(value: str, host_home: str) -> Optional[str]:
    """Decode a local work repo path/URL (#726) relative to *host_home*, or None."""
    stripped = (value or "").strip()
    if not stripped:
        return None
    if stripped == "~" or stripped.startswith("~/"):
        stripped = _expand_tilde(stripped, host_home)
    try:
        resolved = local_work_repo_path(stripped)
    except LocalWorkRepoError:
        return None
    return str(resolved) if resolved is not None else None


def _is_socket(path: Path) -> bool:
    try:
        return stat.S_ISSOCK(path.stat().st_mode)
    except OSError:
        return False


def _resolve_runtime(explicit: Optional[str], env: Mapping[str, str]) -> str:
    if explicit is not None:
        raw = explicit
        source = "--runtime"
    else:
        raw = env.get(RUNTIME_ENV, "")
        source = RUNTIME_ENV
    normalized = raw.strip().lower()
    if normalized == "":
        runtime = "podman"
    elif normalized == "podman":
        runtime = "podman"
    else:
        raise ContainerRunError(f"{source} {raw!r} is not supported; use podman")

    if not shutil_which(runtime, env.get("PATH")):
        raise ContainerRunError(f"{runtime} is not on PATH")
    return runtime


def shutil_which(binary: str, path_var: Optional[str]) -> Optional[str]:
    """``shutil.which`` honoring an explicit *path_var* without falling back on empty."""
    return shutil.which(binary, path=path_var if path_var is not None else os.defpath)


def _resolve_socket(explicit: Optional[str], uid: int) -> str:
    if explicit is not None:
        sock = Path(explicit)
        if not _is_socket(sock):
            raise ContainerRunError(f"--socket {explicit} is not a socket")
        return str(sock)

    candidates = (
        f"/run/user/{uid}/podman/podman.sock",
        "/var/run/podman/podman.sock",
        "/run/podman/podman.sock",
    )
    for candidate in candidates:
        if _is_socket(Path(candidate)):
            return candidate
    raise ContainerRunError(
        "no podman socket found on this host — "
        "the platform starts every session through it, so there is nothing to run"
    )


def _path_is_mounted(path: str, identical_roots: Sequence[str]) -> bool:
    for root in identical_roots:
        if path == root or path.startswith(f"{root.rstrip('/')}/"):
            return True
    return False


def _audit_config_paths(
    state_dir: Path,
    host_home: str,
    identical_roots: Sequence[str],
    notes: list[str],
) -> None:
    """Warn if ~/.lmer/platform/config.json names host paths outside mounts."""
    config_json = state_dir / "platform" / "config.json"
    if not config_json.is_file():
        return
    try:
        data = json.loads(config_json.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(data, dict):
        return

    consequences = {
        "lmer_bin": (
            "every session spawn fails: spawn.resolve_lmer_bin returns this "
            "path verbatim and the daemon execs it (ENOENT)"
        ),
        "secret_file": (
            "config.ensure_secret finds no secret and mints a NEW one, so "
            "every client holding the old one is refused"
        ),
        "work_repo_mirror": (
            "the work-repo mirror is re-cloned into the container's "
            "ephemeral filesystem on every start"
        ),
        "work_repo_url": (
            "the platform cannot serve, mirror or write this local work repo (#726)"
        ),
    }
    for field_name in ("lmer_bin", "secret_file", "work_repo_mirror", "work_repo_url"):
        raw = data.get(field_name)
        if not isinstance(raw, str) or not raw.strip():
            continue
        if field_name == "work_repo_url":
            expanded = _resolve_local_work_repo_path(raw, host_home)
            if expanded is None:
                continue
        else:
            expanded = _expand_tilde(raw.strip(), host_home)
            if not expanded.startswith("/"):
                continue
        if not _path_is_mounted(expanded, identical_roots):
            notes.append(
                f"config.json sets {field_name}={expanded}, which nothing here mounts; "
                f"predicted: {consequences[field_name]}; "
                f"fix with --mount-rw {expanded} (path-identical) or drop the field from {config_json}"
            )


def _resolve_uv_cache_from_env(env: Mapping[str, str], host_home: str) -> Path:
    explicit = env.get("UV_CACHE_DIR", "").strip()
    if explicit:
        return Path(_expand_tilde(explicit, host_home))
    xdg = env.get("XDG_CACHE_HOME", "").strip()
    if xdg:
        return Path(_expand_tilde(xdg, host_home)) / "uv"
    return Path(host_home) / ".cache" / "uv"


def _resolve_image_ref(
    explicit_image: Optional[str],
    repo_root: Optional[Path],
) -> str:
    if explicit_image:
        return explicit_image
    resolved = resolve_image_tag(repo_root, variant="core")
    return resolved or "lmer:latest-core"


def build_container_command(
    ns: argparse.Namespace,
    passthrough: Sequence[str],
    *,
    host_env: Mapping[str, str],
    repo_root: Optional[Path] = None,
    addon_images: Optional[Sequence[tuple[str, str]]] = None,
    uid: Optional[int] = None,
    gid: Optional[int] = None,
    stdin_isatty: Optional[bool] = None,
    selinux_enforcing: Optional[bool] = None,
    image: Optional[str] = None,
    pinned_env: Optional[Mapping[str, str]] = None,
) -> ContainerRunPlan:
    """Assemble the ``podman run`` argv encoding every containerized-platform invariant.

    *image* and *addon_images* replace the resolved core image and addon refs,
    and *pinned_env* is passed by value (the next-release channel's pins, #780).
    """
    notes: list[str] = []
    host_home = host_env.get("HOME", "")
    if not host_home:
        raise ContainerRunError("HOME is not set — nothing to keep identical")
    if not host_home.startswith("/"):
        raise ContainerRunError(f"HOME must be an absolute path (got {host_home!r})")
    host_home_path = Path(host_home)
    if not host_home_path.is_dir():
        raise ContainerRunError(f"HOME does not exist: {host_home}")

    host_uid = os.getuid() if uid is None else uid
    host_gid = os.getgid() if gid is None else gid

    state_dir = host_home_path / ".lmer"
    if not state_dir.is_dir():
        raise ContainerRunError(
            f"no state directory at {state_dir}; run lmer once on this host first "
            f"so its config, secret, registry and logs live there owned by uid {host_uid}"
        )

    runtime = _resolve_runtime(ns.runtime, host_env)
    socket_path = _resolve_socket(ns.socket, host_uid)
    effective_root = ns.local if getattr(ns, "local", None) is not None else repo_root
    if image is None:
        image = _resolve_image_ref(ns.image, effective_root)

    if addon_images is not None:
        resolved_addons = list(addon_images)
    else:
        source_mode = host_env.get("LMER_ADDON_SOURCE")
        addon_names = resolve_addons(explicit_addons=["platform"])
        resolved_addons = [
            (
                name,
                local_addon_image(
                    name,
                    tag=resolve_addon_tag(name, effective_root, source_mode=source_mode),
                ),
            )
            for name in addon_names
        ]

    final_passthrough = list(passthrough) if passthrough else ["run"]
    subcmd = _extract_subcommand(final_passthrough) or "run"
    if ns.foreground:
        detached = False
    elif ns.detach:
        detached = True
    else:
        detached = subcmd == "run"

    explicit_name = ns.name
    container_name = (
        explicit_name
        if explicit_name is not None
        else (DEFAULT_CONTAINER_NAME if detached else None)
    )

    cmd: list[str] = [runtime, "run"]
    if detached:
        cmd.append("--detach")
    else:
        cmd.append("--rm")
        is_tty = sys.stdin.isatty() if stdin_isatty is None else stdin_isatty
        if is_tty:
            cmd.extend(["--interactive", "--tty"])
    if container_name is not None:
        cmd.extend(["--name", container_name])

    cmd.extend([
        "--init",
        "--network=host",
        "--user", f"{host_uid}:{host_gid}",
        "--userns=keep-id",
        "--entrypoint", PLATFORM_ENTRYPOINT,
    ])

    mounted_dests: list[str] = []
    identical_roots: list[str] = []

    def add_mount(host_path: str, dest_path: str, mode: str) -> None:
        if dest_path in mounted_dests:
            notes.append(
                f"already mounting {dest_path} — skipping the duplicate ({host_path}:{mode})"
            )
            return
        mounted_dests.append(dest_path)
        if host_path == dest_path:
            identical_roots.append(host_path)
        cmd.extend(["--volume", f"{host_path}:{dest_path}:{mode}"])

    # Path-identical state directory & Podman socket (THE invariant).
    add_mount(str(state_dir), str(state_dir), "rw")
    add_mount(socket_path, socket_path, "rw")
    try:
        sock_gid = os.stat(socket_path).st_gid
        cmd.extend(["--group-add", str(sock_gid)])
    except OSError:
        notes.append(
            f"could not read the group of {socket_path} — running without --group-add"
        )

    enforcing = _is_selinux_enforcing() if selinux_enforcing is None else selinux_enforcing
    if enforcing:
        cmd.extend(["--security-opt", "label=disable"])
    cmd.extend(["--security-opt", "no-new-privileges"])

    # Host credentials & git files outside ~/.lmer (mounted ro so existence
    # checks in plan_credential_mounts and platform git/transcript reads work).
    for rel in CREDENTIAL_HOST_PATHS:
        candidate = host_home_path / rel
        if candidate.exists():
            add_mount(str(candidate), str(candidate), "ro")

    if host_env.get("LMER_MOUNT_UV_CACHE", "").strip().lower() in TRUTHY_VALUES:
        uv_cache = _resolve_uv_cache_from_env(host_env, host_home)
        if uv_cache.is_dir():
            add_mount(str(uv_cache), str(uv_cache), "ro")
        else:
            notes.append(
                f"LMER_MOUNT_UV_CACHE is set but {uv_cache} does not exist — not mounted"
            )

    raw_clone_cache = host_env.get("LMER_CLONE_CACHE_DIR", "").strip()
    if raw_clone_cache:
        clone_cache = _expand_tilde(raw_clone_cache, host_home)
        while clone_cache != "/" and clone_cache.endswith("/"):
            clone_cache = clone_cache[:-1]
        if clone_cache in (host_home.rstrip("/") or "/", "/"):
            notes.append(
                f"ignoring LMER_CLONE_CACHE_DIR={raw_clone_cache!r} "
                "(too broad to bind-mount; falls back to ~/.lmer/clone-cache)"
            )
        elif clone_cache.startswith("/"):
            add_mount(clone_cache, clone_cache, "rw")
        else:
            notes.append(
                f"ignoring relative LMER_CLONE_CACHE_DIR={raw_clone_cache!r} "
                "(relative -v source would be read as a named volume)"
            )

    # A local work repo (#726) outside ~/.lmer must be mounted rw and
    # path-identically so the platform's git server, mirror and timesheet writer
    # can read and write it. The default (~/.lmer/work.git) rides the state mount.
    local_work_repo = _resolve_local_work_repo_path(
        host_env.get("LMER_WORK_REPO", ""), host_home
    )
    if local_work_repo and not _path_is_mounted(local_work_repo, identical_roots):
        if Path(local_work_repo).is_dir():
            add_mount(local_work_repo, local_work_repo, "rw")
        else:
            notes.append(
                f"LMER_WORK_REPO names {local_work_repo}, which does not exist — "
                f"not mounted; create it with: lmer work-repo init {local_work_repo}"
            )

    ssh_sock = host_env.get("SSH_AUTH_SOCK", "")
    if ssh_sock and _is_socket(Path(ssh_sock)):
        add_mount(ssh_sock, ssh_sock, "rw")

    for spec_path, mode in (
        *((p, "ro") for p in ns.mount_ro),
        *((p, "rw") for p in ns.mount_rw),
    ):
        if not spec_path.startswith("/"):
            raise ContainerRunError(
                f"extra mount must be an absolute path (got {spec_path!r})"
            )
        if not Path(spec_path).exists():
            raise ContainerRunError(f"extra mount does not exist: {spec_path}")
        add_mount(spec_path, spec_path, mode)

    # Runtime OCI addon overlays (service + platform).
    cmd.extend(build_addon_mounts(resolved_addons))

    _audit_config_paths(state_dir, host_home, identical_roots, notes)

    # Pinned environment values.
    cmd.extend([
        "--env", f"HOME={host_home}",
        "--env", "LMER_CONTAINER_RUNTIME=podman",
        "--env", f"CONTAINER_HOST=unix://{socket_path}",
        "--env", f"{INSTALL_MODE_ENV}=installed",
    ])
    forwarded_names: set[str] = {
        "HOME",
        "LMER_CONTAINER_RUNTIME",
        "CONTAINER_HOST",
        INSTALL_MODE_ENV,
    }
    for name, value in (pinned_env or {}).items():
        cmd.extend(["--env", f"{name}={value}"])
        forwarded_names.add(name)

    def add_env_name(var_name: str) -> None:
        if var_name in forwarded_names:
            return
        forwarded_names.add(var_name)
        cmd.extend(["--env", var_name])

    explicit_env_set = set(ns.extra_env)
    for name in sorted(host_env):
        if name.startswith("GITLAB_TOKEN_"):
            add_env_name(name)
            continue
        if name.startswith("LMER_PLATFORM_"):
            if name in FORWARD_BLOCKED:
                if name not in explicit_env_set:
                    notes.append(
                        f"not forwarding {name} — it names a host directory holding the UI "
                        "and would shadow the bundle inside the platform addon"
                    )
                continue
            if name in FORWARD_PATH_CHECKED:
                expanded = _expand_tilde(host_env.get(name, ""), host_home)
                if expanded.startswith("/") and not _path_is_mounted(expanded, identical_roots):
                    notes.append(
                        f"not forwarding {name}={expanded} — nothing here mounts that path; "
                        f"mount it with --mount-rw to use it"
                    )
                    continue
            add_env_name(name)
            continue
        if _RESOURCE_OR_BASELINE_RE.match(name):
            add_env_name(name)

    for name in FORWARD_EXTRA:
        if host_env.get(name):
            add_env_name(name)

    for name in ns.extra_env:
        if host_env.get(name):
            add_env_name(name)
        else:
            notes.append(f"--env {name} is not set in this shell — nothing to forward")

    cmd.extend(ns.runtime_args)
    cmd.append(image)
    cmd.extend(final_passthrough)

    return ContainerRunPlan(
        argv=cmd,
        notes=notes,
        runtime=runtime,
        image=image,
        container_name=container_name,
        detached=detached,
        addons=resolved_addons,
        socket_path=socket_path,
        subcommand=subcmd,
    )


def _emit_notes(notes: Sequence[str]) -> None:
    for note in notes:
        print(f"lmer platform --container: {note}", file=sys.stderr)


def _dotenv_build_values(host_env: Mapping[str, str]) -> dict[str, str]:
    """The ``.env`` values of :data:`_HOST_BUILD_ENV_VARS`, without touching the environment."""
    state_dir = Path(host_env["HOME"]) / ".lmer" if host_env.get("HOME") else lmer_state_dir()
    found = read_env_file_defaults(
        default_env_file_candidates(state_dir=state_dir, cwd=Path.cwd()),
        only=_HOST_BUILD_ENV_VARS,
    )
    return {key: value for key, (value, _location) in found.items()}


def run_platform_container(
    argv: Sequence[str],
    *,
    host_env: Optional[Mapping[str, str]] = None,
    apply_host_dotenv: bool = False,
) -> int:
    """Resolve and execute (or print) the containerized platform command."""
    env_for_forward = dict(os.environ if host_env is None else host_env)
    ns, passthrough = parse_container_args(argv)

    repo_root = repo_root_path()
    build_root = ns.local if ns.local is not None else repo_root

    if not ns.print_only and apply_host_dotenv:
        dotenv_state_dir = (
            Path(env_for_forward["HOME"]) / ".lmer"
            if env_for_forward.get("HOME")
            else lmer_state_dir()
        )
        apply_env_file_defaults(
            default_env_file_candidates(state_dir=dotenv_state_dir, cwd=Path.cwd()),
            only=_HOST_BUILD_ENV_VARS,
        )

    runtime_env = os.environ if host_env is None else env_for_forward
    if apply_host_dotenv and not ns.print_only:
        # Allow .env-seeded LMER_CONTAINER_RUNTIME for host runtime selection when unset in shell.
        if RUNTIME_ENV in os.environ and RUNTIME_ENV not in env_for_forward:
            runtime_env = {**env_for_forward, RUNTIME_ENV: os.environ[RUNTIME_ENV]}

    # The host build/pull settings as this launch sees them: the shell, then
    # the .env files. Read rather than applied, so --print sees the same
    # channel and registry as a launch without seeding the environment.
    build_env: Mapping[str, str] = env_for_forward
    if apply_host_dotenv:
        build_env = {**_dotenv_build_values(env_for_forward), **env_for_forward}
    try:
        channel = resolve_release_channel(ns.release_channel, build_env)
    except ReleaseChannelError as exc:
        print(f"lmer platform --container: {exc}", file=sys.stderr)
        return 2
    if channel == NEXT_RELEASE:
        return _run_next_release(
            ns, passthrough,
            runtime_env=runtime_env, build_env=build_env, repo_root=repo_root,
        )

    try:
        plan = build_container_command(
            ns, passthrough, host_env=runtime_env, repo_root=repo_root
        )
    except ContainerRunError as exc:
        print(f"lmer platform --container: {exc}", file=sys.stderr)
        return 2

    if ns.print_only:
        _emit_notes(plan.notes)
        print(shlex.join(plan.argv))
        return 0

    if ns.image and "/" in plan.image and ns.local is None:
        if not image_exists(plan.runtime, plan.image):
            if ns.no_build or os.environ.get("LMER_NO_AUTO_BUILD", "").lower() in (
                "1",
                "true",
                "yes",
            ):
                print(
                    f"lmer platform --container: image {plan.image} not found locally and pulls are disabled",
                    file=sys.stderr,
                )
                return 1
            if subprocess.call([plan.runtime, "pull", plan.image]) != 0:
                print(
                    f"lmer platform --container: failed to pull image {plan.image}",
                    file=sys.stderr,
                )
                return 1
    else:
        readiness = ensure_image(
            plan.runtime,
            plan.image,
            build_root,
            skip_build=ns.no_build,
            variant="core",
        )
        if not readiness.available:
            return 1

    ok, resolved_addons = ensure_addons(
        plan.runtime,
        [name for name, _ in plan.addons],
        build_root,
        skip_build=ns.no_build,
        pull_policy=ns.addon_pull,
        source_mode=env_for_forward.get("LMER_ADDON_SOURCE"),
    )
    if not ok:
        return 1

    # Recompute command if resolved addon refs changed or ensure notes match final refs.
    if resolved_addons != plan.addons:
        plan = build_container_command(
            ns,
            passthrough,
            host_env=runtime_env,
            repo_root=repo_root,
            addon_images=resolved_addons,
        )

    return _launch(plan)


def _launch(plan: ContainerRunPlan, extra_notes: Sequence[str] = ()) -> int:
    _emit_notes([*extra_notes, *plan.notes])
    rc = subprocess.call(plan.argv)
    if rc == 0 and plan.detached and plan.container_name:
        _emit_notes([
            f"started '{plan.container_name}' from {plan.image}",
            f"logs:    {plan.runtime} logs -f {plan.container_name}",
            f"secret:  {plan.runtime} exec {plan.container_name} lmer platform secret",
            f"restart: {plan.runtime} restart {plan.container_name}",
            "         a restart leaves every session read-only today — see",
            "         'Restart semantics' in docs/PLATFORM-CONTAINER.md",
        ])
    return rc


def _run_next_release(
    ns: argparse.Namespace,
    passthrough: Sequence[str],
    *,
    runtime_env: Mapping[str, str],
    build_env: Mapping[str, str],
    repo_root: Optional[Path],
) -> int:
    """``--release-channel next-release``: pull core, pin addon and sessions to its commit."""
    if ns.local is not None:
        print(
            "lmer platform --container: --release-channel next-release pulls published "
            "images and --local builds them from a checkout; use one or the other",
            file=sys.stderr,
        )
        return 2
    addon_names = list(resolve_addons(explicit_addons=["platform"]))
    try:
        registry = next_release_registry(build_env)
        # By value: the registry may come from a .env file the container's
        # own lmer never reads, and its sessions must find lmer:<sha7> there.
        pinned_env = {"LMER_REGISTRY": registry}
        # Every host prerequisite is checked before anything is pulled.
        plan = build_container_command(
            ns, passthrough, host_env=runtime_env, repo_root=repo_root,
            image=ns.image or f"{registry}:{NEXT_RELEASE_CORE_TAG}", addon_images=[],
        )
        pin = pin_next_release(
            plan.runtime,
            registry,
            addon_names,
            env=build_env,
            explicit_image=ns.image,
            no_pull=ns.no_build or get_bool_env("LMER_NO_AUTO_BUILD"),
            print_only=ns.print_only,
        )
        plan = build_container_command(
            ns, passthrough, host_env=runtime_env, repo_root=repo_root,
            image=pin.core_image, addon_images=pin.addon_images,
            pinned_env=pinned_env,
        )
    except (ContainerRunError, ReleaseChannelError) as exc:
        print(f"lmer platform --container: {exc}", file=sys.stderr)
        return getattr(exc, "exit_code", 2)

    if runtime_env.get("LMER_IMAGE"):
        pin.notes.append(
            f"LMER_IMAGE={runtime_env['LMER_IMAGE']} is forwarded and overrides the "
            f"session image, so sessions will not run lmer:{pin.sha}; unset it to keep "
            f"them on the pinned commit"
        )

    if ns.print_only:
        _emit_notes([*pin.notes, *plan.notes])
        print(shlex.join(plan.argv))
        return 0

    ok, resolved_addons = ensure_addons(
        plan.runtime,
        addon_names,
        None,
        skip_build=ns.no_build,
        pull_policy=ns.addon_pull,
        source_mode="registry",
        tags=pin.tags,
        remote_refs=pin.remote_refs,
    )
    if not ok:
        return 1
    if resolved_addons != plan.addons:
        plan = build_container_command(
            ns, passthrough, host_env=runtime_env, repo_root=repo_root,
            image=pin.core_image, addon_images=resolved_addons,
            pinned_env=pinned_env,
        )
    return _launch(plan, pin.notes)


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    host_env: Optional[Mapping[str, str]] = None,
) -> int:
    """CLI entry point for ``lmer platform --container``."""
    raw = list(sys.argv[1:] if argv is None else argv)
    return run_platform_container(
        raw,
        host_env=host_env,
        apply_host_dotenv=True,
    )
