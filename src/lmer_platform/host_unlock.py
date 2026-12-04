"""Unlocking the ``host`` scope (#754 slice 4, spec section 9).

A person who holds ``host`` unlocks it by sending the bot a top-level direct
message whose whole text is their current six-digit code, and locks it with
one whose whole text is ``lock``. The daemon checks such a message before
admission: it is never admitted as a request, and the ingress store forgets its
raw event as it forgets every handled one. Anyone else's code-shaped DM goes
through ordinary DM handling.

An unlock lives in memory only, so a daemon restart ends it. It also ends after
:data:`IDLE_SECONDS` with no admitted request from the person, after
:data:`MAX_SECONDS` in all, or on ``lock``. :data:`WRONG_LIMIT` wrong codes
within :data:`WRONG_WINDOW_SECONDS` stop that person's codes being checked
until the operator clears the stop (spec section 9, amended 2026-11-27). The
stop and the count are read from the ``host_audit`` table, so a restart keeps
both. Unlock, lock, lapse, wrong codes, stops and clears are recorded there
(each row before the change it records), announced on the platform's event
log, and sent to the person as a direct message on their other transport when
they have ids there.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from typing import Callable, Optional

from lmer_cli import dm_parents, thread_access
from lmer_cli.threads import ThreadError
from matrix_chat.connector import resolve_thread_root

from . import config, grants, people, projects, store, totp

__all__ = ["IDLE_SECONDS", "MAX_SECONDS", "Unlocks", "UNLOCKS", "audit", "audit_rows", "clear_stop", "forget",
           "intercept", "stopped", "stopped_people", "sweep"]

logger = logging.getLogger(__name__)

IDLE_SECONDS = 30 * 60
MAX_SECONDS = 12 * 60 * 60
#: Wrong codes that stop a person's codes being checked until the operator clears
#: it, and the window they count in.
WRONG_LIMIT = 5
WRONG_WINDOW_SECONDS = 15 * 60
#: How many rows the People and access card shows; wrong codes have their own,
#: smaller share, so a run of them cannot push an unlock out of view.
AUDIT_LIMIT = 200
AUDIT_REFUSAL_LIMIT = 50
SCOPE_HOST = "host"

_WORD = re.compile(r"[0-9]{%d}|lock" % totp.DIGITS, re.IGNORECASE)
_REFUSALS = ("unlock_refused", "unlock_blocked", "unlock_reused")
_STOP, _CLEARED, _RESET = "stopped", "stop_cleared", "codes_reset"
#: The rows that end a stop and restart the count: the operator's clear, and a
#: removal from the people list (so a re-added key starts clean). An unlock does not.
_RESETS = (_CLEARED, _RESET)
#: Wall clock, for the audit's times: the wrong-code window and the stop outlive a restart.
_wall = time.time
#: One code check at a time, across transports: a Slack and a Matrix code checked
#: at the same moment must not both pass the stop or both slip under the limit.
_CHECKING = threading.Lock()

_SAID = {
    "unlocked": ("unlocked host", "host was unlocked for you from {via}. Send `lock` to the bot to end it."),
    "locked": ("locked host", "host is locked for you again."),
    "lapsed": ("host unlock lapsed", "host is locked for you again: the unlock lapsed."),
    "unlock_refused": ("a wrong host code", "A wrong host code was sent from your {via} account."),
    _STOP: ("host codes stopped after too many wrong ones: the operator clears it in People and access",
            f"{WRONG_LIMIT} wrong host codes were sent from your {{via}} account, so your host codes are no "
            "longer checked. Ask the operator to clear the stop in People and access."),
    _CLEARED: ("the operator cleared the host code stop", "The operator cleared the stop: your host codes are "
               "checked again."),
    _RESET: ("removed from the people list: wrong codes and any stop cleared", ""),
    "unlock_unchecked": ("a host code could not be checked",
                         "Your host code could not be checked, so host is still locked. Send the next code in a "
                         "minute."),
    "unlock_unrecorded": ("a right host code could not be recorded",
                          "Your host code was right, but the unlock could not be recorded, so host is still "
                          "locked. Send the next code in a minute."),
    "ended_removed": ("host unlock ended: removed from the people list", "host is locked for you."),
    "ended_code_removed": ("host unlock ended: one-time code removed", "host is locked for you: your code was removed."),
    "ended_code_replaced": ("host unlock ended: one-time code replaced",
                            "host is locked for you: your code was replaced."),
    "ended_no_host": ("host unlock ended: host no longer granted", "host is locked for you: it is no longer granted."),
}


class Unlocks:
    """Who has ``host`` unlocked, since when, and when they were last active."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        # Durations only, so a wall clock stepping back or forward changes none of them.
        self._clock = clock
        self._lock = threading.Lock()
        self._open: dict = {}

    def _lapsed(self, entry: dict, now: float) -> bool:
        return now - entry["last"] >= IDLE_SECONDS or now - entry["since"] >= MAX_SECONDS

    def unlock(self, person: str, via: str) -> None:
        now = self._clock()
        with self._lock:
            self._open[person] = {"since": now, "last": now, "via": via}

    def peek(self, person: Optional[str]) -> Optional[tuple]:
        """*person*'s unlock without ending it: ``("open" | "lapsed", via)``, or ``None``."""
        now = self._clock()
        with self._lock:
            entry = self._open.get(person)
        if entry is None:
            return None
        return ("lapsed" if self._lapsed(entry, now) else "open"), entry["via"]

    def lock(self, person: str) -> None:
        with self._lock:
            self._open.pop(person, None)

    def unlocked(self, person: Optional[str]) -> bool:
        """Whether *person* has ``host`` unlocked now. A lapsed unlock stays
        listed until :func:`sweep` records it."""
        if not person:
            return False
        with self._lock:
            entry = self._open.get(person)
            return entry is not None and not self._lapsed(entry, self._clock())

    def touch(self, person: Optional[str]) -> None:
        """An admitted request from *person*: an unlock still open stays open longer."""
        now = self._clock()
        with self._lock:
            entry = self._open.get(person)
            if entry is not None and not self._lapsed(entry, now):
                entry["last"] = now

    def lapsed(self) -> list:
        """``(person, via)`` of each lapsed unlock, still listed."""
        now = self._clock()
        with self._lock:
            return [(person, entry["via"]) for person, entry in self._open.items() if self._lapsed(entry, now)]

    def forget_lapsed(self, person: str) -> None:
        """Take *person*'s unlock off once its lapse is recorded, if it is still the lapsed one."""
        now = self._clock()
        with self._lock:
            entry = self._open.get(person)
            if entry is not None and self._lapsed(entry, now):
                self._open.pop(person, None)


