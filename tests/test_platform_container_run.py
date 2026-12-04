"""Tests for ``lmer platform --container`` (``lmer_platform.container_run``, #150)."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from lmer_platform import container_run, daemon
from tests.conftest import strip_lmer_env


@pytest.fixture(scope="module")
def runtime_socket():
    """A real AF_UNIX socket in a short path (fits Linux sockaddr_un)."""
    directory = Path(tempfile.mkdtemp(prefix="lmer-plat-sock-"))
    path = directory / "podman.sock"
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(str(path))
    try:
        yield path
    finally:
        srv.close()
        shutil.rmtree(directory, ignore_errors=True)


class _Run:
    def __init__(self, plan):
        self.plan = plan
        self.argv = plan.argv
        self.notes = "\n".join(plan.notes)

    @property
    def volumes(self) -> list[str]:
        return [
            self.argv[i + 1]
            for i, arg in enumerate(self.argv)
            if arg == "--volume"
        ]

    @property
    def mounts(self) -> list[str]:
        return [
            self.argv[i + 1]
            for i, arg in enumerate(self.argv)
            if arg == "--mount"
        ]

    @property
    def env_pairs(self) -> list[str]:
        return [
            self.argv[i + 1]
            for i, arg in enumerate(self.argv)
            if arg == "--env"
        ]

    @property
    def env_names(self) -> list[str]:
        """Variables forwarded by name (`--env NAME` without `=`)."""
        return [val for val in self.env_pairs if "=" not in val]

    def flag_value(self, flag: str) -> str:
        return self.argv[self.argv.index(flag) + 1]


class _Host:
    """Fake host with isolated HOME, stubbed podman on PATH, and a real AF_UNIX socket."""

    def __init__(self, tmp_path: Path, runtime_socket: Path):
        self.home = tmp_path / "home"
        self.state_dir = self.home / ".lmer"
        (self.state_dir / "platform").mkdir(parents=True)
        self.socket = runtime_socket
        self.bin_dir = tmp_path / "bin"
        self.bin_dir.mkdir()
        self.stub("podman")

    def stub(self, name: str) -> Path:
        stub = self.bin_dir / name
        stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        stub.chmod(0o755)
        return stub

    @property
    def config_json(self) -> Path:
        return self.state_dir / "platform" / "config.json"

    def write_config(self, body: str) -> None:
        self.config_json.write_text(body, encoding="utf-8")

    def build(
        self,
        *args: str,
        env: dict[str, str] | None = None,
        uid: int | None = None,
        gid: int | None = None,
        stdin_isatty: bool = False,
        selinux_enforcing: bool = False,
        repo_root: Path | None = None,
    ) -> _Run:
        environ = {
            "HOME": str(self.home),
            "PATH": f"{self.bin_dir}:/usr/bin:/bin",
            **(env or {}),
        }
        ns, passthrough = container_run.parse_container_args(
            ["--container", "--socket", str(self.socket), *args]
        )
        plan = container_run.build_container_command(
            ns,
            passthrough,
            host_env=environ,
            repo_root=repo_root,
            uid=uid,
            gid=gid,
            stdin_isatty=stdin_isatty,
            selinux_enforcing=selinux_enforcing,
        )
        return _Run(plan)


@pytest.fixture
def host(tmp_path, runtime_socket):
    return _Host(tmp_path, runtime_socket)


# --- core + overlay invariants -----------------------------------------------

def test_the_state_dir_and_socket_keep_identical_paths(host):
    run = host.build()
    assert f"{host.state_dir}:{host.state_dir}:rw" in run.volumes
    assert f"{host.socket}:{host.socket}:rw" in run.volumes
    assert f"HOME={host.home}" in run.env_pairs


def test_user_network_init_and_entrypoint_invariants(host):
    run = host.build()
    assert "--detach" in run.argv
    assert "--name" in run.argv and run.flag_value("--name") == "lmer-platform"
    assert "--init" in run.argv
    assert "--network=host" in run.argv
    assert run.flag_value("--user") == f"{os.getuid()}:{os.getgid()}"
    assert "--userns=keep-id" in run.argv
    assert run.flag_value("--entrypoint") == container_run.PLATFORM_ENTRYPOINT
    assert "LMER_INSTALL_MODE=installed" in run.env_pairs
    assert "LMER_CONTAINER_RUNTIME=podman" in run.env_pairs
    assert f"CONTAINER_HOST=unix://{host.socket}" in run.env_pairs


def test_service_and_platform_overlay_addons_are_mounted_ro(host):
    run = host.build()
    assert any(
        m.startswith("type=image,source=lmer-addon-service:") and ",destination=/opt/addons/service,rw=false" in m
        for m in run.mounts
    ), run.mounts
    assert any(
        m.startswith("type=image,source=lmer-addon-platform:") and ",destination=/opt/addons/platform,rw=false" in m
        for m in run.mounts
    ), run.mounts


def test_core_image_auto_resolved_and_overridable(host, tmp_path):
    run = host.build(repo_root=Path(__file__).resolve().parents[1])
    assert run.plan.image.startswith("lmer:dev-") and run.plan.image.endswith("-core")

    override = host.build("--image", "custom.reg/lmer:v1-core")
    assert override.plan.image == "custom.reg/lmer:v1-core"
    assert "custom.reg/lmer:v1-core" in override.argv


def test_credential_mounts_include_gemini_and_gcloud_when_present(host):
    for rel_dir in (".claude", ".codex", ".pi", ".gemini", ".config/gcloud", ".ssh"):
        (host.home / rel_dir).mkdir(parents=True, exist_ok=True)
    for rel_file in (".claude.json", ".gitconfig"):
        (host.home / rel_file).write_text("{}", encoding="utf-8")

    run = host.build()
    for rel in (".claude", ".claude.json", ".codex", ".pi", ".gemini", ".config/gcloud", ".ssh", ".gitconfig"):
        p = host.home / rel
        assert f"{p}:{p}:ro" in run.volumes


def test_detached_vs_foreground_defaults_for_run_and_non_run_subcommands(host):
    default_run = host.build()
    assert default_run.plan.detached is True
    assert "--detach" in default_run.argv
    assert default_run.flag_value("--name") == "lmer-platform"

    explicit_run = host.build("run", "--bind", "0.0.0.0")
    assert explicit_run.plan.detached is True
    assert explicit_run.argv[-3:] == ["run", "--bind", "0.0.0.0"]

    status_fg = host.build("status")
    assert status_fg.plan.detached is False
    assert "--rm" in status_fg.argv
    assert "--detach" not in status_fg.argv
    assert "--name" not in status_fg.argv
    assert status_fg.argv[-1] == "status"

    fg_override = host.build("--foreground", "run")
    assert fg_override.plan.detached is False
    assert "--rm" in fg_override.argv
    assert "--name" not in fg_override.argv

    named_status = host.build("--name", "diag-plat", "status")
    assert named_status.flag_value("--name") == "diag-plat"

    tty_fg = host.build("--foreground", "secret", stdin_isatty=True)
    assert "--interactive" in tty_fg.argv and "--tty" in tty_fg.argv


def test_bind_flags_without_subcommand_default_to_run(host):
    run = host.build("--bind", "0.0.0.0", "--port", "9100")
    assert run.plan.detached is True
    assert run.argv[-5:] == ["run", "--bind", "0.0.0.0", "--port", "9100"]


# --- environment forwarding & config audit -----------------------------------

def test_ui_dist_variable_is_refused_unless_explicitly_requested(host):
    run = host.build(env={"LMER_PLATFORM_UI_DIST": "/host/ui"})
    assert "LMER_PLATFORM_UI_DIST" not in run.env_names
    assert "/host/ui" not in " ".join(run.argv)
    assert "not forwarding LMER_PLATFORM_UI_DIST" in run.notes

    explicit = host.build("--env", "LMER_PLATFORM_UI_DIST", env={"LMER_PLATFORM_UI_DIST": "/mounted/ui"})
    assert "LMER_PLATFORM_UI_DIST" in explicit.env_names
    assert "not forwarding LMER_PLATFORM_UI_DIST" not in explicit.notes


def test_shared_secret_and_tokens_forwarded_by_name_never_value(host):
    values = {
        "LMER_PLATFORM_SECRET": "sentinel-secret",
        "LMER_WORK_REPO": "git@gitlab.example.com:team/work.git",
        "LMER_WORK_REPO_TOKEN": "sentinel-work-token",
        "GITLAB_TOKEN": "sentinel-generic",
        "LMER_GITLAB_TOKEN_HOST": "gitlab.example.com",
        "GITLAB_TOKEN_gitlab_example_com": "sentinel-host-token",
        "LMER_HOST": "box1",
    }
    run = host.build(env=values)
    for name, secret in values.items():
        assert name in run.env_names
        assert secret not in " ".join(run.argv)
        assert secret not in run.notes


def test_unset_env_flag_is_noted(host):
    run = host.build("--env", "SOME_UNSET_VAR")
    assert "SOME_UNSET_VAR" not in run.env_names
    assert "--env SOME_UNSET_VAR is not set" in run.notes


def test_state_path_variables_checked_against_mounts(host):
    unmounted = host.build(env={"LMER_PLATFORM_SECRET_FILE": "/srv/secrets/platform"})
    assert "LMER_PLATFORM_SECRET_FILE" not in unmounted.env_names
    assert "not forwarding LMER_PLATFORM_SECRET_FILE" in unmounted.notes

    inside = host.build(env={"LMER_PLATFORM_SECRET_FILE": str(host.state_dir / "platform" / "secret")})
    assert "LMER_PLATFORM_SECRET_FILE" in inside.env_names
    assert "not forwarding LMER_PLATFORM_SECRET_FILE" not in inside.notes


def test_config_json_audit_warns_on_unmounted_host_paths_and_silences_on_mount(host):
    host.write_config(
        '{\n'
        '  "lmer_bin": "/opt/checkout/.venv/bin/lmer",\n'
        '  "secret_file": "/srv/secrets/platform",\n'
        '  "work_repo_mirror": "/srv/mirrors/work"\n'
        '}\n'
    )
    run = host.build()
    assert "lmer_bin=/opt/checkout/.venv/bin/lmer" in run.notes
    assert "ENOENT" in run.notes
    assert "secret_file=/srv/secrets/platform" in run.notes
    assert "mints a NEW one" in run.notes
    assert "work_repo_mirror=/srv/mirrors/work" in run.notes
    assert "re-cloned" in run.notes

    mirror = host.home / "mirrors" / "work"
    mirror.mkdir(parents=True)
    host.write_config(f'{{"work_repo_mirror": "{mirror}"}}\n')
    mounted = host.build("--mount-rw", str(mirror))
    assert f"{mirror}:{mirror}:rw" in mounted.volumes
    assert "config.json sets" not in mounted.notes

    host.write_config("{ bad json")
    assert host.build().argv[:2] == ["podman", "run"]


def test_passthrough_and_runtime_arg_positions(host):
    run = host.build("--runtime-arg", "--memory=2g", "--", "status")
    image_idx = run.argv.index(run.plan.image)
    assert run.argv.index("--memory=2g") < image_idx
    assert run.argv[-2:] == [run.plan.image, "status"]


def test_resource_limits_ci_baseline_and_assistant_allocation_forwarding(host):
    wanted = {
        "LMER_MEMORY": "4g",
        "LMER_CPUS": "4",
        "LMER_GPU": "all",
        "LMER_DEVELOP_MEMORY": "8g",
        "LMER_DEVELOP__AGENTS_GLOBAL__MEMORY": "16g",
        "LMER_CODE_REVIEW__OWNER_REPO__CPUS": "2",
        "LMER_GATE_CI_BASELINE": "1",
        "LMER_DEVELOP__AGENTS_GLOBAL__GATE_CI_BASELINE": "1",
        "LMER_PLATFORM_ASSISTANT_MEMORY": "2g",
    }
    unwanted = {
        "LMER_SOMETHING_ELSE": "x",
        "LMER_MEMORY_LIMIT_NOTES": "y",
        "LMER_GPU_NOTES": "z",
        "LMER_GATE_CI_BASELINE_NOTES": "q",
    }
    run = host.build(env={**wanted, **unwanted})
    for name in wanted:
        assert name in run.env_names
    for name in unwanted:
        assert name not in run.env_names


def test_runtime_validation_and_rootless_socket_path(host, tmp_path):
    assert host.build(env={"LMER_CONTAINER_RUNTIME": " PodMan "}).argv[0] == "podman"

    for bad in ("docker", "nerdctl", "/usr/bin/podman", "docker podman"):
        with pytest.raises(container_run.ContainerRunError, match="use podman"):
            host.build(env={"LMER_CONTAINER_RUNTIME": bad})

    (host.bin_dir / "podman").unlink()
    with pytest.raises(container_run.ContainerRunError, match="podman is not on PATH"):
        host.build(env={"PATH": str(host.bin_dir)})

    sock = tmp_path / "u1000" / "rootless.sock"
    sock.parent.mkdir()
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        srv.bind(str(sock))
        ns, passthrough = container_run.parse_container_args(
            ["--container", "--socket", str(sock)]
        )
        host.stub("podman")
        plan = container_run.build_container_command(
            ns,
            passthrough,
            host_env={"HOME": str(host.home), "PATH": f"{host.bin_dir}:/usr/bin:/bin"},
        )
    finally:
        srv.close()
    r = _Run(plan)
    assert f"{sock}:{sock}:rw" in r.volumes
    assert f"CONTAINER_HOST=unix://{sock}" in r.env_pairs


def test_agy_credential_dirs_are_mounted_read_only_when_present(host):
    """``agy`` credentials live in .gemini, .config/antigravity, and .config/gcloud."""
    absent = host.build()
    for rel in (".gemini", ".config/antigravity", ".config/gcloud"):
        path = host.home / rel
        assert f"{path}:{path}:ro" not in absent.volumes

    for rel in (
        ".gemini/antigravity-cli",
        ".config/antigravity",
        ".config/gcloud",
    ):
        (host.home / rel).mkdir(parents=True, exist_ok=True)
    present = host.build()
    for rel in (".gemini", ".config/antigravity", ".config/gcloud"):
        path = host.home / rel
        assert f"{path}:{path}:ro" in present.volumes, present.argv


def test_agy_and_addon_env_vars_are_forwarded_by_name(host):
    """Exported agy credentials, GCP vars, and modular addon knobs reach the daemon without leaking values."""
    values = {
        "GEMINI_API_KEY": "sentinel-gemini-key",
        "GOOGLE_API_KEY": "sentinel-google-key",
        "AGY_ADC_AUTH": "true",
        "GOOGLE_CLOUD_PROJECT": "proj-123",
        "GOOGLE_CLOUD_QUOTA_PROJECT": "quota-123",
        "GOOGLE_CLOUD_LOCATION": "us-central1",
        "GOOGLE_GEMINI_BASE_URL": "https://gemini.example.test",
        "LMER_IMAGE_VARIANT": "dev",
        "LMER_ADDONS": "agy,node",
        "LMER_NO_ADDONS": "chromium",
        "LMER_ADDON_PULL": "missing",
        "LMER_ADDON_SOURCE": "local",
        "LMER_ADDON_REGISTRY": "ghcr.io/example/addons",
    }
    run = host.build(env=values)
    for name in values:
        assert name in run.env_names, f"{name} is not forwarded: {run.argv}"
    for secret in ("sentinel-gemini-key", "sentinel-google-key"):
        assert secret not in " ".join(run.argv)
        assert secret not in run.notes


@pytest.mark.parametrize(
    ("raw_suffix", "expected_mounted", "expected_note"),
    [
        ("/", False, "too broad to bind-mount"),
        ("HOME", False, "too broad to bind-mount"),
        ("HOME/", False, "too broad to bind-mount"),
        ("relative/cache", False, "relative"),
        ("~/custom-cache///", True, None),
        ("ABS///", True, None),
    ],
)
def test_clone_cache_dir_mounts_valid_paths_and_notes_refusals(
    host, tmp_path, raw_suffix, expected_mounted, expected_note
):
    custom = tmp_path / "srv" / "clone-cache"
    custom.mkdir(parents=True)
    if raw_suffix == "HOME":
        raw = str(host.home)
        resolved = host.home
    elif raw_suffix == "HOME/":
        raw = f"{host.home}/"
        resolved = host.home
    elif raw_suffix == "ABS///":
        raw = f"{custom}///"
        resolved = custom
    elif raw_suffix.startswith("~/"):
        raw = raw_suffix
        resolved = host.home / "custom-cache"
        resolved.mkdir(parents=True)
    else:
        raw = raw_suffix
        resolved = Path(raw)

    run = host.build(env={"LMER_CLONE_CACHE_DIR": raw})
    if expected_mounted:
        assert f"{resolved}:{resolved}:rw" in run.volumes, run.argv
        assert "ignoring" not in run.notes
    else:
        assert not [v for v in run.volumes if v.startswith(f"{resolved}:")], run.volumes
        assert expected_note in run.notes


def test_uv_cache_mount_precedence_and_missing_dir_note(host, tmp_path):
    default_uv = host.home / ".cache" / "uv"
    xdg_root = tmp_path / "xdg-cache"
    xdg_uv = xdg_root / "uv"
    explicit_uv = tmp_path / "explicit-uv"
    explicit_uv.mkdir(parents=True)

    # Toggle off -> nothing mounted even when UV_CACHE_DIR exists, no note.
    off = host.build(env={"LMER_MOUNT_UV_CACHE": "false", "UV_CACHE_DIR": str(explicit_uv)})
    assert not [v for v in off.volumes if v.startswith(f"{explicit_uv}:")], off.volumes
    assert "LMER_MOUNT_UV_CACHE" not in off.notes

    # Toggle on, missing dir -> note, no mount.
    missing = host.build(env={"LMER_MOUNT_UV_CACHE": "1"})
    assert f"{default_uv}:{default_uv}:ro" not in missing.volumes
    assert f"LMER_MOUNT_UV_CACHE is set but {default_uv} does not exist" in missing.notes

    # Precedence: UV_CACHE_DIR > XDG_CACHE_HOME/uv > ~/.cache/uv.
    default_uv.mkdir(parents=True)
    assert f"{default_uv}:{default_uv}:ro" in host.build(env={"LMER_MOUNT_UV_CACHE": "yes"}).volumes

    xdg_uv.mkdir(parents=True)
    xdg_run = host.build(env={"LMER_MOUNT_UV_CACHE": "true", "XDG_CACHE_HOME": str(xdg_root)})
    assert f"{xdg_uv}:{xdg_uv}:ro" in xdg_run.volumes
    assert f"{default_uv}:{default_uv}:ro" not in xdg_run.volumes

    explicit_run = host.build(
        env={
            "LMER_MOUNT_UV_CACHE": "1",
            "XDG_CACHE_HOME": str(xdg_root),
            "UV_CACHE_DIR": str(explicit_uv),
        }
    )
    assert f"{explicit_uv}:{explicit_uv}:ro" in explicit_run.volumes
    assert f"{xdg_uv}:{xdg_uv}:ro" not in explicit_run.volumes


def test_extra_mounts_validate_absolute_and_existing_and_deduplicate_dests(host, tmp_path):
    with pytest.raises(container_run.ContainerRunError, match="absolute path"):
        host.build("--mount-ro", "relative/path")
    with pytest.raises(container_run.ContainerRunError, match="does not exist"):
        host.build("--mount-rw", str(tmp_path / "missing"))

    ro_dir = tmp_path / "ro-data"
    rw_dir = tmp_path / "rw-data"
    ro_dir.mkdir()
    rw_dir.mkdir()
    ok = host.build("--mount-ro", str(ro_dir), "--mount-rw", str(rw_dir))
    assert f"{ro_dir}:{ro_dir}:ro" in ok.volumes
    assert f"{rw_dir}:{rw_dir}:rw" in ok.volumes

    # Duplicate destination (credential path already mounted, or duplicate extra mount) notes & mounts once.
    (host.home / ".gitconfig").write_text("[user]\n\tname = Test\n", encoding="utf-8")
    dup = host.build("--mount-ro", str(host.home / ".gitconfig"))
    gitcfg = str(host.home / ".gitconfig")
    assert [v for v in dup.volumes if v.startswith(f"{gitcfg}:")] == [f"{gitcfg}:{gitcfg}:ro"]
    assert f"already mounting {gitcfg}" in dup.notes


# --- CLI / daemon integration & provisioning ---------------------------------

def test_daemon_main_dispatches_container_print_without_leaking_dotenv(
    host, monkeypatch, capsys
):
    strip_lmer_env(monkeypatch)
    (host.state_dir / ".env").write_text(
        "LMER_WORK_REPO_TOKEN=dotenv-secret-token\n"
        "LMER_WORK_REPO=https://git.example.com/work.git\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(host.home))
    monkeypatch.setenv("PATH", f"{host.bin_dir}:/usr/bin:/bin")

    with patch("lmer_platform.container_run.ensure_image") as mock_img, \
         patch("lmer_platform.container_run.ensure_addons") as mock_addons:
        rc = daemon.main([
            "run", "--container", "--print", "--socket", str(host.socket),
        ])
    assert rc == 0
    mock_img.assert_not_called()
    mock_addons.assert_not_called()

    printed = capsys.readouterr().out
    assert "--entrypoint /opt/addons/platform/bin/entrypoint" in printed
    assert "destination=/opt/addons/platform,rw=false" in printed
    assert "LMER_WORK_REPO_TOKEN" not in printed
    assert "dotenv-secret-token" not in printed


def test_run_platform_container_ensures_core_and_addons_before_running(host):
    env = {"HOME": str(host.home), "PATH": f"{host.bin_dir}:/usr/bin:/bin"}
    with patch(
        "lmer_platform.container_run.ensure_image",
        return_value=SimpleNamespace(available=True),
    ) as mock_img, patch(
        "lmer_platform.container_run.ensure_addons",
        return_value=(
            True,
            [("service", "lmer-addon-service:latest"), ("platform", "lmer-addon-platform:latest")],
        ),
    ) as mock_addons, patch(
        "lmer_platform.container_run.subprocess.call",
        return_value=0,
    ) as mock_call:
        rc = container_run.run_platform_container(
            ["--container", "--socket", str(host.socket), "--addon-pull", "missing"],
            host_env=env,
        )
    assert rc == 0
    assert mock_img.call_args.kwargs["variant"] == "core"
    assert mock_addons.call_args.args[1] == ["service", "platform"]
    assert mock_addons.call_args.kwargs["pull_policy"] == "missing"
    mock_call.assert_called_once()


def test_run_platform_container_pulls_explicit_registry_image_directly(host):
    env = {"HOME": str(host.home), "PATH": f"{host.bin_dir}:/usr/bin:/bin"}
    with patch("lmer_platform.container_run.image_exists", return_value=False), \
         patch("lmer_platform.container_run.ensure_image") as mock_ensure_img, \
         patch(
             "lmer_platform.container_run.ensure_addons",
             return_value=(
                 True,
                 [("service", "lmer-addon-service:latest"), ("platform", "lmer-addon-platform:latest")],
             ),
         ), \
         patch("lmer_platform.container_run.subprocess.call", side_effect=[0, 0]) as mock_call:
        rc = container_run.run_platform_container(
            ["--container", "--socket", str(host.socket), "--image", "registry.example.com/team/lmer:v1-core"],
            host_env=env,
        )
    assert rc == 0
    mock_ensure_img.assert_not_called()
    assert mock_call.call_args_list[0].args[0] == [
        "podman",
        "pull",
        "registry.example.com/team/lmer:v1-core",
    ]
    assert "registry.example.com/team/lmer:v1-core" in mock_call.call_args_list[1].args[0]
