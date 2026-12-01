"""What ``scripts/platform-container-run.sh`` actually assembles (#150).

The helper is spike-stage tooling and stays deliberately readable, but the run
line it prints is where the platform container's invariants live: the state dir
mounted at its own absolute path, ``HOME`` telling the truth about the host, the
uid that owns that state dir, the host network namespace, and credentials
forwarded by *name* so no value reaches an argument list. Every one of those is a
silent failure when it is wrong — a renamed mount makes the platform write
sessions' state where nothing reads it — so they are pinned here rather than left
to a walk of the runbook.

Everything runs through ``--print``, which stops before podman is invoked.
The stubbed ``podman`` is therefore never executed; it exists because the helper
refuses to build a command for a runtime that is not on ``PATH``. The environment
handed to each run is built from scratch rather than inherited, so an ambient
``LMER_*`` on the developer's machine cannot decide what these assertions see.
"""

import os
import shlex
import shutil
import socket
import subprocess
import tempfile
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parent.parent
HELPER = REPO_ROOT / "scripts" / "platform-container-run.sh"

#: Absolute, so a test can hand the helper a stub-only PATH.
BASH = shutil.which("bash")

#: The helper is bash (``compgen -e``, ``${var,,}``, arrays), not POSIX sh.
pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None, reason="the helper is a bash script"
)


@pytest.fixture(scope="module")
def runtime_socket():
    """A real AF_UNIX socket, which is all ``--socket`` asks for.

    In its own short temporary directory rather than under ``tmp_path``: the path
    goes into a ``sockaddr_un``, which holds 108 bytes on Linux, and pytest names
    its temporary directories after the test.
    """
    directory = Path(tempfile.mkdtemp(prefix="lmer-platform-sock-"))
    path = directory / "runtime.sock"
    server = socket.socket(socket.AF_UNIX)
    server.bind(str(path))
    try:
        yield path
    finally:
        server.close()
        shutil.rmtree(directory, ignore_errors=True)


class _Run:
    """One ``--print`` invocation: the argv it printed and the notes it wrote."""

    def __init__(self, completed):
        self.completed = completed
        # printf '%q ' quotes for a shell, and shlex reads that back. Fine for the
        # paths a tmp dir produces; a path needing bash's $'...' form would not
        # round-trip, and is not a case this helper has to serve.
        self.argv = shlex.split(completed.stdout)
        self.notes = completed.stderr

    @property
    def volumes(self):
        """The ``host:dest:mode`` specs, in order."""
        return [
            self.argv[index + 1]
            for index, arg in enumerate(self.argv)
            if arg == "--volume"
        ]

    @property
    def env_names(self):
        """Variables forwarded by name — i.e. ``--env NAME`` with no ``=``."""
        return [
            self.argv[index + 1]
            for index, arg in enumerate(self.argv)
            if arg == "--env" and "=" not in self.argv[index + 1]
        ]

    def flag_value(self, flag):
        return self.argv[self.argv.index(flag) + 1]


class _Host:
    """A fake host: a tmp ``HOME`` with a state dir, a stub runtime, a socket."""

    def __init__(self, tmp_path, runtime_socket):
        self.home = tmp_path / "home"
        self.state_dir = self.home / ".lmer"
        (self.state_dir / "platform").mkdir(parents=True)
        self.socket = runtime_socket
        self.bin_dir = tmp_path / "bin"
        self.bin_dir.mkdir()
        self.stub("podman")

    def stub(self, name):
        stub = self.bin_dir / name
        stub.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        stub.chmod(0o755)

    @property
    def config_json(self):
        return self.state_dir / "platform" / "config.json"

    def write_config(self, body):
        self.config_json.write_text(body, encoding="utf-8")

    def run(self, *args, env=None, check=True):
        environ = {
            "HOME": str(self.home),
            # The stub first, then the system directories the helper's own tools
            # come from (id, stat, grep, sed, and python3 for the config parse).
            "PATH": f"{self.bin_dir}:/usr/bin:/bin",
            **(env or {}),
        }
        completed = subprocess.run(
            [BASH, str(HELPER), "--print", "--socket", str(self.socket), *args],
            capture_output=True, text=True, timeout=60, env=environ,
        )
        if check:
            assert completed.returncode == 0, (
                f"the helper failed:\n{completed.stdout}\n{completed.stderr}"
            )
        return _Run(completed)


