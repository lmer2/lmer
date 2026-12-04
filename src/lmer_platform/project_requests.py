"""Durable, single-destination Slack and Matrix requests and reply receipts."""
from dataclasses import replace
from contextvars import ContextVar
import hashlib
import json
import re

from lmer_cli import person_scopes, thread_access, thread_posts
from lmer_cli.comms import assistant_display_name
from lmer_cli.threads import ThreadError, parse_thread
from . import assistant, channel_routes, grants, project_context as scope, project_threads, projects, session_threads, store
from .transcripts import scrub_credentials
from . import assistant_conversation

CHOICE = re.compile(r"\bproject\s+([a-f0-9]{64})\s+([a-z0-9][a-z0-9-]{0,63})\s*$")
_ACTION = ContextVar("request_action", default=None)
OWNERSHIP_CHANGED = (
    "The request's thread ownership changed. Take pending to release it safely, "
    "or use the operator's Release blocked request control. Keep completed action receipts; "
    "ask for a new request in the source thread instead of repeating completed work."
)
#: How many requests :func:`listing` returns, newest first.
_LISTING_LIMIT = 200
#: The state of a request whose sender's grants do not reach its project (#754).
REFUSED = "refused"
MENTION, DM_REPLY = "mention", "dm"


#: The thread release route: it settles the bound request itself, so receipts and rechecks skip it.
THREAD_RELEASE = "/api/threads/release"
#: Fields tied to one destination — what :func:`_queue` adds, and a DM reply's parent session.
_QUEUED_FIELDS = ("workspace_id", "request_id", "instruction", "actions", "handoff", "parent", "person", "scopes",
                  "choices")
_BOUND = "SELECT request_id FROM request_context WHERE project_id=?"
_NEXT_OPEN = ("SELECT id FROM requests WHERE project_id=? AND state IN "
              "('queued','delivered','reply_sending','reply_uncertain') "
              "AND id NOT IN (SELECT request_id FROM request_parking) ORDER BY rowid LIMIT 1")


def preflight():
    action = _ACTION.get()
    if action is not None and action["effect"] is None:
        with projects.database() as db:
            db.execute("UPDATE request_actions SET state='prepared' WHERE id=?", (action["id"],))
        action["effect"] = False


def effect():
    # deferred: cycle — lmer_platform.project_api imports this module at top
    from . import project_api

    action = _ACTION.get()
    if action is not None:
        project_api.recheck()
        with projects.database() as db:
            db.execute("UPDATE request_actions SET state='sending' WHERE id=?", (action["id"],))
        action["effect"] = True


def acting_request():
    """The conversation request the current action serves, or ``None``."""
    action = _ACTION.get()
    return action["row"] if action is not None else None


def refused_before_effect():
    action = _ACTION.get()
    if action is not None:
        with projects.database() as db:
            db.execute("UPDATE request_actions SET state='refused' WHERE id=?", (action["id"],))
        action["effect"] = False


def active(workspace_id):
    """The project's bound request, binding the oldest open one when none is."""
    # Decided on a reader first (#744): only a bind needs the write lock, and
    # the write transaction decides again so two callers cannot bind two requests.
    with projects.reader() as db:
        db.execute("BEGIN")
        row = db.execute(_BOUND, (workspace_id,)).fetchone()
        if row:
            return row[0]
        if not db.execute(_NEXT_OPEN, (workspace_id,)).fetchone():
            return None
    with projects.database() as db:
        row = db.execute(_BOUND, (workspace_id,)).fetchone()
        if not row:
            row = db.execute(_NEXT_OPEN, (workspace_id,)).fetchone()
            if row:
                db.execute("INSERT INTO request_context VALUES (?,?)", (workspace_id, row[0]))
        return row[0] if row else None


def bound(workspace_id):
    """The request the project's credential is bound to, without binding one as :func:`active` does."""
    # A pure read: no write lock (#561), as the request binding reaches it.
    with projects.reader() as db:
        row = db.execute("SELECT request_id FROM request_context WHERE project_id=?", (workspace_id,)).fetchone()
    return row[0] if row else None


def _decode(row):
    if row is None:
        return None
    result = dict(row)
    for field in ("payload", "ownership"):
        result[field] = json.loads(result[field])
    # ``None`` for a request admitted before grants were active: no scopes were
    # recorded and none are enforced. ``[]`` is a refused request.
    scopes = result.get("scopes")
    result["scopes"] = json.loads(scopes) if scopes is not None else None
    return result


def get(identity):
    # A pure read: no write lock (#561). The request binding calls it, directly
    # and through authorize(), for every request that carries a request id.
    with projects.reader() as db:
        row = db.execute("SELECT * FROM requests WHERE id=?", (identity,)).fetchone()
    if row is None:
        raise projects.ProjectError("This conversation request does not exist.", status=404)
    return _decode(row)


def listing(workspace_id=None, *, include_refused=False):
    """The latest requests; refused ones only in the operator's view (#754)."""
    with projects.reader() as db:
        db.execute("BEGIN")
        # Filtered before the limit: a burst of refused mentions must not push a
        # live request out of the assistant's view.
        where = "" if include_refused else "WHERE state<>'refused' "
        rows = [_decode(row) for row in db.execute(f"SELECT * FROM requests {where}ORDER BY rowid DESC LIMIT ?",
                                                 (_LISTING_LIMIT,))]
        for row in rows:
            parked = db.execute("SELECT at,by,reason FROM request_parking WHERE request_id=?", (row["id"],)).fetchone()
            row["parking"] = dict(parked) if parked else None
            row["actions"] = [dict(action) for action in db.execute(
                "SELECT method,path,state,error FROM request_actions WHERE request_id=? ORDER BY rowid", (row["id"],))]
    result = []
    for row in rows:
        if workspace_id is not None and row["project_id"] != workspace_id:
            continue
        row["recovery"] = recovery(row)
        row["parkable"] = not row["parking"] and _parkable(row)
        if row["recovery"]:
            row["error"] = row["recovery"]["reason"]
        result.append({**{key: value for key, value in row.items() if key not in ("payload", "ownership", "reply")},
                       "permalink": row["payload"].get("permalink")})
    return result


