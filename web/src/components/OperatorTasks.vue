<script>
// The chip's last click each project's strip has acted on. Outside setup, so a
// pane mounted again later does not undo a collapse the operator made since.
const honoured = new Map()
</script>

<script setup>
// Ratchet's task list for the operator: things that need them and block nothing.
// It sits at the top of the chat pane and is absent when empty, so it costs no
// space until there is something to do. Collapsed to its one header line, it
// still reads as the sitrep, and that choice is remembered per project.
import { computed, defineAsyncComponent, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import {
  mdiCheck,
  mdiChevronDown,
  mdiChevronUp,
  mdiClipboardCheckOutline,
  mdiFlaskOutline,
  mdiFormatListChecks,
  mdiKeyOutline,
  mdiSend,
  mdiSourceMerge,
  mdiTimerPlayOutline,
  mdiToggleSwitchOutline,
  mdiUndo,
} from '@mdi/js'
import { clearOperatorTask, fetchOperatorTasks, noteOperatorTask, sendSessionInput } from '../api.js'
import { ago } from '../format.js'
import { assistantName } from '../ratchet.js'
import { rememberIds, storedIds } from '../preferences.js'

// Deferred into its own chunk, like every other consumer of the renderer.
const Markdown = defineAsyncComponent(() => import('./Markdown.vue'))

const props = defineProps({
  workspaceId: { type: String, required: true },
  // The count the status poll carries; a change is the cue to re-read the list.
  count: { type: Number, default: 0 },
  // The status poll could not read the list: say so rather than show nothing.
  unreadable: { type: Boolean, default: false },
  // Bumped by every status poll, so a task edited in place is re-read too.
  tick: { type: Number, default: 0 },
  sitrep: { type: String, default: '' },
  // A new value asks the strip to expand: the bar chip's click.
  expand: { type: Number, default: 0 },
  now: { type: Number, default: () => Date.now() },
  // The operator's time tracking runs: only then does a row offer to point it at the task.
  timeTracking: { type: Boolean, default: false },
  // Ratchet's live session, and whether it takes a chat message now.
  sessionId: { type: String, default: '' },
  ratchetReady: { type: Boolean, default: false },
  // Why it does not: restarting rather than stopped.
  restarting: { type: Boolean, default: false },
})

const OPERATOR_LIST_COLLAPSED_STORAGE_KEY = 'lmer.tasks.collapsed'
const UNDO_MS = 8000
const SENT_MS = 4000
// The server's limit, so a note is never typed that the clear would refuse.
const NOTE_LIMIT = 1800
const SHOWN = 3
const ICONS = {
  merge: mdiSourceMerge,
  retest: mdiFlaskOutline,
  credential: mdiKeyOutline,
  switch: mdiToggleSwitchOutline,
  decision: mdiClipboardCheckOutline,
  other: mdiFormatListChecks,
}

const tasks = ref([])
const problem = ref(null)
const openId = ref(null)
const showAll = ref(false)
const notes = ref({})
const sent = ref({})
const sending = ref({})
// Cleared rows waiting out their undo window: id -> {task, note, timer, sending}.
const clearing = ref({})
// "Work on this" (issue 797): id -> 'sending' | 'sent'.
const tracking = ref({})
const trackTimers = new Map()
const root = ref(null)
const collapsed = ref(storedIds(() => window.localStorage.getItem(OPERATOR_LIST_COLLAPSED_STORAGE_KEY)).includes(props.workspaceId))
let disposed = false
let reads = 0

function remember(value) {
  collapsed.value = value
  const others = storedIds(() => window.localStorage.getItem(OPERATOR_LIST_COLLAPSED_STORAGE_KEY))
    .filter((id) => id !== props.workspaceId)
  rememberIds((ids) => window.localStorage.setItem(OPERATOR_LIST_COLLAPSED_STORAGE_KEY, ids), value ? [...others, props.workspaceId] : others)
}

async function load() {
  const mine = ++reads
  if (!props.count && !props.unreadable && !Object.keys(clearing.value).length) {
    tasks.value = []
    problem.value = null
    return
  }
  try {
    const reply = await fetchOperatorTasks(props.workspaceId)
    if (disposed || mine !== reads) return
    tasks.value = reply.tasks || []
    problem.value = null
  } catch (exc) {
    if (disposed || mine !== reads) return
    problem.value = exc.message
  }
}

watch(() => [props.count, props.unreadable, props.tick], load, { immediate: true })
// Immediate: the chip's click is often what mounts the chat pane, so the strip
// is born with the request already set.
watch(() => props.expand, (value) => {
  if (!value || honoured.get(props.workspaceId) === value) return
  honoured.set(props.workspaceId, value)
  remember(false)
}, { immediate: true })

// A row stays in place, as its undo line, while its clear is pending.
const rows = computed(() => tasks.value)
const openCount = computed(() => rows.value.filter((task) => !clearing.value[task.id]).length)
const visible = computed(() => (showAll.value ? rows.value : rows.value.slice(0, SHOWN)))
const hidden = computed(() => rows.value.length - visible.value.length)
const present = computed(() => rows.value.length > 0 || props.unreadable || !!problem.value)
const headline = computed(() => (rows.value.length || !(props.unreadable || problem.value)
  ? `${openCount.value} for you`
  : 'tasks for you could not be loaded'))

function meta(task) {
  return [task.state, task.created_at ? ago(task.created_at, props.now) : null].filter(Boolean).join(' · ')
}

// Ratchet points the timer, so the click is a chat message from the operator,
// worded as its instructions expect it (taskdef orchestrate, "Time"). It carries
// no title: Ratchet wrote that, often from an MR or issue title someone else
// chose, and it must not come back to Ratchet as the operator's words.
function trackMessage(task) {
  const run = task.run ? ` (run ${task.run})` : ''
  return `I'm working on task ${task.id} now${run}. Point my time tracking at it.`
}

function trackLabel(task) {
  const label = `tell ${assistantName.value} you are working on: ${task.title}`
  if (props.ratchetReady && props.sessionId) return label
  return `${label} (${assistantName.value} is ${props.restarting ? 'restarting' : 'not running'})`
}

function setTracking(id, value) {
  const { [id]: _was, ...rest } = tracking.value
  tracking.value = value ? { ...rest, [id]: value } : rest
}

// Focus is moved only off what this row replaces, never from where the operator
// went meanwhile (the composer, another row).
function focusAt(id, attribute) {
  const active = document.activeElement
  return !active || active === document.body || !!active.closest?.(`[${attribute}="${id}"]`)
}

async function refocus(id, attribute) {
  await nextTick()
  root.value?.querySelector(`[${attribute}="${id}"]`)?.focus()
}

function expire(id) {
  const back = focusAt(id, 'data-sent') && document.activeElement !== document.body
  setTracking(id, null)
  if (back) refocus(id, 'data-track')
}

async function track(task) {
  if (tracking.value[task.id] === 'sending' || !props.ratchetReady || !props.sessionId) return
  clearTimeout(trackTimers.get(task.id))
  setTracking(task.id, 'sending')
  try {
    await sendSessionInput(props.sessionId, trackMessage(task), { workspaceId: props.workspaceId })
    if (disposed) return
    problem.value = null
    const ours = focusAt(task.id, 'data-track')
    setTracking(task.id, 'sent')
    trackTimers.set(task.id, setTimeout(() => expire(task.id), SENT_MS))
    if (ours) refocus(task.id, 'data-sent')
  } catch (exc) {
    if (disposed) return
    setTracking(task.id, null)
    problem.value = `Could not tell ${assistantName.value} about "${task.title}": ${exc.message}`
  }
}

function toggle(task) {
  openId.value = openId.value === task.id ? null : task.id
}

async function send(task) {
  const note = (notes.value[task.id] || '').trim()
  if (!note || sending.value[task.id]) return
  sending.value = { ...sending.value, [task.id]: true }
  try {
    await noteOperatorTask(task.id, note, props.workspaceId)
    if (disposed) return
    notes.value = { ...notes.value, [task.id]: '' }
    sent.value = { ...sent.value, [task.id]: true }
    problem.value = null
  } catch (exc) {
    if (!disposed) problem.value = exc.message
  } finally {
    if (!disposed) sending.value = { ...sending.value, [task.id]: false }
  }
}

async function done(task) {
  const note = (notes.value[task.id] || '').trim()
  const timer = setTimeout(() => commit(task.id), UNDO_MS)
  clearing.value = { ...clearing.value, [task.id]: { task, note, timer } }
  if (openId.value === task.id) openId.value = null
  // The button that had focus is gone; keyboard focus goes to its undo.
  await nextTick()
  root.value?.querySelector(`[data-undo="${task.id}"]`)?.focus()
}

function undo(task) {
  const pending = clearing.value[task.id]
  if (!pending || pending.sending) return
  clearTimeout(pending.timer)
  const { [task.id]: _gone, ...rest } = clearing.value
  clearing.value = rest
}

async function commit(id) {
  const pending = clearing.value[id]
  if (!pending || disposed) return
  // A poll already in flight read the list before this clear and must not
  // bring the task back.
  reads += 1
  // Past this point undo could no longer stop the clear, so it goes.
  const hadFocus = root.value?.querySelector(`[data-undo="${id}"]`) === document.activeElement
  clearing.value = { ...clearing.value, [id]: { ...pending, sending: true } }
  if (hadFocus) nextTick(() => root.value?.querySelector('.tasks-head')?.focus())
  try {
    await clearOperatorTask(id, pending.note, props.workspaceId)
    if (disposed) return
    forget(id)
    problem.value = null
  } catch (exc) {
    if (disposed) return
    // Already gone: Ratchet withdrew it during the undo window.
    if (exc.status === 404) forget(id)
    else problem.value = `Could not clear "${pending.task.title}": ${exc.message}`
  } finally {
    reads += 1
    if (!disposed) {
      const { [id]: _gone, ...rest } = clearing.value
      clearing.value = rest
    }
  }
}

function forget(id) {
  tasks.value = tasks.value.filter((task) => task.id !== id)
  const { [id]: _note, ...remaining } = notes.value
  notes.value = remaining
}

// Leaving inside the undo window sends nothing: the task stays, which is the
// safe way for an unsent clear to fail.
onBeforeUnmount(() => {
  disposed = true
  for (const pending of Object.values(clearing.value)) clearTimeout(pending.timer)
  for (const timer of trackTimers.values()) clearTimeout(timer)
})

defineExpose({ collapsed, tasks })
</script>

<template>
  <section v-if="present" ref="root" class="operator-tasks mb-3" :aria-label="`${assistantName} · tasks for you`">
    <button type="button" class="tasks-head" :aria-expanded="!collapsed" @click="remember(!collapsed)">
      <v-icon :icon="mdiFormatListChecks" size="18" class="tasks-icon" />
      <span class="tasks-count">{{ headline }}</span>
      <span v-if="sitrep" class="tasks-sitrep text-medium-emphasis">· {{ sitrep }}</span>
      <v-spacer />
      <v-icon :icon="collapsed ? mdiChevronDown : mdiChevronUp" size="18" />
    </button>
    <p v-if="problem" class="text-body-small text-error mt-1 mb-1" role="alert">{{ problem }}</p>
    <div v-if="!collapsed" class="tasks-rows">
      <template v-for="task in visible" :key="task.id">
        <div v-if="clearing[task.id]" class="task-cleared text-body-small" role="status">
          <v-icon :icon="mdiCheck" size="16" color="success" />
          <template v-if="clearing[task.id].sending">
            <span class="task-cleared-text">Cleared “{{ task.title }}” — telling {{ assistantName }}…</span>
          </template>
          <template v-else>
            <span class="task-cleared-text">Cleared “{{ task.title }}” — {{ assistantName }} is told in 8 s</span>
            <v-btn variant="text" size="small" :prepend-icon="mdiUndo" :data-undo="task.id" @click="undo(task)">undo</v-btn>
          </template>
        </div>
        <div v-else class="task" :class="{ 'task-open': openId === task.id }">
          <div class="task-row">
            <v-icon :icon="ICONS[task.kind] || ICONS.other" size="18" class="tasks-icon" />
            <div class="task-text">
              <span class="task-title">{{ task.title }}</span>
              <span v-if="meta(task)" class="task-meta text-medium-emphasis">{{ meta(task) }}</span>
            </div>
            <v-btn :icon="openId === task.id ? mdiChevronUp : mdiChevronDown" variant="text" size="small" density="comfortable"
              :aria-label="`${openId === task.id ? 'hide' : 'show'} details of ${task.title}`"
              :aria-expanded="openId === task.id" @click="toggle(task)" />
            <template v-if="timeTracking">
              <span v-if="tracking[task.id] === 'sent'" class="task-sent text-body-small text-medium-emphasis"
                role="status" tabindex="-1" :data-sent="task.id">sent to {{ assistantName }}</span>
              <v-btn v-else class="task-track" :icon="mdiTimerPlayOutline" variant="text" size="small"
                density="comfortable" :data-track="task.id" :aria-label="trackLabel(task)" :title="trackLabel(task)"
                :disabled="!ratchetReady || !sessionId" :loading="tracking[task.id] === 'sending'" @click="track(task)" />
            </template>
            <v-btn variant="tonal" size="small" color="success" :prepend-icon="mdiCheck"
              :aria-label="`done: ${task.title}`" @click="done(task)">done</v-btn>
          </div>
          <div v-if="openId === task.id" class="task-body">
            <Markdown v-if="task.description" :text="task.description" class="text-body-medium mb-2" />
            <div class="task-reply">
              <v-text-field v-model="notes[task.id]" :label="`note to ${assistantName} (optional)`" density="compact"
                hide-details variant="filled" :id="`task-note-${task.id}`" :maxlength="NOTE_LIMIT" @keydown.enter.prevent="send(task)" />
              <v-btn variant="tonal" size="small" :prepend-icon="mdiSend" :loading="!!sending[task.id]"
                :disabled="!(notes[task.id] || '').trim()" @click="send(task)">send</v-btn>
            </div>
            <p v-if="sent[task.id]" class="text-body-small text-medium-emphasis mt-1 mb-0">
              Sent. Done clears the task; any note in the field goes with it.
            </p>
          </div>
        </div>
      </template>
      <button v-if="hidden > 0" type="button" class="tasks-more text-body-small" @click="showAll = true">
        <v-icon :icon="mdiChevronDown" size="16" /> {{ hidden }} more
      </button>
    </div>
  </section>
</template>

<style scoped>
.operator-tasks {
  flex: none;
}
.tasks-head {
  appearance: none;
  border: 0;
  background: transparent;
  color: inherit;
  font: inherit;
  cursor: pointer;
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  min-height: 36px;
  padding: 0 4px;
  border-radius: 4px;
  text-align: start;
}
.tasks-head:hover,
.tasks-head:focus-visible {
  background: rgba(var(--v-theme-on-surface), .06);
}
.tasks-count {
  font-weight: 600;
  white-space: nowrap;
}
.tasks-sitrep {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.tasks-icon {
  color: rgb(var(--v-theme-primary));
  flex: none;
}
.tasks-rows {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-top: 4px;
  max-height: 45vh;
  overflow-y: auto;
}
.task {
  border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  border-inline-start: 3px solid rgb(var(--v-theme-primary));
  border-radius: 4px;
  background: rgb(var(--v-theme-surface));
}
.task-row {
  display: flex;
  align-items: center;
  gap: 8px;
  min-height: 44px;
  padding: 4px 6px 4px 10px;
}
.task-text {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  column-gap: 8px;
  overflow: hidden;
}
/* The title is what identifies a task (issue 724). Title and state share the line
   when both fit; otherwise the state wraps under the title, and the two line
   heights add up to the row's own 36px of content, so it never grows. */
.task-title {
  font-weight: 500;
  line-height: 20px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  min-width: 0;
}
.task-meta {
  font-size: .8125rem;
  line-height: 16px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  min-width: 0;
}
.task-sent {
  flex: none;
  white-space: nowrap;
}
.task-body {
  padding: 4px 10px 10px 36px;
}
.task-reply {
  display: flex;
  align-items: center;
  gap: 8px;
}
.task-cleared {
  display: flex;
  align-items: center;
  gap: 8px;
  min-height: 36px;
  padding: 0 6px 0 10px;
  border: 1px dashed rgba(var(--v-border-color), .3);
  border-radius: 4px;
}
.task-cleared-text {
  flex: 1;
  min-width: 0;
}
.tasks-more {
  appearance: none;
  border: 0;
  background: transparent;
  color: inherit;
  cursor: pointer;
  display: flex;
  align-items: center;
  gap: 4px;
  padding: 2px 10px;
  opacity: .8;
}
</style>
