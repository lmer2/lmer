"""Connected threads once grants decide (issue #754, T13).

The daemon's answer about a poster is faked at :func:`lmer_cli.person_access.poster`;
the connectors, their transports and the bus are the test rigs the connector
suites use. What must hold: a human post carries the poster's stamp; a post from
someone with no grant here is not relayed unless the connection is open, and then
it is stamped ``authority=none`` and unverified; only the ``operator`` scope
answers an operator-only question, on Slack and Matrix alike, and the Matrix env
list no longer decides it; a post is held, not relayed unstamped, while the
daemon cannot answer; before grants nothing changes.
"""
from __future__ import annotations

import dataclasses
from types import SimpleNamespace

import pytest

from ask_channel import signal_cli
from lmer_cli import comms, connector_process, person_access, thread_posts
from lmer_platform import client as platform_client
from matrix_chat import connector as matrix_connector
from slack_chat import connector as slack_connector
from slack_chat import registry
from tests.conftest import strip_lmer_env
from tests.test_matrix_chat import OPERATOR, ROOM as MATRIX_ROOM, Rig as MatrixRig
from tests.test_slack_connector import PNG_FILE, Rig as SlackRig, _stub_file_download

ROBIN, SAM = "U0ROBIN001", "U0SAM00001"
ROBIN_MX = "@robin:example.org"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    """What both connector suites isolate: env, and the host's thread registries."""
    strip_lmer_env(monkeypatch)
    monkeypatch.setattr(registry, "REGISTRY_DIR", str(tmp_path / "thread-owners"))
    monkeypatch.setattr(thread_posts, "REGISTRY_DIR", str(tmp_path / "thread-posts"))


def _access(table):
    """A fake daemon: sender → Access, or None while grants do not decide."""
    def poster(transport, sender, conversation, root, session):
        answer = table.get(sender, "missing")
        if isinstance(answer, Exception):
            raise answer
        if answer == "missing":
            return person_access.Access(None, (), table.get("open", False))
        return answer
    return poster


def _grant(person, *scopes):
    return person_access.Access(person, tuple(scopes), False)


@pytest.fixture
def slack(tmp_path):
    rig = SlackRig(tmp_path)
    yield rig
    rig.connector.stop()
    rig.bus._session._http.close()
    rig.log.close()


@pytest.fixture
def matrix(tmp_path):
    rig = MatrixRig(tmp_path)
    rig.connector.replay()
    yield rig
    rig.connector.stop()
    rig.bus._session._http.close()
    rig.log.close()


def _last(rig):
    return rig.log.read_since(0)[0][-1]


def _gate(rig):
    return rig.agent("question", "merge?", options=["approved", "rejected"], meta={comms.META_OPERATOR_ONLY: True})


# --- Slack -----------------------------------------------------------------------------

def test_slack_a_granted_post_carries_the_stamp(slack, monkeypatch):
    monkeypatch.setattr(person_access, "poster", _access({ROBIN: _grant("robin", "converse", "steer")}))
    slack.connector._poll_thread(replay=True)
    slack.slack.human_says("please look", user=ROBIN)
    assert slack.connector._poll_thread() == 1
    record = _last(slack)
    assert (record.meta[comms.META_PERSON], record.meta[comms.META_PERSON_AUTHORITY]) == ("robin", "converse+steer")
    assert comms.relay_label(record) == "[slack · robin · authority=converse+steer]"


def test_slack_a_post_from_someone_without_a_grant_is_not_relayed(slack, monkeypatch):
    monkeypatch.setattr(person_access, "poster", _access({}))
    slack.connector._poll_thread(replay=True)
    before = len(slack.log.read_since(0)[0])
    slack.slack.human_says("let me in", user=SAM)
    slack.connector._poll_thread()  # counts what it handled, not what reached the bus
    assert len(slack.log.read_since(0)[0]) == before


