"""The platform's git server for a local work repo, with real git (#726).

Sessions reach the repo only through this server: clone, fetch and push go
through the ``ext::`` bridge (libexec/lmer-work-git) to the socket, and the
platform runs upload-pack or receive-pack on the repo.
"""

from __future__ import annotations

import errno
import os
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from types import SimpleNamespace

import pytest

from lmer_cli import local_work_repo as lwr
from lmer_platform import daemon, work_git
from tests.timing_budgets import QUIET, TEARDOWN_BOUND, outlast
from work_repo import git_ops

BRIDGE = Path(__file__).resolve().parent.parent / "libexec" / "lmer-work-git"
_IDENT = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
#: Generous on purpose: a loaded host has to fit a real clone and push in it.
WAIT_SECONDS = 60


def _git(*args, cwd=None, check=True):
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=check, timeout=WAIT_SECONDS
    )


@pytest.fixture
def platform_dir():
    # AF_UNIX paths hold 108 bytes; pytest's tmp_path can exceed that.
    path = Path(tempfile.mkdtemp(prefix="lwg-"))
    yield path
    shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "work.git"
    lwr.init(path)
    return path


@pytest.fixture
def server(repo, platform_dir):
    srv = work_git.WorkGitServer(repo, platform_dir).start()
    yield srv
    srv.stop()


def _url(server) -> str:
    return f"ext::python3 {BRIDGE} --socket {server.path} %S"


def _clone(server, dest: Path) -> Path:
    _git("clone", "-q", "-c", "protocol.ext.allow=always", _url(server), str(dest))
    _identify(dest)
    return dest


def _identify(clone: Path) -> None:
    """A clone's own identity, as a session's comes from its gitconfig.

    ``work``'s push path rebases, which needs a committer; a host or CI
    runner may have no global identity to fall back on.
    """
    _git("config", "user.name", "t", cwd=clone)
    _git("config", "user.email", "t@example.invalid", cwd=clone)


def _commit(clone: Path, name: str) -> None:
    (clone / name).write_text(name)
    _git("add", name, cwd=clone)
    _git(*_IDENT, "commit", "-q", "-m", name, cwd=clone)


def _subjects(repo: Path) -> list:
    return _git("--git-dir", str(repo), "log", "--format=%s", "main").stdout.split()


def test_a_session_clones_pushes_main_and_deletes_a_branch(server, repo, tmp_path):
    clone = _clone(server, tmp_path / "w")
    _commit(clone, "first.md")
    _git("push", "-q", "origin", "HEAD:main", cwd=clone)
    _git("push", "-q", "origin", "HEAD:refs/heads/side", cwd=clone)
    _git("push", "-q", "origin", ":refs/heads/side", cwd=clone)

    assert _subjects(repo) == ["first.md"]
    branches = _git("--git-dir", str(repo), "for-each-ref", "--format=%(refname)").stdout.split()
    assert branches == ["refs/heads/main"]
    assert _git("config", "--get", "protocol.ext.allow", cwd=clone).stdout.strip() == "always"


def test_concurrent_publishers_serialise_through_the_platform(server, repo, tmp_path):
    seed = _clone(server, tmp_path / "seed")
    _commit(seed, "README.md")
    _git("push", "-q", "origin", "HEAD:main", cwd=seed)
    clones = [_clone(server, tmp_path / f"w{i}") for i in range(4)]
    for i, clone in enumerate(clones):
        _commit(clone, f"w{i}.md")
    results: dict = {}

    def publish(i, clone):
        results[i] = git_ops._push_with_rebase_retries(clone, "work")

    threads = [threading.Thread(target=publish, args=(i, c)) for i, c in enumerate(clones)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=300)

    # Four pushers at once can exhaust the publication path's retries, as on a
    # forge; a failure must be loud and keep the commit, and a later publish lands it.
    assert set(results) == {0, 1, 2, 3}
    assert any(rc == 0 for rc in results.values())
    for i, rc in results.items():
        if rc != 0:
            assert f"w{i}.md" in _git("log", "--format=%s", cwd=clones[i]).stdout.split()
            assert git_ops._push_with_rebase_retries(clones[i], "work") == 0
    assert sorted(_subjects(repo)) == ["README.md", "w0.md", "w1.md", "w2.md", "w3.md"]


