/**
 * 转写任务状态（全局 store）。
 *
 * 为什么必须放在 store 而不是页面组件里：
 * 页面用动态组件切换，切走时组件会被卸载。若任务状态（jobId / 进度 / 结果）
 * 只存在组件内，切回来就全空了，看起来像「转写被终止」。
 *
 * 后端的进度推进已改为服务端常驻心跳（与前端是否订阅无关），
 * 因此这里只需保证「状态不丢 + 回来能重新订阅」。
 */
import { defineStore } from 'pinia'
import { ref } from 'vue'

import { ApiError, api, streamJob } from '@/api/client'
import type { Snapshot, UploadResult } from '@/api/types'

/** 任务绑定存档。刷新页面后据此重新挂回正在跑（或刚跑完）的任务。 */
const STORAGE_KEY = 'ws.job.state.v1'

/**
 * 是否为「模型不可用」导致的终态失败。
 *
 * 这种失败不会自己好起来：它记的是任务当时用的模型文件名，模型早被删或
 * 从没存在过（历史事故里配置被写成 `__nope__` 这种占位串）。绑定留在本地，
 * 每次打开页面都会复现同一屏红字，看起来像引擎一直连不上。
 *
 * 判断不走错误文案（后端错误已多语言化，按字面匹配会漏），改看 model_id
 * 是否还在模型列表里。
 */
async function isDeadModelFailure(next: Snapshot): Promise<boolean> {
  if (!next.terminal || next.status !== 'error') return false
  const modelId = String(next.model_id || '').trim()
  if (!modelId) return false
  try {
    const res = await api.models()
    const names = (res.models || []).map((m: { name?: string }) => String(m?.name || ''))
    return !names.includes(modelId)
  } catch {
    /* 模型列表拉不到就不下判断，宁可留着失败态让人看见真实原因 */
    return false
  }
}

export const useJobStore = defineStore('job', () => {
  /** 已上传的媒体（含探测到的音轨信息） */
  const upload = ref<UploadResult | null>(null)
  const jobId = ref<string | null>(null)
  const snap = ref<Snapshot | null>(null)
  const resultText = ref('')
  /** SSE 是否已连接 */
  const streaming = ref(false)

  let closer: (() => void) | null = null
  /** 正在同步的任务 id，挡住 hydrate 与页面挂载的并发重复拉取 */
  let syncing: string | null = null

  /** 把当前任务绑定写进存档；没有任务则清掉存档 */
  function persist() {
    try {
      if (!jobId.value) {
        localStorage.removeItem(STORAGE_KEY)
        return
      }
      localStorage.setItem(STORAGE_KEY, JSON.stringify({ jobId: jobId.value, upload: upload.value }))
    } catch {
      /* 隐私模式或配额不足时退化为仅内存态，不影响主流程 */
    }
  }

  /** 从存档恢复任务绑定。只恢复身份，进度仍以服务端快照为准 */
  function hydrate() {
    try {
      const raw = localStorage.getItem(STORAGE_KEY)
      if (!raw) return
      const data = JSON.parse(raw) as { jobId?: string; upload?: UploadResult | null }
      if (!data || typeof data.jobId !== 'string' || !data.jobId) return
      jobId.value = data.jobId
      upload.value = data.upload ?? null
    } catch {
      /* 存档损坏就丢弃，等下一次 attach 覆盖 */
      return
    }
    /* 恢复出来的是「身份」，还得问一次服务端：若这条任务早就是模型不可用的
       终态失败，就地丢掉绑定，别让旧失败反复占据界面。 */
    void sync()
  }

  function stopStream() {
    if (closer) {
      closer()
      closer = null
    }
    streaming.value = false
  }

  async function loadResult(id: string) {
    try {
      resultText.value = (await api.jobText(id)).text || ''
    } catch {
      resultText.value = ''
    }
  }

  function onFrame(next: Snapshot) {
    snap.value = next
    if (next.terminal && next.job_id) void loadResult(next.job_id)
  }

  /** 订阅进度流。已连接则复用，避免重复建连。 */
  function connect(id: string) {
    if (closer && streaming.value) return
    stopStream()
    streaming.value = true
    closer = streamJob(id, onFrame, (reason) => {
      streaming.value = false
      closer = null
      if (reason === 'terminal' && jobId.value) void loadResult(jobId.value)
    })
  }

  /** 换了一个新上传的文件：清掉上一个任务的全部痕迹 */
  function reset(uploadResult: UploadResult | null) {
    stopStream()
    upload.value = uploadResult
    jobId.value = null
    snap.value = null
    resultText.value = ''
    persist()
  }

  /** 记住新启动（或命中缓存）的任务并订阅进度 */
  function attach(id: string, initial: Snapshot | null, cached = false) {
    jobId.value = id
    snap.value = initial
    resultText.value = ''
    if (cached) {
      void loadResult(id)
    }
    persist()
    connect(id)
  }

  /**
   * 页面挂载时调用：把界面同步到任务的真实状态。
   * 切页回来时任务可能已跑完或仍在跑，这里以服务端快照为准。
   */
  async function sync() {
    const id = jobId.value
    /* hydrate 与页面挂载都会走到这里，同一任务串行一次就够 */
    if (!id || syncing === id) return
    syncing = id
    try {
      const next = await api.snapshot(id)
      if (jobId.value !== id) return
      snap.value = next
      if (await isDeadModelFailure(next)) {
        reset(null)
        return
      }
      if (next.terminal) {
        stopStream()
        await loadResult(id)
      } else if (!streaming.value) {
        connect(id)
      }
    } catch (e) {
      /* 存档里的任务在后端已不存在（服务重启或清理作业）：丢掉失效绑定，回到未开始 */
      if (e instanceof ApiError && e.status === 404) {
        reset(null)
        return
      }
      /* 后端不可达时保持现有界面，不误清状态 */
    } finally {
      if (syncing === id) syncing = null
    }
  }

  hydrate()

  return {
    upload, jobId, snap, resultText, streaming,
    stopStream, loadResult, connect, reset, attach, sync,
  }
})
