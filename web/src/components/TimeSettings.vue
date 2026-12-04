<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import { fetchTimeSettings, updateTimeDefaults, updateTimePerson } from '../api.js'
import SettingsSection from './SettingsSection.vue'

// Platform settings → Time tracking: the switch, who the web UI acts for, ids
// that tracked no time, and the platform-wide time defaults, written to config.json
// by the daemon and applied without a restart. The people registry itself is
// edited under People and access (#754).
const emit = defineEmits(['state'])

const settings = ref(null)
const loadError = ref(null)
const applied = ref(null)

const people = computed(() => settings.value?.people || [])
const tracking = computed(() => settings.value?.tracking || null)
const APPLIED = {
  started: 'Time tracking started.', stopped: 'Time tracking stopped.', updated: 'Applied to the running daemon.',
  off: 'Saved. Time tracking is off.', restart: 'Saved. Restart the daemon to apply it.',
}

// A people edit or the switch leaves an unsaved default where it is.
function take(reply, { defaults = false } = {}) {
  const keep = !defaults && defaultsDirty.value
  settings.value = reply
  applied.value = reply.applied ? APPLIED[reply.applied] || null : null
  if (!keep) readDefaults()
}

async function load() {
  try {
    take(await fetchTimeSettings(), { defaults: true })
    loadError.value = null
  } catch (exc) { loadError.value = exc.message }
}
onMounted(load)

// --- the switch -------------------------------------------------------------
const switchBusy = ref(false)
const switchError = ref(null)
async function setSwitch(on) {
  switchBusy.value = true
  switchError.value = null
  try { take(await updateTimeDefaults({ tracking: !!on })) } catch (exc) { switchError.value = exc.message } finally {
    switchBusy.value = false
  }
}
const trackingLine = computed(() => {
  if (!tracking.value) return ''
  if (tracking.value.problems.length) return 'Off: config.json has a problem.'
  if (!tracking.value.switch) return 'Off: switched off. The people and settings below are kept.'
  if (!people.value.length) return 'Off: nobody is listed yet. Add a person under People and access to start tracking.'
  return tracking.value.live ? 'Running.' : 'On in config.json; this daemon is not running it yet.'
})

// --- people -----------------------------------------------------------------
const peopleBusy = ref(false)
const peopleError = ref(null)
async function writePeople(call) {
  peopleBusy.value = true
  peopleError.value = null
  try { take(await call()) } catch (exc) { peopleError.value = exc.message } finally { peopleBusy.value = false }
}
const addIdentity = (key, identity) => writePeople(() => updateTimePerson(key, { add: [identity] }))
const setDefaultPerson = (key) => writePeople(() => updateTimeDefaults({ default_person: key || null }))
// Only a tracked person can be the one the operator credential acts for (#777).
const trackedPeople = computed(() => people.value.filter(person => person.track_time !== false))
// A hand edit can leave the stored default not tracked; it stays shown so the field is not blank.
const defaultOptions = computed(() => [{ value: '', title: 'nobody' },
  ...people.value.filter(person => person.track_time !== false || person.key === settings.value?.default_person?.stored)
    .map(person => ({ value: person.key,
      title: (person.name || person.key) + (person.track_time === false ? ' (not tracked)' : '') }))])

