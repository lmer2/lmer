<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import {
  cancelHarnessAuthFlow,
  fetchHarnessAuth,
  fetchHarnessAuthFlow,
  logoutHarnessAuth,
  startHarnessAuth,
  submitHarnessAuthCode,
} from '../api.js'
import SettingsSection from './SettingsSection.vue'

const POLL_MS = 1500
const ACTIVE_STATES = new Set(['starting', 'awaiting_auth', 'exchanging'])
const SOURCE_LABELS = {
  platform: 'Platform sign-in',
  host: 'Host credentials',
  env: 'Environment API key',
  adc: 'Google Cloud ADC',
}

const rows = ref([])
const loading = ref(true)
const error = ref(null)
const notice = ref(null)
const starting = ref(null)
const loggingOut = ref(null)
const cancelling = ref(null)
const flows = ref({})
const codes = ref({})
const copiedCode = ref({})

function clearFlowUiState(harness) {
  const nextFlows = { ...flows.value }
  delete nextFlows[harness]
  flows.value = nextFlows
  codes.value = { ...codes.value, [harness]: '' }
  const nextCopied = { ...copiedCode.value }
  delete nextCopied[harness]
  copiedCode.value = nextCopied
}

async function copyUserCode(row) {
  const code = flows.value[row.harness]?.user_code
  if (!code) return
  try {
    await navigator.clipboard?.writeText(code)
    copiedCode.value = { ...copiedCode.value, [row.harness]: true }
  } catch {
    // Clipboard writes may be unavailable in restricted contexts.
  }
}

let pollTimer = null
let unmounted = false

const hasActiveFlows = computed(() =>
  Object.values(flows.value).some(flow => flow && ACTIVE_STATES.has(flow.state)),
)

function sourceLabel(row) {
  return SOURCE_LABELS[row.source] || row.auth_method || 'Configured'
}

function schedulePoll() {
  clearTimeout(pollTimer)
  pollTimer = null
  if (unmounted || !hasActiveFlows.value) return
  pollTimer = setTimeout(pollActiveFlows, POLL_MS)
}

function syncFlowsFromRows(list) {
  const next = { ...flows.value }
  for (const row of list) {
    if (row.active_flow && ACTIVE_STATES.has(row.active_flow.state)) {
      next[row.harness] = row.active_flow
    } else if (next[row.harness] && ACTIVE_STATES.has(next[row.harness].state)) {
      delete next[row.harness]
    }
  }
  flows.value = next
}

async function load() {
  loading.value = true
  try {
    const reply = await fetchHarnessAuth()
    const list = reply.harnesses || []
    rows.value = list
    syncFlowsFromRows(list)
    error.value = null
    schedulePoll()
  } catch (exc) {
    error.value = exc.message
  } finally {
    loading.value = false
  }
}

async function refreshQuietly() {
  const reply = await fetchHarnessAuth()
  const list = reply.harnesses || []
  rows.value = list
  syncFlowsFromRows(list)
}

async function pollActiveFlows() {
  pollTimer = null
  const active = Object.values(flows.value).filter(flow => flow && ACTIVE_STATES.has(flow.state))
  if (!active.length || unmounted) return

  for (const current of active) {
    try {
      const updated = await fetchHarnessAuthFlow(current.harness, current.flow_id)
      if (unmounted) return
      flows.value = { ...flows.value, [current.harness]: updated }
      if (updated.state === 'authenticated') {
        clearFlowUiState(current.harness)
        const label = rows.value.find(item => item.harness === current.harness)?.label || current.harness
        notice.value = updated.email
          ? `Signed in to ${label} as ${updated.email}.`
          : `Signed in to ${label}.`
        await refreshQuietly()
      } else if (updated.state === 'failed' || updated.state === 'expired') {
        error.value = updated.error || 'Sign-in did not complete.'
        clearFlowUiState(current.harness)
      } else if (updated.state === 'cancelled') {
        clearFlowUiState(current.harness)
      }
    } catch (exc) {
      if (unmounted) return
      error.value = exc.message
      clearFlowUiState(current.harness)
    }
  }
  schedulePoll()
}

