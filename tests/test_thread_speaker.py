"""Who wrote a session's thread posts (issues #574, #626).

Several sessions share one Slack app or one matrix bot account, so every post a
session makes into a thread names which session it is, in a muted "Sent by"
line under the text: run, taskdef, project and host/session for a run;
assistant, project and host for a project's assistant.
"""
from __future__ import annotations

import dataclasses
from types import SimpleNamespace

import pytest

from lmer_cli import connector_lifecycle, thread_access, thread_posts
from lmer_cli.threads import CHANNEL_MATRIX, CHANNEL_SLACK
from lmer_platform import api, projects, registry, session_threads
from lmer_platform import project_context as project_scope
from lmer_platform import project_requests
from matrix_chat import connector as matrix_connector
from slack_chat import connector as slack_connector
from slack_chat.client import SlackError
from tests.connector_fakes import ROOM, MatrixRig, SlackRig, isolated_connectors  # noqa: F401
from tests.timing_budgets import DRAIN

#: Before tests/conftest.py's autouse ``untagged_speaker`` replaces it.
RESOLVE_SPEAKER = connector_lifecycle.resolve_speaker


def _agent(kind, text, **extra):
    return {"id": f"s/{kind}", "seq": 1, "kind": kind, "text": text,
            "source": {"channel": "agent"}, "meta": {}, **extra}


class TestTheLine:
    def test_slack_escapes_and_matrix_does_not(self):
        assert thread_posts.speaker_line("a<!channel>&b", slack_markup=True) == "Sent by a&lt;!channel&gt;&amp;b"
        assert thread_posts.speaker_line("a<b>", slack_markup=False) == "Sent by a<b>"

    def test_one_line_and_nothing_for_no_label(self):
        assert thread_posts.speaker_line("two\n  lines", slack_markup=False) == "Sent by two lines"
        assert thread_posts.speaker_line(None, slack_markup=True) == ""
        assert thread_posts.speaker_line("  ", slack_markup=True) == ""

    def test_the_plain_form_ends_with_the_line(self):
        assert thread_posts.signed("hi", "Sent by a") == "hi\nSent by a"
        assert thread_posts.signed("hi", None) == "hi"
        assert thread_posts.signed("hi", "") == "hi"


class TestRendering:
    """#626: the text leads with what was said; who said it goes under it."""

    @pytest.mark.parametrize("record, expected", [
        (_agent("message", "hello"), "hello"),
        (_agent("milestone", "pushed"), "🏁 pushed"),
        (_agent("status", "busy"), "[status] busy"),
        (_agent("message", "hi", meta={"thread": "the slack thread C9:1.0"}),
         "↗️ posted into the slack thread C9:1.0:\nhi"),
    ])
    def test_what_the_session_says_names_it_underneath(self, record, expected):
        assert slack_connector.render_outbound(record) == expected
        assert slack_connector.outbound_speaker(record, "run-a") == "run-a"

    def test_a_question_starts_with_the_question(self):
        text = slack_connector.render_outbound(_agent("question", "branch?", options=["main"]))
        assert text.startswith("❓ branch?\n1. main")

    @pytest.mark.parametrize("kind, expected", [
        ("message", "on it"), ("milestone", "🏁 on it"), ("question", "❓ on it"),
    ])
    def test_the_assistant_is_named_underneath(self, kind, expected):
        record = {"kind": kind, "text": "on it", "source": {"channel": "uber-lmer"},
                  "meta": {"session_origin": True}}
        assert slack_connector.render_outbound(record).startswith(expected)
        assert slack_connector.outbound_speaker(record, "Ratchet · Alpha · box") == "Ratchet · Alpha · box"

    def test_the_assistant_goes_by_its_name_before_its_project_is_known(self):
        record = {"kind": "message", "text": "on it", "source": {"channel": "uber-lmer"},
                  "meta": {"session_origin": True}}
        assert slack_connector.outbound_speaker(record) == "Ratchet"

    def test_the_fallback_follows_the_configured_name(self, monkeypatch):
        monkeypatch.setenv("LMER_PLATFORM_ASSISTANT_NAME", "Sprocket")
        record = {"kind": "message", "text": "on it", "source": {"channel": "uber-lmer"},
                  "meta": {"session_origin": True}}
        assert slack_connector.outbound_speaker(record) == "Sprocket"

    def test_the_assistant_writing_to_a_worker_is_not_the_worker_speaking(self):
        """The assistant posts onto a worker's bus as ``uber-lmer`` without the
        supervisor's own-record mark; the worker's name must not go under it."""
        record = {"kind": "message", "text": "Review the behavior", "source": {"channel": "uber-lmer"}, "meta": {}}
        assert slack_connector.render_outbound(record) == "💬 [Ratchet] Review the behavior"
        assert slack_connector.outbound_speaker(record, "develop-issue-574") is None

    def test_other_channels_keep_their_own_label(self):
        record = {"kind": "message", "text": "go", "source": {"channel": "terminal"}, "meta": {}}
        assert slack_connector.render_outbound(record) == "💬 [terminal] go"
        assert slack_connector.outbound_speaker(record, "run-a") is None

    def test_a_worker_not_yet_known_has_no_line(self):
        assert slack_connector.outbound_speaker(_agent("message", "hello")) is None


