"""Tests for spawning platform-owned sessions (issue #141, slice M1 / T8).

Sessions are spawned for real — against a stub script rather than the actual
``lmer``, so the PTY, the drain thread, the log tee and the exit handling are all
genuinely exercised without launching a container.

The properties that matter: the log outlives the session (it is the scrollback
source), a clean exit clears the registry entry while a crash deliberately leaves
it (that entry is the crash signal), the run is tracked so it appears in this
orchestrator's own view, every session comes up with its control plane exposed and
its token on disk but never in the entry (spec D8 / §6.2), and the concurrency cap
actually holds over the sessions it is about — workers, since the orchestrating
assistant holds its own slot (T75).
"""

import dataclasses
import inspect
import json
import re
import logging
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import yaml

from ask_channel import protocol
from lmer_cli import supervisor
from lmer_cli.cli import _parse_repo_url, parse_args, parse_dir_mount_specs
from lmer_cli.harness import HARNESSES
from lmer_cli.mounts import CONTAINER_MOUNT_STAGING_DIR, MOUNT_LINKS_ENV
from lmer_cli.user_harnesses import HARNESSES_DIR_ENV, clear_user_harness_cache
from lmer_platform import config as cfg
from lmer_platform import connectors
from lmer_platform import (
    ask, memory, projects, registry, runs, session_io, spawn, statusline, store,
    transcripts, uploads, workrepo,
)
from tests._child_dump import json_dump_python
from tests.conftest import strip_lmer_env
from tests.spawn_reaping import WATCHER_PREFIX, end_spawned_sessions
from work_repo import run_state
from work_repo.utils import repository_of

SLACK_TARGET = "https://team.slack.com/archives/C1/p1700000000000001"


