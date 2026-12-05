"""Tests for the orchestrator signal-reminder Stop hook (hooks/signal_guard.py)."""
import ast
import json
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from hooks import signal_guard as guard
from hooks.signal_guard import (
    ANSWER_SUFFIX,
    CLOSED_SUFFIX,
    FACT_MILESTONE_KEY,
    FACT_MILESTONE_LABEL,
    MARKER_TEMPLATE,
    NUDGE_CAP,
    QUESTION_SUFFIX,
    SIGNAL_SUFFIX,
    _MILESTONE_PATTERNS,
    advanced_baseline,
    build_reason,
    env_flag,
    evaluate,
    fact_milestone,
    has_open_question,
    iter_messages,
    newest_open_question_id,
    newest_signal_id,
    parse_resume_json,
    signal_is_new,
    transcript_ends_signalled,
    transcript_has_signal,
    unsignalled_milestone,
    write_marker,
)
from lmer_cli import push_result

REPO_ROOT = Path(__file__).parent.parent

# gate-push result record times (#706).
PUSH_AT = "2026-11-13T22:00:00.000+00:00"
BEFORE_PUSH = "2026-11-13T21:59:00.000Z"
AFTER_PUSH = "2026-11-13T22:01:00.000Z"
HOOK = REPO_ROOT / "hooks" / "signal_guard.py"

# The stand-in milestone for tests about the walk's mechanics (ordering,
# is_error, suppressors) rather than about one pattern.
MILESTONE_CMD = "gitlab-review group/proj --host git.example.com --create-mr --title x"
MILESTONE_LABEL = "gitlab-review --create-mr"

# One representative hit and one near-miss per pattern family. Spellings are the
# real ones — `--review-file` posts a review on both reviewer CLIs, and the
# wrappers report successful posts themselves; an earlier version of these
# fixtures invented a `--post-review` flag and agreed with a hook that had
# invented the same one, which is what TestPatternsMatchRealCommands now
# prevents. The near-misses are the boundary cases the character classes and the
# quote-stripping exist for.
MILESTONE_HITS = [
    ("gitlab-review --create-mr",
     "gitlab-review group/proj --host git.example.com --create-mr --title x"),
    ("gitlab-review --review-file",
     "gitlab-review group/proj 42 --host git.example.com --review-file /tmp/review.json"),
    ("gitlab-review --review-file",
     "gitlab-review group/proj 42 --review-file=/tmp/review.json"),
    # Wrapped invocation: the identifying flag sits after a line continuation.
    ("gitlab-review --review-file",
     "gitlab-review group/proj 42 \\\n  --host git.example.com \\\n"
     "  --review-file /tmp/review.json"),
    ("gitlab-review --reply-thread",
     "gitlab-review group/proj 42 --reply-thread abc --comment-file r.md"),
    ("github-review --review-file",
     "github-review owner/repo 7 --review-file /tmp/review.json"),
    ("work state set --status=complete", "work state set --status=complete"),
    ("work state set --status=complete", "work state set --status complete"),
    ("work state set --status=complete",
     'work state set --status=complete --stop-reason=complete; work commit'),
]

MILESTONE_MISSES = [
    # The wrappers own this event now: they signal after a successful post, and
    # no parser of command text can establish that fact more reliably. This also
    # closes the redundant second-review nudge when an earlier signal invocation
    # exists in the transcript and the wrapper's newer signal exists only as a
    # channel file.
    "bash /Agents/global/hooks/gitlab-review-post-review.sh",
    "{ bash /Agents/global/hooks/github-review-post-review.sh; }",
    "GITLAB_PROJECT=g/p GITLAB_MR_ID=42 GITLAB_REVIEW_FILE=/tmp/r.json "
    "bash /Agents/global/hooks/gitlab-review-post-review.sh",
    'grep "gate-push" notes.md',
    # gate-push is read from its result records, never from command text
    # (#706): a piped push that was blocked looks exactly like these.
    "gate-push",
    "bin/gate-push --no-verify",
    'gate-push; work log "pushed the fix round"',
    "gate-push 2>&1 | tail -5",
    "cat <<EOF > brief.md\nrun gate-push before merging\nEOF",
    # Measured false positives before quote-stripping: whitespace inside quotes
    # is a boundary like any other, so a command that merely talks about a
    # milestone matched. Three of those burn the whole nudge cap.
    'git commit -m "wire gate-push into CI"',
    'git commit -m "document gitlab-review --review-file in AGENTS.md"',
    'echo "run gate-push before merging"',
    "echo 'and then gate-push'",
    "echo gate-push-docs",
    "gate-pushed",
    "gate-check",
    "gitlab-review group/proj 42 --comments",
    'grep "gitlab-review --review-file" AGENTS.md',
    "github-review owner/repo 7 --docs",
    "bash /Agents/global/hooks/gitlab-review-docs.sh",
    # Reading the wrapper is not running it.
    "cat /Agents/global/hooks/gitlab-review-post-review.sh",
    "ls -l /Agents/global/hooks/github-review-post-review.sh",
    "git log --oneline -- hooks/gitlab-review-post-review.sh",
    "grep -n glab /Agents/global/hooks/github-review-post-review.sh",
    "wc -l /Agents/global/hooks/gitlab-review-post-review.sh",
    "head -20 hooks/github-review-post-review.sh",
    "diff hooks/gitlab-review-post-review.sh hooks/github-review-post-review.sh",
    # Unquoted braces in the *argument* path: the `{` that anchors
    # `{ bash …; }` must not anchor a `${VAR}` expansion.
    "cat ${REPO}/hooks/gitlab-review-post-review.sh",
    "ls -l ${LMER_GLOBAL_DIR}/hooks/github-review-post-review.sh",
    "git log -- ${d}/hooks/gitlab-review-post-review.sh",
    "grep -n GITLAB ${REPO}/hooks/gitlab-review-post-review.sh",
    "wc -l ${HOME}/hooks/gitlab-review-post-review.sh",
    "cat /Agents/{global,work}/hooks/gitlab-review-post-review.sh",
    "work state set --status=blocked",
    "work state set --phase=develop",
    "echo done",
    "",
]


