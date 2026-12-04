"""
Container entrypoint for repository cloning and command execution.

This script runs inside the container to:
1. Clone the target repository into /workspace
2. Checkout specified branch or ref
3. Clone secondary MRs (if any) into subdirectories
4. Execute either Claude Code runner or arbitrary commands

It is invoked by the host CLI with repository configuration passed via
environment variables (LMER_REPO_URL, LMER_CHECKOUT_BRANCH, LMER_CHECKOUT_REF).

The same building blocks (ensure_clone, ensure_work_repo_directory,
provision_documentation) are also re-used by ``setup_workspace()`` — the
on-demand workspace bootstrap behind the ``work setup-workspace`` command,
which lets a chat-mode session that started without a repository set
``/workspace`` up the same way a repo-targeted session does at startup
(issue #69).

Note: This script's entrypoint path (``main()`` and the helpers it calls)
runs standalone (not as part of the lmer_cli package) and must not import
from lmer_cli or work_repo modules — it executes before the package is
guaranteed importable. ``setup_workspace()`` is only ever invoked from the
``work`` CLI (where the package *is* importable), but it too is kept
stdlib-only here so all container-side setup logic lives in one place.
The single guaranteed non-stdlib import is PyYAML: parsing the canonical
source config ``{work_repo}/sources.yaml`` (issue #105) needs a YAML
parser, and the Containerfile guarantees PyYAML for the invoking
interpreter. Even so the import is lazy and guarded (``_import_yaml``) so
the entrypoint still runs stdlib-only when no ``sources.yaml`` exists;
when one IS present and the import fails, startup is refused
(``_refuse_start_if_sources_unreadable``) — a present config that cannot
be read must never be silently ignored.

The second guarded seam is the lmer-schema core (issue #353): a work repo
in the schema form places this launch's record by REGISTRY LOOKUP over
normalized remotes (D8/D21), which has exactly one definition —
``lmer_schema.registry``/``lmer_cli.container.sources.normalize_repo_url``.
Mirroring that here would be a second implementation of identity, so
``_resolve_work_repo_placement`` imports the core lazily and guarded,
exactly as ``_import_yaml`` does, and answers "legacy" without importing
anything when the tree carries no ``_lmer.yaml`` (a single stat — the
same presence test the core itself uses). A tree that DOES carry one and a
build that cannot import the core is a refusal to place anything, never a
fall back to the legacy names: that fallback would write a schema-form
tree's record at ``{host}/{project}/runs/`` and split the tree in two
(D20). This is the one exception to the stdlib-only rule above and it is
a degrade-to-legacy exception, not a dependency.

The same seam serves the manifest's ``sources:`` tier (issue #370): a
present ``_lmer.yaml`` is the second declaration file, and
``_resolve_declared_sources`` reads it through the core's ONE manifest
parser (``lmer_schema.manifest.load_manifest``, imported function-locally
and guarded exactly like the placement code's) and hands the raw section
to the standalone loader (``load_sources(..., manifest_sources=,
manifest_path=)``). A tree with neither declaration file stays stdlib-only
and silent; a present manifest that PyYAML or the core cannot read refuses
start, exactly as a present ``sources.yaml`` does.
"""
from __future__ import annotations

import importlib.util
import os
import random
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

# Git config that disables the LFS smudge/process filters and marks them
# non-required. Used when git-lfs is not installed so a target repo that
# tracks files via LFS still checks out (as pointer files) instead of
# aborting the checkout with ``git-lfs: command not found`` (exit 128).
# Single source of truth for both the ``-c`` clone flags and the repo-local
# persistence in _persist_lfs_skip_config.
_LFS_SKIP_CONFIG = (
    ("filter.lfs.smudge", ""),
    ("filter.lfs.process", ""),
    ("filter.lfs.required", "false"),
)

# The same settings as ``git -c`` flags. Must precede the ``clone`` subcommand
# so they cover the clone's implicit checkout.
_LFS_SKIP_FLAGS = [
    arg for key, value in _LFS_SKIP_CONFIG for arg in ("-c", f"{key}={value}")
]

# Runner command tokens this entrypoint dispatches to a harness runner script.
# NOTE: standalone copy of the names in lmer_cli.harness.HARNESSES (this module
# runs inside the container without the lmer_cli import path — see header).
# tests/test_harness_runners.py guards that the two stay in sync.
KNOWN_HARNESS_RUNNERS = {
    "claude-runner",
    "codex-runner",
    "pi-runner",
    "agy-runner",
}

#: How long the session-end backstop may take (a work-repo push). The container's
#: stop timeout (lmer_cli.runtime.STOP_TIMEOUT_SECONDS) must exceed it.
SESSION_END_TIMEOUT_SECONDS = 180

#: The runner's usage-checkpoint timer (#647). Standalone copies of
#: work_repo.usage.CHECKPOINT_ENV / DEFAULT_CHECKPOINT_SECONDS / ENABLED_ENV.
USAGE_ENABLED_ENV = "LMER_USAGE"
USAGE_CHECKPOINT_ENV = "LMER_USAGE_CHECKPOINT_SECONDS"
USAGE_DEFAULT_CHECKPOINT_SECONDS = 900
USAGE_CHECKPOINT_TIMEOUT_SECONDS = 120
#: How long teardown waits for an in-flight checkpoint. Small: the stop timeout
#: leaves only ~20 s above SESSION_END_TIMEOUT_SECONDS.
USAGE_CHECKPOINT_JOIN_SECONDS = 10
USAGE_CHECKPOINT_THREAD_NAME = "lmer-usage-checkpoint"

# The canonical source config (sources.yaml, issue #105) file name at the
# work-repo root (single source of truth for the refusal check and the
# resolution step — see the section banner further down).
SOURCES_CONFIG_NAME = "sources.yaml"

# The plexus manifest (spec §4, issue #353). Spelled here for ONE purpose:
# a stdlib presence probe answering "is anything schema-shaped here at all",
# which is the question that decides whether the lmer-schema core matters to
# this launch — see _resolve_work_repo_placement. Nothing here opens or parses
# it; the core owns the name for every read (lmer_schema.manifest), and the
# probe is deliberately the same test the core's own detection uses
# (is_symlink() first, so a dangling manifest symlink still reads as present).
PLEXUS_MANIFEST_NAME = "_lmer.yaml"

# The two project-scope area names container start creates in a schema-form
# tree: the run area (D22 — a launch's session dir hangs under
# `_runs/<slug>/`) and the project info dir, the schema spelling of the
# legacy chain's `{host}/{project}/info/`. Standalone copies of the work
# CLI's `project_area("runs", "_runs")` / `project_area("info", "_info")`
# mapping, pinned against it by tests/test_clone_and_exec_session_dir.py
# (the dir created here must be the dir `work` later resolves).
SCHEMA_RUNS_DIR = "_runs"
SCHEMA_INFO_DIR = "_info"

# A session id names ONE directory inside a run's group in schema form, so a
# value carrying a path separator, an empty/`.`/`..` segment or a glob
# character is not one. Mirrors work_repo.run_state._usable_session_id (and
# through it lmer_platform.answer._reject_traversal); the parity is a test,
# because this module cannot import either.
_UNSAFE_SESSION_SEGMENTS = frozenset({"", ".", ".."})
_SESSION_PATTERN_CHARS = "*?["

# What makes a child of a group a RECORD rather than an address: it holds a
# state file. Same names, in the same order, as work_repo.run_state's
# STATE_FILE/LEGACY_STATE_FILE and lmer_platform.workrepo._STATE_FILENAMES —
# the two resolvers that read this tree — pinned against them by
# tests/test_clone_and_exec_session_dir.py, since this module can import
# neither. Used by _session_record_exists, never written here.
_STATE_FILENAMES = ("state.yaml", "state.yml")

# A bare full SHA-1 task target; run slugs use its 12-char short form
# (work_repo.run_state.derive_slug, issue #87 D4).
_FULL_SHA_RE = re.compile(r"[0-9a-fA-F]{40}")

# Env var carrying the taskdef ref override. Participates in the per-field
# resolution matrix for the taskdef source only — there is no napkin ref
# (spec: `ref` is valid under `sources.taskdef` in schema 1).
_TASKDEF_REF_ENV = "LMER_TASKDEF_REF"

# Fixed in-container clone destinations for the resolved sources — the same
# paths clone_aux_repos targets for the env-var forms (which is what makes
# the seam's loud declared clone idempotent with the later aux-clone pass:
# ensure_clone no-ops once .git exists).
_SOURCE_DESTS = {"taskdef": "/taskdef", "napkin": "/napkin"}

# Resolution origins, printed in the greppable banner
# ``source <name>: <scrubbed-url> (<origin>)`` (spec §3, the container-side
# authoritative record and smoke-test hook). ENV_MATCH is row 2 of the
# matrix — the env value is the credentialed form of the declaration, not a
# genuine override — kept distinct from ENV_OVERRIDE (a real mismatch
# resolved in env's favor) so this banner agrees with the host-side
# --show-env display, which labels the matching case env-match too.
# ORIGIN_UNSET_FALLBACK never prints a banner — silent legacy mode is
# literally zero output (spec G5) — but stays in the shared vocabulary for
# --show-env parity.
# ORIGIN_DECLARED is the legacy-only spelling (mirrored by sources.py's
# ORIGIN_DECLARED). Once a `_lmer.yaml` is present (issue #370) a declared
# row names its tier instead — `declared (manifest)` / `declared
# (sources.yaml)` — and that label is spelled by the standalone loader's
# declared_origin_label, never by hand here, so the banner and --show-env
# cannot drift. The env rows (env-match, env-override, env-only) keep their
# spelling at either tier: the value in effect came from the env, not from a
# file. tests/test_clone_and_exec_sources.py pins both mirrors.
ORIGIN_DECLARED = "declared"
ORIGIN_ENV_MATCH = "env-match"
ORIGIN_ENV_OVERRIDE = "env-override"
ORIGIN_ENV_ONLY = "env-only"
ORIGIN_UNSET_FALLBACK = "unset-fallback"

# Sentinel _prompt_source_choice returns when stdin hits EOF before the
# operator answers. Not an origin and never a resolution — the caller
# treats it exactly like the headless mismatch row (refuse start, exit 2),
# because an unanswered mismatch has no safe default.
PROMPT_ABORTED = "aborted"

# git's `<transport>::<address>` URL form (see is_remote_helper_url).
_REMOTE_HELPER_URL = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*::")

#: A local work repo (#726) reaches a session as the platform's git socket,
#: mounted here, with this bridge as the /work remote. lmer_cli.local_work_repo
#: reads these from here because this script stays stdlib-only.
LOCAL_WORK_SOCKET_DIR = "/lmer-work-git"
LOCAL_WORK_SOCKET_NAME = "git.sock"
LOCAL_WORK_BRIDGE = "/Agents/global/libexec/lmer-work-git"
LOCAL_WORK_BRIDGE_URL = f"ext::python3 {LOCAL_WORK_BRIDGE} %S"
# git refuses ext:: unless allowed; `clone -c` allows it for this clone and
# leaves it in /work's config for every later fetch and push.
_EXT_ALLOW = ("-c", "protocol.ext.allow=always")


def run(cmd: list[str]) -> int:
    """
    Execute a command and return its exit code.

    Args:
        cmd: Command and arguments to execute

    Returns:
        Exit code from subprocess.call
    """
    return subprocess.call(cmd)


def check_call(cmd: list[str]) -> None:
    """
    Execute a command and raise exception if it fails.

    Args:
        cmd: Command and arguments to execute

    Raises:
        subprocess.CalledProcessError: If command returns non-zero exit code
    """
    subprocess.check_call(cmd)


def _scrub_credentials(text: str) -> str:
    """Strip ``user:password@`` / ``oauth2:<token>@`` credentials from any URL
    embedded in *text*.

    Clone commands now receive clean URLs, but this remains the defensive error
    boundary for older repositories, caller-supplied remotes, and transport
    values that have not reached the credential-file seam yet. Uses a regex that
    cannot raise, so it is always safe to wrap an error string with.
    """
    if not text:
        return text
    return re.sub(r"(://)[^/\s]*@", r"\1", text)


@dataclass(frozen=True)
class _SessionGitCredential:
    """A clean clone URL and the mode-0600 helper file that authenticates it."""

    clean_url: str
    scope_url: str
    path: Path

    @property
    def helper(self) -> str:
        return f"store --file={shlex.quote(str(self.path))}"


def _credential_scope_url(clean_url: str) -> str:
    """Return Git's credential-match URL without query or fragment data."""
    try:
        parsed = urlparse(clean_url)
        return parsed._replace(query="", fragment="").geturl()
    except Exception:
        return clean_url


def _write_session_git_credential(repo_url: str) -> "tuple[str, _SessionGitCredential | None]":
    """Move embedded URL credentials into a session-local Git helper file.

    The host keeps resolving tokens exactly as before and transports the result
    as URL userinfo. This is the container boundary where that transient form
    ends: the returned URL has no userinfo, the credential is stored in a
    mode-0600 file, and no token is placed in Git argv or configuration.

    A fresh file per URL occurrence preserves dedicated credentials for target,
    work, and auxiliary repositories even when they share a hostname.
    """
    if not repo_url or "://" not in repo_url:
        return repo_url, None
    try:
        parsed = urlparse(repo_url)
    except Exception:
        return repo_url, None
    if parsed.scheme.lower() not in {"http", "https", "file"}:
        return repo_url, None
    if not (parsed.username or parsed.password):
        return _scrub_credentials(repo_url), None

    clean_url = _scrub_credentials(repo_url)
    credential_url = repo_url
    if parsed.username and parsed.password is None:
        # credential-store ignores username-only URL entries. Preserve the
        # transport meaning while spelling the absent password explicitly so
        # `git credential fill` can return the username/token.
        userinfo, hostinfo = parsed.netloc.rsplit("@", 1)
        credential_url = parsed._replace(
            netloc=f"{userinfo}:@{hostinfo}"
        ).geturl()
    host = (parsed.hostname or "git").lower()
    safe_host = re.sub(r"[^a-z0-9]+", "_", host).strip("_") or "git"
    home = Path(os.environ.get("HOME", "/home/developer"))
    home.mkdir(parents=True, exist_ok=True)
    fd, filename = tempfile.mkstemp(
        prefix=f".git-credentials-{safe_host}-", dir=str(home)
    )
    path = Path(filename)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as credential_file:
            credential_file.write(credential_url)
            credential_file.write("\n")
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            path.unlink()
        except OSError:
            pass
        raise

    return clean_url, _SessionGitCredential(
        clean_url=clean_url,
        scope_url=_credential_scope_url(clean_url),
        path=path,
    )


def _credential_git_args(credential: "_SessionGitCredential | None") -> list[str]:
    """Process-scoped Git config for clone authentication, containing no token."""
    if credential is None:
        return []
    prefix = f"credential.{credential.scope_url}"
    return [
        "-c", f"{prefix}.useHttpPath=true",
        "-c", f"{prefix}.helper=",
        "-c", f"{prefix}.helper={credential.helper}",
    ]


def _persist_git_credential_helper(
    repo_dir: Path, credential: "_SessionGitCredential | None"
) -> None:
    """Keep only a non-secret helper reference for later fetches and pushes."""
    if credential is None:
        return
    prefix = f"credential.{credential.scope_url}"
    try:
        check_call([
            "git", "-C", str(repo_dir), "config", "--local", "--replace-all",
            f"{prefix}.useHttpPath", "true",
        ])
        # The empty value resets inherited helpers for this URL; the following
        # entry makes lmer's exact session credential authoritative.
        check_call([
            "git", "-C", str(repo_dir), "config", "--local", "--replace-all",
            f"{prefix}.helper", "",
        ])
        check_call([
            "git", "-C", str(repo_dir), "config", "--local", "--add",
            f"{prefix}.helper", credential.helper,
        ])
    except Exception as exc:
        print(
            f"⚠️  Failed to persist Git credential helper for "
            f"{credential.clean_url}: {_scrub_credentials(str(exc))}",
            file=sys.stderr,
        )
        raise


def _lmer_credential_helper_path(value: str) -> "Path | None":
    """Return the session-file path named by an lmer credential helper."""
    try:
        parts = shlex.split(value)
    except ValueError:
        return None
    if not parts or parts[0] != "store":
        return None
    for index, part in enumerate(parts[1:], 1):
        if part.startswith("--file="):
            candidate = part.removeprefix("--file=")
        elif part == "--file" and index + 1 < len(parts):
            candidate = parts[index + 1]
        else:
            continue
        path = Path(candidate)
        return path if path.name.startswith(".git-credentials-") else None
    return None