def _current(row):
    payload = row["payload"]
    return project_threads.ownership(payload["permalink"], payload.get("parent"))


def park(identity, reason, *, workspace_id):
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 2000:
        raise projects.ProjectError("Parking needs a reason of 1–2000 characters.")
    with projects.operation():
        row = get(identity)
        if row["project_id"] != workspace_id:
            raise projects.ProjectError("This request belongs to another project.", code="project_changed", status=409)
        projects.get(workspace_id, active=True)
        if not _parkable(row):
            raise projects.ProjectError("Only an uncertain reply, or a delivered request with an uncertain action, "
                                        "can be parked.", status=409)
        with projects.database() as db:
            db.execute("INSERT OR IGNORE INTO request_parking VALUES (?,?,?,?)",
                       (identity, store.utc_now_iso(), "operator", scrub_credentials(reason.strip())))
            db.execute("DELETE FROM request_context WHERE project_id=? AND request_id=?", (workspace_id, identity))
            parked = dict(db.execute("SELECT at,by,reason FROM request_parking WHERE request_id=?", (identity,)).fetchone())
    return {"request_id": identity, "workspace_id": workspace_id, "state": row["state"], "parking": parked}


def _parkable(row):
    # Queued too: recover() re-queues a delivered request for the next assistant generation.
    if row["state"] in ("reply_sending", "reply_uncertain"):
        return True
    if row["state"] not in ("queued", "delivered") or row["generation"] is None:
        return False
    return bool(_uncertain_actions(row["id"]))


def _uncertain_actions(identity):
    with projects.reader() as db:
        return [dict(action) for action in db.execute(
            "SELECT method,path,state FROM request_actions WHERE request_id=? AND state IN ('sending','uncertain')",
            (identity,))]


def _uncertain_effect(row):
    """An uncertain reply or action. Unlike :func:`_uncertain`, a source-thread notice does not count."""
    return row["state"] in ("reply_sending", "reply_uncertain") or bool(_uncertain_actions(row["id"]))


def _parked(identity):
    with projects.reader() as db:
        return db.execute("SELECT 1 FROM request_parking WHERE request_id=?", (identity,)).fetchone() is not None


def authorize(identity, workspace_id):
    row = get(identity)
    if row["project_id"] != workspace_id:
        raise projects.ProjectError("This request belongs to another project.", code="project_changed", status=409)
    if row["state"] == REFUSED:
        raise projects.ProjectError("This request was refused: its sender's grants do not reach this project.",
                                    code="request_refused", status=403)
    if row["state"] in ("choice", "invalid", "choice_reply") or row["ownership"] != _current(row):
        with projects.database() as db:
            db.execute("UPDATE requests SET error=? WHERE id=?", (OWNERSHIP_CHANGED, identity))
        raise projects.ProjectError(OWNERSHIP_CHANGED,
                                   code="request_ownership_changed", status=409)
    projects.get(workspace_id, active=True)
    return row


def _uncertain(row):
    return row["prompt_state"] in ("sending", "uncertain") or _uncertain_effect(row)


def recovery(row):
    """Describe safe recovery without claiming that any reply or action happened."""
    if row["state"] not in ("queued", "delivered", "invalid"):
        return None
    if row["state"] != "invalid" and row["ownership"] == _current(row):
        return None
    uncertain = _uncertain(row)
    with projects.reader() as db:
        bound = db.execute("SELECT 1 FROM request_context WHERE request_id=?", (row["id"],)).fetchone()
    released = row["state"] == "invalid" and not bound
    return {"code": "request_ownership_changed", "reason": row["error"] or OWNERSHIP_CHANGED,
            "release_allowed": not uncertain and not released, "released": released,
            "instruction": ("Request released; no reply sent. Completed action receipts are retained." if released else
                            "Inspect the uncertain send or action outcome before recovery. It will not be repeated automatically."
                            if uncertain else "Take pending or release this blocked request. No action or reply will be replayed.")}


def _release(row, reason):
    with projects.database() as db:
        _close(db, row, reason)


def _close(db, row, reason):
    db.execute("UPDATE requests SET state='invalid',error=? WHERE id=?", (reason, row["id"]))
    db.execute("DELETE FROM request_context WHERE project_id=? AND request_id=?", (row["project_id"], row["id"]))
    raw = db.execute("SELECT assistant_state FROM projects WHERE id=?", (row["project_id"],)).fetchone()
    state = assistant.AssistantState.from_dict(json.loads(raw[0]), memo_spool=row["project_id"])
    retained = tuple(note for note in state.pending if not (
        note.kind == "conversation_request" and (note.data or {}).get("request_id") == row["id"]))
    state = replace(state, pending=retained, pending_since=retained[0].at if retained else None)
    db.execute("UPDATE projects SET assistant_state=? WHERE id=?", (json.dumps(state.to_dict()), row["project_id"]))


