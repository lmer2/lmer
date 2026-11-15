<script setup>
// The app bar's count of Ratchet's tasks for the operator. Beside Ratchet's badge
// on a desktop; on a phone the bar row has no width left, so the app puts it in
// the switcher's row below, where the status text gives way to it.
import { computed } from 'vue'
import { mdiAlertOutline, mdiFormatListChecks } from '@mdi/js'
import { assistantName } from '../ratchet.js'

const props = defineProps({
  count: { type: Number, default: 0 },
  // A project's list could not be read: shown, never as "nothing waiting".
  unreadable: { type: Boolean, default: false },
})
defineEmits(['open'])

const words = computed(() => [
  props.count ? `${props.count} ${props.count === 1 ? 'task' : 'tasks'} for you from ${assistantName.value}` : null,
  props.unreadable ? `a task list from ${assistantName.value} could not be read` : null,
].filter(Boolean).join(' · '))
</script>

<template>
  <v-tooltip v-if="count || unreadable" :text="words" location="bottom" open-on-focus>
    <template #activator="{ props: tooltip }">
      <v-btn v-bind="tooltip" class="task-chip" variant="text" rounded="pill" :aria-label="words" @click="$emit('open')">
        <v-icon :icon="unreadable ? mdiAlertOutline : mdiFormatListChecks" size="18" />
        <span class="task-chip-count">{{ count || '!' }}</span>
      </v-btn>
    </template>
  </v-tooltip>
</template>

<style scoped>
.task-chip.v-btn {
  flex: none;
  height: 32px;
  min-width: 0;
  margin-inline-start: 6px;
  padding-inline: 10px;
  background: color-mix(in srgb, currentColor 14%, transparent);
}

.task-chip :deep(.v-btn__content) {
  gap: 6px;
}

.task-chip-count {
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}
</style>