def test_sequential_git_calls_cannot_outrun_slot_release(repo, platform_dir, tmp_path, monkeypatch):
    # With one slot and a slow teardown scan, the client must not get EOF and
    # exit/reconnect before the server has returned its slot to the semaphore.
    monkeypatch.setattr(work_git, "MAX_CONNECTIONS", 1)
    real_group_running = work_git._group_running

    def slow_group_running(pgid):
        time.sleep(0.3)
        return real_group_running(pgid)

    monkeypatch.setattr(work_git, "_group_running", slow_group_running)
    srv = work_git.WorkGitServer(repo, platform_dir).start()
    events = []
    real_slots = srv._slots

    class _TrackedSlots:
        def acquire(self, blocking=True):
            ok = real_slots.acquire(blocking=blocking)
            if ok:
                events.append("slot_acquired")
            return ok

        def release(self):
            events.append("slot_released")
            real_slots.release()

    srv._slots = _TrackedSlots()
    try:
        clone = _clone(srv, tmp_path / "w")
        assert events[-1] == "slot_released", events
        events.append("client_done")
        _commit(clone, "one.md")
        _git("push", "-q", "origin", "HEAD:main", cwd=clone)
        assert events[-1] == "slot_released", events
        events.append("client_done")
        for _ in range(5):
            listed = _git("-c", "protocol.ext.allow=always", "ls-remote", _url(srv), check=False)
            assert listed.returncode == 0, listed.stderr
            assert events[-1] == "slot_released", events
            events.append("client_done")
    finally:
        srv.stop()


def test_a_corrupt_object_is_rejected_by_fsck(server, repo, tmp_path):
    clone = _clone(server, tmp_path / "w")
    tree = _git("write-tree", cwd=clone).stdout.strip()
    # A commit with no author line: git can store it with --literally, and
    # receive.fsckObjects refuses it.
    body = f"tree {tree}\ncommitter t <t@example.invalid> 0 +0000\n\nbroken\n"
    bad = subprocess.run(
        ["git", "hash-object", "-t", "commit", "-w", "--literally", "--stdin"],
        cwd=clone, input=body, capture_output=True, text=True, check=True,
    ).stdout.strip()

    pushed = _git("push", "origin", f"{bad}:refs/heads/main", cwd=clone, check=False)

    assert pushed.returncode != 0
    assert _git("--git-dir", str(repo), "rev-parse", "--verify", "-q", "main", check=False).returncode != 0


def test_the_server_forces_its_settings_on_a_repo_that_lacks_them(repo, platform_dir, tmp_path):
    for key, _ in lwr.INIT_CONFIG:
        _git("--git-dir", str(repo), "config", "--unset", key)
    srv = work_git.WorkGitServer(repo, platform_dir).start()
    try:
        clone = _clone(srv, tmp_path / "w")
        tree = _git("write-tree", cwd=clone).stdout.strip()
        body = f"tree {tree}\ncommitter t <t@example.invalid> 0 +0000\n\nbroken\n"
        bad = subprocess.run(
            ["git", "hash-object", "-t", "commit", "-w", "--literally", "--stdin"],
            cwd=clone, input=body, capture_output=True, text=True, check=True,
        ).stdout.strip()
        assert _git("push", "origin", f"{bad}:refs/heads/main", cwd=clone, check=False).returncode != 0
    finally:
        srv.stop()


def test_the_default_branch_cannot_be_deleted_whatever_the_repo_says(repo, platform_dir, tmp_path):
    _git("--git-dir", str(repo), "config", "receive.denyDeleteCurrent", "ignore")
    srv = work_git.WorkGitServer(repo, platform_dir).start()
    try:
        clone = _clone(srv, tmp_path / "w")
        _commit(clone, "first.md")
        _git("push", "-q", "origin", "HEAD:main", cwd=clone)
        assert _git("push", "origin", ":main", cwd=clone, check=False).returncode != 0
    finally:
        srv.stop()
    assert _subjects(repo) == ["first.md"]


