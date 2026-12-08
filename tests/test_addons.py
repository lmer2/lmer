"""Tests for lmer_cli.addons (runtime OCI overlay registry, resolution, auto-pull)."""

from __future__ import annotations

import re
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from lmer_cli.addons import (
    ADDONS,
    ADDONS_MOUNT_ROOT,
    DAILY_PULL_MAX_AGE_SECONDS,
    DEFAULT_ADDON_REGISTRY,
    PULL_FAILURE_BACKOFF_SECONDS,
    UnknownAddonError,
    addon_input_hash,
    addon_is_stale,
    addon_pull_failure_marker_path,
    addon_pull_in_backoff,
    build_addon_local,
    build_addon_mounts,
    build_addons,
    ensure_addons,
    has_local_addon_target,
    local_addon_image,
    parse_addon_list,
    pull_addon,
    record_addon_local_build,
    record_addon_pull,
    record_addon_pull_failure,
    registry_addon_image,
    resolve_addon_pull_policy,
    resolve_addon_source_mode,
    resolve_addon_tag,
    resolve_addons,
)
from lmer_cli.harness import HARNESSES

ENTRYPOINT = Path(__file__).parent.parent / "Ctl" / "container" / "entrypoint.sh"


class TestAddonRegistry:
    def test_every_builtin_harness_has_an_addon(self):
        assert set(HARNESSES).issubset(set(ADDONS))

    def test_expected_addons_present(self):
        assert set(ADDONS) == {
            "node",
            "claude",
            "codex",
            "pi",
            "agy",
            "chromium",
            "service",
            "platform",
        }
        assert ADDONS["platform"].depends_on == ("service",)
        assert ADDONS["platform"].versioned is True

    def test_dependencies_exist_and_mount_points_well_formed(self):
        for name, spec in ADDONS.items():
            assert spec.name == name
            assert spec.description
            assert spec.cache_bust_arg.endswith("_CACHE_BUST")
            assert spec.mount_point == f"{ADDONS_MOUNT_ROOT}/{name}"
            for dep in spec.depends_on:
                assert dep in ADDONS
                assert dep != name


class TestResolveAddons:
    def test_claude_session_has_no_node_dependency(self):
        assert resolve_addons(session_harness="claude") == ("claude",)

    def test_agy_session_has_no_node_dependency(self):
        assert resolve_addons(session_harness="agy") == ("agy",)

    def test_pi_and_codex_pull_in_node_dependency_first(self):
        assert resolve_addons(session_harness="pi") == ("node", "pi")
        assert resolve_addons(session_harness="codex") == ("node", "codex")

    def test_agents_child_harnesses_union_and_deduplicate_deps(self):
        addons = resolve_addons(
            session_harness="claude",
            extra_harnesses=["pi", "codex", "agy"],
        )
        assert set(addons) == {"claude", "node", "codex", "pi", "agy"}
        assert addons.index("node") < addons.index("pi")
        assert addons.index("node") < addons.index("codex")

    def test_browser_variant_adds_chromium_and_node(self):
        addons = resolve_addons(session_harness="claude", variant="browser")
        assert addons == ("claude", "node", "chromium")

    def test_service_mode_adds_service_addon(self):
        addons = resolve_addons(session_harness="claude", service_mode=True)
        assert addons == ("claude", "service")

    def test_explicit_and_disabled_addons(self):
        addons = resolve_addons(
            session_harness="claude",
            explicit_addons=["service", "pi"],
            disabled_addons=["claude"],
        )
        assert addons == ("node", "pi", "service")

    def test_disabling_dependency_warns_and_keeps_dependent(self, capsys):
        addons = resolve_addons(
            session_harness="pi",
            disabled_addons=["node"],
        )
        assert addons == ("pi",)
        assert "depends on 'node'" in capsys.readouterr().out

    def test_unknown_explicit_or_disabled_addon_raises(self):
        with pytest.raises(UnknownAddonError):
            resolve_addons(explicit_addons=["nope"])
        with pytest.raises(UnknownAddonError):
            resolve_addons(disabled_addons=["nope"])

    def test_parse_addon_list_handles_commas_whitespace_and_case(self):
        assert parse_addon_list(" service, AGY , pi ") == ["service", "agy", "pi"]
        assert parse_addon_list("") == []
        assert parse_addon_list(None) == []


