"""CLI implementations for ``lmer gate {check,commit,push,checkpoint}``."""

from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import traceback
from typing import Callable, Optional, Sequence

from lmer_cli import env_sources, push_result
from lmer_cli.container.clone_and_exec import _scrub_credentials
from lmer_cli.gates import (
    BASELINE_FALLBACK,
    BASELINE_GATE,
    Colors,
    GateSystem,
    commit_gate,
    receipt_argv,
)
from lmer_cli.push_lease import LeaseError, PushLease
from lmer_cli.push_transport import inspect_expectation
from lmer_cli.util import get_bool_env

try:
    from work_repo.run_state import emit_gate_event
except ImportError:  # run-state wiring must never break a gate
    def emit_gate_event(gate, outcome, **kwargs):
        pass

try:
    from lmer_cli.gate_lock import hold_gate_lock
except ImportError:  # lock wiring must never break a gate, like receipts
    @contextmanager
    def hold_gate_lock(label):
        yield


def check_main(
    argv: Optional[Sequence[str]] = None,
    *,
    gate_system_cls: type[GateSystem] = GateSystem,
    commit_gate_fn: Callable[..., int] = commit_gate,
    emit_gate_event_fn: Optional[Callable[..., object]] = None,
    hold_gate_lock_fn: Optional[Callable[[str], object]] = None,
    prog_name: str = "gate-check",
) -> int:
    """Run ``gate check`` without committing."""
    args_list = list(sys.argv[1:] if argv is None else argv)
    if "-h" in args_list or "--help" in args_list:
        print(
            f"usage: {prog_name} [-h] [-v] [--debug] [--baseline] [--print-pins [REV]]\n\n"
            "Run all gate checks without committing."
        )
        return 0
    verbose = "-v" in args_list or "--verbose" in args_list
    debug = "--debug" in args_list
    baseline = "--baseline" in args_list
    if "--print-pins" in args_list:
        following = args_list[args_list.index("--print-pins") + 1:]
        revision = following[0] if following and not following[0].startswith("-") else "HEAD"
        return gate_system_cls(verbose=verbose, debug=debug).print_baseline_pins(revision)

    emit_fn = emit_gate_event if emit_gate_event_fn is None else emit_gate_event_fn
    lock_fn = hold_gate_lock if hold_gate_lock_fn is None else hold_gate_lock_fn

    started = time.monotonic()
    # The marker covers the WHOLE command, receipt included (issue #201): a
    # work-repo commit landing anywhere in this window would move tracked
    # files under the running suite and fail its /work isolation guard.
    with lock_fn("gate-check"):
        gate = gate_system_cls(verbose=verbose, debug=debug)
        if baseline:
            # The initial-baseline form (#452). Only a fallback goes on to the
            # normal gate below, which then records its own ordinary receipt.
            outcome = gate.run_baseline_gate()
            final = outcome.kind != BASELINE_FALLBACK
            try:
                emit_fn(
                    BASELINE_GATE,
                    BASELINE_FALLBACK if not final
                    else ("pass" if outcome.exit_code == 0 else "fail"),
                    exit_code=outcome.exit_code if final else None,
                    duration_s=time.monotonic() - started,
                    argv=receipt_argv(),
                    **gate.baseline_receipt(outcome),
                )
            except Exception:
                pass
            if final:
                return outcome.exit_code
            gate = gate_system_cls(verbose=verbose, debug=debug)
            started = time.monotonic()
        rc = commit_gate_fn(verbose=verbose, debug=debug, gate=gate)
        try:
            # Receipt assembly AND append are fail-soft: no receipt problem may
            # ever change the gate's exit code.
            emit_fn(
                "gate-check",
                "pass" if rc == 0 else "fail",
                exit_code=rc,
                duration_s=time.monotonic() - started,
                summary=gate.receipt_summary(),
                argv=receipt_argv(),
                # What the tests check actually covered, as data (#269): a
                # narrowed or cache-served run is a pass with exit code 0
                # exactly like a full one.
                **gate.receipt_test_fields(),
            )
        except Exception:
            pass
    return rc


