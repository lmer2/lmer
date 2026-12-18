"""The supervisor's side of send-now (issue #783): the route, the relay, the note."""
from __future__ import annotations

import hashlib
import threading

import pytest
from fastapi.testclient import TestClient

from lmer_cli import harness_activity, send_now, supervisor
from lmer_cli.comms import (
    ACCEPTED_DUPLICATE, CHANNEL_PLATFORM, CHANNEL_SLACK, CHANNEL_UBER, KIND_MESSAGE,
    KIND_NOTE, META_SEND_NOW, MessageLog, Source,
)
from lmer_cli.harness import send_now_profile
from tests.conftest import strip_lmer_env

CONTROL = "control-token-value"
CONTROL_AUTH = {"Authorization": f"Bearer {CONTROL}"}
AGENT_AUTH = {"Authorization": "Bearer agent-token-value"}


@pytest.fixture(autouse=True)
def _clean_lmer_env(monkeypatch):
    strip_lmer_env(monkeypatch)


@pytest.fixture
def log(tmp_path):
    return MessageLog("sess-1", str(tmp_path / "messages.jsonl"))


def _app(log, **kwargs):
    app = supervisor._build_fastapi_app(
        supervisor.OutputBuffer(limit=1024), lambda data: len(data), "", comms=log,
        agent_token="agent-token-value",
        token_hash=hashlib.sha256(CONTROL.encode()).hexdigest(), **kwargs,
    )
    return TestClient(app)


class _Watch:
    """Stands in for :class:`send_now.AfterSubmit`; records what the relay told it."""

    def __init__(self, harness="claude", screen=None):
        self.profile = send_now_profile(harness)
        self.screen = screen
        self.calls = []

    def submitted(self, message_id, **kwargs):
        self.calls.append((message_id, kwargs))


class TestSubmitTerminator:
    def test_the_submit_key_replaces_the_cr_as_its_own_write(self):
        writes = []
        supervisor._submit_payload(lambda data: writes.append(data) or len(data), "hello",
                                   settle=0, enter=b"\x1bm")
        assert writes == [b"hello", b"\x1bm"]

    @pytest.mark.parametrize("probe", [None, lambda: 0], ids=["no-probe", "probed"])
    def test_a_chosen_terminator_is_chosen_after_the_text_is_written(self, probe):
        """#783 review round 2: agy's key is read from the screen the key lands on."""
        writes = []

        def choose():
            seen.append(list(writes))
            return b"\x1bm"

        seen = []
        supervisor._submit_payload(lambda data: writes.append(data) or len(data), "hello",
                                   settle=0, enter=choose, probe=probe, drain_timeout=0.01)
        [before] = seen
        assert before and b"hello" in b"".join(before), "the text was typed before the key was chosen"
        assert writes[-1] == b"\x1bm" and writes[:-1] == before

    def test_a_failing_footer_read_still_terminates_the_text(self, log, monkeypatch, caplog):
        """#783 review round 2 nit: the typed text is never left without its terminator."""
        def broken(*_a):
            raise RuntimeError("parser bug")

        monkeypatch.setattr(send_now, "submit_key", broken)
        watch = _Watch("agy", object())
        writes = []
        message, _ = log.append(kind=KIND_MESSAGE, text="go", source=Source(CHANNEL_UBER), send_now=True)

        def submit(text, enter=None):
            return supervisor._submit_payload(lambda data: writes.append(data) or len(data), text,
                                              settle=0, enter=enter)

        supervisor._relay_message(log, message, submit, "agy", after_submit=watch)
        assert writes[-1] == b"\r"
        assert watch.calls[0][1] == {"now": True, "from_assistant": True, "submit_key_used": None,
                                     "footer_read": False}
        assert "send_now_submit_key_failed" in caplog.text

    def test_the_default_is_still_a_cr(self):
        writes = []
        supervisor._submit_payload(lambda data: writes.append(data) or len(data), "hello", settle=0)
        assert writes == [b"hello", b"\r"]


