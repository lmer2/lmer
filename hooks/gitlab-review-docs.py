#!/Agents/global/.venv/bin/python3
"""
Hook for gitlab-review-docs command.
Reads the GitLab review tool documentation.
"""
import os
import sys
from pathlib import Path


def find_docs_file():
    """Find the gitlab-review docs file."""
    override = os.environ.get("LMER_RESOURCES_DIR", "").strip()
    if override:
        cand = Path(override) / "lmer-docs" / "GITLAB-REVIEW.md"
        if cand.exists():
            return cand

    sibling_root = Path(__file__).resolve().parent.parent
    for base in (sibling_root, Path("/Agents/global"), Path("/home/developer/.lmer")):
        for rel in (("lmer-docs", "GITLAB-REVIEW.md"), ("docs", "GITLAB-REVIEW.md")):
            cand = base.joinpath(*rel)
            if cand.exists():
                return cand

    for rel in (("lmer-docs", "GITLAB-REVIEW.md"), ("docs", "GITLAB-REVIEW.md"), ("GITLAB-REVIEW.md",)):
        cand = Path.cwd().joinpath(*rel)
        if cand.exists():
            return cand

    return None


def main():
    """Read and display gitlab-review documentation."""
    docs_file = find_docs_file()

    if not docs_file:
        print("❌ GitLab review documentation not found", file=sys.stderr)
        print("   Expected location: docs/GITLAB-REVIEW.md", file=sys.stderr)
        return 1

    try:
        content = docs_file.read_text(encoding='utf-8')
        print(content)
        return 0
    except Exception as e:
        print(f"❌ Error reading documentation: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
