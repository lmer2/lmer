"""Run-centric inventory: what is running, and what needs a human (spec §5.4).

The entity is the run, not the session
--------------------------------------
A run blocked on a question has *exited* — the run-state contract is record the
question, ``work commit``, then stop, with the answer arriving via a fresh seeded
session. So an inventory of live containers would omit precisely the rows that
need attention (spec D15). This module therefore keys on runs and treats sessions
as incarnations: a run has zero or one live session, and many over its life.

Attention is a second axis
--------------------------
Liveness and needing-you are independent (spec D23). A run can be alive *and*
waiting on you, or stopped and waiting on you, or stopped and wanting nothing.
Each run therefore carries an attention record separate from its state, and the
UI sorts on it.

Two judgement calls worth reading before changing anything here
--------------------------------------------------------------
**"crashed" requires evidence, not just absence.** The mirror holds every run the
work repo has ever seen, and plenty of long-finished ones sit at
``status: in-progress`` because they ended without being marked complete. Calling
all of those crashed would make the attention list useless. A crash is claimed
only when a *stale registry entry* exists — a session whose PID is gone. Clean
exits remove their entry, so a leftover entry with a dead PID is real evidence
that something died. Everything else with no live session is ``dormant``.

This is why the inventory must run **before** :func:`registry.prune_dead`: the
stale entry *is* the crash signal, and pruning it is how an operator
acknowledges the crash and clears it from the list.

One dead entry is **not** that evidence: a session the operator asked to wind
down leaves a ``lifecycle`` record and then ends exactly as asked, with no reaper
to clear it (#324). Two facts decide it — :func:`_was_wound_down` for what was
asked, :func:`_observed_bad_exit` for what a watcher saw — because the request
alone carries no exit code and nothing that clears it. Wound down and then dead
under a watcher is still a crash; wound down with nothing else recorded reads
``dormant``. See docs/PLATFORM-QUICKSTART.md, "Wound down, not crashed".

**Sessions can exist before their run dir does.** A freshly spawned session does
not appear in the mirror until it runs its first ``work commit`` — seconds or
minutes later. Iterating run dirs alone would make a just-spawned session
invisible, which breaks the most common question the UI answers ("I started that,
where is it?"). So live sessions with no matching run dir become rows of their
own, built from the session entry.

Which row is the platform itself
--------------------------------
One row in a fleet view is the orchestrator's own session
(:mod:`lmer_platform.assistant`), and an operator reading a list of runs has to be
able to tell it from the runs it orchestrates — the operator asked: "i think the
orchestrator run needs to be clearly marked that it is that, both in the list and
the detail of the run". :attr:`RunView.orchestrator` is that fact, and it is read
from the registry ``kind`` and from nothing else: the taskdef and the target are
arguments an operator can pass to an ordinary worker, so a row that inferred the
role from either would badge a hand-started ``orchestrate`` run as the platform
itself.

It crosses as a field of the *row*, for the reason the title does (T57): the session
block is a narrow projection of a registry entry, and the raw ``kind`` is not
something a client should have to interpret.

The one field here that is *not* the run's
------------------------------------------
``title`` comes from :mod:`lmer_platform.meta` — this orchestrator's own note
about a run, which is deliberately not stored on the run and not on the tracked
index (that module carries the whole argument). It is joined onto the row here
because the alternative is the browser asking for one run's metadata per row,
which on the landing screen is a request per tracked run for a label.

Joined, never moved: the storage stays where T52 put it. Writing a title through
``runs.track`` would refresh ``last_seen``, and ``last_seen`` is what orders the
fleet — renaming a finished run would shove it to the top as if it had just done
something — while a lost update in ``runs.json`` costs a whole *run* rather than
a title.

The one field here that is not on disk at all
---------------------------------------------
``session.activity`` — how long a live session's harness has been quiet — is read
from the session's own control plane while the row is being built
(:func:`lmer_platform.session_io.session_activity`), because it exists nowhere
else. Run state moves when a session **ends** (spec D24, and :func:`_derive`
depends on it), so a run that finished its work and is sitting at its prompt is
indistinguishable here from one that is still working: same ``running`` state,
same everything, and the only way an operator could tell used to be to open the
terminal and read the scrollback. The supervisor inside the container is the one
process that knows, so the row asks it.

What bounds the cost, since this is a network read on the fleet's read path:

- **live sessions only, and only ones with a control plane on their entry.** A
  dormant run, a crashed one and a session spawned without ``--fastapi`` are
  skipped without a syscall. What is left is bounded by
  ``max_concurrent_sessions`` (default 8) plus the orchestrator's own session —
  nine loopback GETs on a build that already reads a ``state.yaml``, a ledger, an
  events file and an ask channel per row;
- **a one-second budget** each (:data:`lmer_platform.session_io
  .ACTIVITY_TIMEOUT_SECONDS`), rather than the five a write gets, so a couple of
  wedged containers cannot hold the whole view past the interval that asked for it;
- **every failure is ``None``**, which renders as nothing. A fleet view must not
  fail because one container did not answer, and must not fabricate an idle of
  zero for a session whose image is too old to have the fact.

It is *not* cached, and that is the same call :mod:`lmer_platform.reattach` makes
about which log is canonical: the answer is a fact about right now, a stale one
is worse than none, and the read is already gated on the handful of sessions that
can answer it. Callers that hold the mapping already — or want no reads at all —
pass ``activity=`` (see :func:`build_inventory`).

Idleness is an attention reason, but silence alone never raises it (#243)
------------------------------------------------------------------------
Every member of :data:`ATTENTION_REASONS` becomes a digest class automatically
(T69), so ``stalled`` waited until its thresholds had an owner; they are
configuration now (:data:`lmer_platform.config.DEFAULT_STALL_IDLE_SECONDS`).

Silence is the gate and not the evidence, because it is ambiguous: measured from
inside a live session, a session waiting on a background command is exactly as
quiet as one the provider refused, while a session doing work repaints and is
never quiet at all. So :func:`_stalled` needs the newest transcript turn as well
as the clock — see :data:`STALL_PATHS`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Optional

from lmer_cli import harness_activity
from work_repo import run_state

from . import assistant, meta, transcripts
from .config import DEFAULT_STALL_BACKSTOP_SECONDS, DEFAULT_STALL_IDLE_SECONDS
from .lifecycle import VERB_WIND_DOWN
from .mr_activity import REVIEW_NOTE_EVENT, REVIEW_POSTED_EVENT
from .reattach import OUTPUT_CONTROL_PLANE, OUTPUT_SESSION_LOG, detached_record
from .registry import is_live
from .runs import UID_RE, RunIndexError, key_parts, run_key, run_key_of_entry
from .session_io import session_activity
from .workrepo import RunDirRef

logger = logging.getLogger("lmer_platform.inventory")

__all__ = [
    "RUN_STATES", "ATTENTION_REASONS", "ATTENTION_PRIORITY", "NOT_WAITING_REASONS",
    "SESSION_FIELDS", "row_waits_on_operator",
    "RunView", "Inventory", "build_inventory",
    "STALL_PATHS", "INPUT_ROLES", "QUIET_BY_DESIGN_TASKDEFS", "StallPolicy",
]

#: Run states (spec §5.4). ``held`` and ``feedback`` arrive with the lifecycle
#: verbs in M3; they are listed here so the vocabulary is defined in one place.
#:
#: ``detached`` is neither ``running`` nor ``crashed`` and is the third thing on
#: purpose (T36): the session's process is alive, but the daemon restart that
#: destroyed its host PTY also destroyed the platform's only way of seeing it,
#: and its control plane did not answer either. Calling that ``running`` asserts
#: liveness nobody verified; calling it ``crashed`` asserts a death that did not
#: happen. See :mod:`lmer_platform.reattach`.
RUN_STATES = (
    "running",
    "stuck_teardown",
    "detached",
    "held",
    "feedback",
    "waiting_on_you",
    "yielded",
    "parked",
    "failed",
    "crashed",
    "dormant",
    "complete",
    "unknown",
)

#: Why a run needs a human. ``feedback``, ``cap_reached`` and ``slot_contention``
#: are raised by machinery that lands in later slices.
#:
#: ``question`` and ``live_question`` are two different situations and not two
#: names for one: ``question`` is a run that recorded a question stop and
#: **exited**, so answering it respawns the run (:mod:`lmer_platform.answer`),
#: while ``live_question`` is a session that is **running** and blocked in a poll
#: on its ask channel, so answering it is a file the container is already
#: watching (:mod:`lmer_platform.ask`). Merging them would put an operator one
#: tap from starting a container when they meant to reply to a waiting session.
#:
#: ``stalled``: the session is *up* but its agent stopped producing anything and
#: its run recorded no stop (#243). See :func:`_stalled`.
ATTENTION_REASONS = (
    "question",
    "live_question",
    "feedback",
    "yield",
    "critical_error",
    "crashed",
    "unreadable",
    "cap_reached",
    "slot_contention",
    "stalled",
    "stuck_teardown",
)

#: Sort order for the attention list: a direct question outranks a crash, because
#: one is blocked on the human and the other is merely broken. A *live* question
#: comes first of all — the session is up, holding a slot, and doing nothing
#: until it is answered.
#: ``stalled`` outranks the failure reasons below it for the reason
#: ``live_question`` comes first: it is alive and holding a concurrency slot,
#: while a failed or crashed run has released everything.
ATTENTION_PRIORITY = {
    "live_question": 0,
    "question": 1,
    "feedback": 2,
    "yield": 3,
    "cap_reached": 4,
    "stalled": 5,
    "stuck_teardown": 5,
    "critical_error": 6,
    "crashed": 7,
    "slot_contention": 8,
    "unreadable": 9,
}

#: Attention reasons that describe the run rather than wait on the operator
#: (#755). They stay on the attention list, so the assistant keeps its digest
#: and the row keeps its label, but they leave the tab title, every "need you"
#: count and the Matrix room. An exception list, so a reason added later starts
#: out as waiting. A stall at a harness prompt still waits: see
#: :attr:`Attention.harness_prompt`.
NOT_WAITING_REASONS = ("stalled", "stuck_teardown")

_TERMINAL_STATUSES = ("complete", "archived")

#: Fields of a session's registry entry that cross into the fleet payload.
#:
#: An allowlist, because the alternative defaults to sharing: the row used to
#: carry the entry as read, so every key any part of the platform has ever
#: written onto one — the container id, the Slack thread, the host-side
#: transcript and log layout, ``control.token_ref`` — reached a client because
#: nothing stopped it, and the next key added to an entry would have too. None of
#: that has a reader in the browser. The precedent is
#: :class:`lmer_platform.transcripts.Source`, which keeps its ``path`` out of
#: ``to_dict`` because a host filesystem layout is not the browser's business.
#:
#: ``log_path`` is the one host path that stays, and deliberately: the detail view
#: prints it so an operator can go read the PTY log on the box when the browser is
#: not enough. Everything else here answers a question the UI actually asks — see
#: the tests, which pin each field to the code that reads it, so widening this is
#: a deliberate act rather than the side effect of writing a new key onto an entry.
#:
#: ``container_name`` is what an operator types into ``podman ps`` or
#: ``lmer follow`` (#444). The container id stays host-side: nothing in the
#: browser reads it.
#:
#: ``exited`` and ``lifecycle`` only mean something together: a row showing
#: ``wind_down`` beside state ``crashed`` needs the record that decided between
#: them, so the deciding evidence travels with the verdict.
#:
#: ``activity`` is the one member that is not on the registry entry as written: it
#: is folded onto a copy of it while the row is built (see the module docstring on
#: why it can only come from the container, and what bounds the read). It crosses
#: *inside* the block rather than as a row field — unlike the title and the
#: orchestrator mark, whose guards pin the opposite — because it is a fact about
#: the live session and nothing else: it is unknowable for a run with no session,
#: it dies with the entry, and a row-level ``idle`` would invite a client to read
#: it on a dormant run and get a null it could not explain.
SESSION_FIELDS = (
    "id", "pid", "started_at", "log_path", "lifecycle", "exited", "activity",
    "container_name",
)

#: Taskdefs whose sessions are quiet *by design*, so silence means nothing about
#: them. A denylist rather than an allowlist of "real" taskdefs: taskdefs are
#: user-extensible, and an allowlist would silently never watch a new one.
QUIET_BY_DESIGN_TASKDEFS = ("chat",)


#: How a stall was recognised, named in the note because the three do not carry
#: equal confidence:
#:
#: ``unanswered``
#:     the newest turn is input nothing answered.
#: ``api_error``
#:     the harness marked the newest turn as the provider refusing
#:     (``Message.api_refusal``). Its report, never a reading of the turn's text,
#:     so prose about an outage stays an ordinary turn.
#: ``backstop``
#:     silence alone. It covers what the two above cannot see — a harness with no
#:     readable transcript (codex, pi), or one that stops marking refusals — both
#:     of which make them go quiet rather than wrong. The cost is eventually
#:     flagging a long-running background command.
STALL_PATHS = ("unanswered", "api_error", "backstop")


#: Roles meaning *something was said to the session*. Named rather than written
#: as "not the assistant", which swept in the ``system`` role of a local-command
#: record — so typing ``/usage`` into a healthy run manufactured a halt.
INPUT_ROLES = ("user", transcripts.MONITOR_ROLE, transcripts.PLATFORM_ROLE)

#: SIGKILL, as a shell-style exit status (passed through from the container) and
#: as the launcher's own ``process.wait()`` reports it. The OOM killer is its
#: usual sender.
_KILLED_EXIT_CODE = 137
_SIGKILL = 9


@dataclass(frozen=True)
class Attention:
    """Why a run needs a human, and what to do about it."""

    reason: str
    note: Optional[str] = None
    url: Optional[str] = None
    since: Optional[str] = None
    #: ``approval`` or ``input`` when a stall's backstop found the harness
    #: reporting a prompt: the session is silent because it waits on the
    #: operator, so it counts as waiting although its reason is ``stalled``.
    harness_prompt: Optional[str] = None

    @property
    def priority(self) -> int:
        return ATTENTION_PRIORITY.get(self.reason, 99)

    @property
    def waits_on_operator(self) -> bool:
        return self.reason not in NOT_WAITING_REASONS or self.harness_prompt is not None

    def to_dict(self) -> dict:
        return {
            "reason": self.reason,
            "note": self.note,
            "url": self.url,
            "since": self.since,
            "priority": self.priority,
            "waits_on_operator": self.waits_on_operator,
        }


def row_waits_on_operator(row: Mapping) -> bool:
    """:attr:`Attention.waits_on_operator`, read back off a fleet-payload row.

    A row from a daemon older than #755 carries no flag and counts as waiting.
    """
    attention = row.get("attention") if isinstance(row, Mapping) else None
    if not isinstance(attention, Mapping) or not attention.get("reason"):
        return False
    return attention.get("waits_on_operator") is not False


@dataclass
class RunView:
    """One row of the inventory."""

    host: str
    project: str
    slug: str
    state: str
    name: Optional[str] = None
    #: The schema-2 execution uid this row is keyed by, or ``None`` for a row
    #: keyed by its slug (spec §6.1). Taken from whatever named the run — the
    #: tracked entry that resolved the record, or the session's registry ``run``
    #: block — and never from the record's directory name: a slug-keyed entry
    #: whose group happens to hold a schema-2 record is still slug-keyed until a
    #: transition moves it, and a row that read the directory would silently
    #: re-key it here. ``slug`` stays the group label beside it.
    uid: Optional[str] = None
    #: What this orchestrator says the run is about, one line, or ``None``
    #: (:mod:`lmer_platform.meta`). Beside :attr:`label` rather than replacing it:
    #: a view that shows one string shows the title and falls back to the label,
    #: and the detail header shows both — the title is what the run is *about*,
    #: the label is what it is *called*.
    title: Optional[str] = None
    taskdef: Optional[str] = None
    target: Optional[str] = None
    goal: Optional[str] = None
    phase: Optional[str] = None
    status: Optional[str] = None
    stop_reason: Optional[str] = None
    updated: Optional[str] = None
    #: Where the run's record was FOUND, work-repo-relative, or ``None`` when no
    #: directory was found for it at all — a freshly spawned run that has pushed
    #: nothing is a state, not an error, and a client renders a path only when
    #: there is one. Never composed here: the address is whatever found the
    #: directory (:attr:`lmer_platform.workrepo.RunDirRef.rel_path`), which is
    #: `{host}/{project}/runs/<dir>` in a legacy tree and the session dir
    #: `<project>/_runs/<slug>/<session-id>` in schema form (D22) — two shapes
    #: one composition here could only get wrong for one of them.
    rel_path: Optional[str] = None
    attention: Optional[Attention] = None
    session: Optional[dict] = None
    ledger: Optional[dict] = None
    events: list = field(default_factory=list)
    #: When the run last recorded ``review_posted`` in ``events.jsonl``, or
    #: ``None``. Read from the whole log rather than :attr:`events`, which keeps
    #: only the last few: the check-in digest compares the run's MR against it
    #: (:mod:`lmer_platform.mr_activity`, #401).
    review_posted_at: Optional[str] = None
    #: The GitLab note ids this run's review sessions wrote to its MR, oldest
    #: first, from its ``review_note`` events (recorded by ``gitlab-review``,
    #: :mod:`gitlab_reviewer.review_notes`). The reviewer replies after posting;
    #: a comment among these is its own, never its author's (#401 F3).
    review_note_ids: list = field(default_factory=list)
    #: Questions the run's *live* session is waiting on, oldest first, from its
    #: ask channel (:mod:`lmer_platform.ask`). Carried on the row rather than
    #: fetched per run by the client, because the fleet view is polled from a
    #: phone and a second request per waiting run is the wrong trade. Empty for
    #: every run that is not being asked something right now.
    questions: list = field(default_factory=list)
    #: The most recent session this orchestrator ran for the run, from the tracked
    #: index — which outlives the session itself. A clean exit removes the registry
    #: entry, so ``session`` goes ``None`` while the PTY log deliberately remains
    #: (spec D16); without this id a client has nothing to ask the log endpoint
    #: for, and the history a crashed run can show would vanish the moment the
    #: crash was acknowledged.
    last_session_id: Optional[str] = None
    #: What the run's *live* session last published about itself
    #: (:mod:`lmer_platform.statusline`). On the row for the reason the
    #: questions are: both the run list and the run view read this field, and a
    #: request per row is the wrong trade for a view polled from a phone.
    #: ``None`` for every dormant run and every harness that does not report.
    statusline: Optional[dict] = None

    @property
    def live(self) -> bool:
        return bool(self.session and self.session.get("live"))

    @property
    def orchestrator(self) -> bool:
        """Whether this row is the platform's own orchestrating session (T85).

        The registry ``kind`` (:data:`lmer_platform.assistant.KIND`), which the
        spawn path writes and nothing else sets — never the taskdef or the target.
        Those two are arguments, and an operator can hand ``orchestrate`` and
        ``fleet`` to a worker; a row that read them would badge that worker as the
        platform itself.

        True for a *stale* entry too, which is deliberate: the row an operator most
        needs marked is the one saying the orchestrator crashed. It goes false only
        when there is no entry left at all — after which the row is a run like any
        other, and nothing on it claims otherwise.
        """
        return (self.session or {}).get("kind") == assistant.KIND

    @property
    def detached(self) -> Optional[dict]:
        """The session's ``detached`` record, when its host PTY is gone (T36).

        Carried on the row separately from ``state`` because the two answer
        different questions and only sometimes agree. A detached session whose
        output the platform recovered over its control plane is still
        ``running`` — it is up, it is working, and it can be watched — but the
        row must still be able to say the terminal it is showing has a seam in
        it and no host-side ``lmer`` output after that point. Only when nothing
        is reaching the log at all does the state itself become ``detached``.
        """
        return detached_record(self.session)

    @property
    def label(self) -> str:
        """Best human name for the run: its recorded name, else its slug.

        Never the title, and it stays on the row next to one: a client renders
        the title where a run is named and this is what it falls back to, so
        ``label`` has to keep answering "what is this run called" whether or not
        anybody has written a note about it.
        """
        return self.name or self.slug

    @property
    def ports(self) -> list:
        """Published host ports, so the UI can link what the session is serving."""
        return list((self.session or {}).get("ports") or [])

    @property
    def _task(self) -> dict:
        """The session entry's ``task`` block, or ``{}``.

        Tolerant of a missing or wrong-shaped block for the same reason
        :func:`_load_state_tolerantly` is tolerant of a bad ``state.yaml``: an
        entry written by an older or newer daemon must cost one row's metadata,
        never the fleet view.
        """
        task = (self.session or {}).get("task")
        return task if isinstance(task, dict) else {}

    @property
    def preset(self) -> Optional[str]:
        """The startup preset the run was spawned with (``--preset``), if any.

        Source and lifetime, because both matter to a caller: this comes from the
        session's registry entry, which :mod:`lmer_platform.spawn` writes from the
        typed ``SpawnRequest`` field (T37). Nothing else records it — the run
        state schema has no field for it and the tracked index does not carry it —
        so it is known for exactly as long as the entry exists. A run whose
        session exited cleanly reports ``None``, which is why a client must render
        this only when present rather than reserving a slot for it.

        The *name* only, which is all that ever crossed into the platform: the
        preset body stays host-side because its ``env`` can hold credentials
        (:mod:`lmer_cli.presets`).
        """
        return self._task.get("preset")

    @property
    def agents(self) -> Optional[str]:
        """Preset names the session may fan work out to (``--agents``), if any.

        Same source and same lifetime as :attr:`preset`, and the same string the
        operator selected — one comma-delimited value rather than a list, because
        that is the shape ``lmer`` takes and records.
        """
        return self._task.get("agents")

    @property
    def harness(self) -> Optional[str]:
        """The agent harness the session resolved for itself.

        A named ``--harness`` is recorded at spawn. With no flag, the harness is
        resolved inside the session (``LMER_HARNESS``, then the model hint in
        ``LMER_LLM_NAME`` — :mod:`lmer_cli.harness`) and reported through the
        same late facts file as the resolved model. ``None`` remains ordinary for
        sessions running an older image that did not report it.
        """
        return self._task.get("harness")

    @property
    def model(self) -> Optional[str]:
        """The requested model, or the launcher's later report when none was named."""
        return self._task.get("model")

    @property
    def effort(self) -> Optional[str]:
        """The resolved effort override, or None when the launcher reported none."""
        return self._task.get("effort")

    @property
    def session_for_client(self) -> Optional[dict]:
        """The live session's entry, narrowed to :data:`SESSION_FIELDS`.

        ``None`` rather than ``{}`` when nothing is running: a client asks "does
        this run have a session" by testing this object, and an empty mapping is
        truthy in JavaScript — it would put a blank live-session card on every
        dormant run.

        A field the entry does not carry is present as ``None`` rather than
        omitted, so the keys a client sees do not depend on how much the daemon
        had learned by the last time it wrote the entry.

        ``exited`` is the exception: :func:`_observed_bad_exit` makes the
        *presence* of that key the fact, and a present ``null`` serialises
        identically to an absent one — so it is normalised to ``{}``, which is
        what an unreadable record means and what the caption renders.
        """
        if not self.session:
            return None
        block = {key: self.session.get(key) for key in SESSION_FIELDS}
        if "exited" in self.session and not isinstance(block["exited"], dict):
            block["exited"] = {}
        return block

    @property
    def session_id_for_history(self) -> Optional[str]:
        """The session id a client should ask for this run's terminal history.

        The live entry when there is one, else the last session the tracked index
        remembers. Both point at the same on-disk PTY log, and the log outlives the
        container — so a run whose session exited cleanly can still show what it
        did, which is the whole reason the log is kept.
        """
        live_id = (self.session or {}).get("id")
        return live_id or self.last_session_id

    def to_dict(self) -> dict:
        return {
            "host": self.host,
            "project": self.project,
            "slug": self.slug,
            # The key segment's other half: a client composes the run's key with
            # ``runKey()`` from these four, and every fold below the inventory
            # reads them through :func:`lmer_platform.runs.key_parts_lenient`.
            "uid": self.uid,
            "label": self.label,
            # This orchestrator's note about the run, not the run's own state, and
            # on the row rather than fetched per run: it is what a listing names a
            # run by, and a request per row for a label is one per tracked run on
            # the first screen the app draws.
            "title": self.title,
            "state": self.state,
            "live": self.live,
            # Which of these rows is the platform itself, on the row rather than
            # left for a client to infer from the taskdef: see the module
            # docstring. Always present and always a boolean, so a listing tests
            # one field instead of branching on whether the daemon sent it.
            "orchestrator": self.orchestrator,
            "name": self.name,
            "taskdef": self.taskdef,
            "target": self.target,
            # The run's own account of itself, read off its state.yaml, beside the
            # derived ``state`` above and never folded into it: a live session
            # outranks a non-terminal committed record there by design
            # (:func:`_derive`), so a live session's row says "running" while
            # these three can say it is paused, or say nothing yet — a terminal
            # status is the one thing that wins, and the row says "complete"
            # then. They cross so a listing can show that
            # disagreement rather than hide it — a row that renders only the
            # derived word cannot. ``None`` is ordinary for all three, which is why
            # a client renders them only when present: a run in its first seconds
            # has committed no state at all (:func:`_view_from_session`).
            "goal": self.goal,
            "phase": self.phase,
            "status": self.status,
            "stop_reason": self.stop_reason,
            "updated": self.updated,
            "rel_path": self.rel_path,
            "attention": self.attention.to_dict() if self.attention else None,
            # The entry narrowed to SESSION_FIELDS, never the entry itself: a
            # registry file is a host-side debugging artifact, and most of what is
            # in one has no reader on the other end of an HTTP response.
            "session": self.session_for_client,
            "detached": self.detached,
            "last_session_id": self.session_id_for_history,
            "ledger": self.ledger,
            "events": self.events,
            "review_posted_at": self.review_posted_at,
            "review_note_ids": self.review_note_ids,
            "ports": self.ports,
            "questions": self.questions,
            # Beside the session block rather than inside it: SESSION_FIELDS
            # narrows a *registry entry*, and this is not one (#248).
            "statusline": self.statusline,
            # How the session was launched. Flat fields, read out of the entry's
            # ``task`` block here rather than left for a client to dig out of:
            # that block does not cross at all (SESSION_FIELDS), and a UI reading
            # into it would have been coupled to the spawn record's shape and
            # would show nothing for a run whose entry is gone without saying why.
            "preset": self.preset,
            "agents": self.agents,
            "harness": self.harness,
            "model": self.model,
            "effort": self.effort,
        }


