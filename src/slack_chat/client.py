"""Slack Web API client for chat operations."""

import json
import math
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import requests

from lmer_cli import runref, thread_posts
from slack_chat import budget as replies_budget

#: The code of the error a background client raises when it is stopped while waiting for the budget.
BUDGET_WAIT_CANCELLED = "budget_wait_cancelled"

# Maximum number of times to retry after an HTTP 429 response.
_MAX_RETRIES = 3
REACTION_BUDGET_SECONDS = 5.0
_REACTION_WORKER = Path(__file__).with_name("_reaction_request.py")
# Slack's replies response schema includes messages[].blocks[].block_id;
# the upstream references for this transport marker are in docs/COMMS.md §9.
CONNECTION_NOTICE_BLOCK_PREFIX = "lmer-connection-status:"
# The files.* upload methods take form fields, not the JSON body the session defaults to.
_FORM_HEADERS = {"Content-Type": "application/x-www-form-urlencoded"}
_UPLOAD_TIMEOUT = 120.0
#: Slack refuses a section block whose text is longer than this.
MAX_SECTION_CHARS = 3000
_FENCE = "```"
#: Room kept in each piece to close a code fence it leaves open.
_FENCE_ROOM = len(_FENCE) + 1
#: What a section cut must not split: a link, an entity, an inline code span, a backtick run.
#: A span starts and ends on a non-space, so a stray backtick earlier on the
#: line (``it`s``) does not pair with the next span's opening one.
_UNCUTTABLE = re.compile(r"<[^<>\n]*>|&#?\w+;|`[^\s`](?:[^`\n]*[^\s`])?`|`+")
# files.completeUploadExternal's documented errors that refuse the request; the
# share step also takes verified_rejection's. Left out: internal_error and
# fatal_error ("part of the operation may have succeeded"), the temporary ones,
# file_update_failed, and rate limits.
COMPLETE_UPLOAD_REFUSALS = frozenset({
    "access_denied", "accesslimited", "account_inactive", "channel_not_found",
    "channels_limit_exceeded", "deprecated_endpoint", "ekm_access_denied",
    "enterprise_is_restricted", "file_not_found", "file_type_not_allowed",
    "file_uploads_except_images_disabled", "invalid_arg_name", "invalid_arguments",
    "invalid_array_arg", "invalid_auth", "invalid_blocks", "invalid_channel",
    "invalid_charset", "invalid_form_data", "invalid_post_type", "method_deprecated",
    "missing_post_type", "missing_scope", "no_permission", "not_allowed_token_type",
    "not_authed", "not_in_channel", "posting_to_channel_denied", "team_access_not_granted",
    "token_expired", "token_revoked", "two_factor_setup_required", "user_is_external_guest",
})


#: How far back :func:`recent_calls` can look.
CALL_WINDOW_SECONDS = 60.0
_CALLS: Dict[str, deque] = {}
_CALLS_LOCK = threading.Lock()


def _count_call(endpoint: str) -> None:
    now = time.monotonic()
    with _CALLS_LOCK:
        calls = _CALLS.setdefault(endpoint, deque())
        calls.append(now)
        while calls and calls[0] < now - CALL_WINDOW_SECONDS:
            calls.popleft()


def recent_calls(endpoint: str, window: float = CALL_WINDOW_SECONDS) -> int:
    """HTTP requests this process sent to *endpoint* in the last *window* seconds.

    Every attempt counts, a rate-limited one included, since Slack counts it too.
    Only this process: another process on the same token spends the same budget
    unseen.
    """
    since = time.monotonic() - min(window, CALL_WINDOW_SECONDS)
    with _CALLS_LOCK:
        return sum(1 for at in _CALLS.get(endpoint, ()) if at >= since)


def _cut_at(line: str, limit: int) -> int:
    """Where to cut an over-long *line*: never inside a ``<url|label>``, an
    ``&amp;``, an inline code span or a run of backticks, which a cut would
    leave as raw characters or as a fence nobody opened. Only a span longer
    than a whole piece is cut."""
    spans = [match.span() for match in _UNCUTTABLE.finditer(line)]
    cut = limit
    while True:
        inside = [start for start, end in spans if start < cut < end]
        if not inside:
            return cut
        if min(inside) == 0:
            return limit
        cut = min(inside)