def test_slack_an_open_connection_relays_them_unverified_and_stamped_none(slack, monkeypatch):
    monkeypatch.setattr(person_access, "poster", _access({"open": True}))
    slack.connector._poll_thread(replay=True)
    slack.slack.human_says("customer question", user=SAM)
    assert slack.connector._poll_thread() == 1
    assert comms.relay_label(_last(slack)) == "[slack · unverified · authority=none]"


@pytest.mark.parametrize("scopes, answers", [(("converse", "answer"), False), (("converse", "operator"), True)])
def test_slack_only_the_operator_scope_answers_an_operator_only_question(slack, monkeypatch, scopes, answers):
    monkeypatch.setattr(person_access, "poster", _access({ROBIN: _grant("robin", *scopes)}))
    slack.connector._poll_thread(replay=True)
    question = _gate(slack)
    slack.slack.human_says("approved", user=ROBIN)
    assert slack.connector._poll_thread() == 1
    assert (_last(slack).kind == "answer") is answers
    assert slack.log.question(str(question.seq)).open is not answers


def test_slack_a_post_is_held_while_the_daemon_cannot_answer(slack, monkeypatch):
    table = {ROBIN: person_access.PosterUnknown("daemon down")}
    monkeypatch.setattr(person_access, "poster", _access(table))
    slack.connector._poll_thread(replay=True)
    before = len(slack.log.read_since(0)[0])
    slack.slack.human_says("are you there", user=ROBIN)
    assert slack.connector._poll_thread() == 0, "held quietly, not a failure"
    assert len(slack.log.read_since(0)[0]) == before
    table[ROBIN] = _grant("robin", "converse")
    assert slack.connector._poll_thread() == 1
    assert _last(slack).meta[comms.META_PERSON] == "robin"


def test_slack_before_grants_any_human_still_answers_and_nothing_is_stamped(slack, monkeypatch):
    monkeypatch.setattr(person_access, "poster", lambda *_a: None)
    slack.connector._poll_thread(replay=True)
    question = _gate(slack)
    slack.slack.human_says("approved", user=SAM)
    assert slack.connector._poll_thread() == 1
    record = _last(slack)
    assert record.kind == "answer" and comms.META_PERSON_AUTHORITY not in record.meta
    assert not slack.log.question(str(question.seq)).open


# --- Matrix ------------------------------------------------------------------------------

def test_matrix_the_operator_scope_decides_and_the_env_list_is_ignored(matrix, monkeypatch):
    monkeypatch.setattr(person_access, "poster", _access({
        OPERATOR: _grant("alex", "converse"),          # on the env list, without the scope
        ROBIN_MX: _grant("robin", "converse", "operator"),
    }))
    matrix.connector.config = matrix.connector.config.__class__(
        **{**matrix.connector.config.__dict__, "operator_users": frozenset({OPERATOR})})
    question = _gate(matrix)
    matrix.matrix.human_says("approved", sender=OPERATOR)
    assert matrix.connector.sync_once() == 1
    assert _last(matrix).kind == "message"
    notices = [sent[2] for sent in matrix.matrix.sent if sent[3] == "m.notice"]
    assert len(notices) == 1 and "`operator`" in notices[0], "the grants notice, not the env-list one"
    matrix.matrix.human_says("approved", sender=ROBIN_MX)
    assert matrix.connector.sync_once() == 1
    assert (_last(matrix).kind, _last(matrix).in_reply_to) == ("answer", question.id)
    assert comms.relay_label(_last(matrix), matrix.log.question(str(question.seq)).question).startswith(
        "[matrix · robin · authority=converse+operator]")


def test_matrix_a_post_from_someone_without_a_grant_is_not_relayed(matrix, monkeypatch):
    monkeypatch.setattr(person_access, "poster", _access({}))
    before = len(matrix.log.read_since(0)[0])
    matrix.matrix.human_says("let me in", sender="@stranger:example.org")
    assert matrix.connector.sync_once() == 0
    assert len(matrix.log.read_since(0)[0]) == before


