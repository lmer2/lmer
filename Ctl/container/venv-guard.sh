#!/bin/bash
# Activate a Python venv only if its own interpreter runs in this container.
#
# Sourced by the entrypoint and by ~/.bashrc, so the probe has one home and the
# login shell that runs every --exec command (bash -lc) cannot re-activate a
# venv the entrypoint refused (#655).
#
# A venv built somewhere else — a host checkout bind-mounted into the session —
# keeps a symlink to an interpreter path that need not exist here. Sourcing it
# would put its console scripts (pytest, pip, ...) first on PATH, where they
# fail with "bad interpreter", and point VIRTUAL_ENV at it. Two checks: the
# venv's python3 must run here, and the venv must still be where it was built.
#
# The second check reads the path the installer recorded in bin/activate
# (VIRTUAL_ENV='...'; both the stdlib venv module and uv write it). A venv made
# from a system python passes the first check, because its python3 resolves to
# /usr/bin/python3 here too, but its console scripts and activate name the host
# path. Comparing the recorded path catches that whatever form the scripts'
# first lines take (uv's /bin/sh trampolines, `#! /path`), and it never refuses
# a working venv over an unrelated script. A venv that records no literal path
# (`uv venv --relocatable` computes it when activated) has nothing to compare
# and passes (!451 review).
#
# ~/.bashrc passes --quiet: it runs in every shell, including the one whose
# stdout is an --exec command's output, and the entrypoint has already
# reported the outcome once.
#
# Every function returns a status rather than exiting, so a sourcing shell
# under `set -e` decides for itself what a refusal means.

# lmer_venv_recorded_path <venv>
#
# Prints the absolute path bin/activate records for the venv and returns 0, or
# returns 1 when it records none as a plain quoted literal (a computed or
# escaped value, or no activate at all) — no evidence either way.
lmer_venv_recorded_path() {
    local line value
    while IFS= read -r line || [ -n "$line" ]; do
        line="${line#"${line%%[![:space:]]*}"}"
        line="${line#export }"
        case "$line" in
            VIRTUAL_ENV=\'/*\') value="${line#VIRTUAL_ENV=\'}"; value="${value%\'}" ;;
            VIRTUAL_ENV=\"/*\") value="${line#VIRTUAL_ENV=\"}"; value="${value%\"}" ;;
            *) continue ;;
        esac
        # Only a literal: anything that expands or embeds a quote is computed.
        case "$value" in
            *[\'\"\$\`\\]*) continue ;;
        esac
        printf '%s\n' "$value"
        return 0
    done <"$1/bin/activate" 2>/dev/null
    return 1
}

# lmer_venv_usable <venv>
#
# 0: usable. 1: its python3 does not run here. 2: it was built at another path
# (relocated, e.g. a host venv seen through a bind mount).
lmer_venv_usable() {
    local venv="$1" recorded here there
    [ -x "$venv/bin/python3" ] && "$venv/bin/python3" -c 'import sys' >/dev/null 2>&1 ||
        return 1
    recorded=$(lmer_venv_recorded_path "$venv") || return 0
    [ "$recorded" = "$venv" ] && return 0
    # The same directory under another spelling (a symlink, a trailing slash)
    # is not a relocation.
    here=$(cd -P -- "$venv" 2>/dev/null && pwd) || return 2
    there=$(cd -P -- "$recorded" 2>/dev/null && pwd) || return 2
    [ "$here" = "$there" ] || return 2
    return 0
}

# lmer_activate_venv [--quiet] <venv>
lmer_activate_venv() {
    local quiet=
    if [ "${1:-}" = --quiet ]; then
        quiet=1
        shift
    fi
    local venv="$1" status=0
    lmer_venv_usable "$venv" || status=$?
    if [ "$status" -eq 0 ]; then
        # shellcheck disable=SC1091
        source "$venv/bin/activate"
        [ -n "$quiet" ] || echo "✅ Activated $venv"
        return 0
    fi
    if [ -z "$quiet" ]; then
        if [ "$status" -eq 2 ]; then
            echo "⚠️  Ignoring $venv: it was built at $(lmer_venv_recorded_path "$venv"), not here (host-built venv?)"
        else
            echo "⚠️  Ignoring $venv: its interpreter does not run in this container (host-built venv?)"
        fi
    fi
    return 1
}

# lmer_activate_workspace_venv [--quiet] [<root>]
#
# The project's own venv, if the workspace has one: <root>/.venv first, then
# <root>/venv. The root defaults to /workspace; the argument is a test seam.
# Returns 1 when neither is present or the one found is refused.
lmer_activate_workspace_venv() {
    local quiet=()
    if [ "${1:-}" = --quiet ]; then
        quiet=(--quiet)
        shift
    fi
    local root="${1:-/workspace}"
    # ${quiet[@]+...}: an empty array is "unbound" under `set -u` before bash 4.4.
    if [ -f "$root/.venv/bin/activate" ]; then
        lmer_activate_venv ${quiet[@]+"${quiet[@]}"} "$root/.venv"
    elif [ -f "$root/venv/bin/activate" ]; then
        lmer_activate_venv ${quiet[@]+"${quiet[@]}"} "$root/venv"
    else
        return 1
    fi
}
