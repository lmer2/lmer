// Issue #702: what the viewer does with each type the daemon serves. The type
// comes from the response, never from the file name alone.
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import DocumentViewer from '../src/components/DocumentViewer.vue'
import { readFileAt } from '../src/api.js'
import { SIDE_BY_SIDE_PX, closeDocument, closeDocumentsFrom, openDocument, runDocumentLayout, viewer } from '../src/documentViewer.js'
import { RENDER, mountPane } from './mount.js'

// jsdom cannot lay out an SVG, so mermaid itself is stood in for; the real
// rendering is checked in Chromium by web/tests/browser/small_followups.py.
const mermaid = vi.hoisted(() => ({ initialize: vi.fn(), render: vi.fn() }))
vi.mock('mermaid', () => ({ default: mermaid }))

vi.mock('../src/api.js', () => ({
  readFileAt: vi.fn(),
  sessionDocumentUrl: (session, name) => `api/sessions/${session}/documents/${name}`,
  sessionUploadUrl: (session, name) => `api/sessions/${session}/uploads/${name}`,
}))

let wrapper

beforeEach(() => {
  vi.clearAllMocks()
  closeDocument()
  URL.createObjectURL = vi.fn(() => 'blob:fixture')
  URL.revokeObjectURL = vi.fn()
})

afterEach(() => {
  wrapper?.unmount()
  closeDocument()
  document.body.innerHTML = ''
})

function served(type, body) {
  const bytes = typeof body === 'string' ? new TextEncoder().encode(body) : body
  readFileAt.mockResolvedValue({ type, bytes: bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength) })
}

function doc(name, extra = {}) {
  return {
    session: 's-1', name, bytes: 100, changed: '2026-11-25T17:58:00Z', kind: null,
    url: `api/sessions/s-1/documents/${name}`, from: 'offer', ...extra,
  }
}

async function show(entry, props = {}) {
  wrapper = mountPane(DocumentViewer, { layout: 'side', ...props })
  openDocument(entry)
  await flushPromises()
  await vi.dynamicImportSettled()
  await flushPromises()
}

function body() {
  return document.querySelector('.viewer-body')
}

it('markdown is rendered, and its source is one switch away', async () => {
  served('text/plain; charset=utf-8', '# Spec\n\n<script>alert(1)</script>\n')
  await show(doc('spec.md'))
  await vi.waitFor(() => expect(body().querySelector('h1')?.textContent).toBe('Spec'), RENDER)
  expect(body().querySelector('script')).toBeNull()
  expect(document.querySelector('.viewer-meta').textContent).toContain('markdown')
  const source = [...document.querySelectorAll('.viewer-toggle button')].find((button) => button.textContent.includes('source'))
  source.click()
  await flushPromises()
  expect(body().querySelector('pre.viewer-plain').textContent).toContain('# Spec')
})

it('code is one highlighted block with line numbers', async () => {
  served('text/plain; charset=utf-8', 'def f():\n    return 1\n')
  await show(doc('tool.py'))
  await vi.waitFor(() => expect(body().querySelector('.hljs-keyword')).not.toBeNull(), RENDER)
  expect(body().querySelector('.viewer-gutter').textContent).toBe('1\n2')
  expect(body().querySelectorAll('pre code').length).toBe(1)
})

it('plain text is shown as text', async () => {
  served('text/plain; charset=utf-8', 'just <b>notes</b>')
  await show(doc('notes.txt'))
  expect(body().querySelector('pre.viewer-plain').textContent).toBe('just <b>notes</b>')
  expect(body().querySelector('b')).toBeNull()
})

it('an image is shown from a blob, typed by the daemon', async () => {
  served('image/png', new Uint8Array([0x89, 0x50, 0x4e, 0x47]))
  await show(doc('shot.png'))
  expect(body().querySelector('img.viewer-image').getAttribute('src')).toBe('blob:fixture')
})

it('a markdown name holding binary is a download, not a render', async () => {
  served('application/octet-stream', new Uint8Array([0, 1, 2, 3]))
  await show(doc('spec.md'))
  expect(body().textContent).toContain('not text or an image')
  expect(body().querySelector('.markdown')).toBeNull()
})

