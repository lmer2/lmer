"""Temporary standing orders (issue 448).

Short, titled rules that sit after the permanent standing orders in a
Ratchet's starting context, either for one project or for every project on
the host ("all"). One host-wide order is one record, so an edit or delete
reaches every Ratchet, and a Ratchet that is not running reads the current
list at its next start.

Past its ``expires_at`` an order is *inactive*: kept and listed, never served
to a Ratchet, and reactivated by giving it a new date or none. Nothing here
deletes an order on its own. See docs/PLATFORM-QUICKSTART.md.
"""
from __future__ import annotations

from contextlib import nullcontext
from datetime import date, datetime, time as day_time, timezone
import logging
import re
import secrets
import unicodedata
from typing import Optional

from lmer_cli import comms as bus_comms

from . import assistant, comms, projects, rotate_requests, store
from . import project_context as scope_context
from .transcripts import _scrub

logger = logging.getLogger(__name__)

FILE = "temporary_orders.json"
MAX_TITLE_CHARS = 80
MAX_TEXT_CHARS = 1000
#: Per project, and again for the host-wide list.
MAX_PER_SCOPE = 20
SCOPE_PROJECT = "project"
SCOPE_ALL = "all"
SCOPES = (SCOPE_PROJECT, SCOPE_ALL)
AUTHORS = ("operator", "assistant")
#: The digest kind a Ratchet is spooled when an order changes or lapses.
DIGEST_KIND = "standing_orders_changed"
#: The bus ref of the pane line (``transcripts._PLATFORM_REFS`` draws it as the platform's).
LINE_REF = "standing-order:"
_VERBS = {"added": "added", "edited": "edited", "removed": "deleted"}
HEADING = ("## Temporary standing orders (in force now; while in force, each overrides any permanent "
           "order it contradicts, and ends when its condition ends. Each order is a title line, where "
           "the title is the double-quoted part and everything after it on that line is the "
           "platform's note, then the order's text with every line quoted by \"> \".)")
#: The fields an edit may change; an edit that changes none of them is refused.
_CHANGEABLE = ("title", "text", "expires_at", "scope", "workspace_id")
#: Runs of blank lines in an order's text become one, so its rendered size stays bounded.
_BLANK_RUNS = re.compile(r"\n(?:[ \t]*\n)+")


class OrderError(ValueError):
    status = 400


class OrderNotFound(OrderError):
    status = 404


class OrderConflict(OrderError):
    """The caller's ``version`` is not the stored one: re-read, then re-apply."""

    status = 409

    def __init__(self, message: str, current: dict):
        super().__init__(message)
        self.current = current


def path():
    return store.platform_dir() / FILE


def _stored() -> list:
    """Every stored entry, as written: writers keep the ones :func:`_usable` skips."""
    stored = (store.read_json(path()) or {}).get("orders") or []
    if not isinstance(stored, list):
        raise store.StoreError(f"{path()}: 'orders' is not a list")
    return stored


def _usable(item: object) -> bool:
    """Whether an entry has the shape this module writes; a hand edit may break it."""
    if not isinstance(item, dict):
        return False
    expires = item.get("expires_at")
    return (isinstance(item.get("id"), str) and isinstance(item.get("title"), str)
            and isinstance(item.get("text"), str) and item.get("scope", SCOPE_PROJECT) in SCOPES
            and all(item.get(key) is None or isinstance(item.get(key), str)
                    for key in ("workspace_id", "author_workspace_id", "updated_by_workspace_id"))
            and isinstance(item.get("version", 1), int)
            # An unreadable end date must not read as "in force forever".
            and (expires is None or _parse(expires) is not None))


def _read() -> list:
    """The usable orders; any other entry is skipped, logged, and left on disk."""
    stored = _stored()
    usable = [item for item in stored if _usable(item)]
    if len(usable) != len(stored):
        logger.warning("platform_temporary_orders_skipped count=%d path=%s", len(stored) - len(usable), path())
    return usable


