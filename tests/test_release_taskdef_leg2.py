"""Tests for the leg-2 (ship) body of the `release` taskdef.

`taskdef/release-leg2.jinja2` is included by the release spine under its
"## Leg 2 — ship" heading. This module covers what the body owns:

  - the idempotent step ladder keyed on the recorded merge SHA: record the
    merge SHA with the version re-read at that SHA, preconditions as
    receipts, the SSH-signed tag at exactly the merge SHA, GitHub `main`
    then the GitHub tag, the Actions poll, the GitLab tag last
  - every hard stop: version mismatch at the merge SHA, GitHub `main`
    divergence (documented remediation, never a force-push), a tag pointing
    anywhere but the recorded SHA (never re-point/re-sign/delete), a red
    Actions run (fail loudly with the run URL), a rejected push (credential
    requirement, no fallback path)
  - convergence on re-entry: skip rules for current refs and green runs,
    and workflow re-dispatch via the API instead of re-tagging
  - the consumption contract: gate-push with the frozen `--tag`/`--remote`
    flags, the provisioned signing key, the frozen `work release record`
    verbs — never home-grown replacements
  - command hygiene: no rendered tag or push command carries a force flag

Rendering conventions mirror tests/test_release_taskdef.py: builtin tier
pinned to this checkout, LMER_* env stripped per test.
"""
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from hooks.start import render_taskdef_template
from tests.conftest import strip_lmer_env
from tests.test_release_askpass import ASKPASS

REPO_TASKDEF = Path(__file__).parent.parent / "taskdef"
INSTRUCTIONS = REPO_TASKDEF / "release" / "instructions.txt"
LEG2_PARTIAL = REPO_TASKDEF / "release-leg2.jinja2"
ASKPASS_CONTAINER_PATH = f"/Agents/global/bin/{ASKPASS.name}"

# The leg-2 step ladder, in the only order it may render in.
STEP_HEADINGS = (
    "### Step 1 — `leg2-record-merge` — record the merge SHA",
    "### Step 2 — `leg2-preconditions` — preconditions, each a receipt",
    "### Step 3 — `leg2-create-tag` — the SSH-signed tag, at exactly the "
    "merge SHA",
    "### Step 4 — `leg2-push-github-main` / `leg2-push-github-tag` — "
    "GitHub: `main` first, THEN the tag",
    "### Step 5 — `leg2-poll-actions` — the GitHub Actions release run",
    "### Step 6 — `leg2-push-gitlab-tag` — the GitLab tag, LAST",
    "### Step 7 — `leg2-dep-refresh` — open the next cycle's dependency "
    "refresh",
    "### Step 8 — receipts complete, run complete",
    "### The idempotency ladder (re-entry map)",
)


@pytest.fixture(autouse=True)
def _clean_lmer_env(monkeypatch):
    """Strip LMER_* env vars so each test builds its own config."""
    strip_lmer_env(monkeypatch)


@pytest.fixture(autouse=True)
def _repo_builtin_root(monkeypatch):
    """Pin the builtin tier to this checkout's taskdef/ — the tests must
    exercise the templates under development, not a container mount."""
    monkeypatch.setattr(
        "hooks.start.builtin_taskdef_root", lambda: REPO_TASKDEF
    )
    monkeypatch.setenv("LMER_TASKDEF_ROOT", str(REPO_TASKDEF))


def _render(work_mode="finish"):
    return render_taskdef_template(
        INSTRUCTIONS,
        {
            "work_mode": work_mode,
            "run_state_brief": "",
            "instructions_file": str(INSTRUCTIONS),
        },
    )


def _leg2(out=None):
    """Slice the rendered leg-2 section out of the full document.

    The spine owns the H2 heading; the partial body runs from there to the
    next spine section."""
    if out is None:
        out = _render()
    start = out.index("## Leg 2 — ship")
    end = out.index("## Resuming an in-progress release")
    assert start < end
    return out[start:end]


