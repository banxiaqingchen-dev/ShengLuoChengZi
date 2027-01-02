/**
 * API 客户端。
 *
 * 开发态走 Vite 代理（/api → 127.0.0.1:7860），生产态由 FastAPI 同源托管，
 * 因此所有请求都用相对路径，没有任何端口硬编码。
 */

import type {
  ActionResult,
  BatchActionSummary,
  BatchCreateResult,
  BatchDeleteResult,
  BatchDetail,
  BatchListEntry,
  BatchScanResult,
  DownloadTask,
  EngineInfo,
  EnginesResponse,
  EngineStatus,
  EnvReport,
  GlossaryApplyResult,
  GlossaryDict,
  GlossaryDomainOption,
  GlossaryEntryIn,
  GlossaryEntryResult,
  GlossaryPlan,
  HardwareSnapshot,
  InterviewConfig,
  InterviewDeleteResult,
  InterviewHits,
  InterviewKeywords,
  InterviewLibrary,
  InterviewLibraryMerge,
  InterviewLibraryRebuild,
  InterviewResult,
  InterviewStart,
  JobCreateResult,
  JobListItem,
  LatinFixApplyResult,
  LatinFixPlan,
  MediaInfo,
  NoteConfig,
  NoteDeleteResult,
  NoteMaterial,
  NoteResult,
  NoteSource,
  NoteStart,
  NoteTasks,
  PolishDeleteResult,
  PolishReport,
  PolishResult,
  PolishRows,
  PolishStart,
  PolishTasks,
  PreviewResult,
  PromptParamsView,
  Rule,
  Ruleset,
  Snapshot,
  TermFixApplyResult,
  TermFixPlan,
  TranscribeOptions,
  UpdateCheck,
  UpdateDownload,
  UpdateInstall,
} from './types'

import { currentLang, t } from '@/i18n'

/**
 * 请求头：后端按 Accept-Language 决定返回文案的语言。
 * 有 body 时补 Content-Type，调用方传了 headers 时以调用方为准。
 */
function baseHeaders(hasBody: boolean, extra?: HeadersInit): Record<string, string> {
  const headers: Record<string, string> = { 'Accept-Language': currentLang() }
  if (hasBody) headers['Content-Type'] = 'application/json'
  return { ...headers, ...((extra as Record<string, string>) ?? {}) }
}

/** 后端错误。message 已经过清洗，可直接展示给用户。 */
export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message)
    this.name = 'ApiError'
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let res: Response
  try {
    res = await fetch(path, {
      ...init,
      headers: baseHeaders(Boolean(init?.body), init?.headers),
    })
  } catch (e) {
    throw new ApiError(t('无法连接后端服务（{p1}）', { p1: (e as Error).message }), 0)
  }

  if (!res.ok) {
    let detail = t('请求失败（HTTP {p1}）', { p1: res.status })
    try {
      const body = await res.json()
      if (typeof body?.detail === 'string') detail = body.detail
      else if (Array.isArray(body?.detail)) detail = body.detail.map((d: any) => d.msg).join('；')
    } catch {
      /* 响应非 JSON，保留默认文案 */
    }
    throw new ApiError(detail, res.status)
  }

  if (res.status === 204) return undefined as T
  const text = await res.text()
  return (text ? JSON.parse(text) : undefined) as T
}

const get = <T>(path: string) => request<T>(path)
const post = <T>(path: string, body?: unknown) =>
  request<T>(path, { method: 'POST', body: body === undefined ? undefined : JSON.stringify(body) })
const del = <T>(path: string) => request<T>(path, { method: 'DELETE' })
const put = <T>(path: string, body?: unknown) =>
  request<T>(path, { method: 'PUT', body: body === undefined ? undefined : JSON.stringify(body) })
const patchJson = <T>(path: string, body?: unknown) =>
  request<T>(path, { method: 'PATCH', body: body === undefined ? undefined : JSON.stringify(body) })

