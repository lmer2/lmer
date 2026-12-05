"""Slack thread transport for the shared connector lifecycle.

See docs/COMMS.md and docs/CONNECTOR-RECOVERY.md for delivery and recovery.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import html
import logging
import math
import os
import re
import signal
import shlex
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Callable, Iterable, Mapping, Optional

import requests

from ask_channel import bus
from lmer_cli import person_access, thread_access, thread_posts
from lmer_cli.comms import CHANNEL_UBER, META_OPERATOR_ONLY, assistant_display_name, off_thread
from lmer_cli.connector_delivery import RecoveryRequired, verified_rejection
from lmer_cli.connector_lifecycle import PLATFORM_SESSION_ENV, ConnectorLifecycle
from lmer_cli.connector_ownership import ThreadKey
from lmer_cli.thread_access import (
    UploadStore, outbound_file, slack_display_name, slack_upload_refusal, withheld_note,
)
from lmer_cli.thread_requests import MAX_READ_LIMIT
from lmer_cli.util import get_bool_env
from matrix_bridge.scrub import scrub_text

from . import budget as replies_budget
from . import push
from .client import (
    BUDGET_WAIT_CANCELLED, COMPLETE_UPLOAD_REFUSALS, CONNECTION_NOTICE_BLOCK_PREFIX, SlackClient, SlackError,
)
from .permalink import parse_slack_permalink, slack_thread_link
from lmer_cli.assistant_mentions import route_connected_mention

logger = logging.getLogger(__name__)

__all__ = [
    "ConnectorConfig", "SlackConnector", "render_outbound", "option_for",
    "post_replay_notice", "replay_stamp", "attachment_notice", "detach_notice",
    "DEFAULT_POLL_SECONDS", "POLL_SECONDS_ENV", "DEFAULT_IDLE_POLL_SECONDS",
    "IDLE_POLL_SECONDS_ENV", "IDLE_AFTER_SECONDS", "MAX_POLL_SECONDS", "poll_intervals", "SUBSCRIBER", "CHANNEL", "main",
    "ATTACH_ACK", "DETACH_NOTE", "ATTACH_ACK_ENV", "ATTACH_FROM_NOW_ENV",
    "ATTACH_SINCE_ENV",
]

CHANNEL = "slack"
SUBSCRIBER = "slack"

POLL_SECONDS_ENV = "LMER_SLACK_POLL_SECONDS"
DEFAULT_POLL_SECONDS = 3.0
#: The slowest a quiet thread is polled. At or below the poll interval, polling
#: never slows.
IDLE_POLL_SECONDS_ENV = "LMER_SLACK_IDLE_POLL_SECONDS"
DEFAULT_IDLE_POLL_SECONDS = 30.0
#: How long a thread has to be quiet before its polling starts to slow.
IDLE_AFTER_SECONDS = 120.0
#: The longest either interval may be set to, so a quiet thread is still read.
MAX_POLL_SECONDS = 300.0


def poll_intervals(environ: Mapping[str, str]) -> tuple:
    """``(poll, idle)``: a thread's polling interval while active, and its slowest.

    Every connector on a bot token spends one ``conversations.replies`` budget
    (docs/COMMS.md, "The conversations.replies budget"), so the daemon quotes
    these when a check is refused for a rate limit.
    """
    def seconds(name, default):
        raw = (environ.get(name) or "").strip()
        if not raw:
            return default
        try:
            value = float(raw)
        except ValueError:
            return default
        return min(MAX_POLL_SECONDS, max(1.0, value)) if math.isfinite(value) else default

    return seconds(POLL_SECONDS_ENV, DEFAULT_POLL_SECONDS), seconds(
        IDLE_POLL_SECONDS_ENV, DEFAULT_IDLE_POLL_SECONDS,
    )

#: Enable attachment and matching detach notices. Listener-owned threads disable
#: these because the listener announces their lifecycle.
ATTACH_ACK_ENV = "LMER_CHAT_ATTACH_ACK"

#: Start a new attachment at the current bus position; saved checkpoints win.
ATTACH_FROM_NOW_ENV = "LMER_CHAT_ATTACH_FROM_NOW"

#: Initial cursor when neither a durable checkpoint nor a subscriber ack exists.
ATTACH_SINCE_ENV = "LMER_CHAT_ATTACH_SINCE"

#: Each Slack Web API call the connector makes, ``auth.test`` and its notices
#: included: without one a stalled call holds the connector forever.
SLACK_REQUEST_TIMEOUT = 30.0

#: The two lines a connector says for itself; the "Sent by" line under them
#: names the session once it is known. The matrix connector imports these rather
#: than writing its own, so the two transports cannot drift.
ATTACH_ACK = "🔗 lmer is listening in this thread."
DETACH_NOTE = "🔌 lmer has stopped listening in this thread."
#: Said in the thread, by the connector or by the listener that spawned it, when
#: the app cannot download files. Plain on purpose: a thread may be read by
#: people outside the team, and the per-file line the session gets names the scope.
FILES_UNREADABLE_NOTE = "Files posted here will not reach the session."


def files_unreadable(scopes: Optional[Iterable[str]]) -> bool:
    """Whether the scopes ``auth.test`` reported lack the one a file download
    needs. ``None`` — scopes not known — says nothing either way."""
    return scopes is not None and thread_access.SLACK_FILES_READ not in scopes


def attachment_notice(launch_settings: Optional[dict], *, slack_markup: bool = True) -> str:
    """Format launch labels for Slack markup or a Matrix plain-text body."""
    ack = ATTACH_ACK
    if launch_settings is None:
        return ack

    def label(key, unset):
        value = launch_settings.get(key)
        if not isinstance(value, str) or not value.strip():
            return unset
        text = " ".join(scrub_text(value).split())[:160]
        return html.escape(text, quote=False) if slack_markup else text

    return ack + f" Preset: {label('preset', 'none')}; model: {label('model', 'harness default')}."


def detach_notice() -> str:
    return DETACH_NOTE


#: The supervisor caps a long-poll at 30 s.
BUS_POLL_SECONDS = 25.0

MAX_SLACK_CHARS = thread_posts.MAX_POST_CHARS

_OPTION_NUMBER_RE = re.compile(r"^\s*(\d{1,2})[.)]?\s*$")


@dataclass(frozen=True)
class ConnectorConfig:
    supervisor_url: str
    supervisor_token: str = field(repr=False)
    channel: str
    thread_ts: str
    bot_token: str = field(repr=False)
    poll_seconds: float = DEFAULT_POLL_SECONDS
    #: See :data:`IDLE_POLL_SECONDS_ENV`.
    idle_poll_seconds: float = DEFAULT_IDLE_POLL_SECONDS
    #: See :data:`ATTACH_ACK_ENV`.
    attach_ack: bool = True
    #: See :data:`ATTACH_FROM_NOW_ENV`.
    attach_from_now: bool = False
    #: See :data:`ATTACH_SINCE_ENV`.
    attach_since: Optional[int] = None
    #: Where the session's upload store is, on this side (the host directory
    #: bound into the container), and what the container calls it — both needed
    #: to copy a Slack file in and name the path the agent will read.
    uploads_dir: Optional[str] = None
    container_uploads_dir: Optional[str] = None
    #: Seconds to wait for a supervisor that is not up yet (the host CLI starts
    #: this connector before it launches the container).
    connect_budget: float = bus.DEFAULT_CONNECT_BUDGET
    #: See :data:`lmer_cli.connector_lifecycle.PLATFORM_SESSION_ENV`.
    platform_session: Optional[str] = None

    @classmethod
    def from_env(
        cls,
        env=None,
        *,
        channel: Optional[str] = None,
        thread_ts: Optional[str] = None,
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
        channel = channel or (environ.get("LMER_SLACK_CHANNEL") or "").strip()
        thread_ts = thread_ts or (environ.get("LMER_SLACK_THREAD_TS") or "").strip()
        if not channel or not thread_ts:
            raise ValueError(
                "the connector needs a Slack thread: LMER_SLACK_CHANNEL and "
                "LMER_SLACK_THREAD_TS, or a permalink"
            )
        bot_token = (environ.get("SLACK_BOT_TOKEN") or "").strip()
        if not bot_token:
            raise ValueError("SLACK_BOT_TOKEN is required to run the Slack connector")
        poll, idle_poll = poll_intervals(environ)
        return cls(
            supervisor_url=supervisor_url, supervisor_token=supervisor_token,
            channel=channel, thread_ts=thread_ts, bot_token=bot_token,
            poll_seconds=poll, idle_poll_seconds=idle_poll, uploads_dir=uploads_dir,
            container_uploads_dir=container_uploads_dir,
            connect_budget=bus.connect_budget(environ),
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
            platform_session=(environ.get(PLATFORM_SESSION_ENV) or "").strip() or None,
        )


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def _int_env(raw: object) -> Optional[int]:
    """A non-negative integer from an environment value, or ``None``."""
    text = (raw or "").strip() if isinstance(raw, str) else ""
    return int(text) if text.isdigit() else None


def _who(source: dict) -> str:
    channel = source.get("channel")
    name = assistant_display_name() if channel == CHANNEL_UBER else (channel or "?")
    return f"{name} · {source['author']}" if source.get("author") else name


def _head(text: str, limit: int = 80) -> str:
    text = scrub_text(text or "")
    line = text.strip().splitlines()[0] if text.strip() else ""
    return line if len(line) <= limit else line[: limit - 1] + "…"


def _own(record: dict) -> bool:
    """The session itself speaking: a worker's agent channel, or the assistant's
    own records, which the supervisor alone marks — the assistant also writes
    onto worker buses as "uber-lmer", and those are not the worker speaking."""
    source = record.get("source") or {}
    return source.get("channel") in (None, "agent") or (record.get("meta") or {}).get("session_origin") is True


def outbound_speaker(record: dict, speaker: Optional[str] = None) -> Optional[str]:
    """Who the "Sent by" line under *record*'s post names (#574, #626): the
    session's own *speaker* on what it said itself, nothing on what it relays."""
    if not _own(record):
        return None
    if speaker:
        return speaker
    # Before the speaker is known, the assistant still goes by its display name.
    source = record.get("source") or {}
    return None if source.get("channel") in (None, "agent") else _who(source)


