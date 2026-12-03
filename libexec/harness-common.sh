#!/bin/bash
# Shared setup helpers for harness runner scripts (codex-runner.sh,
# pi-runner.sh, ...). Source this file, then call
# harness_init early; the other helpers are opt-in per runner.
#
# claude-runner.sh predates this file and keeps its own (behavior-identical)
# inline copies of these steps — its byte-for-byte stability is the
# backward-compatibility contract for existing installs. New runners must use
# these helpers instead of copying them again. See docs/HARNESSES.md.

# ── Source-time constants ──
# Everything evaluated when this file is sourced lives here, above all
# function definitions, so no source-time code can ever read one unset.

# Marker distinguishing lmer-managed global context files (regenerated each
# session by harness_render_global_context) from user-authored ones, which
# are left untouched.
HARNESS_MANAGED_MARKER="<!-- lmer-managed context: regenerated each session -->"

# ── Work agent-files tree ──
# Root of the work repo's agent-files tree for one harness leaf, consulted
# by harness_provision_config and harness_render_prompt_templates ("" when
# the work repo carries none). The tree has two names (lmer schema, D18):
# schema-form `_agents/` (holding `claude/`, `mirrors/`, `memory/`) and the
# legacy bare `agent-files/`, read in place until the tree migrates. That
# migration is NOT one move — spec §9 step 3 is three independent ones, so
# `_agents/` can exist (holding only `memory/`) while `agent-files/claude/`
# is still the live tree. Resolution is therefore PER LEAF: the root that
# actually holds the requested leaf (`claude`, `codex`, `pi`, ...) wins,
# `_agents/<leaf>` before `agent-files/<leaf>`; when both hold it the schema
# form is read and a one-line notice on stderr names the ignored legacy copy
# (stdout is the return channel), so a session never loses its skills
# silently. Precedence: LMER_WORK_AGENT_FILES_ROOT (non-standard layouts and
# tests — mirrors LMER_SETTINGS_FILE in claude-runner.sh; taken as-is, "" when
# it does not exist, no leaf check) > `_agents/` holding <leaf> >
# `agent-files/` holding <leaf> > "". The work dir defaults to
# $LMER_WORK_REPO_PATH, the in-container clone location (/work).
#
# claude-runner.sh carries a verbatim copy (it does not source this file —
# see the header); tests/test_work_agent_files_second_name.py guards the two
# against drift.
#   harness_work_agent_files_root <leaf> [work-dir]
harness_work_agent_files_root() {
    local leaf="${1:?harness_work_agent_files_root: leaf required}"
    local work="${2:-${LMER_WORK_REPO_PATH:-/work}}"
    if [ -n "${LMER_WORK_AGENT_FILES_ROOT:-}" ]; then
        [ -d "$LMER_WORK_AGENT_FILES_ROOT" ] && echo "$LMER_WORK_AGENT_FILES_ROOT"
        return 0
    fi
    if [ -e "$work/_agents/$leaf" ]; then
        if [ -e "$work/agent-files/$leaf" ]; then
            echo "⚠️  Work agent-files: reading $work/_agents/$leaf; the legacy $work/agent-files/$leaf also exists and is ignored (migration leftover: merge it into _agents/$leaf and remove it)" >&2
        fi
        echo "$work/_agents"
    elif [ -e "$work/agent-files/$leaf" ]; then
        echo "$work/agent-files"
    fi
    return 0
}

# ── Session id ──
# Mint a stable per-session id for run-state owner claims and event
# attribution (`work session-start` / `work session-end`). A host-injected
# LMER_SESSION_ID is preserved.
harness_session_id() {
    export LMER_SESSION_ID="${LMER_SESSION_ID:-$(date -u +%Y%m%d-%H%M%S)-$$-$RANDOM}"
}

