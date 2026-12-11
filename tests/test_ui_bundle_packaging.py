"""The control UI that release distributions carry (issue 798).

Four pieces, each tested at its own seam:

- ``setup.py`` packages ``ui-bundle/`` only when it was built for this version
  from this tree's ``web/``, and never keeps an earlier build's copy;
- ``ci/check_dist_ui.py`` accepts a complete wheel and sdist and names every miss;
- ``ci/build_ui_bundle.py``'s licence notice and allow-list, on a fake
  ``node_modules``, its check that the hook saw all the code, and the
  environment it builds in;
- ``web/bundled-packages.js``, the vite hook naming what the bundle holds, run
  under Node.

The real build, wheel and install are checked end to end by hand in the run
that added them (docs/DEVELOPMENT.md "The control UI in release distributions").
"""

from __future__ import annotations

import importlib.util
import io
import json
import shutil
import subprocess
import sys
import tarfile
import types
import zipfile
from pathlib import Path

import pytest

from lmer_platform import ui_build
from tests.conftest import node_binary, require_node_toolchain

REPO_ROOT = Path(__file__).resolve().parent.parent
CI = REPO_ROOT / "ci"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check_dist_ui = _load("check_dist_ui", CI / "check_dist_ui.py")


@pytest.fixture
def build_ui_bundle(monkeypatch):
    # The build script imports its sibling by name; give it this same module.
    monkeypatch.setitem(sys.modules, "check_dist_ui", check_dist_ui)
    return _load("build_ui_bundle_test", CI / "build_ui_bundle.py")


@pytest.fixture
def setup_mod(monkeypatch):
    """``setup.py`` loaded with a stand-in setuptools, as test_resources_packaging does."""
    fake_setuptools = types.ModuleType("setuptools")
    fake_setuptools.setup = lambda **_kwargs: None
    fake_command = types.ModuleType("setuptools.command")
    fake_build_py_mod = types.ModuleType("setuptools.command.build_py")

    class _FakeBuildPy:
        def run(self) -> None:
            pass

    fake_build_py_mod.build_py = _FakeBuildPy
    fake_command.build_py = fake_build_py_mod
    fake_sdist_mod = types.ModuleType("setuptools.command.sdist")
    fake_sdist_mod.sdist = type("_FakeSdist", (), {})
    fake_command.sdist = fake_sdist_mod
    fake_setuptools.command = fake_command
    monkeypatch.setitem(sys.modules, "setuptools", fake_setuptools)
    monkeypatch.setitem(sys.modules, "setuptools.command", fake_command)
    monkeypatch.setitem(sys.modules, "setuptools.command.build_py", fake_build_py_mod)
    monkeypatch.setitem(sys.modules, "setuptools.command.sdist", fake_sdist_mod)
    return _load("lmer_setup_ui_test", REPO_ROOT / "setup.py")


def make_bundle(root: Path, version: str = "1.2.3", *, stamp: bool = True,
                web: Path | None = None, marker: str = "1") -> Path:
    """A built bundle in ``root/ui-bundle``; stamped with *web*'s sources digest when given."""
    bundle = root / "ui-bundle"
    if bundle.exists():
        shutil.rmtree(bundle)
    # setup.py takes the digests from the tree it builds, as an sdist ships them.
    (root / "ci").mkdir(parents=True, exist_ok=True)
    shutil.copy(CI / "check_dist_ui.py", root / "ci" / "check_dist_ui.py")
    (bundle / "assets").mkdir(parents=True)
    (bundle / "index.html").write_text("<!doctype html>", encoding="utf-8")
    (bundle / "assets" / "app.js").write_text(f"console.log({marker})", encoding="utf-8")
    (bundle / check_dist_ui.NOTICE_NAME).write_text("notices", encoding="utf-8")
    if stamp:
        record = {"version": version, "digest": check_dist_ui.dir_digest(bundle)}
        if web is not None:
            record["web"] = check_dist_ui.web_sources_digest(web)
        (bundle / check_dist_ui.STAMP_NAME).write_text(json.dumps(record), encoding="utf-8")
    return bundle


def make_checkout(root: Path) -> Path:
    """A tree with UI sources, build output in them included; returns ``web/``."""
    web = root / "web"
    (web / "src").mkdir(parents=True)
    (web / "src" / "App.vue").write_text("<template>one</template>", encoding="utf-8")
    (web / "node_modules" / "vue").mkdir(parents=True)
    (web / "node_modules" / "vue" / "index.js").write_text("vue", encoding="utf-8")
    (web / "dist").mkdir()
    (web / "dist" / "index.html").write_text("old build", encoding="utf-8")
    return web


def packaged(build_lib: Path) -> Path:
    return build_lib / "lmer_resources" / "ui"


# --- setup.py ---------------------------------------------------------------


