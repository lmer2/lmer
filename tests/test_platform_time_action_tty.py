"""Typing in the browser terminal counts as activity (issue #753, D29).

The session_io module's real socket route and fake control plane; the activity
consumer is a recorder, since what the consumer then decides is covered in
``test_platform_time_actions``. Resize frames and escape-only input (a focus
report) count nothing; typing counts once.
"""
import time

from lmer_platform import timetrack_activity
from tests.test_platform_session_io import (  # noqa: F401
    _clean_lmer_env, _quick_poll, client, config, control_plane, next_frame, open_tty, plant_session,
    platform_root,
)

class _Recorder:
    def __init__(self):
        self.calls = []

    def note_action(self, kind, **values):
        self.calls.append((kind, values))
        return True


def test_typing_in_the_browser_terminal_counts_and_escape_only_frames_do_not(
        monkeypatch, client, platform_root, control_plane):
    plant_session("s-1", port=control_plane.port, log=b"")
    recorder = _Recorder()
    monkeypatch.setattr(timetrack_activity, "get_activity", lambda: recorder)
    with open_tty(client, "s-1") as socket:
        next_frame(socket)
        socket.send_json({"type": "resize", "rows": 40, "cols": 120})
        socket.send_json({"type": "input", "data": "\x1b[I"})
        socket.send_json({"type": "input", "data": "1"})
        deadline = time.monotonic() + 5
        while len(control_plane.posts) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        deadline = time.monotonic() + 5
        while not recorder.calls and time.monotonic() < deadline:
            time.sleep(0.01)
    assert [post["body"]["data"] for post in control_plane.posts if post["path"] == "/input"] == ["\x1b[I", "1"]
    assert recorder.calls == [(timetrack_activity.ACTION_TERMINAL, {
        "may_start": True, "workspace_id": None, "session": "s-1", "run": None})]
