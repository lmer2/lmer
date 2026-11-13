"""``spawn-harness --read``: a fan-out child's earlier messages, and only its words (#672).

The children here are stub harness binaries on PATH that write a transcript in
the harness's real layout, run through ``spawn_harness.main`` as a parent
would. What must hold: the reader prints the child's own assistant text, the
last few messages by default, and never a tool call, a tool result, a file's
contents, thinking or a subagent's words; a failed, killed or still-running
child reads up to where it stopped; the degenerate-result warning and the
start line name the command; codex says it has nothing to read; and the
result file is what it always was.
"""
import json
import stat
import sys
import uuid
from pathlib import Path

import pytest

from lmer_cli.container import spawn_harness
from lmer_usage import children as child_usage
from tests.test_spawn_harness import CONFIG, FAKE_OAUTH_TOKEN, _config_env, no_spawn_harness_ancestor  # noqa: F401

FINDINGS = "Findings: the retry path drops the second attempt's error."
SECRET_INPUT = "TOOL-INPUT-cat /etc/hostname"
SECRET_RESULT = "TOOL-RESULT-file-contents-4471"
THINKING = "THINKING-weighing-the-retry"
SUBAGENT = "SUBAGENT-own-words"


def _assistant(message_id, *blocks, sidechain=False):
    return {"type": "assistant", "isSidechain": sidechain, "uuid": uuid.uuid4().hex,
            "message": {"id": message_id, "role": "assistant", "content": list(blocks)}}


def _text(text):
    return {"type": "text", "text": text}


def claude_records(final):
    """A child's session: findings, a tool round trip, thinking, a closing reply."""
    return [
        {"type": "user", "message": {"role": "user", "content": "review the diff"}},
        _assistant("msg_1", _text("Reading the diff first.")),
        _assistant("msg_1", {"type": "tool_use", "id": "t1", "name": "Bash",
                             "input": {"command": SECRET_INPUT}}),
        {"type": "user", "toolUseResult": {"stdout": SECRET_RESULT},
         "message": {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "t1", "content": SECRET_RESULT}]}},
        _assistant("msg_2", {"type": "thinking", "thinking": THINKING}),
        _assistant("msg_2", _text(FINDINGS)),
        # A sidechain record in the session's own file, not only in subagents/.
        _assistant("msg_s", _text(SUBAGENT), sidechain=True),
        {"type": "user", "message": {"role": "user", "content": "Stop hook: one more thing"}},
        _assistant("msg_3", _text(final)),
    ]


