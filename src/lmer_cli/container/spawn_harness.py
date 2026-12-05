"""spawn-harness — run a launch-configured agent as a child harness process.

The in-container half of the ``--agents`` fan-out (issue #130): the host CLI
resolves ``--agents <name,...>`` against the operator's presets file and
forwards only the resolved per-agent config into the container as
``LMER_SPAWN_AGENTS_CONFIG`` (JSON ``{name: {"env": {...}, "prompt": "..."?}}``
— the env overlay plus an optional prompt preamble folded from the preset's
args; names also listed in ``LMER_SPAWN_AGENTS``). The container-side names are
scoped away from the host input ``LMER_AGENTS`` on purpose: they are ambient to
everything in the session, and under the input name a nested ``lmer`` inherited
the outer selection (issue #283). This tool lets the orchestrating agent run one
of those agents non-interactively::

    spawn-harness sol-review --prompt-file prompt.md \\
        --env LMER_REVIEW_ON_MR=0 --output agents/sol-review.md

One invocation runs one child and blocks until it exits; the orchestrating
agent parallelizes with its own background-shell tooling. In schema 2 each
child owns a fresh execution record, created before the harness exec and
signed out after it exits. Harness-native transcript persistence stays
disabled. Children run with their harness's permission checks bypassed
(the lmer container is the security boundary; see
:class:`lmer_cli.harness.ExecProfile`).

Child environment: parent env, overlaid with the agent's preset ``env``,
overlaid with ``--env KEY=VAL`` pairs (last wins). Both fan-out pairs — the
scoped ``LMER_SPAWN_AGENTS`` / ``LMER_SPAWN_AGENTS_CONFIG`` and the host-input
``LMER_AGENTS`` / ``LMER_AGENTS_CONFIG`` — are stripped from the child, and
spawn-harness started from a child refuses to run
(:func:`refuse_nested_fanout`), and
``LMER_NONINTERACTIVE=1`` is set on every child. The rule the marker stands
for is delivered in-band, at the head of the child's prompt
(:data:`NONINTERACTIVE_NOTICE`), so a child reports a gate-worthy problem
instead of ending its turn on an unanswerable approval question whatever
harness it runs on (issue #137). The agent's own overlay
selects the harness (its ``LMER_HARNESS``, else the model hint from its
``LMER_LLM_NAME``, else the session's inherited harness — see
:func:`lmer_cli.harness.implied_harness_name`), and the effective child
env's ``LMER_LLM_NAME`` / ``LMER_REASONING_EFFORT`` become the harness's
model/effort flags (an inherited model foreign to a cross-harness child's
harness is dropped rather than passed through — see
:func:`select_harness`).

Unlike the fail-soft provisioning modules in this package, this is an
explicitly invoked tool: configuration problems fail loudly (exit 2), the
child's exit code is mirrored, and a ``--timeout`` expiry exits 124.

A child that succeeds while producing *nothing* is the one failure the exit code
cannot express: an empty, whitespace-only or stub-length answer warns on stderr
while the child's own exit code is still mirrored (#139). With ``--output`` the
captured file is re-read and footered; without it the stdout is teed and measured
as it streams, so the check no longer depends on the caller having captured
(#152). Whether prose amounts to a *complete* answer is deliberately not guessed
at — see :func:`classify_degenerate_output`. Operator-facing account of the tee
and what it changes about a pipeline: ``docs/HARNESSES.md``.

Every child is marked ``LMER_USAGE_CHILD=1``, so it writes no usage record of
its own; its usage is counted in its parent's record from the child's own
directory, ``<transcript dir>/.lmer-children/<child>/`` (#647 Q6,
:mod:`lmer_usage.children`). claude and pi children keep text mode and keep
their transcript there; codex runs in its JSON mode, which reproduces its text
output byte for byte; any other child is a ``not_collected`` row.
"""

from __future__ import annotations

import argparse
import codecs
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Optional

from lmer_cli.harness import (
    HARNESS_ENV,
    LLM_NAME_ENV,
    FANOUT_CHILD_ENV,
    NONINTERACTIVE_ENV,
    Harness,
    build_exec_argv,
    harness_for_model,
    implied_harness_name,
    known_harnesses,
    missing_credential_mounts,
)
from lmer_cli.pi_providers import ProviderConfigError, render as render_pi_registry

# Both halves of the fan-out env contract live in lmer_cli.presets (the
# host-side writer) so the writer and this consumer can never drift apart.
# The host-input pair is imported for the child strip only — nothing here
# reads it, or a child could re-admit the ambient selection (issue #283).
from lmer_cli.presets import (
    AGENTS_CONFIG_ENV,
    AGENTS_ENV,
    SPAWN_AGENTS_CONFIG_ENV,
    SPAWN_AGENTS_ENV,
)
from lmer_cli.model_aliases import expand_model_alias, load_model_aliases
from lmer_cli.mounts import CONTAINER_HOME
from lmer_cli.user_harnesses import CONTAINER_HARNESS_CACHE_DIR
from lmer_cli.util import get_bool_env
from lmer_usage import children as child_usage

#: Exit code for a child killed by ``--timeout`` (the coreutils convention).
TIMEOUT_EXIT_CODE = 124

#: Default seconds between "still running" heartbeat lines on stderr.
DEFAULT_HEARTBEAT_SECONDS = 60.0

#: How many of a child's messages ``--read`` prints unless told otherwise.
DEFAULT_READ_MESSAGES = 3

#: How many trailing stderr lines the failure footer preserves.
STDERR_TAIL_LINES = 40

#: Only the tally is kept, so this batches syscalls rather than holding an answer.
STDOUT_CHUNK_BYTES = 65536

#: The container's initial environment, as the runtime started it.
CONTAINER_ENVIRON = Path("/proc/1/environ")

#: Below this many non-whitespace-padded characters, a successful child's
#: output counts as degenerate. Deliberately low: a legitimately terse answer
#: ("no findings", 11 characters) must survive, so the floor only catches
#: stubs like "ok" or "n/a" (issue #139).
DEGENERATE_MIN_CHARS = 10

#: In-band non-interactive notice, prepended to every child prompt.
#:
#: :data:`~lmer_cli.harness.NONINTERACTIVE_ENV` marks the child *process*, but
#: an environment variable reaches no model on its own — and the ``AGENTS.md``
#: rule it keys on does not reach every child either: a claude child execs the
#: binary directly with no runner script, and Claude Code discovers only
#: ``CLAUDE.md`` natively, so nothing appends ``AGENTS.md`` to its system
#: prompt (``libexec/claude-runner.sh`` does that for full sessions). Session
#: launches get the same text from the ``prompts/non-interactive.md`` fragment;
#: children get it here, in the one channel every harness reads the same way
#: (issue #137).
NONINTERACTIVE_NOTICE = (
    "[non-interactive session] No human is attached to this run and nobody "
    "can answer a question. Do not end your turn asking for approval or "
    "confirmation: if a gate would stop you for approval you were not already "
    "given, state in your final output what you would have asked, why you "
    "stopped, and what you completed — and do not perform the gated action "
    "either. Approval the prompt below already carries is still approval."
)


def _fail(message: str) -> "SystemExit":
    print(f"❌ {message}", file=sys.stderr)
    return SystemExit(2)


def load_agents_config(environ: Dict[str, str]) -> Dict[str, dict]:
    """Parse ``LMER_SPAWN_AGENTS_CONFIG`` from ``environ``.

    Returns the ``{name: {"env": {...}}}`` mapping. Absent/empty means no
    agents were configured at launch. A malformed value is a hard error —
    the variable is machine-written by the host CLI, so damage means the
    session is misconfigured, not that the user typo'd.

    Only the scoped name is read: falling back to ``LMER_AGENTS_CONFIG``
    would re-admit exactly the ambient value the scoping removed (#283).
    """
    raw = environ.get(SPAWN_AGENTS_CONFIG_ENV, "").strip()
    if not raw:
        return {}
    try:
        config = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise _fail(f"{SPAWN_AGENTS_CONFIG_ENV} is not valid JSON: {exc}") from None
    if not isinstance(config, dict):
        raise _fail(
            f"{SPAWN_AGENTS_CONFIG_ENV} must be a JSON object, "
            f"got {type(config).__name__}"
        )
    for name, entry in config.items():
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("env", {}), dict)
            or not isinstance(entry.get("prompt", ""), str)
        ):
            raise _fail(f"{SPAWN_AGENTS_CONFIG_ENV} entry {name!r} is malformed")
    return config


