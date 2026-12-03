// Issue 702: Ratchet's chat has the same strip. Issue 769: its documents open in
// App.vue's one viewer, where a run's open, named as Ratchet's.
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import App from '../src/App.vue'
import AssistantChat from '../src/components/AssistantChat.vue'
import { fetchAssistant, fetchAssistantHistory, fetchProjects, fetchSessionDocuments, fetchState, readFileAt } from '../src/api.js'
import { closeDocument, openDocument, viewer } from '../src/documentViewer.js'
import { RENDER, mountPane } from './mount.js'

vi.mock('../src/api.js', () => ({
  fetchAssistant: vi.fn(),
  fetchAssistantHistory: vi.fn(),
  fetchSessionMessages: vi.fn(),
  sendSessionInput: vi.fn(),
  fetchProjects: vi.fn(),
  fetchState: vi.fn(), forgetRun: vi.fn(), prune: vi.fn(), rescan: vi.fn(),
  fetchRunRelations: vi.fn().mockResolvedValue({ run: {}, relations: [] }),
  fetchUsage: vi.fn().mockResolvedValue({ enabled: false }),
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

it('shows Ratchet\'s documents under its toolbar and opens one as Ratchet\'s, outside the drawer', async () => {
  wrapper = mountPane(AssistantChat, { workspace, mood: 'idle', moodReason: 'idle' })
  await vi.waitFor(async () => {
    await flushPromises()
    expect(document.querySelector('.uber-pane .document-strip')).not.toBeNull()
  }, RENDER)
  expect(fetchSessionDocuments).toHaveBeenCalledWith('s-alpha')
  expect(document.querySelector('.uber-pane .strip-heading').textContent).toContain('documents from')
  document.querySelector('.uber-pane .doc-open').click()
  await flushPromises()
  expect(viewer.doc).toMatchObject({ name: 'release-checklist.md', source: 'assistant', owner: 'Ratchet', workspace: 'alpha' })
  // Comments on it go to the session running now.
  expect(viewer.doc.delivery()).toEqual({ target: 's-alpha', live: true, run: null })
  await flushPromises()
  await vi.dynamicImportSettled()
  expect(document.querySelector('.uber-pane .document-viewer')).toBeNull()
})

it('closing the drawer leaves its document open; the pane going closes only its own', async () => {
  wrapper = mountPane(AssistantChat, { workspace, mood: 'idle', moodReason: 'idle' })
  await flushPromises()
  openDocument({ session: 's-run', name: 'spec.md', url: 'u', from: 'offer', source: 'run', workspace: 'alpha' })
  wrapper.unmount()
  wrapper = null
  expect(viewer.doc?.name).toBe('spec.md')

  wrapper = mountPane(AssistantChat, { workspace, mood: 'idle', moodReason: 'idle' })
  await flushPromises()
  openDocument({ session: 's-alpha', name: 'x.md', url: 'u', from: 'offer', source: 'assistant', workspace: 'alpha' })
  wrapper.unmount()
  wrapper = null
  expect(viewer.doc).toBeNull()
})

it('App shows a Ratchet document over the fleet view, and moving on closes it', async () => {
  window.localStorage.clear()
  window.history.replaceState({}, '', '/?workspace=alpha')
  fetchProjects.mockResolvedValue({ projects: [{ ...workspace, assistant: { lifecycle: 'stopped' } }] })
  fetchState.mockResolvedValue({
    runs: [{ host: 'gitlab.example.com', project: 'acme/widget', slug: 'one', label: 'one', workspace_id: 'alpha', state: 'running', live: true }],
    attention: [], totals: {}, relations: [],
  })
  wrapper = mountPane(App, {})
  await flushPromises()
  await flushPromises()
  openDocument({
    session: 's-alpha', name: 'release-checklist.md', url: 'api/sessions/s-alpha/documents/release-checklist.md',
    from: 'offer', source: 'assistant', owner: 'Ratchet', workspace: 'alpha',
  })
  await vi.waitFor(async () => {
    await flushPromises()
    await vi.dynamicImportSettled()
    // jsdom is a phone: over the window, above the drawer.
    expect(document.querySelector('.document-viewer.layout-screen .viewer-source')?.textContent).toBe('from Ratchet')
  }, RENDER)
  await vi.waitFor(() => expect(document.querySelector('.document-viewer h1')?.textContent).toBe('Checklist'), RENDER)
  wrapper.findComponent({ name: 'RunCard' }).vm.$emit('open', 'gitlab.example.com/acme/widget/one')
  await flushPromises()
  expect(viewer.doc).toBeNull()
})