async function startLogin(row) {
  starting.value = row.harness
  error.value = null
  notice.value = null
  try {
    const flow = await startHarnessAuth(row.harness)
    flows.value = { ...flows.value, [row.harness]: flow }
    codes.value = { ...codes.value, [row.harness]: '' }
    const nextCopied = { ...copiedCode.value }
    delete nextCopied[row.harness]
    copiedCode.value = nextCopied
    if (flow?.auth_url) {
      window.open(flow.auth_url, '_blank', 'noopener,noreferrer')
    }
    schedulePoll()
  } catch (exc) {
    error.value = exc.message
  } finally {
    starting.value = null
  }
}

async function submitCode(row) {
  const flow = flows.value[row.harness]
  const raw = (codes.value[row.harness] || '').trim()
  if (!flow || !raw) return
  error.value = null
  try {
    const updated = await submitHarnessAuthCode(row.harness, flow.flow_id, raw)
    flows.value = { ...flows.value, [row.harness]: updated }
    schedulePoll()
  } catch (exc) {
    error.value = exc.message
  }
}

async function cancelLogin(row) {
  const flow = flows.value[row.harness]
  if (!flow) return
  cancelling.value = row.harness
  try {
    await cancelHarnessAuthFlow(row.harness, flow.flow_id)
  } catch {
    // Clearing UI state even if the flow already ended server-side.
  } finally {
    clearFlowUiState(row.harness)
    cancelling.value = null
    schedulePoll()
  }
}

async function disconnect(row) {
  loggingOut.value = row.harness
  error.value = null
  notice.value = null
  try {
    const updated = await logoutHarnessAuth(row.harness)
    rows.value = rows.value.map(item => (item.harness === row.harness ? updated : item))
    notice.value = `Disconnected platform sign-in for ${row.label}.`
  } catch (exc) {
    error.value = exc.message
  } finally {
    loggingOut.value = null
  }
}

onMounted(load)
onBeforeUnmount(() => {
  unmounted = true
  clearTimeout(pollTimer)
  pollTimer = null
})
</script>