def release(identity, reason, *, workspace_id):
    """Operator recovery for a known invalid request, preserving every receipt."""
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 2000:
        raise projects.ProjectError("Release needs a reason of 1–2000 characters.")
    with projects.operation():
        row = get(identity)
        if row["project_id"] != workspace_id:
            raise projects.ProjectError("This request belongs to another project.", code="project_changed", status=409)
        decision = recovery(row)
        if decision and decision["released"]:
            return {"request_id": identity, "workspace_id": workspace_id, "state": "invalid", "released": True}
        if not decision or not decision["release_allowed"]:
            raise projects.ProjectError("Only a blocked request with no uncertain effects can be released.", status=409)
        _release(row, decision["reason"])
        store.append_event("request_released", data={"request_id": identity, "workspace_id": workspace_id,
                                                    "reason": scrub_credentials(reason.strip()), "by": "operator"})
    return {"request_id": identity, "workspace_id": workspace_id, "state": "invalid", "released": True}


def attach_spawned(component, session_id, targets):
    """Capture only the source ownership added by this request's actual spawn."""
    action = _ACTION.get()
    row = action["row"] if action and action["path"] == "/api/sessions" and action["method"] == "POST" else None
    before = _current(row) if row else None
    owner = project_threads.session_owner(session_id) if row else None
    records = component.adopt_launch_targets(session_id, targets, by="operator")
    if (not row or before != row["ownership"] or not owner or owner["project_id"] != row["project_id"]
            or not any(project_threads.key(record["permalink"]) == project_threads.key(row["payload"]["permalink"])
                       for record in records)):
        return records
    if any(item["owner"] == owner["owner"] for item in before):
        return records
    expected = sorted(before + [owner], key=lambda item: item["owner"])
    if _current(row) == expected:
        action["attachment"] = {"session_id": session_id, "before": before, "after": expected, "owner": owner}
    return records


def _completed_attachment(action):
    attachment = action.get("attachment")
    row = action["row"]
    if not attachment or project_threads.session_owner(attachment["session_id"]) != attachment["owner"]:
        return None
    state = projects.get(row["project_id"])["assistant_state"]
    if (state.get("session_id") != row["generation"] or _current(row) != attachment["after"]
            or get(row["id"])["ownership"] != attachment["before"]):
        return None
    return attachment


def _queue(db, row, project_id, ownership):
    payload = {**row["payload"], "workspace_id": project_id, "request_id": row["id"]}
    scopes = row.get("scopes")
    if scopes is not None:
        # The stamp in the form workers read (#754): who asked, and what the
        # platform lets them ask for. Only this opening tag counts.
        tag = f"{payload['source']['channel']} · {row['person']} · authority={person_scopes.stamp(scopes)}"
        payload["person"], payload["scopes"] = row["person"], list(scopes)
    else:
        tag = f"{payload['source']['channel']} · {payload['sender']}"
    payload["instruction"] = (
        f"[{tag}] Handle this request only in project {project_id}. "
        f"Use lmer-ctl --request-id {row['id']} for actions. Reply with "
        f"lmer-ctl requests reply {row['id']} TEXT; its destination is the original thread. "
        "On an ownership refusal, take pending to release safely before unrelated work or handoff/rotation. "
        "Do not redirect or repeat a completed action; request fresh instructions in the source thread."
    )
    handoff = payload.get("handoff")
    if handoff:
        payload["instruction"] += (f" Project {handoff['from_project_name']} handed this thread to you"
                                   + (f": {handoff['reason']}." if handoff.get("reason") else "."))
        if handoff.get("uncertain_actions"):
            payload["instruction"] += (" Its outcome is unknown for the actions in handoff.uncertain_actions; "
                                       "check with the operator before repeating any of them.")
    payload["instruction"] += " Your credential is bound to this request until it is answered and you take pending again."
    payload["actions"] = [dict(action) for action in db.execute(
        "SELECT method,path,state,result,error FROM request_actions WHERE request_id=?", (row["id"],))]
    if payload["actions"]:
        payload["instruction"] += " Existing action receipts are attached. Do not repeat completed or uncertain actions."
    raw = db.execute("SELECT assistant_state FROM projects WHERE id=?", (project_id,)).fetchone()
    state = assistant.AssistantState.from_dict(json.loads(raw[0]), memo_spool=project_id)
    note = assistant.PendingNote(at=store.utc_now_iso(), kind="conversation_request",
                                 note="A conversation request is waiting for its owning project.",
                                 data=payload)
    state = replace(state, pending=(*state.pending, note), pending_since=state.pending_since or note.at,
                    pending_seq=state.pending_seq + (not state.pending))
    db.execute("UPDATE projects SET assistant_state=? WHERE id=?", (json.dumps(state.to_dict()), project_id))
    db.execute("UPDATE requests SET state='queued',project_id=?,ownership=?,payload=? WHERE id=?",
               (project_id, json.dumps(ownership), json.dumps(payload), row["id"]))


def _reply_source(row, text, client=None, *, poster=None, speaker=None):
    payload = row["payload"]
    if client is None:
        ref, client, _ = thread_access.resolve_thread(payload["permalink"])
    line = thread_posts.speaker_line(speaker, slack_markup=row["transport"] == "slack")
    footer = scrub_credentials(line) or None
    if row["transport"] == "slack":
        ts = client.post_message(row["conversation"], row["root"], text, footer=footer)
        if poster is not None:
            thread_posts.record(row["conversation"], ts, poster)
        return ts
    return client.send_thread_text(row["conversation"], row["root"], text,
                                   extra=thread_posts.matrix_content(poster), footer=footer)


