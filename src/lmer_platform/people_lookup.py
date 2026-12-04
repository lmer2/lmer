"""Confirm a Slack or Matrix account before it is added to the people registry (#754).

The settings UI adds a person by Slack handle or id, or by exact MXID. The
transport confirms the account, and the operator sees what it confirmed before
anything is saved. Only what the transport confirms counts: a Slack id, a Slack
handle matched exactly, or an MXID with a profile; a display name never matches.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Callable, Optional

from lmer_cli import dm_access, thread_access
from lmer_cli.comms import CHANNEL_MATRIX, CHANNEL_SLACK
from matrix_chat.client import MatrixError
from slack_chat.client import SlackError

__all__ = ["Account", "LookupRefused", "lookup"]

_MXID = re.compile(r"^@[^\s:]+:\S+$")
_HANDLE = re.compile(r"^@?[a-z0-9][a-z0-9._-]{0,79}$", re.IGNORECASE)
MAX_QUERY = 255


@dataclass(frozen=True)
class Account:
    """An account the transport confirmed. ``name`` is for display only."""
    transport: str
    id: str
    handle: str
    name: str

    def to_dict(self) -> dict:
        return asdict(self)


class LookupRefused(Exception):
    """The transport could not confirm one account; ``code`` says why."""

    def __init__(self, code: str, message: str, *, status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status


def lookup(transport: object, query: object, *, env=None,
           slack: Optional[Callable] = None, matrix: Optional[Callable] = None) -> Account:
    """The one account *query* names on *transport*, or :class:`LookupRefused`.

    *slack* and *matrix* build a client; the defaults use the platform's tokens.
    """
    if not isinstance(query, str) or not query.strip() or len(query) > MAX_QUERY:
        raise LookupRefused("invalid", f"Give a username or id of 1–{MAX_QUERY} characters.")
    query = query.strip()
    if transport == CHANNEL_SLACK:
        if not dm_access.slack_user_id(query) and not _HANDLE.match(query):
            raise LookupRefused("invalid", f"{query} is not a Slack handle or user id.")
        return _slack(query, (slack or _slack_client)(env))
    if transport == CHANNEL_MATRIX:
        if not _MXID.match(query):
            raise LookupRefused("invalid", f"{query} is not a Matrix user id; Matrix takes the exact MXID (@name:server).")
        return _matrix(query, (matrix or _matrix_client)(env))
    raise LookupRefused("invalid", "transport must be slack or matrix")


def _slack_client(env):
    return thread_access._slack_client(thread_access.slack_token(env))


def _matrix_client(env):
    return thread_access._matrix_client(thread_access.matrix_account(env))


def _slack(query: str, client) -> Account:
    try:
        if dm_access.slack_user_id(query):
            member = client.user_info(query)
        else:
            found = client.find_handle(query)
            if not found:
                raise LookupRefused("not_found", f"No Slack member has the handle @{query.lstrip('@')}.", status=404)
            if len(found) > 1:
                raise LookupRefused("ambiguous", f"More than one Slack member has the handle @{query.lstrip('@')}; "
                                                 "enter the user id instead.", status=409)
            member = found[0]
    except SlackError as exc:
        raise _slack_refusal(exc, query) from exc
    if member.get("deleted"):
        raise LookupRefused("not_found", f"The Slack account {member.get('id')} is deactivated.", status=404)
    profile = member.get("profile") or {}
    member_id = member.get("id")
    if not isinstance(member_id, str) or not dm_access.slack_user_id(member_id):
        raise LookupRefused("unreachable", "Slack's answer carries no user id.", status=502)
    return Account(CHANNEL_SLACK, member_id, str(member.get("name") or ""),
                   str(profile.get("real_name") or member.get("real_name") or member.get("name") or member_id))


def _slack_refusal(exc: SlackError, query: str) -> LookupRefused:
    if exc.code == "missing_scope":
        return LookupRefused("missing_scope", "The Slack bot token lacks users:read, so it cannot look members up; "
                                              "enter the user id instead.", status=422)
    if exc.code == "user_not_found":
        return LookupRefused("not_found", f"Slack knows no user {query}.", status=404)
    return LookupRefused("unreachable", f"Slack could not be asked ({exc.code or 'no answer'}).", status=502)


def _matrix(mxid: str, client) -> Account:
    try:
        profile = client.profile(mxid)
    except MatrixError as exc:
        if exc.status == 404 or exc.errcode == "M_NOT_FOUND":
            raise LookupRefused("not_found", f"The homeserver knows no account {mxid}.", status=404) from exc
        raise LookupRefused("unreachable", f"The homeserver could not be asked ({exc.errcode or exc.status or 'no answer'}).",
                            status=502) from exc
    name = profile.get("displayname") if isinstance(profile, dict) else None
    return Account(CHANNEL_MATRIX, mxid, mxid, name if isinstance(name, str) and name.strip() else mxid)
