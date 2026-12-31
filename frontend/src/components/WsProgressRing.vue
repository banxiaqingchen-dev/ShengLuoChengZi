<script setup lang="ts">
/** 环形进度。细描边 + 主色单色，替代旧 Gradio 时代的粗条纹进度条。 */
import { computed } from 'vue'

const props = withDefaults(
  defineProps<{ percent: number; size?: number; label?: string; sub?: string }>(),
  { size: 128 },
)

const radius = computed(() => (props.size - 8) / 2)
const circumference = computed(() => 2 * Math.PI * radius.value)
const offset = computed(() => {
  const p = Math.max(0, Math.min(100, props.percent))
  return circumference.value * (1 - p / 100)
})
const shown = computed(() => Math.round(Math.max(0, Math.min(100, props.percent))))
</script>

<template>
  <div class="flex flex-col items-center gap-2">
    <div class="relative" :style="{ width: `${size}px`, height: `${size}px` }">
      <svg :width="size" :height="size" class="-rotate-90">
        <circle
          :cx="size / 2"
          :cy="size / 2"
          :r="radius"
          fill="none"
          stroke="var(--ws-bg-subtle)"
          stroke-width="4"
        />
        <circle
          :cx="size / 2"
          :cy="size / 2"
          :r="radius"
          fill="none"
          stroke="var(--ws-accent)"
          stroke-width="4"
          stroke-linecap="round"
          :stroke-dasharray="circumference"
          :stroke-dashoffset="offset"
          style="transition: stroke-dashoffset 0.4s ease"
        />
      </svg>
      <div class="absolute inset-0 flex flex-col items-center justify-center">
        <span class="text-title leading-none font-semibold text-ink-1">{{ shown }}%</span>
        <span v-if="label" class="mt-2 text-meta text-ink-2">{{ label }}</span>
      </div>
    </div>
    <p v-if="sub" class="text-meta text-ink-3">{{ sub }}</p>
  </div>
</template>