def _reply_as_assistant(row, text, client=None):
    """The project's assistant answering in the source thread, tagged and
    stamped like its ``lmer-ctl thread post`` (#574, #427)."""
    label = session_threads.assistant_label(row["project_id"])
    return _reply_source(row, text, client, poster=thread_posts.Poster.for_platform(label),
                         speaker=session_threads.on_this_host(label))


def _notice(row, text, client=None):
    with projects.database() as db:
        changed = db.execute("UPDATE requests SET prompt_state='sending' WHERE id=? AND prompt_state IS NULL",
                             (row["id"],)).rowcount
    if not changed:
        return
    try:
        _reply_source(row, text, client)
    except Exception as exc:
        with projects.database() as db:
            db.execute("UPDATE requests SET prompt_state='uncertain',error=? WHERE id=?",
                       (f"Source-thread notice outcome is unknown: {scrub_credentials(str(exc))}", row["id"]))
        raise ThreadError("The source-thread notice outcome is unknown; inspect its request record before retrying.", status=502) from exc
    with projects.database() as db:
        db.execute("UPDATE requests SET prompt_state='sent' WHERE id=?", (row["id"],))


def _named_projects(text):
    names = {project["name"].casefold(): project for project in projects.listing()}
    return [(names[text[:end.start()].casefold()], text[end.end():])
            for end in re.finditer(r"\s+|$", text) if text[:end.start()].casefold() in names]


def admit(identity, payload, client, *, access=None):
    """Queue a conversation request for its project.

    *access* is ``{"person", "kind"}`` once grants are active (#754): the
    request is admitted only when the person's grants give scopes in the
    project it lands in, and carries those scopes; otherwise it is stored
    ``refused``. ``None`` admits as before grants, recording no scopes.
    """
    with projects.operation(), assistant._LOCK:
        if access is None and grants.active():
            # Prepared before the first grant was saved: admitting it unscoped
            # now would let it past enforcement. The ingress replays it.
            raise ThreadError("Grants became active while this request was prepared; it will be retried.",
                              status=503)
        with projects.database() as db:
            existing = _decode(db.execute("SELECT * FROM requests WHERE id=?", (identity,)).fetchone())
        if existing:
            _pending_notice(existing, client)
            return {"status": "duplicate", "request_id": identity, "state": existing["state"],
                    "workspace_id": existing["project_id"], "error": existing["error"]}
        selection = CHOICE.search(payload["message"]["text"])
        ownership = project_threads.ownership(payload["permalink"], payload.get("parent"))
        owners = {row["project_id"] for row in ownership}
        selected = next(iter(owners)) if len(owners) == 1 else None
        row = {"id": identity, "transport": payload["source"]["channel"], "conversation": payload["conversation"],
               "root": payload["root"], "sender": payload["sender"], "payload": assistant._scrubbed_data(payload),
               "ownership": ownership, "person": access["person"] if access else None}
        if selection:
            original = get(selection[1])
            if ((original["transport"], original["conversation"], original["root"], original["sender"]) !=
                    (row["transport"], row["conversation"], row["root"], row["sender"])):
                raise projects.ProjectError("Choose the project in the original request's thread, as its author.", status=409)
            if original["state"] != "choice":
                return {"status": "duplicate", "request_id": original["id"], "state": original["state"]}
            selected = selection[2]
            projects.get(selected, active=True)
            if access is not None:
                scopes = _access_scopes(access, original, selected)
                if not scopes:
                    # The original stays a choice: they may still pick a project they reach.
                    with projects.database() as db:
                        _insert(db, {**row, "payload": _without_content(row["payload"]), "scopes": ()}, REFUSED, selected)
                    return _refuse_request(identity, access, client)
                original["person"], original["scopes"] = access["person"], list(scopes)
            ownership = _current(original)
            if not ownership:
                project_threads.choose_unbound(original["payload"]["permalink"], selected)
                ownership = _current(original)
            with projects.database() as db:
                _insert(db, row, "choice_reply", selected)
                if access is not None:
                    db.execute("UPDATE requests SET person=?,scopes=? WHERE id=?",
                               (original["person"], json.dumps(original["scopes"]), original["id"]))
                _queue(db, original, selected, ownership)
            return _accepted(original["id"], selected, original["payload"]["permalink"])
        text = row["payload"]["message"]["text"].lstrip()
        routed = None
        matches = _named_projects(text) if payload["entry"] == "mention" else []
        if len(matches) > 1:
            selected = None
            row["error"] = "The leading text matches more than one project name. Choose the intended project."
        elif matches:
            project, remainder = matches[0]
            if owners and project["id"] not in owners:
                selected = None
                row["error"] = "The named project does not own this thread. Use a new thread for that project."
            else:
                selected = project["id"]
                message = row["payload"]["message"]
                message.setdefault("original_text", message["text"])
                message["text"] = remainder
        elif not owners and payload["entry"] == "mention":
            routed = channel_routes.project_for(row["transport"], row["conversation"])
            selected = routed or projects.GENERAL
        state = "choice"
        if not selected and access is not None:
            # A choice prompt names projects: only those this person reaches from
            # here, and none at all is the wrong-place line instead.
            reachable = [project["id"] for project in projects.listing(archived=False)
                         if _access_scopes(access, row, project["id"])]
            if reachable:
                row["payload"]["choices"] = reachable
            else:
                state = REFUSED
        if selected and access is not None:
            # Decided before ownership is claimed below: a refused request must
            # not take the thread for a project its sender cannot reach.
            row["scopes"] = _access_scopes(access, row, selected)
            if not row["scopes"]:
                state = REFUSED
        if selected and state != REFUSED:
            project = projects.get(selected)
            if project["archived"]:
                state = "invalid"
                row["error"] = (f"This channel is mapped to project {project['name']}, which is archived; "
                                "restore it or remap the channel before sending a new request." if routed else
                                f"Project {project['name']} is archived; restore it before sending a new request.")
            elif not ownership:
                project_threads.choose_unbound(payload["permalink"], selected)
                ownership = _current(row)
                row["ownership"] = ownership
        if state == REFUSED:
            row["payload"] = _without_content(row["payload"])
        with projects.database() as db:
            _insert(db, row, state, selected)
            if selected and state not in ("invalid", REFUSED):
                _queue(db, row, selected, ownership)
        if state == REFUSED:
            return _refuse_request(identity, access, client)
        if state == "invalid":
            _pending_notice(get(identity), client)
            return {"status": "project_unavailable", "request_id": identity, "workspace_id": selected,
                    "state": state, "error": row["error"]}
        if selected:
            result = _accepted(identity, selected, payload["permalink"])
            _pending_notice(get(identity), client)
            return result
        _pending_notice(get(identity), client)
        return {"status": "project_required", "request_id": identity, "state": "choice", "permalink": payload["permalink"]}