#: This daemon's unlocks.
UNLOCKS = Unlocks()


def audit(person: str, event: str, *, via: str = "", request_id: Optional[str] = None,
          method: Optional[str] = None, path: Optional[str] = None, status: Optional[int] = None) -> None:
    """One ``host_audit`` row: no bodies, ever."""
    with projects.database() as db:
        db.execute("INSERT INTO host_audit (at, person, event, via, request_id, method, path, status) "
                   "VALUES (?,?,?,?,?,?,?,?)",
                   (_iso(_wall()), person, event, via, request_id, method, path, status))


def _iso(seconds: float) -> str:
    return time.strftime(store.TS_FORMAT, time.gmtime(seconds))


def _stop_via(person: str) -> Optional[str]:
    """The transport *person*'s codes were stopped from, or ``None`` when they are not stopped."""
    with projects.reader() as db:
        row = db.execute("SELECT event, via FROM host_audit WHERE person=? AND event IN (?,?,?) "
                         "ORDER BY id DESC LIMIT 1", (person, _STOP, *_RESETS)).fetchone()
    return row["via"] if row is not None and row["event"] == _STOP else None


def stopped(person: Optional[str]) -> bool:
    """Whether *person*'s codes are stopped until the operator clears it."""
    return bool(person) and _stop_via(person) is not None


def stopped_people() -> list:
    """Everyone whose codes are stopped, by key."""
    latest: dict = {}
    with projects.reader() as db:
        for row in db.execute("SELECT person, event FROM host_audit WHERE event IN (?,?,?) ORDER BY id",
                              (_STOP, *_RESETS)):
            latest[row["person"]] = row["event"]
    return sorted(person for person, event in latest.items() if event == _STOP)


def _wrong_codes(person: str) -> int:
    """*person*'s wrong codes in the window, since their last cleared stop or
    removal. An unlock between them does not restart the count (spec section 9)."""
    with projects.reader() as db:
        return db.execute(
            "SELECT COUNT(*) FROM host_audit WHERE person=? AND event='unlock_refused' AND at > ? AND id > "
            "COALESCE((SELECT MAX(id) FROM host_audit WHERE person=? AND event IN (?,?)), 0)",
            (person, _iso(_wall() - WRONG_WINDOW_SECONDS), person, *_RESETS)).fetchone()[0]


def clear_stop(person: str) -> bool:
    """The operator clears *person*'s stop: the row, then the announcement.
    Whether there was one; the wrong-code count starts again from here."""
    with _CHECKING:
        via = _stop_via(person)
        if via is None:
            return False
        audit(person, _CLEARED, via=via)
    _announce(person, _CLEARED, via)
    return True


