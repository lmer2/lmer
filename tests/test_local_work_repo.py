"""lmer_cli.local_work_repo: value classification, mounts, init and check (#726)."""

import shutil
import socket
import subprocess
import tempfile
from pathlib import Path

import pytest

from lmer_cli import local_work_repo as lwr


def _git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


@pytest.mark.parametrize(
    "value",
    [
        "https://gitlab.example.com/me/work.git",
        "git@gitlab.example.com:me/work.git",
        "ssh://git@gitlab.example.com/me/work.git",
        "gitlab.example.com:me/work.git",
        "",
        None,
    ],
)
def test_hosted_values_are_not_local(value):
    assert lwr.local_path(value) is None


def test_absolute_path_and_file_url_name_the_same_path():
    assert lwr.local_path("/srv/lmer/work.git") == Path("/srv/lmer/work.git")
    assert lwr.local_path("file:///srv/lmer/work.git") == Path("/srv/lmer/work.git")
    assert lwr.local_path("file://localhost/srv/lmer/work.git") == Path("/srv/lmer/work.git")
    assert lwr.local_path(" /srv/lmer/../lmer/work.git ") == Path("/srv/lmer/work.git")


def test_file_url_is_percent_decoded():
    assert lwr.local_path("file:///srv/my%20repo/work.git") == Path("/srv/my repo/work.git")


def test_tilde_expands_against_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert lwr.local_path("~/.lmer/work.git") == tmp_path / ".lmer" / "work.git"


@pytest.mark.parametrize("value", ["~root/work.git", "~developer"])
def test_tilde_user_is_refused(value):
    # The platform-container helper expands only ~ and ~/..., so ~user would
    # be neither mounted nor noted there.
    with pytest.raises(lwr.LocalWorkRepoError, match=r"use ~/\.\.\. or an absolute path"):
        lwr.local_path(value)


@pytest.mark.parametrize("value", ["work.git", "./work.git", "../lmer/work.git"])
def test_relative_path_is_refused(value):
    with pytest.raises(lwr.LocalWorkRepoError, match="relative path"):
        lwr.local_path(value)


def test_file_url_with_a_host_is_refused():
    with pytest.raises(lwr.LocalWorkRepoError, match="names a host"):
        lwr.local_path("file://otherbox/srv/work.git")


def test_host_url_round_trips_through_git_decoding(tmp_path):
    repo = tmp_path / "a b%20c" / "work.git"
    lwr.init(repo)
    url = lwr.host_url(repo)
    assert url.startswith("file:///")
    assert lwr.local_path(url) == repo
    _git("clone", "-q", url, str(tmp_path / "clone"))
    assert (tmp_path / "clone" / ".git").is_dir()



def test_init_creates_a_hardened_bare_repo(tmp_path):
    repo = tmp_path / "nested" / "work.git"
    assert lwr.init(repo) is True
    assert _git("--git-dir", str(repo), "rev-parse", "--is-bare-repository").strip() == "true"
    assert _git("--git-dir", str(repo), "symbolic-ref", "HEAD").strip() == "refs/heads/main"
    assert _git("--git-dir", str(repo), "config", "receive.fsckObjects").strip() == "true"
    assert _git("--git-dir", str(repo), "config", "transfer.fsckObjects").strip() == "true"
    assert _git("--git-dir", str(repo), "config", "receive.denyNonFastForwards").strip() == "true"
    assert list((repo / "hooks").iterdir()) == []
    assert (repo.stat().st_mode & 0o777) == 0o700
    lwr.check(repo)


def test_init_is_idempotent_and_keeps_history_and_operator_hooks(tmp_path):
    repo = tmp_path / "work.git"
    lwr.init(repo)
    clone = tmp_path / "c"
    _git("clone", "-q", lwr.host_url(repo), str(clone))
    _git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "one", cwd=clone)
    _git("push", "-q", "origin", "HEAD:main", cwd=clone)
    hook = repo / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 0\n")
    _git("--git-dir", str(repo), "config", "receive.fsckObjects", "false")

    assert lwr.init(repo) is False
    assert _git("--git-dir", str(repo), "log", "--format=%s", "main").strip() == "one"
    assert hook.exists()
    assert _git("--git-dir", str(repo), "config", "receive.fsckObjects").strip() == "true"


