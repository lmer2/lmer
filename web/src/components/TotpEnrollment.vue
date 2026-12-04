<script setup>
// Enrolling a person's one-time code for the host unlock (#754 slice 4). Its own
// chunk, with the QR encoder: only enrolling pays for it (vite.config.js).
import { onMounted, ref } from 'vue'
import QRCode from 'qrcode'

const props = defineProps({
  enrollment: { type: Object, required: true },
  busy: { type: Boolean, default: false },
})
const emit = defineEmits(['save', 'cancel'])

const code = ref('')
const qr = ref('')
onMounted(async () => {
  const svg = await QRCode.toString(props.enrollment.uri, { type: 'svg', margin: 1 })
  qr.value = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`
})
const valid = () => /^[0-9]{6}$/.test(code.value.trim())
</script>

<template>
  <div class="people-totp-enroll mt-3" role="dialog" :aria-label="`one-time code for ${enrollment.key}`">
    <p class="text-body-2 mb-2">
      Scan this into an authenticator app for <code>{{ enrollment.key }}</code>, then type the code it shows.
      The code unlocks <code>host</code> from a direct message to the bot.
    </p>
    <img v-if="qr" :src="qr" alt="QR code of the one-time code link" class="people-totp-qr" width="180" height="180">
    <p class="text-caption mt-2">Or enter this key by hand: <code class="people-totp-secret">{{ enrollment.secret }}</code></p>
    <div class="d-flex align-center ga-2 mt-2">
      <v-text-field v-model="code" label="Code from the app" density="compact" hide-details
        inputmode="numeric" maxlength="6" class="people-totp-code" style="max-width: 12rem" />
      <v-btn variant="text" size="small" @click="emit('cancel')">Cancel</v-btn>
      <v-btn color="primary" variant="flat" size="small" class="people-totp-save" :loading="busy"
        :disabled="!valid()" @click="emit('save', code.trim())">Save</v-btn>
    </div>
  </div>
</template>
