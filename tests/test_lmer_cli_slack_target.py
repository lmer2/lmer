"""Tests pinning the target-partitioning contract.

Contract under test
-------------------
``lmer_cli.targets.partition_targets(targets)`` splits a positional
target list into repository targets and special-target handlers:

  repo_targets, handlers = partition_targets(targets)

- ``handlers``: one ``TargetHandler`` per special target type that claimed
  at least one entry (Slack thread URLs are claimed by
  ``SlackThreadTargets``, i.e. ``is_slack_thread_url()`` returns True).
- ``repo_targets``: everything else (used as primary/secondary for repo
  clone logic, exactly as before).

Cases:
  (a) Thread-only: single Slack URL -> no normal targets, no repo clone.
  (b) Repo + Slack URL: normal list contains only the repo; Slack URL is
      recorded separately.
  (c) Slack URL anywhere in positional list is excluded from normal targets.
  (d) Multiple normal (non-Slack) targets still partition primary/secondary
      exactly as today (first = primary, rest = secondary).

The partition assertions below use the ``_partition_targets`` adapter to
flatten the handler list back into the flat slack-URL list the original
contract was written against.
"""

import os
from contextlib import nullcontext
from unittest.mock import patch

import pytest

from slack_chat.permalink import is_slack_thread_url

from tests.timing_budgets import XDIST_GROUP

from lmer_cli import targets as targets_mod
from lmer_cli.targets import (
    SlackThreadTargets,
    TARGET_HANDLER_TYPES,
    TargetHandler,
    partition_targets,
    special_target_env,
)


def _partition_targets(targets: list[str]) -> tuple[list[str], list[str]]:
    """Adapter to the original flat contract: (normal_targets, slack_urls)."""
    repo_targets, handlers = partition_targets(targets)
    slack_urls = [t for h in handlers for t in h.targets]
    return repo_targets, slack_urls

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

SLACK_URL = (
    "https://myworkspace.slack.com/archives/C0123ABCDEF/p1700000000123456"
)
SLACK_URL_2 = (
    "https://otherteam.slack.com/archives/GABCDE12345/p1600000001654321"
)
REPO_URL = "git@github.com:owner/repo.git"
REPO_URL_2 = "https://gitlab.example.com/group/project.git"
MR_URL = "https://gitlab.example.com/group/project/-/merge_requests/42"

# ---------------------------------------------------------------------------
# Sanity: is_slack_thread_url classifies our constants correctly
# (these pass now; they confirm the fixture URLs are valid)
# ---------------------------------------------------------------------------


class TestFixtureUrlClassification:
    """Verify that the URL constants used below are classified as expected."""

    def test_slack_url_is_recognised(self):
        assert is_slack_thread_url(SLACK_URL) is True

    def test_slack_url_2_is_recognised(self):
        assert is_slack_thread_url(SLACK_URL_2) is True

    def test_repo_url_is_not_slack(self):
        assert is_slack_thread_url(REPO_URL) is False

    def test_repo_url_2_is_not_slack(self):
        assert is_slack_thread_url(REPO_URL_2) is False

    def test_mr_url_is_not_slack(self):
        assert is_slack_thread_url(MR_URL) is False


# ---------------------------------------------------------------------------
# (a) Thread-only: single Slack URL -> no normal targets
# ---------------------------------------------------------------------------


class TestPartitionSlackOnly:
    """Case (a): lmer chat <slack-url> — thread-only, no repo clone."""

    def test_normal_targets_empty(self):
        """A single Slack URL produces an empty normal-targets list."""
        normal, slack = _partition_targets([SLACK_URL])
        assert normal == []

    def test_slack_targets_contains_url(self):
        """The Slack URL is captured in slack_targets."""
        normal, slack = _partition_targets([SLACK_URL])
        assert SLACK_URL in slack

    def test_slack_targets_length_one(self):
        """Exactly one Slack target is returned."""
        normal, slack = _partition_targets([SLACK_URL])
        assert len(slack) == 1

    def test_no_repo_url_derived(self):
        """With no normal targets, primary_target is None (no repo to clone)."""
        normal, slack = _partition_targets([SLACK_URL])
        primary_target = normal[0] if normal else None
        assert primary_target is None

    def test_returns_two_sequences(self):
        """_partition_targets must return exactly two sequences."""
        result = _partition_targets([SLACK_URL])
        assert len(result) == 2


# ---------------------------------------------------------------------------
# (b) Repo + Slack URL: repo clones, Slack target recorded separately
# ---------------------------------------------------------------------------


class TestPartitionRepoAndSlack:
    """Case (b): lmer chat <repo> <slack-url> — repo clones + Slack context."""

    def test_repo_in_normal_targets(self):
        """The repo URL appears in normal_targets."""
        normal, slack = _partition_targets([REPO_URL, SLACK_URL])
        assert REPO_URL in normal

    def test_slack_url_in_slack_targets(self):
        """The Slack URL appears in slack_targets."""
        normal, slack = _partition_targets([REPO_URL, SLACK_URL])
        assert SLACK_URL in slack

    def test_slack_url_not_in_normal_targets(self):
        """The Slack URL must NOT appear in normal_targets."""
        normal, slack = _partition_targets([REPO_URL, SLACK_URL])
        assert SLACK_URL not in normal

    def test_repo_url_not_in_slack_targets(self):
        """The repo URL must NOT appear in slack_targets."""
        normal, slack = _partition_targets([REPO_URL, SLACK_URL])
        assert REPO_URL not in slack

    def test_primary_target_is_repo(self):
        """normal_targets[0] is the repo — primary/secondary unchanged for non-Slack."""
        normal, slack = _partition_targets([REPO_URL, SLACK_URL])
        assert normal[0] == REPO_URL

    def test_normal_targets_length_one(self):
        """Exactly one normal target (the repo)."""
        normal, slack = _partition_targets([REPO_URL, SLACK_URL])
        assert len(normal) == 1

    def test_slack_targets_length_one(self):
        """Exactly one Slack target."""
        normal, slack = _partition_targets([REPO_URL, SLACK_URL])
        assert len(slack) == 1

    def test_order_repo_slack_vs_slack_repo(self):
        """Partition is order-independent for classification."""
        normal_a, slack_a = _partition_targets([REPO_URL, SLACK_URL])
        normal_b, slack_b = _partition_targets([SLACK_URL, REPO_URL])
        # Both orderings produce the same sets (order within each list may vary)
        assert set(normal_a) == set(normal_b)
        assert set(slack_a) == set(slack_b)


# ---------------------------------------------------------------------------
# (c) Slack URL anywhere is excluded from primary/secondary clone selection
# ---------------------------------------------------------------------------


