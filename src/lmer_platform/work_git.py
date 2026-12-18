"""The platform's git server for a local work repo (#726).

A local work repo is opened only by the platform's own git processes. Sessions
reach it through a unix socket: each connection names one service on its first
line, ``git-upload-pack`` or ``git-receive-pack``, and gets that service run on
the repo with the connection as its stdin and stdout. The client never names a
repo. Started by ``lmer platform run`` only when the work repo is local; a
hosted work repo starts nothing. See docs/LOCAL-WORK-REPO.md.
"""

from __future__ import annotations

import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

from lmer_cli import local_work_repo

from . import store

logger = logging.getLogger(__name__)

SERVICES = {"git-upload-pack": "upload-pack", "git-receive-pack": "receive-pack"}
HEADER_MAX_BYTES = 64
# For the whole service line, which the bridge sends as soon as it connects.
HEADER_TIMEOUT_SECONDS = 10.0
MAX_CONNECTIONS = 16
# Each connection's service, and every process it started, is ended at this
# age. That bounds a connection, not a session: receive-pack has no idle
# timeout, so a session that keeps reconnecting can keep holding slots.
CONNECTION_MAX_SECONDS = 900
UPLOAD_IDLE_SECONDS = 120
# How long an ended service's processes get to exit before the slot is freed
# regardless: one stuck in the kernel outlives SIGKILL. A process that left the
# group (a hook's `setsid` job) is not waited for at all.
GROUP_EXIT_SECONDS = 10.0
_GUARD = Path(__file__).with_name("work_git_guard.py")
# The client's EOF waits on this poll after its service exits.
_EXIT_POLL_SECONDS = 0.02
ACCEPT_BACKOFF_SECONDS = (0.05, 2.0)
# A refused client's unread bytes are drained on the accept thread, so a client
# that keeps writing must not hold it: at most this much, for at most this long.
REFUSED_DRAIN_MAX_BYTES = 64 * 1024
REFUSED_DRAIN_SECONDS = 0.5
# Forced on every service run, whatever the repo's own config says: the repo
# may predate `lmer work-repo init` or have had a setting unset.
SERVER_CONFIG = (
    *local_work_repo.INIT_CONFIG,
    ("receive.maxInputSize", "1g"),
    ("receive.denyDeleteCurrent", "refuse"),
)
BUSY_MESSAGE = "the platform's git server is busy (every connection slot is in use); retry shortly"
BAD_HEADER_MESSAGE = "the platform's git socket serves git-upload-pack and git-receive-pack only"
START_FAILED_MESSAGE = "the platform's git server could not start {service}; see the platform log"


def _service_argv(service: str, repo: Path) -> list:
    argv = ["git"]
    for key, value in SERVER_CONFIG:
        argv += ["-c", f"{key}={value}"]
    argv.append(service)
    if service == "upload-pack":
        argv.append(f"--timeout={UPLOAD_IDLE_SECONDS}")
    return argv + [str(repo)]


def _git_env() -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _read_header(conn: socket.socket) -> Optional[str]:
    """The service line, read one byte at a time so nothing past it is consumed."""
    deadline = time.monotonic() + HEADER_TIMEOUT_SECONDS
    data = b""
    while len(data) <= HEADER_MAX_BYTES:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        conn.settimeout(remaining)
        try:
            byte = conn.recv(1)
        except (socket.timeout, OSError):
            return None
        if not byte:
            return None
        if byte == b"\n":
            return data.decode("ascii", "replace")
        data += byte
    return None


def _refuse(conn: socket.socket, message: str) -> None:
    """Send git an ``ERR`` pkt-line, which it prints as ``remote error: ...``.

    Without it the client sees a bare EOF and blames access rights.
    """
    payload = f"ERR {message}\n".encode("utf-8")
    try:
        conn.settimeout(1.0)
        conn.sendall(f"{len(payload) + 4:04x}".encode("ascii") + payload)
    except OSError:
        pass


def _close_refused(conn: socket.socket) -> None:
    """Close after a refusal sent before the service line was read.

    Closing with unread bytes makes the peer's next read fail with
    ECONNRESET, so the EOF goes first and what the client has sent is
    drained, within a bound. The client's own bytes may still arrive after;
    the bridge reads that reset as the end of the stream.
    """
    drained = 0
    deadline = time.monotonic() + REFUSED_DRAIN_SECONDS
    try:
        conn.shutdown(socket.SHUT_WR)
        conn.setblocking(False)
        while drained < REFUSED_DRAIN_MAX_BYTES and time.monotonic() < deadline:
            chunk = conn.recv(4096)
            if not chunk:
                break
            drained += len(chunk)
    except OSError:
        pass
    conn.close()


def _group_running(pgid: int) -> bool:
    """Whether a process of group *pgid* is still running (zombies don't count).

    Read from /proc; where there is none, SIGKILL is taken as the end.
    """
    try:
        names = os.listdir("/proc")
    except OSError:
        return False
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", "rb") as handle:
                stat = handle.read()
        except OSError:
            continue
        # "pid (comm) state ppid pgrp ...": comm may hold spaces and parentheses.
        fields = stat[stat.rfind(b")") + 2:].split()
        if len(fields) > 2 and fields[0] not in (b"Z", b"X") and int(fields[2]) == pgid:
            return True
    return False


