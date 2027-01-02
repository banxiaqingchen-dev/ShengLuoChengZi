/**
 * 笔记状态（全局 store）。
 *
 * 为什么必须提到 store：页面用动态组件切换，切走时组件卸载。若进度与正文只
 * 存在页面里，切到转写页再回来就全清空，看起来像「生成被中断」。这里把状态
 * 放在模块作用域的 Map 里，并由 App.vue 在启动时拉一次 ensurePolling，
 * 于是切页期间进度照常推进，回来后立刻看到当前进度或成品。
 *
 * 轮询只问「还在跑」的那些任务，走 /api/note/tasks 批量接口；等全部结束就
 * 自动停表，不在后台空转。正文只在进入页面（hydrate）或刚完成时拉一次，
 * 不随每拍轮询搬。
 */
import { t as translate } from '@/i18n'
import { defineStore } from 'pinia'
import { computed, reactive, ref } from 'vue'

import { api } from '@/api/client'
import type { NoteResult, NoteTask } from '@/api/types'

/** 轮询间隔：与后端进度更新节奏同量级，再密没有收益 */
const POLL_MS = 1500

export interface NoteViewState {
  /** idle / running / queued / done / error */
  status: string
  percent: number
  step: string
  error: string
  markdown: string
  html: string
  path: string
  docx: string
  chars: number
  /** 本次生成耗时（秒）与词元消耗；tokensEstimated 为真时界面显示「约」 */
  elapsed: number
  tokens: number
  tokensEstimated: boolean
  /** 取材文本两侧字数：转写原文与精校文本 */
  origChars: number
  polishedChars: number
  /** 笔记落盘的任务目录 data/<媒体名>/<job_id>/ */
  dir: string
  /** 相对数据根的两级串「媒体目录\任务子目录」，卡片「存于」文案用 */
  dirRel: string
  /** 外层媒体目录名，dirRel 缺失时兜底 */
  dirName: string
  /** 该媒体目录里累计的笔记份数 */
  count: number
  /** 正文是否已经拉到，done 之后不重复拉 */
  loaded: boolean
  /** 排队位置，0 表示没在排队 */
  position: number
}

function blank(): NoteViewState {
  return {
    status: 'idle',
    percent: 0,
    step: '',
    error: '',
    markdown: '',
    html: '',
    path: '',
    docx: '',
    chars: 0,
    elapsed: 0,
    tokens: 0,
    tokensEstimated: false,
    origChars: 0,
    polishedChars: 0,
    dir: '',
    dirRel: '',
    dirName: '',
    count: 0,
    loaded: false,
    position: 0,
  }
}

/** 这些状态需要继续轮询 */
function isLive(status: string): boolean {
  return status === 'running' || status === 'queued'
}

