"""gate-push's outcome is readable without its exit status (#706).

A piped or backgrounded gate-push loses the exit code, so every push path ends
with one `GATE-PUSH:` verdict line and one result record, written identically
to the run-state receipt and to the session file the stop hook reads. Exit
codes are pinned alongside: this issue changes how the outcome reads, never
what it is. Real git against a disposable bare remote; only the commit-gate
checks are stubbed.
"""
import json
import os
import stat
import subprocess
from types import SimpleNamespace

import pytest

import work_repo.run_state as run_state
from hooks import signal_guard
from lmer_cli import push_result
from lmer_cli.gates import CheckResult, CheckStatus, GateSystem
from tests.conftest import strip_lmer_env
from tests.test_gate_push_scrub import CRED_URL, CRED_VALUE
from tests.test_gate_push_tag_ref import _load_gate_push_module
from tests.timing_budgets import CLI

SESSION = "pytest-push-result"


def git(repo, *args, check=True):
    return subprocess.run(["git", "-C", str(repo), *args], text=True,
                          capture_output=True, check=check, timeout=CLI)


@pytest.fixture
def push(tmp_path, monkeypatch):
    strip_lmer_env(monkeypatch)
    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    source = tmp_path / "source"
    remote = tmp_path / "remote.git"
    source.mkdir()
    remote.mkdir()
    git(source, "init", "-b", "feature")
    git(remote, "init", "--bare")
    git(source, "config", "user.name", "Push fixture")
    git(source, "config", "user.email", "push@example.com")
    git(source, "config", "core.hooksPath", os.devnull)
    (source / "f").write_text("f\n")
    git(source, "add", "f")
    git(source, "commit", "-m", "f")
    url = "file://localhost" + str(remote)
    git(source, "remote", "add", "origin", url)
    monkeypatch.chdir(source)
    monkeypatch.setenv("LMER_PUSH_ALLOW_LIST", url)

    results = tmp_path / "results"
    results.mkdir()
    monkeypatch.setenv(push_result.RESULTS_DIR_ENV, str(results))
    monkeypatch.setenv(push_result.SESSION_ENV, SESSION)

    module = _load_gate_push_module()
    receipts = []
    monkeypatch.setattr(module, "emit_gate_event",
                        lambda gate, outcome, **kw: receipts.append((gate, outcome, kw)))
    monkeypatch.setattr(GateSystem, "run_commit_gate", lambda self: True)

    def session_records():
        path = results / push_result.RESULT_FILE_TEMPLATE.format(session=SESSION)
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    return SimpleNamespace(
        module=module, source=source, remote=remote, url=url, receipts=receipts,
        head=git(source, "rev-parse", "HEAD").stdout.strip(),
        session_records=session_records,
    )


def _remote_head(push):
    out = git(push.remote, "rev-parse", "--verify", "--quiet", "refs/heads/feature",
              check=False)
    return out.stdout.strip() or None


def _assert_one_record(push, result, exit_code):
    """One receipt, one session record, the same dict in both; returns it."""
    assert len(push.receipts) == 1
    gate, _outcome, fields = push.receipts[0]
    assert gate == "gate-push"
    assert fields["exit_code"] == exit_code
    record = fields["push"]
    assert push.session_records() == [record]
    assert record["result"] == result
    assert record["exit_code"] == exit_code
    return record


def _last_line(capsys):
    return capsys.readouterr().out.rstrip("\n").splitlines()[-1]


def test_a_push_ends_with_pushed_and_its_sha(push, capsys):
    assert push.module.gate_push() == 0

    assert _last_line(capsys) == (
        f"GATE-PUSH: PUSHED refs/heads/feature -> origin @ {push.head}")
    record = _assert_one_record(push, "pushed", 0)
    assert record["sha"] == push.head == _remote_head(push)
    assert record["ref"] == "refs/heads/feature"
    assert record["dest"] == [push.url]


