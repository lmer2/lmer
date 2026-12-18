"""The next-release channel of ``lmer platform --container`` (#780).

``--release-channel next-release`` (or ``LMER_RELEASE_CHANNEL=next-release``)
runs what is about to be released. The moving ``next-release-core`` tag says
which build that is; everything else is pinned to the commit that image was
built from, read from its ``io.lmer.local-version`` label (``g<sha7>``):

- core runs as ``lmer:<sha7>-core``;
- every version-coupled addon (``platform``) is pulled as ``<sha7>``, which the
  next-release pipeline pushes beside the moving tag;
- sessions already resolve ``lmer:<sha7>``, because the ``lmer`` inside core
  reports ``<release>+g<sha7>`` (#758).

So core, addon and sessions come from one source and cannot drift, and the
immutable ``<sha7>`` tags keep the local image cache correct. Next-release
images exist only on the project's GitLab registry, so ``LMER_REGISTRY`` must
name it. See ``docs/PLATFORM-CONTAINER.md`` ("Running next-release").
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import subprocess
from typing import Mapping, Optional, Sequence

from lmer_cli.addons import (
    ADDON_REGISTRY_ENV,
    ADDONS,
    DEFAULT_ADDON_REGISTRY,
    local_addon_image,
)
from lmer_cli.build import DEFAULT_IMAGE, DEFAULT_REGISTRY, image_exists, next_release_sha

__all__ = [
    "LOCAL_VERSION_LABEL",
    "NEXT_RELEASE",
    "NEXT_RELEASE_CORE_TAG",
    "RELEASE",
    "RELEASE_CHANNELS",
    "RELEASE_CHANNEL_ENV",
    "NextReleasePin",
    "ReleaseChannelError",
    "addon_sources",
    "next_release_registry",
    "pin_next_release",
    "read_local_version_label",
    "resolve_release_channel",
]

RELEASE_CHANNEL_ENV = "LMER_RELEASE_CHANNEL"
RELEASE = "release"
NEXT_RELEASE = "next-release"
RELEASE_CHANNELS = (RELEASE, NEXT_RELEASE)

NEXT_RELEASE_CORE_TAG = "next-release-core"
LOCAL_VERSION_LABEL = "io.lmer.local-version"
# Where the GitLab pipeline publishes version-coupled addons, under the project
# registry (`${CI_REGISTRY_IMAGE}/addons/<name>`, .gitlab-ci.yml).
GITLAB_ADDONS_PATH = "addons"


class ReleaseChannelError(Exception):
    """A next-release launch cannot go ahead; ``exit_code`` is what to return."""

    def __init__(self, message: str, exit_code: int = 2):
        super().__init__(message)
        self.exit_code = exit_code


@dataclass
class NextReleasePin:
    """Everything a next-release launch runs, pinned to one commit."""

    sha: str
    core_source: str
    core_image: str
    addon_images: list[tuple[str, str]]
    tags: dict[str, str]
    remote_refs: dict[str, str]
    notes: list[str] = field(default_factory=list)


def resolve_release_channel(explicit: Optional[str], env: Mapping[str, str]) -> str:
    """``--release-channel`` > ``LMER_RELEASE_CHANNEL`` > ``release``."""
    if explicit is not None:
        raw, source = explicit, "--release-channel"
    else:
        raw, source = env.get(RELEASE_CHANNEL_ENV, ""), RELEASE_CHANNEL_ENV
    channel = raw.strip().lower() or RELEASE
    if channel not in RELEASE_CHANNELS:
        raise ReleaseChannelError(
            f"{source} {raw!r} is not a release channel "
            f"(expected one of: {', '.join(RELEASE_CHANNELS)})"
        )
    return channel


def next_release_registry(env: Mapping[str, str]) -> str:
    """The registry next-release images come from: ``LMER_REGISTRY``, which must be set.

    Refused when unset or left at the GHCR default: GHCR carries no
    next-release images, so core, the addon and every session would fail to pull.
    """
    registry = (env.get("LMER_REGISTRY") or "").strip().rstrip("/")
    if not registry or registry == DEFAULT_REGISTRY:
        state = "unset" if not registry else f"the GHCR default ({DEFAULT_REGISTRY})"
        raise ReleaseChannelError(
            f"--release-channel next-release needs LMER_REGISTRY set to the project's "
            f"GitLab container registry, the only one that publishes next-release "
            f"images; it is {state}. Set it in the shell or in ~/.lmer/.env and retry."
        )
    return registry


def addon_sources(
    addon_names: Sequence[str],
    sha: str,
    registry: str,
    env: Mapping[str, str],
) -> tuple[dict[str, str], dict[str, str]]:
    """Per-addon ``(tags, remote_refs)`` for a next-release launch.

    Version-coupled addons (``platform``) are pinned to *sha* on the GitLab
    registry; floating ones keep their tag and come from
    ``ghcr.io/lmer2/addons/<name>:latest``, because the GitLab pipeline does
    not publish them. ``LMER_ADDON_REGISTRY``, when set, overrides the source
    for every addon, as it is outside the channel.
    """
    addon_registry = (env.get(ADDON_REGISTRY_ENV) or "").strip().rstrip("/")
    tags: dict[str, str] = {}
    remote_refs: dict[str, str] = {}
    for name in addon_names:
        spec = ADDONS[name]
        tag = sha if spec.versioned else spec.tag
        if addon_registry:
            remote = f"{addon_registry}/{name}:{tag}"
        elif spec.versioned:
            remote = f"{registry}/{GITLAB_ADDONS_PATH}/{name}:{tag}"
        else:
            remote = f"{DEFAULT_ADDON_REGISTRY}/{name}:{tag}"
        tags[name] = tag
        remote_refs[name] = remote
    return tags, remote_refs


def read_local_version_label(runtime: str, image: str) -> Optional[str]:
    """The ``io.lmer.local-version`` label of local *image*, or None when absent."""
    result = subprocess.run(
        [runtime, "image", "inspect", image],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise ReleaseChannelError(
            f"could not inspect {image}: {result.stderr.strip() or f'exit {result.returncode}'}",
            exit_code=1,
        )
    try:
        data = json.loads(result.stdout)
    except ValueError as exc:
        raise ReleaseChannelError(
            f"could not read the inspect output of {image}: {exc}", exit_code=1
        ) from exc
    record = data[0] if isinstance(data, list) and data else data
    if not isinstance(record, dict):
        return None
    # podman reports labels at the top level and under Config; either will do.
    for labels in (record.get("Labels"), (record.get("Config") or {}).get("Labels")):
        if isinstance(labels, dict) and LOCAL_VERSION_LABEL in labels:
            return str(labels[LOCAL_VERSION_LABEL])
    return None


def _pull(runtime: str, image: str) -> bool:
    return subprocess.call([runtime, "pull", image]) == 0


def pin_next_release(
    runtime: str,
    registry: str,
    addon_names: Sequence[str],
    *,
    env: Mapping[str, str],
    explicit_image: Optional[str] = None,
    no_pull: bool = False,
    print_only: bool = False,
) -> NextReleasePin:
    """Make the core image available, read its commit, and pin the rest to it.

    The moving ``next-release-core`` tag is pulled on every launch, falling back
    to the cached copy when the pull fails. An explicit ``--image`` is pulled
    only when missing, as outside the channel. ``no_pull`` (``--no-build``)
    and ``print_only`` (``--print``) never pull and need a local copy.
    """
    notes: list[str] = []
    source = explicit_image or f"{registry}:{NEXT_RELEASE_CORE_TAG}"
    present = image_exists(runtime, source)

    if print_only or no_pull:
        if not present:
            why = "--print does not pull" if print_only else "pulls are disabled"
            raise ReleaseChannelError(
                f"{source} is not present locally and {why}; "
                f"pull it first with: {runtime} pull {source}",
                exit_code=2 if print_only else 1,
            )
    elif explicit_image is None or not present:
        if not _pull(runtime, source):
            if not present:
                raise ReleaseChannelError(
                    f"failed to pull {source}; check LMER_REGISTRY and that you are "
                    f"logged in to it ({runtime} login {registry.split('/', 1)[0]})",
                    exit_code=1,
                )
            notes.append(f"could not refresh {source}; continuing with the cached copy")

    label = read_local_version_label(runtime, source)
    sha = next_release_sha(label or "")
    if sha is None:
        found = "carries no" if not label else f"has an unrecognised ({label!r})"
        raise ReleaseChannelError(
            f"{source} {found} {LOCAL_VERSION_LABEL} label, so there is no commit to pin "
            f"the platform addon and sessions to. It is either not a next-release build "
            f"or was built before the label existed; pull a newer next-release-core.",
            exit_code=1,
        )

    if explicit_image is not None or print_only:
        core_image = source
    else:
        core_image = f"{DEFAULT_IMAGE}:{sha}-core"
        if subprocess.call([runtime, "tag", source, core_image]) != 0:
            raise ReleaseChannelError(
                f"failed to tag {source} as {core_image}", exit_code=1
            )

    tags, remote_refs = addon_sources(addon_names, sha, registry, env)
    addon_images = [(name, local_addon_image(name, tag=tags[name])) for name in addon_names]

    pinned = ", ".join(
        f"{name} {remote_refs[name]}" for name in addon_names if ADDONS[name].versioned
    )
    notes.append(
        f"next-release: {source} is commit {sha}; core {core_image}, {pinned}, "
        f"sessions {DEFAULT_IMAGE}:{sha} from {registry}"
    )
    if print_only:
        notes.append(
            f"pinned from the local copy of {source}; a launch pulls it first and "
            f"pins whatever commit it then names"
        )
    return NextReleasePin(
        sha=sha,
        core_source=source,
        core_image=core_image,
        addon_images=addon_images,
        tags=tags,
        remote_refs=remote_refs,
        notes=notes,
    )