/** 取二进制响应（DOCX 等），失败时抛出与 request 同样的 ApiError。 */
async function requestBlob(path: string): Promise<Blob> {
  let res: Response
  try {
    res = await fetch(path, { headers: baseHeaders(false) })
  } catch (e) {
    throw new ApiError(t('无法连接后端服务（{p1}）', { p1: (e as Error).message }), 0)
  }
  if (!res.ok) {
    let detail = t('下载失败（HTTP {p1}）', { p1: res.status })
    try {
      const text = await res.text()
      const body = JSON.parse(text)
      if (typeof body?.detail === 'string') detail = body.detail
    } catch {
      /* 响应非 JSON，保留默认文案 */
    }
    throw new ApiError(detail, res.status)
  }
  return res.blob()
}

// ── 转写 ────────────────────────────────────────────────
export const api = {
  health: () => get<{ ok: boolean; version: string; static: boolean }>('/api/health'),

  /** 检查本地路径能否直接作为转写源（不复制文件） */
  inspectMedia: (path: string) =>
    post<{ ok: boolean; path: string; filename: string; media: MediaInfo }>(
      '/api/media/inspect',
      { path },
    ),

  createJob(payload: {
    source_path: string
    options: TranscribeOptions
    kind?: 'audio' | 'video'
    reuse_cache?: boolean
  }) {
    return post<JobCreateResult>('/api/jobs', { kind: 'audio', reuse_cache: true, ...payload })
  },

  snapshot: (jobId: string) => get<Snapshot>(`/api/jobs/${jobId}/snapshot`),
  cancelJob: (jobId: string) => post<ActionResult>(`/api/jobs/${jobId}/cancel`),
  jobText: (jobId: string) => get<{ text: string }>(`/api/jobs/${jobId}/text`),

  // ── 批量任务 ──
  /** 把一个目录展开成媒体清单（只读当前一层，子目录与不支持的格式进 skipped） */
  batchScan: (dirPath: string) =>
    post<BatchScanResult>('/api/batch/scan', { dir_path: dirPath }),
  /** 创建批次。paths 只收文件路径，目录请先走 batchScan */
  batchCreate: (payload: {
    paths: string[]
    options?: Partial<TranscribeOptions>
    reuse_cache?: boolean
  }) =>
    post<BatchCreateResult>('/api/batch', {
      paths: payload.paths,
      options: payload.options ?? {},
      reuse_cache: payload.reuse_cache ?? true,
    }),
  batchList: () => get<BatchListEntry[]>('/api/batch'),
  batchDetail: (batchId: string) => get<BatchDetail>(`/api/batch/${batchId}`),
  /** 开始 / 继续。被打断的当前项一律从零重跑 */
  batchStart: (batchId: string) =>
    post<BatchActionSummary>(`/api/batch/${batchId}/start`),
  batchSkip: (batchId: string) => post<BatchActionSummary>(`/api/batch/${batchId}/skip`),
  batchCancel: (batchId: string) => post<BatchActionSummary>(`/api/batch/${batchId}/cancel`),
  /** 单条重试：重跑后取新队列号排到队尾，cancelled 项不可重试（后端 409） */
  batchRetry: (batchId: string, itemIdx: number) =>
    post<BatchActionSummary>(`/api/batch/${batchId}/retry`, { item_idx: itemIdx }),
  /** 从任务列表移除一项：之后不再转写它 */
  batchRemoveItem: (batchId: string, itemIdx: number) =>
    del<BatchActionSummary>(`/api/batch/${batchId}/items/${itemIdx}`),
  /** 删除批次记录：只删 batch.json，不碰已产出的任务结果 */
  batchDelete: (batchId: string) => del<BatchDeleteResult>(`/api/batch/${batchId}`),

  // ── 替换 ──
  replaceJobs: () => get<JobListItem[]>('/api/replace/jobs'),
  replaceText: (jobId: string) => get<{ text: string }>(`/api/replace/${jobId}/text`),
  replacePreview: (jobId: string, rules: Rule[]) =>
    post<PreviewResult>(`/api/replace/${jobId}/preview`, { rules }),
  replaceApply: (jobId: string, rules: Rule[]) =>
    post<ActionResult>(`/api/replace/${jobId}/apply`, { rules }),
  replaceApplyFirst: (jobId: string, rules: Rule[]) =>
    post<ActionResult>(`/api/replace/${jobId}/apply-first`, { rules }),
  replaceUndo: (jobId: string) => post<ActionResult>(`/api/replace/${jobId}/undo`),
  rulesets: () => get<string[]>('/api/replace/rulesets'),
  saveRuleset: (name: string, rules: Rule[]) =>
    post<Ruleset>('/api/replace/rulesets', { name, rules }),
  loadRuleset: (name: string) => get<Ruleset>(`/api/replace/rulesets/${encodeURIComponent(name)}`),
  /** 术语变体扫描：默认读转写时的落盘报告，refresh=true 按当前文本重算 */
  termfixPlan: (jobId: string, refresh = false) =>
    get<TermFixPlan>(`/api/replace/${jobId}/termfix${refresh ? '?refresh=true' : ''}`),
  /** 应用术语归一（按类别或指定术语键），dry_run=true 只回预测 */
  termfixApply: (jobId: string, payload: { kinds?: string[]; keys?: string[]; overrides?: Record<string, string>; dry_run?: boolean }) =>
    post<TermFixApplyResult>(`/api/replace/${jobId}/termfix/apply`, payload),
  /** 词典固化扫描：内置术语表命中的形态误识与中文音译 */
  glossaryPlan: (jobId: string) => get<GlossaryPlan>(`/api/replace/${jobId}/glossary`),
  /** 按词典固化术语（force_guard=true 连无上下文证据的短词一起改），dry_run=true 只回预测 */
  glossaryApply: (jobId: string, payload: { keys?: string[]; force_guard?: boolean; dry_run?: boolean }) =>
    post<GlossaryApplyResult>(`/api/replace/${jobId}/glossary/apply`, payload),
  /** 词表快照：按术语聚合，q 为关键词过滤 */
  glossaryList: (q = '') => get<GlossaryDict>(`/api/glossary${q ? `?q=${encodeURIComponent(q)}` : ''}`),
  /** 往自定义词表加词（写入 config/glossary/user.json，热加载生效） */
  glossaryAdd: (entry: GlossaryEntryIn) => post<GlossaryEntryResult>('/api/glossary/entries', entry),
  /** 删除自定义词条（内置词条不可删） */
  glossaryRemove: (canonical: string, domain = '') =>
    del<GlossaryEntryResult>(
      `/api/glossary/entries?canonical=${encodeURIComponent(canonical)}` +
        (domain ? `&domain=${encodeURIComponent(domain)}` : ''),
    ),
  /**
   * 撤回一条已固化的术语：降回 guard 并记一次负分，满两次整条映射禁用。
   * 自动写回的前提就是这个入口，先能撤回来再谈自动。
   */
  glossaryRevoke: (canonical: string, domain = '') =>
    post<GlossaryEntryResult>(
      `/api/glossary/revoke?canonical=${encodeURIComponent(canonical)}` +
        (domain ? `&domain=${encodeURIComponent(domain)}` : ''),
    ),
  /** 丢弃缓存强制重载词表 */
  glossaryReload: () => post<{ ok: boolean; total: number }>('/api/glossary/reload'),
  /** 可选行业表（第一项 id 为空串＝自动判定） */
  glossaryDomains: () => get<GlossaryDomainOption[]>('/api/glossary/domains'),

  // ── 英文原形校准（精校顺带产出的清单）──
  /** 取候选：精校时顺带产出的清单，次数按当前精校稿重算 */
  latinfixPlan: (jobId: string) => get<LatinFixPlan>(`/api/replace/${jobId}/latinfix`),
  /** 重扫候选：精校未完成时后端返回 409 */
  latinfixScan: (jobId: string) => post<LatinFixPlan>(`/api/replace/${jobId}/latinfix/scan`),
  /** 应用勾选：also_original 默认关，写了原文就不能撤销这一步 */
  latinfixApply: (
    jobId: string,
    payload: { picks: { find: string; replace: string }[]; also_glossary?: boolean; also_original?: boolean },
  ) => post<LatinFixApplyResult>(`/api/replace/${jobId}/latinfix/apply`, payload),
  /** 撤销校准：只恢复精校版，原转写不动 */
  latinfixUndo: (jobId: string) => post<LatinFixApplyResult>(`/api/replace/${jobId}/latinfix/undo`),

  // ── 环境 / 硬件 ──
  envCheck: (deep = false) => get<EnvReport>(`/api/env?deep=${deep ? 1 : 0}`),
  envFix: (action: string, port?: number) =>
    post<{ ok: boolean; message: string }>('/api/env/fix', { action, port }),
  hardware: () => get<HardwareSnapshot>('/api/hardware'),
  hardwareApply: (backend: string) => post<HardwareSnapshot>('/api/hardware/apply', { backend }),
  hardwareRetry: () => post<HardwareSnapshot>('/api/hardware/retry'),

  // ── 引擎 ──
  engine: () => get<EngineStatus>('/api/engine'),
  engineStart: (model?: string) =>
    post<{ ok: boolean; message: string }>('/api/engine/start', { model }),
  engineStop: () => post<{ ok: boolean; message: string }>('/api/engine/stop'),
  engineRestart: (model?: string) =>
    post<{ ok: boolean; message: string }>('/api/engine/restart', { model }),
  /** 卸载千问模型（释放内存与显存），对应精准转写的「停止服务」 */
  engineUnload: () => post<{ ok: boolean; unloaded: string[] }>('/api/engine/unload'),
  /** 预加载 CrispASR 模型：选完模型就把权重装进内存，不等到第一次转写 */
  enginePreload: (model: string) =>
    post<{ ok: boolean; loaded_models: string[] }>('/api/engine/preload', { model }),

  // ── 模型 ──
  engines: () => get<EnginesResponse>('/api/engines'),
  models: () => get<{ models_dir: string; extra_model_dirs: string[]; count: number; models: any[] }>('/api/models'),
  modelsStatus: () => get<Record<string, any>>('/api/models/status'),
  modelsScan: () => post<{ models: any[] }>('/api/models/scan'),
  modelsDelete: (filename: string) =>
    request<{ ok: boolean; message: string }>(`/api/models/${encodeURIComponent(filename)}`, {
      method: 'DELETE',
    }),
  modelsMigrate: (source_dir: string, dest_dir: string, mode: string) =>
    post<Record<string, any>>('/api/models/migrate', { source_dir, dest_dir, mode }),
  modelsCheckUpdates: () => post<Record<string, any>>('/api/models/check-updates'),
  modelsDownload: (key: string) => post<DownloadTask>('/api/models/download', { key }),
  modelsCancelDownload: (key: string) =>
    post<{ ok: boolean }>('/api/models/download/cancel', { key }),
  modelsDownloads: () => get<{ downloads: DownloadTask[] }>('/api/models/downloads'),
  modelsSetDefault: (model: string) => post<{ ok: boolean }>('/api/models/default', { model }),

  // ── 目录 ──
  resolvedPaths: () => get<{ data_dir: string }>('/api/paths'),
  revealDataDir: () => post<{ ok: boolean; path: string }>('/api/storage/reveal-data'),

  // ── 设置 ──
  settings: () => get<Record<string, any>>('/api/settings'),
  patchSettings: (patch: Record<string, unknown>) =>
    patchJson<{ ok: boolean; applied: string[]; settings: Record<string, any>; notice?: string }>(
      '/api/settings', { patch },
    ),

  /** 在资源管理器中打开该任务产物所在文件夹 */
  revealArtifacts: (jobId: string) =>
    post<{ ok: boolean; path: string }>(`/api/jobs/${jobId}/reveal`),

  // ── Key 笔记（F11）──
  noteConfig: () => get<NoteConfig>('/api/note/config'),
  saveNoteConfig: (payload: { base_url?: string; model?: string; api_key?: string; clear_key?: boolean }) =>
    put<NoteConfig>('/api/note/config', payload),
  noteMaterial: (jobId: string, source: NoteSource = 'original') =>
    get<NoteMaterial>(`/api/note/${jobId}/material?source=${source}`),
  noteGenerate: (
    jobId: string,
    payload: { base_url?: string; model?: string; api_key?: string; stream?: boolean; source?: NoteSource } = {},
  ) => post<NoteStart>(`/api/note/${jobId}/generate`, payload),
  noteResult: (jobId: string) => get<NoteResult>(`/api/note/${jobId}/result`),
  /** 取 Word 版笔记的二进制（后端按需生成，幂等） */
  noteDocx: (jobId: string) => requestBlob(`/api/note/${jobId}/docx`),
  /** 在资源管理器中定位已落盘的笔记文件（kind=docx|md） */
  noteReveal: (jobId: string, kind: 'docx' | 'md') =>
    post<{ ok: boolean; path: string; dir: string }>(
      `/api/note/${jobId}/reveal?kind=${kind}`,
    ),
  /** 批量状态：一次问多个任务，只回进度不回正文 */
  noteTasks: (ids: string[]) =>
    get<NoteTasks>(`/api/note/tasks?ids=${ids.map(encodeURIComponent).join(',')}`),
  /** 删除该任务的笔记成品（.md / .docx / 状态记录）；生成中返回 409 */
  noteDelete: (jobId: string) => del<NoteDeleteResult>(`/api/note/${jobId}`),
  /** 三条链路的生成参数（提示词正文不外露，只开放开关） */
  promptParams: () => get<PromptParamsView>('/api/note/prompts'),
  savePromptParams: (section: 'note' | 'polish' | 'interview', values: Record<string, unknown>) =>
    put<PromptParamsView>('/api/note/prompts', { section, values }),

  // ── 精校引擎（F12）──
  /**
   * 起一次精校。dry_run=true 只跑前 3 片看效果、不落盘；
   * overrides 里的模型三项省略时复用 Key 笔记的配置。
   */
  polishStart: (
    jobId: string,
    payload: {
      level?: string
      dry_run?: boolean
      base_url?: string
      model?: string
      api_key?: string
      timeout?: number
      max_retries?: number
    } = {},
  ) => post<PolishStart>(`/api/polish/${jobId}/start`, payload),
  polishCancel: (jobId: string) => post<{ ok: boolean; canceled: boolean }>(`/api/polish/${jobId}/cancel`),
  /** 进度与结果合一，rows 只带首页（默认 200 行） */
  polishResult: (jobId: string, limit = 200, changedOnly = false) =>
    get<PolishResult>(`/api/polish/${jobId}/result?limit=${limit}&changed_only=${changedOnly}`),
  /** 对照行分页：长课程几千段，一次全拉会把页面顶死 */
  polishRows: (jobId: string, offset = 0, limit = 400, changedOnly = false) =>
    get<PolishRows>(`/api/polish/${jobId}/rows?offset=${offset}&limit=${limit}&changed_only=${changedOnly}`),
  polishReport: (jobId: string) => get<PolishReport>(`/api/polish/${jobId}/report`),
  /** 在资源管理器中定位产物（kind=md|txt|json|srt|vtt|report|dir） */
  polishReveal: (jobId: string, kind: string) =>
    post<{ ok: boolean; path: string; dir: string }>(`/api/polish/${jobId}/reveal?kind=${kind}`),
  polishTasks: (ids: string[]) =>
    get<PolishTasks>(`/api/polish/tasks?ids=${ids.map(encodeURIComponent).join(',')}`),
  /** 删掉该任务的精校产物与状态记录；原转写产物不动 */
  polishDelete: (jobId: string) => del<PolishDeleteResult>(`/api/polish/${jobId}`),

  // ── 面试素材（F13）──
  /** 本地正则扫命中：不调模型、不花 token，用于确认窗口是否合理 */
  interviewHits: (
    jobId: string,
    payload: {
      source?: string
      before?: number
      after?: number
      extra_keywords?: string[]
      force_full?: boolean
      enable_related?: boolean
    } = {},
  ) => post<InterviewHits>(`/api/interview/${jobId}/hits`, payload),
  /** 真发模型请求抽样提炼；零命中时后端 400 拦下不落盘 */
  interviewExtract: (
    jobId: string,
    payload: {
      source?: string
      before?: number
      after?: number
      extra_keywords?: string[]
      force_full?: boolean
      enable_related?: boolean
      base_url?: string
      model?: string
      api_key?: string
      timeout?: number
      max_retries?: number
    } = {},
  ) => post<InterviewStart>(`/api/interview/${jobId}/extract`, payload),
  interviewCancel: (jobId: string) =>
    post<{ ok: boolean; canceled: boolean }>(`/api/interview/${jobId}/cancel`),
  interviewResult: (jobId: string) => get<InterviewResult>(`/api/interview/${jobId}/result`),
  /** 把本次产出并进跨任务素材库，按 (类型, 主题, 归一标题) 去重 */
  interviewMergeLibrary: (jobId: string) =>
    post<InterviewLibraryMerge>(`/api/interview/${jobId}/library/merge`),
  interviewReveal: (jobId: string, kind = 'md') =>
    post<{ ok: boolean; path: string; dir: string }>(
      `/api/interview/${jobId}/reveal?kind=${kind}`,
    ),
  interviewDelete: (jobId: string) => del<InterviewDeleteResult>(`/api/interview/${jobId}`),
  interviewLibrary: () => get<InterviewLibrary>('/api/interview/library'),
  interviewRebuildLibrary: () => post<InterviewLibraryRebuild>('/api/interview/library/rebuild'),
  interviewConfig: () => get<InterviewConfig>('/api/interview/config'),
  interviewSaveConfig: (payload: {
    base_url?: string
    model?: string
    api_key?: string
    clear_key?: boolean
    timeout?: number
    max_retries?: number
  }) => put<InterviewConfig>('/api/interview/config', payload),
  interviewKeywords: () => get<InterviewKeywords>('/api/interview/keywords'),
  interviewSaveKeywords: (payload: {
    core?: string[]
    related?: string[]
    noise?: string[]
    enable_related?: boolean
    before?: number
    after?: number
  }) => put<InterviewKeywords>('/api/interview/keywords', payload),
  updateCheck: (force = false) => get<UpdateCheck>(`/api/update/check?force=${force}`),
  updateSkip: (version: string) =>
    post<{ ok: boolean; skipped_version: string }>('/api/update/skip', { version }),
  updateDownload: () => post<UpdateDownload>('/api/update/download'),
  updateProgress: () => get<UpdateDownload>('/api/update/download/progress'),
  updateInstall: () => post<UpdateInstall>('/api/update/install'),
}