def _squash(text):
    """Collapse whitespace so prose assertions survive line wrapping."""
    return " ".join(text.split())


def _command_spans(text):
    """Extract every command-bearing code region: fenced blocks first, then
    inline backtick spans from the remaining prose."""
    fence_re = re.compile(r"```[^\n]*\n(.*?)```", re.S)
    fences = fence_re.findall(text)
    prose = fence_re.sub("", text)
    inline = re.findall(r"`([^`\n]+)`", prose)
    return fences + inline


class TestLeg2StepLadder:
    """The rendered ladder: presence, order, and the frozen push ordering."""

    def test_body_is_authored_and_fully_rendered(self):
        assert LEG2_PARTIAL.exists()
        out = _render()
        assert "{%" not in out and "{{" not in out
        leg2 = _leg2(out)
        # A one-line placeholder cannot satisfy the ladder.
        assert "authored by taskdef.leg2 task" not in leg2
        for heading in STEP_HEADINGS:
            assert heading in leg2, heading

    def test_steps_render_in_order(self):
        leg2 = _leg2()
        positions = [leg2.index(h) for h in STEP_HEADINGS]
        assert positions == sorted(positions)

    def test_github_main_then_tag_then_gitlab_last(self):
        """The frozen push ordering: GitHub `main`, the GitHub tag, the
        Actions run, and only then the GitLab tag."""
        leg2 = _leg2()
        order = [
            "work release record receipt github-main-push",
            "work release record receipt github-tag-push",
            "work release record receipt actions-run",
            "work release record receipt gitlab-tag-push",
        ]
        positions = [leg2.index(item) for item in order]
        assert positions == sorted(positions)
        squashed = _squash(leg2)
        assert "GitHub: `main` first, THEN the tag" in squashed
        assert "`main` must land before the trigger fires" in squashed
        assert "Only after the GitHub run is green" in squashed
        assert "Public-before-internal is deliberate" in squashed
        assert "no half-released internal state" in squashed

    def test_dep_refresh_never_blocks_the_shipped_release(self):
        """Step 7 runs after the release is out, so none of its failure
        modes may stop the run: an opted-out repository, a no-op refresh
        and a red gate all record the receipt and advance."""
        squashed = _squash(_leg2())
        assert "This step never blocks the release" in squashed
        assert "No `dep_refresh` parameter" in squashed
        assert "EMPTY means every dependency was already at the newest" in squashed
        assert "A RED gate is NOT a hard stop for the release" in squashed
        assert "Never commit around a failing gate to get the MR open" in squashed

    def test_dep_refresh_targets_prep_release_and_is_adopted_not_duplicated(self):
        """The refresh MR follows the same target rule as every other MR in
        this flow, and re-entry adopts an open one rather than opening a
        second."""
        squashed = _squash(_leg2())
        assert "open the MR targeting `prep-release` — NEVER `main`" in squashed
        assert "is ADOPTED (record its URL as the receipt), never a second one" in squashed

    def test_dep_refresh_stages_before_the_commit_gate(self):
        """`bin/gate-commit` commits the index and stages nothing, while its
        git-status check fails critically on any unstaged path — so an
        unstaged lockfile would produce a red gate that never ran the suite,
        which this step's own rule then records as "refresh failed the gate"."""
        squashed = _squash(_leg2())
        assert "stage what the refresh produced, then gate it" in squashed
        assert "`bin/gate-commit` commits the index and stages nothing" in squashed
        assert "a red gate that never ran the suite" in squashed

    def test_dep_refresh_reads_the_command_exit_code_before_the_tree(self):
        """A refresh command that dies without touching the tree leaves
        `git status --porcelain` empty; reading the tree first would record
        that as "no dependency changes" — the opposite of what happened."""
        squashed = _squash(_leg2())
        assert "NON-ZERO means the refresh did not run to completion" in squashed
        assert 'that is NOT "no dependency changes"' in squashed
        assert "Only on a zero exit, read `git status --porcelain`" in squashed

    def test_dep_refresh_checks_for_an_existing_branch_or_mr_first(self):
        """The adopt rule lives in the step body, not only in the ladder
        table 40-odd lines below it: a session resuming at
        `leg2-dep-refresh` executes these bullets in order."""
        squashed = _squash(_leg2())
        assert "Adoption, never re-creation — FIRST, before creating anything" in squashed
        assert "git ls-remote origin refs/heads/dep-refresh-<X.Y.Z>" in squashed
        assert "NEVER open a second MR and NEVER force-push over it" in squashed

    def test_dep_refresh_is_why_leg1_still_refuses_dependency_movement(self):
        """The two rules are a pair: leg 1 refuses a lockfile diff beyond
        the version line precisely because this step owns that movement."""
        squashed = _squash(_leg2())
        assert "stays exactly as it is" in squashed
        assert "this step is where dependency movement is allowed to happen" in squashed

    def test_every_step_keys_on_the_recorded_merge_sha(self):
        squashed = _squash(_leg2())
        assert (
            "Everything in this leg keys on ONE fact: the release-MR merge "
            "SHA recorded in run state" in squashed
        )
        assert (
            "verifies its target against the recorded merge SHA or it does "
            "not run" in squashed
        )
        # The recording verb, with the version bound in the same breath.
        assert (
            "work release record merge-sha <merge-sha> "
            "--version <observed-version>" in squashed
        )

    def test_version_is_reread_from_pyproject_at_the_merge_sha(self):
        squashed = _squash(_leg2())
        assert "git show <merge-sha>:pyproject.toml" in squashed
        assert "never the working tree, never leg 1's memory" in squashed
        # The tag name derives from that re-read, not from leg 1.
        assert "the version re-read in step 1 at the merge SHA" in squashed
        assert "never a name remembered from leg 1" in squashed

    def test_preconditions_are_receipts(self):
        squashed = _squash(_leg2())
        assert "work verify gitlab-main-pipeline" in squashed
        assert "work verify github-ancestry" in squashed
        assert "git merge-base --is-ancestor" in squashed
        # Pinned to the merge SHA, never a moving tip.
        assert 'never "latest on main"' in squashed
        # The pipeline receipt is not vacuous: the exit code carries the
        # verdict, so a red pipeline can never record a green receipt.
        assert "gitlab-pipeline <project> <pipeline-id> --host <hostname> " \
            "--expect-status success" in squashed
        assert "never record a green checkmark for a red pipeline" in squashed

    def test_tag_is_ssh_signed_at_exactly_the_merge_sha(self):
        leg2 = _leg2()
        assert "gpg.format=ssh" in leg2
        assert "tag -s <tag> <merge-sha>" in leg2
        assert "user.signingkey=/release-signing-key" in leg2
        assert "work release record tag <tag> --sha <merge-sha>" in leg2
        # And the created tag is verified before it is recorded.
        assert "tag -v <tag>" in leg2

    def test_actions_receipts_record_the_uploading_run(self):
        """Re-run artifact drift: the URL must name the run that uploaded,
        not the last green one — a failed-jobs-only re-run leaves
        publish-pypi untouched."""
        squashed = _squash(_leg2())
        assert (
            "work release record receipt actions-run --url "
            "<Actions run URL>" in squashed
        )
        assert (
            "work release record receipt pypi --url <PyPI release URL>"
            in squashed
        )
        assert "record the run that UPLOADED" in squashed
        assert "a later green run may have uploaded nothing" in squashed


