"""Source guards for the containerized platform (`Containerfile` `core` + `platform` addon, #150)."""

import os
from pathlib import Path
import re
import subprocess

import pytest

from lmer_platform import daemon, ui_build

REPO_ROOT = Path(__file__).parent.parent
CONTAINERFILE = REPO_ROOT / "Containerfile"
ADDONS_CONTAINERFILE = REPO_ROOT / "Containerfile.addons"
DOCKERIGNORE = REPO_ROOT / ".dockerignore"
ENTRYPOINT_SH = REPO_ROOT / "Ctl" / "container" / "platform-entrypoint.sh"


@pytest.fixture(scope="module")
def core_sections() -> tuple[str, str]:
    text = CONTAINERFILE.read_text(encoding="utf-8")
    core_os = text.split("FROM oraclelinux:9-slim-fips AS core-os")[1].split("FROM core-os AS core")[0]
    core = text.split("FROM core-os AS core")[1].split("FROM core-os AS base-os")[0]
    return core_os, core


@pytest.fixture(scope="module")
def platform_addon_text() -> str:
    text = ADDONS_CONTAINERFILE.read_text(encoding="utf-8")
    return text.split("# Addon: platform")[1]


# --- the toolchain the UI bundle is built with -------------------------------

def test_the_platform_builder_node_matches_the_pinned_toolchain(platform_addon_text):
    """A bundle built by another Node is not the artifact the pin describes."""
    match = re.search(
        r"^FROM\s+node:(?P<version>[0-9][0-9.]*)\s+AS\s+platform-builder\b",
        platform_addon_text,
        re.MULTILINE,
    )
    assert match, "no pinned `FROM node:<version> AS platform-builder` stage"
    assert f"v{match.group('version')}" == ui_build.NODE_VERSION, (
        "platform-builder Node and ui_build.NODE_VERSION diverged: "
        f"node:{match.group('version')} vs {ui_build.NODE_VERSION}"
    )
    assert "NODE_VERSION" in platform_addon_text, (
        "Containerfile.addons must note the literal tracks ui_build.NODE_VERSION"
    )


def test_the_ui_is_built_in_the_addon_and_not_copied_from_the_host(platform_addon_text):
    """web/dist is not committed (spec D10) and .dockerignore excludes it."""
    assert re.search(r"\bnpm\s+ci\b", platform_addon_text)
    assert re.search(r"\bnpm\s+run\s+build\b", platform_addon_text)
    assert not re.search(
        r"^COPY\s+(?!--from)[^\n]*web/dist", platform_addon_text, re.MULTILINE
    )


def test_the_dockerignore_keeps_web_sources_and_drops_retired_dockerfile():
    ignored = [
        entry
        for line in DOCKERIGNORE.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
        for entry in line.split()
    ]
    assert "web/node_modules/" in ignored
    assert "web/dist/" in ignored
    assert "Dockerfile.platform" not in ignored
    assert not any(entry.rstrip("/") == "web" for entry in ignored)


def test_platform_addon_defines_scratch_stage_and_copies_entrypoint(platform_addon_text):
    assert "COPY Ctl/container/platform-entrypoint.sh /opt/addons/platform/bin/entrypoint" in platform_addon_text
    assert "FROM scratch AS platform" in platform_addon_text
    assert "COPY --from=platform-builder /opt/addons/platform /" in platform_addon_text


# --- the entrypoint seam -----------------------------------------------------

def test_platform_entrypoint_is_executable_and_valid_posix_sh():
    assert ENTRYPOINT_SH.is_file()
    assert os.access(ENTRYPOINT_SH, os.X_OK)
    res = subprocess.run(["sh", "-n", str(ENTRYPOINT_SH)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_platform_entrypoint_wires_ui_install_mode_and_service_podman():
    text = ENTRYPOINT_SH.read_text(encoding="utf-8")
    assert f"{ui_build.ENV_UI_DIST}=" in text
    assert "/opt/addons/platform/ui" in text
    assert "LMER_INSTALL_MODE=" in text
    assert "installed" in text
    assert "LMER_CONTAINER_RUNTIME=podman" in text
    assert "CONTAINER_HOST=" in text
    assert 'exec /Agents/global/.venv/bin/lmer platform "$@"' in text
    # Verify `run` is a real subcommand in daemon's parser.
    parsed = daemon.build_arg_parser().parse_args(["run"])
    assert parsed.command == "run"


# --- the minimal `core` runtime stage ----------------------------------------

def test_core_stage_is_non_root_unprivileged_and_has_runtime_tools(core_sections):
    core_os, core = core_sections
    combined = core_os + "\n" + core
    collapsed = re.sub(r"\\\n\s*", " ", combined)

    assert "FROM core-os AS core" in CONTAINERFILE.read_text(encoding="utf-8")
    assert re.search(r"^USER\s+developer\s*$", core_os, re.MULTILINE)
    assert "NOPASSWD" not in combined
    assert "/etc/sudoers" not in combined
    assert "/usr/local/bin/gh" not in combined
    assert "/usr/local/bin/glab" not in combined
    assert re.search(r"\bgit\b", collapsed)
    assert re.search(r"\bprocps-ng\b", collapsed)
    core_os_commands = "\n".join(
        line for line in core_os.splitlines() if not line.lstrip().startswith("#")
    )
    assert "/home/developer/.lmer" in core
    assert "/home/developer/.lmer" not in core_os_commands

    for arg in ("BUILD_UID", "BUILD_GID"):
        assert re.search(rf"^ARG\s+{arg}=1000\s*$", core_os, re.MULTILINE)
    assert re.search(r"useradd[^\n]*\$BUILD_UID", collapsed)


def test_core_stage_bakes_build_provenance_and_pins_container_host(core_sections):
    core_os, core = core_sections
    assert "ENV CONTAINER_HOST=unix:///run/podman/podman.sock" in core_os
    assert re.search(r"^ARG\s+LMER_BUILD_COMMIT=", core, re.MULTILINE)
    assert re.search(r"^ENV\s+LMER_BUILD_COMMIT=", core, re.MULTILINE)
    assert "/Agents/global/BUILD_INFO" in core
