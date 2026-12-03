<script setup>
// One document, beside the content or over it (issues 702, 769; docs/RUN-DOCUMENTS.md).
// What is shown follows the type the daemon read off the bytes, never the name.
import { computed, defineAsyncComponent, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useTheme } from 'vuetify'
import { mdiArrowLeft, mdiClose, mdiCommentPlusOutline, mdiDownload } from '@mdi/js'

import { readFileAt } from '../api.js'
import { highlight, languageFor } from '../documentHighlight.js'
import { humanBytes, iconFor, kindOf } from '../documentKinds.js'
import {
  addComment, adoptVersion, commentable as takesComments, deliveryProblem, discardDraft, draftFor, draftIsStale,
  linedBlock, linesOf, loadDrafts, offsetIn, ordered, placeInRendered, placeInText, placeOfBlock, removeComment,
  sendComments, sendLabel, storageProblem, updateComment,
} from '../documentComments.js'
import { closeDocument, openDocument, viewer } from '../documentViewer.js'
import { ago } from '../format.js'
import { drawCharts } from '../mermaid.js'
import CommentTray from './CommentTray.vue'
import CopyButton from './CopyButton.vue'

const Markdown = defineAsyncComponent(() => import('./Markdown.vue'))

const props = defineProps({
  // 'side' sits in the caller's layout; 'screen' covers the window (a phone).
  layout: { type: String, default: 'side' },
  now: { type: Number, default: () => Date.now() },
})

// Above this text is not drawn; the download still works. Images have no such limit.
const MAX_SHOW_BYTES = 2 * 1024 * 1024
// The control characters no text file carries, as lmer_platform.uploads decides it.
const CONTROL = /[\u0000-\u0008\u000e-\u001f\u007f-\u009f]/
// Comment tints (issue 770) through the CSS Custom Highlight API where there is one.
const highlights = typeof CSS !== 'undefined' && CSS.highlights && typeof Highlight === 'function'
const HIGHLIGHT_NAME = 'lmer-comment'

const theme = useTheme()
const dark = computed(() => Boolean(theme.global.current.value.dark))

const state = ref('idle')
const text = ref('')
const imageUrl = ref('')
const message = ref('')
const showSource = ref(false)
// Shown in the meta line after a re-offered document reloaded by itself.
const updated = ref(false)
let pushed = false
let loadToken = 0

const doc = computed(() => viewer.doc)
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
  if (updated.value) parts.push('updated')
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
  scheduleDecorate()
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
  if (event.key !== 'Escape' || !doc.value) return
  if (editor.value || chip.value || selectionAt.value) {
    dismissComposing()
    return
  }
  close()
}

// --- comments (issue 770; docs/RUN-DOCUMENTS.md, "Comments") -----------------

loadDrafts()
const body = ref(null)
const draft = computed(() => (doc.value ? draftFor(doc.value) : null))
const comments = computed(() => ordered(draft.value?.comments || []))
// Offered text, drawn: an image, a binary file or an attachment takes none.
const canComment = computed(() => takesComments(doc.value) && state.value === 'text')
const viewKind = computed(() => (isMarkdown.value && !showSource.value ? 'rendered' : isCode.value ? 'code' : 'text'))
const blocked = computed(() => (doc.value ? deliveryProblem(doc.value) : ''))
const label = computed(() => (doc.value ? sendLabel(doc.value) : 'Send'))
const sending = ref(false)
const sendError = ref('')
const sentNote = ref('')
// The Comment button beside a selection: {top, left, range}.
const selectionAt = ref(null)
// The chip on a tapped block (touch): {top, element}.
const chip = ref(null)
// The editor card: {id, place, text, top}; `id` null for a new comment.
const editor = ref(null)
const editorText = ref(null)
// Numbered markers at the right edge: {id, number, top}.
const markers = ref([])

// A re-offered document while comments are pending, or a draft written for an
// older version than the one opened: the operator decides (issue 770, point 5).
// Words typed into an open editor count as pending too: a re-offer must not
// reload them away (review of !529).
const composing = computed(() => Boolean(editor.value?.text?.trim()))
const changedSince = computed(() => (comments.value.length > 0 || composing.value)
  && Boolean(viewer.newer || draftIsStale(doc.value)))

