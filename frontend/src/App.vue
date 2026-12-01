<template>
  <PlatformBar />
  <CapNotice />
  <div class="studio">
    <router-view />
  </div>
</template>

<script setup>
import { onMounted } from 'vue'
import PlatformBar from './components/PlatformBar.vue'
import CapNotice from './components/CapNotice.vue'
import { loadUsage, isPlatform, usage } from './platform.js'

// Signed in through the platform, /api/usage answers; run locally it doesn't.
onMounted(async () => {
  const u = await loadUsage()
  usage.value = u
  isPlatform.value = u !== null
})
</script>

<style>
/* Global style reset */
* {
  margin: 0;
  padding: 0;
  box-sizing: border-box;
}

/* The bar and the notice are a column above the studio, which fills the rest. */
#app {
  display: flex;
  flex-direction: column;
  height: 100vh;
  font-family: var(--sans);
  -webkit-font-smoothing: antialiased;
  -moz-osx-font-smoothing: grayscale;
  color: var(--ink);
  background-color: var(--white);
}

/* The studio keeps its light look whatever the theme; only the bar and the notice follow it. */
.studio {
  flex: 1;
  min-height: 0;
  overflow: auto;
  color-scheme: light;
  background: #fff;
  color: #000;
  font-family: 'JetBrains Mono', 'Space Grotesk', 'Noto Sans SC', monospace;
  /* tokens.css turns these dark in the dark theme; the studio's own styles want the light values */
  --white: #FFFFFF;
  --orange: #FF4500;
}
/* Scrollbar styles */
::-webkit-scrollbar {
  width: 8px;
  height: 8px;
}

::-webkit-scrollbar-track {
  background: #f1f1f1;
}

::-webkit-scrollbar-thumb {
  background: #000000;
}

::-webkit-scrollbar-thumb:hover {
  background: #333333;
}

/* Global button styles */
button {
  font-family: inherit;
}
</style>
