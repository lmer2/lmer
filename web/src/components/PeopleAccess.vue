<script setup>
import { computed, defineAsyncComponent, onMounted, ref, watch } from 'vue'
import { mdiAccountPlusOutline, mdiDeleteOutline, mdiPencilOutline, mdiPlus, mdiShieldKeyOutline } from '@mdi/js'
import {
  addGrant, addPerson, beginTotp, clearHostStop, confirmTotp, fetchAccess, fetchAccessAudit, lookupAccount, removeGrant,
  removePerson, removeTotp, setPersonLimits, updateGrant, updatePerson,
} from '../api.js'
import SettingsSection from './SettingsSection.vue'

// Its own chunk with the QR encoder: only enrolling pays for it.
const TotpEnrollment = defineAsyncComponent(() => import('./TotpEnrollment.vue'))

// Platform settings → People and access (#754): the one people registry, and
// the grants that say where each person may reach the assistant and with which
// scopes. Written by the operator here only; the daemon enforces them.
const emit = defineEmits(['state'])

// Kept in step with lmer_cli.person_scopes. host is granted on its own.
const SCOPES = [
  { id: 'converse', label: 'converse', hint: 'questions, and the status of the place\'s project' },
  { id: 'time', label: 'time', hint: 'their own time' },
  { id: 'answer', label: 'answer', hint: 'a run\'s ordinary questions' },
  { id: 'steer', label: 'steer', hint: 'direct live runs' },
  { id: 'start', label: 'start', hint: 'spawn or resume runs' },
  { id: 'lifecycle', label: 'lifecycle', hint: 'pause, hold, wind down' },
  { id: 'operator', label: 'operator', hint: 'operator-only gates' },
  { id: 'host', label: 'host', hint: 'everything the platform login can do; needs an unlock' },
]
const PRESETS = [
  { id: 'conversational', title: 'Conversational', scopes: ['converse'] },
  { id: 'collaborator', title: 'Collaborator', scopes: ['converse', 'time', 'answer', 'steer'] },
  { id: 'full_operator', title: 'Full operator',
    scopes: ['converse', 'time', 'answer', 'steer', 'start', 'lifecycle', 'operator'] },
]
// What each host list still decides, by its status (spec section 8).
const ENV_SENTENCE = {
  LMER_SLACK_DM_ALLOWED_USERS: {
    governs: 'decides who may mention the assistant on Slack, and Slack direct messages',
    dm_only: 'now decides Slack direct messages only',
  },
  LMER_MATRIX_ALLOWED_USERS: {
    governs: 'decides who may mention the assistant on Matrix, and Matrix direct messages',
    dm_only: 'now decides Matrix direct messages only',
  },
  LMER_MATRIX_OPERATOR_USERS: {
    governs: 'decides who may answer operator-only questions in Matrix threads',
    ignored: 'is ignored: grants decide operator-only answers, except in runs launched from a shell',
  },
}
// What each host audit event is called on the card.
const AUDIT_SAID = {
  unlocked: 'unlocked host', unlock_refused: 'a wrong code', unlock_reused: 'a code already used',
  unlock_blocked: 'a code sent while codes are stopped', stopped: 'codes stopped after too many wrong ones',
  stop_cleared: 'stop cleared by the operator', codes_reset: 'removed: wrong codes and any stop cleared',
  locked: 'locked host', lapsed: 'unlock lapsed', ended_removed: 'unlock ended: removed from the people list',
  ended_code_removed: 'unlock ended: code removed', ended_code_replaced: 'unlock ended: code replaced',
  ended_no_host: 'unlock ended: host no longer granted',
}
const envSentence = (row) => ENV_SENTENCE[row.name]?.[row.status] || row.status
const ordered = (scopes) => SCOPES.map(row => row.id).filter(id => scopes.includes(id))

const access = ref(null)
const loadError = ref(null)
const busy = ref(false)
const error = ref(null)

