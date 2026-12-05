"""What a human post in a connected thread carries, asked of this host's daemon (#754 slice 3).

The connectors call :func:`poster` for each human post. Before the first grant,
on a host with no platform, or for a run launched from a shell (no platform
session), the answer is ``None`` and the post is relayed as it always was. Once grants decide, the post carries the person's stamp, a
post from someone with no grant here is dropped unless the connection is open,
and only a person holding ``operator`` answers an operator-only question.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Optional

from . import person_scopes
from .comms import META_OPERATOR_ONLY, META_PERSON, META_PERSON_AUTHORITY, META_QUESTION_SCOPE
from .assistant_mentions import local_endpoint

__all__ = ["Access", "Holds", "PosterUnknown", "poster"]

logger = logging.getLogger(__name__)


class PosterUnknown(RuntimeError):
    """The daemon could not say: hold the post and ask again on the next poll."""


#: How long posts may wait on the daemon before the connector warns.
HOLD_WARN_SECONDS = 300.0
#: The pause after a hold, doubling from the first to the last while it lasts.
HOLD_PAUSES = (1.0, 30.0)


class Holds:
    """When a connector's posts have been held: logged at INFO, then once at
    WARNING when a hold outlasts :data:`HOLD_WARN_SECONDS`. :meth:`pause` is
    how long to wait before asking again, and :meth:`due` whether that has passed."""

    def __init__(self, name: str, clock=time.monotonic):
        self._name, self._clock = name, clock
        self._since: Optional[float] = None
        self._warned = False
        self._count = 0
        self._next: Optional[float] = None

    def pause(self) -> float:
        first, last = HOLD_PAUSES
        if not self._count:
            return 0.0
        # Capped before the power: a hold that lasts hours must not overflow.
        return min(last, first * 2 ** min(self._count - 1, 16))

    def due(self) -> bool:
        return self._next is None or self._clock() >= self._next

    def held(self, exc: Exception) -> None:
        now = self._clock()
        self._count += 1
        self._next = now + self.pause()
        if self._since is None:
            self._since = now
        if not self._warned and now - self._since >= HOLD_WARN_SECONDS:
            self._warned = True
            logger.warning("%s_inbound_held_long seconds=%d reason=%s", self._name, now - self._since, exc)
        else:
            logger.info("%s_inbound_held reason=%s", self._name, exc)

    def clear(self) -> None:
        self._since, self._warned, self._count, self._next = None, False, 0, None


@dataclass(frozen=True)
class Access:
    person: Optional[str]
    scopes: tuple
    open: bool

    @property
    def relayed(self) -> bool:
        """Whether the post reaches the run: a person with a scope here, or an open connection."""
        return bool(self.scopes) or self.open

    @property
    def stamp(self) -> str:
        return person_scopes.stamp(self.scopes)

    @property
    def answers_operator_only(self) -> bool:
        return person_scopes.SCOPE_OPERATOR in self.scopes

    def may_answer(self, question: dict) -> bool:
        """Whether this post may be bound as the answer to *question*."""
        needed = needed_scope(question)
        return needed is not None and needed in self.scopes

    def meta(self) -> dict:
        """The bus ``meta`` a relayed post carries: the stamp, under the person or ``unverified``."""
        return {META_PERSON: self.person or "unverified", META_PERSON_AUTHORITY: self.stamp}


def needed_scope(question: dict) -> Optional[str]:
    """The person scope a reply needs to answer *question*: ``operator`` for an
    operator-only one; for one asked with a kind, the scope that carries that
    kind, as Ratchet's answer would need; ``answer`` for any other."""
    meta = question.get("meta") if isinstance(question, dict) else None
    meta = meta if isinstance(meta, dict) else {}
    if meta.get(META_OPERATOR_ONLY) is True:
        return person_scopes.SCOPE_OPERATOR
    asked = meta.get(META_QUESTION_SCOPE)
    if isinstance(asked, str) and asked:
        return person_scopes.carrying(asked)
    return person_scopes.SCOPE_ANSWER


def _endpoint():
    """This host's daemon, once grants decide: a missing, empty or unreadable
    secret holds the post rather than relaying it unstamped."""
    try:
        endpoint = local_endpoint()
    except Exception as exc:  # noqa: BLE001
        raise PosterUnknown(f"the platform's config or secret cannot be read: {exc}") from exc
    if endpoint is None:
        raise PosterUnknown("grants decide here, but the platform's secret file is missing or empty")
    return endpoint


def _grants_active() -> bool:
    """Whether grants decide, from the platform's own state and first: with no
    projects database, or before the first grant, no daemon is needed and none
    is asked (spec section 7)."""
    # deferred: import cost — lmer_platform.projects pulls in the platform store, ~290 ms on a cold import here
    from lmer_platform import projects

    try:
        return projects.grants_active_on_disk()
    except Exception as exc:  # noqa: BLE001
        raise PosterUnknown(f"whether grants are active cannot be read: {exc}") from exc


def poster(transport: str, sender: str, conversation: str, root: str, session: Optional[str]) -> Optional[Access]:
    """The post's access, or ``None`` when grants do not decide on this host or
    for this run."""
    # deferred: import cost — lmer_platform.client pulls in requests, ~150 ms on a cold import here
    from lmer_platform.client import Call, PlatformError, request

    if not session:
        # A shell-launched run: grants do not apply to it, by the operator's decision (#754).
        return None
    if not _grants_active():
        return None
    endpoint = _endpoint()
    call = Call("POST", "/api/access/poster", body={
        "transport": transport, "sender": sender, "conversation": conversation, "root": root, "session": session,
    })
    try:
        response = request(endpoint, call, timeout=10.0)
    except PlatformError as exc:
        raise PosterUnknown(f"the platform daemon did not answer: {exc}") from exc
    if response.status_code == 404:
        return None  # a daemon from before grants
    if response.status_code != 200:
        raise PosterUnknown(f"the platform daemon answered HTTP {response.status_code}")
    try:
        reply = response.json()
    except ValueError as exc:
        raise PosterUnknown("the platform daemon's answer is not JSON") from exc
    if not isinstance(reply, dict):
        raise PosterUnknown("the platform daemon's answer is not an object")
    if not reply.get("active"):
        return None
    # A scope this connector does not know yet (a newer daemon) gives nothing here.
    known = [name for name in reply.get("scopes") or () if name in person_scopes.SCOPES]
    return Access(reply.get("person"), person_scopes.canonical(known), bool(reply.get("open")))