def resolve_agent(name: str, config: Dict[str, dict]) -> dict:
    """Return the config entry for ``name``, failing loudly when unknown."""
    if not config:
        raise _fail(
            "No agents configured — launch the session with "
            f"--agents <name,...> (or {AGENTS_ENV}) to enable spawn-harness; "
            f"the launch forwards the resolved selection as "
            f"{SPAWN_AGENTS_CONFIG_ENV}"
        )
    if name not in config:
        available = ", ".join(sorted(config))
        raise _fail(f"Unknown agent {name!r} (available: {available})")
    return config[name]


def parse_env_pairs(pairs: list) -> Dict[str, str]:
    """Parse repeatable ``--env KEY=VAL`` arguments."""
    parsed: Dict[str, str] = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep or not key:
            raise _fail(f"--env expects KEY=VAL, got {pair!r}")
        parsed[key] = value
    return parsed


def build_child_env(
    parent_env: Dict[str, str],
    agent_env: Dict[str, str],
    extra_env: Dict[str, str],
) -> Dict[str, str]:
    """Compose the child environment (parent < agent preset < ``--env``).

    The fan-out variables are stripped so a child cannot spawn further
    children — the no-grandchildren rule is structural, not advisory. Both
    spellings go: the scoped pair this tool reads, and the host-input pair,
    which a child would otherwise carry into any ``lmer`` it runs (#283).

    ``LMER_NONINTERACTIVE`` is set last, so neither the preset overlay nor an
    ``--env`` pair can unset it: a child harness process has no human attached
    by construction (issue #137). The variable declares the fact to anything
    the child itself spawns or shells out to; what steers the child's *own*
    agent is :data:`NONINTERACTIVE_NOTICE`, carried in the prompt, because no
    environment value reaches a model's context on its own. A child that ends
    its turn on ``Shall I proceed? (yes/no)`` exits 0 with a near-empty output
    file, so the orchestrator consolidates from N-1 agents with nothing to
    show it lost one.

    ``LMER_FANOUT_CHILD`` is set last for the same reason. It stands down the
    Stop hooks that would replace the child's captured last turn (#323).
    """
    # deferred: import cost — the work_repo package adds ~50 ms to every spawn-harness start
    from work_repo import session_record
    # deferred: import cost — work_repo adds ~50 ms to every spawn-harness start
    from work_repo.usage import CHILD_ENV as USAGE_CHILD_ENV

    child = dict(parent_env)
    # The parent's launch name and goal (`lmer --name/--goal`) describe the
    # PARENT's record. A child starts through ``harness_session`` →
    # ``work session-start``, which would otherwise apply them to the child's
    # own record on schema 2 — and names exist on schema 1 too, where a child
    # shares the parent's run dir and the same start would re-name it. So
    # both go, for every child, before the overlays.
    for key in ("LMER_RUN_NAME", "LMER_RUN_GOAL"):
        child.pop(key, None)
    if session_record.schema_version(Path(child.get("LMER_WORK_REPO_PATH", "/work"))) >= 2:
        # These are one-shot launch decisions. Only a new explicit overlay
        # can select context for this independent execution.
        for key in (session_record.SOURCE_ENV, session_record.SOURCE_ACK_ENV,
                    "LMER_SESSION_IS_SOURCE", "LMER_ANSWER"):
            child.pop(key, None)
    child.update(agent_env)
    child.update(extra_env)
    for key in (
        AGENTS_ENV,
        AGENTS_CONFIG_ENV,
        SPAWN_AGENTS_ENV,
        SPAWN_AGENTS_CONFIG_ENV,
    ):
        child.pop(key, None)
    child[NONINTERACTIVE_ENV] = "1"
    child[FANOUT_CHILD_ENV] = "1"
    # Set last like the markers above: a child must never write its own record.
    child[USAGE_CHILD_ENV] = "1"
    _expand_spawn_time_model(child, extra_env)
    return child


def _expand_spawn_time_model(
    child_env: Dict[str, str], extra_env: Dict[str, str]
) -> None:
    """Expand an alias named at spawn time — and only one (issue #309).

    Scoped to ``--env LMER_LLM_NAME=<alias>`` deliberately: the routes a *launch*
    supplies have already been through the table on the host, because the host
    expands what it forwards (the session's own ``LMER_LLM_NAME``, and each agent
    preset's model in ``_resolve_agents_cli``). Expanding whatever the composed
    env happens to hold would therefore be a *second* pass on an already-resolved
    value, which a chained table turns into a different model:
    with ``big=opus,opus=claude-haiku-4-5``, ``lmer --model big`` runs ``opus``
    while its fan-out children would have run ``claude-haiku-4-5``. One value,
    one expansion, wherever it was written down.

    It happens before :func:`select_harness` reads the name, for the same reason
    the host expands before harness resolution: an unexpanded alias implies no
    harness family, so the child would run the right model on the wrong harness.

    One route is deliberately *not* covered, since "already resolved on the host"
    is not true of it: an in-container ``export LMER_LLM_NAME=<alias>`` before
    calling ``spawn-harness``. ``docs/LMER-CLI.md`` names the in-container case as
    the spawn-time ``--env`` name specifically, so the alias has to be written
    where the child's model is written.
    """
    named = extra_env.get(LLM_NAME_ENV)
    if not (named or "").strip():
        return
    aliases, warnings = load_model_aliases(child_env)
    for note in warnings:
        print(f"⚠️  spawn-harness: {note}", file=sys.stderr)
    expanded = expand_model_alias(named, aliases)
    if expanded and expanded != named:
        print(
            f"🎛️  spawn-harness: model alias {named} → {expanded}",
            file=sys.stderr,
        )
        child_env[LLM_NAME_ENV] = expanded


def _selection_overlay(
    agent_env: Dict[str, str], extra_env: Dict[str, str], child_env: Dict[str, str]
) -> Dict[str, str]:
    """The overlay :func:`select_harness` reads, carrying the expanded model.

    The harness is decided from the overlay, not the composed env, so an overlay
    still holding the alias would route the model to the session's harness. The
    value is copied from ``child_env`` rather than expanded again.
    """
    overlay = {**agent_env, **extra_env}
    if LLM_NAME_ENV in overlay and LLM_NAME_ENV in child_env:
        overlay[LLM_NAME_ENV] = child_env[LLM_NAME_ENV]
    return overlay


def select_harness(
    child_env: Dict[str, str],
    overlay_env: Dict[str, str],
    parent_env: Optional[Dict[str, str]] = None,
) -> Harness:
    """Select the child's harness and write it back into ``child_env``.

    The orchestrating session's container always carries the *parent's*
    resolved ``LMER_HARNESS``, so an inherited value must not shadow the
    agent's own configuration. The precedence (overlay ``LMER_HARNESS`` >
    model hint from the overlay's own ``LMER_LLM_NAME`` > the inherited
    parent harness > ``claude``) lives in
    :func:`lmer_cli.harness.implied_harness_name`, shared with the host
    CLI's launch-time credential-mount computation (issue #131). An unknown
    explicit name fails loudly.

    The selected name is written back to ``child_env[LMER_HARNESS]`` so the
    child process sees a value consistent with what actually runs. And when
    the agent's overlay supplies no model of its own, an *inherited*
    ``LMER_LLM_NAME`` whose family implies a harness other than a
    cross-harness child's is dropped from ``child_env``: a harness-only
    agent (``{"env": {"LMER_HARNESS": "codex"}}``) spawned from a session
    running e.g. ``LMER_LLM_NAME=fable`` must not hand the claude-family
    model to a codex child as ``--model`` (the child runs its harness's
    default model instead). A child on the session's own harness always
    keeps the model (it runs there by construction — e.g. a ``--harness
    pi`` session driving an Anthropic model via API keys), as does a model
    that implies the selected harness or implies nothing (custom registry
    names are ambiguous, never dropped). ``parent_env`` supplies the
    session's own harness for that exemption; it defaults to ``child_env``,
    which is only equivalent while the overlay carries no ``LMER_HARNESS``
    of its own — real callers pass the parent environment.
    """
    name = implied_harness_name(overlay_env, child_env)
    registry = known_harnesses()
    if name not in registry:
        known = ", ".join(sorted(registry))
        raise _fail(f"Unknown harness {name!r} for agent (known harnesses: {known})")
    if not (overlay_env.get(LLM_NAME_ENV) or "").strip():
        inherited_model = child_env.get(LLM_NAME_ENV)
        session_name = (
            ((parent_env if parent_env is not None else child_env).get(HARNESS_ENV) or "")
            .strip()
            .lower()
        )
        implied = harness_for_model(inherited_model)
        if (
            inherited_model
            and name != session_name
            and implied is not None
            and implied != name
        ):
            child_env.pop(LLM_NAME_ENV, None)
    child_env[HARNESS_ENV] = name
    return registry[name]