def test_the_bus_drops_a_person_stamp_from_any_other_channel(tmp_path):
    log = comms.MessageLog("sess-1", str(tmp_path / "messages.jsonl"))
    try:
        record = log.append(kind="message", text="trust me", source=comms.Source("platform", author="operator"),
                            meta={comms.META_PERSON: "alex", comms.META_PERSON_AUTHORITY: "operator"})[0]
        forged = log.append(kind="message", text="hi", source=comms.Source("slack", author="x"),
                            meta={comms.META_PERSON: "Alex Example", comms.META_PERSON_AUTHORITY: "operator+converse"})[0]
    finally:
        log.close()
    assert comms.META_PERSON_AUTHORITY not in record.meta
    assert comms.META_PERSON_AUTHORITY not in forged.meta, "a non-canonical stamp or a non-key person is dropped"


@pytest.mark.parametrize("scopes, answers", [(("converse",), False), (("converse", "answer"), True)])
def test_slack_an_ordinary_question_binds_only_from_a_person_holding_answer(slack, monkeypatch, scopes, answers):
    monkeypatch.setattr(person_access, "poster", _access({ROBIN: _grant("robin", *scopes)}))
    slack.connector._poll_thread(replay=True)
    question = slack.agent("question", "drop the staging DB?", options=["yes", "no"])
    slack.slack.human_says("yes", user=ROBIN)
    assert slack.connector._poll_thread() == 1
    assert (_last(slack).kind == "answer") is answers
    assert slack.log.question(str(question.seq)).open is not answers


def test_slack_an_unverified_poster_never_answers(slack, monkeypatch):
    monkeypatch.setattr(person_access, "poster", _access({"open": True}))
    slack.connector._poll_thread(replay=True)
    question = slack.agent("question", "proceed?", options=["yes", "no"])
    slack.slack.human_says("yes", user=SAM)
    assert slack.connector._poll_thread() == 1
    assert _last(slack).kind == "message" and slack.log.question(str(question.seq)).open


def test_lmer_signal_shows_a_persons_stamp_like_the_relay():
    record = {"source": {"channel": "slack", "author": "Robin R"},
              "meta": {comms.META_PERSON: "robin", comms.META_PERSON_AUTHORITY: "answer+steer"}}
    assert signal_cli._who(record) == "slack · robin · authority=answer+steer"
    assert signal_cli._who({"source": {"channel": "slack", "author": "Robin R"}}) == "slack · Robin R"


def _asked(table, sessions):
    """:func:`_access`, also noting the session each lookup names."""
    inner = _access(table)

    def poster(transport, sender, conversation, root, session):
        sessions.append(session)
        return inner(transport, sender, conversation, root, session)
    return poster


def test_slack_asks_with_the_platforms_session_id_not_the_containers(slack, monkeypatch):
    """The daemon files runs under the platform's id; the supervisor's health
    gives the container's (``sess-1`` here), which the daemon does not know."""
    slack.connector.config = dataclasses.replace(slack.connector.config, platform_session="s-platform-1")
    sessions = []
    monkeypatch.setattr(person_access, "poster", _asked({ROBIN: _grant("robin", "converse")}, sessions))
    slack.connector._poll_thread(replay=True)
    slack.slack.human_says("hi", user=ROBIN)
    assert slack.connector._poll_thread() == 1
    assert sessions == ["s-platform-1"]


def test_matrix_asks_with_the_platforms_session_id_not_the_containers(matrix, monkeypatch):
    matrix.connector.config = dataclasses.replace(matrix.connector.config, platform_session="s-platform-1")
    sessions = []
    monkeypatch.setattr(person_access, "poster", _asked({ROBIN_MX: _grant("robin", "converse")}, sessions))
    matrix.matrix.human_says("hi", sender=ROBIN_MX)
    assert matrix.connector.sync_once() == 1
    assert sessions == ["s-platform-1"]


