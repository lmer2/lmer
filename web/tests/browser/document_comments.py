"""Issues 769 and 770: one document viewer, and comments on an offered document.

Usage: python web/tests/browser/document_comments.py CHROMIUM OUTPUT [BEFORE_DIST]

The fixture of run_documents.py (a run whose session offers documents through a
real upload store, and Ratchet's store). Takes the MR screenshots at 1440x1000
and 390x844. With BEFORE_DIST (a bundle built from the merge base) the same
backend and data are served with that UI, and only the screens both versions
have are shot: a run's document and a Ratchet document opened from the drawer.
"""
import asyncio
import json

import projects as fixture
import run_documents as documents_fixture
from run_documents import CARD, PANE, fixture_page, open_ratchet, run_view

from websockets.asyncio.client import connect

BEFORE = documents_fixture.BEFORE
SIZES = {"desktop": (1440, 1000, False), "phone": (390, 844, True)}
VIEWER = "document.querySelector('.document-viewer')"
PARAGRAPH = ("[...document.querySelectorAll('.document-viewer .viewer-markdown li')]"
             ".find(e => e.textContent.includes('hides a document'))")
# A real selection of a phrase, made the way a drag ends: the page sees the
# selectionchange a person's drag causes.
SELECT = """(() => {
  const item = [...document.querySelectorAll('.document-viewer .viewer-markdown li')]
    .find(e => e.textContent.includes('Unseen documents'));
  const node = [...item.childNodes].find(n => n.nodeType === 3 && n.textContent.includes('Unseen'));
  const range = document.createRange();
  range.setStart(node, node.textContent.indexOf('Unseen'));
  range.setEnd(node, node.textContent.indexOf('Unseen') + 'Unseen documents are bold'.length);
  getSelection().removeAllRanges(); getSelection().addRange(range); return true })()"""


async def type_comment(browser, words):
    await browser.wait("document.activeElement?.matches('.comment-editor textarea')")
    await browser.call("Input.insertText", text=words)
    await browser.click("Save")
    await browser.wait("!document.querySelector('.comment-editor')")


async def open_run_document(browser, name):
    await browser.click_element(CARD.format(json.dumps(f"open {name}")))
    await browser.wait("document.querySelector('.document-viewer .viewer-markdown h1')")
    await asyncio.sleep(.6)


async def close_viewer(browser, mobile):
    if mobile:
        await browser.click("back")
    else:
        await browser.click("close the document")
    await browser.wait(f"!{VIEWER}")


async def ratchet_document(browser, output, name):
    await open_ratchet(browser)
    await browser.wait(f"{PANE}?.querySelector('.document-strip .doc-card')")
    await browser.click_element(f"{PANE}.querySelector('.doc-open')")
    await browser.wait("document.querySelector('.document-viewer h1')")
    await asyncio.sleep(.6)
    await browser.shot(output, name)


async def shoot(chrome, output, url, secret):
    page = await fixture_page(chrome)
    checked = []
    async with connect(page["webSocketDebuggerUrl"], max_size=16 * 1024 * 1024) as connection:
        browser = fixture.Browser(connection)
        browser.output = output
        await browser.call("Runtime.enable")
        await browser.call("Network.enable")
        await browser.call("Network.setExtraHTTPHeaders", headers={"Authorization": f"Bearer {secret}"})
        for name, (width, height, mobile) in SIZES.items():
            await browser.call("Emulation.setTouchEmulationEnabled", enabled=mobile)
            await run_view(browser, url, width, height, mobile)
            if BEFORE:
                await open_run_document(browser, "spec.md")
                await browser.shot(output, f"{name}-run-document-before")
                await close_viewer(browser, mobile)
                await ratchet_document(browser, output, f"{name}-ratchet-document-before")
                checked.append(name)
                continue
            await open_run_document(browser, "spec.md")
            assert await browser.evaluate(f"{VIEWER}.querySelector('.viewer-source').textContent") == "from alpha-question"
            await browser.evaluate(f"{VIEWER}.querySelector('.viewer-body').scrollTop = 0")
            if mobile:
                await browser.tap_element(PARAGRAPH)
                await browser.wait("document.querySelector('.document-viewer .comment-chip')")
                await asyncio.sleep(.3)
                await browser.shot(output, f"{name}-tap-chip")
                await browser.tap_element("document.querySelector('.document-viewer .comment-chip')")
            else:
                await browser.evaluate(SELECT)
                await browser.wait("document.querySelector('.document-viewer .comment-float')")
                await asyncio.sleep(.3)
                await browser.shot(output, f"{name}-selection")
                await browser.click("Comment")
            await browser.wait("document.querySelector('.document-viewer .comment-editor')")
            await asyncio.sleep(.3)
            await browser.shot(output, f"{name}-editor")
            await type_comment(browser, "Bold alone is easy to miss; is the dot enough on a phone?")
            await browser.click("comment on document")
            await type_comment(browser, "Reads well. Approve once the phone question is settled.")
            await asyncio.sleep(.4)
            tray = await browser.evaluate("document.querySelector('.comment-tray .tray-count').textContent")
            # The desktop pass's two are still pending: the draft outlived the reload.
            assert tray.startswith(str(2 * (len(checked) + 1))), tray
            if mobile:
                await browser.click("show the pending comments")
                await asyncio.sleep(.3)
            await browser.shot(output, f"{name}-pending")
            await close_viewer(browser, mobile)
            await ratchet_document(browser, output, f"{name}-ratchet-document")
            assert await browser.evaluate(f"{VIEWER}.querySelector('.viewer-source').textContent") == "from Ratchet"
            assert not await browser.evaluate(f"!!{PANE}.querySelector('.document-viewer')")
            await close_viewer(browser, mobile)
            assert await browser.evaluate(f"!!{PANE}"), "closing the document closed the drawer"
            checked.append(name)
        assert not browser.errors, browser.errors
    (output / "browser-results.json").write_text(json.dumps({
        "before": BEFORE, "checked": checked,
        "limits": "Real Chromium and HTTP routes, fixture run and upload store; no live daemon; nothing is sent.",
    }, indent=2) + "\n")


async def probe(chrome, output, url, secret, alpha, beta, settings):
    try:
        await shoot(chrome, output, url, secret)
    finally:
        for sleeper in documents_fixture.SLEEPERS:
            sleeper.kill()
            sleeper.wait()
        documents_fixture.registry.remove(documents_fixture.SESSION, force=True)


if __name__ == "__main__":
    fixture.main(probe, prepare=documents_fixture.prepare, state_builder=documents_fixture.inventory)
