"""Issue 724's UX follow-ups against the built UI and real HTTP routes.

Usage: python web/tests/browser/small_followups.py CHROMIUM OUTPUT [BEFORE_DIST]

A fixture run whose session offers documents and posts a long message, and
Ratchet task rows with long states. Shoots each item at 1440x1000 and 390x844,
the centre band at 1690x1000 and, with the band off, 1440x1000 with Ratchet's chat open. With BEFORE_DIST
(a bundle built from the merge base) the same backend and data are served with
that UI, so each before/after pair differs in the UI alone; the checks that
describe the new behaviour run only without it.
"""
import asyncio
import json
import os
import subprocess
import sys
import time
import urllib.request

from websockets.asyncio.client import connect

import projects as fixture
from ask_channel import documents_layout as layout
from lmer_platform import comms, operator_tasks, registry, runs, store, ui_build, uploads
from lmer_platform import project_context as scope

BEFORE_DIST = sys.argv.pop(3) if len(sys.argv) > 3 else None
BEFORE = BEFORE_DIST is not None
SLEEPERS = []
SESSION = "20261126-120000-1-7240"
ALPHA = "Alpha research with a deliberately long project name"

TASKS = [
    {"title": "Merge !12 (a blocked push reads as success, #34)", "kind": "merge",
     "state": "reviewed: mergeable · threads resolved · no conflicts · CI green · merge !11 first"},
    {"title": "Merge !14 (README rework, #36)", "kind": "merge",
     "state": "reviewed: mergeable · threads resolved · no conflicts · CI green · rebased after !12 · waits for image"},
    {"title": "Answer the plan question on the release run before the tag is cut", "kind": "decision", "state": "open"},
    {"title": "Rebuild the image from the release branch", "kind": "other",
     "state": "blocked: needs !12 and !14 merged first, then lmer build --variant all --addon all on the host"},
]

PARAGRAPH = ("The platform keeps every message a session or a person wrote, and the pane shows it from its "
             "first line, because the opening of a specification is the part a reader needs first. ")
LONG = ("# Spec for approval: the opening a reader needs first\n\n"
        "## 1. What this changes\n\n" + "".join(f"{PARAGRAPH}({index})\n\n" for index in range(1, 55))
        + "## 9. The conclusion at the end\n\nApprove the spec, goals and plan above.\n")

MERMAID_DOC = """<!-- spec-for-approval spec=sha256:5d41402abc4b2a76 goals=sha256:7d793037a0760186 -->
# Spec for approval: human-focused documents

The flow a run follows from an issue to a merged change.

```mermaid
flowchart LR
  issue[Issue filed] --> interview[Interview with the operator]
  interview --> spec[Spec offered for approval]
  spec -->|approved| build[Implementation]
  spec -->|changes| interview
  build --> review[Adversarial review] --> mr[Merge request into prep-release]
```

What the reviewer checks, in order:

```mermaid
flowchart TD
  a[Tests named] --> b[Screenshots attached]
  b --> c{Pipeline green?}
  c -->|yes| d[Merge]
  c -->|no| e[Back to the run]
```

A block that does not parse falls back to its source:

```mermaid
flowchart LR
  this is not -> valid ((
```

| Step | Who |
|---|---|
| approve | the operator |
| merge | the operator |
"""

# A chart naming an image on another origin (issue 724 review): mermaid fetches
# it while drawing, and the page's image policy must refuse it.
FETCHING_CHART = """# Fetching chart

```mermaid
flowchart LR
  a@{ img: "http://elsewhere.invalid/pixel.png", label: "image node", pos: "t", h: 40 } --> b[next]
```
"""

INTERVIEW = ("# Interview 754\n\n" + "".join(
    f"{index}. The operator asked that every line of an offered document wraps inside the viewer, "
    "however narrow the pane is, so nothing is cut off at its edge.\n" for index in range(1, 30)))