def _write_jsonl(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as stream:
        for record in records:
            stream.write(json.dumps(record) + "\n")


def _claude_stub(tmp_path, *, final, sleep=0, exit_code=0):
    """A claude binary that keeps its transcript where claude does, under the
    ``--session-id`` it was given, with a subagent beside it."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)
    stub = fake_bin / "claude"
    stub.write_text(f"""#!{sys.executable}
import json, os, sys, time
sid = sys.argv[sys.argv.index("--session-id") + 1]
project = os.path.join(os.environ["HOME"], ".claude", "projects", "-workspace")
os.makedirs(os.path.join(project, sid, "subagents"), exist_ok=True)
with open(os.path.join(project, sid + ".jsonl"), "w") as stream:
    for record in json.loads({json.dumps(json.dumps(claude_records(final)))}):
        stream.write(json.dumps(record) + "\\n")
with open(os.path.join(project, sid, "subagents", "agent-a1.jsonl"), "w") as stream:
    stream.write(json.dumps({{"type": "assistant", "isSidechain": True, "message": {{
        "id": "s1", "role": "assistant", "content": [{{"type": "text", "text": {SUBAGENT!r}}}]}}}}) + "\\n")
print({final!r})
sys.stdout.flush()
time.sleep({sleep})
sys.exit({exit_code})
""")
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    return fake_bin


def _main(tmp_path, args, fake_bin=None):
    env = {
        "PATH": f"{fake_bin or tmp_path / 'bin'}:/usr/bin:/bin", "HOME": str(tmp_path),
        "CLAUDE_CODE_OAUTH_TOKEN": FAKE_OAUTH_TOKEN, "LMER_SPAWN_AGENTS": ",".join(CONFIG),
        **_config_env(),
    }
    with pytest.MonkeyPatch.context() as mp:
        for key in list(spawn_harness.os.environ):
            if key.startswith("LMER_"):
                mp.delenv(key, raising=False)
        for key, value in env.items():
            mp.setenv(key, value)
        with pytest.raises(SystemExit) as exc:
            spawn_harness.main(args)
    return exc.value.code


def _child_id(err):
    marker = "spawn-harness --read "
    return err[err.index(marker) + len(marker):].split("`", 1)[0].split()[0]


def _assert_only_words(out):
    for leaked in (SECRET_INPUT, SECRET_RESULT, THINKING, SUBAGENT, "review the diff",
                   "Stop hook: one more thing", "tool_use", "tool_result"):
        assert leaked not in out, f"{leaked!r} came out of the reader"


def test_a_stop_hook_reply_leaves_the_findings_readable_without_a_rerun(tmp_path, capsys):
    fake_bin = _claude_stub(tmp_path, final="Done, nothing further to add here.")
    output = tmp_path / "opus.md"
    assert _main(tmp_path, ["opus-review", "--prompt", "p", "--output", str(output)], fake_bin) == 0
    assert output.read_text() == "Done, nothing further to add here.\n", "the result file changed"
    started = capsys.readouterr().err
    child = _child_id(started)
    assert f"(child {child}; `spawn-harness --read {child}` prints its last messages)" in started

    assert _main(tmp_path, ["--read", child]) == 0
    out = capsys.readouterr().out
    assert FINDINGS in out
    assert "last 3 of 3 message(s)" in out
    assert out.index("Reading the diff first.") < out.index(FINDINGS) < out.index("Done, nothing")
    _assert_only_words(out)


def test_the_default_is_the_last_few_and_more_can_be_asked_for(tmp_path, capsys):
    fake_bin = _claude_stub(tmp_path, final="Done, nothing further to add here.")
    assert _main(tmp_path, ["opus-review", "--prompt", "p", "--output", str(tmp_path / "o")],
                 fake_bin) == 0
    child = _child_id(capsys.readouterr().err)
    assert _main(tmp_path, ["--read", "opus-review", "--messages", "1"]) == 0, "by agent name"
    out = capsys.readouterr().out
    assert "last 1 of 3 message(s); --messages N shows more" in out
    assert FINDINGS not in out and "Done, nothing" in out
    assert _main(tmp_path, ["--read", str(uuid.UUID(child)), "--messages", "0"]) == 0
    out = capsys.readouterr().out
    assert "last 3 of 3" in out and FINDINGS in out
    _assert_only_words(out)


def test_the_degenerate_warning_names_the_reader(tmp_path, capsys):
    fake_bin = _claude_stub(tmp_path, final="ok")
    output = tmp_path / "opus.md"
    assert _main(tmp_path, ["opus-review", "--prompt", "p", "--output", str(output)], fake_bin) == 0
    err = capsys.readouterr().err
    child = _child_id(err)
    warning = next(line for line in err.splitlines() if "no usable output" in line)
    assert f"read them with `spawn-harness --read {child}` before you re-run" in warning
    assert _main(tmp_path, ["--read", child, "--messages", "2"]) == 0
    assert FINDINGS in capsys.readouterr().out


@pytest.mark.parametrize("ending", ["failed", "timed out"])
def test_a_failed_or_timed_out_child_reads_up_to_where_it_stopped(tmp_path, capsys, ending):
    fake_bin = _claude_stub(tmp_path, final="Partial: stopping here.",
                            exit_code=3 if ending == "failed" else 0,
                            sleep=30 if ending == "timed out" else 0)
    args = ["opus-review", "--prompt", "p", "--output", str(tmp_path / "o")]
    if ending == "timed out":
        args += ["--timeout", "2"]
    assert _main(tmp_path, args, fake_bin) == (3 if ending == "failed" else 124)
    child = _child_id(capsys.readouterr().err)
    assert _main(tmp_path, ["--read", child]) == 0
    out = capsys.readouterr().out
    assert FINDINGS in out and "Partial: stopping here." in out
    _assert_only_words(out)


def _in_place_child(tmp_path, *, harness="claude", transcript=True):
    """A child whose parent never moved its transcript: still running, or the
    parent itself was killed. Only the manifest the parent writes first exists."""
    child = uuid.uuid4().hex
    session_dir = tmp_path / ".claude" / "projects"
    directory = child_usage.children_root(session_dir) / child
    child_usage.write_manifest(directory, {
        "parent_session": None, "child_session": child, "harness": harness,
        "agent": "opus-review", "model": None, "transcript": transcript, "rows": []})
    _write_jsonl(session_dir / "-workspace" / f"{child_usage.transcript_id(child)}.jsonl",
                 claude_records("Still going."))
    return child


def test_a_running_or_orphaned_child_is_read_in_place(tmp_path, capsys):
    child = _in_place_child(tmp_path)
    assert _main(tmp_path, ["--read", child]) == 0
    out = capsys.readouterr().out
    assert FINDINGS in out and "Still going." in out
    _assert_only_words(out)


def test_a_cut_off_last_line_does_not_stop_the_read(tmp_path, capsys):
    child = _in_place_child(tmp_path)
    path = tmp_path / ".claude" / "projects" / "-workspace" / f"{child_usage.transcript_id(child)}.jsonl"
    with path.open("a") as stream:
        stream.write('{"type": "assistant", "message": {"id": "msg_9", "content": [{"type": "te')
    assert _main(tmp_path, ["--read", child]) == 0
    assert "Still going." in capsys.readouterr().out


def test_a_codex_child_says_it_has_no_transcript(tmp_path, capsys):
    child = _in_place_child(tmp_path, harness="codex", transcript=False)
    assert _main(tmp_path, ["--read", child]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "ran on codex, which keeps no transcript to read" in captured.err


def test_a_codex_child_names_no_reader(tmp_path, capsys, monkeypatch):
    usage = spawn_harness.ChildUsage(harness="codex", agent="sol-review",
                                     child_session=uuid.uuid4().hex, root=tmp_path)
    assert spawn_harness._reader_for(usage) is None
    output = tmp_path / "o"
    output.write_text("ok")
    spawn_harness.warn_degenerate_output("sol-review", str(output), spawn_harness._reader_for(usage))
    warning = capsys.readouterr().err
    assert "no usable output" in warning and "--read" not in warning


def test_an_unknown_child_fails_loudly(tmp_path, capsys):
    assert _main(tmp_path, ["--read", "nobody"]) == 2
    assert "no fan-out child 'nobody': name a child id" in capsys.readouterr().err


def test_a_pi_child_gives_its_text_and_not_its_tool_calls(tmp_path):
    directory = tmp_path / child_usage.CHILDREN_DIRNAME / uuid.uuid4().hex
    _write_jsonl(directory / "2026-11-13T10-00-00_abc.jsonl", [
        {"type": "session", "id": "s"},
        {"type": "message", "id": "m1", "message": {"role": "user", "content": [_text("review it")]}},
        {"type": "message", "id": "m2", "message": {"role": "assistant", "responseId": "r1", "content": [
            _text("Running the probe."),
            {"type": "toolCall", "id": "c1", "name": "bash", "arguments": {"command": SECRET_INPUT}}]}},
        {"type": "message", "id": "m3", "message": {"role": "toolResult", "toolCallId": "c1",
                                                    "content": [_text(SECRET_RESULT)]}},
        {"type": "message", "id": "m4", "message": {"role": "assistant", "responseId": "r2", "content": [
            {"type": "thinking", "thinking": THINKING}, _text(FINDINGS)]}},
    ])
    texts, total = child_usage.messages("pi", directory, limit=None)
    assert (texts, total) == (["Running the probe.", FINDINGS], 2)
    _assert_only_words("\n".join(texts))


def test_the_reader_never_reads_outside_the_childs_own_transcript(tmp_path):
    session_dir = tmp_path / "projects"
    child = uuid.uuid4().hex
    directory = child_usage.children_root(session_dir) / child
    directory.mkdir(parents=True)
    other = session_dir / "-workspace" / f"{uuid.uuid4()}.jsonl"
    _write_jsonl(other, [_assistant("x", _text("another session's words"))])
    link = session_dir / "-workspace" / f"{child_usage.transcript_id(child)}.jsonl"
    link.symlink_to(other)
    assert child_usage.messages("claude", directory, limit=None) == ([], 0)
