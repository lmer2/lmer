"""``lmer platform --container`` and a local work repo (#726).

Uses ``build_container_command`` via the harness of ``tests/test_platform_container_run.py``.
"""

from __future__ import annotations

import pytest

from tests.test_platform_container_run import _Host, runtime_socket  # noqa: F401  (fixture)


@pytest.fixture
def host(tmp_path, runtime_socket):  # noqa: F811
    return _Host(tmp_path, runtime_socket)


@pytest.mark.parametrize("spelling", ["path", "file-url", "localhost-url"])
def test_a_local_work_repo_outside_the_state_dir_is_mounted_path_identically(host, tmp_path, spelling):
    repo = tmp_path / "srv" / "work.git"
    repo.mkdir(parents=True)
    value = {
        "path": str(repo),
        "file-url": f"file://{repo}",
        "localhost-url": f"file://localhost{repo}",
    }[spelling]

    run = host.build(env={"LMER_WORK_REPO": value})

    assert f"{repo}:{repo}:rw" in run.volumes, run.argv


def test_a_tilde_work_repo_outside_the_state_dir_is_expanded_and_mounted(host):
    repo = host.home / "repos" / "work.git"
    repo.mkdir(parents=True)

    run = host.build(env={"LMER_WORK_REPO": "~/repos/work.git"})

    assert f"{repo}:{repo}:rw" in run.volumes, run.argv


def test_the_default_local_work_repo_rides_the_state_mount(host):
    repo = host.state_dir / "work.git"
    repo.mkdir()

    run = host.build(env={"LMER_WORK_REPO": str(repo)})

    assert not [v for v in run.volumes if v.startswith(f"{repo}:")], run.volumes
    assert "work.git" not in run.notes


def test_a_missing_local_work_repo_is_named_with_the_init_command(host, tmp_path):
    repo = tmp_path / "absent.git"

    run = host.build(env={"LMER_WORK_REPO": str(repo)})

    assert not [v for v in run.volumes if v.startswith(f"{repo}:")]
    assert f"lmer work-repo init {repo}" in run.notes


def test_a_hosted_work_repo_adds_no_mount(host):
    before = host.build().volumes
    run = host.build(env={"LMER_WORK_REPO": "https://gitlab.example.com/me/work.git"})
    assert run.volumes == before


@pytest.mark.parametrize("prefix", ["", "file://"])
def test_a_config_json_local_work_repo_outside_the_mounts_is_noted(host, tmp_path, prefix):
    repo = tmp_path / "srv" / "work.git"
    host.write_config(f'{{"work_repo_url": "{prefix}{repo}"}}\n')

    run = host.build()

    assert f"work_repo_url={repo}" in run.notes, run.notes
    assert "cannot serve, mirror or write this local work repo" in run.notes


def test_a_config_json_hosted_work_repo_is_not_noted(host):
    host.write_config('{"work_repo_url": "https://gitlab.example.com/me/work.git"}\n')
    run = host.build()
    assert "config.json sets" not in run.notes


@pytest.mark.parametrize("prefix", ["file://", "FILE://localhost"])
def test_a_percent_encoded_local_work_repo_is_decoded_as_lmer_decodes_it(host, tmp_path, prefix):
    repo = tmp_path / "my repo" / "work.git"
    repo.mkdir(parents=True)
    encoded = str(repo).replace(" ", "%20")

    run = host.build(env={"LMER_WORK_REPO": f"{prefix}{encoded}"})

    assert f"{repo}:{repo}:rw" in run.volumes, run.argv
    assert "work-repo init" not in run.notes


def test_a_percent_encoded_config_json_work_repo_is_noted_by_its_decoded_path(host, tmp_path):
    repo = tmp_path / "my repo" / "work.git"
    encoded = str(repo).replace(" ", "%20")
    host.write_config(f'{{"work_repo_url": "file://{encoded}"}}\n')

    run = host.build()

    assert f"work_repo_url={repo}" in run.notes, run.notes
