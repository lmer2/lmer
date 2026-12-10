"""Send-now's screen model, harness table and press logic (issue #783)."""
import threading
import time
from pathlib import Path

import pytest

from lmer_cli import send_now
from lmer_cli.harness import (
    SEND_NOW_KEY, SEND_NOW_REFUSE, SEND_NOW_SUBMIT, SEND_NOW_PROFILES, send_now_profile,
)

# Claude Code 2.1.337 on a 40x120 PTY: a message queued behind a running Bash
# call, then ctrl+x ctrl+s. The probe's working directory is blanked out.
CLAUDE_RECORDING = Path(__file__).parent / "fixtures" / "send_now" / "claude-2.1.337-queued.bin"
CLAUDE = send_now_profile("claude")
AGY = send_now_profile("agy")


def _screen(rows=40, cols=120):
    screen = send_now.ScreenModel(rows, cols)
    assert screen.available
    return screen


def _draw(rows, placed, *, height=40):
    """Bytes that clear the screen and write each ``(row, text)`` at its row (1-based)."""
    out = b"\x1b[2J\x1b[H"
    for row, text in placed:
        out += b"\x1b[%d;1H" % row + text.encode()
    return out


RULE = send_now.RULE_CHAR * 120


def _claude_frame(transcript=(), *, composer="❯", rows=40):
    """Claude's frame as the recording draws it: transcript, spinner, rule, composer, rule, footer."""
    return _draw(rows, [*transcript, (rows - 5, "✽ Tinkering… (6s)"), (rows - 3, RULE),
                        (rows - 2, composer), (rows - 1, RULE), (rows, "  ⏸ manual mode on · esc to interrupt")])


def _claude_queued_screen(*, marker=True, rows=40):
    return _claude_frame([(14, "❯ Reply with BANANA."), (15, "  " + CLAUDE.queued_hint)],
                         composer=CLAUDE.queued_marker if marker else "❯", rows=rows)


def _lines(draw):
    screen = _screen()
    try:
        screen.feed(draw)
        return screen.snapshot()
    finally:
        screen.close()


class _Scripted:
    """A screen whose readings follow a script, then stay at *then* (``None``: unreadable)."""

    def __init__(self, readings, then):
        self.readings = list(readings)
        self.then = then

    def snapshot(self, settle=0.0):
        return self.readings.pop(0) if self.readings else self.then


class _Recorder:
    def __init__(self, screen=None, after=b""):
        self.written = []
        self.lock = threading.Lock()
        self.screen = screen
        self.after = after

    def write(self, data):
        assert self.lock.locked(), "the key is written under the PTY write lock"
        self.written.append(data)
        if self.screen is not None and self.after:
            self.screen.feed(self.after)
        return len(data)


class TestTable:
    def test_claude_presses_ctrl_x_ctrl_s_on_its_queued_hint(self):
        assert CLAUDE.mode == SEND_NOW_KEY
        assert CLAUDE.key == b"\x18\x13"
        assert CLAUDE.queued_hint == "⎿  Queued · ctrl+x ctrl+s to send now"
        assert CLAUDE.queued_marker == "❯ Press up to edit queued messages"

    def test_agy_submits_with_alt_m_when_its_hint_offers_it(self):
        assert AGY.mode == SEND_NOW_SUBMIT
        assert AGY.key == b"\x1bm"
        assert AGY.submit_hint == "to send immediately)"
        assert AGY.reason == "agy has no key for a message already queued; send it again with --now"

    def test_codex_and_pi_report_rather_than_press(self):
        assert SEND_NOW_PROFILES["codex"].mode == SEND_NOW_REFUSE
        assert SEND_NOW_PROFILES["codex"].reason == (
            "not needed: lmer already delivers Codex messages as native steering; "
            "a steer is taken when the running tool call returns"
        )
        assert SEND_NOW_PROFILES["pi"].mode == SEND_NOW_REFUSE
        assert SEND_NOW_PROFILES["pi"].reason == (
            "no send-now in pi: Enter already steers, and the message is taken "
            "when the current response and its tool calls finish"
        )

    def test_an_unknown_harness_refuses_by_name(self):
        profile = send_now_profile("opencode")
        assert profile.mode == SEND_NOW_REFUSE
        assert profile.reason == "no send-now is known for opencode"

    def test_every_profile_names_its_source(self):
        assert all(profile.source for profile in SEND_NOW_PROFILES.values())