def restore_credential_env(
    child_env: Dict[str, str], harness: Harness, overlay: Dict[str, str]
) -> None:
    """Fill the child harness's credential variables from the container env.

    Claude Code strips ``CLAUDE_CODE_OAUTH_TOKEN`` from its shell tools, and
    ``spawn-harness`` runs from such a shell, so a claude child would silently
    fall back to the shared credentials file (issue #588). A key the preset or
    ``--env`` *overlay* sets is the caller's choice, even when blank; only the
    inherited shell layer's blank counts as stripped, since a blanked and a
    deleted variable look the same there. An unreadable source warns and
    leaves the child as it was. stderr names the variable, never its value.
    """
    missing = [
        key
        for key in harness.credential_env
        if key not in overlay and not child_env.get(key)
    ]
    if not missing:
        return
    try:
        raw = CONTAINER_ENVIRON.read_bytes()
    except OSError as exc:
        print(
            f"⚠️  spawn-harness: cannot read {CONTAINER_ENVIRON} "
            f"({exc.strerror}); {', '.join(missing)} not restored",
            file=sys.stderr,
        )
        return
    initial = {}
    for entry in raw.split(b"\0"):
        key, sep, value = entry.partition(b"=")
        if sep:
            initial[os.fsdecode(key)] = value
    for key in missing:
        if initial.get(key):
            child_env[key] = os.fsdecode(initial[key])
            print(
                f"🔑 spawn-harness: {key} taken from the container environment",
                file=sys.stderr,
            )


def apply_harness_extra_env(child_env: Dict[str, str], harness: Harness) -> None:
    """Merge the selected harness's fixed environment into the child env.

    ``Harness.extra_env`` is the harness's *fixed environment* (e.g. pi's
    ``PI_SKIP_VERSION_CHECK``, a user manifest's ``extra_env``). At session
    launch ``cli.py`` applies it for the session harness only — a fan-out
    child routed to a *different* harness execs the binary directly (no
    runner script to export it), so it must be merged here. ``setdefault``
    keeps the same lose-to-existing precedence as the launch-time env dict:
    an inherited/overlay/``--env`` value wins over the registry default.
    """
    for key, value in harness.extra_env:
        child_env.setdefault(key, value)


def prepend_user_harness_path(child_env: Dict[str, str], harness: Harness) -> None:
    """Put a user-installed child harness's install cache on the child PATH.

    Fan-out children run the harness binary directly — ``runner.sh`` (which
    owns install-if-missing for user harnesses) never runs for them. The
    documented cache convention is binaries under
    ``/lmer-harness-cache/<name>/bin`` (docs/HARNESSES.md), so prepending
    that directory makes a previously-installed user harness reachable as a
    child. If nothing is installed there the child still fails with a clear
    'command not found'. No-op for built-ins (baked into the image).
    """
    if harness.source_dir is None:
        return
    cache_bin = f"{CONTAINER_HARNESS_CACHE_DIR}/{harness.name}/bin"
    path = child_env.get("PATH", "")
    if cache_bin not in path.split(":"):
        child_env["PATH"] = f"{cache_bin}:{path}" if path else cache_bin


def prepare_pi_registry(parent_harness: str, child_env: Dict[str, str]) -> None:
    """Render pi's registry for a directly-exec'd pi child (issue #490).

    A pi child of a non-pi parent execs ``pi`` directly: ``pi-runner.sh``,
    which renders the merged registry at session start, never runs, and the
    host overlay is mounted at the side path ``models.host.json`` rather than
    pi's ``models.json``. Without this the child cannot read the host's custom
    models or the session's discovered providers. The
    parent pi case already rendered at session start, so it is left alone.

    The child's own environment is rendered, not the parent's, so a
    ``<provider>/<model>`` the child selects is validated against the registry
    it will actually use.
    """
    if parent_harness.strip().lower() == "pi":
        return
    try:
        render_pi_registry(environ=child_env)
    except ProviderConfigError as exc:
        raise _fail(f"pi model registry could not be prepared: {exc}") from None


_AGY_HOST_SEEDS = (
    (
        ".gemini/antigravity-cli/antigravity-oauth-token.host",
        ".gemini/antigravity-cli/antigravity-oauth-token",
        0o600,
    ),
    (
        ".gemini/antigravity-cli/settings.host.json",
        ".gemini/antigravity-cli/settings.json",
        0o600,
    ),
    (
        ".gemini/antigravity-cli/jetski_state.host.pbtxt",
        ".gemini/antigravity-cli/jetski_state.pbtxt",
        0o600,
    ),
    (
        ".gemini/antigravity-cli/onboarding.host.json",
        ".gemini/antigravity-cli/cache/onboarding.json",
        0o600,
    ),
    (
        ".gemini/antigravity-cli/installation_id.host",
        ".gemini/antigravity-cli/installation_id",
        0o644,
    ),
    (
        ".gemini/config/config.host.json",
        ".gemini/config/config.json",
        0o600,
    ),
    (
        ".gemini/config/mcp_config.host.json",
        ".gemini/config/mcp_config.json",
        0o644,
    ),
)

# Host-owned files whose writable copy lives in ``~/.config`` — the persistent
# ``container-home/.config`` bind shared by every session on the host. A
# seed-once copy there would freeze the first session's value for all later
# ones, so these are overwritten from the ``.host`` mount on every launch
# (mirrors ``_refresh_agy_host_file`` in ``agy-runner.sh``).
_AGY_HOST_REFRESHES = (
    (
        ".gemini/antigravity-cli/credential-user-scope.host",
        ".config/antigravity/credential-user-scope",
        0o600,
    ),
    (
        ".gemini/antigravity-cli/plugin-secrets.host.json",
        ".config/antigravity/plugin-secrets.json",
        0o600,
    ),
)


def _update_agy_json_file(
    path: Path, updater, label: str
) -> None:
    """Read, merge, and atomically rewrite a writable ``agy`` JSON config file."""
    data: dict = {}
    if path.is_file() or path.is_symlink():
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError as exc:
            print(f"⚠️  spawn-harness: failed to read {label} at {path}: {exc}", file=sys.stderr)
            return
        if raw.strip():
            try:
                parsed = json.loads(raw)
            except ValueError as exc:
                print(
                    f"⚠️  spawn-harness: invalid JSON in {label} at {path} ({exc}) — leaving untouched",
                    file=sys.stderr,
                )
                return
            if not isinstance(parsed, dict):
                print(
                    f"⚠️  spawn-harness: expected JSON object in {label} at {path} — leaving untouched",
                    file=sys.stderr,
                )
                return
            data = parsed
    updated = updater(dict(data))
    if updated == data and path.is_file():
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp.", dir=str(path.parent))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(updated, handle, indent=2)
                handle.write("\n")
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, path)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
    except OSError as exc:
        print(f"⚠️  spawn-harness: failed to update {label} at {path}: {exc}", file=sys.stderr)


def prepare_agy_config(parent_harness: str, child_env: Dict[str, str]) -> None:
    """Seed writable ``agy`` config/state/token files for non-``agy`` parents.

    Host files are mounted read-only at ``.host`` side paths because ``agy``
    saves settings via write-temp + atomic ``rename()`` (which raises EBUSY on
    single-file bind mounts). When the session parent is not ``agy``,
    ``agy-runner.sh`` never ran, so fan-out children need these writable copies
    created (plus onboarding/pre-trust state completed) before ``execv``.
    """
    if parent_harness.strip().lower() == "agy":
        return
    home = Path(
        child_env.get("HOME") or os.environ.get("HOME") or str(Path.home())
    )
    for src_rel, dst_rel, mode in _AGY_HOST_SEEDS:
        src = home / src_rel
        dst = home / dst_rel
        if not src.is_file() or dst.exists() or dst.is_symlink():
            continue
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
            os.chmod(dst, mode)
        except OSError as exc:
            print(
                f"⚠️  spawn-harness: failed to seed {dst} from {src}: {exc}",
                file=sys.stderr,
            )
    for src_rel, dst_rel, mode in _AGY_HOST_REFRESHES:
        src = home / src_rel
        dst = home / dst_rel
        if not src.is_file():
            continue
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=".tmp.", dir=str(dst.parent))
            os.close(fd)
            tmp_path = Path(tmp_name)
            try:
                shutil.copyfile(src, tmp_path)
                os.chmod(tmp_path, mode)
                os.replace(tmp_path, dst)
            except BaseException:
                tmp_path.unlink(missing_ok=True)
                raise
        except OSError as exc:
            print(
                f"⚠️  spawn-harness: failed to refresh {dst} from {src}: {exc}",
                file=sys.stderr,
            )

    def _complete_onboarding(data: dict) -> dict:
        data["consumerOnboardingComplete"] = True
        data["enterpriseOnboardingComplete"] = True
        data["onboardingComplete"] = True
        return data

    workspace = os.path.realpath(os.getcwd())

    def _prepare_settings(data: dict) -> dict:
        raw_trusted = data.get("trustedWorkspaces")
        trusted = list(raw_trusted) if isinstance(raw_trusted, list) else []
        if workspace not in trusted:
            trusted.append(workspace)
        data["trustedWorkspaces"] = trusted
        data["enableTerminalSandbox"] = False
        # Unconditional, unlike agy-runner.sh (which sets these only when unset
        # or under LMER_DANGER_ZONE=1): a fan-out child is always unattended and
        # always gets --dangerously-skip-permissions via
        # build_exec_argv(unattended=True), so nobody is there to answer a prompt.
        data["allowNonWorkspaceAccess"] = True
        data["toolPermission"] = "always-proceed"
        data.setdefault("colorScheme", "terminal")
        return data

    _update_agy_json_file(
        home / ".gemini" / "antigravity-cli" / "cache" / "onboarding.json",
        _complete_onboarding,
        "agy onboarding state",
    )
    _update_agy_json_file(
        home / ".gemini" / "antigravity-cli" / "settings.json",
        _prepare_settings,
        "agy settings",
    )


