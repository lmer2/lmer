"""Regression tests for Wave 1 gate-bypass and venv-bootstrap fixes."""

from __future__ import annotations

from pathlib import Path
import subprocess
from unittest.mock import MagicMock, patch

from lmer_cli import venv_bootstrap
from lmer_cli.container.clone_and_exec import provision_documentation
from lmer_cli.gates import CheckResult, CheckStatus, GateSystem


def test_issue_378_project_root_resolves_git_toplevel_from_subdirectory(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    sub = repo / "nested" / "dir"
    sub.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.chdir(sub)

    gate = GateSystem()
    assert gate.project_root == repo.resolve()


def test_issue_345_stranger_repo_skips_agents_and_rules_requirement(tmp_path):
    (tmp_path / "README.md").write_text("# External project\n")
    gate = GateSystem()
    gate.project_root = tmp_path

    result = gate.check_documentation()
    assert result.status == CheckStatus.PASSED


def test_issue_345_stranger_repo_with_non_lmer_rules_dir_is_not_opted_in(tmp_path):
    """A ``rules/`` directory (alert rules, semgrep, firewall) is not lmer config."""
    (tmp_path / "README.md").write_text("# External project\n")
    (tmp_path / "rules").mkdir()
    (tmp_path / "rules" / "alerts.yml").write_text("groups: []\n")
    gate = GateSystem()
    gate.project_root = tmp_path

    result = gate.check_documentation()
    assert result.status == CheckStatus.PASSED


def test_issue_345_lmer_self_repo_still_requires_rules_even_with_agents_md(tmp_path):
    (tmp_path / "README.md").write_text("# lmer\n")
    (tmp_path / "AGENTS.md").write_text("# agents\n")
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "lmer"\n', encoding="utf-8")
    gate = GateSystem()
    gate.project_root = tmp_path

    result = gate.check_documentation()
    assert result.status == CheckStatus.FAILED
    assert set(result.details or []) == {"rules/git.md", "rules/testing.md"}


def test_issue_485_provision_documentation_unions_marker(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    global_dir = tmp_path / "global"
    (global_dir / "rules").mkdir(parents=True)
    (global_dir / "AGENTS.md").write_text("# default agents\n")
    (global_dir / "rules" / "git.md").write_text("# git rules\n")
    (global_dir / "rules" / "testing.md").write_text("# testing rules\n")

    # Pre-existing marker + file already present from earlier session.
    (ws / "AGENTS.md").write_text("# default agents\n")
    (ws / ".lmer-provisioned-docs").write_text("AGENTS.md\n", encoding="utf-8")

    work_dir = tmp_path / "work"
    work_dir.mkdir()
    provision_documentation(ws, work_dir, global_dir)
    lines = (ws / ".lmer-provisioned-docs").read_text(encoding="utf-8").splitlines()
    assert "AGENTS.md" in lines
    assert "rules/git.md" in lines
    assert "rules/testing.md" in lines


@patch("subprocess.run")
def test_issue_178_non_python_repo_pytest_exit_5_is_skipped(mock_run, tmp_path):
    (tmp_path / "go.mod").write_text("module example.com/app\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "app_test.go").write_text("package app\n")
    mock_run.return_value = MagicMock(returncode=5, stdout="collected 0 items", stderr="")
    gate = GateSystem()
    gate.project_root = tmp_path

    result = gate.check_tests()
    assert result.status == CheckStatus.SKIPPED


@patch("subprocess.run")
def test_issue_178_python_repo_pytest_exit_5_still_fails(mock_run, tmp_path):
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "app"\n')
    (tmp_path / "tests").mkdir()
    mock_run.return_value = MagicMock(returncode=5, stdout="collected 0 items", stderr="")
    gate = GateSystem()
    gate.project_root = tmp_path

    result = gate.check_tests()
    assert result.status == CheckStatus.FAILED


def test_issue_330_411_missing_precommit_config_skips(tmp_path):
    gate = GateSystem()
    gate.project_root = tmp_path

    result = gate.check_precommit()
    assert result.status == CheckStatus.SKIPPED


def _bypass_gate(tmp_path, monkeypatch, secrets_status):
    monkeypatch.setenv("LMER_PUSH_ALLOW_LIST", "git.example.com/group/proj|refs/heads/main")
    gate = GateSystem()
    gate.project_root = tmp_path
    ran: list[str] = []

    def fake_check(name, status):
        def _check():
            ran.append(name)
            return CheckResult(name=name, status=status)
        _check.__name__ = f"check_{name}"
        return _check

    monkeypatch.setattr(gate, "check_secrets", fake_check("secrets", secrets_status))
    monkeypatch.setattr(gate, "check_permissions", fake_check("permissions", CheckStatus.PASSED))
    monkeypatch.setattr(gate, "check_tests", fake_check("tests", CheckStatus.FAILED))
    monkeypatch.setattr(gate, "check_documentation", fake_check("documentation", CheckStatus.FAILED))
    monkeypatch.setattr(gate, "write_log_file", lambda path=None: None)

    def fake_run_cmd(cmd, check=False):
        if cmd[:3] == ["git", "remote", "get-url"]:
            return 0, "git@git.example.com:group/proj.git\n", ""
        return 1, "", ""

    monkeypatch.setattr(gate, "run_command", fake_run_cmd)
    return gate, ran


def test_issue_560_push_bypass_still_runs_secret_and_permission_scans(tmp_path, monkeypatch):
    gate, ran = _bypass_gate(tmp_path, monkeypatch, CheckStatus.PASSED)

    assert gate.run_push_gate(ref="refs/heads/main", remote="origin", bypass=True) is True
    assert ran == ["secrets", "permissions"]


def test_issue_560_push_bypass_blocks_on_secret_finding(tmp_path, monkeypatch):
    gate, ran = _bypass_gate(tmp_path, monkeypatch, CheckStatus.FAILED)

    assert gate.run_push_gate(ref="refs/heads/main", remote="origin", bypass=True) is False
    assert ran == ["secrets", "permissions"]


def test_issue_560_push_bypass_skips_commit_gate_only(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LMER_PUSH_ALLOW_LIST", "git.example.com/group/proj|refs/heads/main")
    gate = GateSystem()
    gate.project_root = tmp_path
    commit_called = False

    def fake_commit_gate(*args, **kwargs):
        nonlocal commit_called
        commit_called = True
        return False

    monkeypatch.setattr(gate, "run_commit_gate", fake_commit_gate)

    def fake_run_cmd(cmd, check=False):
        if cmd[:3] == ["git", "remote", "get-url"]:
            return 0, "git@git.example.com:group/proj.git\n", ""
        return 1, "", ""

    monkeypatch.setattr(gate, "run_command", fake_run_cmd)

    assert gate.run_push_gate(ref="refs/heads/main", remote="origin", bypass=True) is True
    assert not commit_called
    assert "--bypass" in capsys.readouterr().out

    # Bypass NEVER overrides allow-list denial.
    assert gate.run_push_gate(ref="refs/heads/other", remote="origin", bypass=True) is False


def test_issue_742_console_script_python_skips_sh_trampoline(tmp_path, monkeypatch):
    venv = tmp_path / "venv"
    vbin = venv / "bin"
    vbin.mkdir(parents=True)
    py = vbin / "python3"
    py.write_text("#!/bin/sh\necho py\n")
    py.chmod(0o755)
    trampoline = vbin / "lmer"
    trampoline.write_text(
        "#!/bin/sh\n"
        f"'''exec' '{py}' \"$0\" \"$@\"\n"
        "' '''\n"
    )
    trampoline.chmod(0o755)

    monkeypatch.setattr(venv_bootstrap.shutil, "which", lambda _name: str(trampoline))
    monkeypatch.setattr(
        venv_bootstrap,
        "_resolve_interpreter",
        lambda candidate: str(py) if Path(candidate) == py else None,
    )

    resolved = venv_bootstrap._console_script_python("lmer")
    assert resolved == str(py)


def test_unified_lmer_gate_cli_forwards_push_bypass(monkeypatch):
    from lmer_cli import gate_cli, main as lmer_main

    captured: list[dict[str, object]] = []

    def fake_gate_push(
        verbose=False,
        tag=None,
        ref=None,
        remote="origin",
        force_with_lease=None,
        bypass=False,
    ):
        captured.append({"verbose": verbose, "ref": ref, "remote": remote, "bypass": bypass})
        return 0

    from contextlib import contextmanager

    @contextmanager
    def fake_lock(_label):
        yield

    monkeypatch.setattr(gate_cli, "gate_push", fake_gate_push)
    monkeypatch.setattr(gate_cli, "hold_gate_lock", fake_lock)

    rc = lmer_main.main(["gate", "push", "--bypass", "--ref", "refs/heads/main"])
    assert rc == 0
    assert captured == [{"verbose": False, "ref": "refs/heads/main", "remote": "origin", "bypass": True}]
