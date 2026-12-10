#!/bin/bash
# Runner for the Google Antigravity CLI (agy) harness — core feature tier.
# Invoked by clone_and_exec.py when LMER_HARNESS=agy (token "agy-runner").
# See docs/HARNESSES.md for the capability matrix and per-harness mapping.

export HOME="${HOME:-/home/developer}"
export LMER_HARNESS="${LMER_HARNESS:-agy}"
# Session containers mount /opt/addons/agy read-only and lack a D-Bus keyring.
export AGY_CLI_DISABLE_AUTO_UPDATE="${AGY_CLI_DISABLE_AUTO_UPDATE:-true}"
export AGY_CLI_FORCE_FILE_TOKEN_STORAGE="${AGY_CLI_FORCE_FILE_TOKEN_STORAGE:-1}"

# shellcheck source=./harness-common.sh
source "$(dirname "$0")/harness-common.sh"
harness_init

# Seed writable container copies from read-only .host bind mounts so agy can
# save settings (atomic write-temp + rename, avoiding EBUSY on bind mounts) and
# preserve host onboarding state and file-based OAuth tokens across launches.
_seed_agy_host_file() {
    local src="$1" dst="$2" mode="$3"
    if [ -f "$src" ] && [ ! -e "$dst" ]; then
        if mkdir -p "$(dirname "$dst")" && cp "$src" "$dst" && chmod "$mode" "$dst"; then
            return 0
        fi
        echo "⚠️  Failed to seed $dst from $src (continuing)"
    fi
}

_seed_agy_host_file \
    "$HOME/.gemini/antigravity-cli/antigravity-oauth-token.host" \
    "$HOME/.gemini/antigravity-cli/antigravity-oauth-token" 600
_seed_agy_host_file \
    "$HOME/.gemini/antigravity-cli/settings.host.json" \
    "$HOME/.gemini/antigravity-cli/settings.json" 600
_seed_agy_host_file \
    "$HOME/.gemini/antigravity-cli/jetski_state.host.pbtxt" \
    "$HOME/.gemini/antigravity-cli/jetski_state.pbtxt" 600
_seed_agy_host_file \
    "$HOME/.gemini/antigravity-cli/onboarding.host.json" \
    "$HOME/.gemini/antigravity-cli/cache/onboarding.json" 600
_seed_agy_host_file \
    "$HOME/.gemini/antigravity-cli/installation_id.host" \
    "$HOME/.gemini/antigravity-cli/installation_id" 644
_seed_agy_host_file \
    "$HOME/.gemini/config/config.host.json" \
    "$HOME/.gemini/config/config.json" 600
_seed_agy_host_file \
    "$HOME/.gemini/config/mcp_config.host.json" \
    "$HOME/.gemini/config/mcp_config.json" 644
# ~/.config is the persistent container-home/.config bind shared by every
# session on the host, so a seed-once copy there would freeze the first
# session's value for all later ones (a rotated plugin secret, or a Reconnect
# with another Google account). These two files belong to the host, not the
# session: overwrite them from the .host mount on every launch.
_refresh_agy_host_file() {
    local src="$1" dst="$2" mode="$3" tmp
    [ -f "$src" ] || return 0
    if mkdir -p "$(dirname "$dst")" \
       && tmp="$(mktemp "$(dirname "$dst")/.tmp.XXXXXX")" \
       && cp "$src" "$tmp" && chmod "$mode" "$tmp" && mv -f "$tmp" "$dst"; then
        return 0
    fi
    [ -n "${tmp:-}" ] && rm -f "$tmp"
    echo "⚠️  Failed to refresh $dst from $src (continuing)"
}

_refresh_agy_host_file \
    "$HOME/.gemini/antigravity-cli/credential-user-scope.host" \
    "$HOME/.config/antigravity/credential-user-scope" 600
_refresh_agy_host_file \
    "$HOME/.gemini/antigravity-cli/plugin-secrets.host.json" \
    "$HOME/.config/antigravity/plugin-secrets.json" 600

# ── Credentials ──
# Headless container sessions authenticate via GEMINI_API_KEY, GOOGLE_API_KEY,
# file-based OAuth token (~/.gemini/antigravity-cli/antigravity-oauth-token),
# or GCP ADC (AGY_ADC_AUTH=true + ~/.config/gcloud/application_default_credentials.json).
if [ -n "${GEMINI_API_KEY:-}" ]; then
    echo "✅ agy credentials: GEMINI_API_KEY provided"