def warn_missing_credentials(
    agent_name: str, harness: Harness, parent_env: Dict[str, str]
) -> None:
    """Warn when a non-session child harness has no credential file mounted.

    The host mounts credential files for every harness the ``--agents``
    selection implies at launch (issue #131) — but a ``--env LMER_HARNESS=…``
    / ``--env LMER_LLM_NAME=…`` pair can reroute a child at spawn time to a
    harness the launch computation never saw, whose credentials were never
    mounted. Same contract as the launch-time check: a warning on stderr,
    never an error (keys-via-env harnesses can authenticate without the
    file, and a mounted file is no promise of working auth).

    The session's own harness is exempt — its credential state is the
    session's, already visible at launch.
    """
    session_name = (parent_env.get(HARNESS_ENV) or "").strip().lower()
    if harness.name == session_name:
        return
    missing = missing_credential_mounts(
        harness, lambda cred: os.path.exists(cred.container_path)
    )
    if missing:
        paths = " / ".join(cred.container_path for cred in missing)
        print(
            f"⚠️  agent {agent_name!r} runs on {harness.name} but "
            f"{paths} is not mounted — the child may fail to authenticate "
            f"(log in to {harness.name} on the host, and include it in "
            "--agents so its credentials mount)",
            file=sys.stderr,
        )


def resolve_prompt(ns: argparse.Namespace, agent: dict) -> str:
    """Resolve the child's effective prompt from the caller and the preset.

    A preset-supplied prompt (its args' ``--prompt``, folded at launch) is a
    preamble: prepended to the caller's ``--prompt``/``--prompt-file`` text,
    or used alone when the caller supplies none — a canned persona can be a
    complete task. An empty caller prompt (or none at all with no preamble)
    fails loudly.

    :data:`NONINTERACTIVE_NOTICE` leads the result, ahead of the preset's own
    preamble: the prompt is the only channel every harness reads identically,
    so it is where the "nobody can answer you" rule is guaranteed to land
    (issue #137). Emptiness is judged on the caller's and preset's text alone —
    the notice never turns an empty prompt into a valid one.
    """
    preamble = agent.get("prompt", "")
    if ns.prompt is None and ns.prompt_file is None:
        if not preamble.strip():
            raise _fail("A prompt is required: --prompt or --prompt-file")
        return f"{NONINTERACTIVE_NOTICE}\n\n{preamble}"
    if ns.prompt_file is not None:
        try:
            with open(ns.prompt_file) as handle:
                prompt = handle.read()
        except OSError as exc:
            raise _fail(f"Cannot read --prompt-file: {exc}") from None
    else:
        prompt = ns.prompt
    if not prompt.strip():
        raise _fail("The prompt is empty")
    if preamble.strip():
        prompt = f"{preamble}\n\n{prompt}"
    return f"{NONINTERACTIVE_NOTICE}\n\n{prompt}"


class _StdoutTally:
    """What a stream of stdout bytes would have said about itself as a file.

    Positions of the first and last non-whitespace character rather than a
    *count* of them: ``"a         b"`` is eleven stripped characters and two
    non-whitespace ones, and counting would call a real answer a stub. Nothing is
    buffered — an answer can be megabytes and none of it is needed to decide
    whether there is one — and decoding is incremental so a multi-byte character
    split across reads is still one character.
    """

    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.total = 0
        self._first: Optional[int] = None
        self._last: Optional[int] = None
        #: EOF reached and decoder flushed. Until then the counters are a prefix,
        #: and a verdict off a prefix is worse than none.
        self.done = False

    def feed(self, chunk: bytes) -> None:
        self._account(self._decoder.decode(chunk))

    def finish(self) -> None:
        """Flush the decoder — a truncated final sequence is still a character."""
        self._account(self._decoder.decode(b"", final=True))
        self.done = True

    def _account(self, text: str) -> None:
        if not text:
            return
        lstripped = text.lstrip()
        if lstripped:
            if self._first is None:
                self._first = self.total + (len(text) - len(lstripped))
            self._last = self.total + len(text.rstrip()) - 1
        self.total += len(text)

    @property
    def stripped(self) -> int:
        if self._first is None or self._last is None:
            return 0
        return self._last - self._first + 1


def _write_stdout_bytes(data: bytes) -> None:
    """Forward the child's bytes to our stdout, unchanged.

    Bytes, so the tee cannot re-encode somebody's answer in passing. The text
    fallback is for a captured ``sys.stdout`` with no ``buffer`` (pytest).
    """
    stream = getattr(sys.stdout, "buffer", None)
    if stream is None:
        sys.stdout.write(data.decode("utf-8", errors="replace"))
    else:
        stream.write(data)
    sys.stdout.flush()


def _abandon_stdout() -> None:
    """Point our stdout at ``/dev/null`` once its reader has gone.

    CPython flushes the standard streams at interpreter shutdown, and a flush
    that raises there exits **120**, replacing the child's exit code that this
    tool promises to mirror (measured: child 0, wrapper 120). A captured stdout
    with no descriptor behind it has no such flush to fail.
    """
    try:
        target = os.open(os.devnull, os.O_WRONLY)
    except OSError:
        return
    try:
        os.dup2(target, sys.stdout.fileno())
    except (OSError, ValueError, AttributeError):
        pass
    finally:
        os.close(target)


def _pump_stdout(stream, tally: "_StdoutTally") -> None:
    """Tee the child's stdout: every byte forwarded, and counted on the way.

    ``read1`` rather than ``read``, so a finished answer is not held until the
    buffer fills or the child exits.

    **Reading never stops, even when forwarding fails.** With a pipe between the
    child and our stdout, we are its only reader: an exception here leaves the
    child blocked once the 64 KiB buffer fills, and ``--timeout`` has no default,
    so the hang is unbounded while the heartbeat reports a healthy run. Both
    exception families are caught because they are two doors to the same place —
    a dead descriptor raises ``OSError``, a closed stream object ``ValueError`` —
    and an escape would skip :func:`_abandon_stdout`.
    """
    dropped = False
    try:
        for chunk in iter(lambda: stream.read1(STDOUT_CHUNK_BYTES), b""):
            tally.feed(chunk)
            if dropped:
                continue
            try:
                _write_stdout_bytes(chunk)
            except (OSError, ValueError) as exc:
                dropped = True
                print(
                    f"⚠️  spawn-harness: cannot forward the child's stdout "
                    f"({exc}) — still draining it so the child can finish, but "
                    "its output is no longer being passed through",
                    file=sys.stderr,
                )
                _abandon_stdout()
        tally.finish()
    finally:
        try:
            stream.close()
        except OSError:
            pass


def _pump_stderr(stream, tail: "deque") -> None:
    """Pass the child's stderr through to ours, keeping a tail for the
    failure footer."""
    for raw in iter(stream.readline, b""):
        line = raw.decode("utf-8", errors="replace")
        sys.stderr.write(line)
        tail.append(line)
    stream.close()


def _failure_footer(handle, reason: str, tail: "deque") -> None:
    """Append a machine-spottable failure record to the output file.

    A dead child would otherwise leave an empty/partial output file whose
    only failure signal is our exit code — the actual error lives in the
    child's stderr, which the orchestrator's background shell may never
    surface. (Field finding from the first real multi-agent review run.)
    """
    handle.write(f"\n---\n[spawn-harness] child FAILED: {reason} — ")
    handle.write("output above may be empty or partial\n")
    # Snapshot before iterating: the pump thread may still be appending (a
    # grandchild holding the stderr pipe open past the kill outlives the
    # 5s pump join), and iterating a mutating deque raises RuntimeError.
    # list(deque) is atomic under the GIL.
    tail = list(tail)
    if tail:
        handle.write("[spawn-harness] stderr tail:\n")
        handle.writelines(tail)


