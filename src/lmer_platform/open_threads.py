"""Connected threads opened to people without a grant (#754 slice 3).

Once grants are active, a connected thread relays only posts from people whose
grant reaches the run's project. A connection made *open* (``threads connect
--open``, for customer-facing chat, #622) also relays everyone else's posts,
stamped ``authority=none`` and marked unverified. This module remembers which
connections are open: one JSON file in the platform state directory, keyed by
session and thread.
"""
from __future__ import annotations

import json
import threading

from lmer_cli.threads import ThreadRef

from . import store

__all__ = ["mark", "clear", "forget_session", "is_open", "thread_key"]

_LOCK = threading.Lock()


def _path():
    return store.platform_dir() / "open-threads.json"


def _read() -> dict:
    try:
        data = store.read_json(_path())
    except store.StoreError:
        return {}
    return data if isinstance(data, dict) else {}


def thread_key(transport: str, conversation: str, root: str) -> str:
    """The key :func:`project_threads.key` gives the thread with these parts."""
    return json.dumps([transport, conversation, root], separators=(",", ":"))


def _key_of(record: dict) -> str:
    """The key of a connection record's *resolved* thread (an alias's room id,
    a reply link's root): what the connector asks about, not the link as pasted."""
    ref = ThreadRef(channel=record["channel"], key=dict(record["key"]), permalink=record["permalink"],
                    label=record.get("label") or record["permalink"])
    return thread_key(ref.channel, *ref.registry_key())


def mark(session_id: str, record: dict) -> None:
    key = _key_of(record)
    with _LOCK:
        data = _read()
        keys = set(data.get(session_id) or [])
        keys.add(key)
        data[session_id] = sorted(keys)
        store.write_json(_path(), data)


def clear(session_id: str, record: dict) -> None:
    key = _key_of(record)
    with _LOCK:
        data = _read()
        keys = [item for item in data.get(session_id) or [] if item != key]
        if keys:
            data[session_id] = keys
        else:
            data.pop(session_id, None)
        store.write_json(_path(), data)


def forget_session(session_id: str) -> None:
    """Drop every open connection of a session whose connections are forgotten."""
    with _LOCK:
        data = _read()
        if data.pop(session_id, None) is not None:
            store.write_json(_path(), data)


def is_open(session_id: str, key: str) -> bool:
    return key in (_read().get(session_id) or [])