it('text the daemon calls plain but which carries control bytes is not shown', async () => {
  served('text/plain; charset=utf-8', 'abc\u0001def')
  await show(doc('upload.txt', { from: 'attachment' }))
  expect(body().textContent).toContain('not text or an image')
})

it('text over the limit is not drawn', async () => {
  served('text/plain; charset=utf-8', '#'.repeat(3 * 1024 * 1024))
  await show(doc('big.md', { bytes: 3 * 1024 * 1024 }))
  expect(body().textContent).toContain('too large to show')
  expect(body().querySelector('.markdown')).toBeNull()
})

it('the text limit does not apply to an image', async () => {
  served('image/png', new Uint8Array([0x89, 0x50, 0x4e, 0x47]))
  await show(doc('screenshot.png', { bytes: 3 * 1024 * 1024 }))
  expect(body().querySelector('img.viewer-image').getAttribute('src')).toBe('blob:fixture')
})

it('a code file with many short backtick runs still renders', async () => {
  // More runs than a spread passes as arguments; the fence must still be built.
  served('text/plain; charset=utf-8', '`x '.repeat(150000))
  await show(doc('change.diff'))
  await vi.waitFor(() => expect(body().querySelectorAll('pre code').length).toBe(1), RENDER)
  expect(body().querySelector('pre code').textContent.length).toBeGreaterThanOrEqual(450000 - 1)
})

it('a document withdrawn since the listing says so', async () => {
  readFileAt.mockRejectedValue(Object.assign(new Error('no longer offered'), { status: 404 }))
  await show(doc('spec.md'))
  expect(body().textContent).toContain('no longer offered')
})

it('there is no length cap below the size limit', async () => {
  const long = `# Long\n\n${'word '.repeat(5000)}\n\nTHE END\n`
  served('text/plain; charset=utf-8', long)
  await show(doc('long.md', { bytes: long.length }))
  await vi.waitFor(() => expect(body().textContent).toContain('THE END'), RENDER)
})

it('close clears the document; on a phone the back gesture does', async () => {
  served('text/plain; charset=utf-8', 'x')
  await show(doc('a.txt'))
  document.querySelector('[aria-label="close the document"]').click()
  await flushPromises()
  expect(viewer.doc).toBeNull()

  wrapper.unmount()
  const back = vi.spyOn(history, 'back').mockImplementation(() => window.dispatchEvent(new PopStateEvent('popstate')))
  const push = vi.spyOn(history, 'pushState')
  await show(doc('a.txt'), { layout: 'screen' })
  expect(push).toHaveBeenCalledTimes(1)
  window.dispatchEvent(new PopStateEvent('popstate'))
  await flushPromises()
  expect(viewer.doc).toBeNull()
  back.mockRestore()
  push.mockRestore()
})

// Issue 769: one viewer for every source, so it says where the document came from.
it('the viewer names its source, whichever opened it', async () => {
  served('text/plain; charset=utf-8', 'x')
  await show(doc('a.txt', { source: 'assistant', owner: 'Ratchet' }))
  expect(document.querySelector('.viewer-meta').textContent).toMatch(/^\s*from Ratchet · text/)
  openDocument(doc('b.txt', { source: 'run', owner: 'alpha-question' }))
  await flushPromises()
  expect(document.querySelector('.viewer-source').textContent).toBe('from alpha-question')
  openDocument(doc('c.txt'))
  await flushPromises()
  expect(document.querySelector('.viewer-source')).toBeNull()
})

it('closing documents from one source leaves another source\'s open', () => {
  openDocument(doc('a.txt', { source: 'run' }))
  closeDocumentsFrom('assistant')
  expect(viewer.doc?.name).toBe('a.txt')
  openDocument(doc('b.txt', { source: 'assistant', workspace: 'alpha' }))
  closeDocumentsFrom('assistant', 'beta')
  expect(viewer.doc?.name).toBe('b.txt')
  closeDocumentsFrom('assistant', 'alpha')
  expect(viewer.doc).toBeNull()
})

it('a phone viewer unmounted while open gives its history entry back', async () => {
  served('text/plain; charset=utf-8', 'x')
  const back = vi.spyOn(history, 'back').mockImplementation(() => {})
  await show(doc('a.txt'), { layout: 'screen' })
  wrapper.unmount()
  wrapper = null
  expect(back).toHaveBeenCalledTimes(1)
  back.mockRestore()
})

