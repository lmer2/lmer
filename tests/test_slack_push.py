"""Socket Mode push as a hint: the daemon's records and the connector's reading of them (#687)."""
import json
import os
import subprocess
import sys

import pytest

from slack_chat import push, registry

TOKEN = "xoxb-push-token"
CHANNEL = "C0PUSH"
THREAD = "1700000000.000100"


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setattr(registry, "REGISTRY_DIR", str(tmp_path))
    clock = Clock()
    directory = push.thread_directory(CHANNEL, THREAD)
    directory.mkdir(parents=True)
    own_connector(directory, os.getpid())
    return clock, push.Publisher(TOKEN, clock=clock), push.Watch(TOKEN, CHANNEL, directory, clock=clock), directory


def own_connector(directory, pid):
    (directory / "owner.json").write_text(json.dumps({"thread": ["slack", CHANNEL, THREAD], "pid": pid}))


def foreign_pid():
    """A PID with no process in this namespace, as a host connector's looks from the platform container."""
    return int(subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"],
                              capture_output=True, text=True, check=True).stdout.strip())


def test_push_is_not_live_until_a_thread_reply_arrives_in_the_channel(rig):
    """With the Slack app unchanged no event ever comes, so polling stays as it is."""
    clock, publisher, watch, _ = rig
    assert not watch.live()
    publisher.connected()
    assert not watch.live(), "a connection alone proves nothing about the app's subscriptions"
    clock.now += 1
    publisher.thread_event("C0OTHER", "1.0", "2.0")
    assert not watch.live(), "public and private channels are subscribed separately"
    publisher.thread_event(CHANNEL, "1.5", "1700000100.000100")
    assert watch.live()


def test_a_stale_or_absent_health_record_means_polling(rig):
    clock, publisher, watch, _ = rig
    publisher.connected()
    clock.now += 1
    publisher.thread_event(CHANNEL, THREAD, "1700000100.000100")
    assert watch.live()
    clock.now += push.HEALTH_STALE_SECONDS + 1
    assert not watch.live()
    publisher.heartbeat()
    assert watch.live()
    publisher.disconnected()
    assert not watch.live()


def test_a_heartbeat_too_far_in_the_future_is_stale(rig):
    """A clock stepped back must not keep push live; skew within the bound is tolerated."""
    clock, publisher, watch, _ = rig
    publisher.connected()
    clock.now += 1
    publisher.thread_event(CHANNEL, THREAD, "1700000100.000100")
    clock.now -= push.HEALTH_STALE_SECONDS
    assert watch.live(), "a heartbeat a little ahead is clock skew"
    clock.now -= 2
    assert not watch.live()


def test_a_daemon_in_another_pid_namespace_is_live_while_its_heartbeat_is_fresh(rig):
    """The health record names no PID: the heartbeat's age is the only test."""
    clock, publisher, watch, _ = rig
    publisher.connected()
    clock.now += 1
    publisher.thread_event(CHANNEL, THREAD, "1700000100.000100")
    health = publisher.root / push.HEALTH_FILE
    assert "pid" not in json.loads(health.read_text())
    health.write_text(json.dumps({**json.loads(health.read_text()), "pid": foreign_pid()}))
    assert watch.live()


def test_a_reconnect_needs_a_fresh_event_before_push_counts_again(rig):
    clock, publisher, watch, _ = rig
    publisher.connected()
    clock.now += 1
    publisher.thread_event(CHANNEL, THREAD, "1700000100.000100")
    assert watch.live()
    clock.now += 1
    publisher.connected()
    assert not watch.live()
    clock.now += 1
    publisher.thread_event(CHANNEL, THREAD, "1700000200.000100")
    assert watch.live(), "the channel record is rewritten at once after a reconnect"


def test_a_hint_is_due_only_past_the_cursor_and_not_for_the_connectors_own_post(rig):
    clock, publisher, watch, _ = rig
    publisher.connected()
    clock.now += 1
    watch.before_poll()
    publisher.thread_event(CHANNEL, THREAD, "1700000100.000100")
    assert watch.due("1700000000.000900", own=())
    assert not watch.due("1700000100.000100", own=()), "already read"
    assert not watch.due("1700000000.000900", own={"1700000100.000100"}), "its own post"
    publisher.thread_event(CHANNEL, THREAD, "1700000050.000100")
    assert watch.due("1700000000.000900", own={"1700000100.000100"}), (
        "a reply before its own post is still due, though the post is the newest hint")


