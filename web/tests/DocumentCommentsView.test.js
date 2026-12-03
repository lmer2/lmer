// Issue 770: comments in the document viewer. Selecting text, tapping a block
// (touch), commenting on the whole document, the tray, Send, and a document
// offered again while comments are pending.
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import DocumentViewer from '../src/components/DocumentViewer.vue'
import { readFileAt, sendSessionInput, uploadSessionFile } from '../src/api.js'
import { addComment, draftFor, forgetLoadedDrafts, removeComment } from '../src/documentComments.js'
import { closeDocument, noteDocumentVersion, openDocument, viewer } from '../src/documentViewer.js'
import { RENDER, mountPane } from './mount.js'

vi.mock('../src/api.js', () => ({
  readFileAt: vi.fn(),
  answerRun: vi.fn(),
  sendSessionInput: vi.fn(),
  uploadSessionFile: vi.fn(),
  sessionDocumentUrl: (session, name) => `api/sessions/${session}/documents/${name}`,
  sessionUploadUrl: (session, name) => `api/sessions/${session}/uploads/${name}`,
}))

const SOURCE = [
  '# Spec', '', '## 2 Approach', '', 'The viewer sits beside', 'the run view.', '',
  '- one', '- [two](https://example.org)', '', 'Last words.',
].join('\n')

const CONTEXT = {
  source: 'run', key: 'run:h/p/alpha', owner: 'alpha', workspace: 'alpha',
  delivery: () => ({ target: 's-live', live: true, run: null }),
}

let wrapper

function entry(extra = {}) {
  return {
    session: 's-old', name: 'spec.md', bytes: 100, changed: null, kind: 'markdown', version: 'v1',
    url: 'api/sessions/s-old/documents/spec.md', from: 'offer', ...CONTEXT, ...extra,
  }
}

function served(text) {
  const bytes = new TextEncoder().encode(text)
  readFileAt.mockResolvedValue({ type: 'text/plain; charset=utf-8', bytes: bytes.buffer })
}

async function show(doc = entry(), props = {}) {
  wrapper = mountPane(DocumentViewer, { layout: 'side', ...props })
  openDocument(doc)
  await vi.waitFor(async () => {
    await flushPromises()
    await vi.dynamicImportSettled()
    expect(document.querySelector('.viewer-body h1, .viewer-body pre')).not.toBeNull()
  }, RENDER)
  await flushPromises()
}

const q = (selector) => document.querySelector(selector)
const button = (text) => [...document.querySelectorAll('.document-viewer button')].find((each) => each.textContent.trim() === text)

async function write(words) {
  const area = q('.comment-editor textarea')
  area.value = words
  area.dispatchEvent(new Event('input'))
  await flushPromises()
  button('Save').click()
  await flushPromises()
}

function textNode(element, includes) {
  const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT)
  for (let node = walker.nextNode(); node; node = walker.nextNode()) if (node.textContent.includes(includes)) return node
  throw new Error(`no text node with ${includes}`)
}

async function selectText(node, start, end) {
  const range = document.createRange()
  range.setStart(node, start)
  range.setEnd(node, end)
  const selection = document.getSelection()
  selection.removeAllRanges()
  selection.addRange(range)
  document.dispatchEvent(new Event('selectionchange'))
  await flushPromises()
}

function tap(element) {
  const event = new Event('pointerup', { bubbles: true })
  Object.defineProperty(event, 'pointerType', { value: 'touch' })
  element.dispatchEvent(event)
}

beforeEach(() => {
  vi.clearAllMocks()
  window.localStorage.clear()
  forgetLoadedDrafts()
  closeDocument()
  served(SOURCE)
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = null
  closeDocument()
  document.getSelection()?.removeAllRanges()
  document.body.innerHTML = ''
})

it('only an offered text document takes comments', async () => {
  await show()
  expect(q('[aria-label="comment on document"]')).not.toBeNull()
  wrapper.unmount()
  await show(entry({ from: 'attachment', name: 'notes.md' }))
  expect(q('[aria-label="comment on document"]')).toBeNull()
  wrapper.unmount()
  readFileAt.mockResolvedValue({ type: 'image/png', bytes: new Uint8Array([137, 80]).buffer })
  URL.createObjectURL = vi.fn(() => 'blob:x')
  URL.revokeObjectURL = vi.fn()
  wrapper = mountPane(DocumentViewer, { layout: 'side' })
  openDocument(entry({ name: 'shot.png' }))
  await vi.waitFor(async () => { await flushPromises(); expect(q('.viewer-image')).not.toBeNull() }, RENDER)
  expect(q('[aria-label="comment on document"]')).toBeNull()
})

