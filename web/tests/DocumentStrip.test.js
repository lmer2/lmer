// Issue #702: the strip of documents a run offers, mounted against a mocked API.
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import DocumentStrip from '../src/components/DocumentStrip.vue'
import stripSource from '../src/components/DocumentStrip.vue?raw'
import { fetchSessionDocuments, markSessionDocument } from '../src/api.js'
import { closeDocument, viewer } from '../src/documentViewer.js'
import { mountPane } from './mount.js'

vi.mock('../src/api.js', () => ({
  fetchSessionDocuments: vi.fn(),
  markSessionDocument: vi.fn(),
  sessionDocumentUrl: (session, name) => `api/sessions/${session}/documents/${name}`,
  sessionUploadUrl: (session, name) => `api/sessions/${session}/uploads/${name}`,
}))

const NOW = Date.parse('2026-11-25T18:00:00Z')

function row(name, extra = {}) {
  return {
    session: 's-1', name, bytes: 10, changed: '2026-11-25T17:58:00Z', version: `10-${name.length}`,
    kind: name.endsWith('.md') ? 'markdown' : 'code', seen: false, hidden: false, ...extra,
  }
}

let wrapper

beforeEach(() => {
  vi.clearAllMocks()
  closeDocument()
  markSessionDocument.mockResolvedValue({})
})

afterEach(() => {
  wrapper?.unmount()
  document.body.innerHTML = ''
})

async function mountStrip(listing, props = {}) {
  fetchSessionDocuments.mockResolvedValue({ hidden: [], hidden_count: 0, ...listing })
  wrapper = mountPane(DocumentStrip, { sessionId: 's-1', now: NOW, ...props })
  await flushPromises()
  return wrapper
}

function cards() {
  return [...document.querySelectorAll('.doc-card')]
}

it('a run that offers nothing shows nothing at all', async () => {
  await mountStrip({ documents: [] })
  expect(document.querySelector('.document-strip')).toBeNull()
})

it('shows each document with its name, its age and whether it is new', async () => {
  await mountStrip({ documents: [row('spec.md'), row('tool.py', { seen: true })] })
  expect(cards().map((card) => card.querySelector('.doc-name').textContent.trim())).toEqual(['spec.md', 'tool.py'])
  expect(cards()[0].classList.contains('unseen')).toBe(true)
  expect(cards()[1].classList.contains('unseen')).toBe(false)
  expect(document.querySelector('.strip-heading').textContent).toContain('documents from this run · 1 new')
  expect(cards()[0].textContent).toContain('new · 2m ago')
})

it('opening a document shows it in the viewer and marks that version seen', async () => {
  await mountStrip({ documents: [row('spec.md')] })
  cards()[0].querySelector('.doc-open').click()
  await flushPromises()
  expect(viewer.place).toBe('run')
  expect(viewer.doc).toMatchObject({ session: 's-1', name: 'spec.md', url: 'api/sessions/s-1/documents/spec.md' })
  expect(markSessionDocument).toHaveBeenCalledWith('s-1', 'spec.md', { seen: '10-7' })
  expect(cards()[0].classList.contains('unseen')).toBe(false)
  expect(cards()[0].classList.contains('open')).toBe(true)
})

it('an already seen document is not marked again', async () => {
  await mountStrip({ documents: [row('spec.md', { seen: true })] })
  cards()[0].querySelector('.doc-open').click()
  await flushPromises()
  expect(markSessionDocument).not.toHaveBeenCalled()
})

it('the ✕ hides a document for that version, and "hidden" lists it to show again', async () => {
  await mountStrip({ documents: [row('spec.md'), row('plan.md')] })
  fetchSessionDocuments.mockResolvedValue({
    documents: [row('plan.md')], hidden: [row('spec.md', { hidden: true })], hidden_count: 1,
  })
  document.querySelector('[aria-label="hide spec.md from my list"]').click()
  await flushPromises()
  expect(markSessionDocument).toHaveBeenCalledWith('s-1', 'spec.md', { hidden: '10-7' })
  expect(cards().map((card) => card.querySelector('.doc-name').textContent.trim())).toEqual(['plan.md'])
  const toggle = [...document.querySelectorAll('.strip-link')].find((link) => link.textContent.includes('hidden (1)'))
  toggle.click()
  await flushPromises()
  const again = [...document.querySelectorAll('.hidden-list button')].find((button) => button.textContent.includes('show again'))
  again.click()
  await flushPromises()
  expect(markSessionDocument).toHaveBeenLastCalledWith('s-1', 'spec.md', { hidden: null })
})

it('a strip with everything hidden still offers the way back', async () => {
  await mountStrip({ documents: [], hidden: [row('spec.md', { hidden: true })], hidden_count: 1 })
  expect(cards()).toEqual([])
  expect(document.querySelector('.document-strip').textContent).toContain('hidden (1)')
})

it('a session the daemon does not know has an empty strip, not an error', async () => {
  fetchSessionDocuments.mockRejectedValue(Object.assign(new Error('gone'), { status: 404 }))
  wrapper = mountPane(DocumentStrip, { sessionId: 's-1', now: NOW })
  await flushPromises()
  expect(document.querySelector('.document-strip')).toBeNull()
})

it('a grid where there is room, one swipeable row on a phone', () => {
  // jsdom computes no layout, so the rule itself is what is pinned.
  expect(stripSource).toMatch(/\.document-strip \{[^}]*container-type: inline-size/)
  expect(stripSource).toMatch(/\.strip-cards \{[^}]*display: flex;[^}]*overflow-x: auto/)
  expect(stripSource).toMatch(/@container \(min-width: 600px\) \{\s*\.strip-cards \{[^}]*display: grid/)
})

it('Ratchet\'s strip opens documents in its own viewer', async () => {
  await mountStrip({ documents: [row('checklist.md')] }, { owner: 'Ratchet', place: 'assistant' })
  expect(document.querySelector('.strip-heading').textContent).toContain('documents from Ratchet')
  cards()[0].querySelector('.doc-open').click()
  await flushPromises()
  expect(viewer.place).toBe('assistant')
})

it('a slow answer for an earlier session never lands over the current one', async () => {
  let release
  fetchSessionDocuments.mockImplementationOnce(() => new Promise((resolve) => { release = resolve }))
  fetchSessionDocuments.mockResolvedValue({ documents: [row('beta.md', { session: 's-2' })], hidden: [], hidden_count: 0 })
  wrapper = mountPane(DocumentStrip, { sessionId: 's-1', now: NOW })
  await wrapper.setProps({ sessionId: 's-2' })
  await flushPromises()
  release({ documents: [row('alpha.md')], hidden: [], hidden_count: 0 })
  await flushPromises()
  expect(cards().map((card) => card.querySelector('.doc-name').textContent.trim())).toEqual(['beta.md'])
})
