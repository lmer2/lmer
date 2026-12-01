"""Render lmer's Claude slash-command files as harness prompt templates or skills.

Claude Code slash commands live in ``agent-files/claude/commands/*.md``
(YAML frontmatter + a markdown body where a leading-``!`` line executes a
shell command and injects its output). Supported harnesses expose these
differently:

* pi: ``~/.pi/agent/prompts/*.md`` → ``/name`` (prompt templates)
* agy: ``~/.gemini/config/skills/<name>/SKILL.md`` → ``/name`` (global skills)

Codex used to discover ``~/.codex/prompts/*.md`` as ``/prompts:name`` but
current releases have removed that mechanism in favor of skills. Its runner
therefore does not call this renderer; lmer uses plain-text instructions for
its start and follow-up control-plane messages instead.

Pi reads the same frontmatter fields lmer's command files already carry
(``description``, ``argument-hint``) and the same ``$1``/``$ARGUMENTS``
placeholders, so conversion for pi is mechanical:

* frontmatter: keep ``description`` and ``argument-hint``; drop everything
  claude-specific (``allowed-tools`` — these harnesses have no claude
  permission model to feed);
* body: rewrite each leading-``!`` execution line into an instruction to
  run that command and follow its output — the template expands to plain
  prompt text, and the harness then runs the command as an ordinary tool call;
* a body that never references its arguments gets a trailing
  ``$ARGUMENTS`` line, preserving Claude Code's append-the-arguments
  behavior (``/start phasic`` must not silently drop ``phasic``; with no
  arguments it expands to nothing). Pi also accepts ``$@`` as a synonym, but
  the renderer emits the clearer ``$ARGUMENTS`` spelling.

For ``agy`` (``--format agy-skills``), each command is emitted as
``<target-dir>/<name>/SKILL.md`` with JSON-quoted ``name`` and ``description``
scalars so colons/parentheses in command descriptions always parse under
Antigravity's YAML loader, without ``allowed-tools``/``argument-hint`` or a
trailing literal ``$ARGUMENTS``.

Sources layer like ``claude_link_agent_files``: the global tree renders
first, then the work repo over it, so a work-repo command of the same name
wins.

Invoked as ``python3 -m lmer_cli.container.prompt_templates [--format FORMAT]
<target-dir> <source-dir> [<source-dir> ...]`` from
``harness_render_prompt_templates`` / ``harness_render_agy_skills``
(libexec/harness-common.sh). Fail-soft throughout: an unreadable command
file warns and is skipped — provisioning must never kill the session.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

# Frontmatter keys shared by claude commands and pi prompt templates.
KEPT_FRONTMATTER_KEYS = ("description", "argument-hint")

# Argument placeholders pi expands; a body containing none of these
# gets the trailing $ARGUMENTS appended. $@ stays in the detection set (pi
# accepts it as a synonym, so a pi-authored work-repo command may use it)
# but is never emitted.
_ARG_PLACEHOLDER = re.compile(r"\$(ARGUMENTS\b|@|[1-9])")


def _split_frontmatter(text: str) -> tuple[str, str]:
    """Split ``text`` into (frontmatter, body); frontmatter is "" if absent."""
    if not text.startswith("---\n"):
        return "", text
    end = text.find("\n---\n", 4)
    if end == -1:
        return "", text
    return text[4:end], text[end + len("\n---\n"):]


def _kept_frontmatter_lines(frontmatter: str) -> list[str]:
    """Return the frontmatter lines whose key survives the conversion.

    The command files use single-line ``key: value`` entries only (the
    long ``allowed-tools`` value is one line), so line-wise filtering is
    sufficient — no YAML parser needed.
    """
    kept = []
    for line in frontmatter.splitlines():
        key = line.split(":", 1)[0].strip().lower()
        if key in KEPT_FRONTMATTER_KEYS and ":" in line:
            kept.append(line)
    return kept


def _extract_frontmatter_value(frontmatter: str, key: str) -> str:
    """Return the unquoted scalar value for ``key`` from simple frontmatter."""
    target = key.lower()
    for line in frontmatter.splitlines():
        if ":" not in line:
            continue
        k, _, raw = line.partition(":")
        if k.strip().lower() != target:
            continue
        val = raw.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        return val
    return ""


def _convert_body_lines(body: str) -> str:
    """Rewrite Claude Code ``!command`` execution lines into plain instructions."""
    lines = []
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("!") and len(stripped) > 1:
            cmd = stripped[1:].strip()
            lines.append(f"Run `{cmd}` now and follow the instructions in its output.")
        else:
            lines.append(line)
    return "\n".join(lines).strip("\n")


def _convert_body(body: str) -> str:
    """Rewrite execution lines and preserve trailing argument forwarding."""
    converted = _convert_body_lines(body)
    if not _ARG_PLACEHOLDER.search(converted):
        converted += "\n\n$ARGUMENTS"
    return converted + "\n"


def convert_command_text(text: str) -> str:
    """Convert one claude command file's text into a prompt template."""
    frontmatter, body = _split_frontmatter(text)
    kept = _kept_frontmatter_lines(frontmatter)
    out = ""
    if kept:
        out = "---\n" + "\n".join(kept) + "\n---\n\n"
    return out + _convert_body(body)