def test_a_thread_post_escapes_its_line_on_slack_only(monkeypatch):
    posted = []
    monkeypatch.setattr(thread_access, "_post_slack",
                        lambda ref, client, text, named, **kw: posted.append((text, kw["footer"])) or {})
    monkeypatch.setattr(thread_access, "_post_matrix",
                        lambda ref, client, text, named, **kw: posted.append((text, kw["footer"])) or {})
    monkeypatch.setattr(thread_access, "_thread_summary", lambda ref: {})
    for channel in (CHANNEL_SLACK, CHANNEL_MATRIX):
        thread_access.post_thread(None, "hi", label="<!channel> run", ref=SimpleNamespace(channel=channel), client=object())
    assert posted == [("hi", "Sent by &lt;!channel&gt; run"), ("hi", "Sent by <!channel> run")]


class TestNotices:
    def test_notices_do_not_name_the_session_inline(self):
        assert slack_connector.attachment_notice(None) == slack_connector.ATTACH_ACK
        assert slack_connector.detach_notice() == slack_connector.DETACH_NOTE
        launched = slack_connector.attachment_notice({"preset": "p"}, slack_markup=False)
        assert launched == "🔗 lmer is listening in this thread. Preset: p; model: harness default."


class TestWhoTheSpeakerIs:
    @pytest.fixture(autouse=True)
    def _host(self, monkeypatch):
        monkeypatch.setenv("LMER_HOST", "box")

    def test_a_run_is_its_title_else_its_slug(self, monkeypatch):
        monkeypatch.setattr(registry, "read_session", lambda session: {"kind": registry.WORKER_KIND})
        monkeypatch.setattr(session_threads.runs, "run_for_session", lambda session: ("h", "p", "slug-a"))
        title = {"value": "Title A"}
        monkeypatch.setattr(session_threads.meta, "read", lambda *identity: SimpleNamespace(title=title["value"]))
        assert session_threads.speaker_label("s1") == "Title A · box/s1"
        title["value"] = None
        assert session_threads.speaker_label("s1") == "slug-a · box/s1"

    def test_a_run_line_names_taskdef_project_host_and_session(self, monkeypatch):
        """#626: two hosts with the same slug in one thread read differently."""
        entry = {"kind": registry.WORKER_KIND, "task": {"taskdef": "develop"}}
        monkeypatch.setattr(registry, "read_session", lambda session: entry)
        monkeypatch.setattr(session_threads.runs, "run_for_session", lambda session: ("h", "grp/app", "auth-fix"))
        monkeypatch.setattr(session_threads.meta, "read", lambda *identity: SimpleNamespace(title=None))
        monkeypatch.setattr(projects, "session_home", lambda session: "p1")
        monkeypatch.setattr(projects, "get", lambda workspace: {"name": "Alpha"})
        sid = "s-20261118T151051-e9a11da82985"
        assert session_threads.speaker_label(sid) == "auth-fix · develop · Alpha · box/2985"
        monkeypatch.setenv("LMER_HOST", "other")
        assert session_threads.speaker_label(sid) == "auth-fix · develop · Alpha · other/2985"

    @pytest.mark.parametrize("title, slug, shown", [
        ("Fix login", "develop-issue-12", "Fix login · develop"),
        ("Developer notes", "x", "Developer notes · develop"),
        (None, "develop", "develop"),
    ])
    def test_the_taskdef_is_dropped_only_when_the_shown_name_says_it(self, monkeypatch, title, slug, shown):
        entry = {"kind": registry.WORKER_KIND, "task": {"taskdef": "develop"}}
        monkeypatch.setattr(registry, "read_session", lambda session: entry)
        monkeypatch.setattr(session_threads.runs, "run_for_session", lambda session: ("h", "grp/app", slug))
        monkeypatch.setattr(session_threads.meta, "read", lambda *identity: SimpleNamespace(title=title))
        monkeypatch.setattr(projects, "session_home", lambda session: None)
        assert session_threads.speaker_label("s-x-abcd1234") == f"{shown} · box/1234"

    def test_the_taskdef_is_left_out_when_the_slug_says_it(self, monkeypatch):
        entry = {"kind": registry.WORKER_KIND, "task": {"taskdef": "develop"}}
        monkeypatch.setattr(registry, "read_session", lambda session: entry)
        monkeypatch.setattr(session_threads.runs, "run_for_session", lambda session: ("h", "grp/app", "develop-issue-12"))
        monkeypatch.setattr(session_threads.meta, "read", lambda *identity: SimpleNamespace(title=None))
        monkeypatch.setattr(projects, "session_home", lambda session: None)
        assert session_threads.speaker_label("s-x-abcd1234") == "develop-issue-12 · box/1234"

    def test_the_assistant_names_its_project(self, monkeypatch):
        monkeypatch.setattr(registry, "read_session", lambda session: {"kind": registry.ASSISTANT_KIND})
        monkeypatch.setattr(projects, "session_home", lambda session: "p1")
        monkeypatch.setattr(projects, "get", lambda workspace: {"name": "  Alpha \n"})
        assert session_threads.speaker_label("s1") == "Ratchet · Alpha · box"

    def test_the_assistant_without_projects(self, monkeypatch):
        monkeypatch.setattr(registry, "read_session", lambda session: {"kind": registry.ASSISTANT_KIND})
        monkeypatch.setattr(projects, "session_home", lambda session: None)
        assert session_threads.speaker_label("s1") == "Ratchet · box"

    def test_the_assistant_tag_follows_the_configured_name(self, monkeypatch):
        """#581's name, on every path that names the assistant: the registry
        lookup, its failure fallback, and the platform's own label."""
        monkeypatch.setenv("LMER_PLATFORM_ASSISTANT_NAME", "Sprocket")
        monkeypatch.setattr(registry, "read_session", lambda session: {"kind": registry.ASSISTANT_KIND})
        monkeypatch.setattr(projects, "session_home", lambda session: "p1")
        monkeypatch.setattr(projects, "get", lambda workspace: {"name": "Alpha"})
        assert session_threads.speaker_label("s1") == "Sprocket · Alpha · box"
        assert session_threads.assistant_label(None) == "Sprocket"
        assert session_threads.assistant_label("p1", name="Cog") == "Cog · Alpha"

        def fail(workspace):
            raise OSError("database is locked")
        monkeypatch.setattr(projects, "get", fail)
        assert session_threads.speaker_label("s1") == "Sprocket · box"

    def test_an_unreadable_project_costs_only_the_project_name(self, monkeypatch):
        def missing(workspace):
            raise projects.ProjectError("gone")
        monkeypatch.setattr(projects, "get", missing)
        assert session_threads.assistant_label("p1") == "Ratchet"

    def test_a_session_nothing_registered_is_named_by_its_session(self, monkeypatch):
        monkeypatch.setattr(registry, "read_session", lambda session: None)
        monkeypatch.setattr(session_threads.runs, "run_for_session", lambda session: None)
        assert session_threads.speaker_label("s1") == "lmer session s1 · box"
        assert session_threads.speaker_label("s1", known_only=True) is None

    @pytest.mark.parametrize("broken", ["registry", "session_home", "projects.get"])
    def test_known_only_says_nothing_when_the_assistant_cannot_be_identified(self, monkeypatch, broken):
        def fail(*args):
            raise OSError("database is locked")
        monkeypatch.setattr(registry, "read_session",
                            fail if broken == "registry" else lambda session: {"kind": registry.ASSISTANT_KIND})
        monkeypatch.setattr(projects, "session_home", fail if broken == "session_home" else lambda session: "p1")
        monkeypatch.setattr(projects, "get", fail if broken == "projects.get" else lambda workspace: {"name": "Alpha"})
        assert session_threads.speaker_label("s1", known_only=True) is None

    def test_known_only_says_nothing_when_a_run_cannot_be_read(self, monkeypatch):
        def fail(session):
            raise OSError("unreadable")
        monkeypatch.setattr(registry, "read_session", lambda session: {"kind": registry.WORKER_KIND})
        monkeypatch.setattr(session_threads.runs, "run_for_session", fail)
        assert session_threads.speaker_label("s1", known_only=True) is None
        assert session_threads.speaker_label("s1") == "lmer session s1 · box"

    def test_known_only_keeps_the_answers_that_are_not_failures(self, monkeypatch):
        monkeypatch.setattr(registry, "read_session", lambda session: {"kind": registry.WORKER_KIND})
        monkeypatch.setattr(session_threads.runs, "run_for_session", lambda session: None)
        assert session_threads.speaker_label("s1", known_only=True) == "lmer session s1 · box"
        monkeypatch.setattr(registry, "read_session", lambda session: {"kind": registry.ASSISTANT_KIND})
        monkeypatch.setattr(projects, "session_home", lambda session: None)
        assert session_threads.speaker_label("s1", known_only=True) == "Ratchet · box"

    def test_the_platform_post_verb_names_the_project(self, monkeypatch):
        monkeypatch.setattr(projects, "enabled", lambda: True)
        monkeypatch.setattr(projects, "get", lambda workspace: {"name": "Alpha"})
        config = SimpleNamespace(assistant_name="Sprocket")
        with project_scope.bound("p1"):
            assert api._thread_label(SimpleNamespace(is_assistant=True), config) == "Sprocket · Alpha"


