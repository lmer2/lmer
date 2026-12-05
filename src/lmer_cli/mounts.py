"""
Container volume mount configuration.

This module handles building Podman volume mount arguments for various
components including workspaces, global configurations, repositories, and user
home directory files, including SELinux labeling requirements.
"""

import os
import stat
import subprocess
import sys
import uuid
from pathlib import Path, PurePosixPath
from typing import Iterable, List, Mapping, NamedTuple, Optional, Tuple

from lmer_cli import user_harnesses
from lmer_cli.harness import get_harness
from lmer_cli.runtime import _is_selinux_enforcing

# The container's URL→mirror mapping, reused verbatim so the host's per-mirror
# binds land exactly where the container's own lookup will search for them
# (the same reuse lmer_cli.clone_cache makes; the container module imports
# nothing from lmer_cli, so this direction is the safe one).
from lmer_cli.container.clone_and_exec import _mirror_path

EXTERNAL_TASKDEF_MOUNT_BASE = "/Agents/taskdefs"

# Path inside the container where uv looks for its cache by default
# (HOME=/home/developer + XDG default of $HOME/.cache/uv).
CONTAINER_UV_CACHE_DIR = "/home/developer/.cache/uv"

# Path inside the container where the persistent git clone cache is mounted.
# The container clone script (clone_and_exec.py) receives it via
# LMER_CLONE_CACHE_PATH and keeps one bare mirror per repo under it.
CONTAINER_CLONE_CACHE_DIR = "/clone-cache"

# Container temp directory, mounted as an executable tmpfs by default so
# temp-heavy workloads (pytest, git init, sqlite) stay in RAM off overlay/XFS.
CONTAINER_TMP_DIR = "/tmp"

# The container's home directory (``HOME`` pinned by the container env dict in
# cli.py). The boundary that decides whether a declared mount destination is
# staged (_below_container_home) and whether a declared session directory is
# accepted at all (lmer_platform.spawn imports it for that).
CONTAINER_HOME = "/home/developer"

# Where user-harness bind mounts below the container home land instead of
# their declared paths (#293/#290): the runtime creates a mount destination's
# missing parents root-owned before any container process runs, and the
# developer-only container cannot chown them, so harness startup writes beside
# the mount fail with EACCES. The entrypoint (Ctl/container/setup-mount-links.sh)
# symlinks each declared path to its staged mount as `developer`, which is what
# leaves the parent chain developer-owned. Built-ins are not staged: the image
# ships their parents.
CONTAINER_MOUNT_STAGING_DIR = "/home/developer/.lmer-mounts"

# Name of the internal variable carrying the ``declared:staged`` pairs the
# container entrypoint turns into symlinks. Set by ``lmer`` (credential
# mounts) and by ``lmer_platform.spawn`` (harness session directories),
# consumed only by Ctl/container/setup-mount-links.sh — see
# :func:`format_mount_links` for the grammar.
MOUNT_LINKS_ENV = "LMER_MOUNT_LINKS"

# Written by Ctl/container/setup-mount-links.sh, read by
# :func:`read_link_marker`; tests/test_mount_links_script.py pins the two
# spellings together, because they are one name in two languages (#383 item 2).
MOUNT_LINK_MARKER = ".lmer-mount-link"

# `detail` and `at` are required, not optional: docs/PLATFORM-QUICKSTART.md
# promises a false verdict names its obstruction and dates itself, and a
# truncated file would otherwise satisfy the reader without either.
_MARKER_REQUIRED = ("declared", "staged", "linked", "detail", "at")

# Fixed path inside the container where the release SSH signing key is
# mounted (release-taskdef sessions only; spec §4/§5 of the release-flow
# bundle). The release session gate in cli.py forwards this path via
# LMER_RELEASE_SIGNING_KEY so the taskdef can point git's user.signingKey
# at it; every non-release session must receive neither the mount nor the
# variable.
CONTAINER_RELEASE_SIGNING_KEY_PATH = "/release-signing-key"

# Fixed paths inside the container for gpg-agent forwarding (ansible-taskdef
# sessions only, issue #355). The socket is the host gpg-agent's **extra**
# socket — the one designed for forwarding: a client reaching the agent
# through it can sign and decrypt but cannot export or reconfigure keys, so
# the secret key never enters a container. The keyring lands beside it under
# CONTAINER_GPG_PUBRING_PREFIX plus its host suffix, which is what tells the
# entrypoint (and gpg) which keyring format it is holding.
CONTAINER_GPG_AGENT_SOCKET_PATH = "/gpg-agent"
CONTAINER_GPG_PUBRING_PREFIX = "/gpg-pubring"

# The two keyring formats gpg reads by name, newest first. Also the suffix
# allowlist: a keyring with any other suffix is refused rather than mounted
# under a guessed name (gpg picks its parser from the file name).
GPG_PUBRING_SUFFIXES = (".kbx", ".gpg")


def _below_container_home(container_path: str) -> bool:
    """Whether *container_path* is strictly below :data:`CONTAINER_HOME`.

    Compared as path components rather than as a string prefix:
    ``/home/developer2/x`` starts with ``/home/developer`` and is nowhere below
    it. *Strictly*, so the home directory itself does not qualify — a mount at
    ``/home/developer`` has no parent to create.

    The same rule ``lmer_platform.spawn`` applies to a declared session
    directory, spelled here because this module decides it for credential
    mounts and a reverse import would close a cycle.
    """
    parts = PurePosixPath(container_path).parts
    home = PurePosixPath(CONTAINER_HOME).parts
    return len(parts) > len(home) and parts[:len(home)] == home


def _stage_token() -> str:
    """A short token making this launch's staged credential paths its own.

    Its own function so a test can pin it; the value is only ever used as one
    path component, and it needs to be unpredictable-per-launch rather than
    secret. See :func:`plan_credential_mounts` for what the collision is.
    """
    return uuid.uuid4().hex[:8]


def selinux_opt(runtime: str) -> str:
    """
    Return SELinux volume label suffix when needed.

    Both Docker and Podman require ,z suffix for SELinux private labeling
    to allow container access to mounted volumes on SELinux-enabled systems.

    Args:
        runtime: Container runtime name ('docker' or 'podman')

    Returns:
        ',z' if SELinux is enforcing, empty string otherwise
    """
    return ",z" if _is_selinux_enforcing() else ""


