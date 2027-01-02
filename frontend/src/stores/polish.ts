/**
 * 精校状态（全局 store）。
 *
 * 精校是后台任务：切到别的页面再回来、甚至刷新整个窗口，进度接着走、结果照样回显。
 * 页面只读这里的状态，不再自己拿轮询定时器。
 */
import { t as translate } from '@/i18n'
import { defineStore } from 'pinia'
import { computed, ref } from 'vue'

import { api } from '@/api/client'
import type { PolishFile, PolishResult, PolishRow, PolishTask } from '@/api/types'

/** 轮询间隔：与笔记一致，1.5 秒一帧 */
const POLL_MS = 1500
/** 首页对照行条数：够看清效果，又不至于把长课程页面撑爆 */
const ROW_PAGE = 200

export type PolishViewState = {
  status: string
  percent: number
  step: string
  error: string
  level: string
  levelLabel: string
  dryRun: boolean
  charsBefore: number
  charsAfter: number
  fallback: number
  changed: number
  suspicious: number
  removed: number
  removedWords: Record<string, number>
  chunks: number
  elapsed: number
  /** 本次精校的词元消耗；估算值用 tokensEstimated 标出来 */
  tokens: number
  tokensEstimated: boolean
  model: string
  files: PolishFile[]
  dir: string
  rows: PolishRow[]
  rowsTotal: number
  segmentsTotal: number
  loaded: boolean
  position: number
  startedAt: number
  finishedAt: number
}

function blank(): PolishViewState {
  return {
    status: 'idle',
    percent: 0,
    step: '',
    error: '',
    level: '',
    levelLabel: '',
    dryRun: false,
    charsBefore: 0,
    charsAfter: 0,
    fallback: 0,
    changed: 0,
    suspicious: 0,
    removed: 0,
    removedWords: {},
    chunks: 0,
    elapsed: 0,
    tokens: 0,
    tokensEstimated: false,
    model: '',
    files: [],
    dir: '',
    rows: [],
    rowsTotal: 0,
    segmentsTotal: 0,
    loaded: false,
    position: 0,
    startedAt: 0,
    finishedAt: 0,
  }
}

function isLive(status: string) {
  return status === 'running' || status === 'queued'
}