def test_a_hint_is_not_due_while_push_is_not_live(rig):
    clock, publisher, watch, directory = rig
    (directory / push.ACTIVITY_FILE).write_text(json.dumps({"recent": ["1700000100.000100"]}))
    assert not watch.due(None, own=()), "with no live push the poll interval decides"


def test_hints_are_bounded_and_only_written_for_a_connected_thread(rig):
    clock, publisher, _, directory = rig
    for index in range(push.RECENT_HINTS + 8):
        assert publisher.thread_event(CHANNEL, THREAD, f"17000001{index:02d}.000100")
    recent = json.loads((directory / push.ACTIVITY_FILE).read_text())["recent"]
    assert len(recent) == push.RECENT_HINTS and recent[-1] == f"17000001{push.RECENT_HINTS + 7:02d}.000100"
    assert not publisher.thread_event(CHANNEL, "1700000999.000100", "1700001000.000100")
    assert not push.thread_directory(CHANNEL, "1700000999.000100").exists()
    left = push.thread_directory(CHANNEL, "1700000888.000100")
    left.mkdir(parents=True)
    assert not publisher.thread_event(CHANNEL, "1700000888.000100", "1700000889.000100")
    assert not (left / push.ACTIVITY_FILE).exists(), "a directory whose connector released it gets no hints"


def test_a_connector_in_another_pid_namespace_gets_hints_and_nudges(rig):
    """The platform container's daemon and a host's connector share the directory, not the PIDs."""
    clock, publisher, watch, _ = rig
    host = push.thread_directory(CHANNEL, "1700000444.000100")
    host.mkdir(parents=True)
    own_connector(host, foreign_pid())
    assert publisher.connected() == 2
    assert publisher.thread_event(CHANNEL, "1700000444.000100", "1700000445.000100")
    activity = json.loads((host / push.ACTIVITY_FILE).read_text())
    assert activity["recent"] == ["1700000445.000100"] and activity["nudge"] == publisher.connected_since


def test_a_connect_nudges_each_held_slack_connector_once(rig, tmp_path):
    clock, publisher, watch, directory = rig
    gone = push.thread_directory(CHANNEL, "1700000555.000100")
    gone.mkdir(parents=True)
    assert publisher.connected() == 1
    assert not (gone / push.ACTIVITY_FILE).exists()
    assert watch.due(None, own=()), "a nudge is due whatever the push state"
    watch.before_poll()
    assert not watch.due(None, own=()), "handled by the poll that followed it"
    clock.now += 5
    publisher.connected()
    assert watch.due(None, own=()), "every reconnect nudges again"


def test_an_unannounced_reply_is_a_miss_that_drops_the_channel_until_the_next_event(rig):
    clock, publisher, watch, _ = rig
    publisher.connected()
    since = clock.now
    clock.now += 1
    publisher.thread_event(CHANNEL, THREAD, "1700000100.000100")
    clock.now += 60
    publisher.heartbeat()
    watch.before_poll()
    pushed = {"ts": "1700000100.000100"}
    assert not watch.missed([pushed]), "an announced reply is not a miss"
    fresh = {"ts": f"{clock.now - 2:.6f}"}
    assert not watch.missed([fresh]), "a reply younger than the grace may still be on its way"
    before = {"ts": f"{since - 30:.6f}"}
    assert not watch.missed([before]), "a reply from before the connection is the nudge's to read"
    lost = {"ts": f"{clock.now - 30:.6f}"}
    assert watch.missed([lost])
    other = push.Watch(TOKEN, CHANNEL, push.thread_directory(CHANNEL, "1.0"), clock=clock)
    assert not watch.live() and not other.live(), "the whole channel falls back"
    clock.now += 1
    publisher.thread_event(CHANNEL, THREAD, "1700000300.000100")
    assert watch.live(), "the next pushed reply re-arms the channel"


def test_a_miss_inside_the_write_throttle_is_re_armed_by_the_next_pushed_reply(rig):
    """G7: the throttle on the channel record must not hold a missed channel on polling."""
    clock, publisher, watch, _ = rig
    publisher.connected()
    clock.now += 20
    publisher.heartbeat()
    publisher.thread_event(CHANNEL, THREAD, "1700000100.000100")
    watch.before_poll()
    clock.now += 1
    assert watch.missed([{"ts": f"{clock.now - 15:.6f}"}])
    assert not watch.live()
    clock.now += 1
    publisher.thread_event(CHANNEL, THREAD, "1700000200.000100")
    assert watch.live()
    assert watch.due("1700000100.000100", own=())


