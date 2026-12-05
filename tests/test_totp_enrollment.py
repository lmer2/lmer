"""Enrolling a person's one-time code for the host unlock (issue #754, T16)."""
from __future__ import annotations

import time

from lmer_platform import config as cfg
from lmer_platform import host_unlock, store, totp
from tests.test_platform_projects import fleet  # noqa: F401
from tests.test_platform_time_api import OTHER, PERSON, _detail, docs, mirror, webshop  # noqa: F401
from tests.test_platform_time_settings_api import client, platform, ratchet, tracking  # noqa: F401


def _row(reply, key):
    return next(row for row in reply.json()["people"] if row["key"] == key)


def _now_code(secret):
    return totp.code_at(secret, int(time.time() // totp.STEP_SECONDS))


def test_the_operator_enrolls_with_one_confirming_code(client, platform):
    begun = client.post(f"/api/people/{PERSON}/totp", json={})
    assert begun.status_code == 200, begun.text
    enrollment = begun.json()["enrollment"]
    assert enrollment["uri"].startswith(f"otpauth://totp/lmer:{PERSON}@lmer?secret={enrollment['secret']}")
    assert not _row(client.get("/api/access"), PERSON)["totp"], "nothing is saved before a code checks out"

    right = _now_code(enrollment["secret"])
    wrong = "000000" if right != "000000" else "111111"
    assert _detail(client.post(f"/api/people/{PERSON}/totp", json={"code": wrong}), 400)["code"] == "totp_code_wrong"
    confirmed = client.post(f"/api/people/{PERSON}/totp", json={"code": right})
    assert confirmed.status_code == 200, confirmed.text
    assert _row(confirmed, PERSON)["totp"] and not _row(confirmed, OTHER)["totp"]
    assert enrollment["secret"] not in cfg.config_path().read_text(encoding="utf-8")

    removed = client.delete(f"/api/people/{PERSON}/totp")
    assert removed.status_code == 200 and not _row(removed, PERSON)["totp"]


def test_a_confirm_without_a_begun_enrollment_is_refused(client):
    assert _detail(client.post(f"/api/people/{PERSON}/totp", json={"code": "123456"}), 409)["code"] == "totp_not_begun"


def test_someone_not_in_the_people_list_cannot_be_enrolled(client):
    assert _detail(client.post("/api/people/nobody/totp", json={}), 404)["code"] == "totp_person_unknown"


def test_the_assistant_cannot_enroll_or_remove_a_code(client, ratchet):
    headers, _session = ratchet
    for call in (lambda: client.post(f"/api/people/{PERSON}/totp", json={}, headers=headers),
                 lambda: client.delete(f"/api/people/{PERSON}/totp", headers=headers)):
        assert call().status_code == 403
    assert not totp.enrolled(PERSON)


def test_removing_a_person_removes_their_code(client):
    secret = client.post(f"/api/people/{OTHER}/totp", json={}).json()["enrollment"]["secret"]
    assert client.post(f"/api/people/{OTHER}/totp", json={"code": _now_code(secret)}).status_code == 200
    assert totp.enrolled(OTHER)
    assert client.delete(f"/api/people/{OTHER}").status_code == 200
    assert not totp.enrolled(OTHER)


def test_the_host_audit_is_the_operators_to_read(client, ratchet):
    host_unlock.audit(PERSON, "unlocked", via="slack")
    rows = client.get("/api/access/audit").json()["rows"]
    assert [(row["person"], row["event"], row["via"]) for row in rows] == [(PERSON, "unlocked", "slack")]
    headers, _session = ratchet
    assert client.get("/api/access/audit", headers=headers).status_code == 403


def test_removing_a_person_through_the_time_routes_forgets_their_code_and_a_reused_key_starts_clean(client, monkeypatch):
    monkeypatch.setattr(host_unlock, "UNLOCKS", host_unlock.Unlocks())
    secret = client.post(f"/api/people/{OTHER}/totp", json={}).json()["enrollment"]["secret"]
    assert client.post(f"/api/people/{OTHER}/totp", json={"code": _now_code(secret)}).status_code == 200
    begun = client.post(f"/api/people/{OTHER}/totp", json={}).json()["enrollment"]["secret"]
    host_unlock.UNLOCKS.unlock(OTHER, "slack")
    assert client.delete(f"/api/time/people/{OTHER}").status_code == 200
    assert not totp.enrolled(OTHER) and not host_unlock.UNLOCKS.unlocked(OTHER)
    assert client.post("/api/time/people", json={"key": OTHER, "name": "Blair"}).status_code == 200
    assert not _row(client.get("/api/access"), OTHER)["totp"]
    refused = client.post(f"/api/people/{OTHER}/totp", json={"code": _now_code(begun)})
    assert _detail(refused, 409)["code"] == "totp_not_begun", "the removed person's pending secret is gone"


def test_an_unreadable_code_file_counts_as_not_enrolled(client):
    secret = client.post(f"/api/people/{PERSON}/totp", json={}).json()["enrollment"]["secret"]
    assert client.post(f"/api/people/{PERSON}/totp", json={"code": _now_code(secret)}).status_code == 200
    (store.platform_dir() / "people-totp" / f"{PERSON}.json").write_text("{not json", encoding="utf-8")
    reply = client.get("/api/access")
    assert reply.status_code == 200 and not _row(reply, PERSON)["totp"]
    assert not totp.verify(PERSON, _now_code(secret))


def _audit_events(key):
    return [row["event"] for row in host_unlock.audit_rows() if row["person"] == key]


def _enrolled_by_api(client, key):
    secret = client.post(f"/api/people/{key}/totp", json={}).json()["enrollment"]["secret"]
    assert client.post(f"/api/people/{key}/totp", json={"code": _now_code(secret)}).status_code == 200
    return secret


def test_removing_a_code_ends_the_unlock_made_with_it(client, monkeypatch):
    monkeypatch.setattr(host_unlock, "UNLOCKS", host_unlock.Unlocks())
    _enrolled_by_api(client, PERSON)
    host_unlock.UNLOCKS.unlock(PERSON, "slack")
    assert client.delete(f"/api/people/{PERSON}/totp").status_code == 200
    assert not host_unlock.UNLOCKS.unlocked(PERSON)
    assert _audit_events(PERSON) == ["ended_code_removed"]


def test_confirming_a_new_code_over_an_old_one_ends_the_unlock(client, monkeypatch):
    monkeypatch.setattr(host_unlock, "UNLOCKS", host_unlock.Unlocks())
    _enrolled_by_api(client, PERSON)
    host_unlock.UNLOCKS.unlock(PERSON, "slack")
    _enrolled_by_api(client, PERSON)
    assert not host_unlock.UNLOCKS.unlocked(PERSON)
    assert _audit_events(PERSON) == ["ended_code_replaced"]


def test_a_grant_change_that_leaves_no_host_ends_the_unlock(client, monkeypatch):
    monkeypatch.setattr(host_unlock, "UNLOCKS", host_unlock.Unlocks())
    reply = client.post("/api/grants", json={"person": PERSON, "place": "any", "scopes": ["converse", "host"]})
    assert reply.status_code == 200, reply.text
    first = next(grant["id"] for grant in reply.json()["grants"] if grant["person"] == PERSON)
    second_reply = client.post("/api/grants", json={"person": PERSON, "place": "channel", "channel": "C0WEBSHOP1",
                                                    "scopes": ["converse", "host"]})
    second = next(grant["id"] for grant in second_reply.json()["grants"]
                  if grant["person"] == PERSON and grant["id"] != first)
    host_unlock.UNLOCKS.unlock(PERSON, "slack")
    assert client.patch(f"/api/grants/{first}", json={"scopes": ["converse"]}).status_code == 200
    assert host_unlock.UNLOCKS.unlocked(PERSON), "the channel grant still carries host"
    assert client.delete(f"/api/grants/{second}").status_code == 200
    assert not host_unlock.UNLOCKS.unlocked(PERSON)
    assert _audit_events(PERSON) == ["ended_no_host"]

    assert client.patch(f"/api/grants/{first}", json={"scopes": ["converse", "host"]}).status_code == 200
    host_unlock.UNLOCKS.unlock(PERSON, "matrix")
    assert client.patch(f"/api/grants/{first}", json={"scopes": ["converse"]}).status_code == 200
    assert not host_unlock.UNLOCKS.unlocked(PERSON)
    assert _audit_events(PERSON) == ["ended_no_host", "ended_no_host"]


def test_only_the_operator_clears_a_host_code_stop(client, ratchet):
    """Never the assistant, whoever asks it, and never the holder (spec section 9, amended)."""
    host_unlock.audit(PERSON, "stopped", via="slack")
    assert _row(client.get("/api/access"), PERSON)["host_stopped"]
    headers, _session = ratchet
    assert _detail(client.delete(f"/api/people/{PERSON}/host-stop", headers=headers), 403)["code"] == (
        "access_operator_only")
    assert host_unlock.stopped(PERSON)
    cleared = client.delete(f"/api/people/{PERSON}/host-stop")
    assert cleared.status_code == 200, cleared.text
    assert not _row(cleared, PERSON)["host_stopped"] and not host_unlock.stopped(PERSON)
    assert [row["event"] for row in client.get("/api/access/audit").json()["rows"]] == ["stop_cleared", "stopped"]
    assert _detail(client.delete(f"/api/people/{PERSON}/host-stop"), 404)["code"] == "host_stop_none"