function contentRoot() {
  const element = body.value
  if (!element) return null
  if (viewKind.value === 'rendered') return element.querySelector('.viewer-markdown .markdown') || element.querySelector('.viewer-markdown')
  if (viewKind.value === 'code') return element.querySelector('.viewer-fence code')
  return element.querySelector('.viewer-plain')
}

function rectOf(target) {
  return typeof target?.getBoundingClientRect === 'function' ? target.getBoundingClientRect() : null
}

// A viewport rectangle as a position inside the scrolling body.
function within(rect) {
  const element = body.value
  const box = rectOf(element)
  if (!rect || !box) return { top: 0, left: 0 }
  return { top: rect.bottom - box.top + element.scrollTop, left: Math.max(0, rect.left - box.left), rectTop: rect.top - box.top + element.scrollTop }
}

function dismissComposing() {
  editor.value = null
  chip.value?.element?.classList.remove('comment-target')
  chip.value = null
  selectionAt.value = null
}

function onSelectionChange() {
  if (!canComment.value || editor.value) return
  const selection = document.getSelection?.()
  const root = contentRoot()
  if (!selection || !selection.rangeCount || selection.isCollapsed || !root) {
    selectionAt.value = null
    return
  }
  const range = selection.getRangeAt(0)
  if (!root.contains(range.commonAncestorContainer) || !range.toString().trim()) {
    selectionAt.value = null
    return
  }
  const { top, left } = within(rectOf(range))
  selectionAt.value = { top: top + 4, left, range: range.cloneRange() }
}

function placeOf(range) {
  const root = contentRoot()
  if (viewKind.value === 'rendered') return placeInRendered(range, root, text.value)
  return placeInText(range, root, text.value, { markdown: isMarkdown.value })
}

function openEditor(place, top, id = null, initial = '') {
  editor.value = { id, place, text: initial, top }
  selectionAt.value = null
  nextTick(() => editorText.value?.focus?.())
}

function commentOnSelection() {
  const pending = selectionAt.value
  if (!pending) return
  openEditor(placeOf(pending.range), pending.top)
  document.getSelection?.()?.removeAllRanges?.()
}

function commentOnDocument() {
  dismissComposing()
  openEditor({ whole: true }, (body.value?.scrollTop || 0) + 8)
}

function commentOnBlock() {
  const tapped = chip.value
  if (!tapped) return
  tapped.element.classList.remove('comment-target')
  chip.value = null
  openEditor(placeOfBlock(tapped.element, text.value), tapped.top)
}

// A tap (touch only) on a block of the rendered view offers a chip; links and
// controls keep their own taps (issue 770, point 7: chip first).
function onPointerUp(event) {
  if (event.pointerType !== 'touch' || !canComment.value || viewKind.value !== 'rendered' || editor.value) return
  if (event.target.closest?.('a, button, input, textarea, .comment-chip, .comment-marker')) return
  if (document.getSelection?.()?.isCollapsed === false) return
  const block = linedBlock(event.target, contentRoot())
  chip.value?.element?.classList.remove('comment-target')
  if (!block) {
    chip.value = null
    return
  }
  block.classList.add('comment-target')
  const position = within(rectOf(block))
  chip.value = { element: block, top: position.rectTop }
}

function saveEditor() {
  const open = editor.value
  const words = (open?.text || '').trim()
  if (!open || !words) return
  // The comment went while it was being edited (sent here or in another tab):
  // the words stay, and the operator decides (review of !529, round 2).
  if (open.id && !open.gone && !updateComment(doc.value, open.id, words)) {
    open.gone = true
    return
  }
  if (!open.id || open.gone) addComment(doc.value, open.place, words)
  editor.value = null
  sendError.value = ''
}

function onEditorKey(event) {
  if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) {
    event.preventDefault()
    saveEditor()
  }
}

function editComment(comment) {
  const marker = markers.value.find((each) => each.id === comment.id)
  openEditor(comment, marker ? marker.top + 24 : (body.value?.scrollTop || 0) + 8, comment.id, comment.text)
}

