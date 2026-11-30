"""Thin lazy dispatcher for the unified ``lmer`` CLI.

This module uses the Python standard library only so CLI invocation and help
rendering stay fast and isolated from heavy runtime subpackages until a
concrete subcommand is selected.
"""

from __future__ import annotations

import importlib
import sys
from typing import Callable, Optional, Sequence

# Route tuples: (module_path, attr_name, accepts_argv)
RouteTarget = tuple[str, str, bool]

_SINGLE_ROUTES: dict[str, RouteTarget] = {
    "build": ("lmer_cli.cli", "main", True),
    "follow": ("lmer_cli.container_follow", "main", True),
    "platform": ("lmer_platform.daemon", "main", True),
    "ctl": ("lmer_platform.ctl", "main", True),
    "doctor": ("lmer_cli.commands.doctor", "main", True),
    "reset": ("lmer_cli.commands.reset", "main", True),
    "work": ("work_repo.cli", "main", False),
    "schema": ("lmer_schema.cli", "main", True),
    "signal": ("ask_channel.signal_cli", "main", True),
    "ask": ("ask_channel.cli", "main", True),
}

_GROUP_ROUTES: dict[str, dict[str, RouteTarget]] = {
    "gate": {
        "check": ("lmer_cli.gate_cli", "check_main", True),
        "commit": ("lmer_cli.gate_cli", "commit_main", True),
        "push": ("lmer_cli.gate_cli", "push_main", True),
        "checkpoint": ("lmer_cli.gate_cli", "checkpoint_main", True),
        "release-guard": ("lmer_cli.release_guard", "main", True),
    },
    "gitlab": {
        "review": ("gitlab_reviewer.cli", "main", False),
        "pipeline": ("lmer_cli.gitlab_pipeline", "main", True),
    },
    "github": {
        "review": ("github_reviewer.cli", "main", False),
    },
    "session": {
        "end": ("lmer_cli.session_end", "main", True),
        "spawn": ("lmer_cli.container.spawn_harness", "main", True),
    },
    "target": {
        "exec": ("lmer_cli.commands.target", "exec_main", True),
        "logs": ("lmer_cli.commands.target", "logs_main", True),
        "switch": ("lmer_cli.container.target_switch", "main", True),
    },
    "chrome": {
        "launch": ("lmer_cli.commands.chrome", "launch_main", True),
    },
    "matrix": {
        "bridge": ("matrix_bridge.cli", "main", True),
        "listener": ("matrix_chat.listener", "main", True),
        "connector": ("matrix_chat.connector", "main", True),
    },
    "internal": {
        "supervisor": ("lmer_cli.supervisor", "main", True),
        "pipe": ("lmer_cli.pipe", "main", True),
        "statusline": ("lmer_cli.commands.statusline", "main", True),
        "git-askpass": ("lmer_cli.commands.askpass", "main", True),
    },
}

_GROUP_DESCRIPTIONS: dict[str, tuple[str, dict[str, str]]] = {
    "gate": (
        "Run quality checks, commits, pushes, checkpoints, and release guards.",
        {
            "check": "Run commit/pre-commit/secret/doc checks without committing",
            "commit": "Run gate checks and commit staged changes",
            "push": "Run push authorization & tests and push cleanly",
            "checkpoint": "Run commit/checkpoint workflow helper",
            "release-guard": "Guard release tags and release commits",
        },
    ),
    "gitlab": (
        "Inspect GitLab merge requests, issues, and CI pipelines.",
        {
            "review": "Manage GitLab merge requests, issues, notes, and labels",
            "pipeline": "Wait on and inspect GitLab CI pipelines",
        },
    ),
    "github": (
        "Inspect GitHub pull requests, issues, and workflows.",
        {
            "review": "Manage GitHub pull requests and issues",
        },
    ),
    "session": (
        "Manage running or child agent sessions.",
        {
            "end": "Signal end-of-session bookkeeping",
            "spawn": "Spawn a harness child session",
        },
    ),
    "target": (
        "Inspect and manage target service containers.",
        {
            "exec": "Execute a command in a target container",
            "logs": "Tail logs from a target container",
            "switch": "Switch active target container/branch",
        },
    ),
    "chrome": (
        "Manage agent browser sessions.",
        {
            "launch": "Launch or attach Chrome agent browser session",
        },
    ),
    "matrix": (
        "Run Matrix bridge, listener, or connector services.",
        {
            "bridge": "Run the Matrix bridge CLI",
            "listener": "Run the Matrix event listener",
            "connector": "Run the Matrix platform connector",
        },
    ),
    "internal": (
        "Internal container/plumbing subcommands.",
        {
            "supervisor": "Container session supervisor",
            "pipe": "Internal supervisor/stdin pipe",
            "statusline": "Claude Code statusline reporter",
            "git-askpass": "GIT_ASKPASS credential helper",
        },
    ),
}