def _head_sha() -> Optional[str]:
    """Best-effort sha of HEAD immediately after the commit; None when unreadable."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True, text=True, check=False,
        )
        if result.returncode == 0:
            return result.stdout.strip() or None
    except Exception:
        pass
    return None


def gate_commit(
    message: str,
    verbose: bool = False,
    bypass: bool = False,
    *,
    gate_system_cls: type[GateSystem] = GateSystem,
    emit_gate_event_fn: Optional[Callable[..., object]] = None,
    head_sha_fn: Optional[Callable[[], Optional[str]]] = None,
) -> int:
    """Run gate checks and commit if passed.

    Emits exactly ONE gate receipt per invocation, at the end, so the
    receipt can carry the whole-command exit code and — when a commit
    actually landed (pass or bypass) — the resulting commit sha (#88).
    """
    emit_fn = emit_gate_event if emit_gate_event_fn is None else emit_gate_event_fn
    sha_fn = _head_sha if head_sha_fn is None else head_sha_fn
    started = time.monotonic()
    gate = None
    outcome = "bypass" if bypass else None

    def emit(exit_code: int, with_sha: bool = False) -> None:
        try:
            emit_fn(
                "gate-commit",
                outcome,
                exit_code=exit_code,
                duration_s=time.monotonic() - started,
                summary=gate.receipt_summary() if gate is not None else None,
                argv=receipt_argv(),
                commit_sha=sha_fn() if with_sha else None,
                **(gate.receipt_test_fields() if gate is not None else {}),
            )
        except Exception:
            pass

    if bypass:
        print(f"{Colors.YELLOW}{Colors.BOLD}⚠️  GATE COMMIT - Bypassing checks{Colors.NC}\n")
    else:
        print(f"{Colors.CYAN}{Colors.BOLD}🔒 GATE COMMIT - Running checks...{Colors.NC}\n")

        # LMER_QUICK_GATE_COMMIT skips the slow test suite; gate-check and
        # gate-push still run it, so coverage is preserved at push time.
        skip_tests = get_bool_env("LMER_QUICK_GATE_COMMIT")
        if skip_tests:
            print(f"{Colors.YELLOW}ℹ️  LMER_QUICK_GATE_COMMIT enabled — tests will be skipped{Colors.NC}")

        gate = gate_system_cls(verbose=verbose, commit_handoff=True)
        if not gate.run_commit_gate(skip_tests=skip_tests):
            print(f"\n{Colors.RED}❌ Commit aborted due to gate failures{Colors.NC}")
            outcome = "fail"
            emit(1)
            return 1
        outcome = "pass"

    # Check for Claude attribution in commit message
    claude_patterns = [
        "co-authored-by: claude",
        "co-authored-by: anthropic",
        "claude opus",
        "claude sonnet",
        "claude haiku",
        "noreply@anthropic.com",
    ]
    msg_lower = message.lower()
    for pattern in claude_patterns:
        if pattern in msg_lower:
            print(f"\n{Colors.RED}❌ Commit message contains Claude attribution: '{pattern}'{Colors.NC}")
            print(f"{Colors.RED}   Remove it and try again.{Colors.NC}")
            emit(1)
            return 1

    if outcome == "pass":
        print(f"\n{Colors.GREEN}✅ Gate checks passed!{Colors.NC}")
    print(f"{Colors.CYAN}Committing with message: {message}{Colors.NC}")

    result = subprocess.run(["git", "commit", "-m", message], check=False)

    if result.returncode == 0:
        print(f"{Colors.GREEN}✅ Commit successful!{Colors.NC}")
        if gate is not None and gate.handoff_test_cache_after_commit():
            print(f"{Colors.GREEN}✅ Test cache handed off to the clean post-commit tree{Colors.NC}")
        emit(0, with_sha=True)
    else:
        print(f"{Colors.RED}❌ Commit failed{Colors.NC}")
        emit(result.returncode)

    return result.returncode


def commit_main(
    argv: Optional[Sequence[str]] = None,
    *,
    gate_commit_fn: Optional[Callable[..., int]] = None,
    hold_gate_lock_fn: Optional[Callable[[str], object]] = None,
    prog_name: Optional[str] = None,
) -> int:
    """CLI entrypoint for ``gate commit``."""
    parser = argparse.ArgumentParser(
        prog=prog_name,
        description="Gate commit - enforces all rules before commit",
    )
    parser.add_argument("-m", "--message", help="Commit message", required=True)
    parser.add_argument("-v", "--verbose", action="store_true", help="Verbose output")
    parser.add_argument("--bypass", action="store_true", help="Bypass gate checks")

    args = parser.parse_args(None if argv is None else list(argv))
    commit_fn = gate_commit if gate_commit_fn is None else gate_commit_fn
    lock_fn = hold_gate_lock if hold_gate_lock_fn is None else hold_gate_lock_fn

    with lock_fn("gate-commit"):
        return commit_fn(args.message, args.verbose, args.bypass)


def quiet_print(text: str) -> None:
    """print() that cannot fail the recording of a result (closed pipe)."""
    try:
        print(text)
    except (OSError, ValueError):
        pass


def quiet_traceback() -> None:
    try:
        traceback.print_exc()
    except (OSError, ValueError):
        pass


def inspect_lease(remote: str, destination: str) -> int:
    """Read the expectation without rendering credential-bearing URLs."""
    try:
        endpoint, oid = inspect_expectation(remote, destination)
        print(f"Push endpoint: {endpoint}")
        print(f"{oid} {destination}")
        return 0
    except LeaseError as exc:
        print(f"Inspection refused: {exc}")
        return 1
    except (OSError, subprocess.SubprocessError):
        print("Inspection refused: operation could not complete; diagnostic output withheld")
        return 1


def source_oid(target_ref: Optional[str]) -> Optional[str]:
    """Read the commit OID for *target_ref*'s source locally before pushing."""
    source = "HEAD" if target_ref is None else target_ref.split(":", 1)[0]
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", source],
            capture_output=True, text=True, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    oid = result.stdout.strip()
    return oid if result.returncode == 0 and oid else None


def _push_child_env(base_env: Optional[dict[str, str]] = None) -> Optional[dict[str, str]]:
    """Forward host ``~/.lmer/.env`` allow-list to ``git push`` without mutating ``os.environ``."""
    target = os.environ if base_env is None else base_env
    if "LMER_PUSH_ALLOW_LIST" in target:
        return base_env
    fallback = env_sources.host_env_fallback(("LMER_PUSH_ALLOW_LIST",), env=target)
    if "LMER_PUSH_ALLOW_LIST" not in fallback:
        return base_env
    return {**target, "LMER_PUSH_ALLOW_LIST": fallback["LMER_PUSH_ALLOW_LIST"][0]}


def ordinary_push(target_ref: Optional[str], remote: str):
    """Preserve the existing explicit-ref and current-branch push commands."""
    run_kwargs: dict[str, object] = {"check": False}
    child_env = _push_child_env()
    if child_env is not None:
        run_kwargs["env"] = child_env

    if target_ref is not None:
        print(f"{Colors.CYAN}Pushing ref: {target_ref} -> "
              f"{_scrub_credentials(remote)}{Colors.NC}")
        result = subprocess.run(
            ["git", "push", remote, target_ref],
            **run_kwargs,
        )
    else:
        branch_result = subprocess.run(
            ["git", "branch", "--show-current"],
            capture_output=True, text=True, check=False,
        )
        branch = branch_result.stdout.strip()

        if not branch:
            print(f"{Colors.RED}❌ Could not determine current branch{Colors.NC}")
            return subprocess.CompletedProcess(["git", "push"], 1)

        print(f"{Colors.CYAN}Pushing branch: {branch}{Colors.NC}")
        result = subprocess.run(
            ["git", "push", "-u", remote, branch],
            **run_kwargs,
        )

    return result


class Once(argparse.Action):
    """Do not silently replace an explicit target with a later occurrence."""

    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest, None) is not None:
            parser.error(f"{option_string} may only be supplied once")
        setattr(namespace, self.dest, values)


