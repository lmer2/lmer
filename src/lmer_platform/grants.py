"""Grants: which person may reach Ratchet where, with which scopes (#754).

A grant is a person (a key in the people registry), a place and a set of
:mod:`lmer_cli.person_scopes`. A place is ``any`` (every Slack channel and
Matrix room) or one ``channel``. A grant gives its scopes only in the project
the conversation routes to when a request arrives, General when unrouted.

Saving the first grant writes ``grants_active``; from then on the platform
admits mentions from grants instead of the env allow lists, and the marker stays
when grants are deleted. Grants need projects mode. ``docs/PEOPLE-AND-GRANTS.md``
has the rest.
"""
from __future__ import annotations

import json
import os
from typing import Iterable, Optional

from lmer_cli import dm_access, person_scopes
from matrix_chat.connector import OPERATOR_USERS_ENV

from . import channel_routes, projects, store

__all__ = [
    "PLACE_ANY", "PLACE_CHANNEL", "MAX_GRANTS", "active", "listing", "add", "update", "remove",
    "remove_person", "scopes_for", "scopes_in", "places_of", "has_grant",
]

PLACE_ANY = "any"
PLACE_CHANNEL = "channel"
ANY_LABEL = "any channel"
MAX_GRANTS = 500
_ACTIVE = projects.GRANTS_ACTIVE
#: ``status`` in :func:`env_lists`: the list still decides everything it did,
#: only direct messages, or nothing.
ENV_GOVERNS, ENV_DM_ONLY, ENV_IGNORED = "governs", "dm_only", "ignored"


def _refuse(message, *, code="grant_invalid", status=400):
    raise projects.ProjectError(message, code=code, status=status)


def active() -> bool:
    """Whether grants, not the env lists, decide admission (since the first save)."""
    if not projects.enabled():
        return False
    with projects.reader() as db:
        return db.execute("SELECT 1 FROM metadata WHERE key=?", (_ACTIVE,)).fetchone() is not None


def _route(transport: str, conversation: str) -> str:
    return channel_routes.project_for(transport, conversation) or projects.GENERAL


def _row(row, names) -> dict:
    grant = {"id": row["id"], "person": row["person"], "place": row["place"], "label": row["label"],
             "scopes": list(json.loads(row["scopes"])), "created_at": row["created_at"]}
    if row["place"] == PLACE_CHANNEL:
        routed = channel_routes.project_for(row["transport"], row["conversation"])
        grant.update(transport=row["transport"], conversation=row["conversation"],
                     project_id=routed or projects.GENERAL,
                     project_name=names.get(routed or projects.GENERAL), routed=bool(routed))
    return grant


def listing(person: Optional[str] = None) -> list:
    """Every grant, or *person*'s, each channel grant with the project it reaches now."""
    if not projects.enabled():
        return []
    names = {project["id"]: project["name"] for project in projects.listing()}
    with projects.reader() as db:
        rows = db.execute("SELECT * FROM grants ORDER BY person, id").fetchall()
    return [_row(row, names) for row in rows if person is None or row["person"] == person]


def _scopes(value: object) -> tuple:
    try:
        scopes = person_scopes.parse(value)
    except person_scopes.ScopeError as exc:
        _refuse(f"scopes: {exc}")
    if not scopes:
        _refuse("A grant needs at least one scope.")
    return scopes


def add(person: str, place: object, scopes: object, *, channel: object = None,
        known: Iterable[str] = (), env=None) -> dict:
    """Save a grant for *person*, one of the *known* people keys; returns it."""
    if not projects.enabled():
        _refuse("Grants need projects mode.", code="projects_required", status=409)
    if person not in set(known):
        _refuse(f"{person!r} is not in the people registry; add the person first.", status=404)
    granted = _scopes(scopes)
    if place == PLACE_ANY:
        if channel not in (None, ""):
            _refuse("An any-channel grant names no channel.")
        transport, conversation, label = "", "", ANY_LABEL
    elif place == PLACE_CHANNEL:
        transport, conversation, label = channel_routes.lookup(channel, env)
    else:
        _refuse("place must be 'any' or 'channel'; direct messages are not a grant place.")
    with projects.operation(), projects.database() as db:
        if db.execute("SELECT COUNT(*) FROM grants").fetchone()[0] >= MAX_GRANTS:
            _refuse(f"There are already {MAX_GRANTS} grants.", status=409)
        if db.execute("SELECT 1 FROM grants WHERE person=? AND place=? AND transport=? AND conversation=?",
                      (person, place, transport, conversation)).fetchone():
            _refuse(f"{person} already has a grant for {label}; change its scopes instead.",
                    code="grant_exists", status=409)
        cursor = db.execute(
            "INSERT INTO grants (person,place,transport,conversation,label,scopes,created_at) VALUES (?,?,?,?,?,?,?)",
            (person, place, transport, conversation, label, json.dumps(list(granted)), store.utc_now_iso()))
        db.execute("INSERT OR IGNORE INTO metadata VALUES (?,?)", (_ACTIVE, store.utc_now_iso()))
        grant_id = cursor.lastrowid
    return next(grant for grant in listing(person) if grant["id"] == grant_id)