class TestProjectRequestReply:
    """The request-reply path posted bare text with no poster stamp, which is how
    a project's assistant and its worker became indistinguishable in #574."""

    @pytest.fixture(autouse=True)
    def _host(self, monkeypatch):
        monkeypatch.setenv("LMER_HOST", "box")

    def _row(self, transport):
        return {"transport": transport, "conversation": "C1" if transport == "slack" else "!r:example.org",
                "root": "1.0", "project_id": "p1", "payload": {"permalink": "unused"}}

    def test_slack_reply_is_tagged_and_attributed(self, monkeypatch):
        monkeypatch.setattr(projects, "get", lambda workspace: {"name": "Alpha"})
        client = SimpleNamespace(posted=[])
        client.post_message = lambda channel, root, text, footer=None: (
            client.posted.append(thread_posts.signed(text, footer)) or "9.1")
        assert project_requests._reply_as_assistant(self._row("slack"), "done", client) == "9.1"
        assert client.posted == ["done\nSent by Ratchet · Alpha · box"]
        poster = thread_posts.lookup("C1", "9.1")
        assert poster.author == "platform · Ratchet · Alpha"

    def test_the_reply_follows_the_configured_name(self, monkeypatch):
        monkeypatch.setenv("LMER_PLATFORM_ASSISTANT_NAME", "Sprocket")
        monkeypatch.setattr(projects, "get", lambda workspace: {"name": "Alpha"})
        client = SimpleNamespace(posted=[])
        client.post_message = lambda channel, root, text, footer=None: (
            client.posted.append(thread_posts.signed(text, footer)) or "9.2")
        project_requests._reply_as_assistant(self._row("slack"), "done", client)
        assert client.posted == ["done\nSent by Sprocket · Alpha · box"]
        assert thread_posts.lookup("C1", "9.2").author == "platform · Sprocket · Alpha"

    def test_matrix_reply_is_tagged_and_attributed(self, monkeypatch):
        monkeypatch.setattr(projects, "get", lambda workspace: {"name": "Alpha"})
        sent = []
        client = SimpleNamespace(send_thread_text=lambda room, root, text, extra=None, footer=None: (
            sent.append((thread_posts.signed(text, footer), extra)) or "$e"))
        project_requests._reply_as_assistant(self._row("matrix"), "done", client)
        (text, extra), = sent
        assert text == "done\nSent by Ratchet · Alpha · box"
        assert thread_posts.poster_from_matrix(extra).author == "platform · Ratchet · Alpha"