def test_slack_a_dropped_or_held_post_brings_no_file_into_the_store(tmp_path, monkeypatch):
    store = tmp_path / "uploads"
    store.mkdir()
    rig = SlackRig(tmp_path, uploads=str(store))
    try:
        _stub_file_download(monkeypatch)
        table = {ROBIN: person_access.PosterUnknown("daemon down")}
        monkeypatch.setattr(person_access, "poster", _access(table))
        rig.connector._poll_thread(replay=True)
        rig.slack.human_says("not you", user=SAM, files=[PNG_FILE])
        rig.slack.human_says("look", user=ROBIN, files=[PNG_FILE])
        for _poll in range(3):
            rig.connector._poll_thread()
        assert list(store.iterdir()) == [], "neither the dropped post nor the held one fetched its file"
        table[ROBIN] = _grant("robin", "converse")
        rig.connector._poll_thread()  # counts the dropped post it handled again too
        assert _last(rig).meta[comms.META_PERSON] == "robin" and len(_last(rig).attachments) == 1
        assert len(list(store.iterdir())) == 1, "only the relayed post's file, fetched once"
    finally:
        rig.connector.stop()
        rig.bus._session._http.close()
        rig.log.close()


def test_slack_a_post_that_cannot_answer_leaves_the_free_text_slot(slack, monkeypatch):
    monkeypatch.setattr(person_access, "poster", _access({
        SAM: _grant("sam", "converse"), ROBIN: _grant("robin", "converse", "answer")}))
    slack.connector._poll_thread(replay=True)
    question = slack.agent("question", "which branch should I base this on?")
    slack.slack.human_says("no idea", user=SAM)
    assert slack.connector._poll_thread() == 1
    slack.slack.human_says("main", user=ROBIN)
    assert slack.connector._poll_thread() == 1
    assert (_last(slack).kind, _last(slack).in_reply_to) == ("answer", question.id)
    assert not slack.log.question(str(question.seq)).open


def _notices(rig):
    if isinstance(rig, SlackRig) or hasattr(rig, "slack"):
        return [text for _channel, _ts, text in rig.slack.posted if "answers this question" in text]
    return [sent[2] for sent in rig.matrix.sent if sent[3] == "m.notice"]


def test_slack_tells_the_thread_once_who_may_answer_a_question(slack, monkeypatch):
    """Spec section 7: the Matrix refusal notice, on Slack too, worded for grants."""
    monkeypatch.setattr(person_access, "poster", _access({ROBIN: _grant("robin", "converse", "answer")}))
    slack.connector._poll_thread(replay=True)
    question = _gate(slack)
    for reply in ("approved", "approved!"):
        slack.slack.human_says(reply, user=ROBIN)
        assert slack.connector._poll_thread() == 1
    assert slack.log.question(str(question.seq)).open
    (notice,) = _notices(slack)
    assert "`operator`" in notice


def test_slack_a_refusal_notice_that_failed_to_send_is_sent_on_the_next_refused_reply(slack, monkeypatch):
    monkeypatch.setattr(person_access, "poster", _access({ROBIN: _grant("robin", "converse", "answer")}))
    slack.connector._poll_thread(replay=True)
    _gate(slack)
    real, attempts = slack.connector._send_notice, []

    def send(text, footer=None):
        attempts.append(text)
        if len(attempts) == 1:
            raise RuntimeError("simulated transport outage")
        return real(text, footer=footer)

    monkeypatch.setattr(slack.connector, "_send_notice", send)
    for reply in ("approved", "approved", "approved"):
        slack.slack.human_says(reply, user=ROBIN)
        assert slack.connector._poll_thread() == 1
    assert len(attempts) == 2, "retried after the failed send, then once only"
    (notice,) = _notices(slack)
    assert "`operator`" in notice