class TestLeg2HardStops:
    """Every hard stop the body owns, with its recording contract."""

    def test_version_mismatch_at_merge_sha(self):
        squashed = _squash(_leg2())
        assert "The recorder HARD STOPS when the observed version" in squashed
        assert "a second bump or a foreign commit landed" in squashed
        assert "a human decision is required, not a repair attempt" in squashed
        assert "version mismatch at merge SHA" in squashed
        assert "--stop-reason=critical_error" in squashed

    def test_github_divergence_is_documented_never_forced(self):
        squashed = _squash(_leg2())
        assert (
            "a HARD STOP with a documented remediation path, NEVER a "
            "force-push" in squashed
        )
        assert "The remediation path is a human one" in squashed
        # A push-time non-fast-forward is the same stop, not a retry.
        assert "same contract, no retry, no force" in squashed

    def test_existing_tag_elsewhere_is_a_hard_error(self):
        squashed = _squash(_leg2())
        assert "pointing at exactly the recorded merge SHA" in squashed
        assert (
            "pointing ANYWHERE else, or unsigned, or the signature does "
            "not verify → HARD ERROR" in squashed
        )
        assert "Never re-point, never re-sign, never delete" in squashed

    def test_red_actions_run_fails_loudly_with_the_url(self):
        squashed = _squash(_leg2())
        assert "FAIL LOUDLY with the Actions run URL" in squashed
        assert "GitHub release run red" in squashed
        assert "Nothing has been published internally yet" in squashed

    def test_rejected_push_names_the_credential_requirement(self):
        squashed = _squash(_leg2())
        assert (
            "hard error naming the credential requirement — never an "
            "alternative push path" in squashed
        )