def parse_push_args(argv: Optional[Sequence[str]] = None, *, prog: Optional[str] = None):
    """Parse one unambiguous push target; Git options are never forwarded."""
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Gate push - enforces all rules before push",
        allow_abbrev=False,
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Verbose output")
    parser.add_argument(
        "--bypass",
        action="store_true",
        help="Skip commit-gate checks except the secret and permission scans; allow-list and refspec safety still apply",
    )
    target = parser.add_mutually_exclusive_group()
    target.add_argument(
        "--tag",
        metavar="NAME",
        help="Push tag NAME (refs/tags/NAME) instead of the current branch",
    )
    target.add_argument(
        "--ref",
        metavar="REFSPEC",
        help="Push an explicit refspec instead of the current "
             "branch. Must be fully qualified (refs/heads/..., "
             "refs/tags/...) or <src>:<dst> with a fully "
             "qualified dst; force (+), deletion (:<dst>) and "
             "glob refspecs are refused",
    )
    target.add_argument(
        "--inspect-lease",
        metavar="DEST",
        action=Once,
        help="Read the current commit of one push branch; prints a "
             "transport/host/port label and OID, withholding URL "
             "userinfo/path/query/fragment and Git error output; "
             "Git tracing disabled; no push or gates",
    )
    target.add_argument(
        "--force-with-lease",
        nargs=2,
        action=Once,
        metavar=("DEST", "OLD_OID"),
        help="Push the clean current branch with an explicit lease: "
             "DEST must be refs/heads/<branch>, OLD_OID a full "
             "nonzero lowercase commit OID. Obtain explicit operator "
             "permission first; only then set "
             "LMER_FORCE_PUSH_EXPLICITLY_APPROVED_BY_USER=1 for "
             "this command (exactly \"1\"). Requires destination "
             "authorization; no automatic refresh or retry",
    )
    parser.add_argument("--remote", metavar="NAME", action=Once, help="Remote to push to (default: origin)")
    args = parser.parse_args(None if argv is None else list(argv))
    if args.remote is None:
        args.remote = "origin"
    return args