class TestRecordedClaude:
    def test_queued_while_both_lines_show_and_released_after_the_key(self):
        data = CLAUDE_RECORDING.read_bytes()
        hint_at = data.index(b"ctrl+s to send now")
        # Through the erase-to-end-of-line that clears what the composer showed before.
        marker_end = data.index(b"\x1b[K", data.index(b"Press up to edit queued messages")) + 3
        screen = _screen()
        try:
            screen.feed(data[:hint_at])
            assert send_now.queued_now(CLAUDE, screen) is False
            screen.feed(data[hint_at:marker_end])
            assert send_now.queued_now(CLAUDE, screen) is True
            # The hint is high on the screen, under the message, not near the bottom.
            lines = screen.snapshot()
            row = next(i for i, line in enumerate(lines) if CLAUDE.queued_hint in line)
            assert row < len(lines) - send_now.MARKER_ROWS
            for offset in range(marker_end, len(data), 4096):
                screen.feed(data[offset:offset + 4096])
            assert send_now.queued_now(CLAUDE, screen) is False
        finally:
            screen.close()


# The docs' old table row, which holds both strings: what a worker that cats the docs shows.
DOCS_ROW = ("| `claude` | press a key for a queued message | `ctrl+x ctrl+s` (`\\x18\\x13`) | "
            "`Queued · ctrl+x ctrl+s to send now` anywhere, and `Press up to edit queued messages` "
            "in the bottom 8 rows (the composer) | Claude Code 2.1.337, probed on a live session |")


def _assert_press_refused(screen, reason=None):
    rec = _Recorder()
    outcome = send_now.press(CLAUDE, screen, write_lock=rec.lock, write=rec.write, waiting_on=lambda: None)
    assert outcome["pressed"] is False and rec.written == []
    if reason is not None:
        assert outcome["reason"] == reason


class TestQuotedTextIsNotChrome:
    """#783 review: text a worker prints must never read as queued (rows are 1-based here)."""

    @pytest.mark.parametrize("transcript", [
        pytest.param([(32, "  ⎿  " + DOCS_ROW)], id="docs-row-as-tool-result-above-the-spinner"),
        pytest.param([(21, "  " + CLAUDE.queued_hint), (34, CLAUDE.queued_marker)], id="both-quoted"),
        pytest.param([(15, "  " + CLAUDE.queued_hint), (33, " " * 108 + "Press up to "),
                      (34, "edit queued messages")], id="marker-split-across-rows"),
    ])
    def test_a_quote_above_an_empty_composer(self, transcript):
        screen = _screen()
        try:
            screen.feed(_claude_frame(transcript))
            assert send_now.queued_now(CLAUDE, screen) is False
            rec = _Recorder()
            outcome = send_now.press(CLAUDE, screen, write_lock=rec.lock, write=rec.write,
                                     waiting_on=lambda: None)
            assert outcome["pressed"] is False and rec.written == []
        finally:
            screen.close()

    def test_the_recorded_dialog_with_the_marker_quoted_in_it(self):
        data = CLAUDE_RECORDING.read_bytes()
        screen = _screen()
        try:
            # Cut only just before an ESC, so what is fed next is not swallowed by a half sequence.
            cuts = [index for index in range(len(data)) if data[index] == 0x1b][::20]
            fed = 0
            for cut in cuts:
                screen.feed(data[fed:cut])
                fed = cut
                if any(line.strip() == "4. No" for line in screen.snapshot()):
                    break
            else:
                pytest.fail("the recording's permission dialog was not found")
            # A long command preview reaching the bottom rows, and the transcript, quote both strings.
            screen.feed(b"\x1b[15;1H  " + CLAUDE.queued_hint.encode()
                        + b"\x1b[33;1H " + CLAUDE.queued_marker.encode() + b"\x1b[K")
            lines = screen.snapshot()
            assert lines[14].strip() == CLAUDE.queued_hint, "the quote landed where it was put"
            assert send_now.is_queued(CLAUDE, lines) is False
            _assert_press_refused(screen)
        finally:
            screen.close()

    def test_the_composer_holding_text_is_not_a_queue(self):
        screen = _screen()
        try:
            screen.feed(_claude_queued_screen())
            assert send_now.is_queued(CLAUDE, screen.snapshot()) is True
            screen.feed(b"\x1b[38;1H\xe2\x9d\xaf typing a reply\x1b[K")
            assert send_now.is_queued(CLAUDE, screen.snapshot()) is False
            _assert_press_refused(screen, send_now.COMPOSER_BUSY)
            # Still a queue to report: only the press is held back.
            assert send_now.queued_now(CLAUDE, screen) is True
        finally:
            screen.close()

    def test_an_indented_frame_inside_a_multi_line_composer(self):
        """#783 review round 2: composer text that draws a rule and the marker, between the real rules."""
        screen = _screen()
        try:
            screen.feed(_draw(40, [(15, "  " + CLAUDE.queued_hint), (35, "✽ Tinkering… (6s)"), (36, RULE),
                                   (37, "❯ some notes:"), (38, "  ─"), (39, "  " + CLAUDE.queued_marker),
                                   (40, RULE)]))
            assert send_now.is_queued(CLAUDE, screen.snapshot()) is False
            _assert_press_refused(screen)
        finally:
            screen.close()

    def test_a_short_dialog_quoting_the_frame_in_its_command(self):
        """#783 review round 2: indented rules and marker in a dialog's command box, in the bottom rows."""
        screen = _screen()
        try:
            screen.feed(_draw(40, [(15, "  " + CLAUDE.queued_hint), (31, " Bash command"), (32, "   ────"),
                                   (33, "   " + CLAUDE.queued_marker), (34, "   ────"),
                                   (36, " Do you want to proceed?"), (37, " ❯ 1. Yes"), (38, "   2. No"),
                                   (40, " Esc to cancel · Tab to amend")]))
            assert send_now.is_queued(CLAUDE, screen.snapshot()) is False
            _assert_press_refused(screen)
        finally:
            screen.close()


