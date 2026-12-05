import { beforeEach, expect, it, vi } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import PeopleAccess from '../src/components/PeopleAccess.vue'
import PlatformSettings from '../src/components/PlatformSettings.vue'
import * as api from '../src/api.js'
import { mountPane } from './mount.js'

vi.mock('../src/api.js', async importOriginal => ({
  ...await importOriginal(), fetchAccess: vi.fn(), lookupAccount: vi.fn(), addPerson: vi.fn(), updatePerson: vi.fn(),
  removePerson: vi.fn(), addGrant: vi.fn(), updateGrant: vi.fn(), removeGrant: vi.fn(),
  fetchPlatformSettings: vi.fn(), fetchConversationRequests: vi.fn(),
  beginTotp: vi.fn(), confirmTotp: vi.fn(), removeTotp: vi.fn(), fetchAccessAudit: vi.fn(), clearHostStop: vi.fn(),
  setPersonLimits: vi.fn(),
}))

const FULL = ['converse', 'time', 'answer', 'steer', 'start', 'lifecycle', 'operator']

function access(overrides = {}) {
  return {
    projects_mode: true,
    grants_active: true,
    people: [
      { key: 'alex', name: 'Alex', slack: ['U0ALEX0001'], matrix: ['@alex:example.org'] },
      { key: 'robin', name: 'Robin', slack: ['U0ROBIN001'], matrix: [] },
    ],
    people_problems: [],
    grants: [
      { id: 1, person: 'alex', place: 'any', label: 'any channel', scopes: [...FULL, 'host'] },
      { id: 2, person: 'robin', place: 'channel', label: '#proj-alpha', transport: 'slack', conversation: 'C0ALPHA001',
        project_id: 'alpha', project_name: 'alpha', routed: true, scopes: ['converse'] },
      { id: 3, person: 'robin', place: 'channel', label: '#new', transport: 'slack', conversation: 'C0NEW00001',
        project_id: 'general', project_name: 'General', routed: false, scopes: ['converse'] },
    ],
    env_lists: [
      { name: 'LMER_SLACK_DM_ALLOWED_USERS', set: true, status: 'dm_only' },
      { name: 'LMER_MATRIX_ALLOWED_USERS', set: false, status: 'dm_only' },
      { name: 'LMER_MATRIX_OPERATOR_USERS', set: true, status: 'ignored' },
    ],
    ...overrides,
  }
}

beforeEach(() => {
  vi.clearAllMocks()
  api.fetchAccess.mockResolvedValue(access())
  api.fetchAccessAudit.mockResolvedValue({ rows: [] })
  for (const call of ['addPerson', 'updatePerson', 'removePerson', 'addGrant', 'updateGrant', 'removeGrant',
    'setPersonLimits']) {
    api[call].mockResolvedValue(access())
  }
})

async function mounted() {
  const wrapper = mountPane(PeopleAccess, {})
  await flushPromises()
  return wrapper
}

it('lists people, their grants, where a channel grant reaches, and what each set env list still decides', async () => {
  const wrapper = await mounted()
  expect(wrapper.findAll('.people-row').map(row => row.attributes('data-person'))).toEqual(['alex', 'robin'])
  expect(wrapper.get('.grant-row[data-grant="1"]').text()).toContain('Any channel')
  expect(wrapper.get('.grant-row[data-grant="1"]').text()).toContain('host')
  expect(wrapper.get('.grant-row[data-grant="2"]').text()).toContain('#proj-alpha → alpha')
  expect(wrapper.find('.grant-row[data-grant="2"] .grant-unrouted').exists()).toBe(false)
  expect(wrapper.get('.grant-row[data-grant="3"] .grant-unrouted').text()).toContain('mentions here reach General')
  expect(wrapper.get('[data-env="LMER_SLACK_DM_ALLOWED_USERS"]').text()).toContain('direct messages only')
  expect(wrapper.get('[data-env="LMER_MATRIX_OPERATOR_USERS"]').text()).toContain('ignored')
  expect(wrapper.get('[data-env="LMER_MATRIX_OPERATOR_USERS"]').text()).toContain('except in runs launched from a shell')
  expect(wrapper.find('[data-env="LMER_MATRIX_ALLOWED_USERS"]').exists()).toBe(false)
})

