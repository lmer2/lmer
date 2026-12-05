"""
Container runtime detection and configuration.

This module handles:
- Detecting Podman container runtime
- Building base container run arguments with resource limits
- Constructing environment variable arguments
- Determining repository root path and install mode
- TTY configuration for interactive sessions
"""

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import Enum
from functools import lru_cache
from pathlib import Path
from typing import Callable, List, Optional

import yaml
from dotenv import dotenv_values, load_dotenv

from .log import warning
from .util import FALSY_VALUES, TRUTHY_VALUES, env_name_segment, get_bool_env


class InstallMode(Enum):
    """How the lmer CLI was installed and is being run."""

    DEVELOPER = "developer"  # Running from a git checkout
    INSTALLED = "installed"  # Installed via uv tool install (no local repo)


class RuntimeErrorDetect(Exception):
    """Exception raised when no container runtime is found."""
    pass


_LMER_STATE_DIR = Path.home() / ".lmer"

# Default container PID limit. Caps the number of processes a session's
# container may spawn (a fork-bomb / runaway safety bound). Overridable via
# LMER_PIDS_LIMIT — see _resolve_pids_limit() and docs/LMER-CLI.md. Raising
# this is the host-kernel-agnostic mitigation for the cgroup-v1 pids-controller
# counter leak on older kernels (e.g. RHEL 8 / 4.18), where phantom fork
# entries accumulate and prematurely exhaust the cap.
DEFAULT_PIDS_LIMIT = "512"

# Default container CPU quota, passed as --cpus. One core is the conservative
# baseline; overridable via LMER_CPUS — see _resolve_cpus() and
# docs/LMER-CLI.md — because a single core throttles parallel workloads (test
# suites, builds) on hosts with cores to spare.
DEFAULT_CPUS = "1"

# Default container memory cap, passed as --memory. Overridable via
# LMER_MEMORY — see _resolve_memory() and docs/LMER-CLI.md.
DEFAULT_MEMORY = "2g"


#: The kernel's own answer, read rather than shelled out for. ``1`` is
#: enforcing, ``0`` permissive; the file exists only while selinuxfs is mounted,
#: which is exactly the condition under which SELinux can be enforcing at all.
SELINUX_ENFORCE_PATH = Path("/sys/fs/selinux/enforce")