class TestScreen:
    def test_the_hint_quoted_without_the_composer_marker_is_not_a_queue(self):
        screen = _screen()
        try:
            screen.feed(_claude_queued_screen(marker=False))
            assert send_now.queued_now(CLAUDE, screen) is False
            screen.feed(_claude_queued_screen())
            assert send_now.queued_now(CLAUDE, screen) is True
        finally:
            screen.close()

    def test_a_marker_above_the_composer_does_not_count(self):
        screen = _screen()
        try:
            screen.feed(_claude_frame([(15, "  " + CLAUDE.queued_hint), (20, CLAUDE.queued_marker)]))
            assert send_now.queued_now(CLAUDE, screen) is False
        finally:
            screen.close()

    def test_resize_reaches_the_screen(self):
        screen = _screen(rows=24, cols=80)
        try:
            screen.resize(50, 132)
            lines = screen.snapshot()
            assert len(lines) == 50 and len(lines[0]) == 132
        finally:
            screen.close()

    def test_overflow_is_unknown_until_a_full_redraw(self, caplog):
        screen = send_now.ScreenModel(40, 120, queue_chunks=2)
        try:
            # Hold the parser on its first chunk so the queue fills.
            with screen._screen_lock:
                for _ in range(6):
                    screen.feed(b"x" * 10)
                assert screen.snapshot(settle=0) is None
            assert screen.snapshot(settle=0.5) is None
            assert "send_now_screen_overflow" in caplog.text
            screen.feed(b"no redraw in this one")
            assert send_now.queued_now(CLAUDE, screen, settle=0.5) is None
            screen.feed(b"junk" + _claude_queued_screen())
            assert send_now.queued_now(CLAUDE, screen) is True
        finally:
            screen.close()

    def test_a_redraw_queued_before_a_drop_does_not_recover(self):
        """Review finding: the redraw that fills the queue is not proof of a whole screen."""
        screen = send_now.ScreenModel(40, 120, queue_chunks=2)
        try:
            with screen._screen_lock:
                screen.feed(b"x")  # the parser takes this one and waits on the lock
                time.sleep(0.1)
                screen.feed(b"\x1b[2Jframe-start")
                screen.feed(b"LOST-CHUNK")
                screen.feed(b"dropped")
            assert screen.snapshot(settle=1.0) is None
            screen.feed(b"\x1b[2J\x1b[Hwhole again")
            lines = screen.snapshot()
            assert lines is not None and lines[0].startswith("whole again")
        finally:
            screen.close()

    def test_a_resize_lost_to_an_overflow_is_applied_at_recovery(self):
        screen = send_now.ScreenModel(24, 80, queue_chunks=1)
        try:
            with screen._screen_lock:
                screen.feed(b"x")
                time.sleep(0.1)
                screen.feed(b"y")
                screen.resize(30, 100)
            assert screen.snapshot(settle=1.0) is None
            screen.feed(b"\x1b[2J")
            lines = screen.snapshot()
            assert len(lines) == 30 and len(lines[0]) == 100
        finally:
            screen.close()

    def test_wait_says_when_the_screen_was_never_readable(self, monkeypatch):
        monkeypatch.setattr(send_now, "pyte", None)
        screen = send_now.ScreenModel(24, 80)
        assert send_now.wait_queued(CLAUDE, screen, present=True, timeout=0.3, interval=0.1) is None
        screen.close()

    def test_feed_never_blocks_the_output_loop(self):
        screen = send_now.ScreenModel(40, 120)
        try:
            with screen._screen_lock:
                started = time.monotonic()
                for _ in range(send_now.FEED_QUEUE_CHUNKS * 2):
                    screen.feed(b"y" * 4096)
                assert time.monotonic() - started < 1.0
        finally:
            screen.close()

    def test_a_burst_does_not_hold_a_check_until_it_is_parsed(self):
        screen = _screen()
        try:
            screen.feed(b"\x1b[31mred\x1b[0m line of output\r\n" * 40_000)
            started = time.monotonic()
            screen.snapshot(settle=0.05)
            assert time.monotonic() - started < 1.0
        finally:
            screen.close()

    def test_without_pyte_every_answer_is_unknown(self, monkeypatch):
        monkeypatch.setattr(send_now, "pyte", None)
        screen = send_now.ScreenModel(24, 80)
        assert not screen.available
        screen.feed(b"anything")
        screen.resize(30, 90)
        assert screen.snapshot() is None
        assert send_now.check(CLAUDE, screen, lambda: None) == send_now.SCREEN_UNKNOWN
        screen.close()


