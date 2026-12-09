"""Request binding shared by HTTP actions and their threadpool execution."""
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from functools import wraps
import inspect

from fastapi.routing import APIRoute

from . import project_context as scope, projects
from . import peers, project_requests, assistant, config, registry, runs
from .inventory import row_waits_on_operator

_REQUEST = ContextVar("project_request", default=None)


def _is_harness_auth_path(path: str) -> bool:
    return path == "/api/harness-auth" or path.startswith("/api/harness-auth/")


class WorkspaceRoute(APIRoute):
    def __init__(self, path, endpoint, **kwargs):
        if not inspect.iscoroutinefunction(endpoint):
            original = endpoint
            success_status = kwargs.get("status_code") or 200

            @wraps(original)
            def endpoint(*args, **named):
                if not projects.enabled():
                    return original(*args, **named)
                binding = _REQUEST.get()
                if binding and (
                    binding["method"] in ("GET", "HEAD")
                    or _is_harness_auth_path(binding["path"])
                ):
                    recheck()
                    return original(*args, **named)
                with ExitStack() as held:
                    try:
                        held.enter_context(projects.operation(wait=projects.ROUTE_OPERATION_WAIT_SECONDS))
                    except projects.OperationBusy:
                        # Refused before recheck() or the handler: nothing ran, so a resend is safe.
                        raise projects.OperationBusy(retryable=True) from None
                    recheck()
                    if binding and binding["request_id"] and receipted(binding["path"]):
                        return project_requests.action({**binding, "success_status": success_status}, lambda: original(*args, **named))
                    return original(*args, **named)

            annotations = inspect.get_annotations(original, eval_str=True)
            signature = inspect.signature(original)
            endpoint.__signature__ = signature.replace(parameters=[
                parameter.replace(annotation=annotations.get(name, parameter.annotation))
                for name, parameter in signature.parameters.items()
            ], return_annotation=annotations.get("return", signature.return_annotation))

        super().__init__(path, endpoint, **kwargs)


def _run(data):
    return projects.key_of(data)


def receipted(path):
    return path not in ("/api/assistant/pending", "/api/assistant/requests", "/api/comms/thread",
                        project_requests.THREAD_RELEASE) and not (
        path.startswith("/api/assistant/requests/") and path.endswith(("/reply", "/park", "/release")))


def request_inputs(request):
    """The plain values the binding reads off a request.

    Taken on the event loop and handed to :func:`resolve_binding` in a worker
    thread (#561), so the thread never touches the request object itself.
    """
    return {
        "query": dict(request.query_params),
        "path": request.url.path,
        "method": request.method,
        "headers": {name: request.headers.get(name)
                    for name in ("x-lmer-workspace-id", "x-lmer-request-id")},
        "path_params": dict(request.path_params),
    }


@contextmanager
def applied(binding):
    """Make *binding* the request's: the two context variables handlers read.

    Kept on the event loop, in the request's own context, so what reaches a
    handler is exactly what it was before the lookups moved to a thread.
    """
    if binding is None:
        yield
        return
    token = _REQUEST.set(binding)
    try:
        with scope.bound(binding["workspace_id"]):
            yield
    finally:
        _REQUEST.reset(token)


@contextmanager
def bind(request, caller, body):
    """Resolve and apply the binding in the calling thread: :func:`resolve_binding` then :func:`applied`."""
    with applied(resolve_binding(request_inputs(request), caller, body)):
        yield