def _pending_notice(row, client):
    if row["prompt_state"] is not None:
        return
    if row["state"] == "choice":
        allowed = row["payload"].get("choices")
        options = "\n".join(f"{project['name']}: {project['id']}" for project in projects.listing(archived=False)
                            if allowed is None or project["id"] in allowed)
        reason = "This thread has conflicting project ownership." if row["ownership"] else "This request has no project ownership."
        _notice(row, (row["error"] or reason) +
                "\nChoose a project for this request. Mention the bot in this thread with:\n"
                f"project {row['id']} PROJECT_ID\n{options}", client)
    elif (row["state"] == "invalid" and row["error"] and row["generation"] is None
          and row["ownership"] == _current(row)):
        _notice(row, row["error"], client)
    elif row["state"] == "queued":
        status = projects.status(row["project_id"])
        if status["lifecycle"] != "running":
            name = projects.get(row["project_id"])["name"]
            _notice(row, f"Request {row['id']} retained for {name}; its assistant is {status['lifecycle']}. "
                    "Start or retry that project's assistant in the platform to continue.", client)


def _insert(db, row, state, selected):
    scopes = row.get("scopes")
    db.execute("INSERT INTO requests (id,transport,conversation,root,sender,payload,state,project_id,ownership,error,"
               "person,scopes) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
               (row["id"], row["transport"], row["conversation"], row["root"], row["sender"],
                json.dumps(row["payload"]), state, selected, json.dumps(row["ownership"]), row.get("error"),
                row.get("person"), json.dumps(list(scopes)) if scopes is not None else None))


def _access_scopes(access, row, project_id):
    """The scopes *access*'s person holds for *row* admitted to *project_id*."""
    if access["kind"] == DM_REPLY:
        return grants.scopes_in(access["person"], project_id)
    return grants.scopes_for(access["person"], row["transport"], row["conversation"], project_id)


def _place_label(label, transport):
    return f"<#{label}>" if transport == "slack" and re.fullmatch(r"[CG][A-Z0-9]{6,}", label) else label


def _refusal_text(access, transport):
    """The one line a mention from outside the person's places gets (spec Q7)."""
    places = [_place_label(label, transport) for label in grants.places_of(access["person"])]
    if not places:
        return "Your access does not reach this request here."
    where = " and ".join([", ".join(places[:-1]), places[-1]] if len(places) > 1 else places)
    return f"Your access does not reach this request here. You can reach {assistant_display_name()} in {where}."


def _without_content(payload):
    """A refused request's payload, ids only: the text and backlog of a place the
    sender holds no grant for are not kept."""
    message = {key: value for key, value in (payload.get("message") or {}).items()
               if key not in ("text", "original_text")}
    return {**payload, "message": {**message, "text": ""}, "backlog": []}


def _refuse_request(identity, access, client):
    """Close out a refused request: one line in the thread for a mention, silence for a DM reply."""
    row = get(identity)
    if access["kind"] == MENTION:
        _notice(row, _refusal_text(access, row["transport"]), client)
    return {"status": REFUSED, "reason": "no_scope_here", "request_id": identity,
            "workspace_id": row["project_id"]}


def recover(project_id):
    with projects.operation(), scope.bound(project_id), assistant._LOCK:
        session = assistant.read_state().session_id
        if not session:
            return
        with projects.database() as db:
            rows = [_decode(row) for row in db.execute(
                "SELECT * FROM requests WHERE project_id=? AND state='delivered' AND generation<>? "
                "AND id NOT IN (SELECT request_id FROM request_parking)",
                (project_id, session))]
            for row in rows:
                _queue(db, row, project_id, row["ownership"])