<template>
  <SettingsSection
    title="Harness accounts"
    description="Sign in once so sessions launched by the platform can authenticate automatically."
    class="harness-auth-settings"
  >
    <v-alert v-if="error" type="error" class="mb-3" role="alert">{{ error }}</v-alert>
    <p v-if="notice" role="status" class="mb-3">{{ notice }}</p>
    <p v-if="loading" class="text-medium-emphasis">Loading harness accounts…</p>
    <p v-else-if="!rows.length" class="text-medium-emphasis">No harness account providers configured.</p>

    <div v-for="row in rows" :key="row.harness" class="harness-auth-row" :data-harness="row.harness">
      <div class="harness-auth-summary">
        <div>
          <div class="text-title-small harness-auth-label">{{ row.label }}</div>
          <div class="text-body-small text-medium-emphasis mt-1">
            <v-chip
              v-if="row.connected"
              color="success"
              variant="tonal"
              size="small"
              class="me-2"
            >
              Connected{{ row.email ? ` as ${row.email}` : '' }}
            </v-chip>
            <v-chip v-else variant="outlined" size="small" class="me-2">
              Not connected
            </v-chip>
            <span v-if="row.connected">{{ sourceLabel(row) }}</span>
          </div>
        </div>
        <div v-if="!flows[row.harness]" class="harness-auth-actions">
          <v-btn
            v-if="!row.connected"
            color="primary"
            variant="flat"
            :loading="starting === row.harness"
            :disabled="loggingOut === row.harness"
            @click="startLogin(row)"
          >
            {{ row.login_label }}
          </v-btn>
          <v-btn
            v-else
            variant="tonal"
            :loading="starting === row.harness"
            :disabled="loggingOut === row.harness"
            @click="startLogin(row)"
          >
            Reconnect
          </v-btn>
          <v-btn
            v-if="row.can_logout"
            color="error"
            variant="tonal"
            :loading="loggingOut === row.harness"
            :disabled="starting === row.harness"
            @click="disconnect(row)"
          >
            Disconnect
          </v-btn>
        </div>
      </div>

      <div v-if="flows[row.harness]" class="harness-auth-flow mt-3">
        <p class="text-body-medium mb-2">
          <template v-if="flows[row.harness].user_code">
            Open {{ row.provider_label }} sign-in in the opened tab and enter this one-time code:
          </template>
          <template v-else-if="flows[row.harness].needs_code && flows[row.harness].mode === 'loopback'">
            Sign in with {{ row.provider_label }} in the opened tab. If it finishes automatically this page will update on its own; if {{ row.provider_label }} shows a code, paste it below.
          </template>
          <template v-else-if="flows[row.harness].needs_code">
            Sign in with {{ row.provider_label }} in the opened tab, copy the authorization code it shows, and paste it below.
          </template>
          <template v-else>
            Waiting for {{ row.provider_label }} sign-in to complete in the opened tab…
          </template>
        </p>
        <div v-if="flows[row.harness].user_code" class="harness-auth-device-code mb-3">
          <code class="harness-auth-user-code">{{ flows[row.harness].user_code }}</code>
          <v-btn size="small" variant="tonal" @click="copyUserCode(row)">
            {{ copiedCode[row.harness] ? 'Copied' : 'Copy code' }}
          </v-btn>
        </div>
        <p v-if="flows[row.harness].auth_url" class="mb-3">
          <a
            :href="flows[row.harness].auth_url"
            target="_blank"
            rel="noopener noreferrer"
            class="harness-auth-link"
          >
            Open {{ row.provider_label }} sign-in
          </a>
        </p>
        <div v-if="!flows[row.harness].user_code && flows[row.harness].needs_code" class="harness-auth-code-form">
          <v-text-field
            v-model="codes[row.harness]"
            label="Authorization code"
            autocomplete="off"
            hide-details="auto"
            :disabled="flows[row.harness].state === 'exchanging'"
            @keydown.enter.prevent="submitCode(row)"
          />
          <div class="harness-auth-flow-actions mt-2">
            <v-btn
              color="primary"
              variant="flat"
              :loading="flows[row.harness].state === 'exchanging'"
              :disabled="!codes[row.harness]?.trim()"
              @click="submitCode(row)"
            >
              Complete sign-in
            </v-btn>
            <v-btn
              variant="tonal"
              :loading="cancelling === row.harness"
              :disabled="flows[row.harness].state === 'exchanging'"
              @click="cancelLogin(row)"
            >
              Cancel
            </v-btn>
          </div>
        </div>
        <div v-else class="harness-auth-flow-actions mt-2">
          <v-btn
            variant="tonal"
            :loading="cancelling === row.harness"
            @click="cancelLogin(row)"
          >
            Cancel
          </v-btn>
        </div>
      </div>
    </div>
  </SettingsSection>
</template>

<style scoped>
.harness-auth-row + .harness-auth-row { margin-top: 16px; padding-top: 16px; border-top: 1px solid rgba(var(--v-border-color), var(--v-border-opacity)); }
.harness-auth-summary { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; }
.harness-auth-actions, .harness-auth-flow-actions { display: flex; flex-wrap: wrap; gap: 8px; }
.harness-auth-flow { padding: 12px; border-radius: 6px; border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity)); }
.harness-auth-device-code { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
.harness-auth-user-code { font-family: monospace; font-size: 1.15rem; font-weight: 700; letter-spacing: 0.08em; padding: 4px 10px; border-radius: 4px; background: rgba(var(--v-theme-on-surface), 0.08); }
.harness-auth-link { font-weight: 600; text-decoration: underline; }
</style>