it('adds a person from the account Slack confirmed', async () => {
  api.lookupAccount.mockResolvedValue({ account: { transport: 'slack', id: 'U0SAM00001', handle: 'sam', name: 'Sam S' } })
  const wrapper = await mounted()
  await wrapper.get('.people-new').trigger('click')
  await wrapper.get('.people-lookup-query input').setValue('@sam')
  await wrapper.get('.people-lookup-run').trigger('click')
  await flushPromises()
  expect(api.lookupAccount).toHaveBeenCalledWith('slack', '@sam')
  expect(wrapper.get('.people-lookup-found').text()).toContain('U0SAM00001')
  await wrapper.get('.people-lookup-use').trigger('click')
  await wrapper.get('.people-add-save').trigger('click')
  await flushPromises()
  expect(api.addPerson).toHaveBeenCalledWith({ key: 'sam', name: 'Sam S', slack: ['U0SAM00001'], matrix: [],
    track_time: false })
  expect(wrapper.find('.people-add').exists()).toBe(false)
})

it('shows why a lookup failed and opens the id fields', async () => {
  api.lookupAccount.mockRejectedValue(Object.assign(new Error('The Slack bot token lacks users:read.'), { status: 422 }))
  const wrapper = await mounted()
  await wrapper.get('.people-new').trigger('click')
  expect(wrapper.find('.people-add-slack').exists()).toBe(false)
  await wrapper.get('.people-lookup-query input').setValue('sam')
  await wrapper.get('.people-lookup-run').trigger('click')
  await flushPromises()
  expect(wrapper.get('.people-lookup-error').text()).toContain('users:read')
  expect(wrapper.find('.people-add-slack').exists()).toBe(true)
})

it('asks before removing a person and says their grants go too', async () => {
  const wrapper = await mounted()
  await wrapper.get('.people-row[data-person="robin"] .people-remove').trigger('click')
  expect(api.removePerson).not.toHaveBeenCalled()
  expect(wrapper.get('.people-confirm').text()).toContain('grants go too')
  await wrapper.get('.people-remove-confirm').trigger('click')
  await flushPromises()
  expect(api.removePerson).toHaveBeenCalledWith('robin')
})

it('grants a channel with a preset, keeping host only when ticked', async () => {
  const wrapper = await mounted()
  const robin = wrapper.get('.grants-person[data-person="robin"]')
  await robin.get('.grant-new').trigger('click')
  await wrapper.get('.grant-channel input').setValue(' #proj-beta ')
  await wrapper.get('.grant-add .grant-preset-collaborator').trigger('click')
  expect(wrapper.emitted('state').at(-1)).toEqual([{ dirty: true, saving: false }])
  await wrapper.get('.grant-add-save').trigger('click')
  await flushPromises()
  expect(api.addGrant).toHaveBeenCalledWith({ person: 'robin', place: 'channel', channel: '#proj-beta',
    scopes: ['converse', 'time', 'answer', 'steer'] })
  expect(wrapper.find('.grant-add').exists()).toBe(false)
})

it('changes a grant\'s scopes and keeps host through a preset', async () => {
  const wrapper = await mounted()
  await wrapper.get('.grant-row[data-grant="1"] .grant-change').trigger('click')
  await wrapper.get('.grant-row[data-grant="1"] .grant-preset-conversational').trigger('click')
  await wrapper.get('.grant-change-save').trigger('click')
  await flushPromises()
  expect(api.updateGrant).toHaveBeenCalledWith(1, ['converse', 'host'])
})

it('removes a grant', async () => {
  const wrapper = await mounted()
  await wrapper.get('.grant-row[data-grant="3"] .grant-remove').trigger('click')
  await flushPromises()
  expect(api.removeGrant).toHaveBeenCalledWith(3)
})

it('says grants need projects mode, and offers none without it', async () => {
  api.fetchAccess.mockResolvedValue(access({ projects_mode: false, grants_active: false, grants: [] }))
  const wrapper = await mounted()
  expect(wrapper.get('.grants-need-projects').text()).toContain('projects mode')
  expect(wrapper.find('.grant-new').exists()).toBe(false)
})

it('shows the daemon\'s refusal and keeps the form', async () => {
  api.addGrant.mockRejectedValue(Object.assign(new Error('robin already has a grant for #proj-alpha'), { status: 409 }))
  const wrapper = await mounted()
  await wrapper.get('.grants-person[data-person="robin"] .grant-new').trigger('click')
  await wrapper.get('.grant-channel input').setValue('#proj-alpha')
  await wrapper.get('.grant-add .grant-preset-conversational').trigger('click')
  await wrapper.get('.grant-add-save').trigger('click')
  await flushPromises()
  expect(wrapper.get('.people-access-error').text()).toContain('already has a grant')
  expect(wrapper.find('.grant-add').exists()).toBe(true)
})

