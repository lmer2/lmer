"""Runtime OCI addon overlay registry, dependency resolution, and auto-pull.

Addons are tiny ``FROM scratch`` container images mounted read-only into session
and platform containers under ``/opt/addons/<name>`` using Podman's native
``--mount=type=image`` support. Version-coupled addons (``platform``) are built
from ``Containerfile.addons``, while standalone tool and harness overlays live
in ``ghcr.io/lmer2/addons/<name>:latest``.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from .build import (
    DEFAULT_REGISTRY,
    delete_image,
    image_exists,
    resolve_installed_image_tag,
)
from .log import error, info, success, warning
from .runtime import lmer_state_dir
from .util import get_bool_env

ADDONS_MOUNT_ROOT = "/opt/addons"
ADDONS_CONTAINERFILE = "Containerfile.addons"
DEFAULT_ADDON_IMAGE_PREFIX = "lmer-addon-"
DEFAULT_ADDON_REGISTRY = "ghcr.io/lmer2/addons"

ADDONS_ENV = "LMER_ADDONS"
NO_ADDONS_ENV = "LMER_NO_ADDONS"
ADDON_PULL_ENV = "LMER_ADDON_PULL"
ADDON_SOURCE_ENV = "LMER_ADDON_SOURCE"
ADDON_REGISTRY_ENV = "LMER_ADDON_REGISTRY"

ADDON_PULL_POLICIES = ("missing", "daily", "always", "never")
DEFAULT_ADDON_PULL = "daily"

ADDON_SOURCE_MODES = ("auto", "local", "registry")
DEFAULT_ADDON_SOURCE = "auto"

DAILY_PULL_MAX_AGE_SECONDS = 86400
PULL_FAILURE_BACKOFF_SECONDS = 3600


class UnknownAddonError(ValueError):
    """Raised when an addon name is not present in :data:`ADDONS`."""

    def __init__(self, name: str):
        known = ", ".join(sorted(ADDONS))
        super().__init__(f"Unknown addon {name!r} (known addons: {known})")
        self.name = name


@dataclass(frozen=True)
class AddonSpec:
    """Declarative specification of one runtime OCI overlay addon."""

    name: str
    description: str
    depends_on: tuple[str, ...] = ()
    cache_bust_arg: str = ""
    tag: str = "latest"
    versioned: bool = False

    @property
    def mount_point(self) -> str:
        """Read-only destination path inside the container."""
        return f"{ADDONS_MOUNT_ROOT}/{self.name}"


ADDONS: dict[str, AddonSpec] = {
    "node": AddonSpec(
        name="node",
        description="Node.js 24 LTS runtime (auto-dependency for node-based harnesses & playwright)",
        cache_bust_arg="NODE_CACHE_BUST",
    ),
    "claude": AddonSpec(
        name="claude",
        description="Claude Code native CLI",
        cache_bust_arg="CLAUDE_CACHE_BUST",
    ),
    "codex": AddonSpec(
        name="codex",
        description="OpenAI Codex CLI",
        depends_on=("node",),
        cache_bust_arg="CODEX_CACHE_BUST",
    ),
    "pi": AddonSpec(
        name="pi",
        description="pi-coding-agent CLI",
        depends_on=("node",),
        cache_bust_arg="PI_CACHE_BUST",
    ),
    "agy": AddonSpec(
        name="agy",
        description="Google Antigravity CLI (agy) standalone native binary",
        cache_bust_arg="AGY_CACHE_BUST",
    ),
    "chromium": AddonSpec(
        name="chromium",
        description="Playwright CLI and Chromium browser binary",
        depends_on=("node",),
        cache_bust_arg="CHROMIUM_CACHE_BUST",
    ),
    "service": AddonSpec(
        name="service",
        description="podman-remote client for service mode (target-exec / target-logs / target-switch)",
        cache_bust_arg="SERVICE_CACHE_BUST",
    ),
    "platform": AddonSpec(
        name="platform",
        description="Prebuilt Vue control UI and entrypoint for running lmer platform in a container",
        depends_on=("service",),
        cache_bust_arg="PLATFORM_CACHE_BUST",
        versioned=True,
    ),
}


def parse_addon_list(raw: str | None) -> list[str]:
    """Parse comma- and/or whitespace-separated addon names into normalized strings."""
    if not raw:
        return []
    tokens = re.split(r"[\s,]+", raw.strip())
    return [tok.lower() for tok in tokens if tok]


def resolve_addon_pull_policy(explicit: str | None = None) -> str:
    """Resolve addon pull/freshness policy: flag > ``LMER_ADDON_PULL`` > ``daily``."""
    raw = explicit if explicit is not None else os.environ.get(ADDON_PULL_ENV, "")
    policy = raw.strip().lower() or DEFAULT_ADDON_PULL
    if policy not in ADDON_PULL_POLICIES:
        raise ValueError(
            f"Invalid addon pull policy {raw!r} "
            f"(expected one of: {', '.join(ADDON_PULL_POLICIES)})"
        )
    return policy


def resolve_addon_source_mode(explicit: str | None = None) -> str:
    """Resolve addon provisioning source: explicit > ``LMER_ADDON_SOURCE`` > ``auto``."""
    raw = explicit if explicit is not None else os.environ.get(ADDON_SOURCE_ENV, "")
    mode = raw.strip().lower() or DEFAULT_ADDON_SOURCE
    if mode not in ADDON_SOURCE_MODES:
        raise ValueError(
            f"Invalid addon source mode {raw!r} "
            f"(expected one of: {', '.join(ADDON_SOURCE_MODES)})"
        )
    return mode


def has_local_addon_target(repo_root: Path | None, name: str) -> bool:
    """Return True if *repo_root*'s ``Containerfile.addons`` defines target *name*."""
    if repo_root is None:
        return False
    path = repo_root / ADDONS_CONTAINERFILE
    if not path.is_file():
        return False
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    return bool(
        re.search(rf"^FROM\s+\S+\s+AS\s+{re.escape(name)}\s*$", text, re.MULTILINE)
    )


