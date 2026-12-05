import { beforeEach, expect, it, vi } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import App from '../src/App.vue'
import AssistantChat from '../src/components/AssistantChat.vue'
import { fetchProjects, fetchRunRelations, fetchState } from '../src/api.js'
import { fleetTitle } from '../src/fleetTitle.js'
import { chooseProject, mountPane } from './mount.js'

vi.mock('../src/api.js', () => ({
  fetchProjects: vi.fn(),
  fetchState: vi.fn(), forgetRun: vi.fn(), prune: vi.fn(), rescan: vi.fn(),
  // The shell reads relations for the map when the payload carries none.
  fetchRunRelations: vi.fn().mockResolvedValue({ run: {}, relations: [] }),
}))

const state = (extra = {}) => ({ runs: [], attention: [], totals: { runs: 0, live: 0, attention: 0 }, ...extra })
const flagged = (reason, waits) => ({ slug: reason, attention: { reason, waits_on_operator: waits } })

beforeEach(() => {
  vi.clearAllMocks()
  fetchProjects.mockResolvedValue({ projects: [{ id: 'general', name: 'General', color: 'Blue', assistant: { lifecycle: 'stopped' } }] })
  fetchRunRelations.mockResolvedValue({ run: {}, relations: [] })
  window.localStorage.clear()
  window.location.hash = ''
  document.title = 'lmer'
})

it.each([
  [state(), false, '⚠ offline — lmer'],
  [state(), true, '· idle — lmer'],
  [state({ totals: { live: 2 } }), true, '▶ working — lmer'],
  [state({ totals: { live: 2, attention: 1 } }), true, '⏳ waiting — lmer'],
  [state({ attention: [{ slug: 'waiting', attention: { reason: 'question' } }], totals: { live: 1 } }), true, '⏳ waiting — lmer'],
  [state({ attention: [{}], totals: { live: 2 } }), false, '⚠ offline — lmer'],
  // #755: what the daemon marks as not waiting on the operator leaves the title.
  [state({ attention: [flagged('stalled', false)], totals: { live: 1, attention: 1, waiting: 0 } }), true, '▶ working — lmer'],
  [state({ attention: [flagged('stuck_teardown', false)], totals: { live: 0, attention: 1, waiting: 0 } }), true, '· idle — lmer'],
  [state({ attention: [flagged('stalled', false), flagged('question', true)], totals: { live: 1, attention: 2, waiting: 1 } }), true, '⏳ waiting — lmer'],
  [state({ attention: [flagged('crashed', true)], totals: { live: 0, attention: 1, waiting: 1 } }), true, '⏳ waiting — lmer'],
  [state({ attention: [flagged('live_question', true)], totals: { live: 1, attention: 1, waiting: 1 } }), true, '⏳ waiting — lmer'],
  // A daemon older than #755 sends no flag and no waiting total: everything counts.
  [state({ attention: [{ slug: 'old', attention: { reason: 'stalled' } }], totals: { live: 1, attention: 1 } }), true, '⏳ waiting — lmer'],
])('uses fleet precedence for %j, online=%s', (payload, online, title) => {
  expect(fleetTitle(payload, online)).toBe(title)
})

it('updates the real tab title only when polled state changes and recovers after a failed poll', async () => {
  vi.useFakeTimers()
  fetchState.mockResolvedValue(state())
  const writes = vi.spyOn(document, 'title', 'set')
  mountPane(App)
  await flushPromises()
  expect(document.title).toBe('· idle — lmer')
  const count = writes.mock.calls.length
  await vi.advanceTimersByTimeAsync(10000)
  await flushPromises()
  expect(writes).toHaveBeenCalledTimes(count)
  fetchState.mockResolvedValue(state({ totals: { live: 2 } }))
  await vi.advanceTimersByTimeAsync(10000)
  await flushPromises()
  expect(document.title).toBe('▶ working — lmer')
  fetchState.mockRejectedValueOnce(new Error('Network unavailable'))
  await vi.advanceTimersByTimeAsync(10000)
  await flushPromises()
  expect(document.title).toBe('⚠ offline — lmer')
  await vi.advanceTimersByTimeAsync(10000)
  await flushPromises()
  expect(document.title).toBe('▶ working — lmer')
})

it('keeps a stalled run labelled in the ordinary list and out of "need you" (#755)', async () => {
  const run = (slug, extra) => ({ host: 'forge.test', project: 'group/repo', slug, label: slug, workspace_id: 'general',
    state: 'running', live: true, attention: null, ...extra })
  const stalled = run('quiet-review', {
    attention: { reason: 'stalled', note: 'no output for 74m', waits_on_operator: false, priority: 5 },
  })
  const teardown = run('slow-exit', {
    state: 'stuck_teardown', attention: { reason: 'stuck_teardown', waits_on_operator: false, priority: 5 },
  })
  const runs = [stalled, teardown, run('busy-develop')]
  fetchState.mockResolvedValue(state({ runs, attention: [stalled, teardown], relations: [],
    totals: { runs: 3, live: 3, attention: 2, waiting: 0 } }))
  const wrapper = mountPane(App, {}, { global: { stubs: { AssistantChat: true } } })
  await flushPromises()
  // In all projects, both rows sit in their project's ordinary group, with no
  // "need you" badge on the project and none in the chat's task-strip sitrep.
  expect(wrapper.find('.run-attention-divider').exists()).toBe(false)
  expect(wrapper.find('.project-attention').exists()).toBe(false)
  await wrapper.get('.project-assistant[aria-label^="Chat with General"]').trigger('click')
  await flushPromises()
  expect(wrapper.getComponent(AssistantChat).props('sitrep')).toBe('3 live · 0 need you · 0 idle')
  await chooseProject(wrapper, 'General')
  await flushPromises()

  expect(document.title).toBe('▶ working — lmer')
  expect(wrapper.text()).toContain('0 need you')
  const titles = wrapper.findAll('.section-title').map(node => node.text())
  expect(titles).not.toContain('needs you')
  expect(titles).toContain('runs')
  expect(wrapper.text()).toContain('stopped responding')
  expect(wrapper.text()).toContain('no output for 74m')
  expect(wrapper.text()).toContain('is stuck ending its session')
  expect(wrapper.find('.project-attention').exists()).toBe(false)
  wrapper.unmount()
})

it('still lists a question under "needs you" beside a stalled run (#755)', async () => {
  const run = (slug, extra) => ({ host: 'forge.test', project: 'group/repo', slug, label: slug, workspace_id: 'general',
    state: 'running', live: true, attention: null, ...extra })
  const stalled = run('quiet', { attention: { reason: 'stalled', waits_on_operator: false, priority: 5 } })
  const asks = run('asks', { attention: { reason: 'live_question', waits_on_operator: true, priority: 0 } })
  fetchState.mockResolvedValue(state({ runs: [asks, stalled], attention: [asks, stalled], relations: [],
    totals: { runs: 2, live: 2, attention: 2, waiting: 1 } }))
  const wrapper = mountPane(App)
  await flushPromises()
  await chooseProject(wrapper, 'General')
  await flushPromises()

  expect(document.title).toBe('⏳ waiting — lmer')
  expect(wrapper.text()).toContain('1 need you')
  expect(wrapper.findAll('.section-title').map(node => node.text())).toEqual(['needs you', 'everything else'])
  wrapper.unmount()
})