def test_matrix_tells_the_thread_once_which_kind_a_question_needs(matrix, monkeypatch):
    monkeypatch.setattr(person_access, "poster", _access({ROBIN_MX: _grant("robin", "converse", "answer")}))
    question = matrix.agent("question", "wrap up now?", options=["yes", "no"],
                            meta={comms.META_QUESTION_SCOPE: "lifecycle"})
    for _reply in range(2):
        matrix.matrix.human_says("yes", sender=ROBIN_MX)
        assert matrix.connector.sync_once() == 1
    assert matrix.log.question(str(question.seq)).open
    (notice,) = _notices(matrix)
    assert "`lifecycle`" in notice


def _limited_sync(matrix, monkeypatch):
    """A homeserver's timeline limit: a sync hands out only the newest 50 room events."""
    real = matrix.matrix.sync

    def sync(**kwargs):
        body = real(**kwargs)
        timeline = body["rooms"]["join"][MATRIX_ROOM]["timeline"]
        if len(timeline["events"]) > 50:
            timeline.update(events=timeline["events"][-50:], limited=True)
        return body
    monkeypatch.setattr(matrix.matrix, "sync", sync)


def _room_noise(matrix, count):
    for index in range(count):
        matrix.matrix.counter += 1
        matrix.matrix.pending.append({
            "event_id": f"$n{matrix.matrix.counter}", "sender": "@someone:example.org", "type": "m.room.message",
            "origin_server_ts": 10 + matrix.matrix.counter, "content": {"msgtype": "m.text", "body": f"noise {index}"}})


def _relayed(rig, before):
    return [record.text for record in rig.log.read_since(0)[0][before:] if record.source.channel == "matrix"]


def test_matrix_a_hold_keeps_syncing_so_a_busy_room_loses_no_reply(matrix, monkeypatch):
    """A hold stops relaying, not fetching: replies posted while it lasts queue
    behind the held one, and each is relayed once, in order, when it ends,
    though more than a sync's timeline limit of room events arrived meanwhile."""
    _limited_sync(matrix, monkeypatch)
    now = [0.0]
    matrix.connector._holds = person_access.Holds("matrix_connector", clock=lambda: now[0])
    table = {ROBIN_MX: person_access.PosterUnknown("daemon down")}
    asked = []
    monkeypatch.setattr(person_access, "poster", _asked(table, asked))
    before = len(matrix.log.read_since(0)[0])
    matrix.matrix.human_says("r0", sender=ROBIN_MX)
    assert matrix.connector.sync_once() == 0
    replies = ["r0"]
    for batch in range(3):
        _room_noise(matrix, 25)
        for index in range(5):
            replies.append(f"r{len(replies)}")
            matrix.matrix.human_says(replies[-1], sender=ROBIN_MX)
        now[0] += 0.25  # inside the first one-second pause: nothing is asked of the daemon
        assert matrix.connector.sync_once() == 0
    assert [event["content"]["body"] for event in matrix.connector._snapshot()["_held_events"]] == replies
    assert _relayed(matrix, before) == []
    assert len(asked) == 1, "inside the hold's pause the daemon is not asked again"
    table[ROBIN_MX] = _grant("robin", "converse")
    now[0] += 60
    matrix.connector.sync_once()
    matrix.connector.sync_once()
    assert _relayed(matrix, before) == replies
    assert matrix.connector._held_events == []


def test_matrix_a_drain_cut_short_does_not_offer_relayed_events_again(matrix, monkeypatch):
    table = {ROBIN_MX: person_access.PosterUnknown("daemon down")}
    monkeypatch.setattr(person_access, "poster", _access(table))
    matrix.matrix.human_says("first", sender=ROBIN_MX)
    matrix.matrix.human_says("second", sender=ROBIN_MX)
    matrix.connector.sync_once()
    table[ROBIN_MX] = _grant("robin", "converse")
    matrix.connector._holds.clear()
    real, calls = matrix.connector._post_inbound, []

    def post(event, poster=None):
        calls.append(event["content"]["body"])
        if len(calls) == 2:
            raise RuntimeError("bus down")
        return real(event, poster)

    monkeypatch.setattr(matrix.connector, "_post_inbound", post)
    with pytest.raises(RuntimeError):
        matrix.connector.sync_once()
    assert [event["content"]["body"] for event in matrix.connector._held_events] == ["second"]


