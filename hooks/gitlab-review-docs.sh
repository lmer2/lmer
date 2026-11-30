#!/bin/bash
# Wrapper script for gitlab-review-docs.py hook
HOOK_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOOK_ROOT="$(cd "${HOOK_DIR}/.." && pwd)"
if [ -d "${HOOK_ROOT}/src" ]; then
    export PYTHONPATH="${HOOK_ROOT}/src${PYTHONPATH:+:$PYTHONPATH}"
elif [ -d "/Agents/global/src" ]; then
    export PYTHONPATH="/Agents/global/src${PYTHONPATH:+:$PYTHONPATH}"
fi
"${LMER_PYTHON:-python3}" "${HOOK_DIR}/gitlab-review-docs.py" "$@"