// --- defaults -------------------------------------------------------------------
const NUMBERS = [
  { key: 'idle_grace_minutes', label: 'Idle grace (minutes)', hint: 'For projects that set none.' },
  { key: 'min_entry_seconds', label: 'Shortest entry written (seconds)', hint: '0 writes every entry.' },
  { key: 'pause_hours', label: 'Pause after a manual stop (hours)', hint: '0 is no pause.' },
  { key: 'title_max_age_days', label: 'Keep recent values (days)', hint: 'Also kept entries and prompts.' },
  { key: 'sweep_seconds', label: 'Idle sweep (seconds)', hint: 'How often idle timers are closed.' },
]
const TEXTS = [
  { key: 'writer_name', label: 'Timesheet commit author' },
  { key: 'writer_email', label: 'Timesheet commit email' },
]
// '' leaves the default; 'true' and 'false' are stored (issue #753, D32).
const SWITCHES = [
  { key: 'count_actions', label: 'Count actions in lmer',
    hint: 'Task done, terminal typing, run controls and the like count as activity, besides messages.' },
]
const SWITCH_KEYS = new Set(SWITCHES.map(row => row.key))
function switchItems(key) {
  const fallback = settings.value?.defaults?.[key]?.default ? 'on' : 'off'
  return [{ title: `Default (${fallback})`, value: '' }, { title: 'On', value: 'true' }, { title: 'Off', value: 'false' }]
}
const form = ref({})
const baseline = ref('{}')
const defaultsBusy = ref(false)
const defaultsError = ref(null)
const stored = (key) => settings.value?.defaults?.[key]?.stored
function readDefaults() {
  const values = {}
  for (const row of [...NUMBERS, ...TEXTS, ...SWITCHES]) values[row.key] = stored(row.key) == null ? '' : String(stored(row.key))
  form.value = values
  baseline.value = JSON.stringify(values)
}
const defaultsDirty = computed(() => !!settings.value && JSON.stringify(form.value) !== baseline.value)
function source(key) {
  const row = settings.value?.defaults?.[key]
  if (!row) return ''
  const shown = (value) => (row.kind === 'bool' ? (value ? 'on' : 'off') : value)
  if (row.source === 'env') return `${row.env} is exported and wins: ${shown(row.value)}`
  if (row.source === 'default') return `default ${shown(row.default)}`
  return ''
}
async function saveDefaults() {
  const before = JSON.parse(baseline.value)
  const changes = {}
  for (const [key, value] of Object.entries(form.value)) {
    if (value === before[key]) continue
    if (SWITCH_KEYS.has(key)) changes[key] = value === '' ? null : value === 'true'
    else changes[key] = String(value).trim() === '' ? null : String(value).trim()
  }
  const submitted = { ...form.value }
  defaultsBusy.value = true
  defaultsError.value = null
  try {
    const reply = await updateTimeDefaults(changes)
    // A field typed into while the save was in flight keeps what was typed, still unsaved.
    const typed = { ...form.value }
    take(reply, { defaults: true })
    for (const key of Object.keys(typed)) if (typed[key] !== submitted[key]) form.value[key] = typed[key]
  } catch (exc) { defaultsError.value = exc.message } finally {
    defaultsBusy.value = false
  }
}

const dirty = computed(() => defaultsDirty.value)
const saving = computed(() => defaultsBusy.value || peopleBusy.value || switchBusy.value)
watch([dirty, saving], () => emit('state', { dirty: dirty.value, saving: saving.value }), { immediate: true })

function reset() {
  readDefaults()
  defaultsError.value = null
  peopleError.value = null
}
defineExpose({ reset, load })
</script>