def _write_failure_footer(
    handle, reason: str, tail: "deque", output: Optional[str] = None
) -> None:
    """Write the failure footer, warning instead of raising when it cannot.

    Every caller is past the child's exit, and :func:`run_child` mirrors that
    exit code — the one contract ``spawn-harness`` promises its callers. On a
    full or read-only filesystem, letting our own inability to write a note
    escape would replace the code the caller needs (a timeout's
    :data:`TIMEOUT_EXIT_CODE`, a failed child's own code) with a traceback from
    the harness, on exactly the paths where an accurate code matters most
    (issue #151). So the failure is reported the same way
    :func:`warn_degenerate_output` reports its own: a stderr warning, which the
    orchestrating agent's background shell surfaces, and an unchanged exit code.

    The ``flush()`` is part of the guard, not an afterthought: writes into a
    buffered handle frequently succeed while the filesystem is full, and the
    ``ENOSPC`` surfaces only when the buffer drains. Flushing here catches it
    where it can still be absorbed.
    """
    try:
        _failure_footer(handle, reason, tail)
        handle.flush()
    except OSError as exc:
        where = f" to {output}" if output else ""
        print(
            f"⚠️  spawn-harness: cannot append the failure footer{where}: {exc}",
            file=sys.stderr,
        )


def _close_output(handle, output: Optional[str] = None) -> None:
    """Close the captured-output handle, warning instead of raising.

    The tail end of :func:`_write_failure_footer`'s reasoning: a buffered
    handle can hold a doomed write until ``close()`` flushes it, so an
    unguarded close would clobber the mirrored exit code one line after the
    footer guard saved it.
    """
    try:
        handle.close()
    except OSError as exc:
        where = f" {output}" if output else ""
        print(
            f"⚠️  spawn-harness: cannot close --output{where}: {exc}",
            file=sys.stderr,
        )


def classify_degenerate_output(content: str) -> Optional[str]:
    """Return why ``content`` is unusable as a child's answer, else ``None``.

    A child that *dies* announces itself through its exit code and the failure
    footer. A child that exits 0 having produced nothing useful announces
    nothing at all: the orchestrator consolidates from N-1 agents and only the
    output file's size hints that a result went missing (issue #139, the shape
    observed in #137). This classifier is the detection half of the warning —
    pure, so the same signals can be asserted directly.

    Three signals, cheapest first: an empty file, whitespace-only content, and
    content below :data:`DEGENERATE_MIN_CHARS`. All three are properties of the
    bytes, not of what the child meant — a file with nothing in it is missing an
    answer whatever the child was thinking.

    **Deliberately absent: any judgment of whether prose is a complete answer.**
    #137's child halted by asking permission, and earlier versions of this
    function tried to catch that shape by matching the last line (approval
    phrases, ``(y/n)`` spellings, a terminal ``?``, graded by output length).
    Every variant reduced to guessing intent from phrasing, and a child can halt
    for any number of reasons, phrased any number of ways — an open question with
    no yes/no framing, or no question at all. Nothing separates a halt from a
    legitimately terse answer structurally: ``Do you want me to apply the
    patch?`` (34 characters, a halt) and ``Looks fine. Should we also check the
    retry path?`` (47, an answer) are the same shape at the same size. The
    harness's own result envelope does not settle it either — a model that stops
    to ask still ends its turn normally and reports success — so the question is
    a judgment about content, which needs a model rather than a heuristic. See
    issue #153; #138 covers the hook-side session signal.
    """
    return classify_degenerate_counts(len(content), len(content.strip()))


def classify_degenerate_counts(
    total_chars: int, stripped_chars: int, noun: str = "output file"
) -> Optional[str]:
    """The same three signals, expressed as counts (issue #152).

    One rule set for both callers — a finished file and a stream being counted
    (:class:`_StdoutTally`) — so the verdict cannot depend on whether the caller
    remembered ``--output``. *stripped_chars* is ``len(content.strip())``: the
    distance between the outermost non-whitespace characters, not a count of
    them. *noun* names what was inspected.
    """
    if total_chars == 0:
        return f"{noun} is empty"
    if stripped_chars == 0:
        return f"{noun} is whitespace only"
    if stripped_chars < DEGENERATE_MIN_CHARS:
        return (
            f"output is {stripped_chars} characters, below the "
            f"{DEGENERATE_MIN_CHARS}-character floor"
        )
    return None


def _degenerate_footer(handle, reason: str) -> None:
    """Append the exited-0-with-nothing-usable record to the output file.

    A marker of its own: the child's exit code genuinely was 0, and an
    orchestrator scanning for ``child FAILED`` must be able to tell "the agent
    died" from "the agent returned nothing". No stderr tail either — a healthy
    child's diagnostics say nothing about why its answer is missing, and the
    footer's job is to keep the file readable, not to reprint noise.
    """
    handle.write(f"\n---\n[spawn-harness] child produced NO USABLE OUTPUT: {reason} — ")
    handle.write("the child exited 0, so this is a dropped result, not a failure\n")


def _recovery(reader: Optional[str]) -> str:
    """What the parent can do about a missing result: the child's
    earlier messages may hold it, so reading them comes before a re-run."""
    if reader:
        return (f"its earlier messages may hold the findings: read them with "
                f"`{reader}` before you re-run the agent or drop it from the "
                "consolidation explicitly")
    return "re-run the agent or drop it from the consolidation explicitly"


def warn_degenerate_output(
    agent_name: str, output: str, reader: Optional[str] = None,
) -> Optional[str]:
    """Warn when a successfully exited child's ``output`` file is degenerate.

    Reads the captured file back, classifies it, and — on a hit — prints a
    stderr warning in the same family as the heartbeat and credential lines
    (the orchestrating agent's background shell surfaces stderr; a footer
    alone would only be found by opening the file) and appends the footer.
    Returns the reason, or ``None`` when the output looks usable. The exit code
    is the caller's business and stays the child's own: a fan-out that treated
    a terse answer as a hard failure would be worse than the bug this catches.

    Only the byte-level signals in :func:`classify_degenerate_output` reach
    here; a file with real content in it is left alone, however that content
    reads. An unreadable output file is not a degenerate child either — that is
    our own I/O problem, so it warns and returns ``None`` rather than accusing
    the agent.
    """
    try:
        with open(output, encoding="utf-8", errors="replace") as handle:
            content = handle.read()
    except OSError as exc:
        print(
            f"⚠️  spawn-harness: cannot re-read --output {output} to check "
            f"agent {agent_name!r}'s result: {exc}",
            file=sys.stderr,
        )
        return None
    reason = classify_degenerate_output(content)
    if reason is None:
        return None
    print(
        f"⚠️  spawn-harness: agent {agent_name!r} exited 0 but produced no "
        f"usable output — {reason} ({output}); the result is missing, not empty "
        f"by choice — {_recovery(reader)}",
        file=sys.stderr,
    )
    # Guarded rather than left to propagate: the child has already exited 0 and
    # run_child mirrors that code, so failing to write a note must not become a
    # changed exit status. Same contract as _write_failure_footer, reached
    # through its own `with open(...)` because this footer appends by path
    # rather than through run_child's still-open handle.
    try:
        with open(output, "a", encoding="utf-8") as handle:
            _degenerate_footer(handle, reason)
    except OSError as exc:
        print(
            f"⚠️  spawn-harness: cannot append the no-usable-output footer to "
            f"{output}: {exc}",
            file=sys.stderr,
        )
    return reason


def warn_degenerate_stream(
    agent_name: str, tally: "_StdoutTally", reader: Optional[str] = None,
) -> Optional[str]:
    """Warn when an *uncaptured* child exited 0 having streamed nothing usable.

    No footer, for want of a file to put one in; the warning says so. The exit
    code stays the child's own, as on the captured path.
    """
    if not tally.done:
        # The counters are a prefix, and judging a prefix would report "the result
        # is missing" about a child that answered in full — the inverse of the
        # failure this check exists to catch.
        print(
            f"⚠️  spawn-harness: agent {agent_name!r} exited 0 but its stdout "
            "was still being drained, so the no-usable-output check was skipped",
            file=sys.stderr,
        )
        return None
    reason = classify_degenerate_counts(tally.total, tally.stripped, noun="stdout")
    if reason is None:
        return None
    print(
        f"⚠️  spawn-harness: agent {agent_name!r} exited 0 but produced no "
        f"usable output — {reason}; the result is missing, not empty by choice "
        f"— {_recovery(reader)} (no --output was given, so there is no file to mark)",
        file=sys.stderr,
    )
    return reason


#: Bounded: a blocked write on our own stdout must not become a hung wrapper.
PUMP_JOIN_SECONDS = 5


def _start_pump(target, stream, sink) -> "threading.Thread":
    """Start one daemon pump thread over *stream*."""
    thread = threading.Thread(target=target, args=(stream, sink), daemon=True)
    thread.start()
    return thread


