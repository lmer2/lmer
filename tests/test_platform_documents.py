"""Documents a session offers, as the platform lists, serves and marks them (#702).

The files are written by a worker through an ``rw`` mount, so most of this pins
what the routes will *not* do: follow a link, leave ``documents/``, reach
``.lmer-private``, or let a browser treat worker text as a page.
"""

import base64
import os

import pytest
from fastapi.testclient import TestClient

from ask_channel import documents_layout as layout
from lmer_platform import api, documents, projects, registry, runs, store, uploads
from lmer_platform import config as cfg
from tests.conftest import strip_lmer_env

SECRET = "test-secret-value"
RUN = {"host": "forge.test", "project": "shared/repository", "slug": "alpha"}
FIRST = "20261125-100000-1-4242"
SECOND = "20261125-110000-1-4243"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


@pytest.fixture(autouse=True)
def _clean_lmer_env(monkeypatch):
    strip_lmer_env(monkeypatch)


@pytest.fixture
def platform_root(tmp_path, monkeypatch):
    root = tmp_path / "platform"
    monkeypatch.setattr(store, "PLATFORM_DIR", str(root))
    return root


@pytest.fixture
def client(platform_root):
    return TestClient(api.create_app(cfg.load(), SECRET))


def auth():
    raw = f":{SECRET}".encode("utf-8")
    return {"Authorization": "Basic " + base64.b64encode(raw).decode("ascii")}


def register(session_id, *, run=RUN):
    directory = uploads.prepare_upload_dir(uploads.upload_dir_for(session_id, registry.WORKER_KIND))
    log = store.logs_dir() / f"{session_id}.log"
    log.write_bytes(b"")
    registry.register(
        session_id, kind=registry.WORKER_KIND, pid=os.getpid(), run=dict(run) if run else None,
        uploads=uploads.registry_pointer(directory), log_path=str(log),
    )
    return directory


def offer(store_dir, name, content=b"# doc\n", *, mtime=None):
    folder = store_dir / layout.DOCUMENTS_DIRNAME
    folder.mkdir(exist_ok=True)
    path = folder / name
    path.write_bytes(content)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def withdraw(store_dir, name):
    markers = store_dir / layout.DOCUMENTS_DIRNAME / layout.WITHDRAWN_DIRNAME
    markers.mkdir(parents=True, exist_ok=True)
    (markers / name).touch()


def names(client, session_id=FIRST):
    reply = client.get(f"/api/sessions/{session_id}/documents", headers=auth())
    assert reply.status_code == 200, reply.text
    return [row["name"] for row in reply.json()["documents"]]


# --- listing -----------------------------------------------------------------

def test_offered_documents_are_listed_newest_first(client):
    store_dir = register(FIRST)
    offer(store_dir, "plan.md", mtime=1_700_000_000)
    offer(store_dir, "spec.md", mtime=1_700_000_100)
    reply = client.get(f"/api/sessions/{FIRST}/documents", headers=auth()).json()
    assert [row["name"] for row in reply["documents"]] == ["spec.md", "plan.md"]
    row = reply["documents"][0]
    assert row["session"] == FIRST and row["bytes"] == 6 and row["kind"] == "markdown"
    assert row["seen"] is False and row["hidden"] is False and reply["hidden_count"] == 0


def test_nothing_offered_is_an_empty_strip(client):
    register(FIRST)
    assert names(client) == []


def test_the_listing_needs_the_operator(client):
    register(FIRST)
    assert client.get(f"/api/sessions/{FIRST}/documents").status_code == 401


def test_only_regular_files_with_listable_names_are_listed(client, tmp_path):
    store_dir = register(FIRST)
    offer(store_dir, "spec.md")
    folder = store_dir / layout.DOCUMENTS_DIRNAME
    outside = tmp_path / "outside.md"
    outside.write_text("secret")
    os.symlink(outside, folder / "link.md")
    os.symlink(tmp_path, folder / "linkdir")
    (folder / "subdir").mkdir()
    os.mkfifo(folder / "pipe.md")
    (folder / ".hidden.md").write_text("x")
    (folder / (layout.TEMP_PREFIX + "abc")).write_text("half")
    (folder / "bad name.md").write_text("x")
    assert names(client) == ["spec.md"]


def test_a_symlinked_documents_folder_is_not_followed(client, tmp_path):
    store_dir = register(FIRST)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "spec.md").write_text("x")
    os.symlink(elsewhere, store_dir / layout.DOCUMENTS_DIRNAME)
    assert names(client) == []