def resolve_addon_tag(
    name: str,
    repo_root: Path | None = None,
    *,
    source_mode: str | None = None,
) -> str:
    """Resolve the image tag for addon *name*.

    Floating tool addons return ``latest`` (their default :attr:`AddonSpec.tag`).
    Version-coupled addons (``platform``) use ``latest`` when built locally from
    a checkout (staleness is tracked by :func:`addon_input_hash`) and otherwise
    pin to the installed ``lmer`` commit/version tag matching the ``core`` image.
    """
    spec = ADDONS.get(name)
    if spec is None:
        raise UnknownAddonError(name)
    if not spec.versioned:
        return spec.tag

    mode = resolve_addon_source_mode(source_mode)
    has_local_target = has_local_addon_target(repo_root, name)
    use_local = mode == "local" or (mode == "auto" and has_local_target)
    if use_local:
        return spec.tag

    return resolve_installed_image_tag() or spec.tag


def local_addon_image(name: str, tag: str | None = None) -> str:
    """Return the local Podman image reference for addon *name*."""
    spec = ADDONS.get(name)
    if spec is None:
        raise UnknownAddonError(name)
    resolved_tag = tag or spec.tag
    return f"{DEFAULT_ADDON_IMAGE_PREFIX}{spec.name}:{resolved_tag}"


def registry_addon_image(
    name: str, registry: str | None = None, tag: str | None = None
) -> str:
    """Return the remote registry image reference for addon *name*."""
    spec = ADDONS.get(name)
    if spec is None:
        raise UnknownAddonError(name)
    resolved_tag = tag or spec.tag
    if registry is None:
        addon_reg = (os.environ.get(ADDON_REGISTRY_ENV) or "").strip()
        if addon_reg:
            return f"{addon_reg.rstrip('/')}/{spec.name}:{resolved_tag}"
        if not spec.versioned:
            return f"{DEFAULT_ADDON_REGISTRY}/{spec.name}:{resolved_tag}"
        base_reg = (os.environ.get("LMER_REGISTRY") or DEFAULT_REGISTRY).strip()
        return f"{base_reg.rstrip('/')}-addon-{spec.name}:{resolved_tag}"
    if spec.versioned:
        return f"{registry.rstrip('/')}-addon-{spec.name}:{resolved_tag}"
    return f"{registry.rstrip('/')}/{spec.name}:{resolved_tag}"