def _section_texts(text: str) -> list:
    """*text* in pieces a section block takes, cut at line ends where it can be.

    A piece that leaves a code fence open is closed and the next reopened, since
    each section renders on its own. Always at least one piece: a section with
    no text is refused too.
    """
    limit = MAX_SECTION_CHARS - 2 * _FENCE_ROOM
    pieces, current = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            if current:
                pieces.append(current)
                current = ""
            cut = _cut_at(line, limit)
            pieces.append(line[:cut])
            line = line[cut:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            pieces.append(current)
            current = line
        else:
            current = candidate
    pieces.append(current)
    pieces = [piece for piece in pieces if piece.strip()] or [text.strip() or " "]
    if len(pieces) == 1:
        return pieces
    balanced, open_fence = [], False
    for piece in pieces:
        if open_fence:
            piece = f"{_FENCE}\n{piece}"
        if piece.count(_FENCE) % 2:
            piece, open_fence = f"{piece}\n{_FENCE}", True
        else:
            open_fence = False
        balanced.append(piece)
    return balanced


def strip_run_references(text: str) -> str:
    r"""Reduce every run reference in *text* to the label it shows (issue #241).

    Slack's `mrkdwn` has no `[label](url)` form (it spells links `<url|label>`)
    and nothing here converts markdown to it, so a reference posted verbatim
    arrives as raw characters where the run's name should be. Converted rather
    than left to the assistant, which cannot know whether its chat is bridged.

    **The substitution is context-free** — it does not know what a code span or
    a fenced block is, so a reference written as an *example* is reduced too. A
    thin name over `lmer_cli.runref` (#383 item 3), kept because the bridge's
    callers reach for it; the rest is in `docs/PLATFORM-QUICKSTART.md`, "Run
    references in chat".
    """
    return runref.strip_references(text)


class SlackError(Exception):
    """Typed exception for Slack API errors.

    ``code`` is Slack's own ``error`` field when the failure was an ``ok: false``
    reply, and ``None`` for a transport or HTTP failure. Carried as a field
    because callers classify on it — "your token cannot see this channel" and
    "Slack is having a bad day" are different answers with different statuses —
    and the message text is not a contract anything should match on.
    """

    def __init__(self, message: str, *, code: Optional[str] = None,
                 transient: bool = False, retry_after: Optional[int] = None) -> None:
        super().__init__(message)
        self.code = code
        #: HTTP 429 or 5xx, or no answer at all: worth retrying later.
        self.transient = transient
        #: The last 429's ``Retry-After`` in seconds, when Slack sent one.
        self.retry_after = retry_after


def _budget_message(endpoint: str, exhausted: "replies_budget.Exhausted") -> str:
    return (f"Slack API rate limited by this host's {endpoint} budget "
            f"({replies_budget.BUDGET_ENV}; a call is due in {exhausted.retry_after:.1f}s)")


def _rate_limited_message(endpoint: str, retries: int, retry_after: Optional[int]) -> str:
    detail = f"Retry-After {retry_after}s" if retry_after is not None else "no Retry-After"
    return f"Slack API rate limited after {retries} retries (HTTP 429 on {endpoint}; {detail})"


def scopes_granted(response) -> Optional[List[str]]:
    """The scopes Slack's ``x-oauth-scopes`` header grants; ``None`` without one.

    Reads a ``requests`` response or a slack_sdk one alike: both carry
    case-insensitive ``headers``.
    """
    granted = (getattr(response, "headers", None) or {}).get("x-oauth-scopes")
    if not isinstance(granted, str):
        return None
    return [scope.strip() for scope in granted.split(",") if scope.strip()]


class SlackClient:
    """Hand-rolled Slack Web API client using requests.Session with Bearer auth."""

    BASE_URL = "https://slack.com/api"

    def __init__(self, bot_token: Optional[str] = None, *, timeout: Optional[float] = None,
                 retries: int = _MAX_RETRIES, budget_class: str = replies_budget.FOREGROUND,
                 cancelled: Optional[Any] = None, budget: Optional["replies_budget.Budget"] = None):
        """Initialize SlackClient.

        Args:
            bot_token: Slack bot token. Defaults to the SLACK_BOT_TOKEN
                       environment variable.
            timeout: Optional requests timeout for each HTTP call.
            retries: Number of HTTP 429 retries; zero reports rate limiting immediately.
            budget_class: How this client draws on the host's
                ``conversations.replies`` budget: ``foreground`` for a caller
                someone is waiting on, ``background`` for a connector's poll.
            cancelled: For a background client, ends a wait for the budget.
            budget: The budget to draw on; the token's host-wide one by default.

        Raises:
            SlackError: If no token is available.
        """
        self.bot_token = bot_token or os.getenv("SLACK_BOT_TOKEN")
        self.timeout = timeout
        self.retries = retries
        #: The token's granted scopes as the last :meth:`auth_test` reported
        #: them; ``None`` before one, or when Slack sent no header.
        self.granted_scopes: Optional[List[str]] = None

        if not self.bot_token:
            raise SlackError(
                "Slack bot token required. Set SLACK_BOT_TOKEN environment "
                "variable or pass bot_token parameter."
            )

        self.budget_class = budget_class
        self.cancelled = cancelled
        self.budget = budget if budget is not None else replies_budget.Budget(self.bot_token)

        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {self.bot_token}",
            "Content-Type": "application/json; charset=utf-8",
        })

    def _request(self, method: str, endpoint: str, **kwargs) -> Dict[str, Any]:
        """Make an API request to the Slack Web API with 429 retry handling.

        Args:
            method: HTTP method (GET, POST, etc.).
            endpoint: Slack API method name (e.g. 'chat.postMessage').
            **kwargs: Passed through to requests.Session.request.

        Returns:
            Parsed JSON response body.

        Raises:
            SlackError: On {ok: false} responses or persistent HTTP 429 errors.
        """
        return self._request_with_response(method, endpoint, **kwargs)[0]

    def _request_with_response(self, method: str, endpoint: str, **kwargs):
        """The same call, with the response beside the parsed body.

        Slack states the token's **granted scopes** in a response header
        (`x-oauth-scopes`) rather than in any body, and one caller has to read
        them: opening a thread refuses an app carrying `chat:write.public`,
        because that scope is what makes `not_in_channel` — lmer's only evidence
        that a channel is off limits — stop firing (issue #429).
        """
        url = f"{self.BASE_URL}/{endpoint}"

        if self.timeout is not None:
            kwargs.setdefault("timeout", self.timeout)
        for attempt in range(self.retries + 1):
            if endpoint in replies_budget.BUDGETED_METHODS:
                # Every attempt, a 429 retry included: Slack counts those too.
                try:
                    self.budget.acquire(self.budget_class, cancelled=self.cancelled)
                except replies_budget.Exhausted as exc:
                    if exc.cancelled:
                        raise SlackError("stopped while waiting for the conversations.replies budget",
                                         code=BUDGET_WAIT_CANCELLED, transient=True) from None
                    raise SlackError(
                        _budget_message(endpoint, exc), code="ratelimited", transient=True,
                        retry_after=math.ceil(exc.retry_after),
                    ) from None
                except Exception as exc:
                    # The budget guards Slack's limit; an unusable record must not stop reads.
                    replies_budget.report_usable(exc)
                else:
                    replies_budget.report_usable()
            _count_call(endpoint)
            try:
                response = self.session.request(method, url, **kwargs)
                response.raise_for_status()
            except requests.HTTPError as exc:
                resp = exc.response
                if resp is not None and resp.status_code == 429:
                    # Slack sends integer seconds, but Retry-After may
                    # legally be an HTTP-date — fall back rather than raise.
                    try:
                        retry_after = int(resp.headers["Retry-After"])
                    except (KeyError, ValueError):
                        retry_after = None
                    if retry_after is not None and not 0 <= retry_after <= 86400:
                        retry_after = None
                    if attempt < self.retries:
                        time.sleep(1 if retry_after is None else retry_after)
                        continue
                    raise SlackError(
                        _rate_limited_message(endpoint, self.retries, retry_after),
                        code="ratelimited", transient=True, retry_after=retry_after,
                    ) from exc
                raise SlackError(
                    f"Slack API HTTP error: {exc}",
                    transient=resp is not None and resp.status_code >= 500,
                ) from exc
            except requests.RequestException as exc:
                raise SlackError(f"Request failed: {exc}", transient=True) from exc

            data: Dict[str, Any] = response.json()
            if not data.get("ok"):
                error_code = data.get("error", "unknown_error")
                raise SlackError(
                    f"Slack API error: {error_code}", code=error_code
                )
            return data, response

        # Should not be reached — the loop either returns or raises.
        raise SlackError("Slack API request failed after retries")  # pragma: no cover

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def add_reaction(self, channel: str, timestamp: str, name: str) -> None:
        """Best-effort reaction with a killable deadline, including DNS and cleanup."""
        try:
            result = subprocess.run(
                [sys.executable, "-I", str(_REACTION_WORKER)],
                input=json.dumps({"url": f"{self.BASE_URL}/reactions.add",
                                  "headers": dict(self.session.headers),
                                  "payload": {"channel": channel, "timestamp": timestamp, "name": name},
                                  "timeout": REACTION_BUDGET_SECONDS}),
                text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=REACTION_BUDGET_SECONDS, check=True, close_fds=True,
            )
            result = json.loads(result.stdout)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise SlackError(f"Reaction request failed: {exc.__class__.__name__}") from exc
        if "failure" in result:
            raise SlackError(f"Reaction request failed: {result['failure']}")
        data = result["data"]
        if not data.get("ok") and data.get("error") != "already_reacted":
            error = data.get("error", "unknown_error")
            raise SlackError(f"Slack API error: {error}", code=error)

    def post_message(
        self,
        channel: str,
        thread_ts: str,
        text: str,
        *,
        footer: Optional[str] = None,
        connection_notice: bool = False,
    ) -> str:
        """Post a message to a channel thread.

        Args:
            channel: Slack channel ID.
            thread_ts: Thread timestamp to reply in.
            text: Message text.
            footer: The "Sent by" line, shown small and grey under the text
                (#626); the plain ``text`` notifications show ends with it too.
            connection_notice: Mark a connector lifecycle notice for later attach snapshots.

        Returns:
            The ``ts`` of the posted message.

        Raises:
            SlackError: On Slack API errors.
        """
        # The single egress: converting per caller would leave the next
        # poster added here a surface that leaks raw markdown (#241).
        body = strip_run_references(text)
        footer = strip_run_references(footer) if footer else None
        payload = {
            "channel": channel,
            "thread_ts": thread_ts,
            "text": thread_posts.signed(body, footer),
        }
        if connection_notice or footer:
            blocks = [{"type": "section", "expand": True, "text": {"type": "mrkdwn", "text": part}}
                      for part in _section_texts(body)]
            if connection_notice:
                blocks[0]["block_id"] = CONNECTION_NOTICE_BLOCK_PREFIX + uuid.uuid4().hex
            if footer:
                blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": footer}]})
            payload["blocks"] = blocks
        data = self._request("POST", "chat.postMessage", json=payload)
        ts = data.get("ts")
        if ts is None:
            raise SlackError("Slack chat.postMessage response missing 'ts' field")
        return ts

    def upload_external(self, data: bytes, *, filename: str) -> str:
        """Upload *data* without sharing it anywhere yet; return its file id.

        The first two of Slack's three upload steps (``files.getUploadURLExternal``
        and the byte POST). Nothing is visible until :meth:`complete_upload`.
        Needs ``files:write``; Slack answers ``missing_scope`` without it.
        """
        reply = self._request(
            "POST", "files.getUploadURLExternal", data={"filename": filename, "length": len(data)},
            headers=_FORM_HEADERS,
        )
        upload_url, file_id = reply.get("upload_url"), reply.get("file_id")
        if not isinstance(upload_url, str) or not isinstance(file_id, str):
            raise SlackError("Slack files.getUploadURLExternal response missing 'upload_url' or 'file_id'")
        try:
            # A pre-signed URL: the bot token is not sent to it.
            response = requests.post(
                upload_url, data=data, headers={"Content-Type": "application/octet-stream"},
                # A request timeout sized for API calls must not cut the file short.
                timeout=max(self.timeout or 0.0, _UPLOAD_TIMEOUT),
            )
            response.raise_for_status()
        except requests.RequestException as exc:
            raise SlackError(f"Slack file upload failed: {exc.__class__.__name__}") from exc
        return file_id

    def complete_upload(self, file_id: str, channel: str, thread_ts: str, *, title: str) -> str:
        """Share an uploaded file into a thread; return the file id as the receipt."""
        data = self._request(
            "POST", "files.completeUploadExternal",
            data={"files": json.dumps([{"id": file_id, "title": title}]),
                  "channel_id": channel, "thread_ts": thread_ts},
            headers=_FORM_HEADERS,
        )
        if not any(isinstance(item, dict) and item.get("id") == file_id for item in data.get("files") or []):
            raise SlackError("Slack files.completeUploadExternal response does not name the file")
        return file_id

    def post_root(self, channel: str, text: str) -> Dict[str, Any]:
        """Post a message that is not a reply, opening a thread on it (#429).

        Args:
            channel: Slack channel ID, or a channel name (``#general``), which
                     ``chat.postMessage`` resolves itself.
            text: Message text.

        Returns:
            ``{"channel": <the id Slack resolved>, "ts": <the root's ts>}``.

        Raises:
            SlackError: On Slack API errors — ``not_in_channel`` and
                        ``channel_not_found`` among them, which is how a channel
                        the bot is not in is refused by name.
        """
        payload = {"channel": channel, "text": strip_run_references(text)}
        data = self._request("POST", "chat.postMessage", json=payload)
        ts = data.get("ts")
        resolved = data.get("channel")
        if ts is None or not isinstance(resolved, str):
            raise SlackError(
                "Slack chat.postMessage response missing 'ts' or 'channel' field"
            )
        return {"channel": resolved, "ts": ts}

    def open_dm(self, user_id: str) -> str:
        """The id of the 1:1 conversation with *user_id*, opening it if needed.

        ``conversations.open`` is idempotent: asked twice for the same person it
        returns the same channel, so a DM never stacks up conversations. Needs
        ``im:write``; Slack answers ``cannot_dm_bot`` for another app and
        ``user_not_found`` for an id nobody holds, and both are passed through
        by code (issue #441).
        """
        data = self._request("POST", "conversations.open", json={"users": user_id})
        channel = (data.get("channel") or {}).get("id")
        if not isinstance(channel, str) or not channel:
            raise SlackError("Slack conversations.open response carries no channel id")
        return channel

    def find_user(self, name: str) -> list:
        """Every user whose handle or display name is *name*, case-insensitively.

        A list rather than one user because the caller has to be able to tell
        "nobody" from "two people" — a DM sent to the wrong one of two matches is
        not recoverable. Needs ``users:read``; Slack answers ``missing_scope``
        without it, which the caller translates rather than swallows.
        """
        wanted = name.lstrip("@").casefold()
        found, cursor = [], None
        while True:
            params = {"limit": 200}
            if cursor:
                params["cursor"] = cursor
            data = self._request("GET", "users.list", params=params)
            for member in data.get("members") or []:
                if member.get("deleted"):
                    continue
                profile = member.get("profile") or {}
                names = {
                    str(member.get("name") or "").casefold(),
                    str(profile.get("display_name") or "").casefold(),
                }
                if wanted in names - {""}:
                    found.append({"id": member.get("id"), "name": member.get("name")})
            cursor = ((data.get("response_metadata") or {}).get("next_cursor") or "").strip()
            if not cursor:
                return found

    def find_handle(self, handle: str) -> list:
        """Every live member whose handle (``name``) is *handle*, case-insensitively.

        Unlike :meth:`find_user`, a display name never matches: anyone can set
        theirs to another person's handle, so it cannot confirm an account.
        Each match is the member object as Slack sent it.
        """
        wanted = handle.lstrip("@").casefold()
        found, cursor = [], None
        while True:
            params = {"limit": 200}
            if cursor:
                params["cursor"] = cursor
            data = self._request("GET", "users.list", params=params)
            for member in data.get("members") or []:
                if not member.get("deleted") and str(member.get("name") or "").casefold() == wanted:
                    found.append(member)
            cursor = ((data.get("response_metadata") or {}).get("next_cursor") or "").strip()
            if not cursor:
                return found

    def user_info(self, user_id: str) -> Dict[str, Any]:
        """The member object for *user_id*; ``user_not_found`` and ``missing_scope`` raise."""
        member = self._request("GET", "users.info", params={"user": user_id}).get("user")
        if not isinstance(member, dict) or member.get("id") != user_id:
            raise SlackError("Slack users.info response names another user", code="user_not_found")
        return member

    def find_channels(self, name: str) -> list:
        """The id of every unarchived channel named *name*, as a list for the same reason as :meth:`find_user`.

        Needs ``channels:read`` and ``groups:read``; Slack answers ``missing_scope`` without them.
        """
        wanted = name.lstrip("#").casefold()
        found, cursor = [], None
        while True:
            params = {"limit": 200, "exclude_archived": "true", "types": "public_channel,private_channel"}
            if cursor:
                params["cursor"] = cursor
            data = self._request("GET", "conversations.list", params=params)
            found += [channel.get("id") for channel in data.get("channels") or []
                      if str(channel.get("name") or "").casefold() == wanted]
            cursor = ((data.get("response_metadata") or {}).get("next_cursor") or "").strip()
            if not cursor:
                return found

    def workspace(self) -> Dict[str, Any]:
        """``{"host": …, "scopes": [...]}`` — the workspace, and what this token may do.

        One ``auth.test``, which needs no scope of its own, answering both
        questions opening a thread has to ask: which host to compose the new
        thread's permalink on, and whether the app carries a scope that would
        let it post into a channel nobody invited it to. ``scopes`` is ``None``
        when the header is absent — a proxy that strips it, an older API — which
        is *not knowing* rather than "no scopes".
        """
        data, response = self._request_with_response("POST", "auth.test")
        url = data.get("url")
        host = urlparse(url).hostname if isinstance(url, str) else None
        if not host:
            raise SlackError("Slack auth.test response carries no workspace url")
        return {"host": host, "scopes": scopes_granted(response)}

    def get_replies(
        self,
        channel: str,
        thread_ts: str,
        oldest: Optional[str] = None,
        *,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Retrieve all replies in a thread, following cursor pagination.

        Args:
            channel: Slack channel ID.
            thread_ts: Thread timestamp (parent message ``ts``).
            oldest: Optional lower bound timestamp for messages.
            limit: Fetch one page of at most this many messages and stop there,
                instead of paging through the whole thread.

        Returns:
            Flat list of message dicts across all pages.

        Raises:
            SlackError: On Slack API errors.
        """
        params: Dict[str, Any] = {
            "channel": channel,
            "ts": thread_ts,
        }
        if oldest is not None:
            params["oldest"] = oldest
        if limit is not None:
            params["limit"] = limit

        messages: List[Dict[str, Any]] = []

        while True:
            data = self._request("GET", "conversations.replies", params=params)
            messages.extend(data.get("messages", []))
            if limit is not None:
                break

            next_cursor = (
                data.get("response_metadata", {}).get("next_cursor") or ""
            )
            if not next_cursor:
                break
            params["cursor"] = next_cursor

        return messages

    def history_before(self, channel: str, before: str, limit: int) -> list:
        """Up to *limit* messages strictly before *before*, oldest first."""
        if limit == 0:
            return []
        found: list = []
        cursor = ""
        seen: set = set()
        while len(found) < limit:
            params = {"channel": channel, "latest": before, "inclusive": False,
                      "limit": limit - len(found)}
            if cursor:
                params["cursor"] = cursor
            data = self._request("GET", "conversations.history", params=params)
            found.extend(item for item in data.get("messages", [])
                         if isinstance(item, dict) and item.get("ts", "") < before)
            cursor = (data.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                break
            if cursor in seen:
                raise SlackError("history pagination repeated a cursor")
            seen.add(cursor)
        return list(reversed(found[:limit]))

    def auth_test(self) -> str:
        """Verify the bot token and return the bot's user ID.

        Returns:
            The ``user_id`` from auth.test. (Slack's auth.test response has
            no ``bot_user_id`` field — for an xoxb token, ``user_id`` is the
            bot's own user ID, which is what message ``user`` fields carry.)

        The same call reports the token's granted scopes, kept in
        :attr:`granted_scopes`.

        Raises:
            SlackError: On Slack API errors.
        """
        data, response = self._request_with_response("POST", "auth.test")
        user_id = data.get("user_id")
        if user_id is None:
            raise SlackError("Slack auth.test response missing 'user_id' field")
        self.granted_scopes = scopes_granted(response)
        return user_id