def test_a_bundle_for_this_version_is_packaged(setup_mod, tmp_path):
    make_bundle(tmp_path, "1.2.3")
    build_lib = tmp_path / "build_lib"

    assert setup_mod._copy_ui_bundle(tmp_path, build_lib, "1.2.3") is True
    ui = packaged(build_lib)
    assert (ui / "index.html").is_file()
    assert (ui / "assets" / "app.js").is_file()
    assert (ui / check_dist_ui.NOTICE_NAME).is_file()
    assert (ui / check_dist_ui.STAMP_NAME).is_file()


def test_a_bundle_for_another_version_is_not_packaged(setup_mod, tmp_path, capsys):
    make_bundle(tmp_path, "1.2.2")
    build_lib = tmp_path / "build_lib"

    assert setup_mod._copy_ui_bundle(tmp_path, build_lib, "1.2.3") is False
    assert not packaged(build_lib).exists()
    assert "'1.2.2'" in capsys.readouterr().out


@pytest.mark.parametrize("damage", ["no-bundle", "no-stamp", "bad-stamp", "no-index", "tampered"])
def test_an_incomplete_bundle_is_not_packaged(setup_mod, tmp_path, damage):
    if damage != "no-bundle":
        bundle = make_bundle(tmp_path, "1.2.3", stamp=damage != "no-stamp")
        if damage == "bad-stamp":
            (bundle / check_dist_ui.STAMP_NAME).write_text("[1,", encoding="utf-8")
        if damage == "no-index":
            (bundle / "index.html").unlink()
        if damage == "tampered":
            (bundle / "assets" / "app.js").write_text("console.log(2)", encoding="utf-8")
    build_lib = tmp_path / "build_lib"

    assert setup_mod._copy_ui_bundle(tmp_path, build_lib, "1.2.3") is False
    assert not packaged(build_lib).exists()


def test_a_checkout_packages_a_bundle_built_from_its_own_web(setup_mod, tmp_path):
    web = make_checkout(tmp_path)
    make_bundle(tmp_path, "1.2.3", web=web)

    assert setup_mod._copy_ui_bundle(tmp_path, tmp_path / "build_lib", "1.2.3") is True


def test_build_output_in_web_is_not_part_of_its_sources(setup_mod, tmp_path):
    """npm ci, a dev build and the test suite's lock in web/ do not make the bundle stale."""
    web = make_checkout(tmp_path)
    make_bundle(tmp_path, "1.2.3", web=web)
    (web / "node_modules" / "vue" / "index.js").write_text("vue 2", encoding="utf-8")
    (web / "dist" / "index.html").write_text("newer build", encoding="utf-8")
    (web / ".test-deps.lock").write_text("", encoding="utf-8")

    assert setup_mod._copy_ui_bundle(tmp_path, tmp_path / "build_lib", "1.2.3") is True


@pytest.mark.parametrize("change", ["edit", "add", "unstamped"])
def test_route_1_a_bundle_from_other_sources_is_not_packaged(setup_mod, tmp_path, capsys,
                                                              change):
    """Review route 1: build the bundle, change or pull web/, install the checkout."""
    web = make_checkout(tmp_path)
    make_bundle(tmp_path, "1.2.3", web=None if change == "unstamped" else web)
    if change == "edit":
        (web / "src" / "App.vue").write_text("<template>two</template>", encoding="utf-8")
    if change == "add":
        (web / "src" / "New.vue").write_text("<template/>", encoding="utf-8")
    build_lib = tmp_path / "build_lib"

    assert setup_mod._copy_ui_bundle(tmp_path, build_lib, "1.2.3") is False
    assert not packaged(build_lib).exists()
    assert "built from other web/ sources than this tree's" in capsys.readouterr().out


def test_route_2_a_reused_build_dir_drops_the_ui_with_the_bundle(setup_mod, tmp_path):
    """Review route 2: setuptools reuses build/lib; deleting ui-bundle/ must be enough."""
    make_bundle(tmp_path, "1.2.3")
    build_lib = tmp_path / "build_lib"
    assert setup_mod._copy_ui_bundle(tmp_path, build_lib, "1.2.3") is True

    shutil.rmtree(tmp_path / "ui-bundle")

    assert setup_mod._copy_ui_bundle(tmp_path, build_lib, "1.2.3") is False
    assert not packaged(build_lib).exists()


def test_a_refused_bundle_clears_the_build_dirs_earlier_copy(setup_mod, tmp_path):
    make_bundle(tmp_path, "1.2.3")
    build_lib = tmp_path / "build_lib"
    assert setup_mod._copy_ui_bundle(tmp_path, build_lib, "1.2.3") is True

    assert setup_mod._copy_ui_bundle(tmp_path, build_lib, "1.2.4") is False
    assert not packaged(build_lib).exists()