class TestPolicyAndNaming:
    def test_pull_policy_precedence_and_validation(self, monkeypatch):
        monkeypatch.delenv("LMER_ADDON_PULL", raising=False)
        assert resolve_addon_pull_policy() == "daily"
        monkeypatch.setenv("LMER_ADDON_PULL", "missing")
        assert resolve_addon_pull_policy() == "missing"
        assert resolve_addon_pull_policy("always") == "always"
        with pytest.raises(ValueError, match="Invalid addon pull policy"):
            resolve_addon_pull_policy("hourly")

    def test_source_mode_precedence_and_validation(self, monkeypatch):
        monkeypatch.delenv("LMER_ADDON_SOURCE", raising=False)
        assert resolve_addon_source_mode() == "auto"
        monkeypatch.setenv("LMER_ADDON_SOURCE", "registry")
        assert resolve_addon_source_mode() == "registry"
        assert resolve_addon_source_mode("local") == "local"
        with pytest.raises(ValueError, match="Invalid addon source mode"):
            resolve_addon_source_mode("invalid")

    def test_registry_addon_image_uses_default_and_override(self, monkeypatch):
        monkeypatch.delenv("LMER_ADDON_REGISTRY", raising=False)
        monkeypatch.delenv("LMER_REGISTRY", raising=False)
        assert registry_addon_image("pi") == f"{DEFAULT_ADDON_REGISTRY}/pi:latest"
        assert registry_addon_image("claude") == f"{DEFAULT_ADDON_REGISTRY}/claude:latest"
        assert registry_addon_image("service") == f"{DEFAULT_ADDON_REGISTRY}/service:latest"
        assert registry_addon_image("platform", tag="abc1234") == "ghcr.io/lmer2/lmer-addon-platform:abc1234"

        monkeypatch.setenv("LMER_REGISTRY", "reg.example.com/team/lmer")
        # Floating addons ignore LMER_REGISTRY and stay on ghcr.io/lmer2/addons.
        assert registry_addon_image("pi") == f"{DEFAULT_ADDON_REGISTRY}/pi:latest"
        assert registry_addon_image("service") == f"{DEFAULT_ADDON_REGISTRY}/service:latest"
        assert registry_addon_image("platform", tag="abc1234") == "reg.example.com/team/lmer-addon-platform:abc1234"

        monkeypatch.setenv("LMER_ADDON_REGISTRY", "reg.example.com/team/addons")
        assert registry_addon_image("pi") == "reg.example.com/team/addons/pi:latest"
        assert registry_addon_image("platform", tag="abc1234") == "reg.example.com/team/addons/platform:abc1234"

    def test_has_local_addon_target_checks_exact_stage_name(self, tmp_path):
        assert has_local_addon_target(None, "platform") is False
        assert has_local_addon_target(tmp_path, "platform") is False
        (tmp_path / "Containerfile.addons").write_text("FROM scratch AS platform\n")
        assert has_local_addon_target(tmp_path, "platform") is True
        assert has_local_addon_target(tmp_path, "claude") is False
        assert has_local_addon_target(tmp_path, "plat") is False

    def test_build_addon_mounts_emits_ro_image_mounts(self):
        args = build_addon_mounts(
            [("node", "lmer-addon-node:latest"), ("pi", "lmer-addon-pi:latest")]
        )
        assert args == [
            "--mount",
            "type=image,source=lmer-addon-node:latest,destination=/opt/addons/node,rw=false",
            "--mount",
            "type=image,source=lmer-addon-pi:latest,destination=/opt/addons/pi,rw=false",
        ]