class TestSlackExcludedFromCloneSelection:
    """Case (c): Slack URL at any position is stripped from normal_targets."""

    def test_slack_first_excluded(self):
        """Slack URL at position 0 is not in normal_targets."""
        normal, slack = _partition_targets([SLACK_URL, REPO_URL])
        assert SLACK_URL not in normal

    def test_slack_last_excluded(self):
        """Slack URL at last position is not in normal_targets."""
        normal, slack = _partition_targets([REPO_URL, REPO_URL_2, SLACK_URL])
        assert SLACK_URL not in normal

    def test_slack_middle_excluded(self):
        """Slack URL in the middle is not in normal_targets."""
        normal, slack = _partition_targets([REPO_URL, SLACK_URL, REPO_URL_2])
        assert SLACK_URL not in normal

    def test_normal_targets_preserve_non_slack(self):
        """All non-Slack targets are present in normal_targets regardless of Slack position."""
        normal, slack = _partition_targets([REPO_URL, SLACK_URL, REPO_URL_2])
        assert REPO_URL in normal
        assert REPO_URL_2 in normal

    def test_multiple_slack_urls_all_excluded(self):
        """Multiple Slack URLs in the list are all excluded from normal_targets."""
        normal, slack = _partition_targets([SLACK_URL, REPO_URL, SLACK_URL_2])
        assert SLACK_URL not in normal
        assert SLACK_URL_2 not in normal

    def test_multiple_slack_urls_all_captured(self):
        """All Slack URLs appear in slack_targets."""
        normal, slack = _partition_targets([SLACK_URL, REPO_URL, SLACK_URL_2])
        assert SLACK_URL in slack
        assert SLACK_URL_2 in slack

    def test_mr_url_treated_as_normal(self):
        """A GitLab MR URL is NOT a Slack target — stays in normal_targets."""
        normal, slack = _partition_targets([MR_URL, SLACK_URL])
        assert MR_URL in normal
        assert SLACK_URL not in normal


# ---------------------------------------------------------------------------
# (d) Multiple normal targets still partition primary/secondary as today
# ---------------------------------------------------------------------------


class TestMultipleNormalTargetsPrimarySecondary:
    """Case (d): No Slack URL — primary/secondary semantics unchanged."""

    def test_single_normal_primary(self):
        """One normal target -> primary = targets[0], no secondary."""
        normal, slack = _partition_targets([REPO_URL])
        assert normal[0] == REPO_URL
        assert slack == []

    def test_two_normal_primary_secondary(self):
        """Two normal targets -> first is primary, second is secondary."""
        normal, slack = _partition_targets([REPO_URL, REPO_URL_2])
        assert normal[0] == REPO_URL
        assert normal[1] == REPO_URL_2

    def test_two_normal_secondary_list(self):
        """secondary_targets = normal[1:] exactly as today."""
        normal, slack = _partition_targets([REPO_URL, REPO_URL_2, MR_URL])
        secondary_targets = normal[1:]
        assert secondary_targets == [REPO_URL_2, MR_URL]

    def test_empty_targets(self):
        """Empty target list -> both sequences empty."""
        normal, slack = _partition_targets([])
        assert normal == []
        assert slack == []

    def test_no_slack_urls_empty_slack_list(self):
        """All non-Slack targets -> slack_targets is empty."""
        normal, slack = _partition_targets([REPO_URL, REPO_URL_2])
        assert slack == []

    def test_normal_targets_order_preserved(self):
        """Order of normal targets is preserved (primary/secondary stable)."""
        targets = [REPO_URL, REPO_URL_2, MR_URL]
        normal, slack = _partition_targets(targets)
        assert normal == [REPO_URL, REPO_URL_2, MR_URL]

    def test_normal_targets_with_slack_interspersed_order_preserved(self):
        """Non-Slack targets keep their relative order when Slack is mixed in."""
        targets = [REPO_URL, SLACK_URL, REPO_URL_2, SLACK_URL_2, MR_URL]
        normal, slack = _partition_targets(targets)
        # REPO_URL appears before REPO_URL_2 appears before MR_URL
        assert normal.index(REPO_URL) < normal.index(REPO_URL_2)
        assert normal.index(REPO_URL_2) < normal.index(MR_URL)


# ---------------------------------------------------------------------------
# Handler-level contract (lmer_cli.targets) — the seam each special target
# type plugs into: registry, per-type state, repo-less policy, container env.
# ---------------------------------------------------------------------------


class TestTargetHandlerContract:
    """Direct coverage of the special-target-handler seam."""

    def test_slack_registered_in_handler_types(self):
        """SlackThreadTargets is a registered special target type."""
        assert SlackThreadTargets in TARGET_HANDLER_TYPES

    def test_partition_returns_slack_handler_instance(self):
        """A Slack URL yields exactly one SlackThreadTargets handler."""
        _, handlers = partition_targets([SLACK_URL])
        assert len(handlers) == 1
        assert isinstance(handlers[0], SlackThreadTargets)

    def test_no_handlers_without_special_targets(self):
        """Repo-only target lists produce no handlers."""
        _, handlers = partition_targets([REPO_URL])
        assert handlers == []

    def test_first_slack_target_drives_chat_context(self):
        """Only the first Slack URL is parsed into channel/thread_ts."""
        _, handlers = partition_targets([SLACK_URL, SLACK_URL_2])
        handler = handlers[0]
        assert handler.targets == [SLACK_URL, SLACK_URL_2]
        assert handler.permalink == SLACK_URL
        assert handler.channel == "C0123ABCDEF"
        assert handler.thread_ts == "1700000000.123456"

    def test_repoless_allowed_for_chat_only(self):
        """Repo-less sessions are gated to the chat task."""
        handler = SlackThreadTargets()
        assert handler.supports_repoless_session("chat") is True
        assert handler.supports_repoless_session("review") is False
        assert handler.supports_repoless_session(None) is False

    def test_repoless_unsupported_reason_names_chat_and_task(self):
        """The refusal message names the chat-only constraint and the task."""
        reason = SlackThreadTargets().repoless_unsupported_reason("review")
        assert "'chat'" in reason
        assert "'review'" in reason
        assert "--repo-url" in reason

    def test_validate_environment_requires_bot_token(self):
        """Missing SLACK_BOT_TOKEN produces an error naming the variable."""
        handler = SlackThreadTargets()
        with patch.dict(os.environ):
            os.environ.pop("SLACK_BOT_TOKEN", None)
            message = handler.validate_environment()
        assert message is not None
        assert "SLACK_BOT_TOKEN" in message

    def test_validate_environment_passes_with_bot_token(self):
        """A set SLACK_BOT_TOKEN validates cleanly."""
        handler = SlackThreadTargets()
        with patch.dict(os.environ, {"SLACK_BOT_TOKEN": "xoxb-test"}):
            assert handler.validate_environment() is None

    def test_special_target_env_seeds_all_keys_none_when_inactive(self):
        """Without handlers, every registered env key is present and None.

        Key-presence is what blocks the CLI's .env merge from forwarding
        e.g. SLACK_BOT_TOKEN into sessions without a Slack target.
        """
        env = special_target_env([])
        for handler_cls in TARGET_HANDLER_TYPES:
            for key in handler_cls.container_env_keys:
                assert key in env
                assert env[key] is None

    def test_special_target_env_fills_slack_context(self):
        """An active Slack handler contributes the parsed thread context and
        the chat-channel marker — and since #407 keeps the token out: the
        connector on the host holds it, and a None seed is what blocks a .env
        file from forwarding it."""
        with patch.dict(os.environ, {"SLACK_BOT_TOKEN": "xoxb-test"}):
            _, handlers = partition_targets([SLACK_URL])
            env = special_target_env(handlers)
        assert env["SLACK_BOT_TOKEN"] is None
        assert env["LMER_CHAT_CHANNEL"] == "slack"
        assert env["LMER_SLACK_CHANNEL"] == "C0123ABCDEF"
        assert env["LMER_SLACK_THREAD_TS"] == "1700000000.123456"
        assert env["LMER_SLACK_PERMALINK"] == SLACK_URL

    def test_default_handler_refuses_repoless_cleanly(self):
        """A subclass that doesn't opt into repo-less must refuse with a
        clean message (no NotImplementedError) when its target is the only
        one outside a git checkout."""

        class MinimalTargets(TargetHandler):
            @classmethod
            def matches(cls, target):
                return False

        handler = MinimalTargets()
        assert handler.supports_repoless_session("chat") is False
        reason = handler.repoless_unsupported_reason("chat")
        assert "repository target" in reason
        assert "--repo-url" in reason
        assert "'chat'" in reason


