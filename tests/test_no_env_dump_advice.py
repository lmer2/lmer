"""Tripwire on fenced examples that start with an env-dump command (#766).

AGENTS.md once gave a bare `env` as its "Good" example. This fails when a line
inside a fenced code block of a shipped instruction file starts with one of
the dump forms: `env` with only options after it, `printenv`, bare `set`,
`export` bare or `-p`, `declare`/`typeset` bare or with only `-p`/`-x`.
"Starts with" is per `;`/`&&`/`||` segment (quoting is ignored), before the
first `|` or `>`, after a leading `$ ` prompt, `sudo` or `command`, with `env`
matched by basename.

Not seen: running prose, files with no fences (such as
taskdef/provider-tooling.jinja2), `(env)`, `$(env)`, later pipeline stages,
`env -u NAME`. It checks our text, not agent behaviour.
"""
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENTS_MD = REPO_ROOT / "AGENTS.md"

SCANNED_FILES = (REPO_ROOT / "AGENTS.md", REPO_ROOT / "README.md")
SCANNED_DIRS = (
    REPO_ROOT / "agent-files",
    REPO_ROOT / "docs",
    REPO_ROOT / "examples",
    REPO_ROOT / "hooks",
    REPO_ROOT / "lmer-docs",
    REPO_ROOT / "prompts",
    REPO_ROOT / "rules",
    REPO_ROOT / "taskdef",
)
TEXT_SUFFIXES = (".md", ".rst", ".txt", ".jinja2")

FENCE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
WRAPPERS = ("sudo", "command")
DECLARE_DUMP_FLAGS = re.compile(r"-[px]+")


def dumps_environment(line: str) -> bool:
    """Whether a fenced shell line starts with one of the dump forms above."""
    text = line.strip()
    if text.startswith("$ "):
        text = text[2:]
    text = re.sub(r"(^|\s)#.*$", "", text)
    for command in re.split(r";|&&|\|\|", text):
        tokens = re.split(r"[|>]", command, maxsplit=1)[0].split()
        while tokens and tokens[0] in WRAPPERS:
            if tokens.pop(0) == "sudo":
                while tokens and tokens[0].startswith("-"):
                    tokens.pop(0)
        if not tokens:
            continue
        head, args = tokens[0].rsplit("/", 1)[-1], tokens[1:]
        if head == "env" and all(a.startswith("-") for a in args):
            return True
        if head == "printenv":
            return True
        if head == "set" and not args:
            return True
        if head == "export" and all(a == "-p" for a in args):
            return True
        if head in ("declare", "typeset") and all(
            DECLARE_DUMP_FLAGS.fullmatch(a) for a in args
        ):
            return True
    return False


def dump_lines(text: str) -> list[tuple[int, str]]:
    """(line number, line) for each dump-form line inside a fenced block.

    A fence closes only on a bare run of its own character at least as long as
    the opener, so a ``` line inside a ```` block is content.
    """
    hits = []
    opener = None
    for number, line in enumerate(text.splitlines(), start=1):
        fence = FENCE.match(line)
        if fence and opener is None:
            opener = fence.group(1)
            continue
        if (
            fence
            and fence.group(1)[0] == opener[0]
            and len(fence.group(1)) >= len(opener)
            and not fence.group(2).strip()
        ):
            opener = None
            continue
        if opener and dumps_environment(line):
            hits.append((number, line.strip()))
    return hits


def shipped_instruction_files() -> list[Path]:
    files = [path for path in SCANNED_FILES if path.is_file()]
    for root in SCANNED_DIRS:
        files.extend(
            path
            for path in sorted(root.rglob("*"))
            if path.is_file() and path.name.endswith(TEXT_SUFFIXES)
        )
    return files


@pytest.mark.parametrize(
    "line",
    [
        "env",
        "$ env",
        "env | grep -i '_TOKEN' | sed 's/=.*/=***/'",
        "env -0",
        "printenv",
        "printenv GITLAB_TOKEN",
        "set",
        "export -p",
        "export",
        "declare -p",
        "declare -px",
        "typeset -x",
        "cd /workspace && env",
        "echo start; printenv | sort",
        "env  # look around",
        "sudo env",
        "sudo -E env | sort",
        "command env",
        "/usr/bin/env",
        "env > /tmp/env.txt",
    ],
)
def test_classifier_flags_dumps(line):
    assert dumps_environment(line)


@pytest.mark.parametrize(
    "line",
    [
        "compgen -e",
        "compgen -e GITLAB_TOKEN",
        "compgen -e | grep -E 'GITLAB_TOKEN|GH_TOKEN'",
        'test -n "${GITLAB_TOKEN:+set}"',
        "command -v env",
        "/usr/bin/env python3 probe.py",
        "env FOO=1 pytest tests/",
        "env -u PYTHONPATH python3 -I probe.py",
        "set -euo pipefail",
        "export LMER_DEBUG=1",
        "declare -A seen",
        "#!/usr/bin/env bash",
        "# never run env here",
        "curl -H \"PRIVATE-TOKEN: $GITLAB_TOKEN\" https://git.example.com/api/v4/user",
    ],
)
def test_classifier_passes_safe_lines(line):
    assert not dumps_environment(line)


def test_old_agents_md_example_trips_the_scan():
    old_section = (
        "### Environment Information\n"
        "Use `env` (already permitted) to inspect environment variables.\n"
        "\n"
        "**Good** (runs without prompting):\n"
        "```bash\n"
        "env\n"
        "```\n"
    )
    assert dump_lines(old_section) == [(6, "env")]


def test_a_shorter_fence_inside_a_longer_one_is_content():
    text = "````markdown\n```bash\n```\nenv\n````\n"
    assert dump_lines(text) == [(4, "env")]


def test_prose_outside_fences_is_not_scanned():
    assert dump_lines("Never run `env` or `printenv`.\n") == []


def test_scan_reaches_the_fenced_examples_that_carried_the_advice():
    files = set(shipped_instruction_files())
    for relative in ("AGENTS.md", "docs/AUTHENTICATION.md"):
        assert REPO_ROOT / relative in files, relative


def test_no_fenced_example_starts_with_an_env_dump_command():
    offenders = [
        f"{path.relative_to(REPO_ROOT)}:{number}: {line}"
        for path in shipped_instruction_files()
        for number, line in dump_lines(path.read_text(encoding="utf-8"))
    ]
    assert not offenders, (
        "A fenced example in a shipped instruction starts with an env-dump "
        "command (env, printenv, set, export -p, declare -p). List names with "
        "`compgen -e` instead; see AGENTS.md, "
        "'Environment variables: names, never values':\n" + "\n".join(offenders)
    )


def test_agents_md_states_the_rule_and_the_names_only_command():
    text = AGENTS_MD.read_text(encoding="utf-8")
    heading = "### Environment variables: names, never values"
    assert heading in text
    section = text.split(heading, 1)[1].split("\n### ", 1)[0]
    assert "NEVER print the environment" in section
    assert "compgen -e" in section
    assert 'test -n "${GITLAB_TOKEN:+set}"' in section
    assert "set -x" in section