@dataclass
class Inventory:
    """The whole fleet view."""

    runs: list = field(default_factory=list)

    @property
    def attention(self) -> list:
        """Runs needing a human, most urgent first."""
        return sorted(
            (r for r in self.runs if r.attention),
            key=lambda r: (r.attention.priority, r.updated or "", r.slug),
        )

    @property
    def live(self) -> list:
        return [r for r in self.runs if r.live]

    def counts(self) -> dict:
        counts: dict[str, int] = {}
        for run in self.runs:
            counts[run.state] = counts.get(run.state, 0) + 1
        return counts

    def to_dict(self) -> dict:
        return {
            "runs": [r.to_dict() for r in self.sorted_runs()],
            "attention": [r.to_dict() for r in self.attention],
            "counts": self.counts(),
            "totals": {
                "runs": len(self.runs),
                "live": len(self.live),
                "attention": len(self.attention),
                "waiting": sum(r.attention.waits_on_operator for r in self.attention),
            },
        }

    def sorted_runs(self) -> list:
        """Attention first, then live, then most recently updated.

        "Quickly identify and get to lmer instances that require my input" is a
        sort order, not a separate screen.
        """
        def key(run: RunView):
            return (
                0 if run.attention else 1,
                run.attention.priority if run.attention else 0,
                0 if run.live else 1,
                _recency_key(run.updated),
                run.slug,
            )

        return sorted(self.runs, key=key)


