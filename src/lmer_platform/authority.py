"""The assistant's delegated authority over a worker (#594, scopes since #603).

A project's ``supervisor_authority`` setting is the set of scopes the operator
has granted that project's assistant (:mod:`lmer_cli.supervisor_scopes`). The
daemon resolves the grant per session at send time and stamps the assistant's
records from it, so a worker reads the platform's marking rather than a claim
in the message. Unset, missing or unreadable resolves to no scopes. A setting
stored as a #594 level reads through the frozen level map.

What each scope permits, and the gates no scope reaches, are in
``docs/PROJECTS.md``. Those are honoured by the worker; what the platform
enforces is the stamp itself and the bus's refusals (:mod:`lmer_cli.comms`).
"""
from __future__ import annotations

from typing import Optional

from lmer_cli import supervisor_scopes as scopes

from . import projects, registry

SETTING_KEY = "supervisor_authority"
#: Exported to the worker at spawn: the #594 level its grant covers, for an
#: image that predates scopes (:data:`scopes.ENV` carries the grant itself).
ENV = "LMER_SUPERVISOR_AUTHORITY"
SCOPES_ENV = scopes.ENV
#: The registry ``task`` field holding a per-spawn override:
#: ``{"scopes": [...], "capped": bool}``, or ``{"level", "capped"}`` from #594.
TASK_KEY = "supervisor_authority"

__all__ = [
    "SETTING_KEY", "ENV", "SCOPES_ENV", "TASK_KEY", "AuthorityError", "validate",
    "project_grant", "spawn_grant", "for_session",
]


class AuthorityError(ValueError):
    """An unusable scope set, or an override its caller may not grant."""


def validate(value: object) -> tuple:
    """A setting or override as a canonical scope set; a level name is accepted."""
    try:
        return scopes.parse(value, legacy=True)
    except scopes.ScopeError as exc:
        raise AuthorityError(f"supervisor_authority: {exc}") from exc


def _stored(value: object) -> tuple:
    """A stored value, read leniently: anything unusable grants nothing."""
    try:
        return scopes.parse(value, legacy=True)
    except scopes.ScopeError:
        return ()


def project_grant(workspace_id: Optional[str]) -> tuple:
    if not workspace_id or not projects.enabled():
        return ()
    try:
        value = projects.get(workspace_id)["settings"].get(SETTING_KEY)
    except projects.ProjectError:
        return ()
    return _stored(value)


def spawn_grant(
    workspace_id: Optional[str], override: object, *, capped: bool,
) -> tuple[tuple, Optional[dict]]:
    """The grant a new session launches with, and the override to record.

    A *capped* override (one the assistant asked for) must be a subset of the
    project's grant: the assistant cannot grant itself more than the operator
    delegated.
    """
    standing = project_grant(workspace_id)
    if override is None:
        return standing, None
    grant = validate(override)
    if capped and not set(grant) <= set(standing):
        wider = [name for name in grant if name not in standing]
        raise AuthorityError(
            f"supervisor_authority {scopes.stamp(grant)!r} includes {', '.join(wider)}, which this "
            f"project does not grant ({scopes.stamp(standing)}); only the operator may widen it"
        )
    return grant, {"scopes": list(grant), "capped": capped}


def _recorded(recorded: object) -> Optional[tuple]:
    """The grant a recorded override gives: ``None`` when none is recorded,
    ``()`` when one is but cannot be read (it never falls back to the project's).
    """
    if recorded is None:
        return None
    if not isinstance(recorded, dict):
        return ()
    if "scopes" in recorded:
        try:
            return scopes.parse(recorded["scopes"])
        except scopes.ScopeError:
            return ()
    return scopes.LEGACY_LEVEL_SCOPES.get(recorded.get("level"), ())


def for_session(session_id: str) -> tuple:
    """The grant to apply to the assistant's record to *session_id*, now.

    Resolved at send time, so a project setting changed mid-run applies to the
    next message. A capped override never exceeds the current project grant.
    """
    standing = project_grant(projects.session_home(session_id))
    entry = registry.read_session(session_id) or {}
    recorded = (entry.get("task") or {}).get(TASK_KEY)
    grant = _recorded(recorded)
    if grant is None:
        return standing
    if not isinstance(recorded, dict) or recorded.get("capped") is not False:
        return tuple(name for name in grant if name in standing)
    return grant