def action(binding, perform):
    # deferred: import cost — fastapi (~230 ms) and starlette (~40 ms) load only when an action builds a response
    from fastapi.encoders import jsonable_encoder
    from starlette.responses import JSONResponse, Response

    row = authorize(binding["request_id"], binding["workspace_id"])
    body = {key: value for key, value in binding["body"].items() if key not in ("request_id", "workspace_id")}
    identity = hashlib.sha256(json.dumps([row["id"], binding["method"], binding["path"], body],
                                        sort_keys=True).encode()).hexdigest()
    legacy = []
    for metadata in ({}, {"workspace_id": row["project_id"]}, {"request_id": row["id"]},
                     {"workspace_id": row["project_id"], "request_id": row["id"]}):
        legacy.append(hashlib.sha256(json.dumps([row["id"], binding["method"], binding["path"], {**body, **metadata}],
                                                sort_keys=True).encode()).hexdigest())
    with projects.database() as db:
        previous = db.execute("SELECT * FROM request_actions WHERE id IN (?,?,?,?) "
                              "ORDER BY CASE WHEN state IN ('refused','prepared') THEN 1 ELSE 0 END LIMIT 1", legacy).fetchone()
        if previous:
            if previous["state"] == "complete":
                receipt = json.loads(previous["result"])
                return JSONResponse(receipt["body"], status_code=receipt["status"])
            if previous["state"] not in ("refused", "prepared"):
                raise projects.ProjectError("This action's outcome is uncertain. Inspect it before issuing new work.",
                                            code="action_outcome_uncertain", status=409)
        if row["state"] != "delivered":
            raise projects.ProjectError("Take the request before acting on it; completed requests cannot act again.", status=409)
        db.execute("DELETE FROM request_actions WHERE id=?", (identity,))
        db.execute("INSERT INTO request_actions (id,request_id,method,path,state) VALUES (?,?,?,?,'sending')",
                   (identity, row["id"], binding["method"], binding["path"]))
    outcome = {"id": identity, "effect": None, "row": row, "method": binding["method"], "path": binding["path"]}
    token = _ACTION.set(outcome)
    try:
        result = perform()
        receipt = {"status": result.status_code if isinstance(result, Response) else binding["success_status"],
                   "body": json.loads(result.body) if isinstance(result, Response) else jsonable_encoder(result)}
    except Exception as exc:
        with projects.database() as db:
            db.execute("UPDATE request_actions SET state=?,error=? WHERE id=?",
                       ("refused" if outcome["effect"] is False else "uncertain", scrub_credentials(str(exc)), identity))
        raise
    finally:
        _ACTION.reset(token)
    attachment = _completed_attachment(outcome)
    if attachment:
        receipt["ownership_transition"] = attachment
    with projects.database() as db:
        db.execute("UPDATE request_actions SET state='complete',result=? WHERE id=?", (json.dumps(receipt), identity))
        if attachment:
            db.execute("UPDATE requests SET ownership=?,error=NULL WHERE id=?", (json.dumps(attachment["after"]), row["id"]))
    return result


def _accepted(identity, selected, permalink):
    status = projects.status(selected)
    return {"status": "accepted", "request_id": identity, "workspace_id": selected, "session": status["session_id"],
            "lifecycle": status["lifecycle"], "permalink": permalink}


def drain(state):
    project_id = scope.current()
    current = active(project_id)
    unavailable = None
    row = get(current) if current else None
    if row and row["state"] in ("queued", "delivered", "invalid"):
        decision = recovery(row)
        if decision and decision["release_allowed"]:
            _release(row, decision["reason"])
            unavailable = row["id"]
            current = None
    if current and row["state"] == "replied":
        with projects.database() as db:
            db.execute("DELETE FROM request_context WHERE project_id=?", (project_id,))
        current = None
    decisions, notes = [], []
    if unavailable:
        notes.append(_unavailable(row, decision["reason"]))
    retained = []
    for note in state.pending:
        identity = (note.data or {}).get("request_id") if note.kind == "conversation_request" else None
        if not identity:
            notes.append(note.to_dict())
            continue
        row = get(identity)
        if identity == unavailable or _parked(identity):
            continue
        if unavailable:
            retained.append(note)
            continue
        if current and identity != current:
            retained.append(note)
            continue
        if row["state"] not in ("queued", "invalid"):
            continue
        try:
            authorize(identity, project_id)
        except projects.ProjectError as exc:
            if _uncertain(row):
                retained.append(note)
                continue
            decisions.append(("invalid", str(exc), identity))
            notes.append(_unavailable(row, str(exc)))
            if current == identity:
                current = None
        else:
            current = identity
            decisions.append(("delivered", None, identity))
            notes.append(note.to_dict())
    with projects.database() as db:
        for status, error, identity in decisions:
            db.execute("UPDATE requests SET state=?,error=?,generation=? WHERE id=?",
                       (status, error, state.session_id, identity))
        if current:
            db.execute("INSERT OR REPLACE INTO request_context VALUES (?,?)", (project_id, current))
        else:
            db.execute("DELETE FROM request_context WHERE project_id=?", (project_id,))
        cleared = replace(state, pending=tuple(retained), pending_since=retained[0].at if retained else None,
                          **assistant.ended_episode(state))
        db.execute("UPDATE projects SET assistant_state=? WHERE id=?", (json.dumps(cleared.to_dict()), project_id))
    return notes


def _unavailable(row, reason):
    with projects.reader() as db:
        receipts = [dict(action) for action in db.execute(
            "SELECT method,path,state,result,error FROM request_actions WHERE request_id=?", (row["id"],))]
    return {"at": store.utc_now_iso(), "kind": "request_unavailable", "note": reason,
            "data": {"request_id": row["id"], "permalink": row["payload"]["permalink"], "workspace_id": row["project_id"],
                     "actions": receipts, "reply_sent": False, "released": True}}