<template>
  <div class="time-settings">
    <v-alert v-if="loadError" type="error" density="compact" class="mb-3">{{ loadError }}</v-alert>
    <template v-if="settings">
      <SettingsSection title="Time tracking" heading-id="time-settings-tracking"
        description="Whether the daemon tracks people's time at all.">
        <v-switch :model-value="tracking.switch" class="time-settings-switch" color="primary" inset hide-details
          label="Track time" :loading="switchBusy" :disabled="switchBusy" @update:model-value="setSwitch" />
        <p class="time-settings-state text-body-medium mt-2 mb-0">{{ trackingLine }}</p>
        <ul v-if="tracking.problems.length" class="time-settings-problems text-body-small">
          <li v-for="problem in tracking.problems" :key="problem">{{ problem }}</li>
        </ul>
        <p v-if="applied" class="time-settings-applied text-body-small text-medium-emphasis mt-2 mb-0">{{ applied }}</p>
        <v-alert v-if="switchError" type="error" density="compact" class="mt-2">{{ switchError }}</v-alert>
      </SettingsSection>

      <SettingsSection title="People" heading-id="time-settings-people"
        description="Whose time is tracked. Only listed ids start a timer.">
        <v-select :model-value="settings.default_person.stored || ''" :items="defaultOptions" label="Default person"
          class="time-settings-default mb-3" density="compact" :disabled="peopleBusy"
          :hint="`The control UI, the web chat and lmer-ctl with the shared secret act for them.${
            !settings.default_person.stored && settings.default_person.effective
              ? ` With one person listed it is ${settings.default_person.effective}.` : ''}`"
          persistent-hint @update:model-value="setDefaultPerson" />
        <p class="time-settings-people-moved text-body-medium mb-0">
          {{ people.length ? `${people.length} listed${trackedPeople.length < people.length
            ? `, ${people.length - trackedPeople.length} not tracked` : ''}.` : 'Nobody is listed.' }}
          Add and edit people, and their Slack and Matrix ids, under People and access.
        </p>
        <v-alert v-if="peopleError" type="error" density="compact" class="time-people-error mt-3">{{ peopleError }}</v-alert>
        <div v-if="settings.unmapped.length" class="time-unmapped mt-4">
          <h3 class="text-title-small">Not listed yet</h3>
          <p class="text-body-small text-medium-emphasis">Recent messages from these ids tracked no time.</p>
          <div v-for="identity in settings.unmapped" :key="identity" class="time-unmapped-row" :data-identity="identity">
            <code>{{ identity }}</code>
            <v-menu>
              <template #activator="{ props: menu }">
                <v-btn v-bind="menu" variant="tonal" size="small" class="time-unmapped-add" :disabled="peopleBusy">Add to…</v-btn>
              </template>
              <v-list density="compact">
                <v-list-item v-for="person in people" :key="person.key" :title="person.name || person.key"
                  :data-person="person.key" @click="addIdentity(person.key, identity)" />
              </v-list>
            </v-menu>
          </div>
        </div>
      </SettingsSection>

      <SettingsSection title="Defaults" heading-id="time-settings-defaults"
        description="Platform-wide time settings. Leave a field empty for the default." :dirty="defaultsDirty"
        save-label="Save" :saving="defaultsBusy" @save="saveDefaults">
        <div class="time-defaults">
          <v-text-field v-for="row in NUMBERS" :key="row.key" v-model="form[row.key]" :label="row.label"
            :data-setting="row.key" :placeholder="String(settings.defaults[row.key].default)" type="number"
            :min="settings.defaults[row.key].minimum" density="compact" persistent-hint
            :hint="[row.hint, source(row.key)].filter(Boolean).join(' · ')" />
          <v-text-field v-for="row in TEXTS" :key="row.key" v-model="form[row.key]" :label="row.label"
            :data-setting="row.key" :placeholder="settings.defaults[row.key].default" density="compact"
            persistent-hint :hint="source(row.key)" />
          <v-select v-for="row in SWITCHES" :key="row.key" v-model="form[row.key]" :label="row.label"
            :data-setting="row.key" :items="switchItems(row.key)" density="compact" persistent-hint
            :hint="[row.hint, source(row.key)].filter(Boolean).join(' · ')" />
        </div>
        <v-alert v-if="defaultsError" type="error" density="compact" class="time-defaults-error mt-3">{{ defaultsError }}</v-alert>
        <h3 class="text-title-small mt-4">Idle grace by project</h3>
        <v-table density="compact" class="time-inherits">
          <tbody>
            <tr v-for="row in settings.projects" :key="row.workspace_id" :data-project="row.workspace_id">
              <td>{{ row.name }}</td>
              <td>{{ row.effective_idle_grace_minutes }} min</td>
              <td class="text-medium-emphasis">{{ row.idle_grace_minutes == null ? 'inherits the default' : 'its own' }}</td>
            </tr>
          </tbody>
        </v-table>
        <p class="text-body-small text-medium-emphasis mt-2 mb-0">
          The writer's push token is never set here: export LMER_PLATFORM_TIME_WRITER_TOKEN in the daemon's environment.
        </p>
      </SettingsSection>
    </template>
  </div>
</template>

<style scoped>
.time-defaults { display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 12px; }
.time-unmapped-row { display: flex; align-items: center; gap: 8px; margin-top: 4px; flex-wrap: wrap; }
.time-settings-problems { margin: 8px 0 0 20px; }
</style>
