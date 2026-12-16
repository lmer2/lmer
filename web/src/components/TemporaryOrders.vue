<script setup>
// Temporary standing orders (issue 448): the chat pane's standing-orders button.
// A badge counts the orders in force; the menu lists them, adds, edits, syncs to
// every project and deletes. The permanent document stays in Project settings.
import { computed, nextTick, ref, watch } from 'vue'
import { mdiScriptTextOutline } from '@mdi/js'
import { addTemporaryOrder, editTemporaryOrder, fetchTemporaryOrders, removeTemporaryOrder } from '../api.js'
import { ago } from '../format.js'
import { assistantName } from '../ratchet.js'

const props = defineProps({
  workspaceId: { type: String, default: null },
  // Orders in force, from the pane's status poll, so the badge needs no request of its own.
  count: { type: Number, default: 0 },
  // The status poll could not read the store: say so rather than look like "none in force".
  unreadable: { type: Boolean, default: false },
  now: { type: Number, default: () => Date.now() },
})
const emit = defineEmits(['permanent', 'changed'])

const BADGE_COLOR = '#e8730c'
// A refusal names its field first; the form shows it under that field.
const FIELDS = { title: 'title', text: 'text', expires_at: 'until', scope: 'all' }

const menu = ref(false)
const orders = ref([])
// The daemon serves its own limits with the list; these stand in until it has been read.
const limits = ref({ title: 80, text: 1000 })
const loading = ref(false)
const problem = ref(null)
// Kept across the menu's reload, unlike problem: a change's outcome the operator must see.
const notice = ref(null)
const viewing = ref(null)
const removing = ref(null)
const busy = ref(false)
const form = ref(null)
const formProblem = ref(null)
const fieldProblems = ref({})
const conflict = ref(false)
const untilField = ref(null)

const active = computed(() => orders.value.filter((order) => order.active))
const inactive = computed(() => orders.value.filter((order) => !order.active))
const label = computed(() => {
  if (props.unreadable) return 'standing orders — temporary orders could not be read'
  return props.count
    ? `standing orders — ${props.count} temporary ${props.count === 1 ? 'order' : 'orders'} in force`
    : 'standing orders'
})

// Dates are stored in UTC, and a bare date means the end of that UTC day.
function day(iso) {
  return iso ? new Date(iso).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', timeZone: 'UTC' }) : ''
}
function when(order) {
  if (!order.expires_at) return ''
  return order.active ? `until ${day(order.expires_at)}` : `expired ${day(order.expires_at)}`
}
function who(author, project) {
  if (author !== 'assistant') return 'the operator'
  return project ? `${assistantName.value} in ${project}` : assistantName.value
}

async function load() {
  loading.value = true
  try {
    const reply = await fetchTemporaryOrders(props.workspaceId)
    orders.value = reply.orders || []
    if (reply.limits) limits.value = reply.limits
    problem.value = null
  } catch (exc) {
    problem.value = exc.message
  } finally {
    loading.value = false
  }
}
watch(menu, (open) => {
  if (open) load()
  else notice.value = null
})

// The change is stored either way; a failed announcement means no Ratchet was told.
function told(reply) {
  return reply?.announce_error
    ? `Saved, but running ${assistantName.value}s were not told: ${reply.announce_error}`
    : null
}

// Opens the menu on a message its own reload will not clear.
function tell(message) {
  notice.value = message
  menu.value = true
}

async function changed(reply) {
  emit('changed')
  notice.value = null
  const note = told(reply)
  if (note) tell(note)
  else await load()
}

function failed(exc) {
  tell(exc.status === 409 ? 'That order changed since the menu was opened; open it again.' : exc.message)
}

function openForm(order = null, { reactivate = false } = {}) {
  menu.value = false
  viewing.value = null
  formProblem.value = null
  fieldProblems.value = {}
  conflict.value = false
  form.value = {
    order,
    reactivate,
    title: order?.title || '',
    text: order?.text || '',
    until: reactivate ? '' : (order?.expires_at || '').slice(0, 10),
    all: order?.scope === 'all',
  }
  if (reactivate) nextTick(() => untilField.value?.focus())
}

function refused(exc) {
  if (exc.status === 409) {
    conflict.value = true
    return
  }
  const field = Object.keys(FIELDS).find((name) => exc.message.startsWith(`${name} `))
  if (field) fieldProblems.value = { [FIELDS[field]]: exc.message }
  else formProblem.value = exc.message
}