class TestLeg2Idempotency:
    """Re-entry converges: skips for done work, re-dispatch over re-tag."""

    def test_rerecording_the_merge_sha_is_safe_and_rechecked(self):
        squashed = _squash(_leg2())
        assert (
            "the mismatch check runs even on an idempotent re-record"
            in squashed
        )

    def test_current_refs_skip_the_push(self):
        squashed = _squash(_leg2())
        # Each of the three pushes carries its own skip-when-current rule.
        assert squashed.count("skip when current") >= 2
        assert "Skip when current" in squashed
        assert squashed.count("Skip the push; ensure the receipt exists") == 3

    def test_green_actions_skips_the_poll(self):
        squashed = _squash(_leg2())
        assert "Already green for that SHA → skip the poll" in squashed
        assert "Skip the poll; receipts must name the run that uploaded" in (
            squashed
        )

    def test_red_actions_redispatches_never_retags(self):
        squashed = _squash(_leg2())
        assert (
            "re-dispatch the FAILED JOBS ONLY via the API, keyed on the "
            "recorded SHA" in squashed
        )
        assert "gh run rerun <run-id> --failed" in squashed
        # `gh workflow run` can never work: release.yml has no
        # workflow_dispatch trigger — the rerun is the ONLY re-dispatch.
        assert "gh workflow run" not in squashed
        assert "NEVER re-tag to retrigger" in squashed
        assert (
            "the tag is immutable: never deleted, never re-pointed, never "
            "re-signed" in squashed
        )

    def test_redispatch_is_failed_jobs_only_and_says_why(self):
        """`release.yml` carries no `skip-existing`, so a FULL re-run of a
        run whose publish already succeeded re-attempts an upload PyPI
        holds; PyPI refuses it and the run can never converge. The ladder
        must therefore never instruct a bare `gh run rerun`."""
        leg2 = _leg2()
        squashed = _squash(leg2)
        assert "The `--failed` is not optional." in squashed
        assert "`release.yml` sets no `skip-existing`" in squashed
        # No bare re-dispatch anywhere: every `gh run rerun` carries --failed.
        for line in leg2.splitlines():
            if "gh run rerun" in line:
                assert "--failed" in line, (
                    f"bare `gh run rerun` re-runs publish-pypi: {line.strip()!r}"
                )

    def test_version_reuse_is_pypi_refusal_not_a_repository_variable(self):
        """The reuse gate is PyPI refusing a duplicate. The retired
        `RELEASE_RESUME_VERSION` override must not survive in the ladder."""
        squashed = _squash(_leg2())
        assert "RELEASE_RESUME_VERSION" not in squashed
        assert "Gate version reuse" not in squashed
        assert "Red at **Publish to PyPI**" in squashed
        assert "Recovery means cutting a new version" in squashed

    def test_the_ladder_table_maps_every_done_state(self):
        squashed = _squash(_leg2())
        assert "Leg 2 may be entered any number of times" in squashed
        assert (
            "every step compares its target to the recorded merge SHA "
            "before acting" in squashed
        )
        assert "Nothing to advance — close out the run" in squashed