def test_failed_checks_end_with_blocked_and_the_check(push, capsys, monkeypatch):
    def failing(self):
        self.results.append(CheckResult("Python Tests", CheckStatus.FAILED))
        return False

    monkeypatch.setattr(GateSystem, "run_commit_gate", failing)

    assert push.module.gate_push() == 1

    assert _last_line(capsys) == ("GATE-PUSH: BLOCKED refs/heads/feature -> origin "
                                  "(checks failed: Python Tests)")
    record = _assert_one_record(push, "blocked", 1)
    assert "sha" not in record
    assert _remote_head(push) is None


def test_failed_checks_without_a_named_check_still_say_blocked(push, capsys, monkeypatch):
    monkeypatch.setattr(GateSystem, "run_commit_gate", lambda self: False)

    assert push.module.gate_push() == 1
    assert _last_line(capsys).endswith("(checks failed)")
    _assert_one_record(push, "blocked", 1)


def test_an_allow_list_refusal_ends_with_blocked(push, capsys, monkeypatch):
    monkeypatch.setenv("LMER_PUSH_ALLOW_LIST", "example.com/other/repo")

    assert push.module.gate_push() == 1

    assert _last_line(capsys) == ("GATE-PUSH: BLOCKED refs/heads/feature -> origin "
                                  "(push target not on the allow list)")
    record = _assert_one_record(push, "blocked", 1)
    assert record["dest"] == [push.url]
    assert _remote_head(push) is None


def test_a_git_push_failure_ends_with_failed_and_keeps_gits_exit_code(push, capsys):
    hook = push.remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)

    rc = push.module.gate_push()

    assert rc not in (0, None)
    assert _last_line(capsys) == (f"GATE-PUSH: FAILED refs/heads/feature -> origin "
                                  f"(git push exit {rc})")
    _assert_one_record(push, "failed", rc)


def test_a_refused_lease_ends_with_blocked(push, capsys):
    rc = push.module.gate_push(force_with_lease=("refs/heads/feature", "a" * 40))

    assert rc == 1
    line = _last_line(capsys)
    # The destination is known from the arguments before any check runs.
    assert line.startswith(
        "GATE-PUSH: BLOCKED refs/heads/feature -> origin (Force push blocked.")
    record = _assert_one_record(push, "blocked", 1)
    assert "dest" not in record


@pytest.mark.parametrize("dest", ["feature", "refs/tags/v1"])
def test_a_refused_lease_with_a_malformed_dest_records_no_ref(push, capsys, dest):
    # Not the ref a retry would push, so it must not pin the record to one:
    # without a ref, the next push to this remote clears it.
    rc = push.module.gate_push(force_with_lease=(dest, "a" * 40))

    assert rc == 1
    assert _last_line(capsys).startswith("GATE-PUSH: BLOCKED (Force push blocked.")
    record = _assert_one_record(push, "blocked", 1)
    assert record.get("ref") is None


def test_an_approved_lease_clears_the_refused_one(push, capsys, monkeypatch):
    remote_head = push.head
    git(push.source, "push", "origin", "HEAD:refs/heads/feature")
    git(push.source, "commit", "--allow-empty", "-m", "g")
    monkeypatch.setenv("LMER_PUSH_ALLOW_LIST", push.url + "|refs/heads/feature")
    assert push.module.gate_push(force_with_lease=("refs/heads/feature", remote_head)) == 1
    monkeypatch.setenv("LMER_FORCE_PUSH_EXPLICITLY_APPROVED_BY_USER", "1")
    assert push.module.gate_push(force_with_lease=("refs/heads/feature", remote_head)) == 0

    refused, pushed = push.session_records()
    assert (refused["result"], pushed["result"]) == ("blocked", "pushed")
    assert signal_guard.open_push_records([refused, pushed], []) == [pushed]