async function send() {
  if (sending.value || !comments.value.length) return
  sending.value = true
  sendError.value = ''
  const target = doc.value
  try {
    await sendComments(target)
    sentNote.value = `Sent to ${target.owner || 'the session'}.`
    if (viewer.newer) openDocument(viewer.newer)
  } catch (exc) {
    sendError.value = `Not sent: ${exc.message || exc}`
  } finally {
    sending.value = false
  }
}

function discardAll() {
  discardDraft(doc.value)
  editor.value = null
  if (viewer.newer) openDocument(viewer.newer)
}

function showNewVersion() {
  if (viewer.newer) openDocument(viewer.newer)
  adoptVersion(doc.value)
}

// Text node and offset at a character offset of `element`'s text.
function pointAt(element, offset) {
  const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT)
  let left = offset
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    if (left <= node.textContent.length) return [node, left]
    left -= node.textContent.length
  }
  return null
}

function rangeOver(element, start, end) {
  const from = pointAt(element, start)
  const to = pointAt(element, end)
  if (!from || !to) return null
  const range = document.createRange()
  range.setStart(...from)
  range.setEnd(...to)
  return range
}

function lineOffset(source, line) {
  let at = 0
  for (let count = 1; count < line; count += 1) {
    const next = source.indexOf('\n', at)
    if (next < 0) return at
    at = next + 1
  }
  return at
}

// The innermost marked block holding a line.
function blockFor(root, line) {
  let found = null
  for (const element of root.querySelectorAll('[data-source-lines]')) {
    const lines = linesOf(element)
    if (lines && lines[0] <= line && line <= lines[1]) found = element
  }
  return found
}

// The quote's drawn text, between the start of the block holding its first line
// and the end of the one holding its last: never text further on that happens to
// read the same (review of !529, round 3). A comment without lines is looked
// for anywhere.
function quoteRange(root, block, comment) {
  if (!comment.quote) return null
  const whole = root.textContent
  let from = 0
  let to = whole.length
  if (block) {
    const last = blockFor(root, comment.endLine ?? comment.startLine) || block
    from = offsetIn(root, block, 0)
    to = offsetIn(root, last, last.childNodes.length)
  }
  const at = whole.indexOf(comment.quote, from)
  return at >= 0 && at + comment.quote.length <= to ? rangeOver(root, at, at + comment.quote.length) : null
}

// The quote is still in the source at the lines it was made on.
function quoteInSource(comment) {
  if (!comment.quote || comment.startLine == null) return false
  const lines = text.value.split('\n').slice(comment.startLine - 1, comment.endLine ?? comment.startLine)
  return lines.join('\n').includes(comment.quote)
}

// Where each comment is drawn: a tint over its quote and a numbered marker.
function decorate() {
  const root = contentRoot()
  for (const element of body.value?.querySelectorAll('.commented-block') || []) element.classList.remove('commented-block')
  if (highlights) CSS.highlights.delete(HIGHLIGHT_NAME)
  if (!root || !canComment.value) {
    markers.value = []
    return
  }
  const ranges = []
  const drawn = []
  comments.value.forEach((comment, index) => {
    if (comment.block === 'document') return
    let range = null
    let anchor = null
    if (viewKind.value === 'rendered') {
      const block = comment.startLine != null ? blockFor(root, comment.startLine) : null
      range = quoteRange(root, block, comment)
      // Still there, drawn or (made in the source view, with its markup) in the
      // source at its lines: marked. Gone, as after a rewrite: the tray alone.
      const there = range || quoteInSource(comment)
      anchor = there ? block || range : null
      if (there && block && !highlights) block.classList.add('commented-block')
    } else if (comment.startLine != null) {
      const from = lineOffset(text.value, comment.startLine)
      const at = comment.quote ? root.textContent.indexOf(comment.quote, from) : -1
      range = at >= 0 ? rangeOver(root, at, at + comment.quote.length) : null
      anchor = range
    }
    if (range) ranges.push(range)
    const position = anchor ? within(rectOf(anchor)) : null
    if (position) drawn.push({ id: comment.id, number: index + 1, top: position.rectTop })
  })
  if (highlights && ranges.length) CSS.highlights.set(HIGHLIGHT_NAME, new Highlight(...ranges))
  markers.value = drawn
}