class TestRelay:
    def _message(self, log, channel=CHANNEL_SLACK, now=False):
        message, _ = log.append(kind=KIND_MESSAGE, text="go", source=Source(channel), send_now=now)
        return message

    def test_a_human_message_is_handed_to_the_watch_as_not_now(self, log):
        watch = _Watch()
        submitted = []
        message = self._message(log)
        supervisor._relay_message(log, message, lambda text: submitted.append(text) or (3, "read"),
                                  "claude", after_submit=watch)
        assert submitted == ["[slack] go"]
        assert watch.calls == [(message.id, {"now": False, "from_assistant": False, "submit_key_used": None, "footer_read": False})]

    def test_an_assistant_message_with_now_is_flagged_both_ways(self, log):
        watch = _Watch()
        message = self._message(log, channel=CHANNEL_UBER, now=True)
        supervisor._relay_message(log, message, lambda text: (3, "read"), "claude", after_submit=watch)
        assert watch.calls[0][1] == {"now": True, "from_assistant": True, "submit_key_used": None, "footer_read": False}

    def test_agy_now_submits_with_alt_m_while_its_hint_shows(self, log):
        screen = send_now.ScreenModel(40, 120)
        try:
            screen.feed(b"\x1b[2J\x1b[39;1H(alt+m to send immediately)")
            watch = _Watch("agy", screen)
            calls = []

            def submit(text, enter=None):
                # The terminator is chosen when the submit writes it, under its lock.
                calls.append(supervisor._terminator(enter))
                return 3, "read"

            supervisor._relay_message(log, self._message(log, now=True), submit, "agy", after_submit=watch)
            supervisor._relay_message(log, self._message(log), submit, "agy", after_submit=watch)
            assert calls == [b"\x1bm", b"\r"]
            assert watch.calls[0][1]["submit_key_used"] == b"\x1bm"
            assert watch.calls[0][1]["footer_read"] is True
        finally:
            screen.close()

    def test_codex_delivery_is_untouched_and_still_reported(self, log):
        class Codex:
            delivered = []

            def deliver(self, text, client_id=None, adapter_converges=False):
                self.delivered.append((text, client_id))
                return {"delivery_id": client_id}

        codex = Codex()
        watch = _Watch("codex")
        message = self._message(log, now=True)

        def submit(_text):
            raise AssertionError("codex never goes through the PTY")

        receipt = supervisor._relay_message(log, message, submit, "codex", codex, after_submit=watch)
        assert codex.delivered == [("[slack] go", message.id)]
        assert receipt["delivery_id"] == message.id
        assert watch.calls == [(message.id, {"now": True, "from_assistant": False, "submit_key_used": None, "footer_read": False})]

    def test_a_watch_that_cannot_start_does_not_fail_the_relay(self, log, caplog):
        class Broken(_Watch):
            def submitted(self, *_a, **_k):
                raise RuntimeError("no threads left")

        receipt = supervisor._relay_message(log, self._message(log), lambda text: (3, "read"), "claude",
                                            after_submit=Broken())
        assert receipt["bytes_written"] == 3
        assert "send_now_watch_failed" in caplog.text

    def test_the_inbound_relay_passes_its_watch_on(self, log):
        watch = _Watch()
        relay = supervisor._InboundRelay(log, lambda text: (3, "read"), "claude", after_submit=watch)
        message = self._message(log)
        relay.enqueue(message)
        relay.flush()
        assert [call[0] for call in watch.calls] == [message.id]


class TestMessagesRoute:
    def test_the_platform_stamps_send_now_on_a_message(self, log):
        client = _app(log)
        reply = client.post("/messages", json={
            "kind": "message", "text": "stop and read this", "source": {"channel": "uber-lmer"},
            "send_now": True,
        }, headers=CONTROL_AUTH)
        assert reply.status_code == 200
        assert reply.json()["message"]["meta"][META_SEND_NOW] is True

    def test_the_session_may_not_ask_for_send_now(self, log):
        reply = _app(log).post("/messages", json={"kind": "note", "text": "x", "send_now": True},
                               headers=AGENT_AUTH)
        assert reply.status_code == 403

    def test_a_callers_own_meta_send_now_is_dropped(self, log):
        reply = _app(log).post("/messages", json={
            "kind": "message", "text": "x", "source": {"channel": "slack"}, "meta": {"send_now": True},
        }, headers=CONTROL_AUTH)
        assert META_SEND_NOW not in reply.json()["message"]["meta"]

    def test_only_a_message_carries_it(self, log):
        record, _ = log.append(kind=KIND_NOTE, text="n", source=Source(CHANNEL_PLATFORM), send_now=True)
        assert META_SEND_NOW not in record.meta


class TestSendNowRoute:
    def test_a_press_answers_200(self, log):
        client = _app(log, send_now=lambda: {"pressed": True, "released": True})
        reply = client.post("/send-now", headers=CONTROL_AUTH)
        assert reply.status_code == 200
        assert reply.json() == {"pressed": True, "released": True}

    def test_a_refusal_answers_409_with_its_reason(self, log):
        refusal = send_now.refusal(send_now_profile("pi").reason)
        reply = _app(log, send_now=lambda: refusal).post("/send-now", headers=CONTROL_AUTH)
        assert reply.status_code == 409
        assert reply.json() == {"pressed": False, "code": "send_now_refused",
                                "reason": send_now_profile("pi").reason}

    def test_the_session_cannot_press(self, log):
        pressed = []
        reply = _app(log, send_now=lambda: pressed.append(1) or {"pressed": True}).post(
            "/send-now", headers=AGENT_AUTH)
        assert reply.status_code == 403
        assert pressed == []

    def test_without_a_screen_model_it_is_unavailable(self, log):
        assert _app(log).post("/send-now", headers=CONTROL_AUTH).status_code == 503

    @pytest.mark.parametrize("queued, expected", [(None, None), (lambda: True, True), (lambda: None, None)])
    def test_healthz_reports_queued(self, log, queued, expected):
        reply = _app(log, queued=queued).get("/healthz", headers=CONTROL_AUTH)
        assert reply.json()["queued"] is expected

    @pytest.mark.parametrize("shells, expected", [(None, None), (lambda: 1, 1), (lambda: 0, 0), (lambda: None, None)])
    def test_healthz_reports_background_shells(self, log, shells, expected):
        reply = _app(log, background_shells=shells).get("/healthz", headers=CONTROL_AUTH)
        assert reply.json()["background_shells"] == expected


