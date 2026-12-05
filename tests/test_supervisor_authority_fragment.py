"""A worker is told its supervisor scopes and the rules around them (#594, #603)."""
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from lmer_cli.supervisor_scopes import SCOPES
from tests.test_orchestrate_authority_scopes import GATES

REPO = Path(__file__).resolve().parents[1]
RENDERER = REPO / "libexec" / "render-prompt-fragment.py"


def _render(env):
    clean = {key: value for key, value in os.environ.items() if not key.startswith("LMER_")}
    result = subprocess.run([sys.executable, str(RENDERER), str(REPO / "prompts/orchestrator-ask.md.jinja2")],
                            env={**clean, "LMER_ASK_DIR": "/x", **env}, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return result.stdout


@pytest.mark.parametrize("granted", ["answer,confirm", "steer", ",".join(SCOPES)])
def test_the_fragment_names_the_launch_grant_and_every_scope(granted):
    out = _render({"LMER_SUPERVISOR_SCOPES": granted, "LMER_SUPERVISOR_AUTHORITY": "full"})
    assert f"This session started with these scopes granted: `{granted}`" in out
    for each in (*SCOPES, "none"):
        assert f"- `{each}`:" in out


def test_an_unset_grant_reads_as_none_and_the_operator_only_rules_are_there():
    out = _render({})
    assert "This session started with no scopes granted" in out
    assert "lmer-signal ask --operator-only" in out
    assert "counts for nothing" in out
    assert "[Ratchet · authority=steer]" in out
    assert "authority=answer+confirm" in out


def test_the_legacy_level_alone_does_not_read_as_a_grant():
    """An older daemon sets only the level; the scope fragment shows no grant."""
    out = _render({"LMER_SUPERVISOR_AUTHORITY": "full"})
    assert "This session started with no scopes granted" in out
    assert "a level name from an older platform (`approvals`, `full`)" in out


def test_the_fragment_lists_every_operator_only_gate():
    out = " ".join(_render({}).split())
    for gate in GATES:
        assert gate in out, gate


def test_the_fragment_teaches_ask_kind_and_the_kindless_rule():
    out = _render({})
    assert ("A decision you asked with `--kind K` is made only by an answer to that question, "
            "or by a record whose stamp includes `K`. A stamp of another scope does not decide it.") in out
    assert "lmer-signal ask --kind answer|confirm|steer|scope|lifecycle" in out
    assert "A question asked without `--kind` can be answered by Ratchet only where both `answer` and `confirm` are granted" in out
    assert 'work log "acted on <message id> (authority=<stamp>): <what>"' in out


def test_the_fragment_follows_the_configured_name():
    out = _render({"LMER_PLATFORM_ASSISTANT_NAME": "Sprocket"})
    assert "### What Sprocket may approve" in out
    assert "[Sprocket · authority=steer]" in out


def test_cli_env_dict_forwards_the_level():
    source = (REPO / "src/lmer_cli/cli.py").read_text(encoding="utf-8")
    assert re.search(r'"LMER_SUPERVISOR_AUTHORITY":\s*os\.environ\.get\("LMER_SUPERVISOR_AUTHORITY"\)', source)


def test_documented_in_the_env_var_reference():
    reference = (REPO / "docs/LMER-CLI.md").read_text(encoding="utf-8")
    assert "**`LMER_SUPERVISOR_AUTHORITY`**" in reference
    assert "**`LMER_SUPERVISOR_SCOPES`**" in reference
