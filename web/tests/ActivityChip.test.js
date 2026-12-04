// Harness activity: the view rules, the chip, and the two surfaces that
// show it — on the assistant's send row and on the run row.
//
// Run with `npm test` from web/ (see web/docs/TESTING.md).

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import { MAX_READING_AGE_MS, activityView, elapsedLabel, readingLifetimeMs } from '../src/activity.js'
import ActivityChip from '../src/components/ActivityChip.vue'
import AssistantChat from '../src/components/AssistantChat.vue'
import RunCard from '../src/components/RunCard.vue'
import chipSource from '../src/components/ActivityChip.vue?raw'
import { fetchAssistant, fetchAssistantHistory } from '../src/api.js'
import { mountPane } from './mount.js'

vi.mock('../src/api.js', () => ({
  fetchAssistant: vi.fn(),
  fetchAssistantHistory: vi.fn(),
  fetchSessionMessages: vi.fn(),
  sendSessionInput: vi.fn(),
  fetchProjects: vi.fn(),
  fetchState: vi.fn(), forgetRun: vi.fn(), prune: vi.fn(), rescan: vi.fn(),
  fetchRunRelations: vi.fn().mockResolvedValue({ run: {}, relations: [] }),
  rotateAssistant: vi.fn(), startAssistant: vi.fn(), stopAssistant: vi.fn(),
}))

const work = (state, over = {}) => ({
  idle_seconds: 1, last_output_at: null,
  work: { state, waiting_on: null, seconds: 88, source: 'codex-app-server', reason: null, ...over },
})

describe('activityView', () => {
  it.each([
    [work('working'), 'Working 1m 28s', 'working'],
    [work('working', { seconds: null }), 'Working', 'working'],
    [work('waiting', { waiting_on: 'approval' }), 'Waiting for approval', 'waiting'],
    [work('waiting', { waiting_on: 'input' }), 'Waiting for input', 'waiting'],
    [work('waiting'), 'Waiting', 'waiting'],
    [work('idle', { seconds: 240 }), 'Idle 4m', 'idle'],
    [work('unknown', { reason: 'unconfirmed', seconds: null }), 'Activity unknown', 'unknown'],
  ])('%j reads %s', (activity, label, state) => {
    const view = activityView(activity)
    expect(view.label).toBe(label)
    expect(view.state).toBe(state)
    expect(view.icon).toBeTruthy()
  })

  it.each([null, undefined, {}, { idle_seconds: 3 }, work('busy')])(
    'never guesses a state from %j',
    (activity) => {
      const view = activityView(activity)
      expect(view.state).toBe('unknown')
      expect(view.label).toBe('Activity unknown')
      expect(view.label).not.toMatch(/Working/)
    },
  )

  it('says why it is unknown', () => {
    expect(activityView(work('unknown', { reason: 'unconfirmed' })).title).toMatch(/quiet too long to confirm/)
    expect(activityView(work('unknown', { reason: 'stale' })).title).toMatch(/not been observed recently/)
    expect(activityView(work('unknown', { reason: 'not-reported' })).title).toMatch(/does not report/)
    // No value at all is a reading that did not arrive, not a session that does not report.
    expect(activityView(null).title).toMatch(/No current reading/)
  })

  it.each([[0, '0s'], [59.9, '59s'], [60, '1m 00s'], [88, '1m 28s'], [3600, '1h 00m'], [5430, '1h 30m'], [-1, null], [null, null]])(
    'elapsedLabel(%s) is %s',
    (seconds, label) => expect(elapsedLabel(seconds)).toBe(label),
  )
})

