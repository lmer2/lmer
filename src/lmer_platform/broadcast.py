"""Send one operator message to every running assistant (issue 782).

Each selected assistant gets one bus ``message`` carrying the stamp the caller
supplies — the API builds it with the same helpers as a message typed into that
project's chat, so a broadcast is indistinguishable from typing the text into
each chat. Assistants that are not running are listed and skipped; nothing is
queued for later.
"""
from __future__ import annotations

from contextlib import nullcontext
import logging
import secrets
from typing import Callable

from lmer_cli import comms as bus_comms
from urllib3.exceptions import ConnectTimeoutError

from . import comms, rotate_requests
from . import project_context as scope
from .store import append_event

logger = logging.getLogger(__name__)

MAX_TEXT_CHARS = bus_comms.MAX_TEXT_CHARS[bus_comms.KIND_MESSAGE]

#: Outcomes per target, in the reply and the event.
DELIVERED = "delivered"
NOT_RUNNING = "not_running"
NOT_SELECTED = "not_selected"
NOT_REACHED = "not_reached"
FAILED = "failed"
#: The session did not answer cleanly, so it may or may not hold the message:
#: the operator checks that project's chat before sending again.
UNCERTAIN = "uncertain"


class BroadcastError(ValueError):
    """A request the caller has to change before it can be sent."""


def validated_text(text: object) -> str:
    """*text* as given, once the bus's own rule would store it."""
    try:
        bus_comms.human_message_text(text)
    except bus_comms.CommsError as exc:
        raise BroadcastError(str(exc)) from None
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise BroadcastError("text holds a non-printing character (a lone surrogate)") from None
    return text


def validated_selection(workspace_ids: object) -> frozenset:
    """The projects the operator ticked. Required, so a client that loses its
    list sends nothing rather than everything."""
    if not isinstance(workspace_ids, list) or not all(isinstance(item, str) for item in workspace_ids):
        raise BroadcastError("workspace_ids must be a list of project ids")
    if not workspace_ids:
        raise BroadcastError("workspace_ids is empty: tick at least one project")
    return frozenset(workspace_ids)


def targets() -> list[dict]:
    """Every assistant a broadcast could reach, running or not."""
    return rotate_requests.targets()


def send_all(text: object, workspace_ids: object, stamp: Callable[[str], dict]) -> dict:
    """Post *text* to every selected running assistant, stamped by *stamp(session_id)*."""
    text = validated_text(text)
    selected = validated_selection(workspace_ids)
    broadcast_id = secrets.token_hex(4)
    hub = comms.ensure_hub()
    results = []
    for target in targets():
        result = {**target, "outcome": NOT_RUNNING, "message_id": None, "detail": None}
        if not (target["running"] and target["session_id"]):
            pass
        elif (target["workspace_id"] or "") not in selected:
            result["outcome"] = NOT_SELECTED
        else:
            result.update(_post(hub, target, broadcast_id, text, stamp))
        results.append(result)
    append_event(
        "assistant_broadcast_sent",
        note=broadcast_id,
        data={
            "broadcast": broadcast_id,
            # The length, not the text: the event log is the thing people paste around.
            "chars": len(text),
            "targets": [
                {key: item[key] for key in ("workspace_id", "session_id", "outcome", "message_id")}
                for item in results
            ],
        },
    )
    return {"broadcast": broadcast_id, "targets": results}


def _post(hub, target: dict, broadcast_id: str, text: str, stamp: Callable[[str], dict]) -> dict:
    """One project's receipt, classified by how far the record got, never by
    exception type alone: "not sent" only when nothing can be on its bus."""
    session_id = target["session_id"]
    left = []
    try:
        with scope.bound(target["workspace_id"]) if target["workspace_id"] else nullcontext():
            payload = hub.post(session_id, kind=bus_comms.KIND_MESSAGE, text=text,
                               before_send=lambda: left.append(True), **stamp(session_id))
    except comms.NoBus:
        return {"outcome": NOT_REACHED, "detail": "this session has no message bus"}
    except Exception as exc:  # one project's failure must not cost the others their message or receipt
        if not left or _refused(exc) or _never_connected(exc):
            logger.warning("platform_broadcast_failed session=%s broadcast=%s error=%s",
                           session_id, broadcast_id, exc)
            return {"outcome": FAILED, "detail": str(exc) or type(exc).__name__}
        logger.warning("platform_broadcast_uncertain session=%s broadcast=%s error=%s",
                       session_id, broadcast_id, exc)
        return {"outcome": UNCERTAIN, "detail": "its session did not answer cleanly, so it may or may not have it"}
    return {"outcome": DELIVERED, "message_id": (payload.get("message") or {}).get("id")}


def _refused(exc: BaseException) -> bool:
    """The bus answered 400: it refused the record and stored nothing. Any other
    non-ok answer (a relay failing after the append is a 500) may follow a store."""
    return isinstance(exc, comms.CommsError) and getattr(exc, "status", None) == 400


def _never_connected(exc: BaseException) -> bool:
    """The transport reports that no connection was made, so nothing was sent."""
    seen = set()
    pending = [exc]
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, ConnectTimeoutError):  # NewConnectionError is one
            return True
        pending.extend([current.__cause__, current.__context__, getattr(current, "reason", None)])
        pending.extend(arg for arg in getattr(current, "args", ()) if isinstance(arg, BaseException))
    return False