class TestLeg2ConsumptionContracts:
    """Frozen surfaces are consumed, never re-implemented."""

    def test_pushes_go_through_gate_push_with_frozen_flags(self):
        leg2 = _leg2()
        assert "bin/gate-push --remote github" in leg2
        assert "bin/gate-push --tag <tag> --remote github" in leg2
        assert "bin/gate-push --tag <tag> --remote origin" in leg2
        # The allow-list grammar the grants use.
        assert "repo|refs/tags/*" in leg2

    def test_credentials_are_consumed_not_reimplemented(self):
        leg2 = _leg2()
        squashed = _squash(leg2)
        assert "Credentials are provisioned, never fetched" in squashed
        assert "/release-signing-key" in squashed
        assert "LMER_RELEASE_SIGNING_KEY" in squashed
        assert f"GIT_ASKPASS={ASKPASS_CONTAINER_PATH}" in leg2
        assert "LMER_GIT_ASKPASS_USERNAME=x-access-token" in leg2
        assert (
            'LMER_GIT_ASKPASS_PASSWORD="${LMER_RELEASE_GITHUB_TOKEN}"'
            in leg2
        )
        assert "GIT_CONFIG_COUNT" not in leg2
        assert "GIT_CONFIG_KEY_" not in leg2
        assert (
            "do NOT hunt for keys elsewhere, generate one, or re-implement "
            "provisioning" in squashed
        )

    def test_every_step5_gh_command_gets_gh_token_and_gh_repo_in_its_own_subshell(self):
        """`gh` reads the PAT from GH_TOKEN, which a fresh shell lacks
        (#382): each `gh` line exports it in a subshell holding that one
        command, and no receipt or push shares the subshell. GH_REPO names
        the mirror from `release.github_target`, so `gh` never picks a
        repository from the checkout's remotes, where `origin` is GitLab."""
        leg2 = _leg2()
        step5 = leg2[leg2.index(STEP_HEADINGS[4]):leg2.index(STEP_HEADINGS[5])]
        subshell = re.compile(
            r'\( export GH_TOKEN="\$\{LMER_RELEASE_GITHUB_TOKEN\}"; '
            r'export GH_REPO="<release\.github_target>"; '
            r"export GH_PROMPT_DISABLED=1; (?P<command>[^()]*?) \)"
        )
        commands = []
        for line in step5.splitlines():
            wrapped = [match.span() for match in subshell.finditer(line)]
            for gh in re.finditer(r"(?<![\w/-])gh run\b", line):
                assert any(start < gh.start() < end for start, end in wrapped), (
                    f"`gh` outside a GH_TOKEN + GH_REPO subshell: {line.strip()!r}"
                )
            commands += [match["command"] for match in subshell.finditer(line)]
        assert len(commands) >= 4, "list, watch, view and rerun"
        for command in commands:
            assert command.startswith("gh run ")
            assert not re.search(r"[;&|]", command), command
            assert "bin/gate-push" not in command and "work " not in command

    def test_status_verb_drives_reentry(self):
        squashed = _squash(_leg2())
        assert "run `work release status` first" in squashed
        assert "the derived leg, and the single next step" in squashed

    def test_no_rendered_tag_or_push_command_carries_a_force_flag(self):
        """Command hygiene across the WHOLE rendered document: no tag or
        push invocation may carry `-f`/`--force*` or a `+ref` refspec.
        Prose may say "force-push" (to forbid it); commands may not."""
        force_flag = re.compile(r"(^|\s)(-f|--force(?:-[a-z-]+)?)(\s|$)")
        offenders = []
        for span in _command_spans(_render()):
            for line in span.splitlines():
                if not re.search(r"\btag\b|\bpush\b", line):
                    continue
                if force_flag.search(line) or "+refs" in line:
                    offenders.append(line)
        assert not offenders, offenders