def convert_command_to_agy_skill(name: str, text: str) -> str:
    """Convert one claude command file's text into an Antigravity ``SKILL.md``."""
    frontmatter, body = _split_frontmatter(text)
    description = _extract_frontmatter_value(frontmatter, "description")
    if not description:
        description = f"Run lmer /{name} command"
    body_text = _convert_body_lines(body)
    return (
        f"---\nname: {json.dumps(name)}\n"
        f"description: {json.dumps(description)}\n---\n\n"
        + body_text
        + "\n"
    )


def render_prompt_templates(target_dir: Path, source_dirs: list[Path]) -> int:
    """Render every command in ``source_dirs`` into ``target_dir``.

    Later sources overwrite earlier ones on name collision (pass the
    global tree first, the work repo last). Returns the number of
    templates written; discovery is non-recursive to match how both
    harnesses load the directory.
    """
    written: set[str] = set()
    target_dir.mkdir(parents=True, exist_ok=True)
    for source in source_dirs:
        if not source.is_dir():
            continue
        for command_file in sorted(source.glob("*.md")):
            try:
                template = convert_command_text(command_file.read_text())
                (target_dir / command_file.name).write_text(template)
                written.add(command_file.name)
            except OSError as exc:
                print(
                    f"⚠️  Skipping prompt template {command_file}: {exc}",
                    file=sys.stderr,
                )
    return len(written)


def render_agy_skills(target_dir: Path, source_dirs: list[Path]) -> int:
    """Render every command in ``source_dirs`` as ``<target_dir>/<name>/SKILL.md``.

    Later sources overwrite earlier ones on name collision (pass the
    global tree first, the work repo last). Returns the number of unique
    skills written; discovery is non-recursive to match how claude commands live.
    """
    written: set[str] = set()
    target_dir.mkdir(parents=True, exist_ok=True)
    for source in source_dirs:
        if not source.is_dir():
            continue
        for command_file in sorted(source.glob("*.md")):
            skill_name = command_file.stem.lower()
            if not skill_name:
                continue
            try:
                skill_md = convert_command_to_agy_skill(
                    skill_name, command_file.read_text()
                )
                skill_dir = target_dir / skill_name
                skill_dir.mkdir(parents=True, exist_ok=True)
                (skill_dir / "SKILL.md").write_text(skill_md)
                written.add(skill_name)
            except OSError as exc:
                print(
                    f"⚠️  Skipping agy skill {command_file}: {exc}",
                    file=sys.stderr,
                )
    return len(written)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Render claude command files as harness prompt templates or agy skills"
    )
    parser.add_argument(
        "--format",
        choices=("pi", "agy-skills"),
        default="pi",
        help="Target harness template format (default: pi)",
    )
    parser.add_argument("target_dir", type=Path)
    parser.add_argument("source_dirs", type=Path, nargs="+")
    ns = parser.parse_args(argv)
    if ns.format == "agy-skills":
        count = render_agy_skills(ns.target_dir, ns.source_dirs)
        if count:
            print(f"✅ Rendered {count} agy slash-command skill(s) into {ns.target_dir}")
    else:
        count = render_prompt_templates(ns.target_dir, ns.source_dirs)
        if count:
            print(f"✅ Rendered {count} slash-command prompt template(s) into {ns.target_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
