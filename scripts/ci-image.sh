#!/bin/sh
# Carry a container image from the build stage to the publish stage by digest.
#
# The tag pipeline used to build every image twice — once in the build stage,
# which is the only check there is on a Containerfile, and once again in the
# publish stage, which is the copy that got pushed (#189). Nothing shared a
# layer cache between those two jobs, so the second build resolved everything
# from scratch, and the artifact under `:<tag>` was not the artifact anybody
# had exercised.
#
# So the build stage pushes the commit-tagged image and records the digest the
# registry stored it as, and the publish stage promotes *that digest* to the
# release tags. Two subcommands:
#
#   digest <digest-file> <VAR>      print `VAR=sha256:…` as a GitLab dotenv line
#   promote <repo> <digest> <tag>…  copy <repo>@<digest> to each tag, verify
#   local-version <commit>          print the next-release version label (#758)
#
# The digest comes from the file `buildah push --digestfile` writes: that is
# buildah reporting what it pushed, rather than a rendering of its output that
# nothing promises to keep. The publish side asks the registry, through
# skopeo, what each release tag resolves to after the copy.
#
# POSIX sh — the buildah and skopeo job images are not guaranteed a bash.
set -eu

usage() {
    cat >&2 <<'EOF'
usage: ci-image.sh digest <digest-file> <VAR_NAME>
       ci-image.sh promote <repo> <digest> <tag> [<tag>...]
       ci-image.sh local-version [<commit-sha>]
EOF
    exit 2
}

# A digest we were handed is a value from outside this script — an unset dotenv
# variable arrives as the empty string and would otherwise be read as the bare
# repository, i.e. `:latest`, which is the wrong image published silently.
require_digest_format() {
    case "$1" in
        sha256:*)
            if [ "${#1}" -eq 71 ] && [ -z "$(printf '%s' "${1#sha256:}" | tr -d '0-9a-f')" ]; then
                return 0
            fi
            ;;
    esac
    echo "ci-image.sh: '$1' is not a sha256 digest (empty means the build stage's dotenv did not reach this job)" >&2
    return 1
}

cmd_digest() {
    [ $# -eq 2 ] || usage
    _file=$1
    _var=$2
    # A missing or empty file means the push did not happen or did not finish:
    # fail in the job that knows that, not later in a publish job handed nothing.
    if [ ! -f "$_file" ]; then
        echo "ci-image.sh: digest file $_file is missing — was the image pushed?" >&2
        return 1
    fi
    # $(...) drops trailing newlines, so a file with or without one reads alike;
    # anything else (a second line, spaces) fails the format check below.
    _digest=$(cat "$_file")
    if [ -z "$_digest" ]; then
        echo "ci-image.sh: digest file $_file is empty — was the image pushed?" >&2
        return 1
    fi
    if ! require_digest_format "$_digest" 2>/dev/null; then
        echo "ci-image.sh: digest file $_file does not hold exactly one sha256 digest" >&2
        return 1
    fi
    echo "ci-image.sh: pushed image was stored as ${_digest}" >&2
    printf '%s=%s\n' "$_var" "$_digest"
}

cmd_promote() {
    [ $# -ge 3 ] || usage
    _repo=$1
    _digest=$2
    shift 2
    require_digest_format "$_digest"

    # By digest, so what gets published is the build stage's bytes and not
    # whatever the mutable commit tag points at by the time this job runs.
    #
    # After each copy, ask the registry what the tag now resolves to and fail
    # unless it is the built digest. --preserve-digests makes skopeo refuse a
    # copy that would change the manifest, but the re-read is the evidence: a
    # check that compares a value to itself proves nothing, and the only thing
    # downstream of this is the release.
    #
    # Nothing here assumes this job runs once. A copy by digest to a tag is
    # idempotent, so a publish job re-run after a partial failure redoes the
    # whole promotion rather than resuming into a half-tagged state.
    for _tag in "$@"; do
        echo "ci-image.sh: copying ${_repo}@${_digest} to ${_repo}:${_tag}"
        skopeo copy --preserve-digests "docker://${_repo}@${_digest}" "docker://${_repo}:${_tag}"
        _published=$(skopeo inspect --no-tags --format '{{.Digest}}' "docker://${_repo}:${_tag}")
        if [ "$_published" != "$_digest" ]; then
            echo "ci-image.sh: FAIL ${_repo}:${_tag} published as ${_published}, built ${_digest}" >&2
            return 1
        fi
        echo "ci-image.sh: OK ${_repo}:${_tag}  built=${_digest}  published=${_published}"
    done
}

# The PEP 440 local label a next-release image's version carries (#758):
# `g` and the commit's first seven hex digits, so `0.14.0+g1a2b3c4`.
#
# Seven, not GitLab's eight-character CI_COMMIT_SHORT_SHA: the GHCR session
# image an installed lmer pulls by default is tagged `git rev-parse --short=7`
# (.github/workflows/container.yml), and lmer resolves the session-image tag
# from this label. The `g` keeps the label from ever being all digits, which
# PEP 440 would normalise (`+0123456` reads back as `+123456`).
#
# An empty or absent commit prints nothing: every build that is not a
# next-release build passes an empty label to the recipes.
cmd_local_version() {
    [ $# -le 1 ] || usage
    _commit=${1:-}
    [ -n "$_commit" ] || return 0
    case "$_commit" in
        *[!0123456789abcdef]*)
            echo "ci-image.sh: '$_commit' is not a lowercase hex commit sha" >&2
            return 1
            ;;
    esac
    if [ "${#_commit}" -lt 7 ]; then
        echo "ci-image.sh: '$_commit' is shorter than seven hex digits" >&2
        return 1
    fi
    printf 'g%.7s\n' "$_commit"
}

[ $# -ge 1 ] || usage
_cmd=$1
shift
case "$_cmd" in
    digest) cmd_digest "$@" ;;
    promote) cmd_promote "$@" ;;
    local-version) cmd_local_version "$@" ;;
    *) usage ;;
esac
