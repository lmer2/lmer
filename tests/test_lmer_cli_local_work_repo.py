"""Launch wiring for a local work repo, and `lmer work-repo init` (#726).

The real `main()` under the standard mock stack
(`tests/test_lmer_cli_slack_target.py`); the create argv the runtime would get
is captured from `subprocess.call`.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from lmer_cli import local_work_repo as lwr
from lmer_cli.cli import main
from lmer_platform import work_git
from tests.test_lmer_cli_slack_target import _BASE_ENV, _make_main_mocks

TARGET = "https://github.com/owner/repo.git"


def _launch(tmp_path: Path, work_repo: str | None):
    env = {**_BASE_ENV, "HOME": str(tmp_path / "home")}
    if work_repo is None:
        env.pop("LMER_WORK_REPO", None)
    else:
        env["LMER_WORK_REPO"] = work_repo
    captured_env: dict = {}
    calls: list = []

    def fake_call(argv, *a, **kw):
        calls.append(list(argv))
        return 0

    with patch.dict(os.environ, env, clear=True):
        with _make_main_mocks(captured_env=captured_env):
            with (
                patch("lmer_cli.cli.subprocess.call", side_effect=fake_call),
                patch("lmer_cli.mounts._is_selinux_enforcing", return_value=False),
            ):
                rc = main(["--no-task", "--exec", TARGET, "--", "true"])
    # The mock stack's base_run_args is [], so the create call is the one
    # carrying the image rather than one starting `podman create`.
    create = next((c for c in calls if _BASE_ENV["LMER_IMAGE"] in c), None)
    return rc, captured_env, create


def _volume_specs(argv):
    return [argv[i + 1] for i, arg in enumerate(argv) if arg == "-v"]


@pytest.fixture
def served(tmp_path):
    """A local work repo the platform's git server is serving."""
    repo = tmp_path / "work.git"
    lwr.init(repo)
    server = work_git.WorkGitServer(repo, lwr.lmer_state_dir() / "platform").start()
    yield repo
    server.stop()


def test_a_local_work_repo_reaches_the_session_only_as_the_platform_socket(served):
    rc, env, create = _launch(served.parent, str(served))

    assert rc == 0
    assert env["LMER_WORK_REPO"] == lwr.CONTAINER_URL
    assert env["LMER_WORK_REPO"].startswith("ext::")
    volumes = _volume_specs(create)
    assert f"{lwr.host_socket_dir()}:/lmer-work-git:ro" in volumes
    assert not [v for v in volumes if str(served) in v], volumes
    assert not [v for v in volumes if "served-repo" in v or v.startswith(f"{lwr.work_git_dir()}:")]


def test_a_file_url_work_repo_is_the_same_repo(served):
    rc, env, create = _launch(served.parent, lwr.host_url(served))

    assert rc == 0
    assert env["LMER_WORK_REPO"] == lwr.CONTAINER_URL


def test_a_local_work_repo_the_platform_is_not_serving_is_refused(tmp_path, capsys):
    repo = tmp_path / "work.git"
    lwr.init(repo)

    rc, _env, create = _launch(tmp_path, str(repo))

    assert rc == 2
    assert create is None
    assert "lmer platform run" in "".join(capsys.readouterr())


def test_a_platform_serving_another_repo_refuses_the_launch(served, tmp_path, capsys):
    other = tmp_path / "other.git"
    lwr.init(other)

    rc, _env, create = _launch(tmp_path, str(other))

    assert rc == 2
    assert create is None
    assert "point both at the same repo" in "".join(capsys.readouterr())


def test_a_missing_local_path_is_refused_and_never_created(tmp_path, capsys):
    repo = tmp_path / "work.git"

    rc, _env, create = _launch(tmp_path, str(repo))

    assert rc == 2
    assert create is None
    assert not repo.exists()
    out = capsys.readouterr()
    assert f"`lmer work-repo init {repo}`" in out.out + out.err


def test_an_unset_work_repo_names_the_init_command(tmp_path, capsys):
    rc, _env, create = _launch(tmp_path, None)

    assert rc == 2
    assert create is None
    out = capsys.readouterr()
    combined = out.out + out.err
    assert "LMER_WORK_REPO is required but not set" in combined
    assert "lmer work-repo init" in combined
    assert not (tmp_path / "home" / ".lmer" / "work.git").exists()


def test_a_relative_work_repo_path_is_refused(tmp_path, capsys):
    rc, _env, create = _launch(tmp_path, "work.git")

    assert rc == 2
    assert create is None
    assert "relative path" in "".join(capsys.readouterr())


def test_a_hosted_work_repo_is_untouched_and_needs_no_platform(tmp_path):
    def no_platform_check(*_a, **_kw):
        raise AssertionError("a hosted work repo must not consult the platform")

    with (
        patch.object(lwr, "serving_problem", no_platform_check),
        patch.object(lwr, "socket_answers", no_platform_check),
    ):
        rc, env, create = _launch(tmp_path, "https://gitlab.example.com/me/work.git")

    assert rc == 0
    assert env["LMER_WORK_REPO"] == "https://gitlab.example.com/me/work.git"
    assert not [v for v in _volume_specs(create) if "lmer-work-git" in v]


def test_work_repo_init_creates_the_default_and_prints_the_env_line(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))

    assert main(["work-repo", "init"]) == 0

    repo = tmp_path / ".lmer" / "work.git"
    lwr.check(repo)
    out = capsys.readouterr().out
    assert f"LMER_WORK_REPO={repo}" in out
    assert "LMER_GITLAB_TOKEN_HOST" in out


def test_work_repo_init_twice_keeps_history(tmp_path, capsys):
    repo = tmp_path / "w.git"
    assert main(["work-repo", "init", str(repo)]) == 0
    clone = tmp_path / "c"
    subprocess.run(["git", "clone", "-q", lwr.host_url(repo), str(clone)], check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "x"],
        cwd=clone, check=True,
    )
    subprocess.run(["git", "push", "-q", "origin", "HEAD:main"], cwd=clone, check=True)

    assert main(["work-repo", "init", str(repo)]) == 0

    assert "already a work repo" in capsys.readouterr().out
    log = subprocess.run(["git", "--git-dir", str(repo), "log", "--format=%s", "main"], capture_output=True, text=True)
    assert log.stdout.strip() == "x"


@pytest.mark.parametrize("value", ["https://gitlab.example.com/me/work.git", "relative.git"])
def test_work_repo_init_refuses_urls_and_relative_paths(value, capsys):
    assert main(["work-repo", "init", value]) == 2