def resolve_binding(inputs, caller, body):
    """Every lookup and refusal the binding makes, returning the rechecked binding.

    Blocking work — sqlite reads, the registry scan :func:`recheck` does for an
    assistant caller — so the server runs it in a worker thread rather than on
    the event loop (#561). ``None`` outside projects mode. The binding returned
    is the dict :func:`recheck` ran against (it can fill in ``request_id``).
    """
    if not projects.enabled():
        return None
    query = inputs["query"]
    path = inputs["path"]
    method = inputs["method"]
    headers = inputs["headers"]
    path_params = inputs["path_params"]
    parking = path.startswith("/api/assistant/requests/") and path.endswith(("/park", "/release"))
    if caller.kind != "operator" and parking:
        raise projects.ProjectError("Only an operator may release or park a conversation request.", status=403)
    if caller.kind != "operator" and path in ("/api/project-context", "/api/project-relay"):
        raise projects.ProjectError("Only an operator may explicitly share context between projects.", status=403)
    # The validator's document spans every project in the work repo; the
    # fleet panel that reads it is the operator's all-projects view.
    if caller.kind != "operator" and path == "/api/workrepo/schema":
        raise projects.ProjectError("Only an operator may read the whole work repo's validator report.", status=403)
    # A rollup sums a repository's records across every project that ran
    # against it, so it is the operator's all-projects view, like the above.
    if caller.kind != "operator" and path == "/api/usage/rollup":
        raise projects.ProjectError("Only an operator may read usage rolled up across projects.", status=403)
    if caller.kind != "operator" and _is_harness_auth_path(path):
        raise projects.ProjectError("Only an operator may manage harness accounts.", status=403)
    candidates = [value for value in (
        body.get("workspace_id"), query.get("workspace_id"),
        headers.get("x-lmer-workspace-id"), path_params.get("workspace_id"),
    ) if value]
    if any(not isinstance(value, str) for value in candidates):
        raise projects.ProjectError("Invalid project identity.")
    if len(set(candidates)) > 1:
        raise projects.ProjectError("Conflicting project destinations.", status=409)
    explicit = candidates[0] if candidates else None
    destination = body.get("destination_id") if path == "/api/runs/move" else None
    if destination is not None and not isinstance(destination, str):
        raise projects.ProjectError("Invalid project identity.")
    session = path_params.get("session_id")
    caller_home = projects.session_home(caller.session_id) if caller.kind == "assistant" else None
    peer = bool(caller_home and session and projects.session_home(session) != caller_home
                and path == f"/api/sessions/{session}/comms" and method == "POST")
    key = _run(body) or _run(query) or projects.session_run(session)
    if peer:
        peers.validate_body(body)
        peers.identify(session)
        key = None
    home = projects.run_home(key) if key else None
    owner = caller_home if peer else projects.session_home(session) if session else None
    request_id = body.get("request_id") or headers.get("x-lmer-request-id") or path_params.get("request_id")
    if request_id:
        requested_owner = project_requests.get(request_id)["project_id"]
        if owner and requested_owner != owner:
            raise projects.ProjectError("The request and action name different projects.", status=409)
        owner = requested_owner
    if home:
        if owner and owner != home["project_id"]:
            raise projects.ProjectError("Conflicting session and run destinations.", status=409)
        owner = home["project_id"]
    if not home and path == "/api/runs/move" and destination:
        # An unowned run has no source project, so the destination the operator
        # named is the only scope the request carries. A supplied source that
        # disagrees is a stale tab or a guess, never ownership.
        if explicit and explicit != destination:
            raise projects.ProjectError("This run is not assigned to that project.",
                                        code="project_changed", status=409)
        explicit = destination
    chosen = explicit or owner or caller_home
    if owner and chosen != owner or caller_home and chosen != caller_home:
        raise projects.ProjectError("This action belongs to another project.", code="project_changed", status=409)
    if caller.kind == "assistant" and not caller_home:
        raise projects.ProjectError("This assistant generation is no longer authorized.", status=401)
    if not home and path == "/api/runs/forget" and caller.kind != "operator":
        raise projects.ProjectError("Only an operator may forget an unassigned run.", status=403)
    # The session form of forget, for a card no run key reaches (#631). With no
    # home on either side it is the same unassigned case as the line above.
    session_forget = bool(session) and path == f"/api/sessions/{session}/forget"
    if session_forget and caller.kind != "operator":
        # A session naming a run is forgotten as that run, so it is held to the
        # run form's rule above against the run's own home, not the session's.
        named = runs.run_key_of_entry(registry.read_session(session))
        homeless = not projects.run_home(runs.run_key(*named)) if named else not home and not owner
        if homeless:
            raise projects.ProjectError("Only an operator may forget an unassigned session.", status=403)
    unbound = path in {
        "/api/assistant/requests", "/api/projects", "/api/settings", "/api/health",
        "/api/state", "/api/rescan", "/api", "/", "/api/assistant/config",
        "/api/comms/feed", "/api/comms/questions", "/api/comms/connectors", "/api/spawn-options",
        "/api/prune", "/api/runs/forget",
        "/api/assistant/peers", "/api/workrepo/schema", "/api/channel-routes",
        "/api/assistant/rotate-all", "/api/assistant/broadcast", "/api/usage", "/api/usage/rollup", "/api/access", "/api/access/poster", "/api/access/audit", "/api/people", "/api/grants",
    } or path.startswith(("/assets/", "/api/slots", "/api/time/", "/api/people/", "/api/grants/")) \
        or _is_harness_auth_path(path)
    operator_history_read = caller.kind == "operator" and method == "GET" and session and path in {
        f"/api/sessions/{session}/messages", f"/api/sessions/{session}/log", f"/api/sessions/{session}/ask",
    }
    if path.startswith("/api/") and not chosen and not unbound and not operator_history_read \
            and not session_forget:
        raise projects.ProjectError("Choose a project for this request.", code="project_required")
    if chosen:
        # A move may name the run's own home as its source even when that project
        # is archived: the destination is validated active by ``projects.move``,
        # and this is how a run stranded in an archived project is recovered.
        moving_out = path == "/api/runs/move" and home and chosen == home["project_id"]
        projects.get(chosen, active=method not in ("GET", "HEAD")
                     and not path.endswith("/restore") and not moving_out)
    if caller.kind != "operator" and (path.startswith("/api/projects") or path in ("/api/settings", "/api/channel-routes")
                                       or path.startswith("/api/slots") or path in ("/api/runs/move", "/api/prune")) and method != "GET":
        raise projects.ProjectError("Only an operator may change platform or project settings.", status=403)
    expected = body.get("home_revision", query.get("home_revision"))
    if expected is not None:
        try:
            expected = int(expected)
        except (ValueError, TypeError) as exc:
            raise projects.ProjectError("Invalid project ownership revision.") from exc
    binding = {"workspace_id": chosen, "key": key, "session": session,
               "revision": expected if expected is not None else home["revision"] if home else None,
               "body": body, "path": path, "method": method, "request_id": request_id,
               "parking": parking,
               "peer": peer,
               "caller_session": caller.session_id if caller.kind == "assistant" else None}
    # recheck() reads the binding through _REQUEST and the bound scope. Set here,
    # in this thread's own copy of the context; applied() sets them for real.
    token = _REQUEST.set(binding)
    try:
        with scope.bound(chosen):
            recheck()
    finally:
        _REQUEST.reset(token)
    return binding


