// The run row's and the run view's two chips: what the run records about itself
// and what its harness is doing, with one idle indication between them.
//
// Run with `npm test` from web/ (see web/docs/TESTING.md).

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import { MAX_READING_AGE_MS } from '../src/activity.js'
import RunCard from '../src/components/RunCard.vue'
import RunDetail from '../src/components/RunDetail.vue'
import { statusView } from '../src/status.js'
import { mountPane } from './mount.js'

vi.mock('../src/api.js', () => ({
  forgetRun: vi.fn(), resumeRun: vi.fn(), fetchSessionAsk: vi.fn(), fetchAssistantConfig: vi.fn(),
}))

const work = (state, over = {}) => ({
  idle_seconds: 1380, last_output_at: '2026-11-15T10:00:00Z',
  work: { state, waiting_on: null, seconds: 8, source: 'claude', reason: null, ...over },
})

const cardStubs = { global: { stubs: { ThreadLinks: true, StatusStrip: true } } }
const row = (over = {}) => ({
  host: 'forge.test', project: 'acme/widget', slug: 'a', label: 'a', state: 'running',
  live: true, attention: null, status: 'in-progress',
  session: { id: 's-1', pid: 1, activity: work('idle') }, ...over,
})

const idleElement = (wrapper) => wrapper.findAll('span, div').find((el) => /^idle \d+\w*( \d+s)?$/.test(el.text()))
const idleText = (wrapper) => idleElement(wrapper)?.text() ?? null

describe('statusView', () => {
  it.each([
    ['in-progress', 'in-progress'], ['complete', 'complete'], ['archived', 'archived'],
    ['failed', 'failed'], ['something-new', 'something-new'],
  ])('gives %s an icon and its own word', (status, label) => {
    const view = statusView(status)
    expect(view.label).toBe(label)
    expect(view.icon).toBeTruthy()
  })

  it('gives every known status a different icon from the others and from an unknown one', () => {
    const icons = ['in-progress', 'complete', 'archived', 'failed', 'unheard-of'].map((s) => statusView(s).icon)
    expect(new Set(icons).size).toBe(icons.length)
  })

  it.each([null, undefined, '', 3, {}])('shows nothing for %j', (status) => {
    expect(statusView(status)).toBeNull()
  })
})