def test_an_accepted_bundle_replaces_the_earlier_copy(setup_mod, tmp_path):
    make_bundle(tmp_path, "1.2.3")
    build_lib = tmp_path / "build_lib"
    assert setup_mod._copy_ui_bundle(tmp_path, build_lib, "1.2.3") is True
    (packaged(build_lib) / "assets" / "gone.js").write_text("stale", encoding="utf-8")
    make_bundle(tmp_path, "1.2.3", marker="2")

    assert setup_mod._copy_ui_bundle(tmp_path, build_lib, "1.2.3") is True
    assert not (packaged(build_lib) / "assets" / "gone.js").exists()
    assert (packaged(build_lib) / "assets" / "app.js").read_text() == "console.log(2)"


def test_the_sdist_leaves_out_a_bundle_from_other_sources(setup_mod, tmp_path, capsys):
    """A wheel built from the sdist has no web/ to check against, so the sdist checks."""
    web = make_checkout(tmp_path)
    make_bundle(tmp_path, "1.2.3", web=web)
    release_tree = tmp_path / "lmer-1.2.3"
    shutil.copytree(tmp_path / "ui-bundle", release_tree / "ui-bundle")

    setup_mod._prune_refused_bundle(tmp_path, release_tree, "1.2.3")
    assert (release_tree / "ui-bundle" / "index.html").is_file()

    (web / "src" / "App.vue").write_text("<template>two</template>", encoding="utf-8")
    setup_mod._prune_refused_bundle(tmp_path, release_tree, "1.2.3")
    assert not (release_tree / "ui-bundle").exists()
    assert "leaving ui-bundle/ out of the sdist" in capsys.readouterr().out


def test_a_wheel_from_the_sdist_takes_the_stamp_as_is(setup_mod, tmp_path):
    """An sdist carries no web/: version and digest are all there is to check."""
    make_bundle(tmp_path, "1.2.3", web=make_checkout(tmp_path / "elsewhere"))

    assert not (tmp_path / "web").exists()
    assert setup_mod._copy_ui_bundle(tmp_path, tmp_path / "build_lib", "1.2.3") is True


def test_build_py_packages_the_bundle_with_the_distribution_version(setup_mod, tmp_path,
                                                                   monkeypatch):
    calls = []
    monkeypatch.setattr(setup_mod, "_copy_resources", lambda *a: None)
    monkeypatch.setattr(setup_mod, "_copy_ui_bundle", lambda *a: calls.append(a))
    command = setup_mod.BuildPyWithResources()
    command.editable_mode = False
    command.build_lib = str(tmp_path)
    command.distribution = types.SimpleNamespace(get_version=lambda: "9.9.9")

    command.run()

    assert calls == [(REPO_ROOT, tmp_path, "9.9.9")]


def test_an_editable_install_packages_no_bundle(setup_mod, tmp_path, monkeypatch):
    monkeypatch.setattr(setup_mod, "_copy_ui_bundle",
                        lambda *a: pytest.fail("editable install packaged the UI"))
    command = setup_mod.BuildPyWithResources()
    command.editable_mode = True
    command.run()


def test_the_sdist_grafts_the_bundle_and_ships_its_checker():
    lines = (REPO_ROOT / "MANIFEST.in").read_text(encoding="utf-8").splitlines()
    assert "graft ui-bundle" in lines
    assert "include ci/check_dist_ui.py" in lines


def test_the_bundle_is_never_committed_or_sent_to_an_image_build():
    for ignore in (".gitignore", ".dockerignore"):
        lines = (REPO_ROOT / ignore).read_text(encoding="utf-8").splitlines()
        assert "ui-bundle/" in lines, ignore


# --- ci/check_dist_ui.py ----------------------------------------------------


def _ui_files(bundle: Path) -> dict[str, bytes]:
    return {p.relative_to(bundle).as_posix(): p.read_bytes()
            for p in sorted(bundle.rglob("*")) if p.is_file()}


def make_dist(root: Path, version: str = "1.2.3", *, stamp_version: str | None = None,
              wheel_drop: str | None = None, sdist_drop: str | None = None,
              wheel_tamper: bool = False, sdist_tamper: bool = False,
              empty_notice: bool = False, sdist_other: bool = False) -> Path:
    bundle = make_bundle(root / "src", stamp_version or version)
    if empty_notice:
        (bundle / check_dist_ui.NOTICE_NAME).write_text("  \n", encoding="utf-8")
        make_stamp = json.loads((bundle / check_dist_ui.STAMP_NAME).read_text())
        make_stamp["digest"] = check_dist_ui.dir_digest(bundle)
        (bundle / check_dist_ui.STAMP_NAME).write_text(json.dumps(make_stamp))
    wheel_files = _ui_files(bundle)
    sdist_files = _ui_files(make_bundle(root / "other", version, marker="2")) if sdist_other \
        else dict(wheel_files)
    for files, drop, tamper in ((wheel_files, wheel_drop, wheel_tamper),
                                (sdist_files, sdist_drop, sdist_tamper)):
        files.pop(drop, None)
        if tamper:
            files["assets/app.js"] += b"//"
    dist = root / "dist"
    dist.mkdir()
    with zipfile.ZipFile(dist / f"lmer-{version}-py3-none-any.whl", "w") as wheel:
        wheel.writestr("lmer_cli/__init__.py", "")
        for rel, data in wheel_files.items():
            wheel.writestr(f"lmer_resources/ui/{rel}", data)
    with tarfile.open(dist / f"lmer-{version}.tar.gz", "w:gz") as sdist:
        members = {"pyproject.toml": b"x", **{f"ui-bundle/{k}": v for k, v in sdist_files.items()}}
        for name, data in members.items():
            info = tarfile.TarInfo(f"lmer-{version}/{name}")
            info.size = len(data)
            sdist.addfile(info, io.BytesIO(data))
    return dist