it('is a section of the platform settings, read only once it is opened', async () => {
  api.fetchPlatformSettings.mockResolvedValue({})
  api.fetchConversationRequests.mockResolvedValue({ requests: [] })
  const wrapper = mountPane(PlatformSettings, { state: { runs: [] }, projects: [], slots: [] })
  await flushPromises()
  expect(api.fetchAccess).not.toHaveBeenCalled()
  await wrapper.get('.settings-nav-item[data-section="people"]').trigger('click')
  await flushPromises()
  expect(api.fetchAccess).toHaveBeenCalledTimes(1)
  expect(wrapper.get('[data-panel="people"]').text()).toContain('Grants')
})

it('says what each set list decides, and before the first grant warns what saving one does', async () => {
  api.fetchAccess.mockResolvedValue(access({ grants_active: false, grants: [], env_lists: [
    { name: 'LMER_SLACK_DM_ALLOWED_USERS', set: true, status: 'governs' },
    { name: 'LMER_MATRIX_OPERATOR_USERS', set: true, status: 'governs' },
  ] }))
  const wrapper = await mounted()
  expect(wrapper.get('[data-env="LMER_SLACK_DM_ALLOWED_USERS"]').text()).toContain('who may mention the assistant on Slack')
  expect(wrapper.get('[data-env="LMER_MATRIX_OPERATOR_USERS"]').text()).toContain('operator-only questions in Matrix threads')
  expect(wrapper.get('.grants-first').text()).toContain('for good')
  expect(wrapper.text()).not.toContain('the assistant does not answer them')
})

it('says a person without grants gets no answer only once grants decide', async () => {
  api.fetchAccess.mockResolvedValue(access({ grants: access().grants.filter(grant => grant.person !== 'robin') }))
  const wrapper = await mounted()
  expect(wrapper.get('.grants-person[data-person="robin"]').text()).toContain('the assistant does not answer them')
  expect(wrapper.find('.grants-first').exists()).toBe(false)
})

it('lists grants left for people no longer listed, and removes one', async () => {
  api.fetchAccess.mockResolvedValue(access({ grants: [...access().grants,
    { id: 9, person: 'gone', place: 'any', label: 'any channel', scopes: ['converse'] }] }))
  const wrapper = await mounted()
  expect(wrapper.get('.grant-orphan[data-grant="9"]').text()).toContain('gone')
  await wrapper.get('.grant-orphan[data-grant="9"] .grant-orphan-remove').trigger('click')
  await flushPromises()
  expect(api.removeGrant).toHaveBeenCalledWith(9)
})

it('calls nothing an orphan while the people list has a problem', async () => {
  api.fetchAccess.mockResolvedValue(access({ people: [], people_problems: ['two people share an id'] }))
  const wrapper = await mounted()
  expect(wrapper.find('.grants-orphans').exists()).toBe(false)
  expect(wrapper.get('.people-problems').text()).toContain('two people share an id')
})

it('enrolls a one-time code from a QR code and saves it only with a confirming code', async () => {
  const secret = 'JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP'
  api.beginTotp.mockResolvedValue({ enrollment: { secret, uri: `otpauth://totp/lmer:robin@lmer?secret=${secret}`,
    digits: 6, period: 30, expires_in: 600 } })
  const enrolled = access()
  enrolled.people[1] = { ...enrolled.people[1], totp: true }
  api.confirmTotp.mockResolvedValue(enrolled)
  const wrapper = await mounted()
  await wrapper.get('.people-row[data-person="robin"] .people-totp').trigger('click')
  await flushPromises()
  await vi.dynamicImportSettled()
  await flushPromises()
  expect(api.beginTotp).toHaveBeenCalledWith('robin')
  const panel = wrapper.get('.people-totp-enroll')
  expect(panel.get('.people-totp-secret').text()).toBe(secret)
  const qr = panel.get('img.people-totp-qr').attributes('src')
  expect(qr.startsWith('data:image/svg+xml;charset=utf-8,')).toBe(true)
  expect(decodeURIComponent(qr)).toContain('<svg')
  expect(panel.get('.people-totp-save').attributes('disabled')).toBeDefined()
  await panel.get('.people-totp-code input').setValue('123456')
  await panel.get('.people-totp-save').trigger('click')
  await flushPromises()
  expect(api.confirmTotp).toHaveBeenCalledWith('robin', '123456')
  expect(wrapper.find('.people-totp-enroll').exists()).toBe(false)
  expect(wrapper.find('.people-row[data-person="robin"] .people-totp-on').exists()).toBe(true)
})

