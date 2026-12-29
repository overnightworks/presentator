<script setup lang="ts">
import { computed } from 'vue'

import { controlLanguage, controlWords, currentWords } from '../controls-words'
import { useSession } from '../copresenter/session'

const words = computed(currentWords)
const { on, heard, heardLanguage, answer, answerLanguage, error, speaking, capturing, setOn } = useSession()
</script>

<template>
  <aside
    class="copresenter"
    :lang="controlLanguage"
    :data-on="on"
    :data-capturing="capturing"
    :data-speaking="speaking"
    :aria-label="controlWords ? (on ? words['controls.presenterOn'] : words['controls.presenterOff']) : undefined"
  >
    <span
      v-if="error"
      class="fault"
    >{{ error }}</span>
    <button
      class="switch"
      type="button"
      role="switch"
      :aria-checked="on"
      :aria-label="words['controls.switch']"
      :title="words['controls.switch']"
      @click="setOn(!on)"
    >
      <span
        class="track"
        :data-on="on"
      >
        <span class="thumb" />
      </span>
      <span class="label">{{ words['controls.switch'] }}</span>
    </button>
    <section
      v-if="on && heard"
      class="panel"
    >
      <p
        class="line heard"
        :lang="heardLanguage"
      >
        {{ heard }}
      </p>
      <p
        v-if="answer"
        class="line answer"
        :lang="answerLanguage"
      >
        {{ answer }}
      </p>
    </section>
  </aside>
</template>

<style scoped>
.copresenter {
  flex: 1;
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: center;
  column-gap: 8px;
  min-width: 0;
  color: CanvasText;
  font: 14px/1.3 system-ui, sans-serif;
}
.switch {
  grid-column: 2;
  grid-row: 1;
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 44px;
  min-height: 44px;
  padding: 0 8px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: inherit;
  cursor: pointer;
  font: inherit;
}
.switch:focus-visible {
  outline: 2px solid CanvasText;
  outline-offset: 2px;
}
.panel {
  grid-column: 1 / -1;
  grid-row: 2;
  justify-self: end;
  box-sizing: border-box;
  width: min(420px, 100%);
  max-height: min(42vh, 360px);
  margin-top: 4px;
  padding: 8px 12px;
  overflow-y: auto;
  border: 1px solid color-mix(in srgb, currentcolor 20%, transparent);
  border-radius: 8px;
}
.track {
  width: 36px;
  height: 20px;
  border-radius: 999px;
  background: #6b7280;
  position: relative;
  flex-shrink: 0;
}
.track[data-on="true"] { background: #059669; }
.thumb {
  position: absolute;
  top: 2px;
  left: 2px;
  width: 16px;
  height: 16px;
  border-radius: 50%;
  background: #fff;
  transition: transform 120ms linear;
}
.track[data-on="true"] .thumb { transform: translateX(16px); }
.label { font-weight: 650; }
.line { margin: 6px 0 0; }
.line:first-child { margin-top: 0; }
.heard { opacity: 0.8; }
.answer { font-weight: 550; }
.fault {
  grid-column: 1;
  grid-row: 1;
  justify-self: end;
  min-width: 0;
  color: #b45309;
  font-weight: 600;
  overflow-wrap: anywhere;
}
/* Slidev marks the dark scheme with html.dark and sets no color-scheme on
   light pages, so the compiled light-dark() never reaches its light value. */
html.dark .fault { color: #fbbf24; }
@media (prefers-reduced-motion: reduce) {
  .thumb { transition: none; }
}
</style>
