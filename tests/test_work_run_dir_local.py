"""`Run dir:` with a local work repo cites the repo-relative path (#726)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from work_repo import git_ops, run_state

BRIDGE = "ext::python3 /Agents/global/libexec/lmer-work-git %S"


def _checkout(tmp_path: Path, origin: str) -> Path:
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", str(work)], check=True)
    subprocess.run(["git", "-C", str(work), "remote", "add", "origin", origin], check=True)
    run = work / "gitlab.example.com" / "group" / "project" / "runs" / "develop-issue-1"
    run.mkdir(parents=True)
    return work


@pytest.mark.parametrize("value", [BRIDGE, "file:///srv/lmer/work.git", "/srv/lmer/work.git", "~/.lmer/work.git"])
def test_a_local_work_repo_cites_the_repo_relative_run_dir(tmp_path, monkeypatch, value):
    work = _checkout(tmp_path, BRIDGE)
    monkeypatch.setenv("LMER_WORK_REPO_PATH", str(work))
    monkeypatch.setenv("LMER_WORK_REPO", value)
    run = work / "gitlab.example.com/group/project/runs/develop-issue-1"

    assert git_ops.web_url_for(run) is None
    assert git_ops.run_dir_link(run) == (
        "gitlab.example.com/group/project/runs/develop-issue-1 (local work repo, no web link)"
    )


def test_the_local_case_runs_no_git(tmp_path, monkeypatch):
    work = _checkout(tmp_path, BRIDGE)
    monkeypatch.setenv("LMER_WORK_REPO_PATH", str(work))
    monkeypatch.setenv("LMER_WORK_REPO", BRIDGE)

    def no_git(*args, **kwargs):
        raise AssertionError(f"git ran: {args}")

    monkeypatch.setattr(git_ops, "run_git_command", no_git)

    assert git_ops.run_dir_link(work / "gitlab.example.com", lambda _path: None).endswith(
        "(local work repo, no web link)"
    )


def test_a_hosted_work_repo_still_gets_its_web_url(tmp_path, monkeypatch):
    work = _checkout(tmp_path, "https://gitlab.example.com/me/work.git")
    monkeypatch.setenv("LMER_WORK_REPO_PATH", str(work))
    monkeypatch.setenv("LMER_WORK_REPO", "https://gitlab.example.com/me/work.git")
    run = work / "gitlab.example.com/group/project/runs/develop-issue-1"

    link = git_ops.run_dir_link(run)

    assert link == git_ops.web_url_for(run)
    assert link.startswith("https://gitlab.example.com/me/work/-/tree/")


def test_the_callers_resolver_is_used(tmp_path, monkeypatch):
    monkeypatch.setenv("LMER_WORK_REPO", BRIDGE)
    assert git_ops.run_dir_link(tmp_path, lambda _path: "https://forge.example/x") == "https://forge.example/x"


@pytest.mark.parametrize(
    "value",
    [
        "",
        "https://gitlab.example.com/me/work.git",
        "ext::some-other-helper %S",
        # Names the bridge but is not the URL a launch gives a session.
        "ext::python3 /tmp/lmer-work-git %S",
    ],
)
def test_a_work_repo_that_is_not_local_stays_silent(tmp_path, monkeypatch, value):
    work = _checkout(tmp_path, "origin-alias-without-host")
    monkeypatch.setenv("LMER_WORK_REPO_PATH", str(work))
    monkeypatch.setenv("LMER_WORK_REPO", value)

    assert git_ops.run_dir_link(work / "gitlab.example.com") is None


def test_a_path_outside_the_checkout_gets_nothing(tmp_path, monkeypatch):
    work = _checkout(tmp_path, BRIDGE)
    monkeypatch.setenv("LMER_WORK_REPO_PATH", str(work))
    monkeypatch.setenv("LMER_WORK_REPO", BRIDGE)
    outside = tmp_path / "elsewhere"
    outside.mkdir()

    assert git_ops.run_dir_link(outside) is None


@pytest.mark.parametrize("remote", ["file://localhost/srv/w.git", BRIDGE])
def test_a_local_remote_has_no_web_base(remote):
    assert git_ops._web_base_from_remote(remote) is None


def test_the_resume_brief_carries_the_local_line():
    link = "gitlab.example.com/group/project/runs/develop-issue-1 (local work repo, no web link)"
    state = run_state.seed_state("develop-issue-1", "develop", "issue-1")
    brief = run_state.format_brief(run_state.decide(state, [], "s1"), run_dir_url=link)
    assert f"Run dir: {link}" in brief


def test_printed_run_dir_lines_go_through_run_dir_link_and_the_hook_field_stays_a_url():
    source = (Path(git_ops.__file__).parent / "cli.py").read_text(encoding="utf-8")
    assert "run_dir_url=web_url_for(" not in source
    assert source.count("run_dir_link(rdir, web_url_for)") == 3
    # The stop hook's "linkable at" nudge reads decision["run_dir_url"]: a URL only.
    assert "run_dir_url = web_url_for(rdir)" in source
