<script setup lang="ts">
/**
 * 更新提示弹窗：显示新版本号、更新说明，两个出口「取消更新 / 立即更新」。
 *
 * 遮罩点击等同取消更新（和全站其他弹窗一致）。下载过程在弹窗内显示进度，
 * 不给第二套进度界面，避免同一件事在两个地方各说一半。
 */
import { computed } from 'vue'

import WsButton from '@/components/WsButton.vue'
import { cancelUpdate, percentOf, startUpdate, useUpdate } from '@/composables/useUpdate'
import { useI18n } from '@/i18n'

const { t } = useI18n()
const { state } = useUpdate()

const busy = computed(() => {
  const st = state.download?.status
  return st === 'running' || state.installing
})

const percent = computed(() => percentOf(state.download))

const buttonLabel = computed(() => {
  if (state.installing) return t('正在打开安装程序')
  if (state.download?.status === 'running') return t('下载中 {p1}%', { p1: percent.value })
  return t('立即更新')
})

/** Release 正文是 Markdown，这里只做去符号，保留分行与原意 */
const notes = computed(() => {
  const raw = state.check?.notes ?? ''
  const text = raw
    .replace(/\r\n/g, '\n')
    .replace(/\*\*(.+?)\*\*/g, '$1')
    .replace(/^#{1,6}\s*/gm, '')
    .replace(/`([^`]+)`/g, '$1')
    .trim()
  return text || t('此版本没有填写更新说明')
})

function formatSize(bytes: number): string {
  if (!bytes) return ''
  const mb = bytes / (1024 * 1024)
  return mb >= 1 ? `${mb.toFixed(1)} MB` : `${(bytes / 1024).toFixed(0)} KB`
}
</script>

<template>
  <Teleport to="body">
    <div
      v-if="state.open && state.check"
      class="fixed inset-0 z-50 flex items-center justify-center bg-black/40 px-4"
      @click.self="cancelUpdate()"
    >
      <div class="relative w-full max-w-lg rounded-lg border border-line bg-surface p-4 shadow-md">
        <div class="flex items-start justify-between gap-4">
          <div class="min-w-0">
            <h3 class="text-body font-medium text-ink-1">
              {{ t('发现新版本 {p1}', { p1: state.check.latest }) }}
            </h3>
            <p class="mt-1 text-meta text-ink-3">
              {{ t('当前版本 {p1}', { p1: state.check.current }) }}
              <span v-if="state.check.asset_name">
                · {{ t('安装包 {p1}', { p1: formatSize(state.check.asset_size) }) }}
              </span>
            </p>
          </div>
          <button
            type="button"
            class="flex h-6 w-6 shrink-0 items-center justify-center rounded-md leading-none text-ink-3 hover:bg-hover hover:text-ink-1"
            :aria-label="t('关闭')"
            @click="cancelUpdate()"
          >
            ×
          </button>
        </div>

        <p class="mt-4 text-meta font-medium text-ink-2">{{ t('更新内容') }}</p>
        <div
          class="mt-2 max-h-[280px] overflow-auto rounded-md border border-line bg-subtle px-4 py-2"
        >
          <pre class="ws-wrap-ok font-sans text-meta leading-relaxed whitespace-pre-wrap text-ink-2">{{
            notes
          }}</pre>
        </div>

        <div v-if="state.download?.status === 'running'" class="mt-4">
          <div class="h-1.5 w-full overflow-hidden rounded-full bg-subtle">
            <div
              class="h-full rounded-full bg-accent transition-[width] duration-300"
              :style="{ width: percent + '%' }"
            />
          </div>
        </div>

        <p v-if="state.error" class="mt-4 text-meta text-danger">{{ state.error }}</p>

        <div class="mt-5 flex justify-end gap-2">
          <WsButton size="sm" :disabled="busy" @click="cancelUpdate()">
            {{ t('取消更新') }}
          </WsButton>
          <WsButton
            size="sm"
            variant="primary"
            :loading="busy"
            :disabled="busy || !state.check.has_update"
            @click="startUpdate()"
          >
            {{ buttonLabel }}
          </WsButton>
        </div>
      </div>
    </div>
  </Teleport>
</template>