<script setup lang="ts">
/**
 * 单行输入框。桌面端高 40px，圆角 8，水平内边距 16。
 *
 * 状态只有四档，不多造：
 *   默认   发丝线边框
 *   悬停   边框加深
 *   聚焦   主色描边 + 18% 主色外发光（用 box-shadow 叠加，不推动布局）
 *   错误   语义红描边 + 下方 13px 红字说明（说明由 WsField 渲染）
 *
 * 数值输入支持 unit 后缀，单位固定在框内右侧，不在标签里重复写。
 * 输入内容超出宽度时横向滚动，不换行、不截断数字。
 */
import { computed } from 'vue'

const props = withDefaults(
  defineProps<{
    type?: 'text' | 'number' | 'password'
    unit?: string
    placeholder?: string
    min?: number
    max?: number
    step?: number | string
    disabled?: boolean
    invalid?: boolean
    id?: string
    /** 控件宽度：默认铺满父容器（单行长度由父级最大宽度控制） */
    width?: 'full' | 'sm' | 'md'
  }>(),
  { type: 'text', disabled: false, invalid: false, width: 'full' },
)

const model = defineModel<any>()

const emit = defineEmits<{ blur: [] }>()

const widthClass = computed(
  () => ({ full: 'w-full', sm: 'w-40', md: 'w-56' })[props.width] ?? 'w-full',
)

const inputValue = computed({
  get: () => (model.value === null || model.value === undefined ? '' : String(model.value)),
  set: (raw: string) => {
    if (props.type === 'number') {
      // 空串不能直接转 Number，否则清空输入的过程中会被写成 0
      model.value = raw === '' ? null : Number(raw)
    } else {
      model.value = raw
    }
  },
})
</script>

<template>
  <div
    class="ws-field-box flex h-10 items-center rounded-lg border bg-surface"
    :class="[
      widthClass,
      invalid ? 'is-invalid border-danger' : 'border-line hover:border-line-strong',
      disabled ? 'opacity-45' : '',
    ]"
  >
    <input
      :id="id"
      v-model="inputValue"
      :type="type"
      :min="min"
      :max="max"
      :step="step"
      :placeholder="placeholder"
      :disabled="disabled"
      :aria-invalid="invalid || undefined"
      class="h-full min-w-0 flex-1 bg-transparent px-4 text-body tabular-nums text-ink-1 outline-none placeholder:text-ink-3"
      @blur="emit('blur')"
    />
    <span v-if="unit" class="shrink-0 pr-4 text-meta text-ink-3">{{ unit }}</span>
  </div>
</template>