def recheck():
    binding = _REQUEST.get()
    if not binding:
        return
    workspace_id = binding["workspace_id"]
    if binding["caller_session"]:
        credential = config.active_assistant_credential()
        owner = assistant.authenticated_generation(credential) if credential else None
        live = assistant._live_assistant()
        if not owner or owner["session"] != binding["caller_session"] or not live or live["id"] != binding["caller_session"]:
            raise projects.ProjectError("This assistant generation ended before the action ran.",
                                        code="assistant_generation_changed", status=409)
        if binding["method"] not in ("GET", "HEAD") and binding["path"] != "/api/assistant/pending":
            current = project_requests.active(workspace_id)
            if binding["request_id"] and current and binding["request_id"] != current:
                raise projects.ProjectError("Finish the active conversation request before acting on another.", status=409)
            binding["request_id"] = binding["request_id"] or current
            if current and binding["path"].endswith("/tty-ticket"):
                raise projects.ProjectError("Use request-bound HTTP input while handling a conversation request.", status=409)
    # A thread release checks the bound request itself: its ownership has changed
    # once the release ran, and a repeat must still reach the route.
    if binding["request_id"] and not binding.get("parking") and binding["path"] != project_requests.THREAD_RELEASE:
        if binding["path"] == "/api/assistant/pending":
            row = project_requests.get(binding["request_id"])
            current = project_requests.active(workspace_id)
            if row["project_id"] != workspace_id or current and current != row["id"]:
                raise projects.ProjectError("Take pending for the active request in its recorded project.", status=409)
        else:
            project_requests.authorize(binding["request_id"], workspace_id)
    if binding.get("peer"):
        peers.identify(binding["session"])
    elif binding["session"] and projects.session_home(binding["session"]) != workspace_id:
        raise projects.ProjectError("This session's project changed. Reopen the run.", code="project_changed", status=409)
    if binding["key"]:
        home = projects.check_home(binding["key"], workspace_id, binding["revision"])
        if home and home["reconfirm"] and binding["path"].endswith(("/answer", "/resume")):
            body = binding["body"]
            if not body.get("confirm_project") or body.get("home_revision") != home["revision"]:
                raise projects.ProjectError("This run moved. Confirm its current project before continuing.",
                                            code="project_reconfirmation_required", status=409)