def reply(identity, text, *, workspace_id, session_id):
    # deferred: cycle — lmer_platform.project_api imports this module at top
    from . import project_api

    if not isinstance(text, str) or not text.strip() or len(text) > 20000:
        raise projects.ProjectError("A reply needs 1–20000 characters.")
    with projects.operation():
        row = authorize(identity, workspace_id)
        if row["state"] == "replied":
            return {"request_id": identity, "duplicate": True, "posted": json.loads(row["reply"])}
        if row["state"] != "delivered":
            raise projects.ProjectError("This request is not awaiting a reply, or a previous reply outcome is unknown.", status=409)
        target, client, _ = thread_access.resolve_thread(row["payload"]["permalink"])
        private = assistant_conversation.private_thread(target, client)
        project_api.recheck()
        authorize(identity, workspace_id)
        with projects.database() as db:
            db.execute("UPDATE requests SET state='reply_sending' WHERE id=?", (identity,))
        try:
            ref = _reply_as_assistant(row, text, client)
        except Exception as exc:
            with projects.database() as db:
                db.execute("UPDATE requests SET state='reply_uncertain',error=? WHERE id=?",
                           (scrub_credentials(str(exc)), identity))
            raise ThreadError("The source-thread reply outcome is unknown; it will not be sent again automatically.", status=502) from exc
        posted = {"ref": ref, "permalink": row["payload"]["permalink"]}
        with projects.database() as db:
            db.execute("UPDATE requests SET state='replied',reply=?,error=NULL WHERE id=?", (json.dumps(posted), identity))
        with scope.bound(workspace_id):
            recorded = f"🔒 direct reply sent — {len(text)} characters, body not recorded" if private else text
            assistant_conversation.record(recorded, kind="reply", thread=row["payload"]["permalink"], session_id=session_id)
        return {"request_id": identity, "posted": posted}


def _for_thread(thread, workspace_id):
    """*workspace_id*'s requests for a thread, newest first."""
    with projects.reader() as db:
        rows = [_decode(row) for row in db.execute(
            "SELECT * FROM requests WHERE project_id=? AND state NOT IN ('choice','choice_reply','refused') "
            "ORDER BY rowid DESC",
            (workspace_id,))]
    return [row for row in rows if project_threads.key(row["payload"]["permalink"]) == thread]


def _handoff_target(value, source_id):
    if not isinstance(value, str) or not value.strip():
        raise projects.ProjectError("Name the project to hand the thread to.")
    wanted = value.strip()
    listed = projects.listing()
    match = (next((project for project in listed if project["id"] == wanted), None)
             or next((project for project in listed if project["name"].casefold() == wanted.casefold()), None))
    if not match:
        raise projects.ProjectError(f"No project is named or identified as {wanted!r}.", status=404)
    if match["id"] == source_id:
        raise projects.ProjectError("A thread cannot be handed to the project releasing it.")
    return projects.get(match["id"], active=True)


def _handoff_payload(old, permalink, source, reason, by, uncertain):
    if old:
        payload = {key: value for key, value in old["payload"].items() if key not in _QUEUED_FIELDS}
    else:
        ref = parse_thread(permalink)
        conversation, root = ref.registry_key()
        payload = {"source": {"channel": ref.channel}, "conversation": conversation, "root": root,
                   "sender": f"project {source['name']}", "permalink": permalink, "entry": "handoff",
                   "message": {"text": f"Read the thread with lmer-ctl thread read {permalink}."}}
    payload["handoff"] = {"from_project": source["id"], "from_project_name": source["name"],
                          "from_request": old["id"] if old else None, "reason": reason, "by": by}
    if uncertain:
        payload["handoff"]["uncertain_actions"] = uncertain
    return payload


def _handoff_ids(base, workspace_id, target_id):
    """The newest existing id of this source → target handoff, and the next unused one.

    Chained rather than fixed, so a thread handed back and handed on again gets a
    new request instead of matching the first one.
    """
    previous, index = None, 0
    with projects.reader() as db:
        db.execute("BEGIN")
        while True:
            identity = hashlib.sha256(json.dumps([base, workspace_id, "handoff", target_id, index]).encode()).hexdigest()
            if not db.execute("SELECT 1 FROM requests WHERE id=?", (identity,)).fetchone():
                return previous, identity
            previous, index = identity, index + 1


def _handoff_access(source, target, by):
    """``(person, scopes)`` a handoff carries into *target*, or ``None`` for unscoped (#754).

    *source* is the request being served (else the thread's newest). A handoff
    never widens it: the person's scopes in the target, cut to what *source*
    already carried. With no person behind it, or a request from before grants,
    it is unscoped as before. One that would carry nothing is refused, unless the
    operator made it: then it is stamped ``authority=none`` and the target may only
    reply in the thread to say so.
    """
    if not grants.active() or source is None or source.get("scopes") is None or not source.get("person"):
        return None
    person = source["person"]
    scopes = tuple(name for name in grants.scopes_in(person, target["id"]) if name in source["scopes"])
    if not scopes and by != "operator":
        raise projects.ProjectError(
            f"{person} has no access in project {target['name']}, so this handoff was refused and changed "
            "nothing. The operator grants access in Platform settings.", code="handoff_refused", status=403)
    return person, scopes


