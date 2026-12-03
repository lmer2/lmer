<script setup>
// The files a message carried, under its text (issue 702). A card opens the file
// in the document viewer; one whose file is not in its session's store (a path
// the daemon could not map) is shown, named, and not openable.
import { computed, inject } from 'vue'

import { sessionUploadUrl } from '../api.js'
import { humanBytes, iconFor, kindOf } from '../documentKinds.js'
import { DOCUMENT_CONTEXT, NO_CONTEXT, attachmentEntry, openDocument } from '../documentViewer.js'

const props = defineProps({
  attachments: { type: Array, default: () => [] },
})

// The run view or Ratchet's drawer the conversation sits in (issue 769).
const context = inject(DOCUMENT_CONTEXT, NO_CONTEXT)

const cards = computed(() => props.attachments
  .filter((item) => item && typeof item.name === 'string')
  .map((item) => {
    const entry = attachmentEntry(item, context)
    const image = kindOf(item.name) === 'image' || String(item.media_type || '').startsWith('image/')
    return {
      item,
      entry,
      thumb: entry && image ? sessionUploadUrl(item.session, item.stored) : '',
      size: humanBytes(item.bytes),
    }
  }))
</script>

<template>
  <div v-if="cards.length" class="attachment-cards" role="list" aria-label="attachments">
    <template v-for="card in cards" :key="`${card.item.session}/${card.item.stored || card.item.name}`">
      <button
        v-if="card.entry"
        type="button"
        role="listitem"
        class="attachment-card"
        :aria-label="`open ${card.item.name}`"
        @click="openDocument(card.entry)"
      >
        <img v-if="card.thumb" :src="card.thumb" alt="" class="attachment-thumb" loading="lazy">
        <v-icon v-else :icon="iconFor(card.item.name)" color="primary" size="18" />
        <span class="attachment-name">{{ card.item.name }}</span>
        <span v-if="card.size" class="attachment-size">{{ card.size }}</span>
      </button>
      <span v-else role="listitem" class="attachment-card unavailable" :title="`${card.item.name} is not in this session's upload store`">
        <v-icon :icon="iconFor(card.item.name)" size="18" />
        <span class="attachment-name">{{ card.item.name }}</span>
      </span>
    </template>
  </div>
</template>

<style scoped>
.attachment-cards {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 8px;
}
.attachment-card {
  cursor: pointer;
  font: inherit;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  max-width: 100%;
  min-height: 36px;
  padding: 4px 10px 4px 8px;
  border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  border-radius: 8px;
  background: rgb(var(--v-theme-surface));
  color: inherit;
  font-size: 13px;
}
.attachment-card.unavailable {
  opacity: 0.6;
}
.attachment-thumb {
  width: 28px;
  height: 28px;
  object-fit: cover;
  border-radius: 4px;
}
.attachment-name {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.attachment-size {
  opacity: 0.6;
  font-size: 11px;
}
</style>