def build_workspace_mount(
    runtime: str,
    workspace_volume: Optional[str],
    workspace_bind: Optional[Path],
) -> List[str]:
    """
    Build volume mount arguments for /workspace directory.

    Creates mount for the container's working directory. Prioritizes bind mount
    over named volume, falls back to tmpfs for ephemeral workspaces.

    Args:
        runtime: Container runtime ('docker' or 'podman')
        workspace_volume: Optional named volume name
        workspace_bind: Optional host path to bind mount

    Returns:
        List of Docker/Podman arguments for workspace mount
    """
    args: List[str] = []
    se = selinux_opt(runtime)
    if workspace_bind:
        args += ["-v", f"{workspace_bind}:/workspace:rw{se}"]
    elif workspace_volume:
        args += ["-v", f"{workspace_volume}:/workspace:rw{se}"]
    else:
        args += ["--tmpfs", "/workspace"]
    return args


def build_tmpfs_tmp_mount(size: str) -> List[str]:
    """Build ``--tmpfs`` arguments for a RAM-backed, executable ``/tmp``."""
    return [
        "--tmpfs",
        f"{CONTAINER_TMP_DIR}:rw,exec,nosuid,nodev,mode=1777,size={size}",
    ]


def build_global_mount(runtime: str, repo_root: Path) -> List[str]:
    """
    Build volume mounts for the global rules repository.

    Mounts specific directories from the lmer repository into the container
    at /Agents/global. Excludes .venv to allow container to use its own
    Python environment built during image creation.

    Args:
        runtime: Container runtime ('docker' or 'podman')
        repo_root: Path to the lmer repository root

    Returns:
        List of Docker/Podman arguments for global mounts
    """
    se = selinux_opt(runtime)
    args: List[str] = []

    # Directories needed by the container (excludes .venv, cache, build artifacts)
    # Read-write directories
    rw_dirs = ["bin", "src", "hooks", "Ctl", "libexec"]
    # Read-only directories. "prompts" must stay here: the runner scripts
    # resolve prompt fragments relative to the mounted libexec/, and with the
    # input-hash image tag (issue #351) a baked-only prompts/ would serve
    # stale copies until the next dependency bump instead of the next commit.
    ro_dirs = [".claude", "agent-files", "prompts", "rules", "taskdef"]
    # Individual files
    ro_files = ["AGENTS.md"]
    rw_files = [".env"]

    for dir_name in rw_dirs:
        dir_path = repo_root / dir_name
        if dir_path.exists():
            args += ["-v", f"{dir_path}:/Agents/global/{dir_name}:rw{se}"]

    for dir_name in ro_dirs:
        dir_path = repo_root / dir_name
        if dir_path.exists():
            args += ["-v", f"{dir_path}:/Agents/global/{dir_name}:ro{se}"]

    for file_name in ro_files:
        file_path = repo_root / file_name
        if file_path.exists():
            args += ["-v", f"{file_path}:/Agents/global/{file_name}:ro{se}"]

    for file_name in rw_files:
        file_path = repo_root / file_name
        if file_path.exists():
            args += ["-v", f"{file_path}:/Agents/global/{file_name}:rw{se}"]

    return args


def build_lmer_docs_mount(runtime: str, repo_root: Path) -> List[str]:
    """
    Build volume mount for lmer-docs directory.

    Mounts the lmer-docs directory into the container at /Agents/global/lmer-docs.

    Args:
        runtime: Container runtime ('docker' or 'podman')
        repo_root: Path to the lmer repository root

    Returns:
        List of Docker/Podman arguments for lmer-docs mount
    """
    se = selinux_opt(runtime)
    lmer_docs = repo_root / "lmer-docs"
    if lmer_docs.exists():
        return ["-v", f"{lmer_docs}:/Agents/global/lmer-docs:ro{se}"]
    return []


def build_host_repo_ro_mount(runtime: str, host_repo_path: Path) -> List[str]:
    """
    Build read-only mount for local repository on host.

    When the target is a local git repository, mounts it read-only into
    the container for reference during cloning.

    Args:
        runtime: Container runtime ('docker' or 'podman')
        host_repo_path: Path to local repository on host

    Returns:
        List of Docker/Podman arguments for host repo mount
    """
    se = selinux_opt(runtime)
    return ["-v", f"{host_repo_path}:/host-repo:ro{se}"]


def build_container_home_mounts(runtime: str, container_home: Path) -> List[str]:
    """
    Build mounts for persistent container-home directory.

    Mounts persistent directories from container-home for SSH keys, configs,
    shell history, and app data that should persist across container sessions.

    Args:
        runtime: Container runtime ('docker' or 'podman')
        container_home: Path to container-home directory on host

    Returns:
        List of Docker/Podman arguments for container-home mounts
    """
    args: List[str] = []
    se = selinux_opt(runtime)

    # Mount SSH directory for git/ssh operations
    ssh_dir = container_home / ".ssh"
    if ssh_dir.exists():
        args += ["-v", f"{ssh_dir}:/home/developer/.ssh:rw{se}"]

    # Mount config directory for various app configs
    config_dir = container_home / ".config"
    if config_dir.exists():
        args += ["-v", f"{config_dir}:/home/developer/.config:rw{se}"]

    # Mount bash history for persistence
    bash_history = container_home / ".bash_history"
    if bash_history.exists():
        args += ["-v", f"{bash_history}:/home/developer/.bash_history:rw{se}"]

    # Mount gitconfig if it exists (read-write so git can add safe.directory)
    gitconfig = container_home / ".gitconfig"
    if gitconfig.exists():
        args += ["-v", f"{gitconfig}:/home/developer/.gitconfig:rw{se}"]

    # Mount only specific .local subdirectories to preserve image-installed
    # binaries in .local/bin/ and .local/share/claude/ (claude CLI)
    for subdir in ["state"]:
        local_sub = container_home / ".local" / subdir
        if local_sub.exists():
            args += ["-v", f"{local_sub}:/home/developer/.local/{subdir}:rw{se}"]

    return args