def _reset_codes(person: str) -> None:
    """A person removed from the people list: their stop and count go with them,
    so a key added again starts clean. A row only when there was something to clear."""
    with _CHECKING:
        if not stopped(person) and not _wrong_codes(person):
            return
        audit(person, _RESET, via="removed")
    _announce(person, _RESET, "")


def audit_rows(limit: int = AUDIT_LIMIT, refusals: int = AUDIT_REFUSAL_LIMIT) -> list:
    """The newest rows first: up to *limit* of everything but wrong codes, and up
    to *refusals* wrong-code rows, so no run of them hides an unlock."""
    marks = ",".join("?" * len(_REFUSALS))
    with projects.reader() as db:
        kept = db.execute(f"SELECT * FROM host_audit WHERE event NOT IN ({marks}) ORDER BY id DESC LIMIT ?",
                          (*_REFUSALS, limit)).fetchall()
        refused = db.execute(f"SELECT * FROM host_audit WHERE event IN ({marks}) ORDER BY id DESC LIMIT ?",
                             (*_REFUSALS, refusals)).fetchall()
    return sorted((dict(row) for row in (*kept, *refused)), key=lambda row: row["id"], reverse=True)


def _announce(person: str, event: str, via: str) -> None:
    """The platform's event log, and a DM on the person's other transport."""
    note, dm = _SAID[event]
    try:
        store.append_event(f"host_{event}", note=f"{person}: {note}" + (f" (from {via})" if via else ""),
                           data={"person": person, "via": via})
        record = people.Registry.for_access(config.load()).person(person)
        other = {"slack": "matrix", "matrix": "slack"}.get(via)
        ids = list(getattr(record, other, ()) or ()) if record is not None and other else []
        if ids and dm:
            thread_access.send_dm(ids[0], dm.format(via=via), env=os.environ)
    except Exception as exc:  # noqa: BLE001
        # The audit row is written; a DM the allow lists refuse is not a failure here.
        logger.warning("host_unlock_announce_failed person=%s event=%s error=%s", person, event, type(exc).__name__)


def sweep(unlocks: Optional[Unlocks] = None) -> list:
    """Record, announce and end every lapsed unlock; returns who lapsed. A lapse
    whose row cannot be written stays listed for the next sweep."""
    unlocks = unlocks or UNLOCKS
    ended = []
    for person, _via in unlocks.lapsed():
        # Under the code check's lock, and looked at again: a code checked
        # meanwhile may have recorded this lapse and opened a new unlock.
        with _CHECKING:
            current = unlocks.peek(person)
            if current is None or current[0] != "lapsed":
                continue
            via = current[1]
            try:
                audit(person, "lapsed", via=via)
            except Exception as exc:  # noqa: BLE001
                logger.warning("host_unlock_lapse_unrecorded person=%s error=%s", person, type(exc).__name__)
                continue
            unlocks.forget_lapsed(person)
        _announce(person, "lapsed", via)
        ended.append(person)
    return ended


def end(person: str, event: str, unlocks: Optional[Unlocks] = None) -> bool:
    """End *person*'s unlock as *event* (``locked`` or one of the ``ended_*``
    events): the row first, then memory, both under the code check's lock, then
    the announcement. Whether one was open; a lapsed one is recorded as lapsed."""
    unlocks = unlocks or UNLOCKS
    with _CHECKING:
        open_ = unlocks.peek(person)
        if open_ is None:
            return False
        state, via = open_
        event = "lapsed" if state == "lapsed" else event
        audit(person, event, via=via)
        unlocks.lock(person)
    _announce(person, event, via)
    return True


def forget(person: str, unlocks: Optional[Unlocks] = None) -> None:
    """A person removed from the registry: an open unlock ends with them, and
    their wrong codes and any stop go too."""
    end(person, "ended_removed", unlocks)
    _reset_codes(person)


def _shape(transport: str, conversation: str, event: dict, env) -> Optional[tuple]:
    """``(sender, word)`` when *event* could be an unlock or lock DM, judged
    without any I/O; the Matrix room is checked later, for a host holder only."""
    if transport == "slack":
        if event.get("bot_id") or event.get("subtype"):
            return None
        is_dm = conversation.startswith("D") or event.get("channel_type") == "im"
        if not is_dm or (event.get("thread_ts") and event.get("thread_ts") != event.get("ts")):
            return None
        sender, text = event.get("user"), event.get("text")
    else:
        if event.get("type") != "m.room.message":
            return None
        content = event.get("content") if isinstance(event.get("content"), dict) else {}
        if content.get("m.relates_to") or resolve_thread_root(event) != event.get("event_id"):
            return None
        sender, text = event.get("sender"), content.get("body")
        if sender == thread_access.matrix_account(env).user_id:
            return None
    if not isinstance(sender, str) or not sender or not isinstance(text, str) or not _WORD.fullmatch(text.strip()):
        return None
    return sender, text.strip()


