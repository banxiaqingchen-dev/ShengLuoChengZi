<script setup lang="ts">
/**
 * 状态胶囊。全站状态表达的唯一形态（页面内用它，表格内用色点）。
 * kind 与后端语义色一一对应；定高 24px，字号取最小号。
 */
import { computed } from 'vue'
import { t } from '@/i18n'

const props = withDefaults(
  defineProps<{
    kind?: 'success' | 'warning' | 'danger' | 'info' | 'muted' | 'accent'
    text: string
  }>(),
  { kind: 'muted' },
)

const cls = computed(() => {
  const map: Record<string, string> = {
    success: 'bg-success-bg text-success',
    warning: 'bg-warning-bg text-warning',
    danger: 'bg-danger-bg text-danger',
    info: 'bg-info-bg text-info',
    accent: 'bg-accent-soft text-accent',
    muted: 'bg-subtle text-ink-2',
  }
  return map[props.kind] ?? map.muted
})
</script>

<template>
  <span
    class="inline-flex h-6 items-center gap-2 rounded-full px-2 text-meta font-medium whitespace-nowrap"
    :class="cls"
  >
    <span class="h-[6px] w-[6px] rounded-full bg-current" />
    {{ t(text) }}
  </span>
</template>
