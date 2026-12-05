"""Tests for the durable run-state kernel (work_repo.run_state)."""
import importlib.machinery
import importlib.util
import json
import os
import threading
import types
from pathlib import Path

import pytest
import yaml

from work_repo import run_state
from tests.conftest import strip_lmer_env
from tests.timing_budgets import JOIN, QUIET


@pytest.fixture(autouse=True)
def _clean_lmer_env(monkeypatch):
    """Strip LMER_* env vars so the host's real env can't leak in."""
    strip_lmer_env(monkeypatch)


@pytest.fixture
def run_env(monkeypatch, tmp_path):
    """Set the full env trio + task context; return the expected run dir base."""
    monkeypatch.setenv("LMER_WORK_REPO_PATH", str(tmp_path))
    monkeypatch.setenv("LMER_REPO_HOST", "git.example.com")
    monkeypatch.setenv("LMER_REPO_PROJECT", "org/repo")
    monkeypatch.setenv("LMER_TASK", "develop")
    monkeypatch.setenv("LMER_TASK_TARGET", "https://git.example.com/org/repo/-/issues/123")
    monkeypatch.setenv("LMER_SESSION_ID", "s-test-1")
    return tmp_path / "git.example.com" / "org/repo" / "runs"


class TestDeriveSlug:
    def test_issue_url(self, run_env):
        assert run_state.derive_slug() == "develop-issue-123"

    def test_mr_url(self, run_env, monkeypatch):
        monkeypatch.setenv("LMER_TASK", "review")
        monkeypatch.setenv(
            "LMER_TASK_TARGET", "https://git.example.com/org/repo/-/merge_requests/456"
        )
        assert run_state.derive_slug() == "review-mr-456"

    def test_work_items_url_normalizes_to_issue(self, run_env, monkeypatch):
        monkeypatch.setenv(
            "LMER_TASK_TARGET", "https://git.example.com/org/repo/-/work_items/70"
        )
        assert run_state.derive_slug() == "develop-issue-70"

    def test_branch_target(self, run_env, monkeypatch):
        monkeypatch.setenv("LMER_TASK_TARGET", "feature/foo bar")
        assert run_state.derive_slug() == "develop-feature-foo-bar"

    def test_no_target_is_bare_taskdef(self, run_env, monkeypatch):
        monkeypatch.setenv("LMER_TASK", "chat")
        monkeypatch.delenv("LMER_TASK_TARGET")
        assert run_state.derive_slug() == "chat"

    def test_explicit_args_override_env(self, run_env):
        assert run_state.derive_slug("review", "https://x/org/p/pull/9") == "review-pr-9"


class TestPaths:
    def test_runs_base(self, run_env):
        assert run_state.runs_base() == run_env

    def test_runs_base_none_without_project(self, monkeypatch, tmp_path):
        monkeypatch.setenv("LMER_WORK_REPO_PATH", str(tmp_path))
        assert run_state.runs_base() is None

    def test_run_dir(self, run_env):
        assert run_state.run_dir() == run_env / "develop-issue-123"

    def test_run_dir_none_without_context(self):
        assert run_state.run_dir() is None

    def test_run_rel_path(self, run_env):
        assert run_state.run_rel_path() == "git.example.com/org/repo/runs/develop-issue-123"

    def test_run_rel_path_none_without_context(self):
        assert run_state.run_rel_path() is None

    def test_run_rel_for_dir_name(self, run_env):
        """Staging a run dir by NAME — the vacated address a re-slug leaves
        behind, which no resolver can name once the fresh run owns the slug."""
        assert run_state.run_rel_for_dir_name("release-repo--declined") == \
            "git.example.com/org/repo/runs/release-repo--declined"

    def test_run_rel_for_dir_name_none_without_context(self):
        assert run_state.run_rel_for_dir_name("anything") is None

    def test_run_rel_path_candidates_is_built_on_it(self, run_env):
        """One owner for the shape: the candidates are the same construction
        applied to the resolved dir and the bare slug."""
        assert run_state.run_rel_path_candidates() == [
            run_state.run_rel_for_dir_name("develop-issue-123"),
        ]

    def test_run_rel_path_candidates_empty_without_context(self):
        assert run_state.run_rel_path_candidates() == []


class TestSessionId:
    def test_from_env(self, run_env):
        assert run_state.current_session_id() == "s-test-1"

    def test_unknown_when_unset(self):
        assert run_state.current_session_id() == "unknown"


class TestWrittenByLaunch:
    """Which finished run a launch wrote, asked of the ids the kernel
    records (issue #172)."""

    @staticmethod
    def _finished_reslugged_run(base, monkeypatch, writer):
        """A complete release that vacated `release`, whose only record of its
        writer is the `session` stamp on its events."""
        if writer is None:
            monkeypatch.delenv("LMER_SESSION_ID", raising=False)
        else:
            monkeypatch.setenv("LMER_SESSION_ID", writer)
        rdir = base / "release-v0.6.0"
        rdir.mkdir(parents=True)
        state = run_state.seed_state("release-v0.6.0", "release", "")
        state["status"] = "complete"
        state["reslugged_from"] = ["release"]
        run_state.write_state(rdir, state)
        run_state.append_event(rdir, "run_seeded")
        monkeypatch.delenv("LMER_SESSION_ID", raising=False)
        return rdir, state

    def test_a_contextless_writer_is_nobodys_launch(self, run_env, monkeypatch):
        """Every contextless invocation stamps `unknown`, so a `--session
        unknown` must not claim the run one of them finished."""
        rdir, state = self._finished_reslugged_run(run_env, monkeypatch, None)
        assert {e["session"] for e in run_state.read_events(rdir, last_n=0)} == {
            run_state.UNKNOWN_SESSION_ID}

        assert run_state._written_by_launch(rdir, state, "unknown") is False
        assert run_state.find_successor_run_dir("release", session="unknown") is None

    def test_an_unknown_launch_id_matches_nothing_either(self, run_env, monkeypatch):
        rdir, state = self._finished_reslugged_run(run_env, monkeypatch, None)
        monkeypatch.setenv("LMER_SESSION_ID", "unknown")

        assert run_state._written_by_launch(rdir, state) is False

    def test_a_named_writer_still_matches_by_its_events(self, run_env, monkeypatch):
        rdir, state = self._finished_reslugged_run(run_env, monkeypatch, "s-rel-1")

        assert run_state._written_by_launch(rdir, state, "s-rel-1") is True
        assert run_state.find_successor_run_dir("release", session="s-rel-1") == rdir


class TestStateIO:
    def test_seed_shape(self, run_env):
        state = run_state.seed_state("develop-issue-123", "develop", "https://x/-/issues/123")
        assert state["schema"] == 1  # legacy records retain their format
        assert state["slug"] == "develop-issue-123"
        assert state["name"] is None
        assert state["taskdef"] == "develop"
        assert state["target"] == "https://x/-/issues/123"
        assert state["status"] == "in-progress"
        assert state["phase"] is None
        assert state["stop_reason"] is None
        assert state["critical_error"] is None
        assert state["open_question"] is None
        assert state["goal"] is None
        assert state["estimate"] is None
        assert state["artifacts"] == {}
        assert state["owner"] is None
        assert state["created"].endswith("Z")
        assert state["updated"] == state["created"]

    def test_write_then_load_roundtrip(self, run_env, tmp_path):
        rdir = tmp_path / "r"
        state = run_state.seed_state("s", "develop", "t")
        run_state.write_state(rdir, state)
        loaded = run_state.load_state(rdir)
        assert loaded["slug"] == "s"
        assert not list(rdir.glob(".state.yaml.*.tmp"))  # no tmp file left behind

    def test_write_bumps_updated(self, run_env, tmp_path, monkeypatch):
        rdir = tmp_path / "r"
        state = run_state.seed_state("s", "develop", "t")
        monkeypatch.setattr(run_state, "utc_now_iso", lambda: "2027-01-01T00:00:00Z")
        run_state.write_state(rdir, state)
        assert run_state.load_state(rdir)["updated"] == "2027-01-01T00:00:00Z"

    def test_load_missing_returns_none(self, run_env, tmp_path):
        assert run_state.load_state(tmp_path / "nowhere") is None

    def test_load_corrupt_backs_up_and_raises(self, run_env, tmp_path):
        rdir = tmp_path / "r"
        rdir.mkdir()
        (rdir / "state.yaml").write_text("{ this is: not: valid yaml [")
        with pytest.raises(run_state.RunStateError):
            run_state.load_state(rdir)
        assert not (rdir / "state.yaml").exists()
        assert list(rdir.glob("state.yaml.bad-*")), "corrupt file must be backed up"

    def test_load_non_dict_backs_up_and_raises(self, run_env, tmp_path):
        rdir = tmp_path / "r"
        rdir.mkdir()
        (rdir / "state.yaml").write_text("- just\n- a list\n")
        with pytest.raises(run_state.RunStateError):
            run_state.load_state(rdir)
        assert list(rdir.glob("state.yaml.bad-*"))

    def test_load_schema_too_new_raises_without_touching_file(self, run_env, tmp_path):
        rdir = tmp_path / "r"
        rdir.mkdir()
        (rdir / "state.yaml").write_text("schema: 999\nslug: s\n")
        with pytest.raises(run_state.RunStateError, match="read-only"):
            run_state.load_state(rdir)
        assert (rdir / "state.yaml").exists()  # too-new is refusal, not corruption

    def test_load_non_numeric_schema_backs_up_and_raises(self, run_env, tmp_path):
        rdir = tmp_path / "r"
        rdir.mkdir()
        (rdir / "state.yaml").write_text("schema: abc\nslug: s\n")
        with pytest.raises(run_state.RunStateError):
            run_state.load_state(rdir)
        assert list(rdir.glob("state.yaml.bad-*"))


