"""Where a session's offered documents live in its upload store (issue #702).

``lmer-signal offer`` writes this layout from inside the container and
:mod:`lmer_platform.documents` reads it on the host. Both import it from here, so
the two sides cannot spell the folder, the withdrawal markers or the name rule
differently. See docs/RUN-DOCUMENTS.md.
"""
from __future__ import annotations

import re

#: ``<upload store>/documents/<name>``: one regular file per offered document.
DOCUMENTS_DIRNAME = "documents"

#: ``documents/.withdrawn/<name>``: an empty marker. It hides that name for the
#: whole run, including copies an earlier session of the run still holds.
WITHDRAWN_DIRNAME = ".withdrawn"

#: Prefix of the temporary file an offer is copied into before the rename. A
#: dot-name, so the listing never shows a half-written copy.
TEMP_PREFIX = ".offer-"

MAX_NAME_CHARS = 96
MAX_DOCUMENT_BYTES = 8 * 1024 * 1024
MAX_DOCUMENTS = 64

#: A name that can be listed: no leading dot (which also rules out ``.``,
#: ``..`` and ``.lmer-private``), no separator, nothing a shell needs quoted.
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,%d}" % (MAX_NAME_CHARS - 1))

_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


def valid_name(name: object) -> bool:
    return isinstance(name, str) and NAME_RE.fullmatch(name) is not None


def clean_name(raw: str) -> str:
    """*raw* reduced to a listable name, or ``""`` when nothing usable is left."""
    *parts, last = _UNSAFE.sub("-", raw.strip()).split(".")
    text = ".".join([part.rstrip("-") for part in parts] + [last]).lstrip(".-_").rstrip("-")
    if len(text) > MAX_NAME_CHARS:
        stem, dot, ext = text.rpartition(".")
        if dot and 0 < len(ext) < 16:
            text = f"{stem[: MAX_NAME_CHARS - len(ext) - 1].rstrip('.-_')}.{ext}"
        else:
            text = text[:MAX_NAME_CHARS]
    return text if valid_name(text) else ""
