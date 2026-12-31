<script setup lang="ts">
/**
 * 开关。替代裸 checkbox：勾选框只有一个 4px 的小方块，命中区域小，
 * 而且「已开启」与「未开启」在视觉上的差别只有一条细线，扫一眼分不清。
 *
 * 轨道 40×24，圆点 16，动效 160ms，只动 transform。
 * 语义正确：role=switch + aria-checked，空格/回车可切换。
 */
const props = withDefaults(
  defineProps<{ disabled?: boolean; id?: string; label?: string }>(),
  { disabled: false },
)

const model = defineModel<any>()
</script>

<template>
  <button
    :id="props.id"
    type="button"
    role="switch"
    :aria-checked="Boolean(model)"
    :aria-label="props.label"
    :disabled="disabled"
    class="ws-switch relative inline-flex h-6 w-10 shrink-0 items-center rounded-full transition-colors"
    :class="model ? 'bg-accent' : 'bg-line-strong'"
    @click="model = !model"
  >
    <span
      class="pointer-events-none block h-4 w-4 rounded-full bg-white transition-transform"
      :class="model ? 'translate-x-[22px]' : 'translate-x-[4px]'"
    />
  </button>
</template>
