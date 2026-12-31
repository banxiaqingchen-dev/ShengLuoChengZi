<script setup lang="ts">
/**
 * 环境检查页。
 *
 * 13 项运行时依赖自查。后端 CheckLevel 是 SKIP/OK/INFO/WARN/FAIL 五个等级，
 * 这里统一映射成中文标签 + 语义色点，不显示后端返回的 emoji 符号。
 */
import { t } from '@/i18n'
import { computed, onMounted, ref } from 'vue'

import { api, ApiError } from '@/api/client'
import type { CheckItem, EnvReport } from '@/api/types'
import WsButton from '@/components/WsButton.vue'
import WsCard from '@/components/WsCard.vue'
import WsPageHeader from '@/components/WsPageHeader.vue'
import WsPill from '@/components/WsPill.vue'
import WsSkeleton from '@/components/WsSkeleton.vue'
import { useToast } from '@/composables/useToast'
import { cacheGet, cacheSet } from '@/composables/viewCache'

const toast = useToast()

/** 缓存上次检查结果（模块作用域，切页回来直接渲染不再显示骨架） */
const CACHE = cacheGet<{ report?: EnvReport }>('env') ?? {}

const report = ref<EnvReport | null>(CACHE.report ?? null)
const loading = ref(false)
const deep = ref(false)
const fixingKey = ref('')

type Kind = 'success' | 'warning' | 'danger' | 'info' | 'muted'

const LEVELS: Record<string, { kind: Kind; text: string }> = {
  OK: { kind: 'success', text: '正常' },
  INFO: { kind: 'info', text: '提示' },
  WARN: { kind: 'warning', text: '警告' },
  FAIL: { kind: 'danger', text: '异常' },
  SKIP: { kind: 'muted', text: '跳过' },
}

const OVERALL: Record<string, string> = {
  OK: '全部正常',
  INFO: '基本正常',
  WARN: '存在警告',
  FAIL: '存在异常',
  SKIP: '已跳过',
}

function lv(level: string): { kind: Kind; text: string } {
  const hit = LEVELS[level]
  if (hit) return { kind: hit.kind, text: t(hit.text) }
  return { kind: 'muted', text: level || t('未知') }
}

const metrics = computed(() => {
  const c = report.value?.counts ?? {}
  return [
    { label: t('正常'), value: c.OK ?? 0, tone: 'text-success' },
    { label: t('提示'), value: c.INFO ?? 0, tone: 'text-info' },
    { label: t('警告'), value: c.WARN ?? 0, tone: 'text-warning' },
    { label: t('异常'), value: c.FAIL ?? 0, tone: 'text-danger' },
  ]
})

const overallText = computed(() =>
  report.value ? t(OVERALL[report.value.overall] ?? report.value.overall) : t('尚未检查'),
)
const checkedAt = computed(() => {
  const ts = report.value?.generated_at
  if (!ts) return ''
  return new Date(ts * 1000).toLocaleTimeString('zh-CN', { hour12: false })
})

async function runCheck() {
  loading.value = true
  try {
    report.value = await api.envCheck(deep.value)
    CACHE.report = report.value
    cacheSet('env', CACHE)
    const bad = (report.value.counts?.FAIL ?? 0) + (report.value.counts?.WARN ?? 0)
    if (bad === 0) toast.success(t('环境检查通过'))
    else toast.warning(t('检查完成，{p1} 项需要关注', { p1: bad }))
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('检查失败'))
  } finally {
    loading.value = false
  }
}

async function doFix(it: CheckItem) {
  if (!it.fix_action) return
  fixingKey.value = it.key
  try {
    const res = await api.envFix(it.fix_action)
    if (res.ok) toast.success(res.message ? t(res.message) : t('已执行修复'))
    else toast.warning(res.message ? t(res.message) : t('该操作需要手动处理'))
    await runCheck()          // 修复后立即复检，让用户看到变化
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('修复失败'))
  } finally {
    fixingKey.value = ''
  }
}

onMounted(runCheck)
</script>

<template>
  <div>
    <WsPageHeader :title="t('环境检查')" :subtitle="t('{p1} 项运行时依赖自查', { p1: report?.items.length ?? 13 })">
      <label class="flex items-center gap-2 text-meta text-ink-2">
        <input v-model="deep" type="checkbox" class="h-4 w-4 rounded-sm accent-[var(--ws-accent)]" />
        {{ t('深度检查') }}
      </label>
      <WsButton size="sm" variant="primary" :loading="loading" @click="runCheck()">
        {{ t('立即检查') }}
      </WsButton>
    </WsPageHeader>

    <!-- 结论条 -->
    <div
      class="mb-4 flex flex-wrap items-center gap-2 rounded-md bg-subtle px-4 py-2 text-meta text-ink-2"
    >
      <span v-if="report">{{ t('共 {p1} 项', { p1: report.items.length }) }}</span>
      <span v-if="checkedAt" class="text-ink-3">{{ t('检查于 {p1}', { p1: checkedAt }) }}</span>
    </div>

    <!-- 汇总指标 -->
    <div class="mb-4 grid grid-cols-2 gap-4 md:grid-cols-4">
      <div v-for="m in metrics" :key="m.label" class="rounded-md bg-subtle px-4 py-2">
        <p class="text-meta text-ink-2">{{ m.label }}</p>
        <p class="mt-2 text-page font-semibold leading-none" :class="m.tone">{{ m.value }}</p>
      </div>
    </div>

    <!-- 明细 -->
    <WsCard :title="t('检查结果')" :hint="t('点击「修复」会立即执行并自动复检，部分项需要手动处理。')">
      <WsSkeleton v-if="!report" :rows="6" :height="46" />
      <div v-else class="flex flex-col gap-2">
        <div
          v-for="it in report.items"
          :key="it.key"
          class="rounded-md border border-line px-4 py-2"
        >
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex min-w-0 items-center gap-2">
              <WsPill :kind="lv(it.level).kind" :text="lv(it.level).text" />
              <span class="truncate text-meta font-medium">{{ t(it.label) }}</span>
            </div>
            <WsButton
              v-if="it.fix_action"
              size="sm"
              variant="ghost"
              :loading="fixingKey === it.key"
              @click="doFix(it)"
            >
              {{ it.fix_label ? t(it.fix_label) : t('修复') }}
            </WsButton>
          </div>
          <p class="mt-2 break-words text-meta text-ink-2">{{ t(it.summary) }}</p>
          <p v-if="it.detail" class="mt-2 break-words text-meta text-ink-3">{{ t(it.detail) }}</p>
        </div>
      </div>
    </WsCard>
  </div>
</template>
