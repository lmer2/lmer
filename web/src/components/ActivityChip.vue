<script setup>
// One chip for a live session's harness activity: on the assistant's send row,
// and on the run row and drawer. Icon and words carry the state, so it reads
// without colour; neutral like the status strip, because colour in this UI is
// urgency and no activity state has been decided to be urgent.
//
// The elapsed time is the reading's own `seconds`, ticked forward on this device's
// monotonic clock until the next poll replaces it. It restarts whenever the
// session, the state or the reading changes, so a new session or work period never
// inherits the previous one's timer.
//
// A poll that brings no reading (`activity: null`: the platform's read of the
// session timed out) is a missed poll, not a new state: the last reading for the
// same session stays, still ageing, so one slow read does not flip the chip to
// unknown and back. A reading stops being shown at readingLifetimeMs() after it
// arrived: for "Working" and "Waiting" that is the supervisor's own `valid_for`
// when it is sooner, so a held "Working" never outlives the bound the
// supervisor would have applied. Then the chip says unknown rather than
// counting on. That moment has its own timer, so the chip changes at the deadline
// itself rather than at the next one-second tick of the elapsed label.
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { activityView, readingLifetimeMs } from '../activity.js'

const props = defineProps({
  activity: { type: Object, default: null },
  sessionId: { type: String, default: null },
  size: { type: String, default: 'small' },
})

// Whether the chip is reading "Activity unknown", which only the chip knows: it
// lapses to unknown on its own clock, so a parent cannot work it out from the reading
// it passed in.
const emit = defineEmits(['blind'])

const reading = ref(null)
const readingSession = ref(undefined)
const receivedAt = ref(performance.now())
const now = ref(receivedAt.value)
const lapsed = ref(false)
let timer = null
let deadline = null

function arm() {
  clearTimeout(deadline)
  deadline = null
  lapsed.value = false
  const work = reading.value?.work
  if (!work || work.state === 'unknown') return
  deadline = setTimeout(() => {
    lapsed.value = true
    now.value = performance.now()
  }, readingLifetimeMs(work))
}

watch(
  () => [
    props.sessionId, props.activity?.work?.state, props.activity?.work?.waiting_on,
    props.activity?.work?.seconds, props.activity?.work?.valid_for,
  ],
  () => {
    const fresh = props.activity?.work ? props.activity : null
    if (fresh === null && props.sessionId === readingSession.value) return
    reading.value = fresh
    readingSession.value = props.sessionId
    receivedAt.value = performance.now()
    now.value = receivedAt.value
    arm()
  },
  { immediate: true },
)

onMounted(() => { timer = setInterval(() => { now.value = performance.now() }, 1000) })
onBeforeUnmount(() => {
  clearInterval(timer)
  clearTimeout(deadline)
})

const seconds = computed(() => {
  const base = reading.value?.work?.seconds
  if (typeof base !== 'number' || !Number.isFinite(base)) return null
  return base + Math.max(0, now.value - receivedAt.value) / 1000
})

const view = computed(() => {
  const work = reading.value?.work
  if (work && work.state !== 'unknown'
      && (lapsed.value || now.value - receivedAt.value >= readingLifetimeMs(work))) {
    return activityView({ work: { state: 'unknown', reason: 'no-reading', source: work.source } })
  }
  return activityView(reading.value, seconds.value)
})

watch(() => view.value.state === 'unknown', (blind) => emit('blind', blind), { immediate: true })
</script>

<template>
  <v-chip
    class="activity-chip"
    :class="`activity-${view.state}`"
    :size="size"
    :prepend-icon="view.icon"
    :title="view.title"
    :aria-label="view.label"
    variant="tonal"
    label
    data-testid="activity-chip"
  >
    <span class="activity-label">
      <span class="activity-words">{{ view.words }}</span>
      <span v-if="view.time" class="activity-time">{{ ` ${view.time}` }}</span>
    </span>
  </v-chip>
</template>

<style scoped>
/* Truncate rather than wrap: in the send row a two-line chip would push the input
   down every time the label changed.

   Two things cut a label, and Vuetify's content wrapper is why the first one used to
   show no ellipsis: it is a flex item with `min-width: auto`, so it would not shrink
   below its text and the chip's own `overflow: hidden` cut the label instead. Letting
   it shrink makes the ellipsis apply, so words alone end in one.

   A time must never be cut, since "12m" cut short reads as "1". So the label is a
   one-line window on a wrapping row, with the time laid out first: when the words
   cannot fit whole beside the time they wrap onto a second line, which the window
   hides, and what is left is the icon and the time. */
.activity-chip {
  max-width: 100%;
  min-width: 0;
}
.activity-chip :deep(.v-chip__content) {
  min-width: 0;
}
.activity-label {
  display: flex;
  flex-direction: row-reverse;
  flex-wrap: wrap;
  min-width: 0;
  height: 1.25em;
  line-height: 1.25;
  overflow: hidden;
}
.activity-words {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.activity-time {
  order: -1;
  white-space: pre;
}
</style>