def test_private_files_are_never_listed_or_counted(client):
    store_dir = register(FIRST)
    private = store_dir / uploads.PRIVATE_DIRNAME / FIRST
    private.mkdir(parents=True)
    (private / "20261125-000000-private.txt").write_text("token")
    (store_dir / "20261125-000000-shot.png").write_bytes(PNG)
    reply = client.get(f"/api/sessions/{FIRST}/documents", headers=auth()).json()
    assert reply == {"documents": [], "hidden": [], "hidden_count": 0}


def test_a_file_over_the_size_limit_is_not_listed(client, monkeypatch):
    monkeypatch.setattr(layout, "MAX_DOCUMENT_BYTES", 4)
    store_dir = register(FIRST)
    offer(store_dir, "big.md", b"12345")
    assert names(client) == []


# --- across a run's sessions -------------------------------------------------

def test_a_run_shows_the_documents_of_all_its_sessions(client):
    first, second = register(FIRST), register(SECOND)
    offer(first, "spec.md", b"old spec", mtime=1_700_000_000)
    offer(first, "goals.md", mtime=1_700_000_000)
    offer(second, "spec.md", b"new spec", mtime=1_700_000_500)
    rows = client.get(f"/api/sessions/{SECOND}/documents", headers=auth()).json()["documents"]
    by_name = {row["name"]: row for row in rows}
    assert set(by_name) == {"spec.md", "goals.md"}
    assert by_name["spec.md"]["session"] == SECOND, "the newer session's copy wins"
    assert by_name["goals.md"]["session"] == FIRST
    assert names(client, FIRST) == names(client, SECOND)


def test_a_later_withdrawal_hides_an_earlier_sessions_copy(client):
    first, second = register(FIRST), register(SECOND)
    offer(first, "plan.md")
    withdraw(second, "plan.md")
    assert names(client, SECOND) == []


def test_an_earlier_withdrawal_does_not_hide_a_later_offer(client):
    first, second = register(FIRST), register(SECOND)
    withdraw(first, "plan.md")
    offer(second, "plan.md")
    assert names(client, SECOND) == ["plan.md"]


def test_another_runs_documents_never_mix_in(client):
    first = register(FIRST)
    other = register(SECOND, run={**RUN, "slug": "beta"})
    offer(first, "spec.md")
    offer(other, "beta.md")
    assert names(client, FIRST) == ["spec.md"]
    assert names(client, SECOND) == ["beta.md"]


def test_an_ended_session_keeps_its_documents(client):
    store_dir = register(FIRST)
    offer(store_dir, "spec.md")
    assert registry.remove(FIRST, force=True)
    assert names(client) == ["spec.md"]


# --- reading one -------------------------------------------------------------

def get(client, name, session_id=FIRST):
    return client.get(f"/api/sessions/{session_id}/documents/{name}", headers=auth())


def test_markdown_is_served_as_plain_text_and_never_as_a_page(client):
    store_dir = register(FIRST)
    offer(store_dir, "spec.md", b"# Spec\n<script>alert(1)</script>\n")
    reply = get(client, "spec.md")
    assert reply.status_code == 200
    assert reply.content == b"# Spec\n<script>alert(1)</script>\n"
    assert reply.headers["content-type"] == "text/plain; charset=utf-8"
    assert reply.headers["x-content-type-options"] == "nosniff"
    assert reply.headers["content-security-policy"] == "sandbox; default-src 'none'"
    assert reply.headers["content-disposition"].startswith("attachment;")
    assert reply.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("name, content", [
    ("page.html", b"<html><body onload=alert(1)>hi</body></html>"),
    ("drawing.svg", b"<svg xmlns='http://www.w3.org/2000/svg' onload='alert(1)'/>"),
    ("page.htm", b"<script>alert(1)</script>"),
])
def test_html_and_svg_by_name_are_still_plain_text(client, name, content):
    store_dir = register(FIRST)
    offer(store_dir, name, content)
    reply = get(client, name)
    assert reply.headers["content-type"] == "text/plain; charset=utf-8"
    assert reply.headers["content-disposition"].startswith("attachment;")


def test_an_image_is_typed_from_its_bytes_and_shown_inline(client):
    store_dir = register(FIRST)
    offer(store_dir, "notes.txt", PNG)
    reply = get(client, "notes.txt")
    assert reply.headers["content-type"] == "image/png"
    assert reply.headers["content-disposition"].startswith("inline;")
    assert reply.headers["content-security-policy"] == "sandbox; default-src 'none'"