// Issue 724 item 5: the run keeps 420px and the viewer 480px side by side; any
// narrower — the centre band, or Ratchet's drawer beside a desktop window — and
// the document takes the run view's place. The width is measured, so a narrow
// window and the band toggle land in the same place.
it('a document sits beside the content only where both fit, else in its place', () => {
  expect(runDocumentLayout({ open: false, mobile: false, width: 2000 })).toBe(null)
  expect(runDocumentLayout({ open: true, mobile: true, width: 2000 })).toBe('screen')
  expect(runDocumentLayout({ open: true, mobile: false, width: SIDE_BY_SIDE_PX })).toBe('side')
  expect(runDocumentLayout({ open: true, mobile: false, width: 620 })).toBe('in-place')
  expect(runDocumentLayout({ open: true, mobile: false, width: 440 })).toBe('in-place')
  expect(SIDE_BY_SIDE_PX).toBe(420 + 480)
})

// Issue 724 item 6: mermaid blocks are charts in the rendered view, text in the
// source view, and a block that fails keeps its source with a note.
const CHARTS = [
  '# Flow', '', '```mermaid', 'flowchart LR', '  a --> b', '```', '',
  '```mermaid', 'not a chart ((', '```', '', '```python', 'print(1)', '```',
].join('\n')

it('mermaid blocks are drawn as chart images; one that fails keeps its source', async () => {
  mermaid.render.mockImplementation(async (id, source) => {
    if (source.includes('((')) throw new Error('Parse error on line 1:\nmore detail')
    return { svg: `<svg id="${id}" viewBox="0 0 640 120"><style>#${id} .node{fill:red}</style><g class="node"></g></svg>` }
  })
  served('text/plain; charset=utf-8', CHARTS)
  await show(doc('spec.md'))
  await vi.waitFor(() => expect(document.querySelectorAll('.mermaid-chart img')).toHaveLength(1), RENDER)
  const image = document.querySelector('.mermaid-chart img')
  expect(image.getAttribute('src')).toMatch(/^data:image\/svg\+xml;charset=utf-8,/)
  expect(decodeURIComponent(image.getAttribute('src'))).toContain('<g class="node">')
  expect(image.getAttribute('width')).toBe('640')
  const note = document.querySelector('.mermaid-note')
  expect(note.textContent).toBe('This chart could not be drawn, so its source is shown: Parse error on line 1:')
  expect(note.previousElementSibling.textContent).toContain('not a chart ((')
  expect(document.querySelector('.viewer-markdown').textContent).toContain('print(1)')
  expect(mermaid.initialize).toHaveBeenCalledWith(expect.objectContaining({
    securityLevel: 'strict', theme: 'default', htmlLabels: false,
    secure: expect.arrayContaining(['themeCSS', 'theme', 'securityLevel']),
  }))
  const source = [...document.querySelectorAll('.viewer-toggle button')].find((button) => button.textContent.includes('source'))
  source.click()
  await flushPromises()
  expect(document.querySelector('.mermaid-chart')).toBeNull()
  expect(document.querySelector('.viewer-plain').textContent).toContain('flowchart LR')
})

it('a document with no mermaid block never loads the package', async () => {
  served('text/plain; charset=utf-8', '# Plain\n\n```python\nprint(1)\n```\n')
  await show(doc('plain.md'))
  await vi.waitFor(() => expect(document.querySelector('.viewer-markdown pre')).not.toBeNull(), RENDER)
  expect(mermaid.initialize).not.toHaveBeenCalled()
  expect(mermaid.render).not.toHaveBeenCalled()
})

it('the source view keeps the HTML comments the rendered view leaves out', async () => {
  served('text/plain; charset=utf-8', '<!-- stamp spec=abc -->\n# Spec\n')
  await show(doc('spec.md'))
  await vi.waitFor(() => expect(document.querySelector('.viewer-markdown h1')).not.toBeNull(), RENDER)
  expect(document.querySelector('.viewer-markdown').textContent).not.toContain('stamp spec=abc')
  ;[...document.querySelectorAll('.viewer-toggle button')].find((button) => button.textContent.includes('source')).click()
  await flushPromises()
  expect(document.querySelector('.viewer-plain').textContent).toContain('<!-- stamp spec=abc -->')
})
