<script setup>
// The open document's pending comments (issue 770; docs/RUN-DOCUMENTS.md): a
// list with edit and delete, Discard all and Send. On a phone it starts as one
// bar and expands over the lower part of the viewer.
import { computed, ref, watch } from 'vue'
import { mdiChevronDown, mdiChevronUp, mdiDeleteOutline, mdiPencilOutline, mdiSend } from '@mdi/js'

import { placeLabel } from '../documentComments.js'

const props = defineProps({
  comments: { type: Array, default: () => [] },
  // 'side' or 'screen', as the viewer's.
  layout: { type: String, default: 'side' },
  sendLabel: { type: String, default: 'Send' },
  // Why Send cannot go, or '' when it can.
  blocked: { type: String, default: '' },
  sending: { type: Boolean, default: false },
  error: { type: String, default: '' },
})

const emit = defineEmits(['edit', 'remove', 'send', 'discard', 'focus'])

const expanded = ref(props.layout !== 'screen')
const confirming = ref(false)
watch(() => props.comments.length, (count) => { if (!count) confirming.value = false })

const count = computed(() => props.comments.length)
const heading = computed(() => (props.layout === 'screen'
  ? `${count.value} ${count.value === 1 ? 'comment' : 'comments'}`
  : `${count.value} pending ${count.value === 1 ? 'comment' : 'comments'}`))

function quoteStart(comment) {
  const quote = comment.quote.replace(/\s+/g, ' ').trim()
  return quote.length > 80 ? `${quote.slice(0, 80)}…` : quote
}

function discard() {
  confirming.value = false
  emit('discard')
}
</script>

<template>
  <footer class="comment-tray" :class="{ expanded, phone: layout === 'screen' }" aria-label="pending comments">
    <div class="tray-bar">
      <button
        type="button"
        class="tray-toggle"
        :aria-expanded="expanded ? 'true' : 'false'"
        :aria-label="`${expanded ? 'hide' : 'show'} the pending comments`"
        @click="expanded = !expanded"
      >
        <v-icon :icon="expanded ? mdiChevronDown : mdiChevronUp" size="18" />
        <span class="tray-count">{{ heading }}</span>
      </button>
      <v-spacer />
      <template v-if="confirming">
        <span class="text-body-small me-1">discard {{ count }}?</span>
        <v-btn size="small" variant="text" @click="confirming = false">keep</v-btn>
        <v-btn size="small" variant="tonal" color="error" @click="discard">discard</v-btn>
      </template>
      <template v-else>
        <v-btn v-if="expanded" size="small" variant="text" @click="confirming = true">Discard all</v-btn>
        <v-btn
          size="small"
          variant="flat"
          color="primary"
          :prepend-icon="mdiSend"
          :disabled="Boolean(blocked) || sending"
          :loading="sending"
          @click="emit('send')"
        >{{ sendLabel }}</v-btn>
      </template>
    </div>
    <p v-if="blocked" class="tray-line text-body-small">Cannot send: {{ blocked }}.</p>
    <p v-if="error" class="tray-line text-body-small text-error">{{ error }}</p>
    <ol v-if="expanded" class="tray-list">
      <li v-for="(comment, index) in comments" :key="comment.id" class="tray-item">
        <button type="button" class="tray-place text-body-small" @click="emit('focus', comment)">
          <span class="tray-number">{{ index + 1 }}</span>
          {{ placeLabel(comment) }}<template v-if="comment.quote"> · “{{ quoteStart(comment) }}”</template>
        </button>
        <div class="tray-text">{{ comment.text }}</div>
        <div class="tray-actions">
          <v-btn :icon="mdiPencilOutline" size="x-small" variant="text" :aria-label="`edit comment ${index + 1}`"
            @click="emit('edit', comment)" />
          <v-btn :icon="mdiDeleteOutline" size="x-small" variant="text" :aria-label="`delete comment ${index + 1}`"
            @click="emit('remove', comment)" />
        </div>
      </li>
    </ol>
  </footer>
</template>

<style scoped>
.comment-tray {
  flex: none;
  border-top: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  background: rgb(var(--v-theme-surface));
  padding: 6px 8px 8px 12px;
}
.tray-bar {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-wrap: wrap;
}
.tray-toggle {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  background: none;
  border: 0;
  font: inherit;
  font-weight: 600;
  cursor: pointer;
  color: inherit;
  padding: 4px 0;
}
.tray-line {
  margin: 4px 0 0;
}
.tray-list {
  list-style: none;
  margin: 6px 0 0;
  padding: 0;
  max-height: 32vh;
  overflow-y: auto;
}
.phone .tray-list {
  max-height: 45vh;
}
.tray-item {
  display: grid;
  grid-template-columns: 1fr auto;
  column-gap: 8px;
  padding: 6px 0;
  border-top: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
}
.tray-place {
  grid-column: 1;
  text-align: start;
  background: none;
  border: 0;
  padding: 0;
  font: inherit;
  color: inherit;
  opacity: 0.75;
  cursor: pointer;
  overflow-wrap: anywhere;
}
.tray-number {
  display: inline-block;
  min-width: 18px;
  margin-inline-end: 4px;
  border-radius: 9px;
  text-align: center;
  font-weight: 600;
  background: rgba(var(--v-theme-warning), 0.35);
}
.tray-text {
  grid-column: 1;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.tray-actions {
  grid-column: 2;
  grid-row: 1 / span 2;
  display: flex;
  align-items: flex-start;
}
</style>
