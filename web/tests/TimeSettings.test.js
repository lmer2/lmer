import { beforeEach, expect, it, vi } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import PlatformSettings from '../src/components/PlatformSettings.vue'
import TimeSettings from '../src/components/TimeSettings.vue'
import * as api from '../src/api.js'
import { mountPane } from './mount.js'

vi.mock('../src/api.js', async importOriginal => ({
  ...await importOriginal(), fetchTimeSettings: vi.fn(), updateTimePerson: vi.fn(), updateTimeDefaults: vi.fn(), fetchPlatformSettings: vi.fn(),
  fetchConversationRequests: vi.fn(),
}))

const number = (value, extra = {}) => ({ value, source: 'default', stored: null, env: 'LMER_X', kind: 'int',
  default: value, minimum: 0, ...extra })

function settings(overrides = {}) {
  return {
    tracking: { switch: true, runs: true, problems: [], live: true },
    people: [{ key: 'pat', name: 'Pat', slack: ['U0PAT'] }, { key: 'sam', name: 'Sam', matrix: ['@sam:example.org'] }],
    default_person: { stored: 'pat', effective: 'pat' },
    defaults: {
      idle_grace_minutes: number(15, { minimum: 1 }),
      min_entry_seconds: number(60),
      pause_hours: number(2, { source: 'env', env: 'LMER_PLATFORM_TIME_PAUSE_HOURS', default: 0 }),
      title_max_age_days: number(30, { minimum: 1, source: 'config.json', stored: 30 }),
      sweep_seconds: number(30, { minimum: 1 }),
      writer_name: { value: 'lmer timesheet', source: 'default', stored: null, kind: 'text', default: 'lmer timesheet' },
      writer_email: { value: 'timesheet@lmer.invalid', source: 'default', stored: null, kind: 'text',
        default: 'timesheet@lmer.invalid' },
      count_actions: { value: true, source: 'default', stored: null, env: 'LMER_PLATFORM_TIME_COUNT_ACTIONS',
        kind: 'bool', default: true },
    },
    projects: [
      { workspace_id: 'alpha', name: 'Alpha', idle_grace_minutes: 5, effective_idle_grace_minutes: 5 },
      { workspace_id: 'beta', name: 'Beta', idle_grace_minutes: null, effective_idle_grace_minutes: 15 },
    ],
    unmapped: ['slack:U0NEW'],
    ...overrides,
  }
}

beforeEach(() => {
  vi.clearAllMocks()
  api.fetchTimeSettings.mockResolvedValue(settings())
  for (const call of ['updateTimePerson', 'updateTimeDefaults']) {
    api[call].mockResolvedValue({ ...settings(), applied: 'updated' })
  }
})

async function mounted() {
  const wrapper = mountPane(TimeSettings, {})
  await flushPromises()
  return wrapper
}

const button = (wrapper, text) => wrapper.findAll('button').find(item => item.text() === text)

it('shows the switch, the people, where each default comes from and what each project inherits', async () => {
  const wrapper = await mounted()
  expect(wrapper.get('.time-settings-state').text()).toBe('Running.')
  expect(wrapper.get('.time-settings-people-moved').text()).toContain('2 listed.')
  expect(wrapper.get('.time-settings-people-moved').text()).toContain('People and access')
  expect(wrapper.get('[data-setting="pause_hours"]').text()).toContain('LMER_PLATFORM_TIME_PAUSE_HOURS is exported and wins: 2')
  expect(wrapper.get('[data-setting="title_max_age_days"] input').element.value).toBe('30')
  expect(wrapper.get('[data-setting="idle_grace_minutes"] input').element.value).toBe('')
  expect(wrapper.get('.time-inherits [data-project="alpha"]').text()).toContain('5 min')
  expect(wrapper.get('.time-inherits [data-project="beta"]').text()).toContain('inherits the default')
  expect(wrapper.text()).not.toMatch(/glpat|token:/i)
})

