"""Wave 4 tests: hook command matching, resource lookup fallbacks, and allowlist."""

from __future__ import annotations

import json
from pathlib import Path

from hooks import signal_guard
from lmer_cli.container import clone_and_exec, taskdefs

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_signal_guard_matches_legacy_and_unified_commands():
    assert signal_guard._milestone_label("gitlab-review g/p --create-mr") == "gitlab-review --create-mr"
    assert signal_guard._milestone_label("lmer gitlab review g/p --create-mr") == "gitlab-review --create-mr"
    assert signal_guard._milestone_label("lmer gitlab review g/p 1 --review-file r.json") == "gitlab-review --review-file"
    assert signal_guard._milestone_label("lmer github review o/r 2 --review-file r.json") == "github-review --review-file"
    assert signal_guard._milestone_label("lmer work state set --status=complete") == "work state set --status=complete"

    assert signal_guard._is_signal('lmer signal "MR ready"')
    assert signal_guard._is_signal('lmer-signal "MR ready"')
    assert not signal_guard._is_signal("lmer signal note 'still running tests'")
    assert not signal_guard._is_signal("lmer signal ask 'need decision?'")


def test_claude_settings_allowlists_unified_lmer_groups():
    data = json.loads((REPO_ROOT / "agent-files" / "claude" / "settings.json").read_text())
    allow = set(data["permissions"]["allow"])
    for entry in (
        "Bash(lmer gate:*)",
        "Bash(lmer work:*)",
        "Bash(lmer gitlab:*)",
        "Bash(lmer github:*)",
        "Bash(lmer signal:*)",
        "Bash(lmer doctor)",
        "Bash(lmer doctor:*)",
    ):
        assert entry in allow


def test_container_resource_helpers_respect_env_override(tmp_path, monkeypatch):
    monkeypatch.setenv("LMER_RESOURCES_DIR", str(tmp_path))
    assert clone_and_exec._default_global_path() == tmp_path
    assert taskdefs.builtin_taskdef_root() == tmp_path / "taskdef"


def test_shell_hooks_do_not_hardcode_agents_global_hooks_dir():
    for name in (
        "start.sh",
        "followup.sh",
        "rgr.sh",
        "work-view-docs.sh",
        "gitlab-review-docs.sh",
        "github-review-docs.sh",
    ):
        text = (REPO_ROOT / "hooks" / name).read_text(encoding="utf-8")
        assert "/Agents/global/hooks/" not in text