def _write(orders: list) -> None:
    store.write_json(path(), {"orders": orders})


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(when: datetime) -> str:
    return when.astimezone(timezone.utc).strftime(store.TS_FORMAT)


def _parse(stamp: object) -> Optional[datetime]:
    try:
        return datetime.strptime(stamp, store.TS_FORMAT).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def is_active(order: dict, now: Optional[datetime] = None) -> bool:
    expires = _parse(order.get("expires_at"))
    return expires is None or expires > (now or _now())


def _has_content(value: str) -> bool:
    """Whether anything is left outside control, format and separator characters."""
    return any(unicodedata.category(char)[0] not in "CZ" for char in value)


def _clean_title(value: str) -> str:
    """One line, without control or format characters (bidi overrides, zero-width, BOM) or lone surrogates.

    Applied on read as well as on write: a hand-edited title must not span lines.
    """
    kept = "".join(char for char in _scrub(value)
                   if char.isspace() or unicodedata.category(char) not in ("Cc", "Cf", "Cs"))
    return " ".join(kept.split())


def _clean_text(value: str) -> str:
    """Every line boundary ``str.splitlines`` knows (\\r, U+2028, form feed…) as one ``\\n``,
    control characters and lone surrogates dropped (tabs kept), and runs of blank lines collapsed.

    A lone surrogate, which only a hand edit of the file can leave, cannot be encoded."""
    lines = ["".join(char for char in line if char == "\t" or unicodedata.category(char) not in ("Cc", "Cs"))
             for line in _scrub(value).splitlines()]
    return _BLANK_RUNS.sub("\n\n", "\n".join(lines)).strip()


def has_text(value: str) -> bool:
    """Whether *value* keeps anything visible once cleaned as an order's text is."""
    return _has_content(_clean_text(value))


def quoted_text(value: str) -> str:
    """*value* cleaned as an order's text is, every line prefixed with ``> `` (issue 818 shares it)."""
    return "\n".join(f"> {line}" for line in _clean_text(value).split("\n"))


def _title(value: object) -> str:
    title = _clean_title(value) if isinstance(value, str) else ""
    if not _has_content(title):
        raise OrderError("title is required: a few words naming the order")
    if len(title) > MAX_TITLE_CHARS:
        raise OrderError(f"title is {len(title)} characters; the limit is {MAX_TITLE_CHARS}")
    return title


def _text(value: object) -> str:
    # Scrubbed before the bound, as the permanent document is (T87).
    text = _clean_text(value) if isinstance(value, str) else ""
    if not _has_content(text):
        raise OrderError("text is required: the rule itself")
    if len(text) > MAX_TEXT_CHARS:
        raise OrderError(f"text is {len(text)} characters; the limit is {MAX_TEXT_CHARS}")
    return text


def _expiry(value: object, now: datetime) -> Optional[str]:
    """``None`` clears the date. A bare date means the end of that day, UTC."""
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise OrderError("expires_at must be an ISO-8601 date or time, or null")
    try:
        when = datetime.combine(date.fromisoformat(value.strip()), day_time(23, 59, 59), tzinfo=timezone.utc)
    except ValueError:
        when = None
    if when is None:
        try:
            when = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            raise OrderError(f"expires_at is not an ISO-8601 date or time: {value!r}") from None
    if when.tzinfo is None:
        raise OrderError("expires_at needs a timezone, such as Z, or a bare date")
    if when <= now:
        raise OrderError("expires_at is in the past: give a later date, or none")
    try:
        return _stamp(when)
    except OverflowError:
        raise OrderError("expires_at is out of range") from None


def _scope(value: object) -> str:
    if value is None:
        return SCOPE_PROJECT
    if value not in SCOPES:
        raise OrderError(f"scope must be one of {list(SCOPES)}, got {value!r}")
    return value