def _exited(pid: int) -> bool:
    """Whether *pid* has exited, leaving it unreaped so its pid stays reserved."""
    try:
        return os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
    except ChildProcessError:
        return True


class _Service:
    """One running service: its process group, and the connection it serves."""

    def __init__(self, proc: subprocess.Popen, conn: socket.socket) -> None:
        self.proc = proc
        self.conn = conn
        self.stderr = b""
        # Read without blocking from the poll loop, never by a thread the close
        # must wait for: a hook's detached job can hold the pipe open for life.
        os.set_blocking(proc.stderr.fileno(), False)

    def read_stderr(self) -> None:
        while True:
            try:
                chunk = os.read(self.proc.stderr.fileno(), 4096)
            except OSError:  # BlockingIOError included: nothing more for now
                return
            if not chunk:
                return
            if len(self.stderr) < 4096:
                self.stderr += chunk

    def kill_group(self) -> None:
        """Kill every process in the service's process group.

        Called only while the service's leader is unreaped, so its pid, the
        group id, cannot have been reused.
        """
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    def end(self) -> None:
        """End the connection and every process of the service.

        The shutdown acts on the socket itself, so it reaches every process
        holding a copy of it. Called only while the service's leader is
        unreaped, so its pid, the group id, cannot have been reused.
        """
        try:
            self.conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.kill_group()