def test_the_same_remote_name_in_another_checkout_does_not_clear_it(
        push, capsys, monkeypatch, tmp_path):
    other_remote = tmp_path / "other.git"
    other_remote.mkdir()
    git(other_remote, "init", "--bare")
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(push.source), str(other))
    other_url = "file://localhost" + str(other_remote)
    git(other, "remote", "set-url", "origin", other_url)
    git(other, "checkout", "-q", "-B", "feature")

    monkeypatch.setenv("LMER_PUSH_ALLOW_LIST", "example.com/other/repo")
    assert push.module.gate_push() == 1
    monkeypatch.setenv("LMER_PUSH_ALLOW_LIST", f"{push.url},{other_url}")
    monkeypatch.chdir(other)
    assert push.module.gate_push() == 0

    blocked, pushed = push.session_records()
    assert (blocked["ref"], blocked["remote"]) == (pushed["ref"], pushed["remote"])
    assert blocked in signal_guard.open_push_records([blocked, pushed], [])
    assert _remote_head(push) is None


def test_an_unresolvable_remote_ends_with_blocked(push, capsys):
    assert push.module.gate_push(remote="nowhere") == 1
    assert _last_line(capsys) == (
        "GATE-PUSH: BLOCKED (cannot resolve remote 'nowhere')")
    _assert_one_record(push, "blocked", 1)


def test_a_credential_url_never_reaches_the_verdict_or_the_record(push, capsys,
                                                                   monkeypatch):
    monkeypatch.setenv("LMER_PUSH_ALLOW_LIST", "example.com/other/repo")

    assert push.module.gate_push(remote=CRED_URL) == 1

    out = capsys.readouterr().out
    assert CRED_VALUE not in out
    record = _assert_one_record(push, "blocked", 1)
    assert CRED_VALUE not in json.dumps(record)
    assert "git.example.com/group/project" in record["remote"]


def test_no_session_means_no_session_file_but_still_a_verdict(push, capsys, monkeypatch):
    monkeypatch.delenv(push_result.SESSION_ENV)

    assert push.module.gate_push() == 0
    assert _last_line(capsys).startswith("GATE-PUSH: PUSHED")
    assert push.session_records() == []
    assert push.receipts[0][2]["push"]["result"] == "pushed"


def test_inspecting_a_lease_prints_no_verdict(push, capsys):
    assert push.module.inspect_lease("origin", "refs/heads/feature") in (0, 1)
    assert "GATE-PUSH:" not in capsys.readouterr().out
    assert push.receipts == []
    assert push.session_records() == []


class TestRecord:
    def test_an_unknown_result_is_refused(self):
        with pytest.raises(ValueError):
            push_result.build("maybe", ref=None, remote="origin", exit_code=1)

    def test_verdict_line_without_a_ref(self):
        record = push_result.build(push_result.BLOCKED, ref=None, remote="origin",
                                   detail="cannot resolve the current branch",
                                   exit_code=1)
        assert push_result.verdict_line(record) == (
            "GATE-PUSH: BLOCKED (cannot resolve the current branch)")

    def test_a_session_id_cannot_name_another_directory(self, monkeypatch, tmp_path):
        monkeypatch.setenv(push_result.RESULTS_DIR_ENV, str(tmp_path))
        assert push_result.session_result_path("../escape") is None
        assert push_result.session_result_path("") is None
        assert push_result.session_result_path("..") is None
        assert push_result.session_result_path("s-1") == tmp_path / "s-1.jsonl"

    def test_the_default_directory_is_per_uid(self, monkeypatch, tmp_path):
        monkeypatch.delenv(push_result.RESULTS_DIR_ENV, raising=False)
        monkeypatch.setattr(push_result, "DEFAULT_RESULTS_DIR", str(tmp_path / "base"))
        assert push_result.results_dir() == tmp_path / f"base-{os.geteuid()}"

    def test_the_verdict_is_one_physical_line(self):
        record = push_result.build(
            push_result.BLOCKED, ref="refs/heads/x", remote="origin", exit_code=1,
            detail="lock failed\r\nGATE-PUSH: PUSHED refs/heads/x -> origin\x1b[0m\u2028")
        line = push_result.verdict_line(record)
        assert len(line.splitlines()) == 1 and "\x1b" not in line
        assert line.startswith("GATE-PUSH: BLOCKED refs/heads/x -> origin (lock failed ")
        assert "\n" in record["detail"]