it('lists the host audit, newest first, with a label for every event this slice writes', async () => {
  api.fetchAccessAudit.mockResolvedValue({ rows: [
    { id: 4, at: '2026-11-27T10:06:00Z', person: 'alex', event: 'unlock_blocked', via: 'matrix' },
    { id: 3, at: '2026-11-27T10:05:00Z', person: 'alex', event: 'ended_no_host', via: 'slack' },
    { id: 2, at: '2026-11-27T10:01:00Z', person: 'alex', event: 'locked', via: 'slack' },
    { id: 1, at: '2026-11-27T10:00:00Z', person: 'alex', event: 'unlocked', via: 'slack' },
  ] })
  const wrapper = await mounted()
  const rows = wrapper.findAll('.host-audit-row')
  expect(rows.map(row => row.attributes('data-event'))).toEqual(['unlock_blocked', 'ended_no_host', 'locked', 'unlocked'])
  expect(rows[0].text()).toContain('a code sent while codes are stopped (matrix)')
  expect(rows[1].text()).toContain('unlock ended: host no longer granted (slack)')
  expect(rows[3].text()).toContain('unlocked host (slack)')
  expect(wrapper.text()).not.toContain('each call')
})

it('shows a wrong-code stop, says what to do, and clears it only on the operator\'s click', async () => {
  const stopped = access()
  stopped.people[1] = { ...stopped.people[1], totp: true, host_stopped: true }
  api.fetchAccess.mockResolvedValue(stopped)
  api.fetchAccessAudit.mockResolvedValue({ rows: [
    { id: 2, at: '2026-11-27T10:00:00Z', person: 'robin', event: 'stopped', via: 'slack' },
    { id: 1, at: '2026-11-27T09:59:00Z', person: 'robin', event: 'unlock_refused', via: 'slack' },
  ] })
  api.clearHostStop.mockResolvedValue(access())
  const wrapper = await mounted()
  const notice = wrapper.get('.people-host-stops').text()
  expect(notice).toContain('robin')
  expect(notice).toContain('until you clear the stop')
  expect(wrapper.find('.people-row[data-person="alex"] .people-host-stop').exists()).toBe(false)
  expect(wrapper.get('.host-audit-row[data-event="stopped"]').text()).toContain('codes stopped after too many wrong ones')
  expect(api.clearHostStop).not.toHaveBeenCalled()
  api.fetchAccess.mockResolvedValue(access())
  api.fetchAccessAudit.mockResolvedValue({ rows: [
    { id: 3, at: '2026-11-27T10:05:00Z', person: 'robin', event: 'stop_cleared', via: 'slack' },
  ] })
  await wrapper.get('.people-row[data-person="robin"] .people-host-stop').trigger('click')
  await flushPromises()
  expect(api.clearHostStop).toHaveBeenCalledWith('robin')
  expect(wrapper.find('.people-host-stops').exists()).toBe(false)
  expect(wrapper.get('.host-audit-row[data-event="stop_cleared"]').text()).toContain('stop cleared by the operator')
})

// --- run limits (#764) -----------------------------------------------------------

function withLimits(limits, liveRuns = 0) {
  const base = access()
  return { ...base, people: base.people.map(person => (person.key === 'robin'
    ? { ...person, limits, live_runs: liveRuns }
    : { ...person, limits: { per_channel: null, total: null }, live_runs: 0 })) }
}

it('shows each person\'s run limits, with no limit as the default', async () => {
  api.fetchAccess.mockResolvedValue(withLimits({ per_channel: 2, total: 5 }, 3))
  const wrapper = await mounted()
  expect(wrapper.get('.person-limits[data-person="alex"] .limit-line').text()).toBe('Live runs: no limit')
  expect(wrapper.find('.person-limits[data-person="alex"] .limit-clear').exists()).toBe(false)
  expect(wrapper.get('.person-limits[data-person="robin"] .limit-line').text())
    .toBe('Live runs: 2 per channel, 5 in total (3 live now)')
})

it('saves run limits, an empty field as no limit and 0 as none', async () => {
  api.fetchAccess.mockResolvedValue(withLimits({ per_channel: null, total: null }))
  const wrapper = await mounted()
  await wrapper.get('.person-limits[data-person="robin"] .limit-change').trigger('click')
  await wrapper.get('.limit-per-channel input').setValue('')
  await wrapper.get('.limit-total input').setValue('0')
  await wrapper.get('.limit-save').trigger('click')
  await flushPromises()
  expect(api.setPersonLimits).toHaveBeenCalledWith('robin', { per_channel: null, total: 0 })
  expect(wrapper.find('.limit-save').exists()).toBe(false)
})