def render_outbound(
    record: dict, questions: Optional[dict] = None, *, own_channel: str = CHANNEL,
    slack_markup: bool = True,
) -> Optional[str]:
    """The thread text for one bus record, or ``None`` when the record came from
    the thread this render is for, or is a quiet progress note.

    *questions* maps question id → record, for the answer lines. *own_channel*
    is whose thread is being rendered: the matrix connector renders with the
    same code and must skip matrix's records, not Slack's. Who spoke is not
    rendered here: it goes in the post's footer (:func:`outbound_speaker`).

    A ``close`` is bookkeeping the humans in the thread already know about (they
    are the ones who answered), so it is skipped too — it stays on the bus, the
    platform and the transcript (issue #579).
    """
    source = record.get("source") or {}
    if source.get("channel") in (own_channel, "peer-ul") or record.get("kind") in ("note", "close"):
        return None
    if off_thread(record):
        return None
    kind = record.get("kind")
    text = str(record.get("text") or "")
    meta = record.get("meta") or {}
    agent = source.get("channel") in (None, "agent")
    own = _own(record)
    if kind == "question":
        lines = [f"❓ {text}"]
        options = record.get("options") or []
        for index, option in enumerate(options, start=1):
            lines.append(f"{index}. {option}")
        lines.append(
            "_reply in this thread with a number or your own words — the first "
            "answer from any channel wins_" if options
            else "_reply in this thread — the first answer from any channel wins_"
        )
        body = "\n".join(lines)
    elif kind == "answer":
        asked = (questions or {}).get(record.get("in_reply_to")) or {}
        about = f" to “{_head(asked.get('text', ''))}”" if asked else ""
        if meta.get("late"):
            body = f"↩️ late answer{about} from {_who(source)}: {text} _(already answered)_"
        else:
            body = f"✅ answered{about} from {_who(source)}: {text}"
    elif kind == "milestone":
        body = f"🏁 {text}"
    elif kind == "command":
        body = f"⌨️ [{_who(source)}] {text}"
    elif kind == "message":
        label = _who(source)
        if meta.get("fidelity") in ("reconstructed", "confirmed"):
            label += " · typed"
        body = text if own else f"💬 [{label}] {text}"
        # Where it went, when it went somewhere else (issue #414): the record is
        # on this session's bus because the run said it, but it was posted into a
        # thread this session is not connected to, and a reader here would
        # otherwise take it for something said to them.
        if agent and meta.get("thread"):
            body = f"↗️ posted into {meta['thread']}:\n{body}"
    else:
        body = f"[{kind}] {text}" if own else f"[{_who(source)}] {kind}: {text}"
    for item in record.get("attachments") or []:
        name = item.get("name") if isinstance(item, dict) else None
        if name:
            body += f"\n📎 {thread_posts.slack_file_name(name) if slack_markup else name}"
    # Before the clip: a token cut in half no longer matches its shape.
    body = scrub_text(body)
    if len(body) > MAX_SLACK_CHARS:
        body = body[: MAX_SLACK_CHARS - 1] + "…"
    return body