class PlannedCredentialMount(NamedTuple):
    """One credential mount the planner decided to bind.

    ``is_user`` marks a mount contributed by a user-installed harness (the
    launch-time 🔑 announce shows only these); ``harness_name`` and the
    ``CredentialMount`` fields drive both the ``-v`` arg and the announce.

    ``staged`` is where the bind actually lands when staged; ``None`` means a
    direct mount at ``container_path`` (every built-in, and user paths outside
    the container home — :func:`plan_credential_mounts` says why).
    ``container_path`` always stays the declared path: it is what the announce
    prints and the left-hand side of the entrypoint's link pair.
    """

    harness_name: str
    is_user: bool
    host_path: str  # home-relative, for display (e.g. ".acme/auth.json")
    host_file: Path
    container_path: str
    mode: str
    staged: Optional[str] = None


def harness_auth_root(home: Optional[Path] = None) -> Path:
    """Return the platform-managed harness credential root under *home*.

    Derives from *home* (defaulting to ``Path.home()``) rather than
    :func:`lmer_state_dir` so callers and tests overriding ``Path.home()``
    isolate credential lookups cleanly.
    """
    base = home if home is not None else Path.home()
    return base / ".lmer" / "harness-auth"


def resolve_host_credential_file(
    harness_name: str,
    host_path: str,
    *,
    home: Optional[Path] = None,
    is_user: bool = False,
) -> Tuple[Optional[Path], bool]:
    """Resolve a host credential file, preferring platform-managed storage.

    Returns ``(resolved_path, rejected_by_guard)``.

    Built-in harnesses (``not is_user``) check
    ``~/.lmer/harness-auth/<harness>/<host_path>`` first so credentials saved
    through the platform UI take precedence over host desktop/home files (and
    survive inside containerized platform deployments where ``~/.gemini`` or
    similar paths are absent). Both fall back to ``~/<host_path>``.

    User-installed harnesses (``is_user``) resolve against ``~/<host_path>``
    with the regular-file-under-home guard (rejecting directories and symlinks
    escaping ``$HOME``).
    """
    base_home = home if home is not None else Path.home()
    home_resolved = base_home.resolve()
    if not is_user:
        if harness_name and harness_name not in (".", "..") and "/" not in harness_name and "\\" not in harness_name:
            platform_file = harness_auth_root(base_home) / harness_name / host_path
            if platform_file.exists():
                try:
                    if platform_file.is_file() and platform_file.resolve().is_relative_to(home_resolved):
                        return platform_file, False
                except OSError:
                    pass
        host_file = base_home / host_path
        if host_file.exists():
            return host_file, False
        return None, False

    host_file = base_home / host_path
    if not host_file.exists():
        return None, False
    if not host_file.is_file() or not host_file.resolve().is_relative_to(home_resolved):
        return None, True
    return host_file, False


def plan_credential_mounts(
    harness, extra_harnesses=()
) -> Tuple[List[PlannedCredentialMount], List[Tuple[str, str]]]:
    """Decide which harness credential files to bind — the single predicate.

    Returns ``(to_mount, skipped)``: ``to_mount`` is the deduplicated list of
    credentials that exist on the host (in ``~/.lmer/harness-auth/<harness>/``
    for platform-managed logins or directly under ``$HOME``) and (for user
    harnesses) pass the regular-file-under-home guard; ``skipped`` is the
    ``(harness_name, host_path)`` pairs a user-harness guard rejected, for the
    caller to warn about. **Pure** (filesystem reads only, no printing) so both
    the mounter (:func:`build_user_mounts`) and the launch-time announce
    (``cli.py``) can call it without double-warning or drifting on the rule.

    User-harness credential mounts must be a **regular file whose resolved
    path stays under the host home**: ``.ssh`` (a directory) and a symlink
    pointing outside ``$HOME`` are both rejected, keeping the mount surface
    to the "any regular file under the host home" boundary the docs state.
    Built-in harnesses keep the historical exists-only behavior (their
    registry entries are all fixed in-tree, not manifest-supplied).

    A user harness's mount whose declared container path is **strictly below
    the container home** is also *staged* (:data:`CONTAINER_MOUNT_STAGING_DIR`),
    reaching its declared path through the entrypoint's symlink — a manifest may
    name a path whose parents the image does not ship (issue #290). Outside the
    home it binds directly, as before staging existed: the linker cannot create
    the parent as ``developer`` (the credential would silently vanish), and
    root-owned parents only hurt writes beside the mount, which cannot happen
    outside the home anyway.

    The staged path ``<staging>/creds/<launch token>/<n>`` is launch-unique
    (:func:`_stage_token`): a bare positional index collided across nested
    launches, linking one launch's declared path onto another's credential.
    """
    home = Path.home()
    to_mount: List[PlannedCredentialMount] = []
    skipped: List[Tuple[str, str]] = []
    stage_token = _stage_token()
    staged_count = 0
    seen = set()
    for entry in (harness, *extra_harnesses):
        is_user = entry.source_dir is not None
        for cred in entry.credential_mounts:
            if cred in seen:
                continue
            seen.add(cred)
            host_file, rejected = resolve_host_credential_file(
                entry.name, cred.host_path, home=home, is_user=is_user
            )
            if rejected:
                skipped.append((entry.name, cred.host_path))
                continue
            if host_file is None:
                continue
            staged = None
            if is_user and _below_container_home(
                cred.container_path
            ):
                staged = (
                    f"{CONTAINER_MOUNT_STAGING_DIR}/creds/{stage_token}/{staged_count}"
                )
                staged_count += 1
            to_mount.append(
                PlannedCredentialMount(
                    entry.name,
                    is_user,
                    cred.host_path,
                    host_file,
                    cred.container_path,
                    cred.mode,
                    staged,
                )
            )
    return to_mount, skipped


def credential_mount_links(
    planned: Iterable[PlannedCredentialMount],
) -> List[Tuple[str, str]]:
    """``(declared, staged)`` for every staged mount in *planned*.

    Read off the same plan the mounts are bound from (``cli.py`` computes it
    once), so the links the entrypoint makes and the destinations the runtime
    binds cannot describe different sets of paths.
    """
    return [(m.container_path, m.staged) for m in planned if m.staged]


def format_mount_links(inherited: str, pairs: Iterable[Tuple[str, str]]) -> str:
    """The :data:`MOUNT_LINKS_ENV` value: ``declared:staged`` pairs, comma-joined.

    Unambiguous because both path grammars that feed it refuse ``:``, ``,`` and
    whitespace. *inherited* is passed through unvalidated: the entrypoint linker
    treats every pair defensively, and a lost link costs one mount, not the
    session. Blank entries are dropped so a stray comma cannot produce an empty
    pair downstream.
    """
    entries = [entry for entry in inherited.split(",") if entry.strip()]
    entries += [f"{declared}:{staged}" for declared, staged in pairs]
    return ",".join(entries)