def test_binary_is_a_download(client):
    store_dir = register(FIRST)
    offer(store_dir, "blob.md", b"\x00\x01\x02binary")
    reply = get(client, "blob.md")
    assert reply.headers["content-type"] == "application/octet-stream"
    assert reply.headers["content-disposition"].startswith("attachment;")


@pytest.mark.parametrize("name", [
    "..", "%2e%2e", "..%2Fspec.md", ".lmer-private", ".withdrawn", "%2Elmer-private",
    "link.md", "subdir", "pipe.md", ".hidden.md",
])
def test_nothing_outside_the_listing_rule_is_served(client, tmp_path, name):
    store_dir = register(FIRST)
    offer(store_dir, "spec.md")
    folder = store_dir / layout.DOCUMENTS_DIRNAME
    target = tmp_path / "secret.txt"
    target.write_text("secret")
    os.symlink(target, folder / "link.md")
    (folder / "subdir").mkdir()
    os.mkfifo(folder / "pipe.md")
    (folder / ".hidden.md").write_text("hidden")
    private = store_dir / uploads.PRIVATE_DIRNAME
    private.mkdir()
    (private / "x.txt").write_text("token")
    reply = get(client, name)
    assert reply.status_code == 404, (name, reply.status_code)
    assert b"secret" not in reply.content and b"token" not in reply.content


def test_a_private_file_is_unreachable_by_path(client):
    store_dir = register(FIRST)
    private = store_dir / uploads.PRIVATE_DIRNAME / FIRST
    private.mkdir(parents=True)
    (private / "20261125-000000-private.txt").write_text("token")
    for path in (
        f"/api/sessions/{FIRST}/documents/.lmer-private%2F{FIRST}%2F20261125-000000-private.txt",
        f"/api/sessions/{FIRST}/documents/..%2F.lmer-private",
        f"/api/sessions/{FIRST}/documents/20261125-000000-private.txt",
    ):
        reply = client.get(path, headers=auth())
        assert reply.status_code == 404, path
        assert b"token" not in reply.content


def test_a_file_swapped_for_a_symlink_after_listing_is_refused(client, tmp_path):
    store_dir = register(FIRST)
    path = offer(store_dir, "spec.md")
    assert names(client) == ["spec.md"]
    target = tmp_path / "secret.txt"
    target.write_text("secret")
    path.unlink()
    os.symlink(target, path)
    reply = get(client, "spec.md")
    assert reply.status_code == 404 and b"secret" not in reply.content


def test_a_file_that_went_away_says_so(client):
    store_dir = register(FIRST)
    path = offer(store_dir, "spec.md")
    path.unlink()
    reply = get(client, "spec.md")
    assert reply.status_code == 404 and "no longer offered" in reply.json()["detail"]


def test_a_document_is_read_from_its_own_sessions_store(client):
    first, second = register(FIRST), register(SECOND)
    offer(first, "goals.md", b"goals from the first session")
    assert get(client, "goals.md", FIRST).content == b"goals from the first session"
    assert get(client, "goals.md", SECOND).status_code == 404


# --- marks -------------------------------------------------------------------

def mark(client, name, body, session_id=FIRST):
    return client.post(f"/api/sessions/{session_id}/documents/{name}/marks", json=body, headers=auth())


def rows(client, session_id=FIRST):
    return client.get(f"/api/sessions/{session_id}/documents", headers=auth()).json()


def test_seen_is_remembered_for_that_version(client):
    store_dir = register(FIRST)
    offer(store_dir, "spec.md", b"one", mtime=1_700_000_000)
    version = rows(client)["documents"][0]["version"]
    assert mark(client, "spec.md", {"seen": version}).status_code == 200
    assert rows(client)["documents"][0]["seen"] is True
    offer(store_dir, "spec.md", b"two!", mtime=1_700_000_100)
    assert rows(client)["documents"][0]["seen"] is False, "a new version is unseen again"


def test_hidden_moves_a_document_aside_until_it_changes(client):
    store_dir = register(FIRST)
    offer(store_dir, "spec.md", b"one", mtime=1_700_000_000)
    version = rows(client)["documents"][0]["version"]
    assert mark(client, "spec.md", {"hidden": version}).status_code == 200
    listing = rows(client)
    assert listing["documents"] == [] and listing["hidden_count"] == 1
    assert listing["hidden"][0]["name"] == "spec.md"
    assert (store_dir / layout.DOCUMENTS_DIRNAME / "spec.md").exists(), "hiding never deletes"
    offer(store_dir, "spec.md", b"two!", mtime=1_700_000_100)
    assert [row["name"] for row in rows(client)["documents"]] == ["spec.md"]