def resolve_addons(
    *,
    session_harness: str | None = None,
    extra_harnesses: Iterable[str] = (),
    variant: str = "base",
    service_mode: bool = False,
    explicit_addons: Iterable[str] = (),
    disabled_addons: Iterable[str] = (),
) -> tuple[str, ...]:
    """Compute the topologically sorted tuple of addons for a session launch.

    Auto-selects built-in harness addons (for the session harness and any
    ``--agents`` child harnesses), ``chromium`` for the ``browser`` image
    variant, and ``service`` when service mode is active. Expands transitive
    ``depends_on`` dependencies and subtracts explicitly disabled addons.
    """
    explicit = [a.strip().lower() for a in explicit_addons if a and a.strip()]
    disabled = {a.strip().lower() for a in disabled_addons if a and a.strip()}
    for name in (*explicit, *disabled):
        if name not in ADDONS:
            raise UnknownAddonError(name)

    selected: set[str] = set()
    for candidate in (session_harness, *extra_harnesses):
        normalized = (candidate or "").strip().lower()
        if normalized in ADDONS:
            selected.add(normalized)
    if variant == "browser":
        selected.add("chromium")
    if service_mode:
        selected.add("service")
    selected.update(explicit)
    selected -= disabled

    # Expand transitive dependency closure while honoring explicit disables.
    resolved_set: set[str] = set()
    stack = sorted(selected)
    warned_disabled: set[tuple[str, str]] = set()
    while stack:
        current = stack.pop()
        if current in resolved_set:
            continue
        resolved_set.add(current)
        for dep in ADDONS[current].depends_on:
            if dep in disabled:
                pair = (current, dep)
                if pair not in warned_disabled:
                    warned_disabled.add(pair)
                    warning(
                        f"⚠️  Addon {current!r} depends on {dep!r}, which was disabled "
                        "via --no-addon / LMER_NO_ADDONS"
                    )
                continue
            if dep not in resolved_set:
                stack.append(dep)

    # Topological sort (dependencies before dependents, alphabetical tie-break).
    ordered: list[str] = []
    remaining = set(resolved_set)
    while remaining:
        ready = sorted(
            name
            for name in remaining
            if all(dep not in remaining for dep in ADDONS[name].depends_on)
        )
        if not ready:
            ready = sorted(remaining)
        ordered.append(ready[0])
        remaining.remove(ready[0])
    return tuple(ordered)


def addon_pull_marker_path(name: str) -> Path:
    """Path holding the last successful registry pull epoch timestamp for *name*."""
    return lmer_state_dir() / "addon-pulls" / f"{name}.ts"


def addon_pull_failure_marker_path(name: str) -> Path:
    """Path holding the last failed registry pull epoch timestamp for *name*."""
    return lmer_state_dir() / "addon-pulls" / f"{name}.fail.ts"


def addon_is_stale(
    name: str,
    *,
    max_age_seconds: float = DAILY_PULL_MAX_AGE_SECONDS,
    now: float | None = None,
) -> bool:
    """Return True if *name* has no recent recorded pull within *max_age_seconds*."""
    marker = addon_pull_marker_path(name)
    try:
        raw = marker.read_text(encoding="utf-8").strip()
        recorded = float(raw)
    except (OSError, ValueError):
        return True
    current_time = time.time() if now is None else now
    return (current_time - recorded) >= max_age_seconds


def addon_pull_in_backoff(
    name: str,
    *,
    backoff_seconds: float = PULL_FAILURE_BACKOFF_SECONDS,
    now: float | None = None,
) -> bool:
    """Return True if *name* failed a refresh within *backoff_seconds*."""
    marker = addon_pull_failure_marker_path(name)
    try:
        raw = marker.read_text(encoding="utf-8").strip()
        recorded = float(raw)
    except (OSError, ValueError):
        return False
    current_time = time.time() if now is None else now
    return (current_time - recorded) < backoff_seconds


def record_addon_pull(name: str, *, now: float | None = None) -> None:
    """Record the current pull timestamp for addon *name* and clear any failure backoff."""
    marker = addon_pull_marker_path(name)
    current_time = time.time() if now is None else now
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(f"{current_time:.3f}\n", encoding="utf-8")
    except OSError as exc:
        warning(f"⚠️  Could not record addon pull timestamp for {name}: {exc}")
    try:
        addon_pull_failure_marker_path(name).unlink(missing_ok=True)
    except OSError:
        pass