class TestCheckAndPress:
    def test_press_writes_the_key_and_watches_the_line_go(self):
        screen = _screen()
        try:
            screen.feed(_claude_queued_screen())
            rec = _Recorder(screen, after=b"\x1b[2J")
            outcome = send_now.press(CLAUDE, screen, write_lock=rec.lock, write=rec.write,
                                     waiting_on=lambda: None, release_timeout=2.0)
            assert outcome == {"pressed": True, "released": True, "background_shells": None}
            assert rec.written == [b"\x18\x13"]
        finally:
            screen.close()

    def test_press_reports_a_line_that_stays(self):
        screen = _screen()
        try:
            screen.feed(_claude_queued_screen())
            rec = _Recorder()
            outcome = send_now.press(CLAUDE, screen, write_lock=rec.lock, write=rec.write,
                                     waiting_on=lambda: None, release_timeout=0.3)
            assert outcome == {"pressed": True, "released": False, "background_shells": 0}
        finally:
            screen.close()

    @pytest.mark.parametrize("draw, waiting, reason", [
        (b"\x1b[2J", None, CLAUDE.reason),
        (_claude_queued_screen(), "approval",
         "the harness is waiting on approval: a dialog or question is up"),
    ])
    def test_refusals_write_nothing(self, draw, waiting, reason):
        screen = _screen()
        try:
            screen.feed(draw)
            rec = _Recorder()
            outcome = send_now.press(CLAUDE, screen, write_lock=rec.lock, write=rec.write,
                                     waiting_on=lambda: waiting)
            assert outcome == {"pressed": False, "code": "send_now_refused", "reason": reason}
            assert rec.written == []
        finally:
            screen.close()

    def test_a_harness_without_a_key_refuses_with_its_reason(self):
        screen = _screen()
        try:
            assert send_now.check(send_now_profile("codex"), screen, lambda: None) == send_now_profile("codex").reason
            assert send_now.check(AGY, screen, lambda: None) == AGY.reason
        finally:
            screen.close()

    def test_agy_submit_key_only_while_its_footer_ends_with_the_hint(self):
        screen = _screen()
        try:
            hint = "(alt+m to send immediately)"
            screen.feed(_draw(40, [(38, "esc to cancel " + hint)]))
            assert send_now.submit_key(AGY, screen) == (b"\x1bm", True)
            screen.feed(_draw(40, [(3, hint), (40, "esc to cancel")]))
            assert send_now.submit_key(AGY, screen) == (None, True)
            screen.feed(_draw(40, [(37, hint), (38, "esc to cancel")]))
            assert send_now.submit_key(AGY, screen) == (None, True), "a quoted hint above the footer"
            assert send_now.submit_key(CLAUDE, screen) == (None, False)
        finally:
            screen.close()

    def test_queued_note_without_a_platform_session_id(self):
        assert send_now.queued_text("000042", "claude", None).endswith(
            "lmer-ctl send-now on this session delivers it now.")

    def test_queued_note_wording(self):
        assert send_now.queued_text("000042", "claude", "s-1") == (
            "Your message 000042 is queued in claude behind the running turn. "
            "lmer-ctl send-now s-1 delivers it now."
        )