def test_show_again_clears_hidden(client):
    store_dir = register(FIRST)
    offer(store_dir, "spec.md")
    version = rows(client)["documents"][0]["version"]
    mark(client, "spec.md", {"hidden": version})
    assert mark(client, "spec.md", {"hidden": None}).status_code == 200
    assert [row["name"] for row in rows(client)["documents"]] == ["spec.md"]


def test_cleared_takes_a_version_off_both_lists_until_it_changes(client):
    # #724: hidden is reversible from "hidden (N)"; cleared is the operator done
    # with it, so it is listed nowhere until the run offers a changed version.
    store_dir = register(FIRST)
    offer(store_dir, "spec.md", b"one", mtime=1_700_000_000)
    offer(store_dir, "plan.md", b"plan", mtime=1_700_000_050)
    listing = rows(client)
    versions = {row["name"]: row["version"] for row in listing["documents"]}
    mark(client, "plan.md", {"hidden": versions["plan.md"]})
    assert mark(client, "plan.md", {"cleared": versions["plan.md"]}).status_code == 200
    assert mark(client, "spec.md", {"cleared": versions["spec.md"]}).status_code == 200
    assert rows(client) == {"documents": [], "hidden": [], "hidden_count": 0}
    assert (store_dir / layout.DOCUMENTS_DIRNAME / "spec.md").exists(), "clearing never deletes"
    offer(store_dir, "spec.md", b"two!", mtime=1_700_000_100)
    [row] = rows(client)["documents"]
    assert row["name"] == "spec.md" and row["seen"] is False


@pytest.mark.parametrize("body", [{"cleared": 5}, {"cleared": ""}, {"cleared": "x" * 97}, {"cleared": None}])
def test_a_malformed_clear_is_refused(client, body):
    store_dir = register(FIRST)
    offer(store_dir, "spec.md")
    assert mark(client, "spec.md", body).status_code == 400


def test_marks_live_outside_the_containers_mount(client):
    store_dir = register(FIRST)
    offer(store_dir, "spec.md")
    version = rows(client)["documents"][0]["version"]
    mark(client, "spec.md", {"seen": version})
    path = documents.marks_path(store_dir)
    assert path.exists() and store_dir not in path.parents


@pytest.mark.parametrize("body", [{}, {"seen": 5}, {"seen": "x" * 97}, [], {"other": 1}])
def test_a_malformed_mark_is_refused(client, body):
    store_dir = register(FIRST)
    offer(store_dir, "spec.md")
    assert mark(client, "spec.md", body).status_code == 400


def test_marking_something_not_offered_is_a_404(client):
    register(FIRST)
    assert mark(client, "spec.md", {"seen": "1-2"}).status_code == 404
    assert mark(client, ".lmer-private", {"seen": "1-2"}).status_code == 404


def test_ratchets_store_offers_documents_across_generations(client):
    first = "20261125-120000-1-5000"
    second = "20261125-130000-1-5001"
    for session_id in (first, second):
        directory = uploads.prepare_upload_dir(uploads.upload_dir_for(session_id, registry.ASSISTANT_KIND))
        log = store.logs_dir() / f"{session_id}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_bytes(b"")
        registry.register(
            session_id, kind=registry.ASSISTANT_KIND, pid=os.getpid(),
            uploads=uploads.registry_pointer(directory), log_path=str(log),
        )
    offer(directory, "release-checklist.md")
    assert names(client, second) == ["release-checklist.md"]
    assert names(client, first) == ["release-checklist.md"], "one store per host, shared by generations"
    assert get(client, "release-checklist.md", second).status_code == 200


# --- review round 1 ----------------------------------------------------------

@pytest.fixture
def projects_mode(platform_root):
    """A host in projects mode, where every spawn binds its session to its run."""
    projects.migrate()
    return projects.create("Alpha")["id"]


def bind(session_id, workspace_id, run=RUN):
    projects.bind_session(session_id, workspace_id, runs.run_key(run["host"], run["project"], run["slug"]))


def test_a_cleanly_exited_sessions_documents_stay_in_the_run(client, projects_mode):
    """Offer, ask, exit cleanly; the answer starts a new session: the spec stays."""
    first, second = register(FIRST), register(SECOND)
    bind(FIRST, projects_mode)
    bind(SECOND, projects_mode)
    offer(first, "spec.md")
    assert registry.remove(FIRST, force=True)
    assert names(client, SECOND) == ["spec.md"]


