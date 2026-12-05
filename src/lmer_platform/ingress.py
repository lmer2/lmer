"""Daemon-owned transport ingress for the assistant's private request inbox."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import threading
import time

from lmer_cli.assistant_mentions import Settings
from matrix_chat.client import MatrixAccount, MatrixClient, MatrixError
from slack_chat import push
from slack_chat.client import SlackClient

from . import ingress_store, mention_routing
from .store import utc_now_iso

logger = logging.getLogger(__name__)
IO_TIMEOUT = 10
SYNC_TIMEOUT_MS = 5000
RETRY_MAX = 30


def _pushed_channel_message(request):
    """``(channel, thread_ts, ts)`` for a thread reply, ``()`` for another channel
    message, ``None`` for anything else.

    Channel messages arrive only once the app subscribes to ``message.channels``
    / ``message.groups`` (#687). They are hints for thread connectors, never
    assistant requests: a mention arrives as its own ``app_mention``.
    """
    event = (request.payload or {}).get("event")
    if request.type != "events_api" or not isinstance(event, dict) or event.get("type") != "message":
        return None
    if event.get("channel_type") not in ("channel", "group"):
        return None
    channel, thread_ts, ts = event.get("channel"), event.get("thread_ts"), event.get("ts")
    if all(isinstance(value, str) and value for value in (channel, thread_ts, ts)) and thread_ts != ts:
        return channel, thread_ts, ts
    return ()


class IngressError(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


async def _blocking(fn, *args, **kwargs):
    # Finish the bounded transport call before its session is closed on shutdown.
    task = asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


class Ingress:
    def __init__(self, settings: Settings | None = None, *, env=None):
        self.env = dict(os.environ if env is None else env)
        self.settings = settings or Settings.from_env(self.env)
        self._lock = threading.Lock()
        self._tasks = []
        self._events = set()
        self._stopping = False
        self._matrix_since = None
        self._matrix_synced_rooms = set()
        self._push = None
        self._replay_locks = {name: asyncio.Lock() for name in ("slack", "matrix")}
        self._states = {}
        for transport, required in (
            ("slack", ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN")),
            ("matrix", ("LMER_MATRIX_HOMESERVER", "LMER_MATRIX_USER_ID", "LMER_MATRIX_ACCESS_TOKEN")),
        ):
            present = [bool(self.env.get(name, "").strip()) for name in required]
            error = None
            state = "stopped"
            if not self.settings.enabled:
                state = "disabled"
            elif not any(present):
                state = "unconfigured"
            elif not all(present):
                state = "misconfigured"
                error = "missing " + ", ".join(name for name, ok in zip(required, present) if not ok)
            self._states[transport] = {
                "up": False, "state": state, "last_event_at": None, "last_error": error,
            }

    def snapshot(self) -> dict:
        with self._lock:
            return {name: dict(state) for name, state in self._states.items()}

    def _update(self, transport: str, **values) -> None:
        with self._lock:
            self._states[transport].update(values)

    def _failure(self, transport: str, exc: Exception) -> None:
        reason = mention_routing.error_reason(exc)
        self._update(transport, up=False, state="retrying", last_error=reason)
        logger.warning("assistant_ingress_error transport=%s reason=%s", transport, reason)

    @contextlib.asynccontextmanager
    async def lifespan(self, app):
        self._stopping = False
        for transport in ("slack", "matrix"):
            state = self.snapshot()[transport]
            if state["state"] == "stopped":
                self._update(transport, state="starting")
                self._tasks.append(asyncio.create_task(self._supervise(transport)))
            else:
                logger.info("assistant_ingress transport=%s state=%s error=%s",
                            transport, state["state"], state["last_error"])
        try:
            yield
        finally:
            self._stopping = True
            for task in self._tasks:
                task.cancel()
            await asyncio.gather(*self._tasks, return_exceptions=True)
            await asyncio.gather(*self._events, return_exceptions=True)
            self._tasks.clear()

    async def _supervise(self, transport: str) -> None:
        failures = 0
        try:
            while True:
                try:
                    await getattr(self, f"_{transport}")()
                except Exception as exc:
                    self._failure(transport, exc)
                if self._stopping:
                    # Shutdown cancelled the attempt, but an error from its cleanup
                    # (a socket close that raised) replaces the cancellation; a
                    # retry would keep shutdown waiting on this task for good.
                    return
                failures += 1
                await asyncio.sleep(min(RETRY_MAX, 2 ** min(failures - 1, 5)))
        finally:
            self._update(transport, up=False, state="stopped")

    async def _receive(self, transport: str, conversation: str, event: dict, client=None, *, durable=False):
        self._update(transport, last_event_at=utc_now_iso())
        if self._stopping:
            mention_routing.drop(transport, conversation, event, "stopping")
            return
        try:
            return await _blocking(
                mention_routing.receive,
                {"transport": transport, "conversation": conversation, "event": event},
                self.settings, env=self.env, client=client,
            )
        except Exception as exc:
            # receive logs the event's refusal once; retain its reason in health.
            self._update(transport, last_error=mention_routing.error_reason(exc))
            if durable:
                raise

    async def _replay(self, transport, client):
        async with self._replay_locks[transport]:
            for row in await _blocking(ingress_store.pending, transport):
                if self._stopping:
                    return
                try:
                    await self._receive(transport, row["conversation"], row["event"], client, durable=True)
                except Exception as exc:
                    await _blocking(ingress_store.failed, row["id"], mention_routing.error_reason(exc))
                else:
                    await _blocking(ingress_store.finish, row["id"])

    async def _slack_event(self, socket, request):
        # deferred: import cost — slack_sdk (~40 ms) loads only for a configured Slack ingress
        from slack_sdk.socket_mode.response import SocketModeResponse

        task = asyncio.current_task()
        self._events.add(task)
        reader = None
        event = (request.payload or {}).get("event") or {}
        conversation = event.get("channel") if isinstance(event, dict) else None
        self._update("slack", last_event_at=utc_now_iso())
        try:
            pushed = _pushed_channel_message(request)
            if pushed is not None:
                await socket.send_socket_mode_response(SocketModeResponse(envelope_id=request.envelope_id))
                if pushed and self._push is not None:
                    await self._push_safely("hint", self._push.thread_event, *pushed)
                return
            retained = await _blocking(ingress_store.slack_event, request)
            await socket.send_socket_mode_response(SocketModeResponse(envelope_id=request.envelope_id))
            if not retained:
                mention_routing.drop("slack", conversation, event, "unsupported_event")
                return
            reader = SlackClient(self.env["SLACK_BOT_TOKEN"], timeout=IO_TIMEOUT, retries=0)
            await self._replay("slack", reader)
        except Exception as exc:
            reason = mention_routing.error_reason(exc)
            mention_routing.drop("slack", conversation, event, reason)
            self._update("slack", last_error=reason)
        finally:
            if reader is not None:
                reader.session.close()
            self._events.discard(task)

    async def _push_safely(self, step, fn, *args):
        """A failed push record costs connectors latency; it must not end Slack ingress."""
        try:
            return await _blocking(fn, *args)
        except OSError as exc:
            logger.warning("slack_push_%s_failed error=%s", step, type(exc).__name__)
            return None

    async def _push_health(self, socket, publisher):
        """Publish push health from the socket, apart from the mention replay.

        A new session object is a reconnect even if no sample saw the socket
        down: on a refresh Slack asks for, the SDK swaps sessions back to back.
        An unexpected error turns push off for a heartbeat interval, then it
        starts over as a reconnect.
        """
        while True:
            session, heartbeat_at = None, 0.0
            try:
                while True:
                    current = socket.current_session if await socket.is_connected() else None
                    if current is None:
                        if session is not None:
                            await self._push_safely("disconnect", publisher.disconnected)
                    elif current is not session:
                        # Socket Mode has no replay: whatever was said while it was
                        # down is read now, by every connector once.
                        nudged = await self._push_safely("connect", publisher.connected)
                        heartbeat_at = time.monotonic()
                        logger.info("slack_push_connected nudged=%s", nudged)
                    elif time.monotonic() - heartbeat_at >= push.HEARTBEAT_SECONDS:
                        await self._push_safely("heartbeat", publisher.heartbeat)
                        heartbeat_at = time.monotonic()
                    session = current
                    await asyncio.sleep(push.TICK_SECONDS)
            except Exception as exc:
                # Mentions do not depend on push: connectors poll, and ingress stays up.
                logger.warning("slack_push_health_failed error=%s: thread connectors poll", type(exc).__name__)
                await self._push_safely("disconnect", publisher.disconnected)
            await asyncio.sleep(push.HEARTBEAT_SECONDS)

    async def _slack(self):
        # deferred: import cost — aiohttp (~160 ms) and slack_sdk (~200 ms with it) load only for a Slack ingress
        import aiohttp
        from slack_sdk.socket_mode.aiohttp import SocketModeClient
        from slack_sdk.web.async_client import AsyncWebClient

        owner = self

        class ReportingSocket(SocketModeClient):
            def __init__(self, **kwargs):
                self.dispatches = set()
                super().__init__(**kwargs)

            async def run_message_listeners(self, message, raw_message):
                task = asyncio.current_task()
                self.dispatches.add(task)
                try:
                    await super().run_message_listeners(message, raw_message)
                finally:
                    self.dispatches.discard(task)

            async def close(self):
                await super().close()
                # SDK close leaves per-message futures (including reconnects) alive.
                tasks = list(self.dispatches)
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

            async def issue_new_wss_url(self):
                try:
                    return await super().issue_new_wss_url()
                except Exception as exc:
                    owner._update("slack", up=False, state="reconnecting",
                                  last_error=mention_routing.error_reason(exc))
                    raise

        class Errors(logging.Handler):
            reason = None

            def emit(self, record):
                if record.exc_info and isinstance(record.exc_info[1], Exception):
                    self.reason = mention_routing.error_reason(record.exc_info[1])
                    owner._failure("slack", IngressError(self.reason))

        # SDK connect swallows exceptions; inspect exc_info without formatting its
        # message or traceback, which can contain signed URLs and message bodies.
        errors = Errors()
        sdk_logger = logging.Logger(__name__ + ".slack_sdk", level=logging.ERROR)
        sdk_logger.propagate = False
        sdk_logger.addHandler(errors)
        async with aiohttp.ClientSession() as session:
            self._push = publisher = push.Publisher(self.env["SLACK_BOT_TOKEN"])
            reader = SlackClient(self.env["SLACK_BOT_TOKEN"], timeout=IO_TIMEOUT, retries=0)
            web = AsyncWebClient(token=self.env["SLACK_BOT_TOKEN"], session=session,
                                 timeout=IO_TIMEOUT, logger=sdk_logger)
            socket = ReportingSocket(app_token=self.env["SLACK_APP_TOKEN"], web_client=web,
                                     logger=sdk_logger)
            socket.socket_mode_request_listeners.append(self._slack_event)
            replay = health = None
            try:
                await web.auth_test()
                socket.wss_uri = await socket.issue_new_wss_url()
                try:
                    await asyncio.wait_for(socket.connect(), timeout=IO_TIMEOUT)
                except TimeoutError:
                    raise IngressError(errors.reason or "TimeoutError") from None
                health = asyncio.create_task(self._push_health(socket, publisher))
                while True:
                    # Its own task, shielded: cancelling this loop on shutdown then
                    # reaches the socket close below at once, as the event handler's
                    # path does, while an admission already under way still finishes.
                    replay = asyncio.create_task(self._replay("slack", reader))
                    await asyncio.shield(replay)
                    up = await socket.is_connected()
                    was_up = self.snapshot()["slack"]["up"]
                    self._update("slack", up=up, state="up" if up else "reconnecting")
                    if was_up and not up:
                        self._update("slack", last_error="disconnected")
                    await asyncio.sleep(1)
            finally:
                if health is not None:
                    health.cancel()
                    await asyncio.gather(health, return_exceptions=True)
                with contextlib.suppress(OSError):
                    publisher.disconnected()
                try:
                    await socket.close()
                finally:
                    # Even when the close raises: an admission under way finishes
                    # before shutdown returns.
                    if replay is not None:
                        await asyncio.gather(replay, return_exceptions=True)
                    reader.session.close()

    async def _matrix(self):
        account = MatrixAccount(
            homeserver=self.env["LMER_MATRIX_HOMESERVER"],
            user_id=self.env["LMER_MATRIX_USER_ID"],
            access_token=self.env["LMER_MATRIX_ACCESS_TOKEN"],
        )
        reader = MatrixClient(account, timeout=IO_TIMEOUT)
        rooms = {room.strip() for room in self.env.get("LMER_MATRIX_ROOMS", "").split(",") if room.strip()}
        account_key = f"{account.homeserver}\n{account.user_id}"
        try:
            saved = await _blocking(ingress_store.cursor, account_key)
            self._matrix_since = saved["since"]
            self._matrix_synced_rooms = set(saved["rooms"])
            if await _blocking(reader.whoami) != account.user_id:
                raise IngressError("matrix_account_mismatch")
            joined = {}
            retry_at = 0.0
            room_filter = {
                "timeline": {"limit": 20, "types": ["m.room.message"]},
                "state": {"lazy_load_members": True, "types": []},
                "ephemeral": {"types": []}, "account_data": {"types": []},
            }
            sync_filter = {"room": room_filter, "presence": {"types": []}, "account_data": {"types": []}}
            while True:
                await self._replay("matrix", reader)
                if rooms - joined.keys() and time.monotonic() >= retry_at:
                    for room in sorted(rooms - joined.keys()):
                        try:
                            joined[room] = await _blocking(reader.join, room)
                        except MatrixError as exc:
                            reason = mention_routing.error_reason(exc)
                            self._update("matrix", last_error=reason)
                            logger.warning("assistant_ingress_join_failed transport=matrix conversation=%s reason=%s",
                                           room, reason)
                    retry_at = time.monotonic() + RETRY_MAX
                if rooms and not joined:
                    self._update("matrix", up=False, state="retrying")
                    await asyncio.sleep(max(0, retry_at - time.monotonic()))
                    continue
                selected = sorted(set(joined.values()))
                if rooms:
                    room_filter["rooms"] = selected
                body = await _blocking(reader.sync, since=self._matrix_since,
                                       filter_body=sync_filter, timeout_ms=SYNC_TIMEOUT_MS)
                first = self._matrix_since is None
                initial_rooms = set(selected) - self._matrix_synced_rooms
                cursor = body.get("next_batch")
                if not isinstance(cursor, str) or not cursor:
                    raise IngressError("matrix_missing_sync_cursor")
                events = []
                for room_id, room in ((body.get("rooms") or {}).get("join") or {}).items():
                    timeline = room.get("timeline") or {}
                    if timeline.get("limited"):
                        logger.warning("assistant_ingress_gap transport=matrix conversation=%s reason=limited_sync", room_id)
                        self._update("matrix", last_error="limited_sync")
                    for event in timeline.get("events") or []:
                        self._update("matrix", last_event_at=utc_now_iso())
                        if first or room_id in initial_rooms:
                            mention_routing.drop("matrix", room_id, event, "initial_sync")
                        elif rooms and room_id not in selected:
                            mention_routing.drop("matrix", room_id, event, "room_not_selected")
                        else:
                            events.append((room_id, event))
                synced_rooms = self._matrix_synced_rooms | set(selected)
                await _blocking(ingress_store.matrix_batch, account_key, cursor, synced_rooms, events)
                self._matrix_since = cursor
                self._matrix_synced_rooms = synced_rooms
                self._update("matrix", up=True, state="up")
                await self._replay("matrix", reader)
        finally:
            reader._session.close()
