// Issue 702: Ratchet's chat has the same strip, and its documents open inside
// the drawer rather than beside the run view.
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import AssistantChat from '../src/components/AssistantChat.vue'
import { fetchAssistant, fetchAssistantHistory, fetchSessionDocuments, readFileAt } from '../src/api.js'
import { closeDocument, viewer } from '../src/documentViewer.js'
import { RENDER, mountPane } from './mount.js'

vi.mock('../src/api.js', () => ({
  fetchAssistant: vi.fn(),
  fetchAssistantHistory: vi.fn(),
  fetchSessionMessages: vi.fn(),
  sendSessionInput: vi.fn(),
  fetchProjects: vi.fn(),
  fetchState: vi.fn(), forgetRun: vi.fn(), prune: vi.fn(), rescan: vi.fn(),
  fetchRunRelations: vi.fn().mockResolvedValue({ run: {}, relations: [] }),
  rotateAssistant: vi.fn(), startAssistant: vi.fn(), stopAssistant: vi.fn(),
  fetchSessionDocuments: vi.fn(), markSessionDocument: vi.fn().mockResolvedValue({}),
  readFileAt: vi.fn(),
  sessionDocumentUrl: (session, name) => `api/sessions/${session}/documents/${name}`,
  sessionUploadUrl: (session, name) => `api/sessions/${session}/uploads/${name}`,
}))

const workspace = { id: 'alpha', name: 'Alpha', color: 'Blue' }
let wrapper

beforeEach(() => {
  vi.clearAllMocks()
  closeDocument()
  fetchAssistant.mockResolvedValue({ running: true, lifecycle: 'running', session_id: 's-alpha' })
  fetchAssistantHistory.mockResolvedValue({
    session: 's-alpha', messages: [], total: 0, cursor: 0, live: true, sessions: [], history: { conversation: 'c-1' },
  })
  fetchSessionDocuments.mockResolvedValue({
    documents: [{
      session: 's-alpha', name: 'release-checklist.md', bytes: 20, changed: '2026-11-25T17:55:00Z',
      version: '20-1', kind: 'markdown', seen: false, hidden: false,
    }],
    hidden: [], hidden_count: 0,
  })
  readFileAt.mockResolvedValue({ type: 'text/plain; charset=utf-8', bytes: new TextEncoder().encode('# Checklist\n').buffer })
})

afterEach(() => {
  wrapper?.unmount()
  closeDocument()
  document.body.innerHTML = ''
})

it('shows Ratchet\'s documents under its toolbar and opens one inside the drawer', async () => {
  wrapper = mountPane(AssistantChat, { workspace, mood: 'idle', moodReason: 'idle' })
  await vi.waitFor(async () => {
    await flushPromises()
    expect(document.querySelector('.uber-pane .document-strip')).not.toBeNull()
  }, RENDER)
  expect(fetchSessionDocuments).toHaveBeenCalledWith('s-alpha')
  expect(document.querySelector('.uber-pane .strip-heading').textContent).toContain('documents from')
  document.querySelector('.uber-pane .doc-open').click()
  await flushPromises()
  expect(viewer.place).toBe('assistant')
  await vi.waitFor(async () => {
    await flushPromises()
    await vi.dynamicImportSettled()
    expect(document.querySelector('.uber-pane .document-viewer.layout-pane')).not.toBeNull()
  }, RENDER)
  await vi.waitFor(() => expect(document.querySelector('.uber-pane .document-viewer h1')?.textContent).toBe('Checklist'), RENDER)
  document.querySelector('.uber-pane .document-viewer [aria-label="back"]').click()
  await flushPromises()
  expect(viewer.doc).toBeNull()
})

it('closing the drawer closes a document opened in it', async () => {
  wrapper = mountPane(AssistantChat, { workspace, mood: 'idle', moodReason: 'idle' })
  await flushPromises()
  viewer.doc = { session: 's-alpha', name: 'x.md', url: 'u', from: 'offer' }
  viewer.place = 'assistant'
  wrapper.unmount()
  wrapper = null
  expect(viewer.doc).toBeNull()
})