@pytest.fixture(autouse=True)
def _clean_lmer_env(monkeypatch):
    strip_lmer_env(monkeypatch)
    for name in ("LMER_REPO_URL", "LMER_PLATFORM_PORTS_FILE", "LMER_TASK",
                 "LMER_TASK_TARGET"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _no_user_harnesses(tmp_path, monkeypatch, _clean_lmer_env):
    """A spawn reads the harness registry now (#280), user drop-ins included.

    Autouse and empty, so the mounts a spawn builds are this checkout's built-ins
    and never whatever the developer running the suite happens to have in
    ``~/.lmer/harnesses`` — which is what the default resolves to once
    ``strip_lmer_env`` has removed the override. Ordered after that stripping
    explicitly rather than by definition order, since it is the variable being
    stripped that this sets.
    """
    root = tmp_path / "harnesses"
    root.mkdir()
    monkeypatch.setenv(HARNESSES_DIR_ENV, str(root))
    clear_user_harness_cache()
    yield root
    clear_user_harness_cache()


@pytest.fixture
def platform_root(tmp_path, monkeypatch):
    root = tmp_path / "platform"
    monkeypatch.setattr(store, "PLATFORM_DIR", str(root))
    before = set(threading.enumerate())
    yield root
    end_spawned_sessions(before)


def test_the_reaper_waits_on_every_watcher_spawn_names():
    """tests/spawn_reaping matches watchers by name; a rename would disable it silently."""
    names = re.findall(r'name=f"(lmer-platform-watch[^"{]*)', inspect.getsource(spawn))
    assert names and set(names) == {WATCHER_PREFIX}, names


@pytest.fixture
def fake_lmer(tmp_path):
    """A stub standing in for `lmer`: prints, then exits with a chosen code.

    ``FAKE_LMER_SESSION_LOG`` makes it stand in for a session image new enough to
    write the session's own log (#150); left unset it is an older image, which is
    the state a mixed fleet is permanently in.

    With ``FAKE_LMER_TRANSCRIPT`` set it also stands in for the *harness*, writing
    that text as a JSONL transcript. The host directory is not passed in — it is
    read out of the ``--mount-dir`` argument the stub was launched with, and the
    subdirectory mirrors the per-workspace level the harness keeps. So a mount
    argument that is malformed, points at a directory that does not exist, or
    points somewhere the platform will not look for it fails the test that asserts
    on the transcript, rather than being asserted about in a comment.

    A spawn passes more than one ``--mount-dir`` (the transcript and the ask
    channel, T23), so the stub picks the mount by its *container destination*
    rather than taking whichever came last — the same way the harness inside
    would find its projects directory.
    """
    script = tmp_path / "fake-lmer"
    script.write_text(
        "#!/bin/sh\n"
        'echo "fake lmer started: $*"\n'
        'if [ -n "$FAKE_LMER_PORTS_JSON" ] && [ -n "$LMER_PLATFORM_PORTS_FILE" ]; then\n'
        '  printf "%s" "$FAKE_LMER_PORTS_JSON" > "$LMER_PLATFORM_PORTS_FILE"\n'
        "fi\n"
        'if [ -n "$FAKE_LMER_TRANSCRIPT" ]; then\n'
        '  spec=""; prev=""\n'
        '  for arg in "$@"; do\n'
        '    if [ "$prev" = "--mount-dir" ]; then\n'
        '      case "$arg" in\n'
        f'        *:{transcripts.CONTAINER_TRANSCRIPT_DIR}:*) spec="$arg" ;;\n'
        "      esac\n"
        "    fi\n"
        '    prev="$arg"\n'
        "  done\n"
        '  host_dir="${spec%%:*}"\n'
        '  if [ -d "$host_dir" ]; then\n'
        '    mkdir -p "$host_dir/-workspace"\n'
        '    printf "%s" "$FAKE_LMER_TRANSCRIPT" > "$host_dir/-workspace/session.jsonl"\n'
        "  fi\n"
        "fi\n"
        # The ask channel's two halves as the child actually sees them: it finds
        # the mount by destination and records the env var's value through it, so
        # a mount without the variable (or the other way round) fails a test
        # rather than being asserted about in a comment.
        'ask_spec=""; prev=""\n'
        'for arg in "$@"; do\n'
        '  if [ "$prev" = "--mount-dir" ]; then\n'
        "    case \"$arg\" in\n"
        f'      *:{ask.CONTAINER_ASK_DIR}:*) ask_spec="$arg" ;;\n'
        "    esac\n"
        "  fi\n"
        '  prev="$arg"\n'
        "done\n"
        'ask_host="${ask_spec%%:*}"\n'
        'if [ -n "$ask_host" ] && [ -d "$ask_host" ]; then\n'
        '  printf "%s" "${LMER_ASK_DIR-<unset>}" > "$ask_host/child-saw-env"\n'
        "fi\n"
        # The upload store's two halves, recorded the same way and for the same
        # reason (#246): a mount without the variable is a store no agent is told
        # to read, and a variable without the mount is an agent sent to an empty
        # directory.
        'up_spec=""; prev=""\n'
        'for arg in "$@"; do\n'
        '  if [ "$prev" = "--mount-dir" ]; then\n'
        "    case \"$arg\" in\n"
        f'      *:{uploads.CONTAINER_UPLOADS_DIR}:*) up_spec="$arg" ;;\n'
        "    esac\n"
        "  fi\n"
        '  prev="$arg"\n'
        "done\n"
        'up_host="${up_spec%%:*}"\n'
        'if [ -n "$up_host" ] && [ -d "$up_host" ]; then\n'
        '  printf "%s" "${LMER_UPLOADS_DIR-<unset>}" > "$up_host/child-saw-env"\n'
        "fi\n"
        # With FAKE_LMER_SESSION_LOG set the stub stands in for a *newer image*:
        # one whose in-container supervisor writes the session's own log into the
        # directory the platform mounted for it. Without it the stub is an older
        # image, which is the case the read path must keep handling forever — so
        # the default is deliberately the one that writes nothing.
        'if [ -n "$FAKE_LMER_SESSION_LOG" ]; then\n'
        '  log_spec=""; prev=""\n'
        '  for arg in "$@"; do\n'
        '    if [ "$prev" = "--mount-dir" ]; then\n'
        "      case \"$arg\" in\n"
        # spawn's copy of the constant, because that is what built the mount this
        # stub is matching — the suite redirects the *writer's* copy away from the
        # live session log (``_isolate_session_log_dir``).
        f'        *:{spawn.CONTAINER_SESSION_LOG_DIR}:*) log_spec="$arg" ;;\n'
        "      esac\n"
        "    fi\n"
        '    prev="$arg"\n'
        "  done\n"
        '  log_host="${log_spec%%:*}"\n'
        '  if [ -d "$log_host" ]; then\n'
        f'    printf "%s" "$FAKE_LMER_SESSION_LOG" > "$log_host/{supervisor.SESSION_LOG_NAME}"\n'
        "  fi\n"
        "fi\n"
        # Staying alive is how a test keeps the registry entry around: a clean
        # exit reaps it, which would otherwise race any assertion about it.
        'if [ -n "$FAKE_LMER_SLEEP" ]; then sleep "$FAKE_LMER_SLEEP"; fi\n'
        'exit "${FAKE_LMER_EXIT:-0}"\n',
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


@pytest.fixture
def config(platform_root, fake_lmer):
    return cfg.load({"lmer_bin": str(fake_lmer)})


def request_for(**overrides):
    payload = {
        "taskdef": "develop",
        "target": "https://gitlab.example.com/agents/global/-/work_items/141",
        "repo_url": "https://gitlab.example.com/agents/global.git",
    }
    payload.update(overrides)
    return spawn.SpawnRequest(**payload)


def wait_for(predicate, timeout=5.0):
    """Poll until *predicate* holds — the drain thread finishes asynchronously."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


# --- request validation -----------------------------------------------------

@pytest.mark.parametrize("overrides", [
    {"taskdef": ""}, {"taskdef": "   "}, {"ports": -1},
    {"ports": "two"}, {"ports": True},
    # Blank is no target, and with no repo_url there is nothing to launch.
    {"target": " ", "repo_url": None}, {"target": "\t\n ", "repo_url": None},
])
def test_invalid_requests_are_rejected(config, overrides):
    with pytest.raises(spawn.SpawnError):
        spawn.spawn_session(config, request_for(**overrides))


@pytest.mark.parametrize("target", ["", " ", "\t\n "])
def test_an_empty_target_is_valid_beside_a_repo_url(config, target):
    """A spawn may name its repository with repo_url and carry no target
    (spec §6.5): the target positional is omitted, not emitted empty — and a
    blank target is no target, never a whitespace positional."""
    repo_url = "https://gitlab.example.com/agents/global.git"
    validated = request_for(target=target, repo_url=repo_url).validate()
    assert validated.target is None
    command = spawn._build_command(config, validated)
    assert target not in command
    assert f"{spawn.REPO_FLAG}={repo_url}" in command


def test_invalid_kind_is_rejected(config):
    with pytest.raises(spawn.SpawnError, match="invalid session kind"):
        spawn.spawn_session(config, request_for(), kind="supervisor")


# --- executable resolution --------------------------------------------------

def test_configured_lmer_bin_wins(config, fake_lmer):
    assert spawn.resolve_lmer_bin(config) == str(fake_lmer)


def test_missing_lmer_is_a_clear_error(platform_root, monkeypatch):
    monkeypatch.setattr(spawn.shutil, "which", lambda _name: None)
    with pytest.raises(spawn.SpawnError, match="cannot find the `lmer` executable"):
        spawn.resolve_lmer_bin(cfg.load())


def test_unstartable_command_reports_cleanly(platform_root, tmp_path):
    config = cfg.load({"lmer_bin": str(tmp_path / "does-not-exist")})
    with pytest.raises(spawn.SpawnError, match="cannot start"):
        spawn.spawn_session(config, request_for())


# --- run identity -----------------------------------------------------------

def test_run_identity_is_predicted_before_the_container_writes_anything(config):
    host, project, slug = spawn.derive_run_identity(
        request_for(), "https://gitlab.example.com/agents/global.git"
    )
    assert (host, project) == ("gitlab.example.com", "agents/global")
    assert slug.startswith("develop-")


def test_run_identity_tolerates_an_unparseable_repo(config):
    host, project, slug = spawn.derive_run_identity(request_for(), "")
    assert (host, project) == (None, None)
    assert slug


def test_ssh_repo_urls_resolve(config):
    host, project, _ = spawn.derive_run_identity(
        request_for(), "git@gitlab.example.com:agents/global.git"
    )
    assert (host, project) == ("gitlab.example.com", "agents/global")


# --- one project, one identity, whichever remote it was reached through ------
#
# A project with ``remotes:`` is reachable at more than one URL (D8), and the
# CONTAINER places its record by the registry's UNION of ``repo:`` + ``remotes:``
# — so a launch through the secondary writes under the same project as one
# through the primary. The identity derived from the launch URL verbatim did
# not: the run was TRACKED under the secondary and LISTED (by the mirror walk,
# which keys on ``repo:``) under the primary, one directory answering to two
# keys. The adoption picker then offered a run this orchestrator had just
# spawned, adopting it wrote a second index entry for that one directory, and
# the one-run-one-session refusal did not see the two launches as one run.
#
# The fold closes all three at the point identity is derived, so the two halves
# agree by construction rather than by a lookup on every read path.

#: The manifest's own spelling of a two-remote project. Scheme-less because that
#: is what ``lmer_schema`` writes and compares (D21) — and deliberately not a
#: spelling ``_parse_repo_url`` can read, which is the trap
#: :func:`test_the_fold_reads_the_registrys_own_spelling` pins.
REGISTERED_PRIMARY = "gitlab.example.com/acme/widgets"
REGISTERED_SECONDARY = "github.com/acme/widgets"

#: The two URLs a launch arrives with, and the identity each parses to on its own.
PRIMARY_URL = "ssh://git@gitlab.example.com/acme/widgets.git"
SECONDARY_URL = "https://github.com/acme/widgets.git"
PRIMARY_IDENTITY = ("gitlab.example.com", "acme/widgets")
SECONDARY_IDENTITY = ("github.com", "acme/widgets")

#: One task, launched either way — only the remote differs, which is the whole
#: variable under test.
WIDGETS_TARGET = "https://gitlab.example.com/acme/widgets/-/work_items/42"


def plant_manifest(config, projects, *, name="example-plexus"):
    """A ``_lmer.yaml`` at the mirror root — the registry IS the identity (D8)."""
    config.mirror_path.mkdir(parents=True, exist_ok=True)
    (config.mirror_path / "_lmer.yaml").write_text(
        yaml.safe_dump({"schema": 1, "name": name, "projects": projects}),
        encoding="utf-8",
    )
    return config.mirror_path / "_lmer.yaml"


def register_widgets(config):
    """The mirror of a plexus that knows ``widgets`` at both of its remotes."""
    return plant_manifest(config, {
        "widgets": {"repo": REGISTERED_PRIMARY, "remotes": [REGISTERED_SECONDARY]},
    })


def widgets_request(repo_url):
    return request_for(target=WIDGETS_TARGET, repo_url=repo_url)


def test_a_launch_through_a_secondary_remote_is_identified_by_the_primary(config):
    """The run is filed where its record lands: under the project's ``repo:``.

    The container resolves placement across the registry's union, so this launch
    writes into ``widgets/`` either way; deriving the identity from the launch URL
    verbatim tracked it under ``github.com/acme/widgets`` while the walk listed
    the very same directory under ``gitlab.example.com/acme/widgets``.
    """
    register_widgets(config)

    host, project, slug = spawn.derive_run_identity(
        widgets_request(SECONDARY_URL), SECONDARY_URL, config
    )

    assert (host, project) == PRIMARY_IDENTITY
    assert slug.startswith("develop-"), "the fold is about the repo, not the slug"


def test_a_launch_through_the_primary_remote_is_unmoved(config):
    """The paired half: folding to the primary must be identity ON the primary,
    or the fix would re-key every run that was already right."""
    register_widgets(config)

    host, project, _slug = spawn.derive_run_identity(
        widgets_request(PRIMARY_URL), PRIMARY_URL, config
    )

    assert (host, project) == PRIMARY_IDENTITY


def test_the_fold_reads_the_registrys_own_spelling(config):
    """``repo:`` is canonical and scheme-less, and the URL parser cannot read it.

    Fed to ``_parse_repo_url`` a ``repo:`` yields ``(None, None)``, which is not a
    smaller version of this bug but a bigger one: an identity-less spawn is not
    tracked AT ALL (:func:`spawn._untracked_run_warning`), so its row leaves the
    fleet view when the session exits. The fold therefore goes through the ONE
    normalizer (D21, ``workrepo._identity_from_repo``), and this pins the outcome
    rather than the route.
    """
    register_widgets(config)
    assert _parse_repo_url(REGISTERED_PRIMARY) == (None, None), (
        "the trap this guards is gone — re-read the fold"
    )

    host, project, _slug = spawn.derive_run_identity(
        widgets_request(SECONDARY_URL), SECONDARY_URL, config
    )

    assert (host, project) == PRIMARY_IDENTITY


def _no_mirror(config):
    """An orchestrator whose mirror has never been cloned."""


def _mirror_without_a_manifest(config):
    """A legacy work repo: a mirror, and no ``_lmer.yaml`` anywhere in it."""
    config.mirror_path.mkdir(parents=True, exist_ok=True)


def _unusable_manifest(config):
    config.mirror_path.mkdir(parents=True, exist_ok=True)
    (config.mirror_path / "_lmer.yaml").write_text(
        "schema: 1\nname: example\nprojects: [this is not a mapping]\n",
        encoding="utf-8",
    )


def _manifest_this_build_cannot_read(config):
    """A manifest from a newer writer: present, parseable, and refused."""
    plant_manifest(config, {"widgets": {"repo": REGISTERED_PRIMARY}},
                   name="example-plexus")
    path = config.mirror_path / "_lmer.yaml"
    path.write_text(
        path.read_text(encoding="utf-8").replace("schema: 1", "schema: 99"),
        encoding="utf-8",
    )


def _a_project_the_registry_does_not_know(config):
    plant_manifest(config, {"other": {"repo": "gitlab.example.com/acme/other"}})


@pytest.mark.parametrize("arrange", [
    _no_mirror,
    _mirror_without_a_manifest,
    _unusable_manifest,
    _manifest_this_build_cannot_read,
    _a_project_the_registry_does_not_know,
], ids=lambda fn: fn.__name__.lstrip("_"))
def test_the_fold_degrades_to_the_launch_urls_own_identity(config, arrange):
    """Best-effort, and never a refusal: every way the registry can fail to answer
    leaves the identity exactly as it was before the fold existed.

    A spawn that failed because the mirror was cold would be a worse bug than the
    two keys this fixes — the run would not start at all, where today it starts
    and is merely keyed twice.
    """
    arrange(config)

    host, project, slug = spawn.derive_run_identity(
        widgets_request(SECONDARY_URL), SECONDARY_URL, config
    )

    assert (host, project) == SECONDARY_IDENTITY
    assert slug, "an unanswerable fold must not cost the run its slug either"


def test_a_mirror_that_cannot_be_read_costs_the_fold_and_not_the_session(
    config, monkeypatch
):
    """The catch is deliberately broad and deliberately here rather than around
    the spawn: a mirror the daemon trips over must cost this one lookup, leaving
    the session to start under the identity its own URL names."""
    register_widgets(config)

    def unreadable(_root):
        raise OSError("permission denied")

    monkeypatch.setattr(workrepo, "load_registry", unreadable)

    host, project, slug = spawn.derive_run_identity(
        widgets_request(SECONDARY_URL), SECONDARY_URL, config
    )

    assert (host, project) == SECONDARY_IDENTITY
    assert slug


def test_a_spawn_with_no_config_derives_exactly_what_it_always_did(config):
    """The manifest reaches the fold through the caller's config, so a caller
    that has none (or has not been given one) keeps today's answer rather than
    losing an identity to an argument it did not pass."""
    register_widgets(config)

    host, project, _slug = spawn.derive_run_identity(
        widgets_request(SECONDARY_URL), SECONDARY_URL
    )

    assert (host, project) == SECONDARY_IDENTITY


def test_a_run_reached_through_either_remote_still_gets_one_session(config):
    """Symptom C of the two keys: ``_refuse_if_run_is_live`` matches on the
    derived identity, so before the fold a second launch of one run through the
    OTHER remote was not refused — two containers, one run, both claiming its
    owner slot and writing its state.
    """
    register_widgets(config)
    host, project, slug = spawn.derive_run_identity(
        widgets_request(PRIMARY_URL), PRIMARY_URL, config
    )
    registry.register(
        "s-live", pid=os.getpid(),
        run={"host": host, "project": project, "slug": slug},
    )

    with pytest.raises(spawn.RunAlreadyLive):
        spawn.spawn_session(config, widgets_request(SECONDARY_URL))

    assert len(registry.list_sessions(live_only=False)) == 1, (
        "the second launch started a session for a run that already had one"
    )


# --- spawning ---------------------------------------------------------------

def test_spawn_registers_tracks_and_logs(config, monkeypatch):
    # The stub must outlive the assertion. `registry.read_session` reads the entry
    # the watcher REAPS on a clean exit, so without this the stub exits first under
    # load and the entry is legitimately gone — green on an idle machine, red in a
    # gate run. `runs.get_tracked` below needs no such help: the tracked index is
    # durable and survives the reap, which is why only half of this test raced.
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    result = spawn.spawn_session(config, request_for())

    entry = registry.read_session(result.session_id)
    assert entry is not None
    assert entry["pid"] == result.pid
    assert entry["task"]["taskdef"] == "develop"
    assert entry["run"]["host"] == "gitlab.example.com"
    assert entry["log_path"] == str(result.log_path)

    try:
        tracked = runs.get_tracked("gitlab.example.com", "agents/global", result.slug)
        assert tracked is not None, (
            "a spawned run must appear in this orchestrator's view"
        )
        assert tracked.source == "spawned"
        assert tracked.last_session_id == result.session_id
    finally:
        os.kill(result.pid, 9)


def test_spawn_writes_the_pty_log(config):
    result = spawn.spawn_session(config, request_for())
    assert wait_for(lambda: result.log_path.is_file() and result.log_path.stat().st_size)
    assert "fake lmer started" in result.log_path.read_text(encoding="utf-8")


def test_log_outlives_the_session(config):
    """The log is the scrollback source (D16), so it must survive the exit."""
    result = spawn.spawn_session(config, request_for())
    assert wait_for(lambda: registry.read_session(result.session_id) is None)
    # Waited for, not asserted outright, because the reap and the tee are
    # different threads: `_watch` removes the entry the moment `Popen.wait`
    # returns, while `_drain` may still be between its `open` and its first
    # write. That lag is the code's documented behaviour, not a defect — it is
    # exactly why `follow_log` drains once more after a grace tick — so a bare
    # assertion here tests thread scheduling rather than the property. On a
    # loaded runner it loses: CI pipeline 1448 caught the file present with
    # `st_size=0`, while `test_spawn_writes_the_pty_log` above, which waits,
    # passed 20ms earlier in the same run.
    assert wait_for(
        lambda: result.log_path.is_file() and result.log_path.stat().st_size > 0
    )


def test_command_always_exposes_the_control_plane(config):
    """No request can turn --fastapi off: an unwritable session is uncontrollable.

    Two *different* targets, because one run may only have one session: the same
    taskdef and target twice derives one run identity, and the second spawn is
    refused for that reason rather than for anything to do with this flag.
    """
    plain = spawn.spawn_session(config, request_for())
    assert "--fastapi" in plain.command

    with_extras = spawn.spawn_session(config, request_for(
        target="https://gitlab.example.com/agents/global/-/work_items/142",
        extra_args=("--verbose",),
    ))
    assert "--fastapi" in with_extras.command


def test_command_includes_optional_flags(config):
    result = spawn.spawn_session(
        config, request_for(preset="sol-review", harness="codex", ports=2)
    )
    assert result.command[1:3] == ["develop", request_for().target]
    assert "--preset" in result.command and "sol-review" in result.command
    assert "--harness" in result.command and "codex" in result.command
    assert "--ports" in result.command and "2" in result.command


def test_extra_args_are_appended(config):
    result = spawn.spawn_session(config, request_for(extra_args=("--verbose",)))
    assert result.command[-1] == "--verbose"


def test_repo_url_falls_back_to_environment(config, monkeypatch):
    monkeypatch.setenv("LMER_REPO_URL", "https://gitlab.example.com/agents/other.git")
    result = spawn.spawn_session(config, request_for(repo_url=None))
    assert result.project == "agents/other"


# --- the run's repo of record vs. what its identity is derived from ----------
#
# Two claims, and only one of them is written down. The recorded URL lands in the
# registry entry and in the tracked index, where `resume` then believes it — which
# is why it refuses to invent one. An identity URL only has to parse back to the
# run's own host and project, which is all `derive_run_identity` needs, so a
# caller that can reconstruct that much (answer.py, for an adopted run) can join a
# session to its run without leaving a URL nobody supplied behind.

IDENTITY_URL = "https://gitlab.example.com/agents/global"


def test_an_identity_url_is_derived_from_but_never_recorded(config):
    result = spawn.spawn_session(
        config, request_for(repo_url=None, identity_repo_url=IDENTITY_URL)
    )
    assert (result.host, result.project) == ("gitlab.example.com", "agents/global")

    tracked = runs.get_tracked(result.host, result.project, result.slug)
    assert tracked is not None, "the session must still be joined to its run"
    assert tracked.repo is None, (
        "a URL the caller could only reconstruct must not become the run's repo of "
        "record — every later verb believes that field, and resume asks for it "
        "rather than guessing"
    )


def test_the_entry_of_a_session_with_only_an_identity_url_records_no_repo(
    config, monkeypatch
):
    """The index is not the only place a spawn writes the URL it was handed."""
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    result = spawn.spawn_session(
        config, request_for(repo_url=None, identity_repo_url=IDENTITY_URL)
    )
    try:
        assert registry.read_session(result.session_id)["task"]["repo"] is None
    finally:
        os.kill(result.pid, 9)


def test_a_recorded_repo_url_wins_over_an_identity_url(config):
    """Given both, the evidence beats the reconstruction — for identity too."""
    result = spawn.spawn_session(config, request_for(
        repo_url="https://gitlab.example.com/agents/global.git",
        identity_repo_url="https://gitlab.example.com/agents/elsewhere",
    ))
    assert result.project == "agents/global"
    assert runs.get_tracked(result.host, result.project, result.slug).repo == (
        "https://gitlab.example.com/agents/global.git"
    )


def test_an_identity_url_stops_the_environment_fallback(config, monkeypatch):
    """A caller that reconstructed the identity is not asking for the daemon's.

    The fallback would otherwise derive the run from a URL that has nothing to do
    with it *and* record that URL as its repo — the same invented-URL problem,
    sourced from the daemon's shell instead of from a reconstruction.
    """
    monkeypatch.setenv("LMER_REPO_URL", "https://gitlab.example.com/agents/other.git")
    result = spawn.spawn_session(
        config, request_for(repo_url=None, identity_repo_url=IDENTITY_URL)
    )
    assert result.project == "agents/global"
    assert runs.get_tracked(result.host, result.project, result.slug).repo is None


def test_a_no_repo_request_does_not_fall_back_to_the_environment(config, monkeypatch):
    """"No URL supplied" and "no repository" are different requests (spec D17).

    The assistant sets the second one deliberately; with only an absent repo_url
    to go on, the fallback fires whenever the daemon's shell exported
    LMER_REPO_URL and the session is filed under a repository it has no checkout
    of.
    """
    monkeypatch.setenv("LMER_REPO_URL", "https://gitlab.example.com/agents/other.git")
    result = spawn.spawn_session(config, request_for(repo_url=None, no_repo=True))

    assert (result.host, result.project) == (None, None)
    assert runs.list_tracked() == [], (
        "a session with no repository has no run to file under one"
    )


@pytest.mark.parametrize("overrides", [
    {"repo_url": "https://gitlab.example.com/agents/global.git"},
    {"repo_url": None, "identity_repo_url": IDENTITY_URL},
])
def test_no_repo_together_with_a_repo_url_is_refused(config, overrides):
    """Incoherent rather than a precedence question, so it is said out loud."""
    with pytest.raises(spawn.SpawnError, match="no_repo is set together with"):
        spawn.spawn_session(config, request_for(no_repo=True, **overrides))
    assert registry.list_sessions(live_only=False) == []


def test_session_without_run_identity_is_still_registered(config, caplog, monkeypatch):
    # The stub has to outlive the assertion. Without this it exits immediately, the
    # watcher thread reaps the entry, and `read_session` races it — green on an idle
    # machine and red under load, which is exactly how it failed in a gate run. The
    # stub's own comment names this; see FAKE_LMER_SLEEP where it is defined.
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    result = spawn.spawn_session(config, request_for(repo_url="not-a-url"))

    try:
        assert registry.read_session(result.session_id) is not None
        assert runs.list_tracked() == [], "an unidentifiable run must not be invented"
        assert any("platform_spawn_untracked_run" in r.message for r in caplog.records)
    finally:
        os.kill(result.pid, 9)


# --- the identity in the target (T28) ----------------------------------------
#
# `lmer develop <MR-url>` needs no repo flag because the repository is nearly
# always *in* the target, and the run dialog leaves the field blank as a matter of
# course. A spawn that gave up on the identity there was not merely missing a
# nicety: with no host/project the run is never tracked, so its only record is the
# registry entry — which a clean exit removes, taking the row out of the fleet view
# and leaving nothing behind but a log line.
#
# A plain repository-URL target is evidence and is recorded. A resource target is
# read as an identity using the same helper `lmer` runs on it, but its derived URL
# remains a reconstruction (and in the GitLab case a tokenised one). Recording
# that reconstruction is what answer.py's `_identity_repo_url` docstring explains
# at length would silently satisfy `resume.RepoUrlRequired` forever after.

#: A target whose project name ends in one of the characters `.git` is made of.
#: Named because the parity test below cannot see what was wrong with it: until
#: T48 the shared parser's SSH branch removed the suffix with ``rstrip(".git")``,
#: so this one's identity was the truncated `group/subgroup/projec` — on *both*
#: sides, which is precisely why parity held while the name was wrong. Not a
#: corner case either: hyphenated tool-style names (`group/example-doc-bot`) and
#: projects named after a domain (`group/example.net`) end that way as a matter
#: of course.
GIT_CHAR_TAILED_TARGET = (
    "https://gitlab.example.com/group/subgroup/project/-/issues/12"
)

#: Resource URLs a target realistically is, one per shape the shared helper knows.
DERIVABLE_TARGETS = [
    "https://gitlab.example.com/agents/global/-/work_items/141",
    "https://gitlab.example.com/agents/global/-/merge_requests/7",
    GIT_CHAR_TAILED_TARGET,
    "https://github.com/owner/repo/pull/9",
]

#: Plain repository URLs are already clone targets, not resource URLs from which
#: a clone target has to be reconstructed. Both URL spellings the shared parser
#: supports are pinned because they take different branches.
PLAIN_REPO_TARGETS = [
    "https://gitlab.example.com/agents/global",
    "https://gitlab.example.com/agents/global.git",
    "git@gitlab.example.com:agents/global.git",
    "ssh://git@gitlab.example.com/agents/global.git",
]

#: Content inside a repository — a tree, a file, a wiki page (#523; a
#: ``reference`` to the classifier). Not a clone URL and not a work item, but
#: the repository it belongs to is in the URL and the shared helper reads it
#: out (``repository_of``), so these identify the run exactly as
#: DERIVABLE_TARGETS do — and, like them, record no repository: the derived
#: URL is a reconstruction, not evidence. Until A1-wave0.repository-of these
#: were NON_REPO_URL_TARGETS and stayed untracked.
REFERENCE_TARGETS = [
    "https://gitlab.example.com/agents/global/-/tree/main",
    "https://gitlab.example.com/agents/global/-/blob/main/README.md",
    "https://gitlab.example.com/agents/global/-/wikis/home",
    "https://github.com/owner/repo/tree/main",
]

#: URL-shaped targets that are neither repository roots nor content inside
#: one. Before #255 these remained untracked and produced the actionable
#: warning; recognising repo targets must not turn web pages or unsupported
#: transports into persistent clone records.
NON_REPO_URL_TARGETS = [
    "https://gitlab.example.com/group/project/-/pipelines/1691",
    "https://docs.example.com/guide/getting-started",
    "ftp://gitlab.example.com/group/project",
]

#: Targets that name no repository at all: the residual case, and the one the
#: warning exists for.
UNDERIVABLE_TARGETS = ["feature/some-branch", "make the flaky test stop", "v1.2.3"]

#: A token in the shape a host token has. Present in the daemon's environment is
#: the *normal* state for an orchestrator (it pulls the work repo with one), and
#: it is what makes the derived URL a credential.
HOST_TOKEN = "glpat-not-a-real-token-000"
TOKEN_ENV = "GITLAB_TOKEN_gitlab_example_com"


@pytest.fixture
def no_host_tokens(monkeypatch):
    """No token for any host: the derivation answers in SSH shape.

    Ambient ``GITLAB_TOKEN*`` is not stripped by ``strip_lmer_env`` (it is not an
    ``LMER_`` name), and a developer machine running this suite has one — so a
    test about the token-less spelling has to say so.
    """
    for name in list(os.environ):
        if name.startswith(("GITLAB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN")):
            monkeypatch.delenv(name, raising=False)


@pytest.fixture
def host_token(monkeypatch, no_host_tokens):
    """Exactly one host token, for gitlab.example.com."""
    monkeypatch.setenv(TOKEN_ENV, HOST_TOKEN)
    return HOST_TOKEN


def lmer_would_export(target):
    """``(host, project)`` ``lmer`` itself exports for *target*, via its own chain.

    Not a re-implementation to compare against: these are the CLI's functions in
    the CLI's order — derive from the target, normalize, inject a host token,
    parse — which is how ``cli.main`` fills ``LMER_REPO_HOST`` /
    ``LMER_REPO_PROJECT`` (``cli.py``, the block just before the container env
    dict). Those two are what the container files the run directory under, so this
    is the only thing the platform's prediction can be checked against without a
    container: if the two disagree the platform tracks a row for a run directory
    that never appears.

    Deliberately compared as *parity* rather than against expected literals: the
    platform must reproduce the container's answer, not a better one. That is
    also why it survived T48, which fixed a wart in the shared parser's SSH branch
    (``rstrip(".git")`` ate trailing ``.git`` characters, so ``group/project``
    read back as ``group/projec``) — the two sides moved together, as they must.
    What parity cannot see is the name itself being wrong, which is what
    test_a_project_name_ending_in_a_git_character_is_not_truncated pins.
    """
    from lmer_cli.cli import _derive_repo_url_from_task_target, _parse_repo_url
    from lmer_cli.resolve import normalize_repo_url
    from lmer_cli.tokens import _inject_gitlab_token_if_available

    derived = _derive_repo_url_from_task_target(target)
    url, _local = normalize_repo_url(derived or target, Path.cwd(), None)
    return _parse_repo_url(_inject_gitlab_token_if_available(url))


@pytest.mark.parametrize("target", DERIVABLE_TARGETS)
def test_a_target_that_carries_the_repository_identifies_the_run(config, target):
    """The bug, from the outside: no repo URL anywhere, and the run is tracked."""
    result = spawn.spawn_session(config, request_for(repo_url=None, target=target))

    assert (result.host, result.project) != (None, None)
    tracked = runs.get_tracked(result.host, result.project, result.slug)
    assert tracked is not None, (
        "a run with no identity is never recorded, so its row disappears with the "
        "session that was carrying it"
    )
    assert tracked.source == "spawned"
    assert tracked.last_session_id == result.session_id


@pytest.mark.parametrize("target", PLAIN_REPO_TARGETS)
def test_a_plain_repo_url_target_is_recorded_and_tracks_the_run(config, target):
    """A repository URL target is supplied repository evidence, not a guess."""
    result = spawn.spawn_session(config, request_for(repo_url=None, target=target))

    assert (result.host, result.project) == (
        "gitlab.example.com", "agents/global"
    )
    tracked = runs.get_tracked(result.host, result.project, result.slug)
    assert tracked is not None
    assert tracked.repo == target
    assert result.warning is None


def test_the_entry_records_a_plain_repo_url_target(config, monkeypatch):
    """The registry and tracked index carry the same supplied repository."""
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    target = PLAIN_REPO_TARGETS[0]
    result = spawn.spawn_session(config, request_for(repo_url=None, target=target))
    try:
        assert registry.read_session(result.session_id)["task"]["repo"] == target
        assert runs.get_tracked(
            result.host, result.project, result.slug
        ).repo == target
    finally:
        os.kill(result.pid, 9)


@pytest.mark.parametrize("target", REFERENCE_TARGETS)
@pytest.mark.parametrize("tokens", ["with a host token", "without one"])
def test_a_reference_target_identifies_the_run_as_lmer_will_export_it(
    config, monkeypatch, target, tokens, no_host_tokens
):
    """#523, from the platform's side: a document URL carries its repository.

    The DERIVABLE_TARGETS contract, on a third shape of target: the identity is
    the one ``lmer`` exports (parity, under both token states, because the
    helper answers in a different spelling for each), and nothing is recorded as
    the repository of record — the derived URL is a reconstruction.
    """
    if tokens == "with a host token":
        monkeypatch.setenv(TOKEN_ENV, HOST_TOKEN)
    request = request_for(repo_url=None, target=target)

    recorded, identity = spawn._repo_urls(request)
    host, project, _slug = spawn.derive_run_identity(request, identity)

    assert recorded is None
    assert (host, project) != (None, None)
    assert (host, project) == lmer_would_export(target), (
        "the platform predicted a run directory the container will not create"
    )


@pytest.mark.parametrize("target", REFERENCE_TARGETS)
def test_a_reference_target_tracks_the_run_and_clones_from_its_repository(
    config, monkeypatch, target
):
    """And spawned for real: tracked under that identity, cloned from --repo.

    A document URL names the repository its clone comes from (#523), so the
    repository of record is that repository and the launch carries it as
    ``--repo`` rather than making the container reconstruct it from the URL.
    """
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    result = spawn.spawn_session(config, request_for(repo_url=None, target=target))
    try:
        expected = repository_of(target)
        assert (result.host, result.project) == lmer_would_export(target)
        tracked = runs.get_tracked(result.host, result.project, result.slug)
        assert tracked is not None
        assert tracked.source == "spawned"
        assert tracked.repo == expected
        assert registry.read_session(result.session_id)["task"]["repo"] == expected
        assert result.command[-1] != ""
        assert target in result.command, "the document target stays the positional"
        assert repository_of(target) == expected
    finally:
        os.kill(result.pid, 9)


@pytest.mark.parametrize("target", NON_REPO_URL_TARGETS)
def test_a_url_shaped_non_repo_target_is_refused(config, target):
    """An ``other`` target is context only: without a repository it is refused
    (spec §6.5), never spawned untracked."""
    with pytest.raises(spawn.SpawnError, match="not a repository"):
        spawn.spawn_session(config, request_for(repo_url=None, target=target))
    assert runs.list_tracked() == []


@pytest.mark.parametrize(("target", "clean", "secret"), [
    (
        f"https://oauth2:{HOST_TOKEN}@gitlab.example.com/agents/global.git",
        "https://gitlab.example.com/agents/global.git",
        HOST_TOKEN,
    ),
    (
        "https://ghp-not-a-real-token@github.com/owner/repo",
        "https://github.com/owner/repo",
        "ghp-not-a-real-token",
    ),
])
def test_embedded_http_credential_is_not_recorded_as_the_run_repo(
    config, monkeypatch, target, clean, secret
):
    """The target may carry transport auth; persistent repo fields may not."""
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    result = spawn.spawn_session(config, request_for(repo_url=None, target=target))
    try:
        entry = registry.read_session(result.session_id)
        tracked = runs.get_tracked(result.host, result.project, result.slug)
        assert entry["task"]["repo"] == clean
        assert tracked.repo == clean
        assert secret not in entry["task"]["repo"]
        assert secret not in tracked.repo
    finally:
        os.kill(result.pid, 9)


@pytest.mark.parametrize("target", DERIVABLE_TARGETS)
@pytest.mark.parametrize("tokens", ["with a host token", "without one"])
def test_the_derived_identity_is_the_one_lmer_will_export(
    config, monkeypatch, target, tokens, no_host_tokens
):
    """Parity with the child, which is the only thing that makes it the right answer.

    Run under both token states because the shared helper answers in a different
    *shape* for each — tokenised HTTPS when it finds a token for the host, SSH when
    it does not — and the platform has to match the container in both.
    """
    if tokens == "with a host token":
        monkeypatch.setenv(TOKEN_ENV, HOST_TOKEN)
    request = request_for(repo_url=None, target=target)

    _recorded, identity = spawn._repo_urls(request)
    host, project, _slug = spawn.derive_run_identity(request, identity)

    assert (host, project) == lmer_would_export(target), (
        "the platform predicted a run directory the container will not create"
    )


@pytest.mark.parametrize("tokens", ["with a host token", "without one"])
def test_a_project_name_ending_in_a_git_character_is_not_truncated(
    config, monkeypatch, tokens, no_host_tokens
):
    """The literal name, which is the one thing parity above cannot check (T48).

    ``group/subgroup/project`` used to be filed as ``group/subgroup/projec``, so
    every run of such a project — `group/example.net`, `group/example-doc-bot`
    — lived under a directory named after a mangled identity. Both token states,
    because only the token-less SSH spelling was broken and a test that passed on
    both spellings for the wrong reason would prove nothing.
    """
    if tokens == "with a host token":
        monkeypatch.setenv(TOKEN_ENV, HOST_TOKEN)
    request = request_for(repo_url=None, target=GIT_CHAR_TAILED_TARGET)

    _recorded, identity = spawn._repo_urls(request)
    host, project, _slug = spawn.derive_run_identity(request, identity)

    assert (host, project) == ("gitlab.example.com", "group/subgroup/project")


@pytest.mark.parametrize("target", DERIVABLE_TARGETS)
def test_a_target_derived_url_is_never_the_run_s_repo_of_record(config, target):
    """Identity, not evidence — the distinction T33 drew, on a third source.

    Recording it would round-trip (it parses back to the identity it produced), so
    it would satisfy every later check: ``resume`` would stop asking for a repo URL
    for this run forever after, on a URL nobody supplied and whose clone transport
    was decided by whichever token the daemon happened to hold.
    """
    result = spawn.spawn_session(config, request_for(repo_url=None, target=target))

    assert runs.get_tracked(result.host, result.project, result.slug).repo is None


@pytest.mark.parametrize("target", DERIVABLE_TARGETS)
def test_the_entry_of_a_target_identified_session_records_no_repo(
    config, monkeypatch, target
):
    """The index is not the only place a spawn writes a URL it was handed."""
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    result = spawn.spawn_session(config, request_for(repo_url=None, target=target))
    try:
        assert registry.read_session(result.session_id)["task"]["repo"] is None
    finally:
        os.kill(result.pid, 9)


def test_a_repository_target_beats_the_daemon_s_own_repo_url(config, monkeypatch):
    """A bare repository URL is the caller naming the clone source, so it becomes
    the repository of record ahead of the daemon's exported LMER_REPO_URL
    (spec §6.5: a repository-class target moves into repo_url).
    """
    monkeypatch.setenv("LMER_REPO_URL", "https://gitlab.example.com/agents/other.git")
    result = spawn.spawn_session(
        config, request_for(repo_url=None, target=PLAIN_REPO_TARGETS[0])
    )

    assert result.project == "agents/global"
    assert runs.get_tracked(result.host, result.project, result.slug).repo == (
        "https://gitlab.example.com/agents/global"
    )


@pytest.mark.parametrize("target", [DERIVABLE_TARGETS[0], PLAIN_REPO_TARGETS[0]])
def test_a_supplied_identity_url_still_beats_the_target(config, target):
    """answer.py's reconstruction is a caller stating where the run already belongs.

    It is filed under a run that exists in the index; the target's project is a
    guess about the same session. Deriving over it would hand the answering
    session a second, differently-keyed row.
    """
    result = spawn.spawn_session(config, request_for(
        repo_url=None,
        identity_repo_url="https://gitlab.example.com/agents/elsewhere",
        target=target,
    ))

    assert result.project == "agents/elsewhere"
    assert runs.get_tracked(result.host, result.project, result.slug).repo is None


@pytest.mark.parametrize("target", [DERIVABLE_TARGETS[0], PLAIN_REPO_TARGETS[0]])
def test_a_no_repo_session_derives_nothing_from_its_target(
    config, monkeypatch, target
):
    """Spec D17 outranks the target, and the assistant is why.

    It spawns with ``no_repo=True`` and a perfectly derivable target; a session
    that structurally has no checkout must not be filed under the repository its
    target happens to name — that row would claim a run nobody is doing.
    """
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    result = spawn.spawn_session(
        config, request_for(repo_url=None, target=target, no_repo=True)
    )
    try:
        assert (result.host, result.project) == (None, None)
        assert runs.list_tracked() == []
        assert registry.read_session(result.session_id)["task"]["repo"] is None
    finally:
        os.kill(result.pid, 9)


# --- the credential the derivation hands back --------------------------------
#
# `cli._derive_repo_url_from_task_target` looks a host token up itself and answers
# `https://oauth2:<token>@host/project.git` when it finds one. An orchestrator
# holds tokens for its own forge as a matter of course, so this is the ordinary
# path rather than an edge case — and the value goes on to be logged, parsed and
# (when it does not parse) quoted back to the caller.

def test_the_credential_in_a_derived_url_is_real(host_token):
    """First, that there is something to scrub: the helper's own answer.

    Asserting that spawn.py calls a scrub would only restate spawn.py.
    """
    from lmer_cli.cli import _derive_repo_url_from_task_target

    assert HOST_TOKEN in _derive_repo_url_from_task_target(DERIVABLE_TARGETS[0])


def test_the_identity_url_read_out_of_a_target_carries_no_credential(host_token):
    assert HOST_TOKEN not in spawn._identity_url_from_target(DERIVABLE_TARGETS[0])


def test_scrubbing_the_derived_url_does_not_cost_the_identity(host_token):
    """Which is what makes scrubbing at the source free rather than a trade.

    ``_parse_repo_url`` reads the host out of the netloc after the ``@``, so the
    stripped URL yields the same host and project — and the same run directory.
    """
    from lmer_cli.cli import _derive_repo_url_from_task_target, _parse_repo_url

    target = DERIVABLE_TARGETS[0]
    assert _parse_repo_url(spawn._identity_url_from_target(target)) == _parse_repo_url(
        _derive_repo_url_from_task_target(target)
    )


def test_the_line_that_explains_where_the_identity_came_from_is_safe_to_paste(
    config, caplog, host_token
):
    """A run filed under a project the request never named needs explaining.

    That line is the one thing standing between an operator and a mystery row, so
    it names the URL — which means the URL has to be one a platform log may hold.
    """
    caplog.set_level("INFO")
    spawn.spawn_session(config, request_for(repo_url=None, target=DERIVABLE_TARGETS[0]))

    derived_lines = [
        r for r in caplog.records
        if "platform_spawn_identity_from_target" in r.message
    ]
    assert derived_lines, "nothing said where the identity came from"
    assert all(HOST_TOKEN not in r.getMessage() for r in caplog.records)


def test_a_token_the_derivation_found_reaches_nothing_that_is_written_down(
    config, monkeypatch, host_token
):
    """Every place a spawn leaves a trace, checked for the token in one go.

    argv is in the list because it is world-readable in ``ps`` — the same reason
    the control token travels in the environment — and the run index, the registry
    entry and the event log because those are files people ``cat`` into tickets.
    """
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    result = spawn.spawn_session(
        config, request_for(repo_url=None, target=DERIVABLE_TARGETS[0])
    )
    try:
        assert result.project == "agents/global", "the identity was still derived"
        written = "\n".join([
            " ".join(result.command),
            json.dumps(result.to_dict()),
            registry.session_path(result.session_id).read_text(encoding="utf-8"),
            json.dumps([entry.to_dict() for entry in runs.list_tracked()]),
            json.dumps(store.read_events()),
        ])
        assert HOST_TOKEN not in written
        assert "oauth2" not in written
    finally:
        os.kill(result.pid, 9)


def test_no_derived_url_reaches_the_child_s_argv_at_all(config, host_token):
    """Not just the credential: the platform passes the child no repository.

    ``lmer`` derives its own clone URL from the target it is given (which is how
    the two identities agree), so a repo URL in argv would be a second copy of a
    fact the child already has — and, for the tokenised spelling, a credential in
    ``ps``.
    """
    target = DERIVABLE_TARGETS[0]
    result = spawn.spawn_session(config, request_for(repo_url=None, target=target))
    command = " ".join(result.command)

    assert spawn._identity_url_from_target(target) not in command
    assert "--repo" not in command
    # And the child still receives the target the identity came out of, as lmer's
    # own parser reads it.
    namespace, rest = parse_args(list(result.command[1:]))
    assert rest == []
    assert namespace.target == [target]


def test_an_unparseable_repo_url_is_not_quoted_back_with_its_credential(config):
    """The residual message names the URL that failed, so it scrubs it first.

    A credentialed URL with no project (a real typo shape) parses to no identity,
    which is how a token would otherwise reach the warning — and the warning goes
    into the daemon's log *and* the spawn's response body.
    """
    leaky = f"https://oauth2:{HOST_TOKEN}@gitlab.example.com/"
    result = spawn.spawn_session(config, request_for(repo_url=leaky))

    assert result.warning and HOST_TOKEN not in result.warning
    assert "gitlab.example.com" in result.warning, "scrubbed, not swallowed"


# --- the residual case, said out loud ----------------------------------------
#
# A branch name or a sentence names no repository, so nothing can be derived and
# the run still has no identity. That case is not rare and it is not visible: the
# session starts, works and looks healthy, and the only symptom is its row leaving
# the fleet view minutes later. So it is reported where the person who typed the
# target will see it, not only in the daemon's log.

@pytest.mark.parametrize("target", UNDERIVABLE_TARGETS)
def test_a_target_nothing_can_be_derived_from_warns_at_spawn_time(
    config, caplog, monkeypatch, target
):
    # Kept asleep for the registry assertion: a clean exit reaps the entry, which
    # is the very disappearance this test is about.
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    result = spawn.spawn_session(config, request_for(repo_url=None, target=target))
    try:
        assert runs.list_tracked() == []
        assert registry.read_session(result.session_id) is not None, (
            "the session is real and running; it is the *run* that is not recorded"
        )
        assert any(
            "platform_spawn_untracked_run" in r.message for r in caplog.records
        )
    finally:
        os.kill(result.pid, 9)


@pytest.mark.parametrize("target", UNDERIVABLE_TARGETS)
def test_the_warning_names_the_consequence_and_travels_with_the_result(config, target):
    """A log line is what this failure already had, and it is what let it through.

    ``SpawnResult.warning`` is echoed by ``POST /api/sessions``, so the operator who
    left the field blank is told what it cost while the target is still in front of
    them.
    """
    result = spawn.spawn_session(config, request_for(repo_url=None, target=target))

    assert result.warning, "a spawn that lost the run said nothing about it"
    assert "not tracked" in result.warning
    assert "disappears when it exits" in result.warning
    assert target in result.warning, "the operator cannot fix a target it does not name"
    assert result.to_dict()["warning"] == result.warning


def test_an_identified_run_carries_no_warning(config):
    """Otherwise the warning is decoration and gets read as such."""
    result = spawn.spawn_session(config, request_for())

    assert result.warning is None
    assert result.to_dict()["warning"] is None


def test_a_no_repo_session_is_not_warned_about_a_run_it_never_had(config, caplog):
    """Spec D17 is the designed case, not a lost run.

    The assistant spawns one on every daemon start. A warning that fires there too
    is a warning operators learn to skip past — which is how the real one went
    unnoticed in the first place.
    """
    caplog.set_level("INFO")
    result = spawn.spawn_session(config, request_for(repo_url=None, no_repo=True))

    assert result.warning is None
    assert not any(
        "platform_spawn_untracked_run" in r.message for r in caplog.records
    )
    assert any("platform_spawn_no_repo_session" in r.message for r in caplog.records)


# The run dialog's repo-URL prefill, the hint beside that field and the warning the
# dialog repeats used to be pinned here. They are about `GET /api/spawn-options` and
# AddRun.vue, and they landed in this file only because
# tests/test_platform_addrun.py — which owns that route and this form's markup —
# was outside T28's file scope. T48 moved them there: see its "the URL a blank repo
# field falls back to" section and the markup section that follows it. The warning
# itself is still tested here, where it is produced.

# --- exit handling ----------------------------------------------------------
#
# Two situations, two different tools, and picking the wrong one is how three
# tests in this suite came to race the watcher thread:
#
#   "the entry still exists"  -> keep the stub alive (FAKE_LMER_SLEEP), because
#                                there is no event meaning "the exit has NOT
#                                happened yet" and never will be.
#   "the exit was processed"  -> spawn.wait_for_exit_recorded(), which returns
#                                once the watcher has finished recording the
#                                ending — entry removed or kept, transcript
#                                scrubbed. A fact to await, not a poll to win.
#
# Prefer the event over `wait_for(lambda: ...)` where it applies: polling asks
# "has it changed yet?" repeatedly and passes on an idle machine for the wrong
# reason, which is precisely what hid these failures until a gate run.

def test_clean_exit_clears_the_registry_entry(config):
    result = spawn.spawn_session(config, request_for())

    assert spawn.wait_for_exit_recorded(result.session_id), (
        "the watcher never recorded the ending"
    )
    assert registry.read_session(result.session_id) is None


def test_crash_leaves_the_entry_as_the_crash_signal(config, monkeypatch):
    """A non-zero exit must stay visible: that entry is how a crash is detected."""
    monkeypatch.setenv("FAKE_LMER_EXIT", "3")
    result = spawn.spawn_session(config, request_for())

    assert wait_for(
        lambda: any(
            e.get("data", {}).get("session") == result.session_id
            and e["type"] == "session_exited"
            for e in store.read_events()
        )
    )
    entry = registry.read_session(result.session_id)
    assert entry is not None, "a crashed session's entry must survive"
    assert registry.is_live(entry) is False


def test_a_bad_exit_is_recorded_on_the_entry_and_not_only_in_history(
    config, monkeypatch
):
    """Survival says a watcher kept the entry; it cannot say *why* it kept it.

    Without the record a wound-down session's mark outranks a death a watcher
    actually saw (`inventory._observed_bad_exit`).
    """
    monkeypatch.setenv("FAKE_LMER_EXIT", "137")
    result = spawn.spawn_session(config, request_for())

    assert wait_for(
        lambda: (registry.read_session(result.session_id) or {}).get("exited")
    )
    exited = registry.read_session(result.session_id)["exited"]
    assert exited["code"] == 137
    assert exited["clean"] is False
    assert exited["at"].endswith("Z")


def test_a_clean_exit_records_nothing_because_the_entry_is_gone(config):
    """Why an absent record means "nobody saw it end badly" rather than "it ended
    badly and we lost the note"."""
    result = spawn.spawn_session(config, request_for())
    assert wait_for(lambda: registry.read_session(result.session_id) is None)


def test_exit_is_recorded_in_platform_history(config):
    result = spawn.spawn_session(config, request_for())
    assert wait_for(lambda: registry.read_session(result.session_id) is None)

    types = [e["type"] for e in store.read_events()]
    assert "session_spawned" in types
    assert "session_exited" in types


def test_spawn_event_carries_the_run_identity(config):
    result = spawn.spawn_session(config, request_for())
    spawned = [e for e in store.read_events() if e["type"] == "session_spawned"]
    assert spawned[-1]["data"]["run"]["slug"] == result.slug


# --- capacity ---------------------------------------------------------------

def test_concurrency_cap_is_enforced(platform_root, fake_lmer, monkeypatch):
    config = cfg.load({"lmer_bin": str(fake_lmer), "max_concurrent_sessions": 1})
    # Occupy the single slot with an entry whose PID is this test process.
    registry.register("s-occupant", pid=os.getpid())

    with pytest.raises(spawn.CapacityError, match="1/1"):
        spawn.spawn_session(config, request_for())


def test_dead_sessions_do_not_count_against_the_cap(platform_root, fake_lmer):
    config = cfg.load({"lmer_bin": str(fake_lmer), "max_concurrent_sessions": 1})
    registry.register("s-dead", pid=2**22)

    result = spawn.spawn_session(config, request_for())
    assert result.session_id


def test_capacity_error_is_a_spawn_error(config):
    assert issubclass(spawn.CapacityError, spawn.SpawnError)


def test_the_assistant_does_not_occupy_a_worker_slot(platform_root, fake_lmer):
    """``max_concurrent_sessions`` counts workers (T75).

    The platform starts one assistant for itself at boot, so counting it would
    silently make a host configured for one session a host that runs no work at
    all. The reservation lives here rather than in
    :mod:`lmer_platform.assistant` because worker spawns come through this
    function too — anywhere else, the slot would not be reserved *from* them.
    """
    config = cfg.load({"lmer_bin": str(fake_lmer), "max_concurrent_sessions": 1})
    registry.register(
        "s-assistant", kind=registry.ASSISTANT_KIND, pid=os.getpid()
    )

    assert spawn._live_worker_count() == 0
    result = spawn.spawn_session(config, request_for())
    assert result.session_id, "the assistant was holding the only worker slot"


def test_the_assistants_own_spawn_is_not_refused_by_its_predecessors_entry(
    platform_root, fake_lmer
):
    """The exclusion is by kind, so it runs in both directions — one rule.

    A live assistant entry (a previous incarnation, or a start racing another)
    must not be what refuses an assistant spawn either. What refuses a *second*
    assistant is ``assistant.start``'s registry check (D11), which is a different
    file and a different question from how many workers this host may run.
    """
    config = cfg.load({"lmer_bin": str(fake_lmer), "max_concurrent_sessions": 1})
    registry.register(
        "s-assistant", kind=registry.ASSISTANT_KIND, pid=os.getpid()
    )

    result = spawn.spawn_session(
        config, request_for(), kind=registry.ASSISTANT_KIND
    )
    assert result.session_id


def test_workers_are_still_counted_one_by_one(platform_root, fake_lmer):
    """The paired half of the exemption: the cap must still be a cap.

    Without this, "the assistant does not count" could pass on a count that had
    quietly stopped counting anything.
    """
    config = cfg.load({"lmer_bin": str(fake_lmer), "max_concurrent_sessions": 2})
    registry.register("s-assistant", kind=registry.ASSISTANT_KIND, pid=os.getpid())
    registry.register("s-worker-1", kind=registry.WORKER_KIND, pid=os.getpid())
    registry.register("s-worker-2", kind=registry.WORKER_KIND, pid=os.getpid())

    assert spawn._live_worker_count() == 2
    with pytest.raises(spawn.CapacityError, match="2/2"):
        spawn.spawn_session(config, request_for())


# --- one run, one session ----------------------------------------------------
#
# From the field: an operator answered a run's pending question after that
# session had ended, and half a minute later a second session for the same run
# appeared with nobody asking for it. Answering spawns by design, so that half was
# working — what was missing was a floor under it. Two callers each carried their
# own live-run check and ``POST /api/sessions``, which derives the same identity
# from the same taskdef and target, carried none at all, so a duplicate session for
# one run was a plain API call away.
#
# The invariant is therefore tested *here*, on the function every fleet-visible
# session comes through, rather than only through the verbs that respawn a run.

def identity_of(request, repo_url="https://gitlab.example.com/agents/global.git"):
    """The run a spawn of *request* would file itself under.

    Read out of the platform's own prediction rather than spelled out in the test:
    a hand-written slug would let the invariant pass on an identity no spawn
    actually derives.
    """
    return spawn.derive_run_identity(request, repo_url)


def test_a_run_with_a_live_session_is_not_spawned_a_second_time(config):
    host, project, slug = identity_of(request_for())
    registry.register(
        "s-live", pid=os.getpid(),
        run={"host": host, "project": project, "slug": slug},
    )

    with pytest.raises(spawn.RunAlreadyLive):
        spawn.spawn_session(config, request_for())
    assert len(registry.list_sessions(live_only=False)) == 1, (
        "the refused spawn registered a session anyway"
    )


def test_the_refusal_names_the_session_that_holds_the_run(config):
    """An operator or assistant reading the 409 has to know where the run went.

    Three things, and the identification is asserted where it is *made* rather than
    anywhere in the sentence: the run key says which run is held, ``(<id>, pid <n>)``
    says which session holds it, and the route says what to do instead. Matching a
    bare id would pass on a message that only mentioned it in the remedy — a
    refusal that names a session to type into without saying it is the holder.
    """
    host, project, slug = identity_of(request_for())
    registry.register(
        "s-live", pid=os.getpid(),
        run={"host": host, "project": project, "slug": slug},
    )

    with pytest.raises(spawn.RunAlreadyLive) as caught:
        spawn.spawn_session(config, request_for())

    message = str(caught.value)
    assert message.startswith(f"{runs.run_key(host, project, slug)} already has a live")
    assert f"(s-live, pid {os.getpid()})" in message
    assert "POST /api/sessions/s-live/input" in message


def test_run_already_live_is_a_spawn_error(config):
    """So a caller that only knows ``SpawnError`` still refuses rather than 500s.

    The API maps it ahead of that base class, which is the only way it reaches the
    operator as a 409 — see tests/test_platform_api.py.
    """
    assert issubclass(spawn.RunAlreadyLive, spawn.SpawnError)


def test_a_dead_entry_never_blocks_a_respawn(config):
    """The crash shape, and it must not wedge the run out of ever running again.

    A crashed session's entry is kept deliberately as the crash signal, so "an
    entry names this run" cannot be the test — liveness is, and the registry reads
    it from the pid on every read.
    """
    host, project, slug = identity_of(request_for())
    registry.register(
        "s-dead", pid=2**22,
        run={"host": host, "project": project, "slug": slug},
    )

    result = spawn.spawn_session(config, request_for())
    assert result.session_id, "a dead entry refused a respawn of its run"


def test_another_run_on_the_same_host_is_not_refused(config, monkeypatch):
    """The paired half: the invariant must be about one run, not about the host.

    Without this, "one run, one session" could pass as "one session".
    """
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    first = spawn.spawn_session(config, request_for())
    try:
        second = spawn.spawn_session(config, request_for(
            target="https://gitlab.example.com/agents/global/-/work_items/142"
        ))
        assert second.slug != first.slug
        os.kill(second.pid, 9)
    finally:
        os.kill(first.pid, 9)


@pytest.mark.parametrize("differs", ["host", "project"])
def test_the_same_slug_under_another_project_is_a_different_run(config, differs):
    """A run is the whole triple, so a slug collision across projects is not one.

    Slugs are derived from a taskdef and a target and two forges can hand out the
    same one; refusing on the slug alone would make one project's live session
    block another project's run.
    """
    host, project, slug = identity_of(request_for())
    other = {"host": host, "project": project, "slug": slug}
    other[differs] = "elsewhere/entirely"
    registry.register("s-live", pid=os.getpid(), run=other)

    result = spawn.spawn_session(config, request_for())
    assert result.session_id, "another project's session refused this run"


def test_a_session_with_no_run_identity_does_not_hold_a_run(config, monkeypatch):
    """Two no-repo sessions (spec D17) are not two sessions for one run.

    They have no run at all — nothing is tracked for them and nothing keys on them
    — so an identity of ``(None, None, slug)`` must match nothing. This is also
    what leaves the assistant unaffected: it spawns ``no_repo``, so its host and
    project are unset and its own supervisor's respawn cannot be refused here. What
    refuses a *second* assistant is ``assistant.start``'s registry check (D11),
    which is a different file and a different question.
    """
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    first = spawn.spawn_session(config, request_for(repo_url=None, no_repo=True))
    try:
        entry = registry.read_session(first.session_id)
        assert entry["run"]["host"] is None, "this test's premise is gone"

        second = spawn.spawn_session(
            config, request_for(repo_url=None, no_repo=True)
        )
        assert second.slug == first.slug, "the two must derive the same slug"
        os.kill(second.pid, 9)
    finally:
        os.kill(first.pid, 9)


def platform_paths():
    """Every path under the platform state dir — the litter check's instrument."""
    root = Path(store.PLATFORM_DIR)
    return sorted(str(path) for path in root.rglob("*")) if root.is_dir() else []


def test_the_refused_spawn_leaves_no_session_state_behind(config):
    """Refused before the command is built, so there is nothing to clean up.

    Asserted on the state directory rather than in a comment: a token minted or a
    log directory made for a session that was never started is litter, and one of
    those two is a credential.
    """
    host, project, slug = identity_of(request_for())
    registry.register(
        "s-live", pid=os.getpid(),
        run={"host": host, "project": project, "slug": slug},
    )
    before = platform_paths()

    with pytest.raises(spawn.RunAlreadyLive):
        spawn.spawn_session(config, request_for())

    assert platform_paths() == before


# --- port reporting ---------------------------------------------------------

def test_child_is_told_where_to_report_ports(config, monkeypatch):
    monkeypatch.setenv(
        "FAKE_LMER_PORTS_JSON",
        json.dumps({"bind": "127.0.0.1", "ports": [{"host": 30021, "container": 30021}]}),
    )
    # Keep the session alive, same as the absorb test below: a clean exit unlinks
    # the ports file, and a stub that writes it and exits immediately loses that
    # race often enough to matter (~15% of runs — the file was already gone by the
    # time spawn_session returned).
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    result = spawn.spawn_session(config, request_for(ports=1))
    try:
        ports_file = spawn.ports_file_for(result.session_id)
        assert wait_for(lambda: ports_file.is_file())
        assert json.loads(
            ports_file.read_text(encoding="utf-8")
        )["ports"][0]["host"] == 30021
    finally:
        os.kill(result.pid, 9)


def test_absorb_ports_folds_the_mapping_into_the_registry(config, monkeypatch):
    monkeypatch.setenv(
        "FAKE_LMER_PORTS_JSON",
        json.dumps({"ports": [{"host": 30022, "container": 3000}]}),
    )
    # Keep the session alive: a clean exit reaps its registry entry, which would
    # race the assertion below (this test failed only under full-suite load).
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    result = spawn.spawn_session(config, request_for(ports=1))
    try:
        assert wait_for(lambda: spawn.ports_file_for(result.session_id).is_file())

        absorbed = spawn.absorb_ports(registry.list_sessions(live_only=False))
        mine = [e for e in absorbed if e.get("id") == result.session_id]
        assert mine and mine[0]["ports"] == [{"host": 30022, "container": 3000}]
    finally:
        os.kill(result.pid, 9)


def test_absorb_ports_leaves_existing_mappings_alone(platform_root):
    registry.register("s-1", pid=os.getpid(), ports=[{"host": 1, "container": 1}])
    spawn.ports_file_for("s-1").parent.mkdir(parents=True, exist_ok=True)
    spawn.ports_file_for("s-1").write_text(
        json.dumps({"ports": [{"host": 9, "container": 9}]}), encoding="utf-8"
    )

    absorbed = spawn.absorb_ports(registry.list_sessions())
    assert absorbed[0]["ports"] == [{"host": 1, "container": 1}]


def test_absorb_ports_tolerates_missing_and_corrupt_files(platform_root):
    registry.register("s-none", pid=os.getpid())
    registry.register("s-bad", pid=os.getpid())
    spawn.ports_file_for("s-bad").parent.mkdir(parents=True, exist_ok=True)
    spawn.ports_file_for("s-bad").write_text("{not json", encoding="utf-8")

    absorbed = spawn.absorb_ports(registry.list_sessions())
    assert all(not e.get("ports") for e in absorbed)


def test_absorb_ports_ignores_non_dict_entries(platform_root):
    assert spawn.absorb_ports(["nonsense", None]) == ["nonsense", None]


def test_absorb_ports_ignores_an_empty_port_list(platform_root):
    registry.register("s-1", pid=os.getpid())
    spawn.ports_file_for("s-1").parent.mkdir(parents=True, exist_ok=True)
    spawn.ports_file_for("s-1").write_text(json.dumps({"ports": []}), encoding="utf-8")
    assert not spawn.absorb_ports(registry.list_sessions())[0].get("ports")


# --- the control plane (spec D8) ---------------------------------------------
#
# Every spawned session must be reachable *and* writable, which means the port and
# the token have to be known to the platform from the first moment the entry
# exists. These tests hold the two halves of that apart: the values really reach
# the child's environment, and the credential really does not reach the entry.
#
# A clean-exiting stub tears its own token file down, so a test that asserts on
# live control state keeps the session asleep and kills it in a `finally`.

@pytest.fixture
def env_dumping_lmer(tmp_path):
    """A stub that records the environment it was actually launched with.

    The control facts are handed down through the child's environment, so the
    assertion belongs on what the process received — not on what the spawn code
    intended to pass.
    """
    return _write_env_dumping_lmer(tmp_path)


def _write_env_dumping_lmer(tmp_path):
    dump = tmp_path / "child-env.txt"
    script = tmp_path / "env-lmer"
    # Publish by rename, never in place. The tests wait on "the dump exists and
    # is not empty", which `env > dump` satisfies the instant the shell creates
    # the file — long before `env` has finished writing it. A reader landing in
    # that window gets an arbitrary subset, because /bin/sh rebuilds `environ`
    # from its own variable table and the order bears no relation to the dict
    # the spawn passed. That is the CI failure on pipeline 2101: a KeyError for
    # one variable while the ones next to it in the source were present.
    # Rename within a directory is atomic, so the dump path only ever holds a
    # complete environment.
    script.write_text(
        "#!/bin/sh\n"
        f'env > "{dump}.part"\n'
        f'mv "{dump}.part" "{dump}"\n'
        'if [ -n "$FAKE_LMER_SLEEP" ]; then sleep "$FAKE_LMER_SLEEP"; fi\n',
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script, dump


def env_from_dump(dump):
    """Parse `env` output; continuation lines of multi-line values are ignored."""
    values = {}
    for line in dump.read_text(encoding="utf-8").splitlines():
        name, sep, value = line.partition("=")
        if sep and name:
            values[name] = value
    return values


def test_the_env_dump_is_never_read_half_written(tmp_path):
    """The fixture must publish atomically, or every test reading it is a
    lottery over which variables happen to have been flushed.

    Passing is guaranteed by construction (a rename cannot be observed
    half-done); failing is probabilistic but overwhelming — a ~128 KB
    environment overruns the stdio buffer, so the in-place form loses the tail
    on most trials, and ten of them make a miss vanishingly unlikely.
    """
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    for i in range(600):
        env[f"BULK_{i:04d}"] = "x" * 200
    script, dump = _write_env_dumping_lmer(tmp_path)

    for trial in range(10):
        if dump.exists():
            dump.unlink()
        child = subprocess.Popen(
            [str(script)], env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            assert wait_for(lambda: dump.is_file() and dump.stat().st_size)
            seen = set(env_from_dump(dump))
        finally:
            child.kill()
            child.wait()
        missing = set(env) - seen
        assert not missing, (
            f"trial {trial}: the dump was readable with {len(missing)} variables "
            f"still unwritten (e.g. {sorted(missing)[:3]}) — a test reading it "
            "here would fail on whichever variable it happened to want"
        )


def test_child_env_carries_the_port_and_token_the_platform_chose(
    platform_root, env_dumping_lmer, monkeypatch
):
    script, dump = env_dumping_lmer
    config = cfg.load({"lmer_bin": str(script)})
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    result = spawn.spawn_session(config, request_for())
    try:
        assert wait_for(lambda: dump.is_file() and dump.stat().st_size)
        child = env_from_dump(dump)
        entry = registry.read_session(result.session_id)

        assert child["LMER_FASTAPI_PORT"] == str(entry["control"]["port"]), (
            "the entry's port must be the one the session was told to bind"
        )
        assert child["LMER_FASTAPI_TOKEN"] == spawn.read_control_token(
            result.session_id
        ), "the token on disk must be the one the session accepts"
        assert child["LMER_PLATFORM_PORTS_FILE"] == str(
            spawn.ports_file_for(result.session_id)
        ), "the control vars must not have displaced the ports file"
    finally:
        os.kill(result.pid, 9)


def test_schema_two_source_confirmation_and_metadata_reach_the_child(
    platform_root, env_dumping_lmer, monkeypatch
):
    """A continuation reads one UID but never assigns that UID to its writer."""
    script, dump = env_dumping_lmer
    config = cfg.load({"lmer_bin": str(script)})
    source_uid = "a" * 32
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")

    result = spawn.spawn_session(config, request_for(
        source_session_id=source_uid,
        allow_unsigned_source=source_uid,
        session_metadata={
            "operator": "host-user",
            "hostname": "host.example",
            "model": "predecessor-model",
            "effort": "predecessor-effort",
            "config": {"future": {"enabled": True}, "api_token": "secret"},
            "extension": [1, 2],
        },
        model="current-model",
    ))
    try:
        assert wait_for(lambda: dump.is_file() and dump.stat().st_size)
        child = env_from_dump(dump)
        metadata = json.loads(child["LMER_SESSION_METADATA"])
        assert child["LMER_SOURCE_SESSION_ID"] == source_uid
        assert child["LMER_ALLOW_UNSIGNED_SOURCE"] == source_uid
        assert child.get("LMER_SESSION_ID") in (None, "")
        assert metadata["operator"] == "host-user"
        assert metadata["hostname"] == "host.example"
        assert metadata["model"] == "current-model"
        assert metadata["effort"] is None
        assert metadata["config"]["future"] == {"enabled": True}
        assert metadata["config"]["api_token"] == "***REDACTED***"
        assert metadata["extension"] == [1, 2]
        assert metadata["launcher"]["pid"] == os.getpid()
    finally:
        os.kill(result.pid, 9)


def test_unsigned_source_confirmation_must_equal_the_selected_source(config):
    with pytest.raises(spawn.SpawnError, match="must exactly match"):
        spawn.spawn_session(config, request_for(
            source_session_id="a" * 32,
            allow_unsigned_source="b" * 32,
        ))
    assert registry.list_sessions(live_only=False) == []


def test_a_no_repo_session_is_told_so_in_its_environment(
    platform_root, env_dumping_lmer, monkeypatch
):
    """D17's mechanism, on the environment the child actually received.

    ``lmer`` reads LMER_NO_REPO from its own environment: it skips repo
    resolution on it (which is what lets a target that is not a repository be
    given at all) and passes it into the container, where ``clone_and_exec``
    skips the workspace clone. A flag would not do — there is none — and a
    session told nothing is a session with a checkout.
    """
    script, dump = env_dumping_lmer
    config = cfg.load({"lmer_bin": str(script)})
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    result = spawn.spawn_session(config, request_for(repo_url=None, no_repo=True))
    try:
        assert wait_for(lambda: dump.is_file() and dump.stat().st_size)
        assert env_from_dump(dump).get(spawn.NO_REPO_ENV) == "1"
    finally:
        os.kill(result.pid, 9)


def test_an_ordinary_session_never_inherits_the_daemons_no_repo(
    platform_root, env_dumping_lmer, monkeypatch
):
    """Inheriting it would hand every worker an empty /workspace, silently.

    The request still names a repository, so nothing downstream would look wrong
    — the session would simply have no code to work on. Same reasoning as the ask
    channel's variable, one step sharper.

    Blank rather than absent: blank is the "unset" reading everywhere the
    variable is consumed, and it is what survives the child's first-wins ``.env``
    seeding (see test_the_blanked_variables_survive_the_childs_env_file_seeding).
    """
    script, dump = env_dumping_lmer
    config = cfg.load({"lmer_bin": str(script)})
    monkeypatch.setenv(spawn.NO_REPO_ENV, "1")
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    result = spawn.spawn_session(config, request_for())
    try:
        assert wait_for(lambda: dump.is_file() and dump.stat().st_size)
        assert env_from_dump(dump).get(spawn.NO_REPO_ENV) == "", (
            "the daemon's value must not reach the child, and the key must "
            "still be present so the child's .env cannot re-supply it"
        )
    finally:
        os.kill(result.pid, 9)


@pytest.fixture
def resolving_lmer(tmp_path):
    """A stub that resolves its control plane the way the real host CLI does.

    The contract this slice rests on spans two packages: the platform hands the
    port and token down through the environment, and ``lmer`` has to *use* them
    rather than choosing its own. Asserting on what spawn.py passed would only
    restate spawn.py. So this stub calls ``cli._resolve_fastapi_host_port`` and
    the same ``--fastapi-token``-or-env fallback the CLI's container env dict
    uses, then reports what it got.

    Runs under ``sys.executable`` so it lands in the interpreter the test suite
    is using, whatever venv that is.
    """
    dump = tmp_path / "resolved.json"
    script = tmp_path / "resolving-lmer"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, os\n"
        "from lmer_cli.cli import _resolve_fastapi_host_port\n"
        "resolved = {\n"
        "    'port': _resolve_fastapi_host_port(None, os.environ),\n"
        # `None` stands in for an absent --fastapi-token, mirroring cli.py's
        # "LMER_FASTAPI_TOKEN": ns.fastapi_token or os.environ.get(...)
        "    'token': None or os.environ.get('LMER_FASTAPI_TOKEN'),\n"
        "}\n"
        f"{json_dump_python(dump, 'resolved')}"
        "import time; time.sleep(30)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script, dump


def test_lmer_resolves_the_very_port_and_token_the_entry_advertises(
    platform_root, resolving_lmer
):
    """The whole point: no daylight between the entry and the running session.

    Before the CLI honored these vars it picked its own port and let the
    supervisor mint its own token, so the entry described a control plane that
    did not exist — reachable-looking, and wrong only at the moment someone tried
    to use it.
    """
    script, dump = resolving_lmer
    config = cfg.load({"lmer_bin": str(script)})
    result = spawn.spawn_session(config, request_for())
    try:
        assert wait_for(lambda: dump.is_file() and dump.stat().st_size)
        resolved = json.loads(dump.read_text(encoding="utf-8"))
        entry = registry.read_session(result.session_id)

        assert resolved["port"] == entry["control"]["port"] == result.control_port
        assert resolved["token"] == spawn.read_control_token(result.session_id)
    finally:
        os.kill(result.pid, 9)


def test_token_file_is_created_unreadable_to_other_users(config, monkeypatch):
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    result = spawn.spawn_session(config, request_for())
    try:
        path = spawn.token_file_for(result.session_id)
        assert path.is_file()
        assert stat.S_IMODE(path.stat().st_mode) == 0o600, (
            "0600 at creation — a token that is briefly world-readable has leaked"
        )
        assert path.read_text(encoding="utf-8").strip()
    finally:
        os.kill(result.pid, 9)


def test_the_entry_points_at_the_token_and_never_holds_it(config, monkeypatch):
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    result = spawn.spawn_session(config, request_for())
    try:
        control = registry.read_session(result.session_id)["control"]
        assert control["host"] == "127.0.0.1"
        assert isinstance(control["port"], int)
        assert control["token_ref"] == str(spawn.token_file_for(result.session_id))

        token = spawn.read_control_token(result.session_id)
        raw = registry.session_path(result.session_id).read_text(encoding="utf-8")
        assert token and token not in raw, (
            "registry files get pasted into tickets — only the token_ref may be in one"
        )
        assert token not in " ".join(result.command), "argv is visible in `ps`"
    finally:
        os.kill(result.pid, 9)


def test_read_control_token_round_trips(config, monkeypatch):
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    result = spawn.spawn_session(config, request_for())
    try:
        token = spawn.read_control_token(result.session_id)
        assert token
        assert spawn.token_file_for(result.session_id).read_text(
            encoding="utf-8"
        ) == token
    finally:
        os.kill(result.pid, 9)


def test_read_control_token_is_none_when_there_is_no_token(platform_root):
    """Absent is a normal answer: the caller cannot drive the session either way."""
    assert spawn.read_control_token("s-never-existed") is None


def test_concurrent_sessions_get_distinct_control_ports(config, monkeypatch):
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    first = spawn.spawn_session(config, request_for())
    second = spawn.spawn_session(
        config, request_for(target="https://gitlab.example.com/agents/global/-/work_items/142")
    )
    try:
        ports = {
            registry.read_session(r.session_id)["control"]["port"]
            for r in (first, second)
        }
        assert len(ports) == 2, (
            "two live sessions on one port means the second cannot publish it"
        )
    finally:
        for result in (first, second):
            os.kill(result.pid, 9)


def test_a_port_a_live_session_claimed_is_not_handed_out_again(
    platform_root, monkeypatch
):
    """``_pick_port`` releases its test bind, so the registry is the only claim.

    Drives the picker directly because the collision it guards against is a
    coincidence of two random draws — not something a spawn can be asked for.
    """
    registry.register(
        "s-holder",
        pid=os.getpid(),
        control={"host": "127.0.0.1", "port": 8777, "token_ref": "/dev/null"},
    )
    draws = iter([8777, 8777, 8781])
    monkeypatch.setattr(spawn, "_pick_port", lambda *_a, **_kw: next(draws))

    assert spawn._pick_control_port() == 8781


@pytest.mark.parametrize("bad_arg", [
    "--fastapi-token", "--fastapi-token=abc", "--fastapi-host",
    "--fastapi-port-range", "--no-supervisor",
    # argparse accepts unambiguous abbreviations, so the short spellings are
    # every bit as effective as the full ones.
    "--no-super", "--fastapi-tok",
])
def test_reserved_control_plane_args_are_refused(config, bad_arg):
    """extra_args comes from the POST body, so this is reachable input."""
    with pytest.raises(spawn.SpawnError, match="not allowed in extra_args"):
        spawn.spawn_session(config, request_for(extra_args=(bad_arg, "x")))

    assert registry.list_sessions(live_only=False) == [], (
        "a request that would desync the control plane must not start a session"
    )


@pytest.mark.parametrize("bad_arg", [
    "--answer", "--answer=yes", "--answ=yes", "--ans", "--a=yes",
])
def test_an_answer_in_extra_args_is_refused(config, bad_arg):
    """A caller with the shared secret must not be able to answer a run this way.

    lmer_platform.answer checks that a question is actually open, that the respawn
    derives the same run, and that no live session is already working it. A raw
    spawn checks none of that — so the flag is reserved here, abbreviations
    included, and the answer path uses the typed field instead.
    """
    with pytest.raises(spawn.SpawnError, match="not allowed in extra_args"):
        spawn.spawn_session(config, request_for(extra_args=(bad_arg, "x")))
    assert registry.list_sessions(live_only=False) == []


def test_the_answer_refusal_names_the_way_through(config):
    """Every refusal here says what to do instead; this one has a real answer."""
    with pytest.raises(spawn.SpawnError, match="POST /api/runs/answer"):
        spawn.spawn_session(config, request_for(extra_args=("--answer=yes",)))


# The prefix-guard's "merely starts like a reserved flag" case used to be pinned
# here with `--agents` against `--answer`. T37 made `--agents` a typed field the
# platform emits and records, so it joined _RESERVED_ARGS — and since `--answer`
# and `--agents` are now lmer's only two `--a` flags, the case can no longer be
# built from that pair at all. It is not lost: it moved to
# tests/test_platform_addrun.py::test_the_direction_flag_still_rides_through_beside_the_reserved_preset,
# where `--prompt` plays it against `--preset` and the assertion runs through
# lmer's own parser rather than over the built list. That pairing is also
# load-bearing — lmer_platform.resume depends on `--prompt` reaching the child.


def test_an_answer_after_a_double_dash_is_the_container_s_business(config):
    """The scan stops at `--`, and the addition to the list inherits that."""
    result = spawn.spawn_session(
        config, request_for(extra_args=("--", "echo", "--answer=yes"))
    )
    assert result.command[-3:] == ["--", "echo", "--answer=yes"]


def test_the_answer_field_becomes_one_flag_token_before_extra_args(config):
    """The typed field is the only way in, and where it lands matters twice.

    One token because `--answer -yes` makes argparse exit 2 — an answer starting
    with a dash reads as an option. Before extra_args because those may end in a
    bare `--`, and everything after that belongs to the container's command line.
    """
    result = spawn.spawn_session(
        config,
        request_for(answer="-yes, do it", extra_args=("--", "echo", "hi")),
    )
    assert "--answer=-yes, do it" in result.command
    assert result.command.index("--answer=-yes, do it") < result.command.index("--")
    assert "--answer" not in result.command, (
        "a bare --answer token means the text was passed as a separate argument"
    )


@pytest.mark.parametrize("bad", ["", "   ", 5, ["yes"]])
def test_an_unusable_answer_field_is_refused(config, bad):
    """`--answer=` with nothing behind it, or a repr, would reach lmer as text."""
    with pytest.raises(spawn.SpawnError, match="answer must be non-empty text"):
        spawn.spawn_session(config, request_for(answer=bad))


def test_no_answer_flag_without_an_answer(config):
    assert not any(
        arg.startswith("--answer") for arg in spawn.spawn_session(config, request_for()).command
    )


# --- which record the session writes in (issue #353, D22) --------------------
#
# `LMER_SESSION_ID` decides which `<project>/_runs/<slug>/<session-id>/` a launch
# writes its record in, and the container mints one only when the host injected
# none. `--session` is how the platform injects it, and it is a typed field for
# the same reason `--answer` is: it decides where a whole run record lands, so it
# has to be a value this package can validate — not caller text that wins by
# arriving later in argv.

#: A record dir in the `LMER_SESSION_ID` grammar. Not a container session id
#: (`s-...`): the two namespaces both get called a session and neither is derived
#: from the other (lmer_platform.resume's module docstring).
RECORD_SESSION_ID = "20260824-165230-2-31245"


def test_the_session_field_becomes_one_flag_token_before_extra_args(config):
    """One token for `--answer`'s reason, and ahead of extra_args for its other
    one: those may end in a bare `--`, after which nothing reaches lmer's parser."""
    result = spawn.spawn_session(
        config,
        request_for(session_id=RECORD_SESSION_ID, extra_args=("--", "echo", "hi")),
    )
    token = f"{spawn.SESSION_FLAG}={RECORD_SESSION_ID}"
    assert token in result.command
    assert result.command.index(token) < result.command.index("--")
    assert spawn.SESSION_FLAG not in result.command, (
        "a bare --session token means the id was passed as a separate argument"
    )


def test_no_session_flag_when_no_record_was_named(config):
    """The ordinary spawn founds a launch rather than continuing one, and the
    container minting its own id is exactly right for that."""
    assert not any(
        arg.startswith(spawn.SESSION_FLAG)
        for arg in spawn.spawn_session(config, request_for()).command
    )


@pytest.mark.parametrize("bad_arg", [
    "--session", f"--session={RECORD_SESSION_ID}", "--sessio=x", "--sess",
])
def test_a_session_in_extra_args_is_refused(config, bad_arg):
    """extra_args is the POST body verbatim, and this flag picks the record a
    session writes in — so a raw spawn could point one at another run's record,
    which is precisely what the resume and answer verbs check before they spawn.
    Abbreviations included: argparse takes any unambiguous prefix.
    """
    with pytest.raises(spawn.SpawnError, match="not allowed in extra_args"):
        spawn.spawn_session(config, request_for(extra_args=(bad_arg, "x")))
    assert registry.list_sessions(live_only=False) == []


@pytest.mark.parametrize("bad", ["", "   ", 5, [RECORD_SESSION_ID]])
def test_an_unusable_session_id_field_is_refused(config, bad):
    """`--session=` with nothing behind it, or a repr, would reach lmer as text."""
    with pytest.raises(spawn.SpawnError, match="session_id must be non-empty text"):
        spawn.spawn_session(config, request_for(session_id=bad))
    assert registry.list_sessions(live_only=False) == []


@pytest.mark.parametrize("bad", [
    "a/b", f"../{RECORD_SESSION_ID}", "..", ".", "a\\b", f"{RECORD_SESSION_ID}\x00",
])
def test_a_session_id_that_is_not_one_directory_name_is_refused(config, bad):
    """It is joined under the run's grouping dir inside the container, so it names
    one launch of this run and nothing else — a path there would put the record in
    another group, or outside the run area entirely."""
    with pytest.raises(spawn.SpawnError, match="names one launch"):
        spawn.spawn_session(config, request_for(session_id=bad))
    assert registry.list_sessions(live_only=False) == []


@pytest.mark.parametrize("bad", [
    "2026*", "2026?", "2026[0-9]", f" {RECORD_SESSION_ID}", f"{RECORD_SESSION_ID} ",
])
def test_a_session_id_the_host_cli_would_refuse_is_refused_here(config, bad):
    """The platform must not emit a value its own child rejects.

    ``lmer --session`` refuses a glob character and surrounding whitespace
    (``lmer_cli.cli._session_id_refusal``). Letting one through here spends the
    port, the token, the registry entry and the tracked run before the child
    exits 2 — an accepted spawn the operator watches fail, which is what the
    field validation exists to prevent.

    Reachable, not theoretical: ``workrepo.record_session_id`` deliberately
    answers with an out-of-form directory name so a record the fleet view shows
    can still be continued, and nothing stops a directory called ``2026*``.
    """
    with pytest.raises(spawn.SpawnError, match="never a path or a pattern"):
        spawn.spawn_session(config, request_for(session_id=bad))
    assert registry.list_sessions(live_only=False) == []


def test_the_platform_floor_admits_every_id_the_host_cli_admits(config):
    """The other direction, so the two rules cannot drift into disagreement:
    a value this refuses that `lmer` would have accepted is a record the
    operator can see and cannot continue."""
    from lmer_cli.cli import _session_id_refusal

    for good in (RECORD_SESSION_ID, f"{RECORD_SESSION_ID}--a name", "backup-2026"):
        assert _session_id_refusal(good) is None, good
        spawn._reject_unsafe_session_id(good)  # must not raise


def test_a_dash_leading_session_id_is_refused(config):
    """The `=` spelling would carry it through argparse intact, which is the
    reason to refuse it here rather than rely on the parser: `--session=-x` is
    a value shaped like a flag, and no record is named that."""
    with pytest.raises(spawn.SpawnError, match="may not begin with a dash"):
        spawn.spawn_session(config, request_for(session_id="-x"))


def test_a_reserved_arg_after_a_double_dash_is_the_container_s_business(config):
    """Everything after `--` is the container command, not lmer's own parser."""
    result = spawn.spawn_session(
        config, request_for(extra_args=("--", "echo", "--no-supervisor"))
    )
    assert result.command[-3:] == ["--", "echo", "--no-supervisor"]


def test_restating_fastapi_is_allowed(config):
    """It is a flag in its own right, and it is what this module passes anyway."""
    result = spawn.spawn_session(config, request_for(extra_args=("--fastapi",)))
    assert result.command.count("--fastapi") == 2


# --- the same guard, one argv position earlier (T32) -------------------------
#
# `_reject_reserved_args` scans extra_args only, but POST /api/sessions takes
# `taskdef` and `target` verbatim from the body too — and `_build_command` puts
# both *ahead* of --fastapi. Spelling a reserved flag there walks straight around
# the guard. It needs the shared secret, so this is not an unauthenticated hole;
# the guard exists to keep the registry honest about the control plane it
# advertises, and that argument does not care how the caller got in.

#: Reserved flags in the spellings a caller would reach for, including the
#: abbreviations argparse accepts (as effective as the full ones) and a bare
#: `--`, which would make everything after it the container's command line.
SMUGGLED_FLAGS = [
    "--fastapi-token=known", "--fastapi-token", "--fastapi-host=0.0.0.0",
    "--fastapi-port-range=9000-9001", "--no-supervisor", "--no-super",
    "--answer=smuggled", "--ans=smuggled", "--", "-x",
]


def test_the_bypass_the_positional_check_closes_is_real(config):
    """``lmer``'s own parser, on the argv ``_build_command`` emits.

    Asserting that spawn.py refuses a dash would only restate spawn.py; this is
    why the refusal is there. The taskdef is consumed as the flag and the target
    slides into the `task` positional, so the session comes up with a control
    plane whose token the caller chose — while the registry entry advertises the
    one the platform minted.
    """
    ns, rest = parse_args(["--fastapi-token=known", request_for().target, "--fastapi"])

    assert ns.fastapi_token == "known", "argparse read the taskdef as a flag"
    assert ns.task == request_for().target, "and the target slid into its place"
    assert rest == [], "nothing was left over to look suspicious"


@pytest.mark.parametrize("smuggled", SMUGGLED_FLAGS)
def test_a_reserved_flag_smuggled_through_the_taskdef_is_refused(config, smuggled):
    with pytest.raises(spawn.SpawnError, match="taskdef may not begin with a dash"):
        spawn.spawn_session(config, request_for(taskdef=smuggled))
    assert registry.list_sessions(live_only=False) == []


@pytest.mark.parametrize("smuggled", SMUGGLED_FLAGS)
def test_a_reserved_flag_smuggled_through_the_target_is_refused(config, smuggled):
    """One position further along, where it displaces nothing and still parses."""
    with pytest.raises(spawn.SpawnError, match="target may not begin with a dash"):
        spawn.spawn_session(config, request_for(target=smuggled))
    assert registry.list_sessions(live_only=False) == []


def test_the_taskdef_reaches_the_run_dir_name_unsanitized(config):
    """Why the taskdef is checked as a path and not only as an argv positional.

    ``derive_slug`` interpolates it into the run's directory name as given; only
    the *target* passes through ``sanitize_task_target``.
    """
    assert run_state.derive_slug("..", None) == ".."
    assert run_state.derive_slug("../..", "branch-x") == "../..-branch-x"


@pytest.mark.parametrize("taskdef", [
    "..", "../evil", "../../etc/passwd", "develop/../..", "runs/develop",
    "..\\windows", "a\\b", "develop/..",
])
def test_a_taskdef_that_would_escape_the_run_tree_is_refused(config, taskdef):
    with pytest.raises(spawn.SpawnError, match="not a usable path"):
        spawn.spawn_session(config, request_for(taskdef=taskdef))
    assert registry.list_sessions(live_only=False) == []


def test_an_ordinary_taskdef_and_target_are_untouched_by_either_check(config):
    """The guards must not cost the dots and dashes real values are full of."""
    result = spawn.spawn_session(
        config, request_for(taskdef="review-mr", target="v1.2.3-rc.1")
    )
    assert result.command[1:3] == ["review-mr", "v1.2.3-rc.1"]


def test_a_smuggled_flag_is_refused_before_anything_is_started(config, monkeypatch):
    """The check is in ``validate()``, which runs first — nothing is drawn, forked
    or written for a request that is refused."""
    def unreachable(*_args, **_kwargs):
        raise AssertionError("a refused request must not get this far")

    monkeypatch.setattr(spawn, "_pick_port", unreachable)
    monkeypatch.setattr(spawn.subprocess, "Popen", unreachable)

    with pytest.raises(spawn.SpawnError, match="begin with a dash"):
        spawn.spawn_session(config, request_for(taskdef="--fastapi-token=known"))

    assert registry.list_sessions(live_only=False) == []
    assert not list(store.sessions_dir().glob("*.token"))
    assert runs.list_tracked() == []


def test_the_result_says_where_the_session_answers(config, monkeypatch):
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    result = spawn.spawn_session(config, request_for())
    try:
        payload = result.to_dict()
        entry = registry.read_session(result.session_id)
        assert payload["control"] == {
            "host": entry["control"]["host"], "port": entry["control"]["port"],
        }
        assert "token" not in payload["control"], (
            "to_dict is the spawn API's response body — the token stays a file"
        )
        assert spawn.read_control_token(result.session_id) not in json.dumps(payload)
    finally:
        os.kill(result.pid, 9)


def test_clean_exit_takes_the_token_with_it(config):
    result = spawn.spawn_session(config, request_for())
    assert wait_for(lambda: not spawn.token_file_for(result.session_id).exists())
    assert spawn.read_control_token(result.session_id) is None


def test_a_crashed_session_keeps_its_token(config, monkeypatch):
    """Its entry survives as the crash signal, so the control info must too.

    Removing the token while leaving the entry would advertise a session as
    controllable and then refuse to control it.
    """
    monkeypatch.setenv("FAKE_LMER_EXIT", "3")
    result = spawn.spawn_session(config, request_for())

    assert wait_for(
        lambda: any(
            e.get("data", {}).get("session") == result.session_id
            and e["type"] == "session_exited"
            for e in store.read_events()
        )
    )
    assert registry.read_session(result.session_id) is not None
    assert spawn.read_control_token(result.session_id), (
        "a retained entry's token_ref must still resolve"
    )


def test_an_unreachable_session_is_not_spawned_at_all(config, monkeypatch):
    """A port-less session would look healthy in the fleet view and answer nothing."""
    def no_free_port(*_args, **_kwargs):
        raise RuntimeError("no free port in range 8700-8799 on 127.0.0.1")

    monkeypatch.setattr(spawn, "_pick_port", no_free_port)

    with pytest.raises(spawn.SpawnError, match="control-plane port"):
        spawn.spawn_session(config, request_for())

    assert registry.list_sessions(live_only=False) == []
    assert not list(store.sessions_dir().glob("*.token"))


def test_a_session_that_cannot_start_leaves_no_token_behind(platform_root, tmp_path):
    config = cfg.load({"lmer_bin": str(tmp_path / "does-not-exist")})
    with pytest.raises(spawn.SpawnError, match="cannot start"):
        spawn.spawn_session(config, request_for())
    assert not list(store.sessions_dir().glob("*.token"))


# --- the harness transcript (T22) --------------------------------------------
#
# `lmer` runs its container with --rm and nothing bind-mounts ~/.claude, so the
# JSONL the chat view reads used to die with the container: T18's view was built
# against a source that had no data. A spawn now mounts a per-session host
# directory in as the harness's projects dir — and because that file outlives the
# session, it gets scrubbed and locked down when the session ends.
#
# The container cannot be launched here (no podman-in-podman), so the stub writes
# the transcript into the host directory named by the --mount-dir argument it
# received. That is what makes these tests about the real argument rather than
# about a string spawn.py intended to build.

#: What a session leaves behind: a credential the agent put in a command line,
#: and prose that has to survive the scrub.
TRANSCRIPT_SECRET = "s3cr3t-value-here"
SESSION_TRANSCRIPT = "\n".join([
    json.dumps({
        "type": "user",
        "timestamp": "2026-07-26T09:00:00.000Z",
        "message": {"role": "user", "content": "start\n/start"},
    }),
    json.dumps({
        "type": "assistant",
        "timestamp": "2026-07-26T09:00:09.000Z",
        "message": {"role": "assistant", "content": [
            {"type": "text", "text": "cloning the repo now"},
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {
                "command": f"lmer chat . --fastapi-token {TRANSCRIPT_SECRET}",
            }},
        ]},
    }),
]) + "\n"


def transcript_file(session_id):
    """Where the stub's transcript lands: claude's subdirectory, one level down.

    The subdirectory is the harness's name (#280) and the level below it is the
    per-workspace one claude keeps, so this is the full path a real claude session
    writes through the mount.
    """
    return (
        spawn.transcript_dir_for(session_id) / "claude" / "-workspace" / "session.jsonl"
    )


#: Where each built-in harness writes its session JSONL inside the container, from
#: the registry rather than restated here — the registry is what the spawn reads,
#: so a declaration that changes has to change these tests' expectations with it.
HARNESS_SESSION_DIRS = {
    name: harness.session_dir
    for name, harness in HARNESSES.items()
    if harness.session_dir
}


#: Every container destination a spawn mounts a platform-owned directory at. Held
#: as a set rather than a count so a test that adds a mount has to say which one,
#: and so "the mounts do not collide" keeps meaning all of them.
PLATFORM_MOUNT_DESTINATIONS = {
    '/home/developer/.codex',
    *HARNESS_SESSION_DIRS.values(),
    ask.CONTAINER_ASK_DIR,
    uploads.CONTAINER_UPLOADS_DIR,
    supervisor.CONTAINER_SESSION_LOG_DIR,
    statusline.CONTAINER_STATUS_DIR,
}


def mount_specs_in(command):
    """Every ``--mount-dir`` value in *command*, in order.

    A spawn passes one per platform-owned directory (transcript, ask channel,
    the session's own log), so a test that wants a particular mount selects it by
    destination rather than by position — which is also what stops a reordering
    from silently passing.
    """
    return [
        command[index + 1]
        for index, arg in enumerate(command)
        if arg == "--mount-dir" and index + 1 < len(command)
    ]


def mount_spec_for(command, container_dir):
    """The single ``--mount-dir`` value aimed at *container_dir*."""
    matching = [
        spec for spec in mount_specs_in(command)
        if spec.split(":")[1:2] == [container_dir]
    ]
    assert len(matching) == 1, f"expected one mount at {container_dir}, got {matching}"
    return matching[0]


def test_the_transcript_directory_exists_before_the_session_starts(config):
    """The container mounts it; a directory created afterwards is too late."""
    result = spawn.spawn_session(config, request_for())
    directory = spawn.transcript_dir_for(result.session_id)
    assert directory.is_dir()
    assert directory.parent == store.logs_dir(), "beside the PTY log, by design"


def test_the_transcript_directory_is_private_to_this_user(config):
    """It holds everything the session said, and it is rw-mounted into a container."""
    result = spawn.spawn_session(config, request_for())
    mode = stat.S_IMODE(spawn.transcript_dir_for(result.session_id).stat().st_mode)
    assert mode == 0o700, f"expected 0700, got {oct(mode)}"


def test_every_built_in_harness_gets_its_own_transcript_mount(config):
    """#280: pi and codex do not write where claude does.

    One host subdirectory per harness, each mounted at the path that harness
    actually writes its session JSONL to — mounting only claude's projects
    directory left a pi or codex session's transcript to die with its --rm
    container, and the chat view with nothing to read.
    """
    result = spawn.spawn_session(config, request_for())
    root = spawn.transcript_dir_for(result.session_id)
    assert set(HARNESS_SESSION_DIRS) == {"claude", "codex", "pi", "agy"}
    for name, container_dir in HARNESS_SESSION_DIRS.items():
        assert mount_spec_for(result.command, container_dir) == (
            f"{root / name}:{container_dir}:rw"
        )


def test_each_harness_transcript_subdirectory_is_private_to_this_user(config):
    """Each holds everything a session said, and each is rw-mounted into it."""
    result = spawn.spawn_session(config, request_for())
    root = spawn.transcript_dir_for(result.session_id)
    for name in HARNESS_SESSION_DIRS:
        mode = stat.S_IMODE((root / name).stat().st_mode)
        assert mode == 0o700, f"expected 0700 on {name}, got {oct(mode)}"


def test_a_transcript_subdirectory_that_cannot_be_made_costs_only_its_harness(
    tmp_path, caplog
):
    """Fail-soft per harness, not per session: the others still mount.

    Blocked with a regular file where the subdirectory would go, which is an
    OSError from mkdir on any platform and needs no permission games.
    """
    (tmp_path / "pi").write_text("x", encoding="utf-8")
    prepared = spawn._prepare_transcript_subdirs(tmp_path)
    names = [host_dir.name for host_dir, _ in prepared]
    assert "pi" not in names
    assert "claude" in names and "codex" in names
    assert any(
        "platform_transcript_subdir_unusable" in r.message for r in caplog.records
    )


def test_a_harness_name_that_is_not_one_path_component_is_refused(monkeypatch, caplog):
    """A harness name becomes a subdirectory name, and the user-harness loader's
    name rule ([a-z][a-z0-9_-]*) is what keeps it inside the session's own
    directory. Checked here rather than trusted across the module boundary: a
    mount built from '..' would land outside the tree the exit scrub walks."""
    smuggled = dataclasses.replace(HARNESSES["pi"], name="../evil")
    monkeypatch.setattr(
        spawn, "known_harnesses", lambda: {**HARNESSES, "../evil": smuggled}
    )
    assert "../evil" not in spawn._harness_session_dirs()
    assert any(
        "platform_transcript_harness_name_refused" in r.message for r in caplog.records
    )


def test_a_claude_session_dir_that_drifts_from_the_reader_is_loud(monkeypatch):
    """One fact in two places: claude's declared session directory and the
    constant the reader and the redirect refusal are written against. A drift
    must fail every spawn immediately rather than present later as a chat view
    reading a directory nothing was mounted at."""
    moved = dataclasses.replace(
        HARNESSES["claude"], session_dir="/home/developer/.claude/moved"
    )
    monkeypatch.setattr(
        spawn, "known_harnesses", lambda: {**HARNESSES, "claude": moved}
    )
    with pytest.raises(RuntimeError, match="drifted apart"):
        spawn._harness_session_dirs()


def test_the_mount_argument_satisfies_lmer_s_own_validator(config):
    """The two halves of this feature live in different packages.

    Asserting on the string spawn.py built would only restate spawn.py, so the
    argument is handed to the CLI's own parser — which is what will actually read
    it, and which refuses a host path that is not an existing directory.
    """
    result = spawn.spawn_session(config, request_for())
    spec = mount_spec_for(result.command, transcripts.CONTAINER_TRANSCRIPT_DIR)
    specs = parse_dir_mount_specs([spec], "")
    assert len(specs) == 1
    assert specs[0].host == spawn.transcript_dir_for(result.session_id) / "claude"
    assert specs[0].container == transcripts.CONTAINER_TRANSCRIPT_DIR
    assert specs[0].mode == "rw", "the harness writes into it for the whole session"


def test_the_mount_argument_precedes_a_container_command(config):
    """Everything after `--` is the container's command line, not lmer's argv.

    Appending the flag would put it there, where it is an argument to `echo` and
    the mount silently does not happen.
    """
    result = spawn.spawn_session(
        config, request_for(extra_args=("--", "echo", "hi"))
    )
    assert result.command.index("--mount-dir") < result.command.index("--")


def test_the_mount_argument_survives_a_restated_fastapi_flag(config):
    """The insertion point is the platform's --fastapi, not a caller's.

    One insertion for all of the platform's mounts, so a caller restating the
    flag can neither move them nor split them apart.
    """
    result = spawn.spawn_session(config, request_for(extra_args=("--fastapi",)))
    specs = mount_specs_in(result.command)
    assert len(specs) == len(PLATFORM_MOUNT_DESTINATIONS), specs
    assert result.command.index("--mount-dir") < len(result.command) - 1
    assert mount_spec_for(result.command, transcripts.CONTAINER_TRANSCRIPT_DIR)


def test_the_transcript_a_session_wrote_outlives_it_and_is_scrubbed(config, monkeypatch):
    """The two halves of the point: the file is still there, and it is masked."""
    monkeypatch.setenv("FAKE_LMER_TRANSCRIPT", SESSION_TRANSCRIPT)
    result = spawn.spawn_session(config, request_for())
    target = transcript_file(result.session_id)

    assert wait_for(lambda: target.is_file()), "the stub wrote where the mount pointed"
    assert wait_for(
        lambda: TRANSCRIPT_SECRET not in target.read_text(encoding="utf-8")
    ), "the credential must be gone once the session has exited"

    text = target.read_text(encoding="utf-8")
    assert "cloning the repo now" in text, "scrubbed, not emptied"
    for line in text.splitlines():
        assert isinstance(json.loads(line), dict), "still valid JSONL"


def test_the_scrubbed_transcript_is_left_owner_only(config, monkeypatch):
    monkeypatch.setenv("FAKE_LMER_TRANSCRIPT", SESSION_TRANSCRIPT)
    result = spawn.spawn_session(config, request_for())
    target = transcript_file(result.session_id)
    assert wait_for(
        lambda: target.is_file()
        and TRANSCRIPT_SECRET not in target.read_text(encoding="utf-8")
    )
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_the_scrub_leaves_no_temp_file_behind(config, monkeypatch):
    """A leftover temp would be an unscrubbed copy of what was just scrubbed."""
    monkeypatch.setenv("FAKE_LMER_TRANSCRIPT", SESSION_TRANSCRIPT)
    result = spawn.spawn_session(config, request_for())
    target = transcript_file(result.session_id)
    assert wait_for(
        lambda: target.is_file()
        and TRANSCRIPT_SECRET not in target.read_text(encoding="utf-8")
    )
    leftovers = list(spawn.transcript_dir_for(result.session_id).rglob(".*.tmp"))
    assert leftovers == []


def test_the_chat_view_can_read_what_the_session_left(config, monkeypatch):
    """What T22 is for: the view T18 built finally has a source with data in it."""
    monkeypatch.setenv("FAKE_LMER_TRANSCRIPT", SESSION_TRANSCRIPT)
    result = spawn.spawn_session(config, request_for())
    assert wait_for(lambda: transcript_file(result.session_id).is_file())
    assert wait_for(lambda: registry.read_session(result.session_id) is None)

    page = transcripts.read_messages(result.session_id, limit=100)
    assert page.note is None
    assert [m.text for m in page.messages] == ["start\n/start", "cloning the repo now"]
    assert TRANSCRIPT_SECRET not in json.dumps(page.to_dict())


def test_a_crashed_session_s_transcript_is_scrubbed_too(config, monkeypatch):
    """Its entry is kept as the crash signal; its raw credentials are not."""
    monkeypatch.setenv("FAKE_LMER_TRANSCRIPT", SESSION_TRANSCRIPT)
    monkeypatch.setenv("FAKE_LMER_EXIT", "3")
    result = spawn.spawn_session(config, request_for())
    target = transcript_file(result.session_id)

    assert wait_for(
        lambda: target.is_file()
        and TRANSCRIPT_SECRET not in target.read_text(encoding="utf-8")
    ), "a crash must not leave a credential on disk"
    assert registry.read_session(result.session_id) is not None, (
        "the crash signal itself must still be there"
    )


def test_the_transcript_is_not_scrubbed_while_the_session_is_running(config, monkeypatch):
    """The harness holds the file open and appends to it.

    A rewrite in flight replaces the inode underneath that writer, so everything
    it appends afterwards is lost. The scrub is therefore tied to the process
    exiting — this asserts the negative first, then that a killed session (a
    crash, not a clean exit) still gets scrubbed.
    """
    monkeypatch.setenv("FAKE_LMER_TRANSCRIPT", SESSION_TRANSCRIPT)
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    result = spawn.spawn_session(config, request_for())
    target = transcript_file(result.session_id)
    try:
        assert wait_for(lambda: target.is_file())
        # Twice, with a beat in between: the first read could simply have won a
        # race, the second cannot while the child is still asleep.
        assert TRANSCRIPT_SECRET in target.read_text(encoding="utf-8")
        time.sleep(0.2)
        assert TRANSCRIPT_SECRET in target.read_text(encoding="utf-8")
    finally:
        os.kill(result.pid, 9)

    assert wait_for(
        lambda: TRANSCRIPT_SECRET not in target.read_text(encoding="utf-8")
    ), "a killed session's transcript still has to be scrubbed"


def test_a_session_whose_transcript_directory_cannot_be_created_still_starts(
    config, monkeypatch, tmp_path, caplog
):
    """Fail-soft: no transcript is the pre-T22 status quo, not a reason to refuse.

    The directory is made uncreatable by putting a regular file where its parent
    would be, which is an OSError from mkdir on any platform and needs no
    permission games.
    """
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setattr(
        spawn, "transcript_dir_for", lambda sid: blocker / f"{sid}.transcript"
    )

    # Kept alive for the same reason as the other entry-exists assertions: the
    # watcher reaps on a clean exit, and the stub is fast enough to win that race
    # under load. See the "exit handling" section for which tool fits which case.
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    result = spawn.spawn_session(config, request_for())
    try:
        assert registry.read_session(result.session_id) is not None
        assert not [
            spec for spec in mount_specs_in(result.command)
            if spec.split(":")[1:2] == [transcripts.CONTAINER_TRANSCRIPT_DIR]
        ], "a mount for a directory that does not exist would abort the launch"
    finally:
        os.kill(result.pid, 9)
    assert any("platform_transcript_dir_unusable" in r.message for r in caplog.records)


def write_user_harness(root, name, session_dir=None):
    """A drop-in harness under *root*, declaring where it writes if asked to."""
    directory = root / name
    directory.mkdir()
    manifest = {"schema": 1, "binary": name}
    if session_dir is not None:
        manifest["session_dir"] = session_dir
    (directory / "harness.json").write_text(json.dumps(manifest), encoding="utf-8")
    (directory / "runner.sh").write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    clear_user_harness_cache()
    return directory


def test_a_user_harness_that_declares_where_it_writes_gets_a_mount(
    config, _no_user_harnesses
):
    """Registry-driven, not a list of three: a harness installed without touching
    this codebase (issue #132) says where it writes in its manifest, and that is
    all the platform needs to keep its transcripts.

    The mount lands in the staging area rather than at the declared path (#293):
    ``~/.acme`` is a directory the image never heard of, so binding straight at
    ``~/.acme/sessions`` has the runtime create ``~/.acme`` root-owned before any
    container process exists. The declared path is delivered as a symlink by the
    entrypoint instead — see the link pair asserted below.
    """
    write_user_harness(_no_user_harnesses, "acme", "/home/developer/.acme/sessions")
    result = spawn.spawn_session(config, request_for())
    root = spawn.transcript_dir_for(result.session_id)

    staged = f"{CONTAINER_MOUNT_STAGING_DIR}/sessions/acme"
    assert mount_spec_for(result.command, staged) == f"{root / 'acme'}:{staged}:rw"
    assert not [
        spec for spec in mount_specs_in(result.command)
        if spec.split(":")[1:2] == ["/home/developer/.acme/sessions"]
    ], "the declared path is where the entrypoint puts the symlink, not a mount"
    assert spawn._harness_session_links() == [
        ("/home/developer/.acme/sessions", staged)
    ]
    assert stat.S_IMODE((root / "acme").stat().st_mode) == 0o700


def test_a_built_in_harness_still_mounts_at_the_path_it_declares(config):
    """Staging is for user harnesses only (#293).

    The image ships ~/.claude, ~/.codex and ~/.pi developer-owned, so those
    destinations already have the parents they need — there is nothing for the
    runtime to create root-owned, and a symlink hop would only add a way for the
    transcript to go missing.
    """
    result = spawn.spawn_session(config, request_for())
    root = spawn.transcript_dir_for(result.session_id)
    for name, container_dir in HARNESS_SESSION_DIRS.items():
        assert mount_spec_for(result.command, container_dir) == (
            f"{root / name}:{container_dir}:rw"
        )
        assert CONTAINER_MOUNT_STAGING_DIR not in container_dir
    assert spawn._harness_session_links() == [], "no built-in needs a link"


@pytest.mark.parametrize("bad", ["acme/sessions", "/home/developer/../acme"])
def test_a_user_harness_with_an_unusable_session_dir_costs_only_its_own_mount(
    config, _no_user_harnesses, bad
):
    """A relative path derives no host directory and a traversal leaves the tree
    the platform owns. Neither may cost the session — the drop-in still loads,
    and every other mount is still there."""
    write_user_harness(_no_user_harnesses, "acme", bad)
    result = spawn.spawn_session(config, request_for())

    specs = mount_specs_in(result.command)
    assert len(specs) == len(PLATFORM_MOUNT_DESTINATIONS), specs
    assert not [spec for spec in specs if "acme" in spec]
    assert not (spawn.transcript_dir_for(result.session_id) / "acme").exists()


@pytest.mark.parametrize("taken", [
    "/workspace",                          # the unconditional workspace mount
    "/workspace/",                         # …and the same path spelled loosely
    "/Agents/global",                      # the agent-files tree
    HARNESSES["claude"].session_dir,       # a built-in's transcript mount
])
def test_a_user_harness_claiming_a_platform_directory_is_skipped_not_obeyed(
    config, _no_user_harnesses, caplog, taken
):
    """One drop-in line must not quietly take over a platform mount — or, for
    ``lmer``'s own ``-v`` destinations, break every spawn on every harness.

    The transcript mounts are delivered as ``--mount-dir``, whose parser dedupes
    duplicate destinations itself (warn, last wins), so a manifest naming one of
    them would silently redirect what lands there. ``/workspace`` and
    ``/Agents/global`` are ``-v`` mounts that no dedupe sees, and Docker and
    Podman refuse a duplicate ``-v`` destination outright, so a manifest naming
    one of those would take the whole fleet down until someone found the file.
    The field's contract is warn-and-ignore, so either collision costs that
    harness its transcript mount and nothing else.
    """
    write_user_harness(_no_user_harnesses, "acme", taken)
    result = spawn.spawn_session(config, request_for())

    specs = mount_specs_in(result.command)
    assert not [spec for spec in specs if "acme" in spec]
    # The session still started — spawn_session raises when it refuses — and the
    # built-ins still have all their mounts. (Not asserted via the registry
    # entry: the stub session can exit and be reaped before the read, and this
    # test is about the mount set, not the entry's lifetime.)
    for container_dir in HARNESS_SESSION_DIRS.values():
        assert mount_spec_for(result.command, container_dir)
    assert len(specs) == len(PLATFORM_MOUNT_DESTINATIONS), specs
    assert any(
        "platform_transcript_session_dir_taken" in r.message for r in caplog.records
    )


def test_two_user_harnesses_sharing_a_session_dir_keep_the_first(
    config, _no_user_harnesses, caplog
):
    """Same refusal, between drop-ins: unchecked, the second mount at that
    destination would silently displace the first — ``--mount-dir``'s parser
    dedupes and the last entry wins — so one drop-in would swallow another
    harness's transcripts. Load order is the drop-in directory sorted by name, so
    "acme" is the one that keeps its transcript."""
    shared = "/home/developer/.shared/sessions"
    write_user_harness(_no_user_harnesses, "acme", shared)
    write_user_harness(_no_user_harnesses, "bravo", shared)
    result = spawn.spawn_session(config, request_for())
    root = spawn.transcript_dir_for(result.session_id)

    # The collision is decided on the declared path; what the winner then gets
    # is its staged mount (#293) and the link back to the declared one.
    staged = f"{CONTAINER_MOUNT_STAGING_DIR}/sessions/acme"
    assert mount_spec_for(result.command, staged) == f"{root / 'acme'}:{staged}:rw"
    assert spawn._harness_session_links() == [(shared, staged)]
    assert not [spec for spec in mount_specs_in(result.command) if "bravo" in spec]
    assert any(
        "platform_transcript_session_dir_taken harness=bravo" in r.getMessage()
        for r in caplog.records
    )


@pytest.mark.parametrize("declared, event", [
    # The container home itself: absolute, no "..", equal to nothing the
    # platform mounts — and an empty 0700 directory bound over it hides
    # ~/.npm-global/bin and ~/.local/bin, so no harness could start at all.
    ("/home/developer", "platform_transcript_session_dir_outside_home"),
    # Outside the home entirely; /etc and / are the same argument.
    ("/etc", "platform_transcript_session_dir_outside_home"),
    # Inside the home, equal to nothing, but the parent of pi's session
    # directory: mounting it hides pi's configuration beside it.
    ("/home/developer/.pi", "platform_transcript_session_dir_covers"),
])
def test_a_user_harness_declaring_a_directory_above_the_platforms_is_skipped(
    config, _no_user_harnesses, caplog, declared, event
):
    """Passing the manifest parser's shape check is not enough to be mounted.

    The mount is ``rw``, made on every spawn whatever harness the session
    resolves to, and its host side is an empty directory — so a declaration that
    is an *ancestor* of the container's own layout hides that layout rather than
    colliding with it, which no equality check sees. Same warn-and-skip cost as a
    collision: the harness loses its transcript mount, the session starts.
    ``/home/developer/.acme/sessions`` is the well-behaved shape and still mounts
    (test_a_user_harness_that_declares_where_it_writes_gets_a_mount).
    """
    write_user_harness(_no_user_harnesses, "acme", declared)
    result = spawn.spawn_session(config, request_for())

    specs = mount_specs_in(result.command)
    assert not [spec for spec in specs if "acme" in spec]
    # The session still started — spawn_session raises when it refuses — and the
    # built-ins still have all their mounts. (Same reaper-race reasoning as the
    # platform-directory test above: the stub session's registry entry can be
    # gone before a read.)
    for container_dir in HARNESS_SESSION_DIRS.values():
        assert mount_spec_for(result.command, container_dir)
    assert len(specs) == len(PLATFORM_MOUNT_DESTINATIONS), specs
    assert any(event in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("declared", [
    # The staging root itself, which is a reserved destination like the ask
    # channel and the workspace.
    CONTAINER_MOUNT_STAGING_DIR,
    # And inside it, where the platform generates this very harness's mount
    # destination — a containment no equality check and no "does it cover a
    # platform mount" check can see, since it points the other way.
    f"{CONTAINER_MOUNT_STAGING_DIR}/sessions/acme",
    f"{CONTAINER_MOUNT_STAGING_DIR}/creds/0",
])
def test_a_user_harness_declaring_a_directory_in_the_staging_area_is_skipped(
    config, _no_user_harnesses, caplog, declared
):
    """The staging area is lmer's own (#293), so a manifest may not claim it.

    A declaration in there would have the platform stage a mount on top of its
    own staging layout, and hand the entrypoint a pair whose two halves name the
    same tree. Same warn-and-skip cost as every other refused declaration: the
    harness loses its transcript mount and the session starts.
    """
    write_user_harness(_no_user_harnesses, "acme", declared)
    result = spawn.spawn_session(config, request_for())

    specs = mount_specs_in(result.command)
    assert not [spec for spec in specs if "acme" in spec]
    assert len(specs) == len(PLATFORM_MOUNT_DESTINATIONS), specs
    assert any(
        "platform_transcript_session_dir_in_staging" in r.getMessage()
        or "platform_transcript_session_dir_taken" in r.getMessage()
        for r in caplog.records
    )


def test_the_child_is_told_which_declared_paths_to_link(
    config, _no_user_harnesses, monkeypatch
):
    """The container half of the fix travels as LMER_MOUNT_LINKS (#293).

    The pair is what the entrypoint's linker consumes; without it the staged
    mount is delivered to a path no harness looks at, which is the same missing
    transcript the staging was introduced to avoid.
    """
    write_user_harness(_no_user_harnesses, "acme", "/home/developer/.acme/sessions")
    captured = {}
    real_popen = spawn.subprocess.Popen

    def spy(command, **kwargs):
        captured.update(kwargs.get("env") or {})
        return real_popen(command, **kwargs)

    monkeypatch.setattr(spawn.subprocess, "Popen", spy)
    spawn.spawn_session(config, request_for())
    assert captured[MOUNT_LINKS_ENV] == (
        f"/home/developer/.acme/sessions:{CONTAINER_MOUNT_STAGING_DIR}/sessions/acme"
    )


def test_a_session_with_nothing_to_link_is_told_that_in_blank(config, monkeypatch):
    """Blank, not absent — the child is ``lmer`` and it seeds its environment
    from .env files first-wins, so a deleted key is one a stale file may
    re-supply (the LMER_ASK_DIR/LMER_NO_REPO precedent). An inherited value is
    dropped for the sharper version of the same reason: a daemon started from
    inside a session carries that session's pairs, which name mounts this
    container does not have."""
    monkeypatch.setenv(MOUNT_LINKS_ENV, "/somebody/elses:/staged/mount")
    captured = {}
    real_popen = spawn.subprocess.Popen

    def spy(command, **kwargs):
        captured.update(kwargs.get("env") or {})
        return real_popen(command, **kwargs)

    monkeypatch.setattr(spawn.subprocess, "Popen", spy)
    spawn.spawn_session(config, request_for())
    assert captured[MOUNT_LINKS_ENV] == "", (
        "no user harness declared anything, so there is nothing to link"
    )


def test_scrubbing_a_session_that_wrote_no_transcript_is_not_fatal(config):
    """The stub writes nothing unless asked, so this is the plain spawn path."""
    result = spawn.spawn_session(config, request_for())
    assert wait_for(lambda: registry.read_session(result.session_id) is None)
    assert spawn.transcript_dir_for(result.session_id).is_dir()
    assert list(spawn.transcript_dir_for(result.session_id).rglob("*.jsonl")) == []


# --- the session's own log (#150) --------------------------------------------
#
# The host-side tee is written by a thread in this process holding the PTY master,
# an fd that dies with the daemon — so a restart used to cost every live session
# its scrollback (T36 recovers what it can over the control plane). A spawn now
# mounts a third per-session directory for the container's own supervisor to write
# its log into, and the read path prefers that file when it is there.
#
# What these tests are really about is the *when*. The writer ships in the session
# image and not in this checkout, so the default stub deliberately writes nothing:
# an older worker must keep behaving exactly as it did, forever, and the choice
# must be made by probing the file rather than by knowing anything about versions.

def test_the_container_log_directory_exists_before_the_session_starts(config):
    """The container mounts it; a directory created afterwards is too late."""
    result = spawn.spawn_session(config, request_for())
    directory = spawn.container_log_dir_for(result.session_id)
    assert directory.is_dir()
    assert directory.parent == store.logs_dir(), "beside the PTY log, by design"


def test_the_container_log_directory_is_private_to_this_user(config):
    """It holds every byte the session drew, and it is rw-mounted into a container."""
    result = spawn.spawn_session(config, request_for())
    mode = stat.S_IMODE(spawn.container_log_dir_for(result.session_id).stat().st_mode)
    assert mode == 0o700, f"expected 0700, got {oct(mode)}"


def test_the_container_log_mount_satisfies_lmer_s_own_validator(config):
    """Handed to the parser that will actually read it, as with the transcript.

    Asked of ``spawn``'s copy of the constant rather than the supervisor's: the
    suite redirects the writer's copy away from the live session log
    (``_isolate_session_log_dir``), and this test is about the destination the
    command being inspected was built from.
    """
    result = spawn.spawn_session(config, request_for())
    spec = mount_spec_for(result.command, spawn.CONTAINER_SESSION_LOG_DIR)
    specs = parse_dir_mount_specs([spec], "")
    assert len(specs) == 1
    assert specs[0].host == spawn.container_log_dir_for(result.session_id)
    assert specs[0].container == spawn.CONTAINER_SESSION_LOG_DIR
    assert specs[0].mode == "rw", "the supervisor appends to it all session long"


def test_an_older_image_writes_no_log_and_is_served_the_host_tee(config):
    """The mixed-fleet guarantee, end to end: nothing changes for an old worker.

    The stub is launched with the mount and ignores it, which is exactly what a
    session image without the in-container writer does — and the platform must then
    serve the tee, as it always did.
    """
    result = spawn.spawn_session(config, request_for())
    assert spawn.wait_for_exit_recorded(result.session_id)

    assert spawn.container_log_dir_for(result.session_id).is_dir()
    assert not spawn.container_log_path_for(result.session_id).exists()
    path, source = session_io.canonical_log(result.session_id)
    assert (path, source) == (
        spawn.log_path_for(result.session_id), session_io.LOG_SOURCE_HOST,
    )
    # `_watch` and `_drain` are separate threads for separate events, so the tee
    # can still be catching up when the exit is already recorded — nothing
    # promises otherwise, and reading the file straight raced it in CI.
    assert wait_for(
        lambda: b"fake lmer started" in session_io.read_log(result.session_id).data
    ), session_io.read_log(result.session_id).data


def test_a_newer_image_writes_its_own_log_and_that_is_what_is_served(
    config, monkeypatch
):
    """The upgrade path, through the real mount argument the stub was given.

    The stub finds the host directory by the mount's container destination — so
    this fails if the mount is malformed, aimed elsewhere, or absent, rather than
    asserting about a string spawn.py meant to build.
    """
    monkeypatch.setenv("FAKE_LMER_SESSION_LOG", "written from inside the container")
    result = spawn.spawn_session(config, request_for())
    assert spawn.wait_for_exit_recorded(result.session_id)

    logged = spawn.container_log_path_for(result.session_id)
    assert logged.is_file(), "the stub never found the session-log mount"
    path, source = session_io.canonical_log(result.session_id)
    assert (path, source) == (logged, session_io.LOG_SOURCE_CONTAINER)
    chunk = session_io.read_log(result.session_id)
    assert chunk.data == b"written from inside the container"
    assert b"fake lmer started" not in chunk.data, "one source per read, not both"


def test_the_session_s_own_log_outlives_a_clean_exit(config, monkeypatch):
    """It is the scrollback of a finished session, so the reap must not take it.

    The ports file beside it *is* removed on a clean exit; the two are checked
    together because that is the distinction the cleanup has to keep making.
    """
    monkeypatch.setenv("FAKE_LMER_SESSION_LOG", "still here afterwards")
    result = spawn.spawn_session(config, request_for())
    assert spawn.wait_for_exit_recorded(result.session_id)

    assert spawn.container_log_path_for(result.session_id).read_bytes() == (
        b"still here afterwards"
    )
    assert not spawn.ports_file_for(result.session_id).exists()


def test_a_session_whose_log_directory_cannot_be_created_still_starts(
    config, monkeypatch, tmp_path, caplog
):
    """Fail-soft: no in-container log is the status quo, not a reason to refuse.

    A session that cannot be started is worse than a session recorded only by the
    host-side tee — which is what every session was before this existed.
    """
    blocker = tmp_path / "blocked"
    blocker.write_text("not a directory", encoding="utf-8")
    monkeypatch.setattr(
        spawn, "container_log_dir_for", lambda sid: blocker / f"{sid}.session"
    )

    # Kept alive for the same reason as the other entry-exists assertions: the
    # watcher reaps on a clean exit and the stub is fast enough to win that race.
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    result = spawn.spawn_session(config, request_for())
    try:
        assert registry.read_session(result.session_id) is not None
        assert not [
            spec for spec in mount_specs_in(result.command)
            if spec.split(":")[1:2] == [supervisor.CONTAINER_SESSION_LOG_DIR]
        ], "a mount for a directory that does not exist would abort the launch"
    finally:
        os.kill(result.pid, 9)
    assert any(
        "platform_container_log_dir_unusable" in r.message for r in caplog.records
    )


# --- crash detection with a lingering grandchild -----------------------------
#
# The bug this locks in: `kill -9` on a session whose grandchild still held the
# PTY slave open left the drain thread blocked, so nothing reaped the child. The
# zombie kept answering kill(pid, 0) and the fleet view reported it as `running`.

@pytest.fixture
def lingering_lmer(tmp_path):
    """A stub that leaves a background process holding the PTY open."""
    script = tmp_path / "lingering-lmer"
    script.write_text(
        "#!/bin/sh\n"
        'echo "lingering lmer started"\n'
        "sleep 120 &\n"          # inherits the pty; outlives the parent
        "sleep 120\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def test_sigkilled_session_is_detected_despite_a_grandchild_on_the_pty(
    platform_root, lingering_lmer
):
    config = cfg.load({"lmer_bin": str(lingering_lmer)})
    result = spawn.spawn_session(config, request_for())

    assert wait_for(
        lambda: registry.is_live(registry.read_session(result.session_id)),
        timeout=5.0,
    ), "session should start out live"

    os.kill(result.pid, 9)

    assert wait_for(
        lambda: not registry.is_live(registry.read_session(result.session_id)),
        timeout=5.0,
    ), "a SIGKILLed session must stop reading as live even with the PTY held open"

    entry = registry.read_session(result.session_id)
    assert entry is not None, "the entry must survive as the crash signal"


# --- transcript hijack ------------------------------------------------------
#
# --mount-dir stays permitted (mounting unrelated data into a session is
# legitimate), but last-wins means a caller aiming one at the container's
# transcript path would redirect the harness's JSONL somewhere the platform does
# not own: an empty chat view, and an UNSCRUBBED transcript outside the 0700 tree
# the scrub-on-exit knows about.

@pytest.mark.parametrize("hijack", [
    ("--mount-dir", "/tmp/mine:/home/developer/.claude/projects:rw"),
    ("--mount-dir=/tmp/mine:/home/developer/.claude/projects",),
    ("--mount-dir", "/tmp/mine:/home/developer/.claude/projects/:rw"),
])
def test_a_mount_aimed_at_the_transcript_destination_is_refused(config, hijack):
    with pytest.raises(spawn.SpawnError, match="may not target"):
        spawn.spawn_session(config, request_for(extra_args=hijack))


@pytest.mark.parametrize("container_dir", sorted(HARNESS_SESSION_DIRS.values()))
def test_a_mount_aimed_at_any_harness_transcript_destination_is_refused(
    config, container_dir
):
    """The refusal follows the mounts (#280): every declared session directory is
    a place the platform now mounts, so every one of them is a place a redirect
    would leave an unscrubbed transcript outside the tree it owns."""
    with pytest.raises(spawn.SpawnError, match="may not target"):
        spawn.spawn_session(
            config,
            request_for(extra_args=("--mount-dir", f"/tmp/mine:{container_dir}:rw")),
        )


@pytest.mark.parametrize("hijack", [
    ("--mount-dir", f"/tmp/mine:{supervisor.CONTAINER_SESSION_LOG_DIR}:rw"),
    ("--mount-dir=/tmp/mine:" + supervisor.CONTAINER_SESSION_LOG_DIR,),
    ("--mount-dir", f"/tmp/mine:{supervisor.CONTAINER_SESSION_LOG_DIR}/:rw"),
])
def test_a_mount_aimed_at_the_session_log_destination_is_refused(config, hijack):
    """Last-wins would send the session's record somewhere nothing reads it back.

    Worse than losing it: the platform would keep serving the file at the path it
    owns, which the redirect leaves empty — a terminal view showing nothing for a
    session that is working fine.
    """
    with pytest.raises(spawn.SpawnError, match="may not target"):
        spawn.spawn_session(config, request_for(extra_args=hijack))


@pytest.mark.parametrize("hijack", [
    ("--mount-dir", f"/tmp/mine:{CONTAINER_MOUNT_STAGING_DIR}:rw"),
    ("--mount-dir=/tmp/mine:" + CONTAINER_MOUNT_STAGING_DIR,),
    ("--mount-dir", f"/tmp/mine:{CONTAINER_MOUNT_STAGING_DIR}/:rw"),
    ("--mount-dir", f"/tmp/mine:{CONTAINER_MOUNT_STAGING_DIR}/sessions:rw"),
    ("--mount-dir", f"/tmp/mine:{CONTAINER_MOUNT_STAGING_DIR}/sessions/acme:rw"),
    ("--mount-dir", f"/tmp/mine:{CONTAINER_MOUNT_STAGING_DIR}/creds/0:ro"),
])
def test_a_mount_aimed_into_the_staging_area_is_refused(config, hijack):
    """The whole subtree, not one path (#293): the platform's user-harness mounts
    land at generated paths under it, so a caller's mount anywhere inside can
    shadow one — or supply the directory the entrypoint links a declared path
    to, which is a harness reading credentials the caller chose."""
    with pytest.raises(spawn.SpawnError, match="may not target"):
        spawn.spawn_session(config, request_for(extra_args=hijack))


@pytest.mark.parametrize("hijack", [
    ("--mount-file", f"/tmp/mine:{CONTAINER_MOUNT_STAGING_DIR}/creds/0:ro"),
    ("--mount-file=/tmp/mine:" + f"{CONTAINER_MOUNT_STAGING_DIR}/creds/0",),
    ("--mount-file", f"/tmp/mine:{CONTAINER_MOUNT_STAGING_DIR}/sessions/acme/x.jsonl"),
])
def test_a_file_mount_aimed_into_the_staging_area_is_refused(config, hijack):
    """``--mount-file`` reaches the staging area too, and is the flag that fits
    it: a staged *credential* is a file (``.lmer-mounts/creds/<n>``), so the
    subtree refusal has to cover the file flag or the session's harness can be
    handed a credential the caller supplied."""
    with pytest.raises(spawn.SpawnError, match="may not target"):
        spawn.spawn_session(config, request_for(extra_args=hijack))


def test_an_unrelated_mount_file_is_still_allowed(config):
    """Only the staging aim is refused; the flag keeps everything else it does —
    the protected session/ask/log destinations stay a --mount-dir rule, since
    every one of them is a directory."""
    result = spawn.spawn_session(
        config,
        request_for(extra_args=("--mount-file", "/tmp/mine:/home/developer/.netrc:ro")),
    )
    assert "/tmp/mine:/home/developer/.netrc:ro" in result.command


def test_a_mount_beside_the_staging_area_is_not_refused(config):
    """Components, not a string prefix: ``.lmer-mounts-backup`` starts with the
    staging path and is nowhere inside it."""
    result = spawn.spawn_session(
        config,
        request_for(extra_args=(
            "--mount-dir", f"/tmp/mine:{CONTAINER_MOUNT_STAGING_DIR}-backup:ro",
        )),
    )
    assert f"/tmp/mine:{CONTAINER_MOUNT_STAGING_DIR}-backup:ro" in result.command


def test_an_unrelated_mount_dir_is_still_allowed(config):
    """The flag exists for a reason; only the one dishonest aim is refused."""
    result = spawn.spawn_session(
        config, request_for(extra_args=("--mount-dir", "/tmp/data:/data:ro"))
    )
    assert "--mount-dir" in result.command
    assert "/tmp/data:/data:ro" in result.command


def test_a_hijack_after_a_bare_double_dash_is_not_lmers_problem(config):
    """Everything after `--` is the container's command line, not lmer's."""
    result = spawn.spawn_session(
        config,
        request_for(extra_args=(
            "--", "echo", "--mount-dir", "/tmp/x:/home/developer/.claude/projects",
        )),
    )
    assert result.session_id


# --- the ask channel (T23) ---------------------------------------------------
#
# A spawned session gets a second per-session directory mounted in: the channel
# it posts questions to and reads the operator's answers from (spec D26). Two
# halves have to be true together — the mount, and the environment variable that
# tells the agent it has one — because either alone is a session that posts
# questions nobody reads or waits for answers nobody can write.

def test_the_ask_channel_exists_before_the_session_starts(config):
    result = spawn.spawn_session(config, request_for())
    directory = spawn.ask_dir_for(result.session_id)
    assert directory.is_dir()
    assert directory.parent == store.logs_dir(), "beside the PTY log, by design"


def test_the_ask_channel_is_private_to_this_user(config):
    result = spawn.spawn_session(config, request_for())
    mode = stat.S_IMODE(spawn.ask_dir_for(result.session_id).stat().st_mode)
    assert mode == 0o700, f"expected 0700, got {oct(mode)}"


def test_the_ask_mount_satisfies_lmer_s_own_validator(config):
    """Handed to the parser that will actually read it, as with the transcript."""
    result = spawn.spawn_session(config, request_for())
    spec = mount_spec_for(result.command, ask.CONTAINER_ASK_DIR)
    specs = parse_dir_mount_specs([spec], "")
    assert len(specs) == 1
    assert specs[0].host == spawn.ask_dir_for(result.session_id)
    assert specs[0].container == ask.CONTAINER_ASK_DIR
    assert specs[0].mode == "rw", "the session writes its questions into it"


@pytest.mark.parametrize("kind", [registry.WORKER_KIND, registry.ASSISTANT_KIND])
def test_the_platform_mounts_do_not_collide(config, monkeypatch, kind):
    """Validate the actual launch mounts before the child can retire them.

    Two mounts at one destination is the container runtime aborting the launch,
    so check the whole set with the real parser and reject its deduplication.
    The immediately exiting stub can remove its status directory before spawn
    returns: validating host paths after that races legitimate cleanup.
    """
    real_popen = spawn.subprocess.Popen
    specs = []

    def validate_then_launch(command, **kwargs):
        specs.extend(parse_dir_mount_specs(mount_specs_in(command), ""))
        return real_popen(command, **kwargs)

    with monkeypatch.context() as launch_patch:
        launch_patch.setattr(spawn.subprocess, "Popen", validate_then_launch)
        result = spawn.spawn_session(config, request_for(), kind=kind)
    assert spawn.wait_for_exit_recorded(result.session_id)

    expected = set(PLATFORM_MOUNT_DESTINATIONS)
    if kind == registry.ASSISTANT_KIND:
        expected.add(memory.CONTAINER_STAGED_DIR)
    assert len(specs) == len(mount_specs_in(result.command)) == len(expected)
    assert {spec.container for spec in specs} == expected
    assert all(spec.mode == "rw" for spec in specs)


def test_the_ask_mount_precedes_a_container_command(config):
    """After a bare `--` the flag is an argument to the container's command."""
    result = spawn.spawn_session(
        config, request_for(extra_args=("--", "echo", "hi"))
    )
    last_mount = max(
        index for index, arg in enumerate(result.command) if arg == "--mount-dir"
    )
    assert last_mount < result.command.index("--")


def test_the_child_sees_both_halves_of_the_channel(config):
    """The mount and the variable, as the spawned process actually got them.

    The stub locates the mount by its container destination and writes what
    ``LMER_ASK_DIR`` held into it — so this fails if either half is missing, and
    the file arriving at all is the mount working.
    """
    result = spawn.spawn_session(config, request_for())
    marker = spawn.ask_dir_for(result.session_id) / "child-saw-env"
    assert wait_for(marker.is_file), "the stub never found the ask mount"
    assert marker.read_text(encoding="utf-8") == ask.CONTAINER_ASK_DIR


def test_the_child_environment_carries_the_container_path(config, monkeypatch):
    """The value is the *container* path, not the host directory.

    The host path exists only on this side of the mount; handing it down would
    give the in-container CLI a directory that is not there — the "not
    orchestrated" exit, on a session that very much was.
    """
    captured = {}
    real_popen = spawn.subprocess.Popen

    def spy(command, **kwargs):
        captured.update(kwargs.get("env") or {})
        return real_popen(command, **kwargs)

    monkeypatch.setattr(spawn.subprocess, "Popen", spy)
    spawn.spawn_session(config, request_for())
    assert captured[ask.ASK_DIR_ENV] == ask.CONTAINER_ASK_DIR


def test_a_session_whose_channel_cannot_be_created_still_starts(
    config, monkeypatch, caplog
):
    """Fail-soft, and honest: no directory means no variable either.

    A session told it has a channel that was never mounted would post questions
    into nothing and block on answers that cannot arrive — strictly worse than
    having no channel at all, which ``lmer-ask`` reports as exit 3.
    """
    captured = {}
    real_popen = spawn.subprocess.Popen

    def spy(command, **kwargs):
        captured.update(kwargs.get("env") or {})
        return real_popen(command, **kwargs)

    monkeypatch.setattr(spawn.subprocess, "Popen", spy)
    monkeypatch.setattr(spawn.ask, "prepare_ask_dir", lambda sid: None)

    result = spawn.spawn_session(config, request_for())
    assert result.session_id
    assert captured[ask.ASK_DIR_ENV] == "", (
        "blank is the channel protocol's own 'not set', and unlike a deleted "
        "key it cannot be re-supplied by the child's .env seeding"
    )
    assert not [
        spec for spec in mount_specs_in(result.command)
        if spec.split(":")[1:2] == [ask.CONTAINER_ASK_DIR]
    ]


def test_an_inherited_ask_dir_is_not_passed_through(config, monkeypatch):
    """A daemon started from inside a session must not hand its own channel on."""
    monkeypatch.setenv(ask.ASK_DIR_ENV, "/somebody/elses/channel")
    captured = {}
    real_popen = spawn.subprocess.Popen

    def spy(command, **kwargs):
        captured.update(kwargs.get("env") or {})
        return real_popen(command, **kwargs)

    monkeypatch.setattr(spawn.subprocess, "Popen", spy)
    monkeypatch.setattr(spawn.ask, "prepare_ask_dir", lambda sid: None)
    spawn.spawn_session(config, request_for())
    assert captured[ask.ASK_DIR_ENV] == ""
    with pytest.raises(protocol.ChannelUnavailable):
        # The value the child's own resolver gets, not just the string: blank
        # is the "this session was not orchestrated" exit, same as absent.
        protocol.resolve_channel_dir(env=captured)


def test_the_blanked_variables_survive_the_childs_env_file_seeding(
    config, monkeypatch, tmp_path
):
    """Neither withheld variable can come back through the child's ``.env``.

    The child is ``lmer``, and its ``main()`` seeds its own environment from
    ``.env`` files first-wins — skipping only a variable that is already
    *present* — before either of these is read. Withholding them by deletion
    would therefore be undone by the very files the child reads next: a
    deployment with ``LMER_NO_REPO=1`` in its ``.env`` would get workers running
    on an empty /workspace while their request names a repository, and the ask
    variable has the same shape. One file tier is enough to prove it; the
    seeding rule is the same at every tier.

    Regression contract: with either variable deleted rather than blanked, the
    seeding below re-supplies it and these assertions fail.
    """
    from lmer_cli.cli import apply_env_file_defaults
    from lmer_cli.util import get_bool_env

    env_file = tmp_path / "deploy.env"
    env_file.write_text(
        f"{spawn.NO_REPO_ENV}=1\n{ask.ASK_DIR_ENV}=/somebody/elses/channel\n",
        encoding="utf-8",
    )
    captured = {}
    real_popen = spawn.subprocess.Popen

    def spy(command, **kwargs):
        captured.update(kwargs.get("env") or {})
        return real_popen(command, **kwargs)

    monkeypatch.setattr(spawn.subprocess, "Popen", spy)
    # No channel to mount, and a request that names a repository: the one spawn
    # where both variables are the daemon's to withhold.
    monkeypatch.setattr(spawn.ask, "prepare_ask_dir", lambda sid: None)
    spawn.spawn_session(config, request_for())

    # The child's real seeding, run against the environment it was handed.
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(os, "environ", captured)
        apply_env_file_defaults([("deployment .env", env_file)])
        no_repo_reading = get_bool_env(spawn.NO_REPO_ENV)

    assert captured[spawn.NO_REPO_ENV] == "", (
        "a blank value is present, so first-wins seeding must skip it"
    )
    assert not no_repo_reading, (
        "and the child must still resolve a session that has its repository"
    )
    assert captured[ask.ASK_DIR_ENV] == ""
    with pytest.raises(protocol.ChannelUnavailable):
        protocol.resolve_channel_dir(env=captured)

    # Control: the same file does seed an environment that lacks both keys, so
    # the assertions above rest on the blanking, not on a no-op seeding.
    without_them: dict[str, str] = {}
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(os, "environ", without_them)
        apply_env_file_defaults([("deployment .env", env_file)])
    assert without_them[spawn.NO_REPO_ENV] == "1"
    assert without_them[ask.ASK_DIR_ENV] == "/somebody/elses/channel"


@pytest.mark.parametrize("hijack", [
    ("--mount-dir", "/tmp/mine:/home/developer/.lmer-ask:rw"),
    ("--mount-dir=/tmp/mine:/home/developer/.lmer-ask",),
    ("--mount-dir", "/tmp/mine:/home/developer/.lmer-ask/:rw"),
])
def test_a_mount_aimed_at_the_ask_channel_is_refused(config, hijack):
    """Redirecting it would send the session's questions where nobody looks."""
    with pytest.raises(spawn.SpawnError, match="may not target"):
        spawn.spawn_session(config, request_for(extra_args=hijack))


def test_the_container_path_is_the_one_the_guard_protects():
    """The literal in the hijack parameters above, kept honest."""
    assert ask.CONTAINER_ASK_DIR == "/home/developer/.lmer-ask"


# --- the chat upload store (#246) ---------------------------------------------
#
# A third per-session directory, and the same two halves as the ask channel: the
# mount, and the variable that tells the agent it has one. A file the operator
# attaches to the chat is written into this directory host-side while the session
# runs, so it has to be mounted before the container starts — nothing can add one
# to a container that is already up, which is exactly what the route's refusal
# says to a session spawned before this shipped.

def test_the_upload_store_exists_before_the_session_starts(config):
    result = spawn.spawn_session(config, request_for())
    directory = spawn.upload_dir_for(result.session_id, registry.WORKER_KIND)
    assert directory.is_dir()
    assert directory.parent == store.logs_dir(), "beside the PTY log, by design"


def test_the_upload_store_is_private_to_this_user(config):
    """It holds whatever was on the operator's screen, credentials included."""
    result = spawn.spawn_session(config, request_for())
    directory = spawn.upload_dir_for(result.session_id, registry.WORKER_KIND)
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700


def test_the_upload_mount_satisfies_lmer_s_own_validator(config):
    """Handed to the parser that will actually read it, as the others are."""
    result = spawn.spawn_session(config, request_for())
    spec = mount_spec_for(result.command, uploads.CONTAINER_UPLOADS_DIR)
    specs = parse_dir_mount_specs([spec], "")
    assert len(specs) == 1
    assert specs[0].host == spawn.upload_dir_for(
        result.session_id, registry.WORKER_KIND
    )
    assert specs[0].container == uploads.CONTAINER_UPLOADS_DIR
    assert specs[0].mode == "rw", (
        "the daemon writes attachments in and the session moves them out"
    )


def test_the_child_sees_both_halves_of_the_upload_store(config):
    """As the spawned process actually got them: the stub finds the mount by its
    destination and writes what ``LMER_UPLOADS_DIR`` held into it."""
    result = spawn.spawn_session(config, request_for())
    marker = spawn.upload_dir_for(
        result.session_id, registry.WORKER_KIND
    ) / "child-saw-env"
    assert wait_for(marker.is_file), "the stub never found the upload mount"
    assert marker.read_text(encoding="utf-8") == uploads.CONTAINER_UPLOADS_DIR


def test_the_registry_entry_records_that_this_session_can_be_handed_a_file(
    config, monkeypatch,
):
    """The route reads this rather than looking for the directory: uber lmer's
    store is per host, so its existence says nothing about the container that is
    running now.

    Kept alive through the assertion with ``FAKE_LMER_SLEEP``: a clean exit reaps
    the entry, so reading it after a stub that exits immediately is a race. The
    ``--sleep`` this used to pass is not a flag the stub or ``lmer`` has.
    """
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    result = spawn.spawn_session(config, request_for())
    entry = registry.read_session(result.session_id) or {}
    assert entry.get("uploads", {}).get("container_path") == (
        uploads.CONTAINER_UPLOADS_DIR
    )
    assert entry["uploads"]["path"] == str(
        spawn.upload_dir_for(result.session_id, registry.WORKER_KIND)
    )


def test_uber_lmer_uploads_land_in_the_host_store_not_a_session_one(
    config, monkeypatch
):
    """Clarification 3: one directory the assistant manages across incarnations,
    which is the same choice its memory store makes (#325)."""
    captured = {}
    real_popen = spawn.subprocess.Popen

    def spy(command, **kwargs):
        captured["env"] = dict(kwargs.get("env") or {})
        captured["command"] = list(command)
        return real_popen(command, **kwargs)

    monkeypatch.setattr(spawn.subprocess, "Popen", spy)
    spawn.spawn_session(config, request_for(), kind=registry.ASSISTANT_KIND)
    spec = mount_spec_for(captured["command"], uploads.CONTAINER_UPLOADS_DIR)
    assert spec.split(":")[0] == str(uploads.assistant_upload_dir())
    assert captured["env"][uploads.UPLOADS_DIR_ENV] == uploads.CONTAINER_UPLOADS_DIR


def test_a_session_whose_upload_store_cannot_be_created_still_starts(
    config, monkeypatch, caplog
):
    """Fail-soft, and honest on both sides: no directory means no variable, so
    nothing tells the agent to read a place nothing was mounted at."""
    monkeypatch.setattr(uploads, "prepare_upload_dir", lambda _directory: None)
    captured = {}
    real_popen = spawn.subprocess.Popen

    def spy(command, **kwargs):
        captured["env"] = dict(kwargs.get("env") or {})
        captured["command"] = list(command)
        return real_popen(command, **kwargs)

    monkeypatch.setattr(spawn.subprocess, "Popen", spy)
    # Alive through the read, for the reason the test above gives.
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    result = spawn.spawn_session(config, request_for())
    assert result.session_id
    assert uploads.CONTAINER_UPLOADS_DIR not in [
        spec.split(":")[1] for spec in mount_specs_in(captured["command"])
    ]
    assert captured["env"][uploads.UPLOADS_DIR_ENV] == ""
    entry = registry.read_session(result.session_id) or {}
    assert entry.get("uploads") == {}, "and the entry says so, so the route refuses"


def test_the_variable_is_never_inherited_from_the_daemon(config, monkeypatch):
    """A daemon started from inside a session carries the variable. Inheriting it
    would tell a session with no mount that it has one."""
    monkeypatch.setenv(uploads.UPLOADS_DIR_ENV, "/somewhere/else")
    monkeypatch.setattr(uploads, "prepare_upload_dir", lambda _directory: None)
    captured = {}
    real_popen = spawn.subprocess.Popen

    def spy(command, **kwargs):
        captured.update(dict(kwargs.get("env") or {}))
        return real_popen(command, **kwargs)

    monkeypatch.setattr(spawn.subprocess, "Popen", spy)
    spawn.spawn_session(config, request_for())
    assert captured[uploads.UPLOADS_DIR_ENV] == ""


@pytest.mark.parametrize("hijack", [
    ("--mount-dir", f"/tmp:{uploads.CONTAINER_UPLOADS_DIR}:rw"),
    ("--mount-dir", f"/tmp:{uploads.CONTAINER_UPLOADS_DIR}"),
])
def test_a_caller_may_not_redirect_the_upload_store(config, hijack):
    """Last-wins dedupe would hand a caller the operator's attachments."""
    with pytest.raises(spawn.SpawnError, match="may not target"):
        spawn.spawn_session(config, request_for(extra_args=hijack))


def test_the_upload_container_path_is_the_one_the_guard_protects():
    """The literal in the parameters above, kept honest."""
    assert uploads.CONTAINER_UPLOADS_DIR == "/home/developer/.lmer-uploads"


# --- the exit observation point ----------------------------------------------
#
# `spawn_session` returns while a thread is still waiting on the child, so
# "has this session's ending been recorded?" had no answer and callers inferred
# it by re-reading the registry until it changed. That inference is a race, and
# it is the one that produced three separate gate failures.

def test_the_ending_is_observable_rather_than_inferred(config):
    result = spawn.spawn_session(config, request_for())

    assert spawn.wait_for_exit_recorded(result.session_id, timeout=10), (
        "nothing signalled that the ending had been recorded"
    )
    # Everything the watcher does is done by the time it fires, not merely begun.
    assert registry.read_session(result.session_id) is None


def test_waiting_on_a_session_that_has_not_ended_times_out_falsely(config, monkeypatch):
    """The negative case, and the reason the return value is a bool.

    A caller must be able to tell "it ended" from "I gave up", because the two
    mean opposite things about the registry entry it is about to read.
    """
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    result = spawn.spawn_session(config, request_for())
    try:
        assert spawn.wait_for_exit_recorded(result.session_id, timeout=0.2) is False
        assert registry.read_session(result.session_id) is not None, (
            "the session is still running, so its entry must still be there"
        )
    finally:
        os.kill(result.pid, 9)


def test_a_crash_is_recorded_too_not_just_a_clean_exit(config, monkeypatch):
    """The event means "the ending was recorded", not "the entry went away".

    A crashed session deliberately KEEPS its entry as the crash signal, so an
    event that only fired on the clean path would leave every crash test back on
    polling — and those are the tests most likely to be waiting for something
    that never happens.
    """
    monkeypatch.setenv("FAKE_LMER_EXIT", "3")
    result = spawn.spawn_session(config, request_for())

    assert spawn.wait_for_exit_recorded(result.session_id)
    assert registry.read_session(result.session_id) is not None, (
        "the crash signal was reaped"
    )


def test_waiting_before_the_watcher_gets_there_still_works(config):
    """Whoever asks first creates the event.

    The waiter usually arrives before the watcher finishes, so an implementation
    where only the watcher creates it would hand the waiter a different object
    and block until the timeout — passing the negative test and hanging the
    positive one.
    """
    result = spawn.spawn_session(config, request_for())
    # No sleep: this races the watcher on purpose, which is the point.
    assert spawn.wait_for_exit_recorded(result.session_id, timeout=10)


def test_the_event_table_cannot_grow_without_bound(config):
    """A daemon spawns for its whole life; one Event per session is a leak."""
    assert spawn._EXIT_RECORDED_CAP > 0
    for index in range(spawn._EXIT_RECORDED_CAP + 25):
        spawn._exit_event(f"synthetic-{index}")

    assert len(spawn._EXIT_RECORDED) <= spawn._EXIT_RECORDED_CAP, (
        f"the table grew to {len(spawn._EXIT_RECORDED)} entries"
    )
    # The oldest go first: a caller waiting on an ending thousands of sessions
    # ago has already lost whatever race it cared about.
    assert "synthetic-0" not in spawn._EXIT_RECORDED
    assert f"synthetic-{spawn._EXIT_RECORDED_CAP + 24}" in spawn._EXIT_RECORDED


# --- service slots (issue #245) ----------------------------------------------
#
# The gate, not the slot layer: what a spawn does with a slot, which refusal it
# raises for which condition, and that the claim lands on the registry entry.
# How a slot's state is *derived* is tests/test_platform_slots.py.

# ``slot_host`` and its presets come from tests/conftest.py — one fake for
# every module, with the real resolve_container's keyword-only signature.


def slot_config(fake_lmer, entries=None):
    """A config declaring *entries*, written to the file the gate reads.

    Not a ``load`` override: since #256 the spawn gate re-reads ``slots`` from
    ``config.json`` at claim time, so a slot that exists only in a resolved
    config is a slot the daemon does not have.
    """
    cfg.update_stored({
        "slots": entries if entries is not None else [
            {"name": "webapp", "preset": "webapp_dev", "description": "Web app dev"},
        ],
    })
    return cfg.load({"lmer_bin": str(fake_lmer)})


def test_a_slot_spawn_emits_the_slots_preset(platform_root, fake_lmer, slot_host):
    """Occupying a slot *is* running in service mode — one act, not two that
    have to agree."""
    result = spawn.spawn_session(
        slot_config(fake_lmer), request_for(slot="webapp")
    )

    assert "--preset" in result.command
    assert result.command[result.command.index("--preset") + 1] == "webapp_dev"


def test_a_slot_spawn_records_the_slot_on_the_registry_entry(
    platform_root, fake_lmer, slot_host, monkeypatch
):
    """The entry is the only record that the slot is taken."""
    # The watcher reaps on a clean exit, so without this the stub exits before
    # the assertion under load and the entry is legitimately gone — green on an
    # idle machine, red in a gate run.
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    result = spawn.spawn_session(
        slot_config(fake_lmer), request_for(slot="webapp")
    )

    try:
        assert registry.read_session(result.session_id)["slot"] == "webapp"
    finally:
        os.kill(result.pid, 9)


def test_a_spawn_naming_no_slot_leaves_the_field_none(config, monkeypatch):
    """Nothing about an ordinary spawn changes."""
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    result = spawn.spawn_session(config, request_for())

    try:
        assert registry.read_session(result.session_id)["slot"] is None
    finally:
        os.kill(result.pid, 9)


def test_an_unknown_slot_is_refused_and_names_what_is_declared(
    platform_root, fake_lmer, slot_host
):
    """A typo'd slot must not produce a session that quietly holds nothing."""
    with pytest.raises(spawn.SpawnError, match="unknown service slot 'wbeapp'") as exc:
        spawn.spawn_session(slot_config(fake_lmer), request_for(slot="wbeapp"))

    assert "webapp" in str(exc.value)
    assert not isinstance(exc.value, spawn.SlotOccupied)


def test_an_unknown_slot_on_a_host_with_none_says_so(
    platform_root, fake_lmer, slot_host
):
    with pytest.raises(spawn.SpawnError, match="declares no service slots"):
        spawn.spawn_session(slot_config(fake_lmer, []), request_for(slot="webapp"))


@pytest.mark.parametrize("preset, fragment", [
    ("typo_dev", "not defined on this host"),
    ("no_service", "sets no service"),
])
def test_an_unusable_slot_is_refused_with_its_reason(
    platform_root, fake_lmer, slot_host, preset, fragment
):
    """400, not 409: no amount of waiting fixes a definition."""
    config = slot_config(fake_lmer, [{"name": "webapp", "preset": preset}])

    with pytest.raises(spawn.SpawnError, match="is not usable") as exc:
        spawn.spawn_session(config, request_for(slot="webapp"))

    assert fragment in str(exc.value)
    assert not isinstance(exc.value, spawn.SlotOccupied)


def test_an_occupied_slot_raises_slot_occupied_naming_the_holder(
    platform_root, fake_lmer, slot_host
):
    registry.register("s-holder", pid=os.getpid(), slot="webapp")

    with pytest.raises(spawn.SlotOccupied, match="s-holder"):
        spawn.spawn_session(slot_config(fake_lmer), request_for(slot="webapp"))


def test_slot_occupied_is_a_spawn_error(config):
    """So a caller that only knows the base class still refuses the spawn."""
    assert issubclass(spawn.SlotOccupied, spawn.SpawnError)


def test_a_dead_holder_does_not_hold_the_slot(
    platform_root, fake_lmer, slot_host, monkeypatch
):
    """The stranding case: a session that died without cleaning up."""
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    registry.register("s-dead", pid=2**22, slot="webapp")

    result = spawn.spawn_session(slot_config(fake_lmer), request_for(slot="webapp"))

    try:
        assert registry.read_session(result.session_id)["slot"] == "webapp"
    finally:
        # This file's convention at 23 other FAKE_LMER_SLEEP sites: the stub is
        # kept alive only to outlast the assertion, and leaving it running would
        # hand the rest of the suite a sleeping child, its PTY, a drain thread —
        # and here a live entry still holding slot 'webapp'.
        os.kill(result.pid, 9)


def test_a_slot_whose_service_is_down_is_refused(
    platform_root, fake_lmer, slot_host, monkeypatch
):
    from lmer_platform import slots as slots_mod

    monkeypatch.setattr(slots_mod, "list_running_containers", lambda runtime: [])
    slots_mod.clear_probe_cache()

    with pytest.raises(spawn.SpawnError, match="which is not running") as exc:
        spawn.spawn_session(slot_config(fake_lmer), request_for(slot="webapp"))

    assert "webapp-web" in str(exc.value)


def test_the_spawn_gate_probes_the_service_uncached(
    platform_root, fake_lmer, slot_host
):
    """An action taken on the answer cannot afford a stale one."""
    from lmer_platform import slots as slots_mod

    config = slot_config(fake_lmer)
    slots_mod.slot_rows(config)  # warms the memo the fleet view uses
    assert len(slot_host) == 1

    spawn.spawn_session(config, request_for(slot="webapp"))

    assert len(slot_host) == 2


def test_slot_and_preset_together_are_a_contradiction(
    platform_root, fake_lmer, slot_host
):
    """Naming both says two different things about which service this targets."""
    with pytest.raises(spawn.SpawnError, match="a slot supplies its own preset"):
        spawn.spawn_session(
            slot_config(fake_lmer), request_for(slot="webapp", preset="webapp_dev")
        )


@pytest.mark.parametrize("bad", ["", "   ", 7])
def test_an_unusable_slot_value_is_refused_before_anything_is_created(
    platform_root, fake_lmer, slot_host, bad
):
    with pytest.raises(spawn.SpawnError, match="slot must be non-empty text"):
        spawn.spawn_session(slot_config(fake_lmer), request_for(slot=bad))

    assert registry.list_sessions(live_only=False) == []


def test_the_slot_gate_and_the_cap_refuse_independently(
    platform_root, fake_lmer, slot_host
):
    """Spec §6.4: two gates, not one combined number.

    A free slot on a capped host still refuses, and an occupied slot on an idle
    host still refuses — each naming which gate closed.
    """
    cfg.update_stored({"slots": [{"name": "webapp", "preset": "webapp_dev"}]})
    capped = cfg.load({
        "lmer_bin": str(fake_lmer),
        "max_concurrent_sessions": 1,
    })
    # A live worker that holds no slot: the host is full, the slot is free.
    registry.register("s-worker", pid=os.getpid())

    with pytest.raises(spawn.CapacityError, match="1/1"):
        spawn.spawn_session(capped, request_for(slot="webapp"))

    # The mirror image: room on the host, but the slot is taken.
    roomy = cfg.load({
        "lmer_bin": str(fake_lmer),
        "max_concurrent_sessions": 10,
    })
    registry.register("s-holder", pid=os.getpid(), slot="webapp")

    with pytest.raises(spawn.SlotOccupied, match="s-holder"):
        spawn.spawn_session(roomy, request_for(slot="webapp"))


def test_a_refused_slot_spawn_leaves_nothing_behind(
    platform_root, fake_lmer, slot_host
):
    """The gate runs before the port is drawn and the directories are made."""
    registry.register("s-holder", pid=os.getpid(), slot="webapp")
    # Built before the snapshot: declaring the slot writes config.json, which is
    # not a trace of the refused spawn.
    config = slot_config(fake_lmer)
    before = sorted(p.name for p in platform_root.rglob("*") if p.is_file())

    with pytest.raises(spawn.SlotOccupied):
        spawn.spawn_session(config, request_for(slot="webapp"))

    assert sorted(p.name for p in platform_root.rglob("*") if p.is_file()) == before


def test_a_slot_spawn_records_the_service_it_resolved(
    platform_root, fake_lmer, slot_host, monkeypatch
):
    """So occupancy by service reads what this session took, not what the
    presets file says later (review iteration 2)."""
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    result = spawn.spawn_session(
        slot_config(fake_lmer), request_for(slot="webapp")
    )

    try:
        task = registry.read_session(result.session_id)["task"]
        assert task["slot_service"] == "webapp-web"
    finally:
        os.kill(result.pid, 9)


def test_an_ordinary_spawn_records_no_slot_service(config, monkeypatch):
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    result = spawn.spawn_session(config, request_for())

    try:
        assert registry.read_session(result.session_id)["task"]["slot_service"] is None
    finally:
        os.kill(result.pid, 9)


def test_a_spawn_is_refused_when_its_service_is_held_under_another_slot(
    platform_root, fake_lmer, slot_host, monkeypatch, tmp_path
):
    """The iteration-2 residual, at the gate: a 409, because it clears when the
    holding session ends."""
    presets = tmp_path / "hot.json"
    presets.write_text(json.dumps({
        "clean": {"checkout": "/srv/w", "service": "web"},
        "p_a": {"checkout": "/srv/w", "service": "web"},
    }), encoding="utf-8")
    monkeypatch.setenv("LMER_PRESETS_FILE", str(presets))
    config = slot_config(
        fake_lmer,
        [{"name": "a", "preset": "p_a"}, {"name": "b", "preset": "clean"}],
    )
    registry.register(
        "s-b", pid=os.getpid(), slot="b",
        task={"preset": "clean", "slot_service": "web"},
    )

    with pytest.raises(spawn.SlotOccupied, match="already in use by s-b"):
        spawn.spawn_session(config, request_for(slot="a"))


# --- service groups: what a group spawn records and refuses (issue #312) ------

GROUP_SLOTS = [{"name": "stack", "preset": "stack_dev"}]


def test_a_group_spawn_records_the_members_it_holds(
    platform_root, fake_lmer, slot_host, monkeypatch
):
    """The record every later occupancy answer is derived from: a group session
    can retarget to any member, so all of them go on the entry."""
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    result = spawn.spawn_session(
        slot_config(fake_lmer, GROUP_SLOTS), request_for(slot="stack")
    )

    try:
        task = registry.read_session(result.session_id)["task"]
        assert task["slot_service_group"] == "stack"
        # Both spellings of every member: a single-service slot's preset may
        # name the compose service or the exact container.
        assert task["slot_services"] == [
            "db", "web", "webapp-web",
            "stack-db-1", "stack-web-1", "stack-webapp-web-1",
        ]
        assert task["slot_service"] is None  # no starting member on this preset
    finally:
        os.kill(result.pid, 9)


def test_an_ordinary_slot_spawn_records_no_group(
    platform_root, fake_lmer, slot_host, monkeypatch
):
    """Nothing about a single-service slot changes."""
    monkeypatch.setenv("FAKE_LMER_SLEEP", "30")
    result = spawn.spawn_session(
        slot_config(fake_lmer), request_for(slot="webapp")
    )

    try:
        task = registry.read_session(result.session_id)["task"]
        assert task["slot_service"] == "webapp-web"
        assert task["slot_service_group"] is None
        assert task["slot_services"] is None
    finally:
        os.kill(result.pid, 9)


def test_a_second_session_on_a_held_group_is_refused(
    platform_root, fake_lmer, slot_host
):
    registry.register("s-holder", pid=os.getpid(), slot="stack")
    registry.update("s-holder", task={
        "preset": "stack_dev", "slot_service_group": "stack",
        "slot_services": ["stack-web"],
    })

    with pytest.raises(spawn.SlotOccupied, match="s-holder"):
        spawn.spawn_session(
            slot_config(fake_lmer, GROUP_SLOTS), request_for(slot="stack")
        )


def test_a_slot_on_a_member_is_refused_while_a_group_session_runs(
    platform_root, fake_lmer, slot_host
):
    """The point of the accounting: one agent per dev service, however the
    session that holds it got there. Only the member slot is declared, so the
    refusal comes from the live session rather than from the config."""
    registry.register("s-holder", pid=os.getpid(), slot="stack")
    registry.update("s-holder", task={
        "preset": "stack_dev", "slot_service_group": "stack",
        "slot_services": ["web", "db", "webapp-web"],
    })

    with pytest.raises(spawn.SlotOccupied, match="s-holder"):
        spawn.spawn_session(
            slot_config(fake_lmer, [{"name": "webapp", "preset": "webapp_dev"}]),
            request_for(slot="webapp"),
        )


def test_a_group_slot_is_refused_while_a_session_holds_one_of_its_members(
    platform_root, fake_lmer, slot_host
):
    """The mirror — the direction that used to be granted. A live session in
    webapp-web must stop a group spawn over the project containing it."""
    registry.register("s-single", pid=os.getpid(), slot="webapp")
    registry.update("s-single", task={
        "preset": "webapp_dev", "slot_service": "webapp-web",
    })

    with pytest.raises(spawn.SlotOccupied, match="s-single") as exc:
        spawn.spawn_session(
            slot_config(fake_lmer, GROUP_SLOTS), request_for(slot="stack")
        )

    assert "webapp-web" in str(exc.value)


def test_two_slots_overlapping_through_a_group_refuse_at_the_config_level(
    platform_root, fake_lmer, slot_host
):
    """Declared together they overlap permanently, so the later one is unusable
    rather than merely busy — the same verdict two slots on one service get."""
    entries = GROUP_SLOTS + [{"name": "webapp", "preset": "webapp_dev"}]

    with pytest.raises(spawn.SpawnError, match="already bound by slot 'stack'") as exc:
        spawn.spawn_session(
            slot_config(fake_lmer, entries), request_for(slot="webapp")
        )

    assert not isinstance(exc.value, spawn.SlotOccupied)


def test_a_group_that_vanished_between_probe_and_claim_is_refused(
    platform_root, fake_lmer, slot_host, monkeypatch
):
    """Recording an empty member list would read as a session holding nothing."""
    from lmer_cli.service import ServiceError
    from lmer_platform import slots as slots_mod

    monkeypatch.setattr(
        slots_mod, "group_members",
        lambda project, **kw: (_ for _ in ()).throw(ServiceError("gone")),
    )

    with pytest.raises(spawn.SpawnError, match="could not resolve the members"):
        spawn.spawn_session(
            slot_config(fake_lmer, GROUP_SLOTS), request_for(slot="stack")
        )


# ── The assistant's memory store (#325) ──────────────────────────────────────
# Four properties: the mount exists for the assistant, for nobody else, the
# entrypoint is told to link the declared path to it, and what one incarnation
# wrote is there for the next.


def env_of_spawn(monkeypatch, config, **kwargs):
    """Spawn once and return the environment the child was launched with."""
    captured = {}
    real_popen = spawn.subprocess.Popen

    def spy(command, **popen_kwargs):
        captured.update(popen_kwargs.get("env") or {})
        return real_popen(command, **popen_kwargs)

    monkeypatch.setattr(spawn.subprocess, "Popen", spy)
    spawn.spawn_session(config, request_for(), **kwargs)
    return captured


@pytest.mark.parametrize("override, expected", [(None, "75"), ("90", "90"), ("invalid", "75")])
def test_terminal_confirmation_window_reaches_the_spawned_process(config, monkeypatch, override, expected):
    cfg.update_stored({"terminal_confirm_seconds": 75})
    if override is not None:
        monkeypatch.setenv("LMER_PLATFORM_TERMINAL_CONFIRM_SECONDS", override)
    captured = env_of_spawn(monkeypatch, config)
    assert captured["LMER_PLATFORM_TERMINAL_CONFIRM_SECONDS"] == expected


def test_the_assistant_gets_a_memory_mount(config):
    """Mounted where the entrypoint links the harness's declared path from, and
    ``rw`` because the harness writes its memory files there."""
    result = spawn.spawn_session(
        config, request_for(), kind=registry.ASSISTANT_KIND
    )
    spec = mount_spec_for(result.command, memory.CONTAINER_STAGED_DIR)
    host_dir, _, mode = spec.rsplit(":", 2)
    assert Path(host_dir) == memory.memory_dir()
    assert mode == "rw"


def test_a_worker_gets_no_memory_mount(config):
    """The store is the assistant's operational state, and a worker's memory has
    a route of its own — one it curates through the work repo, per project."""
    result = spawn.spawn_session(config, request_for())
    specs = mount_specs_in(result.command)
    assert not [
        spec for spec in specs
        if spec.split(":")[1:2] == [memory.CONTAINER_STAGED_DIR]
    ]
    assert len(specs) == len(PLATFORM_MOUNT_DESTINATIONS), specs


def test_the_assistant_is_told_to_link_its_declared_memory_path(
    config, _no_user_harnesses, monkeypatch
):
    """Without the pair the store is mounted at a path no harness reads, which
    is the same empty memory directory this feature exists to fix."""
    captured = env_of_spawn(monkeypatch, config, kind=registry.ASSISTANT_KIND)
    pairs = captured[MOUNT_LINKS_ENV].split(",")
    assert (
        f"{HARNESSES['claude'].memory_dir}:{memory.CONTAINER_STAGED_DIR}" in pairs
    )


def test_a_worker_is_told_to_link_no_memory_path(
    config, _no_user_harnesses, monkeypatch
):
    """The paired half: a link with nothing mounted behind it would have the
    entrypoint replace a worker's memory directory with a dangling symlink."""
    captured = env_of_spawn(monkeypatch, config)
    assert memory.CONTAINER_STAGED_DIR not in captured[MOUNT_LINKS_ENV]


def test_what_one_incarnation_saved_is_mounted_for_the_next(config):
    """Issue #325 in one assertion: the store is per host, not per session."""
    first = spawn.spawn_session(
        config, request_for(), kind=registry.ASSISTANT_KIND
    )
    first_dir = Path(
        mount_spec_for(first.command, memory.CONTAINER_STAGED_DIR).rsplit(":", 2)[0]
    )
    (first_dir / "MEMORY.md").write_text("- [/work goes stale]\n", encoding="utf-8")

    # Both incarnations are the same run (the assistant's target never changes),
    # so the second spawn has to wait for the first entry to be reaped or
    # ``_refuse_if_run_is_live`` refuses it — which is the one-run-one-session
    # rule working, not this feature failing.
    assert wait_for(lambda: registry.read_session(first.session_id) is None)
    second = spawn.spawn_session(
        config, request_for(), kind=registry.ASSISTANT_KIND
    )
    second_dir = Path(
        mount_spec_for(second.command, memory.CONTAINER_STAGED_DIR).rsplit(":", 2)[0]
    )
    assert second_dir == first_dir
    assert (second_dir / "MEMORY.md").is_file()


def test_the_assistant_cannot_mirror_its_memory_into_the_work_repo(
    config, monkeypatch
):
    """Platform-local is a constraint, not a default: the shared-repo route is
    closed in the child's environment rather than left to refuse for a reason
    (no repo identity) that has nothing to do with this decision."""
    monkeypatch.setenv(memory.PERSIST_ENV_VAR, "1")
    captured = env_of_spawn(monkeypatch, config, kind=registry.ASSISTANT_KIND)
    assert captured[memory.PERSIST_ENV_VAR] == "", (
        "blank, not deleted — the child re-seeds a missing key from .env files"
    )


def test_a_worker_keeps_the_work_repo_memory_route(config, monkeypatch):
    """The narrowness of the rule above, asserted: closing the route for every
    session would silently turn the operator's per-project memory off."""
    monkeypatch.setenv(memory.PERSIST_ENV_VAR, "1")
    captured = env_of_spawn(monkeypatch, config)
    assert captured[memory.PERSIST_ENV_VAR] == "1"


def test_an_oversized_memory_store_is_reported_when_the_assistant_starts(
    config, caplog
):
    """Warned about at the moment it is about to be read, and still complete
    afterwards: curation is the assistant's, so nothing here removes a file."""
    store_dir = memory.prepare_memory_dir()
    (store_dir / "huge.md").write_text(
        "x" * (memory.WARN_BYTES + 1), encoding="utf-8"
    )
    with caplog.at_level(logging.WARNING, logger="lmer_platform.memory"):
        spawn.spawn_session(config, request_for(), kind=registry.ASSISTANT_KIND)
    assert any(
        "platform_assistant_memory_large" in record.getMessage()
        for record in caplog.records
    )
    assert (store_dir / "huge.md").is_file()


def test_a_drop_in_cannot_claim_the_memory_store_path(
    config, _no_user_harnesses, caplog
):
    """The linker skips a declared path that is already a mountpoint, so a drop-in
    claiming it puts the assistant's memory back inside the container — and lands
    its own transcripts in the memory store — with nothing said either side."""
    write_user_harness(_no_user_harnesses, "acme", HARNESSES["claude"].memory_dir)
    with caplog.at_level(logging.WARNING, logger="lmer_platform.spawn"):
        result = spawn.spawn_session(
            config, request_for(), kind=registry.ASSISTANT_KIND
        )
    specs = mount_specs_in(result.command)
    assert not [spec for spec in specs if "acme" in spec]
    assert any(
        "platform_transcript_session_dir_taken" in record.getMessage()
        for record in caplog.records
    )


#: Every aim that leaves the memory link unmade. Six of these got through the
#: first version of the rule, which compared raw strings and skipped
#: --mount-file (review of !263).
MEMORY_LINK_HIJACKS = [
    ("--mount-dir", HARNESSES["claude"].memory_dir),
    ("--mount-dir", HARNESSES["claude"].memory_dir + "/"),
    ("--mount-dir", "/home/developer/.claude/projects/-workspace/./memory"),
    ("--mount-dir", "/home/developer/.claude/projects/-workspace"),
    ("--mount-dir", HARNESSES["claude"].memory_dir + "/sub"),
    ("--mount-file", HARNESSES["claude"].memory_dir),
    ("--mount-file", HARNESSES["claude"].memory_dir + "/MEMORY.md"),
]


@pytest.mark.parametrize(
    "flag,destination", MEMORY_LINK_HIJACKS,
    ids=[f"{flag}:{dest}" for flag, dest in MEMORY_LINK_HIJACKS],
)
def test_a_mount_that_would_defeat_the_memory_link_is_refused(
    config, flag, destination
):
    """Containment, not a string comparison."""
    with pytest.raises(spawn.SpawnError, match="may not target"):
        spawn.spawn_session(
            config,
            request_for(extra_args=(flag, f"/tmp/mine:{destination}:rw")),
        )


@pytest.mark.parametrize("flag,destination", [
    # Above session_dir the platform mounts nothing of its own, so the rule stops.
    ("--mount-dir", "/home/developer/.claude"),
    ("--mount-dir", "/data/corpus"),
    ("--mount-file", "/home/developer/.config/thing.json"),
])
def test_the_memory_refusal_stops_where_its_reason_stops(
    config, flag, destination
):
    """A rule refusing everything nearby would take the flag's purpose with it."""
    result = spawn.spawn_session(
        config, request_for(extra_args=(flag, f"/tmp:{destination}:ro"))
    )
    assert result.session_id


def test_a_store_that_could_not_be_prepared_leaves_the_route_closed(
    config, _no_user_harnesses, monkeypatch
):
    """Fail-soft: no store, but the shared-repo route stays closed and nothing is
    linked (a pair naming an unmounted staged path would leave the harness's
    memory directory a dangling symlink)."""
    monkeypatch.setenv(memory.PERSIST_ENV_VAR, "1")
    monkeypatch.setattr(memory, "prepare_memory_dir", lambda: None)
    captured = {}
    real_popen = spawn.subprocess.Popen

    def spy(command, **kwargs):
        captured.update(kwargs.get("env") or {})
        return real_popen(command, **kwargs)

    monkeypatch.setattr(spawn.subprocess, "Popen", spy)
    result = spawn.spawn_session(
        config, request_for(), kind=registry.ASSISTANT_KIND
    )
    assert captured[memory.PERSIST_ENV_VAR] == ""
    assert memory.CONTAINER_STAGED_DIR not in captured[MOUNT_LINKS_ENV]
    assert not [
        spec for spec in mount_specs_in(result.command)
        if spec.split(":")[1:2] == [memory.CONTAINER_STAGED_DIR]
    ]


# ── The side channels as one answer (#383 item 1) ────────────────────────────
# The extraction's proof is the tests above passing unchanged; these add the seam
# itself, so the next channel can be tested without driving a whole spawn.


def test_the_channels_of_a_worker_are_mounts_links_and_the_env_that_names_them(
    config, _no_user_harnesses, platform_root
):
    channels = spawn._prepare_session_channels("s-worker", registry.WORKER_KIND)

    assert channels.host_flags, "a worker gets its ask channel and log directory"
    assert channels.env[ask.ASK_DIR_ENV] == ask.CONTAINER_ASK_DIR
    assert channels.env[uploads.UPLOADS_DIR_ENV] == uploads.CONTAINER_UPLOADS_DIR
    assert memory.PERSIST_ENV_VAR not in channels.env, (
        "a worker's memory route is the work repo, and this closes it"
    )
    assert memory.CONTAINER_STAGED_DIR not in [
        staged for _, staged in channels.link_pairs
    ]


def test_an_assistant_also_gets_the_host_memory_store(
    config, _no_user_harnesses, platform_root
):
    channels = spawn._prepare_session_channels("s-assistant", registry.ASSISTANT_KIND)

    assert channels.env[memory.PERSIST_ENV_VAR] == "", (
        "platform-local only: the shared-work-repo route is closed on the kind"
    )
    assert memory.CONTAINER_STAGED_DIR in [
        staged for _, staged in channels.link_pairs
    ]
    assert "--mount-dir" in channels.host_flags


def test_a_channel_that_could_not_be_prepared_is_announced_as_blank(
    config, _no_user_harnesses, platform_root, monkeypatch
):
    """The child seeds its own environment from .env files first-wins, so a
    deleted key is one a file may hand back — and then an agent claims a channel
    it never got."""
    monkeypatch.setattr(spawn, "_prepare_ask_dir", lambda session_id: None)
    monkeypatch.setattr(spawn, "_prepare_upload_dir", lambda session_id, kind: None)

    channels = spawn._prepare_session_channels("s-worker", registry.WORKER_KIND)

    assert channels.env[ask.ASK_DIR_ENV] == ""
    assert channels.env[uploads.UPLOADS_DIR_ENV] == ""
    assert channels.upload_dir is None


def test_the_link_pairs_never_name_a_destination_nothing_bound(
    config, _no_user_harnesses, platform_root, monkeypatch
):
    """A pair for an unmounted staged path leaves a dangling symlink where the
    harness looks for its own state."""
    monkeypatch.setattr(spawn, "_prepare_transcript_dir", lambda session_id: None)

    # The assistant kind, so a pair survives the transcript mounts going away; a
    # worker would leave the assertion below holding vacuously.
    channels = spawn._prepare_session_channels("s-a", registry.ASSISTANT_KIND)
    assert channels.link_pairs

    mounted = {
        spec.split(":")[1]
        for flag, spec in zip(channels.host_flags, channels.host_flags[1:])
        if flag == "--mount-dir"
    }
    assert all(staged in mounted for _, staged in channels.link_pairs)


@pytest.mark.parametrize("kind", ["worker", "assistant"])
def test_spawn_passes_all_threads_and_host_assigned_kind(config, monkeypatch, kind):
    from lmer_cli.targets import partition_targets

    links = ["https://team.slack.com/archives/C1/p1700000000000001", "https://matrix.to/#/!room:example.org/$root"]
    captured = {}
    original = spawn.subprocess.Popen
    def capture(*args, **kwargs):
        captured.update(kwargs["env"])
        return original(*args, **kwargs)
    monkeypatch.setattr(spawn.subprocess, "Popen", capture)
    monkeypatch.setenv("LMER_SESSION_KIND", "incorrect-inherited-kind")
    request = spawn.SpawnRequest("orchestrate", "fleet", targets=links, no_repo=True)
    result = spawn.spawn_session(config, request, kind=kind)
    parsed, _ = parse_args(result.command[1:])
    assert parsed.target == ["fleet", *links]
    repo, handlers = partition_targets(parsed.target)
    assert repo == ["fleet"]
    assert [h.targets for h in handlers] == [[links[0]], [links[1]]]
    assert captured["LMER_SESSION_KIND"] == kind


@pytest.mark.parametrize("targets", ["url", {}, False, [None], ["--exec"], ["https://example.org/repo"], ["https://team.slack.com/archives/C1/p1700000000000001\n"]])
def test_spawn_refuses_invalid_extra_thread_targets(config, targets):
    with pytest.raises(spawn.SpawnError, match="targets"):
        spawn.spawn_session(config, spawn.SpawnRequest("chat", "fleet", targets=targets, no_repo=True))
    assert registry.list_sessions(live_only=False) == []


class TestAssistantResourceFlags:
    """The supervising assistant's own allocation (issue #453), keyed on the
    registry kind rather than on the taskdef it happens to run."""

    def test_the_assistant_launch_carries_both_flags(self, config, monkeypatch):
        monkeypatch.setenv("LMER_PLATFORM_ASSISTANT_MEMORY", "2g")
        monkeypatch.setenv("LMER_PLATFORM_ASSISTANT_CPUS", "2")
        result = spawn.spawn_session(config, request_for(), kind=registry.ASSISTANT_KIND)
        assert result.command[result.command.index("--memory") + 1] == "2g"
        assert result.command[result.command.index("--cpus") + 1] == "2"

    def test_a_worker_on_the_orchestrate_taskdef_gets_neither(self, config, monkeypatch):
        """The taskdef is not the identity: only one session at a time IS the
        supervising assistant, and a worker running the same taskdef must not
        inherit its allocation."""
        monkeypatch.setenv("LMER_PLATFORM_ASSISTANT_MEMORY", "2g")
        monkeypatch.setenv("LMER_PLATFORM_ASSISTANT_CPUS", "2")
        result = spawn.spawn_session(config, request_for(taskdef="orchestrate"))
        assert "--memory" not in result.command
        assert "--cpus" not in result.command

    def test_a_worker_default_does_not_leak_into_the_assistant(self, config, monkeypatch):
        """Raising the global worker allocation still emits the assistant's own
        values. That the flag then beats the environment the child inherits is
        the CLI's half, covered in tests/test_lmer_cli_runtime.py; what is
        asserted here is that the daemon emits the assistant's numbers rather
        than the worker ones."""
        monkeypatch.setenv("LMER_MEMORY", "8g")
        monkeypatch.setenv("LMER_CPUS", "8")
        monkeypatch.setenv("LMER_PLATFORM_ASSISTANT_MEMORY", "2g")
        monkeypatch.setenv("LMER_PLATFORM_ASSISTANT_CPUS", "2")
        result = spawn.spawn_session(config, request_for(), kind=registry.ASSISTANT_KIND)
        assert result.command[result.command.index("--memory") + 1] == "2g"
        assert result.command[result.command.index("--cpus") + 1] == "2"

    def test_an_unset_setting_contributes_no_flag(self, config, monkeypatch):
        """Nothing configured leaves the launch on the worker ladder rather
        than on a guess."""
        monkeypatch.delenv("LMER_PLATFORM_ASSISTANT_MEMORY", raising=False)
        monkeypatch.delenv("LMER_PLATFORM_ASSISTANT_CPUS", raising=False)
        result = spawn.spawn_session(config, request_for(), kind=registry.ASSISTANT_KIND)
        assert "--memory" not in result.command
        assert "--cpus" not in result.command

    def test_an_invalid_setting_costs_the_flag_not_the_assistant(self, config, monkeypatch):
        """A typo in an export must never make the assistant unstartable: the
        standing layer warns and resolves as unset."""
        monkeypatch.setenv("LMER_PLATFORM_ASSISTANT_MEMORY", "heaps")
        monkeypatch.setenv("LMER_PLATFORM_ASSISTANT_CPUS", "2")
        result = spawn.spawn_session(config, request_for(), kind=registry.ASSISTANT_KIND)
        assert "--memory" not in result.command
        assert result.command[result.command.index("--cpus") + 1] == "2"

    def test_one_knob_alone_is_enough(self, config, monkeypatch):
        monkeypatch.setenv("LMER_PLATFORM_ASSISTANT_MEMORY", "2g")
        monkeypatch.delenv("LMER_PLATFORM_ASSISTANT_CPUS", raising=False)
        result = spawn.spawn_session(config, request_for(), kind=registry.ASSISTANT_KIND)
        assert result.command[result.command.index("--memory") + 1] == "2g"
        assert "--cpus" not in result.command

    @pytest.mark.parametrize("flag", ["--memory", "--cpus"])
    def test_a_request_may_not_smuggle_a_second_spelling(self, config, flag):
        """extra_args arrives verbatim from POST /api/sessions and argparse is
        last-wins, so an unreserved spelling would let a worker hand itself a
        bound nobody configured."""
        with pytest.raises(spawn.SpawnError):
            spawn.spawn_session(config, request_for(extra_args=(flag, "64g")))


# --- SpawnRequest classification (A2.spawn-classifier, spec §6.5) ------------
#
# The target's class decides what the launch is: a repository moves into
# repo_url, a document stays a positional and clones from repo_url, a path is
# refused (the platform has no filesystem), an ``other`` URL is context only,
# and a thread permalink is the handler's.

PERMALINK_TARGET = "https://example.slack.com/archives/C0123ABCD/p1234567890123456"


def test_a_bare_repository_url_moves_into_repo_url(config):
    request = request_for(repo_url=None, target="https://gitlab.example.com/agents/global.git")
    validated = request.validate()

    assert validated.target is None
    assert validated.repo_url == "https://gitlab.example.com/agents/global.git"


def test_a_local_path_target_is_refused(config):
    for path in (".", "./widgets", "/abs/widgets", "../widgets"):
        with pytest.raises(spawn.SpawnError, match="filesystem path"):
            spawn.spawn_session(config, request_for(repo_url=None, target=path))


def test_a_thread_permalink_stays_the_target_untouched(config):
    request = request_for(repo_url=None, target=PERMALINK_TARGET)
    validated = request.validate()

    assert validated.target == PERMALINK_TARGET
    assert validated.repo_url is None


def test_a_document_target_keeps_its_place_and_clones_from_its_repository(config):
    target = "https://gitlab.example.com/agents/global/-/blob/main/README.md"
    validated = request_for(repo_url=None, target=target).validate()

    assert validated.target == target
    assert validated.repo_url == "https://gitlab.example.com/agents/global"
    command = spawn._build_command(config, validated)
    assert target in command, "the document target is the positional"
    assert "--repo=https://gitlab.example.com/agents/global" in command, (
        "the clone comes from the repository, never from the document URL"
    )


def test_an_empty_target_spawn_clones_from_repo(config):
    validated = request_for(
        target=None, repo_url="https://gitlab.example.com/agents/global.git"
    ).validate()

    command = spawn._build_command(config, validated)
    assert "--repo=https://gitlab.example.com/agents/global.git" in command
    assert command[1:3] == [validated.taskdef, "--fastapi"], (
        "no empty positional for argparse to choke on"
    )


@pytest.mark.parametrize("target", [
    "feature/x",
    "https://gitlab.example.com/agents/global/-/issues/7",
])
def test_a_work_item_beside_a_repo_url_keeps_its_argv(config, target, tmp_path, monkeypatch):
    """§9.4: a shape that launched before §6.5 gains no ``--repo``.

    A bare word that names no path in the daemon's working directory is also
    #545's label, so it carries ``--repo-url`` (:func:`spawn._passes_repo_url`);
    a URL target never does.
    """
    monkeypatch.chdir(tmp_path)
    validated = request_for(
        target=target, repo_url="https://gitlab.example.com/agents/global.git"
    ).validate()

    command = spawn._build_command(config, validated)
    assert not any(arg.startswith(f"{spawn.REPO_FLAG}=") for arg in command)
    repo_url_args = [arg for arg in command if arg.startswith(f"{spawn.REPO_URL_FLAG}=")]
    if target.startswith("https://"):
        assert repo_url_args == []
    else:
        assert repo_url_args == [
            f"{spawn.REPO_URL_FLAG}=https://gitlab.example.com/agents/global.git"
        ]


def test_an_other_target_without_a_repo_url_is_refused(config):
    with pytest.raises(spawn.SpawnError, match="not a repository"):
        request_for(
            repo_url=None, target="https://docs.example.com/guide/getting-started"
        ).validate()


def test_an_other_target_takes_the_daemon_s_repo_url_as_its_repository(config, monkeypatch):
    """``LMER_REPO_URL`` is the repository of record for every spawn that names
    none (:func:`spawn._repo_urls`), so it satisfies an ``other`` target too —
    and it is emitted as ``--repo``, since the target cannot carry the clone."""
    monkeypatch.setenv("LMER_REPO_URL", "https://oauth2:tok@gitlab.example.com/agents/global.git")
    target = "https://gitlab.example.com/agents/global/-/pipelines/1"
    validated = request_for(repo_url=None, target=target).validate()

    assert validated.target == target
    assert validated.repo_url == "https://gitlab.example.com/agents/global.git"
    command = spawn._build_command(config, validated)
    assert "--repo=https://gitlab.example.com/agents/global.git" in command


def test_an_other_target_is_refused_with_neither_repo_url_nor_a_daemon_default(
    config, monkeypatch
):
    monkeypatch.delenv("LMER_REPO_URL", raising=False)
    with pytest.raises(spawn.SpawnError, match="not a repository"):
        request_for(
            repo_url=None, target="https://gitlab.example.com/agents/global/-/pipelines/1"
        ).validate()


@pytest.mark.parametrize("target", [None, "", "  "])
def test_an_empty_target_with_only_the_daemon_default_is_refused(config, monkeypatch, target):
    """§6.5: a request with neither a target nor a repo_url is refused — the
    daemon's default stands in for a repository a target needs, not for the
    request naming anything at all."""
    monkeypatch.setenv("LMER_REPO_URL", "https://gitlab.example.com/agents/global.git")
    with pytest.raises(spawn.SpawnError, match="target or a repo_url"):
        spawn.SpawnRequest(taskdef="chat", target=target).validate()


def test_an_other_target_with_a_repo_url_is_context(config):
    target = "https://docs.example.com/guide/getting-started"
    validated = request_for(
        repo_url="https://gitlab.example.com/agents/global.git", target=target
    ).validate()

    assert validated.target == target
    assert validated.repo_url == "https://gitlab.example.com/agents/global.git"
    command = spawn._build_command(config, validated)
    assert "--repo=https://gitlab.example.com/agents/global.git" in command


def test_a_32_hex_taskdef_is_refused(config):
    with pytest.raises(spawn.SpawnError, match="32 lowercase hex"):
        request_for(taskdef="a" * 32).validate()


def test_a_request_with_neither_target_nor_repo_url_is_refused(config):
    with pytest.raises(spawn.SpawnError, match="target or a repo_url"):
        spawn.SpawnRequest(taskdef="chat").validate()


def test_two_repositories_named_is_refused(config):
    with pytest.raises(spawn.SpawnError, match="two repositories named"):
        request_for(
            target="https://gitlab.example.com/agents/global",
            repo_url="https://gitlab.example.com/agents/other.git",
        ).validate()


@pytest.mark.parametrize("target,repo_url", [
    ("https://gitlab.example.com/agents/global", "https://gitlab.example.com/agents/global.git"),
    ("https://gitlab.example.com/agents/global.git", "https://gitlab.example.com/agents/global"),
    ("https://gitlab.example.com/agents/global/", "https://GitLab.Example.com/agents/global.git"),
    ("https://oauth2:tok@gitlab.example.com/agents/global.git",
     "https://gitlab.example.com/agents/global"),
])
def test_a_repository_target_naming_the_repo_url_s_repository_is_accepted(
    config, target, repo_url
):
    """The run dialog prefills ``repo_url``, so an operator who types the same
    repository as the target names it twice: one repository, not two. The
    explicit ``repo_url`` is the one kept."""
    validated = request_for(target=target, repo_url=repo_url).validate()

    assert validated.target is None
    assert validated.repo_url == repo_url
    command = spawn._build_command(config, validated)
    assert f"--repo={repo_url}" in command
    assert target not in command


@pytest.mark.parametrize("target,repo_url", [
    ("https://oauth2:target-token@gitlab.example.com/agents/global.git",
     "https://oauth2:repo-token@gitlab.example.com/agents/other.git"),
    ("https://user:target-token@docs.example.com/guide/getting-started", None),
])
def test_a_target_refusal_never_repeats_a_credential(config, target, repo_url):
    """Both URLs are quoted in the refusal, and a clone URL may carry a token:
    the message reaches an API reply and the event log."""
    with pytest.raises(spawn.SpawnError) as caught:
        request_for(target=target, repo_url=repo_url).validate()

    assert "target-token" not in str(caught.value)
    assert "repo-token" not in str(caught.value)


@pytest.mark.parametrize("target", [".", "https://h/g/p", "https://h/g/p/-/blob/main/x.md"])
def test_derive_run_identity_slug_agrees_with_both_containers(config, target):
    from lmer_cli.container.clone_and_exec import _derive_run_slug

    request = request_for(taskdef="chat", target=target)
    _host, _project, slug = spawn.derive_run_identity(request, None)
    assert slug == run_state.derive_slug("chat", target) == _derive_run_slug("chat", target)



class _HeldCheck:
    """A connectors component answering the held-thread check from a script.

    Each entry is ``(retry_after, transient)`` for a refusal; the script's last
    entry repeats. Notes whether the launch lock was held at each check."""

    def __init__(self, *script):
        self.script, self.lock_held = script, []

    def refuse_held_targets(self, targets, *, besides=None):
        self.lock_held.append(spawn._LAUNCH_LOCK.locked())
        retry_after, transient = self.script[min(len(self.lock_held), len(self.script)) - 1]
        raise connectors.ThreadError(
            "cannot check who holds it" if transient else "connected to another run",
            status=502 if transient else 409, transient=transient, retry_after=retry_after,
        )


class _Clock:
    """``time`` for spawn, with a clock its sleeps advance; notes the lock at each sleep."""

    def __init__(self):
        self.now, self.slept, self.lock_held = 100.0, [], []
        for name in dir(time):
            if not name.startswith("_") and name not in {"sleep", "monotonic"}:
                setattr(self, name, getattr(time, name))
        self.monotonic = lambda: self.now

    def sleep(self, seconds):
        self.lock_held.append(spawn._LAUNCH_LOCK.locked())
        self.slept.append(seconds)
        self.now += seconds


@pytest.mark.parametrize("script, slept, checks, refusal", [
    # Slack asks for a wait, then answers: the answer decides.
    ([(5, True), (None, False)], [5], 2, "connected to another run$"),
    # A timeout or a 5xx is not a rate limit: refused at once.
    ([(None, True)], [], 1, "cannot check who holds it$"),
    # A wait that does not end inside the budget refuses at once, as Slack said it.
    ([(40, True)], [], 1, "cannot check who holds it$"),
    ([(30, True), (None, False)], [], 1, "cannot check who holds it$"),
    # The budget is the spawn's, not each attempt's.
    ([(10, True), (10, True), (15, True)], [10, 10], 3,
     r"cannot check who holds it; gave up after 3 attempts in 20s of 30s$"),
    # And the attempts are bounded, since each one spends the rate limit too.
    ([(1, True)], [1, 1, 1], spawn.THREAD_CHECK_ATTEMPTS,
     r"cannot check who holds it; gave up after 4 attempts in 3s of 30s$"),
    # Retry-After 0 still leaves a gap between attempts.
    ([(0, True)], [1.0, 1.0, 1.0], spawn.THREAD_CHECK_ATTEMPTS,
     r"cannot check who holds it; gave up after 4 attempts in 3s of 30s$"),
    # A definite answer is never retried.
    ([(None, False)], [], 1, "connected to another run$"),
])
def test_a_rate_limited_thread_check_is_waited_out_with_the_launch_lock_released(
    config, monkeypatch, script, slept, checks, refusal,
):
    check, clock = _HeldCheck(*script), _Clock()
    monkeypatch.setattr(connectors, "get_connectors", lambda: check)
    monkeypatch.setattr(spawn, "time", clock)

    with pytest.raises(spawn.ThreadHeld, match=refusal):
        spawn.spawn_session(config, spawn.SpawnRequest("chat", "fleet", targets=[SLACK_TARGET], no_repo=True))

    assert clock.slept == slept and len(check.lock_held) == checks
    assert all(check.lock_held) and not any(clock.lock_held)


def test_a_thread_named_as_the_target_beside_a_repo_is_checked(config, monkeypatch):
    """validate() makes such a target a thread target; the check sees it."""
    check = _HeldCheck((None, False))
    monkeypatch.setattr(connectors, "get_connectors", lambda: check)

    with pytest.raises(spawn.ThreadHeld, match="connected to another run"):
        spawn.spawn_session(config, spawn.SpawnRequest(
            "develop", SLACK_TARGET, repo_url="https://github.com/example/repo",
        ))
    assert check.lock_held == [True]


def test_a_spawn_inside_a_callers_project_operation_does_not_wait(config, monkeypatch):
    """Leaving spawn's own ``with`` would not release a caller's operation lock."""
    check, clock = _HeldCheck((5, True), (None, False)), _Clock()
    monkeypatch.setattr(connectors, "get_connectors", lambda: check)
    monkeypatch.setattr(spawn, "time", clock)

    with projects.operation(force=True):
        with pytest.raises(spawn.ThreadHeld, match="cannot check who holds it$") as caught:
            spawn.spawn_session(config, spawn.SpawnRequest("chat", "fleet", targets=[SLACK_TARGET], no_repo=True))

    assert (clock.slept, len(check.lock_held)) == ([], 1)
    assert caught.value.transient and caught.value.retry_after == 5
