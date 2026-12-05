#!/bin/sh
# Stamp a PEP 440 local label onto the project version inside an image build.
#
#   stamp-version.sh <pyproject.toml> <local>
#
# Images built from the next-release branch report `<release>+<short sha>`
# (#758): pyproject.toml on that branch still names the last release, so an
# unstamped image would claim to be a version it is not. The checkout is never
# edited — the recipes run this on their own copy of the file, before the
# install that reads it.
#
# An empty <local> is a no-op, so every recipe can call this unconditionally
# and every build that is not a next-release build installs the version
# pyproject.toml names.
#
# POSIX sh — it runs in python:3.12-slim and in the session image's build.
set -eu

if [ $# -ne 2 ]; then
    echo "usage: stamp-version.sh <pyproject.toml> <local>" >&2
    exit 2
fi
_file=$1
_local=$2

[ -n "$_local" ] || exit 0

# A local label is dot-separated alphanumerics; a short sha is one segment of
# lowercase hex. Anything else would be normalised or refused by the build
# backend, and the version the image reports would no longer be the sha.
# Spelled out: a range such as a-z can take in uppercase in some locales.
case "$_local" in
    *[!0123456789abcdefghijklmnopqrstuvwxyz]*)
        echo "stamp-version.sh: '$_local' is not a lowercase alphanumeric local version label" >&2
        exit 1
        ;;
esac

if [ ! -f "$_file" ]; then
    echo "stamp-version.sh: $_file is missing" >&2
    exit 1
fi

# Exactly one top-level `version = "..."` line, as pyproject.toml has it. Two
# would mean another table grew a version key, and rewriting the wrong one is
# a silent mis-stamp.
_count=$(grep -c '^version = "[^"]*"$' "$_file" || true)
if [ "$_count" -ne 1 ]; then
    echo "stamp-version.sh: expected exactly one 'version = \"...\"' line in $_file, found $_count" >&2
    exit 1
fi
_version=$(sed -n 's/^version = "\([^"]*\)"$/\1/p' "$_file")
case "$_version" in
    *+*)
        echo "stamp-version.sh: version '$_version' in $_file already carries a local label" >&2
        exit 1
        ;;
esac

_stamped="${_version}+${_local}"
_tmp="${_file}.stamp.$$"
sed "s/^version = \"${_version}\"\$/version = \"${_stamped}\"/" "$_file" > "$_tmp"
cat "$_tmp" > "$_file"
rm -f "$_tmp"

if ! grep -q "^version = \"${_stamped}\"\$" "$_file"; then
    echo "stamp-version.sh: rewriting $_file to ${_stamped} did not take" >&2
    exit 1
fi
echo "stamp-version.sh: ${_file} version ${_version} -> ${_stamped}"