def record(seq, kind, text, *, channel="agent", author=None, at=None):
    message = {
        "schema": 1, "id": f"{SESSION}/{seq:06d}", "seq": seq, "session": SESSION,
        "at": at or store.utc_now_iso(), "source": {"channel": channel}, "kind": kind, "text": text,
        "in_reply_to": None, "options": [], "attachments": [], "meta": {},
    }
    if author:
        message["source"]["author"] = author
    comms.ensure_hub().journal.append(SESSION, message)


def prepare(alpha, beta, settings):
    if BEFORE_DIST:
        os.environ[ui_build.ENV_UI_DIST] = BEFORE_DIST
    with scope.bound(alpha["id"]):
        for task in TASKS:
            operator_tasks.add(task)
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
        for name, content, age in (("interview-754.md", INTERVIEW, 300), ("spec-for-approval.md", MERMAID_DOC, 120),
                                   ("fetching-chart.md", FETCHING_CHART, 600)):
            path = folder / name
            path.write_text(content)
            os.utime(path, (now - age, now - age))
        record(1, "message", "Please post the full spec here so I can read it in the chat.",
               channel="slack", author="operator")
        record(2, "message", LONG)


def inventory(_config):
    rows = []
    for run in runs.list_tracked():
        rows.append({**run.to_dict(), "label": run.slug, "state": "waiting_on_you", "live": True,
                     "attention": {"reason": "question", "note": "Spec, plan and goals are ready. Approve them?"}})
    return {"runs": rows, "attention": rows, "sessions": [], "slots": [], "relations": [],
            "totals": {"runs": len(rows), "attention": len(rows)}}


ROW = "[...document.querySelectorAll('.run-row')].find(e => e.checkVisibility() && e.textContent.includes('alpha-question'))"
CARD = "[...document.querySelectorAll('.doc-open')].find(e => e.checkVisibility() && e.getAttribute('aria-label').startsWith({}))"
PANE = "[...document.querySelectorAll('.uber-pane')].find(e => e.checkVisibility())"
RATCHET = ("[...document.querySelectorAll('header button')].find(e => e.checkVisibility() "
           "&& (e.getAttribute('aria-label') || '').startsWith('talk to Ratchet'))")
TAB = "[...document.querySelectorAll('main .v-tab')].find(e => e.checkVisibility() && e.textContent.trim().toLowerCase().startsWith({}))"
LONG_TURN = "[...document.querySelectorAll('main .turn')].find(e => e.checkVisibility() && e.textContent.includes('The platform keeps every message'))"
VIEWER = "[...document.querySelectorAll('.document-viewer')].find(e => e.checkVisibility())"


async def size(browser, width, height, mobile):
    await browser.call("Emulation.setDeviceMetricsOverride", width=width, height=height,
                       deviceScaleFactor=2 if mobile else 1, mobile=mobile)


async def load(browser, url, *, theme="light", narrow=False):
    await browser.call("Page.navigate", url=url)
    await browser.wait("document.readyState !== 'loading'")
    await browser.evaluate(
        f"localStorage.setItem('lmer.theme.mode', {json.dumps(theme)}),"
        f"localStorage.setItem('lmer.app.narrow', {json.dumps('on' if narrow else 'off')})")
    await browser.reload()
    await browser.choose_project(ALPHA)


async def open_run(browser, mobile):
    if mobile:
        await browser.wait(browser.labelled("show the run list"))
        await browser.click("show the run list")
        await asyncio.sleep(.6)
    await browser.wait(ROW)
    await browser.click_element(ROW)
    await browser.wait("document.querySelector('main .v-tabs')")
    await asyncio.sleep(1.0)


async def open_ratchet(browser):
    await browser.wait(RATCHET)
    # With the band on, the drawer opens with the page; a click would close it.
    if not await browser.evaluate(f"!!{PANE}"):
        await browser.click_element(RATCHET)
    await browser.wait(PANE)
    await browser.call("Input.dispatchMouseEvent", type="mouseMoved", x=5, y=700)
    await asyncio.sleep(1.0)