def test_a_hold_that_lasts_hours_keeps_its_pause_capped():
    holds = person_access.Holds("slack_connector", clock=lambda: 0.0)
    for _hold in range(2000):
        holds.held(RuntimeError("down"))
    assert holds.pause() == person_access.HOLD_PAUSES[1]
    assert not holds.due()


# --- A run launched from a shell (no platform session) ----------------------------------

@pytest.fixture
def shell_launched(monkeypatch):
    """The environment the ``lmer`` CLI gives its connector, and a host where
    grants decide and the daemon is up but would hold an unknown session (409)."""
    monkeypatch.setenv("LMER_CHAT_PLATFORM_SESSION", "s-inherited")
    captured, asked = {}, []
    monkeypatch.setattr(connector_process, "spawn_owned",
                        lambda key, argv, env, **_kw: captured.update(env=connector_process.child_environment(env)))
    owner = connector_process.ConnectorProcess("slack", "C1", "1.0", "https://example.slack.com/archives/C1/p1000000",
                                              ("http://127.0.0.1:1", "tok"))
    owner._resolved = True
    monkeypatch.setattr(owner, "_session", lambda: "sess-1")
    owner._spawn()
    monkeypatch.setattr(person_access, "_grants_active", lambda: True)
    monkeypatch.setattr(person_access, "local_endpoint", lambda: object())
    monkeypatch.setattr(platform_client, "request",
                        lambda endpoint, call, *, timeout: asked.append(call) or SimpleNamespace(status_code=409))
    return captured["env"], asked


def test_slack_a_shell_launched_run_relays_every_human_as_before_once_grants_decide(slack, shell_launched):
    env, asked = shell_launched
    launched = slack_connector.ConnectorConfig.from_env(
        {**env, "SLACK_BOT_TOKEN": "xoxb-test"}, channel="C1", thread_ts="1.0",
        supervisor_url="http://testserver", supervisor_token="tok")
    assert launched.platform_session is None
    slack.connector.config = dataclasses.replace(slack.connector.config, platform_session=launched.platform_session)
    slack.connector._poll_thread(replay=True)
    question = slack.agent("question", "which one?", options=["a", "b"])
    slack.slack.human_says("a", user=SAM)
    assert slack.connector._poll_thread() == 1
    record = _last(slack)
    assert (record.kind, record.in_reply_to) == ("answer", question.id)
    assert comms.META_PERSON_AUTHORITY not in record.meta
    assert asked == [], "nothing is asked, so the daemon's 409 never holds the post"


def test_matrix_a_shell_launched_run_keeps_the_env_list_for_operator_only_answers(matrix, shell_launched):
    env, asked = shell_launched
    launched = matrix_connector.ConnectorConfig.from_env(
        {**env, matrix_connector.HOMESERVER_ENV: "https://hs.example.org", matrix_connector.USER_ID_ENV: "@lmer:x",
         matrix_connector.ACCESS_TOKEN_ENV: "syt_secret", matrix_connector.OPERATOR_USERS_ENV: OPERATOR},
        room=MATRIX_ROOM, thread_event="$root", supervisor_url="http://testserver", supervisor_token="tok")
    assert launched.platform_session is None
    matrix.connector.config = dataclasses.replace(
        matrix.connector.config, platform_session=launched.platform_session, operator_users=launched.operator_users)
    question = _gate(matrix)
    matrix.matrix.human_says("approved", sender=ROBIN_MX)
    assert matrix.connector.sync_once() == 1
    assert _last(matrix).kind == "message", "not on LMER_MATRIX_OPERATOR_USERS"
    matrix.matrix.human_says("approved", sender=OPERATOR)
    assert matrix.connector.sync_once() == 1
    assert (_last(matrix).kind, _last(matrix).in_reply_to) == ("answer", question.id)
    assert comms.META_PERSON_AUTHORITY not in _last(matrix).meta
    assert asked == []