def _recency_key(value: Optional[str]) -> tuple:
    """Sort key placing the most recent ISO timestamp first, unknowns last.

    Digits are extracted and negated rather than inverting the string's
    codepoints: ISO-8601 is fixed-width and zero-padded, so digit order is
    chronological order, and a negated integer sorts descending without needing a
    sentinel that has to out-rank every possible transformed timestamp.
    """
    if not value:
        return (1, 0)
    digits = "".join(c for c in value if c.isdigit())
    if not digits:
        return (1, 0)
    return (0, -int(digits))


def _titles() -> dict:
    """This orchestrator's run titles, keyed as :func:`lmer_platform.runs.run_key`.

    One read of one snapshot for the whole fleet, which is the only reason this
    can ride the read path at all: metadata lives in a single ``run_meta.json``
    (:mod:`lmer_platform.meta`), so joining it on costs the same as reading the
    tracked index and nothing per run — where a file per run dir, or the client
    asking per row, would both scale with the fleet.

    Quiet, like every other read here: an unreadable or hand-broken snapshot
    means nobody's title is known, not that the fleet view fails. ``load_all``
    already swallows and logs that; the empty mapping it returns is what makes
    every row fall back to its label.

    Only non-empty titles are kept, so "cleared" and "never described" are one
    state on the row exactly as they are on disk.
    """
    titles: dict[str, str] = {}
    for key, payload in meta.load_all().items():
        record = meta.RunMeta.from_dict(key, payload)
        if record.title:
            titles[key] = record.title
    return titles


