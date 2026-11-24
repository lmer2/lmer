<script setup>
import { computed, nextTick, ref, watch } from 'vue'
import { archiveProject, fetchAssistantInstructions, fetchChannelRoutes, fetchProjects, setAssistantInstructions,
  setProjectChannels, updateProject } from '../api.js'
import { ago } from '../format.js'
import { LAUNCH_SETTING_HINTS, LAUNCH_SETTING_KEYS, LAUNCH_SETTING_LABELS } from '../launchSettings.js'
import { numberReading } from '../numberField.js'
import { projectColor, projectColors, projectTextColor, storedProjectColor } from '../projects.js'
import { assistantName } from '../ratchet.js'

// `focus` is `{ id, section, nonce }`; the nonce makes a repeat tap count.
// `isDefault` is whether this browser opens this project on load; `default` reports a change.
// `time` is GET api/time/status, or null while time tracking is off, which hides its section.
const props = defineProps({ project: { type: Object, required: true }, focus: { type: Object, default: null },
  now: { type: Number, default: () => Date.now() }, isDefault: Boolean, time: { type: Object, default: null } })
const emit = defineEmits(['changed', 'close', 'default', 'focused'])
const openOnLoad = computed({
  get: () => props.isDefault,
  set: (on) => emit('default', on ? props.project.id : ''),
})
const form = ref({})
// The settings the form was filled from, so a save sends only what was edited here.
const savedSettings = ref({})
const blank = (value) => (value === undefined || value === '' || (Array.isArray(value) && !value.length) ? null : value)
const same = (a, b) => JSON.stringify(blank(a)) === JSON.stringify(blank(b))
const copy = (value) => JSON.parse(JSON.stringify(value ?? {}))
const orders = ref(null)
const instructions = ref('')
const savedInstructions = ref('')
const ordersOpen = ref(undefined)
const ordersPanel = ref(null)
const actionsRow = ref(null)
const error = ref(null)
const ordersError = ref(null)
const busy = ref(false)
const channels = ref('')
const savedChannels = ref(null)
// The picker speaks hex; the form keeps the stored spelling, preset name or hex.
const pickedColor = computed({
  get: () => projectColor(form.value.color),
  set: (hex) => { form.value.color = storedProjectColor(hex) },
})
// v-color-picker draws each inner array as a column: ten columns of two.
const swatches = Object.values(projectColors).reduce((rows, hex, index) => {
  if (index % 2 === 0) rows.push([])
  rows.at(-1).push(hex)
  return rows
}, [])
// The canvas, sliders and HEX field, behind "Custom…" even for a color no swatch
// holds (issue 652): the chip beside the legend names the current one.
const customColor = ref(false)
const archiving = ref(false)
const colorName = computed(() => (Object.hasOwn(projectColors, form.value.color) ? form.value.color : pickedColor.value))
// The scopes the operator grants the assistant (#603), in the daemon's
// canonical order; docs/PROJECTS.md says what each permits.
const authorityScopes = [
  { value: 'answer', title: 'Answer: clarifying and design questions inside the task' },
  { value: 'confirm', title: 'Confirm: yes or no to a worker\'s confirmation asks' },
  { value: 'steer', title: 'Steer: direct the cycle inside the run\'s target' },
  { value: 'scope', title: 'Scope: add work inside the same target' },
  { value: 'lifecycle', title: 'Lifecycle: tell a worker to pause, hold or wrap up' },
]
const SCOPE_ORDER = authorityScopes.map(item => item.value)
const RECOMMENDED_SCOPES = ['answer', 'confirm', 'steer', 'lifecycle']
// A project saved before scopes holds a level; it reads as its frozen set, spelled
// out so a scope added to the picker never joins a stored `full`.
const LEGACY_LEVEL_SCOPES = {
  none: [], approvals: ['answer', 'confirm'], full: ['answer', 'confirm', 'steer', 'scope', 'lifecycle'],
}
const timeProject = computed(() => props.time?.projects?.[props.project.id] || null)
// The work repo's project names (issue #648), offered for the key and never
// applied by themselves. A taken one is listed but cannot be picked: the daemon
// would refuse it.
const keySuggestions = computed(() => (timeProject.value?.key_suggestions || []).map(item => ({
  value: item.key, title: item.key,
  props: { disabled: item.taken, subtitle: item.taken ? 'another project\'s key'
    : item.matched ? 'matches this project\'s repository' : undefined },
})))
const handlerItems = computed(() => (props.time?.handlers || []).map(handler => ({ value: handler.name,
  title: handler.label && handler.label !== handler.name ? `${handler.label} (${handler.name})` : handler.name })))
