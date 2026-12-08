"""``lmer platform --container --release-channel next-release`` (#780).

The resolution is driven against a stand-in ``podman`` holding a fake registry
and local image store, so what is asserted is what a host's podman is asked to
pull, tag and run.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import socket
import sys
import tempfile

import pytest

from lmer_cli.addons import (
    DEFAULT_ADDON_REGISTRY,
    PULL_FAILURE_BACKOFF_SECONDS,
    addon_pull_failure_marker_path,
    addon_pull_in_backoff,
    addon_pull_marker_path,
    ensure_addons,
    record_addon_pull_failure,
)
from lmer_cli.build import DEFAULT_REGISTRY, _image_tag_for_version, next_release_sha
from lmer_platform import container_run, daemon
from lmer_platform.release_channel import (
    LOCAL_VERSION_LABEL,
    ReleaseChannelError,
    addon_sources,
    next_release_registry,
    resolve_release_channel,
)
from tests.conftest import strip_lmer_env

REPO_ROOT = Path(__file__).resolve().parent.parent
REGISTRY = "registry.example.com/team/lmer"
SHA = "1a2b3c4"
CORE_SOURCE = f"{REGISTRY}:next-release-core"

# Images live in JSON files: {ref: labels}. `pull` copies registry -> local,
# `tag` copies local -> local, `image inspect` answers from local, and every
# call is logged one JSON argv per line.
FAKE_PODMAN = r'''
import json, os, sys
from pathlib import Path

state = Path(os.environ["FAKE_PODMAN_STATE"])
args = sys.argv[1:]
with (state / "calls.jsonl").open("a") as log:
    log.write(json.dumps(args) + "\n")

def load(name):
    path = state / name
    return json.loads(path.read_text()) if path.exists() else {}

def save(name, data):
    (state / name).write_text(json.dumps(data))

local = load("local.json")
if args[:2] == ["image", "inspect"]:
    ref = args[2]
    if ref not in local:
        sys.stderr.write(f"Error: {ref}: image not known\n")
        sys.exit(125)
    print(json.dumps([{"Id": "x", "Labels": local[ref], "Config": {"Labels": local[ref]}}]))
elif args[:1] == ["pull"]:
    registry = load("registry.json")
    if args[1] not in registry:
        sys.stderr.write(f"Error: {args[1]}: manifest unknown\n")
        sys.exit(125)
    local[args[1]] = registry[args[1]]
    save("local.json", local)
elif args[:1] == ["tag"]:
    local[args[2]] = local[args[1]]
    save("local.json", local)
sys.exit(0)
'''


@pytest.fixture(autouse=True)
def _clean_lmer_env(monkeypatch):
    strip_lmer_env(monkeypatch)


@pytest.fixture(scope="module")
def runtime_socket():
    directory = Path(tempfile.mkdtemp(prefix="lmer-relch-sock-"))
    path = directory / "podman.sock"
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(str(path))
    try:
        yield path
    finally:
        srv.close()
        shutil.rmtree(directory, ignore_errors=True)


class _Podman:
    """A host with HOME, a socket and the stand-in podman first on PATH."""

    def __init__(self, tmp_path: Path, runtime_socket: Path, monkeypatch):
        self.home = tmp_path / "home"
        (self.home / ".lmer" / "platform").mkdir(parents=True)
        self.socket = runtime_socket
        self.state = tmp_path / "podman-state"
        self.state.mkdir()
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        script = bin_dir / "podman"
        script.write_text(f"#!{sys.executable}\n{FAKE_PODMAN}", encoding="utf-8")
        script.chmod(0o755)
        self.path = f"{bin_dir}:/usr/bin:/bin"
        # subprocess resolves `podman` from the process PATH, not host_env.
        monkeypatch.setenv("PATH", self.path)
        monkeypatch.setenv("FAKE_PODMAN_STATE", str(self.state))
        monkeypatch.setenv("HOME", str(self.home))

    def publish(self, ref: str, labels: dict[str, str] | None = None) -> None:
        self._put("registry.json", ref, labels or {})

    def cache(self, ref: str, labels: dict[str, str] | None = None) -> None:
        self._put("local.json", ref, labels or {})

    def publish_next_release(self, sha: str = SHA, label: str | None = None) -> None:
        self.publish(CORE_SOURCE, {LOCAL_VERSION_LABEL: f"g{sha}" if label is None else label})
        self.publish(f"{REGISTRY}/addons/platform:{sha}")
        self.publish(f"{DEFAULT_ADDON_REGISTRY}/service:latest")

    def _put(self, name: str, ref: str, labels: dict[str, str]) -> None:
        path = self.state / name
        data = json.loads(path.read_text()) if path.exists() else {}
        data[ref] = labels
        path.write_text(json.dumps(data))

    @property
    def calls(self) -> list[list[str]]:
        path = self.state / "calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    def verb_calls(self, verb: str) -> list[list[str]]:
        return [c for c in self.calls if c[:1] == [verb]]

    @property
    def run_argv(self) -> list[str]:
        runs = self.verb_calls("run")
        assert len(runs) == 1, self.calls
        return runs[0]

    def env(self, **extra: str) -> dict[str, str]:
        return {"HOME": str(self.home), "PATH": self.path, **extra}

    def launch(self, *args: str, env: dict[str, str] | None = None) -> int:
        return container_run.run_platform_container(
            ["--container", "--socket", str(self.socket), *args],
            host_env=self.env(**(env or {})),
        )


@pytest.fixture
def podman(tmp_path, runtime_socket, monkeypatch):
    return _Podman(tmp_path, runtime_socket, monkeypatch)


def _mount_sources(argv: list[str]) -> dict[str, str]:
    sources = {}
    for i, arg in enumerate(argv):
        if arg == "--mount":
            spec = dict(part.split("=", 1) for part in argv[i + 1].split(",") if "=" in part)
            sources[spec["destination"].rsplit("/", 1)[-1]] = spec["source"]
    return sources


# --- pure resolution -----------------------------------------------------------

def test_channel_flag_beats_env_and_release_is_the_default():
    assert resolve_release_channel(None, {}) == "release"
    assert resolve_release_channel(None, {"LMER_RELEASE_CHANNEL": " Next-Release "}) == "next-release"
    assert resolve_release_channel("release", {"LMER_RELEASE_CHANNEL": "next-release"}) == "release"
    with pytest.raises(ReleaseChannelError, match="LMER_RELEASE_CHANNEL 'nightly'"):
        resolve_release_channel(None, {"LMER_RELEASE_CHANNEL": "nightly"})


@pytest.mark.parametrize("value", [None, "", "  ", DEFAULT_REGISTRY, f"{DEFAULT_REGISTRY}/"])
def test_next_release_refuses_a_registry_that_has_no_next_release_images(value):
    env = {} if value is None else {"LMER_REGISTRY": value}
    with pytest.raises(ReleaseChannelError, match="LMER_REGISTRY") as exc:
        next_release_registry(env)
    assert exc.value.exit_code == 2


def test_next_release_registry_is_lmer_registry():
    assert next_release_registry({"LMER_REGISTRY": f" {REGISTRY}/ "}) == REGISTRY


def test_the_local_version_label_names_a_seven_digit_sha():
    assert next_release_sha(f"g{SHA}") == SHA
    for label in ("", SHA, "gXYZ1234", "g1a2b3", "0.14.0"):
        assert next_release_sha(label) is None
    # The package-version reading (#758) is the same parser.
    assert _image_tag_for_version(f"0.14.0+g{SHA}") == SHA
    assert _image_tag_for_version("0.14.0") == "0.14.0"


def test_versioned_addons_pin_to_the_gitlab_registry_and_floating_ones_stay_on_ghcr():
    tags, refs = addon_sources(["service", "platform"], SHA, REGISTRY, {})
    assert tags == {"service": "latest", "platform": SHA}
    assert refs == {
        "service": f"{DEFAULT_ADDON_REGISTRY}/service:latest",
        "platform": f"{REGISTRY}/addons/platform:{SHA}",
    }


def test_lmer_addon_registry_still_wins_for_every_addon():
    _, refs = addon_sources(
        ["service", "platform"], SHA, REGISTRY, {"LMER_ADDON_REGISTRY": "mirror.example.com/addons/"}
    )
    assert refs == {
        "service": "mirror.example.com/addons/service:latest",
        "platform": f"mirror.example.com/addons/platform:{SHA}",
    }


def test_the_core_stage_labels_the_stamp_it_verified():
    text = (REPO_ROOT / "Containerfile").read_text(encoding="utf-8")
    core = text[text.index("AS core\n") : text.index("AS base-os")]
    arg = core.index("ARG LMER_LOCAL_VERSION=")
    label = core.index(f'LABEL {LOCAL_VERSION_LABEL}="${{LMER_LOCAL_VERSION}}"')
    assert arg < label


# --- the launch, against the stand-in podman -------------------------------------

def test_next_release_pins_core_addon_and_sessions_to_one_commit(podman, monkeypatch, capsys):
    # As on a real next-release host: LMER_REGISTRY is in the process env too,
    # where the release-channel addon resolution would derive service from it.
    monkeypatch.setenv("LMER_REGISTRY", REGISTRY)
    podman.publish_next_release()
    podman.publish(f"{REGISTRY}-addon-service:latest")
    rc = podman.launch("--release-channel", "next-release", env={"LMER_REGISTRY": REGISTRY})
    assert rc == 0, capsys.readouterr().err

    pulls = [c[1] for c in podman.verb_calls("pull")]
    assert pulls[0] == CORE_SOURCE
    assert f"{REGISTRY}/addons/platform:{SHA}" in pulls
    assert f"{DEFAULT_ADDON_REGISTRY}/service:latest" in pulls
    assert f"{REGISTRY}-addon-service:latest" not in pulls
    assert ["tag", CORE_SOURCE, f"lmer:{SHA}-core"] in podman.calls

    argv = podman.run_argv
    assert f"lmer:{SHA}-core" in argv
    assert _mount_sources(argv) == {
        "service": "lmer-addon-service:latest",
        "platform": f"lmer-addon-platform:{SHA}",
    }
    # The core's own lmer finds lmer:<sha7> sessions through LMER_REGISTRY,
    # passed by value so a .env-only registry reaches it too.
    assert argv[argv.index(f"LMER_REGISTRY={REGISTRY}") - 1] == "--env"
    assert "LMER_REGISTRY" not in argv
    err = capsys.readouterr().err
    assert f"is commit {SHA}" in err
    assert f"started 'lmer-platform' from lmer:{SHA}-core" in err


def test_the_env_var_selects_the_channel(podman):
    podman.publish_next_release()
    rc = podman.launch(env={"LMER_REGISTRY": REGISTRY, "LMER_RELEASE_CHANNEL": "next-release"})
    assert rc == 0
    assert podman.verb_calls("pull")[0] == ["pull", CORE_SOURCE]


def test_the_flag_overrides_the_env_back_to_release(podman, monkeypatch):
    calls = []
    monkeypatch.setattr(
        container_run, "_run_next_release", lambda *a, **k: calls.append(a) or 0
    )
    monkeypatch.setattr(
        container_run, "ensure_image", lambda *a, **k: type("R", (), {"available": False})()
    )
    rc = podman.launch(
        "--release-channel", "release",
        env={"LMER_REGISTRY": REGISTRY, "LMER_RELEASE_CHANNEL": "next-release"},
    )
    assert rc == 1  # the release path ran, and stopped at its (stubbed) core image
    assert calls == []


def test_a_bad_channel_value_is_refused(podman, capsys):
    rc = podman.launch(env={"LMER_RELEASE_CHANNEL": "nightly"})
    assert rc == 2
    assert "not a release channel" in capsys.readouterr().err
    assert podman.calls == []


def test_missing_registry_fails_before_anything_is_pulled(podman, capsys):
    podman.publish_next_release()
    rc = podman.launch("--release-channel", "next-release")
    assert rc == 2
    assert "LMER_REGISTRY" in capsys.readouterr().err
    assert podman.verb_calls("pull") == []


def test_local_checkout_builds_are_refused_on_the_channel(podman, tmp_path, capsys):
    rc = podman.launch(
        "--release-channel", "next-release", "--local", str(tmp_path),
        env={"LMER_REGISTRY": REGISTRY},
    )
    assert rc == 2
    assert "--local" in capsys.readouterr().err
    assert podman.calls == []


def test_an_unlabelled_core_image_fails_clearly(podman, capsys):
    podman.publish(CORE_SOURCE, {})
    rc = podman.launch("--release-channel", "next-release", env={"LMER_REGISTRY": REGISTRY})
    assert rc == 1
    err = capsys.readouterr().err
    assert f"carries no {LOCAL_VERSION_LABEL} label" in err
    assert podman.verb_calls("run") == []


def test_a_release_build_label_is_not_a_commit(podman, capsys):
    podman.publish_next_release(label="")
    rc = podman.launch("--release-channel", "next-release", env={"LMER_REGISTRY": REGISTRY})
    assert rc == 1
    assert "carries no" in capsys.readouterr().err


def test_a_failed_refresh_runs_the_cached_build(podman, capsys):
    podman.cache(CORE_SOURCE, {LOCAL_VERSION_LABEL: f"g{SHA}"})
    podman.publish(f"{REGISTRY}/addons/platform:{SHA}")
    podman.publish(f"{DEFAULT_ADDON_REGISTRY}/service:latest")
    rc = podman.launch("--release-channel", "next-release", env={"LMER_REGISTRY": REGISTRY})
    assert rc == 0
    assert "continuing with the cached copy" in capsys.readouterr().err
    assert f"lmer:{SHA}-core" in podman.run_argv


def test_a_failed_pull_with_nothing_cached_fails(podman, capsys):
    rc = podman.launch("--release-channel", "next-release", env={"LMER_REGISTRY": REGISTRY})
    assert rc == 1
    assert f"failed to pull {CORE_SOURCE}" in capsys.readouterr().err
    assert podman.verb_calls("run") == []


def test_a_newer_next_release_moves_every_pin(podman):
    podman.cache(CORE_SOURCE, {LOCAL_VERSION_LABEL: "g0000000"})
    podman.publish_next_release(sha="fedcba9")
    assert podman.launch("--release-channel", "next-release", env={"LMER_REGISTRY": REGISTRY}) == 0
    argv = podman.run_argv
    assert "lmer:fedcba9-core" in argv
    assert _mount_sources(argv)["platform"] == "lmer-addon-platform:fedcba9"


def test_no_build_uses_the_cached_core_and_never_pulls_it(podman, capsys):
    podman.cache(CORE_SOURCE, {LOCAL_VERSION_LABEL: f"g{SHA}"})
    podman.cache(f"lmer-addon-platform:{SHA}")
    podman.cache("lmer-addon-service:latest")
    rc = podman.launch(
        "--release-channel", "next-release", "--no-build", env={"LMER_REGISTRY": REGISTRY}
    )
    assert rc == 0, capsys.readouterr().err
    assert podman.verb_calls("pull") == []


def test_no_build_without_a_cached_core_fails(podman, capsys):
    rc = podman.launch(
        "--release-channel", "next-release", "--no-build", env={"LMER_REGISTRY": REGISTRY}
    )
    assert rc == 1
    assert "pulls are disabled" in capsys.readouterr().err


def test_an_explicit_image_wins_and_the_addon_follows_its_label(podman):
    explicit = f"{REGISTRY}:{SHA}-core"
    podman.cache(explicit, {LOCAL_VERSION_LABEL: f"g{SHA}"})
    podman.publish(f"{REGISTRY}/addons/platform:{SHA}")
    podman.publish(f"{DEFAULT_ADDON_REGISTRY}/service:latest")
    rc = podman.launch(
        "--release-channel", "next-release", "--image", explicit,
        env={"LMER_REGISTRY": REGISTRY},
    )
    assert rc == 0
    pulls = [c[1] for c in podman.verb_calls("pull")]
    assert explicit not in pulls and CORE_SOURCE not in pulls
    assert all(call[1] != explicit for call in podman.verb_calls("tag"))
    argv = podman.run_argv
    assert explicit in argv
    assert _mount_sources(argv)["platform"] == f"lmer-addon-platform:{SHA}"


def test_print_pins_from_the_local_copy_without_pulling_or_tagging(podman, capsys):
    podman.cache(CORE_SOURCE, {LOCAL_VERSION_LABEL: f"g{SHA}"})
    rc = podman.launch(
        "--release-channel", "next-release", "--print", env={"LMER_REGISTRY": REGISTRY}
    )
    out, err = capsys.readouterr()
    assert rc == 0, err
    assert podman.verb_calls("pull") == [] and podman.verb_calls("tag") == []
    assert f"source=lmer-addon-platform:{SHA}" in out
    assert CORE_SOURCE in out
    assert f"LMER_REGISTRY={REGISTRY}" in out
    assert "pinned from the local copy" in err


def test_print_without_a_local_copy_says_how_to_get_one(podman, capsys):
    rc = podman.launch(
        "--release-channel", "next-release", "--print", env={"LMER_REGISTRY": REGISTRY}
    )
    assert rc == 2
    assert f"podman pull {CORE_SOURCE}" in capsys.readouterr().err


def test_dotenv_channel_and_registry_reach_print_without_seeding_the_environment(
    podman, monkeypatch, capsys
):
    (podman.home / ".lmer" / ".env").write_text(
        f"LMER_RELEASE_CHANNEL=next-release\nLMER_REGISTRY={REGISTRY}\n", encoding="utf-8"
    )
    monkeypatch.chdir(podman.home)
    podman.cache(CORE_SOURCE, {LOCAL_VERSION_LABEL: f"g{SHA}"})
    rc = daemon.main(["--container", "--print", "--socket", str(podman.socket)])
    out, err = capsys.readouterr()
    assert rc == 0, err
    assert re.search(rf"source=lmer-addon-platform:{SHA}\b", out)
    assert "LMER_RELEASE_CHANNEL" not in os.environ
    assert "LMER_REGISTRY" not in os.environ


def test_container_help_documents_the_switch(capsys):
    with pytest.raises(SystemExit):
        container_run.parse_container_args(["--container", "--help"])
    out = capsys.readouterr().out
    assert "--release-channel {release,next-release}" in out
    assert "LMER_RELEASE_CHANNEL" in out


def test_release_channel_does_not_swallow_connector_channel():
    ns, passthrough = container_run.parse_container_args(
        ["--container", "connector", "add", "slack-bridge", "--channel", "slack"]
    )
    assert ns.release_channel is None
    assert passthrough == ["connector", "add", "slack-bridge", "--channel", "slack"]


def test_a_stale_service_addon_refreshes_from_ghcr(podman, monkeypatch):
    from lmer_cli.addons import addon_pull_marker_path

    monkeypatch.setenv("LMER_REGISTRY", REGISTRY)
    podman.publish_next_release()
    podman.cache(f"lmer-addon-platform:{SHA}")
    podman.cache("lmer-addon-service:latest")
    marker = addon_pull_marker_path("service")
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("0\n", encoding="utf-8")
    try:
        assert podman.launch("--release-channel", "next-release", env={"LMER_REGISTRY": REGISTRY}) == 0
    finally:
        marker.unlink(missing_ok=True)
    pulls = [c[1] for c in podman.verb_calls("pull")]
    assert pulls == [CORE_SOURCE, f"{DEFAULT_ADDON_REGISTRY}/service:latest"]


def test_a_working_directory_dotenv_registry_reaches_the_container(podman, monkeypatch, capsys):
    # The launch seeds these from .env; register them so teardown removes them.
    for name in ("LMER_REGISTRY", "LMER_RELEASE_CHANNEL"):
        monkeypatch.setenv(name, "x")
        monkeypatch.delenv(name)
    workdir = podman.home / "work"
    workdir.mkdir()
    (workdir / ".env").write_text(
        f"LMER_RELEASE_CHANNEL=next-release\nLMER_REGISTRY={REGISTRY}\n", encoding="utf-8"
    )
    monkeypatch.chdir(workdir)
    podman.publish_next_release()
    rc = daemon.main(["--container", "--socket", str(podman.socket)])
    assert rc == 0, capsys.readouterr().err
    assert f"LMER_REGISTRY={REGISTRY}" in podman.run_argv


def test_a_forwarded_lmer_image_is_called_out(podman, capsys):
    podman.publish_next_release()
    rc = podman.launch(
        "--release-channel", "next-release",
        env={"LMER_REGISTRY": REGISTRY, "LMER_IMAGE": "lmer:0.13.0"},
    )
    assert rc == 0
    assert f"sessions will not run lmer:{SHA}" in capsys.readouterr().err


def test_next_release_session_addons_resolve_from_ghcr_standalone_repo(
    podman, monkeypatch, tmp_path
):
    """Sessions on a next-release host pull floating addons from GHCR and back off failures (#781)."""
    monkeypatch.setenv("LMER_REGISTRY", REGISTRY)
    monkeypatch.delenv("LMER_ADDON_REGISTRY", raising=False)
    monkeypatch.setattr("lmer_cli.addons.lmer_state_dir", lambda: tmp_path / "state")

    node_ref = f"{DEFAULT_ADDON_REGISTRY}/node:latest"
    claude_ref = f"{DEFAULT_ADDON_REGISTRY}/claude:latest"
    podman.publish(node_ref)
    podman.publish(claude_ref)

    ok, resolved = ensure_addons("podman", ["node", "claude"], None, source_mode="registry")
    assert ok is True
    assert resolved == [
        ("node", "lmer-addon-node:latest"),
        ("claude", "lmer-addon-claude:latest"),
    ]
    pulls = [c[1] for c in podman.verb_calls("pull")]
    assert pulls == [node_ref, claude_ref]
    assert not any(ref.startswith(f"{REGISTRY}-addon-") for ref in pulls)

    # Mark claude stale and drop it from the fake registry to force a failed daily refresh.
    addon_pull_marker_path("claude").write_text("0\n", encoding="utf-8")
    reg_file = podman.state / "registry.json"
    reg_data = json.loads(reg_file.read_text(encoding="utf-8"))
    del reg_data[claude_ref]
    reg_file.write_text(json.dumps(reg_data), encoding="utf-8")

    ok, resolved = ensure_addons(
        "podman", ["claude"], None, pull_policy="daily", source_mode="registry"
    )
    assert ok is True
    assert resolved == [("claude", "lmer-addon-claude:latest")]
    assert [c[1] for c in podman.verb_calls("pull")].count(claude_ref) == 2
    assert addon_pull_in_backoff("claude") is True
    assert addon_pull_failure_marker_path("claude").is_file()

    # Immediate subsequent session skips redundant failed pull during backoff.
    ok, _ = ensure_addons(
        "podman", ["claude"], None, pull_policy="daily", source_mode="registry"
    )
    assert ok is True
    assert [c[1] for c in podman.verb_calls("pull")].count(claude_ref) == 2

    # Once backoff expires and registry recovers, daily refresh succeeds again.
    record_addon_pull_failure("claude", now=0.0)
    assert addon_pull_in_backoff("claude", backoff_seconds=PULL_FAILURE_BACKOFF_SECONDS) is False
    podman.publish(claude_ref)
    ok, _ = ensure_addons(
        "podman", ["claude"], None, pull_policy="daily", source_mode="registry"
    )
    assert ok is True
    assert [c[1] for c in podman.verb_calls("pull")].count(claude_ref) == 3
    assert addon_pull_in_backoff("claude") is False