def _title_for(
    titles: Mapping,
    host: Optional[str],
    project: Optional[str],
    slug: Optional[str],
) -> Optional[str]:
    """One run's title out of the map, or ``None``.

    Keyed through :func:`lmer_platform.runs.run_key` rather than by formatting the
    triple here, so the row and the writer cannot disagree about what identifies a
    run. A row built from a session entry that named no run has nothing to look up
    — ``run_key`` refuses it, and that refusal costs the title rather than the row.
    """
    if not titles:
        return None
    try:
        key = run_key(host, project, slug)
    except RunIndexError:
        return None
    return titles.get(key) or None


def _load_state_tolerantly(ref: RunDirRef) -> tuple[Optional[dict], Optional[str]]:
    """Read one run's state, returning ``(state, error)``.

    A corrupt or newer-schema ``state.yaml`` must not take out the whole
    inventory, so the failure becomes this run's problem alone and surfaces as an
    ``unreadable`` attention reason rather than an exception.
    """
    try:
        return run_state.load_state(ref.path), None
    except run_state.RunStateError as exc:
        logger.warning(
            "platform_run_state_unreadable run=%s error=%s", ref.rel_path, exc
        )
        return None, str(exc)
    except OSError as exc:
        logger.warning("platform_run_state_unreadable run=%s error=%s", ref.rel_path, exc)
        return None, str(exc)