def test_a_session_cannot_rewrite_the_history_of_main(server, repo, tmp_path):
    clone = _clone(server, tmp_path / "w")
    _commit(clone, "first.md")
    _git("push", "-q", "origin", "HEAD:main", cwd=clone)
    _git("checkout", "-q", "--orphan", "orphan", cwd=clone)
    _commit(clone, "orph.md")

    forced = _git("push", "-f", "origin", "HEAD:main", cwd=clone, check=False)

    assert forced.returncode != 0
    assert _subjects(repo) == ["first.md"]


def test_a_connection_is_cut_at_the_wall_clock_cap(server, monkeypatch):
    monkeypatch.setattr(work_git, "CONNECTION_MAX_SECONDS", 1)
    started = time.monotonic()
    # receive-pack advertises its refs and then waits for commands forever.
    _raw(server, b"git-receive-pack\n")
    assert time.monotonic() - started < WAIT_SECONDS


def test_upload_pack_runs_with_an_idle_timeout(repo):
    argv = work_git._service_argv("upload-pack", repo)
    assert f"--timeout={work_git.UPLOAD_IDLE_SECONDS}" in argv
    assert "receive.maxInputSize=1g" in argv


def _raw(server, payload: bytes, *, wait: float = WAIT_SECONDS) -> bytes:
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.settimeout(wait)
    conn.connect(str(server.path))
    try:
        if payload:
            conn.sendall(payload)
        chunks = []
        while True:
            try:
                chunk = conn.recv(4096)
            except ConnectionResetError:
                # Closed with our bytes unread: still closed unanswered.
                chunk = b""
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)
    finally:
        conn.close()


def _err_pkt(message: str) -> bytes:
    payload = f"ERR {message}\n".encode()
    return f"{len(payload) + 4:04x}".encode() + payload


@pytest.mark.parametrize(
    "header",
    [b"sh -c id\n", b"git-upload-archive\n", b"upload-pack\n", b"git-receive-pack /etc\n"],
)
def test_anything_but_the_two_services_gets_only_a_refusal(server, header):
    assert _raw(server, header) == _err_pkt(work_git.BAD_HEADER_MESSAGE)


def test_an_oversized_header_gets_only_a_refusal(server):
    assert _raw(server, b"git-upload-pack" + b"x" * 200 + b"\n") == _err_pkt(work_git.BAD_HEADER_MESSAGE)


def test_a_silent_client_is_dropped_after_the_header_time_limit(server, monkeypatch):
    monkeypatch.setattr(work_git, "HEADER_TIMEOUT_SECONDS", 0.5)
    started = time.monotonic()
    assert _raw(server, b"") == _err_pkt(work_git.BAD_HEADER_MESSAGE)
    assert time.monotonic() - started < WAIT_SECONDS


def test_a_drip_fed_header_is_cut_at_one_deadline_for_the_whole_line(server, monkeypatch):
    # Every gap is under the limit; together they pass it. A per-byte timeout
    # would let the line through and serve upload-pack.
    monkeypatch.setattr(work_git, "HEADER_TIMEOUT_SECONDS", 1.0)
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.settimeout(WAIT_SECONDS)
    conn.connect(str(server.path))
    try:
        for byte in b"git-upload-pack\n":
            try:
                conn.sendall(bytes([byte]))
            except OSError:
                break  # the server has already closed
            time.sleep(0.4)
        received = b""
        while True:
            try:
                chunk = conn.recv(4096)
            except ConnectionResetError:
                chunk = b""
            if not chunk:
                break
            received += chunk
    finally:
        conn.close()
    assert received == _err_pkt(work_git.BAD_HEADER_MESSAGE)


def test_a_busy_server_tells_git_why(repo, platform_dir, tmp_path, monkeypatch):
    monkeypatch.setattr(work_git, "MAX_CONNECTIONS", 1)
    monkeypatch.setattr(work_git, "HEADER_TIMEOUT_SECONDS", WAIT_SECONDS)
    srv = work_git.WorkGitServer(repo, platform_dir).start()
    holder = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        holder.connect(str(srv.path))  # holds the one slot, silent in its header
        time.sleep(0.5)
        listed = _git("-c", "protocol.ext.allow=always", "ls-remote", _url(srv), check=False)
    finally:
        holder.close()
        srv.stop()
    assert listed.returncode != 0
    assert "remote error: the platform's git server is busy" in listed.stderr, listed.stderr