describe('the run row', () => {
  afterEach(() => { vi.useRealTimers() })

  it.each(['in-progress', 'complete', 'archived', 'failed', 'something-new'])(
    'shows status %s as a chip with an icon and the word',
    (status) => {
      const wrapper = mountPane(RunCard, { run: row({ status }) }, cardStubs)
      const chip = wrapper.get('.run-status')
      expect(chip.text()).toBe(status)
      expect(chip.find('.v-icon').exists()).toBe(true)
      expect(wrapper.text()).not.toContain('status:')
      wrapper.unmount()
    },
  )

  it('has the same size and style as the activity chip', () => {
    const wrapper = mountPane(RunCard, { run: row() }, cardStubs)
    const status = wrapper.get('.run-status')
    const activity = wrapper.get('[data-testid="activity-chip"]')
    for (const name of ['v-chip--size-x-small', 'v-chip--variant-tonal', 'v-chip--label']) {
      expect(status.classes()).toContain(name)
      expect(activity.classes()).toContain(name)
    }
    wrapper.unmount()
  })

  it('reads status chip, activity chip, then the other facts', () => {
    const wrapper = mountPane(RunCard, { run: row({ ledger: { done: 1, total: 3 }, updated: '2026-11-15T10:00:00Z' }) }, cardStubs)
    const facts = wrapper.get('.run-status').element.parentElement
    const order = [...facts.children].map((el) => (
      el.classList.contains('run-status') ? 'status'
        : el.matches('[data-testid="activity-chip"]') ? 'activity' : 'fact'
    ))
    expect(order.slice(0, 3)).toEqual(['status', 'activity', 'fact'])
    wrapper.unmount()
  })

  it('has no status chip while the run has recorded no status', () => {
    const wrapper = mountPane(RunCard, { run: row({ status: null }) }, cardStubs)
    expect(wrapper.find('.run-status').exists()).toBe(false)
    wrapper.unmount()
  })

  it.each([['idle'], ['working'], ['waiting']])(
    'shows one idle indication, the chip, while the activity reads %s',
    (state) => {
      const wrapper = mountPane(RunCard, { run: row({ session: { id: 's-1', activity: work(state) } }) }, cardStubs)
      expect(idleText(wrapper)).toBeNull()
      wrapper.unmount()
    },
  )

  it('keeps the idle text where the chip reads "Activity unknown"', async () => {
    for (const activity of [work('unknown', { reason: 'not-reported' }), { idle_seconds: 1380 }, null]) {
      const wrapper = mountPane(RunCard, { run: row({ session: { id: 's-1', activity } }) }, cardStubs)
      await flushPromises()
      expect(wrapper.get('[data-testid="activity-chip"]').text()).toBe('Activity unknown')
      expect(idleText(wrapper)).toBe(activity ? 'idle 23m' : null)
      wrapper.unmount()
    }
  })

  it('keeps the idle text for a session the row shows no chip for', () => {
    const wrapper = mountPane(RunCard, { run: row({ live: false, session: { id: 's-1', activity: work('idle') } }) }, cardStubs)
    expect(wrapper.find('[data-testid="activity-chip"]').exists()).toBe(false)
    expect(idleText(wrapper)).toBe('idle 23m')
    wrapper.unmount()
  })

  it('brings the idle text back when the chip itself lapses to unknown', async () => {
    vi.useFakeTimers()
    const wrapper = mountPane(RunCard, { run: row() }, cardStubs)
    expect(idleText(wrapper)).toBeNull()
    vi.advanceTimersByTime(MAX_READING_AGE_MS + 1000)
    await flushPromises()
    expect(wrapper.get('[data-testid="activity-chip"]').text()).toBe('Activity unknown')
    expect(idleText(wrapper)).toBe('idle 23m')
    wrapper.unmount()
  })

  it('says what the idle text measures', async () => {
    const blind = mountPane(RunCard, { run: row({ session: { id: 's-1', activity: { idle_seconds: 90, last_output_at: '2026-11-15T10:00:00Z' } } }) }, cardStubs)
    await flushPromises()
    expect(idleElement(blind).attributes('title')).toContain('terminal last drew output')
    blind.unmount()
  })
})

describe('the run view', () => {
  beforeEach(() => {
    window.localStorage.clear()
    window.localStorage.setItem('lmer.run.tab', 'overview')
  })

  async function detail(session, live = true) {
    const wrapper = mountPane(RunDetail, { run: {
      host: 'forge.test', project: 'acme/widget', slug: 'a', last_session_id: 's-1',
      state: 'running', live, questions: [], status: 'in-progress', session,
    } }, { global: { stubs: {
      Chat: true, Terminal: true, RelatedRuns: true, RunMeta: true, ThreadLinks: true, StatusStrip: true,
    } } })
    await flushPromises()
    await vi.dynamicImportSettled()
    await flushPromises()
    return wrapper
  }

  it('shows one idle indication while the chip reads a state', async () => {
    const wrapper = await detail({ id: 's-1', pid: 1, activity: work('idle') })
    expect(wrapper.get('[data-testid="activity-chip"]').text()).toBe('Idle 8s')
    expect(idleText(wrapper)).toBeNull()
    wrapper.unmount()
  })

  it('keeps the idle text where the chip reads "Activity unknown"', async () => {
    const wrapper = await detail({ id: 's-1', pid: 1, activity: work('unknown', { reason: 'not-reported' }) })
    expect(wrapper.get('[data-testid="activity-chip"]').text()).toBe('Activity unknown')
    expect(idleText(wrapper)).toBe('idle 23m')
    wrapper.unmount()
  })

  it('keeps the idle text for a session with no chip', async () => {
    const wrapper = await detail({ id: 's-1', pid: 1, activity: work('idle') }, false)
    expect(wrapper.find('[data-testid="activity-chip"]').exists()).toBe(false)
    expect(idleText(wrapper)).toBe('idle 23m')
    wrapper.unmount()
  })
})