def test_a_clean_middle_session_still_decides_over_a_crashed_older_one(client, projects_mode):
    """S0 crashed (entry kept) and offered spec.md; S1 exited cleanly after
    withdrawing it; S2 is live. The withdrawal must still hold."""
    zero = "20261125-090000-1-4241"
    stores = [register(zero), register(FIRST), register(SECOND)]
    for session_id in (zero, FIRST, SECOND):
        bind(session_id, projects_mode)
    offer(stores[0], "spec.md", b"stale")
    offer(stores[0], "goals.md")
    withdraw(stores[1], "spec.md")
    offer(stores[1], "plan.md", b"from the clean session")
    assert registry.remove(FIRST, force=True)
    assert sorted(names(client, SECOND)) == ["goals.md", "plan.md"]


def test_a_content_swap_with_the_mtime_put_back_is_still_a_new_version(client):
    store_dir = register(FIRST)
    path = offer(store_dir, "spec.md", b"approved", mtime=1_700_000_000)
    version = rows(client)["documents"][0]["version"]
    mark(client, "spec.md", {"seen": version})
    before = os.stat(path)
    path.write_bytes(b"swapped!")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    row = rows(client)["documents"][0]
    assert row["version"] != version and row["seen"] is False


def test_a_flooded_folder_is_read_only_so_far(client, monkeypatch):
    monkeypatch.setattr(documents, "MAX_SCAN", 10)
    monkeypatch.setattr(layout, "MAX_DOCUMENTS", 3)
    store_dir = register(FIRST)
    for index in range(40):
        offer(store_dir, f"doc-{index:02d}.md", mtime=1_700_000_000 + index)
    listed = names(client)
    assert len(listed) == 3


def test_an_impossible_mtime_is_no_time_rather_than_an_error():
    assert documents._iso(10 ** 30) is None


def test_the_scan_bound_counts_every_entry_read_rejected_names_included(client, monkeypatch):
    """Names the rule rejects still cost a read, so a flood of them is bounded too:
    the folder is read MAX_SCAN entries far and no further."""
    monkeypatch.setattr(documents, "MAX_SCAN", 5)
    store_dir = register(FIRST)
    folder = store_dir / layout.DOCUMENTS_DIRNAME
    folder.mkdir()
    for index in range(200):
        (folder / f".junk-{index}").write_text("x")
    offer(store_dir, "real.md")
    read = []
    real_scandir = os.scandir

    class Counted:
        def __init__(self, inner):
            self.inner = inner

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.inner.close()

        def __iter__(self):
            for entry in self.inner:
                read.append(entry.name)
                yield entry

    def counting(path=None):
        # Only the documents folder is opened by descriptor; other callers pass paths.
        return Counted(real_scandir(path)) if isinstance(path, int) else real_scandir(path)

    monkeypatch.setattr(os, "scandir", counting)
    names(client)
    assert len(read) == 5


def test_every_withdrawal_is_honoured_however_many_markers_there_are(client, monkeypatch):
    monkeypatch.setattr(documents, "MAX_SCAN", 4)
    first, second = register(FIRST), register(SECOND)
    offer(first, "spec.md")
    for index in range(100):
        withdraw(second, f"old-{index:03d}.md")
    withdraw(second, "spec.md")
    assert names(client, SECOND) == []


def test_a_hardlinked_file_is_neither_listed_nor_served(client):
    """A second link is the same file somewhere else, such as under .lmer-private."""
    store_dir = register(FIRST)
    private = store_dir / ".lmer-private"
    private.mkdir(exist_ok=True)
    secret = private / "kept.txt"
    secret.write_text("kept private")
    folder = store_dir / layout.DOCUMENTS_DIRNAME
    folder.mkdir()
    os.link(secret, folder / "public.md")
    assert names(client) == []
    assert get(client, "public.md").status_code == 404


def test_every_document_route_response_carries_the_protective_headers(client):
    store_dir = register(FIRST)
    offer(store_dir, "spec.md")
    replies = {
        "refused by the guard": client.get(f"/api/sessions/{FIRST}/documents"),
        "listing": client.get(f"/api/sessions/{FIRST}/documents", headers=auth()),
        "document": get(client, "spec.md"),
        "missing document": get(client, "missing.md"),
        "unknown session": get(client, "spec.md", "20261125-120000-1-9999"),
        "malformed mark": mark(client, "spec.md", {}),
        "mark": mark(client, "spec.md", {"seen": "v"}),
    }
    assert [reply.status_code for reply in replies.values()] == [401, 200, 200, 404, 404, 400, 200]
    expected = {
        "cache-control": "no-store",
        "x-content-type-options": "nosniff",
        "content-security-policy": "sandbox; default-src 'none'",
    }
    for label, reply in replies.items():
        assert {key: reply.headers.get(key) for key in expected} == expected, label
