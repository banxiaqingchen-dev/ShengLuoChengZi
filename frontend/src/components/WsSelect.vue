<script setup lang="ts">
import { t } from '@/i18n'
/**
 * 下拉选择。原生 select 包一层，保留键盘与输入法行为，只接管外观。
 *
 * 高度、圆角、边框、聚焦环与 WsInput 完全一致，这样同一张表单里
 * 文本、数字、下拉三种控件的下边缘能对齐成一条线。
 * 箭头用线性图标，不用 emoji，也不用手写三角形。
 */
import { computed } from 'vue'

const props = withDefaults(
  defineProps<{
    options: { value: string | number; label: string }[]
    disabled?: boolean
    invalid?: boolean
    id?: string
    width?: 'full' | 'sm' | 'md'
  }>(),
  { disabled: false, invalid: false, width: 'full' },
)

const model = defineModel<any>()

const widthClass = computed(
  () => ({ full: 'w-full', sm: 'w-40', md: 'w-56' })[props.width] ?? 'w-full',
)
</script>

<template>
  <div
    class="ws-field-box relative flex h-10 items-center rounded-lg border bg-surface"
    :class="[
      widthClass,
      invalid ? 'is-invalid border-danger' : 'border-line hover:border-line-strong',
      disabled ? 'opacity-45' : '',
    ]"
  >
    <select
      :id="id"
      v-model="model"
      :disabled="disabled"
      :aria-invalid="invalid || undefined"
      class="h-full w-full appearance-none bg-transparent pr-10 pl-4 text-body text-ink-1 outline-none"
    >
      <option v-for="o in options" :key="o.value" :value="o.value">{{ t(o.label) }}</option>
    </select>
    <svg
      class="pointer-events-none absolute right-4 h-4 w-4 text-ink-3"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      stroke-width="1.6"
      stroke-linecap="round"
      stroke-linejoin="round"
      aria-hidden="true"
    >
      <path d="m6 9 6 6 6-6" />
    </svg>
  </div>
</template>
