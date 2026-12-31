<script setup lang="ts">
import { t } from '@/i18n'

/**
 * 骨架屏。
 *
 * 用途：数据异步加载期间显示灰条占位，明确表达「正在读取」，
 * 避免页面先渲染成空白列表、被误认为界面异常。
 */
withDefaults(
  defineProps<{
    /** 占位条数量 */
    rows?: number
    /** 每条高度（px），按 8 的倍数取值 */
    height?: number
  }>(),
  { rows: 3, height: 40 },
)
</script>

<template>
  <div class="flex flex-col gap-2" aria-busy="true" :aria-label="t('正在加载')">
    <div
      v-for="i in rows"
      :key="i"
      class="animate-pulse rounded-md bg-subtle"
      :style="{ height: `${height}px` }"
    />
  </div>
</template>