def test_a_complete_dist_passes_and_prints_the_digest(tmp_path, capsys):
    dist = make_dist(tmp_path)
    expected = check_dist_ui.dir_digest(tmp_path / "src" / "ui-bundle")

    assert check_dist_ui.main([str(dist)]) == 0
    assert capsys.readouterr().out.strip() == expected


WHEEL = "lmer-1.2.3-py3-none-any.whl lmer_resources/ui/"
SDIST = "lmer-1.2.3.tar.gz ui-bundle/"


@pytest.mark.parametrize("kwargs, message", [
    ({"wheel_drop": "index.html"}, f"{WHEEL} has no index.html"),
    ({"wheel_drop": "THIRD-PARTY-LICENSES.txt"}, f"{WHEEL} has no THIRD-PARTY-LICENSES.txt"),
    ({"wheel_drop": "lmer-ui-bundle.json"}, f"{WHEEL} has no lmer-ui-bundle.json"),
    ({"wheel_tamper": True}, f"{WHEEL}: UI digest"),
    ({"sdist_drop": "index.html"}, f"{SDIST} has no index.html"),
    ({"sdist_drop": "THIRD-PARTY-LICENSES.txt"}, f"{SDIST} has no THIRD-PARTY-LICENSES.txt"),
    ({"sdist_drop": "lmer-ui-bundle.json"}, f"{SDIST} has no lmer-ui-bundle.json"),
    ({"sdist_tamper": True}, f"{SDIST}: UI digest"),
    ({"stamp_version": "1.2.2"}, "UI stamp is for version 1.2.2, the dist is 1.2.3"),
    ({"empty_notice": True}, "THIRD-PARTY-LICENSES.txt is empty"),
    ({"sdist_other": True}, "is not the wheel's"),
])
def test_each_miss_fails_and_says_which(tmp_path, capsys, kwargs, message):
    dist = make_dist(tmp_path, **kwargs)

    assert check_dist_ui.main([str(dist)]) == 1
    assert message in capsys.readouterr().err


def test_expect_fails_on_any_other_digest(tmp_path, capsys):
    dist = make_dist(tmp_path)
    digest = check_dist_ui.dir_digest(tmp_path / "src" / "ui-bundle")

    assert check_dist_ui.main([str(dist), "--expect", digest]) == 0
    assert check_dist_ui.main([str(dist), "--expect", "0" * 64]) == 1
    assert f"UI digest {digest} is not the expected {'0' * 64}" in capsys.readouterr().err


def test_a_dist_without_exactly_one_wheel_and_sdist_fails(tmp_path, capsys):
    (tmp_path / "dist").mkdir()
    assert check_dist_ui.main([str(tmp_path / "dist")]) == 1
    assert "found 0 and 0" in capsys.readouterr().err


def test_the_digest_is_the_runtime_fingerprint(tmp_path):
    """One definition of "the same UI": the stamp's digest is what the daemon hashes."""
    bundle = make_bundle(tmp_path, stamp=False)
    assert check_dist_ui.dir_digest(bundle) == ui_build.bundle_fingerprint(bundle)


# --- ci/build_ui_bundle.py: the licence notice ------------------------------


ALLOW = {
    "licences": {"MIT", "ISC"},
    "elections": {"e@0.1.0": {"expression": "MIT OR GPL-3.0", "licence": "MIT",
                              "note": "source at the repo"}},
    "overrides": {"bare@1.0.0": {"licence": "MIT", "reason": "its LICENSE file"}},
}


def make_package(web: Path, rel: str, name: str, version: str, licence,
                 files=("LICENSE",), repository="https://example.com/repo.git") -> None:
    pkg = web / rel
    pkg.mkdir(parents=True)
    meta = {"name": name, "version": version}
    if licence is not None:
        meta["license"] = licence
    if repository:
        meta["repository"] = {"type": "git", "url": repository}
    (pkg / "package.json").write_text(json.dumps(meta), encoding="utf-8")
    for filename in files:
        (pkg / filename).write_text(f"{name} {filename} text", encoding="utf-8")