const people = computed(() => access.value?.people || [])
const grantsOf = (key) => (access.value?.grants || []).filter(grant => grant.person === key)
const envNotes = computed(() => (access.value?.env_lists || []).filter(row => row.set))
const listed = computed(() => new Set(people.value.map(person => person.key)))
// A people list with a problem lists nobody, so nothing is an orphan then.
const orphans = computed(() => (access.value?.people_problems?.length ? []
  : (access.value?.grants || []).filter(grant => !listed.value.has(grant.person))))

const audit = ref([])
const auditLine = (row) => (AUDIT_SAID[row.event] || row.event) + (row.via ? ` (${row.via})` : '')
async function load() {
  try {
    access.value = await fetchAccess()
    loadError.value = null
    audit.value = access.value.projects_mode ? (await fetchAccessAudit()).rows : []
  } catch (exc) { loadError.value = exc.message }
}
onMounted(load)

async function write(call, after = () => {}) {
  busy.value = true
  error.value = null
  try {
    access.value = await call()
    after()
  } catch (exc) { error.value = exc.message } finally { busy.value = false }
}

// --- adding a person ----------------------------------------------------------
const draft = ref(null)
const lookup = ref({ transport: 'slack', query: '', busy: false, error: null, found: null })
// A new person is not tracked unless the operator says so; the first one listed
// is who the operator credential acts for, and is (#777).
const emptyDraft = () => ({ key: '', name: '', slack: [], matrix: [], manual: false, track_time: !people.value.length })
function startAdd() {
  editing.value = null
  draft.value = emptyDraft()
  lookup.value = { transport: 'slack', query: '', busy: false, error: null, found: null }
}
async function runLookup() {
  lookup.value = { ...lookup.value, busy: true, error: null, found: null }
  try {
    const reply = await lookupAccount(lookup.value.transport, lookup.value.query.trim())
    lookup.value = { ...lookup.value, busy: false, found: reply.account }
  } catch (exc) {
    // The transport's reason, and the id fields to type the account by hand.
    lookup.value = { ...lookup.value, busy: false, error: exc.message }
    draft.value.manual = true
  }
}
function useAccount() {
  const account = lookup.value.found
  const list = draft.value[account.transport]
  if (!list.includes(account.id)) list.push(account.id)
  if (!draft.value.name) draft.value.name = account.name
  if (!draft.value.key) draft.value.key = (account.handle || '').replace(/^@/, '').split(':')[0].toLowerCase()
  lookup.value = { ...lookup.value, query: '', found: null }
}
const clean = (ids) => ids.map(item => String(item).trim()).filter(Boolean)
const saveAdd = () => write(() => addPerson({ key: draft.value.key.trim(), name: draft.value.name.trim() || undefined,
  slack: clean(draft.value.slack), matrix: clean(draft.value.matrix), track_time: draft.value.track_time }),
() => { draft.value = null })

// --- editing and removing ---------------------------------------------------------
const editing = ref(null)
const removing = ref(null)
function startEdit(person) {
  draft.value = null
  editing.value = { key: person.key, name: person.name || '', slack: [...person.slack], matrix: [...person.matrix] }
}
const saveEdit = () => write(() => updatePerson(editing.value.key, { name: editing.value.name.trim(),
  slack: clean(editing.value.slack), matrix: clean(editing.value.matrix) }), () => { editing.value = null })
const remove = (key) => write(() => removePerson(key), () => { removing.value = null })

// --- time tracking (#777) ---------------------------------------------------------
const tracked = (person) => person.track_time !== false
const actsAs = (person) => person.key === access.value?.default_person
const setTracking = (person, on) => write(() => updatePerson(person.key, { track_time: !!on }))