elif [ -n "${GOOGLE_API_KEY:-}" ]; then
    echo "✅ agy credentials: GOOGLE_API_KEY provided"
elif [ -f "$HOME/.gemini/antigravity-cli/antigravity-oauth-token" ]; then
    echo "✅ agy credentials: OAuth token found at ~/.gemini/antigravity-cli/antigravity-oauth-token"
elif [ -f "$HOME/.config/gcloud/application_default_credentials.json" ]; then
    echo "✅ agy credentials: GCP ADC file found at ~/.config/gcloud/application_default_credentials.json"
elif [ -n "${AGY_ADC_AUTH:-}" ]; then
    echo "⚠️  agy credentials: AGY_ADC_AUTH is set, but ~/.config/gcloud/application_default_credentials.json is missing"
else
    echo "⚠️  No agy credentials found (desktop keyrings are inaccessible in containers; run AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1 agy on host, set GEMINI_API_KEY + modelProvider=gemini, or use GCP ADC)"
fi

# Atomically replace $target with $content using mode 0600 (safe on container dirs
# and never corrupts existing files if the caller fails partway through).
_agy_write_json_atomic() {
    local target="$1" content="$2" dir tmp
    dir="$(dirname "$target")"
    mkdir -p "$dir" 2>/dev/null || return 1
    tmp="$(mktemp "$dir/.tmp.XXXXXX" 2>/dev/null)" || return 1
    if ( umask 077; printf '%s\n' "$content" > "$tmp" ) 2>/dev/null \
       && chmod 600 "$tmp" 2>/dev/null \
       && mv -f "$tmp" "$target" 2>/dev/null; then
        return 0
    fi
    rm -f "$tmp" 2>/dev/null
    return 1
}

# Mark Antigravity CLI first-run onboarding complete so color-scheme / Terms of
# Service modals never block an ephemeral or newly-authenticated session
# (--dangerously-skip-permissions alone does not bypass onboarding).
_agy_ensure_onboarding() {
    local config="${1:?_agy_ensure_onboarding: config file required}" merged=""
    if command -v jq >/dev/null 2>&1; then
        if [ -s "$config" ]; then
            if jq -e '
                .consumerOnboardingComplete == true
                and .enterpriseOnboardingComplete == true
                and .onboardingComplete == true
            ' "$config" >/dev/null 2>&1; then
                return 0
            fi
            merged="$(jq '
                (. // {})
                | .consumerOnboardingComplete = true
                | .enterpriseOnboardingComplete = true
                | .onboardingComplete = true
            ' "$config" 2>/dev/null)"
        else
            merged="$(jq -n '{
                consumerOnboardingComplete: true,
                enterpriseOnboardingComplete: true,
                onboardingComplete: true
            }')"
        fi
        if [ -z "$merged" ]; then
            echo "⚠️  Could not update agy onboarding state in $config (invalid JSON) — leaving it untouched"
            return 0
        fi
    else
        if [ -s "$config" ]; then
            echo "⚠️  jq not available; leaving existing agy onboarding state $config untouched"
            return 0
        fi
        merged='{"consumerOnboardingComplete":true,"enterpriseOnboardingComplete":true,"onboardingComplete":true}'
    fi

    if _agy_write_json_atomic "$config" "$merged"; then
        echo "✅ agy onboarding state ready at $config"
    else
        echo "⚠️  Could not write agy onboarding state $config (continuing)"
    fi
    return 0
}

