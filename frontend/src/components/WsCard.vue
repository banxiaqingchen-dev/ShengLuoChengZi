<script setup lang="ts">
/**
 * 卡片容器：发丝线边框 + 8px 圆角 + 24px 内距，静止无投影。
 *
 * 设计规则：阴影只给弹窗浮层，卡片靠边框与留白分层；卡片内不再嵌套卡片，
 * 内部的次级分组一律用留白与细分隔线表达。标题左侧不再挂装饰竖条——
 * 布局本身已经能说明层级，辅助元素只会制造噪音。
 */
defineProps<{ title?: string; hint?: string; dense?: boolean }>()
</script>

<template>
  <section
    class="rounded-lg border border-line bg-surface"
    :class="dense ? 'p-4' : 'p-6'"
  >
    <header
      v-if="title || $slots.actions"
      class="mb-4 flex items-center justify-between gap-4"
    >
      <h3 v-if="title" class="text-title font-semibold text-ink-1">{{ title }}</h3>
      <slot name="actions" />
    </header>
    <p v-if="hint" class="mb-4 text-meta leading-relaxed text-ink-3">{{ hint }}</p>
    <slot />
  </section>
</template>
