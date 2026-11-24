#!/bin/bash
# Runner for the Google Antigravity CLI (agy) harness — core feature tier.
# Invoked by clone_and_exec.py when LMER_HARNESS=agy (token "agy-runner").
# See docs/HARNESSES.md for the capability matrix and per-harness mapping.

export HOME="${HOME:-/home/developer}"
export LMER_HARNESS="${LMER_HARNESS:-agy}"

# shellcheck source=./harness-common.sh
source "$(dirname "$0")/harness-common.sh"
harness_init

# ── Credentials ──
# Headless container sessions authenticate via GEMINI_API_KEY, GOOGLE_API_KEY,
# or GCP ADC (AGY_ADC_AUTH=true + ~/.config/gcloud/application_default_credentials.json).
if [ -n "${GEMINI_API_KEY:-}" ]; then
    echo "✅ agy credentials: GEMINI_API_KEY provided"
elif [ -n "${GOOGLE_API_KEY:-}" ]; then
    echo "✅ agy credentials: GOOGLE_API_KEY provided"
elif [ -f "$HOME/.config/gcloud/application_default_credentials.json" ]; then
    echo "✅ agy credentials: GCP ADC file found at ~/.config/gcloud/application_default_credentials.json"
elif [ -n "${AGY_ADC_AUTH:-}" ]; then
    echo "⚠️  agy credentials: AGY_ADC_AUTH is set, but ~/.config/gcloud/application_default_credentials.json is missing"
elif [ -f "$HOME/.gemini/antigravity-cli/settings.json" ]; then
    echo "✅ agy settings found at ~/.gemini/antigravity-cli/settings.json"
else
    echo "⚠️  No agy credentials found (set GEMINI_API_KEY / GOOGLE_API_KEY or configure GCP ADC)"
fi

# ── Config + global context ──
harness_provision_config "agy/settings.json" "$HOME/.gemini/antigravity-cli/settings.json"
harness_render_global_context "$HOME/.gemini/config/AGENTS.md"

# ── Agent memory ──
harness_restore_memory

EXTRA_ARGS=()

# Give agy access to global rules outside self-development mode.
if [ "${HARNESS_SELF_DEV:-0}" != "1" ] && [ -d /Agents/global ]; then
    EXTRA_ARGS+=(--add-dir /Agents/global)
fi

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