# ---------------------------------------------------------------------------
# Credential + container-env contract tests (behavioral, through main())
#
# Contract under test
# -------------------
# (a) Slack target present + SLACK_BOT_TOKEN absent -> CLI exits non-zero with
#     a message naming both ".env" and "SLACK_BOT_TOKEN".
# (b) SLACK_BOT_TOKEN present -> forwarded into container env dict.
#     SLACK_APP_TOKEN forwarded if set; absence is NOT fatal.
# (c) Detected Slack target -> LMER_SLACK_CHANNEL, LMER_SLACK_THREAD_TS,
#     LMER_SLACK_PERMALINK injected into container env from parse_slack_permalink.
# (d) --show-env redaction (existing TOKEN|KEY|SECRET rule) masks both tokens.
# ---------------------------------------------------------------------------

# Minimal env for calling main(): provides only what's needed to reach the
# credential-check gate without triggering unrelated failures.  Tests supply
# SLACK_* on top as needed.  LMER_IMAGE bypasses image resolution so we don't
# need a real container runtime.  LMER_WORK_REPO satisfies the work-repo
# requirement so the test gets past unrelated early-exit gates.
_BASE_ENV = {
    "HOME": os.path.expanduser("~"),
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    "LMER_IMAGE": "lmer-test-image:latest",
    "LMER_WORK_REPO": "https://github.com/example/work-repo.git",
}

# Slack permalink constant (reuse from above)
_SLACK_URL = SLACK_URL  # https://myworkspace.slack.com/archives/C0123ABCDEF/p1700000000123456
_EXPECTED_CHANNEL = "C0123ABCDEF"
_EXPECTED_THREAD_TS = "1700000000.123456"


def _make_main_mocks(
    captured_env: dict | None = None, *, registry_dir=None, runtime_rc=0
):
    """Return a context-manager stack of patches sufficient to let main() run
    without a real container runtime.  Patches are applied in the caller via
    ``unittest.mock.patch`` calls so the test controls what is returned.

    ``captured_env`` — if provided, the mock for ``build_container_env`` stores
    the env dict that main() passes into it so tests can inspect the container
    env.
    """
    import tempfile
    from contextlib import ExitStack
    from unittest.mock import MagicMock, patch

    from lmer_cli.build import ImageReadiness

    from slack_chat import registry as _slack_registry

    stack = ExitStack()

    # --- session registry: point it at a throwaway dir so the on_session_start
    # / on_session_end hooks (issue #74) that fire on the real claude-runner
    # launch path never write to the host's ~/.lmer/slack-sessions during tests.
    _tmp_registry = registry_dir or stack.enter_context(tempfile.TemporaryDirectory())
    stack.enter_context(
        patch.object(_slack_registry, "REGISTRY_DIR", _tmp_registry)
    )

    # --- runtime / image ---
    stack.enter_context(
        patch("lmer_cli.cli.detect_runtime", return_value="podman")
    )
    stack.enter_context(
        patch(
            "lmer_cli.cli.ensure_image",
            return_value=ImageReadiness(available=True, materialized=False),
        )
    )
    stack.enter_context(
        patch(
            "lmer_cli.cli.ensure_addons",
            return_value=(True, []),
        )
    )
    stack.enter_context(
        patch("lmer_cli.cli.base_run_args", return_value=[])
    )

    # --- mounts (return empty lists so run[] stays clean) ---
    stack.enter_context(
        patch("lmer_cli.cli.build_global_mount", return_value=[])
    )
    stack.enter_context(
        patch("lmer_cli.cli.build_lmer_docs_mount", return_value=[])
    )
    stack.enter_context(
        patch("lmer_cli.cli.build_container_home_mounts", return_value=[])
    )
    stack.enter_context(
        patch(
            "lmer_cli.cli.build_user_mounts",
            return_value=([], False),
        )
    )
    stack.enter_context(
        patch("lmer_cli.cli.build_workspace_mount", return_value=[])
    )
    stack.enter_context(
        patch("lmer_cli.cli.build_checkout_mount", return_value=[])
    )
    stack.enter_context(
        patch("lmer_cli.cli.build_host_repo_ro_mount", return_value=[])
    )
    stack.enter_context(
        patch("lmer_cli.cli.build_host_uv_cache_mount", return_value=[])
    )
    # Clone cache (#112) is on by default and its resolver targets the REAL
    # ~/.lmer/clone-cache, which cmd_run mkdir()s — a MagicMock path makes
    # that a no-op so running main() here never writes the developer's home
    # (a stray ~/.lmer flips hooks/start.py's taskdef search chain, issue #80).
    stack.enter_context(
        patch("lmer_cli.cli.resolve_host_clone_cache_dir", return_value=MagicMock())
    )
    stack.enter_context(
        patch("lmer_cli.cli.build_clone_cache_mounts", return_value=([], []))
    )
    # The host-side cache updater forks a detached real process; never let a
    # test run spawn it (its child would resolve and write the REAL cache).
    stack.enter_context(
        patch("lmer_cli.cli._spawn_clone_cache_updater", return_value=None)
    )
    stack.enter_context(
        patch("lmer_cli.cli.build_external_taskdef_mounts", return_value=[])
    )
    stack.enter_context(
        patch("lmer_cli.cli.ensure_container_home", return_value="/tmp/fake-home")
    )
    stack.enter_context(
        patch("lmer_cli.cli._check_ssh_setup", return_value=None)
    )

    # --- repo resolution (returns a placeholder so Slack-only path is ok) ---
    stack.enter_context(
        patch(
            "lmer_cli.cli.resolve.normalize_repo_url",
            return_value=("https://github.com/owner/repo.git", None),
        )
    )

    # --- build_container_env: optionally capture what the CLI hands in.
    # A real (empty) ContainerEnv is returned rather than a stub so the CLI's
    # .args / .subprocess_env() / .cleanup() calls exercise the real contract.
    from lmer_cli.runtime import ContainerEnv

    if captured_env is not None:

        def _capture_container_env(env):
            captured_env.update(env)
            return ContainerEnv()

        stack.enter_context(
            patch("lmer_cli.cli.build_container_env", side_effect=_capture_container_env)
        )
    else:
        stack.enter_context(
            patch("lmer_cli.cli.build_container_env", return_value=ContainerEnv())
        )

    # --- subprocess.call: prevent actually launching a container ---
    stack.enter_context(
        patch("lmer_cli.cli.subprocess.call", return_value=runtime_rc)
    )
    # --- the launch is create, then follow (#444): a faked create writes no
    # cidfile and starts nothing, so the follow is faked too ---
    for reader in ("lmer_cli.cli.read_container_id",
                   "lmer_cli.container_follow.read_container_id"):
        stack.enter_context(patch(reader, return_value="fake-container"))
    stack.enter_context(patch("lmer_cli.cli.follow_container", return_value=0))
    stack.enter_context(patch("lmer_cli.cli.remove_container"))

    return stack


