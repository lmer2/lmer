"""Spawning lmer sessions the platform owns.

What a spawn has to accomplish
------------------------------
Six things, and every one of them matters to a later slice:

1. **Run under a PTY.** ``lmer`` only passes ``-it`` to docker/podman when its own
   stdin is a TTY, and the harness inside expects a terminal. Nobody types into
   this one — it exists so a non-headless session runs normally. Same reasoning as
   :mod:`slack_chat.sessions`, whose spawn this mirrors.
2. **Tee the PTY to disk, continuously.** This is not optional bookkeeping: an
   undrained PTY blocks the child once the terminal buffer fills. The file it
   writes deliberately outlives the container, and it is the scrollback source
   (spec D16) for every session that does not write its own — see point 8, which
   is what demoted this one from *the* log to *a* log.
3. **Expose the session's control plane**, unconditionally: every
   orchestrator-spawned session runs with ``--fastapi`` (spec D8). Without it a
   running session is read-only — the PTY log can be replayed but nothing can be
   typed into it — so the platform could never answer a session's question.
4. **Register the session**, so the fleet view can find it, and clear the entry on
   a clean exit — a leftover entry with a dead PID is how a crash is detected
   (:mod:`lmer_platform.inventory`), so it must mean something.
5. **Track the run**, because the local index is what scopes the view (spec D25). A
   spawned run the platform failed to record would be invisible in its own UI.
6. **Land the harness transcript on a host path**, by mounting a per-session
   directory in as the harness's projects dir. ``lmer`` runs its container with
   ``--rm`` and nothing bind-mounts ``~/.claude``, so without this the JSONL the
   chat view reads (:mod:`lmer_platform.transcripts`) lives in the container
   overlay and dies with it — the view was built against a source that had no
   data. The same reason the PTY log is teed out, and it comes with the same
   obligation: what outlives the container gets scrubbed and locked down.
7. **Give the session a way to ask its operator something**, by mounting a
   second per-session directory as its ask channel and naming it in the child's
   environment (:mod:`lmer_platform.ask`, spec D26/D27). A mount rather than a
   URL: the platform binds on the host, which is not reachable from inside the
   container without a runtime-specific gateway address, and a URL would mean
   putting the shared secret in every session. The environment variable is also
   how an agent *tells* it was orchestrated at all.
8. **Offer the session somewhere to keep its own log**, by mounting a third
   per-session directory (:func:`container_log_dir_for`). The tee in point 2 is
   written by a thread in *this* process holding the PTY master — an fd, not a
   path — so it dies with the daemon and nothing can re-open it: every daemon
   restart used to cost the fleet its live scrollback and leave T36 recovering
   what it could over the control plane. A log written by the supervisor inside
   the container has no such dependency. It is an *offer* rather than a
   requirement because the supervisor that writes it comes from the session
   image, not from this checkout: an older image leaves the directory empty, and
   the read path takes that for the answer it is
   (:func:`lmer_platform.session_io.canonical_log`).

Predicting the run identity
---------------------------
The run dir is named by the container, but its name is *derivable*: the slug from
``run_state.derive_slug(taskdef, target)`` and the host/project from the repo URL
via ``cli._parse_repo_url``. Both are deterministic, so the platform computes the
identity up front and tracks the run before the container has committed anything.
Without that, a session's first minutes — precisely when someone is watching —
would show a row with no identity.

One step sits between the URL and the parse, for the project that is reachable at
more than one remote (D8): the launch URL is folded to that project's PRIMARY
remote first (:func:`derive_repo_identity`), because that is what the record's
directory is listed under. Without the fold a launch through a mirror was tracked
under one identity and listed under another — one directory, two keys, and an
adoption picker offering back a run this orchestrator had just started.

Which repo URL, though, is a question with four answers, and the last two are why
``lmer develop <MR-url>`` needs no repo flag on the command line: **the target
usually contains the repository**. So a spawn that was handed no URL and has no
``LMER_REPO_URL`` to fall back on uses a plain repository-URL target as the run's
repository of record, or derives identity from a resource target such as an issue
or merge request (:func:`_identity_url_from_target`). The distinction is evidence:
the former is the clone target the caller supplied, while the latter is a
reconstruction. A reconstructed URL remains *identity only* (see
:func:`_repo_urls`) so a run never acquires a clone URL nobody supplied.

The residual case survives — a target that is a branch name or a sentence names
no repository, and nothing can be derived from it — so it is said out loud at
spawn time, in the log *and* in the spawn's own result
(:func:`_untracked_run_warning`, :attr:`SpawnResult.warning`). A row that
disappears when the session exits is not a thing to leave to a log line.

Naming the run it just tracked
------------------------------
A spawn may carry the ``title`` — and ``description`` — this orchestrator files
the run under, so a fleet started on the operator's behalf does not read back as a
list of slugs. Neither is an ``lmer`` flag and neither ever reaches the child:
they are platform metadata, written *after* :func:`lmer_platform.runs.track`
through :func:`lmer_platform.meta.write`, which owns the one-line collapse and the
length bound. A second copy of that validation here would be a second opinion
about a field the operator can also edit by hand.

The ordering all follows from the container already running by the time the write
is reachable, which makes it the last thing in a spawn that can fail and the least
valuable thing in it. So it never fails the spawn: a run whose identity could not
be derived has nothing to attach a note to and says so in the warning that already
reports the lost tracking (:func:`_untracked_run_warning`), and text ``meta``
refuses comes back as a warning of its own (:func:`_write_run_meta`). A session
killed over a label is the worse outcome in every one of those cases.

A schema-2 launch's identity
----------------------------
On a schema-2 mirror (:func:`schema_two`) a launch founds a fresh record, and
that record's identity is its execution uid rather than its slug (spec §6.2,
D7). So the uid is minted here (:func:`_mint_launch_uid`), passed down as
``--launch-uid``, and every store this module writes keys the run by it from the
first instant: the registry's ``run.uid``, the tracked index, meta and
references, the project binding. The slug stays as the group label. A
schema-1 mirror, and a spawn continuing a named record (``session_id``), mint
nothing and key by slug exactly as before.

The same key decides liveness. A fresh uid is held by nobody, so a second chat
on a schema-2 project starts, and what used to be a 409 becomes a surfaced
note in :attr:`SpawnResult.warning` (:func:`concurrent_sessions_note`, spec
§6.3, #311) — detected and said, never enforced.

Minting the control plane's port and token here
-----------------------------------------------
``lmer --fastapi`` is perfectly capable of choosing its own port and generating
its own token, but then the only place either value exists is the child's stdout,
and the platform would have to scrape the PTY log for them. That makes
reachability depend on banner text, and it makes it *late*: the registry entry is
written the moment the child starts, and an entry whose ``control`` block fills in
"eventually" is an entry the UI cannot dial. So the platform decides both up front
and hands them down through ``LMER_FASTAPI_PORT`` / ``LMER_FASTAPI_TOKEN``.

The token then has to live somewhere the entry does not: registry files get
``cat``'d into tickets, so the entry carries only a ``token_ref`` path and
:func:`registry.register` refuses an inline one outright (spec §6.2).

Threads, not asyncio
--------------------
The API handlers are synchronous (they run in Starlette's threadpool), so a
session is a ``Popen`` plus one daemon thread draining its PTY. The Slack listener
uses asyncio because it *is* an asyncio program; adopting that here would mean
running a loop inside threadpool workers for no gain.
"""

from __future__ import annotations

import json
import logging
import os
import pty
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Callable, NamedTuple, Optional
from urllib.parse import urlparse
from uuid import uuid4

from lmer_cli.cli import _derive_repo_url_from_task_target, _parse_repo_url
from lmer_cli.connector_ownership import OwnershipError, process_identity, same_process
from lmer_cli.container.clone_and_exec import _scrub_credentials
from lmer_cli.container.sources import url_has_embedded_credential
from work_repo.utils import (
    classify_target, is_work_item, repository_of, sanitize_task_target,
)
from lmer_schema.manifest import ManifestError, load_manifest
from lmer_cli.env_sources import current_env_value, env_with_overrides
from lmer_cli.harness import (
    CODEX_SEED_ERROR_ENV, EFFORT_LEVELS, HARNESSES, REASONING_EFFORT_ENV, known_harnesses,
)
from lmer_cli.mounts import (
    # Imported rather than restated: credential staging (there) and the
    # session-dir acceptance rule (here) must read one literal.
    CONTAINER_HOME,
    CONTAINER_MOUNT_STAGING_DIR,
    MOUNT_LINKS_ENV,
    format_mount_links,
)
from lmer_cli.push_allow import PUSH_ALLOW_WARNING_ENV, check_spawn_push_allow
from lmer_cli.runtime import default_env_file_candidates
from lmer_cli.resolve import is_likely_url
from lmer_cli.supervisor import (
    CONTAINER_SESSION_LOG_DIR,
    DEFAULT_PORT_RANGE,
    SESSION_LOG_NAME,
    _pick_port,
)
from lmer_cli import supervisor_scopes
from lmer_cli.service import ServiceError
from lmer_cli.targets import partition_targets
from lmer_cli.user_harnesses import CONTAINER_HARNESSES_DIR
from work_repo import run_state, session_record

from . import (
    ask, authority, codex_config, containers, memory, meta, registry, runs, slots, statusline,
    uploads, workrepo,
)
from . import references as run_references
from .config import (
    assistant_resource_settings,
    terminal_settings,
    ENV_REPO_URL,
    PlatformConfig,
    configured_repo_url,
    with_stored_slots,
)
from .store import StoreError, append_event, logs_dir, utc_now_iso
from .thread_targets import validate_thread_targets
from . import store
from . import projects, project_context
from . import mute

logger = logging.getLogger("lmer_platform.spawn")

__all__ = [
    "SpawnError", "CapacityError", "RunLimitReached", "RunAlreadyLive", "SlotOccupied", "ThreadHeld",
    "live_session_for_run", "concurrent_sessions_note", "schema_two",
    "LAUNCH_UID_FLAG",
    "SpawnRequest", "SpawnResult", "ANSWER_FLAG", "SESSION_FLAG",
    "wait_for_exit_recorded",
    "PRESET_FLAG", "AGENTS_FLAG", "MODEL_FLAG", "NO_REPO_ENV",
    "resolve_lmer_bin", "derive_run_identity", "derive_repo_identity",
    "spawn_session", "log_path_for",
    "token_file_for", "read_control_token", "transcript_dir_for", "ask_dir_for",
    "status_dir_for",
    "upload_dir_for",
    "container_log_dir_for", "container_log_path_for",
]

#: How much of the PTY to read per drain iteration.
_DRAIN_CHUNK = 4096

#: Where a session's control plane is reachable from. Loopback only — the bearer
#: token is the whole authorization story, so the endpoint must not be exposed
#: beyond this host. ``lmer`` publishes the container's port to exactly this
#: address, which is why the platform can record it before the child binds.
_CONTROL_HOST = "127.0.0.1"

#: Entropy for a control token, matching what the supervisor generates when it
#: mints its own — a platform-minted token must not be the weaker one.
_CONTROL_TOKEN_BYTES = 32

#: How many times to re-draw a control port that a live session already claimed.
#: See :func:`_pick_control_port`.
_PORT_PICK_ATTEMPTS = 8

#: How many session ids a launch draws before refusing. See
#: :func:`_reserve_session_identity`.
_SESSION_ID_ATTEMPTS = 8

#: The flag ``lmer`` reads an answer from, spelled by :func:`_build_command` from
#: :attr:`SpawnRequest.answer`. Lives here rather than in
#: :mod:`lmer_platform.answer` because this module both emits it and refuses it in
#: ``extra_args``; that module re-exports it.
ANSWER_FLAG = "--answer"

#: The flag ``lmer`` takes the session's own record from, spelled by
#: :func:`_build_command` from :attr:`SpawnRequest.session_id`. Host-side it
#: becomes the container's ``LMER_SESSION_ID``, which is the single thing that
#: decides which ``<project>/_runs/<slug>/<session-id>[--<name>]/`` the launch
#: writes its record in (spec D22): the container mints one at startup only when
#: the host injected none, so injecting is how a resume or an answer continues
#: the record it just read instead of opening a fresh one beside it.
#:
#: Reserved in ``extra_args`` for the reason :data:`ANSWER_FLAG` is — it belongs
#: to verbs that check before they spawn — and emitted from a typed field for
#: the same reason: which record a session lands in is not caller text.
SESSION_FLAG = "--session"
SOURCE_SESSION_FLAG = "--source-session"
SOURCE_ACK_FLAG = "--allow-unsigned-source"

#: The flag ``lmer`` selects a named startup preset with, spelled by
#: :func:`_build_command` from :attr:`SpawnRequest.preset`. The name is resolved
#: **host-side** against ``LMER_PRESETS_FILE`` (:mod:`lmer_cli.presets`), so what
#: it selects is a local checkout to mount, a service container to target, extra
#: environment and extra ``lmer`` flags — a launch-shaping instrument, and the one
#: the session's registry entry records under ``task.preset``.
PRESET_FLAG = "--preset"

#: The flag ``lmer`` reads the agent fan-out selection from (issue #130): a
#: comma-delimited list of *preset names* the session's agent may hand a task to
#: via ``spawn-harness``. Resolved host-side against the same presets file — the
#: file never crosses into the container, so this list is the complete set of
#: configurations the session can ever spawn a child with. Spelled by
#: :func:`_build_command` from :attr:`SpawnRequest.agents` and recorded under
#: ``task.agents``.
AGENTS_FLAG = "--agents"

#: The flag ``lmer`` takes the session's model name from (T51), spelled by
#: :func:`_build_command` from :attr:`SpawnRequest.model`. Host-side it becomes
#: the session's ``LMER_LLM_NAME``: forwarded into the container, handed to the
#: harness's own model flag by the runner scripts, and — when nothing names a
#: harness — the hint that picks which harness runs at all
#: (:func:`lmer_cli.harness.harness_for_model`). Recorded under ``task.model``,
#: which is also where the session's *own* report of the model it resolved
#: lands (:func:`absorb_ports`) — so a run this platform named no model for
#: still says what drove it, whenever the session settled on a name at all.
MODEL_FLAG = "--model"

#: The flag ``lmer`` takes the session's reasoning effort from, spelled by
#: :func:`_build_command` from :attr:`SpawnRequest.effort`; host-side it becomes
#: ``LMER_REASONING_EFFORT``, over the daemon's environment and a preset's env.
EFFORT_FLAG = "--effort"

#: The flag ``lmer`` takes the agent CLI from (``claude``, ``codex``, …), spelled
#: by :func:`_build_command` from :attr:`SpawnRequest.harness`. Named here for the
#: same reason as the three above: the platform emits it from a typed field and
#: the registry entry records what it emitted, so a second spelling appended to
#: ``extra_args`` would win on argparse's last-wins rule and leave the entry, the
#: fleet view and every post-mortem naming a harness the session never ran.
HARNESS_FLAG = "--harness"

#: The two ``lmer`` flags carrying the supervising assistant's own container
#: allocation (issue #453), spelled by :func:`_assistant_resource_flags` from
#: ``LMER_PLATFORM_ASSISTANT_MEMORY`` / ``_CPUS``. Flags rather than environment
#: because the daemon's own environment is what a spawned session inherits: a
#: worker default exported there would be indistinguishable from the
#: assistant's setting, and a preset's env could shadow either.
MEMORY_FLAG = "--memory"
CPUS_FLAG = "--cpus"
#: The repository of record, emitted from the typed ``repo_url`` field. Reserved
#: like the flags below: a caller spelling it in ``extra_args`` would win by
#: argv order and clone a repository the platform never recorded.
REPO_FLAG = "--repo"

#: The execution uid a schema-2 launch records under (spec §6.2, D7), minted
#: here by :func:`_mint_launch_uid` and emitted as one ``--launch-uid=<uid>``
#: token. The platform mints it rather than learning it from the container
#: because everything it records about the launch — the registry entry, the
#: tracked index, the meta and references stores — is keyed by it from the
#: first instant; learning it later would mean re-keying all of those once the
#: session reported back.
LAUNCH_UID_FLAG = "--launch-uid"

#: How many fresh uids :func:`_mint_launch_uid` draws before giving up. A
#: 128-bit draw colliding once is already a broken random source; the bound is
#: there so that case is a refusal rather than a spin.
_LAUNCH_UID_ATTEMPTS = 8

#: The longest a spawn waits out a transport's rate limit on its thread
#: targets, across every attempt: ``lmer-ctl`` gives a whole spawn 120 s. No
#: attempt starts once it has passed.
THREAD_CHECK_WAIT_SECONDS = 30.0
#: And how many times it asks, since every attempt spends the same budget.
THREAD_CHECK_ATTEMPTS = 4
#: The shortest wait between two attempts, so ``Retry-After: 0`` is not four
#: calls in a row against a budget that is already spent.
THREAD_CHECK_MIN_PAUSE_SECONDS = 1.0

#: How ``lmer`` is told that something else runs the connectors for its thread
#: targets. Emitted whenever this module passes thread permalinks: the daemon
#: runs one connector process per (session, thread) so a connection can be made
#: and broken while the session runs, and two hosts for one thread would mean two
#: subscribers on the bus and two copies of every reply in the thread (#412).
NO_THREAD_CONNECTORS_FLAG = "--no-thread-connectors"

#: The repository apart from the target (issue #545); see :func:`_passes_repo_url`.
REPO_URL_FLAG = "--repo-url"

#: How ``lmer`` is told a session deliberately has no repository (spec D17).
#: Passed in the child's environment rather than as a flag because that is where
#: ``lmer`` reads it — the host CLI skips repo resolution on it and the
#: container's ``clone_and_exec`` skips the workspace clone, so the session has
#: nothing to edit as a matter of what exists rather than of what it was told.
#: Set from :attr:`SpawnRequest.no_repo` and, when that is false, actively
#: removed: see :func:`spawn_session`.
NO_REPO_ENV = "LMER_NO_REPO"

#: The CLI flag that lets a push-delivering task launch against a repository
#: the push allow list does not cover (#196); emitted from
#: :attr:`SpawnRequest.allow_unlisted_push`.
ALLOW_UNLISTED_PUSH_FLAG = "--allow-unlisted-push"

#: ``lmer`` flags the platform reserves for itself, refused in ``extra_args``,
#: which arrives verbatim from the ``POST /api/sessions`` body — reachable input
#: rather than a caller mistake, hence a refusal rather than a note in the docs.
#: The first four would move, weaken or delete the control plane the session's
#: registry entry advertises, leaving an entry that promises a session nobody can
#: drive; the next two belong to verbs that validate before they spawn; the five
#: after those are flags this module emits itself, from typed fields, and
#: records; the last two are the assistant's resource bounds, emitted here from
#: the environment for one session kind.
_RESERVED_ARGS = (
    # Would replace the token minted here and written 0600, so the entry's
    # token_ref would stop opening anything.
    "--fastapi-token",
    # The container-side bind address. ``lmer`` sets 0.0.0.0 there precisely so
    # the published port reaches the endpoint; anything else maps the host port
    # onto a socket nothing is listening on.
    "--fastapi-host",
    # Names a range to pick a port from after the platform has already committed
    # to one and recorded it. Inert while LMER_FASTAPI_PORT wins, which is
    # exactly the kind of thing that stops being inert quietly.
    "--fastapi-port-range",
    # Bypasses the supervisor entirely: nothing serves /input, while the entry
    # still says the session is reachable.
    "--no-supervisor",
    # An answer is a verb, not an argument. POST /api/runs/answer checks that a
    # question is actually open, that the respawn derives the same run, and that
    # no live session is already working it (lmer_platform.answer); a raw spawn
    # checks none of that. Spelling the flag here would smuggle an answer past
    # every one of those refusals and, in the cases they name, start a second
    # container for one run or drop the answer. The answer path does not come
    # through here: it sets SpawnRequest.answer, which is a typed field rather
    # than caller-shaped argv.
    ANSWER_FLAG,
    # Which record the session writes in (spec D22): the container takes this as
    # its LMER_SESSION_ID, and the record is the whole of what a run *is* in
    # schema form. The platform emits it from a typed field, but the reason it is
    # reserved is the answer flag's rather than the recording one below — argv is
    # last-wins, so a second spelling in extra_args beats the platform's and
    # points the session at a record it never checked. That is exactly what
    # lmer_platform.resume and lmer_platform.answer refuse before they spawn: a
    # session that lands in another run's record applies its answer where no
    # question was asked, or claims a launch a live container is already writing.
    # A raw POST /api/sessions must not be able to do from argv what those verbs
    # will not do from a request body.
    SESSION_FLAG,
    SOURCE_SESSION_FLAG,
    SOURCE_ACK_FLAG,
    # The next five are reserved for a different reason from the rest, and it
    # is not that they are dangerous to a session: the platform *emits* all
    # five, from typed fields, and writes what it emitted into the registry
    # entry (``task.preset`` / ``task.agents`` / ``task.model`` /
    # ``task.effort`` / ``task.harness``).
    # ``extra_args`` lands after them in argv and argparse is last-wins, so a
    # second spelling does not collide with the platform's — it silently beats
    # it, and the entry then names a preset the session never applied, a fan-out
    # roster it never got, or a model that is not the one driving it. The first
    # two also select real capability out of the host's presets file (a checkout
    # to mount, a service container to target, the harnesses a spawned child may
    # run), which is the kind of thing that has to arrive as a field the
    # platform can see, validate and record rather than as text appended to a
    # command line.
    PRESET_FLAG,
    AGENTS_FLAG,
    # ``--model`` earns its place on the recording argument alone, and it is
    # sharper here than for the other two: the model is the one launch fact the
    # session reports back about *itself* (:func:`absorb_ports`), so a smuggled
    # spelling would not merely disagree with the entry — it would be overwritten
    # by the truth minutes later, leaving no trace of what the caller asked for.
    # It also steers the harness when none is named (a ``gpt-*`` model selects
    # codex), so text appended to a command line could change which agent CLI
    # runs a session whose entry says nothing about it.
    MODEL_FLAG,
    # The model's case, without the self-report overwriting it: the entry
    # records the effort the platform emitted.
    EFFORT_FLAG,
    # ``--harness`` is the sharpest case of the recording argument, because it
    # needs no inference: ``{"harness": "claude", "extra_args": ["--harness",
    # "codex"]}`` runs codex while the entry, the fleet view and every
    # post-mortem say claude.
    HARNESS_FLAG,
    # The assistant's own allocation (issue #453). Emitted here from the
    # environment for kind="assistant" and for nothing else, so a second
    # spelling in extra_args would win over it by the same last-wins rule — and
    # a worker could hand itself a bound the operator never configured, since
    # extra_args comes verbatim from the POST /api/sessions body. Resource
    # overrides per spawn are deliberately not a request field.
    MEMORY_FLAG,
    CPUS_FLAG,
    # The repository of record: emitted from ``SpawnRequest.repo_url`` (spec §6.5),
    # so a second spelling in extra_args would clone a repository the registry
    # entry and the tracked index never name.
    REPO_FLAG,
    # The execution uid (spec §6.2): the platform mints it, checks it against
    # every uid it has already handed out, and keys the run by it. A second
    # spelling in extra_args would win by argv order and file the session's
    # record under a uid the platform never checked — possibly one that
    # already names another record.
    LAUNCH_UID_FLAG,
    # Emitted from ``repo_url`` and recorded as the run's repo; a second spelling
    # would clone something the entry does not name.
    REPO_URL_FLAG,
    # Emitted from ``SpawnRequest.allow_unlisted_push`` (#196). The platform
    # runs the spawn-time push allow-list check itself, before the child
    # exists, from that typed field: a spelling in extra_args would reach the
    # child's check while the platform's own refused or warned on a different
    # premise, and the override would be one nobody's request body shows.
    ALLOW_UNLISTED_PUSH_FLAG,
)