def test_a_service_that_cannot_start_tells_git_why(server, monkeypatch):
    real = subprocess.Popen

    def popen(args, *rest, **kwargs):
        # Only the service's guard fails; the test's own git still runs.
        if str(work_git._GUARD) in args:
            raise OSError(errno.EMFILE, "Too many open files")
        return real(args, *rest, **kwargs)

    monkeypatch.setattr(work_git.subprocess, "Popen", popen)
    listed = _git("-c", "protocol.ext.allow=always", "ls-remote", _url(server), check=False)
    assert listed.returncode != 0
    expected = work_git.START_FAILED_MESSAGE.format(service="git-upload-pack")
    assert f"remote error: {expected}" in listed.stderr, listed.stderr


def test_the_guard_tells_git_when_its_service_cannot_start():
    read_end, write_end = os.pipe()
    try:
        ran = subprocess.run(
            [sys.executable, "-I", str(work_git._GUARD), str(read_end), "lmer-no-such-service"],
            pass_fds=(read_end,), capture_output=True, timeout=WAIT_SECONDS,
        )
    finally:
        os.close(read_end)
        os.close(write_end)
    assert ran.returncode != 0
    out = ran.stdout
    assert int(out[:4], 16) == len(out) and out[4:].startswith(b"ERR "), (out, ran.stderr)
    assert b"could not start lmer-no-such-service" in out


def test_the_served_record_is_beside_the_socket_dir_not_in_it(server, repo, platform_dir):
    assert lwr.served_repo(platform_dir) == repo
    assert sorted(p.name for p in server.directory.iterdir()) == [lwr.SOCKET_NAME]
    assert lwr.serving_problem(repo, platform_dir) is None


def test_stop_removes_the_socket_and_the_record(repo, platform_dir):
    srv = work_git.WorkGitServer(repo, platform_dir).start()
    srv.stop()
    # Woken by the shutdown: a blocked accept would outlive stop()'s join.
    assert not srv._thread.is_alive()
    assert not srv.path.exists()
    assert lwr.served_repo(platform_dir) is None
    assert "lmer platform run" in lwr.serving_problem(repo, platform_dir)


def test_stop_cuts_short_a_connection_still_in_its_service_line(repo, platform_dir, monkeypatch):
    # Longer than the bound below, so waiting the header out fails the test.
    monkeypatch.setattr(work_git, "HEADER_TIMEOUT_SECONDS", outlast(TEARDOWN_BOUND))
    srv = work_git.WorkGitServer(repo, platform_dir).start()
    silent = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        silent.connect(str(srv.path))
        assert _wait_for(lambda: srv._workers), "the connection was never accepted"
        workers = list(srv._workers)
        started = time.monotonic()
        srv.stop()
        took = time.monotonic() - started
    finally:
        silent.close()
        srv.stop()
    assert took < TEARDOWN_BOUND, took
    assert not any(worker.is_alive() for worker in workers)


def test_a_second_server_on_the_same_socket_is_refused(server, repo, platform_dir):
    with pytest.raises(RuntimeError, match="already serving"):
        work_git.WorkGitServer(repo, platform_dir).start()


def test_a_stale_socket_file_is_replaced(repo, platform_dir):
    # What a daemon killed without cleaning up leaves: a socket file nobody listens on.
    stale = lwr.host_socket_dir(platform_dir) / lwr.SOCKET_NAME
    stale.parent.mkdir(parents=True)
    dead = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    dead.bind(str(stale))
    dead.close()
    assert stale.exists() and not lwr.socket_answers(stale)

    second = work_git.WorkGitServer(repo, platform_dir).start()
    try:
        assert lwr.socket_answers(second.path)
    finally:
        second.stop()


@pytest.mark.parametrize("url", ["https://gitlab.example.com/me/work.git", None, ""])
def test_nothing_is_served_for_a_hosted_or_absent_work_repo(url):
    assert work_git.serve(SimpleNamespace(work_repo_url=url)) is None