@pytest.fixture
def host(tmp_path, runtime_socket):
    return _Host(tmp_path, runtime_socket)


# --- the path-identity invariant ---------------------------------------------

def test_the_state_dir_is_mounted_at_its_own_absolute_path(host):
    """THE invariant: the same path on both sides, read-write.

    A renamed mount does not fail. The platform hands the *host's* daemon ``-v``
    arguments it derived from its own ``Path.home()``, and the daemon creates a
    missing bind source rather than refusing — so sessions write their logs, asks
    and transcripts to one place while the platform reads another.
    """
    run = host.run()
    assert f"{host.state_dir}:{host.state_dir}:rw" in run.volumes, run.argv


def test_home_is_the_hosts_home(host):
    """``Path.home()`` in-container is what every derived host path starts from."""
    run = host.run()
    assert f"HOME={host.home}" in run.argv, run.argv


def test_the_user_is_the_one_that_owns_the_state_dir(host):
    """A mismatch writes root-owned state into the invoking user's home."""
    run = host.run()
    assert run.flag_value("--user") == f"{os.getuid()}:{os.getgid()}"


def test_the_container_shares_the_hosts_network_namespace(host):
    """Session control planes publish on host loopback; so must the prober."""
    assert "--network=host" in host.run().argv


def test_the_runtime_socket_is_mounted_at_podman_sock(host):
    """The helper mounts the Podman socket path-identically for rootless/rootful service sessions."""
    run = host.run()
    assert f"{host.socket}:{host.socket}:rw" in run.volumes, run.argv


# --- environment forwarding --------------------------------------------------

def test_the_ui_dist_variable_is_refused_with_a_note(host):
    """It names a *host* directory, and would shadow the bundle baked in here."""
    run = host.run(env={"LMER_PLATFORM_UI_DIST": "/host/ui"})
    assert "LMER_PLATFORM_UI_DIST" not in run.env_names, run.argv
    assert "/host/ui" not in run.completed.stdout
    assert "not forwarding LMER_PLATFORM_UI_DIST" in run.notes


def test_the_shared_secret_is_forwarded_by_name_and_never_by_value(host):
    """``-e NAME`` has the runtime copy the value, so no ``ps`` output holds it."""
    secret = "sentinel-secret-value"
    run = host.run(env={"LMER_PLATFORM_SECRET": secret})
    assert "LMER_PLATFORM_SECRET" in run.env_names, run.argv
    assert secret not in run.completed.stdout
    assert secret not in run.notes


def test_work_repo_and_target_repo_tokens_are_forwarded_by_name(host):
    """The daemon's mirror pull and the ``lmer`` it spawns both authenticate.

    ``LMER_WORK_REPO_TOKEN`` is the work-repo mirror's (``workrepo``); the
    ``GITLAB_TOKEN``/``GITLAB_TOKEN_<host>`` pair is what a target-repo clone
    resolves through (``lmer_cli.tokens.get_token``). Forwarding
    ``LMER_WORK_REPO`` without them left every clone in a containerized platform
    unauthenticated.
    """
    values = {
        "LMER_WORK_REPO": "git@gitlab.example.com:team/work-repo.git",
        "LMER_WORK_REPO_TOKEN": "sentinel-work-token",
        "GITLAB_TOKEN": "sentinel-generic-token",
        # The generic token applies only to its issuing host (#161): dropping
        # this name forwards the credential and leaves it unusable in-container.
        "LMER_GITLAB_TOKEN_HOST": "gitlab.example.com",
        "GITLAB_TOKEN_gitlab_example_com": "sentinel-host-token",
    }
    run = host.run(env=values)
    for name in values:
        assert name in run.env_names, f"{name} is not forwarded: {run.argv}"
    for value in values.values():
        assert value not in run.completed.stdout
        assert value not in run.notes