def record_addon_pull_failure(name: str, *, now: float | None = None) -> None:
    """Record a failed registry refresh timestamp for addon *name* (best-effort)."""
    marker = addon_pull_failure_marker_path(name)
    current_time = time.time() if now is None else now
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(f"{current_time:.3f}\n", encoding="utf-8")
    except OSError as exc:
        warning(f"⚠️  Could not record addon pull failure timestamp for {name}: {exc}")


_PLATFORM_WEB_IGNORED_DIRS = frozenset({"node_modules", "dist"})


def _iter_platform_web_files(web_dir: Path) -> Iterable[Path]:
    """Yield files under ``web/``, pruning host build/dependency dirs during traversal."""
    if not web_dir.is_dir():
        return
    paths: list[Path] = []
    for root, dirnames, filenames in os.walk(web_dir):
        dirnames[:] = sorted(d for d in dirnames if d not in _PLATFORM_WEB_IGNORED_DIRS)
        root_path = Path(root)
        for fname in sorted(filenames):
            candidate = root_path / fname
            if candidate.is_file():
                paths.append(candidate)
    for path in sorted(paths):
        yield path


def addon_input_hash(repo_root: Path, name: str | None = None) -> str:
    """Content hash of ``Containerfile.addons`` (and addon-specific inputs)."""
    h = hashlib.sha256()

    def _add_file(label: str, path: Path) -> None:
        h.update(label.encode())
        h.update(b"\0")
        try:
            h.update(path.read_bytes())
        except OSError:
            h.update(b"<absent>")
        h.update(b"\0")

    _add_file(ADDONS_CONTAINERFILE, repo_root / ADDONS_CONTAINERFILE)
    if name == "platform":
        entrypoint = Path("Ctl") / "container" / "platform-entrypoint.sh"
        _add_file(entrypoint.as_posix(), repo_root / entrypoint)
        web_dir = repo_root / "web"
        if web_dir.is_dir():
            for sub in _iter_platform_web_files(web_dir):
                rel = (Path("web") / sub.relative_to(web_dir)).as_posix()
                _add_file(rel, sub)
    return h.hexdigest()[:12]


def addon_local_build_marker_path(name: str) -> Path:
    """Path holding input hash and epoch timestamp of the last local addon build."""
    return lmer_state_dir() / "addon-builds" / f"{name}.meta"


def read_addon_local_build(name: str) -> tuple[str, float] | None:
    """Return ``(input_hash, build_epoch)`` for locally built *name*, or ``None``."""
    marker = addon_local_build_marker_path(name)
    try:
        raw = marker.read_text(encoding="utf-8").strip().split()
    except OSError:
        return None
    if len(raw) != 2:
        return None
    try:
        return raw[0], float(raw[1])
    except ValueError:
        return None


def record_addon_local_build(
    name: str, repo_root: Path, *, now: float | None = None
) -> None:
    """Record the addon's input hash and build timestamp (best-effort)."""
    marker = addon_local_build_marker_path(name)
    current_time = time.time() if now is None else now
    digest = addon_input_hash(repo_root, name=name)
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(f"{digest} {current_time:.3f}\n", encoding="utf-8")
    except OSError as exc:
        warning(f"⚠️  Could not record addon build metadata for {name}: {exc}")


def build_addon_local(
    runtime: str,
    name: str,
    repo_root: Path,
    *,
    pull: bool = True,
    bust_cache: bool = False,
    tag: str | None = None,
) -> int:
    """Build one ``FROM scratch`` addon overlay image from ``Containerfile.addons``."""
    spec = ADDONS.get(name)
    if spec is None:
        raise UnknownAddonError(name)
    local_ref = local_addon_image(name, tag=tag)
    cache_args: list[str] = []
    if bust_cache and spec.cache_bust_arg:
        cache_args = ["--build-arg", f"{spec.cache_bust_arg}={int(time.time())}"]
    cmd = [
        runtime,
        "build",
        *(["--pull"] if pull else []),
        *cache_args,
        "--target",
        spec.name,
        "-t",
        local_ref,
        "-f",
        ADDONS_CONTAINERFILE,
        ".",
    ]
    success(f"Building addon {spec.name} ({local_ref})...")
    return subprocess.call(cmd, cwd=str(repo_root))


