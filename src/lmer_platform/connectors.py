"""Chat-thread connections the platform owns and can change while a run is up
(issue #412).

A connection is a **record** — one session, one thread — and a connector is a
**process the daemon runs and reconciles against those records**. Connecting
writes a record; disconnecting drops one; a daemon restart reattaches, because
the records are the state and reconcile is the only thing that acts on them.

The connectors themselves are the same ``lmer-slack-connector`` /
``lmer-matrix-connector`` entrypoints the CLI supervises as children, given a
supervisor address, that session's control token, a thread and the channel's
credentials. Those credentials come from the daemon's own environment and stay
there: a connector process is the daemon's child on the host, never anything a
container can read.

``docs/COMMS.md`` §9 has the operator-facing shape — the routes, the refusals
and what a thread is told.
"""
from __future__ import annotations

import logging
import math
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from ask_channel import bus

from lmer_cli import runref, thread_access
from lmer_cli.connector_delivery import RecoveryRequired, checkpoint_path, marker_path
from lmer_cli.connector_lifecycle import EXIT_RECOVERY, PLATFORM_SESSION_ENV
from lmer_cli.connector_ownership import Lease, OwnershipError, ThreadKey
from lmer_cli.connector_process import OwnedProcess, reclaim_orphan, spawn_child, spawn_owned
from lmer_cli.connector_recovery import Recovery
from lmer_cli.threads import ThreadError, ThreadRef, parse_thread

from slack_chat import budget as replies_budget
from slack_chat import registry as thread_registry
from slack_chat.client import CALL_WINDOW_SECONDS, SlackClient, SlackError, recent_calls
from slack_chat.connector import ATTACH_FROM_NOW_ENV, ATTACH_SINCE_ENV, poll_intervals
from matrix_chat.client import MatrixClient, MatrixError

from . import comms as platform_comms
from . import config, meta, open_threads, registry, runs, session_io, uploads
from .comms import comms_dir
from .store import (
    StoreError, ensure_state_dir, logs_dir, mutating, read_json, utc_now_iso,
    write_json,
)
from .transcripts import scrub_credentials

logger = logging.getLogger(__name__)

__all__ = [
    "THREADS_FILE", "SCHEMA", "CHANNEL_SLACK", "CHANNEL_MATRIX",
    "RECONCILE_SECONDS", "STOP_GRACE_SECONDS", "BACKOFF_MAX", "MAX_PER_SESSION",
    "ThreadError", "ThreadRef", "ThreadConnectors", "parse_thread",
    "threads_path", "register_connectors", "get_connectors", "ensure_connectors",
]

THREADS_FILE = "threads.json"
SCHEMA = 1

CHANNEL_SLACK = "slack"
CHANNEL_MATRIX = "matrix"

#: The hub's cadence, for the same reason: it is the interval at which the
#: registry is already re-read, so a connection follows its session's liveness
#: within one tick of everything else the daemon notices.
RECONCILE_SECONDS = 5.0

#: How long a connector gets to post its "disconnected" line and unwind before
#: it is killed.
STOP_GRACE_SECONDS = 47.0

BACKOFF_MAX = 30.0
REMOTE_TIMEOUT_SECONDS = 15.0

#: What this daemon writes into a thread-registry entry it owns, so a later
#: incarnation can tell its own orphan from somebody else's CLI session.
OWNER = "platform"

#: The same bound :func:`lmer_cli.threads.validate_thread_targets` puts on a
#: launch list. A session's connections and its launch targets are the same
#: thing here, so one number governs both.
MAX_PER_SESSION = 16

_MODULES = {
    CHANNEL_SLACK: "slack_chat.connector",
    CHANNEL_MATRIX: "matrix_chat.connector",
}

#: Thread context the CLI sets for a container. A connector process is given its
#: thread by ``--permalink``, so these are cleared from its environment rather
#: than left to disagree with the flag.
_THREAD_CONTEXT_ENV = (
    "LMER_SLACK_CHANNEL", "LMER_SLACK_THREAD_TS", "LMER_SLACK_PERMALINK",
    "LMER_MATRIX_ROOM_ID", "LMER_MATRIX_THREAD_EVENT", "LMER_MATRIX_PERMALINK",
    "LMER_FASTAPI_PORT",
)


def threads_path() -> Path:
    return comms_dir() / THREADS_FILE


@dataclass
class _Process:
    popen: object
    ref: ThreadRef
    since: str
    lease: Lease