def _clear_lmer_git_credential_helper(
    repo_dir: Path, clean_url: str, *, preserve_live: bool = False
) -> None:
    """Remove lmer's helper, optionally retaining a live session file."""
    prefix = f"credential.{_credential_scope_url(clean_url)}"
    result = subprocess.run(
        [
            "git", "-C", str(repo_dir), "config", "--local", "--get-all",
            f"{prefix}.helper",
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return
    helper_paths = [
        path
        for value in result.stdout.splitlines()
        if (path := _lmer_credential_helper_path(value)) is not None
    ]
    if not helper_paths:
        return
    if preserve_live and any(path.is_file() for path in helper_paths):
        return
    for suffix in ("helper", "useHttpPath"):
        subprocess.run(
            [
                "git", "-C", str(repo_dir), "config", "--local",
                "--unset-all", f"{prefix}.{suffix}",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


# --- Canonical source config (sources.yaml / _lmer.yaml, #105, #370) -------
# {work_repo}/sources.yaml declares the canonical taskdef/napkin sources; in
# a schema-form tree the same declaration is the manifest's `sources:`
# section ({work_repo}/_lmer.yaml, issue #370), which outranks the legacy
# file per source key. Reading either needs PyYAML — the one sanctioned
# non-stdlib import in this module (see the docstring contract above) — and
# the manifest additionally needs the lmer-schema core, imported lazily and
# guarded like the placement code's. The import seam below keeps the
# entrypoint runnable stdlib-only when neither file exists, while a
# present-but-unreadable declaration refuses start instead of being silently
# ignored. Resolution (_resolve_declared_sources and helpers, further down)
# runs in main() between the work-repo clone and clone_aux_repos, where the
# declaration files are guaranteed present and fresh. The section's constants
# (SOURCES_CONFIG_NAME, PLEXUS_MANIFEST_NAME, _TASKDEF_REF_ENV, _SOURCE_DESTS,
# ORIGIN_*) live in the top-of-file constants block, per house style.


def _import_yaml():
    """Import PyYAML lazily, reporting unavailability instead of raising.

    Returns the ``yaml`` module, or None when it is not importable. Guarded
    so merely loading this module (and every session without a
    ``sources.yaml``) stays stdlib-only — the Containerfile guarantees
    PyYAML for the invoking interpreter, but this script must also survive
    interpreters that lack it (host-side test runs, older images).
    """
    try:
        # deferred: optional dependency — yaml may be absent from the container interpreter
        import yaml  # type: ignore[import-not-found]
    except ImportError:
        return None
    return yaml


def _declaration_files_present(work_repo_path: Path) -> "tuple[bool, bool]":
    """Which declaration files the work repo carries: ``(manifest, legacy)``.

    Two stdlib stats and nothing else — this is the question that decides
    whether the resolution seam does any work at all, and a tree with neither
    file must stay on the stdlib-only path. The manifest probe is the one
    ``_resolve_work_repo_placement`` and the core itself use (``is_symlink()``
    first, so a dangling manifest symlink still reads as present); the legacy
    probe is the pre-#370 ``exists()``.
    """
    root = Path(work_repo_path)
    manifest = root / PLEXUS_MANIFEST_NAME
    return (manifest.is_symlink() or manifest.exists()), (root / SOURCES_CONFIG_NAME).exists()


def _declaration_present_clause(work_repo_path: Path, manifest_present: bool, legacy_present: bool) -> str:
    """``"<file> is present"`` / ``"<manifest> and <legacy> are present"`` —
    the subject of a refuse-start message, naming exactly the declaration
    file(s) found."""
    root = Path(work_repo_path)
    files = []
    if manifest_present:
        files.append(str(root / PLEXUS_MANIFEST_NAME))
    if legacy_present:
        files.append(str(root / SOURCES_CONFIG_NAME))
    return f"{' and '.join(files)} {'is' if len(files) == 1 else 'are'} present"


def _without_declarations_hint(manifest_present: bool) -> str:
    """The "run without declarations" remediation: which file to edit."""
    if manifest_present:
        return (
            f"remove the `sources:` section from {PLEXUS_MANIFEST_NAME} (and "
            f"{SOURCES_CONFIG_NAME}, if present) to run without declarations"
        )
    return f"remove {SOURCES_CONFIG_NAME} from the work repo to run without declarations"


def _refuse_start_if_sources_unreadable(work_repo_path: Path) -> int:
    """Refuse start when a declaration file exists but PyYAML doesn't.

    A present declaration that cannot be read must never be silently
    ignored — running without the declared canonical sources is exactly the
    failure class the declaration exists to kill. Both files need PyYAML:
    the legacy ``sources.yaml`` is parsed by the standalone loader and the
    manifest's ``sources:`` tier (issue #370) by ``lmer_schema.manifest``,
    which imports PyYAML at module scope — so this guard runs FIRST and a
    missing PyYAML is blamed on PyYAML, never reported as a missing core.
    Returns 0 when startup may proceed (no declaration file, or PyYAML
    importable) and 2 (the refuse-start exit code, matching existing CLI
    refusals) after printing a credential-scrubbed error otherwise. Called
    by the resolution step after the work-repo clone, before
    ``clone_aux_repos``.
    """
    manifest_present, legacy_present = _declaration_files_present(work_repo_path)
    if not (manifest_present or legacy_present):
        # No declaration — silent legacy mode, stdlib-only path untouched.
        return 0
    if _import_yaml() is not None:
        return 0
    # Removing the legacy file is a way out only while it is the sole
    # declaration: a manifest needs PyYAML to be read at all.
    hint = f" (Or {_without_declarations_hint(False)}.)" if not manifest_present else ""
    print(
        _scrub_credentials(
            f"❌ {_declaration_present_clause(work_repo_path, manifest_present, legacy_present)} "
            f"but PyYAML is not importable in the container interpreter — refusing to start "
            f"rather than silently ignoring the declared sources. Rebuild the image with a lmer "
            f"version that guarantees PyYAML: lmer build.{hint}"
        ),
        file=sys.stderr,
    )
    return 2


def _read_manifest_sources_tier(work_repo_path: Path) -> "tuple[int, object | None]":
    """Read the manifest for its ``sources:`` tier (issue #370).

    Returns ``(0, None)`` when the work repo carries no ``_lmer.yaml`` —
    decided by the stdlib probe alone, so a legacy tree never imports the
    core — ``(0, manifest)`` with the parsed ``lmer_schema.manifest.Manifest``
    when it does, and ``(2, None)`` after printing a credential-scrubbed
    refusal when the manifest is present but cannot be read: the core is not
    importable (PyYAML is ruled out first by
    ``_refuse_start_if_sources_unreadable``, so the blame here is the
    core's), or ``load_manifest`` raises ``ManifestError`` (unparseable, a
    ``schema:`` bool or an int this lmer does not understand, …). A present
    manifest is never demoted to the legacy file beside it (D20) — the rule
    the placement code applies, and the loader applies to a present
    ``sources.yaml``. The core is the ONE manifest parser: nothing here
    opens the file, and ``Manifest.warnings`` (the validator's findings)
    are never printed.
    """
    root = Path(work_repo_path)
    manifest_path = root / PLEXUS_MANIFEST_NAME
    if not (manifest_path.is_symlink() or manifest_path.exists()):
        return 0, None
    try:
        # deferred: optional dependency — only a present manifest needs the core, which this standalone script may lack
        from lmer_schema.manifest import ManifestError, load_manifest
    except ImportError as exc:
        print(
            _scrub_credentials(
                f"❌ {manifest_path} is present but the lmer-schema core API "
                f"(lmer_schema.manifest) is not importable in the container "
                f"interpreter ({exc}) — refusing to start rather than silently "
                f"ignoring its `sources:` declarations. Rebuild the image with a "
                f"lmer version that ships the core: lmer build."
            ),
            file=sys.stderr,
        )
        return 2, None
    try:
        manifest = load_manifest(root)
    except ManifestError as exc:
        # A YAML error can quote the offending line, so scrub it like a
        # SourcesConfigError. The core's message carries the specific fix
        # (upgrade lmer for a newer `schema:`, repair the file otherwise).
        print(
            f"❌ {_scrub_credentials(str(exc))} — refusing to start: a present "
            f"{PLEXUS_MANIFEST_NAME} this lmer cannot read is never treated as a "
            f"legacy tree.",
            file=sys.stderr,
        )
        return 2, None
    if manifest is None:  # removed between the stat and the read
        return 0, None
    return 0, manifest


def _load_sources_module():
    """Load the sibling ``sources.py`` standalone (never via lmer_cli).

    The loader recipe from the sources.py module docstring: a
    spec_from_file_location import under the namespaced name
    ``lmer_container_sources`` — indifferent to PYTHONSAFEPATH, immune to a
    stray ``sources.py`` in the cwd, and never touching ``sys.path``. Only
    called once a sources.yaml is known to exist, so sessions without one
    stay on the stdlib-only path.
    """
    name = "lmer_container_sources"
    if name in sys.modules:
        return sys.modules[name]
    path = Path(__file__).resolve().parent / "sources.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


def _prompt_source_choice(
    name, field, declared_value, env_value, env_var, input_fn=input, *,
    declared_in=SOURCES_CONFIG_NAME,
) -> str:
    """Mismatch-row prompt (spec §2 row 3): ask once which value wins.

    Returns ``"declared"``, ``"env"``, or ``PROMPT_ABORTED`` when stdin
    reaches EOF before an answer (review finding). Interactivity is decided
    by ``sys.stdin.isatty()`` while the host allocates ``-it`` from its OWN
    stdin, so a session can be classified interactive and still hit EOF —
    detached container, closed pty, a wrapper closing stdin. That must take
    the same refuse-start path as the headless row rather than escaping as
    a traceback: an unanswered mismatch has no safe default.

    Callers must pass *declared_value* and *env_value* already
    credential-scrubbed — everything this function prints is
    operator-visible. Kept separate from the matrix so a fake-TTY unit test
    can drive it via *input_fn* (and so the matrix stays pure-ish).
    *declared_in* names the file the declaration came from (issue #370: a
    manifest-tier row prints ``_lmer.yaml``; the default is the legacy
    spelling, byte for byte).
    """
    print(
        f"⚠️  source {name}: {field} mismatch —\n"
        f"     {declared_in} declares: {declared_value}\n"
        f"     {env_var} is set to:   {env_value}",
        file=sys.stderr,
    )
    while True:
        try:
            raw = input_fn(f"Use [d]eclared or [e]nv value for {name} {field}? ")
        except EOFError:
            return PROMPT_ABORTED
        answer = (raw or "").strip().lower()
        if answer in ("d", "declared"):
            return "declared"
        if answer in ("e", "env"):
            return "env"
        print("Please answer 'd' (declared) or 'e' (env).", file=sys.stderr)


def _prompt_continue_legacy(name, input_fn=input) -> bool:
    """Declared-clone-failure prompt (spec N3): continue in legacy mode
    (reverting that source's propagation mutations) or abort. Defaults to
    abort — silently running without the canonical source is the failure
    class sources.yaml exists to kill. EOF on stdin (an interactive-classified
    session whose stdin is closed — review finding) is the unanswered case,
    which the documented default already covers: abort."""
    while True:
        try:
            raw = input_fn(f"Continue in legacy mode without the {name} source? [y/N] ")
        except EOFError:
            return False
        answer = (raw or "").strip().lower()
        if answer in ("y", "yes"):
            return True
        if answer in ("", "n", "no"):
            return False
        print("Please answer 'y' or 'n'.", file=sys.stderr)


def _legacy_env_state(name, env) -> dict:
    """Env state for *name*'s legacy (undeclared, no env var) mode.

    Continue-legacy after a declared-source clone failure must leave the
    session exactly as if the source had never been configured (spec N3):
    no dangling ``LMER_NAPKIN_PATH=/napkin`` with no clone behind it, no
    ``/taskdef`` search-path entry, and no repo env var for clone_aux_repos
    to retry (and warn-and-continue) with. ``None`` means "unset". Computed
    from the pre-resolution env snapshot.
    """
    if name == "taskdef":
        paths = [p for p in (env.get("LMER_TASKDEF_PATHS") or "").split(":") if p and p != "/taskdef"]
        return {
            "LMER_TASKDEF_REPO": None,
            _TASKDEF_REF_ENV: None,
            "LMER_TASKDEF_PATHS": ":".join(paths) if paths else None,
        }
    work_repo_path = env.get("LMER_WORK_REPO_PATH", "/work")
    return {
        "LMER_NAPKIN_REPO": None,
        "LMER_NAPKIN_PATH": f"{work_repo_path}/napkin",
    }


def _resolve_sources_matrix(config, env, isatty, work_repo_url, sources_mod, input_fn=input) -> dict:
    """Resolve declared vs env sources — the five-row matrix (spec §2).

    Per source (taskdef, napkin), per field (repo; ref for taskdef only):
    declared-only wins; normalized-equal → env wins silently (it is the
    credentialed form); mismatch → prompt on a TTY / refuse-start headless;
    env-only → one-line note; neither → silent legacy, zero output.

    Pure-ish and directly testable: reads only its inputs (*config* from
    load_sources, *env* mapping snapshot, *isatty*, *work_repo_url*) and, on
    mismatch rows with a TTY, drives the prompt layer through *input_fn*.
    Performs no env mutation, no filesystem I/O, and no cloning — main()
    applies the returned plan via _apply_sources_resolution.

    Declaration tiers (issue #370): ``config["tiers"]`` rides on the loader's
    result only when the manifest tier was consulted. Without it every label
    below is today's legacy spelling, byte for byte; with it every declared
    row names its tier — the origin through the loader's one label helper
    (``declared (manifest)`` / ``declared (sources.yaml)``), the file by name
    in the prompt, the error, the ref note and the clone remediation — and
    an undeclared row's note names both files that were searched. The env
    updates are the same at either tier.

    Returns a dict:
    - ``exit_code``: 0 (proceed) or 2 (headless mismatch — refuse start
      before any aux clone)
    - ``errors``: refuse-start lines (credential-scrubbed)
    - ``notes``: informational lines (env-only notes)
    - ``banners``: one greppable ``source <name>: <url> (<origin>)`` line
      per resolved source (never for unset-fallback)
    - ``origins``: {source: origin} for every source
    - ``env_updates``: {var: value} propagation mutations (spec N1) —
      resolved repo/ref vars, the ``/taskdef`` LMER_TASKDEF_PATHS append,
      the ``LMER_NAPKIN_PATH`` separate-mode recompute
    - ``clones``: declared-source resolutions (origins declared, env-match,
      env-override) main() must clone LOUDLY
      (spec N3), each carrying the scrubbed URL for messages, the
      derivation mode (either anonymous mode drives the anonymous hint,
      each with its own reason), the file the declaration came from
      (``declared_in``, named by the clone-failure remediation), and
      the ``legacy_env`` state continue-legacy reverts to.
    """
    result = {
        "exit_code": 0,
        "errors": [],
        "notes": [],
        "banners": [],
        "origins": {},
        "env_updates": {},
        "clones": [],
    }
    scrub = sources_mod.scrub_credentials
    declared_sources = (config or {}).get("sources") or {}
    # Declaration tiers (issue #370): the loader attaches `tiers` only when
    # the manifest tier was consulted. Without it every label below is the
    # legacy spelling, byte for byte; with it an undeclared row's note names
    # both files that were searched, and a declared row names its own tier
    # (resolved per row below).
    tiers = (config or {}).get("tiers")
    searched = (
        f"{PLEXUS_MANIFEST_NAME} or {SOURCES_CONFIG_NAME}"
        if tiers is not None
        else SOURCES_CONFIG_NAME
    )
    for name, env_var in sources_mod.SOURCE_ENV_OVERRIDES.items():
        declared = declared_sources.get(name)
        env_repo = (env.get(env_var) or "").strip() or None
        if declared is None:
            if env_repo:
                # Row 4: env-only — use the env value, one-line note that no
                # declaration exists (plus the greppable banner).
                result["origins"][name] = ORIGIN_ENV_ONLY
                result["notes"].append(
                    f"ℹ️  source {name}: no declaration in {searched} — "
                    f"using {env_var} (env-only)"
                )
                result["banners"].append(
                    f"source {name}: {scrub(env_repo)} ({ORIGIN_ENV_ONLY})"
                )
            else:
                # Row 5: silent legacy — literally zero output.
                result["origins"][name] = ORIGIN_UNSET_FALLBACK
            continue

        declared_repo = declared["repo"]
        # The file this row's declaration came from and the origin its banner
        # prints: the legacy spelling without a manifest; otherwise the tier,
        # through the loader's ONE label helper (never spelled by hand).
        if tiers is None:
            declared_in, declared_origin = SOURCES_CONFIG_NAME, ORIGIN_DECLARED
        else:
            declared_in = _declaration_file(tiers[name], sources_mod)
            declared_origin = sources_mod.declared_origin_label(tiers[name])
        conflicts = []  # (field, declared_value, env_value, env_var)

        # repo field, rows 1-3.
        repo_env_matched = False
        if env_repo is None:
            repo_choice = "declared"
        elif sources_mod.env_matches_declared(env_repo, declared_repo, work_repo_url):
            # Row 2: env wins silently — it is the credentialed form; the
            # declared side is clean, so using it would break auth. Not an
            # override: the banner origin is env-match, not env-override.
            repo_choice = "env"
            repo_env_matched = True
        else:
            conflicts.append(("repo", declared_repo, env_repo, env_var))
            repo_choice = None

        # ref field (taskdef only), same rows. Fields resolve independently:
        # a ref-only mismatch is still a mismatch.
        declared_ref = declared.get("ref") if name == "taskdef" else None
        env_ref = ((env.get(_TASKDEF_REF_ENV) or "").strip() or None) if name == "taskdef" else None
        ref_choice = None
        ref_note = None
        if declared_ref or env_ref:
            if env_ref is None:
                ref_choice = "declared"
            elif declared_ref is None:
                ref_choice = "env"
                ref_note = (
                    f"ℹ️  source taskdef: no ref declared in {declared_in} — "
                    f"using {_TASKDEF_REF_ENV} (env-only)"
                )
            elif declared_ref == env_ref:
                ref_choice = "env"
            else:
                conflicts.append(("ref", declared_ref, env_ref, _TASKDEF_REF_ENV))

        if conflicts:
            aborted = False
            answered: set = set()
            if isatty:
                # Row 3 interactive: prompt once per conflicting field.
                for field, declared_value, env_value, var in conflicts:
                    choice = _prompt_source_choice(
                        name, field, scrub(declared_value), scrub(env_value), var, input_fn,
                        declared_in=declared_in,
                    )
                    if choice == PROMPT_ABORTED:
                        # Stdin closed mid-prompt: stop asking and fall into
                        # the headless refusal below with the same errors.
                        aborted = True
                        break
                    answered.add(field)
                    if field == "repo":
                        repo_choice = choice
                    else:
                        ref_choice = choice
            if not isatty or aborted:
                # Row 3 headless (and the EOF-aborted interactive case):
                # refuse start (exit 2) before any aux clone, naming both
                # values (scrubbed) and the fix. Keep scanning so every
                # conflict is reported in one pass.
                #
                # The per-field clause and the fix clause both depend on how
                # this was reached (review nit): after an EOF the operator IS
                # interactive, so "launch interactively to choose" is advice
                # they already took, and a field they answered before the EOF
                # was not the one that had no answer.
                for field, declared_value, env_value, var in conflicts:
                    if not aborted:
                        note = ""
                    elif field in answered:
                        note = (
                            " Your answer for this field was discarded: a later"
                            " prompt reached EOF on stdin, so the session"
                            " refuses rather than resolve half the conflict."
                        )
                    else:
                        note = (
                            " No answer was possible: stdin reached EOF during"
                            " the prompt."
                        )
                    fix = (
                        f" Fix: update {declared_in}, or change or unset"
                        f" {var} to match."
                        if aborted
                        else f" Fix: update {declared_in}, change or"
                        f" unset {var} to match, or launch interactively to"
                        " choose."
                    )
                    result["errors"].append(
                        f"source {name}: {field} mismatch — {declared_in} "
                        f"declares {scrub(declared_value)} but {var} is set to "
                        f"{scrub(env_value)}.{note}{fix}"
                    )
                result["exit_code"] = 2
                continue

        # Assemble the resolved source: propagation env updates (spec N1),
        # banner, and the loud clone entry (spec N3).
        derived_mode = None
        if repo_choice == "declared":
            clone_url, derived_mode = sources_mod.derive_clone_url(declared_repo, work_repo_url)
            origin = declared_origin
            result["env_updates"][env_var] = clone_url
            if name == "taskdef":
                # The host appends /taskdef to LMER_TASKDEF_PATHS only when
                # the env var was set at launch (cli.py) — declared-only
                # resolution replays that append here.
                paths = [p for p in (env.get("LMER_TASKDEF_PATHS") or "").split(":") if p]
                if "/taskdef" not in paths:
                    result["env_updates"]["LMER_TASKDEF_PATHS"] = ":".join(paths + ["/taskdef"])
            else:
                # Separate-mode recompute so setup_napkin_and_links links
                # ~/napkin to /napkin rather than the work-repo subdir.
                result["env_updates"]["LMER_NAPKIN_PATH"] = "/napkin"
        else:
            clone_url = env_repo
            origin = ORIGIN_ENV_MATCH if repo_env_matched else ORIGIN_ENV_OVERRIDE
        resolved_ref = None
        if ref_choice == "declared":
            resolved_ref = declared_ref
            result["env_updates"][_TASKDEF_REF_ENV] = declared_ref
        elif ref_choice == "env":
            resolved_ref = env_ref
            if ref_note:
                result["notes"].append(ref_note)
        result["origins"][name] = origin
        result["banners"].append(f"source {name}: {scrub(clone_url)} ({origin})")
        result["clones"].append(
            {
                "name": name,
                "dest": _SOURCE_DESTS[name],
                "url": clone_url,
                "scrubbed_url": scrub(clone_url),
                "ref": resolved_ref,
                "derived_mode": derived_mode,
                "env_var": env_var,
                "declared_in": declared_in,
                "legacy_env": _legacy_env_state(name, env),
            }
        )
    return result


def _apply_sources_resolution(result, env, sources_mod, isatty, input_fn=input) -> int:
    """Apply a _resolve_sources_matrix plan: propagate env, print banners,
    clone declared sources LOUDLY.

    Env propagation happens BEFORE the clones so downstream setup
    (clone_aux_repos re-reads the vars; setup_napkin_and_links sees /napkin)
    behaves exactly as if the host had set them (spec N1). A declared-source
    clone failure is never the aux-clone warn-and-continue (spec N3):
    interactive sessions get a continue-in-legacy / abort prompt — continue
    REVERTS that source's propagation mutations so nothing downstream points
    at a clone that does not exist — and headless sessions refuse start
    (exit 2) with remediation. Returns 0 to proceed, 2 to refuse.
    """
    for line in result["notes"]:
        print(line, file=sys.stderr)
    for var, value in result["env_updates"].items():
        env[var] = (
            _scrub_credentials(value)
            if var in {"LMER_NAPKIN_REPO", "LMER_TASKDEF_REPO"}
            else value
        )
    for line in result["banners"]:
        print(line, file=sys.stderr)
    for clone in result["clones"]:
        try:
            ensure_clone(
                Path(clone["dest"]), clone["url"], None, clone["ref"],
                manage_existing=True,
            )
        except Exception as e:
            name = clone["name"]
            detail = sources_mod.scrub_credentials(str(e))
            if clone["derived_mode"] == sources_mod.DERIVED_ANONYMOUS:
                anon_hint = (
                    " The work-repo URL carries no credential, so the clone "
                    "was attempted anonymously."
                )
            elif clone["derived_mode"] == sources_mod.DERIVED_ANONYMOUS_OTHER_PORT:
                # Distinct reason: the work repo DOES have a credential, and
                # it was deliberately withheld. Saying "carries no credential"
                # here would send the operator to look at the wrong thing.
                anon_hint = (
                    " The declared URL names a different port than the "
                    "work-repo URL, so the work-repo credential was withheld "
                    "and the clone was attempted anonymously."
                )
            else:
                anon_hint = ""
            remediation = (
                f"verify {clone['scrubbed_url']} exists and the work-repo "
                f"credential can read it, set {clone['env_var']} to an "
                f"accessible URL, or remove the {name} declaration from "
                f"{clone['declared_in']}."
            )
            if not isatty:
                print(
                    f"❌ declared source {name} clone failed: {detail}.{anon_hint} "
                    f"Refusing to start without the declared canonical source — "
                    f"{remediation}",
                    file=sys.stderr,
                )
                return 2
            print(
                f"⚠️  declared source {name} clone failed: {detail}.{anon_hint}",
                file=sys.stderr,
            )
            if _prompt_continue_legacy(name, input_fn):
                for var, value in clone["legacy_env"].items():
                    if value is None:
                        env.pop(var, None)
                    else:
                        env[var] = value
                print(
                    f"⚠️  continuing in legacy mode for {name}: declared source "
                    f"NOT available; its propagation was reverted",
                    file=sys.stderr,
                )
                continue
            print(
                f"❌ aborting: declared source {name} unavailable — {remediation}",
                file=sys.stderr,
            )
            return 2
    return 0


def _declaration_file(tier, sources_mod) -> str:
    """The file a declared row came from, by tier (issue #370): the manifest
    tier is ``_lmer.yaml``, the legacy tier ``sources.yaml``. What the
    mismatch prompt and error, the ref note and the declared-clone
    remediation name once a manifest is in play."""
    return PLEXUS_MANIFEST_NAME if tier == sources_mod.TIER_MANIFEST else SOURCES_CONFIG_NAME


def _resolve_declared_sources(work_repo_path, work_repo_url, env=None, isatty=None, input_fn=input) -> int:
    """Container-side canonical source resolution (spec §2) — the seam
    main() calls between the work-repo clone and clone_aux_repos.

    Neither ``sources.yaml`` nor ``_lmer.yaml`` present → silent legacy
    mode: return 0 with literally zero output and no imports beyond stdlib
    (two stats). Either present → the PyYAML guard; then the manifest tier
    through the core's one parser (issue #370 — a legacy tree never reaches
    that import); then the standalone sources module (never via lmer_cli),
    whose ``load_sources`` validates both tiers and merges them (env >
    manifest > legacy); then the matrix, propagation and the loud declared
    clones. Returns 0 to proceed or 2 to refuse start (before any aux
    clone): PyYAML or the core missing while a manifest is present, a
    ``ManifestError``, a ``SourcesConfigError`` from either tier, a headless
    mismatch, a failed declared clone. The loader's warnings — including the
    stale-legacy WARN for a key both files declare — are printed; the
    manifest's own (``Manifest.warnings``) are the validator's and are not.
    A manifest that declares nothing, with no legacy file, is silent legacy
    mode too. *env*/*isatty*/*input_fn* default to the real process
    environment, ``sys.stdin.isatty()`` (the headless predicate), and
    ``input`` — injectable for tests.
    """
    work_repo_path = Path(work_repo_path)
    manifest_present, legacy_present = _declaration_files_present(work_repo_path)
    if not (manifest_present or legacy_present):
        # Silent legacy mode: the matrix never engages (spec G5).
        return 0
    rc = _refuse_start_if_sources_unreadable(work_repo_path)
    if rc:
        return rc
    rc, manifest = _read_manifest_sources_tier(work_repo_path)
    if rc:
        return rc
    sources_path = work_repo_path / SOURCES_CONFIG_NAME
    try:
        sources_mod = _load_sources_module()
    except Exception as e:
        # Same failure class as the PyYAML guard above — a present
        # declaration we cannot read — so it takes the same refuse-start
        # path instead of a raw traceback after the work-repo clone
        # (review finding). The realistic trigger is a dev session
        # live-mounting a partial src/ tree over the baked image.
        print(
            _scrub_credentials(
                f"❌ {_declaration_present_clause(work_repo_path, manifest_present, legacy_present)} "
                f"but the resolver "
                f"({Path(__file__).resolve().parent / 'sources.py'}) could not "
                f"be loaded: {type(e).__name__}: {e}. Refusing to start rather "
                f"than silently ignoring the declared sources. Rebuild or "
                f"un-mount a partial source checkout (see LMER_SOURCE_COMMIT in "
                f"bin/doctor), or {_without_declarations_hint(manifest_present)}."
            ),
            file=sys.stderr,
        )
        return 2
    if env is None:
        env = os.environ
    if isatty is None:
        isatty = sys.stdin.isatty()
    try:
        if manifest is not None:
            # The manifest tier: the raw `sources:` section the core already
            # parsed, plus the path to name in messages — the loader never
            # opens the manifest itself (one parser).
            config, warnings = sources_mod.load_sources(
                sources_path, work_repo_url,
                manifest_sources=manifest.sources, manifest_path=manifest.path,
            )
        else:
            config, warnings = sources_mod.load_sources(sources_path, work_repo_url)
    except sources_mod.SourcesConfigError as e:
        print(f"❌ {sources_mod.scrub_credentials(str(e))}", file=sys.stderr)
        return 2
    for warning in warnings:
        print(f"⚠️  {sources_mod.scrub_credentials(warning)}", file=sys.stderr)
    if config is None:
        # Neither tier declares anything (a manifest without `sources:`, no
        # legacy file): the loader's silent legacy mode — the matrix never
        # engages, exactly as for a tree with no declaration file at all.
        return 0
    result = _resolve_sources_matrix(
        config, env, isatty, work_repo_url, sources_mod, input_fn=input_fn
    )
    if result["exit_code"]:
        for line in result["errors"]:
            print(f"❌ {line}", file=sys.stderr)
        return result["exit_code"]
    return _apply_sources_resolution(result, env, sources_mod, isatty, input_fn=input_fn)


def _git_lfs_available() -> bool:
    """True when the ``git-lfs`` binary is on PATH."""
    return shutil.which("git-lfs") is not None


# One warning per process: the bypass is otherwise silent, and an agent whose
# LFS-tracked files checked out as pointer text would see confusing test
# failures with nothing naming the cause.
_lfs_bypass_warned = False


def _warn_lfs_bypass() -> None:
    global _lfs_bypass_warned
    if _lfs_bypass_warned:
        return
    _lfs_bypass_warned = True
    print(
        "⚠️  git-lfs not installed — LFS-tracked files (if the repo has any) "
        "are checked out as pointer files",
        file=sys.stderr,
    )


def _lfs_safe_git(*args: str) -> list[str]:
    """A ``git`` invocation carrying the LFS-skip ``-c`` flags when git-lfs is
    unavailable (a plain ``["git", *args]`` when it is present).

    The ``-c`` flags are process-scoped, so this is safe for git operations on
    bind-mounted checkouts (service mode / ``--checkout``) where repo-local
    persistence must never be written — nothing leaks into the user's repo.
    """
    cmd = ["git"]
    if not _git_lfs_available():
        _warn_lfs_bypass()
        cmd += _LFS_SKIP_FLAGS
    cmd += list(args)
    return cmd


def _clone_cmd(
    repo_url: str,
    workspace: Path,
    extra_flags: "list[str] | None" = None,
    credential: "_SessionGitCredential | None" = None,
) -> list[str]:
    """Build the ``git clone`` command.

    When git-lfs is unavailable, insert :data:`_LFS_SKIP_FLAGS` before the
    ``clone`` subcommand so LFS-tracked repos degrade to pointer files rather
    than failing the checkout. When git-lfs is present the clone is plain, so
    LFS content is fetched normally. *extra_flags* (e.g. the clone-cache
    ``--reference``/``--dissociate`` pair) are placed after ``clone`` and
    before the positional URL/destination.
    """
    ext_allow = _EXT_ALLOW if repo_url == LOCAL_WORK_BRIDGE_URL else ()
    return _lfs_safe_git(
        *_credential_git_args(credential),
        "clone", *ext_allow, *(extra_flags or []), repo_url, str(workspace),
    )


# --- Persistent clone cache (issue #112) ------------------------------------
# The host CLI bind-mounts, **read-only** and one per mirror, the bare
# mirrors this launch's own repos have in its persistent cache directory
# (default ~/.lmer/clone-cache, see LMER_CLONE_CACHE / LMER_CLONE_CACHE_DIR
# in docs/LMER-CLI.md) — under the container path carried in
# LMER_CLONE_CACHE_PATH, at the same relative position this script's
# _mirror_path computes, so the lookup below is indifferent to whether the
# host mounted the mirrors individually (issue #135) or the whole cache root
# (before it). All mirror maintenance is host-side
# (lmer_cli/clone_cache.py, forked detached at launch); this script is a
# pure consumer: when a bare mirror (<host>/<project>.git) exists, working
# clones are made with ``--reference <mirror> --dissociate`` — origin stays
# the real remote (the branch/ref/MR-head fetch and push flows below are
# untouched) while objects come from the local mirror, and --dissociate
# repacks the clone so the workspace never depends on the cache afterwards.
# A stale mirror is never wrong (the clone still talks to origin), a
# missing one just means a direct clone, and any trouble at all — including
# a corrupt mirror — degrades fail-soft to the direct clone.


# Ports that carry no information in a mirror name — a URL naming one maps to
# the same mirror as a URL that omits it.
_DEFAULT_PORTS = {"https": 443, "http": 80, "ssh": 22, "git": 9418}


def is_remote_helper_url(url) -> bool:
    """Whether *url* is git's ``<transport>::<address>`` form (a local work
    repo's ext:: bridge, #726): no host, and no forge behind it. Every
    host-deriving reader checks this first, since scp parsing would read
    ``<transport>`` as the host."""
    return isinstance(url, str) and bool(_REMOTE_HELPER_URL.match(url.strip()))


def _mirror_path(cache_root: Path, repo_url: str) -> "Path | None":
    """Map a clone URL to its mirror path ``<cache_root>/<host>/<project>.git``.

    Handles https(-with-credentials) URLs and scp-like SSH forms
    (``git@host:group/project.git``). Returns None for URLs the cache doesn't
    handle (local paths, unparseable forms) so the caller degrades to a
    direct clone.

    A **non-default** port joins the host namespace (``host_8443``): two
    servers can share a hostname on different ports, and collapsing them into
    one mirror would cross-wire their stamps and let a clone borrow objects
    from the wrong server (review on !154). Default ports stay unsuffixed, so
    mirrors built before this distinction keep being found.
    """
    host = None
    path = ""
    if is_remote_helper_url(repo_url):
        return None
    if "://" in repo_url:
        try:
            parsed = urlparse(repo_url)
            port = parsed.port  # raises ValueError on a malformed port
        except Exception:
            return None
        host = parsed.hostname
        if host and port and port != _DEFAULT_PORTS.get((parsed.scheme or "").lower()):
            host = f"{host}_{port}"
        path = (parsed.path or "").strip("/")
    else:
        # scp-like SSH form: [user@]host:group/project(.git)
        m = re.match(r"^(?:[^@/:]+@)?([^:/@]+):(.+)$", repo_url)
        if m:
            host = m.group(1)
            path = m.group(2).strip("/")
    if not host or not path:
        return None
    path = re.sub(r"\.git$", "", path)
    parts = [p for p in path.split("/") if p]
    # A hostile path component must never escape the cache root.
    if not parts or any(p in (".", "..") for p in parts):
        return None
    return cache_root.joinpath(host.lower(), *parts[:-1], parts[-1] + ".git")


def _cache_reference_flags(repo_url: str) -> list[str]:
    """The ``--reference <mirror> --dissociate`` flags for *repo_url* — or
    ``[]`` when the cache is disabled (no LMER_CLONE_CACHE_PATH), doesn't
    apply to this URL, or holds no mirror for it yet.

    A pure read: the mount is read-only and all mirror maintenance is
    host-side, so this never creates, fetches, or locks anything. A mirror
    that turns out to be unusable is caught by the retry-direct fallback in
    :func:`_clone_with_cache`; a surprising fs error here just degrades to
    the direct clone (fail-soft)."""
    cache_root = os.environ.get("LMER_CLONE_CACHE_PATH")
    if not cache_root or not repo_url:
        return []
    try:
        mirror = _mirror_path(Path(cache_root), repo_url)
        if mirror is None or not (mirror / "HEAD").exists():
            return []
    except Exception as e:
        print(
            f"⚠️  clone cache unavailable (cloning directly): "
            f"{_scrub_credentials(str(e))}",
            file=sys.stderr,
        )
        return []
    return ["--reference", str(mirror), "--dissociate"]


def _clone_with_cache(
    repo_url: str, dest: Path, *, persist_helper: bool = True
) -> "_SessionGitCredential | None":
    """Clone *repo_url* into *dest*, borrowing objects from the cache mirror
    when one is available.

    A failed cache-referenced clone (e.g. a mirror corruption the fetch
    didn't surface) is retried as a plain direct clone, so the cache can
    never break a session — only the direct clone's failure propagates.
    """
    clean_url, credential = _write_session_git_credential(repo_url)
    flags = _cache_reference_flags(clean_url)
    if flags:
        try:
            check_call(_clone_cmd(clean_url, dest, flags, credential))
        except subprocess.CalledProcessError as e:
            print(
                f"⚠️  cache-referenced clone failed (retrying directly): "
                f"{_scrub_credentials(str(e))}",
                file=sys.stderr,
            )
            # git may leave a partial dest behind; clear it for the retry.
            shutil.rmtree(dest, ignore_errors=True)
            dest.mkdir(parents=True, exist_ok=True)
            check_call(_clone_cmd(clean_url, dest, credential=credential))
    else:
        check_call(_clone_cmd(clean_url, dest, credential=credential))
    if persist_helper:
        _persist_git_credential_helper(dest, credential)
    return credential


def _persist_lfs_skip_config(repo_dir: Path) -> None:
    """Persist the LFS-skip settings into *repo_dir*'s local git config.

    The failing ``filter.lfs.*`` config comes from the host ``~/.gitconfig``
    mounted into the container (``git lfs install`` writes ``required = true``
    globally), so the ``-c`` flags on the clone only protect the clone's own
    implicit checkout. Every later operation that materializes LFS-tracked
    files — the branch/ref checkout in ensure_clone, the GitLab MR
    auto-checkout in main(), any in-session git use in the repo — would hit
    the same ``git-lfs: command not found`` abort. Repo-local config overrides
    the mounted global config and covers all of those.

    Only ever called on a repo this script itself just cloned inside the
    container. Secondary-MR repos beneath an operator-owned bind mount use
    process-scoped LFS settings instead, so no local config survives there.
    Best-effort:
    a config write failure warns rather than failing the clone — the repo may
    not touch LFS-tracked files at all.
    """
    if _git_lfs_available():
        return
    for key, value in _LFS_SKIP_CONFIG:
        try:
            check_call(["git", "-C", str(repo_dir), "config", key, value])
        except Exception as e:
            print(
                f"⚠️  Failed to persist {key} in {repo_dir}: {e}",
                file=sys.stderr,
            )


def _configure_managed_existing_clone(
    workspace: Path, repo_url: str, remote: str = "origin"
) -> "_SessionGitCredential | None":
    """Refresh authentication and the clean remote of a clone lmer owns."""
    clean_url, credential = _write_session_git_credential(repo_url)
    current = subprocess.run(
        ["git", "-C", str(workspace), "remote", "get-url", remote],
        capture_output=True,
        text=True,
    )
    current_url = ""
    if current.returncode == 0:
        current_url = _scrub_credentials(current.stdout.strip())
    if current_url and current_url != clean_url:
        _clear_lmer_git_credential_helper(
            workspace, current_url
        )
    _clear_lmer_git_credential_helper(
        workspace, clean_url, preserve_live=credential is None
    )
    _persist_git_credential_helper(workspace, credential)
    try:
        check_call([
            "git", "-C", str(workspace), "remote", "set-url", remote,
            clean_url,
        ])
    except Exception as exc:
        print(
            f"⚠️  Failed to clean existing {remote} URL in {workspace}: "
            f"{_scrub_credentials(str(exc))}",
            file=sys.stderr,
        )
        raise
    if clean_url == LOCAL_WORK_BRIDGE_URL:
        # A checkout cloned while the work repo was hosted lacks the allow that
        # _clone_cmd gives a fresh clone of the bridge.
        check_call(["git", "-C", str(workspace), "config", "protocol.ext.allow", "always"])
    return credential


def local_work_socket_problem(
    work_repo_url: str, socket_dir: Path = Path(LOCAL_WORK_SOCKET_DIR)
) -> str | None:
    """Why this session cannot reach the platform's git socket, or None."""
    if work_repo_url != LOCAL_WORK_BRIDGE_URL:
        return None
    path = socket_dir / LOCAL_WORK_SOCKET_NAME
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(5)
    try:
        probe.connect(str(path))
    except OSError as exc:
        return (
            f"the platform is not serving the local work repo ({path}: {exc}); "
            "start `lmer platform run` on the host and launch again"
        )
    finally:
        probe.close()
    return None


def ensure_clone(
    workspace: Path,
    repo_url: str,
    branch: Optional[str],
    ref: Optional[str],
    *,
    manage_existing: bool = False,
) -> "_SessionGitCredential | None":
    """
    Clone repository into workspace if not already present.

    If workspace already contains a git repository, skip cloning. Existing
    repositories are treated as operator-owned by default and are never given
    repo-local config or a rewritten remote. Callers that point exclusively at
    lmer-created clone locations opt into migration with ``manage_existing``.
    Otherwise, clone the repo and checkout the specified branch or ref.

    Args:
        workspace: Path to workspace directory
        repo_url: Git repository URL to clone
        branch: Optional branch name to checkout
        ref: Optional git ref (tag/commit) to checkout
        manage_existing: Refresh the helper and clean remote only when the
            existing clone is known to have been created and owned by lmer.

    Raises:
        subprocess.CalledProcessError: If git commands fail
    """
    workspace.mkdir(parents=True, exist_ok=True)
    if (workspace / ".git").exists():
        if manage_existing:
            return _configure_managed_existing_clone(workspace, repo_url)
        return None

    credential = _clone_with_cache(repo_url, workspace)
    _persist_lfs_skip_config(workspace)

    # Configure safe.directory to avoid ownership complaints
    try:
        check_call(["git", "config", "--global", "--add", "safe.directory", str(workspace)])
    except Exception:
        pass

    if ref:
        check_call(["git", "-C", str(workspace), "fetch", "--all", "--tags"])
        check_call(["git", "-C", str(workspace), "checkout", "--detach", ref])
    elif branch:
        # try switch/checkout
        rc = run(["git", "-C", str(workspace), "switch", branch])
        if rc != 0:
            check_call(["git", "-C", str(workspace), "checkout", branch])
    return credential


_WORK_REPO_REF_ENV = "LMER_WORK_REPO_REF"


def _checkout_work_repo_branch(
    workspace: Path,
    branch: str,
    *,
    remote: str = "origin",
    credential: "_SessionGitCredential | None" = None,
) -> int:
    """Check the work-repo clone out at *branch*, tracking its remote branch.

    Branch-only by design (issue #613): ``work commit`` publishes to the
    current branch's upstream, and a tag or commit SHA would leave a detached
    HEAD with none, so the first write would fail closed. A ref that is not a
    branch on the remote is refused here — at startup, before the manifest is
    read — rather than at the first write.

    Applies to an existing clone as well as a fresh one: a service-mode
    re-entry must not silently stay on the default branch, and must read the
    branch's *current* manifest. An existing local branch of that name is
    fast-forwarded to the fetched tip (a non-fast-forward is refused rather
    than reset, so local commits are never discarded) and its upstream is
    repointed to ``{remote}/{branch}`` if it points anywhere else — otherwise
    ``work commit`` would publish somewhere other than the branch.

    Returns 0 on success, 2 for the not-a-branch refusal, else the git exit
    code.
    """

    def git(*args: str) -> list[str]:
        return _lfs_safe_git(
            *_credential_git_args(credential), "-C", str(workspace), *args
        )

    def quiet(*args: str) -> int:
        """Run git with stdout discarded, keeping stderr for real failures."""
        return subprocess.run(
            git(*args), stdout=subprocess.DEVNULL
        ).returncode

    rc = run(git("fetch", remote))
    if rc != 0:
        print(
            f"❌ {_WORK_REPO_REF_ENV}: failed to fetch the work repo "
            f"(git exit {rc})",
            file=sys.stderr,
        )
        return rc
    remote_branch = f"refs/remotes/{remote}/{branch}"
    if quiet("rev-parse", "--verify", "--quiet", remote_branch) != 0:
        print(
            f"❌ {_WORK_REPO_REF_ENV}={branch!r} is not a branch on the work "
            "repo.\n"
            "   A tag or commit SHA cannot be used: work commit publishes to a "
            "branch's upstream, and a detached checkout has none.",
            file=sys.stderr,
        )
        return 2

    local_branch_exists = quiet(
        "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"
    ) == 0
    if local_branch_exists:
        rc = quiet("switch", branch)
    else:
        rc = quiet("switch", "--track", "-c", branch, f"{remote}/{branch}")
    if rc != 0:
        print(
            f"❌ {_WORK_REPO_REF_ENV}: failed to check out branch {branch!r} "
            f"in {workspace} (git exit {rc})",
            file=sys.stderr,
        )
        return rc

    upstream = subprocess.run(
        git("rev-parse", "--abbrev-ref", f"{branch}@{{upstream}}"),
        capture_output=True,
        text=True,
    )
    if upstream.returncode != 0 or upstream.stdout.strip() != f"{remote}/{branch}":
        rc = quiet("branch", f"--set-upstream-to={remote}/{branch}", branch)
        if rc != 0:
            print(
                f"❌ {_WORK_REPO_REF_ENV}: branch {branch!r} has no upstream "
                f"{remote}/{branch}; work commit cannot publish",
                file=sys.stderr,
            )
            return rc

    if local_branch_exists:
        # The re-entry case: the local branch can be behind the fetched tip.
        # Fast-forward only, so the branch's current manifest is what startup
        # reads, and a diverged branch is refused instead of reset.
        rc = quiet("merge", "--ff-only", f"{remote}/{branch}")
        if rc != 0:
            print(
                f"❌ {_WORK_REPO_REF_ENV}: local branch {branch!r} cannot be "
                f"fast-forwarded to {remote}/{branch} (it has diverged); "
                "refusing to reset it. Resolve the branch in the work repo "
                "checkout and retry.",
                file=sys.stderr,
            )
            return rc

    print(f"✅ Work repo checked out at branch {branch!r}", file=sys.stderr)
    return 0


def clone_aux_repos(
    napkin_repo_url: "str | None",
    taskdef_repo_url: "str | None",
    taskdef_ref: "str | None",
) -> None:
    """Clone the optional napkin/taskdef repos.

    The URLs carry host-resolved credential transport input. ``ensure_clone``
    moves any credential into a session file and gives Git only the clean URL.
    Clone failures are non-fatal — warn and continue, matching the secondary-MR
    clone behavior.

    Failure-signal design (sources.yaml seam, issue #105): the loud failure
    signal lives on the RESOLVING side, never here. A declared source is
    cloned by _apply_sources_resolution before this runs —
    headless failure refuses start (exit 2), interactive failure prompts
    continue-legacy/abort. By the time this function runs, a declared URL
    either has its clone in place (the clean second pass preserves its live
    session helper) or its repo env var was reverted to unset by
    continue-legacy (so there is nothing to retry or double-report). The
    warn-and-continue below therefore only ever fires for env-sourced
    (env-only, undeclared) or absent URLs, whose legacy best-effort
    contract is intentionally unchanged — which is why this function keeps
    returning None instead of growing a failure return value.
    """
    if napkin_repo_url:
        try:
            ensure_clone(
                Path("/napkin"), napkin_repo_url, None, None,
                manage_existing=True,
            )
        except Exception as e:
            print(f"⚠️  napkin clone failed (continuing): {_scrub_credentials(str(e))}", file=sys.stderr)
    if taskdef_repo_url:
        try:
            ensure_clone(
                Path("/taskdef"), taskdef_repo_url, None, taskdef_ref,
                manage_existing=True,
            )
        except Exception as e:
            print(f"⚠️  taskdef clone failed (continuing): {_scrub_credentials(str(e))}", file=sys.stderr)


def link_into_home(link: Path, target: Path) -> None:
    """Idempotently point *link* at *target* (unlink-if-exists, then symlink).

    Service mode can re-enter the entrypoint over a container's lifetime, so a
    stale link/file/dir at *link* is removed first rather than letting
    ``symlink_to`` raise ``FileExistsError``. Best-effort: failures warn.
    """
    try:
        if link.is_symlink() or link.exists():
            if link.is_symlink() or link.is_file():
                link.unlink()
            else:
                shutil.rmtree(link)
        link.symlink_to(target)
    except OSError as e:
        print(f"⚠️  Failed to link {link} -> {target}: {e}", file=sys.stderr)


def setup_napkin_and_links(
    work_repo_path: Path,
    napkin_path: Path,
    *,
    napkin_is_separate: bool,
    home: Path,
) -> None:
    """Ensure the napkin dir exists (subdir mode) and create stable home links.

    - Subdir mode (napkin under the work repo): ``mkdir -p`` the napkin dir so
      ``~/napkin`` is not a dangling link before the first write.
    - Always: idempotent ``~/work`` -> work repo and ``~/napkin`` -> napkin path.
    """
    if not napkin_is_separate:
        try:
            napkin_path.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            print(f"⚠️  Failed to create napkin dir {napkin_path}: {e}", file=sys.stderr)
    link_into_home(home / "work", work_repo_path)
    link_into_home(home / "napkin", napkin_path)


def find_runner(harness: str = "claude") -> str | None:
    """
    Locate the harness runner script in the container.

    Searches standard installation locations for ``<harness>-runner.sh``.

    Returns:
        Path to the runner script; for claude, falls back to the plain
        ``claude`` binary on PATH (legacy behavior). For other harnesses,
        ``None`` when the image has no runner script for them.
    """
    script = f"{harness}-runner.sh"
    # Prefer global install location inside container
    candidates = [
        f"/home/developer/.lmer/libexec/{script}",
        f"/Agents/global/libexec/{script}",
    ]
    if harness == "claude":
        # Legacy image-baked copy (Containerfile copies claude-runner.sh and
        # the helpers it sources to /home/developer). Non-claude runners
        # must not run from here: they source harness-common.sh relative to
        # their own directory, which only exists under libexec/.
        candidates.append(f"/home/developer/{script}")
    for p in candidates:
        if Path(p).exists():
            return p
    if harness == "claude":
        # Fallback to plain claude on PATH
        return "claude"
    return None


def find_user_runner(harness: str) -> str | None:
    """Locate a user-installed harness's runner script (issue #132).

    The host mounts the user-harness directory read-only (default mount
    point ``/lmer-harnesses``) and forwards its container path as
    ``LMER_HARNESSES_DIR``. A user harness ``<name>`` carries its runner at
    ``<dir>/<name>/runner.sh``. Dispatch is purely file-existence based —
    this module runs without the ``lmer_cli`` import path, so it never
    parses the manifest itself (the host CLI already validated it).
    """
    root = os.environ.get("LMER_HARNESSES_DIR", "/lmer-harnesses")
    runner = Path(root) / harness / "runner.sh"
    if runner.is_file():
        return str(runner)
    return None


def sanitize_task_target(task_target: str) -> str:
    """
    Sanitize task target for use in filesystem paths.

    Handles URLs (MR/PR/issue links), branch names, commit SHAs.
    """
    if not task_target:
        return "default"

    # If it's a URL, try to extract meaningful parts
    if task_target.startswith("http://") or task_target.startswith("https://"):
        # GitLab MR format: .../-/merge_requests/123
        if "/-/merge_requests/" in task_target.lower():
            parts = task_target.split("/-/merge_requests/")
            if len(parts) > 1:
                mr_id = parts[-1].split("/")[0].split("?")[0]
                return f"mr-{mr_id}"
        # GitLab issue format: .../-/issues/456
        if "/-/issues/" in task_target.lower():
            parts = task_target.split("/-/issues/")
            if len(parts) > 1:
                issue_id = parts[-1].split("/")[0].split("?")[0]
                return f"issue-{issue_id}"
        # GitLab work item format (newer GitLab UI): .../-/work_items/70
        # Work items are issues; normalize to the same issue-{id} form so a
        # work_items URL and its equivalent /-/issues/ URL share a target.
        if "/-/work_items/" in task_target.lower():
            parts = task_target.split("/-/work_items/")
            if len(parts) > 1:
                issue_id = parts[-1].split("/")[0].split("?")[0]
                return f"issue-{issue_id}"
        # GitHub PR format: .../pull/123
        if "/pull/" in task_target.lower():
            parts = task_target.split("/pull/")
            if len(parts) > 1:
                pr_id = parts[-1].split("/")[0].split("?")[0]
                return f"pr-{pr_id}"
        # GitHub issue format: .../issues/456
        if "/issues/" in task_target.lower() and "/pull/" not in task_target.lower():
            parts = task_target.split("/issues/")
            if len(parts) > 1:
                issue_id = parts[-1].split("/")[0].split("?")[0]
                return f"issue-{issue_id}"
        # Fallback: use the last meaningful segment of the URL
        path_parts = [p for p in task_target.split("/") if p and p not in ("http:", "https:", "")]
        if path_parts:
            last_part = path_parts[-1].split("?")[0].split("#")[0]
            return last_part.replace(":", "-")

    # For branch names, commit SHAs, etc., sanitize but preserve structure
    sanitized = "".join(c if c.isalnum() or c in "-_." else "-" for c in task_target)
    while "--" in sanitized:
        sanitized = sanitized.replace("--", "-")
    sanitized = sanitized.strip("-")

    return sanitized if sanitized else "default"


# ---------------------------------------------------------------------------
# The target classifier — standalone copy of work_repo.utils (spec §2, D2)
# ---------------------------------------------------------------------------
# NOTE: verbatim copy of the classifier block in ``work_repo.utils`` (same
# reason as the ``sanitize_task_target`` copy above: this module runs without
# the package). Edit both or neither — ``tests/test_work_repo_classify_target.py``
# holds the two copies AST-identical and runs the §2 table against both.

#: Row 3 of the §2 table — a URL naming ONE work item inside a forge
#: repository — as ``(segment, id)`` pairs. ``segment`` is the path segment as
#: both forges spell it, bare: ``issues`` reads GitLab's ``/-/issues/N`` and
#: GitHub's ``/issues/N`` through one entry, because the ``/-/`` is GitLab's
#: project/route separator and not part of the route. ``id`` is the regex the
#: NEXT segment must match, and one is always required: this is the indicator
#: set ``_derive_repo_url_from_task_target`` reads today made id-aware — the
#: id-less list pages are :data:`REFERENCE_INDICATORS`. Tickets take a number;
#: a commit or a compare range takes any one segment (``/-/commit/main`` names
#: a commit by ref and derives a repository today, so it stays a work item
#: rather than falling to ``other``). The segment is read in the forge's ROUTE
#: position only (:func:`_forge_route`: the first segment after GitLab's
#: ``/-/``, the third on GitHub's shape) — never later in the path, where
#: ``issues/123`` is a filename (astra, !380).
#:
#: The shape is chosen so ONE definition can serve its three readers: the
#: classifier (the regex below), the repository derivation (membership of a
#: path segment, exactly the test it makes on its literal tuple today) and the
#: web run card's vocabulary seam (``web/src/format.js`` ``TARGET_KINDS`` is
#: keyed by the bare segment and ``tests/test_platform_web_runcard.py`` reads
#: the Python list). Rewiring those readers is a later task: the literal
#: ``indicators = (…)`` tuples in ``lmer_cli.cli`` and ``clone_and_exec`` stay
#: in place until then.
WORK_ITEM_INDICATORS = (
    ("merge_requests", r"\d+"),
    ("issues", r"\d+"),
    ("work_items", r"\d+"),
    ("pull", r"\d+"),
    ("pulls", r"\d+"),
    ("commit", r"[^/]+"),
    ("compare", r"[^/]+"),
)

#: Row 4 — content inside a forge repository (#523, #391), read in the same
#: route position as row 3. GitLab's ``-/`` spellings are the route after
#: ``/-/``, with or without a tail, so the id-less list pages ``/-/issues``,
#: ``/-/work_items`` and ``/-/merge_requests`` land here once row 3 has passed
#: on them; the ``/-/`` is the forge's own marker, so they need no host rule.
#: GitHub's bare spellings are the route in GitHub's ``/<owner>/<repo>/<route>``
#: position AND need a known forge host (:func:`_known_http_forge`), so a
#: MediaWiki ``/wiki/`` page or a docs site's ``/a/b/tree/x`` is not read as
#: forge content and ``repository_of`` invents no clone URL for it. ``commits``
#: (GitLab ``/-/commits/<ref>``, GitHub ``/commits/<ref>``) is a reference and
#: not a work item: it names a listing the way ``/tree/`` does, and it derives
#: a repository today, so it may not fall to ``other``.
REFERENCE_INDICATORS = (
    "-/blob", "-/tree", "-/raw", "-/wikis", "-/commits",
    "-/issues", "-/work_items", "-/merge_requests",
    "blob", "tree", "wiki", "commits", "issues", "pulls",
)

#: The two sets as the classifier reads them, by route: the id regex each
#: work-item route requires of the segment after it, and the reference routes
#: by forge shape — GitLab's after its ``/-/`` (the ``-/`` prefix dropped),
#: GitHub's bare.
_WORK_ITEM_IDS = {segment: re.compile(id_re) for segment, id_re in WORK_ITEM_INDICATORS}
_GITLAB_REFERENCE_ROUTES = frozenset(
    route.removeprefix("-/") for route in REFERENCE_INDICATORS if route.startswith("-/")
)
_GITHUB_REFERENCE_ROUTES = frozenset(
    route for route in REFERENCE_INDICATORS if not route.startswith("-/")
)

#: A scheme URL (``scheme://…``) and git's scp form (``[user@]host:path``,
#: with the user required here — the userless form is indistinguishable from
#: free text with a colon in it).
_TARGET_URL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_SCP_TARGET_RE = re.compile(r"^(?P<user>[^/@\s]+)@(?P<host>[^/:@\s]+):(?P<path>\S*)$")

#: ``lmer_platform.spawn``'s forge rules, carried over: hosts on which a
#: suffix-less HTTP project URL is unambiguous, by allowlist or first label.
_KNOWN_HTTP_FORGES = frozenset({"github.com", "gitlab.com", "bitbucket.org", "codeberg.org"})
_FORGE_FIRST_LABELS = frozenset({"git", "gitlab", "github", "bitbucket", "codeberg"})

#: The handlers' claims, re-encoded (``slack_chat.permalink`` and
#: ``matrix_chat.permalink``): the Slack ``p<TS>`` token needs seven
#: characters after the ``p`` (the length check the handler makes — it does
#: not test that they are digits); a Matrix room is ``!id:server`` or
#: ``#alias:server`` and an event ``$…``, read from the fragment.
_SLACK_MIN_TS_DIGITS = 7
_MATRIX_EVENT_RE = re.compile(r"^\$[^/\s?#]+$")


def _slack_thread_target(parsed) -> bool:
    """``slack_chat.permalink.is_slack_thread_url`` on an already-parsed URL."""
    if parsed.scheme != "https" or not parsed.netloc.endswith(".slack.com"):
        return False
    segments = [segment for segment in parsed.path.split("/") if segment]
    if len(segments) < 2 or segments[0] != "archives":
        return False
    if "thread_ts" in parse_qs(parsed.query):
        return True
    if len(segments) < 3 or not segments[2].startswith("p"):
        return False
    return len(segments[2]) - 1 >= _SLACK_MIN_TS_DIGITS


def _matrix_room(value) -> bool:
    """``matrix_chat.permalink._is_room``: a sigil, then ``<a>:<b>`` with neither
    part empty, ``/`` or whitespace; checked by hand, as the regex form backtracks
    quadratically (#710)."""
    if value[:1] not in ("!", "#"):
        return False
    rest = value[1:]
    if "/" in rest or any(ch.isspace() for ch in rest):
        return False
    return ":" in rest[1:-1]


def _matrix_thread_target(parsed) -> bool:
    """``matrix_chat.permalink.parse_matrix_permalink`` on an already-parsed URL:
    the matrix.to form and the Element ``https://<host>/#/room/…`` form alike."""
    if parsed.scheme not in ("https", "http") or not parsed.fragment:
        return False
    fragment = parsed.fragment.split("?", 1)[0]
    parts = [unquote(part) for part in fragment.strip("/").split("/") if part]
    if parts and parts[0] == "room":
        parts = parts[1:]
    return (
        len(parts) == 2
        and _matrix_room(parts[0])
        and _MATRIX_EVENT_RE.match(parts[1]) is not None
    )


def _known_http_forge(host: str) -> bool:
    """Whether *host* makes a suffix-less HTTP project URL unambiguous."""
    host = host.lower()
    return host in _KNOWN_HTTP_FORGES or host.split(".", 1)[0] in _FORGE_FIRST_LABELS


def _github_http_forge(host: str) -> bool:
    """Whether *host* uses GitHub's fixed ``owner/repo`` project root."""
    host = host.lower()
    return host == "github.com" or host.split(".", 1)[0] == "github"


def _forge_route(parsed) -> tuple[bool, str, str, list[str]] | None:
    """Split a parsed http(s) URL at its forge's route boundary — the SHAPE
    decided first, by host, then the route read where that shape puts it.

    GitHub's shape (:func:`_github_http_forge`): the project is the fixed
    ``/<owner>/<repo>`` (a ``.git`` on the repo dropped), the route the third
    segment, and everything after it the route's payload — a later ``/-/``
    included, so ``/blob/main/-/issues/123`` is a file. Elsewhere the first
    ``/-/`` is GitLab's boundary: the project is everything before it (nested
    groups included), the route the segment after it. A path with no ``/-/``
    off GitHub is read in GitHub's position too (codeberg, every Gitea, an
    unknown host). Returns ``(gitlab, project, route, payload)`` — which
    boundary was read, the project path, the route lowercased, the segments
    after it — or ``None`` for a path with no route (a project root, a bare
    ``/-/``). :func:`repository_of` reads the same split, so a filename is
    never a route for one reader and a project for the other (astra, !380).
    """
    segments = [segment for segment in parsed.path.split("/") if segment]
    if _github_http_forge(parsed.hostname or "") or "/-/" not in parsed.path:
        gitlab = False
        project = "/".join(segments[:2]).removesuffix(".git")
        segments = segments[2:]
    else:
        gitlab = True
        project, _, tail = parsed.path.partition("/-/")
        project = project.strip("/")
        segments = [segment for segment in tail.split("/") if segment]
    if not segments:
        return None
    return gitlab, project, segments[0].lower(), segments[1:]


def _repository_url_target(parsed) -> bool:
    """Row 5 for a scheme URL: ``spawn._plain_repo_url_from_target``'s rules
    with §2's deltas (``.git`` first, ``file://`` and ``git://`` accepted)."""
    if parsed.query or parsed.fragment or "/-/" in parsed.path:
        return False
    scheme = parsed.scheme.lower()
    project = parsed.path.strip("/").removesuffix(".git")
    if scheme == "file":
        return bool(project)
    if not parsed.hostname or not project:
        return False
    if scheme in ("http", "https"):
        if parsed.path.rstrip("/").endswith(".git"):
            return True
        if _github_http_forge(parsed.hostname):
            return len(project.split("/")) == 2
        return _known_http_forge(parsed.hostname)
    if scheme in ("ssh", "git"):
        return parsed.password is None
    return False


def classify_target(target: str | None) -> str:
    """Sort a task target into exactly one of six classes (spec §2, D2).

    Pure — no filesystem, no environment. The host CLI resolves local
    checkouts BEFORE calling this (a positional naming a checkout is the
    repository and never reaches here); the platform, which has no
    filesystem, classifies the raw string. Rows are tested in the table's
    order and the first match wins:

    ``none``        ``None``, ``""``, whitespace.
    ``special``     a URL a ``TargetHandler`` claims — the handlers' own
                    claims re-encoded (:func:`_slack_thread_target`: https,
                    a host ending in ``.slack.com``, ``/archives/<channel>/``
                    then either ``?thread_ts=`` or a ``p``-token;
                    :func:`_matrix_thread_target`: http or https on ANY
                    host, a fragment ``#/[room/]<!id|#alias>:<server>/
                    $<event>`` read after percent-decoding, so the Element
                    ``https://<host>/#/room/…`` form as much as matrix.to).
                    The handler owns it; never a repository.
    ``work-item``   an http(s) URL whose forge ROUTE (:func:`_forge_route`:
                    the first segment after GitLab's ``/-/``, the third on
                    GitHub's shape) is an id-bearing indicator
                    (:data:`WORK_ITEM_INDICATORS`) followed by its id.
    ``reference``   an http(s) URL whose route names content inside a forge
                    repository (:data:`REFERENCE_INDICATORS`): a GitLab
                    ``-/`` route on any host, a GitHub-position route on a
                    known forge host — #523, #391.
    ``repository``  a clone source: ``spawn._plain_repo_url_from_target``'s
                    rules carried over (the ``_KNOWN_HTTP_FORGES`` allowlist
                    and the first-label heuristic; exactly two path segments
                    on a GitHub-shaped host; no query, fragment or ``/-/``)
                    with §2's three deltas — ``.git`` is tested first, so
                    ``github.com/a/b/c.git`` is a repository; ``file:///path``
                    is accepted; ``git://`` is accepted — plus scp form
                    ``git@host:path`` (the one scp user spawn and
                    ``resolve.is_likely_url`` know), ``ssh://host/path``,
                    and anything beginning with ``/`` or ``.`` (a path; git
                    refuses ref names starting with either, so no branch is
                    lost).
    ``other``       any other URL: a non-forge host, a forge URL with a
                    query or an unknown route (``/discussions/5``,
                    ``/-/pipelines/1691``), a GitHub-position reference
                    route off the forges (``docs.example.com/a/b/tree/x``),
                    an unsupported transport.
    ``work-item``   anything else — a commit SHA, a branch name, an
                    ``mr-N``/``pr-N``/``issue-N`` shorthand, free text.

    Decisions recorded here (A1-wave0.classifier):

    - The indicator constant's shape: ``(segment, id)`` pairs with bare
      segments and an id always required — see :data:`WORK_ITEM_INDICATORS`.
    - GitHub ``/commits/<ref>`` joins the reference row beside GitLab's
      ``/-/commits/`` — see :data:`REFERENCE_INDICATORS`.
    - An embedded credential on a non-HTTP transport
      (``ssh://user:secret@host/path``, ``user:secret@host:path``) is
      ``other``: spawn refuses it as a plain repository and the container's
      no-secrets rule (``sources.url_has_embedded_credential``) refuses it at
      start, so it never becomes a repository of record and — ``other``
      never reaching a slug — never a directory name either. An HTTP(S)
      credential is transport material spawn already scrubs, so that URL
      stays a repository; the scrub is the consumer's job, not this one's.
    - A scp-form string with any user but ``git`` (``deploy@host:path``) or
      with no path (``git@host:``) is ``other`` as well: spawn and
      ``is_likely_url`` agree it is not a repository URL, and it is not a
      work item.
    - The route decides, by position (astra, !380): the path is split at the
      forge's route boundary — GitLab's ``/-/``, or GitHub's fixed
      ``/<owner>/<repo>/<route>`` — and only that segment, with the id rule
      on the one after it, sorts work item from reference. Nothing later in
      the path can: ``/blob/main/issues/123`` and
      ``/-/blob/main/compare/result.md`` name files and are references, not
      work items sharing a group with the issue they happen to spell.
    - The shape is decided before the route, by host (round two): on a
      GitHub-shaped host the route is the third segment and a later ``/-/``
      is payload — ``/blob/main/-/issues/123`` is a file, not GitLab's
      boundary — while elsewhere the FIRST ``/-/`` is that boundary, so a
      nested group ``/g/sub/p/-/issues/1`` keeps its whole project and
      ``/-/blob/main/-/issues/123`` still reads ``blob``. :func:`repository_of`
      derives from the same split (:func:`_forge_route`), so no URL is a
      reference here and a nonexistent repository there.
    - A GitHub-position reference route (``tree``, ``blob``, ``wiki``,
      ``commits``, the ``issues``/``pulls`` list pages) reads as forge
      content on a known forge host only (:func:`_known_http_forge`), so
      ``https://docs.example.com/a/b/tree/x`` is ``other`` and
      :func:`repository_of` never invents a clone URL for a docs site.
      GitLab's ``/-/`` is the forge's own marker and needs no host rule. An
      id-bearing route in GitHub's position stays host-agnostic — codeberg
      and every Gitea spell ``/o/r/issues/5`` that way, and an unknown
      host's ``/pull/9`` derived a repository before this rule — so
      ``https://x/org/p/pull/9`` is still a work item.

    Mirrored verbatim in ``lmer_cli/container/clone_and_exec.py``, which runs
    without this package; ``tests/test_work_repo_classify_target.py`` holds
    the two copies AST-identical and runs the §2 table against both.
    """
    text = (target or "").strip()
    if not text:
        return "none"
    try:
        parsed = urlparse(text)
    except ValueError:
        parsed = None
    if parsed is not None and (_slack_thread_target(parsed) or _matrix_thread_target(parsed)):
        return "special"
    if _TARGET_URL_RE.match(text):
        if parsed is None:
            return "other"
        if parsed.scheme.lower() in ("http", "https"):
            split = _forge_route(parsed)
            if split is not None:
                gitlab, _, name, payload = split
                id_re = _WORK_ITEM_IDS.get(name)
                if id_re is not None and payload and id_re.fullmatch(payload[0]):
                    return "work-item"
                if gitlab and name in _GITLAB_REFERENCE_ROUTES:
                    return "reference"
                if (
                    not gitlab
                    and name in _GITHUB_REFERENCE_ROUTES
                    and _known_http_forge(parsed.hostname or "")
                ):
                    return "reference"
        return "repository" if _repository_url_target(parsed) else "other"
    scp = _SCP_TARGET_RE.match(text)
    if scp is not None:
        if scp.group("user") == "git" and scp.group("path"):
            return "repository"
        return "other"
    if text.startswith(("/", ".")):
        return "repository"
    return "work-item"


def is_work_item(target: str | None) -> bool:
    """Whether *target* names a work unit: ``work-item`` or ``special`` (§2).

    A thread permalink counts — the handler-owned chat IS the work, and its
    slug is derived from the permalink as today.
    """
    return classify_target(target) in ("work-item", "special")


def repository_of(url: str | None) -> str | None:
    """The repository a ``work-item``, ``reference`` or ``repository`` URL
    belongs to, as a URL — ``None`` when there is none (spec §2).

    One answer behind every reader of "which repository is this": the clone
    URL (``_derive_repo_url_from_task_target``, both copies), the identity
    ``LMER_REPO_HOST``/``LMER_REPO_PROJECT`` are parsed from
    (``lmer_cli.cli._parse_repo_url`` parses ``repository_of(url) or url``)
    and, in A2, the platform's repository of record and its identity
    prediction. So ``LMER_REPO_PROJECT`` never contains a ``/-/`` route or a
    ``/pull/N`` tail (#391), and a document URL names the repository its
    clone comes from (#523). By class (:func:`classify_target`):

    ``work-item``, ``reference``
        A derived answer, ``<scheme>://<host[:port]>/<project>`` with the
        project the classifier's own split (:func:`_forge_route`, shape
        first): on a GitHub-shaped host the fixed ``<owner>/<repo>``, a
        ``.git`` on the repo segment dropped (what the derivation did) and
        a later ``/-/`` being payload; elsewhere the path before the first
        ``/-/``, nested groups included.
        The host and port are the target's — the port is part of the
        address; userinfo is NOT carried over: this answer is read into run
        identities and platform logs, and a credential in a work-item link
        is transport material that belongs to whoever clones. The query and
        the fragment go with the route. A non-URL work item (a SHA, a
        branch, ``mr-7``, free text) names no repository: ``None``. So does
        a route with no project before it (``https://host/-/issues/5``).
    ``repository``
        Itself, as given (whitespace aside): the clone source in the
        spelling the caller chose, a path included. A credential embedded
        in it is the consumer's to scrub, as the classifier records.
    ``none``, ``special``, ``other``
        ``None`` — a thread permalink is the handler's; ``other`` is context
        only when ``--repo`` names the repository.

    Never adds a credential: no token lookup, no environment. Pure, like the
    classifier, and mirrored with it in ``lmer_cli/container/clone_and_exec.py``
    under the same AST guard.
    """
    text = (url or "").strip()
    klass = classify_target(text)
    if klass == "repository":
        return text
    if klass not in ("work-item", "reference") or not _TARGET_URL_RE.match(text):
        return None
    parsed = urlparse(text)
    netloc = parsed.netloc.rpartition("@")[2]
    # The classifier's own split: the project is whatever sits before the
    # route it read, never a second guess at the path.
    split = _forge_route(parsed)
    if not netloc or split is None or not split[1]:
        return None
    return f"{parsed.scheme}://{netloc}/{split[1]}"


#: Refusal notices already printed by _get_gitlab_token — see the identical
#: set in lmer_cli/tokens.py.
_warned: set[str] = set()


def _warn_once(message: str) -> None:
    """Print ``message`` to stderr the first time it is seen in this process."""
    if message in _warned:
        return
    _warned.add(message)
    print(message, file=sys.stderr)


def _host_from_git_url(url: str) -> str | None:
    """Extract the lowercased host from a git URL, or None if unparseable.

    Handles ``https://host/path``, ``https://user:pass@host/path`` (the form
    LMER_WORK_REPO takes once the host CLI has injected a token) and the
    scp-like ``git@host:path``. Standalone copy of the tokens.py helper.
    """
    url = (url or "").strip()
    if not url:
        return None
    # A local work repo (#726): the session's ext:: bridge, or file://.
    if is_remote_helper_url(url) or url.lower().startswith("file:"):
        return None
    if "://" in url:
        authority = url.split("://", 1)[1].split("/", 1)[0]
    elif ":" in url:
        authority = url.split(":", 1)[0]
    else:
        return None
    if "@" in authority:
        authority = authority.rsplit("@", 1)[1]
    host = authority.split(":", 1)[0].strip().lower()
    return host or None


def _gitlab_token_issuing_host() -> str | None:
    """Host the generic ``GITLAB_TOKEN`` was issued for, or None if unknown.

    ``LMER_GITLAB_TOKEN_HOST`` names it explicitly; otherwise it defaults to
    the work-repo host (``LMER_WORK_REPO`` is present in the container env).
    Standalone copy of the tokens.py helper.
    """
    explicit = os.environ.get("LMER_GITLAB_TOKEN_HOST", "").strip()
    if explicit:
        return explicit.lower()
    return _host_from_git_url(os.environ.get("LMER_WORK_REPO", ""))


def _sanitize_hostname(host: str) -> str:
    """Environment variable suffix for ``host``: lowercased, each hyphen
    turned into ``__`` and each dot into ``_``, so no two valid hostnames
    share one (#544). Standalone copy of the tokens.py helper.
    """
    return host.lower().replace("-", "__").replace(".", "_")


def _legacy_sanitize_hostname(host: str) -> str:
    """The pre-#544 suffix (dots and hyphens both ``_``), recognised only to
    refuse it. Standalone copy of the tokens.py helper."""
    return re.sub(r"[.\-]", "_", host.lower())


def _per_host_env(prefix: str, host: str) -> str | None:
    """Read ``<prefix><sanitized host>``, refusing a hyphenated host's old
    name, which the dotted lookalike host shares. Standalone copy of the
    tokens.py helper, notice text included.
    """
    name = prefix + _sanitize_hostname(host)
    value = os.environ.get(name)
    if value:
        return value
    legacy = prefix + _legacy_sanitize_hostname(host)
    if legacy != name and os.environ.get(legacy):
        _warn_once(
            f"⚠️  {legacy} not used for {host}: that name now means "
            f"{host.lower().replace('-', '.')} only — if it holds the token "
            f"for {host}, rename it to {name}"
        )
    return None


def _get_gitlab_token(host: str) -> str | None:
    """
    Look up an API token for ``host`` from environment variables.

    Despite the name, supports both GitLab and GitHub hosts. Lookup:
      1. ``GITLAB_TOKEN_{sanitized_host}`` — host-specific (provider-agnostic
         in practice; the prefix is historical). A hyphenated host's pre-#544
         name is refused, see :func:`_per_host_env`.
      2. For github.com / *.github.com / *.ghe.com: ``GH_TOKEN``, then
         ``GITHUB_TOKEN``
      3. ``GITLAB_TOKEN`` — generic fallback, but only for the host that
         issued it: ``LMER_GITLAB_TOKEN_HOST``, defaulting to the host in
         ``LMER_WORK_REPO``. Any other host (and any host at all when the
         issuing host is unknown) is refused with a one-time stderr notice,
         so a GitLab PAT is never sent to github.com or another third party
         (issue #161).

    NOTE: standalone copy of lmer_cli.tokens._get_gitlab_token (this module
    runs inside the container without the lmer_cli import path). The work-repo
    branch (``LMER_WORK_REPO_TOKEN``/``GITLAB_TOKEN_worklog``) is intentionally
    omitted — the host CLI has already injected the work-repo token into
    ``LMER_WORK_REPO`` before the container starts. Keep this in sync with
    tokens.py for the host-shared behavior.
    """
    suffix = _sanitize_hostname(host)
    token = _per_host_env("GITLAB_TOKEN_", host)
    if token:
        return token

    h = host.lower()
    if h == "github.com" or h.endswith(".github.com") or h.endswith(".ghe.com"):
        for var in ("GH_TOKEN", "GITHUB_TOKEN"):
            token = os.environ.get(var)
            if token:
                return token

    token = os.environ.get("GITLAB_TOKEN")
    if not token:
        return None
    issuing_host = _gitlab_token_issuing_host()
    if issuing_host is None:
        _warn_once(
            f"⚠️  GITLAB_TOKEN not used for {host}: issuing host unknown — "
            f"set LMER_GITLAB_TOKEN_HOST or GITLAB_TOKEN_{suffix}"
        )
        return None
    if issuing_host != h:
        _warn_once(
            f"⚠️  GITLAB_TOKEN not used for {host}: issued for {issuing_host} — "
            f"set GITLAB_TOKEN_{suffix} for this host"
        )
        return None
    return token


_VALID_CREDENTIAL_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$")


def _unsanitize_gitlab_token_host(suffix: str) -> str | None:
    """Invert :func:`_sanitize_hostname` (``__`` -> ``-``, ``_`` -> ``.``).

    Rejects non-host labels such as ``worklog`` (no dot) or malformed
    separators so auxiliary token names are never mistaken for forge hosts.
    """
    if not suffix or suffix.startswith("_") or suffix.endswith("_"):
        return None
    parts = suffix.lower().split("__")
    if any(not part or part.startswith("_") or part.endswith("_") for part in parts):
        return None
    host = "-".join(part.replace("_", ".") for part in parts)
    if "." not in host or ".." in host or ".-" in host or "-." in host:
        return None
    if not _VALID_CREDENTIAL_HOST_RE.fullmatch(host):
        return None
    return host


def _discover_host_git_credentials() -> list[tuple[str, str, str]]:
    """Return ``(host, username, token)`` entries for ambient forge tokens."""
    found: dict[str, tuple[str, str, str]] = {}

    for key in sorted(os.environ):
        if not key.startswith("GITLAB_TOKEN_"):
            continue
        suffix = key[len("GITLAB_TOKEN_"):]
        host = _unsanitize_gitlab_token_host(suffix)
        token = os.environ.get(key) or ""
        if host and token and host not in found:
            found[host] = (host, "oauth2", token)

    for var in ("GH_TOKEN", "GITHUB_TOKEN"):
        token = os.environ.get(var) or ""
        if token and "github.com" not in found:
            found["github.com"] = ("github.com", "x-access-token", token)

    generic_token = os.environ.get("GITLAB_TOKEN") or ""
    if generic_token:
        issuing_host = _gitlab_token_issuing_host()
        if issuing_host:
            host = issuing_host.lower()
            if ("." in host or host == "localhost") and host not in found:
                found[host] = (host, "oauth2", generic_token)

    return list(found.values())


def _write_host_git_credential(host: str, username: str, token: str) -> Path:
    """Write one host-scoped HTTPS credential into a mode-0600 session file."""
    safe_host = re.sub(r"[^a-z0-9]+", "_", host.lower()).strip("_") or "git"
    home = Path(os.environ.get("HOME", "/home/developer"))
    home.mkdir(parents=True, exist_ok=True)
    fd, filename = tempfile.mkstemp(
        prefix=f".git-credentials-host-{safe_host}-", dir=str(home)
    )
    path = Path(filename)
    entry = f"https://{quote(username, safe='')}:{quote(token, safe='')}@{host}\n"
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as credential_file:
            credential_file.write(entry)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            path.unlink()
        except OSError:
            pass
        raise
    return path


def _configure_host_git_credentials() -> list[Path]:
    """Expose host-level fallback Git helpers via ``GIT_CONFIG_*`` env (#568).

    Repo-local ``.git/config`` entries use ``useHttpPath=true`` plus an empty
    ``helper =`` reset so dedicated per-repo tokens keep taking precedence;
    unrelated same-host private dependencies (e.g. ``uv sync`` / ``pip``) fall
    back to these host-scoped session helpers without editing ``~/.gitconfig``.
    """
    creds = _discover_host_git_credentials()
    if not creds:
        return []

    raw_count = (os.environ.get("GIT_CONFIG_COUNT") or "").strip()
    try:
        count = max(0, int(raw_count)) if raw_count else 0
    except ValueError:
        count = 0

    existing_keys = {
        os.environ.get(f"GIT_CONFIG_KEY_{index}", "")
        for index in range(count)
    }

    written: list[Path] = []
    for host, username, token in creds:
        helper_key = f"credential.https://{host}.helper"
        if helper_key in existing_keys:
            continue
        path = _write_host_git_credential(host, username, token)
        os.environ[f"GIT_CONFIG_KEY_{count}"] = helper_key
        os.environ[f"GIT_CONFIG_VALUE_{count}"] = f"store --file={shlex.quote(str(path))}"
        existing_keys.add(helper_key)
        count += 1
        written.append(path)

    if written:
        os.environ["GIT_CONFIG_COUNT"] = str(count)
    return written


def _derive_repo_url_from_task_target(target: str) -> str | None:
    """
    Best-effort derivation of a base repository URL from a task target URL
    such as PR/MR/issue links — and, since A1-wave0.repository-of, from a
    reference URL inside a repository (a file, a tree, a wiki page, a commit
    listing, an id-less list page), so a document target derives the
    repository its clone comes from (#523).

    For GitLab hosts with available API tokens, returns HTTPS URL with token auth.
    Otherwise returns SSH-format URL for git cloning. A repository URL, a thread
    permalink, a non-forge URL and a non-URL target derive None.

    Supports:
    - GitHub: https://github.com/owner/repo/pull/123 -> git@github.com:owner/repo
    - GitLab: https://gitlab.com/group/project/-/merge_requests/123 -> https://oauth2:TOKEN@gitlab.com/group/project.git (if token available)
    - GitLab: https://gitlab.example.com/group/subgroup/project/-/issues/456 -> git@gitlab.example.com:group/subgroup/project (if no token)
    - GitLab: https://gitlab.com/group/project/-/work_items/70 (newer issue URL form) -> same as /-/issues/
    - GitLab: https://gitlab.com/group/project/-/blob/main/docs/x.md -> same as /-/issues/ (#523)
    - GitLab: https://gitlab.com/group/project/-/issues (a list page) -> same as /-/issues/N (#391)
    """
    # The repository is repository_of's answer — the one definition behind
    # this helper in both its copies and behind _parse_repo_url (#391) — for
    # a work item or a reference and for nothing else. A repository URL
    # derives None on purpose: spawn._plain_repo_url_from_target,
    # clone_secondary_mr and _resolve_clone_url fall back to the target
    # itself as the clone URL: the one class repository_of answers for that
    # this helper must not, hence the class check ahead of it.
    if classify_target(target) not in ("work-item", "reference"):
        return None
    repository = repository_of(target)
    if repository is None:
        return None
    parsed = urlparse(repository)
    host = parsed.hostname
    project_path = parsed.path.strip("/")
    if not host or not project_path:
        return None

    # GitLab-shaped (a /-/ route): HTTPS with the host's token when there is
    # one, SSH otherwise. The GitHub shape never looks a token up — it never
    # did, and _get_gitlab_token reads GH_TOKEN for github.com and refuses a
    # generic GITLAB_TOKEN with a notice, both of which would be new.
    if "/-/" in urlparse(target).path:
        token = _get_gitlab_token(host)
        if token:
            # Preserve the repository's authority: a non-default HTTPS port
            # (gitlab.example.com:8443) must survive the credential insert.
            try:
                authority = host if parsed.port is None else f"{host}:{parsed.port}"
            except ValueError:
                authority = host
            return f"https://oauth2:{token}@{authority}/{project_path}.git"
    return f"git@{host}:{project_path}"


def _parse_gitlab_mr_url(target: str) -> tuple[str | None, str | None, str | None]:
    """
    Parse a GitLab merge request URL and extract host, project, and MR ID.

    Args:
        target: GitLab MR URL (e.g., https://gitlab.example.com/group/project/-/merge_requests/756)

    Returns:
        Tuple of (host, project, mr_id) or (None, None, None) if not a GitLab MR URL
    """
    try:
        parsed = urlparse(target)
    except Exception:
        return None, None, None

    if not parsed.scheme or not parsed.netloc or not parsed.path:
        return None, None, None

    # Check if this is a GitLab merge request URL
    # GitLab URLs use /-/ separator: group/project/-/merge_requests/123
    if '/-/merge_requests/' not in parsed.path.lower():
        return None, None, None

    # Extract host (hostname only, strip any credentials)
    host = parsed.hostname
    if not host:
        return None, None, None

    # Extract project path (everything before /-/)
    if '/-/' in parsed.path:
        project_path = parsed.path.split('/-/')[0].strip('/')
        if not project_path:
            return None, None, None
    else:
        return None, None, None

    # Extract MR ID (number after merge_requests/)
    path_after_separator = parsed.path.split('/-/')[1]
    # Look for merge_requests/ followed by a number
    match = re.search(r'merge_requests/(\d+)', path_after_separator, re.IGNORECASE)
    if not match:
        return None, None, None

    mr_id = match.group(1)

    return host, project_path, mr_id


def _fetch_and_checkout_mr(
    workspace: Path,
    mr_id: str,
    remote: str = "origin",
    credential: "_SessionGitCredential | None" = None,
) -> None:
    """Fetch a GitLab MR's head ref and check it out as a local ``mr-<id>`` branch.

    Shared by the three sites that need an MR's source branch in a fresh
    checkout: container startup (``main``), the secondary-MR clone
    (``clone_secondary_mr``), and the on-demand ``setup_workspace`` bootstrap.

    Raises:
        subprocess.CalledProcessError: if the fetch or checkout fails. Callers
            wrap this to print a context-specific warning.
    """
    # _lfs_safe_git: the workspace may be a bind-mounted --checkout (no
    # repo-local LFS-skip config); process-scoped -c flags keep the
    # checkout alive without touching the mounted repo's config.
    credential_args = _credential_git_args(credential)
    check_call(_lfs_safe_git(
        *credential_args, "-C", str(workspace), "fetch", remote,
        f"merge-requests/{mr_id}/head:mr-{mr_id}",
    ))
    check_call(_lfs_safe_git(
        *credential_args, "-C", str(workspace), "checkout", f"mr-{mr_id}"
    ))


def clone_secondary_mr(
    target: str, workspace: Path, *, persist_local_config: bool = True
) -> None:
    """
    Clone a secondary MR into a subdirectory of the workspace.

    Args:
        target: MR/PR URL or repository URL
        workspace: Path to workspace directory

    Raises:
        subprocess.CalledProcessError: If git commands fail
    """
    # Derive repo URL from target
    repo_url = _derive_repo_url_from_task_target(target)
    if not repo_url:
        # If we can't derive, assume it's already a repo URL
        repo_url = target

    # Parse GitLab MR URL to get MR ID for directory naming
    gitlab_host, gitlab_project, mr_id = _parse_gitlab_mr_url(target)

    # Determine subdirectory name
    if mr_id:
        subdir_name = f"mr-{mr_id}"
    else:
        # For non-MR URLs, use sanitized target name
        subdir_name = sanitize_task_target(target)

    target_dir = workspace / subdir_name
    target_dir.mkdir(parents=True, exist_ok=True)

    # A secondary directory beneath a bind-mounted workspace lives on the
    # operator's disk. Never persist container-only helper references or
    # rewrite remotes there, even if lmer originally created the directory.
    if (target_dir / ".git").exists():
        if persist_local_config:
            ensure_clone(
                target_dir, repo_url, None, None, manage_existing=True
            )
        print(f"✅ Secondary MR already cloned at {target_dir}", file=sys.stderr)
        return

    # Clone the repository
    print(f"📦 Cloning secondary MR into {target_dir}...", file=sys.stderr)
    credential = _clone_with_cache(
        repo_url, target_dir, persist_helper=persist_local_config
    )
    if persist_local_config:
        _persist_lfs_skip_config(target_dir)

    # Configure safe.directory
    try:
        check_call(["git", "config", "--global", "--add", "safe.directory", str(target_dir)])
    except Exception:
        pass

    # For GitLab MRs, try to fetch and checkout the MR branch
    if gitlab_host and gitlab_project and mr_id:
        print(f"🔍 Attempting to fetch secondary MR {mr_id} branch from {gitlab_host}/{gitlab_project}...", file=sys.stderr)
        try:
            _fetch_and_checkout_mr(target_dir, mr_id, credential=credential)
            print(f"✅ Checked out secondary MR {mr_id} branch (mr-{mr_id}) in {target_dir}", file=sys.stderr)
        except subprocess.CalledProcessError as e:
            # Defensive scrub: the fetch/checkout commands name the remote,
            # whose URL may be tokenized (see _scrub_credentials).
            print(
                f"⚠️  Failed to checkout secondary MR {mr_id} branch: "
                f"{_scrub_credentials(str(e))}",
                file=sys.stderr,
            )
            print(f"   Repository cloned at HEAD in {target_dir}. You may need to manually checkout the source branch.", file=sys.stderr)


@dataclass(frozen=True)
class WorkRepoPlacement:
    """Where this launch's work goes in the work repo, and in which form.

    ``schema`` is True for a tree carrying a ``_lmer.yaml`` (spec D20);
    ``base`` is the project dir the launch records under — the env trio's
    ``{host}/{project}`` in a legacy tree, the registry-resolved short name
    (or, for a repo nobody has named yet, its ``{host}/{project}`` host
    bucket — D9) in a schema-form one. ``base`` is None when there is nothing
    to resolve, or nothing safe to resolve: a PRESENT manifest this build
    cannot read never degrades to the legacy names. ``problem`` carries the
    reason whenever the manifest or its registry could not be used.
    """

    schema: bool
    base: Path | None
    problem: str | None


def _resolve_work_repo_placement(
    work_repo_path: Path, host: str | None, project: str | None
) -> WorkRepoPlacement:
    """Resolve the work repo's form and this launch's project dir (D20).

    The entrypoint's copy of the question ``work_repo.utils.work_repo_layout``
    answers for the work CLI — it cannot call that resolver (this module runs
    before the package is guaranteed importable) but it must reach the SAME
    directory, or container start prepares a dir no ``work`` verb writes in.
    So the parts that decide identity are not mirrored: the manifest, the
    registry lookup and the remote normalization all come from the core
    (D8/D21 pin those to one definition), imported lazily and guarded exactly
    as ``_import_yaml`` is. ``tests/test_clone_and_exec_session_dir.py`` pins
    the composed answer against the work CLI's for the same tree and env.

    A tree with NO manifest is answered before any of that, from one stat:
    that is the path every unmigrated tree takes and it stays stdlib-only.
    A tree WITH one and a build that cannot read it resolves nothing and says
    why — never a fall back to the legacy names, which would write a schema
    tree's record at ``{host}/{project}/runs/`` and split it in two (D20). A
    manifest that parses but whose REGISTRY breaks a rule is different in
    kind: only identity is unusable, so the work parks in the host bucket
    (the same fallback the work CLI and the validator make) rather than being
    refused.
    """
    root = Path(work_repo_path)
    legacy_base = root / host / project if host and project else None
    manifest = root / PLEXUS_MANIFEST_NAME
    if not (manifest.is_symlink() or manifest.exists()):
        return WorkRepoPlacement(schema=False, base=legacy_base, problem=None)

    try:
        # An lmer built without the core degrades instead of dying at container start.
        # deferred: optional dependency — only a present manifest needs the core, so a legacy tree never imports it
        from lmer_schema.form import Form, detect_form
        from lmer_schema.manifest import ManifestError, load_manifest
        from lmer_schema.registry import (
            RegistryError,
            load_registry,
            resolve_project_dir,
        )
    except ImportError as exc:
        return WorkRepoPlacement(
            schema=True,
            base=None,
            problem=(
                f"{manifest}: present, but the lmer-schema core API is not "
                f"importable in this container ({exc})"
            ),
        )

    # The core is the authority on the form once it can be asked; the stat
    # above only decided whether it had to be.
    if detect_form(root) is not Form.SCHEMA:
        return WorkRepoPlacement(schema=False, base=legacy_base, problem=None)

    registry, problem = None, None
    try:
        manifest_schema = load_manifest(root).schema
        registry = load_registry(root)
    except RegistryError as exc:
        problem = str(exc)
    except ManifestError as exc:
        return WorkRepoPlacement(schema=True, base=None, problem=str(exc))
    except Exception as exc:  # pragma: no cover - defensive
        # Whatever went wrong reading a PRESENT manifest, the one thing that
        # must not happen is falling back to the legacy names.
        return WorkRepoPlacement(
            schema=True, base=None, problem=f"{manifest}: unusable manifest: {exc}"
        )

    url = os.environ.get("LMER_REPO_URL")
    if not url and host and project:
        url = f"https://{host}/{project}"

    base = legacy_base
    if url:
        try:
            resolution = resolve_project_dir(root, url, registry=registry, schema=manifest_schema)
        except RegistryError as exc:
            return WorkRepoPlacement(schema=True, base=None, problem=str(exc))
        if resolution.path is not None:
            base = resolution.path
        elif resolution.bucket_path is not None:
            # A miss with no bucket dir yet: the first launch for an unnamed
            # repo creates it. Never a derived short name (D9).
            base = resolution.bucket_path
    return WorkRepoPlacement(schema=True, base=base, problem=problem)


def _usable_session_id(session: str | None) -> bool:
    """Whether *session* can name ONE session dir inside a run's group.

    Standalone mirror of ``work_repo.run_state._usable_session_id``: the value
    is a path SEGMENT (no separator, no empty/``.``/``..`` segment) and it is
    compared, never expanded (no glob character). A value that fails this is
    treated as no launch id at all — the work CLI degrades the same way,
    because ``LMER_SESSION_ID`` reaches every hook-facing invocation and a
    refusal there would take a session down over a variable it did not set.
    A dot-leading id is refused too, and for the reason the work CLI's copy
    states at length: dot-children of a group are `.new-*` seeds to every walk
    over it, so such an id opens a record that is written and then invisible
    to every resolver — a worse outcome than opening none.
    Parity with the work CLI's copy is pinned by
    ``tests/test_clone_and_exec_session_dir.py``.
    """
    if not isinstance(session, str) or not session:
        return False
    segments = session.replace("\\", "/").split("/")
    if len(segments) > 1 or session in _UNSAFE_SESSION_SEGMENTS:
        return False
    if session.startswith("."):
        return False
    return not any(char in session for char in _SESSION_PATTERN_CHARS)


def _launch_session_id() -> str | None:
    """This launch's ``LMER_SESSION_ID`` when it can be a directory name.

    ``main()`` mints one (:func:`mint_session_id`) before it places anything,
    so in a container start this is always set; a host-injected value is
    preserved as-is and therefore checked.
    """
    session = os.environ.get("LMER_SESSION_ID")
    return session if _usable_session_id(session) else None


def _derive_run_slug(task_type: str | None, task_target: str | None) -> str:
    """The run slug for (taskdef, target) — the ``_runs/<slug>/`` group.

    Standalone mirror of ``work_repo.run_state.derive_slug`` (same reason as
    the ``sanitize_task_target`` copy above: this module runs without the
    package), minus that function's env fallback — the caller already read
    ``LMER_TASK`` / ``LMER_TASK_TARGET``. The two must agree exactly or
    container start prepares a different group than the one ``work seed``
    writes into — pinned equal over the §9.1 derive-slug table by
    ``tests/test_clone_and_exec_session_dir.py``.

    **No work item means the bare taskdef** (run-identity spec §3): a target
    that is nothing, a path, a bare repository URL or a document URL derives
    ``<taskdef>`` — the container classifies the value it is given, so a
    lagging host that still exports ``.`` or the clone URL lands in the bare
    group anyway, and two plain chats on one project are two records in ONE
    group (#311, #81). A work item, a thread permalink included (``special``,
    :func:`is_work_item`), keeps the slug the full-SHA truncation and
    :func:`sanitize_task_target` derive below.
    """
    taskdef = task_type or "default"
    if not is_work_item(task_target):
        return taskdef
    if task_target and _FULL_SHA_RE.fullmatch(task_target):
        return f"{taskdef}-{task_target[:12].lower()}"
    safe = sanitize_task_target(task_target) if task_target else "default"
    if safe == "default":
        return taskdef
    return f"{taskdef}-{safe}"


def _session_record_exists(group: Path, session: str) -> bool:
    """Whether *group* already holds this launch's record, under either name.

    Standalone mirror of the two questions ``work_repo.run_state.
    _named_session`` asks of a group (and of the rule
    ``lmer_platform.workrepo._sessions_in`` shares with it), because a
    resumed launch's record may carry either name and only the work CLI can
    normally tell:

    - a RECORD is a child holding a state file — a dot-dir is a seed
      mid-rename and a bare directory is an address, never a record;
    - it answers to *session* by its own name, or by the ``<session>--<name>``
      the freeze rename produced when the launch was named.

    Pinned against ``run_state._named_session`` by
    ``tests/test_clone_and_exec_session_dir.py``, this module being unable to
    import it. Any fs error is "no record": the answer only ever decides
    whether an empty directory is created, and container start must not fail
    on an unreadable group.
    """
    try:
        # Listed inside the try: ``iterdir()`` is a generator and raises on
        # the FIRST iteration, so a group that does not exist yet — the
        # common case, a run's first launch — escapes an except around the
        # call alone.
        children = sorted(group.iterdir())
    except OSError:
        return False
    for child in children:
        try:
            if child.name.startswith(".") or not child.is_dir():
                continue
            if child.name != session and not child.name.startswith(f"{session}--"):
                continue
            if any((child / name).is_file() for name in _STATE_FILENAMES):
                return True
        except OSError:
            continue
    return False


def _ensure_session_dir(
    placement: WorkRepoPlacement, task_type: str | None, task_target: str | None
) -> None:
    """Create this launch's session dir in a schema-form work repo (D22).

    One launch owns one complete record at ``<project>/_runs/<slug>/
    <session-id>/``; ``_runs/<slug>/`` only groups (taskdef, target) and
    nothing is written at that level. The dir is created EMPTY — ``work
    seed`` still seeds through its tmp-dir-then-rename lifecycle, whose
    rename replaces an empty dir at the destination — so this prepares the
    address without ever being a half-written record.

    Only when the group does not already hold this launch's record, though
    (:func:`_session_record_exists`). A RESUME arrives with the resumed
    record's id in ``LMER_SESSION_ID`` (the host CLI's ``--session``), and
    that record may be a NAMED one, living at ``<session-id>--<name>/``:
    creating the bare address unconditionally then leaves an empty
    ``<session-id>/`` beside the very record the launch is about to write in.
    Nothing mis-routes — both resolvers count only children carrying a state
    file — but it is litter at the one level D22 keeps clean, and an operator
    reading the group finds two directories for one launch and no way to tell
    which is the run.

    Two refusals. With no base there is nothing to create and the reason is
    printed (a present manifest this build cannot read). With no usable
    ``LMER_SESSION_ID`` the project dir is prepared and no record is opened:
    an invocation with no launch id has no launch identity to invent, and a
    dir named for a guess is a record nobody can resume.
    """
    if placement.base is None:
        if placement.problem:
            print(
                f"⚠️  {placement.problem}\n"
                f"   Not creating any work-repo directory for this launch: a "
                f"present {PLEXUS_MANIFEST_NAME} is never read as a legacy "
                f"tree (spec D20). Fix or remove the manifest.",
                file=sys.stderr,
            )
        return
    if placement.problem:
        print(f"⚠️  {placement.problem}", file=sys.stderr)

    base = placement.base
    base.mkdir(parents=True, exist_ok=True)
    (base / SCHEMA_INFO_DIR).mkdir(parents=True, exist_ok=True)

    session = _launch_session_id()
    if not session:
        return
    slug = _derive_run_slug(task_type, task_target)
    group = base / SCHEMA_RUNS_DIR / slug
    if _session_record_exists(group, session):
        # The record this launch continues is already on disk; its address is
        # its own name, whatever that name is. Nothing to prepare.
        return
    group.mkdir(parents=True, exist_ok=True)
    (group / session).mkdir(exist_ok=True)


def ensure_work_repo_directory(work_repo_path: Path, host: str | None, project: str | None, task_type: str | None, task_target: str | None) -> None:
    """
    Ensure this launch's directories exist in the work repo, by FORM.

    Legacy tree (no ``_lmer.yaml``) — unchanged, byte for byte:
    {host}/{project}/{task_type}/{task_target}, plus info directories at
    - {host}/{project}/info/ (global project info)
    - {host}/{project}/{task_type}/info/ (project+task specific info)

    Schema-form tree (issue #353) — the resolved project dir, its ``_info/``,
    and this launch's session dir ``_runs/<slug>/<session-id>/`` (D22); see
    :func:`_resolve_work_repo_placement` for how the form and the project dir
    are resolved and :func:`_ensure_session_dir` for what is created.

    Args:
        work_repo_path: Path to the work repository
        host: Git service host (e.g., gitlab.example.com, github.com)
        project: Project path (e.g., group/project)
        task_type: Task type (e.g., review, modernize, develop, etc.)
        task_target: Task target (e.g., merge request URL, branch name, etc.)

    Raises:
        OSError: If directory creation fails
    """
    if not host or not project:
        # Skip directory creation if we can't parse the repo URL
        return

    placement = _resolve_work_repo_placement(work_repo_path, host, project)
    if placement.schema:
        _ensure_session_dir(placement, task_type, task_target)
        return

    # Build project directory path: {host}/{project}
    project_dir_parts = [host, project]
    project_dir = work_repo_path
    for part in project_dir_parts:
        project_dir = project_dir / part
        project_dir.mkdir(parents=True, exist_ok=True)

    # Create global project info directory at {host}/{project}/info/
    project_info_dir = project_dir / "info"
    project_info_dir.mkdir(parents=True, exist_ok=True)

    # Build task directory path: {host}/{project}/{task_type}/{task_target}
    safe_task_type = task_type if task_type else "default"
    safe_task_target = sanitize_task_target(task_target) if task_target else "default"

    # Build task type directory path: {host}/{project}/{task_type}
    task_type_dir_parts = [host, project, safe_task_type]
    task_type_dir = work_repo_path
    for part in task_type_dir_parts:
        task_type_dir = task_type_dir / part
        task_type_dir.mkdir(parents=True, exist_ok=True)

    # Create task-specific info directory at {host}/{project}/{task_type}/info/
    task_info_dir = task_type_dir / "info"
    task_info_dir.mkdir(parents=True, exist_ok=True)

    # Create directory structure for task target
    dir_parts = [host, project, safe_task_type, safe_task_target]

    target_dir = work_repo_path
    for part in dir_parts:
        target_dir = target_dir / part
        target_dir.mkdir(parents=True, exist_ok=True)


def _is_self_dev_workspace(workspace: Path) -> bool:
    """
    Detect whether the workspace IS the lmer repository itself.

    In self-development mode, the workspace is a checkout of lmer rather than
    a target project. Provisioning lmer's own docs into a lmer checkout would
    overwrite/shadow the real source files and pollute .git/info/exclude with
    entries for files that the developer needs to be able to commit.

    Detection mirrors libexec/claude-runner.sh and lmer_cli.runtime._is_lmer_pyproject:
    read pyproject.toml and check whether the project name is "lmer" or "lmer-cli".
    A standalone copy is necessary because this module runs as a standalone script
    inside the container and cannot import from the lmer_cli package (see header).
    The LMER_SELF_DEV env var is set later by claude-runner.sh and is not yet
    available when this script runs.

    Args:
        workspace: Path to the workspace to inspect

    Returns:
        True if workspace is a lmer source checkout, False otherwise.
    """
    pyproject = workspace / "pyproject.toml"
    if not pyproject.is_file():
        return False
    try:
        # deferred: optional dependency — stdlib only from Python 3.11; read only when pyproject.toml exists
        import tomllib  # type: ignore[import-not-found]
    except ImportError:
        try:
            # deferred: optional dependency — the tomli backport, for an older container interpreter that has it
            import tomli as tomllib  # type: ignore[no-redef,import-not-found]
        except ImportError:
            return False
    try:
        with open(pyproject, "rb") as f:
            data = tomllib.load(f)
    except Exception:
        return False
    name = data.get("project", {}).get("name")
    return name in ("lmer", "lmer-cli")


def _work_repo_doc_dir(placement: WorkRepoPlacement) -> "Path | None":
    """The work repo's project INFO area for *placement*, or None.

    One mapping, taken from the placement the entrypoint already resolved:
    a schema-form tree's ``<project>/_info/`` (:data:`SCHEMA_INFO_DIR`, the
    dir :func:`_ensure_session_dir` creates for this same launch) and a
    legacy tree's ``{host}/{project}/info/`` — the path
    :func:`ensure_work_repo_directory` creates in its legacy chain.

    None whenever the placement resolved no base: no run context, or a
    PRESENT manifest this build cannot read. The second is why this takes a
    placement rather than the env pair — the legacy names must not be
    composed for a tree that is not legacy (D20).
    """
    if placement.base is None:
        return None
    return placement.base / (SCHEMA_INFO_DIR if placement.schema else "info")


def provision_documentation(
    workspace: Path,
    work_repo_path: Path,
    global_path: Path,
) -> list[str]:
    """
    Provision AGENTS.md and rules/ files into the workspace when missing.

    For each documentation file, the hierarchy is (least to most important):
    1. lmer global defaults (global_path, e.g. /Agents/global/)
    2. Work repo project info (the project's info area, BY FORM — see below)
    3. Project repo's own files (already in workspace) — highest priority, skipped

    The work-repo tier is addressed through the SAME resolution container
    start uses to place this launch's record (:func:`_resolve_work_repo_placement`
    → :func:`_work_repo_doc_dir`), not composed from ``LMER_REPO_HOST``/
    ``LMER_REPO_PROJECT`` here: in a schema-form tree the project dir is
    whatever the registry resolved and its info area is ``_info/``, so the
    hard-composed ``{host}/{project}/info/`` matched nothing and a migrated
    project's own conventions silently stopped reaching the agent (issue
    #353). A legacy tree resolves to exactly the path this used to compose.

    A work repo this build cannot read never raises here — provisioning runs
    on container start's always-succeed path, where the cost of a failure is
    a session with no AGENTS.md at all. It degrades on the same split
    :func:`_resolve_work_repo_placement` makes: NO manifest is a legacy tree
    and reads the legacy names; a PRESENT but unreadable one resolves no
    base, so this skips the work-repo tier entirely, prints the reason and
    falls through to the lmer defaults. That arm — defaults rather than the
    legacy names — is the D20 refusal: the legacy path of a schema-form tree
    is at best a stale pre-migration copy, and handing an agent someone's
    superseded conventions is worse than handing it the documented defaults.

    Provisioned files are added to .git/info/exclude so they don't appear as
    untracked changes, and a .lmer-provisioned-docs marker file is written
    listing which files were provisioned.

    Skipped entirely when the workspace IS the lmer repository (self-dev mode):
    in that case the repo's own files are authoritative and we must not touch
    .git/info/exclude or copy stray files from /Agents/global into the dev
    checkout.

    Args:
        workspace: Path to the target project workspace
        work_repo_path: Path to the work repository
        global_path: Path to the lmer global directory (e.g. /Agents/global)

    Returns:
        List of file paths (relative to workspace) that were provisioned
    """
    if _is_self_dev_workspace(workspace):
        print(
            "📄 Self-development mode: skipping documentation provisioning "
            "(workspace is the lmer repo)",
            file=sys.stderr,
        )
        return []

    repo_host = os.environ.get("LMER_REPO_HOST")
    repo_project = os.environ.get("LMER_REPO_PROJECT")

    # Where this launch's project info lives, by form — resolved ONCE, before
    # the per-file loop, so the tier is one answer for the whole pass.
    placement = _resolve_work_repo_placement(work_repo_path, repo_host, repo_project)
    work_info_dir = _work_repo_doc_dir(placement)
    if work_info_dir is None and placement.problem:
        print(
            f"⚠️  {placement.problem}\n"
            f"   Not reading any work-repo documentation for this launch: a "
            f"present {PLEXUS_MANIFEST_NAME} is never read as a legacy tree "
            f"(spec D20). Falling back to the lmer defaults.",
            file=sys.stderr,
        )

    # Discover which rule files lmer provides
    doc_files = ["AGENTS.md"]
    global_rules_dir = global_path / "rules"
    if global_rules_dir.is_dir():
        for rule_file in sorted(global_rules_dir.glob("*.md")):
            doc_files.append(f"rules/{rule_file.name}")

    provisioned: list[str] = []
    sources: dict[str, str] = {}  # doc_file -> "work-repo" or "lmer-defaults"

    for doc_file in doc_files:
        target = workspace / doc_file
        if target.exists():
            continue  # Project has its own — highest priority

        # Try work repo first (middle priority)
        source = None
        if work_info_dir is not None:
            work_source = work_info_dir / doc_file
            if work_source.exists():
                source = work_source
                sources[doc_file] = "work-repo"

        # Fall back to lmer global (lowest priority)
        if source is None:
            global_source = global_path / doc_file
            if global_source.exists():
                source = global_source
                sources[doc_file] = "lmer-defaults"

        if source:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(source), str(target))
            provisioned.append(doc_file)

    if provisioned:
        # Add provisioned files to .git/info/exclude so git ignores them
        exclude_file = workspace / ".git" / "info" / "exclude"
        exclude_file.parent.mkdir(parents=True, exist_ok=True)
        existing = exclude_file.read_text() if exclude_file.exists() else ""
        existing_lines = set(existing.splitlines())
        additions: list[str] = []
        if "# lmer provisioned documentation" not in existing_lines:
            additions.append("# lmer provisioned documentation")
        for doc_file in provisioned:
            if doc_file not in existing_lines:
                additions.append(doc_file)
        marker_name = ".lmer-provisioned-docs"
        if marker_name not in existing_lines:
            additions.append(marker_name)
        if additions:
            with open(exclude_file, "a") as f:
                f.write("\n" + "\n".join(additions) + "\n")

        # Write marker file listing provisioned files (#485: union with prior
        # entries rather than clobbering across runs).
        marker = workspace / ".lmer-provisioned-docs"
        existing_lines: list[str] = []
        if marker.is_file():
            existing_lines = [
                line.strip()
                for line in marker.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
        merged = list(dict.fromkeys([*existing_lines, *provisioned]))
        with open(marker, "w", encoding="utf-8") as f:
            for doc_file in merged:
                f.write(f"{doc_file}\n")

        print(f"📄 Provisioned {len(provisioned)} documentation file(s):", file=sys.stderr)
        for doc_file in provisioned:
            src_label = sources.get(doc_file, "unknown")
            print(f"   • {doc_file} ({src_label})", file=sys.stderr)

    return provisioned


class WorkspaceExistsError(Exception):
    """Raised by setup_workspace when /workspace is already set up.

    The ``work setup-workspace`` command turns this into a hard error (the
    user explicitly asked for "hard error if /workspace is already set up")
    rather than clobbering an existing checkout.
    """


def _parse_host_project(repo_url: str) -> tuple[str | None, str | None]:
    """Extract (host, project_path) from a resolved repository clone URL.

    Handles both HTTPS (with optional embedded credentials) and SSH forms:
      - https://oauth2:TOKEN@git.example.com/group/project.git -> (git.example.com, group/project)
      - git@github.com:owner/repo                              -> (github.com, owner/repo)

    Returns (None, None) when the URL can't be parsed. Credentials are never
    returned — only the bare hostname.
    """
    if not repo_url:
        return None, None

    # SSH form: git@host:path
    if repo_url.startswith("git@"):
        after_at = repo_url[4:]
        if ":" not in after_at:
            return None, None
        host, path = after_at.split(":", 1)
        path = re.sub(r"\.git$", "", path).strip("/")
        return (host or None), (path or None)

    # URL form (use hostname so any embedded credentials are dropped)
    try:
        parsed = urlparse(repo_url)
    except Exception:
        return None, None
    host = parsed.hostname
    path = parsed.path.strip("/")
    # Defensive: if a raw GitLab resource URL slipped through, keep only the
    # project part before the /-/ separator.
    if "/-/" in path:
        path = path.split("/-/")[0].strip("/")
    path = re.sub(r"\.git$", "", path)
    return (host or None), (path or None)


def _inject_token_into_repo_url(url: str) -> str:
    """Inject an oauth2 token into a plain repository URL when one is available.

    Standalone mirror of ``lmer_cli.tokens._inject_gitlab_token_if_available``
    (kept in sync alongside the standalone ``_get_gitlab_token`` copy above).
    Only used by setup_workspace's clone-URL resolution. A URL that already
    carries credentials is returned unchanged.

    NOTE: the ``REPO_AUTH_PREFER_SSH`` handling of the original is intentionally
    omitted. The original routes SSH inputs through
    ``_convert_ssh_to_https_if_token_available`` -> ``_prefer_ssh()``, so with
    ``REPO_AUTH_PREFER_SSH=1`` and a token present it keeps the SSH URL; this
    copy always injects a token-HTTPS URL instead. That is the right behavior
    inside the container (no SSH keys available), but it is a real divergence —
    do not reintroduce the SSH preference when keeping this in sync with
    tokens.py.
    """
    if not url:
        return url

    # SSH form -> HTTPS with token, if a token exists for the host
    if url.startswith("git@"):
        after_at = url[4:]
        if ":" not in after_at:
            return url
        host, path = after_at.split(":", 1)
        token = _get_gitlab_token(host)
        if token:
            if not path.endswith(".git"):
                path = f"{path}.git"
            return f"https://oauth2:{token}@{host}/{path}"
        return url

    if not url.startswith("https://"):
        return url

    try:
        parsed = urlparse(url)
        # Don't double-inject if credentials are already present.
        if parsed.username or parsed.password:
            return url
        token = _get_gitlab_token(parsed.hostname)
        if not token:
            return url
        path = parsed.path
        if not path.endswith(".git"):
            path = f"{path}.git"
        return f"https://oauth2:{token}@{parsed.hostname}{path}"
    except Exception:
        return url


def _resolve_clone_url(target: str) -> str | None:
    """Resolve a clone URL (with token auth when available) from a task target.

    ``target`` may be a resource URL (MR/PR/issue/work_items link) or a plain
    repository URL (HTTPS or SSH). Returns None if nothing usable can be
    derived.
    """
    if not target:
        return None
    derived = _derive_repo_url_from_task_target(target)
    if derived:
        # _derive_... returns SSH form for GitHub (and tokenless GitLab);
        # upgrade to HTTPS+token when a token is available so the clone can
        # authenticate without SSH keys inside the container.
        return _inject_token_into_repo_url(derived)
    if target.startswith(("https://", "http://", "git@")):
        return _inject_token_into_repo_url(target)
    return None


def _detect_and_sync_deps(workspace: Path) -> str:
    """Run ``uv sync`` when the workspace is a uv-managed Python project.

    Detection is deliberately conservative (mirrors what the user asked for in
    issue #69): a project is treated as uv-managed when it has a ``uv.lock`` or
    a ``[tool.uv]`` table in ``pyproject.toml``. Anything else is skipped — we
    don't guess at other ecosystems. ``uv sync`` creates the project ``.venv``
    that gate-check's test step prefers, fixing the false "module not found"
    failures a hand-bootstrapped chat workspace otherwise produces.

    A sync failure is reported but is NOT fatal: the clone + provisioned docs
    are still useful, and the agent sees the captured error so it can act.

    Returns a short human-readable status string.
    """
    pyproject = workspace / "pyproject.toml"
    uv_lock = workspace / "uv.lock"

    is_uv = uv_lock.exists()
    if not is_uv and pyproject.exists():
        try:
            if "[tool.uv]" in pyproject.read_text(encoding="utf-8", errors="ignore"):
                is_uv = True
        except OSError:
            pass

    if not is_uv:
        return "skipped (no uv.lock or [tool.uv] in pyproject.toml)"

    if shutil.which("uv") is None:
        print("⚠️  uv not found on PATH; skipping dependency sync", file=sys.stderr)
        return "skipped (uv not found on PATH)"

    print("📦 Syncing dependencies with `uv sync`...", file=sys.stderr)
    result = subprocess.run(
        ["uv", "sync"],
        cwd=str(workspace),
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        print("✅ uv sync completed", file=sys.stderr)
        return "synced (uv sync)"

    tail = [
        line
        for line in (result.stdout + result.stderr).splitlines()
        if line.strip()
    ][-10:]
    print(f"⚠️  uv sync failed (exit {result.returncode}):", file=sys.stderr)
    for line in tail:
        print(f"   {line}", file=sys.stderr)
    return f"FAILED (uv sync exited {result.returncode})"


def _default_global_path() -> Path:
    """Resolve lmer static resources dir, falling back to legacy /Agents/global."""
    try:
        # deferred: optional dependency — clone_and_exec may run standalone without package install
        from lmer_cli import resources

        return resources.resources_root()
    except (ImportError, FileNotFoundError):
        return Path("/Agents/global")


def setup_workspace(
    target: str,
    *,
    task: str = "develop",
    workspace: Path | str | None = None,
    work_repo_path: Path | str | None = None,
    global_path: Path | str | None = None,
    sync_deps: bool = True,
) -> dict:
    """Bootstrap ``/workspace`` for a task target the way container startup does.

    This is the engine behind ``work setup-workspace``. It performs, in order:

    1. Refuse (raise WorkspaceExistsError) if ``workspace`` already contains a
       git checkout or is otherwise non-empty.
    2. Resolve a clone URL (with token auth) and parse host/project from the
       ``target`` (an MR/PR/issue/work_items URL or a plain repo URL).
    3. Export LMER_REPO_HOST / LMER_REPO_PROJECT / LMER_TASK / LMER_TASK_TARGET
       into ``os.environ`` so documentation provisioning (and the caller) pick
       up the right work-repo project path. NOTE: this only affects the current
       process and its children — see the ``work`` CLI for how the values are
       surfaced to the rest of the session.
    4. Clone the repository into ``workspace``.
    5. For a GitLab MR target, fetch and check out the MR source branch (same
       behavior the container entrypoint applies via GITLAB_MR_ID).
    6. Ensure the work-repo directory structure exists for this project/task.
    7. Provision missing documentation (AGENTS.md, rules/) from the work repo
       or lmer defaults.
    8. Sync dependencies (``uv sync``) when it's a uv project, unless disabled.

    Args:
        target: Task target — a resource URL or plain repository URL.
        task: Task type used for the work-repo directory layout / LMER_TASK
            (defaults to "develop", the typical chat-pivots-to-dev case).
        workspace: Target checkout dir (defaults to /workspace).
        work_repo_path: Work repo location (defaults to $LMER_WORK_REPO_PATH or /work).
        global_path: lmer global dir for doc defaults (defaults to /Agents/global).
        sync_deps: Run dependency sync when True (default).

    Returns:
        A dict with keys: host, project, task, task_target, branch,
        provisioned (list), deps_status (str), repo_url (token stripped),
        workspace (str).

    Raises:
        WorkspaceExistsError: workspace already set up.
        ValueError: target can't be resolved to a host/project.
    """
    ws = Path(workspace).resolve() if workspace else Path("/workspace").resolve()
    if work_repo_path:
        work_repo_path = Path(work_repo_path).resolve()
    else:
        work_repo_path = Path(os.environ.get("LMER_WORK_REPO_PATH", "/work")).resolve()
    global_path = Path(global_path) if global_path else _default_global_path()

    # 1. Refuse to clobber an existing checkout — "hard error if already set up".
    if ws.exists():
        if (ws / ".git").exists():
            raise WorkspaceExistsError(
                f"{ws} already contains a git checkout — refusing to set it up again"
            )
        if any(ws.iterdir()):
            raise WorkspaceExistsError(
                f"{ws} is not empty — refusing to set up over existing files"
            )

    # 2. Resolve clone URL + host/project.
    repo_url = _resolve_clone_url(target)
    if not repo_url:
        raise ValueError(
            f"Could not derive a repository URL from target: {target!r}"
        )
    host, project = _parse_host_project(repo_url)
    if not host or not project:
        raise ValueError(
            f"Could not parse host/project from the resolved repository URL "
            f"for target: {target!r}"
        )

    # 3. Export routing env so provision_documentation (which reads os.environ)
    #    finds the correct work-repo project path, and the caller can surface
    #    them for the rest of the session.
    os.environ["LMER_REPO_HOST"] = host
    os.environ["LMER_REPO_PROJECT"] = project
    os.environ["LMER_TASK"] = task
    os.environ["LMER_TASK_TARGET"] = target

    # 4. Clone. repo_url carries the live token, and a failing git command
    #    surfaces it via str(CalledProcessError) (e.cmd includes the URL) —
    #    scrub at the source so no caller can print the secret (the same bug
    #    class !104 fixed on the entrypoint clone paths). Re-raised as
    #    RuntimeError: the original exception's cmd/args would still hold the
    #    token, so a scrubbed-message copy is the only safe thing to keep.
    print(f"📦 Cloning {host}/{project} into {ws}...", file=sys.stderr)
    try:
        ensure_clone(ws, repo_url, None, None)
    except subprocess.CalledProcessError as e:
        raise RuntimeError(f"clone failed: {_scrub_credentials(str(e))}") from None

    # 5. GitLab MR source-branch checkout (mirrors container startup).
    _, _, mr_id = _parse_gitlab_mr_url(target)
    git_remote = os.environ.get("LMER_GIT_REMOTE", "origin")
    if mr_id:
        print(
            f"🔍 Fetching GitLab MR {mr_id} source branch (remote: {git_remote})...",
            file=sys.stderr,
        )
        try:
            _fetch_and_checkout_mr(ws, mr_id, git_remote)
            print(f"✅ Checked out MR {mr_id} branch (mr-{mr_id})", file=sys.stderr)
        except subprocess.CalledProcessError as e:
            # Defensive scrub: the fetch/checkout commands carry only the
            # remote NAME today, but keep this print token-safe regardless.
            print(
                f"⚠️  Failed to checkout MR {mr_id} branch: {_scrub_credentials(str(e))}",
                file=sys.stderr,
            )

    # 6. Work-repo directory structure.
    try:
        ensure_work_repo_directory(work_repo_path, host, project, task, target)
    except OSError as e:
        print(f"⚠️  Failed to create work repo directory structure: {e}", file=sys.stderr)

    # 8. Provision documentation.
    provisioned: list[str] = []
    if (ws / ".git").exists() and global_path.exists():
        try:
            provisioned = provision_documentation(ws, work_repo_path, global_path)
        except Exception as e:
            print(f"⚠️  Failed to provision documentation: {e}", file=sys.stderr)

    # 9. Dependency sync.
    deps_status = "skipped (sync disabled)"
    if sync_deps:
        deps_status = _detect_and_sync_deps(ws)

    # Record the resulting branch for the summary.
    branch = None
    try:
        r = subprocess.run(
            ["git", "-C", str(ws), "branch", "--show-current"],
            capture_output=True,
            text=True,
        )
        if r.returncode == 0:
            branch = r.stdout.strip() or None
    except Exception:
        pass

    return {
        "host": host,
        "project": project,
        "task": task,
        "task_target": target,
        "branch": branch,
        "provisioned": provisioned,
        "deps_status": deps_status,
        # Token stripped so callers/logs never see the secret.
        "repo_url": f"https://{host}/{project}",
        "workspace": str(ws),
    }


def _forward_signals(proc: subprocess.Popen) -> None:
    """Forward SIGTERM/SIGINT to the runner child.

    The runner used to be exec'd in our place, so docker's signals reached it
    directly; now that it is a child (see dispatch_runner), relay them so
    `docker stop` still reaches the supervisor/claude tree.
    """

    def _relay(signum, _frame):
        try:
            proc.send_signal(signum)
        except OSError:
            pass

    signal.signal(signal.SIGTERM, _relay)
    signal.signal(signal.SIGINT, _relay)


def run_state_session_end(exit_code: int | None = None) -> None:
    """Harness-side run-state release — backstop for the SessionEnd hook.

    Claude Code fires SessionEnd hooks without blocking its exit on them, and
    the container tears down within about a second of claude exiting — which
    kills the hook's work-repo push mid-flight. Running `work session-end`
    here, after the runner returns but while the container is still alive,
    makes the owner release and session_end event durable on every exit path
    short of a hard container kill. Safe when the hook did complete: the
    duplicate session_end event is harmless audit detail and the owner clear
    is a no-op.

    *exit_code* is the runner's: a non-zero one marks the usage record
    ``crashed`` (#647).
    """
    work = shutil.which("work")
    if not work:
        return
    cmd = [work, "session-end"]
    if exit_code is not None:
        cmd += ["--exit-code", str(exit_code)]
    try:
        subprocess.call(cmd, timeout=SESSION_END_TIMEOUT_SECONDS)
    except Exception as e:  # teardown cleanup must never fail the session
        print(f"⚠️  run-state session-end failed (continuing): {e}", file=sys.stderr)


def _usage_checkpoint_interval() -> int:
    """Seconds between checkpoints; mirrors work_repo.usage.checkpoint_seconds."""
    raw = (os.environ.get(USAGE_CHECKPOINT_ENV) or "").strip()
    try:
        value = int(raw)
    except ValueError:
        return USAGE_DEFAULT_CHECKPOINT_SECONDS
    return value if value > 0 else USAGE_DEFAULT_CHECKPOINT_SECONDS


def _usage_checkpoint(work: str, gate_lock) -> None:
    """One timer tick. ``work usage --checkpoint`` skips a running gate as well;
    checking here first saves starting a process."""
    if gate_lock.active_gate() is not None:
        return
    subprocess.call([work, "usage", "--checkpoint"], timeout=USAGE_CHECKPOINT_TIMEOUT_SECONDS)


def _start_usage_checkpoints():
    """Start the session's usage-checkpoint timer (#647); return its stopper.

    Harness-agnostic: it runs beside whatever runner ``dispatch_runner``
    spawned, for the runner's whole life. Not started when ``LMER_USAGE`` is
    off or there is no ``work`` CLI. Nothing here can fail the session: every
    error is a warning, and the stopper is always callable.
    """

    def _noop() -> None:
        return None

    def _warn(e: Exception) -> None:
        print(f"⚠️  usage checkpoint failed (continuing): {e}", file=sys.stderr)

    try:
        # deferred: optional dependency — this standalone entrypoint may lack lmer_cli; only a session with `work`, which ships it, reaches here
        from lmer_cli import gate_lock
        # deferred: optional dependency — same as gate_lock above
        from lmer_cli.util import get_bool_env

        if not get_bool_env(USAGE_ENABLED_ENV, True):
            return _noop
        work = shutil.which("work")
        if not work:
            return _noop
        interval = _usage_checkpoint_interval()
        stop = threading.Event()

        def _loop() -> None:
            while not stop.wait(interval):
                try:
                    _usage_checkpoint(work, gate_lock)
                except Exception as e:
                    _warn(e)

        thread = threading.Thread(target=_loop, name=USAGE_CHECKPOINT_THREAD_NAME, daemon=True)
        thread.start()
    except Exception as e:
        _warn(e)
        return _noop

    def _stop() -> None:
        stop.set()
        try:
            thread.join(USAGE_CHECKPOINT_JOIN_SECONDS)
        except Exception as e:
            _warn(e)

    return _stop


def mint_session_id(*, fresh: bool = False) -> None:
    """Ensure LMER_SESSION_ID exists BEFORE the runner spawns.

    The id used to be minted only inside claude-runner.sh — a child — so it
    never reached this process, and the session-end backstop above ran as
    session "unknown": cmd_session_end clears `owner` only when the claim
    matches the current session, so the claim this backstop exists to
    release was left behind. Minting here (runner.sh's `${LMER_SESSION_ID:-…}`
    preserves an inherited value) gives runner, hooks, and backstop one id.
    A host-injected id is preserved the same way (setdefault).
    """
    if fresh:
        # deferred: optional dependency — only a fresh mint needs it; this standalone script may lack work_repo
        from work_repo.session_record import start_launch

        start_launch()
        return
    os.environ.setdefault(
        "LMER_SESSION_ID",
        f"{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}"
        f"-{os.getpid()}-{random.randint(0, 32767)}",
    )


def _launch_uid_names_a_record(uid: str) -> bool:
    """True when *uid* already names a record in this project's run area.

    The check has to run BEFORE ``mint_session_id(fresh=True)``:
    ``_record_address`` resolves by launch uid first, so a reused uid would
    otherwise adopt the existing record instead of starting a new one.

    A launch with no project run area — a repo-less thread chat, or
    ``LMER_NO_REPO`` — holds no record: ``_record_address`` only ever adopts
    from a resolved base, so a uid with nowhere to resolve cannot collide.
    Otherwise it fails closed: "no record" is only an answer when the area was
    read, so a base that exists and cannot be listed raises — inside main()'s
    session-start try, that refuses the launch. A base that does not exist yet
    is a project with no runs, which holds no record. A group inside a listed
    base that cannot be read is still skipped by the shared walk
    (``run_state._record_scan``), the same walk ``_record_address`` adopts by,
    so a record it cannot see is one this launch could not adopt either.
    """
    # deferred: optional dependency — standalone container entrypoint; work_repo may not be importable here
    from work_repo import run_state

    base = run_state.runs_base()
    if base is None or not base.exists():
        return False
    try:
        next(iter(base.iterdir()), None)
    except OSError as exc:
        raise RuntimeError(
            f"the run area {base} cannot be listed ({exc.strerror or exc}), so "
            "whether the launch uid already names a record cannot be checked"
        ) from exc
    return any(
        run_state.session_id_of(record.name) == uid
        for record in run_state.iter_record_dirs(base)
    )


def dispatch_runner(runner) -> int:
    """Run the harness runner as a child (not execv) so post-session teardown
    can run while the container is still alive. Returns the runner's exit code.
    Accepts a command string or an argv list (user runners run via ``bash`` —
    a read-only mount preserves host permissions, so the exec bit may be
    missing). The usage-checkpoint timer runs while the runner does, and the
    exit code reaches the session-end backstop."""
    mint_session_id()
    proc = subprocess.Popen(runner if isinstance(runner, list) else [runner])
    _forward_signals(proc)
    stop_checkpoints = _start_usage_checkpoints()
    rc = proc.wait()
    stop_checkpoints()
    run_state_session_end(rc)
    return rc


def main(argv: list[str] | None = None) -> int:
    """
    Container entrypoint main function.

    Workflow:
    1. Read repository URL from LMER_REPO_URL environment variable
    2. Clone repository into /workspace with specified branch/ref
    3. Clone work repository into /work
    4. Create this launch's directories in the work repo, by form:
       {host}/{project}/{task_type}/{task_target} in a legacy tree, the
       resolved project dir's _runs/<slug>/<session-id>/ in a schema-form
       one (ensure_work_repo_directory)
    5. Execute either claude-runner or custom command via bash

    Args:
        argv: Command-line arguments (expects '--' followed by command tokens)

    Returns:
        Exit code (0 for success, 2 for missing env vars, 1 for git errors)
    """
    argv = argv if argv is not None else sys.argv[1:]
    # Expect a '--' delimiter then command tokens
    if "--" in argv:
        idx = argv.index("--")
        cmd_tokens = argv[idx + 1 :]
    else:
        cmd_tokens = ["claude-runner"]

    # Mint the session id FIRST (it was minted at dispatch, a few hundred
    # lines below). In a schema-form work repo this value names this launch's
    # session dir (issue #353 D22), and ensure_work_repo_directory creates
    # that dir well before dispatch — a dir cannot be named by a variable that
    # does not exist yet. setdefault, so dispatch_runner's own call stays the
    # no-op it becomes and a host-injected id is still preserved.
    mint_session_id()

    service_mode = os.environ.get("LMER_SERVICE_MODE") == "1"
    # Repo-less session (e.g. Slack-only chat): the host CLI sets LMER_NO_REPO
    # when there is deliberately no repository to clone.
    no_repo_mode = os.environ.get("LMER_NO_REPO") == "1"

    repo_url = os.environ.get("LMER_REPO_URL")
    if not repo_url and not service_mode and not no_repo_mode:
        print("❌ LMER_REPO_URL is not set in environment", file=sys.stderr)
        return 2

    work_repo_url = os.environ.get("LMER_WORK_REPO", "")
    if not work_repo_url:
        print("❌ LMER_WORK_REPO is not set in environment", file=sys.stderr)
        return 2
    # This path is minted below from the credential file created for the
    # current work-repo clone. Never trust or propagate an inherited value.
    os.environ.pop("LMER_WORK_REPO_CREDENTIAL_FILE", None)

    branch = os.environ.get("LMER_CHECKOUT_BRANCH")
    ref = os.environ.get("LMER_CHECKOUT_REF")
    git_remote = os.environ.get("LMER_GIT_REMOTE", "origin")

    ws = Path("/workspace").resolve()
    # At entry, a pre-existing checkout at /workspace came from the host's
    # --checkout bind mount. Record that boundary before a normal session can
    # create its own ephemeral clone there.
    workspace_is_operator_owned = service_mode or (ws / ".git").exists()

    if service_mode:
        # Service mode: /workspace is bind-mounted from --checkout.
        # Skip cloning and never persist config or rewrite a remote in the
        # operator-owned checkout. Only clean the URL retained in the agent's
        # environment; its existing Git auth configuration remains untouched.
        service_name = os.environ.get("LMER_SERVICE_NAME")
        service_group = os.environ.get("LMER_SERVICE_GROUP")
        if service_group and not service_name:
            # A group session may legitimately start with nothing targeted: the
            # agent picks with target-switch (#312).
            where = f"group: {service_group}, no target selected yet"
        elif service_group:
            where = f"group: {service_group}, on {service_name}"
        else:
            where = f"service: {service_name or 'unknown'}"
        print(f"📦 Service mode: using local checkout at /workspace ({where})", file=sys.stderr)
        if repo_url:
            repo_url = _scrub_credentials(repo_url)
            os.environ["LMER_REPO_URL"] = repo_url
        try:
            check_call(["git", "config", "--global", "--add", "safe.directory", str(ws)])
        except Exception:
            pass
        # Checkout branch or ref if specified. _lfs_safe_git: the bind-mounted
        # checkout must not get repo-local LFS-skip config, but the checkout
        # still has to survive a missing git-lfs — process-scoped -c flags do.
        if ref:
            try:
                check_call(_lfs_safe_git("-C", str(ws), "fetch", "--all", "--tags"))
                check_call(_lfs_safe_git("-C", str(ws), "checkout", "--detach", ref))
            except subprocess.CalledProcessError as e:
                # Defensive scrub: `fetch --all` reaches the remote, whose URL
                # may be tokenized (see _scrub_credentials).
                print(
                    f"⚠️  Failed to checkout ref {ref}: {_scrub_credentials(str(e))}",
                    file=sys.stderr,
                )
        elif branch:
            rc = run(_lfs_safe_git("-C", str(ws), "switch", branch))
            if rc != 0:
                rc = run(_lfs_safe_git("-C", str(ws), "checkout", branch))
                if rc != 0:
                    print(f"⚠️  Failed to checkout branch {branch}", file=sys.stderr)
    elif no_repo_mode and not repo_url:
        # Repo-less session: leave /workspace as-is (empty image dir) and
        # continue with work-repo setup and dispatch.
        print("📦 No repository for this session (LMER_NO_REPO=1); skipping workspace clone", file=sys.stderr)
    else:
        # Normal mode: clone the repository
        if not repo_url:
            print("❌ LMER_REPO_URL is not set in environment", file=sys.stderr)
            return 2
        try:
            ensure_clone(ws, repo_url, branch, ref)
        except subprocess.CalledProcessError as e:
            print(f"❌ git operation failed: {_scrub_credentials(str(e))}", file=sys.stderr)
            return e.returncode or 1
        repo_url = _scrub_credentials(repo_url)
        os.environ["LMER_REPO_URL"] = repo_url

    # For GitLab MRs, checkout the MR source branch if no explicit branch/ref was given.
    # Skip in service mode — the user's checkout is already set up and remote auth
    # may not be available inside the container. Claude handles branch setup via
    # task instructions (Phase -1).
    gitlab_mr_id = os.environ.get("GITLAB_MR_ID")
    if gitlab_mr_id and not branch and not ref and not service_mode:
        print(f"🔍 Detected GitLab MR {gitlab_mr_id}, attempting to fetch and checkout MR branch (remote: {git_remote})...", file=sys.stderr)
        try:
            _fetch_and_checkout_mr(ws, gitlab_mr_id, git_remote)
            print(f"✅ Checked out MR {gitlab_mr_id} branch (mr-{gitlab_mr_id})", file=sys.stderr)
        except subprocess.CalledProcessError as e:
            # Defensive scrub: the fetch/checkout commands name the remote,
            # whose URL may be tokenized (see _scrub_credentials).
            print(
                f"⚠️  Failed to checkout MR {gitlab_mr_id} branch: "
                f"{_scrub_credentials(str(e))}",
                file=sys.stderr,
            )
            print(f"   Repository remains at default branch. You may need to manually checkout the source branch.", file=sys.stderr)
    elif gitlab_mr_id and service_mode:
        print(f"📋 Service mode: skipping MR branch auto-checkout (MR {gitlab_mr_id})", file=sys.stderr)
        print(f"   Claude will handle branch setup via task instructions", file=sys.stderr)

    # Clone work repository
    work_repo_path = Path(os.environ.get("LMER_WORK_REPO_PATH", "/work")).resolve()
    local_problem = local_work_socket_problem(work_repo_url)
    if local_problem:
        print(f"❌ {local_problem}", file=sys.stderr)
        return 2
    try:
        work_credential = ensure_clone(
            work_repo_path, work_repo_url, None, None, manage_existing=True
        )
    except subprocess.CalledProcessError as e:
        print(f"❌ work repo clone failed: {_scrub_credentials(str(e))}", file=sys.stderr)
        return e.returncode or 1
    # Keep the original value for declared-source credential derivation below,
    # but never hand URL userinfo to the eventual agent process.
    os.environ["LMER_WORK_REPO"] = _scrub_credentials(work_repo_url)
    if work_credential is not None:
        # bin/doctor uses this non-secret path to authenticate declared-source
        # probes without reconstructing a credential-bearing URL.
        os.environ["LMER_WORK_REPO_CREDENTIAL_FILE"] = str(work_credential.path)

    # Point the clone at an operator-named branch BEFORE the manifest is read.
    # The manifest decides the writer contract (including whether a schema-2
    # uid is minted), so it has to come from the tree the session will write
    # (issue #613).
    work_repo_ref = (os.environ.get(_WORK_REPO_REF_ENV) or "").strip()
    if work_repo_ref:
        rc = _checkout_work_repo_branch(
            work_repo_path, work_repo_ref, credential=work_credential
        )
        if rc:
            return rc

    # The freshly cloned manifest owns the writer contract. A schema-2
    # process never inherits the UID of a preceding execution.
    process_records = False
    manifest = work_repo_path / PLEXUS_MANIFEST_NAME
    if manifest.exists() or manifest.is_symlink():
        try:
            # deferred: optional dependency — only a work repo with a manifest needs it; this standalone script may lack work_repo
            from work_repo.session_record import schema_version

            process_records = schema_version(work_repo_path) >= 2
            if process_records:
                launch_uid = os.environ.get("LMER_LAUNCH_UID")
                if launch_uid and _launch_uid_names_a_record(launch_uid):
                    print(
                        "Session start refused: launch uid already names a record",
                        file=sys.stderr,
                    )
                    return 2
                inherited_source = os.environ.pop("LMER_SESSION_ID", None)
                if inherited_source and os.environ.get("LMER_SESSION_IS_SOURCE") == "1":
                    os.environ.setdefault("LMER_SOURCE_SESSION_ID", inherited_source)
                mint_session_id(fresh=True)
        except Exception as exc:
            print(f"Session start refused: {_scrub_credentials(str(exc))}", file=sys.stderr)
            return 2
    if not process_records:
        # A schema-1 (or manifest-less) tree has no execution uid to record.
        os.environ.pop("LMER_LAUNCH_UID", None)

    # Canonical source resolution (sources.yaml, issue #105; the manifest's
    # `sources:` tier, issue #370): runs here — after the work-repo clone
    # (the declaration files are now present and fresh) and before every
    # aux clone below. Propagates declared sources into the env vars the
    # aux-clone and napkin/link steps read, and refuses start (exit 2) on a
    # headless mismatch, an untrustable config or a manifest this build
    # cannot read. Neither file present is silent legacy mode: zero output.
    rc = _resolve_declared_sources(work_repo_path, work_repo_url)
    if rc:
        return rc

    # Clone secondary MRs if any
    secondary_targets_str = os.environ.get("LMER_SECONDARY_TARGETS")
    if secondary_targets_str:
        secondary_targets = [t.strip() for t in secondary_targets_str.split(",") if t.strip()]
        for secondary_target in secondary_targets:
            try:
                clone_secondary_mr(
                    secondary_target,
                    ws,
                    persist_local_config=not workspace_is_operator_owned,
                )
            except subprocess.CalledProcessError as e:
                print(f"⚠️  Failed to clone secondary MR {secondary_target}: {_scrub_credentials(str(e))}", file=sys.stderr)
                # Don't fail the entire operation if secondary MR clone fails
            except Exception as e:
                print(f"⚠️  Error processing secondary MR {secondary_target}: {_scrub_credentials(str(e))}", file=sys.stderr)
                # Don't fail the entire operation if secondary MR processing fails

    # Create directory structure in work repo
    repo_host = os.environ.get("LMER_REPO_HOST")
    repo_project = os.environ.get("LMER_REPO_PROJECT")
    task_type = os.environ.get("LMER_TASK")
    task_target = os.environ.get("LMER_TASK_TARGET")
    if process_records:
        # deferred: optional dependency — only a schema-2 launch needs it; this standalone script may lack work_repo
        from work_repo import run_state

        try:
            # Check the source before creating a destination or starting the
            # harness: hooks are fail-soft and cannot enforce this decision.
            run_state._source_context(run_state.derive_slug(), os.environ.get("LMER_SOURCE_SESSION_ID"))
        except run_state.RunStateError as exc:
            print(f"Session start refused: {exc}", file=sys.stderr)
            return 2
    try:
        ensure_work_repo_directory(work_repo_path, repo_host, repo_project, task_type, task_target)
    except OSError as e:
        print(f"⚠️  Failed to create work repo directory structure: {e}", file=sys.stderr)
        # Don't fail the entire operation if directory creation fails

    # Provision missing documentation (AGENTS.md, rules/) from work repo or lmer
    global_path = _default_global_path()
    if (ws / ".git").exists() and global_path.exists():
        try:
            provision_documentation(ws, work_repo_path, global_path)
        except Exception as e:
            print(f"⚠️  Failed to provision documentation: {e}", file=sys.stderr)

    # --- Optional napkin/taskdef auxiliary repos + stable home symlinks ---
    # Declared sources were already cloned LOUDLY by the resolution seam
    # above; this clean-URL pass preserves their live session helper and is
    # the sole (warn-and-continue) clone path for env-only/absent URLs — see
    # the clone_aux_repos docstring for the failure-signal split.
    napkin_repo_url = os.environ.get("LMER_NAPKIN_REPO")
    taskdef_repo_url = os.environ.get("LMER_TASKDEF_REPO")
    taskdef_ref = os.environ.get("LMER_TASKDEF_REF")
    clone_aux_repos(napkin_repo_url, taskdef_repo_url, taskdef_ref)
    for name, value in (
        ("LMER_NAPKIN_REPO", napkin_repo_url),
        ("LMER_TASKDEF_REPO", taskdef_repo_url),
    ):
        if value:
            os.environ[name] = _scrub_credentials(value)

    napkin_path = Path(os.environ.get("LMER_NAPKIN_PATH", str(work_repo_path / "napkin")))
    home = Path(os.environ.get("HOME", "/home/developer"))
    setup_napkin_and_links(
        work_repo_path, napkin_path, napkin_is_separate=bool(napkin_repo_url), home=home
    )

    try:
        _configure_host_git_credentials()
    except Exception as e:
        print(
            f"⚠️  Failed to configure host Git credentials: {_scrub_credentials(str(e))}",
            file=sys.stderr,
        )

    # Dispatch. Built-in runner tokens resolve through find_runner. Beyond
    # those, a single <name>-runner token is intercepted as a user-installed
    # harness dispatch (issue #132) ONLY when it names the harness the host
    # actually selected (LMER_HARNESS) — a missing/unmounted user runner
    # then fails loudly instead of as a bash 'command not found', while an
    # arbitrary exec command that merely ends in -runner (e.g. a repo's own
    # `test-runner` binary) still falls through to the bash path below.
    if len(cmd_tokens) == 1 and cmd_tokens[0].endswith("-runner"):
        harness = cmd_tokens[0][: -len("-runner")]
        if cmd_tokens[0] in KNOWN_HARNESS_RUNNERS:
            runner = find_runner(harness)
            if runner is None:
                print(
                    f"❌ This image has no runner for harness '{harness}' "
                    f"({harness}-runner.sh not found). Rebuild the image with a "
                    f"lmer version that includes it: lmer build",
                    file=sys.stderr,
                )
                return 3
            return dispatch_runner(runner)
        if harness == (os.environ.get("LMER_HARNESS") or "").strip().lower():
            runner = find_user_runner(harness)
            if runner is None:
                root = os.environ.get("LMER_HARNESSES_DIR", "/lmer-harnesses")
                print(
                    f"❌ No runner for harness '{harness}': not a built-in, and "
                    f"no runner.sh at {root}/{harness}/ — is the user-harness "
                    "directory present on the host (~/.lmer/harnesses) and its "
                    "manifest valid?",
                    file=sys.stderr,
                )
                return 3
            return dispatch_runner(["bash", runner])

    argv = exec_command_argv(cmd_tokens)
    os.execv(argv[0], argv)
    return 0


def exec_command_argv(cmd_tokens: list[str]) -> list[str]:
    """The argv that runs an ``--exec`` command, on both exec paths (#655).

    The rule depends only on how many tokens there are, never on what they
    contain. One token is a command line (``bash -lc "$token"``), so
    ``--exec -- 'make test && echo OK'`` works and ``--exec -- bash`` is still
    an interactive shell on a TTY. Several tokens are quoted one by one, so
    their argv boundaries survive the shell.

    The host CLI imports this for the ``--no-task``/``--no-clone`` path, which
    is why it lives here: this module may only use the stdlib.
    """
    if len(cmd_tokens) == 1:
        return ["/bin/bash", "-lc", cmd_tokens[0]]
    return ["/bin/bash", "-lc", " ".join(shlex.quote(t) for t in cmd_tokens)]


if __name__ == "__main__":
    raise SystemExit(main())
