"""Standing orders handed back to a running Ratchet (issue 818).

Two paths, both quiet:

- After a compaction, a harness hook (``hooks/standing_orders.py``) or the pi
  extension (``libexec/pi-standing-orders.js``) asks :func:`resend` for one block:
  the permanent document and the temporary orders as they are now, every line of
  operator text quoted. Over :data:`RESEND_LIMIT` bytes, or when the hook
  cannot reach the platform, Ratchet gets :data:`POINTER` instead.
- A change to the permanent document by anyone but the assistant spools the
  ``standing_orders_changed`` digest temporary orders already use.

See docs/PLATFORM-QUICKSTART.md, "Standing orders after a compaction".
"""
from __future__ import annotations

import logging
from typing import Optional

from lmer_cli import comms as bus_comms

from . import store, temporary_orders

logger = logging.getLogger(__name__)

#: In UTF-8 bytes: codex keeps hook text up to ~10,000 bytes (2,500 tokens at 4 bytes each) and
#: Claude Code up to 10,000 characters, so this stays under both.
RESEND_LIMIT = 8000
#: Also hard-coded in the hook and the pi extension, which print it when the platform is unreachable.
POINTER = ("[lmer platform] Your context was compacted. Re-read your standing orders now: "
           "lmer-ctl orders get")
HEADING = "## Standing orders, re-sent after a compaction"
PERMANENT_HEADING = "### Permanent standing orders"
EVENT = "permanent_orders_changed"


def _block(document: Optional[str], workspace_id: Optional[str], assistant_name: str) -> str:
    # No render time in it: pi re-adds the block to every request, and text that changed
    # with the clock would void the provider's cache of the conversation behind it.
    parts = [f"{HEADING} (platform)\nThey replace whatever your summary kept of them."]
    if document and temporary_orders.has_text(document):
        parts.append(f"{PERMANENT_HEADING}\n{temporary_orders.quoted_text(document)}")
    else:
        parts.append(f"{PERMANENT_HEADING}\n(none: the operator has not stated any)")
    try:
        temporary = temporary_orders.render(workspace_id, assistant_name)
    except store.StoreError as exc:
        logger.warning("platform_standing_orders_resend_temporary_unreadable error=%s", exc)
        temporary = ("(Temporary standing orders could not be read; re-read them with "
                     "lmer-ctl orders get.)")
    if temporary:
        parts.append(temporary)
    return "\n\n".join(parts)


def resend(document: Optional[str], workspace_id: Optional[str],
           assistant_name: str = bus_comms.DEFAULT_ASSISTANT_NAME) -> dict:
    """The block a compacted Ratchet gets back, the same text for as long as no order changes.

    Over :data:`RESEND_LIMIT` it is the pointer line instead; ``bytes`` is the full block's
    size in the unit of that limit either way.
    """
    text = _block(document, workspace_id, assistant_name)
    size = len(text.encode("utf-8"))
    if size > RESEND_LIMIT:
        return {"text": POINTER, "form": "pointer", "bytes": size}
    return {"text": text, "form": "full", "bytes": size}


def _digest(author: str) -> str:
    actor = "The operator" if author == "operator" else "A platform connector"
    return f"{actor} changed the permanent standing orders; re-read GET /api/assistant/instructions."


def _spool(author: str, workspace_id: Optional[str]) -> list:
    targets = [target for target in temporary_orders._running_targets()
               if (target["workspace_id"] or None) == (workspace_id or None)]
    return temporary_orders.spool(targets, _digest(author), {"document": "permanent"})


def announce_permanent(author: str, workspace_id: Optional[str],
                       before: Optional[str], after: Optional[str]) -> dict:
    """Record a stored change and tell the project's running Ratchet unless it wrote it.

    Identical text is no change: nothing is recorded and nobody is told. Telling is
    best effort; the event is written for every change.
    """
    if before == after:
        return {"changed": False, "digests": []}
    told: dict = {"changed": True, "digests": []}
    if author != "assistant":
        try:
            told["digests"] = _spool(author, workspace_id)
        except Exception as exc:  # noqa: BLE001 - the document is stored; telling Ratchet is best effort
            logger.warning("platform_permanent_orders_digest_failed workspace=%s error=%s", workspace_id, exc)
            told["announce_error"] = str(exc) or type(exc).__name__
    store.append_event(EVENT, note=author, data={
        "workspace_id": workspace_id, "author": author,
        # The length, not the text, as for temporary orders.
        "chars": len(after or ""), "digests": told["digests"],
        "announce_error": told.get("announce_error"),
    })
    return told
