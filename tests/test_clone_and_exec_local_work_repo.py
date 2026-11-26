"""Container side of a local work repo (#726): /work cloned through the bridge.

The session's LMER_WORK_REPO is the ``ext::`` bridge URL; ensure_clone clones
it with ``protocol.ext.allow`` for that one clone, which leaves it in /work's
config for work's later fetches and pushes. The real server and bridge run
here against a temporary socket.
"""

from __future__ import annotations

import shutil
import socket
import subprocess
import tempfile
from pathlib import Path

import pytest

from lmer_cli import local_work_repo as lwr
from lmer_cli.container import clone_and_exec
from lmer_platform import work_git
from work_repo import git_ops

REPO_ROOT = Path(__file__).resolve().parent.parent
_IDENT = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]


def _git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


def _identify(clone):
    """A clone's own identity, as a session's comes from its gitconfig.

    ``work``'s push path rebases, which needs a committer; a host or CI
    runner may have no global identity to fall back on.
    """
    _git("config", "user.name", "t", cwd=clone)
    _git("config", "user.email", "t@example.invalid", cwd=clone)


@pytest.fixture
def short_dir():
    # AF_UNIX paths hold 108 bytes; pytest's tmp_path can exceed that.
    path = Path(tempfile.mkdtemp(prefix="lwc-"))
    yield path
    shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
def served(tmp_path, short_dir, monkeypatch):
    """A served repo, with the container's bridge URL pointed at its socket."""
    repo = tmp_path / "work.git"
    lwr.init(repo)
    server = work_git.WorkGitServer(repo, short_dir).start()
    url = f"ext::python3 {REPO_ROOT / 'libexec' / 'lmer-work-git'} --socket {server.path} %S"
    monkeypatch.setattr(clone_and_exec, "LOCAL_WORK_BRIDGE_URL", url)
    yield repo, url
    server.stop()


def test_the_host_and_container_agree_on_the_bridge():
    assert lwr.CONTAINER_URL == clone_and_exec.LOCAL_WORK_BRIDGE_URL
    assert lwr.CONTAINER_URL == "ext::python3 /Agents/global/libexec/lmer-work-git %S"
    assert lwr.CONTAINER_SOCKET_DIR == "/lmer-work-git"
    assert (REPO_ROOT / "libexec" / "lmer-work-git").is_file()


def test_only_the_bridge_url_gets_ext_allowed():
    bridge = clone_and_exec._clone_cmd(clone_and_exec.LOCAL_WORK_BRIDGE_URL, Path("/work"))
    hosted = clone_and_exec._clone_cmd("https://gitlab.example.com/me/work.git", Path("/work"))
    assert "protocol.ext.allow=always" in bridge
    assert bridge.index("protocol.ext.allow=always") > bridge.index("clone")
    assert "protocol.ext.allow=always" not in hosted


def test_the_bridge_url_has_no_clone_cache_mirror_and_no_credential():
    url = clone_and_exec.LOCAL_WORK_BRIDGE_URL
    assert clone_and_exec._mirror_path(Path("/cache"), url) is None
    assert clone_and_exec._write_session_git_credential(url) == (url, None)


def test_work_is_cloned_and_published_through_the_platform(served, tmp_path):
    repo, url = served
    work = tmp_path / "work"

    clone_and_exec.ensure_clone(work, url, None, None, manage_existing=True)
    _identify(work)

    assert _git("config", "--get", "protocol.ext.allow", cwd=work).strip() == "always"
    (work / "notes.md").write_text("x")
    _git("add", "notes.md", cwd=work)
    _git(*_IDENT, "commit", "-q", "-m", "notes", cwd=work)
    _git("push", "-q", "-u", "origin", "HEAD:main", cwd=work)
    other = tmp_path / "other"
    clone_and_exec.ensure_clone(other, url, None, None, manage_existing=True)
    _identify(other)
    (other / "more.md").write_text("y")
    _git("add", "more.md", cwd=other)
    _git(*_IDENT, "commit", "-q", "-m", "more", cwd=other)
    (work / "late.md").write_text("z")
    _git("add", "late.md", cwd=work)
    _git(*_IDENT, "commit", "-q", "-m", "late", cwd=work)

    assert git_ops._push_with_rebase_retries(other, "work") == 0
    assert git_ops._push_with_rebase_retries(work, "work") == 0

    subjects = _git("--git-dir", str(repo), "log", "--format=%s", "main").split()
    assert sorted(subjects) == ["late", "more", "notes"]


def test_a_work_checkout_from_a_hosted_remote_is_repointed_with_the_allow(served, tmp_path):
    # /work cloned while the work repo was hosted, then the operator moved it local.
    repo, url = served
    work = tmp_path / "work"
    _git("clone", "-q", lwr.host_url(repo), str(work))
    assert subprocess.run(["git", "-C", str(work), "config", "--get", "protocol.ext.allow"]).returncode != 0

    clone_and_exec.ensure_clone(work, url, None, None, manage_existing=True)

    assert _git("remote", "get-url", "origin", cwd=work).strip() == url
    assert _git("config", "--get", "protocol.ext.allow", cwd=work).strip() == "always"
    _git("fetch", "-q", "origin", cwd=work)


def test_a_hosted_work_repo_skips_the_socket_check():
    assert clone_and_exec.local_work_socket_problem("https://gitlab.example.com/me/work.git") is None


def test_no_platform_answering_names_the_command(short_dir):
    problem = clone_and_exec.local_work_socket_problem(clone_and_exec.LOCAL_WORK_BRIDGE_URL, short_dir)
    assert "lmer platform run" in problem


def test_a_listening_platform_passes(short_dir):
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(short_dir / clone_and_exec.LOCAL_WORK_SOCKET_NAME))
    server.listen(1)
    try:
        assert clone_and_exec.local_work_socket_problem(clone_and_exec.LOCAL_WORK_BRIDGE_URL, short_dir) is None
    finally:
        server.close()
