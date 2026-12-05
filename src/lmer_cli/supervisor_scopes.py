"""The scopes an operator grants a project's assistant over its workers (#603).

One vocabulary for the daemon that stamps, the bus that checks an answer
against its question, and ``lmer-signal`` that shows the stamp. What each scope
permits, and the gates no scope reaches, are in ``docs/PROJECTS.md``.

Three spellings of one set: a list in settings and API bodies, a comma list on
the command line and in env, and ``+``-joined in a stamp
(``authority=answer+confirm``). An empty set is stamped ``none``.
"""
from __future__ import annotations

from typing import Iterable, Optional

__all__ = [
    "SCOPES", "SCOPE_ANSWER", "SCOPE_CONFIRM", "SCOPE_STEER", "SCOPE_SCOPE", "SCOPE_LIFECYCLE",
    "RECOMMENDED", "KINDLESS_ANSWER", "LEGACY_LEVELS", "LEGACY_LEVEL_SCOPES", "LEGACY_LEVEL_SENT",
    "NONE", "ENV",
    "ScopeError", "parse", "canonical", "stamp", "parse_stamp", "legacy_level", "env_value",
]

SCOPE_ANSWER = "answer"
SCOPE_CONFIRM = "confirm"
SCOPE_STEER = "steer"
SCOPE_SCOPE = "scope"
SCOPE_LIFECYCLE = "lifecycle"
#: Canonical order: every set is written in it.
SCOPES = (SCOPE_ANSWER, SCOPE_CONFIRM, SCOPE_STEER, SCOPE_SCOPE, SCOPE_LIFECYCLE)
#: The one-click preset Project settings offers; never applied by default.
RECOMMENDED = (SCOPE_ANSWER, SCOPE_CONFIRM, SCOPE_STEER, SCOPE_LIFECYCLE)
#: What an answer to a question asked without ``--kind`` needs, and is stamped
#: with: the reach the ``approvals`` level had.
KINDLESS_ANSWER = (SCOPE_ANSWER, SCOPE_CONFIRM)

NONE = "none"
#: The #594 levels, weakest first. Still sent to an image that predates scopes.
LEGACY_LEVELS = (NONE, "approvals", "full")
#: Frozen: ``full`` means these five, so a scope added later never widens a
#: setting stored as a level.
LEGACY_LEVEL_SCOPES = {
    NONE: (),
    "approvals": (SCOPE_ANSWER, SCOPE_CONFIRM),
    "full": (SCOPE_ANSWER, SCOPE_CONFIRM, SCOPE_STEER, SCOPE_SCOPE, SCOPE_LIFECYCLE),
}
#: What a grant must hold before an image that predates scopes is sent a level.
#: Wider than the read map for ``approvals``: that level also lets the worker
#: take a "go" on a brief or direction from the assistant, which is ``steer``.
LEGACY_LEVEL_SENT = {
    NONE: (),
    "approvals": (SCOPE_ANSWER, SCOPE_CONFIRM, SCOPE_STEER),
    "full": (SCOPE_ANSWER, SCOPE_CONFIRM, SCOPE_STEER, SCOPE_SCOPE, SCOPE_LIFECYCLE),
}

#: Exported to a worker at spawn: its grant at launch, as a comma list.
ENV = "LMER_SUPERVISOR_SCOPES"


class ScopeError(ValueError):
    """Not a scope, or not a set of them."""


def canonical(scopes: Iterable[str]) -> tuple:
    """*scopes* de-duplicated, in :data:`SCOPES` order. Names must be valid."""
    given = set(scopes)
    unknown = sorted(given - set(SCOPES))
    if unknown:
        raise ScopeError(f"unknown scope {unknown[0]!r}: the scopes are {', '.join(SCOPES)}")
    return tuple(name for name in SCOPES if name in given)


def parse(value: object, *, legacy: bool = False) -> tuple:
    """A scope set from a list or a comma list; ``None`` and ``""`` are empty.

    With *legacy*, a #594 level name stands for its frozen set. Without it, a
    level name is refused: a message declares what it is, not a level.
    """
    if value is None:
        return ()
    if isinstance(value, str):
        text = value.strip().lower()
        if legacy and text in LEGACY_LEVEL_SCOPES:
            return LEGACY_LEVEL_SCOPES[text]
        names = [part.strip() for part in text.split(",")]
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
    """The stamp text: ``answer+confirm``, or ``none`` for an empty set."""
    return "+".join(canonical(scopes)) or NONE


def parse_stamp(text: object) -> Optional[tuple]:
    """The set a stored stamp names, ``None`` for something that is no stamp.

    A #594 level stamp on an old record reads through the frozen map, so a
    record written before scopes still means what it meant.
    """
    if not isinstance(text, str):
        return None
    if text in LEGACY_LEVEL_SCOPES:
        return LEGACY_LEVEL_SCOPES[text]
    try:
        names = text.split("+")
        scopes = canonical(names)
    except ScopeError:
        return None
    return scopes if len(scopes) == len(names) and stamp(scopes) == text else None


def legacy_level(grant: Iterable[str]) -> str:
    """The widest #594 level to send an older image for *grant*: one whose
    :data:`LEGACY_LEVEL_SENT` set *grant* covers, so never wider than it."""
    held = set(grant)
    for level in reversed(LEGACY_LEVELS):
        if set(LEGACY_LEVEL_SENT[level]) <= held:
            return level
    return NONE


def env_value(grant: Iterable[str]) -> str:
    """:data:`ENV`'s value: a comma list, empty when nothing is granted."""
    return ",".join(canonical(grant))