def test_the_connector_asks_the_platform(monkeypatch):
    monkeypatch.setattr(session_threads, "speaker_label", lambda session, known_only=False: f"label of {session}")
    assert RESOLVE_SPEAKER("s1") == "label of s1"


@pytest.mark.parametrize("failure", ["entry gone", "projects locked"])
def test_a_failed_lookup_keeps_the_tag_the_connector_has(tmp_path, monkeypatch, failure):
    """A rotated assistant's entry is removed before its last posts and its
    detach notice; neither that nor a locked database may relabel it."""
    monkeypatch.setattr(connector_lifecycle, "resolve_speaker", RESOLVE_SPEAKER)
    monkeypatch.setattr(connector_lifecycle, "SPEAKER_REFRESH_SECONDS", 0.0)
    monkeypatch.setenv("LMER_HOST", "box")
    registered = {"entry": {"kind": registry.ASSISTANT_KIND}}
    monkeypatch.setattr(registry, "read_session", lambda session: registered["entry"])
    monkeypatch.setattr(projects, "session_home", lambda session: "p1")
    name = {"value": "Alpha"}

    def get(workspace):
        if name["value"] is None:
            raise OSError("database is locked")
        return {"name": name["value"]}
    monkeypatch.setattr(projects, "get", get)
    connector = SlackRig(tmp_path).connector
    try:
        connector._ensure_ready()
        assert connector._speaker_label() == "Ratchet · Alpha · box"
        if failure == "entry gone":
            registered["entry"] = None
        else:
            name["value"] = None
        assert connector._speaker_label() == "Ratchet · Alpha · box"
        assert connector._footer() == "Sent by Ratchet · Alpha · box"
    finally:
        connector.stop(timeout=DRAIN)