class WorkGitServer:
    def __init__(self, repo: Path, platform_dir: Optional[Path] = None) -> None:
        self.repo = Path(repo)
        base = Path(platform_dir) if platform_dir is not None else store.platform_dir()
        self.work_git_dir = local_work_repo.work_git_dir(base)
        self.directory = local_work_repo.host_socket_dir(base)
        # The record of which repo is served is a host path: it stays out of
        # the socket directory, which sessions get mounted. The launch compares
        # it with its own LMER_WORK_REPO so a session never pushes into a repo
        # it did not name.
        self.served_file = self.work_git_dir / local_work_repo.SERVED_FILE
        self.path = self.directory / local_work_repo.SOCKET_NAME
        self._listener: Optional[socket.socket] = None
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self._thread: Optional[threading.Thread] = None
        # Guards _services, _unserved and _stopping. A service's leader is
        # reaped only under it, and stop() signals groups only under it.
        self._lock = threading.Lock()
        self._services: dict = {}
        # Connections still in their service line, which stop() cuts short.
        self._unserved: set = set()
        self._workers: set = set()
        self._stopping = False
        # Every service's guard holds the read end; only this process holds the
        # write end, so the kernel closes it however the platform ends.
        self._alive: Optional[tuple] = None

    def start(self) -> "WorkGitServer":
        local_work_repo.check(self.repo)
        # Owner-only, so the open socket directory below is reachable by no
        # other host user, whatever created the levels above it.
        store.ensure_state_dir(self.work_git_dir)
        self.directory.mkdir(exist_ok=True)
        # Open so any container uid can connect through the bind mount.
        self.directory.chmod(0o755)
        if self.path.exists() or self.path.is_symlink():
            if local_work_repo.socket_answers(self.path):
                raise RuntimeError(f"another process is already serving {self.path}")
            self.path.unlink()
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(self.path))
        self.path.chmod(0o666)
        listener.listen(MAX_CONNECTIONS)
        self.served_file.write_text(f"{self.repo}\n", encoding="utf-8")
        self._alive = os.pipe()
        self._listener = listener
        self._thread = threading.Thread(target=self._accept_loop, name="work-git", daemon=True)
        self._thread.start()
        logger.info("platform_work_git_serving repo=%s socket=%s", self.repo, self.path)
        return self

    def stop(self) -> None:
        """Stop accepting, and end every service in progress with its processes."""
        listener, self._listener = self._listener, None
        if listener is None:
            return
        try:
            # Wakes the accept loop; a plain close leaves it blocked.
            listener.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        listener.close()
        for leftover in (self.path, self.served_file):
            try:
                leftover.unlink()
            except OSError:
                pass
        with self._lock:
            self._stopping = True
            for service in self._services.values():
                service.end()
            for conn in self._unserved:
                try:
                    conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            workers = list(self._workers)
            # Under the lock, so no service starts with a closed or reused fd.
            for fd in self._alive or ():
                os.close(fd)
            self._alive = None
        if self._thread is not None:
            self._thread.join(timeout=5)
        deadline = time.monotonic() + GROUP_EXIT_SECONDS + 5
        for worker in workers:
            worker.join(timeout=max(0.0, deadline - time.monotonic()))

    def _accept_loop(self) -> None:
        listener = self._listener
        backoff = ACCEPT_BACKOFF_SECONDS[0]
        while listener is not None and self._listener is listener:
            try:
                conn, _ = listener.accept()
            except OSError as exc:
                if self._listener is not listener:
                    return
                # EMFILE, ENOMEM and the like pass; giving up would leave the
                # socket bound and every session's git hanging on it.
                logger.warning("platform_work_git_accept_failed error=%s retry_in=%.2fs", exc, backoff)
                time.sleep(backoff)
                backoff = min(backoff * 2, ACCEPT_BACKOFF_SECONDS[1])
                continue
            backoff = ACCEPT_BACKOFF_SECONDS[0]
            if not self._slots.acquire(blocking=False):
                logger.warning("platform_work_git_refused reason=busy limit=%d", MAX_CONNECTIONS)
                _refuse(conn, BUSY_MESSAGE)
                _close_refused(conn)
                continue
            worker = threading.Thread(target=self._serve, args=(conn,), daemon=True)
            with self._lock:
                self._workers.add(worker)
                self._unserved.add(conn)
            worker.start()

    def _serve(self, conn: socket.socket) -> None:
        started = [False]
        try:
            try:
                header = _read_header(conn)
                with self._lock:
                    self._unserved.discard(conn)
                service = SERVICES.get(header or "")
                if service is None:
                    logger.warning("platform_work_git_refused header=%r", (header or "")[:HEADER_MAX_BYTES])
                    _refuse(conn, BAD_HEADER_MESSAGE)
                    return
                conn.settimeout(None)
                self._run(service, conn, started)
            except Exception:
                logger.exception("platform_work_git_connection_failed")
            finally:
                # Release the slot while the connection is still open, after _run
                # has ended and reaped the service's process group: the client
                # only sees EOF once its slot is already free, so sequential
                # operations cannot pile up past MAX_CONNECTIONS.
                self._slots.release()
                with self._lock:
                    self._unserved.discard(conn)
                    self._workers.discard(threading.current_thread())
        finally:
            if started[0]:
                # Reaches any detached process that still holds a dup of the
                # socket (e.g. a hook's setsid job) so the client gets EOF,
                # strictly after the slot is released above.
                try:
                    conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            conn.close()

    def _run(self, service_name: str, conn: socket.socket, started: Optional[list] = None) -> None:
        with self._lock:
            if self._stopping:
                return
            alive = self._alive[0]
            try:
                proc = subprocess.Popen(
                    [sys.executable, "-I", str(_GUARD), str(alive), *_service_argv(service_name, self.repo)],
                    stdin=conn.fileno(),
                    stdout=conn.fileno(),
                    stderr=subprocess.PIPE,
                    env=_git_env(),
                    pass_fds=(alive,),
                    # Its own process group, led by the guard, so the cap, stop()
                    # and the platform's death reach index-pack, unpack-objects
                    # and hooks as well as git itself.
                    start_new_session=True,
                )
            except OSError as exc:
                proc = None
                failure = exc
            else:
                if started is not None:
                    started[0] = True
                service = _Service(proc, conn)
                self._services[proc.pid] = service
        if proc is None:
            logger.warning("platform_work_git_start_failed service=%s error=%s", service_name, failure)
            _refuse(conn, START_FAILED_MESSAGE.format(service=f"git-{service_name}"))
            return
        deadline = time.monotonic() + CONNECTION_MAX_SECONDS
        timed_out = False
        exited = False
        try:
            while not _exited(proc.pid):
                if time.monotonic() >= deadline:
                    timed_out = True
                    logger.warning(
                        "platform_work_git_timed_out service=%s limit=%ds", service_name, CONNECTION_MAX_SECONDS
                    )
                    break
                service.read_stderr()
                time.sleep(_EXIT_POLL_SECONDS)
            else:
                exited = True
        finally:
            if exited:
                service.kill_group()
            else:
                # On timeout or unexpected error, shut down the socket at once
                # so processes blocked reading from conn unwind immediately.
                service.end()
            gone_by = time.monotonic() + GROUP_EXIT_SECONDS
            lingering = _group_running(proc.pid)
            while lingering and time.monotonic() < gone_by:
                time.sleep(_EXIT_POLL_SECONDS)
                lingering = _group_running(proc.pid)
            if lingering:
                logger.warning("platform_work_git_group_lingering service=%s pgid=%d", service_name, proc.pid)
            # Waited for outside the lock, as a leader stuck past SIGKILL would
            # otherwise hold stop(), every new service and the accept loop; it
            # stays unreaped, so its pid is still not reusable, until below.
            try:
                os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT)
            except ChildProcessError:
                pass
            with self._lock:
                returncode = proc.wait()
                self._services.pop(proc.pid, None)
            service.read_stderr()
            proc.stderr.close()
        if not timed_out:
            logger.info(
                "platform_work_git_served service=%s rc=%d%s",
                service_name,
                returncode,
                f" stderr={service.stderr.decode('utf-8', 'replace')[:500]!r}" if returncode else "",
            )


def serve(config) -> Optional[WorkGitServer]:
    """Start the server when *config* names a local work repo; otherwise None."""
    try:
        repo = local_work_repo.local_path(config.work_repo_url)
    except local_work_repo.LocalWorkRepoError as exc:
        logger.warning("platform_work_git_not_started error=%s", exc)
        return None
    if repo is None:
        return None
    return WorkGitServer(repo).start()