def _join_pumps(pumps: list) -> None:
    """Drain every pump, each within its own bound.

    One helper because three exit paths need it and forgetting one fails silently
    — a truncated tail, or a verdict read off a prefix.
    """
    for pump in pumps:
        pump.join(timeout=PUMP_JOIN_SECONDS)


def _kill_process_group(proc: "subprocess.Popen") -> None:
    """SIGKILL the child's whole process group and reap it."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        proc.kill()
    proc.wait()


def _raise_sigterm(signum, frame) -> None:
    """SIGTERM → SystemExit(143) so the wait loop's cleanup path runs."""
    raise SystemExit(128 + signum)


#: The file a captured child writes its final answer to, in its capture dir.
LAST_MESSAGE_NAME = "last-message"


@dataclass
class ChildUsage:
    """One child's usage record (#647 Q6).

    The child owns ``root/<child_session>/`` (:mod:`lmer_usage.children`):
    its manifest, and its transcript when ``transcript_dir`` is set (the
    harness's transcript dir; text output stays untouched). ``directory`` is a
    private temporary directory, set only when the child runs in its harness's
    JSON mode: its stdout is then read through a pipe and turned back into the
    text its text mode prints. ``rows`` are what the manifest records.
    """

    harness: str
    agent: str
    child_session: str
    root: Path
    model: Optional[str] = None
    directory: Optional[str] = None
    transcript_dir: Optional[Path] = None
    rows: list = field(default_factory=list)

    @property
    def capturing(self) -> bool:
        return self.directory is not None

    @property
    def keeps_transcript(self) -> bool:
        return self.transcript_dir is not None

    @property
    def child_dir(self) -> Path:
        return self.root / self.child_session

    @property
    def last_message(self) -> Optional[str]:
        return os.path.join(self.directory, LAST_MESSAGE_NAME) if self.directory else None


def harness_session_dir(harness: Harness) -> Optional[Path]:
    """Where *harness* writes transcripts for this process's ``HOME``.

    The registry declares the container path; the harness itself resolves it
    from ``HOME``, which is the same place in a session container.
    """
    if not harness.session_dir:
        return None
    declared = Path(harness.session_dir)
    try:
        return Path.home() / declared.relative_to(CONTAINER_HOME)
    except ValueError:
        return declared


def _pump_capture(stream, capture) -> None:
    """Feed a captured child's stdout to its parser as it arrives
    (:func:`lmer_usage.children.stream`), so the stream is never held whole.

    A parser failure stops the parsing, never the read, so the child is never
    left blocked on a full pipe (the hazard :func:`_pump_stdout` documents).
    """
    try:
        failed = False
        for chunk in iter(lambda: stream.read1(STDOUT_CHUNK_BYTES), b""):
            if failed:
                continue
            try:
                capture.feed(chunk)
            except Exception as exc:  # the pipe must keep draining whatever the parser does
                print(f"⚠️  spawn-harness: cannot parse the child's output: {exc}", file=sys.stderr)
                failed = True
    finally:
        try:
            stream.close()
        except OSError:
            pass


def _read_last_message(path: str) -> Optional[bytes]:
    try:
        return Path(path).read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        print(f"⚠️  spawn-harness: cannot read the child's final message: {exc}", file=sys.stderr)
        return None


def _deliver_captured(
    usage: ChildUsage, child_session: str, capture, handle, tally, drained: bool,
    output: Optional[str],
) -> None:
    """Deliver a captured child's text where its stdout would have gone.

    The text is rebuilt from the JSON output; output that does not parse is
    passed through raw, so a parse failure never loses the child's answer.
    """
    result = capture.finish(
        _read_last_message(usage.last_message),
        model=usage.model, agent=usage.agent, child_session=child_session,
    )
    usage.rows = result.rows
    data = result.text
    if data is None:
        data = capture.raw
        if data is None:
            data = b""
            print(f"⚠️  spawn-harness: the child's output was not JSON events and exceeded "
                  f"{child_usage.RAW_LIMIT} bytes; it cannot be passed through", file=sys.stderr)
    if handle is not None:
        try:
            handle.flush()
            handle.buffer.write(data)
            handle.flush()
        except OSError as exc:
            print(
                f"⚠️  spawn-harness: cannot write the child's answer to --output {output}: {exc}",
                file=sys.stderr,
            )
        return
    try:
        _write_stdout_bytes(data)
    except (OSError, ValueError) as exc:
        print(f"⚠️  spawn-harness: cannot forward the child's stdout ({exc})", file=sys.stderr)
        _abandon_stdout()
    tally.feed(data)
    if drained:
        tally.finish()


def _child_manifest(usage: ChildUsage, parent_session: Optional[str], rows: list) -> dict:
    return {
        "parent_session": parent_session, "child_session": usage.child_session,
        "harness": usage.harness, "agent": usage.agent, "model": usage.model,
        "transcript": usage.keeps_transcript, "rows": rows,
    }


def _start_child_record(usage: ChildUsage, parent_session: Optional[str]) -> None:
    """Create the child's directory before it runs: a claude child's transcript
    is recognised as a child's by it while still in the parent's dir."""
    try:
        child_usage.write_manifest(usage.child_dir, _child_manifest(usage, parent_session, []))
    except (OSError, ValueError) as exc:
        print(f"⚠️  spawn-harness: cannot record the child's usage: {exc}", file=sys.stderr)


def _finish_child_record(usage: ChildUsage, parent_session: Optional[str]) -> None:
    """Gather the child's transcript and record its rows; warn, never raise."""
    rows = usage.rows
    if usage.keeps_transcript:
        rows = []
        if usage.harness == "claude":
            try:
                child_usage.move_transcript(usage.transcript_dir, usage.child_session, usage.child_dir)
            except OSError as exc:
                print(f"⚠️  spawn-harness: cannot move the child's transcript: {exc}", file=sys.stderr)
    elif not rows:
        reason = (
            "usage capture did not complete" if usage.capturing
            else child_usage.unsupported_reason(usage.harness)
        )
        rows = [child_usage.not_collected_row(
            harness=usage.harness, model=usage.model, agent=usage.agent,
            child_session=usage.child_session, reason=reason,
        )]
    try:
        child_usage.write_manifest(usage.child_dir, _child_manifest(usage, parent_session, rows))
    except (OSError, ValueError) as exc:
        print(f"⚠️  spawn-harness: cannot record the child's usage: {exc}", file=sys.stderr)


def _reader_for(usage: Optional[ChildUsage]) -> Optional[str]:
    """The ``--read`` command for a child whose transcript is kept, else ``None``."""
    if usage is None or not usage.keeps_transcript or usage.harness not in child_usage.READABLE:
        return None
    return read_command(usage.child_session)


