<script setup lang="ts">
/** 未实现页面的统一占位。列出该页计划内容，避免「点了没反应」的空白页。 */
import { t } from '@/i18n'
import WsCard from './WsCard.vue'
import WsPageHeader from './WsPageHeader.vue'
import WsPill from './WsPill.vue'

withDefaults(
  defineProps<{
    title: string
    subtitle?: string
    dev?: boolean
    planned?: string[]
    note?: string
  }>(),
  { dev: false, planned: () => [] },
)
</script>

<template>
  <div>
    <WsPageHeader :title="title" :subtitle="subtitle">
      <WsPill v-if="dev" kind="warning" :text="t('开发中')" />
    </WsPageHeader>

    <WsCard :title="dev ? t('该页面尚未实现') : t('该页面正在迁移')">
      <p class="text-body text-ink-2">
        {{
          note ||
          (dev
            ? t('此页面在旧版界面中也是静态骨架，点击无响应。功能实现已排入后续批次。')
            : t('后端接口已就绪，页面界面将在后续批次完成。'))
        }}
      </p>
      <ul v-if="planned.length" class="mt-4 flex flex-col gap-2">
        <li
          v-for="(item, i) in planned"
          :key="i"
          class="flex items-start gap-2 text-body text-ink-2"
        >
          <span class="mt-2 h-1 w-1 shrink-0 rounded-full bg-ink-3" />
          {{ t(item) }}
        </li>
      </ul>
    </WsCard>
  </div>
</template>