def release_thread(permalink, *, workspace_id, to=None, reason=None, by="assistant", bound=None):
    """Give up *workspace_id*'s claim on a thread, optionally handing it to another project.

    *bound* is the assistant's active request, if any: only that request's own
    thread can be released while it is open.
    """
    if reason is not None and (not isinstance(reason, str) or len(reason) > 2000):
        raise projects.ProjectError("A release reason is at most 2000 characters.")
    reason = scrub_credentials(reason.strip()) if reason and reason.strip() else None
    if by == "operator" and not reason:
        raise projects.ProjectError("Releasing a thread needs a reason of 1–2000 characters.")
    if not isinstance(permalink, str):
        raise projects.ProjectError("Name the thread by its permalink.")
    thread = project_threads.key(permalink)
    with projects.operation(), assistant._LOCK:
        source = projects.get(workspace_id, active=True)
        if bound and project_threads.key(get(bound)["payload"]["permalink"]) != thread:
            raise projects.ProjectError("Finish the active conversation request before releasing another thread.",
                                        status=409)
        target = _handoff_target(to, workspace_id) if to is not None else None
        requests = _for_thread(thread, workspace_id)
        old = requests[0] if requests else None
        # The request a handoff carries on. Once grants are active it is the one
        # being served, and its person, scopes, message, sender and id all come
        # from it, never mixed with another requester's. Before grants nothing is
        # stamped, and the thread's newest request goes on as it always did.
        served = get(bound) if bound and grants.active() else old
        current = project_threads.ownership(permalink)
        claimed = any(row["project_id"] == workspace_id for row in current)
        unchanged = {"permalink": permalink, "workspace_id": workspace_id, "released": [],
                     "to": target["id"] if target else None, "duplicate": True}
        handoff_id = None
        if target:
            # Keyed on the thread's newest request, not the served one: the id names this
            # thread-to-target step, and a repeat after the first one cleared the
            # binding must still find it.
            previous_id, handoff_id = _handoff_ids(old["id"] if old else thread, workspace_id, target["id"])
            if previous_id and not claimed and {row["project_id"] for row in current} == {target["id"]}:
                return {**unchanged, "request_id": previous_id}
        if not claimed and not old:
            raise projects.ProjectError(
                f"Project {source['name']} holds no claim on this thread. "
                "A Slack reply link must be the thread's root link.", status=403)
        if not claimed and not target:
            with projects.database() as db:
                released_before = old and db.execute(
                    "SELECT 1 FROM request_actions WHERE request_id=? AND path=? AND state='complete'",
                    (old["id"], THREAD_RELEASE)).fetchone()
            if not released_before:
                raise projects.ProjectError(f"Project {source['name']} holds no claim on this thread.", status=403)
            return {**unchanged, "request_id": None}
        # Decided before anything changes, so a refusal leaves the thread where it is.
        carried = _handoff_access(served, target, by) if target else None
        owners = project_threads.releasable(permalink, workspace_id)
        note = f"Handed off to project {target['name']}." if target else "Thread released by its project."
        # Every open request on the thread, not only the newest: the assistant may be bound to an older one.
        # An uncertain source-thread notice does not keep a request open; closing it sends nothing.
        settled = [row for row in requests if row["state"] in ("queued", "delivered") and not _uncertain_effect(row)]
        closed_ids = {row["id"] for row in settled}
        uncertain = [{"request_id": row["id"], **action} for row in requests for action in _uncertain_actions(row["id"])]
        to_park = [row["id"] for row in requests if row["id"] not in closed_ids and _parkable(row)
                   and not _parked(row["id"])]
        previous = None
        if old:
            previous = {"request_id": old["id"], "state": "invalid" if old["id"] in closed_ids else old["state"],
                        "closed": old["id"] in closed_ids}
            if closed_ids - {old["id"]}:
                previous["also_closed"] = [row["id"] for row in settled if row["id"] != old["id"]]
            if to_park:
                previous["instruction"] = (
                    f"Uncertain effects keep {', '.join(to_park)} bound to this project's assistant. "
                    "Ask the operator to park each one: Platform settings, or "
                    + "; ".join(f"lmer-ctl --workspace-id {workspace_id} requests park {identity} REASON"
                                for identity in to_park) + ".")
        result = {"permalink": permalink, "workspace_id": workspace_id, "released": owners,
                  "to": target["id"] if target else None, "request_id": handoff_id, "previous": previous}
        with projects.database() as db:
            project_threads.drop(db, permalink, owners, target["id"] if target else None)
            for row in settled:
                _close(db, row, note)
            if old:
                body = {"permalink": permalink, "to": result["to"], "reason": reason}
                identity = hashlib.sha256(json.dumps([old["id"], "POST", THREAD_RELEASE, body],
                                                     sort_keys=True).encode()).hexdigest()
                db.execute("INSERT OR REPLACE INTO request_actions (id,request_id,method,path,state,result) "
                           "VALUES (?,?,?,?,'complete',?)", (identity, old["id"], "POST", THREAD_RELEASE,
                                                             json.dumps({"status": 200, "body": result})))
            if target:
                # Exactly what ownership() reads after drop(): releasable() refused any other owner.
                ownership = [{"owner": "choice", "project_id": target["id"], "run_key": None, "revision": None}]
                payload = _handoff_payload(served, permalink, source, reason, by, uncertain)
                row = {"id": handoff_id, "transport": payload["source"]["channel"],
                       "conversation": payload["conversation"], "root": payload["root"], "sender": payload["sender"],
                       "payload": payload, "ownership": ownership}
                if carried is not None:
                    row["person"], row["scopes"] = carried
                _insert(db, row, "queued", target["id"])
                _queue(db, row, target["id"], ownership)
        store.append_event("thread_released", data={**result, "reason": reason, "by": by})
    text = note + (f" Reason: {reason}" if reason else "")
    with scope.bound(workspace_id):
        assistant_conversation.record(f"{text} {permalink}", kind="thread_released")
    if target:
        with scope.bound(target["id"]):
            assistant_conversation.record(f"Project {source['name']} handed this thread to you as request "
                                          f"{handoff_id}. {permalink}" + (f" Reason: {reason}" if reason else ""),
                                          kind="thread_received")
    return result