def _author(value: str) -> str:
    if value not in AUTHORS:
        raise ValueError(f"author must be one of {AUTHORS}")
    return value


def _visible(order: dict, workspace_id: Optional[str]) -> bool:
    return order.get("scope") == SCOPE_ALL or order.get("workspace_id") == workspace_id


def _owner(scope: str, workspace_id: Optional[str]) -> Optional[str]:
    return None if scope == SCOPE_ALL else workspace_id


def _check_room(orders: list, scope: str, workspace_id: Optional[str]) -> None:
    owner = _owner(scope, workspace_id)
    held = sum(1 for item in orders
               if _usable(item) and item.get("scope") == scope and item.get("workspace_id") == owner)
    if held >= MAX_PER_SCOPE:
        where = "for all projects" if scope == SCOPE_ALL else "in this project"
        raise OrderError(f"there are already {MAX_PER_SCOPE} temporary orders {where}; "
                         "delete one first")


def public(order: dict, now: Optional[datetime] = None) -> dict:
    """An order as the API serves it: scrubbed again on the way out (T87)."""
    return {
        "id": order["id"],
        "scope": order.get("scope", SCOPE_PROJECT),
        "workspace_id": order.get("workspace_id"),
        "title": _clean_title(order.get("title") or ""),
        "text": _scrub(order.get("text") or ""),
        "expires_at": order.get("expires_at"),
        "created_at": order.get("created_at"),
        "updated_at": order.get("updated_at"),
        "author": order.get("author"),
        "updated_by": order.get("updated_by"),
        # The project the writer acted from: for a host-wide order, the only trace of which
        # project's assistant set it.
        "author_workspace_id": order.get("author_workspace_id"),
        "updated_by_workspace_id": order.get("updated_by_workspace_id"),
        "version": order.get("version", 1),
        "active": is_active(order, now),
    }


def _ordered(orders: list, workspace_id: Optional[str]) -> list:
    """Host-wide first, then this project's; creation order within each."""
    seen = [item for item in orders if _visible(item, workspace_id)]
    return ([item for item in seen if item.get("scope") == SCOPE_ALL]
            + [item for item in seen if item.get("scope") != SCOPE_ALL])


def listing(workspace_id: Optional[str], *, named: bool = False) -> list:
    """Every order visible from *workspace_id*, in force or not.

    *named* adds the writers' project names (``author_project``,
    ``updated_by_project``) for the pane and ``lmer-ctl``; the status poll skips them.
    """
    now = _now()
    served = [public(item, now) for item in _ordered(_read(), workspace_id)]
    if named:
        names: dict = {}
        for item in served:
            for field, key in (("author_project", "author_workspace_id"),
                               ("updated_by_project", "updated_by_workspace_id")):
                ws = item[key]
                if ws not in names:
                    names[ws] = _project_name(ws)
                item[field] = names[ws]
    return served


def in_force(workspace_id: Optional[str]) -> list:
    return [item for item in listing(workspace_id) if item["active"]]


def counts(workspace_id: Optional[str]) -> dict:
    orders = listing(workspace_id)
    active = sum(1 for item in orders if item["active"])
    return {"active": active, "inactive": len(orders) - active}


def writer(order: dict, *, last: bool = False,
           assistant_name: str = bus_comms.DEFAULT_ASSISTANT_NAME) -> str:
    """Who set (or, with *last*, last changed) an order: "the operator" or "Ratchet in Orchard"."""
    author = order.get("updated_by" if last else "author")
    if author != "assistant":
        return "the operator"
    project = _project_name(order.get("updated_by_workspace_id" if last else "author_workspace_id"))
    return f"{assistant_name} in {project}" if project else assistant_name