def test_a_session_nothing_registered_is_still_tagged(tmp_path, monkeypatch):
    monkeypatch.setattr(connector_lifecycle, "resolve_speaker", RESOLVE_SPEAKER)
    monkeypatch.setattr(registry, "read_session", lambda session: None)
    monkeypatch.setattr(session_threads.runs, "run_for_session", lambda session: None)
    monkeypatch.setenv("LMER_HOST", "box")
    connector = SlackRig(tmp_path).connector
    try:
        connector._ensure_ready()
        session = connector._state.session
        assert connector._speaker_label() == f"lmer session {session} · box"
    finally:
        connector.stop(timeout=DRAIN)


@pytest.mark.parametrize("channel", ["slack", "matrix"])
@pytest.mark.parametrize("kind", ["assistant", "run"])
def test_the_platform_session_id_names_the_speaker_not_the_bus_one(channel, kind, tmp_path, monkeypatch):
    """The supervisor reports the container's own session id ("sess-1" here);
    the platform knows the session as another id, and only that one is in its
    registry and runs index. Looked up by the bus id, every platform session
    fell back to ``lmer session <bus id>`` (#574, found live)."""
    monkeypatch.setattr(connector_lifecycle, "resolve_speaker", RESOLVE_SPEAKER)
    monkeypatch.setenv("LMER_HOST", "box")
    known = "s-plat"
    entry = {"kind": registry.ASSISTANT_KIND if kind == "assistant" else registry.WORKER_KIND}
    monkeypatch.setattr(registry, "read_session", lambda session: entry if session == known else None)
    monkeypatch.setattr(projects, "session_home", lambda session: "p1" if session == known else None)
    monkeypatch.setattr(projects, "get", lambda workspace: {"name": "Alpha"})
    monkeypatch.setattr(session_threads.runs, "run_for_session",
                        lambda session: ("h", "p", "develop-issue-574") if session == known else None)
    monkeypatch.setattr(session_threads.meta, "read", lambda *identity: SimpleNamespace(title=None))
    rig = (SlackRig if channel == "slack" else MatrixRig)(tmp_path)
    connector = rig.connector
    connector.config = dataclasses.replace(connector.config, platform_session=known)
    if channel == "matrix":
        connector.connect()
    expected = "Ratchet · Alpha · box" if kind == "assistant" else "develop-issue-574 · Alpha · box/plat"
    try:
        connector._send_record(_agent("message", "hello"))
        connector._state.finish(lambda: None)
        assert connector._state.session == "sess-1"
        sent = rig.slack.posted if channel == "slack" else rig.matrix.sent
        assert sent[-1][2] == f"hello\nSent by {expected}"
    finally:
        connector.stop(timeout=DRAIN)


