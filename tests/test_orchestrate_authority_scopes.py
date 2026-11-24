"""Ratchet is told how scopes change what it sends and answers (issue #603).

What the prose must carry: every directive message declares its scope, an
undeclared one approves nothing, a 403 naming a scope goes to the operator,
answers take the question's scope (a kind-less one needs answer and confirm),
and the wind-down names Ratchet and needs no scope.
"""
from pathlib import Path

import pytest

from tests.test_orchestrate_time_tracking import (  # noqa: F401
    PLATFORM_SECTION, REACHABLE, WORKSPACE, _clean_lmer_env, render, rendered_section,
)

RULE = "Declare what each message asks the worker to accept"
REPO = Path(__file__).resolve().parents[1]
#: The operator-only gates, as docs/PROJECTS.md lists them (#603 review).
GATES = (
    "spec and plan approval", "creating or placing a repository", "merging any merge request",
    "releases and tags", "pushes outside the push allow list", "destructive or remote-deleting operations",
    "authorising work on a new target", "policy calls on public projects",
)


@pytest.mark.parametrize("environment", [{**REACHABLE, **WORKSPACE}, REACHABLE], ids=["workspace", "no-workspace"])
def test_every_assistant_with_the_api_reads_the_scope_rules(monkeypatch, environment):
    section = rendered_section(render(monkeypatch, environment), RULE)
    assert section.startswith(PLATFORM_SECTION)
    assert "skip the rest of this section" not in section
    flat = " ".join(section.split())
    for phrase in (
        "`answer`, `confirm`, `steer`, `scope`, `lifecycle`",
        "`--scope steer,confirm`",
        "stamped `authority=none` and approves nothing",
        "**A 403 naming a scope**",
        "take the decision to the operator",
        "`lmer-signal ask --kind <scope>`",
        "A question asked without a kind needs both `answer` and `confirm`",
        "refuses your answer, and your close, whatever is granted",
        "`--scope confirm` is for a confirmation you start yourself",
        "A yes or no to a worker's question goes only through the answer route (`lmer-ctl answer`)",
        "a message in reply to an open question you could not answer is refused",
        "unless both are granted you cannot answer a question asked without a kind, "
        "and you can answer a kinded one only when its kind is granted",
        "The prompt tells the worker that you, not the operator, asked, and no scope gates the verb.",
        "send a message with `--scope lifecycle` instead",
    ):
        assert phrase in flat, phrase
    assert "authority=approvals" not in section
    assert "A yes or no you are relaying is" not in flat
    projects_doc = " ".join((REPO / "docs/PROJECTS.md").read_text(encoding="utf-8").split())
    for gate in GATES:
        assert gate in flat, gate
        assert gate in projects_doc, gate


@pytest.mark.parametrize("environment", [{"LMER_PLATFORM_UNREACHABLE": "no route"}, {}],
                         ids=["unreachable", "no-env-file"])
def test_a_session_without_the_api_is_not_told_about_sending(monkeypatch, environment):
    assert RULE not in render(monkeypatch, environment)