# ── Self-development mode ──
# When /workspace IS the lmer repository, export LMER_SELF_DEV=1 and make the
# dev checkout win for every import: point the venv's editable install at
# /workspace/src first (with /Agents/global/src as fallback) AND prepend
# /workspace/src to PYTHONPATH, which otherwise beats the .pth outright (#198).
# Both halves are needed — see the fuller comment in claude-runner.sh. Then
# state the resolved path so the session can be checked rather than trusted.
# Mirrors claude-runner.sh.
harness_detect_self_dev() {
    LMER_SELF_DEV=0
    if [ -f "/workspace/pyproject.toml" ]; then
        if "${LMER_PYTHON:-python3}" -c "
import tomllib
with open('/workspace/pyproject.toml', 'rb') as f:
    data = tomllib.load(f)
exit(0 if data.get('project', {}).get('name') in ('lmer', 'lmer-cli') else 1)
" 2>/dev/null; then
            LMER_SELF_DEV=1
            export LMER_SELF_DEV
            echo "🔧 Self-development mode: /workspace is the lmer repository"
            for pth in /Agents/global/.venv/lib/python*/site-packages/__editable__.lmer*.pth; do
                [ -f "$pth" ] && printf '/workspace/src\n/Agents/global/src\n' > "$pth"
            done
            PYTHONPATH="/workspace/src${PYTHONPATH:+:$PYTHONPATH}"
            export PYTHONPATH
            local resolved
            resolved="$("${LMER_PYTHON:-python3}" -c 'import lmer_cli; print(lmer_cli.__file__)' 2>/dev/null)"
            if [ -z "$resolved" ]; then
                echo "⚠️  lmer_cli is not importable — cannot confirm which tree this session tests"
            elif [ "${resolved#/workspace/}" = "$resolved" ]; then
                echo "⚠️  lmer_cli resolves to $resolved — NOT the /workspace checkout"
                echo "   Tests and tooling here would exercise the operational runtime (#198)"
            else
                echo "✅ lmer_cli resolves to $resolved"
            fi
        fi
    fi
}

# ── Global lmer tree discovery ──
# Sets HARNESS_GLOBAL_DIR to the best available global lmer installation
# (user-level ~/.lmer wins over the mounted/baked /Agents/global). Empty when
# neither exists (bare test environments).
harness_find_global_dir() {
    HARNESS_GLOBAL_DIR=""
    local lmer_home="${LMER_GLOBAL_DIR:-/home/developer/.lmer}"
    if [ -d "$lmer_home" ]; then
        HARNESS_GLOBAL_DIR="$lmer_home"
    elif [ -d "/Agents/global" ]; then
        HARNESS_GLOBAL_DIR="/Agents/global"
    fi
}

# One-call convenience: session id + self-dev detection + global dir.
harness_init() {
    harness_session_id
    harness_detect_self_dev
    harness_find_global_dir
}

# ── Repo resource discovery ──
# Echo the first existing candidate for a repo-relative resource (a prompts/
# fragment, a libexec/ helper, ...), searched in: this file's tree, the
# /workspace checkout, the user-level lmer home, the baked /Agents/global.
# Prints nothing and returns 1 when none exists.
#   harness_find_resource <repo-relative-path>
harness_find_resource() {
    local rel="$1" lmer_home="${LMER_GLOBAL_DIR:-/home/developer/.lmer}" candidate
    for candidate in \
        "$(dirname "${BASH_SOURCE[0]}")/../$rel" \
        "/workspace/$rel" \
        "$lmer_home/$rel" \
        "/Agents/global/$rel"; do
        if [ -f "$candidate" ]; then
            echo "$candidate"
            return 0
        fi
    done
    return 1
}

