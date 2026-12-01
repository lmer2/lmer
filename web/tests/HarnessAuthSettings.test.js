import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import HarnessAuthSettings from '../src/components/HarnessAuthSettings.vue'
import {
  cancelHarnessAuthFlow,
  fetchHarnessAuth,
  fetchHarnessAuthFlow,
  logoutHarnessAuth,
  startHarnessAuth,
  submitHarnessAuthCode,
} from '../src/api.js'
import { mountPane } from './mount.js'

vi.mock('../src/api.js', async (original) => ({
  ...await original(),
  fetchHarnessAuth: vi.fn(),
  startHarnessAuth: vi.fn(),
  fetchHarnessAuthFlow: vi.fn(),
  submitHarnessAuthCode: vi.fn(),
  cancelHarnessAuthFlow: vi.fn(),
  logoutHarnessAuth: vi.fn(),
}))

const disconnectedStatus = {
  harnesses: [
    {
      harness: 'agy',
      label: 'Google Antigravity (agy)',
      provider_label: 'Google',
      login_label: 'Login with Google',
      connected: false,
      source: null,
      email: null,
      auth_method: null,
      can_logout: false,
      active_flow: null,
    },
  ],
}

const connectedStatus = {
  harnesses: [
    {
      harness: 'agy',
      label: 'Google Antigravity (agy)',
      provider_label: 'Google',
      login_label: 'Login with Google',
      connected: true,
      source: 'platform',
      email: 'dev@example.com',
      auth_method: 'oauth',
      can_logout: true,
      active_flow: null,
    },
  ],
}

let wrapper
let openSpy

beforeEach(() => {
  vi.clearAllMocks()
  openSpy = vi.spyOn(window, 'open').mockImplementation(() => null)
  fetchHarnessAuth.mockResolvedValue(disconnectedStatus)
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = null
})

function button(label) {
  return wrapper.findAll('button').find(node => node.text().trim() === label)
}

async function click(label) {
  const btn = button(label)
  expect(btn, `missing button ${label}`).toBeTruthy()
  await btn.trigger('click')
  await flushPromises()
}