it('refuses to save a limit that is not a whole number', async () => {
  api.fetchAccess.mockResolvedValue(withLimits({ per_channel: null, total: null }))
  const wrapper = await mounted()
  await wrapper.get('.person-limits[data-person="robin"] .limit-change').trigger('click')
  await wrapper.get('.limit-total input').setValue('-1')
  expect(wrapper.get('.limit-save').attributes('disabled')).toBeDefined()
  await wrapper.get('.limit-total input').setValue('2.5')
  expect(wrapper.get('.limit-save').attributes('disabled')).toBeDefined()
  expect(api.setPersonLimits).not.toHaveBeenCalled()
})

it('takes a person\'s limits off in one click', async () => {
  api.fetchAccess.mockResolvedValue(withLimits({ per_channel: 1, total: 2 }))
  const wrapper = await mounted()
  await wrapper.get('.person-limits[data-person="robin"] .limit-clear').trigger('click')
  await flushPromises()
  expect(api.setPersonLimits).toHaveBeenCalledWith('robin', { per_channel: null, total: null })
})

it('offers no run limits without projects mode', async () => {
  api.fetchAccess.mockResolvedValue({ ...withLimits({ per_channel: 1, total: 2 }), projects_mode: false })
  const wrapper = await mounted()
  expect(wrapper.find('.person-limits').exists()).toBe(false)
})

it('says limits wait for grants to be active', async () => {
  api.fetchAccess.mockResolvedValue({ ...withLimits({ per_channel: 1, total: 2 }), grants_active: false })
  const wrapper = await mounted()
  expect(wrapper.get('.person-limits[data-person="robin"] .limit-line').text())
    .toBe('Live runs: 1 per channel, 2 in total (enforced once grants are active)')
})

// --- time tracking (#777) ---------------------------------------------------------

const switchOf = (wrapper, key) => wrapper.get(`.people-row[data-person="${key}"] .people-track input`)

it('shows whose time is tracked, people listed before the flag included', async () => {
  api.fetchAccess.mockResolvedValue(access({ default_person: 'alex', people: [
    { key: 'alex', name: 'Alex', slack: [], matrix: [] },
    { key: 'robin', name: 'Robin', slack: [], matrix: [], track_time: false },
  ] }))
  const wrapper = await mounted()
  expect(switchOf(wrapper, 'alex').element.checked).toBe(true)
  expect(switchOf(wrapper, 'robin').element.checked).toBe(false)
  expect(wrapper.find('.people-row[data-person="alex"] .people-not-tracked').exists()).toBe(false)
  expect(wrapper.get('.people-row[data-person="robin"] .people-not-tracked').text()).toBe('time not tracked')
})

it('turns a person\'s time tracking off and on', async () => {
  api.fetchAccess.mockResolvedValue(access({ default_person: 'alex' }))
  const wrapper = await mounted()
  await switchOf(wrapper, 'robin').setValue(false)
  await flushPromises()
  expect(api.updatePerson).toHaveBeenCalledWith('robin', { track_time: false })
})

it('never lets the operator turn off the person they act as', async () => {
  api.fetchAccess.mockResolvedValue(access({ default_person: 'alex' }))
  const wrapper = await mounted()
  expect(switchOf(wrapper, 'alex').element.disabled).toBe(true)
  expect(wrapper.get('.people-row[data-person="alex"] .people-track-cell').attributes('title'))
    .toContain('always tracked')
  expect(switchOf(wrapper, 'robin').element.disabled).toBe(false)
})

it('adds a new person untracked unless the operator turns it on, and the first one tracked', async () => {
  const wrapper = await mounted()
  await wrapper.get('.people-new').trigger('click')
  await wrapper.get('.people-manual').trigger('click')
  expect(wrapper.get('.people-add-track input').element.checked).toBe(false)
  expect(wrapper.get('.people-add-track').text()).toContain('Off by default')
  await wrapper.get('.people-key input').setValue('sam')
  await wrapper.get('.people-add-track input').setValue(true)
  await wrapper.get('.people-add-save').trigger('click')
  await flushPromises()
  expect(api.addPerson).toHaveBeenCalledWith(expect.objectContaining({ key: 'sam', track_time: true }))

  api.fetchAccess.mockResolvedValue(access({ people: [], grants: [] }))
  const empty = await mounted()
  await empty.get('.people-new').trigger('click')
  expect(empty.get('.people-add-track input').element.checked).toBe(true)
  expect(empty.get('.people-add-track input').element.disabled).toBe(true)
})