def read_link_marker(directory) -> Optional[dict]:
    """What the container's linker recorded about *directory*, or ``None``.

    ``None`` for every way of not having the fact — no marker, an unreadable
    one, a `linked` field that is not the yes/no the writer emits — because an
    uninterpretable marker is the same absence as none, not a weaker fact.
    Unknown keys are tolerated so the writer can grow a field without this
    becoming a two-image change. See docs/PLATFORM-QUICKSTART.md, "Ratchet's
    memory", for what the record is for.
    """
    path = Path(directory) / MOUNT_LINK_MARKER
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    record: dict = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip():
            record.setdefault(key.strip(), value.strip())
    if not all(record.get(field) for field in _MARKER_REQUIRED):
        return None
    if record["linked"] not in ("yes", "no"):
        return None
    record["linked"] = record["linked"] == "yes"
    return record


def build_user_mounts(
    runtime: str, harness=None, extra_harnesses=(), *, plan=None
) -> Tuple[List[str], bool]:
    """
    Build mounts for user configuration files and SSH agent.

    Mounts the active harness's credential files (per its registry entry —
    individual files rather than whole config directories, which avoids
    ownership issues with other subdirectories) and the SSH authentication
    socket from the host user's home directory into the container.

    A user harness's credential file binds at the staged destination the plan
    carries rather than at its declared path (see
    :data:`CONTAINER_MOUNT_STAGING_DIR`); the caller forwards the link pairs
    (:func:`credential_mount_links`) so the entrypoint puts the declared path
    back as a symlink.

    Args:
        runtime: Container runtime ('docker' or 'podman')
        harness: Harness registry entry whose credential files to mount;
            defaults to claude (the historical behavior)
        extra_harnesses: Additional harness registry entries whose credential
            files to mount as well — the harnesses implied by the ``--agents``
            fan-out selection, so a child routed to a non-session harness can
            authenticate (issue #131). Duplicate credential entries are
            mounted once; missing host files are skipped as usual.
        plan: A pre-computed ``plan_credential_mounts(...)`` result to consume
            instead of recomputing. The caller passes this to bind and
            announce (``cli.py``) from the *same* evaluation, so what is
            shown can never diverge from what is bound (not merely the same
            logic, the same computed plan); also avoids a redundant stat
            walk. ``None`` computes it here (all other callers).

    Returns:
        Tuple of (mount arguments, ssh_agent_enabled flag)
    """
    if harness is None:
        harness = get_harness("claude")

    args: List[str] = []
    se = selinux_opt(runtime)
    ssh_agent_enabled = False

    to_mount, skipped = plan if plan is not None else plan_credential_mounts(
        harness, extra_harnesses
    )
    for name, host_path in skipped:
        print(
            f"⚠️  User harness {name!r}: credential mount ~/{host_path} is not "
            "a regular file under the host home — skipped (directories and "
            "out-of-home symlinks cannot be mounted via credential_mounts)",
            file=sys.stderr,
        )
    for m in to_mount:
        args += ["-v", f"{m.host_file}:{m.staged or m.container_path}:{m.mode}{se}"]

    # SSH agent
    ssh_sock = os.environ.get("SSH_AUTH_SOCK")
    if ssh_sock:
        args += ["-v", f"{ssh_sock}:/ssh-agent:ro{se}", "-e", "SSH_AUTH_SOCK=/ssh-agent"]
        ssh_agent_enabled = True
    return args, ssh_agent_enabled


def build_user_harness_mounts(
    runtime: str, harness, extra_harnesses=()
) -> Tuple[List[str], bool]:
    """
    Build mounts for user-installed harness definitions (issue #132).

    When the host user-harness directory exists, it is mounted read-only at
    ``CONTAINER_HARNESSES_DIR`` so every in-container consumer — the runner
    dispatch in ``clone_and_exec.py``, ``lmer-supervisor``, ``spawn-harness``
    — resolves the same definitions the host CLI loaded (the host also
    forwards the mount point as ``LMER_HARNESSES_DIR``; see the env dict in
    ``cli.py``).

    When the session harness or any ``--agents``-implied child harness is
    user-installed, a read-write install-cache volume is mounted at
    ``CONTAINER_HARNESS_CACHE_DIR`` (host side created on demand) so a
    runner's install-if-missing step survives across sessions.

    Args:
        runtime: Container runtime ('docker' or 'podman')
        harness: The session's Harness registry entry
        extra_harnesses: Harnesses implied by the ``--agents`` fan-out

    Returns:
        Tuple of (mount arguments, cache_mounted flag). The flag drives the
        ``LMER_HARNESS_CACHE`` env decision in ``cli.py`` — the variable is
        documented as persistent, so it must only be set when the persistent
        mount actually happened.
    """
    args: List[str] = []
    se = selinux_opt(runtime)
    cache_mounted = False
    # absolute(): a relative LMER_HARNESSES_DIR would otherwise reach the
    # runtime's -v as a bare name and be parsed as an (empty) named volume.
    harnesses_dir = user_harnesses.user_harnesses_dir().absolute()
    if harnesses_dir.is_dir():
        args += [
            "-v",
            f"{harnesses_dir}:{user_harnesses.CONTAINER_HARNESSES_DIR}:ro{se}",
        ]
    if any(h.source_dir is not None for h in (harness, *extra_harnesses)):
        # Module-attribute reference (not a from-import) so tests can
        # repoint the cache location on the user_harnesses module itself.
        cache_dir = user_harnesses.DEFAULT_HARNESS_CACHE_DIR
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            print(
                f"⚠️  Cannot create harness cache dir {cache_dir}: {exc} — "
                "the runner will reinstall its CLI each session",
                file=sys.stderr,
            )
        else:
            args += [
                "-v",
                f"{cache_dir}:{user_harnesses.CONTAINER_HARNESS_CACHE_DIR}:rw{se}",
            ]
            cache_mounted = True
    return args, cache_mounted


