"""Socket Mode push as a hint to Slack thread connectors (#687).

The daemon's Socket Mode connection hears a thread reply and writes its ``ts``
into that thread's connector directory. The connector still reads the thread
with ``conversations.replies`` from its own cursor, so a hint carries no
content and a lost one costs latency, never a message.

Push needs the Slack app to subscribe to ``message.channels`` /
``message.groups``, which lmer cannot see. So a channel counts as pushing only
once a thread reply in it has actually arrived on the current connection, and
stops when a poll finds a reply no event announced. See docs/COMMS.md,
"The conversations.replies budget".
"""
from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Iterable, Optional

from lmer_cli.connector_ownership import ThreadKey
from slack_chat.budget import token_hash
from slack_chat.registry import _registry_dir

logger = logging.getLogger(__name__)

#: How often a connector looks at its directory while waiting.
TICK_SECONDS = 0.5
#: The longest a connector on a pushing channel goes without reading Slack.
SAFETY_POLL_SECONDS = 60.0
HEARTBEAT_SECONDS = 5.0
#: Three missed heartbeats and the daemon's push no longer counts.
HEALTH_STALE_SECONDS = 15.0
#: A reply younger than this may simply not have been pushed yet.
MISS_GRACE_SECONDS = 10.0
RECENT_HINTS = 32
#: The daemon rewrites a channel's last-event time at most this often.
CHANNEL_WRITE_SECONDS = 5.0
ACTIVITY_FILE = "activity.json"
HEALTH_FILE = "health.json"


def push_root(token: str) -> Path:
    return _registry_dir("slack") / "push" / token_hash(token)


def connectors_root() -> Path:
    return _registry_dir("slack") / "connectors"


def thread_directory(channel: str, thread_ts: str) -> Path:
    return connectors_root() / ThreadKey("slack", channel, thread_ts).digest


def _channel_file(root: Path, channel: str, kind: str) -> Path:
    return root / f"channel-{re.sub(r'[^A-Za-z0-9]', '_', channel)}.{kind}.json"


def _read(path: Path) -> dict:
    try:
        value = json.loads(path.read_text())
    except Exception:
        # Any failure, a crafted file's RecursionError included, reads as no record.
        return {}
    return value if isinstance(value, dict) else {}


def _write(path: Path, value: dict) -> None:
    # No fsync: every record here is a hint that a later event or poll replaces.
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, separators=(",", ":"))
        os.replace(temporary, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)


def _held(directory: Path) -> bool:
    """Whether ``owner.json`` names a Slack thread in *directory*.

    Not a PID check: the platform container's connectors and a host's share
    this directory across PID namespaces. A clean release removes the file, so
    only a crashed connector's directory takes a stray hint, which costs its
    next connector one read.
    """
    thread = _read(directory / "owner.json").get("thread")
    return isinstance(thread, list) and bool(thread) and thread[0] == "slack"


def _number(value: object) -> Optional[float]:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _activity(directory: Path) -> dict:
    """A connector's activity record, any other shape read as empty."""
    raw = _read(directory / ACTIVITY_FILE)
    recent = raw.get("recent")
    return {"recent": [ts for ts in recent if isinstance(ts, str)] if isinstance(recent, list) else [],
            "nudge": _number(raw.get("nudge"))}


