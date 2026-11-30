"""CLI handlers for ``lmer target {exec,logs}`` (ported from bash)."""

from __future__ import annotations

import os
from pathlib import Path
import sys
from typing import Optional, Sequence

#: Must stay identical to ``lmer_cli.container.target_switch.DEFAULT_TARGET_FILE``.
DEFAULT_TARGET_FILE = "/home/developer/.lmer-session/service-target"


def _read_pointer_file(path: Path) -> Optional[tuple[str, str, str]]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    if len(lines) < 2:
        return None
    name = lines[0].strip()
    container = lines[1].strip()
    workdir = (lines[2].strip() if len(lines) > 2 else "") or "/"
    if not container:
        return None
    return name, container, workdir


def _target_file_path() -> Path:
    return Path(os.environ.get("LMER_SERVICE_TARGET_FILE") or DEFAULT_TARGET_FILE)


def exec_main(argv: Optional[Sequence[str]] = None) -> int:
    """Run a command inside the currently targeted service container."""
    args = list(sys.argv[1:] if argv is None else argv)

    target_file = _target_file_path()
    service_name = os.environ.get("LMER_SERVICE_NAME", "")
    service_container = os.environ.get("LMER_SERVICE_CONTAINER", "")
    service_workdir = os.environ.get("LMER_SERVICE_WORKDIR", "")

    if target_file.is_file():
        parsed = _read_pointer_file(target_file)
        if parsed is None:
            print(f"❌ target-exec: {target_file} is malformed", file=sys.stderr)
            print("   (expected service name, container id and workdir, one per line)", file=sys.stderr)
            print("   Run: target-switch <service>", file=sys.stderr)
            return 1
        service_name, service_container, service_workdir = parsed

    if not service_container:
        group = os.environ.get("LMER_SERVICE_GROUP", "")
        if group:
            print(f"❌ target-exec: no service selected yet in group '{group}'", file=sys.stderr)
            print("   Run 'target-switch' to list the group's members, then", file=sys.stderr)
            print("   'target-switch <service>' to pick one", file=sys.stderr)
        else:
            print("❌ target-exec: not in service mode (LMER_SERVICE_CONTAINER not set)", file=sys.stderr)
            print("   Use --service <name> or --service-group <project> when launching lmer", file=sys.stderr)
        return 1

    if not args:
        print("Usage: target-exec <command> [args...]", file=sys.stderr)
        print("  Runs a command inside the target service container", file=sys.stderr)
        print(f"  Service:   {service_name or 'unknown'}", file=sys.stderr)
        print(f"  Container: {service_container}", file=sys.stderr)
        print(f"  Workdir:   {service_workdir or '/'}", file=sys.stderr)
        return 1

    try:
        os.execvp("podman", ["podman", "exec", "-w", service_workdir or "/", service_container, *args])
    except OSError as exc:
        print(f"❌ target-exec: failed to execute podman: {exc}", file=sys.stderr)
        return 1
    return 0


def logs_main(argv: Optional[Sequence[str]] = None) -> int:
    """Tail logs from the target service container or an explicitly named container."""
    args = list(sys.argv[1:] if argv is None else argv)
    lines = args[1] if len(args) > 1 and args[1] else "50"

    if args and args[0]:
        try:
            os.execvp("podman", ["podman", "logs", "--tail", lines, "-f", args[0]])
        except OSError as exc:
            print(f"❌ target-logs: failed to execute podman: {exc}", file=sys.stderr)
            return 1
        return 0

    target_file = _target_file_path()
    service_container = os.environ.get("LMER_SERVICE_CONTAINER", "")

    if target_file.is_file():
        parsed = _read_pointer_file(target_file)
        if parsed is None:
            print(f"❌ target-logs: {target_file} is malformed", file=sys.stderr)
            print("   (expected service name, container id and workdir, one per line)", file=sys.stderr)
            print("   Run 'target-switch <service>', or name a container:", file=sys.stderr)
            print("   target-logs <container>", file=sys.stderr)
            return 1
        service_container = parsed[1]

    if not service_container:
        group = os.environ.get("LMER_SERVICE_GROUP", "")
        if group:
            print(f"❌ target-logs: no service selected yet in group '{group}'", file=sys.stderr)
            print("   Run 'target-switch' to list the group's members, or pass a", file=sys.stderr)
            print("   container name: target-logs <container>", file=sys.stderr)
        else:
            print("❌ target-logs: not in service mode (LMER_SERVICE_CONTAINER not set)", file=sys.stderr)
            print("   Use --service <name> or --service-group <project> when launching lmer", file=sys.stderr)
        return 1

    try:
        os.execvp("podman", ["podman", "logs", "--tail", lines, "-f", service_container])
    except OSError as exc:
        print(f"❌ target-logs: failed to execute podman: {exc}", file=sys.stderr)
        return 1
    return 0