def render(workspace_id: Optional[str], assistant_name: str = bus_comms.DEFAULT_ASSISTANT_NAME) -> str:
    """The block a Ratchet reads after its permanent standing orders."""
    orders = listing(workspace_id)
    active = [item for item in orders if item["active"]]
    inactive = len(orders) - len(active)
    parts = [HEADING] if active else []
    for item in active:
        # Every order carries the platform's note, so a title imitating one is never the only one.
        setter = writer(item, assistant_name=assistant_name)
        changer = writer(item, last=True, assistant_name=assistant_name)
        notes = ["all projects" if item["scope"] == SCOPE_ALL else "this project", f"set by {setter}"]
        if item["version"] > 1 and changer != setter:
            notes.append(f"last changed by {changer}")
        if item["expires_at"]:
            notes.append(f"until {item['expires_at'][:10]} {item['expires_at'][11:16]} UTC")
        # Every line quoted, so no line of an order can read as a heading, a tag or another order;
        # cleaned again because the file is hand-editable.
        parts.append(f"### {_quoted(item)}  ({' · '.join(notes)})\n{quoted_text(item['text'])}")
    if inactive:
        parts.append(f"({inactive} inactive temporary {'order is' if inactive == 1 else 'orders are'} "
                     "kept; the operator can reactivate them.)")
    return "\n\n".join(parts)


def add(workspace_id: Optional[str], body: dict, *, author: str) -> dict:
    now = _now()
    scope = _scope(body.get("scope"))
    order = {
        "id": secrets.token_hex(4),
        "scope": scope,
        "workspace_id": _owner(scope, workspace_id),
        "title": _title(body.get("title")),
        "text": _text(body.get("text")),
        "expires_at": _expiry(body.get("expires_at"), now),
        "created_at": _stamp(now),
        "updated_at": _stamp(now),
        "author": _author(author),
        "updated_by": author,
        "author_workspace_id": workspace_id,
        "updated_by_workspace_id": workspace_id,
        "version": 1,
    }
    with store.mutating(path()):
        orders = _stored()
        _check_room(orders, scope, workspace_id)
        orders.append(order)
        _write(orders)
    return public(order, now)


def _find(orders: list, workspace_id: Optional[str], order_id: object) -> int:
    for index, item in enumerate(orders):
        if _usable(item) and item["id"] == order_id and _visible(item, workspace_id):
            return index
    raise OrderNotFound(f"no temporary order {order_id!r} here")


def _versioned(order: dict, version: object, now: datetime) -> None:
    if isinstance(version, str) and version.isdecimal():
        version = int(version)
    if not isinstance(version, int) or isinstance(version, bool):
        raise OrderError("version is required: the order's version as you last read it")
    if version != order.get("version", 1):
        raise OrderConflict(
            f"this order changed since you read it (version {version}, now "
            f"{order.get('version', 1)}): re-read it and apply your change again",
            public(order, now),
        )


def edit(workspace_id: Optional[str], order_id: str, body: dict, *, author: str) -> tuple[dict, dict]:
    """Apply *body*'s fields; returns ``(before, after)``."""
    now = _now()
    with store.mutating(path()):
        orders = _stored()
        index = _find(orders, workspace_id, order_id)
        before = dict(orders[index])
        _versioned(before, body.get("version"), now)
        after = dict(before)
        if "title" in body:
            after["title"] = _title(body["title"])
        if "text" in body:
            after["text"] = _text(body["text"])
        if "expires_at" in body:
            after["expires_at"] = _expiry(body["expires_at"], now)
            after.pop("expiry_noticed", None)
        if "scope" in body:
            scope = _scope(body["scope"])
            if scope != before.get("scope"):
                _check_room(orders, scope, workspace_id)
                after["scope"], after["workspace_id"] = scope, _owner(scope, workspace_id)
        if all(after.get(key) == before.get(key) for key in _CHANGEABLE):
            raise OrderError("nothing to change: the order already has these values")
        after.update(updated_at=_stamp(now), updated_by=_author(author), updated_by_workspace_id=workspace_id,
                     version=before.get("version", 1) + 1)
        orders[index] = after
        _write(orders)
    return public(before, now), public(after, now)