@pytest.mark.parametrize("module", [slack_connector, matrix_connector])
def test_the_platform_session_id_is_read_from_the_environment(module):
    env = {"LMER_SUPERVISOR_URL": "http://127.0.0.1:1", "LMER_FASTAPI_TOKEN": "tok",
           "LMER_SLACK_CHANNEL": "C1", "LMER_SLACK_THREAD_TS": "1.0", "SLACK_BOT_TOKEN": "xoxb-test",
           "LMER_MATRIX_ROOM_ID": ROOM, "LMER_MATRIX_THREAD_EVENT": "$root",
           "LMER_MATRIX_HOMESERVER": "https://matrix.example.org", "LMER_MATRIX_USER_ID": "@bot:example.org",
           "LMER_MATRIX_ACCESS_TOKEN": "fixture-token"}
    assert module.ConnectorConfig.from_env({**env, "LMER_CHAT_PLATFORM_SESSION": " s-plat "}).platform_session == "s-plat"
    assert module.ConnectorConfig.from_env({**env, "LMER_CHAT_PLATFORM_SESSION": ""}).platform_session is None
    assert module.ConnectorConfig.from_env(env).platform_session is None


@pytest.fixture
def speaker(monkeypatch):
    current = {"label": "develop-issue-574"}
    monkeypatch.setattr(connector_lifecycle, "resolve_speaker", lambda session, **kwargs: current["label"])
    return current


@pytest.mark.parametrize("channel", ["slack", "matrix"])
def test_a_connector_signs_what_its_session_says(channel, tmp_path, speaker):
    rig = (SlackRig if channel == "slack" else MatrixRig)(tmp_path)
    connector = rig.connector
    if channel == "matrix":
        connector.connect()
    try:
        connector._send_record(_agent("message", "hello"))
        connector._state.finish(lambda: None)
        sent = rig.slack.posted if channel == "slack" else rig.matrix.sent
        assert sent[-1][2] == "hello\nSent by develop-issue-574"
        connector._notice(connector._attachment_notice(), "attached", connector._footer())
        assert sent[-1][2].startswith(slack_connector.ATTACH_ACK)
        assert sent[-1][2].endswith("\nSent by develop-issue-574")
    finally:
        connector.stop(timeout=DRAIN)