it('a comment on the whole document is pending in the tray and kept on this device', async () => {
  await show()
  expect(q('.comment-tray')).toBeNull()
  q('[aria-label="comment on document"]').click()
  await flushPromises()
  expect(q('.comment-editor').textContent).toContain('on the whole document')
  await write('Looks right overall.')
  expect(q('.comment-tray .tray-count').textContent).toBe('1 pending comment')
  expect(q('.comment-tray .tray-place').textContent).toContain('whole document')
  expect(JSON.parse(window.localStorage.getItem('lmer.documentComments'))['run:h/p/alpha\u0000spec.md'].comments[0].text)
    .toBe('Looks right overall.')
})

it('selecting rendered text offers Comment, and the comment carries its heading and lines', async () => {
  await show()
  const node = textNode(q('.viewer-markdown'), 'The viewer')
  await selectText(node, 4, 10)
  expect(button('Comment')).toBeDefined()
  button('Comment').click()
  await flushPromises()
  expect(q('.comment-editor .editor-quote').textContent).toContain('viewer')
  await write('Why beside?')
  expect(q('.comment-tray .tray-place').textContent).toContain('§ 2 Approach · lines 5-6 · “viewer”')
  expect(q('.comment-tray .tray-text').textContent).toBe('Why beside?')
  // A marker for it at its block.
  expect(q('.comment-marker').textContent).toBe('1')
})

it('in the source view the lines are counted exactly', async () => {
  await show()
  button('source').click()
  await flushPromises()
  const node = q('.viewer-plain').firstChild
  await selectText(node, SOURCE.indexOf('the run'), SOURCE.indexOf('the run') + 7)
  button('Comment').click()
  await flushPromises()
  await write('Which view?')
  expect(q('.comment-tray .tray-place').textContent).toContain('§ 2 Approach · line 6 · “the run”')
})

it('a tap on a block shows a chip first; the chip opens the editor; a link keeps its tap', async () => {
  await show()
  const items = document.querySelectorAll('.viewer-markdown li')
  tap(items[0])
  await flushPromises()
  expect(items[0].classList.contains('comment-target')).toBe(true)
  expect(q('.comment-editor')).toBeNull()
  q('.comment-chip').click()
  await flushPromises()
  expect(q('.comment-editor .editor-quote').textContent).toContain('one')
  await write('Rename.')
  expect(q('.comment-tray .tray-place').textContent).toContain('§ 2 Approach · line 8 · “one”')
  expect(items[0].classList.contains('comment-target')).toBe(false)

  tap(items[1].querySelector('a'))
  await flushPromises()
  expect(q('.comment-chip')).toBeNull()
  // A mouse click is not a tap.
  items[1].dispatchEvent(Object.assign(new Event('pointerup', { bubbles: true }), {}))
  await flushPromises()
  expect(q('.comment-chip')).toBeNull()
})

it('pending comments are edited and deleted from the tray', async () => {
  addComment(entry(), { whole: true }, 'First.')
  addComment(entry(), { quote: 'Last words.', startLine: 11, endLine: 11, heading: '2 Approach' }, 'Second.')
  await show()
  expect([...document.querySelectorAll('.tray-text')].map((each) => each.textContent)).toEqual(['Second.', 'First.'])
  q('[aria-label="edit comment 1"]').click()
  await flushPromises()
  expect(q('.comment-editor textarea').value).toBe('Second.')
  await write('Second, edited.')
  expect(q('.tray-text').textContent).toBe('Second, edited.')
  q('[aria-label="delete comment 1"]').click()
  await flushPromises()
  expect([...document.querySelectorAll('.tray-text')].map((each) => each.textContent)).toEqual(['First.'])
})

it('Escape closes the editor, not the document', async () => {
  await show()
  q('[aria-label="comment on document"]').click()
  await flushPromises()
  window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
  await flushPromises()
  expect(q('.comment-editor')).toBeNull()
  expect(viewer.doc).not.toBeNull()
})

it('Send delivers one message to the live session and clears the draft', async () => {
  addComment(entry(), { whole: true }, 'Ship it.')
  uploadSessionFile.mockResolvedValue({ reference: '[lmer upload] /home/developer/.lmer-uploads/x-comments-spec.md.txt (txt, 80 B)' })
  sendSessionInput.mockResolvedValue({ ok: true })
  await show()
  button('Send').click()
  await vi.waitFor(async () => {
    await flushPromises()
    expect(q('.comment-tray')).toBeNull()
  }, RENDER)
  expect(sendSessionInput).toHaveBeenCalledTimes(1)
  expect(sendSessionInput.mock.calls[0][0]).toBe('s-live')
  expect(q('.viewer-sent').textContent).toBe('Sent to alpha.')
  expect(draftFor(entry())).toBeNull()
})

