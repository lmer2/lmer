"""LMER_HOST: the machine's short name, resolved on the host and forwarded (#626)."""
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from lmer_cli import comms
from lmer_cli.cli import _thread_post_label

CLI_PY = Path(__file__).parent.parent / "src" / "lmer_cli" / "cli.py"


def test_cli_env_dict_forwards_the_resolved_host():
    source = CLI_PY.read_text()
    assert re.search(r"""["']LMER_HOST["']\s*:\s*host_label\(\s*\)""", source), (
        "LMER_HOST entry missing from cli.py env dict"
    )


def test_the_setting_wins_over_the_hostname(monkeypatch):
    monkeypatch.setattr(comms.socket, "gethostname", lambda: "should-not-be-read")
    assert comms.host_label({"LMER_HOST": "  box1  "}) == "box1"


@pytest.mark.parametrize("hostname, expected", [
    ("build01.ch2.example.com", "build01"),
    ("build01", "build01"),
])
def test_unset_falls_back_to_the_first_dns_label(monkeypatch, hostname, expected):
    monkeypatch.setattr(comms.socket, "gethostname", lambda: hostname)
    assert comms.host_label({}) == expected
    assert comms.host_label({"LMER_HOST": "   "}) == expected


def test_one_line_and_bounded():
    assert comms.host_label({"LMER_HOST": "a\nb"}) == "a b"
    assert len(comms.host_label({"LMER_HOST": "x" * 100})) == comms.MAX_HOST_CHARS


def test_a_shell_sessions_thread_label_names_the_host(monkeypatch):
    """A shell ``lmer chat`` has no platform run; its "Sent by" line still says
    which machine (#626)."""
    monkeypatch.setenv("LMER_HOST", "box")
    assert _thread_post_label(SimpleNamespace(session=" s1 "), "develop") == "lmer session s1 · box"
    assert _thread_post_label(SimpleNamespace(session=None), "develop") == "lmer develop · box"
    assert _thread_post_label(SimpleNamespace(), None) == "an lmer session · box"
