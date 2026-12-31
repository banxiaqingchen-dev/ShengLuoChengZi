<script setup lang="ts">
/**
 * 空状态。真实功能页也必须用它，杜绝「一片空白」或「用一句话顶替」。
 * 空状态只说事实，不编造示例数据。
 */
defineProps<{ text: string; hint?: string }>()
</script>

<template>
  <div
    class="flex flex-col items-center justify-center gap-2 rounded-lg border border-dashed border-line-strong px-6 py-10 text-center"
  >
    <p class="text-body text-ink-3">{{ text }}</p>
    <p v-if="hint" class="text-meta text-ink-3">{{ hint }}</p>
  </div>
</template>
