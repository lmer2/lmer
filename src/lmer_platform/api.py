"""The platform's HTTP control plane.

The fleet view is read-only (spec §5.4): what runs exist, which are alive, which
need a human. The verbs that change a session are narrow and deliberate — spawn
one, and read or write the terminal of one (:mod:`lmer_platform.session_io`); the
queue and slots arrive with M3.

Authentication
--------------
The shared secret (spec D9/§10.5), accepted two ways:

- ``Authorization: Bearer <secret>`` — for CLI and API clients.
- ``Authorization: Basic <base64>`` — so a **browser** can reach the platform
  before the SPA exists. The 401 carries ``WWW-Authenticate: Basic``, which makes
  the browser show its native credential prompt; the username is ignored and
  either field may carry the secret. Without this, the first live test would need
  a JavaScript client to send a header, which is a silly prerequisite for
  "does the daemon work".

The comparison is constant-time (:func:`secrets.compare_digest`). There is
deliberately **no artificial delay** on failure: the secret is 256 bits of
``token_urlsafe``, so online guessing is not the threat, while a sleep-per-failure
would hand an attacker an amplification primitive — many cheap connections each
pinning a threadpool worker. Failures are logged instead.

Since issue #244 a **second** credential opens the same routes: the one minted
per assistant incarnation (:func:`lmer_platform.config.mint_assistant_credential`).
It exists so a caller can be *told apart*, not held back — both open everything,
and :class:`Caller` says which arrived. The check-in tracking is its only consumer
and its whole reason: the browser polls a session's routes every few seconds, so a
platform that cannot tell those from the assistant's reads cannot answer "has
anybody actually looked at this run".

The one route that does *not* take the secret is the tty WebSocket, because a
browser cannot reliably put a header on a handshake. It takes a single-use ticket
minted by an authenticated ``POST`` instead; :mod:`lmer_platform.session_io`
documents why that is safer than the obvious ``?secret=…``.

Why the handlers are synchronous
--------------------------------
``build_state`` may run a throttled ``git fetch``. Declaring the routes with
``def`` rather than ``async def`` makes Starlette run them in a threadpool, so a
slow fetch cannot stall the event loop for every other request. This is the same
choice ``lmer_cli.supervisor`` made for its endpoints. The tty socket is the
exception that has to be ``async def`` — it holds a connection for the life of a
session, which is precisely what a threadpool worker must not do — so every
blocking call it makes goes through ``asyncio.to_thread``.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import concurrent.futures
import contextlib
import functools
import importlib.metadata
import json
import logging
import math
import os
import re
import secrets as secrets_mod
import sqlite3
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Optional

# Discovery for the spawn form's selects. Private helpers on purpose, the same
# trade :mod:`lmer_platform.spawn` makes with ``_parse_repo_url``: these are the
# functions ``lmer`` itself resolves a taskdef with, and a second copy here would
# offer the operator a menu the CLI disagrees with. Nothing here is imported
# lazily — ``lmer_cli.cli`` is already on this module's import path through
# :mod:`lmer_platform.spawn`, and it imports both of the others itself.
from lmer_cli.cli import _discover_all_tasks, _discover_tasks, _get_taskdef_paths
from lmer_cli.presets import load_presets
from lmer_cli.runtime import repo_root_path
from lmer_timesheet import DEFAULT_HANDLER, parse_handler

# The forge URL mapping, imported rather than rebuilt (T66). ``web_url_for``
# cannot be called from here — it resolves paths under the *container's* ``/work``
# checkout, which this host does not have — but the mapping underneath it is the
# same question, and a second copy of "which forge puts blob where" is how one
# copy keeps a bug the other one fixed. ``_web_base_from_remote`` is private and
# reused deliberately, the trade :mod:`lmer_platform.workrepo` makes with
# ``_scrub_credentials``: stripping credentials out of a git URL must have exactly
# one definition, because everything it misses becomes a link in a browser.
from work_repo.git_ops import (
    FORGE_GITLAB,
    _web_base_from_remote,
    checkout_branch,
    forge_web_url,
)

from . import SCHEMA_VERSION
from . import ask
from . import assistant
from . import assistant_conversation
from . import assistant_history
from . import authority
from . import broadcast
from . import checkin
from . import comms
from . import connectors
from . import harness_auth
from . import lifecycle
from . import load
from . import state_flight
from lmer_cli import comms as bus_comms
from lmer_cli import pi_providers
from lmer_cli import supervisor_scopes
from lmer_cli import routing_receipts
from lmer_cli import thread_access
from lmer_cli import thread_posts
from lmer_cli import thread_requests as thread_queue
from lmer_cli.assistant_mentions import Settings as MentionSettings
from lmer_cli.threads import ThreadError

from . import meta
from . import mention_routing
from . import mr_activity
from . import mute
from . import operator_tasks
from .ingress import Ingress
from . import references
from . import reattach
from . import relations
from . import rotate_requests
from . import run_transition
from . import temporary_orders
from . import standing_orders
from . import schema_report
from . import session_io
from . import session_threads
from . import statusline
from . import transcripts
from . import documents, uploads, usage_api, usage_live, usage_rollup
from . import grants, host_unlock, open_threads, people_lookup, run_limits, totp
from .answer import AnswerError, AnswerRequest, answer_run
from .ask import AskChannelError
from .uploads import UploadError
from .assistant import AssistantError
from .config import (
    ASSISTANT_SETTING_KEYS,
    BOOL_SETTINGS,
    INT_SETTINGS,
    ConfigError,
    PlatformConfig,
    active_assistant_credential,
    active_connectors,
    assistant_resource_settings,
    assistant_settings,
    chat_settings,
    dock_settings,
    list_connectors,
    checkin_settings,
    _slots_value,
    config_path,
    configured_repo_url,
    fleet_group_settings,
    load as load_config,
    mutate_stored,
    nudge_settings,
    rotation_settings,
    terminal_settings,
    upload_settings,
    upload_types,
    update_stored,
    validate_assistant_override,
    validate_bool_setting,
    validate_int_setting,
    validate_fleet_groups,
    stored_slots_or_problem,
    with_stored_slots,
)
from .inventory import StallPolicy, build_inventory
from .lifecycle import LifecycleError
from .meta import MetaError
from .registry import ASSISTANT_KIND, RegistryError, list_sessions, prune_dead, read_session
from .relations import RelationError
from .resume import ResumeError, ResumeRequest, resume_run
from .runs import (
    UID_RE, RunIndexError, TrackedRun, filter_forgotten, forget, forget_session, get_tracked,
    key_parts,
    key_parts_lenient, keys as tracked_keys_of, list_tracked, load_index, run_for_session,
    run_key_of_entry, run_of_session, run_key, track,
)
from .session_io import ControlPlaneError, SessionIOError, SessionNotFound
# ``_repo_urls`` and ``derive_run_identity`` are the pair that predicts a run's
# host and project, and the work-repo project taskdef tier is filed under exactly
# that pair (T73). Private and reused deliberately, the same trade this module
# already makes with ``lmer_cli.cli``'s discovery helpers: a second reading of a
# repo URL here would offer the operator a tier the container never searches.
# Both reason helpers are private and imported deliberately, the trade this
# module already makes with ``_discover_all_tasks``: the form's refusal and the
# row's reason for the same fault must be one sentence, and a second copy of it
# is a copy that will be improved once.
from .slots import (
    _KNOWN_KEYS,
    _no_presets_reason,
    _unknown_preset_reason,
    parse_slots,
    slot_rows,
    slot_status,
)
from .spawn import (
    CapacityError,
    RunAlreadyLive,
    RunLimitReached,
    SlotOccupied,
    SpawnError,
    SpawnRequest,
    ThreadHeld,
    _repo_urls,
    absorb_ports,
    derive_run_identity,
    live_session_for_run,
    rate_limit_pause,
    schema_two,
    spawn_session,
)
from .store import StoreError, read_json, utc_now_iso
from .ui_build import bundle_fingerprint, dist_dir, is_built
from .workrepo import (
    fold_registry,
    folded_identity,
    group_sessions,
    mirror_status,
    pull,
    resolve_run_dir,
    run_dirs,
)
from . import channel_routes, projects, project_context as project_scope, project_requests, project_threads
from . import timesheet_handlers, timetrack, timetrack_activity, timetrack_entries, timetrack_live, timetrack_runs
from .people import CREDENTIAL_CONNECTOR, CREDENTIAL_OPERATOR, META_CREDENTIAL, Registry, parse_registry
from .people import identity_of as people_identity
from . import time_settings

logger = logging.getLogger("lmer_platform.api")

__all__ = [
    "build_state", "create_app", "discover_spawn_options", "REALM",
    "WS_POLICY_VIOLATION", "Caller", "CALLER_ASSISTANT", "CALLER_OPERATOR",
    "CALLER_CONNECTOR",
]

REALM = "lmer platform"

#: Threads for authentication and request binding (#561): a small pool of
#: their own, apart from the 40-token pool the handlers share.
CONTROL_THREADS = 8
#: ``/api/health``'s own threads for its authentication, binding and body
#: (#561), so blocked bindings holding every control thread cannot silence it.
#: Enough for a watch and a person at once.
HEALTH_THREADS = 2

#: Who a request came from, once authenticated — one value per credential
#: (issue #244). ``operator`` names *everything else* rather than a person: a
#: browser, ``curl`` and a script all present the same shared secret and are
#: indistinguishable, which is why the assistant got its own.
CALLER_OPERATOR = "operator"
CALLER_ASSISTANT = "assistant"
CALLER_CONNECTOR = "connector"

#: Close code for a tty socket the platform will not serve. 1008 (policy
#: violation) rather than a private code because a browser can read neither: a
#: handshake refused before ``accept`` reaches it as a bare connection failure.
#: Hence the client contract — mint a fresh ticket and retry once.
WS_POLICY_VIOLATION = 1008

#: What a 503 for transient state contention tells a client to wait (seconds,
#: as the ``Retry-After`` header carries it).
RETRY_AFTER_SECONDS = "1"

#: ``Retry-After`` on a ``GET /api/state`` that found no build within the join
#: deadline (#561): long enough for the build in hand to finish.
STATE_RETRY_AFTER_SECONDS = "5"


#: The ``detail.code`` of the 503 ``POST /api/sessions`` answers when the chat
#: transport rate limited a thread check. Nothing was started, so it is always
#: ``retryable``; ``lmer-ctl spawn`` resends this code and no other.
THREAD_CHECK_RATE_LIMITED = "thread_check_rate_limited"



#: Routes whose success is the operator's work (issue #753, D29):
#: ``(method, path) -> (action kind, may start a timer)``. A route that needs
#: more than the request's binding calls :func:`_count_action` itself.
_ACTION_ROUTES = {
    ("POST", "/api/sessions/{session_id}/wind-down"): ("run_wind_down", True),
    ("POST", "/api/sessions/{session_id}/send-now"): ("send_now", True),
    **{(method, path): ("housekeeping", False) for method, path in (
        ("POST", "/api/sessions/{session_id}/exit"),
        ("POST", "/api/runs/forget"),
        ("POST", "/api/sessions/{session_id}/forget"),
        ("POST", "/api/runs/adopt"),
        ("POST", "/api/runs/move"),
        ("POST", "/api/runs/mute"),
        ("POST", "/api/runs/unmute"),
        ("POST", "/api/sessions/{session_id}/mute"),
        ("POST", "/api/sessions/{session_id}/unmute"),
        ("POST", "/api/runs/relate"),
        ("POST", "/api/runs/unrelate"),
        ("POST", "/api/runs/meta"),
        ("POST", "/api/sessions/{session_id}/threads"),
        ("DELETE", "/api/sessions/{session_id}/threads/{thread_id}"),
        ("POST", "/api/sessions/{session_id}/threads/{thread_id}/recover"),
        ("POST", "/api/sessions/{session_id}/references"),
        ("DELETE", "/api/sessions/{session_id}/references/{reference_id}"),
        ("POST", "/api/sessions/{session_id}/documents/{name}/marks"),
        ("PATCH", "/api/projects/{workspace_id}"),
        ("POST", "/api/projects/{workspace_id}/restore"),
        ("PUT", "/api/projects/{workspace_id}/channel-routes"),
        ("POST", "/api/assistant/start"),
        ("POST", "/api/assistant/stop"),
        ("POST", "/api/assistant/rotate"),
        ("POST", "/api/assistant/requests/{request_id}/park"),
        ("POST", "/api/assistant/requests/{request_id}/release"),
        ("POST", "/api/threads/release"),
        ("POST", "/api/assistant/instructions"),
        ("POST", "/api/assistant/instructions/temporary"),
        ("PATCH", "/api/assistant/instructions/temporary/{order_id}"),
        ("DELETE", "/api/assistant/instructions/temporary/{order_id}"),
        ("POST", "/api/assistant/handoff"),
    )},
}
#: A terminal escape sequence: what a focus report, an arrow key or a reply to
#: a terminal query is made of. Input that is only these is not typing.
_ESCAPE_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|[\]P^_X][^\x07\x1b]*(?:\x07|\x1b\\)|O.|[@-Z\\-_])")


def _acts_as_person(caller) -> bool:
    """*caller* is ``default_person`` acting (#753, D29): the operator credential,
    with no other principal named."""
    return getattr(caller, "kind", None) == CALLER_OPERATOR and not getattr(caller, "principal", None)


def _count_action(caller, kind: str, *, may_start: bool, workspace_id: Optional[str] = None,
                  session: Optional[str] = None, run: Optional[str] = None) -> None:
    """The operator credential's *kind* action as time activity (issue #753, D29).

    Any other credential is an agent's or a connector's, never a person's, and
    an operator-credential call naming another principal (the Matrix bridge)
    is that principal's, not ``default_person``'s. Only queues: the consumer's thread decides, so this never blocks or fails
    the route.
    """
    if not _acts_as_person(caller):
        return
    activity = timetrack_activity.get_activity()
    if activity is not None:
        activity.note_action(kind, may_start=may_start, workspace_id=workspace_id, session=session,
                             run=run)


def _is_typing(data: object) -> bool:
    """*data* holds a keystroke that is not part of an escape sequence."""
    return isinstance(data, str) and bool(_ESCAPE_RE.sub("", data))


def _count_typing(caller, session_id: str, data: object, append_newline: object) -> None:
    """Input written to a session's terminal: typing, unless it is only escapes."""
    if _is_typing(data) or append_newline:
        _count_action(caller, timetrack_activity.ACTION_TERMINAL, may_start=True, session=session_id)


def _count_route_action(request, caller) -> None:
    """:data:`_ACTION_ROUTES`' entry for this request, once its handler succeeded."""
    try:
        route = request.scope.get("route")
        spec = _ACTION_ROUTES.get((request.method, getattr(route, "path", None)))
        if spec is None:
            return
        kind, may_start = spec
        binding = getattr(request.state, "project_binding", None) or {}
        _count_action(caller, kind, may_start=may_start, workspace_id=binding.get("workspace_id"),
                      session=binding.get("session") or request.path_params.get("session_id"),
                      run=binding.get("key"))
    except Exception as exc:  # a response is never lost to time tracking
        logger.warning("platform_time_route_action_failed path=%s error=%s", request.url.path, exc)

def _busy_detail(reason: str, *, retryable: bool, advice: str) -> dict:
    """The body of a 503 for state contention: the cause, then what to do.

    ``retryable`` is true only where a retry is known to be safe — nothing was
    applied, or the request is idempotent. Otherwise the request may have
    partly applied, and only the client knows whether repeating it is safe.
    """
    return {"code": "state_busy", "message": f"{reason} {advice}", "retryable": retryable}


#: RFC 6455 caps a close reason at 123 bytes; the reasons here are explanations,
#: so they are truncated rather than assumed short.
_WS_REASON_LIMIT = 120

#: Key under which a tty ticket carries the credential that minted it.
_TTY_CALLER = "tty_caller"
#: A question its session closed unanswered: answered by file for every caller,
#: so the file's refusal returns the reason the session gave.
_CLOSED_ON_FILE = object()

#: The commands the assistant may send a worker above ``none`` (#594): lmer's
#: own, never a name a harness could pass to its model as an untagged turn.
_DELEGATED_COMMANDS = frozenset({"/followup"})
#: How often lapsed host unlocks are ended and announced (#754).
HOST_SWEEP_SECONDS = 60

#: The integer settings' keys in a config request body (issues #244, #317), spelled
#: as their config fields rather than the launch settings' short names. **Derived**
#: from the table the validator indexes: a hand-written copy admitting a name absent
#: from :data:`lmer_platform.config.INT_SETTINGS` would 500 on a ``KeyError``.
_INT_SETTING_KEYS = tuple(sorted(INT_SETTINGS))

#: The boolean settings' keys (issue #488), derived for the same reason.
_BOOL_SETTING_KEYS = tuple(sorted(BOOL_SETTINGS))

#: What a starting assistant is told when its predecessor left it nothing (T60).
#: A fact about the host rather than an error, and the ``orchestrate`` taskdef
#: turns on being able to tell it apart from an absent route: it says to read the
#: handover before saying anything, and to state plainly that it was not briefed
#: instead of pretending it was.
_NO_HANDOFF_NOTE = (
    "no handover note has been written on this host — you are the first "
    "incarnation, or the one before you was stopped before it wrote one. Start "
    "from GET /api/state and say you were not briefed, rather than inventing what "
    "you were told."
)

#: What a starting assistant is told when the operator has set no standing orders
#: (T87). The ordinary state of a fresh host, and it has to be *said* for the same
#: reason :data:`_NO_HANDOFF_NOTE` does: the taskdef tells the assistant to fetch
#: this before it says anything, and "nobody has told me anything yet" must be
#: distinguishable from "this build has no such route" without inferring either
#: from an empty string.
_NO_INSTRUCTIONS_NOTE = (
    "the operator has set no standing instructions on this host. That is the "
    "ordinary state and not a missing briefing — behave as the taskdef says. When "
    "they state a standing preference in chat, confirm the wording back and POST "
    "the whole document here so every later incarnation reads it too."
)

#: How many of one run's files a listing names. A run dir is a handful of files
#: plus a ``reports/`` directory that grows one per report, so this is a bound on
#: the pathological case rather than a limit anyone meets — and past it the reply
#: says it was truncated and still links the directory itself.
_MAX_RUN_FILES = 200

#: What the file listing tells a reader that the list itself cannot (T66). Both
#: halves are load-bearing: the mirror is force-reset to the remote on every pull
#: (spec D24), which is *why* these links are safe — anything present in it is by
#: definition pushed, so a link cannot point at content the forge has never seen —
#: and a missing ``url`` is a work repo with no links to build rather than a
#: missing file.
_RUN_FILES_NOTE = (
    "the files in this daemon's mirror of the run's directory. The mirror is "
    "force-reset to the remote on every pull, so everything listed here is "
    "already pushed and its link cannot point at content the forge does not have. "
    "A file whose url is null belongs to a work repo this daemon builds no links "
    "for — no work repo is configured, or work_repo_forge is set to none — and the "
    "name is still the name."
)


def _query_int(params, name: str, default: int) -> int:
    """One integer query parameter, falling back rather than failing.

    The tty socket is a plain Starlette route (see :func:`create_app`), so nothing
    validates its query string for it. A malformed offset is not worth refusing a
    terminal over — the default is the tail, which is what a client that could not
    say where to start wanted anyway.
    """
    try:
        return int(params[name])
    except (KeyError, TypeError, ValueError):
        return default


def _positive_int(value: object) -> bool:
    """Whether *value* is an int a terminal dimension could be.

    ``bool`` is an ``int`` subclass, so ``{"rows": true}`` would otherwise arrive
    as a one-row terminal — the same check :mod:`lmer_platform.registry` makes of
    a pid, for the same reason.
    """
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


async def _close_quietly(websocket) -> None:
    """Close a socket whose client may already be gone, without a traceback.

    Two exceptions mean the same harmless thing, and only one of them was
    handled: starlette raises ``RuntimeError`` when the close frame is sent
    after its own state already says DISCONNECTED, and ``WebSocketDisconnect``
    with code 1006 when the frame reaches a transport the peer has hung up on —
    uvicorn's ``ClientDisconnected`` is an ``OSError``, which starlette's send
    path converts on a socket it still believes is connected. The second is
    every closed browser tab (#247), so every terminal a reader closed logged
    an ASGI traceback in the daemon.

    Nothing wider: an ``OSError`` can only escape ``close`` unconverted before
    ``accept``, which no caller of this does, and suppressing a class of error
    the socket has not been shown to raise would hide the next real one.

    The import is local for the reason :func:`create_app` gives for its own —
    ``starlette.websockets`` costs a third of a second that ``lmer platform
    status`` must not pay.
    """
    # deferred: import cost — starlette/anyio adds ~60 ms
    from starlette.websockets import WebSocketDisconnect

    with contextlib.suppress(RuntimeError, WebSocketDisconnect):
        await websocket.close()


def _lmer_version() -> Optional[str]:
    """The installed lmer's version, or None when it has no package metadata."""
    try:
        return importlib.metadata.version("lmer")
    except importlib.metadata.PackageNotFoundError:
        return None


# Read once, when the daemon imports this module: the footer names the code that is
# serving, not whatever a later upgrade left on disk (issue 596).
_LMER_VERSION = _lmer_version()


def _config_summary(config: PlatformConfig, mirror: dict) -> dict:
    """Operator-visible configuration. Carries no secret and no credentialed URL.

    The work repo URL is taken from the mirror status rather than the config,
    because that copy has already been scrubbed of any embedded credentials.

    Every key here is a setting something reads. ``max_concurrent_assistant_spawns``
    was served from this block while nothing enforced it, which made this payload a
    place a cap could *look* real — see :mod:`lmer_platform.config` for why it was
    deleted rather than wired up. ``max_concurrent_sessions`` is the one cap in
    force, and it bounds workers: the assistant holds its own slot
    (:func:`lmer_platform.spawn._live_worker_count`).
    """
    return {
        "bind_address": config.bind_address,
        "bind_port": config.bind_port,
        "base_url": config.base_url,
        "work_repo_url": mirror.get("url"),
        "work_repo_pull_interval": config.work_repo_pull_interval,
        "max_concurrent_sessions": projects.worker_limit(config.max_concurrent_sessions) if projects.enabled() else config.max_concurrent_sessions,
        "max_followup_rounds": config.max_followup_rounds,
        "assistant_name": config.assistant_name,
        "version": _LMER_VERSION,
        "autonomous_default": config.autonomous_default,
        "park_idle_side": config.park_idle_side,
        "time_tracking_running": timetrack.get_tracker() is not None,
        **fleet_group_settings(),
    }


def _run_parts(mapping, *, field: Optional[str] = None) -> tuple:
    """``(host, project, key segment)`` for the run a request names (spec §6.1).

    Every run-keyed route takes ``uid`` beside ``{host, project, slug}``, on the
    body for a write and on the query string for a read, and addresses the
    record by it when it is present. The segment comes from
    :func:`lmer_platform.runs.key_parts`, the one spelling of that rule.

    Two cases are answered before ``key_parts`` on purpose. A ``uid`` that is
    present but not 32 lowercase hex is refused here with the run it was about
    named (``key_parts`` refuses it too, but without that context), so a
    mistyped uid never reaches the group's slug-keyed entry. And a request ``key_parts``
    refuses is handed through as its own three fields, so the store's
    :func:`lmer_platform.runs.run_key` gives the refusal it always gave, naming
    the field that is missing; a schema-1 request is answered byte for byte as
    before uids existed. *field* prefixes the uid refusal with which run it was
    about, for a body that names two.

    A request with no uid is keyed by :func:`_bound_uid`, so a slug a client
    held from before a key transition addresses the record its entry was bound
    to rather than whatever the slug alone would reach.
    """
    uid = mapping.get("uid")
    if uid is not None and uid != "" and not (isinstance(uid, str) and UID_RE.match(uid)):
        prefix = f"{field}: " if field else ""
        raise RunIndexError(f"{prefix}uid must be 32 lowercase hex, got {uid!r}")
    try:
        return key_parts({**mapping, "uid": _bound_uid(mapping)})
    except RunIndexError:
        return (mapping.get("host"), mapping.get("project"), mapping.get("slug"))


def _bound_uid(mapping) -> Optional[str]:
    """The uid a request addresses: its own, else its slug's bound entry's.

    After a key transition the slug-keyed entry is gone and its key is an alias
    of the uid-keyed one (:mod:`lmer_platform.run_transition`), so a client
    still holding the slug reference reaches the bound entry through
    :func:`lmer_platform.runs.get_tracked` — and that entry's uid is the record
    it means. Keying the read by the slug instead resolves the GROUP, whose
    newest record is another launch's whenever the bound one is not the newest;
    keying a write by it re-creates the slug-keyed state the transition moved.

    ``None`` for every schema-1 request: an unbound entry, an untracked run and
    an incomplete identity carry no uid, and :func:`_run_parts` then keys by the
    slug exactly as before uids.
    """
    uid = mapping.get("uid")
    if uid:
        return uid
    try:
        entry = get_tracked(mapping.get("host"), mapping.get("project"), mapping.get("slug"))
    except RunIndexError:
        return None
    return entry.uid if entry is not None else None


def _run_echo(mapping) -> dict:
    """The run a request named, as the ``run`` object of its reply.

    Echoed as sent rather than as :func:`_run_parts` normalised it, which is
    what every reply here did before uids; ``uid`` appears only when the request
    carried one, so a schema-1 reply keeps exactly the shape it had.

    Beside a uid the ``slug`` is the tracked entry's group label, and ``None``
    for a uid no entry holds: the uid decided which run the request was about,
    so a slug the caller sent beside it — perhaps another group's — is not
    repeated back as if it were this run's.
    """
    run = {"host": mapping.get("host"), "project": mapping.get("project"),
           "slug": mapping.get("slug")}
    if mapping.get("uid"):
        run["uid"] = mapping["uid"]
        try:
            entry = get_tracked(run["host"], run["project"], uid=run["uid"])
        except RunIndexError:
            entry = None
        run["slug"] = entry.slug if entry is not None else None
    return run


def _query_run(host: str, project: str, slug: str, uid: str) -> dict:
    """A read route's query parameters as the mapping a body would be."""
    return {"host": host, "project": project, "slug": slug, "uid": uid}


def adopt_run(
    config: PlatformConfig,
    host: str,
    project: str,
    slug: Optional[str] = None,
    *,
    uid: Optional[str] = None,
    note: Optional[str] = None,
) -> TrackedRun:
    """Track a run an operator names, by slug or by execution uid.

    The one adoption path for ``POST /api/runs/adopt`` and ``lmer platform
    adopt``, so the two cannot disagree about what naming a uid does.

    By slug it is :func:`lmer_platform.runs.track`, exactly as before uids.

    By uid (spec §6.1) there are three cases, tried in this order:

    - the uid is already tracked: refreshed (the note), never re-sourced, and
      its ``conflict`` mark rechecked (:func:`lmer_platform.run_transition.recheck_conflict`);
    - a slug-keyed entry with no uid that the key transition left
      **unresolved** with this uid among its candidates is **bound** to this
      record through :func:`lmer_platform.run_transition.bind`, which carries
      its meta, relations, marks, references and home under the new key. That
      is the operator's answer to a ``re-adopt by uid`` row, and tracking a
      second row beside the old one instead would leave the old row unresolved
      forever. The entry is the one the body's ``slug`` names when it names
      one, else the one of the record's own group;
    - otherwise a new uid-keyed entry, labelled with the slug the mirror records
      for that uid. A slug resolving to an entry already bound to another uid is
      not a reason to re-key that launch: this uid is a row of its own.

    Before any of that, each uid-less entry the adopt could bind is examined by
    the transition itself (:func:`lmer_platform.run_transition.settle`), so an
    entry no state build has looked at yet — the daemon CLI never builds
    state, and an adopt can land before the first build after an upgrade —
    gets the launcher proof every other bind gets. If that binds it to this
    uid, the uid is tracked and is refreshed as above; if it binds it to
    another launch, this uid becomes a row of its own beside it; if it leaves
    it unresolved, the candidate check applies. Binding the unexamined entry
    straight to the named uid instead would move another launch's title,
    relations and home onto this one whenever its last session proves it was
    that other launch. The one bind the slug alone justifies — the group's
    only record is this uid and nothing contradicts it — is the transition's
    own rule 2, so it is made there.

    A uid the mirror does not know is tracked only when the caller supplies the
    slug to label it with — adopting ahead of a push, as a slug adoption may.

    Two refusals guard the bind, because it moves platform state that is not
    the record's. The entry bound must hold the record — the transition listed
    this uid among its candidates — or a body slug naming another run would
    carry that run's title, relations and home onto a launch they never
    described. And a uid is adopted only on a schema-2 mirror
    (:func:`lmer_platform.spawn.schema_two`): a legacy work repo has no
    execution records, so a uid there names nothing a container will ever
    write.
    """
    if uid is None or uid == "":
        return track(host, project, slug, source="adopted", note=note)
    if not (isinstance(uid, str) and UID_RE.match(uid)):
        raise RunIndexError(f"uid must be 32 lowercase hex, got {uid!r}")
    run_key(host, project, uid)
    try:
        uid_keyed = schema_two(config)
    except SpawnError as exc:
        raise RunIndexError(str(exc)) from exc
    if not uid_keyed:
        raise RunIndexError(
            f"cannot adopt {uid}: the work repo is not schema 2, so it has no "
            "execution records to address by uid — adopt the run by its slug"
        )
    existing = get_tracked(host, project, uid=uid)
    if existing is not None:
        return _refresh_adopted(host, project, existing, note)
    ref = resolve_run_dir(config, host, project, uid=uid)
    labels = list(dict.fromkeys(
        label for label in (slug, ref.slug if ref is not None else None) if label
    ))
    for label in labels:
        run_transition.settle(config, host, project, label)
    existing = get_tracked(host, project, uid=uid)
    if existing is not None:
        return _refresh_adopted(host, project, existing, note)
    for label in labels:
        entry = get_tracked(host, project, label)
        if entry is not None and entry.uid is None:
            if not _holds_record(entry, uid):
                raise RunIndexError(
                    f"run {entry.key} does not hold record {uid}, which "
                    + (
                        f"sits in group {ref.slug!r}" if ref is not None
                        else "is not in the mirror"
                    )
                    + " — binding it would move that run's state onto another "
                    "launch; name the record's own slug, or none"
                )
            bound = run_transition.bind(config, host, project, entry.slug, uid)
            if note is None:
                return bound
            return track(host, project, bound.slug, uid=uid, source="adopted", note=note)
    label = ref.slug if ref is not None else slug
    if not label:
        raise RunIndexError(
            f"no record {uid} for {host}/{project} is in the mirror, so there is no "
            "slug to track it under — supply the slug, or wait for the record to be "
            "pushed and the mirror to pull it (POST /api/rescan)"
        )
    return track(host, project, label, uid=uid, source="adopted", note=note)


def _refresh_adopted(host: str, project: str, existing: TrackedRun,
                     note: Optional[str]) -> TrackedRun:
    tracked = track(host, project, existing.slug, uid=existing.uid, source="adopted",
                    note=note)
    # Re-adopting is how an operator says a conflicting carry is resolved;
    # the mark goes for every store whose pair has been written since
    # (:func:`lmer_platform.runs.settle_conflict`).
    run_transition.recheck_conflict(tracked.key)
    return tracked


def _holds_record(entry: TrackedRun, uid: str) -> bool:
    """Whether the slug-keyed *entry* may be bound to the record *uid*.

    Only when the key transition left it unresolved with *uid* among its
    candidates — the transition's own word that this entry may be that launch.
    :func:`adopt_run` has had the transition examine the entry first, so an
    entry whose group alone proves the record is already bound by now, and a
    group match is never a reason on its own: two records in one group are
    exactly the case the launcher rule decides.
    """
    mark = run_transition.readopt_marks().get(entry.key) or {}
    return any(
        isinstance(candidate, dict) and candidate.get("uid") == uid
        for candidate in mark.get("candidates") or []
    )


def _candidate_uid(ref) -> Optional[str]:
    """The execution uid of the record a candidate row addresses, or ``None``.

    :attr:`RunDirRef.uid`, which :func:`lmer_platform.workrepo.run_dirs` sets
    for a schema-form session dir named by its uid and leaves ``None`` for a
    legacy run dir and an unmigrated record.
    """
    return ref.uid or None


def _meta_reply(run: dict, record) -> dict:
    """The body both metadata routes answer with (T52).

    One shape for the read and the write, so a client that just set a title does
    not have to re-read to learn what was stored — the reply *is* what was
    stored, after collapsing and bounding.

    Two fields here are not the metadata and are the reason this helper exists.
    ``limits`` is the daemon's own bounds, so a form can size its counter from
    the number that will actually refuse it rather than from a copy that drifts.
    ``local`` and its ``note`` say the thing nobody would otherwise be told: this
    is platform state (spec D3), so it belongs to this orchestrator and not to
    the run — see :mod:`lmer_platform.meta`.
    """
    return {
        "run": _run_echo(run),
        "meta": record.to_dict(),
        "limits": {
            "title": meta.MAX_TITLE_CHARS,
            "description": meta.MAX_DESCRIPTION_CHARS,
            "issues": meta.MAX_ISSUES,
        },
        "local": True,
        "note": meta.LOCALITY_NOTE,
    }


def _related_ref(body: dict) -> dict:
    """The *other* run named by a relate/unrelate body, as the object it was sent as.

    One nested object rather than three more top-level fields, and that is the
    decision worth stating: the thing being related is a **run**, so it carries a
    run's field names — ``related_host``/``related_project``/``related_slug``
    would be a second spelling of the identity every other route on this API
    already has one spelling for, and the ``uid`` a schema-2 run is addressed by
    (spec §6.1) rides in it the same way. The refusal names the shape because
    the mistake it catches (a bare string, or the composite key) is the natural
    one.

    Raises :class:`lmer_platform.relations.RelationError` rather than an
    ``HTTPException`` so the two routes keep one handler and one status source —
    ``HTTPException`` is not in scope out here anyway (see :func:`create_app`).
    """
    related = body.get("related")
    if not isinstance(related, dict):
        raise RelationError(
            'related must be an object naming the other run — {"host": ..., '
            '"project": ..., "slug": ...}, the same three fields this body names '
            f"the first run with — got {type(related).__name__}"
        )
    return related


def _relations_reply(run: dict, extra: Optional[dict] = None) -> dict:
    """The body all three relation routes answer with (T53).

    One shape for the read and both writes, for :func:`_meta_reply`'s reason: a
    caller that just related two runs holds the run's relations as they now are and
    does not have to re-read to learn what happened. *extra* is what only a write
    can say — which run it acted on, and whether anything changed.

    Each relation carries the title this orchestrator has for that run when there
    is one. That is a decoration added here rather than in
    :mod:`lmer_platform.relations`, deliberately: the relation itself is about run
    keys and nothing else, while a *listing* names a run by its title when it has
    one (T65) — and a switcher showing two slugs that differ by one word is the
    hunt this feature exists to end. Read from one snapshot, not one read per
    relation.

    ``local`` and its ``note`` say the thing nobody would otherwise be told: this
    is platform state (spec D3), so these relations belong to this orchestrator
    and not to the runs — see :mod:`lmer_platform.relations`.
    """
    titles = meta.load_all()
    payload = {
        "run": _run_echo(run),
        "relations": [
            {
                **entry.to_dict(),
                "title": meta.RunMeta.from_dict(
                    entry.key, titles.get(entry.key)
                ).title,
            }
            for entry in relations.list_for(*_run_parts(run))
        ],
        # The daemon's own cap, so a UI can say how many are left from the number
        # that will actually refuse the next one rather than from a copy of it.
        "limits": {"relations": relations.MAX_RELATIONS_PER_RUN},
        "local": True,
        "note": relations.LOCALITY_NOTE,
    }
    payload.update(extra or {})
    return payload


def _handoff_reply(state) -> dict:
    """The body both assistant-handoff routes answer with (T60).

    One shape for the read and the write, for :func:`_meta_reply`'s reason: an
    assistant that has just written its note does not have to re-read to learn
    what was stored, and what comes back *is* what was stored — stripped, since
    :mod:`lmer_platform.assistant` bounds and strips it on the way in.

    ``limit`` is the daemon's own ceiling rather than a copy of it, so a client
    counts against the number that will actually refuse the text. ``generation``
    rides along because it is what makes the note interpretable: a note from
    generation 4 read by generation 5 is a handover, and one read by generation 4
    is its own draft.

    ``note`` is present even when there is nothing to say (``None`` then), and
    carries the one distinction a starting assistant has to be able to make —
    see :data:`_NO_HANDOFF_NOTE`.
    """
    latest = assistant_history.latest()
    previous = assistant_history.reference(latest["previous_session"]) if latest else None
    return {
        "handoff": state.handoff,
        "handoff_at": state.handoff_at,
        "generation": state.generation,
        "previous_session": previous,
        "limit": assistant.MAX_HANDOFF_CHARS,
        "note": None if state.handoff else _NO_HANDOFF_NOTE,
    }


def _instructions_reply(state, assistant_name: str = bus_comms.DEFAULT_ASSISTANT_NAME) -> dict:
    """The body both standing-instruction routes answer with (T87).

    Shaped like :func:`_handoff_reply` on purpose — one read/write shape, the
    daemon's own ``limit`` rather than a copy of it, and a ``note`` that is present
    even when there is nothing to say — because the two documents are read by the
    same agent in the same startup breath and a second shape would be a second
    thing to get wrong. What differs is what the fields *mean*: this document is
    never consumed, so there is no generation to interpret it against; it is the
    operator's standing orders and it is as true for generation 12 as it was for
    generation 1.

    Scrubbed here as well as in :func:`lmer_platform.assistant.set_instructions`,
    which is the same both-directions rule
    :func:`lmer_platform.transcripts._scrub` already serves and the same shape as
    the digest spool being bounded on write and trimmed on read: this route also
    serves a *browser*, and the file underneath is a plain hand-editable one, so
    "it was clean when we stored it" is not a property this end can assume.
    """
    document = state.instructions
    workspace_id = project_scope.current()
    reply = {
        "instructions": transcripts._scrub(document) if document else None,
        "instructions_at": state.instructions_at,
        "limit": assistant.MAX_INSTRUCTIONS_CHARS,
        "note": None if document else _NO_INSTRUCTIONS_NOTE,
    }
    # Issue 448: read after the permanent document, which they never count against.
    # An unreadable store must not cost the permanent document its read.
    try:
        reply["temporary"] = temporary_orders.in_force(workspace_id)
        reply["temporary_text"] = temporary_orders.render(workspace_id, assistant_name)
    except StoreError as exc:
        logger.warning("platform_temporary_orders_unreadable error=%s", exc)
        reply.update(temporary=None, temporary_text=None,
                     temporary_note=f"temporary standing orders are unreadable: {exc}")
    return reply


#: What both assistant-config routes have to say out loud, every time (issue
#: #234): the two facts about this surface that read as bugs when discovered by
#: experiment. A changed setting that does nothing *visible* looks broken unless
#: the reply says the running incarnation is deliberately untouched, and a
#: persisted value that never takes effect looks broken unless the reply says an
#: export is standing in front of it.
_CONFIG_SCOPE_NOTE = (
    "launch settings apply to the NEXT incarnation: the running assistant keeps its "
    "context window until it is stopped or rotated. A value whose source is "
    "'env' is an export shadowing config.json — what POST persists here has no "
    "effect until that export is removed. The daemon reads the checkin, nudge and "
    "rotation groups on its next tick, so a change there takes effect without a "
    "rotation. "
    "chat_show_transcript, chat_tint_operator, chat_enter_sends, chat_scroll_long_messages and "
    "dock_keep_last_notes are browser "
    "display settings applied on config refresh; none requires an assistant rotation. The "
    "resources group is "
    "read-only and environment-only, and like the launch settings it applies "
    "to the next incarnation: changing it does not resize a running container."
)


def _assistant_config_reply(extra: Optional[dict] = None) -> dict:
    """The body both assistant-config routes answer with (issue #234).

    One shape for the read and the write, for :func:`_meta_reply`'s reason: the
    reply to a write is the effective configuration as it now stands, re-resolved
    through the same chain the next start will use — which is what lets a client
    see, without a second read, that the value it just persisted is (or is not)
    the one in effect. Each key carries its ``source`` because the chain's one
    trap is an export shadowing the file; see :data:`_CONFIG_SCOPE_NOTE`.

    *extra* is what only a write can say — which keys it changed.
    """
    payload = {
        "settings": {
            key: setting.to_dict()
            for key, setting in assistant_settings().items()
        },
        # These groups can apply without restarting the assistant.
        "chat": {
            key: setting.to_dict()
            for key, setting in chat_settings().items()
        },
        # Every run's operator channel dock (issue #465): a display preference
        # edited from the platform settings page, served here too because the
        # run view reads its display settings from this reply.
        "dock": {
            key: setting.to_dict()
            for key, setting in dock_settings().items()
        },
        "checkin": {
            key: setting.to_dict()
            for key, setting in checkin_settings().items()
        },
        "nudge": {
            key: setting.to_dict()
            for key, setting in nudge_settings().items()
        },
        # The context-fullness reminder (issue #446). Beside nudge rather than
        # under it: what it watches is the assistant's own window, not the
        # spool, and it is the one setting here whose effect is a recommendation
        # to end the incarnation reading it.
        "rotation": {
            key: setting.to_dict()
            for key, setting in rotation_settings().items()
        },
        "terminal": {
            key: setting.to_dict()
            for key, setting in terminal_settings().items()
        },
        # The chat-upload group (issue 246). Here because the write route already
        # accepts ``upload_max_bytes`` — it is in ``INT_SETTINGS`` — and a key a
        # route persists and reports under ``changed`` while showing nothing of
        # it back is a 200 an operator cannot check (!272 review). ``types`` rides
        # along read-only: it is a list, so it is not one of the integer keys the
        # write accepts, and an operator reading a cap without the allowlist
        # beside it knows half the answer.
        "uploads": {
            **{
                key: setting.to_dict()
                for key, setting in upload_settings().items()
            },
            "types": list(upload_types()),
        },
        # The assistant's own container allocation (issue #453). Read-only:
        # these resolve from the daemon's environment alone, so there is no
        # stored value for a write route to persist — reported here because a
        # setting an operator cannot see the effect of is one they cannot
        # check, and the source says whether an export is answering.
        "resources": {
            key: setting.to_dict()
            for key, setting in assistant_resource_settings().items()
        },
        "note": _CONFIG_SCOPE_NOTE,
    }
    if projects.enabled() and project_scope.current():
        overrides = projects.get(project_scope.current())["settings"]
        for key, value in assistant._launch_settings(None)[0].items():
            if key in payload["settings"]:
                payload["settings"][key].update(value=value, source="project" if key in overrides else payload["settings"][key]["source"])
    payload.update(extra or {})
    return payload


def _body_launch_settings(payload: dict) -> Optional[dict]:
    """The per-call launch overrides in a start/rotate body, or ``None``.

    Everything except ``handoff`` — which travels beside them in the same body
    and is not a launch setting — is passed through, unknown keys included,
    so an unknown key gets :func:`lmer_platform.assistant._launch_settings`'s
    own refusal. Lifting only the known keys here would silently drop a typo
    (``{"modle": "gpt-x"}``): a 200, a session running the standing settings,
    and an operator who believes the override took. Values are not coerced
    either, the rule every assistant route follows: an unusable one keeps the
    module's refusal (400, naming the field) instead of arriving as ``None``
    and reading as "leave it alone".
    """
    named = {key: value for key, value in payload.items() if key not in ("handoff", "workspace_id")}
    _refuse_worker_settings(named)
    return named or None


def _refuse_worker_settings(body: dict) -> None:
    """The assistant's routes write project settings, and the assistant may
    call them: a delegation it could set would be one it grants itself (#594)."""
    named = sorted(set(body) & set(projects.WORKER_SETTING_KEYS))
    if named:
        raise projects.ProjectError(
            f"{', '.join(named)} is a project setting: change it with PATCH /api/projects/{{id}}",
            code="project_setting",
        )


def _run_dir_files(root: Path) -> tuple[list[str], bool]:
    """Run-dir-relative paths of the readable files under *root*, sorted.

    Read off disk rather than from a list of the names a run is *supposed* to
    hold: what a taskdef writes changes with the taskdef, and a hardcoded list
    would hide the one file somebody came here to read. Directories are descended
    into so ``reports/`` and its contents appear as ``reports/<name>``; dot
    entries are skipped, since nothing a run writes starts with one and anything
    that does belongs to git or an editor; an entry this daemon cannot read is
    dropped rather than linked, because a link to a file that is not there is
    worse than its absence.

    Returns the paths and whether :data:`_MAX_RUN_FILES` truncated them. Never
    raises — the listing is a convenience, and an unwalkable directory is a thing
    to report as empty rather than a reason to fail the request.
    """
    found: list[str] = []
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [name for name in dirnames if not name.startswith(".")]
            here = Path(dirpath)
            for name in filenames:
                if name.startswith("."):
                    continue
                entry = here / name
                if not entry.is_file() or not os.access(entry, os.R_OK):
                    continue
                found.append(entry.relative_to(root).as_posix())
    except OSError as exc:
        logger.warning("platform_run_files_unwalkable path=%s error=%s", root, exc)
    found.sort()
    return found[:_MAX_RUN_FILES], len(found) > _MAX_RUN_FILES


def _run_files_reply(config: PlatformConfig, run: dict) -> dict:
    """One run's files and the forge URL of each (T66).

    The operator asked: "the detail view should have a list of run files, clicking
    takes the user to the work repo (gitlab, github etc.,) to view the file". The
    run dir is where a run's whole record lives — the spec, the plan, the ledger,
    the events, the reports — and the UI showed none of it.

    Two things here are not what the container-side :func:`work_repo.git_ops.
    web_url_for` does, and both are forced by where this runs. The paths are
    resolved against the daemon's **mirror** (:func:`resolve_run_dir`), because
    there is no ``/work`` on the host; and the web base comes from
    ``config.work_repo_url`` rather than a checkout's ``origin``, because the
    mirror's origin is deliberately rewritten to a credential-free URL and the
    configuration is the copy that is always there. That configured URL is
    routinely **tokenised** (``LMER_WORK_REPO`` normally is), so it goes through
    ``_web_base_from_remote``, which keeps only host and project path — this is
    the one property in here that must not regress, since what comes out is
    rendered as a link in a browser and a link is a URL somebody copies.

    A run absent from the mirror answers ``present: false`` with no files, which
    is a state and not an error: a freshly spawned run has pushed nothing yet.

    Every path in the reply is ``ref.rel_path`` — the address the resolver
    recorded — joined with a file name, and never a path composed from the
    ``(host, project, slug)`` the request carried. Those three are the run's
    IDENTITY and two of them are not where it lives: a named run sits in
    ``runs/<slug>--<name>`` (T90), and in schema form the whole record is a
    session dir under a project named by the registry rather than by its repo
    (issue #353, D7/D22). Composing here would produce a link to a directory that
    does not exist, which is the shape of the bug T90 fixed and the reason
    :class:`lmer_platform.workrepo.RunDirRef` carries an address at all.

    The forge is resolved exactly as ``web_url_for`` resolves it — the operator's
    ``work_repo_forge`` when set, then the host, then GitLab. T66 shipped this call
    with no default on the reasoning that a guessed layout 404s, and that was the
    wrong place to be honest: the deployed work repo is a self-hosted GitLab at
    ``git.<domain>``, which detection cannot name, so the same run dir came back
    linked from ``work`` and as plain names here — one surface contradicting the
    other about a URL either could have built. The opt-out moved to the knob, where
    an operator who really is on something else can say ``none`` once.
    """
    ref = resolve_run_dir(
        config, run.get("host"), run.get("project"), run.get("slug") or None,
        uid=_bound_uid(run) or None,
    )
    base = _web_base_from_remote((config.work_repo_url or "").strip()) or ""
    branch = checkout_branch(config.mirror_path)
    forge = config.work_repo_forge

    files: list[dict] = []
    truncated = False
    if ref is not None:
        names, truncated = _run_dir_files(ref.path)
        files = [
            {
                "name": name,
                "url": forge_web_url(
                    base,
                    branch,
                    f"{ref.rel_path}/{name}",
                    forge=forge,
                    default_forge=FORGE_GITLAB,
                ),
            }
            for name in names
        ]

    return {
        "run": _run_echo(run),
        "rel_path": ref.rel_path if ref is not None else None,
        "present": ref is not None,
        "files": files,
        "truncated": truncated,
        "run_dir_url": (
            forge_web_url(
                base,
                branch,
                ref.rel_path,
                is_dir=True,
                forge=forge,
                default_forge=FORGE_GITLAB,
            )
            if ref is not None
            else None
        ),
        "note": _RUN_FILES_NOTE,
    }


_RUN_SESSIONS_NOTE = (
    "the session records of this run's _runs/<slug>/ group in this daemon's "
    "mirror, oldest start first. Each is one launch, addressed by its uid; "
    "live, tracked and the project fields are this orchestrator's own. No pull "
    "is forced, so a launch that pushed seconds ago can be missing for one "
    "interval."
)


#: The per-row fields of ``GET /api/runs/sessions`` that come from this
#: platform rather than the mirror: what a caller scoped to one project may not
#: see on a sibling homed in another (:func:`_run_sessions_reply`).
_RUN_SESSIONS_PLATFORM_FIELDS = (
    "live", "live_session", "tracked", "workspace_id", "home_revision",
    "confirm_project", "workspace_name", "workspace_color",
)


def _run_sessions_reply(
    config: PlatformConfig, run: dict, parts: tuple, *, scope: Optional[str] = None
) -> dict:
    """``{run, form, group, sessions, note}`` for one ``_runs/<slug>/`` group (#374).

    The records come from :func:`lmer_platform.workrepo.group_sessions` — mirror
    facts only, in start order — and this adds what only the platform knows, per
    ROW rather than per request:

    - ``live`` / ``live_session``: a live registry entry filed under that row's
      uid (:func:`lmer_platform.spawn.live_session_for_run`, spec §6.3);
    - ``tracked``: whether that uid is tracked (:func:`get_tracked`);
    - ``current``: the row the request addressed — its ``uid``, or the uid its
      slug-keyed entry was bound to (:func:`_bound_uid`). A slug alone names
      the group, not one launch, so then no row is current;
    - ``workspace_id`` / ``home_revision`` / ``confirm_project`` (and the
      project's name and colour): the row's OWN authorized project context,
      read through :func:`lmer_platform.project_api.annotate` — exactly the
      call that puts those fields on a fleet row for RunDetail's resume — keyed
      by the child's own run key (astra PR6). A resume posted from a child row
      therefore never borrows the parent row's home revision, which the
      request binding would refuse as a stale one.

    A row whose id is not a 32-hex uid (a timestamp-id launch of a schema-1
    tree) answers ``live`` and ``tracked`` as ``None``: those are keyed by the
    group's slug there, and a slug-level session cannot be attributed to one of
    its launches. Its project context is the slug run's, which is its key.

    *scope* is the one project a non-operator caller may see (projects on,
    the request bound to it). A sibling row homed in ANOTHER project keeps its
    mirror facts — the group is one target's, already addressed — but loses
    every platform fact: its live session, tracking, workspace and revision
    are that project's business, as ``/api/state`` hides them too.
    """
    # deferred: import cost — project_api -> fastapi adds ~250 ms
    from . import project_api

    host, project = parts[0], parts[1]
    slug = run.get("slug") or None
    found = group_sessions(config, host, project, slug, uid=run.get("uid") or None)
    requested = _bound_uid(run) or None
    # A row with no uid is keyed by its group's slug — the group directory's
    # name, since a request by uid alone names no slug.
    group_slug = slug or (found["group"].rsplit("/", 1)[-1] if found["group"] else None)
    rows = []
    for facts in found["sessions"]:
        row_uid = facts["uid"]
        by_uid = bool(UID_RE.fullmatch(row_uid or ""))
        live = (
            live_session_for_run(host, project, slug, uid=row_uid) if by_uid else None
        )
        tracked = (
            get_tracked(host, project, uid=row_uid) is not None if by_uid else None
        )
        context = project_api.annotate({"sessions": [{
            "host": host, "project": project, "slug": group_slug,
            "uid": row_uid if by_uid else None,
            "session": {"id": live.get("id")} if live else None,
        }]})["sessions"][0]
        rows.append({
            **facts,
            "live": (live is not None) if by_uid else None,
            "live_session": live.get("id") if live else None,
            "tracked": tracked,
            "current": requested is not None and row_uid == requested,
            "workspace_id": context.get("workspace_id"),
            "home_revision": context.get("home_revision"),
            "confirm_project": bool(context.get("confirm_project")),
            "workspace_name": context.get("workspace_name"),
            "workspace_color": context.get("workspace_color"),
        })
        if scope is not None and rows[-1]["workspace_id"] != scope:
            rows[-1].update(dict.fromkeys(_RUN_SESSIONS_PLATFORM_FIELDS))
    return {
        "run": _run_echo(run),
        "form": found["form"],
        "group": found["group"],
        "sessions": rows,
        "note": _RUN_SESSIONS_NOTE,
    }


def _fold_checkins(payload: dict) -> None:
    """Put each row's check-in facts on the row, in place (issue #244).

    On the payload rather than left to the client, like every other joined fact
    here: the view is polled from a phone, and a request per row is one per
    tracked run on the first screen the app draws.

    It is a **read**. A fleet poll must not move the stamps, or a browser left
    open on the list would keep the whole fleet looking fresh — the trap the
    caller check closes, arriving through the other door.

    Both lists get it: ``attention`` holds separate copies of the same rows.

    The MR-activity cache is *read*, never refreshed, for the same reason: a poll
    must not become a GitLab request per row. The detector keeps it current, so a
    review whose MR has not moved reads the same here as in the digest (#401).
    """
    window = checkin_settings()["window_seconds"].value
    marks = checkin.read_marks()
    activity = mr_activity.read_cache()
    for row in (payload.get("runs") or []) + (payload.get("attention") or []):
        if isinstance(row, dict):
            row["checkin"] = checkin.row_checkin(
                row, marks, window=window, activity=activity
            )


def _fold_mute(payload: dict, sessions: list) -> None:
    """Put ``muted`` on each row, in place (#458).

    Before :func:`_fold_checkins`, which reads it: a muted run is not eligible
    for a check-in, so its row must not carry a stale marker either. Always a
    boolean, so a listing tests one field.

    Through :func:`lmer_platform.mute.run_muted`, the resolver the record
    filter uses, so a row never says muted while its chatter still spools —
    or the other way round, for a session row still spelled by a slug a key
    transition or a rename left behind.
    """
    entries = mute.load_all()
    index = load_index() if entries else {}
    by_session = mute.muted_sessions(sessions)
    for row in (payload.get("runs") or []) + (payload.get("attention") or []):
        if not isinstance(row, dict):
            continue
        session = row.get("session")
        session_id = session.get("id") if isinstance(session, dict) else None
        row["muted"] = mute.run_muted(key_parts_lenient(row), entries, index) or (
            session_id is not None and session_id in by_session
        )


def _fold_threads(payload: dict) -> None:
    """Put each row's chat-thread connections on the row, in place (issue #412).

    On the payload for the same reason as the check-ins above it: the icons are
    drawn on every row of the first screen the app paints, and a request per row
    to find out whether a run is mirrored into a thread is one per tracked run.

    Keyed by the row's *current* session, because that is what a connection is a
    connection to. A row whose session has ended keeps its connections and shows
    them as not running, rather than losing them the moment the run stops.

    Both lists get it: ``attention`` holds separate copies of the same rows.
    """
    component = connectors.get_connectors()
    if component is None:
        return
    for row in (payload.get("runs") or []) + (payload.get("attention") or []):
        if not isinstance(row, dict):
            continue
        session = row.get("session")
        session_id = session.get("id") if isinstance(session, dict) else None
        row["threads"] = component.listing(session_id) if session_id else []


def _fold_relations(payload: dict) -> None:
    """Put every related pair in the fleet on the payload, once.

    On the payload for the reason the open questions and the statusline are: the
    view that wants these renders the *whole* fleet at once, so one relation
    request per run per poll is the wrong shape rather than a constant factor to
    accept. :func:`lmer_platform.relations.all_pairs` is a single file read and
    already yields each pair once, so nothing here de-duplicates.

    An edge is kept only when both of its runs are rows on this payload. An
    endpoint with no row is an edge attached to nothing — and dropping it here
    keeps the two lists honest with each other, so a consumer can join on
    ``run_key`` without checking. Relations naming an untracked run are not
    lost: they stay where they have always been shown and named, on that run's
    own detail view (``GET /api/runs/relations``), which this does not touch.
    """
    keys = set()
    for row in payload.get("runs") or []:
        if not isinstance(row, dict):
            continue
        # The row names its run in full at the top level
        # (:class:`lmer_platform.inventory.RunView`), which is the same shape
        # ``runKey()`` composes from in the browser — so the client joins these
        # edges to its nodes without parsing anything.
        parts = key_parts_lenient(row)
        if parts is not None:
            keys.add(run_key(*parts))
    payload["relations"] = [
        {"a": first, "b": second}
        for first, second in relations.all_pairs()
        if first in keys and second in keys
    ]


def _fold_references(payload: dict) -> None:
    """Put each row's reference threads on the row, in place (issue #414).

    On the payload for :func:`_fold_threads`'s reason, but keyed by the **run**
    rather than by its session, which it outlives.

    Both lists get it: ``attention`` holds separate copies of the same rows.
    """
    stored = references.load_all()
    if not stored:
        return
    for row in (payload.get("runs") or []) + (payload.get("attention") or []):
        if not isinstance(row, dict):
            continue
        # The flat fleet row, or a nested ``run`` block when the row has no flat
        # identity, keyed by its uid when it carries one.
        parts = key_parts_lenient(row)
        if parts is None:
            continue
        key = run_key(*parts)
        row["references"] = [
            item for item in (references.ThreadReference.from_dict(raw) for raw in stored.get(key) or [])
            if item is not None
        ]
        row["references"] = [item.to_dict() for item in row["references"]]


def _fold_readopt(payload: dict, marks: dict) -> None:
    """Put "re-adopt by uid" and its candidates on the rows that need it, in place.

    *marks* is :func:`lmer_platform.run_transition.readopt_marks`: an entry left
    unresolved by the key transition carries its candidate records, and one whose
    carry kept two differing values names the stores that clashed (spec §6.1).
    ``readopt`` is ``None`` on every other row. Both lists get it, like the
    folds above.
    """
    for row in (payload.get("runs") or []) + (payload.get("attention") or []):
        if not isinstance(row, dict):
            continue
        parts = key_parts_lenient(row)
        mark = marks.get(run_key(*parts)) if parts is not None else None
        row["readopt"] = dict(mark) if mark else None


def build_state(config: PlatformConfig, *, force_pull: bool = False, mirror=None) -> dict:
    """Assemble the fleet view for the runs **this orchestrator tracks**.

    Scope comes from the local run index, never from the shared work repo (spec
    D25): the repo is shared across devs, so enumerating it would report other
    people's blocked runs as needing this operator's input. A fresh orchestrator
    tracks nothing and returns an empty view — correct, not broken.

    Sessions are read with ``live_only=False`` on purpose: a stale entry is the
    evidence that a session crashed, and filtering it out here would silently
    drop crashed runs from the attention list (see
    :mod:`lmer_platform.inventory`).

    Each stage is timed into :data:`lmer_platform.load.BUILDS` (#561), so
    ``/api/health`` and the slow-request log can say which stage a slow build
    spent its time in — the publication-lock wait separately from the work done
    under it, since that lock is what ``GET /api/assistant`` queues on.

    ``mirror`` is the status of a pull the caller has already made, and this
    build then pulls nothing: ``GET /api/state`` pulls per request and shares
    the build (:mod:`lmer_platform.state_flight`), and a ``git fetch`` inside a
    shared build would hold every request that joined it.
    """
    stages = load.BUILDS.begin()
    try:
        payload = _build_state(config, force_pull=force_pull, pulled=mirror, stages=stages)
    except BaseException:
        load.BUILDS.abandon()
        raise
    load.BUILDS.end(stages, finished_at=utc_now_iso())
    return payload


def _build_state(config: PlatformConfig, *, force_pull: bool, pulled, stages) -> dict:
    mirror = (pulled if pulled is not None else pull(config, force=force_pull)).to_dict()
    stages.mark("pull")
    # The tree's form, so the UI can gate its schema views (#374): a presence
    # test and no validation — the validator runs only behind
    # GET /api/workrepo/schema, never on the poll.
    mirror["form"] = schema_report.mirror_form(config)
    # Before the index and the registry are read: an entry a pre-A2 daemon keyed
    # by slug for a schema-2 group is bound to its record or marked unresolved
    # here, so it is never shown on "the newest record in the group", and a live
    # session's registry entry it canonicalizes joins the bound row (spec §6.1).
    # A read of the index and nothing else once every entry carries its uid.
    run_transition.reconcile(config)
    readopt = run_transition.readopt_marks()
    stages.mark("reconcile")
    # Ports are reported by the child after the spawn returned, so folding them in
    # happens on the read path (see spawn.absorb_ports).
    with assistant._PUBLICATION_LOCK:
        stages.mark("publication_wait")
        sessions = projects.inventory_sessions(list_sessions(live_only=False))
    stages.mark("sessions")
    # A forgotten run's index entry is gone, but its retained registry sessions
    # are evidence: leave them on disk and out of the fleet view (#527).
    sessions = filter_forgotten(sessions)
    sessions = absorb_ports(sessions)
    tracked = list_tracked()
    # Each ref travels with the entry that resolved it, so the inventory keys the
    # row by that entry — uid or slug (spec §6.1) — and never re-derives a key
    # from the directory it found. A uid-keyed entry is resolved by its uid: the
    # slug walk would hand back the group's newest record, which for the older
    # of two launches is the other launch's.
    refs = [
        (entry, ref)
        for entry, ref in (
            (entry, resolve_run_dir(
                config, entry.host, entry.project, entry.slug, uid=entry.uid,
            ))
            for entry in tracked
            # An unresolved entry names no record: any one would be a guess.
            if "candidates" not in readopt.get(entry.key, {})
        )
        if ref is not None
    ]
    # A live session's open questions ride on the fleet payload rather than
    # costing a request per run: the view is polled from a phone, and "which of
    # these is waiting on me" is the question it exists to answer.
    inventory = build_inventory(
        refs, sessions, tracked=tracked, questions=ask.pending_by_session(sessions),
        # What each live session last published about itself (#248), read here
        # for the same reason its questions are: the run list and the run view
        # both want it, and neither should cost a request per row.
        statusline=statusline.by_session(sessions),
        # Resolved here, where config is in hand: defaulting deeper would leave
        # a host's config.json with no effect (#243).
        stall=StallPolicy(
            idle_after=config.stall_idle_seconds,
            backstop_after=config.stall_backstop_seconds,
        ),
    )
    stages.mark("inventory")

    slot_entries, slots_problem = stored_slots_or_problem()
    payload = {
        "schema": SCHEMA_VERSION,
        "generated_at": utc_now_iso(),
        "config": _config_summary(config, mirror),
        "mirror": mirror,
        "tracked": {
            "count": len(tracked),
            "runs": [entry.to_dict() for entry in tracked],
        },
        # On this payload rather than a route of its own (#245): a second
        # endpoint for the view to poll would be a second thing to keep in step.
        # The sessions read above are passed in to save a registry read;
        # ``slot_rows`` filters them for liveness itself, which matters because
        # this list deliberately includes dead entries.
        #
        # Slots are re-read from ``config.json`` here rather than taken off the
        # boot-time config (#256): this daemon is what writes that file now, and
        # a row that could not show the operator's own edit until a restart is
        # the failure the editor exists to remove.
        "slots": [
            row.to_dict()
            for row in slot_rows(
                replace(config, slots=slot_entries), sessions=sessions,
            )
        ],
        # ``None`` unless ``config.json`` exists and could not be read. Empty
        # slots is otherwise a claim about the host — "this one declares none" —
        # and a file saved mid-edit would make that claim while the spawn gate
        # refused by the wrong name.
        "slots_problem": slots_problem,
    }
    payload.update(inventory.to_dict())
    _fold_mute(payload, sessions)
    _fold_checkins(payload)
    _fold_threads(payload)
    _fold_references(payload)
    _fold_relations(payload)
    _fold_readopt(payload, readopt)
    usage_api.fold_state(payload, usage_live.current(), table=usage_api.price_table(config)[0])
    stages.mark("folds")
    if not tracked:
        payload["hint"] = (
            "No runs are tracked yet. The view is scoped to runs this "
            "orchestrator spawned or adopted — never the whole shared work "
            "repo. Adopt one with POST /api/runs/adopt or "
            "`lmer platform adopt <host>/<project>/<slug>`."
        )
    return payload


#: What a root has to call the directory its taskdefs live in. Two names in the
#: work repo: ``_taskdef`` is the schema-owned one (issue #353, D6/§2) and the
#: bare name is grandfathered until a tree migrates, so both are read, in that
#: order — the container's own order (:func:`lmer_cli.container.taskdefs.
#: work_repo_taskdef_dirs`). The built-in root below keeps the bare name alone:
#: it is a code checkout, not a plexus.
_TASKDEF_DIRNAME = "taskdef"
_WORK_TASKDEF_DIRNAMES = ("_taskdef", _TASKDEF_DIRNAME)


def _package_taskdef_root() -> Path:
    """The root beside the installed package: …/<root>/src/lmer_platform → …/<root>.

    Its own function so a test can neutralise this one candidate and exercise the
    others — in a checkout it always resolves, which would otherwise mask them.
    """
    return Path(__file__).resolve().parents[2]


def _holds_taskdefs(root: Path) -> bool:
    """Whether *root* has a ``taskdef/`` with at least one taskdef in it.

    ``lmer``'s own :func:`lmer_cli.cli._discover_tasks` decides what counts, so
    "is this a taskdef directory" is answered in one place. Requiring a hit also
    keeps a candidate that would contribute nothing from shadowing a later one
    that would, and keeps an unrelated project's ``taskdef/`` — reachable through
    the cwd probe below — from being read as lmer's.
    """
    return bool(_discover_tasks(root / _TASKDEF_DIRNAME))


def _taskdef_root_candidates() -> list:
    """Every place the built-in taskdefs might be, in precedence order."""
    candidates: list = [_package_taskdef_root()]

    root = repo_root_path()
    if root is not None:
        candidates.append(root)

    candidates.append(Path.cwd())
    return candidates


def _builtin_taskdef_root() -> Optional[Path]:
    """The root whose ``taskdef/`` holds the built-in taskdefs, or ``None``.

    This asks "where are the taskdefs" rather than "is this an installed
    package", for the reason :func:`lmer_platform.ui_build.web_source_dir` sets
    out at length — it is the same bug a second time. Discovery used to hand
    :func:`lmer_cli.runtime.repo_root_path` straight to
    :func:`lmer_cli.cli._get_taskdef_paths`, and that is ``None`` whenever
    install mode says INSTALLED; the paths list came back empty, discovery
    enumerated nothing, and the run dialog offered only the single name its own
    form defaults to. Install mode was never the question.

    Resolution order, first hit wins:

    1. Beside the installed package (``…/src/lmer_platform`` → ``…/taskdef``),
       which covers an editable install and a plain checkout.
    2. The repo root, for developer mode.
    3. ``./taskdef`` under the current directory — a daemon started from a
       checkout it was not installed from.

    ``$LMER_TASKDEF_PATHS`` is deliberately not a candidate here: it is not a
    fallback but an addition, and :func:`lmer_cli.cli._get_taskdef_paths` already
    appends every directory it names *on top of* whatever this returns. So a host
    with no checkout anywhere still has an explicit way in, and it keeps working
    once this does find something.
    """
    for candidate in _taskdef_root_candidates():
        if _holds_taskdefs(candidate):
            return candidate
    return None


def _inside_mirror(root: Path, candidate: Path) -> Optional[Path]:
    """*candidate* resolved, or ``None`` when it does not land inside *root*.

    The containment re-check is the one in :func:`_safe_asset`, for the same
    reason: the segments below come out of a repo URL a caller supplied, and
    ``_parse_repo_url`` hands back whatever path that URL had — ``..`` segments
    included. Without this, a crafted repo URL would aim the taskdef search at a
    directory outside the mirror and the menu would report what it found there.
    Resolving first also refuses a project dir that is a *symlink* out of the
    mirror. *root* is expected already resolved.
    """
    try:
        resolved = candidate.resolve()
        resolved.relative_to(root)
    except (OSError, RuntimeError, ValueError):
        return None
    return resolved


def _mirror_project_dir(mirror: Path, host: str, project: str) -> Optional[Path]:
    """``{mirror}/{host}/{project}``, or ``None`` when that is not inside the mirror.

    The host bucket (issue #353, D9): where a repo nobody has named yet keeps its
    work, and where every project in a tree with no manifest lives. Positional on
    purpose — that path is derived from the remote, so it is the one place the
    work repo still encodes identity — and it is a permanent holding form rather
    than a transitional one, so this never retires. Which record areas the
    project holds (``runs/``, ``_runs/``, both) is not part of the question.
    """
    if not (host and project):
        return None
    root = mirror.resolve()
    return _inside_mirror(root, root / host / project)


def _plexus_project_dir(mirror: Path, repo_url: Optional[str]) -> tuple:
    """``(schema-form project dir, problem)`` for *repo_url* in the mirror (D20).

    The second tree shape (issue #353): with a ``_lmer.yaml`` at the mirror
    root the project dir is a flat top-level SHORT NAME (D7), and nothing in a
    repo URL says which name that is — only the registry does (D8). So the URL is
    looked up across every entry's ``repo:`` and ``remotes:`` through
    :mod:`lmer_schema`, which is the one definition of both the normalization
    (D21) and the registry rules; a second copy here would offer the operator a
    menu the container disagrees with, the same trade the taskdef discovery
    imports at the top of this module make.

    Three answers, and the third is the one that matters:

    - **no manifest** — the tree is legacy, ``(None, None)``, and the caller
      falls through to the host bucket exactly as it always did;
    - **no registry entry** — the repo is unnamed, also ``(None, None)``: names
      are never derived (D9), so its work is in the bucket and stays there,
      visibly unnamed, until a human names it;
    - **a manifest that is present but unusable** — ``(None, <reason>)``, and the
      caller drops BOTH project tiers. Fail-closed, matching
      :func:`lmer_cli.container.taskdefs._plexus_project_dir`: a one-character
      typo in a migrated tree must not silently point the search back at the
      stale pre-migration ``{host}/{project}`` bucket, which is the demotion D20
      exists to make impossible. The global tier is not a project claim and is
      unaffected.

    A failure to *import* the core is not a broken manifest — it is a checkout
    with nothing schema-shaped in it — so it degrades to legacy and says
    nothing, the split D20 draws for the work CLI's resolver.
    """
    try:
        # deferred: optional dependency — the lmer_schema core may be absent; ImportError degrades (D20)
        from lmer_schema import ManifestError, has_manifest, load_registry
    except ImportError:  # pragma: no cover - the package ships with this one
        return None, None
    if not has_manifest(mirror):
        return None, None
    try:
        registry = load_registry(mirror)
    except ManifestError as exc:
        return None, str(exc)
    except OSError as exc:  # pragma: no cover - load_manifest wraps these
        return None, f"unreadable: {exc}"
    if registry is None or not repo_url:
        return None, None
    project = registry.lookup(repo_url)
    if project is None:
        return None, None
    return _inside_mirror(mirror.resolve(), project.dir(mirror)), None


def _mirror_project_dirs(
    mirror: Path, host: str, project: str, repo_url: Optional[str]
) -> list:
    """Every project dir in the mirror this repo's work could be filed under.

    Schema form first, then the host bucket — the container's order, and the
    order the schema gives them: a migrated tree answers from its registry, and
    the bucket is what holds a repo the registry does not name (D9). Both are
    offered when both exist, because a tree migrates one project at a time and
    the taskdefs may not have moved with the runs yet.

    Empty on an unusable manifest, which drops the bucket too — see
    :func:`_plexus_project_dir` for why that is not merely conservative.
    """
    schema_dir, problem = _plexus_project_dir(mirror, repo_url)
    if problem is not None:
        logger.warning(
            "platform_mirror_manifest_unusable path=%s problem=%s — the project "
            "taskdef tier is dropped rather than resolved against the "
            "pre-migration path",
            mirror / "_lmer.yaml", problem,
        )
        return []
    roots = [schema_dir] if schema_dir is not None else []
    bucket = _mirror_project_dir(mirror, host, project)
    if bucket is not None:
        roots.append(bucket)
    return roots


def _work_repo_taskdef_dirs(
    config: Optional[PlatformConfig],
    *,
    target: str = "",
    repo_url: Optional[str] = None,
) -> list:
    """The work repo's taskdef tiers, read off this daemon's mirror (T73).

    The container searches the project's own tiers and then the work repo's
    global one before anything else
    (:func:`lmer_cli.container.taskdefs.work_repo_taskdef_dirs`), and the mirror
    (spec D24) is a full checkout of that same repo — so the tiers the operator
    keeps their own taskdefs in were never invisible from the host, only unwired.
    Returned in the container's order, existing directories only, so the search
    below reads as the precedence it implements. That order is now over two tree
    shapes (issue #353): the registered project dir (:func:`_plexus_project_dir`)
    and the ``{host}/{project}`` host bucket (:func:`_mirror_project_dir`),
    each probed for ``_taskdef/`` and then the grandfathered ``taskdef/``, and
    the mirror root itself last for the global tier.

    The project tier needs a project, which is why *target* and *repo_url* are
    here: they go through the same pair the spawn itself would
    (:func:`_repo_urls`, :func:`derive_run_identity`), so the tier listed is the
    tier *that* spawn will search. Given neither, that pair falls back to the
    daemon's own ``$LMER_REPO_URL`` — which is also what a spawn naming no
    repository uses, so the default answer stays truthful for the default spawn.

    **The mirror is read exactly as it stands.** No pull, not even a throttled
    one: the fleet poll keeps it current, and a form's select is no reason to put
    a ``git fetch`` on a request path (the same call ``GET /api/runs/files``
    makes, T66). A tier that has not been pulled yet is a completion missing for
    one interval; the pencil override is what makes that affordable.

    ``[]`` for a host with no mirror configured or cloned, and for a mirror that
    cannot be read — both degrade the menu to exactly what it listed before this
    existed, rather than costing it the tiers that *are* readable.
    """
    if config is None:
        return []
    try:
        mirror = config.mirror_path
        if not mirror.is_dir():
            return []

        request = SpawnRequest(
            taskdef="", target=target or "", repo_url=repo_url or None
        )
        # The slug is discarded: a taskdef tier is a property of the repository,
        # not of the run. This call is here for the host/project pair only. The
        # identity URL is kept because in schema form the project dir is resolved
        # by registry lookup of that same URL, not by a path built from the pair.
        #
        # The config is passed for the same reason the spawn passes it: a launch
        # URL that is a project's secondary remote derives the project's PRIMARY
        # identity (D8), so the host bucket probed below is the one that project's
        # pre-migration work sits in rather than a bucket named after a mirror.
        identity_url = _repo_urls(request)[1]
        host, project, _slug = derive_run_identity(request, identity_url, config)

        dirs = []
        roots = _mirror_project_dirs(
            mirror, host or "", project or "", identity_url
        ) + [mirror]
        for root in roots:
            dirs.extend(root / name for name in _WORK_TASKDEF_DIRNAMES)
        return [path for path in dirs if path.is_dir()]
    # Deliberately everything, and scoped tighter than the caller's catch: a
    # mirror that is a broken symlink, or a repo URL nothing can be parsed out
    # of, must cost the menu the work repo's tiers and nothing else.
    except Exception as exc:
        logger.warning("platform_work_repo_taskdefs_unreadable error=%r", exc)
        return []


def _taskdef_search_paths(
    config: Optional[PlatformConfig],
    *,
    target: str = "",
    repo_url: Optional[str] = None,
) -> list:
    """Every directory the menu enumerates, in the container's precedence order.

    Work-repo project, work-repo global, ``$LMER_TASKDEF_PATHS``, built-ins —
    :func:`lmer_cli.container.taskdefs.taskdef_search_dirs`' order, because that
    is the search a spawned session actually performs. Only ids come back out of
    it, so the order is not what decides the answer; it is what keeps this
    readable as the same search rather than a set of places that happen to be
    looked at.
    """
    return _work_repo_taskdef_dirs(config, target=target, repo_url=repo_url) + (
        _get_taskdef_paths(_builtin_taskdef_root())
    )


def _discovered_taskdefs(
    config: Optional[PlatformConfig] = None,
    *,
    target: str = "",
    repo_url: Optional[str] = None,
) -> list:
    """Taskdef ids this host can enumerate, sorted and deduplicated. Never raises.

    **Advisory**, and that word carries the whole design. Only ``chat`` lives in
    the code repo; ``LMER_TASKDEF_PATHS`` adds arbitrary directories; the work
    repo's own tiers are read off a mirror that is allowed to be stale, absent,
    or missing the project this spawn names. ``lmer`` treats its own copy of this
    list the same way — an unrecognised task is a warning and the session starts
    anyway, because the container is the one that can settle it. So this is a set
    of suggestions, never a vocabulary, and a caller that turns it into the only
    permitted values has made the host's partial knowledge into a rule the host
    cannot support.

    One entry per id. An id present in two tiers is one taskdef the session will
    resolve once, by the precedence :func:`_taskdef_search_paths` records, and
    naming it twice in a menu would only invite the operator to wonder which one
    they picked.

    Failure is an empty list rather than an exception because of what the one
    caller does with it: it offers these beside a field the operator can always
    type into. An empty list costs a completion; a raised exception costs the
    form — and an operator who knows the taskdef's name would then have no way
    to spawn at all.
    """
    try:
        # The assistant's taskdef is excluded, in every tier: it is spawned by the
        # daemon as kind='assistant' (with no repo checkout, refusing to write
        # code), so offering it on the *run* form invites a worker session that
        # cannot work — and a work repo is free to carry its own copy. The pencil
        # override still accepts it — advisory, not vocabulary.
        return sorted(
            task
            for task in _discover_all_tasks(
                _taskdef_search_paths(config, target=target, repo_url=repo_url)
            )
            if task != assistant.TASKDEF
        )
    # Deliberately everything: the value of this list is a convenience and the
    # cost of it raising is the spawn form. Discovery walks the filesystem
    # through helpers that answer to $LMER_TASKDEF_PATHS, so the failure modes
    # are the host's, not this module's.
    except Exception as exc:
        logger.warning("platform_taskdef_discovery_failed error=%r", exc)
        return []


def _discovered_presets() -> list:
    """Preset **names** the host has configured, sorted. Never raises.

    Names only, and that is not a summary — it is the entire safe projection. A
    preset body carries ``env`` (``LMER_*`` values, and operators do put tokens
    there), a ``checkout`` path and a ``service`` container name; the presets
    file is deliberately host-side and does not cross into a container
    (:mod:`lmer_cli.presets`). Only the name is ever selected by, so only the
    name goes out.

    :func:`lmer_cli.presets.load_presets` already degrades to ``{}`` on a
    missing, unreadable or malformed file, so this wrapper is for the cases it
    does not own — an unreadable directory, a surprising ``LMER_PRESETS_FILE``.
    Same reasoning as :func:`_discovered_taskdefs`: an empty menu, never a dead
    form.
    """
    try:
        return sorted(load_presets())
    except Exception as exc:
        logger.warning("platform_preset_discovery_failed error=%r", exc)
        return []


#: Per-request timeout for one provider probe from the spawn form.
_MODEL_DISCOVERY_TIMEOUT = 2.0
#: Wall-clock bound on the whole provider sweep: providers are probed in
#: parallel, and one still pending at the deadline costs only its own row.
_MODEL_DISCOVERY_DEADLINE = 3.0
#: How long a sweep's answer is reused. A spawn form loads it on every open
#: and ``lmer-ctl spawn-options`` on every call; the list changes only when a
#: provider swaps models, so a minute-old answer is a fine suggestion.
_MODEL_DISCOVERY_TTL = 60.0
#: ``fingerprint -> (monotonic time, answer)``; the fingerprint is the provider
#: config and which keys are present, so editing the file invalidates it.
_model_discovery_cache: dict = {}


def _discovered_models() -> dict:
    """Models each configured pi provider currently advertises, by provider.

    Never raises, and never blocks a spawn form on a provider: a missing key,
    an unreachable endpoint or a malformed provider entry costs that provider's
    row, not the answer. Reads the same host-side provider registry the pi
    runner uses (issue #490) so the orchestrator can pick a model that exists.

    Bounded: providers are probed in parallel with a short
    timeout under one :data:`_MODEL_DISCOVERY_DEADLINE`, and the answer is
    cached for :data:`_MODEL_DISCOVERY_TTL`, so an unreachable provider adds at
    most the deadline to the first call in a window and nothing to the rest.
    """
    try:
        providers = pi_providers.load_providers()
    except Exception as exc:  # noqa: BLE001 - a menu is never worth a 500
        logger.warning("platform_model_discovery_failed error=%r", exc)
        return {}
    if not providers:
        return {}

    keys: dict = {}
    for name, provider in providers.items():
        if provider.key_env:
            key = (os.environ.get(provider.key_env) or "").strip() or None
            if key is None:
                continue
            keys[name] = key
        else:
            keys[name] = None
    fingerprint = repr((
        sorted((name, repr(provider)) for name, provider in providers.items()),
        sorted(keys),
    ))
    cached = _model_discovery_cache.get(fingerprint)
    if cached is not None and time.monotonic() - cached[0] < _MODEL_DISCOVERY_TTL:
        return dict(cached[1])

    def probe(name: str) -> list:
        return pi_providers.discover_models(
            providers[name], keys[name],
            timeout=_MODEL_DISCOVERY_TIMEOUT, context_windows=False,
        )

    discovered: dict = {}
    pool = concurrent.futures.ThreadPoolExecutor(
        max_workers=len(keys) or 1, thread_name_prefix="model-discovery"
    )
    try:
        futures = {pool.submit(probe, name): name for name in keys}
        done, pending = concurrent.futures.wait(
            futures, timeout=_MODEL_DISCOVERY_DEADLINE
        )
        for future in pending:
            logger.warning(
                "platform_model_discovery_provider_failed provider=%s "
                "error='no answer within %.1fs'",
                futures[future], _MODEL_DISCOVERY_DEADLINE,
            )
        for future in done:
            name = futures[future]
            try:
                models = future.result()
            except Exception as exc:  # noqa: BLE001 - one dead provider is not fatal
                logger.warning(
                    "platform_model_discovery_provider_failed provider=%s error=%r",
                    name, exc,
                )
                continue
            ids = [m.get("id") for m in models if isinstance(m, dict) and m.get("id")]
            if ids:
                discovered[name] = ids
    finally:
        # Do not wait for a stalled probe: it ends on its own timeout.
        pool.shutdown(wait=False, cancel_futures=True)
    _model_discovery_cache.clear()
    _model_discovery_cache[fingerprint] = (time.monotonic(), dict(discovered))
    return discovered


def discover_spawn_options(
    config: Optional[PlatformConfig] = None,
    *,
    target: str = "",
    repo_url: Optional[str] = None,
) -> dict:
    """What this host can offer a spawn form, and how far to trust it.

    ``advisory`` is a field rather than a line in the docs because it is the
    contract the UI has to honour: both lists are things the daemon *happens to
    be able to see*, so the fields they back stay free text (a combobox, not a
    select). A host with no taskdef search path at all answers with two empty
    lists, and the form is exactly as usable as it was before this route
    existed — which is the property that makes an empty answer safe to return
    instead of an error.

    *target* and *repo_url* are the spawn the caller is about to make, not a
    filter: they decide which work-repo project tier the taskdef list can include
    (:func:`_work_repo_taskdef_dirs`), so the menu describes what *that* spawn
    will be able to resolve. A caller that supplies neither gets the daemon's own
    repository, which is the repository that spawn would have used. *config* is
    optional for the same reason it is the mirror's only route in: without one
    there is no mirror to read, and the answer is the pre-T73 one.

    ``repo_url`` in the reply is the odd one out: not a suggestion but the value
    the spawn path would *actually* use for a request that names no repository
    (:func:`lmer_platform.config.configured_repo_url`, credentials already
    stripped), so the form can prefill the field with its own effective default
    instead of showing an empty box that behaves as if something were in it.
    ``None`` when the daemon was started without one, which is the case where
    leaving the field blank costs the run its identity.
    """
    return {
        "taskdefs": _discovered_taskdefs(config, target=target, repo_url=repo_url),
        "presets": _discovered_presets(),
        "models": _discovered_models(),
        "repo_url": configured_repo_url(),
        "advisory": True,
        "note": (
            "suggestions, not a vocabulary: the work repo's taskdefs are read "
            "from this host's mirror, which may be stale or hold no tier for "
            "the project this spawn names, so any name may be typed. Presets "
            "are names only — their env, checkout and service stay on the host. "
            "Models are what each configured pi provider currently advertises."
        ),
    }


# --- editing service slots (issue #256) --------------------------------------

#: What a slot write may name, taken from the file's own vocabulary rather than
#: copied from it: :mod:`lmer_platform.slots` is built to tolerate a key a newer
#: build wrote, so a hand copy here would silently start refusing what the
#: loader accepts.
SLOT_BODY_KEYS = tuple(sorted(_KNOWN_KEYS))

#: The subset an *edit* may change. The name is not among them: it is what a
#: running session recorded and what the row is addressed by, so moving it is
#: remove-then-declare rather than an edit.
SLOT_EDIT_KEYS = tuple(key for key in SLOT_BODY_KEYS if key != "name")


class SlotWriteRefused(Exception):
    """A slot write that must not happen, and the answer the route gives.

    Carried rather than raised as an ``HTTPException`` because these checks run
    inside :func:`lmer_platform.config.mutate_stored`'s callback — under the
    write lock, where FastAPI is not in scope — and because the refusals are the
    feature: each one is a sentence an operator reads on the form.
    """

    def __init__(self, status: int, message: str, *, code: Optional[str] = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code


def _unreadable_config_reason(problem: str) -> str:
    """What every slot route says when ``config.json`` cannot be read.

    One sentence for the write and for the preview, because the editor shows
    both in the same box: a form that answered "this host declares no such
    slot" to a preview and "nothing was written" to the save would be two
    accounts of one file nobody could read. The same rule
    :func:`lmer_platform.slots._unknown_preset_reason` exists for.
    """
    return f"{problem}; nothing was changed — resolve the file on the host first"


def _slot_entries(stored: Optional[dict] = None) -> list:
    """The raw ``slots`` entries, from *stored* or from the file as it is now.

    Reading from the file **refuses** rather than answering ``()`` when the file
    exists and cannot be read: every caller here is deciding something on the
    operator's behalf, and an empty list would let a preview report "this host
    declares no service slot" about a file nothing could read — the claim
    ``slots_problem`` exists to stop the fleet view making. The swallowing form
    is :func:`lmer_platform.config.stored_slots`, for the spawn gate, which has
    nowhere to report to.
    """
    if stored is None:
        entries, problem = stored_slots_or_problem()
        if problem:
            raise SlotWriteRefused(
                409, _unreadable_config_reason(problem), code="config_unreadable",
            )
        return list(entries)
    return list(_slots_value(stored.get("slots")))


def _entry_name(entry: object) -> Optional[str]:
    """A raw entry's name as :func:`lmer_platform.slots.parse_slots` reads it."""
    if not isinstance(entry, dict):
        return None
    name = entry.get("name")
    return name.strip() if isinstance(name, str) else None


def _slot_at(entries: list, name: str) -> tuple:
    """``(index, definition)`` for the entry *name* resolves to, or ``(None, None)``.

    Through :func:`lmer_platform.slots.parse_slots`, so the etag an ``If-Match``
    is compared against is the one the row published — same parser, same digest.

    Index and definition come out of the *same* answer, and that is the point:
    ``parse_slots`` skips a malformed entry, so a file carrying
    ``[{"name": "x"}, {"name": "x", "preset": "p"}]`` has a first entry with the
    name and a second one the daemon actually reads under it. An edit that
    landed on the first would change something nothing reads and leave the live
    definition untouched.

    The index matters because the one-service-one-slot rule is decided in
    declaration order, so an edit puts the entry back where it was.
    """
    for definition in parse_slots(entries):
        if definition.name != name:
            continue
        for index, entry in enumerate(entries):
            if entry == definition.entry:
                return index, definition
        # Unreachable: the definition was built from one of these entries.
        raise SlotWriteRefused(
            500, f"service slot {name!r} could not be located in the file",
        )
    return None, None


def _slot_text(body: dict, key: str) -> Optional[str]:
    """One text field out of a request body, or ``None`` when it is cleared.

    A browser sends an emptied field as ``""``; that is a request to clear it,
    the same reading ``POST /api/assistant/config`` gives.
    """
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise SlotWriteRefused(400, f"{key} must be text, not {type(value).__name__}")
    return value.strip() or None


#: Slot names the ``PUT``/``DELETE`` routes cannot address, because they carry
#: the name as one path segment. Measured against the real routes rather than
#: reasoned about: a percent-encoded ``/`` is resolved before routing and never
#: matches (404), and the client's URL parser collapses ``.``/``..`` before routing.
#: Everything else round-trips — spaces, ``?``, ``#``, ``%``, ``:`` and
#: non-ASCII all resolve, so none of them is refused.
_UNADDRESSABLE_NAMES = frozenset({".", ".."})


def _addressable(name: str) -> str:
    """*name*, if the edit and remove routes will be able to find it again.

    Checked where a name is *created* rather than at load: a slot declared with
    a ``/`` in it renders a row whose pencil 404s on its own preview, so the
    editor would create something only a text editor can then change — the one
    operation this feature exists to remove. A name already in a file keeps
    working for spawning; it stays file-only work, like a malformed entry.
    """
    if "/" in name or name in _UNADDRESSABLE_NAMES:
        raise SlotWriteRefused(
            400,
            f"slot name {name!r} cannot be addressed by the edit and remove "
            "routes, which carry the name in the URL path — use a name without "
            "'/' that is not '.' or '..'",
            code="unaddressable_name",
        )
    return name


def _checked_preset(name: str) -> str:
    """*name*, if this host has a preset called that.

    The issue's rule, and the reason it is a refusal rather than a warning: a
    slot's preset is what puts the session into service mode, so a name nothing
    resolves declares a slot that can never be used. When *nothing* loads, the
    refusal is :func:`lmer_platform.slots._no_presets_reason`'s sentence — the
    same words the row uses — because "no such preset" would send the operator
    to fix a file that is fine.
    """
    presets = load_presets()
    if name in presets:
        return name
    if not presets:
        raise SlotWriteRefused(400, _no_presets_reason(name), code="no_presets")
    # The row's own sentence, not a second spelling of it: this refusal and a
    # `misconfigured` row for the same fault can be in one viewport at once (the
    # presets file is hot). The list of what the host *does* have is already in
    # the editor's select, so it is not repeated here.
    raise SlotWriteRefused(
        400, _unknown_preset_reason(name), code="unknown_preset",
    )


def _slot_row(config: PlatformConfig, entries: list, name: str) -> dict:
    """The row *name* would have if ``config.json`` held *entries*.

    The whole point of the editor's preview, and the reason it resolves a
    candidate list through :func:`lmer_platform.slots.slot_rows` rather than
    checking anything itself: the sentence the form shows is then the sentence
    the row shows, by construction, and the rules it reports — unknown preset, a
    preset that sets no service, a service another slot already bound — have
    exactly one implementation.
    """
    rows = slot_rows(replace(config, slots=tuple(entries)))
    for row in rows:
        if row.definition.name == name:
            return row.to_dict()
    # Only reachable if ``parse_slots`` dropped the entry this route just built,
    # which would mean the shape rules and these checks disagree.
    raise SlotWriteRefused(
        400, f"slot {name!r} is not a usable slot entry", code="unusable_entry",
    )


def _refuse_if_occupied(config: PlatformConfig, name: str, what: str) -> None:
    """Refuse *what* while a live session holds slot *name* (409).

    Measured from the running sessions, and therefore deliberately **outside**
    the config write lock: that lock protects the file, and whether an agent is
    running against the dev service right now is not a fact about the file. The
    read-then-act window this leaves is the one every slot decision has
    (:func:`lmer_platform.spawn._claim_slot` states it), and the cost of losing
    the race here is a row that says what happened, not a corrupted write.

    Only holders of this slot's own *name* count. A session holding the same
    service under a **different** slot is not something editing this one can
    disturb — that row already says so, and refusing here would make a slot
    unfixable for the reason it needs fixing.
    """
    status = slot_status(with_stored_slots(config), name)
    if status is None or not status.occupants:
        return
    who = ", ".join(
        str(held.get("session_id")) for held in status.occupants
    )
    raise SlotWriteRefused(
        409,
        f"service slot {name!r} is held by {who} — {what} under a running "
        "session changes what that session is bound to; pass confirm=true to "
        "do it anyway",
        code="slot_occupied",
    )


def _matched_etag(entries: list, name: str, etag: Optional[str]):
    """The definition *etag* was taken from, or a refusal saying why not.

    The concurrency check, and it is a **measurement** rather than a hope: the
    entry is re-parsed from the file as it is at write time and its digest
    recomputed, so an edit made in an editor between the form's read and its
    submit is detected instead of overwritten.
    """
    _index, definition = _slot_at(entries, name)
    if definition is None:
        raise SlotWriteRefused(
            404, f"this host declares no service slot called {name!r}",
            code="no_such_slot",
        )
    if not etag:
        raise SlotWriteRefused(
            428,
            "send the slot's etag as If-Match — it is on the row, and it is "
            "what keeps this edit from overwriting one made in the file",
            code="etag_required",
        )
    if etag.strip('"') != definition.etag:
        raise SlotWriteRefused(
            412,
            f"service slot {name!r} changed since it was read — reload the "
            "fleet view and make the edit again",
            code="slot_changed",
        )
    return definition


def _index_file():
    """The built SPA entry point, or ``None`` when the UI has not been built."""
    dist = dist_dir()
    if dist is None:
        return None
    index = dist / "index.html"
    return index if index.is_file() else None


def _safe_asset(asset_path: str):
    """Resolve a request under ``/assets/`` to a real file inside the bundle.

    Resolves and then re-checks containment, so ``..`` segments and symlinks alike
    cannot reach outside ``dist/assets`` — the daemon is reachable from a phone on
    a LAN, and path traversal in a static handler is the classic way that becomes
    "reachable from a phone on a LAN, reading /etc".
    """
    dist = dist_dir()
    if dist is None:
        return None
    assets_root = (dist / "assets").resolve()
    try:
        candidate = (assets_root / asset_path).resolve()
    # RuntimeError, not just OSError: on 3.12 a symlink loop makes resolve() raise
    # RuntimeError, so catching only OSError turned a traversal attempt into a 500
    # instead of the 404 it is. Found by a mutation test on the identical pattern
    # in transcripts.py.
    except (OSError, RuntimeError):
        return None
    if not str(candidate).startswith(str(assets_root) + os.sep):
        return None
    return candidate if candidate.is_file() else None


def _unbuilt_message() -> str:
    """What to show instead of the UI when the bundle is absent.

    A plain, specific instruction rather than a 404 or a stack trace: the most
    likely visitor is an operator who just started the daemon and has not run the
    build step yet, and the answer is one command.
    """
    return (
        "lmer platform — the control UI has not been built yet.\n\n"
        "  build it:  lmer platform setup-ui\n"
        "             (fetches a pinned Node into the platform state dir;\n"
        "              nothing is installed system-wide)\n\n"
        "The JSON API is available meanwhile:\n"
        "  GET /api            route list\n"
        "  GET /api/state      fleet view\n"
        "  GET /api/health     liveness\n"
    )


@dataclass(frozen=True)
class Caller:
    """Who authenticated a request (issue #244).

    What ``require_secret`` returns, for the handlers that care; most do not.

    **Not** an authorisation boundary: both credentials open every route (see
    :func:`lmer_platform.assistant._assistant_environment`). This says who called
    so the platform can answer "has the assistant looked at this run", and it
    must not grow into "may this caller do that".
    """

    kind: str
    #: For a connector credential (issue #407): which connector, and the one
    #: channel it may post as. Identification still, not authorization — the
    #: channel is what the bus stamps on the record, so a source tag cannot be
    #: forged by naming another channel in the body.
    name: Optional[str] = None
    channel: Optional[str] = None
    session_id: Optional[str] = None
    #: ``X-Lmer-Principal`` on an operator-credential call: someone else, such as
    #: a Matrix sender the bridge acts for, is acting with the shared secret (#753).
    principal: Optional[str] = None

    @property
    def is_assistant(self) -> bool:
        return self.kind == CALLER_ASSISTANT

    @property
    def source_channel(self) -> str:
        """The bus channel this caller's posts are stamped with."""
        if self.kind == CALLER_ASSISTANT:
            return "uber-lmer"
        if self.kind == CALLER_CONNECTOR and self.channel:
            return self.channel
        return "platform"


#: What ``POST …/input``'s steering form answers once it rides the bus.
_SUBMIT_VIA_BUS_NOTE = (
    "Delivered as a message on the session's bus (POST …/comms is the current "
    "route; this form is deprecated and goes away next release). Enter was sent "
    "after the tagged text; whether the TUI registered it is not observable here."
)


def _author_of(caller: "Caller", requested: object) -> Optional[str]:
    """The author a post is stamped with.

    The assistant has none (its tag is ``uber lmer``); anyone else may name the
    human behind the call — an operator identity, a Slack display name — and an
    operator who names nothing is ``operator``.
    """
    if caller.kind == CALLER_ASSISTANT:
        return None
    if isinstance(requested, str) and requested.strip():
        return requested.strip()[:200]
    return "operator" if caller.kind == CALLER_OPERATOR else None


def _stamp_fields(caller: "Caller", session_id: str, kind: str, declared: tuple = ()) -> dict:
    """What the daemon sends the bus to stamp the assistant's message or answer
    (#594, scopes since #603): from the credential, the settings and the scopes
    the caller declared, never from the body's text or meta.

    ``grant`` and ``scope`` are for an image that knows scopes; ``authority`` is
    the #594 level the grant covers, for one that does not. A message that
    declares nothing is ``none`` to both. A close carries the grant alone: the
    bus lets it through only where the assistant could have answered.
    """
    if not caller.is_assistant or kind not in (comms.KIND_MESSAGE, comms.KIND_ANSWER, bus_comms.KIND_CLOSE):
        return {}
    grant = authority.for_session(session_id)
    if kind == bus_comms.KIND_CLOSE:
        return {"grant": grant}
    informational = kind == comms.KIND_MESSAGE and not declared
    return {
        "grant": grant,
        "scope": declared if kind == comms.KIND_MESSAGE else None,
        "authority": bus_comms.AUTHORITY_NONE if informational else supervisor_scopes.legacy_level(grant),
    }


def _caller_meta(meta: object, kind: str) -> Optional[dict]:
    """A caller's ``meta`` without the keys only the platform sets (#594).

    The bus drops them too, but a supervisor older than the stamp would keep
    them, and the daemon owns the stamp whatever image is on the other end.
    """
    if not isinstance(meta, dict):
        return None
    kept = {key: value for key, value in meta.items()
            if key not in (bus_comms.META_AUTHORITY, META_CREDENTIAL, bus_comms.META_QUESTION_SCOPE,
                           bus_comms.META_PERSON, bus_comms.META_PERSON_AUTHORITY,
                           bus_comms.META_SEND_NOW)}
    if kind != bus_comms.KIND_QUESTION:
        kept.pop(bus_comms.META_OPERATOR_ONLY, None)
    return kept


def _credential_meta(caller: "Caller", meta: Optional[dict] = None) -> Optional[dict]:
    """*meta* stamped with the kind of credential behind the post (#604).

    The person registry reads it: only the operator credential's own post is
    the web chat, and a connector's author is its caller's text, never a
    verified identity (:func:`lmer_platform.people._identity`).
    """
    if caller.kind not in (CALLER_OPERATOR, CALLER_CONNECTOR):
        return meta
    stamp = CREDENTIAL_OPERATOR if caller.kind == CALLER_OPERATOR else CREDENTIAL_CONNECTOR
    return {**(meta or {}), META_CREDENTIAL: stamp}


def _caller_stamp(
    caller: "Caller", session_id: str, kind: str, *,
    author: object = None, meta: object = None, declared: tuple = (),
) -> dict:
    """Who a comms post is from, as ``hub.post`` keywords: the one place the
    chat's ``POST …/comms`` and a broadcast both build it, so they cannot drift."""
    return {
        "channel": caller.source_channel,
        "author": _author_of(caller, author),
        "meta": _credential_meta(caller, _caller_meta(meta, kind)),
        **_stamp_fields(caller, session_id, kind, declared),
    }


def _thread_label(caller: "Caller", config: PlatformConfig) -> str:
    """Who a thread is told wrote a post the platform made: from the credential,
    never from the body — the rule the bus already applies to ``source.channel``."""
    if caller.is_assistant:
        return session_threads.assistant_label(
            project_scope.current() if projects.enabled() else None,
            name=config.assistant_name,
        )
    if caller.kind == CALLER_CONNECTOR and caller.channel:
        return caller.channel
    return CALLER_OPERATOR


def _note_check(
    caller: "Caller",
    *,
    session_id: Optional[str] = None,
    run: Optional[tuple] = None,
) -> None:
    """Record that the assistant looked at a run (issue #244).

    Called at the *end* of a handler, after the work succeeded: a refusal is not
    a look at anything.

    The run comes from :func:`lmer_platform.runs.run_for_session` rather than a
    registry read, because these routes keep serving a session that has nothing
    left but a PTY log and a clean exit removes the entry. Reading the entry
    alone stamped nothing for exactly the shape #244 was filed about.

    Two guards, both the feature rather than caution: only the assistant's
    credential counts (a browser tab left open would otherwise suppress the
    reminders for the run on screen), and only routes naming **one** run stamp
    (``GET /api/state`` would mark the whole fleet checked at once).

    *run* is ``(host, project, key segment)``. A slug that reaches a bound
    entry through its alias (:mod:`lmer_platform.run_transition`) stamps the
    entry's own key, for the reason :func:`lmer_platform.runs.note_session`
    gives: stamping the slug would re-create the mark the transition moved.
    """
    if not caller.is_assistant:
        return
    identity = run or (run_for_session(session_id) if session_id else None)
    if not identity:
        return
    try:
        tracked = get_tracked(*identity)
    except RunIndexError:
        tracked = None
    if tracked is not None:
        identity = key_parts(tracked.to_dict())
    checkin.record_check(*identity)


def _note_check_started(caller: "Caller", result, body: dict) -> None:
    """:func:`_note_check` for a verb whose session is already running.

    The run is the one the verb validated and acted on — the result's
    ``host``/``project``/``slug``/``uid`` — never the raw body, whose uid the
    request may have stripped of padding; a result that carries none of them
    falls back to a lenient read of the body. And nothing here may raise: the
    container has started, so a 500 now would send the operator to answer or
    resume again for a session that exists. A key that will not compose costs
    one superfluous reminder, which is logged.
    """
    try:
        fields = {
            name: getattr(result, name, None)
            for name in ("host", "project", "slug", "uid")
        }
        parts = (
            key_parts(fields) if fields["host"] and fields["project"]
            else key_parts_lenient(body)
        )
        if parts is not None:
            _note_check(caller, run=parts)
    except Exception as exc:
        logger.warning(
            "platform_checkin_skipped error=%s — the session is already "
            "running; only the record of the look is missing", exc,
        )


# --- time tracking (issue #604): who a time call is for --------------------------

class TimeRefusal(Exception):
    """A time route's refusal: the reply is ``{"detail": {"code", "message", ...}}``."""

    def __init__(self, status: int, code: str, message: str, **extra) -> None:
        super().__init__(message)
        self.status = status
        self.detail = {"code": code, "message": message, **extra}


#: How :func:`time_actor` found the person, as ``acting.via`` says.
TIME_VIA_DEFAULT_PERSON = "default_person"
TIME_VIA_RECORD = "record"
TIME_VIA_REQUEST = "request"
TIME_VIA_SESSION = "session"

_HUMAN_KINDS = (bus_comms.KIND_MESSAGE, bus_comms.KIND_ANSWER)
_JOURNAL_PAGE = 2000


def _session_events(hub: "comms.CommsHub", session_id: str):
    """Every journaled record of *session_id*, oldest first."""
    cursor = 0
    while True:
        events, cursor = hub.feed(cursor, session=session_id, limit=_JOURNAL_PAGE)
        if not events:
            return
        yield from events


def not_tracked(registry: Registry, key: str) -> TimeRefusal:
    """The refusal for a listed person the operator keeps out of time tracking (#777)."""
    person = registry.untracked_person(key)
    return TimeRefusal(403, "time_not_tracked",
                       f"The operator has turned time tracking off for {person.name if person else key} "
                       "on this platform.", person=key)


def _record_person(registry: Registry, message: dict) -> str:
    """The person *message* speaks for, or the refusal saying why it speaks for nobody."""
    record = message.get("id")
    if message.get("kind") not in _HUMAN_KINDS:
        raise TimeRefusal(422, "time_record_not_human",
                          f"record {record} is a {message.get('kind')}, not a human's message or answer.")
    person = registry.person_for(message)
    if person is not None:
        return person
    untracked = registry.untracked_for(message)
    if untracked is not None:
        raise not_tracked(registry, untracked)
    identity = registry.unmapped(message)
    if identity is not None:
        raise TimeRefusal(403, "time_identity_unmapped",
                          f"record {record} is from {identity}, who is not a listed person; "
                          "an unmapped identity cannot start or stop time.")
    raise TimeRefusal(422, "time_record_not_human",
                      f"record {record} names no human the person registry could map.")


def _handling(request_id: str, session_id: str) -> bool:
    """Whether *session_id* is handling *request_id* now: delivered to it and not yet answered.

    The credential's context row outlives the reply until the next take-pending,
    and :func:`lmer_platform.project_requests.active` names a queued request
    nobody has taken; neither says who is asking now.
    """
    row = project_requests.get(request_id)
    return row is not None and row["state"] == "delivered" and row["generation"] == session_id


def time_actor(caller: "Caller", registry: Registry, *, hub: "comms.CommsHub",
               record: Optional[str] = None, request_id: Optional[str] = None) -> dict:
    """Who a time call acts for: ``{"person", "name", "via", "record", "request_id"}`` (D9).

    Taken only from the credential and the records the platform itself holds,
    never from a name in the request:

    - the operator credential acts for ``default_person``;
    - an assistant credential acts for the author of *record*, which must be
      a human message or answer journaled on the assistant's own session; with
      no *record*, for the sender of the conversation request it is handling
      (*request_id*, when that request is delivered to this session and not
      yet answered); otherwise for the author of the latest human message or
      answer on its session;
    - a connector credential acts for nobody.

    An author the registry does not map is refused, not passed over for an
    earlier one: the latest human is who asked. So is a listed person the
    operator keeps out of time tracking (``time_not_tracked``, #777). Raises
    :class:`TimeRefusal`.
    """
    acting = {"person": None, "name": None, "via": None, "record": None, "request_id": None}
    if caller.kind == CALLER_OPERATOR:
        if record is not None:
            raise TimeRefusal(400, "time_record_not_operator",
                              "record names who asked on an assistant's session; the operator "
                              "credential always acts for default_person.")
        if not registry.default_person and registry.untracked_default:
            raise TimeRefusal(409, "time_no_default_person",
                              f"default_person {registry.untracked_default!r} is not tracked, so the "
                              "operator credential acts for nobody. Turn time tracking on for them in "
                              "Platform settings → People and access, or name another default_person.")
        if not registry.default_person:
            raise TimeRefusal(409, "time_no_default_person",
                              "No default_person is set in the platform config, so the operator "
                              "credential acts for nobody. Set default_person to a listed person.")
        acting.update(person=registry.default_person, via=TIME_VIA_DEFAULT_PERSON)
    elif caller.kind != CALLER_ASSISTANT:
        raise TimeRefusal(403, "time_caller_refused",
                          f"A {caller.kind} credential acts for no person and cannot track time.")
    elif not caller.session_id:
        raise TimeRefusal(403, "time_no_session",
                          "This assistant credential names no session, so no record says who asked.")
    elif record is not None:
        message = next((event.message for event in _session_events(hub, caller.session_id)
                        if event.message.get("id") == record), None)
        if message is None:
            raise TimeRefusal(403, "time_record_foreign",
                              f"record {record} is not on this assistant's session.")
        acting.update(person=_record_person(registry, message), via=TIME_VIA_RECORD, record=record)
    elif request_id and _handling(request_id, caller.session_id):
        row = project_requests.get(request_id)
        person = registry.person_for_sender(row["transport"], row["sender"])
        untracked = registry.untracked_sender(row["transport"], row["sender"])
        if untracked is not None:
            raise not_tracked(registry, untracked)
        if person is None:
            raise TimeRefusal(403, "time_identity_unmapped",
                              f"The conversation request's sender {row['transport']}:{row['sender']} "
                              "is not a listed person; an unmapped identity cannot start or stop time.")
        acting.update(person=person, via=TIME_VIA_REQUEST, request_id=request_id)
    else:
        latest = None
        for event in _session_events(hub, caller.session_id):
            message = event.message
            if message.get("kind") in _HUMAN_KINDS and (
                    registry.person_for(message) or registry.untracked_for(message)
                    or registry.unmapped(message)):
                latest = message
        if latest is None:
            raise TimeRefusal(422, "time_no_record",
                              "No human message on this assistant's session says who asked; "
                              "pass the record that carried the request.")
        acting.update(person=_record_person(registry, latest), via=TIME_VIA_SESSION,
                      record=latest.get("id"))
    known = registry.person(acting["person"])
    acting["name"] = known.name if known else acting["person"]
    return acting


def time_key_suggestions(registry, repositories, workspace_id: str, keys: dict) -> list:
    """``[{"key", "matched", "taken"}]``: registry short names a project could take as its key.

    Suggestions only (issue #648): nothing here stores or changes a key, and a
    fresh key is still derived from the name. ``matched`` marks the names the
    project's *repositories* resolve to, listed first in repository order;
    ``taken`` marks a name that is already another project's key (*keys* is
    :func:`lmer_platform.projects.time_keys`, the set an update is refused
    against). A short name that cannot be a project key is left out.
    """
    if registry is None:
        return []
    matched = []
    for url in repositories or ():
        try:
            found = registry.lookup(url)
        except ValueError:
            continue
        if found is not None and found.name not in matched:
            matched.append(found.name)
    taken = {key for other, key in keys.items() if other != workspace_id}
    names = matched + [name for name in registry if name not in matched]
    return [{"key": name, "matched": name in matched, "taken": name in taken}
            for name in names if projects.valid_project_key(name)]


def _home_time_status(status: dict, home: str) -> dict:
    """:meth:`Tracker.status` as an assistant on *home* sees it (P14).

    A timer on another project is only ``running_elsewhere``. The writer's
    refusal is dropped: the oldest queued entry may be anyone's, on any project.
    """
    running = status["running"]
    elsewhere = running is not None and running["workspace_id"] != home
    return {
        **status,
        "running": None if elsewhere else running,
        "running_elsewhere": elsewhere,
        "warnings": [] if elsewhere else status["warnings"],
        "prompts": [prompt for prompt in status["prompts"] if prompt["workspace_id"] == home],
        "outbox": {**status["outbox"], "last_error": None},
        "writer_refusal": None,
    }


def _time_handler(handler) -> dict:
    return {
        "name": handler.name, "label": handler.label, "sync": handler.sync,
        "fields": [{"key": item.key, "label": item.label, "required": item.required,
                    "pattern": item.pattern, "hint": item.hint, "link": item.link,
                    "per_issue": item.per_issue}
                   for item in handler.fields],
    }


def _held_warnings(rows: list) -> list:
    """One ``held`` warning per handler and reason, for the header (D17)."""
    groups: dict = {}
    for row in rows:
        reason = (row["sync"] or {}).get("reason") or "no reason given"
        group = groups.setdefault((row["handler"], reason), {
            "kind": "held", "handler": row["handler"],
            "handler_label": row["handler_label"] or row["handler"], "reason": reason, "count": 0,
        })
        group["count"] += 1
    for group in groups.values():
        noun = "entry" if group["count"] == 1 else "entries"
        group["message"] = f"{group['count']} {group['handler_label']} {noun} held: {group['reason']}"
    return list(groups.values())


def _presented_secret(authorization: Optional[str]) -> Optional[str]:
    """Pull the candidate secret out of an ``Authorization`` header."""
    if not authorization:
        return None
    scheme, _, rest = authorization.partition(" ")
    rest = rest.strip()
    scheme = scheme.lower()
    if scheme == "bearer":
        return rest or None
    if scheme == "basic":
        try:
            decoded = base64.b64decode(rest, validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            return None
        username, sep, password = decoded.partition(":")
        if sep and password:
            return password
        return username or None
    return None


def _with_assistant_activity(body: dict) -> dict:
    """*body* with ``activity`` read for the session it names, ``None`` when not running.

    Read on this poll only, and never cached on :class:`assistant.AssistantStatus`:
    that is built on the daemon's tick paths, where a container round trip per
    call would cost every tick a second, and a value carried across calls is how
    a rotated assistant would inherit its predecessor's "Working".
    """
    session_id = body.get("session_id")
    live = body.get("running") is True and isinstance(session_id, str) and session_id
    return {**body, "activity": session_io.session_activity(session_id) if live else None}


def create_app(
    config: PlatformConfig,
    secret: str,
    *,
    state_builder: Optional[Callable[..., dict]] = None,
    ingress: Optional[Ingress] = None,
    harness_auth_manager: Optional[harness_auth.HarnessAuthManager] = None,
):
    """Build the FastAPI app.

    *state_builder* is injectable so tests can exercise routing and auth without
    a work repo or a network.
    """
    # deferred: import cost — fastapi adds ~320 ms; anyio, starlette.requests and GZipMiddleware ~58 ms together
    import anyio
    from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query
    from fastapi.responses import (
        FileResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse,
    )
    from starlette.websockets import WebSocketDisconnect
    from starlette.requests import Request

    # deferred: import cost — project_api -> fastapi adds ~350 ms
    from . import peers, project_api

    if not secret:
        raise ValueError("refusing to serve without a shared secret")

    builder = state_builder or build_state
    # This process's routes are the code it started with, while `/` and `/assets`
    # read the bundle from disk per request: a bundle replaced after this point is
    # UI this process may not have the routes for (#650). Started without a
    # bundle, there is nothing to compare, so it never reads as stale.
    started_ui = bundle_fingerprint()
    # A bundle that could not be read now must not leave the check off for the
    # life of the process: the first reading a poll gets becomes the baseline.
    adopt_ui = started_ui is None and is_built()
    if adopt_ui:
        logger.warning("platform_ui_fingerprint_unavailable dir=%s; the first readable bundle becomes the baseline", dist_dir())
    # Per app, like the ticket store below: a second app in one process (tests)
    # must not report the first one's requests (#561).
    in_flight = load.InFlight()
    monitor = load.LoopMonitor(in_flight)
    flights = state_flight.StateFlights()
    auth_manager = harness_auth_manager or harness_auth.HarnessAuthManager()

    if builder is build_state:
        # Pulled per request by the route, never inside a shared build: the
        # build is handed the status its leader's own pull returned.
        def _pull_for_request():
            return pull(config)

        def _shared_build(status):
            def build():
                load.BUILDS.thread_last()  # a pool thread may hold another route's record
                payload = build_state(config, mirror=status)
                return payload, (load.BUILDS.thread_last() or {}).get("stages")
            return build
    else:
        # An injected builder (tests) is called as it always was, and pulls
        # nothing; a missing head never differs from another missing head.
        def _pull_for_request():
            return None

        def _shared_build(_status):
            return lambda: (builder(config), None)

    async def _host_sweeper():
        """End and announce lapsed host unlocks (#754, spec section 9)."""
        while True:
            await asyncio.sleep(HOST_SWEEP_SECONDS)
            try:
                await asyncio.to_thread(host_unlock.sweep)
            except Exception as exc:  # noqa: BLE001
                logger.warning("host_unlock_sweep_failed error=%s", type(exc).__name__)

    @contextlib.asynccontextmanager
    async def lifespan(app_):
        # The monitor runs on the loop it measures; it needs no pool thread, so
        # it still reports when the pool is full.
        task = asyncio.create_task(monitor.run(), name="platform-loop-monitor")
        sweeper = asyncio.create_task(_host_sweeper(), name="platform-host-sweeper")
        try:
            if ingress:
                async with ingress.lifespan(app_):
                    yield
            else:
                yield
        finally:
            auth_manager.shutdown()
            for running in (task, sweeper):
                running.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await running

    app = FastAPI(title="lmer platform", version=str(SCHEMA_VERSION), lifespan=lifespan)
    app.router.route_class = project_api.WorkspaceRoute

    @app.exception_handler(projects.ProjectError)
    async def project_error(request, exc):
        if isinstance(exc, projects.OperationBusy):
            logger.warning("platform_operation_busy method=%s path=%s retryable=%s",
                           request.method, request.url.path, exc.retryable)
            return JSONResponse(
                status_code=exc.status,
                content={"detail": {"code": exc.code, "message": str(exc), "retryable": exc.retryable}},
                headers={"Retry-After": str(projects.BUSY_RETRY_AFTER_SECONDS)} if exc.retryable else None,
            )
        return JSONResponse(status_code=exc.status, content={"detail": {"code": exc.code, "message": str(exc)}})

    @app.exception_handler(sqlite3.OperationalError)
    async def project_store_busy(request, exc):
        # A writer holding projects.sqlite3 past the busy timeout is contention,
        # not a fault: say so rather than answer an opaque 500. Any other
        # OperationalError stays a 500 with its traceback. Only a failure inside
        # the request binding (require_secret, before the handler ran) is known
        # to have applied nothing; past it, a spawn or a create may have.
        code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
        if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            if not request.url.path.startswith("/api/time/"):
                raise exc
            # The time bar shows detail.message; a bare 500 left it "HTTP 500".
            logger.error("platform_time_store_error path=%s", request.url.path, exc_info=exc)
            return JSONResponse(status_code=500, content={"detail": {
                "code": "time_store_error",
                "message": f"The time-tracking store failed: {exc}"}})
        state = request.state
        unapplied = getattr(state, "binding_entered", False) and not getattr(
            state, "binding_done", False)
        logger.warning("platform_state_busy unapplied=%s error=%s", unapplied, exc)
        reason = f"The project database is busy ({exc})."
        if unapplied:
            detail = _busy_detail(reason, retryable=True, advice=(
                "It happened before the request was handled, so nothing was "
                "applied; retry the request."))
        else:
            detail = _busy_detail(reason, retryable=False, advice=(
                "The request may have partly applied: retry it only if it is "
                "idempotent, otherwise check its effect first."))
        return JSONResponse(
            status_code=503,
            content={"detail": detail},
            headers={"Retry-After": RETRY_AFTER_SECONDS},
        )

    @app.exception_handler(session_io.SendNowRefused)
    async def send_now_refused(_request, exc):
        # Raised rather than returned, so the refusal is not counted as the
        # operator's work (``require_secret`` counts only a handler that returns).
        return JSONResponse(status_code=409, content={
            "code": session_io.SEND_NOW_REFUSED, "reason": exc.reason,
            "detail": f"send-now refused: {exc.reason}",
        })

    @app.exception_handler(TimeRefusal)
    async def time_refusal(_request, exc):
        return JSONResponse(status_code=exc.status, content={"detail": exc.detail})

    @app.exception_handler(harness_auth.HarnessAuthError)
    async def harness_auth_error(_request, exc):
        return JSONResponse(
            status_code=exc.status,
            content={"detail": {"code": exc.code, "message": str(exc)}},
        )
    mention_settings = ingress.settings if ingress else MentionSettings.from_env()
    ingress_status = ingress or Ingress(mention_settings)

    # The UI bundle is ~550 kB uncompressed and ~130 kB gzipped, almost all of it
    # Vuetify's precompiled utilities sheet, which does not tree-shake. That
    # difference is paid by a phone on whatever link it happens to have, on every
    # cold load — so compress. `minimum_size` keeps it off the small JSON
    # responses, where the CPU is not worth the handful of bytes.
    #
    # GZipMiddleware only touches `http` scopes, so the tty WebSocket is
    # unaffected — which is what we want: its frames are already base64 of raw
    # terminal bytes and are latency-sensitive, not bandwidth-bound.
    # deferred: import cost — reached only past the shared-secret refusal; ~58 ms with anyio and starlette.requests
    from starlette.middleware.gzip import GZipMiddleware

    app.add_middleware(GZipMiddleware, minimum_size=1024)
    app.add_middleware(documents.ProtectiveHeaders)
    # Outside compression: a request counts as waiting from the moment it
    # reaches the app until its response starts, compression included.
    app.add_middleware(load.RequestTracker, ledger=in_flight)
    # Outermost (added last), so its bump at response start comes after
    # everything inside, compression included, has produced that response.
    app.add_middleware(state_flight.WriteGeneration, flights=flights)

    # Per app rather than per module so tests get a fresh store and a second app
    # in one process cannot redeem the first one's tickets. In production there is
    # exactly one app in exactly one process (see session_io on why that matters).
    tickets = session_io.TicketStore()

    # Authentication and request binding run here rather than in the shared
    # threadpool or on the event loop (#561): their own tokens mean blocked
    # handlers cannot starve authentication.
    control = anyio.CapacityLimiter(CONTROL_THREADS)
    # /api/health's own tokens, for its authentication, binding and body. A
    # binding can still block (a busy projects database, the assistant lock),
    # and with every control token held by one, health sharing them could not
    # answer at all — which is exactly when `degraded` must be readable.
    health_threads = anyio.CapacityLimiter(HEALTH_THREADS)

    async def authenticate(
        authorization: Optional[str] = Header(default=None),
        principal: Optional[str] = Header(default=None, alias="X-Lmer-Principal"),
    ) -> Caller:
        """Authenticate on the control limiter; see :func:`_authenticate`."""
        caller = await anyio.to_thread.run_sync(_authenticate, authorization, limiter=control)
        # Called directly (a test), the parameter is still Header's FieldInfo.
        if isinstance(principal, str) and principal and caller.kind == CALLER_OPERATOR:
            caller = replace(caller, principal=principal)
        return caller

    async def authenticate_for_health(
        authorization: Optional[str] = Header(default=None)
    ) -> Caller:
        """:func:`authenticate` on /api/health's own limiter."""
        return await anyio.to_thread.run_sync(_authenticate, authorization, limiter=health_threads)

    def _authenticate(authorization: Optional[str]) -> Caller:
        """Authenticate, and say who called (issue #244).

        The shared secret first — the common case, and the one this app was
        handed at construction. The minted credential is read from disk each time
        (memoized on its stat) because it changes under a running daemon.

        A handler that wants the identity declares
        ``caller: Caller = Depends(require_secret)``; FastAPI resolves it once per
        request either way, so the credential is compared once.
        """
        presented = _presented_secret(authorization)
        # Encoded bytes on both sides, not the strings: ``compare_digest``
        # refuses two ``str`` arguments unless both are ASCII-only, and
        # :func:`_presented_secret` returns whatever the header decoded to — for
        # Basic, ``b64decode(...).decode("utf-8")``. So one non-ASCII character
        # typed into a browser's credential prompt raised ``TypeError`` here,
        # which nothing on the dependency path catches: a 500 with no
        # ``WWW-Authenticate`` (so the browser never re-prompts) and no
        # ``platform_auth_rejected`` line (so the attempt was invisible in the
        # daemon's own record of refused auth).
        #
        # Deliberately NOT a validation rule refusing non-ASCII input: that
        # resolves the crash into a different wrong answer — it would make a
        # non-ASCII secret unusable — and a constant-time comparison is the last
        # place a shape check belongs. Encoding is total, so every credential
        # gets compared rather than sorted into "comparable" and "rejected".
        if presented is not None:
            offered = presented.encode("utf-8")
            if secrets_mod.compare_digest(offered, secret.encode("utf-8")):
                return Caller(CALLER_OPERATOR)
            if projects.enabled():
                for project in projects.listing(archived=False):
                    with project_scope.bound(project["id"]):
                        minted = active_assistant_credential()
                        if minted and secrets_mod.compare_digest(offered, minted.encode("utf-8")):
                            owner = assistant.authenticated_generation(minted)
                            if owner:
                                return Caller(CALLER_ASSISTANT, session_id=owner["session"])
            minted = active_assistant_credential()
            if minted and secrets_mod.compare_digest(
                offered, minted.encode("utf-8")
            ):
                try:
                    owner = assistant.authenticated_generation(minted)
                except StoreError as exc:
                    logger.warning("assistant_identity_unavailable error=%s", exc)
                    owner = None
                return Caller(CALLER_ASSISTANT, session_id=owner["session"] if owner else None)
            # Connector credentials (#407): compared one by one so timing tells
            # nothing about which one matched; the set is small by construction.
            for credential, identity in active_connectors().items():
                if secrets_mod.compare_digest(offered, credential.encode("utf-8")):
                    return Caller(
                        CALLER_CONNECTOR, name=identity["name"], channel=identity["channel"]
                    )
        logger.warning(
            "platform_auth_rejected scheme=%s",
            (authorization or "").partition(" ")[0].lower() or "none",
        )
        raise HTTPException(
            status_code=401,
            detail="invalid credentials",
            # Prompts a browser for credentials instead of showing a bare 401.
            headers={"WWW-Authenticate": f'Basic realm="{REALM}"'},
        )

    @contextlib.asynccontextmanager
    async def _bound(request, caller, limiter):
        body = {}
        if "application/json" in request.headers.get("content-type", ""):
            try:
                value = await request.json()
                body = value if isinstance(value, dict) else {}
            except ValueError:
                pass
        # Read by project_store_busy: a failure between these two marks is in
        # the binding, before the handler, so it applied nothing.
        request.state.binding_entered = True
        # The lookups — sqlite, and for an assistant caller a registry scan —
        # used to run right here on the event loop and stall every request,
        # /api/health included (#561). Only the context variables are set here.
        binding = await anyio.to_thread.run_sync(
            project_api.resolve_binding, project_api.request_inputs(request), caller, body,
            limiter=limiter,
        )
        with project_api.applied(binding):
            request.state.binding_done = True
            request.state.project_binding = binding
            yield

    async def require_secret(request: Request, caller: Caller = Depends(authenticate)):
        async with _bound(request, caller, control):
            yield caller
        # Reached only when the handler returned: a refusal raises through the yield.
        _count_route_action(request, caller)

    async def require_secret_for_health(request: Request, caller: Caller = Depends(authenticate_for_health)):
        """:func:`require_secret` — the same checks and refusals — on health's own limiter."""
        async with _bound(request, caller, health_threads):
            yield caller

    require_secret.__annotations__["request"] = Request
    require_secret_for_health.__annotations__["request"] = Request
    guard = [Depends(require_secret)]

    def _unreadable_config(exc: StoreError) -> HTTPException:
        """``config.json`` exists and could not be read, so nothing was written.

        409 rather than 500: the daemon is fine and the request was well formed
        — the file on disk is in a state only a person can resolve, and the
        store's own sentence is the one that says which state (a schema a newer
        build wrote, a file that could not be opened). Answering 200 over a
        write that did not happen, or writing anyway, are the two things this
        must not do.
        """
        return HTTPException(
            status_code=409,
            detail={
                "code": "config_unreadable",
                "message": _unreadable_config_reason(str(exc)),
            },
        )

    @app.get("/", dependencies=guard)
    def root():
        """The control UI, or instructions for building it.

        Serving the app behind the *same* guard as the API matters: an unbuilt or
        unauthenticated visit must not leak a shell of the UI, and the browser's
        Basic prompt is what the SPA relies on for credentials.
        """
        index = _index_file()
        if index is not None:
            # no-store: the bundle's filenames are stable across builds
            # (assets/app.js), so a cached index would keep serving a stale app
            # after setup-ui.
            return FileResponse(index, headers={"Cache-Control": "no-store"})
        return PlainTextResponse(_unbuilt_message())

    @app.get("/assets/{asset_path:path}", dependencies=guard)
    def asset(asset_path: str):
        """Serve a built asset, refusing anything outside the bundle."""
        resolved = _safe_asset(asset_path)
        if resolved is None:
            raise HTTPException(status_code=404, detail="not found")
        return FileResponse(resolved, headers={"Cache-Control": "no-store"})

    @app.get("/api", response_class=PlainTextResponse, dependencies=guard)
    def api_index() -> str:
        """Plain-text route list — useful from a terminal, and stable for scripts."""
        return (
            "lmer platform\n\n"
            "  GET  /api/health            liveness, mirror presence, and\n"
            "                              ui.stale: the bundle on disk changed\n"
            "                              since this process started (cheap)\n"
            "  GET  /api/state             fleet view: runs THIS orchestrator\n"
            "                              tracks. A run's session block is\n"
            "                              narrowed to the fields a client reads,\n"
            "                              not the whole registry entry;\n"
            "                              `statusline` carries what its live\n"
            "                              session published about its own status\n"
            "                              line (context, usage windows, effort)\n"
            "  POST /api/sessions          spawn {taskdef,target,repo_url,\n"
            "                              preset,agents,harness,ports,targets?,\n"
            "                              title?,description?,...} — title names\n"
            "                              the run in the fleet view, exactly as\n"
            "                              POST /api/runs/meta would afterwards;\n"
            "                              it is written once the run is tracked,\n"
            "                              and a 201 says so in warning if it\n"
            "                              could not be. A target thread another\n"
            "                              live run holds is 409 and starts\n"
            "                              nothing. supervisor_scopes? (a list,\n"
            "                              or the older supervisor_authority\n"
            "                              level) narrows what the assistant may\n"
            "                              approve; from the assistant, wider than\n"
            "                              the project's grant is 400\n"
            "  GET  /api/spawn-options     taskdefs and preset names this host\n"
            "                              can see — suggestions, not a\n"
            "                              vocabulary: any taskdef may be named;\n"
            "                              plus repo_url, the default a spawn\n"
            "                              would use when none is given.\n"
            "                              ?target=&repo_url= name the spawn being\n"
            "                              composed, which is what lets the work\n"
            "                              repo's project taskdef tier be listed;\n"
            "                              read off the mirror, no pull forced\n"
            "  POST /api/rescan            force a work-repo pull, then re-read\n"
            "  POST /api/prune             forget dead session entries\n"
            "  GET  /api/runs/candidates   every run in the shared work repo, each\n"
            "                              with its record's uid (null for a\n"
            "                              legacy run)\n"
            "  POST /api/runs/adopt        track an existing run {host,project,slug}\n"
            "                              or {host,project,uid}; a uid also binds\n"
            "                              a row marked \"re-adopt by uid\"\n"
            "  POST /api/runs/forget       stop tracking a run and hide its dead\n"
            "                              sessions' cards; {forgotten: was it\n"
            "                              tracked, dismissed: cards hidden}\n"
            "                              Every run-keyed route below, and both\n"
            "                              above, take uid beside slug (body or\n"
            "                              ?uid=) and address the record by it\n"
            "  GET  /api/runs/meta         what a run is about: this\n"
            "                              orchestrator's title, description and\n"
            "                              issues for it ?host=&project=&slug=\n"
            "  POST /api/runs/meta         set them {host,project,slug,title?,\n"
            "                              description?,issues?} — an omitted\n"
            "                              field is left alone, \"\" or [] clears\n"
            "                              it. PLATFORM state, never the work repo\n"
            "                              (D3): local to this orchestrator,\n"
            "                              invisible to anyone else's fleet view,\n"
            "                              and dropped when the run is forgotten\n"
            "  POST /api/runs/mute         stop a tracked run's routine records\n"
            "                              (messages, replies and notes a person or\n"
            "                              the agent wrote, answers, commands,\n"
            "                              closes) reaching the assistant's spool\n"
            "                              {host,project,slug|uid}. Questions,\n"
            "                              milestones, the platform's own notices,\n"
            "                              crashes and complete still spool; a\n"
            "                              muted run is left out of stale_runs and\n"
            "                              stalled digests. Fleet rows carry muted.\n"
            "                              PLATFORM state, local to this\n"
            "                              orchestrator, dropped on forget\n"
            "  POST /api/runs/unmute       undo it, session mutes of the run too;\n"
            "                              nothing suppressed is replayed\n"
            "  GET  /api/runs/relations    runs this orchestrator considers related\n"
            "                              to this one ?host=&project=&slug=, each\n"
            "                              with tracked: false meaning it is not in\n"
            "                              this fleet — a key to show, not a run to\n"
            "                              open\n"
            "  POST /api/runs/relate       relate two runs {host,project,slug,\n"
            "                              related:{host,project,slug}} so each is\n"
            "                              one tap from the other. SYMMETRIC and\n"
            "                              stored once: either order is the same\n"
            "                              relation, both runs show it, and doing it\n"
            "                              twice answers created: false. Neither run\n"
            "                              need be tracked. PLATFORM state, never\n"
            "                              the work repo (D3): local to this\n"
            "                              orchestrator, and NOT removed when a run\n"
            "                              is forgotten\n"
            "  POST /api/runs/unrelate     remove one, same body, either order —\n"
            "                              one entry, so both directions go at once\n"
            "  GET  /api/runs/files        the run's own files in this daemon's\n"
            "                              mirror ?host=&project=&slug=, each with\n"
            "                              its forge URL. A null url means no\n"
            "                              links are built for this work repo\n"
            "                              (none configured, or work_repo_forge=\n"
            "                              none), not a missing file; no pull is\n"
            "                              forced, so a just-pushed file can lag\n"
            "                              one interval\n"
            "  GET  /api/runs/sessions     the session records of the run's\n"
            "                              _runs/<slug>/ group in this daemon's\n"
            "                              mirror ?host=&project=&slug=|uid=, in\n"
            "                              start order, each with its uid, state,\n"
            "                              live, tracked and its own project\n"
            "                              context; a legacy tree or row answers\n"
            "                              form: legacy and none. No pull\n"
            "  GET  /api/workrepo/schema   lmer-schema validate --json over this\n"
            "                              daemon's mirror, as the CLI prints it,\n"
            "                              plus form, tier and the host buckets\n"
            "                              awaiting `work adopt`. Cached per\n"
            "                              revision for ten minutes; ?refresh=1\n"
            "                              re-validates. A legacy tree has no\n"
            "                              document. No pull\n"
            "  POST /api/runs/answer       answer a question-blocked run\n"
            "                              {host,project,slug,answer,repo_url?} —\n"
            "                              starts a fresh session carrying the\n"
            "                              answer\n"
            "  POST /api/runs/resume       continue a tracked run by starting its\n"
            "                              next session {host,project,slug,\n"
            "                              taskdef?,repo_url?,direction?,\n"
            "                              session_id?}. The taskdef defaults to\n"
            "                              the run's recorded one; naming another\n"
            "                              starts a sibling run against the same\n"
            "                              target. session_id continues ONE launch\n"
            "                              of a slug that groups several — the\n"
            "                              newest by default — and an id that names\n"
            "                              none of them is a 409 session_not_found\n"
            "                              listing the ones there are. A refusal\n"
            "                              carries {code,message} — two of them ask\n"
            "                              for one more field rather than failing\n\n"
            "One session's terminal:\n"
            "  GET  /api/sessions/{id}/log         scrollback: base64 bytes from\n"
            "                                      ?offset (negative = tail), ?limit,\n"
            "                                      ?source=host|container (default:\n"
            "                                      whichever is the log of record)\n"
            "  POST /api/sessions/{id}/input        type into it {data,append_newline}\n"
            "  POST /api/sessions/{id}/tty-ticket   mint a single-use socket ticket\n"
            "  WS   /api/sessions/{id}/tty?ticket=  live terminal, both directions\n\n"
            "The log survives the session, so scrollback stays readable after a\n"
            "crash; input needs a live one. The socket takes a ticket instead of\n"
            "the shared secret — browsers cannot header a WebSocket handshake.\n\n"
            "One run's conversation:\n"
            "  GET  /api/sessions/{id}/messages    normalised harness transcript,\n"
            "                                      every session of the run, from\n"
            "                                      ?since (negative = tail), ?limit\n\n"
            "The terminal is the faithful view; this is the readable one. No\n"
            "transcript on disk is an empty page with a note, not an error.\n\n"
            "One session's ask channel (a LIVE session asking you something):\n"
            "  GET  /api/sessions/{id}/ask         questions, notes and answers\n"
            "  POST /api/sessions/{id}/ask/{qid}/answer   reply {answer}\n\n"
            "Not the same as POST /api/runs/answer: that respawns a run that\n"
            "stopped on a question, while this drops a reply into a directory a\n"
            "still-running session is polling. No container is started.\n\n"
            "Files you hand a session (its chat's attachments):\n"
            "  POST /api/sessions/{id}/uploads      store one {name,data:base64};\n"
            "                                       the reply's `reference` is the\n"
            "                                       line to put in the message\n"
            "  GET  /api/sessions/{id}/uploads/{name}  read one back\n"
            "  POST /api/sessions/{id}/private      Send Privately {text}; 0400\n"
            "                                       file, reply's `reference` only\n"
            "  DELETE /api/sessions/{id}/private/{name}  withdraw an undelivered one\n\n"
            "Documents a session offers (lmer-signal offer):\n"
            "  GET  /api/sessions/{id}/documents     the run's strip, with seen/hidden\n"
            "  GET  /api/sessions/{id}/documents/{name}  one document, as text/plain\n"
            "  POST /api/sessions/{id}/documents/{name}/marks  {seen|hidden|cleared: version}\n\n"
            "Stored host-side and bind-mounted into the container, because the\n"
            "input route types bytes at a PTY and has nowhere for a file. A\n"
            "session started before this existed has no store and is told so.\n\n"
            "Ending one session — two verbs, never interchangeable:\n"
            "  POST /api/sessions/{id}/wind-down  ask the agent to wrap up and end\n"
            "                                     itself {note} — 202, nothing has\n"
            "                                     ended yet\n"
            "  POST /api/sessions/{id}/exit       signal it now; the agent commits,\n"
            "                                     pushes and reports nothing\n\n"
            "Sessions end only when a human asks. wind-down is a prompt over the\n"
            "control plane, so it reaches a session whose host terminal died with a\n"
            "previous daemon; exit refuses that case (409) rather than signalling a\n"
            "pid this daemon no longer owns.\n\n"
            "Muting by session (POST /api/runs/mute's session form):\n"
            "  POST /api/sessions/{id}/mute    mute its run when this orchestrator\n"
            "                                  tracks it, else the session itself\n"
            "  POST /api/sessions/{id}/unmute  undo it\n\n"
            "Forgetting by session (POST /api/runs/forget's session form):\n"
            "  POST /api/sessions/{id}/forget  forget its run when it names one,\n"
            "                                  else dismiss the session's own\n"
            "                                  card; the entry stays on disk\n\n"
            "The orchestrating assistant — the one session this platform runs for\n"
            "itself, and the thing the operator chats with:\n"
            "  GET  /api/assistant          whether one is running, which session,\n"
            "                               how old, how many digests are spooled\n"
            "                               for it, its own status line, how many\n"
            "                               of its questions to you are open\n"
            "                               (open_questions), and the\n"
            "                               handover note it starts from. A read:\n"
            "                               it starts nothing. The\n"
            "                               pending count here is the only\n"
            "                               non-consuming signal that something is\n"
            "                               waiting — watch it, do not drain to ask\n"
            "  POST /api/assistant/start    start it {handoff?, model?, effort?,\n"
            "                               harness?, preset?, agents?, threads?} — 409\n"
            "                               when one is already up, which is how the incumbent\n"
            "                               keeps its context window. 200, not 202:\n"
            "                               the session is up when this returns\n"
            "  POST /api/assistant/stop     stop it {reason?,handoff?}. NEVER\n"
            "                               /api/sessions/{id}/exit — that verb\n"
            "                               refuses an assistant (409), because a\n"
            "                               stop also has to clear the pointer and\n"
            "                               record why it ended\n"
            "  POST /api/assistant/rotate   replace it with a fresh context window,\n"
            "                               carrying {handoff?} over — one call, so\n"
            "                               no start lands in the gap. Takes the\n"
            "                               same launch overrides as start. The\n"
            "                               assistant may call it for itself; the\n"
            "                               call does not return, because its own\n"
            "                               container is what this ends\n"
            "  GET  /api/assistant/rotate-all  the assistants a rotate-all would reach\n"
            "  POST /api/assistant/rotate-all  ask every running assistant to rotate\n"
            "                               itself at its next breakpoint {reason?}:\n"
            "                               a bus record each, never a stop.\n"
            "                               Operator only\n"
            "  GET  /api/assistant/broadcast  the assistants a broadcast would reach\n"
            "  POST /api/assistant/broadcast  send {text, workspace_ids} to every\n"
            "                               running assistant as the operator's own\n"
            "                               chat message. Operator only\n"
            "  GET  /api/assistant/config   how the NEXT incarnation will be run —\n"
            "                               model/harness/preset/agents/threads, with\n"
            "                               the layer that decided it (env /\n"
            "                               config.json / default). What the running\n"
            "                               one uses is on GET /api/assistant\n"
            "  POST /api/assistant/config   persist launch settings to config.json —\n"
            "                               a patch of the keys named; null clears\n"
            "                               one. Changes nothing about the running\n"
            "                               incarnation: rotate to apply. The\n"
            "                               checkin/nudge/rotation integers are\n"
            "                               the exception — the next tick reads\n"
            "                               them. rotation.context_threshold is\n"
            "                               the percentage of the context window\n"
            "                               at which the daemon recommends a\n"
            "                               rotation; 0 turns that off\n"
            "  GET  /api/assistant/handoff  the note the last incarnation left. A\n"
            "                               null one with a note means nobody left\n"
            "                               you anything, which is not the same as\n"
            "                               this route being absent\n"
            "                               previous_session names the prior transcript;\n"
            "                               read it only when relevant context is missing\n"
            "  GET  /api/assistant/history/{session_id}  retained generation pages\n"
            "                               since/before, limit 1-500, view=conversation|transcript;\n"
            "                               history.previous_session links earlier generations\n"
            "  POST /api/assistant/handoff  write it {handoff} — what an assistant\n"
            "                               tells its successor before a rotation\n"
            "  GET  /api/assistant/instructions   the operator's standing orders.\n"
            "                               Read at the start of every incarnation\n"
            "                               and never consumed; a null one with a\n"
            "                               note means none have been set\n"
            "  POST /api/assistant/instructions   replace the whole document\n"
            "                               {instructions} — what an assistant\n"
            "                               writes after the operator states a\n"
            "                               standing preference in chat. Re-read\n"
            "                               first; this is not a patch\n"
            "  GET  /api/assistant/instructions/resend  the permanent and\n"
            "                               temporary orders as one quoted block\n"
            "                               {text, form: full|pointer, bytes}, for\n"
            "                               the hook that runs after a compaction\n"
            "  GET  /api/assistant/instructions/temporary  every temporary\n"
            "                               order here, in force or not; the ones\n"
            "                               in force also ride the GET above as\n"
            "                               temporary and temporary_text\n"
            "  POST /api/assistant/instructions/temporary  add one {title,\n"
            "                               text, expires_at?, scope?: project|all}\n"
            "  PATCH  /api/assistant/instructions/temporary/{id}  {version,\n"
            "                               title?, text?, expires_at?, scope?};\n"
            "                               a stale version is 409\n"
            "  DELETE /api/assistant/instructions/temporary/{id}?version=N\n"
            "  GET  /api/projects          list named workspaces and assistant lifecycle\n"
            "  GET  /api/assistant/peers    peer UL names, live session/generation and thread links\n"
            "  GET  /api/assistant/peers/{peer_id}/instructions  explicit purpose, offset, limit (max 4000)\n"
            "  GET  /api/assistant/peers/receipts/{ref}  this project's retained peer-send receipt\n"
            "  POST /api/sessions/{id}/comms  peer UL message: {kind:message,text,ref,generation?}; no controls\n"
            "                              the assistant's message: {kind,text,scope?} — scope lists what it\n"
            "                              asks the worker to accept; none declared stamps authority=none,\n"
            "                              and a scope the session does not grant is 403\n"
            "  POST /api/projects          create {name}, queue its assistant\n"
            "  PATCH /api/projects/{workspace_id}  change name, color, repositories, settings\n"
            "  POST /api/projects/{workspace_id}/archive  archive eligible project\n"
            "  POST /api/projects/{workspace_id}/restore  restore stopped\n"
            "  GET  /api/channel-routes    Slack channel / Matrix room → project mention routes\n"
            "  PUT  /api/projects/{workspace_id}/channel-routes  replace its {channels}\n"
            "  DELETE /api/channel-routes?channel=  drop one route, archived holders included\n"
            "  GET|POST /api/settings      fleet assistant capacity\n"
            "  GET  /api/harness-auth      per-harness login status (no tokens)\n"
            "  POST /api/harness-auth/{harness}/start  begin interactive login flow\n"
            "  GET  /api/harness-auth/{harness}/flows/{flow_id}  poll login flow state\n"
            "  POST /api/harness-auth/{harness}/flows/{flow_id}/code  submit OOB code\n"
            "  DELETE /api/harness-auth/{harness}/flows/{flow_id}  cancel login flow\n"
            "  POST /api/harness-auth/{harness}/logout  clear platform-managed login\n"
            "  POST /api/runs/move         inactive run: assign/transfer to destination_id,\n"
            "                               with workspace_id and home_revision\n"
            "  GET  /api/project-context   explicit source_workspace_id excerpt\n"
            "  POST /api/project-relay     explicit destination_id and text, with provenance\n"
            "  GET  /api/assistant/requests  durable conversation requests and delivery state\n"
            "  POST /api/assistant/requests/{request_id}/reply  reply to recorded source once\n"
            "  POST /api/assistant/requests/{request_id}/park  operator parks uncertainty without resending\n"
            "  POST /api/assistant/requests/{request_id}/release  operator releases a blocked request with known effects\n"
            "  POST /api/threads/release  give up this project's thread claim, optionally to another project\n"
            "  POST /api/assistant/requests  admit a host listener mention or DM reply\n"
            "  GET  /api/assistant/tasks  the operator task list, merge-ready first\n"
            "  POST /api/assistant/tasks  assistant files a task {title, description?, kind?, state?}\n"
            "  PATCH /api/assistant/tasks/{task_id}  assistant updates a task\n"
            "  DELETE /api/assistant/tasks/{task_id}  assistant withdraws a task it filed\n"
            "  POST /api/assistant/tasks/{task_id}/clear  operator clears a task {note?}; spools a digest\n"
            "  POST /api/assistant/tasks/{task_id}/note  operator sends a note on a task {note}; spools a digest\n"
            "  POST /api/assistant/pending  take the digests the daemon spooled and\n"
            "                               clear them. DESTRUCTIVE, hence not a\n"
            "                               GET; the status carries the count, so\n"
            "                               watch that instead. No digest is ever\n"
            "                               pushed — it waits here; a spool left\n"
            "                               unread past the nudge interval gets\n"
            "                               one reminder typed into the session\n\n"
            "Time tracking (docs/TIME-TRACKING.md). The operator credential acts\n"
            "for default_person; an assistant's for the person behind the record\n"
            "that carried the request — record, else the conversation request it\n"
            "is handling, else the latest human message on its own session —\n"
            "and only on its own project. A name in the body never picks the\n"
            "person. 503 while tracking is off:\n"
            "  GET  /api/time/status       the person's running timer, warnings,\n"
            "                              prompts, pause window, automatic on/off,\n"
            "                              outbox, unmapped\n"
            "                              identities, and per-project options:\n"
            "                              handler fields, client labels, recent\n"
            "                              titles and values ?project=&record=\n"
            "  POST /api/time/start        start by hand {project,client?,title?,\n"
            "                              fields?,record?,prompt?}; project is the\n"
            "                              workspace id; prompt answers a prompt\n"
            "                              from status. 422 with missing until\n"
            "                              every required handler field has a\n"
            "                              value; a new client label joins the\n"
            "                              project\n"
            "  POST /api/time/stop         stop by hand {record?,project?}; a\n"
            "                              pause follows only when\n"
            "                              time_pause_hours is set\n"
            "  POST /api/time/away         hold the running entry while away\n"
            "                              {note,minutes,project?,client?,title?,\n"
            "                              fields?,record?}; minutes 15/30/60/120\n"
            "  DELETE /api/time/away       back: end the hold {project?,record?}\n"
            "  PATCH /api/time/current     edit the running timer {client?,title?,\n"
            "                              fields?,record?,base?}; \"\" clears a\n"
            "                              value; a change after time accrued\n"
            "                              splits the entry; base is what the\n"
            "                              form loaded\n"
            "  PUT  /api/time/auto         turn automatic tracking on or off\n"
            "                              {on,record?}; off until turned on\n"
            "  GET  /api/time/entries      the person's entries, newest first, each\n"
            "                              with its stage and ledger status\n"
            "                              ?from=&to=&project=&client=&handler=&\n"
            "                              status=&record=\n"
            "  GET  /api/time/settings     the registry, the time_tracking switch\n"
            "                              and the platform-wide time defaults,\n"
            "                              each with its source\n"
            "  POST /api/time/people       add a person {key,name?,slack?,matrix?}\n"
            "                              (operator)\n"
            "  PATCH /api/time/people/{key} edit one {name?,slack?,matrix?,add?}\n"
            "                              (operator)\n"
            "  DELETE /api/time/people/{key} remove one (operator)\n"
            "  GET  /api/access            people, grants and what the host allow\n"
            "                              lists still decide (read only)\n"
            "  POST /api/people/lookup     confirm an account {transport,query}\n"
            "  POST|PATCH|DELETE /api/people[/{key}]  the registry (operator)\n"
            "  PUT  /api/people/{key}/limits {per_channel,total} live runs;\n"
            "                              null is no limit (operator)\n"
            "  POST|PATCH|DELETE /api/grants[/{id}]   {person,place,scopes,channel?}\n"
            "                              (operator; never through chat)\n"
            "  PATCH /api/time/defaults    {tracking?,default_person?,<setting>?};\n"
            "                              null clears (operator)\n"
            "  POST /api/time/me           list or rename the person an assistant\n"
            "                              is talking to {key?,name?,record?}\n"
            "  PATCH /api/time/project     a project's time settings {project?,\n"
            "                              handler?,clients?,idle_grace_minutes?,\n"
            "                              project_key?}\n"
            "  POST /api/time/handlers/check parse a handler definition {name,text}\n\n"
            "The fleet view is scoped to runs this orchestrator spawned or\n"
            "adopted — never the whole shared work repo.\n"
        )

    @app.get("/api/projects", dependencies=guard)
    def project_list(caller: Caller = Depends(require_secret)) -> dict:
        rows = projects.listing()
        if caller.is_assistant:
            rows = [row for row in rows if row["id"] == project_scope.current()]
        return {"projects": [{**project_api.public_project(row), "assistant": projects.status(row["id"])}
                             for row in rows], "colors": projects.COLORS, "max_live_assistants": projects.limit()}

    @app.get("/api/assistant/peers", dependencies=guard)
    def peer_list(caller: Caller = Depends(require_secret)) -> dict:
        return peers.directory(caller)

    @app.get("/api/assistant/peers/{peer_id}/instructions", dependencies=guard)
    def peer_instructions(peer_id: str, purpose: str = Query(min_length=1, max_length=500),
                          offset: int = Query(default=0, ge=0, le=4000),
                          limit: int = Query(default=2000, ge=1, le=4000),
                          caller: Caller = Depends(require_secret)) -> dict:
        return peers.instructions(caller, peer_id, purpose, offset, limit)

    @app.get("/api/assistant/peers/receipts/{ref}", dependencies=guard)
    def peer_receipt(ref: str, caller: Caller = Depends(require_secret)) -> dict:
        return peers.receipt(caller, ref)

    @app.post("/api/projects", dependencies=guard, status_code=201)
    def project_create(body: dict) -> dict:
        row = projects.create(body.get("name"))
        projects.reconcile(config)
        return {**project_api.public_project(projects.get(row["id"])), "assistant": projects.status(row["id"])}

    @app.patch("/api/projects/{workspace_id}", dependencies=guard)
    def project_update(workspace_id: str, body: dict) -> dict:
        return project_api.public_project(projects.update(workspace_id, body))

    @app.post("/api/projects/{workspace_id}/archive", dependencies=guard)
    def project_archive(workspace_id: str) -> dict:
        return project_api.public_project(projects.archive(workspace_id, builder(config)))

    @app.post("/api/projects/{workspace_id}/restore", dependencies=guard)
    def project_restore(workspace_id: str) -> dict:
        return project_api.public_project(projects.restore(workspace_id))

    @app.get("/api/channel-routes", dependencies=guard)
    def channel_route_list() -> dict:
        return {"routes": channel_routes.listing()}

    @app.put("/api/projects/{workspace_id}/channel-routes", dependencies=guard)
    def channel_route_replace(workspace_id: str, body: dict) -> dict:
        try:
            return {"routes": channel_routes.replace(workspace_id, body.get("channels"))}
        except ThreadError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc

    @app.delete("/api/channel-routes", dependencies=guard)
    def channel_route_remove(channel: str) -> dict:
        try:
            return {"routes": channel_routes.remove(channel)}
        except ThreadError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc

    @app.post("/api/runs/move", dependencies=guard)
    def move_run(body: dict) -> dict:
        try:
            key = run_key(*_run_parts(body))
        except RunIndexError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return projects.move(key, body.get("destination_id"), expected_project=project_scope.current(),
                             expected_revision=body.get("home_revision"))

    @app.get("/api/project-context", dependencies=guard)
    def project_context(source_workspace_id: str) -> dict:
        source = projects.get(source_workspace_id)
        payload = project_api.annotate(builder(config), workspace_id=source_workspace_id)
        fields = {"host", "project", "slug", "uid", "title", "label", "state", "status", "phase", "attention"}
        return {"source": {"id": source["id"], "name": source["name"]},
                "runs": [{key: value for key, value in row.items() if key in fields}
                         for row in payload.get("runs", [])]}

    @app.post("/api/project-relay", dependencies=guard)
    def project_relay(body: dict) -> dict:
        source = projects.get(project_scope.current(), active=True)
        destination = projects.get(body.get("destination_id"), active=True)
        text = body.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > 16384:
            raise projects.ProjectError("Relay text must contain 1–16384 characters.")
        with project_scope.bound(destination["id"]):
            assistant.notify(f"Explicit relay from {source['name']}: {text.strip()}", kind="project_relay",
                             data={"workspace_id": destination["id"], "source_workspace_id": source["id"],
                                   "source_name": source["name"]})
        return {"source_workspace_id": source["id"], "destination_id": destination["id"], "queued": True}

    # --- time tracking (issue #604, docs/TIME-TRACKING.md) -------------------
    #
    # The person is the credential's (time_actor), never the body's. An
    # assistant acts only on its own project. A refusal inside a conversation
    # request is recorded as one, so the same call may be retried.

    def _time_problems(caller: Caller, problems) -> list:
        """*problems* for the operator; a count for anyone else, since a registry
        problem quotes people's ids and keys."""
        problems = list(problems)
        if caller.kind == CALLER_OPERATOR or not problems:
            return problems
        return [f"config.json has {len(problems)} time-tracking problem(s); the operator sees "
                "them in Platform settings → Time tracking."]

    def _time_tracker(caller: Caller) -> "timetrack.Tracker":
        tracker = timetrack.get_tracker()
        if tracker is None:
            live = timetrack_live.current_config(config)
            problems = _time_problems(caller, live.time_problems)
            if problems:
                reasons = f": {'; '.join(problems)}"
            elif not live.time_tracking:
                reasons = ": it is switched off (time_tracking)"
            else:
                reasons = ""
            raise TimeRefusal(503, "time_tracking_off", f"Time tracking is not running{reasons}.",
                              problems=problems)
        return tracker

    def _time_text(values: dict, name: str) -> Optional[str]:
        value = values.get(name)
        if value is None:
            return None
        if not isinstance(value, str):
            raise TimeRefusal(400, "time_invalid", f"{name} must be text.")
        return value

    def _time_acting(tracker: "timetrack.Tracker", caller: Caller, record: Optional[str]) -> dict:
        return _time_actor_for(Registry.from_config(tracker.config), caller, record)

    def _time_actor_for(registry: Registry, caller: Caller, record: Optional[str]) -> dict:
        request_id = None
        if caller.is_assistant and record is None:
            binding = project_api.capture()
            request_id = binding.get("request_id")
            if not request_id and binding.get("workspace_id"):
                request_id = project_requests.bound(binding["workspace_id"])
        return time_actor(caller, registry, hub=_require_hub(), record=record, request_id=request_id)

    def _refuse_untracked_asker(caller: Caller, record: Optional[str]) -> None:
        """Refuse an assistant's time-settings write for a person the operator keeps
        out of time tracking (#777). An asker it cannot name is let through, as
        before the flag: that is not a person known to be kept out."""
        if not caller.is_assistant:
            return
        try:
            _time_actor_for(Registry.not_tracked(load_config()), caller, record)
        except TimeRefusal as exc:
            if exc.detail.get("code") == "time_not_tracked":
                project_requests.refused_before_effect()
                raise

    def _time_scope(caller: Caller, workspace_id: Optional[str]) -> Optional[str]:
        """*workspace_id*, or for an assistant its own project, refusing any other."""
        if not caller.is_assistant:
            return workspace_id
        home = projects.session_home(caller.session_id)
        if not home:
            raise TimeRefusal(403, "time_no_project", "This assistant belongs to no project.")
        if workspace_id is not None and workspace_id != home:
            raise TimeRefusal(403, "time_other_project",
                              "An assistant tracks time only on its own project.")
        return home

    def _time_result(result, acting: dict, caller: Caller) -> dict:
        payload = {**result.to_dict(), "acting": acting}
        if caller.is_assistant:
            # P14: a timer or finished entry on another project stays out of
            # what the assistant reads, as in its status, and so does any
            # reason that would describe it.
            home = projects.session_home(caller.session_id)
            if payload["entry"] and payload["entry"]["project"] != projects.project_key(home):
                payload.update(entry=None, seq=None, kept=None,
                               reasons=[reason for reason in payload["reasons"] if reason != result.kept])
            if payload["timer"] and payload["timer"]["workspace_id"] != home:
                # A success can describe that timer too (a remembered answer).
                reason = "a timer is running on another project"
                if result.outcome == timetrack.REMEMBERED:
                    reason += "; the value is kept for the next time this starts"
                payload.update(timer=None, warnings=[], reasons=[reason] if payload["reasons"] else [])
                if not result.ok:
                    payload.update(missing=[])
        if not result.ok:
            project_requests.refused_before_effect()
            raise TimeRefusal(422, "time_refused", "; ".join(payload["reasons"]) or "refused", **payload)
        return payload

    def _time_values(body: dict) -> dict:
        fields = body.get("fields")
        if fields is not None and not isinstance(fields, dict):
            raise TimeRefusal(400, "time_invalid", "fields must be an object of handler field values.")
        return {"client": _time_text(body, "client"), "title": _time_text(body, "title"),
                "fields": fields}

    def _time_options(tracker: "timetrack.Tracker", person: str, workspace_id: str, *,
                      registry=None, keys: Optional[dict] = None) -> dict:
        row = projects.get(workspace_id)
        settings = row["settings"]
        handler, warning = timesheet_handlers.resolve(tracker.config, settings.get("time_handler"))
        return {
            "workspace_id": workspace_id, "name": row["name"], "archived": row["archived"],
            "project_key": projects.project_key(workspace_id),
            "key_suggestions": time_key_suggestions(registry, row["repositories"], workspace_id,
                                                    keys or {}),
            "handler": _time_handler(handler), "handler_warning": warning,
            "clients": list(settings.get("time_clients") or []),
            "idle_grace_minutes": settings.get("time_idle_grace_minutes"),
            "recent": tracker.recents(person, workspace_id),
        }

    @app.get("/api/time/status", dependencies=guard)
    def time_status(project: Optional[str] = None, record: Optional[str] = None,
                    caller: Caller = Depends(require_secret)) -> dict:
        """The acting person's time, and what the app bar offers for each project."""
        tracker = _time_tracker(caller)
        acting = _time_acting(tracker, caller, record)
        person = acting["person"]
        status = tracker.status(person)
        own = _time_scope(caller, project)
        status["running_elsewhere"] = False
        if caller.is_assistant:
            status = _home_time_status(status, own)
            shown = [own]
        else:
            shown = [row["id"] for row in projects.listing(archived=False)]
            for extra in (project, (status["running"] or {}).get("workspace_id")):
                if extra and extra not in shown:
                    shown.append(extra)
        # P14: which keys are taken describes other projects, so an assistant's
        # reply suggests none.
        registry = None if caller.is_assistant else fold_registry(tracker.config)
        # A key is stored on its first ask, so the shown ones are allocated
        # before reading which are taken.
        for workspace_id in shown:
            projects.project_key(workspace_id)
        keys = projects.time_keys() if registry is not None else {}
        options = {workspace_id: _time_options(tracker, person, workspace_id,
                                               registry=registry, keys=keys)
                   for workspace_id in shown}
        handlers, handler_problems = timesheet_handlers.available(tracker.config)
        held = timetrack_entries.held(tracker.config, person)
        if caller.is_assistant:
            held = [row for row in held if row["project"] == options[own]["project_key"]]
        warnings = list(status["warnings"]) + _held_warnings(held)
        if status["writer_refusal"]:
            warnings.append({"kind": "writer",
                             "message": f"Entries are waiting to be written: {status['writer_refusal']}"})
        activity = timetrack_activity.get_activity()
        return {
            **status,
            "acting": acting,
            "warnings": warnings,
            "projects": options,
            "handlers": [_time_handler(handler) for handler in handlers.values()],
            "handler_problems": handler_problems,
            "unmapped": activity.unmapped_identities() if activity is not None else [],
        }

    @app.post("/api/time/start", dependencies=guard)
    def time_start(body: Optional[dict] = None, caller: Caller = Depends(require_secret)) -> dict:
        """Start the acting person's time on a project by hand (D4, D19)."""
        project_requests.preflight()
        body = body or {}
        tracker = _time_tracker(caller)
        acting = _time_acting(tracker, caller, _time_text(body, "record"))
        prompt = body.get("prompt")
        if prompt is not None and (isinstance(prompt, bool) or not isinstance(prompt, int)):
            raise TimeRefusal(400, "time_invalid", "prompt must be a prompt id from time status.")
        named = _time_text(body, "project")
        if prompt is not None:
            home = tracker.prompt_workspace(acting["person"], prompt)
            if home is None:
                raise TimeRefusal(404, "time_prompt_unknown",
                                  f"No open prompt {prompt} for {acting['person']}.")
            if named is not None and named != home:
                raise TimeRefusal(400, "time_prompt_project",
                                  "That prompt is for another project.")
            named = home
        workspace_id = _time_scope(caller, named)
        if not workspace_id:
            raise TimeRefusal(400, "time_project_required",
                              "Name the project to track time on: project is its workspace id.")
        values = _time_values(body)
        # The run an assistant starts time from is the one it works in; the
        # operator credential is no run's, so its entries name none (#648).
        sessions = timetrack_activity.session_refs((caller.session_id,)) if caller.is_assistant else ()
        project_requests.effect()
        if prompt is not None:
            result = tracker.answer_prompt(acting["person"], prompt, at=tracker.now(),
                                           sessions=sessions, **values)
        else:
            result = tracker.start(acting["person"], workspace_id, at=tracker.now(),
                                   trigger="manual", sessions=sessions, **values)
        return _time_result(result, acting, caller)

    @app.post("/api/time/stop", dependencies=guard)
    def time_stop(body: Optional[dict] = None, caller: Caller = Depends(require_secret)) -> dict:
        """Stop the acting person's time by hand (D4)."""
        project_requests.preflight()
        body = body or {}
        tracker = _time_tracker(caller)
        acting = _time_acting(tracker, caller, _time_text(body, "record"))
        workspace_id = _time_scope(caller, _time_text(body, "project"))
        project_requests.effect()
        result = tracker.stop(acting["person"], workspace_id, at=tracker.now(), trigger="manual")
        return _time_result(result, acting, caller)

    @app.post("/api/time/away", dependencies=guard)
    def time_away(body: Optional[dict] = None, caller: Caller = Depends(require_secret)) -> dict:
        """Hold the acting person's running entry while they work away from lmer (#753, D31).

        With nothing running it starts one on ``project``, held from its start,
        with ``client``, ``title`` and ``fields`` checked as a manual start's.
        """
        project_requests.preflight()
        body = body or {}
        tracker = _time_tracker(caller)
        acting = _time_acting(tracker, caller, _time_text(body, "record"))
        minutes = body.get("minutes")
        if isinstance(minutes, bool) or not isinstance(minutes, int):
            raise TimeRefusal(400, "time_invalid",
                              f"minutes must be one of {', '.join(map(str, timetrack.HOLD_MINUTES))}.")
        note = body.get("note")
        if not isinstance(note, str):
            raise TimeRefusal(400, "time_invalid", "note must be text: what you are doing away.")
        workspace_id = _time_scope(caller, _time_text(body, "project"))
        values = _time_values(body)
        project_requests.effect()
        result = tracker.hold(acting["person"], workspace_id, note=note, minutes=minutes,
                              at=tracker.now(), **values)
        return _time_result(result, acting, caller)

    @app.delete("/api/time/away", dependencies=guard)
    def time_back(body: Optional[dict] = None, caller: Caller = Depends(require_secret)) -> dict:
        """End the acting person's hold now: the entry carries on (#753, D31)."""
        project_requests.preflight()
        body = body or {}
        tracker = _time_tracker(caller)
        acting = _time_acting(tracker, caller, _time_text(body, "record"))
        workspace_id = _time_scope(caller, _time_text(body, "project"))
        project_requests.effect()
        result = tracker.release_hold(acting["person"], workspace_id, at=tracker.now())
        return _time_result(result, acting, caller)

    @app.patch("/api/time/current", dependencies=guard)
    def time_update(body: Optional[dict] = None, caller: Caller = Depends(require_secret)) -> dict:
        """Edit the running timer's client, title or handler fields (D8)."""
        project_requests.preflight()
        body = body or {}
        tracker = _time_tracker(caller)
        acting = _time_acting(tracker, caller, _time_text(body, "record"))
        values = _time_values(body)
        base = body.get("base")
        if base is not None:
            if not isinstance(base, dict) or not isinstance(base.get("fields", {}), dict):
                raise TimeRefusal(400, "time_invalid",
                                  "base must be an object of the values the form loaded.")
            base = {**_time_values(base), "fields": base.get("fields") or {}}
        if caller.is_assistant:
            running = tracker.status(acting["person"])["running"]
            if running is not None:
                _time_scope(caller, running["workspace_id"])
        project_requests.effect()
        result = tracker.update_running(acting["person"], base=base, by_person=_acts_as_person(caller),
                                        **values)
        if result.ok and result.timer is not None:
            _count_action(caller, "time_edit", may_start=False, workspace_id=result.timer.workspace_id)
        return _time_result(result, acting, caller)

    @app.put("/api/time/auto", dependencies=guard)
    def time_auto(body: Optional[dict] = None, caller: Caller = Depends(require_secret)) -> dict:
        """Turn the acting person's automatic tracking on or off, until it is turned back (D4)."""
        project_requests.preflight()
        body = body or {}
        tracker = _time_tracker(caller)
        acting = _time_acting(tracker, caller, _time_text(body, "record"))
        on = body.get("on")
        if not isinstance(on, bool):
            raise TimeRefusal(400, "time_invalid", "on must be true or false.")
        project_requests.effect()
        result = tracker.set_automatic(acting["person"], on)
        payload = _time_result(result, acting, caller)
        payload["automatic"] = tracker.status(acting["person"])["automatic"]
        return payload

    @app.get("/api/time/entries", dependencies=guard)
    def time_entries(
        start: Optional[str] = Query(default=None, alias="from"),
        end: Optional[str] = Query(default=None, alias="to"),
        project: Optional[str] = None, client: Optional[str] = None,
        handler: Optional[str] = None, status: Optional[str] = None,
        record: Optional[str] = None, caller: Caller = Depends(require_secret),
    ) -> dict:
        """The acting person's entries with their stage and ledger status (D18)."""
        tracker = _time_tracker(caller)
        acting = _time_acting(tracker, caller, record)
        try:
            filters = timetrack_entries.Filters.parse(
                start=start, end=end, project=project, client=client, handler=handler,
                status=status)
        except ValueError as exc:
            raise TimeRefusal(400, "time_invalid_filter", str(exc)) from exc
        if caller.is_assistant:
            home = _time_scope(caller, None)
            if filters.project not in (None, home, projects.project_key(home)):
                raise TimeRefusal(403, "time_other_project",
                                  "An assistant reads time only on its own project.")
            filters = replace(filters, project=home)
        return {**timetrack_entries.entries(tracker.config, tracker, acting["person"], filters),
                "acting": acting}


    # --- time-tracking settings (issue #668, docs/TIME-TRACKING.md#settings) ---
    #
    # The registry and the platform-wide defaults are the operator's; an
    # assistant maps only the person who asked (time/me) and sets its own
    # project. Every write applies to the running tracking at once.

    def _time_operator_only(caller: Caller, what: str) -> None:
        if caller.kind != CALLER_OPERATOR:
            raise TimeRefusal(403, "time_settings_operator_only",
                              f"{what} is for the operator: Platform settings → Time tracking, or "
                              "lmer-ctl with the shared secret.")

    def _time_write(compute: Callable[[dict], dict], caller: Caller) -> None:
        """``mutate_stored``; every refusal it raises means nothing was written."""
        try:
            mutate_stored(compute)
        except time_settings.SettingsRefused as exc:
            problems = _time_problems(caller, exc.problems)
            message = "; ".join(problems) if exc.problems else exc.message
            raise TimeRefusal(exc.status, exc.code, message, problems=problems) from exc
        except ConfigError as exc:
            raise TimeRefusal(400, "time_settings_invalid", str(exc)) from exc
        except StoreError as exc:
            raise _unreadable_config(exc) from exc

    def _time_store(compute: Callable[[dict], dict], caller: Caller) -> dict:
        _time_write(compute, caller)
        return _time_settings_reply(caller, applied=_time_apply())

    def _time_apply() -> str:
        """Hand the stored change to the running tracking; ``restart`` when this
        app runs without one (an embedding with no daemon behind it). The file is
        read under the tracking's lock, so two writes cannot apply out of order."""
        tracking = timetrack_live.get_tracking()
        if tracking is None:
            return "restart"
        return tracking.reload(load_config)

    def _time_settings_reply(caller: Caller, **extra) -> dict:
        fresh = load_config()
        try:
            stored = read_json(config_path())
        except StoreError as exc:
            raise _unreadable_config(exc) from exc
        stored = stored if isinstance(stored, dict) else {}
        reply = time_settings.view(fresh, stored)
        defaults = reply["defaults"]["idle_grace_minutes"]["value"]
        reply["projects"] = [
            {"workspace_id": row["id"], "name": row["name"],
             "idle_grace_minutes": row["settings"].get("time_idle_grace_minutes"),
             "effective_idle_grace_minutes": row["settings"].get("time_idle_grace_minutes") or defaults}
            for row in projects.listing(archived=False)
        ]
        activity = timetrack_activity.get_activity()
        reply["unmapped"] = activity.unmapped_identities() if activity is not None else []
        tracking = timetrack_live.get_tracking()
        reply["tracking"]["live"] = tracking is not None and tracking.running
        if caller.kind != CALLER_OPERATOR:
            # P14: other projects, and other people's ids, are the operator's to read.
            home = projects.session_home(caller.session_id) if caller.is_assistant else None
            reply.update(people=[], unmapped=[],
                         projects=[row for row in reply["projects"] if row["workspace_id"] == home])
            reply["tracking"]["problems"] = _time_problems(caller, reply["tracking"]["problems"])
        return {**reply, **extra}

    @app.get("/api/time/settings", dependencies=guard)
    def time_settings_read(caller: Caller = Depends(require_secret)) -> dict:
        """The registry, the switch and the platform-wide time defaults, with where each came from."""
        return _time_settings_reply(caller)

    enrollments = totp.Enrollments()

    def _forget_person(key: str) -> None:
        """What a removed person, or a reused key, leaves behind (#754): grants, a
        pending or saved one-time code, an open host unlock, and run limits (#764)."""
        grants.remove_person(key)
        run_limits.remove_person(key)
        enrollments.cancel(key)
        with contextlib.suppress(totp.TotpError):  # not a person key: nothing was saved under it
            totp.remove(key)
        host_unlock.forget(key)

    @app.post("/api/time/people", dependencies=guard)
    def time_person_add(body: Optional[dict] = None, caller: Caller = Depends(require_secret)) -> dict:
        _time_operator_only(caller, "Adding a person")
        return _time_store(_adding(body), caller)

    @app.patch("/api/time/people/{key}", dependencies=guard)
    def time_person_edit(key: str, body: Optional[dict] = None,
                         caller: Caller = Depends(require_secret)) -> dict:
        _time_operator_only(caller, "Editing a person")
        return _time_store(lambda current: time_settings.edit_person(current, key, body or {}), caller)

    @app.delete("/api/time/people/{key}", dependencies=guard)
    def time_person_remove(key: str, caller: Caller = Depends(require_secret)) -> dict:
        _time_operator_only(caller, "Removing a person")
        reply = _time_store(lambda current: time_settings.remove_person(current, key), caller)
        _forget_person(key)
        return reply

    # --- people and grants (issue #754, docs/PEOPLE-AND-GRANTS.md) ---
    #
    # Read by the operator and by Ratchet, which explains them; written by the
    # operator credential only, whatever scopes a chat request carries (G7).

    def _access_operator_only(caller: Caller, what: str) -> None:
        if caller.kind != CALLER_OPERATOR:
            raise TimeRefusal(403, "access_operator_only",
                              f"{what} is for the operator: Platform settings → People and access. "
                              "People and grants never change through chat.")

    def _adding(body: Optional[dict]) -> Callable[[dict], dict]:
        """The add's ``config.json`` compute. Once :func:`time_settings.add_person`
        has passed its duplicate check against the stored list, the key is nobody's,
        so any grants under it were left by an earlier person (a hand edit leaves
        them) and go before the person is written: a later failure leaves no new
        identity holding them, and a listed key never reaches the drop."""
        def compute(current: dict) -> dict:
            changes = time_settings.add_person(current, body)
            key = (body or {}).get("key")
            if isinstance(key, str) and key.strip():
                _forget_person(key.strip())
            return changes
        return compute

    def _access_reply(home: Optional[str] = None, *, everything: bool = True) -> dict:
        """The access view; for an assistant (*everything* false), only the grants
        that reach its own project *home*, and nobody's transport ids."""
        config = load_config()
        registry = Registry.for_access(config)
        listed = grants.listing()
        stopped = set(host_unlock.stopped_people()) if projects.enabled() else set()
        limits, live_runs = run_limits.all_limits(), run_limits.live_counts() if everything else {}
        people_rows = [{"key": person.key, "name": person.name, "slack": list(person.slack),
                        "matrix": list(person.matrix), "track_time": person.track_time,
                        "totp": totp.enrolled(person.key),
                        "host_stopped": person.key in stopped,
                        "limits": limits.get(person.key) or {"per_channel": None, "total": None},
                        "live_runs": live_runs.get(person.key, 0)}
                       for person in registry.persons]
        problems = list(registry.problems)
        if not everything:
            listed = [grant for grant in listed if grant["place"] == grants.PLACE_ANY or grant["project_id"] == home]
            keys = {grant["person"] for grant in listed}
            people_rows = [{**row, "slack": [], "matrix": [], "totp": False, "host_stopped": False, "live_runs": None}
                           for row in people_rows if row["key"] in keys]
            problems = ["the people list in config.json has a problem; the operator sees it"] if problems else []
        return {
            "projects_mode": projects.enabled(),
            "grants_active": grants.active(),
            # Whom the operator credential acts for; their tracking cannot be turned off (#777).
            "default_person": parse_registry(config.people, config.default_person)[1]
            if everything and not problems else None,
            "people": people_rows,
            "people_problems": problems,
            "grants": listed,
            # A people list with a problem lists nobody; its grants are not orphans.
            "orphaned_grants": [grant["id"] for grant in listed
                                if grant["person"] not in {row["key"] for row in people_rows}]
            if everything and not problems else [],
            "env_lists": grants.env_lists(),
        }

    @app.post("/api/access/poster", dependencies=guard)
    def access_poster(body: Optional[dict] = None, caller: Caller = Depends(require_secret)) -> dict:
        """Who a human post in a connected thread is, and what it carries (#754 slice 3).

        For the connectors: ``active`` is whether grants decide; ``person`` the
        registry key behind *sender*; ``scopes`` what their grants give in the
        run's own project from this conversation; ``open`` whether the
        connection relays people without a grant. Without a *session* (a run
        launched from a shell) grants do not decide.
        """
        if caller.kind != CALLER_OPERATOR:
            # The connectors ask with the host's secret; nobody else learns who holds grants.
            raise TimeRefusal(403, "access_operator_only", "Only this host's connectors ask who a thread's poster is.")
        body = body or {}
        transport, sender = body.get("transport"), body.get("sender")
        conversation, root, session = body.get("conversation"), body.get("root"), body.get("session")
        if not all(isinstance(value, str) and value for value in (transport, sender, conversation, root)):
            raise TimeRefusal(400, "access_poster_invalid", "transport, sender, conversation and root are needed.")
        if not isinstance(session, str) or not session or not grants.active():
            # No platform session is a shell-launched run: grants do not apply to it (#754).
            return {"active": False, "person": None, "scopes": [], "open": False}
        try:
            home = projects.session_home(session)
            known = home is not None or read_session(session) is not None
        except RegistryError:
            known = False
        if not known:
            # Not 404, which a connector reads as a daemon from before grants. A
            # guess at the run's project could hand out another project's grants.
            raise TimeRefusal(409, "access_poster_session_unknown",
                              "This daemon has no session by that id; the post waits.")
        person = Registry.for_access(load_config()).person_for_sender(transport, sender)
        home = home or projects.GENERAL
        held = grants.scopes_in_thread(person, transport, conversation, home) if person else ()
        return {"active": True, "person": person, "scopes": list(held),
                "open": open_threads.is_open(session, open_threads.thread_key(transport, conversation, root))}

    @app.get("/api/access", dependencies=guard)
    def access_read(caller: Caller = Depends(require_secret)) -> dict:
        """People, grants, and what the host allow lists still decide."""
        if caller.kind == CALLER_OPERATOR:
            return _access_reply()
        if caller.is_assistant:
            return _access_reply(projects.session_home(caller.session_id), everything=False)
        raise TimeRefusal(403, "access_operator_only", "People and grants are read by the operator and the assistant.")

    @app.post("/api/people/lookup", dependencies=guard)
    def people_lookup_route(body: Optional[dict] = None, caller: Caller = Depends(require_secret)) -> dict:
        """The account a Slack handle or id, or an MXID, names, as the transport confirms it."""
        _access_operator_only(caller, "Looking up an account")
        body = body or {}
        try:
            return {"account": people_lookup.lookup(body.get("transport"), body.get("query")).to_dict()}
        except people_lookup.LookupRefused as exc:
            raise TimeRefusal(exc.status, f"lookup_{exc.code}", str(exc)) from exc
        except ThreadError as exc:
            raise TimeRefusal(exc.status, "lookup_unavailable", str(exc)) from exc

    @app.post("/api/people", dependencies=guard)
    def people_add(body: Optional[dict] = None, caller: Caller = Depends(require_secret)) -> dict:
        _access_operator_only(caller, "Adding a person")
        _time_write(_adding(body), caller)
        _time_apply()
        return _access_reply()

    @app.patch("/api/people/{key}", dependencies=guard)
    def people_edit(key: str, body: Optional[dict] = None, caller: Caller = Depends(require_secret)) -> dict:
        _access_operator_only(caller, "Editing a person")
        _time_write(lambda current: time_settings.edit_person(current, key, body or {}), caller)
        _time_apply()
        return _access_reply()

    @app.delete("/api/people/{key}", dependencies=guard)
    def people_remove(key: str, caller: Caller = Depends(require_secret)) -> dict:
        _access_operator_only(caller, "Removing a person")
        _time_write(lambda current: time_settings.remove_person(current, key), caller)
        _time_apply()
        _forget_person(key)
        return _access_reply()

    @app.get("/api/access/audit", dependencies=guard)
    def access_audit(caller: Caller = Depends(require_secret)) -> dict:
        """Unlocks, locks, lapses, wrong codes and stops of ``host``, newest first (#754 slice 4)."""
        _access_operator_only(caller, "Reading the host audit")
        return {"rows": host_unlock.audit_rows() if projects.enabled() else []}

    def _enrolling(key: str, caller: Caller):
        """The registered person *key* is, for the operator's TOTP enrollment."""
        _access_operator_only(caller, "Enrolling a one-time code")
        person = next((person for person in Registry.for_access(load_config()).persons if person.key == key), None)
        if person is None:
            raise TimeRefusal(404, "totp_person_unknown", f"{key!r} is not in the people list.")
        return person

    @app.post("/api/people/{key}/totp", dependencies=guard)
    def people_totp(key: str, body: Optional[dict] = None, caller: Caller = Depends(require_secret)) -> dict:
        """Enroll *key* for the ``host`` unlock (#754 slice 4): an empty body
        begins with a fresh secret, ``{"code": …}`` confirms and saves it."""
        _enrolling(key, caller)
        body = body or {}
        try:
            if "code" not in body:
                return {"enrollment": enrollments.begin(key, f"{key}@lmer")}
            replacing = totp.enrolled(key)
            enrollments.confirm(key, body.get("code"))
        except totp.TotpError as exc:
            raise TimeRefusal(exc.status, exc.code, str(exc)) from exc
        if replacing:
            host_unlock.end(key, "ended_code_replaced")
        return _access_reply()

    @app.delete("/api/people/{key}/totp", dependencies=guard)
    def people_totp_remove(key: str, caller: Caller = Depends(require_secret)) -> dict:
        _enrolling(key, caller)
        enrollments.cancel(key)
        totp.remove(key)
        host_unlock.end(key, "ended_code_removed")
        return _access_reply()

    @app.delete("/api/people/{key}/host-stop", dependencies=guard)
    def people_host_stop_clear(key: str, caller: Caller = Depends(require_secret)) -> dict:
        """The operator clears a wrong-code stop on *key*'s host codes (#754, spec section 9)."""
        _access_operator_only(caller, "Clearing a host code stop")
        if not projects.enabled() or not host_unlock.clear_stop(key):
            raise TimeRefusal(404, "host_stop_none", f"{key!r} has no host code stop to clear.")
        return _access_reply()

    @app.put("/api/people/{key}/limits", dependencies=guard)
    def people_limits(key: str, body: Optional[dict] = None, caller: Caller = Depends(require_secret)) -> dict:
        """Set *key*'s run limits (#764): ``{per_channel, total}``, each a whole
        number or ``null`` for no limit; both ``null`` clears them."""
        _access_operator_only(caller, "Setting run limits")
        known = [person.key for person in Registry.for_access(load_config()).persons]
        run_limits.set_limits(key, body or {}, known=known)
        return _access_reply()

    @app.post("/api/grants", dependencies=guard)
    def grant_add(body: Optional[dict] = None, caller: Caller = Depends(require_secret)) -> dict:
        _access_operator_only(caller, "Granting access")
        body = body or {}
        known = [person.key for person in Registry.for_access(load_config()).persons]
        try:
            grants.add(body.get("person"), body.get("place"), body.get("scopes"),
                       channel=body.get("channel"), known=known)
        except ThreadError as exc:
            raise TimeRefusal(exc.status, "grant_channel_unresolved", str(exc)) from exc
        return _access_reply()

    @app.patch("/api/grants/{grant_id}", dependencies=guard)
    def grant_edit(grant_id: int, body: Optional[dict] = None, caller: Caller = Depends(require_secret)) -> dict:
        _access_operator_only(caller, "Changing a grant")
        _host_left(grants.update(grant_id, (body or {}).get("scopes"))["person"])
        return _access_reply()

    @app.delete("/api/grants/{grant_id}", dependencies=guard)
    def grant_remove(grant_id: int, caller: Caller = Depends(require_secret)) -> dict:
        _access_operator_only(caller, "Removing a grant")
        _host_left(grants.remove(grant_id))
        return _access_reply()

    def _host_left(person: str) -> None:
        """A grant change that leaves *person* without ``host`` ends their unlock."""
        if not grants.holds(person, host_unlock.SCOPE_HOST):
            host_unlock.end(person, "ended_no_host")

    @app.patch("/api/time/defaults", dependencies=guard)
    def time_defaults(body: Optional[dict] = None, caller: Caller = Depends(require_secret)) -> dict:
        _time_operator_only(caller, "Changing the platform-wide time settings")
        return _time_store(lambda current: time_settings.patch_defaults(current, body or {}), caller)

    def _asker_identity(caller: Caller, record: Optional[str], *, writing: bool) -> tuple:
        """``(transport, raw_id)`` of the human an assistant is acting for, mapped or not.

        A write needs a delivered conversation request: only its sender is known
        to have asked, and a thread holds other people's records.
        """
        if not caller.is_assistant:
            raise TimeRefusal(403, "time_settings_assistant_only",
                              "time/me maps the person an assistant is talking to; the operator "
                              "edits people in Platform settings → Time tracking.")
        if not caller.session_id:
            raise TimeRefusal(403, "time_no_session",
                              "This assistant credential names no session, so no record says who asked.")
        hub = _require_hub()
        binding = project_api.capture()
        request_id = binding.get("request_id")
        if not request_id and binding.get("workspace_id"):
            request_id = project_requests.bound(binding["workspace_id"])
        handled = project_requests.get(request_id) if request_id and _handling(request_id, caller.session_id) else None
        if writing and handled is None:
            raise TimeRefusal(403, "time_no_request",
                              "No conversation request names who asked, so this assistant cannot list "
                              "or rename anyone; the operator does it in Platform settings → Time tracking.")
        if record is not None:
            message = next((event.message for event in _session_events(hub, caller.session_id)
                            if event.message.get("id") == record), None)
            if message is None:
                raise TimeRefusal(403, "time_record_foreign",
                                  f"record {record} is not on this assistant's session.")
            if message.get("kind") not in _HUMAN_KINDS:
                raise TimeRefusal(422, "time_record_not_human",
                                  f"record {record} is not a human's message or answer.")
            identity = people_identity(message)
            if handled is not None and identity != (handled["transport"], handled["sender"]):
                raise TimeRefusal(403, "time_record_not_asker",
                                  f"record {record} is not from the person whose request this is.")
        else:
            if handled is not None:
                identity = (handled["transport"], handled["sender"])
            else:
                identity = None
                for event in _session_events(hub, caller.session_id):
                    if event.message.get("kind") in _HUMAN_KINDS and people_identity(event.message):
                        identity = people_identity(event.message)
        if identity is None:
            raise TimeRefusal(422, "time_no_record",
                              "No human message on this assistant's session says who asked; "
                              "pass the record that carried the request.")
        if identity[0] not in ("slack", "matrix"):
            raise TimeRefusal(422, "time_settings_web_chat",
                              "The web chat acts for default_person; set it in Platform settings → "
                              "Time tracking.")
        return identity

    @app.post("/api/time/me", dependencies=guard)
    def time_me(body: Optional[dict] = None, caller: Caller = Depends(require_secret)) -> dict:
        """List the person an assistant is talking to, or rename them (docs/TIME-TRACKING.md#settings)."""
        project_requests.preflight()
        body = body or {}
        outcome = {}

        def compute(current: dict) -> dict:
            changes, person, created = time_settings.map_identity(current, identity, key=key, name=name)
            outcome.update(person=person, created=created)
            if changes:
                project_requests.effect()
            return changes

        try:
            key, name = _time_text(body, "key"), _time_text(body, "name")
            identity = _asker_identity(caller, _time_text(body, "record"),
                                       writing=key is not None or name is not None)
            time_registry = Registry.not_tracked(load_config())
            untracked = time_registry.untracked_sender(*identity)
            if untracked is not None:
                raise not_tracked(time_registry, untracked)
            if (key is not None or name is not None) and grants.active():
                # Who an id belongs to decides whose grants it carries (#754):
                # past renaming the asker's own entry, that is the operator's.
                held = Registry.for_access(load_config()).person_for_sender(*identity)
                if held is None or key not in (None, held):
                    raise TimeRefusal(403, "access_operator_only",
                                      "Once grants are active, only the operator maps a Slack or Matrix id to a "
                                      "person: Platform settings → People and access.")
            _time_write(compute, caller)
        except TimeRefusal:
            project_requests.refused_before_effect()
            raise
        reply = _time_settings_reply(caller, applied=_time_apply())
        return {**reply, "person": outcome["person"], "created": outcome["created"],
                "identity": f"{identity[0]}:{identity[1]}"}

    @app.patch("/api/time/project", dependencies=guard)
    def time_project(body: Optional[dict] = None, caller: Caller = Depends(require_secret)) -> dict:
        """A project's time settings: an assistant's own project, any one for the operator."""
        if caller.kind != CALLER_OPERATOR and not caller.is_assistant:
            raise TimeRefusal(403, "time_caller_refused",
                              f"A {caller.kind} credential cannot change a project's time settings.")
        project_requests.preflight()
        body = body or {}
        named = {"handler": "time_handler", "clients": "time_clients",
                 "idle_grace_minutes": "time_idle_grace_minutes", "project_key": "time_project_key"}
        unknown = set(body) - set(named) - {"project", "record"}
        if unknown:
            raise TimeRefusal(400, "time_invalid",
                              f"unknown project time setting(s) {', '.join(sorted(unknown))}: "
                              f"expected {', '.join(named)}")
        workspace_id = _time_scope(caller, _time_text(body, "project"))
        if not workspace_id:
            raise TimeRefusal(400, "time_project_required", "Name the project: project is its workspace id.")
        _refuse_untracked_asker(caller, _time_text(body, "record"))
        changes = {named[key]: (None if value == "" else value)
                   for key, value in body.items() if key in named}
        if not changes:
            raise TimeRefusal(400, "time_invalid", f"name at least one of {', '.join(named)}.")
        if "time_project_key" in changes and changes["time_project_key"] is None:
            raise TimeRefusal(400, "time_invalid", "A project key cannot be cleared; name the key to use.")
        try:
            # Read and written under the projects lock, so a settings form saving the
            # whole map at the same time cannot drop this change, or this one its.
            with projects.operation():
                current = projects.get(workspace_id, active=True)
                projects.validate_time_settings(changes)
                project_requests.effect()
                row = projects.update(workspace_id, {"settings": {**current["settings"], **changes}})
        except projects.ProjectError as exc:
            # Raised inside projects.update's transaction, so nothing was written.
            project_requests.refused_before_effect()
            raise TimeRefusal(getattr(exc, "status", 400) or 400,
                              getattr(exc, "code", None) or "time_invalid", str(exc)) from exc
        settings = row["settings"]
        _count_action(caller, "housekeeping", may_start=False, workspace_id=workspace_id)
        return {"workspace_id": workspace_id, "project_key": projects.project_key(workspace_id),
                **{key: settings.get(field) for key, field in named.items() if key != "project_key"}}

    @app.post("/api/time/handlers/check", dependencies=guard)
    def time_handler_check(body: Optional[dict] = None) -> dict:
        """Parse a handler definition with this daemon's parser, before it is pushed."""
        project_requests.preflight()
        body = body or {}
        name, text = body.get("name"), body.get("text")
        if not isinstance(text, str) or not isinstance(name, str) or not name.strip():
            raise TimeRefusal(400, "time_invalid",
                              "send name (the file name without .yaml) and text (its contents).")
        if name.strip() == DEFAULT_HANDLER:
            return {"ok": False, "handler": None,
                    "problems": ["timesheet is the built-in handler and cannot be defined"]}
        handler, problems = parse_handler(text, path=f"{name.strip()}.yaml")
        return {"ok": handler is not None, "handler": _time_handler(handler) if handler else None,
                "problems": problems}

    @app.get("/api/settings", dependencies=guard)
    def platform_settings() -> dict:
        with project_scope.bound(None):
            return {**_assistant_config_reply(), "max_live_assistants": projects.limit(),
                    "max_concurrent_sessions": projects.worker_limit(config.max_concurrent_sessions),
                    **fleet_group_settings()}

    @app.post("/api/settings", dependencies=guard)
    def set_platform_settings(body: dict) -> dict:
        with project_scope.bound(None):
            changes = {}
            if "fleet_groups" in body:
                try:
                    changes["fleet_groups"] = validate_fleet_groups(body["fleet_groups"])
                except ConfigError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
            _write_assistant_settings({key: value for key, value in body.items() if key != "fleet_groups"}, changes)
            return platform_settings()

    def _harness_auth_operator_only(caller: Caller) -> None:
        # In the handler, not only in project_api.resolve_binding: that refusal
        # runs only in projects mode, and a login saved here becomes the
        # credential every session on the host runs under — so an assistant
        # (prompt-injectable) or connector credential must never reach it.
        if caller.kind != CALLER_OPERATOR:
            raise harness_auth.HarnessAuthError(
                403,
                "operator_only",
                "Managing harness accounts is for the operator; this credential cannot use it.",
            )

    @app.get("/api/harness-auth", dependencies=guard)
    def list_harness_auth(caller: Caller = Depends(require_secret)) -> dict:
        _harness_auth_operator_only(caller)
        return {"harnesses": auth_manager.list_statuses()}

    @app.post("/api/harness-auth/{harness}/start", dependencies=guard)
    def start_harness_auth(
        harness: str,
        body: Optional[dict] = Body(default=None),
        caller: Caller = Depends(require_secret),
    ) -> dict:
        _harness_auth_operator_only(caller)
        payload = body if isinstance(body, dict) else {}
        mode = payload.get("mode", "auto")
        if not isinstance(mode, str):
            raise harness_auth.HarnessAuthError(
                400, "invalid_mode", "mode must be a string."
            )
        return auth_manager.start_flow(harness, mode=mode)

    @app.get("/api/harness-auth/{harness}/flows/{flow_id}", dependencies=guard)
    def get_harness_auth_flow(
        harness: str, flow_id: str, caller: Caller = Depends(require_secret)
    ) -> dict:
        _harness_auth_operator_only(caller)
        return auth_manager.get_flow(harness, flow_id)

    @app.post("/api/harness-auth/{harness}/flows/{flow_id}/code", dependencies=guard)
    def submit_harness_auth_code(
        harness: str,
        flow_id: str,
        body: dict = Body(...),
        caller: Caller = Depends(require_secret),
    ) -> dict:
        _harness_auth_operator_only(caller)
        if not isinstance(body, dict):
            raise harness_auth.HarnessAuthError(
                400, "invalid_code", "Request body must be a JSON object."
            )
        return auth_manager.submit_code(harness, flow_id, body.get("code"))

    @app.delete("/api/harness-auth/{harness}/flows/{flow_id}", dependencies=guard)
    def cancel_harness_auth_flow(
        harness: str, flow_id: str, caller: Caller = Depends(require_secret)
    ) -> dict:
        _harness_auth_operator_only(caller)
        return auth_manager.cancel_flow(harness, flow_id)

    @app.post("/api/harness-auth/{harness}/logout", dependencies=guard)
    def logout_harness_auth(
        harness: str, caller: Caller = Depends(require_secret)
    ) -> dict:
        _harness_auth_operator_only(caller)
        return auth_manager.logout(harness)

    async def _request_state(request: Request):
        # async so it costs no pool thread: /api/health must not need one.
        return request.state

    # The same late binding as require_secret: Request is imported in this
    # function, so the string annotation would not resolve.
    _request_state.__annotations__["request"] = Request

    def _health_access() -> dict:
        """Health's small share of the access view (#754): whether grants decide,
        and once they do, the set lists left deciding DMs only. The full view is
        ``GET /api/access``; liveness must not fail on the projects database."""
        try:
            active = grants.active()
        except (sqlite3.Error, OSError, projects.ProjectError) as exc:
            logger.warning("platform_health_access_unreadable error=%s", exc)
            return {"grants_active": "unknown"}
        if not active:
            return {"grants_active": False}
        try:
            stopped = host_unlock.stopped_people()
        except (sqlite3.Error, OSError, projects.ProjectError) as exc:
            logger.warning("platform_health_host_stops_unreadable error=%s", exc)
            stopped = []
        return {"grants_active": True, "dm_only": [row["name"] for row in grants.env_lists(on=True)
                                                   if row["set"] and row["status"] == grants.ENV_DM_ONLY],
                # People whose host codes are stopped until the operator clears it (#754).
                "host_stopped": stopped}

    def _health_body() -> dict:
        nonlocal started_ui
        status = mirror_status(config)
        serving_ui = bundle_fingerprint()
        if adopt_ui and started_ui is None:
            started_ui = serving_ui
        return {
            "ok": True,
            "schema": SCHEMA_VERSION,
            "at": utc_now_iso(),
            "bind": config.base_url,
            "ingress": ingress_status.snapshot(),
            "access": _health_access(),
            "ui": {"stale": bool(started_ui and serving_ui and serving_ui != started_ui)},
            "mirror": {
                "present": status.present,
                "healthy": status.healthy,
                "last_pull_at": status.last_pull_at,
            },
        }

    @app.get("/api/health", dependencies=[Depends(require_secret_for_health)])
    async def health(request_state=Depends(_request_state)) -> dict:
        """Cheap liveness — deliberately does not pull the mirror.

        Health checks run often; making one depend on a network fetch would turn
        a slow remote into a false "unhealthy".

        ``ok`` is liveness and nothing more. ``load`` is what the process is
        doing — requests still waiting, loop lag, pool use, the state build, the
        project supervisor's cadence, the projects database's write-lock wait —
        and ``degraded``/``degraded_reasons`` read it (#561), so a daemon whose
        other routes have wedged can no longer answer here looking idle.

        Nothing on this route needs the handlers' threadpool or the control
        limiter (#561): its authentication, binding and file reads run on its
        own small limiter and the load numbers are read on the loop, so a full
        pool, or every binding thread blocked, is reported here instead of
        making health time out.
        """
        body = await anyio.to_thread.run_sync(_health_body, limiter=health_threads)
        return {**body, **_load_report(exclude=getattr(request_state, load.IN_FLIGHT_KEY, None))}

    def _load_report(*, exclude=None) -> dict:
        """What the process is doing now (#561): ``load``, ``degraded``, why.

        *exclude* is the asking request's own ledger key: a health call is
        itself in flight while it answers, and must not report itself.
        """
        current = {
            "requests": in_flight.snapshot(exclude=exclude),
            **monitor.snapshot(),
            "state_build": {**load.BUILDS.snapshot(), "flight": flights.snapshot()},
            "reconcile": load.RECONCILE.snapshot(),
            "db_write_wait": load.DB_WRITE_WAIT.snapshot(),
        }
        reasons = load.assess(current)
        return {"load": current, "degraded": bool(reasons), "degraded_reasons": reasons}

    @app.get("/api/state", dependencies=guard)
    def state(request_state=Depends(_request_state)) -> dict:
        """The fleet view, from a build this request shares when it may (#561).

        The pull stays per request and outside the shared build: only the
        request that wins the pull throttle waits on ``git fetch``, never the
        requests that join its build. Past the join deadline the answer is a 503
        with ``Retry-After``, which nothing was changed by.
        """
        status = _pull_for_request()
        # A status without a head (none yet, or a stand-in) never matches a
        # build that has one, so it only ever joins a headless build.
        head = getattr(status, "head_sha", None)
        try:
            payload, stages = flights.get(project_scope.current(), head, _shared_build(status))
        except state_flight.FlightTimeout as exc:
            raise HTTPException(
                status_code=503,
                detail=_busy_detail(f"The fleet view is busy ({exc}).", retryable=True,
                                    advice="Nothing was changed; retry the request."),
                headers={"Retry-After": STATE_RETRY_AFTER_SECONDS},
            ) from exc
        # Read by the slow-request log: which stage the time went to.
        request_state.timings = stages
        return project_api.annotate(payload, workspace_id=project_scope.current()) if projects.enabled() else payload

    @app.post("/api/rescan", dependencies=guard)
    def rescan() -> dict:
        """Re-read from ground truth, skipping the pull throttle."""
        payload = builder(config, force_pull=True)
        return project_api.annotate(payload, workspace_id=project_scope.current()) if projects.enabled() else payload

    @app.get("/api/spawn-options", dependencies=guard)
    def spawn_options(
        target: str = Query(default=""),
        repo_url: Optional[str] = Query(default=None),
    ) -> dict:
        """Taskdefs, presets and provider models this host can see, for the
        spawn form's selects.

        Behind the guard like everything else: preset names are the operator's
        configuration, and the taskdef list is a description of this machine.
        ``models`` maps each configured pi provider to the model ids it
        currently advertises (issue #490), so a spawn form can offer a model
        that exists; an unreachable provider costs only its own row.

        ``target`` and ``repo_url`` are the spawn being composed. They are what
        lets the work repo's *project* taskdef tier appear — it is filed under the
        run's host and project, which nothing knows until the form has a
        repository (T73) — so a client that re-asks as those fields settle gets a
        menu for the spawn it is about to make. Both are optional and neither is
        validated here: an unparseable one costs the project tier, never the
        answer.

        Always 200, even when it can enumerate nothing — see
        :func:`discover_spawn_options`. A client is expected to use both lists as
        *completions* and to keep sending whatever the operator actually typed.
        """
        return discover_spawn_options(config, target=target, repo_url=repo_url)

    @app.post("/api/sessions", dependencies=guard, status_code=201)
    def create_session(body: dict, caller: Caller = Depends(require_secret)) -> dict:
        """Spawn a session and start tracking its run.

        Returns 429 at the concurrency cap rather than queueing: the queue that
        makes waiting graceful is still unbuilt, and silently dropping a spawn
        request would be worse than refusing it with the numbers. Service slots
        exist (issue #245) — a spawn naming an occupied one is refused here with
        a 409, not queued.

        A 201 can still carry a ``warning``: a spawn whose run could not be
        identified starts a perfectly healthy session that is never recorded, so
        the reply says so rather than leaving the caller to notice the row
        vanishing later (:func:`lmer_platform.spawn._untracked_run_warning`). A
        ``title`` that was refused is reported the same way and for the same
        reason — the session is already running by the time it is written.
        """
        project_requests.preflight()
        try:
            request = SpawnRequest(
                workspace_id=project_scope.current(),
                taskdef=body.get("taskdef") or "",
                target=body.get("target") or "",
                targets=body.get("targets"),
                # Threads the run should know about but not be connected to
                # (issue #414). Not a launch argument: nothing reaches the
                # container, and the daemon tells the run once its bus is up.
                references=body.get("references"),
                repo_url=body.get("repo_url"),
                # Typed fields, never appended to extra_args: the platform emits
                # each flag itself and records what it emitted, so a second
                # spelling in argv would beat the entry (see spawn._RESERVED_ARGS,
                # which refuses exactly that). Not coerced, so an unusable value
                # keeps its own refusal instead of arriving as ``None``.
                preset=body.get("preset"),
                agents=body.get("agents"),
                harness=body.get("harness"),
                model=body.get("model"),
                effort=body.get("effort"),
                session_metadata=body.get("session_metadata"),
                source_session_id=body.get("source_session_id"),
                allow_unsigned_source=body.get("allow_unsigned_source"),
                # Typed for the same reason as the fields above:
                # --allow-unlisted-push is reserved in extra_args, and the
                # platform's own allow-list check reads this field (#196).
                # Not coerced: a non-boolean is refused, never truthy-read.
                allow_unlisted_push=body.get("allow_unlisted_push", False),
                # Not a launch flag like the ones above it: the slot resolves
                # against ``config.slots`` and supplies the preset, which is why
                # naming both is refused rather than ordered (issue #245).
                slot=body.get("slot"),
                ports=body.get("ports") or 0,
                extra_args=tuple(body.get("extra_args") or ()),
                # The run's name in this fleet, and pointedly not part of the
                # invocation: no flag spells either of these and the child never
                # sees them. They are written after the run is tracked, by
                # :mod:`lmer_platform.meta` — the same write ``POST /api/runs/meta``
                # performs, so a spawn that names the run and an operator renaming
                # it afterwards go through one validation and one file.
                title=body.get("title"),
                description=body.get("description"),
                # `supervisor_scopes` since #603; the #594 name stays an alias.
                supervisor_authority=(
                    body["supervisor_scopes"] if body.get("supervisor_scopes") is not None
                    else body.get("supervisor_authority")
                ),
                supervisor_authority_capped=caller.kind != CALLER_OPERATOR,
            )
            result = spawn_session(config, request)
        # Before CapacityError, which it subclasses: the structured refusal names the runs (#764).
        except RunLimitReached as exc:
            raise HTTPException(status_code=429, detail=exc.refusal)
        except CapacityError as exc:
            raise HTTPException(status_code=429, detail=str(exc))
        # 409, and before SpawnError, which this subclasses: the request is well
        # formed and would work once the session holding that run stops. This route
        # derives the same run identity from the same taskdef and target as the
        # answer and resume routes, so it is one of the ways a second session for
        # one run used to be a plain API call away.
        except RunAlreadyLive as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        # Before SpawnError, and a 409 for the same reason as the clause above:
        # an occupied slot is a well-formed request that works once the holding
        # session ends. Unknown or unusable falls through to the 400 (#245).
        except SlotOccupied as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        # 409 for the third instance of the reason above: a thread has one live
        # session at a time (issue #413), so a target another run holds is a
        # request that works once that run lets it go. Nothing was started.
        #
        # A check the chat transport rate limited is a 503 with Retry-After
        # instead: the wait is the caller's (``lmer-ctl spawn`` resends), since
        # this route runs inside the project operation and sleeping here would
        # hold every other change. The receipt already says refused (the
        # preflight above), so a resend under the same request id goes through.
        # Its own code, because this route also answers the app-wide
        # ``state_busy`` 503, which may follow a launch and must not be resent.
        except ThreadHeld as exc:
            pause = rate_limit_pause(exc)
            if pause is not None:
                raise HTTPException(
                    status_code=503,
                    detail={"code": THREAD_CHECK_RATE_LIMITED, "message": str(exc), "retryable": True},
                    headers={"Retry-After": str(math.ceil(pause))},
                )
            raise HTTPException(status_code=409, detail=str(exc))
        except SpawnError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        _count_action(caller, "run_spawn", may_start=True, workspace_id=project_scope.current(),
                      session=result.session_id)
        return result.to_dict()

    # --- one session's terminal (spec D16, T16) ------------------------------
    #
    # Statuses come off the exception (session_io.SessionIOError.status) rather
    # than being decided per route, so a new failure mode arrives with a code
    # instead of falling through to a 500 with a traceback.

    @app.get("/api/sessions/{session_id}/log", dependencies=guard)
    def session_log(
        session_id: str,
        offset: int = 0,
        limit: int = Query(
            default=session_io.DEFAULT_LOG_LIMIT,
            ge=1,
            le=session_io.MAX_LOG_LIMIT,
        ),
        source: Optional[str] = None,
        caller: Caller = Depends(require_secret),
    ) -> dict:
        """Scrollback for one session — the terminal's history (spec D16).

        Works for a session that is dead, crashed, or long since forgotten by the
        registry: the PTY log outlives the container on purpose, and that is what
        makes a crash investigable. ``live`` says which case this is.

        A negative *offset* reads the last ``|offset|`` bytes, so a client can
        attach to the end of a huge log without first asking how big it is.

        ``detached`` is present when this log has a seam in it: the daemon that
        owned the session's host PTY was restarted, so everything after that
        point is the container's own output recovered over the control plane, and
        the host-side ``lmer`` output during the gap is not in the file and never
        will be (T36). A terminal replaying these bytes should be able to say so
        rather than presenting one continuous stream.

        ``source`` reads one of the session's two logs by name instead of the one
        that is canonical, and the reply always says which it served. It exists
        for one thing: the host-side launch of a session that records itself —
        the pull, the clone and lmer's own lines, printed before the container had
        a log to write into, and therefore behind the first byte of the log this
        route otherwise serves. Read-only and one file at a time; the offsets in
        the reply belong to the file named, so a cursor from a named read must not
        be handed back to the socket, which resolves the canonical log for itself.
        """
        try:
            chunk = session_io.read_log(
                session_id, offset=offset, limit=limit, source=source
            )
            live = session_io.session_is_live(session_id)
            detached = reattach.detached_record(read_session(session_id))
        except SessionIOError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        _note_check(caller, session_id=session_id)
        return {
            "session": session_id,
            "live": live,
            "detached": detached,
            **chunk.to_dict(),
        }

    def _refuse_untagged_typing(caller: Caller, session_id: str) -> None:
        """Keystrokes reach a worker with no tag, so the assistant could type a
        turn that looks stamped. Closed where the stamp means something: a
        worker whose effective level is above ``none`` (#594)."""
        level = _delegated_level(caller, session_id)
        if level is not None:
            raise HTTPException(
                status_code=403,
                detail=(
                    f"session {session_id} gives the assistant authority={level}, so the assistant "
                    "may not type into it untagged: send a message on its bus (lmer-ctl send)"
                ),
            )

    def _delegated_level(caller: Caller, session_id: str) -> Optional[str]:
        """The assistant's level on a worker, when it is above ``none``."""
        if not caller.is_assistant:
            return None
        # Keyed on the assistant, as spawn and lifecycle are: an entry that is
        # missing or unreadable is a worker, so it fails closed.
        entry = read_session(session_id) or {}
        if entry.get("kind") == ASSISTANT_KIND:
            return None
        grant = authority.for_session(session_id)
        return supervisor_scopes.stamp(grant) if grant else None

    def _refuse_command_arguments(caller: Caller, session_id: str, kind: str, text: str) -> None:
        """A command is typed untagged, and its arguments are free words: above
        ``none`` the assistant may send a bare :data:`_DELEGATED_COMMANDS` only (#594)."""
        if kind != comms.KIND_COMMAND or text.strip() in _DELEGATED_COMMANDS:
            return
        level = _delegated_level(caller, session_id)
        if level is not None:
            raise HTTPException(
                status_code=403,
                detail=(
                    f"session {session_id} gives the assistant authority={level}, so its only "
                    f"command is a bare {' or '.join(sorted(_DELEGATED_COMMANDS))}: send the words as a message"
                ),
            )

    def _require_send_now(caller: Caller, session_id: str) -> None:
        """Send-now steers a busy run (#783): the operator may; the assistant needs
        ``steer`` on a worker, like any steering message; nobody else may."""
        if caller.kind == CALLER_OPERATOR:
            return
        if not caller.is_assistant:
            raise HTTPException(status_code=403, detail="only the operator and the assistant may send now")
        entry = read_session(session_id) or {}
        if entry.get("kind") == ASSISTANT_KIND:
            return
        grant = authority.for_session(session_id)
        if "steer" not in grant:
            raise HTTPException(
                status_code=403,
                detail=(
                    f"session {session_id} does not grant the assistant steer "
                    f"(it grants {supervisor_scopes.stamp(grant)}), and send-now steers: "
                    "send it without --now, or take this to the operator"
                ),
            )

    def _declared_scope(caller: Caller, session_id: str, kind: str, value: object) -> tuple:
        """The scopes a comms post declares (``lmer-ctl send --scope``, #603).

        Only the assistant's messages declare one, and every scope declared must
        be granted: a refusal names it rather than stamping the message lower.
        """
        if value is None:
            return ()
        if not caller.is_assistant:
            raise HTTPException(status_code=400, detail="only the assistant's messages declare a scope")
        if kind != comms.KIND_MESSAGE:
            raise HTTPException(
                status_code=400, detail="only a message declares a scope; an answer takes its question's",
            )
        try:
            declared = supervisor_scopes.parse(value)
        except supervisor_scopes.ScopeError as exc:
            raise HTTPException(status_code=400, detail=f"scope: {exc}") from exc
        grant = authority.for_session(session_id)
        missing = [name for name in declared if name not in grant]
        if missing:
            raise HTTPException(
                status_code=403,
                detail=(
                    f"session {session_id} does not grant the assistant {', '.join(missing)} "
                    f"(it grants {supervisor_scopes.stamp(grant)}): only the operator can widen that, "
                    "so take this decision to them"
                ),
            )
        return declared

    @app.post("/api/sessions/{session_id}/input", dependencies=guard)
    def session_input(
        session_id: str, body: dict, caller: Caller = Depends(require_secret)
    ) -> dict:
        """Type into a running session, via its own control plane.

        This is the route that makes the platform an orchestrator rather than a
        dashboard: it is how a session that stopped to ask a question gets its
        answer. Failure is always an error status and never a 200 — see
        :func:`lmer_platform.session_io.send_input`.
        """
        data = body.get("data")
        if not isinstance(data, str):
            raise HTTPException(
                status_code=400,
                detail="input needs a string 'data' field (\"\" is allowed)",
            )
        # The steering form — prose meant for the agent, submitted — is a
        # message, and since #407 a message travels the bus. Converted here for
        # one release so an older lmer-ctl or UI bundle lands in the comms too;
        # the keystroke form (no Enter) stays a PTY write for good.
        hub = comms.ensure_hub()
        if (
            body.get("append_newline") and body.get("sanitize")
            and hub is not None and hub.supports(session_id)
        ):
            kind = comms.KIND_COMMAND if (
                body.get("preserve_slash_commands") and data.startswith("/")
                and caller.kind in comms.COMMAND_CALLERS
            ) else comms.KIND_MESSAGE
            _refuse_command_arguments(caller, session_id, kind, data)
            try:
                session_io.require_session(session_id)
                result = hub.post(
                    session_id, kind=kind, text=data.rstrip("\r\n"),
                    channel=caller.source_channel,
                    author=_author_of(caller, body.get("author")),
                    meta=_credential_meta(caller),
                    **_stamp_fields(caller, session_id, kind),
                )
            except SessionIOError as exc:
                raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
            except comms.CommsError as exc:
                raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
            relay = result.get("relay") or {}
            receipt = result.get("receipt") or {}
            _note_check(caller, session_id=session_id)
            return JSONResponse({
                "session": session_id,
                "bytes_written": relay.get("bytes_written"),
                "queued": bool(relay.get("queued")),
                "submit_confirmed": False,
                "note": (
                    "Accepted and queued for delivery, after startup submission if that is still pending. "
                    if relay.get("queued") else ""
                ) + _SUBMIT_VIA_BUS_NOTE,
                "submit_text": relay.get("submit_text"),
                "deprecated": True,
                "message_id": (result.get("message") or {}).get("id"),
                # §8.3: the reply keeps its shape, receipt included, so a client
                # that verified delivery before this change still can.
                "payload_sha256": receipt.get("payload_sha256"),
                "payload_length": receipt.get("payload_length"),
            }, headers={
                # §8.3, in the reply's own metadata rather than only in its body.
                "Deprecation": "true",
                "Link": f'</api/sessions/{session_id}/comms>; rel="successor-version"',
            })
        _refuse_untagged_typing(caller, session_id)
        try:
            reply = session_io.send_input(
                session_id, data,
                append_newline=bool(body.get("append_newline")),
                # Forwarded, never inferred: the flag says this is prose meant
                # to steer the session, which is a fact about the client and not
                # something this route can read off the payload. What is done
                # about it belongs to the session's own supervisor, the only
                # place that knows which harness is running.
                sanitize=bool(body.get("sanitize")),
                # ``lmer-ctl send`` deliberately carries live slash commands;
                # web chat omits this and keeps the full prose guard.
                preserve_slash_commands=bool(
                    body.get("preserve_slash_commands")
                ),
            )
        except SessionIOError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        # Typing into the session: no bus message carries it (issue #753).
        _count_typing(caller, session_id, data, body.get("append_newline"))
        answer = {"session": session_id, "bytes_written": reply.get("bytes_written")}
        # Only when Enter was asked for, and only from the control plane's own
        # answer: the supervisor writes the CR and cannot observe whether the TUI
        # took it as a submit, so the caller is told that rather than left to
        # read a 200 as "delivered and sent". A keystroke (append_newline off)
        # presses no Enter and so has nothing to be unsure about — no field.
        if "submit_confirmed" in reply:
            answer["submit_confirmed"] = reply.get("submit_confirmed")
            answer["note"] = reply.get("note")
        # The half of the delivery the supervisor *can* see: whether the harness was
        # observed taking the text before Enter was pressed (#210) — ``read``,
        # ``unread`` or ``unknown``, relayed as given rather than reduced to a flag,
        # since "not observed" is not "observed to have failed". Only forwarded when
        # the control plane reported it, so an older session image's reply keeps its
        # exact shape.
        if "submit_text" in reply:
            answer["submit_text"] = reply.get("submit_text")
        # The strongest form of "I have this run": a /followup follows a read.
        _note_check(caller, session_id=session_id)
        return answer

    @app.get("/api/sessions/{session_id}/messages", dependencies=guard)
    def session_messages(
        session_id: str,
        since: int = 0,
        limit: int = Query(
            default=transcripts.DEFAULT_MESSAGE_LIMIT,
            ge=1,
            le=transcripts.MAX_MESSAGE_LIMIT,
        ),
        caller: Caller = Depends(require_secret),
    ) -> dict:
        """The readable view of one run: its harness transcript, normalised (D6).

        Sibling of ``/log``, not a replacement: that route serves the terminal's
        bytes, which are the faithful record, while this one serves messages a
        phone can read. Both outlive the session.

        Spans **every session of the run** the given session belongs to, so a run
        that was respawned to answer a question still reads as one conversation
        (spec §10.4). :mod:`lmer_platform.transcripts` documents which sessions
        can actually be joined and which drop out.

        A negative *since* reads the last ``|since|`` messages — the log route's
        negative-offset convention, for the same reason: a cold open wants the end
        of a long conversation without first asking how long it is. ``cursor`` is
        what the next poll passes as *since*, and it neither skips nor repeats.

        The page also carries the exchanges from each session's ask channel, which
        the transcript cannot: an answer given through ``POST …/ask/{id}/answer``
        is a file the session polls for, so nothing about it reaches the harness's
        own record. :mod:`lmer_platform.transcripts` merges the two on this read
        path and never into the transcript file.

        No transcript is an empty page with a ``note``, never an error: the
        session existing and its transcript being readable are different facts,
        and today the second is usually false.
        """
        try:
            session_io.require_session(session_id)
            page = transcripts.read_messages(session_id, since=since, limit=limit, assistant_name=config.assistant_name)
            live = session_io.session_is_live(session_id)
        except SessionIOError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        _note_check(caller, session_id=session_id)
        return {"session": session_id, "live": live, **page.to_dict()}

    # --- one session's ask channel (spec D26/D27, T23) -----------------------
    #
    # The live-session counterpart of POST /api/runs/answer. Keyed on the session
    # rather than the run because the channel is a directory mounted into one
    # container: only that session is polling it, and only while it is up.

    @app.get("/api/sessions/{session_id}/ask", dependencies=guard)
    def session_ask(
        session_id: str, caller: Caller = Depends(require_secret)
    ) -> dict:
        """Everything on one session's ask channel, oldest first.

        Questions, progress notes and the answers already given, in the order the
        session wrote them. A session that never asked anything returns an empty
        list — not an error, since that is almost every session.

        ``live`` matters more here than on the other session routes: an
        unanswered question from a session that has exited is a record, not a
        request, because nothing is polling for the reply any more.
        """
        try:
            session_io.require_session(session_id)
            entries = ask.read_entries(session_id)
            live = session_io.session_is_live(session_id)
        except SessionIOError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        except AskChannelError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        _note_check(caller, session_id=session_id)
        return {
            "session": session_id,
            "live": live,
            "entries": [entry.to_dict() for entry in entries],
        }

    def _option_index(value: object) -> Optional[int]:
        """A body's ``option`` as a 1-based index, refused as a 400.

        The shape check itself is the bus's, so this door and `POST /messages`
        cannot drift apart on what an index is; the range is checked wherever
        the question's own options are held.
        """
        try:
            return bus_comms.option_index(value)
        except bus_comms.CommsError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    def _answer_target(hub, session_id: str, question_id: str) -> object:
        """The bus question this answer names, ``None`` to answer by file, or
        :data:`_CLOSED_ON_FILE` for a question its session closed unanswered.

        A session can have a bus and still ask through the ask directory: its
        image carries the supervisor but the CLI that asked predates it, which
        is every self-dev run on a checkout older than the unified channel
        (issue #421). The question is then in the directory, and the bus either
        does not know it or knows it under an id of its own — never under the
        entry id, which counts something else.

        So the id is looked up rather than computed. A question the directory
        does not hold at all leaves the bus to answer, refusal included; one it
        holds goes to the bus only if the bus can be shown to hold the same
        question, and otherwise to the file, which is where its asker is
        waiting.
        """
        entry = ask.question_on_channel(session_id, question_id)
        if entry is None:
            return question_id
        if entry.closure is not None and entry.answer is None:
            # The session stopped waiting, and the file holds the reason it gave.
            # The bus would refuse this too, as a late answer — but "already
            # answered" names an event that did not happen and drops the one
            # thing the operator can act on.
            return _CLOSED_ON_FILE
        return hub.question_for_ask_entry(
            session_id, question_id,
            mirrored=ask.entry_is_the_bus_projection(session_id, question_id),
        )

    def _refuse_kindless_answer_without_grant(session_id: str, question_id: str) -> None:
        """Refuse the assistant's filed answer to a question asked without a kind
        unless the session grants both scopes such an answer needs. Run by
        :func:`ask.answer_question` once the question is known to be open."""
        granted = authority.for_session(session_id)
        missing = [name for name in supervisor_scopes.KINDLESS_ANSWER if name not in granted]
        if missing:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"question {question_id} was asked without a kind, so it needs answer and "
                    f"confirm, and this session does not grant the assistant {', '.join(missing)}, "
                    "so it may not answer it: relay it to the operator"
                ),
            )

    @app.post(
        "/api/sessions/{session_id}/ask/{question_id}/answer", dependencies=guard
    )
    def session_ask_answer(
        session_id: str,
        question_id: str,
        body: dict,
        caller: Caller = Depends(require_secret),
    ) -> dict:
        """Answer one question a live session is waiting on.

        The question id is in the path, not the body, and that is the point: an
        answer is bound to the question it answers at the URL, so it cannot be
        applied to whatever happens to be open when it arrives. The channel
        checks the binding again on both sides (see
        :mod:`ask_channel.protocol`).

        200, unlike ``/api/runs/answer``'s 202: when this returns the answer is
        on disk and the session's next poll — seconds away — picks it up. Nothing
        is spawned, so there is no "started, will apply later" to report.

        ``option`` names one of the question's options by its 1-based index,
        for an operator who read a numbered list rather than the option's text
        (#428). It may stand alone: the resolved option becomes the answer.

        The answer text is not echoed back. The operator already has it, and the
        one thing a reply body would add is another copy of it in a log.
        """
        option = _option_index(body.get("option"))
        text = body.get("answer")
        if text is None and option is not None:
            text = ""
        if not isinstance(text, str):
            raise HTTPException(
                status_code=400,
                detail="answer must be text, or name an option by its index",
            )
        # A session on the bus (#407) takes its answer there, so the supervisor
        # arbitrates first-answer-wins and every channel sees who answered. The
        # reply keeps this route's shape; a late answer keeps its 409.
        hub = comms.ensure_hub()
        bus_state = hub.bus_state(session_id) if hub is not None else None
        on_bus = bus_state is True
        if bus_state is None and caller.is_assistant:
            # A filed answer from the assistant reaches the bus without a grant and
            # is refused there, after this route had said yes: the file route is
            # the assistant's only for a session known to keep no bus (#603).
            # Only a reachable control plane that did not answer is worth a retry.
            try:
                session_io.control_endpoint(session_id)
            except SessionNotFound as exc:
                raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
            except SessionIOError as exc:
                raise HTTPException(
                    status_code=422,
                    detail=f"{exc}. The assistant cannot answer it here: relay it to the operator",
                ) from exc
            raise HTTPException(
                status_code=409,
                detail=(
                    f"cannot tell yet whether session {session_id} keeps a bus; "
                    "retry in a moment, or answer it on the bus by its id"
                ),
            )
        target = _answer_target(hub, session_id, question_id) if on_bus else None
        closed = target is _CLOSED_ON_FILE
        if closed:
            target = None
        if on_bus and target is None and not closed and caller.is_assistant:
            # Filed answers are lifted onto the bus later, where an operator-only
            # question refuses the assistant after this route had said yes, and
            # the file keeps the slot from the operator's answer (#594).
            raise HTTPException(
                status_code=409,
                detail=(
                    f"question {question_id} is not on session {session_id}'s bus yet; "
                    "retry in a moment, or answer it on the bus by its id"
                ),
            )
        authorize = None
        if bus_state is False and caller.is_assistant:
            # No bus checks a filed answer here: its worker reads the file. Such a
            # question has no kind, so it needs answer and confirm (#603 spec §5.4).
            authorize = functools.partial(_refuse_kindless_answer_without_grant, session_id, question_id)
        if target is not None:
            try:
                session_io.require_session(session_id)
                result = hub.post(
                    session_id, kind="answer", text=text, in_reply_to=target,
                    option=option,
                    channel=caller.source_channel,
                    author=_author_of(caller, body.get("author")),
                    meta=_credential_meta(caller),
                    **_stamp_fields(caller, session_id, comms.KIND_ANSWER),
                )
            except SessionIOError as exc:
                raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
            except comms.CommsError as exc:
                raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
            if result.get("accepted_as") == "late":
                raise HTTPException(
                    status_code=409,
                    detail=f"question {question_id} was already answered",
                )
            _note_check(caller, session_id=session_id)
            record = result.get("message") or {}
            return {
                "session": session_id,
                "question_id": question_id,
                "answered_at": record.get("at"),
                "message_id": record.get("id"),
            }
        try:
            session_io.require_session(session_id)
            recorded = ask.answer_question(
                session_id, question_id, text, option=option,
                # Kept through the lift onto the bus, so an operator-only
                # question refuses it there as it would on the bus route (#594).
                source=comms.CHANNEL_UBER if caller.is_assistant else "operator",
                authorize=authorize,
            )
        except SessionIOError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        except AskChannelError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        # A filed answer writes no bus record to count it (issue #753); one that
        # names its author is that author's, not default_person's.
        if not body.get("author"):
            _count_action(caller, "question_answer", may_start=True, session=session_id)
        _note_check(caller, session_id=session_id)
        return {
            "session": session_id,
            "question_id": recorded["question_id"],
            "answered_at": recorded["answered_at"],
        }

    # Comms source channels are stamped from credentials, not request bodies.

    def _require_hub() -> "comms.CommsHub":
        return comms.ensure_hub()

    def _require_connectors() -> "connectors.ThreadConnectors":
        return connectors.ensure_connectors()

    def _comms_reply(session_id: str, hub, page: tuple) -> dict:
        events, cursor = page
        return {
            "session": session_id,
            "messages": [event.message for event in events],
            "cursor": cursor,
            "live": session_io.session_is_live(session_id),
        }

    @app.get("/api/sessions/{session_id}/comms", dependencies=guard)
    def session_comms(
        session_id: str,
        since: int = Query(default=0, ge=0),
        timeout: float = Query(default=0.0, ge=0.0, le=30.0),
        limit: int = Query(default=500, ge=1, le=2000),
        caller: Caller = Depends(require_secret),
    ) -> dict:
        """One session's conversation as the daemon journaled it.

        ``since`` is the **fleet cursor** of the last event the caller saw, not
        the session's own ``seq`` — the journal is what is served, so the
        cursor is the journal's. ``cursor`` in the reply is what to pass next.
        """
        try:
            session_io.require_session(session_id)
        except SessionIOError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        hub = _require_hub()
        _note_check(caller, session_id=session_id)
        return _comms_reply(
            session_id, hub, hub.feed(since, timeout=timeout, session=session_id, limit=limit)
        )

    @app.post("/api/sessions/{session_id}/comms", dependencies=guard)
    def session_comms_post(
        session_id: str, body: dict, caller: Caller = Depends(require_secret)
    ) -> dict:
        """Post one record on a session's bus, stamped with the caller's channel.

        The operator's credential posts as ``platform`` (with ``author`` from the
        body when given), a project UL's as ``uber-lmer`` to workers or
        ``peer-ul`` to an explicit peer, and a connector's as its bound channel.
        Peer ULs receive messages only.

        ``now`` (``lmer-ctl send --now``, #783) asks the supervisor to deliver the
        message at once where the harness can; see docs/SEND-NOW.md.
        """
        now = body.get("now", False)
        if not isinstance(now, bool):
            raise HTTPException(status_code=400, detail="'now' must be true or false")
        if now and (project_api.capture().get("peer") or "generation" in body):
            raise HTTPException(status_code=400, detail="send-now does not reach a peer project's session")
        if now and (body.get("kind") or "message") != comms.KIND_MESSAGE:
            raise HTTPException(status_code=400, detail="only a message can be sent now")
        if now and body.get("ref") is not None:
            raise HTTPException(status_code=400, detail="send-now does not take a ref")
        if project_api.capture().get("peer"):
            project_requests.preflight()
            return peers.send(caller, session_id, body, _require_hub())
        project_requests.preflight()
        if (caller.source_channel == bus_comms.CHANNEL_PEER_UL or "generation" in body
                or isinstance(body.get("meta"), dict) and "peer" in body["meta"]
                or isinstance(body.get("source"), dict) and body["source"].get("channel") == bus_comms.CHANNEL_PEER_UL):
            raise HTTPException(status_code=403, detail="Peer provenance is assigned only to authenticated cross-project UL messages.")
        try:
            session_io.require_session(session_id)
        except SessionIOError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        hub = _require_hub()
        kind = body.get("kind") or "message"

        option = _option_index(body.get("option"))
        text = body.get("text")
        if text is None and option is not None:
            text = ""
        if not isinstance(kind, str) or not isinstance(text, str):
            raise HTTPException(status_code=400, detail="comms needs string 'kind' and 'text'")
        if kind == comms.KIND_COMMAND and caller.kind not in comms.COMMAND_CALLERS:
            raise HTTPException(
                status_code=403,
                detail="only the operator and the assistant may run a harness command",
            )
        _refuse_command_arguments(caller, session_id, kind, text)
        declared = _declared_scope(caller, session_id, kind, body.get("scope"))
        if now:
            _require_send_now(caller, session_id)
        options = body.get("options") or []
        attachments = body.get("attachments") or []
        if not isinstance(options, list) or not isinstance(attachments, list):
            raise HTTPException(status_code=400, detail="options and attachments must be lists")
        project_requests.effect()
        try:
            result = hub.post(
                session_id,
                kind=kind,
                text=text,
                ref=body.get("ref") if isinstance(body.get("ref"), str) else None,
                in_reply_to=body.get("in_reply_to") if isinstance(body.get("in_reply_to"), str) else None,
                option=option,
                options=[str(item) for item in options],
                attachments=[item for item in attachments if isinstance(item, dict)],
                send_now=now,
                **_caller_stamp(caller, session_id, kind, author=body.get("author"), meta=body.get("meta"),
                                declared=declared),
            )
        except comms.NoBus:
            if now:
                project_requests.refused_before_effect()  # the bus answered 404/503: nothing posted
                raise HTTPException(
                    status_code=409,
                    detail=(f"session {session_id}'s image is too old for send-now (it has no message bus); "
                            "nothing was sent: send it without --now"),
                )
            if option is not None and kind == comms.KIND_ANSWER:
                # Nothing on this path holds the question's options — a bus-less
                # session's question lives in the ask directory, and `in_reply_to`
                # names a bus id that is not there — so the index resolves against
                # nothing and typing an unresolved number in is the failure #428
                # exists to stop. Retrying here with the text would 409 again on
                # the kind, so the detail names the door that can answer it.
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"session {session_id} has no message bus, so an option "
                        "index cannot be resolved here — answer it through "
                        f"POST /api/sessions/{session_id}/ask/{{question_id}}/answer, "
                        "which reads the question's options from the ask directory"
                    ),
                )
            # A session started from an image older than the unified channel
            # (spec §8's third row). It has no bus, but it has the route the bus
            # replaced, and during the deployment window it is every session
            # already running: without this the chat composer and `lmer-ctl
            # send` fail with a 409 at the exact moment they used to work.
            return _post_without_a_bus(session_id, kind, text, caller, body)
        except SessionIOError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        except comms.CommsError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        _note_check(caller, session_id=session_id)
        if now:
            # The supervisor stamps the request on the record; one that does not
            # predates send-now and delivered it as a plain send. "accepted" is
            # not "pressed": what happened arrives as the note on the bus.
            stamped = ((result.get("message") or {}).get("meta") or {}).get(bus_comms.META_SEND_NOW) is True
            result = {**result, "send_now": {"accepted": True} if stamped else {
                "accepted": False,
                "reason": f"session {session_id}'s image is too old for send-now; delivered as a plain send",
            }}
        return {"session": session_id, **result}

    @app.post("/api/sessions/{session_id}/send-now", dependencies=guard)
    def session_send_now(session_id: str, caller: Caller = Depends(require_secret)):
        """Deliver the message queued in *session_id*'s harness now (#783).

        409 with ``code: send_now_refused`` and the supervisor's reason when the
        harness shows nothing queued, is waiting on a dialog, has no such key, or
        its screen cannot be read. docs/SEND-NOW.md.
        """
        if project_api.capture().get("peer"):
            raise HTTPException(status_code=400, detail="send-now does not reach a peer project's session")
        project_requests.preflight()
        _require_send_now(caller, session_id)
        try:
            session_io.require_session(session_id)
        except SessionIOError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        project_requests.effect()
        try:
            outcome = session_io.send_now(session_id)
        except (session_io.SendNowRefused, session_io.SendNowUnsupported, session_io.ControlUnavailable) as exc:
            # Nothing was pressed (ControlUnavailable is raised before the POST):
            # the request action ends refused, not uncertain, so a retry gets through.
            project_requests.refused_before_effect()
            if isinstance(exc, session_io.SendNowRefused):
                raise  # answered by the send_now_refused handler
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        except SessionIOError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        _note_check(caller, session_id=session_id)
        return {"session": session_id, **outcome}

    def _post_without_a_bus(
        session_id: str, kind: str, text: str, caller: Caller, body: dict,
    ) -> dict:
        """The pre-#407 path for one record: type it in, say the bus was absent.

        Only prose reaches a session this way — a `command` keeps its leading
        slash, everything else is guarded as before — and nothing else on the
        session hears it, because there is nothing to hear it with.
        """
        _refuse_untagged_typing(caller, session_id)
        if kind not in (comms.KIND_MESSAGE, comms.KIND_COMMAND):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"session {session_id} has no message bus (its image predates the "
                    f"unified channel), so a {kind!r} record has nowhere to go"
                ),
            )
        try:
            reply = session_io.send_input(
                session_id, text, append_newline=True, sanitize=True,
                preserve_slash_commands=(kind == comms.KIND_COMMAND),
            )
        except SessionIOError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        _note_check(caller, session_id=session_id)
        return {
            "session": session_id,
            "message": None,
            "accepted_as": "typed",
            "relay": {
                "bytes_written": reply.get("bytes_written"),
                "submit_text": reply.get("submit_text"),
            },
            "receipt": {
                key: reply.get(key) for key in ("payload_sha256", "payload_length")
                if reply.get(key) is not None
            } or None,
            "bus": False,
            "note": (
                "this session predates the unified channel: the text was typed into "
                "the harness and no other channel saw it"
            ),
        }

    @app.get("/api/comms/feed", dependencies=guard)
    def comms_feed(
        since: int = Query(default=0, ge=0),
        timeout: float = Query(default=0.0, ge=0.0, le=30.0),
        session: Optional[str] = Query(default=None),
        limit: int = Query(default=500, ge=1, le=2000),
    ) -> dict:
        """The fleet feed: every journaled record, with its session and run.

        A platform-side client's whole subscription is a loop over this route
        passing back ``cursor``; ``since=0`` replays from the journal's start.
        """
        hub = _require_hub()
        events, cursor = hub.feed(since, timeout=timeout, session=session, limit=limit)
        if projects.enabled() and project_scope.current():
            events = [event for event in events if projects.session_home(event.session) == project_scope.current()]
        return {"events": [event.to_dict() for event in events], "cursor": cursor}

    @app.post("/api/comms/ack", dependencies=guard)
    def comms_ack(body: dict, caller: Caller = Depends(require_secret)) -> dict:
        hub = _require_hub()
        cursor = body.get("cursor")
        connector = body.get("connector") or caller.name or caller.kind
        if not isinstance(cursor, int) or isinstance(cursor, bool) or cursor < 0:
            raise HTTPException(status_code=400, detail="cursor must be a non-negative integer")
        if not isinstance(connector, str) or not connector.strip():
            raise HTTPException(status_code=400, detail="connector must be a name")
        hub.ack_connector(connector.strip(), cursor)
        return {"connectors": hub.connectors()}

    @app.get("/api/comms/connectors", dependencies=guard)
    def comms_connectors() -> dict:
        hub = _require_hub()
        return {
            "connectors": hub.connectors(),
            "credentials": list_connectors(),
        }

    @app.get("/api/comms/questions", dependencies=guard)
    def comms_questions(open: bool = Query(default=False)) -> dict:
        hub = _require_hub()
        questions = hub.questions(open_only=open)
        if projects.enabled() and project_scope.current():
            questions = [question for question in questions if projects.session_home(question["session"]) == project_scope.current()]
        return {"questions": questions}

    # --- chat-thread connections (issue #412) --------------------------------
    #
    # Three routes over one record: a connection is a (session, thread) pair the
    # daemon keeps and runs a connector process for, which is what makes connect
    # and disconnect things that happen to a session that is already up. Every
    # refusal comes out of :mod:`lmer_platform.connectors` carrying the status it
    # should answer with — the reason is known there, and re-deriving it from the
    # message at each caller is how the route and `lmer-ctl` start disagreeing.

    @app.get("/api/sessions/{session_id}/threads", dependencies=guard)
    def session_thread_list(session_id: str) -> dict:
        """This session's chat-thread connections, and what each connector is doing.

        A record whose connector is not running is still a record and still
        listed, with ``detail`` saying why — a thread that has gone quiet
        otherwise looks exactly like one that is working.
        """
        try:
            session_io.require_session(session_id)
        except SessionIOError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        return {
            "schema": connectors.SCHEMA,
            "threads": _require_connectors().listing(session_id),
        }

    @app.post("/api/sessions/{session_id}/threads", dependencies=guard, status_code=201)
    def session_thread_connect(
        session_id: str, body: dict, caller: Caller = Depends(require_secret)
    ) -> dict:
        """Connect a running session to a thread, or open a new one for it.

        ``{"permalink": …}`` connects a thread that exists. ``{"channel": …,
        "title": …?}`` opens one there and connects that (issue #429), and the
        record it answers with carries the new thread's permalink. Never both:
        a permalink's channel is read out of the link, so a body naming the two
        is naming a thread and a place to make one.

        On the live assistant's session this also edits the standing ``threads``
        setting, so a thread connected from the chat pane survives a rotation.
        """
        channel, permalink = body.get("channel"), body.get("permalink")
        by = _author_of(caller, None) or caller.source_channel
        # Relays posts from people without a grant too, stamped none (#754).
        wants_open = body.get("open") is True
        if wants_open and caller.kind != CALLER_OPERATOR:
            # Opening a thread to people without a grant is access policy, as grants are (#754).
            raise HTTPException(status_code=403, detail="only the operator opens a thread to people without a grant")
        try:
            if channel and permalink:
                raise connectors.ThreadError(
                    "give a permalink to connect a thread that exists, or a "
                    "channel to open a new one — not both",
                )
            if channel:
                record = session_threads.open_for(
                    session_id, channel, title=body.get("title"), by=by, open_=wants_open,
                    # A root the *platform* posted, and stamped as such (#427):
                    # nobody's session wrote it, and the run this thread is being
                    # opened for should read it as the operator addressing it
                    # rather than as its own echo to skip.
                    poster=thread_posts.Poster.for_platform(_thread_label(caller, config)),
                )
            else:
                record = session_threads.connect(session_id, permalink, by=by, open_=wants_open)
        except connectors.ThreadError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        _note_check(caller, session_id=session_id)
        return {"thread": record}

    @app.post("/api/sessions/{session_id}/threads/{thread_id}/recover", dependencies=guard)
    def session_thread_recover(
        session_id: str, thread_id: str, body: dict, caller: Caller = Depends(require_secret)
    ) -> dict:
        """Inspect or recover the selected operation in the host's connector state."""
        if caller.kind not in comms.COMMAND_CALLERS:
            raise HTTPException(status_code=403, detail="thread recovery requires an operator or assistant credential")
        try:
            result = _require_connectors().recover(
                session_id, thread_id, body.get("action"), operation=body.get("operation"),
                remote_ref=body.get("remote_ref"), reason=body.get("reason"),
                acknowledge_duplicate=body.get("acknowledge_duplicate", False),
                by=f"{caller.kind}:{caller.name}" if caller.name else caller.kind,
            )
        except connectors.ThreadError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        _note_check(caller, session_id=session_id)
        return result

    @app.delete("/api/sessions/{session_id}/threads/{thread_id}", dependencies=guard)
    def session_thread_disconnect(
        session_id: str, thread_id: str, caller: Caller = Depends(require_secret)
    ) -> dict:
        """Stop mirroring one thread. The connector posts a line saying so."""
        try:
            record = session_threads.disconnect(session_id, thread_id)
        except connectors.ThreadError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        _note_check(caller, session_id=session_id)
        return {"disconnected": record}

    # --- threads a run is pointed at, without connecting them (issue #414) ---
    #
    # Session-scoped because that is where the operator is, stored against the
    # run because that is what outlives the session (docs/COMMS.md §12).

    def _run_of_session(session_id: str) -> tuple:
        session_io.require_session(session_id)
        identity = run_for_session(session_id)
        if identity is None:
            raise HTTPException(
                status_code=404,
                detail=(
                    f"session {session_id} belongs to no run this orchestrator "
                    "tracks, and a reference thread is attached to a run"
                ),
            )
        return identity

    @app.get("/api/sessions/{session_id}/references", dependencies=guard)
    def session_references(session_id: str) -> dict:
        """The threads this run has been pointed at. Connected to nothing."""
        try:
            identity = _run_of_session(session_id)
        except SessionIOError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        return {
            # Named as a run reply names one — ``slug`` the group label, ``uid``
            # only for a schema-2 run — never the key segment in ``slug``.
            "run": run_of_session(session_id) or dict(zip(("host", "project", "slug"), identity)),
            "references": references.listing(*identity),
            "local": True,
            "note": references.LOCALITY_NOTE,
        }

    @app.post("/api/sessions/{session_id}/references", dependencies=guard, status_code=201)
    def session_reference_add(
        session_id: str, body: dict, caller: Caller = Depends(require_secret)
    ) -> dict:
        """Point this run at a thread: no connector, no ack in the thread, no
        claim on it. The run is told once, when its bus is up."""
        try:
            identity = _run_of_session(session_id)
            record = references.add(
                *identity, body.get("permalink"), title=body.get("title"),
                by=_author_of(caller, None) or caller.source_channel,
            )
        except SessionIOError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        except ThreadError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        except references.ThreadReferenceError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        _note_check(caller, session_id=session_id)
        return {"reference": record.to_dict(), "note": references.LOCALITY_NOTE}

    @app.delete("/api/sessions/{session_id}/references/{reference_id}", dependencies=guard)
    def session_reference_remove(
        session_id: str, reference_id: str, caller: Caller = Depends(require_secret)
    ) -> dict:
        try:
            identity = _run_of_session(session_id)
            record = references.remove(*identity, reference_id)
        except SessionIOError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        except references.ThreadReferenceError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        _note_check(caller, session_id=session_id)
        return {"removed": record.to_dict()}

    # --- a thread nothing here is connected to (issue #414) ------------------
    #
    # The session's two verbs, done here with the daemon's own credentials for
    # the UI and for uber lmer. No session and no connection is involved.

    @app.get("/api/comms/thread", dependencies=guard)
    def comms_thread_read(
        permalink: str = "",
        limit: int = Query(
            default=thread_queue.DEFAULT_READ_LIMIT, ge=1, le=thread_queue.MAX_READ_LIMIT
        ),
        caller: Caller = Depends(require_secret),
    ) -> dict:
        """A thread's most recent messages, as the records a session would see.

        Files are copied into the calling assistant's upload store (#550); for any
        other caller they are described, with the command that copies them in.
        """
        store = _assistant_store(caller)
        try:
            return thread_access.read_thread(
                permalink, limit=limit, store=store,
                unstored=(
                    "not copied on this route: no upload store is behind this caller; "
                    f"`lmer-signal read {permalink}` in a session copies it into that "
                    "session's store"
                ),
            )
        except ThreadError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc

    def _assistant_store(caller: Caller) -> Optional[thread_access.UploadStore]:
        """The calling assistant's mounted upload store, or ``None``."""
        if not caller.is_assistant or not caller.session_id:
            return None
        try:
            directory = uploads.mounted_store(
                caller.session_id, session_io.require_session(caller.session_id),
            )
        except (SessionIOError, UploadError) as exc:
            logger.info("comms_thread_read_no_store session=%s error=%s", caller.session_id, exc)
            return None
        return thread_access.UploadStore(str(directory), uploads.CONTAINER_UPLOADS_DIR)

    @app.post("/api/comms/thread", dependencies=guard)
    def comms_thread_post(body: dict, caller: Caller = Depends(require_secret)) -> dict:
        """Post once into a thread, attributed to whoever holds the credential."""
        label = _thread_label(caller, config)

        try:
            binding = project_api.capture()
            if binding.get("request_id"):
                request = project_requests.get(binding["request_id"])
                target = thread_access.parse_thread(body.get("permalink"))
                source = thread_access.parse_thread(request["payload"]["permalink"])
                if target != source:
                    raise projects.ProjectError("Reply in the request's original source thread.", status=409)
                result = project_requests.reply(request["id"], body.get("text"), workspace_id=project_scope.current(),
                                                session_id=caller.session_id)
                return {**result, "thread": thread_access._thread_summary(source),
                        **routing_receipts.receipt("post", result["posted"].get("ref"))}
            ref, client = None, None
            private = False
            if caller.is_assistant:
                if projects.enabled():
                    project_threads.authorize(body.get("permalink"), project_scope.current())
                ref, client, _ = thread_access.resolve_thread(body.get("permalink"))
                private = assistant_conversation.private_thread(ref, client)
            result = thread_access.post_thread(
                body.get("permalink"), body.get("text") or "",
                label=session_threads.on_this_host(label),
                ref=ref, client=client,
                # Stamped like a run's own post (#427), so a connector watching
                # that thread relays this instead of taking it for its own echo.
                # No session is behind it, so the credential's name is the label.
                poster=thread_posts.Poster.for_platform(label),
            )
        except ThreadError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        result.update(routing_receipts.receipt("post", result["posted"].get("ref")))
        if caller.is_assistant:
            try:
                if not caller.session_id:
                    raise StoreError("authenticated assistant generation is unavailable")
                text = body.get("text") or ""
                if private:
                    text = f"🔒 direct reply sent — {len(text)} characters, body not recorded"
                assistant_conversation.record(
                    text, kind="reply",
                    thread=result["thread"]["permalink"],
                    session_id=caller.session_id,
                )
                result["pane_recorded"] = True
            except StoreError as exc:
                logger.warning("assistant_reply_record_failed error=%s", exc)
                result["pane_recorded"] = False
        return result

    # --- files the operator hands a session (issue #246) ---------------------
    #
    # The chat's write path types bytes at a PTY, which has nowhere for an
    # attachment in it, so a file goes the way the ask channel's questions do: the
    # daemon writes it into a directory bind-mounted into the container and the
    # message names the path. The store is per session for a worker and per host
    # for uber lmer (:mod:`lmer_platform.uploads`), and this route knows which
    # only through the registry entry's ``kind``.
    #
    # Two routes, both scoped to one session's own store: what can be written and
    # what can be read back. Neither takes a path — the write composes the stored
    # name and the read matches against the store's listing — so there is no join
    # of caller text onto a filesystem path anywhere in the feature.

    @app.post(
        "/api/sessions/{session_id}/uploads", dependencies=guard, status_code=201
    )
    def session_upload(
        session_id: str, body: dict, caller: Caller = Depends(require_secret)
    ) -> dict:
        """Store one file for a live session and say how to refer to it.

        The body is ``{"name": …, "data": <base64>}``. Base64 in a JSON body
        rather than multipart because FastAPI's file parsing needs a packaged
        dependency this project does not otherwise carry, and a screenshot is
        small enough that 33% of wire overhead is not the constraint — the
        transport is a swap behind this route if that ever changes.

        The reply carries ``reference``: the exact line the client puts in the
        message it then sends through ``POST …/input``. Composing it here keeps
        one wording, and the pane recognises the same line when the turn comes
        back from the transcript.

        Nothing is typed at the session by this route. Storing a file and telling
        the agent about it are two acts, and an operator who attached something
        and then thought better of it has sent nothing.
        """
        try:
            entry = session_io.require_session(session_id)
            live = session_io.session_is_live(session_id)
        except SessionIOError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        if not live:
            # 410 rather than the store's 409: a session that has ended is not a
            # session that would take a file after a restart of *itself*. Nothing
            # is reading the store, and the message the file would have been
            # attached to has nowhere to go either — the same news
            # ``ask.SessionGone`` gives an answer aimed at a session that left.
            raise HTTPException(
                status_code=410,
                detail=(
                    "this session has exited, so a file handed to it would reach "
                    "nobody. Its conversation is still readable, and resuming the "
                    "run is what starts something that can be sent to."
                ),
            )
        try:
            # The limits are resolved **per request**, not read off the config
            # this app was built with: ``POST /api/assistant/config`` persists
            # ``upload_max_bytes`` — it is in ``INT_SETTINGS``, which is where
            # that route's accepted integer keys come from — and answers 200, so
            # a closure value would have told the operator a change had landed
            # while every upload went on using the old cap until the daemon
            # restarted (!272 review). Same posture as the check-in and nudge
            # groups, which the detector re-reads every tick.
            stored = uploads.store_upload(
                session_id,
                entry,
                body.get("name"),
                body.get("data"),
                allowed=upload_types(),
                max_bytes=upload_settings()["max_bytes"].value,
            )
        except UploadError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        _note_check(caller, session_id=session_id)
        return stored.to_dict()

    @app.get("/api/sessions/{session_id}/uploads/{name}", dependencies=guard)
    def session_upload_file(session_id: str, name: str):
        """Serve one file back out of this session's own store.

        What it is for is the chat pane: an operator on a phone opening the run
        hours later sees the screenshot they sent, not a path. So the response is
        the bytes, with the type **re-read from the file** — the session can
        replace it through the mount, and a remembered type would describe a file
        that is no longer there.

        ``inline`` only for the image types, and ``nosniff`` on everything: a
        browser deciding for itself what a file is, is the one thing this must
        not leave open, since the content came from outside.
        """
        try:
            entry = session_io.require_session(session_id)
            handle, kind, stored = uploads.open_stored(session_id, entry, name)
        except SessionIOError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        except UploadError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        disposition = "inline" if kind.inline else "attachment"
        # Streamed from the descriptor the store opened rather than re-opened from
        # a path: ``FileResponse`` resolves the name again at send time, and the
        # container has ``rw`` on that directory for the whole of it — see
        # :func:`lmer_platform.uploads.open_stored` (!272 review).
        return StreamingResponse(
            handle,
            media_type=kind.content_type,
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                # The stored name, which this route matched a listing against —
                # never the caller's text.
                "Content-Disposition": f'{disposition}; filename="{stored}"',
            },
        )

    # Documents a session offers (issue #702): docs/RUN-DOCUMENTS.md. Same guard
    # as the upload read route; the files are worker-written, so text is only
    # ever served as text/plain and nothing is rendered by the browser itself.
    @app.get("/api/sessions/{session_id}/documents", dependencies=guard)
    def session_documents(session_id: str):
        try:
            session_io.require_session(session_id)
            return documents.listing(session_id)
        except SessionIOError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        except documents.DocumentError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc

    @app.get("/api/sessions/{session_id}/documents/{name}", dependencies=guard)
    def session_document(session_id: str, name: str):
        try:
            session_io.require_session(session_id)
            raw, content_type, inline = documents.read(session_id, name)
        except SessionIOError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        except documents.DocumentError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        return Response(
            content=raw,
            media_type=content_type,
            headers={
                **documents.PROTECTIVE_HEADERS,
                # The name matched the listing rule, so it needs no quoting beyond this.
                "Content-Disposition": f'{"inline" if inline else "attachment"}; filename="{name}"',
            },
        )

    @app.post("/api/sessions/{session_id}/documents/{name}/marks", dependencies=guard)
    def session_document_marks(session_id: str, name: str, body: object = Body(default=None)):
        if not isinstance(body, dict) or not ({"seen", "hidden", "cleared"} & set(body)):
            raise HTTPException(
                status_code=400, detail="send {seen: version}, {hidden: version | null} or {cleared: version}",
            )
        if "cleared" in body and body["cleared"] is None:
            raise HTTPException(status_code=400, detail="a clear names the version it clears")
        hidden = body.get("hidden")
        try:
            session_io.require_session(session_id)
            entry = documents.mark(
                session_id, name, seen=body.get("seen"), hidden=hidden, cleared=body.get("cleared"),
                clear_hidden="hidden" in body and hidden is None,
            )
        except SessionIOError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        except documents.DocumentError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        return {"name": name, "marks": entry}

    # Send Privately (issue #510): the operator's text becomes a 0400 file in the
    # session's own store and the reply carries only a reference line, which the
    # client sends like an attachment's. ``body`` is typed ``object`` so a
    # malformed body is refused here, in words that never repeat it, rather than
    # by a validation error that echoes the input back.

    def _private_caller(caller: Caller) -> None:
        if caller.kind != CALLER_OPERATOR:
            raise HTTPException(
                status_code=403,
                detail="Send Privately is for the operator; this credential cannot use it",
            )

    @app.post(
        "/api/sessions/{session_id}/private", dependencies=guard, status_code=201
    )
    def session_private(
        session_id: str,
        body: object = Body(default=None),
        caller: Caller = Depends(require_secret),
    ) -> dict:
        """Store private text for a live session and say how to refer to it."""
        _private_caller(caller)
        try:
            entry = session_io.require_session(session_id)
            live = session_io.session_is_live(session_id)
        except SessionIOError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        if not live:
            raise HTTPException(
                status_code=410,
                detail="this session has exited, so nothing was sent to it",
            )
        try:
            stored = uploads.store_private(
                session_id,
                entry,
                body.get("text") if isinstance(body, dict) else None,
                max_bytes=upload_settings()["max_bytes"].value,
                purpose=body.get("purpose") if isinstance(body, dict) else None,
            )
        except UploadError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        return stored.to_dict()

    @app.delete(
        "/api/sessions/{session_id}/private/{name}", dependencies=guard
    )
    def session_private_withdraw(
        session_id: str, name: str, caller: Caller = Depends(require_secret)
    ) -> dict:
        """Delete a private file whose reference never reached the session."""
        _private_caller(caller)
        try:
            entry = session_io.require_session(session_id)
            withdrawn = uploads.withdraw_private(session_id, entry, name)
        except SessionIOError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        except UploadError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        return {"session": session_id, "name": name, "withdrawn": withdrawn}

    # --- ending one session (spec §7.5 / D22, T27) ---------------------------
    #
    # Two routes because they are two verbs, and the difference between them is the
    # whole feature: one asks the agent and waits, the other signals now. Nothing
    # here lets either become the other — a wind-down never escalates to a signal,
    # which is what makes it safe to offer as the ordinary action, and an exit never
    # claims to have asked first. See :mod:`lmer_platform.lifecycle`.

    @app.post(
        "/api/sessions/{session_id}/wind-down", dependencies=guard, status_code=202
    )
    def session_wind_down(
        session_id: str, body: Optional[dict] = None, caller: Caller = Depends(require_secret),
    ) -> dict:
        """Ask a session's agent to wrap up and end itself. Signals nothing.

        **202, not 200.** Nothing has ended when this returns: an agent has been
        handed a prompt and is expected to commit, push, report and then exit on its
        own schedule. 200 would imply the session is over, which is exactly the
        wrong thing for an operator to believe about a container that is still
        holding a slot — and the run's row is what reports the ending, whenever it
        comes.

        Reaches a session whose host terminal died with a previous daemon (T36),
        because it travels the control plane rather than the PTY. That is why this is
        the verb the UI leads with.

        An optional ``note`` rides on the end of the prompt, for the "and don't
        bother with the MR" an operator will want to add. The prompt that was sent
        comes back in the reply: the operator interrupted a working agent, and what
        it was told should not be something only the source knows.
        """
        note = (body or {}).get("note")
        added_by = lifecycle.OPERATOR
        if caller.is_assistant:
            # The note is typed untagged, like raw input; the fixed prompt is not.
            if note:
                _refuse_untagged_typing(caller, session_id)
            added_by = f"The assistant ({config.assistant_name}), not the operator,"
        elif caller.kind == CALLER_CONNECTOR:
            added_by = f"The {caller.name or 'chat'} connector, not the operator,"
        try:
            report = lifecycle.wind_down(session_id, note=note, added_by=added_by)
        except (SessionIOError, LifecycleError) as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        return report.to_dict()

    @app.post("/api/sessions/{session_id}/exit", dependencies=guard)
    def session_exit(session_id: str) -> dict:
        """End a session now, by signal. The agent gets no chance to wrap up.

        200 rather than 202, and that is the honest difference from the route above:
        this one does not return until the process is gone, so the answer is a fact
        rather than an acknowledgement. It answers 409 for a session it will not
        signal — one that survived a daemon restart, or that some other process
        started — with the reason and the pid in the message, because the operator's
        next move (wind it down instead) differs from what they asked for.

        Takes no body. There is nothing to configure about ending something now, and
        a body would only invite a ``force`` flag that this verb already is.
        """
        try:
            report = lifecycle.exit_session(session_id)
        except (SessionIOError, LifecycleError) as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        return report.to_dict()

    @app.post("/api/sessions/{session_id}/tty-ticket", dependencies=guard)
    def tty_ticket(
        session_id: str, caller: Caller = Depends(require_secret)
    ) -> dict:
        """Mint the single-use credential the tty socket requires.

        Authenticated like every other route — the ticket exists precisely so the
        *socket* never has to be.
        """
        try:
            session_io.require_session(session_id)
        except SessionIOError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        _refuse_untagged_typing(caller, session_id)
        # The only signal the socket can give: the tty stream carries no
        # credential, so nothing downstream of this mint is attributable.
        _note_check(caller, session_id=session_id)
        return {
            "session": session_id,
            "ticket": tickets.mint(
                session_id, binding={**project_api.capture(), _TTY_CALLER: caller},
            ),
            "expires_in": tickets.ttl,
        }

    def _session_preamble(session_id: str) -> bool:
        """Confirm the session exists and report liveness, in one threadpool hop.

        Both touch disk, and both are needed before the socket is accepted.
        """
        session_io.require_session(session_id)
        return session_io.session_is_live(session_id)

    async def send_status(websocket, event: str, message: str) -> None:
        """Tell the client something happened without taking its socket away.

        Every non-fatal problem on the socket becomes one of these. The
        alternative — closing — loses the scrollback the client has already
        rendered and gives it nothing to display about why.
        """
        await websocket.send_json(
            {"type": "status", "event": event, "message": message}
        )

    async def stream_log(websocket, session_id: str, offset: int) -> None:
        """Push the backlog and then every new byte, until the session ends."""
        try:
            async for chunk in session_io.follow_log(session_id, offset=offset):
                await asyncio.to_thread(project_api.invoke_captured, websocket.state.project_binding, lambda: None)
                await websocket.send_json({"type": "data", **chunk.to_dict()})
        except (SessionIOError, projects.ProjectError) as exc:
            await send_status(websocket, "log_failed", str(exc))
            return
        await send_status(
            websocket,
            "ended",
            "the session has exited — its scrollback stays readable",
        )

    async def handle_frame(websocket, session_id: str, frame: dict) -> None:
        """Apply one client frame. Bad frames are reported, never fatal."""
        kind = frame.get("type")
        if kind == "input":
            data = frame.get("data")
            if not isinstance(data, str):
                await send_status(
                    websocket, "bad_frame", "an input frame needs a string 'data'"
                )
                return
            caller = websocket.state.tty_caller

            def type_frame() -> None:
                # The level can rise while the socket is open, so the mint's
                # check is repeated for every frame, inside the operation that
                # writes it, where a level change cannot land between (#594).
                if caller is not None and caller.is_assistant:
                    _refuse_untagged_typing(caller, session_id)
                session_io.send_input(
                    session_id, data, append_newline=bool(frame.get("append_newline")),
                )

            try:
                await asyncio.to_thread(
                    project_api.invoke_captured, websocket.state.project_binding,
                    type_frame, mutation=True,
                )
            except HTTPException as exc:
                await send_status(websocket, "input_refused", str(exc.detail))
                await websocket.close(code=WS_POLICY_VIOLATION, reason="input refused")
                raise WebSocketDisconnect(code=WS_POLICY_VIOLATION) from exc
            except (SessionIOError, projects.ProjectError) as exc:
                await send_status(websocket, "input_failed", str(exc))
            else:
                _count_typing(caller, session_id, data, frame.get("append_newline"))
            return

        if kind == "resize":
            rows, cols = frame.get("rows"), frame.get("cols")
            if not _positive_int(rows) or not _positive_int(cols):
                await send_status(
                    websocket,
                    "bad_frame",
                    "a resize frame needs positive integer 'rows' and 'cols'",
                )
                return
            try:
                report = await asyncio.to_thread(
                    project_api.invoke_captured, websocket.state.project_binding,
                    session_io.apply_resize, session_id, rows, cols, mutation=True
                )
            except ControlPlaneError as exc:
                # Not the same as a refused resize, and collapsing the two cost an
                # operator a working terminal: a session whose harness has not
                # finished starting has no listener on its control port yet, so the
                # very first resize — which fit-to-screen now sends the moment the
                # terminal opens — gets a connection reset. Reported as
                # ``resize_failed`` the client read that as "the PTY is gone",
                # switched fitting off and left a sticky error that only a reload
                # cleared, on a session that was about to be perfectly fine.
                await send_status(websocket, "resize_deferred", str(exc))
                return
            except (SessionIOError, projects.ProjectError) as exc:
                await send_status(websocket, "resize_failed", str(exc))
                return
            if not report.applied:
                await send_status(websocket, report.event, report.message)
            return

        await send_status(websocket, "bad_frame", f"unknown frame type {kind!r}")

    async def drive_session(websocket, session_id: str) -> None:
        """Read client frames until it hangs up."""
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                return
            text = message.get("text")
            if text is None:
                await send_status(
                    websocket,
                    "bad_frame",
                    "binary frames are not accepted; send JSON text frames",
                )
                continue
            try:
                frame = json.loads(text)
            except ValueError:
                await send_status(websocket, "bad_frame", "frame is not JSON")
                continue
            if not isinstance(frame, dict):
                await send_status(websocket, "bad_frame", "expected a JSON object")
                continue
            await handle_frame(websocket, session_id, frame)

    async def relay(websocket, session_id: str, offset: int) -> None:
        """Run both directions until either finishes, then stop the other.

        A task group rather than two loose tasks: the two directions block on
        unrelated things (one on the log, one on the client) but they have to die
        together, *including* when the cancellation arrives from outside — uvicorn
        shutting down, or the connection torn down under us. Loose tasks let a
        follower outlive the socket it writes to and go on polling a log nobody is
        reading; structured concurrency makes that unrepresentable.
        """
        async with anyio.create_task_group() as group:

            async def once(direction, *args) -> None:
                """One direction, then end the socket. A hang-up is not a failure."""
                try:
                    await direction(*args)
                except WebSocketDisconnect:
                    pass
                group.cancel_scope.cancel()

            group.start_soon(once, stream_log, websocket, session_id, offset)
            group.start_soon(once, drive_session, websocket, session_id)

    @app.websocket_route("/api/sessions/{session_id}/tty")
    async def session_tty(websocket) -> None:
        """A live terminal: log bytes out, input and resize in.

        Ticket first, existence second — an unauthenticated peer must not be able
        to learn which session ids exist from the way it is turned away.

        Registered as a plain Starlette route rather than with FastAPI's
        ``@app.websocket``, because the two decisions above it collide: fastapi is
        imported inside this function (half a second of import time that
        ``lmer platform status`` should not pay), while FastAPI resolves a
        handler's annotations against *module* globals — where ``WebSocket``
        therefore is not, so it would treat the socket itself as a query
        parameter. Reading two values off the request is cheaper than the
        workarounds.
        """
        session_id = websocket.path_params["session_id"]
        ticket = websocket.query_params.get("ticket", "")
        offset = _query_int(
            websocket.query_params, "offset", -session_io.DEFAULT_TAIL_BYTES
        )
        binding = tickets.consume(ticket, session_id)
        if binding is None:
            logger.warning("platform_tty_ticket_rejected session=%s", session_id)
            await websocket.close(
                code=WS_POLICY_VIOLATION,
                reason="invalid, expired or already-used ticket",
            )
            return
        websocket.state.tty_caller = binding.pop(_TTY_CALLER, None)
        websocket.state.project_binding = binding
        try:
            live = await asyncio.to_thread(project_api.invoke_captured, binding, _session_preamble, session_id)
        except (SessionIOError, projects.ProjectError) as exc:
            await websocket.close(
                code=WS_POLICY_VIOLATION, reason=str(exc)[:_WS_REASON_LIMIT]
            )
            return

        await websocket.accept()
        await websocket.send_json(
            {"type": "open", "session": session_id, "live": live}
        )

        try:
            await relay(websocket, session_id, offset)
        except Exception as failure:
            # An ExceptionGroup from the task group. Nothing here is worth losing
            # the daemon over, but a terminal that stopped working is worth a line
            # saying which half broke.
            logger.warning(
                "platform_tty_failed session=%s error=%r", session_id, failure
            )
        # The client having hung up first is the common case, not a failure.
        await _close_quietly(websocket)

    @app.get("/api/runs/candidates", dependencies=guard)
    def candidates() -> dict:
        """Runs present in the shared work repo, for choosing what to adopt.

        Explicitly **not** the fleet view: this lists everyone's runs, which is
        why it is a separate route with a name that says so. Tracked runs are
        flagged so the list is usable as a picker.
        """
        # Both sides of the membership test are folded to the project's
        # primary remote (D8), for the reason `workrepo.folded_identity`
        # gives: a row adopted by hand under the secondary spelling — the URL
        # the operator actually cloned from — is keyed there, while the walk
        # keys every directory on the primary. Comparing raw pairs read that
        # disagreement as "untracked" and invited a second row for a
        # directory that already had one, which is the defect the fold exists
        # to close, reappearing one level up. A no-op in a legacy tree, and
        # for every row whose key is already the primary.
        # Read the registry ONCE for the whole listing: every row and every
        # walked directory is folded, and re-parsing `_lmer.yaml` per fold
        # meant twenty-odd reads of one unchanging file to answer one question.
        #
        # Membership is by key segment (spec §6.1): a schema-2 record is tracked
        # when its uid is, and a uid-keyed entry says nothing about the other
        # launches of its group, which are separate rows to adopt.
        registry = fold_registry(config)
        tracked_keys = {
            folded_identity(config, host, project, registry=registry) + (segment,)
            for host, project, segment in tracked_keys_of(list_tracked())
        }
        rows = []
        for ref in run_dirs(config):
            uid = _candidate_uid(ref)
            _host, _project, segment = key_parts(
                {"host": ref.host, "project": ref.project, "slug": ref.slug, "uid": uid}
            )
            rows.append({
                "host": ref.host,
                "project": ref.project,
                "slug": ref.slug,
                "uid": uid,
                "rel_path": ref.rel_path,
                "tracked": folded_identity(
                    config, ref.host, ref.project, registry=registry
                )
                + (segment,)
                in tracked_keys,
            })
        return {
            "candidates": rows,
            "note": "every run in the shared work repo, including other people's",
        }

    @app.post("/api/runs/adopt", dependencies=guard)
    def adopt(body: dict) -> dict:
        """Start tracking an existing run so it appears in the fleet view.

        ``uid`` beside ``{host, project}`` adopts one schema-2 execution, and
        binds the slug-keyed entry the key transition left unresolved when
        there is one — :func:`adopt_run` has the cases.
        """
        try:
            entry = adopt_run(
                config,
                body.get("host"),
                body.get("project"),
                body.get("slug"),
                uid=body.get("uid"),
                note=body.get("note"),
            )
        except RunIndexError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"tracked": entry.to_dict()}

    @app.post("/api/runs/forget", dependencies=guard)
    def forget_run(body: dict) -> dict:
        """Stop tracking a run. Its work-repo state is untouched.

        ``forgotten`` says whether it had been tracked; ``dismissed`` how many
        dead registry sessions' cards it now hides, which is the whole effect
        on a run this orchestrator never tracked (#631)."""
        try:
            parts = _run_parts(body)
            result = forget(*parts)
        except RunIndexError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except StoreError as exc:
            # Nothing was recorded: the index lock could not be taken.
            raise HTTPException(status_code=503, detail=str(exc))
        if result.tracked or result.dismissed:
            # Its chat-thread connections go with it (issue #412): a crashed
            # session's registry entry is kept on purpose as the crash signal, so
            # the reconcile's prune would leave the records of a run this
            # orchestrator has been told to forget. By key segment, because that
            # is what ``runs.run_for_session`` names each session's run with.
            _require_connectors().drop_run(parts)
        return {"forgotten": result.tracked, "dismissed": result.dismissed}

    @app.post("/api/sessions/{session_id}/forget", dependencies=guard)
    def forget_by_session(session_id: str) -> dict:
        """Forget by session: its run when the entry names one, otherwise the
        session's own card, for the row no run key reaches (#631). Same reply
        as :func:`forget_run`. The registry entry, its log and its transcript
        all stay."""
        try:
            parts = run_key_of_entry(read_session(session_id))
            result = forget_session(session_id)
        except RegistryError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except StoreError as exc:
            raise HTTPException(status_code=503, detail=str(exc))
        if result is None:
            raise HTTPException(status_code=404, detail=f"no session {session_id}")
        if result.tracked or result.dismissed:
            # The same #412 drop :func:`forget_run` makes, by whichever key the
            # session's records are filed under.
            if parts:
                _require_connectors().drop_run(parts)
            else:
                _require_connectors().drop_session(session_id)
        return {"forgotten": result.tracked, "dismissed": result.dismissed}

    # --- what a run is about (T52) -------------------------------------------
    #
    # Platform state, never the work repo. The daemon's mirror is force-reset on
    # every pull (spec D3), so a title stored beside the run's own state would be
    # destroyed by the next fetch with nothing to show for it —
    # :mod:`lmer_platform.meta` carries the whole argument, including what this
    # design costs: the metadata is local to this orchestrator.
    #
    # Keyed on the run, like adopt/forget/answer/resume, and by query string on
    # the read because a project is ``group/subgroup`` — a path parameter would
    # have to be escaped by every caller to survive the slash it contains.

    @app.get("/api/runs/meta", dependencies=guard)
    def run_meta(
        host: str = "", project: str = "", slug: str = "", uid: str = ""
    ) -> dict:
        """This orchestrator's title and description for one run.

        Empty for a run that has none, which is most of them, and empty rather
        than 404 for a run that is not tracked at all: the caller asked what is
        recorded about a run and "nothing" is the true answer, while a refusal
        would turn a run forgotten in another tab into an error page.

        The three parts default to empty strings rather than being required by
        FastAPI, so a caller that leaves one out gets :func:`run_key`'s refusal —
        which names the field — instead of a validation error in a different
        shape from every other refusal here.
        """
        run = _query_run(host, project, slug, uid)
        try:
            record = meta.read(*_run_parts(run))
        except RunIndexError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _meta_reply(run, record)

    @app.post("/api/runs/meta", dependencies=guard)
    def set_run_meta(body: dict) -> dict:
        """Set a run's title, description, or both.

        Reachable by anything holding the shared secret, which is the point: the
        orchestrator agent sets these over this route with the same ``Bearer``
        credential as any other client (T30), so nothing needed a channel of its
        own. That also makes the text agent-authored and therefore untrusted —
        it is bounded and stripped of control characters here, and rendered
        through the UI's one sanitising renderer there.

        An omitted field is left as it is and ``""`` clears it, so an agent
        setting a title cannot silently delete a description an operator wrote.

        200, not 202 or 201: when this returns the value is on disk, and the body
        is what was stored rather than what was sent — the title comes back
        collapsed to the single line it will be shown as. Statuses ride on
        :class:`lmer_platform.meta.MetaError` so a refusal added later arrives
        with its own code instead of a 500.
        """
        try:
            record = meta.write(
                *_run_parts(body),
                # Not coerced: a non-string keeps its own refusal rather than
                # arriving as ``None`` and reading as "leave this field alone".
                title=body.get("title"),
                description=body.get("description"),
                issues=body.get("issues"),
            )
        except RunIndexError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except MetaError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        return _meta_reply(body, record)

    # --- muting a run (#458) -------------------------------------------------
    #
    # Platform state like the metadata above (:mod:`lmer_platform.mute`): a run
    # the operator steers directly stops waking the assistant with its routine
    # chatter, and nothing else about it changes.

    def _mute_caller(caller: Caller) -> dict:
        """Who muted or unmuted, for the event (spec §7)."""
        by = {"kind": caller.kind, "name": _author_of(caller, None) or caller.source_channel}
        if caller.session_id:
            by["session"] = caller.session_id
        return by

    def _mute_reply(outcome: dict) -> dict:
        return {**outcome, "local": True, "note": mute.LOCALITY_NOTE}

    def _set_run_mute(body: dict, muted: bool, caller: Caller) -> dict:
        # The session form lives on the session's own path, where the request
        # binding scopes it to that session's project (project_api.bind reads a
        # path parameter, never a body field) — so it is refused here by name
        # rather than read as a run with no parts.
        if "session" in body:
            raise HTTPException(status_code=400, detail=(
                "mute a session by its own path: POST /api/sessions/<id>/mute "
                "(or /unmute)"))
        try:
            outcome = mute.set_run(*_run_parts(body), muted=muted, by=_mute_caller(caller))
        except RunIndexError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except mute.MuteError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        except StoreError as exc:
            raise _mute_unwritten(exc) from exc
        return _mute_reply({"muted": muted, "changed": outcome["changed"], "run": outcome["key"]})

    def _set_session_mute(session_id: str, muted: bool, caller: Caller) -> dict:
        try:
            outcome = mute.set_session(session_id, muted=muted, by=_mute_caller(caller))
        except mute.MuteError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        except StoreError as exc:
            raise _mute_unwritten(exc) from exc
        return _mute_reply(outcome)

    def _mute_unwritten(exc: StoreError) -> HTTPException:
        """A mute write that failed may have landed in part; both verbs are
        idempotent, so the answer is a retry, not an opaque 500."""
        logger.warning("platform_mute_unwritten error=%s", exc)
        return HTTPException(
            status_code=503,
            detail=_busy_detail(
                f"The mute state could not be written ({exc}).", retryable=True,
                advice="It may have partly applied; mute and unmute are idempotent, "
                "so retry the request."),
            headers={"Retry-After": RETRY_AFTER_SECONDS},
        )

    @app.post("/api/runs/mute", dependencies=guard)
    def mute_run(body: dict, caller: Caller = Depends(require_secret)) -> dict:
        """Stop a tracked run's routine records reaching the assistant's spool.

        ``{host, project, slug|uid}``. Idempotent: ``changed`` says whether this
        call did anything. A session with no tracked run is muted by
        :func:`mute_session`.
        """
        return _set_run_mute(body, True, caller)

    @app.post("/api/runs/unmute", dependencies=guard)
    def unmute_run(body: dict, caller: Caller = Depends(require_secret)) -> dict:
        """Undo :func:`mute_run`, and any session-level mute of that run's
        sessions. Nothing suppressed while muted is replayed."""
        return _set_run_mute(body, False, caller)

    @app.post("/api/sessions/{session_id}/mute", dependencies=guard)
    def mute_session(session_id: str, caller: Caller = Depends(require_secret)) -> dict:
        """Mute by session: its run when this orchestrator tracks it, otherwise
        the session itself. Scoped to the session's project like every other
        session route."""
        return _set_session_mute(session_id, True, caller)

    @app.post("/api/sessions/{session_id}/unmute", dependencies=guard)
    def unmute_session(session_id: str, caller: Caller = Depends(require_secret)) -> dict:
        """Undo :func:`mute_session`. Nothing suppressed is replayed."""
        return _set_session_mute(session_id, False, caller)

    # --- what a run wrote (T66) ----------------------------------------------
    #
    # A route of its own rather than more fields on the fleet payload, and the
    # asymmetry is the reason: /api/state carries every tracked run and is polled
    # on a timer, so a file list on it would cost a directory walk per run per poll
    # to serve something only the open detail view ever renders. This is read once,
    # when a run is opened. Keyed by query string like GET /api/runs/meta, for that
    # route's reason: a project is ``group/subgroup``.

    @app.get("/api/runs/files", dependencies=guard)
    def run_files(
        host: str = "",
        project: str = "",
        slug: str = "",
        uid: str = "",
        caller: Caller = Depends(require_secret),
    ) -> dict:
        """The run's own files in the mirror, each with its forge URL.

        Deliberately does **not** pull: this is read while an operator is looking
        at one run, the fleet poll is what keeps the mirror current, and a fetch
        per detail view would put a remote's latency in front of opening a page.
        So a file pushed seconds ago can be missing for one pull interval, which is
        the same eventual-consistency the rest of the view already has (spec D24).

        The three parts default to empty strings rather than being required, so a
        caller that omits one gets :func:`lmer_platform.runs.run_key`'s refusal —
        which names the field — instead of a validation error in a shape no other
        refusal here uses.
        """
        run = _query_run(host, project, slug, uid)
        try:
            parts = _run_parts(run)
            run_key(*parts)
        except RunIndexError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        _note_check(caller, run=parts)
        return _run_files_reply(config, run)

    # --- AI usage (#315, #647; docs/USAGE-TRACKING.md) ------------------------
    #
    # Read-only. The fleet view is account-wide, so it is unbound like
    # /api/state; one run's usage is run-keyed and read on open like the file
    # list above, never on the poll.

    @app.get("/api/usage", dependencies=guard)
    def usage_fleet(window: str = "1h", caller: Caller = Depends(require_secret)) -> dict:
        """Fleet usage over *window*, the runs burning most now, and limit headroom.

        Scoped like ``/api/state``: a request bound to a project (an assistant's
        home, or a workspace the operator names) sees only that project's runs."""
        table, problem = usage_api.price_table(config)
        scope = project_scope.current() if projects.enabled() else None

        def in_scope(key) -> bool:
            return (projects.run_home(run_key(*key)) or {}).get("project_id") == scope

        try:
            reply = usage_api.fleet(
                usage_live.current(), window=window, table=table,
                projection_minutes=config.usage_projection_minutes,
                include=in_scope if scope else None,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        reply["enabled"] = config.usage_enabled
        reply["prices"] = {"configured": table is not None, "problem": problem,
                           "table_hash": getattr(table, "hash", None)}
        return reply

    @app.get("/api/usage/rollup", dependencies=guard)
    def usage_rollup_route(
        project: str = "", period: str = "day", since: str = Query("", alias="from"),
        until: str = Query("", alias="to"), caller: Caller = Depends(require_secret),
    ) -> dict:
        """Usage per period for one repo project (``host/project``), from the
        run-dir records in the mirror, standalone runs included. Never pulls."""
        host, _, repo_project = project.partition("/")
        if not host or not repo_project:
            raise HTTPException(status_code=400, detail="project must be <host>/<project>")
        table, problem = usage_api.price_table(config)
        try:
            reply = usage_rollup.rollup(
                run_dirs(config), host=host, project=repo_project, period=period,
                since=since or None, until=until or None, table=table,
                live=usage_live.current(), mirror_sha=mirror_status(config).head_sha,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        reply["prices_problem"] = problem
        return reply

    @app.get("/api/runs/usage", dependencies=guard)
    def run_usage(
        host: str = "", project: str = "", slug: str = "", uid: str = "",
        caller: Caller = Depends(require_secret),
    ) -> dict:
        """One run's usage per session: the run-dir record beside the live numbers."""
        run = _query_run(host, project, slug, uid)
        try:
            parts = _run_parts(run)
            run_key(*parts)
        except RunIndexError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        _note_check(caller, run=parts)
        ref = resolve_run_dir(config, host, project, slug or None, uid=_bound_uid(run) or None)
        records = []
        if ref is not None:
            base = _web_base_from_remote((config.work_repo_url or "").strip()) or ""
            branch = checkout_branch(config.mirror_path)

            def url_for(name: str) -> str:
                return forge_web_url(base, branch, f"{ref.rel_path}/{name}",
                                     forge=config.work_repo_forge, default_forge=FORGE_GITLAB)

            records = usage_api.read_records(ref.path, url_for)
        table, problem = usage_api.price_table(config)
        reply = usage_api.run_detail(usage_live.current(), parts, records, slug=slug, table=table)
        reply["present"] = ref is not None
        reply["prices_problem"] = problem
        return reply

    # --- the launches of one target (#374, spec §13.F) ------------------------
    #
    # Read when an operator opens "sessions per target", like the file list
    # above and for its reason: a directory walk per group per fleet poll is the
    # wrong cost for something one view renders. Keyed by query string like
    # GET /api/runs/files, and like it never pulls.

    @app.get("/api/runs/sessions", dependencies=guard)
    def run_sessions(
        host: str = "", project: str = "", slug: str = "", uid: str = "",
        caller: Caller = Depends(require_secret),
    ) -> dict:
        """Every session record of the run's ``_runs/<slug>/`` group, oldest first.

        Each row is addressable by its uid, which is what a resume of that one
        launch posts. A legacy tree or a legacy row answers ``form: "legacy"``
        with no sessions; a group not yet in the mirror answers
        ``form: "schema"`` with none. :func:`_run_sessions_reply` has the fields.

        The parts default to empty strings so an omitted one gets
        :func:`lmer_platform.runs.run_key`'s refusal, which names the field.
        """
        run = _query_run(host, project, slug, uid)
        try:
            parts = _run_parts(run)
            run_key(*parts)
        except RunIndexError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        scope = (
            project_scope.current()
            if projects.enabled() and caller.kind != "operator" else None
        )
        return _run_sessions_reply(config, run, parts, scope=scope)

    @app.get("/api/workrepo/schema", dependencies=guard)
    def workrepo_schema(refresh: str = "") -> dict:
        """The validator's view of the mirror: ``{form, tier, document, buckets, note}``.

        ``document`` is exactly what ``lmer-schema validate <mirror> --json``
        prints (:mod:`lmer_platform.schema_report` has the decisions: the guard
        URL, the cache and its expiry). An unusable manifest is a 200 carrying
        the document's ``unusable`` and exit code 2 — a verdict about the tree,
        not a failure of this route. A legacy tree is never validated.
        ``?refresh=1`` bypasses the cache; nothing here pulls.
        """
        return schema_report.workrepo_schema(
            config, refresh=refresh.strip().lower() in ("1", "true", "yes"),
        )

    # --- which runs belong together (T53) -------------------------------------
    #
    # Platform state, never the work repo, for the reason the metadata routes give
    # (spec D3): the daemon's mirror is force-reset on every pull, so a relation
    # stored beside a run's own state would be destroyed by the next fetch with
    # nothing to show for it. :mod:`lmer_platform.relations` carries the whole
    # argument, including what this costs — relations are local to this
    # orchestrator and do not travel with the runs.
    #
    # Three routes rather than a GET and a PUT of a list: adding and removing one
    # relation are the two things anyone does, and a whole-list PUT would make the
    # UI and the assistant race each other for a set they both edit — last writer
    # wins, silently dropping the other's relation. Named verbs, like
    # adopt/forget, which is this API's grammar for a change to the run index.
    #
    # The write path is the API precisely so the orchestrating assistant and the
    # browser use the same one (T30): the assistant relates a develop run to the
    # review run it just started, over REST, with the same bearer credential as
    # any other client.
    #
    # Keyed on the run like adopt/forget/meta, and by query string on the read for
    # that route's reason: a project is ``group/subgroup``, and a path parameter
    # would have to be escaped by every caller to survive the slash it contains.

    @app.get("/api/runs/relations", dependencies=guard)
    def run_relations(
        host: str = "", project: str = "", slug: str = "", uid: str = ""
    ) -> dict:
        """The runs this orchestrator considers related to this one.

        Empty for most runs, and empty rather than 404 for a run that is not
        tracked at all — the same quiet read ``GET /api/runs/meta`` performs, for
        the same reason: the caller asked which runs this one is related to, and
        "none" is the true answer.

        Each relation says whether this orchestrator tracks the run it names.
        ``tracked: false`` is an ordinary state, not an error: relating a run
        before adopting it is allowed, and forgetting a run does not remove its
        relations. A client shows the key with a hint rather than a way through —
        there is no run in this fleet to switch to.

        The three parts default to empty strings rather than being required by
        FastAPI, so a caller that leaves one out gets
        :func:`lmer_platform.runs.run_key`'s refusal — which names the field —
        instead of a validation error in a different shape from every other
        refusal here.
        """
        try:
            return _relations_reply(_query_run(host, project, slug, uid))
        except RunIndexError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/runs/relate", dependencies=guard)
    def relate_runs(body: dict) -> dict:
        """Relate two runs, so each is one tap from the other.

        Body is ``/api/runs/adopt``'s plus ``related``, the other run as an object
        of the same three fields — see :func:`_related_ref` for why it is not three
        new field names.

        The relation is **symmetric and stored once**: relating A to B is the same
        act as relating B to A, both runs' pages show it afterwards, and doing it
        twice changes nothing and answers 200 with ``created: false``. Neither run
        has to be tracked, because relating a run ahead of adopting it is
        legitimate.

        200, not 201 or 202: when this returns the relation is on disk, and the
        body carries the subject run's relations as they now are. Statuses ride on
        :class:`lmer_platform.relations.RelationError` so a refusal added later
        arrives with its own code instead of a 500.
        """
        try:
            related = _related_ref(body)
            created = relations.relate(
                _run_parts(body), _run_parts(related, field="related")
            )
            return _relations_reply(
                body, {"related": _run_echo(related), "created": created},
            )
        except RunIndexError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RelationError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc

    @app.post("/api/runs/unrelate", dependencies=guard)
    def unrelate_runs(body: dict) -> dict:
        """Remove a relation between two runs, in either direction.

        Same body as ``/api/runs/relate``. One entry *is* the relation, so this
        removes both directions at once — there is no state in which one run still
        links to the other — and the order the two runs are named in does not
        matter.

        ``removed: false`` rather than a 404 for a pair that was not related: the
        caller asked for the relation to be gone, and it is. This is also the way
        to clear a relation naming a run nobody tracks any more, which is why it
        requires no adoption.
        """
        try:
            related = _related_ref(body)
            removed = relations.unrelate(
                _run_parts(body), _run_parts(related, field="related")
            )
            return _relations_reply(
                body, {"related": _run_echo(related), "removed": removed},
            )
        except RunIndexError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RelationError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc

    @app.post("/api/runs/answer", dependencies=guard, status_code=202)
    def answer(body: dict, caller: Caller = Depends(require_secret)) -> dict:
        """Answer a run that stopped to ask a question, by respawning it (T19).

        Keyed on the **run**, and the body shape is ``/api/runs/adopt``'s plus the
        answer, because the run is the entity that has a question — the session
        that asked has exited, so there is frequently no session id to key on at
        all (spec D15). T18 flagged that ``/api/sessions/{id}/messages`` is keyed
        on a session while answering *for a run*; this route deliberately does not
        inherit that shape.

        **202, not 201 or 200.** Nothing is recorded by the time this returns: a
        session has been started, and it applies the answer at its own session
        start a moment later, in the container. 200 would imply the run's state
        already carries the answer, and 201 would name a resource this URL does not
        create. The run's row catches up on the next poll, which is also how the UI
        learns it worked.

        Statuses come off :class:`lmer_platform.answer.AnswerError` so a refusal
        added later arrives with its own code rather than as a 500, and the
        concurrency cap answers 429 exactly as ``POST /api/sessions`` does — an
        answer is not a reason to exceed it.
        """
        try:
            request = AnswerRequest(
                workspace_id=project_scope.current(), home_revision=body.get("home_revision"),
                confirm_project=body.get("confirm_project") is True, slot=body.get("slot"),
                host=body.get("host") or "",
                project=body.get("project") or "",
                slug=body.get("slug") or "",
                # Verbatim: the request refuses a uid that is not 32 lowercase
                # hex rather than reading it as absent.
                uid=body.get("uid"),
                repo_url=body.get("repo_url"),
                # Not coerced: a non-string answer keeps its own refusal message
                # rather than being reported as an empty one.
                answer=body.get("answer") or "",
                allow_unsigned_source=body.get("allow_unsigned_source"),
                allow_unlisted_push=body.get("allow_unlisted_push", False),
            )
            result = answer_run(config, request)
        except AnswerError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        except ResumeError as exc:
            # Schema-2 answers continue from the record that asked, so the same
            # source-bound unsigned decision as resume can be required here.
            raise HTTPException(status_code=exc.status, detail=exc.to_dict()) from exc
        # The same 409 ``NotAnswerable`` gives this route for a run that is already
        # running, for the residual case the answer path's own check cannot see: the
        # spawn's invariant matches the identity it is about to register, so it
        # catches a live session the recorded slug did not lead to.
        except RunAlreadyLive as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except RunLimitReached as exc:
            raise HTTPException(status_code=429, detail=exc.refusal) from exc
        except CapacityError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        except SpawnError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        _note_check_started(caller, result, body)
        # The execution this started, which on a schema-2 run is a new row (#753).
        _count_action(caller, "run_continue", may_start=True, workspace_id=project_scope.current(),
                      session=getattr(getattr(result, "session", None), "session_id", None))
        return result.to_dict()

    @app.post("/api/runs/resume", dependencies=guard, status_code=202)
    def resume(body: dict, caller: Caller = Depends(require_secret)) -> dict:
        """Continue a tracked run by starting its next session (T25, T41).

        Keyed on the **run** and shaped like ``/api/runs/answer`` for the same
        reason: the session that stopped has exited (spec D15), so there is nothing
        to type into and continuing means spawning. The body is
        ``/api/runs/adopt``'s plus the four things a caller may say about a resume
        — ``taskdef`` (the override that starts a sibling run against the same
        target), ``repo_url``, ``direction`` and ``session_id``. All four are
        optional, and none is coerced: a non-string keeps its own refusal instead of
        arriving as ``None``.

        ``session_id`` names ONE launch of a slug that now groups several complete
        records (spec D22), and it is the work repo's record dir rather than the
        ``s-…`` session this route starts — two different namespaces, neither
        derived from the other (:mod:`lmer_platform.resume`). Omitted means the
        record the run resolves to, which is the newest launch and the one the
        fleet view offers; an id naming none of them, or two, is refused as
        ``session_not_found`` (409) carrying the list of launches there are, so a
        client can turn it into a picker rather than into "cannot".

        **202, not 200**, exactly as the answer route is: when this returns a
        session has been started and nothing else has happened yet. The run claims
        itself and prints its own resume brief in the container a moment later,
        which is what the next fleet poll sees.

        The one way this route differs from every other here is its **error body**:
        ``{"code": …, "message": …}`` (:meth:`lmer_platform.resume.ResumeError.to_dict`)
        rather than a bare string. Two of these refusals — ``repo_url_required`` and
        ``direction_required`` — are requests for one more field rather than
        failures, and a client that had to match an English sentence to tell them
        apart would break the first time the sentence was improved. The status still
        rides on the exception, so a refusal added later arrives with a code instead
        of falling through to a 500.

        The direction is not echoed back (see
        :meth:`lmer_platform.resume.ResumeResult.to_dict`): it is the operator's
        content and it travels in the spawn's argv.
        """
        try:
            request = ResumeRequest(
                workspace_id=project_scope.current(), home_revision=body.get("home_revision"),
                confirm_project=body.get("confirm_project") is True, slot=body.get("slot"),
                host=body.get("host") or "",
                project=body.get("project") or "",
                slug=body.get("slug") or "",
                uid=body.get("uid"),
                taskdef=body.get("taskdef"),
                repo_url=body.get("repo_url"),
                direction=body.get("direction"),
                # Verbatim, like the three above: the resume path validates it as a
                # path segment and imposes no grammar beyond that, because the
                # ``--<name>`` half of a session dir has none (docs/SCHEMA.md).
                session_id=body.get("session_id"),
                # The selected source UID itself, never a boolean force flag.
                # Resume validates it against the record it resolved before a
                # child process is started.
                allow_unsigned_source=body.get("allow_unsigned_source"),
                allow_unlisted_push=body.get("allow_unlisted_push", False),
            )
            result = resume_run(config, request)
        except ResumeError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.to_dict()) from exc
        # The residual case of ``RunIsLive`` above: the spawn's invariant matches the
        # identity it is about to register, so it sees a live session the recorded
        # slug did not lead to. A sentence rather than this route's {code, message} —
        # the same shape the cap answers with, and one a client reads as a failure
        # (no code) rather than as a request for another field, which is right.
        except RunAlreadyLive as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except RunLimitReached as exc:
            raise HTTPException(status_code=429, detail=exc.refusal) from exc
        # Before SpawnError, which CapacityError subclasses: the cap is a 429 with
        # the numbers in it, and continuing a run is not a reason to exceed it.
        except CapacityError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        except SpawnError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        _note_check_started(caller, result, body)
        # The execution this started, which on a schema-2 run is a new row (#753).
        _count_action(caller, "run_continue", may_start=True, workspace_id=project_scope.current(),
                      session=getattr(getattr(result, "session", None), "session_id", None))
        return result.to_dict()

    # --- the orchestrating assistant (spec §8, T60) ---------------------------
    #
    # :mod:`lmer_platform.assistant` had the whole lifecycle and nothing here
    # imported it, so ``status``, ``set_handoff`` and ``take_pending`` were
    # callable only in-process — while the ``orchestrate`` taskdef tells the
    # assistant to *ask this API* for the handover note its predecessor left. A
    # prompt that says "ask for it" pointed at an API that cannot answer is the
    # gap these routes close, and the entry in ``GET /api`` above is half of the
    # fix: the taskdef makes that list the authority on what exists, so a route
    # missing from it is invisible to the assistant even when it works.
    #
    # Statuses ride on :class:`lmer_platform.assistant.AssistantError` as
    # everywhere else here — 409 for a second assistant, 429 at the concurrency
    # cap, 503 for a host that cannot see the taskdef — so a refusal added later
    # arrives with its own code instead of a 500.
    #
    # Stopping goes through ``assistant.stop`` and never through
    # ``POST /api/sessions/{id}/exit``: that verb refuses a ``kind="assistant"``
    # session outright (:func:`lmer_platform.lifecycle._signallable_pid`), because
    # the signal is the easy half — clearing the pointer and recording
    # ``stopped_at``/``stop_reason`` belongs to the module that owns the state
    # file, and the fleet view lists the assistant as a row like any other, so
    # the wrong verb is one tap away rather than hypothetical.

    @app.get("/api/assistant", dependencies=guard)
    def assistant_status() -> dict:
        """Is the assistant running, and what does it know (spec §8.1).

        A read, and pointedly not
        :func:`lmer_platform.assistant.ensure_running`: this is what a UI polls to
        draw the chat's state, and a read that started a container would make
        opening a page cost a session slot.

        200 for a host that has never had one — ``running: false`` at
        ``generation: 0`` is the fresh-host answer, not an error (D11: started on
        demand). ``stale`` means state names a session nothing is running under
        and ``tracked: false`` means an assistant is up that this state file never
        recorded; both are reported rather than repaired here, so a status poll
        can never race a start.

        The same body start, stop and rotate answer with, so a client renders one
        shape however it arrived at it.
        """
        if projects.enabled():
            body = projects.status(project_scope.current())
        else:
            body = assistant.status().to_dict()
        try:
            body["temporary_orders"] = temporary_orders.counts(project_scope.current())
        except StoreError as exc:
            logger.warning("platform_temporary_orders_unreadable error=%s", exc)
            body["temporary_orders"] = None
        return _with_assistant_activity(body)

    @app.get("/api/assistant/history/{session_id}", dependencies=guard)
    def assistant_history_page(
        session_id: str,
        since: int = -40,
        before: Optional[str] = Query(default=None, max_length=2048),
        limit: int = Query(default=40, ge=1, le=transcripts.MAX_MESSAGE_LIMIT),
        view: str = Query(default="conversation", pattern="^(conversation|transcript)$"),
    ) -> dict:
        """One bounded generation page, with an explicit link to its predecessor."""
        try:
            if assistant.history_for(session_id) is None:
                raise HTTPException(status_code=404, detail="This assistant generation is not recorded.")
            return assistant_history.page(session_id, since=since, before=before, limit=limit, view=view)
        except assistant_history.HistoryError as exc:
            raise HTTPException(status_code=409 if before is not None else 404, detail=str(exc)) from exc
        except StoreError as exc:
            raise HTTPException(status_code=503, detail=f"Assistant history is unavailable: {exc}") from exc

    @app.post("/api/assistant/start", dependencies=guard)
    def assistant_start(body: Optional[dict] = None) -> dict:
        """Start the assistant. One at a time (D11), so a second is a 409.

        **200, not 201 or 202.** The fact the caller asked for is true when this
        returns: the session is spawned and in the registry, and the body is the
        reconciled status rather than an acknowledgement — which is the honest
        difference from ``/api/runs/answer``, where the work happens in a
        container afterwards.

        The 409 is the useful answer to two operators tapping "open chat": the
        incumbent keeps its context window, which is why this refuses instead of
        replacing. A client should read it as "one is running" and re-read the
        status; ``rotate`` is the verb for wanting a fresh one.

        ``handoff`` is optional and replaces what this incarnation is told;
        omitting it carries the recorded note forward, which is what makes a
        respawn after a crash as informed as a planned rotation. Not coerced — a
        non-string keeps its own refusal rather than arriving as ``None`` and
        reading as "leave it alone".

        **This is also where supervision is re-armed** (T75). The daemon's
        supervisor stops looping when it gives up, and this route is what its
        give-up message tells the operator to call — so a start here that only
        started a container would hand back an assistant nothing was watching, and
        the next crash would be silent. :func:`lmer_platform.assistant.resume_supervision`
        is called *after* the start rather than before, so a refusal re-arms
        nothing, and its answer is deliberately not in the reply: whether this
        daemon supervises at all is not a fact about the request, and a client that
        branched on it would be reading the daemon's wiring out of an assistant's
        status.

        ``model``/``harness``/``preset``/``agents``/``threads`` are the per-call launch
        overrides (issue #234), beating the standing chain the way an explicit
        override beats an export everywhere else in the config; omitted keys fall
        through to it (:func:`lmer_platform.assistant._launch_settings`).
        """
        payload = body or {}
        if projects.enabled():
            settings = _body_launch_settings(payload)
            if settings:
                project = projects.get(project_scope.current())
                projects.update(project["id"], {"settings": {**project["settings"], **settings}})
            if payload.get("handoff") is not None:
                assistant.set_handoff(payload["handoff"])
            projects.request_start(project_scope.current())
            projects.reconcile(config)
            return projects.status(project_scope.current())
        try:
            started = assistant.start(
                config,
                handoff=payload.get("handoff"),
                settings=_body_launch_settings(payload),
            )
        except AssistantError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        assistant.resume_supervision()
        return started.to_dict()

    @app.post("/api/assistant/stop", dependencies=guard)
    def assistant_stop(body: Optional[dict] = None) -> dict:
        """Stop the assistant, with the bookkeeping only this path does.

        Not ``POST /api/sessions/{id}/exit`` — see the note above this block for
        why that route refuses an assistant rather than trusting anyone to
        remember.

        ``stopped: false`` is a normal answer rather than a failure. Usually it
        means nothing was running, and the stale pointer has been cleared as part
        of answering; it also covers the process that would not die to SIGTERM or
        SIGKILL, which ``running: true`` in the same body distinguishes.

        ``reason`` comes back because it is what was *recorded* — the field is
        optional and defaults to ``operator``, so a caller that omitted it cannot
        otherwise know what a later "why did it end" question will read. An
        unknown one is a 400: ``rotation`` has to stay distinguishable from an
        operator stop, or the next context-pressure question is unanswerable from
        state alone.

        ``handoff`` is optional and is recorded even when nothing was running,
        which is what lets an assistant write its successor's note and stop in
        one call.
        """
        payload = body or {}
        # Defaulted on absence rather than on falsiness: ``{"reason": ""}`` is a
        # caller mistake and gets the module's refusal, instead of being quietly
        # recorded as an operator stop.
        reason = payload.get("reason", "operator")
        if projects.enabled():
            if payload.get("handoff") is not None:
                assistant.set_handoff(payload["handoff"])
            return projects.stop(project_scope.current())
        try:
            stopped = assistant.stop(reason=reason, handoff=payload.get("handoff"))
        except AssistantError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        return {
            "stopped": stopped,
            "reason": reason,
            **assistant.status().to_dict(),
        }

    @app.post("/api/assistant/rotate", dependencies=guard)
    def assistant_rotate(body: Optional[dict] = None) -> dict:
        """Replace the assistant with a fresh window, carrying a note over (§8.3).

        One call rather than a stop and a start, because two would leave a window
        where an operator's ``start`` lands between them and wins the generation
        counter. The *trigger* is not here — an age or context-pressure policy is
        the daemon's to run, reading ``age_seconds`` off the status — this is the
        transition it would drive.

        Starts one when nothing is running, deliberately: the case a rotation
        fires in is often an assistant that has already died, and refusing there
        would leave the operator with a 409 and no chat.

        Takes the same per-call launch overrides as start (issue #234) — though
        the ordinary way a settings change lands is a rotate with *none*: the
        replacement resolves the standing chain fresh, so "persist, then
        rotate" already runs the new configuration.
        """
        payload = body or {}
        try:
            if projects.enabled():
                return projects.rotate(project_scope.current(), config, handoff=payload.get("handoff"),
                                       settings=_body_launch_settings(payload))
            rotated = assistant.rotate(
                config,
                handoff=payload.get("handoff"),
                settings=_body_launch_settings(payload),
            )
        except AssistantError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        return rotated.to_dict()

    def _operator_only(caller: Caller, action: str) -> None:
        if caller.kind != CALLER_OPERATOR:
            raise HTTPException(status_code=403, detail=f"{action} is for the operator; this credential cannot use it")

    @app.get("/api/assistant/rotate-all", dependencies=guard)
    def assistant_rotate_all_targets(caller: Caller = Depends(require_secret)) -> dict:
        """The assistants a rotate-all would address, so the modal can list them first."""
        _operator_only(caller, "Rotating every assistant")
        return {"targets": rotate_requests.targets(), "reason_limit": rotate_requests.MAX_REASON_CHARS}

    @app.post("/api/assistant/rotate-all", dependencies=guard)
    def assistant_rotate_all(body: Optional[dict] = None, caller: Caller = Depends(require_secret)) -> dict:
        """Ask every running assistant to rotate itself (issue #646).

        A request, not a rotation: each one is told on its bus and rotates through
        ``lmer-ctl rotate`` with a handover when it reaches a breakpoint. The
        reply's ``generation`` per target is the one asked; a higher one later is
        the receipt.
        """
        _operator_only(caller, "Rotating every assistant")
        try:
            return rotate_requests.request_all((body or {}).get("reason"))
        except rotate_requests.RotateRequestError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    def _operator_person_only(caller: Caller, action: str) -> None:
        # A broadcast carries the operator's authority into every project, so a
        # call that declares it acts for someone else (the Matrix bridge naming
        # its sender) is refused too. Identification, not a boundary: whoever
        # holds the shared secret can leave the header off.
        _operator_only(caller, action)
        if not _acts_as_person(caller):
            raise HTTPException(status_code=403, detail=f"{action} is for the operator in person; "
                                "a call made on someone else's behalf cannot use it")

    @app.get("/api/assistant/broadcast", dependencies=guard)
    def assistant_broadcast_targets(caller: Caller = Depends(require_secret)) -> dict:
        """The assistants a broadcast would address, so the dialog can list them first."""
        _operator_person_only(caller, "Messaging every assistant")
        return {"targets": broadcast.targets(), "text_limit": broadcast.MAX_TEXT_CHARS}

    @app.post("/api/assistant/broadcast", dependencies=guard)
    def assistant_broadcast(body: Optional[dict] = None, caller: Caller = Depends(require_secret)) -> dict:
        """Send one message to every running assistant the operator ticked (issue 782).

        Each gets it exactly as if the operator had typed it into that project's
        chat; nothing else in the body reaches the record.
        """
        _operator_person_only(caller, "Messaging every assistant")
        payload = body or {}
        try:
            return broadcast.send_all(
                payload.get("text"), payload.get("workspace_ids"),
                lambda session_id: _caller_stamp(caller, session_id, comms.KIND_MESSAGE),
            )
        except broadcast.BroadcastError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/assistant/handoff", dependencies=guard)
    def assistant_handoff() -> dict:
        """The note the previous incarnation left for this one (§8.3).

        The route the ``orchestrate`` taskdef sends a starting assistant to: it is
        told to read its handover before it says anything to the operator, and to
        say plainly that it was not briefed when there is none. Both halves need
        an answer — ``handoff: null`` with a ``note`` is "nobody left you
        anything", which is a different fact from a 404, and the instruction turns
        on being able to tell them apart.

        The note travels through platform state rather than argv on purpose: an
        ``lmer --prompt`` carrying a fleet summary would put it in ``ps``, in the
        command list ``POST /api/sessions`` echoes back, and in ``events.jsonl``.
        """
        return _handoff_reply(assistant.read_state())

    @app.post("/api/assistant/handoff", dependencies=guard)
    def set_assistant_handoff(body: dict) -> dict:
        """Record what the next incarnation should be told.

        Written by the assistant itself, over this route, with the same bearer
        credential as any other client (T30) — which also makes the text
        agent-authored and therefore untrusted: it is bounded here, and the
        ``limit`` in the reply is the number that will actually refuse it, so a
        composer counts against the daemon rather than against a copy that drifts.

        Recorded whether or not an assistant is running: the note is for the
        *next* one, and the case it exists for is writing it while the current one
        still has the context to write it from.
        """
        try:
            # Not coerced, as elsewhere: a non-string keeps the module's own
            # refusal instead of being reported as an empty one.
            state = assistant.set_handoff(body.get("handoff"))
        except AssistantError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        return _handoff_reply(state)

    @app.get("/api/assistant/instructions", dependencies=guard)
    def assistant_instructions() -> dict:
        """The operator's standing orders, read at every incarnation start (T87).

        The handoff's sibling, and the difference is the whole feature: a handoff
        is a baton one successor reads once, while this is a *standing* document —
        nothing consumes it, a rotation carries it forward, and it is fetched again
        by every incarnation because the operator's preferences did not stop being
        true when a context window filled.

        A GET, with no destructive twin anywhere: the only writer is
        ``POST /api/assistant/instructions``, and this is safe to poll, safe to
        prefetch and safe to render in a browser. ``instructions: null`` with a
        ``note`` is the ordinary answer on a host where the operator has never
        stated a preference, which the taskdef has to be able to tell apart from a
        route this build does not serve.
        """
        return _instructions_reply(assistant.read_state(), config.assistant_name)

    @app.get("/api/assistant/instructions/resend", dependencies=guard)
    def assistant_instructions_resend() -> dict:
        """The standing orders as one block for a Ratchet whose context was compacted (issue 818).

        ``{text, form: full|pointer, bytes}``; read by the harness hook and the pi extension.
        """
        return standing_orders.resend(assistant.read_state().instructions, project_scope.current(),
                                      config.assistant_name)

    @app.post("/api/assistant/instructions", dependencies=guard)
    def set_assistant_instructions(body: dict, caller: Caller = Depends(require_secret)) -> dict:
        """Replace the scoped document and return its bounded, scrubbed value.

        The operator can edit project settings or direct the assistant in chat.
        Instructions persist even when the assistant is stopped. A change by
        anyone but the assistant tells the project's running Ratchet (issue 818).
        """
        try:
            # Uncoerced, as with the handoff: a non-string keeps the module's own
            # refusal rather than being stored as ``str()`` of whatever arrived.
            before, state = assistant.replace_instructions(body.get("instructions"))
        except AssistantError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        standing_orders.announce_permanent(_writer_kind(caller), project_scope.current(),
                                           before, state.instructions)
        return _instructions_reply(state, config.assistant_name)

    def _writer_kind(caller: Caller) -> str:
        """``assistant``, ``operator`` or ``connector``: who wrote a standing order."""
        return {CALLER_ASSISTANT: "assistant", CALLER_OPERATOR: "operator"}.get(caller.kind, "connector")

    def _order_author(caller: Caller) -> str:
        author = _writer_kind(caller)
        if author == "connector":
            raise HTTPException(status_code=403, detail="temporary standing orders are changed by the "
                                "operator or an assistant, not by a connector")
        return author

    def _order_change(action: str, caller: Caller, run) -> dict:
        author = _order_author(caller)
        workspace_id = project_scope.current()
        try:
            result = run(workspace_id, author)
        except temporary_orders.OrderConflict as exc:
            raise HTTPException(status_code=exc.status, detail={"message": str(exc), "current": exc.current}) from exc
        except temporary_orders.OrderError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        before, order = result
        told = temporary_orders.announce(
            action, order, author=author, workspace_id=workspace_id, before=before,
            session_id=caller.session_id if author == "assistant" else None,
            assistant_name=config.assistant_name)
        return {"order": order, **told}

    @app.get("/api/assistant/instructions/temporary", dependencies=guard)
    def temporary_orders_list() -> dict:
        """Every temporary order visible here, in force or not (issue 448)."""
        workspace_id = project_scope.current()
        return {
            "orders": temporary_orders.listing(workspace_id, named=True),
            "limits": {"title": temporary_orders.MAX_TITLE_CHARS, "text": temporary_orders.MAX_TEXT_CHARS,
                       "per_scope": temporary_orders.MAX_PER_SCOPE},
        }

    @app.post("/api/assistant/instructions/temporary", dependencies=guard, status_code=201)
    def temporary_order_add(body: Optional[dict] = None, caller: Caller = Depends(require_secret)) -> dict:
        """Add one {title, text, expires_at?, scope?}; scope ``all`` reaches every project."""
        return _order_change("added", caller,
                             lambda where, who: (None, temporary_orders.add(where, body or {}, author=who)))

    @app.patch("/api/assistant/instructions/temporary/{order_id}", dependencies=guard)
    def temporary_order_edit(order_id: str, body: Optional[dict] = None,
                             caller: Caller = Depends(require_secret)) -> dict:
        """Change the named fields; ``version`` is required and a stale one is 409."""
        return _order_change("edited", caller,
                             lambda where, who: temporary_orders.edit(where, order_id, body or {}, author=who))

    @app.delete("/api/assistant/instructions/temporary/{order_id}", dependencies=guard)
    def temporary_order_remove(order_id: str, version: Optional[str] = None,
                               caller: Caller = Depends(require_secret)) -> dict:
        """Delete one; ``?version=`` is required and a stale one is 409."""
        return _order_change("removed", caller,
                             lambda where, _who: (None, temporary_orders.remove(where, order_id, version)))

    @app.post("/api/assistant/requests", dependencies=guard)
    def assistant_request(body: dict, caller: Caller = Depends(require_secret)) -> dict:
        """Admit an authenticated host listener event to the assistant inbox."""
        if caller.kind != CALLER_OPERATOR:
            raise HTTPException(status_code=403, detail="only a host listener may submit transport events")
        try:
            return mention_routing.receive(body, mention_settings)
        except (ThreadError, AssistantError) as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc

    @app.get("/api/assistant/requests", dependencies=guard)
    def conversation_requests(caller: Caller = Depends(require_secret)) -> dict:
        return {"requests": project_requests.listing(project_scope.current(),
                                                     include_refused=caller.kind == CALLER_OPERATOR)}

    @app.post("/api/assistant/requests/{request_id}/reply", dependencies=guard)
    def conversation_reply(request_id: str, body: dict, caller: Caller = Depends(require_secret)) -> dict:
        try:
            return project_requests.reply(request_id, body.get("text"), workspace_id=project_scope.current(),
                                          session_id=caller.session_id)
        except ThreadError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc

    @app.post("/api/assistant/requests/{request_id}/park", dependencies=guard)
    def conversation_park(request_id: str, body: dict, caller: Caller = Depends(require_secret)) -> dict:
        if caller.kind != CALLER_OPERATOR:
            raise HTTPException(status_code=403, detail="only an operator may park an uncertain reply")
        return project_requests.park(request_id, body.get("reason"), workspace_id=project_scope.current())

    @app.post("/api/assistant/requests/{request_id}/release", dependencies=guard)
    def conversation_release(request_id: str, body: dict, caller: Caller = Depends(require_secret)) -> dict:
        """Release a known blocked request without sending or repeating work."""
        if caller.kind != CALLER_OPERATOR:
            raise HTTPException(status_code=403, detail="only an operator may release a blocked request")
        return project_requests.release(request_id, body.get("reason"), workspace_id=project_scope.current())

    @app.post("/api/threads/release", dependencies=guard)
    def thread_release(body: dict, caller: Caller = Depends(require_secret)) -> dict:
        """Give up this project's claim on a thread, or hand it to another project."""
        if not projects.enabled():
            raise HTTPException(status_code=409, detail="Thread claims exist only once projects are enabled.")
        operator = caller.kind == CALLER_OPERATOR
        if not operator and not caller.is_assistant:
            raise HTTPException(status_code=403, detail="only a project assistant or the operator may release a thread claim")
        try:
            return project_requests.release_thread(
                body.get("permalink"), workspace_id=project_scope.current(), to=body.get("to"),
                reason=body.get("reason"), by="operator" if operator else "assistant",
                bound=None if operator else project_api.capture().get("request_id"))
        except ThreadError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc

    @app.post("/api/assistant/pending", dependencies=guard)
    def assistant_pending() -> dict:
        """Take the digests the daemon spooled for the assistant, and clear them.

        A POST because it is **destructive**, and draining is what the module
        does: a cursor would need a reader identity, and the reader is a session
        that gets replaced on rotation (§8.3). Spelled as a safe method, a browser
        prefetch or a double-poll would silently eat the operator's digests.

        Nothing is lost by never calling it — the attention list the daemon
        computes mechanically is in ``/api/state`` and the history is in
        ``events.jsonl`` — and the *count* is on the status, so a UI can show that
        something is waiting without consuming it. An empty spool is ``[]`` and a
        200, which is most calls.

        **No digest is pushed to the assistant** (T89). The spool waits here until
        somebody takes it, and an idle session has no turn in which to call this —
        which is how a finished review once sat unread until it was evicted. The
        non-consuming signal is ``pending`` on ``GET /api/assistant``, and what the
        ``orchestrate`` taskdef does with it is arm a background watch on that
        count; this route is what the watch's wake-up calls, never what it polls.

        What *is* pushed, since issue #317, is one sentence saying this route has
        something for it — typed into the assistant's session by
        :meth:`lmer_platform.detect.Detector.nudge_once` when the spool has gone
        unread past the nudge interval beside a quiet assistant. It carries no
        digest and changes nothing here: the drain is still explicit, and still
        this route.
        """
        notes = assistant.take_pending()
        return {"pending": notes, "count": len(notes)}

    # The operator task list. Only the assistant files, edits and
    # withdraws; only the operator clears or notes, and those two spool a digest
    # to the assistant. Connectors are refused throughout.
    def _task_caller(caller: Caller, *, writer: str) -> None:
        if writer == "assistant" and not caller.is_assistant:
            raise HTTPException(status_code=403, detail="only the project's assistant may file or change tasks")
        if writer == "operator" and caller.kind != CALLER_OPERATOR:
            raise HTTPException(status_code=403, detail="only the operator may clear a task or send a note on it")

    def _task_call(action):
        try:
            return action()
        except operator_tasks.TaskError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        except AssistantError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        except StoreError as exc:
            raise HTTPException(status_code=503, detail=f"The task list is unavailable: {exc}") from exc

    def _task_run(body: dict) -> dict:
        """*body* with its ``run`` as the canonical key of a run tracked in this
        project; a run that is not refuses the filing, so the filer finds out (#753)."""
        if not isinstance(body, dict) or body.get("run") is None:
            return body
        key = operator_tasks.run_key(body["run"])
        if key is None or not projects.enabled():
            return {**body, "run": key}
        canonical = timetrack_runs.resolve_key(key)
        if canonical is None and len(timetrack_runs.slug_matches(key)) > 1:
            raise operator_tasks.TaskError(
                f"run {key} is ambiguous: more than one execution has that slug; name the uid")
        home = projects.run_home(canonical) if canonical else None
        if not home or home["project_id"] != project_scope.current():
            raise operator_tasks.TaskError(f"run {key} is not tracked in this project")
        return {**body, "run": canonical}

    def _task_effect(_task: dict) -> None:
        project_requests.effect()

    def _count_task(caller: Caller, task, *, kind: str = "task_clear") -> None:
        """Part 1 of #753 (D30): the task's project, and the run it was filed for."""
        run = task.get("run") if isinstance(task, dict) else None
        _count_action(caller, kind, may_start=True, workspace_id=project_scope.current(), run=run or None)

    def _spooler(note: Optional[str], *, cleared: bool, sent: dict):
        def spool(task: dict) -> None:
            project_requests.effect()
            text, kind, data = operator_tasks.digest(task, note, cleared=cleared, workspace_id=project_scope.current())
            sent["assistant_live"] = assistant.notify(text, kind=kind, data=data, required=True)
        return spool

    @app.get("/api/assistant/tasks", dependencies=guard)
    def operator_task_list(caller: Caller = Depends(require_secret)) -> dict:
        if caller.kind not in (CALLER_OPERATOR, CALLER_ASSISTANT):
            raise HTTPException(status_code=403, detail="the task list is for the operator and the assistant")
        return {"tasks": _task_call(operator_tasks.listing)}

    @app.post("/api/assistant/tasks", dependencies=guard, status_code=201)
    def operator_task_add(body: dict, caller: Caller = Depends(require_secret)) -> dict:
        project_requests.preflight()
        _task_caller(caller, writer="assistant")
        return _task_call(lambda: operator_tasks.add(_task_run(body), commit=_task_effect))

    @app.patch("/api/assistant/tasks/{task_id}", dependencies=guard)
    def operator_task_update(task_id: str, body: dict, caller: Caller = Depends(require_secret)) -> dict:
        project_requests.preflight()
        _task_caller(caller, writer="assistant")
        return _task_call(lambda: operator_tasks.update(task_id, _task_run(body), commit=_task_effect))

    @app.delete("/api/assistant/tasks/{task_id}", dependencies=guard)
    def operator_task_withdraw(task_id: str, caller: Caller = Depends(require_secret)) -> dict:
        project_requests.preflight()
        _task_caller(caller, writer="assistant")
        return {"task": _task_call(lambda: operator_tasks.remove(task_id, by="assistant", commit=_task_effect))}

    @app.post("/api/assistant/tasks/{task_id}/clear", dependencies=guard)
    def operator_task_clear(task_id: str, body: Optional[dict] = None, caller: Caller = Depends(require_secret)) -> dict:
        project_requests.preflight()
        _task_caller(caller, writer="operator")
        note = _task_call(lambda: operator_tasks.note_text((body or {}).get("note"), required=False))
        sent = {}
        task = _task_call(lambda: operator_tasks.remove(
            task_id, by="operator", commit=_spooler(note, cleared=True, sent=sent)))
        _count_task(caller, task)
        return {"task": task, "note": note, **sent}

    @app.post("/api/assistant/tasks/{task_id}/note", dependencies=guard)
    def operator_task_note(task_id: str, body: dict, caller: Caller = Depends(require_secret)) -> dict:
        project_requests.preflight()
        _task_caller(caller, writer="operator")
        note = _task_call(lambda: operator_tasks.note_text(body.get("note"), required=True))
        task = _task_call(lambda: operator_tasks.get(task_id))
        sent = {}
        _task_call(lambda: _spooler(note, cleared=False, sent=sent)(task))
        _count_task(caller, task, kind="task_note")
        return {"task": task, "note": note, **sent}

    @app.get("/api/assistant/config", dependencies=guard)
    def assistant_config() -> dict:
        """How the next incarnation will be run, and who decided (issue #234).

        Effective values, resolved through the standing chain **fresh** — the
        environment and ``config.json`` as they are now, never this app's
        boot-time config — because fresh is what the next start actually reads
        (:func:`lmer_platform.assistant._launch_settings`). Each key carries its
        ``source`` (``env`` / ``config.json`` / ``default``), which is the fact a
        settings screen needs to stop lying: an export shadows what the POST
        below persists, and a screen that appears to have no effect is a bad
        afternoon (the same reason ``binding_notice`` names its source).

        What the *running* incarnation was launched with is deliberately not
        here — it is on ``GET /api/assistant`` (``settings``), because it is a
        fact about the session, not about the configuration. The two differing
        is the normal state between a settings change and the next rotate.
        """
        return _assistant_config_reply()

    @app.post("/api/assistant/config", dependencies=guard)
    def set_assistant_config(body: dict) -> dict:
        """Persist assistant launch settings into ``config.json`` (issue #234).

        The stored layer and only it: an export stays an export (and keeps
        shadowing the file — the reply's ``source`` says so rather than letting
        the write look effective), and what lands in the file is what was sent,
        never an env-resolved value baked in where it would outlive the export
        (:func:`lmer_platform.config.update_stored`).

        Keys are the launch-setting names (including ``threads``) plus the integer settings
        (display-only ``dock_keep_last_notes`` from #465, ``checkin_window_seconds`` from #244, ``nudge_after_seconds`` and
        ``nudge_pending_threshold`` from #317, ``rotation_context_threshold`` from
        #446) and the booleans ``chat_show_transcript`` (#488), ``chat_tint_operator`` (#646),
        ``chat_enter_sends`` (#663) and ``chat_scroll_long_messages``,
        which are spelled as their config
        fields because they are not launch flags and do not share their
        short-name vocabulary. A boolean takes ``true``/``false`` (the JSON
        values, or the two words as strings) and nothing looser. Omitted keys
        are left alone, so this is a patch of exactly what the caller named.
        ``null`` — and the emptied text field a browser sends as ``""`` — clears
        the key, letting the layer below show through. Anything else must be a
        usable value: the caller is asking for a change, so an unusable one is
        refused with the field named (400), the posture every explicit ask gets
        here, while the warn-and-fall-back treatment is reserved for the standing
        layers read at start time.

        Nothing restarts on a write, deliberately: the running incarnation keeps
        its context window, the reply says so (``note``), and the rotate verb is
        one call away when the operator wants the new settings live. The integer
        settings need neither — the daemon's next tick reads them.
        """
        _refuse_worker_settings(body)
        if projects.enabled() and project_scope.current():
            project = projects.get(project_scope.current())
            settings = {**project["settings"], **{key: value for key, value in body.items()
                                                 if key != "workspace_id"}}
            projects.update(project["id"], {"settings": settings})
            return _assistant_config_reply({"changed": sorted(settings)})
        return _write_assistant_settings(body)

    def _write_assistant_settings(body: dict, changes: Optional[dict] = None) -> dict:
        changes = dict(changes or {})
        accepted = (
            sorted(ASSISTANT_SETTING_KEYS) + list(_INT_SETTING_KEYS) + list(_BOOL_SETTING_KEYS)
        )
        if not isinstance(body, dict) or not (body or changes):
            raise HTTPException(
                status_code=400,
                detail=(
                    "name at least one setting to change — "
                    f"{', '.join(accepted)}"
                ),
            )
        for key, value in body.items():
            if key in _INT_SETTING_KEYS:
                if value is None or (isinstance(value, str) and not value.strip()):
                    changes[key] = None
                    continue
                try:
                    changes[key] = validate_int_setting(key, value)
                except ConfigError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                continue
            if key in _BOOL_SETTING_KEYS:
                if value is None or (isinstance(value, str) and not value.strip()):
                    changes[key] = None
                    continue
                try:
                    changes[key] = validate_bool_setting(key, value)
                except ConfigError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                continue
            if key not in ASSISTANT_SETTING_KEYS:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"unknown assistant setting {key!r}: expected one of "
                        f"{', '.join(accepted)}"
                    ),
                )
            field = ASSISTANT_SETTING_KEYS[key][0]
            # Clearing is this route's own semantic — null, and the emptied
            # text field a browser sends as "" — everything else goes through
            # the ONE definition of a usable explicit value, shared with the
            # start/rotate overrides. The rules living in one place is the
            # point: a value this route persists is a value every later start
            # resolves, so a rule missed here would come back as a warning (or
            # worse) on every incarnation.
            if value is None or (isinstance(value, str) and not value.strip()):
                changes[field] = None
                continue
            try:
                changes[field] = validate_assistant_override(key, value)
            except ConfigError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            update_stored(changes)
        except ConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except StoreError as exc:
            raise _unreadable_config(exc) from exc
        return _assistant_config_reply({"changed": sorted(body)})

    def _slot_refusal(exc: SlotWriteRefused) -> HTTPException:
        """One refusal, in the shape ``web/src/api.js`` already unpacks.

        A structured detail rather than a bare sentence because two of these are
        things the view acts on rather than prints: a changed slot means reload
        and re-edit, and an occupied one means offer the confirm. The prose is
        still what gets shown.
        """
        return HTTPException(
            status_code=exc.status,
            detail=(
                {"code": exc.code, "message": exc.message}
                if exc.code else exc.message
            ),
        )

    def _store_slots(mutate: Callable[[list], list]) -> list:
        """Apply *mutate* to the slot list under the config write lock.

        *mutate* is handed the entries as the file has them **now** and answers
        the list to store; every precondition that compares against the current
        file is checked in there, so a concurrent write — this daemon's or an
        operator's editor — cannot slip between the check and the write
        (:func:`lmer_platform.config.mutate_stored`).

        Returns the entries as written.
        """
        try:
            stored = mutate_stored(
                lambda current: {"slots": mutate(_slot_entries(current))}
            )
        except SlotWriteRefused as exc:
            raise _slot_refusal(exc) from exc
        except ConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except StoreError as exc:
            raise _unreadable_config(exc) from exc
        return _slot_entries(stored)

    def _write_slot(name: str, mutate: Callable[[list], list]) -> dict:
        """:func:`_store_slots`, answering with the row *name* ended up with."""
        try:
            return _slot_row(config, _store_slots(mutate), name)
        except SlotWriteRefused as exc:  # pragma: no cover - see _slot_row
            raise _slot_refusal(exc) from exc

    def _slot_preview(name: str, mutate: Callable[[list], list]) -> dict:
        """The row *mutate* would produce, without writing (``dry_run``).

        Every check the write runs, and nothing written — which is what makes
        the form's verdict the row's verdict rather than a second opinion that
        agrees today. That includes the reads: a preview against a
        ``config.json`` nobody can read refuses in the same words the save
        would, rather than describing a host it never saw.
        """
        try:
            return _slot_row(config, mutate(_slot_entries()), name)
        except SlotWriteRefused as exc:
            raise _slot_refusal(exc) from exc

    @app.post("/api/slots", dependencies=guard)
    def create_slot(body: dict, dry_run: bool = Query(default=False)):
        """Declare a service slot (issue #256).

        ``{"name": …, "preset": …, "description": …}``. The preset must be one
        this host has: a slot is only a slot because its preset puts the session
        into service mode, so a name nothing resolves declares something that
        can never be used, and the row would say so after the save instead of
        the form saying so before it.

        ``?dry_run=true`` runs every check and writes nothing, answering with
        the row the slot *would* have — the editor's live preview. The write
        takes effect on the next fleet poll: ``slots`` is re-read per request
        now, so nothing has to be restarted.
        """
        unknown = sorted(set(body) - set(SLOT_BODY_KEYS))
        if unknown:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"unknown slot field(s): {', '.join(unknown)} — a slot is "
                    f"{', '.join(SLOT_BODY_KEYS)}"
                ),
            )
        try:
            name = _slot_text(body, "name")
            preset = _slot_text(body, "preset")
            if not name:
                raise SlotWriteRefused(400, "a slot needs a name")
            _addressable(name)
            if not preset:
                raise SlotWriteRefused(400, "a slot needs a preset")
            entry = {"name": name, "preset": _checked_preset(preset)}
            description = _slot_text(body, "description")
            if description:
                entry["description"] = description
            if "applicable_projects" in body:
                entry["applicable_projects"] = projects.validate_assignments(body["applicable_projects"])
        except SlotWriteRefused as exc:
            raise _slot_refusal(exc) from exc

        def mutate(entries: list) -> list:
            if _slot_at(entries, name)[1] is not None:
                raise SlotWriteRefused(
                    409,
                    f"this host already declares a service slot called "
                    f"{name!r}",
                    code="name_taken",
                )
            return entries + [entry]

        if dry_run:
            return _slot_preview(name, mutate)
        # 201 for the write and 200 for the preview, which is why the code is set
        # here rather than on the decorator: a dry run creates nothing.
        return JSONResponse(_write_slot(name, mutate), status_code=201)

    @app.put("/api/slots/{name}", dependencies=guard)
    def update_slot(
        name: str,
        body: dict,
        dry_run: bool = Query(default=False),
        confirm: bool = Query(default=False),
        if_match: Optional[str] = Header(default=None, alias="If-Match"),
    ) -> dict:
        """Change a slot's preset or description (issue #256).

        A patch of what the body names, applied **onto the stored entry** rather
        than replacing it: keys a newer build wrote survive, and so does the
        entry's position, which decides who wins the one-service-one-slot rule.

        ``If-Match`` carries the etag the row published. It is required, and a
        mismatch is a 412 rather than a merge: the other writer is an operator
        in an editor, and quietly winning the race is the failure this route
        exists to avoid.

        Changing the ``preset`` of a slot a live session holds re-binds what
        that session is running against, so it is refused unless
        ``?confirm=true``. An edit that leaves the binding where it is — a
        description, or a preset re-sent unchanged — is not gated.
        """
        unknown = sorted(set(body) - set(SLOT_EDIT_KEYS))
        if unknown:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"unknown slot field(s): {', '.join(unknown)} — an edit may "
                    f"change {', '.join(SLOT_EDIT_KEYS)}"
                ),
            )
        if not body:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"name at least one of {', '.join(SLOT_EDIT_KEYS)} to change"
                ),
            )
        try:
            preset = None
            if "preset" in body:
                preset = _slot_text(body, "preset")
                if not preset:
                    raise SlotWriteRefused(400, "a slot needs a preset")
                preset = _checked_preset(preset)
            # Only an actual change of binding is gated. A body that re-sends
            # the preset it already has is what the editor's live preview does
            # on every keystroke, and refusing that would make an occupied slot
            # impossible to even look at.
            #
            # A dry run is never gated: it writes nothing, so there is nothing
            # to refuse — and refusing it hid the very verdict the operator
            # needs in order to decide whether to confirm.
            _index, current = _slot_at(_slot_entries(), name)
            rebinding = (
                preset is not None
                and current is not None
                and current.preset != preset
            )
            if rebinding and not confirm and not dry_run:
                _refuse_if_occupied(config, name, "changing its preset")
        except SlotWriteRefused as exc:
            raise _slot_refusal(exc) from exc

        def mutate(entries: list) -> list:
            _matched_etag(entries, name, if_match)
            index, _definition = _slot_at(entries, name)
            edited = dict(entries[index])
            if "applicable_projects" in body:
                edited["applicable_projects"] = projects.validate_assignments(body["applicable_projects"])
            if preset is not None:
                edited["preset"] = preset
            if "description" in body:
                description = _slot_text(body, "description")
                if description:
                    edited["description"] = description
                else:
                    edited.pop("description", None)
            return entries[:index] + [edited] + entries[index + 1:]

        if dry_run:
            return _slot_preview(name, mutate)
        return _write_slot(name, mutate)

    @app.delete("/api/slots/{name}", dependencies=guard)
    def delete_slot(
        name: str,
        confirm: bool = Query(default=False),
        if_match: Optional[str] = Header(default=None, alias="If-Match"),
    ) -> dict:
        """Remove a slot (issue #256).

        Refused while a live session holds it unless ``?confirm=true``: the
        session keeps running either way — occupancy is derived from the
        registry, not from this file — but the guarantee it was spawned under
        stops being declared anywhere, and the next spawn against that dev
        service has nothing to refuse it.

        ``If-Match`` as on the edit, and for the same reason.

        **Every** entry carrying the name goes, not just the one the row is.
        ``parse_slots`` keeps the first usable entry for a name and skips the
        rest, so a file with two ``web`` entries shows one row sitting on a
        shadow — removing only the resolved index leaves the row on screen
        backed by the next entry, and the button reads as broken. An *edit*
        still lands on the resolved index alone (commit fe843af9): changing the
        slot means changing the definition in effect, while removing it means
        the name is gone.
        """
        removed: list = []

        def mutate(entries: list) -> list:
            _matched_etag(entries, name, if_match)
            kept = []
            for entry in entries:
                if _entry_name(entry) == name:
                    removed.append(entry)
                else:
                    kept.append(entry)
            return kept

        try:
            if not confirm:
                _refuse_if_occupied(config, name, "removing it")
        except SlotWriteRefused as exc:
            raise _slot_refusal(exc) from exc
        remaining = _store_slots(mutate)
        return {
            # The list, so a caller can see that a duplicate went with it.
            "removed": removed,
            "slots": len(remaining),
        }

    @app.post("/api/prune", dependencies=guard)
    def prune() -> dict:
        """Forget registry entries whose session process is gone.

        Separate from ``rescan`` on purpose: a stale entry is how a crashed run
        stays visible, so discarding it is an acknowledgement the operator makes
        explicitly rather than a side effect of refreshing the view.
        """
        removed = prune_dead(gone=reattach.gone_since_restart)
        return {"removed": removed, "count": len(removed)}

    return app