def test_the_notice_lists_each_package_with_its_licence_text(build_ui_bundle, tmp_path):
    make_package(tmp_path, "node_modules/a", "a", "1.0.0", "MIT", files=("LICENSE-MIT.txt",))
    make_package(tmp_path, "node_modules/b", "b", "2.0.0", "ISC", files=("licence", "COPYING"))

    notice = build_ui_bundle.licence_notice(["node_modules/b", "node_modules/a"], tmp_path, ALLOW)

    assert notice.index("a 1.0.0") < notice.index("b 2.0.0")
    assert "Licence: MIT\nSource: https://example.com/repo.git" in notice
    assert "--- LICENSE-MIT.txt ---\na LICENSE-MIT.txt text" in notice
    assert "--- COPYING ---" in notice and "--- licence ---" in notice


def test_an_election_is_recorded_with_its_note(build_ui_bundle, tmp_path):
    make_package(tmp_path, "node_modules/e", "e", "0.1.0", "MIT OR GPL-3.0")

    notice = build_ui_bundle.licence_notice(["node_modules/e"], tmp_path, ALLOW)

    assert "Licence: MIT (elected from 'MIT OR GPL-3.0')" in notice
    assert "Note: source at the repo" in notice


def test_an_election_belongs_to_its_package_alone(build_ui_bundle, tmp_path):
    """Another package declaring the same expression gets no election from it."""
    make_package(tmp_path, "node_modules/e", "e", "0.1.0", "MIT OR GPL-3.0")
    make_package(tmp_path, "node_modules/f", "f", "1.0.0", "MIT OR GPL-3.0")

    with pytest.raises(build_ui_bundle.BundleError) as raised:
        build_ui_bundle.licence_notice(["node_modules/e", "node_modules/f"], tmp_path, ALLOW)

    message = str(raised.value)
    assert ("f@1.0.0: licence 'MIT OR GPL-3.0' is not on the allow-list "
            "and the package has no election") in message
    assert "e@" not in message


def test_an_election_lapses_with_a_new_version(build_ui_bundle, tmp_path):
    make_package(tmp_path, "node_modules/e", "e", "0.1.1", "MIT OR GPL-3.0")

    with pytest.raises(build_ui_bundle.BundleError, match="e@0.1.1: .* has no election"):
        build_ui_bundle.licence_notice(["node_modules/e"], tmp_path, ALLOW)


def test_an_election_holds_only_for_its_expression(build_ui_bundle, tmp_path):
    make_package(tmp_path, "node_modules/e", "e", "0.1.0", "MIT OR AGPL-3.0")

    with pytest.raises(build_ui_bundle.BundleError) as raised:
        build_ui_bundle.licence_notice(["node_modules/e"], tmp_path, ALLOW)

    assert ("e@0.1.0: its election is for 'MIT OR GPL-3.0', it declares 'MIT OR AGPL-3.0'"
            in str(raised.value))


def test_an_election_carries_its_source_and_copyright_lines(build_ui_bundle, tmp_path):
    allow = {**ALLOW, "elections": {"e@0.1.0": {
        "expression": "MIT OR GPL-3.0", "licence": "MIT",
        "source": "https://example.com/e/tree/0.1.0",
        "copyright": ["Copyright (c) 2017 E authors."]}}}
    make_package(tmp_path, "node_modules/e", "e", "0.1.0", "MIT OR GPL-3.0")

    notice = build_ui_bundle.licence_notice(["node_modules/e"], tmp_path, allow)

    assert "Source: https://example.com/e/tree/0.1.0\n" in notice
    assert "example.com/repo.git" not in notice
    assert "Copyright notice: Copyright (c) 2017 E authors." in notice


def test_notice_files_are_copied_with_the_licence(build_ui_bundle, tmp_path):
    """es-toolkit's NOTICE carries Lodash's copyright, which its compat code needs."""
    make_package(tmp_path, "node_modules/n", "n", "1.0.0", "MIT",
                 files=("LICENSE", "NOTICE", "NOTICE.md"))

    notice = build_ui_bundle.licence_notice(["node_modules/n"], tmp_path, ALLOW)

    assert "--- LICENSE ---\nn LICENSE text" in notice
    assert "--- NOTICE ---\nn NOTICE text" in notice
    assert "--- NOTICE.md ---\nn NOTICE.md text" in notice


def test_a_notice_alone_is_not_a_licence_file(build_ui_bundle, tmp_path):
    make_package(tmp_path, "node_modules/m", "m", "1.0.0", "MIT", files=("NOTICE.md",))

    with pytest.raises(build_ui_bundle.BundleError, match="m@1.0.0: ships no licence file"):
        build_ui_bundle.licence_notice(["node_modules/m"], tmp_path, ALLOW)