class TestNote:
    def test_one_off_thread_platform_note_per_message(self, log):
        supervisor._post_send_now_note(log, "sess-1/000007", "Your message is queued.", {"queued_in_harness": True})
        supervisor._post_send_now_note(log, "sess-1/000007", "again", {})
        [note] = [record for record in log.read_since(0)[0] if record.kind == KIND_NOTE]
        assert note.source.channel == CHANNEL_PLATFORM
        assert note.source.ref == "send-now:sess-1/000007"
        assert note.meta["off_thread"] is True
        assert note.meta["regarding"] == "sess-1/000007"
        assert note.meta["send_now_outcome"] == {"queued_in_harness": True}

    def test_a_queued_assistant_message_ends_in_a_note_end_to_end(self, log):
        screen = send_now.ScreenModel(40, 120)
        try:
            claude = send_now_profile("claude")
            watch = send_now.AfterSubmit(
                "claude", "s-9", screen, write_lock=threading.Lock(), write=lambda data: len(data),
                waiting_on=lambda: None,
                post_note=lambda mid, text, outcome, mine: supervisor._post_send_now_note(log, mid, text, outcome, mine),
                queued_timeout=2.0,
            )

            def submit(_text):
                rule = b"\xe2\x94\x80" * 120
                screen.feed(b"\x1b[2J\x1b[15;1H  " + claude.queued_hint.encode()
                            + b"\x1b[37;1H" + rule + b"\x1b[38;1H" + claude.queued_marker.encode()
                            + b"\x1b[39;1H" + rule + b"\x1b[40;1H  footer")
                return 3, "read"

            message, _ = log.append(kind=KIND_MESSAGE, text="hi", source=Source(CHANNEL_UBER))
            supervisor._relay_message(log, message, submit, "claude", after_submit=watch)
            deadline = threading.Event()
            for _ in range(40):
                notes = [r for r in log.read_since(0)[0] if r.kind == KIND_NOTE]
                if notes:
                    break
                deadline.wait(0.1)
            assert [n.text for n in notes] == [send_now.queued_text(message.id, "claude", "s-9")]
            # Ratchet's own message: the note goes to its feed (docs/SEND-NOW.md).
            assert notes[0].meta["for_assistant"] is True
        finally:
            screen.close()


class TestWaitingNow:
    def _reporter(self, monkeypatch, reading=None, error=None):
        reporter = harness_activity.ActivityReporter(debounce=30.0)

        def raw(_idle, _now):
            if error:
                raise error
            return reading, None

        monkeypatch.setattr(reporter, "_raw", raw)
        return reporter

    def test_a_dialog_is_seen_at_once_despite_the_debounce(self, monkeypatch):
        reporter = self._reporter(monkeypatch, harness_activity.Reading(
            harness_activity.WAITING, waiting_on="approval"))
        assert reporter.waiting_on_now(0.0) == "approval"

    def test_waiting_on_nothing_named_still_counts(self, monkeypatch):
        reporter = self._reporter(monkeypatch, harness_activity.Reading(harness_activity.WAITING))
        assert reporter.waiting_on_now(0.0) == "a prompt"

    def test_working_is_not_waiting(self, monkeypatch):
        reporter = self._reporter(monkeypatch, harness_activity.Reading(harness_activity.WORKING))
        assert reporter.waiting_on_now(0.0) is None

    def test_a_real_unreadable_activity_file_counts_as_waiting(self, tmp_path):
        path = tmp_path / "activity.json"
        path.write_text("not json")
        reporter = harness_activity.ActivityReporter(file_path=path, debounce=0.0)
        assert reporter.waiting_on_now(0.0) == "an unreadable activity report"

    def test_a_harness_that_reports_nothing_has_no_guard(self):
        reporter = harness_activity.ActivityReporter(file_path=None, debounce=0.0)
        assert reporter.waiting_on_now(0.0) is None

    def test_an_unreadable_report_refuses(self, monkeypatch):
        reporter = self._reporter(monkeypatch, error=OSError("gone"))
        assert reporter.waiting_on_now(0.0) == "an unreadable activity report"


def test_duplicate_constant_is_what_the_note_relies_on(log):
    log.append(kind=KIND_NOTE, text="a", source=Source(CHANNEL_PLATFORM, ref="send-now:x"))
    _, accepted = log.append(kind=KIND_NOTE, text="b", source=Source(CHANNEL_PLATFORM, ref="send-now:x"))
    assert accepted == ACCEPTED_DUPLICATE
