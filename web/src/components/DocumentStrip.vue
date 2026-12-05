<script setup>
// The documents a run (or Ratchet) offers, above its view (issue 702).
// docs/RUN-DOCUMENTS.md describes the behaviour; the shape was approved with the
// operator: a wrapping grid where there is room, one swipeable row on a phone,
// unseen ones marked, and an ✕ that hides a document from this list only.
// Issue 724: "clear" is for documents the operator is done with, and the strip
// takes no space at all while nothing is shown.
import { computed, inject, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { mdiClose, mdiPaperclip } from '@mdi/js'

import { fetchSessionDocuments, markSessionDocument } from '../api.js'
import { iconFor } from '../documentKinds.js'
import { DOCUMENT_CONTEXT, NO_CONTEXT, documentEntry, isOpen, noteDocumentVersion, openDocument } from '../documentViewer.js'
import { ago } from '../format.js'

const props = defineProps({
  sessionId: { type: String, default: '' },
  // Whose documents these are, in the heading: "this run" or "Ratchet".
  owner: { type: String, default: 'this run' },
  now: { type: Number, default: () => Date.now() },
})

// Often enough that an offer shows up while the operator is reading the run.
const REFRESH_MS = 15000
// Rows of the grid shown before "show all".
const GRID_ROWS = 2

// The run view or Ratchet's drawer: which source the viewer names, and where
// comments go (issue 769).
const context = inject(DOCUMENT_CONTEXT, NO_CONTEXT)

const documents = ref([])
const hidden = ref([])
const showHidden = ref(false)
const showAll = ref(false)
const overflowing = ref(false)
const grid = ref(null)
const error = ref('')
let timer = null
let resize = null

const unseen = computed(() => documents.value.filter((row) => !row.seen).length)
const visible = computed(() => documents.value.length > 0)

let requestToken = 0

async function refresh() {
  const token = ++requestToken
  if (!props.sessionId) {
    documents.value = []
    hidden.value = []
    return
  }
  try {
    const listing = await fetchSessionDocuments(props.sessionId)
    // A slower answer for an earlier session (Ratchet's drawer switching
    // project) must not land over the current one.
    if (token !== requestToken) return
    documents.value = listing.documents || []
    hidden.value = listing.hidden || []
    error.value = ''
    // A document offered again while it is open (issue 770): the viewer is told.
    for (const row of [...documents.value, ...hidden.value]) noteDocumentVersion(row, context)
  } catch (exc) {
    if (token !== requestToken) return
    // A session the daemon no longer knows has nothing to offer; anything else
    // is worth a line, because a strip that silently stops updating looks done.
    if (exc.status === 404) {
      documents.value = []
      hidden.value = []
    } else {
      error.value = `documents could not be listed: ${exc.message}`
    }
  }
}

async function open(row) {
  openDocument(documentEntry(row, context))
  if (row.seen) return
  row.seen = true
  try {
    await markSessionDocument(row.session, row.name, { seen: row.version })
  } catch {
    // Seen is a convenience: the next refresh says what the daemon kept.
  }
}

async function hide(row) {
  documents.value = documents.value.filter((other) => other !== row)
  hidden.value = [{ ...row, hidden: true }, ...hidden.value]
  try {
    await markSessionDocument(row.session, row.name, { hidden: row.version })
  } finally {
    await refresh()
  }
}

async function clear(rows) {
  const gone = new Set(rows.map((row) => `${row.session}/${row.name}`))
  const kept = (list) => list.filter((row) => !gone.has(`${row.session}/${row.name}`))
  documents.value = kept(documents.value)
  hidden.value = kept(hidden.value)
  const results = await Promise.allSettled(
    rows.map((row) => markSessionDocument(row.session, row.name, { cleared: row.version })),
  )
  await refresh()
  const failed = results.filter((result) => result.status === 'rejected')
  // After the refresh, which would otherwise clear the line: the rows are back.
  if (failed.length) error.value = `could not clear ${failed.length} document(s): ${failed[0].reason?.message || 'error'}`
}

async function showAgain(row) {
  try {
    await markSessionDocument(row.session, row.name, { hidden: null })
  } finally {
    await refresh()
  }
}

function measure() {
  const element = grid.value
  overflowing.value = Boolean(element) && element.scrollHeight > element.clientHeight + 1
}

function onFocus() {
  if (document.visibilityState !== 'hidden') refresh()
}

onMounted(() => {
  refresh()
  timer = setInterval(() => {
    if (document.visibilityState !== 'hidden') refresh()
  }, REFRESH_MS)
  window.addEventListener('focus', onFocus)
  document.addEventListener('visibilitychange', onFocus)
  if (typeof ResizeObserver === 'function') {
    resize = new ResizeObserver(measure)
    if (grid.value) resize.observe(grid.value)
  }
})

onBeforeUnmount(() => {
  clearInterval(timer)
  window.removeEventListener('focus', onFocus)
  document.removeEventListener('visibilitychange', onFocus)
  resize?.disconnect()
})

watch(() => props.sessionId, refresh)
watch([documents, showAll], measure, { flush: 'post' })
watch(grid, (element) => {
  if (element && resize) resize.observe(element)
})

defineExpose({ refresh })
</script>

<template>
  <section v-if="visible" class="document-strip" :aria-label="`documents from ${owner}`">
    <div class="strip-heading">
      <v-icon :icon="mdiPaperclip" size="x-small" class="me-1" />
      documents from {{ owner }}<template v-if="unseen"> · {{ unseen }} new</template>
    </div>
    <div
      v-if="documents.length"
      ref="grid"
      class="strip-cards"
      :class="{ 'show-all': showAll }"
      :style="{ '--strip-rows': GRID_ROWS }"
      role="list"
    >
      <div
        v-for="row in documents"
        :key="`${row.session}/${row.name}`"
        role="listitem"
        class="doc-card"
        :class="{ unseen: !row.seen, open: isOpen({ ...row, from: 'offer' }) }"
      >
        <button
          type="button"
          class="doc-open"
          :aria-label="`open ${row.name}${row.seen ? '' : ' (new)'}`"
          @click="open(row)"
        >
          <v-icon :icon="iconFor(row.name, row.kind)" color="primary" size="22" />
          <span class="doc-text">
            <span class="doc-name">{{ row.name }}<span v-if="!row.seen" class="doc-dot" aria-hidden="true" /></span>
            <span class="doc-when" :title="row.changed || ''">{{ row.seen ? '' : 'new · ' }}{{ ago(row.changed, now) }}</span>
          </span>
        </button>
        <button type="button" class="doc-hide" :aria-label="`hide ${row.name} from my list`" @click="hide(row)">
          <v-icon :icon="mdiClose" size="16" />
        </button>
      </div>
    </div>
    <div class="strip-links text-body-small">
      <button v-if="overflowing || showAll" type="button" class="strip-link" @click="showAll = !showAll">
        {{ showAll ? 'show fewer' : `show all ${documents.length}` }}
      </button>
      <button v-if="hidden.length" type="button" class="strip-link" @click="showHidden = !showHidden">
        hidden ({{ hidden.length }})
      </button>
      <button
        type="button"
        class="strip-link"
        :aria-label="`clear all documents from ${owner}`"
        @click="clear([...documents, ...hidden])"
      >clear all</button>
      <span v-if="error" class="text-error">{{ error }}</span>
    </div>
    <ul v-if="showHidden && hidden.length" class="hidden-list text-body-small" aria-label="hidden documents">
      <li v-for="row in hidden" :key="`${row.session}/${row.name}`">
        <v-icon :icon="iconFor(row.name, row.kind)" size="16" class="me-1" />
        <span class="doc-name">{{ row.name }}</span>
        <button type="button" class="strip-link ms-2" @click="showAgain(row)">show again</button>
        <button type="button" class="strip-link ms-3" :aria-label="`clear ${row.name}`" @click="clear([row])">clear</button>
      </li>
    </ul>
  </section>
</template>

<style scoped>
.document-strip {
  container-type: inline-size;
  margin: 8px 0 12px;
}
.strip-heading {
  display: flex;
  align-items: center;
  font-size: 0.75rem;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  line-height: 1.6;
  opacity: 0.7;
}
.document-strip button {
  background: none;
  border: 0;
  font: inherit;
  cursor: pointer;
}
/* A phone: one row that scrolls sideways under a thumb. */
.strip-cards {
  display: flex;
  gap: 8px;
  overflow-x: auto;
  padding: 4px 2px 6px;
  scrollbar-width: thin;
}
/* Room for more than a couple: a grid, left to right and then down, two rows
   until "show all". 600px of the strip's own width, not the window's, so the
   same rule holds in a narrowed run column and in Ratchet's drawer. */
@container (min-width: 600px) {
  .strip-cards {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(200px, 1fr));
    grid-auto-rows: 52px;
    overflow: hidden;
    max-height: calc(var(--strip-rows) * 52px + (var(--strip-rows) - 1) * 8px + 10px);
  }
  .strip-cards.show-all {
    max-height: none;
  }
}
.doc-card {
  flex: none;
  display: flex;
  align-items: center;
  min-width: 0;
  min-height: 48px;
  border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  border-radius: 10px;
  background: rgb(var(--v-theme-surface));
}
.doc-card.unseen {
  border-color: rgba(var(--v-theme-primary), 0.55);
}
.doc-card.open {
  box-shadow: inset 0 0 0 1px rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), 0.08);
}
.doc-open {
  flex: 1 1 auto;
  min-width: 0;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 4px 6px 10px;
  text-align: left;
  color: inherit;
  min-height: 44px;
}
.doc-text {
  display: flex;
  flex-direction: column;
  min-width: 0;
}
.doc-name {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 13px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  max-width: 180px;
}
.unseen .doc-name {
  font-weight: 700;
}
.doc-dot {
  display: inline-block;
  width: 7px;
  height: 7px;
  margin-left: 4px;
  border-radius: 50%;
  background: rgb(var(--v-theme-primary));
  vertical-align: middle;
}
.doc-when {
  font-size: 11px;
  opacity: 0.65;
  white-space: nowrap;
}
.doc-hide {
  flex: none;
  width: 36px;
  height: 36px;
  margin-right: 4px;
  border-radius: 50%;
  opacity: 0.55;
  color: inherit;
}
.doc-hide:hover,
.doc-hide:focus-visible {
  opacity: 1;
  background: rgba(var(--v-theme-on-surface), 0.06);
}
.strip-links {
  display: flex;
  gap: 16px;
  margin-top: 2px;
}
.strip-link {
  color: rgb(var(--v-theme-primary));
  padding: 2px 0;
}
.hidden-list {
  list-style: none;
  padding: 4px 0 0;
  margin: 0;
}
.hidden-list li {
  display: flex;
  align-items: center;
  min-height: 32px;
}
</style>