_TOP_LEVEL_HELP = """\
usage: lmer <command> [args...]
       lmer run <task> [target...]

Unified lmer CLI.

Core:
  run <task> [target...]   Launch an interactive or task agent session
  build                    Build container images
  follow                   Follow a running container session
  platform                 Run the local orchestration platform daemon
  ctl                      Control the running platform daemon & workspaces
  doctor                   Inspect host/container environment & sources
  reset                    Reset local lmer runtime state

Gate:
  gate check               Run quality checks without committing
  gate commit              Run gate checks and commit changes
  gate push                Verify allow-list & tests and push changes
  gate checkpoint          Run checkpoint commit workflow
  gate release-guard       Verify release-gate preconditions

Work & Schema:
  work                     Manage the shared /work repository
  schema                   Validate and inspect work-repo schemas

Forge:
  gitlab review            Manage GitLab MRs, issues, and notes
  gitlab pipeline          Monitor GitLab CI pipelines
  github review            Manage GitHub PRs and issues

Session:
  signal                   Emit typed session completion signals
  ask                      Send an interactive human-in-the-loop question
  session end              Record clean session termination
  session spawn            Spawn a child harness session
  target exec|logs|switch  Run commands, view logs, or switch target service
  chrome launch            Launch the Chrome agent browser session

Chat:
  slack [listener|connector]   Send messages or run Slack services
  matrix bridge|listener|connector   Manage or run Matrix services

Compatibility:
  lmer <task> [target...]  Shorthand alias for `lmer run <task> [target...]`

Run `lmer <group> --help` or `lmer <command> --help` for details.
"""


def _format_group_help(group: str) -> str:
    summary, verbs = _GROUP_DESCRIPTIONS[group]
    lines = [
        f"usage: lmer {group} <subcommand> [args...]",
        "",
        summary,
        "",
        "Subcommands:",
    ]
    width = max((len(v) for v in verbs), default=12) + 2
    for verb, desc in verbs.items():
        lines.append(f"  {verb:<{width}} {desc}")
    return "\n".join(lines) + "\n"


def _load_target(module_name: str, attr_name: str) -> Callable[..., object]:
    module = importlib.import_module(module_name)
    return getattr(module, attr_name)


def _invoke_target(target: RouteTarget, prog: str, rest: list[str]) -> int:
    module_name, attr_name, accepts_argv = target
    fn = _load_target(module_name, attr_name)
    if accepts_argv:
        result = fn(rest)
    else:
        old_argv = sys.argv
        try:
            sys.argv = [prog, *rest]
            result = fn()
        finally:
            sys.argv = old_argv
    if result is None:
        return 0
    return int(result)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Dispatch unified ``lmer`` CLI commands lazily."""
    args = list(sys.argv[1:] if argv is None else argv)

    if args and args[0] in ("-h", "--help"):
        sys.stdout.write(_TOP_LEVEL_HELP)
        return 0

    if not args:
        return _invoke_target(("lmer_cli.cli", "main", True), "lmer", args)

    head, rest = args[0], args[1:]

    if head == "run":
        return _invoke_target(("lmer_cli.cli", "main", True), "lmer run", rest)

    if head == "build":
        return _invoke_target(("lmer_cli.cli", "main", True), "lmer", ["build", *rest])

    if head == "slack":
        if rest and rest[0] == "listener":
            return _invoke_target(
                ("slack_chat.listener", "main", True),
                "lmer slack listener",
                rest[1:],
            )
        if rest and rest[0] == "connector":
            return _invoke_target(
                ("slack_chat.connector", "main", True),
                "lmer slack connector",
                rest[1:],
            )
        return _invoke_target(("slack_chat.cli", "main", True), "lmer slack", rest)

    if head in _SINGLE_ROUTES:
        return _invoke_target(_SINGLE_ROUTES[head], f"lmer {head}", rest)

    if head in _GROUP_ROUTES:
        verbs = _GROUP_ROUTES[head]
        if not rest or rest[0] in ("-h", "--help"):
            sys.stdout.write(_format_group_help(head))
            return 0
        verb, tail = rest[0], rest[1:]
        if verb not in verbs:
            sys.stderr.write(f"error: unknown '{head}' subcommand '{verb}'\n\n")
            sys.stderr.write(_format_group_help(head))
            return 2
        return _invoke_target(verbs[verb], f"lmer {head} {verb}", tail)

    return _invoke_target(("lmer_cli.cli", "main", True), "lmer", args)


if __name__ == "__main__":
    raise SystemExit(main())
