<script setup>
import { ref, watch } from 'vue'
import { capNotice, isPlatform, wantMore } from '../platform.js'

// idle -> sent | failed
const state = ref('idle')
watch(capNotice, () => { state.value = 'idle' })

async function ask() {
  state.value = (await wantMore()) ? 'sent' : 'failed'
}
</script>

<template>
  <div v-if="capNotice" class="notice" role="status">
    <p class="msg">{{ capNotice.message }}</p>
    <template v-if="isPlatform && (capNotice.cap === 'runs' || capNotice.cap === 'questions')">
      <span v-if="state === 'sent'" class="after">Thanks, we'll be in touch.</span>
      <template v-else>
        <button type="button" class="more" @click="ask">I want more</button>
        <span v-if="state === 'failed'" class="after">That didn't go through. Try again in a moment.</span>
      </template>
    </template>
    <button type="button" class="close" aria-label="Dismiss" @click="capNotice = null">&times;</button>
  </div>
</template>

<style scoped>
.notice {
  flex: none; display: flex; flex-wrap: wrap; align-items: center; gap: 8px 16px; padding: 10px 16px;
  background: var(--worried-bg); color: var(--ink); border-bottom: 1px solid var(--line); font-family: var(--sans); font-size: 15px;
}
.msg { margin: 0; flex: 1 1 280px; }
.after { color: var(--ink-soft); }
.more {
  min-height: 44px; padding: 0 18px; border-radius: 999px; border: 0; background: var(--orange); color: #fff;
  font: 600 15px var(--sans); cursor: pointer;
}
.close {
  min-width: 44px; min-height: 44px; border: 0; background: none; color: var(--ink); font-size: 24px; cursor: pointer; margin-left: auto;
}
</style>