class FileMountSpec(NamedTuple):
    """A single host-file → container-destination bind mount.

    Produced by ``cli.parse_file_mount_specs`` (which owns all validation);
    by the time a spec exists, ``host`` is an existing file, ``container``
    is an absolute path, and ``mode`` is ``ro`` or ``rw``.
    """

    host: Path
    container: str
    mode: str = "ro"


class DirMountSpec(NamedTuple):
    """A single host-directory → container-destination bind mount.

    The directory counterpart of :class:`FileMountSpec`, produced by
    ``cli.parse_dir_mount_specs`` (which owns all validation): by the time a
    spec exists, ``host`` is an existing *directory*, ``container`` is an
    absolute path, and ``mode`` is ``ro`` or ``rw``.

    A separate type rather than a ``kind`` field on ``FileMountSpec`` because
    the two are validated against different host predicates, and mixing them
    in one list is how a directory eventually reaches the file validator.
    """

    host: Path
    container: str
    mode: str = "ro"


def _build_bind_mounts(runtime: str, specs: Iterable) -> List[str]:
    """``-v host:container:mode`` per spec, with the SELinux label when needed.

    Shared body of :func:`build_file_mounts` and :func:`build_dir_mounts`:
    Docker and Podman need no distinction between binding a file and binding a
    directory, so the arg shape is written once — two copies would let the
    SELinux labeling drift between the two flags.
    """
    se = selinux_opt(runtime)
    args: List[str] = []
    for spec in specs:
        args += ["-v", f"{spec.host}:{spec.container}:{spec.mode}{se}"]
    return args


def build_file_mounts(runtime: str, specs: Iterable[FileMountSpec]) -> List[str]:
    """
    Build volume mounts for explicit per-file mounts (--mount-file).

    Bind-mounts each host file at its container destination, ``ro`` unless
    the spec asks for ``rw``. The file is mounted as-is — never copied — so
    credentials stay wherever the user keeps them on the host.

    Args:
        runtime: Container runtime ('docker' or 'podman')
        specs: Validated file-mount specs

    Returns:
        List of Docker/Podman arguments for the file mounts
    """
    return _build_bind_mounts(runtime, specs)


def build_dir_mounts(runtime: str, specs: Iterable[DirMountSpec]) -> List[str]:
    """
    Build volume mounts for explicit per-directory mounts (--mount-dir).

    Bind-mounts each host directory at its container destination, ``ro``
    unless the spec asks for ``rw``. Mounted as-is, never copied, exactly like
    :func:`build_file_mounts`.

    Two consequences of binding a *directory* the caller should know, since
    neither is visible in the arg: the mount **shadows** whatever the image
    has at that destination (the container sees the host tree, not the baked
    one), and an ``rw`` mount is writable by the container user — which only
    works when that uid can write the host directory (rootless Podman's
    ``--userns=keep-id`` and the image's ``BUILD_UID`` are what make that hold
    for the usual single-user install).

    Args:
        runtime: Container runtime ('docker' or 'podman')
        specs: Validated directory-mount specs

    Returns:
        List of Docker/Podman arguments for the directory mounts
    """
    return _build_bind_mounts(runtime, specs)


def _find_container_socket(runtime: str) -> Optional[Path]:
    """Find the Podman socket path (rootless first, then rootful)."""
    uid = os.getuid()
    candidates = [
        f"/run/user/{uid}/podman/podman.sock",
        "/var/run/podman/podman.sock",
        "/run/podman/podman.sock",
    ]

    for path_str in candidates:
        p = Path(path_str)
        if p.exists():
            return p
    return None


def build_external_taskdef_mounts(
    runtime: str,
    taskdef_paths: List[Path],
) -> Tuple[List[str], List[str]]:
    """
    Build volume mounts for external taskdef directories.

    Each host path in *taskdef_paths* is mounted read-only into the container
    under /Agents/taskdefs/<index>.  The function returns both the mount args
    and the corresponding container-side paths so callers can build
    LMER_TASKDEF_PATHS for the container environment.

    Args:
        runtime: Container runtime ('docker' or 'podman')
        taskdef_paths: Host-side paths from LMER_TASKDEF_PATHS

    Returns:
        (mount_args, container_paths) – Docker/Podman args and the
        container-side directories in the same order as *taskdef_paths*.
    """
    se = selinux_opt(runtime)
    args: List[str] = []
    container_paths: List[str] = []
    for idx, host_path in enumerate(taskdef_paths):
        if not host_path.exists() or not host_path.is_dir():
            continue
        container_dir = f"{EXTERNAL_TASKDEF_MOUNT_BASE}/{idx}"
        args += ["-v", f"{host_path}:{container_dir}:ro{se}"]
        container_paths.append(container_dir)
    return args, container_paths


def build_checkout_mount(runtime: str, checkout_path: Path) -> List[str]:
    """
    Build volume mount for a local checkout as /workspace.

    Used when --checkout is specified without --service (no Docker socket needed).

    Args:
        runtime: Container runtime ('docker' or 'podman')
        checkout_path: Absolute path to local source checkout on host

    Returns:
        List of Docker/Podman arguments for the workspace mount
    """
    se = selinux_opt(runtime)
    return ["-v", f"{checkout_path}:/workspace:rw{se}"]


def resolve_host_uv_cache_dir() -> Path:
    """
    Resolve the host's uv cache directory using uv's own resolution rules.

    Honors `$UV_CACHE_DIR` first, then `$XDG_CACHE_HOME/uv`, falling back to the
    platform-appropriate default (`~/.cache/uv` on Linux, `~/Library/Caches/uv`
    on macOS). The returned path may not exist on disk — callers should check.

    Returns:
        Path to the host uv cache directory (existence not guaranteed)
    """
    explicit = os.environ.get("UV_CACHE_DIR")
    if explicit:
        return Path(explicit).expanduser()

    xdg = os.environ.get("XDG_CACHE_HOME")
    if xdg:
        return Path(xdg).expanduser() / "uv"

    home = Path.home()
    if sys.platform == "darwin":
        return home / "Library" / "Caches" / "uv"
    return home / ".cache" / "uv"


