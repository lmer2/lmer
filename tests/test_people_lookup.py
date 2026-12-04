"""Confirming an account before it joins the people registry (issue #754, T2)."""
from __future__ import annotations

import pytest

from lmer_platform import people_lookup as lookup
from matrix_chat.client import MatrixClient, MatrixError
from slack_chat.client import SlackClient, SlackError

ALICE = {"id": "U0ALICE123", "name": "alice", "profile": {"real_name": "Alice A", "display_name": "ally"}}
# Someone who set their display name to Alice's handle: it must never match.
IMPOSTOR = {"id": "U0IMPOS123", "name": "mallory", "profile": {"display_name": "alice"}}
GONE = {"id": "U0GONE1234", "name": "alice", "deleted": True}


class FakeSlack(SlackClient):
    """The real client's lookup methods over a canned ``_request``."""

    def __init__(self, members=(), *, error=None, pages=1):
        self.members = list(members)
        self.error = error
        self.pages = pages
        self.calls = []

    def _request(self, method, endpoint, **kwargs):
        self.calls.append((endpoint, kwargs.get("params")))
        if self.error:
            raise self.error
        if endpoint == "users.info":
            user = kwargs["params"]["user"]
            match = [member for member in self.members if member["id"] == user]
            if not match:
                raise SlackError("user_not_found", code="user_not_found")
            return {"user": match[0]}
        assert endpoint == "users.list"
        page = int((kwargs["params"] or {}).get("cursor") or 0)
        size = max(1, -(-len(self.members) // self.pages))
        chunk = self.members[page * size:(page + 1) * size]
        more = (page + 1) * size < len(self.members)
        return {"members": chunk, "response_metadata": {"next_cursor": str(page + 1) if more else ""}}


class FakeMatrix(MatrixClient):
    def __init__(self, profiles=None, *, error=None):
        self.profiles = profiles or {}
        self.error = error

    def _call(self, method, path, **kwargs):
        if self.error:
            raise self.error
        mxid = path.rsplit("/", 1)[1].replace("%40", "@").replace("%3A", ":")
        if mxid not in self.profiles:
            raise MatrixError("not found", status=404, errcode="M_NOT_FOUND")
        return self.profiles[mxid]


def test_a_slack_handle_confirms_exactly_that_member():
    client = FakeSlack([IMPOSTOR, ALICE], pages=2)
    account = lookup.lookup("slack", "@Alice", slack=lambda env: client)

    assert account == lookup.Account("slack", "U0ALICE123", "alice", "Alice A")
    assert [endpoint for endpoint, _ in client.calls] == ["users.list", "users.list"], "every page is read"


def test_a_display_name_never_matches_a_handle():
    client = FakeSlack([IMPOSTOR])
    with pytest.raises(lookup.LookupRefused) as refused:
        lookup.lookup("slack", "alice", slack=lambda env: client)
    assert refused.value.code == "not_found"


def test_a_deactivated_member_is_not_a_match():
    with pytest.raises(lookup.LookupRefused) as refused:
        lookup.lookup("slack", "alice", slack=lambda env: FakeSlack([GONE]))
    assert refused.value.code == "not_found"


def test_two_members_with_one_handle_ask_for_the_id():
    twin = {**ALICE, "id": "U0TWIN1234"}
    with pytest.raises(lookup.LookupRefused) as refused:
        lookup.lookup("slack", "alice", slack=lambda env: FakeSlack([ALICE, twin]))
    assert (refused.value.code, refused.value.status) == ("ambiguous", 409)


def test_a_slack_id_is_confirmed_with_users_info():
    client = FakeSlack([ALICE])
    account = lookup.lookup("slack", "U0ALICE123", slack=lambda env: client)

    assert account.id == "U0ALICE123" and account.handle == "alice"
    assert client.calls == [("users.info", {"user": "U0ALICE123"})]


@pytest.mark.parametrize("code, expected, status", [
    ("missing_scope", "missing_scope", 422),
    ("user_not_found", "not_found", 404),
    ("ratelimited", "unreachable", 502),
    (None, "unreachable", 502),
])
def test_a_slack_failure_says_why(code, expected, status):
    client = FakeSlack(error=SlackError("boom", code=code))
    with pytest.raises(lookup.LookupRefused) as refused:
        lookup.lookup("slack", "alice", slack=lambda env: client)
    assert (refused.value.code, refused.value.status) == (expected, status)
    if code == "missing_scope":
        assert "users:read" in str(refused.value) and "user id" in str(refused.value)


def test_a_matrix_mxid_is_confirmed_by_its_profile():
    client = FakeMatrix({"@alice:example.org": {"displayname": "Alice"}})
    account = lookup.lookup("matrix", " @alice:example.org ", matrix=lambda env: client)

    assert account == lookup.Account("matrix", "@alice:example.org", "@alice:example.org", "Alice")


def test_a_matrix_profile_without_a_name_shows_the_mxid():
    client = FakeMatrix({"@alice:example.org": {}})
    assert lookup.lookup("matrix", "@alice:example.org", matrix=lambda env: client).name == "@alice:example.org"


@pytest.mark.parametrize("error, code", [
    (MatrixError("gone", status=404, errcode="M_NOT_FOUND"), "not_found"),
    (MatrixError("down", status=502, transient=True), "unreachable"),
])
def test_a_matrix_failure_says_why(error, code):
    with pytest.raises(lookup.LookupRefused) as refused:
        lookup.lookup("matrix", "@alice:example.org", matrix=lambda env: FakeMatrix(error=error))
    assert refused.value.code == code


@pytest.mark.parametrize("transport, query", [
    ("matrix", "alice"),
    ("matrix", "Alice Example"),
    ("slack", "Alice Example"),
    ("slack", ""),
    ("slack", "x" * 300),
    ("irc", "alice"),
])
def test_what_is_no_account_name_is_refused_before_any_call(transport, query):
    def never(env):
        raise AssertionError("no transport call for an invalid query")

    with pytest.raises(lookup.LookupRefused) as refused:
        lookup.lookup(transport, query, slack=never, matrix=never)
    assert refused.value.code == "invalid"