@pytest.mark.parametrize("channel", ["slack", "matrix"])
@pytest.mark.parametrize("source", [{"channel": "uber-lmer"}, {"channel": "platform", "author": "tester"}])
def test_a_relayed_record_carries_no_line_naming_this_session(channel, source, tmp_path, speaker):
    """What the session only relays (Ratchet writing onto a worker's bus, the
    operator typing in the platform) is not the session speaking, so no line
    under it may name the session."""
    rig = (SlackRig if channel == "slack" else MatrixRig)(tmp_path)
    connector = rig.connector
    if channel == "matrix":
        connector.connect()
    try:
        connector._send_record({"id": "s/relayed", "seq": 1, "kind": "message", "text": "relayed",
                                "source": source, "meta": {}})
        connector._state.finish(lambda: None)
        sent = rig.slack.posted if channel == "slack" else rig.matrix.sent
        assert "Sent by" not in sent[-1][2]
        assert sent[-1][2].startswith("💬 [")
    finally:
        connector.stop(timeout=DRAIN)


def test_a_withheld_attachment_note_names_the_session_on_matrix(tmp_path, speaker):
    """On matrix the note is its own event, signed like the text."""
    store = tmp_path / "uploads"
    store.mkdir()
    (store / "report.txt").write_text("all green", encoding="utf-8")
    rig = MatrixRig(tmp_path, uploads=str(store))
    rig.connector.room_id = ROOM
    record = {**_agent("message", "see"),
              "attachments": [{"name": "report.txt", "media_type": "text/plain", "bytes": 9,
                               "path": "/home/developer/.lmer-uploads/report.txt"}]}
    try:
        rig.connector._post_outbound(record, {})
        notes = [sent[2] for sent in rig.matrix.sent if "withheld" in sent[2]]
        assert notes and all(note.startswith("📎 report.txt withheld:")
                             and note.endswith("\nSent by develop-issue-574") for note in notes)
    finally:
        rig.connector.stop(timeout=DRAIN)


def test_a_thread_posts_withheld_note_names_the_session_on_matrix(monkeypatch):
    sent = []
    client = SimpleNamespace(send_thread_text=lambda room, event, text, **kw: (
        sent.append(thread_posts.signed(text, kw.get("footer"))) or "$e"))
    monkeypatch.setattr(thread_access, "_matrix_attachment", lambda *args, **kw: "not readable")
    ref = SimpleNamespace(channel=CHANNEL_MATRIX, key={"room": "!r:example.org", "event": "$root"})
    thread_access._post_matrix(ref, client, "here", [{"name": "a.md"}], store=None, env={},
                               footer="Sent by run-a")
    assert sent == ["here\nSent by run-a", "📎 a.md withheld: not readable\nSent by run-a"]


def test_a_resumed_notice_keeps_the_line_it_committed_to(tmp_path, speaker, monkeypatch):
    """A notice is rebuilt from its pending source alone, footer included."""
    monkeypatch.setattr(connector_lifecycle, "SPEAKER_REFRESH_SECONDS", 0.0)
    rig = SlackRig(tmp_path)
    connector = rig.connector
    try:
        connector._ensure_ready()
        rig.slack.fail_post = True
        with pytest.raises(SlackError):
            connector._notice(slack_connector.DETACH_NOTE, "detached", connector._footer())
        speaker["label"] = "Renamed run"
        rig.slack.fail_post = False
        connector._resume_notice(connector._state.data["pending"]["source"])
        assert rig.slack.posted[-1][2] == f"{slack_connector.DETACH_NOTE}\nSent by develop-issue-574"
    finally:
        connector.stop(timeout=DRAIN)