def _claude_idle(footer, transcript=(), rows=40):
    """Claude's idle frame as probed on 2.1.337, after a press moved a shell to the background."""
    return _draw(rows, [*transcript, (rows - 3, RULE), (rows - 2, "❯"), (rows - 1, RULE), (rows, footer)])


IDLE_WITH_A_SHELL = "  ⏸ manual mode on · 1 shell · ↓ to manage"


class TestBackgroundShells:
    @pytest.mark.parametrize("footer, count", [
        (IDLE_WITH_A_SHELL, 1),
        ("  ⏸ manual mode on · 1 shell · esc to interrupt · ↓ to manage", 1),
        ("  ⏸ manual mode on · 3 shells · ↓ to manage", 3),
        ("  ⏸ manual mode on", 0),
        ("  ⏸ manual mode on · esc to interrupt", 0),
    ])
    def test_the_footer_under_the_composer_counts_them(self, footer, count):
        assert send_now.background_shells(CLAUDE, _lines(_claude_idle(footer))) == count

    def test_transcript_text_above_the_frame_does_not_count(self):
        transcript = [(15, "✻ Cogitated for 11s · done 4:38 PM · 1 shell still running"), (17, "1 shell")]
        assert send_now.background_shells(CLAUDE, _lines(_claude_idle("  ⏸ manual mode on", transcript))) == 0

    def test_a_part_that_only_mentions_shells_does_not_count(self):
        footer = "  ⏸ manual mode on · 1 shell still running · ↓ to manage"
        assert send_now.background_shells(CLAUDE, _lines(_claude_idle(footer))) == 0

    def test_unknown_without_a_frame_a_screen_or_a_pattern(self):
        dialog = _draw(40, [(30, "  Do you want to proceed?"), (40, "  1 shell")])
        assert send_now.background_shells(CLAUDE, _lines(dialog)) is None
        assert send_now.background_shells(CLAUDE, None) is None
        assert send_now.background_shells(AGY, _lines(_claude_idle(IDLE_WITH_A_SHELL))) is None
        assert send_now.shells_now(CLAUDE, None) is None

    def test_the_recorded_press_ends_with_a_shell_in_the_background(self):
        """The fixture's own run: the press moved the foreground sleep to the background."""
        recording = CLAUDE_RECORDING.read_bytes()
        cut = recording.index("Background work is running".encode())
        lines = _lines(recording[:recording.rindex(b"\x1b", 0, cut)])
        assert any("done" in line and "1 shell still running" in line for line in lines)

    @pytest.mark.parametrize("cut, count", [
        # "⏸ manual mode on · 1 shell · esc to interrupt · ↓ to manage"
        (12711, 1),
        # "Press Ctrl-C again 1 shell · ↓ to manage": a transient line covers the
        # count while the shell still runs, so 0 is not proof that none does.
        (13919, 0),
    ])
    def test_the_reader_on_the_recorded_footer(self, cut, count):
        recording = CLAUDE_RECORDING.read_bytes()
        assert recording[cut:cut + 1] == b"\x1b"
        assert send_now.background_shells(CLAUDE, _lines(recording[:cut])) == count

    def test_a_press_that_leaves_a_shell_running_says_so(self):
        screen = _screen()
        try:
            screen.feed(_claude_queued_screen())
            rec = _Recorder(screen, after=_claude_idle(IDLE_WITH_A_SHELL))
            outcome = send_now.press(CLAUDE, screen, write_lock=rec.lock, write=rec.write,
                                     waiting_on=lambda: None, release_timeout=2.0)
            assert outcome == {"pressed": True, "released": True, "background_shells": 1}
        finally:
            screen.close()

    def test_the_note_after_such_a_press_says_the_turn_can_end_while_it_runs(self):
        screen = _screen()
        try:
            screen.feed(_claude_queued_screen())
            watcher, _rec, notes = TestAfterSubmit()._after("claude", screen, after=_claude_idle(IDLE_WITH_A_SHELL))
            TestAfterSubmit()._run(watcher, now=True, from_assistant=True)
            [(_mid, text, outcome)] = notes
            assert text.startswith("Sent 000042 now")
            assert "claude shows 1 shell running in the background" in text
            assert "activity.background_shells" in text
            assert outcome["background_shells"] == 1
        finally:
            screen.close()

    @pytest.mark.parametrize("shells", [None, 0])
    def test_no_shell_adds_nothing_to_the_note(self, shells):
        assert send_now.shells_text("claude", shells) == ""