def test_code_is_never_read_as_a_licence_or_notice(build_ui_bundle, tmp_path):
    """cytoscape ships license-update.mjs, a build script, beside its LICENSE;
    any other extension is a licence text and is never dropped."""
    shown = ("LICENSE", "LICENSE-MPL", "copying.markdown", "licence.txt", "LICENSE.BSD",
             "COPYING.LESSER", "LICENSE.Apache-2.0", "NOTICE.rst")
    hidden = ("license-update.mjs", "LICENSE.js", "license.cjs", "NOTICE.wasm")
    make_package(tmp_path, "node_modules/c", "c", "1.0.0", "MIT", files=shown + hidden)

    notice = build_ui_bundle.licence_notice(["node_modules/c"], tmp_path, ALLOW)

    for name in shown:
        assert f"--- {name} ---\nc {name} text" in notice
    for name in hidden:
        assert name not in notice


def test_a_licence_file_with_another_extension_counts(build_ui_bundle, tmp_path):
    make_package(tmp_path, "node_modules/b", "b", "1.0.0", "MIT", files=("LICENSE.BSD",))

    notice = build_ui_bundle.licence_notice(["node_modules/b"], tmp_path, ALLOW)

    assert "--- LICENSE.BSD ---" in notice


def test_a_licence_file_that_is_code_does_not_count(build_ui_bundle, tmp_path):
    make_package(tmp_path, "node_modules/c", "c", "1.0.0", "MIT", files=("license-update.mjs",))

    with pytest.raises(build_ui_bundle.BundleError, match="c@1.0.0: ships no licence file"):
        build_ui_bundle.licence_notice(["node_modules/c"], tmp_path, ALLOW)


def test_an_override_is_keyed_by_name_and_version(build_ui_bundle, tmp_path):
    make_package(tmp_path, "node_modules/bare", "bare", "1.0.0", None)
    make_package(tmp_path, "node_modules/x/node_modules/bare", "bare", "1.0.1", None)

    with pytest.raises(build_ui_bundle.BundleError) as raised:
        build_ui_bundle.licence_notice(
            ["node_modules/bare", "node_modules/x/node_modules/bare"], tmp_path, ALLOW)

    assert "bare@1.0.1: declares no licence and has no override" in str(raised.value)
    assert "bare@1.0.0" not in str(raised.value)


def test_every_problem_is_named_at_once(build_ui_bundle, tmp_path):
    make_package(tmp_path, "node_modules/gpl", "gpl", "1.0.0", "GPL-3.0-only")
    make_package(tmp_path, "node_modules/nofile", "nofile", "1.0.0", "MIT", files=())
    make_package(tmp_path, "node_modules/ok", "ok", "1.0.0", "MIT")

    with pytest.raises(build_ui_bundle.BundleError) as raised:
        build_ui_bundle.licence_notice(
            ["node_modules/gpl", "node_modules/nofile", "node_modules/ok", "node_modules/gone"],
            tmp_path, ALLOW)

    message = str(raised.value)
    assert ("gpl@1.0.0: licence 'GPL-3.0-only' is not on the allow-list "
            "and the package has no election") in message
    assert "nofile@1.0.0: ships no licence file" in message
    assert "node_modules/gone: unreadable package.json" in message
    assert "ok@" not in message


def test_the_same_version_twice_is_listed_once(build_ui_bundle, tmp_path):
    make_package(tmp_path, "node_modules/a", "a", "1.0.0", "MIT")
    make_package(tmp_path, "node_modules/x/node_modules/a", "a", "1.0.0", "MIT")

    notice = build_ui_bundle.licence_notice(
        ["node_modules/a", "node_modules/x/node_modules/a"], tmp_path, ALLOW)

    assert notice.count("a 1.0.0") == 1


def test_the_repo_allowlist_holds_the_agreed_elections(build_ui_bundle):
    allow = build_ui_bundle.load_allowlist()
    elections = allow["elections"]

    assert set(elections) == {"dompurify@3.4.17", "elkjs@0.12.2"}
    assert elections["dompurify@3.4.17"]["expression"] == "(MPL-2.0 OR Apache-2.0)"
    assert elections["dompurify@3.4.17"]["licence"] == "Apache-2.0"
    elk = elections["elkjs@0.12.2"]
    assert (elk["expression"], elk["licence"]) == ("EPL-2.0 OR GPL-3.0-or-later", "EPL-2.0")
    assert "https://github.com/kieler/elkjs/tree/0.12.2" in elk["source"]
    assert "https://github.com/eclipse/elk/tree/v0.12.2" in elk["source"]
    assert any("Kiel University" in line for line in elk["copyright"])
    assert "not shipped" in elk["note"]
    assert set(allow["overrides"]) == {"khroma@2.1.0"}
    assert not {"GPL-3.0-only", "GPL-3.0-or-later", "EPL-2.0"} & allow["licences"]


