<script setup lang="ts">
/**
 * 轻提示容器。挂在 App 根部，全局只出现一次。
 * 它是真实悬浮元素，所以是全站少数允许用阴影的地方。
 */
import WsIcon from './WsIcon.vue'
import { toasts, useToast } from '@/composables/useToast'

const { dismiss } = useToast()

const tone: Record<string, string> = {
  success: 'border-success text-success bg-success-bg',
  warning: 'border-warning text-warning bg-warning-bg',
  danger: 'border-danger text-danger bg-danger-bg',
  info: 'border-info text-info bg-info-bg',
}

const iconOf: Record<string, 'check' | 'alert' | 'info'> = {
  success: 'check',
  warning: 'alert',
  danger: 'alert',
  info: 'info',
}
</script>

<template>
  <div class="pointer-events-none fixed right-6 bottom-6 z-50 flex flex-col gap-2">
    <button
      v-for="t in toasts"
      :key="t.id"
      type="button"
      class="pointer-events-auto flex max-w-[360px] items-center gap-2 rounded-md border px-4 py-2 text-left text-body shadow-md"
      :class="tone[t.kind]"
      @click="dismiss(t.id)"
    >
      <WsIcon :name="iconOf[t.kind] || 'info'" />
      {{ t.text }}
    </button>
  </div>
</template>
