"""The scope vocabulary shared by daemon, bus and lmer-signal (issue #603)."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from lmer_cli import supervisor_scopes as scopes


def test_the_five_scopes_in_canonical_order():
    assert scopes.SCOPES == ("answer", "confirm", "steer", "scope", "lifecycle")
    assert scopes.RECOMMENDED == ("answer", "confirm", "steer", "lifecycle")
    assert scopes.KINDLESS_ANSWER == ("answer", "confirm")


def test_the_legacy_map_is_frozen_at_the_five():
    # A scope added to SCOPES later must not join a stored `full`: the map
    # spells its sets out rather than deriving them from SCOPES.
    assert scopes.LEGACY_LEVEL_SCOPES == {
        "none": (),
        "approvals": ("answer", "confirm"),
        "full": ("answer", "confirm", "steer", "scope", "lifecycle"),
    }


@pytest.mark.parametrize("value, expected", [
    (None, ()),
    ("", ()),
    ("  ", ()),
    ("steer", ("steer",)),
    ("lifecycle, Answer,steer,answer", ("answer", "steer", "lifecycle")),
    (["confirm", "answer"], ("answer", "confirm")),
    ((), ()),
])
def test_parse_reads_lists_and_comma_lists_canonically(value, expected):
    assert scopes.parse(value) == expected


@pytest.mark.parametrize("value", ["full", "approvals", "none", "merge", "answer,,steer", ",", ["answer", 1], 3, {"a": 1}])
def test_parse_refuses_what_is_not_a_scope_set(value):
    with pytest.raises(scopes.ScopeError):
        scopes.parse(value)


def test_a_level_name_counts_only_where_legacy_is_allowed():
    assert scopes.parse("approvals", legacy=True) == ("answer", "confirm")
    assert scopes.parse(" FULL ", legacy=True) == scopes.SCOPES
    assert scopes.parse("none", legacy=True) == ()
    with pytest.raises(scopes.ScopeError):
        scopes.parse(["full"], legacy=True)


def test_stamp_and_parse_stamp_round_trip():
    assert scopes.stamp(()) == "none"
    assert scopes.stamp(["confirm", "answer"]) == "answer+confirm"
    for grant in [(), ("steer",), ("answer", "confirm"), scopes.SCOPES]:
        assert scopes.parse_stamp(scopes.stamp(grant)) == grant
    # A #594 stamp on an old record means what it meant.
    assert scopes.parse_stamp("approvals") == ("answer", "confirm")
    assert scopes.parse_stamp("full") == scopes.SCOPES


@pytest.mark.parametrize("text", ["confirm+answer", "answer+answer", "answer+", "", "root", None, 3, "answer confirm"])
def test_parse_stamp_refuses_anything_not_written_canonically(text):
    assert scopes.parse_stamp(text) is None


@pytest.mark.parametrize("grant, level", [
    ((), "none"),
    (("answer",), "none"),
    # A #594 `approvals` worker also takes a "go" from the assistant: that is steer.
    (("answer", "confirm"), "none"),
    (("answer", "confirm", "steer"), "approvals"),
    (scopes.RECOMMENDED, "approvals"),
    (("steer", "scope", "lifecycle"), "none"),
    (scopes.SCOPES, "full"),
])
def test_the_legacy_level_is_never_wider_than_the_grant(grant, level):
    assert scopes.legacy_level(grant) == level
    assert set(scopes.LEGACY_LEVEL_SENT[level]) <= set(grant)
    assert set(scopes.LEGACY_LEVEL_SCOPES[level]) <= set(grant)


def test_only_the_sent_map_asks_for_steer():
    # Records stamped `approvals` before scopes keep reading as answer+confirm.
    assert scopes.LEGACY_LEVEL_SENT == {
        "none": (),
        "approvals": ("answer", "confirm", "steer"),
        "full": scopes.LEGACY_LEVEL_SCOPES["full"],
    }
    assert scopes.parse_stamp("approvals") == ("answer", "confirm")


def test_env_value():
    assert scopes.env_value(()) == ""
    assert scopes.env_value(["steer", "answer"]) == "answer,steer"


def test_cli_env_dict_forwards_the_scopes():
    source = (Path(__file__).resolve().parents[1] / "src/lmer_cli/cli.py").read_text(encoding="utf-8")
    assert re.search(r'"LMER_SUPERVISOR_SCOPES":\s*os\.environ\.get\("LMER_SUPERVISOR_SCOPES"\)', source)