def capture():
    binding = _REQUEST.get()
    return dict(binding) if binding else {}


def invoke_captured(binding, function, *args, mutation=False, **kwargs):
    if not binding:
        return function(*args, **kwargs)
    token = _REQUEST.set(binding)
    try:
        with projects.operation(), scope.bound(binding["workspace_id"]):
            recheck()
            if mutation and binding["request_id"]:
                raise projects.ProjectError("Use request-bound HTTP input while handling a conversation request.", status=409)
            return function(*args, **kwargs)
    finally:
        _REQUEST.reset(token)


class _NoProjects:
    """What the per-row lookups answer outside projects mode: nothing is homed."""

    @staticmethod
    def run_home(_key):
        return None

    @staticmethod
    def session_home(_session_id):
        return None


def annotate(payload, *, workspace_id=None, _lookup=None):
    """Stamp each fleet row with its project, and keep only *workspace_id*'s.

    Builds new dicts and never mutates *payload*: since #561 one payload can be
    shared by several requests. Every lookup goes through one
    :func:`lmer_platform.projects.snapshot`, where each row used to cost about
    eight fresh database connections.
    """
    lookup = _lookup or projects.snapshot() or _NoProjects()
    result = dict(payload)
    for collection in ("runs", "sessions", "attention"):
        if not isinstance(result.get(collection), list):
            continue
        rows = []
        for original in result[collection]:
            row = dict(original)
            key = _run(row)
            if not key and isinstance(row.get("run"), dict):
                key = _run(row["run"])
            home = lookup.run_home(key) if key else None
            session = row.get("session")
            session_id = session.get("id") if isinstance(session, dict) else row.get("id") or session
            owner = home["project_id"] if home else lookup.session_home(session_id)
            row["workspace_id"] = owner
            row["home_revision"] = home["revision"] if home else None
            row["confirm_project"] = bool(home and home["reconfirm"])
            if owner:
                project = lookup.get(owner)
                row["workspace_name"], row["workspace_color"] = project["name"], project["color"]
            if workspace_id is None or owner == workspace_id:
                rows.append(row)
        result[collection] = rows
    if workspace_id is not None:
        if isinstance(result.get("tracked"), dict):
            tracked = annotate({"runs": result["tracked"].get("runs", [])}, workspace_id=workspace_id,
                               _lookup=lookup)["runs"]
            result["tracked"] = {"runs": tracked, "count": len(tracked)}
        if "relations" in result:
            result["relations"] = [edge for edge in result["relations"] if all(
                (lookup.run_home(edge.get(end)) or {}).get("project_id") == workspace_id
                for end in ("a", "b")
            )]
        if "totals" in result:
            attention = result.get("attention", [])
            result["totals"] = {"runs": len(result.get("runs", [])),
                                "live": sum(bool(row.get("live")) for row in result.get("runs", [])),
                                "attention": len(attention),
                                "waiting": sum(row_waits_on_operator(row) for row in attention)}
        if "counts" in result:
            counts = {}
            for row in result.get("runs", []):
                state = row.get("state")
                counts[state] = counts.get(state, 0) + 1
            result["counts"] = counts
    return result


def public_project(row):
    return {key: value for key, value in row.items() if key not in ("assistant_state", "reserved", "retry_at")}