def _matrix_direct(conversation: str, env, client) -> bool:
    try:
        if dm_parents.known_conversation("matrix", conversation):
            return True
    except (OSError, ValueError) as exc:
        raise ThreadError("could not read the assistant DM registry", status=503) from exc
    reader = client or thread_access._matrix_client(thread_access.matrix_account(env))
    return bool(reader.is_direct_room(conversation))


def intercept(transport: str, conversation: str, event: dict, env, client=None,
              unlocks: Optional[Unlocks] = None) -> Optional[dict]:
    """The result for an unlock or lock DM from a ``host`` holder, or ``None``
    for anything else, which goes on to ordinary handling."""
    unlocks = unlocks or UNLOCKS
    found = _shape(transport, conversation, event, env)
    if found is None:
        return None
    sender, word = found
    person = people.Registry.for_access(config.load()).person_for_sender(transport, sender)
    is_lock = word.lower() == "lock"
    # `lock` still ends an unlock its holder no longer has host for.
    if person is None or not (grants.holds(person, SCOPE_HOST) or (is_lock and unlocks.peek(person))):
        return None
    if transport == "matrix" and not _matrix_direct(conversation, env, client):
        return None
    if is_lock:
        end(person, "locked", unlocks)
        return {"status": "host_locked"}
    said = []
    try:
        with _CHECKING:
            return _check(person, word, transport, unlocks, said)
    finally:
        # Outside the lock: a slow DM must not hold up the other transport's codes.
        for event, via in said:
            _announce(person, event, via)


def _audit_quietly(person: str, event: str, via: str) -> None:
    """A row for an outcome that is final either way: a failed write is logged, not raised."""
    try:
        audit(person, event, via=via)
    except Exception as exc:  # noqa: BLE001
        logger.warning("host_unlock_row_unwritten person=%s event=%s error=%s", person, event, type(exc).__name__)


def _check(person: str, word: str, transport: str, unlocks: Unlocks, said: list) -> dict:
    """The code check, under :data:`_CHECKING`; what to announce goes into *said*.

    Every outcome is final: a failure before the code's step is checked is
    reported as unchecked rather than raised, because a replay outside the
    code's time step would count a right code as a wrong one."""
    try:
        if stopped(person):
            _audit_quietly(person, "unlock_blocked", transport)
            return {"status": "host_blocked"}
        if _wrong_codes(person) >= WRONG_LIMIT:
            # The limit was reached but its stop row was never written: write it now.
            audit(person, _STOP, via=transport)
            said.append((_STOP, transport))
            _audit_quietly(person, "unlock_blocked", transport)
            return {"status": "host_blocked"}
        checked = totp.check(person, word)
    except Exception as exc:  # noqa: BLE001
        logger.warning("host_unlock_unchecked person=%s error=%s", person, type(exc).__name__)
        said.append(("unlock_unchecked", transport))
        return {"status": "host_unchecked"}
    if checked == totp.USED:
        # A resend of a code already accepted, not a guess: no count, no alarm.
        _audit_quietly(person, "unlock_reused", transport)
        return {"status": "host_used"}
    if checked != totp.OK:
        # The row is the count, so a replay after a failed write counts the code once.
        audit(person, "unlock_refused", via=transport)
        said.append(("unlock_refused", transport))
        if _wrong_codes(person) >= WRONG_LIMIT:
            audit(person, _STOP, via=transport)
            said.append((_STOP, transport))
        return {"status": "host_refused"}
    # The code's step is used now, so this outcome is final: a replay must not
    # meet the used code and count it as a wrong one.
    try:
        if not grants.holds(person, SCOPE_HOST) or not totp.enrolled(person):
            # host or the code went while this one was checked: nothing opens.
            logger.info("host_unlock_withdrawn person=%s", person)
            return {"status": "host_withdrawn"}
        earlier = unlocks.peek(person)
        if earlier is not None and earlier[0] == "lapsed":
            # Lapsed before a sweep saw it: recorded before the new unlock, once.
            audit(person, "lapsed", via=earlier[1])
            unlocks.forget_lapsed(person)
            said.append(("lapsed", earlier[1]))
        audit(person, "unlocked", via=transport)
    except Exception as exc:  # noqa: BLE001
        logger.warning("host_unlock_unrecorded person=%s error=%s", person, type(exc).__name__)
        said.append(("unlock_unrecorded", transport))
        return {"status": "host_unrecorded"}
    unlocks.unlock(person, transport)
    said.append(("unlocked", transport))
    return {"status": "host_unlocked"}