it('says why tracking is off', async () => {
  api.fetchTimeSettings.mockResolvedValue(settings({ people: [],
    tracking: { switch: true, runs: false, problems: [], live: false } }))
  expect((await mounted()).get('.time-settings-state').text()).toContain('nobody is listed')
  api.fetchTimeSettings.mockResolvedValue(settings({
    tracking: { switch: true, runs: false, problems: ['time_pause_hours is unusable (-1)'], live: false } }))
  const broken = await mounted()
  expect(broken.get('.time-settings-problems').text()).toContain('time_pause_hours is unusable')
})

it('switches tracking off and says what the daemon did', async () => {
  api.updateTimeDefaults.mockResolvedValue({ ...settings({ tracking: { switch: false, runs: false, problems: [], live: false } }),
    applied: 'stopped' })
  const wrapper = await mounted()
  await wrapper.getComponent('.time-settings-switch').vm.$emit('update:modelValue', false)
  await flushPromises()
  expect(api.updateTimeDefaults).toHaveBeenCalledWith({ tracking: false })
  expect(wrapper.get('.time-settings-applied').text()).toBe('Time tracking stopped.')
  expect(wrapper.get('.time-settings-state').text()).toContain('switched off')
})

it('adds an unlisted id to a person in one click; new people are added under People and access', async () => {
  const wrapper = await mounted()
  await wrapper.get('.time-unmapped-add').trigger('click')
  await flushPromises()
  document.querySelector('.v-overlay .v-list-item[data-person="sam"]').click()
  await flushPromises()
  expect(api.updateTimePerson).toHaveBeenCalledWith('sam', { add: ['slack:U0NEW'] })
  expect(document.querySelector('.v-overlay .time-unmapped-new')).toBeNull()
})

it('sets the default person, and nobody clears it', async () => {
  const wrapper = await mounted()
  await wrapper.getComponent('.time-settings-default').vm.$emit('update:modelValue', 'sam')
  await flushPromises()
  expect(api.updateTimeDefaults).toHaveBeenLastCalledWith({ default_person: 'sam' })
  await wrapper.getComponent('.time-settings-default').vm.$emit('update:modelValue', '')
  await flushPromises()
  expect(api.updateTimeDefaults).toHaveBeenLastCalledWith({ default_person: null })
})

it('saves only the defaults that changed, an emptied one as null, and marks the card unsaved meanwhile', async () => {
  const wrapper = await mounted()
  expect(button(wrapper, 'Save').attributes('disabled')).toBeDefined()
  await wrapper.get('[data-setting="idle_grace_minutes"] input').setValue('20')
  await wrapper.get('[data-setting="title_max_age_days"] input').setValue('')
  expect(wrapper.emitted('state').at(-1)).toEqual([{ dirty: true, saving: false }])
  expect(wrapper.find('.settings-unsaved').exists()).toBe(true)
  await button(wrapper, 'Save').trigger('click')
  await flushPromises()
  expect(api.updateTimeDefaults).toHaveBeenCalledWith({ idle_grace_minutes: '20', title_max_age_days: null })
  expect(wrapper.get('.time-settings-applied').text()).toBe('Applied to the running daemon.')
})

it('sends the count-actions switch as true, false, or null for the default (#753)', async () => {
  const wrapper = await mounted()
  const select = wrapper.findAllComponents({ name: 'VSelect' })
    .find(item => item.attributes('data-setting') === 'count_actions')
  expect(select.props('items').map(item => item.title)).toEqual(['Default (on)', 'On', 'Off'])
  expect(select.text()).toContain('default on')
  await select.vm.$emit('update:modelValue', 'false')
  await button(wrapper, 'Save').trigger('click')
  await flushPromises()
  expect(api.updateTimeDefaults).toHaveBeenCalledWith({ count_actions: false })
})