export const useNoteStore = defineStore('note', () => {
  const map = reactive<Record<string, NoteViewState>>({})
  /** 提交生成请求中（防连点） */
  const busy = ref(false)
  /** 删除请求中 */
  const deleting = ref(false)
  /** 最近一次由轮询发现的完成事件，页面据此弹提示 */
  const finished = ref<{ jobId: string; at: number } | null>(null)

  let timer: ReturnType<typeof setInterval> | null = null
  let inflight = false

  /** 空态共享对象：只读用，冻结防止误写串味 */
  const EMPTY: NoteViewState = Object.freeze(blank()) as NoteViewState

  /**
   * 状态版本号：任何一次状态写入都 +1。
   * 页面里的 computed 显式依赖它，不再只靠 reactive 深层属性通知。
   * 之前靠属性通知，切任务后卡片停在上一个任务的内容（store 里正文已是新的，
   * 组件读到的还是旧值），加一道版本号把这条链焊死。
   */
  const rev = ref(0)
  function bump() {
    rev.value += 1
  }

  /**
   * 只读状态，不创建条目。
   * computed 里必须用这个：在 computed 内写 reactive 会污染它自身的依赖收集。
   */
  function peek(jobId: string): NoteViewState {
    if (!jobId) return EMPTY
    return map[jobId] || EMPTY
  }

  /** 取（必要时创建）某个任务的状态对象。必须是对象引用，改写才响应 */
  function ensure(jobId: string): NoteViewState {
    if (!jobId) return blank()
    let state = map[jobId]
    if (!state) {
      state = blank()
      map[jobId] = state
      bump()
    }
    return state
  }

  /** 兼容旧调用：会创建条目，只能用在 action 里，不要放进 computed */
  const stateOf = ensure

  const liveIds = computed(() =>
    Object.keys(map).filter((id) => isLive(map[id].status)),
  )
  const hasLive = computed(() => liveIds.value.length > 0)

  function applyResult(state: NoteViewState, r: NoteResult) {
    const status = r.status || 'idle'
    state.status = status
    state.percent = Number(r.percent) || 0
    state.step = r.step || ''
    state.error = r.error || ''
    state.path = r.path || ''
    state.docx = r.docx || ''
    state.chars = Number(r.chars) || 0
    state.elapsed = Number(r.elapsed) || 0
    state.tokens = Number(r.tokens) || 0
    state.tokensEstimated = !!r.tokens_estimated
    state.origChars = Number(r.orig_chars) || 0
    state.polishedChars = Number(r.polished_chars) || 0
    state.dir = r.dir || state.dir
    state.dirRel = r.dir_rel || state.dirRel
  state.dirName = r.dir_name || state.dirName
    state.count = Number(r.count) || 0
    state.position = 0
    // 生成中拉结果只会拿到空正文，别把上一版正文擦掉
    if (!isLive(status) || r.markdown) {
      state.markdown = r.markdown || ''
      state.html = r.html || ''
      // loaded 以「拿到正文」为准，不以文件存在为准。之前按 exists 记，遇到
      // 有文件但没正文的响应就被标成已加载，之后进页面全被早退挡掉，永远空白。
      state.loaded = !!r.markdown
    }
    bump()
  }

  function applyTask(state: NoteViewState, t: NoteTask) {
    const prev = state.status
    // 状态说完成但磁盘上没成品（被外部删掉或改名）：回到未生成，别留空框
    if (t.status === 'done' && t.exists === false) {
      Object.assign(state, blank())
      bump()
      return
    }
    state.status = t.status || 'idle'
    state.percent = Number(t.percent) || 0
    state.step = t.step || ''
    // 后端的 queued 只给一句「排队中」，轮询覆盖后位置就丢了，这里补回
    if (t.status === 'queued' && Number(t.position) > 1) {
      state.step = translate('排队中，前面还有 {p1} 个任务', { p1: Number(t.position) - 1 })
    }
    state.error = t.error || ''
    state.path = t.path || state.path
    state.docx = t.docx || state.docx
    state.position = Number(t.position) || 0
    if (typeof t.chars === 'number' && t.chars > 0) state.chars = t.chars
    if (typeof t.tokens === 'number' && t.tokens > 0) {
      state.tokens = t.tokens
      state.tokensEstimated = !!t.tokens_estimated
    }
    if (typeof t.elapsed === 'number' && t.elapsed > 0) state.elapsed = t.elapsed
    if (typeof t.orig_chars === 'number' && t.orig_chars > 0) state.origChars = t.orig_chars
    if (typeof t.polished_chars === 'number' && t.polished_chars > 0) {
      state.polishedChars = t.polished_chars
    }
    // 从跑的变成终态：交给页面弹提示；正文由 hydrate 补
    if (isLive(prev) && (t.status === 'done' || t.status === 'error')) {
      finished.value = { jobId: t.job_id, at: Date.now() }
    }
    bump()
  }

  /**
   * 拉一次该任务的完整结果（含正文）。
   * 进入页面、切换任务、生成刚结束时调用，是「回显」的唯一入口。
   */
  async function hydrate(jobId: string, force = false): Promise<void> {
    if (!jobId) return
    const state = stateOf(jobId)
    if (!force && state.loaded && !isLive(state.status)) return
    try {
      const r = await api.noteResult(jobId)
      applyResult(state, r)
    } catch {
      // 拉不到就保持现状，不要把已有正文擦掉
    }
  }

  /** 提交生成。返回是否排队，供页面决定提示文案 */
  async function submit(
    jobId: string,
    payload: {
      base_url?: string
      model?: string
      api_key?: string
      stream?: boolean
      source?: 'original' | 'polished'
    } = {},
  ): Promise<{ queued: boolean; position: number }> {
    busy.value = true
    const state = stateOf(jobId)
    try {
      const r = await api.noteGenerate(jobId, payload)
      const queued = !!r.queued
      state.status = queued ? 'queued' : 'running'
      state.percent = 0
      state.error = ''
      // 旧正文先留着避免空屏，但标记未加载：新结果回来时才会再拉一次，
      // 否则「重新生成」完成后页面还是上一版内容。
      state.loaded = false
      state.position = Number(r.position) || 0
      state.step = queued
        ? translate('排队中，前面还有 {p1} 个任务', { p1: Math.max(state.position - 1, 0) })
        : translate('已提交，等待模型返回')
      // 重新生成：旧正文先留着，等新结果回来再替换，避免中途空屏
      ensurePolling()
      bump()
      return { queued, position: state.position }
    } finally {
      busy.value = false
    }
  }

  /** 删除最近一版笔记；后端有历史版本时会把上一版提回原位，这里再拉回来 */
  async function remove(
    jobId: string,
  ): Promise<{ count: number; removed: string[]; hasMore: boolean; left: number }> {
    deleting.value = true
    try {
      const r = await api.noteDelete(jobId)
      const dir = map[jobId]?.dir || ''
      map[jobId] = blank()
      if (dir) map[jobId].dir = dir
      bump()
      const hasMore = !!r.has_more
      if (hasMore) await hydrate(jobId, true)
      return { count: r.count, removed: r.removed, hasMore, left: Number(r.left) || 0 }
    } finally {
      deleting.value = false
    }
  }

  async function tick() {
    const ids = liveIds.value
    if (!ids.length) {
      stopPolling()
      return
    }
    if (inflight) return
    inflight = true
    try {
      const res = await api.noteTasks(ids)
      for (const task of res.tasks) {
        const state = map[task.job_id]
        if (!state) continue
        const wasDone = state.loaded && task.status === 'done'
        applyTask(state, task)
        // 刚完成的任务把正文补进来；已拉过的不再重复拉
        if (task.status === 'done' && !wasDone) await hydrate(task.job_id, true)
      }
    } catch {
      // 轮询失败不打扰用户，下一拍继续；后端重启期间会连续失败几拍属正常
    } finally {
      inflight = false
      if (!liveIds.value.length) stopPolling()
    }
  }

  /** 启动全局轮询（幂等）：只在有任务在跑时才真的定时 */
  function ensurePolling() {
    if (!liveIds.value.length) return
    if (timer !== null) return
    timer = setInterval(() => {
      void tick()
    }, POLL_MS)
  }

  function stopPolling() {
    if (timer !== null) {
      clearInterval(timer)
      timer = null
    }
  }

  return {
    map,
    rev,
    busy,
    deleting,
    finished,
    hasLive,
    liveIds,
    peek,
    ensure,
    stateOf,
    hydrate,
    submit,
    remove,
    ensurePolling,
    stopPolling,
  }
})