def build_host_uv_cache_mount(runtime: str, host_cache_dir: Path) -> List[str]:
    """
    Build read-write mount for the host's uv cache directory.

    Mounts the host's uv cache at the container's default uv cache location so
    `uv` operations inside the container (e.g. installing project dependencies
    in the target repo) reuse already-downloaded packages instead of fetching
    them from PyPI. Mounted read-write so newly installed packages populate the
    shared cache and benefit subsequent sessions on either side.

    Args:
        runtime: Container runtime ('docker' or 'podman')
        host_cache_dir: Path to the uv cache directory on the host

    Returns:
        List of Docker/Podman arguments for the uv cache mount
    """
    se = selinux_opt(runtime)
    return ["-v", f"{host_cache_dir}:{CONTAINER_UV_CACHE_DIR}:rw{se}"]


def resolve_host_clone_cache_dir() -> Path:
    """
    Resolve the host directory for the persistent git clone cache.

    Honors `$LMER_CLONE_CACHE_DIR` first (with `~` expansion); an empty or
    unset value falls back to `~/.lmer/clone-cache`. The returned path may
    not exist on disk — the caller creates it before mounting.

    The value is validated because both halves of the feature read it and a
    bad value splits them apart or over-shares (review on !154):

    - A **relative** path is refused: the container mount string
      (`cache:/clone-cache:ro`) would be read by Docker/Podman as a *named
      volume* while the host-side updater created and populated a real
      `./cache` directory — the container would never see the mirrors.
    - An obviously **broad root** (`/`, `$HOME`) is refused. Since #135 the
      container never sees the root itself — only the individual mirrors a
      launch needs — so this is no longer a confidentiality guard; it is a
      guard on the *host* side of the feature: the updater creates
      `<host>/<group>/<project>.git` mirror trees directly under this path,
      and a home directory (let alone `/`) is not a directory to scatter
      those through, nor one where a mirror-shaped path is guaranteed not to
      collide with real content.

    Either case warns and falls back to the default, which is always safe:
    a fresh cache costs one direct clone, never correctness.

    Returns:
        Path to the host clone-cache directory (existence not guaranteed)
    """
    default = Path.home() / ".lmer" / "clone-cache"
    explicit = os.environ.get("LMER_CLONE_CACHE_DIR", "").strip()
    if not explicit:
        return default
    candidate = Path(explicit).expanduser()
    if not candidate.is_absolute():
        print(
            f"⚠️  LMER_CLONE_CACHE_DIR must be an absolute path (got {explicit!r}); "
            f"using {default}",
            file=sys.stderr,
        )
        return default
    if candidate == Path(candidate.anchor) or candidate == Path.home():
        print(
            f"⚠️  LMER_CLONE_CACHE_DIR is too broad to bind-mount ({candidate}); "
            f"using {default}",
            file=sys.stderr,
        )
        return default
    return candidate


def plan_clone_cache_mirror_mounts(
    host_cache_dir: Path, repo_urls: Iterable[Optional[str]]
) -> List[Tuple[Path, str]]:
    """
    Resolve a launch's repo URLs to the cache mirrors it may borrow from.

    Returns ``(host_mirror_path, container_path)`` pairs — one per **existing**
    mirror, deduplicated, in first-seen order — for the caller to bind-mount.
    The container path keeps the mirror at the same position under
    ``/clone-cache`` that the whole-root mount used to give it, so the
    container's own ``_mirror_path`` lookup finds it unchanged.

    Only mirrors that already exist are returned (issue #135):

    - A mirror the cache has not built yet is simply absent from the list.
      The container then clones directly while the host-side updater builds
      the mirror for next time — the cold-cache path, unchanged. The runtime
      must never be handed a missing bind source: Docker and Podman would
      create it, root-owned, on the host.
    - "Exists" means the mirror carries a ``HEAD``, which is the same test
      the container applies before it will reference a mirror at all — so
      a directory the cache could never use is not mounted either.
    - A mirror whose resolved path escapes the cache root (a symlink planted
      under it) is skipped: with per-mirror binds the symlink is followed
      **host-side**, so honoring it would mount an arbitrary host directory.
      A path containing ``:`` is skipped for the same class of reason — the
      runtime's ``-v`` syntax would mis-split it.

    Deduplication is by mirror path rather than by URL, which also collapses
    the same repo reached by different URL spellings (the work repo and the
    napkin repo are frequently one URL, tokenized differently).

    Args:
        host_cache_dir: Path to the clone-cache root on the host
        repo_urls: Clone URLs this launch will use (None/empty entries ignored)

    Returns:
        List of (host mirror path, container mount path) pairs
    """
    try:
        root_resolved = host_cache_dir.resolve()
    except OSError:
        return []

    pairs: List[Tuple[Path, str]] = []
    seen: set[Path] = set()
    for url in repo_urls:
        if not url:
            continue
        mirror = _mirror_path(host_cache_dir, url)
        if mirror is None or mirror in seen:
            continue
        seen.add(mirror)
        if ":" in str(mirror):
            continue
        try:
            if not (mirror / "HEAD").is_file():
                continue
            if not mirror.resolve().is_relative_to(root_resolved):
                continue
            relative = mirror.relative_to(host_cache_dir)
        except (OSError, ValueError):
            continue
        pairs.append((mirror, f"{CONTAINER_CLONE_CACHE_DIR}/{relative.as_posix()}"))
    return pairs


def build_clone_cache_mounts(
    runtime: str, host_cache_dir: Path, repo_urls: Iterable[Optional[str]]
) -> Tuple[List[str], List[Tuple[Path, str]]]:
    """
    Build the read-only mounts for the persistent git clone cache.

    Mounts **only the mirrors this launch needs** — one bind per repo it is
    about to clone — at their usual place under the container's fixed
    clone-cache location, so the container's clone script
    (clone_and_exec.py) can borrow objects from the host-maintained bare
    mirrors via ``--reference <mirror> --dissociate``. Mounting the cache
    *root* instead (what lmer did before issue #135) handed every session
    the full history of every repo the user had ever cached, including
    private repos that session was never given credentials for; ``:ro``
    protects the cache's integrity, not its confidentiality.

    All mirror maintenance stays host-side (lmer_cli.clone_cache, forked at
    launch); the container only ever reads, so each mount is ``:ro`` — a
    session structurally cannot write a token into, or corrupt, the shared
    cache. A stale or missing mirror is fine: the clone still talks to the
    real origin and fetches whatever the mirror lacks.

    Args:
        runtime: Container runtime ('docker' or 'podman')
        host_cache_dir: Path to the clone-cache root on the host
        repo_urls: Clone URLs this launch will use (None/empty entries ignored)

    Returns:
        (Docker/Podman arguments, the (host, container) pairs they mount) —
        both empty when no mirror for this launch exists yet
    """
    se = selinux_opt(runtime)
    pairs = plan_clone_cache_mirror_mounts(host_cache_dir, repo_urls)
    args: List[str] = []
    for mirror, container_path in pairs:
        args += ["-v", f"{mirror}:{container_path}:ro{se}"]
    return args, pairs