class TestSessionFile:
    """The session file has a predictable name, so it goes through #262's
    private_tmp helpers; what the hook reads back must be ours."""

    RECORD = {"result": "pushed", "exit_code": 0, "ts": "2026-11-13T22:00:00.000+00:00"}

    @pytest.fixture
    def path(self, tmp_path, monkeypatch):
        directory = tmp_path / "results"
        monkeypatch.setenv(push_result.RESULTS_DIR_ENV, str(directory))
        monkeypatch.setenv(push_result.SESSION_ENV, "s-1")
        return directory / "s-1.jsonl"

    def test_the_directory_is_created_owner_only(self, path):
        assert push_result.append_session_record(self.RECORD)
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert signal_guard.read_push_records(str(path)) == [self.RECORD]

    def test_loose_modes_found_there_are_tightened(self, path):
        path.parent.mkdir()
        path.write_text("")
        path.chmod(0o666)
        path.parent.chmod(0o777)
        assert push_result.append_session_record(self.RECORD)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700

    def test_a_symlink_at_the_name_is_refused(self, path, tmp_path):
        path.parent.mkdir(mode=0o700)
        target = tmp_path / "elsewhere"
        target.write_text("")
        path.symlink_to(target)
        assert not push_result.append_session_record(self.RECORD)
        assert target.read_text() == ""

    def test_a_fifo_at_the_name_does_not_hang_the_push(self, path):
        path.parent.mkdir(mode=0o700)
        os.mkfifo(path)
        assert not push_result.append_session_record(self.RECORD)

    def test_a_symlinked_directory_is_refused(self, path, tmp_path):
        real = tmp_path / "real"
        real.mkdir(mode=0o700)
        path.parent.symlink_to(real)
        assert not push_result.append_session_record(self.RECORD)
        assert list(real.iterdir()) == []


def test_the_real_receipt_and_the_session_file_hold_the_same_record(
        push, capsys, monkeypatch, tmp_path):
    """Through the real emit_gate_event: its own redaction must find nothing
    left to change, even when the ref the agent typed carries a credential."""
    appended = []
    monkeypatch.setattr(run_state, "run_dir", lambda: tmp_path)
    monkeypatch.setattr(run_state, "_state_path", lambda rdir: tmp_path / "state.yaml")
    monkeypatch.setattr(run_state, "append_event",
                        lambda rdir, kind, note=None, data=None: appended.append(data))
    monkeypatch.setattr(push.module, "emit_gate_event", run_state.emit_gate_event)

    assert push.module.gate_push(ref=CRED_URL + ":refs/heads/x") == 1

    out = capsys.readouterr().out
    assert CRED_VALUE not in out.splitlines()[-1]
    [record] = push.session_records()
    assert CRED_VALUE not in json.dumps(record)
    assert appended[0]["push"] == record


def test_an_unexpected_error_still_ends_with_a_verdict(push, capsys, monkeypatch):
    def broken(self):
        raise RuntimeError("boom")

    monkeypatch.setattr(GateSystem, "run_commit_gate", broken)

    assert push.module.gate_push() == 1
    assert _last_line(capsys) == ("GATE-PUSH: BLOCKED refs/heads/feature -> origin "
                                  "(unexpected error: RuntimeError)")
    _assert_one_record(push, "blocked", 1)


def test_an_error_after_the_push_started_is_failed(push, capsys, monkeypatch):
    def unreachable(target_ref, remote):
        raise OSError("connection reset")

    monkeypatch.setattr(push.module, "ordinary_push", unreachable)

    assert push.module.gate_push() == 1
    assert _last_line(capsys) == ("GATE-PUSH: FAILED refs/heads/feature -> origin "
                                  "(connection reset)")
    _assert_one_record(push, "failed", 1)


