<script setup>
// The operator's notice of a wrong-code stop on someone's host codes (#754,
// spec section 9): it lasts until cleared in People and access.
import { onMounted, onUnmounted, ref } from 'vue'
import { fetchHealth } from '../api.js'

const stopped = ref([])
let poll
let pending = false

async function load() {
  if (pending) return
  pending = true
  try {
    const listed = (await fetchHealth())?.access?.host_stopped
    stopped.value = Array.isArray(listed) ? listed : []
  } catch {
    // An unreachable daemon is the fleet view's error to report.
  } finally {
    pending = false
  }
}

onMounted(() => {
  load()
  poll = setInterval(load, 30000)
})
onUnmounted(() => clearInterval(poll))
</script>

<template>
  <v-alert v-if="stopped.length" type="warning" class="host-stops mb-3" role="alert">
    Host codes are stopped for {{ stopped.join(', ') }} after too many wrong codes. They stay stopped until you
    clear them in Platform settings → People and access.
  </v-alert>
</template>