def _read_pkt_lines(conn: socket.socket) -> None:
    """Read pkt-lines up to the first flush (the ref advertisement)."""
    buffer = b""

    def take(n):
        nonlocal buffer
        while len(buffer) < n:
            chunk = conn.recv(65536)
            if not chunk:
                raise AssertionError(f"EOF inside the advertisement: {buffer!r}")
            buffer += chunk
        head, buffer = buffer[:n], buffer[n:]
        return head

    while True:
        length = int(take(4), 16)
        if length == 0:
            return
        take(length - 4)


def _stall_mid_pack(server) -> socket.socket:
    """A push that names a pack of 100000 objects, sends its header, and goes quiet.

    receive-pack hands the connection to ``index-pack --stdin``, which waits
    for the rest for as long as the client keeps the socket open.
    """
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.settimeout(WAIT_SECONDS)
    conn.connect(str(server.path))
    conn.sendall(b"git-receive-pack\n")
    _read_pkt_lines(conn)
    command = f"{'0' * 40} {'1' * 40} refs/heads/stall\0report-status\n".encode()
    conn.sendall(f"{len(command) + 4:04x}".encode() + command + b"0000")
    conn.sendall(b"PACK" + struct.pack(">II", 2, 100000))
    return conn


def _pack_processes(repo: Path) -> list:
    """index-pack / unpack-objects processes running in *repo* (any parent)."""
    target = str(repo.resolve())
    found = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            argv = Path(f"/proc/{name}/cmdline").read_bytes().split(b"\0")
            cwd = os.readlink(f"/proc/{name}/cwd")
        except OSError:
            continue
        if cwd == target and any(arg in (b"index-pack", b"unpack-objects") for arg in argv):
            found.append(int(name))
    return found


def _wait_for(predicate, seconds: float = WAIT_SECONDS) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


class _RecordingSlots:
    """The server's slots, noting what was still running at each release."""

    def __init__(self, slots, repo):
        self._slots, self._repo, self.at_release = slots, repo, []

    def acquire(self, blocking=True):
        return self._slots.acquire(blocking=blocking)

    def release(self):
        self.at_release.append(_pack_processes(self._repo))
        self._slots.release()


def test_the_cap_ends_a_stalled_push_with_every_process_it_started(server, repo, monkeypatch):
    monkeypatch.setattr(work_git, "CONNECTION_MAX_SECONDS", 2)
    slots = server._slots = _RecordingSlots(server._slots, repo)
    conn = _stall_mid_pack(server)
    try:
        assert _wait_for(lambda: _pack_processes(repo)), "the stalled push never reached index-pack"
        # The client keeps its end open: only the server can end index-pack.
        assert _wait_for(lambda: not _pack_processes(repo)), _pack_processes(repo)
        assert _wait_for(lambda: slots.at_release)
    finally:
        conn.close()
    assert slots.at_release == [[]], "a slot was freed while the service's processes ran"


def test_a_leader_that_outlives_its_kill_is_awaited_without_the_lock(server, monkeypatch):
    monkeypatch.setattr(work_git, "CONNECTION_MAX_SECONDS", 0)
    monkeypatch.setattr(work_git, "GROUP_EXIT_SECONDS", 0)
    # Stands for a leader stuck in the kernel past SIGKILL: nothing ends it
    # until the client hangs up.
    monkeypatch.setattr(work_git._Service, "end", lambda self: None)
    checked = threading.Event()
    real = work_git._group_running

    def group_running(pgid):
        checked.set()
        return real(pgid)

    monkeypatch.setattr(work_git, "_group_running", group_running)
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.settimeout(WAIT_SECONDS)
    try:
        conn.connect(str(server.path))
        conn.sendall(b"git-upload-pack\n")
        _read_pkt_lines(conn)
        assert checked.wait(WAIT_SECONDS), "the service was never ended"
        (pid,) = list(server._services)
        # Time for the service's thread to reach its wait for the leader; the
        # lock is not held during that wait, so there is no state to poll.
        time.sleep(QUIET)
        assert server._lock.acquire(timeout=TEARDOWN_BOUND), "the lock is held while the leader is awaited"
        try:
            assert not work_git._exited(pid)
        finally:
            server._lock.release()
    finally:
        conn.close()
    assert _wait_for(lambda: not server._services), "the leader was never reaped"


