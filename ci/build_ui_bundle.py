#!/usr/bin/env python3
"""Build the control UI that release distributions carry (issue 798).

Run from the repository root, before `uv build`:

    uv run --frozen --no-dev python ci/build_ui_bundle.py

It fetches the same checksum-pinned Node that `lmer platform setup-ui` uses,
builds a temporary copy of `web/` with it, writes the third-party licence
notice, and installs the result into `ui-bundle/` with a stamp recording the
project version, the bundle digest and the digest of the `web/` sources it was
built from. `setup.py` packages `ui-bundle/` only for that version and those
sources, and `ci/check_dist_ui.py` checks the result. npm and vite see only
the environment in `BUILD_ENV_NAMES`, with `NODE_ENV=production`, so the
caller's environment cannot change the bytes. Nothing is written under
`~/.lmer`, `web/node_modules` or `web/dist`.

`--print-digest DIR` prints the digest of an existing bundle and builds
nothing. docs/DEVELOPMENT.md "The control UI in release distributions" has
the background, the licence allow-list included.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import tomllib
from pathlib import Path

from lmer_platform import store, ui_build

# ci/ is not a package; the digest lives in the stdlib-only sibling so both
# scripts compute the same one.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_dist_ui import (  # noqa: E402
    NOTICE_NAME, STAMP_NAME, WEB_NOT_SOURCES, dir_digest, web_sources_digest,
)

REPO = Path(__file__).resolve().parent.parent
DEFAULT_OUT = REPO / "ui-bundle"
ALLOWLIST = Path(__file__).resolve().parent / "ui-licence-allowlist.json"
ENV_PACKAGES_OUT = "LMER_UI_PACKAGES_OUT"
LICENCE_FILE = re.compile(r"^(licen[cs]e|copying)", re.IGNORECASE)
NOTICE_FILE = re.compile(r"^notice", re.IGNORECASE)
RULE = "-" * 72
#: What npm and vite inherit from the caller: what a fetch needs (proxies,
#: CAs) and nothing that configures the build itself.
BUILD_ENV_NAMES = (
    "PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "SYSTEMROOT",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE", "SSL_CERT_DIR",
)
#: Files a chunk can be emitted as; one the hook did not see as a chunk came
#: from a build it does not run in (a web worker's).
CODE_SUFFIXES = (".js", ".mjs", ".cjs", ".wasm")


class BundleError(RuntimeError):
    """The bundle cannot be built or fails the licence check."""


def project_version(repo: Path = REPO) -> str:
    with (repo / "pyproject.toml").open("rb") as handle:
        return tomllib.load(handle)["project"]["version"]


def load_allowlist(path: Path = ALLOWLIST) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    return {
        "licences": set(data["licences"]),
        "elections": data.get("elections", {}),
        "overrides": data.get("overrides", {}),
    }


def build_env(environ: dict | None = None, *, packages_out: Path) -> dict:
    """The whole environment npm and vite get: :data:`BUILD_ENV_NAMES` from
    *environ*, production mode, and the hook's output file."""
    environ = os.environ if environ is None else environ
    env = {name: environ[name] for name in BUILD_ENV_NAMES if name in environ}
    env["NODE_ENV"] = "production"
    env[ENV_PACKAGES_OUT] = str(packages_out)
    return env


def read_bundle_report(report_file: Path, dist: Path) -> list[str]:
    """The package dirs the hook credited, after checking it saw all the code.

    Fails on a virtual module no package is credited with, on a web worker
    (inline or not; its code is bundled where the hook does not run), and on a
    code file in *dist* that no chunk the hook saw accounts for.
    """
    if not report_file.is_file():
        raise BundleError(f"the build wrote no {report_file.name}; is the vite plugin wired?")
    report = json.loads(report_file.read_text(encoding="utf-8"))
    problems = [f"virtual module {name!r} is credited to no package (web/bundled-packages.js VIRTUAL_HELPERS)"
                for name in report.get("unknown_virtual", [])]
    problems += [f"{name} is a web worker, bundled by a build the licence hook does not run in"
                 for name in report.get("workers", [])]
    chunks = set(report.get("chunks", []))
    for path in sorted(dist.rglob("*")):
        rel = path.relative_to(dist).as_posix()
        if path.is_file() and path.suffix in CODE_SUFFIXES and rel not in chunks:
            problems.append(f"{rel} is code the licence hook did not see (a worker bundle?)")
    if problems:
        raise BundleError("the licence hook missed part of the bundle:\n" + "\n".join(f"  {p}" for p in problems))
    return report["packages"]


def _text_files(pkg: Path, pattern: re.Pattern) -> list[Path]:
    """*pkg*'s top-level files whose name *pattern* matches, except code
    (:data:`CODE_SUFFIXES`: cytoscape ships `license-update.mjs`). Any other
    extension is kept, so `LICENSE.BSD` or `NOTICE.rst` is never dropped."""
    return sorted(path for path in pkg.iterdir()
                  if path.is_file() and pattern.match(path.name)
                  and path.suffix.lower() not in CODE_SUFFIXES)


def _declared_licence(meta: dict) -> str | None:
    declared = meta.get("license")
    if isinstance(declared, dict):
        declared = declared.get("type")
    return declared if isinstance(declared, str) and declared.strip() else None


