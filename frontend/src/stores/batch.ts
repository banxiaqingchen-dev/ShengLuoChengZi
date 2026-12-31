/**
 * 批量任务状态（全局 store）。
 *
 * 页面用动态组件切换，切走即卸载：轮询若挂在组件里，切回来就断了、进度停在
 * 离开那一刻。这里把当前批次的整份详情放 store，页面 mounted 时恢复轮询、
 * onBeforeUnmount 时停表。
 *
 * 开表条件只看批次状态：running / waiting 才会自己往前走，
 * interrupted 与终态接着问只是空转。一拍一请求，inflight 防重入。
 *
 * 进度、耗时、剩余时间全部读后端 runtime，前端不自己算 ETA。
 */
import { t } from '@/i18n'
import { defineStore } from 'pinia'
import { computed, ref } from 'vue'

import { ApiError, api } from '@/api/client'
import type {
  BatchCounts,
  BatchCreateResult,
  BatchCurrent,
  BatchDetail,
  BatchItem,
  BatchRuntime,
  BatchStatus,
  TranscribeOptions,
} from '@/api/types'

/** 轮询间隔，与后端进度更新节奏同量级，再密没有收益 */
const POLL_MS = 1500

/** 会自己往前走的状态，只有这些才值得开表 */
const LIVE_STATUS: BatchStatus[] = ['running', 'waiting']

/** 空计数：冻结共享，避免只读时被误写串味 */
const EMPTY_COUNTS: BatchCounts = Object.freeze({
  total: 0,
  queued: 0,
  running: 0,
  done: 0,
  failed: 0,
  skipped: 0,
  cancelled: 0,
}) as BatchCounts

