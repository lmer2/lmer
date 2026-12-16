"""``lmer-ctl`` — one command per platform route, for the orchestrating assistant.

Why this exists, having once been dropped
-----------------------------------------
Spec §8.2 asked for this CLI, the platform shipped without it, and the omission
was recorded as deliberate: every command here is one HTTP request an agent can
already make with ``curl``, the caps and the validation are enforced by the
daemon either way, and a second client is a second thing to keep true. None of
that reasoning turned out to be wrong.

What changed is who pays for it (operator request, 2026-07-29). The assistant
composed those requests by hand on every operation — a bearer header, a JSON
body, a run's identity split into three fields, the right one of two answer
verbs — and the cost was not the typing but the *mistakes* available while doing
it: an untitled run, an answer posted to the verb that respawns a container, a
credential pasted into a command the session also prints. This removes the
composing. It removes nothing else.

Hence the rule this module is built to keep, and the one a future change here has
to argue with first: **the daemon is the only enforcer, and this file grows no
logic of its own.** One subcommand is one documented route (``GET /api`` serves
the authoritative list). Arguments become a JSON body or a query string, and the
reply is printed as it arrived. No client-side validation beyond the shape an
argument has to have to be sent at all, no defaults a route does not already
have, no retries, no verb that calls two routes, and no interpretation of a
refusal — a 429 at the concurrency cap is printed, not waited out. The first
decision taken here is the first way this CLI and the API can disagree, and the
API is what the control UI, the operator's ``curl`` and every other client see.

The commands, and the route each one is
---------------------------------------
Seeing::

    status                          GET  /api/state
    health                          GET  /api/health
    log SESSION                     GET  /api/sessions/{id}/log
    messages SESSION                GET  /api/sessions/{id}/messages
    questions SESSION               GET  /api/sessions/{id}/ask
    spawn-options                   GET  /api/spawn-options

Answering — two routes, and never each other's::

    answer SESSION QUESTION TEXT    POST /api/sessions/{id}/ask/{qid}/answer
                                    (a full bus id: POST /api/sessions/{id}/comms)
    runs answer KEY TEXT            POST /api/runs/answer

Steering::

    spawn TASKDEF TARGET            POST /api/sessions
    send SESSION TEXT               POST /api/sessions/{id}/comms
    peers list                      GET  /api/assistant/peers
    peers orders PROJECT --purpose TEXT   GET /api/assistant/peers/{id}/instructions
    peers receipt REF               GET  /api/assistant/peers/receipts/{ref}
    wind-down SESSION               POST /api/sessions/{id}/wind-down
    exit SESSION                    POST /api/sessions/{id}/exit
    runs resume KEY                 POST /api/runs/resume

The fleet this orchestrator tracks::

    runs candidates                 GET  /api/runs/candidates
    runs adopt KEY                  POST /api/runs/adopt
    runs forget KEY|--session ID    POST /api/runs/forget, or /api/sessions/ID/forget
    runs meta get KEY               GET  /api/runs/meta
    runs meta set KEY               POST /api/runs/meta
    runs mute KEY|--session ID      POST /api/runs/mute, or /api/sessions/ID/mute
    runs unmute KEY|--session ID    POST /api/runs/unmute, or /api/sessions/ID/unmute
    runs relations KEY              GET  /api/runs/relations
    runs relate KEY OTHER           POST /api/runs/relate
    runs unrelate KEY OTHER         POST /api/runs/unrelate

The assistant's own state::

    me                              GET  /api/assistant
    orders get                      GET  /api/assistant/instructions
    orders set TEXT                 POST /api/assistant/instructions
    orders list                     GET  /api/assistant/instructions/temporary
    orders add TEXT --title T       POST /api/assistant/instructions/temporary
    orders edit ID --version N      PATCH /api/assistant/instructions/temporary/{id}
    orders rm ID --version N        DELETE /api/assistant/instructions/temporary/{id}
    handoff get                     GET  /api/assistant/handoff
    handoff set TEXT                POST /api/assistant/handoff
    pending take                    POST /api/assistant/pending
    task list                       GET  /api/assistant/tasks
    task add TITLE                  POST /api/assistant/tasks
    task update ID                  PATCH /api/assistant/tasks/{id}
    task done ID                    DELETE /api/assistant/tasks/{id}
    rotate                          POST /api/assistant/handoff, then
                                    POST /api/assistant/rotate

Time — for the person behind the request, never one you name::

    time status                     GET  /api/time/status
    time start --project P          POST /api/time/start
    time stop                       POST /api/time/stop
    time set --title T              PATCH /api/time/current
    time auto on|off                PUT  /api/time/auto
    time entries                    GET  /api/time/entries
    time settings                   GET  /api/time/settings
    time person add|set|remove KEY  POST|PATCH|DELETE /api/time/people (operator)
    time defaults set               PATCH /api/time/defaults (operator)
    time me --key K                 POST /api/time/me
    time project set                PATCH /api/time/project
    time handler check FILE         POST /api/time/handlers/check

A run is named by one ``host/project/<slug|uid>`` key — see :func:`_run_fields`.

Configuration
-------------
Two environment variables, and no flag for either: ``LMER_PLATFORM_URL`` and
``LMER_PLATFORM_SECRET``, which is exactly the pair
:mod:`lmer_platform.assistant` writes into the assistant's container and the
same pair the ``orchestrate`` taskdef names. No new configuration surface: a
session that cannot reach the platform must not be able to make this CLI work by
guessing a URL, because the credential is what it is missing and no URL supplies
one. When either is absent the refusal names both variables and relays
``LMER_PLATFORM_UNREACHABLE`` if the host recorded a reason.

Output
------
JSON on stdout and exit 0 on success; JSON on stderr and exit 1 otherwise. The
consumer is an agent, so there is no prose mode to keep in step with a schema —
and stdout is always parseable, including when a route answers with something
that is not JSON, which arrives wrapped in ``detail``.

A failure is one object with an ``error`` discriminator::

    {"error": "http", "status": 429, "body": {"detail": "…"}}   the daemon refused
    {"error": "unreachable", "detail": "…"}                     it was never asked
    {"error": "configuration", "detail": "…"}                   nothing to ask
    {"error": "late", "status": 200, "body": {…}}               an answer by bus id
                                                                came after the first

``body`` is the daemon's own body, untouched — including
``POST /api/runs/resume``'s ``{code,message}``, which a client is meant to match
on rather than reading the sentence.

The credential
--------------
It travels in the ``Authorization`` header and nowhere else. There is
deliberately no ``--secret``/``--token`` flag: argv is readable by every process
on the box and is echoed by a harness into the transcript this session's terminal
writes to disk. Replies are scrubbed of it before printing for the reason
:func:`lmer_platform.session_io._call` scrubs them — a future route that echoed a
request header must not turn this CLI into the disclosure.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Optional, Sequence
from urllib.parse import quote

from lmer_cli import routing_receipts, runref, supervisor_scopes
from lmer_cli.comms import assistant_display_name
from lmer_cli.harness import EFFORT_LEVELS

from lmer_platform.client import (
    Call,
    Endpoint,
    PlatformError,
    TransportError,
    request as _request,
)

#: The names above are :mod:`lmer_platform.client`'s, re-exported here because
#: this CLI was their first home and because ``ctl.Endpoint`` / ``ctl.Call`` read
#: naturally in a subcommand. ``CtlError`` is the client's base failure under its
#: old name: every ``except CtlError`` here still catches a
#: :class:`~lmer_platform.client.TransportError`, which is a subclass of it.
CtlError = PlatformError

__all__ = [
    "Call", "CtlError", "Endpoint", "TransportError",
    "main", "resolve_endpoint",
]


#: The pair the host writes into the assistant's container, spelled here rather
#: than imported from :mod:`lmer_platform.assistant`: importing that module pulls
#: the whole spawn stack (``lmer_cli.cli``, ``spawn``, ``transcripts``) and this
#: is a process an agent starts once per operation. ``tests/test_platform_ctl.py``
#: pins these against ``assistant``'s constants, so the copy cannot drift.
#:
#: The second is named ``…_CREDENTIAL`` for the reason ``assistant`` gives at
#: length: the repository's secret scan matches an assignment whose left-hand side
#: ends in the other word and cannot tell a hardcoded credential from a name for
#: one. The *variable* is still ``LMER_PLATFORM_SECRET``.
ENV_PLATFORM_URL = "LMER_PLATFORM_URL"
ENV_PLATFORM_CREDENTIAL = "LMER_PLATFORM_SECRET"

#: Why the host gave this container neither, in a sentence worth relaying.
ENV_PLATFORM_UNREACHABLE = "LMER_PLATFORM_UNREACHABLE"

#: A schema-2 execution uid, the last segment of such a run's key (spec §6.1).
#: Spelled here rather than imported from :mod:`lmer_platform.runs`, which pulls
#: the registry and the projects database into a process an agent starts once
#: per operation; ``tests/test_platform_ctl.py`` pins it against the index's.
UID_RE = re.compile(r"^[0-9a-f]{32}\Z")

#: How long ``spawn`` keeps resending a launch the daemon answered 503 with
#: ``Retry-After`` (a thread check the chat transport rate limited), across
#: every attempt, and how many attempts it makes. No attempt starts once the
#: budget has passed. Spelled here rather than imported from
#: :mod:`lmer_platform.spawn` for the reason :data:`UID_RE` is;
#: ``tests/test_platform_ctl.py`` pins them against ``spawn``'s.
SPAWN_WAIT_SECONDS = 30.0
SPAWN_ATTEMPTS = 4
SPAWN_MIN_PAUSE_SECONDS = 1.0
#: The ``detail.code`` of the 503 ``spawn`` resends, spelled here for the
#: same reason and pinned against :data:`lmer_platform.api.THREAD_CHECK_RATE_LIMITED`.
THREAD_CHECK_RATE_LIMITED = "thread_check_rate_limited"
#: The ``detail.code`` of the 503 any change is resent on: the project
#: operation was busy, so nothing was applied (#744). Pinned against
#: :class:`lmer_platform.projects.OperationBusy`.
PROJECT_OPERATION_BUSY = "project_operation_busy"
#: Calls made for one change while the daemon answers it busy. Counted in
#: calls, not seconds: each busy answer comes only after the daemon's own
#: bounded wait (``projects.ROUTE_OPERATION_WAIT_SECONDS``), so a budget in
#: seconds the size of :data:`SPAWN_WAIT_SECONDS` would never fit a resend.
BUSY_ATTEMPTS = 4
#: The kinds ``task add|update --kind`` accepts, spelled here for the same
#: reason and pinned against :data:`lmer_platform.operator_tasks.KINDS`.
TASK_KINDS = ("merge", "retest", "credential", "switch", "decision", "other")

#: Every failure this CLI reports, whether the daemon refused the request or was
#: never reached. Argparse's own usage errors still exit 2, as they do everywhere.
EXIT_FAILURE = 1

#: ``rotate``'s help, shown in both places argparse shows help (issue #446).
_ROTATE_HELP = (
    "Rotate YOURSELF: write the handover, then replace this incarnation with a "
    "fresh context window (POST /api/assistant/handoff, then "
    "POST /api/assistant/rotate). THIS CALL DOES NOT RETURN — the daemon ends "
    "this container to start the successor, so a dropped connection is what "
    "success looks like from here and the receipt is the next incarnation's "
    "generation on `me`. Rotate at a breakpoint: no question of yours open, no "
    "digest taken and not yet acted on, no half-finished brief."
)

#: One number for every verb, sized for the slowest rather than the typical: a
#: spawn answers only once the container is up, and a fleet view may be served
#: behind a mirror refresh. ``--timeout`` is for a caller who knows better.
DEFAULT_TIMEOUT_SECONDS = 120.0

#: How much of a non-JSON body is quoted back before it is truncated. A route that
#: answers HTML (a proxy's error page, say) should not paste a page into an agent's
#: context to say so.
_DETAIL_LIMIT = 2000

#: ``lmer-ctl time defaults set`` flags, each the same key in PATCH /api/time/defaults
#: (time_settings.DEFAULT_KEYS, which this client does not import).
_TIME_DEFAULT_KEYS = ("default_person", "idle_grace_minutes", "min_entry_seconds", "pause_hours",
                      "title_max_age_days", "sweep_seconds", "writer_name", "writer_email")


def resolve_endpoint() -> Endpoint:
    """The platform's address and credential, or a refusal naming both variables.

    All-or-nothing, because that is how the host writes them: a URL with no
    credential is a 401 machine and a credential with no URL has nothing to spend
    itself on, so an agent has one condition to report rather than two.

    The values are never echoed — the URL because there is nothing to gain from
    quoting back what the operator can read, the credential because quoting it is
    the disclosure this CLI's whole header discipline exists to avoid.
    """
    base_url = (os.environ.get(ENV_PLATFORM_URL) or "").strip()
    credential = (os.environ.get(ENV_PLATFORM_CREDENTIAL) or "").strip()
    if base_url and credential:
        return Endpoint(base_url.rstrip("/"), credential)

    reason = (os.environ.get(ENV_PLATFORM_UNREACHABLE) or "").strip()
    message = (
        f"no platform to talk to: this session's environment must carry both "
        f"{ENV_PLATFORM_URL} and {ENV_PLATFORM_CREDENTIAL}, and the host writes "
        f"them together at launch. There is no flag for either."
    )
    if reason:
        message = f"{message} The host recorded why it wrote neither: {reason}"
    raise CtlError(message)


def _payload(text: str) -> Any:
    """A reply body as JSON, wrapping anything that is not.

    Parsed and re-serialised rather than relayed byte-for-byte so that stdout is
    JSON on every path an agent can reach — a route that answers plain text, or a
    proxy that answers a page, must not break the one contract the consumer has.
    """
    try:
        parsed = json.loads(text)
    except ValueError:
        return {"detail": text[:_DETAIL_LIMIT]}
    if isinstance(parsed, (dict, list)):
        return parsed
    return {"detail": str(parsed)[:_DETAIL_LIMIT]}


def _emit(
    response: Any, endpoint: Endpoint, *, late_fails: bool = False, extra: Optional[dict] = None,
    out=None, err=None,
) -> int:
    """Print the reply and return the exit code.

    Success is the daemon's body; a refusal is the daemon's body under ``body``
    with the status beside it, because the status is the part a client acts on and
    FastAPI's ``detail`` is not always a sentence.

    *late_fails* is ``answer`` sent by full bus id: ``/comms`` takes a late answer
    with a 200 where the answer route refuses it with a 409, and one verb keeps one
    exit status for the same outcome (#602).

    *extra* goes beside ``status`` on a refusal: how many times a resent call
    was made, and for how long (:func:`_resending_rate_limited`).
    """
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    text = response.text
    if endpoint.credential and endpoint.credential in text:
        text = text.replace(endpoint.credential, "<redacted>")
    payload = _payload(text)
    status = response.status_code
    if late_fails and 200 <= status < 300 and isinstance(payload, dict) \
            and payload.get("accepted_as") == "late":
        print(json.dumps({"error": "late", "status": status, "body": payload}), file=err)
        return EXIT_FAILURE
    if 200 <= status < 300:
        print(json.dumps(payload), file=out)
        return 0
    print(
        json.dumps({"error": "http", "status": status, **(extra or {}), "body": payload}), file=err
    )
    return EXIT_FAILURE


#: The clock and the pause :func:`_resending_rate_limited` uses, as names a test
#: can replace without slowing down a daemon running in the same process.
_clock = time.monotonic
_sleep = time.sleep


def _retry_after(response: Any, codes: tuple) -> Optional[tuple]:
    """``(code, seconds)`` a refused call asks to wait before it is resent, or ``None`` to report it as is.

    Only a 503 whose ``detail`` code is one of *codes*, and ``retryable``: a
    route also answers the daemon's ``state_busy`` 503,
    with ``Retry-After`` too, after a launch may already have happened, and
    sending that again could start a second session. Only the delta-seconds
    form: the daemon sends nothing else, and a reply without a number in it is a
    refusal to report, not one to wait out.
    """
    if response.status_code != 503:
        return None
    detail = _payload(response.text)
    detail = detail.get("detail") if isinstance(detail, dict) else None
    if not isinstance(detail, dict) \
            or detail.get("code") not in codes \
            or detail.get("retryable") is not True:
        return None
    try:
        seconds = float(response.headers.get("retry-after", ""))
    except ValueError:
        return None
    return (detail["code"], seconds) if seconds >= 0 else None


def _resending_rate_limited(send, codes: tuple) -> tuple:
    """``send()``, made again while the daemon answers a 503 whose code is in *codes* (:func:`_retry_after`).

    The daemon answers a launch that way when the chat transport rate limited
    the check on who holds a thread target, and any change when the project
    operation stayed busy past its bound. It waits nowhere itself: the wait is
    here, in the caller, and each resend is a fresh request whose checks all
    run again.

    Waits at least :data:`SPAWN_MIN_PAUSE_SECONDS`. A rate-limited launch
    makes at most :data:`SPAWN_ATTEMPTS` calls and starts none once
    :data:`SPAWN_WAIT_SECONDS` have passed or would pass during the wait; a
    busy change makes at most :data:`BUSY_ATTEMPTS` calls.
    Returns the last reply, the number of calls and the seconds they took.
    """
    started = _clock()
    attempts = 0
    while True:
        response = send()
        attempts += 1
        refusal = _retry_after(response, codes)
        if refusal is None:
            break
        code, pause = refusal
        pause = max(SPAWN_MIN_PAUSE_SECONDS, pause)
        if code == PROJECT_OPERATION_BUSY:
            if attempts >= BUSY_ATTEMPTS:
                break
        elif attempts >= SPAWN_ATTEMPTS or _clock() - started + pause >= SPAWN_WAIT_SECONDS:
            break
        _sleep(pause)
    return response, attempts, _clock() - started


def _text(value: str) -> str:
    """A free-text argument, with ``-`` meaning "read stdin".

    ``lmer-ask``'s convention, for its reason: text on a command line goes through
    the shell first, which eats backticks and ``$`` silently, and the arguments
    most likely to contain both are the ones this CLI carries — a standing-orders
    document, a handover note, an answer quoting a command. Anything multi-line
    belongs on stdin.
    """
    if value == "-":
        return sys.stdin.read()
    return value


def _given(args: argparse.Namespace, names: Sequence[str]) -> dict:
    """The flags that were actually passed, as body fields.

    An omitted flag is left out of the body rather than sent as ``null``, because
    several routes distinguish the two: ``POST /api/runs/meta`` leaves an absent
    field alone and clears it on ``""``, and ``POST /api/runs/resume`` falls back
    to the run's own recorded taskdef only when none is named.
    """
    return {
        name: getattr(args, name)
        for name in names
        if getattr(args, name, None) is not None
    }


def _run_fields(key: str) -> dict:
    """``host/project/<slug|uid>`` as the fields every run-keyed route names.

    The inverse of :func:`lmer_platform.runs.run_key`, which is the string the
    platform's own state files use and therefore the one an operator has in front
    of them. A project is ``group/subgroup``, so the middle is whatever lies
    between the first segment and the last.

    The last segment is the run's key segment (spec §6.1): a schema-2 run is
    keyed by its execution uid, and every route takes ``uid`` beside ``slug``
    and addresses the record by it. So a last segment of 32 lowercase hex is
    sent as ``uid`` and anything else as ``slug``. That is unambiguous rather
    than a guess because a slug cannot be 32 hex: a target-less run's slug is
    its bare taskdef, which is the one way a slug could be, and the spawn
    refuses a taskdef so named. Shape again, not validation.

    Splitting is argument shape and stops there: the parts are not checked for
    emptiness or existence, so a key naming no run reaches the daemon and comes
    back as its refusal, which names the field it disliked.
    """
    parts = runref.split(key)
    if parts is None:
        raise CtlError(
            f"{key!r} is not a run key — a run is named host/project/slug (or "
            "host/project/<uid> for a schema-2 run), as the fleet view names it "
            "(gitlab.example.com/group/project/develop-141)"
        )
    host, project, segment = parts
    return {"host": host, "project": project, segment_field(segment): segment}


def segment_field(segment: str) -> str:
    """``"uid"`` or ``"slug"``: which field a run key's last segment is sent as.

    The rule :func:`_run_fields` gives, in one place for both shells that type
    run keys — this CLI and ``lmer platform`` (:mod:`lmer_platform.daemon`).
    """
    return "uid" if UID_RE.match(segment) else "slug"


# --- the verbs: one route each ----------------------------------------------
#
# Every function here returns a Call and does nothing else. If one of them ever
# needs a second statement that is not building a body, the route is the thing to
# change — see this module's docstring.

def _call_status(args) -> Call:
    return Call("GET", "/api/state")


def _call_health(args) -> Call:
    return Call("GET", "/api/health")


def _call_spawn_options(args) -> Call:
    return Call(
        "GET", "/api/spawn-options", params=_given(args, ("target", "repo_url"))
    )


def _call_spawn(args) -> Call:
    body = {"taskdef": args.taskdef, "target": args.target}
    body.update(_given(args, (
        "repo_url", "preset", "agents", "harness", "model", "effort", "ports", "slot",
        "title", "description", "targets", "supervisor_authority", "supervisor_scopes",
    )))
    if args.references:
        body["references"] = [_reference_of(spec) for spec in args.references]
    return Call("POST", "/api/sessions", body=body)


def _reference_of(spec: str) -> dict:
    """``<permalink>[|<title>]`` — the one flag spelling that carries both.

    A pipe because a permalink cannot contain one and a title can contain
    anything else; split at the first, so a title with a pipe in it survives.
    """
    permalink, _, title = spec.partition("|")
    reference = {"permalink": permalink.strip()}
    if title.strip():
        reference["title"] = title.strip()
    return reference


def _call_send(args) -> Call:
    """Send on the bus; the server assigns worker or peer UL provenance."""
    text = _text(args.text)
    if getattr(args, "now", False):
        if args.no_newline:
            raise CtlError("--now delivers a message at once; raw keystrokes (--no-newline) are not one")
        if args.ref is not None or args.generation is not None:
            raise CtlError("--now does not reach a peer project's session (--ref, --generation)")
    if args.no_newline:
        if getattr(args, "scope", None) is not None:
            raise CtlError("--scope stamps a message; raw keystrokes (--no-newline) carry none")
        return Call(
            "POST",
            f"/api/sessions/{args.session}/input",
            body={"data": text, "append_newline": False},
        )
    if re.fullmatch(r"/[A-Za-z][\w-]*", text):
        raise CtlError(
            f"{text!r} looks like a harness command. To run it: "
            f"lmer-ctl command {args.session} {text!r}. "
            "To discuss it as prose, use lmer-ctl send with a sentence around it."
        )
    return Call(
        "POST",
        f"/api/sessions/{args.session}/comms",
        body={"kind": "message", "text": text, **_given(args, ("ref", "generation", "scope")),
              **({"now": True} if getattr(args, "now", False) else {})},
    )


def _call_send_now(args) -> Call:
    return Call("POST", f"/api/sessions/{args.session}/send-now")


def _call_peers(args) -> Call:
    if args.peer_action == "list":
        return Call("GET", "/api/assistant/peers")
    if args.peer_action == "orders":
        return Call("GET", f"/api/assistant/peers/{args.project}/instructions",
                    params=_given(args, ("purpose", "offset", "limit")))
    return Call("GET", f"/api/assistant/peers/receipts/{args.ref}")


def _call_command(args) -> Call:
    return Call(
        "POST",
        f"/api/sessions/{args.session}/comms",
        body={"kind": "command", "text": _text(args.text)},
    )


def _call_comms(args) -> Call:
    return Call(
        "GET",
        f"/api/sessions/{args.session}/comms",
        params=_given(args, ("since", "timeout")),
    )


def _call_feed(args) -> Call:
    return Call("GET", "/api/comms/feed", params=_given(args, ("since", "timeout", "session")))


def _call_log(args) -> Call:
    return Call(
        "GET",
        f"/api/sessions/{args.session}/log",
        params=_given(args, ("offset", "limit", "source")),
    )


def _call_messages(args) -> Call:
    return Call(
        "GET",
        f"/api/sessions/{args.session}/messages",
        params=_given(args, ("since", "limit")),
    )


def _call_questions(args) -> Call:
    return Call("GET", f"/api/sessions/{args.session}/ask")


def _call_answer(args) -> Call:
    if args.option is None and args.text is None:
        raise CtlError(
            "an answer needs the option's text or --option N, and this has neither"
        )
    if args.option is not None and args.text is not None:
        # The bus refuses the pair too. Caught here so the words are still in
        # front of the operator rather than in a 400 that does not quote them.
        raise CtlError(
            "an answer names its option by index or in its text, not both — "
            f"drop one of --option {args.option} and {args.text!r}"
        )
    bus_id = "/" in args.question
    body: dict = {}
    if args.text is not None:
        body["text" if bus_id else "answer"] = _text(args.text)
    if args.option is not None:
        body["option"] = args.option
    if bus_id:
        # The answer route's path holds only the ask-directory number, and the
        # bus refuses an id from any bus but this session's own (#602).
        return Call(
            "POST",
            f"/api/sessions/{args.session}/comms",
            body={"kind": "answer", "in_reply_to": args.question, **body},
        )
    return Call(
        "POST",
        f"/api/sessions/{args.session}/ask/{args.question}/answer",
        body=body,
    )


def _call_thread_read(args) -> Call:
    return Call(
        "GET",
        "/api/comms/thread",
        params={"permalink": _text(args.permalink), **_given(args, ("limit",))},
    )


def _call_thread_post(args) -> Call:
    return Call(
        "POST",
        "/api/comms/thread",
        body={"permalink": _text(args.permalink), "text": _text(args.text)},
    )


def _call_threads_list(args) -> Call:
    return Call("GET", f"/api/sessions/{args.session}/threads")


def _call_threads_connect(args) -> Call:
    return Call(
        "POST",
        f"/api/sessions/{args.session}/threads",
        body={"permalink": _text(args.permalink), **({"open": True} if getattr(args, "open", False) else {})},
    )


def _call_threads_open(args) -> Call:
    return Call(
        "POST",
        f"/api/sessions/{args.session}/threads",
        body={"channel": _text(args.channel), **_given(args, ("title",))},
    )


def _call_threads_references(args) -> Call:
    return Call("GET", f"/api/sessions/{args.session}/references")


def _call_threads_reference(args) -> Call:
    return Call(
        "POST",
        f"/api/sessions/{args.session}/references",
        body={"permalink": _text(args.permalink), **_given(args, ("title",))},
    )


def _call_threads_unreference(args) -> Call:
    return Call("DELETE", f"/api/sessions/{args.session}/references/{args.reference}")


def _call_threads_disconnect(args) -> Call:
    return Call("DELETE", f"/api/sessions/{args.session}/threads/{args.thread}")


def _call_threads_release(args) -> Call:
    return Call("POST", "/api/threads/release", body={
        "permalink": _text(args.permalink), **_given(args, ("to", "reason")),
    })


def _call_threads_recover(args) -> Call:
    return Call("POST", f"/api/sessions/{args.session}/threads/{args.thread}/recover", body={
        "action": args.action, "operation": args.operation, "remote_ref": args.remote_ref,
        "acknowledge_duplicate": args.acknowledge_duplicate, "reason": args.reason,
    })


def _call_wind_down(args) -> Call:
    return Call(
        "POST",
        f"/api/sessions/{args.session}/wind-down",
        body=_given(args, ("note",)),
    )


def _call_exit(args) -> Call:
    return Call("POST", f"/api/sessions/{args.session}/exit", body={})


def _call_runs_candidates(args) -> Call:
    return Call("GET", "/api/runs/candidates")


def _call_runs_adopt(args) -> Call:
    return Call(
        "POST", "/api/runs/adopt",
        body={**_run_fields(args.key), **_given(args, ("note",))},
    )


def _call_runs_forget(args) -> Call:
    return _run_or_session_call(args, "forget")


def _call_runs_answer(args) -> Call:
    return Call(
        "POST", "/api/runs/answer",
        body={**_run_fields(args.key), "answer": _text(args.text),
              **_given(args, ("slot", "home_revision", "confirm_project"))},
    )


def _call_runs_resume(args) -> Call:
    return Call(
        "POST", "/api/runs/resume",
        body={
            **_run_fields(args.key),
            **_given(args, ("taskdef", "repo_url", "direction", "session_id", "slot", "home_revision", "confirm_project")),
        },
    )


def _call_runs_meta_get(args) -> Call:
    return Call("GET", "/api/runs/meta", params=_run_fields(args.key))


def _call_runs_meta_set(args) -> Call:
    if args.issues and args.clear_issues:
        raise CtlError("--issue and --clear-issues cannot be used together")
    body = {**_run_fields(args.key), **_given(args, ("title", "description"))}
    if args.issues:
        body["issues"] = list(args.issues)
    elif args.clear_issues:
        body["issues"] = []
    return Call("POST", "/api/runs/meta", body=body)


def _run_or_session_call(args, verb: str) -> Call:
    """A run key acts on the run; ``--session`` on the session's own path, which
    the daemon scopes to that session's project (mute, unmute, forget)."""
    if (args.key is None) == (args.session is None) or args.session == "":
        raise CtlError("name exactly one of: a run KEY, or --session ID")
    if args.session is not None:
        return Call("POST", f"/api/sessions/{args.session}/{verb}")
    return Call("POST", f"/api/runs/{verb}", body=_run_fields(args.key))


def _call_runs_mute(args) -> Call:
    return _run_or_session_call(args, "mute")


def _call_runs_unmute(args) -> Call:
    return _run_or_session_call(args, "unmute")


def _call_runs_relations(args) -> Call:
    return Call("GET", "/api/runs/relations", params=_run_fields(args.key))


def _call_runs_relate(args) -> Call:
    return Call(
        "POST", "/api/runs/relate",
        body={**_run_fields(args.key), "related": _run_fields(args.other)},
    )


def _call_runs_unrelate(args) -> Call:
    return Call(
        "POST", "/api/runs/unrelate",
        body={**_run_fields(args.key), "related": _run_fields(args.other)},
    )


def _call_me(args) -> Call:
    return Call("GET", "/api/assistant")


def _call_orders_get(args) -> Call:
    return Call("GET", "/api/assistant/instructions")


def _call_orders_set(args) -> Call:
    return Call(
        "POST", "/api/assistant/instructions",
        body={"instructions": _text(args.text)},
    )


def _call_orders_temporary(args) -> Call:
    route = "/api/assistant/instructions/temporary"
    if args.subcommand == "list":
        return Call("GET", route)
    if args.subcommand == "rm":
        return Call("DELETE", f"{route}/{quote(args.id, safe='')}", params={"version": args.version})
    body = {}
    if args.subcommand == "edit":
        body["version"] = args.version
    for key in ("title", "expires_at", "scope"):
        if getattr(args, key, None) is not None:
            body[key] = getattr(args, key)
    if getattr(args, "no_until", False):
        body["expires_at"] = None
    if args.text is not None:
        body["text"] = _text(args.text)
    if args.subcommand == "add":
        return Call("POST", route, body=body)
    return Call("PATCH", f"{route}/{quote(args.id, safe='')}", body=body)


def _call_handoff_get(args) -> Call:
    return Call("GET", "/api/assistant/handoff")


def _call_handoff_set(args) -> Call:
    return Call("POST", "/api/assistant/handoff", body={"handoff": _text(args.text)})


def _call_pending_take(args) -> Call:
    return Call("POST", "/api/assistant/pending", body={})


def _task_fields(args) -> dict:
    body = _given(args, ("kind", "state", "run"))
    if args.description_file is not None:
        try:
            body["description"] = Path(args.description_file).read_text(encoding="utf-8")
        except OSError as exc:
            raise CtlError(f"cannot read the description ({exc})")
    elif args.description is not None:
        body["description"] = _text(args.description)
    return body


def _call_task(args) -> Call:
    if args.task_action == "add":
        return Call("POST", "/api/assistant/tasks", body={"title": args.title, **_task_fields(args)})
    if args.task_action == "update":
        body = _task_fields(args)
        if args.title is not None:
            body["title"] = args.title
        return Call("PATCH", f"/api/assistant/tasks/{quote(args.id, safe='')}", body=body)
    if args.task_action == "done":
        return Call("DELETE", f"/api/assistant/tasks/{quote(args.id, safe='')}")
    return Call("GET", "/api/assistant/tasks")


def _field_values(pairs: Optional[Sequence[str]]) -> Optional[dict]:
    """``--field key=value`` flags as the ``fields`` object; split at the first ``=``."""
    if not pairs:
        return None
    fields = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep or not key.strip():
            raise CtlError(f"--field {pair!r} is not key=value (a handler field key, then its value)")
        fields[key.strip()] = value
    return fields


def _call_time_status(args) -> Call:
    return Call("GET", "/api/time/status", params=_given(args, ("project", "record")))


def _call_time_start(args) -> Call:
    if args.project is None and args.prompt is None:
        raise CtlError("time start needs --project, or --prompt to answer a prompt")
    body = _given(args, ("project", "prompt", "client", "title", "record"))
    fields = _field_values(args.fields)
    if fields is not None:
        body["fields"] = fields
    return Call("POST", "/api/time/start", body=body)


def _call_time_stop(args) -> Call:
    return Call("POST", "/api/time/stop", body=_given(args, ("project", "record")))


#: ``--for`` spellings -> minutes, the lengths a hold may have (issue #753, D31).
_HOLD_LENGTHS = {"15m": 15, "30m": 30, "1h": 60, "2h": 120}


def _call_time_away(args) -> Call:
    body = {"note": args.note, "minutes": _HOLD_LENGTHS[args.length],
            **_given(args, ("project", "client", "title", "record"))}
    fields = _field_values(args.fields)
    if fields is not None:
        body["fields"] = fields
    return Call("POST", "/api/time/away", body=body)


def _call_time_back(args) -> Call:
    return Call("DELETE", "/api/time/away", body=_given(args, ("project", "record")))


def _call_time_set(args) -> Call:
    body = _given(args, ("client", "title", "record"))
    fields = _field_values(args.fields)
    if fields is not None:
        body["fields"] = fields
    if not body.keys() - {"record"}:
        raise CtlError("time set needs --title, --client or --field: what to change on the running timer")
    return Call("PATCH", "/api/time/current", body=body)


def _call_time_auto(args) -> Call:
    return Call("PUT", "/api/time/auto", body={"on": args.state == "on", **_given(args, ("record",))})


def _call_time_entries(args) -> Call:
    params = _given(args, ("project", "client", "handler", "status", "record"))
    for flag, name in (("since", "from"), ("until", "to")):
        if getattr(args, flag) is not None:
            params[name] = getattr(args, flag)
    return Call("GET", "/api/time/entries", params=params)


def _call_time_settings(_args) -> Call:
    return Call("GET", "/api/time/settings")


def _person_body(args) -> dict:
    body = _given(args, ("name",))
    for transport in ("slack", "matrix"):
        ids = getattr(args, transport)
        if getattr(args, f"clear_{transport}", False):
            body[transport] = []
        elif ids is not None:
            body[transport] = ids
    if args.track_time is not None:
        body["track_time"] = args.track_time
    return body


def _call_time_person_add(args) -> Call:
    return Call("POST", "/api/time/people", body={"key": args.key, **_person_body(args)})


def _call_time_person_set(args) -> Call:
    body = _person_body(args)
    if args.add:
        body["add"] = args.add
    if not body:
        raise CtlError("time person set needs --name, --slack, --matrix, --add, --track, --no-track "
                       "or a --clear-* flag")
    return Call("PATCH", f"/api/time/people/{quote(args.key, safe='')}", body=body)


def _call_time_person_remove(args) -> Call:
    return Call("DELETE", f"/api/time/people/{quote(args.key, safe='')}")


def _call_time_defaults_set(args) -> Call:
    body = {key: getattr(args, key) for key in _TIME_DEFAULT_KEYS if getattr(args, key) is not None}
    if args.tracking is not None:
        body["tracking"] = args.tracking == "on"
    if args.count_actions is not None:
        body["count_actions"] = args.count_actions == "on"
    if not body:
        raise CtlError("time defaults set needs at least one setting to change")
    return Call("PATCH", "/api/time/defaults", body=body)


def _call_time_me(args) -> Call:
    return Call("POST", "/api/time/me", body=_given(args, ("key", "name", "record")))


def _call_time_project_set(args) -> Call:
    body = _given(args, ("project", "handler", "idle_grace_minutes"))
    if args.key is not None:
        body["project_key"] = args.key
    if args.clear_clients:
        body["clients"] = ""
    elif args.clients is not None:
        body["clients"] = args.clients
    if not body.keys() - {"project"}:
        raise CtlError("time project set needs --handler, --client, --clear-clients, "
                       "--idle-grace-minutes or --key")
    return Call("PATCH", "/api/time/project", body=body)


def _call_time_handler_check(args) -> Call:
    path = Path(args.file)
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise CtlError(f"cannot read {args.file}: {exc}") from exc
    return Call("POST", "/api/time/handlers/check", body={"name": path.stem, "text": text})


def _call_rotate(args) -> list:
    """The one verb that is two calls, and the order is the point (issue #446).

    The handover is written **first**, through its own route, rather than ridden
    into the rotate body it would also fit. What that buys is the refusal case: a
    rotation the daemon declines — a thread the successor's settings ask for is
    held, say — leaves the note stored anyway, so the operator's own rotate, or
    the supervisor's respawn after a crash, is as briefed as the planned rotation
    would have been. A note that travelled in the rotate body would have gone with
    the refusal.

    Omitting the note is allowed and means "carry the recorded one forward", which
    is the route's own default; it is what a rotation *after* a separate
    ``handoff set`` looks like.
    """
    calls = []
    note = _handoff_note(args)
    if note is not None:
        calls.append(
            Call("POST", "/api/assistant/handoff", body={"handoff": note})
        )
    calls.append(Call("POST", "/api/assistant/rotate", body={}))
    return calls


def _handoff_note(args) -> Optional[str]:
    """The note a rotation carries, from whichever source named it.

    Three sources for one value because a handover is the text most likely to
    contain backticks, ``$`` and quotes: the flag, ``-`` for stdin (this CLI's
    convention, :func:`_text`), and a file, which is what an agent that composed
    the note in a scratch file already has.
    """
    if args.handoff_file is not None:
        try:
            return Path(args.handoff_file).read_text(encoding="utf-8")
        except OSError as exc:
            raise CtlError(f"cannot read the handover note ({exc})")
    if args.handoff is None:
        return None
    return _text(args.handoff)


# --- arguments ---------------------------------------------------------------

def _add_run_key(parser: argparse.ArgumentParser, name: str = "key") -> None:
    parser.add_argument(
        name,
        help="A run, as host/project/<slug|uid> — the key the fleet view names "
             "it by; a 32-hex last segment is a schema-2 run's uid.",
    )


def _add_text(
    parser: argparse.ArgumentParser, label: str, *, optional: bool = False
) -> None:
    parser.add_argument(
        "text",
        nargs="?" if optional else None,
        help=(
            f"{label} '-' reads it from stdin, which is what to use for anything "
            "multi-line or containing backticks, $ or quotes."
        ),
    )


def create_parser() -> argparse.ArgumentParser:
    """The command surface. Each verb's help names the route it is."""
    parser = argparse.ArgumentParser(
        prog="lmer-ctl",
        description=(
            "The platform API, one command per route. Prints the daemon's JSON on "
            "stdout; a refusal is the daemon's, on stderr, with its status. "
            f"Needs {ENV_PLATFORM_URL} and {ENV_PLATFORM_CREDENTIAL} in the "
            "environment — there is no flag for either. GET /api is the "
            "authoritative route list; this CLI is released with the daemon but "
            "may still be older than the one you are talking to."
        ),
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        metavar="SECONDS",
        help=(
            "HTTP timeout (default: %(default)s). Sized for a spawn, which "
            "answers only once the container is up."
        ),
    )
    parser.add_argument("--workspace-id", default=os.environ.get("LMER_WORKSPACE_ID"),
                        help="Explicit named project identity; inherited by project assistants.")
    parser.add_argument("--request-id", help="Bind an action to its originating conversation request.")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    workspaces = sub.add_parser("projects", help="Named workspaces, separate from forge repositories.")
    workspace_sub = workspaces.add_subparsers(dest="project_command")
    workspace_sub.add_parser("list").set_defaults(call=lambda _args: Call("GET", "/api/projects"))
    create = workspace_sub.add_parser("create")
    create.add_argument("name")
    create.set_defaults(call=lambda args: Call("POST", "/api/projects", body={"name": args.name}))
    context = workspace_sub.add_parser("context", help="Explicit read-only fleet excerpt with named provenance.")
    context.add_argument("source_workspace_id")
    context.set_defaults(call=lambda args: Call("GET", "/api/project-context", params={"source_workspace_id": args.source_workspace_id}))
    relay = workspace_sub.add_parser("relay", help="Relay the supplied text, with source project provenance.")
    relay.add_argument("destination_id")
    relay.add_argument("text")
    relay.set_defaults(call=lambda args: Call("POST", "/api/project-relay", body={"destination_id": args.destination_id, "text": _text(args.text)}))
    for action in ("archive", "restore"):
        command = workspace_sub.add_parser(action)
        command.add_argument("identity")
        command.set_defaults(call=lambda args, action=action: Call("POST", f"/api/projects/{args.identity}/{action}"))
    move = workspace_sub.add_parser("move-run")
    _add_run_key(move)
    move.add_argument("destination_id")
    move.add_argument("--home-revision", type=int, required=True)
    move.set_defaults(call=lambda args: Call("POST", "/api/runs/move", body={**_run_fields(args.key), "destination_id": args.destination_id, "home_revision": args.home_revision}))
    channels = workspace_sub.add_parser("channels", help="Slack channels / Matrix rooms whose bot mentions route to a project.")
    channels_sub = channels.add_subparsers(dest="channels_command")
    channels_sub.add_parser("list").set_defaults(call=lambda _args: Call("GET", "/api/channel-routes"))
    channels_set = channels_sub.add_parser("set", help="Replace PROJECT's channels; none clears them.")
    channels_set.add_argument("identity", metavar="PROJECT")
    channels_set.add_argument("channel", nargs="*", help="Channel ID, #name or link; Matrix room ID, alias or link.")
    channels_set.set_defaults(call=lambda args: Call("PUT", f"/api/projects/{args.identity}/channel-routes",
                                                     body={"channels": args.channel}))
    channels_remove = channels_sub.add_parser("remove", help="Drop one channel's route, whichever project holds it.")
    channels_remove.add_argument("channel")
    channels_remove.set_defaults(call=lambda args: Call("DELETE", "/api/channel-routes", params={"channel": args.channel}))

    requests = sub.add_parser("requests", help="Source-bound conversation requests.")
    requests_sub = requests.add_subparsers(dest="requests_command")
    requests_list = requests_sub.add_parser("list")
    requests_list.set_defaults(call=lambda _args: Call("GET", "/api/assistant/requests"))
    requests_reply = requests_sub.add_parser("reply")
    requests_reply.add_argument("identity")
    requests_reply.add_argument("text")
    requests_reply.set_defaults(call=lambda args: Call("POST", f"/api/assistant/requests/{args.identity}/reply",
                                                      body={"text": _text(args.text)}))
    requests_park = requests_sub.add_parser("park", help="Operator-only: release independent work, retaining an uncertain reply or action.")
    requests_park.add_argument("identity")
    requests_park.add_argument("reason")
    requests_park.set_defaults(call=lambda args: Call("POST", f"/api/assistant/requests/{args.identity}/park",
                                                     body={"reason": _text(args.reason)}))
    requests_release = requests_sub.add_parser("release", help="Operator-only: release a blocked request with no uncertain effects.")
    requests_release.add_argument("identity")
    requests_release.add_argument("reason")
    requests_release.set_defaults(call=lambda args: Call("POST", f"/api/assistant/requests/{args.identity}/release",
                                                        body={"reason": _text(args.reason)}))

    status = sub.add_parser(
        "status",
        help="The fleet view: every run this orchestrator tracks (GET /api/state).",
    )
    status.set_defaults(call=_call_status)

    health = sub.add_parser(
        "health", help="Is the daemon alive, is the mirror there (GET /api/health)."
    )
    health.set_defaults(call=_call_health)

    options = sub.add_parser(
        "spawn-options",
        help=(
            "Taskdefs, presets and provider models this host can see — "
            "suggestions, not a vocabulary (GET /api/spawn-options)."
        ),
    )
    options.add_argument("--target", help="The spawn being composed, if you have one.")
    options.add_argument("--repo-url", dest="repo_url", help="Likewise.")
    options.set_defaults(call=_call_spawn_options)

    spawn = sub.add_parser(
        "spawn",
        help=(
            "Start a worker session (POST /api/sessions). Pass --title: an "
            "untitled run is one the operator has to identify from a slug."
        ),
    )
    spawn.add_argument("taskdef", help="Which taskdef the session runs.")
    spawn.add_argument("target", help="What it runs against (an issue, an MR).")
    spawn.add_argument(
        "--repo-url", dest="repo_url", help="Overrides the host default."
    )
    spawn.add_argument(
        "--target-thread", dest="targets", action="append",
        help="Slack or matrix thread permalink to connect (repeatable).",
    )
    spawn.add_argument(
        "--reference-thread", dest="references", action="append", metavar="PERMALINK[|TITLE]",
        help=(
            "A thread the run should know about without being connected to it "
            "(repeatable). It is told once and reads or posts it with "
            "`lmer-signal read` / `post --thread`."
        ),
    )
    spawn.add_argument("--preset", help="A preset name from spawn-options.")
    spawn.add_argument("--agents", help="Fan-out spec for --agents.")
    spawn.add_argument("--harness", help="claude, codex, pi — whatever the host has.")
    spawn.add_argument("--model", help="Model override.")
    spawn.add_argument(
        "--effort", type=str.lower, choices=EFFORT_LEVELS, help="Reasoning effort override.",
    )
    spawn.add_argument("--ports", type=int, help="How many ports to publish.")
    spawn.add_argument(
        "--slot",
        help=(
            "A free service slot to occupy, by name (see `status`). The slot "
            "supplies its own preset, so this and --preset are exclusive."
        ),
    )
    spawn.add_argument(
        "--title",
        help="The run's label in the fleet view, in the operator's words.",
    )
    spawn.add_argument("--description", help="A longer note about the run.")
    delegation = spawn.add_mutually_exclusive_group()
    delegation.add_argument(
        "--supervisor-scopes", dest="supervisor_scopes", metavar="SCOPES",
        help=(
            "This run's delegation to the assistant, instead of the project's setting: "
            "a comma list of answer, confirm, steer, scope, lifecycle ('' for none). "
            "The assistant's own credential may only narrow it."
        ),
    )
    delegation.add_argument(
        "--supervisor-authority", dest="supervisor_authority", choices=supervisor_scopes.LEGACY_LEVELS,
        help="Deprecated alias of --supervisor-scopes: a #594 level, read as its scopes.",
    )
    spawn.set_defaults(call=_call_spawn)

    send = sub.add_parser(
        "send",
        help=(
            "Send a message to a live session on its bus; the agent sees it "
            f"tagged [{assistant_display_name()}] for workers, or [peer UL message] for an explicitly "
            "addressed peer UL. Peer sends require --ref, remain native and never mirror to external threads "
            "(POST /api/sessions/{id}/comms)."
        ),
    )
    send.add_argument("session", help="Session id.")
    send.add_argument("--ref", help="Stable peer-send reference; reuse only for an identical retry. Required across projects.")
    send.add_argument("--generation", type=int, help="Expected peer UL generation; stale addresses are refused, never retargeted.")
    send.add_argument(
        "--scope", metavar="SCOPES",
        help=(
            "What this message asks the worker to accept on the operator's behalf: a comma list of "
            "answer, confirm, steer, scope, lifecycle. Each must be granted, or the send is refused. "
            "Without it the message is informational and approves nothing."
        ),
    )
    _add_text(send, "What to say.")
    send.add_argument(
        "--no-newline",
        action="store_true",
        help=(
            "Type without submitting, as raw keystrokes (POST /api/sessions/{id}/input) "
            "— not a message, nothing else sees it."
        ),
    )
    send.add_argument(
        "--now",
        action="store_true",
        help=(
            "Deliver it at once where the harness can, instead of after the running turn. "
            "The reply's send_now.accepted says only that the supervisor took the request; "
            "a note on the bus says whether anything was pressed (docs/SEND-NOW.md). "
            "Needs steer from the assistant."
        ),
    )
    send.set_defaults(call=_call_send)

    send_now = sub.add_parser(
        "send-now",
        help=(
            "Deliver the message queued in a busy session's harness now, if its screen shows one "
            "queued; otherwise a 409 says why not. Needs steer from the assistant "
            "(POST /api/sessions/{id}/send-now; docs/SEND-NOW.md)."
        ),
    )
    send_now.add_argument("session", help="Session id.")
    send_now.set_defaults(call=_call_send_now)

    peers = sub.add_parser("peers", help="Project UL metadata, explicit standing-order reads and native send receipts.")
    peer_verbs = peers.add_subparsers(dest="peer_action")
    peer_list = peer_verbs.add_parser("list", help="Discover peer names, current UL sessions/generations and connected thread links.")
    peer_list.set_defaults(call=_call_peers)
    peer_orders = peer_verbs.add_parser("orders", help="Read bounded peer standing orders for a human-directed task; adapt relevant material only.")
    peer_orders.add_argument("project", help="Peer project ID from peers list.")
    peer_orders.add_argument("--purpose", required=True, help="Human-requested task requiring this explicit read.")
    peer_orders.add_argument("--offset", type=int)
    peer_orders.add_argument("--limit", type=int, help="Characters to read, 1-4000 (default 2000).")
    peer_orders.set_defaults(call=_call_peers)
    peer_receipt = peer_verbs.add_parser("receipt", help="Inspect this project's original peer-send result without resending.")
    peer_receipt.add_argument("ref")
    peer_receipt.set_defaults(call=_call_peers)

    command = sub.add_parser(
        "command",
        help=(
            "Run a harness slash command in a live session, e.g. /followup "
            "(POST /api/sessions/{id}/comms with kind=command)."
        ),
    )
    command.add_argument("session", help="Session id.")
    _add_text(command, "The command, starting with /.")
    command.set_defaults(call=_call_command)

    comms = sub.add_parser(
        "comms",
        help="One session's conversation on its bus (GET /api/sessions/{id}/comms).",
    )
    comms.add_argument("session", help="Session id.")
    comms.add_argument("--since", type=int, help="Only records after this sequence number.")
    comms.add_argument("--timeout", type=float, help="Long-poll this many seconds for the next record (max 30).")
    comms.set_defaults(call=_call_comms)

    feed = sub.add_parser(
        "feed",
        help="The fleet-wide comms feed (GET /api/comms/feed).",
    )
    feed.add_argument("--since", type=int, help="Only events after this cursor.")
    feed.add_argument("--timeout", type=float, help="Long-poll this many seconds (max 30).")
    feed.add_argument("--session", help="Only this session's records.")
    feed.set_defaults(call=_call_feed)

    log = sub.add_parser(
        "log",
        help=(
            "A session's raw scrollback, base64 as the route returns it, and it "
            "outlives the session (GET /api/sessions/{id}/log)."
        ),
    )
    log.add_argument("session", help="Session id.")
    log.add_argument(
        "--offset", type=int, help="Byte offset; negative reads the tail."
    )
    log.add_argument("--limit", type=int, help="How many bytes.")
    log.add_argument(
        "--source",
        help=(
            "host or container, to read one of the two logs by name instead of "
            "whichever is the log of record."
        ),
    )
    log.set_defaults(call=_call_log)

    messages = sub.add_parser(
        "messages",
        help=(
            "A run's conversation, normalised and readable, across every session "
            "of the run (GET /api/sessions/{id}/messages)."
        ),
    )
    messages.add_argument("session", help="Session id.")
    messages.add_argument(
        "--since", type=int, help="Cursor; negative reads the tail."
    )
    messages.add_argument("--limit", type=int, help="How many messages.")
    messages.set_defaults(call=_call_messages)

    questions = sub.add_parser(
        "questions",
        help=(
            "One live session's ask channel: what it asked, what is still waiting "
            "(GET /api/sessions/{id}/ask)."
        ),
    )
    questions.add_argument("session", help="Session id.")
    questions.set_defaults(call=_call_questions)

    answer = sub.add_parser(
        "answer",
        help=(
            "Answer a question a session is STILL RUNNING and waiting on; nothing "
            "is spawned (POST /api/sessions/{id}/ask/{qid}/answer). For a run that "
            "stopped on its question, that is `runs answer`."
        ),
    )
    answer.add_argument("session", help="Session id.")
    answer.add_argument(
        "question",
        help=(
            "Question id, from `questions` (000003), or a full bus id from "
            "`comms` (<bus-session>/000003), which is answered on the bus."
        ),
    )
    _add_text(answer, "The answer, unless --option names it.", optional=True)
    answer.add_argument(
        "--option", type=int, metavar="N",
        help=(
            "Answer by picking one of the question's options: N is 1-based into "
            "the `options` array `questions` prints, in the order it prints "
            "them. The session is handed the option's text. Not combinable with "
            "the text argument. A number typed as the answer text is never read "
            "as an option."
        ),
    )
    answer.set_defaults(call=_call_answer)

    wind_down = sub.add_parser(
        "wind-down",
        help=(
            "Ask a session's agent to commit, push, report and end itself. 202: "
            "nothing has ended yet (POST /api/sessions/{id}/wind-down)."
        ),
    )
    wind_down.add_argument("session", help="Session id.")
    wind_down.add_argument("--note", help="One clause riding on the end of the prompt.")
    wind_down.set_defaults(call=_call_wind_down)

    thread = sub.add_parser(
        "thread",
        help=(
            "Read or post one Slack or matrix thread by permalink, connecting "
            "nothing to it (/api/comms/thread)."
        ),
    )
    thread_sub = thread.add_subparsers(dest="subcommand", metavar="SUBCOMMAND")
    thread_read = thread_sub.add_parser(
        "read", help="Print a thread's most recent messages.",
    )
    thread_read.add_argument("permalink", help="Thread permalink.")
    thread_read.add_argument(
        "--limit", type=int, help="How many of the most recent messages (default 20).",
    )
    thread_read.set_defaults(call=_call_thread_read)
    thread_post = thread_sub.add_parser(
        "post",
        help=(
            "Post once into a thread. The post is attributed to this credential "
            f"— `{assistant_display_name()}` or `operator` — not to anything in the text."
        ),
    )
    thread_post.add_argument("permalink", help="Thread permalink.")
    thread_post.add_argument("text", help="What to post; `-` reads it from stdin.")
    thread_post.set_defaults(call=_call_thread_post)

    threads = sub.add_parser(
        "threads",
        help=(
            "The chat threads a running session is mirrored into: open one, "
            "connect one, disconnect one, or list them "
            "(/api/sessions/{id}/threads)."
        ),
    )
    threads_sub = threads.add_subparsers(dest="subcommand", metavar="SUBCOMMAND")
    threads_list = threads_sub.add_parser(
        "list", help="What this session is connected to, and whether each connector is running.",
    )
    threads_list.add_argument("session", help="Session id.")
    threads_list.set_defaults(call=_call_threads_list)
    threads_connect = threads_sub.add_parser(
        "connect",
        help=(
            "Connect this session to a Slack or matrix thread. The transport "
            "comes from the link; the daemon runs the connector."
        ),
    )
    threads_connect.add_argument("session", help="Session id.")
    threads_connect.add_argument("permalink", help="Thread permalink.")
    threads_connect.add_argument(
        "--open", action="store_true",
        help="Once grants decide, also relay posts from people without a grant, stamped authority=none.",
    )
    threads_connect.set_defaults(call=_call_threads_connect)
    threads_open = threads_sub.add_parser(
        "open",
        help=(
            "Open a new thread in a channel and connect this session to it. The "
            "bot must already be in the channel."
        ),
    )
    threads_open.add_argument("session", help="Session id.")
    threads_open.add_argument(
        "channel",
        help="Slack channel id or #name, or matrix room id or alias.",
    )
    threads_open.add_argument(
        "--title",
        help="First line of the root message, in place of the run's own title.",
    )
    threads_open.set_defaults(call=_call_threads_open)
    threads_disconnect = threads_sub.add_parser(
        "disconnect", help="Stop mirroring one thread. The thread is told.",
    )
    threads_disconnect.add_argument("session", help="Session id.")
    # The id and not the permalink: a permalink is a URL, and a URL cannot be one
    # path segment — %2F is normalised back to a separator before the route is
    # matched, so it would 404. `threads list` is where the id comes from.
    threads_disconnect.add_argument("thread", help="Thread id, as `threads list` reports it.")
    threads_disconnect.set_defaults(call=_call_threads_disconnect)
    threads_recover = threads_sub.add_parser(
        "recover", help="Inspect or recover a pending send in the host connector state.",
    )
    threads_recover.add_argument("session", help="Session id.")
    threads_recover.add_argument("thread", help="Thread id from threads list.")
    threads_recover.add_argument("action", choices=("inspect", "receipt", "retry", "clear"))
    threads_recover.add_argument("--operation", help="Exact pending operation id from inspect.")
    threads_recover.add_argument("--remote-ref", help="Receipt to verify against the remote thread.")
    threads_recover.add_argument("--acknowledge-duplicate", action="store_true",
                                 help="Required for clear: the selected send may be duplicated.")
    threads_recover.add_argument("--reason", help="Required for clear: why the marker is being removed.")
    threads_recover.set_defaults(call=_call_threads_recover)
    threads_references = threads_sub.add_parser(
        "references",
        help="The threads this run has been pointed at, connected to none of them.",
    )
    threads_references.add_argument("session", help="Session id.")
    threads_references.set_defaults(call=_call_threads_references)
    threads_reference = threads_sub.add_parser(
        "reference",
        help=(
            "Point this run at a thread: it is told once, and reads or posts it "
            "with `lmer-signal read` / `post --thread`. Nothing is connected."
        ),
    )
    threads_reference.add_argument("session", help="Session id.")
    threads_reference.add_argument("permalink", help="Thread permalink.")
    threads_reference.add_argument("--title", help="What this thread is, in one line.")
    threads_reference.set_defaults(call=_call_threads_reference)
    threads_unreference = threads_sub.add_parser(
        "unreference", help="Drop one reference. The run is not told.",
    )
    threads_unreference.add_argument("session", help="Session id.")
    threads_unreference.add_argument(
        "reference", help="Reference id, as `threads references` reports it.",
    )
    threads_unreference.set_defaults(call=_call_threads_unreference)
    threads_release = threads_sub.add_parser(
        "release",
        help=(
            "Give up this project's claim on a thread a mention gave it; with --to, "
            "hand it to another project as a new request. Refused while a session "
            "holds the thread (POST /api/threads/release)."
        ),
    )
    threads_release.add_argument("permalink", help="Thread permalink.")
    threads_release.add_argument("--to", metavar="PROJECT", help="Project id or name to hand the thread to.")
    threads_release.add_argument("--reason", help="Why; required for the operator.")
    threads_release.set_defaults(call=_call_threads_release)

    exit_p = sub.add_parser(
        "exit",
        help=(
            "End a session now, by signal. Whatever it had not pushed is gone "
            "(POST /api/sessions/{id}/exit)."
        ),
    )
    exit_p.add_argument("session", help="Session id.")
    exit_p.set_defaults(call=_call_exit)

    me = sub.add_parser(
        "me",
        help=(
            "You, as the orchestrator sees you — including `pending`, the only "
            "way to ask whether anything is waiting without taking it "
            "(GET /api/assistant)."
        ),
    )
    me.set_defaults(call=_call_me)

    _add_runs(sub)
    _add_time(sub)
    orders = _add_pair(
        sub, "orders",
        "Standing orders: the permanent document (get|set) and temporary orders (list|add|edit|rm).",
        _call_orders_get, _call_orders_set,
        set_help=(
            "Replace the whole document — there is no append, so re-read it "
            "first and post it with your change folded in."
        ),
        set_label="The whole document.",
    )
    _add_temporary_orders(orders)
    _add_pair(
        sub, "handoff",
        "The note one incarnation leaves the next (/api/assistant/handoff).",
        _call_handoff_get, _call_handoff_set,
        set_help="Write it: what is in flight, what you promised, what you await.",
        set_label="The note.",
    )

    pending = sub.add_parser(
        "pending",
        help="The digests the daemon spooled for you (/api/assistant/pending).",
    )
    pending_sub = pending.add_subparsers(dest="subcommand", metavar="SUBCOMMAND")
    # Only `take`, because the route is only a take. The non-consuming read is
    # `me`, and offering a read-looking name here would invite the mistake the
    # route's own docstring is about: draining the spool to see whether it is
    # empty. Named rather than implied for the same reason.
    take = pending_sub.add_parser(
        "take",
        help=(
            "TAKE them: handed over and cleared in one call, so act on what you "
            "get. The count alone is on `me` (POST /api/assistant/pending)."
        ),
    )
    take.set_defaults(call=_call_pending_take)

    task = sub.add_parser(
        "task",
        help=(
            "The operator task list: things the operator needs to do that block "
            "nothing (/api/assistant/tasks). Clearing one tells you via a digest."
        ),
    )
    task_verbs = task.add_subparsers(dest="task_action", metavar="SUBCOMMAND")
    task_list = task_verbs.add_parser("list", help="The open tasks, merge-ready first (GET /api/assistant/tasks).")
    task_list.set_defaults(call=_call_task)
    task_add = task_verbs.add_parser("add", help="File a task (POST /api/assistant/tasks).")
    task_add.add_argument("title", help="One line, at most 120 characters.")
    task_update = task_verbs.add_parser("update", help="Change a task (PATCH /api/assistant/tasks/{id}).")
    task_update.add_argument("id", help="Task id from task list (t-…).")
    task_update.add_argument("--title", help="A new title.")
    for verb in (task_add, task_update):
        verb.add_argument("--kind", choices=TASK_KINDS)
        verb.add_argument("--state", help="One line of current status, e.g. 'reviewed · green · no threads open'.")
        verb.add_argument("--run", help="The run key the task is for; the operator's time on it is credited "
                                        "there. It is stored and shown as the run's canonical key; a run the "
                                        "project does not track is refused (400). Empty clears it on update.")
        source = verb.add_mutually_exclusive_group()
        source.add_argument("--description", help="Markdown body; '-' reads stdin.")
        source.add_argument("--description-file", help="Read the markdown body from this file.")
        verb.set_defaults(call=_call_task)
    task_done = task_verbs.add_parser(
        "done", help="Withdraw a task you filed once it no longer applies (DELETE /api/assistant/tasks/{id}).",
    )
    task_done.add_argument("id", help="Task id from task list (t-…).")
    task_done.set_defaults(call=_call_task)

    # The only verb carrying a `description` as well as a `help`: argparse shows
    # `help` in the parent's listing and `description` in `rotate --help`, and the
    # fact that the call does not return has to reach whichever one an agent read.
    rotate = sub.add_parser(
        "rotate",
        description=_ROTATE_HELP,
        help=_ROTATE_HELP,
    )
    # Exclusive rather than one silently winning: the two name the same field,
    # and a note that was quietly ignored is discovered by the successor.
    note = rotate.add_mutually_exclusive_group()
    note.add_argument(
        "--handoff",
        help=(
            "The note your successor is told. '-' reads it from stdin, which is "
            "what to use for anything multi-line or containing backticks, $ or "
            "quotes. Omit it to carry forward the note already recorded."
        ),
    )
    note.add_argument(
        "--handoff-file",
        help="Read the note from this file instead of the command line.",
    )
    rotate.set_defaults(call=_call_rotate)

    return parser


def _add_pair(
    sub, name: str, help_text: str, getter, setter, *, set_help: str, set_label: str
):
    """A ``get``/``set`` pair, spelled as the two routes it is.

    Not one command that posts when a flag is present: which of two routes to call
    is the sort of thing this CLI must not decide, and a document written because
    an agent passed the wrong flag is unrecoverable — the POST replaces everything.
    """
    parser = sub.add_parser(name, help=help_text)
    pair = parser.add_subparsers(dest="subcommand", metavar="SUBCOMMAND")
    read = pair.add_parser("get", help="Read it.")
    read.set_defaults(call=getter)
    write = pair.add_parser("set", help=set_help)
    _add_text(write, set_label)
    write.set_defaults(call=setter)
    return pair


def _add_temporary_orders(verbs) -> None:
    """``orders list|add|edit|rm``: temporary orders, beside the permanent ``get|set`` (issue 448)."""
    listed = verbs.add_parser("list", help="Every temporary order here, in force or not "
                                           "(GET /api/assistant/instructions/temporary).")
    listed.set_defaults(call=_call_orders_temporary)
    add = verbs.add_parser("add", help="Add a temporary order (POST /api/assistant/instructions/temporary). "
                                       "Confirm its title and wording with the operator first.")
    add.add_argument("--title", required=True, help="A few words, at most 80 characters.")
    _add_text(add, "The rule, at most 1000 characters.")
    edit = verbs.add_parser("edit", help="Change one (PATCH /api/assistant/instructions/temporary/{id}); "
                                         "a stale --version is refused, so re-read with list first.")
    edit.add_argument("id", help="The order's id, from orders list.")
    edit.add_argument("--title", help="A new title.")
    _add_text(edit, "New text for the rule.", optional=True)
    for verb in (add, edit):
        until = verb.add_mutually_exclusive_group()
        until.add_argument("--until", dest="expires_at", help="When it stops applying: an ISO-8601 time "
                                                              "with a timezone, or a date (end of that day, UTC).")
        if verb is edit:
            until.add_argument("--no-until", action="store_true", help="Clear the date; an inactive order "
                                                                       "comes back into force.")
        reach = verb.add_mutually_exclusive_group()
        reach.add_argument("--all-projects", action="store_const", const="all", dest="scope",
                           help="For every project's assistant on this host.")
        if verb is edit:
            reach.add_argument("--this-project", action="store_const", const="project", dest="scope",
                               help="Back to this project only.")
        verb.set_defaults(call=_call_orders_temporary)
    remove = verbs.add_parser("rm", help="Delete one (DELETE /api/assistant/instructions/temporary/{id}).")
    remove.add_argument("id", help="The order's id, from orders list.")
    for verb in (edit, remove):
        verb.add_argument("--version", type=int, required=True, help="The version orders list showed.")
    remove.set_defaults(call=_call_orders_temporary)


def _add_runs(sub) -> None:
    """The run-keyed routes. Nested under ``runs`` because their subject is a run.

    Which is also what keeps the two answer verbs apart at the command line: this
    one is ``runs answer`` and starts a container, the top-level ``answer`` drops a
    reply into a directory a live session is polling. Confusing them is the one
    mistake the API's own index calls out, and a shared prefix would have made
    them neighbours in a completion list.
    """
    runs = sub.add_parser("runs", help="Runs this orchestrator tracks (/api/runs/*).")
    runs_sub = runs.add_subparsers(dest="subcommand", metavar="SUBCOMMAND")

    candidates = runs_sub.add_parser(
        "candidates",
        help=(
            "Every run in the shared work repo, including other people's, each "
            "flagged tracked or not — the adopt picker, NOT the fleet view "
            "(GET /api/runs/candidates). The fleet view is `lmer-ctl status`."
        ),
    )
    candidates.set_defaults(call=_call_runs_candidates)

    adopt = runs_sub.add_parser(
        "adopt", help="Start tracking an existing run (POST /api/runs/adopt)."
    )
    _add_run_key(adopt)
    adopt.add_argument("--note", help="Why it was adopted.")
    adopt.set_defaults(call=_call_runs_adopt)

    forget = runs_sub.add_parser(
        "forget",
        help=(
            "Stop tracking a run and hide its dead sessions' cards; the registry "
            "entries and work-repo state are untouched (POST /api/runs/forget, "
            "or /api/sessions/ID/forget)."
        ),
    )
    forget.add_argument(
        "key", nargs="?",
        help="A run, as host/project/<slug|uid>. Omit it with --session.",
    )
    forget.add_argument(
        "--session",
        help="A session id, for a card whose host and project show as a dash "
             "(a session that never named a run).",
    )
    forget.set_defaults(call=_call_runs_forget)

    answer = runs_sub.add_parser(
        "answer",
        help=(
            "Answer a run that STOPPED on a question: this starts a fresh "
            "container carrying the answer (POST /api/runs/answer). For a session "
            "still running and waiting, that is `lmer-ctl answer`."
        ),
    )
    _add_run_key(answer)
    _add_text(answer, "The answer.")
    answer.add_argument("--slot")
    answer.add_argument("--home-revision", type=int)
    answer.add_argument("--confirm-project", action="store_true", default=None)
    answer.set_defaults(call=_call_runs_answer)

    resume = runs_sub.add_parser(
        "resume",
        help=(
            "Continue a tracked run by starting its next session "
            "(POST /api/runs/resume)."
        ),
    )
    _add_run_key(resume)
    resume.add_argument(
        "--taskdef",
        help="Defaults to the run's own; naming another starts a sibling run.",
    )
    resume.add_argument("--repo-url", dest="repo_url", help="If the run needs one.")
    resume.add_argument("--direction", help="What the next session should do.")
    resume.add_argument(
        "--session", dest="session_id",
        help="One launch of the run's group: a session dir's <session-id> or its "
             "full <session-id>--<name>. Defaults to the newest launch; an id "
             "that names none of them is refused with the list rather than "
             "resolved to a neighbouring record.",
    )
    resume.add_argument("--slot")
    resume.add_argument("--home-revision", type=int)
    resume.add_argument("--confirm-project", action="store_true", default=None)
    resume.set_defaults(call=_call_runs_resume)

    meta = runs_sub.add_parser(
        "meta",
        help=(
            "This orchestrator's title, description and issues for a run — "
            "platform state, never the work repo (/api/runs/meta)."
        ),
    )
    meta_sub = meta.add_subparsers(dest="leaf", metavar="get|set")
    meta_get = meta_sub.add_parser("get", help="Read them.")
    _add_run_key(meta_get)
    meta_get.set_defaults(call=_call_runs_meta_get)
    meta_set = meta_sub.add_parser(
        "set", help='Set them. An omitted field is left alone; "" clears it.'
    )
    _add_run_key(meta_set)
    meta_set.add_argument("--title", help="The label the fleet view shows.")
    meta_set.add_argument("--description", help="A longer note.")
    meta_set.add_argument(
        "--issue", dest="issues", action="append", metavar="URL",
        help="An issue or MR URL the run is about beyond its target; repeat for "
             "several. Replaces the run's list. Time entries list them, and the "
             "target (else the first of these) is the one their fields follow.",
    )
    meta_set.add_argument("--clear-issues", action="store_true",
                          help="Empty the run's issue list.")
    meta_set.set_defaults(call=_call_runs_meta_set)

    for verb, call, summary in (
        ("mute", _call_runs_mute,
         "Stop a run's routine records reaching the assistant; questions, "
         "milestones, the platform's own notices, crashes and complete still "
         "do (POST /api/runs/mute)."),
        ("unmute", _call_runs_unmute,
         "Undo mute, and any session mute of the run; nothing suppressed is "
         "replayed (POST /api/runs/unmute)."),
    ):
        parser = runs_sub.add_parser(verb, help=summary)
        parser.add_argument(
            "key", nargs="?",
            help="A run, as host/project/<slug|uid>. Omit it with --session.",
        )
        parser.add_argument(
            "--session",
            help="A session id, for a session with no tracked run (a chat run "
                 "with no identity). A tracked run's session mutes the run.",
        )
        parser.set_defaults(call=call)

    relations = runs_sub.add_parser(
        "relations",
        help=(
            "Runs this orchestrator considers related to this one; tracked: false "
            "is ordinary (GET /api/runs/relations)."
        ),
    )
    _add_run_key(relations)
    relations.set_defaults(call=_call_runs_relations)

    relate = runs_sub.add_parser(
        "relate",
        help=(
            "Tie two runs together so each is one tap from the other. Symmetric "
            "and unlabelled; neither need be tracked (POST /api/runs/relate)."
        ),
    )
    _add_run_key(relate)
    _add_run_key(relate, "other")
    relate.set_defaults(call=_call_runs_relate)

    unrelate = runs_sub.add_parser(
        "unrelate",
        help=(
            "Remove the relation, either order — one entry, so both directions go "
            "at once (POST /api/runs/unrelate)."
        ),
    )
    _add_run_key(unrelate)
    _add_run_key(unrelate, "other")
    unrelate.set_defaults(call=_call_runs_unrelate)


def _add_time(sub) -> None:
    """The time routes (issue #604). None takes a person: the daemon reads who
    asked from the request this credential is handling, or from ``--record``."""
    time_p = sub.add_parser(
        "time",
        help=(
            "Start, stop or check the time of the person who asked (/api/time/*). "
            "Never name the person: the daemon resolves who asked."
        ),
    )
    time_sub = time_p.add_subparsers(dest="subcommand", metavar="SUBCOMMAND")
    record_help = (
        "The bus record id (from `comms`) of the message that asked, when it is "
        "not the request you are handling. Must be on your own session."
    )

    status = time_sub.add_parser(
        "status",
        help=(
            "Their running timer, warnings and prompts, and the project's handler "
            "fields, client labels and recent values (GET /api/time/status)."
        ),
    )
    status.add_argument("--project", help="A project (workspace id) whose options to include.")
    status.add_argument("--record", help=record_help)
    status.set_defaults(call=_call_time_status)

    start = time_sub.add_parser(
        "start",
        help=(
            "Start their time by hand (POST /api/time/start). Refused, naming "
            "`missing`, until every required handler field has a value."
        ),
    )
    start.add_argument("--project", help="The project's workspace id (optional with --prompt).")
    start.add_argument(
        "--prompt", type=int, metavar="ID",
        help="Answer a prompt from time status: its values are remembered for the "
             "prompt's issue or run, and its time starts (#665).",
    )
    start.add_argument("--client", help="Client label; a new one is added to the project.")
    start.add_argument("--title", help="What the time is for.")
    start.add_argument(
        "--field", dest="fields", action="append", metavar="KEY=VALUE",
        help="A handler field value, e.g. --field task_id=abc123 (repeatable).",
    )
    start.add_argument("--record", help=record_help)
    start.set_defaults(call=_call_time_start)

    stop = time_sub.add_parser(
        "stop",
        help="Stop their time by hand; a pause follows only when time_pause_hours is set"
             " (POST /api/time/stop).",
    )
    stop.add_argument("--project", help="Only if the running timer is on this project.")
    stop.add_argument("--record", help=record_help)
    stop.set_defaults(call=_call_time_stop)

    away = time_sub.add_parser(
        "away",
        help=("Hold their running entry while they work away from lmer, so it does not go idle "
              "and no new one starts; with nothing running it starts one held "
              "(POST /api/time/away)."),
    )
    away.add_argument("--note", required=True, help="What they are doing, e.g. 'reviewing PRs'.")
    away.add_argument("--for", dest="length", required=True, choices=tuple(_HOLD_LENGTHS),
                      help="How long at most; the time counts up to it, and the idle grace runs from there.")
    away.add_argument("--project", help="The project, needed when nothing is running.")
    away.add_argument("--client", help="When nothing is running: the new entry's client label.")
    away.add_argument("--title", help="When nothing is running: the new entry's title.")
    away.add_argument("--field", dest="fields", action="append", metavar="KEY=VALUE",
                      help="When nothing is running: a handler field; repeatable.")
    away.add_argument("--record", help=record_help)
    away.set_defaults(call=_call_time_away)

    back = time_sub.add_parser(
        "back", help="End their hold now; the entry carries on (DELETE /api/time/away).",
    )
    back.add_argument("--project", help="Only if the running timer is on this project.")
    back.add_argument("--record", help=record_help)
    back.set_defaults(call=_call_time_back)

    set_p = time_sub.add_parser(
        "set",
        help=(
            "Change the running timer's title, client or handler fields "
            "(PATCH /api/time/current). An empty value clears it."
        ),
    )
    set_p.add_argument("--title", help="What the time is for.")
    set_p.add_argument("--client", help="Client label; a new one is added to the project.")
    set_p.add_argument(
        "--field", dest="fields", action="append", metavar="KEY=VALUE",
        help="A handler field value, e.g. --field task_id=abc123 (repeatable).",
    )
    set_p.add_argument("--record", help=record_help)
    set_p.set_defaults(call=_call_time_set)

    auto = time_sub.add_parser(
        "auto",
        help=(
            "Turn their automatic tracking on or off; off stays until turned on, "
            "and manual start and stop still work (PUT /api/time/auto)."
        ),
    )
    auto.add_argument("state", choices=("on", "off"))
    auto.add_argument("--record", help=record_help)
    auto.set_defaults(call=_call_time_auto)

    entries = time_sub.add_parser(
        "entries",
        help=(
            "Their entries, newest first, with each one's stage and ledger "
            "status (GET /api/time/entries)."
        ),
    )
    entries.add_argument("--from", dest="since", metavar="DATE", help="YYYY-MM-DD or a timestamp.")
    entries.add_argument("--to", dest="until", metavar="DATE", help="YYYY-MM-DD (inclusive) or a timestamp.")
    entries.add_argument("--project", help="Project key or workspace id.")
    entries.add_argument("--client", help="Client label.")
    entries.add_argument("--handler", help="Handler name.")
    entries.add_argument(
        "--status",
        help="running, in_outbox, kept_locally, written, synced, held or pending.",
    )
    entries.add_argument("--record", help=record_help)
    entries.set_defaults(call=_call_time_entries)

    settings = time_sub.add_parser(
        "settings",
        help="The person registry, the time_tracking switch and the platform-wide "
             "time defaults, each with its source (GET /api/time/settings).",
    )
    settings.set_defaults(call=_call_time_settings)

    person = time_sub.add_parser(
        "person",
        help="Edit the person registry: the operator credential only "
             "(/api/time/people). An assistant lists the person it talks to with `time me`.",
    )
    person_sub = person.add_subparsers(dest="person_action", metavar="ACTION")
    for action, summary in (("add", "List a new person."), ("set", "Change a listed person.")):
        parser = person_sub.add_parser(action, help=summary)
        parser.add_argument("key", help="The person key: a slug, the directory under timesheet.d/.")
        parser.add_argument("--name", help="Display name.")
        parser.add_argument("--slack", action="append", metavar="USER_ID",
                            help="A Slack user id (repeatable; replaces the list).")
        parser.add_argument("--matrix", action="append", metavar="MXID",
                            help="A Matrix id, @user:server (repeatable; replaces the list).")
        tracking = parser.add_mutually_exclusive_group()
        tracking.add_argument("--track", dest="track_time", action="store_const", const=True, default=None,
                              help="Track this person's time." + (
                                  " A new person is not tracked unless this is given (the first one is)."
                                  if action == "add" else ""))
        tracking.add_argument("--no-track", dest="track_time", action="store_const", const=False,
                              help="Keep this person out of time tracking on this platform.")
        if action == "set":
            parser.add_argument("--add", action="append", metavar="IDENTITY",
                                help="Add slack:<id> or matrix:<mxid>, moving it from whoever had it.")
            parser.add_argument("--clear-slack", action="store_true", help="Remove every Slack id.")
            parser.add_argument("--clear-matrix", action="store_true", help="Remove every Matrix id.")
            parser.set_defaults(call=_call_time_person_set)
        else:
            parser.set_defaults(call=_call_time_person_add)
    remove = person_sub.add_parser("remove", help="Remove a person; a default_person naming them is cleared.")
    remove.add_argument("key")
    remove.set_defaults(call=_call_time_person_remove)

    defaults = time_sub.add_parser(
        "defaults",
        help="The platform-wide time settings: the operator credential only (PATCH /api/time/defaults).",
    )
    defaults_sub = defaults.add_subparsers(dest="defaults_action", metavar="ACTION")
    defaults_set = defaults_sub.add_parser("set", help="Change them; an empty value clears one.")
    defaults_set.add_argument("--tracking", choices=("on", "off"), help="The time_tracking switch.")
    defaults_set.add_argument("--count-actions", choices=("on", "off"),
                              help="Whether actions in the control UI count as activity, besides messages.")
    defaults_set.add_argument("--default-person", metavar="KEY",
                              help="The person the operator credential acts for.")
    for flag, unit in (("idle-grace-minutes", "minutes"), ("min-entry-seconds", "seconds"),
                       ("pause-hours", "hours"), ("title-max-age-days", "days"),
                       ("sweep-seconds", "seconds")):
        defaults_set.add_argument(f"--{flag}", metavar=unit.upper())
    defaults_set.add_argument("--writer-name", help="The timesheet writer's commit author name.")
    defaults_set.add_argument("--writer-email", help="The timesheet writer's commit author email.")
    defaults_set.set_defaults(call=_call_time_defaults_set)

    me = time_sub.add_parser(
        "me",
        help="List the person who asked under --key, or rename them with --name "
             "(POST /api/time/me). Their Slack or Matrix id comes from the request, never a flag.",
    )
    me.add_argument("--key", help="The person key to list them under (a new one).")
    me.add_argument("--name", help="Their display name.")
    me.add_argument("--record", help=record_help)
    me.set_defaults(call=_call_time_me)

    project = time_sub.add_parser(
        "project",
        help="A project's time settings (PATCH /api/time/project); an assistant sets only its own.",
    )
    project_sub = project.add_subparsers(dest="project_action", metavar="ACTION")
    project_set = project_sub.add_parser("set", help="Change them; an empty value clears one.")
    project_set.add_argument("--project", help="The workspace id (an assistant's own by default).")
    project_set.add_argument("--handler", help="The tracking handler; empty is the built-in timesheet.")
    project_set.add_argument("--client", dest="clients", action="append", metavar="LABEL",
                             help="A client label (repeatable; replaces the list, the first is the default).")
    project_set.add_argument("--clear-clients", action="store_true", help="Remove every client label.")
    project_set.add_argument("--idle-grace-minutes", metavar="MINUTES",
                             help="This project's idle grace; empty inherits the platform's.")
    project_set.add_argument("--key", help="The project key entries are filed under.")
    project_set.set_defaults(call=_call_time_project_set)

    handler = time_sub.add_parser(
        "handler",
        help="Check a handler definition with the daemon's own parser before pushing it.",
    )
    handler_sub = handler.add_subparsers(dest="handler_action", metavar="ACTION")
    check = handler_sub.add_parser("check", help="POST /api/time/handlers/check; the name is the file's stem.")
    check.add_argument("file", help="The YAML file, e.g. /work/timesheet.d/.handlers/board.yaml.")
    check.set_defaults(call=_call_time_handler_check)


def main(argv: Optional[Sequence[str]] = None, *, transport=None) -> int:
    """Parse, issue the verb's requests, print the last reply. Returns the exit code.

    One request for every verb but ``rotate``, which is two and says why
    (:func:`_call_rotate`). A sequence stops at the first refusal, so the reply
    printed is either the last call's or the one that declined.

    *transport* is the injectable HTTP seam — see :func:`lmer_platform.client.request`.
    """
    parser = create_parser()
    args = parser.parse_args(argv)
    if getattr(args, "call", None) is None:
        # A group named without its verb (``runs``, ``orders``) parses fine and
        # means nothing, so it gets the usage it would have got from argparse if
        # subparsers could be required per group.
        parser.print_usage(sys.stderr)
        print(
            "lmer-ctl: name a command — `lmer-ctl --help` lists them, and "
            "GET /api is the authority on what this daemon serves.",
            file=sys.stderr,
        )
        return EXIT_FAILURE

    try:
        endpoint = resolve_endpoint()
        calls = args.call(args)
        if isinstance(calls, Call):
            calls = [calls]
        for index, call in enumerate(calls):
            headers = {}
            if args.workspace_id:
                headers["X-Lmer-Workspace-ID"] = args.workspace_id
            if args.request_id:
                headers["X-Lmer-Request-ID"] = args.request_id
            def send(call=call, headers=headers):
                return _request(
                    endpoint, call, timeout=args.timeout, transport=transport,
                    **({"headers": headers} if headers else {}),
                )
            extra = None
            if call.method != "GET":
                codes = (PROJECT_OPERATION_BUSY,)
                if call.method == "POST" and call.path == "/api/sessions":
                    codes += (THREAD_CHECK_RATE_LIMITED,)
                response, attempts, elapsed = _resending_rate_limited(send, codes)
                if attempts > 1:
                    extra = {"attempts": attempts, "elapsed_seconds": round(elapsed, 1)}
            else:
                response = send()
            if call.method == "POST" and call.path == "/api/comms/thread" and 200 <= response.status_code < 300:
                payload = _payload(response.text)
                posted = payload.get("posted") if isinstance(payload, dict) else None
                if isinstance(posted, dict):
                    routing_receipts.record("post", posted.get("ref"))
            # A verb made of several calls stops at the first refusal and reports
            # it, rather than pressing on with a step whose precondition the
            # daemon just declined. The last call's reply is the verb's reply.
            if index < len(calls) - 1 and not 200 <= response.status_code < 300:
                break
    except CtlError as exc:
        print(json.dumps({"error": exc.error, "detail": str(exc)}), file=sys.stderr)
        return EXIT_FAILURE
    return _emit(
        response, endpoint,
        late_fails=call.path.endswith("/comms") and (call.body or {}).get("kind") == "answer",
        extra=extra,
    )


if __name__ == "__main__":
    sys.exit(main())
