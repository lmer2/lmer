"""
Service mode: resolve running Podman containers for target-exec.

This module handles finding and inspecting running containers so lmer
can use `podman exec` to run commands inside a project's dev environment.
"""

import http.client
import json
import logging
import os
import socket
import stat
import subprocess
import sys
import threading
from collections import Counter
from dataclasses import dataclass

logger = logging.getLogger("lmer_cli.service")

#: Compose's own labels. A service group is *read* from the project label rather
#: than declared anywhere (issue #312): a stack that is already up has named its
#: own members, and asking an operator to restate twelve of them is the thing
#: groups exist to avoid.
COMPOSE_PROJECT_LABEL = "com.docker.compose.project"
COMPOSE_SERVICE_LABEL = "com.docker.compose.service"


class ServiceError(Exception):
    """Exception raised when service resolution fails."""
    pass


@dataclass(frozen=True)
class RunningContainer:
    """Metadata for one running container from a single runtime snapshot."""

    container_id: str
    name: str
    labels: dict[str, str]


class _UnixHTTPConnection(http.client.HTTPConnection):
    """HTTP/1.1 connection over a local Unix domain socket."""

    def __init__(self, socket_path: str, timeout: float = 10.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(self.timeout)
            sock.connect(self._socket_path)
        except BaseException:
            sock.close()
            raise
        self.sock = sock


def _is_unix_socket(path: str) -> bool:
    """Whether *path* exists and is a Unix domain socket."""
    try:
        return stat.S_ISSOCK(os.stat(path).st_mode)
    except OSError:
        return False


_SOCKET_CACHE_LOCK = threading.Lock()
_SOCKET_PATH_CACHE: dict[tuple[str, ...], str | None] = {}
_SOCKET_ENV_KEYS = (
    "CONTAINER_HOST",
    "CONTAINER_CONNECTION",
    "CONTAINERS_CONF",
    "PODMAN_CONNECTIONS_CONF",
    "XDG_RUNTIME_DIR",
    "XDG_CONFIG_HOME",
)


def _socket_cache_key(runtime: str) -> tuple[str, ...]:
    """Cache key capturing Podman's client endpoint environment."""
    return (runtime, *(os.environ.get(name, "") for name in _SOCKET_ENV_KEYS))


def _clear_socket_cache() -> None:
    """Clear the cached Podman socket lookup (for tests)."""
    with _SOCKET_CACHE_LOCK:
        _SOCKET_PATH_CACHE.clear()


def _invalidate_socket_cache(runtime: str) -> None:
    """Evict cached socket paths for *runtime* after a socket error."""
    with _SOCKET_CACHE_LOCK:
        for key in [k for k in _SOCKET_PATH_CACHE if k[0] == runtime]:
            del _SOCKET_PATH_CACHE[key]


def _podman_socket_path(runtime: str) -> str | None:
    """Local Podman Unix socket path matching the client's active engine, or None.

    When ``CONTAINER_CONNECTION`` is unset and ``CONTAINER_HOST`` is set,
    ``unix://`` targets the local socket directly (important inside session
    containers) and non-Unix schemes defer to the CLI. Otherwise queries
    ``runtime info --format json`` once per process environment so
    ``containers.conf`` / ``podman system connection default`` cannot disagree
    with CLI calls, skipping the socket whenever ``serviceIsRemote`` is true.
    """
    if os.path.basename(runtime) != "podman":
        return None
    if not (os.environ.get("CONTAINER_CONNECTION") or "").strip():
        container_host = (os.environ.get("CONTAINER_HOST") or "").strip()
        if container_host:
            if container_host.startswith("unix://"):
                candidate = container_host[len("unix://"):]
                return candidate if _is_unix_socket(candidate) else None
            return None

    cache_key = _socket_cache_key(runtime)
    with _SOCKET_CACHE_LOCK:
        if cache_key in _SOCKET_PATH_CACHE:
            cached = _SOCKET_PATH_CACHE[cache_key]
            if cached is None or _is_unix_socket(cached):
                return cached
            del _SOCKET_PATH_CACHE[cache_key]

    try:
        result = subprocess.run(
            [runtime, "info", "--format", "json"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (subprocess.SubprocessError, FileNotFoundError, OSError) as exc:
        logger.debug("podman_socket_info_failed runtime=%s error=%s", runtime, exc)
        return None

    if result.returncode != 0:
        logger.debug(
            "podman_socket_info_exited runtime=%s returncode=%s",
            runtime,
            result.returncode,
        )
        return None

    try:
        payload = json.loads(result.stdout)
    except (ValueError, TypeError) as exc:
        logger.debug("podman_socket_info_bad_json runtime=%s error=%s", runtime, exc)
        return None

    host = payload.get("host") if isinstance(payload, dict) else None
    if not isinstance(host, dict):
        return None

    if host.get("serviceIsRemote"):
        resolved: str | None = None
        logger.debug("podman_socket_skipped_remote runtime=%s", runtime)
    else:
        remote_socket = host.get("remoteSocket")
        path = (
            (remote_socket.get("path") or "").strip()
            if isinstance(remote_socket, dict)
            else ""
        )
        exists = remote_socket.get("exists") if isinstance(remote_socket, dict) else None
        resolved = path if (path and exists is not False and _is_unix_socket(path)) else None

    with _SOCKET_CACHE_LOCK:
        _SOCKET_PATH_CACHE[cache_key] = resolved
    return resolved


def _unix_http_get_json(
    socket_path: str, path: str, *, timeout: float = 10.0
) -> object:
    """Issue a GET request over *socket_path* and decode the JSON response."""
    conn = _UnixHTTPConnection(socket_path, timeout=timeout)
    try:
        conn.request("GET", path, headers={"Host": "localhost", "Connection": "close"})
        resp = conn.getresponse()
        body = resp.read()
        if resp.status != 200:
            raise OSError(f"HTTP {resp.status} from {socket_path}{path}")
        return json.loads(body.decode("utf-8"))
    finally:
        conn.close()


def _parse_ps_json(payload: object) -> list[RunningContainer]:
    """Normalize libpod HTTP JSON and `podman ps --format json` output."""
    if payload is None:
        return []
    if not isinstance(payload, list):
        raise ValueError("expected JSON list of containers")

    containers: list[RunningContainer] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("Id") or item.get("ID") or "").strip()
        if not cid:
            continue
        name = ""
        raw_names = item.get("Names")
        if isinstance(raw_names, list):
            for entry in raw_names:
                if isinstance(entry, str) and entry.strip():
                    name = entry.strip().lstrip("/")
                    break
        elif isinstance(raw_names, str) and raw_names.strip():
            name = raw_names.strip().lstrip("/")
        if not name and isinstance(item.get("Name"), str):
            name = item["Name"].strip().lstrip("/")
        raw_labels = item.get("Labels")
        labels = (
            {str(k): str(v) for k, v in raw_labels.items() if v is not None}
            if isinstance(raw_labels, dict)
            else {}
        )
        containers.append(
            RunningContainer(container_id=cid, name=name, labels=labels)
        )
    return containers


def _podman_ps_json(runtime: str) -> list[RunningContainer]:
    """Query running containers in one `runtime ps --format json` call."""
    try:
        result = subprocess.run(
            [runtime, "ps", "--format", "json"],
            capture_output=True, text=True, timeout=10,
        )
    except (subprocess.SubprocessError, FileNotFoundError, OSError) as e:
        raise ServiceError(f"Failed to query {runtime}: {e}")

    if result.returncode != 0:
        raise ServiceError(f"{runtime} ps failed: {result.stderr.strip()}")

    stdout = result.stdout.strip()
    if not stdout:
        return []
    try:
        return _parse_ps_json(json.loads(stdout))
    except (ValueError, TypeError) as e:
        raise ServiceError(f"Failed to parse {runtime} ps JSON output: {e}")


def list_running_containers(runtime: str) -> list[RunningContainer]:
    """Return every running container visible to *runtime* in one query."""
    sock = _podman_socket_path(runtime)
    if sock is not None:
        try:
            payload = _unix_http_get_json(
                sock, "/v4.0.0/libpod/containers/json", timeout=10.0
            )
            return _parse_ps_json(payload)
        except Exception as exc:
            logger.debug(
                "podman_socket_snapshot_failed runtime=%s socket=%s error=%s",
                runtime,
                sock,
                exc,
            )
            _invalidate_socket_cache(runtime)
    return _podman_ps_json(runtime)


def resolve_container(
    runtime: str,
    service_name: str,
    *,
    announce: bool = True,
    containers: "list[RunningContainer] | None" = None,
) -> str:
    """
    Find a running container matching the given service name.

    Match strategy (no fuzzy/substring matching — the input must be exact):
    1. Compose service label `com.docker.compose.service=<service_name>`.
    2. Exact container name `<service_name>`.

    Args:
        runtime: Container runtime ('podman')
        service_name: Compose service name OR exact container name
        announce: Whether a successful resolution prints its line to stderr.
            True for the interactive path, where the line confirms that
            `--service` found what the user meant. False for a polled caller —
            `lmer_platform.slots` probes every slot on a schedule, and a success
            line per slot per poll would bury the daemon's log. A flag rather
            than a second resolver, so the polled answer cannot drift from the
            interactive one.
        containers: Optional pre-fetched running-container snapshot to resolve
            against without issuing another runtime query.

    Returns:
        Container ID of the running container

    Raises:
        ServiceError: If no unambiguous match is found
    """
    snapshot = list_running_containers(runtime) if containers is None else containers

    # 1. Compose service label
    label_matches = [
        c for c in snapshot
        if c.labels.get(COMPOSE_SERVICE_LABEL) == service_name
    ]
    if len(label_matches) == 1:
        match = label_matches[0]
        if announce:
            print(
                f"✅ Resolved service '{service_name}' → container {match.name} "
                f"({match.container_id[:12]}) [compose label]",
                file=sys.stderr,
            )
        return match.container_id
    if len(label_matches) > 1:
        names = ", ".join(c.name for c in label_matches)
        raise ServiceError(
            f"Multiple containers share compose service label '{service_name}': "
            f"{names}. Pass an exact container name to disambiguate."
        )

    # 2. Exact container name.
    name_matches = [c for c in snapshot if c.name == service_name]
    if len(name_matches) == 1:
        match = name_matches[0]
        if announce:
            print(
                f"✅ Resolved service '{service_name}' → container {match.name} "
                f"({match.container_id[:12]})",
                file=sys.stderr,
            )
        return match.container_id

    # No match — format the error from the same snapshot with zero extra calls.
    running = [c.name for c in snapshot if c.name]
    msg = (
        f"No running container matched '{service_name}' "
        f"(checked compose service label and exact container name)"
    )
    if running:
        msg += f"\n   Running containers: {', '.join(running)}"
    else:
        msg += "\n   No containers are currently running"
    raise ServiceError(msg)


def inspect_container_workdir(runtime: str, container_id: str) -> str:
    """
    Get the working directory configured in a container.

    Args:
        runtime: Container runtime ('podman')
        container_id: Container ID to inspect

    Returns:
        Working directory path inside the container, or '/' as fallback
    """
    try:
        result = subprocess.run(
            [runtime, "inspect", container_id, "--format", "{{.Config.WorkingDir}}"],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode == 0 and result.stdout.strip():
            workdir = result.stdout.strip()
            print(f"✅ Target container workdir: {workdir}", file=sys.stderr)
            return workdir
    except Exception:
        pass

    print("⚠️  Could not determine target container workdir, using /", file=sys.stderr)
    return "/"


# --- service groups (issue #312) ---------------------------------------------


@dataclass(frozen=True)
class ServiceMember:
    """One running container of a service group.

    ``service`` is the container's compose service name — stable across a scale
    change, because it is what the stack declared rather than a function of how
    many siblings happen to be up. A container with no service label carries its
    container name here instead. ``container_name`` always names this one
    container, so it is how a replica is addressed.
    """

    service: str
    container_id: str
    container_name: str
    workdir: "str | None"


#: Field spellings for the container id in an ``inspect --format`` template,
#: tried in this order. Docker accepts both (measured against its CLI); the two
#: runtimes resolve template keys differently in principle — one against the
#: JSON key, one against the Go struct field — so rather than betting on which,
#: a template that yields no usable row is retried with the other spelling. That
#: turns a runtime-specific field name from a total failure into one wasted
#: call, and is why no caller has to know which runtime it is talking to.
_ID_FIELDS = ("{{.ID}}", "{{.Id}}")


def _inspect_all(runtime: str, container_ids: list[str]) -> list[dict]:
    """``inspect`` every id at once → ``[{id, name, workdir, labels}, …]``.

    One call whatever the member count (two only if the first id spelling yields
    nothing — see :data:`_ID_FIELDS`).

    Two deliberate tolerances, both because a group is a live stack:

    - the labels come back as ``json`` rather than through ``{{index …}}``,
      which renders ``<no value>`` or fails outright for a container with no
      labels;
    - a **partial** result is used. ``inspect a-gone b-present`` prints the
      present row, complains about the missing one on stderr and exits
      non-zero; the containers this walks came from a separate ``ps`` a moment
      earlier, so one of them being recreated in between is ordinary. Only a
      call that yields no usable row at all is an error.
    """
    if not container_ids:
        return []

    last_error = ""
    for id_field in _ID_FIELDS:
        fmt = f'{id_field}\t{{{{.Name}}}}\t{{{{.Config.WorkingDir}}}}\t{{{{json .Config.Labels}}}}'
        try:
            result = subprocess.run(
                [runtime, "inspect", *container_ids, "--format", fmt],
                capture_output=True, text=True, timeout=20,
            )
        except (subprocess.SubprocessError, FileNotFoundError) as e:
            raise ServiceError(f"Failed to inspect containers with {runtime}: {e}")

        records = _parse_inspect(result.stdout)
        if records:
            return records
        last_error = (result.stderr or "").strip() or (
            f"{runtime} inspect produced no usable rows for {fmt}"
        )

    raise ServiceError(f"{runtime} inspect failed: {last_error}")


def _parse_inspect(stdout: str) -> list[dict]:
    """The rows of an ``inspect --format`` run that are usable.

    A row whose id is empty is dropped rather than trusted: that is what a
    runtime renders when it does not know the field, and a member with no
    container id could not be exec'd into anyway.
    """
    records: list[dict] = []
    for line in stdout.strip().splitlines():
        # maxsplit, so a tab inside the JSON labels cannot truncate them.
        parts = line.split("\t", 3)
        if len(parts) < 4:
            continue
        container_id, name, workdir, labels_json = (part.strip() for part in parts)
        if not container_id or container_id == "<no value>":
            continue
        try:
            labels = json.loads(labels_json)
        except (TypeError, ValueError):
            labels = {}
        if not isinstance(labels, dict):
            labels = {}
        records.append({
            "id": container_id,
            # podman reports the name bare, docker with a leading slash.
            "name": name.lstrip("/"),
            "workdir": workdir or "/",
            "labels": labels,
        })
    return records


def resolve_group(
    runtime: str,
    project: str,
    *,
    announce: bool = True,
    containers: "list[RunningContainer] | None" = None,
    include_workdir: bool = True,
) -> list[ServiceMember]:
    """Every running member of compose project *project*.

    Sorted by service name then container name, so every listing an operator or
    an agent sees — the launch announcement, ``target-switch``, a refusal — is in
    one order.

    Members are keyed by their compose service name whatever the replica count:
    a name that changed when a sibling stopped would move under a running
    session, and would not match what a group session recorded as the services
    it holds. A scaled service therefore appears once per replica under one
    service name, and :func:`member_of` refuses that name as ambiguous while
    accepting either replica's container name.

    Args:
        runtime: Container runtime ('podman')
        project: Compose project name — the group
        announce: Whether a successful resolution prints its line to stderr,
            for the same reason :func:`resolve_container` takes the flag.
        containers: Optional pre-fetched running-container snapshot.
        include_workdir: When False, derive members directly from the snapshot
            without running `inspect`, leaving ``workdir=None`` (used when
            callers only need member names, such as slot probing).

    Raises:
        ServiceError: when the project has no running containers.
    """
    snapshot = list_running_containers(runtime) if containers is None else containers
    matched = [
        c for c in snapshot
        if c.labels.get(COMPOSE_PROJECT_LABEL) == project
    ]
    if not matched:
        members: list[ServiceMember] = []
    elif include_workdir:
        members = [
            ServiceMember(
                service=record["labels"].get(COMPOSE_SERVICE_LABEL) or record["name"],
                container_id=record["id"],
                container_name=record["name"],
                workdir=record["workdir"],
            )
            for record in _inspect_all(runtime, [c.container_id for c in matched])
        ]
    else:
        members = [
            ServiceMember(
                service=c.labels.get(COMPOSE_SERVICE_LABEL) or c.name,
                container_id=c.container_id,
                container_name=c.name,
                workdir=None,
            )
            for c in matched
        ]
    if not members:
        msg = (
            f"No running containers in compose project {project!r} "
            f"(matched on the {COMPOSE_PROJECT_LABEL} label)"
        )
        projects = sorted({
            p for p in (c.labels.get(COMPOSE_PROJECT_LABEL) for c in snapshot) if p
        })
        if projects:
            msg += f"\n   Running compose projects: {', '.join(projects)}"
        else:
            msg += "\n   No compose project has a running container"
        raise ServiceError(msg)

    members.sort(key=lambda member: (member.service, member.container_name))
    if announce:
        print(
            f"✅ Resolved service group '{project}' → {len(members)} containers: "
            f"{', '.join(describe_members(members))}",
            file=sys.stderr,
        )
    return members


def describe_members(members: list[ServiceMember]) -> list[str]:
    """One entry per service, replicas named — the listing every caller shows."""
    counts = Counter(member.service for member in members)
    out: list[str] = []
    for service, count in sorted(counts.items()):
        if count == 1:
            out.append(service)
            continue
        replicas = ", ".join(
            member.container_name for member in members
            if member.service == service
        )
        out.append(f"{service} ({count} replicas: {replicas})")
    return out


def member_names(members: list[ServiceMember]) -> list[str]:
    """Every name these containers can be addressed by, service names first.

    Both spellings, because both reach the same container: a slot's preset may
    name a compose service or an exact container name (:func:`resolve_container`
    takes either), so a group session holding these containers has to be
    understood as holding both spellings of each.
    """
    services = sorted({member.service for member in members})
    names = sorted(
        {member.container_name for member in members} - set(services)
    )
    return services + names


def member_of(members: list[ServiceMember], service: str) -> ServiceMember:
    """The member named *service*, or a :class:`ServiceError` listing the group.

    Accepts a compose service name, or a container name for a replica of a
    scaled service. A service name carrying more than one container is refused
    rather than resolved to one of them — the same answer
    :func:`resolve_container` gives for the same ambiguity, and for the same
    reason: nobody asked for *that* replica.

    Membership is checked against the resolved group rather than by resolving
    the name on its own: ``--service`` naming a container outside the group
    would otherwise start a session whose first ``target-switch`` moves it
    somewhere it can never move back to.
    """
    by_service = [member for member in members if member.service == service]
    if len(by_service) == 1:
        return by_service[0]
    if len(by_service) > 1:
        replicas = ", ".join(member.container_name for member in by_service)
        raise ServiceError(
            f"Service {service!r} has {len(by_service)} running replicas — name "
            f"one of them instead: {replicas}"
        )

    for member in members:
        if member.container_name == service:
            return member

    raise ServiceError(
        f"Service {service!r} is not a running member of this group — "
        f"members are: {', '.join(describe_members(members))}"
    )
