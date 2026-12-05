// Issue #702: a message's attachments at the message. On 2026-11-13 a run posted
// eight mockups and none were visible; the bus record carried them, the pane
// never drew them.
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import AttachmentCards from '../src/components/AttachmentCards.vue'
import Chat from '../src/components/Chat.vue'
import { fetchHealth, fetchSessionMessages } from '../src/api.js'
import { closeDocument, viewer } from '../src/documentViewer.js'
import { RENDER, mountPane } from './mount.js'

vi.mock('../src/api.js', () => ({
  fetchHealth: vi.fn(), fetchSessionMessages: vi.fn(), sendSessionInput: vi.fn(),
  uploadSessionFile: vi.fn(), sendPrivately: vi.fn(), withdrawPrivate: vi.fn(),
  sessionDocumentUrl: (session, name) => `api/sessions/${session}/documents/${name}`,
  sessionUploadUrl: (session, name) => `api/sessions/${session}/uploads/${name}`,
}))

const MOCKUP = { name: 'strip.png', stored: '20261113-100000-strip.png', bytes: 2048, media_type: 'image/png', session: 's-1' }
const NOTES = { name: 'notes.md', stored: '20261113-100001-notes.md', bytes: 300, media_type: 'text/markdown', session: 's-1' }
const ELSEWHERE = { name: 'far.md', stored: null, bytes: null, media_type: null, session: 's-1' }

let wrapper

beforeEach(() => {
  vi.clearAllMocks()
  closeDocument()
})

afterEach(() => {
  wrapper?.unmount()
  document.body.innerHTML = ''
})

it('each attachment is a card; one in the store opens in the viewer', async () => {
  wrapper = mountPane(AttachmentCards, { attachments: [MOCKUP, NOTES, ELSEWHERE] })
  await flushPromises()
  const cards = [...document.querySelectorAll('.attachment-card')]
  expect(cards.map((card) => card.querySelector('.attachment-name').textContent)).toEqual(['strip.png', 'notes.md', 'far.md'])
  expect(cards[0].querySelector('img').getAttribute('src')).toBe('api/sessions/s-1/uploads/20261113-100000-strip.png')
  cards[1].click()
  expect(viewer.doc).toMatchObject({ name: 'notes.md', url: 'api/sessions/s-1/uploads/20261113-100001-notes.md', from: 'attachment' })
  expect(viewer.doc).toMatchObject({ source: 'run', delivery: null })
  expect(cards[2].tagName).toBe('SPAN')
  expect(cards[2].classList.contains('unavailable')).toBe(true)
})

it('the chat draws an agent message\'s attachments under its text', async () => {
  fetchHealth.mockResolvedValue({})
  fetchSessionMessages.mockResolvedValue({
    messages: [{
      seq: 1, id: 'b:1', role: 'assistant', kind: 'said', at: '2026-11-13T10:00:00Z', text: 'eight mockups attached',
      tools: [], via: 'comms', source: { channel: 'agent' }, session: 's-1', attachments: [MOCKUP, NOTES],
    }],
    total: 1, cursor: 1, live: true,
  })
  wrapper = mountPane(Chat, { sessionId: 's-1' })
  await flushPromises()
  await vi.waitFor(() => expect(document.querySelectorAll('.attachment-card').length).toBe(2), RENDER)
})