def gate_push(
    verbose: bool = False,
    tag: Optional[str] = None,
    ref: Optional[str] = None,
    remote: str = "origin",
    force_with_lease=None,
    bypass: bool = False,
    *,
    gate_system_cls: type[GateSystem] = GateSystem,
    emit_gate_event_fn: Optional[Callable[..., object]] = None,
    source_oid_fn: Optional[Callable[[Optional[str]], Optional[str]]] = None,
    ordinary_push_fn: Optional[Callable[[Optional[str], str], object]] = None,
    quiet_print_fn: Optional[Callable[[str], None]] = None,
    quiet_traceback_fn: Optional[Callable[[], None]] = None,
    print_fn: Optional[Callable[..., None]] = None,
) -> int:
    """Run gate checks and push if passed."""
    emit_fn = emit_gate_event if emit_gate_event_fn is None else emit_gate_event_fn
    oid_fn = source_oid if source_oid_fn is None else source_oid_fn
    push_fn = ordinary_push if ordinary_push_fn is None else ordinary_push_fn
    qprint_fn = quiet_print if quiet_print_fn is None else quiet_print_fn
    qtrace_fn = quiet_traceback if quiet_traceback_fn is None else quiet_traceback_fn
    out = print if print_fn is None else print_fn

    started = time.monotonic()

    gate = gate_system_cls(verbose=verbose)
    outcome = "fail"
    source = None
    target_ref = None
    push_attempted = False
    sent_sha = None
    pushed = blocked = False
    # Only a well-formed DEST: a bad one (`main`, a typo) is not the ref a
    # retry pushes, and a record without a ref is cleared by any later push.
    lease_dest = (
        force_with_lease[0]
        if force_with_lease is not None and len(force_with_lease) == 2
        and str(force_with_lease[0]).startswith("refs/heads/")
        else None
    )

    def finish(result_val: str, exit_code: int, *, sha=None, detail=None) -> int:
        try:
            record = push_result.build(
                result_val,
                ref=gate.push_target_ref or lease_dest or target_ref,
                remote=remote,
                dest=gate.push_remote_urls,
                sha=sha,
                detail=detail,
                exit_code=exit_code,
            )
        except Exception:
            record = {
                "result": result_val,
                "exit_code": exit_code,
                "ts": push_result.timestamp(),
            }
        emit(exit_code, record)
        push_result.append_session_record(record)
        out(push_result.verdict_line(record), flush=True)
        return exit_code

    def after_error(exit_code: int, detail: str) -> int:
        result_val = push_result.FAILED if push_attempted else push_result.BLOCKED
        return finish(result_val, exit_code, detail=detail)

    def blocked_detail() -> str:
        if gate.push_refusal_detail:
            return gate.push_refusal_detail
        try:
            summary = gate.receipt_summary()
        except Exception:
            summary = None
        if summary and summary.startswith("failed: "):
            return f"checks {summary}"
        return "checks failed"

    def emit(exit_code: int, record: dict) -> None:
        try:
            emit_fn(
                "gate-push",
                outcome,
                exit_code=exit_code,
                duration_s=time.monotonic() - started,
                summary=gate.receipt_summary(),
                argv=receipt_argv(),
                **({"commit_sha": source.oid} if source else {}),
                **gate.receipt_test_fields(),
                push=record,
            )
        except Exception:
            pass

    def push():
        nonlocal sent_sha, push_attempted
        if source:
            argv_cmd, env = locks.enter_context(
                source.push_command(gate.authorized_push_urls, gate.push_by_url)
            )
            out(
                f"{Colors.CYAN}Pushing leased ref: {source.refspec} -> "
                f"{_scrub_credentials(remote)}{Colors.NC}"
            )
            sent_sha = source.oid
            push_attempted = True
            result = subprocess.run(argv_cmd, check=False, env=_push_child_env(env))
        else:
            sent_sha = oid_fn(target_ref)
            push_attempted = True
            result = push_fn(target_ref, remote)
        return result.returncode == 0, result

    with ExitStack() as locks:
        try:
            target_ref = f"refs/tags/{tag}" if tag else ref
            if force_with_lease is not None:
                if os.environ.get("LMER_FORCE_PUSH_EXPLICITLY_APPROVED_BY_USER") != "1":
                    raise LeaseError(
                        "Force push blocked. Obtain explicit operator permission first; "
                        "only then set LMER_FORCE_PUSH_EXPLICITLY_APPROVED_BY_USER=1 "
                        "for this command."
                    )
                if tag is not None or ref is not None:
                    raise LeaseError("A lease cannot be combined with --tag or --ref")
                if len(force_with_lease) != 2:
                    raise LeaseError("A lease requires one destination and one expected OID")
                lease = PushLease(*force_with_lease)
                source = locks.enter_context(lease.pin_source(remote))
                target_ref = source.refspec

            allowed = (
                gate.run_push_gate(ref=target_ref, remote=remote, bypass=bypass)
                if bypass
                else gate.run_push_gate(ref=target_ref, remote=remote)
            )
            if not allowed:
                out(f"\n{Colors.RED}Push blocked. Fix issues first.{Colors.NC}")
                blocked = True
            else:
                outcome = "bypass" if bypass else "pass"
                out(f"\n{Colors.GREEN}You may proceed with push.{Colors.NC}")
                pushed, result = push()
        except (LeaseError, OSError, subprocess.SubprocessError) as exc:
            qprint_fn(
                f"{Colors.RED}❌ Push refused: "
                f"{_scrub_credentials(str(exc))}{Colors.NC}"
            )
            return after_error(1, str(exc))
        except Exception as exc:
            qtrace_fn()
            return after_error(1, f"unexpected error: {type(exc).__name__}")
        except BaseException as exc:
            if isinstance(exc, SystemExit):
                code = exc.code if isinstance(exc.code, int) else 0 if exc.code is None else 1
            else:
                code = 130 if isinstance(exc, KeyboardInterrupt) else 1
            try:
                after_error(code, f"interrupted: {type(exc).__name__}")
            except Exception:
                pass
            raise

        if blocked:
            return finish(push_result.BLOCKED, 1, detail=blocked_detail())
        if pushed:
            outcome_line, result_name, code, detail = (
                f"{Colors.GREEN}✅ Push successful!{Colors.NC}",
                push_result.PUSHED,
                0,
                None,
            )
        else:
            outcome_line, result_name, code, detail = (
                f"{Colors.RED}❌ Push failed{Colors.NC}",
                push_result.FAILED,
                result.returncode,
                f"git push exit {result.returncode}",
            )
        try:
            out(outcome_line)
        except (OSError, ValueError) as exc:
            code = 1
            detail = "; ".join(filter(None, [detail, f"then {type(exc).__name__}"]))
        return finish(result_name, code, sha=sent_sha if pushed else None, detail=detail)


