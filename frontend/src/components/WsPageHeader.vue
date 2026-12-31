<script setup lang="ts">
/**
 * 页面头：24px 标题 + 一行说明 + 右侧操作区。
 * 页面标题一页只出现一次，所以这里也是全站唯一的 h1。
 */
defineProps<{ title: string; subtitle?: string }>()
</script>

<template>
  <header class="mb-6 flex flex-wrap items-end justify-between gap-4">
    <div class="min-w-0">
      <h1 class="text-page font-semibold tracking-tight text-ink-1">{{ title }}</h1>
      <p v-if="subtitle" class="mt-2 text-meta text-ink-2">{{ subtitle }}</p>
    </div>
    <div class="flex items-center gap-2">
      <slot />
    </div>
  </header>
</template>