# ── Global context file (user AGENTS.md additions + human identity) ──
# All core-tier harnesses read the *workspace* AGENTS.md natively, so unlike
# claude (which needs --append-system-prompt-file) only two lmer extras need
# delivering: the optional user-level ~/.lmer/AGENTS.md additions and the
# rendered human-identity fragment (LMER_HUMAN_IDENTITY). This helper writes
# them to the harness's *global* context file location (e.g. ~/.codex/AGENTS.md),
# which every supported harness also loads automatically.
#
# The file is marked lmer-managed (HARNESS_MANAGED_MARKER, defined with the
# source-time constants at the top of this file) and regenerated each
# session; a file at the target path without the marker is user-authored and
# is left untouched.
harness_render_global_context() {
    local target="$1"
    [ -n "$target" ] || return 0

    if [ -f "$target" ] && ! grep -qF "$HARNESS_MANAGED_MARKER" "$target"; then
        echo "ℹ️  Keeping existing $target (not lmer-managed)"
        return 0
    fi

    local lmer_home="${LMER_GLOBAL_DIR:-/home/developer/.lmer}"
    local tmp
    tmp=$(mktemp /tmp/harness-context.XXXXXX.md)
    printf '%s\n' "$HARNESS_MANAGED_MARKER" > "$tmp"
    local have_content=0

    if [ -f "$lmer_home/AGENTS.md" ]; then
        cat "$lmer_home/AGENTS.md" >> "$tmp"
        printf '\n' >> "$tmp"
        have_content=1
        echo "✅ User AGENTS.md (~/.lmer/AGENTS.md) added to global context"
    fi

    if [ -n "$(printf '%s' "$LMER_HUMAN_IDENTITY" | tr -d '[:space:]')" ]; then
        local template renderer
        template="$(harness_find_resource "prompts/human-identity.md.jinja2")"
        renderer="$(harness_find_resource "libexec/render-prompt-fragment.py")"
        if [ -n "$template" ] && [ -n "$renderer" ]; then
            if "${LMER_PYTHON:-python3}" "$renderer" "$template" >> "$tmp"; then
                have_content=1
                echo "✅ Human identity added to global context"
            else
                echo "⚠️  Failed to render human identity template at $template"
            fi
        else
            echo "⚠️  LMER_HUMAN_IDENTITY set but identity template/renderer not found"
        fi
    fi

    # Orchestrated sessions get the ask-channel contract (issue #141). Gated on
    # LMER_ASK_DIR, which the orchestrator sets only when it has actually mounted
    # the channel — so a session that can't reach an operator is never told to
    # try. A prompt fragment rather than a taskdef block because the orchestrator
    # spawns existing taskdefs (develop, review, followup) that know nothing
    # about it, and this reaches all of them without forking any.
    if [ -n "$(printf '%s' "$LMER_ASK_DIR" | tr -d '[:space:]')" ]; then
        local ask_template ask_renderer
        ask_template="$(harness_find_resource "prompts/orchestrator-ask.md.jinja2")"
        ask_renderer="$(harness_find_resource "libexec/render-prompt-fragment.py")"
        if [ -n "$ask_template" ] && [ -n "$ask_renderer" ]; then
            printf '\n' >> "$tmp"
            if "${LMER_PYTHON:-python3}" "$ask_renderer" "$ask_template" >> "$tmp"; then
                have_content=1
                echo "✅ Operator ask channel added to global context"
            else
                echo "⚠️  Failed to render ask-channel template at $ask_template"
            fi
        else
            echo "⚠️  LMER_ASK_DIR set but ask-channel template/renderer not found"
        fi
    fi

    # The chat upload store (issue 246). Gated on LMER_UPLOADS_DIR, which the
    # orchestrator sets only when it actually mounted the store — so a session
    # that cannot be handed a file is never told to look for one. A prompt
    # fragment for the ask channel's reason: the orchestrator spawns existing
    # taskdefs that know nothing about it, and this reaches all of them.
    if [ -n "$(printf '%s' "$LMER_UPLOADS_DIR" | tr -d '[:space:]')" ]; then
        local uploads_template uploads_renderer
        uploads_template="$(harness_find_resource "prompts/orchestrator-uploads.md.jinja2")"
        uploads_renderer="$(harness_find_resource "libexec/render-prompt-fragment.py")"
        if [ -n "$uploads_template" ] && [ -n "$uploads_renderer" ]; then
            printf '\n' >> "$tmp"
            if "${LMER_PYTHON:-python3}" "$uploads_renderer" "$uploads_template" >> "$tmp"; then
                have_content=1
                echo "✅ Operator upload store added to global context"
            else
                echo "⚠️  Failed to render upload-store template at $uploads_template"
            fi
        else
            echo "⚠️  LMER_UPLOADS_DIR set but upload-store template/renderer not found"
        fi
    fi

    # Agent memory usage instructions — the memory store is harness-neutral,
    # but the non-claude harnesses have no built-in memory feature, so the
    # read/write/persist contract is delivered as context. Only rendered when
    # memory persistence is enabled: otherwise restore never ran and
    # `work memory persist` is a no-op, so the instructions would mislead.
    case "${LMER_PERSIST_AGENT_MEMORY,,}" in
        1|true|yes)
            local memory_fragment
            memory_fragment="$(harness_find_resource "prompts/agent-memory.md")"
            if [ -n "$memory_fragment" ]; then
                printf '\n' >> "$tmp"
                cat "$memory_fragment" >> "$tmp"
                have_content=1
                echo "✅ Agent memory instructions added to global context"
            else
                echo "⚠️  LMER_PERSIST_AGENT_MEMORY set but agent-memory fragment not found"
            fi
            ;;
    esac

    # Non-interactive marker — the rule text has to travel with the session,
    # not just the variable. Nothing puts an LMER_* value in front of a model
    # on its own, so a session that is told "no human is attached" only knows
    # it because this fragment is in its context (issue #137).
    case "${LMER_NONINTERACTIVE,,}" in
        1|true|yes)
            local noninteractive_fragment
            noninteractive_fragment="$(harness_find_resource "prompts/non-interactive.md")"
            if [ -n "$noninteractive_fragment" ]; then
                printf '\n' >> "$tmp"
                cat "$noninteractive_fragment" >> "$tmp"
                have_content=1
                echo "✅ Non-interactive session notice added to global context"
            else
                echo "⚠️  LMER_NONINTERACTIVE set but non-interactive fragment not found"
            fi
            ;;
    esac

    if [ "$have_content" = "1" ]; then
        if mkdir -p "$(dirname "$target")" && mv "$tmp" "$target"; then
            echo "✅ Global context written to $target"
        else
            rm -f "$tmp"
            echo "⚠️  Failed to write global context to $target (continuing)"
        fi
    else
        rm -f "$tmp"
        # Remove a stale lmer-managed file so old identity text can't linger.
        if [ -f "$target" ] && grep -qF "$HARNESS_MANAGED_MARKER" "$target"; then
            rm -f "$target"
        fi
    fi
}