class TestBuildAndEnsureAddons:
    @pytest.fixture(autouse=True)
    def _isolate_addon_state(self, monkeypatch, tmp_path):
        monkeypatch.setattr("lmer_cli.addons.lmer_state_dir", lambda: tmp_path / "state")

    def test_build_addon_local_argv(self, tmp_path):
        with patch("lmer_cli.addons.subprocess.call", return_value=0) as mock_call, \
             patch("lmer_cli.addons.time.time", return_value=1234567890):
            rc = build_addon_local("podman", "pi", tmp_path, pull=True, bust_cache=True)
        assert rc == 0
        cmd = mock_call.call_args[0][0]
        assert cmd == [
            "podman",
            "build",
            "--pull",
            "--build-arg",
            "PI_CACHE_BUST=1234567890",
            "--target",
            "pi",
            "-t",
            "lmer-addon-pi:latest",
            "-f",
            "Containerfile.addons",
            ".",
        ]
        assert mock_call.call_args[1]["cwd"] == str(tmp_path)

    def test_build_addons_versioned_requires_addons_containerfile_target(self, tmp_path):
        assert build_addons("podman", ["platform"], tmp_path) is False

    def test_build_addons_pulls_floating_addon_without_local_target(self, tmp_path, monkeypatch):
        monkeypatch.delenv("LMER_ADDON_REGISTRY", raising=False)
        monkeypatch.delenv("LMER_REGISTRY", raising=False)
        (tmp_path / "Containerfile.addons").write_text("FROM scratch AS platform\n")
        with patch("lmer_cli.addons.pull_addon", return_value=0) as mock_pull:
            ok = build_addons("podman", ["claude"], tmp_path)
        assert ok is True
        mock_pull.assert_called_once_with("podman", "claude")
        assert addon_is_stale("claude") is False

    def test_ensure_addons_local_builds_missing_when_allowed(self, tmp_path):
        (tmp_path / "Containerfile.addons").write_text("FROM scratch AS node\n")
        with patch("lmer_cli.addons.image_exists", return_value=False), \
             patch("lmer_cli.addons.build_addon_local", return_value=0) as mock_build:
            ok, resolved = ensure_addons("podman", ["node"], tmp_path)
        assert ok is True
        assert resolved == [("node", "lmer-addon-node:latest")]
        mock_build.assert_called_once_with("podman", "node", tmp_path)

    def test_ensure_addons_mixed_platform_and_floating_in_checkout(self, tmp_path):
        (tmp_path / "Containerfile.addons").write_text("FROM scratch AS platform\n")
        with patch("lmer_cli.addons.image_exists", return_value=False), \
             patch("lmer_cli.addons.pull_addon", return_value=0) as mock_pull, \
             patch("lmer_cli.addons.build_addon_local", return_value=0) as mock_build:
            ok, resolved = ensure_addons("podman", ["claude", "platform"], tmp_path)
        assert ok is True
        assert resolved == [
            ("claude", "lmer-addon-claude:latest"),
            ("platform", "lmer-addon-platform:latest"),
        ]
        mock_pull.assert_called_once_with("podman", "claude")
        mock_build.assert_called_once_with("podman", "platform", tmp_path)

    def test_ensure_addons_local_source_mode_rejects_missing_floating_target(
        self, tmp_path, capsys
    ):
        (tmp_path / "Containerfile.addons").write_text("FROM scratch AS platform\n")
        with patch("lmer_cli.addons.image_exists", return_value=False):
            ok, resolved = ensure_addons(
                "podman", ["claude"], tmp_path, source_mode="local"
            )
        assert ok is False
        assert resolved == []
        out = capsys.readouterr().out
        assert "github.com/lmer2/addons" in out
        assert "LMER_ADDON_SOURCE=local" in out

    def test_ensure_addons_local_rebuilds_on_input_change_and_daily_staleness(
        self, tmp_path, capsys
    ):
        cf = tmp_path / "Containerfile.addons"
        cf.write_text("FROM scratch AS node\n# v1\n")
        record_addon_local_build("node", tmp_path, now=time.time())

        # Matching input hash + fresh marker -> no rebuild.
        with patch("lmer_cli.addons.image_exists", return_value=True), \
             patch("lmer_cli.addons.build_addon_local", return_value=0) as mock_build:
            ok, _ = ensure_addons("podman", ["node"], tmp_path, pull_policy="daily")
        assert ok is True
        mock_build.assert_not_called()

        # Input drift -> rebuilds with bust_cache=False.
        cf.write_text("FROM scratch AS node\n# v2\n")
        with patch("lmer_cli.addons.image_exists", return_value=True), \
             patch("lmer_cli.addons.build_addon_local", return_value=0) as mock_build:
            ok, _ = ensure_addons("podman", ["node"], tmp_path, pull_policy="daily")
        assert ok is True
        mock_build.assert_called_once_with("podman", "node", tmp_path, bust_cache=False)

        # Stale >24h -> rebuilds with bust_cache=True; failure falls back fail-soft.
        record_addon_local_build(
            "node", tmp_path, now=time.time() - DAILY_PULL_MAX_AGE_SECONDS - 10
        )
        with patch("lmer_cli.addons.image_exists", return_value=True), \
             patch("lmer_cli.addons.build_addon_local", return_value=1) as mock_build:
            ok, resolved = ensure_addons("podman", ["node"], tmp_path, pull_policy="daily")
        assert ok is True
        assert resolved == [("node", "lmer-addon-node:latest")]
        mock_build.assert_called_once_with("podman", "node", tmp_path, bust_cache=True)
        assert "continuing with cached" in capsys.readouterr().out

    def test_ensure_addons_registry_daily_refresh_and_offline_fallback(self, capsys):
        record_addon_pull("pi", now=time.time() - DAILY_PULL_MAX_AGE_SECONDS - 10)
        # Stale + cached + pull fails -> fail-soft warning, keeps cached image, records backoff.
        with patch("lmer_cli.addons.image_exists", return_value=True), \
             patch("lmer_cli.addons.pull_addon", return_value=1) as mock_pull:
            ok, resolved = ensure_addons(
                "podman", ["pi"], None, pull_policy="daily", source_mode="registry"
            )
        assert ok is True
        assert resolved == [("pi", "lmer-addon-pi:latest")]
        mock_pull.assert_called_once()
        assert "continuing with cached" in capsys.readouterr().out

    def test_ensure_addons_registry_daily_backoff_after_failed_refresh(self, capsys):
        record_addon_pull("pi", now=time.time() - DAILY_PULL_MAX_AGE_SECONDS - 10)
        with patch("lmer_cli.addons.image_exists", return_value=True), \
             patch("lmer_cli.addons.pull_addon", return_value=1) as mock_pull:
            ok, _ = ensure_addons(
                "podman", ["pi"], None, pull_policy="daily", source_mode="registry"
            )
        assert ok is True
        mock_pull.assert_called_once()
        out = capsys.readouterr().out
        assert f"will retry after {PULL_FAILURE_BACKOFF_SECONDS // 60}m" in out
        assert addon_pull_in_backoff("pi") is True
        assert addon_pull_failure_marker_path("pi").is_file()

        # Immediate next launch skips pull_addon during backoff.
        with patch("lmer_cli.addons.image_exists", return_value=True), \
             patch("lmer_cli.addons.pull_addon") as mock_pull:
            ok, resolved = ensure_addons(
                "podman", ["pi"], None, pull_policy="daily", source_mode="registry"
            )
        assert ok is True
        assert resolved == [("pi", "lmer-addon-pi:latest")]
        mock_pull.assert_not_called()

        # `--addon-pull always` bypasses failure backoff and retries immediately.
        with patch("lmer_cli.addons.image_exists", return_value=True), \
             patch("lmer_cli.addons.pull_addon", return_value=1) as mock_pull:
            ok, _ = ensure_addons(
                "podman", ["pi"], None, pull_policy="always", source_mode="registry"
            )
        assert ok is True
        mock_pull.assert_called_once()
        capsys.readouterr()

        # After backoff expires, daily refresh retries and clears .fail.ts on success.
        record_addon_pull_failure(
            "pi", now=time.time() - PULL_FAILURE_BACKOFF_SECONDS - 10
        )
        assert addon_pull_in_backoff("pi") is False
        with patch("lmer_cli.addons.image_exists", return_value=True), \
             patch("lmer_cli.addons.pull_addon", return_value=0) as mock_pull:
            ok, _ = ensure_addons(
                "podman", ["pi"], None, pull_policy="daily", source_mode="registry"
            )
        assert ok is True
        mock_pull.assert_called_once()
        assert addon_pull_in_backoff("pi") is False
        assert not addon_pull_failure_marker_path("pi").exists()
        assert addon_is_stale("pi") is False

    def test_ensure_addons_registry_daily_skips_when_fresh(self):
        record_addon_pull("pi", now=time.time())
        assert addon_is_stale("pi") is False
        with patch("lmer_cli.addons.image_exists", return_value=True), \
             patch("lmer_cli.addons.pull_addon") as mock_pull:
            ok, resolved = ensure_addons(
                "podman", ["pi"], None, pull_policy="daily", source_mode="registry"
            )
        assert ok is True
        assert resolved == [("pi", "lmer-addon-pi:latest")]
        mock_pull.assert_not_called()

    def test_ensure_addons_registry_always_pulls_and_updates_marker(self):
        with patch("lmer_cli.addons.image_exists", return_value=True), \
             patch("lmer_cli.addons.pull_addon", return_value=0) as mock_pull:
            ok, _ = ensure_addons(
                "podman", ["agy"], None, pull_policy="always", source_mode="registry"
            )
        assert ok is True
        mock_pull.assert_called_once_with("podman", "agy")
        assert addon_is_stale("agy") is False

    def test_ensure_addons_missing_fails_if_pull_fails(self):
        with patch("lmer_cli.addons.image_exists", return_value=False), \
             patch("lmer_cli.addons.pull_addon", return_value=1):
            ok, resolved = ensure_addons(
                "podman", ["agy"], None, pull_policy="daily", source_mode="registry"
            )
        assert ok is False
        assert resolved == []

    def test_pull_addon_pulls_and_tags(self, monkeypatch):
        monkeypatch.delenv("LMER_ADDON_REGISTRY", raising=False)
        monkeypatch.delenv("LMER_REGISTRY", raising=False)
        with patch("lmer_cli.addons.subprocess.call", side_effect=[0, 0]) as mock_call:
            rc = pull_addon("podman", "agy")
        assert rc == 0
        assert mock_call.call_args_list[0][0][0] == [
            "podman",
            "pull",
            f"{DEFAULT_ADDON_REGISTRY}/agy:latest",
        ]
        assert mock_call.call_args_list[1][0][0] == [
            "podman",
            "tag",
            f"{DEFAULT_ADDON_REGISTRY}/agy:latest",
            "lmer-addon-agy:latest",
        ]

        with patch("lmer_cli.addons.subprocess.call", side_effect=[0, 0]) as mock_call, \
             patch.dict("os.environ", {"LMER_ADDON_REGISTRY": "reg.example.com/team/addons"}):
            rc = pull_addon("podman", "agy")
        assert rc == 0
        assert mock_call.call_args_list[0][0][0] == [
            "podman",
            "pull",
            "reg.example.com/team/addons/agy:latest",
        ]