def _ledger_summary(ref: RunDirRef) -> Optional[dict]:
    try:
        return run_state.summarize_ledger(run_state.load_ledger(ref.path))
    except (run_state.RunStateError, OSError):
        return None


def _all_events(ref: RunDirRef) -> list:
    try:
        return run_state.read_events(ref.path, last_n=0)
    except OSError:
        return []


def _recent_events(events: list, last_n: int) -> list:
    return events[-last_n:] if last_n > 0 else []


def _review_times(events: list) -> tuple:
    """``(review_posted_at, review_note_ids)`` from a run's whole event log.

    The ``ts`` of the latest ``review_posted`` (``None`` without one, or when it
    has no usable ``ts``), and every integer ``data.note_id`` of a
    ``review_note`` event, in log order and without repeats.
    """
    posted = None
    note_ids: list = []
    for event in events:
        kind = event.get("type")
        if kind == REVIEW_POSTED_EVENT:
            ts = event.get("ts")
            posted = ts if isinstance(ts, str) and ts else None
        elif kind == REVIEW_NOTE_EVENT:
            data = event.get("data")
            note_id = data.get("note_id") if isinstance(data, dict) else None
            if isinstance(note_id, int) and not isinstance(note_id, bool) \
                    and note_id not in note_ids:
                note_ids.append(note_id)
    return posted, note_ids


def _session_key(entry: dict) -> Optional[tuple]:
    """``(host, project, key segment)`` off a registry entry, or ``None``.

    The registry ``run`` block carries ``uid`` for a schema-2 launch, so two
    launches of one slug group are two keys here (spec §6.1).
    """
    return run_key_of_entry(entry)


def _entry_key(entry) -> tuple:
    """``(host, project, key segment)`` for a tracked entry.

    Through :func:`lmer_platform.runs.key_parts`, the one spelling of the key
    segment; ``getattr`` because the stand-ins a caller passes need not carry a
    ``uid`` at all, and a missing one is a slug-keyed entry.
    """
    return key_parts({
        "host": entry.host,
        "project": entry.project,
        "slug": entry.slug,
        "uid": getattr(entry, "uid", None),
    })


def _uid_of(uid: object) -> Optional[str]:
    """*uid* when it is a well-formed execution uid, else ``None``.

    :func:`lmer_platform.runs.key_parts_lenient` ignores a malformed uid and keys
    by slug, so a row that carried one would name a key it is not filed under.
    """
    return uid if isinstance(uid, str) and UID_RE.match(uid) else None


def _activity_for(entry: dict, known: Optional[Mapping]) -> Optional[dict]:
    """One live session's idle record, or ``None`` when there is none to have.

    *known* is the caller's mapping of session id to record, and ``None`` there
    means "read it" — the same convention *titles* uses in
    :func:`build_inventory`, and for the same reason: every caller that serves a
    fleet view wants the fact and has nothing to decide about it. A mapping is
    taken as authoritative, so ``{}`` is how a caller asks for rows with no idle
    readings on them at all.

    The two gates before any I/O are the cost control the module docstring
    describes, and both are answers the entry already contains:

    - **not live** — a stale entry is a corpse and a run with no session has
      nothing to ask. Its harness's last output is not a fact about now;
    - **no control plane** — a session the platform did not spawn, or spawned
      before there was one, cannot be asked anything. ``session_activity`` would
      reach the same conclusion, but only after a registry read and a token read
      per row, and this is on the read path of every poll.
    """
    session_id = entry.get("id")
    if not isinstance(session_id, str) or not session_id:
        return None
    if known is not None:
        record = known.get(session_id)
        return record if isinstance(record, dict) else None
    if not entry.get("live"):
        return None
    control = entry.get("control")
    if not isinstance(control, dict) or not control.get("port"):
        return None
    return session_activity(session_id)


def _is_blind(session: Optional[dict]) -> bool:
    """Whether a live session is one the platform can no longer see (T36).

    True only when the entry is marked detached *and* nothing is appending to its
    log — i.e. its host PTY died with a daemon and its control plane could not be
    reached to replace it. A detached session being read over its control plane
    is not blind: the seam in its scrollback is a historical fact about the log,
    not a statement about now. Neither is one recording itself from inside its
    container (T71/T78) — its record is being written *without* this daemon's
    help, which is the opposite of blind.
    """
    record = detached_record(session)
    return record is not None and record.get("output") not in (
        OUTPUT_CONTROL_PLANE, OUTPUT_SESSION_LOG,
    )


def _live_question_note(questions: list) -> str:
    """The attention note for a session waiting on its ask channel.

    The oldest unanswered question, because that is the one the session is
    blocked in — plus a count when there are more, so a row never implies one
    reply will unblock the run when three are outstanding.
    """
    first = questions[0]
    text = first.get("text") or "the session asked something but recorded no text"
    extra = len(questions) - 1
    return f"{text} (+{extra} more)" if extra > 0 else text