@lru_cache(maxsize=1)
def _is_selinux_enforcing() -> bool:
    """Whether SELinux is enabled and enforcing.

    Reads :data:`SELINUX_ENFORCE_PATH` first and only falls back to
    ``getenforce``. The order is load-bearing rather than an optimisation: this
    is called from *inside* the platform container as well as on a host
    (``lmer platform`` spawns sessions from there), and the container image
    carries no ``selinux-utils`` — so a ``getenforce``-only probe answers "not
    enforcing" on an enforcing host, every spawned session loses
    ``--security-opt label=disable`` and the ``,z`` relabel suffix on its bind
    mounts (:func:`base_run_args`, ``mounts.selinux_opt``), and the session dies
    on AVC denials against ``/workspace`` and its mounted credentials. selinuxfs
    is visible in the container on such a host, so reading it removes the
    package dependency for every caller instead of adding one to one image.

    The shell-out stays as the fallback for a host where selinuxfs is mounted
    somewhere else. Both branches answer ``False`` when they cannot tell: a
    wrong "enforcing" adds relabel flags a non-SELinux runtime rejects outright,
    while a wrong "not enforcing" degrades to today's behaviour.
    """
    try:
        raw = SELINUX_ENFORCE_PATH.read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass
    else:
        return raw.strip() == "1"

    try:
        result = subprocess.run(
            ["getenforce"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return result.returncode == 0 and result.stdout.strip().lower() == "enforcing"
    except (subprocess.SubprocessError, FileNotFoundError):
        return False


def _user_cgroup_controllers_path() -> Path:
    """Path to cgroup.controllers for the current user's systemd user slice."""
    uid = os.getuid()
    return Path(
        f"/sys/fs/cgroup/user.slice/user-{uid}.slice/"
        f"user@{uid}.service/cgroup.controllers"
    )


def _available_controllers() -> "set[str] | None":
    """Cgroup v2 controllers delegated to the user's systemd slice.

    Returns the (possibly empty) controller set read from the user slice's
    ``cgroup.controllers``, or ``None`` when the delegation gate does not
    apply — the file is missing or unreadable (cgroup v1 hosts, root podman
    where ``user@0.service`` typically doesn't exist, exotic layouts).

    ``None`` and ``set()`` are deliberately distinct: an *empty set* means
    "cgroup v2 user slice exists and nothing is delegated" (the crun-abort
    case the gate exists for), while ``None`` means "we cannot tell —
    keep prior behavior and pass the resource flags unchanged." Collapsing
    the two would silently drop the ``--pids-limit`` fork-bomb bound on
    hosts where the limits worked fine before.
    """
    try:
        path = _user_cgroup_controllers_path()
        if not path.exists():
            return None
        return set(path.read_text().split())
    except OSError:
        return None


#: Names the runtime explicitly instead of detecting it. Kept as a configuration
#: validation point: only ``podman`` is supported.
RUNTIME_ENV = "LMER_CONTAINER_RUNTIME"

_SUPPORTED_RUNTIMES = ("podman",)


def detect_runtime() -> str:
    """
    Detect available Podman runtime on the system.

    ``LMER_CONTAINER_RUNTIME`` must be ``podman`` (trimmed, case-insensitive)
    when set and must name a binary on PATH. Setting ``docker`` or any other
    runtime raises :class:`RuntimeErrorDetect` rather than falling back silently.

    Returns:
        'podman'

    Raises:
        RuntimeErrorDetect: If the override is invalid or not on PATH, or
            Podman is not found
    """
    override = (os.environ.get(RUNTIME_ENV) or "").strip().lower()
    if override:
        if override == "docker":
            raise RuntimeErrorDetect(
                f"{RUNTIME_ENV}={os.environ[RUNTIME_ENV]!r} is not supported; "
                f"lmer requires podman (Docker support was removed)"
            )
        if override not in _SUPPORTED_RUNTIMES:
            raise RuntimeErrorDetect(
                f"{RUNTIME_ENV}={os.environ[RUNTIME_ENV]!r} is not supported; "
                f"use podman"
            )
        if not shutil.which(override):
            raise RuntimeErrorDetect(
                f"{RUNTIME_ENV}={override} but {override} is not on PATH"
            )
        return override
    if shutil.which("podman"):
        return "podman"
    raise RuntimeErrorDetect("Podman not found in PATH. Install Podman to use lmer.")


#: The detach sequence on every console lmer attaches, replacing Podman's
#: default Ctrl-P Ctrl-Q, which swallows input (Ctrl-P is history-up in most
#: TUIs). Detach keys belong to the attaching client (`start`/`attach`), not
#: the container.
DETACH_KEYS = "ctrl-],ctrl-\\"

#: Seconds a stop waits before killing a session container: room for the
#: in-container session-end backstop
#: (lmer_cli.container.clone_and_exec.SESSION_END_TIMEOUT_SECONDS) on every
#: stop, rather than the runtimes' 10 s default.
STOP_TIMEOUT_SECONDS = 200

#: Labels lmer puts on every session container (#444). The platform finds its
#: sessions by them after a restart.
LABEL_MANAGED = "io.lmer.managed"
LABEL_LAUNCHER = "io.lmer.launcher"
LABEL_REPO_HOST = "io.lmer.repo.host"
LABEL_REPO_PROJECT = "io.lmer.repo.project"
LABEL_RUN_SLUG = "io.lmer.run.slug"
LABEL_PLATFORM_SESSION = "io.lmer.platform.session"
#: Which platform started it, so two platforms sharing one runtime never
#: adopt or remove each other's containers.
LABEL_PLATFORM_INSTANCE = "io.lmer.platform.instance"


def container_labels(
    *,
    repo_host: Optional[str],
    repo_project: Optional[str],
    run_slug: Optional[str],
    platform_session: Optional[str],
    platform_instance: Optional[str] = None,
) -> List[str]:
    """``--label`` arguments identifying a session container's run. Never a
    secret: labels are readable by anyone who can list containers."""
    labels = {
        LABEL_MANAGED: "1",
        LABEL_LAUNCHER: "platform" if platform_session else "cli",
        LABEL_PLATFORM_INSTANCE: platform_instance,
        LABEL_REPO_HOST: repo_host,
        LABEL_REPO_PROJECT: repo_project,
        LABEL_RUN_SLUG: run_slug,
        LABEL_PLATFORM_SESSION: platform_session,
    }
    args: List[str] = []
    for key, value in labels.items():
        if value:
            args += ["--label", f"{key}={value}"]
    return args


#: Longest name lmer gives a container: a DNS label's length, short enough for
#: a ``ps`` column. Only the slug is ever cut.
NAME_MAX = 63
NAME_PREFIX = "lmer"
#: Hex digits of a random name suffix (a CLI run's, and any retry's).
NAME_RANDOM_HEX = 6
#: Most hex digits a session id lends the suffix, so the cap holds for any id.
NAME_SESSION_HEX_MAX = 12
_NAME_UNSAFE = re.compile(r"[^a-zA-Z0-9_.-]+")
_TRAILING_HEX = re.compile(r"-([0-9a-fA-F]+)$")


def _name_part(text: Optional[str]) -> str:
    """*text* in the runtimes' name charset (``[a-zA-Z0-9][a-zA-Z0-9_.-]*``)."""
    return re.sub(r"-{2,}", "-", _NAME_UNSAFE.sub("-", text or "")).strip("-_.")


def container_name(
    run_slug: Optional[str], platform_session: Optional[str] = None, *, retry: bool = False
) -> str:
    """The ``--name`` of a session container: ``lmer-<run slug>-<suffix>``.

    The suffix is the platform session id's trailing hex, or random for a CLI run
    and for a *retry* after a name conflict. With no slug a platform session is
    ``lmer-<session id>``, a CLI run ``lmer-<suffix>``. For humans reading
    ``ps``; lmer itself finds its containers by label and id.
    """
    head = _name_part(run_slug)
    session = _name_part(platform_session)
    match = _TRAILING_HEX.search(session)
    if retry or not session or (head and not match):
        suffix = secrets.token_hex(NAME_RANDOM_HEX // 2)
    elif head:
        suffix = match.group(1).lower()[-NAME_SESSION_HEX_MAX:]
    else:
        head, suffix = session, ""
    if retry and not head:
        head = session
    room = NAME_MAX - len(NAME_PREFIX) - 1 - (len(suffix) + 1 if suffix else 0)
    head = head[:room].rstrip("-_.")
    return "-".join(part for part in (NAME_PREFIX, head, suffix) if part)


def tty_flags() -> List[str]:
    """
    Determine TTY flags for container.

    Returns:
        ['-it'] if stdin is a TTY, empty list otherwise
    """
    # mimic lmer: use -it if stdin is a tty
    if sys.stdin.isatty():
        return ["-it"]
    return []


def _is_lmer_pyproject(path: Path) -> bool:
    """Check if a pyproject.toml belongs to lmer."""
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
        return data.get("project", {}).get("name") in ("lmer", "lmer-cli")
    except (OSError, tomllib.TOMLDecodeError):
        return False


#: Explicitly forces ``detect_install_mode()`` to ``installed`` or ``developer``.
#: Used by the containerized platform running on the ``core`` image so
#: ``repo_root_path()`` returns ``None`` instead of ``/Agents/global``.
INSTALL_MODE_ENV = "LMER_INSTALL_MODE"


def detect_install_mode() -> InstallMode:
    """
    Detect whether lmer is running from a git checkout or an installed package.

    Developer mode: __file__ is inside a directory tree containing a
    pyproject.toml with project.name == "lmer" (or legacy "lmer-cli").

    Installed mode: No such pyproject.toml found (e.g. uv tool install
    places the package in an isolated venv).

    ``LMER_INSTALL_MODE`` (``installed`` or ``developer``, case-insensitive)
    overrides detection when set to a recognized value.

    Returns:
        InstallMode.DEVELOPER or InstallMode.INSTALLED
    """
    override = os.environ.get(INSTALL_MODE_ENV, "").strip().lower()
    if override == InstallMode.INSTALLED.value:
        return InstallMode.INSTALLED
    if override == InstallMode.DEVELOPER.value:
        return InstallMode.DEVELOPER
    if override:
        warning(
            f"Ignoring unrecognized {INSTALL_MODE_ENV}={override!r} "
            "(expected 'installed' or 'developer')"
        )

    p = Path(__file__).resolve()
    for parent in [p] + list(p.parents):
        pyproject = parent / "pyproject.toml"
        if pyproject.exists() and _is_lmer_pyproject(pyproject):
            return InstallMode.DEVELOPER
    return InstallMode.INSTALLED


def repo_root_path() -> Path | None:
    """
    Find the root path of the lmer repository.

    Searches up the directory tree from this file for a pyproject.toml
    belonging to lmer.

    Returns:
        Path to repository root in developer mode, None in installed mode.
    """
    if detect_install_mode() == InstallMode.INSTALLED:
        return None
    p = Path(__file__).resolve()
    for parent in [p] + list(p.parents):
        pyproject = parent / "pyproject.toml"
        if pyproject.exists() and _is_lmer_pyproject(pyproject):
            return parent
    return None


def lmer_state_dir() -> Path:
    """
    Get the directory for LMER runtime state (~/.lmer/).

    Used for container-home, .env, and other persistent data
    in both developer and installed modes.

    Returns:
        Path to ~/.lmer/
    """
    return _LMER_STATE_DIR


def apply_env_file_defaults(
    candidates: "list[tuple[str, Path]]",
    *,
    references_from_environ: bool = False,
    only: "tuple[str, ...] | None" = None,
) -> "dict[str, str]":
    """Seed ``os.environ`` from ``.env`` files, first-wins, and report the sources.

    First-wins: an exported variable is never overwritten, and earlier
    candidates outrank later ones, so callers pass them highest-priority first.
    The one implementation of that precedence (issue #67), shared by the CLI,
    ``lmer platform`` and ``lmer-slack-listener``. It lives here rather than in
    ``cli`` because ``slack_chat`` is imported *by* ``lmer_cli``.

    *references_from_environ* picks how a ``${VAR}`` reference **inside** a file
    resolves: file-first by default (the CLI's behaviour), environment-first
    when True (the listener's, pre-#67). It is a parameter because both are
    behaviour somebody depends on. The referenced variable itself obeys
    first-wins either way, so only composed values differ.

    *only* limits the load to those names. ``load_dotenv`` cannot be limited,
    so it cannot be combined with *references_from_environ*.

    Returns ``{var: "…description…"}`` for ``--show-env`` attribution.
    """
    if only is not None and references_from_environ:
        raise ValueError("only= cannot be combined with references_from_environ=True")
    sources: "dict[str, str]" = {}
    for location, env_file in candidates:
        if not env_file.exists():
            continue
        if references_from_environ:
            # The only public entry point that interpolates against os.environ.
            # It writes the variables itself, so the names it added are the
            # source map.
            before = set(os.environ)
            load_dotenv(dotenv_path=str(env_file), override=False)
            for key in set(os.environ) - before:
                sources[key] = f".env ({location})"
            continue
    for key, (value, location) in read_env_file_defaults(candidates, only=only).items():
        if key not in os.environ:
            os.environ[key] = value
            sources[key] = f".env ({location})"
    return sources


def read_env_file_defaults(
    candidates: "list[tuple[str, Path]]",
    *,
    only: "Iterable[str] | None" = None,
) -> "dict[str, tuple[str, str]]":
    """``{var: (value, location)}`` the ``.env`` files define, first file wins.

    The file half of :func:`apply_env_file_defaults`, without touching
    ``os.environ``, for callers that must see the files' values without
    seeding the environment (``lmer platform --container --print``, #780).
    ``${VAR}`` references resolve file-first, as there.
    """
    wanted = set(only) if only is not None else None
    found: "dict[str, tuple[str, str]]" = {}
    for location, env_file in candidates:
        if not env_file.exists():
            continue
        for key, value in dotenv_values(dotenv_path=str(env_file)).items():
            if wanted is not None and key not in wanted:
                continue
            if value is not None and key not in found:
                found[key] = (value, location)
    return found


def env_file_disagreements(
    candidates: "list[tuple[str, Path]]", names: "Iterable[str]"
) -> "list[tuple[str, Path]]":
    """Exported *names* that the ``.env`` files would set to another value.

    Call it before :func:`apply_env_file_defaults` seeds ``os.environ``, so
    every *name* still present there is an export. Compares against the value
    first-wins would pick from *candidates* and returns ``(name, file)`` for
    each disagreement — never a value, since the callers' names are secrets.
    """
    disagreements: "list[tuple[str, Path]]" = []
    for name in names:
        exported = os.environ.get(name)
        if exported is None:
            continue
        for _location, env_file in candidates:
            if not env_file.exists():
                continue
            in_file = dotenv_values(dotenv_path=str(env_file)).get(name)
            if in_file is None:
                continue
            if in_file.strip() != exported.strip():
                disagreements.append((name, env_file))
            break
    return disagreements


def default_env_file_candidates(
    *, state_dir: "Path | None" = None, cwd: "Path | None" = None
) -> "list[tuple[str, Path]]":
    """The standard ``.env`` search order: working directory, then the state dir."""
    return [
        ("working directory", (cwd or Path.cwd()) / ".env"),
        ("lmer state dir", (state_dir or lmer_state_dir()) / ".env"),
    ]


def env_files_isolated() -> bool:
    """Whether this launch should skip the default ``.env`` files.

    ``LMER_ENV_ISOLATED`` is read from the exported environment only. The
    default files are exactly what isolation skips, so a value living in one
    of them cannot turn isolation on for the launch that would have read it.
    ``--env-only`` is the per-invocation flag equivalent; callers combine the
    two and pass the result explicitly rather than re-reading here.
    """
    return get_bool_env("LMER_ENV_ISOLATED")


@dataclass(frozen=True)
class LaunchScope:
    """What a launch is, for the scoped resource variables (issue #453).

    ``task_id`` is the taskdef id the session runs (``None`` under
    ``--no-task``) and ``repo_project`` the repository's project path —
    ``agents/global``, host dropped — or ``None`` for a session with no
    repository. Neither is trusted to be a legal env-var segment as it stands:
    both are directory- and forge-supplied names, normalised on the way into a
    variable name by :func:`resource_env_names`.
    """

    task_id: "str | None" = None
    repo_project: "str | None" = None


def resource_env_names(knob: str, scope: "LaunchScope | None") -> List[str]:
    """Every variable that can set *knob* for this launch, most specific first.

    ``LMER_<TASK>__<REPO>__<KNOB>`` > ``LMER_<TASK>_<KNOB>`` > ``LMER_<KNOB>``
    (issue #453), so an operator can pin a taskdef's allocation — or one
    taskdef's allocation on one repository — without it bleeding into every
    other session.

    Specificity decides, and the layer a value arrived through does not: by the
    time a container is built, exports, ``.env`` files and the selected
    preset's ``env`` have all been merged into ``os.environ``
    (:func:`apply_env_file_defaults`, ``cli._resolve_and_apply_preset``), so
    this ladder reads one already-merged environment. That is what stops a
    general ``LMER_MEMORY`` — exported, or carried by whichever preset the
    model selection happened to pick — from masking the taskdef's own value.

    The single home of the candidate list: the resolvers read it and so does
    anything that needs to say which variables were consulted, so "what is
    read" cannot drift from "what is reported".

    A scope whose ids normalise to nothing contributes no tier, leaving the
    generic name — never a malformed one.
    """
    task = env_name_segment(scope.task_id) if scope else None
    repo = env_name_segment(scope.repo_project) if scope else None
    names: List[str] = []
    if task and repo:
        names.append(f"LMER_{task}__{repo}__{knob}")
    if task:
        names.append(f"LMER_{task}_{knob}")
    names.append(f"LMER_{knob}")
    return names


def _resolve_limit_env(
    names: "list[str]",
    default: str,
    validator: Callable[[str], str | None],
    hint: str,
) -> "tuple[str, str]":
    """Resolve one container resource limit from a candidate ladder.

    The shared skeleton behind :func:`_resolve_pids_limit`,
    :func:`_resolve_cpus` and :func:`_resolve_memory`: walk *names* most
    specific first (:func:`resource_env_names`), reading, stripping and
    handing what remains to ``validator``. Unset or empty (after stripping) is
    not a misconfiguration — it is the ordinary "no override" case and falls
    through to the next candidate without consulting ``validator``.

    ``validator`` returns the string to hand the runtime rather than a bool,
    so a limit whose accepted spelling differs from what was typed can
    normalise it on the way through (``LMER_PIDS_LIMIT=' +5 '`` resolves to
    ``5``); ``None`` means rejected. Each validator's docstring is the single
    home for that limit's grammar and why it is drawn where it is.

    A rejected value warns and falls through to the **next candidate** rather
    than to the default (issue #453): a typo'd ``LMER_DEVELOP_MEMORY`` beside a
    good ``LMER_MEMORY`` lands on the general value, which is what the operator
    who set both would expect, and lands on the default only when nothing else
    answers. Rejection is never an abort and never a pass-through, which is the
    safety property these limits exist for: a misconfigured value must not
    silently weaken or remove the bound, and must not stop a session launching
    either.

    Warnings are emitted after the walk rather than during it, so each one
    names the bound that actually took effect. Naming the next *set* candidate
    as it went would have predicted a value it had not validated — with two bad
    candidates the first warning would name the second, which is then rejected
    too.

    Returns ``(value, source)`` — the string to pass the runtime, and the
    variable that supplied it or ``"default"``. The source travels because the
    launch diagnostics report it; see :func:`resource_limit_plan`.
    """
    value, source = default, "default"
    rejected: "list[tuple[str, str]]" = []
    for name in names:
        raw = os.environ.get(name, "").strip()
        if not raw:
            continue
        accepted = validator(raw)
        if accepted is None:
            rejected.append((name, raw))
            continue
        value, source = accepted, name
        break
    if source != "default":
        outcome = f"using {source} ({value})"
    elif value:
        outcome = f"using the default {value}"
    else:
        outcome = "leaving the resource disabled"
    for name, raw in rejected:
        warning(f"⚠️  Ignoring invalid {name}={raw!r} ({hint}); {outcome}")
    return value, source


def _valid_pids_limit(raw: str) -> str | None:
    """Accept ``raw`` as a ``--pids-limit`` value, or None to reject it.

    The grammar:

    - any positive integer → that value. Raising the cap is the
      host-kernel-agnostic mitigation for the cgroup-v1 pids-controller
      counter leak, where phantom fork entries accumulate and prematurely
      exhaust the cap.
    - ``-1`` → ``"-1"``, Docker/Podman "unlimited" — an escape hatch for
      badly leaking hosts where any finite cap eventually fills with phantom
      entries.
    - anything else — ``0``, other negatives, non-numeric — is rejected, so a
      misconfigured value can never silently weaken or disable the fork-bomb
      safety bound; :func:`_resolve_limit_env` warns and keeps
      :data:`DEFAULT_PIDS_LIMIT`.

    An accepted value is returned as ``str(int(raw))``, so an in-grammar
    spelling the runtimes would take anyway (``+5``, ``007``) reaches them
    normalised.
    """
    try:
        value = int(raw)
    except ValueError:
        return None
    if value > 0 or value == -1:
        return str(value)
    return None


#: The fork-bomb bound stays global-only: no taskdef- or repo-scoped spelling
#: (issue #453 keeps PID policy as it is), so its ladder is one name long.
PIDS_LIMIT_ENV = "LMER_PIDS_LIMIT"


def _resolve_pids_limit() -> "tuple[str, str]":
    """The container ``--pids-limit`` value, from ``LMER_PIDS_LIMIT``."""
    return _resolve_limit_env(
        [PIDS_LIMIT_ENV],
        DEFAULT_PIDS_LIMIT,
        _valid_pids_limit,
        "must be a positive integer, or -1 for unlimited",
    )


# The only shape accepted for --cpus; see _valid_cpus for the grammar and why
# it is drawn where it is.
_CPUS_RE = re.compile(r"^\d+(\.\d{1,9})?$", re.ASCII)

# The only shape accepted for --memory; see _valid_memory for the grammar and
# why it is drawn where it is.
_MEMORY_RE = re.compile(r"^(\d+)(b|k|m|g|kb|mb|gb)?$", re.IGNORECASE | re.ASCII)

# Magnitude bound for --cpus. docker encodes the value as int64 nano-CPUs, and
# magnitudes near 2**64/1e9 wrap to 0 — the daemon's "unset" encoding — so an
# in-grammar value could silently remove the CPU bound (measured on the wire in
# the !211 review). 4096 is orders of magnitude below the wrap and above any
# real host.
_MAX_CPUS = 4096.0

# Floor for --memory, docker's documented minimum allocation (6m). Below it the
# runtime refuses to start the container, so pre-screen to warn-and-default
# instead of aborting the launch over a forgotten unit suffix.
_MIN_MEMORY_BYTES = 6 * 1024**2

_MEMORY_UNIT_BYTES = {
    "": 1,
    "b": 1,
    "k": 1024,
    "kb": 1024,
    "m": 1024**2,
    "mb": 1024**2,
    "g": 1024**3,
    "gb": 1024**3,
}


def _valid_cpus(raw: str) -> str | None:
    """Accept ``raw`` as a ``--cpus`` value, or None to reject it.

    The grammar: a positive decimal literal (:data:`_CPUS_RE`) up to
    :data:`_MAX_CPUS`, integers and fractions alike — ``2``, ``0.5``, ``1.5``
    are all valid to both runtimes, and raising the value is what lets
    parallel workloads use more of the host's cores. Deliberately a subset of
    what the runtimes parse (docker also takes ``1e2``, ``3/2``, ``"1."``),
    because a rejected spelling only costs warn-and-default while a passed
    one must not abort the launch. The pattern is ASCII-only, since Python's
    ``\\d`` otherwise matches non-ASCII digits the runtimes reject, and takes
    at most 9 fractional digits, since docker's nano-CPU parser rejects finer
    values as "too precise".

    Anything else — ``0``, negatives, ``inf``/``nan``/scientific notation,
    non-numeric, magnitudes past :data:`_MAX_CPUS` (which could wrap to the
    runtime's "unset" encoding) — is rejected, and :func:`_resolve_limit_env`
    warns and tries the next candidate in the ladder, reaching
    :data:`DEFAULT_CPUS` when none answers. There is no "unlimited" spelling: a
    misconfigured value must never silently remove the CPU bound.
    """
    if _CPUS_RE.match(raw) and 0 < float(raw) <= _MAX_CPUS:
        return raw
    return None


CPUS_HINT = f"must be a positive number of cores up to {_MAX_CPUS:g}, e.g. 2 or 0.5"


def _resolve_cpus(scope: "LaunchScope | None" = None) -> "tuple[str, str]":
    """The container ``--cpus`` value, from the ``CPUS`` ladder for *scope*."""
    return _resolve_limit_env(
        resource_env_names("CPUS", scope),
        DEFAULT_CPUS,
        _valid_cpus,
        CPUS_HINT,
    )


def parse_memory_bytes(raw: str) -> int | None:
    """Parse a byte-size string matching :data:`_MEMORY_RE` into bytes."""
    match = _MEMORY_RE.match(raw)
    if not match:
        return None
    return int(match.group(1)) * _MEMORY_UNIT_BYTES[(match.group(2) or "").lower()]


def _valid_memory(raw: str) -> str | None:
    """Accept ``raw`` as a ``--memory`` value, or None to reject it.

    The grammar: an integer with an optional unit suffix (:data:`_MEMORY_RE`)
    — ``b``/``k``/``m``/``g`` or their two-letter forms, case-insensitive,
    bytes when omitted — resolving to at least :data:`_MIN_MEMORY_BYTES`.
    Deliberately a subset of the runtimes' size grammar (which also takes
    fractions like ``2.5g`` and ``t``/``tb`` suffixes), on the same
    warn-and-default rationale as :func:`_valid_cpus`.

    Anything else — sizes below the runtime's minimum (e.g. a bare ``8``
    meaning eight bytes), ``0``, negatives, fractions, unknown suffixes,
    non-numeric — is rejected, and :func:`_resolve_limit_env` warns and tries
    the next candidate in the ladder, reaching :data:`DEFAULT_MEMORY` when none
    answers. As with :func:`_valid_cpus`, there is no
    "unlimited" spelling: a misconfigured value must never silently remove
    the memory bound. (Oversized values need no ceiling here: the runtime's
    int64 saturation is negative, not the "unset" encoding, so they fail
    loudly at launch.)
    """
    size = parse_memory_bytes(raw)
    return raw if size is not None and size >= _MIN_MEMORY_BYTES else None


MEMORY_HINT = "must be a size of at least 6m, e.g. 4g or 512m"


def _resolve_memory(scope: "LaunchScope | None" = None) -> "tuple[str, str]":
    """The container ``--memory`` value, from the ``MEMORY`` ladder for *scope*."""
    return _resolve_limit_env(
        resource_env_names("MEMORY", scope),
        DEFAULT_MEMORY,
        _valid_memory,
        MEMORY_HINT,
    )


_MIN_TMPFS_BYTES = 1024**2  # 1m
TMPFS_TMP_KNOB = "TMPFS_TMP"
TMPFS_TMP_SIZE_KNOB = "TMPFS_TMP_SIZE"
TMPFS_TMP_HINT = "must be 1/true/yes or 0/false/no"
TMPFS_TMP_SIZE_HINT = "must be a size of at least 1m, e.g. 1g or 512m"


def format_tmpfs_size(num_bytes: int) -> str:
    """Format *num_bytes* cleanly for ``--tmpfs size=...`` without a ``b`` suffix."""
    for divisor, suffix in ((1024**3, "g"), (1024**2, "m"), (1024, "k")):
        if num_bytes % divisor == 0:
            return f"{num_bytes // divisor}{suffix}"
    return str(num_bytes)


def default_tmpfs_tmp_size(memory_value: str) -> str:
    """Default ``/tmp`` tmpfs cap: half of container memory (floored at 1m)."""
    mem_bytes = parse_memory_bytes(memory_value)
    if mem_bytes is None:
        mem_bytes = parse_memory_bytes(DEFAULT_MEMORY)
    assert mem_bytes is not None
    return format_tmpfs_size(max(_MIN_TMPFS_BYTES, mem_bytes // 2))


def _valid_tmpfs_size(raw: str) -> str | None:
    """Accept ``raw`` (>= 1m) and normalize it for ``--tmpfs size=...``."""
    size = parse_memory_bytes(raw)
    if size is not None and size >= _MIN_TMPFS_BYTES:
        return format_tmpfs_size(size)
    return None


@dataclass(frozen=True)
class TmpfsTmpPlan:
    """Resolved ``/tmp`` tmpfs mount setting and its configuration source."""

    enabled: bool
    size: "str | None"
    source: str
    memory_capped: bool = True
    skipped_reason: "str | None" = None


_GPU_RE = re.compile(r"^\d+(,\d+)*$", re.ASCII)
GPU_HINT = "must be 'all' or a comma-separated list of GPU indexes, e.g. 0 or 0,1"
_GPU_INFO_TIMEOUT_SECONDS = 10
CDI_SPEC_DIRS = (Path("/etc/cdi"), Path("/var/run/cdi"))
_CDI_SPEC_SUFFIXES = (".json", ".yaml")
_NO_CDI_DEVICE_REASON = "podman info does not report an nvidia.com/gpu CDI device"
#: What helps when an engine before Podman 6.0 cannot be checked from here:
#: regenerating a CDI spec cannot, because its spec directories are not on
#: this machine.
_REMOTE_ENGINE_REMEDIATION = (
    "upgrade the engine to Podman 6.0 or newer, or run lmer on the engine's own "
    "host against a local engine (no CONTAINER_HOST, --remote, or remote connection)"
)


def _valid_gpu(raw: str) -> str | None:
    """Accept ``all`` or a comma-separated list of ASCII device indexes."""
    return raw if raw == "all" or _GPU_RE.match(raw) else None


def _resolve_gpu(scope: "LaunchScope | None" = None) -> "tuple[str, str]":
    """The requested GPU grant, or an empty value when this launch opts out."""
    return _resolve_limit_env(
        resource_env_names("GPU", scope),
        "",
        _valid_gpu,
        GPU_HINT,
    )


#: The knob `gate-check --baseline` reads inside the session (#452). It rides
#: the scoped ladder like the resources so it can be switched on per taskdef
#: and per repository, and only the resolved value enters the container.
GATE_CI_BASELINE_KNOB = "GATE_CI_BASELINE"
GATE_CI_BASELINE_ENV = f"LMER_{GATE_CI_BASELINE_KNOB}"
GATE_CI_BASELINE_HINT = "must be 1/true/yes or 0/false/no"


def _valid_toggle(raw: str) -> str | None:
    """``"1"`` or ``"0"`` for get_bool_env's spellings, None for anything else.

    An explicit off is a value, not a blank: it answers its tier and stops
    the walk, so ``LMER_DEVELOP__AGENTS_GLOBAL__GATE_CI_BASELINE=0`` turns one
    repository off under a general ``LMER_GATE_CI_BASELINE=1``.
    """
    value = raw.lower()
    if value in TRUTHY_VALUES:
        return "1"
    if value in FALSY_VALUES:
        return "0"
    return None


def resolve_gate_ci_baseline(scope: "LaunchScope | None" = None) -> "tuple[str, str]":
    """The session's ``LMER_GATE_CI_BASELINE`` (``"1"``/``"0"``) and its source."""
    return _resolve_limit_env(
        resource_env_names(GATE_CI_BASELINE_KNOB, scope),
        "0",
        _valid_toggle,
        GATE_CI_BASELINE_HINT,
    )


def resolve_tmpfs_tmp(
    scope: "LaunchScope | None" = None,
    *,
    memory_value: "str | None" = None,
    memory_capped: bool = True,
) -> TmpfsTmpPlan:
    """Resolve whether ``/tmp`` gets a RAM-backed tmpfs and its size cap."""
    enabled_value, enabled_source = _resolve_limit_env(
        resource_env_names(TMPFS_TMP_KNOB, scope),
        "1",
        _valid_toggle,
        TMPFS_TMP_HINT,
    )
    if enabled_value == "0":
        return TmpfsTmpPlan(
            enabled=False,
            size=None,
            source=enabled_source,
            memory_capped=memory_capped,
        )

    effective_memory = memory_value or _resolve_memory(scope)[0]
    default_size = default_tmpfs_tmp_size(effective_memory)
    size_value, size_source = _resolve_limit_env(
        resource_env_names(TMPFS_TMP_SIZE_KNOB, scope),
        default_size,
        _valid_tmpfs_size,
        TMPFS_TMP_SIZE_HINT,
    )
    if not memory_capped and enabled_source == "default" and size_source == "default":
        return TmpfsTmpPlan(
            enabled=False,
            size=None,
            source="default",
            memory_capped=False,
            skipped_reason="container --memory limit is not active",
        )

    if memory_capped:
        size_bytes = parse_memory_bytes(size_value)
        mem_bytes = parse_memory_bytes(effective_memory)
        if size_bytes is not None and mem_bytes is not None and size_bytes > mem_bytes:
            warning(
                f"⚠️  {size_source} ({size_value}) exceeds container --memory "
                f"({effective_memory}); filling /tmp will hit the container "
                "memory limit before the tmpfs cap"
            )

    source = size_source if size_source != "default" else enabled_source
    return TmpfsTmpPlan(
        enabled=True,
        size=size_value,
        source=source,
        memory_capped=memory_capped,
    )


def gpu_remediation(runtime: str) -> str:
    """Operator action for enabling NVIDIA GPU support on ``runtime``."""
    return (
        "install the NVIDIA driver and Container Toolkit, generate or refresh the "
        "NVIDIA CDI specification, and ensure Podman can read it"
    )


def _valid_nvidia_cdi_device(device: object) -> bool:
    """A CDI device entry Podman would load: a name and non-empty edits.

    CDI's ``Device.validate`` rejects a device whose ``containerEdits`` are
    empty ("invalid device, empty device edits"), so a name alone is not
    enough.
    """
    if not isinstance(device, dict) or not device.get("name"):
        return False
    edits = device.get("containerEdits")
    return isinstance(edits, dict) and any(edits.values())


def _has_nvidia_cdi_spec() -> bool:
    """Return True when a CDI spec under :data:`CDI_SPEC_DIRS` defines a valid ``nvidia.com/gpu`` device.

    Podman before 6.0 does not expose ``host.discoveredDevices`` in ``podman
    info`` even when CDI is configured and working; reading Podman's default
    CDI spec directories bridges that gap without shelling out to third-party
    tools. Files are picked the way CDI's own scan picks them: only the exact,
    case-sensitive ``.json`` and ``.yaml`` suffixes. An unreadable directory
    or file is skipped. ``cdi_spec_dirs`` in containers.conf is not read.
    """
    for directory in CDI_SPEC_DIRS:
        try:
            entries = sorted(directory.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.suffix not in _CDI_SPEC_SUFFIXES:
                continue
            try:
                raw = entry.read_text(encoding="utf-8")
                spec = json.loads(raw) if entry.suffix == ".json" else yaml.safe_load(raw)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError, yaml.YAMLError):
                continue
            if not isinstance(spec, dict) or spec.get("kind") != "nvidia.com/gpu":
                continue
            devices = spec.get("devices")
            if isinstance(devices, list) and any(
                _valid_nvidia_cdi_device(device) for device in devices
            ):
                return True
    return False


def _podman_reports_devices(metadata: dict, host: dict) -> "bool | None":
    """Whether this Podman prints ``host.discoveredDevices`` at all.

    True for Podman 6.0 or newer, False for older releases, None when
    ``podman info`` does not say. Podman 6 declares the key ``omitempty``, so
    its absence is not a version signal; ``host.cdiSpecDirs`` (6.0+, never
    omitted) and ``version.Version`` (5.x and 6.x) are.
    """
    if "cdiSpecDirs" in host:
        return True
    version = metadata.get("version")
    raw = version.get("Version") if isinstance(version, dict) else None
    match = re.match(r"(\d+)\.", raw) if isinstance(raw, str) else None
    if match is None:
        return None
    return int(match.group(1)) >= 6


def _podman_pre6_cdi_support(host: dict) -> "tuple[bool, str, str | None]":
    """The file-scan fallback for a Podman older than 6.0, which reports no devices.

    Only a local engine (``serviceIsRemote`` exactly ``false``) is scanned: a
    remote engine's spec directories are not on this machine, so that case
    returns :data:`_REMOTE_ENGINE_REMEDIATION` instead of the spec advice.
    """
    remote = host.get("serviceIsRemote")
    if remote is not False:
        where = "the engine is remote" if remote is True else (
            "podman info does not say whether the engine is local"
        )
        return False, (
            f"podman before 6.0 does not report CDI devices and {where}, "
            "so its CDI spec directories cannot be checked"
        ), _REMOTE_ENGINE_REMEDIATION

    if _has_nvidia_cdi_spec():
        return True, "", None
    scanned = " or ".join(str(directory) for directory in CDI_SPEC_DIRS)
    return False, (
        "podman before 6.0 does not report CDI devices, and no valid "
        f"nvidia.com/gpu CDI spec (.json or .yaml) was found in {scanned}"
    ), None


def _runtime_gpu_support(runtime: str) -> "tuple[bool, str, str | None]":
    """Decide from ``podman info`` (and, before Podman 6, local CDI specs) whether NVIDIA GPUs are available.

    Podman 6.0+ reports resolved CDI devices under ``host.discoveredDevices``,
    and that report is authoritative whenever the key is present. Older
    Podman releases do not report devices, so for a local engine lmer reads
    the CDI spec directories itself (:func:`_has_nvidia_cdi_spec`). A remote
    engine's directories are not on this machine, so it is never scanned.

    Returns ``(supported, reason, remediation)``; a ``None`` remediation means
    the default :func:`gpu_remediation` advice applies.
    """
    command = [runtime, "info", "--format", "json"]

    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=_GPU_INFO_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return False, f"{runtime} info timed out", None
    except (OSError, subprocess.SubprocessError):
        return False, f"{runtime} info could not be read", None
    if result.returncode != 0:
        return False, f"{runtime} info exited {result.returncode}", None

    try:
        metadata = json.loads(result.stdout)
    except (json.JSONDecodeError, TypeError):
        return False, f"{runtime} info returned malformed JSON", None

    if not isinstance(metadata, dict) or not isinstance(metadata.get("host"), dict):
        return False, _NO_CDI_DEVICE_REASON, None

    host = metadata["host"]
    if "discoveredDevices" in host:
        devices = host["discoveredDevices"]
        supported = isinstance(devices, list) and any(
            isinstance(device, dict)
            and device.get("source") == "cdi"
            and str(device.get("id", "")).startswith("nvidia.com/gpu=")
            for device in devices
        )
        return supported, _NO_CDI_DEVICE_REASON, None

    # Podman 6+ omits an empty discoveredDevices: no key means no devices.
    # An unknown version keeps the metadata-only answer.
    if _podman_reports_devices(metadata, host) is not False:
        return False, _NO_CDI_DEVICE_REASON, None

    return _podman_pre6_cdi_support(host)


@dataclass(frozen=True)
class GPUGrant:
    """The effective GPU access and runtime arguments for one launch."""

    value: "str | None"
    source: str
    args: "tuple[str, ...]" = ()


def gpu_grant_plan(runtime: str, scope: "LaunchScope | None" = None) -> GPUGrant:
    """Resolve, verify, and render the optional GPU grant for one launch."""
    value, source = _resolve_gpu(scope)
    if not value:
        return GPUGrant(None, source)

    supported, reason, remediation = _runtime_gpu_support(runtime)
    if not supported:
        warning(
            f"⚠️  {source} requested GPU access ({value}), but {reason}; "
            "launching without GPU access"
        )
        warning(f"   To enable it, {remediation or gpu_remediation(runtime)}.")
        return GPUGrant(None, f"{source}; unsupported")

    args = tuple(
        part
        for device in (["all"] if value == "all" else value.split(","))
        for part in ("--device", f"nvidia.com/gpu={device}")
    )
    return GPUGrant(value, source, args)


@dataclass(frozen=True)
class ResourceLimit:
    """One resource bound as the launch actually settled it (issue #453).

    ``source`` is the variable that supplied the value, the flag that
    overrode it, or ``"default"``. It exists so the launch diagnostic can be
    rendered from the same object the container arguments are built from — a
    diagnostic computed separately is one that can disagree with what was
    passed. A flag the rootless-podman delegation gate dropped is not in the
    plan at all, so it reaches neither.
    """

    flag: str
    value: str
    source: str


def resource_limit_plan(
    runtime: str,
    scope: "LaunchScope | None" = None,
    overrides: "dict[str, str] | None" = None,
) -> "List[ResourceLimit]":
    """What resource bounds this launch gets, and where each came from.

    The one resolution: :func:`_resource_limit_args` renders these into
    ``docker``/``podman`` arguments and the CLI renders the same list into its
    launch diagnostic.

    *overrides* maps a flag (``"--memory"``) to a value the caller has already
    validated — the ``--memory``/``--cpus`` launch flags, which beat every
    environment tier because the caller is attached and has said what they
    want. The environment ladder is not consulted for an overridden flag, so
    no scoped variable can displace it.

    crun aborts when --cpus is set but the cpu controller isn't delegated
    to the user slice, so ROOTLESS podman on cgroup v2 gates each flag on
    delegation. The gate is scoped to exactly that case: root podman
    (controllers available at the root cgroup) and hosts where the
    user-slice controllers file is missing/unreadable (cgroup v1, no user
    manager) keep the prior always-pass behavior — dropping flags there
    would silently shed the --pids-limit fork-bomb bound on hosts where
    the limits worked fine. Docker (root daemon) always passes the flags.
    """
    overrides = overrides or {}
    # Resolvers stay unevaluated until a flag is actually passed, so an
    # invalid override never warns about a default the gate then drops.
    flag_specs = [
        ("--cpus", lambda: _resolve_cpus(scope), "cpu"),
        ("--memory", lambda: _resolve_memory(scope), "memory"),
        ("--pids-limit", _resolve_pids_limit, "pids"),
    ]
    controllers = _available_controllers() if os.geteuid() != 0 else None

    plan: List[ResourceLimit] = []
    dropped: list[str] = []
    for flag, resolve, controller in flag_specs:
        # None means the gate does not apply (root podman, cgroup v1,
        # unreadable slice): pass every flag, as before.
        applied = controllers is None or controller in controllers
        if not applied:
            dropped.append(controller)
            continue
        if flag in overrides:
            plan.append(ResourceLimit(flag, overrides[flag], flag))
            continue
        value, source = resolve()
        plan.append(ResourceLimit(flag, value, source))
    if dropped:
        uid = os.getuid()
        dropped_flags = [f for f, _, c in flag_specs if c in dropped]
        warning(
            f"⚠️  cgroup controllers not delegated to user@{uid}.service: "
            f"{', '.join(dropped)} — dropping flags: {', '.join(dropped_flags)}"
        )
        warning(
            "   To enable, create /etc/systemd/system/user@.service.d/delegate.conf:"
        )
        warning("     [Service]")
        warning("     Delegate=cpu cpuset io memory pids")
        warning("   then: sudo systemctl daemon-reload")
    return plan


def _resource_limit_args(plan: "List[ResourceLimit]") -> List[str]:
    """Render a resource plan into runtime arguments."""
    return [arg for limit in plan for arg in (limit.flag, limit.value)]


def is_root_container_user(user: str) -> bool:
    """Whether a --user spec (``name``, ``uid`` or ``uid:gid``) means uid 0."""
    return user.split(":", 1)[0] in ("0", "root")


#: The container user ``--root-userns`` selects: uid 0, which under the default
#: rootless-podman map is the invoking host uid.
ROOT_CONTAINER_USER = "0:0"


def ambient_container_user() -> str:
    """The container user a launch would resolve from the environment alone.

    ``lmer build`` has no ``--user`` or ``--root-userns`` flag of its own, so
    the env toggles are the only signal it has about whether the image it is
    building will ever be run under keep-id — and pre-warming a mapping that
    host has opted out of costs the very minutes this exists to remove
    (!309 review). :func:`lmer_cli.cli._resolve_container_user` layers the
    command-line flags on top of this.
    """
    if get_bool_env("LMER_ROOT_USERNS"):
        return ROOT_CONTAINER_USER
    return os.environ.get("LMER_CONTAINER_USER", "developer")


def engine_is_rootless(runtime: str) -> bool | None:
    """Whether the podman ENGINE that will run the container is rootless.

    ``--root-userns``'s whole premise — container root IS the invoking host
    uid — is a property of the engine, not of the client process. A non-root
    client can be pointed at a **rootful** service (``CONTAINER_HOST``,
    ``CONTAINER_CONNECTION``, ``--remote``, an ssh connection), where
    container root is host root; a local euid check cannot see that
    (!309 adversarial review, F1). ``podman info`` answers for whichever
    engine the client is actually talking to, so ask it.

    ``None`` means the question could not be answered — which a caller
    gating a privilege opt-in must treat as "not established", never as yes.
    """
    try:
        result = subprocess.run(
            [runtime, "info", "--format", "{{.Host.Security.Rootless}}"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    if result.returncode != 0:
        return None
    answer = result.stdout.strip().lower()
    if answer == "true":
        return True
    if answer == "false":
        return False
    return None


def keep_id_applies(runtime: str, user: str) -> bool:
    """Whether a launch with these settings pays podman's keep-id UID remap.

    The single source of truth for the ``--userns=keep-id`` condition:
    :func:`base_run_args` passes the flag on it and the launch notice fires on
    it (issue #384), so the two cannot drift into warning about a remap that
    will not happen, or staying silent about one that will.
    """
    return not is_root_container_user(user)


def base_run_args(
    runtime: str,
    exec_mode: bool,
    user: str,
    limits: "List[ResourceLimit] | None" = None,
    gpu: "GPUGrant | None" = None,
) -> List[str]:
    """
    Build base container create arguments.

    The container is created detached and followed separately
    (:mod:`lmer_cli.container_follow`), so its lifetime is never tied to a
    client's terminal (#444). No ``--rm``: the exit code has to outlive the exit,
    and the follower removes the container once it has read it.

    Includes:
    - Runtime and create command
    - TTY flags
    - Resource limits (CPU, memory, PIDs)
    - Security options
    - User and working directory

    Args:
        runtime: Container runtime ('podman')
        exec_mode: Whether running in exec mode
        user: Container user specification (e.g., 'developer' or '1000:1000')
        limits: The resource plan from :func:`resource_limit_plan`, so the
            caller that announced it passes exactly what it announced.
            Omitted, an unscoped plan is resolved here.
        gpu: The optional GPU grant plan announced by the caller.

    Returns:
        List of base Podman arguments
    """
    args: List[str] = [runtime, "create"]
    # PID 1 init (tini): reap orphaned grandchildren and forward signals.
    # clone_and_exec.py runs the claude-runner as a child (session-end
    # backstop) instead of exec'ing it, so without an init the Python
    # process is PID 1 and zombies accumulate unreaped.
    args += ["--init"]
    args += tty_flags()
    args += ["--stop-timeout", str(STOP_TIMEOUT_SECONDS)]
    args += ["--security-opt", "no-new-privileges"]
    # Disable SELinux labeling to allow SSH agent socket access
    # Container processes (container_t) cannot connect to user sockets (unconfined_t) by default
    if _is_selinux_enforcing():
        args += ["--security-opt", "label=disable"]

    # Resource limits (CPU, memory, PIDs), gated on rootless podman where
    # delegation requires it — see resource_limit_plan.
    args += _resource_limit_args(
        resource_limit_plan(runtime) if limits is None else limits
    )
    if gpu is not None:
        args += list(gpu.args)
    if keep_id_applies(runtime, user):
        # Podman-specific: maintain user ID mapping for SSH agent and file
        # permissions. Only needed for a non-root container user: under the
        # default rootless map container root already IS the invoking host
        # uid, so bind-mount ownership lines up with no remap — and skipping
        # keep-id avoids podman's whole-rootfs chown on a cold image
        # (issue #351).
        args += ["--userns=keep-id"]
    else:
        # A root container user wants the *default* rootless map, and saying
        # so has to be explicit: omitting --userns does not select the
        # default, it defers to PODMAN_USERNS and then containers.conf's
        # `userns` (podman-run(1), --userns). An ambient `keep-id` there
        # would silently reinstate the whole-rootfs chown lmer has just
        # announced it skipped, and map container root to a subordinate uid
        # instead of the invoking one (!309 adversarial review, F2).
        # `host` is podman's own name for that default, and a no-op under a
        # rootful engine, which already runs in the host user namespace.
        args += ["--userns=host"]

    # User and workdir
    args += ["--user", user, "-w", "/workspace"]
    return args


class ContainerEnvError(Exception):
    """A variable cannot be carried into the container without exposing it.

    Raised instead of falling back to an inline ``-e NAME=value``: that form
    is the exposure issue #158 exists to close, and the fallback it replaced
    was reachable with a credential straight from a ``.env`` file —
    ``dotenv_values`` accepts both dotted/dashed key names and quoted
    multi-line values, so an SSH key under a key name like ``app.signing-id``
    landed in argv.
    """


# Names the container runtime CLIs actually read from their OWN environment.
# The marker leg hands a container-side value to the client, so overriding one
# of these would change how docker/podman itself behaves — a container HOME
# redirecting the client's config lookup, a container PATH breaking the exec of
# the runtime binary.
#
# Deliberately an explicit list rather than `DOCKER_*`-style prefixes. Under
# fail-closed routing this set gates a HARD ABORT, so over-reserving costs a
# refused launch for a name no client reads (`CONTAINER_PAYLOAD` is a real
# example). Completeness here is a functional convenience, NOT a security
# boundary: a name missing from this list can only corrupt the client's own
# environment, never leak a value, because no leg falls back to argv.
_CLIENT_RESERVED_NAMES = frozenset(
    {
        # Generic process environment the client itself depends on.
        "PATH",
        "HOME",
        "TMPDIR",
        "IFS",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        # docker CLI.
        "DOCKER_HOST",
        "DOCKER_CONFIG",
        "DOCKER_CERT_PATH",
        "DOCKER_TLS",
        "DOCKER_TLS_VERIFY",
        "DOCKER_CONTEXT",
        "DOCKER_API_VERSION",
        "DOCKER_DEFAULT_PLATFORM",
        "DOCKER_BUILDKIT",
        "DOCKER_CONTENT_TRUST",
        # podman CLI.
        "CONTAINER_HOST",
        "CONTAINER_CONNECTION",
        "CONTAINER_SSHKEY",
        "CONTAINERS_CONF",
        "CONTAINERS_STORAGE_CONF",
        "CONTAINERS_REGISTRIES_CONF",
        "PODMAN_CONNECTIONS_CONF",
        "REGISTRY_AUTH_FILE",
        "XDG_RUNTIME_DIR",
        "XDG_CONFIG_HOME",
        # Loader hooks — a container-side value here breaks the client's exec.
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
    }
)


def _client_reads_name(name: str) -> bool:
    """Whether the runtime client itself consumes ``name``."""
    if name in _CLIENT_RESERVED_NAMES:
        return True
    # Proxy settings are honored in either case by Go's http.ProxyFromEnvironment.
    return name.upper() in ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY")


_NUL = "\0"

# Both runtimes read the env file with Go's default ``bufio.Scanner``, whose
# maximum token is 64 KiB — a longer LINE aborts the spawn outright
# ("bufio.Scanner: token too long", rc 125; measured in review at exactly
# 65536 bytes, with 65535 parsing fine). Measured on the encoded
# ``NAME=value`` bytes, so a multibyte value is counted as the parser counts
# it. Such a value has no newline by definition, so the marker leg carries it
# instead: execve's per-string ceiling (``MAX_ARG_STRLEN``, 128 KiB) is twice
# as generous, which is also what the pre-#158 ``-e NAME=value`` form relied
# on.
_ENV_FILE_MAX_LINE_BYTES = 64 * 1024

# Characters an env-file line cannot carry. Both runtimes read the file line
# by line, and Go's ``bufio.Scanner`` line splitter also strips a trailing
# "\r", so a value containing either would arrive truncated or altered.
_UNREPRESENTABLE_IN_ENV_FILE = ("\n", "\r")

# Exactly what docker's env-file parser rejects in an INTERIOR position of a
# NAME: ``strings.ContainsAny(name, " \t")``. Deliberately not
# ``str.isspace()``, which also covers NBSP/VT/FF — docker's parser accepts
# those in the interior (``FO\xa0O=val`` parses), so treating them as blockers
# would refuse a spawn no runtime objects to. LEADING whitespace is a separate
# case handled by ``name != name.lstrip()``; see _env_file_line_blocker.
_ENV_FILE_NAME_REJECTS = " \t"

# Basename of the env file inside its private temp directory.
_ENV_FILE_NAME = "container.env"


def _undeliverable_reason(name: str, value: str) -> str | None:
    """Why ``name``/``value`` cannot be carried by ANY leg, or None.

    These are properties of the pair alone rather than of either transport, so
    they are checked once up front rather than per leg — and before any file
    is written, so a refusal cannot strand a directory:

    - **NUL**: terminates a C string. In a value, the env-file leg has docker
      forward it and ``execve`` truncate the value inside the container, while
      the marker leg raises an uncaught ``ValueError: embedded null byte`` out
      of ``subprocess``. In a NAME it is the same story with the legs swapped:
      the marker leg refuses it (see :func:`_marker_name_blocker`) but the
      env-file leg would write the raw byte into the file. None of those is a
      delivery, so refuse here with a message that names the variable.
    - **Not UTF-8 encodable** (a lone surrogate, i.e. a non-UTF-8 byte that
      ``os.environ`` decoded with ``surrogateescape``): docker's env-file
      parser runs ``utf8.Valid`` per line and aborts the whole spawn
      ("invalid utf8 bytes at line N", rc 125), taking every other variable
      with it. The marker leg is no better — verified in review, the client
      marshals ``Config.Env`` as JSON and the byte arrives as U+FFFD, which is
      also what the pre-#158 argv form silently did. Since no leg can deliver
      the original bytes, refuse loudly rather than corrupt quietly. This
      applies identically to a NAME, which rides the same JSON marshalling and
      the same per-line ``utf8.Valid``; checking it here is also what keeps
      :func:`_env_file_line_blocker`'s length measurement from raising
      ``UnicodeEncodeError`` out of the builder.
    """
    if _NUL in value:
        return "its value contains a NUL byte, which no transport can carry"
    if _NUL in name:
        return "its name contains a NUL byte, which no transport can carry"
    for part, label in ((value, "value"), (name, "name")):
        try:
            part.encode("utf-8")
        except UnicodeEncodeError:
            return (
                f"its {label} is not valid UTF-8; docker's env-file parser "
                f"rejects the file outright and the client environment would "
                f"silently replace the byte with U+FFFD"
            )
    return None


def _env_file_line_blocker(name: str, value: str) -> str | None:
    """Why ``name=value`` cannot be a faithful env-file line, or None.

    Every branch is a shape one of the runtimes would misread, silently alter,
    or reject outright — verified against docker 29.6.2 in review, not
    inferred:

    - a name with LEADING whitespace is silently RENAMED: docker runs
      ``strings.TrimLeftFunc(line, unicode.IsSpace)`` before splitting on
      ``=``, and Go's ``unicode.IsSpace`` covers NBSP, VT, FF and U+3000 as
      well as space and tab, so ``'\xa0FOO=kept'`` arrives as ``FOO``. Harmless
      on its own, but last-wins ``Config.Env`` means a real ``GITLAB_TOKEN``
      plus a stray NBSP-prefixed copy collapse into one name and the stale
      value takes effect. Reachable from a *quoted* ``.env`` key — the loader
      normalises a bare one. Python's strip set is a superset of Go's
      ``unicode.White_Space``, so ``lstrip()`` cannot under-detect;
    - a name containing a space or tab anywhere else makes docker abort the
      spawn ("variable 'M N' contains whitespaces"), while podman's
      ``ParseFile`` validates nothing and accepts it, so the outcome is
      runtime-dependent. Interior NBSP/VT/FF are NOT blocked: docker parses
      them, so refusing would reject a spawn no runtime objects to;
    - a leading ``#`` reads as a comment and an empty name is rejected, both
      of which would silently drop the variable;
    - a line at or over 64 KiB exceeds ``bufio.Scanner``'s token limit and
      aborts the spawn on both.

    A ``=`` inside a name is deliberately NOT a blocker: ``FOO=BAR=x`` splits
    on the first ``=`` into ``FOO`` / ``BAR=x``, exactly what
    ``-e FOO=BAR=x`` has always meant.
    """
    if any(ch in value for ch in _UNREPRESENTABLE_IN_ENV_FILE):
        return "its value contains a newline"
    if not name:
        return "its name is empty"
    if name != name.lstrip():
        return "its name has leading whitespace, which docker's parser strips"
    if any(ch in name for ch in _ENV_FILE_NAME_REJECTS):
        return "its name contains a space or tab, which docker rejects outright"
    if name.startswith("#"):
        return "its name would be read as a comment"
    if any(ch in name for ch in _UNREPRESENTABLE_IN_ENV_FILE):
        return "its name contains a newline"
    encoded = len(f"{name}={value}".encode("utf-8"))
    if encoded >= _ENV_FILE_MAX_LINE_BYTES:
        return (
            f"the encoded NAME=value line is {encoded} bytes, at or over the "
            f"{_ENV_FILE_MAX_LINE_BYTES}-byte limit both runtimes' env-file "
            f"parsers impose"
        )
    return None


def _marker_name_blocker(name: str) -> str | None:
    """Why ``name`` cannot be a bare ``-e NAME`` marker, or None.

    A bare name is looked up in the client's environment, so the only real
    constraints are the ones that lookup cannot express. Verified against
    docker 29.6.2 in review: ``-e -FOO`` and ``-e "M N"`` both resolve
    correctly (pflag consumes the operand after ``-e`` verbatim, and the
    lookup does no name validation), so neither a leading ``-`` nor a space is
    blocked here — both are shapes ``dotenv_values`` produces, and blocking
    them would refuse a launch that previously worked.

    What remains: an empty name has nothing to look up, ``=`` and NUL cannot
    survive ``execve``, and podman's ``parseEnv`` glob-expands a **trailing**
    ``*`` (``strings.HasSuffix``) — an interior ``*`` is an ordinary
    character.

    The NUL branch is a tripwire rather than a live one: a NUL in a name is
    refused up front by :func:`_undeliverable_reason`, since the env-file leg
    cannot carry it either. Kept so this function stays true standalone.
    """
    if not name:
        return "its name is empty"
    if "=" in name:
        return "its name contains '='"
    if _NUL in name:
        return "its name contains a NUL byte"
    if name.endswith("*"):
        return "its name ends with '*', which podman glob-expands"
    return None


@dataclass
class ContainerEnv:
    """How a session's environment reaches its container, never via argv.

    ``args`` are appended to the ``docker``/``podman run`` command.
    ``client_env`` is the environment the runtime *client* must be started
    with — non-empty only when some value could not be written to the env
    file and rides an inheritance marker instead. ``env_file_dir`` is the
    private temp directory holding the env file; :meth:`cleanup` removes it
    and must run once the run command has returned.
    """

    args: List[str] = field(default_factory=list)
    client_env: dict = field(default_factory=dict)
    env_file_dir: Path | None = None

    def subprocess_env(self) -> dict | None:
        """``env=`` for the runtime client, or None to inherit unchanged.

        Returning None when nothing rides the marker leg keeps the common
        path byte-identical to passing no ``env=`` at all. The overlay is
        applied on top of ``os.environ`` rather than replacing it, so the
        client keeps the PATH that resolves its own binary.
        """
        if not self.client_env:
            return None
        return {**os.environ, **self.client_env}

    def cleanup(self) -> None:
        """Remove the env file and its directory. Idempotent."""
        if self.env_file_dir is not None:
            shutil.rmtree(self.env_file_dir, ignore_errors=True)
            self.env_file_dir = None


def _write_env_file(lines: List[str]) -> Path:
    """Write ``lines`` to a mode-0600 file in a fresh mode-0700 directory.

    Owns cleanup for its own failures: the caller only ever receives a
    directory it can clean via :meth:`ContainerEnv.cleanup`, so anything
    raised between ``mkdtemp`` and the return would otherwise leave a
    directory nobody holds a handle to — and on a partial write, one with
    token lines already in it.
    """
    directory = Path(tempfile.mkdtemp(prefix="lmer-env-"))
    try:
        path = directory / _ENV_FILE_NAME
        # O_EXCL with an explicit mode rather than write_text(), so the value
        # bytes are never briefly group/world-readable under a lax umask.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            handle = os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            # fdopen did not take ownership, so the descriptor is still ours to
            # close — otherwise this path leaks one fd per failure.
            os.close(fd)
            raise
        # Plain UTF-8: a value that cannot encode is refused up front by
        # _unsupported_value_reason, because no leg can deliver those bytes.
        with handle:
            handle.write("".join(f"{line}\n" for line in lines))
        return path
    except BaseException:
        shutil.rmtree(directory, ignore_errors=True)
        raise


def build_container_env(env: dict) -> ContainerEnv:
    """
    Build the runtime arguments that carry ``env`` into the container.

    Values never enter argv, where ``/proc/<pid>/cmdline`` — world-readable —
    exposed every token a session carries to any user on the host for the
    lifetime of the spawn (issue #158). Two legs:

    - Anything the env-file format carries faithfully (see
      :func:`_env_file_line_blocker`) becomes a ``NAME=value`` line in a
      mode-0600 file inside a mode-0700 temp directory, passed as
      ``--env-file``, which docker and podman both accept.
    - Anything else rides a bare ``-e NAME`` marker, which both runtimes
      document as "take the value from the client environment", with the
      value handed over in ``client_env``. ``/proc/<pid>/environ`` is mode
      0400, owner-only, unlike ``cmdline``. Overwhelmingly this is a value
      containing a newline: ``LMER_START_PROMPT`` (``--prompt``),
      ``LMER_ANSWER`` (``--answer``) and Slack thread text all carry them.

    Args:
        env: Dictionary of environment variables (None values are skipped)

    Returns:
        A :class:`ContainerEnv`. The caller owns
        :meth:`ContainerEnv.cleanup`.

    Raises:
        ContainerEnvError: when neither leg can carry a variable. There is no
            inline ``-e NAME=value`` fallback — that is the exposure being
            closed — so the spawn fails loudly, naming the variable and the
            reason with the value redacted.
    """
    result = ContainerEnv()
    lines: List[str] = []
    for key, value in env.items():
        if value is None:
            continue
        text = value if isinstance(value, str) else str(value)
        undeliverable = _undeliverable_reason(key, text)
        if undeliverable is not None:
            raise ContainerEnvError(
                f"cannot forward {key} into the container: {undeliverable}. "
                f"Its value is not shown here. Fix or drop the variable — see "
                f"'How the environment reaches the container' in "
                f"docs/CONTAINER.md."
            )
        file_blocker = _env_file_line_blocker(key, text)
        if file_blocker is None:
            lines.append(f"{key}={text}")
            continue
        marker_blocker = _marker_name_blocker(key)
        if marker_blocker is None and not _client_reads_name(key):
            result.client_env[key] = text
            result.args += ["-e", key]
            continue
        reason = (
            f"the runtime client reads {key} from its own environment"
            if marker_blocker is None
            else marker_blocker
        )
        raise ContainerEnvError(
            f"cannot forward {key} into the container without exposing its "
            f"value in the process table: it cannot go in the env file "
            f"({file_blocker}), and it cannot be passed by name because "
            f"{reason}. Its value is not shown here. Rename or drop the "
            f"variable — see 'How the environment reaches the container' in "
            f"docs/CONTAINER.md."
        )

    # Postcondition, not a comment: every -e carries a bare name. This is the
    # "no value in argv" invariant the module exists for, enforced where it
    # cannot drift out of sync with the code. Checked BEFORE the env file is
    # written: raising after the write would strand the directory, since the
    # caller never receives a ContainerEnv to clean up. Unreachable by
    # construction today (marker names cannot contain "="); it is a tripwire
    # for a future leg, not a live branch.
    #
    # Walks the EMITTED PAIRS rather than every element. Scanning element-wise
    # and reading args[index + 1] ran off the end whenever a marker NAME was
    # itself "-e" — reachable from a plain `.env`, since dotenv_values('-e=…')
    # yields the key "-e" and a multi-line value routes it to the marker leg.
    # That turned a clean ContainerEnvError into an IndexError traceback,
    # because cli.py catches only the former.
    for flag, operand in zip(result.args[::2], result.args[1::2]):
        if flag == "-e" and "=" in operand:
            raise ContainerEnvError(
                "internal error: container env transport emitted an inline "
                f"-e {operand.split('=', 1)[0]}=… argument"
            )

    if lines:
        path = _write_env_file(lines)
        result.env_file_dir = path.parent
        result.args = ["--env-file", str(path)] + result.args
    return result
