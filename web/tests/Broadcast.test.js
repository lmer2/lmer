// Issue 782: the header's send-one-message-to-every-assistant dialog.
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import BroadcastAssistants from '../src/components/BroadcastAssistants.vue'
import { fetchBroadcast, sendBroadcast } from '../src/api.js'
import { mountPane } from './mount.js'

vi.mock('../src/api.js', () => ({ fetchBroadcast: vi.fn(), sendBroadcast: vi.fn() }))

const target = (id, name, running = true) => ({
  workspace_id: id, project_name: name, session_id: running ? `s-${id}` : null,
  generation: 1, lifecycle: running ? 'running' : 'stopped', running,
})
const listing = () => ({
  targets: [target('orchard', 'Orchard'), target('lantern', 'Lantern'), target('harbor', 'Harbor', false)],
  text_limit: 16384,
})
let wrapper

beforeEach(() => {
  vi.clearAllMocks()
  fetchBroadcast.mockResolvedValue(listing())
  sendBroadcast.mockImplementation(async (text, ids) => ({
    broadcast: 'abcd1234',
    targets: listing().targets.map((row) => {
      let outcome = 'not_running'
      if (row.running) outcome = ids.includes(row.workspace_id) ? 'delivered' : 'not_selected'
      return { ...row, outcome, message_id: outcome === 'delivered' ? `m-${row.workspace_id}` : null, detail: null }
    }),
  }))
})

afterEach(() => {
  wrapper?.unmount()
  document.body.innerHTML = ''
})

const dialog = () => document.querySelector('.broadcast-dialog')
const action = (label) => [...dialog().querySelectorAll('button')].find((node) => node.textContent.trim() === label)
const boxes = () => [...dialog().querySelectorAll('input[type="checkbox"]')]

async function openModal(props = {}) {
  wrapper = mountPane(BroadcastAssistants, props)
  await wrapper.get('button.broadcast').trigger('click')
  await flushPromises()
}

async function type(text) {
  const field = dialog().querySelector('textarea')
  field.value = text
  field.dispatchEvent(new Event('input'))
  await flushPromises()
}

it('is a labelled header button that ticks every running project and greys the rest', async () => {
  await openModal()
  expect(wrapper.get('button.broadcast').attributes('aria-label')).toBe('Send a message to every Ratchet')
  expect(boxes().map((box) => box.checked)).toEqual([true, true])
  const text = dialog().textContent
  expect(text).toContain('Orchard')
  expect(text).toContain('Lantern')
  expect(text).toContain('Harbor · not running, not sent')
})

it('cannot send an empty message', async () => {
  await openModal()
  expect(action('send to 2').disabled).toBe(true)
  await type('   ')
  expect(action('send to 2').disabled).toBe(true)
})

it('sends the text as typed to the ticked projects and shows a receipt for each', async () => {
  await openModal()
  await type('usage limit resets at 21:00\nhold new runs')
  boxes()[0].click()
  await flushPromises()
  action('send to 1').click()
  await flushPromises()
  expect(sendBroadcast).toHaveBeenCalledWith('usage limit resets at 21:00\nhold new runs', ['lantern'])
  const states = Object.fromEntries([...dialog().querySelectorAll('[data-state]')]
    .map((row) => [row.textContent.trim().split(':')[0], row.dataset.state]))
  expect(states).toEqual({ Orchard: 'not_selected', Lantern: 'delivered', Harbor: 'not_running' })
  expect(dialog().textContent).toContain('not running, not sent')
  expect(action('close')).toBeDefined()
})

it('says why a project was not reached', async () => {
  sendBroadcast.mockResolvedValue({
    broadcast: 'abcd1234',
    targets: [{ ...target('orchard', 'Orchard'), outcome: 'failed', message_id: null, detail: "bus refused the record (text refused)" }],
  })
  await openModal()
  await type('hello')
  action('send to 2').click()
  await flushPromises()
  expect(dialog().textContent).toContain('not sent')
  expect(dialog().textContent).toContain('bus refused the record (text refused)')
})

it('cannot send when nothing is running or nothing is ticked', async () => {
  await openModal()
  await type('hello')
  boxes()[0].click()
  await flushPromises()
  boxes()[1].click()
  await flushPromises()
  expect(action('send to 0').disabled).toBe(true)
  wrapper.unmount()
  document.body.innerHTML = ''
  fetchBroadcast.mockResolvedValue({ targets: [target('harbor', 'Harbor', false)], text_limit: 16384 })
  await openModal()
  await type('hello')
  expect(action('send to 0').disabled).toBe(true)
  expect(dialog().textContent).toContain('No Ratchet is running.')
})