def remove(workspace_id: Optional[str], order_id: str, version: object) -> dict:
    now = _now()
    with store.mutating(path()):
        orders = _stored()
        index = _find(orders, workspace_id, order_id)
        _versioned(orders[index], version, now)
        gone = orders.pop(index)
        _write(orders)
    return public(gone, now)


def _lapsed(item: dict, now: datetime) -> bool:
    return bool(item.get("expires_at") and not is_active(item, now)
                and item.get("expiry_noticed") != item["expires_at"])


def _lapse_due(now: Optional[datetime] = None) -> bool:
    """Unlocked: this runs on every detector tick and nearly always finds nothing."""
    now = now or _now()
    return any(_lapsed(item, now) for item in _read())


def take_expired() -> list:
    """Orders that lapsed since they were last noticed, marked noticed in the same write.

    Takes the lock unconditionally; :func:`announce_expired` checks :func:`_lapse_due` first.

    Once per date: reactivating clears the mark, so the next lapse is noticed again.
    """
    now = _now()
    lapsed = []
    with store.mutating(path()):
        orders = _stored()
        for item in orders:
            if _usable(item) and _lapsed(item, now):
                item["expiry_noticed"] = item["expires_at"]
                lapsed.append(public(item, now))
        if lapsed:
            _write(orders)
    return lapsed


def _quoted(order: dict) -> str:
    """The title in prose quotes it cannot close: a stored title may hold a double quote."""
    return '"' + order["title"].replace('"', "'") + '"'


def _label(order: dict) -> str:
    return f"temporary order {_quoted(order)}" + (" (all projects)" if order["scope"] == SCOPE_ALL else "")


def _project_name(workspace_id: Optional[str]) -> Optional[str]:
    if not workspace_id or not projects.enabled():
        return None
    try:
        return projects.get(workspace_id)["name"]
    except Exception:  # noqa: BLE001 - a name is decoration; an unreadable project must not fail a read
        return None


def _running_targets() -> list:
    return [target for target in rotate_requests.targets() if target["running"] and target["session_id"]]


def spool(targets: list, note: str, data: dict) -> list:
    """One ``standing_orders_changed`` digest per running Ratchet; a stopped one reads at its next start.

    Shared with the permanent document's digest (issue 818).
    """
    reached = []
    for target in targets:
        payload = dict(data)
        if target["workspace_id"]:
            payload["workspace_id"] = target["workspace_id"]
        try:
            if assistant.notify(note, kind=DIGEST_KIND, data=payload):
                reached.append(target["workspace_id"])
        except Exception as exc:  # noqa: BLE001 - one project's spool must not cost the others theirs
            logger.warning("platform_standing_orders_digest_failed workspace=%s data=%s error=%s",
                           target["workspace_id"], data, exc)
    return reached


def _spool(targets: list, note: str, order: dict) -> list:
    return spool(targets, note, {"order": order["id"]})


def _pane_line(session_id: str, workspace_id: Optional[str], text: str, order: dict, action: str) -> bool:
    """A platform note on the Ratchet's own bus: drawn in its pane, never typed into it."""
    try:
        with scope_context.bound(workspace_id) if workspace_id else nullcontext():
            comms.ensure_hub().post(session_id, kind=bus_comms.KIND_NOTE, text=text,
                                    channel=bus_comms.CHANNEL_PLATFORM,
                                    # The bus keeps one record per ref, so each change needs its own.
                                    ref=f"{LINE_REF}{order['id']}:{action}:{order['version']}")
    except Exception as exc:  # noqa: BLE001 - the change is stored and recorded either way
        logger.warning("platform_temporary_order_line_failed session=%s order=%s error=%s",
                       session_id, order["id"], exc)
        return False
    return True