def pull_addon(
    runtime: str,
    name: str,
    registry: str | None = None,
    *,
    tag: str | None = None,
    remote_ref: str | None = None,
) -> int:
    """Pull prebuilt addon overlay *name* from the registry and tag locally.

    *remote_ref* names the exact image to pull instead of deriving it from
    *registry* (the next-release channel's per-addon sources, #780).
    """
    remote_ref = remote_ref or registry_addon_image(name, registry=registry, tag=tag)
    local_ref = local_addon_image(name, tag=tag)
    info(f"Pulling addon {name} from {remote_ref}...")
    rc = subprocess.call([runtime, "pull", remote_ref])
    if rc != 0:
        return rc
    if remote_ref != local_ref:
        rc = subprocess.call([runtime, "tag", remote_ref, local_ref])
    return rc


def build_addons(
    runtime: str,
    addon_names: Iterable[str],
    repo_root: Path | None,
    *,
    force: bool = False,
    pull: bool = True,
    bust_cache: bool = False,
) -> bool:
    """Build local ``Containerfile.addons`` targets or pull standalone floating addons."""
    names = [n for n in addon_names]
    if not names:
        return True
    for name in names:
        spec = ADDONS.get(name)
        if spec is None:
            raise UnknownAddonError(name)
        local_ref = local_addon_image(name)
        if force and image_exists(runtime, local_ref):
            info(f"Removing existing addon image {local_ref}...")
            if not delete_image(runtime, local_ref):
                error(f"Failed to remove existing addon image {local_ref}")
                return False
        if has_local_addon_target(repo_root, name):
            assert repo_root is not None
            rc = build_addon_local(
                runtime, name, repo_root, pull=pull, bust_cache=bust_cache
            )
            if rc != 0:
                error(f"Addon {name!r} build failed with exit code {rc}")
                return False
            record_addon_local_build(name, repo_root)
            success(f"Addon {name} built ({local_ref})")
        elif not spec.versioned:
            info(
                f"Addon {name!r} has no local target in {ADDONS_CONTAINERFILE}; "
                f"pulling from {registry_addon_image(name)}..."
            )
            rc = pull_addon(runtime, name)
            if rc != 0:
                error(f"Addon {name!r} pull failed with exit code {rc}")
                return False
            record_addon_pull(name)
            success(f"Addon {name} pulled ({local_ref})")
        else:
            error(f"No {ADDONS_CONTAINERFILE} target {name!r} found in repo root")
            return False
    return True


