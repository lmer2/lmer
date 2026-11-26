"""Declared sources with a local work repo are refused for the real reason (#726)."""

from __future__ import annotations

import pytest

from lmer_cli import tokens
from lmer_cli.container import clone_and_exec, sources
from lmer_schema.checks import manifest
from tests.test_lmer_schema_checks_manifest import _doc, _report, _rewrite


@pytest.mark.parametrize(
    "work_repo",
    ["ext::python3 /Agents/global/libexec/lmer-work-git %S", "file:///srv/lmer/work.git", "/srv/lmer/work.git"],
)
def test_a_hosted_source_beside_a_local_work_repo_names_the_cause(work_repo):
    with pytest.raises(sources.SourcesConfigError) as excinfo:
        sources.validate_source_entry(
            "napkin",
            {"repo": "https://gitlab.example.com/me/napkin.git"},
            work_repo_url=work_repo,
            origin="sources.yaml",
        )
    message = str(excinfo.value)
    assert "needs a hosted work repo" in message
    assert "a local work repo has none" in message
    assert "LMER_NAPKIN_REPO" in message


def test_a_hosted_work_repo_keeps_the_schema_1_wording():
    with pytest.raises(sources.SourcesConfigError, match="schema-1"):
        sources.validate_source_entry(
            "napkin",
            {"repo": "https://other.example.com/me/napkin.git"},
            work_repo_url="https://gitlab.example.com/me/work.git",
            origin="sources.yaml",
        )


def test_the_schema_check_names_the_cause_for_a_local_plexus_repo(schema_plexus):
    doc = _doc()
    doc["sources"]["napkin"] = {"repo": "https://gitlab.example.com/me/napkin.git"}
    _rewrite(schema_plexus, doc)
    report = _report()

    manifest.check_manifest(
        schema_plexus.root, report, plexus_repo_url="ext::python3 /Agents/global/libexec/lmer-work-git %S"
    )

    (finding,) = [
        f for f in report.findings
        if f.code == "manifest.sources-cross-host" and "sources.napkin" in f.message
    ]
    assert "needs a hosted plexus repo" in finding.message
    assert "a local work repo has none" in finding.message
    assert "LMER_NAPKIN_REPO" in (finding.detail or "")


@pytest.mark.parametrize("repo", ["ext::sh -c id %S", "/srv/taskdefs.git", "file:///tmp/x"])
def test_a_hostless_source_beside_a_local_work_repo_is_refused_too(repo):
    with pytest.raises(sources.SourcesConfigError, match="needs a hosted work repo"):
        sources.validate_source_entry(
            "taskdef", {"repo": repo}, work_repo_url="ext::python3 /Agents/global/libexec/lmer-work-git %S",
            origin="sources.yaml",
        )


def test_the_standalone_helper_pattern_matches_clone_and_exec():
    assert sources._REMOTE_HELPER_URL.pattern == clone_and_exec._REMOTE_HELPER_URL.pattern
    assert tokens._REMOTE_HELPER_URL.pattern == clone_and_exec._REMOTE_HELPER_URL.pattern


@pytest.mark.parametrize("work_repo_url", ["file://localhost/home/u/w.git", "FILE://LOCALHOST/home/u/w.git"])
def test_file_localhost_counts_as_a_local_work_repo(work_repo_url):
    assert sources.repo_url_host(work_repo_url) == ""
    with pytest.raises(sources.SourcesConfigError, match="needs a hosted work repo"):
        sources.validate_source_entry(
            "taskdef", {"repo": "https://localhost/o/t.git"}, work_repo_url=work_repo_url,
            origin="sources.yaml",
        )