it('a failed send keeps the comments and says why', async () => {
  addComment(entry(), { whole: true }, 'Ship it.')
  uploadSessionFile.mockRejectedValue(Object.assign(new Error('the session ended'), { status: 410 }))
  await show()
  button('Send').click()
  await vi.waitFor(async () => {
    await flushPromises()
    expect(q('.comment-tray').textContent).toContain('Not sent: the session ended')
  }, RENDER)
  expect(draftFor(entry()).comments).toHaveLength(1)
})

it('with nowhere to send, Send is off and says why; a stopped run gets the answer label', async () => {
  const idle = entry({ delivery: () => ({ target: null, live: false, run: null }) })
  addComment(idle, { whole: true }, 'x')
  await show(idle)
  expect(button('Send').disabled).toBe(true)
  expect(q('.comment-tray').textContent).toContain('Cannot send: this run has no live session to send to.')
  wrapper.unmount()
  await show(entry({ delivery: () => ({ target: null, live: false, run: { slug: 'alpha' } }) }))
  expect(button('Send as the answer to its question').disabled).toBe(false)
})

it('offered again while comments are pending: told, and the comments are kept', async () => {
  addComment(entry(), { whole: true }, 'Kept.')
  await show()
  noteDocumentVersion({ session: 's-live', name: 'spec.md', version: 'v2', changed: null }, CONTEXT)
  await flushPromises()
  expect(q('.viewer-changed').textContent).toContain('spec.md was offered again since you commented.')
  expect(viewer.doc.version).toBe('v1')
  button('Show the new version').click()
  await flushPromises()
  expect(viewer.doc.version).toBe('v2')
  expect(viewer.doc.session).toBe('s-live')
  expect(q('.viewer-changed')).toBeNull()
  expect(draftFor(viewer.doc)).toMatchObject({ version: 'v2' })
  expect(draftFor(viewer.doc).comments).toHaveLength(1)
})

it('offered again with nothing pending: the new version is shown, marked updated', async () => {
  await show()
  noteDocumentVersion({ session: 's-live', name: 'spec.md', version: 'v2', changed: null }, CONTEXT)
  await flushPromises()
  expect(viewer.doc.version).toBe('v2')
  expect(q('.viewer-meta').textContent).toContain('updated')
  expect(q('.viewer-changed')).toBeNull()
  // Another context's row of the same name is not this document.
  noteDocumentVersion({ session: 's-x', name: 'spec.md', version: 'v3' }, { ...CONTEXT, key: 'run:h/p/beta' })
  expect(viewer.newer).toBeNull()
})

it('opening a document whose draft was written for an older version says so', async () => {
  addComment(entry(), { whole: true }, 'On v1.')
  await show(entry({ version: 'v2' }))
  expect(q('.viewer-changed').textContent).toContain('offered again since you commented')
  button('Keep them on this version').click()
  await flushPromises()
  expect(q('.viewer-changed')).toBeNull()
  expect(draftFor(viewer.doc).version).toBe('v2')
})

it('on a phone the tray is a bar that expands into the list', async () => {
  addComment(entry(), { whole: true }, 'Phone comment.')
  const back = vi.spyOn(history, 'back').mockImplementation(() => {})
  await show(entry(), { layout: 'screen' })
  expect(q('.comment-tray .tray-count').textContent).toBe('1 comment')
  expect(q('.tray-list')).toBeNull()
  expect(button('Send')).toBeDefined()
  q('[aria-label="show the pending comments"]').click()
  await flushPromises()
  expect(q('.tray-text').textContent).toBe('Phone comment.')
  wrapper.unmount()
  wrapper = null
  back.mockRestore()
})

// --- review of !529 ------------------------------------------------------------

it('a re-offer while the first comment is being typed keeps the words and asks', async () => {
  await show()
  q('[aria-label="comment on document"]').click()
  await flushPromises()
  const area = q('.comment-editor textarea')
  area.value = 'Half a thought'
  area.dispatchEvent(new Event('input'))
  await flushPromises()
  noteDocumentVersion({ session: 's-live', name: 'spec.md', version: 'v2', changed: null }, CONTEXT)
  await flushPromises()
  expect(viewer.doc.version).toBe('v1')
  expect(q('.comment-editor textarea').value).toBe('Half a thought')
  expect(q('.viewer-changed').textContent).toContain('offered again')
  // Showing the new version keeps the editor and its words.
  button('Show the new version').click()
  await flushPromises()
  expect(viewer.doc.version).toBe('v2')
  expect(q('.comment-editor textarea').value).toBe('Half a thought')
  await write('Half a thought, finished.')
  expect(draftFor(viewer.doc)).toMatchObject({ version: 'v2' })
})

it('cancelling an empty editor lets a waiting new version in', async () => {
  await show()
  q('[aria-label="comment on document"]').click()
  await flushPromises()
  const area = q('.comment-editor textarea')
  area.value = 'x'
  area.dispatchEvent(new Event('input'))
  await flushPromises()
  noteDocumentVersion({ session: 's-live', name: 'spec.md', version: 'v2', changed: null }, CONTEXT)
  await flushPromises()
  expect(viewer.doc.version).toBe('v1')
  button('Cancel').click()
  await flushPromises()
  expect(viewer.doc.version).toBe('v2')
  expect(q('.viewer-meta').textContent).toContain('updated')
})

