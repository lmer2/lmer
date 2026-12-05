#!/bin/bash
# Pre-trust the folders claude-runner.sh hands claude, so the folder-trust and
# first-run-onboarding dialogs never block a session (issues #415, #716).
#
# Claude Code stores folder trust per resolved project path, as
# projects["<path>"].hasTrustDialogAccepted in ~/.claude.json. The container's
# path is never the host path the user trusted, so without this a user whose
# host config has no entry for the workspace is prompted on every run — and a
# user with no host config at all also meets the first-run onboarding. Since
# Claude Code 2.1.326 every --add-dir folder needs the same record, or claude
# asks again at each start (default "No, exit"; the answer is never saved).
#
# The host ~/.claude.json is bind-mounted rw (harness.py's CredentialMount
# default), so when one exists this merges into it — the same class of write
# claude itself already makes to that file.
#
# Sourced by claude-runner.sh; every path is a parameter so tests can point
# them at a temp directory.

# claude_add_dir_chain <self_dev> <global_dir> <agents_dir> <workspace_dir>
#
# Decide which folders the runner passes with --add-dir: fills the ADD_DIRS
# array, sets ADD_DIR_BRANCH (self-dev|global|agents|workspace|none) and, when
# the branch has one, CLAUDE_GLOBAL_AGENT_FILES. Self-dev adds nothing: there
# /workspace is the lmer checkout, and adding the install would show claude two
# copies of the same codebase.
claude_add_dir_chain() {
    local self_dev="$1" global_dir="$2" agents_dir="$3" workspace_dir="$4"
    ADD_DIRS=()
    if [ "$self_dev" = "1" ]; then
        ADD_DIR_BRANCH="self-dev"
    elif [ -n "$global_dir" ] && [ -d "$global_dir" ]; then
        echo "✅ Global LMER installation found at $global_dir"
        ADD_DIR_BRANCH="global"
        ADD_DIRS=("$global_dir")
        CLAUDE_GLOBAL_AGENT_FILES="$global_dir/agent-files/claude"
    elif [ -d "$agents_dir" ]; then
        echo "✅ Global rules mounted at $agents_dir"
        ADD_DIR_BRANCH="agents"
        ADD_DIRS=("$agents_dir")
        CLAUDE_GLOBAL_AGENT_FILES="$agents_dir/agent-files/claude"
    elif [ -d "$workspace_dir" ] && [ -f "$workspace_dir/AGENTS.md" ]; then
        echo "✅ Global rules found at $workspace_dir"
        ADD_DIR_BRANCH="workspace"
        ADD_DIRS=("$workspace_dir")
    else
        echo "⚠️  Global rules not mounted and no global LMER installation found"
        ADD_DIR_BRANCH="none"
    fi
}

# claude_pretrust_workspace <config_file> <workspace_path> [<add_dir>...]
#
# Merge the trust flag for <workspace_path> and every <add_dir> into
# <config_file>, creating the file when it is absent. Pass only folders the
# runner chose itself, never one taken from the repository, the task or the
# caller's arguments: trust lets a folder's skills, hooks and git settings load
# (#418). Idempotent, and re-run on every container start, so nothing here
# depends on claude persisting the flag (upstream anthropics/claude-code#36403
# says it sometimes does not).
#
# An existing config keeps every other key it has, including the user's real
# onboarding and auth state. Only a config this function *creates* is given
# hasCompletedOnboarding — a fresh container has no onboarding state to lose,
# and without it the first-run wizard blocks instead of the trust dialog.
#
# Never fatal: a missing jq, unparseable JSON or an unwritable config warns and
# leaves the file alone. Claude then shows its dialog, which is the status quo.
claude_pretrust_workspace() {
    local config="${1:?claude_pretrust_workspace: config file required}"
    : "${2:?claude_pretrust_workspace: workspace path required}"
    shift
    local merged seeded="" p seen
    local -a paths=()

    for p in "$@"; do
        [ -n "$p" ] || continue
        p="$(realpath -- "$p" 2>/dev/null || printf '%s' "$p")"
        p="${p%/}"
        [ -n "$p" ] || p="/"
        for seen in "${paths[@]}"; do
            [ "$seen" = "$p" ] && continue 2
        done
        paths+=("$p")
    done

    if ! command -v jq >/dev/null 2>&1; then
        echo "⚠️  jq not available; cannot pre-trust ${paths[*]} (claude may show its folder-trust dialog)"
        return 0
    fi

    # Already trusted is the common case, and the host config is a 73 KB file
    # every running container has bind-mounted rw. Reading before writing keeps
    # us out of a truncate-and-rewrite race with the other sessions' claudes.
    # `--args --`: jq 1.6 still parses a positional like "-n" as an option.
    if [ -s "$config" ] && jq -e '[$ARGS.positional[] as $p | .projects[$p].hasTrustDialogAccepted == true] | all' \
            "$config" --args -- "${paths[@]}" >/dev/null 2>&1; then
        echo "✅ Folders already trusted for claude: ${paths[*]}"
        return 0
    fi

    # -s, not -f: a zero-byte config takes the seed path. It is what a failed
    # write leaves behind, and the merge path cannot recover from it — jq reads
    # empty input as no output, which the guard below reads as "do not touch".
    if [ -s "$config" ]; then
        merged="$(jq 'reduce $ARGS.positional[] as $p (.; .projects[$p].hasTrustDialogAccepted = true)' \
            "$config" --args -- "${paths[@]}" 2>/dev/null)"
    else
        merged="$(jq -n 'reduce $ARGS.positional[] as $p ({hasCompletedOnboarding: true}; .projects[$p].hasTrustDialogAccepted = true)' \
            --args -- "${paths[@]}")"
        seeded=1
    fi

    if [ -z "$merged" ]; then
        echo "⚠️  Could not pre-trust ${paths[*]} in $config (unreadable or invalid JSON) — leaving it untouched"
        return 0
    fi

    # Written in place, not renamed over: when the host config exists this path
    # is a single-file bind mount, and you cannot rename onto a mount point.
    # umask only bites on creation, so an existing config keeps its own mode.
    # A seeded one is chmod'd rather than left to umask: the empty-leftover case
    # is a create we did not do, and claude will put credentials in here.
    if ( umask 077; printf '%s\n' "$merged" > "$config" ) 2>/dev/null; then
        [ -n "$seeded" ] && chmod 600 "$config" 2>/dev/null
        echo "✅ Pre-trusted for claude: ${paths[*]}"
    else
        echo "⚠️  Could not write $config; ${paths[*]} stay untrusted"
    fi
    return 0
}