def ensure_addons(
    runtime: str,
    addon_names: Iterable[str],
    repo_root: Path | None,
    *,
    skip_build: bool = False,
    pull_policy: str | None = None,
    source_mode: str | None = None,
    tags: Mapping[str, str] | None = None,
    remote_refs: Mapping[str, str] | None = None,
) -> tuple[bool, list[tuple[str, str]]]:
    """Ensure every active addon image is available locally for mounting.

    Returns ``(ok, [(addon_name, local_image_ref), ...])``.
    *tags* and *remote_refs* override, per addon, the resolved tag and the
    image pulled for it (the next-release channel's pins, #780).
    Honors ``LMER_ADDON_PULL`` (``daily`` default refreshes overlays older than
    24h with a 1-hour backoff after a failed refresh, falling back fail-soft to
    the cached local image). Local builds apply per addon whenever
    ``Containerfile.addons`` defines that target (``platform`` in this repo;
    floating addons come from ``ghcr.io/lmer2/addons/<name>:latest``).
    """
    names = list(addon_names)
    if not names:
        return True, []

    policy = resolve_addon_pull_policy(pull_policy)
    mode = resolve_addon_source_mode(source_mode)
    no_auto_build = skip_build or get_bool_env("LMER_NO_AUTO_BUILD")

    resolved: list[tuple[str, str]] = []
    for name in names:
        spec = ADDONS[name]
        has_local_target = has_local_addon_target(repo_root, name)
        use_local = mode == "local" or (mode == "auto" and has_local_target)
        tag = (tags or {}).get(name) or resolve_addon_tag(
            name, repo_root, source_mode=mode
        )
        remote_ref = (remote_refs or {}).get(name)
        tag_kwargs = {"tag": tag} if tag != spec.tag else {}
        pull_kwargs = {**tag_kwargs, "remote_ref": remote_ref} if remote_ref else tag_kwargs
        local_ref = local_addon_image(name, tag=tag)
        exists = image_exists(runtime, local_ref)

        if use_local:
            if not exists:
                if no_auto_build or policy == "never":
                    error(
                        f"Addon image {local_ref} not found and auto-build is disabled"
                    )
                    return False, []
                if not has_local_target:
                    if spec.versioned:
                        error(f"Addon {name!r} is not defined in {ADDONS_CONTAINERFILE}")
                    else:
                        error(
                            f"Addon {name!r} is not defined in {ADDONS_CONTAINERFILE}; "
                            "standalone recipes live at https://github.com/lmer2/addons "
                            f"(unset {ADDON_SOURCE_ENV}=local to pull prebuilt images)"
                        )
                    return False, []
                assert repo_root is not None
                rc = build_addon_local(runtime, name, repo_root, **tag_kwargs)
                if rc != 0:
                    error(f"Addon {name!r} build failed with exit code {rc}")
                    return False, []
                record_addon_local_build(name, repo_root)
                resolved.append((name, local_ref))
                continue

            if has_local_target and not no_auto_build and policy != "never":
                assert repo_root is not None
                recorded = read_addon_local_build(name)
                current_hash = addon_input_hash(repo_root, name=name)
                input_changed = recorded is None or recorded[0] != current_hash
                # Versioned addons (e.g. platform UI) rebuild only on source input
                # drift or --addon-pull always, never on a 24h wall-clock timer.
                time_refresh = policy == "always" or (
                    policy == "daily"
                    and not spec.versioned
                    and (
                        recorded is None
                        or (time.time() - recorded[1]) >= DAILY_PULL_MAX_AGE_SECONDS
                    )
                )
                if input_changed or time_refresh:
                    rc = build_addon_local(
                        runtime, name, repo_root, bust_cache=time_refresh, **tag_kwargs
                    )
                    if rc == 0:
                        record_addon_local_build(name, repo_root)
                        success(f"Refreshed local addon {name} ({local_ref})")
                    else:
                        warning(
                            f"⚠️  Could not refresh local addon {name!r} "
                            f"(exit {rc}); continuing with cached {local_ref}"
                        )
            resolved.append((name, local_ref))
            continue

        # Registry mode (standalone addons, installed CLI, or LMER_ADDON_SOURCE=registry)
        if not exists:
            if no_auto_build or policy == "never":
                error(
                    f"Addon image {local_ref} not found locally and addon pulls are disabled"
                )
                return False, []
            rc = pull_addon(runtime, name, **pull_kwargs)
            if rc != 0:
                error(
                    f"Failed to pull required addon {name!r} from "
                    f"{remote_ref or registry_addon_image(name, tag=tag)}."
                )
                if spec.versioned:
                    error("Build locally from a checkout (`lmer build --local <checkout> --addon platform`) or check registry access.")
                else:
                    error(
                        f"Check registry access (or override with {ADDON_REGISTRY_ENV}; "
                        "floating addon recipes live in https://github.com/lmer2/addons)."
                    )
                return False, []
            record_addon_pull(name)
            resolved.append((name, local_ref))
            continue

        should_refresh = policy == "always" or (
            policy == "daily"
            and not spec.versioned
            and addon_is_stale(name)
            and not addon_pull_in_backoff(name)
        )
        if should_refresh and not skip_build:
            rc = pull_addon(runtime, name, **pull_kwargs)
            if rc == 0:
                record_addon_pull(name)
                success(f"Refreshed addon {name} ({local_ref})")
            else:
                record_addon_pull_failure(name)
                warning(
                    f"⚠️  Could not refresh addon {name!r} from registry "
                    f"(exit {rc}); continuing with cached {local_ref} "
                    f"(will retry after {PULL_FAILURE_BACKOFF_SECONDS // 60}m)"
                )
        resolved.append((name, local_ref))

    return True, resolved


def build_addon_mounts(addon_images: Sequence[tuple[str, str]]) -> list[str]:
    """Build Podman ``--mount type=image,...,rw=false`` args for active addons."""
    args: list[str] = []
    for name, image_ref in addon_images:
        args += [
            "--mount",
            f"type=image,source={image_ref},destination={ADDONS_MOUNT_ROOT}/{name},rw=false",
        ]
    return args
