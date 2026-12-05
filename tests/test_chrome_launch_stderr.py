"""``lmer chrome launch`` must not wait on a browser that inherited stderr (MR !522).

The bash wrapper captured only stdout (``out="$(chrome-agent launch)"``) and
let stderr through live. Piping stderr as well makes ``subprocess.run`` wait
for EOF on it, so a browser that inherits stderr and stays up would block the
launch until that browser exits.
"""

from __future__ import annotations

import os
import time

from lmer_cli.commands import chrome


def test_launch_returns_while_a_child_still_holds_stderr(tmp_path, monkeypatch, capsys):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "chrome-agent"
    # The "browser" detaches stdout but keeps the inherited stderr open.
    fake.write_text(
        "#!/bin/sh\n"
        "echo 'launched: workspace-01'\n"
        "echo 'chrome-agent: starting' >&2\n"
        "(exec >/dev/null; sleep 20) &\n"
        "exit 0\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")

    started = time.monotonic()
    rc = chrome.launch_main([])
    elapsed = time.monotonic() - started

    assert rc == 0
    assert elapsed < 10, f"launch blocked on the child's stderr for {elapsed:.1f}s"
    assert "launched: workspace-01" in capsys.readouterr().out


def test_launch_passes_failure_exit_code_through(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "chrome-agent"
    fake.write_text("#!/bin/sh\necho 'boom' >&2\nexit 7\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")

    assert chrome.launch_main([]) == 7