def push_main(
    argv: Optional[Sequence[str]] = None,
    *,
    gate_push_fn: Optional[Callable[..., int]] = None,
    inspect_lease_fn: Optional[Callable[[str, str], int]] = None,
    hold_gate_lock_fn: Optional[Callable[[str], object]] = None,
    parse_args_fn: Optional[Callable[[Optional[Sequence[str]]], argparse.Namespace]] = None,
) -> int:
    """CLI entrypoint for ``gate push``."""
    parse = parse_push_args if parse_args_fn is None else parse_args_fn
    args = parse(argv)
    push_fn = gate_push if gate_push_fn is None else gate_push_fn
    inspect_fn = inspect_lease if inspect_lease_fn is None else inspect_lease_fn
    lock_fn = hold_gate_lock if hold_gate_lock_fn is None else hold_gate_lock_fn

    with lock_fn("gate-push"):
        if args.inspect_lease is not None:
            return inspect_fn(args.remote, args.inspect_lease)
        return push_fn(
            args.verbose,
            tag=args.tag,
            ref=args.ref,
            remote=args.remote,
            force_with_lease=args.force_with_lease,
            bypass=args.bypass,
        )


class Checkpoint:
    """Manage development checkpoints."""

    def __init__(self) -> None:
        self.checkpoint_dir = Path.home() / ".claude" / "checkpoints"
        self.checkpoint_dir.mkdir(parents=True, exist_ok=True)
        self.checkpoint_file = self.checkpoint_dir / "checkpoints.json"

    def load_checkpoints(self) -> list:
        """Load existing checkpoints."""
        if self.checkpoint_file.exists():
            with open(self.checkpoint_file, "r", encoding="utf-8") as f:
                return json.load(f)
        return []

    def save_checkpoints(self, checkpoints: list) -> None:
        """Save checkpoints to file."""
        with open(self.checkpoint_file, "w", encoding="utf-8") as f:
            json.dump(checkpoints, f, indent=2)

    def create(self, name: str, description: Optional[str] = None, run_gate: bool = True) -> bool:
        """Create a new checkpoint."""
        if run_gate:
            print(f"{Colors.CYAN}🔍 Running gate checks...{Colors.NC}\n")
            gate = GateSystem()
            if not gate.run_commit_gate():
                print(f"\n{Colors.RED}❌ Cannot create checkpoint - gate checks failed{Colors.NC}")
                return False

        branch = subprocess.run(
            ["git", "branch", "--show-current"],
            capture_output=True, text=True,
        ).stdout.strip()

        commit = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True, text=True,
        ).stdout.strip()

        checkpoint = {
            "name": name,
            "description": description or "",
            "timestamp": datetime.now().isoformat(),
            "branch": branch,
            "commit": commit,
            "tests_passed": True,
            "gates_passed": run_gate,
        }

        checkpoints = self.load_checkpoints()
        checkpoints.append(checkpoint)
        self.save_checkpoints(checkpoints)

        print(f"{Colors.GREEN}✅ Checkpoint '{name}' created successfully!{Colors.NC}")
        print(f"   Branch: {branch}")
        print(f"   Commit: {commit[:8]}")
        print(f"   Time: {checkpoint['timestamp']}")
        return True

    def list(self) -> None:
        """List all checkpoints."""
        checkpoints = self.load_checkpoints()

        if not checkpoints:
            print(f"{Colors.YELLOW}No checkpoints found{Colors.NC}")
            return

        print(f"{Colors.CYAN}{Colors.BOLD}📍 Development Checkpoints{Colors.NC}\n")
        for cp in checkpoints[-10:]:
            status = "✅" if cp.get("gates_passed", True) else "⚠️"
            print(f"{status} {cp['name']}")
            print(f"   Time: {cp['timestamp']}")
            print(f"   Branch: {cp['branch']}")
            print(f"   Commit: {cp['commit'][:8]}")
            if cp.get("description"):
                print(f"   Description: {cp['description']}")
            print()

    def restore(self, name: str) -> bool:
        """Restore to a checkpoint."""
        checkpoints = self.load_checkpoints()

        checkpoint = None
        for cp in checkpoints:
            if cp["name"] == name:
                checkpoint = cp
                break

        if not checkpoint:
            print(f"{Colors.RED}❌ Checkpoint '{name}' not found{Colors.NC}")
            return False

        print(f"{Colors.CYAN}📍 Restoring to checkpoint '{name}'...{Colors.NC}")
        print(f"   Branch: {checkpoint['branch']}")
        print(f"   Commit: {checkpoint['commit'][:8]}")

        status = subprocess.run(
            ["git", "status", "--porcelain"],
            capture_output=True, text=True,
        ).stdout.strip()

        if status:
            print(f"{Colors.YELLOW}⚠️  You have uncommitted changes. Stash them first.{Colors.NC}")
            return False

        subprocess.run(["git", "checkout", checkpoint["branch"]], check=False)
        subprocess.run(["git", "reset", "--hard", checkpoint["commit"]], check=False)
        print(f"{Colors.GREEN}✅ Restored to checkpoint '{name}'{Colors.NC}")
        return True