let decorating = false
function scheduleDecorate() {
  if (decorating) return
  decorating = true
  nextTick(() => {
    decorating = false
    decorate()
  })
}

watch([comments, viewKind, state, () => text.value], scheduleDecorate, { flush: 'post' })

// Nothing pending: a newer version replaces the copy on screen by itself.
// Nothing pending and nothing being typed: a newer version replaces the copy on
// screen by itself. Otherwise it waits for the operator (the notice above).
watch(() => [viewer.newer, comments.value.length, composing.value], ([newer, count, typing]) => {
  if (newer && !count && !typing) {
    openDocument(newer)
    updated.value = true
  }
})

let resize = null
watch(body, (element, previous) => {
  if (previous) {
    previous.removeEventListener('pointerup', onPointerUp)
    resize?.disconnect()
  }
  if (!element) return
  element.addEventListener('pointerup', onPointerUp)
  if (typeof ResizeObserver === 'function') {
    resize = new ResizeObserver(scheduleDecorate)
    resize.observe(element)
  }
})

watch(doc, (current, previous) => {
  // Another version of the same document keeps an open editor and its words.
  if (current?.name !== previous?.name || current?.key !== previous?.key) {
    updated.value = false
    sentNote.value = ''
    dismissComposing()
  } else {
    // The drawn blocks are replaced; a chip or a selection on them is gone.
    selectionAt.value = null
    chip.value = null
  }
  sendError.value = ''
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
  document.addEventListener('selectionchange', onSelectionChange)
})