# ---------------------------------------------------------------------------
# (a) Slack target + no SLACK_BOT_TOKEN → fast-fail, non-zero, message names
#     both ".env" and "SLACK_BOT_TOKEN"
# ---------------------------------------------------------------------------


class TestSlackCredentialFastFail:
    """Case (a): SLACK_BOT_TOKEN absent with a Slack target -> CLI fails fast."""

    def test_exits_nonzero_when_bot_token_absent(self, capsys):
        """main() must return non-zero when a Slack URL is given but
        SLACK_BOT_TOKEN is not in the environment."""
        with patch.dict(os.environ, _BASE_ENV, clear=True):
            with _make_main_mocks():
                from lmer_cli.cli import main

                rc = main(["--no-task", "--exec", "true", _SLACK_URL])

        assert rc != 0, (
            "Expected non-zero exit when SLACK_BOT_TOKEN is absent and a Slack "
            f"URL is in targets; got rc={rc}"
        )

    def test_error_message_names_slack_bot_token(self, capsys):
        """The error output must mention SLACK_BOT_TOKEN by name."""
        with patch.dict(os.environ, _BASE_ENV, clear=True):
            with _make_main_mocks():
                from lmer_cli.cli import main

                main(["--no-task", "--exec", "true", _SLACK_URL])

        captured = capsys.readouterr()
        combined = captured.out + captured.err
        assert "SLACK_BOT_TOKEN" in combined, (
            f"Expected 'SLACK_BOT_TOKEN' in CLI output; got: {combined!r}"
        )

    def test_error_message_names_dotenv_file(self, capsys):
        """The error output must tell the user to set the token in .env."""
        with patch.dict(os.environ, _BASE_ENV, clear=True):
            with _make_main_mocks():
                from lmer_cli.cli import main

                main(["--no-task", "--exec", "true", _SLACK_URL])

        captured = capsys.readouterr()
        combined = captured.out + captured.err
        assert ".env" in combined, (
            f"Expected '.env' in CLI output to guide the user; got: {combined!r}"
        )

    def test_no_container_launch_when_bot_token_absent(self, capsys):
        """subprocess.call must NOT be invoked when SLACK_BOT_TOKEN is absent."""
        from unittest.mock import patch as mpatch

        call_spy = []
        with patch.dict(os.environ, _BASE_ENV, clear=True):
            with _make_main_mocks():
                with mpatch(
                    "lmer_cli.cli.subprocess.call",
                    side_effect=lambda *a, **k: call_spy.append(a) or 0,
                ):
                    from lmer_cli.cli import main

                    rc = main(["--no-task", "--exec", "true", _SLACK_URL])

        assert rc != 0 or call_spy == [], (
            "CLI must either exit non-zero OR skip subprocess.call when "
            "SLACK_BOT_TOKEN is absent; container was launched unexpectedly."
        )


# ---------------------------------------------------------------------------
# (b) SLACK_BOT_TOKEN present -> forwarded into container env;
#     SLACK_APP_TOKEN optional (absence not fatal)
# ---------------------------------------------------------------------------