class TestEntrypointRuntimeAddonBlock:
    """Verify entrypoint.sh wires /opt/addons/* bin/, env.sh, and claude plugins."""

    def test_runtime_addon_block_wires_path_env_and_plugins(self, tmp_path):
        import subprocess

        text = ENTRYPOINT.read_text(encoding="utf-8")
        start_marker = "# ── runtime addon overlays ──"
        end_marker = "# ── end runtime addon overlays ──"
        assert start_marker in text and end_marker in text
        block = text[text.index(start_marker) : text.index(end_marker) + len(end_marker)]

        addons_root = tmp_path / "addons"
        (addons_root / "node" / "bin").mkdir(parents=True)
        (addons_root / "chromium").mkdir(parents=True)
        (addons_root / "chromium" / "env.sh").write_text(
            'export TEST_ADDON_ENV="wired-from-env-sh"\n'
        )
        claude_plugins = addons_root / "claude" / "plugins"
        (claude_plugins / "cache" / "official" / "superpowers").mkdir(parents=True)
        (claude_plugins / "marketplaces" / "claude-plugins-official").mkdir(parents=True)
        (claude_plugins / "installed_plugins.json").write_text('{"version": 2}\n')
        (claude_plugins / "known_marketplaces.json").write_text('{"official": {}}\n')

        home = tmp_path / "home"
        home.mkdir()
        script = block.replace("/opt/addons", str(addons_root))
        full = (
            "set -e\n"
            f'HOME="{home}"\n'
            f"{script}\n"
            'printf "PATH=%s\\nENV=%s\\n" "$PATH" "${TEST_ADDON_ENV:-}"\n'
        )
        proc = subprocess.run(
            ["bash", "-c", full],
            env={"PATH": "/usr/bin:/bin", "HOME": str(home)},
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc.returncode == 0, proc.stderr
        assert f"{addons_root}/node/bin:" in proc.stdout
        assert "ENV=wired-from-env-sh" in proc.stdout
        target_plugins = home / ".claude" / "plugins"
        assert (target_plugins / "installed_plugins.json").is_file()
        assert (target_plugins / "installed_plugins.json").read_text() == '{"version": 2}\n'
        assert (target_plugins / "cache" / "official").is_symlink()
        assert (target_plugins / "marketplaces" / "claude-plugins-official").is_symlink()


class TestCliVariantAndAddonFlags:
    @pytest.fixture(autouse=True)
    def _no_session_addons(self, monkeypatch):
        """The add-on list is each launch's alone: a session's own list, or its
        image variant (browser adds chromium), must not reach it."""
        for name in ("LMER_ADDONS", "LMER_NO_ADDONS", "LMER_ACTIVE_ADDONS", "LMER_IMAGE_VARIANT"):
            monkeypatch.delenv(name, raising=False)

    def test_parse_args_accepts_variant_and_addon_flags(self):
        from lmer_cli.cli import parse_args

        ns, _ = parse_args([
            "chat", "https://example.com/x/y",
            "--variant", "browser",
            "--addon", "service",
            "--addon", "agy",
            "--no-addon", "claude",
            "--addon-pull", "always",
        ])
        assert ns.variant == "browser"
        assert ns.addons == ["service", "agy"]
        assert ns.no_addons == ["claude"]
        assert ns.addon_pull == "always"

    def test_handle_build_unknown_addon_exits_2_before_runtime(self, capsys):
        from lmer_cli.cli import _handle_build

        rc = _handle_build(["--addon", "bogus"])
        assert rc == 2
        assert "bogus" in capsys.readouterr().out

    def test_handle_build_addons_only_requires_addon(self, capsys):
        from lmer_cli.cli import _handle_build

        rc = _handle_build(["--addons-only"])
        assert rc == 2
        assert "--addons-only" in capsys.readouterr().out

    def test_handle_build_variant_and_addons_only(self, monkeypatch):
        from lmer_cli import cli

        monkeypatch.setenv("LMER_IMAGE", "img:test")
        with patch.object(cli, "detect_runtime", return_value="podman"), \
             patch.object(cli, "build_image", return_value=True) as build_img, \
             patch.object(cli, "build_addons", return_value=True) as build_add:
            rc = cli._handle_build(["--variant", "dev", "--addon", "pi", "--addon", "agy"])
            assert rc == 0
            assert build_img.call_args.kwargs["variant"] == "dev"
            assert build_add.call_args.args[1] == ["pi", "agy"]

            build_img.reset_mock()
            build_add.reset_mock()
            rc2 = cli._handle_build(["--addons-only", "--addon", "all"])
            assert rc2 == 0
            build_img.assert_not_called()
            assert build_add.call_args.args[1] == sorted(ADDONS)

    def test_main_forwards_dotenv_gemini_key_and_addon_mounts(self, tmp_path, monkeypatch):
        import os
        from tests.test_lmer_cli_slack_target import _make_main_mocks
        from lmer_cli import cli

        captured_env: dict = {}
        (tmp_path / ".env").write_text("GEMINI_API_KEY=from-dotenv-secret\n")
        monkeypatch.chdir(tmp_path)
        # Spawn verifies the push allow-list (#196); keep a host or session
        # LMER_PUSH_ALLOW_LIST from refusing the fake target.
        monkeypatch.delenv("LMER_PUSH_ALLOW_LIST", raising=False)

        with patch.dict(
            os.environ,
            {
                "LMER_IMAGE": "lmer-test-image:latest",
                "LMER_WORK_REPO": "https://github.com/owner/work.git",
                "GOOGLE_CLOUD_PROJECT": "proj-123",
                "GOOGLE_CLOUD_QUOTA_PROJECT": "quota-123",
                "GOOGLE_CLOUD_LOCATION": "us-central1",
                "GOOGLE_GEMINI_BASE_URL": "https://gemini.example.test",
            },
        ):
            for key in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "AGY_ADC_AUTH"):
                os.environ.pop(key, None)
            with _make_main_mocks(captured_env=captured_env):
                with patch(
                    "lmer_cli.cli.ensure_addons",
                    return_value=(True, [("agy", "lmer-addon-agy:latest")]),
                ), patch(
                    "lmer_cli.cli.create_container",
                    return_value=(0, "fake-container", "lmer-develop-test"),
                ) as mock_create:
                    rc = cli.main(["develop", "https://github.com/owner/repo.git", "--harness", "agy"])

        assert rc == 0
        assert captured_env["GEMINI_API_KEY"] == "from-dotenv-secret"
        assert captured_env["GOOGLE_CLOUD_PROJECT"] == "proj-123"
        assert captured_env["GOOGLE_CLOUD_QUOTA_PROJECT"] == "quota-123"
        assert captured_env["GOOGLE_CLOUD_LOCATION"] == "us-central1"
        assert captured_env["GOOGLE_GEMINI_BASE_URL"] == "https://gemini.example.test"
        assert captured_env["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"
        assert captured_env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] == "1"
        assert captured_env["LMER_HARNESS"] == "agy"
        assert captured_env["LMER_ACTIVE_ADDONS"] == "agy"
        assert captured_env["LMER_IMAGE_VARIANT"] == "base"
        create_argv = mock_create.call_args.args[1]
        assert "type=image,source=lmer-addon-agy:latest,destination=/opt/addons/agy,rw=false" in create_argv

    def test_handle_build_local_defaults_to_claude_addon(self, tmp_path, monkeypatch):
        from lmer_cli import cli

        (tmp_path / "Containerfile").write_text("FROM oraclelinux:9-slim-fips AS base\n")
        (tmp_path / "Containerfile.addons").write_text("FROM scratch AS claude\n")
        monkeypatch.setenv("LMER_IMAGE", "img:local")
        with patch.object(cli, "detect_runtime", return_value="podman"), \
             patch.object(cli, "build_image", return_value=True), \
             patch.object(cli, "build_addons", return_value=True) as build_add:
            rc = cli._handle_build(["--local", str(tmp_path)])
        assert rc == 0
        assert build_add.call_args.args[1] == ["claude"]

    def test_handle_build_local_platform_only_skips_claude_addon(self, tmp_path, monkeypatch):
        from lmer_cli import cli

        (tmp_path / "Containerfile").write_text("FROM oraclelinux:9-slim-fips AS base\n")
        (tmp_path / "Containerfile.addons").write_text("FROM scratch AS platform\n")
        monkeypatch.setenv("LMER_IMAGE", "img:local")
        with patch.object(cli, "detect_runtime", return_value="podman"), \
             patch.object(cli, "build_image", return_value=True), \
             patch.object(cli, "build_addons", return_value=True) as build_add:
            rc = cli._handle_build(["--local", str(tmp_path)])
        assert rc == 0
        build_add.assert_not_called()

    def test_host_gemini_keys_not_forwarded_without_agy(
        self, tmp_path, monkeypatch
    ):
        import os
        from tests.test_lmer_cli_slack_target import _make_main_mocks
        from lmer_cli import cli

        captured_env: dict = {}
        monkeypatch.chdir(tmp_path)
        # Spawn verifies the push allow-list (#196); keep a host or session
        # LMER_PUSH_ALLOW_LIST from refusing the fake target.
        monkeypatch.delenv("LMER_PUSH_ALLOW_LIST", raising=False)
        with patch.dict(
            os.environ,
            {
                "LMER_IMAGE": "lmer-test-image:latest",
                "LMER_WORK_REPO": "https://github.com/owner/work.git",
                "GEMINI_API_KEY": "host-gemini-secret",
                "GOOGLE_API_KEY": "host-google-secret",
                "AGY_ADC_AUTH": "true",
                "GOOGLE_CLOUD_PROJECT": "proj-123",
                "GOOGLE_CLOUD_QUOTA_PROJECT": "quota-123",
                "GOOGLE_CLOUD_LOCATION": "us-central1",
                "GOOGLE_GEMINI_BASE_URL": "https://gemini.example.test",
                "LMER_MISE_AUTO_INSTALL": "true",
            },
        ):
            with _make_main_mocks(captured_env=captured_env):
                with patch(
                    "lmer_cli.cli.ensure_addons",
                    return_value=(True, [("claude", "lmer-addon-claude:latest")]),
                ), patch(
                    "lmer_cli.cli.create_container",
                    return_value=(0, "fake-container", "lmer-develop-claude"),
                ):
                    rc = cli.main(["develop", "https://github.com/owner/repo.git", "--harness", "claude"])

        assert rc == 0
        assert "GEMINI_API_KEY" not in captured_env
        assert "GOOGLE_API_KEY" not in captured_env
        assert "AGY_ADC_AUTH" not in captured_env
        assert "GOOGLE_CLOUD_PROJECT" not in captured_env
        assert "GOOGLE_CLOUD_QUOTA_PROJECT" not in captured_env
        assert "GOOGLE_CLOUD_LOCATION" not in captured_env
        assert "GOOGLE_GEMINI_BASE_URL" not in captured_env
        assert "AGY_CLI_DISABLE_AUTO_UPDATE" not in captured_env
        assert "AGY_CLI_FORCE_FILE_TOKEN_STORAGE" not in captured_env
        assert "LMER_MISE_AUTO_INSTALL" not in captured_env

    def test_entrypoint_has_no_mise_and_avoids_duplicate_path(self):
        text = ENTRYPOINT.read_text(encoding="utf-8")
        assert not re.search(r"\bmise\b", text, re.I)
        assert ".npm-global" not in text