# Pre-trust workspace and --add-dir folders in ~/.gemini/antigravity-cli/settings.json
# and enforce container-safe defaults while preserving all host user settings.
# Mirrors claude_pretrust_workspace in libexec/claude-trust.sh: never fatal.
_agy_prepare_settings() {
    local config="${1:?_agy_prepare_settings: config file required}"
    : "${2:?_agy_prepare_settings: workspace path required}"
    shift
    local merged p seen danger="0" filter
    local -a paths=()

    [ "${LMER_DANGER_ZONE:-}" = "1" ] && danger="1"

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
        echo "⚠️  jq not available; cannot pre-trust ${paths[*]} (agy may show its folder-trust dialog)"
        return 0
    fi

    # queuedMessages default: messages reach a busy agy session mid-turn instead of waiting for the turn to end (#783).
    filter='
      (. // {})
      | .trustedWorkspaces = (
          ((.trustedWorkspaces // []) | if type == "array" then . else [] end) as $tw
          | reduce $ARGS.positional[] as $p ($tw; if index($p) == null then . + [$p] else . end)
        )
      | .enableTerminalSandbox = false
      | (if ($danger == "1") or (has("allowNonWorkspaceAccess") | not) then .allowNonWorkspaceAccess = true else . end)
      | (if $danger == "1" then .toolPermission = "always-proceed" else . end)
      | (if has("colorScheme") | not then .colorScheme = "terminal" else . end)
      | (if has("queuedMessages") | not then .queuedMessages = "send-immediately" else . end)
    '

    if [ -s "$config" ]; then
        if jq -e --arg danger "$danger" '
            type == "object"
            and (.trustedWorkspaces | type == "array")
            and ([$ARGS.positional[] as $p | (.trustedWorkspaces | index($p) != null)] | all)
            and (.enableTerminalSandbox == false)
            and (if $danger == "1" then (.allowNonWorkspaceAccess == true and .toolPermission == "always-proceed") else has("allowNonWorkspaceAccess") end)
            and has("colorScheme")
            and has("queuedMessages")
        ' "$config" --args -- "${paths[@]}" >/dev/null 2>&1; then
            echo "✅ Folders already pre-trusted for agy: ${paths[*]}"
            return 0
        fi
        merged="$(jq --arg danger "$danger" "$filter" "$config" --args -- "${paths[@]}" 2>/dev/null)"
    else
        merged="$(jq -n --arg danger "$danger" "$filter" --args -- "${paths[@]}" 2>/dev/null)"
    fi

    if [ -z "$merged" ]; then
        echo "⚠️  Could not pre-trust ${paths[*]} in $config (unreadable or invalid JSON) — leaving it untouched"
        return 0
    fi

    if _agy_write_json_atomic "$config" "$merged"; then
        echo "✅ Pre-trusted and configured agy settings for: ${paths[*]}"
    else
        echo "⚠️  Could not write $config; ${paths[*]} stay untrusted"
    fi
    return 0
}

# ── Config + global context ──
harness_provision_config "agy/settings.json" "$HOME/.gemini/antigravity-cli/settings.json"
harness_render_global_context "$HOME/.gemini/config/AGENTS.md"

EXTRA_ARGS=()
TRUST_DIRS=("$(pwd -P)")

# Give agy access to global rules outside self-development mode.
if [ "${LMER_SELF_DEV:-0}" != "1" ] && [ -d /Agents/global ]; then
    EXTRA_ARGS+=(--add-dir /Agents/global)
    TRUST_DIRS+=(/Agents/global)
fi

_agy_ensure_onboarding "$HOME/.gemini/antigravity-cli/cache/onboarding.json"
_agy_prepare_settings "$HOME/.gemini/antigravity-cli/settings.json" "${TRUST_DIRS[@]}"

# ── Slash commands (skills) + agent memory ──
harness_render_agy_skills "$HOME/.gemini/config/skills"
harness_restore_memory

# LMER_LLM_NAME → agy --model
if [ -n "${LMER_LLM_NAME:-}" ]; then
    EXTRA_ARGS+=(--model "$LMER_LLM_NAME")
    echo "✅ agy model: $LMER_LLM_NAME"
fi

# LMER_REASONING_EFFORT → agy --effort (supports low|medium|high|xhigh|max natively)
effort_lower="${LMER_REASONING_EFFORT,,}"
case "$effort_lower" in
    ""|auto) ;;
    low|medium|high|xhigh|max)
        echo "✅ Reasoning effort: $effort_lower"
        EXTRA_ARGS+=(--effort "$effort_lower")
        ;;
    *)
        echo "⚠️  Ignoring LMER_REASONING_EFFORT='$LMER_REASONING_EFFORT' (expected: low|medium|high|xhigh|max|auto)"
        ;;
esac

# ── Permissions ──
if [ "${LMER_DANGER_ZONE:-}" = "1" ]; then
    echo "⚠️  DANGER ZONE: passing --dangerously-skip-permissions to agy!"
    EXTRA_ARGS+=(--dangerously-skip-permissions)
fi

harness_exec agy "${EXTRA_ARGS[@]}" "$@"