def test_each_election_and_override_names_the_locked_version(build_ui_bundle):
    """A bump in web/package-lock.json must bring its allow-list entry along."""
    lock = json.loads((REPO_ROOT / "web" / "package-lock.json").read_text(encoding="utf-8"))
    locked = {(rel.rsplit("node_modules/", 1)[-1], meta.get("version"))
              for rel, meta in lock["packages"].items() if rel}
    allow = build_ui_bundle.load_allowlist()

    for key in [*allow["elections"], *allow["overrides"]]:
        name, _, version = key.rpartition("@")
        assert (name, version) in locked, f"{key} is not in web/package-lock.json"


# --- ci/build_ui_bundle.py: what the hook saw, and the build environment ----


def write_report(path: Path, packages=(), unknown=(), chunks=(), workers=()) -> Path:
    path.write_text(json.dumps({"packages": list(packages), "unknown_virtual": list(unknown),
                                "workers": list(workers), "chunks": list(chunks)}),
                    encoding="utf-8")
    return path


def test_the_report_gives_the_packages_when_the_hook_saw_all_the_code(build_ui_bundle,
                                                                      tmp_path):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "assets" / "app.js").write_text("x", encoding="utf-8")
    (dist / "assets" / "app.css").write_text("x", encoding="utf-8")
    report = write_report(tmp_path / "r.json", ["node_modules/vue"], chunks=["assets/app.js"])

    assert build_ui_bundle.read_bundle_report(report, dist) == ["node_modules/vue"]


def test_code_the_hook_did_not_see_fails_the_build(build_ui_bundle, tmp_path):
    """A web worker is bundled by a build the hook does not run in."""
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "assets" / "app.js").write_text("x", encoding="utf-8")
    (dist / "assets" / "worker-abc.js").write_text("x", encoding="utf-8")
    report = write_report(tmp_path / "r.json", chunks=["assets/app.js"],
                          unknown=["\0some-plugin:helper"])

    with pytest.raises(build_ui_bundle.BundleError) as raised:
        build_ui_bundle.read_bundle_report(report, dist)

    message = str(raised.value)
    assert "assets/worker-abc.js is code the licence hook did not see" in message
    assert "virtual module '\\x00some-plugin:helper' is credited to no package" in message


def test_an_inline_worker_fails_the_build(build_ui_bundle, tmp_path):
    """An inline worker emits no file, so only the report's worker list shows it."""
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "assets" / "app.js").write_text("x", encoding="utf-8")
    report = write_report(tmp_path / "r.json", chunks=["assets/app.js"],
                          workers=["/w/web/src/w.js?worker&inline"])

    with pytest.raises(build_ui_bundle.BundleError) as raised:
        build_ui_bundle.read_bundle_report(report, dist)

    assert ("/w/web/src/w.js?worker&inline is a web worker, bundled by a build the "
            "licence hook does not run in") in str(raised.value)


def test_a_missing_report_fails_the_build(build_ui_bundle, tmp_path):
    with pytest.raises(build_ui_bundle.BundleError, match="wrote no"):
        build_ui_bundle.read_bundle_report(tmp_path / "none.json", tmp_path)


def test_the_build_sees_only_allowed_variables_in_production_mode(build_ui_bundle, tmp_path):
    environ = {"PATH": "/usr/bin", "HOME": "/h", "HTTPS_PROXY": "http://proxy",
               "NODE_ENV": "development", "VITE_API": "x", "npm_config_registry": "y",
               "GITLAB_TOKEN": "z"}

    env = build_ui_bundle.build_env(environ, packages_out=tmp_path / "p.json")

    assert env == {"PATH": "/usr/bin", "HOME": "/h", "HTTPS_PROXY": "http://proxy",
                   "NODE_ENV": "production",
                   "LMER_UI_PACKAGES_OUT": str(tmp_path / "p.json")}


def test_print_digest_builds_nothing(build_ui_bundle, tmp_path, capsys, monkeypatch):
    bundle = make_bundle(tmp_path)
    monkeypatch.setattr(build_ui_bundle, "build", lambda *a: pytest.fail("built"))

    assert build_ui_bundle.main(["--print-digest", str(bundle)]) == 0
    assert capsys.readouterr().out.strip() == check_dist_ui.dir_digest(bundle)


# --- web/bundled-packages.js ------------------------------------------------