def test_a_retried_send_keeps_the_text_it_committed_to(tmp_path, speaker, monkeypatch):
    """Delivery refuses changed content on a retry, so a run titled between a
    rejected send and its retry must re-send the first rendering, not block."""
    monkeypatch.setattr(connector_lifecycle, "SPEAKER_REFRESH_SECONDS", 0.0)
    rig = SlackRig(tmp_path)
    connector = rig.connector
    record = _agent("message", "one")
    try:
        rig.slack.fail_post = True
        with pytest.raises(SlackError):
            connector._send_record(record)
        speaker["label"] = "Renamed run"
        rig.slack.fail_post = False
        connector._send_record(record)
        connector._state.finish(lambda: None)
        assert [text for _, _, text in rig.slack.posted] == ["one\nSent by develop-issue-574"]
        connector._send_record({**_agent("message", "two"), "id": "s/two", "seq": 2})
        assert rig.slack.posted[-1][2] == "two\nSent by Renamed run"
    finally:
        connector.stop(timeout=DRAIN)


@pytest.mark.parametrize("channel", ["slack", "matrix"])
def test_a_mirrored_post_and_its_line_fit_the_post_cap(channel, tmp_path, speaker):
    """Review of !490: the line was added after the body's own 3500 cut."""
    speaker["label"] = "auth fix · develop · Alpha · box1/2985"
    rig = (SlackRig if channel == "slack" else MatrixRig)(tmp_path)
    connector = rig.connector
    if channel == "matrix":
        connector.connect()
    try:
        connector._send_record(_agent("message", "w" * 5000))
        connector._state.finish(lambda: None)
        sent = rig.slack.posted if channel == "slack" else rig.matrix.sent
        assert len(sent[-1][2]) == {"slack": 3500, "matrix": 3000}[channel]
        assert sent[-1][2].endswith("…\nSent by auth fix · develop · Alpha · box1/2985")
    finally:
        connector.stop(timeout=DRAIN)


def test_a_committed_pair_is_resent_as_committed(tmp_path, speaker, monkeypatch):
    """The cut is made once, before the pair is committed: a retry under a
    longer line re-sends the first pair, since delivery refuses changed content."""
    monkeypatch.setattr(connector_lifecycle, "SPEAKER_REFRESH_SECONDS", 0.0)
    rig = SlackRig(tmp_path)
    connector = rig.connector
    record = _agent("message", "w" * 5000)
    try:
        rig.slack.fail_post = True
        with pytest.raises(SlackError):
            connector._send_record(record)
        first = dict(connector._state.data["pending"]["parts"]["text"]["payload"])
        speaker["label"] = "a much longer run title · develop · Alpha · box1/2985"
        rig.slack.fail_post = False
        connector._send_record(record)
        connector._state.finish(lambda: None)
        assert rig.slack.posted[-1][2] == thread_posts.signed(first["text"], first["footer"])
        assert len(rig.slack.posted[-1][2]) == thread_posts.MAX_POST_CHARS
    finally:
        connector.stop(timeout=DRAIN)


def test_a_relayed_records_withheld_note_names_nobody(tmp_path, speaker):
    """The note is about the relayed record's file, so it is signed as the
    record is: by nobody here."""
    store = tmp_path / "uploads"
    store.mkdir()
    (store / "report.txt").write_text("all green", encoding="utf-8")
    rig = MatrixRig(tmp_path, uploads=str(store))
    rig.connector.room_id = ROOM
    record = {"id": "s/relayed", "seq": 1, "kind": "message", "text": "see", "meta": {},
              "source": {"channel": "uber-lmer"},
              "attachments": [{"name": "report.txt", "media_type": "text/plain", "bytes": 9,
                               "path": "/home/developer/.lmer-uploads/report.txt"}]}
    try:
        rig.connector._post_outbound(record, {})
        notes = [sent[2] for sent in rig.matrix.sent if "withheld" in sent[2]]
        assert notes and not any("Sent by" in note for note in notes)
    finally:
        rig.connector.stop(timeout=DRAIN)