def test_the_sent_by_host_override_is_forwarded(host):
    """The daemon names its host under every thread post (#626)."""
    run = host.run(env={"LMER_HOST": "box1"})
    assert "LMER_HOST" in run.env_names, run.argv


def test_an_env_request_for_an_unset_variable_is_noted(host):
    """Silently dropping it looks exactly like a variable that arrived."""
    run = host.run("--env", "SOME_UNSET_VARIABLE")
    assert "SOME_UNSET_VARIABLE" not in run.env_names
    assert "--env SOME_UNSET_VARIABLE is not set" in run.notes


def test_a_state_path_variable_is_forwarded_only_when_its_path_is_mounted(host):
    """``LMER_PLATFORM_SECRET_FILE`` outside the mounts relocates the secret.

    Forwarded, the daemon looks for the secret at a path this container does not
    have, finds nothing, and mints a new one — refusing every client holding the
    old one. Refused, the state-dir default takes over, which is a path that
    exists on both sides.
    """
    unmounted = host.run(env={"LMER_PLATFORM_SECRET_FILE": "/srv/secrets/platform"})
    assert "LMER_PLATFORM_SECRET_FILE" not in unmounted.env_names, unmounted.argv
    assert "not forwarding LMER_PLATFORM_SECRET_FILE" in unmounted.notes

    inside = host.run(
        env={"LMER_PLATFORM_SECRET_FILE": str(host.state_dir / "platform" / "secret")}
    )
    assert "LMER_PLATFORM_SECRET_FILE" in inside.env_names, inside.argv
    assert "not forwarding LMER_PLATFORM_SECRET_FILE" not in inside.notes


# --- the host paths a persisted config can name ------------------------------

def test_config_json_host_paths_outside_the_mounts_are_named_with_their_failure(host):
    """The three fields that escape the state dir, and what each one costs.

    A state dir that has served a bare-host platform is the one the runbook says
    to reuse, and it is the one likely to carry these. None of the three fails
    loudly by itself, so the helper naming them is the only warning there is.
    """
    host.write_config(
        '{\n'
        '  "lmer_bin": "/opt/checkout/.venv/bin/lmer",\n'
        '  "secret_file": "/srv/secrets/platform",\n'
        '  "work_repo_mirror": "/srv/mirrors/work"\n'
        '}\n'
    )
    run = host.run()

    assert "lmer_bin=/opt/checkout/.venv/bin/lmer" in run.notes, run.notes
    assert "ENOENT" in run.notes
    assert "secret_file=/srv/secrets/platform" in run.notes
    assert "mints a NEW one" in run.notes
    assert "work_repo_mirror=/srv/mirrors/work" in run.notes
    assert "re-cloned" in run.notes
    # A note, not a refusal: the operator may have mounted the paths some other
    # way, and a helper that will not print a command cannot be argued with.
    assert run.argv[:2] == ["podman", "run"]


def test_config_json_paths_under_the_state_dir_are_not_flagged(host):
    """They ride the state mount, which is the shape this topology is built for."""
    host.write_config(
        '{\n'
        f'  "secret_file": "{host.state_dir}/platform/secret",\n'
        f'  "work_repo_mirror": "{host.state_dir}/platform/work-repo"\n'
        '}\n'
    )
    run = host.run()
    assert "config.json sets" not in run.notes, run.notes


def test_a_config_json_that_is_not_json_does_not_stop_the_run(host):
    """The check is a courtesy; refusing to start the platform over it is not."""
    host.write_config("{ this is not json\n")
    run = host.run()
    assert run.argv[:2] == ["podman", "run"]
    assert "config.json sets" not in run.notes