class TestSlackTokenContainerEnv:
    """Case (b), inverted by #407: the Slack tokens stay on the host.

    The connector that carries the thread runs in the host ``lmer`` process
    (:mod:`slack_chat.connector`), so the container needs no Slack credential;
    both tokens are seeded ``None`` so a ``.env`` file cannot forward them
    either. The thread context and the chat-channel marker still travel.
    """

    def test_bot_token_stays_out_of_the_container_env(self):
        env_in = {**_BASE_ENV, "SLACK_BOT_TOKEN": "xoxb-test-bot-token"}
        captured = {}
        with patch.dict(os.environ, env_in, clear=True):
            with _make_main_mocks(captured_env=captured):
                from lmer_cli.cli import main

                main(["--no-task", "--exec", "true", _SLACK_URL])

        assert captured.get("SLACK_BOT_TOKEN") is None, (
            "the Slack bot token reached the container env — the connector on "
            "the host is its only holder since #407"
        )
        assert captured["LMER_CHAT_CHANNEL"] == "slack"
        assert captured["LMER_SLACK_CHANNEL"]
        # A chat-thread target implies the control plane, with a host-minted
        # token. Only its digest crosses: the harness can read the container's
        # initial environment, and the control credential is what stamps a
        # record's channel (#407 §3.2).
        assert captured["LMER_FASTAPI"] == "1"
        assert captured.get("LMER_FASTAPI_TOKEN") is None
        assert len(captured["LMER_FASTAPI_TOKEN_SHA256"]) == 64

    def test_app_token_stays_out_of_the_container_env_too(self):
        env_in = {
            **_BASE_ENV,
            "SLACK_BOT_TOKEN": "xoxb-test-bot-token",
            "SLACK_APP_TOKEN": "xapp-test-app-token",
        }
        captured = {}
        with patch.dict(os.environ, env_in, clear=True):
            with _make_main_mocks(captured_env=captured):
                from lmer_cli.cli import main

                main(["--no-task", "--exec", "true", _SLACK_URL])

        assert captured.get("SLACK_APP_TOKEN") is None

    def test_absence_of_app_token_is_not_fatal(self, capsys):
        """main() must succeed (rc == 0) when SLACK_BOT_TOKEN is set but
        SLACK_APP_TOKEN is absent — SLACK_APP_TOKEN is optional."""
        env_in = {**_BASE_ENV, "SLACK_BOT_TOKEN": "xoxb-test-bot-token"}
        with patch.dict(os.environ, env_in, clear=True):
            with _make_main_mocks():
                from lmer_cli.cli import main

                rc = main(["--no-task", "--exec", "true", _SLACK_URL])

        assert rc == 0, (
            "main() must not fail when SLACK_APP_TOKEN is absent and "
            f"SLACK_BOT_TOKEN is set; rc={rc}"
        )

    def test_app_token_absent_means_key_absent_or_none_in_env(self):
        """When SLACK_APP_TOKEN is not in host env, it must not appear in the
        container env dict with a non-None value (key may be absent or None)."""
        env_in = {**_BASE_ENV, "SLACK_BOT_TOKEN": "xoxb-test-bot-token"}
        captured = {}
        with patch.dict(os.environ, env_in, clear=True):
            with _make_main_mocks(captured_env=captured):
                from lmer_cli.cli import main

                main(["--no-task", "--exec", "true", _SLACK_URL])

        app_token_val = captured.get("SLACK_APP_TOKEN")
        assert app_token_val is None, (
            "SLACK_APP_TOKEN must not appear with a non-None value in container "
            f"env when the host env lacks it; got: {app_token_val!r}"
        )


# ---------------------------------------------------------------------------
# (c) Detected Slack target -> LMER_SLACK_CHANNEL, LMER_SLACK_THREAD_TS,
#     LMER_SLACK_PERMALINK set in container env from parse_slack_permalink
# ---------------------------------------------------------------------------


class TestSlackPermalinkContainerEnv:
    """Case (c): Slack permalink parsed and injected into container env."""

    def _run_with_slack(self):
        """Helper: run main() with SLACK_BOT_TOKEN set, return captured env."""
        env_in = {**_BASE_ENV, "SLACK_BOT_TOKEN": "xoxb-test-bot-token"}
        captured: dict = {}
        with patch.dict(os.environ, env_in, clear=True):
            with _make_main_mocks(captured_env=captured):
                from lmer_cli.cli import main

                main(["--no-task", "--exec", "true", _SLACK_URL])
        return captured

    def test_lmer_slack_channel_in_container_env(self):
        """LMER_SLACK_CHANNEL must be set to the channel ID parsed from the URL."""
        captured = self._run_with_slack()
        assert "LMER_SLACK_CHANNEL" in captured, (
            "LMER_SLACK_CHANNEL missing from container env; "
            f"keys: {sorted(captured.keys())}"
        )
        assert captured["LMER_SLACK_CHANNEL"] == _EXPECTED_CHANNEL, (
            f"Expected channel {_EXPECTED_CHANNEL!r}, "
            f"got {captured.get('LMER_SLACK_CHANNEL')!r}"
        )

    def test_lmer_slack_thread_ts_in_container_env(self):
        """LMER_SLACK_THREAD_TS must be the dotted timestamp from the URL."""
        captured = self._run_with_slack()
        assert "LMER_SLACK_THREAD_TS" in captured, (
            "LMER_SLACK_THREAD_TS missing from container env; "
            f"keys: {sorted(captured.keys())}"
        )
        assert captured["LMER_SLACK_THREAD_TS"] == _EXPECTED_THREAD_TS, (
            f"Expected ts {_EXPECTED_THREAD_TS!r}, "
            f"got {captured.get('LMER_SLACK_THREAD_TS')!r}"
        )

    def test_lmer_slack_permalink_in_container_env(self):
        """LMER_SLACK_PERMALINK must be the original Slack URL."""
        captured = self._run_with_slack()
        assert "LMER_SLACK_PERMALINK" in captured, (
            "LMER_SLACK_PERMALINK missing from container env; "
            f"keys: {sorted(captured.keys())}"
        )
        assert captured["LMER_SLACK_PERMALINK"] == _SLACK_URL, (
            f"Expected permalink {_SLACK_URL!r}, "
            f"got {captured.get('LMER_SLACK_PERMALINK')!r}"
        )

    def test_slack_env_vars_absent_when_no_slack_target(self):
        """LMER_SLACK_* keys must not appear (or be None) when no Slack URL is
        given — they should only be injected when a Slack thread is targeted."""
        env_in = {**_BASE_ENV}
        captured: dict = {}
        with patch.dict(os.environ, env_in, clear=True):
            with _make_main_mocks(captured_env=captured):
                from lmer_cli.cli import main

                main(["--no-task", "--exec", "true", REPO_URL])

        for key in ("LMER_SLACK_CHANNEL", "LMER_SLACK_THREAD_TS", "LMER_SLACK_PERMALINK"):
            val = captured.get(key)
            assert val is None, (
                f"{key} must be absent or None in container env when no Slack "
                f"URL is given; got {val!r}"
            )


# ---------------------------------------------------------------------------
# (d) --show-env redaction: TOKEN|KEY|SECRET pattern masks Slack tokens
# ---------------------------------------------------------------------------


class TestSlackTokenRedaction:
    """Case (d): _redact_env_value masks SLACK_BOT_TOKEN and SLACK_APP_TOKEN."""

    def test_bot_token_is_redacted(self):
        """SLACK_BOT_TOKEN value must be masked by _redact_env_value (TOKEN pattern)."""
        from lmer_cli.cli import _redact_env_value

        result = _redact_env_value("SLACK_BOT_TOKEN", "xoxb-abc123def456")
        assert "xoxb-abc123def456" not in result, (
            f"SLACK_BOT_TOKEN value must be redacted; got {result!r}"
        )
        assert result.endswith("***"), (
            f"Redacted value must end with '***'; got {result!r}"
        )

    def test_app_token_is_redacted(self):
        """SLACK_APP_TOKEN value must be masked by _redact_env_value (TOKEN pattern)."""
        from lmer_cli.cli import _redact_env_value

        result = _redact_env_value("SLACK_APP_TOKEN", "xapp-abc123def456")
        assert "xapp-abc123def456" not in result, (
            f"SLACK_APP_TOKEN value must be redacted; got {result!r}"
        )
        assert result.endswith("***"), (
            f"Redacted value must end with '***'; got {result!r}"
        )

    def test_bot_token_shows_prefix_hint(self):
        """SLACK_BOT_TOKEN redaction shows the first 4 chars as a hint (>4 char value)."""
        from lmer_cli.cli import _redact_env_value

        result = _redact_env_value("SLACK_BOT_TOKEN", "xoxb-abc123def456")
        assert result.startswith("xoxb"), (
            f"Expected first 4 chars 'xoxb' as hint; got {result!r}"
        )

    def test_app_token_shows_prefix_hint(self):
        """SLACK_APP_TOKEN redaction shows the first 4 chars as a hint (>4 char value)."""
        from lmer_cli.cli import _redact_env_value

        result = _redact_env_value("SLACK_APP_TOKEN", "xapp-abc123def456")
        assert result.startswith("xapp"), (
            f"Expected first 4 chars 'xapp' as hint; got {result!r}"
        )

    def test_short_bot_token_fully_masked(self):
        """A very short SLACK_BOT_TOKEN (<=4 chars) is fully replaced with '***'."""
        from lmer_cli.cli import _redact_env_value

        result = _redact_env_value("SLACK_BOT_TOKEN", "abc")
        assert result == "***", (
            f"Short token must be fully masked as '***'; got {result!r}"
        )