def test_init_refuses_a_non_empty_non_repo(tmp_path):
    target = tmp_path / "notes"
    target.mkdir()
    (target / "todo.txt").write_text("x")
    with pytest.raises(lwr.LocalWorkRepoError, match="not empty and not a bare git repository"):
        lwr.init(target)
    assert sorted(p.name for p in target.iterdir()) == ["todo.txt"]


def test_init_refuses_a_file(tmp_path):
    target = tmp_path / "work.git"
    target.write_text("x")
    with pytest.raises(lwr.LocalWorkRepoError, match="not a directory"):
        lwr.init(target)


def test_check_refuses_a_missing_path_and_names_init(tmp_path):
    missing = tmp_path / "work.git"
    with pytest.raises(lwr.LocalWorkRepoError, match=r"does not exist; create it with `lmer work-repo init "):
        lwr.check(missing)
    assert not missing.exists()


def test_check_refuses_a_worktree_clone(tmp_path):
    clone = tmp_path / "work"
    _git("init", "-q", str(clone))
    with pytest.raises(lwr.LocalWorkRepoError, match="not a bare git repository"):
        lwr.check(clone)


@pytest.mark.parametrize("name", ["work:repo.git", "work,repo.git"])
def test_paths_podman_cannot_mount_are_refused_before_anything_is_created(tmp_path, name):
    repo = tmp_path / name
    with pytest.raises(lwr.LocalWorkRepoError, match="podman bind mount cannot carry"):
        lwr.init(repo)
    assert not repo.exists()
    with pytest.raises(lwr.LocalWorkRepoError, match="podman bind mount cannot carry"):
        lwr.check(repo)


def test_the_socket_lives_under_the_platform_dir_and_the_record_beside_it(tmp_path):
    assert lwr.host_socket_dir(tmp_path) == tmp_path / "work-git" / "socket"
    assert lwr.work_git_dir(tmp_path) / lwr.SERVED_FILE == tmp_path / "work-git" / "served-repo"
    assert lwr.host_socket_dir() == lwr.lmer_state_dir() / "platform" / "work-git" / "socket"


def _listening(path: Path):
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen(4)
    return server


@pytest.fixture
def short_dir():
    # AF_UNIX paths hold 108 bytes; pytest's tmp_path can exceed that.
    path = Path(tempfile.mkdtemp(prefix="lwr-"))
    yield path
    shutil.rmtree(path, ignore_errors=True)


def test_socket_answers_tells_a_listener_from_nothing(short_dir):
    sock = short_dir / "g.sock"
    assert lwr.socket_answers(sock) is False
    server = _listening(sock)
    try:
        assert lwr.socket_answers(sock) is True
    finally:
        server.close()
    assert lwr.socket_answers(sock) is False


def test_serving_problem_names_the_platform_command_when_nothing_answers(short_dir, tmp_path):
    problem = lwr.serving_problem(tmp_path / "work.git", short_dir)
    assert "lmer platform run" in problem


def test_serving_problem_refuses_a_platform_serving_another_repo(short_dir, tmp_path):
    lwr.host_socket_dir(short_dir).mkdir(parents=True)
    server = _listening(lwr.host_socket_dir(short_dir) / lwr.SOCKET_NAME)
    try:
        (lwr.work_git_dir(short_dir) / lwr.SERVED_FILE).write_text(f"{tmp_path / 'other.git'}\n")
        problem = lwr.serving_problem(tmp_path / "work.git", short_dir)
        assert "other.git" in problem and "point both at the same repo" in problem

        (lwr.work_git_dir(short_dir) / lwr.SERVED_FILE).write_text(f"{tmp_path / 'work.git'}\n")
        assert lwr.serving_problem(tmp_path / "work.git", short_dir) is None
    finally:
        server.close()