describe('ActivityChip', () => {
  beforeEach(() => { vi.useFakeTimers() })
  afterEach(() => { vi.useRealTimers() })

  it('carries the state in words and an icon, not colour alone', () => {
    const wrapper = mountPane(ActivityChip, { activity: work('working'), sessionId: 's-1' })
    const chip = wrapper.get('[data-testid="activity-chip"]')
    expect(chip.text()).toBe('Working 1m 28s')
    expect(chip.attributes('aria-label')).toBe('Working 1m 28s')
    expect(chip.find('.v-icon').exists()).toBe(true)
    expect(chip.classes()).toContain('activity-working')
    wrapper.unmount()
  })

  it('ticks the elapsed time between polls and restarts it for a new period', async () => {
    const wrapper = mountPane(ActivityChip, { activity: work('working', { seconds: 10 }), sessionId: 's-1' })
    vi.advanceTimersByTime(5000)
    await flushPromises()
    expect(wrapper.text()).toMatch(/^Working 1[45]s$/)
    await wrapper.setProps({ activity: work('working', { seconds: 2 }) })
    expect(wrapper.text()).toBe('Working 2s')
    wrapper.unmount()
  })

  it('does not carry one session\'s timer into the next', async () => {
    const wrapper = mountPane(ActivityChip, { activity: work('working', { seconds: 10 }), sessionId: 's-1' })
    vi.advanceTimersByTime(30000)
    await wrapper.setProps({ sessionId: 's-2', activity: work('working', { seconds: 10 }) })
    expect(wrapper.text()).toBe('Working 10s')
    // A missed poll does not let the previous session's reading stand for the next.
    await wrapper.setProps({ sessionId: 's-3', activity: null })
    expect(wrapper.text()).toBe('Activity unknown')
    wrapper.unmount()
  })

  it('holds the last reading across a missed poll, without a flip or a timer reset', async () => {
    const wrapper = mountPane(ActivityChip, { activity: work('working', { seconds: 10 }), sessionId: 's-1' })
    const seen = []
    for (const activity of [null, work('working', { seconds: 30 }), null, null, work('working', { seconds: 60 })]) {
      vi.advanceTimersByTime(10000)
      await wrapper.setProps({ activity })
      await flushPromises()
      seen.push(wrapper.text())
    }
    expect(seen).toEqual(['Working 20s', 'Working 30s', 'Working 40s', 'Working 50s', 'Working 1m 00s'])
    wrapper.unmount()
  })

  it('holds a missed reading for at most MAX_READING_AGE_MS, then says so', async () => {
    const wrapper = mountPane(ActivityChip, { activity: work('working', { seconds: 10 }), sessionId: 's-1' })
    await wrapper.setProps({ activity: null })
    vi.advanceTimersByTime(MAX_READING_AGE_MS - 1)
    await flushPromises()
    expect(wrapper.text()).toMatch(/^Working/)
    vi.advanceTimersByTime(1)
    await flushPromises()
    expect(wrapper.text()).toBe('Activity unknown')
    expect(wrapper.get('[data-testid="activity-chip"]').attributes('title')).toMatch(/No current reading/)
    wrapper.unmount()
  })

  it('ends the hold at the supervisor\'s valid_for when that is sooner', async () => {
    // An already-aged "Working": the supervisor will stop serving it 6 s from now.
    const wrapper = mountPane(ActivityChip, { activity: work('working', { seconds: 59, valid_for: 6 }), sessionId: 's-1' })
    await wrapper.setProps({ activity: null })
    vi.advanceTimersByTime(5999)
    await flushPromises()
    expect(wrapper.text()).toBe('Working 1m 04s')
    // At the deadline itself, not at the next tick of the elapsed label.
    vi.advanceTimersByTime(1)
    await flushPromises()
    expect(wrapper.text()).toBe('Activity unknown')
    expect(wrapper.get('[data-testid="activity-chip"]').attributes('title')).toMatch(/No current reading/)
    // More missed polls change nothing; a reading is needed to bring it back.
    await wrapper.setProps({ activity: work('idle', { seconds: 2 }) })
    await wrapper.setProps({ activity: null })
    expect(wrapper.text()).toBe('Idle 2s')
    wrapper.unmount()
  })

  it('ends at a deadline that falls between ticks of the elapsed label', async () => {
    // Mounted 400 ms into a label tick: a 0.1 s validity ends 500 ms before the next one.
    vi.advanceTimersByTime(400)
    const wrapper = mountPane(ActivityChip, { activity: work('working', { seconds: 64.9, valid_for: 0.1 }), sessionId: 's-1' })
    vi.advanceTimersByTime(99)
    await flushPromises()
    expect(wrapper.text()).toBe('Working 1m 04s')
    vi.advanceTimersByTime(1)
    await flushPromises()
    expect(wrapper.text()).toBe('Activity unknown')
    wrapper.unmount()
  })

  it('re-arms the deadline for a new session, and a lapsed one does not carry over', async () => {
    const wrapper = mountPane(ActivityChip, { activity: work('working', { seconds: 10, valid_for: 2 }), sessionId: 's-1' })
    vi.advanceTimersByTime(1000)
    await wrapper.setProps({ sessionId: 's-2', activity: work('working', { seconds: 5, valid_for: 10 }) })
    // Past the first session's deadline: the second session's reading still stands.
    vi.advanceTimersByTime(1500)
    await flushPromises()
    expect(wrapper.text()).toBe('Working 6s')
    vi.advanceTimersByTime(8500)
    await flushPromises()
    expect(wrapper.text()).toBe('Activity unknown')
    // A lapsed reading is not carried into the next session either.
    await wrapper.setProps({ sessionId: 's-3', activity: work('idle', { seconds: 1 }) })
    expect(wrapper.text()).toBe('Idle 1s')
    wrapper.unmount()
  })

  it('takes each new reading\'s valid_for, even when nothing else about it changed', async () => {
    const wrapper = mountPane(ActivityChip, { activity: work('working', { seconds: 10, valid_for: 4 }), sessionId: 's-1' })
    vi.advanceTimersByTime(3000)
    await wrapper.setProps({ activity: work('working', { seconds: 10, valid_for: 20 }) })
    vi.advanceTimersByTime(10000)
    await flushPromises()
    expect(wrapper.text()).toBe('Working 20s')
    wrapper.unmount()
  })

  it.each([
    [{ state: 'working', valid_for: 3 }, 3000],
    [{ state: 'waiting', valid_for: 0 }, 0],
    [{ state: 'working', valid_for: 600 }, MAX_READING_AGE_MS],
    [{ state: 'working', valid_for: null }, MAX_READING_AGE_MS],
    [{ state: 'working' }, MAX_READING_AGE_MS],
    [{ state: 'working', valid_for: -1 }, MAX_READING_AGE_MS],
    [{ state: 'working', valid_for: Number.NaN }, MAX_READING_AGE_MS],
    [{ state: 'working', valid_for: '3' }, MAX_READING_AGE_MS],
    [{ state: 'idle', valid_for: 3 }, MAX_READING_AGE_MS],
  ])('readingLifetimeMs(%o) is %s', (reading, ms) => expect(readingLifetimeMs(reading)).toBe(ms))

  it('stops claiming a state when readings stop arriving', async () => {
    const wrapper = mountPane(ActivityChip, { activity: work('working', { seconds: 10 }), sessionId: 's-1' })
    vi.advanceTimersByTime(30000)
    await flushPromises()
    expect(wrapper.text()).toMatch(/^Working/)
    vi.advanceTimersByTime(6000)
    await flushPromises()
    expect(wrapper.text()).toBe('Activity unknown')
    expect(wrapper.get('[data-testid="activity-chip"]').attributes('title')).toMatch(/No current reading/)
    // The next poll's reading brings it back.
    await wrapper.setProps({ activity: work('working', { seconds: 46 }) })
    expect(wrapper.text()).toBe('Working 46s')
    wrapper.unmount()
  })

  // jsdom lays nothing out and applies no scoped CSS, so these pin what it can: the
  // elements a narrow chip shrinks and keeps, and the rules that say which is which.
  // That the rules cut the right thing at 390px and 470px is what the MR's screenshots
  // show, and only they do: whether an ellipsis is drawn, and whether a time is clipped.
  const rule = (selector) => chipSource.match(new RegExp(`${selector}\\s*\\{([^}]*)\\}`))?.[1] || ''

  it('puts the words and the time in separate elements, reading as one label', () => {
    const wrapper = mountPane(ActivityChip, { activity: work('working', { seconds: 725 }), sessionId: 's-1' })
    const chip = wrapper.get('[data-testid="activity-chip"]')
    expect(chip.get('.activity-label .activity-words').text()).toBe('Working')
    expect(chip.get('.activity-label .activity-time').text()).toBe('12m 05s')
    expect(chip.text()).toBe('Working 12m 05s')
    expect(chip.attributes('aria-label')).toBe('Working 12m 05s')
    wrapper.unmount()
  })

  it.each([
    [work('waiting', { waiting_on: 'approval' }), 'Waiting for approval'],
    [work('unknown', { reason: 'unconfirmed' }), 'Activity unknown'],
  ])('has only words, and no time element, for %j', (activity, words) => {
    const wrapper = mountPane(ActivityChip, { activity, sessionId: 's-1' })
    expect(wrapper.get('.activity-words').text()).toBe(words)
    expect(wrapper.find('.activity-time').exists()).toBe(false)
    wrapper.unmount()
  })

  it('lets the words shrink to an ellipsis', () => {
    const words = rule('\\.activity-words')
    expect(words).toMatch(/text-overflow:\s*ellipsis/)
    expect(words).toMatch(/white-space:\s*nowrap/)
    expect(words).toMatch(/overflow:\s*hidden/)
    expect(words).toMatch(/min-width:\s*0/)
    // The chain between the chip and the words must be able to shrink, or the chip's own
    // clipping cuts the label first: Vuetify's content wrapper is `min-width: auto`.
    expect(rule('\\.activity-label')).toMatch(/min-width:\s*0/)
    expect(chipSource).toMatch(/\.activity-chip\s+:deep\(\.v-chip__content\)\s*\{[^}]*min-width:\s*0/)
    expect(rule('\\.activity-chip')).toMatch(/max-width:\s*100%/)
  })

  it('keeps the time out of any cut: laid out first on a one-line window, so only the words can wrap out of sight', () => {
    const label = rule('\\.activity-label')
    expect(label).toMatch(/flex-wrap:\s*wrap/)
    expect(label).toMatch(/flex-direction:\s*row-reverse/)
    expect(label).toMatch(/overflow:\s*hidden/)
    expect(label).toMatch(/height:\s*1\.25em/)
    expect(label).toMatch(/line-height:\s*1\.25\s*;/)
    expect(rule('\\.activity-time')).toMatch(/order:\s*-1/)
    // And never shrinkable on its own: nothing in its rule gives it a way to be narrower.
    expect(rule('\\.activity-time')).not.toMatch(/overflow|text-overflow|flex(-shrink)?:\s*[1-9]/)
  })
})