describe('HarnessAuthSettings', () => {
  it('completes Login with Google using OOB code submission and polling', async () => {
    vi.useFakeTimers()
    const authUrl = 'https://accounts.google.com/o/oauth2/auth?client_id=test&redirect_uri=https%3A%2F%2Fantigravity.google%2Foauth-callback'
    startHarnessAuth.mockResolvedValue({
      flow_id: 'flow-1',
      harness: 'agy',
      state: 'awaiting_auth',
      mode: 'oob',
      auth_url: authUrl,
      needs_code: true,
      email: null,
      error: null,
    })
    submitHarnessAuthCode.mockResolvedValue({
      flow_id: 'flow-1',
      harness: 'agy',
      state: 'exchanging',
      mode: 'oob',
      auth_url: authUrl,
      needs_code: true,
      email: null,
      error: null,
    })
    fetchHarnessAuthFlow.mockResolvedValue({
      flow_id: 'flow-1',
      harness: 'agy',
      state: 'authenticated',
      mode: 'oob',
      auth_url: authUrl,
      needs_code: true,
      email: 'dev@example.com',
      error: null,
    })

    wrapper = mountPane(HarnessAuthSettings)
    await flushPromises()
    expect(wrapper.text()).toContain('Google Antigravity (agy)')
    expect(wrapper.text()).toContain('Not connected')

    await click('Login with Google')
    expect(startHarnessAuth).toHaveBeenCalledWith('agy')
    expect(openSpy).toHaveBeenCalledWith(authUrl, '_blank', 'noopener,noreferrer')
    const link = wrapper.get('a.harness-auth-link')
    expect(link.attributes('href')).toBe(authUrl)

    const codeInput = wrapper.get('.harness-auth-code-form input')
    expect(button('Complete sign-in').attributes('disabled')).toBeDefined()
    await codeInput.setValue('4/0mock-code')
    expect(button('Complete sign-in').attributes('disabled')).toBeUndefined()

    fetchHarnessAuth.mockResolvedValueOnce(connectedStatus)
    await click('Complete sign-in')
    expect(submitHarnessAuthCode).toHaveBeenCalledWith('agy', 'flow-1', '4/0mock-code')

    await vi.advanceTimersByTimeAsync(1500)
    await flushPromises()

    expect(fetchHarnessAuthFlow).toHaveBeenCalledWith('agy', 'flow-1')
    expect(wrapper.get('[role="status"]').text()).toContain('dev@example.com')
    expect(wrapper.text()).toContain('Connected as dev@example.com')
    expect(wrapper.text()).toContain('Platform sign-in')
    expect(button('Reconnect')).toBeTruthy()
    expect(button('Disconnect')).toBeTruthy()
  })

  it('supports canceling an active login flow and disconnecting platform auth', async () => {
    const authUrl = 'https://accounts.google.com/o/oauth2/auth?redirect_uri=http%3A%2F%2Flocalhost%3A12345%2Fauth%2Fcallback'
    startHarnessAuth.mockResolvedValue({
      flow_id: 'flow-2',
      harness: 'agy',
      state: 'awaiting_auth',
      mode: 'loopback',
      auth_url: authUrl,
      needs_code: false,
      email: null,
      error: null,
    })
    cancelHarnessAuthFlow.mockResolvedValue({ flow_id: 'flow-2', state: 'cancelled' })

    wrapper = mountPane(HarnessAuthSettings)
    await flushPromises()

    await click('Login with Google')
    expect(wrapper.find('.harness-auth-code-form').exists()).toBe(false)
    expect(wrapper.text()).toContain('Waiting for Google sign-in')
    await click('Cancel')
    expect(cancelHarnessAuthFlow).toHaveBeenCalledWith('agy', 'flow-2')
    expect(button('Login with Google')).toBeTruthy()

    wrapper.unmount()
    fetchHarnessAuth.mockResolvedValueOnce(connectedStatus)
    logoutHarnessAuth.mockResolvedValueOnce(disconnectedStatus.harnesses[0])
    wrapper = mountPane(HarnessAuthSettings)
    await flushPromises()
    await click('Disconnect')
    expect(logoutHarnessAuth).toHaveBeenCalledWith('agy')
    expect(wrapper.text()).toContain('Not connected')
    expect(wrapper.get('[role="status"]').text()).toContain('Disconnected')
  })

  it('shows errors when starting login or polling fails', async () => {
    vi.useFakeTimers()
    startHarnessAuth.mockRejectedValueOnce(new Error('Session image missing'))
    wrapper = mountPane(HarnessAuthSettings)
    await flushPromises()

    await click('Login with Google')
    expect(wrapper.get('[role="alert"]').text()).toContain('Session image missing')

    const authUrl = 'https://accounts.google.com/o/oauth2/auth?redirect_uri=https%3A%2F%2Fantigravity.google%2Foauth-callback'
    startHarnessAuth.mockResolvedValueOnce({
      flow_id: 'flow-err',
      harness: 'agy',
      state: 'awaiting_auth',
      mode: 'oob',
      auth_url: authUrl,
      needs_code: true,
    })
    fetchHarnessAuthFlow.mockResolvedValueOnce({
      flow_id: 'flow-err',
      harness: 'agy',
      state: 'failed',
      mode: 'oob',
      auth_url: authUrl,
      needs_code: true,
      error: 'token exchange failed: invalid_grant',
    })

    await click('Login with Google')
    await vi.advanceTimersByTimeAsync(1500)
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('token exchange failed: invalid_grant')
    expect(button('Login with Google')).toBeTruthy()
  })

  it('renders Codex device-auth user code with clipboard copy and polls until connected', async () => {
    vi.useFakeTimers()
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText },
      configurable: true,
    })

    const deviceUrl = 'https://auth.openai.com/codex/device'
    fetchHarnessAuth.mockResolvedValue({
      harnesses: [
        {
          harness: 'codex',
          label: 'OpenAI Codex (codex)',
          provider_label: 'OpenAI',
          login_label: 'Login with OpenAI',
          connected: false,
          source: null,
          email: null,
          auth_method: null,
          can_logout: false,
          active_flow: null,
        },
      ],
    })
    startHarnessAuth.mockResolvedValue({
      flow_id: 'codex-flow-1',
      harness: 'codex',
      state: 'awaiting_auth',
      mode: 'oob',
      auth_url: deviceUrl,
      user_code: '4T1F-17XWG',
      needs_code: false,
      email: null,
      error: null,
    })
    fetchHarnessAuthFlow.mockResolvedValue({
      flow_id: 'codex-flow-1',
      harness: 'codex',
      state: 'authenticated',
      mode: 'oob',
      auth_url: deviceUrl,
      user_code: '4T1F-17XWG',
      needs_code: false,
      email: 'codex@example.com',
      error: null,
    })

    wrapper = mountPane(HarnessAuthSettings)
    await flushPromises()
    await click('Login with OpenAI')

    expect(wrapper.find('.harness-auth-code-form').exists()).toBe(false)
    expect(wrapper.get('.harness-auth-user-code').text()).toBe('4T1F-17XWG')
    expect(wrapper.get('a.harness-auth-link').attributes('href')).toBe(deviceUrl)

    await click('Copy code')
    expect(writeText).toHaveBeenCalledWith('4T1F-17XWG')
    expect(button('Copied')).toBeTruthy()

    fetchHarnessAuth.mockResolvedValueOnce({
      harnesses: [
        {
          harness: 'codex',
          label: 'OpenAI Codex (codex)',
          provider_label: 'OpenAI',
          login_label: 'Login with OpenAI',
          connected: true,
          source: 'platform',
          email: 'codex@example.com',
          auth_method: 'chatgpt',
          can_logout: true,
          active_flow: null,
        },
      ],
    })
    await vi.advanceTimersByTimeAsync(1500)
    await flushPromises()
    expect(wrapper.get('[role="status"]').text()).toContain('codex@example.com')
  })

  it('shows loopback-or-paste guidance for Claude when needs_code is true in loopback mode', async () => {
    const claudeUrl = 'https://claude.ai/oauth/authorize?z-test123'
    fetchHarnessAuth.mockResolvedValueOnce({
      harnesses: [
        {
          harness: 'claude',
          label: 'Claude Code (claude)',
          provider_label: 'Anthropic',
          login_label: 'Login with Anthropic',
          connected: false,
          source: null,
          email: null,
          auth_method: null,
          can_logout: false,
          active_flow: null,
        },
      ],
    })
    startHarnessAuth.mockResolvedValueOnce({
      flow_id: 'claude-flow-1',
      harness: 'claude',
      state: 'awaiting_auth',
      mode: 'loopback',
      auth_url: claudeUrl,
      user_code: null,
      needs_code: true,
      email: null,
      error: null,
    })

    wrapper = mountPane(HarnessAuthSettings)
    await flushPromises()
    await click('Login with Anthropic')

    expect(wrapper.text()).toContain('If it finishes automatically this page will update on its own')
    expect(wrapper.find('.harness-auth-code-form input').exists()).toBe(true)
  })
})