class TestAfterSubmit:
    def _after(self, harness, screen, *, waiting=None, after=b""):
        rec = _Recorder(screen, after=after)
        notes = []
        watcher = send_now.AfterSubmit(
            harness, "s-1", screen, write_lock=rec.lock, write=rec.write,
            waiting_on=lambda: waiting,
            post_note=lambda mid, text, outcome, *_: notes.append((mid, text, outcome)),
            queued_timeout=0.6, release_timeout=1.0,
        )
        return watcher, rec, notes

    def _run(self, watcher, message_id="000042", **kwargs):
        thread = watcher.submitted(message_id, **kwargs)
        if thread is not None:
            thread.join(timeout=5)
            assert not thread.is_alive()
        return thread

    def test_a_plain_human_message_starts_no_watch(self):
        screen = _screen()
        try:
            watcher, _rec, notes = self._after("claude", screen)
            assert self._run(watcher, now=False, from_assistant=False) is None
            assert notes == []
        finally:
            screen.close()

    def test_an_assistant_message_left_queued_gets_one_note(self):
        screen = _screen()
        try:
            screen.feed(_claude_queued_screen())
            watcher, rec, notes = self._after("claude", screen)
            self._run(watcher, now=False, from_assistant=True)
            assert notes == [("000042", send_now.queued_text("000042", "claude", "s-1"),
                              {"queued_in_harness": True})]
            assert rec.written == []
        finally:
            screen.close()

    def test_an_assistant_message_taken_at_once_gets_no_note(self):
        screen = _screen()
        try:
            watcher, _rec, notes = self._after("claude", screen)
            self._run(watcher, now=False, from_assistant=True)
            assert notes == []
        finally:
            screen.close()

    def test_now_presses_once_the_message_shows_queued(self):
        screen = _screen()
        try:
            screen.feed(_claude_queued_screen())
            watcher, rec, notes = self._after("claude", screen, after=b"\x1b[2J")
            self._run(watcher, now=True, from_assistant=True)
            assert rec.written == [b"\x18\x13"]
            [(mid, text, outcome)] = notes
            assert mid == "000042" and text.startswith("Sent 000042 now")
            assert outcome == {"queued_in_harness": True, "pressed": True, "released": True,
                               "background_shells": None}
        finally:
            screen.close()

    def test_now_under_a_dialog_is_refused_and_says_so(self):
        screen = _screen()
        try:
            screen.feed(_claude_queued_screen())
            watcher, rec, notes = self._after("claude", screen, waiting="approval")
            self._run(watcher, now=True, from_assistant=False)
            assert rec.written == []
            [(_, text, outcome)] = notes
            assert "send-now was refused" in text
            assert outcome["pressed"] is False and outcome["code"] == "send_now_refused"
        finally:
            screen.close()

    def test_now_with_an_unreadable_screen_is_not_reported_as_taken(self, monkeypatch):
        monkeypatch.setattr(send_now, "pyte", None)
        screen = send_now.ScreenModel(24, 80)
        watcher, rec, notes = self._after("claude", screen)
        self._run(watcher, now=True, from_assistant=True)
        assert rec.written == []
        [(_, text, outcome)] = notes
        assert text == f"Did not send 000042 now: {send_now.SCREEN_UNKNOWN}."
        assert outcome["reason"] == send_now.SCREEN_UNKNOWN

    def test_now_not_queued_reports_it_was_taken(self):
        screen = _screen()
        try:
            watcher, rec, notes = self._after("claude", screen)
            self._run(watcher, now=True, from_assistant=True)
            assert rec.written == []
            assert notes[0][1] == "000042 was not queued: claude took it at once."
        finally:
            screen.close()

    @pytest.mark.parametrize("harness", ["codex", "pi"])
    def test_now_on_a_harness_without_a_key_reports_the_reason(self, harness):
        screen = _screen()
        try:
            watcher, rec, notes = self._after(harness, screen)
            self._run(watcher, now=True, from_assistant=True)
            reason = send_now_profile(harness).reason
            assert notes == [("000042", f"Did not send 000042 now: {reason}.",
                              {"pressed": False, "reason": reason})]
            assert rec.written == []
        finally:
            screen.close()

    @pytest.mark.parametrize("used, read, says", [
        (b"\x1bm", True, "its footer was offering it (not verified live)"),
        (None, True, "agy was not showing its send-immediately hint (not verified live)"),
        (None, False, "lmer got no reading of agy's screen"),
    ], ids=["key", "not-offered", "unread"])
    def test_agy_now_reports_which_submit_it_got(self, used, read, says):
        screen = _screen()
        try:
            watcher, _rec, notes = self._after("agy", screen)
            self._run(watcher, now=True, from_assistant=True, submit_key_used=used, footer_read=read)
            [(_, text, outcome)] = notes
            assert outcome == {"pressed": used is not None}
            # Only what was observed: agy's setting, and an unread footer, are never claimed.
            assert says in text and "already set" not in text
            assert ("not showing" in text) is (read and used is None)
        finally:
            screen.close()

    def test_seen_queued_then_taken_before_the_key_says_so(self):
        """#783 review: the turn ended between the watch and the locked check."""
        queued, empty = _lines(_claude_queued_screen()), _lines(_claude_frame())
        screen = _Scripted([queued], then=empty)
        watcher, rec, notes = self._after("claude", screen)
        self._run(watcher, now=True, from_assistant=True)
        assert rec.written == []
        [(_, text, outcome)] = notes
        assert text == "000042 was taken by claude before the key was needed."
        assert "queued_in_harness" not in outcome and outcome["pressed"] is False

    def test_still_queued_but_the_composer_is_busy_says_so(self):
        """#783 review round 2: the queued line is still there, so the message was not taken."""
        queued = _lines(_claude_queued_screen())
        typing = _lines(_claude_frame([(14, "❯ Reply with BANANA."), (15, "  " + CLAUDE.queued_hint)],
                                      composer="❯ operator is typing"))
        watcher, rec, notes = self._after("claude", _Scripted([queued], then=typing))
        self._run(watcher, now=True, from_assistant=True)
        assert rec.written == []
        [(_, text, outcome)] = notes
        assert text.startswith("Your message 000042 is queued in claude; send-now was refused: ")
        assert outcome["queued_in_harness"] is True and outcome["reason"] == send_now.COMPOSER_BUSY
        assert "taken" not in text

    def test_an_echoed_queued_row_over_an_empty_composer_is_not_reported_queued(self):
        """#783 review round 3: the queued row alone never counts, in a note either."""
        queued = _lines(_claude_queued_screen())
        echoed = _lines(_claude_frame([(15, "  " + CLAUDE.queued_hint)]))
        watcher, rec, notes = self._after("claude", _Scripted([queued, queued], then=echoed))
        self._run(watcher, now=True, from_assistant=True)
        assert rec.written == []
        [(_, text, outcome)] = notes
        assert text == "000042 was taken by claude before the key was needed."
        assert "queued_in_harness" not in outcome

    def test_typing_during_the_watch_does_not_hide_the_queue(self):
        """#783 review round 3: a busy composer under the queued row is still a queue to report."""
        typing = _lines(_claude_frame([(14, "❯ Reply with BANANA."), (15, "  " + CLAUDE.queued_hint)],
                                      composer="❯ operator is typing"))
        watcher, rec, notes = self._after("claude", _Scripted([], then=typing))
        self._run(watcher, now=True, from_assistant=True)
        assert rec.written == []
        [(_, text, outcome)] = notes
        assert "took it at once" not in text
        assert outcome["queued_in_harness"] is True and outcome["reason"] == send_now.COMPOSER_BUSY

    def test_typing_after_the_press_is_not_a_release(self):
        """#783 review round 3: the queued row never went, so released is false."""
        queued = _lines(_claude_queued_screen())
        typing = _lines(_claude_frame([(14, "❯ Reply with BANANA."), (15, "  " + CLAUDE.queued_hint)],
                                      composer="❯ operator is typing"))
        watcher, rec, notes = self._after("claude", _Scripted([queued] * 3, then=typing))
        self._run(watcher, now=True, from_assistant=True)
        assert rec.written == [b"\x18\x13"]
        [(_, text, outcome)] = notes
        assert outcome["released"] is False
        assert text.endswith("The queued line was still showing afterwards.")

    def test_an_unreadable_screen_after_the_press_is_not_a_line_that_stayed(self):
        queued = _lines(_claude_queued_screen())
        # wait, warm-up and locked check read queued; after the key, nothing can be read.
        watcher, rec, notes = self._after("claude", _Scripted([queued] * 3, then=None))
        self._run(watcher, now=True, from_assistant=True)
        assert rec.written == [b"\x18\x13"]
        [(_, text, outcome)] = notes
        assert outcome["released"] is None
        assert text.endswith("lmer could not read the screen afterwards.")

    def test_agy_submit_key_says_when_the_footer_was_not_read(self):
        assert send_now.submit_key(AGY, _Scripted([], then=None)) == (None, False)

    def test_readable_then_unreadable_is_not_reported_as_taken(self):
        """#783 review: an overflow inside the watch leaves the screen unknown, not "taken"."""
        screen = _Scripted([_lines(_claude_frame())], then=None)
        watcher, rec, notes = self._after("claude", screen)
        self._run(watcher, now=True, from_assistant=True)
        assert rec.written == []
        [(_, text, outcome)] = notes
        assert text == f"Did not send 000042 now: {send_now.SCREEN_UNKNOWN}."
        assert send_now.wait_queued(CLAUDE, _Scripted([_lines(_claude_frame())], then=None),
                                    present=True, timeout=0.3, interval=0.05) is None

    def test_a_key_that_cannot_be_written_gets_a_note(self):
        screen = _screen()
        try:
            screen.feed(_claude_queued_screen())
            watcher, _rec, notes = self._after("claude", screen)

            def broken(_data):
                raise OSError(5, "Input/output error")
            watcher._write = broken
            self._run(watcher, now=True, from_assistant=True)
            [(_, text, outcome)] = notes
            assert text.startswith("Did not send 000042 now: the key could not be written")
            assert outcome["pressed"] is False
        finally:
            screen.close()

    @pytest.mark.parametrize("from_assistant", [True, False])
    def test_the_note_says_whose_message_it_was(self, from_assistant):
        """#783 review: only a note on Ratchet's own message goes to its feed."""
        seen = []
        watcher = send_now.AfterSubmit("codex", "s-1", None, write_lock=threading.Lock(), write=lambda b: 0,
                                       waiting_on=lambda: None,
                                       post_note=lambda mid, text, outcome, mine: seen.append(mine))
        self._run(watcher, now=True, from_assistant=from_assistant)
        assert seen == [from_assistant]

    def test_a_failing_note_post_is_logged_not_raised(self, caplog):
        screen = _screen()
        try:
            def boom(*_):
                raise RuntimeError("bus down")
            watcher = send_now.AfterSubmit("codex", "s-1", screen, write_lock=threading.Lock(),
                                           write=lambda b: 0, waiting_on=lambda: None, post_note=boom)
            self._run(watcher, now=True, from_assistant=False)
            assert "send_now_note_failed" in caplog.text
        finally:
            screen.close()