class SpawnError(RuntimeError):
    """Raised when a session cannot be started."""


class CapacityError(SpawnError):
    """Raised when the concurrency cap would be exceeded."""


class RunLimitReached(CapacityError):
    """The person whose request this start serves is at a run limit (#764).

    A :class:`CapacityError`, so every start route answers it 429; *refusal* is
    the structured body :func:`lmer_platform.run_limits.refusal` built.
    """

    def __init__(self, refusal: dict) -> None:
        super().__init__(refusal["message"])
        self.refusal = refusal


class RunAlreadyLive(SpawnError):
    """Raised when a live session already holds the run a spawn would start.

    A :class:`SpawnError` subclass caught ahead of it, the way
    :class:`CapacityError` is: the request was well formed and the same request
    will work once that session stops, so it is a 409 rather than the 400 a bare
    ``SpawnError`` means.
    """


class ThreadHeld(SpawnError):
    """A launch target is a chat thread another live session already holds.

    Its own class because the route answers it 409 rather than 400: the request
    is well formed and works once the holding session lets the thread go.

    Also raised when who holds it could not be asked; *transient* and
    *retry_after* are then the transport's, as on
    :class:`lmer_cli.threads.ThreadError`.
    """

    def __init__(self, message: str, *, transient: bool = False,
                 retry_after: Optional[float] = None) -> None:
        super().__init__(message)
        self.transient = transient
        self.retry_after = retry_after


class SlotOccupied(SpawnError):
    """Raised when the service slot a spawn asked for is already held.

    A 409 for the reason :class:`CapacityError` and :class:`RunAlreadyLive` are:
    nothing about the request is wrong and it works unchanged once the holding
    session ends. An *unknown* or *unusable* slot is a bare :class:`SpawnError`
    and a 400, because no amount of waiting fixes it.
    """


def _reject_positional_flag(name: str, value: str) -> None:
    """Refuse a taskdef or target ``lmer``'s parser would read as a flag.

    :func:`_build_command` emits ``[lmer, taskdef, target, "--fastapi", …]`` and
    ``lmer`` parses with argparse, so a value beginning with a dash is an
    *option* there, not a positional. A taskdef of ``--fastapi-token=known`` is
    consumed as that flag with the target sliding into the ``task`` positional —
    which is precisely the hijack :data:`_RESERVED_ARGS` exists to stop, one argv
    position earlier, where that guard does not look.

    Reachable input rather than a caller mistake: ``POST /api/sessions`` takes
    both fields verbatim from the request body. It needs the shared secret, so
    this is not an unauthenticated hole — but the guard is there to keep the
    *registry* honest about the control plane it advertises, and that argument
    does not care how the caller got in.

    :mod:`lmer_platform.resume` refuses the same shapes one level up, with its
    own status codes, because it can tell a caller-supplied taskdef from one it
    read out of the mirror. This is the floor under both.
    """
    if value.startswith("-"):
        raise SpawnError(
            f"{name} may not begin with a dash ({value!r}): it is passed to `lmer` "
            "as a positional argument, and its parser reads that as a flag — "
            f"{', '.join(_RESERVED_ARGS)} would then be set by a caller and the "
            "session's registry entry would advertise a control plane that is not "
            "the one it got"
        )


def _reject_unsafe_taskdef(taskdef: str) -> None:
    """Refuse a taskdef that would name a run dir outside ``runs/``.

    ``run_state.derive_slug`` interpolates the taskdef into the run's directory
    name as given — only the *target* passes through ``sanitize_task_target`` —
    so ``..`` in a taskdef names a directory outside ``runs/``: in this
    orchestrator's index and in the work repo the container writes to.

    Refused as a substring rather than per path segment, unlike
    :func:`lmer_platform.answer._reject_traversal`, which has to allow the
    slashes a ``project`` legitimately carries. A taskdef is a directory name in
    a taskdef search path and never legitimately contains either character; and
    by the time the slug matters it is a *concatenation*, so there are no
    segments left to reason about.

    A taskdef that is itself 32 lowercase hex is refused too: it would be
    indistinguishable from an execution uid as the last segment of
    ``host/project/<key>``, so ``host/project/<taskdef>`` could name either a
    run group or a schema-2 execution (spec §6.5).
    """
    if runs.UID_RE.match(taskdef):
        raise SpawnError(
            f"taskdef may not be 32 lowercase hex ({taskdef!r}): it would be "
            "ambiguous with an execution uid as the last segment of a run key"
        )
    for bad in ("/", "\\", ".."):
        if bad in taskdef:
            raise SpawnError(
                f"taskdef may not contain {bad!r} ({taskdef!r}): it is interpolated "
                "into the run's directory name unsanitized, so this is not a usable "
                "path — it would name a run dir outside runs/"
            )


def _reject_option_value(name: str, value: str) -> None:
    """Refuse a typed field ``lmer``'s parser would read as the *next* option.

    :attr:`SpawnRequest.preset`, :attr:`SpawnRequest.agents`,
    :attr:`SpawnRequest.model` and :attr:`SpawnRequest.harness` are emitted as
    two tokens (``--preset <name>``),
    and ``lmer`` parses with argparse: a value beginning with a dash is not taken
    as the flag's argument at all — the child exits 2 with "expected one
    argument" before it is ever a session. The visible result is a spawn that
    looked accepted, a registry entry, and a container that never existed.

    A different failure from :func:`_reject_positional_flag`, which is about a
    *hijack* — this one cannot succeed rather than succeeding as something else —
    but the same reachability: ``POST /api/sessions`` takes every one of those
    fields verbatim from the request body.

    :attr:`SpawnRequest.session_id` comes here too although :func:`_build_command`
    spells it as one ``--session=<id>`` token, which argparse *does* read as a
    value. That is the reason to check rather than a reason not to: the ``=``
    spelling means nothing would stop ``--session=-x`` on the way through, and a
    record directory named after a flag is not one this platform will point a
    session at. Every field the platform emits gets the same answer, so which one
    is refused does not depend on how it happened to be spelled.
    """
    if value.startswith("-"):
        raise SpawnError(
            f"{name} may not begin with a dash ({value!r}): it is passed to "
            "`lmer` as the argument of a flag, and argparse reads a dash-leading "
            "value as the next option instead — a two-token flag exits 2 with "
            '"expected one argument" rather than starting a session, and the '
            "one-token `=` spelling that survives that is no reason to let a "
            "value shaped like a flag through"
        )


def _reject_unsafe_session_id(session_id: str) -> None:
    """Refuse a session id that is not one directory name.

    :attr:`SpawnRequest.session_id` becomes the container's ``LMER_SESSION_ID``,
    and the container joins that under the run's grouping dir to make the record
    it writes: ``<project>/_runs/<slug>/<session-id>/``
    (``work_repo.run_state._creation_address``, spec D22). So the whole value has
    to be usable as a single path segment — a ``/`` would put the record in
    another run's group or outside the run area entirely, ``..`` would walk out
    of the work repo, ``.`` would make the grouping level itself the record (the
    one level D22 keeps empty), and a NUL is not a name any filesystem takes.

    Refused rather than sanitised, and refused here rather than left to the
    container: the value decides where a whole run record lands, and a spawn that
    quietly wrote in a neighbouring record is the failure the resume and answer
    verbs check against before they get this far. This is the floor under both,
    the way :func:`_reject_unsafe_taskdef` is for the run dir's own name.

    A glob character and surrounding whitespace are refused for a second reason,
    and it is the one that makes this reachable. The value is emitted as
    ``lmer --session``, and the host CLI refuses exactly those
    (``lmer_cli.cli._session_id_refusal``: whitespace is not stripped, because
    rewriting an id sends the launch to a directory nobody named). Without them
    here the platform would emit a value its own child rejects — and by then the
    port is drawn, the token minted, the entry registered and the run tracked, so
    the operator sees an accepted spawn that exits 2, which is precisely what the
    validation loop below exists to prevent. Nor is it hypothetical: session dirs
    are named by whatever created them, :func:`lmer_platform.workrepo.
    record_session_id` deliberately answers with an out-of-form name so the
    operator can continue a record the fleet view is showing them, and nothing
    stops a directory called ``2026*``.

    A dot-leading id cannot arrive from :func:`lmer_platform.workrepo.
    record_session_id` at all — it names a directory taken out of
    :func:`_sessions_in`, which excludes dot-children — so this clause is the
    floor holding rather than a case being caught. It is here because the floor
    has to stay at least as strict as the host's: a rule that admits what
    ``lmer --session`` refuses is a spawn that registers and then dies as the
    child's exit 2.
    """
    if (
        session_id in (".", "..")
        or session_id != session_id.strip()
        or session_id.startswith(".")
        or any(bad in session_id for bad in ("/", "\\", "\x00"))
        or any(char in session_id for char in "*?[")
    ):
        raise SpawnError(
            f"session_id is not a usable directory name ({session_id!r}): it "
            "names one launch inside the run's group, never a path or a "
            "pattern — the container joins it under _runs/<slug>/ to make the "
            "record this session writes in, and `lmer --session` refuses the "
            "same shapes at the other end"
        )


def _reject_empty_agent_selection(agents: str) -> None:
    """Refuse an ``--agents`` value that names nobody.

    ``lmer`` splits the selection on commas and drops blank entries
    (:func:`lmer_cli.presets.resolve_agent_presets`), so ``","`` selects no
    agents at all — and that is an *error* there rather than a no-op, because
    spawning fewer agents than were asked for is never silent. The child exits 2.
    Refusing it here means the caller hears about it while it can still fix the
    value, instead of watching a row appear in the fleet view and die before its
    first line of output.
    """
    if not [name for name in agents.split(",") if name.strip()]:
        raise SpawnError(
            f"agents names no agent ({agents!r}): the selection is split on "
            "commas and blank entries are dropped, so `lmer` would refuse it — "
            "an agent fan-out that spawns nobody is an error there, not a "
            "no-op"
        )


@dataclass(frozen=True)
class SpawnRequest:
    """What to start.

    ``answer`` is the one field no HTTP body fills: the route builds this request
    field by field, and an answer only reaches a spawn through
    :func:`lmer_platform.answer.answer_run`, which validates that there is a
    question to answer first. That is why ``--answer`` is refused in
    ``extra_args`` (see :data:`_RESERVED_ARGS`) while this field is not — the
    difference between the two is the validation, not the argv.

    ``session_id`` is typed for the same reason as ``answer`` rather than the one
    below: it says which ``<project>/_runs/<slug>/<session-id>/`` record the
    session writes in (spec D22), so it decides where a whole run record lands.
    :mod:`lmer_platform.resume` and :mod:`lmer_platform.answer` fill it with the
    record they resolved and checked; ``--session`` is refused in ``extra_args``
    because caller text there would win by being later in argv and point a
    session at a record nothing checked. ``None`` is the ordinary spawn, which
    founds a launch rather than continuing one — the container mints its own id
    and that is exactly right.

    ``preset``, ``agents`` and ``model`` are typed for a related but distinct
    reason. All three *are* filled from the HTTP body, so the difference is not
    who may set them; it is that the platform emits each as a flag it owns and
    records what it emitted in the session's registry entry. Arriving as fields,
    they are values the platform can validate, record and show; appended to
    ``extra_args`` they would be text that wins over the platform's own copy by
    being later in argv (see :data:`_RESERVED_ARGS`, where all three are refused
    there for exactly that).

    Three fields say something about a repository, and they are three different
    claims (see :func:`_repo_urls`):

    - ``repo_url`` is the run's repo **of record**. It is written into the
      session's registry entry and into the tracked index, where every later
      verb believes it.
    - ``identity_repo_url`` is only used to predict the run's ``host``/
      ``project`` and is never written down — for a caller that can reconstruct
      the identity but has no evidence of where the code is cloned from.
    - ``no_repo`` is the session having no repository at all (spec D17), which
      is not the same as a caller supplying no URL: it also refuses the
      ``LMER_REPO_URL`` fallback and tells ``lmer`` to skip the clone.

    A caller that fills in none of the three is the ordinary case rather than a
    mistake — ``lmer develop <MR-url>`` takes no repo flag either. A plain clone
    URL target becomes repository evidence; a resource URL target contributes
    identity only (:func:`_repo_urls`).

    ``title`` and ``description`` are the odd pair here: they are the only fields
    that say nothing about the invocation. Nothing spells them in argv, ``lmer``
    has no flag for either, and they are not checked by :meth:`validate` — they are
    this orchestrator's note about the run, written after the spawn is tracked by
    the module that owns the rules for that text (:func:`_write_run_meta`).
    """

    taskdef: str
    #: The primary task target. Optional because a spawn can name its repository
    #: with ``repo_url`` alone (spec §6.5); ``validate`` moves a
    #: repository-class target into ``repo_url``.
    target: Optional[str] = None
    repo_url: Optional[str] = None
    preset: Optional[str] = None
    #: Comma-delimited preset names the session's agent may fan out to
    #: (:data:`AGENTS_FLAG`). One string rather than a list because that is the
    #: shape ``lmer`` takes and the shape it records; splitting it here would
    #: mean two spellings of one selection that could disagree.
    agents: Optional[str] = None
    harness: Optional[str] = None
    #: The model to run (:data:`MODEL_FLAG`), verbatim — ``lmer`` does not
    #: validate model names and neither does this: the harness is the only thing
    #: that knows which ids it serves, and a platform-side allowlist would be a
    #: second, staler opinion about that. Left unset the session runs whatever
    #: its own environment, its preset or its harness settles on — and reports
    #: that back when it is a name at all (:func:`absorb_ports`).
    model: Optional[str] = None
    #: The reasoning effort (:data:`EFFORT_FLAG`), one of
    #: :data:`lmer_cli.harness.EFFORT_LEVELS`; ``validate`` lowercases it.
    effort: Optional[str] = None
    ports: int = 0
    extra_args: tuple = ()
    answer: Optional[str] = None
    #: The work repo record this session must write in (:data:`SESSION_FLAG`) —
    #: the launch's ``LMER_SESSION_ID``, e.g. ``20260824-165230-2-31245``, and
    #: never the ``s-…`` id this platform files the *container* session under.
    #: The two namespaces both get called a session and neither is derived from
    #: the other (:mod:`lmer_platform.resume`'s module docstring).
    session_id: Optional[str] = None
    #: Read-only context for a schema-2 launch. Unlike ``session_id``, this never
    #: chooses the record the new execution writes; the container mints that UID
    #: after it has detected schema 2.
    source_session_id: Optional[str] = None
    #: An explicit decision to continue from a source that has no final
    #: ``session_end``. The value is the selected source UID itself, never a
    #: boolean force switch, so a retry cannot authorize a different record.
    allow_unsigned_source: Optional[str] = None
    #: Extensible launch metadata sent as JSON. Unknown fields survive and secret
    #: values are scrubbed before the child process can record them.
    session_metadata: Optional[dict] = None
    identity_repo_url: Optional[str] = None
    no_repo: bool = False
    #: What this orchestrator files the run under, one line
    #: (:data:`lmer_platform.meta.MAX_TITLE_CHARS`). Platform metadata, not a
    #: launch fact: it is written to ``run_meta.json`` after the run is tracked and
    #: never to the tracked index — see :mod:`lmer_platform.meta` for why those are
    #: separate files, and for what makes this note local to this orchestrator.
    title: Optional[str] = None
    #: The longer form of the same note, markdown, for a spawn that has more to say
    #: about why the run exists than a label can hold.
    description: Optional[str] = None
    #: The service slot to occupy (issue #245). Unlike every other field here it
    #: names nothing in argv: the slot resolves against ``config.slots`` and it
    #: is the slot's *preset* that is emitted, which is what makes occupying a
    #: slot and running in service mode one act rather than two that must agree.
    slot: Optional[str] = None
    targets: Optional[list[str]] = None
    #: Threads this run should *know about* without being connected to them
    #: (issue #414): ``[{"permalink", "title"?}, …]``. Unlike ``targets`` these
    #: reach no launch argument — the run is told about them once its bus is up.
    references: Optional[list] = None
    workspace_id: Optional[str] = None
    #: A per-spawn ``supervisor_authority`` override (issue #594): a scope set
    #: or a #594 level name (#603). *capped* is set when the caller is not the
    #: operator: then it may only narrow.
    supervisor_authority: object = None
    supervisor_authority_capped: bool = True
    #: Explicit opt-in allowing a push-delivering task to launch even when
    #: ``LMER_PUSH_ALLOW_LIST`` / taskdef ``push_allow`` do not authorize it (#196).
    allow_unlisted_push: bool = False
    #: The muted run this launch continues (#458), as ``(host, project, key
    #: segment)``: a schema-2 resume or answer founds a new uid-keyed run, and the
    #: operator's mute must hold on it from its first record. Like ``answer``, no
    #: HTTP body fills it — only :mod:`lmer_platform.resume` and
    #: :mod:`lmer_platform.answer` do, after checking the source is muted.
    mute_from: Optional[tuple] = None

    def validate(self) -> "SpawnRequest":
        if not isinstance(self.taskdef, str) or not self.taskdef.strip():
            raise SpawnError("taskdef is required")
        _reject_positional_flag("taskdef", self.taskdef)
        _reject_unsafe_taskdef(self.taskdef)
        if self.target is not None and not isinstance(self.target, str):
            raise SpawnError(f"target must be text, got {self.target!r}")
        # A blank target is no target. Kept as text it would pass the "neither"
        # check below by truthiness and be emitted as a whitespace positional.
        request = self if (self.target or "").strip() else replace(self, target=None)
        if request.target is not None:
            _reject_positional_flag("target", request.target)
        # Classify BEFORE the rest of the checks: a special target (a thread
        # permalink) is the handler's claim and stays the target untouched, and
        # a repository-class target moves into ``repo_url`` rather than being
        # emitted as a positional.
        request = request._classify_target()
        if not request.no_repo and not (
            request.target or request.repo_url or request.identity_repo_url
        ):
            raise SpawnError(
                "a spawn needs a target or a repo_url (or no_repo): name the "
                "work, the repository, or that there is neither"
            )
        if _passes_repo_url(request):
            if not is_likely_url(request.repo_url):
                raise SpawnError(f"repo_url must be a repository URL for target {request.target!r}")
            if _clone_url_without_secrets(request.repo_url) is None:
                raise SpawnError("repo_url embeds a credential; use a credential helper or an SSH key")
            if _thread_target(request.target) and request.target not in (request.targets or []):
                # Connected like any other thread target, so the daemon owns its connector.
                return replace(request, targets=[*(request.targets or []), request.target]).validate()
        if request.targets is not None:
            try:
                validate_thread_targets(request.targets)
            except ValueError as exc:
                raise SpawnError(f"targets: {exc}") from exc
        if request.references is not None:
            # Shape here, thread-hood in `references.add`.
            if not isinstance(request.references, list):
                raise SpawnError("references: must be a list of {permalink, title?}")
            for item in request.references:
                if not isinstance(item, dict) or not item.get("permalink"):
                    raise SpawnError(
                        "references: each entry is an object naming a permalink"
                    )
            try:
                validate_thread_targets(
                    [item.get("permalink") for item in request.references]
                )
            except ValueError as exc:
                raise SpawnError(f"references: {exc}") from exc
            # The title too, before the container starts: a refusal after it is
            # up can only be logged.
            for item in request.references:
                try:
                    run_references.checked_title(item.get("title"))
                except run_references.ThreadReferenceError as exc:
                    raise SpawnError(f"references: {exc}") from None
        if not isinstance(request.ports, int) or isinstance(request.ports, bool) or request.ports < 0:
            raise SpawnError(f"ports must be a non-negative integer, got {request.ports!r}")
        # Not a second copy of the answer path's own checks (length, emptiness
        # after stripping): just enough that the flag is never spelled with
        # nothing — or with a repr — behind the ``=``.
        if request.answer is not None and (
            not isinstance(request.answer, str) or not request.answer.strip()
        ):
            raise SpawnError(f"answer must be non-empty text, got {request.answer!r}")
        # A record's address, so it is checked as one: a blank or a repr would be
        # spelled behind the ``=`` like any other text, and the container would
        # take it as the directory to write this run's whole record in.
        if request.session_id is not None:
            if not isinstance(request.session_id, str) or not request.session_id.strip():
                raise SpawnError(
                    f"session_id must be non-empty text, got {request.session_id!r}"
                )
            _reject_option_value("session_id", request.session_id)
            _reject_unsafe_session_id(request.session_id)
        if request.source_session_id is not None:
            if (
                not isinstance(request.source_session_id, str)
                or not request.source_session_id.strip()
            ):
                raise SpawnError(
                    "source_session_id must be non-empty text, got "
                    f"{request.source_session_id!r}"
                )
            _reject_unsafe_session_id(request.source_session_id)
        if not isinstance(request.allow_unlisted_push, bool):
            raise SpawnError(
                "allow_unlisted_push must be true or false, got "
                f"{request.allow_unlisted_push!r}"
            )
        if request.allow_unsigned_source is not None:
            if request.allow_unsigned_source != request.source_session_id:
                raise SpawnError(
                    "allow_unsigned_source must exactly match the selected "
                    "source_session_id"
                )
        if request.session_metadata is not None and not isinstance(
            request.session_metadata, dict
        ):
            raise SpawnError("session_metadata must be a JSON object")
        # The flag *arguments* the platform emits. Absent is the normal case
        # and says nothing; present and unusable is refused here rather than
        # discovered by the child, which can only report it by exiting 2 — after
        # the session exists on paper.
        #
        # ``harness`` is in this loop rather than trusted from ``body["harness"]``
        # for both halves of that sentence. A dash-leading value ("-x") is an
        # accepted spawn that never existed: the port is drawn, the token minted,
        # the entry registered and the run tracked before the child exits 2. A
        # non-str is worse — ``extra_args`` is coerced on the way into argv and
        # this is not, so a number reaches ``Popen`` and raises ``TypeError``,
        # which the ``(OSError, ValueError)`` handler around it does not catch:
        # a 500 with the master fd of the PTY leaked, once per request.
        for name in ("preset", "agents", "model", "harness"):
            value = getattr(request, name)
            if value is None:
                continue
            if not isinstance(value, str) or not value.strip():
                raise SpawnError(f"{name} must be non-empty text, got {value!r}")
            _reject_option_value(name, value)
        if request.agents is not None:
            _reject_empty_agent_selection(request.agents)
        if request.effort is not None:
            effort = request.effort.strip().lower() if isinstance(request.effort, str) else None
            if effort not in EFFORT_LEVELS:
                raise SpawnError(
                    f"effort must be one of {', '.join(EFFORT_LEVELS)}, got {request.effort!r}"
                )
            request = replace(request, effort=effort)
        if request.slot is not None:
            if not isinstance(request.slot, str) or not request.slot.strip():
                raise SpawnError(f"slot must be non-empty text, got {request.slot!r}")
            # A contradiction rather than a precedence question, like
            # ``no_repo`` beside a repo URL: dropping either one silently would
            # grant a slot against a service the session never opened.
            if request.preset is not None:
                raise SpawnError(
                    f"slot {request.slot!r} is set together with preset "
                    f"{request.preset!r}: a slot supplies its own preset, so name "
                    "one or the other"
                )
        # A contradiction rather than a precedence question: silently dropping
        # one of the two would mean a caller believing it named a repository and
        # a session that has none, or the reverse.
        if request.no_repo and (request.repo_url or request.identity_repo_url):
            named = _scrub_credentials(request.repo_url or request.identity_repo_url)
            raise SpawnError(
                f"no_repo is set together with a repo URL ({named!r}): a session "
                "either has no repository (spec D17) or belongs to one, so say which"
            )
        return request

    def _classify_target(self) -> "SpawnRequest":
        """Apply spec §6.5's target classification, returning the request to use.

        Special targets pass through (the handler owns them). A repository-class
        target moves into ``repo_url`` when that is unset, is dropped in favour
        of ``repo_url`` when both name the same repository
        (:func:`_same_repository`), and is refused as "two repositories named"
        otherwise; a filesystem path is refused outright because the platform
        has no filesystem to resolve it against. A reference target keeps its
        place and gets ``repo_url`` from :func:`work_repo.utils.repository_of`,
        so the clone comes from the repository and never from the document URL
        (#523). An ``other`` target is kept only when there is a repository to
        clone: ``repo_url``, or failing that the daemon's ``LMER_REPO_URL``
        (:func:`lmer_platform.config.configured_repo_url`).

        The daemon default stands in only for the repository a target needs. A
        request with neither a target nor a ``repo_url`` is still refused
        (spec §6.5) by :meth:`validate`, however the daemon was started.
        """
        target = self.target if isinstance(self.target, str) else None
        klass = classify_target(target)
        if klass == "special":
            return self
        if self.no_repo or self.identity_repo_url:
            # ``no_repo`` means there is no repository at all (spec D17), so the
            # target's class never becomes one. A caller-supplied
            # ``identity_repo_url`` is a statement of where the run already
            # belongs, so the target stays the clone positional and never
            # becomes the repository of record.
            return self
        if klass == "repository":
            if target is not None and target.startswith(("/", ".")):
                raise SpawnError(
                    f"target {_scrub_credentials(target)!r} is a local filesystem "
                    "path: the platform has no filesystem to resolve it against, "
                    "so name the repository with repo_url instead"
                )
            if self.repo_url and _same_repository(target, self.repo_url):
                # The run dialog prefills repo_url, so typing the repository as
                # the target too names one repository twice. The explicit
                # repo_url is the spelling kept.
                return replace(self, target=None)
            if self.repo_url:
                # Both are clone URLs, and either may carry a token; the
                # refusal reaches an API reply and the event log.
                raise SpawnError(
                    f"two repositories named: the target "
                    f"{_scrub_credentials(target)!r} is a repository and "
                    f"repo_url {_scrub_credentials(self.repo_url)!r} is set"
                )
            recorded = _plain_repo_url_from_target(target) or target
            return replace(self, target=None, repo_url=recorded)
        if klass == "reference":
            if self.repo_url:
                return self
            derived = repository_of(target)
            return replace(self, repo_url=derived) if derived else self
        if klass == "other":
            # The daemon's ``LMER_REPO_URL`` counts: :func:`_repo_urls` already
            # makes it the repository of record for every spawn that names none,
            # and spec §6.5's ``repo_url`` is that repository. Folding it in here
            # is what puts ``--repo`` on the command line, since the target
            # cannot carry the clone.
            fallback = None if self.repo_url else configured_repo_url()
            if fallback:
                return replace(self, repo_url=fallback)
            if not self.repo_url:
                raise SpawnError(
                    f"target {_scrub_credentials(target)!r} is not a repository, "
                    "a work item or a known thread: name the repository with "
                    "repo_url"
                )
            return self
        return self


