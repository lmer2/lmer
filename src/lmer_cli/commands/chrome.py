"""CLI handler for ``lmer chrome launch`` (replaces ``bin/chrome-agent-launch``)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Optional, Sequence

_HARNESS_COMMS = frozenset({"claude", "codex", "pi", "agy", "node"})
_SAFE_INSTANCE_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_NAME_FALLBACK_RE = re.compile(r'"name"\s*:\s*"([^"]*)"')


def _pid_starttime(pid: int) -> Optional[str]:
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return None
    sep = stat_text.rfind(") ")
    if sep == -1:
        return None
    fields = stat_text[sep + 2:].split()
    if len(fields) < 20:
        return None
    val = fields[19].strip()
    return val if val else None


def _session_key() -> Optional[str]:
    pid: Optional[int] = os.getpid()
    for _ in range(10):
        if pid is None or pid <= 1:
            return None
        try:
            comm = Path(f"/proc/{pid}/comm").read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if comm in _HARNESS_COMMS:
            start = _pid_starttime(pid)
            return f"{pid}-{start or '0'}"
        try:
            status_text = Path(f"/proc/{pid}/status").read_text(encoding="utf-8")
        except OSError:
            return None
        ppid: Optional[int] = None
        for line in status_text.splitlines():
            if line.startswith("PPid:"):
                raw = line.split(":", 1)[1].strip()
                if raw.isdigit():
                    ppid = int(raw)
                break
        pid = ppid
    return None


def _extract_instance_name(stdout: str) -> str:
    try:
        payload = json.loads(stdout)
        if isinstance(payload, dict) and isinstance(payload.get("name"), str):
            return payload["name"]
    except (ValueError, TypeError):
        pass
    match = _NAME_FALLBACK_RE.search(stdout)
    return match.group(1) if match else ""


def _instance_pid(registry_path: Path, name: str) -> Optional[int]:
    if not registry_path.is_file():
        return None
    try:
        data = json.loads(registry_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    entry = data.get(name)
    if not isinstance(entry, dict):
        return None
    raw_pid = entry.get("pid")
    if isinstance(raw_pid, bool):
        return None
    if isinstance(raw_pid, int):
        return raw_pid
    if isinstance(raw_pid, str) and raw_pid.isdigit():
        return int(raw_pid)
    return None


def launch_main(argv: Optional[Sequence[str]] = None) -> int:
    """Launch ``chrome-agent`` and record its identity in the session ledger (#410)."""
    args = list(sys.argv[1:] if argv is None else argv)
    # Capture stdout only, as the bash wrapper's ``out="$(chrome-agent launch)"``
    # did. stderr stays inherited and live: a browser that inherits a piped
    # stderr and stays up would hold the pipe open, and run() would block
    # until that browser exited (MR !522 review).
    try:
        proc = subprocess.run(
            ["chrome-agent", "launch", *args],
            stdout=subprocess.PIPE,
            text=True,
            check=False,
        )
    except OSError as exc:
        print(f"chrome-agent-launch: failed to run chrome-agent: {exc}", file=sys.stderr)
        return 127

    if proc.stdout:
        print(proc.stdout.rstrip("\n"))
    if proc.returncode != 0:
        return proc.returncode

    name = _extract_instance_name(proc.stdout)
    if not name or not _SAFE_INSTANCE_RE.fullmatch(name):
        print("⚠️  chrome-agent-launch: could not record the instance name;", file=sys.stderr)
        print("   SessionEnd will not sweep it. Stop it yourself when done.", file=sys.stderr)
        return 0

    key = _session_key()
    if not key:
        print("⚠️  chrome-agent-launch: no session to attribute this browser to;", file=sys.stderr)
        print("   SessionEnd will not sweep it. Stop it yourself when done.", file=sys.stderr)
        return 0

    ledger_root = Path(os.environ.get("LMER_CHROME_AGENT_LEDGER_DIR") or "/tmp/chrome-agent-lmer")
    ledger = ledger_root / f"{key}.instances"

    registry = Path(os.environ.get("LMER_CHROME_AGENT_REGISTRY") or "/tmp/chrome-agent/registry.json")
    pid = _instance_pid(registry, name)
    start = _pid_starttime(pid) if pid is not None else None
    if pid is None or not start:
        print(f"⚠️  chrome-agent-launch: could not pin {name} to a process;", file=sys.stderr)
        print("   SessionEnd will not sweep it. Stop it yourself when done.", file=sys.stderr)
        return 0

    try:
        ledger.parent.mkdir(parents=True, exist_ok=True)
        with open(ledger, "a", encoding="utf-8") as handle:
            handle.write(f"{name} {pid} {start}\n")
    except OSError:
        pass
    return 0