# ---------------------------------------------------------------------------
# (e) Slack-only target without an inferrable repo -> repo-less session
#     ("providing just a slack thread as a target should work")
# ---------------------------------------------------------------------------


def _run_main_repoless(
    argv, captured_env=None, resolve_fails=True, runtime_rc=0, extra_env=None
):
    """Run main() with the standard mock stack; optionally make repo
    resolution raise ResolveError (simulating a non-git cwd)."""
    from lmer_cli import resolve as resolve_mod

    env_in = {
        **_BASE_ENV,
        "SLACK_BOT_TOKEN": "xoxb-test-bot-token",
        **(extra_env or {}),
    }
    with patch.dict(os.environ, env_in, clear=True):
        with _make_main_mocks(captured_env=captured_env, runtime_rc=runtime_rc):
            ctx = (
                patch(
                    "lmer_cli.cli.resolve.normalize_repo_url",
                    side_effect=resolve_mod.ResolveError(
                        "No <target> provided and could not infer git "
                        "origin from current directory"
                    ),
                )
                if resolve_fails
                else nullcontext()
            )
            with ctx:
                from lmer_cli.cli import main

                return main(argv)


class TestCiBaselineLaunchWiring:
    """#452: the host resolves the toggle's ladder for this launch and the
    container receives that one value, whatever the bare variable says."""

    def test_task_tier_reaches_the_container_as_the_resolved_value(self):
        captured: dict = {}
        assert _run_main_repoless(
            ["chat", _SLACK_URL], captured_env=captured,
            extra_env={"LMER_CHAT_GATE_CI_BASELINE": "yes"},
        ) == 0
        assert captured["LMER_GATE_CI_BASELINE"] == "1"

    def test_specific_off_overrides_a_general_on(self):
        captured: dict = {}
        assert _run_main_repoless(
            ["chat", _SLACK_URL], captured_env=captured,
            extra_env={"LMER_GATE_CI_BASELINE": "1",
                       "LMER_CHAT_GATE_CI_BASELINE": "0"},
        ) == 0
        assert captured["LMER_GATE_CI_BASELINE"] == "0"

    def test_unset_is_off(self):
        captured: dict = {}
        assert _run_main_repoless(["chat", _SLACK_URL], captured_env=captured) == 0
        assert captured["LMER_GATE_CI_BASELINE"] == "0"


class TestGpuLaunchWiring:
    """The effective grant controls both the marker and runtime-failure posture."""

    def test_granted_value_is_forwarded_as_the_container_marker(self):
        from lmer_cli.runtime import GPUGrant

        captured: dict = {}
        grant = GPUGrant("0,1", "LMER_GPU", ("--device", "nvidia.com/gpu=0"))
        with patch("lmer_cli.cli.gpu_grant_plan", return_value=grant):
            assert _run_main_repoless(["chat", _SLACK_URL], captured_env=captured) == 0
        assert captured["LMER_GPU_GRANTED"] == "0,1"

    def test_disabled_plan_blocks_an_ambient_marker(self):
        from lmer_cli.runtime import GPUGrant

        captured: dict = {}
        with patch("lmer_cli.cli.gpu_grant_plan", return_value=GPUGrant(None, "default")):
            assert _run_main_repoless(
                ["chat", _SLACK_URL],
                captured_env=captured,
                extra_env={"LMER_GPU_GRANTED": "all"},
            ) == 0
        assert captured["LMER_GPU_GRANTED"] is None

    def test_runtime_start_rejection_is_not_retried_without_gpu(self, capsys):
        from lmer_cli.runtime import GPUGrant

        grant = GPUGrant("all", "LMER_GPU", ("--device", "nvidia.com/gpu=all"))
        with patch("lmer_cli.cli.gpu_grant_plan", return_value=grant):
            rc = _run_main_repoless(["chat", _SLACK_URL], runtime_rc=125)
        assert rc == 125
        out = capsys.readouterr().out
        assert "will not retry without the requested GPU" in out
        assert "NVIDIA driver and Container Toolkit" in out
        assert "CDI specification" in out


