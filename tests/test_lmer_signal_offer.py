"""``lmer-signal offer`` / ``withdraw``: the run's side of the document strip (#702)."""
import os

import pytest

from ask_channel import documents_layout as layout
from ask_channel import signal_cli


@pytest.fixture
def store(tmp_path, monkeypatch):
    directory = tmp_path / "uploads"
    directory.mkdir()
    monkeypatch.setenv(signal_cli.UPLOADS_DIR_ENV, str(directory))
    # Offer and withdraw never touch the bus; a client that is used fails loudly.
    monkeypatch.setattr(signal_cli, "_client", lambda: pytest.fail("offer/withdraw must not need the bus"))
    return directory


def run(argv):
    return signal_cli.main(argv)


def documents(store):
    return store / layout.DOCUMENTS_DIRNAME


def listed(store):
    return sorted(p.name for p in documents(store).iterdir() if not p.name.startswith("."))


def test_offer_copies_into_the_documents_folder(store, tmp_path, capsys):
    spec = tmp_path / "spec.md"
    spec.write_text("# Spec\n")
    assert run(["offer", str(spec)]) == 0
    copy = documents(store) / "spec.md"
    assert copy.read_text() == "# Spec\n"
    assert copy.stat().st_mode & 0o777 == 0o600
    assert "offered spec.md (7 bytes)" in capsys.readouterr().out
    spec.write_text("changed")
    assert copy.read_text() == "# Spec\n", "an offer is a copy, not a link"


def test_offering_again_replaces_and_leaves_no_temporary(store, tmp_path):
    spec = tmp_path / "spec.md"
    spec.write_text("one")
    assert run(["offer", str(spec)]) == 0
    spec.write_text("two")
    assert run(["offer", str(spec)]) == 0
    assert (documents(store) / "spec.md").read_text() == "two"
    assert listed(store) == ["spec.md"]
    assert not [p for p in documents(store).iterdir() if p.name.startswith(layout.TEMP_PREFIX)]


def test_as_renames_and_cleans_the_name(store, tmp_path):
    source = tmp_path / "out.txt"
    source.write_text("x")
    assert run(["offer", str(source), "--as", "build log (1).txt"]) == 0
    assert listed(store) == ["build-log-1.txt"]


def test_as_needs_exactly_one_path(store, tmp_path, capsys):
    a, b = tmp_path / "a.md", tmp_path / "b.md"
    a.write_text("a")
    b.write_text("b")
    assert run(["offer", str(a), str(b), "--as", "x.md"]) == 1
    assert "exactly one PATH" in capsys.readouterr().err
    assert not documents(store).exists()


@pytest.mark.parametrize("name, kept", [
    (".hidden.md", "hidden.md"), ("../escape.md", "escape.md"), (".lmer-private", "lmer-private"),
])
def test_a_dangerous_name_is_cleaned_into_the_folder(store, tmp_path, name, kept):
    source = tmp_path / "doc.md"
    source.write_text("x")
    assert run(["offer", str(source), "--as", name]) == 0
    assert listed(store) == [kept]
    assert not (store / "escape.md").exists() and not (store.parent / "escape.md").exists()


@pytest.mark.parametrize("name", ["..", "...", "-"])
def test_a_name_with_nothing_usable_is_refused(store, tmp_path, name, capsys):
    source = tmp_path / "doc.md"
    source.write_text("x")
    assert run(["offer", str(source), "--as", name]) == 1
    assert "no usable name" in capsys.readouterr().err


def test_a_private_file_is_never_offered(store, capsys):
    private = store / ".lmer-private" / "s"
    private.mkdir(parents=True)
    secret = private / "20261125-000000-private.txt"
    secret.write_text("token")
    assert run(["offer", str(secret)]) == 1
    assert "private" in capsys.readouterr().err
    assert listed(store) == []


def test_an_oversized_file_is_refused(store, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(layout, "MAX_DOCUMENT_BYTES", 10)
    big = tmp_path / "big.md"
    big.write_text("x" * 11)
    assert run(["offer", str(big)]) == 1
    assert "at most 10" in capsys.readouterr().err


def test_the_document_count_is_capped(store, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(layout, "MAX_DOCUMENTS", 2)
    paths = []
    for name in ("a.md", "b.md", "c.md"):
        path = tmp_path / name
        path.write_text(name)
        paths.append(str(path))
    assert run(["offer", *paths[:2]]) == 0
    assert run(["offer", paths[0]]) == 0, "replacing does not count against the cap"
    assert run(["offer", paths[2]]) == 1
    assert "limit is 2" in capsys.readouterr().err


def test_offer_needs_an_upload_store(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv(signal_cli.UPLOADS_DIR_ENV, raising=False)
    source = tmp_path / "spec.md"
    source.write_text("x")
    assert run(["offer", str(source)]) == 1
    assert "upload store" in capsys.readouterr().err


def test_withdraw_removes_the_copy_and_marks_the_name(store, tmp_path, capsys):
    spec = tmp_path / "spec.md"
    spec.write_text("x")
    run(["offer", str(spec)])
    capsys.readouterr()
    assert run(["withdraw", "spec.md"]) == 0
    assert listed(store) == []
    assert (documents(store) / layout.WITHDRAWN_DIRNAME / "spec.md").is_file()
    assert "withdrew spec.md" in capsys.readouterr().out


def test_withdraw_marks_a_name_this_session_never_held(store, capsys):
    assert run(["withdraw", "plan.md"]) == 0
    assert (documents(store) / layout.WITHDRAWN_DIRNAME / "plan.md").is_file()
    assert "hidden for the run" in capsys.readouterr().out


def test_offering_again_clears_the_withdrawal(store, tmp_path):
    spec = tmp_path / "spec.md"
    spec.write_text("x")
    run(["withdraw", "spec.md"])
    assert run(["offer", str(spec)]) == 0
    assert not (documents(store) / layout.WITHDRAWN_DIRNAME / "spec.md").exists()


@pytest.mark.parametrize("name", ["../x", ".lmer-private", "a/b", ""])
def test_withdraw_refuses_names_outside_the_rule(store, name, capsys):
    assert run(["withdraw", name]) == 1
    assert not (store.parent / "x").exists()


def test_withdraw_does_not_follow_a_symlink(store, tmp_path):
    outside = tmp_path / "keep.md"
    outside.write_text("keep")
    documents(store).mkdir()
    os.symlink(outside, documents(store) / "keep.md")
    assert run(["withdraw", "keep.md"]) == 0
    assert outside.read_text() == "keep"


def test_list_shows_offered_and_withdrawn(store, tmp_path, capsys):
    spec = tmp_path / "spec.md"
    spec.write_text("x")
    run(["offer", str(spec)])
    run(["withdraw", "plan.md"])
    capsys.readouterr()
    assert run(["offer", "--list"]) == 0
    out = capsys.readouterr().out
    assert "spec.md\t1 bytes" in out and "plan.md\twithdrawn" in out


@pytest.mark.parametrize("raw, expected", [
    ("spec.md", "spec.md"),
    ("my notes!.md", "my-notes.md"),
    (".env", "env"),
    ("...", ""),
    ("a" * 200 + ".md", "a" * 93 + ".md"),
])
def test_clean_name(raw, expected):
    assert layout.clean_name(raw) == expected
