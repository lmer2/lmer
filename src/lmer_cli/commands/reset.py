"""CLI handler for ``lmer reset`` (replaces ``bin/lmer-reset``)."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Optional, Sequence


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Clean up local lmer state, tool installation, and container artifacts."""
    args = list(sys.argv[1:] if argv is None else argv)
    assume_yes = False
    for arg in args:
        if arg in ("-h", "--help"):
            print("Usage: lmer reset [-y|--yes]")
            return 0
        if arg in ("-y", "--yes"):
            assume_yes = True
        else:
            print(f"Unknown option: {arg}", file=sys.stderr)
            return 2

    print("🧹 LMER Reset Script")
    print("====================")
    print("")
    print("This will remove:")
    print("  • ~/.lmer/ directory (runtime state)")
    print("  • uv tool installed 'lmer' package")
    print("  • lmer container image")
    print("  • Any containers using that image")
    print("")

    lmer_dir = Path.home() / ".lmer"
    lmer_dir_exists = lmer_dir.is_dir()
    if lmer_dir_exists:
        print("Found: ~/.lmer/ directory")

    uv_tool_exists = False
    if shutil.which("uv"):
        uv_proc = subprocess.run(["uv", "tool", "list"], capture_output=True, text=True, check=False)
        if uv_proc.returncode == 0:
            for line in uv_proc.stdout.splitlines():
                if line.startswith("lmer "):
                    uv_tool_exists = True
                    print("Found: uv tool 'lmer'")
                    break

    raw_runtime = os.environ.get("LMER_CONTAINER_RUNTIME", "")
    runtime = raw_runtime.strip().lower()
    if runtime == "":
        runtime = "podman" if shutil.which("podman") else ""
    elif runtime == "podman":
        if not shutil.which(runtime):
            print(f"❌ LMER_CONTAINER_RUNTIME={runtime} but {runtime} is not on PATH", file=sys.stderr)
            return 1
    else:
        print(f"❌ LMER_CONTAINER_RUNTIME='{raw_runtime}' is not supported; use podman", file=sys.stderr)
        return 1

    image_exists = False
    container_ids: list[str] = []
    if runtime:
        inspect_proc = subprocess.run(
            [runtime, "image", "inspect", "lmer"],
            capture_output=True,
            text=True,
            check=False,
        )
        if inspect_proc.returncode == 0:
            image_exists = True
            print(f"Found: lmer image ({runtime})")

        ps_proc = subprocess.run(
            [runtime, "ps", "-aq", "--filter", "ancestor=lmer"],
            capture_output=True,
            text=True,
            check=False,
        )
        if ps_proc.returncode == 0:
            container_ids = [cid.strip() for cid in ps_proc.stdout.splitlines() if cid.strip()]
            if container_ids:
                print("Found: containers using the image")

    if not lmer_dir_exists and not uv_tool_exists and not image_exists and not container_ids:
        print("")
        print("✅ Nothing to clean up - already in fresh state")
        return 0

    if not assume_yes:
        print("")
        sys.stdout.write("Proceed with cleanup? [y/N] ")
        sys.stdout.flush()
        reply = sys.stdin.readline().strip()
        print("")
        if not reply or reply[0].lower() != "y":
            print("Aborted.")
            return 1
        print("")

    if lmer_dir_exists:
        print("🗑️  Removing ~/.lmer/ ...")
        try:
            shutil.rmtree(lmer_dir)
        except OSError:
            print("   Some files need elevated permissions, using sudo...")
            sudo_proc = subprocess.run(["sudo", "rm", "-rf", str(lmer_dir)], check=False)
            if sudo_proc.returncode != 0:
                return sudo_proc.returncode
        print("   Done")

    if uv_tool_exists:
        print("🗑️  Uninstalling uv tool 'lmer' ...")
        uv_rm = subprocess.run(["uv", "tool", "uninstall", "lmer"], check=False)
        if uv_rm.returncode != 0:
            return uv_rm.returncode
        print("   Done")

    if runtime:
        if container_ids:
            print("🗑️  Removing containers ...")
            rm_proc = subprocess.run([runtime, "rm", "-f", *container_ids], check=False)
            if rm_proc.returncode != 0:
                return rm_proc.returncode
            print("   Done")

        if image_exists:
            print("🗑️  Removing lmer image ...")
            rmi_proc = subprocess.run([runtime, "rmi", "lmer"], check=False)
            if rmi_proc.returncode != 0:
                return rmi_proc.returncode
            print("   Done")

    print("")
    print("✅ Reset complete!")
    print("")
    print("To test fresh install:")
    print("")
    print("  # From local path:")
    print("  uv tool install lmer --from /path/to/lmer")
    print("")
    print("  # From git URL:")
    print("  uv tool install lmer --from git+https://github.com/lmer2/lmer.git")
    print("")
    print("  # With branch/tag/ref:")
    print("  uv tool install lmer --from git+https://github.com/lmer2/lmer.git@main")
    print("  uv tool install lmer --from git+https://github.com/lmer2/lmer.git@prep-release")
    print("")
    print("Then test:")
    print("  cd /tmp && lmer review")
    return 0