class TestLegacyStateMigration:
    """Lazy migration of pre-rename runs: state.yml is read when state.yaml
    is absent, and the first write moves it aside as state.yml.migrated."""

    def test_mutation_writes_yaml_not_yml(self, run_env, tmp_path):
        rdir = tmp_path / "r"
        run_state.write_state(rdir, run_state.seed_state("s", "develop", "t"))
        assert (rdir / "state.yaml").exists()
        assert not (rdir / "state.yml").exists()

    def test_load_falls_back_to_legacy_yml(self, run_env, tmp_path):
        rdir = tmp_path / "r"
        rdir.mkdir()
        (rdir / "state.yml").write_text("schema: 1\nslug: legacy-run\n")
        assert run_state.load_state(rdir)["slug"] == "legacy-run"

    def test_yaml_wins_over_leftover_legacy(self, run_env, tmp_path):
        # A crash between writing state.yaml and renaming state.yml must
        # never make the stale legacy contents readable again.
        rdir = tmp_path / "r"
        rdir.mkdir()
        (rdir / "state.yml").write_text("schema: 1\nslug: stale\n")
        (rdir / "state.yaml").write_text("schema: 1\nslug: current\n")
        assert run_state.load_state(rdir)["slug"] == "current"

    def test_first_write_migrates_legacy_aside(self, run_env, tmp_path):
        rdir = tmp_path / "r"
        rdir.mkdir()
        (rdir / "state.yml").write_text("schema: 1\nslug: legacy-run\n")
        state = run_state.load_state(rdir)
        run_state.write_state(rdir, state)
        assert not (rdir / "state.yml").exists()
        assert (rdir / "state.yml.migrated").exists()
        assert run_state.load_state(rdir)["slug"] == "legacy-run"

    def test_corrupt_backup_named_after_file_actually_read(self, run_env, tmp_path):
        rdir = tmp_path / "r"
        rdir.mkdir()
        (rdir / "state.yml").write_text("{ this is: not: valid yaml [")
        with pytest.raises(run_state.RunStateError, match="state.yml"):
            run_state.load_state(rdir)
        assert not (rdir / "state.yml").exists()
        assert list(rdir.glob("state.yml.bad-*"))
        assert not list(rdir.glob("state.yaml.bad-*"))


# --- concurrent writers of the authoritative files --------------------------
#
# Single-writer discipline (spec §3.4, issue #89) is a contract on the
# destination: state.yaml and ledger.yaml are only ever written by write_state()
# and write_ledger(). It is not a promise that one thread of one process is ever
# inside them — a session writing run state while `work session-start` writes it,
# or a second agent in the same run, is two writers on one path — and these two
# files are what the fleet view and reviewers read.

#: Rows per payload: enough that records lost to a truncation are countable, and
#: enough yaml (~25 KB) that the split in the gated writer below sits where the
#: real buffered writer would already have put bytes on disk.
ATOMIC_ROWS = 100

#: The two writers, with the file each publishes and the schema it accepts.
ATOMIC_WRITERS = {
    "state": (run_state.write_state, run_state.STATE_FILE, 1),
    "ledger": (
        run_state.write_ledger,
        run_state.LEDGER_FILE,
        run_state.LEDGER_SCHEMA_VERSION,
    ),
}


def _bulky_payload(owner: str, schema: int, rows: int = ATOMIC_ROWS) -> dict:
    """A payload big enough that losing part of it is visible, and attributable."""
    return {
        "schema": schema,
        "slug": f"{owner}-run",
        "tasks": {
            f"T{index}": {"status": "done", "owner": owner, "note": owner * 40}
            for index in range(rows)
        },
    }


@pytest.mark.parametrize("which", sorted(ATOMIC_WRITERS))
def test_atomic_write_temp_carries_the_writers_process_and_thread(
    which, tmp_path, monkeypatch
):
    """Two writers must never derive one temp path.

    The pid alone keeps two processes apart and says nothing about two threads of
    one process; neither was here before. Matches the shape
    :func:`lmer_platform.store.write_json` settled on, so a reader of one knows
    the other.
    """
    write, filename, schema = ATOMIC_WRITERS[which]
    rdir = tmp_path / "r"
    # Every path this writer writes through, unfiltered: filtering on the shape
    # being asserted would let a wrongly named temp vanish from the list instead
    # of failing a check.
    written = []
    real_write_text = Path.write_text

    def capture(self, *args, **kwargs):
        written.append(self)
        return real_write_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", capture)
    write(rdir, _bulky_payload("solo", schema))

    assert len(written) == 1, written
    tmp = written[0]
    assert tmp.parent == rdir, "a rename out of the directory is a copy, not atomic"
    assert tmp.name.startswith("."), f"a visible temp reads as {filename}"
    assert tmp.name.endswith(".tmp")
    parts = tmp.name.split(".")
    assert str(os.getpid()) in parts, "two processes must still not collide"
    assert str(threading.get_ident()) in parts, "nor two threads of one process"


@pytest.mark.parametrize("which", sorted(ATOMIC_WRITERS))
def test_a_second_writer_cannot_hole_what_the_first_publishes(
    which, tmp_path, monkeypatch
):
    """The damage a shared temp path does, held open instead of raced for.

    Losing a write is the harmless outcome. What persists is a second writer's
    truncation landing in the *middle* of the first's file — the first then
    renames the hole over the authoritative file and reports success — and a
    writer renaming a temp another writer has not finished. So the second writer
    is held with its truncation done and its fd open across the first's rename,
    which is the interleaving in question, rather than trusting a one-CPU
    scheduler to produce it.

    The checkout lock (``work_repo.transactions``) now serializes callers of the
    decorated writer, so two locked writers can no longer interleave at all.
    What this test proves is the layer beneath it: the atomic publish that is
    the only defence where the lock does not reach — a tree that is no
    checkout, a host process with no work repo, a writer from another process
    that never took the lock. So it drives the writer beneath the transaction
    boundary. The lock's own guarantee is the next test's.
    """
    write, filename, schema = ATOMIC_WRITERS[which]
    write = write.__wrapped__
    rdir = tmp_path / "r"
    first_is_mid_file = threading.Event()
    second_holds_its_temp = threading.Event()
    published = threading.Event()
    payloads, temps, flushed, errors = {}, {}, [], []
    real_open = Path.open

    def gated_write_text(self, data, encoding=None, errors=None, newline=None):
        """:meth:`Path.write_text` with one pause added.

        Same shape as the real one — a single open (which truncates), sequential
        writes, close — split at a flush boundary the buffered writer produces on
        its own for a payload this size. Splitting it here makes the moment
        deterministic; it does not create it.
        """
        name = threading.current_thread().name
        payloads[name] = data
        if name == "second":
            # Nothing to lose until the other writer has bytes on disk.
            first_is_mid_file.wait(timeout=JOIN)
        half = len(data) // 2
        with real_open(self, "w", encoding=encoding) as fh:
            # The truncation is here: with a shared temp name, this is what lands
            # in the middle of the other writer's file.
            fh.write(data[:half])
            fh.flush()
            temps[name] = self
            if name == "first":
                flushed.append(self.stat().st_size)
                first_is_mid_file.set()
                second_holds_its_temp.wait(timeout=JOIN)
            else:
                second_holds_its_temp.set()
                # Hold the fd open across the other writer's rename.
                published.wait(timeout=JOIN)
            fh.write(data[half:])

    monkeypatch.setattr(Path, "write_text", gated_write_text)

    def run(name):
        try:
            # The second payload is deliberately the shorter one: its truncation
            # then ends before the first writer's offset, so the bytes between
            # read back as NULs — the hole T59 measured on a published file —
            # instead of being papered over by a same-sized payload.
            rows = ATOMIC_ROWS if name == "first" else ATOMIC_ROWS // 4
            write(rdir, _bulky_payload(name, schema, rows))
        except BaseException as exc:  # pragma: no cover - a failure prints why
            errors.append(exc)

    first = threading.Thread(target=run, args=("first",), name="first")
    second = threading.Thread(target=run, args=("second",), name="second")
    first.start()
    second.start()
    first.join(timeout=JOIN)

    assert not first.is_alive(), "the first writer never published"
    assert not errors, errors
    assert second.is_alive(), "the second writer was supposed to still be holding on"
    # Read here, not at the end: this is the moment a fleet-view poll would land
    # in, with the other writer's fd still open on a file that has been renamed.
    mid_race = (rdir / filename).read_bytes()
    published.set()
    second.join(timeout=JOIN)

    assert flushed and flushed[0] > 0, (
        "the first writer had nothing on disk yet, so this proved nothing"
    )
    assert b"\x00" not in mid_race, "a hole is what a second writer's truncation leaves"
    rows = yaml.safe_load(mid_race)["tasks"]
    assert len(rows) == ATOMIC_ROWS, f"{ATOMIC_ROWS - len(rows)} records lost"
    assert {row["owner"] for row in rows.values()} == {"first"}
    assert mid_race == payloads["first"].encode(), (
        f"what was published is not what the writer wrote ({len(mid_race)} bytes)"
    )
    # The second writer publishes last, whole, and leaves nothing behind.
    assert (rdir / filename).read_bytes() == payloads["second"].encode()
    assert list(rdir.glob(".*.tmp")) == [], "a temp outlived the race"
    # The mechanism behind all of the above, named last: a failure here with the
    # assertions above passing means the temps collided harmlessly this time.
    assert temps["first"] != temps["second"], "both writers derived one temp path"
    # The writers' own verdict last of all — a raise here is the symptom of the
    # tear above, and reading it first would hide what was published.
    assert not errors, errors


