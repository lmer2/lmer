"""End what a spawn test started before its PLATFORM_DIR patch is undone.

A spawn watcher resolves every path at call time, so one that outlives its test
records the exit into whichever platform root is current: the next test's
(#771 item 2, the ``.locks`` failure in test_platform_session_identity).
Call this from the ``platform_root`` fixture's teardown, which runs before
``monkeypatch`` restores the directory; an autouse conftest fixture would run
too late.
"""
import threading

from lmer_platform import registry, spawn
from tests.timing_budgets import JOIN

WATCHER_PREFIX = "lmer-platform-watch-"


def end_spawned_sessions(before: set) -> None:
    """Kill this test's sessions and wait for every watcher it started.

    Only watchers are waited on: a drain thread writes only to the log path it
    was given and can legitimately outlive the session on a grandchild's PTY.
    """
    for entry in registry.list_sessions(live_only=False):
        spawn.end_stale_follower(entry)
    leaked = []
    for thread in set(threading.enumerate()) - before:
        if thread.name.startswith(WATCHER_PREFIX):
            thread.join(JOIN)
            if thread.is_alive():
                leaked.append(thread.name)
    assert not leaked, f"spawn watcher outlived its test: {leaked}"