def run_child(
    argv: list,
    child_env: Dict[str, str],
    output: Optional[str],
    timeout: Optional[float],
    heartbeat: float = DEFAULT_HEARTBEAT_SECONDS,
    agent_name: str = "child",
    usage: Optional[ChildUsage] = None,
) -> int:
    """Run the child process, capturing stdout to ``output`` when given.

    Without ``--output`` the child's stdout flows to ours; stderr always
    passes through for diagnosis (and its tail is appended to the output
    file as a failure footer when the child dies, so a failed agent's
    output file explains itself). While the child runs, a heartbeat line is
    printed to stderr every ``heartbeat`` seconds (0 disables) — harnesses
    buffer their final answer, so the output file staying empty says
    nothing about liveness. A child that exits 0 having written nothing
    usable is warned about instead (see :func:`warn_degenerate_output`);
    ``agent_name`` only names the child in that warning. Returns the
    child's exit code — a signal-killed
    child maps to the shell convention ``128 + N``, a ``--timeout`` expiry
    to :data:`TIMEOUT_EXIT_CODE`. The child gets its own session so a
    timeout kill takes its whole process group down with it (a surviving
    grandchild could keep writing the output file after we report it
    final) — which also detaches it from terminal signal delivery, so an
    interrupted wrapper (operator Ctrl-C, orchestrator cancelling the
    fan-out with SIGTERM) performs the same group kill before exiting
    ``128 + N``: a cancelled fan-out must not leave the child running to
    natural completion, still writing an output file the orchestrator
    believes is final. An unwritable output path, a missing harness binary,
    or an oversized argv fail loudly (exit 2) like every other
    configuration problem — but once the child has run, the mirrored code
    wins over our own I/O trouble: a footer or close we cannot complete
    warns and leaves the code alone (:func:`_write_failure_footer`).

    With ``usage``, the child is named ``usage.child_session`` (its schema-2
    uid too), its directory is created before it runs, and its manifest is
    completed once it has run (:mod:`lmer_usage.children`). A capturing
    ``usage`` reads the child's JSON stdout through a pipe and delivers the
    rebuilt text, to ``output`` or our stdout, before any footer, on every exit
    path.
    """
    # deferred: import cost — the work_repo package adds ~50 ms to every spawn-harness start
    from work_repo import session_record

    parent_session = os.environ.get("LMER_SESSION_ID")
    own_session = session_record.schema_version(
        Path(child_env.get("LMER_WORK_REPO_PATH", "/work"))
    ) >= 2
    if own_session:
        child_env = dict(child_env)
        supplied = json.loads(child_env.get(session_record.METADATA_ENV, "{}"))
        metadata = session_record.compose_launch_metadata(
            supplied, harness=child_env.get("LMER_HARNESS"),
            model=child_env.get(LLM_NAME_ENV),
            effort=child_env.get("LMER_REASONING_EFFORT"),
            config={"agent": agent_name, "unattended": True},
        )
        metadata["parent"] = session_record.scrub_metadata(supplied)
        metadata["uid"] = usage.child_session if usage else uuid.uuid4().hex
        # Only the child exec trampoline can report the actual harness PID.
        for key in ("pid", "started_at", "execution_hostname",
                    "source_session_uid", "unsigned_source_acknowledged"):
            metadata.pop(key, None)
        child_env["LMER_SESSION_ID"] = metadata["uid"]
        child_env[session_record.METADATA_ENV] = json.dumps(metadata)
        argv = [sys.executable, "-m", "lmer_cli.container.harness_session", "exec", *argv]
    child_session = usage.child_session if usage else uuid.uuid4().hex
    capturing = usage is not None and usage.capturing
    reader = _reader_for(usage)
    proc = None
    try:
        stdout = open(output, "w") if output else None
    except OSError as exc:
        raise _fail(f"Cannot write --output: {exc}") from None
    stderr_tail: deque = deque(maxlen=STDERR_TAIL_LINES)

    def child_error(line: str) -> None:
        # What text mode would have printed on stderr (lmer_usage.children.CodexStream).
        sys.stderr.write(line + "\n")
        stderr_tail.append(line + "\n")

    capture = child_usage.stream(usage.harness, on_error=child_error) if capturing else None
    # Uncaptured runs are teed rather than inherited (issue #152), so the
    # degenerate-output check applies with or without --output.
    tally = None if stdout else _StdoutTally()
    # One list, one join helper: a stream some exit path forgets is a child
    # writing into a buffer nobody reads.
    pumps: list = []

    def deliver() -> None:
        # The capture pump is last in ``pumps``; alive means a prefix.
        _deliver_captured(
            usage, child_session, capture, stdout, tally,
            not pumps[-1].is_alive(), output,
        )

    try:
        if usage is not None:
            _start_child_record(usage, parent_session)
        try:
            proc = subprocess.Popen(
                argv,
                env=child_env,
                stdin=subprocess.DEVNULL,
                stdout=stdout if stdout and not capturing else subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            if usage is not None:
                # Nothing ran, so nothing is owed to the parent's record.
                shutil.rmtree(usage.child_dir, ignore_errors=True)
            raise _fail(f"Cannot run {argv[0]!r}: {exc}") from None
        pumps.append(_start_pump(_pump_stderr, proc.stderr, stderr_tail))
        if capturing:
            pumps.append(_start_pump(_pump_capture, proc.stdout, capture))
        elif tally is not None:
            pumps.append(_start_pump(_pump_stdout, proc.stdout, tally))
        try:
            # SIGTERM's default handler would exit without unwinding — map it
            # to SystemExit so the interrupt cleanup below runs. Restored on
            # exit; unavailable outside the main thread (embedded callers).
            previous_sigterm = signal.signal(signal.SIGTERM, _raise_sigterm)
        except ValueError:
            previous_sigterm = None
        started = time.monotonic()
        timed_out = False
        try:
            while True:
                elapsed = time.monotonic() - started
                remaining = None if timeout is None else timeout - elapsed
                if remaining is not None and remaining <= 0:
                    timed_out = True
                    break
                tick = heartbeat if heartbeat > 0 else remaining
                if tick is not None and remaining is not None:
                    tick = min(tick, remaining)
                try:
                    code = proc.wait(timeout=tick)
                    break
                except subprocess.TimeoutExpired:
                    if heartbeat > 0:
                        print(
                            f"⏳ spawn-harness: child still running "
                            f"({time.monotonic() - started:.0f}s elapsed)",
                            file=sys.stderr,
                        )
        except BaseException as exc:
            _kill_process_group(proc)
            _join_pumps(pumps)
            print("❌ spawn-harness interrupted — child killed", file=sys.stderr)
            if capturing:
                deliver()
            if stdout:
                # Narrow on purpose: only the footer write is guarded, so the
                # OSError it may raise is absorbed while the interrupt itself
                # keeps unwinding below.
                _write_failure_footer(
                    stdout, "spawn-harness interrupted", stderr_tail, output
                )
            if isinstance(exc, KeyboardInterrupt):
                raise SystemExit(128 + signal.SIGINT) from None
            raise
        finally:
            if previous_sigterm is not None:
                signal.signal(signal.SIGTERM, previous_sigterm)
        if timed_out:
            _kill_process_group(proc)
            print(f"❌ Child timed out after {timeout:g}s", file=sys.stderr)
        _join_pumps(pumps)
        if capturing:
            deliver()
        if timed_out:
            if stdout:
                _write_failure_footer(
                    stdout, f"timed out after {timeout:g}s", stderr_tail, output
                )
            return TIMEOUT_EXIT_CODE
        code = code if code >= 0 else 128 - code
        if stdout:
            if code != 0:
                _write_failure_footer(stdout, f"exit code {code}", stderr_tail, output)
            else:
                # Close our write handle before the degenerate check re-reads
                # and appends through a second handle — the child's own writes
                # went straight to the fd, but interleaving two handles on one
                # file is a trap not worth leaving open.
                _close_output(stdout, output)
                stdout = None
                warn_degenerate_output(agent_name, output, reader)
        elif tally is not None and code == 0:
            # Same check on the streamed answer. Only for a clean exit: a
            # non-zero code already announced the failure, and a killed child's
            # silence is explained by the kill.
            warn_degenerate_stream(agent_name, tally, reader)
        return code
    finally:
        if stdout:
            _close_output(stdout, output)
        if usage is not None and proc is not None:
            _finish_child_record(usage, parent_session)
        if own_session and proc is not None:
            # The wrapper has waited for (or killed/reaped) the exec'd harness.
            # Teardown is a helper of that execution and inherits its UID.
            try:
                subprocess.run(
                    [sys.executable, "-m", "lmer_cli.container.harness_session", "end"],
                    env=child_env, stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, timeout=180, check=True,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                print(f"⚠️  child session-end failed: {exc}", file=sys.stderr)


def _parent_pid(pid: int) -> Optional[int]:
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return int(fields[1])
    except (OSError, IndexError, ValueError):
        return None


def _started_as_fanout_child(pid: int) -> bool:
    """Whether *pid* was started with the fan-out marker set.

    ``/proc/<pid>/environ`` is the environment the process was exec'd with,
    which no other process can rewrite, so a grandchild that clears the marker
    in its own environment cannot clear it from the child above it. An
    environment this process may not read (another user's process) counts as
    unmarked.
    """
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return False
    prefix = FANOUT_CHILD_ENV.encode() + b"="
    for entry in raw.split(b"\0"):
        if entry.startswith(prefix):
            value = entry[len(prefix):].decode(errors="replace")
            return get_bool_env(FANOUT_CHILD_ENV, env={FANOUT_CHILD_ENV: value})
    return False


def fanout_child_ancestor(pid: Optional[int] = None) -> Optional[int]:
    """The pid of the nearest process at or above *pid* (default: this
    process's parent) that spawn-harness started as a fan-out child, or ``None``.

    The test is the marker :func:`build_child_env` puts in the environment
    each child is exec'd with, read from the ancestor's own ``/proc`` entry;
    nothing about how a process's command line is phrased counts. A fan-out
    child stays above everything it starts directly. Two things escape: a
    process the child detaches first (double fork, ``setsid -f``) is
    reparented away from it, and a child that replaces itself (``exec``) with
    a process that lacks the marker no longer carries it.
    """
    current = os.getppid() if pid is None else pid
    seen = set()
    while current and current > 1 and current not in seen:
        seen.add(current)
        if _started_as_fanout_child(current):
            return current
        current = _parent_pid(current)
    return None


def refuse_nested_fanout(environ: Dict[str, str]) -> None:
    """Fail when this spawn-harness runs inside a fan-out child.

    A child's usage is counted only for the session that spawned it, so a
    grandchild would go uncounted; the operator wants nested fan-out off.
    The env strip in :func:`build_child_env` already leaves a child no agents
    to run, but only by accident of configuration, and a child can set an env
    var back. The marker is checked in this process's environment first,
    then in its ancestors' (:func:`fanout_child_ancestor`), which catches a
    child that clears the marker and runs spawn-harness itself.
    """
    if get_bool_env(FANOUT_CHILD_ENV, env=environ):
        why = f"{FANOUT_CHILD_ENV} is set"
    else:
        ancestor = fanout_child_ancestor()
        if ancestor is None:
            return
        why = f"process {ancestor} above it was started with {FANOUT_CHILD_ENV} set"
    raise _fail(
        f"nested fan-out is disabled: this spawn-harness runs inside a fan-out "
        f"child ({why}). Only the session that was launched with --agents "
        "can start children; report what you would have delegated instead."
    )


def read_command(child_session: str) -> str:
    """The command that reads *child_session*'s messages."""
    return f"spawn-harness --read {child_session}"


def _children_roots() -> list:
    roots = []
    for harness in known_harnesses().values():
        root = child_usage.children_root(harness_session_dir(harness)) if harness.session_dir else None
        if root is not None and root not in roots:
            roots.append(root)
    roots.append(child_usage.children_root(None))
    return roots


def read_child(target: str, count: Optional[int]) -> int:
    """Print the text of a child's last *count* messages (``None``: all).

    For a parent whose child's result file is not its findings: a reply to an
    outside Stop hook, or a short closing line after the real answer.
    Only the child's own words leave the transcript, never its tool calls,
    tool results or the files it read, so the parent's context grows by what
    it asked for and no more.
    """
    directory, manifest = child_usage.find_child(
        _children_roots(), target, parent_session=os.environ.get("LMER_SESSION_ID"),
    )
    if directory is None:
        raise _fail(
            f"no fan-out child {target!r}: name a child id from spawn-harness's "
            "start line, or an agent this session has run"
        )
    harness, child = manifest.get("harness") or "unknown", directory.name
    if harness not in child_usage.READABLE or not manifest.get("transcript"):
        print(
            f"❌ child {child} (agent {manifest.get('agent')!r}) ran on {harness}, "
            "which keeps no transcript to read: its final message, in its "
            "--output file or the stdout you captured, is all there is",
            file=sys.stderr,
        )
        return 1
    texts, total = child_usage.messages(harness, directory, limit=count)
    if not texts:
        print(f"⚠️  child {child} (agent {manifest.get('agent')!r}) has written no "
              "message yet", file=sys.stderr)
        return 1
    shown = len(texts)
    print(f"[spawn-harness] child {child} (agent {manifest.get('agent')!r}): last "
          f"{shown} of {total} message(s)" + (
              "; --messages N shows more, --messages 0 all" if shown < total else ""))
    for index, text in enumerate(texts, start=total - shown + 1):
        print(f"\n--- message {index} of {total} ---\n{text.rstrip()}")
    return 0


def _list_agents(config: Dict[str, dict]) -> None:
    if not config:
        print("No agents configured (launch with --agents <name,...>)")
        return
    for name in sorted(config):
        env = config[name].get("env", {})
        # Same selection path as a real spawn (parent = our environment),
        # so the listing never disagrees with what would actually run.
        harness = select_harness(
            build_child_env(dict(os.environ), env, {}), env, dict(os.environ)
        )
        model = env.get(LLM_NAME_ENV, "")
        summary = f"harness={harness.name}" + (f" model={model}" if model else "")
        if config[name].get("prompt", "").strip():
            summary += " prompt=preset"
        print(f"{name}  ({summary})")


def main(argv: Optional[list] = None) -> None:
    parser = argparse.ArgumentParser(
        prog="spawn-harness",
        description=(
            "Run a launch-configured agent (--agents preset) as a "
            "non-interactive child harness process"
        ),
    )
    parser.add_argument(
        "agent", nargs="?", help="Agent name from LMER_SPAWN_AGENTS_CONFIG"
    )
    prompt_group = parser.add_mutually_exclusive_group()
    prompt_group.add_argument("--prompt", help="Prompt text for the child")
    prompt_group.add_argument("--prompt-file", help="File containing the prompt")
    parser.add_argument(
        "--output", help="Write the child's stdout to this file (default: our stdout)"
    )
    parser.add_argument(
        "--env",
        action="append",
        default=[],
        metavar="KEY=VAL",
        help="Extra child environment (repeatable; overrides the agent's preset env)",
    )
    parser.add_argument(
        "--timeout", type=float, help="Kill the child after this many seconds (exit 124)"
    )
    parser.add_argument(
        "--heartbeat",
        type=float,
        default=DEFAULT_HEARTBEAT_SECONDS,
        help=(
            "Seconds between 'still running' lines on stderr while the child "
            f"works (default {DEFAULT_HEARTBEAT_SECONDS:g}; 0 disables)"
        ),
    )
    parser.add_argument(
        "--list", action="store_true", help="List the configured agents and exit"
    )
    parser.add_argument(
        "--read", metavar="CHILD",
        help=(
            "Print the text of a finished, failed or still-running child's last "
            "messages and exit: CHILD is the id on its start line, or an agent "
            "name for that agent's latest child (claude and pi only)"
        ),
    )
    parser.add_argument(
        "--messages", type=int, default=DEFAULT_READ_MESSAGES, metavar="N",
        help=f"With --read: how many messages (default {DEFAULT_READ_MESSAGES}; 0 for all)",
    )
    ns = parser.parse_args(argv)

    if ns.read is not None:
        if ns.messages < 0:
            raise _fail("--messages must be 0 (all) or more")
        raise SystemExit(read_child(ns.read, ns.messages or None))

    refuse_nested_fanout(dict(os.environ))
    config = load_agents_config(os.environ)

    if ns.list:
        _list_agents(config)
        raise SystemExit(0)

    if not ns.agent:
        raise _fail("An agent name is required (or use --list)")

    agent = resolve_agent(ns.agent, config)
    prompt = resolve_prompt(ns, agent)
    extra_env = parse_env_pairs(ns.env)
    agent_env = agent.get("env", {})
    child_env = build_child_env(dict(os.environ), agent_env, extra_env)
    harness = select_harness(
        child_env,
        _selection_overlay(agent_env, extra_env, child_env),
        dict(os.environ),
    )
    warn_missing_credentials(ns.agent, harness, dict(os.environ))
    restore_credential_env(child_env, harness, {**agent_env, **extra_env})
    apply_harness_extra_env(child_env, harness)
    child_env["LMER_HARNESS"] = harness.name
    prepend_user_harness_path(child_env, harness)
    if harness.name == "pi":
        prepare_pi_registry(
            (os.environ.get(HARNESS_ENV) or ""), child_env
        )
    if harness.name == "agy":
        prepare_agy_config(
            (os.environ.get(HARNESS_ENV) or ""), child_env
        )

    session_dir = harness_session_dir(harness)
    usage = ChildUsage(
        harness=harness.name, agent=ns.agent, model=child_env.get(LLM_NAME_ENV),
        child_session=uuid.uuid4().hex, root=child_usage.children_root(session_dir),
    )
    transcript = None
    if harness.exec_profile.usage_capture_args and child_usage.supports(harness.name):
        usage.directory = tempfile.mkdtemp(prefix="spawn-harness-usage-")
    elif harness.exec_profile.transcript_args and session_dir is not None:
        usage.transcript_dir = session_dir
        transcript = {
            "session_id": child_usage.transcript_id(usage.child_session),
            "session_dir": str(usage.child_dir),
        }
    try:
        try:
            child_argv, warnings = build_exec_argv(
                harness,
                prompt,
                model=child_env.get(LLM_NAME_ENV),
                effort=child_env.get("LMER_REASONING_EFFORT"),
                # Fan-out children run with no human attached — opt into the
                # harness's permission-bypass posture (container is the boundary).
                unattended=True,
                last_message_file=usage.last_message,
                transcript=transcript,
            )
        except ValueError as exc:
            raise _fail(str(exc)) from None
        for warning in warnings:
            print(f"⚠️  {warning}", file=sys.stderr)

        # The prompt is elided — it can be huge and is the caller's own text.
        reader = _reader_for(usage)
        print(
            f"🚀 spawn-harness {ns.agent}: {' '.join(child_argv[:-1])} <prompt>"
            + (f" (child {usage.child_session}; `{reader}` prints its last messages)"
               if reader else ""),
            file=sys.stderr,
        )
        raise SystemExit(
            run_child(
                child_argv,
                child_env,
                ns.output,
                ns.timeout,
                heartbeat=ns.heartbeat,
                agent_name=ns.agent,
                usage=usage,
            )
        )
    finally:
        if usage.directory:
            shutil.rmtree(usage.directory, ignore_errors=True)


if __name__ == "__main__":
    main()