@pytest.mark.parametrize("which", sorted(ATOMIC_WRITERS))
def test_the_checkout_lock_holds_the_second_writer_until_the_first_publishes(
    which, run_env, tmp_path, monkeypatch
):
    """Above the atomic writer sits the checkout lock: on a tree inside the
    configured checkout (``run_env`` points it at ``tmp_path``) a second
    writer does not even open its temp until the first has published. The
    first is held mid-file, with bytes on disk, while the second is asked to
    write; the second's only chance to run is after the first's rename.
    """
    write, filename, schema = ATOMIC_WRITERS[which]
    rdir = tmp_path / "r"
    first_is_mid_file = threading.Event()
    release_first = threading.Event()
    reached_write, errors = [], []
    real_write_text = Path.write_text

    def gated_write_text(self, data, encoding=None, errors=None, newline=None):
        name = threading.current_thread().name
        reached_write.append(name)
        if name == "first":
            first_is_mid_file.set()
            release_first.wait(timeout=JOIN)
        return real_write_text(self, data, encoding=encoding)

    monkeypatch.setattr(Path, "write_text", gated_write_text)

    def run(name):
        try:
            write(rdir, _bulky_payload(name, schema, ATOMIC_ROWS // 4))
        except BaseException as exc:  # pragma: no cover - a failure prints why
            errors.append(exc)

    first = threading.Thread(target=run, args=("first",), name="first")
    second = threading.Thread(target=run, args=("second",), name="second")
    first.start()
    assert first_is_mid_file.wait(timeout=JOIN), "the first writer never got going"
    second.start()
    # An absence window: the second writer must not reach its write while the
    # first holds the checkout.
    second.join(timeout=QUIET)
    assert reached_write == ["first"], reached_write
    assert second.is_alive(), "the second writer finished while the first held the lock"
    release_first.set()
    first.join(timeout=JOIN)
    second.join(timeout=JOIN)
    assert not first.is_alive() and not second.is_alive()
    assert not errors, errors
    assert reached_write == ["first", "second"]
    rows = yaml.safe_load((rdir / filename).read_bytes())["tasks"]
    assert {row["owner"] for row in rows.values()} == {"second"}
    assert list(rdir.glob(".*.tmp")) == [], "a temp outlived the handover"


class TestEvents:
    def test_append_and_read(self, run_env, tmp_path):
        rdir = tmp_path / "r"
        run_state.append_event(rdir, "run_seeded")
        run_state.append_event(rdir, "phase", note="interview")
        run_state.append_event(rdir, "gate", note="gate-check: pass", data={"rc": 0})
        events = run_state.read_events(rdir, last_n=0)
        assert [e["type"] for e in events] == ["run_seeded", "phase", "gate"]
        assert events[0]["session"] == "s-test-1"
        assert events[0]["ts"].endswith("Z")
        assert events[1]["note"] == "interview"
        assert events[2]["data"] == {"rc": 0}
        assert "note" not in events[0]  # optional fields omitted when unset

    def test_read_last_n(self, run_env, tmp_path):
        rdir = tmp_path / "r"
        for i in range(10):
            run_state.append_event(rdir, f"t{i}")
        events = run_state.read_events(rdir, last_n=3)
        assert [e["type"] for e in events] == ["t7", "t8", "t9"]

    def test_read_missing_file(self, run_env, tmp_path):
        assert run_state.read_events(tmp_path / "nowhere") == []

    def test_torn_line_is_skipped(self, run_env, tmp_path):
        rdir = tmp_path / "r"
        run_state.append_event(rdir, "good")
        with open(rdir / "events.jsonl", "a") as fh:
            fh.write('{"ts": "torn...\n')
        run_state.append_event(rdir, "also_good")
        events = run_state.read_events(rdir, last_n=0)
        assert [e["type"] for e in events] == ["good", "also_good"]

    def test_empty_but_set_optional_fields_persisted(self, run_env, tmp_path):
        rdir = tmp_path / "r"
        run_state.append_event(rdir, "t", note="", data={})
        event = run_state.read_events(rdir, last_n=0)[0]
        assert event["note"] == ""
        assert event["data"] == {}


def _state(**overrides):
    base = run_state.seed_state("develop-issue-123", "develop", "https://x/-/issues/123")
    base.update(overrides)
    return base


class TestDecide:
    def test_no_state(self):
        d = run_state.decide(None, [], "s-1")
        assert d == {"kind": "none"}

    def test_in_progress_question(self):
        state = _state(phase="interview", stop_reason="question", goal="align approach")
        events = [{"ts": "2026-07-03T10:00:00Z", "session": "s-0", "type": "phase", "note": "interview"}]
        d = run_state.decide(state, events, "s-1")
        assert d["kind"] == "run"
        assert d["phase"] == "interview"
        assert d["stop_reason"] == "question"
        assert d["goal"] == "align approach"
        assert d["recent_events"] == events
        assert d["warnings"] == []

    def test_completed_run(self):
        d = run_state.decide(_state(status="complete", stop_reason="complete"), [], "s-1")
        assert d["status"] == "complete"
        assert d["completed_run"] is True

    def test_archived_run_flagged_completed(self):
        # `archived` still resolves at session start until the external
        # cleaner moves the dir — a finished run either way (#96 follow-up).
        d = run_state.decide(_state(status="archived"), [], "s-1")
        assert d["status"] == "archived"
        assert d["completed_run"] is True

    def test_in_progress_not_flagged_completed(self):
        d = run_state.decide(_state(), [], "s-1")
        assert d["completed_run"] is False

    def test_critical_error_carried(self):
        state = _state(stop_reason="critical_error",
                       critical_error={"summary": "boom", "detail": "trace"})
        d = run_state.decide(state, [], "s-1")
        assert d["critical_error"]["summary"] == "boom"

    def test_open_question_carried(self):
        state = _state(stop_reason="question", open_question="sqlite or postgres?")
        d = run_state.decide(state, [], "s-1")
        assert d["open_question"] == "sqlite or postgres?"

    def test_legacy_state_without_open_question_key(self):
        state = _state(stop_reason="question")
        del state["open_question"]  # pre-#97 state.yaml files lack the key entirely
        d = run_state.decide(state, [], "s-1")
        assert d["open_question"] is None

    def test_fresh_foreign_claim_warns_live(self):
        state = _state(owner={"session_id": "s-other", "claimed_at": "2026-07-03T11:30:00Z"})
        d = run_state.decide(state, [], "s-1", now="2026-07-03T12:00:00Z")
        assert any("another live session" in w for w in d["warnings"])

    def test_stale_foreign_claim_warns_stale(self):
        state = _state(owner={"session_id": "s-other", "claimed_at": "2026-07-03T01:00:00Z"})
        d = run_state.decide(state, [], "s-1", now="2026-07-03T12:00:00Z")
        assert any("stale" in w for w in d["warnings"])

    def test_own_claim_no_warning(self):
        state = _state(owner={"session_id": "s-1", "claimed_at": "2026-07-03T11:59:00Z"})
        d = run_state.decide(state, [], "s-1", now="2026-07-03T12:00:00Z")
        assert d["warnings"] == []

    def test_name_passed_through(self):
        d = run_state.decide(_state(name="hunt the seg fault"), [], "s-1")
        assert d["name"] == "hunt the seg fault"

    def test_unset_name_passed_through_as_none(self):
        d = run_state.decide(_state(), [], "s-1")
        assert d["name"] is None

    def test_legacy_state_without_name_key(self):
        state = _state()
        del state["name"]  # pre-name state.yaml files lack the key entirely
        d = run_state.decide(state, [], "s-1")
        assert d["name"] is None

    def test_default_now_fallback_classifies_fresh_claim(self):
        state = _state(owner={"session_id": "s-other",
                              "claimed_at": run_state.utc_now_iso()})
        d = run_state.decide(state, [], "s-1")
        assert any("another live session" in w for w in d["warnings"])

    def test_estimate_carried(self):
        state = _state(estimate={"sessions": 3, "time": "4h"})
        d = run_state.decide(state, [], "s-1")
        assert d["estimate"] == {"sessions": 3, "time": "4h"}

    def test_legacy_state_without_estimate_key(self):
        state = _state()
        del state["estimate"]  # pre-#99 state.yaml files lack the key entirely
        d = run_state.decide(state, [], "s-1")
        assert d["estimate"] is None

    def test_sessions_used_threaded_through(self):
        # decide() stays IO-free — the caller counts and passes it in.
        d = run_state.decide(_state(), [], "s-1", sessions_used=2)
        assert d["sessions_used"] == 2

    def test_sessions_used_defaults_to_none(self):
        d = run_state.decide(_state(), [], "s-1")
        assert d["sessions_used"] is None

    def test_claim_none_without_claim_block(self):
        # Non-release runs never carry a claim block (RUN-STATE.md §7) —
        # the additive `claim` key reads None and the owner branch above
        # stays their only warning source (byte-identical semantics;
        # the enforced-claim branch is covered in test_work_repo_run_claim).
        d = run_state.decide(_state(), [], "s-1")
        assert d["claim"] is None

    def test_release_claim_verdict_carried(self):
        state = _state(claim={"session_id": "s-other",
                              "claimed_at": "2026-07-03T11:30:00Z"})
        d = run_state.decide(state, [], "s-1", now="2026-07-03T12:00:00Z")
        assert d["claim"]["verdict"] == run_state.CLAIM_FOREIGN_LIVE
        assert any("release claim" in w for w in d["warnings"])

    def test_release_record_none_without_release_run(self):
        # Non-release runs never pass a record (release-flow §3) — the
        # additive `release` key reads None and the brief renders no
        # release block (byte-identity covered in
        # test_work_repo_release_brief).
        d = run_state.decide(_state(), [], "s-1")
        assert d["release"] is None


class TestCountSessionStarts:
    def test_counts_only_session_starts(self):
        events = [
            {"type": "run_seeded"},
            {"type": "session_start"},
            {"type": "phase", "note": "interview"},
            {"type": "session_end"},
            {"type": "session_start"},
        ]
        assert run_state.count_session_starts(events) == 2

    def test_empty_is_zero(self):
        assert run_state.count_session_starts([]) == 0

    def test_tolerates_non_dict_entries(self):
        assert run_state.count_session_starts(
            ["torn", None, {"type": "session_start"}]) == 1


class TestFormatEstimate:
    def test_both_parts(self):
        assert run_state.format_estimate(
            {"sessions": 3, "time": "4h"}) == "~3 sessions / 4h"

    def test_sessions_only(self):
        assert run_state.format_estimate({"sessions": 2, "time": None}) == "~2 sessions"

    def test_singular_session(self):
        assert run_state.format_estimate({"sessions": 1, "time": None}) == "~1 session"

    def test_time_only(self):
        assert run_state.format_estimate({"sessions": None, "time": "2d"}) == "2d"

    def test_none_and_malformed_degrade_to_none(self):
        assert run_state.format_estimate(None) is None
        assert run_state.format_estimate("3 sessions") is None
        assert run_state.format_estimate({}) is None
        assert run_state.format_estimate({"sessions": None, "time": None}) is None
        # Hand-edited junk must never break the brief.
        assert run_state.format_estimate({"sessions": True, "time": ""}) is None
        assert run_state.format_estimate({"sessions": -1}) is None


class TestFormatBrief:
    def test_none_brief(self):
        text = run_state.format_brief({"kind": "none"})
        assert "fresh run" in text.lower()

    def test_run_brief_mentions_key_fields(self):
        state = _state(phase="interview", stop_reason="question", goal="align",
                       artifacts={"spec": "spec.md"})
        events = [{"ts": "2026-07-03T10:00:00Z", "session": "s-0",
                   "type": "phase", "note": "interview"}]
        d = run_state.decide(state, events, "s-1")
        text = run_state.format_brief(d)
        assert "develop-issue-123" in text
        assert "interview" in text
        assert "question" in text
        assert "spec.md" in text
        assert "align" in text

    def test_brief_header_without_name_unchanged(self):
        d = run_state.decide(_state(), [], "s-1")
        text = run_state.format_brief(d)
        assert text.splitlines()[0] == "Run: develop-issue-123 (status: in-progress)"

    def test_brief_header_renders_name_first_when_set(self):
        d = run_state.decide(_state(name="hunt the seg fault"), [], "s-1")
        text = run_state.format_brief(d)
        assert text.splitlines()[0] == (
            "Run: hunt the seg fault (slug: develop-issue-123, status: in-progress)"
        )

    def test_a_dir_name_half_that_disagrees_with_the_name_is_shown(self):
        """T19(1): a post-freeze `work name` leaves a stale `--<name>` suffix."""
        d = run_state.decide(_state(name="new"), [], "s-1")
        text = run_state.format_brief(d, dir_name="s-1--old")
        assert text.splitlines()[0] == (
            "Run: new (dir: s-1--old, slug: develop-issue-123, status: in-progress)"
        )

    def test_an_unsuffixed_unfrozen_dir_is_not_a_mismatch(self):
        d = run_state.decide(_state(name="new"), [], "s-1")
        text = run_state.format_brief(d, dir_name="s-1")
        assert text.splitlines()[0] == (
            "Run: new (slug: develop-issue-123, status: in-progress)"
        )

    def test_an_unnamed_legacy_brief_header_stays_byte_identical(self):
        d = run_state.decide(_state(), [], "s-1")
        text = run_state.format_brief(d, dir_name="develop-issue-123")
        assert text.splitlines()[0] == "Run: develop-issue-123 (status: in-progress)"

    def test_the_continuation_route_quotes_a_query_target(self):
        """T18: a route printed from the brief must be pasteable, so a target
        with `&` or `?` is shell-quoted."""
        route = run_state.continuation_route(
            "chat", "https://gitlab.example.com/g/p/-/issues?label_name=bug&state=opened", "ab" * 16
        )
        assert route == (
            "lmer chat 'https://gitlab.example.com/g/p/-/issues?label_name=bug&state=opened' "
            "--source-session " + "ab" * 16
        )

    def test_brief_tolerates_non_dict_critical_error(self):
        state = _state(stop_reason="critical_error", critical_error="oops")
        d = run_state.decide(state, [], "s-1")
        text = run_state.format_brief(d)
        assert "oops" in text

    def test_completed_brief_with_seed_renders_seed_path(self):
        d = run_state.decide(_state(status="complete", stop_reason="complete"), [], "s-1")
        text = run_state.format_brief(d, seed="pick up issue 97 next")
        assert "COMPLETED RUN" in text
        assert "Seed provided (LMER_START_PROMPT): pick up issue 97 next" in text
        assert 'work goal "<seed>"' in text
        assert "work state set --status=in-progress --stop-reason=none" in text

    def test_completed_brief_seed_excerpt_truncated(self):
        d = run_state.decide(_state(status="complete", stop_reason="complete"), [], "s-1")
        text = run_state.format_brief(d, seed="x" * 200)
        assert "x" * 120 + "…" in text
        assert "x" * 121 not in text

    def test_completed_brief_multiline_seed_collapsed_to_one_line(self):
        d = run_state.decide(_state(status="complete", stop_reason="complete"), [], "s-1")
        text = run_state.format_brief(d, seed="pick up\nissue 97\n\n  next")
        assert "Seed provided (LMER_START_PROMPT): pick up issue 97 next" in text

    def test_archived_brief_renders_direction_contract(self):
        d = run_state.decide(_state(status="archived"), [], "s-1")
        text = run_state.format_brief(d)
        assert "COMPLETED RUN" in text
        assert "work state set --stop-reason=question" in text

    def test_completed_brief_without_seed_renders_ask_or_stop(self):
        d = run_state.decide(_state(status="complete", stop_reason="complete"), [], "s-1")
        text = run_state.format_brief(d)
        assert "COMPLETED RUN" in text
        assert 'work state set --stop-reason=question --question "<text>"' in text
        assert "never proceed on a guess" in text

    def test_schema_two_completed_brief_names_the_continuation_route(self):
        """D14: a schema-2 finished record is continued as a new execution,
        addressed by its uid — never reopened in place."""
        uid = "ab" * 16
        state = _state(status="complete", stop_reason="complete")
        state["schema"] = 2
        state["session"] = {"uid": uid}
        state["taskdef"] = "chat"
        state["target"] = ""
        d = run_state.decide(state, [], "s-1")
        assert d["session_uid"] == uid and d["schema"] == 2
        text = run_state.format_brief(d, seed="go")
        assert f"--source-session {uid}" in text
        assert "work state set --status=in-progress" not in text
        assert "Seed provided (LMER_START_PROMPT): go" in text

    def test_schema_two_completed_brief_renders_a_nonempty_target(self):
        uid = "cd" * 16
        target = "https://gitlab.example.com/g/p/-/merge_requests/9"
        state = _state(status="complete")
        state["schema"] = 2
        state["session"] = {"uid": uid}
        state["taskdef"] = "review"
        state["target"] = target
        text = run_state.format_brief(run_state.decide(state, [], "s-1"))
        assert f"lmer review {target} --source-session {uid}" in text

    def test_legacy_completed_brief_stays_byte_identical(self):
        d = run_state.decide(_state(status="complete", stop_reason="complete"), [], "s-1")
        text = run_state.format_brief(d, seed="go")
        assert "work state set --status=in-progress --stop-reason=none" in text
        assert "--source-session" not in text

    def test_in_progress_brief_has_no_completed_directive(self):
        d = run_state.decide(_state(), [], "s-1")
        text = run_state.format_brief(d, seed="a seed that must not surface")
        assert "COMPLETED RUN" not in text
        assert "Seed provided" not in text

    def test_open_question_renders_first(self):
        state = _state(stop_reason="question", open_question="sqlite or postgres?")
        text = run_state.format_brief(run_state.decide(state, [], "s-1"))
        lines = text.splitlines()
        assert lines[0] == "❓ OPEN QUESTION (answer before anything else):"
        assert lines[1] == "sqlite or postgres?"
        assert lines[2] == ""
        assert lines[3].startswith("Run: develop-issue-123")

    def test_no_question_block_without_recorded_question(self):
        state = _state(stop_reason="question")  # pre-#97 stop: text never recorded
        text = run_state.format_brief(run_state.decide(state, [], "s-1"))
        assert "OPEN QUESTION" not in text
        assert text.splitlines()[0].startswith("Run:")

    def test_no_question_block_when_stop_reason_moved_on(self):
        # decide() passes open_question through verbatim; the brief only
        # surfaces it while the run is actually stopped on it.
        state = _state(stop_reason="yield", open_question="stale?")
        text = run_state.format_brief(run_state.decide(state, [], "s-1"))
        assert "OPEN QUESTION" not in text

    def test_completed_run_with_open_question_orders_blocks(self):
        # Interplay with the #96 directive: question block first, then the
        # header, then the completed-run directive.
        state = _state(status="complete", stop_reason="question",
                       open_question="reopen or archive?")
        text = run_state.format_brief(run_state.decide(state, [], "s-1"))
        q_at = text.index("OPEN QUESTION")
        header_at = text.index("Run: develop-issue-123")
        directive_at = text.index("COMPLETED RUN")
        assert q_at < header_at < directive_at

    def test_answered_question_leads_brief(self):
        # Issue #98: a just-applied answer (LMER_ANSWER at session start) is
        # the new direction — the pair leads everything else the brief says.
        d = run_state.decide(_state(), [], "s-1")  # question already cleared
        text = run_state.format_brief(
            d, answered={"question": "sqlite or postgres?", "answer": "postgres"}
        )
        lines = text.splitlines()
        assert lines[0] == "✅ ANSWERED QUESTION (this run's blocking question has its answer):"
        assert lines[1] == "Q: sqlite or postgres?"
        assert lines[2] == "A: postgres"
        assert lines[3] == "Proceed accordingly — record the follow-up goal/phase as you go."
        assert lines[4] == ""
        assert lines[5].startswith("Run: develop-issue-123")

    def test_answered_question_with_no_recorded_text_leads_with_the_answer(self):
        # T24: a question stop that never recorded its text is answerable, and
        # the answer is still the direction — there is just no Q line to print,
        # since "Q: None" would read as the question rather than its absence.
        d = run_state.decide(_state(), [], "s-1")
        text = run_state.format_brief(
            d, answered={"question": None, "answer": "postgres"}
        )
        lines = text.splitlines()
        assert lines[0].startswith("✅ ANSWERED QUESTION")
        assert "never recorded" in lines[0]
        assert lines[1] == "A: postgres"
        assert lines[2] == "Proceed accordingly — record the follow-up goal/phase as you go."
        assert lines[3] == ""
        assert lines[4].startswith("Run: develop-issue-123")
        assert "Q:" not in text

    def test_no_answered_block_by_default(self):
        text = run_state.format_brief(run_state.decide(_state(), [], "s-1"))
        assert "ANSWERED QUESTION" not in text

    def test_estimate_line_with_used_count(self):
        state = _state(estimate={"sessions": 3, "time": "4h"})
        d = run_state.decide(state, [], "s-1", sessions_used=2)
        text = run_state.format_brief(d)
        assert "Estimate: ~3 sessions / 4h — used: 2 sessions" in text

    def test_estimate_line_without_used_count(self):
        # sessions_used=None (caller didn't count) — the used part is absent.
        state = _state(estimate={"sessions": 3, "time": "4h"})
        text = run_state.format_brief(run_state.decide(state, [], "s-1"))
        assert "Estimate: ~3 sessions / 4h" in text
        assert "used:" not in text

    def test_estimate_line_time_only(self):
        state = _state(estimate={"sessions": None, "time": "2d"})
        d = run_state.decide(state, [], "s-1", sessions_used=1)
        assert "Estimate: 2d — used: 1 session" in run_state.format_brief(d)

    def test_no_estimate_line_without_estimate(self):
        d = run_state.decide(_state(), [], "s-1", sessions_used=2)
        assert "Estimate:" not in run_state.format_brief(d)

    def test_estimate_line_placed_after_phase_line(self):
        state = _state(estimate={"sessions": 2, "time": None}, goal="ship it")
        text = run_state.format_brief(run_state.decide(state, [], "s-1"))
        lines = text.splitlines()
        assert lines[0].startswith("Run:")
        assert lines[1].startswith("Phase:")
        assert lines[2] == "Estimate: ~2 sessions"
        assert lines[3] == "Goal: ship it"

    def test_no_release_block_for_non_release_run(self):
        # No record passed in (every non-release run) → no release block;
        # the byte-identity proof lives in test_work_repo_release_brief.
        text = run_state.format_brief(run_state.decide(_state(), [], "s-1"))
        assert "Release:" not in text


class TestAnswerQuestion:
    """run_state.answer_question — resume-on-answer (issue #98)."""

    def _asked(self, tmp_path, **overrides):
        rdir = tmp_path / "r"
        state = _state(stop_reason="question",
                       open_question="sqlite or postgres?", **overrides)
        run_state.write_state(rdir, state)
        return rdir, state

    def test_clears_question_and_stop_reason(self, run_env, tmp_path):
        rdir, state = self._asked(tmp_path)
        updated = run_state.answer_question(rdir, state, "postgres")
        assert updated["open_question"] is None
        assert updated["stop_reason"] is None
        on_disk = run_state.load_state(rdir)  # persisted via the single writer
        assert on_disk["open_question"] is None
        assert on_disk["stop_reason"] is None

    def test_event_carries_both_texts(self, run_env, tmp_path):
        rdir, state = self._asked(tmp_path)
        run_state.answer_question(rdir, state, "postgres")
        event = run_state.read_events(rdir, last_n=0)[-1]
        assert event["type"] == "question_answered"
        assert event["data"] == {"question": "sqlite or postgres?",
                                 "answer": "postgres"}

    def test_texts_are_redacted(self, run_env, tmp_path, monkeypatch):
        rdir, state = self._asked(tmp_path)
        monkeypatch.setattr(run_state, "redact_secrets", lambda s: "<redacted>")
        run_state.answer_question(rdir, state, "token=hunter2")
        data = run_state.read_events(rdir, last_n=0)[-1]["data"]
        assert data == {"question": "<redacted>", "answer": "<redacted>"}

    def test_in_progress_status_kept(self, run_env, tmp_path):
        rdir, state = self._asked(tmp_path)
        assert run_state.answer_question(rdir, state, "postgres")["status"] == "in-progress"

    def test_completed_run_status_preserved(self, run_env, tmp_path):
        # An answered question never silently reopens a completed run —
        # the #96 directive governs reopening.
        rdir, state = self._asked(tmp_path, status="complete")
        updated = run_state.answer_question(rdir, state, "archive it")
        assert updated["status"] == "complete"
        assert run_state.load_state(rdir)["status"] == "complete"

    @pytest.mark.parametrize("stop_reason", [None, "yield", "paused", "complete"])
    def test_no_question_and_no_question_stop_raises(self, run_env, tmp_path, stop_reason):
        # Nothing was asked, so there is nothing an answer resolves — unchanged
        # by T24, which widened the *question stop*, not the verb.
        rdir = tmp_path / "r"
        state = _state(stop_reason=stop_reason)
        run_state.write_state(rdir, state)
        with pytest.raises(run_state.RunStateError, match="no open question"):
            run_state.answer_question(rdir, state, "nothing was asked")

    def test_question_stop_with_no_recorded_text_is_answerable(self, run_env, tmp_path):
        # T24: `work state set --stop-reason=question` without `--question` is
        # the common shape in the wild; refusing it dropped the answer and left
        # the run blocked. The stop is the fact the answer resolves.
        rdir = tmp_path / "r"
        state = _state(stop_reason="question")
        run_state.write_state(rdir, state)

        updated = run_state.answer_question(rdir, state, "postgres")

        assert updated["stop_reason"] is None
        assert updated["open_question"] is None
        assert run_state.load_state(rdir)["stop_reason"] is None
        event = run_state.read_events(rdir, last_n=0)[-1]
        assert event["type"] == "question_answered"
        assert event["data"] == {"question": None, "answer": "postgres"}
        assert event["note"] == "postgres"

    def test_a_text_less_answer_is_still_redacted(self, run_env, tmp_path, monkeypatch):
        # The null question must not take the answer's redaction with it.
        rdir = tmp_path / "r"
        state = _state(stop_reason="question")
        run_state.write_state(rdir, state)
        monkeypatch.setattr(run_state, "redact_secrets", lambda s: "<redacted>")

        run_state.answer_question(rdir, state, "token=hunter2")

        assert run_state.read_events(rdir, last_n=0)[-1]["data"] == {
            "question": None, "answer": "<redacted>",
        }

    @pytest.mark.parametrize("stop_reason", [None, "yield"])
    def test_a_recorded_question_is_answerable_whatever_the_stop_reason(
        self, run_env, tmp_path, stop_reason
    ):
        # Pre-T24 behaviour, kept: a recorded question outliving its stop (a
        # hand-edited or legacy state) is still answerable, and the event keeps
        # the shape it always had.
        rdir = tmp_path / "r"
        state = _state(stop_reason=stop_reason, open_question="sqlite or postgres?")
        run_state.write_state(rdir, state)

        run_state.answer_question(rdir, state, "postgres")

        assert run_state.read_events(rdir, last_n=0)[-1]["data"] == {
            "question": "sqlite or postgres?", "answer": "postgres",
        }


class TestEmitGateEvent:
    def test_emits_when_run_exists(self, run_env, tmp_path):
        rdir = run_state.run_dir()
        run_state.write_state(rdir, run_state.seed_state("develop-issue-123", "develop", "t"))
        run_state.emit_gate_event("gate-check", "pass")
        events = run_state.read_events(rdir, last_n=0)
        assert events[-1]["type"] == "gate"
        assert events[-1]["note"] == "gate-check: pass"

    def test_silent_without_run(self, run_env, capsys):
        run_state.emit_gate_event("gate-check", "fail")  # no state.yaml seeded
        rdir = run_state.run_dir()
        assert not (rdir / "events.jsonl").exists()
        assert capsys.readouterr().out == ""

    def test_silent_without_context(self, capsys):
        run_state.emit_gate_event("gate-push", "pass")  # no env at all
        assert capsys.readouterr().out == ""

    def test_never_raises(self, run_env, monkeypatch):
        monkeypatch.setattr(run_state, "append_event",
                            lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
        rdir = run_state.run_dir()
        run_state.write_state(rdir, run_state.seed_state("s", "develop", "t"))
        run_state.emit_gate_event("gate-commit", "bypass")  # must not raise

    def test_minimal_receipt_payload(self, run_env):
        """gate/outcome are always in data; unmeasured fields stay absent."""
        rdir = run_state.run_dir()
        run_state.write_state(rdir, run_state.seed_state("develop-issue-123", "develop", "t"))
        run_state.emit_gate_event("gate-check", "fail")
        event = run_state.read_events(rdir, last_n=0)[-1]
        assert event["note"] == "gate-check: fail"
        assert event["data"] == {"gate": "gate-check", "outcome": "fail"}

    def test_full_receipt_payload(self, run_env):
        rdir = run_state.run_dir()
        run_state.write_state(rdir, run_state.seed_state("develop-issue-123", "develop", "t"))
        run_state.emit_gate_event(
            "gate-commit", "pass",
            exit_code=0,
            duration_s=12.34,
            summary="1397 passed in 41.8s",
            argv=["gate-commit", "-m", "msg"],
            commit_sha="a" * 40,
        )
        event = run_state.read_events(rdir, last_n=0)[-1]
        assert event["note"] == "gate-commit: pass"
        assert event["data"] == {
            "gate": "gate-commit",
            "outcome": "pass",
            "exit_code": 0,
            "duration_s": 12.3,  # rounded to one decimal
            "summary": "1397 passed in 41.8s",
            "argv": ["gate-commit", "-m", "msg"],
            "commit_sha": "a" * 40,
        }

    def test_test_scope_and_targets_are_recorded(self, run_env):
        """A narrowed run is a pass with exit code 0 exactly like a full one,
        so the receipt has to carry the difference as data (#269)."""
        rdir = run_state.run_dir()
        run_state.write_state(rdir, run_state.seed_state("develop-issue-123", "develop", "t"))
        run_state.emit_gate_event(
            "gate-check", "pass", exit_code=0,
            test_scope="text-diff subset",
            test_targets=["tests/test_alpha.py", "tests/test_beta.py"],
        )
        data = run_state.read_events(rdir, last_n=0)[-1]["data"]
        assert data["test_scope"] == "text-diff subset"
        assert data["test_targets"] == ["tests/test_alpha.py",
                                        "tests/test_beta.py"]

    def test_push_result_is_recorded(self, run_env):
        """gate-push's result record rides the receipt as `data.push` (#706)."""
        rdir = run_state.run_dir()
        run_state.write_state(rdir, run_state.seed_state("develop-issue-123", "develop", "t"))
        record = {"result": "blocked", "ref": "refs/heads/x", "remote": "origin",
                  "exit_code": 1, "ts": "2026-11-13T22:00:00.000+00:00",
                  "detail": "checks failed: Python Tests"}
        run_state.emit_gate_event("gate-push", "fail", exit_code=1, push=record)
        assert run_state.read_events(rdir, last_n=0)[-1]["data"]["push"] == record

    def test_cache_verdict_and_reason_are_recorded(self, run_env):
        rdir = run_state.run_dir()
        run_state.write_state(
            rdir, run_state.seed_state("develop-issue-123", "develop", "t")
        )
        run_state.emit_gate_event(
            "gate-push",
            "pass",
            exit_code=0,
            test_scope="cached full suite",
            test_targets=["tests/"],
            test_cache_verdict="hit",
            test_cache_reason="exact fingerprint pass found",
        )

        data = run_state.read_events(rdir, last_n=0)[-1]["data"]
        assert data["test_cache_verdict"] == "hit"
        assert data["test_cache_reason"] == "exact fingerprint pass found"

    @pytest.mark.parametrize("scope", ["full suite", "cached full suite",
                                       "cached text-diff subset"])
    def test_every_run_shape_reaches_the_receipt(self, run_env, scope):
        rdir = run_state.run_dir()
        run_state.write_state(rdir, run_state.seed_state("develop-issue-123", "develop", "t"))
        run_state.emit_gate_event("gate-push", "pass", exit_code=0,
                                  test_scope=scope, test_targets=["tests/"])
        data = run_state.read_events(rdir, last_n=0)[-1]["data"]
        assert data["test_scope"] == scope

    def test_ci_baseline_evidence_is_recorded_and_redacted(self, run_env, monkeypatch):
        """A gate-baseline receipt carries the CI evidence it rests on (#452),
        through the same redaction as every other receipt field."""
        rdir = run_state.run_dir()
        run_state.write_state(rdir, run_state.seed_state("develop-issue-123", "develop", "t"))
        evidence = {"decision": "reused", "evidence": {"sha": "a" * 40, "jobs": [
            {"name": "pytest", "attempts": [{"job_id": 2, "status": "failed"},
                                            {"job_id": 3, "status": "success"}]}]}}
        run_state.emit_gate_event("gate-baseline", "pass", exit_code=0,
                                  test_scope="ci baseline", ci_baseline=evidence)
        data = run_state.read_events(rdir, last_n=0)[-1]["data"]
        assert data["gate"] == "gate-baseline"
        assert data["ci_baseline"] == evidence

        monkeypatch.setattr(run_state, "redact_secrets",
                            lambda s: s.replace("token=hunter2", "<redacted>"))
        run_state.emit_gate_event("gate-baseline", "fail",
                                  ci_baseline={"reason": "token=hunter2"})
        data = run_state.read_events(rdir, last_n=0)[-1]["data"]
        assert data["ci_baseline"] == {"reason": "<redacted>"}

    def test_a_caller_that_measured_no_scope_records_none(self, run_env):
        """Existing callers pass neither; absent must stay absent, since a
        default would be a coverage claim nobody made."""
        rdir = run_state.run_dir()
        run_state.write_state(rdir, run_state.seed_state("develop-issue-123", "develop", "t"))
        run_state.emit_gate_event("gate-commit", "pass", exit_code=0,
                                  summary="1397 passed in 41.8s")
        data = run_state.read_events(rdir, last_n=0)[-1]["data"]
        assert "test_scope" not in data
        assert "test_targets" not in data

    def test_an_empty_target_list_is_not_recorded(self, run_env):
        """"these paths ran" while naming none is the fabrication this
        field exists to prevent."""
        rdir = run_state.run_dir()
        run_state.write_state(rdir, run_state.seed_state("develop-issue-123", "develop", "t"))
        run_state.emit_gate_event("gate-check", "pass", exit_code=0,
                                  test_scope="full suite", test_targets=[])
        data = run_state.read_events(rdir, last_n=0)[-1]["data"]
        assert data["test_scope"] == "full suite"
        assert "test_targets" not in data

    def test_exit_code_zero_is_recorded(self, run_env):
        """0 is a value, not an absence — the receipt must record it."""
        rdir = run_state.run_dir()
        run_state.write_state(rdir, run_state.seed_state("develop-issue-123", "develop", "t"))
        run_state.emit_gate_event("gate-push", "pass", exit_code=0)
        event = run_state.read_events(rdir, last_n=0)[-1]
        assert event["data"]["exit_code"] == 0

    def test_summary_and_argv_are_redacted(self, run_env, monkeypatch):
        """Receipt text lands in the shared work repo — it goes through
        redact_secrets like the other writers' output."""
        monkeypatch.setattr(run_state, "redact_secrets", lambda s: "<redacted>")
        rdir = run_state.run_dir()
        run_state.write_state(rdir, run_state.seed_state("develop-issue-123", "develop", "t"))
        run_state.emit_gate_event(
            "gate-commit", "pass",
            summary="token=hunter2", argv=["gate-commit", "-m", "token=hunter2"],
            test_scope="token=hunter2", test_targets=["token=hunter2"],
            test_cache_verdict="token=hunter2",
            test_cache_reason="token=hunter2",
        )
        data = run_state.read_events(rdir, last_n=0)[-1]["data"]
        assert data["summary"] == "<redacted>"
        assert data["argv"] == ["<redacted>"] * 3
        assert data["test_scope"] == "<redacted>"
        assert data["test_targets"] == ["<redacted>"]
        assert data["test_cache_verdict"] == "<redacted>"
        assert data["test_cache_reason"] == "<redacted>"


def _make_bundle(rdir, mp_slug, *names):
    """Create masterplan/<mp_slug>/ under rdir holding the given artifacts."""
    bundle = rdir / "masterplan" / mp_slug
    bundle.mkdir(parents=True, exist_ok=True)
    for name in names:
        (bundle / name).write_text(f"{mp_slug}:{name}\n")
    return bundle


class TestSyncMasterplanArtifacts:
    def test_links_present_artifacts_only(self, run_env, tmp_path):
        rdir = tmp_path / "r"
        _make_bundle(rdir, "mp-a", "spec.md", "plan.md")
        linked = run_state.sync_masterplan_artifacts(rdir)
        assert linked == ["spec.md", "plan.md"]
        assert (rdir / "spec.md").is_symlink()
        assert (rdir / "plan.md").is_symlink()
        for absent in ("goals.md", "plan.html", "retro.md"):
            assert not (rdir / absent).exists()

    def test_link_targets_are_relative_and_resolve(self, run_env, tmp_path):
        rdir = tmp_path / "r"
        _make_bundle(rdir, "mp-a", "spec.md")
        run_state.sync_masterplan_artifacts(rdir)
        assert os.readlink(rdir / "spec.md") == "masterplan/mp-a/spec.md"
        assert (rdir / "spec.md").read_text() == "mp-a:spec.md\n"

    def test_single_bundle_uses_plain_names(self, run_env, tmp_path):
        rdir = tmp_path / "r"
        _make_bundle(rdir, "mp-a", "retro.md")
        assert run_state.sync_masterplan_artifacts(rdir) == ["retro.md"]

    def test_multiple_bundles_use_slug_prefixed_names(self, run_env, tmp_path):
        rdir = tmp_path / "r"
        _make_bundle(rdir, "mp-a", "spec.md")
        _make_bundle(rdir, "mp-b", "spec.md", "plan.html")
        linked = run_state.sync_masterplan_artifacts(rdir)
        assert linked == ["mp-a-spec.md", "mp-b-spec.md", "mp-b-plan.html"]
        assert os.readlink(rdir / "mp-b-plan.html") == "masterplan/mp-b/plan.html"
        assert not (rdir / "spec.md").exists()  # no plain names in multi mode

    def test_regular_file_replaced_by_symlink(self, run_env, tmp_path):
        rdir = tmp_path / "r"
        _make_bundle(rdir, "mp-a", "spec.md")
        (rdir / "spec.md").write_text("manually copied, stale\n")
        run_state.sync_masterplan_artifacts(rdir)
        assert (rdir / "spec.md").is_symlink()
        assert (rdir / "spec.md").read_text() == "mp-a:spec.md\n"

    def test_wrong_symlink_repointed(self, run_env, tmp_path):
        rdir = tmp_path / "r"
        _make_bundle(rdir, "mp-a", "spec.md")
        (rdir / "spec.md").symlink_to("somewhere/else.md")
        run_state.sync_masterplan_artifacts(rdir)
        assert os.readlink(rdir / "spec.md") == "masterplan/mp-a/spec.md"

    def test_existing_correct_symlink_left_alone(self, run_env, tmp_path):
        rdir = tmp_path / "r"
        _make_bundle(rdir, "mp-a", "spec.md")
        assert run_state.sync_masterplan_artifacts(rdir) == ["spec.md"]
        before = os.lstat(rdir / "spec.md")
        assert run_state.sync_masterplan_artifacts(rdir) == ["spec.md"]
        after = os.lstat(rdir / "spec.md")
        assert (before.st_ino, before.st_dev) == (after.st_ino, after.st_dev)

    def test_registers_links_in_state_artifacts(self, run_env, tmp_path):
        rdir = tmp_path / "r"
        run_state.write_state(rdir, run_state.seed_state("s", "develop", "t"))
        _make_bundle(rdir, "mp-a", "spec.md", "goals.md")
        run_state.sync_masterplan_artifacts(rdir)
        artifacts = run_state.load_state(rdir)["artifacts"]
        # Keyed by filename stem, matching `work artifact`'s convention.
        assert artifacts["spec"] == "spec.md"
        assert artifacts["goals"] == "goals.md"

    def test_registration_preserves_existing_artifacts(self, run_env, tmp_path):
        rdir = tmp_path / "r"
        state = run_state.seed_state("s", "develop", "t")
        state["artifacts"] = {"notes": "notes.md"}
        run_state.write_state(rdir, state)
        _make_bundle(rdir, "mp-a", "spec.md")
        run_state.sync_masterplan_artifacts(rdir)
        artifacts = run_state.load_state(rdir)["artifacts"]
        assert artifacts == {"notes": "notes.md", "spec": "spec.md"}

    def test_plan_md_and_html_both_stay_registered(self, run_env, tmp_path, monkeypatch):
        # plan.md and plan.html share the stem `plan`: the collision must
        # not drop either from the registry, and the keys must stay stable
        # so a re-sync writes nothing (no flip-flopping `changed`).
        rdir = tmp_path / "r"
        run_state.write_state(rdir, run_state.seed_state("s", "develop", "t"))
        _make_bundle(rdir, "mp-a", "plan.md", "plan.html")
        run_state.sync_masterplan_artifacts(rdir)
        artifacts = run_state.load_state(rdir)["artifacts"]
        assert artifacts["plan"] == "plan.md"
        assert artifacts["plan.html"] == "plan.html"
        writes = []
        monkeypatch.setattr(
            run_state, "write_state",
            lambda *a, **k: writes.append(a),
        )
        run_state.sync_masterplan_artifacts(rdir)
        assert writes == []  # second sync: keys stable, nothing rewritten

    def test_second_sync_does_not_rewrite_state(self, run_env, tmp_path, monkeypatch):
        rdir = tmp_path / "r"
        run_state.write_state(rdir, run_state.seed_state("s", "develop", "t"))
        _make_bundle(rdir, "mp-a", "spec.md")
        run_state.sync_masterplan_artifacts(rdir)
        writes = []
        monkeypatch.setattr(
            run_state, "write_state",
            lambda *a, **k: writes.append(a),
        )
        assert run_state.sync_masterplan_artifacts(rdir) == ["spec.md"]
        assert writes == []  # idempotent: nothing changed, single writer not invoked

    def test_no_masterplan_dir_untouched(self, run_env, tmp_path):
        rdir = tmp_path / "r"
        rdir.mkdir()
        assert run_state.sync_masterplan_artifacts(rdir) == []
        assert list(rdir.iterdir()) == []  # no links, no state write

    def test_missing_run_dir_returns_empty(self, run_env, tmp_path):
        assert run_state.sync_masterplan_artifacts(tmp_path / "nowhere") == []

    def test_empty_bundle_no_links_no_state_write(self, run_env, tmp_path):
        rdir = tmp_path / "r"
        (rdir / "masterplan" / "mp-a").mkdir(parents=True)
        assert run_state.sync_masterplan_artifacts(rdir) == []
        assert not (rdir / "state.yaml").exists()

    def test_links_created_without_state_file(self, run_env, tmp_path):
        # A run dir that was never seeded still gets its links; no state
        # file is invented for it.
        rdir = tmp_path / "r"
        _make_bundle(rdir, "mp-a", "spec.md")
        assert run_state.sync_masterplan_artifacts(rdir) == ["spec.md"]
        assert not (rdir / "state.yaml").exists()

    def test_corrupt_state_fail_soft(self, run_env, tmp_path, capsys):
        rdir = tmp_path / "r"
        _make_bundle(rdir, "mp-a", "spec.md")
        (rdir / "state.yaml").write_text("{ this is: not: valid yaml [")
        linked = run_state.sync_masterplan_artifacts(rdir)  # must not raise
        assert linked == ["spec.md"]
        assert (rdir / "spec.md").is_symlink()
        assert "masterplan artifact sync" in capsys.readouterr().out

    def test_symlink_failure_fail_soft(self, run_env, tmp_path, monkeypatch, capsys):
        rdir = tmp_path / "r"
        run_state.write_state(rdir, run_state.seed_state("s", "develop", "t"))
        _make_bundle(rdir, "mp-a", "spec.md")
        monkeypatch.setattr(
            Path, "symlink_to",
            lambda *a, **k: (_ for _ in ()).throw(OSError("no symlinks here")),
        )
        assert run_state.sync_masterplan_artifacts(rdir) == []  # must not raise
        assert "skipped spec.md" in capsys.readouterr().out
        assert run_state.load_state(rdir)["artifacts"] == {}  # nothing registered


def _load_gate_bin(name):
    """Load a bin/gate-* script (extensionless) as an importable module."""
    path = Path(__file__).parent.parent / "bin" / name
    modname = name.replace("-", "_") + "_bin"
    loader = importlib.machinery.SourceFileLoader(modname, str(path))
    spec = importlib.util.spec_from_loader(modname, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _gate_events(rdir):
    return [e for e in run_state.read_events(rdir, last_n=0) if e["type"] == "gate"]


def _fake_git(sha="c0ffee12deadbeefc0ffee12deadbeefc0ffee12", commit_rc=0):
    """A subprocess.run stand-in covering gate-commit's two git calls:
    `git commit` (returncode only) and `git rev-parse HEAD` (stdout)."""
    def run(cmd, **kwargs):
        if cmd[:2] == ["git", "rev-parse"]:
            return types.SimpleNamespace(returncode=0, stdout=f"{sha}\n")
        return types.SimpleNamespace(returncode=commit_rc, stdout="")
    return run


class TestGateCommitReceipt:
    """bin/gate-commit emits exactly ONE receipt per invocation, at the end,
    carrying the whole-command exit code and — when a commit landed — the
    resulting sha (issue #88 D1)."""

    SHA = "c0ffee12deadbeefc0ffee12deadbeefc0ffee12"

    def _seeded_rdir(self):
        rdir = run_state.run_dir()
        run_state.write_state(rdir, run_state.seed_state("develop-issue-123", "develop", "t"))
        return rdir

    def _patched(self, monkeypatch, gate_passes=True, commit_rc=0):
        mod = _load_gate_bin("gate-commit")
        monkeypatch.setattr(mod.subprocess, "run", _fake_git(self.SHA, commit_rc))
        monkeypatch.setattr(
            "lmer_cli.gates.GateSystem.run_commit_gate",
            lambda self, skip_tests=False: gate_passes,
        )
        return mod

    def test_pass_receipt_carries_sha(self, run_env, monkeypatch):
        rdir = self._seeded_rdir()
        mod = self._patched(monkeypatch, gate_passes=True, commit_rc=0)
        assert mod.gate_commit("safe message") == 0
        events = _gate_events(rdir)
        assert [e["note"] for e in events] == ["gate-commit: pass"]
        data = events[0]["data"]
        assert data["outcome"] == "pass"
        assert data["exit_code"] == 0
        assert data["commit_sha"] == self.SHA
        assert data["duration_s"] >= 0
        assert data["argv"]  # invocation recorded (pytest's argv here)
        assert "summary" not in data  # no checks captured output — not fabricated

    def test_successful_commit_attempts_the_cache_handoff(
            self, run_env, monkeypatch):
        self._seeded_rdir()
        called = []
        monkeypatch.setattr(
            "lmer_cli.gates.GateSystem.handoff_test_cache_after_commit",
            lambda self: called.append(True) or True,
        )
        mod = self._patched(monkeypatch, gate_passes=True, commit_rc=0)

        assert mod.gate_commit("safe message") == 0
        assert called == [True]

    def test_bypass_receipt_carries_sha(self, run_env, monkeypatch):
        rdir = self._seeded_rdir()
        mod = self._patched(monkeypatch, commit_rc=0)
        assert mod.gate_commit("safe message", bypass=True) == 0
        events = _gate_events(rdir)
        assert [e["note"] for e in events] == ["gate-commit: bypass"]
        data = events[0]["data"]
        assert data["outcome"] == "bypass"
        assert data["exit_code"] == 0
        assert data["commit_sha"] == self.SHA
        assert "summary" not in data  # nothing ran — nothing to summarize

    def test_fail_receipt_has_no_sha(self, run_env, monkeypatch):
        rdir = self._seeded_rdir()
        mod = self._patched(monkeypatch, gate_passes=False)
        assert mod.gate_commit("safe message") == 1
        events = _gate_events(rdir)
        assert [e["note"] for e in events] == ["gate-commit: fail"]
        data = events[0]["data"]
        assert data["exit_code"] == 1
        assert "commit_sha" not in data

    def test_attribution_block_is_pass_with_exit_one(self, run_env, monkeypatch):
        rdir = self._seeded_rdir()
        mod = self._patched(monkeypatch, gate_passes=True)
        assert mod.gate_commit("done\n\nCo-Authored-By: Claude <noreply@anthropic.com>") == 1
        events = _gate_events(rdir)
        assert [e["note"] for e in events] == ["gate-commit: pass"]
        data = events[0]["data"]
        assert data["exit_code"] == 1
        assert "commit_sha" not in data  # nothing was committed

    def test_commit_failure_is_pass_with_commit_exit_code(self, run_env, monkeypatch):
        rdir = self._seeded_rdir()
        mod = self._patched(monkeypatch, gate_passes=True, commit_rc=128)
        assert mod.gate_commit("safe message") == 128
        data = _gate_events(rdir)[0]["data"]
        assert data["outcome"] == "pass"
        assert data["exit_code"] == 128
        assert "commit_sha" not in data

    def test_receipt_assembly_failure_never_changes_exit_code(self, run_env, monkeypatch):
        """Fail-soft covers ASSEMBLY too: a summary/sha computation that
        blows up must not turn a successful commit into a failure."""
        self._seeded_rdir()
        mod = self._patched(monkeypatch, gate_passes=True, commit_rc=0)
        monkeypatch.setattr(
            "lmer_cli.gates.GateSystem.receipt_summary",
            lambda self: (_ for _ in ()).throw(RuntimeError("boom")),
        )
        assert mod.gate_commit("safe message") == 0

    def test_head_sha_failure_never_changes_exit_code(self, run_env, monkeypatch):
        self._seeded_rdir()
        mod = self._patched(monkeypatch, gate_passes=True, commit_rc=0)
        monkeypatch.setattr(
            mod, "_head_sha",
            lambda: (_ for _ in ()).throw(OSError("fork failed")),
        )
        assert mod.gate_commit("safe message") == 0


class TestGateCheckReceipt:
    def test_pass_receipt(self, run_env, monkeypatch):
        rdir = run_state.run_dir()
        run_state.write_state(rdir, run_state.seed_state("develop-issue-123", "develop", "t"))
        mod = _load_gate_bin("gate-check")
        monkeypatch.setattr(mod, "commit_gate", lambda *a, **k: 0)
        monkeypatch.setattr(mod.sys, "argv", ["gate-check"])
        assert mod.main() == 0
        events = _gate_events(rdir)
        assert [e["note"] for e in events] == ["gate-check: pass"]
        data = events[0]["data"]
        assert data == {
            "gate": "gate-check", "outcome": "pass", "exit_code": 0,
            "duration_s": data["duration_s"], "argv": ["gate-check"],
        }

    def test_fail_receipt(self, run_env, monkeypatch):
        rdir = run_state.run_dir()
        run_state.write_state(rdir, run_state.seed_state("develop-issue-123", "develop", "t"))
        mod = _load_gate_bin("gate-check")
        monkeypatch.setattr(mod, "commit_gate", lambda *a, **k: 1)
        monkeypatch.setattr(mod.sys, "argv", ["gate-check", "-v"])
        assert mod.main() == 1
        data = _gate_events(rdir)[0]["data"]
        assert data["outcome"] == "fail"
        assert data["exit_code"] == 1
        assert data["argv"] == ["gate-check", "-v"]

    def test_receipt_assembly_failure_never_changes_exit_code(self, run_env, monkeypatch):
        rdir = run_state.run_dir()
        run_state.write_state(rdir, run_state.seed_state("develop-issue-123", "develop", "t"))
        mod = _load_gate_bin("gate-check")
        monkeypatch.setattr(mod, "commit_gate", lambda *a, **k: 0)
        monkeypatch.setattr(mod.sys, "argv", ["gate-check"])
        monkeypatch.setattr(
            "lmer_cli.gates.GateSystem.receipt_summary",
            lambda self: (_ for _ in ()).throw(RuntimeError("boom")),
        )
        assert mod.main() == 0


class TestGatePushReceipt:
    def _seeded(self):
        rdir = run_state.run_dir()
        run_state.write_state(rdir, run_state.seed_state("develop-issue-123", "develop", "t"))
        return rdir

    def _patched(self, monkeypatch, checks_rc=0, push_rc=0, branch="feature/x"):
        mod = _load_gate_bin("gate-push")
        # gate-push authorizes via GateSystem.run_push_gate (ref/remote-aware);
        # the old module-level push_gate wrapper is no longer called.
        monkeypatch.setattr(
            "lmer_cli.gates.GateSystem.run_push_gate",
            lambda self, ref=None, remote="origin": checks_rc == 0,
        )

        def fake_run(cmd, **kwargs):
            if cmd[:2] == ["git", "branch"]:
                return types.SimpleNamespace(returncode=0, stdout=f"{branch}\n")
            return types.SimpleNamespace(returncode=push_rc, stdout="")

        monkeypatch.setattr(mod.subprocess, "run", fake_run)
        return mod

    def test_pass_receipt(self, run_env, monkeypatch):
        rdir = self._seeded()
        mod = self._patched(monkeypatch)
        assert mod.gate_push() == 0
        events = _gate_events(rdir)
        assert [e["note"] for e in events] == ["gate-push: pass"]
        assert events[0]["data"]["exit_code"] == 0

    def test_checks_fail_receipt(self, run_env, monkeypatch):
        rdir = self._seeded()
        mod = self._patched(monkeypatch, checks_rc=1)
        assert mod.gate_push() == 1
        data = _gate_events(rdir)[0]["data"]
        assert data["outcome"] == "fail"
        assert data["exit_code"] == 1

    def test_push_failure_is_pass_with_push_exit_code(self, run_env, monkeypatch):
        rdir = self._seeded()
        mod = self._patched(monkeypatch, push_rc=1)
        assert mod.gate_push() == 1
        data = _gate_events(rdir)[0]["data"]
        assert data["outcome"] == "pass"
        assert data["exit_code"] == 1

    def test_no_branch_is_pass_with_exit_one(self, run_env, monkeypatch):
        rdir = self._seeded()
        mod = self._patched(monkeypatch, branch="")
        assert mod.gate_push() == 1
        data = _gate_events(rdir)[0]["data"]
        assert data["outcome"] == "pass"
        assert data["exit_code"] == 1
