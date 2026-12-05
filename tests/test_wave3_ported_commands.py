"""Unit tests for Wave 3 ported Python commands under ``lmer_cli.commands``."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess

from lmer_cli import main as lmer_main
from lmer_cli.commands import askpass, chrome, doctor, reset, statusline, target

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_internal_git_askpass_dispatch(monkeypatch, capsys):
    monkeypatch.setenv("LMER_GIT_ASKPASS_USERNAME", "oauth2")
    monkeypatch.setenv("LMER_GIT_ASKPASS_PASSWORD", "tok123")
    assert lmer_main.main(["internal", "git-askpass", "Username for 'https://x':"]) == 0
    assert capsys.readouterr().out.strip() == "oauth2"
    assert lmer_main.main(["internal", "git-askpass", "Password for 'https://x':"]) == 0
    assert capsys.readouterr().out.strip() == "tok123"
    assert askpass.main(["Unrecognized:"]) == 1
    assert "unrecognized Git prompt" in capsys.readouterr().err


def test_doctor_host_mode_and_help(monkeypatch, capsys):
    assert doctor.main(["--help"]) == 0
    assert "Usage: lmer doctor" in capsys.readouterr().out
    assert doctor.main(["--bogus"]) == 2
    assert "Unknown option" in capsys.readouterr().out

    # Clean host run without container errors when running in repo checkout
    monkeypatch.delenv("CLAUDE_CONTAINER", raising=False)
    # Host mode even when the suite itself runs inside a session container.
    monkeypatch.setattr(doctor, "CONTAINER_ENV_MARKER", REPO_ROOT / "tests" / "no-such-marker")
    monkeypatch.setenv("LMER_WORK_REPO_PATH", str(REPO_ROOT / "tests" / "no-such-work"))
    monkeypatch.setenv("LMER_DOCTOR_TASKDEF_DIR", str(REPO_ROOT / "tests" / "no-such-taskdef"))
    rc = lmer_main.main(["doctor", "-q"])
    assert rc == 0


def test_statusline_fallback_indicators(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("LMER_RESOURCES_DIR", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONTAINER", "true")
    monkeypatch.setenv("LMER_DANGER_ZONE", "1")
    import io

    monkeypatch.setattr("sys.stdin", type("S", (), {"buffer": io.BytesIO(b"{}")})())
    assert statusline.main([]) == 0
    assert capsys.readouterr().out.strip() == "📦⚡"


def test_target_commands_error_without_service_container(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("LMER_SERVICE_TARGET_FILE", str(tmp_path / "missing"))
    monkeypatch.delenv("LMER_SERVICE_CONTAINER", raising=False)
    monkeypatch.delenv("LMER_SERVICE_GROUP", raising=False)

    assert target.exec_main(["true"]) == 1
    assert "not in service mode" in capsys.readouterr().err
    assert target.logs_main([]) == 1
    assert "not in service mode" in capsys.readouterr().err


def test_reset_unsupported_runtime_rejected(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LMER_CONTAINER_RUNTIME", "docker")
    assert reset.main(["--help"]) == 0
    assert reset.main([]) == 1
    assert "is not supported; use podman" in capsys.readouterr().err


def test_chrome_instance_name_extraction():
    assert chrome._extract_instance_name('{"name": "workspace-01", "pid": 123}') == "workspace-01"
    assert chrome._extract_instance_name("not json") == ""


def test_wave3_stdlib_only_under_system_python():
    """All 6 ported command modules + main.py run under bare python3 without .venv."""
    env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": str(REPO_ROOT / "src")}
    proc = subprocess.run(
        [
            "python3",
            "-m",
            "lmer_cli.main",
            "doctor",
            "--help",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert os.access(REPO_ROOT / "bin" / "doctor", os.X_OK)