# ── Harness config provisioning ──
# Copy a config file from the global agent-files tree (work repo overrides
# global on collision) to the harness's expected location, unless the target
# already exists — an existing file is user/session state and wins.
# The optional third argument is a lowest-priority fallback source file —
# how a user-installed harness's runner provisions the base config shipped
# in its own directory while still letting the work repo override it:
#   harness_provision_config "acme/settings.json" "$HOME/.acme/settings.json" \
#       "$HARNESS_DIR/agent-files/settings.json"
#   harness_provision_config <relative-path-under-agent-files> <target-path> [fallback-source]
harness_provision_config() {
    local rel="$1" target="$2" fallback="${3:-}" source="" work_root
    # <rel> is <harness-leaf>/<file>; the work root is resolved for that leaf.
    work_root="$(harness_work_agent_files_root "${rel%%/*}")"
    if [ -n "$work_root" ] && [ -f "$work_root/$rel" ]; then
        source="$work_root/$rel"
    elif [ -n "$HARNESS_GLOBAL_DIR" ] && [ -f "$HARNESS_GLOBAL_DIR/agent-files/$rel" ]; then
        source="$HARNESS_GLOBAL_DIR/agent-files/$rel"
    elif [ -n "$fallback" ] && [ -f "$fallback" ]; then
        source="$fallback"
    fi
    if [ -n "$source" ] && [ ! -e "$target" ]; then
        if mkdir -p "$(dirname "$target")" && cp "$source" "$target"; then
            echo "✅ Provisioned $target (from $source)"
        else
            echo "⚠️  Failed to provision $target from $source (continuing)"
        fi
    fi
}

# ── Slash commands (prompt templates & agy skills) ──
# Render lmer's Claude command files (agent-files/claude/commands/*.md) for a
# core-tier harness. Work-repo commands override global ones of the same name —
# the same precedence as claude_link_agent_files. Conversion lives in
# lmer_cli.container.prompt_templates.
_harness_render_command_templates() {
    local format="$1" target="$2"
    [ -n "$target" ] || return 0
    local sources=() work_root
    if [ -n "$HARNESS_GLOBAL_DIR" ] && [ -d "$HARNESS_GLOBAL_DIR/agent-files/claude/commands" ]; then
        sources+=("$HARNESS_GLOBAL_DIR/agent-files/claude/commands")
    fi
    work_root="$(harness_work_agent_files_root claude)"
    if [ -n "$work_root" ] && [ -d "$work_root/claude/commands" ]; then
        sources+=("$work_root/claude/commands")
    fi
    [ "${#sources[@]}" -gt 0 ] || return 0
    if ! "${LMER_PYTHON:-python3}" -m lmer_cli.container.prompt_templates \
        --format "$format" "$target" "${sources[@]}"; then
        echo "⚠️  Prompt-template render failed (continuing without slash commands)"
    fi
}

# Pi loads markdown prompt templates from ~/.pi/agent/prompts/ as /name slash
# commands.
#   harness_render_prompt_templates <target-dir>
harness_render_prompt_templates() {
    _harness_render_command_templates "pi" "$1"
}

# Antigravity CLI (agy) exposes skills from ~/.gemini/config/skills/<name>/SKILL.md
# as native /name slash commands with autocomplete.
#   harness_render_agy_skills <target-dir>
harness_render_agy_skills() {
    _harness_render_command_templates "agy-skills" "$1"
}

# ── Agent memory restore ──
# When LMER_PERSIST_AGENT_MEMORY is enabled, restore previously-saved
# per-project agent memory from the work repo before the harness starts, so
# the saved memory is on disk by the time the session reads it. Persisting
# back is the agent's responsibility via `work memory persist` — the usage
# contract is delivered by the agent-memory fragment in
# harness_render_global_context. Mirrors the equivalent block in
# claude-runner.sh (which keeps its own inline copy per its
# backward-compatibility contract).
harness_restore_memory() {
    case "${LMER_PERSIST_AGENT_MEMORY,,}" in
        1|true|yes)
            if command -v work >/dev/null 2>&1; then
                work memory restore || echo "⚠️  Agent memory restore failed (continuing)"
            fi
            ;;
    esac
}

# ── LMER_REASONING_EFFORT tier mapping ──
# Shared semantics for mapping lmer's effort setting onto a harness flag
# (docs/HARNESSES.md codifies these for every runner): case-insensitive;
# "auto"/unset yield nothing (no flag); "max" maps to xhigh (each current
# harness's top tier); low|medium|high|xhigh pass through; anything else warns
# and yields nothing. Echoes the normalized tier on stdout — call as
#   effort="$(harness_map_effort "Reasoning effort")"
# and format the harness-specific flag from it when non-empty. The label
# names the harness's own concept in the ✅ line (e.g. pi: "Thinking level");
# messages go to stderr so the command substitution captures only the tier.
harness_map_effort() {
    local label="${1:-Reasoning effort}"
    local effort_lower="${LMER_REASONING_EFFORT,,}"
    case "$effort_lower" in
        ""|auto) ;;
        max)
            echo "✅ $label: xhigh (mapped from max)" >&2
            echo "xhigh"
            ;;
        low|medium|high|xhigh)
            echo "✅ $label: $effort_lower" >&2
            echo "$effort_lower"
            ;;
        *)
            echo "⚠️  Ignoring LMER_REASONING_EFFORT='$LMER_REASONING_EFFORT' (expected: low|medium|high|xhigh|max|auto)" >&2
            ;;
    esac
}

# ── Final exec through the supervisor ──
# Run the harness through lmer-supervisor when available (PTY wrapper: FastAPI
# endpoint, auto start-command injection — profile selected via LMER_HARNESS),
# falling back to a direct exec. Mirrors the tail of claude-runner.sh —
# including the operational-tree pin: the supervisor must run the image's code
# even when self-dev repoints imports at /workspace (#236), and the pin is a
# sys.path insert rather than an env override so the harness child keeps the
# self-dev view (#198).
#   harness_exec <binary> [args...]
harness_exec() {
    if [ "${LMER_DISABLE_SUPERVISOR:-0}" != "1" ] && command -v lmer-supervisor >/dev/null 2>&1; then
        # Interpreter default is the operational venv, not a bare `python3` —
        # see the matching block in claude-runner.sh for why.
        SUPERVISOR_PYTHON="${LMER_PYTHON:-/Agents/global/.venv/bin/python3}"
        if [ -x "$SUPERVISOR_PYTHON" ] && [ -d /Agents/global/src/lmer_cli ]; then
            echo "✅ lmer-supervisor pinned to /Agents/global/src (operational tree)"
            exec "$SUPERVISOR_PYTHON" -c 'import sys; sys.path.insert(0, "/Agents/global/src"); from lmer_cli.supervisor import main; sys.exit(main())' -- "$@"
        fi
        # Said out loud — see the matching block in claude-runner.sh.
        echo "⚠️  supervisor pin skipped (no usable interpreter or operational tree) — running unpinned"
        exec lmer-supervisor -- "$@"
    fi
    exec "$@"
}
