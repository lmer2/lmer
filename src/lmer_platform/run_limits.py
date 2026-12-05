"""Run limits per person (#764).

The operator can give a person two numbers: how many live runs they may own in
any one channel, and how many in total. A run belongs to the person whose
conversation request was being handled when its session started, and it counts
while that session is alive. A start made for a request stamped ``operator`` is
not checked; one with no person behind it is neither checked nor owned.
``docs/PEOPLE-AND-GRANTS.md`` has the rest.
"""
from __future__ import annotations

import logging
from typing import Optional

from lmer_cli import person_scopes

from . import containers, grants, projects, registry, runs, store

__all__ = ["CODE", "LIMIT_CHANNEL", "LIMIT_TOTAL", "MAX_LIMIT", "all_limits", "limits_of", "set_limits",
           "remove_person", "owner_for", "refusal", "record", "live_owned", "live_counts"]

logger = logging.getLogger(__name__)

CODE = "run_limit_reached"
LIMIT_CHANNEL, LIMIT_TOTAL = "channel", "total"
MAX_LIMIT = 10_000
_FIELDS = ("per_channel", "total")


def _unset() -> dict:
    return dict.fromkeys(_FIELDS)


def all_limits() -> dict:
    """Every person's limits that are set, by person key."""
    if not projects.enabled():
        return {}
    with projects.reader() as db:
        rows = db.execute("SELECT person, per_channel, total FROM person_limits").fetchall()
    return {row["person"]: {"per_channel": row["per_channel"], "total": row["total"]} for row in rows}


def limits_of(person: str) -> dict:
    """``{per_channel, total}`` for *person*; ``None`` is no limit."""
    return all_limits().get(person) or _unset()


def _limit(name: str, value: object) -> Optional[int]:
    if value is None:
        return None
    # bool is an int: true must not read as a limit of 1.
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_LIMIT:
        raise projects.ProjectError(f"{name} must be a whole number from 0 to {MAX_LIMIT}, or null for no limit.",
                                    code="limit_invalid", status=400)
    return value


def set_limits(person: str, body: object, *, known) -> dict:
    """Replace *person*'s limits from ``{per_channel, total}``, both given; null for both clears them."""
    if not projects.enabled():
        raise projects.ProjectError("Run limits need projects mode.", code="projects_required", status=409)
    if person not in set(known):
        raise projects.ProjectError(f"{person!r} is not in the people registry.", code="person_unknown", status=404)
    # Both named: a safety setting must not fall open on a field left out.
    if not isinstance(body, dict) or set(body) != set(_FIELDS):
        raise projects.ProjectError("Send both per_channel and total; null is no limit.", code="limit_invalid",
                                    status=400)
    values = {name: _limit(name, body[name]) for name in _FIELDS}
    with projects.operation(), projects.database() as db:
        if values["per_channel"] is None and values["total"] is None:
            db.execute("DELETE FROM person_limits WHERE person=?", (person,))
        else:
            db.execute("INSERT INTO person_limits (person, per_channel, total) VALUES (?,?,?) "
                       "ON CONFLICT(person) DO UPDATE SET per_channel=excluded.per_channel, total=excluded.total",
                       (person, values["per_channel"], values["total"]))
    return values


def remove_person(person: str) -> None:
    """Forget a person leaving the registry, or a key added fresh: their limits
    and the runs they own, so whoever is added under the key inherits neither."""
    if not projects.enabled():
        return
    with projects.operation(), projects.database() as db:
        db.execute("DELETE FROM person_limits WHERE person=?", (person,))
        db.execute("DELETE FROM session_owners WHERE person=?", (person,))


def owner_for(request: Optional[dict]) -> Optional[dict]:
    """Who owns a run started for *request*, the conversation request being
    handled, or ``None`` when it has no owner: grants not active, no request,
    or a request admitted without a person."""
    if not request or not request.get("person") or request.get("scopes") is None:
        return None
    if not grants.active():
        return None
    return {"person": request["person"], "transport": request["transport"],
            "conversation": request["conversation"], "project_id": request["project_id"],
            "request_id": request["id"], "operator": person_scopes.SCOPE_OPERATOR in request["scopes"]}


def _run_of(entry: dict) -> dict:
    task = entry.get("task") if isinstance(entry.get("task"), dict) else {}
    parts = runs.run_key_of_entry(entry)
    return {"run": runs.run_key(*parts) if parts else None, "taskdef": task.get("taskdef"),
            "target": task.get("target")}


def _live(*, strict: bool) -> dict:
    """Live registry entries by session id, the liveness the host concurrency
    cap counts by, plus ``None`` for each session whose entry was set aside as
    corrupt: the registry lost what it knew about those, not that they ended.

    *strict* raises :class:`store.StoreError` rather than returning a listing
    with a hole in it, for a caller that acts on a session's absence.
    """
    try:
        aside = registry.set_aside_ids()
    except store.StoreError:
        if strict:
            raise
        aside = set()
    live = dict.fromkeys(aside)
    live.update((entry.get("id"), entry) for entry in registry.list_sessions(live_only=True, strict=strict))
    return live


