"""Issue 702's document strip and viewer against the built UI and real HTTP routes.

Usage: python web/tests/browser/run_documents.py CHROMIUM OUTPUT [BEFORE_DIST]

A fixture run whose session offers documents through a real upload store.
Takes the MR screenshots at 1440x1000 and 390x844. With BEFORE_DIST (a bundle
built from the merge base), the same backend and data are served with that UI
and only the run view is shot, so the pair differs in the UI alone.
"""
import asyncio
import base64
import json
import os
import subprocess
import sys
import time
import urllib.request

from websockets.asyncio.client import connect

import projects as fixture
from ask_channel import documents_layout as layout
from lmer_platform import documents, registry, runs, store, ui_build, uploads
from lmer_platform import project_context as scope

BEFORE_DIST = sys.argv.pop(3) if len(sys.argv) > 3 else None
BEFORE = BEFORE_DIST is not None
SLEEPERS = []
SESSION = "20261125-170000-1-7020"
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)

SPEC = """# Spec: documents a run offers (#702)

## What the operator gets

- A strip above the run: one card per document the run **offers**, newest first.
- Unseen documents are bold, with a dot; opening one marks it seen.
- An ✕ hides a document from your list; a new version brings it back.

## How a run offers a document

```bash
lmer-signal offer spec.md plan.md goals.md
lmer-signal withdraw plan.md
```

| Event | Strip |
|---|---|
| offered again | replaced, shown as new |
| withdrawn | gone, for the whole run |
| session ends | kept, read-only |

Links open in a new tab: [the issue](https://forge.test/shared/repository/-/issues/702).
<script>alert('never runs')</script>
"""

CODE = '''def listing(session_id: str) -> dict:
    """The run's strip: what is on offer across its sessions."""
    decided: dict = {}
    for owner, store_dir in _stores_for(session_id):
        offered, withdrawn = _scan(owner, store_dir)
        for name, document in offered.items():
            decided.setdefault(name, document)
        for name in withdrawn:
            decided.setdefault(name, None)  # the newest session decides
    return {"documents": [d for d in decided.values() if d]}
'''


def prepare(alpha, beta, settings):
    if BEFORE_DIST:
        os.environ[ui_build.ENV_UI_DIST] = BEFORE_DIST
    with scope.bound(alpha["id"]):
        runs.track("forge.test", "shared/repository", "alpha-question", session_id=SESSION)
        directory = uploads.prepare_upload_dir(uploads.upload_dir_for(SESSION, registry.WORKER_KIND))
        log = store.logs_dir() / f"{SESSION}.log"
        log.write_bytes(b"")
        # Its own process group: the harness's cleanup killpg()s every live session.
        SLEEPERS.append(subprocess.Popen(["sleep", "600"], start_new_session=True))
        registry.register(
            SESSION, kind=registry.WORKER_KIND, pid=SLEEPERS[-1].pid,
            run={"host": "forge.test", "project": "shared/repository", "slug": "alpha-question"},
            uploads=uploads.registry_pointer(directory), log_path=str(log),
        )
        folder = directory / layout.DOCUMENTS_DIRNAME
        folder.mkdir()
        now = int(time.time())
        files = {
            "review-notes.md": ("# Notes\n\nOlder notes.\n", now - 3 * 3600),
            "documents.py": (CODE, now - 40 * 60),
            "strip-phone.png": (PNG, now - 25 * 60),
            "plan.index.json": (json.dumps({"schema": 1, "tasks": [{"id": "T1"}]}, indent=2) + "\n", now - 4 * 60),
            "goals.md": ("# Goals\n\n## G1: A run offers documents\nsignal: test\n", now - 3 * 60),
            "plan.md": ("# Plan\n\n- [ ] **T1** offer/withdraw\n- [ ] **T2** server routes\n", now - 2 * 60 - 30),
            "spec.md": (SPEC, now - 2 * 60),
            "old-draft.md": ("# Old draft\n", now - 5 * 3600),
        }
        for name, (content, mtime) in files.items():
            path = folder / name
            path.write_bytes(content if isinstance(content, bytes) else content.encode())
            os.utime(path, (mtime, mtime))
        ratchet = uploads.prepare_upload_dir(uploads.assistant_upload_dir()) / layout.DOCUMENTS_DIRNAME
        ratchet.mkdir(exist_ok=True)
        (ratchet / "release-checklist.md").write_text("# Release checklist\n\n- [ ] changelog rolled\n- [ ] tag signed\n")
        listing = {row["name"]: row for row in documents.listing(SESSION)["documents"]}
        for name in ("documents.py", "plan.index.json", "review-notes.md"):
            documents.mark(SESSION, name, seen=listing[name]["version"])
        documents.mark(SESSION, "old-draft.md", hidden=listing["old-draft.md"]["version"])


def inventory(_config):
    rows = []
    for run in runs.list_tracked():
        row = {**run.to_dict(), "label": run.slug, "state": "waiting_on_you", "live": False,
               "attention": {"reason": "question", "note": "Spec, plan and goals are ready. Approve them?"}}
        rows.append(row)
    return {"runs": rows, "attention": rows, "sessions": [], "slots": [], "relations": [],
            "totals": {"runs": len(rows), "attention": len(rows)}}


