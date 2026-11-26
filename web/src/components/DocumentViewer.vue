<script setup>
// One document, beside the run or over it (issue 702; docs/RUN-DOCUMENTS.md).
// What is shown follows the type the daemon read off the bytes, never the name.
import { computed, defineAsyncComponent, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useTheme } from 'vuetify'
import { mdiArrowLeft, mdiClose, mdiDownload } from '@mdi/js'

import { readFileAt } from '../api.js'
import { highlight, languageFor } from '../documentHighlight.js'
import { humanBytes, iconFor, kindOf } from '../documentKinds.js'
import { closeDocument, viewer } from '../documentViewer.js'
import { ago } from '../format.js'
import { drawCharts } from '../mermaid.js'
import CopyButton from './CopyButton.vue'

const Markdown = defineAsyncComponent(() => import('./Markdown.vue'))

const props = defineProps({
  place: { type: String, default: 'run' },
  // 'side' sits in the caller's layout; 'screen' covers the window (a phone);
  // 'pane' fills its positioned parent (Ratchet's drawer).
  layout: { type: String, default: 'side' },
  now: { type: Number, default: () => Date.now() },
})

// Above this text is not drawn; the download still works. Images have no such limit.
const MAX_SHOW_BYTES = 2 * 1024 * 1024
// The control characters no text file carries, as lmer_platform.uploads decides it.
const CONTROL = /[\u0000-\u0008\u000e-\u001f\u007f-\u009f]/

const theme = useTheme()
const dark = computed(() => Boolean(theme.global.current.value.dark))

const state = ref('idle')
const text = ref('')
const imageUrl = ref('')
const message = ref('')
const showSource = ref(false)
let pushed = false
let loadToken = 0

const doc = computed(() => (viewer.place === props.place ? viewer.doc : null))
const kind = computed(() => (doc.value ? doc.value.kind || kindOf(doc.value.name) : null))
const language = computed(() => (doc.value ? languageFor(doc.value.name) : null))
const isMarkdown = computed(() => kind.value === 'markdown')
const isCode = computed(() => !isMarkdown.value && Boolean(language.value))
const gutter = computed(() => {
  const count = isCode.value ? text.value.replace(/\n$/, '').split('\n').length : 0
  return Array.from({ length: count }, (_, index) => index + 1).join('\n')
})