const TIME_KEYS = ['time_project_key', 'time_handler', 'time_clients']
// The section's Unsaved mark, as a settings card shows one (issue 652); the form
// still saves through Save project.
const timeDirty = computed(() => TIME_KEYS.some(key => !same(form.value.settings[key], savedSettings.value[key]))
  || numberReading(form.value.settings.time_idle_grace_minutes) !== numberReading(savedSettings.value.time_idle_grace_minutes))
// Unset is no scopes; clearing every scope clears the key rather than storing
// an empty list, so a project has opted in only when it holds one.
const supervisorScopes = computed({
  get: () => {
    const stored = form.value.settings.supervisor_authority
    if (typeof stored === 'string') return LEGACY_LEVEL_SCOPES[stored] || []
    return Array.isArray(stored) ? SCOPE_ORDER.filter(name => stored.includes(name)) : []
  },
  set: (value) => {
    const picked = SCOPE_ORDER.filter(name => (value || []).includes(name))
    form.value.settings.supervisor_authority = picked.length ? picked : null
  },
})
const useRecommendedScopes = () => { supervisorScopes.value = RECOMMENDED_SCOPES }

// Each read or save of the orders takes a ticket, and only the latest one's reply lands:
// two quick taps, or a save during a read, would otherwise let the older text win.
let ordersTicket = 0
// A read waits out an orders save: a GET answered before the PUT would mark the saved
// text unsaved, and the next Save project would write it over newer orders.
let ordersSave = null
// The tap whose orders the project watcher's own read already covers.
let readForNonce

watch(() => props.project.id, (id) => {
  orders.value = null
  instructions.value = ''
  savedInstructions.value = ''
  ordersOpen.value = undefined
  error.value = null
  ordersError.value = null
  form.value = { name: props.project.name, color: props.project.color,
    repositories: (props.project.repositories || []).join('\n'), settings: { ...props.project.settings } }
  customColor.value = false
  archiving.value = false
  savedSettings.value = copy(props.project.settings)
  readForNonce = props.focus?.nonce
  readOrders(id)
  readChannels(id)
}, { immediate: true })

const channelList = (text) => text.split('\n').map(value => value.trim()).filter(Boolean)

async function readChannels(id) {
  channels.value = ''
  savedChannels.value = null
  try {
    const { routes } = await fetchChannelRoutes()
    if (id !== props.project.id) return
    savedChannels.value = channels.value = routes.filter(route => route.project_id === id).map(route => route.label).join('\n')
  } catch (exc) { if (id === props.project.id) error.value = exc.message }
}

// uber lmer rewrites the orders from the chat, so each tap re-reads them: saving a
// stale copy would overwrite the newer wording. An unsaved edit is kept.
async function readOrders(id) {
  await ordersSave?.catch(() => {})
  const ticket = ++ordersTicket
  try {
    const loaded = await fetchAssistantInstructions(id)
    if (ticket !== ordersTicket) return
    const edited = instructions.value !== savedInstructions.value
    orders.value = loaded
    savedInstructions.value = loaded.instructions || ''
    if (!edited) instructions.value = savedInstructions.value
    ordersError.value = null
  } catch (exc) { if (ticket === ordersTicket) ordersError.value = exc.message }
}

// The request is spent once read, so coming back to this project later opens it as it was.
watch(() => props.focus?.nonce, async () => {
  if (props.focus?.section !== 'orders' || props.focus.id !== props.project.id) return
  ordersOpen.value = 0
  if (props.focus.nonce !== readForNonce) readOrders(props.project.id)
  emit('focused')
  await nextTick()
  const panel = ordersPanel.value?.$el
  if (!panel) return
  // The sticky actions row would cover the panel's top; it wraps, so its height is read now.
  panel.style.setProperty('--project-actions-height', `${actionsRow.value?.$el?.offsetHeight || 0}px`)
  panel.scrollIntoView?.({ block: 'start' })
}, { immediate: true })

const labelKey = (key, item) => (key === 'time_clients' && typeof item === 'string' ? item.toLowerCase() : item)

