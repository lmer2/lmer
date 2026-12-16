// Issue 448: the chat pane's standing-orders button, its badge and its menu.
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import TemporaryOrders from '../src/components/TemporaryOrders.vue'
import { addTemporaryOrder, editTemporaryOrder, fetchTemporaryOrders, removeTemporaryOrder } from '../src/api.js'
import { mountPane } from './mount.js'

vi.mock('../src/api.js', () => ({
  fetchTemporaryOrders: vi.fn(), addTemporaryOrder: vi.fn(), editTemporaryOrder: vi.fn(), removeTemporaryOrder: vi.fn(),
}))

const order = (id, title, extra = {}) => ({
  id, title, text: `${title} — the rule`, scope: 'project', workspace_id: 'alpha', expires_at: null,
  created_at: '2026-12-15T10:00:00Z', updated_at: '2026-12-15T10:00:00Z', author: 'operator',
  updated_by: 'operator', version: 1, active: true, ...extra,
})
const ORDERS = [
  order('a1', 'Weekly limit: dev runs on astra', { scope: 'all', workspace_id: null, expires_at: '2099-12-18T23:59:59Z' }),
  order('b2', 'Freeze prep-release merges'),
  order('c3', 'Release week rules', { expires_at: '2026-12-02T23:59:59Z', active: false, version: 3 }),
]
let wrapper

beforeEach(() => {
  vi.clearAllMocks()
  fetchTemporaryOrders.mockResolvedValue({ orders: ORDERS })
  addTemporaryOrder.mockResolvedValue({ order: order('d4', 'New') })
  editTemporaryOrder.mockResolvedValue({ order: ORDERS[1] })
  removeTemporaryOrder.mockResolvedValue({ order: ORDERS[1] })
})

afterEach(() => {
  wrapper?.unmount()
  document.body.innerHTML = ''
})

const button = () => wrapper.get('button.temporary-orders')
const inDocument = (selector) => [...document.querySelectorAll(selector)]
const line = (title) => inDocument('.order-line').find((node) => node.textContent.includes(title))
const entry = (label) => inDocument('.order-actions .v-list-item').find((node) => node.textContent.trim() === label)

async function mountButton(props = {}) {
  wrapper = mountPane(TemporaryOrders, { workspaceId: 'alpha', count: 2, ...props })
  await flushPromises()
}

async function openMenu() {
  await button().trigger('click')
  await flushPromises()
}

async function openLine(title) {
  line(title).click()
  await flushPromises()
}

async function typeInto(selector, value) {
  const field = document.querySelector(`${selector} input, ${selector} textarea`)
  field.value = value
  field.dispatchEvent(new Event('input'))
  await flushPromises()
}

it('shows no badge and the plain label while nothing is in force', async () => {
  await mountButton({ count: 0 })
  expect(button().attributes('aria-label')).toBe('standing orders')
  expect(wrapper.find('.orders-badge').exists()).toBe(false)
})

it('counts the orders in force on the button, with no request of its own', async () => {
  await mountButton()
  expect(button().attributes('aria-label')).toBe('standing orders — 2 temporary orders in force')
  expect(wrapper.get('.orders-badge').text()).toContain('2')
  expect(fetchTemporaryOrders).not.toHaveBeenCalled()
})

it('lists orders in force, then inactive ones, then add and the permanent document', async () => {
  await mountButton()
  await openMenu()
  expect(fetchTemporaryOrders).toHaveBeenCalledWith('alpha')
  const menu = document.querySelector('.orders-menu').textContent
  expect(menu).toContain('Temporary orders · 2 in force')
  expect(line('Weekly limit').textContent).toContain('all projects')
  expect(line('Weekly limit').textContent).toContain('until 18 Dec')
  expect(line('Release week rules').classList).toContain('order-inactive')
  expect(line('Release week rules').textContent).toContain('expired 2 Dec')
  expect(menu.indexOf('Freeze prep-release merges')).toBeLessThan(menu.indexOf('Inactive'))
  expect(menu.indexOf('Inactive')).toBeLessThan(menu.indexOf('Release week rules'))
  document.querySelector('.order-permanent').click()
  await flushPromises()
  expect(wrapper.emitted('permanent')).toHaveLength(1)
})

it('adds an order for every project from the dialog', async () => {
  await mountButton()
  await openMenu()
  document.querySelector('.order-add').click()
  await flushPromises()
  await typeInto('.order-title', 'Weekly limit')
  await typeInto('.order-rule', 'dev runs use astra')
  await typeInto('.order-until', '2099-01-05')
  document.querySelector('.order-all input').click()
  await flushPromises()
  document.querySelector('.order-save').click()
  await flushPromises()
  expect(addTemporaryOrder).toHaveBeenCalledWith('alpha', {
    title: 'Weekly limit', text: 'dev runs use astra', expires_at: '2099-01-05', scope: 'all',
  })
  expect(wrapper.emitted('changed')).toHaveLength(1)
  expect(document.querySelector('.order-form')).toBeNull()
})

it('shows a refusal under the field it names', async () => {
  addTemporaryOrder.mockRejectedValue(Object.assign(new Error('text is 1004 characters; the limit is 1000'), { status: 400 }))
  await mountButton()
  await openMenu()
  document.querySelector('.order-add').click()
  await flushPromises()
  await typeInto('.order-title', 'Long')
  document.querySelector('.order-save').click()
  await flushPromises()
  expect(document.querySelector('.order-rule').textContent).toContain('text is 1004 characters; the limit is 1000')
  expect(document.querySelector('.order-form')).not.toBeNull()
})