/**
 * 订阅任务进度（SSE）。
 *
 * 后端每 1 秒调一次 tick() 推一帧，终态或任务消失后自动关闭。
 * 返回的函数可用于手动提前关闭（组件卸载时务必调用，避免连接泄漏）。
 */
export function streamJob(
  jobId: string,
  onFrame: (snap: Snapshot) => void,
  onEnd?: (reason: 'terminal' | 'error' | 'closed') => void,
): () => void {
  // EventSource 不能带自定义头，语言靠 query 传给后端中间件
  const es = new EventSource(`/api/jobs/${jobId}/events?lang=${encodeURIComponent(currentLang())}`)
  let closed = false

  const close = (reason: 'terminal' | 'error' | 'closed') => {
    if (closed) return
    closed = true
    es.close()
    onEnd?.(reason)
  }

  es.onmessage = (ev: MessageEvent<string>) => {
    if (closed) return
    try {
      const snap = JSON.parse(ev.data) as Snapshot
      onFrame(snap)
      if (snap.terminal || snap.status === 'idle') close('terminal')
    } catch {
      /* 单帧解析失败不中断整个流 */
    }
  }

  // 后端超时保护会发一个具名事件
  es.addEventListener('timeout', () => close('terminal'))
  es.onerror = () => close('error')

  return () => close('closed')
}