class TestVersionedPlatformAddon:
    def test_resolve_addon_tag_pins_platform_in_registry_mode(self, tmp_path, monkeypatch):
        # A next-release host (and the worker containers) set LMER_REGISTRY.
        monkeypatch.delenv("LMER_REGISTRY", raising=False)
        monkeypatch.delenv("LMER_ADDON_REGISTRY", raising=False)
        (tmp_path / "Containerfile.addons").write_text("FROM scratch AS platform\n")
        assert resolve_addon_tag("platform", tmp_path, source_mode="auto") == "latest"
        assert resolve_addon_tag("pi", None, source_mode="registry") == "latest"

        dist = MagicMock()
        dist.read_text.return_value = '{"vcs_info": {"commit_id": "abc1234deadbeef"}}'
        with patch("lmer_cli.build.importlib.metadata.distribution", return_value=dist):
            assert resolve_addon_tag("platform", None, source_mode="registry") == "abc1234"
            assert local_addon_image("platform", tag="abc1234") == "lmer-addon-platform:abc1234"
            assert registry_addon_image("platform", tag="abc1234") == "ghcr.io/lmer2/lmer-addon-platform:abc1234"

        # Next-release builds (#758) strip the +g<sha7> local label via the shared helper.
        dist_none = MagicMock()
        dist_none.read_text.return_value = None
        with patch("lmer_cli.build.importlib.metadata.distribution", return_value=dist_none), \
             patch("lmer_cli.build.importlib.metadata.version", return_value="0.14.0+g1a2b3c4"):
            assert resolve_addon_tag("platform", None, source_mode="registry") == "1a2b3c4"

    def test_platform_web_walker_prunes_node_modules_and_dist_before_descending(self, tmp_path):
        from lmer_cli.addons import _iter_platform_web_files

        web_dir = tmp_path / "web"
        (web_dir / "src").mkdir(parents=True)
        (web_dir / "src" / "App.vue").write_text("<template/>\n")
        (web_dir / "node_modules" / "pkg").mkdir(parents=True)
        (web_dir / "node_modules" / "pkg" / "index.js").write_text("x\n")
        (web_dir / "dist").mkdir(parents=True)
        (web_dir / "dist" / "bundle.js").write_text("x\n")

        import os as _os
        visited_dirs: list[str] = []
        real_walk = _os.walk

        def spying_walk(*args, **kwargs):
            for root, dirs, files in real_walk(*args, **kwargs):
                visited_dirs.append(Path(root).name)
                yield root, dirs, files

        with patch("lmer_cli.addons.os.walk", side_effect=spying_walk):
            collected = [p.relative_to(web_dir).as_posix() for p in _iter_platform_web_files(web_dir)]

        assert collected == ["src/App.vue"]
        assert "node_modules" not in visited_dirs
        assert "dist" not in visited_dirs

    def test_platform_input_hash_tracks_web_and_entrypoint_but_ignores_dist_and_node_modules(
        self, tmp_path
    ):
        (tmp_path / "Containerfile.addons").write_text("FROM scratch AS platform\n")
        ep = tmp_path / "Ctl" / "container" / "platform-entrypoint.sh"
        ep.parent.mkdir(parents=True)
        ep.write_text("#!/bin/sh\nexec lmer platform \"$@\"\n")
        web_src = tmp_path / "web" / "src" / "App.vue"
        web_src.parent.mkdir(parents=True)
        web_src.write_text("<template>v1</template>\n")

        h1 = addon_input_hash(tmp_path, name="platform")

        # node_modules and dist under web/ must not move the input hash.
        nm = tmp_path / "web" / "node_modules" / "pkg" / "index.js"
        nm.parent.mkdir(parents=True)
        nm.write_text("ignored\n")
        dist_file = tmp_path / "web" / "dist" / "index.html"
        dist_file.parent.mkdir(parents=True)
        dist_file.write_text("ignored\n")
        assert addon_input_hash(tmp_path, name="platform") == h1

        # web/ source and entrypoint edits DO move the hash.
        web_src.write_text("<template>v2</template>\n")
        h2 = addon_input_hash(tmp_path, name="platform")
        assert h2 != h1

        ep.write_text("#!/bin/sh\n# changed\nexec lmer platform \"$@\"\n")
        assert addon_input_hash(tmp_path, name="platform") != h2

    def test_ensure_addons_platform_skips_daily_timer_but_rebuilds_on_web_drift(
        self, tmp_path
    ):
        (tmp_path / "Containerfile.addons").write_text("FROM scratch AS platform\n")
        ep = tmp_path / "Ctl" / "container" / "platform-entrypoint.sh"
        ep.parent.mkdir(parents=True)
        ep.write_text("#!/bin/sh\n")
        web_file = tmp_path / "web" / "src" / "main.ts"
        web_file.parent.mkdir(parents=True)
        web_file.write_text("console.log(1);\n")

        # Stale >24h build marker with matching input hash -> versioned addon skips daily rebuild.
        record_addon_local_build(
            "platform", tmp_path, now=time.time() - DAILY_PULL_MAX_AGE_SECONDS - 10
        )
        with patch("lmer_cli.addons.image_exists", return_value=True), \
             patch("lmer_cli.addons.build_addon_local", return_value=0) as mock_build:
            ok, resolved = ensure_addons("podman", ["platform"], tmp_path, pull_policy="daily")
        assert ok is True
        assert resolved == [("platform", "lmer-addon-platform:latest")]
        mock_build.assert_not_called()

        # web/ source edit -> rebuilds locally.
        web_file.write_text("console.log(2);\n")
        with patch("lmer_cli.addons.image_exists", return_value=True), \
             patch("lmer_cli.addons.build_addon_local", return_value=0) as mock_build:
            ok, _ = ensure_addons("podman", ["platform"], tmp_path, pull_policy="daily")
        assert ok is True
        mock_build.assert_called_once_with("podman", "platform", tmp_path, bust_cache=False)