// Other writers change these settings while the form is open (the time-tracking bar
// adds a client label, spec D12), so a save lays only this form's edits over the
// project as it is now: an edited list keeps this form's order and spelling, then
// what was added elsewhere since it opened.
function mergedSettings(current) {
  const merged = { ...current }
  for (const [key, value] of Object.entries(form.value.settings)) {
    const before = savedSettings.value[key]
    if (same(value, before)) continue
    // A grant is saved as picked: merging would keep a scope this form never showed.
    if (key === 'supervisor_authority' || (!Array.isArray(value) && !Array.isArray(before))) {
      merged[key] = value
      continue
    }
    const id = (item) => labelKey(key, item)
    const list = []
    for (const item of value || []) if (!list.some(other => id(other) === id(item))) list.push(item)
    const known = new Set([...(before || []), ...list].map(id))
    merged[key] = [...list, ...(Array.isArray(current[key]) ? current[key] : []).filter(item => !known.has(id(item)))]
  }
  return merged
}

async function save() {
  const id = props.project.id
  busy.value = true
  error.value = null
  try {
    if (orders.value && instructions.value !== savedInstructions.value) {
      const ticket = ++ordersTicket
      ordersSave = setAssistantInstructions(id, instructions.value)
      const saved = await ordersSave
      if (ticket === ordersTicket) {
        orders.value = saved
        instructions.value = savedInstructions.value = saved.instructions || ''
      }
    }
    const current = (await fetchProjects()).projects.find(row => row.id === id)
    if (!current) throw new Error('This project is no longer listed; reload before saving.')
    const settings = copy(mergedSettings(current.settings || {}))
    // Only an emptied field becomes null ("inherit"): a 0 is sent for the daemon to
    // refuse, and an emptied list stays [], which for threads is an explicit "none".
    await updateProject(id, { name: form.value.name, color: form.value.color,
      repositories: form.value.repositories.split('\n').map(value => value.trim()).filter(Boolean),
      settings: Object.fromEntries(Object.entries(settings).map(([key, value]) => [key, value === '' ? null : value])) })
    if (id === props.project.id) {
      form.value.settings = { ...settings }
      savedSettings.value = copy(settings)
    }
    emit('changed')
    if (savedChannels.value !== null && channels.value !== savedChannels.value) {
      const { routes } = await setProjectChannels(id, channelList(channels.value))
      savedChannels.value = channels.value = routes.map(route => route.label).join('\n')
    }
  } catch (exc) { error.value = exc.message } finally { busy.value = false }
}

async function archive() {
  busy.value = true
  error.value = null
  try { await archiveProject(props.project.id); archiving.value = false; emit('changed'); emit('close') }
  catch (exc) { error.value = exc.message } finally { busy.value = false }
}
</script>