def _run_plugin_probe(script: str, env: dict | None = None) -> str:
    node = node_binary()
    if node is None:
        require_node_toolchain("web/bundled-packages.js runs under Node")
    result = subprocess.run(
        [str(node), "--input-type=module", "-e", script],
        cwd=REPO_ROOT / "web", capture_output=True, text=True, timeout=60,
        env={**(env or {}), "PATH": "/usr/bin:/bin"},
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_package_dir_names_the_innermost_package():
    out = _run_plugin_probe("""
import { packageDir } from './bundled-packages.js'
const ids = [
  '/b/web/node_modules/vue/dist/vue.js',
  '/b/web/node_modules/@vue/shared/dist/x.js?commonjs-proxy',
  '\\0/b/web/node_modules/a/node_modules/@s/b/index.js',
  '/b/web/src/App.vue',
  'C:\\\\b\\\\web\\\\node_modules\\\\d3-array\\\\src\\\\x.js',
]
console.log(JSON.stringify(ids.map(packageDir)))
""")
    assert json.loads(out) == [
        "node_modules/vue",
        "node_modules/@vue/shared",
        "node_modules/a/node_modules/@s/b",
        None,
        "node_modules/d3-array",
    ]


@pytest.mark.parametrize("configured", [False, True])
def test_the_plugin_writes_only_when_asked(tmp_path, configured):
    out = tmp_path / "packages.json"
    env = {"LMER_UI_PACKAGES_OUT": str(out)} if configured else {}
    _run_plugin_probe("""
import { bundledPackages } from './bundled-packages.js'
const bundle = {
  'app.js': { type: 'chunk', fileName: 'assets/app.js', modules: {
    '/w/node_modules/vue/x.js': {}, '/w/src/a.js': {},
    '\\0vite/preload-helper.js': {}, '\\0plugin-vue:export-helper': {},
    '\\0commonjsHelpers.js': {}, '\\0other:thing': {} } },
  'app.css': { type: 'asset', fileName: 'assets/app.css' },
  'm.js': { type: 'chunk', fileName: 'assets/m.js', modules: {
    '/w/node_modules/mermaid/m.js': {}, '/w/node_modules/vue/y.js': {},
    '/w/src/w.js?worker&inline': {}, '/w/node_modules/p/s.js?sharedworker': {},
    '/w/src/u.js?worker_file&type=module': {}, '/w/src/i.svg?inline': {},
    '/w/src/n.js?workers': {} } },
}
bundledPackages().generateBundle({}, bundle)
""", env)
    if configured:
        assert json.loads(out.read_text()) == {
            "packages": ["node_modules/@vitejs/plugin-vue", "node_modules/mermaid",
                         "node_modules/vite", "node_modules/vue"],
            "unknown_virtual": ["\0other:thing"],
            "workers": ["/w/node_modules/p/s.js?sharedworker", "/w/src/u.js?worker_file&type=module",
                        "/w/src/w.js?worker&inline"],
            "chunks": ["assets/app.js", "assets/m.js"],
        }
    else:
        assert not out.exists()


def test_vite_config_wires_the_plugin():
    config = (REPO_ROOT / "web" / "vite.config.js").read_text(encoding="utf-8")
    assert "import { bundledPackages } from './bundled-packages.js'" in config
    assert "bundledPackages()" in config


# --- docs/RELEASE-FLOW.md ---------------------------------------------------

class TestReleaseFlowDocUIBundle:
    """docs/RELEASE-FLOW.md says what the taskdef does (issue 798 review)."""

    DOC = " ".join((REPO_ROOT / "docs" / "RELEASE-FLOW.md").read_text(encoding="utf-8").split())

    def test_6a_tells_the_operator_to_wait_for_the_question(self):
        flat = self.DOC
        assert "approve `pypi` only after that question" in flat
        assert "polls until `Publish to PyPI` is waiting" in flat
        assert "`ci/check_dist_ui.py --expect <3a's digest>`" in flat

    def test_6a_says_a_declined_publish_aborts_and_a_re_dispatch_asks_again(self):
        assert "ends the release with `work release abort`" in self.DOC
        assert "read from the run's approvals" in self.DOC
        assert "checks that attempt's `dist` and asks again" in self.DOC
        assert "a re-dispatch of only `github-release` reuses the `dist`" in self.DOC
        assert ("this launch's follow-up finds it finished and `work release claim` "
                "refuses it") in self.DOC
        assert "A failed read of the approvals is not a decline" in self.DOC
        assert "derives an aborted release" not in self.DOC

    def test_both_resume_ladders_read_a_rejection_before_re_dispatching(self):
        assert "whose deployment the operator rejected (the run's approvals say so)" in self.DOC
        resume = " ".join((REPO_ROOT / "taskdef" / "release-resume.jinja2")
                          .read_text(encoding="utf-8").split())
        assert ("red at Publish to PyPI with a rejected deployment (the run's approvals, "
                "read successfully; a failed read is the fail-loudly path) → "
                "`work release abort` as declined, never a re-dispatch; otherwise red with "
                "refs current → re-dispatch") in resume

    def test_3a_names_what_is_skipped_and_why_the_mirror_setting_is_not_a_skip(self):
        flat = self.DOC
        assert "PNGs byte-identical to the same path under `web/public`" in flat
        assert "`leak_scan.public_mirror` does not: the wheel goes to public PyPI" in flat