it('starts clean each time it opens', async () => {
  await openModal()
  await type('hello')
  action('send to 2').click()
  await flushPromises()
  action('close').click()
  await flushPromises()
  await wrapper.get('button.broadcast').trigger('click')
  await flushPromises()
  expect(dialog().querySelector('textarea').value).toBe('')
  expect(boxes().map((box) => box.checked)).toEqual([true, true])
})

it('is a labelled button in a page body when asked to be', async () => {
  await openModal({ block: true })
  expect(wrapper.get('button.broadcast').text()).toBe('Send a message to every Ratchet')
  expect(dialog().textContent).toContain('Orchard')
})

it('shows a refused send as a problem and keeps the message to try again', async () => {
  sendBroadcast.mockRejectedValue(new Error('workspace_ids is empty: tick at least one project'))
  await openModal()
  await type('hello')
  action('send to 2').click()
  await flushPromises()
  expect(dialog().querySelector('[role="alert"]').textContent).toContain('tick at least one project')
  expect(dialog().querySelector('[data-state]')).toBeNull()
  expect(dialog().querySelector('textarea').value).toBe('hello')
})

it('sends once however often it is pressed while a send is in flight', async () => {
  let answer
  const reply = sendBroadcast.getMockImplementation()
  sendBroadcast.mockImplementation((text, ids) => new Promise((resolve) => { answer = () => resolve(reply(text, ids)) }))
  await openModal()
  await type('hello')
  const button = action('send to 2')
  button.click()
  button.click()
  button.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter' }))
  button.click()
  await flushPromises()
  answer()
  await flushPromises()
  expect(sendBroadcast).toHaveBeenCalledTimes(1)
})

it('refuses a message over the limit instead of cutting it', async () => {
  fetchBroadcast.mockResolvedValue({ ...listing(), text_limit: 10 })
  await openModal()
  await type('eleven char')
  expect(dialog().querySelector('textarea').value).toBe('eleven char')
  expect(dialog().textContent).toContain('over the 10 character limit')
  expect(action('send to 2').disabled).toBe(true)
})

it('tells the operator to check the chat when delivery is uncertain', async () => {
  sendBroadcast.mockResolvedValue({
    broadcast: 'abcd1234',
    targets: [{ ...target('orchard', 'Orchard'), outcome: 'uncertain', message_id: null, detail: 'its session did not answer' }],
  })
  await openModal()
  await type('hello')
  action('send to 2').click()
  await flushPromises()
  expect(dialog().textContent).toContain('may not have arrived — check its chat before sending again')
})

it('keeps no text after the receipts come back, and nothing at all once closed', async () => {
  await openModal()
  await type('operator-only message')
  action('send to 2').click()
  await flushPromises()
  const state = wrapper.vm
  expect(state.text).toBe('')
  expect(state.sent.targets.length).toBe(3)
  action('close').click()
  await flushPromises()
  expect([state.text, state.ticked, state.targets, state.sent]).toEqual(['', [], [], null])
})

it('does not refill a dialog closed before its listing arrived', async () => {
  let answer
  fetchBroadcast.mockImplementation(() => new Promise((resolve) => { answer = () => resolve(listing()) }))
  wrapper = mountPane(BroadcastAssistants, {})
  await wrapper.get('button.broadcast').trigger('click')
  await flushPromises()
  action('cancel').click()
  await flushPromises()
  answer()
  await flushPromises()
  expect([wrapper.vm.targets, wrapper.vm.ticked, wrapper.vm.loading]).toEqual([[], [], false])
})

it('drops receipts that arrive after the dialog was closed', async () => {
  let answer
  const reply = sendBroadcast.getMockImplementation()
  sendBroadcast.mockImplementation((text, ids) => new Promise((resolve) => { answer = () => resolve(reply(text, ids)) }))
  await openModal()
  await type('hello')
  action('send to 2').click()
  await flushPromises()
  action('cancel').click()
  await flushPromises()
  answer()
  await flushPromises()
  expect([wrapper.vm.text, wrapper.vm.sent, wrapper.vm.sending]).toEqual(['', null, false])
})

it('counts characters, not UTF-16 units, against the limit', async () => {
  fetchBroadcast.mockResolvedValue({ ...listing(), text_limit: 4 })
  await openModal()
  await type('🙂🙂🙂🙂')
  expect(action('send to 2').disabled).toBe(false)
  await type('🙂🙂🙂🙂🙂')
  expect(action('send to 2').disabled).toBe(true)
})