// One fence around the whole file, longer than any backtick run inside it, so
// the file cannot close the fence and continue as markdown.
const fenced = computed(() => {
  // A loop, not a spread: a file can hold more runs than a call takes arguments.
  let longest = 0
  for (const run of text.value.matchAll(/`+/g)) longest = Math.max(longest, run[0].length)
  const fence = '`'.repeat(Math.max(3, longest + 1))
  return `${fence}${language.value}\n${text.value.replace(/\n$/, '')}\n${fence}`
})

const meta = computed(() => {
  if (!doc.value) return ''
  const parts = [isMarkdown.value ? 'markdown' : (language.value || kind.value)]
  if (typeof doc.value.bytes === 'number') parts.push(humanBytes(doc.value.bytes))
  if (doc.value.changed) parts.push(`offered ${ago(doc.value.changed, props.now)}`)
  else if (doc.value.from === 'attachment') parts.push('attachment')
  return parts.filter(Boolean).join(' · ')
})

function revoke() {
  if (imageUrl.value) URL.revokeObjectURL(imageUrl.value)
  imageUrl.value = ''
}

function isText(buffer) {
  try {
    const decoded = new TextDecoder('utf-8', { fatal: true }).decode(buffer)
    return CONTROL.test(decoded) ? null : decoded
  } catch {
    return null
  }
}

async function load(current) {
  const token = ++loadToken
  revoke()
  text.value = ''
  message.value = ''
  showSource.value = false
  if (!current) {
    state.value = 'idle'
    return
  }
  state.value = 'loading'
  try {
    const { type, bytes } = await readFileAt(current.url)
    if (token !== loadToken) return
    if (type.startsWith('image/')) {
      imageUrl.value = URL.createObjectURL(new Blob([bytes], { type }))
      state.value = 'image'
      return
    }
    if (type.startsWith('text/plain') && bytes.byteLength > MAX_SHOW_BYTES) {
      state.value = 'large'
      return
    }
    const decoded = type.startsWith('text/plain') ? isText(bytes) : null
    if (decoded === null) {
      state.value = 'binary'
      return
    }
    text.value = decoded
    state.value = 'text'
  } catch (exc) {
    if (token !== loadToken) return
    state.value = 'error'
    message.value = exc.status === 404
      ? 'This document is no longer offered: the run withdrew or replaced it.'
      : `It could not be read: ${exc.message}`
  }
}

// Mermaid blocks become charts in the rendered view. A theme change re-renders
// the document (keyed below), so the charts are drawn again in the new colours.
function onRendered(element) {
  if (element) drawCharts(element, { dark: dark.value })
}

function close() {
  if (pushed) {
    // The history entry this view added goes too; popstate then closes it.
    history.back()
    return
  }
  closeDocument()
}

function onPopState() {
  if (!pushed) return
  pushed = false
  closeDocument()
}

function onKey(event) {
  if (event.key === 'Escape' && doc.value) close()
}

watch(doc, (current, previous) => {
  load(current)
  // A phone's back gesture closes the document rather than leaving the page.
  if (props.layout === 'screen' && current && !previous && !pushed) {
    history.pushState({ lmerDocument: true }, '')
    pushed = true
  }
  if (!current && pushed) {
    pushed = false
    history.back()
  }
}, { immediate: true })

onMounted(() => {
  window.addEventListener('popstate', onPopState)
  window.addEventListener('keydown', onKey)
})

onBeforeUnmount(() => {
  window.removeEventListener('popstate', onPopState)
  window.removeEventListener('keydown', onKey)
  revoke()
  // Unmounted while showing (a phone turned to landscape, the run left): the
  // history entry it added would otherwise make the next back press do nothing.
  if (pushed) {
    pushed = false
    history.back()
  }
})
</script>

<template>
  <section
    v-if="doc"
    class="document-viewer"
    :class="`layout-${layout}`"
    :aria-label="`document ${doc.name}`"
    role="dialog"
  >
    <header class="viewer-bar">
      <v-btn
        v-if="layout !== 'side'"
        :icon="mdiArrowLeft"
        variant="text"
        size="small"
        aria-label="back"
        @click="close"
      />
      <v-icon :icon="iconFor(doc.name, kind)" color="primary" size="22" />
      <div class="viewer-title">
        <div class="viewer-name">{{ doc.name }}</div>
        <div class="text-body-small viewer-meta">{{ meta }}</div>
      </div>
      <v-btn-toggle
        v-if="isMarkdown && state === 'text'"
        v-model="showSource"
        density="compact"
        variant="outlined"
        divided
        mandatory
        class="viewer-toggle"
      >
        <v-btn :value="false" size="small">rendered</v-btn>
        <v-btn :value="true" size="small">source</v-btn>
      </v-btn-toggle>
      <CopyButton v-if="state === 'text'" :text="text" label="Copy document" />
      <v-btn
        :icon="mdiDownload"
        :href="doc.url"
        :download="doc.name"
        variant="text"
        size="small"
        aria-label="download"
      />
      <v-btn
        v-if="layout === 'side'"
        :icon="mdiClose"
        variant="text"
        size="small"
        aria-label="close the document"
        @click="close"
      />
    </header>
    <div class="viewer-body">
      <p v-if="state === 'loading'" class="viewer-note">Loading…</p>
      <p v-else-if="state === 'error'" class="viewer-note text-error">{{ message }}</p>
      <p v-else-if="state === 'large'" class="viewer-note">
        This file is too large to show here ({{ humanBytes(doc.bytes) }}). Use download to read it.
      </p>
      <p v-else-if="state === 'binary'" class="viewer-note">
        This file is not text or an image, so it is not shown here. Use download to open it.
      </p>
      <img v-else-if="state === 'image'" :src="imageUrl" :alt="doc.name" class="viewer-image">
      <template v-else-if="state === 'text'">
        <pre v-if="isMarkdown && showSource" class="viewer-plain">{{ text }}</pre>
        <Markdown v-else-if="isMarkdown" :key="dark ? 'dark' : 'light'" :text="text" document :highlight="highlight"
          class="viewer-markdown" @rendered="onRendered" />
        <div v-else-if="isCode" class="viewer-code">
          <pre class="viewer-gutter" aria-hidden="true">{{ gutter }}</pre>
          <Markdown :text="fenced" document :highlight="highlight" class="viewer-fence" />
        </div>
        <pre v-else class="viewer-plain">{{ text }}</pre>
      </template>
    </div>
  </section>
</template>

<style scoped>
.document-viewer {
  display: flex;
  flex-direction: column;
  min-height: 0;
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
}
.layout-side {
  border-left: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
}
.layout-screen {
  position: fixed;
  inset: 0;
  z-index: 2400;
}
.layout-pane {
  position: absolute;
  inset: 0;
  z-index: 5;
}
.viewer-bar {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 8px 8px 12px;
  border-bottom: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  background: rgba(var(--v-theme-on-surface), 0.03);
  flex-wrap: wrap;
}
.viewer-title {
  flex: 1 1 140px;
  min-width: 0;
}
.viewer-name {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-weight: 600;
  overflow-wrap: anywhere;
}
.viewer-meta {
  opacity: 0.7;
}
.viewer-body {
  flex: 1 1 auto;
  overflow: auto;
  padding: 8px 20px 40px;
  -webkit-overflow-scrolling: touch;
}
.viewer-note {
  padding: 16px 0;
}
.viewer-image {
  display: block;
  max-width: 100%;
  height: auto;
  margin: 12px auto;
}
.viewer-plain {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 13px;
  line-height: 1.55;
}
.viewer-markdown {
  font-size: 15px;
  line-height: 1.6;
}
/* A document's headings are its structure; the chat's sizes are for turns. */
.viewer-markdown :deep(h1) { font-size: 1.5rem; margin: 0.6em 0 0.4em; }
.viewer-markdown :deep(h2) { font-size: 1.25rem; margin: 1em 0 0.3em; }
.viewer-markdown :deep(h3) { font-size: 1.08rem; margin: 0.9em 0 0.3em; }
/* A chart wider than the pane scrolls inside its own box; a narrower one keeps
   its drawn size rather than being stretched. */
.viewer-markdown :deep(.mermaid-chart) {
  overflow-x: auto;
  margin: 12px 0;
  padding: 8px;
  border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  border-radius: 6px;
}
.viewer-markdown :deep(.mermaid-chart img) {
  display: block;
  max-width: none;
  height: auto;
  margin: 0 auto;
}
.viewer-markdown :deep(.mermaid-note) {
  font-size: 0.8125rem;
  opacity: 0.75;
  margin: 4px 0 12px;
}
/* The header's copy button copies the whole file; the fence's own is redundant. */
.viewer-fence :deep(.code-copy) {
  display: none;
}
.viewer-code {
  display: flex;
  align-items: flex-start;
  font-size: 13px;
  line-height: 1.55;
}
.viewer-gutter {
  flex: none;
  margin: 0;
  padding: 10px 10px 10px 0;
  text-align: right;
  opacity: 0.45;
  user-select: none;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 13px;
  line-height: 1.55;
}
.viewer-fence {
  flex: 1 1 auto;
  min-width: 0;
}
.viewer-fence :deep(pre) {
  margin: 0;
  padding: 10px 12px;
  font-size: 13px;
  line-height: 1.55;
}
/* highlight.js's class names, in the theme's own colours so dark mode follows. */
.document-viewer :deep(.hljs-keyword),
.document-viewer :deep(.hljs-built_in),
.document-viewer :deep(.hljs-selector-tag),
.document-viewer :deep(.hljs-literal) { color: #a626a4; }
.document-viewer :deep(.hljs-string),
.document-viewer :deep(.hljs-addition),
.document-viewer :deep(.hljs-attr) { color: #50a14f; }
.document-viewer :deep(.hljs-comment),
.document-viewer :deep(.hljs-quote) { color: #8a8b93; font-style: italic; }
.document-viewer :deep(.hljs-title),
.document-viewer :deep(.hljs-section),
.document-viewer :deep(.hljs-name) { color: #4078f2; }
.document-viewer :deep(.hljs-number),
.document-viewer :deep(.hljs-type),
.document-viewer :deep(.hljs-variable),
.document-viewer :deep(.hljs-params) { color: #b76b01; }
.document-viewer :deep(.hljs-deletion) { color: #e45649; }
.document-viewer :deep(.hljs-meta) { color: #4078f2; }
.v-theme--dark .document-viewer :deep(.hljs-keyword),
.v-theme--dark .document-viewer :deep(.hljs-built_in),
.v-theme--dark .document-viewer :deep(.hljs-selector-tag),
.v-theme--dark .document-viewer :deep(.hljs-literal) { color: #c678dd; }
.v-theme--dark .document-viewer :deep(.hljs-string),
.v-theme--dark .document-viewer :deep(.hljs-addition),
.v-theme--dark .document-viewer :deep(.hljs-attr) { color: #98c379; }
.v-theme--dark .document-viewer :deep(.hljs-comment),
.v-theme--dark .document-viewer :deep(.hljs-quote) { color: #7f848e; }
.v-theme--dark .document-viewer :deep(.hljs-title),
.v-theme--dark .document-viewer :deep(.hljs-section),
.v-theme--dark .document-viewer :deep(.hljs-name),
.v-theme--dark .document-viewer :deep(.hljs-meta) { color: #61afef; }
.v-theme--dark .document-viewer :deep(.hljs-number),
.v-theme--dark .document-viewer :deep(.hljs-type),
.v-theme--dark .document-viewer :deep(.hljs-variable),
.v-theme--dark .document-viewer :deep(.hljs-params) { color: #d19a66; }
</style>