async function save() {
  const draft = form.value
  const original = draft.order
  const originalUntil = (original?.expires_at || '').slice(0, 10)
  const body = {}
  if (!original || draft.title !== original.title) body.title = draft.title
  if (!original || draft.text !== original.text) body.text = draft.text
  // An inactive order keeps its past date unless it is changed: resending it would be refused.
  if (draft.reactivate || draft.until !== originalUntil) body.expires_at = draft.until || null
  if (!original || draft.all !== (original.scope === 'all')) body.scope = draft.all ? 'all' : 'project'
  busy.value = true
  formProblem.value = null
  fieldProblems.value = {}
  try {
    const reply = original
      ? await editTemporaryOrder(props.workspaceId, original.id, { version: original.version, ...body })
      : await addTemporaryOrder(props.workspaceId, body)
    form.value = null
    await changed(reply)
  } catch (exc) {
    refused(exc)
  } finally {
    busy.value = false
  }
}

async function reloadForm() {
  await load()
  const current = orders.value.find((order) => order.id === form.value?.order?.id)
  if (current) openForm(current, { reactivate: form.value.reactivate })
  else {
    form.value = null
    tell('That order was deleted.')
  }
}

async function sync(order) {
  menu.value = false
  try {
    await changed(await editTemporaryOrder(props.workspaceId, order.id, { version: order.version, scope: 'all' }))
  } catch (exc) {
    failed(exc)
  }
}

async function remove() {
  const order = removing.value
  busy.value = true
  try {
    const reply = await removeTemporaryOrder(props.workspaceId, order.id, order.version)
    removing.value = null
    await changed(reply)
  } catch (exc) {
    removing.value = null
    failed(exc)
  } finally {
    busy.value = false
  }
}

function view(order) {
  menu.value = false
  viewing.value = order
}
function askRemove(order) {
  menu.value = false
  viewing.value = null
  removing.value = order
}
</script>