def test_a_config_json_host_path_that_is_mounted_is_accepted_quietly(host):
    """``--mount-rw`` is the documented fix, so it has to actually silence it."""
    mirror = host.home / "mirrors" / "work"
    mirror.mkdir(parents=True)
    host.write_config(f'{{"work_repo_mirror": "{mirror}"}}\n')

    flagged = host.run()
    assert f"work_repo_mirror={mirror}" in flagged.notes

    mounted = host.run("--mount-rw", str(mirror))
    assert f"{mirror}:{mirror}:rw" in mounted.volumes
    assert "config.json sets" not in mounted.notes, mounted.notes


# --- what goes where in the command line -------------------------------------

def test_passthrough_arguments_land_after_the_image(host):
    """After the image is the ENTRYPOINT's argv: ``-- status`` is a CLI call."""
    run = host.run("--", "status")
    assert run.argv[-2:] == ["lmer-platform:dev", "status"]


def test_runtime_arguments_land_before_the_image(host):
    """Which is where docker and podman stop reading their own flags."""
    run = host.run("--runtime-arg", "--memory=2g", "--", "status")
    image = run.argv.index("lmer-platform:dev")
    assert run.argv.index("--memory=2g") < image, run.argv


def test_container_resource_limits_are_forwarded_including_scoped_spellings(host):
    """Issue #453's ladder is resolved by the ``lmer`` inside this container.

    A develop run the supervising assistant spawns is the case that issue was
    filed for, so a limit exported on the host has to arrive here or the
    feature is inert for it. The scoped names carry a taskdef id and a project
    path, so they are matched as a pattern rather than enumerated —
    ``GITLAB_TOKEN_*``'s reason.
    """
    values = {
        "LMER_MEMORY": "4g",
        "LMER_CPUS": "4",
        "LMER_GPU": "all",
        "LMER_DEVELOP_MEMORY": "8g",
        "LMER_DEVELOP__AGENTS_GLOBAL__MEMORY": "16g",
        "LMER_CODE_REVIEW__OWNER_REPO__CPUS": "2",
        "LMER_DEVELOP_GPU": "0",
        "LMER_DEVELOP__AGENTS_GLOBAL__GPU": "0,1",
    }
    run = host.run(env=values)
    for name in values:
        assert name in run.env_names, f"{name} is not forwarded: {run.argv}"


def test_ci_baseline_toggle_is_forwarded_including_scoped_spellings(host):
    """#452's toggle is resolved by the ``lmer`` inside this container, on the
    same ladder as the resources, so every spelling has to arrive here."""
    values = {
        "LMER_GATE_CI_BASELINE": "1",
        "LMER_DEVELOP_GATE_CI_BASELINE": "0",
        "LMER_DEVELOP__AGENTS_GLOBAL__GATE_CI_BASELINE": "1",
    }
    run = host.run(env=values)
    for name in values:
        assert name in run.env_names, f"{name} is not forwarded: {run.argv}"
    assert "LMER_GATE_CI_BASELINE_NOTES" not in host.run(
        env={"LMER_GATE_CI_BASELINE_NOTES": "x"}).env_names


def test_the_assistants_own_allocation_still_forwards_on_the_platform_prefix(host):
    """The asymmetry #453's review found: both halves of the feature have to
    survive one shell. ``LMER_PLATFORM_ASSISTANT_MEMORY`` matches the
    ``LMER_PLATFORM_*`` prefix and must keep doing so, rather than being
    captured by the resource pattern that was added after it."""
    run = host.run(env={
        "LMER_PLATFORM_ASSISTANT_MEMORY": "2g",
        "LMER_PLATFORM_ASSISTANT_CPUS": "2",
        "LMER_MEMORY": "4g",
    })
    for name in ("LMER_PLATFORM_ASSISTANT_MEMORY", "LMER_PLATFORM_ASSISTANT_CPUS", "LMER_MEMORY"):
        assert name in run.env_names, f"{name} is not forwarded: {run.argv}"


