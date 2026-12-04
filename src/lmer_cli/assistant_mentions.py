"""Host listener configuration and delivery to the local assistant inbox."""
from __future__ import annotations

import os
import time
from dataclasses import dataclass

ENABLED_ENV = "LMER_ASSISTANT_MENTION_ROUTING"
BACKLOG_ENV = "LMER_ASSISTANT_MENTION_BACKLOG"
DEFAULT_BACKLOG = 10
MAX_BACKLOG = 100
#: The daemon's refusal of a change that waited out its project operation
#: (#744): nothing ran, so the mention is sent again rather than dropped.
OPERATION_BUSY = "project_operation_busy"
#: Calls :func:`forward` makes while the daemon answers busy. Each busy answer
#: already took the daemon's 30 s wait, so two calls (30 + 2 + 30 s) stay near the
#: 60 s one call could wait before #744 while the daemon stays busy; a late lock
#: then a slow homeserver makes it about 92 s (30 + 2 + 60). The Matrix listener
#: does not sync while it forwards (#752).
BUSY_ATTEMPTS = 2
_sleep = time.sleep


@dataclass(frozen=True)
class Settings:
    enabled: bool = False
    backlog: int = DEFAULT_BACKLOG

    @classmethod
    def from_env(cls, env=None) -> "Settings":
        environ = os.environ if env is None else env
        raw = environ.get(ENABLED_ENV, "false").strip().lower()
        if raw not in {"", "0", "false", "no", "off", "1", "true", "yes", "on"}:
            raise ValueError(f"{ENABLED_ENV} must be true or false (1/0, yes/no, on/off)")
        try:
            backlog = int(environ.get(BACKLOG_ENV, str(DEFAULT_BACKLOG)))
        except (TypeError, ValueError):
            raise ValueError(f"{BACKLOG_ENV} must be an integer from 0 to {MAX_BACKLOG}") from None
        if not 0 <= backlog <= MAX_BACKLOG:
            raise ValueError(f"{BACKLOG_ENV} must be an integer from 0 to {MAX_BACKLOG}")
        return cls(raw in {"1", "true", "yes", "on"}, backlog)


def local_endpoint():
    """This host's daemon, reached with its secret; ``None`` when no secret file exists."""
    # deferred: import cost — lmer_platform.config/client pull in requests, ~150 ms on a cold import here
    from lmer_platform import config
    from lmer_platform.client import Endpoint

    resolved = config.load()
    credential = config.read_secret(resolved)
    if not credential:
        return None
    address = resolved.bind_address
    if address in {"0.0.0.0", "::"}:
        address = "127.0.0.1" if address == "0.0.0.0" else "::1"
    host = f"[{address}]" if ":" in address else address
    return Endpoint(f"http://{host}:{resolved.bind_port}", credential)


def forward(transport: str, conversation: str, event: dict) -> dict:
    """Ask this host's daemon to admit an event; never fall back to spawning."""
    # deferred: import cost — lmer_platform.client pulls in requests, ~150 ms on a cold import here
    from lmer_platform.client import Call, PlatformError, request

    endpoint = local_endpoint()
    if endpoint is None:
        raise PlatformError("assistant routing needs the local platform daemon and its secret file")
    call = Call("POST", "/api/assistant/requests", body={
        "transport": transport, "conversation": conversation, "event": event,
    })
    for attempt in range(1, BUSY_ATTEMPTS + 1):
        response = request(endpoint, call, timeout=60.0)
        pause = _busy_pause(response)
        if pause is None or attempt == BUSY_ATTEMPTS:
            break
        _sleep(pause)
    if response.status_code != 200:
        raise PlatformError(f"assistant request refused (HTTP {response.status_code})")
    result = response.json()
    if result.get("status") == "disabled":
        raise PlatformError(
            f"assistant routing is disabled on the daemon; align {ENABLED_ENV} "
            "and restart the daemon and listeners"
        )
    return result


def _busy_pause(response):
    """The ``Retry-After`` seconds of a retryable busy 503, else ``None``."""
    if response.status_code != 503:
        return None
    try:
        detail = response.json().get("detail")
        if detail.get("code") != OPERATION_BUSY or detail.get("retryable") is not True:
            return None
        return max(1.0, float(response.headers.get("retry-after", "")))
    except (AttributeError, TypeError, ValueError):
        return None


def _matrix_mention(event, bot_id):
    # deferred: cycle — matrix_chat.listener imports this module at top
    from matrix_chat.listener import is_assistant_mention

    return is_assistant_mention(event, bot_id)


def route_connected_mention(transport, conversation, event, *, bot_id):
    """A mention targets the supervisor while ordinary worker replies stay connected."""
    if not Settings.from_env().enabled:
        return False
    if transport == "slack":
        mentioned = bool(bot_id and f"<@{bot_id}>" in str(event.get("text") or ""))
        event = {**event, "type": "app_mention", "channel": conversation}
    else:
        mentioned = _matrix_mention(event, bot_id)
    if not mentioned:
        return False
    forward(transport, conversation, event)
    return True