describe.each([
  [{ state: 'working', seconds: 725 }, 'Working', '12m 05s'],
  [{ state: 'working', seconds: 5430 }, 'Working', '1h 30m'],
  [{ state: 'idle', seconds: 240 }, 'Idle', '4m'],
  [{ state: 'waiting', waiting_on: 'input' }, 'Waiting for input', null],
  [{ state: 'working' }, 'Working', null],
])('activityView %j', (workPart, words, time) => {
  it(`reads ${words}${time ? ` then ${time}` : ''}, and the label is the two together`, () => {
    const view = activityView({ work: { source: 'claude', ...workPart } })
    expect(view.words).toBe(words)
    expect(view.time).toBe(time)
    expect(view.label).toBe(time ? `${words} ${time}` : words)
  })
})

describe('the run row', () => {
  const stubs = { global: { stubs: { ThreadLinks: true, StatusStrip: true } } }
  const row = (over) => ({
    host: 'forge.test', project: 'acme/widget', slug: 'a', label: 'a', state: 'running',
    live: true, attention: null, session: { id: 's-1', activity: work('working') }, ...over,
  })

  it('shows a live session\'s activity', () => {
    const wrapper = mountPane(RunCard, { run: row() }, stubs)
    expect(wrapper.get('[data-testid="activity-chip"]').text()).toBe('Working 1m 28s')
  })

  it('shows unknown for a live session with no reading, and nothing for a dormant run', () => {
    const blind = mountPane(RunCard, { run: row({ session: { id: 's-1', activity: null } }) }, stubs)
    expect(blind.get('[data-testid="activity-chip"]').text()).toBe('Activity unknown')
    const dormant = mountPane(RunCard, { run: row({ live: false, state: 'completed', session: null }) }, stubs)
    expect(dormant.find('[data-testid="activity-chip"]').exists()).toBe(false)
  })
})

