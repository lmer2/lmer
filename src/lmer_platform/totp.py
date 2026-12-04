"""One-time codes for the ``host`` scope (#754 slice 4, spec section 9).

RFC 6238 on the standard library: SHA-1, six digits, a 30-second step and one
step of tolerance either side. A code is consumed with its step: each person's
last accepted step is stored, and any step at or before it is refused, so a
code works once.

A person's secret lives in ``<platform state>/people-totp/<key>.json``, owner
only, never in ``config.json``. Enrollment is two steps: :meth:`Enrollments.begin`
makes a secret held in memory, and :meth:`Enrollments.confirm` saves it only
once a code from it checks out.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import re
import struct
import threading
import time
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote, urlencode

from . import store
from .people import key_problem

__all__ = [
    "DIGITS", "OK", "STEP_SECONDS", "USED", "WRONG", "Enrollments", "TotpError", "check", "code_at", "enrolled",
    "generate_secret", "provisioning_uri", "remove", "verify",
]

DIGITS = 6
STEP_SECONDS = 30
#: Steps either side of now that still count.
TOLERANCE = 1
#: RFC 4226's recommended 160-bit secret.
SECRET_BYTES = 20
ISSUER = "lmer"
#: How long a begun enrollment waits for its confirming code.
ENROLLMENT_SECONDS = 600
DIRNAME = "people-totp"

logger = logging.getLogger(__name__)

#: What :func:`check` found.
OK, USED, WRONG = "ok", "used", "wrong"

_CODE = re.compile(r"[0-9]{%d}" % DIGITS)
_LOCK = threading.Lock()


class TotpError(ValueError):
    """A refusal the operator can act on; *code* names it for the API."""

    def __init__(self, message: str, *, code: str, status: int = 400):
        super().__init__(message)
        self.code, self.status = code, status


def generate_secret() -> str:
    """A fresh base32 secret, without padding, as authenticator apps take it."""
    return base64.b32encode(os.urandom(SECRET_BYTES)).decode("ascii").rstrip("=")


def _key(secret: str) -> bytes:
    padded = secret.upper() + "=" * (-len(secret) % 8)
    return base64.b32decode(padded, casefold=True)


def code_at(secret: str, step: int) -> str:
    """The HOTP code (RFC 4226) for counter *step*."""
    digest = hmac.new(_key(secret), struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(value % 10 ** DIGITS).zfill(DIGITS)


def _step(now: float) -> int:
    return int(now // STEP_SECONDS)


def matching_step(secret: str, code: object, now: float) -> Optional[int]:
    """The step within tolerance whose code is *code*, or ``None``."""
    if not isinstance(code, str) or not _CODE.fullmatch(code):
        return None
    current = _step(now)
    found = None
    for step in range(max(0, current - TOLERANCE), current + TOLERANCE + 1):
        # Every candidate is compared, so the time taken does not say which matched.
        if hmac.compare_digest(code_at(secret, step), code) and found is None:
            found = step
    return found


def provisioning_uri(secret: str, account: str, issuer: str = ISSUER) -> str:
    """The ``otpauth://`` link an authenticator app reads from the QR code."""
    label = quote(f"{issuer}:{account}", safe=":@")
    query = urlencode({"secret": secret, "issuer": issuer, "algorithm": "SHA1",
                       "digits": DIGITS, "period": STEP_SECONDS})
    return f"otpauth://totp/{label}?{query}"


def _checked(key: object) -> str:
    problem = key_problem(key)
    if problem:
        raise TotpError(f"{key!r} {problem}", code="totp_key_invalid")
    return store.path_component(key)


def _path(key: str) -> Path:
    return store.platform_dir() / DIRNAME / f"{_checked(key)}.json"


def _read(key: str) -> Optional[dict]:
    try:
        saved = store.read_json(_path(key))
    except store.StoreError as exc:
        # The store has moved the bad bytes aside; the person counts as not
        # enrolled, so no code unlocks and the access view still loads.
        logger.warning("totp_secret_unreadable person=%s error=%s", key, type(exc).__name__)
        return None
    if saved is None or not isinstance(saved.get("secret"), str):
        return None
    return saved


def enrolled(key: str) -> bool:
    return _read(key) is not None


def _save(key: str, secret: str, last_step: Optional[int]) -> None:
    store.write_json(_path(key), {"secret": secret, "last_step": last_step})


def remove(key: str) -> bool:
    """Forget *key*'s secret. Returns whether there was one."""
    with _LOCK:
        path = _path(key)
        try:
            path.unlink()
        except FileNotFoundError:
            return False
        return True


def check(key: str, code: object, now: Optional[float] = None) -> str:
    """:data:`OK` when *code* is *key*'s current code, not yet used, and consume
    its step; :data:`USED` when it is a current code whose step was already
    accepted (a resend, not a guess); :data:`WRONG` otherwise."""
    now = time.time() if now is None else now
    with _LOCK:
        saved = _read(key)
        if saved is None:
            return WRONG
        step = matching_step(saved["secret"], code, now)
        if step is None:
            return WRONG
        last = saved.get("last_step")
        if isinstance(last, int) and step <= last:
            return USED
        _save(key, saved["secret"], step)
        return OK


def verify(key: str, code: object, now: Optional[float] = None) -> bool:
    """Whether *code* is *key*'s current code, not yet used; consumes its step."""
    return check(key, code, now) == OK


class Enrollments:
    """Secrets begun in the settings UI and not yet confirmed: in memory only."""

    def __init__(self, clock: Callable[[], float] = time.time):
        self._clock = clock
        self._pending: dict = {}
        self._lock = threading.Lock()

    def begin(self, key: str, account: str) -> dict:
        _checked(key)
        secret = generate_secret()
        with self._lock:
            self._pending[key] = (secret, self._clock())
        return {"secret": secret, "uri": provisioning_uri(secret, account), "digits": DIGITS,
                "period": STEP_SECONDS, "expires_in": ENROLLMENT_SECONDS}

    def confirm(self, key: str, code: object) -> None:
        """Save the begun secret once *code* checks out; the confirming step is consumed."""
        _checked(key)
        now = self._clock()
        with self._lock:
            pending = self._pending.get(key)
            if pending is None or now - pending[1] > ENROLLMENT_SECONDS:
                self._pending.pop(key, None)
                raise TotpError("No enrollment is waiting for this person; start again.",
                                code="totp_not_begun", status=409)
            secret = pending[0]
            step = matching_step(secret, code, now)
            if step is None:
                raise TotpError("That code does not match; check the authenticator's clock and try the next one.",
                                code="totp_code_wrong")
            self._pending.pop(key, None)
            # Saved under this lock too: a removal that cancels first then finds the file.
            with _LOCK:
                _save(key, secret, step)

    def cancel(self, key: str) -> None:
        with self._lock:
            self._pending.pop(key, None)
