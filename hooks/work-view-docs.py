#!/Agents/global/.venv/bin/python3
"""
Hook for work-view-docs command.
Reads the work repository tool documentation.
"""
import os
import sys
from pathlib import Path


def find_docs_file():
    """Find the work repository docs file."""
    override = os.environ.get("LMER_RESOURCES_DIR", "").strip()
    if override:
        cand = Path(override) / "lmer-docs" / "WORK-REPO.md"
        if cand.exists():
            return cand

    # Try package/sibling root first, then legacy mounted paths.
    sibling_root = Path(__file__).resolve().parent.parent
    for base in (sibling_root, Path("/Agents/global"), Path("/home/developer/.lmer")):
        for rel in (("lmer-docs", "WORK-REPO.md"), ("docs", "WORK-REPO.md")):
            cand = base.joinpath(*rel)
            if cand.exists():
                return cand

    # Fallback to current directory
    for rel in (("lmer-docs", "WORK-REPO.md"), ("docs", "WORK-REPO.md"), ("WORK-REPO.md",)):
        cand = Path.cwd().joinpath(*rel)
        if cand.exists():
            return cand

    return None


def main():
    """Read and display work repository documentation."""
    docs_file = find_docs_file()

    if not docs_file:
        print("❌ Work repository documentation not found", file=sys.stderr)
        print("   Expected location: lmer-docs/WORK-REPO.md", file=sys.stderr)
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
