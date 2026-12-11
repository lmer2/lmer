#!/usr/bin/env python3
"""Check that the built distributions carry the control UI (issue 798).

Run after `uv build`, from the repository root: `python ci/check_dist_ui.py dist/`.
The wheel must carry `lmer_resources/ui/` with an `index.html` and the
third-party licence notice. That UI's digest must equal the one its stamp
records, and the stamp's version must equal the wheel's. The sdist's
`ui-bundle/` is held to the same checks and must be the wheel's UI, so a wheel
built from the sdist carries it and needs no Node. On success the digest is
printed: the release flow compares it with the UI it leak-scanned
(docs/RELEASE-FLOW.md, leg 2).

`ci/build_ui_bundle.py` and `setup.py` import the digests from here, so they
cannot disagree on what "the same UI" or "the same sources" means. Stdlib
only, and shipped in the sdist for `setup.py`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tarfile
import zipfile
from pathlib import Path
from typing import Iterable

STAMP_NAME = "lmer-ui-bundle.json"
NOTICE_NAME = "THIRD-PARTY-LICENSES.txt"
WHEEL_UI_PREFIX = "lmer_resources/ui/"
SDIST_UI_DIR = "ui-bundle"
#: Names under web/ that are build output or test state, not UI sources.
WEB_NOT_SOURCES = ("node_modules", "dist", ".test-deps.lock")


class DistUIError(Exception):
    """A distribution does not carry the UI it should."""


def tree_digest(files: Iterable[tuple[str, bytes]]) -> str:
    """Digest of a bundle given as (relative POSIX name, content) pairs.

    Names sorted, each name and its content's sha256 hex fed in turn, leaving
    out the stamp, which records this digest. For a tree with no stamp that
    equals ``lmer_platform.ui_build.bundle_fingerprint``; a packaged UI has one,
    so there the two differ.
    """
    digest = hashlib.sha256()
    for name, data in sorted(files, key=lambda item: item[0]):
        if name == STAMP_NAME:
            continue
        digest.update(name.encode("utf-8") + b"\0")
        digest.update(hashlib.sha256(data).hexdigest().encode("ascii"))
    return digest.hexdigest()


def dir_digest(root: Path) -> str:
    """:func:`tree_digest` of every regular file under *root*."""
    return tree_digest(
        (path.relative_to(root).as_posix(), path.read_bytes())
        for path in root.rglob("*")
        if path.is_file() and not path.is_symlink()
    )


def web_sources_digest(web: Path) -> str:
    """:func:`tree_digest` of the UI sources: every file under *web* outside
    :data:`WEB_NOT_SOURCES`, which is what ``ci/build_ui_bundle.py`` builds."""
    files = []
    for root, dirs, names in os.walk(web):
        dirs[:] = [d for d in dirs if d not in WEB_NOT_SOURCES]
        for name in names:
            if name in WEB_NOT_SOURCES:
                continue
            path = Path(root, name)
            if path.is_file() and not path.is_symlink():
                files.append((path.relative_to(web).as_posix(), path.read_bytes()))
    return tree_digest(files)


def _wheel_version(wheel: Path) -> str:
    # name-version-tags.whl, and neither name nor version contains a dash.
    return wheel.name.split("-")[1]


def _check_ui(label: str, files: dict[str, bytes], version: str) -> str:
    """The digest of a UI given as {relative name: bytes}, after checking it is complete."""
    for required in ("index.html", NOTICE_NAME, STAMP_NAME):
        if required not in files:
            raise DistUIError(f"{label} has no {required}")
    if not files[NOTICE_NAME].strip():
        raise DistUIError(f"{label}: {NOTICE_NAME} is empty")
    try:
        stamp = json.loads(files[STAMP_NAME])
    except ValueError as exc:
        raise DistUIError(f"{label}: unreadable {STAMP_NAME} ({exc})")
    if not isinstance(stamp, dict):
        raise DistUIError(f"{label}: {STAMP_NAME} is not an object")
    digest = tree_digest(files.items())
    if stamp.get("digest") != digest:
        raise DistUIError(f"{label}: UI digest {digest} differs from its stamp's {stamp.get('digest')}")
    if stamp.get("version") != version:
        raise DistUIError(f"{label}: UI stamp is for version {stamp.get('version')}, the dist is {version}")
    return digest


def check_wheel(wheel: Path) -> str:
    """The wheel's UI digest, after checking it carries a complete, stamped UI."""
    with zipfile.ZipFile(wheel) as archive:
        files = {
            info.filename[len(WHEEL_UI_PREFIX):]: archive.read(info)
            for info in archive.infolist()
            if info.filename.startswith(WHEEL_UI_PREFIX) and not info.is_dir()
        }
    return _check_ui(f"{wheel.name} {WHEEL_UI_PREFIX}", files, _wheel_version(wheel))


def check_sdist(sdist: Path) -> str:
    """The sdist's ``ui-bundle/`` digest, checked as the wheel's is.

    A wheel built later from this sdist packages the bundle only with a stamp
    for its version, so an sdist without one would rebuild into a wheel with no UI.
    """
    version = sdist.name[: -len(".tar.gz")].split("-")[-1]
    files = {}
    with tarfile.open(sdist) as archive:
        for member in archive.getmembers():
            # <name>-<version>/ui-bundle/<rel>
            parts = member.name.split("/", 2)
            if len(parts) == 3 and parts[1] == SDIST_UI_DIR and member.isfile():
                extracted = archive.extractfile(member)
                files[parts[2]] = extracted.read() if extracted else b""
    return _check_ui(f"{sdist.name} {SDIST_UI_DIR}/", files, version)


def check_dist(dist: Path) -> str:
    wheels = sorted(dist.glob("*.whl"))
    sdists = sorted(dist.glob("*.tar.gz"))
    if len(wheels) != 1 or len(sdists) != 1:
        raise DistUIError(
            f"expected one wheel and one sdist in {dist}, found {len(wheels)} and {len(sdists)}"
        )
    sdist_digest = check_sdist(sdists[0])
    wheel_digest = check_wheel(wheels[0])
    if sdist_digest != wheel_digest:
        raise DistUIError(f"the sdist's UI ({sdist_digest}) is not the wheel's ({wheel_digest})")
    return wheel_digest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("dist", type=Path, help="directory holding the built wheel and sdist")
    parser.add_argument("--expect", metavar="DIGEST",
                        help="also fail unless the UI digest is this one (release leg 2)")
    args = parser.parse_args(argv)
    try:
        digest = check_dist(args.dist)
        if args.expect and digest != args.expect:
            raise DistUIError(f"UI digest {digest} is not the expected {args.expect}")
    except DistUIError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(digest)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
