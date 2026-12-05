"""TOTP for the host scope (issue #754, T15)."""
from __future__ import annotations

import stat
import threading
from urllib.parse import parse_qs, urlparse

import pytest

from lmer_platform import store, totp
from tests.conftest import strip_lmer_env

#: RFC 6238 appendix B's SHA-1 seed, "12345678901234567890", in base32.
RFC_SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"


@pytest.fixture(autouse=True)
def platform_dir(tmp_path, monkeypatch):
    strip_lmer_env(monkeypatch)
    monkeypatch.setattr(store, "PLATFORM_DIR", str(tmp_path / "platform"))
    return tmp_path / "platform"


@pytest.mark.parametrize("now, code", [
    (59, "287082"), (1111111109, "081804"), (1111111111, "050471"),
    (1234567890, "005924"), (2000000000, "279037"), (20000000000, "353130"),
])
def test_the_rfc_6238_vectors_cut_to_six_digits(now, code):
    assert totp.code_at(RFC_SECRET, now // totp.STEP_SECONDS) == code


def _enrolled(key="robin", now=1_000_000.0):
    enrollments = totp.Enrollments(clock=lambda: now)
    begun = enrollments.begin(key, f"{key}@lmer")
    secret = begun["secret"]
    enrollments.confirm(key, totp.code_at(secret, int(now // 30)))
    return secret


def test_one_step_either_side_counts_and_two_do_not():
    secret = _enrolled(now=0.0)
    now = 1_000_000.0
    step = int(now // 30)
    assert totp.verify("robin", totp.code_at(secret, step - 1), now)
    assert totp.verify("robin", totp.code_at(secret, step + 1), now)
    assert not totp.verify("robin", totp.code_at(secret, step + 3), now + 0.0)
    assert not totp.verify("robin", totp.code_at(secret, step - 2), now + 60)


def test_a_code_works_once_and_never_after_a_later_one():
    secret = _enrolled(now=0.0)
    now = 1_000_000.0
    step = int(now // 30)
    assert totp.verify("robin", totp.code_at(secret, step), now)
    assert not totp.verify("robin", totp.code_at(secret, step), now), "the same step twice"
    assert totp.verify("robin", totp.code_at(secret, step + 1), now + 30)
    assert not totp.verify("robin", totp.code_at(secret, step), now + 30), "an earlier step after a later one"


@pytest.mark.parametrize("code", ["12345", "1234567", "12 456", "abcdef", None, 123456])
def test_only_six_digits_are_a_code(code):
    _enrolled()
    assert not totp.verify("robin", code, 1_000_000.0)


def test_the_confirming_code_is_consumed_too():
    now = 1_000_000.0
    secret = _enrolled(now=now)
    assert not totp.verify("robin", totp.code_at(secret, int(now // 30)), now)


def test_enrollment_saves_nothing_until_a_code_checks_out():
    now = [1_000_000.0]
    enrollments = totp.Enrollments(clock=lambda: now[0])
    begun = enrollments.begin("robin", "robin@lmer")
    assert not totp.enrolled("robin")
    with pytest.raises(totp.TotpError) as wrong:
        enrollments.confirm("robin", "000000" if totp.code_at(begun["secret"], int(now[0] // 30)) != "000000" else "111111")
    assert wrong.value.code == "totp_code_wrong" and not totp.enrolled("robin")
    now[0] += totp.ENROLLMENT_SECONDS + 1
    with pytest.raises(totp.TotpError) as late:
        enrollments.confirm("robin", totp.code_at(begun["secret"], int(now[0] // 30)))
    assert late.value.code == "totp_not_begun" and not totp.enrolled("robin")


def test_the_secret_is_kept_owner_only_outside_config(platform_dir):
    _enrolled()
    path = platform_dir / "people-totp" / "robin.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert totp.remove("robin") and not totp.enrolled("robin") and not totp.remove("robin")


@pytest.mark.parametrize("key", ["../etc", "Robin", "", "a/b", "x" * 65])
def test_a_key_that_is_not_a_person_key_is_refused(key):
    with pytest.raises(totp.TotpError) as refused:
        totp.Enrollments().begin(key, "x")
    assert refused.value.code == "totp_key_invalid"


def test_the_otpauth_link_names_the_secret_and_the_parameters():
    secret = totp.generate_secret()
    assert len(secret) == 32 and "=" not in secret
    link = urlparse(totp.provisioning_uri(secret, "robin@lmer"))
    assert (link.scheme, link.netloc, link.path) == ("otpauth", "totp", "/lmer:robin@lmer")
    assert parse_qs(link.query) == {"secret": [secret], "issuer": ["lmer"], "algorithm": ["SHA1"],
                                    "digits": ["6"], "period": ["30"]}


def test_a_removal_during_a_confirm_waits_for_the_save_and_then_removes_it(monkeypatch):
    """A person removed while their confirming code is between check and save:
    the removal's cancel waits for the save, then its remove finds the file."""
    now = 1_000_000.0
    enrollments = totp.Enrollments(clock=lambda: now)
    secret = enrollments.begin("robin", "robin@lmer")["secret"]
    saving, release = threading.Event(), threading.Event()
    confirming = []

    class Gated:
        """The file lock, held up for the confirming thread just before it takes it."""

        def __init__(self):
            self._inner = threading.Lock()

        def __enter__(self):
            if threading.current_thread() in confirming:
                saving.set()
                release.wait(5)
            self._inner.acquire()
            return self

        def __exit__(self, *_exc):
            self._inner.release()

    monkeypatch.setattr(totp, "_LOCK", Gated())
    confirm = threading.Thread(target=enrollments.confirm, args=("robin", totp.code_at(secret, int(now // 30))))
    confirming.append(confirm)
    confirm.start()
    assert saving.wait(5)
    removal = threading.Thread(target=lambda: (enrollments.cancel("robin"), totp.remove("robin")))
    removal.start()
    removal.join(0.2)
    release.set()
    confirm.join(5)
    removal.join(5)
    assert not totp.enrolled("robin"), "the removal came after the save, not between check and save"


def test_check_tells_a_resend_from_a_wrong_code():
    secret = _enrolled(now=0.0)
    now = 1_000_000.0
    code = totp.code_at(secret, int(now // 30))
    assert totp.check("robin", code, now) == totp.OK
    assert totp.check("robin", code, now) == totp.USED
    wrong = "000000" if code != "000000" else "111111"
    assert totp.check("robin", wrong, now) == totp.WRONG