class TestLeg2UIBundle:
    """The UI the wheel carries is never in git (issue 798): leg 2 scans it
    before anything is pushed and checks the wheel about to be published
    carries that same UI."""

    def _section(self, leg2, start, end):
        return leg2[leg2.index(start):leg2.index(end)]

    def test_the_bundle_is_scanned_after_the_rescan_and_before_the_candidate(self):
        leg2 = _leg2()
        rescan = leg2.index("### Step 2a — `leg2-leak-scan`")
        ui = leg2.index("#### The UI bundle the wheel carries — receipt `ui-bundle-scan`")
        candidate = leg2.index("### Step 2b — `leg2-ci-candidate`")
        assert rescan < ui < candidate

    def _ui_section(self):
        return self._section(_leg2(), "#### The UI bundle the wheel carries", "### Step 2b")

    def test_the_scan_builds_at_the_merge_sha_and_records_receipts(self):
        section = _squash(self._ui_section())
        assert "git worktree add --detach <scratch dir>/ui-src <merge-sha>" in section
        assert ("work verify ui-bundle-build -- uv run --frozen --no-dev python "
                "ci/build_ui_bundle.py --out <scratch dir>/ui-bundle") in section
        assert "work verify ui-bundle-scan -- bash '<scratch dir>/scan-ui-bundle.sh'" in section
        assert "Any finding → STOP exactly as above, before anything is pushed." in section

    def test_only_a_repository_without_a_ui_bundle_skips_both_checks(self):
        """The wheel goes to public PyPI whatever the mirror setting says."""
        section = _squash(self._ui_section())
        assert "git cat-file -e <merge-sha>:ci/build_ui_bundle.py" in section
        assert "skip this and the digest check in step 5" in section
        assert "Nothing else skips it: the wheel goes to public PyPI" in section
        assert "`leak_scan.public_mirror` is `false` →" not in section

    def _scan_script(self, tmp_path, *, bundle, public, out):
        script = re.search(r"```bash\n(.*?)```", self._ui_section(), re.S).group(1)
        script = "\n".join(line[6:] if line.startswith("      ") else line
                           for line in script.splitlines())
        for placeholder, value in (("<scratch dir>/ui-bundle", bundle),
                                   ("<scratch dir>/ui-src/web/public", public),
                                   ("<scratch dir>/ui-scan", out),
                                   ("<resolved task.yaml>", tmp_path / "task.yaml")):
            assert f"'{placeholder}'" in script
            script = script.replace(placeholder, str(value))
        path = tmp_path / "scan-ui-bundle.sh"
        path.write_text(script, encoding="utf-8")
        return path

    def _run_scan(self, tmp_path, files, public_files=(), codes=None):
        """Run the taskdef's scan script over *files* with a stub scanner.

        The stub exits with *codes*[relative name] (default 0) and records
        each file it was given."""
        root = tmp_path / "scratch dir"
        bundle, public, out = root / "ui-bundle", root / "ui-src/web/public", root / "ui-scan"
        for rel, data in files.items():
            (bundle / rel).parent.mkdir(parents=True, exist_ok=True)
            (bundle / rel).write_bytes(data)
        for rel, data in dict(public_files).items():
            (public / rel).parent.mkdir(parents=True, exist_ok=True)
            (public / rel).write_bytes(data)
        stub_dir = tmp_path / "bin"
        stub_dir.mkdir()
        log = tmp_path / "scanned.log"
        stub = stub_dir / "lmer-release-guard"
        stub.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            f"codes = {json.dumps(codes or {})}\n"
            f"bundle = {str(bundle)!r} + '/'\n"
            "args = sys.argv[1:]\n"
            "f, out = args[1], args[args.index('--out') + 1]\n"
            "rel = f[len(bundle):]\n"
            f"open({str(log)!r}, 'a').write(rel + '\\n')\n"
            "open(out, 'w').write(json.dumps({'file': rel}))\n"
            "sys.exit(codes.get(rel, 0))\n", encoding="utf-8")
        stub.chmod(0o755)
        script = self._scan_script(tmp_path, bundle=bundle, public=public, out=out)
        result = subprocess.run(
            ["bash", str(script)], capture_output=True, text=True, timeout=60,
            env={"PATH": f"{stub_dir}:{os.environ['PATH']}"})
        scanned = sorted(log.read_text().split("\n")[:-1]) if log.exists() else []
        return result, scanned, out

    def test_the_scan_script_scans_every_file_once_and_names_results_by_path(self, tmp_path):
        result, scanned, out = self._run_scan(tmp_path, {
            "index.html": b"<html>", "a/app.js": b"1", "b/app.js": b"2",
            "with space/x.js": b"3"})
        assert result.returncode == 0, result.stderr
        assert scanned == ["a/app.js", "b/app.js", "index.html", "with space/x.js"]
        for rel in scanned:
            assert json.loads((out / f"{rel}.json").read_text()) == {"file": rel}

    def test_an_unscanned_file_wins_over_a_later_finding(self, tmp_path):
        result, scanned, _ = self._run_scan(
            tmp_path, {"a.js": b"1", "b.js": b"2", "c.js": b"3"}, codes={"a.js": 1, "b.js": 2})
        assert result.returncode == 1
        assert scanned == ["a.js", "b.js", "c.js"]

    def test_a_finding_alone_exits_2(self, tmp_path):
        result, _, _ = self._run_scan(tmp_path, {"a.js": b"1", "b.js": b"2"}, codes={"b.js": 2})
        assert result.returncode == 2

    def test_only_a_png_identical_to_web_public_is_skipped(self, tmp_path):
        result, scanned, _ = self._run_scan(
            tmp_path,
            {"assets/ratchet/r.png": b"PNG1", "assets/changed.png": b"PNG2",
             "assets/imported-abc.png": b"PNG3"},
            public_files={"assets/ratchet/r.png": b"PNG1", "assets/changed.png": b"PNGx"})
        assert result.returncode == 0, result.stderr
        assert scanned == ["assets/changed.png", "assets/imported-abc.png"]
        assert "scanned 2 files, skipped 1 PNGs" in result.stdout

    def test_a_missing_bundle_is_a_hard_stop(self, tmp_path):
        root = tmp_path / "scratch dir"
        script = self._scan_script(tmp_path, bundle=root / "ui-bundle",
                                   public=root / "public", out=root / "ui-scan")
        result = subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=60)
        assert result.returncode == 1

    def test_the_digest_is_checked_while_publish_waits_and_before_upload(self):
        step5 = self._section(_leg2(), "### Step 5", "### Step 6")
        flat = _squash(step5)
        wait = flat.index("until the **Publish to PyPI** job is `waiting`")
        download = flat.index("gh run download <run-id> --name dist --dir <scratch dir>/published-dist")
        digest = flat.index("work verify ui-bundle-digest -- python3 '<scratch dir>/check_dist_ui.py' "
                            "'<scratch dir>/published-dist' --expect <recorded digest>")
        ask = flat.index("`lmer-signal ask --operator-only`")
        watch = flat.index("- [ ] Otherwise, once the operator has approved, poll the run to completion")
        green = flat.index("- [ ] Green → PyPI")
        assert wait < download < digest < ask < watch < green
        assert "do NOT watch the run to completion yet" in flat
        assert "git show <merge-sha>:ci/check_dist_ui.py" in flat
        assert "Never approve the environment yourself." in flat
        assert "Whether to publish is the operator's call." in flat
        assert "the digest check could not run before the upload" in flat

    def test_without_a_ui_bundle_the_poll_is_unchanged(self):
        flat = _squash(self._section(_leg2(), "### Step 5", "### Step 6"))
        assert "Step 2a recorded no UI bundle digest → poll the run to completion" in flat

    def test_an_answer_not_to_publish_stops_and_is_never_re_dispatched(self):
        flat = _squash(self._section(_leg2(), "### Step 5", "### Step 6"))
        ask = flat.index("`lmer-signal ask --operator-only`")
        decline = flat.index("- [ ] The answer is not to publish")
        watch = flat.index("- [ ] Otherwise, once the operator has approved, poll the run")
        assert ask < decline < watch
        branch = flat[decline:watch]
        assert "rejects the `pypi` deployment in GitHub" in branch
        assert "→ STOP:" in branch
        assert ('`work release abort --reason "declined: the operator chose not to publish '
                '<version> to PyPI (<Actions run URL>)"`') in branch
        assert ("this launch's scheduled follow-up resolves the finished run and "
                "`work release claim` refuses it") in branch
        assert "A new release launch started later rolls the aborted run aside" in branch
        assert "derives" not in branch
        assert "critical_error" not in branch
        assert "This is never the re-dispatch path below" in branch
        assert ("- [ ] Red, with refs current (and not a publish the operator declined or "
                "rejected: that is the STOP above) → re-dispatch") in flat

    def test_a_re_dispatched_publish_is_checked_and_asked_about_again(self):
        flat = _squash(self._section(_leg2(), "### Step 5", "### Step 6"))
        start = flat.index("- [ ] Red, with refs current")
        redispatch = flat[start:flat.index("- [ ] Red at **Publish to PyPI**, with PyPI", start)]
        again = redispatch.index("Then poll again from the start of this step.")
        steps = [redispatch.index(text, again) for text in (
            "wait until it is `waiting` again",
            "remove `<scratch dir>/published-dist`",
            "download the new attempt's `dist`",
            "check it against the step 2a digest",
            "ask the operator again",
        )]
        assert steps == sorted(steps)
        assert "The earlier answer approved the earlier attempt's `dist` only." in redispatch

    def test_a_rejected_deployment_is_read_before_any_re_dispatch(self):
        flat = _squash(self._section(_leg2(), "### Step 5", "### Step 6"))
        approvals = flat.index("- [ ] Red at **Publish to PyPI** → before anything else")
        redispatch = flat.index("- [ ] Red, with refs current")
        assert approvals < redispatch
        branch = flat[approvals:redispatch]
        assert ("gh api 'repos/{owner}/{repo}/actions/runs/<run-id>/approvals' --jq "
                "'[.[] | select(.state == \"rejected\")] | length'") in branch
        assert 'export GH_REPO="<release.github_target>"' in branch
        assert ("it succeeded and printed a number above `0` → the decline STOP above, "
                "never a re-dispatch") in branch
        assert "it succeeded and printed `0` → not a rejection; go on below" in branch
        failed = branch[branch.index("anything else (a non-zero exit, empty or non-numeric output"):]
        assert "the fail-loudly path below" in failed
        assert ("Never `work release abort` and never a re-dispatch on a read that failed."
                in failed)
        assert "Anything but `0`" not in branch
        leg2 = _leg2()
        ladder = _squash(leg2[leg2.index("### The idempotency ladder"):])
        assert ("| Actions run red at Publish to PyPI with a rejected deployment (the run's "
                "approvals endpoint) | The decline STOP: `work release abort` — never a "
                "re-dispatch |") in ladder
        assert ladder.index("with a rejected deployment") < ladder.index(
            "| Actions run red, refs current |")

    def test_a_github_release_only_re_run_is_not_reported_as_unchecked(self):
        flat = _squash(self._section(_leg2(), "### Step 5", "### Step 6"))
        assert ("The one exception is a re-dispatch that did not re-run **Publish to PyPI** "
                "(only `github-release` failed)") in flat
        assert "do not report the check as not run" in flat