<template>
  <v-card title="Project settings" :subtitle="project.name" class="project-settings">
    <v-card-actions ref="actionsRow" class="project-actions">
      <v-btn :loading="busy" color="primary" variant="flat" @click="save">Save project</v-btn>
      <v-spacer /><v-btn variant="tonal" :disabled="busy" @click="emit('close')">Close</v-btn>
    </v-card-actions>
    <v-card-text class="settings-body">
      <v-alert v-if="error" type="error" class="mb-3">{{ error }}</v-alert>
      <v-alert v-if="ordersError" type="error" class="mb-3">{{ ordersError }}</v-alert>

      <section class="settings-group" aria-labelledby="project-identity">
        <h3 id="project-identity" class="text-title-small mb-1">Identity</h3>
        <p class="text-body-small text-medium-emphasis mb-3">
          How the project is named and coloured everywhere, and which repositories its workers use.
        </p>
        <div class="settings-grid">
          <div class="settings-field">
            <v-text-field v-model="form.name" label="Project name" :disabled="busy" maxlength="120" hide-details="auto" />
          </div>
        </div>
        <fieldset class="project-color settings-field" :disabled="busy">
          <legend class="text-body-medium mb-2">Project color
            <v-chip variant="flat" :color="pickedColor" :style="{ color: projectTextColor(pickedColor) }" size="small" class="ms-2">{{ colorName }}</v-chip>
          </legend>
          <v-color-picker v-model="pickedColor" mode="hex" :modes="['hex']" show-swatches :swatches="swatches"
            swatches-max-height="none" :hide-canvas="!customColor" :hide-sliders="!customColor" :hide-inputs="!customColor"
            canvas-height="120" :disabled="busy" elevation="0" width="100%" max-width="360" class="project-color-picker" />
          <v-btn variant="tonal" size="small" class="custom-color" :aria-expanded="customColor" :disabled="busy"
            @click="customColor = !customColor">{{ customColor ? 'Swatches only' : 'Custom…' }}</v-btn>
        </fieldset>
        <div class="settings-field">
          <v-textarea v-model="form.repositories" label="Repositories" :disabled="busy" rows="2" auto-grow
            persistent-hint hint="One URL per line." />
        </div>
      </section>

      <section class="settings-group" aria-labelledby="project-browser">
        <h3 id="project-browser" class="text-title-small mb-1">This browser</h3>
        <p class="text-body-small text-medium-emphasis mb-3">
          Kept in this browser only, and applied now. Other browsers and devices are not affected.
        </p>
        <div class="settings-field">
          <v-switch v-model="openOnLoad" class="project-default" color="primary" density="compact" hide-details
            label="Open this project when the page loads" />
          <p class="text-body-small text-medium-emphasis setting-source">
            Takes priority over the project you last had open; a link that names a project still wins.
            Turn it off to return to opening the last project.
          </p>
        </div>
      </section>

      <section class="settings-group" aria-labelledby="project-execution">
        <h3 id="project-execution" class="text-title-small mb-1">Execution</h3>
        <p class="text-body-small text-medium-emphasis mb-3">
          Applies at the next start or rotation. Empty fields inherit the platform defaults.
        </p>
        <div class="settings-grid">
          <div v-for="key in LAUNCH_SETTING_KEYS" :key="key" class="settings-field">
            <v-text-field v-model="form.settings[key]" :label="LAUNCH_SETTING_LABELS[key]" :hint="LAUNCH_SETTING_HINTS[key]"
              persistent-hint :disabled="busy" />
          </div>
        </div>
        <div class="settings-field">
          <v-combobox v-model="form.settings.threads" class="project-threads" label="Project thread connections" multiple chips :disabled="busy"
            persistent-hint hint="Slack or Matrix thread permalinks. Press Enter after each one." />
        </div>
      </section>

      <section v-if="time" class="settings-group project-time" aria-labelledby="project-time">
        <div class="project-time-head mb-1">
          <h3 id="project-time" class="text-title-small">Time tracking</h3>
          <v-chip v-if="timeDirty" color="warning" variant="outlined" size="small" class="settings-unsaved">Unsaved</v-chip>
        </div>
        <p class="text-body-small text-medium-emphasis mb-3">
          How entries on this project are filed and which handler they are tracked under.
        </p>
        <div class="settings-grid">
          <div class="settings-field">
            <v-combobox v-model="form.settings.time_project_key" class="time-project-key" label="Project key"
              :items="keySuggestions" :return-object="false" :placeholder="timeProject?.project_key || ''"
              persistent-hint :disabled="busy" spellcheck="false"
              hint="Entries are filed under this key in timesheet.d/. The work repo's project names are suggested. Changing it does not move earlier entries." />
          </div>
          <div class="settings-field">
            <v-select v-model="form.settings.time_handler" class="time-handler" label="Tracking handler"
              :items="handlerItems" clearable persistent-hint :disabled="busy"
              hint="Empty tracks under the built-in timesheet handler. Other handlers are defined in the work repo." />
          </div>
          <div class="settings-field">
            <v-text-field v-model.number="form.settings.time_idle_grace_minutes" class="time-idle-grace" type="number"
              inputmode="numeric" min="1" step="1" label="Idle grace (minutes)" persistent-hint :disabled="busy"
              hint="How long after the last activity an automatic timer stops. Empty inherits the platform default." />
          </div>
        </div>
        <p v-if="timeProject?.handler_warning" class="time-handler-warning text-body-small mb-3">{{ timeProject.handler_warning }}</p>
        <div class="settings-field">
          <v-combobox v-model="form.settings.time_clients" class="time-clients" label="Client labels" multiple chips
            closable-chips persistent-hint :disabled="busy"
            hint="The first label is the default for automatic entries. A label typed in the time-tracking bar is added here." />
        </div>
      </section>

      <section class="settings-group" aria-labelledby="project-assistant">
        <h3 id="project-assistant" class="text-title-small mb-1">Assistant</h3>
        <p class="text-body-small text-medium-emphasis mb-3">
          What {{ assistantName }} may decide on its own, and the instructions every new incarnation reads.
        </p>
        <div class="settings-field">
          <v-select v-model="supervisorScopes" :items="authorityScopes" class="supervisor-authority"
            :label="`What ${assistantName} may approve for workers`" :disabled="busy" persistent-hint
            multiple chips closable-chips placeholder="Nothing: its messages carry no approval"
            hint="Each message is stamped with the scopes it declares, and each answer with its question's. No scope passes an operator-only gate such as spec approval or a merge." />
          <v-btn class="supervisor-recommended mt-2" size="small" variant="text" :disabled="busy"
            @click="useRecommendedScopes">Use recommended (answer, confirm, steer, lifecycle)</v-btn>
        </div>
        <v-expansion-panels ref="ordersPanel" v-model="ordersOpen" class="project-orders">
          <v-expansion-panel title="Standing instructions">
            <v-expansion-panel-text>
              <p v-if="orders && !savedInstructions" class="orders-empty text-medium-emphasis mb-3">
                No standing instructions yet.
              </p>
              <v-textarea v-model="instructions" label="Standing instructions" :disabled="busy || !orders"
                :maxlength="orders?.limit" :counter="orders?.limit" rows="6" />
              <p class="mb-2">Saved with this project. Each new assistant incarnation reads these instructions.</p>
              <p class="orders-hint text-body-small text-medium-emphasis mb-2">
                Usually set by telling {{ assistantName }} in chat — "from now on…", "always…" — and it
                confirms the wording before storing them.
              </p>
              <p v-if="orders?.instructions_at" :title="orders.instructions_at"
                class="orders-changed text-body-small text-medium-emphasis mb-0">
                last changed {{ ago(orders.instructions_at, now) }}
              </p>
            </v-expansion-panel-text>
          </v-expansion-panel>
        </v-expansion-panels>
      </section>

      <section class="settings-group" aria-labelledby="project-channels">
        <h3 id="project-channels" class="text-title-small mb-1">Chat channels</h3>
        <p class="text-body-small text-medium-emphasis mb-3">
          Bot mentions in these channels route to this project unless they name another one.
        </p>
        <div class="settings-field">
          <v-textarea v-model="channels" class="mention-channels" label="Mention channels" rows="2" auto-grow
            :disabled="busy || savedChannels === null" persistent-hint spellcheck="false"
            hint="One per line: a Slack channel ID, #name or link; a Matrix room ID, alias or link." />
        </div>
      </section>

      <section class="settings-group" aria-labelledby="project-archive">
        <h3 id="project-archive" class="text-title-small mb-1">Archive</h3>
        <p class="text-body-small text-medium-emphasis mb-3">
          Takes the project out of the switcher and the sidebar. It can be restored from Platform settings.
        </p>
        <v-btn color="error" variant="tonal" :disabled="busy">Archive project
          <v-dialog v-model="archiving" activator="parent" max-width="480" :persistent="busy">
            <v-card class="archive-confirm" :title="`Archive ${project.name}?`">
              <v-card-text>
                <v-alert v-if="error" type="error" class="mb-3">{{ error }}</v-alert>
                Its assistant is stopped and the project leaves the switcher and the sidebar.
                Restore it from Platform settings to bring it back.
              </v-card-text>
              <v-card-actions>
                <v-spacer />
                <v-btn variant="tonal" :disabled="busy" @click="archiving = false">Cancel</v-btn>
                <v-btn color="error" variant="flat" :loading="busy" @click="archive">Archive project</v-btn>
              </v-card-actions>
            </v-card>
          </v-dialog>
        </v-btn>
      </section>
    </v-card-text>
  </v-card>
</template>

<style scoped>
.project-settings { overflow: visible; }
.settings-body { container-type: inline-size; }
/* Two columns for short values once the dialog has room for them, in DOM order so
   keyboard order is reading order; long fields and switches stay outside the grid. */
.settings-grid { display: grid; grid-template-columns: minmax(0, 1fr); column-gap: 16px; }
@container (min-width: 560px) {
  .settings-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
.project-color { border: 0; padding: 0; min-width: 0; text-align: center; }
.project-color-picker { margin-inline: auto; }
.project-color legend { display: flex; align-items: center; justify-content: center; flex-wrap: wrap; width: 100%; padding: 0; }
.project-orders { scroll-margin-top: calc(var(--v-layout-top, 64px) + var(--project-actions-height, 0px) + 8px); }
.project-actions { position: sticky; top: calc(var(--v-layout-top, 64px)); z-index: 1; flex-wrap: wrap; background: rgb(var(--v-theme-surface)); }
.project-time-head { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.archive-confirm :deep(.v-card-title) { white-space: normal; overflow-wrap: anywhere; }
</style>