class Publisher:
    """The daemon's side: one per bot token, fed by its Socket Mode connection."""

    def __init__(self, token: str, *, clock: Callable[[], float] = time.time):
        self.root = push_root(token)
        self._clock = clock
        self._lock = threading.Lock()
        self.connected_since: Optional[float] = None
        self._channel_written: dict = {}

    def _health(self) -> None:
        _write(self.root / HEALTH_FILE, {"connected_since": self.connected_since, "heartbeat_at": self._clock()})

    def connected(self) -> int:
        """A (re)connect: nudge every live connector, then publish health; how many nudged."""
        with self._lock:
            self.connected_since = self._clock()
            self._channel_written.clear()
            nudged = self._nudge_all()
            self._health()
            return nudged

    def heartbeat(self) -> None:
        with self._lock:
            if self.connected_since is not None:
                self._health()

    def disconnected(self) -> None:
        with self._lock:
            self.connected_since = None
            with contextlib.suppress(FileNotFoundError):
                (self.root / HEALTH_FILE).unlink()

    def _nudge_all(self) -> int:
        try:
            directories = list(connectors_root().iterdir())
        except FileNotFoundError:
            return 0
        nudged = 0
        for directory in directories:
            if not _held(directory):
                continue
            activity = _activity(directory)
            activity["nudge"] = self.connected_since
            try:
                _write(directory / ACTIVITY_FILE, activity)
            except OSError as exc:
                # That connector waits for its next poll instead; the others are still nudged.
                logger.warning("slack_push_nudge_failed directory=%s error=%s", directory.name, type(exc).__name__)
                continue
            nudged += 1
        return nudged

    def thread_event(self, channel: str, thread_ts: str, ts: str) -> bool:
        """A reply in a thread; whether a connector directory took the hint."""
        with self._lock:
            now = self._clock()
            written = self._channel_written.get(channel, -math.inf)
            if now - written >= CHANNEL_WRITE_SECONDS or self._missed_since(channel, written):
                _write(_channel_file(self.root, channel, "event"), {"last_event_at": now})
                self._channel_written[channel] = now
            directory = thread_directory(channel, thread_ts)
            if not _held(directory):
                return False
            activity = _activity(directory)
            recent = set(activity["recent"])
            recent.add(ts)
            activity["recent"] = sorted(recent)[-RECENT_HINTS:]
            _write(directory / ACTIVITY_FILE, activity)
            return True

    def _missed_since(self, channel: str, written: float) -> bool:
        # A miss after the last write would outlast a throttled event: the next one re-arms at once.
        missed = _number(_read(_channel_file(self.root, channel, "missed")).get("missed_at"))
        return missed is not None and missed >= written


class Watch:
    """The connector's side: is push live for its channel, and is a poll due."""

    def __init__(self, token: str, channel: str, directory: Path, *,
                 clock: Callable[[], float] = time.time):
        self.root = push_root(token)
        self.channel = channel
        self.directory = directory
        self._clock = clock
        self._handled_nudge: object = None
        #: Hints a poll has already started after: a reply Slack never returns
        #: (deleted, say) is not a reason to read again.
        self._handled_hints: set = set()
        self._live_at_poll = False
        self._connected_since: Optional[float] = None
        #: Replies from before this watch began were said while no connector
        #: held the thread, so no hint was due for them.
        self._started_at = clock()
        #: Whether this connector has said its channel stopped pushing.
        self.reported_miss = False

    def live(self) -> bool:
        """The daemon is pushing, and a thread reply in this channel arrived since it connected and since the last miss."""
        health = _read(self.root / HEALTH_FILE)
        heartbeat, since = _number(health.get("heartbeat_at")), _number(health.get("connected_since"))
        # Stale either way: skew within the bound is tolerated, a clock stepped far back is not.
        if heartbeat is None or since is None or abs(self._clock() - heartbeat) > HEALTH_STALE_SECONDS:
            return False
        self._connected_since = since
        event = _number(_read(_channel_file(self.root, self.channel, "event")).get("last_event_at"))
        missed = _number(_read(_channel_file(self.root, self.channel, "missed")).get("missed_at"))
        return event is not None and event > since and (missed is None or event > missed)

    def due(self, cursor: Optional[str], own: Iterable[str]) -> bool:
        """A nudge not yet handled, or a hinted reply past *cursor* while push is live."""
        activity = _activity(self.directory)
        if activity["nudge"] is not None and activity["nudge"] != self._handled_nudge:
            return True
        skip = set(own) | self._handled_hints
        hinted = [ts for ts in activity["recent"] if ts not in skip and (cursor is None or ts > cursor)]
        return bool(hinted) and self.live()

    def before_poll(self) -> None:
        """Call just before reading Slack: the nudge read now is handled by this poll."""
        activity = _activity(self.directory)
        self._handled_nudge = activity["nudge"]
        self._handled_hints = set(activity["recent"])
        self._live_at_poll = self.live()

    def missed(self, humans: Iterable[dict]) -> bool:
        """Whether this poll found a human reply that live push never announced.

        Marks the channel so every connector on it polls until a later event
        arrives. Only replies since the daemon connected, since this watch
        began and older than the grace count: one from an outage, or one the
        event is still carrying, is not a miss.
        """
        if not self._live_at_poll or self._connected_since is None:
            return False
        hinted = set(_activity(self.directory)["recent"])
        path = _channel_file(self.root, self.channel, "missed")
        previous = _number(_read(path).get("missed_at")) or -math.inf
        now = self._clock()
        for message in humans:
            ts = message.get("ts")
            at = _number(ts)
            if at is None or ts in hinted:
                continue
            if max(self._connected_since, previous, self._started_at) < at < now - MISS_GRACE_SECONDS:
                _write(path, {"missed_at": now})
                self._live_at_poll = False
                return True
        return False