class ThreadConnectors:
    """The records, the processes, and the loop that keeps them in step.

    *runner* builds a process from ``(argv, env, log_path)``; *matrix_client* and
    *slack_client* build the clients the two transports are asked for a thread's
    real identity. All three are injected so the reconcile logic can be exercised
    without a Slack workspace, a homeserver or a subprocess.
    """

    def __init__(
        self,
        *,
        path: Optional[Path] = None,
        runner: Optional[Callable] = None,
        matrix_client: Optional[Callable] = None,
        slack_client: Optional[Callable] = None,
        environ: Optional[dict] = None,
        platform_config: Optional[config.PlatformConfig] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.path = path if path is not None else threads_path()
        self._runner = runner if runner is not None else _spawn_process
        self._matrix_client = matrix_client if matrix_client is not None else _matrix_client
        self._slack_client = slack_client if slack_client is not None else _slack_client
        self._environ = os.environ if environ is None else environ
        self._platform_config = platform_config
        self._clock = clock
        self._lock = threading.RLock()
        self._sessions: dict = {}
        self._procs: dict = {}
        self._attempts: dict = {}
        self._next_attempt: dict = {}
        self._exits: dict = {}
        self._detail: dict = {}
        self._recovery: set = set()
        self._recovering: set = set()
        self._disconnected: set = set()
        self._room_ids: dict = {}
        self._room_misses: dict = {}
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._load()

    # -- state -----------------------------------------------------------------

    def _load(self) -> None:
        try:
            data = read_json(self.path)
        except StoreError as exc:
            logger.warning("platform_threads_unreadable path=%s error=%s", self.path, exc)
            return
        sessions = (data or {}).get("sessions")
        if not isinstance(sessions, dict):
            return
        for session_id, records in sessions.items():
            if not isinstance(session_id, str) or not isinstance(records, list):
                continue
            kept = [record for record in records if _is_record(record)]
            if kept:
                self._sessions[session_id] = kept

    def _save(self) -> None:
        snapshot = {session: list(records) for session, records in self._sessions.items()}
        try:
            ensure_state_dir(self.path.parent)
            with mutating(self.path):
                write_json(self.path, {"schema": SCHEMA, "sessions": snapshot})
        except StoreError as exc:
            logger.warning("platform_threads_unwritable path=%s error=%s", self.path, exc)

    def records(self, session_id: str) -> list:
        with self._lock:
            return [dict(record) for record in self._sessions.get(session_id, ())]

    def sessions(self) -> dict:
        with self._lock:
            return {
                session: [dict(record) for record in records]
                for session, records in self._sessions.items()
            }

    def drop_session(self, session_id: str) -> int:
        """Forget everything recorded for *session_id*. Returns how many went."""
        with self._lock:
            records = self._sessions.pop(session_id, [])
            if records:
                self._save()
        open_threads.forget_session(session_id)
        for record in records:
            self._stop_process((session_id, record["id"]))
            self._notify_disconnected(session_id, record)
            self._forget((session_id, record["id"]))
        return len(records)

    # -- connect / disconnect --------------------------------------------------

    def connect(self, session_id: str, permalink: object, *, by: str, open_: bool = False) -> dict:
        """Attach *session_id* to the thread *permalink* names; *open_* relays
        people without a grant too, once grants decide (#754).

        Every refusal happens before anything is written or started, so a
        refused connect leaves the fleet exactly as it was.
        """
        endpoint = self._require_control_plane(session_id)
        ref = self.prepare(permalink)
        with self._lock:
            records = self._sessions.get(session_id, [])
            if any(record["id"] == ref.id for record in records):
                raise ThreadError(
                    f"this run is already connected to that thread ({ref.id}) — "
                    "disconnect it first if you meant to reconnect",
                    status=409,
                )
            self._refuse_if_full(records)
            self._refuse_if_held_elsewhere(session_id, ref)
            record = _record(ref, by=by, origin="live")
            # Written once, before the connector can poll: open or not from its first post.
            (open_threads.mark if open_ else open_threads.clear)(session_id, record)
            self._sessions.setdefault(session_id, []).append(record)
            self._save()
        self._clear_backoff((session_id, ref.id))
        self._ensure((session_id, ref.id), record, endpoint=endpoint)
        logger.info(
            "platform_thread_connected session=%s thread=%s channel=%s by=%s",
            session_id, ref.id, ref.channel, by,
        )
        return self._with_runtime(session_id, record)

    def disconnect(self, session_id: str, thread_id: str) -> dict:
        with self._lock:
            records = self._sessions.get(session_id, [])
            for index, record in enumerate(records):
                if record["id"] == thread_id:
                    records.pop(index)
                    if not records:
                        self._sessions.pop(session_id, None)
                    self._save()
                    break
            else:
                raise ThreadError(
                    f"this run has no connection {thread_id!r}", status=404,
                )
        self._stop_process((session_id, record["id"]))
        open_threads.clear(session_id, record)
        self._notify_disconnected(session_id, record)
        self._forget((session_id, record["id"]))
        logger.info(
            "platform_thread_disconnected session=%s thread=%s", session_id, record["id"],
        )
        return record

    def _notify_disconnected(self, session_id: str, record: dict) -> None:
        """Tell the affected session once per loss, outside the connector lock."""
        key = (session_id, record["id"])
        with self._lock:
            if key in self._disconnected:
                return
            self._disconnected.add(key)
        entry = registry.read_session(session_id)
        if entry and entry.get("kind") == "assistant":
            logger.info("assistant_thread_disconnected session=%s thread=%s", session_id, record["id"])
            return
        try:
            platform_comms.ensure_hub().post(
                session_id, kind="message", channel="platform",
                text=f"thread disconnected: {record['label']}",
                meta={"notification_class": "connector_health"},
            )
        except (platform_comms.CommsError, session_io.SessionIOError) as exc:
            logger.warning(
                "platform_thread_disconnect_notice_failed session=%s thread=%s error=%s",
                session_id, record["id"], exc,
            )

    def require_room(self, session_id: str):
        """A control plane, and room for one more connection. Returns the endpoint.

        What :meth:`connect` checks first — and what *opening* a thread checks
        **before it posts a root message** (issue #429), because a refusal after
        the post leaves a thread in somebody's channel that nothing is listening
        to and nobody asked for.
        """
        endpoint = self._require_control_plane(session_id)
        with self._lock:
            self._refuse_if_full(self._sessions.get(session_id, []))
        return endpoint

    def _refuse_if_full(self, records: list) -> None:
        """Caller holds the lock, where the count and the append are one step."""
        if len(records) >= MAX_PER_SESSION:
            raise ThreadError(
                f"a run may hold at most {MAX_PER_SESSION} threads; this one "
                f"already has {len(records)}",
                status=409,
            )

    def adopt_launch_targets(self, session_id: str, targets, *, by: str) -> list:
        """Record a platform spawn's thread targets as connections.

        The spawn has already happened, so this refuses nothing: a target whose
        credentials are missing or whose room is encrypted becomes a record whose
        connector will not start, and says so through the runtime block, rather
        than a session that fails to launch over a thread.
        """
        recorded = []
        for target in targets or ():
            try:
                ref = self.prepare(target, checks=False)
            except ThreadError as exc:
                logger.warning(
                    "platform_thread_launch_target_unusable session=%s error=%s",
                    session_id, exc,
                )
                continue
            with self._lock:
                records = self._sessions.setdefault(session_id, [])
                if any(record["id"] == ref.id for record in records):
                    continue
                record = _record(ref, by=by, origin="launch")
                records.append(record)
                self._save()
            recorded.append(record)
        return recorded

    def refuse_held_targets(self, targets, *, besides: Optional[str] = None) -> None:
        """Refuse a launch naming a thread another live session already holds.

        The launch-time half of :meth:`_refuse_if_held_elsewhere`, called before a
        spawn has created anything, so a refused launch leaves no session, no
        record, no connector and no line in the thread (issue #413).

        Two holders are checked — a live session's record, and a holder outside
        this platform — and a platform-owned connector whose session is *not*
        live deliberately is not: that one is an orphan winding down, which every
        rotation passes through, and :meth:`_reclaim` deals with it.
        docs/COMMS.md §9 has both, and what *besides* (the session this launch
        replaces) keeps a rotation from refusing itself over.
        """
        for target in targets or ():
            try:
                ref = parse_thread(target)
            except ThreadError:
                # Not this check's to refuse: an unusable target is dropped with
                # a warning by adopt_launch_targets, not made fatal to a launch.
                continue
            ref = self._held_check_ref(ref, besides=besides)
            with self._lock:
                holder = self._live_holder(ref, besides=besides)
            if holder is not None:
                raise ThreadError(
                    f"{ref.permalink} is connected to {_run_label(holder)} — a "
                    "thread has one live session at a time. Disconnect it there, "
                    "or launch this one without that thread",
                    status=409,
                )
            outside = thread_registry.thread_holder(
                *ref.registry_key(), kind=ref.channel
            )
            if outside is not None and outside.get("owner") != OWNER:
                raise ThreadError(
                    f"{ref.permalink} already has an lmer session attached outside "
                    f"this platform (host process {outside.get('pid')}) — stop it, "
                    "or disconnect the thread there, then launch this one",
                    status=409,
                )

    def _held_check_ref(self, ref: ThreadRef, *, besides: Optional[str]) -> ThreadRef:
        """The identity :meth:`refuse_held_targets` checks *ref* under.

        The replaced session's own record is reused as it stands, with no
        transport read. Any other target must resolve; a refusal names the
        method that failed.
        """
        if besides is not None:
            with self._lock:
                for record in self._sessions.get(besides, ()):
                    if record["id"] == ref.id or record["permalink"] == ref.permalink:
                        return _ref_of(record)
        if ref.channel == CHANNEL_SLACK:
            self._require_slack_credentials()
        elif ref.key["room"].startswith("#"):
            self._require_matrix_credentials()
        try:
            return self._resolved(ref, require_resolution=True)
        except ThreadError as exc:
            method = "conversations.replies" if ref.channel == CHANNEL_SLACK else "room alias resolution"
            if exc.retry_after is not None:
                later = f"; rate limited, so retry in {math.ceil(exc.retry_after)}s or later"
            elif exc.transient:
                later = "; it is transient, but no retry time was given"
            else:
                later = ""
            if ref.channel == CHANNEL_SLACK and exc.transient:
                later += f"; {self._replies_volume()}"
            raise ThreadError(
                f"cannot check who holds {ref.permalink}: {method} failed ({exc}){later}",
                status=exc.status, transient=exc.transient, retry_after=exc.retry_after,
            ) from None

    def _replies_volume(self) -> str:
        """What this daemon spends of the token's ``conversations.replies`` budget.

        The first figure is measured, in this process. Connectors poll from
        processes of their own, so theirs is the configured rate. The host
        figure that follows is measured across every process on this host,
        a host ``lmer`` on the same token included.
        """
        poll, idle = poll_intervals(self._environ)
        with self._lock:
            live = sum(
                1 for proc in self._procs.values()
                if proc.ref.channel == CHANNEL_SLACK and proc.popen.poll() is None
            )
        every = f"every {poll:g}s" if idle <= poll else f"every {poll:g}s, slowing to {idle:g}s when quiet"
        return (
            f"recent conversations.replies calls: {recent_calls('conversations.replies')} from "
            f"this daemon in the last {CALL_WINDOW_SECONDS:g}s, plus {live} live Slack "
            f"connector(s) polling {every} (configured, at most {live * 60 / poll:g}/min)"
        ) + self._host_replies_volume()

    def _host_replies_volume(self) -> str:
        """What every process on this host drew from the token's budget: measured (#687)."""
        token = (self._environ.get("SLACK_BOT_TOKEN") or "").strip()
        if not token:
            return ""
        budget = replies_budget.Budget(token, environ=self._environ)
        try:
            drawn = budget.recent()
        except OSError:
            return ""
        return (
            f"; this host drew {sum(drawn.values())} in the last {replies_budget.WINDOW_SECONDS:g}s "
            f"({drawn[replies_budget.FOREGROUND]} foreground, {drawn[replies_budget.BACKGROUND]} "
            f"background) of its {budget.budget}/min budget ({replies_budget.BUDGET_ENV})"
        )

    def prepare(self, permalink: object, *, checks: bool = True) -> ThreadRef:
        """Parse *permalink* and check this host can actually serve it.

        *checks* off parses and nothing else — no credential refusal, no alias
        resolution, no encrypted-room probe. That is :meth:`adopt_launch_targets`,
        which records what a spawn has already done rather than deciding whether
        it may happen.
        """
        ref = parse_thread(permalink)
        if not checks:
            return self._resolved(ref)
        if ref.channel == CHANNEL_SLACK:
            self._require_slack_credentials()
            # Deciding, not recording: a `not_in_channel` from the resolution's
            # own `conversations.replies` is Slack saying this token cannot see
            # the thread, and connecting anyway starts a connector mirroring the
            # run into a channel nobody invited the bot to (issue #429 review,
            # round 2). `slack_thread` splits that from "could not be asked".
            return self._slack_rooted(ref, refuse_refusals=True)
        client = self._matrix_client(self._require_matrix_credentials())
        return thread_access.matrix_resolved(ref, client)

    def matrix_room_id(self, room: str, *, ask: bool = True) -> Optional[str]:
        """The room id *room* names, resolving an alias; ``None`` if it names none.

        Adoption keeps a record's ``#alias`` when it cannot be resolved
        (:meth:`_resolved`), while the record's connector resolves it itself
        and names the room by its id. A reader matching the two asks here. A
        resolution is kept for the daemon's life, as the connector keeps its
        own. ``None`` is a definitive answer: the directory has no such room,
        or there is no Matrix account to ask as, so no connector could join it
        either. A failure that could pass (no answer, a 429 or a 5xx) raises a
        transient :class:`ThreadError`, and so does an alias not yet known
        while *ask* is off. Either failure is kept for the server's
        ``retry_after``, at most ``BACKOFF_MAX``, so a burst asks once.
        """
        if room.startswith("!"):
            return room
        now = self._clock()
        with self._lock:
            known = self._room_ids.get(room)
            miss = self._room_misses.get(room)
        if known is not None:
            return known
        if miss is None or now >= miss[0]:
            if not ask:
                raise ThreadError(f"the matrix room {room} is not resolved yet", status=503, transient=True)
            miss = self._resolve_room(room)
            if isinstance(miss, str):
                return miss
        if miss[1]:
            raise ThreadError(f"cannot resolve the matrix room {room} now", status=503, transient=True)
        return None

    def _resolve_room(self, room: str):
        """The room id, or the ``(until, transient)`` miss now kept for *room*."""
        retry = None
        try:
            room_id = self._matrix_client(self._require_matrix_credentials()).resolve_room(room)
        except ThreadError as exc:
            transient, error = False, exc
        except MatrixError as exc:
            transient, retry, error = exc.transient, exc.retry_after, exc
        except Exception as exc:
            transient, error = True, exc
        else:
            if isinstance(room_id, str) and room_id.startswith("!"):
                with self._lock:
                    self._room_ids[room] = room_id
                    self._room_misses.pop(room, None)
                return room_id
            transient, error = False, "no room id"
        logger.warning("platform_thread_alias_unresolved room=%s transient=%s error=%s", room, transient, error)
        # From when the request ended, not *now*: a lookup that hangs for its
        # timeout would otherwise spend half the window before it is stored.
        miss = (self._clock() + min(BACKOFF_MAX, BACKOFF_MAX if retry is None else retry), transient)
        with self._lock:
            self._room_misses[room] = miss
        return miss

    def _resolved(self, ref: ThreadRef, *, require_resolution: bool = False) -> ThreadRef:
        """Resolve transport identity; launch refusals require a verified result.

        Adoption remains best-effort. See docs/COMMS.md for transport semantics.
        """
        if ref.channel == CHANNEL_SLACK:
            if require_resolution:
                self._require_slack_credentials()
            return self._slack_rooted(ref, require_resolution=require_resolution)
        if not ref.key["room"].startswith("#"):
            return ref
        try:
            room_id = self._matrix_client(self._require_matrix_credentials()).resolve_room(
                ref.key["room"]
            )
        except Exception as exc:
            if require_resolution:
                status = getattr(exc, "status", None)
                raise ThreadError(
                    f"cannot verify the matrix room {ref.key['room']}: {exc} — "
                    "retry once it can be resolved, or launch without that thread",
                    # MatrixError carries status=None when the homeserver never answered.
                    status=status if isinstance(status, int) else 502,
                    **thread_access.retry_hint(exc),
                ) from None
            logger.warning(
                "platform_thread_alias_unresolved room=%s error=%s", ref.key["room"], exc,
            )
            return ref
        if require_resolution and (not isinstance(room_id, str) or not room_id.startswith("!")):
            raise ThreadError(
                f"the homeserver did not identify the matrix room {ref.key['room']} — "
                "retry once it can be resolved, or launch without that thread", status=502,
            )
        return ThreadRef(
            channel=ref.channel,
            key={"room": room_id, "event": ref.key["event"]},
            permalink=ref.permalink,
            label=ref.label,
        )

    def _slack_rooted(self, ref: ThreadRef, *, refuse_refusals: bool = False,
                      require_resolution: bool = False) -> ThreadRef:
        """*ref* keyed by the thread root Slack reports for it.

        *refuse_refusals* is :func:`lmer_cli.thread_access.slack_thread`'s, and
        reaches :meth:`prepare`'s deciding path. The stronger
        *require_resolution* also refuses a client that cannot be built, because
        the held-thread check needs a verified identity before it can pass.
        """
        try:
            client = self._slack_client((self._environ.get("SLACK_BOT_TOKEN") or "").strip())
        except Exception as exc:
            if require_resolution:
                raise ThreadError(
                    f"cannot verify the Slack thread: {exc} — retry once Slack is available, "
                    "or launch without that thread", status=502,
                ) from None
            logger.warning("platform_thread_root_unresolved error=%s", exc)
            return ref
        return thread_access.slack_rooted(
            ref, client, refuse_refusals=refuse_refusals, require_resolution=require_resolution,
        )

    def drop_run(self, identity: tuple) -> int:
        """Forget the connections of every session belonging to *identity*.

        Forgetting a run drops what this orchestrator knew about it, and a thread
        it was mirrored into is part of that. The ordinary case is covered by the
        prune — a finished session leaves the registry and its records go with it
        — but a *crashed* session's entry is deliberately kept as the crash
        signal, so its records would outlive the run that was forgotten.
        """
        dropped = 0
        for session_id in list(self.sessions()):
            try:
                if runs.run_for_session(session_id) != identity:
                    continue
            except Exception:
                continue
            dropped += self.drop_session(session_id)
        return dropped

    def _require_control_plane(self, session_id: str):
        try:
            return session_io.control_endpoint(session_id)
        except session_io.ControlUnavailable as exc:
            raise ThreadError(str(exc), status=409) from None
        except session_io.SessionIOError as exc:
            raise ThreadError(str(exc), status=getattr(exc, "status", 409)) from None

    def _require_slack_credentials(self) -> None:
        thread_access.slack_token(self._environ)

    def _require_matrix_credentials(self):
        return thread_access.matrix_account(self._environ)

    def live_holder(self, ref: ThreadRef) -> Optional[str]:
        """Observe a recorded live connection before its connector has started."""
        with self._lock:
            return self._live_holder(ref)

    def _live_holder(self, ref: ThreadRef, *, besides: Optional[str] = None) -> Optional[str]:
        """The live session whose records claim *ref*, or ``None``.

        The records rather than the thread registry: a record is what this daemon
        decided, and it is true from the moment a connection is made rather than
        from the moment its connector gets as far as registering.
        """
        for other, records in self._sessions.items():
            if other == besides:
                continue
            if not any(record["id"] == ref.id for record in records):
                continue
            if registry.is_live(registry.read_session(other)):
                return other
        return None

    def _refuse_if_held_elsewhere(self, session_id: str, ref: ThreadRef) -> None:
        """A thread maps to one live session (operator decision, 2026-09-05).

        Two runs answering into one thread makes a human's reply ambiguous —
        neither the binding rule nor first-answer-wins spans sessions — so the
        rule the Slack listener already enforces for spawning holds for
        connecting too. The refusal names the holder, because the operator's next
        move is to disconnect it there.
        """
        holder_session = self._live_holder(ref, besides=session_id)
        if holder_session is not None:
            raise ThreadError(
                f"that thread is connected to {_run_label(holder_session)} — "
                "disconnect it there first, then connect it here",
                status=409,
            )
        holder = thread_registry.thread_holder(*ref.registry_key(), kind=ref.channel)
        if holder is None:
            return
        if holder.get("owner") == OWNER:
            # This daemon's own connector, for a session the scan above did not
            # find live — the seconds between a session dying and the reconcile
            # noticing, or an orphan of a previous incarnation. Telling the
            # operator to go and stop it would be wrong on both counts; what
            # helps is knowing it is on its way out.
            raise ThreadError(
                "that thread is still held by a connector this daemon is winding "
                f"down (host process {holder.get('pid')}) — try again in a moment",
                status=409,
            )
        raise ThreadError(
            "that thread already has an lmer session attached outside this "
            f"platform (host process {holder.get('pid')}) — stop it, or "
            "disconnect the thread there, then connect it here",
            status=409,
        )

    # -- recovery --------------------------------------------------------------

    def recover(self, session_id: str, thread_id: str, action: str, *, operation=None,
                remote_ref=None, acknowledge_duplicate=False, reason=None, by: str) -> dict:
        """Recover an exact host-side operation on a recorded thread."""
        if action not in ("inspect", "receipt", "retry", "clear"):
            raise ThreadError("recovery action must be inspect, receipt, retry or clear")
        if action != "inspect" and (not isinstance(operation, str) or not operation.strip()):
            raise ThreadError("select --operation from threads recover inspect")
        if remote_ref is not None and (not isinstance(remote_ref, str) or not remote_ref.strip()):
            raise ThreadError("remote_ref must be a nonempty string")
        if action == "clear" and (acknowledge_duplicate is not True or not isinstance(reason, str)
                                  or not reason.strip() or len(reason) > 1000):
            raise ThreadError("clear requires --acknowledge-duplicate and --reason (1–1000 characters)")
        reason = scrub_credentials(reason) if isinstance(reason, str) else None
        endpoint = self._require_control_plane(session_id)
        key = (session_id, thread_id)
        with self._lock:
            record = next((r for r in self._sessions.get(session_id, ()) if r["id"] == thread_id), None)
            if record is None:
                raise ThreadError(f"this run has no connection {thread_id!r}", status=404)
            if key in self._recovering:
                raise ThreadError("this thread already has a recovery in progress", status=409)
            self._collect_process(key)
            self._recovering.add(key)
        try:
            if action == "clear":
                logger.warning("platform_thread_clear_requested session=%s thread=%s operation=%s by=%s reason=%r",
                               session_id, thread_id, operation, by, reason)
            try:
                result = self._recover_record(record, endpoint, action, operation=operation,
                                              remote_ref=remote_ref, acknowledge_duplicate=acknowledge_duplicate)
            except (RecoveryRequired, OwnershipError, bus.BusError, OSError, ValueError) as exc:
                raise ThreadError(str(exc), status=409) from None
            except (SlackError, MatrixError) as exc:
                raise ThreadError(f"could not verify the remote receipt: {exc}", status=502) from None
            if action != "inspect":
                logger.info("platform_thread_recovered session=%s thread=%s action=%s operation=%s by=%s reason=%r",
                            session_id, thread_id, action, operation, by, reason)
            with self._lock:
                if not any(r is record for r in self._sessions.get(session_id, ())):
                    raise ThreadError("connection changed during recovery; refresh threads before restarting", status=409)
                if self._require_control_plane(session_id) != endpoint:
                    raise ThreadError("supervisor changed during recovery; refresh threads before restarting", status=409)
                if action != "inspect":
                    self._recovery.discard(key)
                    self._clear_backoff(key)
                    self._ensure(key, record, endpoint=endpoint, after_recovery=True)
                return {**result, "thread": self._with_runtime(session_id, record)}
        finally:
            with self._lock:
                self._recovering.discard(key)

    def _recover_record(self, record, endpoint, action, *, operation=None, remote_ref=None,
                        acknowledge_duplicate=False):
        ref = _ref_of(record)
        lease = Lease.acquire(ThreadKey(ref.channel, *ref.registry_key()), owner="platform-recovery")
        try:
            recovery = Recovery(lease)
            inspection = recovery.inspect()
            automatic = action == "automatic"
            if automatic:
                action = inspection["automatic_action"]
                operation = inspection["operation"]
            result = {"inspection": inspection, "action": action, "result": "parked"}
            if action is None or action == "inspect":
                return result
            client = bus.BusClient(bus.Endpoint(f"http://{endpoint.host}:{endpoint.port}", endpoint.token))
            if action == "retry":
                if inspection["possible_duplicate"]:
                    raise RecoveryRequired("outcome is unknown; plain retry is refused")
                message = recovery.retry(operation, client, automatic=automatic)
            elif action == "receipt":
                remote, sender = None, None
                if remote_ref:
                    if ref.channel == CHANNEL_SLACK:
                        remote = self._slack_client(thread_access.slack_token(self._environ))
                    else:
                        account = self._require_matrix_credentials()
                        remote, sender = self._matrix_client(account), account.user_id
                message = recovery.receipt(operation, client, remote_ref=remote_ref, remote=remote, sender=sender)
            else:
                message = recovery.clear(operation, acknowledge_duplicate=acknowledge_duplicate)
            result["result"] = message
            return result
        finally:
            lease.close()

    def _auto_recover(self, key, record, endpoint) -> bool:
        try:
            result = self._recover_record(record, endpoint, "automatic")
            if result["action"]:
                logger.info("platform_thread_recovered session=%s thread=%s action=%s operation=%s by=daemon",
                            *key, result["action"], result["inspection"]["operation"])
                return True
            reason = ("pending send outcome is unknown" if result["inspection"]["possible_duplicate"]
                      else "automatic retry limit reached")
        except Exception as exc:
            reason = str(exc)
        self._park_recovery(key, reason)
        return False

    def _park_recovery(self, key, reason):
        command = f"lmer-ctl threads recover {key[0]} {key[1]} inspect"
        detail = f"recovery required: {reason}; use {command}"
        with self._lock:
            self._exits[key] = EXIT_RECOVERY
            self._fail(key, detail)
            if key in self._recovery:
                return
            self._recovery.add(key)
        logger.warning("platform_thread_recovery_required session=%s thread=%s detail=%s",
                       *key, scrub_credentials(detail))

    # -- reading ---------------------------------------------------------------

    def listing(self, session_id: str) -> list:
        """One session's connections, each with what its connector is doing."""
        return [self._with_runtime(session_id, record) for record in self.records(session_id)]

    def _with_runtime(self, session_id: str, record: dict) -> dict:
        key = (session_id, record["id"])
        with self._lock:
            process = self._procs.get(key)
            running = process is not None and process.popen.poll() is None
            view = dict(record)
            view["running"] = running
            view["since"] = process.since if running else None
            view["last_exit"] = self._exits.get(key)
            view["detail"] = self._detail.get(key)
            view["attention"] = "recovery-required" if key in self._recovery else None
            if process is not None:
                try:
                    owner = process.lease.validate()
                    session = owner.get("session")
                    saved = read_json(checkpoint_path(process.lease.key, session)) if session else None
                    health = ((saved or {}).get("transport") or {}).get("_delivery_health", {})
                    view["delivery_health"] = health
                    failed = [f"{direction}: {item['failures']} failures ({item['error']})"
                              for direction, item in health.items() if item.get("failures")]
                    if failed and not view["attention"]:
                        view["attention"] = "delivery-retrying"
                        view["detail"] = "Delivery retrying; " + "; ".join(failed)
                except (OSError, ValueError, TypeError, KeyError, StoreError, OwnershipError):
                    logger.debug("platform_thread_delivery_health_unavailable session=%s thread=%s", *key)
        return view

    # -- the loop --------------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._reconcile_forever, name="lmer-thread-connectors", daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=STOP_GRACE_SECONDS + 5)
            if self._thread.is_alive():
                raise RuntimeError("connector reconciliation did not finish draining its child")
            self._thread = None
        for key in list(self._procs):
            self._stop_process(key)

    def _reconcile_forever(self) -> None:
        while not self._stop.is_set():
            try:
                self.reconcile()
            except Exception as exc:  # the loop must outlive one bad tick
                logger.warning("platform_thread_reconcile_failed error=%s", exc)
            self._stop.wait(RECONCILE_SECONDS)

    def reconcile(self) -> None:
        """Make the running processes equal the records of live sessions."""
        entries = {
            entry.get("id"): entry
            for entry in registry.list_sessions(live_only=False)
            if isinstance(entry, dict) and isinstance(entry.get("id"), str)
        }
        self._prune(entries)
        live = {
            session_id for session_id, entry in entries.items() if registry.is_live(entry)
        }
        with self._lock:
            wanted = {
                (session_id, record["id"]): record
                for session_id, records in self._sessions.items()
                if session_id in live
                for record in records
            }
            running = list(self._procs)
        for key in running:
            if key not in wanted:
                self._stop_process(key)
        for key, record in wanted.items():
            self._ensure(key, record)
        self._persist_cursors(live)

    def _persist_cursors(self, live: set) -> None:
        """Remember how far each attachment has read, where a stop cannot erase it.

        The supervisor holds every subscriber's position, which is the freshest
        answer — but a connector's *clean* stop acks ``final``, and that **removes
        the name** (``MessageLog.ack``). So a graceful daemon restart, which
        SIGTERMs every connector and lets each one stop cleanly, erased exactly
        the fact the next start needed: a launch-origin connection then fell back
        to the beginning and re-posted the session's whole journal into the
        thread. Measured on !290 review iteration 2, and reproduced here before
        this was written.

        A subscriber's name is its connection's id — the same digest of the same
        key — so one ``/healthz`` per session answers for every connection on it,
        and the record is where the answer survives the process that produced it.
        Only sessions that have connections are asked, and the file is written
        once per pass and only when something moved.
        """
        moved = False
        for session_id in sorted(live):
            with self._lock:
                records = list(self._sessions.get(session_id, ()))
            if not records:
                continue
            health = session_io.quiet_health(session_id)
            comms = (health or {}).get("comms")
            subscribers = comms.get("subscribers") if isinstance(comms, dict) else None
            if not isinstance(subscribers, dict):
                continue
            with self._lock:
                for record in self._sessions.get(session_id, ()):
                    seq = subscribers.get(record["id"])
                    if not isinstance(seq, int) or isinstance(seq, bool):
                        continue
                    if seq > record.get("cursor", -1):
                        record["cursor"] = seq
                        moved = True
        if moved:
            with self._lock:
                self._save()

    def _prune(self, entries: dict) -> None:
        """Drop records for sessions this host no longer knows about.

        Which is also how "forgetting a run drops its records" is honoured
        without the forget path having to know this module exists: a forgotten
        run's session is either already gone from the registry or goes when it
        ends, and its records go with the next tick.
        """
        if not entries:
            # A listing that came back empty is more likely a read that failed
            # than a host that has forgotten every session it ever ran, and the
            # records are a few hundred bytes: the next tick that sees anything
            # at all prunes them.
            return
        with self._lock:
            gone = [session for session in self._sessions if session not in entries]
            if not gone:
                return
            for session in gone:
                self._sessions.pop(session, None)
            self._save()
        for session in gone:
            open_threads.forget_session(session)
            for key in [k for k in list(self._exits) + list(self._detail) if k[0] == session]:
                self._forget(key)
            logger.info("platform_thread_records_pruned session=%s", session)

    # -- processes -------------------------------------------------------------

    def _ensure(self, key: tuple, record: dict, *, endpoint=None, after_recovery=False) -> None:
        with self._lock:
            if key in self._recovering and not after_recovery:
                return
            self._collect_process(key)
            if key in self._procs:
                return
            if self._clock() < self._next_attempt.get(key, 0.0):
                return
            # Inside the lock: a connect calls this too, and outside it a
            # reconcile tick landing between the poll and the spawn would start a
            # second connector for one connection. The spawn is a fork, and every
            # slow step (the stop's wait, the whole of a connector's life) is
            # outside.
            held = self._start(key, record, endpoint=endpoint)
        if held:
            self._notify_disconnected(key[0], record)

    def _collect_process(self, key):
        process = self._procs.get(key)
        if process is None or process.popen.poll() is None:
            return
        code = OwnedProcess(process.popen, process.lease).collect()
        self._procs.pop(key, None)
        self._exits[key] = code
        self._penalise(key)
        logger.info("platform_thread_connector_exited session=%s thread=%s code=%s", *key, code)

    def _start(self, key: tuple, record: dict, *, endpoint=None) -> Optional[str]:
        """Start the connector, returning the reason if another holder blocks it."""
        session_id, thread_id = key
        if endpoint is None:
            try:
                endpoint = session_io.control_endpoint(session_id)
            except session_io.SessionIOError as exc:
                self._fail(key, str(exc))
                return
        ref = _ref_of(record)
        health = session_io.quiet_health(session_id) or {}
        supervisor_session = health.get("session")
        if not isinstance(supervisor_session, str) or not supervisor_session:
            supervisor_session = None
        # Registry IDs name platform records; leases bind to authenticated supervisor IDs.
        held = self._reclaim(ref, key, supervisor_session=supervisor_session)
        if held is not None:
            self._fail(key, held)
            return held
        if marker_path(ThreadKey(ref.channel, *ref.registry_key())).exists():
            if not self._auto_recover(key, record, endpoint):
                return
        try:
            argv = self._argv(record, session_id)
            owned = spawn_owned(
                ThreadKey(ref.channel, *ref.registry_key()), argv,
                self._environment(endpoint, session_id, record),
                owner=OWNER, session=supervisor_session, permalink=ref.canonical,
                runner=self._runner, log_path=self._log_path(record),
            )
            popen = owned.popen
        except RecoveryRequired as exc:
            self._park_recovery(key, str(exc))
            return
        except Exception as exc:
            self._fail(key, f"the connector process would not start: {exc}")
            return
        with self._lock:
            self._procs[key] = _Process(popen=popen, ref=ref, since=utc_now_iso(), lease=owned.lease)
            self._disconnected.discard(key)
            self._recovery.discard(key)
            self._detail.pop(key, None)
            self._attempts.pop(key, None)
            self._next_attempt.pop(key, None)
            # Including the last exit code: a connection that died once and came
            # back reported `running: true` beside it for the rest of the
            # daemon's life, because only `connect()` ever cleared it.
            self._exits.pop(key, None)
        logger.info(
            "platform_thread_connector_started session=%s thread=%s pid=%s",
            session_id, thread_id, getattr(popen, "pid", None),
        )

    def _argv(self, record: dict, session_id: str) -> list:
        ref = _ref_of(record)
        argv = [
            sys.executable, "-m", _MODULES[record["channel"]],
            # The thread as resolved, not as pasted: see ``ThreadRef.canonical``.
            "--permalink", ref.canonical,
        ]
        store = self._upload_store(session_id)
        if store is not None:
            argv += [
                "--uploads-dir", str(store),
                "--container-uploads-dir", uploads.CONTAINER_UPLOADS_DIR,
            ]
        return argv

    def _log_path(self, record: dict) -> Path:
        """Where one connector's own output lands, beside the session logs."""
        name = str(record["id"]).replace(":", "-").replace("/", "-")
        return logs_dir() / f"connector-{name}.log"

    def _upload_store(self, session_id: str) -> Optional[Path]:
        try:
            name = self._platform_config.assistant_name if self._platform_config is not None else None
            return uploads.mounted_store(session_id, registry.read_session(session_id), name)
        except Exception:
            # A session with no store still gets a connector: what it loses is
            # files from the thread, not the conversation.
            return None

    def _environment(self, endpoint, session_id: str, record: dict) -> dict:
        env = dict(self._environ)
        if self._platform_config is not None:
            # These are host clients of this daemon, whose CLI overrides are
            # absent from saved config. Container URLs and control tokens differ.
            env[config.ENV_BIND_ADDRESS] = self._platform_config.bind_address
            env[config.ENV_BIND_PORT] = str(self._platform_config.bind_port)
            # The child launches from its interpreter directory, not the daemon cwd.
            env[config.ENV_SECRET_FILE] = str(self._platform_config.secret_path.absolute())
            # The connector renders the assistant's bus records and thread posts
            # with this name; carry the resolved value, not the daemon's env (#581).
            env[config.ENV_ASSISTANT_NAME] = self._platform_config.assistant_name
        for name in _THREAD_CONTEXT_ENV:
            env.pop(name, None)
        # Which kind of attachment this is, told to the one process that has to
        # act on it: a connection made *during* a session mirrors the
        # conversation from now on, while a launch target is meant to have seen
        # the whole of it. Without this a live connect posts the run's whole
        # journal into the thread, one message per record.
        env[ATTACH_FROM_NOW_ENV] = "1" if record.get("origin") == "live" else "0"
        # A launch hint only: a validated connector checkpoint takes precedence.
        cursor = record.get("cursor")
        if isinstance(cursor, int) and not isinstance(cursor, bool):
            env[ATTACH_SINCE_ENV] = str(cursor)
        env["LMER_SUPERVISOR_URL"] = f"http://{endpoint.host}:{endpoint.port}"
        # The "Sent by" line is looked up by this id; the supervisor knows only the
        # container's own (#574).
        env[PLATFORM_SESSION_ENV] = session_id
        # In the environment and not in argv: argv is readable from /proc by
        # every account on the host, and this is the credential that opens the
        # session's control plane.
        env["LMER_FASTAPI_TOKEN"] = endpoint.token
        return env

    def _forget(self, key: tuple) -> None:
        """Drop every runtime fact about a connection that no longer exists.

        These are keyed per (session, thread) and nothing else prunes them, so a
        host that has run many sessions would otherwise keep one entry each,
        forever, for connections it has already forgotten.
        """
        with self._lock:
            self._exits.pop(key, None)
            self._disconnected.discard(key)
            self._recovery.discard(key)
            self._detail.pop(key, None)
            self._attempts.pop(key, None)
            self._next_attempt.pop(key, None)

    def _stop_process(self, key: tuple) -> None:
        with self._lock:
            process = self._procs.get(key)
        if process is None:
            return
        try:
            OwnedProcess(process.popen, process.lease).stop(STOP_GRACE_SECONDS)
        except Exception:
            logger.exception("platform_thread_connector_stop_failed session=%s thread=%s", *key)
            return
        with self._lock:
            self._procs.pop(key, None)
            self._attempts.pop(key, None)
            self._next_attempt.pop(key, None)

    def _reclaim(self, ref: ThreadRef, key: tuple, *, supervisor_session=None) -> Optional[str]:
        """Reclaim only a validated connector child of a dead native owner."""
        holder_session = self._live_holder(ref, besides=key[0])
        if holder_session is not None:
            return f"that thread is connected to {_run_label(holder_session)}; waiting for its owner to release it"
        holder = thread_registry.thread_holder(*ref.registry_key(), kind=ref.channel)
        if holder is None:
            return None
        if holder.get("token") and holder.get("version") == 1:
            try:
                stopped = reclaim_orphan(
                    ThreadKey(ref.channel, *ref.registry_key()),
                    session=supervisor_session, canonical=ref.canonical,
                )
                return "validated orphan connector has been asked to stop" if stopped else None
            except Exception as exc:
                return f"connector ownership conflict: {exc}"
        return "a legacy connector claim is still live; stop its owner before attaching"

    def _fail(self, key: tuple, detail: str) -> None:
        with self._lock:
            changed = self._detail.get(key) != detail
            self._detail[key] = detail
            self._penalise(key)
        if changed:
            logger.warning(
                "platform_thread_connector_unavailable session=%s thread=%s reason=%s",
                key[0], key[1], detail,
            )

    def _penalise(self, key: tuple) -> None:
        attempts = self._attempts.get(key, 0) + 1
        self._attempts[key] = attempts
        self._next_attempt[key] = self._clock() + min(
            BACKOFF_MAX, 0.5 * (2 ** min(attempts, 6))
        )

    def _clear_backoff(self, key: tuple) -> None:
        with self._lock:
            self._attempts.pop(key, None)
            self._next_attempt.pop(key, None)
            self._detail.pop(key, None)
            self._exits.pop(key, None)


def _is_record(value: object) -> bool:
    return (
        isinstance(value, dict)
        and isinstance(value.get("id"), str)
        and value.get("channel") in _MODULES
        and isinstance(value.get("permalink"), str)
        and isinstance(value.get("key"), dict)
    )


def _record(ref: ThreadRef, *, by: str, origin: str) -> dict:
    """The persisted shape, in one place.

    It is a schema — what :func:`_is_record` validates and what the routes and
    the fleet payload serialise — and it was written out longhand at both the
    places that create one, so a field added to one and not the other reads back
    as valid and is missing something. :func:`_ref_of` is its inverse.
    """
    return {
        "id": ref.id,
        "channel": ref.channel,
        "permalink": ref.permalink,
        "label": ref.label,
        "key": dict(ref.key),
        "connected_at": utc_now_iso(),
        "by": by,
        "origin": origin,
    }


def _ref_of(record: dict) -> ThreadRef:
    return ThreadRef(
        channel=record["channel"],
        key=dict(record["key"]),
        permalink=record["permalink"],
        label=record.get("label") or record["permalink"],
    )


def _run_label(session_id: str) -> str:
    """How a refusal names the run holding a thread.

    The operator's next move is to go and disconnect it there, so the name has
    to be the one the fleet list shows: the run's title when it has one, and
    always the ``host/project/slug`` that finds it.
    """
    identity = runs.run_for_session(session_id)
    if identity is None:
        return f"session {session_id}"
    key = runref.compose(*identity)
    try:
        title = meta.read(*identity).title
    except Exception:
        title = None
    return f"{title} ({key})" if title else key


def _spawn_process(argv: list, env: dict, log_path: Optional[Path] = None, *, pass_fds=()):
    return spawn_child(argv, env, log_path, pass_fds=pass_fds)


def _slack_client(token: str):
    return SlackClient(token, timeout=REMOTE_TIMEOUT_SECONDS, retries=0)


def _matrix_client(account):
    return MatrixClient(account, timeout=REMOTE_TIMEOUT_SECONDS, pause_on_rate_limit=False)


_LOCK = threading.Lock()
_CONNECTORS: Optional[ThreadConnectors] = None


def register_connectors(connectors: Optional[ThreadConnectors]) -> None:
    global _CONNECTORS
    with _LOCK:
        _CONNECTORS = connectors


def get_connectors() -> Optional[ThreadConnectors]:
    """The registered component, or ``None`` — for a caller with somewhere else
    to go (the spawn's bookkeeping, which must not fail a running session)."""
    with _LOCK:
        return _CONNECTORS


def ensure_connectors() -> ThreadConnectors:
    """The registered component, or a passive one registered now.

    The daemon registers a started component before it serves; an app built
    without one (tests, an embedding caller) still needs the records and the
    refusals, so the routes get one whose reconcile thread is simply never
    started — the same bargain :func:`lmer_platform.comms.ensure_hub` makes.
    """
    global _CONNECTORS
    with _LOCK:
        if _CONNECTORS is None:
            _CONNECTORS = ThreadConnectors()
        return _CONNECTORS