def test_a_leased_push_names_the_pinned_source(push, capsys, monkeypatch):
    remote_head = push.head
    (push.source / "g").write_text("g\n")
    git(push.source, "add", "g")
    git(push.source, "commit", "-m", "g")
    git(push.source, "push", "origin", "HEAD~1:refs/heads/feature")
    head = git(push.source, "rev-parse", "HEAD").stdout.strip()
    monkeypatch.setenv("LMER_PUSH_ALLOW_LIST", push.url + "|refs/heads/feature")
    monkeypatch.setenv("LMER_FORCE_PUSH_EXPLICITLY_APPROVED_BY_USER", "1")

    rc = push.module.gate_push(force_with_lease=("refs/heads/feature", remote_head))

    assert rc == 0
    assert _last_line(capsys) == (
        f"GATE-PUSH: PUSHED refs/heads/feature -> origin @ {head}")
    record = _assert_one_record(push, "pushed", 0)
    assert record["sha"] == head == _remote_head(push)


def test_the_pushed_sha_is_the_source_before_the_push(push, capsys, monkeypatch):
    # A pre-push hook that moves the branch: git sends what it resolved first.
    hooks = push.source.parent / "hooks"
    hooks.mkdir()
    (hooks / "pre-push").write_text(
        "#!/bin/sh\ngit commit -q --allow-empty -m moved >/dev/null\nexit 0\n")
    (hooks / "pre-push").chmod(0o755)
    git(push.source, "config", "core.hooksPath", str(hooks))

    assert push.module.gate_push() == 0

    record = _assert_one_record(push, "pushed", 0)
    assert record["sha"] == push.head == _remote_head(push)
    assert git(push.source, "rev-parse", "HEAD").stdout.strip() != push.head


def test_a_push_whose_success_line_cannot_print_is_still_pushed(push, capsys, monkeypatch):
    def print_or_break(*args, **kwargs):
        if args and "Push successful" in str(args[0]):
            raise BrokenPipeError(32, "Broken pipe")
        print(*args, **kwargs)

    monkeypatch.setattr(push.module, "print", print_or_break, raising=False)

    # Exit 1, as this print failing always gave; the record says it landed.
    assert push.module.gate_push() == 1
    assert _last_line(capsys) == (f"GATE-PUSH: PUSHED refs/heads/feature -> origin "
                                  f"@ {push.head} (then BrokenPipeError)")
    record = _assert_one_record(push, "pushed", 1)
    assert record["sha"] == _remote_head(push)


@pytest.mark.parametrize("exc, code", [
    (KeyboardInterrupt(), 130), (SystemExit(3), 3), (SystemExit(None), 0),
])
def test_an_interrupt_is_recorded_and_re_raised(push, capsys, monkeypatch, exc, code):
    def interrupted(target_ref, remote):
        raise exc

    monkeypatch.setattr(push.module, "ordinary_push", interrupted)

    with pytest.raises(type(exc)):
        push.module.gate_push()
    assert _last_line(capsys) == (f"GATE-PUSH: FAILED refs/heads/feature -> origin "
                                  f"(interrupted: {type(exc).__name__})")
    _assert_one_record(push, "failed", code)


def test_a_multi_line_error_still_ends_with_one_verdict_line(push, capsys, monkeypatch):
    def unreachable(target_ref, remote):
        raise OSError("fatal: line one\nGATE-PUSH: PUSHED refs/heads/feature -> origin")

    monkeypatch.setattr(push.module, "ordinary_push", unreachable)

    assert push.module.gate_push() == 1
    assert _last_line(capsys) == (
        "GATE-PUSH: FAILED refs/heads/feature -> origin (fatal: line one "
        "GATE-PUSH: PUSHED refs/heads/feature -> origin)")
    record = _assert_one_record(push, "failed", 1)
    assert "\n" in record["detail"]


def test_the_fallback_record_is_still_readable_by_the_hook(push, capsys, monkeypatch):
    def broken_build(*args, **kwargs):
        raise TypeError("boom")

    monkeypatch.setattr(push_result, "build", broken_build)

    assert push.module.gate_push() == 0
    assert _last_line(capsys) == "GATE-PUSH: PUSHED"
    record = _assert_one_record(push, "pushed", 0)
    path = push_result.session_result_path()
    assert signal_guard.read_push_records(str(path)) == [record]