def announce(action: str, order: dict, *, author: str, workspace_id: Optional[str],
             session_id: Optional[str] = None, before: Optional[dict] = None,
             assistant_name: str = bus_comms.DEFAULT_ASSISTANT_NAME) -> dict:
    """Record a change and tell the other side (issue 448, spec §4).

    The operator's change reaches every running Ratchet the order applies to as a
    digest. A Ratchet's change shows as a platform line in its own pane, and a
    host-wide one also reaches every other running Ratchet. Telling them is best
    effort; the event is written for every stored change, and its failure is the
    caller's error.
    """
    told = {"digests": [], "pane_line": None}
    try:
        told = _tell(action, order, author=author, workspace_id=workspace_id, session_id=session_id,
                     before=before, assistant_name=assistant_name)
    except Exception as exc:  # noqa: BLE001 - the change is stored; telling others is best effort
        logger.warning("platform_temporary_order_announce_failed order=%s action=%s error=%s",
                       order["id"], action, exc)
        told["announce_error"] = str(exc) or type(exc).__name__
    store.append_event(f"temporary_order_{action}", note=order["id"], data={
        "order": order["id"], "scope": order["scope"], "workspace_id": workspace_id,
        "author": author, "title": order["title"], "version": order["version"],
        # The length, not the text: the event log is the thing people paste around.
        "chars": len(order["text"]), "digests": told["digests"], "pane_line": told["pane_line"],
        "announce_error": told.get("announce_error"),
    })
    return told


def _tell(action: str, order: dict, *, author: str, workspace_id: Optional[str],
          session_id: Optional[str], before: Optional[dict], assistant_name: str) -> dict:
    host_wide = order["scope"] == SCOPE_ALL or bool(before and before["scope"] == SCOPE_ALL)
    owner = order["workspace_id"] if order["scope"] != SCOPE_ALL else (before or {}).get("workspace_id")
    targets = [target for target in _running_targets()
               if host_wide or (target["workspace_id"] or None) == (owner or workspace_id)]
    if author == "assistant":
        targets = [target for target in targets if (target["workspace_id"] or None) != workspace_id]
        project = _project_name(workspace_id)
        actor = f"{assistant_name} in {project}" if project and host_wide else assistant_name
    else:
        actor = "The operator"
    what = f"{_VERBS[action]} {_label(order)}"
    if action == "edited" and before and before["scope"] != order["scope"]:
        what = (f"synced temporary order {_quoted(order)} to all projects" if order["scope"] == SCOPE_ALL
                else f"moved temporary order {_quoted(order)} back to one project")
    elif action == "edited" and before and not before["active"] and order["active"]:
        what = f"reactivated {_label(order)}"
    digest = f"{actor} {what}; re-read GET /api/assistant/instructions."
    # An order out of force before and after changes nothing any assistant reads.
    unseen = not order["active"] and (action != "edited" or not (before or {}).get("active"))
    reached = [] if unseen else _spool(targets, digest, order)
    line = None
    if author == "assistant" and session_id:
        line = _pane_line(session_id, workspace_id, f"{assistant_name} {what}", order, action)
    return {"digests": reached, "pane_line": line}


def announce_expired() -> list:
    """The detector's stage: one event and one digest per lapse (spec §6).

    The running Ratchets are looked up before any lapse is marked noticed, so a
    failed lookup leaves the lapse due for the next tick rather than lost.
    """
    if not _lapse_due():
        return []
    running = _running_targets()
    lapsed = take_expired()
    for order in lapsed:
        targets = [target for target in running if order["scope"] == SCOPE_ALL
                   or (target["workspace_id"] or None) == order["workspace_id"]]
        reached = _spool(targets, f"Temporary order {_quoted(order)} expired and is no longer in force; "
                                  "the operator can reactivate it.", order)
        store.append_event("temporary_order_expired", note=order["id"], data={
            "order": order["id"], "scope": order["scope"], "workspace_id": order["workspace_id"],
            "title": order["title"], "expires_at": order["expires_at"], "digests": reached,
        })
    return lapsed