class TestSlackOnlyNoRepo:
    """A Slack thread permalink as the sole target must start a repo-less
    session when no git origin can be inferred from cwd, instead of failing
    with 'No <target> provided'."""

    def _run_main(self, argv, captured_env=None, resolve_fails=True):
        return _run_main_repoless(argv, captured_env, resolve_fails)

    def test_slack_only_target_succeeds_without_repo(self):
        """main() must return 0 for `lmer chat <slack-url>` from a non-git cwd."""
        rc = self._run_main(["chat", _SLACK_URL])
        assert rc == 0, (
            "Slack-only target with no inferrable git origin must start a "
            f"repo-less session, not fail; rc={rc}"
        )

    def test_slack_only_no_repo_sets_lmer_no_repo(self):
        """Container env must carry LMER_NO_REPO=1 in the repo-less case."""
        captured: dict = {}
        self._run_main(["chat", _SLACK_URL], captured_env=captured)
        assert captured.get("LMER_NO_REPO") == "1", (
            "LMER_NO_REPO must be '1' for a Slack-only repo-less session; "
            f"got {captured.get('LMER_NO_REPO')!r}"
        )

    def test_slack_only_no_repo_leaves_repo_url_unset(self):
        """LMER_REPO_URL must be None/absent in the repo-less case."""
        captured: dict = {}
        self._run_main(["chat", _SLACK_URL], captured_env=captured)
        assert captured.get("LMER_REPO_URL") is None, (
            "LMER_REPO_URL must be unset for a repo-less session; "
            f"got {captured.get('LMER_REPO_URL')!r}"
        )

    def test_slack_only_no_repo_still_sets_slack_env(self):
        """Slack channel/thread env injection must still happen without a repo."""
        captured: dict = {}
        self._run_main(["chat", _SLACK_URL], captured_env=captured)
        assert captured.get("LMER_SLACK_CHANNEL") == _EXPECTED_CHANNEL
        assert captured.get("LMER_SLACK_THREAD_TS") == _EXPECTED_THREAD_TS
        assert captured.get("LMER_SLACK_PERMALINK") == _SLACK_URL

    def test_slack_only_with_inferrable_repo_keeps_repo(self):
        """When cwd inference succeeds, the session keeps the inferred repo
        and LMER_NO_REPO stays unset."""
        captured: dict = {}
        self._run_main(
            ["chat", _SLACK_URL], captured_env=captured, resolve_fails=False
        )
        assert captured.get("LMER_REPO_URL"), (
            "Inferred repo URL must be used when cwd is a git repository"
        )
        assert captured.get("LMER_NO_REPO") is None, (
            "LMER_NO_REPO must stay unset when a repo was inferred; "
            f"got {captured.get('LMER_NO_REPO')!r}"
        )

    def test_normal_target_resolve_failure_still_fatal(self):
        """A failing resolve with a NORMAL target present must still exit
        non-zero — the repo-less path applies only to Slack-only targets."""
        rc = self._run_main(["chat", "./not-a-repo", _SLACK_URL])
        assert rc != 0, (
            "ResolveError with a normal target present must remain fatal; "
            f"rc={rc}"
        )

    def test_non_chat_task_slack_only_still_fatal(self, capsys):
        """The repo-less fallback is gated to the chat task: any other task
        with a Slack-only target and no inferrable repo must fail fast with
        an error naming the chat-only constraint."""
        rc = self._run_main(["review", _SLACK_URL])
        assert rc != 0, (
            "Slack-only target must remain fatal for non-chat tasks; "
            f"rc={rc}"
        )
        cap = capsys.readouterr()
        combined = cap.out + cap.err
        assert "chat" in combined, (
            f"Error message should point at the chat-only constraint; got: {combined!r}"
        )

    def test_non_chat_task_slack_only_does_not_set_no_repo(self):
        """No container launch / no LMER_NO_REPO for a non-chat repo-less
        attempt."""
        captured: dict = {}
        self._run_main(["develop", _SLACK_URL], captured_env=captured)
        assert captured.get("LMER_NO_REPO") is None, (
            "LMER_NO_REPO must not be set for non-chat tasks; "
            f"got {captured.get('LMER_NO_REPO')!r}"
        )


# ---------------------------------------------------------------------------
# (f) Multi-type repo-less agreement: when several special target types are
#     claimed and no repo target is given, every handler must support a
#     repo-less session for the task — one refusing handler vetoes it.
# ---------------------------------------------------------------------------


class _DummyNoRepolessTargets(TargetHandler):
    """Test-only second target type that never supports repo-less."""

    @classmethod
    def matches(cls, target):
        return target.startswith("dummy://")


class _DummyRepolessChatTargets(TargetHandler):
    """Test-only second target type that allows repo-less chat sessions."""

    repoless_task_ids = frozenset({"chat"})

    @classmethod
    def matches(cls, target):
        return target.startswith("dummy://")

    def repoless_start_message(self):
        return "dummy repo-less session"


class TestMultiTypeRepolessAgreement:
    """Repo-less sessions require agreement from every claimed handler."""

    _DUMMY_URL = "dummy://some-thing"

    def test_refusing_handler_vetoes_repoless(self, capsys):
        """A second type that doesn't support repo-less makes the mixed
        special-only invocation fail fast with its refusal reason."""
        registry = (SlackThreadTargets, _DummyNoRepolessTargets)
        with patch.object(targets_mod, "TARGET_HANDLER_TYPES", registry):
            rc = _run_main_repoless(["chat", _SLACK_URL, self._DUMMY_URL])
        assert rc != 0, (
            f"A refusing handler must veto the repo-less session; rc={rc}"
        )
        cap = capsys.readouterr()
        combined = cap.out + cap.err
        assert "repository target" in combined, (
            f"Error should carry the refusing handler's reason; got: {combined!r}"
        )

    def test_all_supporting_handlers_allow_repoless(self):
        """When every claimed handler supports repo-less for the task, the
        session starts repo-less exactly as in the single-type case."""
        registry = (SlackThreadTargets, _DummyRepolessChatTargets)
        captured: dict = {}
        with patch.object(targets_mod, "TARGET_HANDLER_TYPES", registry):
            rc = _run_main_repoless(
                ["chat", _SLACK_URL, self._DUMMY_URL], captured_env=captured
            )
        assert rc == 0, f"All-supporting handlers must allow repo-less; rc={rc}"
        assert captured.get("LMER_NO_REPO") == "1"


# ---------------------------------------------------------------------------
# (g) Slack-session registration: a real `lmer chat <slack-url>` session
#     announces its thread attachment via the SlackThreadTargets lifecycle
#     hooks so the listener won't connect a second lmer to the same thread
#     (issue #74). One-shot --exec/--no-task invocations are not interactive
#     sessions and must NOT register.
# ---------------------------------------------------------------------------