// --- one-time codes for the host unlock (spec section 9) ----------------------------
// The secret is shown once, while enrolling, and saved only when a code from it checks out.
const enrolling = ref(null)
async function startTotp(person) {
  cancel()
  busy.value = true
  try {
    const { enrollment } = await beginTotp(person.key)
    enrolling.value = { key: person.key, ...enrollment }
  } catch (exc) { error.value = exc.message } finally { busy.value = false }
}
const saveTotp = (code) => write(() => confirmTotp(enrolling.value.key, code), () => { enrolling.value = null })
const dropTotp = (key) => write(() => removeTotp(key))
// A wrong-code stop lasts until cleared here (#754, spec section 9).
const clearStop = (key) => write(() => clearHostStop(key), load)
const stoppedPeople = computed(() => people.value.filter(person => person.host_stopped).map(person => person.key))

// --- grants -------------------------------------------------------------------
const granting = ref(null)
function startGrant(person) {
  granting.value = { person: person.key, place: 'channel', channel: '', scopes: [] }
}
const applyPreset = (target, preset) => {
  target.scopes = ordered([...preset.scopes, ...(target.scopes.includes('host') ? ['host'] : [])])
}
const saveGrant = () => write(() => addGrant({ person: granting.value.person, place: granting.value.place,
  channel: granting.value.place === 'channel' ? granting.value.channel.trim() : undefined,
  scopes: ordered(granting.value.scopes) }), () => { granting.value = null })
const changing = ref(null)
const startChange = (grant) => { changing.value = { id: grant.id, scopes: [...grant.scopes] } }
const saveChange = () => write(() => updateGrant(changing.value.id, ordered(changing.value.scopes)),
  () => { changing.value = null })
const dropGrant = (grant) => write(() => removeGrant(grant.id))
const placeLine = (grant) => grant.place === 'any' ? 'Any channel (each channel\'s own project)'
  : `${grant.label} → ${grant.project_name || grant.project_id}`

// --- run limits (#764) ----------------------------------------------------------
// Live runs a person may own per channel and in total; empty is no limit, 0 is none.
const limiting = ref(null)
const shown = (value) => (value === null || value === undefined ? '' : String(value))
const parsed = (text) => (String(text ?? '').trim() === '' ? null : Number(String(text).trim()))
const wholeOrEmpty = (text) => { const value = parsed(text); return value === null || (Number.isInteger(value) && value >= 0) }
const limitsValid = computed(() => !!limiting.value && wholeOrEmpty(limiting.value.per_channel)
  && wholeOrEmpty(limiting.value.total))
const limited = (person) => person.limits && (person.limits.per_channel !== null || person.limits.total !== null)
function limitLine(person) {
  const { per_channel: perChannel = null, total = null } = person.limits || {}
  const parts = []
  if (perChannel !== null) parts.push(`${perChannel} per channel`)
  if (total !== null) parts.push(`${total} in total`)
  const live = person.live_runs ? ` (${person.live_runs} live now)` : ''
  return `Live runs: ${parts.length ? parts.join(', ') : 'no limit'}${live}`
}
function startLimits(person) {
  cancel()
  limiting.value = { key: person.key, per_channel: shown(person.limits?.per_channel), total: shown(person.limits?.total) }
}
const saveLimits = () => write(() => setPersonLimits(limiting.value.key, {
  per_channel: parsed(limiting.value.per_channel), total: parsed(limiting.value.total) }), () => { limiting.value = null })
const clearLimits = (person) => write(() => setPersonLimits(person.key, { per_channel: null, total: null }))

function cancel() {
  draft.value = null
  editing.value = null
  granting.value = null
  changing.value = null
  enrolling.value = null
  limiting.value = null
  error.value = null
}
const dirty = computed(() => !!draft.value || !!editing.value || !!granting.value || !!changing.value
  || !!enrolling.value || !!limiting.value)
watch([dirty, busy], () => emit('state', { dirty: dirty.value, saving: busy.value }), { immediate: true })
defineExpose({ reset: cancel, load })
</script>