it('shows the daemon\'s refusal and keeps the edit', async () => {
  api.updateTimeDefaults.mockRejectedValue(Object.assign(new Error('idle_grace_minutes: an automatic stop needs at least a minute of grace'), { status: 400 }))
  const wrapper = await mounted()
  await wrapper.get('[data-setting="idle_grace_minutes"] input').setValue('0')
  await button(wrapper, 'Save').trigger('click')
  await flushPromises()
  expect(wrapper.get('.time-defaults-error').text()).toContain('at least a minute')
  expect(wrapper.get('[data-setting="idle_grace_minutes"] input').element.value).toBe('0')
})

it('is a section of the platform settings, read only once it is opened', async () => {
  api.fetchPlatformSettings.mockResolvedValue({})
  api.fetchConversationRequests.mockResolvedValue({ requests: [] })
  const wrapper = mountPane(PlatformSettings, { state: { runs: [] }, projects: [], slots: [] })
  await flushPromises()
  expect(api.fetchTimeSettings).not.toHaveBeenCalled()
  await wrapper.get('.settings-nav-item[data-section="time"]').trigger('click')
  await flushPromises()
  expect(api.fetchTimeSettings).toHaveBeenCalledTimes(1)
  expect(wrapper.get('[data-panel="time"]').text()).toContain('People')
})

it('keeps an unsaved default when a people edit or the switch answers', async () => {
  const wrapper = await mounted()
  await wrapper.get('[data-setting="idle_grace_minutes"] input').setValue('20')
  await wrapper.getComponent('.time-settings-switch').vm.$emit('update:modelValue', false)
  await flushPromises()
  expect(api.updateTimeDefaults).toHaveBeenCalledWith({ tracking: false })
  expect(wrapper.get('[data-setting="idle_grace_minutes"] input').element.value).toBe('20')
  expect(wrapper.find('.settings-unsaved').exists()).toBe(true)
})

it('keeps a default typed while the save was in flight, still unsaved', async () => {
  let answer
  api.updateTimeDefaults.mockReturnValue(new Promise(resolve => { answer = resolve }))
  const wrapper = await mounted()
  await wrapper.get('[data-setting="idle_grace_minutes"] input').setValue('20')
  await button(wrapper, 'Save').trigger('click')
  await wrapper.get('[data-setting="idle_grace_minutes"] input').setValue('25')
  answer({ ...settings({ defaults: { ...settings().defaults,
    idle_grace_minutes: number(20, { minimum: 1, source: 'config.json', stored: 20 }) } }), applied: 'updated' })
  await flushPromises()
  expect(api.updateTimeDefaults).toHaveBeenCalledWith({ idle_grace_minutes: '20' })
  expect(wrapper.get('[data-setting="idle_grace_minutes"] input').element.value).toBe('25')
  expect(wrapper.find('.settings-unsaved').exists()).toBe(true)
})

it('offers only tracked people as the default person, and counts the rest (#777)', async () => {
  api.fetchTimeSettings.mockResolvedValue(settings({ people: [
    { key: 'pat', name: 'Pat', slack: ['U0PAT'] },
    { key: 'sam', name: 'Sam', slack: ['U0SAM'], track_time: false },
  ] }))
  const wrapper = await mounted()
  const items = wrapper.getComponent('.time-settings-default').props('items').map(item => item.value)
  expect(items).toEqual(['', 'pat'])
  expect(wrapper.get('.time-settings-people-moved').text()).toContain('2 listed, 1 not tracked.')
})

it('still shows a hand-edited default person who is not tracked, marked so', async () => {
  api.fetchTimeSettings.mockResolvedValue(settings({ people: [
    { key: 'pat', name: 'Pat', slack: ['U0PAT'], track_time: false },
    { key: 'sam', name: 'Sam', slack: ['U0SAM'] },
  ] }))
  const wrapper = await mounted()
  const items = wrapper.getComponent('.time-settings-default').props('items')
  expect(items.map(item => item.value)).toEqual(['', 'pat', 'sam'])
  expect(items[1].title).toBe('Pat (not tracked)')
})
