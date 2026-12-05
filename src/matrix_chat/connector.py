"""Matrix thread transport for the shared connector lifecycle.

See docs/COMMS.md and docs/CONNECTOR-RECOVERY.md for delivery and recovery.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import logging
import os
import re
import signal
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

import requests

from ask_channel import bus
from lmer_cli import person_access, thread_access, thread_posts
from lmer_cli.comms import MAX_REF_CHARS, off_thread
from lmer_cli.connector_delivery import RecoveryRequired
from lmer_cli.connector_lifecycle import PLATFORM_SESSION_ENV, ConnectorLifecycle
from lmer_cli.connector_ownership import ThreadKey
from lmer_cli.thread_access import UploadStore, outbound_file, withheld_note
from lmer_cli.util import get_bool_env
from matrix_bridge.scrub import scrub_text
from slack_chat.connector import (
    ATTACH_ACK, ATTACH_ACK_ENV, ATTACH_FROM_NOW_ENV, ATTACH_SINCE_ENV, DETACH_NOTE, detach_notice,
    _int_env, _with_references, answer_binding, attachment_notice, option_for, outbound_speaker,
    post_replay_notice, render_outbound as _render_slack, replay_stamp,
)

from .client import MatrixAccount, MatrixClient, MatrixError
from .crypto import BRIDGE_URL_ENV, NO_SESSION, CryptoError, encrypted_room_refusal
from .permalink import matrix_to_link, parse_matrix_permalink, thread_ref
from lmer_cli.assistant_mentions import route_connected_mention

logger = logging.getLogger(__name__)

__all__ = [
    "ConnectorConfig", "MatrixConnector", "render_outbound", "strip_reply_fallback",
    "resolve_thread_root", "CHANNEL", "SUBSCRIBER", "ATTACH_ACK", "DETACH_NOTE", "main",
]

CHANNEL = "matrix"
SUBSCRIBER = "matrix"

HOMESERVER_ENV = "LMER_MATRIX_HOMESERVER"
USER_ID_ENV = "LMER_MATRIX_USER_ID"
ACCESS_TOKEN_ENV = "LMER_MATRIX_ACCESS_TOKEN"
AUTHENTICATED_MEDIA_ENV = "LMER_MATRIX_AUTHENTICATED_MEDIA"
#: MXIDs whose replies may answer an operator-only question (#599). Unset or
#: empty means none may: there is no way to tell another bot account in the
#: room from a human, so that question is answered on Slack or the platform.
OPERATOR_USERS_ENV = "LMER_MATRIX_OPERATOR_USERS"

BUS_POLL_SECONDS = 25.0
SYNC_TIMEOUT_MS = 25000

#: How long an encrypted event waits for its room key to reach the bridge. A
#: key normally lands within a sync or two; one that has not arrived in ten
#: minutes was never sent to the bridge's device. Replies held because the
#: bridge was unreachable when the room turned encrypted wait for it unbounded,
#: capped only by :data:`MAX_UNDECRYPTED`.
UNDECRYPTED_GIVE_UP_SECONDS = 600.0
#: Held events are re-sent to the bridge on every sync; anyone in the room can
#: post events with session ids that will never resolve.
MAX_UNDECRYPTED = 200

#: Matrix bodies are not size-capped by the spec in practice, but a thread is
#: read on a phone; the bridge's cap.
MAX_BODY_CHARS = 3000

#: The reply fallback the spec removed (MSC2781): a first line quoting the
#: replied-to sender. Stripped only when it is actually there — a body that
#: merely starts with ``>`` (``>= 3.12 is required``) is text.
_FALLBACK_FIRST_LINE = re.compile(r"^> <@[^>]+>")

_MEDIA_TYPES = frozenset({"m.image", "m.file", "m.audio", "m.video"})
_TEXT_TYPES = frozenset({"m.text", "m.notice", "m.emote", None})


@dataclass(frozen=True)
class ConnectorConfig:
    supervisor_url: str
    supervisor_token: str = field(repr=False)
    homeserver: str
    user_id: str
    access_token: str = field(repr=False)
    room: str
    thread_event: str
    authenticated_media: bool = False
    #: See :data:`slack_chat.connector.ATTACH_ACK_ENV` — one rule, both transports.
    attach_ack: bool = True
    #: See :data:`slack_chat.connector.ATTACH_FROM_NOW_ENV`.
    attach_from_now: bool = False
    #: See :data:`slack_chat.connector.ATTACH_SINCE_ENV`.
    attach_since: Optional[int] = None
    uploads_dir: Optional[str] = None
    container_uploads_dir: Optional[str] = None
    #: Seconds to wait for a supervisor that is not up yet (the host CLI starts
    #: this connector before it launches the container).
    connect_budget: float = bus.DEFAULT_CONNECT_BUDGET
    #: See :data:`lmer_cli.connector_lifecycle.PLATFORM_SESSION_ENV`.
    platform_session: Optional[str] = None
    #: See :data:`matrix_chat.crypto.BRIDGE_URL_ENV`.
    bridge_url: Optional[str] = None
    #: See :data:`OPERATOR_USERS_ENV`.
    operator_users: frozenset = frozenset()

    @classmethod
    def from_env(
        cls,
        env=None,
        *,
        room: Optional[str] = None,
        thread_event: Optional[str] = None,
        supervisor_url: Optional[str] = None,
        supervisor_token: Optional[str] = None,
        uploads_dir: Optional[str] = None,
        container_uploads_dir: Optional[str] = None,
        attach_ack: Optional[bool] = None,
        attach_from_now: Optional[bool] = None,
        attach_since: Optional[int] = None,
    ) -> "ConnectorConfig":
        environ = os.environ if env is None else env
        if not (supervisor_url and supervisor_token):
            endpoint = bus.resolve_endpoint(environ)
            supervisor_url = supervisor_url or endpoint.url
            supervisor_token = supervisor_token or endpoint.token
        room = room or (environ.get("LMER_MATRIX_ROOM_ID") or "").strip()
        thread_event = thread_event or (environ.get("LMER_MATRIX_THREAD_EVENT") or "").strip()
        if not room or not thread_event:
            raise ValueError(
                "the connector needs a matrix thread: LMER_MATRIX_ROOM_ID and "
                "LMER_MATRIX_THREAD_EVENT, or a permalink"
            )
        homeserver = (environ.get(HOMESERVER_ENV) or "").strip()
        user_id = (environ.get(USER_ID_ENV) or "").strip()
        token = (environ.get(ACCESS_TOKEN_ENV) or "").strip()
        missing = [name for name, value in (
            (HOMESERVER_ENV, homeserver), (USER_ID_ENV, user_id), (ACCESS_TOKEN_ENV, token),
        ) if not value]
        if missing:
            raise ValueError(f"the matrix connector needs {', '.join(missing)} in the environment")
        return cls(
            supervisor_url=supervisor_url, supervisor_token=supervisor_token,
            homeserver=homeserver, user_id=user_id, access_token=token,
            room=room, thread_event=thread_event,
            authenticated_media=get_bool_env(AUTHENTICATED_MEDIA_ENV, False, env=environ),
            attach_ack=(
                get_bool_env(ATTACH_ACK_ENV, True, env=environ)
                if attach_ack is None else attach_ack
            ),
            attach_from_now=(
                get_bool_env(ATTACH_FROM_NOW_ENV, False, env=environ)
                if attach_from_now is None else attach_from_now
            ),
            attach_since=(
                _int_env(environ.get(ATTACH_SINCE_ENV))
                if attach_since is None else attach_since
            ),
            uploads_dir=uploads_dir, container_uploads_dir=container_uploads_dir,
            connect_budget=bus.connect_budget(environ),
            platform_session=(environ.get(PLATFORM_SESSION_ENV) or "").strip() or None,
            bridge_url=(environ.get(BRIDGE_URL_ENV) or "").strip() or None,
            # Comma-separated, as LMER_MATRIX_ALLOWED_USERS is (matrix_chat.listener).
            operator_users=frozenset(
                item.strip() for item in (environ.get(OPERATOR_USERS_ENV) or "").split(",") if item.strip()
            ),
        )

    @property
    def account(self) -> MatrixAccount:
        return MatrixAccount(homeserver=self.homeserver, user_id=self.user_id, access_token=self.access_token,
                             bridge_url=self.bridge_url)


def render_outbound(record: dict, questions: Optional[dict] = None) -> Optional[str]:
    """Thread text, or ``None`` for quiet notes and matrix's own records.

    The same rendering the Slack connector uses (numbered options, who answered
    from where, kind glyphs) keyed on *this* channel — a Slack record belongs in
    a matrix thread, and only matrix's own does not — scrubbed the way the fleet
    bridge scrubs everything it posts. A ``close`` renders as ``None`` here too:
    it stays on the bus, the platform and the transcript (issue #579).
    """
    text = _render_slack(record, questions, own_channel=CHANNEL, slack_markup=False)
    if text is None:
        return None
    text = scrub_text(text)
    if len(text) > MAX_BODY_CHARS:
        text = text[: MAX_BODY_CHARS - 1] + "…"
    return text


def strip_reply_fallback(body: str) -> str:
    """Drop a quoted reply fallback — and only a real one (issue #392's rule)."""
    if not _FALLBACK_FIRST_LINE.match(body or ""):
        return body
    lines = body.splitlines()
    index = 0
    while index < len(lines) and lines[index].startswith(">"):
        index += 1
    while index < len(lines) and not lines[index].strip():
        index += 1
    return "\n".join(lines[index:])


def resolve_thread_root(event: dict) -> str:
    """The thread an event belongs to: its ``m.thread`` root, else itself."""
    content = event.get("content") if isinstance(event.get("content"), dict) else {}
    relates = content.get("m.relates_to") if isinstance(content.get("m.relates_to"), dict) else {}
    if relates.get("rel_type") == "m.thread" and isinstance(relates.get("event_id"), str):
        return relates["event_id"]
    return str(event.get("event_id") or "")


class MatrixConnector(ConnectorLifecycle):
    _scrub = staticmethod(scrub_text)
    MAX_POST_CHARS = MAX_BODY_CHARS
    _transport_fields = ("_seen", "_next_batch", "_last_event_id", "_question_events", "_undecrypted",
                         "_held_events")
    _bus_poll_seconds = BUS_POLL_SECONDS

    def __init__(
        self,
        config: ConnectorConfig,
        *,
        matrix: Optional[MatrixClient] = None,
        bus_client: Optional[bus.BusClient] = None,
        clock: Callable[[], float] = time.monotonic,
        notify: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.config = config
        self.subscriber = SUBSCRIBER + ":" + hashlib.sha256(
            f"{config.room}:{config.thread_event}".encode("utf-8")
        ).hexdigest()[:16]
        self._matrix = matrix
        self._bus = bus_client
        self._notify = notify
        self._stop = threading.Event()
        self._threads_lock = threading.Lock()
        self._threads: list = []
        self.room_id: Optional[str] = None
        self._seen: set = set()
        self._last_event_id: Optional[str] = None
        self._bus_cursor = 0
        self._launch_settings: Optional[dict] = None
        self._next_batch: Optional[str] = None
        self._names: dict = {}
        #: question id → the event this connector posted for it, for `_replies_to`
        self._question_events: dict = {}
        #: event id → ``{"event", "since"}``: thread events whose room key has
        #: not reached the bridge yet. Wall-clock, since it outlives a restart.
        self._undecrypted: dict = {}
        self._wall_clock = time.time
        self.encrypted = False
        #: questions whose one free-text chance has been used
        self._answered_freely: set = set()
        self._holds = person_access.Holds("matrix_connector")
        #: Human events held while the daemon cannot say who posted them (#754),
        #: kept here because the sync token has moved past them.
        self._held_events: list = []
        #: questions whose thread has been told who may answer them (#754)
        self._answer_refusals: set = set()
        #: Whether the thread has been told this connector is listening.
        self._announced = False
        #: Whether the thread has been told why no reply here answers an
        #: operator-only question (OPERATOR_USERS_ENV unset).
        self._operator_list_noted = False
        #: Who wrote the events this bot account sent (#427).
        self._posters = thread_posts.Attribution(
            poster_of=lambda event: thread_posts.poster_from_matrix(event.get("content")),
            ref_of=lambda event: event.get("event_id"),
            session_of=self._own_session,
            clock=clock,
            warn=lambda note: logger.warning(
                "matrix_connector_unattributed_post note=%s", note,
            ),
        )
        self.failures = 0
        self._init_lifecycle()

    @property
    def matrix(self) -> MatrixClient:
        if self._matrix is None:
            self._matrix = MatrixClient(self.config.account)
        return self._matrix

    @property
    def bus(self) -> bus.BusClient:
        if self._bus is None:
            self._bus = bus.BusClient(
                bus.Endpoint(url=self.config.supervisor_url, token=self.config.supervisor_token)
            )
        return self._bus

    # -- lifecycle -------------------------------------------------------------

    def connect(self):
        room_id = self.matrix.resolve_room(self.config.room)
        self._acquire(ThreadKey(CHANNEL, room_id, self.config.thread_event))
        try:
            try:
                self.matrix.join(room_id)
            except MatrixError as exc:
                logger.info("matrix_connector_join_skipped room=%s error=%s", room_id, exc)
            if self.matrix.room_is_encrypted(room_id):
                self._require_crypto(room_id)
                self.encrypted = True
        except BaseException:
            self._lease.close()
            self._lease = self._state = None
            raise
        self.room_id = room_id
        return room_id


    def _require_crypto(self, room_id: str) -> None:
        """Refuse an encrypted room unless the bridge lends this token its device."""
        crypto = self.matrix.crypto if self.matrix.can_encrypt else None
        if crypto is None:
            raise MatrixError(encrypted_room_refusal(room_id))
        try:
            identity = crypto.whoami()
        except CryptoError as exc:
            raise MatrixError(f"room {room_id} is end-to-end encrypted, and {exc}",
                              status=exc.status, transient=exc.transient) from exc
        if identity.get("user_id") != self.config.user_id:
            raise MatrixError(
                f"room {room_id} is end-to-end encrypted, and lmer-matrix-bridge's device belongs to "
                f"{identity.get('user_id')}, not {self.config.user_id} — set {USER_ID_ENV} to the "
                "bridge's appservice user"
            )
        logger.info("matrix_connector_encrypted room=%s device=%s", room_id, identity.get("device_id"))

    def _warn(self, message: str) -> None:
        """Loud on both sides: the host `lmer` process configures no logging."""
        logger.warning("matrix_connector_gave_up reason=%s", message)
        if self._notify is not None:
            self._notify(message)

    def _own_session(self) -> Optional[str]:
        """This session's id, as its own supervisor gives it (#427)."""
        try:
            session = self.bus.health().get("session")
        except (bus.BusError, bus.NoChannel) as exc:
            logger.debug("matrix_connector_session_unknown error=%s", exc)
            return None
        return session if isinstance(session, str) and session else None


    # -- outbound: bus → thread --------------------------------------------------


    def _mirror_content(self) -> dict:
        """Identify our own echoes and attribute live posts for other runs."""
        return thread_posts.matrix_content(
            thread_posts.Poster.for_session(self._posters.session)
        )

    def _post_outbound(self, record, questions):
        self._ensure_ready()
        rendered = self._rendered(record, lambda item: render_outbound(item, questions), outbound_speaker)
        if rendered is None:
            return True
        text, footer = rendered
        def remember(receipt):
            self._seen.add(receipt)
            self._posters.wrote(receipt)
            self._last_event_id = receipt
            if record.get("kind") == "question" and record.get("id"):
                self._question_events[record["id"]] = receipt
        self._deliver_part(record, "text", {"text": text, **({"footer": footer} if footer else {})},
                           lambda: self.matrix.send_thread_text(
                               self.room_id, self.config.thread_event, text,
                               last_event_id=self._last_event_id, extra=self._mirror_content(),
                               footer=footer), remember)
        if (record.get("meta") or {}).get("thread"):
            return True  # its files went to the thread it names
        for index, item in enumerate(record.get("attachments") or []):
            if isinstance(item, dict):
                self._post_attachment(item, record=record, index=index)
        return True

    def _post_attachment(self, item, *, record=None, index=0):
        self._ensure_ready()
        source = record if record is not None else {"attachment": item}
        part = f"file:{index}"
        name = scrub_text(str(item.get("name") or "file"))
        def remember(receipt):
            self._seen.add(receipt)
            self._posters.wrote(receipt)
            self._last_event_id = receipt
        with self._state.outbound:
            pending = self._state.begin(source)
            existing = pending["parts"].get(part)
            if existing:
                payload = existing["payload"]
            else:
                note = None
                media_type = str(item.get("media_type") or "application/octet-stream")
                if not self.config.authenticated_media:
                    note = withheld_note(name, f"set {AUTHENTICATED_MEDIA_ENV}=1 once the homeserver requires authentication for media")
                else:
                    prepared = outbound_file(
                        item, UploadStore.of(self.config.uploads_dir, self.config.container_uploads_dir),
                    )
                    if prepared.withheld is not None:
                        note = prepared.note
                    else:
                        clean = prepared.data
                if note is not None:
                    payload = {"text": note, "index": index}
                    footer = (self._footer() if record is None
                              else self._record_footer(record, outbound_speaker))
                    if footer:
                        payload["footer"] = footer
                else:
                    identity = {"index": index, "name": name, "sha256": hashlib.sha256(clean).hexdigest(),
                                "size": len(clean), "media_type": media_type}
                    with self._state.lock:
                        upload = pending.setdefault("uploads", {}).get(part)
                        if upload and upload["identity"] != identity:
                            raise RecoveryRequired("pending attachment bytes changed")
                    if upload is None:
                        if self.matrix.encrypts(self.room_id):
                            upload = {"identity": identity, "file": self.matrix.upload_encrypted(clean)}
                        else:
                            mxc = self.matrix.upload(clean, content_type=media_type, filename=name)
                            upload = {"identity": identity, "mxc": mxc}
                        with self._state.lock:
                            pending["uploads"][part] = upload
                            self._state.save()
                    payload = {**identity, **{key: upload[key] for key in ("mxc", "file") if key in upload}}
            def send():
                if "text" in payload:
                    return self.matrix.send_thread_text(
                        self.room_id, self.config.thread_event, payload["text"],
                        last_event_id=self._last_event_id, msgtype="m.notice",
                        footer=payload.get("footer"))
                if "file" in payload:
                    return self.matrix.send_thread_file(
                        self.room_id, self.config.thread_event, file=payload["file"], name=payload["name"],
                        media_type=payload["media_type"], size=payload["size"],
                        last_event_id=self._last_event_id, extra=self._mirror_content())
                return self.matrix.send_thread_file(
                    self.room_id, self.config.thread_event, mxc=payload["mxc"], name=payload["name"],
                    media_type=payload["media_type"], size=payload["size"], last_event_id=self._last_event_id,
                    extra=self._mirror_content())
            self._deliver_part(source, part, payload, send, remember)
            if record is None:
                self._state.finish(lambda: None)

    def _note(self, text, *, connection_notice=False):
        self._ensure_ready()
        self._notice(text, "note")

    # -- inbound: thread → bus ---------------------------------------------------

    def _room_filter(self) -> dict:
        return {
            "room": {
                "rooms": [self.room_id],
                "timeline": {"limit": 50, "types": ["m.room.message", "m.room.encrypted", "m.room.encryption"]},
                "state": {"lazy_load_members": True, "types": ["m.room.encryption"]},
                "ephemeral": {"types": []},
                "account_data": {"types": []},
            },
            "presence": {"types": []},
            "account_data": {"types": []},
        }

    def _inbound_loop(self):
        self._loop("inbound", self._inbound_once)

    @property
    def thread_label(self) -> str:
        """The thread identity shown in an attach notice."""
        return f"the matrix thread {self.config.thread_event} in {self.room_id}"

    def replay(self) -> int:
        """Announce the full thread snapshot and take the token for live events."""
        self._ensure_ready()
        events = []
        try:
            events.append(self.matrix.get_event(self.room_id, self.config.thread_event))
        except MatrixError as exc:
            logger.warning("matrix_connector_root_unreadable event=%s error=%s", self.config.thread_event, exc)
        events.extend(self.matrix.thread_events(self.room_id, self.config.thread_event, limit=None))
        initial = self.matrix.sync(filter_body=self._room_filter(), timeout_ms=0)
        rooms = ((initial.get("rooms") or {}).get("join") or {})
        room = rooms.get(self.room_id) or {}
        self._watch_encryption(room)
        timeline = ((room.get("timeline") or {}).get("events") or [])
        events.extend(
            event for event in timeline
            if isinstance(event, dict) and resolve_thread_root(event) == self.config.thread_event
        )
        if self.encrypted:
            # History that will not decrypt now is neither counted nor waited for.
            events = [plain or event for event, (plain, _problem)
                      in zip(events, self.matrix.decrypt_events(self.room_id, events))]
        snapshot = {
            event["event_id"]: event for event in events
            if isinstance(event, dict) and isinstance(event.get("event_id"), str)
            and event.get("type") in (None, "m.room.message")
            and not (event.get("sender") == self.config.user_id
                     and (event.get("content") or {}).get("net.20c.lmer.connection") is True)
        }
        ordered = sorted(snapshot.values(), key=lambda event: event.get("origin_server_ts", 0))
        posted = int(self._post_replay(ordered)) if ordered else 0
        with self._state.lock:
            for event in events:
                if isinstance(event.get("event_id"), str):
                    self._seen.add(event["event_id"])
            self._next_batch = initial.get("next_batch")
            self._state.save()
        return posted

    def sync_once(self):
        self._ensure_ready()
        resumed = self._resume_pending_inbound()
        body = self.matrix.sync(since=self._next_batch, filter_body=self._room_filter(), timeout_ms=SYNC_TIMEOUT_MS)
        rooms = ((body.get("rooms") or {}).get("join") or {})
        room = rooms.get(self.room_id) or {}
        self._watch_encryption(room)
        events = ((room.get("timeline") or {}).get("events") or [])
        thread = [event for event in events
                  if isinstance(event, dict) and resolve_thread_root(event) == self.config.thread_event]
        thread = self._readable(thread)
        try:
            with self._state.lock:
                inbound = []
                for event in thread:
                    relay, poster = self._inbound(event)
                    if relay:
                        inbound.append((event, poster))
                    else:
                        self._undecrypted.pop(event.get("event_id"), None)
                if self._held_events:
                    # A hold stops relaying, not fetching (#754): new human events
                    # queue behind the held ones, and the token keeps up.
                    self._hold_events(event for event, poster in inbound if poster is None)
                    inbound = [(event, poster) for event, poster in inbound if poster is not None]
                ready = self._posters.due() + inbound
                self._state.save()
            posted = resumed + self._drain_held()
            for index, (event, poster) in enumerate(ready):
                try:
                    relayed = self._post_inbound(event, poster)
                except person_access.PosterUnknown as exc:
                    # Held, not failed (#754): this and the later human events are
                    # kept, in order; own posts stay with the attribution queue,
                    # which offers them again.
                    with self._state.lock:
                        self._hold_events(item for item, who in ready[index:] if who is None)
                        self._state.save()
                    self._holds.held(exc)
                    break
                if relayed:
                    posted += 1
                with self._state.lock:
                    self._posters.ack(event)
                    # Only now: a held event is in no later sync batch, so
                    # releasing it before it is handled would lose it.
                    self._undecrypted.pop(event.get("event_id"), None)
                    self._state.save()
            with self._state.lock:
                # Every event of this batch is handled, queued in _held_events,
                # or with the attribution queue: the token moves on.
                self._next_batch = body.get("next_batch") or self._next_batch
                self._state.save()
            return posted
        finally:
            self._posters.release()

    def _hold_events(self, events) -> None:
        """Queue human events behind the held ones, once each. Caller holds the lock."""
        queued = {event.get("event_id") for event in self._held_events}
        for event in events:
            if event.get("event_id") not in queued:
                self._held_events.append(event)
                queued.add(event.get("event_id"))
            self._undecrypted.pop(event.get("event_id"), None)

    def _drain_held(self) -> int:
        """Relay the held events, in order, once the hold's pause has passed;
        each leaves the queue as soon as it is relayed."""
        posted = 0
        if not self._held_events or not self._holds.due():
            return posted
        while True:
            with self._state.lock:
                if not self._held_events:
                    break
                event = self._held_events[0]
            try:
                relayed = self._post_inbound(event)
            except person_access.PosterUnknown as exc:
                self._holds.held(exc)
                return posted
            with self._state.lock:
                if self._held_events and self._held_events[0].get("event_id") == event.get("event_id"):
                    self._held_events.pop(0)
                self._state.save()
            posted += int(bool(relayed))
        self._holds.clear()
        return posted

    def _readable(self, thread: list) -> list:
        """*thread* with encrypted events decrypted, plus held ones whose key
        has now arrived; what still cannot be read is held or dropped."""
        with self._state.lock:
            held = [entry["event"] for entry in self._undecrypted.values()]
            candidates = held + [event for event in thread if event.get("event_id") not in self._undecrypted]
        sealed = [event for event in candidates if event.get("type") == "m.room.encrypted"]
        if not sealed:
            return candidates
        if not self.encrypted:
            clear = [event for event in candidates if event.get("type") != "m.room.encrypted"]
            try:
                # Anyone can send m.room.encrypted; only the room's state says
                # whether it is encrypted.
                turned = (self.matrix.can_encrypt and self.matrix.room_is_encrypted(self.room_id)
                          and self._turn_encrypted())
            except MatrixError as exc:
                if not exc.transient:
                    raise
                logger.warning("matrix_connector_encryption_unconfirmed room=%s error=%s", self.room_id, exc)
                self._hold([(event, NO_SESSION) for event in sealed], bridge_down=True)
                return clear
            if not turned:
                with self._state.lock:
                    for event in sealed:
                        self._undecrypted.pop(event.get("event_id"), None)
                logger.warning("matrix_connector_encrypted_event room=%s events=%d",
                               self.room_id, len(sealed))
                return clear
        results = self.matrix.decrypt_events(self.room_id, candidates)
        readable = [plain for plain, _problem in results if plain is not None]
        self._hold([(event, problem) for event, (plain, problem) in zip(candidates, results) if plain is None])
        return readable

    def _hold(self, failed, *, bridge_down=False) -> None:
        """Keep events whose key may still arrive; drop the rest, the overdue
        and the oldest past :data:`MAX_UNDECRYPTED`. While *bridge_down* the
        key-arrival clock does not run: it starts once the bridge answers."""
        now = self._wall_clock()
        with self._state.lock:
            for event, problem in failed:
                event_id = event.get("event_id")
                entry = self._undecrypted.setdefault(event_id, {"event": event, "since": now})
                if bridge_down:
                    entry["bridge_down"] = True
                    continue
                if entry.pop("bridge_down", False):
                    entry["since"] = now
                if problem != NO_SESSION or now - entry["since"] > UNDECRYPTED_GIVE_UP_SECONDS:
                    self._drop_undecrypted(event_id, problem)
            while len(self._undecrypted) > MAX_UNDECRYPTED:
                oldest = min(self._undecrypted, key=lambda key: self._undecrypted[key]["since"])
                self._drop_undecrypted(oldest, "too many held")

    def _drop_undecrypted(self, event_id, reason) -> None:
        entry = self._undecrypted.pop(event_id, None) or {}
        logger.warning(
            "matrix_connector_undecryptable_dropped room=%s event=%s sender=%s reason=%s",
            self.room_id, event_id, (entry.get("event") or {}).get("sender"), reason,
        )

    def _watch_encryption(self, room: dict) -> None:
        """Switch over when a sync batch carries the room's m.room.encryption."""
        if self.encrypted:
            return
        events = (((room.get("state") or {}).get("events") or [])
                  + ((room.get("timeline") or {}).get("events") or []))
        if not any(isinstance(event, dict) and event.get("type") == "m.room.encryption"
                   and event.get("state_key") == "" for event in events):
            return
        try:
            self._turn_encrypted()
        except MatrixError as exc:
            # Sends are sealed already; its encrypted replies are held until
            # the bridge answers.
            logger.warning("matrix_connector_encryption_unconfirmed room=%s error=%s", self.room_id, exc)

    def _turn_encrypted(self) -> bool:
        """The room turned encryption on after connect: borrow the bridge from
        now on, or say why not. Either way nothing more goes out in the clear.
        A transient bridge failure raises."""
        self.matrix.note_encrypted(self.room_id)
        try:
            self._require_crypto(self.room_id)
        except MatrixError as exc:
            if exc.transient:
                raise
            logger.warning("matrix_connector_encrypted_event room=%s error=%s", self.room_id, exc)
            return False
        self.encrypted = True
        return True

    def _relayable(self, event: dict) -> bool:
        """Whether this is a message event this connector has not already had.
        Which thread it belongs to is the caller's question, not this one's."""
        if not isinstance(event, dict) or event.get("type") not in (None, "m.room.message"):
            return False
        if not isinstance(event.get("sender"), str):
            return False
        event_id = event.get("event_id")
        if not isinstance(event_id, str) or event_id in self._seen:
            return False
        content = event.get("content") if isinstance(event.get("content"), dict) else {}
        return content.get("msgtype") in _TEXT_TYPES or content.get("msgtype") in _MEDIA_TYPES

    def _post_replay(self, events: list) -> bool:
        def stamp(event):
            millis = event.get("origin_server_ts")
            return replay_stamp(millis / 1000 if isinstance(millis, (int, float)) else None)

        newest = events[-1]["event_id"]
        posted = post_replay_notice(
            self.bus, channel=CHANNEL, label=self.thread_label,
            permalink=matrix_to_link(self.room_id, self.config.thread_event),
            count=len(events), oldest=stamp(events[0]), newest=stamp(events[-1]), ref=self._ref(newest),
        )
        if posted:
            with self._state.lock:
                self._last_event_id = newest
                self._state.save()
        return posted

    def _inbound_body(self, event: dict) -> tuple:
        """One event's own text, and any media it brought into the store."""
        content = event.get("content") if isinstance(event.get("content"), dict) else {}
        msgtype = content.get("msgtype")
        if msgtype in _MEDIA_TYPES:
            staged, reason = self._stage_media(content)
            if staged is None:
                return f"[{msgtype} {content.get('body') or 'attachment'} — not stored: {reason}]", []
            return "", [staged]
        return strip_reply_fallback(str(content.get("body") or "")).strip(), []

    def _inbound(self, event: dict) -> tuple:
        """``(relay it, who posted it)`` — the poster is ``None`` for a human.

        The bot account is shared, so an event it sent is this connector's own
        only when nothing else claims it (docs/COMMS.md §9).
        """
        if not self._relayable(event):
            return False, None
        if event.get("sender") != self.config.user_id:
            return True, None
        verdict, poster = self._posters.decide(event)
        return verdict == thread_posts.INGEST, poster

    def _author(self, event: dict, poster) -> Optional[str]:
        """The host-stamped author of a live message, or its sender's MXID."""
        if poster is not None:
            return poster.author
        sender = event.get("sender")
        return sender if isinstance(sender, str) else None

    def _person_access(self, event: dict):
        """The sender's grant here, ``None`` while grants do not decide (#754).
        Raises :class:`PosterUnknown` to hold the event for the next sync."""
        return person_access.poster(CHANNEL, event.get("sender"), self.room_id or "",
                                    self.config.thread_event, self.config.platform_session)

    def _is_operator(self, event: dict) -> bool:
        sender = event.get("sender")
        return bool(sender and sender != self.config.user_id and sender in self.config.operator_users)

    def _post_inbound(self, event, poster=None):
        event_id = event.get("event_id")
        human = poster is None and event.get("sender") != self.config.user_id
        if human:
            if route_connected_mention(CHANNEL, self.room_id, event, bot_id=self.config.user_id):
                with self._state.lock:
                    self._accept_inbound(event_id)
                    self._state.save()
                return True
        refused = []

        def prepare():
            content = event.get("content") if isinstance(event.get("content"), dict) else {}
            # Asked first: a dropped or held post must not bring media into the store.
            access = self._person_access(event) if human else None
            if access is not None and not access.relayed:
                logger.info("matrix_connector_poster_without_grant event=%s sender=%s", event_id, event.get("sender"))
                return None
            body, attachments = self._inbound_body(event)
            text = _with_references(body, attachments)
            if not text:
                return None
            if not event_id:
                raise ValueError("Matrix input has no event identity")
            source = {"channel": CHANNEL, "author": self._author(event, poster), "ref": self._ref(event_id)}
            if human:
                source["author_id"] = event.get("sender")
            kind, in_reply_to = "message", None
            states = [state for state in self.bus.questions() if not off_thread(state["question"])]
            related = next((state["question"] for state in states
                            if self._replies_to(content, state["question"])), None)
            oldest = min((state["question"] for state in states if state["state"] == "open"),
                         key=lambda question: question["seq"], default=None)
            question = related or oldest
            if question is not None:
                relation = {"replies_to_question": related is not None,
                            "first_since_question": self._first_since(question)}
                # Once grants decide, binding follows the poster's scopes (operator
                # for an operator-only question, answer for any other) and the env
                # list is ignored (#754); before, the list decides operator-only.
                if access is not None and not access.may_answer(question):
                    bound = None
                else:
                    operator = self._is_operator(event) if access is None else access.answers_operator_only
                    bound = answer_binding(text, question, **relation,
                                           refuse_operator_only=poster is not None or not operator)
                if bound is not None:
                    kind, in_reply_to, text = "answer", question["id"], bound
                elif human and answer_binding(text, question, **relation) is not None:
                    refused.append((question, access is not None))
            meta = thread_posts.relay_meta(poster, human)
            if access is not None:
                meta = {**(meta or {}), **access.meta()}
            # Only a post that could have answered uses up the question's free-text slot.
            could_answer = question is not None and (access is None or access.may_answer(question))
            return {"question": question["id"] if could_answer else None,
                    "human_receipt": human,
                    "request": {"kind": kind, "text": text, "source": source, "in_reply_to": in_reply_to,
                                "meta": meta,
                                "attachments": [{k: v for k, v in item.items() if k != "reference"} for item in attachments]}}
        posted = bool(self._post_prepared(event_id, prepare, lambda: self._accept_inbound(event_id)))
        if refused:
            question, by_grants = refused[0]
            if by_grants:
                self._note_answer_refused(question, person_access.needed_scope(question))
            else:
                self._operator_only_refused(event, question["id"])
        return posted

    def _operator_only_refused(self, event: dict, question_id: str) -> None:
        """Say why a human's reply went in as a message, not the answer, before grants.

        An unset list refuses every reply, so the thread is told once; a
        sender missing from a set list is only logged, for a mistyped MXID.
        """
        if self.config.operator_users:
            logger.info("matrix_connector_operator_only_refused question=%s sender=%s not in %s",
                        question_id, event.get("sender"), OPERATOR_USERS_ENV)
            return
        if self._operator_list_noted:
            return
        self._operator_list_noted = True
        logger.warning("matrix_connector_operator_only_refused question=%s reason=%s unset",
                       question_id, OPERATOR_USERS_ENV)
        try:
            receipt = self._send_notice(
                f"Replies here can't answer an operator-only question: {OPERATOR_USERS_ENV} is not "
                "set where this connector runs. Answer it on Slack or the platform.",
                footer=self._footer(),
            )
            with self._state.lock:
                self._remember_notice(receipt)
                self._state.save()
        except Exception as error:
            logger.warning("matrix_connector_operator_notice_failed error=%s", error)

    def _ref(self, event_id: str) -> str:
        """The ``source.ref`` of one of this thread's events. It names the
        thread, so the platform finds it in every session's bindings; an id
        too long to carry its tag, or one read before the room resolved, goes
        bare."""
        if self.room_id is None:
            return event_id
        ref = thread_ref(self.room_id, self.config.thread_event, event_id)
        return ref if len(ref) <= MAX_REF_CHARS else event_id

    def _accept_inbound(self, ref):
        self._seen.add(ref)
        self._last_event_id = ref

    def _replies_to(self, content: dict, question: dict) -> bool:
        """Whether this event is a matrix reply to the event this connector
        posted for *question* — the one relation a human can use to say "this
        is my answer" rather than have it inferred."""
        posted = self._question_events.get(question.get("id"))
        if not posted:
            return False
        relates = content.get("m.relates_to") if isinstance(content.get("m.relates_to"), dict) else {}
        if relates.get("is_falling_back") is True:
            return False
        target = (relates.get("m.in_reply_to") or {}).get("event_id")
        if not target and relates.get("is_falling_back") is False:
            target = relates.get("event_id")
        return target == posted

    def _first_since(self, question: dict) -> bool:
        """Whether no human message has been accepted since this question."""
        qid = question.get("id")
        return bool(qid and qid not in self._answered_freely)

    def _stage_media(self, content: dict) -> tuple:
        """``(staged, None)`` for one inbound media event copied into the
        session's upload store, or ``(None, why it was not)``.

        Through the shared bounded helpers, for the reasons recorded on #416: the
        file is posted by whoever is in the room, so its size is not a question
        this side can ask first, and the store is bind-mounted ``rw`` into the
        container, so a name that is free when it is chosen can be a symlink to
        the host's own state by the time it is written. The Slack connector's
        inbound path already goes this way; this one was the same code with
        neither guard.
        """
        store = thread_access.UploadStore.of(self.config.uploads_dir, self.config.container_uploads_dir)
        encrypted = isinstance(content.get("file"), dict)
        mxc = content["file"].get("url") if encrypted else content.get("url")
        if store is None:
            return None, thread_access.NO_STORE
        if not isinstance(mxc, str):
            return None, thread_access.NOT_FETCHED_NO_URL
        if encrypted and not self.matrix.can_encrypt:
            return None, f"{thread_access.NOT_FETCHED}: it is encrypted and no lmer-matrix-bridge can decrypt it"
        name = str(content.get("filename") or content.get("body") or "file")
        info = content.get("info") if isinstance(content.get("info"), dict) else {}
        declared = info.get("size")
        if isinstance(declared, int) and not isinstance(declared, bool) and declared > thread_access.MAX_FILE_BYTES:
            # What the event claims, before asking for the bytes.
            logger.info("matrix_connector_file_too_large name=%s bytes=%s", name, declared)
            return None, thread_access.NOT_FETCHED_TOO_LARGE
        try:
            if encrypted:
                data, media_type = self.matrix.download_content(content, max_bytes=thread_access.MAX_FILE_BYTES)
            else:
                data, media_type = self.matrix.download(mxc, max_bytes=thread_access.MAX_FILE_BYTES)
        except (MatrixError, requests.RequestException) as exc:
            logger.warning("matrix_connector_download_failed mxc=%s error=%s", mxc, exc)
            return None, thread_access.matrix_fetch_reason(exc)
        if data is None:
            logger.info("matrix_connector_file_too_large name=%s bytes=over %s", name, thread_access.MAX_FILE_BYTES)
            return None, thread_access.NOT_FETCHED_TOO_LARGE
        staged = thread_access.stage_upload(store, name, data, str(info.get("mimetype") or media_type))
        if staged is None:
            return None, thread_access.NOT_WRITTEN
        return staged, None

    def _prepare(self):
        if self.room_id is None:
            self.connect()
        else:
            self._acquire(ThreadKey(CHANNEL, self.room_id, self.config.thread_event))

    def _attachment_notice(self):
        return attachment_notice(self._launch_settings, slack_markup=False)

    def _detach_notice(self):
        return detach_notice()

    def _send_notice(self, text, footer=None):
        return self.matrix.send_thread_text(self.room_id, self.config.thread_event, text,
                                           last_event_id=self._last_event_id, msgtype="m.notice",
                                           extra={"net.20c.lmer.connection": True}, footer=footer)

    def _remember_notice(self, receipt):
        self._seen.add(receipt)
        self._posters.wrote(receipt)

    def _send_record(self, record):
        self._post_outbound(record, self._questions)

    def _send_receipt(self, ref, transaction):
        self.matrix.send_reaction(self.room_id, ref, "📥", transaction=transaction)

    def _inbound_once(self):
        if not self._replayed:
            self.replay()
            with self._state.lock:
                self._replayed = True
                self._state.save()
        self.sync_once()


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="lmer-matrix-connector",
        description=(
            "Mirror one matrix thread onto one session's bus. Reads LMER_SUPERVISOR_URL "
            "(or LMER_FASTAPI_PORT), LMER_FASTAPI_TOKEN, LMER_MATRIX_HOMESERVER, "
            "LMER_MATRIX_USER_ID, LMER_MATRIX_ACCESS_TOKEN and the thread from "
            "LMER_MATRIX_ROOM_ID/LMER_MATRIX_THREAD_EVENT or --permalink. An "
            "encrypted room also needs LMER_MATRIX_BRIDGE_URL."
        ),
    )
    parser.add_argument("--permalink", help="matrix.to or client permalink to the thread; overrides the env pair.")
    parser.add_argument("--uploads-dir", help="Host directory of the session's upload store.")
    parser.add_argument("--container-uploads-dir", help="What the container calls that directory.")
    parser.add_argument(
        "--attach-ack", dest="attach_ack", default=None,
        action=argparse.BooleanOptionalAction,
        help=(
            "Post a one-line ack in the thread once attached (default on, "
            f"{ATTACH_ACK_ENV} overrides). Off for a session a listener spawned: "
            "it announces that thread itself."
        ),
    )
    parser.add_argument(
        "--attach-from-now", dest="attach_from_now", default=None,
        action=argparse.BooleanOptionalAction,
        help=(
            "Start reading the bus at its current position rather than at the "
            f"beginning ({ATTACH_FROM_NOW_ENV} overrides). For a connection made "
            "while the session is already running; a connector resuming after its "
            "own death continues from its acked position either way."
        ),
    )
    args = parser.parse_args(argv)
    room = thread_event = None
    if args.permalink:
        parsed = parse_matrix_permalink(args.permalink)
        if parsed is None:
            print(f"lmer-matrix-connector: not a matrix thread permalink: {args.permalink}", file=sys.stderr)
            return 2
        room, thread_event = parsed.room, parsed.event_id
    try:
        config = ConnectorConfig.from_env(
            room=room, thread_event=thread_event,
            uploads_dir=args.uploads_dir, container_uploads_dir=args.container_uploads_dir,
            attach_ack=args.attach_ack,
            attach_from_now=args.attach_from_now,
        )
    except (ValueError, bus.NoChannel) as exc:
        print(f"lmer-matrix-connector: {exc}", file=sys.stderr)
        return 2
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    connector = MatrixConnector(config)
    # SIGTERM is how the platform daemon disconnects a thread; the note this
    # connector owes the thread is posted on the way out of ``run_forever``.
    _stop_on_sigterm(connector)
    try:
        connector.run_forever()
    except MatrixError as exc:
        print(f"lmer-matrix-connector: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        connector.stop()
    return connector.exit_code


def _stop_on_sigterm(connector) -> None:
    """Record SIGTERM for the main monitor."""
    def handler(_signum, _frame):
        connector._signal_stop = True

    with contextlib.suppress(ValueError):  # not the main thread: nothing to install
        signal.signal(signal.SIGTERM, handler)


if __name__ == "__main__":
    sys.exit(main())