def build_release_signing_key_mount(
    runtime: str, host_key_path: Path
) -> Tuple[List[str], Optional[str]]:
    """
    Build the read-only mount that delivers the release SSH signing key.

    Binds the host private key at the fixed container location
    ``CONTAINER_RELEASE_SIGNING_KEY_PATH`` so a release-taskdef session can
    sign tags (``git tag -s`` with ``user.signingKey`` pointing at the
    mount). The key is mounted as-is — never copied — and always ``:ro``.

    Applies the same guard :func:`plan_credential_mounts` applies to
    user-harness credentials: the key must be a **regular file whose
    resolved path stays under the host home** — directories and symlinks
    escaping ``$HOME`` are refused, missing files are refused. **Pure**
    (filesystem reads only, no printing): a refusal is returned as
    ``([], reason)`` so the caller decides whether it is fatal (for the
    release session gate in cli.py it is — a session that cannot sign must
    not start, matching the fail-fast LMER_MOUNT_FILES precedent).

    Args:
        runtime: Container runtime ('docker' or 'podman')
        host_key_path: Path to the release signing private key on the host

    Returns:
        ``(mount_args, None)`` on success, ``([], reason)`` when the key is
        missing or rejected by the guard
    """
    # absolute(): a relative path would reach the runtime's -v as a bare
    # name and be parsed as an (empty) named volume (see the harnesses-dir
    # mount above).
    key = host_key_path.expanduser().absolute()
    if not key.exists():
        return [], f"release signing key {host_key_path} does not exist"
    # is_file() follows symlinks, so also require the resolved target to
    # stay under the resolved home — same rule as plan_credential_mounts.
    if not key.is_file():
        return [], f"release signing key {host_key_path} is not a regular file"
    if not key.resolve().is_relative_to(Path.home().resolve()):
        return [], (
            f"release signing key {host_key_path} resolves outside the host home"
        )
    se = selinux_opt(runtime)
    return ["-v", f"{key}:{CONTAINER_RELEASE_SIGNING_KEY_PATH}:ro{se}"], None


def _gpgconf_dir(key: str) -> Tuple[Optional[Path], Optional[str]]:
    """Ask gpgconf for one of its ``--list-dirs`` paths.

    gpgconf's own answer, not a parse of some rendering of it: where each
    socket lives depends on gnupg's socketdir rules, and asking the producer
    is what keeps lmer out of reimplementing them.

    Returns ``(path, None)`` or ``(None, reason)``.
    """
    cmd = ["gpgconf", "--list-dirs", key]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"cannot run `{' '.join(cmd)}` to resolve the gpg-agent socket: {exc}"
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip() or f"exit {proc.returncode}"
        return None, f"`{' '.join(cmd)}` failed: {detail}"
    value = proc.stdout.strip()
    if not value:
        return None, f"`{' '.join(cmd)}` printed no path"
    return Path(value), None


def _refuse_main_agent_socket(sock: Path) -> Optional[str]:
    """Refuse the agent's MAIN socket when an explicit path names it.

    Forwarding the main socket would hand the container an unrestricted
    agent connection — secret-key export, passphrase changes, key deletion
    — which is the whole reason this feature forwards the *extra* socket
    instead. ``auto`` cannot get this wrong (gpgconf answers with the extra
    socket by name); an explicit path can, and ``S.gpg-agent`` is the
    obvious-looking of the two names.

    Two checks, strongest first:

    1. gpgconf's own ``agent-socket`` answer. A fact from the producer, and
       the same source ``auto`` already trusts — but it only speaks for the
       gpg home gpgconf itself resolves.
    2. Failing that, the name: ``S.gpg-agent`` with a sibling
       ``S.gpg-agent.extra`` beside it. A gnupg naming convention rather
       than a promise, which is why it is the fallback and why it demands
       the sibling — the extra socket it would have the operator use must
       actually be there.

    Beyond these an explicit path is trusted as given: a socket under some
    other home, with no ``.extra`` sibling and unknown to gpgconf, is
    indistinguishable from a deliberately-placed forwarding socket. Returns
    a reason string to refuse with, or ``None`` to accept.
    """
    resolved = sock.resolve()
    main_socket, _ = _gpgconf_dir("agent-socket")
    if main_socket is not None and main_socket.expanduser().absolute().resolve() == resolved:
        extra, _ = _gpgconf_dir("agent-extra-socket")
        hint = f" — forward {extra} instead" if extra is not None else ""
        return (
            f"{sock} is the gpg-agent MAIN socket (gpgconf names it "
            f"agent-socket): a container reaching the agent through it could "
            f"export secret keys{hint}, or set LMER_ANSIBLE_GPG_AGENT=auto"
        )
    if sock.name == "S.gpg-agent" and (sock.parent / "S.gpg-agent.extra").exists():
        return (
            f"{sock} looks like the gpg-agent MAIN socket (an "
            f"S.gpg-agent.extra sits beside it): a container reaching the "
            f"agent through it could export secret keys — forward "
            f"{sock.parent / 'S.gpg-agent.extra'} instead, or set "
            f"LMER_ANSIBLE_GPG_AGENT=auto"
        )
    return None