def test_replies_from_before_a_restarted_connector_began_are_no_miss(rig):
    """While no connector held the thread no hint was due; the restart's first poll returns those replies."""
    clock, publisher, _, directory = rig
    publisher.connected()
    clock.now += 1
    publisher.thread_event(CHANNEL, THREAD, "1700000100.000100")
    (directory / "owner.json").unlink()
    clock.now += 10
    while_down = f"{clock.now:.6f}"
    assert not publisher.thread_event(CHANNEL, THREAD, while_down), "nobody holds the thread"
    clock.now += 20
    own_connector(directory, os.getpid())
    restarted = push.Watch(TOKEN, CHANNEL, directory, clock=clock)
    publisher.heartbeat()
    restarted.before_poll()
    assert not restarted.missed([{"ts": while_down}])
    clock.now += 30
    publisher.heartbeat()
    restarted.before_poll()
    assert restarted.missed([{"ts": f"{clock.now - 15:.6f}"}]), "one said since it began still counts"


@pytest.mark.parametrize("record", [
    {"recent": None}, {"recent": 5}, {"recent": "1700000100.000100"}, {"recent": [1, None, {"a": 1}]},
    {"nudge": [1]}, {"nudge": "soon"}, {"nudge": 1e400}, [], "garbage",
    pytest.param("[" * 100_000 + "]" * 100_000, id="nested-too-deep"),
])
def test_an_activity_record_of_any_shape_never_raises_and_is_repaired(rig, record):
    clock, publisher, watch, directory = rig
    publisher.connected()
    path = directory / push.ACTIVITY_FILE
    path.write_text(record if isinstance(record, str) else json.dumps(record))
    watch.due(None, own=())
    watch.before_poll()
    watch.missed([{"ts": "1700000100.000100"}])
    assert publisher.thread_event(CHANNEL, THREAD, "1700000100.000100")
    assert json.loads(path.read_text())["recent"] == ["1700000100.000100"]


def test_a_hint_a_poll_has_started_after_is_handled_even_if_never_returned(rig):
    """A deleted reply stays hinted past the cursor; reading again would loop."""
    clock, publisher, watch, _ = rig
    publisher.connected()
    clock.now += 1
    publisher.thread_event(CHANNEL, THREAD, "1700000100.000100")
    assert watch.due("1700000000.000900", own=())
    watch.before_poll()
    assert not watch.due("1700000000.000900", own=()), "no read returned it, and none will"
    publisher.thread_event(CHANNEL, THREAD, "1700000200.000100")
    assert watch.due("1700000000.000900", own=()), "a newer hint is still a reason"


def test_one_unwritable_connector_does_not_stop_the_other_nudges(rig):
    clock, publisher, watch, directory = rig
    broken = push.thread_directory(CHANNEL, "1700000777.000100")
    broken.mkdir(parents=True)
    own_connector(broken, os.getpid())
    (broken / push.ACTIVITY_FILE).mkdir()
    assert publisher.connected() == 1
    assert watch.due(None, own=())
    assert (publisher.root / push.HEALTH_FILE).exists()


def test_no_miss_is_judged_while_push_was_not_live(rig):
    clock, publisher, watch, _ = rig
    watch.before_poll()
    assert not watch.missed([{"ts": f"{clock.now - 30:.6f}"}])


@pytest.mark.parametrize("health", ["{", "[" * 100_000 + "]" * 100_000], ids=["truncated", "nested-too-deep"])
def test_a_corrupt_record_reads_as_absent(rig, health):
    clock, publisher, watch, directory = rig
    publisher.connected()
    (publisher.root / push.HEALTH_FILE).write_text(health)
    (directory / push.ACTIVITY_FILE).write_text("[]")
    assert not watch.live() and not watch.due(None, own=())


def test_no_record_carries_message_content_or_the_token(rig):
    clock, publisher, watch, directory = rig
    publisher.connected()
    publisher.thread_event(CHANNEL, THREAD, "1700000100.000100")
    for path in list(publisher.root.rglob("*")) + list(directory.rglob("*")):
        if path.is_file():
            assert TOKEN not in path.read_text()
    assert set(json.loads((directory / push.ACTIVITY_FILE).read_text())) <= {"recent", "nudge"}