def _stall_cause(turn) -> Optional[str]:
    """The provider's own error class, the HTTP status, or ``None``.

    Never derived from the turn's text — see :func:`_refused`.
    """
    kind = getattr(turn, "api_error", None)
    if isinstance(kind, str) and kind:
        return kind
    status = getattr(turn, "api_error_status", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return f"HTTP {status}"
    return None


def _refused(turn) -> bool:
    """Whether the harness marked this turn as the provider refusing.

    The flag and only the flag: a refusal recorded with neither a class nor a
    status is still a refusal, so reading the detail fields instead would drop it
    to the backstop an hour later.
    """
    return getattr(turn, "api_refusal", False) is True


def _stalled(
    state: dict,
    session: dict,
    *,
    policy: "StallPolicy",
) -> Optional[Attention]:
    """Whether this live session's agent has stopped, and how that was seen.

    Cheap gates first, then one of :data:`STALL_PATHS`. The gates keep the
    transcript read off rows that cannot need it, but not off a *quiet* one: a
    session legitimately waiting on a long build sits past the idle threshold for
    the whole wait and costs one bounded tail read per fleet poll.

    ``None`` is every "not known to be stalled", including every failure — an
    absent activity reading is unknowable, not quiet.
    """
    if policy.idle_after <= 0 and policy.backstop_after <= 0:
        return None
    if session.get("kind") == assistant.KIND:
        return None
    # Read defensively, as :attr:`RunView._task` is: an entry from another
    # daemon version costs this row its stall opinion, never the fleet view.
    task = session.get("task")
    task = task if isinstance(task, dict) else {}
    taskdef = state.get("taskdef") or task.get("taskdef")
    if taskdef in QUIET_BY_DESIGN_TASKDEFS:
        return None
    # Status only. Do NOT add ``stop_reason`` here: it is sticky — nothing clears
    # a phasic run's ``yield`` — so reading it silences this feature, backstop
    # included, for the rest of such a run's life. Nothing is lost by ignoring
    # it, since only the live branch of :func:`_derive` reaches this.
    if state.get("status") in _TERMINAL_STATUSES:
        return None

    activity = session.get("activity")
    activity = activity if isinstance(activity, dict) else {}
    idle = activity.get("idle_seconds")
    # ``bool`` is an ``int`` subclass, so a JSON ``true`` would otherwise read as
    # "idle for one second" — the same check :func:`session_io.session_activity`
    # makes one layer down, repeated here because this function is also reached
    # with entries that never passed through it.
    if isinstance(idle, bool) or not isinstance(idle, (int, float)):
        return None

    backstop = policy.backstop_after > 0 and idle >= policy.backstop_after
    precise = policy.idle_after > 0 and idle >= policy.idle_after
    if not (precise or backstop):
        return None

    path, cause = None, None
    if precise:
        turn = policy.read_last_turn(session.get("id"))
        if turn is not None:
            role = getattr(turn, "role", None)
            if role == "assistant" and _refused(turn):
                # The harness wrote this turn to say the provider refused. Only
                # on an assistant turn: the marker belongs to a turn the harness
                # produced, and reading it off any other role would let a quoted
                # incident in someone's own message be reported as the provider
                # having refused just now.
                path, cause = "api_error", _stall_cause(turn)
            elif role in INPUT_ROLES:
                # Something was said to the session and nothing answered it.
                path = "unanswered"
    if path is None:
        if not backstop:
            # Quiet, but quiet with a reason: the session finished its turn and
            # is waiting on something outside itself — a background command, or
            # the operator. Not a halt, and not this module's business until the
            # backstop says otherwise.
            return None
        path = "backstop"

    prompt = _harness_prompt(activity) if backstop else None
    return Attention(
        reason="stalled",
        note=_stall_note(idle, path=path, cause=cause, prompt=prompt),
        harness_prompt=prompt,
        # No timestamp, on purpose: detection keys on ``(run, reason, since)``
        # and diffs against the previous tick only, while ``last_output_at`` is
        # recomputed per request and can wobble across a boundary — which would
        # spool a digest per tick. A constant identity still announces a second
        # halt, because the condition clears when the session speaks.
        since=None,
    )


def _harness_prompt(activity: Mapping) -> Optional[str]:
    """``approval`` or ``input`` when the harness reports waiting on a prompt.

    Read only once the backstop has fired, so the timing stays the backstop's: a
    harness can keep reporting ``waiting`` after the prompt was dismissed
    (``docs/SESSION-ACTIVITY.md``), which then costs one flag after the hour
    rather than one at once. ``idle`` and ``unknown`` never count.
    """
    work = activity.get("work")
    if not isinstance(work, Mapping) or work.get("state") != harness_activity.WAITING:
        return None
    waiting_on = work.get("waiting_on")
    return waiting_on if waiting_on in harness_activity.WAITING_ON else None


def _stall_note(
    idle: float, *, path: str, cause: Optional[str], prompt: Optional[str] = None,
) -> str:
    """One line: how long it has been quiet, what the halt looks like, and which
    path decided it. Also what the digest says — :meth:`lmer_platform.detect
    .Signal.digest` interpolates this.
    """
    quiet = f"no output for {round(idle / 60)}m"
    if prompt:
        quiet = f"{quiet}; the harness reports it waiting on {prompt}"
        # The prompt is why it counts, so "on silence alone" would be false.
        if path == "backstop":
            return quiet
    if path == "api_error":
        named = f": {cause}" if cause else ""
        return f"{quiet}; the harness recorded a provider refusal{named}"
    if path == "unanswered":
        return f"{quiet}; it was given input and never answered (no cause claimed)"
    return f"{quiet}; nothing in the transcript says why (flagged on silence alone)"


@dataclass(frozen=True)
class StallPolicy:
    """The thresholds halt detection runs on, plus how it reads a transcript.

    ``last_turn_reader=None`` means the real one — the convention ``activity``
    and ``titles`` use in :func:`build_inventory`, and what production wants.
    """

    idle_after: int = DEFAULT_STALL_IDLE_SECONDS
    backstop_after: int = DEFAULT_STALL_BACKSTOP_SECONDS
    last_turn_reader: Optional[Callable] = None

    def read_last_turn(self, session_id: Optional[str]):
        """The session's newest turn, or ``None`` — never raising.

        An unreadable transcript costs this run a late flag; an exception would
        cost every run on the host its row.
        """
        if not session_id:
            return None
        reader = self.last_turn_reader or transcripts.last_turn
        try:
            return reader(session_id)
        except Exception as exc:  # noqa: BLE001 - one row's precision, not the view
            logger.warning(
                "platform_stall_transcript_unread session=%s error=%r — this run "
                "can still be flagged by the backstop", session_id, exc,
            )
            return None


def _was_wound_down(session: Optional[dict]) -> bool:
    """Did the platform record *asking* this session to end?

    The platform reading back its own action rather than inferring one from how
    a session died. It says nothing about how the session went, which is why
    nothing acts on it alone — see :func:`_observed_bad_exit`.
    """
    lifecycle = (session or {}).get("lifecycle")
    if not isinstance(lifecycle, dict):
        return False
    return lifecycle.get("verb") == VERB_WIND_DOWN


def _crash_note(session: Optional[dict], otherwise: str) -> str:
    """The exit code a watcher recorded for a dead session, else *otherwise*.

    The code is the host launcher's, which mostly but not always passes the
    container's through, so the note names the session, not the container.
    """
    exited = (session or {}).get("exited")
    code = exited.get("code") if isinstance(exited, dict) else None
    if not isinstance(code, int) or isinstance(code, bool) or code == 0:
        return otherwise
    if code == -_SIGKILL:
        return f"the session was killed by signal {_SIGKILL} (out of memory likely)"
    if code < 0:
        return f"the session was killed by signal {-code}"
    if code == _KILLED_EXIT_CODE:
        return f"killed (out of memory likely), the session exited with code {code}"
    return f"the session exited with code {code}"


def _observed_bad_exit(session: Optional[dict]) -> bool:
    """Did a watcher see this session's process exit badly?

    The bound on the wind-down mark. ``False`` when nothing is recorded, which is
    the case that mark is genuinely the best evidence for: a re-attached session
    or one ``lmer platform spawn`` started has no watcher, so its entry survives
    a clean exit too and says nothing either way.

    The **presence of the key** is the fact — tested with ``in``, so a truncated
    ``exited: null`` still counts — and only an explicit ``clean`` takes it back.
    That inverts this module's usual read-a-wrong-type-as-missing tolerance,
    because the two directions are not symmetric: read as "nothing was seen", a
    corrupt record retires a death nobody is told about and lets
    :func:`lmer_platform.detect._ended_as_asked` delete its only evidence. Read
    the other way it costs a wound-down run a label an operator can dismiss.

    ``clean: True`` has no writer today — :func:`lmer_platform.spawn._watch`
    removes the entry outright on a clean exit — and is honoured anyway because
    this reads a hand-editable file.
    """
    session = session or {}
    if "exited" not in session:
        return False
    exited = session["exited"]
    if isinstance(exited, dict) and exited.get("clean") is True:
        return False
    return True


def _stuck_teardown(session: Optional[dict]) -> Optional[Attention]:
    if not session or not session.get("live"):
        return None
    record = session.get("teardown")
    if not isinstance(record, dict) or not record.get("stuck_at"):
        return None
    return Attention(
        reason="stuck_teardown",
        note=(
            f"Session {session.get('id')} has stuck teardown: its launcher is alive "
            f"but its control plane has been unreachable for at least "
            f"{record.get('grace_seconds')} seconds after accepting shutdown. "
            "Decide whether to exit the session."
        ),
        since=record["stuck_at"],
    )


def _derive(
    state: Optional[dict],
    session: Optional[dict],
    *,
    unreadable: Optional[str] = None,
    questions: Optional[list] = None,
    stall: Optional[StallPolicy] = None,
) -> tuple[str, Optional[Attention]]:
    """Map run state plus session liveness onto a run state and attention record.

    The ordering of these branches is the design: a live session means running
    regardless of what the last committed run state says, because the run state is
    git-eventual (spec D24) while liveness is immediate. Only once nothing is
    alive does the recorded stop reason decide what the run is waiting for.

    The one thing liveness does not outrank is a **terminal** committed status.
    ``complete``/``archived`` is a deliberate act by ``work state set`` — the
    single writer of ``state.yaml`` — and a session that stays at its prompt
    afterwards is ordinary: it can still add artifacts, but the run is over.
    Reporting ``running`` there kept a finished run drawing check-ins for hours
    (#308). The row still carries the live session, so "complete, session still
    up" is distinguishable from "still working".

    A live session with an open question on its ask channel is the one case where
    "running" and "needs a human" are true at once, which is exactly what the two
    axes are for (spec D23): the state stays ``running`` — the container is up and
    holding a slot — while the attention record says a person is the only thing it
    is waiting for. The same separation holds on a terminal run: the state is
    ``complete`` and a still-open question keeps its ``live_question`` attention,
    so finishing never silently drops something a human still owes.
    """
    teardown_attention = _stuck_teardown(session)
    if teardown_attention is not None:
        return "stuck_teardown", teardown_attention
    if unreadable:
        return "unknown", Attention(
            reason="unreadable",
            note=f"run state could not be read: {unreadable}",
        )

    state = state or {}
    status = state.get("status")
    stop_reason = state.get("stop_reason")
    question = state.get("open_question")
    updated = state.get("updated")

    live = bool(session and session.get("live"))
    stale_entry = bool(session and not session.get("live"))

    if status in _TERMINAL_STATUSES:
        # The run's own record of having finished outranks session liveness
        # (#308). The live branch below still reports the session on the row, so
        # the two facts are not collapsed into one.
        if live and questions:
            return "complete", Attention(
                reason="live_question",
                note=_live_question_note(questions),
                since=questions[0].get("at"),
            )
        return "complete", None

    if live:
        # A live session outranks the committed run state, which lags. Unless the
        # platform cannot see it: then the PID is *all* that is known, because the
        # host PTY died with a daemon and the container did not answer either, and
        # "running" would be asserting liveness on the strength of a process-table
        # entry nobody could ask anything (T36).
        derived = "detached" if _is_blind(session) else "running"
        if questions:
            # Still on the attention list, and answerable: the ask channel is a
            # mounted directory, not the control plane, so a session the platform
            # is blind to can be replied to exactly as before. The two axes are
            # independent (spec D23) and this is the case that proves it.
            return derived, Attention(
                reason="live_question",
                note=_live_question_note(questions),
                since=questions[0].get("at"),
            )
        # Last: everything above is quiet for a reason already known.
        stalled = _stalled(state, session, policy=stall or StallPolicy())
        if stalled is not None:
            return derived, stalled
        return derived, None

    if stop_reason == "question":
        # `open_question` is optional in practice: a run can record
        # `--stop-reason=question` without `--question "<text>"`, and plenty in
        # the wild do. Saying so is more useful than a vague "waiting for an
        # answer", because the operator has to open the run either way and
        # should know the row cannot tell them more.
        return "waiting_on_you", Attention(
            reason="question",
            note=question or "question text was not recorded — open the run to see",
            since=updated,
        )
    if stop_reason == "paused":
        return "parked", None
    if stop_reason == "yield":
        return "yielded", Attention(
            reason="yield",
            note="stopped at a phase boundary for review",
            since=updated,
        )
    if stop_reason == "critical_error":
        detail = state.get("critical_error") or {}
        note = detail.get("summary") if isinstance(detail, dict) else None
        return "failed", Attention(
            reason="critical_error",
            note=note or "run recorded an unrecoverable error",
            since=updated,
        )

    if stale_entry:
        if _was_wound_down(session) and not _observed_bad_exit(session):
            # The one dead entry that is not evidence of a death (#324).
            return "dormant", None
        # Evidence, not inference: a clean exit removes its registry entry, so a
        # leftover entry with a dead PID means something actually died.
        return "crashed", Attention(
            reason="crashed",
            note=_crash_note(session, "session process is gone with no recorded stop reason"),
            since=(session or {}).get("started_at"),
        )

    return "dormant", None


def _view_from_run_dir(
    ref: RunDirRef,
    session: Optional[dict],
    *,
    event_count: int,
    last_session_id: Optional[str] = None,
    questions: Optional[list] = None,
    title: Optional[str] = None,
    stall: Optional[StallPolicy] = None,
    statusline: Optional[dict] = None,
    uid: Optional[str] = None,
) -> RunView:
    state, error = _load_state_tolerantly(ref)
    run_state_state, attention = _derive(
        state, session, unreadable=error, questions=questions, stall=stall
    )
    state = state or {}
    events = _all_events(ref)
    review_posted_at, review_note_ids = _review_times(events)
    return RunView(
        questions=list(questions or []),
        statusline=statusline,
        last_session_id=last_session_id,
        host=ref.host,
        project=ref.project,
        slug=ref.slug,
        uid=uid,
        state=run_state_state,
        name=state.get("name"),
        title=title,
        taskdef=state.get("taskdef"),
        target=state.get("target"),
        goal=state.get("goal"),
        phase=state.get("phase"),
        status=state.get("status"),
        stop_reason=state.get("stop_reason"),
        updated=state.get("updated"),
        rel_path=ref.rel_path,
        attention=attention,
        session=session,
        ledger=_ledger_summary(ref),
        events=_recent_events(events, event_count),
        review_posted_at=review_posted_at,
        review_note_ids=review_note_ids,
    )


def _view_from_session(
    entry: dict,
    questions: Optional[list] = None,
    *,
    title: Optional[str] = None,
    statusline: Optional[dict] = None,
) -> RunView:
    """A session whose run dir has not reached the mirror yet.

    Everything shown comes from the session entry, because there is no committed
    run state to read. The row exists so a just-spawned session is visible
    immediately rather than after its first ``work commit``.

    Which bounds what a dead one of these rows may claim: the mirror is
    git-eventual (spec D24), so an absent run dir is not proof that nothing was
    pushed, and the note says where it looked rather than what was never done
    (#324).

    A question asked in those first minutes is the *likeliest* one — "which repo
    did you mean?" comes before the first ``work commit``, not after — so this row
    carries the ask channel too rather than being the one place it goes missing.
    A dead session has none that matter: whatever it was asking, nothing is there
    to answer.
    """
    run = entry.get("run") or {}
    task = entry.get("task") or {}
    assistant_session = entry.get("kind") == assistant.KIND and _session_key(entry) is None
    live = bool(entry.get("live"))
    wound_down = (
        not live and _was_wound_down(entry) and not _observed_bad_exit(entry)
    )
    if not live:
        state = "dormant" if wound_down else "crashed"
    else:
        state = "detached" if _is_blind(entry) else "running"
    attention = _stuck_teardown(entry)
    if attention is not None:
        state = "stuck_teardown"
    if not live and not wound_down:
        attention = Attention(
            reason="crashed",
            note=_crash_note(entry, "session process is gone and its run state is not in the mirror"),
            since=entry.get("started_at"),
        )
    elif live and questions and attention is None:
        attention = Attention(
            reason="live_question",
            note=_live_question_note(questions),
            since=questions[0].get("at"),
        )
    return RunView(
        host=run.get("host") or "—",
        project=run.get("project") or "—",
        slug=(entry.get("id") if assistant_session else run.get("slug")) or entry.get("id") or "—",
        uid=_uid_of(run.get("uid")),
        state=state,
        name=run.get("name") or (run.get("slug") if assistant_session else None),
        title=title,
        taskdef=task.get("taskdef"),
        target=task.get("target"),
        rel_path=run.get("rel_path"),
        updated=entry.get("started_at"),
        attention=attention,
        session=entry,
        questions=list(questions or []),
        statusline=statusline,
    )


def _view_from_tracked(entry, *, title: Optional[str] = None) -> RunView:
    """A tracked run whose directory is not in the mirror.

    Either it has not been pushed yet or the mirror is stale (spec D24). Showing
    the row with what the index knows beats omitting a run the operator explicitly
    tracks — an empty space is indistinguishable from "not tracked", which is the
    confusion D25 exists to remove.

    And what the index knows is identity, not an address: this row exists *because*
    no directory was found for the run, so it is the one row that cannot say where
    the run lives. It used to carry a composed ``runs/<slug>``, which is wrong for
    every named run (the container renames the dir to ``runs/<slug>--<name>``) —
    the same guess :attr:`lmer_platform.runs.TrackedRun.key` exists instead of.
    ``rel_path`` is therefore ``None`` here, exactly as it is for the row of a
    session whose run dir has not landed yet, and a client renders it only when
    there is one.
    """
    return RunView(
        host=entry.host,
        project=entry.project,
        slug=entry.slug,
        uid=_uid_of(getattr(entry, "uid", None)),
        state="dormant",
        title=title,
        taskdef=entry.taskdef,
        target=entry.target,
        rel_path=None,
        updated=entry.last_seen or entry.first_seen,
        last_session_id=getattr(entry, "last_session_id", None),
    )


def build_inventory(
    run_refs: Iterable[Any],
    sessions: Iterable[dict],
    *,
    event_count: int = 3,
    tracked: Optional[Iterable[Any]] = None,
    questions: Optional[Mapping] = None,
    titles: Optional[Mapping] = None,
    activity: Optional[Mapping] = None,
    stall: Optional[StallPolicy] = None,
    statusline: Optional[Mapping] = None,
) -> Inventory:
    """Join run dirs against session entries into the fleet view.

    *sessions* should come from ``registry.list_sessions(live_only=False)``:
    stale entries are the crash signal (see the module docstring), so filtering
    them out here would silently drop crashed runs from the attention list.

    *tracked* is the local run index (:mod:`lmer_platform.runs`), which is what
    scopes the view (spec D25). Callers pass the tracked entries plus the refs they
    resolved; any tracked run whose dir is missing from the mirror still gets a row
    built from index metadata. Passing ``None`` means "no index" and yields exactly
    the refs and sessions given — the shape the unit tests use.

    Each item of *run_refs* is a :class:`RunDirRef`, or a ``(tracked entry, ref)``
    pair naming the entry that resolved it. A pair's row is keyed by the
    **entry** — ``(host, project, uid or slug)`` through
    :func:`lmer_platform.runs.key_parts` — so two schema-2 launches of one slug
    group are two rows, each joined to its own session, title and last session
    (spec §6.1). The key is never re-derived from the directory: a slug-keyed
    entry that resolved to a schema-2 record keeps its slug key until a
    transition moves it, rather than being re-keyed silently here. A bare ref is
    keyed by its slug, as it always was.

    *questions* maps a session id to its unanswered questions
    (:func:`lmer_platform.ask.pending_by_session`). It is passed in rather than
    read here for the same reason the run dirs are: this function reads only the
    paths it is given, which is what makes the whole fleet view testable against
    planted state.

    *titles* is the one exception to that, and the exception is what makes the
    field reach a client at all: it maps ``run_key`` to this orchestrator's title
    for the run (:mod:`lmer_platform.meta`), and ``None`` means "read the
    snapshot" rather than "no titles". A title is a *label* — every caller that
    serves a fleet view wants it, none of them has anything to decide about it,
    and it is one read of one file for the whole fleet however many runs there
    are. A caller that already holds the mapping passes it; ``{}`` is how a caller
    asks for rows with no titles on them at all.

    *activity* is the second such exception and carries the same ``None`` means
    "read it" convention: it maps a session id to that session's idle record
    (:func:`lmer_platform.session_io.session_activity`). Unlike the titles this is
    a *network* read, so the module docstring says what bounds it — live sessions
    with a control plane, one second each, every failure ``None`` — and ``{}`` is
    how a caller (or a test) asks for rows built without touching a container.

    *stall* is the halt-detection policy (#243). ``None`` means the shipped
    defaults with the real reader; ``StallPolicy(idle_after=0, backstop_after=0)``
    asks for no stall opinion at all.

    *statusline* maps a session id to what that session published about itself
    (:func:`lmer_platform.statusline.by_session`). On the *questions* convention
    rather than the titles': ``None`` means "no statuses", not "go and read
    them".
    """
    by_session_questions = dict(questions or {})
    by_session_statusline = dict(statusline or {})
    by_title = _titles() if titles is None else dict(titles)
    by_activity = None if activity is None else dict(activity)
    by_key: dict[tuple, dict] = {}
    unmatched: list[dict] = []
    for entry in sessions:
        if not isinstance(entry, dict):
            continue
        # Tolerate callers that passed live_only=True (no computed flag) as well
        # as raw entries read straight off disk.
        if "live" not in entry:
            entry = {**entry, "live": is_live(entry)}
        # Folded onto a copy, never written to the registry: this changes every
        # second by definition, and a registry write per live session per poll
        # would put the fleet view's read path into the state directory's single
        # writer (spec §6.1). Absent when unknown rather than present as null —
        # ``session_for_client`` fills the key in from the allowlist either way, so
        # the payload's shape does not depend on whether a container answered.
        record = _activity_for(entry, by_activity)
        if record is not None:
            entry = {**entry, "activity": record}
        key = _session_key(entry)
        if key is None:
            unmatched.append(entry)
            continue
        existing = by_key.get(key)
        # Prefer a live session when two entries claim the same run (a crashed
        # predecessor and its replacement).
        if existing is None or (entry.get("live") and not existing.get("live")):
            if existing is not None:
                unmatched.append(existing)
            by_key[key] = entry
        else:
            unmatched.append(entry)

    # The tracked index remembers the last session per run, which the registry
    # cannot: a clean exit removes its entry. That id is what lets a finished run
    # still serve its terminal history (see RunView.session_id_for_history).
    last_sessions = {
        _entry_key(entry): getattr(entry, "last_session_id", None)
        for entry in tracked or []
    }

    def questions_for(entry: Optional[dict]) -> list:
        session_id = (entry or {}).get("id")
        return list(by_session_questions.get(session_id) or [])

    def statusline_for(entry: Optional[dict]) -> Optional[dict]:
        session_id = (entry or {}).get("id")
        return by_session_statusline.get(session_id)

    def title_for(entry: dict) -> Optional[str]:
        key = _session_key(entry)
        return _title_for(by_title, *key) if key is not None else None

    runs: list[RunView] = []
    seen: set[tuple] = set()
    for item in run_refs:
        if isinstance(item, tuple):
            tracked_entry, ref = item
            key = _entry_key(tracked_entry)
            uid = _uid_of(getattr(tracked_entry, "uid", None))
        else:
            ref, key, uid = item, (item.host, item.project, item.slug), None
        seen.add(key)
        entry = by_key.get(key)
        runs.append(
            _view_from_run_dir(
                ref, entry, event_count=event_count,
                last_session_id=last_sessions.get(key),
                questions=questions_for(entry),
                title=_title_for(by_title, *key),
                stall=stall,
                statusline=statusline_for(entry),
                uid=uid,
            )
        )

    for tracked_entry in tracked or []:
        key = _entry_key(tracked_entry)
        if key in seen:
            continue  # a run-dir row already covers it
        if key in by_key:
            # Tracked with a live or stale session but no run dir yet: the session
            # loop below emits that row, which carries strictly more. Do NOT mark
            # it seen here, or that row would be skipped and the run would vanish.
            continue
        seen.add(key)
        runs.append(_view_from_tracked(tracked_entry, title=_title_for(by_title, *key)))

    for key, entry in by_key.items():
        if key in seen:
            continue
        runs.append(
            _view_from_session(
                entry, questions_for(entry), title=title_for(entry),
                statusline=statusline_for(entry),
            )
        )
    for entry in unmatched:
        runs.append(
            _view_from_session(
                entry, questions_for(entry), title=title_for(entry),
                statusline=statusline_for(entry),
            )
        )

    return Inventory(runs=runs)