export const useBatchStore = defineStore('batch', () => {
  /** 当前查看的批次 id，空串表示还没建 */
  const batchId = ref('')
  const detail = ref<BatchDetail | null>(null)
  /** 首次读取详情中（只影响骨架，不影响轮询） */
  const loading = ref(false)
  /** 操作请求中（开始/跳过/取消/重试/删除） */
  const busy = ref(false)
  /** 最近一次失败文案，页面可直读也可只用返回值 */
  const error = ref('')

  let timer: ReturnType<typeof setInterval> | null = null
  let inflight = false

  const status = computed<BatchStatus | ''>(() => detail.value?.status || '')
  const items = computed<BatchItem[]>(() => detail.value?.items || [])
  const options = computed<TranscribeOptions | null>(() => detail.value?.options || null)
  const runtime = computed<BatchRuntime | null>(() => detail.value?.runtime || null)
  const counts = computed<BatchCounts>(() => runtime.value?.counts || EMPTY_COUNTS)
  const current = computed<BatchCurrent | null>(() => runtime.value?.current || null)
  /** 批次是否在推进（含让位与收尾阶段） */
  const isLive = computed(() => LIVE_STATUS.includes(status.value as BatchStatus))
  /** 剩余项 = 排队 + 正在跑 */
  const remaining = computed(() => counts.value.queued + counts.value.running)
  /** 还有排队项才好显示「开始 / 继续」 */
  const hasQueued = computed(() => items.value.some((it) => it.status === 'queued'))
  /** 总进度：已完成项占比，running 项按各自 percent 折算 */
  const percent = computed(() => {
    const total = counts.value.total
    if (!total) return 0
    const cur = current.value
    const curPart = (cur ? Math.min(100, Math.max(0, cur.percent)) : 0) / 100
    return Math.min(100, ((counts.value.done + curPart) / total) * 100)
  })

  function stopPolling() {
    if (timer !== null) {
      clearInterval(timer)
      timer = null
    }
  }

  function ensurePolling() {
    if (timer !== null) return
    timer = setInterval(() => {
      void refresh()
    }, POLL_MS)
  }

  /** 按当前批次状态决定开表还是停表 */
  function syncPolling() {
    if (isLive.value) ensurePolling()
    else stopPolling()
  }

  /** 拉一次详情。同一时刻只允许一拍在飞。 */
  async function refresh(id = batchId.value): Promise<void> {
    if (!id) return
    if (inflight) return
    inflight = true
    if (!detail.value || detail.value.id !== id) loading.value = true
    try {
      const d = await api.batchDetail(id)
      if (batchId.value === id) {
        detail.value = d
        syncPolling()
      }
    } catch (e) {
      const msg = e instanceof ApiError ? e.message : t('读取批次失败')
      // 记录被删（404）：清空当前批次，别让页面停在幽灵状态上
      if (e instanceof ApiError && e.status === 404 && batchId.value === id) {
        batchId.value = ''
        detail.value = null
        stopPolling()
      }
      error.value = msg
    } finally {
      loading.value = false
      inflight = false
    }
  }

  /** 切到指定批次并立即读一次；id 为空表示回到未创建状态 */
  async function openBatch(id: string): Promise<void> {
    if (!id) {
      clear()
      return
    }
    if (id !== batchId.value) {
      batchId.value = id
      detail.value = null
      error.value = ''
      stopPolling()
    }
    await refresh(id)
  }

  function clear() {
    batchId.value = ''
    detail.value = null
    error.value = ''
    loading.value = false
    stopPolling()
  }

  /** 创建批次：成功切到新批次并读详情，失败抛出由页面提示 */
  async function create(
    paths: string[],
    opts: Partial<TranscribeOptions>,
    reuseCache: boolean,
  ): Promise<BatchCreateResult> {
    busy.value = true
    error.value = ''
    try {
      const r = await api.batchCreate({ paths, options: opts, reuse_cache: reuseCache })
      batchId.value = r.batch_id
      detail.value = null
      inflight = false
      await refresh(r.batch_id)
      return r
    } catch (e) {
      error.value = e instanceof ApiError ? e.message : t('创建批次失败')
      throw e
    } finally {
      busy.value = false
    }
  }

  /** 统一跑一个批次操作：成功顺手刷新一次，失败只回文案不抛 */
  async function act(fn: () => Promise<unknown>): Promise<string> {
    if (!batchId.value) return t('还没有批次')
    busy.value = true
    error.value = ''
    try {
      await fn()
      inflight = false
      await refresh()
      return ''
    } catch (e) {
      const msg = e instanceof ApiError ? e.message : t('操作失败')
      error.value = msg
      return msg
    } finally {
      busy.value = false
    }
  }

  const start = () => act(() => api.batchStart(batchId.value))
  const skip = () => act(() => api.batchSkip(batchId.value))
  const cancel = () => act(() => api.batchCancel(batchId.value))
  const retry = (itemIdx: number) => act(() => api.batchRetry(batchId.value, itemIdx))
  /** 从任务列表移除一项：之后不再转写它 */
  const removeItem = (itemIdx: number) =>
    act(() => api.batchRemoveItem(batchId.value, itemIdx))

  /** 页面挂载时接回最近一个批次：刷新不该把视图丢掉，后端有记录就展示 */
  async function restoreLatest(): Promise<void> {
    if (batchId.value) {
      await openBatch(batchId.value)
      return
    }
    try {
      const list = await api.batchList()
      if (list.length) await openBatch(list[0].id)
    } catch {
      // 列表拉不到就停在空态
    }
  }

  /** 删除批次记录（只删 batch.json，已产出的转写结果不动） */
  async function remove(): Promise<string> {
    const id = batchId.value
    if (!id) return t('还没有批次')
    busy.value = true
    error.value = ''
    try {
      await api.batchDelete(id)
      clear()
      return ''
    } catch (e) {
      const msg = e instanceof ApiError ? e.message : t('删除失败')
      error.value = msg
      return msg
    } finally {
      busy.value = false
    }
  }

  return {
    batchId,
    detail,
    loading,
    busy,
    error,
    status,
    items,
    options,
    runtime,
    counts,
    current,
    isLive,
    remaining,
    hasQueued,
    percent,
    refresh,
    openBatch,
    restoreLatest,
    clear,
    create,
    start,
    skip,
    cancel,
    retry,
    removeItem,
    remove,
    stopPolling,
    ensurePolling,
  }
})