@pytest.mark.parametrize(
    ("wrapper", "reviewer", "review_env", "signal_text"),
    [
        (
            "gitlab-review-post-review.sh",
            "gitlab-review",
            {
                "GITLAB_PROJECT": "agents/global",
                "GITLAB_MR_ID": "42",
                "GITLAB_REVIEW_FILE": "/tmp/review.json",
            },
            "Posted GitLab review for agents/global!42",
        ),
        (
            "github-review-post-review.sh",
            "github-review",
            {
                "GITHUB_PROJECT": "agents/global",
                "GITHUB_PR_ID": "42",
                "GITHUB_REVIEW_FILE": "/tmp/review.json",
                "GITHUB_HOST": "github.example.com",
            },
            "Posted GitHub review for agents/global#42",
        ),
    ],
)
class TestPostReviewWrappers:
    @staticmethod
    def _fake_commands(tmp_path, reviewer):
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        review = bin_dir / reviewer
        review.write_text(
            "#!/bin/sh\n"
            "printf 'review %s\\n' \"$*\" >> \"$CALL_LOG\"\n"
            "exit \"${REVIEW_EXIT:-0}\"\n"
        )
        review.chmod(0o755)
        signal = bin_dir / "lmer-signal"
        signal.write_text(
            "#!/bin/sh\n"
            "printf 'signal %s\\n' \"$*\" >> \"$CALL_LOG\"\n"
            "exit \"${SIGNAL_EXIT:-0}\"\n"
        )
        signal.chmod(0o755)
        return bin_dir

    def _run(self, tmp_path, wrapper, reviewer, review_env, review_exit="0",
             signal_exit="0"):
        call_log = tmp_path / "calls"
        bin_dir = self._fake_commands(tmp_path, reviewer)
        env = os.environ.copy()
        env.update(review_env)
        env.update(
            {
                "CALL_LOG": str(call_log),
                "PATH": f"{bin_dir}:{env['PATH']}",
                "REVIEW_EXIT": review_exit,
                "SIGNAL_EXIT": signal_exit,
            }
        )
        result = subprocess.run(
            ["bash", str(REPO_ROOT / "hooks" / wrapper)],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        calls = call_log.read_text().splitlines() if call_log.exists() else []
        return result, calls

    def test_success_signals_after_posting(
        self, tmp_path, wrapper, reviewer, review_env, signal_text
    ):
        result, calls = self._run(tmp_path, wrapper, reviewer, review_env)

        assert result.returncode == 0, result.stderr
        assert calls[0].startswith("review ")
        assert calls[1:] == [f"signal {signal_text}"]

    def test_failure_preserves_status_and_does_not_signal(
        self, tmp_path, wrapper, reviewer, review_env, signal_text
    ):
        result, calls = self._run(
            tmp_path, wrapper, reviewer, review_env, review_exit="23"
        )

        assert result.returncode == 23
        assert len(calls) == 1
        assert calls[0].startswith("review ")

    @pytest.mark.parametrize("signal_exit", ["3", "127"])
    def test_signal_failure_does_not_turn_a_posted_review_into_a_failure(
        self, tmp_path, wrapper, reviewer, review_env, signal_text, signal_exit
    ):
        result, calls = self._run(
            tmp_path, wrapper, reviewer, review_env, signal_exit=signal_exit
        )

        assert result.returncode == 0
        assert calls[0].startswith("review ")
        assert calls[1:] == [f"signal {signal_text}"]
        assert "review posted but milestone was not signalled" in result.stderr


# ---- transcript event builders ------------------------------------------------

def _assistant_text(text):
    return {"type": "assistant", "message": {"role": "assistant",
                                             "content": [{"type": "text", "text": text}]}}


def _assistant_bash(command, tool_id=None):
    block = {"type": "tool_use", "name": "Bash", "input": {"command": command}}
    if tool_id is not None:
        block["id"] = tool_id
    return {"type": "assistant", "message": {"role": "assistant", "content": [block]}}


def _user_text(text):
    return {"type": "user", "message": {"role": "user", "content": text}}


def _tool_result(text, tool_use_id=None, is_error=False):
    block = {"type": "tool_result", "content": text, "is_error": is_error}
    if tool_use_id is not None:
        block["tool_use_id"] = tool_use_id
    return {"type": "user", "toolUseResult": {"stdout": text},
            "message": {"role": "user", "content": [block]}}


# ---- env_flag -----------------------------------------------------------------

class TestEnvFlag:
    @pytest.mark.parametrize("value", ["1", "yes", "true", "TRUE", " Yes "])
    def test_truthy(self, value):
        assert env_flag(value) is True

    @pytest.mark.parametrize("value", ["0", "no", "false", "FALSE", " No "])
    def test_falsy(self, value):
        assert env_flag(value) is False

    @pytest.mark.parametrize("value", [None, "", "   ", "maybe"])
    def test_unset_blank_or_unknown_defaults_on(self, value):
        assert env_flag(value) is True


# ---- milestone patterns -------------------------------------------------------

class TestMilestonePatterns:
    @pytest.mark.parametrize("label,command", MILESTONE_HITS)
    def test_matches_real_invocations(self, label, command):
        assert unsignalled_milestone([_assistant_bash(command)])[0] == label

    @pytest.mark.parametrize("command", MILESTONE_MISSES)
    def test_ignores_non_milestones(self, command):
        assert unsignalled_milestone([_assistant_bash(command)]) is None

    def test_non_bash_tool_use_never_counts(self):
        block = {"type": "tool_use", "name": "Write",
                 "input": {"file_path": "/tmp/x", "content": "gate-push"}}
        events = [{"type": "assistant",
                   "message": {"role": "assistant", "content": [block]}}]
        assert unsignalled_milestone(events) is None

    def test_prose_mentioning_a_milestone_never_counts(self):
        assert unsignalled_milestone([_assistant_text("next I run gate-push")]) is None

    def test_malformed_events_skipped(self):
        events = [None, "junk", {"type": "assistant"}, _assistant_bash(MILESTONE_CMD)]
        assert unsignalled_milestone(events)[0] == MILESTONE_LABEL

    def test_a_quoted_mention_beside_a_real_invocation_still_counts(self):
        # Stripping the quoted span must not swallow the real command next to it.
        events = [_assistant_bash('echo "gitlab-review x --create-mr" && ' + MILESTONE_CMD)]
        assert unsignalled_milestone(events)[0] == MILESTONE_LABEL

    def test_an_unquoted_mention_in_a_heredoc_body_is_a_known_false_positive(self):
        # Measured limit, documented rather than claimed away: quote-stripping
        # cannot see heredoc bodies, so prose there still reads as an
        # invocation. The nudge cap is what bounds the cost.
        command = "cat <<EOF > notes.md\ngitlab-review g/p --create-mr\nEOF"
        assert unsignalled_milestone([_assistant_bash(command)])[0] == MILESTONE_LABEL


# ---- pattern list vs. reality (drift guard) -----------------------------------

def _option_strings(parser):
    """Every ``--flag`` an argparse parser accepts, subparsers included."""
    import argparse

    options = set()
    for action in parser._actions:
        options.update(action.option_strings)
        if isinstance(action, argparse._SubParsersAction):
            for sub in action.choices.values():
                options |= _option_strings(sub)
    return options


def _flag_owners():
    """Label prefix -> the CLI parser that must accept the label's flag.

    Imported here rather than at module scope: the hook itself imports no
    project code, and this test is the seam that checks the hook's *spellings*
    against the code it describes.
    """
    from github_reviewer import cli as github_cli
    from gitlab_reviewer import cli as gitlab_cli
    from work_repo import cli as work_cli

    return {
        "gitlab-review": gitlab_cli.create_parser,
        "github-review": github_cli.create_parser,
        "work state set": work_cli.create_parser,
    }


class TestPatternsMatchRealCommands:
    """The pattern list names real commands and real flags.

    The first version of it matched `--post-review`, a flag neither reviewer CLI
    has ever had (both post with `--review-file`), and the fixtures had invented
    the same flag — so the suite was green while the detector could not fire on
    the mandated path. This class binds every row to the code it claims to
    describe, so a flag renamed upstream fails here instead of silently.
    """

    def test_every_row_is_classified(self):
        """A new row must be a flag row or a bin row — so adding
        one to the hook without a reality check fails here."""
        for label, _pattern in _MILESTONE_PATTERNS:
            assert (
                " --" in label
                or (REPO_ROOT / "bin" / label).exists()
            ), f"unclassified milestone row: {label}"

    @pytest.mark.parametrize("label", [
        label for label, _ in _MILESTONE_PATTERNS if " --" in label
    ])
    def test_flag_rows_name_a_real_flag(self, label):
        prefix, flag = label.split(" --", 1)
        flag = "--" + flag.split("=", 1)[0]
        owners = _flag_owners()
        assert prefix in owners, f"no parser mapped for {prefix}"
        assert flag in _option_strings(owners[prefix]()), (
            f"{label}: {flag} is not an option of the {prefix} CLI")

    def test_bin_rows_name_a_real_bin_script(self):
        bare = [label for label, _ in _MILESTONE_PATTERNS if " --" not in label]
        for label in bare:
            assert (REPO_ROOT / "bin" / label).exists()

    def test_the_non_milestone_verbs_are_every_verb_but_milestone(self):
        """The one string that decides what a milestone looks like, held against
        the CLI that owns the verbs.

        Nothing held it before, and two verbs were added past it — `read` (#414)
        and `thread` (#429) — each of which then cleared a pending nudge for work
        that reported nothing. A verb added to `lmer-signal` without a thought
        for this hook now fails here instead.
        """
        from ask_channel.signal_cli import VERBS

        from hooks.signal_guard import _NON_MILESTONE_VERBS, _is_signal

        # Parsed rather than stripped: `.strip("()?:r")` would eat a verb
        # beginning or ending in `r` (reviewer's nit on !299).
        inside = re.fullmatch(r"\(\?:(.+)\)", _NON_MILESTONE_VERBS)
        assert inside, f"the alternation moved: {_NON_MILESTONE_VERBS}"
        spelled = set(inside.group(1).split("|"))
        assert spelled == {verb for verb in VERBS if verb != "milestone"}
        # And the bare form, which carries no verb at all, is still a milestone.
        assert _is_signal('lmer-signal "the MR is up"')
        assert not _is_signal("lmer-signal thread open #a-channel")
        # Offering a document (#702) reports nothing either.
        assert not _is_signal("lmer-signal offer spec.md plan.md")
        assert not _is_signal("lmer-signal withdraw plan.md")

    def test_the_completion_status_value_is_a_real_choice(self):
        # The row matches `--status=complete` specifically, so the *value* has to
        # exist too, not just the flag.
        from work_repo import cli as work_cli

        parser = work_cli.create_parser()
        choices = [
            action.choices
            for action in _status_actions(parser)
            if action.choices
        ]
        assert any("complete" in choice for choice in choices), \
            "`complete` is not a --status choice on the work CLI"


def _status_actions(parser):
    """Every ``--status`` action in a parser tree."""
    import argparse

    found = []
    for action in parser._actions:
        if "--status" in action.option_strings:
            found.append(action)
        if isinstance(action, argparse._SubParsersAction):
            for sub in action.choices.values():
                found.extend(_status_actions(sub))
    return found


# ---- is_error correlation -----------------------------------------------------

class TestIsErrorCorrelation:
    def test_failed_milestone_does_not_trip(self):
        events = [
            _assistant_bash(MILESTONE_CMD, tool_id="t1"),
            _tool_result("Exit code 1: tests failed", tool_use_id="t1", is_error=True),
        ]
        assert unsignalled_milestone(events) is None

    def test_successful_milestone_trips(self):
        events = [
            _assistant_bash(MILESTONE_CMD, tool_id="t1"),
            _tool_result("pushed", tool_use_id="t1", is_error=False),
        ]
        assert unsignalled_milestone(events)[0] == MILESTONE_LABEL

    def test_uncorrelatable_milestone_counts_as_succeeded(self):
        # A real milestone must not be dropped silently; the cost of being
        # wrong here is one reminder.
        events = [_assistant_bash(MILESTONE_CMD, tool_id="t1"),
                  _tool_result("pushed", tool_use_id="t-other")]
        assert unsignalled_milestone(events)[0] == MILESTONE_LABEL

    def test_failed_signal_does_not_suppress(self):
        events = [
            _assistant_bash(MILESTONE_CMD, tool_id="t1"),
            _tool_result("pushed", tool_use_id="t1"),
            _assistant_bash('lmer-signal "pushed"', tool_id="t2"),
            _tool_result("Exit code 3: no channel", tool_use_id="t2", is_error=True),
        ]
        assert unsignalled_milestone(events)[0] == MILESTONE_LABEL

    def test_uncorrelatable_signal_counts_as_delivered(self):
        # Opposite direction from the milestone: fail toward not nagging a
        # session that did the right thing.
        events = [
            _assistant_bash(MILESTONE_CMD, tool_id="t1"),
            _assistant_bash('lmer-signal "pushed"', tool_id="t2"),
            _tool_result("ok", tool_use_id="t-other"),
        ]
        assert unsignalled_milestone(events) is None

    def test_failed_then_retried_signal_suppresses(self):
        events = [
            _assistant_bash(MILESTONE_CMD, tool_id="t1"),
            _assistant_bash('lmer-signal "pushed"', tool_id="t2"),
            _tool_result("Exit code 3", tool_use_id="t2", is_error=True),
            _assistant_bash('lmer-signal "pushed"', tool_id="t3"),
            _tool_result("ok", tool_use_id="t3"),
        ]
        assert unsignalled_milestone(events) is None


# ---- ordering -----------------------------------------------------------------

class TestOrdering:
    def test_milestone_then_signal_is_silent(self):
        events = [
            _user_text("push the fixes"),
            _assistant_bash(MILESTONE_CMD),
            _assistant_bash('lmer-signal "fixes pushed"'),
        ]
        assert unsignalled_milestone(events) is None

    def test_signal_then_milestone_still_pending(self):
        # The run signalled its previous milestone and then produced another.
        events = [
            _assistant_bash(MILESTONE_CMD, tool_id="t1"),
            _assistant_bash('lmer-signal "round 1 pushed"', tool_id="t2"),
            _assistant_bash("gitlab-review group/proj 42 --review-file r.json",
                            tool_id="t3"),
        ]
        milestone = unsignalled_milestone(events)
        assert milestone == ("gitlab-review --review-file", "t3")

    def test_newest_milestone_wins_the_key(self):
        events = [_assistant_bash(MILESTONE_CMD, tool_id="t1"),
                  _assistant_bash(MILESTONE_CMD, tool_id="t2")]
        assert unsignalled_milestone(events)[1] == "t2"

    def test_missing_tool_id_falls_back_to_the_pattern_key(self):
        assert unsignalled_milestone([_assistant_bash(MILESTONE_CMD)])[1] == \
            f"pattern:{MILESTONE_LABEL}"


class TestSignalRecognition:
    """The mirror of the milestone-boundary cases: a *mention* of lmer-signal
    must not clear a genuinely pending milestone."""

    @pytest.mark.parametrize("command", [
        'echo "then run lmer-signal when done"',
        "echo 'remember lmer-signal'",
        'grep "lmer-signal" prompts/orchestrator-ask.md',
        'work log "will lmer-signal after the gate"',
    ])
    def test_a_quoted_mention_does_not_suppress(self, command):
        events = [_assistant_bash(MILESTONE_CMD, tool_id="t1"),
                  _assistant_bash(command, tool_id="t2")]
        assert unsignalled_milestone(events) == (MILESTONE_LABEL, "t1")

    @pytest.mark.parametrize("command", [
        'lmer-signal "round 1 posted"',
        "lmer-signal --stdin",
        "/usr/local/bin/lmer-signal 'done'",
        'echo "posted" && lmer-signal "round 1 posted"',
    ])
    def test_real_invocations_suppress(self, command):
        events = [_assistant_bash(MILESTONE_CMD, tool_id="t1"),
                  _assistant_bash(command, tool_id="t2")]
        assert unsignalled_milestone(events) is None


class TestTranscriptEndsSignalled:
    """What the facts side consults: the completed-run fact persists for the
    whole session, so it must not outlive the signal that already reported it."""

    def test_milestone_then_signal_ends_signalled(self):
        events = [_assistant_bash("work state set --status=complete", tool_id="t1"),
                  _assistant_bash('lmer-signal "run complete"', tool_id="t2")]
        assert transcript_ends_signalled(events) is True

    def test_signal_alone_ends_signalled(self):
        assert transcript_ends_signalled(
            [_assistant_bash('lmer-signal "done"')]) is True

    def test_no_signal_at_all(self):
        assert transcript_ends_signalled([_assistant_bash(MILESTONE_CMD)]) is False

    def test_a_milestone_after_the_signal_is_not_signalled(self):
        events = [_assistant_bash('lmer-signal "round 1"', tool_id="t1"),
                  _assistant_bash(MILESTONE_CMD, tool_id="t2")]
        assert transcript_ends_signalled(events) is False

    def test_a_failed_signal_does_not_count(self):
        events = [_assistant_bash('lmer-signal "done"', tool_id="t1"),
                  _tool_result("Exit code 3", tool_use_id="t1", is_error=True)]
        assert transcript_ends_signalled(events) is False

    def test_a_quoted_mention_does_not_count(self):
        assert transcript_ends_signalled(
            [_assistant_bash('echo "remember to lmer-signal"')]) is False


class TestAdvancedBaseline:
    def test_advances_to_a_newer_signal(self):
        assert advanced_baseline(3, 5) == 5

    def test_seeds_from_none(self):
        assert advanced_baseline(None, 2) == 2

    @pytest.mark.parametrize("baseline,newest", [(5, None), (5, 4), (5, 5), (None, None)])
    def test_never_regresses(self, baseline, newest):
        # A baseline that moved backwards would make an accounted-for signal
        # look new again and re-suppress a later milestone.
        assert advanced_baseline(baseline, newest) == baseline


# ---- facts side ---------------------------------------------------------------

class TestFactMilestone:
    def test_completed_run_flag(self):
        assert fact_milestone({"kind": "run", "completed_run": True})[1] == \
            FACT_MILESTONE_KEY

    def test_status_complete(self):
        assert fact_milestone({"kind": "run", "status": "complete"})[1] == \
            FACT_MILESTONE_KEY

    @pytest.mark.parametrize("decision", [
        {"kind": "run", "completed_run": False, "status": "active"},
        {"kind": "run", "status": "blocked"},
        {},
        None,
        "not a dict",
    ])
    def test_anything_else_is_no_evidence(self, decision):
        assert fact_milestone(decision) is None


class TestParseResumeJson:
    def test_single_line(self):
        assert parse_resume_json('{"kind": "run"}') == {"kind": "run"}

    def test_last_parsable_line_wins(self):
        stdout = 'warning\n{"kind": "run", "status": "active"}\nnot json\n'
        assert parse_resume_json(stdout) == {"kind": "run", "status": "active"}

    @pytest.mark.parametrize("stdout", ["", "  \n ", "No run context.", "[1,2]", "42"])
    def test_unrecoverable_is_none(self, stdout):
        assert parse_resume_json(stdout) is None


# ---- channel-dir facts --------------------------------------------------------

class TestNewestSignalId:
    def test_highest_id_wins(self):
        names = ["000001" + SIGNAL_SUFFIX, "000012" + SIGNAL_SUFFIX,
                 "000007" + SIGNAL_SUFFIX]
        assert newest_signal_id(names) == 12

    def test_no_signals_is_none(self):
        assert newest_signal_id(["000001" + QUESTION_SUFFIX, "notes.txt"]) is None

    def test_non_numeric_stem_ignored(self):
        assert newest_signal_id(["draft" + SIGNAL_SUFFIX]) is None

    def test_empty_dir(self):
        assert newest_signal_id([]) is None


class TestHasOpenQuestion:
    def test_bare_question_is_open(self):
        assert has_open_question(["000001" + QUESTION_SUFFIX]) is True

    def test_answered_question_is_not_open(self):
        assert has_open_question(
            ["000001" + QUESTION_SUFFIX, "000001" + ANSWER_SUFFIX]) is False

    def test_closed_question_is_not_open(self):
        assert has_open_question(
            ["000001" + QUESTION_SUFFIX, "000001" + CLOSED_SUFFIX]) is False

    def test_one_open_among_settled_ones_counts(self):
        names = ["000001" + QUESTION_SUFFIX, "000001" + ANSWER_SUFFIX,
                 "000002" + QUESTION_SUFFIX]
        assert has_open_question(names) is True

    def test_sidecar_of_another_id_does_not_settle_it(self):
        names = ["000002" + QUESTION_SUFFIX, "000001" + ANSWER_SUFFIX]
        assert has_open_question(names) is True

    def test_no_questions(self):
        assert has_open_question(["000001" + SIGNAL_SUFFIX]) is False


class TestNewestOpenQuestionId:
    """The id, not just a bool: the question suppressor is bounded against a
    recorded baseline exactly like the signal one."""

    def test_highest_open_id_wins(self):
        names = ["000001" + QUESTION_SUFFIX, "000004" + QUESTION_SUFFIX]
        assert newest_open_question_id(names) == 4

    def test_settled_questions_are_skipped(self):
        names = ["000001" + QUESTION_SUFFIX, "000004" + QUESTION_SUFFIX,
                 "000004" + ANSWER_SUFFIX]
        assert newest_open_question_id(names) == 1

    def test_all_settled_is_none(self):
        names = ["000001" + QUESTION_SUFFIX, "000001" + CLOSED_SUFFIX]
        assert newest_open_question_id(names) is None

    def test_no_questions_is_none(self):
        assert newest_open_question_id(["000001" + SIGNAL_SUFFIX]) is None


class TestTranscriptHasSignal:
    def test_true_for_any_successful_signal(self):
        events = [_assistant_bash('lmer-signal "x"', tool_id="t1"),
                  _assistant_bash(MILESTONE_CMD, tool_id="t2")]
        assert transcript_has_signal(events) is True   # even with work after it

    def test_false_without_one(self):
        assert transcript_has_signal([_assistant_bash(MILESTONE_CMD)]) is False

    def test_false_when_the_signal_failed(self):
        events = [_assistant_bash('lmer-signal "x"', tool_id="t1"),
                  _tool_result("Exit code 3", tool_use_id="t1", is_error=True)]
        assert transcript_has_signal(events) is False


class TestSignalIsNew:
    def test_newer_than_baseline(self):
        assert signal_is_new(5, 3) is True

    def test_equal_to_baseline_is_not_new(self):
        assert signal_is_new(3, 3) is False

    def test_older_than_baseline_is_not_new(self):
        assert signal_is_new(2, 3) is False

    def test_no_baseline_means_any_signal_counts(self):
        # First-stop conservatism: fail toward not nagging a session that has
        # already reported itself.
        assert signal_is_new(1, None) is True

    def test_no_signal_never_suppresses(self):
        assert signal_is_new(None, None) is False
        assert signal_is_new(None, 3) is False


# ---- evaluate -----------------------------------------------------------------

class TestEvaluate:
    @staticmethod
    def _evaluate(**kwargs):
        inputs = dict(
            transcript_milestone=("gate-push", "t1"),
            fact_milestone=None,
            question_seen=False,
            signal_seen=False,
        )
        inputs.update(kwargs)
        return evaluate(**inputs)

    def test_unsignalled_milestone_blocks(self):
        verdict = self._evaluate()
        assert "lmer-signal" in verdict["reason"]
        assert "gate-push" in verdict["reason"]
        assert verdict["key"] == "t1"

    def test_no_evidence_is_silent(self):
        assert self._evaluate(transcript_milestone=None)["reason"] is None

    def test_open_question_suppresses(self):
        assert self._evaluate(question_seen=True)["reason"] is None

    def test_signal_fact_suppresses(self):
        assert self._evaluate(signal_seen=True)["reason"] is None

    def test_a_suppressing_signal_file_accounts_for_the_pending_milestone(self):
        assert self._evaluate(signal_seen=True)["accounted_key"] == "t1"

    def test_a_suppressing_question_accounts_for_nothing(self):
        # The question suppressor expires with its own baseline and says nothing
        # about whether the milestone was reported.
        assert self._evaluate(question_seen=True)["accounted_key"] is None

    def test_the_channel_signal_yields_to_the_transcripts_ordering(self):
        # Ordered evidence wins: with a signal in the transcript, the walk has
        # already placed it relative to the milestone, and the channel file is
        # the same event without a position.
        verdict = self._evaluate(signal_seen=True, transcript_has_signal=True)
        assert verdict["reason"] is not None
        assert verdict["accounted_key"] is None

    def test_a_question_still_suppresses_when_the_transcript_has_a_signal(self):
        assert self._evaluate(question_seen=True, transcript_has_signal=True)[
            "reason"] is None

    def test_the_facts_reason_does_not_claim_this_turn(self):
        verdict = self._evaluate(
            transcript_milestone=None,
            fact_milestone=(FACT_MILESTONE_LABEL, FACT_MILESTONE_KEY))
        assert "this turn" not in verdict["reason"]
        assert "no signal was sent this session" in verdict["reason"]

    def test_the_transcript_reason_does_claim_this_turn(self):
        assert "this turn" in self._evaluate()["reason"]

    def test_fact_milestone_blocks_on_its_own(self):
        verdict = self._evaluate(
            transcript_milestone=None, fact_milestone=("run complete", FACT_MILESTONE_KEY))
        assert verdict["key"] == FACT_MILESTONE_KEY
        assert "run complete" in verdict["reason"]

    def test_transcript_milestone_preferred_over_the_fact(self):
        verdict = self._evaluate(fact_milestone=("run complete", FACT_MILESTONE_KEY))
        assert verdict["key"] == "t1"

    def test_already_nudged_key_is_silent(self):
        assert self._evaluate(nudged_keys=["t1"])["reason"] is None

    def test_other_keys_do_not_block_this_one(self):
        assert self._evaluate(nudged_keys=["t0"])["reason"] is not None

    @pytest.mark.parametrize("spent", range(NUDGE_CAP))
    def test_fires_below_cap(self, spent):
        assert self._evaluate(nudges=spent)["reason"] is not None

    @pytest.mark.parametrize("spent", [NUDGE_CAP, NUDGE_CAP + 1])
    def test_capped(self, spent):
        assert self._evaluate(nudges=spent)["reason"] is None

    def test_cap_override(self):
        assert self._evaluate(nudges=1, cap=1)["reason"] is None


class TestBuildReason:
    def test_names_the_command_and_the_opt_out(self):
        reason = build_reason("gate-push")
        assert "gate-push" in reason
        assert 'lmer-signal "<what happened>"' in reason
        assert "just stop again" in reason


# ---- iter_messages ------------------------------------------------------------

class TestIterMessages:
    def test_parses_and_skips_bad_lines(self, tmp_path):
        path = tmp_path / "t.jsonl"
        path.write_text(
            json.dumps(_assistant_bash(MILESTONE_CMD)) + "\nnot json\n\n"
            + json.dumps(_user_text("q")) + "\n"
        )
        events = iter_messages(str(path))
        assert [e["type"] for e in events] == ["assistant", "user"]


# ---- main() via subprocess ----------------------------------------------------

# Env vars the harness controls per test; anything inherited is scrubbed first
# so a dev container's own orchestration context cannot leak into assertions.
GUARD_ENV_VARS = (
    "LMER_SIGNAL_GUARD",
    "LMER_ASK_DIR",
    "LMER_SESSION_ID",
    # The hook prefers the bus log over the ask dir when this names a readable
    # file (#407), so a stray one from anywhere in the suite decides these
    # tests' outcome instead of the fixture.
    "LMER_COMMS_LOG",
    # A fan-out child running the suite exports it, and the hook skips.
    "LMER_FANOUT_CHILD",
)


@pytest.fixture
def session():
    """Unique per-test session id; removes the /tmp marker afterwards.

    The hook keys its marker on LMER_SESSION_ID with a hardcoded /tmp
    template, so isolation between tests (and parallel workers) comes from the
    uuid, and cleanup keeps /tmp from accumulating."""
    sid = f"pytest-{uuid.uuid4().hex}"
    yield sid
    try:
        os.unlink(MARKER_TEMPLATE.format(session=sid))
    except OSError:
        pass


@pytest.fixture
def empty_bin(tmp_path):
    """A PATH holding no `work` binary.

    The default for these tests: with a real `work` on PATH the facts side
    would consult this container's own run, so the transcript assertions would
    depend on the environment running them."""
    path = tmp_path / "empty-bin"
    path.mkdir()
    return path


def _channel_dir(tmp_path, names=()):
    """A channel dir holding the given entry files (contents are never read)."""
    ask_dir = tmp_path / "ask"
    ask_dir.mkdir(exist_ok=True)
    for name in names:
        (ask_dir / name).write_text("{}\n")
    return ask_dir


def _write_transcript(tmp_path, events):
    path = tmp_path / "transcript.jsonl"
    path.write_text("\n".join(json.dumps(e) for e in events) + "\n")
    return str(path)


def _make_work_cli(tmp_path, decision=None, exit_code=0, raw=None):
    """Fake `work` CLI on PATH that prints a canned resume payload.

    Shell builtins only (`echo`, not a here-doc through `cat`): PATH holds this
    directory and nothing else, so the container's real `work` cannot answer
    for the fake one."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    body = raw if raw is not None else json.dumps(decision)
    script = bin_dir / "work"
    script.write_text(f"#!/bin/sh\necho '{body}'\nexit {exit_code}\n")
    script.chmod(0o755)
    return bin_dir


def _guard_env(bin_dir, session, ask_dir):
    return {
        "PATH": str(bin_dir),
        "LMER_ASK_DIR": str(ask_dir),
        "LMER_SESSION_ID": session,
    }


def _run_hook(payload, env_extra, raw_stdin=None):
    env = os.environ.copy()
    for var in GUARD_ENV_VARS:
        env.pop(var, None)
    env.update(env_extra)
    return subprocess.run(
        [sys.executable, str(HOOK)],
        input=raw_stdin if raw_stdin is not None else json.dumps(payload),
        capture_output=True, text=True, env=env, cwd=str(REPO_ROOT),
    )


MILESTONE_TURN = [
    _user_text("post the review"),
    _assistant_bash("gitlab-review group/proj 42 --host git.example.com "
                    "--review-file /tmp/review.json", tool_id="t1"),
    _tool_result("posted", tool_use_id="t1"),
    _assistant_text("round 1 is posted"),
]


class TestMainTranscriptTrigger:
    def test_blocks_on_unsignalled_milestone(self, tmp_path, session, empty_bin):
        transcript = _write_transcript(tmp_path, MILESTONE_TURN)
        env = _guard_env(empty_bin, session, _channel_dir(tmp_path))
        r = _run_hook({"transcript_path": transcript}, env)
        assert r.returncode == 0
        out = json.loads(r.stdout)
        assert out["decision"] == "block"
        assert "lmer-signal" in out["reason"]
        assert "gitlab-review --review-file" in out["reason"]

    def test_silent_when_the_signal_came_after(self, tmp_path, session, empty_bin):
        transcript = _write_transcript(
            tmp_path, MILESTONE_TURN + [_assistant_bash('lmer-signal "round 1 posted"')])
        env = _guard_env(empty_bin, session, _channel_dir(tmp_path))
        r = _run_hook({"transcript_path": transcript}, env)
        assert r.returncode == 0
        assert r.stdout.strip() == ""

    def test_silent_on_a_mid_task_stop(self, tmp_path, session, empty_bin):
        transcript = _write_transcript(tmp_path, [
            _user_text("look into the failure"),
            _assistant_bash("python -m pytest tests/test_x.py -q"),
            _assistant_text("the failure is in the fixture"),
        ])
        env = _guard_env(empty_bin, session, _channel_dir(tmp_path))
        r = _run_hook({"transcript_path": transcript}, env)
        assert r.returncode == 0
        assert r.stdout.strip() == ""

    def test_silent_when_the_milestone_command_failed(self, tmp_path, session, empty_bin):
        transcript = _write_transcript(tmp_path, [
            _assistant_bash(MILESTONE_CMD, tool_id="t1"),
            _tool_result("Exit code 1: suite failed", tool_use_id="t1", is_error=True),
        ])
        env = _guard_env(empty_bin, session, _channel_dir(tmp_path))
        r = _run_hook({"transcript_path": transcript}, env)
        assert r.returncode == 0
        assert r.stdout.strip() == ""


class TestMainChannelSuppressors:
    def test_open_question_suppresses(self, tmp_path, session, empty_bin):
        # Ask-equivalence: `lmer-ask ask` exits 2 while posted-and-waiting, so
        # the file check — never is_error — is what recognizes this turn.
        transcript = _write_transcript(tmp_path, MILESTONE_TURN)
        ask_dir = _channel_dir(tmp_path, ["000001" + QUESTION_SUFFIX])
        r = _run_hook({"transcript_path": transcript},
                      _guard_env(empty_bin, session, ask_dir))
        assert r.returncode == 0
        assert r.stdout.strip() == ""

    def test_answered_question_does_not_suppress(self, tmp_path, session, empty_bin):
        transcript = _write_transcript(tmp_path, MILESTONE_TURN)
        ask_dir = _channel_dir(
            tmp_path, ["000001" + QUESTION_SUFFIX, "000001" + ANSWER_SUFFIX])
        r = _run_hook({"transcript_path": transcript},
                      _guard_env(empty_bin, session, ask_dir))
        assert json.loads(r.stdout)["decision"] == "block"

    def test_closed_question_does_not_suppress(self, tmp_path, session, empty_bin):
        # A withdrawn question notifies nobody, so it is not signal-equivalent.
        transcript = _write_transcript(tmp_path, MILESTONE_TURN)
        ask_dir = _channel_dir(
            tmp_path, ["000001" + QUESTION_SUFFIX, "000001" + CLOSED_SUFFIX])
        r = _run_hook({"transcript_path": transcript},
                      _guard_env(empty_bin, session, ask_dir))
        assert json.loads(r.stdout)["decision"] == "block"

    def test_signal_file_suppresses_without_a_baseline(self, tmp_path, session, empty_bin):
        # Covers a signal sent through a wrapper the transcript regex misses.
        transcript = _write_transcript(tmp_path, MILESTONE_TURN)
        ask_dir = _channel_dir(tmp_path, ["000003" + SIGNAL_SUFFIX])
        r = _run_hook({"transcript_path": transcript},
                      _guard_env(empty_bin, session, ask_dir))
        assert r.returncode == 0
        assert r.stdout.strip() == ""

    def test_a_signal_file_accounts_for_the_pending_milestone(
        self, tmp_path, session, empty_bin
    ):
        """A wrapper signal that suppresses a pending milestone must also mark
        it accounted-for. The suppression expires with the baseline while the
        milestone stays in the transcript, so without this the very next stop
        would nudge for work the signal already covered."""
        transcript = _write_transcript(tmp_path, MILESTONE_TURN)
        ask_dir = _channel_dir(tmp_path, ["000003" + SIGNAL_SUFFIX])
        env = _guard_env(empty_bin, session, ask_dir)

        first = _run_hook({"transcript_path": transcript}, env)
        assert first.stdout.strip() == ""
        marker = json.loads(Path(MARKER_TEMPLATE.format(session=session)).read_text())
        assert marker["signal_baseline"] == 3
        assert marker["keys"] == ["t1"]      # the suppressed milestone
        assert marker["nudges"] == 0         # a suppressed stop spends no nudge

        # Same turn, no new work: still silent.
        second = _run_hook({"transcript_path": transcript}, env)
        assert second.returncode == 0
        assert second.stdout.strip() == ""

    def test_a_wrapper_signal_suppresses_one_stop_and_not_the_session(
        self, tmp_path, session, empty_bin
    ):
        """The channel-dir suppressor must be bounded to the stop that sees the
        signal. A baseline left behind keeps its signal "newer" forever, which
        would silence every later milestone in the session — the silent miss
        this hook exists to catch."""
        ask_dir = _channel_dir(tmp_path, ["000001" + SIGNAL_SUFFIX])
        env = _guard_env(empty_bin, session, ask_dir)
        marker_path = Path(MARKER_TEMPLATE.format(session=session))

        # Stop 1: no milestone at all — silent, and it establishes the baseline.
        idle = _write_transcript(tmp_path, [_assistant_text("still working")])
        assert _run_hook({"transcript_path": idle}, env).stdout.strip() == ""
        assert json.loads(marker_path.read_text())["signal_baseline"] == 1

        # Stop 2: a signal appears through a wrapper the transcript cannot see,
        # alongside an unsignalled milestone — suppressed, baseline advances.
        (ask_dir / ("000002" + SIGNAL_SUFFIX)).write_text("{}\n")
        first_milestone = _write_transcript(
            tmp_path, [_assistant_bash(MILESTONE_CMD, tool_id="t1")])
        assert _run_hook({"transcript_path": first_milestone}, env).stdout.strip() == ""
        marker = json.loads(marker_path.read_text())
        assert marker["signal_baseline"] == 2
        assert marker["nudges"] == 0  # a suppressed stop spends no nudge

        # Stop 3: a further unsignalled milestone, no new signal file — the
        # suppression is spent, so this one is nudged.
        second_milestone = _write_transcript(
            tmp_path, [_assistant_bash(MILESTONE_CMD, tool_id="t1"),
                       _assistant_bash(MILESTONE_CMD, tool_id="t2")])
        third = _run_hook({"transcript_path": second_milestone}, env)
        assert json.loads(third.stdout)["decision"] == "block"

    def test_a_newer_signal_suppresses_the_next_milestone_after_a_nudge(
        self, tmp_path, session, empty_bin
    ):
        ask_dir = _channel_dir(tmp_path)          # no signals yet
        env = _guard_env(empty_bin, session, ask_dir)

        # Stop 1: unsignalled milestone, empty channel dir → nudged.
        first_turn = _write_transcript(tmp_path, [_assistant_bash(MILESTONE_CMD, "t1")])
        assert json.loads(_run_hook({"transcript_path": first_turn}, env).stdout)[
            "decision"] == "block"

        # Stop 2: a signal lands through a wrapper, and a further milestone
        # arrives with it → the signal accounts for it, so this stop is silent.
        (ask_dir / ("000001" + SIGNAL_SUFFIX)).write_text("{}\n")
        second_turn = _write_transcript(
            tmp_path, [_assistant_bash(MILESTONE_CMD, "t1"), _assistant_bash(MILESTONE_CMD, "t2")])
        second = _run_hook({"transcript_path": second_turn}, env)
        assert second.stdout.strip() == ""

        # Stop 3: yet another milestone, no new signal → the suppression is
        # spent and this one is nudged.
        third_turn = _write_transcript(
            tmp_path, [_assistant_bash(MILESTONE_CMD, "t1"), _assistant_bash(MILESTONE_CMD, "t2"),
                       _assistant_bash(MILESTONE_CMD, "t3")])
        assert json.loads(_run_hook({"transcript_path": third_turn}, env).stdout)[
            "decision"] == "block"


class TestReviewReplays:
    """End-to-end replays of the sequences an iteration-1 review of !222 found.
    Each one is a whole nudge cycle, which is where the interactions between the
    transcript walk, the channel dir and the marker actually show up."""

    def test_the_hooks_own_success_path_does_not_swallow_the_next_milestone(
        self, tmp_path, session, empty_bin
    ):
        """nudge → the agent signals → new milestone → must nudge again.

        The stop right after a successful nudge carries `stop_hook_active`, and
        it is the only stop where the signal that nudge produced is visible. When
        that stop skipped its bookkeeping, the signal read as "new" one stop
        later, suppressed a genuinely new milestone, and the suppression path
        then recorded that milestone as accounted-for — permanently."""
        ask_dir = _channel_dir(tmp_path)
        env = _guard_env(empty_bin, session, ask_dir)
        marker_path = Path(MARKER_TEMPLATE.format(session=session))

        # Stop 1 — pushed, nothing signalled.
        turn_one = [_assistant_bash(MILESTONE_CMD, tool_id="t1"),
                    _tool_result("pushed", tool_use_id="t1")]
        first = _run_hook({"transcript_path": _write_transcript(tmp_path, turn_one)}, env)
        assert json.loads(first.stdout)["decision"] == "block"

        # Stop 2 — the agent obeys: signals, then stops again. Claude Code sets
        # stop_hook_active on this stop, and the signal file now exists.
        (ask_dir / ("000001" + SIGNAL_SUFFIX)).write_text("{}\n")
        turn_two = turn_one + [
            _assistant_bash('lmer-signal "pushed the fix round"', tool_id="t2"),
            _tool_result("signal 000001 posted", tool_use_id="t2"),
        ]
        transcript_two = _write_transcript(tmp_path, turn_two)
        second = _run_hook(
            {"transcript_path": transcript_two, "stop_hook_active": True}, env)
        assert second.returncode == 0
        assert second.stdout.strip() == ""
        assert json.loads(marker_path.read_text())["signal_baseline"] == 1

        # Stop 3 — same state, a normal stop: nothing new to report.
        third = _run_hook({"transcript_path": transcript_two}, env)
        assert third.stdout.strip() == ""

        # Stop 4 — a genuinely new milestone, still unsignalled: must nudge.
        turn_four = turn_two + [
            _assistant_bash("gitlab-review group/proj 42 --review-file r.json",
                            tool_id="t3"),
            _tool_result("posted", tool_use_id="t3"),
        ]
        fourth = _run_hook({"transcript_path": _write_transcript(tmp_path, turn_four)}, env)
        out = json.loads(fourth.stdout)
        assert out["decision"] == "block"
        assert "gitlab-review --review-file" in out["reason"]

    def test_a_channel_signal_does_not_overrule_the_transcripts_ordering(
        self, tmp_path, session, empty_bin
    ):
        """signal → milestone inside one interval, with the signal's file in the
        channel dir. The file is that same signal seen a second time, so letting
        it suppress would put unordered evidence above the ordered walk and
        silence the milestone that came after."""
        transcript = _write_transcript(tmp_path, [
            _assistant_bash('lmer-signal "round 1 posted"', tool_id="t1"),
            _tool_result("signal 000001 posted", tool_use_id="t1"),
            _assistant_bash(MILESTONE_CMD, tool_id="t2"),
            _tool_result("pushed", tool_use_id="t2"),
        ])
        ask_dir = _channel_dir(tmp_path, ["000001" + SIGNAL_SUFFIX])
        r = _run_hook({"transcript_path": transcript},
                      _guard_env(empty_bin, session, ask_dir))
        out = json.loads(r.stdout)
        assert out["decision"] == "block"
        assert MILESTONE_LABEL in out["reason"]

    def test_an_open_question_suppresses_once_and_not_the_whole_session(
        self, tmp_path, session, empty_bin
    ):
        """A question can stay open for a long time — the prompt tells the agent
        to keep working while it waits — so "any open question" silenced every
        milestone for the rest of the session."""
        ask_dir = _channel_dir(tmp_path, ["000001" + QUESTION_SUFFIX])
        env = _guard_env(empty_bin, session, ask_dir)
        marker_path = Path(MARKER_TEMPLATE.format(session=session))

        # Stop 1 — asked a question and pushed: the ask channel already told the
        # orchestrator where this run is.
        turn_one = [_assistant_bash(MILESTONE_CMD, tool_id="t1"),
                    _tool_result("pushed", tool_use_id="t1")]
        first = _run_hook({"transcript_path": _write_transcript(tmp_path, turn_one)}, env)
        assert first.stdout.strip() == ""
        assert json.loads(marker_path.read_text())["question_baseline"] == 1

        # Stop 2 — the question is still open, but there is new reportable work.
        turn_two = turn_one + [
            _assistant_bash("gitlab-review group/proj --create-mr --title x",
                            tool_id="t2"),
            _tool_result("MR created", tool_use_id="t2"),
        ]
        second = _run_hook({"transcript_path": _write_transcript(tmp_path, turn_two)}, env)
        out = json.loads(second.stdout)
        assert out["decision"] == "block"
        assert "gitlab-review --create-mr" in out["reason"]

    def test_a_newly_posted_question_suppresses_again(self, tmp_path, session, empty_bin):
        ask_dir = _channel_dir(tmp_path, ["000001" + QUESTION_SUFFIX])
        env = _guard_env(empty_bin, session, ask_dir)
        turn_one = [_assistant_bash(MILESTONE_CMD, tool_id="t1")]
        assert _run_hook(
            {"transcript_path": _write_transcript(tmp_path, turn_one)}, env
        ).stdout.strip() == ""

        # A second question, and new work beside it: the fresh ask notifies the
        # orchestrator again, so this stop is suppressed too.
        (ask_dir / ("000002" + QUESTION_SUFFIX)).write_text("{}\n")
        turn_two = turn_one + [
            _assistant_bash("gitlab-review group/proj --create-mr --title x", tool_id="t2")]
        assert _run_hook(
            {"transcript_path": _write_transcript(tmp_path, turn_two)}, env
        ).stdout.strip() == ""

    def test_an_answered_question_stops_suppressing_immediately(
        self, tmp_path, session, empty_bin
    ):
        ask_dir = _channel_dir(tmp_path, ["000001" + QUESTION_SUFFIX])
        env = _guard_env(empty_bin, session, ask_dir)
        transcript = _write_transcript(tmp_path, [_assistant_bash(MILESTONE_CMD, "t1")])
        assert _run_hook({"transcript_path": transcript}, env).stdout.strip() == ""

        (ask_dir / ("000001" + ANSWER_SUFFIX)).write_text("{}\n")
        answered = _run_hook({"transcript_path": transcript}, env)
        assert json.loads(answered.stdout)["decision"] == "block"


class TestMainGates:
    def test_kill_switch_disables(self, tmp_path, session, empty_bin):
        transcript = _write_transcript(tmp_path, MILESTONE_TURN)
        env = _guard_env(empty_bin, session, _channel_dir(tmp_path))
        env["LMER_SIGNAL_GUARD"] = "0"
        r = _run_hook({"transcript_path": transcript}, env)
        assert r.returncode == 0
        assert r.stdout.strip() == ""

    @pytest.mark.parametrize("value", ["1", "true", "yes", "TRUE"])
    def test_fan_out_children_are_skipped(self, tmp_path, session, empty_bin, value):
        """A `claude -p` child's only output is its last turn, so a Stop block
        replaces the result its parent is waiting for. spawn-harness marks every
        child with LMER_FANOUT_CHILD, and a child reports to its parent rather
        than to the orchestrator anyway."""
        transcript = _write_transcript(tmp_path, MILESTONE_TURN)
        env = _guard_env(empty_bin, session, _channel_dir(tmp_path))
        env["LMER_FANOUT_CHILD"] = value
        r = _run_hook({"transcript_path": transcript}, env)
        assert r.returncode == 0
        assert r.stdout.strip() == ""
        assert not Path(MARKER_TEMPLATE.format(session=session)).exists()

    @pytest.mark.parametrize("value", ["0", "false", "no", ""])
    def test_an_attended_session_is_not_skipped(self, tmp_path, session, empty_bin, value):
        # Unset and falsy both mean "not a fan-out child", so the default must
        # not be "skip".
        transcript = _write_transcript(tmp_path, MILESTONE_TURN)
        env = _guard_env(empty_bin, session, _channel_dir(tmp_path))
        env["LMER_FANOUT_CHILD"] = value
        r = _run_hook({"transcript_path": transcript}, env)
        assert json.loads(r.stdout)["decision"] == "block"

    def test_a_headless_top_level_session_is_not_skipped(self, tmp_path, session, empty_bin):
        # LMER_NONINTERACTIVE alone is a cron or scheduled session, which reports
        # to an orchestrator; only the fan-out marker stands the guard down.
        transcript = _write_transcript(tmp_path, MILESTONE_TURN)
        env = _guard_env(empty_bin, session, _channel_dir(tmp_path))
        env["LMER_NONINTERACTIVE"] = "1"
        r = _run_hook({"transcript_path": transcript}, env)
        assert json.loads(r.stdout)["decision"] == "block"

    def test_explicitly_enabled_still_blocks(self, tmp_path, session, empty_bin):
        transcript = _write_transcript(tmp_path, MILESTONE_TURN)
        env = _guard_env(empty_bin, session, _channel_dir(tmp_path))
        env["LMER_SIGNAL_GUARD"] = "1"
        r = _run_hook({"transcript_path": transcript}, env)
        assert json.loads(r.stdout)["decision"] == "block"

    def test_silent_when_stop_hook_active(self, tmp_path, session, empty_bin):
        transcript = _write_transcript(tmp_path, MILESTONE_TURN)
        env = _guard_env(empty_bin, session, _channel_dir(tmp_path))
        r = _run_hook({"transcript_path": transcript, "stop_hook_active": True}, env)
        assert r.returncode == 0
        assert r.stdout.strip() == ""

    def test_silent_without_an_ask_dir(self, tmp_path, session, empty_bin):
        transcript = _write_transcript(tmp_path, MILESTONE_TURN)
        env = _guard_env(empty_bin, session, _channel_dir(tmp_path))
        del env["LMER_ASK_DIR"]
        r = _run_hook({"transcript_path": transcript}, env)
        assert r.returncode == 0
        assert r.stdout.strip() == ""

    @pytest.mark.parametrize("value", ["", "   "])
    def test_silent_on_a_blank_ask_dir(self, tmp_path, session, empty_bin, value):
        transcript = _write_transcript(tmp_path, MILESTONE_TURN)
        env = _guard_env(empty_bin, session, _channel_dir(tmp_path))
        env["LMER_ASK_DIR"] = value
        r = _run_hook({"transcript_path": transcript}, env)
        assert r.returncode == 0
        assert r.stdout.strip() == ""

    def test_silent_when_the_ask_dir_is_missing(self, tmp_path, session, empty_bin):
        transcript = _write_transcript(tmp_path, MILESTONE_TURN)
        env = _guard_env(empty_bin, session, tmp_path / "no-such-channel")
        r = _run_hook({"transcript_path": transcript}, env)
        assert r.returncode == 0
        assert r.stdout.strip() == ""


class TestMainFactsTrigger:
    def test_completed_run_blocks_when_unsignalled(self, tmp_path, session):
        bin_dir = _make_work_cli(
            tmp_path, {"kind": "run", "slug": "s", "completed_run": True,
                       "status": "complete"})
        # No transcript milestone at all: the facts side is what fires.
        transcript = _write_transcript(tmp_path, [_assistant_text("wrapping up")])
        env = _guard_env(bin_dir, session, _channel_dir(tmp_path))
        r = _run_hook({"transcript_path": transcript}, env)
        assert r.returncode == 0
        out = json.loads(r.stdout)
        assert out["decision"] == "block"
        assert "lmer-signal" in out["reason"]

    def test_active_run_is_silent(self, tmp_path, session):
        bin_dir = _make_work_cli(
            tmp_path, {"kind": "run", "completed_run": False, "status": "active"})
        transcript = _write_transcript(tmp_path, [_assistant_text("wrapping up")])
        r = _run_hook({"transcript_path": transcript},
                      _guard_env(bin_dir, session, _channel_dir(tmp_path)))
        assert r.returncode == 0
        assert r.stdout.strip() == ""

    def test_completed_run_suppressed_by_an_open_question(self, tmp_path, session):
        bin_dir = _make_work_cli(tmp_path, {"kind": "run", "completed_run": True})
        transcript = _write_transcript(tmp_path, [_assistant_text("wrapping up")])
        ask_dir = _channel_dir(tmp_path, ["000001" + QUESTION_SUFFIX])
        r = _run_hook({"transcript_path": transcript},
                      _guard_env(bin_dir, session, ask_dir))
        assert r.returncode == 0
        assert r.stdout.strip() == ""

    def test_a_signalled_completion_stays_silent_on_every_later_stop(
        self, tmp_path, session
    ):
        """The run completed and the session signalled it. The completed-run
        fact persists for the rest of the session while the channel-dir signal
        suppressor covers only one stop, so without the transcript's
        ends-signalled state the NEXT stop would demand a second signal for the
        same completion — teaching exactly the double-signalling that degrades
        the channel."""
        bin_dir = _make_work_cli(
            tmp_path, {"kind": "run", "completed_run": True, "status": "complete"})
        transcript = _write_transcript(tmp_path, [
            _assistant_bash("work state set --status=complete", tool_id="t1"),
            _tool_result("run complete", tool_use_id="t1"),
            _assistant_bash('lmer-signal "run complete, MR !221 merged"', tool_id="t2"),
            _tool_result("signal 000001 posted", tool_use_id="t2"),
        ])
        # The signal landed in the channel dir, as it does in a real session.
        ask_dir = _channel_dir(tmp_path, ["000001" + SIGNAL_SUFFIX])
        env = _guard_env(bin_dir, session, ask_dir)

        first = _run_hook({"transcript_path": transcript}, env)
        assert first.stdout.strip() == ""
        # The one that used to block: baseline has advanced, so signal_seen is
        # False, and only the transcript's signalled state holds the facts back.
        second = _run_hook({"transcript_path": transcript}, env)
        assert second.returncode == 0
        assert second.stdout.strip() == ""
        third = _run_hook({"transcript_path": transcript}, env)
        assert third.stdout.strip() == ""

    def test_a_completion_the_session_never_signalled_still_blocks(
        self, tmp_path, session
    ):
        """The ends-signalled skip must not disarm the trigger itself: the same
        setup without the signal call still nudges."""
        bin_dir = _make_work_cli(
            tmp_path, {"kind": "run", "completed_run": True, "status": "complete"})
        transcript = _write_transcript(tmp_path, [_assistant_text("all wrapped up")])
        env = _guard_env(bin_dir, session, _channel_dir(tmp_path))
        assert json.loads(_run_hook({"transcript_path": transcript}, env).stdout)[
            "decision"] == "block"

    def test_work_failure_fails_open(self, tmp_path, session):
        bin_dir = _make_work_cli(tmp_path, {"kind": "run", "completed_run": True},
                                 exit_code=1)
        transcript = _write_transcript(tmp_path, [_assistant_text("wrapping up")])
        r = _run_hook({"transcript_path": transcript},
                      _guard_env(bin_dir, session, _channel_dir(tmp_path)))
        assert r.returncode == 0
        assert r.stdout.strip() == ""

    def test_unparsable_resume_output_fails_open(self, tmp_path, session):
        bin_dir = _make_work_cli(tmp_path, raw="No run context for this container.")
        transcript = _write_transcript(tmp_path, [_assistant_text("wrapping up")])
        r = _run_hook({"transcript_path": transcript},
                      _guard_env(bin_dir, session, _channel_dir(tmp_path)))
        assert r.returncode == 0
        assert r.stdout.strip() == ""

    def test_no_work_on_path_fails_open(self, tmp_path, session, empty_bin):
        transcript = _write_transcript(tmp_path, [_assistant_text("wrapping up")])
        r = _run_hook({"transcript_path": transcript},
                      _guard_env(empty_bin, session, _channel_dir(tmp_path)))
        assert r.returncode == 0
        assert r.stdout.strip() == ""


class TestMainMarker:
    def test_second_stop_on_the_same_milestone_is_silent(self, tmp_path, session,
                                                         empty_bin):
        transcript = _write_transcript(tmp_path, MILESTONE_TURN)
        env = _guard_env(empty_bin, session, _channel_dir(tmp_path))
        first = _run_hook({"transcript_path": transcript}, env)
        assert json.loads(first.stdout)["decision"] == "block"
        second = _run_hook({"transcript_path": transcript}, env)
        assert second.returncode == 0
        assert second.stdout.strip() == ""

    def test_distinct_milestones_nudge_up_to_the_cap(self, tmp_path, session, empty_bin):
        env = _guard_env(empty_bin, session, _channel_dir(tmp_path))
        events = []
        outcomes = []
        for index in range(NUDGE_CAP + 1):
            events = events + [_assistant_bash(MILESTONE_CMD, tool_id=f"t{index}")]
            outcomes.append(
                _run_hook({"transcript_path": _write_transcript(tmp_path, events)},
                          env).stdout.strip())
        for blocked in outcomes[:NUDGE_CAP]:
            assert json.loads(blocked)["decision"] == "block"
        assert outcomes[NUDGE_CAP] == ""  # capped
        marker = json.loads(Path(MARKER_TEMPLATE.format(session=session)).read_text())
        assert marker["nudges"] == NUDGE_CAP
        assert len(marker["keys"]) == NUDGE_CAP

    def test_the_nudge_path_never_regresses_the_baseline(self, tmp_path, session,
                                                         empty_bin):
        # An empty channel dir (signals pruned, or a dir remounted) must not
        # reset a recorded baseline to null: the old signal would read as new
        # again on the next stop and suppress a real milestone.
        Path(MARKER_TEMPLATE.format(session=session)).write_text(
            json.dumps({"keys": [], "nudges": 0, "signal_baseline": 5}))
        transcript = _write_transcript(tmp_path, MILESTONE_TURN)
        r = _run_hook({"transcript_path": transcript},
                      _guard_env(empty_bin, session, _channel_dir(tmp_path)))
        assert json.loads(r.stdout)["decision"] == "block"
        marker = json.loads(Path(MARKER_TEMPLATE.format(session=session)).read_text())
        assert marker["signal_baseline"] == 5

    def test_preseeded_marker_at_the_cap_is_silent(self, tmp_path, session, empty_bin):
        Path(MARKER_TEMPLATE.format(session=session)).write_text(
            json.dumps({"keys": ["a", "b", "c"], "nudges": NUDGE_CAP,
                        "signal_baseline": None}))
        transcript = _write_transcript(tmp_path, MILESTONE_TURN)
        r = _run_hook({"transcript_path": transcript},
                      _guard_env(empty_bin, session, _channel_dir(tmp_path)))
        assert r.returncode == 0
        assert r.stdout.strip() == ""

    def test_unwritable_marker_drops_the_nudge(self, tmp_path, empty_bin):
        # A session id with a slash points the marker into a directory that does
        # not exist, so the bookkeeping write raises: the hook must drop the
        # nudge rather than repeat it on every stop.
        session = f"no-such-dir-{uuid.uuid4().hex}/x"
        transcript = _write_transcript(tmp_path, MILESTONE_TURN)
        r = _run_hook({"transcript_path": transcript},
                      _guard_env(empty_bin, session, _channel_dir(tmp_path)))
        assert r.returncode == 0
        assert r.stdout.strip() == ""

    def test_corrupt_marker_drops_the_nudge(self, tmp_path, session, empty_bin):
        Path(MARKER_TEMPLATE.format(session=session)).write_text("not json{")
        transcript = _write_transcript(tmp_path, MILESTONE_TURN)
        r = _run_hook({"transcript_path": transcript},
                      _guard_env(empty_bin, session, _channel_dir(tmp_path)))
        assert r.returncode == 0
        assert r.stdout.strip() == ""


class TestMarkerIsWrittenAtomically:
    """A half-written marker parses as corrupt, and corrupt disables the guard
    for the rest of the session (read_marker → None → fail open). Fan-out
    children share the marker path, so a torn write is reachable; the swap makes
    the state unreachable instead."""

    def test_a_failed_write_leaves_the_previous_marker_intact(self, tmp_path):
        path = tmp_path / "marker.json"
        assert write_marker(str(path), ["t1"], 1, 3, None) is True
        good = path.read_text()

        # A key json.dump cannot serialize fails mid-write on the temp file.
        assert write_marker(str(path), [{"unserializable"}], 2, 4, None) is False
        assert path.read_text() == good
        assert json.loads(path.read_text())["nudges"] == 1

    def test_a_failed_write_leaves_no_temp_file_behind(self, tmp_path):
        path = tmp_path / "marker.json"
        write_marker(str(path), [], 0, None, None)
        write_marker(str(path), [{"unserializable"}], 1, None, None)
        assert [p.name for p in tmp_path.iterdir()] == ["marker.json"]

    def test_a_successful_write_leaves_no_temp_file_behind(self, tmp_path):
        path = tmp_path / "marker.json"
        for nudges in range(3):
            assert write_marker(str(path), ["t"], nudges, nudges, nudges) is True
        assert [p.name for p in tmp_path.iterdir()] == ["marker.json"]
        assert json.loads(path.read_text()) == {
            "keys": ["t"], "nudges": 2, "signal_baseline": 2, "question_baseline": 2}

    def test_the_replace_is_within_the_target_directory(self, tmp_path):
        # A cross-filesystem rename would not be atomic, so the temp file has to
        # be a sibling of the marker.
        source = (REPO_ROOT / "hooks" / "signal_guard.py").read_text()
        assert 'tmp_path = f"{path}.{os.getpid()}.tmp"' in source
        assert "os.replace(tmp_path, path)" in source


class TestMainFailOpen:
    def test_missing_transcript_path(self, tmp_path, session, empty_bin):
        r = _run_hook({}, _guard_env(empty_bin, session, _channel_dir(tmp_path)))
        assert r.returncode == 0
        assert r.stdout.strip() == ""

    def test_unreadable_transcript(self, tmp_path, session, empty_bin):
        r = _run_hook({"transcript_path": str(tmp_path / "nope.jsonl")},
                      _guard_env(empty_bin, session, _channel_dir(tmp_path)))
        assert r.returncode == 0
        assert r.stdout.strip() == ""

    def test_malformed_stdin(self, tmp_path, session, empty_bin):
        r = _run_hook(None, _guard_env(empty_bin, session, _channel_dir(tmp_path)),
                      raw_stdin="not json{")
        assert r.returncode == 0
        assert r.stdout.strip() == ""

    def test_non_dict_stdin(self, tmp_path, session, empty_bin):
        r = _run_hook(None, _guard_env(empty_bin, session, _channel_dir(tmp_path)),
                      raw_stdin="[1, 2, 3]")
        assert r.returncode == 0
        assert r.stdout.strip() == ""

    def test_empty_stdin(self, tmp_path, session, empty_bin):
        r = _run_hook(None, _guard_env(empty_bin, session, _channel_dir(tmp_path)),
                      raw_stdin="")
        assert r.returncode == 0
        assert r.stdout.strip() == ""

    def test_ask_dir_is_a_file_not_a_directory(self, tmp_path, session, empty_bin):
        not_a_dir = tmp_path / "channel-file"
        not_a_dir.write_text("{}\n")
        transcript = _write_transcript(tmp_path, MILESTONE_TURN)
        r = _run_hook({"transcript_path": transcript},
                      _guard_env(empty_bin, session, not_a_dir))
        assert r.returncode == 0
        assert r.stdout.strip() == ""


# ---- settings.json wiring (drift guard) ---------------------------------------

class TestSettingsWiring:
    def test_stop_hook_registered_in_settings(self):
        settings = json.loads(
            (REPO_ROOT / "agent-files" / "claude" / "settings.json").read_text())
        stop_hooks = settings.get("hooks", {}).get("Stop", [])
        commands = [
            h.get("command", "")
            for group in stop_hooks for h in group.get("hooks", [])
        ]
        assert any("signal_guard.py" in c for c in commands), (
            "Stop hook for signal_guard.py missing from settings.json")

    def test_kill_switch_is_forwarded_into_the_container(self):
        """The switch is documented as settable host-side, and the hook runs in
        the container — without this entry in cli.py's env dict the documented
        opt-out would stop at the boundary."""
        source = (REPO_ROOT / "src" / "lmer_cli" / "cli.py").read_text()
        assert '"LMER_SIGNAL_GUARD": os.environ.get("LMER_SIGNAL_GUARD")' in source, (
            "LMER_SIGNAL_GUARD entry missing from cli.py env dict")


# ---------------------------------------------------------------------------
# #407: lmer-signal grew verbs; only its milestone forms are signals, and the
# bus log is the first evidence source
# ---------------------------------------------------------------------------

from hooks.signal_guard import _is_signal as _is_signal_cmd, read_comms_log  # noqa: E402


class TestSignalVerbs:
    @pytest.mark.parametrize("cmd", [
        'lmer-signal "pushed MR !167"',
        "lmer-signal pushed",
        'lmer-signal milestone "pushed MR !167"',
        "lmer-signal --message-file /tmp/m.txt",
        "cat /tmp/m | lmer-signal --stdin",
        'gate-push && lmer-signal "done"',
        'lmer-signal "note"',  # a milestone whose text is the word note
    ])
    def test_milestone_forms_are_signals(self, cmd):
        assert _is_signal_cmd(cmd) is True

    @pytest.mark.parametrize("cmd", [
        'lmer-signal note "working on the tests"',
        'lmer-signal post "here is the result"',
        'lmer-signal ask "which branch?" --option main',
        "lmer-signal wait 000003",
        "lmer-signal close 000003",
        "lmer-signal list --open",
        'echo "then run lmer-signal when done"',
    ])
    def test_other_verbs_and_mentions_are_not(self, cmd):
        assert _is_signal_cmd(cmd) is False


class TestCommsLogEvidence:
    def _write(self, tmp_path, records):
        path = tmp_path / "messages.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
        return str(path)

    def test_newest_milestone_and_open_question(self, tmp_path):
        path = self._write(tmp_path, [
            {"seq": 1, "id": "s/000001", "kind": "milestone"},
            {"seq": 2, "id": "s/000002", "kind": "question"},
            {"seq": 3, "id": "s/000003", "kind": "note"},
            {"seq": 4, "id": "s/000004", "kind": "milestone"},
            {"seq": 5, "id": "s/000005", "kind": "question"},
            {"seq": 6, "id": "s/000006", "kind": "answer", "in_reply_to": "s/000005"},
        ])
        assert read_comms_log(path) == {"newest_milestone": 4, "newest_open_question": 2}

    def test_a_close_ends_a_question_and_a_late_answer_does_not(self, tmp_path):
        path = self._write(tmp_path, [
            {"seq": 1, "id": "s/000001", "kind": "question"},
            {"seq": 2, "id": "s/000002", "kind": "close", "in_reply_to": "s/000001"},
            {"seq": 3, "id": "s/000003", "kind": "question"},
            {"seq": 4, "id": "s/000004", "kind": "answer", "in_reply_to": "s/000003", "meta": {"late": True}},
        ])
        assert read_comms_log(path) == {"newest_milestone": None, "newest_open_question": 3}

    def test_unreadable_or_torn_lines_fail_open(self, tmp_path):
        assert read_comms_log(str(tmp_path / "absent.jsonl")) is None
        path = tmp_path / "messages.jsonl"
        path.write_text('{"seq": 1, "kind": "milestone"}\n{"seq": 2, "kind": "mil', encoding="utf-8")
        assert read_comms_log(str(path)) == {"newest_milestone": 1, "newest_open_question": None}

    def test_the_hook_prefers_the_bus_log_over_the_ask_dir(self, tmp_path, monkeypatch):
        """With a bus log naming a milestone the ask dir does not have, the
        channel-signal suppressor still fires — the projection may lag."""
        ask_dir = tmp_path / "ask"
        ask_dir.mkdir()
        log = self._write(tmp_path, [{"seq": 7, "id": "s/000007", "kind": "milestone"}])
        marker = tmp_path / "marker.json"
        transcript = tmp_path / "t.jsonl"
        transcript.write_text(
            json.dumps(_assistant_bash(MILESTONE_CMD, tool_id="t1")) + "\n"
            + json.dumps(_tool_result("ok", tool_use_id="t1")) + "\n",
            encoding="utf-8",
        )
        env = {
            **os.environ,
            "LMER_ASK_DIR": str(ask_dir),
            "LMER_COMMS_LOG": log,
            "LMER_SESSION_ID": f"t-{uuid.uuid4().hex}",
        }
        env.pop("LMER_FANOUT_CHILD", None)
        import hooks.signal_guard as guard
        monkeypatch.setattr(guard, "MARKER_TEMPLATE", str(marker).replace("marker", "{session}"))
        result = subprocess.run(
            [sys.executable, str(HOOK)],
            input=json.dumps({"transcript_path": str(transcript)}),
            capture_output=True, text=True, env=env, timeout=30,
        )
        assert result.returncode == 0
        # A signal file newer than the (absent) baseline suppresses this stop.
        assert result.stdout.strip() == ""


# ---- gate-push result records (#706) ----------------------------------------

def _push_record(result="pushed", ts=PUSH_AT, **extra):
    record = {"result": result, "ref": "refs/heads/feature", "remote": "origin",
              "exit_code": 0 if result == "pushed" else 1, "ts": ts}
    record.update(extra)
    return record


def _at(event, timestamp):
    event = dict(event)
    if timestamp is not None:
        event["timestamp"] = timestamp
    return event


def _signal_at(timestamp, tool_id="s1"):
    return [_at(_assistant_bash('lmer-signal "pushed"', tool_id=tool_id), timestamp),
            _tool_result("ok", tool_use_id=tool_id)]


class TestPushRecordMirror:
    """The hook spells push_result's file contract itself; hold the copies together."""

    def test_names_match_the_writer(self):
        assert guard.PUSH_RESULTS_DIR_ENV == push_result.RESULTS_DIR_ENV
        # conftest redirects the writer's module default, so read the source.
        source = Path(push_result.__file__).read_text(encoding="utf-8")
        defaults = [
            node.value.value for node in ast.parse(source).body
            if isinstance(node, ast.Assign)
            and any(getattr(t, "id", None) == "DEFAULT_RESULTS_DIR" for t in node.targets)
        ]
        assert defaults == [guard.PUSH_RESULTS_DEFAULT_DIR]
        assert guard.PUSH_RESULT_FILE_TEMPLATE == push_result.RESULT_FILE_TEMPLATE
        assert set(guard.PUSH_RESULTS) == set(push_result.RESULTS)
        assert guard.PUSH_PUSHED == push_result.PUSHED
        assert guard.PUSH_BLOCKED == push_result.BLOCKED

    def test_a_written_record_reads_back(self, tmp_path, monkeypatch):
        monkeypatch.setenv(push_result.RESULTS_DIR_ENV, str(tmp_path))
        monkeypatch.setenv(push_result.SESSION_ENV, "s-1")
        record = push_result.build(push_result.BLOCKED, ref="refs/heads/x",
                                   remote="origin", detail="checks failed",
                                   exit_code=1)
        assert push_result.append_session_record(record)
        path = tmp_path / guard.PUSH_RESULT_FILE_TEMPLATE.format(session="s-1")
        assert guard.read_push_records(str(path)) == [record]


class TestParseTimestamp:
    @pytest.mark.parametrize("value", [
        "2026-11-13T22:00:00.000Z", "2026-11-13T22:00:00+00:00",
        "2026-11-13T23:00:00.5+01:00",
    ])
    def test_aware_iso_parses(self, value):
        assert guard.parse_timestamp(value) is not None

    @pytest.mark.parametrize("value", [
        None, "", "   ", "yesterday", "2026-11-13T22:00:00", 1731535200, {},
    ])
    def test_anything_else_is_none(self, value):
        assert guard.parse_timestamp(value) is None


class TestReadPushRecords:
    def test_skips_what_it_cannot_place(self, tmp_path):
        path = tmp_path / "r.jsonl"
        good = _push_record()
        path.write_text("\n".join([
            json.dumps(good), "not json", "[]",
            json.dumps(_push_record(result="maybe")),
            json.dumps(_push_record(ts="later")),
            json.dumps({"result": "pushed"}),
        ]) + "\n")
        assert guard.read_push_records(str(path)) == [good]

    def test_a_missing_file_is_no_records(self, tmp_path):
        assert guard.read_push_records(str(tmp_path / "absent.jsonl")) == []

    def test_a_symlink_is_not_followed(self, tmp_path):
        real = tmp_path / "elsewhere.jsonl"
        real.write_text(json.dumps(_push_record()) + "\n")
        (tmp_path / "r.jsonl").symlink_to(real)
        assert guard.read_push_records(str(tmp_path / "r.jsonl")) == []

    def test_a_fifo_is_refused_without_hanging(self, tmp_path):
        os.mkfifo(tmp_path / "r.jsonl")
        assert guard.read_push_records(str(tmp_path / "r.jsonl")) == []

    def test_a_directory_others_can_write_to_is_not_believed(self, tmp_path):
        directory = tmp_path / "shared"
        directory.mkdir()
        (directory / "r.jsonl").write_text(json.dumps(_push_record()) + "\n")
        directory.chmod(0o777)
        assert guard.read_push_records(str(directory / "r.jsonl")) == []

    def test_a_file_owned_by_another_uid_is_not_believed(self, tmp_path, monkeypatch):
        (tmp_path / "r.jsonl").write_text(json.dumps(_push_record()) + "\n")
        uid = os.geteuid()
        monkeypatch.setattr(guard.os, "geteuid", lambda: uid + 1)
        assert guard.read_push_records(str(tmp_path / "r.jsonl")) == []

    def test_the_default_directory_is_per_uid(self, monkeypatch):
        monkeypatch.delenv(guard.PUSH_RESULTS_DIR_ENV, raising=False)
        assert guard.push_results_path("s-1") == (
            f"{guard.PUSH_RESULTS_DEFAULT_DIR}-{os.geteuid()}/s-1.jsonl")


class TestOpenPushRecords:
    LATER = guard.parse_timestamp(AFTER_PUSH)
    EARLIER = guard.parse_timestamp(BEFORE_PUSH)

    def test_no_records(self):
        assert guard.open_push_records([], []) == []

    def test_a_later_signal_accounts_for_a_push(self):
        assert guard.open_push_records([_push_record()], [self.LATER]) == []

    def test_an_earlier_signal_does_not(self):
        assert guard.open_push_records([_push_record()], [self.EARLIER]) == [_push_record()]

    def test_a_signal_without_a_usable_time_does_not(self):
        assert guard.open_push_records([_push_record()], [None]) == [_push_record()]

    @pytest.mark.parametrize("result", ["blocked", "failed"])
    def test_no_signal_clears_a_push_that_did_not_push(self, result):
        # The signal may well have said "pushed": the #706 failure.
        record = _push_record(result=result)
        assert guard.open_push_records([record], [self.LATER]) == [record]

    def test_a_later_push_of_the_same_ref_clears_a_blocked_one(self):
        blocked = _push_record(result="blocked")
        pushed = _push_record(ts=AFTER_PUSH)
        assert guard.open_push_records([blocked, pushed], []) == [pushed]

    @pytest.mark.parametrize("change", [
        {"ref": "refs/tags/v1"}, {"remote": "upstream"}, {"ts": BEFORE_PUSH},
    ])
    def test_only_a_later_push_of_the_same_target_clears_it(self, change):
        blocked = _push_record(result="blocked")
        other = _push_record(**{"ts": AFTER_PUSH, **change})
        assert blocked in guard.open_push_records([blocked, other], [])

    @pytest.mark.parametrize("result", ["blocked", "failed"])
    def test_a_later_refusal_of_the_same_target_replaces_it(self, result):
        first = _push_record(result="blocked")
        retry = _push_record(result=result, ts=AFTER_PUSH)
        assert guard.open_push_records([first, retry], []) == [retry]

    def test_a_later_refusal_does_not_replace_a_failed_push(self):
        # The failed push may have landed; a refusal pushed nothing and says
        # nothing about it, so the "check git ls-remote" reminder stays owed.
        failed = _push_record(result="failed")
        blocked = _push_record(result="blocked", ts=AFTER_PUSH)
        assert guard.open_push_records([failed, blocked], []) == [failed, blocked]

    def test_a_later_failure_replaces_a_failed_push(self):
        failed = _push_record(result="failed")
        retry = _push_record(result="failed", ts=AFTER_PUSH)
        assert guard.open_push_records([failed, retry], []) == [retry]

    def test_a_record_without_a_destination_does_not_supersede_one_with_it(self):
        # gate-push refuses some pushes before it resolves the remote's URLs.
        failed = _push_record(result="failed", dest=["https://h/a.git"])
        later = _push_record(result="failed", ts=AFTER_PUSH)
        assert failed in guard.open_push_records([failed, later], [])
        pushed = _push_record(ts=AFTER_PUSH)
        assert failed in guard.open_push_records([failed, pushed], [])

    def test_the_same_remote_name_in_another_repository_does_not_clear_it(self):
        blocked = _push_record(result="blocked", dest=["https://h/a.git"])
        pushed = _push_record(ts=AFTER_PUSH, dest=["https://h/b.git"])
        assert blocked in guard.open_push_records([blocked, pushed], [])

    def test_a_retry_by_url_clears_a_refusal_by_name(self):
        blocked = _push_record(result="blocked", dest=["https://h/a.git"])
        pushed = _push_record(ts=AFTER_PUSH, remote="https://h/a.git",
                              dest=["https://h/a.git"])
        assert guard.open_push_records([blocked, pushed], []) == [pushed]

    def test_without_both_destinations_the_remote_name_decides(self):
        blocked = _push_record(result="blocked")
        pushed = _push_record(ts=AFTER_PUSH, dest=["https://h/a.git"])
        assert guard.open_push_records([blocked, pushed], []) == [pushed]

    def test_a_refusal_without_a_ref_is_cleared_by_any_ref_to_that_remote(self):
        # A detached HEAD refusal, then `--ref refs/heads/x`.
        blocked = _push_record(result="blocked", ref=None)
        pushed = _push_record(ts=AFTER_PUSH, ref="refs/heads/x")
        assert guard.open_push_records([blocked, pushed], []) == [pushed]

    def test_records_come_back_oldest_first(self):
        new = _push_record(result="blocked")
        old = _push_record(ref="refs/heads/other", ts="2026-11-13T21:00:00+00:00")
        assert guard.open_push_records([new, old], []) == [old, new]


class TestChooseMilestone:
    def test_no_push_keeps_the_text_milestone(self):
        assert guard.choose_milestone(("x", "t1"), None, []) == (("x", "t1"), None)

    def test_a_newer_text_milestone_wins(self):
        text_at = guard.parse_timestamp(AFTER_PUSH)
        assert guard.choose_milestone(("x", "t1"), text_at, [_push_record()]) == \
            (("x", "t1"), None)

    def test_a_text_milestone_of_unknown_time_loses_to_the_push(self):
        milestone, outcome = guard.choose_milestone(("x", "t1"), None, [_push_record()])
        assert milestone[0].startswith("gate-push PUSHED refs/heads/feature")
        assert outcome is None

    @pytest.mark.parametrize("result", ["blocked", "failed"])
    def test_a_push_that_did_not_push_carries_its_result(self, result):
        milestone, outcome = guard.choose_milestone(
            None, None, [_push_record(result=result, detail="checks failed: Python Tests")])
        assert milestone[0] == (f"gate-push {result.upper()} refs/heads/feature -> origin "
                                "(checks failed: Python Tests)")
        assert outcome == result

    def test_a_spent_record_does_not_mask_an_open_one(self):
        pushed = _push_record()
        tag = _push_record(result="blocked", ref="refs/tags/v1", ts=AFTER_PUSH)
        spent = [guard.push_milestone(tag)[1]]
        milestone, outcome = guard.choose_milestone(None, None, [pushed, tag], spent)
        assert milestone == guard.push_milestone(pushed)
        assert outcome is None

    def test_a_spent_text_milestone_does_not_mask_a_push(self):
        text_at = guard.parse_timestamp(AFTER_PUSH)
        blocked = _push_record(result="blocked")
        milestone, outcome = guard.choose_milestone(
            ("x", "t1"), text_at, [blocked], ["t1"])
        assert milestone == guard.push_milestone(blocked)
        assert outcome == "blocked"

    def test_each_record_has_its_own_key(self):
        one = guard.push_milestone(_push_record())[1]
        two = guard.push_milestone(_push_record(ts=AFTER_PUSH))[1]
        tag = guard.push_milestone(_push_record(ref="refs/tags/v1"))[1]
        assert len({one, two, tag}) == 3

    @pytest.mark.parametrize("result", ["blocked", "failed"])
    def test_a_push_that_did_not_push_outranks_newer_milestones(self, result):
        # The turn gets one reminder; only this one stops a false report.
        blocked = _push_record(result=result)
        pushed = _push_record(ref="refs/heads/other", ts=AFTER_PUSH)
        text_at = guard.parse_timestamp("2026-11-13T22:02:00.000Z")
        milestone, outcome = guard.choose_milestone(
            ("x", "t1"), text_at, [blocked, pushed])
        assert milestone == guard.push_milestone(blocked)
        assert outcome == result


class TestNotPushedReason:
    def test_blocked_says_nothing_was_pushed(self):
        reason = guard.build_not_pushed_reason("gate-push BLOCKED x", "blocked")
        assert "nothing was pushed" in reason

    def test_failed_does_not_claim_nothing_was_pushed(self):
        reason = guard.build_not_pushed_reason("gate-push FAILED x", "failed")
        assert "nothing was pushed" not in reason
        assert "git ls-remote" in reason

    @pytest.mark.parametrize("result", ["blocked", "failed"])
    def test_an_operator_refusal_is_left_to_the_operator(self, result):
        reason = guard.build_not_pushed_reason("gate-push x", result)
        assert "allow list" in reason and "do not change it yourself" in reason

    def test_a_channel_signal_does_not_suppress_it(self):
        verdict = evaluate(transcript_milestone=("gate-push BLOCKED", "push:k"),
                           fact_milestone=None, question_seen=False, signal_seen=True,
                           push_outcome="blocked")
        assert verdict["reason"] and verdict["accounted_key"] is None


class TestMainPushRecords:
    """The hook reads gate-push's records, so a blocked push piped through
    `tail` (exit 0 as far as the transcript knows) is reported as blocked."""

    PIPED_PUSH = [
        _at(_assistant_bash("gate-push 2>&1 | tail -5", tool_id="p1"), BEFORE_PUSH),
        _tool_result("GATE-PUSH: BLOCKED (checks failed: Python Tests)", tool_use_id="p1"),
    ]

    def _env(self, tmp_path, session, empty_bin, records=()):
        results = tmp_path / "push-results"
        results.mkdir(mode=0o700, exist_ok=True)
        if records:
            (results / guard.PUSH_RESULT_FILE_TEMPLATE.format(session=session)).write_text(
                "".join(json.dumps(r) + "\n" for r in records))
        env = _guard_env(empty_bin, session, _channel_dir(tmp_path))
        env[guard.PUSH_RESULTS_DIR_ENV] = str(results)
        return env

    def test_a_blocked_push_is_reported_as_blocked(self, tmp_path, session, empty_bin):
        transcript = _write_transcript(tmp_path, self.PIPED_PUSH)
        env = self._env(tmp_path, session, empty_bin, [
            _push_record(result="blocked", detail="checks failed: Python Tests")])
        out = json.loads(_run_hook({"transcript_path": transcript}, env).stdout)
        assert out["decision"] == "block"
        assert "gate-push BLOCKED" in out["reason"]
        assert "nothing was pushed" in out["reason"]
        assert "completed reportable work" not in out["reason"]

    def test_a_blocked_push_is_nudged_once(self, tmp_path, session, empty_bin):
        transcript = _write_transcript(tmp_path, self.PIPED_PUSH)
        env = self._env(tmp_path, session, empty_bin, [_push_record(result="blocked")])
        assert _run_hook({"transcript_path": transcript}, env).stdout.strip()
        assert _run_hook({"transcript_path": transcript}, env).stdout.strip() == ""

    def test_the_command_alone_is_not_a_push(self, tmp_path, session, empty_bin):
        transcript = _write_transcript(tmp_path, self.PIPED_PUSH)
        r = _run_hook({"transcript_path": transcript},
                      self._env(tmp_path, session, empty_bin))
        assert r.stdout.strip() == ""

    def test_a_mention_in_a_brief_is_not_a_push(self, tmp_path, session, empty_bin):
        transcript = _write_transcript(tmp_path, [
            _assistant_bash("lmer-signal post --stdin <<EOF\nthen gate-push the branch\nEOF",
                            tool_id="b1"),
            _tool_result("ok", tool_use_id="b1"),
        ])
        r = _run_hook({"transcript_path": transcript},
                      self._env(tmp_path, session, empty_bin))
        assert r.stdout.strip() == ""

    def test_a_push_from_a_slash_command_is_seen(self, tmp_path, session, empty_bin):
        # /gate-push leaves no Bash tool_use; only the record knows it ran.
        transcript = _write_transcript(tmp_path, [_user_text("/gate-push")])
        env = self._env(tmp_path, session, empty_bin, [_push_record()])
        out = json.loads(_run_hook({"transcript_path": transcript}, env).stdout)
        assert "completed reportable work (gate-push PUSHED refs/heads/feature" in out["reason"]

    def test_a_signal_after_the_push_accounts_for_it(self, tmp_path, session, empty_bin):
        transcript = _write_transcript(tmp_path, self.PIPED_PUSH + _signal_at(AFTER_PUSH))
        env = self._env(tmp_path, session, empty_bin, [_push_record()])
        assert _run_hook({"transcript_path": transcript}, env).stdout.strip() == ""

    def test_a_signal_before_the_push_does_not(self, tmp_path, session, empty_bin):
        transcript = _write_transcript(tmp_path, _signal_at(BEFORE_PUSH) + self.PIPED_PUSH)
        env = self._env(tmp_path, session, empty_bin, [_push_record()])
        out = json.loads(_run_hook({"transcript_path": transcript}, env).stdout)
        assert "gate-push PUSHED" in out["reason"]

    @pytest.mark.parametrize("timestamp", [None, "", "not a time", "2026-11-13T22:01:00"])
    def test_a_signal_without_a_usable_timestamp_does_not(
            self, tmp_path, session, empty_bin, timestamp):
        signal = _signal_at(AFTER_PUSH)
        signal[0].pop("timestamp")
        if timestamp is not None:
            signal[0]["timestamp"] = timestamp
        transcript = _write_transcript(tmp_path, self.PIPED_PUSH + signal)
        env = self._env(tmp_path, session, empty_bin, [_push_record()])
        out = json.loads(_run_hook({"transcript_path": transcript}, env).stdout)
        assert "gate-push PUSHED" in out["reason"]

    def test_another_sessions_records_are_not_read(self, tmp_path, session, empty_bin):
        transcript = _write_transcript(tmp_path, self.PIPED_PUSH)
        env = self._env(tmp_path, "someone-else", empty_bin, [_push_record()])
        env["LMER_SESSION_ID"] = session
        assert _run_hook({"transcript_path": transcript}, env).stdout.strip() == ""

    def test_a_signal_chained_after_the_push_accounts_for_it(
            self, tmp_path, session, empty_bin):
        # The tool_use is written before gate-push runs; the result after.
        transcript = _write_transcript(tmp_path, [
            _at(_assistant_bash('gate-push && lmer-signal "pushed"', tool_id="c1"),
                BEFORE_PUSH),
            _at(_tool_result("GATE-PUSH: PUSHED", tool_use_id="c1"), AFTER_PUSH),
        ])
        env = self._env(tmp_path, session, empty_bin, [_push_record()])
        assert _run_hook({"transcript_path": transcript}, env).stdout.strip() == ""

    def test_a_push_from_before_the_transcript_is_ignored(
            self, tmp_path, session, empty_bin):
        # /clear keeps the session id but starts a transcript without the
        # signal that reported the push.
        transcript = _write_transcript(tmp_path, [
            _at(_user_text("next task"), AFTER_PUSH),
            _assistant_text("on it"),
        ])
        env = self._env(tmp_path, session, empty_bin, [_push_record()])
        assert _run_hook({"transcript_path": transcript}, env).stdout.strip() == ""

    def test_a_spent_push_reminder_does_not_mask_a_newer_milestone(
            self, tmp_path, session, empty_bin):
        env = self._env(tmp_path, session, empty_bin, [_push_record(result="blocked")])
        first = _write_transcript(tmp_path, self.PIPED_PUSH)
        assert "gate-push BLOCKED" in json.loads(
            _run_hook({"transcript_path": first}, env).stdout)["reason"]
        later = _write_transcript(tmp_path, self.PIPED_PUSH + [
            _assistant_bash(MILESTONE_CMD, tool_id="m1"),
            _tool_result("created", tool_use_id="m1"),
        ])
        out = json.loads(_run_hook({"transcript_path": later}, env).stdout)
        assert MILESTONE_LABEL in out["reason"]

    def test_a_signal_after_a_blocked_push_does_not_clear_it(
            self, tmp_path, session, empty_bin):
        # The #706 shape one step on: the agent reads exit 0 and signals "pushed".
        transcript = _write_transcript(tmp_path, self.PIPED_PUSH + _signal_at(AFTER_PUSH))
        env = self._env(tmp_path, session, empty_bin, [_push_record(result="blocked")])
        out = json.loads(_run_hook({"transcript_path": transcript}, env).stdout)
        assert "gate-push BLOCKED" in out["reason"]
        assert "nothing was pushed" in out["reason"]

    def test_a_later_push_of_the_same_ref_clears_the_blocked_one(
            self, tmp_path, session, empty_bin):
        transcript = _write_transcript(tmp_path, self.PIPED_PUSH + _signal_at(
            "2026-11-13T22:02:00.000Z"))
        env = self._env(tmp_path, session, empty_bin, [
            _push_record(result="blocked"), _push_record(ts=AFTER_PUSH)])
        assert _run_hook({"transcript_path": transcript}, env).stdout.strip() == ""

    def test_a_failed_push_is_not_called_nothing_pushed(self, tmp_path, session, empty_bin):
        transcript = _write_transcript(tmp_path, self.PIPED_PUSH)
        env = self._env(tmp_path, session, empty_bin, [_push_record(result="failed")])
        out = json.loads(_run_hook({"transcript_path": transcript}, env).stdout)
        assert "gate-push FAILED" in out["reason"]
        assert "nothing was pushed" not in out["reason"]
        assert "git ls-remote" in out["reason"]

    def test_a_pushed_branch_is_reminded_after_a_newer_blocked_tag(
            self, tmp_path, session, empty_bin):
        transcript = _write_transcript(tmp_path, self.PIPED_PUSH)
        env = self._env(tmp_path, session, empty_bin, [
            _push_record(),
            _push_record(result="blocked", ref="refs/tags/v1", ts=AFTER_PUSH)])
        first = json.loads(_run_hook({"transcript_path": transcript}, env).stdout)
        assert "gate-push BLOCKED refs/tags/v1" in first["reason"]
        second = json.loads(_run_hook({"transcript_path": transcript}, env).stdout)
        assert "completed reportable work (gate-push PUSHED refs/heads/feature" \
            in second["reason"]

    def test_a_blocked_push_outranks_a_newer_text_milestone(
            self, tmp_path, session, empty_bin):
        transcript = _write_transcript(tmp_path, self.PIPED_PUSH + [
            _at(_assistant_bash(MILESTONE_CMD, tool_id="m1"), AFTER_PUSH),
            _tool_result("created", tool_use_id="m1"),
        ])
        env = self._env(tmp_path, session, empty_bin, [_push_record(result="blocked")])
        first = json.loads(_run_hook({"transcript_path": transcript}, env).stdout)
        assert "gate-push BLOCKED" in first["reason"]
        second = json.loads(_run_hook({"transcript_path": transcript}, env).stdout)
        assert MILESTONE_LABEL in second["reason"]

    def test_a_refused_push_then_a_review_reply_in_one_turn(
            self, tmp_path, session, empty_bin):
        # Review round 2's probe. The stop after a block carries
        # stop_hook_active and is never blocked, so the turn's first stop
        # has to be the not-pushed reminder.
        reply = [_at(_assistant_bash(
            "gitlab-review group/proj 1 --reply-thread abc --comment-file r.md",
            tool_id="r1"), AFTER_PUSH), _tool_result("replied", tool_use_id="r1")]
        transcript = _write_transcript(tmp_path, self.PIPED_PUSH + reply)
        env = self._env(tmp_path, session, empty_bin, [_push_record(result="blocked")])
        first = json.loads(_run_hook(
            {"transcript_path": transcript, "stop_hook_active": False}, env).stdout)
        assert "gate-push BLOCKED" in first["reason"]
        assert "nothing was pushed" in first["reason"]
        signalled = _write_transcript(
            tmp_path, self.PIPED_PUSH + reply + _signal_at("2026-11-13T22:02:00.000Z"))
        second = _run_hook(
            {"transcript_path": signalled, "stop_hook_active": True}, env)
        assert second.stdout.strip() == ""

    @pytest.mark.parametrize("newer", ["pushed", "text"])
    def test_a_new_channel_signal_does_not_silence_an_open_blocked_push(
            self, tmp_path, session, empty_bin, newer):
        events = list(self.PIPED_PUSH)
        records = [_push_record(result="blocked")]
        if newer == "pushed":
            records.append(_push_record(ref="refs/heads/other", ts=AFTER_PUSH))
        else:
            events += [_at(_assistant_bash(MILESTONE_CMD, tool_id="m1"), AFTER_PUSH),
                       _tool_result("created", tool_use_id="m1")]
        env = self._env(tmp_path, session, empty_bin, records)
        _channel_dir(tmp_path, ["000001" + SIGNAL_SUFFIX])
        transcript = _write_transcript(tmp_path, events)
        out = json.loads(_run_hook({"transcript_path": transcript}, env).stdout)
        assert "gate-push BLOCKED refs/heads/feature" in out["reason"]

    @pytest.mark.parametrize("newer", ["pushed", "text"])
    def test_the_channel_signal_still_covers_what_it_could_clear(
            self, tmp_path, session, empty_bin, newer):
        # The signal could not silence the blocked push, but the stop after it
        # must not remind about the milestone the signal did report.
        events = list(self.PIPED_PUSH)
        records = [_push_record(result="blocked")]
        if newer == "pushed":
            records.append(_push_record(ref="refs/heads/other", ts=AFTER_PUSH))
        else:
            events += [_at(_assistant_bash(MILESTONE_CMD, tool_id="m1"), AFTER_PUSH),
                       _tool_result("created", tool_use_id="m1")]
        env = self._env(tmp_path, session, empty_bin, records)
        _channel_dir(tmp_path, ["000001" + SIGNAL_SUFFIX])
        transcript = _write_transcript(tmp_path, events)
        first = json.loads(_run_hook({"transcript_path": transcript}, env).stdout)
        assert "gate-push BLOCKED refs/heads/feature" in first["reason"]
        assert _run_hook({"transcript_path": transcript}, env).stdout.strip() == ""

    def test_retries_on_one_target_owe_one_reminder(self, tmp_path, session, empty_bin):
        # Review round 2's probe: three refusals must not spend the cap that a
        # later real milestone needs.
        records = [_push_record(result="blocked", ts=at, detail="checks failed: Python Tests")
                   for at in ("2026-11-13T22:00:00.000Z", "2026-11-13T22:10:00.000Z",
                              "2026-11-13T22:20:00.000Z")]
        env = self._env(tmp_path, session, empty_bin, records)
        transcript = _write_transcript(tmp_path, self.PIPED_PUSH)
        first = json.loads(_run_hook({"transcript_path": transcript}, env).stdout)
        assert "gate-push BLOCKED" in first["reason"]
        assert _run_hook({"transcript_path": transcript}, env).stdout.strip() == ""
        assert _run_hook({"transcript_path": transcript}, env).stdout.strip() == ""
        env = self._env(tmp_path, session, empty_bin, records + [
            _push_record(ref="refs/tags/v1", ts="2026-11-13T22:30:00.000Z")])
        out = json.loads(_run_hook({"transcript_path": transcript}, env).stdout)
        assert "gate-push PUSHED refs/tags/v1" in out["reason"]

    def test_a_refusal_after_the_reminder_is_a_new_attempt(
            self, tmp_path, session, empty_bin):
        # It may have failed for another reason, so it gets its own reminder.
        first = _push_record(result="blocked")
        env = self._env(tmp_path, session, empty_bin, [first])
        transcript = _write_transcript(tmp_path, self.PIPED_PUSH)
        assert _run_hook({"transcript_path": transcript}, env).stdout.strip()
        env = self._env(tmp_path, session, empty_bin, [first, _push_record(
            result="blocked", ts=AFTER_PUSH, detail="push target not on the allow list")])
        out = json.loads(_run_hook({"transcript_path": transcript}, env).stdout)
        assert "not on the allow list" in out["reason"]