def checkpoint_main(
    argv: Optional[Sequence[str]] = None,
    *,
    checkpoint_cls: type[Checkpoint] = Checkpoint,
    prog: Optional[str] = None,
) -> int:
    """CLI entrypoint for ``gate checkpoint``."""
    parser = argparse.ArgumentParser(prog=prog, description="Development checkpoint system")
    subparsers = parser.add_subparsers(dest="command", help="Commands")

    create_parser = subparsers.add_parser("create", help="Create a checkpoint")
    create_parser.add_argument("name", help="Checkpoint name")
    create_parser.add_argument("-d", "--description", help="Description")
    create_parser.add_argument("--no-gate", action="store_true", help="Skip gate checks")

    subparsers.add_parser("list", help="List checkpoints")

    restore_parser = subparsers.add_parser("restore", help="Restore to checkpoint")
    restore_parser.add_argument("name", help="Checkpoint name")

    args = parser.parse_args(None if argv is None else list(argv))

    if not args.command:
        parser.print_help()
        return 1

    cp = checkpoint_cls()

    if args.command == "create":
        success = cp.create(args.name, args.description, not args.no_gate)
        return 0 if success else 1
    if args.command == "list":
        cp.list()
        return 0
    if args.command == "restore":
        success = cp.restore(args.name)
        return 0 if success else 1
    return 1
