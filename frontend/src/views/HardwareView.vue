<script setup lang="ts">
/**
 * 硬件性能页。
 *
 * 后端矩阵：Vulkan（跨厂商通用）/ CPU（保底）/ CUDA（仅 NVIDIA，需另装）。
 * 应用后端是阻塞操作（单候选最长 90 秒、失败会自动降级到下一候选），
 * 因此按钮期间给出明确提示，避免用户以为界面卡死。
 */
import { t } from '@/i18n'
import { computed, onMounted, ref } from 'vue'

import { api, ApiError } from '@/api/client'
import type { HardwareSnapshot } from '@/api/types'
import WsButton from '@/components/WsButton.vue'
import WsCard from '@/components/WsCard.vue'
import WsPageHeader from '@/components/WsPageHeader.vue'
import WsPill from '@/components/WsPill.vue'
import WsSkeleton from '@/components/WsSkeleton.vue'
import { useToast } from '@/composables/useToast'
import { cacheGet, cacheSet } from '@/composables/viewCache'

const toast = useToast()

/** 缓存上次探测结果，切页回来直接渲染 */
const CACHE = cacheGet<{ snap?: HardwareSnapshot }>('hardware') ?? {}

const snap = ref<HardwareSnapshot | null>(CACHE.snap ?? null)
const loading = ref(!CACHE.snap)

/** 统一写回：更新界面 + 缓存 */
function setSnap(v: HardwareSnapshot) {
  snap.value = v
  CACHE.snap = v
  cacheSet('hardware', CACHE)
}

const BACKEND_LABEL: Record<string, { title: string; note: string }> = {
  vulkan: { title: 'Vulkan（GPU 显卡推理）', note: 'AMD / Intel / NVIDIA 通用，走显卡' },
  cpu: { title: 'CPU（处理器推理）', note: '不用显卡，纯处理器计算，兼容性最好' },
  cuda: { title: 'CUDA（NVIDIA 显卡推理）', note: '仅 NVIDIA，需另装运行时' },
}

const ORDER = ['vulkan', 'cpu', 'cuda']

const degraded = computed(() => Boolean(snap.value?.degrade_reason))
/** 引擎没跑时 current_backend 可能为空，退回首选值避免显示「未知」 */
const runningLabel = computed(() => {
  const s = snap.value
  if (!s) return t('未知')
  return s.current_backend || t('{p1}（未启动）', { p1: s.selected || t('未知') })
})
const backendRows = computed(() =>
  ORDER.map((name) => {
    const b = snap.value?.backends?.[name]
    return {
      name,
      title: t(BACKEND_LABEL[name]?.title ?? name),
      installed: Boolean(b?.installed),
      note: t(BACKEND_LABEL[name]?.note ?? ''),
      devices: b?.devices ?? [],
      error: b?.error ?? '',
      // 严格区分：running = 引擎此刻真正在用的后端；preferred = 配置里的首选。
      // 旧版用 || 合并，导致 Vulkan 和 CPU 同时打「当前」，看不出到底跑的哪个。
      isRunning: Boolean(snap.value?.running) && snap.value?.current_backend === name,
      isPreferred: snap.value?.selected === name,
    }
  }),
)

async function refresh() {
  if (!snap.value) loading.value = true
  try {
    const v = await api.hardware()
    setSnap(v)
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('读取硬件信息失败'))
  } finally {
    loading.value = false
  }
}

onMounted(refresh)
</script>

<template>
  <div>
    <WsPageHeader :title="t('硬件性能')" :subtitle="t('后端选择与自动降级')">
      <WsButton size="sm" :loading="loading" @click="refresh()">{{ t('重新探测') }}</WsButton>
    </WsPageHeader>

    <!-- 当前后端状态条；降级时整条转为警告色 -->
    <div
      class="mb-4 flex flex-wrap items-center gap-2 rounded-md px-4 py-2 text-meta"
      :class="degraded ? 'bg-warning-bg text-warning' : 'bg-subtle text-ink-2'"
    >
      <span>{{ t('实际运行') }}</span>
      <WsPill :kind="degraded ? 'warning' : 'accent'" :text="runningLabel" />
      <span v-if="snap?.running" class="text-ink-3">{{ t('引擎运行中') }}</span>
      <span v-else class="text-ink-3">{{ t('引擎未启动（下次转写按首选后端拉起）') }}</span>
      <span v-if="snap?.selected && snap.selected !== snap.current_backend" class="text-ink-3">
        {{ t('首选 {p1}', { p1: snap.selected }) }}
      </span>
      <span v-if="degraded" class="w-full break-words">{{ snap?.degrade_reason }}</span>
    </div>

    <!-- 后端矩阵 -->
    <WsCard :title="t('可用后端')" :hint="t('Vulkan 一套二进制覆盖三家显卡厂商；CUDA 需额外安装运行时。')">
      <WsSkeleton v-if="!snap" :rows="3" :height="60" />
      <div v-else class="flex flex-col gap-2">
        <div v-for="row in backendRows" :key="row.name" class="rounded-md border border-line px-4 py-2">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex min-w-0 items-center gap-2">
              <span class="text-meta font-medium">{{ t(row.title) }}</span>
              <WsPill
                :kind="row.installed ? 'success' : 'muted'"
                :text="row.installed ? t('已安装') : t('未安装')"
              />
              <WsPill v-if="row.isRunning" kind="accent" :text="t('正在运行')" />
              <WsPill v-else-if="row.isPreferred" kind="muted" :text="t('首选')" />
            </div>
            <span class="text-meta text-ink-3">
              {{ row.devices.length ? t('{p1} 个设备', { p1: row.devices.length }) : t('无设备') }}
            </span>
          </div>
          <p class="mt-2 text-meta text-ink-2">{{ row.note }}</p>
          <ul v-if="row.devices.length" class="mt-2 flex flex-col gap-2">
            <li v-for="d in row.devices" :key="d.index" class="text-meta text-ink-3">
              {{ t('设备 {p1}：', { p1: d.index }) }}{{ d.name }}
            </li>
          </ul>
          <p v-if="row.error" class="mt-2 break-words text-meta text-danger">
            {{ t('探测失败：{p1}', { p1: row.error }) }}
          </p>
        </div>
      </div>
    </WsCard>
  </div>
</template>
