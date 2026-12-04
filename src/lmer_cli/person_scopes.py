"""The scopes the operator grants a person who talks to Ratchet (#754).

A grant gives a person these scopes in one project; the daemon stamps a
request with them, and the assistant acts within that stamp by its
instructions (the daemon checks it only on a handoff). They are a separate
vocabulary from :mod:`lmer_cli.supervisor_scopes`, the assistant's authority
over workers; ``_WORKER`` is the one bridge between them.
``docs/PEOPLE-AND-GRANTS.md`` says what each scope permits.

Spellings match the supervisor scopes: a list in storage and API bodies, a
comma list on the command line, ``+``-joined in a stamp, ``none`` when empty.
"""
from __future__ import annotations

from typing import Iterable, Optional

from . import supervisor_scopes

__all__ = [
    "SCOPES", "OPERATIONAL", "PRESETS", "NONE", "SCOPE_CONVERSE", "SCOPE_TIME", "SCOPE_ANSWER",
    "SCOPE_STEER", "SCOPE_START", "SCOPE_LIFECYCLE", "SCOPE_OPERATOR", "SCOPE_HOST",
    "ScopeError", "canonical", "parse", "stamp", "parse_stamp", "worker_scopes",
]

SCOPE_CONVERSE = "converse"
SCOPE_TIME = "time"
SCOPE_ANSWER = "answer"
SCOPE_STEER = "steer"
SCOPE_START = "start"
SCOPE_LIFECYCLE = "lifecycle"
SCOPE_OPERATOR = "operator"
SCOPE_HOST = "host"
#: Canonical order: every set is written in it.
SCOPES = (
    SCOPE_CONVERSE, SCOPE_TIME, SCOPE_ANSWER, SCOPE_STEER, SCOPE_START, SCOPE_LIFECYCLE,
    SCOPE_OPERATOR, SCOPE_HOST,
)
#: Every scope but ``host``, which is granted on its own and never by a preset.
OPERATIONAL = SCOPES[:-1]
#: The settings UI's one-click sets. A grant stores its scopes, never a preset name.
PRESETS = {
    "conversational": (SCOPE_CONVERSE,),
    "collaborator": (SCOPE_CONVERSE, SCOPE_TIME, SCOPE_ANSWER, SCOPE_STEER),
    "full_operator": OPERATIONAL,
}
NONE = supervisor_scopes.NONE

#: Which supervisor scopes each person scope corresponds to: what Ratchet's
#: instructions let it stamp on a worker for that person (:func:`worker_scopes`),
#: and which person scope answers a question asked with a kind in a connected
#: thread (:func:`carrying`). ``operator`` maps to nothing: an operator-only gate
#: is passed by the person's own post, never through Ratchet.
_WORKER = {
    SCOPE_ANSWER: (supervisor_scopes.SCOPE_ANSWER, supervisor_scopes.SCOPE_CONFIRM),
    SCOPE_STEER: (supervisor_scopes.SCOPE_STEER, supervisor_scopes.SCOPE_SCOPE),
    SCOPE_LIFECYCLE: (supervisor_scopes.SCOPE_LIFECYCLE,),
}


class ScopeError(ValueError):
    """Not a person scope, or not a set of them."""


def canonical(scopes: Iterable[str]) -> tuple:
    """*scopes* de-duplicated, in :data:`SCOPES` order. Names must be valid."""
    given = set(scopes)
    unknown = sorted(given - set(SCOPES))
    if unknown:
        raise ScopeError(f"unknown scope {unknown[0]!r}: the scopes are {', '.join(SCOPES)}")
    return tuple(name for name in SCOPES if name in given)


def parse(value: object) -> tuple:
    """A scope set from a list or a comma list; ``None`` and ``""`` are empty."""
    if value is None:
        return ()
    if isinstance(value, str):
        names = [part.strip().lower() for part in value.split(",")]
        if names == [""]:
            return ()
        if "" in names:
            raise ScopeError(f"empty scope name in {value!r}")
        return canonical(names)
    if isinstance(value, (list, tuple)):
        if not all(isinstance(item, str) for item in value):
            raise ScopeError("scopes must be names")
        return canonical(item.strip().lower() for item in value)
    raise ScopeError(f"scopes must be a list or a comma list, got {type(value).__name__}")


def stamp(scopes: Iterable[str]) -> str:
    """The stamp text: ``converse+time``, or ``none`` for an empty set."""
    return "+".join(canonical(scopes)) or NONE


def parse_stamp(text: object) -> Optional[tuple]:
    """The set a stamp names, ``None`` for text that is no canonical stamp."""
    if not isinstance(text, str):
        return None
    if text == NONE:
        return ()
    names = text.split("+")
    try:
        scopes = canonical(names)
    except ScopeError:
        return None
    return scopes if stamp(scopes) == text and len(scopes) == len(names) else None


def carrying(kind: str) -> Optional[str]:
    """The person scope that corresponds to the supervisor scope *kind*, if any:
    the one a connected-thread reply needs to answer a question asked with it."""
    return next((scope for scope, kinds in _WORKER.items() if kind in kinds), None)


def worker_scopes(scopes: Iterable[str]) -> tuple:
    """The supervisor scopes a request carrying *scopes* lets Ratchet stamp by its
    instructions, canonical."""
    allowed = {name for scope in canonical(scopes) for name in _WORKER.get(scope, ())}
    return supervisor_scopes.canonical(allowed)
