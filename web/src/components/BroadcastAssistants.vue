<script setup>
// One message to every running project's assistant (issue 782). Each gets the text
// exactly as if the operator had typed it into that project's chat; replies come
// back in each project's own chat, so the dialog only shows delivery.
import { computed, ref, watch } from 'vue'
import { mdiMessageArrowRightOutline } from '@mdi/js'
import { fetchBroadcast, sendBroadcast } from '../api.js'
import { assistantName } from '../ratchet.js'

const STATES = {
  delivered: 'delivered',
  not_running: 'not running, not sent',
  not_selected: 'not selected',
  not_reached: 'not reached',
  failed: 'not sent',
  uncertain: 'may not have arrived — check its chat before sending again',
}

// `block`: a labelled button for a page body, where a phone's header has no room for the icon.
defineProps({ block: { type: Boolean, default: false } })

const open = ref(false)
const targets = ref([])
const textLimit = ref(16384)
const text = ref('')
const ticked = ref([])
const loading = ref(false)
const sending = ref(false)
const problem = ref(null)
const sent = ref(null)
// Bumped on every open and close, so a reply that lands after the dialog moved on is dropped.
let visit = 0

// The bus counts characters (code points), not UTF-16 units.
const characters = (value) => [...(value || '')].length

const running = computed(() => targets.value.filter((target) => target.running))
const idle = computed(() => targets.value.filter((target) => !target.running))
const label = computed(() => `Send a message to every ${assistantName.value}`)
const chosen = computed(() => running.value.filter((target) => ticked.value.includes(key(target))))
const tooLong = computed(() => characters(text.value) > textLimit.value)
const canSend = computed(() => chosen.value.length > 0 && text.value.trim().length > 0 && !tooLong.value
  && !loading.value && !sending.value)

function key(target) {
  return target.workspace_id || ''
}

async function load() {
  const mine = visit
  loading.value = true
  try {
    const reply = await fetchBroadcast()
    if (mine !== visit) return
    targets.value = reply.targets || []
    textLimit.value = reply.text_limit || textLimit.value
    ticked.value = running.value.map(key)
    problem.value = null
  } catch (exc) {
    if (mine === visit) problem.value = exc.message
  } finally {
    if (mine === visit) loading.value = false
  }
}

async function send() {
  if (!canSend.value) return
  const mine = visit
  sending.value = true
  problem.value = null
  try {
    const reply = await sendBroadcast(text.value, chosen.value.map(key))
    if (mine !== visit) return
    sent.value = reply
    text.value = ''
  } catch (exc) {
    if (mine === visit) problem.value = exc.message
  } finally {
    // Tied to the request, not the visit: a dialog reopened mid-send cannot send it again.
    sending.value = false
  }
}

// Nothing the operator wrote or picked outlives the dialog.
function forget() {
  visit += 1
  targets.value = []
  ticked.value = []
  text.value = ''
  sent.value = null
  problem.value = null
  loading.value = false
}

watch(open, (isOpen) => {
  forget()
  if (isOpen) load()
})
</script>

<template>
  <v-tooltip :text="label" location="bottom" open-on-focus>
    <template #activator="{ props: tooltip }">
      <v-btn v-if="block" v-bind="tooltip" :prepend-icon="mdiMessageArrowRightOutline" variant="tonal" class="broadcast"
        @click="open = true">{{ label }}</v-btn>
      <v-btn v-else v-bind="tooltip" :icon="mdiMessageArrowRightOutline" variant="text" :aria-label="label" class="broadcast"
        @click="open = true" />
    </template>
  </v-tooltip>
  <v-dialog v-model="open" max-width="520">
    <v-card class="broadcast-dialog">
      <v-card-title class="text-title-medium">{{ label }}</v-card-title>
      <v-card-text>
        <p class="text-body-small mb-3">
          Each ticked {{ assistantName }} gets this exactly as if you had typed it into its project's chat.
          Replies come back in each project's own chat.
        </p>
        <v-alert v-if="problem" type="error" density="compact" class="mb-3" role="alert">{{ problem }}</v-alert>
        <div v-if="loading && !targets.length" class="text-body-small text-medium-emphasis">reading…</div>

        <template v-else-if="!sent">
          <div class="broadcast-targets mb-3" role="group" aria-label="projects this reaches">
            <v-checkbox v-for="target in running" :key="key(target)" v-model="ticked" :value="key(target)"
              :label="target.project_name || assistantName" density="compact" hide-details :disabled="sending" />
            <div v-for="target in idle" :key="key(target)" class="text-body-small text-medium-emphasis idle-target">
              {{ target.project_name || assistantName }} · not running, not sent
            </div>
          </div>
          <p v-if="!running.length" class="text-body-small mb-3">No {{ assistantName }} is running.</p>
          <v-textarea
            v-model="text"
            label="message"
            :counter="textLimit"
            :counter-value="characters"
            :error-messages="tooLong ? `over the ${textLimit} character limit` : []"
            rows="3"
            auto-grow
            :disabled="sending"
          />
        </template>

        <ul v-else class="broadcast-receipts" aria-label="delivery" aria-live="polite">
          <li v-for="row in sent.targets" :key="key(row)" class="text-body-medium" :data-state="row.outcome">
            {{ row.project_name || assistantName }}:
            <strong>{{ STATES[row.outcome] || row.outcome }}</strong>
            <span v-if="row.detail" class="text-body-small text-medium-emphasis"> — {{ row.detail }}</span>
          </li>
        </ul>
      </v-card-text>
      <v-card-actions>
        <v-spacer />
        <v-btn variant="tonal" @click="open = false">{{ sent ? 'close' : 'cancel' }}</v-btn>
        <v-btn v-if="!sent" color="primary" variant="flat" :loading="sending" :disabled="!canSend"
          @click="send">send to {{ chosen.length }}</v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>

<style scoped>
.broadcast-receipts {
  padding-inline-start: 1.25rem;
}
.idle-target {
  padding-inline-start: 0.5rem;
  min-height: 2rem;
  display: flex;
  align-items: center;
}
</style>