def test_an_unrelated_lmer_variable_is_still_not_forwarded(host):
    """The pattern is the resource knobs, not LMER_* at large: forwarding
    by prefix would carry names this allowlist exists to withhold."""
    run = host.run(env={
        "LMER_SOMETHING_ELSE": "x",
        "LMER_MEMORY_LIMIT_NOTES": "y",
        "LMER_GPU_NOTES": "z",
    })
    assert "LMER_SOMETHING_ELSE" not in run.env_names
    assert "LMER_MEMORY_LIMIT_NOTES" not in run.env_names
    assert "LMER_GPU_NOTES" not in run.env_names


# --- runtime selection (LMER_CONTAINER_RUNTIME) --------------------------------

def test_the_env_override_picks_podman_and_keeps_the_host_uid(host):
    run = host.run(env={"LMER_CONTAINER_RUNTIME": " PodMan "})
    assert run.argv[0] == "podman"
    assert "--userns=keep-id" in run.argv


def test_the_runtime_flag_rejects_docker(host):
    run = host.run("--runtime", "docker", check=False)
    assert run.completed.returncode != 0
    assert "is not supported; use podman" in run.notes


def test_an_override_naming_a_missing_runtime_dies(host):
    # Stub-only PATH, so a host podman in /usr/bin cannot answer; `id` is the
    # one tool the helper runs before the runtime check.
    (host.bin_dir / "podman").unlink()
    (host.bin_dir / "id").symlink_to(shutil.which("id"))
    run = host.run(
        env={"LMER_CONTAINER_RUNTIME": "podman", "PATH": str(host.bin_dir)},
        check=False,
    )
    assert run.completed.returncode != 0
    assert "podman is not on PATH" in run.notes


@pytest.mark.parametrize("value", ["docker", "nerdctl", "/usr/bin/podman", "docker podman"])
def test_an_unsupported_override_or_a_path_is_rejected(host, value):
    run = host.run(env={"LMER_CONTAINER_RUNTIME": value}, check=False)
    assert run.completed.returncode != 0
    assert "is not supported; use podman" in run.notes


def test_the_container_runtime_is_pinned_to_podman_inside(host):
    """The helper pins podman-remote to the path-identical host socket."""
    run = host.run(
        "--env", "LMER_CONTAINER_RUNTIME",
        env={"LMER_CONTAINER_RUNTIME": "podman"},
    )
    pins = [
        run.argv[index + 1]
        for index, arg in enumerate(run.argv)
        if arg == "--env" and (
            run.argv[index + 1].startswith("LMER_CONTAINER_RUNTIME")
            or run.argv[index + 1].startswith("CONTAINER_HOST=")
        )
    ]
    assert pins == [
        "LMER_CONTAINER_RUNTIME=podman",
        f"CONTAINER_HOST=unix://{host.socket}",
    ]


def test_rootless_socket_keeps_host_path_for_service_sessions(host, tmp_path):
    """A rootless-style socket mounts path-identically with matching CONTAINER_HOST."""
    import socket as _socket

    sock = tmp_path / "u1000" / "podman.sock"
    sock.parent.mkdir(parents=True)
    srv = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
    try:
        srv.bind(str(sock))
        run = host.run("--socket", str(sock))
    finally:
        srv.close()
    assert f"{sock}:{sock}:rw" in run.volumes, run.argv
    assert f"CONTAINER_HOST=unix://{sock}" in run.argv, run.argv


def test_agy_credential_dirs_are_mounted_read_only_when_present(host):
    """``agy`` credentials live in .gemini, .config/antigravity, and .config/gcloud."""
    absent = host.run()
    for rel in (".gemini", ".config/antigravity", ".config/gcloud"):
        path = host.home / rel
        assert f"{path}:{path}:ro" not in absent.volumes

    for rel in (
        ".gemini/antigravity-cli",
        ".config/antigravity",
        ".config/gcloud",
    ):
        (host.home / rel).mkdir(parents=True, exist_ok=True)
    present = host.run()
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
    run = host.run(env=values)
    for name in values:
        assert name in run.env_names, f"{name} is not forwarded: {run.argv}"
    for secret in ("sentinel-gemini-key", "sentinel-google-key"):
        assert secret not in run.completed.stdout
        assert secret not in run.notes