it('a comment whose quote is gone gets no marker or bar, only its tray line', async () => {
  // Line 11 now reads "Last words.": the quoted text was rewritten.
  addComment(entry(), { quote: 'Final remarks', startLine: 11, endLine: 11, heading: '2 Approach', block: 'selection' }, 'Stale.')
  addComment(entry(), { quote: 'Last words', startLine: 11, endLine: 11, heading: '2 Approach', block: 'selection' }, 'Found.')
  await show()
  await vi.waitFor(() => expect(document.querySelectorAll('.comment-marker')).toHaveLength(1), RENDER)
  expect(q('.comment-marker').textContent).toBe('2')
  expect([...document.querySelectorAll('.tray-text')].map((each) => each.textContent)).toEqual(['Stale.', 'Found.'])
  // Without the Custom Highlight API (jsdom) the block bar marks the found one only.
  expect(document.querySelectorAll('.commented-block')).toHaveLength(1)
  wrapper.unmount()

  addComment(entry({ name: 'gone.md' }), { quote: 'Final remarks', startLine: 11, endLine: 11, block: 'selection' }, 'Stale.')
  await show(entry({ name: 'gone.md' }))
  await flushPromises()
  expect(q('.comment-marker')).toBeNull()
  expect(q('.commented-block')).toBeNull()
})

it('a moved run waiting on a question: Send is off and says to confirm the project first', async () => {
  const moved = entry({ delivery: () => ({ target: null, live: false, run: { slug: 'alpha', confirm_project: true } }) })
  addComment(moved, { whole: true }, 'x')
  await show(moved)
  expect(button('Send as the answer to its question').disabled).toBe(true)
  expect(q('.comment-tray').textContent).toContain('this run moved; confirm its project in the answer box first')
})

// --- review of !529, round 2 ---------------------------------------------------

it('an edit to a comment that was sent meanwhile keeps the words and offers a new comment', async () => {
  const id = addComment(entry(), { whole: true }, 'Original.')
  await show()
  q('[aria-label="edit comment 1"]').click()
  await flushPromises()
  const area = q('.comment-editor textarea')
  area.value = 'Changed my mind.'
  area.dispatchEvent(new Event('input'))
  await flushPromises()
  // Sent here or by another tab while the editor was open.
  removeComment(entry(), id)
  await flushPromises()
  button('Save').click()
  await flushPromises()
  expect(q('.comment-editor textarea').value).toBe('Changed my mind.')
  expect(q('.editor-gone').textContent).toContain('already sent or removed')
  button('Save as a new comment').click()
  await flushPromises()
  expect(q('.comment-editor')).toBeNull()
  expect(draftFor(entry()).comments.map((comment) => comment.text)).toEqual(['Changed my mind.'])
})

it('a selection across two blocks keeps its marker on an unchanged document', async () => {
  await show()
  const one = textNode(q('.viewer-markdown'), 'one')
  const last = textNode(q('.viewer-markdown'), 'Last words')
  const range = document.createRange()
  range.setStart(one, 0)
  range.setEnd(last, 4)
  document.getSelection().removeAllRanges()
  document.getSelection().addRange(range)
  document.dispatchEvent(new Event('selectionchange'))
  await flushPromises()
  button('Comment').click()
  await flushPromises()
  await write('Spans the list and the paragraph.')
  expect(q('.comment-tray .tray-place').textContent).toContain('lines 8-11')
  await vi.waitFor(() => expect(document.querySelectorAll('.comment-marker')).toHaveLength(1), RENDER)
})

it('a comment made in the source view on marked-up text keeps its marker in the rendered view', async () => {
  addComment(entry(), { quote: '- [two](https://example.org)', startLine: 9, endLine: 9, heading: '2 Approach', block: 'selection' }, 'Link?')
  await show()
  await vi.waitFor(() => expect(document.querySelectorAll('.comment-marker')).toHaveLength(1), RENDER)
})

// --- review of !529, round 3 ---------------------------------------------------

it('a rewritten quote whose words appear further on gets no marker or bar', async () => {
  // Made on the list (lines 8-9); "Last words" is only on line 11 now.
  addComment(entry(), { quote: 'Last words', startLine: 8, endLine: 9, heading: '2 Approach', block: 'selection' }, 'Gone.')
  await show()
  await flushPromises()
  await new Promise((resolve) => setTimeout(resolve, 50))
  expect(q('.comment-tray .tray-text').textContent).toBe('Gone.')
  expect(q('.comment-marker')).toBeNull()
  expect(q('.commented-block')).toBeNull()
})