onBeforeUnmount(() => {
  window.removeEventListener('popstate', onPopState)
  window.removeEventListener('keydown', onKey)
  document.removeEventListener('selectionchange', onSelectionChange)
  body.value?.removeEventListener('pointerup', onPointerUp)
  resize?.disconnect()
  if (highlights) CSS.highlights.delete(HIGHLIGHT_NAME)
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
        <div class="text-body-small viewer-meta">
          <span v-if="doc.owner" class="viewer-source">from {{ doc.owner }}</span>{{ doc.owner && meta ? ' · ' : '' }}{{ meta }}
        </div>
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
      <v-btn
        v-if="canComment"
        :icon="mdiCommentPlusOutline"
        variant="text"
        size="small"
        aria-label="comment on document"
        title="comment on the whole document"
        @click="commentOnDocument"
      />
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
    <div v-if="changedSince" class="viewer-changed text-body-small" role="status">
      <span>{{ doc.name }} was offered again since you commented.</span>
      <span class="changed-actions">
        <v-btn size="small" variant="text" :disabled="Boolean(blocked) || sending || !comments.length" @click="send">Send as they are</v-btn>
        <v-btn size="small" variant="text" @click="discardAll">Discard</v-btn>
        <v-btn v-if="viewer.newer" size="small" variant="text" @click="showNewVersion">Show the new version</v-btn>
        <v-btn v-else size="small" variant="text" @click="showNewVersion">Keep them on this version</v-btn>
      </span>
    </div>
    <div ref="body" class="viewer-body">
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
          <Markdown :text="fenced" document :highlight="highlight" class="viewer-fence" @rendered="scheduleDecorate" />
        </div>
        <pre v-else class="viewer-plain">{{ text }}</pre>
        <template v-if="canComment">
          <button
            v-for="marker in markers"
            :key="marker.id"
            type="button"
            class="comment-marker"
            :style="{ top: `${marker.top}px` }"
            :aria-label="`comment ${marker.number}`"
            @click="editComment(comments[marker.number - 1])"
          >{{ marker.number }}</button>
          <v-btn
            v-if="selectionAt && !editor"
            class="comment-float"
            :style="{ top: `${selectionAt.top}px`, left: `${selectionAt.left}px` }"
            size="small"
            color="primary"
            variant="flat"
            :prepend-icon="mdiCommentPlusOutline"
            @mousedown.prevent
            @click="commentOnSelection"
          >Comment</v-btn>
          <v-btn
            v-if="chip && !editor"
            class="comment-chip comment-float"
            :style="{ top: `${chip.top}px`, right: '8px' }"
            size="small"
            color="primary"
            variant="flat"
            :prepend-icon="mdiCommentPlusOutline"
            @click="commentOnBlock"
          >Comment</v-btn>
          <div v-if="editor" class="comment-editor" :style="{ top: `${editor.top}px` }" role="group" aria-label="comment">
            <div v-if="editor.place.whole || editor.place.block === 'document'" class="editor-quote text-body-small">
              on the whole document
            </div>
            <div v-else-if="editor.place.quote" class="editor-quote text-body-small">“{{ editor.place.quote.length > 160 ? `${editor.place.quote.slice(0, 160)}…` : editor.place.quote }}”</div>
            <textarea
              ref="editorText"
              v-model="editor.text"
              class="editor-text"
              rows="3"
              aria-label="your comment"
              placeholder="Your comment"
              @keydown="onEditorKey"
            />
            <p v-if="editor.gone" class="editor-gone text-body-small" role="status">
              This comment was already sent or removed. Save your words as a new comment?
            </p>
            <div class="editor-actions">
              <v-btn size="small" variant="text" @click="editor = null">Cancel</v-btn>
              <v-btn size="small" variant="flat" color="primary" :disabled="!editor.text.trim()" @click="saveEditor">
                {{ editor.gone ? 'Save as a new comment' : 'Save' }}
              </v-btn>
            </div>
          </div>
        </template>
      </template>
    </div>
    <p v-if="sentNote && !comments.length" class="viewer-sent text-body-small" role="status">{{ sentNote }}</p>
    <p v-if="storageProblem && comments.length" class="viewer-sent text-body-small">{{ storageProblem }}</p>
    <CommentTray
      v-if="canComment && comments.length"
      :comments="comments"
      :layout="layout"
      :send-label="label"
      :blocked="blocked"
      :sending="sending"
      :error="sendError"
      @edit="editComment"
      @focus="editComment"
      @remove="(comment) => removeComment(doc, comment.id)"
      @send="send"
      @discard="discardAll"
    />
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
.viewer-source {
  font-weight: 600;
}
.viewer-body {
  position: relative;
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
/* Comments (issue 770): a tint over each quote where the browser can paint a
   range, a bar beside its block where it cannot, and a numbered marker. */
:global(::highlight(lmer-comment)) {
  background-color: rgba(var(--v-theme-warning), 0.35);
}
.viewer-markdown :deep(.commented-block) {
  box-shadow: -4px 0 0 rgba(var(--v-theme-warning), 0.7);
}
.viewer-markdown :deep(.comment-target) {
  outline: 2px solid rgba(var(--v-theme-primary), 0.6);
  outline-offset: 2px;
  border-radius: 2px;
}
.comment-marker {
  position: absolute;
  right: 2px;
  min-width: 20px;
  height: 20px;
  padding: 0 5px;
  border: 0;
  border-radius: 10px;
  font: inherit;
  font-size: 0.75rem;
  font-weight: 600;
  line-height: 20px;
  cursor: pointer;
  color: rgb(var(--v-theme-on-surface));
  background: rgba(var(--v-theme-warning), 0.55);
}
.comment-float {
  position: absolute;
  z-index: 2;
}
.comment-editor {
  position: absolute;
  z-index: 3;
  left: 12px;
  right: 12px;
  padding: 8px;
  border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  border-radius: 6px;
  background: rgb(var(--v-theme-surface));
  box-shadow: 0 4px 14px rgba(0, 0, 0, 0.18);
}
.editor-quote {
  opacity: 0.75;
  margin-bottom: 4px;
  overflow-wrap: anywhere;
}
.editor-text {
  display: block;
  width: 100%;
  resize: vertical;
  padding: 6px 8px;
  border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  border-radius: 4px;
  font: inherit;
  color: inherit;
  background: rgba(var(--v-theme-on-surface), 0.03);
}
.editor-gone {
  margin: 6px 0 0;
}
.editor-actions {
  display: flex;
  justify-content: flex-end;
  gap: 4px;
  margin-top: 6px;
}
.viewer-changed {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px 8px;
  padding: 6px 12px;
  background: rgba(var(--v-theme-warning), 0.15);
  border-bottom: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
}
.changed-actions {
  display: inline-flex;
  flex-wrap: wrap;
}
.viewer-sent {
  flex: none;
  margin: 0;
  padding: 6px 12px;
  border-top: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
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
