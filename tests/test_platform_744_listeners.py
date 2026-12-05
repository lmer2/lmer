"""The chat listeners ask ``projects.enabled()`` off their event loop (#744 item 5).

It can open a SQLite connection that waits up to 30 s for a lock; on the loop,
that wait stopped every other event the listener had in hand. It was the
failing call in the original report (``connector_iteration_failed ...
projects.enabled() ... database is locked``).
"""
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from lmer_cli import assistant_mentions
from lmer_platform import ingress_store, projects
from matrix_chat import listener as matrix_listener
from slack_chat import listener as slack_listener


@pytest.fixture
def enabled_calls(monkeypatch):
    threads = []

    def enabled():
        threads.append(threading.current_thread())
        return True

    monkeypatch.setattr(projects, "enabled", enabled)
    return threads


@pytest.mark.asyncio
async def test_the_slack_listener_asks_off_its_loop(monkeypatch, enabled_calls):
    monkeypatch.setattr(slack_listener, "MENTIONS", assistant_mentions.Settings(enabled=True))
    forward = AsyncMock()
    monkeypatch.setattr(slack_listener, "_forward_assistant", forward)
    await slack_listener.handle_mention({"user": "U1", "channel": "C1", "ts": "1.0"}, AsyncMock())
    assert enabled_calls and threading.current_thread() not in enabled_calls
    forward.assert_awaited_once()


@pytest.mark.asyncio
async def test_the_matrix_listener_asks_off_its_loop(monkeypatch, enabled_calls):
    monkeypatch.setattr(ingress_store, "cursor", lambda _key: {"since": None, "rooms": []})
    forwarded = []
    monkeypatch.setattr(assistant_mentions, "forward", lambda *args: forwarded.append(args))
    config = SimpleNamespace(mentions=SimpleNamespace(enabled=True), homeserver="https://matrix.example.org",
                             user_id="@bot:example.org", account=SimpleNamespace(user_id="@bot:example.org"),
                             rooms=[])
    listener = matrix_listener.Listener(config, MagicMock())
    event = {"event_id": "$e1", "sender": "@alex:example.org",
             "content": {"body": "hi", "m.mentions": {"user_ids": ["@bot:example.org"]}}}
    await listener.handle("!room:example.org", event)
    assert enabled_calls and threading.current_thread() not in enabled_calls
    assert len(forwarded) == 1
