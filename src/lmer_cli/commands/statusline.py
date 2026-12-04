"""CLI handler for ``lmer internal statusline`` (replaces ``bin/claude-status``)."""

from __future__ import annotations

import os
import sys
from typing import Optional, Sequence

from lmer_cli import resources


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Delegate Claude statusline JSON payload on stdin to ``hooks/statusline.py``."""
    _ = argv
    try:
        renderer = resources.hooks_dir() / "statusline.py"
    except FileNotFoundError:
        renderer = None

    if renderer is not None and renderer.is_file():
        os.execv(sys.executable, [sys.executable, str(renderer)])

    # Drain stdin cleanly before printing fallback indicators.
    try:
        sys.stdin.buffer.read()
    except OSError:
        pass

    indicators = ""
    if os.environ.get("CLAUDE_CONTAINER") == "true":
        indicators += "📦"
    if os.environ.get("LMER_DANGER_ZONE") == "1":
        indicators += "⚡"
    print(indicators)
    return 0
