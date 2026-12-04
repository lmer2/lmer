#!/bin/sh
# Entrypoint executed inside the containerized platform (`core` image + `platform`
# and `service` OCI overlay addons mounted read-only under /opt/addons/*).
set -eu

# Prefer the image's lmer venv and any mounted addon binaries (notably podman-remote
# from the service addon) ahead of the default system PATH, without duplicating entries.
_add_path() {
    case ":${PATH:-}:" in
        *":$1:"*) ;;
        *) PATH="$1${PATH:+:$PATH}" ;;
    esac
}

for _addon_dir in /opt/addons/*; do
    if [ -d "$_addon_dir/bin" ] && [ "$_addon_dir" != "/opt/addons/platform" ]; then
        _add_path "$_addon_dir/bin"
    fi
done
_add_path "/Agents/global/.venv/bin"
export PATH
unset _addon_dir

# Serve the Vue bundle shipped inside the `platform` addon, run as an installed
# deployment (so spawned sessions do not bind host-absent /Agents/global paths),
# and drive the host's Podman service via podman-remote.
export LMER_PLATFORM_UI_DIST="${LMER_PLATFORM_UI_DIST:-/opt/addons/platform/ui}"
export LMER_INSTALL_MODE="${LMER_INSTALL_MODE:-installed}"
export LMER_CONTAINER_RUNTIME=podman
export CONTAINER_HOST="${CONTAINER_HOST:-unix:///run/podman/podman.sock}"

exec /Agents/global/.venv/bin/lmer platform "$@"