def answer_binding(
    text: str,
    question: dict,
    *,
    replies_to_question: bool = False,
    first_since_question: bool = False,
    refuse_operator_only: bool = False,
) -> Optional[str]:
    """Bind only deliberate answers; return None for ordinary conversation.

    *refuse_operator_only* is set for a thread post no human typed (the
    platform's, a session's, a bot's): it never answers an operator-only
    question, since the assistant can post into a worker's thread and the bus
    would see only this connector's channel.

    See docs/COMMS.md for reply relations, options and the first free-text reply.
    """
    if refuse_operator_only and (question.get("meta") or {}).get(META_OPERATOR_ONLY) is True:
        return None
    options = list(question.get("options") or [])
    if replies_to_question:
        return option_for(text, options) or text
    picked = option_for(text, options)
    if picked is not None:
        return picked
    if not options and first_since_question:
        return text
    return None


def replay_stamp(epoch_seconds: Optional[float]) -> str:
    """A history timestamp in UTC, or "time unknown" for unusable remote values."""
    try:
        return datetime.fromtimestamp(epoch_seconds, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, OverflowError, OSError, ValueError):
        return "time unknown"


def _epoch(ts: object) -> Optional[float]:
    """A Slack ``ts`` as seconds, or ``None`` when it is not a number."""
    try:
        return float(ts)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _with_references(text: str, staged: Iterable[Mapping], unstaged: Iterable[Mapping] = ()) -> str:
    """*text* with each staged file's ``[lmer upload]`` reference after it, then
    a line for each file that did not become one, saying why."""
    lines = [item["reference"] for item in staged]
    lines += [thread_access.attachment_line(item) for item in unstaged]
    for line in lines:
        text = f"{text}\n\n{line}" if text else line
    return text.strip()


