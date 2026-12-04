import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import HostStops from '../src/components/HostStops.vue'
import { mountPane } from './mount.js'

let wrapper
const reply = (body) => ({ ok: true, json: async () => body })

beforeEach(() => {
  vi.useFakeTimers()
  vi.stubGlobal('fetch', vi.fn())
})
afterEach(() => {
  wrapper?.unmount()
  wrapper = null
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

it('tells the operator whose host codes are stopped until it is cleared', async () => {
  fetch.mockResolvedValue(reply({ ok: true, access: { grants_active: true, host_stopped: ['robin'] } }))
  wrapper = mountPane(HostStops, {})
  await flushPromises()
  expect(fetch).toHaveBeenCalledWith('api/health', { credentials: 'same-origin' })
  const notice = wrapper.get('.host-stops').text()
  expect(notice).toContain('robin')
  expect(notice).toContain('People and access')
  fetch.mockResolvedValue(reply({ ok: true, access: { grants_active: true, host_stopped: [] } }))
  await vi.advanceTimersByTimeAsync(30000)
  await flushPromises()
  expect(wrapper.find('.host-stops').exists()).toBe(false)
})

it.each([
  [{ ok: true, access: { grants_active: false } }],
  [{ ok: true }],
])('shows nothing without a stop (%j)', async (health) => {
  fetch.mockResolvedValue(reply(health))
  wrapper = mountPane(HostStops, {})
  await flushPromises()
  expect(wrapper.find('.host-stops').exists()).toBe(false)
})