<template>
  <v-menu v-model="menu" location="bottom start" :close-on-content-click="false">
    <template #activator="{ props: activator }">
      <v-btn v-bind="activator" variant="text" size="small" density="comfortable" icon class="temporary-orders"
        :aria-label="label" :title="label">
        <v-badge v-if="unreadable" content="!" :color="BADGE_COLOR" floating class="orders-badge">
          <v-icon :icon="mdiScriptTextOutline" />
        </v-badge>
        <v-badge v-else-if="count" :content="count" :color="BADGE_COLOR" floating class="orders-badge">
          <v-icon :icon="mdiScriptTextOutline" />
        </v-badge>
        <v-icon v-else :icon="mdiScriptTextOutline" />
      </v-btn>
    </template>
    <v-list density="compact" class="orders-menu" min-width="320" max-width="420">
      <v-list-subheader>Temporary orders · {{ active.length }} in force</v-list-subheader>
      <v-alert v-if="problem" type="warning" density="compact" class="mx-3 mb-2" role="alert">{{ problem }}</v-alert>
      <v-alert v-if="notice" type="warning" density="compact" class="mx-3 mb-2 orders-notice" role="alert"
        closable @click:close="notice = null">{{ notice }}</v-alert>
      <v-list-item v-if="loading && !orders.length" class="text-medium-emphasis">reading…</v-list-item>
      <template v-for="group in [active, inactive]" :key="group === active ? 'active' : 'inactive'">
        <v-list-subheader v-if="group === inactive && inactive.length" class="inactive-header">Inactive</v-list-subheader>
        <v-list-item v-for="order in group" :key="order.id" class="order-line"
          :class="{ 'order-inactive': !order.active }" link>
          <v-list-item-title>{{ order.title }}</v-list-item-title>
          <v-list-item-subtitle>
            <span v-if="order.scope === 'all'" class="all-projects">all projects</span>
            <template v-if="order.scope === 'all' && order.expires_at"> · </template>
            <span>{{ when(order) }}</span>
          </v-list-item-subtitle>
          <v-menu activator="parent" location="end" class="order-actions">
            <v-list density="compact">
              <v-list-item title="View" @click="view(order)" />
              <v-list-item v-if="order.active" title="Edit" @click="openForm(order)" />
              <v-list-item v-else title="Reactivate" @click="openForm(order, { reactivate: true })" />
              <v-list-item v-if="order.scope !== 'all'" :title="`Sync to all ${assistantName}s`" @click="sync(order)" />
              <v-list-item title="Delete" @click="askRemove(order)" />
            </v-list>
          </v-menu>
        </v-list-item>
      </template>
      <v-list-item class="order-add" title="+ Add temporary order" @click="openForm()" />
      <v-divider class="my-1" />
      <v-list-item class="order-permanent" title="Permanent standing orders…"
        @click="menu = false; emit('permanent')" />
    </v-list>
  </v-menu>

  <v-dialog :model-value="!!viewing" max-width="520" @update:model-value="viewing = null">
    <v-card v-if="viewing" class="order-view">
      <v-card-title class="text-title-medium">{{ viewing.title }}</v-card-title>
      <v-card-text>
        <p class="order-text text-body-medium mb-3">{{ viewing.text }}</p>
        <p class="text-body-small text-medium-emphasis">
          {{ viewing.scope === 'all' ? 'All projects' : 'This project' }}
          <template v-if="viewing.expires_at"> · {{ when(viewing) }}</template>
          · added by {{ who(viewing.author, viewing.author_project) }} {{ ago(viewing.created_at, now) }}
          <template v-if="viewing.version > 1"> · last edited by
            {{ who(viewing.updated_by, viewing.updated_by_project) }}
            {{ ago(viewing.updated_at, now) }}</template>
        </p>
      </v-card-text>
      <v-card-actions>
        <v-btn variant="text" color="error" @click="askRemove(viewing)">delete</v-btn>
        <v-spacer />
        <v-btn variant="tonal" @click="viewing = null">close</v-btn>
        <v-btn variant="tonal" @click="openForm(viewing, { reactivate: !viewing.active })">
          {{ viewing.active ? 'edit' : 'reactivate' }}</v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>

  <v-dialog :model-value="!!form" max-width="560" persistent>
    <v-card v-if="form" class="order-form">
      <v-card-title class="text-title-medium">
        {{ form.order ? (form.reactivate ? 'Reactivate temporary order' : 'Edit temporary order') : 'Add temporary order' }}
      </v-card-title>
      <v-card-text>
        <v-alert v-if="conflict" type="warning" density="compact" class="mb-3" role="alert">
          This order changed since you opened it.
          <template #append><v-btn size="small" variant="tonal" @click="reloadForm">reload</v-btn></template>
        </v-alert>
        <v-alert v-if="formProblem" type="error" density="compact" class="mb-3" role="alert">{{ formProblem }}</v-alert>
        <v-text-field v-model="form.title" label="Title" :counter="limits.title" :disabled="busy"
          :error-messages="fieldProblems.title" class="order-title" />
        <v-textarea v-model="form.text" label="Rule" :counter="limits.text" auto-grow rows="3" :disabled="busy"
          :error-messages="fieldProblems.text" class="order-rule" />
        <v-text-field ref="untilField" v-model="form.until" label="Ends (optional, end of that day UTC)" type="date" clearable
          :disabled="busy" :error-messages="fieldProblems.until" class="order-until"
          :hint="form.reactivate ? 'A new end date, or none to keep it in force until deleted.' :
            'Past this date it stops applying but stays listed, so it can be reactivated.'" persistent-hint />
        <v-switch v-model="form.all" :label="`All projects — every ${assistantName} on this host`" color="primary"
          :disabled="busy" :error-messages="fieldProblems.all" hide-details="auto" class="order-all mt-2" />
      </v-card-text>
      <v-card-actions>
        <v-spacer />
        <v-btn variant="tonal" :disabled="busy" @click="form = null">cancel</v-btn>
        <v-btn color="primary" variant="tonal" :loading="busy" class="order-save" @click="save">save</v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>

  <v-dialog :model-value="!!removing" max-width="480" @update:model-value="removing = null">
    <v-card v-if="removing" class="order-remove">
      <v-card-text class="text-body-medium">
        Delete temporary order “{{ removing.title }}”? It stops applying
        {{ removing.scope === 'all' ? `to every ${assistantName}` : `to this project's ${assistantName}` }} at once.
      </v-card-text>
      <v-card-actions>
        <v-spacer />
        <v-btn variant="tonal" @click="removing = null">cancel</v-btn>
        <v-btn color="error" variant="tonal" :loading="busy" class="order-remove-confirm" @click="remove">delete</v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>

<style scoped>
.order-inactive { opacity: 0.6; }
.all-projects { font-weight: 600; }
.order-text { white-space: pre-wrap; }
</style>
