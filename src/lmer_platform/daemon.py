"""``lmer platform`` — run and inspect the orchestrator daemon.

Subcommands
-----------
``run`` (default)
    Serve the control plane with uvicorn on the configured address and port, start
    the orchestrating assistant before it does (spec §8.1, T63) and tick detection
    for as long as it serves (spec §8.3, T69) — the one subcommand that launches a
    container and the one that runs background threads, deliberately: a diagnostic
    verb that did either as a side effect would be a verb nobody could run while
    working out what is wrong.
``status``
    Print configuration, mirror staleness and run counts without starting a
    server. The first thing to reach for when the fleet view looks wrong.
``secret``
    Print the shared secret, creating one on first use — how an operator gets the
    credential into a browser or a ``curl``.
``rescan``
    Force a work-repo pull and print the resulting counts, offline.
``setup-ui``
    Fetch a pinned Node into the platform's state dir and build the control UI
    with it (spec D10) — the host needs no Node of its own.
``runs`` / ``adopt`` / ``forget``
    Manage the tracked-run index that scopes the fleet view (spec D25). ``runs``
    lists what this orchestrator tracks; ``runs --candidates`` lists everything in
    the shared work repo so an operator can pick something to ``adopt``.
``spawn`` / ``resume``
    Start a session. ``spawn`` starts a new run; ``resume`` continues one this
    orchestrator already tracks, defaulting to the taskdef that run recorded
    (:mod:`lmer_platform.resume`). Both are the CLI's half of the routes the UI
    uses, so an operator with a terminal never has to reach for ``curl`` and a
    token to do something the browser can.

``status`` and ``rescan`` exist because a daemon that only runs as a server is
hard to diagnose: when the inventory looks wrong the question is almost always
"is the mirror stale" or "did the pull fail", and both answers should be one
command away without curl or a token.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from typing import Optional

from lmer_cli import comms as bus_comms
from lmer_cli import runref
from lmer_cli.cli import apply_env_file_defaults, default_env_file_candidates
from lmer_cli.env_sources import remember_env_defaults
from lmer_cli.tls import ensure_ca_bundle

from .api import adopt_run, build_state, create_app
from .assistant import Supervisor, register_supervisor
from .comms import CommsHub, register_hub
from .connectors import ThreadConnectors, register_connectors
from .ctl import segment_field
from .thread_service import ThreadServices, register_services
from .usage_live import UsageLive, register as register_usage
from . import work_git
from .config import (
    connector_path,
    list_connectors,
    mint_connector_credential,
    revoke_connector_credential,
)
from .config import (
    ConfigError, binding_notice, ensure_secret, export_assistant_name, load as load_config, read_secret,
)
from .detect import Detector
from .ingress import Ingress
from .reattach import reattach_all, startup_notice
from .registry import RegistryError, ensure_sessions_dir
from .resume import ResumeError, ResumeRequest, resume_run
from .runs import (
    RunIndexError, forget, forget_session, get_tracked, key_parts, list_tracked, run_key,
)
from .spawn import CapacityError, RunAlreadyLive, SpawnError, SpawnRequest, spawn_session
from .store import StoreError, append_event, platform_dir
from .timetrack_live import TimeTracking, register_tracking
from .ui_build import (
    ENV_UI_DIST, NODE_VERSION, UIBuildError, installed_ui_dir, is_built, node_dir,
    packaged_ui_dir, platform_key, served_ui, setup_ui,
)
from .workrepo import (
    fold_registry,
    folded_identity,
    mirror_status,
    pull,
    resolve_run_dir,
    run_dirs,
)
from . import projects, assistant, containers, detect, grants, mute, project_context

logger = logging.getLogger("lmer_platform.daemon")

__all__ = ["main", "build_arg_parser"]


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lmer platform",
        description="Run and inspect the lmer orchestrator platform.",
    )
    sub = parser.add_subparsers(dest="command")
    # Help-only flag for `--help` discoverability; main() intercepts `--container`
    # before parse_args() so dotenv loading does not run host-side in container mode.
    parser.add_argument(
        "--container",
        action="store_true",
        help="Run the platform inside the core container image with platform + service addons",
    )
    parser.add_argument("--workspace-id", default=os.environ.get("LMER_WORKSPACE_ID"),
                        help="Named project identity for new work (distinct from repository).")

    def add_bind_flags(target: argparse.ArgumentParser) -> None:
        target.add_argument(
            "--bind", dest="bind_address",
            help="Host address to bind (default: config.json, else 127.0.0.1)",
        )
        target.add_argument(
            "--port", dest="bind_port", type=int,
            help="Port to bind (default: config.json, else 8600)",
        )

    run = sub.add_parser("run", help="Serve the control plane (default)")
    add_bind_flags(run)
    # Help-only flag for `--help` discoverability (main() intercepts `--container` first).
    run.add_argument(
        "--container",
        action="store_true",
        help="Run the platform inside the core container image with platform + service addons",
    )
    run.add_argument(
        "--log-level", default="info",
        help="uvicorn log level (default: info)",
    )

    status = sub.add_parser("status", help="Print config, mirror state and counts")
    add_bind_flags(status)
    status.add_argument("--json", action="store_true", help="Emit JSON")

    sub.add_parser("secret", help="Print the shared secret, creating it if absent")
    rescan = sub.add_parser("rescan", help="Force a work-repo pull, then report")
    rescan.add_argument("--json", action="store_true", help="Emit JSON")

    runs_cmd = sub.add_parser("runs", help="List the runs this orchestrator tracks")
    runs_cmd.add_argument(
        "--candidates", action="store_true",
        help="Instead list every run in the shared work repo (adoption picker)",
    )

    adopt = sub.add_parser(
        "adopt", help="Track an existing run: <host>/<project>/<slug|uid>"
    )
    adopt.add_argument(
        "run", help="e.g. gitlab.example.com/group/project/develop-issue-141"
    )
    adopt.add_argument("--note", help="Free-form note recorded with the entry")

    forget_cmd = sub.add_parser(
        "forget",
        help="Stop tracking a run and hide its dead sessions' cards",
    )
    forget_cmd.add_argument("run", nargs="?", help="<host>/<project>/<slug|uid>")
    forget_cmd.add_argument(
        "--session",
        help="A session id instead of a run, for a card whose host and project "
             "show as a dash (a session that never named a run)",
    )

    setup_ui_cmd = sub.add_parser(
        "setup-ui", help="Fetch a pinned Node and build the control UI"
    )
    setup_ui_cmd.add_argument(
        "--force-node", action="store_true",
        help="Re-download and re-extract Node even if it is already present",
    )

    spawn_cmd = sub.add_parser("spawn", help="Start a session and track its run")
    spawn_cmd.add_argument("taskdef", help="Task definition, e.g. develop")
    spawn_cmd.add_argument("target", help="Task target (issue/MR URL, branch, ...)")
    spawn_cmd.add_argument("--repo", dest="repo_url", help="Repository URL")
    spawn_cmd.add_argument("--preset", help="lmer preset name")
    # The fan-out roster (issue #130), and the same flag POST /api/sessions takes.
    # A typed field on the request rather than something appended to extra_args:
    # the platform emits `--agents` itself and records what it emitted, so a second
    # spelling in argv would beat the registry entry instead of colliding with it
    # (spawn._RESERVED_ARGS refuses exactly that).
    spawn_cmd.add_argument(
        "--agents",
        help="Comma-delimited preset names the session may fan a task out to; "
             "resolved against this host's presets file",
    )
    spawn_cmd.add_argument("--harness", help="Harness name")
    spawn_cmd.add_argument(
        "--allow-unlisted-push", dest="allow_unlisted_push", action="store_true",
        help="Start a push-delivering task even when LMER_PUSH_ALLOW_LIST / "
             "taskdef push_allow does not cover the repository (#196)",
    )
    spawn_cmd.add_argument(
        "--ports", type=int, default=0,
        help="Number of host ports to publish for the session",
    )

    connector = sub.add_parser(
        "connector",
        help="Mint, list or revoke a channel-bound connector credential (#407)",
    )
    connector_sub = connector.add_subparsers(dest="connector_action")
    connector_add = connector_sub.add_parser("add", help="Mint a credential; prints it once")
    connector_add.add_argument("name", help="Connector name, e.g. slack-bridge")
    connector_add.add_argument(
        "--channel", required=True,
        help="The bus channel its posts are stamped with, e.g. slack",
    )
    connector_remove = connector_sub.add_parser("remove", help="Revoke a credential")
    connector_remove.add_argument("name")
    connector_sub.add_parser("list", help="Names and channels, never the values")
    connector.set_defaults(connector_action="list")

    resume_cmd = sub.add_parser(
        "resume", help="Continue a tracked run by starting its next session"
    )
    resume_cmd.add_argument("run", help="<host>/<project>/<slug|uid>")
    resume_cmd.add_argument("--slot")
    resume_cmd.add_argument("--home-revision", type=int)
    resume_cmd.add_argument("--confirm-project", action="store_true")
    resume_cmd.add_argument(
        "--taskdef",
        help="Run this taskdef against the run's target instead of the one it "
             "recorded — that starts a SIBLING run against the same target "
             "(develop -> review), not this one",
    )
    resume_cmd.add_argument(
        "--repo", dest="repo_url",
        help="Repository URL for a run that has none recorded, or to correct a "
             "wrong one; the platform will not invent it",
    )
    # Spelled --prompt because that is where the value goes: `lmer --prompt`, which
    # the container reads as LMER_START_PROMPT and records as the run's seed. The
    # API field is `direction`, and the help text says both words so an operator
    # who knows either finds it.
    resume_cmd.add_argument(
        "--prompt", dest="direction",
        help="What the next session should do — the run's seed direction. Required "
             "to reopen a run that is already complete or archived",
    )
    # The API field is `session_id` and the flag is spelled --session because that
    # is what the host CLI takes (`lmer --session`), which is where the value ends
    # up. Without it a terminal resume gets whichever launch the picker resolves —
    # the newest — so an operator continuing an older one had no way to say so.
    resume_cmd.add_argument(
        "--session", dest="session_id",
        help="Which launch of the run's group to continue: a session dir's "
             "<session-id>, or its full <session-id>--<name>. Omit it to continue "
             "the newest launch, which is the ordinary one-tap case; an id that "
             "names none of them is refused with the list of the ones there are, "
             "never resolved to a neighbouring record",
    )

    return parser


def _split_run_ref(raw: str) -> tuple:
    """Parse ``<host>/<project>/<slug>`` where *project* may contain slashes.

    The split is :func:`lmer_cli.runref.split`; what stays here is this command
    line's own tolerance for what a human pastes at a shell. That normalisation
    is deliberately not in the shared function: a splitter that repaired keys
    would make two spellings resolve to one run everywhere rather than only
    where somebody typed it.
    """
    parts = runref.split("/".join(
        p for p in (raw or "").strip().strip("/").split("/") if p
    ))
    if parts is None:
        raise ConfigError(
            f"expected <host>/<project>/<slug>, got {raw!r} — the project may "
            "contain slashes, but host and slug are one segment each"
        )
    return parts


def _run_ref_fields(raw: str) -> tuple:
    """``(host, project, slug, uid)`` for a run reference typed at the shell.

    The last segment is the run's key segment (spec §6.1): 32 lowercase hex is a
    schema-2 run's execution uid and is passed as ``uid`` with no slug — the
    verbs read the group label off the tracked entry or the mirror — and
    anything else is the slug, exactly as before uids. The same rule
    ``lmer-ctl``'s ``_run_fields`` applies, and unambiguous for the reason it
    gives: the spawn refuses a taskdef named like a uid — and it is that
    function's rule, called (:func:`lmer_platform.ctl.segment_field`).
    """
    host, project, segment = _split_run_ref(raw)
    if segment_field(segment) == "uid":
        return host, project, None, segment
    return host, project, segment, None


def _overrides(args: argparse.Namespace) -> dict:
    return {
        "bind_address": getattr(args, "bind_address", None),
        "bind_port": getattr(args, "bind_port", None),
    }


def _cmd_secret(args: argparse.Namespace) -> int:
    config = load_config()
    token = ensure_secret(config)
    print(token)
    print(f"# stored in {config.secret_path} (mode 0600)", file=sys.stderr)
    return 0


def _print_status(payload: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2))
        return

    config = payload["config"]
    mirror = payload["mirror"]
    totals = payload["totals"]

    print(f"platform state : {platform_dir()}")
    print(f"bind           : {config['base_url']}")
    print(f"work repo      : {config['work_repo_url'] or '(not configured)'}")
    print(f"mirror         : {'present' if mirror['present'] else 'absent'}"
          f"{'' if mirror['healthy'] else '  ⚠️  STALE'}")
    print(f"last pull      : {mirror['last_pull_at'] or 'never'}")
    if mirror.get("last_error"):
        print(f"last error     : {mirror['last_error']}")
    print(f"runs           : {totals['runs']} "
          f"({totals['live']} live, {totals['waiting']} need you)")
    counts = payload.get("counts") or {}
    if counts:
        breakdown = ", ".join(f"{state}={n}" for state, n in sorted(counts.items()))
        print(f"by state       : {breakdown}")
    for run in payload.get("attention", []):
        attention = run["attention"]
        print(f"  ⚠️  {run['label']} [{attention['reason']}] {attention['note'] or ''}")


def _cmd_status(args: argparse.Namespace) -> int:
    config = load_config(_overrides(args))
    _print_status(build_state(config), args.json)
    return 0


def _cmd_rescan(args: argparse.Namespace) -> int:
    config = load_config()
    status = pull(config, force=True)
    if not status.healthy:
        print(f"⚠️  mirror not healthy: {status.last_error}", file=sys.stderr)
    _print_status(build_state(config), args.json)
    return 0 if status.healthy else 1


def _supervise_assistant(config) -> Supervisor:
    """Start the assistant, say what happened, and keep it running (spec §8.1).

    Called from :func:`_cmd_run` and from no other subcommand: the assistant is a
    container, and ``status``/``rescan``/``runs``/``adopt``/``forget``/``spawn``/
    ``setup-ui`` are things an operator runs *while* diagnosing, often several
    times in a row.

    Never fatal, and that is the whole shape of this function: a platform that
    refuses to boot because the assistant would not start is worse than one that
    boots and reports the assistant down, because the fleet view is what an
    operator needs when something is broken and it does not depend on the
    assistant at all. :meth:`lmer_platform.assistant.Supervisor.first_start`
    absorbs every failure into a report; this prints it and serves either way.

    The supervisor is *published* as well as started (T75): a give-up ends its
    loop, and ``POST /api/assistant/start`` — the route the give-up tells the
    operator to call — has to be able to reach it, or the assistant it brings back
    is one nothing watches. See
    :func:`lmer_platform.assistant.register_supervisor` for why that is
    process-wide state rather than an argument to the app.
    """
    if projects.enabled():
        supervisor = projects.Supervisor(config)
        print(supervisor.first_start(), flush=True)
        supervisor.start()
        return supervisor
    supervisor = Supervisor(config)
    print(supervisor.first_start().notice, flush=True)
    supervisor.start()
    register_supervisor(supervisor)
    return supervisor


def _watch_for_attention(config) -> Detector:
    """Start the detection tick that notifies the assistant (spec §8.3, T69).

    Called from :func:`_cmd_run` and from no other subcommand, the same rule the
    assistant auto-start follows: ``status``, ``rescan``, ``runs``, ``adopt``,
    ``forget``, ``spawn`` and ``setup-ui`` are things an operator runs *while*
    diagnosing, often several times over, and a diagnostic verb that grew a
    background thread would start pulling a work repo and writing digests behind
    the answer they asked for.

    In a thread rather than inline, unlike
    :meth:`lmer_platform.assistant.Supervisor.first_start`: the first tick reads
    the fleet view, which may clone or fetch a mirror, and there is nothing in it
    for an operator to read — it is the baseline (see :mod:`lmer_platform.detect`)
    and notifies nobody. Making the bind wait on a ``git`` operation would delay
    the one thing that must come up.
    """
    detector = Detector(
        config,
        container_sweep=containers.sweep,
        container_sweep_interval=containers.SWEEP_INTERVAL_SECONDS,
    )
    print(detector.notice, flush=True)
    detector.start()
    return detector


def _access_notice() -> str:
    """Which host allow lists are set and what they still decide, once grants
    are active; empty before (the lists then work as they always did)."""
    if not grants.active():
        return ""
    rows = [row for row in grants.env_lists() if row["set"]]
    if not rows:
        return "👥 Grants decide who reaches the assistant (Platform settings → People and access)."
    ignored = [row["name"] for row in rows if row["status"] == grants.ENV_IGNORED]
    dm_only = [row["name"] for row in rows if row["status"] == grants.ENV_DM_ONLY]
    parts = ["👥 Grants decide who reaches the assistant."]
    if dm_only:
        parts.append(f"{', '.join(dm_only)} now decide direct messages only.")
    if ignored:
        parts.append(f"{', '.join(ignored)} is ignored, except in the threads of runs launched from a shell.")
    return " ".join(parts)


def ui_startup_line() -> str:
    """What `platform run` says at startup about the control UI it serves."""
    if not is_built():
        return (
            "🖼  Control UI not built — serving the JSON API only. Build it with "
            "`lmer platform setup-ui`, run once from your lmer checkout (only the "
            "build needs the sources; the result is installed to "
            f"{installed_ui_dir()} and read from there afterwards)."
        )
    ui_dir, ui_source = served_ui()
    return f"🖼  Control UI: {ui_dir} (from {ui_source})"


def _cmd_run(args: argparse.Namespace) -> int:
    # deferred: import cost — uvicorn (~85 ms) loads only for `platform run`
    import uvicorn

    logging.basicConfig(level=logging.DEBUG if args.log_level == "trace" else args.log_level.upper(),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    ensure_ca_bundle()
    ingress = Ingress()
    overrides = _overrides(args)
    config = load_config(overrides)
    export_assistant_name(config)
    secret = ensure_secret(config)

    # flush=True throughout: stdout is a pipe under nohup/systemd, so Python
    # block-buffers it while uvicorn logs to stderr unbuffered. Without the
    # flush the operator sees uvicorn's "running on ..." but not the bind notice
    # or how to authenticate — exactly the two things they need at startup.
    print(binding_notice(config, overrides), flush=True)
    if read_secret(config):
        print(
            "🔑 Authenticate with the shared secret: "
            "`Authorization: Bearer <secret>`, or let your browser prompt you "
            "(any username). Print it with `lmer platform secret`.",
            flush=True,
        )
    status = mirror_status(config)
    if not status.present:
        print(
            "📁 Work-repo mirror not cloned yet — it is created on the first "
            "state read. Set work_repo_url (or LMER_WORK_REPO) if the fleet "
            "view comes back empty.",
            flush=True,
        )
    print(ui_startup_line(), flush=True)

    # Before the server accepts anything. Sessions outlive the daemon (spec R11)
    # but their host PTYs do not — the master fd died with whatever process ran
    # last, and with it the thread that fed each session's log. Re-attaching here
    # means the first request for a survivor's scrollback already sees the seam
    # and the recovered output, rather than a file that stopped growing (T36).
    notice = startup_notice(reattach_all(config=config))
    if notice:
        print(notice, flush=True)

    projects.migrate()
    access_notice = _access_notice()
    if access_notice:
        print(access_notice, flush=True)
        logger.info("platform_access %s", access_notice)

    # Before the detector's first tick sweeps: the sweep's strict registry read
    # treats a missing sessions directory as a lost registry and removes
    # nothing, so a host where no session has registered yet needs it to exist.
    try:
        ensure_sessions_dir()
    except OSError as exc:
        print(f"⚠️  cannot create the session registry directory ({exc}); "
              "container sweeps will remove nothing until it exists.", flush=True)

    # Before the assistant: its own session clones a local work repo through
    # this server (#726). Nothing starts for a hosted work repo.
    work_git_server = _serve_local_work_repo(config)

    # A start or stop below that raises must not leave pushes running uncapped.
    # A death no finally sees is left to the guard (work_git_guard).
    try:
        # After the re-attach and before the server, in that order for both halves:
        # a surviving assistant has to be re-attached first or this would see it as
        # unmarked and the ensure would race the marking, and an assistant that is up
        # before uvicorn accepts anything is one whose row is in the first fleet view
        # the UI renders.
        supervisor = _supervise_assistant(config)
        # After the assistant, before the server: a digest spools whether or not one
        # is running (:func:`lmer_platform.assistant.notify`), so this order is not
        # about correctness — it is that the assistant's own row is in the fleet view
        # the first tick baselines against, so its start is never itself an event.
        detector = _watch_for_attention(config)
        # Before the hub: its consumer has to be on the hub when the hub starts, or
        # the first records it journals are nobody's activity.
        tracking = _track_time(config)
        hub = _subscribe_to_comms(tracking)
        threads = _run_thread_connectors(config)
        services = _serve_thread_requests()
        usage = _collect_usage(config)

        app = create_app(config, secret, ingress=ingress)
        uvicorn.run(
            app,
            host=config.bind_address,
            port=config.bind_port,
            log_level=args.log_level,
            access_log=False,
        )
        # The server has stopped serving. A supervisor sitting in its backoff would
        # otherwise start a container with nothing left to serve it — and the
        # assistant is deliberately *not* stopped here: sessions outlive the daemon
        # (spec R11), and ending one is ``assistant.stop``'s bookkeeping to do when an
        # operator asks for it.
        supervisor.stop()
        # And withdrawn, in that order: a stopped supervisor left reachable would
        # answer a re-arm for a daemon that is shutting down (it refuses, but the
        # refusal is a detail of ``resume``), and in a process that runs this more than
        # once — tests, an embedding caller — it would answer for the previous run.
        register_supervisor(None)
        # Nothing is left to read a digest the way nothing is left to serve, and a
        # detector sitting in its interval would otherwise keep fetching a mirror for
        # a daemon that has stopped.
        detector.stop()
        hub.stop()
        register_hub(None)
        # After the hub, which calls the consumer, and before the connectors, whose
        # bindings the last decisions read.
        tracking.stop()
        register_tracking(None)
        # Last, and after the hub: a connector still running would go on posting
        # into a thread from a daemon that has stopped watching it, and the note it
        # posts on the way out is the only thing that tells the thread so.
        threads.stop()
        register_connectors(None)
        # The servicers hold nothing between requests, so this is only about not
        # answering for a daemon that has stopped.
        services.stop()
        register_services(None)
        usage.stop()
        register_usage(None)
    finally:
        if work_git_server is not None:
            work_git_server.stop()
    return 0


def _serve_local_work_repo(config):
    """Start the local work repo's git server (#726), or None. Never fatal: a
    launch that needs it is refused with its own message instead."""
    try:
        server = work_git.serve(config)
    except Exception as exc:  # the daemon serves hosted work and the UI without it
        print(f"⚠️  local work repo not served ({exc}); sessions using it will be refused.", flush=True)
        return None
    if server is not None:
        print(f"📦 Serving the local work repo {server.repo} to sessions on {server.path}", flush=True)
    return server


def _run_thread_connectors(config=None) -> ThreadConnectors:
    """Start the chat-thread connectors: one process per (session, thread), and
    the loop that keeps that set equal to the recorded connections (issue #412).

    Published like the hub because the routes write the records this reconciles,
    and started here because a daemon restart with connections recorded has to
    reattach them — which is the same first pass as any other tick.
    """
    threads = ThreadConnectors(platform_config=config)
    threads.start()
    register_connectors(threads)
    return threads


def _serve_thread_requests() -> ThreadServices:
    """Start the thread servicers: one per live session, so a session can read
    and post threads it is not connected to (issue #414).

    Published like the hub because the daemon's own ``/api/comms/thread`` routes
    do the same work in the same process, and started here because a restart
    with sessions already up has to pick them all back up — which is the same
    first pass as any other tick.
    """
    services = ThreadServices()
    services.start()
    register_services(services)
    return services


def _collect_usage(config) -> UsageLive:
    """Start the live usage collector (issue #315), read-only: published for the
    usage routes, and a no-op object when ``LMER_PLATFORM_USAGE`` turns it off."""
    live = UsageLive(config)
    if config.usage_enabled:
        live.start()
        register_usage(live)
    return live


def _subscribe_to_comms(*consumers) -> CommsHub:
    """Start the comms hub: one subscriber per session bus, one fleet journal
    (issue #407). Published like the assistant supervisor so the API routes and
    the detector can reach it; milestones it delivers are skipped by the ask-dir
    reader, and everything else it sees is batched into the assistant's spool.

    *consumers* are added before the hub starts, so none misses a record.
    """
    hub = CommsHub()
    hub.add_consumer(_assistant_consumer(hub))
    for consumer in consumers:
        hub.add_consumer(consumer)
    hub.start()
    register_hub(hub)
    return hub


def _track_time(config) -> TimeTracking:
    """Start human time tracking (issue #604) and publish it for the settings
    routes to reconfigure (issue #668).

    Called from :func:`_cmd_run` only, like the detector. Never fatal; see
    :meth:`lmer_platform.timetrack_live.TimeTracking.start`.
    """
    tracking = TimeTracking().start(config)
    register_tracking(tracking)
    return tracking


def _assistant_consumer(hub: CommsHub):
    """Record milestones and spool worker and human records to the assistant."""
    def consume(event) -> None:
        message = event.message
        source = message.get("source") or {}
        meta = message.get("meta") or {}
        own = source.get("channel") == "uber-lmer" or meta.get("session_origin") is True
        if meta.get("notification_class") == "connector_health":
            return
        if message.get("kind") == "milestone":
            run = event.run or {}
            identity = None
            if run.get("host") and run.get("project") and run.get("slug"):
                identity = (run["host"], run["project"], run["slug"])
            entry_id = _ask_dir_entry(message) or str(message.get("seq", "")).zfill(6)
            signal = detect.SessionSignal(
                session=event.session,
                entry_id=entry_id,
                seq=int(entry_id or 0),
                text=str(message.get("text", "")),
                at=str(message.get("at", "")),
                host=identity[0] if identity else None,
                project=identity[1] if identity else None,
                slug=identity[2] if identity else None,
            )
            append_event(detect.SESSION_SIGNALLED, note=event.session, data=signal.event_data())
            if not own and not projects.enabled():
                assistant.notify(signal.digest, kind=detect.SIGNAL_DIGEST_KIND, data=signal.data())
            try:
                # Share the ask-directory mark to avoid duplicate history on recovery.
                detect.record_ingested_signals([signal])
            except Exception as exc:
                logger.warning("platform_comms_mark_failed session=%s error=%s", event.session, exc)
            return
        if not own and not mute.suppressed(event.session, message, event.run):
            hub.queue_digest(event)

    return consume


def _ask_dir_entry(message: dict) -> Optional[str]:
    """The ask-directory entry id a lifted record came from, if it was lifted.

    ``lmer_cli.comms.AskDirProjection`` puts the file name in ``source.ref``;
    that module owns the parser.
    """
    source = message.get("source")
    ref = source.get("ref") if isinstance(source, dict) else None
    return bus_comms.ask_dir_ref_stem(ref)


def _cmd_connector(args: argparse.Namespace) -> int:
    """Mint, list or revoke connector credentials (#407, spec decision 6)."""
    action = args.connector_action
    if action == "add":
        credential = mint_connector_credential(args.name, args.channel)
        print(credential)
        print(
            f"# connector {args.name!r} posts as channel {args.channel!r}; stored in "
            f"{connector_path(args.name)} (mode 0600). Shown once — put it in the "
            "connector's environment, e.g. LMER_PLATFORM_SECRET.",
            file=sys.stderr,
        )
        return 0
    if action == "remove":
        removed = revoke_connector_credential(args.name)
        print("revoked" if removed else "no such connector", file=sys.stderr)
        return 0 if removed else 1
    for item in list_connectors():
        print(f"{item['name']}\t{item['channel']}")
    return 0


def _cmd_runs(args: argparse.Namespace) -> int:
    config = load_config()
    if args.candidates:
        # The CLI twin of `GET /api/runs/candidates`, and it has to make the
        # SAME comparison: both sides folded to the project's primary remote
        # (D8), from one registry read. Comparing raw pairs here while the HTTP
        # route folded them let the two surfaces disagree about the same
        # directory — the route saying `tracked`, this listing offering it for
        # adoption — and adopting from this listing wrote the second row for a
        # run the platform had already spawned, which is the defect the fold
        # exists to close. A no-op in a legacy tree and for any row already
        # keyed on the primary.
        registry = fold_registry(config)
        tracked_keys = {
            folded_identity(config, e.host, e.project, registry=registry) + (e.slug,)
            for e in list_tracked()
        }
        found = run_dirs(config)
        if not found:
            print("no runs found in the work-repo mirror "
                  "(is work_repo_url set, and has it pulled?)")
            return 0
        print(f"{len(found)} run(s) in the shared work repo "
              "— these are everyone's, not the fleet view:")
        for ref in found:
            key = folded_identity(
                config, ref.host, ref.project, registry=registry
            ) + (ref.slug,)
            mark = "tracked" if key in tracked_keys else "-"
            print(f"  [{mark:>7}] {ref.rel_path}")
        return 0

    tracked = list_tracked()
    if not tracked:
        print(
            "No runs tracked. The fleet view is scoped to runs this "
            "orchestrator spawned or adopted — never the whole shared work "
            "repo, which other devs also use.\n"
            "  see candidates : lmer platform runs --candidates\n"
            "  adopt one      : lmer platform adopt <host>/<project>/<slug>"
        )
        return 0

    # Keys, not paths: the listing above this one names *directories* it found in
    # the mirror, and this one names what the index holds — which is identity, and
    # for a named run is not the directory that identity lives in (runs.TrackedRun).
    print(f"{len(tracked)} tracked run(s):")
    for entry in tracked:
        print(f"  [{entry.source:>8}] {entry.key}"
              f"{'  taskdef=' + entry.taskdef if entry.taskdef else ''}")
    return 0


def _cmd_adopt(args: argparse.Namespace) -> int:
    host, project, slug, uid = _run_ref_fields(args.run)
    config = load_config()
    try:
        entry = adopt_run(config, host, project, slug, uid=uid, note=args.note)
    except RunIndexError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 2

    if resolve_run_dir(config, host, project, entry.slug, uid=entry.uid) is None:
        print(
            f"⚠️  adopted {entry.key}, but no such run dir is in the mirror "
            "yet — it may not be pushed, or the mirror may be stale "
            "(`lmer platform rescan`).",
            file=sys.stderr,
        )
    print(f"✅ tracking {entry.key}")
    return 0


def _report_forget(key: str, result) -> int:
    """One line per outcome. Exit 0 when anything changed, 1 when nothing did."""
    if result.tracked:
        print(f"✅ no longer tracking {key}")
        return 0
    if result.dismissed:
        cards = "card" if result.dismissed == 1 else "cards"
        print(f"✅ not tracked: {key}; dismissed {result.dismissed} crashed session {cards}")
        return 0
    print(f"not tracked: {key}", file=sys.stderr)
    return 1


def _cmd_forget(args: argparse.Namespace) -> int:
    try:
        return _forget(args)
    except StoreError as exc:
        # The index lock could not be taken, so nothing was recorded.
        print(f"nothing forgotten: {exc}", file=sys.stderr)
        return 1


def _forget(args: argparse.Namespace) -> int:
    if (args.run is None) == (args.session is None) or args.session == "":
        print("name exactly one of: a run, or --session ID", file=sys.stderr)
        return 2
    if args.session is not None:
        try:
            result = forget_session(args.session)
        except RegistryError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        if result is None:
            print(f"no session {args.session}", file=sys.stderr)
            return 1
        if not result.tracked and not result.dismissed:
            # Recorded, but a live session stays visible until it dies.
            print(f"session {args.session} is live; its card goes when it ends")
            return 0
        return _report_forget(f"session {args.session}", result)
    host, project, slug, uid = _run_ref_fields(args.run)
    # Echoed as the key the operator typed. These two lines used to compose
    # ``<host>/<project>/runs/<slug>``, which for a named run is a directory that
    # does not exist — and this verb touches no directory at all.
    key = run_key(*key_parts({"host": host, "project": project, "slug": slug, "uid": uid}))
    # Through the alias a key transition left, as ``POST /api/runs/forget``
    # resolves it: after a bind the slug key the operator still holds is the
    # uid entry's, and forgetting by it must reach that entry.
    try:
        entry = get_tracked(host, project, slug, uid=uid)
    except RunIndexError:
        entry = None
    if entry is not None:
        host, project, slug, uid, key = (
            entry.host, entry.project, entry.slug, entry.uid, entry.key
        )
    return _report_forget(key, forget(host, project, slug, uid=uid))


def _cmd_spawn(args: argparse.Namespace) -> int:
    config = load_config()
    request = SpawnRequest(
        taskdef=args.taskdef,
        target=args.target,
        repo_url=args.repo_url,
        preset=args.preset,
        agents=args.agents,
        harness=args.harness,
        ports=args.ports,
        allow_unlisted_push=args.allow_unlisted_push,
    )
    try:
        result = spawn_session(config, request)
    except CapacityError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1
    # Same exit as capacity, not SpawnError's 2: the request is fine, the run is
    # just held right now — retrying after the holder ends may work.
    except RunAlreadyLive as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1
    except SpawnError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 2

    print(f"✅ spawned {result.session_id} (pid {result.pid})")
    settings = result.launch_settings()
    driver = " · ".join(value for value in settings.values() if value)
    if driver:
        print(f"   model / effort: {driver}")
    # The identity is the host and the project. The slug is derived from the
    # taskdef and the target, so it is *always* set (``run_state.derive_slug``
    # answers for any taskdef) — testing it here printed
    # `run  : None/None/runs/develop-…` for a run that was never tracked and left
    # the branch below unreachable, so a log line was the only sign that the row
    # would vanish when the session exited.
    if result.host and result.project:
        print(f"   run  : {result.host}/{result.project}/runs/{result.slug}")
    else:
        print("   run  : identity unknown — this run is not tracked")
        if result.warning:
            # Worded for the person who typed the target, and the same text the
            # spawn API returns; see spawn._untracked_run_warning.
            print(f"   why  : {result.warning}")
    print(f"   log  : {result.log_path}")
    return 0


#: Which flag supplies each refusal that is a *request for one more field*, keyed
#: on :attr:`lmer_platform.resume.ResumeError.code`. The refusals are worded for
#: the HTTP API — "Supply repo_url with the resume" — which is not something a
#: shell user can type, and the code exists precisely so a client can translate
#: without matching on English. Rewriting the message per caller would be the
#: alternative, and then the two would drift.
_RESUME_REMEDIES = {
    "repo_url_required": "   supply it     : --repo <url>",
    "direction_required": "   say what to do: --prompt '<what the session should do>'",
}


def _cmd_resume(args: argparse.Namespace) -> int:
    """Continue a tracked run from a terminal — the CLI half of the resume route.

    Exit codes follow ``spawn``'s: 1 is the concurrency cap (the same request may
    work later), 2 is anything the caller has to change. The direction is never
    echoed, printed or logged here, for the reason :mod:`lmer_platform.resume`
    gives — it is the operator's content, and it is already in their shell history
    if they want it.
    """
    host, project, slug, uid = _run_ref_fields(args.run)
    config = load_config()
    request = ResumeRequest(
        host=host,
        project=project,
        slug=slug,
        uid=uid,
        taskdef=args.taskdef,
        repo_url=args.repo_url,
        direction=args.direction,
        session_id=args.session_id,
        slot=getattr(args, "slot", None), home_revision=getattr(args, "home_revision", None),
        confirm_project=getattr(args, "confirm_project", False),
    )
    try:
        result = resume_run(config, request)
    except ResumeError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        remedy = _RESUME_REMEDIES.get(exc.code)
        if remedy:
            print(remedy, file=sys.stderr)
        return 2
    # Before SpawnError, which CapacityError subclasses.
    except CapacityError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1
    # Held-run refusals are the capacity case, not the bad-request case.
    except RunAlreadyLive as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1
    except SpawnError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 2

    payload = result.to_dict()
    started = payload["started"]
    # "resumed" and "started" are different events and the reply already knows
    # which one happened: an overridden taskdef derives a different run dir, so the
    # session lands on a sibling and the run the operator named is untouched.
    print(f"✅ {'resumed' if result.continued else 'started'} "
          f"{started['host']}/{started['project']}/runs/{started['slug']}")
    print(f"   session : {result.session.session_id} (pid {result.session.pid})")
    print(f"   taskdef : {result.taskdef}")
    print(f"   note    : {payload['note']}")
    return 0


def _cmd_setup_ui(args: argparse.Namespace) -> int:
    packaged = packaged_ui_dir()
    if packaged is not None:
        print(f"This lmer carries its own control UI ({packaged}); setup-ui is not needed.")
        print(f"To serve a UI you built yourself, set {ENV_UI_DIST} to its directory.")
        return 0
    print(f"⬇️  Fetching pinned Node {NODE_VERSION} for {platform_key()} "
          f"into {node_dir()} (nothing is installed system-wide)", flush=True)
    try:
        dist = setup_ui(force_node=args.force_node)
    except UIBuildError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1
    print(f"✅ UI built into {dist}")
    print("   `lmer platform run` now serves it at the configured bind address.")
    return 0


_COMMANDS = {
    "run": _cmd_run,
    "setup-ui": _cmd_setup_ui,
    "status": _cmd_status,
    "secret": _cmd_secret,
    "rescan": _cmd_rescan,
    "runs": _cmd_runs,
    "adopt": _cmd_adopt,
    "forget": _cmd_forget,
    "spawn": _cmd_spawn,
    "resume": _cmd_resume,
    "connector": _cmd_connector,
}


def _load_env_files() -> None:
    """Seed the environment from ``.env`` files before resolving anything.

    ``lmer platform`` is dispatched before ``lmer``'s own argument parsing, so it
    would otherwise never load ``~/.lmer/.env`` — and that is exactly where an
    operator keeps ``LMER_WORK_REPO`` and its token. Without this the daemon
    starts with no work repo configured and the fleet view is empty for a reason
    that looks like a bug.

    First-wins, so an exported variable still beats the file, and spawned sessions
    inherit the result (they also load ``.env`` themselves, harmlessly).
    """
    loaded = apply_env_file_defaults(default_env_file_candidates())
    remember_env_defaults(loaded)
    if loaded:
        logger.debug("platform_env_files_loaded vars=%d", len(loaded))


def _container_mode_requested(argv: list[str]) -> bool:
    """Return True when ``--container`` appears before any ``--`` separator."""
    for token in argv:
        if token == "--":
            return False
        if token == "--container":
            return True
    return False


def main(argv: Optional[list] = None) -> int:
    raw_argv = list(argv if argv is not None else sys.argv[1:])
    if _container_mode_requested(raw_argv):
        # deferred: import cost — only --container needs lmer_cli.addons and lmer_cli.build
        from . import container_run

        return container_run.main(raw_argv, host_env=dict(os.environ))

    _load_env_files()
    parser = build_arg_parser()
    args = parser.parse_args(raw_argv)
    command = args.command or "run"
    if command == "run" and not hasattr(args, "log_level"):
        # `lmer platform` with no subcommand: fill in run's defaults.
        args = parser.parse_args(["run"])
        command = "run"

    try:
        if command in ("spawn", "adopt", "resume"):
            projects.migrate()
        with project_context.bound(args.workspace_id):
            return _COMMANDS[command](args)
    except projects.ProjectError as exc:
        print(f"lmer platform: {exc}", file=sys.stderr)
        return 2
    except (ConfigError, StoreError) as exc:
        print(f"lmer platform: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":  # pragma: no cover - module entry point
    raise SystemExit(main())