export const usePolishStore = defineStore('polish', () => {
  const map = ref<Record<string, PolishViewState>>({})
  /** 起任务中：只管按钮态，进度另有 status */
  const busy = ref(false)
  const deleting = ref(false)
  /** 刚跑完那一刻记一笔，页面据此弹一次提示，不重复弹 */
  const finished = ref<{ jobId: string; at: number } | null>(null)

  let timer: number | undefined
  let inflight = false

  const stateOf = (jobId: string): PolishViewState => map.value[jobId] || blank()

  const liveIds = computed(() => Object.keys(map.value).filter((id) => isLive(map.value[id].status)))
  const hasLive = computed(() => liveIds.value.length > 0)

  function ensure(jobId: string): PolishViewState {
    if (!map.value[jobId]) map.value[jobId] = blank()
    return map.value[jobId]
  }

  function applyResult(jobId: string, r: PolishResult) {
    const s = ensure(jobId)
    const prev = s.status
    s.status = r.status || 'idle'
    s.percent = r.percent || 0
    s.step = r.step || ''
    s.error = r.error || ''
    s.level = r.level || ''
    s.levelLabel = r.level_label || ''
    s.dryRun = !!r.dry_run
    s.charsBefore = r.chars_before || 0
    s.charsAfter = r.chars_after || 0
    s.fallback = r.fallback || 0
    s.changed = r.changed || 0
    s.suspicious = r.suspicious || 0
    s.removed = r.removed || 0
    s.removedWords = r.removed_words || {}
    s.chunks = r.chunks || 0
    s.elapsed = r.elapsed || 0
    s.tokens = r.tokens || 0
    s.tokensEstimated = !!r.tokens_estimated
    s.model = r.model || ''
    s.files = r.files || []
    s.dir = r.dir || ''
    s.startedAt = r.started_at || 0
    s.finishedAt = r.finished_at || 0
    s.loaded = true
    // 跑动中不覆盖已展示的对照行，避免列表抖动；停下后整页换成新结果
    if (!isLive(s.status) || (r.rows && r.rows.length)) {
      s.rows = r.rows || []
      s.rowsTotal = r.rows_total || (r.rows ? r.rows.length : 0)
      s.segmentsTotal = r.segments_total || s.rowsTotal
    }
    if (isLive(prev) && (s.status === 'done' || s.status === 'error')) {
      finished.value = { jobId, at: Date.now() }
    }
  }

  function applyTask(jobId: string, t: PolishTask) {
    const s = ensure(jobId)
    const prev = s.status
    // 成品被删掉（exists=false 且已跑完）时收回状态，回到空态
    if (t.status === 'done' && t.exists === false && !t.dry_run) {
      map.value[jobId] = blank()
      return
    }
    s.status = t.status || 'idle'
    s.percent = t.percent || 0
    s.step =
      t.status === 'queued' && t.position > 1
        ? translate('排队中，前面还有 {p1} 个任务', { p1: t.position - 1 })
        : t.step || ''
    s.error = t.error || ''
    s.level = t.level || s.level
    s.dryRun = !!t.dry_run
    s.charsBefore = t.chars_before || s.charsBefore
    s.charsAfter = t.chars_after || s.charsAfter
    s.fallback = t.fallback || s.fallback
    s.elapsed = t.elapsed || s.elapsed
    if (typeof t.tokens === 'number' && t.tokens > 0) {
      s.tokens = t.tokens
      s.tokensEstimated = !!t.tokens_estimated
    }
    s.position = t.position || 0
    if (isLive(prev) && (s.status === 'done' || s.status === 'error')) {
      finished.value = { jobId, at: Date.now() }
    }
  }

  async function hydrate(jobId: string, force = false) {
    if (!jobId) return
    const s = map.value[jobId]
    if (!force && s && s.loaded && !isLive(s.status)) return
    try {
      const res = await api.polishResult(jobId, ROW_PAGE, true)
      applyResult(jobId, res)
    } catch {
      /* 读结果失败不打断页面：任务可能刚被删 */
    }
  }

  async function submit(
    jobId: string,
    payload: { level?: string; dry_run?: boolean; model?: string; base_url?: string; api_key?: string },
  ) {
    if (!jobId) return { queued: false, position: 0 }
    busy.value = true
    try {
      const res = await api.polishStart(jobId, payload)
      const s = ensure(jobId)
      s.status = res.queued ? 'queued' : 'running'
      s.percent = 0
      s.error = ''
      s.position = res.position || 0
      s.dryRun = !!res.dry_run
      s.step = res.queued
        ? translate('排队中，前面还有 {p1} 个任务', { p1: Math.max(0, (res.position || 1) - 1) })
        : res.dry_run
          ? translate('试跑前 3 片，等模型返回')
          : translate('已提交，等模型返回')
      s.loaded = true
      ensurePolling()
      return { queued: !!res.queued, position: res.position || 0, dryRun: !!res.dry_run }
    } finally {
      busy.value = false
    }
  }

  async function cancel(jobId: string) {
    try {
      await api.polishCancel(jobId)
      const s = ensure(jobId)
      if (isLive(s.status)) {
        s.status = 'idle'
        s.percent = 0
        s.step = ''
      }
    } catch {
      /* 取消失败就继续跑，页面会刷新到真实状态 */
    }
  }

  async function remove(jobId: string) {
    deleting.value = true
    try {
      const res = await api.polishDelete(jobId)
      map.value[jobId] = blank()
      return res
    } finally {
      deleting.value = false
    }
  }

  /** 继续往下翻对照行 */
  async function loadMore(jobId: string, limit = 400) {
    const s = ensure(jobId)
    if (!s.rowsTotal || s.rows.length >= s.rowsTotal) return
    const res = await api.polishRows(jobId, s.rows.length, limit, true)
    s.rows = [...s.rows, ...(res.rows || [])]
    s.rowsTotal = res.total || s.rowsTotal
  }

  async function tick() {
    const ids = liveIds.value
    if (!ids.length || inflight) return
    inflight = true
    try {
      const res = await api.polishTasks(ids)
      for (const t of res.tasks || []) {
        const wasLive = isLive(stateOf(t.job_id).status)
        applyTask(t.job_id, t)
        // 由跑到停：把完整结果（含对照行）补一次
        if (wasLive && !isLive(t.status)) void hydrate(t.job_id, true)
      }
    } catch {
      /* 网络抖动不停表，下一拍继续 */
    } finally {
      inflight = false
    }
    if (!liveIds.value.length) stopPolling()
  }

  function ensurePolling() {
    if (timer !== undefined || !liveIds.value.length) return
    timer = window.setInterval(() => void tick(), POLL_MS)
  }

  function stopPolling() {
    if (timer === undefined) return
    window.clearInterval(timer)
    timer = undefined
  }

  return {
    map,
    busy,
    deleting,
    finished,
    liveIds,
    hasLive,
    stateOf,
    hydrate,
    submit,
    cancel,
    remove,
    loadMore,
    tick,
    ensurePolling,
    stopPolling,
  }
})