def update(grant_id: object, scopes: object) -> dict:
    """Replace a grant's scopes; the place never changes (remove and add instead)."""
    granted = _scopes(scopes)
    with projects.operation(), projects.database() as db:
        row = db.execute("SELECT person FROM grants WHERE id=?", (grant_id,)).fetchone()
        if not row:
            _refuse("No such grant.", code="grant_not_found", status=404)
        db.execute("UPDATE grants SET scopes=? WHERE id=?", (json.dumps(list(granted)), grant_id))
    return next(grant for grant in listing(row["person"]) if grant["id"] == grant_id)


def remove(grant_id: object) -> str:
    """Remove one grant; returns whose it was."""
    with projects.operation(), projects.database() as db:
        row = db.execute("SELECT person FROM grants WHERE id=?", (grant_id,)).fetchone()
        if not row:
            _refuse("No such grant.", code="grant_not_found", status=404)
        db.execute("DELETE FROM grants WHERE id=?", (grant_id,))
    return row["person"]


def remove_person(person: str) -> int:
    """Drop every grant of a person leaving the registry; how many went."""
    if not projects.enabled():
        return 0
    with projects.operation(), projects.database() as db:
        return db.execute("DELETE FROM grants WHERE person=?", (person,)).rowcount


def _grants_of(person: Optional[str]) -> list:
    if not person or not projects.enabled():
        return []
    with projects.reader() as db:
        return db.execute("SELECT * FROM grants WHERE person=?", (person,)).fetchall()


def scopes_for(person: Optional[str], transport: str, conversation: str, project_id: Optional[str]) -> tuple:
    """*person*'s scopes for a mention in *conversation* admitted to *project_id*.

    A grant counts when its place covers the conversation and the conversation
    routes to *project_id*; a mention that lands in another project (named in the
    text, or a thread another project owns) carries nothing from it.
    """
    rows = _grants_of(person)
    if not rows or not project_id or _route(transport, conversation) != project_id:
        return ()
    held = set()
    for row in rows:
        if row["place"] == PLACE_ANY or (row["transport"], row["conversation"]) == (transport, conversation):
            held.update(json.loads(row["scopes"]))
    return person_scopes.canonical(held)


def scopes_in(person: Optional[str], project_id: Optional[str]) -> tuple:
    """*person*'s scopes in *project_id* from every grant that can reach it.

    For a request with no channel of its own, such as a reply under Ratchet's
    DM: every any-channel grant, and each channel grant whose channel routes to
    the project (General for an unrouted one).
    """
    held = set()
    for row in _grants_of(person) if project_id else ():
        if row["place"] == PLACE_ANY or _route(row["transport"], row["conversation"]) == project_id:
            held.update(json.loads(row["scopes"]))
    return person_scopes.canonical(held)


def scopes_in_thread(person: Optional[str], transport: str, conversation: str, project_id: Optional[str]) -> tuple:
    """*person*'s scopes for a post in a thread in *conversation* connected to a run in *project_id*.

    :func:`scopes_in`, limited to grants whose place covers the conversation
    (plan T12): an any-channel grant always, a grant on this conversation when
    it routes to the project. A run off the channel's route still hears people
    whose grant covers every channel.
    """
    held = set()
    for row in _grants_of(person) if project_id else ():
        if row["place"] == PLACE_ANY or (
                (row["transport"], row["conversation"]) == (transport, conversation)
                and _route(transport, conversation) == project_id):
            held.update(json.loads(row["scopes"]))
    return person_scopes.canonical(held)


def places_of(person: Optional[str]) -> list:
    """The labels of *person*'s places, for the reply to a mention from elsewhere."""
    return sorted({row["label"] for row in _grants_of(person)}, key=lambda label: (label != ANY_LABEL, label))


def has_grant(person: Optional[str]) -> bool:
    return bool(_grants_of(person))


def holds(person: Optional[str], scope: str) -> bool:
    """Whether any of *person*'s grants carries *scope*, wherever its place."""
    return any(scope in json.loads(row["scopes"]) for row in _grants_of(person))



def env_lists(env=None, *, on: Optional[bool] = None) -> list:
    """The host allow lists, whether each is set, and what it still decides.

    Once grants are active, the DM lists keep governing direct messages only
    (spec section 8), and the Matrix operator list is ignored: operator-only
    answers in connected threads follow the ``operator`` scope, except in a
    run launched from a shell, which grants do not reach.
    """
    environ = os.environ if env is None else env
    on = active() if on is None else on
    rows = []
    for name, direct in ((dm_access.SLACK_ALLOW_LIST_ENV, True), (dm_access.MATRIX_ALLOW_LIST_ENV, True),
                         (OPERATOR_USERS_ENV, False)):
        status = ENV_GOVERNS if not on else ENV_DM_ONLY if direct else ENV_IGNORED
        rows.append({"name": name, "set": bool((environ.get(name) or "").strip()), "status": status})
    return rows