def resolve_gpg_extra_socket(
    configured: str,
) -> Tuple[Optional[Path], Optional[str]]:
    """Resolve the host gpg-agent **extra** socket to forward (issue #355).

    ``configured`` is the operator's ``LMER_ANSIBLE_GPG_AGENT`` value:
    ``auto`` asks gpgconf, anything else is taken as the socket path.

    Guards: the path must exist and be a **socket**, and an explicit path
    must not name the agent's MAIN socket (see
    :func:`_refuse_main_agent_socket` — ``auto`` cannot, since gpgconf
    answers with the extra socket by name). Deliberately no under-home
    constraint — unlike the release signing key, the extra socket's natural
    home is under ``/run/user/<uid>/``, so that rule would reject the
    normal case.

    **Pure** apart from the gpgconf query: a refusal comes back as
    ``(None, reason)`` for the caller to decide on (fatal for the ansible
    session it was configured for, and for nothing else).
    """
    value = configured.strip()
    explicit = value.lower() != "auto"
    if explicit:
        candidate = Path(value).expanduser()
    else:
        candidate, reason = _gpgconf_dir("agent-extra-socket")
        if reason:
            return None, reason
    sock = candidate.absolute()
    if not sock.exists():
        return None, (
            f"gpg-agent socket {sock} does not exist — start the agent "
            "(`gpg-connect-agent /bye`) or point LMER_ANSIBLE_GPG_AGENT at "
            "the right path"
        )
    if not stat.S_ISSOCK(sock.stat().st_mode):
        return None, f"gpg-agent socket {sock} is not a socket"
    if explicit:
        reason = _refuse_main_agent_socket(sock)
        if reason:
            return None, reason
    return sock, None


def resolve_gpg_pubring(
    configured: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[Path], Optional[str]]:
    """Resolve the **public** keyring to mount alongside the agent socket.

    Decryption needs the keyring to resolve a keygrip (the secret key stays
    in the host agent) and encryption needs the recipients, so forwarding
    the socket alone is not enough. ``pubring.kbx`` is public material by
    construction — a gpg keyring holds no secret key material, which
    lives in the agent's own key store.

    ``configured`` (``LMER_ANSIBLE_GPG_PUBRING``) names the keyring
    outright. Unset, exactly two candidates are tried inside the host's gpg
    home (``$GNUPGHOME``, else ``~/.gnupg``): ``pubring.kbx`` then
    ``pubring.gpg``. No further guessing — a layout neither candidate
    covers is a named refusal pointing at the override.

    Guards: a regular file, a suffix gpg actually reads
    (:data:`GPG_PUBRING_SUFFIXES` — the file name is what picks gpg's
    parser), and a **resolved** path that stays under the host home or
    under the directory the operator named. That last one is the release
    key's containment rule adapted: a symlink must not swing the mount onto
    a keyring naming recipients the operator never chose.
    """
    environ = os.environ if env is None else env
    explicit = (configured or "").strip()
    if explicit:
        named = Path(explicit).expanduser().absolute()
        candidates = [named]
        # The directory the operator named — the containment root for the
        # explicit case, since their keyring may legitimately live outside
        # the home (a shared vault dir, a removable volume).
        root = named.parent.resolve()
        missing = f"gpg public keyring {named} does not exist"
    else:
        gpg_home = Path(
            environ.get("GNUPGHOME") or (Path.home() / ".gnupg")
        ).expanduser().absolute()
        candidates = [gpg_home / f"pubring{suffix}" for suffix in GPG_PUBRING_SUFFIXES]
        root = gpg_home.resolve()
        missing = (
            f"no gpg public keyring found in {gpg_home} (looked for "
            + " and ".join(c.name for c in candidates)
            + ") — name one with LMER_ANSIBLE_GPG_PUBRING"
        )

    found = next((c for c in candidates if c.exists()), None)
    if found is None:
        return None, missing
    if not found.is_file():
        return None, f"gpg public keyring {found} is not a regular file"
    if found.suffix not in GPG_PUBRING_SUFFIXES:
        return None, (
            f"gpg public keyring {found} must be named "
            + " or ".join(f"*{suffix}" for suffix in GPG_PUBRING_SUFFIXES)
            + " — gpg picks its keyring parser from the file name"
        )
    resolved = found.resolve()
    if not (
        resolved.is_relative_to(Path.home().resolve())
        or resolved.is_relative_to(root)
    ):
        return None, (
            f"gpg public keyring {found} resolves to {resolved}, outside both "
            f"the host home and {root}"
        )
    return found, None


def container_gpg_pubring_path(pubring_path: Path) -> str:
    """Where a resolved host keyring is mounted inside the container.

    The host suffix rides along so the container side keeps reading the
    same keyring format it was handed.
    """
    return f"{CONTAINER_GPG_PUBRING_PREFIX}{pubring_path.suffix}"


def build_gpg_agent_mounts(
    runtime: str, socket_path: Path, pubring_path: Path
) -> List[str]:
    """Build the read-only binds that forward gpg into an ansible session.

    Same mechanics as the ``SSH_AUTH_SOCK`` forward in
    :func:`build_user_mounts`: the socket is bound as-is, never copied, and
    ``:ro``. **Pure** — both paths arrive already validated by
    :func:`resolve_gpg_extra_socket` / :func:`resolve_gpg_pubring`.

    The container env carries only the remapped destinations; the
    entrypoint turns them into a GNUPGHOME (a copy of the keyring, plus a
    ``%Assuan%`` redirect file written into the socket directory gpgconf
    reports for that home), because modern gpg derives the agent socket
    from its own configuration and ignores the environment for it.
    """
    se = selinux_opt(runtime)
    return [
        "-v",
        f"{socket_path}:{CONTAINER_GPG_AGENT_SOCKET_PATH}:ro{se}",
        "-v",
        f"{pubring_path}:{container_gpg_pubring_path(pubring_path)}:ro{se}",
    ]


def build_service_mode_mounts(runtime: str, checkout_path: Path) -> List[str]:
    """
    Build volume mounts for service mode.

    Mounts the local checkout as /workspace and the container runtime socket
    for exec access to the target service container.

    Args:
        runtime: Container runtime ('docker' or 'podman')
        checkout_path: Absolute path to local source checkout on host

    Returns:
        List of Docker/Podman arguments for service mode mounts
    """
    args = build_checkout_mount(runtime, checkout_path)

    # Mount Podman socket for exec access
    sock = _find_container_socket(runtime)
    if sock is not None:
        # Always mount to /run/podman/podman.sock inside the container so that
        # podman-remote (with CONTAINER_HOST=unix:///run/podman/podman.sock)
        # finds it regardless of host socket location.
        container_sock = "/run/podman/podman.sock"
        args += ["-v", f"{sock}:{container_sock}:rw"]
        # Add the socket's group so the container user can access it
        try:
            sock_gid = sock.stat().st_gid
            args += ["--group-add", str(sock_gid)]
        except OSError:
            pass

    return args
