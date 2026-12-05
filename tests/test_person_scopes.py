"""The person scope vocabulary (issue #754)."""
from __future__ import annotations

import pytest

from lmer_cli import person_scopes as scopes
from lmer_cli import supervisor_scopes


def test_the_scopes_in_canonical_order():
    assert scopes.SCOPES == (
        "converse", "time", "answer", "steer", "start", "lifecycle", "operator", "host",
    )
    assert scopes.OPERATIONAL == scopes.SCOPES[:-1]


def test_presets_and_host_is_in_none_of_them():
    assert scopes.PRESETS == {
        "conversational": ("converse",),
        "collaborator": ("converse", "time", "answer", "steer"),
        "full_operator": ("converse", "time", "answer", "steer", "start", "lifecycle", "operator"),
    }
    assert all("host" not in preset for preset in scopes.PRESETS.values())


@pytest.mark.parametrize("value, expected", [
    (None, ()),
    ("", ()),
    ("  ", ()),
    ("steer", ("steer",)),
    ("host, Converse,steer,converse", ("converse", "steer", "host")),
    (["operator", "time"], ("time", "operator")),
    ((), ()),
])
def test_parse_reads_lists_and_comma_lists_canonically(value, expected):
    assert scopes.parse(value) == expected


@pytest.mark.parametrize("value", ["converse,,steer", "admin", ["converse", 3], 5, {"converse": 1}])
def test_parse_refuses_what_is_no_scope_set(value):
    with pytest.raises(scopes.ScopeError):
        scopes.parse(value)


def test_a_supervisor_scope_is_not_a_person_scope():
    # The two vocabularies share names (answer, steer, lifecycle) but not all:
    # a worker scope such as `confirm` is no person scope.
    with pytest.raises(scopes.ScopeError):
        scopes.parse("confirm")


@pytest.mark.parametrize("names, text", [
    ((), "none"),
    (("steer", "converse"), "converse+steer"),
    (scopes.SCOPES, "+".join(scopes.SCOPES)),
])
def test_stamp_round_trips(names, text):
    assert scopes.stamp(names) == text
    assert scopes.parse_stamp(text) == scopes.canonical(names)


@pytest.mark.parametrize("text", ["steer+converse", "converse+converse", "converse+", "admin", "", None, 3])
def test_parse_stamp_refuses_a_non_canonical_stamp(text):
    assert scopes.parse_stamp(text) is None


@pytest.mark.parametrize("person, worker", [
    ((), ()),
    (("converse", "time", "start", "operator", "host"), ()),
    (("answer",), ("answer", "confirm")),
    (("steer",), ("steer", "scope")),
    (("lifecycle",), ("lifecycle",)),
    (scopes.OPERATIONAL, supervisor_scopes.SCOPES),
])
def test_worker_scopes_never_carry_operator(person, worker):
    assert scopes.worker_scopes(person) == worker