def _session_metadata(request: SpawnRequest) -> dict:
    """Compose platform metadata through the shared session-record policy."""
    effort = request.effort or os.environ.get(REASONING_EFFORT_ENV) or None
    return session_record.compose_launch_metadata(
        request.session_metadata,
        harness=request.harness,
        model=request.model,
        effort=effort,
        config={
            "preset": request.preset,
            "agents": request.agents,
            "slot": request.slot,
        },
    )


@dataclass
class SpawnResult:
    """The session that was started.

    ``host``/``project``/``slug`` are the *run's* identity; ``control_host`` and
    ``control_port`` are where the session itself answers. The two are unrelated
    addresses that both want the word "host", hence the prefix.

    ``control_port`` is optional only so a caller can synthesize a result without
    a live session; a real spawn always fills it in.

    ``warning`` is how a spawn that *succeeded* still reports that something was
    lost: :func:`_untracked_run_warning`'s case, a session whose run has no
    identity and is therefore never recorded, and — since a spawn can name the run
    it starts — a title that was not stored (:func:`_write_run_meta`,
    :func:`_dropped_meta_warning`). Both are things the session survives, which is
    why they ride on a result rather than raising. ``None`` on the ordinary path,
    so a caller can show it unconditionally.
    """

    session_id: str
    pid: int
    log_path: Path
    host: Optional[str]
    project: Optional[str]
    slug: Optional[str]
    command: list
    control_host: str = _CONTROL_HOST
    control_port: Optional[int] = None
    warning: Optional[str] = None
    model: Optional[str] = None
    #: The execution uid this spawn minted (spec §6.2) — the run's key segment
    #: on a schema-2 mirror. ``None`` for a schema-1 launch, which keys by slug.
    uid: Optional[str] = None

    def launch_settings(self) -> dict:
        """Read available launch facts without delaying the spawn acknowledgement."""
        try:
            payload = json.loads(ports_file_for(self.session_id).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        return {
            "model": self.model or _reported_model(payload),
            "effort": _reported_effort(payload),
        }

    def to_dict(self) -> dict:
        run = {"host": self.host, "project": self.project, "slug": self.slug}
        # Only when minted, so a schema-1 reply is byte-identical to what it was.
        if self.uid is not None:
            run["uid"] = self.uid
        return {
            "session_id": self.session_id,
            "pid": self.pid,
            "log_path": str(self.log_path),
            "run": run,
            # Present even when empty: a client that only renders a truthy value
            # needs no knowledge of which spawns can produce one.
            "warning": self.warning,
            # Where to reach the session, and pointedly not how to authenticate
            # to it: this dict is the spawn API's response body. The bearer token
            # is available to processes on this host that can read the 0600 file
            # named by the entry's ``control.token_ref`` — see read_control_token.
            "control": {"host": self.control_host, "port": self.control_port},
            "command": self.command,
            **self.launch_settings(),
        }


def resolve_lmer_bin(config: PlatformConfig) -> str:
    """Locate the ``lmer`` executable to spawn.

    Config wins so an operator can point at a specific checkout; otherwise
    ``PATH``. Failing to find it is an error rather than a hopeful ``"lmer"``,
    because the resulting failure would otherwise surface as an opaque ENOENT
    inside a drain thread rather than at the call site.
    """
    configured = getattr(config, "lmer_bin", None)
    if configured:
        return str(configured)
    found = shutil.which("lmer")
    if not found:
        raise SpawnError(
            "cannot find the `lmer` executable on PATH — set lmer_bin in "
            "config.json to its full path"
        )
    return found


def derive_run_identity(
    request: SpawnRequest,
    repo_url: Optional[str],
    config: Optional[PlatformConfig] = None,
) -> tuple:
    """Predict ``(host, project, slug)`` for the run this spawn will create.

    Mirrors what the container itself will compute: the slug from
    ``run_state.derive_slug`` and the host/project from the repo URL
    (:func:`derive_repo_identity`, which is also where the multi-remote fold
    lives). Returns ``None`` components when the repo URL is absent or
    unparseable — the session still runs, it just cannot be joined to a run dir
    until its state is pushed.

    The URL is a parameter rather than ``request.repo_url`` because deriving an
    identity from one and recording one as the run's repo are separable; see
    :func:`_repo_urls` for which is which.
    """
    slug = run_state.derive_slug(request.taskdef, request.target or "")
    host, project = derive_repo_identity(repo_url, config)
    return host, project, slug


def derive_repo_identity(
    repo_url: Optional[str], config: Optional[PlatformConfig] = None
) -> tuple:
    """``(host, project)`` the run of a launch at *repo_url* is filed under.

    The URL's own parse, unless the work repo's registry says that URL is a
    remote of a project it knows — then that project's PRIMARY remote, because
    the project dir the record lands in is placed across the registry's union
    (D8) and LISTED under the primary. Deriving from the launch URL verbatim gave
    one directory two identity keys, one tracked and one listed, which is the
    defect :func:`lmer_platform.workrepo.primary_remote_identity` sets out in
    full: the adoption picker offering an already-tracked run, adopting it
    doubling that run's index row, and :func:`_refuse_if_run_is_live` not seeing
    two launches through two remotes as one run.

    ``(None, None)`` when neither can answer, which is the case
    :func:`_untracked_run_warning` speaks to — and it stays that case, since the
    fold is best-effort by construction and never a refusal.

    *config* is how the manifest reaches identity, and it is the smallest thing
    that could: it names the daemon's own mirror of the work repo (spec D24),
    which is where the registry already is and which both callers of this pair
    already hold (:func:`spawn_session`,
    :func:`lmer_platform.api._work_repo_taskdef_dirs`, which reads the same
    registry one call later through ``_plexus_project_dir``). No second manifest
    reader, no new field on :class:`SpawnRequest` for callers to fill in
    differently, and no ambient lookup a test cannot see. Omitted — a caller
    deriving an identity with no orchestrator around it — the answer is the URL's
    own parse, exactly as it was before this existed.
    """
    folded = workrepo.primary_remote_identity(config, repo_url)
    return folded if folded is not None else _parse_repo_url(repo_url or "")


def _identity_url_from_target(target: str) -> Optional[str]:
    """A repo URL read out of *target*, to identify the run by. ``None`` if it isn't one.

    Reuses ``cli._derive_repo_url_from_task_target``, which is not merely "a
    parser that exists": it is the *same* helper ``lmer`` runs on the target one
    line before it resolves the repository, so for a resource URL its answer
    already **is** the URL the child ends up cloning. ``_parse_repo_url`` of it is
    therefore the very ``LMER_REPO_HOST``/``LMER_REPO_PROJECT`` pair the container
    exports and files the run directory under. A second parser here would be a
    second opinion, and the one that disagreed would name a run dir that never
    appears.

    Which is also why the derived spelling is passed through as-is rather than
    normalised to the ``https://host/project`` form
    :func:`lmer_platform.answer._identity_repo_url` builds: with no token for the
    host that helper answers in SSH shape, and the identity ``lmer`` computes from
    *that* string is what the run dir gets. The two spellings do agree now that
    the parser reads them the same way — until T48 its SSH branch stripped
    ``.git`` as a character class, so ``group/project`` read back as
    ``group/projec`` and re-spelling the URL here predicted a run directory the
    container never created — but that agreement is a property of
    ``_parse_repo_url``, not of this call, and re-spelling a URL to derive an
    identity from is the one way this can be wrong while looking right.

    Credentials come off first. The helper looks up a host token and returns
    ``https://oauth2:<token>@…`` when it finds one — which a daemon holding tokens
    for its own forge does as a matter of course — and this value goes on to be
    logged and, when the identity does not parse, quoted back to the caller. The
    scrub cannot cost the identity: ``_parse_repo_url`` takes the host from the
    netloc after the ``@`` either way. It is not enough on its own, which is why
    the value is *identity only* (see :func:`_repo_urls`) — but it is what makes
    the value safe to say out loud.
    """
    derived = _derive_repo_url_from_task_target(target or "")
    if not derived:
        return None
    scrubbed = _scrub_credentials(derived) or None
    if scrubbed:
        # Said once per spawn, because a run filed under a project the request
        # never named is otherwise a mystery in the fleet view — and because this
        # is the line that would have explained the row nobody could find. Safe to
        # log only *because* of the scrub above: platform logs are read and pasted.
        logger.info(
            "platform_spawn_identity_from_target target=%s repo=%s — identity "
            "derived from the target; not recorded as the run's repo",
            target, scrubbed,
        )
    return scrubbed


def _repository_spelling(url: str) -> str:
    """*url* reduced to what names a repository, for comparing two spellings.

    Credentials off (transport material, :func:`_scrub_credentials`), a trailing
    ``/`` and ``.git`` off, and the host lowercased — DNS names are
    case-insensitive and nothing else in a URL is guaranteed to be. The scheme
    is kept: ``ssh://`` and ``https://`` clone through different transports, and
    deciding they are one repository is the forge's call, not this one's.
    """
    text = (_scrub_credentials(url) or "").strip().rstrip("/")
    if text.endswith(".git"):
        text = text[: -len(".git")].rstrip("/")
    scheme, sep, rest = text.partition("://")
    if sep:
        host, slash, path = rest.partition("/")
        return f"{scheme.lower()}://{host.lower()}{slash}{path}"
    # scp-like ``user@host:path``.
    user, at, rest = text.rpartition("@")
    host, colon, path = rest.partition(":")
    return f"{user}{at}{host.lower()}{colon}{path}"


def _same_repository(target: str, repo_url: str) -> bool:
    """Whether a repository-class *target* and *repo_url* name one repository."""
    named = repository_of(target) or target
    return _repository_spelling(named) == _repository_spelling(repo_url)


def _plain_repo_url_from_target(target: str) -> Optional[str]:
    """Return a repository URL used directly as *target*, or ``None``.

    A thin call into :func:`work_repo.utils.classify_target`'s ``repository``
    class and :func:`work_repo.utils.repository_of`, so the platform and the
    container's copy of the classifier can never disagree about what a plain
    repository URL is. The three deltas the classifier records apply here too:
    ``.git`` is tested first (``github.com/a/b/c.git`` is a repository),
    ``file:///path`` and ``git://`` are accepted.

    Embedded HTTP credentials are transport material, not repository identity,
    so they are stripped before the URL becomes the repository of record. Bare
    SSH userinfo (``git@``) is protocol plumbing and is preserved.
    """
    if not target or classify_target(target) != "repository":
        return None
    recorded = repository_of(target)
    if not recorded:
        return None
    parsed = None
    if not recorded.startswith("git@"):
        try:
            parsed = urlparse(recorded)
        except ValueError:
            parsed = None
    if parsed is not None and parsed.scheme.lower() in {"http", "https"}:
        recorded = _scrub_credentials(recorded) or None
    if not recorded:
        return None
    host, project = _parse_repo_url(recorded)
    if not host or not project:
        return None
    logger.info(
        "platform_spawn_repo_from_target repo=%s — plain repository URL target "
        "available as repository evidence",
        recorded,
    )
    return recorded


def _repo_urls(request: SpawnRequest) -> tuple:
    """``(recorded, identity)`` — the run's repo of record, and what to derive from.

    Two values because they are two different claims, and conflating them is how
    a run acquires a URL nobody gave it. *recorded* goes into the session's
    registry entry and, through :func:`lmer_platform.runs.track`, into the
    tracked index as the run's ``repo``; from there every later verb believes it,
    which is why :class:`lmer_platform.resume.RepoUrlRequired` refuses to invent
    one. *identity* only has to parse back to the run's own host and project, so
    a caller that can reconstruct those (:mod:`lmer_platform.answer`, for an
    adopted run that recorded no URL) can be joined to its session without
    leaving a fabricated URL behind.

    The ``LMER_REPO_URL`` fallback keeps a daemon started with one exported
    working for a caller that supplies nothing, and stops at the two cases where
    it would be filing a session under a repository nobody named:

    - ``no_repo``, where there is no repository at all (spec D17) — the case the
      fallback silently broke, since the assistant sets ``repo_url=None``
      deliberately and would otherwise be recorded against whatever the daemon's
      shell happened to export;
    - a caller that supplied its own ``identity_repo_url``, which is a caller
      saying it already knows where this run belongs.

    A plain repository-URL target is also evidence: it is the clone target the
    caller supplied, so it becomes both the record and identity when no stronger
    source is present. The ordering keeps a supplied ``repo_url`` first, an
    exported ``LMER_REPO_URL`` next, and a caller-supplied ``identity_repo_url``
    ahead of either target shape.

    What a target contributes depends on its class (spec §6.5,
    :func:`work_repo.utils.classify_target`):

    - a **reference** target (a document URL) *is* recorded:
      :meth:`SpawnRequest.validate` has already set ``repo_url`` to
      :func:`work_repo.utils.repository_of` of it (#523), so it arrives here as
      the request's own ``repo_url``. The clone must come from the repository,
      not the page, and ``--repo`` is how ``lmer`` is told so — which needs a
      repository of record;
    - a **work-item** target (merge request, pull request, issue) remains the
      **last** source of identity and never a source of record
      (:func:`_identity_url_from_target`).

    The concern that kept every derived URL out of the record —
    :class:`lmer_platform.resume.RepoUrlRequired`, which
    :func:`lmer_platform.answer._identity_repo_url` sets out at length — is about
    a URL *reconstructed* from a host token: ``_derive_repo_url_from_task_target``
    picks the clone transport by whichever token the daemon holds and can bake
    that token in, and a recorded reconstruction round-trips, so a run whose
    repo was derived once would pass ``RepoUrlRequired`` forever on a URL nobody
    supplied. ``repository_of`` is neither: it is the one classifier's pure,
    credential-free reading of the URL the caller typed — the same function the
    container resolves the target with — so recording it records what was named,
    not what a token chose. A work-item target still goes through the
    token-driven derivation, which is why it still records nothing.
    """
    if request.no_repo:
        return None, None
    recorded = request.repo_url or (
        None if request.identity_repo_url
        else configured_repo_url()
    )
    if recorded is None and not request.identity_repo_url:
        recorded = _plain_repo_url_from_target(request.target)
    identity = (
        recorded
        or request.identity_repo_url
        or _identity_url_from_target(request.target)
    )
    return recorded, identity


def _untracked_run_warning(request: SpawnRequest, repo_url: Optional[str]) -> str:
    """What is lost when a spawn cannot work out the run's identity, in one line.

    Written for the person who typed the target, because that is who can fix it,
    and returned rather than only logged: it rides back on
    :attr:`SpawnResult.warning` and out through ``POST /api/sessions``. The failure
    it describes is silent by nature — the session starts, runs and looks entirely
    healthy, and the only visible symptom arrives minutes later when its row leaves
    the fleet view along with its registry entry — so a line in the daemon's log is
    not where it belongs.

    Names the cause as well as the consequence, since the two fixes are different:
    a URL that did not parse is a typo, while nothing-to-derive-from is a target
    that names no repository and needs one supplied beside it.
    """
    if repo_url:
        cause = (
            f"the repository URL {_scrub_credentials(repo_url)!r} does not parse "
            "into a host and project"
        )
    else:
        cause = (
            f"no repository URL was given, {ENV_REPO_URL} is not set, and the "
            f"target {_scrub_credentials(request.target)!r} is not a merge "
            "request, pull request or issue URL to read one out of"
        )
    warning = (
        f"this run has no identity ({cause}), so it is not tracked at all: the "
        "session appears in the fleet view only while it is alive, and its row "
        "disappears when it exits. Give a repository URL, or a target that names "
        "a merge request, pull request or issue."
    )
    # A spawn that named the run loses that too, and in the same breath: the note
    # is attached to a *tracked* run, and there is none.
    lost = _dropped_meta_warning(request)
    return warning if lost is None else f"{warning} Also, {lost}"


def _dropped_meta_warning(request: SpawnRequest) -> Optional[str]:
    """The note a spawn asked for and this orchestrator had nowhere to put.

    ``None`` when the spawn named neither field, which is the ordinary spawn — a
    warning that also fires when nothing was asked for is one operators learn to
    skip, the same argument the ``no_repo`` branch of :func:`spawn_session` makes
    about the untracked warning itself.

    One sentence for two callers (a run with no identity, and a session with no
    repository at all), because the caller's move is the same in both: nothing was
    lost that a later ``POST /api/runs/meta`` cannot set, if the run ever becomes
    one this orchestrator tracks.
    """
    if request.title is None and request.description is None:
        return None
    return (
        "the title and description this spawn carried were not stored: metadata is "
        "this orchestrator's note about a run it tracks, and this session has no "
        "tracked run to attach one to. Set it with POST /api/runs/meta if the run "
        "is adopted later."
    )


def _write_run_meta(
    request: SpawnRequest, host: str, project: str, slug: str
) -> Optional[str]:
    """File the run under the spawn's title and description. Returns any warning.

    After :func:`lmer_platform.runs.track` and not before: :func:`meta.write`
    refuses a run this orchestrator does not track, which one line earlier this run
    was. The text itself is ``meta``'s business — one line, control characters gone,
    bounded — and stays that way here: this passes both fields through untouched
    and lets that module refuse what it will not take.

    A refusal is a warning rather than an exception, and that is a decision about
    ordering rather than about severity. By the time this runs the container has
    started, the session is registered and the run is tracked; raising would report
    a failed spawn for a session that is working, and there is nothing to undo it
    with. So the run keeps its slug in the fleet view, and the caller is told the
    label did not take.

    ``None`` when there was nothing to write, which is every spawn that named
    neither field.
    """
    if request.title is None and request.description is None:
        return None
    try:
        meta.write(
            host, project, slug,
            title=request.title,
            description=request.description,
        )
    # StoreError beside the refusal because a snapshot that cannot be written is
    # the same outcome from the caller's side, and it must not become a traceback
    # out of a spawn that succeeded either.
    except (meta.MetaError, StoreError) as exc:
        logger.warning(
            "platform_spawn_run_meta_refused host=%s project=%s slug=%s error=%s "
            "— the run is tracked and running, without the note",
            host, project, slug, exc,
        )
        return (
            "the run was started and tracked, but this orchestrator's note about it "
            f"was not stored: {exc}. It appears in the fleet view under its slug; "
            "set a title with POST /api/runs/meta."
        )
    return None


def _write_run_references(
    request: SpawnRequest, host: str, project: str, slug: str
) -> Optional[str]:
    """Attach the spawn's reference threads to the run it just tracked (#414).

    Nothing is connected and nothing is told here: the daemon's own tick tells the
    run once its bus is up, which is the only moment there is anything to tell.

    A refusal is a warning rather than an exception, for :func:`_write_run_meta`'s
    reason — by the time this runs the session is up. A warning and not only a log
    line, because a 201 with nothing said is how the operator's context thread
    goes missing.
    """
    if not request.references:
        return None

    lost = []
    for item in request.references:
        try:
            run_references.add(
                host, project, slug, item.get("permalink"),
                title=item.get("title"), by="operator",
            )
        except Exception as exc:
            logger.warning(
                "platform_spawn_reference_refused host=%s project=%s slug=%s error=%s "
                "— the run is running, without that reference",
                host, project, slug, exc,
            )
            lost.append(f"{item.get('permalink')} ({exc})")
    if not lost:
        return None
    return (
        "the run was started and tracked, but "
        f"{len(lost)} reference thread(s) were not attached to it: {'; '.join(lost)}. "
        "Add them from the run's thread menu, or with POST "
        "/api/sessions/{id}/references."
    )


def log_path_for(session_id: str) -> Path:
    """Where the *host-side* tee of a session's PTY lands.

    One of two logs a session can have, and no longer the log of record for a
    session whose image writes the other one — see
    :func:`container_log_path_for` for which is which and
    :func:`lmer_platform.session_io.canonical_log` for the choice between them.
    """
    return logs_dir() / f"{session_id}.log"


def container_log_dir_for(session_id: str) -> Path:
    """Host directory the session's *own* log is written into, from inside.

    Beside the PTY log and the facts file, in ``logs/``, because it is the same
    kind of thing: per-session state the platform owns and reads. It gets a
    directory rather than being a bare file for the reason the whole feature turns
    on — the platform must be able to tell "this session writes its own log" from
    "this session's image predates that" *without asking about versions*, and a
    directory it creates is a question, while the file the container's supervisor
    writes inside it is the answer. Bind-mounting a file instead would answer yes
    before anything had been written, which is the one answer that cannot be
    recovered from.
    """
    return logs_dir() / f"{session_id}.session"


def container_log_path_for(session_id: str) -> Path:
    """Host path of the log the session's own supervisor writes (issue #150).

    The transport is a mounted directory: exactly the shape the transcript (T22)
    and ask channel (T23) already use, and the same "the container writes, the host
    reads" relationship the facts file (:func:`ports_file_for`) has, differing only
    in which side of the mount the writer sits on. It exists because the host tee
    dies with the process that owns the PTY master, so a daemon restart used to
    degrade every session's scrollback to whatever the control plane could still be
    asked for (T36); this file is written by a process inside the container and
    survives anything short of the container itself.

    **Absent is a first-class answer, forever.** The file appears only if the
    session's image carries an ``lmer`` whose supervisor knows to write it
    (``lmer_cli.supervisor.SessionLog``), and the image is *not* this checkout: a
    session spawned from an older worker image never writes here, and everything
    about that session must work exactly as it did before. Nothing anywhere checks
    a version to decide; the read path probes for this path and falls back to
    :func:`log_path_for`.

    The file name comes from :data:`lmer_cli.supervisor.SESSION_LOG_NAME` rather
    than being spelled again, so the two halves of the mount cannot drift.
    """
    return container_log_dir_for(session_id) / SESSION_LOG_NAME


def ports_file_for(session_id: str) -> Path:
    """Where the spawned ``lmer`` reports what it could only learn at launch.

    The ports first, and the reason the file is named after them: the platform
    cannot know those in advance — ``lmer`` picks free ports at launch — so it
    hands the child a path to write them to (``LMER_PLATFORM_PORTS_FILE``,
    honored by ``lmer_cli.cli``). A file rather than an import keeps ``lmer_cli``
    free of any dependency on this package.

    T51 put the session-resolved model through the same channel, and #318 added
    the resolved harness (see :func:`absorb_ports`). Both have the same shape:
    known only inside the launch and unguessable here — the daemon's environment
    is not evidence about a preset/model-selected run. The name stayed as it is
    on both sides: it is an interface between independently-installed programs,
    and an older ``lmer`` writing a ports-only file into a newer platform is
    exactly the case that must keep working.
    """
    return logs_dir() / f"{session_id}.ports.json"


def _transcripts():
    """The :mod:`lmer_platform.transcripts` module, imported on demand.

    Imported inside a function rather than at module scope because
    :mod:`lmer_platform.session_io` imports *this* module and
    :mod:`lmer_platform.transcripts` imports ``session_io`` — a top-level import
    here would close that cycle and try to read this module's names before they
    exist. One named seam so the reason is stated once for every caller that
    needs it; same lazy-import shape as ``lmer_cli.harness.known_harnesses``.
    """
    # deferred: cycle — lmer_platform.transcripts imports this module at top (via lmer_platform.session_io)
    from . import transcripts

    return transcripts


def exit_file_for(session_id: str) -> Path:
    """Where ``lmer`` records its container's exit code (#444).

    Read when no daemon heard the exit: the container ended while the platform
    was down, and the follower that saw it — a restart does not end it — removed
    the container, so the runtime can no longer say.
    """
    return logs_dir() / f"{session_id}.exit.json"


def read_exit_file(session_id: str) -> Optional[int]:
    try:
        record = json.loads(exit_file_for(session_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    code = record.get("exit_code") if isinstance(record, dict) else None
    return code if isinstance(code, int) and not isinstance(code, bool) else None


def transcript_dir_for(session_id: str) -> Path:
    """Host directory a session's harness transcripts land in.

    Thin pass-through to :func:`lmer_platform.transcripts.session_transcript_dir`
    — the chat view's *primary* resolution, derived from the session id and
    needing no recorded state, which is what makes this wiring a mount and
    nothing else. Kept here so the spawn side has one name for it and callers do
    not have to know which module owns the layout.
    """
    return _transcripts().session_transcript_dir(session_id)


def _prepare_transcript_dir(session_id: str) -> Optional[Path]:
    """Create the session's transcript directory 0700. ``None`` if that failed.

    0700 because the directory is about to hold everything the session said,
    quoted commands and all, and because it is mounted read-write into a
    container — the mode is what keeps other users on the host out of it. Created
    with the mode rather than chmod'ed into it (``os.mkdir`` applies
    ``mode & ~umask``, so the directory is never *wider* than 0700 for an
    instant), then chmod'ed to make the mode exact under any umask and to correct
    a directory that somehow already existed.

    Fail-soft, unlike the control token: a session with no transcript directory
    is exactly the pre-T22 status quo — the terminal is still the complete record
    — so it warns and skips the mount rather than refusing to start a session
    someone is waiting for.
    """
    directory = transcript_dir_for(session_id)
    mode = _transcripts().SESSION_DIR_MODE
    try:
        # The parent through the store: mkdir(mode=...) is leaf-only, and the
        # transcript ROOT was taking the umask around 0700 leaves (T93 finding).
        store.ensure_state_dir(directory.parent)
        directory.mkdir(mode=mode, exist_ok=True)
        directory.chmod(mode)
    except OSError as exc:
        logger.warning(
            "platform_transcript_dir_unusable id=%s path=%s error=%s — the "
            "session runs without a transcript mount; the PTY log is the "
            "complete record",
            session_id, directory, exc,
        )
        return None
    return directory


def _container_dir_key(container_dir: str) -> str:
    """*container_dir* as the runtime will compare it: no trailing slash.

    Exact equality on the normalised path and nothing else. A *nested* path is
    not a collision — the runtime mounts ``/a`` and ``/a/b`` happily — and
    guessing at nesting here would refuse mounts that work.
    """
    return str(PurePosixPath(container_dir))


def _below_destination(destination: str, ancestor: str) -> bool:
    """Whether *destination* is strictly below *ancestor*.

    Compared as path components rather than as a string prefix: ``/home/dev2``
    starts with ``/home/dev`` and is nowhere below it. *Strictly*, because an
    equality is a collision and is reported as one, with its own reason.
    """
    parts = PurePosixPath(destination).parts
    top = PurePosixPath(ancestor).parts
    return len(parts) > len(top) and parts[:len(top)] == top


def _below_container_home(destination: str) -> bool:
    """Whether *destination* is strictly below :data:`CONTAINER_HOME`.

    Named after the rule it enforces — the container home is the ancestor a
    declared session directory has to be under.
    """
    return _below_destination(destination, CONTAINER_HOME)


def _covered_destination(destination: str, *owners: dict) -> tuple:
    """The first destination in *owners* that *destination* contains, and its owner.

    ``(None, None)`` when it contains none of them. An exact match is not
    "covered" — that is the equality collision, which is reported separately and
    with its own reason. Components again, for the reason
    :func:`_below_container_home` gives.
    """
    parts = PurePosixPath(destination).parts
    for mapping in owners:
        for other, owner in mapping.items():
            other_parts = PurePosixPath(other).parts
            if len(other_parts) > len(parts) and other_parts[:len(parts)] == parts:
                return other, owner
    return None, None


def _reserved_session_destinations() -> dict:
    """``{container path: what already owns it}`` for a user harness's ``session_dir``.

    Every entry is a destination this spawn (or ``lmer`` itself) already mounts
    something at, so a drop-in manifest naming one of them is a claim on
    somebody else's mount. What that costs depends on which flag delivers the
    mount:

    * the harness session directories, the ask channel and the session log
      arrive as ``--mount-dir``, and that parser dedupes duplicate destinations
      itself — warn, last wins (:func:`lmer_cli.cli.parse_dir_mount_specs`). So
      the drop-in's mount would quietly take over what lands at a platform
      destination, the same silent redirect :func:`_reject_mount_hijack` refuses
      for a caller's own ``--mount-dir``.
    * ``/workspace`` and ``/Agents/global`` are ``lmer``'s own ``-v`` mounts,
      which no dedupe sees. The docker *client* sends both binds unmerged
      (measured on 29.6.2), so the refusal is the daemon's — one drop-in line
      would abort *every* platform spawn, on every harness, until the file was
      found and edited.

    The manifest field's own contract is warn-and-ignore
    (:func:`lmer_cli.user_harnesses._parse_session_dir`), so the collision is
    checked here, at the site that knows what the platform mounts.

    Built from the constants where there are constants and from literals where
    ``lmer``'s own layout has none. The built-in harnesses' declared directories
    are in it too: they are mounted on every spawn regardless of which harness
    the session resolves to (:func:`_transcript_mount_flags`).
    """
    reserved = {
        _container_dir_key(harness.session_dir): f"the built-in {name} harness"
        for name, harness in HARNESSES.items()
        if harness.session_dir
    }
    reserved.update({
        _container_dir_key(codex_config.CONTAINER_DIR): "the run's Codex configuration",
        _container_dir_key("/workspace"): "the session's workspace",
        _container_dir_key("/Agents/global"): "the agent-files tree",
        _container_dir_key(ask.CONTAINER_ASK_DIR): "the session's ask channel",
        _container_dir_key(uploads.CONTAINER_UPLOADS_DIR):
            "the session's chat upload store",
        _container_dir_key(statusline.CONTAINER_STATUS_DIR):
            "the session's status document",
        _container_dir_key(CONTAINER_SESSION_LOG_DIR): "the session's own log",
        _container_dir_key(CONTAINER_HARNESSES_DIR): "the user-harness drop-ins",
        _container_dir_key(CONTAINER_MOUNT_STAGING_DIR):
            "the mount staging area (lmer-internal)",
    })
    # The declared agent-memory paths (#325): nothing is mounted at these — the
    # entrypoint links them — and the linker skips a declared path that is
    # already a mountpoint, so a drop-in claiming one costs the assistant its
    # memory silently.
    reserved.update({
        _container_dir_key(declared): f"the built-in {name} harness's agent memory"
        for name, declared in memory.harness_memory_dirs().items()
    })
    return reserved


def _within_staging_area(destination: str) -> bool:
    """Whether *destination* is the staging directory or sits below it.

    A declared path in the staging area would put a mount on top of the
    platform's own staging layout and ask the linker to link a path to itself
    or to another harness's mount. Equality is answered here (not only by the
    reserved map) because :func:`_reject_mount_hijack` calls this where no
    reserved map exists.
    """
    staging = _container_dir_key(CONTAINER_MOUNT_STAGING_DIR)
    return (
        _container_dir_key(destination) == staging
        or _below_destination(destination, CONTAINER_MOUNT_STAGING_DIR)
    )


def _harness_session_dirs() -> dict:
    """``{harness name: the container directory it writes its session JSONL in}``.

    Read out of the registry (:func:`lmer_cli.harness.known_harnesses`, which
    merges user drop-ins into the built-ins) rather than listed here, because
    where a harness writes is a fact about that harness. The platform spawns
    claude, pi and codex but mounted only claude's projects directory, so a pi
    or a codex session's transcript died with its ``--rm`` container and the
    chat view drew a blank page for a run that had said plenty (#280).

    Each name becomes a host subdirectory name below, so a name that is not a
    single path component would put a mount outside the directory this session
    owns. The user-harness loader already refuses anything but
    ``[a-z][a-z0-9_-]*`` — this is that guarantee checked where it is depended
    on rather than trusted across a module boundary.

    A *user* harness's declared directory has to earn its mount, because that
    mount is made ``rw`` on every spawn whatever harness the session resolves to
    (:func:`_transcript_mount_flags`), and the host side of it is an empty 0700
    directory. Three things are asked of it, and failing any of them costs that
    harness its mount and nothing else:

    * it is not a destination the platform already mounts at
      (:func:`_reserved_session_destinations`) or one an earlier drop-in claimed.
      What that collision would cost is in that function's docstring: a silent
      redirect for the ``--mount-dir`` destinations, an aborted launch for
      ``lmer``'s own ``-v`` ones.
    * it is *strictly below* :data:`CONTAINER_HOME`. ``"/home/developer"``
      itself, ``/etc`` or ``/`` pass the manifest parser's shape check (absolute,
      no ``..``) and the equality check above, and would bind an empty directory
      over the container's home or its system tree — hiding the harness binaries
      in ``~/.npm-global/bin`` and ``~/.local/bin``, so no session on any harness
      could start.
    * it does not *contain* another destination this spawn mounts.
      ``/home/developer/.pi`` is neither equal to nor outside the home, and
      mounting an empty directory there hides whatever the image keeps beside
      pi's session directory — its configuration and its credentials.
    * it is not inside the mount staging area (:func:`_within_staging_area`),
      which is where a user harness's mount is actually bound.

    What passes is *declared*, and stays declared here: the staging of a user
    harness's mount destination happens afterwards
    (:func:`_harness_mount_destinations`), on paths these rules have already
    accepted, so the checks keep reading the path the manifest wrote.

    The checks cover the destinations the *platform* mounts, not the image's
    own layout or ``lmer``'s ``-v`` set: a declared directory that shadows,
    say, ``~/.npm-global`` is below the home, covers nothing in the reserved
    map, and still mounts — these rules narrow the blast radius, they do not
    make an arbitrary manifest safe.

    Built-ins are exempt: their declarations are fixed in this repository, so a
    bad one is not a runtime condition but an edit here, and the
    ``CONTAINER_TRANSCRIPT_DIR`` drift check below is the one that catches that
    class.
    """
    container_transcript_dir = _transcripts().CONTAINER_TRANSCRIPT_DIR
    reserved = _reserved_session_destinations()
    claimed = {}
    dirs = {}
    for name, harness in known_harnesses().items():
        if not harness.session_dir:
            continue
        if name in (".", "..") or name != Path(name).name:
            logger.warning(
                "platform_transcript_harness_name_refused harness=%r — a name "
                "that is not one path component cannot be a transcript "
                "subdirectory; this harness's transcript is not mounted out",
                name,
            )
            continue
        if harness.source_dir is not None:
            destination = _container_dir_key(harness.session_dir)
            owner = reserved.get(destination) or claimed.get(destination)
            if owner is not None:
                logger.warning(
                    "platform_transcript_session_dir_taken harness=%s path=%s "
                    "owner=%s — a second mount at one container path would "
                    "silently take over what lands there (or, for lmer's own -v "
                    "destinations, abort every session); this harness's "
                    "transcript is not mounted out and the session starts "
                    "without it",
                    name, harness.session_dir, owner,
                )
                continue
            if _within_staging_area(destination):
                logger.warning(
                    "platform_transcript_session_dir_in_staging harness=%s "
                    "path=%s staging=%s — that directory is where the platform "
                    "stages this harness's own mount, so a declaration inside it "
                    "would collide with the staging layout and with the "
                    "entrypoint's link; this harness's transcript is not mounted "
                    "out and the session starts without it",
                    name, harness.session_dir, CONTAINER_MOUNT_STAGING_DIR,
                )
                continue
            if not _below_container_home(destination):
                logger.warning(
                    "platform_transcript_session_dir_outside_home harness=%s "
                    "path=%s home=%s — the platform mounts a session directory "
                    "rw on every spawn, and an empty host directory bound over "
                    "the container home or a system path hides what the image "
                    "put there, harness binaries included; this harness's "
                    "transcript is not mounted out and the session starts "
                    "without it",
                    name, harness.session_dir, CONTAINER_HOME,
                )
                continue
            covered, covered_owner = _covered_destination(
                destination, reserved, claimed
            )
            if covered is not None:
                logger.warning(
                    "platform_transcript_session_dir_covers harness=%s path=%s "
                    "covers=%s owner=%s — an empty directory mounted over one "
                    "the platform mounts inside of hides what the container "
                    "keeps beside it, a harness's own configuration included; "
                    "this harness's transcript is not mounted out and the "
                    "session starts without it",
                    name, harness.session_dir, covered, covered_owner,
                )
                continue
            claimed[destination] = f"the {name} harness"
        dirs[name] = harness.session_dir
    if container_transcript_dir not in dirs.values():
        # Not a runtime condition: claude's mount destination, the constant the
        # reader and the redirect refusal are written against, and claude's
        # registry entry are one fact — the only way here is an edit to one of
        # them. Loud on every spawn beats a chat view that quietly reads a
        # directory nothing was mounted at.
        raise RuntimeError(
            f"no harness declares {container_transcript_dir!r} as its session "
            "directory: lmer_platform.transcripts.CONTAINER_TRANSCRIPT_DIR and "
            "lmer_cli.harness's claude entry have drifted apart"
        )
    return dirs


def _harness_mount_destinations() -> dict:
    """``{harness name: the container path its transcript subdirectory binds at}``.

    The declared directory (:func:`_harness_session_dirs`) for a built-in; a
    staged path under :data:`lmer_cli.mounts.CONTAINER_MOUNT_STAGING_DIR` for a
    user harness, whose declared parents the image may not ship — the runtime
    would create them root-owned and the harness would EACCES writing beside
    its mount (issue #293; the why lives on that constant). The declared path
    comes back as an entrypoint symlink (:func:`_harness_session_links`).
    """
    registry_entries = known_harnesses()
    destinations = {}
    for name, declared in _harness_session_dirs().items():
        entry = registry_entries.get(name)
        if entry is not None and entry.source_dir is not None:
            destinations[name] = f"{CONTAINER_MOUNT_STAGING_DIR}/sessions/{name}"
        else:
            destinations[name] = declared
    return destinations


def _harness_session_links() -> list:
    """``[(declared, staged)]`` for every harness whose mount is staged.

    The container entrypoint turns each pair into a symlink, so a harness still
    finds its session directory where its manifest says it is. Derived from the
    same two functions the mount is built from rather than recomputed, so a link
    can only ever name a destination this spawn also mounts.
    """
    destinations = _harness_mount_destinations()
    return [
        (declared, destinations[name])
        for name, declared in _harness_session_dirs().items()
        if destinations.get(name) not in (None, declared)
    ]


def _prepare_transcript_subdirs(directory: Path) -> list:
    """One transcript subdirectory per harness under *directory*, 0700.

    Returns ``[(host_dir, container_dir)]`` for the ones that could be created.
    Named after the harness, and *under* the session's own transcript directory,
    so everything a session writes stays inside the one tree the reader scans and
    the exit scrub rewrites: :func:`lmer_platform.transcripts.locate_sources`
    walks it recursively, so a file a level down is found without teaching the
    reader this layout, and a session that predates it — files at the root, from
    the days when claude's projects dir was mounted straight in — still reads.

    Created with the mode rather than chmod'ed into it, for the reason
    :func:`_prepare_transcript_dir` gives, and safe from the leaf-only pitfall it
    names (T93) because *directory* was made through the store there and a
    harness name is a single path component.

    Fail-soft per harness rather than per session: a subdirectory that cannot be
    made costs that one harness its transcript mount, the others still mount, and
    the session starts either way.
    """
    mode = _transcripts().SESSION_DIR_MODE
    prepared = []
    for name, container_dir in _harness_mount_destinations().items():
        subdir = directory / name
        try:
            subdir.mkdir(mode=mode, exist_ok=True)
            subdir.chmod(mode)
        except OSError as exc:
            logger.warning(
                "platform_transcript_subdir_unusable harness=%s path=%s error=%s "
                "— a session on this harness leaves no transcript behind; the PTY "
                "log is its complete record",
                name, subdir, exc,
            )
            continue
        prepared.append((subdir, container_dir))
    return prepared


def _transcript_mount_flags(mounts: list) -> list:
    """``lmer`` flags that mount each *mounts* pair in where its harness writes.

    ``rw`` is not optional here: the harness writes its JSONL into its directory
    for the life of the session. The container-side destinations come from
    :func:`_harness_mount_destinations` rather than being spelled out again, so
    the paths these mount at and the paths the harnesses reach — directly for a
    built-in, through the entrypoint's symlink for a staged user harness — are
    one fact. Every declared harness is mounted, not just the session's: which
    harness a request resolves to is decided inside the child ``lmer`` (flag,
    env, preset, model hint), so the alternative to a few empty directories is
    guessing — and guessing wrong is a session whose transcript is gone.
    """
    flags: list = []
    for host_dir, container_dir in mounts:
        flags += ["--mount-dir", f"{host_dir}:{container_dir}:rw"]
    return flags


def ask_dir_for(session_id: str) -> Path:
    """Host directory a session posts its questions into (spec D26).

    Pass-through to :func:`lmer_platform.ask.session_ask_dir`, kept here so the
    spawn side has one name for every per-session directory it mounts.
    """
    return ask.session_ask_dir(session_id)


def _prepare_ask_dir(session_id: str) -> Optional[Path]:
    """Create the session's ask channel 0700. ``None`` if that failed.

    Fail-soft, and the failure is honest rather than silent: with no directory
    the environment variable is not set either, so ``lmer-ask`` inside the
    container reports "not orchestrated" and exits instead of posting questions
    into a place nobody reads.
    """
    return ask.prepare_ask_dir(session_id)


def _ask_mount_flags(directory: Path) -> list:
    """``lmer`` flags that mount *directory* in as the session's ask channel.

    ``rw`` because the session writes its questions here; the platform writes
    the answers beside them. The container-side destination comes from
    :data:`lmer_platform.ask.CONTAINER_ASK_DIR`, the same constant the
    environment variable points at, so the mount and what the CLI reads cannot
    drift apart.
    """
    return ["--mount-dir", f"{directory}:{ask.CONTAINER_ASK_DIR}:rw"]


def status_dir_for(session_id: str) -> Path:
    """Host directory a session publishes its status document into (#248).

    Pass-through to :func:`lmer_platform.statusline.session_status_dir`, kept
    here so the spawn side has one name for every per-session directory it
    mounts.
    """
    return statusline.session_status_dir(session_id)


def _prepare_status_dir(session_id: str) -> Optional[Path]:
    """Create the session's status directory 0700. ``None`` if that failed.

    Fail-soft with an honest far end, as the ask channel is: with no directory
    the variable is blank too, so the harness publishes nothing rather than
    writing where nothing reads.
    """
    return statusline.prepare_status_dir(session_id)


def _status_mount_flags(directory: Path) -> list:
    """``lmer`` flags that mount *directory* in for the session's status document.

    ``rw`` because the harness rewrites the document on every render. The
    destination is the same constant the environment variable points at, so the
    mount and what the writer is told cannot drift apart.
    """
    return ["--mount-dir", f"{directory}:{statusline.CONTAINER_STATUS_DIR}:rw"]


def upload_dir_for(session_id: str, kind: str) -> Path:
    """Host directory holding the files the operator attaches to this session's
    chat (issue #246).

    Pass-through to :func:`lmer_platform.uploads.upload_dir_for`, kept here so
    the spawn side has one name for every directory it mounts. The *kind* is the
    argument because the two surfaces keep their uploads in different places —
    a worker's are its own, uber lmer's are the host's — and this is the layer
    that knows which is being started.
    """
    return uploads.upload_dir_for(session_id, kind)


def _prepare_upload_dir(session_id: str, kind: str) -> Optional[Path]:
    """Create the session's upload store. ``None`` if that failed.

    Fail-soft for the ask channel's reason, with the same honest far end: no
    directory means no ``LMER_UPLOADS_DIR``, so no prompt fragment tells the
    agent to look in a place nothing was mounted at, and
    :func:`lmer_platform.uploads.mounted_store` refuses the upload rather than
    writing a file nobody will read.
    """
    return uploads.prepare_upload_dir(upload_dir_for(session_id, kind))


def _upload_mount_flags(directory: Path) -> list:
    """``lmer`` flags that mount *directory* in as the session's upload store."""
    return uploads.mount_flags(directory)


def _prepare_container_log_dir(session_id: str) -> Optional[Path]:
    """Create the directory the session writes its own log into. 0700.

    0700 and owner-only for the same reason as the transcript directory: what
    lands in here is every byte the session drew, quoted credentials included, and
    it is mounted read-write into a container. Created with the mode rather than
    chmod'ed into it so it is never briefly wider, then chmod'ed to make the mode
    exact under any umask.

    Fail-soft, and the failure is precisely the pre-#150 status quo: with no
    directory the container's supervisor finds nothing mounted and writes no log,
    the host-side tee stays this session's only record, and the read path serves
    that — which is what it does for every session spawned from an older image
    anyway. Refusing to start a session over it would be trading a working session
    for a durability improvement.
    """
    directory = container_log_dir_for(session_id)
    mode = _transcripts().SESSION_DIR_MODE
    try:
        # Same leaf-only pitfall as the transcript root (T93 finding).
        store.ensure_state_dir(directory.parent)
        directory.mkdir(mode=mode, exist_ok=True)
        directory.chmod(mode)
    except OSError as exc:
        logger.warning(
            "platform_container_log_dir_unusable id=%s path=%s error=%s — the "
            "session writes no log of its own; the host-side PTY tee stays its "
            "record, as for a session from an older image",
            session_id, directory, exc,
        )
        return None
    return directory


def _container_log_mount_flags(directory: Path) -> list:
    """``lmer`` flags that mount *directory* in for the session's own log.

    ``rw`` because the container's supervisor creates and appends to the file in
    here for the life of the session. The destination comes from
    :data:`lmer_cli.supervisor.CONTAINER_SESSION_LOG_DIR` — the constant the writer
    itself reads — so the path this mounts at and the path that is written to are
    one fact rather than two that agree today.
    """
    return ["--mount-dir", f"{directory}:{CONTAINER_SESSION_LOG_DIR}:rw"]


class SessionChannels(NamedTuple):
    """What a session's side channels come to, once they are prepared.

    The caller never sees an individual directory, so it cannot grow a rule
    about one; :attr:`upload_dir` is out only because the registry entry wants
    it again.
    """

    #: ``lmer`` flags binding the prepared directories in, in insertion order.
    host_flags: list
    #: ``declared:staged`` pairs for the entrypoint's linker (#293).
    link_pairs: list
    #: Environment the child needs to know which channels it actually got.
    env: dict
    #: The chat-upload store, or ``None`` — read again by the registry entry.
    upload_dir: Optional[Path]


def _prepare_session_channels(session_id: str, kind: str) -> SessionChannels:
    """Create this session's side-channel directories and say what follows.

    One decision made once per channel: each is prepared, may fail to be, and
    has to be reflected in three places at once — a mount flag, possibly a link
    pair, and an environment variable saying whether the agent has the thing.

    A channel that could not be prepared is announced by **blanking** its
    variable rather than deleting it: the child is ``lmer``, which seeds its own
    environment from ``.env`` files first-wins, so a merely absent key is one a
    file may re-supply.

    :attr:`SessionChannels.host_flags` is in insertion order and the caller
    inserts it **once** — ``_with_host_flags`` puts flags straight after
    ``--fastapi``, so two calls would interleave them in reverse.
    """
    # One subdirectory per harness, so the file the chat view reads outlives the
    # container (`lmer` runs it --rm). Only for sessions the platform spawns:
    # persisting every lmer invocation's transcript is a separate decision.
    transcript_dir = _prepare_transcript_dir(session_id)
    transcript_mounts = (
        _prepare_transcript_subdirs(transcript_dir)
        if transcript_dir is not None
        else []
    )
    # The session's ask channel (T23).
    ask_dir = _prepare_ask_dir(session_id)
    # The directory is the offer; the file inside it is the session's answer, and
    # an image too old to write one (#150) reads as exactly that.
    container_log_dir = _prepare_container_log_dir(session_id)
    # One store per *host* (#325). Gated on the kind, not offered as a request
    # field — a worker's memory has its own route, the work repo.
    memory_dir = (
        memory.prepare_memory_dir() if kind == registry.ASSISTANT_KIND else None
    )
    if memory_dir is not None:
        memory.observe(memory_dir)
    # Where files attached to this session's chat land (#246). Every session gets
    # one; the kind decides only which store that is.
    upload_dir = _prepare_upload_dir(session_id, kind)
    # Where the session publishes what its own status line shows (#248). Every
    # session gets one: which harness the child resolves to is decided inside it,
    # and an unused directory is cheaper than a missing strip.
    status_dir = _prepare_status_dir(session_id)

    host_flags: list = []
    if transcript_mounts:
        host_flags += _transcript_mount_flags(transcript_mounts)
    if ask_dir is not None:
        host_flags += _ask_mount_flags(ask_dir)
    if container_log_dir is not None:
        host_flags += _container_log_mount_flags(container_log_dir)
    if memory_dir is not None:
        host_flags += memory.mount_flags(memory_dir)
    if upload_dir is not None:
        host_flags += _upload_mount_flags(upload_dir)
    if status_dir is not None:
        host_flags += _status_mount_flags(status_dir)

    # Filtered to mounts actually prepared: a link pair for a directory nothing
    # bound would have the entrypoint linking a path onto nothing.
    mounted_destinations = {container_dir for _, container_dir in transcript_mounts}
    link_pairs = [
        (declared, staged)
        for declared, staged in _harness_session_links()
        if staged in mounted_destinations
    ]
    if memory_dir is not None:
        # Staged like a user harness's session dir, and for the same ownership
        # reason (#293) — see lmer_platform.memory.
        link_pairs += memory.memory_links()

    env = {
        # Gates the prompt fragment telling an agent to read files out of a
        # directory this session may not have got.
        uploads.UPLOADS_DIR_ENV: (
            uploads.CONTAINER_UPLOADS_DIR if upload_dir is not None else ""
        ),
        # The flag an agent tests to know it was orchestrated at all.
        ask.ASK_DIR_ENV: ask.CONTAINER_ASK_DIR if ask_dir is not None else "",
        # A value without the mount would point the harness's writes at a
        # container-private directory nothing reads (#248).
        statusline.STATUS_DIR_ENV: (
            statusline.CONTAINER_STATUS_DIR if status_dir is not None else ""
        ),
    }
    if kind == registry.ASSISTANT_KIND:
        # Platform-local only (#325), on the kind and not on the memory mount, so
        # a store that could not be prepared does not reopen the route it
        # replaces.
        env[memory.PERSIST_ENV_VAR] = ""
    return SessionChannels(
        host_flags=host_flags,
        link_pairs=link_pairs,
        env=env,
        upload_dir=upload_dir,
    )


def _assistant_resource_flags(kind: str) -> list:
    """``--memory``/``--cpus`` for the supervising assistant, or nothing.

    Keyed on the registry *kind* rather than on the taskdef (issue #453): a
    worker spawned with the ``orchestrate`` taskdef is not the supervising
    session, and giving it the assistant's allocation because its taskdef
    matched would be wrong in exactly the case an operator would never think
    to check. One assistant exists at a time and this is the one place it is
    started, so start, rotate and the supervisor's respawn all pass through
    here.

    An unset or unusable setting contributes no flag, which leaves the launch
    on the worker ladder — the documented fallback rather than a guess at what
    the assistant should have.
    """
    if kind != registry.ASSISTANT_KIND:
        return []
    settings = assistant_resource_settings()
    flags: list = []
    for key, flag in (("memory", MEMORY_FLAG), ("cpus", CPUS_FLAG)):
        value = settings[key].value
        if value:
            flags += [flag, str(value)]
    return flags


def _with_host_flags(command: list, flags: list) -> list:
    """Insert platform-added ``lmer`` flags ahead of the caller's ``extra_args``.

    Position matters, and appending is wrong: ``extra_args`` may carry a bare
    ``--`` to hand a command line to the container, and anything after that
    sentinel is a token for that command rather than one of ``lmer``'s own
    arguments — the mount would silently not happen. So the flags go right after
    the ``--fastapi`` :func:`_build_command` emits unconditionally, which is the
    one anchor that always sits ahead of request-supplied argv. A caller
    restating ``--fastapi`` in ``extra_args`` cannot move the insertion point:
    ``list.index`` finds the platform's, which comes first.

    Depends on that flag being unconditional — see :func:`_build_command`, where
    it is a stated invariant rather than an option. If it ever stops being one
    this raises ``ValueError`` on every spawn, which is the failure worth having:
    loud and immediate, not a mount that quietly stopped happening.
    """
    at = command.index("--fastapi") + 1
    return [*command[:at], *flags, *command[at:]]


def token_file_for(session_id: str) -> Path:
    """Path of the file holding one session's control-plane bearer token.

    Beside the registry entry rather than in the log directory, because the two
    are one fact split by sensitivity: the entry is a debugging artifact people
    paste around, the token is a credential. The name comes from
    :func:`registry.token_path` — the registry owns that directory and unlinks the
    token along with the entry — while what goes *inside* the file is this
    module's business alone.
    """
    return registry.token_path(session_id)


def read_control_token(session_id: str) -> Optional[str]:
    """The session's bearer token, or ``None`` when there is no usable one.

    The read side of :func:`token_file_for`, for anything that needs to talk to a
    running session. Absent is a normal answer, not an error: a session that
    exited cleanly has had its token removed, and the caller's move — "this
    session cannot be driven" — is the same as for a token that cannot be read.
    """
    path = token_file_for(session_id)
    try:
        token = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    except OSError as exc:
        logger.warning(
            "platform_control_token_unreadable id=%s error=%s", session_id, exc
        )
        return None
    return token or None


def _mint_control_token(session_id: str) -> tuple:
    """Generate this session's bearer token and persist it. Returns both.

    The file is created 0600 by :func:`os.open` rather than chmod'ed afterwards:
    a token that is world-readable for a millisecond is a token that leaked.
    ``O_EXCL`` for the same reason — ``os.open`` ignores the mode argument for a
    file that already exists, so the only way to be certain of the permissions is
    to refuse anything already there.

    That refusal is also what makes the create a reservation of *session_id*
    (:func:`_reserve_session_identity`), so :class:`FileExistsError` propagates
    for the caller to draw another id; every other failure is a
    :class:`SpawnError`, and leaves no file behind.
    """
    token = secrets.token_urlsafe(_CONTROL_TOKEN_BYTES)
    path = token_file_for(session_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise
    except OSError as exc:
        raise SpawnError(f"cannot write the control token for {session_id} ({exc})")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(token)
    except OSError as exc:
        # Ours: the exclusive create above is what proves it.
        with _suppress_oserror():
            path.unlink()
        raise SpawnError(f"cannot write the control token for {session_id} ({exc})")
    return token, path


def _session_artifacts(session_id: str) -> tuple:
    """Everything keyed by *session_id* that an earlier session may still own.

    The token is not here because it is the reservation itself. A session that
    has gone keeps some of these — the log and its directories outlive it as
    scrollback — and an entry can outlive its token; a launch that took the id
    over would append to, mount or overwrite another session's records.
    """
    return (
        registry.session_path(session_id),
        log_path_for(session_id),
        container_log_dir_for(session_id),
        ports_file_for(session_id),
        exit_file_for(session_id),
        transcript_dir_for(session_id),
        ask_dir_for(session_id),
        status_dir_for(session_id),
        uploads.session_upload_dir(session_id),
    )


def _reserve_session_identity() -> tuple:
    """Mint a session id this launch alone holds: ``(session_id, token, token_file)``.

    The reservation is the token's exclusive create, made before any other
    per-session artifact, so two launches in one second — in this daemon or
    another sharing the state directory — can never both hold one id (#519). A
    candidate that is taken, by a token or by anything in
    :func:`_session_artifacts`, is skipped rather than reused, and only a token
    this call created is ever removed. Bounded, so a broken id source is a
    refusal and not a spin.
    """
    for _ in range(_SESSION_ID_ATTEMPTS):
        session_id = registry.new_session_id()
        try:
            token, token_file = _mint_control_token(session_id)
        except FileExistsError:
            pass
        else:
            try:
                taken = any(path.exists() for path in _session_artifacts(session_id))
            except OSError as exc:
                # The caller's cleanup only covers a reservation this returned.
                with _suppress_oserror():
                    token_file.unlink()
                raise SpawnError(
                    f"cannot tell whether session id {session_id} is free ({exc})"
                ) from exc
            if not taken:
                return session_id, token, token_file
            with _suppress_oserror():
                token_file.unlink()
        logger.warning("platform_session_id_taken id=%s — drawing another", session_id)
    raise SpawnError(
        f"cannot reserve a session id: {_SESSION_ID_ATTEMPTS} candidates all "
        "named an existing session — refusing to launch rather than share one"
    )


def _reported_model(payload: dict) -> Optional[str]:
    """The model a session reported for itself, or ``None`` if it reported none.

    Anything that is not a non-blank string is nothing: the file is written by
    the session's own ``lmer`` and is therefore as trustworthy as the daemon
    itself, but an older or newer one may have no such key, and a ``None``
    written for "the harness ran its default" must not become the string
    ``"None"`` on somebody's row.
    """
    model = payload.get("model")
    if not isinstance(model, str) or not model.strip():
        return None
    return model.strip()


def _reported_harness(payload: dict) -> Optional[str]:
    """The resolved harness a session reported for itself, if usable."""
    harness = payload.get("harness")
    if not isinstance(harness, str) or not harness.strip():
        return None
    return harness.strip()


def _reported_effort(payload: dict) -> Optional[str]:
    """The launcher's resolved effort override, absent on older launchers."""
    effort = payload.get("effort")
    return effort.strip() if isinstance(effort, str) and effort.strip() else None


def absorb_ports(sessions: list) -> list:
    """Fold what running sessions reported about themselves into their entries.

    Facts from :func:`ports_file_for`: the published port mapping, model,
    harness and effort the session resolved, and its container's id and name
    (#444). Called on the read path because they appear *after* the spawn returns
    — ``lmer`` publishes ports while starting the container, settles the model
    just before that and reports the container once ``create`` returns, all
    strictly later than the moment the registry entry is written.

    Each fact is folded only when the entry lacks it, which is what makes this
    converge and then stop doing work — and, for model/harness, what keeps the
    precedence right in the other direction: a spawn that *named* a model already
    recorded it, so there is nothing here to learn. Only a session that named none
    (the ordinary case, where the model comes from the daemon's environment or a
    preset) gets its ``task.model`` filled in — and a session that named none and
    resolved none reports nothing, so the field stays empty rather than claiming
    the harness's unnamed default is a model somebody chose.

    Best-effort throughout — a session with unreported ports is worth less than a
    session the fleet view refuses to show.
    """
    updated = []
    for entry in sessions:
        if not isinstance(entry, dict):
            updated.append(entry)
            continue
        session_id = entry.get("id")
        task = entry.get("task")
        wants_ports = not entry.get("ports")
        # A task block that is not a dict came from another version of this
        # daemon, and half-rewriting it here would be a worse answer than the
        # missing model: the fleet view already treats it as no metadata at all
        # (lmer_platform.inventory), and it stays exactly as its writer left it.
        wants_model = isinstance(task, dict) and not task.get("model")
        wants_harness = isinstance(task, dict) and not task.get("harness")
        wants_effort = isinstance(task, dict) and not task.get("effort")
        # Live only: a session that died before create never reports one.
        wants_container = not entry.get("container_name") and entry.get("live") is not False
        # Nothing left to learn about this session: stop reading its file.
        if not session_id or not (
            wants_ports or wants_model or wants_harness or wants_effort or wants_container
        ):
            updated.append(entry)
            continue
        path = ports_file_for(session_id)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            updated.append(entry)
            continue
        except OSError as exc:
            logger.warning(
                "platform_ports_file_unreadable id=%s error=%s", session_id, exc
            )
            updated.append(entry)
            continue
        if not isinstance(payload, dict):
            updated.append(entry)
            continue

        changes: dict = {}
        ports = payload.get("ports")
        if wants_ports and isinstance(ports, list) and ports:
            changes["ports"] = ports
        container = payload.get("container")
        if wants_container and isinstance(container, dict):
            if isinstance(container.get("id"), str) and isinstance(container.get("name"), str):
                changes["container_id"] = container["id"]
                changes["container_name"] = container["name"]
        model = _reported_model(payload)
        harness = _reported_harness(payload)
        effort = _reported_effort(payload)
        if (wants_model and model) or (wants_harness and harness) or (wants_effort and effort):
            # The whole block, because registry.update merges at the top level
            # only; a bare ``{"model": …}`` would drop the taskdef and target the
            # fleet view labels the row with.
            resolved = dict(task)
            if wants_model and model:
                resolved["model"] = model
            if wants_harness and harness:
                resolved["harness"] = harness
            if wants_effort and effort:
                resolved["effort"] = effort
            changes["task"] = resolved
        if not changes:
            updated.append(entry)
            continue
        merged = registry.update(session_id, **changes)
        if merged is not None:
            merged["live"] = entry.get("live", registry.is_live(merged))
        updated.append(merged or {**entry, **changes})
    return updated


def _reject_reserved_args(extra_args) -> None:
    """Refuse caller args the platform reserves — see :data:`_RESERVED_ARGS`.

    Matches on prefixes rather than equality because ``lmer``'s parser accepts
    unambiguous abbreviations: ``--no-super`` disables the supervisor exactly as
    well as the full spelling, and a guard that only knew the full spelling would
    be decorative. ``--fastapi`` is left alone — it is an exact flag in its own
    right, and it is what this module passes anyway. A flag that merely *starts*
    like a reserved one (``--prompt`` beside ``--preset``) is untouched: only
    prefixes *of* a reserved flag are refused, which is what keeps
    :data:`lmer_platform.resume.DIRECTION_FLAG` riding through here.

    Scanning stops at a bare ``--``: everything after it is the container's
    command line, not ``lmer``'s, so a flag there cannot reach the parser.
    """
    args = [str(raw) for raw in extra_args]
    for index, arg in enumerate(args):
        if arg == "--":
            return
        name = arg.split("=", 1)[0]
        if not name.startswith("--") or name == "--fastapi":
            continue
        for reserved in _RESERVED_ARGS:
            if reserved.startswith(name):
                # The way through, for the one reserved flag that has one: an
                # answer is refused here because it is under-validated, not
                # because the platform will not deliver it.
                through = (
                    " — answer the run instead (POST /api/runs/answer), which "
                    "checks that there is an open question to answer and that no "
                    "session is already working the run"
                    if reserved == ANSWER_FLAG else ""
                )
                raise SpawnError(
                    f"{name} is not allowed in extra_args: the platform owns this "
                    f"session's control plane and the verbs that validate a "
                    f"respawn, so {', '.join(_RESERVED_ARGS)} cannot be set by a "
                    f"caller{through}"
                )
        _reject_mount_hijack(name, arg, args[index + 1:index + 2])


def _protected_mount_destinations() -> dict:
    """Container paths a caller's ``--mount-dir`` may not aim at, and why.

    Resolved at call time rather than at import: the transcript constant lives
    behind the lazy import that breaks this package's one import cycle (see
    :func:`_transcripts`), and the harnesses that declare a session directory
    include the user drop-ins, which are read from disk.

    Every *declared* session directory is protected, not just claude's, and the
    declared one even where the mount is staged: a caller's mount at the declared
    path lands exactly where the entrypoint wants to put the harness's symlink,
    so it would either swallow the transcript or leave the link unmade.
    :data:`lmer_cli.mounts.CONTAINER_MOUNT_STAGING_DIR` is protected too, but by
    :func:`_reject_mount_hijack` rather than by an entry here — what has to be
    refused there is the whole subtree, not one path.
    """
    protected = {
        session_dir: (
            "the platform mounts the session's transcript there and scrubs it on "
            "exit, so redirecting it would leave an unscrubbed transcript outside "
            "the directory it owns"
        )
        for session_dir in _harness_session_dirs().values()
    }
    protected.update({
        codex_config.CONTAINER_DIR: "the platform persists the run's Codex configuration there",
        ask.CONTAINER_ASK_DIR: (
            "the platform mounts the session's ask channel there, so redirecting "
            "it would send the session's questions somewhere no operator is "
            "watching — and leave it waiting forever for answers"
        ),
        CONTAINER_SESSION_LOG_DIR: (
            "the session writes its own log there and the platform serves that "
            "log as this session's scrollback, so redirecting it would put the "
            "record of everything the session drew in a directory nobody reads "
            "back — and leave the terminal view showing an empty file"
        ),
        uploads.CONTAINER_UPLOADS_DIR: (
            "the platform writes the files the operator attaches to this "
            "session's chat there, so redirecting it would hand a caller's "
            "directory whatever the operator uploads next — and leave the agent "
            "reading files nobody sent it"
        ),
        statusline.CONTAINER_STATUS_DIR: (
            "the session publishes its status line's numbers there and the "
            "platform reads them off the host side of that mount, so "
            "redirecting it would leave every strip in the fleet view blank "
            "for this session while the harness went on publishing"
        ),
    })
    return protected


def _memory_link_conflict(destination: str) -> Optional[tuple]:
    """``(path, reason)`` when *destination* would defeat an agent-memory link.

    A subtree question, not a destination one, hence separate from
    :func:`_protected_mount_destinations`: at the declared path, anywhere below
    it (one ``--mount-file`` is enough to have the runtime create it root-owned),
    or between it and the harness's ``session_dir``.

    Stops at ``session_dir`` deliberately — above that the platform mounts
    nothing of its own, so a refusal would be a different rule about shadowing
    the image.
    """
    for name, declared in memory.harness_memory_dirs().items():
        key = _container_dir_key(declared)
        session_dir = HARNESSES[name].session_dir
        between = (
            session_dir is not None
            and _below_destination(key, destination)
            and _below_destination(destination, session_dir)
        )
        if destination == key or _below_destination(destination, key) or between:
            return (
                declared,
                f"the entrypoint links the {name} harness's agent-memory path "
                "there, and a mount at, below or just above it has the runtime "
                "create that path root-owned before the container starts — so "
                "the link is never made and the harness cannot write beside its "
                "transcript (#293)"
            )
    return None


def _reject_mount_hijack(name: str, arg: str, following: list) -> None:
    """Refuse a caller-supplied mount aimed at a destination the platform owns.

    ``--mount-dir`` is *not* reserved outright: mounting an unrelated data
    directory into a spawned session is legitimate and forbidding it would be a
    worse trade. But last-wins means a caller aiming one at a platform
    destination silently redirects what lands there — see
    :func:`_protected_mount_destinations` for what each redirect would cost.
    Rejecting exactly those destinations keeps the permission the flag exists for
    and removes the aims that lie.

    The staging area is refused as a *subtree*, for ``--mount-file`` too (it
    holds staged credential *files*): a caller's mount in there can hand the
    session's harness credentials the caller chose. The protected-destination
    list stays a ``--mount-dir`` rule — those destinations are all directories.

    Destinations are compared normalised (``./`` and ``//`` collapse to the same
    path a runtime would mount at); link conflicts are a subtree rule on both
    flags — :func:`_memory_link_conflict`.
    """
    aims_at_dir = "--mount-dir".startswith(name)
    aims_at_file = "--mount-file".startswith(name)
    if not (aims_at_dir or aims_at_file):
        return
    spec = arg.split("=", 1)[1] if "=" in arg else (following[0] if following else "")
    # Grammar is host:container[:mode] for both flags; the destination is the
    # second field.
    parts = str(spec).split(":")
    if len(parts) < 2:
        return
    destination = _container_dir_key(parts[1])
    if destination == codex_config.CONTAINER_DIR + '/config.toml':
        raise SpawnError(f"{name} may not redirect the run's persistent Codex configuration")
    if _within_staging_area(destination):
        raise SpawnError(
            f"{name} may not target {CONTAINER_MOUNT_STAGING_DIR} or anything "
            "below it: the platform stages its own user-harness mounts there, so a "
            "mount inside it would shadow one of them — or hand the session's "
            "harness a file or directory the caller chose"
        )
    conflict = _memory_link_conflict(destination)
    if conflict is not None:
        protected, reason = conflict
        raise SpawnError(f"{name} may not target {protected}: {reason}")
    if not aims_at_dir:
        return
    for protected, reason in _protected_mount_destinations().items():
        if destination == _container_dir_key(protected):
            raise SpawnError(f"--mount-dir may not target {protected}: {reason}")


def _needs_repo_flag(request: SpawnRequest) -> bool:
    """Whether ``--repo=<repo_url>`` goes on the command line.

    Only when the target positional cannot carry the launch on its own: there
    is none (the plain project session, or a repository-class target
    :meth:`SpawnRequest.validate` moved into ``repo_url``), it is a document
    URL whose clone must come from the repository rather than the page (#523),
    or it is an ``other`` URL that validate kept only because ``repo_url`` was
    given.
    """
    if not request.repo_url:
        return False
    if not request.target:
        return True
    return classify_target(request.target) in ("reference", "other")


def _thread_target(target: str) -> bool:
    return bool(partition_targets([target])[1])


def _passes_repo_url(request: "SpawnRequest") -> bool:
    """Whether ``repo_url`` reaches ``lmer`` as :data:`REPO_URL_FLAG`.

    Only for a thread whose task has no repo-less mode, or a target ``lmer``
    would fail on as a missing local path (the child inherits this working
    directory) that is not spelled as one. The field cannot say whether the
    caller chose it for this launch — resume and answer send the recorded repo,
    the web form pre-fills ``LMER_REPO_URL`` — so every other target keeps the
    argv it always had, and a missing ``/abs``, ``./x`` or ``~/x`` still fails.
    """
    target = request.target
    if not request.repo_url or not isinstance(target, str):
        return False
    _targets, handlers = partition_targets([target])
    if handlers:
        return not handlers[0].supports_repoless_session(request.taskdef)
    if is_likely_url(target) or os.path.isabs(target) or target.startswith(("./", "../", "~")):
        return False
    return not (Path.cwd() / target).resolve().exists()


def _clone_url_without_secrets(url: str) -> Optional[str]:
    """*url* with HTTP(S) userinfo scrubbed, or ``None`` when a secret survives that.

    A bare SSH user (``git@``, ``ssh://git@…``) is part of the address and stays.
    """
    if url.lower().startswith(("http://", "https://")):
        url = _scrub_credentials(url)
    return None if url_has_embedded_credential(url) else url


def _push_allow_notice(push_check) -> str:
    """The spawn-time push allow-list notice the child should carry, or ``""``.

    Mirrors ``lmer_cli.cli._apply_spawn_push_check``: an uncovered target warns
    for a push-delivering task or a configured list; a covered one warns only
    when its grants limit the refs and the task delivers a push.
    """
    if push_check is None or not push_check.warning:
        return ""
    if not push_check.allowed:
        if push_check.push_delivering or push_check.configured:
            return push_check.warning
        return ""
    return push_check.warning if push_check.push_delivering else ""


def _build_command(
    config: PlatformConfig, request: SpawnRequest, *, launch_uid: Optional[str] = None
) -> list:
    """Assemble the ``lmer`` invocation.

    ``--fastapi`` is not conditional and has no request field turning it off: a
    platform-spawned session that cannot be written to is a session the platform
    cannot answer (spec D8). The port and token it needs travel in the child's
    environment, never as flags — this list is echoed back by the spawn API and
    lands in the event log, which is no place for a credential.

    An answer is one ``--answer=<text>`` token, and that is load-bearing: ``lmer``
    parses with argparse, so ``--answer -yes`` exits 2 with "expected one
    argument" — the value looks like an option. It also goes *before*
    ``extra_args``, which may end in a bare ``--`` handing the rest to the
    container's own command line.

    ``--session=<id>`` takes the same one-token spelling, so that neither the
    spelling nor :func:`_reject_option_value` is load-bearing on its own: a record
    name shaped like a flag is refused before it is built, and could not be read
    as one if it got here.

    The target positional is emitted only when it is a non-empty string (spec
    §6.5): a spawn whose repository lives in ``repo_url`` — an empty target, a
    bare repository URL, a document URL — emits no empty positional for
    ``argparse`` to choke on. ``--repo=<repo_url>`` is emitted only where no
    argv worked before §6.5 (:func:`_needs_repo_flag`): an absent target, a
    document (``reference``) URL and an ``other`` URL. That is the decision
    between §6.5's "whenever repo_url is set" and §9.4's byte-identical
    schema-1 argv: a work-item, branch or SHA target launches exactly as it did. A preset or slot whose checkout
    the host refuses beside ``--repo`` is the host's refusal to raise, not a
    shape this function papers over.

    ``--preset``, ``--agents``, ``--model`` and ``--harness`` stay two tokens
    rather than following that pattern, because they carry *names* rather than
    prose: a preset, agent, model or harness name that begins with a dash is not
    a value to escape past the parser but a value :func:`_reject_option_value`
    refuses outright.
    Everything the platform emits still goes ahead of ``extra_args``, for the
    same ``--`` reason.

    *launch_uid* is a keyword here rather than a :class:`SpawnRequest` field
    because no caller chooses it: :func:`_spawn_session` mints it
    (:func:`_mint_launch_uid`) after checking it against every uid already
    handed out, and a request field would be a way round that check.
    """
    _reject_reserved_args(request.extra_args)
    cmd = [resolve_lmer_bin(config)]
    cmd += [request.taskdef]
    if request.target:
        cmd += [request.target]
    cmd += [*(target for target in request.targets or [] if target != request.target),
            "--fastapi"]
    # The thread permalinks stay positional — they are what sets the container's
    # chat context and what lets a repo-less `chat` session start — but the
    # connectors for them are the daemon's, so they can be added and removed
    # while the session runs (issue #412).
    #
    # Unconditional: the flag says the host side of this session belongs to
    # somebody else, which is true of every session this daemon spawns.
    # docs/COMMS.md §12 has what emitting it only for thread targets cost.
    cmd += [NO_THREAD_CONNECTORS_FLAG]
    if request.preset:
        cmd += [PRESET_FLAG, request.preset]
    if request.agents:
        cmd += [AGENTS_FLAG, request.agents]
    if request.harness:
        cmd += [HARNESS_FLAG, request.harness]
    if request.model:
        cmd += [MODEL_FLAG, request.model]
    if request.effort:
        cmd += [EFFORT_FLAG, request.effort]
    if _needs_repo_flag(request):
        # One token, like the other prose-valued flags: a URL can never be
        # read as a flag of its own.
        cmd += [f"{REPO_FLAG}={request.repo_url}"]
    elif _passes_repo_url(request):
        # Never both: ``lmer`` refuses --repo beside --repo-url as two
        # repositories named (#591 tracks folding them into one flag).
        cmd += [f"{REPO_URL_FLAG}={_clone_url_without_secrets(request.repo_url)}"]
    if request.ports:
        cmd += ["--ports", str(request.ports)]
    if request.session_id:
        cmd += [f"{SESSION_FLAG}={request.session_id}"]
    if request.source_session_id:
        cmd += [f"{SOURCE_SESSION_FLAG}={request.source_session_id}"]
    if request.allow_unsigned_source:
        cmd += [f"{SOURCE_ACK_FLAG}={request.allow_unsigned_source}"]
    if request.answer:
        cmd += [f"{ANSWER_FLAG}={request.answer}"]
    if launch_uid:
        cmd += [f"{LAUNCH_UID_FLAG}={launch_uid}"]
    if request.allow_unlisted_push:
        cmd += [ALLOW_UNLISTED_PUSH_FLAG]
    cmd += [str(arg) for arg in request.extra_args]
    return cmd


def _live_worker_count() -> int:
    """Count live workers, including legacy entries without a recorded kind."""
    return sum(
        1 for entry in registry.list_sessions(live_only=True)
        if entry.get("kind") != registry.ASSISTANT_KIND
    )


def schema_two(config: PlatformConfig) -> bool:
    """Whether the daemon's mirror is a schema-2 work repo (fresh execution records).

    The one manifest test for every platform verb that has to know which form
    it is launching into — a spawn deciding whether to mint a uid, a resume
    deciding whether the selected record is a source or a writer. No manifest
    is the legacy form (``False``).

    An unreadable manifest is a :class:`SpawnError` rather than a guess: on
    schema 2 the answer decides whether the launch gets a fresh record keyed by
    a uid or writes where a slug points, and guessing schema 1 for a schema-2
    work repo is a launch the platform keys by a slug the container never
    records under.
    """
    try:
        manifest = load_manifest(config.mirror_path)
    except ManifestError as exc:
        raise SpawnError(
            f"the host mirror manifest cannot be read ({exc}); refusing to "
            "guess whether this launch founds a schema-2 record or writes a "
            "schema-1 run"
        ) from exc
    return manifest is not None and manifest.schema >= 2


def _uids_in_use() -> set:
    """Every execution uid this platform has already handed out or tracks.

    The tracked index's keys and recorded uids, and the ``run.uid`` of every
    registry entry — retained dead ones included, because an entry kept as a
    crash signal still names a record a fresh launch must not reuse.
    """
    taken = set()
    for key, entry in runs.load_index().items():
        taken.add(str(key).rsplit("/", 1)[-1])
        if isinstance(entry, dict) and isinstance(entry.get("uid"), str):
            taken.add(entry["uid"])
    for entry in registry.list_sessions(live_only=False):
        run = entry.get("run")
        if isinstance(run, dict) and isinstance(run.get("uid"), str):
            taken.add(run["uid"])
    return taken


def _mint_launch_uid() -> str:
    """A fresh execution uid nothing on this platform already carries (spec §6.2).

    The container refuses a launch uid that already names a record in the work
    repo; this is the platform's half (D7) — its own index and registry, which
    the container cannot see. Re-drawn on a collision, at most
    :data:`_LAUNCH_UID_ATTEMPTS` times, then refused.
    """
    taken = _uids_in_use()
    for _ in range(_LAUNCH_UID_ATTEMPTS):
        uid = uuid4().hex
        if uid not in taken:
            return uid
    raise SpawnError(
        f"could not mint a fresh execution uid in {_LAUNCH_UID_ATTEMPTS} draws: "
        "every one was already carried by the tracked index or the registry"
    )


def live_session_for_run(
    host: Optional[str],
    project: Optional[str],
    slug: Optional[str],
    uid: Optional[str] = None,
) -> Optional[dict]:
    """The live registry entry filed under this run identity, or ``None``.

    The single matcher for "does this run already have a session". Callers that
    word their own refusal (:mod:`lmer_platform.answer`,
    :mod:`lmer_platform.resume`) come through here too, because two
    implementations of this comparison would be two answers to one question — and
    the one that said no would be the one that let a second container start.

    Matched as a triple of *recorded fields*, never as a composed
    ``host/project/slug`` string: :func:`lmer_platform.runs.run_key` is a display
    form, and building one to compare against would make the answer depend on how
    the key was spelled. The divergence the triple tolerates is the renamed run
    (:func:`lmer_platform.workrepo.resolve_run_dir`): a run keeps its slug as its
    identity while its *directory* may be named after it (``review-mr-172`` living
    in ``runs/review-mr-172--review-mr-172``, in an internal work repo rather than
    this one), every session registers under that slug (:func:`derive_run_identity`
    mirrors the container's ``run_state.derive_slug``), so a renamed run's session
    is found here whatever its directory is called. What this deliberately does
    not do is treat a directory name as an identity: a caller holding the run's
    *tracked* name — which for a renamed run is that directory name — checks it as
    a second candidate itself, because only the caller knows it.

    Liveness is the registry's own lazy reading (``live_only`` →
    :func:`lmer_platform.registry.is_live`, a pid probe on read), so a DEAD entry
    never matches. That is load-bearing rather than incidental: a crashed session's
    entry is kept deliberately as the crash signal, and an entry that outlived its
    process must not wedge the run it names out of ever being respawned.

    An incomplete identity matches nothing in either direction — entries with no
    run recorded carry ``{}``, and a spawn with no repository (spec D17) has no run
    to hold.

    With *uid* the run is one schema-2 execution (spec §6.3), so the entry must
    carry that ``run.uid``: the slug is only the group label there, and two
    executions under one label are two runs. Without it the triple matches as it
    always did.
    """
    if uid is not None:
        if not (host and project and uid):
            return None
        wanted = (host, project, uid)
        by = "uid"
    else:
        if not (host and project and slug):
            return None
        wanted = (host, project, slug)
        by = "slug"
    for entry in registry.list_sessions(live_only=True):
        run = entry.get("run") or {}
        if (run.get("host"), run.get("project"), run.get(by)) == wanted:
            return entry
    return None


def concurrent_sessions_note(
    host: Optional[str], project: Optional[str], target: Optional[str]
) -> Optional[str]:
    """The live sessions already on this project, as a sentence — or ``None``.

    The surfaced half of spec §6.3 (D8, #311): on schema 2 a second chat on a
    project is a second record rather than a duplicate session, so nothing
    refuses it — but two agents working one repository is something the
    operator should hear about, so the spawn's reply says so. Detect and
    surface; never enforce.

    Narrowed to the same work item when *target* is one
    (:func:`work_repo.utils.is_work_item`), compared after
    :func:`work_repo.utils.sanitize_task_target` so two spellings of one issue
    count as one; otherwise every live worker on the project counts. A dead
    entry never counts (the registry's ``live_only`` reading), and neither does
    the assistant, which works no repository. Exported so resume and answer can
    carry the same note.
    """
    if not (host and project):
        return None
    narrowed = target if isinstance(target, str) and is_work_item(target) else None
    wanted = sanitize_task_target(narrowed) if narrowed else None
    holders = []
    for entry in registry.list_sessions(live_only=True):
        if entry.get("kind") == registry.ASSISTANT_KIND:
            continue
        run = entry.get("run") or {}
        if (run.get("host"), run.get("project")) != (host, project):
            continue
        if wanted is not None:
            other = (entry.get("task") or {}).get("target")
            if not (isinstance(other, str) and other
                    and sanitize_task_target(other) == wanted):
                continue
        holders.append(str(entry.get("id")))
    if not holders:
        return None
    scope = f" for `{narrowed}`" if narrowed else ""
    return (
        f"{len(holders)} live session(s) already on `{host}/{project}`{scope}: "
        f"{', '.join(holders)}"
    )


def _refuse_if_run_is_live(
    host: Optional[str],
    project: Optional[str],
    slug: Optional[str],
    uid: Optional[str] = None,
) -> None:
    """One run, one session — the invariant, enforced where every spawn passes.

    In :func:`spawn_session` rather than in its callers because a rule that lives
    in callers is as strong as the weakest copy of it, and the field showed what
    that costs: ``POST /api/runs/answer`` spawns by design, the two callers
    that respawn a run each carried their own version of this check, and
    ``POST /api/sessions`` — which derives the same identity from the same
    taskdef and target — carried none at all, so a duplicate session for a run
    was a plain API call away. A session appearing for a run that already had one
    reads as the platform acting on its own, and the two containers then fight
    over one run's owner claim and one run's state.

    The identity is the one the *spawn* will register and track, so this cannot
    disagree with what the new session becomes.

    Not exempt by ``kind``: the assistant is unaffected because it has no run
    (``no_repo``, spec D17, leaves host and project unset) rather than because it
    is named here — and its supervisor's respawn is unaffected for a second
    reason, that the entry a dead incarnation leaves behind is DEAD.

    *uid* is the schema-2 spawn's freshly minted execution uid (spec §6.3), so
    for that launch this is vacuous by construction — a uid nothing carries is
    held by nobody — and same-project concurrency becomes
    :func:`concurrent_sessions_note`'s warning instead. A schema-1 launch and a
    ``session_id`` continuation pass no uid and stay one run, one session.
    """
    entry = live_session_for_run(host, project, slug, uid=uid)
    if entry is None:
        return
    key = runs.run_key(*runs.key_parts(
        {"host": host, "project": project, "slug": slug, "uid": uid}
    ))
    raise RunAlreadyLive(
        # The run identity and the session id, because a caller reading a 409 has
        # to know *which* session holds the run before it can do anything about it
        # — an assistant included, since this is one of the refusals it has to act
        # on rather than retry.
        f"{key} already has a live session "
        f"({entry.get('id')}, pid {entry.get('pid')}) — a second session for one "
        "run would fight it over the run's owner claim and its state. Type into "
        f"that session instead (POST /api/sessions/{entry.get('id')}/input), or "
        "wait for it to stop"
    )


def _refuse_if_threads_are_held(targets) -> None:
    """One live session per chat thread, enforced before a spawn creates anything.

    Here for the reason :func:`_refuse_if_run_is_live` is here — every spawn path
    passes through — and with the same timing: nothing is started, so a refused
    launch leaves no session, no connection and no line in the thread (issue
    #413). The rule itself lives in :mod:`lmer_platform.connectors`, which owns
    the records it is decided from.

    A host with no connectors component checks nothing: it is the daemon that
    runs them, so there is no fleet for a thread to be held by.
    """
    if not targets:
        return
    # deferred: cycle — lmer_platform.connectors imports this module at top (via session_io); only a launch with targets needs it
    from . import connectors as thread_connectors

    component = thread_connectors.get_connectors()
    if component is None:
        return
    try:
        component.refuse_held_targets(targets)
    except thread_connectors.ThreadError as exc:
        raise ThreadHeld(str(exc), transient=exc.transient, retry_after=exc.retry_after) from None


def _claimed_control_ports() -> set:
    """Control ports already promised to live sessions.

    ``_pick_port`` releases its test bind before returning, so "free" only means
    free *at that instant*: a second spawn probing the same range moments later
    can be handed the same port, and the loser's container fails to publish it.
    The registry is the only record of a port that is claimed but not yet bound,
    so it is what the next draw avoids.

    This closes the window that lasts for the *duration of a spawn*, not the
    instant inside one: an entry can only be written once ``Popen`` has returned a
    pid, so two spawns running at the same moment can still draw the same port.
    Left that way deliberately — the alternative is a reservation file written
    before the child exists, i.e. state to reconcile when a spawn dies between
    the two. Anyone narrowing ``DEFAULT_PORT_RANGE`` (100 ports today) is making
    that residual collision proportionally more likely.
    """
    claimed = set()
    for entry in registry.list_sessions(live_only=True):
        control = entry.get("control")
        if not isinstance(control, dict):
            continue
        port = control.get("port")
        if isinstance(port, int) and not isinstance(port, bool):
            claimed.add(port)
    return claimed


def _pick_control_port() -> int:
    """Reserve the host port this session's control plane will bind.

    Failure raises :class:`SpawnError` rather than falling back to "no control
    plane": a session nobody can type into looks identical to a healthy one in
    the fleet view, and would only reveal itself when someone tried to answer it.
    Refusing to start is the honest outcome.
    """
    claimed = _claimed_control_ports()
    for _ in range(_PORT_PICK_ATTEMPTS):
        try:
            port = _pick_port(DEFAULT_PORT_RANGE, _CONTROL_HOST)
        except RuntimeError as exc:
            raise SpawnError(
                f"cannot allocate a control-plane port ({exc}) — refusing to "
                "spawn a session the platform could not reach"
            )
        if port not in claimed:
            return port
    raise SpawnError(
        f"cannot allocate a control-plane port: {_PORT_PICK_ATTEMPTS} draws from "
        f"{DEFAULT_PORT_RANGE[0]}-{DEFAULT_PORT_RANGE[1]} all landed on ports "
        "already claimed by live sessions"
    )


def _drain(master_fd: int, log_file: Path, session_id: str) -> None:
    """Copy the PTY master into *log_file* until every writer closes the slave.

    Kept, and demoted, by #150. It is no longer the log of record for a session
    whose image writes its own (:func:`container_log_path_for`) — but it is not
    redundant either, on three counts, and each one is a reason removal would lose
    something: the loop **must** keep reading whatever happens (an undrained PTY
    blocks the child, so the tee is at most optional in its *writing*); its file is
    the whole record for a session spawned from an older image; and it holds what
    the in-container log structurally cannot — everything host-side ``lmer`` printed
    before the container existed and after it went away (image pull, clone, the
    credential announce, a failure that stopped the launch before a supervisor ever
    ran).

    Runs on a daemon thread and does **only** the tee. Exit bookkeeping lives in
    :func:`_watch`, because PTY closure and child exit are different events:
    a grandchild that inherited the slave fd keeps this loop blocked long after the
    session's own process is gone. Conflating them made a ``kill -9``'d session
    keep reporting as running.

    What it must get right is never stopping while the child lives — an undrained
    PTY blocks the child once the terminal buffer fills.
    """
    try:
        with open(log_file, "ab", buffering=0) as sink:
            while True:
                try:
                    chunk = os.read(master_fd, _DRAIN_CHUNK)
                except OSError:
                    # EIO on Linux is the normal signal that the child closed
                    # the slave end — i.e. the session ended.
                    break
                if not chunk:
                    break
                try:
                    sink.write(chunk)
                except OSError as exc:
                    # Losing the log must not wedge the session: keep draining so
                    # the child never blocks, just stop persisting.
                    logger.warning(
                        "platform_session_log_write_failed id=%s error=%s",
                        session_id, exc,
                    )
                    break
    except OSError as exc:
        logger.warning(
            "platform_session_log_open_failed id=%s path=%s error=%s",
            session_id, log_file, exc,
        )
        # Still drain, or the child blocks on a full terminal buffer.
        try:
            while os.read(master_fd, _DRAIN_CHUNK):
                pass
        except OSError:
            pass
    finally:
        with _suppress_oserror():
            os.close(master_fd)


class _suppress_oserror:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, _exc, _tb):
        return exc_type is not None and issubclass(exc_type, OSError)


def _scrub_transcripts(session_id: str) -> int:
    """Mask credential shapes in the transcript the finished session left behind.

    Delegates to :func:`lmer_platform.transcripts.scrub_session_transcripts` —
    the same scrub the read path applies to everything it serves, one definition
    for both directions. Returns how many files were rewritten.

    Called only from :func:`_watch`, after ``Popen.wait`` has returned, because
    an in-flight rewrite would replace a file the harness still holds open and
    lose every line it appended afterwards.

    The limit of that guarantee, since it is not obvious: ``lmer`` exiting is not
    proof the *container* is gone. A ``kill -9``'d session can leave the
    container running (the same lingering-grandchild case ``_drain``'s docstring
    describes), and such a container's later appends land in the replaced inode
    and are lost. That is accepted rather than fixed by waiting on the PTY, which
    would leave credentials on disk for as long as an orphan holds the fd — and
    the atomic replace at least means the file at that path is always a complete
    transcript, never a torn one.
    """
    return _transcripts().scrub_session_transcripts(session_id)


#: Set by :func:`_watch` once it has finished recording how a session ended.
#:
#: The reap is asynchronous — ``spawn_session`` returns while a thread is still
#: waiting on the child — so "has this session's ending been recorded yet?" had no
#: answer, and callers were left inferring it by re-reading the registry until it
#: changed. That is a poll, and a poll that is usually right on an idle machine is
#: exactly the kind of thing that fails under load: three tests raced this reap
#: before it existed, each asserting an entry the watcher was about to remove.
#:
#: Bounded, because a long-lived daemon spawns without limit and an Event per
#: session would otherwise accumulate for the life of the process. The cap is
#: generous relative to any plausible concurrent session count, and evicting the
#: oldest is safe: a caller waiting on an ending that happened thousands of
#: sessions ago has already lost the race it cared about.
_EXIT_RECORDED: "OrderedDict[str, threading.Event]" = OrderedDict()
_EXIT_RECORDED_CAP = 512
_EXIT_RECORDED_LOCK = threading.Lock()


def _exit_event(session_id: str) -> threading.Event:
    """The event for *session_id*, created on first use by either side."""
    with _EXIT_RECORDED_LOCK:
        event = _EXIT_RECORDED.get(session_id)
        if event is None:
            event = threading.Event()
            _EXIT_RECORDED[session_id] = event
            while len(_EXIT_RECORDED) > _EXIT_RECORDED_CAP:
                _EXIT_RECORDED.popitem(last=False)
        return event


def wait_for_exit_recorded(session_id: str, timeout: float = 10.0) -> bool:
    """Block until the watcher has recorded how *session_id* ended.

    Returns ``False`` on timeout rather than raising: the caller usually has
    something better to say about it than this function does.

    This is the synchronisation point for anything that needs to observe the
    *consequences* of an exit — the registry entry removed on a clean exit, or
    kept as the crash signal on a dirty one. Reading the registry without it is a
    race against a thread, not a check.
    """
    return _exit_event(session_id).wait(timeout)


def _watch(process: subprocess.Popen, session_id: str) -> None:
    """Wait for the session's own process and record how it ended.

    Separate from :func:`_drain` on purpose. ``Popen.wait`` returns the moment the
    direct child exits — and it *reaps* it, which matters because an unreaped
    zombie still answers ``kill(pid, 0)`` and would keep the session looking alive.
    Waiting on the PTY instead would delay both until every grandchild dropped the
    slave fd, which is how a ``kill -9``'d session managed to report as running.

    The registry entry is removed only on a clean exit: an entry surviving with a
    dead PID is the crash signal the inventory reads, so leaving it there is the
    point, not an oversight. The kept entry also *records* the bad exit, so a
    reader can tell an ending this watched from one it never saw
    (:func:`lmer_platform.inventory._observed_bad_exit`).

    Two pieces of cleanup run on *both* paths, last, because recording how a
    session ended is the job that must not be lost. The transcript scrub happens
    here rather than in :func:`_drain` because it must not start while anything
    is still appending, and ``Popen.wait`` returning is the signal that the
    session's process is gone — see :func:`_scrub_transcripts` for the case that
    signal does not cover. The status document goes with it: it describes a
    session that is *rendering*, so even a kept entry gives it no reader, unlike
    the ports file (:func:`absorb_ports` still folds those facts in).
    """
    try:
        code = process.wait()
    except OSError as exc:  # pragma: no cover - wait failing is pathological
        logger.warning("platform_session_wait_failed id=%s error=%s", session_id, exc)
        code = None
    record_exit(session_id, code)


def record_exit(session_id: str, code: Optional[int]) -> None:
    """Record how a session ended: :func:`_watch`'s bookkeeping, also used for a
    session whose container exited while no daemon was up
    (:mod:`lmer_platform.reattach`)."""
    clean = code == 0
    # Clean or crashed, the session can no longer use its Send Privately files
    # (#510), and the crash evidence a kept entry preserves does not include them.
    try:
        uploads.discard_private(session_id)
    except Exception as exc:  # noqa: BLE001 - the detector's sweep retries it
        logger.warning("platform_private_discard_failed id=%s error=%s", session_id, exc)
    append_event(
        "session_exited",
        note=session_id,
        data={"session": session_id, "exit_code": code, "clean": clean},
    )
    if clean:
        # This takes the session's control token with it (registry.remove owns
        # that, since it owns the directory). On the crash path neither goes: the
        # entry is the crash signal, and an entry whose token_ref resolved to
        # nothing would advertise a session as controllable and then deny it.
        registry.remove(session_id)
        # The ports file has no readers once the session has exited cleanly;
        # both *logs* do (they are the scrollback source), so only the former is
        # cleaned up. On the crash path it stays: the entry is kept, and
        # ``absorb_ports`` still reads this file for one.
        try:
            ports_file_for(session_id).unlink()
        except OSError:
            pass
        logger.info("platform_session_exited id=%s code=%s", session_id, code)
    else:
        # On the entry, not only in the event above: the fleet view reads the
        # entry, and survival alone cannot say *why* it survived — without this a
        # wind-down mark would outrank an exit a watcher saw fail. Fail-soft in
        # the safe direction: losing it costs the label, never the signal.
        try:
            registry.update(
                session_id, exited={"code": code, "clean": False, "at": utc_now_iso()}
            )
        except StoreError as exc:
            logger.warning(
                "platform_session_exit_unrecorded id=%s error=%s — the entry "
                "survives as the crash signal, but a wind-down mark on it can no "
                "longer be told apart from this death", session_id, exc,
            )
        logger.warning(
            "platform_session_died id=%s code=%s — registry entry kept as the "
            "crash signal", session_id, code,
        )

    # Recorded now, so a later daemon must not record it again.
    try:
        exit_file_for(session_id).unlink()
    except OSError:
        pass
    # Outside the branch, because it belongs to both endings: a crashed session's
    # entry is kept deliberately, its raw credentials are not.
    _scrub_transcripts(session_id)
    # Both endings, for the reason in the docstring.
    statusline.discard_status_dir(session_id)

    # Last, and in a `finally`-like position by construction: everything above is
    # what "the ending has been recorded" means, so signalling earlier would hand
    # a waiter a half-finished answer — the entry still present, the scrub still
    # running. A waiter blocked on this is released here or by its own timeout.
    _exit_event(session_id).set()


def pid_identity(pid: int) -> Optional[str]:
    """Boot id and start time of *pid*, or ``None`` where that is unknowable
    (no ``/proc``, as on macOS)."""
    try:
        return process_identity(pid)
    except OwnershipError:
        return None


def end_stale_follower(entry: dict) -> bool:
    """SIGKILL the follower an earlier daemon left behind, if it is provably the
    same process. Returns whether it did.

    After a restart that follower is still waiting on the container: it has no
    controlling terminal, so the master closing sends it no SIGHUP. Left alone it
    would read the exit and remove the container before the new one could.
    SIGKILL rather than SIGTERM: a follower stops its container on SIGTERM. Off
    Linux there is no identity to check, both followers run, and the exit file
    still carries the code.
    """
    pid, identity = entry.get("pid"), entry.get("pid_identity")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return False
    try:
        if not same_process(pid, identity):
            return False
    except OwnershipError:
        return False
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        return False
    logger.info("platform_stale_follower_ended id=%s pid=%s", entry.get("id"), pid)
    return True


def follow_session(
    config: PlatformConfig,
    session_id: str,
    container_id: str,
    *,
    since: Optional[str] = None,
    container_name: Optional[str] = None,
) -> int:
    """Follow a session whose container outlived the ``lmer`` that started it.

    After a restart the container is still running (#444); this starts
    ``lmer follow`` on it in a PTY of this daemon's, exactly as a spawn does, so
    the log, the exit code and the exit verb all work as for a fresh session.
    *since* replays the output nobody was attached for. Returns the new pid,
    which becomes the entry's.
    """
    command = [resolve_lmer_bin(config), "follow", container_id]
    if since:
        command += ["--since", since]
    log_file = log_path_for(session_id)
    with _LAUNCH_LOCK:
        master_fd, slave_fd = pty.openpty()
        try:
            process = subprocess.Popen(
                command,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                env={
                    **os.environ,
                    "LMER_PLATFORM_SESSION_ID": session_id,
                    "LMER_PLATFORM_EXIT_FILE": str(exit_file_for(session_id)),
                },
                start_new_session=True,
            )
        except (OSError, ValueError) as exc:
            os.close(master_fd)
            raise SpawnError(f"cannot follow container {container_id} ({exc})") from exc
        finally:
            os.close(slave_fd)
        registry.update(
            session_id, pid=process.pid, pid_identity=pid_identity(process.pid),
            container_id=container_id, container_name=container_name, detached=None,
        )
    threading.Thread(
        target=_drain,
        args=(master_fd, log_file, session_id),
        name=f"lmer-platform-drain-{session_id}",
        daemon=True,
    ).start()
    threading.Thread(
        target=_watch,
        args=(process, session_id),
        name=f"lmer-platform-watch-{session_id}",
        daemon=True,
    ).start()
    logger.info(
        "platform_session_followed id=%s container=%s pid=%s",
        session_id, container_id, process.pid,
    )
    return process.pid


def _claim_slot(
    config: PlatformConfig, request: SpawnRequest
) -> tuple:
    """Check the requested service slot and fill its preset in (issue #245).

    Returns ``(request, service, service_group, members)``: all ``None`` when no
    slot was asked for, otherwise a copy carrying the slot's preset and what the
    slot resolved to — the dev service, and for a group slot the compose project
    plus the member services it covers (issue #312). They are returned so they
    can be *recorded* on the session's entry: occupancy then reads what this
    session took rather than re-deriving it from a presets file that may have
    changed since.
    Nothing else is written: the claim *is* that registry entry, which is why
    there is no release path and a session that dies frees its slot unaided.

    Refusals run permanent-before-transient, so an operator hears the thing they
    have to fix rather than the one that might pass on a retry. The
    service-occupancy check is not redundant with the name-keyed one above it:
    the one-service-one-slot rule is derived from the presets file, which is hot
    by design, so a slot that was unusable when a session started can become its
    service's first resolver once the operator fixes it — at which point only
    the running sessions still say the service is taken.

    The probe is uncached here: a poll can afford a stale answer, an action
    taken on one cannot.

    The caller holds the daemon's launch lock through registration, so another
    launch cannot pass this occupancy check before the claim becomes visible.
    """
    if request.slot is None:
        if projects.enabled():
            return _claim_equivalent_slots(with_stored_slots(config), request)
        return request, None, None, None

    # The file, not the boot-time config (#256): a slot created through the UI
    # has to be spawnable into without a restart, and both reads below have to
    # see the same list.
    config = with_stored_slots(config)
    status = slots.slot_status(config, request.slot, cached=False)
    if status is None:
        declared = [d.name for d in slots.slot_definitions(config)]
        raise SpawnError(
            f"unknown service slot {request.slot!r}"
            + (
                f" — this host declares {', '.join(sorted(declared))}"
                if declared else " — this host declares no service slots"
            )
        )
    applicability = status.definition.applicability_reason(request.workspace_id)
    if applicability:
        raise SpawnError(f"service slot {request.slot!r}: {applicability}")
    if status.unusable_reason is not None:
        raise SpawnError(
            f"service slot {request.slot!r} is not usable: "
            f"{status.unusable_reason}"
        )
    if status.occupant is not None:
        held_by = status.occupant.get("session_id")
        raise SlotOccupied(
            f"service slot {request.slot!r} is already held by session "
            f"{held_by}"
        )
    # The slot's *name* is free but its dev service is not. Only reachable when
    # the presets file changed under a running session, which is why this is
    # measured from the sessions rather than derived from the file.
    if status.service_occupants:
        raise SlotOccupied(
            f"service slot {request.slot!r}: {status.service_busy_reason}"
        )
    if status.service_down_reason is not None:
        target = (
            f"service group {status.service_group!r}" if status.service_group
            else f"service {status.service!r}"
        )
        raise SpawnError(
            f"service slot {request.slot!r} targets {target}, which is not "
            f"running: {status.service_down_reason}"
        )

    # What a group session takes, read once at the claim. Uncached and here
    # rather than on the poll path, for the reason the probe above is uncached:
    # this is the record every later occupancy answer is derived from, so it
    # cannot afford a stale reading. A group that has gone since the probe is a
    # refusal, not an empty member list — an empty list would read as a session
    # holding nothing.
    members = None
    if status.service_group:
        try:
            members = slots.group_members(status.service_group)
        except ServiceError as exc:
            raise SpawnError(
                f"service slot {request.slot!r}: could not resolve the members "
                f"of service group {status.service_group!r}: {exc}"
            )

    # ``validate`` has already refused a request naming both, so the preset
    # field is empty and this fills it.
    if projects.enabled():
        resolved = replace(request, preset=status.definition.preset)
        try:
            actual_service, actual_group, _, _ = slots.equivalent_slots(config, resolved)
        except ServiceError as exc:
            raise SpawnError(str(exc)) from exc
        if (actual_service, actual_group) != (status.service, status.service_group):
            raise SpawnError("A named slot cannot be redirected to another service by extra arguments.")
    return (
        replace(request, preset=status.definition.preset),
        status.service,
        status.service_group,
        members,
    )


def _claim_equivalent_slots(config, request):
    try:
        service, group, members, matching = slots.equivalent_slots(config, request)
    except (ValueError, ServiceError) as exc:
        raise SpawnError(f"Could not resolve service admission: {exc}") from exc
    for status in matching:
        reason = status.definition.applicability_reason(request.workspace_id) or status.unusable_reason
        if reason:
            raise SpawnError(f"service slot {status.definition.name!r}: {reason}")
        if status.occupant or status.service_occupants:
            raise SlotOccupied(f"service slot {status.definition.name!r} is already held")
        if status.service_down_reason:
            raise SpawnError(f"service slot {status.definition.name!r}: {status.service_down_reason}")
    if matching:
        request = replace(request, slot=matching[0].definition.name)
    return request, service, group, members


_LAUNCH_LOCK = threading.Lock()
_UNPUBLISHED_TERM_GRACE = 5.0


@dataclass
class _UnpublishedLaunch:
    process: subprocess.Popen
    master_fd: Optional[int]
    token_file: Path
    session_id: str
    stopped: bool = False

    def discard(self) -> None:
        if not self.stopped:
            try:
                os.killpg(self.process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            # The launcher can exit before its runtime child forwards TERM.
            time.sleep(_UNPUBLISHED_TERM_GRACE)
            # Keep the leader unreaped until the final group signal: its PID
            # cannot be reused while we stop descendants that ignored TERM.
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            self.process.wait()
            # The container is detached (#444), so it outlives the lmer that
            # created it; a thrown-away launch must not leave it running.
            containers.remove_for_session(self.session_id)
            self.stopped = True
        if self.master_fd is not None:
            os.close(self.master_fd)
            self.master_fd = None
        self.token_file.unlink(missing_ok=True)
        registry.remove(self.session_id)
        if registry.session_path(self.session_id).exists():
            raise StoreError(f"cannot remove unpublished session {self.session_id}")
        _exit_event(self.session_id).set()


_FAILED_PUBLICATIONS: dict[str, _UnpublishedLaunch] = {}


def _cleanup_failed_publications() -> None:
    for session_id, launch in list(_FAILED_PUBLICATIONS.items()):
        try:
            launch.discard()
        except Exception as exc:
            raise SpawnError(
                f"cannot clean up unpublished session {session_id} "
                f"(pid {launch.process.pid}): {exc}; new launches are blocked"
            ) from exc
        del _FAILED_PUBLICATIONS[session_id]


def _prime_mute(request: SpawnRequest, parts: Optional[tuple]) -> bool:
    """Carry *request*'s source mute onto the run this launch founds (#458)."""
    if request.mute_from is None or parts is None:
        return False
    try:
        return mute.prime(tuple(request.mute_from), parts)
    except StoreError as exc:
        logger.warning(
            "platform_spawn_mute_not_carried from=%s to=%s error=%s — the session "
            "starts unmuted; mute it again", request.mute_from, parts, exc,
        )
        return False


def _unprime_mute(parts: tuple) -> None:
    try:
        mute.drop(*parts)
    except StoreError as exc:
        logger.warning("platform_spawn_mute_not_dropped run=%s error=%s", parts, exc)


def spawn_session(
    config: PlatformConfig,
    request: SpawnRequest,
    *,
    kind: str = "worker",
    publish_registration: Optional[
        Callable[[Callable[[], None], str, int], None]
    ] = None,
    refuse_held_targets: bool = True,
) -> SpawnResult:
    """Start a session, register it, and track its run.

    Raises :class:`CapacityError` when a worker launch would exceed the configured
    worker cap. Enforced here for every worker entry point, including answer and
    resume; assistant launches use reserved capacity beside that cap.

    Raises :class:`SlotOccupied` — or a bare :class:`SpawnError` for a slot that
    is unknown or unusable — when ``request.slot`` names a service slot this
    spawn cannot have (:func:`_claim_slot`), which is also where a slot spawn
    gets its preset filled in.

    ``max_concurrent_sessions`` counts *workers*: see :func:`_live_worker_count`
    for why the assistant is not one of them.

    Raises :class:`RunAlreadyLive` when a live session already holds the run this
    spawn would land in — the one-run-one-session invariant, here for the reason
    the cap is here and with the reasoning in :func:`_refuse_if_run_is_live`.

    Raises :class:`ThreadHeld` when a launch target names a chat thread another
    live session holds. *refuse_held_targets* turns that off for the one caller
    that decides it elsewhere: the assistant's targets are its **standing** list,
    and a standing thread that is held defers rather than refusing, so uber lmer
    still comes up (:func:`lmer_platform.assistant.start`). A check the transport
    could not answer because of a rate limit is tried again after the wait it
    asked for (:func:`waiting_out_rate_limits`), with every lock released.
    """
    def attempt() -> SpawnResult:
        # Launch checks and publication must be exclusive, including the Popen gap.
        with projects.operation(), _LAUNCH_LOCK, project_context.bound(request.workspace_id or project_context.current()):
            _cleanup_failed_publications()
            return _spawn_session(
                config, request, kind=kind, publish_registration=publish_registration,
                refuse_held_targets=refuse_held_targets,
            )

    return waiting_out_rate_limits(attempt)


def rate_limit_pause(exc: ThreadHeld) -> Optional[float]:
    """How long to wait before asking again, or ``None`` if waiting would not help.

    Only a refusal the transport rate limited says so: it is transient and
    carries the transport's ``retry_after``, raised to at least
    :data:`THREAD_CHECK_MIN_PAUSE_SECONDS`. One answer for the loop below and
    for ``POST /api/sessions``, which hands the wait to its caller.
    """
    if not exc.transient or exc.retry_after is None:
        return None
    return max(THREAD_CHECK_MIN_PAUSE_SECONDS, exc.retry_after)


def waiting_out_rate_limits(attempt: Callable[[], SpawnResult]) -> SpawnResult:
    """*attempt*, made again while its thread check is only rate limited.

    A :class:`ThreadHeld` that is transient and carries the transport's
    ``retry_after`` is waited out: at least
    :data:`THREAD_CHECK_MIN_PAUSE_SECONDS`, at most
    :data:`THREAD_CHECK_ATTEMPTS` attempts, and none starting once
    :data:`THREAD_CHECK_WAIT_SECONDS` have passed since the first. A timeout
    or a 5xx has no ``retry_after`` and is refused at once, as is any refusal
    while a ``projects.operation()`` is held here, since sleeping would hold
    it. *attempt* must hold no lock of its own when it raises.
    """
    started = time.monotonic()
    for number in range(1, THREAD_CHECK_ATTEMPTS + 1):
        try:
            return attempt()
        except ThreadHeld as exc:
            pause = rate_limit_pause(exc)
            if pause is None or projects.operation_held():
                raise
            elapsed = time.monotonic() - started
            if number < THREAD_CHECK_ATTEMPTS and elapsed + pause < THREAD_CHECK_WAIT_SECONDS:
                time.sleep(pause)
                continue
            if number == 1:
                raise
            raise ThreadHeld(
                f"{exc}; gave up after {number} attempts in {elapsed:.0f}s of {THREAD_CHECK_WAIT_SECONDS:g}s",
                transient=True, retry_after=exc.retry_after,
            ) from None
    raise AssertionError("unreachable")  # pragma: no cover


def _requests_codex(request: SpawnRequest) -> bool:
    """Whether the request itself names codex, which nothing in the child outranks.

    Such a launch is refused here for an unreadable Codex seed (#544 item 7),
    before anything starts. Any other launch may still resolve codex in the
    child, through a preset, a model alias, an .env file or the inherited
    ``LMER_HARNESS``, and only the child knows which (!422 review). The child is
    handed the reason instead (:data:`lmer_cli.harness.CODEX_SEED_ERROR_ENV`)
    and refuses there if its own harness is codex.
    """
    return (request.harness or "").strip().lower() == "codex"


def _spawn_session(
    config: PlatformConfig,
    request: SpawnRequest,
    *,
    kind: str,
    publish_registration: Optional[Callable[[Callable[[], None], str, int], None]],
    refuse_held_targets: bool,
) -> SpawnResult:
    # run_limits closes its loop through grants → matrix_chat.connector → transcripts.
    # deferred: cycle — project_requests (via assistant), project_threads (via connectors) and run_limits import this module at top
    from . import project_requests, project_threads, run_limits

    request = request.validate()
    if kind not in registry.SESSION_KINDS:
        raise SpawnError(f"invalid session kind {kind!r}")
    workspace_id = request.workspace_id or project_context.current()
    if projects.enabled():
        try:
            projects.get(workspace_id, active=True)
            if request.targets:
                for target in request.targets:
                    project_threads.authorize(target, workspace_id)
            if kind == registry.ASSISTANT_KIND:
                projects.require_admission(workspace_id)
        except projects.ProjectError as exc:
            raise SpawnError(str(exc)) from exc
    supervisor_grant, supervisor_override = (), None
    if kind == registry.WORKER_KIND:
        try:
            supervisor_grant, supervisor_override = authority.spawn_grant(
                workspace_id, request.supervisor_authority, capped=request.supervisor_authority_capped,
            )
        except authority.AuthorityError as exc:
            raise SpawnError(str(exc)) from exc

    if kind == registry.WORKER_KIND:
        live = _live_worker_count()
        worker_cap = projects.worker_limit(config.max_concurrent_sessions) if projects.enabled() else config.max_concurrent_sessions
        if live >= worker_cap:
            raise CapacityError(
                f"concurrency cap reached: {live}/{worker_cap} "
                "worker sessions already running"
            )
    owner = run_limits.owner_for(project_requests.acting_request()) if kind == registry.WORKER_KIND else None
    try:
        refused = run_limits.refusal(owner)
    except StoreError as exc:
        # Refused before any effect, like a limit, so the same request may try again.
        project_requests.refused_before_effect()
        raise CapacityError(f"run limits could not be checked: the session registry could not be read ({exc})") from exc
    if refused:
        # Before any effect, so the request may start again once a run is shut down.
        project_requests.refused_before_effect()
        raise RunLimitReached(refused)

    # After the cap, so a host that is simply full says so rather than blaming
    # the slot.
    request, slot_service, slot_group, slot_services = _claim_slot(config, request)

    # Two URLs, because "what this run's repo is" and "what its identity is
    # derived from" are separable claims — only the first is recorded anywhere.
    repo_url, identity_url = _repo_urls(request)
    host, project, slug = derive_run_identity(request, identity_url, config)
    # On a schema-2 mirror the launch founds a fresh record, and its identity is
    # the uid minted here (spec §6.2, D7) — so it is minted before anything is
    # keyed. A ``session_id`` spawn continues a named schema-1 record and has
    # nothing to mint; its manifest is not even read, so a continuation behaves
    # exactly as it did.
    launch_uid = (
        _mint_launch_uid()
        if request.session_id is None and schema_two(config) else None
    )
    run = {"host": host, "project": project, "slug": slug}
    if launch_uid is not None:
        run["uid"] = launch_uid
    # Every keyed store below takes the key segment — the uid on schema 2, the
    # slug otherwise — and the composed key; codex_config alone stays on the
    # slug, as the run group's preference home.
    parts = runs.key_parts(run) if host and project and slug else None
    run_ref = runs.run_key(*parts) if parts else None
    segment = parts[2] if parts else None
    if projects.enabled() and run_ref:
        projects.check_home(run_ref, workspace_id)
    # As early as the identity allows, and before the command is built: a spawn
    # refused for a run that is already running leaves nothing behind — no argv, no
    # port drawn, no directory made.
    _refuse_if_run_is_live(host, project, slug, uid=launch_uid)
    if refuse_held_targets:
        _refuse_if_threads_are_held(request.targets)
    # Surfaced instead of refused (spec §6.3): only a schema-2 launch can share
    # a project with a live session, and only it is told so — a schema-1 reply
    # stays exactly what it was. Read before this session registers, so it names
    # the others and never itself.
    concurrency = (
        concurrent_sessions_note(host, project, request.target)
        if launch_uid is not None else None
    )
    push_check = None
    if (
        kind == registry.WORKER_KIND
        and not request.no_repo
        and (repo_url or identity_url)
    ):
        push_check = check_spawn_push_allow(
            repo_url or identity_url,
            taskdef=request.taskdef,
            # The value the child will load, not the daemon's startup copy: a
            # .env edit must reach the next launch without a restart (#196).
            allow_list=current_env_value(
                "LMER_PUSH_ALLOW_LIST", default_env_file_candidates()
            ) or "",
        )
        if (
            not push_check.allowed
            and push_check.push_delivering
            and push_check.configured
            and not request.allow_unlisted_push
        ):
            raise SpawnError(
                f"{push_check.warning} To start anyway, send "
                '"allow_unlisted_push": true in the spawn request '
                f"(lmer platform spawn {ALLOW_UNLISTED_PUSH_FLAG})."
            )
    command = _build_command(config, request, launch_uid=launch_uid)

    # Before anything is created on disk, so a range with no free port leaves no
    # trace of a session that was never started.
    control_port = _pick_control_port()

    # Reserved before any other per-session artifact exists, so a clashing id is
    # given up before it has touched anything of the session that holds it (#519).
    session_id, control_token, token_file = _reserve_session_identity()
    try:
        log_file = log_path_for(session_id)
        try:
            # Through the store so every level takes STATE_DIR_MODE — the bare
            # mkdir left logs/ at the umask around 0600 log files (T93 finding).
            store.ensure_state_dir(log_file.parent)
        except OSError as exc:
            raise SpawnError(f"cannot create log directory {log_file.parent} ({exc})")

        try:
            config_flags, seed_error = codex_config.mount_flags(
                host, project, slug, kind, session_id, codex=_requests_codex(request),
            )
        except OSError as exc:
            raise SpawnError(f"cannot prepare persistent Codex configuration: {exc}") from exc
        channels = _prepare_session_channels(session_id, kind)
        # One call, because _with_host_flags inserts at a fixed anchor and two
        # would interleave in reverse.
        host_flags = config_flags + channels.host_flags + _assistant_resource_flags(kind)
        if host_flags:
            command = _with_host_flags(command, host_flags)

        # Facts the child cannot work out for itself: where to report the ports it
        # publishes (it picks those, see ports_file_for), the port and token its
        # control plane must use so the registry entry below is true from the start,
        # and — when the channel directory exists — the container-side path of its ask
        # channel. That last one is the flag an agent tests to know it was started by
        # the orchestrator, which is why it is set here and only here: a session
        # spawned without a usable channel directory must not claim to have one.
        invocation_env = {
            "LMER_WORKSPACE_ID": workspace_id or "",
            "LMER_PLATFORM_PORTS_FILE": str(ports_file_for(session_id)),
            "LMER_FASTAPI_PORT": str(control_port),
            "LMER_FASTAPI_TOKEN": control_token,
            "LMER_SESSION_KIND": kind,
            session_record.SOURCE_ENV: request.source_session_id or "",
            session_record.SOURCE_ACK_ENV: request.allow_unsigned_source or "",
            session_record.METADATA_ENV: json.dumps(
                _session_metadata(request), ensure_ascii=False, separators=(",", ":")
            ),
            # Become labels on the session's container, which is how a restarted
            # platform finds it again (#444).
            "LMER_PLATFORM_SESSION_ID": session_id,
            "LMER_PLATFORM_RUN_SLUG": slug or "",
            "LMER_PLATFORM_EXIT_FILE": str(exit_file_for(session_id)),
            "LMER_PLATFORM_INSTANCE": containers.platform_instance(),
            "LMER_PLATFORM_TERMINAL_CONFIRM_SECONDS": str(
                terminal_settings()["confirm_seconds"].value
            ),
            "LMER_PLATFORM_ASSISTANT_NAME": config.assistant_name,
            authority.ENV: supervisor_scopes.legacy_level(supervisor_grant),
            authority.SCOPES_ENV: supervisor_scopes.env_value(supervisor_grant),
            PUSH_ALLOW_WARNING_ENV: _push_allow_notice(push_check),
            # Blank when the seed was read, never absent, so the child's .env
            # seeding cannot supply one of its own.
            CODEX_SEED_ERROR_ENV: seed_error,
        }
        invocation_env.update(channels.env)
        invocation_env[MOUNT_LINKS_ENV] = format_mount_links("", channels.link_pairs)
        if request.no_repo:
            # Spec D17, structurally: `lmer` skips repo resolution on this and the
            # container skips the workspace clone, so the session has nothing to edit
            # rather than instructions not to.
            invocation_env[NO_REPO_ENV] = "1"
        else:
            # Also never inherited, and for the sharper version of the same reason: a
            # daemon whose shell exported LMER_NO_REPO would otherwise hand every
            # worker an empty /workspace while its request still names a repository —
            # a session that looks like it is working on code it does not have. Blank
            # for the same reason as above: deleting the key only hides it from this
            # environment, and the child's own .env seeding would hand it straight
            # back. Blank is falsy to get_bool_env on the host and never equals "1"
            # in the container, so it reads as unset the whole way down.
            invocation_env[NO_REPO_ENV] = ""
        child_env = env_with_overrides(invocation_env)

        master_fd, slave_fd = pty.openpty()
        launch_pipe = os.pipe() if projects.enabled() and kind == registry.ASSISTANT_KIND else None
        launch_error_pipe = os.pipe() if launch_pipe else None
        child_command = ([sys.executable, str(Path(__file__).with_name("launch_guard.py")),
                          str(launch_pipe[0]), str(launch_error_pipe[1]), *command]
                         if launch_pipe else command)
        try:
            project_requests.effect()
            process = subprocess.Popen(
                child_command,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                env=child_env,
                start_new_session=True,
                **({"pass_fds": (launch_pipe[0], launch_error_pipe[1])} if launch_pipe else {}),
            )
        except (OSError, ValueError) as exc:
            if launch_pipe:
                os.close(launch_pipe[1])
                os.close(launch_error_pipe[0])
            os.close(master_fd)
            os.close(slave_fd)
            if isinstance(exc, projects.ProjectError):
                raise
            raise SpawnError(f"cannot start {command[0]} ({exc})")
        finally:
            if launch_pipe:
                os.close(launch_pipe[0])
                os.close(launch_error_pipe[1])
            # The child holds its own copy of the slave end.
            with _suppress_oserror():
                os.close(slave_fd)
    except BaseException:
        # Only ours to remove: the reservation proved no other launch held it.
        # It was minted for a process that does not exist, nothing will ever
        # come back to read it, and litter that is a credential does not get
        # left lying around.
        with _suppress_oserror():
            token_file.unlink()
        raise

    # Register before starting the drain thread: the thread's cleanup path
    # removes the entry, and it must never run against an entry that was never
    # written.
    def register() -> None:
        registry.register(
            session_id,
            kind=kind,
            pid=process.pid,
            pid_identity=pid_identity(process.pid),
            task={
                "taskdef": request.taskdef,
                "target": request.target,
                "targets": list(request.targets or []),
                "repo": repo_url,
                "preset": request.preset,
                # Names only, which is all that was ever passed: the presets these
                # select stay on the host (their env can hold credentials), and the
                # entry is a debugging artifact people paste around.
                "agents": request.agents,
                "harness": request.harness,
                # Host-side provenance for the usage view's headroom groups
                # (#315): the same value the container gets as
                # LMER_SESSION_METADATA.operator, kept where it cannot write.
                "operator": _session_metadata(request).get("operator"),
                # What the spawn *asked* for, which is ``None`` for the ordinary
                # request that names no model. The session overwrites it with what
                # it actually resolved as soon as it reports back (absorb_ports), so
                # this key answers "which model is driving this run" rather than
                # only "which model was requested".
                "model": request.model,
                # Likewise filled from the session's report when not asked for.
                "effort": request.effort,
                # Recorded rather than re-derived, because the presets file is hot:
                # a slot repointed while this session runs must not change what it
                # is understood to be holding (issue #245).
                "slot_service": slot_service,
                # A group session can retarget to any member, so it holds all of
                # them; the members are resolved once, here, rather than re-read on
                # every poll (issue #312).
                "slot_service_group": slot_group,
                "slot_services": slot_services,
                authority.TASK_KEY: supervisor_override,
                # No key for ``request.session_id``, and that is a decision
                # rather than an omission: unlike the flags above, the record a
                # session writes in accounts for itself. The session appends its
                # harness id to that record's own lineage (``sessions:``,
                # ``run_state.session_lineage``, D22), which is written by what
                # happened rather than by what was asked for, and is where a
                # post-mortem reads it. A key here would also put a second
                # namespace's "session" on an entry whose own key is the ``s-…``
                # container session — the two this file already keeps apart.
            },
            run=dict(run),
            # The *only* record that the slot is taken — nothing writes an occupancy
            # file — so a session that dies takes its claim with it (issue #245).
            slot=request.slot,
            # Reachability, minus the credential: ``token_ref`` is a path, and
            # registry.register rejects an inline ``token`` outright (spec §6.2).
            control={
                "host": _CONTROL_HOST,
                "port": control_port,
                "token_ref": str(token_file),
            },
            log_path=str(log_file),
            # Whether this session can be handed a file, recorded by the only
            # actor that knows: the store exists on the host as soon as one
            # spawn has made it (uber lmer's is per host), so its presence says
            # nothing about the container that is running now — see
            # lmer_platform.uploads.registry_pointer.
            uploads=uploads.registry_pointer(channels.upload_dir),
            started_at=utc_now_iso(),
        )
        if projects.enabled():
            projects.bind_session(session_id, workspace_id, run_ref)
            run_limits.record(session_id, owner)
            if run_ref:
                projects.bind_run(run_ref, workspace_id)
                projects.remember_launch(run_ref, request.slot, request.preset)

    # Before publication (#458): once the entry is registered the daemon reads
    # the session's records, and one read against an unmuted key would spool.
    # Best-effort, because the process is already running; a launch that fails to
    # publish drops it again below, since it will never be tracked.
    primed = _prime_mute(request, parts)

    # Most sessions publish only their registry entry. The assistant also has a
    # lifecycle-state pointer that must become visible with that entry, so it
    # supplies a tiny publication wrapper. It runs only after process startup and
    # receives registration as a thunk, keeping its lock around the two writes
    # rather than around the whole spawn.
    try:
        if publish_registration is None:
            register()
        else:
            publish_registration(register, session_id, process.pid)
        if launch_pipe:
            # After registration, never before: the guard holds the assistant
            # back until its ownership is durable, however long that takes. A
            # guard that is already gone (signalled) closes the pipe under this
            # write.
            try:
                os.write(launch_pipe[1], b"1")
                error = os.read(launch_error_pipe[0], 4096)
            except OSError as exc:
                raise SpawnError(
                    f"cannot start {command[0]}: its launch guard exited before "
                    f"the launch was released ({exc})"
                ) from exc
            if error:
                raise SpawnError(f"cannot start {command[0]} ({error.decode(errors='replace')})")
    except BaseException:
        if primed:
            _unprime_mute(parts)
        _FAILED_PUBLICATIONS[session_id] = _UnpublishedLaunch(
            process, master_fd, token_file, session_id,
        )
        _cleanup_failed_publications()
        raise
    finally:
        if launch_pipe:
            os.close(launch_pipe[1])
            os.close(launch_error_pipe[0])

    # The launch's thread targets become connections like any other, so the fleet
    # payload, the routes and the UI see one kind of thing and the reconcile loop
    # starts their connectors as soon as the control plane answers (issue #412).
    # After registration, because the reconcile reads the entry; best-effort,
    # because a session that is already running must not fail over its bookkeeping.
    if request.targets:
        # deferred: cycle — lmer_platform.connectors imports this module at top (via session_io); only a launch with targets needs it
        from . import connectors as thread_connectors

        component = thread_connectors.get_connectors()
        if component is not None:
            project_requests.attach_spawned(component, session_id, request.targets)

    # Track the run so it appears in this orchestrator's fleet view (D25). Only
    # possible with a full identity; a session whose repo URL could not be parsed
    # still shows up via its registry entry — for as long as that entry exists,
    # which is the whole problem the warning below describes.
    warning: Optional[str] = None
    if run_ref:
        runs.track(
            host, project, slug,
            uid=launch_uid,
            source="spawned",
            taskdef=request.taskdef,
            target=request.target,
            repo=repo_url,
            session_id=session_id,
        )
        # Only now: until the call above, this was a run meta.write would refuse.
        warning = _write_run_meta(request, host, project, segment)
        # Same ordering and the same reason as the metadata above; both warnings
        # reach the caller, because they are different losses — and so does the
        # concurrency note, which is a third thing entirely.
        lost_references = _write_run_references(request, host, project, segment)
        warning = " ".join(
            part for part in (warning, lost_references, concurrency) if part
        ) or None
    elif request.no_repo:
        # Not the failure below, and kept apart from it deliberately: a session
        # with no repository (spec D17) has no run to file anywhere, so nothing
        # was lost. A warning that also fires on the designed case is a warning
        # operators learn to skip — which is how the real one went unnoticed.
        logger.info(
            "platform_spawn_no_repo_session id=%s — no repository (spec D17), so "
            "there is no run to track", session_id,
        )
        # Nothing was lost by not tracking — but a note this spawn asked for was,
        # and that is worth saying even on the designed case.
        warning = _dropped_meta_warning(request)
    else:
        warning = _untracked_run_warning(request, repo_url)
        logger.warning(
            "platform_spawn_untracked_run id=%s — %s", session_id, warning
        )

    # Two threads, because PTY closure and child exit are different events (see
    # _drain / _watch). One tees the log, the other records the ending.
    threading.Thread(
        target=_drain,
        args=(master_fd, log_file, session_id),
        name=f"lmer-platform-drain-{session_id}",
        daemon=True,
    ).start()
    threading.Thread(
        target=_watch,
        args=(process, session_id),
        name=f"lmer-platform-watch-{session_id}",
        daemon=True,
    ).start()

    append_event(
        "session_spawned",
        note=session_id,
        data={
            "session": session_id,
            "pid": process.pid,
            "taskdef": request.taskdef,
            "target": request.target,
            "run": dict(run),
        },
    )
    logger.info(
        "platform_session_spawned id=%s pid=%s taskdef=%s",
        session_id, process.pid, request.taskdef,
    )

    return SpawnResult(
        session_id=session_id,
        pid=process.pid,
        log_path=log_file,
        host=host,
        project=project,
        slug=slug,
        command=command,
        control_host=_CONTROL_HOST,
        control_port=control_port,
        warning=warning,
        model=request.model,
        uid=launch_uid,
    )
