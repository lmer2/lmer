"""The platform against a local work repo (#726), with real git.

The mirror clones and pulls it, the timesheet writer pushes into it, and the
documented migration step (delete the mirror after a URL change) works.
"""

from __future__ import annotations

import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from lmer_cli import local_work_repo as lwr
from lmer_platform import config as cfg
from lmer_platform import store, timesheet_store, timesheet_writer, workrepo
from lmer_timesheet import Entry, Trigger
from tests.conftest import strip_lmer_env

_IDENT = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    strip_lmer_env(monkeypatch)
    for name in ("LMER_WORK_REPO", "LMER_WORK_REPO_TOKEN", "GITLAB_TOKEN_worklog",
                 "GITLAB_TOKEN", cfg.ENV_WORK_REPO_MIRROR):
        monkeypatch.delenv(name, raising=False)
    yield
    timesheet_writer.register_writer(None)


@pytest.fixture
def platform_root(tmp_path, monkeypatch):
    root = tmp_path / "platform"
    monkeypatch.setattr(store, "PLATFORM_DIR", str(root))
    return root


def _git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def _work_repo(tmp_path: Path, name: str, marker: str) -> Path:
    repo = tmp_path / name
    lwr.init(repo)
    seed = tmp_path / f"{name}-seed"
    _git("clone", "-q", lwr.host_url(repo), str(seed))
    (seed / marker).write_text(marker)
    _git("add", marker, cwd=seed)
    _git(*_IDENT, "commit", "-q", "-m", marker, cwd=seed)
    _git("push", "-q", "origin", "HEAD:main", cwd=seed)
    return repo


def test_a_tilde_work_repo_is_handed_to_git_as_a_file_url(tmp_path, platform_root, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    repo = tmp_path / ".lmer" / "work.git"
    assert cfg.load({"work_repo_url": "~/.lmer/work.git"}).work_repo_url == repo.as_uri()


def test_lmer_work_repo_from_the_environment_is_expanded_too(tmp_path, platform_root, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LMER_WORK_REPO", "~/work.git")
    assert cfg.load({}).work_repo_url == (tmp_path / "work.git").as_uri()


@pytest.mark.parametrize("value", [
    "https://gitlab.example.com/me/work.git",
    "relative/work.git",
    "/srv/lmer/work.git",
    "file:///srv/lmer/work.git",
    "~root/work.git",
])
def test_other_values_are_left_as_written(platform_root, value):
    # An absolute path or file:// URL keeps the spelling the mirror recorded.
    assert cfg.load({"work_repo_url": value}).work_repo_url == value


def test_the_mirror_clones_and_pulls_a_local_work_repo(tmp_path, platform_root):
    repo = _work_repo(tmp_path, "work.git", "first.md")
    config = cfg.load({"work_repo_url": str(repo)})

    status = workrepo.ensure_clone(config)
    assert status.healthy is True
    assert (config.mirror_path / "first.md").is_file()

    seed = tmp_path / "work.git-seed"
    (seed / "second.md").write_text("2")
    _git("add", "second.md", cwd=seed)
    _git(*_IDENT, "commit", "-q", "-m", "second", cwd=seed)
    _git("push", "-q", "origin", "HEAD:main", cwd=seed)

    status = workrepo.pull(config, force=True)
    assert status.healthy is True
    assert (config.mirror_path / "second.md").is_file()


def test_the_timesheet_writer_pushes_into_a_local_work_repo(tmp_path, platform_root):
    repo = _work_repo(tmp_path, "work.git", "README.md")
    config = cfg.load({"work_repo_url": str(repo)})
    start = datetime(2026, 10, 1, 9, 0, tzinfo=timezone.utc)
    timesheet_store.enqueue(Entry(
        id="entry-1", person="alex", project="widgets", title="work item",
        start=start, end=start + timedelta(minutes=30),
        trigger=Trigger(start="manual", stop="manual"),
    ))

    timesheet_writer.TimesheetWriter(config).drain_once()

    assert timesheet_store.pending() == []
    files = _git("--git-dir", str(repo), "ls-tree", "-r", "--name-only", "main").splitlines()
    assert any(f.startswith("timesheet.d/") for f in files)


def test_migration_refuses_the_old_mirror_until_it_is_removed(tmp_path, platform_root):
    # docs/LOCAL-WORK-REPO.md "Moving to a hosted remote": change the URL,
    # delete the mirror directory, restart. The mirror code is unchanged (#726).
    old = _work_repo(tmp_path, "old.git", "old.md")
    new = _work_repo(tmp_path, "new.git", "new.md")
    workrepo.ensure_clone(cfg.load({"work_repo_url": str(old)}))
    config = cfg.load({"work_repo_url": str(new)})

    refused = workrepo.ensure_clone(config)
    assert "remove that directory to re-clone" in (refused.last_error or "")
    assert (config.mirror_path / "old.md").is_file()

    shutil.rmtree(config.mirror_path)
    status = workrepo.ensure_clone(config)

    assert status.healthy is True
    assert (config.mirror_path / "new.md").is_file()
    assert _git("remote", "get-url", "origin", cwd=config.mirror_path) == str(new)