def _retire_ended(live: dict) -> dict:
    """*live* without the set-aside sessions the runtime shows have ended, whose
    owner rows are deleted here. One with no container left has ended; while
    the runtime cannot be asked, it keeps counting."""
    aside = {session for session, entry in live.items() if entry is None}
    if not aside:
        return live
    with projects.reader() as db:
        owned = {row["session"] for row in db.execute("SELECT session FROM session_owners")} & aside
    ended = set()
    for session in owned:
        try:
            if not containers.has_container(session):
                ended.add(session)
        except containers.DiscoveryError:
            continue
    if ended:
        with projects.database() as db:
            db.executemany("DELETE FROM session_owners WHERE session=?", [(session,) for session in ended])
        logger.info("platform_run_limits_retired_set_aside sessions=%s", ",".join(sorted(ended)))
    return {session: entry for session, entry in live.items() if session not in ended}


def _owned(person: str, live: dict) -> list:
    with projects.reader() as db:
        rows = db.execute("SELECT * FROM session_owners WHERE person=? ORDER BY started_at, session",
                          (person,)).fetchall()
    unread = {"run": None, "taskdef": None, "target": None, "entry_unreadable": True}
    return [{"session": row["session"], "transport": row["transport"], "conversation": row["conversation"],
             "project_id": row["project_id"],
             **(_run_of(live[row["session"]]) if live[row["session"]] is not None else unread)}
            for row in rows if row["session"] in live]


def live_owned(person: str) -> list:
    """*person*'s owned sessions that are alive, oldest first. For display."""
    return _owned(person, _live(strict=False)) if projects.enabled() else []


def live_counts() -> dict:
    """How many live runs each person owns, from one registry listing. For display."""
    if not projects.enabled():
        return {}
    live = _live(strict=False)
    with projects.reader() as db:
        rows = db.execute("SELECT person, session FROM session_owners").fetchall()
    counts: dict = {}
    for row in rows:
        if row["session"] in live:
            counts[row["person"]] = counts.get(row["person"], 0) + 1
    return counts


def _message(person: str, limit: str, allowed: int, count: int) -> str:
    where = "in this channel" if limit == LIMIT_CHANNEL else "in total"
    if allowed == 0:
        return f"{person} may not start runs {where} (limit 0)."
    noun = "run" if count == 1 else "runs"
    return f"{person} has {count} live {noun} {where} (limit {allowed})."


def refusal(owner: Optional[dict]) -> Optional[dict]:
    """Why a start for *owner* is refused, or ``None`` when it may go ahead.

    The refusal names the limit reached (the channel one first) and lists the
    counted runs in the request's own project, so the person can choose one to
    shut down; runs in other projects are only counted (``elsewhere``), as the
    assistant serving this request sees no other project. Raises
    :class:`store.StoreError` when the registry cannot be listed whole.
    """
    if owner is None or owner["operator"]:
        return None
    limits = limits_of(owner["person"])
    if limits["per_channel"] is None and limits["total"] is None:
        return None
    owned = _owned(owner["person"], _retire_ended(_live(strict=True)))
    here = [run for run in owned
            if (run["transport"], run["conversation"]) == (owner["transport"], owner["conversation"])]
    for limit, allowed, counted in ((LIMIT_CHANNEL, limits["per_channel"], here),
                                    (LIMIT_TOTAL, limits["total"], owned)):
        if allowed is not None and len(counted) >= allowed:
            shown = [run for run in counted if run["project_id"] == owner["project_id"]]
            return {"code": CODE, "message": _message(owner["person"], limit, allowed, len(counted)),
                    "person": owner["person"], "limit": limit, "allowed": allowed, "runs": shown,
                    "elsewhere": len(counted) - len(shown)}
    return None


def record(session: str, owner: Optional[dict]) -> None:
    """Record *owner* as the owner of the new *session*, and drop the rows of
    sessions that have ended. Called inside :func:`projects.operation`."""
    if owner is None or not projects.enabled():
        return
    with projects.database() as db:
        db.execute("INSERT OR REPLACE INTO session_owners "
                   "(session, person, transport, conversation, project_id, request_id, started_at) "
                   "VALUES (?,?,?,?,?,?,?)",
                   (session, owner["person"], owner["transport"], owner["conversation"], owner["project_id"],
                    owner["request_id"], store.utc_now_iso()))
    try:
        live = _retire_ended(_live(strict=True))
    except store.StoreError:
        return  # pruned at the next start; a partial listing must not drop live runs
    with projects.database() as db:
        ended = [row["session"] for row in db.execute("SELECT session FROM session_owners")
                 if row["session"] != session and row["session"] not in live]
        db.executemany("DELETE FROM session_owners WHERE session=?", [(ended_session,) for ended_session in ended])