def test_stop_ends_a_push_in_progress_with_every_process_it_started(repo, platform_dir):
    srv = work_git.WorkGitServer(repo, platform_dir).start()
    conn = _stall_mid_pack(srv)
    try:
        assert _wait_for(lambda: _pack_processes(repo)), "the stalled push never reached index-pack"
        srv.stop()
        assert not _pack_processes(repo)
        conn.settimeout(WAIT_SECONDS)
        try:
            assert conn.recv(4096) == b""
        except ConnectionResetError:
            pass
    finally:
        conn.close()
        srv.stop()


def test_an_accept_error_is_retried_rather_than_ending_the_server(repo, platform_dir, tmp_path, monkeypatch):
    class _Flaky(socket.socket):
        failures = 2

        def accept(self):
            if _Flaky.failures:
                _Flaky.failures -= 1
                raise OSError(errno.EMFILE, "Too many open files")
            return super().accept()

    monkeypatch.setattr(work_git.socket, "socket", _Flaky)
    srv = work_git.WorkGitServer(repo, platform_dir).start()
    try:
        listed = _git("-c", "protocol.ext.allow=always", "ls-remote", _url(srv))
    finally:
        srv.stop()
    assert listed.returncode == 0
    assert _Flaky.failures == 0


def test_the_socket_dir_is_confined_by_an_owner_only_parent_whatever_the_umask(repo, platform_dir):
    base = platform_dir / "fresh" / "platform"
    previous = os.umask(0o022)
    try:
        srv = work_git.WorkGitServer(repo, base).start()
    finally:
        os.umask(previous)
    try:
        assert stat.S_IMODE(srv.work_git_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(srv.directory.stat().st_mode) == 0o755
    finally:
        srv.stop()


def test_only_the_default_branch_is_kept_from_a_rewrite(server, repo, tmp_path):
    # What docs/LOCAL-WORK-REPO.md states: no force-move of any branch; the
    # branch HEAD names can't be deleted; another branch can be deleted and
    # re-created, and a tag moved.
    clone = _clone(server, tmp_path / "w")
    _commit(clone, "first.md")
    _git("push", "-q", "origin", "HEAD:main", "HEAD:refs/heads/side", "HEAD:refs/tags/t1", cwd=clone)
    _git("checkout", "-q", "--orphan", "orphan", cwd=clone)
    _commit(clone, "orph.md")
    orphan = _git("rev-parse", "HEAD", cwd=clone).stdout.strip()

    assert _git("push", "-f", "origin", "HEAD:side", cwd=clone, check=False).returncode != 0
    assert _git("push", "origin", ":main", cwd=clone, check=False).returncode != 0
    _git("push", "-q", "origin", ":side", cwd=clone)
    _git("push", "-q", "origin", "HEAD:refs/heads/side", cwd=clone)
    _git("push", "-q", "-f", "origin", "HEAD:refs/tags/t1", cwd=clone)

    def ref(name):
        return _git("--git-dir", str(repo), "rev-parse", name).stdout.strip()

    assert ref("side") == orphan
    assert ref("refs/tags/t1") == orphan
    assert _subjects(repo) == ["first.md"]


# -- Round 2: a detached hook, the platform's death, a refusal's one line -------


def _pack_of_one_commit(tmp_path: Path) -> tuple:
    source = tmp_path / "src"
    _git("init", "-q", str(source))
    _commit(source, "one.md")
    commit = _git("rev-parse", "HEAD", cwd=source).stdout.strip()
    pack = subprocess.run(
        ["git", "pack-objects", "--stdout", "--revs", "-q"],
        cwd=source, input=f"{commit}\n".encode(), capture_output=True, check=True, timeout=WAIT_SECONDS,
    ).stdout
    return commit, pack


def test_a_detached_hook_holding_stderr_does_not_hold_the_slot(server, repo, tmp_path, monkeypatch):
    # The reviewer's reproduction: a post-receive hook `setsid`s a job without
    # redirecting it, and the push asks for report-status only, so the job's
    # fd 2 is the service's stderr pipe. The job leaves the group: killpg
    # misses it, and the server must free the slot without waiting on it.
    monkeypatch.setattr(work_git, "GROUP_EXIT_SECONDS", 1.0)
    pidfile = tmp_path / "detached.pid"
    hook = repo / "hooks" / "post-receive"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\nsetsid sh -c 'echo $$ > {pidfile}; exec sleep 120' &\n")
    hook.chmod(0o755)
    released = []
    real = server._slots

    class _Slots:
        def acquire(self, blocking=True):
            return real.acquire(blocking=blocking)

        def release(self):
            released.append(time.monotonic())
            real.release()

    server._slots = _Slots()
    commit, pack = _pack_of_one_commit(tmp_path)
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.settimeout(WAIT_SECONDS)
    try:
        conn.connect(str(server.path))
        conn.sendall(b"git-receive-pack\n")
        _read_pkt_lines(conn)
        command = f"{'0' * 40} {commit} refs/heads/nsb\0report-status\n".encode()
        conn.sendall(f"{len(command) + 4:04x}".encode() + command + b"0000" + pack)
        report = b""
        while not report.endswith(b"0000"):
            chunk = conn.recv(4096)
            assert chunk, report
            report += chunk
        assert b"ok refs/heads/nsb" in report
        assert _wait_for(pidfile.exists), "the hook's detached job never started"
        # The group is gone at once; the slot must follow within the fallback.
        assert _wait_for(lambda: released, 15), "the slot was held for the detached job's life"
    finally:
        conn.close()
        if pidfile.exists():
            try:
                os.kill(int(pidfile.read_text()), 9)
            except (ProcessLookupError, ValueError):
                pass


_SERVER_CHILD = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from lmer_platform import work_git
work_git.WorkGitServer(Path(sys.argv[2]), Path(sys.argv[3])).start()
print("ready", flush=True)
time.sleep(600)
"""


@pytest.mark.parametrize("signum", [9, 1, 15], ids=["SIGKILL", "SIGHUP", "SIGTERM"])
def test_a_push_in_progress_dies_with_the_platform_however_it_dies(repo, platform_dir, signum):
    # The reviewer's probe: the server in a process of its own, a push stalled
    # in index-pack, then that process killed with no stop() run. SIGKILL
    # stands for the OOM killer too; nothing in the platform sees either.
    src = str(Path(work_git.__file__).resolve().parents[1])
    platform = subprocess.Popen(
        [sys.executable, "-c", _SERVER_CHILD, src, str(repo), str(platform_dir)],
        stdout=subprocess.PIPE, text=True,
    )
    conn = None
    try:
        assert platform.stdout.readline().strip() == "ready"
        conn = _stall_mid_pack(SimpleNamespace(path=platform_dir / "work-git" / "socket" / "git.sock"))
        assert _wait_for(lambda: _pack_processes(repo)), "the stalled push never reached index-pack"
        platform.send_signal(signum)
        platform.wait(timeout=WAIT_SECONDS)
        # The client still holds its socket: only the platform's end can end it.
        assert _wait_for(lambda: not _pack_processes(repo), 15), _pack_processes(repo)
    finally:
        if conn is not None:
            conn.close()
        if platform.poll() is None:
            platform.kill()
            platform.wait(timeout=WAIT_SECONDS)
        for pid in _pack_processes(repo):
            try:
                os.killpg(os.getpgid(pid), 9)
            except (ProcessLookupError, PermissionError):
                pass


def test_a_busy_refusal_reaches_git_as_one_line(repo, platform_dir, monkeypatch):
    # Repeated: the reset it fixes was the common interleaving, not a rare one.
    monkeypatch.setattr(work_git, "MAX_CONNECTIONS", 1)
    monkeypatch.setattr(work_git, "HEADER_TIMEOUT_SECONDS", WAIT_SECONDS)
    srv = work_git.WorkGitServer(repo, platform_dir).start()
    holder = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        holder.connect(str(srv.path))
        time.sleep(0.5)
        results = [
            _git("-c", "protocol.ext.allow=always", "ls-remote", _url(srv), check=False) for _ in range(5)
        ]
    finally:
        holder.close()
        srv.stop()
    for listed in results:
        assert listed.returncode != 0
        assert listed.stderr == f"fatal: remote error: {work_git.BUSY_MESSAGE}\n", listed.stderr


class _Flood:
    """A refused client that never stops writing: every read finds more.

    Stands in for a socket because, measured here, neither a writer thread nor
    a `yes` process kept the unbounded drain reading for more than a few ms.
    """

    def __init__(self):
        self.flooding = True
        self.closed = False

    def shutdown(self, how):
        pass

    def setblocking(self, flag):
        pass

    def recv(self, size):
        return b"x" * size if self.flooding else b""

    def close(self):
        self.closed = True


def test_a_refused_client_that_keeps_writing_does_not_hold_the_accept_thread():
    flood = _Flood()
    drain = threading.Thread(target=work_git._close_refused, args=(flood,), daemon=True)
    try:
        drain.start()
        drain.join(TEARDOWN_BOUND)
        assert not drain.is_alive(), "the drain kept reading a client that never stops"
        assert flood.closed
    finally:
        flood.flooding = False
        drain.join(TEARDOWN_BOUND)


def _load_bridge():
    loader = SourceFileLoader("lmer_work_git_bridge", str(BRIDGE))
    module = module_from_spec(spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


def test_a_refusal_sent_before_the_bridge_names_its_service_is_relayed(repo, platform_dir, monkeypatch, capfd):
    # The reviewer's forced interleaving: a pause after connect() lets the
    # server refuse and close first, so the bridge's header send hits EPIPE.
    monkeypatch.setattr(work_git, "MAX_CONNECTIONS", 1)
    monkeypatch.setattr(work_git, "HEADER_TIMEOUT_SECONDS", WAIT_SECONDS)
    bridge = _load_bridge()

    class _SlowSocket(socket.socket):
        def connect(self, address):
            super().connect(address)
            time.sleep(0.5)

    bridge.socket = SimpleNamespace(
        socket=_SlowSocket, AF_UNIX=socket.AF_UNIX, SOCK_STREAM=socket.SOCK_STREAM, SHUT_WR=socket.SHUT_WR
    )
    srv = work_git.WorkGitServer(repo, platform_dir).start()
    holder = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        holder.connect(str(srv.path))
        time.sleep(0.5)
        capfd.readouterr()
        rc = bridge.main(["--socket", str(srv.path), "git-upload-pack"])
        out, err = capfd.readouterr()
    finally:
        holder.close()
        srv.stop()
    assert (rc, err) == (0, "")
    assert out.encode() == _err_pkt(work_git.BUSY_MESSAGE)


class _Stopped:
    def __init__(self):
        self.stopped = 0

    def stop(self):
        self.stopped += 1


def _run_platform(monkeypatch, *, serve=None, usage_stop=None) -> _Stopped:
    """``lmer platform run`` with every component stubbed but its order."""
    git_server = _Stopped()
    noop = SimpleNamespace(stop=lambda: None)
    monkeypatch.setattr(daemon, "_serve_local_work_repo", lambda config: git_server)
    for name in ("_supervise_assistant", "_watch_for_attention", "_subscribe_to_comms",
                 "_run_thread_connectors", "_serve_thread_requests"):
        monkeypatch.setattr(daemon, name, lambda *args: noop)
    monkeypatch.setattr(daemon, "_collect_usage", lambda *args: SimpleNamespace(stop=usage_stop or (lambda: None)))
    monkeypatch.setattr(daemon, "reattach_all", lambda **_: [])
    monkeypatch.setattr("uvicorn.run", serve or (lambda app, **kwargs: None))
    return git_server


def test_an_orderly_platform_stop_stops_the_git_server(monkeypatch):
    git_server = _run_platform(monkeypatch)
    assert daemon.main(["run"]) == 0
    assert git_server.stopped == 1


def _raise(*args, **kwargs):
    raise RuntimeError("boom")


@pytest.mark.parametrize("where", ["serve", "usage_stop"])
def test_the_git_server_is_stopped_when_the_platform_run_raises(monkeypatch, where):
    git_server = _run_platform(monkeypatch, **{where: _raise})
    with pytest.raises(RuntimeError, match="boom"):
        daemon.main(["run"])
    assert git_server.stopped == 1