describe('on the assistant send row', () => {
  const workspace = { id: 'alpha', name: 'Alpha', color: 'Blue' }

  beforeEach(() => {
    fetchAssistantHistory.mockResolvedValue({ session: 's-alpha', messages: [], total: 0, cursor: 0, live: true, sessions: [], history: { conversation: 'c-1' } })
  })

  it('sits on the send row, beside send and not on a row of its own, while the assistant runs', async () => {
    fetchAssistant.mockResolvedValue({
      running: true, lifecycle: 'running', session_id: 's-alpha', activity: work('waiting', { waiting_on: 'input' }),
    })
    const wrapper = mountPane(AssistantChat, { workspace, mood: 'idle', moodReason: 'idle' })
    // Mounting the whole pane took 3.5 s on a loaded host; waitFor's default is 1 s.
    await vi.waitFor(async () => { await flushPromises(); expect(wrapper.find('.composer').exists()).toBe(true) }, { timeout: 20000 })
    const row = wrapper.get('.composer .send-row')
    const chip = row.get('.composer-status [data-testid="activity-chip"]')
    expect(chip.text()).toBe('Waiting for input')
    const order = [...row.element.children].map((el) => (
      el.classList.contains('composer-status') ? 'chip' : el.getAttribute('aria-label')))
    expect(order.at(-2)).toBe('chip')
    expect(order.at(-1)).toBe('send to this session')
    expect(row.find('.v-spacer').exists()).toBe(false)
    expect(wrapper.find('.composer-above').exists()).toBe(false)
    wrapper.unmount()
  }, 30000)

  it('is absent when the assistant is not running', async () => {
    fetchAssistant.mockResolvedValue({ running: false, lifecycle: 'stopped', session_id: null, history_session: 's-old' })
    const wrapper = mountPane(AssistantChat, { workspace, mood: 'idle', moodReason: 'idle' })
    await flushPromises()
    expect(wrapper.find('[data-testid="activity-chip"]').exists()).toBe(false)
    wrapper.unmount()
  })
})