it('edits with the version it read, and offers a reload when someone else changed it first', async () => {
  editTemporaryOrder.mockRejectedValueOnce(Object.assign(new Error('this order changed'), { status: 409 }))
  await mountButton()
  await openMenu()
  await openLine('Freeze prep-release merges')
  entry('Edit').click()
  await flushPromises()
  await typeInto('.order-rule', 'no merges at all')
  document.querySelector('.order-save').click()
  await flushPromises()
  expect(editTemporaryOrder).toHaveBeenCalledWith('alpha', 'b2', { version: 1, text: 'no merges at all' })
  expect(document.querySelector('.order-form').textContent).toContain('This order changed since you opened it.')
  fetchTemporaryOrders.mockResolvedValue({ orders: [ORDERS[0], { ...ORDERS[1], text: 'theirs', version: 2 }, ORDERS[2]] })
  ;[...document.querySelectorAll('.order-form button')].find((node) => node.textContent.trim() === 'reload').click()
  await flushPromises()
  expect(document.querySelector('.order-rule textarea').value).toBe('theirs')
})

it('reactivates an inactive order with a new date and never resends the old one', async () => {
  await mountButton()
  await openMenu()
  await openLine('Release week rules')
  expect(entry('Edit')).toBeUndefined()
  entry('Reactivate').click()
  await flushPromises()
  expect(document.querySelector('.order-until input').value).toBe('')
  await typeInto('.order-until', '2099-02-01')
  document.querySelector('.order-save').click()
  await flushPromises()
  expect(editTemporaryOrder).toHaveBeenCalledWith('alpha', 'c3', { version: 3, expires_at: '2099-02-01' })
})

it('syncs a project order to every project in one step', async () => {
  await mountButton()
  await openMenu()
  await openLine('Weekly limit')
  expect(entry('Sync to all Ratchets')).toBeUndefined()
  await openMenu()
  await openLine('Freeze prep-release merges')
  entry('Sync to all Ratchets').click()
  await flushPromises()
  expect(editTemporaryOrder).toHaveBeenCalledWith('alpha', 'b2', { version: 1, scope: 'all' })
  expect(wrapper.emitted('changed')).toHaveLength(1)
})

it('deletes after one confirmation naming the order and its reach', async () => {
  await mountButton()
  await openMenu()
  await openLine('Weekly limit')
  entry('Delete').click()
  await flushPromises()
  expect(document.querySelector('.order-remove').textContent).toContain('“Weekly limit: dev runs on astra”')
  expect(document.querySelector('.order-remove').textContent).toContain('to every Ratchet')
  document.querySelector('.order-remove-confirm').click()
  await flushPromises()
  expect(removeTemporaryOrder).toHaveBeenCalledWith('alpha', 'a1', 1)
})

it('says when the orders could not be read rather than look like none in force', async () => {
  await mountButton({ count: 0, unreadable: true })
  expect(button().attributes('aria-label')).toBe('standing orders — temporary orders could not be read')
  expect(wrapper.get('.orders-badge').text()).toContain('!')
})

it('names which project\'s Ratchet set a host-wide order', async () => {
  fetchTemporaryOrders.mockResolvedValue({ orders: [
    { ...ORDERS[0], author: 'assistant', author_project: 'Orchard', updated_by: 'operator', version: 2 },
  ] })
  await mountButton()
  await openMenu()
  await openLine('Weekly limit')
  entry('View').click()
  await flushPromises()
  const viewed = document.querySelector('.order-view').textContent
  expect(viewed).toContain('added by Ratchet in Orchard')
  expect(viewed).toContain('last edited by the operator')
})

it('says so when a stored change reached no running Ratchet', async () => {
  editTemporaryOrder.mockResolvedValue({ order: ORDERS[1], announce_error: 'assistant.json unreadable' })
  await mountButton()
  await openMenu()
  await openLine('Freeze prep-release merges')
  entry('Sync to all Ratchets').click()
  await flushPromises()
  expect(document.querySelector('.orders-menu').textContent).toContain(
    'Saved, but running Ratchets were not told: assistant.json unreadable')
})

it('keeps a Sync refusal on screen after the menu reloads', async () => {
  editTemporaryOrder.mockRejectedValue(Object.assign(new Error('this order changed'), { status: 409 }))
  await mountButton()
  await openMenu()
  await openLine('Freeze prep-release merges')
  entry('Sync to all Ratchets').click()
  await flushPromises()
  expect(fetchTemporaryOrders).toHaveBeenCalledTimes(2)
  expect(document.querySelector('.orders-menu').textContent).toContain(
    'That order changed since the menu was opened; open it again.')
})

it('keeps a failed Delete on screen after the menu reloads', async () => {
  removeTemporaryOrder.mockRejectedValue(Object.assign(new Error('daemon unreachable'), { status: 502 }))
  await mountButton()
  await openMenu()
  await openLine('Weekly limit')
  entry('Delete').click()
  await flushPromises()
  document.querySelector('.order-remove-confirm').click()
  await flushPromises()
  expect(fetchTemporaryOrders).toHaveBeenCalledTimes(2)
  expect(document.querySelector('.orders-menu').textContent).toContain('daemon unreachable')
})

it('clears a change\'s message once the menu is closed', async () => {
  editTemporaryOrder.mockRejectedValue(Object.assign(new Error('this order changed'), { status: 409 }))
  await mountButton()
  await openMenu()
  await openLine('Freeze prep-release merges')
  entry('Sync to all Ratchets').click()
  await flushPromises()
  expect(document.querySelector('.orders-notice')).not.toBeNull()
  await button().trigger('click')
  await flushPromises()
  await openMenu()
  expect(document.querySelector('.orders-notice')).toBeNull()
})