def post_replay_notice(
    bus_client, *, channel: str, label: str, permalink: str,
    count: int, oldest: str, newest: str, ref: str,
) -> bool:
    """Announce history without binding an answer or spending its free-text slot."""
    if not count:
        return False
    label = " ".join(label.split())
    plural = "" if count == 1 else "s"
    limit = min(count, MAX_READ_LIMIT)
    offer = f"Read up to {limit} with: " if count > limit else "Read them with: "
    text = (
        f"[replay notice] {label} has {count} earlier message{plural} "
        f"({oldest} .. {newest}). {offer}"
        f"lmer-signal read {shlex.quote(permalink)} --limit {limit}"
    )
    bus_client.post("message", text, source={"channel": channel, "ref": ref})
    return True


def option_for(text: str, options: Iterable[str]) -> Optional[str]:
    """The option a reply picks — by number or by exact text — or ``None``."""
    choices = list(options or [])
    if not choices:
        return None
    wanted = (text or "").strip().casefold()
    for option in choices:
        if option.strip().casefold() == wanted:
            return option
    match = _OPTION_NUMBER_RE.match(text or "")
    if match:
        index = int(match.group(1))
        if 1 <= index <= len(choices):
            return choices[index - 1]
    return None


def _share_refused(exc: Exception) -> bool:
    """A share Slack refused becomes a note; any other failure freezes like a text send."""
    return verified_rejection(exc) or getattr(exc, "code", None) in COMPLETE_UPLOAD_REFUSALS


# ---------------------------------------------------------------------------
# The connector
# ---------------------------------------------------------------------------


