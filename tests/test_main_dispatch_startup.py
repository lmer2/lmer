"""Startup latency, import isolation, and route-table tests for ``lmer_cli.main``."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from lmer_cli import main as lmer_main

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"

_FORBIDDEN_STARTUP_MODULES = (
    "lmer_cli.cli",
    "requests",
    "fastapi",
    "yaml",
    "dotenv",
    "mautrix",
)


def _run_clean_python(snippet: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONPATH": str(SRC_DIR)}
    return subprocess.run(
        [sys.executable, "-c", snippet],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )


def test_importing_main_and_rendering_help_loads_no_heavy_modules():
    """D7: ``lmer --help`` and ``lmer gate --help`` stay stdlib-only."""
    code = f"""
import io, sys, contextlib
import lmer_cli.main as m

for argv in (["--help"], ["gate", "--help"], ["gitlab", "--help"], ["internal", "--help"]):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = m.main(argv)
    assert rc == 0, (argv, rc)

loaded = [name for name in {_FORBIDDEN_STARTUP_MODULES!r} if name in sys.modules]
import json
print(json.dumps({{"loaded": loaded}}))
"""
    proc = _run_clean_python(code)
    payload = json.loads(proc.stdout)
    assert payload["loaded"] == []


def test_top_level_help_lists_unified_groups_and_hides_internal(capsys):
    rc = lmer_main.main(["--help"])
    assert rc == 0
    out = capsys.readouterr().out
    for token in ("Core:", "Gate:", "Work & Schema:", "Forge:", "Session:", "Chat:", "lmer run"):
        assert token in out
    assert "internal" not in out.lower()


@pytest.mark.parametrize("group", sorted(lmer_main._GROUP_ROUTES))
def test_group_help_lists_verbs_without_invoking_handlers(group, capsys):
    rc = lmer_main.main([group, "--help"])
    assert rc == 0
    out = capsys.readouterr().out
    for verb in lmer_main._GROUP_ROUTES[group]:
        assert verb in out


def test_unknown_group_subcommand_exits_2(capsys):
    rc = lmer_main.main(["gate", "nonexistent"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "unknown 'gate' subcommand 'nonexistent'" in err


def test_unknown_task_name_falls_back_to_run_compat(monkeypatch):
    calls: list[list[str]] = []

    def fake_cli_main(argv=None):
        calls.append(list(argv or []))
        return 7

    monkeypatch.setattr(
        lmer_main,
        "_load_target",
        lambda mod, attr: fake_cli_main if (mod, attr) == ("lmer_cli.cli", "main") else None,
    )

    assert lmer_main.main(["develop", "agents/global"]) == 7
    assert lmer_main.main(["run", "develop", "agents/global"]) == 7
    assert lmer_main.main(["build", "--dry-run"]) == 7
    assert calls == [
        ["develop", "agents/global"],
        ["develop", "agents/global"],
        ["build", "--dry-run"],
    ]


def test_no_arg_handlers_preserve_and_restore_sys_argv(monkeypatch):
    observed: list[list[str]] = []
    original = list(sys.argv)

    def fake_work_main():
        observed.append(list(sys.argv))
        return 0

    monkeypatch.setattr(lmer_main, "_load_target", lambda _mod, _attr: fake_work_main)

    rc = lmer_main.main(["work", "log", "hello"])
    assert rc == 0
    assert observed == [["lmer work", "log", "hello"]]
    assert sys.argv == original


def test_slack_subcommand_dispatch(monkeypatch):
    dispatched: list[tuple[str, str, list[str]]] = []

    def fake_load(mod, attr):
        def handler(argv=None):
            dispatched.append((mod, attr, list(argv or [])))
            return 0
        return handler

    monkeypatch.setattr(lmer_main, "_load_target", fake_load)

    assert lmer_main.main(["slack", "listener", "--flag"]) == 0
    assert lmer_main.main(["slack", "connector", "--flag"]) == 0
    assert lmer_main.main(["slack", "post", "hi"]) == 0
    assert dispatched == [
        ("slack_chat.listener", "main", ["--flag"]),
        ("slack_chat.connector", "main", ["--flag"]),
        ("slack_chat.cli", "main", ["post", "hi"]),
    ]


def test_none_return_normalizes_to_zero(monkeypatch):
    monkeypatch.setattr(lmer_main, "_load_target", lambda _m, _a: (lambda _argv: None))
    assert lmer_main.main(["session", "spawn", "--task", "develop"]) == 0
