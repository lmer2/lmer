"""CLI handler for ``lmer internal git-askpass``."""

from __future__ import annotations

import os
import sys
from typing import Optional, Sequence


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Answer Git username/password prompts from ``LMER_GIT_ASKPASS_*`` env vars."""
    args = list(sys.argv[1:] if argv is None else argv)
    prompt = args[0] if args else ""

    if prompt.startswith("Username for "):
        val = os.environ.get("LMER_GIT_ASKPASS_USERNAME")
        if not val:
            print("LMER_GIT_ASKPASS_USERNAME is required", file=sys.stderr)
            return 1
        print(val)
        return 0

    if prompt.startswith("Password for "):
        val = os.environ.get("LMER_GIT_ASKPASS_PASSWORD")
        if not val:
            print("LMER_GIT_ASKPASS_PASSWORD is required", file=sys.stderr)
            return 1
        print(val)
        return 0

    print(f"lmer-git-askpass: unrecognized Git prompt: {prompt or '<empty>'}", file=sys.stderr)
    return 1