class SlackConnector(ConnectorLifecycle):
    """Two loops on two threads, one thread in Slack. See the module docstring."""

    SLACK_MARKUP = True
    _scrub = staticmethod(scrub_text)

    _transport_fields = ("_cursor_ts", "_accepted_inbound")
    _bus_poll_seconds = BUS_POLL_SECONDS

    def __init__(
        self,
        config: ConnectorConfig,
        *,
        slack: Optional[SlackClient] = None,
        bus_client: Optional[bus.BusClient] = None,
        clock: Callable[[], float] = time.monotonic,
        notify: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.config = config
        self.subscriber = SUBSCRIBER + ":" + hashlib.sha256(
            f"{config.channel}:{config.thread_ts}".encode("utf-8")
        ).hexdigest()[:16]
        self._slack = slack
        self._bus = bus_client
        self._clock = clock
        self._notify = notify
        self._stop = threading.Event()
        self._threads_lock = threading.Lock()
        self._threads: list = []
        self._names: dict = {}
        self._bot_user_id: Optional[str] = None
        self._cursor_ts: Optional[str] = None
        self._last_activity = clock()
        self._poll_interval = config.poll_seconds
        self._bus_cursor = 0
        self._launch_settings: Optional[dict] = None
        #: questions whose one free-text chance has been used (`_first_since`)
        self._answered_freely: set = set()
        self._holds = person_access.Holds("slack_connector")
        #: questions whose thread has been told who may answer them (#754)
        self._answer_refusals: set = set()
        #: Whether the thread has been told this connector is listening — and so
        #: whether it is owed the line saying it has stopped.
        self._announced = False
        #: Who wrote the app-authored messages in this thread (#427).
        self._posters = thread_posts.Attribution(
            poster_of=lambda message: thread_posts.poster_from_slack(
                self.config.channel, message,
            ),
            ref_of=lambda message: message.get("ts"),
            session_of=self._own_session,
            clock=clock,
            warn=lambda note: logger.warning(
                "slack_connector_unattributed_post note=%s", note,
            ),
        )
        self.failures = 0
        self._accepted_inbound = set()
        #: Slack file ids this connector uploaded, to know their share as its own echo.
        self._uploaded: set = set()
        #: The ts of this connector's own recent posts: a push hint for one is no reason to read.
        self._own_posts: deque = deque(maxlen=push.RECENT_HINTS)
        self._watch: Optional[push.Watch] = None
        #: The human messages the last live poll found, for the push miss check.
        self._polled_humans: list = []
        self._init_lifecycle()

    # -- clients, resolved lazily so construction never touches the network --

    @property
    def slack(self) -> SlackClient:
        if self._slack is None:
            self._slack = SlackClient(self.config.bot_token, timeout=SLACK_REQUEST_TIMEOUT,
                                      budget_class=replies_budget.BACKGROUND, cancelled=self._stop.is_set)
        return self._slack

    @property
    def bus(self) -> bus.BusClient:
        if self._bus is None:
            self._bus = bus.BusClient(
                bus.Endpoint(url=self.config.supervisor_url, token=self.config.supervisor_token)
            )
        return self._bus

    # -- lifecycle -------------------------------------------------------------


    def _warn(self, message: str) -> None:
        """Loud on both sides: the host `lmer` process configures no logging, so
        a connector that gives up would otherwise do it in silence."""
        logger.warning("slack_connector_gave_up reason=%s", message)
        if self._notify is not None:
            self._notify(message)


    # -- outbound: bus → Slack -------------------------------------------------


    # -- inbound: Slack → bus --------------------------------------------------

    def _inbound_loop(self):
        self._loop("inbound", self._inbound_once, interval=self._inbound_wait)

    def _push_watch(self) -> Optional[push.Watch]:
        if self._watch is None and self._lease is not None:
            self._watch = push.Watch(self.config.bot_token, self.config.channel, self._lease.key.directory)
        return self._watch

    def _inbound_wait(self) -> float:
        """Wait until a poll is due; 0, so the loop polls at once.

        Today's interval while the channel is not pushing. While it is, a hint
        past the cursor, or the safety poll. A nudge, in either case.
        """
        polling = self._inbound_interval()
        watch = self._push_watch()
        if watch is None:
            return polling
        # Real time, as the plain interval wait it replaces.
        started = time.monotonic()
        try:
            while not self._stop.is_set():
                if watch.due(self._cursor_ts, self._own_posts):
                    break
                limit = push.SAFETY_POLL_SECONDS if watch.live() else polling
                remaining = limit - (time.monotonic() - started)
                if remaining <= 0:
                    break
                self._stop.wait(min(push.TICK_SECONDS, remaining))
        except Exception as exc:
            # This runs outside the loop's error handling: a push record must
            # cost latency, never the connector.
            logger.warning("slack_push_wait_failed channel=%s error=%s: polling at the interval",
                           self.config.channel, type(exc).__name__)
            return max(0.0, polling - (time.monotonic() - started))
        return 0

    def _inbound_interval(self) -> float:
        """The wait before the next poll: doubling while the thread is quiet."""
        active, idle = self.config.poll_seconds, self.config.idle_poll_seconds
        if idle <= active or self._clock() - self._last_activity < IDLE_AFTER_SECONDS:
            self._poll_interval = active
        else:
            self._poll_interval = min(idle, self._poll_interval * 2)
        return self._poll_interval

    @property
    def thread_label(self) -> str:
        """The thread identity shown in an attach notice."""
        return f"the slack thread {self.config.channel}:{self.config.thread_ts}"

    def _poll_thread(self, *, replay=False):
        self._ensure_ready()
        resumed = self._resume_pending_inbound()
        self._identify()
        messages = self.slack.get_replies(self.config.channel, self.config.thread_ts,
                                         oldest=None if replay else self._cursor_ts)
        try:
            if replay:
                snapshot = sorted(
                    (message for message in messages if message.get("ts") and not (
                        message.get("user") == self._bot_user_id and any(
                            isinstance(block, dict) and str(block.get("block_id", "")).startswith(CONNECTION_NOTICE_BLOCK_PREFIX)
                            for block in (message.get("blocks") or [])
                        )
                    )), key=lambda message: message["ts"],
                )
                posted = resumed + (int(self._post_replay(snapshot)) if snapshot else 0)
            else:
                with self._state.lock:
                    fresh = sorted((message for message in messages
                                    if (self._cursor_ts is None or message.get("ts", "") > self._cursor_ts)
                                    and message.get("ts") not in self._accepted_inbound
                                    and not message.get("subtype")), key=lambda message: message.get("ts", ""))
                    inbound = []
                    for message in fresh:
                        if self._is_human(message):
                            inbound.append((message, None))
                        elif message.get("user") == self._bot_user_id:
                            if self._own_upload(message):
                                self._mirrored(message.get("ts"))
                            verdict, poster = self._posters.decide(message)
                            if verdict == thread_posts.INGEST:
                                inbound.append((message, poster))
                    ready = self._posters.due() + inbound
                    self._polled_humans = [message for message, poster in inbound if poster is None]
                    self._state.save()
                posted = resumed
                for message, poster in ready:
                    try:
                        self._post_inbound(message, poster)
                    except person_access.PosterUnknown as exc:
                        # Held, not failed (#754): this and the rest wait, in order,
                        # for the next poll; the cursor does not move past them.
                        self._holds.held(exc)
                        self._stop.wait(self._holds.pause())
                        return posted
                    with self._state.lock:
                        self._posters.ack(message)
                        self._state.save()
                    posted += 1
                self._holds.clear()
            with self._state.lock:
                latest = max((message.get("ts", "") for message in messages if message.get("ts")), default=None)
                if latest and (self._cursor_ts is None or latest > self._cursor_ts):
                    self._cursor_ts = latest
                self._accepted_inbound = {ref for ref in self._accepted_inbound
                                          if self._cursor_ts is None or ref > self._cursor_ts}
                self._state.save()
            return posted
        finally:
            self._posters.release()

    def _post_replay(self, messages: list) -> bool:
        permalink = slack_thread_link(
            self.slack.workspace()["host"], self.config.channel, self.config.thread_ts,
        )
        return post_replay_notice(
            self.bus, channel=CHANNEL, label=self.thread_label, permalink=permalink,
            count=len(messages), oldest=replay_stamp(_epoch(messages[0]["ts"])),
            newest=replay_stamp(_epoch(messages[-1]["ts"])),
            ref=f"{self.config.channel}:{self.config.thread_ts}:{messages[-1]['ts']}",
        )

    def _inbound_body(self, message: dict) -> tuple:
        """One message's own text, the files it brought into the store, and
        the ones it could not, each with the reason."""
        staged, unstaged = self._stage_files(message.get("files") or [])
        return str(message.get("text") or "").strip(), staged, unstaged

    def _is_human(self, message: dict) -> bool:
        return bool(
            not message.get("bot_id")
            and message.get("user")
            and message.get("user") != self._bot_user_id
        )

    def _author(self, message: dict, poster) -> Optional[str]:
        """The host-stamped author of a live message, or its Slack display name."""
        if poster is not None:
            return poster.author
        return self._display_name(message.get("user"))

    def _mirrored(self, ts: object) -> None:
        """Identify our own echoes and attribute live posts for other runs.

        A post is activity: the run that just spoke is the likeliest to be
        answered, so the next poll is a fast one again."""
        self._last_activity = self._clock()
        self._poll_interval = self.config.poll_seconds
        if isinstance(ts, str) and ts:
            self._own_posts.append(ts)
        self._posters.wrote(ts)
        poster = thread_posts.Poster.for_session(self._posters.session)
        if poster is not None and isinstance(ts, str) and ts:
            thread_posts.record(self.config.channel, ts, poster)

    def _own_session(self) -> Optional[str]:
        """This session's id, as its own supervisor gives it (#427)."""
        try:
            session = self.bus.health().get("session")
        except (bus.BusError, bus.NoChannel) as exc:
            logger.debug("slack_connector_session_unknown error=%s", exc)
            return None
        return session if isinstance(session, str) and session else None

    def _post_inbound(self, message, poster=None):
        ts = message.get("ts")
        if poster is None and self._is_human(message):
            routed = {**message, "thread_ts": self.config.thread_ts}
            if route_connected_mention(CHANNEL, self.config.channel, routed, bot_id=self._bot_user_id):
                with self._state.lock:
                    self._accept_inbound(ts)
                    self._state.save()
                return {}
        refused = []

        def prepare():
            human = poster is None and self._is_human(message)
            # Asked first: a dropped or held post must not bring files into the store.
            access = self._person_access(message) if human else None
            if access is not None and not access.relayed:
                logger.info("slack_connector_poster_without_grant ts=%s sender=%s", ts, message.get("user"))
                return None
            body, attachments, unstaged = self._inbound_body(message)
            text = _with_references(body, attachments, unstaged)
            if not text:
                return None
            if not ts:
                raise ValueError("Slack input has no source timestamp")
            source = {"channel": CHANNEL, "author": self._author(message, poster),
                      "ref": f"{self.config.channel}:{self.config.thread_ts}:{ts}"}
            if human:
                source["author_id"] = message.get("user")
            kind, in_reply_to = "message", None
            oldest = self._oldest_open_question()
            if oldest is not None:
                # Once grants decide, binding a question follows the poster's scopes:
                # operator for an operator-only one, answer for any other (#754).
                # Before, any human here could answer either.
                if access is not None and not access.may_answer(oldest):
                    bound = None
                    if answer_binding(text, oldest, first_since_question=self._first_since(oldest)) is not None:
                        refused.append(oldest)
                else:
                    bound = answer_binding(text, oldest, first_since_question=self._first_since(oldest),
                                           refuse_operator_only=not human)
                if bound is not None:
                    kind, in_reply_to, text = "answer", oldest.get("id"), bound
            meta = thread_posts.relay_meta(poster, human)
            if access is not None:
                meta = {**(meta or {}), **access.meta()}
            # Only a post that could have answered uses up the question's free-text slot.
            could_answer = oldest is not None and (access is None or access.may_answer(oldest))
            return {"question": oldest.get("id") if could_answer else None,
                    "human_receipt": human,
                    "request": {"kind": kind, "text": text, "source": source, "in_reply_to": in_reply_to,
                                "meta": meta,
                                "attachments": [{k: v for k, v in item.items() if k != "reference"} for item in attachments]}}
        result = self._post_prepared(ts, prepare, lambda: self._accept_inbound(ts)) or {}
        if refused:
            self._note_answer_refused(refused[0], person_access.needed_scope(refused[0]))
        return result

    def _accept_inbound(self, ref):
        self._accepted_inbound.add(ref)

    def _person_access(self, message: dict):
        """The poster's grant here, ``None`` while grants do not decide (#754).
        Raises :class:`PosterUnknown` to hold the post for the next poll."""
        return person_access.poster(CHANNEL, message.get("user"), self.config.channel,
                                    self.config.thread_ts, self.config.platform_session)

    def _first_since(self, question: dict) -> bool:
        """Whether no human message has been accepted since this question."""
        qid = question.get("id")
        return bool(qid and qid not in self._answered_freely)

    def _oldest_open_question(self) -> Optional[dict]:
        states = [state for state in self.bus.questions(open_only=True)
                  if not off_thread(state.get("question"))]
        if not states:
            return None
        states.sort(key=lambda state: (state.get("question") or {}).get("seq", 0))
        return states[0].get("question")

    def _display_name(self, user_id: Optional[str]) -> Optional[str]:
        return slack_display_name(self.slack, user_id, self._names)

    def _stage_files(self, files: list) -> tuple:
        """``(staged, unstaged)``: a message's files copied into the session's
        upload store, and the ones that were not, each described with the reason.

        The fetch is the same bounded one the read path uses
        (:func:`lmer_cli.thread_access.stage_slack_file`): the same Slack file
        was accepted through a connected thread and refused through
        ``lmer-signal read``, which is not a distinction anything intends — and
        the unbounded side was this one.
        """
        store = thread_access.UploadStore.of(self.config.uploads_dir, self.config.container_uploads_dir)
        staged, unstaged = [], []
        for item in files:
            if not isinstance(item, dict):
                continue
            if store is None:
                record = {**thread_access.describe_slack_file(item), "reason": thread_access.NO_STORE}
            else:
                # Tried even when the scopes say it cannot work: they are read
                # once, and a scope granted since then must not stay refused.
                record, _cost = thread_access.stage_slack_file(item, self.config.bot_token, store)
                answered = record.get("reason", "").startswith(thread_access.NOT_FETCHED_SLACK_ANSWERED)
                if answered and self._files_unreadable():
                    record = {**record, "reason": thread_access.NOT_FETCHED_SLACK_SCOPE}
            if record.get("reference"):
                staged.append(record)
            else:
                logger.warning("slack_connector_file_failed name=%s reason=%s", record["name"], record["reason"])
                unstaged.append(record)
        return staged, unstaged

    def _files_unreadable(self) -> bool:
        return files_unreadable(getattr(self.slack, "granted_scopes", None))

    def _identify(self) -> None:
        if self._bot_user_id is None:
            self._bot_user_id = self.slack.auth_test()
            if self._files_unreadable():
                logger.warning("slack_connector_scope_missing scope=%s", thread_access.SLACK_FILES_READ)

    def _prepare(self):
        self._acquire(ThreadKey(CHANNEL, self.config.channel, self.config.thread_ts))

    def _attachment_notice(self):
        notice = attachment_notice(self._launch_settings)
        try:
            self._identify()
        except Exception as exc:
            # The first poll asks again; the notice goes out either way.
            logger.warning("slack_connector_identify_failed error=%s", exc)
        if self._files_unreadable():
            notice += f" {FILES_UNREADABLE_NOTE}"
        return notice

    def _detach_notice(self):
        return detach_notice()

    def _send_notice(self, text, footer=None):
        text = scrub_text(text)
        return self.slack.post_message(self.config.channel, self.config.thread_ts, text,
                                       footer=footer, connection_notice=True)

    def _remember_notice(self, receipt):
        self._mirrored(receipt)

    def _inert(self, text):
        # Slack's three control characters: escaped, a quoted <!channel> or
        # <@U…> renders as text instead of being posted again as the bot's own.
        return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    def _send_record(self, record):
        self._ensure_ready()
        rendered = self._rendered(
            record, lambda item: render_outbound(item, self._questions), outbound_speaker,
        )
        if rendered is None:
            return
        text, footer = rendered
        payload = {"text": text, **({"footer": footer} if footer else {})}
        self._deliver_part(record, "text", payload,
                           lambda: self.slack.post_message(self.config.channel, self.config.thread_ts, text,
                                                           footer=footer),
                           self._mirrored)
        if (record.get("meta") or {}).get("thread"):
            return  # its files went to the thread it names
        for index, item in enumerate(record.get("attachments") or []):
            if isinstance(item, dict):
                self._post_attachment(record, item, index)

    def _post_attachment(self, record, item, index):
        """One of the agent's files into the thread, or the note saying why not.

        The upload is persisted before the share that makes it visible, so a
        retry shares the same file rather than uploading it twice.
        """
        part = f"file:{index}"
        with self._state.outbound:
            pending = self._state.begin(record)
            existing = pending["parts"].get(part)
            if existing:
                payload = existing["payload"]
            else:
                prepared = outbound_file(
                    item, UploadStore.of(self.config.uploads_dir, self.config.container_uploads_dir),
                )
                payload = None
                if prepared.withheld is None:
                    clean = prepared.data
                    identity = {"index": index, "name": prepared.name,
                                "sha256": hashlib.sha256(clean).hexdigest(), "size": len(clean)}
                    with self._state.lock:
                        upload = pending.setdefault("uploads", {}).get(part)
                        if upload and upload["identity"] != identity:
                            raise RecoveryRequired("pending attachment bytes changed")
                    if upload is None:
                        try:
                            file_id = self.slack.upload_external(clean, filename=prepared.name)
                        except SlackError as exc:
                            reason = slack_upload_refusal(exc)
                            if reason is None:
                                raise
                            logger.warning("slack_connector_upload_refused name=%s code=%s",
                                           prepared.name, exc.code)
                            prepared = replace(prepared, withheld=reason)
                        else:
                            upload = {"identity": identity, "file_id": file_id}
                            with self._state.lock:
                                pending["uploads"][part] = upload
                                self._state.save()
                    if upload is not None:
                        payload = {**identity, "file_id": upload["file_id"]}
                if payload is None:
                    note = withheld_note(prepared.name, prepared.withheld, slack_markup=True)
                    payload = {"text": scrub_text(note), "index": index}
                    footer = self._record_footer(record, outbound_speaker)
                    if footer:
                        payload["footer"] = footer
            if "file_id" in payload:
                self._uploaded.add(payload["file_id"])
                poster = thread_posts.Poster.for_session(self._posters.session)
                if poster is not None:
                    thread_posts.record(self.config.channel, payload["file_id"], poster)

            def send():
                if "text" in payload:
                    return self.slack.post_message(self.config.channel, self.config.thread_ts, payload["text"],
                                                   footer=payload.get("footer"))
                return self.slack.complete_upload(payload["file_id"], self.config.channel,
                                                  self.config.thread_ts, title=payload["name"])

            def remember(receipt):
                if "text" in payload:
                    self._mirrored(receipt)

            try:
                self._deliver_part(record, part, payload, send, remember,
                                   rejected=_share_refused if "file_id" in payload else verified_rejection)
            except SlackError as exc:
                reason = slack_upload_refusal(exc) if "file_id" in payload else None
                if reason is None:
                    raise
                committed = pending["parts"].get(part + ":note")
                if committed:
                    note = committed["payload"]
                else:
                    note = {"text": scrub_text(withheld_note(payload["name"], reason, slack_markup=True)),
                            "index": index}
                    footer = self._record_footer(record, outbound_speaker)
                    if footer:
                        note["footer"] = footer
                self._deliver_part(
                    record, part + ":note", note,
                    lambda: self.slack.post_message(self.config.channel, self.config.thread_ts, note["text"],
                                                    footer=note.get("footer")),
                    self._mirrored,
                )

    def _own_upload(self, message: dict) -> bool:
        """Whether a bot message is the share of a file this connector uploaded."""
        return any(isinstance(item, dict) and item.get("id") in self._uploaded
                   for item in message.get("files") or [])

    def _send_receipt(self, ref, transaction):
        self.slack.add_reaction(self.config.channel, ref, "inbox_tray")

    def _inbound_once(self):
        # Any new message counts, this connector's own posts included: a run
        # that has just said something is the likeliest to be answered, and
        # its post is seen by this poll at the latest.
        before = self._cursor_ts
        watch = self._push_watch()
        if watch is not None:
            watch.before_poll()
        self._polled_humans = []
        try:
            self._poll_thread(replay=not self._replayed)
        except SlackError as exc:
            if exc.code == BUDGET_WAIT_CANCELLED and self._stop.is_set():
                return  # stopping, not failing
            raise
        try:
            missed = watch is not None and watch.missed(self._polled_humans)
        except Exception as exc:
            # The poll has delivered: a miss that cannot be recorded is not a failed poll.
            logger.warning("slack_push_miss_record_failed channel=%s error=%s",
                           self.config.channel, type(exc).__name__)
            missed = False
        if missed:
            logger.warning(
                "slack_push_missed channel=%s: a reply arrived that Socket Mode did not push; "
                "the channel polls until a pushed reply arrives again", self.config.channel,
            )
        if self._cursor_ts != before:
            self._last_activity = self._clock()
        with self._state.lock:
            self._replayed = True
            self._state.save()


# ---------------------------------------------------------------------------
# Standalone entrypoint
# ---------------------------------------------------------------------------


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="lmer-slack-connector",
        description=(
            "Mirror one Slack thread onto one session's bus. Reads LMER_SUPERVISOR_URL "
            "(or LMER_FASTAPI_PORT), LMER_FASTAPI_TOKEN, SLACK_BOT_TOKEN and the thread "
            "from LMER_SLACK_CHANNEL/LMER_SLACK_THREAD_TS or --permalink."
        ),
    )
    parser.add_argument("--permalink", help="Slack thread permalink; overrides the env pair.")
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
    channel = thread_ts = None
    if args.permalink:
        channel, thread_ts = parse_slack_permalink(args.permalink)
    try:
        config = ConnectorConfig.from_env(
            channel=channel, thread_ts=thread_ts,
            uploads_dir=args.uploads_dir, container_uploads_dir=args.container_uploads_dir,
            attach_ack=args.attach_ack,
            attach_from_now=args.attach_from_now,
        )
    except (ValueError, bus.NoChannel) as exc:
        print(f"lmer-slack-connector: {exc}", file=sys.stderr)
        return 2
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    connector = SlackConnector(config)
    # SIGTERM is how the platform daemon disconnects a thread, and the note this
    # connector owes the thread is posted on the way out of ``run_forever``. The
    # default disposition would kill the process before it could say anything.
    _stop_on_sigterm(connector)
    try:
        connector.run_forever()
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