def _source(meta: dict) -> str | None:
    repo = meta.get("repository")
    if isinstance(repo, dict):
        repo = repo.get("url")
    return repo if isinstance(repo, str) and repo.strip() else None


def licence_notice(package_dirs: list[str], web_root: Path, allowlist: dict) -> str:
    """The notice text for *package_dirs*, or :class:`BundleError` naming every problem.

    A package passes when its declared licence (or, with none declared, the
    override for exactly that name and version) is on the allow-list, or when
    the allow-list holds an election for exactly that name and version, made
    for exactly that expression; and it ships at least one licence file.
    NOTICE files are copied along with the licence texts, but do not count as one.
    """
    problems: list[str] = []
    entries: dict[tuple[str, str], str] = {}
    for rel in package_dirs:
        pkg = web_root / rel
        try:
            meta = json.loads((pkg / "package.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            problems.append(f"{rel}: unreadable package.json ({exc})")
            continue
        name, version = meta.get("name") or rel.rsplit("node_modules/", 1)[-1], meta.get("version", "?")
        key = f"{name}@{version}"
        declared = _declared_licence(meta)
        override = allowlist["overrides"].get(key)
        if declared is None and override:
            declared = override["licence"]
        if declared is None:
            problems.append(f"{key}: declares no licence and has no override")
            continue
        election = None
        if declared not in allowlist["licences"]:
            election = allowlist["elections"].get(key)
            if election is None:
                problems.append(f"{key}: licence {declared!r} is not on the allow-list "
                                "and the package has no election")
                continue
            if election.get("expression") != declared:
                problems.append(f"{key}: its election is for {election.get('expression')!r}, "
                                f"it declares {declared!r}")
                continue
        used = election["licence"] if election else declared
        texts = _text_files(pkg, LICENCE_FILE)
        if not texts:
            problems.append(f"{key}: ships no licence file")
            continue
        if (name, version) in entries:
            continue
        lines = [RULE, f"{name} {version}"]
        lines.append(f"Licence: {used}" + (f" (elected from {declared!r})" if election else ""))
        if override and _declared_licence(meta) is None:
            lines.append(f"Licence read from: {override.get('reason', 'its licence file')}")
        source = (election or {}).get("source") or _source(meta)
        if source:
            lines.append(f"Source: {source}")
        for copyright_line in (election or {}).get("copyright", []):
            lines.append(f"Copyright notice: {copyright_line}")
        if election and election.get("note"):
            lines.append(f"Note: {election['note']}")
        for text in texts + _text_files(pkg, NOTICE_FILE):
            lines += ["", f"--- {text.name} ---", text.read_text(encoding="utf-8", errors="replace").rstrip()]
        entries[(name, version)] = "\n".join(lines)
    if problems:
        raise BundleError("licence check failed:\n" + "\n".join(f"  {p}" for p in problems))
    header = [
        "Third-party software in the lmer control UI",
        "",
        "This bundle carries code from the npm packages below. Each is listed with",
        "its version, the licence it is used under, where its source is, and its",
        "own licence text.",
        "",
    ]
    return "\n".join(header + [entries[key] for key in sorted(entries)]) + "\n"


def build(out: Path = DEFAULT_OUT, repo: Path = REPO) -> str:
    """Build, check and install the bundle into *out*; returns its digest."""
    version = project_version(repo)
    allowlist = load_allowlist()
    sources = web_sources_digest(repo / "web")
    with tempfile.TemporaryDirectory(prefix="lmer-ui-bundle-") as tmpdir:
        tmp = Path(tmpdir)
        web = tmp / "web"
        shutil.copytree(repo / "web", web, ignore=shutil.ignore_patterns(*WEB_NOT_SOURCES))
        packages_file = tmp / "bundled-packages.json"
        saved_platform_dir = store.PLATFORM_DIR
        try:
            store.PLATFORM_DIR = tmp / "platform"
            dist = ui_build.build_ui(ui_build.ensure_node(), web=web,
                                     env=build_env(packages_out=packages_file))
        except ui_build.UIBuildError as exc:
            raise BundleError(str(exc)) from exc
        finally:
            store.PLATFORM_DIR = saved_platform_dir
        package_dirs = read_bundle_report(packages_file, dist)
        notice = licence_notice(package_dirs, web, allowlist)

        staging = tmp / "bundle"
        shutil.copytree(dist, staging)
        (staging / NOTICE_NAME).write_text(notice, encoding="utf-8")
        digest = dir_digest(staging)
        stamp = {"version": version, "digest": digest, "web": sources, "node": ui_build.NODE_VERSION}
        (staging / STAMP_NAME).write_text(json.dumps(stamp, indent=1) + "\n", encoding="utf-8")

        if out.exists():
            shutil.rmtree(out)
        shutil.copytree(staging, out)
    return digest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="where to install the bundle")
    parser.add_argument("--print-digest", type=Path, metavar="DIR",
                        help="print the digest of an existing bundle and build nothing")
    args = parser.parse_args(argv)
    if args.print_digest:
        print(dir_digest(args.print_digest))
        return 0
    try:
        digest = build(args.out)
    except BundleError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(digest)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