async def close_viewer(browser, mobile):
    if mobile:
        await browser.call("Runtime.evaluate", expression="history.back()")
    else:
        await browser.click_element(f"{VIEWER}.querySelector('[aria-label=\"close the document\"], [aria-label=\"back\"]')")
    await browser.wait(f"!{VIEWER}")


async def probe(chrome, output, url, secret, alpha, beta, settings):
    try:
        await shoot(chrome, output, url, secret)
    finally:
        for sleeper in SLEEPERS:
            sleeper.kill()
            sleeper.wait()
        registry.remove(SESSION, force=True)


async def shoot(chrome, output, url, secret):
    page = await fixture_page(chrome)
    tag = "before" if BEFORE else "after"
    facts = {}
    async with connect(page["webSocketDebuggerUrl"], max_size=32 * 1024 * 1024) as connection:
        browser = fixture.Browser(connection)
        browser.output = output
        await browser.call("Runtime.enable")
        await browser.call("Network.enable")
        await browser.call("Network.setExtraHTTPHeaders", headers={"Authorization": f"Bearer {secret}"})
        for name, (width, height, mobile) in {"desktop": (1440, 1000, False), "phone": (390, 844, True)}.items():
            await size(browser, width, height, mobile)
            await load(browser, url)
            # Item 1: Ratchet's task rows.
            await open_ratchet(browser)
            await browser.wait(f"{PANE}?.querySelector('.operator-tasks .task-title')")
            await asyncio.sleep(.6)
            await browser.shot(output, f"1-tasks-{name}-{tag}")
            facts[f"tasks-{name}"] = await browser.evaluate(
                f"[...{PANE}.querySelectorAll('.operator-tasks .task-row')].map(r => ({{"
                "height: Math.round(r.getBoundingClientRect().height),"
                "title: Math.round(r.querySelector('.task-title').getBoundingClientRect().width)}))")
            # Item 3: the long message in the run's conversation.
            await load(browser, url)
            await open_run(browser, mobile)
            await browser.click_element(TAB.format(json.dumps("lmer")))
            await browser.wait(TAB.format(json.dumps("conversation")))
            await browser.click_element(TAB.format(json.dumps("conversation")))
            # Before the fix only the tail is served, after it the opening is drawn.
            await browser.wait(f"document.querySelector('main .turn') && {LONG_TURN}")
            await asyncio.sleep(.8)
            await browser.evaluate(f"{LONG_TURN}.scrollIntoView({{block: 'start'}})")
            await asyncio.sleep(.6)
            await browser.shot(output, f"3-long-message-{name}-{tag}")
            facts[f"long-{name}"] = await browser.evaluate(
                f"(() => {{ const t = {LONG_TURN}; return {{opening: t.textContent.includes('Spec for approval: the opening'),"
                " conclusion: t.textContent.includes('The conclusion at the end'),"
                " notice: /trimmed|was cut/.test(t.textContent), toggle: t.querySelector('.long-toggle')?.textContent.trim() || null,"
                " height: Math.round(t.getBoundingClientRect().height)}; })()")
            # Item 6: mermaid in the viewer, light then dark.
            for theme in ("light", "dark"):
                await load(browser, url, theme=theme)
                await open_run(browser, mobile)
                await browser.click_element(CARD.format(json.dumps("open spec-for-approval.md")))
                await browser.wait(f"{VIEWER}?.querySelector('.viewer-markdown h1')")
                await asyncio.sleep(2.0)
                await browser.shot(output, f"6-mermaid-{name}-{theme}-{tag}")
                facts[f"mermaid-{name}-{theme}"] = await browser.evaluate(
                    f"({{svg: {VIEWER}.querySelectorAll('.viewer-markdown .mermaid-chart img').length,"
                    f" fallback: {VIEWER}.textContent.includes('this is not -> valid'),"
                    f" stamp: {VIEWER}.querySelector('.viewer-markdown').textContent.includes('spec-for-approval spec=')}})")
                await close_viewer(browser, mobile)
        # Item 5: the centre band, and a narrow window with the band off.
        for label, (width, height, narrow, chat) in {
            "band": (1690, 1000, True, True), "chat-open": (1440, 1000, False, True),
        }.items():
            await size(browser, width, height, False)
            await load(browser, url, narrow=narrow)
            await open_run(browser, False)
            if chat:
                await open_ratchet(browser)
            await browser.click_element(CARD.format(json.dumps("open interview-754.md")))
            await browser.wait(f"{VIEWER}?.querySelector('.viewer-markdown h1')")
            await asyncio.sleep(1.0)
            await browser.shot(output, f"5-viewer-{label}-{tag}")
            facts[f"viewer-{label}"] = await browser.evaluate(
                f"(() => {{ const v = {VIEWER}.getBoundingClientRect(); const pane = {PANE};"
                " const right = pane ? Math.min(v.right, pane.getBoundingClientRect().left) : Math.min(v.right, innerWidth);"
                " const body = document.querySelector('.document-viewer .viewer-body');"
                " return {visible: Math.round(right - Math.max(v.left, 0)), viewer: Math.round(v.width),"
                " overflow: body.scrollWidth > body.clientWidth + 1}; })()")
        if not BEFORE:
            # A chart naming another origin's image: the request is refused.
            await size(browser, 1440, 1000, False)
            await load(browser, url)
            await browser.evaluate(
                "window.lmerRefused = [], document.addEventListener('securitypolicyviolation',"
                " (event) => window.lmerRefused.push(event.blockedURI))")
            await open_run(browser, False)
            await browser.click_element(CARD.format(json.dumps("open fetching-chart.md")))
            await browser.wait(f"{VIEWER}?.querySelector('.mermaid-chart img, .mermaid-note')")
            await asyncio.sleep(1.0)
            facts["image-node"] = await browser.evaluate(
                f"({{refused: window.lmerRefused, chart: !!{VIEWER}.querySelector('.mermaid-chart img')}})")
            assert "http://elsewhere.invalid/pixel.png" in facts["image-node"]["refused"], facts["image-node"]
            await close_viewer(browser, False)
        # Item 4 last: every document hidden, so the strip has nothing to show.
        for name, (width, height, mobile) in {"desktop": (1440, 1000, False), "phone": (390, 844, True)}.items():
            await size(browser, width, height, mobile)
            await load(browser, url)
            listing = await browser.evaluate(
                f"fetch('/api/sessions/{SESSION}/documents', {{headers: {{Authorization: 'Bearer {secret}'}}}}).then(r => r.json())")
            for row in listing["documents"]:
                await browser.evaluate(
                    f"fetch('/api/sessions/{SESSION}/documents/{row['name']}/marks', {{method: 'POST',"
                    f" headers: {{Authorization: 'Bearer {secret}', 'Content-Type': 'application/json'}},"
                    f" body: JSON.stringify({{hidden: {json.dumps(row['version'])}}})}}).then(r => r.status)")
            await open_run(browser, mobile)
            await asyncio.sleep(1.0)
            await browser.shot(output, f"4-strip-all-hidden-{name}-{tag}")
            facts[f"strip-{name}"] = await browser.evaluate("!!document.querySelector('main .document-strip')")
        assert not browser.errors, browser.errors
    (output / f"browser-results-{tag}.json").write_text(json.dumps({
        "before": BEFORE, "facts": facts,
        "limits": "Real Chromium and HTTP routes, fixture run and upload store; no live daemon.",
    }, indent=2) + "\n")
    (output / "browser-results.json").write_text((output / f"browser-results-{tag}.json").read_text())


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
