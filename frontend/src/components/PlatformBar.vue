<script setup>
/* The bar shared with the platform: same colours, 56 px height and phone layout.
   Signed in through the platform it also links back to the platform; run
   locally it shows only the studio's own items. */
import { ref } from 'vue'
import { RouterLink } from 'vue-router'
import { Sun, Moon, Code, LogOut } from 'lucide-vue-next'
import { isPlatform, currentTheme, toggleTheme, logOut } from '../platform.js'

const dark = ref(currentTheme() === 'dark')
function onToggle() {
  dark.value = toggleTheme() === 'dark'
}
</script>

<template>
  <header class="platform">
    <div class="pbar">
      <a v-if="isPlatform" href="/app" class="brand"><span class="mark" aria-hidden="true"></span>SimSend</a>
      <RouterLink v-else :to="{ name: 'Home' }" class="brand"><span class="mark" aria-hidden="true"></span>SimSend</RouterLink>
      <nav class="sections" aria-label="Sections">
        <a v-if="isPlatform" href="/app/ab" class="sec">A/B tests</a>
        <RouterLink :to="{ name: 'Home' }" class="sec" aria-current="page">Customer feedback</RouterLink>
      </nav>
      <div class="right">
        <button type="button" class="theme" :aria-label="dark ? 'Switch to the light theme' : 'Switch to the dark theme'" @click="onToggle">
          <Sun v-if="dark" :size="18" :stroke-width="2" aria-hidden="true" />
          <Moon v-else :size="18" :stroke-width="2" aria-hidden="true" />
        </button>
        <a href="https://github.com/Odradek-ai/SimSend" target="_blank" rel="noopener" class="sec" aria-label="Source code">
          <Code class="ico" :size="18" :stroke-width="2" aria-hidden="true" /><span class="lbl">Source code</span>
        </a>
        <a v-if="isPlatform" href="/account" class="sec">Account</a>
        <button v-if="isPlatform" type="button" class="sec plain" aria-label="Log out" @click="logOut()">
          <LogOut class="ico" :size="18" :stroke-width="2" aria-hidden="true" /><span class="lbl">Log out</span>
        </button>
      </div>
    </div>
  </header>
</template>

<style scoped>
.platform { border-bottom: 1px solid var(--line); background: var(--white); color: var(--ink); font-family: var(--sans); flex: none; }
.pbar { max-width: 1120px; margin: 0 auto; padding: 4px 16px; min-height: 56px; display: flex; align-items: center; gap: 8px 20px; }
.brand { display: inline-flex; align-items: center; gap: 10px; font-weight: 700; font-size: 18px; text-decoration: none; color: var(--ink); min-height: 44px; }
.mark { width: 12px; height: 12px; background: var(--orange); border-radius: 2px; flex: none; }
.sections { display: flex; gap: 4px; }
.sec {
  white-space: nowrap; display: inline-flex; align-items: center; min-height: 44px; padding: 0 14px; border-radius: 999px;
  text-decoration: none; font-weight: 500; font-size: 16px; color: var(--ink);
}
.sec:hover { background: var(--tint); }
.sec[aria-current='page'] { background: var(--orange-soft); }
.ico { display: none; }
.plain { border: 0; background: none; cursor: pointer; font-family: inherit; }
.right { margin-left: auto; display: flex; align-items: center; gap: 4px; }
.theme {
  display: inline-flex; align-items: center; justify-content: center; width: 44px; height: 44px;
  border-radius: 999px; border: 1.5px solid var(--line); background: none; cursor: pointer; margin-right: 4px; color: var(--ink);
}
.theme:hover { border-color: var(--ink); }
/* on a phone the sections drop to a row of their own, under the brand and the menu */
@media (max-width: 520px) {
  .pbar { flex-wrap: wrap; gap: 0 8px; padding: 2px 8px; min-height: 0; }
  .right { order: 2; }
  .sections { order: 3; flex: 0 0 100%; margin: 0 -7px; }
  .sec { padding: 0 12px; }
  /* Source code and Log out shrink to 44 px icon buttons so the right side stays on row 1 */
  .right .sec:has(.ico) { width: 44px; padding: 0; justify-content: center; }
  .ico { display: block; }
  .lbl { display: none; }
}
</style>