<template>
  <div class="people-access">
    <v-alert v-if="loadError" type="error" density="compact" class="mb-3">{{ loadError }}</v-alert>
    <template v-if="access">
      <SettingsSection title="People" heading-id="people-access-people"
        description="Everyone the platform knows, and the Slack and Matrix accounts that are them. Time tracking uses the same list: Time says whose time it tracks.">
        <v-alert v-if="access.people_problems.length" type="warning" density="compact" class="people-problems mb-3">
          config.json's people list has a problem, so nobody is recognised: {{ access.people_problems.join('; ') }}
        </v-alert>
        <v-alert v-if="stoppedPeople.length" type="warning" density="compact" class="people-host-stops mb-3">
          Host codes are stopped for {{ stoppedPeople.join(', ') }} after five wrong codes. Codes are not checked,
          and a right one does not unlock, until you clear the stop on their row. Check with them first that the
          codes were theirs.
        </v-alert>
        <v-table density="compact" class="people-table">
          <thead><tr><th>Key</th><th>Name</th><th>Slack</th><th>Matrix</th><th>Time</th><th /></tr></thead>
          <tbody>
            <template v-for="person in people" :key="person.key">
              <tr v-if="editing?.key !== person.key" class="people-row" :data-person="person.key">
                <td><code>{{ person.key }}</code></td>
                <td>{{ person.name || person.key }}</td>
                <td>{{ person.slack.join(', ') }}</td>
                <td>{{ person.matrix.join(', ') }}</td>
                <td class="text-no-wrap">
                  <span class="people-track-cell"
                    :title="actsAs(person) ? 'You act as this person, so their time is always tracked.' : undefined">
                    <v-switch :model-value="tracked(person)" color="primary" density="compact" hide-details inset
                      class="people-track" :aria-label="`track ${person.key}'s time`"
                      :disabled="busy || (actsAs(person) && tracked(person))"
                      @update:model-value="on => setTracking(person, on)" />
                    <v-chip v-if="!tracked(person)" size="x-small" class="people-not-tracked">time not tracked</v-chip>
                  </span>
                </td>
                <td class="text-end text-no-wrap">
                  <v-btn v-if="person.host_stopped" size="x-small" variant="tonal" color="warning"
                    class="people-host-stop mr-1" :aria-label="`clear the host code stop for ${person.key}`"
                    :disabled="busy" @click="clearStop(person.key)">
                    codes stopped · clear
                  </v-btn>
                  <v-chip v-if="person.totp" size="x-small" class="people-totp-on mr-1" closable
                    :close-label="`remove ${person.key}'s one-time code`" @click:close="dropTotp(person.key)">
                    one-time code
                  </v-chip>
                  <v-btn v-else :icon="mdiShieldKeyOutline" variant="text" size="small"
                    :aria-label="`enroll a one-time code for ${person.key}`" class="people-totp"
                    @click="startTotp(person)" />
                  <v-btn :icon="mdiPencilOutline" variant="text" size="small" :aria-label="`edit ${person.key}`"
                    class="people-edit" @click="startEdit(person)" />
                  <v-btn :icon="mdiDeleteOutline" variant="text" size="small" :aria-label="`remove ${person.key}`"
                    class="people-remove" @click="removing = person.key" />
                </td>
              </tr>
              <tr v-else class="people-editing">
                <td><code>{{ person.key }}</code></td>
                <td><v-text-field v-model="editing.name" label="Name" density="compact" hide-details /></td>
                <td><v-combobox v-model="editing.slack" label="Slack user ids" multiple chips closable-chips
                  density="compact" hide-details class="people-slack" /></td>
                <td><v-combobox v-model="editing.matrix" label="Matrix ids" multiple chips closable-chips
                  density="compact" hide-details class="people-matrix" /></td>
                <td />
                <td class="text-end text-no-wrap">
                  <v-btn variant="text" size="small" @click="cancel">Cancel</v-btn>
                  <v-btn color="primary" variant="flat" size="small" class="people-save" :loading="busy"
                    @click="saveEdit">Save</v-btn>
                </td>
              </tr>
            </template>
            <tr v-if="!people.length"><td colspan="6" class="text-medium-emphasis">Nobody is listed.</td></tr>
          </tbody>
        </v-table>
        <TotpEnrollment v-if="enrolling" :enrollment="enrolling" :busy="busy" @save="saveTotp" @cancel="cancel" />
        <v-alert v-if="removing" type="warning" density="compact" class="people-confirm mt-3">
          Remove {{ removing }}? Their grants go too; their time entries stay in the work repo.
          <template #append>
            <v-btn variant="text" size="small" @click="removing = null">Keep</v-btn>
            <v-btn color="error" variant="flat" size="small" class="people-remove-confirm" :loading="busy"
              @click="remove(removing)">Remove</v-btn>
          </template>
        </v-alert>
        <div v-if="draft" class="people-add mt-3">
          <div class="people-lookup">
            <v-select v-model="lookup.transport" :items="[{ value: 'slack', title: 'Slack' }, { value: 'matrix', title: 'Matrix' }]"
              label="Transport" density="compact" hide-details class="people-lookup-transport" />
            <v-text-field v-model="lookup.query" density="compact" hide-details class="people-lookup-query"
              :label="lookup.transport === 'slack' ? 'Slack handle or user id' : 'Matrix id (@name:server)'"
              @keydown.enter="runLookup" />
            <v-btn variant="tonal" class="people-lookup-run" :loading="lookup.busy" :disabled="!lookup.query.trim()"
              @click="runLookup">Look up</v-btn>
          </div>
          <v-alert v-if="lookup.error" type="warning" density="compact" class="people-lookup-error">
            {{ lookup.error }} Enter the id below instead.
          </v-alert>
          <v-alert v-if="lookup.found" type="info" density="compact" class="people-lookup-found">
            {{ lookup.found.name }} · <code>{{ lookup.found.id }}</code>
            <span v-if="lookup.found.handle && lookup.found.handle !== lookup.found.id"> · @{{ lookup.found.handle }}</span>
            <template #append>
              <v-btn color="primary" variant="flat" size="small" class="people-lookup-use" @click="useAccount">Use this account</v-btn>
            </template>
          </v-alert>
          <v-text-field v-model="draft.key" label="Key" density="compact" class="people-key" persistent-hint
            hint="Lowercase letters, digits, '.', '_' or '-'; also the directory under timesheet.d/." />
          <v-text-field v-model="draft.name" label="Name" density="compact" hide-details class="people-name" />
          <template v-if="draft.manual || draft.slack.length || draft.matrix.length">
            <v-combobox v-model="draft.slack" label="Slack user ids" multiple chips closable-chips density="compact"
              hide-details class="people-add-slack" />
            <v-combobox v-model="draft.matrix" label="Matrix ids (@user:server)" multiple chips closable-chips
              density="compact" hide-details class="people-add-matrix" />
          </template>
          <v-btn v-else variant="text" size="small" class="people-manual" @click="draft.manual = true">Enter ids instead</v-btn>
          <v-switch v-model="draft.track_time" label="Track time" color="primary" density="compact" inset
            class="people-add-track" :disabled="!people.length" persistent-hint
            :hint="people.length ? 'Off by default: their messages start no timer until you turn this on.'
              : 'The first person is who you act as, so their time is tracked.'" />
          <div class="d-flex ga-2">
            <v-btn variant="text" @click="cancel">Cancel</v-btn>
            <v-btn color="primary" variant="flat" class="people-add-save" :loading="busy"
              :disabled="!draft.key.trim()" @click="saveAdd">Add</v-btn>
          </div>
        </div>
        <template #actions>
          <v-btn v-if="!draft" variant="tonal" :prepend-icon="mdiAccountPlusOutline" class="people-new"
            @click="startAdd">Add a person</v-btn>
        </template>
      </SettingsSection>

      <SettingsSection title="Grants" heading-id="people-access-grants"
        description="Where each person may mention the assistant, and what they may ask for. A channel grant reaches the project that channel routes to.">
        <v-alert v-if="!access.projects_mode" type="info" density="compact" class="grants-need-projects mb-3">
          Grants need projects mode. Until it is on, the host allow lists decide who reaches the assistant.
        </v-alert>
        <div v-if="envNotes.length" class="grants-env mb-3">
          <p v-for="row in envNotes" :key="row.name" class="text-body-small mb-1" :data-env="row.name" :data-status="row.status">
            <code>{{ row.name }}</code> {{ envSentence(row) }}.
          </p>
        </div>
        <v-alert v-if="access.projects_mode && !access.grants_active" type="info" density="compact"
          class="grants-first mb-3">
          Saving the first grant moves channel mentions off the DM allow lists for good; they keep deciding
          direct messages only. Grant everyone who should keep reaching the assistant.
        </v-alert>
        <div v-for="person in people" :key="person.key" class="grants-person mb-4" :data-person="person.key">
          <h3 class="text-title-small">{{ person.name || person.key }}</h3>
          <p v-if="access.grants_active && !grantsOf(person.key).length" class="text-body-small text-medium-emphasis mb-1">
            No grants: the assistant does not answer them.
          </p>
          <div v-for="grant in grantsOf(person.key)" :key="grant.id" class="grant-row" :data-grant="grant.id">
            <div class="grant-place">{{ placeLine(grant) }}</div>
            <div v-if="grant.place === 'channel' && !grant.routed" class="grant-unrouted text-body-small text-warning">
              Routes to no project yet; mentions here reach General.
            </div>
            <template v-if="changing?.id === grant.id">
              <v-chip-group v-model="changing.scopes" multiple column class="grant-scopes-edit">
                <v-chip v-for="scope in SCOPES" :key="scope.id" :value="scope.id" filter size="small"
                  :title="scope.hint">{{ scope.label }}</v-chip>
              </v-chip-group>
              <div class="d-flex ga-2">
                <v-btn v-for="preset in PRESETS" :key="preset.id" variant="text" size="small"
                  :class="`grant-preset grant-preset-${preset.id}`" @click="applyPreset(changing, preset)">{{ preset.title }}</v-btn>
                <v-spacer />
                <v-btn variant="text" size="small" @click="cancel">Cancel</v-btn>
                <v-btn color="primary" variant="flat" size="small" class="grant-change-save" :loading="busy"
                  :disabled="!changing.scopes.length" @click="saveChange">Save</v-btn>
              </div>
            </template>
            <div v-else class="d-flex align-center flex-wrap ga-1">
              <v-chip v-for="scope in grant.scopes" :key="scope" size="small" class="grant-scope">{{ scope }}</v-chip>
              <v-btn :icon="mdiPencilOutline" variant="text" size="small" :aria-label="`change grant ${grant.id}`"
                class="grant-change" @click="startChange(grant)" />
              <v-btn :icon="mdiDeleteOutline" variant="text" size="small" :aria-label="`remove grant ${grant.id}`"
                class="grant-remove" :disabled="busy" @click="dropGrant(grant)" />
            </div>
          </div>
          <div v-if="granting?.person === person.key" class="grant-add mt-2">
            <v-radio-group v-model="granting.place" inline hide-details density="compact" class="grant-place-pick">
              <v-radio label="A channel or room" value="channel" />
              <v-radio label="Any channel" value="any" />
            </v-radio-group>
            <v-text-field v-if="granting.place === 'channel'" v-model="granting.channel" density="compact"
              class="grant-channel" label="Slack channel (#name, id or link) or Matrix room" hide-details />
            <v-chip-group v-model="granting.scopes" multiple column class="grant-scopes">
              <v-chip v-for="scope in SCOPES" :key="scope.id" :value="scope.id" filter size="small"
                :title="scope.hint">{{ scope.label }}</v-chip>
            </v-chip-group>
            <div class="d-flex ga-2 flex-wrap">
              <v-btn v-for="preset in PRESETS" :key="preset.id" variant="text" size="small"
                :class="`grant-preset grant-preset-${preset.id}`" @click="applyPreset(granting, preset)">{{ preset.title }}</v-btn>
              <v-spacer />
              <v-btn variant="text" size="small" @click="cancel">Cancel</v-btn>
              <v-btn color="primary" variant="flat" size="small" class="grant-add-save" :loading="busy"
                :disabled="!granting.scopes.length || (granting.place === 'channel' && !granting.channel.trim())"
                @click="saveGrant">Grant</v-btn>
            </div>
          </div>
          <v-btn v-else-if="access.projects_mode" variant="text" size="small" :prepend-icon="mdiPlus"
            class="grant-new" @click="startGrant(person)">Add a grant</v-btn>
          <div v-if="access.projects_mode" class="person-limits mt-1" :data-person="person.key">
            <div v-if="limiting?.key === person.key" class="d-flex align-center flex-wrap ga-2">
              <v-text-field v-model="limiting.per_channel" type="number" min="0" density="compact" hide-details
                class="limit-per-channel" label="Live runs per channel" placeholder="No limit" />
              <v-text-field v-model="limiting.total" type="number" min="0" density="compact" hide-details
                class="limit-total" label="Live runs in total" placeholder="No limit" />
              <v-btn variant="text" size="small" @click="cancel">Cancel</v-btn>
              <v-btn color="primary" variant="flat" size="small" class="limit-save" :loading="busy"
                :disabled="!limitsValid" @click="saveLimits">Save</v-btn>
            </div>
            <div v-else class="d-flex align-center flex-wrap ga-1">
              <span class="limit-line text-body-small">{{ limitLine(person) }}{{ access.grants_active ? '' : ' (enforced once grants are active)' }}</span>
              <v-btn :icon="mdiPencilOutline" variant="text" size="small" :aria-label="`change run limits of ${person.key}`"
                class="limit-change" @click="startLimits(person)" />
              <v-btn v-if="limited(person)" variant="text" size="small" class="limit-clear" :disabled="busy"
                @click="clearLimits(person)">No limit</v-btn>
            </div>
          </div>
        </div>
        <div v-if="orphans.length" class="grants-orphans mt-2">
          <h3 class="text-title-small">Grants for people no longer listed</h3>
          <p class="text-body-small text-medium-emphasis">Left by an edit of config.json; nobody holds them until a
            person with that key is added again, which drops them.</p>
          <div v-for="grant in orphans" :key="grant.id" class="grant-orphan d-flex align-center ga-2" :data-grant="grant.id">
            <code>{{ grant.person }}</code> {{ placeLine(grant) }}
            <v-btn :icon="mdiDeleteOutline" variant="text" size="small" :aria-label="`remove grant ${grant.id}`"
              class="grant-orphan-remove" :disabled="busy" @click="dropGrant(grant)" />
          </div>
        </div>
      </SettingsSection>
      <SettingsSection v-if="access.projects_mode" title="Host audit" heading-id="people-access-audit"
        description="Each unlock, lock and lapse of host, each wrong code, and each stop and its clearing. No message text is kept.">
        <v-table v-if="audit.length" density="compact" class="host-audit">
          <tbody>
            <tr v-for="row in audit" :key="row.id" class="host-audit-row" :data-event="row.event">
              <td class="text-no-wrap">{{ row.at }}</td>
              <td><code>{{ row.person }}</code></td>
              <td>{{ auditLine(row) }}</td>
            </tr>
          </tbody>
        </v-table>
        <p v-else class="text-body-2 text-medium-emphasis host-audit-empty">Nothing yet.</p>
      </SettingsSection>
      <v-alert v-if="error" type="error" density="compact" class="people-access-error mt-3">{{ error }}</v-alert>
    </template>
  </div>
</template>

<style scoped>
.people-add { display: grid; gap: 8px; max-width: 560px; }
.people-track-cell { display: inline-flex; align-items: center; gap: 4px; }
.people-lookup { display: grid; grid-template-columns: 140px 1fr auto; gap: 8px; align-items: center; }
.grant-row { padding: 6px 0; border-bottom: 1px solid rgba(var(--v-border-color), var(--v-border-opacity)); }
.grant-add { display: grid; gap: 8px; max-width: 640px; }
@media (max-width: 600px) {
  .people-lookup { grid-template-columns: 1fr; }
}
</style>