ROW = "[...document.querySelectorAll('.run-row')].find(e => e.checkVisibility() && e.textContent.includes('alpha-question'))"
CARD = "[...document.querySelectorAll('.doc-open')].find(e => e.getAttribute('aria-label').startsWith({}))"


PANE = "[...document.querySelectorAll('.uber-pane')].find(e => e.checkVisibility())"
RATCHET = ("[...document.querySelectorAll('header button')].find(e => e.checkVisibility() "
           "&& (e.getAttribute('aria-label') || '').startsWith('talk to Ratchet'))")


async def open_ratchet(browser):
    await browser.wait(RATCHET)
    await browser.click_element(RATCHET)
    await browser.wait(PANE)
    # Off the button, so its tooltip is not in the picture.
    await browser.call("Input.dispatchMouseEvent", type="mouseMoved", x=5, y=700)
    await asyncio.sleep(.6)


async def run_view(browser, url, width, height, mobile):
    await browser.call("Emulation.setDeviceMetricsOverride", width=width, height=height,
                       deviceScaleFactor=2 if mobile else 1, mobile=mobile)
    await browser.call("Page.navigate", url=url)
    if mobile:
        await browser.wait(browser.labelled("show the run list"))
        await browser.click("show the run list")
        await asyncio.sleep(.6)
    await browser.wait(ROW)
    await browser.click_element(ROW)
    await browser.wait("document.querySelector('main .v-tabs')")
    await asyncio.sleep(1.0)


async def probe(chrome, output, url, secret, alpha, beta, settings):
    try:
        await shoot(chrome, output, url, secret)
    finally:
        # Not one of the harness's spawned sessions, so it is retired here rather
        # than left for a cleanup that waits on a spawner's exit record.
        for sleeper in SLEEPERS:
            sleeper.kill()
            sleeper.wait()
        registry.remove(SESSION, force=True)


async def shoot(chrome, output, url, secret):
    page = await fixture_page(chrome)
    checked = []
    async with connect(page["webSocketDebuggerUrl"], max_size=16 * 1024 * 1024) as connection:
        browser = fixture.Browser(connection)
        browser.output = output
        await browser.call("Runtime.enable")
        await browser.call("Network.enable")
        await browser.call("Network.setExtraHTTPHeaders", headers={"Authorization": f"Bearer {secret}"})
        for name, (width, height, mobile) in {"desktop": (1440, 1000, False), "phone": (390, 844, True)}.items():
            await run_view(browser, url, width, height, mobile)
            await browser.shot(output, f"{name}-{'before' if BEFORE else 'strip'}")
            if BEFORE:
                await open_ratchet(browser)
                await asyncio.sleep(1.0)
                await browser.shot(output, f"{name}-ratchet-before")
                continue
            await browser.wait("document.querySelectorAll('.doc-card').length === 7")
            unseen = await browser.evaluate("document.querySelectorAll('.doc-card.unseen').length")
            # Seen is kept by the platform: the phone pass sees what the desktop opened.
            assert unseen == (4 if name == "desktop" else 3), unseen
            assert await browser.evaluate("document.body.textContent.includes('hidden (1)')")
            await browser.click_element(CARD.format(json.dumps("open spec.md")))
            await browser.wait("document.querySelector('.document-viewer .viewer-markdown h1')")
            await asyncio.sleep(.6)
            assert not await browser.evaluate("!!document.querySelector('.document-viewer script')")
            assert await browser.evaluate(
                "document.querySelector('.document-viewer').textContent.includes(\"<script>alert('never runs')</script>\")")
            await browser.shot(output, f"{name}-markdown")
            if mobile:
                await browser.call("Runtime.evaluate", expression="history.back()")
            else:
                await browser.click("close the document")
            await browser.wait("!document.querySelector('.document-viewer')")
            assert await browser.evaluate("!document.querySelector('.doc-card.unseen .doc-open[aria-label^=\"open spec.md\"]')")
            await browser.click_element(CARD.format(json.dumps("open documents.py")))
            await browser.wait("document.querySelector('.document-viewer .hljs-keyword')")
            await asyncio.sleep(.4)
            await browser.shot(output, f"{name}-code")
            if mobile:
                await browser.click("back")
            else:
                await browser.click("close the document")
            await browser.wait("!document.querySelector('.document-viewer')")
            await open_ratchet(browser)
            await browser.wait(f"{PANE}?.querySelector('.document-strip .doc-card')")
            await asyncio.sleep(.4)
            await browser.shot(output, f"{name}-ratchet")
            checked.append(name)
        assert not browser.errors, browser.errors
    (output / "browser-results.json").write_text(json.dumps({
        "before": BEFORE, "checked": checked,
        "limits": "Real Chromium and HTTP routes, fixture run and upload store; no live daemon.",
    }, indent=2) + "\n")


async def fixture_page(chrome):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        targets = json.load(urllib.request.urlopen(f"http://127.0.0.1:{chrome}/json/list"))
        page = next((target for target in targets if target["type"] == "page"), None)
        if page:
            return page
        await asyncio.sleep(.1)
    raise AssertionError("Chromium did not create a page")


if __name__ == "__main__":
    fixture.main(probe, prepare=prepare, state_builder=inventory)