class TestSlackSessionRegistration:
    """The host-side lmer process registers/deregisters its Slack-thread
    attachment around the container launch on the real session path only."""

    def _run(self, argv, reg, dereg, *, resolve_fails=True):
        """Run main() through the standard mock stack with the registry's
        register/deregister patched to spies. ``resolve_fails`` triggers the
        repo-less path (Slack URL as the sole target), matching the proven
        ``_run_main_repoless`` shape that reaches the launch."""
        from unittest.mock import patch as mpatch

        from lmer_cli import resolve as resolve_mod

        env_in = {**_BASE_ENV, "SLACK_BOT_TOKEN": "xoxb-test-bot-token"}
        with patch.dict(os.environ, env_in, clear=True):
            with _make_main_mocks():
                resolve_ctx = (
                    mpatch(
                        "lmer_cli.cli.resolve.normalize_repo_url",
                        side_effect=resolve_mod.ResolveError("no git origin"),
                    )
                    if resolve_fails
                    else nullcontext()
                )
                with resolve_ctx, mpatch(
                    "lmer_cli.targets.ConnectorProcess.start", lambda owner: reg(owner.key.conversation, owner.key.root)
                ), mpatch("lmer_cli.targets.ConnectorProcess.stop", lambda owner: dereg(owner.key.conversation, owner.key.root)):
                    from lmer_cli.cli import main

                    return main(argv)

    def test_chat_session_registers_with_parsed_channel_and_thread(self):
        """`lmer chat <slack-url>` (claude-runner path) registers the parsed
        channel/thread_ts before launch."""
        from unittest.mock import MagicMock

        reg, dereg = MagicMock(), MagicMock()
        rc = self._run(["chat", _SLACK_URL], reg, dereg)

        assert rc == 0, f"expected the runner path to reach launch; rc={rc}"
        reg.assert_called_once()
        assert reg.call_args.args[0] == _EXPECTED_CHANNEL
        assert reg.call_args.args[1] == _EXPECTED_THREAD_TS

    def test_chat_session_deregisters_after_launch(self):
        """The attachment is cleared when the session process exits (finally),
        so a thread is reconnectable after its session ends."""
        from unittest.mock import MagicMock

        reg, dereg = MagicMock(), MagicMock()
        self._run(["chat", _SLACK_URL], reg, dereg)

        dereg.assert_called_once()
        assert dereg.call_args.args[0] == _EXPECTED_CHANNEL
        assert dereg.call_args.args[1] == _EXPECTED_THREAD_TS

    def test_exec_oneshot_does_not_register(self):
        """A `--no-task --exec` one-shot is not an interactive session and must
        not announce a thread attachment."""
        from unittest.mock import MagicMock

        reg, dereg = MagicMock(), MagicMock()
        # --no-task takes the non-runner path; default repo resolution is fine.
        rc = self._run(
            ["--no-task", "--exec", "true", _SLACK_URL],
            reg,
            dereg,
            resolve_fails=False,
        )

        assert rc == 0
        reg.assert_not_called()
        dereg.assert_not_called()


@pytest.mark.xdist_group(XDIST_GROUP)
@pytest.mark.parametrize("channel", ["slack", "matrix"])
@pytest.mark.parametrize("supplied_control", [False, True])
@pytest.mark.parametrize("session_kind", ["worker", "assistant"])
def test_chat_launch_starts_connector_with_digest_only_container(
    tmp_path, monkeypatch, channel, supplied_control, session_kind,
):
    """Real CLI → target → connector → HTTP bus, starting the bus at launch."""
    import json
    import time
    from types import SimpleNamespace
    from lmer_cli import cli, supervisor, connector_process, thread_access
    from lmer_cli.connector_ownership import ThreadKey
    from lmer_cli.threads import parse_thread
    from tests.connector_fakes import ChildHarness
    from tests.timing_budgets import JOIN, LINK, child_bounds
    from tests.test_connector_process import wait_for
    from tests.test_platform_thread_connectors import FakeSlack, FakeMatrix
    from ask_channel.bus import BusClient, Endpoint

    target = SLACK_URL if channel == "slack" else "https://matrix.to/#/!room:example.org/$root_event_id"
    ref = parse_thread(target)
    holder = SimpleNamespace(endpoint=Endpoint("http://not-started", "placeholder"))
    harness = ChildHarness(tmp_path / "connector-child", channel, holder)
    harness.key = ThreadKey(channel, *ref.registry_key())
    harness.link = target
    original_init = connector_process.ConnectorProcess.__init__
    owners = []
    def construct(owner, *args, **kwargs):
        kwargs["runner"] = harness.runner
        original_init(owner, *args, **kwargs)
        owners.append(owner)
    monkeypatch.setattr(connector_process.ConnectorProcess, "__init__", construct)
    monkeypatch.setattr(thread_access, "_slack_client", lambda *args: FakeSlack())
    monkeypatch.setattr(thread_access, "_matrix_client", lambda *args: FakeMatrix())
    monkeypatch.setattr(cli, "lmer_state_dir", lambda: tmp_path / "lmer-state")
    captured = {}
    env_in = {**_BASE_ENV, **{key: value for key, value in harness.environment().items()
                            if key.startswith(("CONNECTOR_FIXTURE_", "LMER_MATRIX_", "LMER_CHAT_ATTACH_"))
                            # Every fixture bound, so a new one reaches the real child too.
                            or key in {"SLACK_BOT_TOKEN", "LMER_SLACK_POLL_SECONDS", *child_bounds()}},
              "LMER_SESSION_KIND": session_kind}
    env_in.pop("LMER_SUPERVISOR_URL", None)
    env_in.pop("LMER_FASTAPI_TOKEN", None)
    if supplied_control:
        env_in["LMER_FASTAPI_TOKEN"] = "host-control-fixture"
    log = None
    servers = []
    def launch(*args, **kwargs):
        nonlocal log
        assert captured["LMER_SESSION_KIND"] == session_kind
        log = supervisor._open_comms_log(str(tmp_path), captured)
        assert captured["LMER_FASTAPI_TOKEN"] is None
        assert captured["SLACK_BOT_TOKEN"] is None
        assert captured["LMER_MATRIX_ACCESS_TOKEN"] is None
        app = supervisor._build_fastapi_app(
            supervisor.OutputBuffer(), len, "", comms=log,
            agent_token="agent-fixture", token_hash=captured["LMER_FASTAPI_TOKEN_SHA256"],
        )
        servers.append(supervisor._start_fastapi_server(app, "127.0.0.1", int(captured["LMER_FASTAPI_PORT"])))
        client = BusClient(Endpoint(f"http://127.0.0.1:{captured['LMER_FASTAPI_PORT']}", "agent-fixture"))
        assert client.wait_ready(budget=LINK, interval=.01)
        outgoing = client.post("message", "outbound seam")["message"]
        assert outgoing["source"]["channel"] == ("uber-lmer" if session_kind == "assistant" else "agent")
        wait_for(lambda: any("outbound seam" in item["text"] for item in harness.events()), harness)
        wait_for(lambda: any(item.text.startswith("[replay notice]") for item in log.read_since(0)[0]), harness)
        with (harness.root / "events.jsonl").open("a") as stream:
            stream.write(json.dumps({"ref": f"{time.time():.6f}" if channel == "slack" else "$human-live",
                                     "sender": "U1" if channel == "slack" else "@operator:example.org",
                                     "text": "inbound seam"}) + "\n")
        wait_for(lambda: any(item.text == "inbound seam" for item in log.read_since(0)[0]), harness)
        record = next(item for item in log.read_since(0)[0] if item.text == "inbound seam")
        assert record.source.channel == channel
        return 0
    try:
        with patch.dict(os.environ, env_in, clear=True), _make_main_mocks(
            captured, registry_dir=str(tmp_path / "claims"),
        ):
            with patch("lmer_cli.cli.subprocess.call", side_effect=launch):
                assert cli.main(["chat", target]) == 0
    finally:
        for owner in owners:
            owner.stop()
        harness.close()
        for thread, shutdown in servers:
            shutdown()
            thread.join(timeout=JOIN)
            assert not thread.is_alive()
        if log is not None:
            log.close()
    assert all(child.returncode is not None for child in harness.children)
