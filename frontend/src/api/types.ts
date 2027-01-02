/**
 * API 类型定义。字段与 app/api/schemas.py 一一对应，改动时两边同步。
 */

// ── 媒体 ────────────────────────────────────────────────
export interface AudioStream {
  index: number
  codec: string
  language: string
  title: string
}

export interface MediaInfo {
  path: string
  duration: number
  has_video: boolean
  container: string
  size_bytes: number
  audio_streams: AudioStream[]
}

export interface UploadResult {
  upload_id: string
  filename: string
  path: string
  media: MediaInfo
}

// ── 转写 ────────────────────────────────────────────────
export interface TranscribeOptions {
  language: string
  translate: boolean
  audio_stream_index: number
  keep_audio: boolean
  vad: boolean
  initial_prompt: string
  temperature: number
  beam_size: number
  model_id: string
  /** 千问专用：是否启用强制对齐（影响时间轴粒度与耗时） */
  align?: boolean
  /** 术语行业表；空串表示按源目录或标题自动判定 */
  domain?: string
}

/** 任务状态。分片转写会在 converting 与 inferring 之间往复，不要假设单调推进。 */
export type JobStatus =
  | 'idle'
  | 'pending'
  | 'probing'
  | 'converting'
  | 'queued'
  | 'inferring'
  | 'parsing'
  | 'done'
  | 'error'
  | 'cancelled'

export interface Snapshot {
  job_id: string | null
  status: JobStatus
  percent: number
  detail: string
  elapsed: number
  eta: number
  error: string | null
  terminal: boolean
  active: boolean
  has_result: boolean
  formats: string[]
  duration: number
  /** 当前推理硬件：kind 为 cpu/gpu 或空串（未开始/已结束） */
  kind: string
  /** 物理核心数，取不到为 0 */
  cores: number
  /** 逻辑线程数，取不到为 0 */
  threads: number
  backend: string
  /** 结果来源标注，与 txt 顶部那行同源 */
  source_note: string
  /** 本任务实际使用的引擎（whisper / crispasr） */
  engine: string
  /** 本任务实际使用的转写模型，创建时已固化，改配置不会让它漂移 */
  model_id: string
  /** 任务真实开始时间（Unix 秒，0 表示未开始） */
  started_at: number
  /** 任务真实结束时间（Unix 秒，0 表示未结束） */
  finished_at: number
}

export interface JobCreateResult {
  job_id: string
  cached: boolean
  snapshot: Snapshot
}

// ── 替换 ────────────────────────────────────────────────
export type RuleMode = '普通' | '正则' | '全词' | '大小写'

export interface Rule {
  find: string
  replace: string
  mode: RuleMode
  enabled: boolean
  note?: string
}

export interface PreviewResult {
  total_matches: number
  affected_segments: number
  samples: Array<Record<string, unknown>>
  invalid_rules: string[]
  html: string
}

export interface ActionResult {
  ok: boolean
  mode: string
  message: string
  matched: number
  text: string
  html: string
}

export interface JobListItem {
  id: string
  filename: string
  status: string
  created_at: number
  duration: number
  formats: string[]
  /** 任务下拉徽标：是否已有笔记 / 精校稿 / 面试素材 */
  has_note?: boolean
  has_polish?: boolean
  has_interview?: boolean
}

/** 术语变体的单个写法（count 为出现次数，seg 为首次出现的段落序号） */
export interface TermFixSurface {
  text: string
  count: number
  seg: number
}

/** 一组同术语的多种写法；kind: merge 连写差异 / brand 品牌驼峰 / case 仅大小写 / near 拼写近似 */
export interface TermFixGroup {
  key: string
  kind: 'merge' | 'brand' | 'case' | 'near' | string
  canonical: string
  total: number
  confidence: number
  changed: number
  surfaces: TermFixSurface[]
}

export interface TermFixPlan {
  ok: boolean
  message: string
  cached: boolean
  tokens: number
  chars: number
  auto_kinds: string[]
  applied_kinds: string[]
  applied_stats: Record<string, number>
  suggested_prompt: string
  groups: TermFixGroup[]
}

export interface TermFixApplyResult {
  ok: boolean
  mode: string
  message: string
  stats: Record<string, number>
  samples: { find: string; replace: string; count: number; kind: string; key: string; seg: number }[]
  applied_kinds: string[]
  groups: TermFixGroup[]
  text: string
}

/** 词典可固化的单条误识形态：find 是原文写法，replace 是英文原形 */
export interface GlossarySample {
  find: string
  replace: string
  count: number
  tier: string
  tag: string
  allowed: boolean
}

/** 术语词典固化扫描结果（形态误识 + 中文音译） */
export interface GlossaryPlan {
  ok: boolean
  message: string
  applied: GlossarySample[]
  applied_count: number
  pending_count: number
  auto_count: number
  samples: GlossarySample[]
  entries: number
  force_guard: boolean
  custom: Record<string, string[]>
  suggested_prompt: string
  /** 提示词名额：已进几条 / 候选几条 */
  prompt_used?: number
  prompt_total?: number
}

export interface GlossaryApplyResult {
  ok: boolean
  mode: string
  message: string
  stats: Record<string, number>
  samples: GlossarySample[]
  detail: GlossarySample[]
  text: string
}

/** 英文原形校准的一条候选：次数与上下文都是后端在精校稿上本地算的 */
export interface LatinFixCandidate {
  find: string
  replace: string
  kind: string
  count: number
  contexts: string[]
}

/** 英文原形校准候选清单（ready=false 表示该任务还没有精校稿） */
export interface LatinFixPlan {
  ok: boolean
  ready: boolean
  message: string
  candidates: LatinFixCandidate[]
  applied: { find: string; replace: string; kind: string; count: number; at: number; also_original: boolean }[]
  applied_count: number
  /** 存在校准备份：可以撤销精校版 */
  undoable: boolean
  source: string
  model: string
  level: string
  created_at: number
  chars: number
}

export interface LatinFixApplyResult {
  ok: boolean
  mode: string
  message: string
  count: number
  segments: number
  picks: { find: string; replace: string; kind: string }[]
  /** 原文回写结果；ok=false 时 warning 说明原因 */
  original: { ok: boolean; count: number; segments: number; warning: string }
  glossary: { find: string; replace: string; updated: boolean }[]
  candidates: LatinFixCandidate[]
  applied_count: number
  undoable: boolean
}

/** 词表来源文件 */
export interface GlossarySource {
  file: string
  path: string
  count: number
  writable: boolean
  error?: string
}

/** 词表快照中的一条术语（同一术语的多条内置规则已聚合） */
export interface GlossaryTerm {
  canonical: string
  aliases: string[]
  tier: 'auto' | 'guard'
  contexts: string[]
  tag: string
  prompt: boolean
  /** 该术语由几条规则组成（内置按变体拆条） */
  rules: number
  source: 'builtin' | 'custom'
  /** 行业归属：general 所有任务都参与，其余为对应行业增量表 */
  domain: string
  /** 晋升闸：累计命中次数（达 2 且没被撤回则升 auto） */
  hits: number
  /** 撤回次数（1 次降 guard，2 次整条映射禁用） */
  neg: number
  /** 已被撤回两次而禁用：合并时整条映射摘掉，内置同名规则一起不生效 */
  disabled?: boolean
  /** 是否参与 qwen3 解码热词通道 */
  hotword?: boolean
}

/** 可选行业表（id 为空串表示自动判定） */
export interface GlossaryDomainOption {
  id: string
  label: string
  /** 该行业表自带的词条数 */
  entries: number
}

export interface GlossaryDict {
  ok: boolean
  /** 聚合后的术语条数 */
  total: number
  /** 实际规则条数 */
  rules: number
  builtin: number
  custom: number
  dir: string
  sources: GlossarySource[]
  filtered: number
  entries: GlossaryTerm[]
}

/** 新增 / 更新词条入参 */
export interface GlossaryEntryIn {
  canonical: string
  variants?: string[]
  tier?: 'auto' | 'guard'
  contexts?: string[]
  tag?: string
  prompt?: boolean
  /** 行业归属，缺省 general */
  domain?: string
}

export interface GlossaryEntryResult {
  ok: boolean
  updated: boolean
  removed: boolean
  canonical: string
  tier?: string
  variants?: string[]
  file?: string
  total?: number
  reason?: string
  /** 撤销结果：降级还是禁用 */
  domain?: string
  revoked?: boolean
  dropped?: boolean
  neg?: number
  disabled?: boolean
}

export interface Ruleset {
  ok: boolean
  name: string
  rules: Rule[]
  message: string
}

// ── 系统 ────────────────────────────────────────────────
export interface EngineStatus {
  running: boolean
  host: string
  port: number
  pid: number | null
  owned: boolean
  backend: string | null
  model: string | null
  /** 引擎进程里实际加载的模型（外部遗留进程靠命令行反查），界面显示以它为准 */
  loaded_model?: string | null
  loaded_model_path?: string | null
  description?: string
}

export interface CheckItem {
  key: string
  label: string
  level: string
  symbol: string
  summary: string
  detail: string
  fix_action: string | null
  fix_label: string | null
}

export interface EnvReport {
  overall: string
  generated_at: number
  counts: Record<string, number>
  items: CheckItem[]
}

export interface HardwareDevice {
  index: number
  name: string
}

export interface BackendStatus {
  name: string
  installed: boolean
  device_count: number
  devices: HardwareDevice[]
  error: string
}

/** 配置要求表的一行：同一个项目的最低值与推荐值 */
export interface PerfRequirementRow {
  item: string
  minimum: string
  recommended: string
  /** 为什么定这个值，鼠标悬停时给出，不占版面 */
  note?: string
}

/** 本机硬件快照的一行 */
export interface PerfHardwareRow {
  item: string
  value: string
}

/** 性能分档：并行进程数的推荐值与上限由后端按核数 / 显存 / 内存折算，前端只展示与限幅 */
export interface PerfTierSnapshot {
  tier: string
  label: string
  physical_cores: number
  logical_cores: number
  mem_total_gb: number
  mem_avail_gb: number
  gpu_enabled: boolean
  device: string
  reason: string
  slice_recommended: number
  slice_max: number
  align_recommended: number
  align_max: number
  /** CPU 丛集：Intel 混合架构会分出 P / E / LP E，对称架构 E 与 LP 均为 0 */
  cpu_vendor?: string
  cpu_name?: string
  cpu_layout?: string
  cores_p?: number
  cores_e?: number
  cores_lp?: number
  effective_cores?: number
  /** dgpu 独显 / igpu 核显 / none 纯 CPU */
  gpu_kind?: string
  /** 硬件上有没有显卡，与是否启用加速无关 */
  gpu_available?: boolean
  hw_gpu_name?: string
  vram_gb?: number
  model_gb?: number
  threads_cpu?: number
  slice_threads?: number
  /** 本机相对配置要求的结论 */
  meets?: string
  advice?: string[]
  hardware?: PerfHardwareRow[]
  requirements?: PerfRequirementRow[]
  error?: string
}

export interface HardwareSnapshot {
  backends: Record<string, BackendStatus>
  selected: string
  degrade_reason: string
  running: boolean
  current_backend: string
  perf?: PerfTierSnapshot
}

export interface ModelEntry {
  name: string
  path: string
  size_mb: number
  mtime: number
  /** 所属引擎标识（whisper / crispasr），未知模型为空 */
  engine?: string
  engine_label?: string
  /** 对齐模型只补时间轴，不能设为转写模型 */
  aligner?: boolean
  vad?: boolean
}

/** 推理引擎就绪状态。whisper 跑 .bin，crispasr 跑 .gguf（千问 Qwen3-ASR）。 */
export interface EngineInfo {
  label: string
  exe: string
  installed: boolean
  running: boolean
  /** 当前默认模型属于该引擎（转写实际会走它） */
  active?: boolean
  /** 该引擎自己记住的默认模型，切到另一个引擎后仍保留 */
  default_model?: string
  /** 仅 whisper：进程里实际加载的模型。换选择时后端按所选模型重启，故应恒等于 default_model */
  loaded_model?: string | null
  /** 仅 crispasr：已装进内存的模型文件名。选模型即预加载，换过的模型会累积 */
  loaded_models?: string[]
  /** 仅 crispasr：进程正在转写。loaded_models 已清空但它还在跑时，按钮不能写「启动服务」 */
  working?: boolean
  port?: number
  /** 仅 whisper：在跑且当前默认引擎就是它。判「启动/停止服务」用它，
   * running 只说明端口能连，上次运行遗留的进程同样算 running */
  serving?: boolean
  formats: string[]
  hint?: string
  download_page?: string
  /** 仅 crispasr：是否启用 GPU 加速 */
  use_gpu?: boolean
  gpu_reason?: string
  gpu_device?: string
}

/** /api/engines 的整体响应 */
export interface EnginesResponse {
  default_model: string
  active_engine: string
  /** 有转写任务在跑：此时后端拒绝动引擎进程，换模型会被挡下 */
  busy?: boolean
  /** 上一次被挡下的同步（含原因与时间），无待办为 null */
  blocked_sync?: { engine: string; reason: string; at: number } | null
  whisper: EngineInfo
  crispasr: EngineInfo
}

/** 可用模型目录条目（后端 CATALOG 的投影）。 */
export interface CatalogModel {
  key: string
  filename: string
  repo: string
  quantization: string
  use: string
  approx_mb: number
  recommend: boolean
  vad: boolean
  engine: string
  engine_label: string
  sidecars: string[]
  sidecar_mb: number
  total_mb: number
  languages: string
  note: string
  /** 后端根据扫描结果标记：本地是否已有该文件 */
  installed: boolean
  /** 后端上次检查远端后标记：是否有新版本（决定显示「更新」还是仅「删除」） */
  has_update: boolean
  /** 是否适合直接产出 SRT/VTT 字幕（需分段级时间轴） */
  srt: boolean
  /** 字幕适配性的中文说明，如「适合字幕」「需对齐模型」 */
  srt_label: string
}

export interface DownloadTask {
  key: string
  filename: string
  status: string
  done_bytes: number
  total_bytes: number
  pct: number
  done_mb: number
  total_mb: number
  speed_kb: number
  error: string
}

export interface MemoResult {
  ok: boolean
  message?: string
  [key: string]: unknown
}

// ── F11 Key 笔记 ────────────────────────────────────────────
export interface NoteChunk {
  index: number
  total: number
  start_pid: string
  end_pid: string
  chars: number
}

export interface NotePromptFile {
  key: string
  name: string
  exists: boolean
  bytes: number
}

export interface NotePromptReport {
  dir: string
  ready: boolean
  items: NotePromptFile[]
}

/** 取材来源：original=转写原文，polished=精校文本 */
export type NoteSource = 'original' | 'polished'

export interface NoteMaterial {
  ok: boolean
  job_id: string
  /** 取材来源：original=转写原文，polished=精校文本 */
  source: string
  topic: string
  duration: number
  duration_text: string
  segments: number
  chars: number
  chunk_count: number
  chunks: NoteChunk[]
  material: string
  export_text: string
  /** 提示词正文不外露，只回传就绪状态与可调参数 */
  prompts: NotePromptsView
}

export interface PromptParamField {
  key: string
  type: 'enum' | 'multi' | 'text' | 'bool'
  label: string
  options?: Record<string, string>
  hint?: string
}

export interface PromptParamSummary {
  label: string
  value: string
}

export interface PromptParamSection {
  section: 'note' | 'polish' | 'interview'
  fields: PromptParamField[]
  values: Record<string, unknown>
  summary: PromptParamSummary[]
}

export interface PromptParamsView {
  ok: boolean
  sections: PromptParamSection[]
}

export interface NotePromptsView {
  ready: boolean
  dir: string
  items: Array<{ key: string; name: string; exists: boolean; bytes: number }>
  params: PromptParamSection
}

export interface NoteConfig {
  base_url: string
  model: string
  api_key_configured: boolean
  api_key_masked: string
  timeout: number
  prompts: NotePromptReport
}

export interface NoteStart {
  ok: boolean
  started: boolean
  job_id: string
  /** 串行队列：为真表示前面还有任务在跑 */
  queued?: boolean
  /** 排队位置，1 为下一个开跑 */
  position?: number
}

/** 任务笔记状态（批量轮询用，不带正文） */
export interface NoteTask {
  job_id: string
  status: string
  percent: number
  step: string
  error: string
  exists: boolean
  path: string
  docx: string
  chars: number
  created_at: number
  position: number
  /** 本次生成耗时（秒）、词元消耗与取材两侧字数，旧任务为 0 */
  elapsed: number
  tokens: number
  /** 词元里有靠字符估算的部分时为 true，界面显示「约」 */
  tokens_estimated: boolean
  calls: number
  orig_chars: number
  polished_chars: number
}

export interface NoteTasks {
  ok: boolean
  tasks: NoteTask[]
}

/** 删除笔记成品的返回：removed 是真正删掉的绝对路径 */
export interface NoteDeleteResult {
  ok: boolean
  job_id: string
  count: number
  removed: string[]
  /** 删除后回落到的最新一份路径，空串表示该媒体已无笔记 */
  restored: string
  has_more: boolean
  /** 删完后还剩下的份数 */
  left: number
}

/** 结果与进度合一：status = idle / running / done / error */
export interface NoteResult {
  exists: boolean
  path: string
  /** 同时落盘的 DOCX 绝对路径（旧任务可能为空，导出时后端按需补生成） */
  docx: string
  markdown: string
  /** 按 Word 版式渲染的预览 HTML（无 Markdown 标记符） */
  html: string
  chars: number
  created_at: number
  /** 本次生成耗时（秒）、词元消耗与取材两侧字数，旧任务为 0 */
  elapsed: number
  tokens: number
  tokens_estimated: boolean
  calls: number
  orig_chars: number
  polished_chars: number
  /** 笔记落盘的任务目录 data/<媒体名>/<job_id>/ */
  dir: string
  /** 相对数据根的两级串「媒体目录\任务子目录」，卡片上「存于 xxx」显示这个 */
  dir_rel?: string
  /** 外层媒体目录名，dir_rel 缺失时的兜底（兼容旧缓存） */
  dir_name?: string
  /** 本任务生成的笔记份数（重新生成不覆盖，份数会涨） */
  count: number
  status: string
  percent: number
  step: string
  error: string
}

// ── 精校引擎（F12）────────────────────────────────
/** 精校档位：轻 / 标准 / 强化 */
export type PolishLevel = 'light' | 'standard' | 'strong'

/** 对照行：before 原文，after 精校后，fallback 表示这段校验没过、回退了原文 */
export interface PolishRow {
  pid: number
  before: string
  after: string
  changed: boolean
  fallback: boolean
  /** 只含改动过的句子：before 原句，after 改后句 */
  diffs?: { before: string; after: string }[]
}

export interface PolishFile {
  kind: string
  name: string
  path: string
}

/** 进度与结果合一：status 取 idle / queued / running / done / error */
export interface PolishResult {
  ok: boolean
  job_id: string
  status: string
  percent: number
  step: string
  error: string
  exists: boolean
  level: string
  level_label: string
  dry_run: boolean
  chars_before: number
  chars_after: number
  fallback: number
  changed: number
  suspicious: number
  removed: number
  removed_words: Record<string, number>
  chunks: number
  elapsed: number
  /** 本次精校消耗的词元；tokens_estimated 为 true 表示含字符估算 */
  tokens: number
  tokens_estimated: boolean
  calls: number
  model: string
  files: PolishFile[]
  dir: string
  rows: PolishRow[]
  rows_total: number
  /** 全部段数：只取改动行时，rows_total 是改动行数，这里是原文总段数 */
  segments_total: number
  started_at: number
  finished_at: number
}

export interface PolishRows {
  ok: boolean
  job_id: string
  offset: number
  total: number
  rows: PolishRow[]
}

export interface PolishStart {
  ok: boolean
  started: boolean
  job_id: string
  dry_run: boolean
  queued: boolean
  position: number
}

export interface PolishTask {
  job_id: string
  status: string
  percent: number
  step: string
  error: string
  exists: boolean
  level: string
  dry_run: boolean
  chars_before: number
  chars_after: number
  fallback: number
  elapsed: number
  tokens: number
  tokens_estimated: boolean
  position: number
}

export interface PolishTasks {
  ok: boolean
  tasks: PolishTask[]
}

export interface PolishDeleteResult {
  ok: boolean
  job_id: string
  count: number
  removed: string[]
}

export interface PolishReport {
  ok: boolean
  job_id: string
  message: string
  level: string
  level_label: string
  model: string
  segments: number
  chars_before: number
  chars_after: number
  ratio: number
  removed_total: number
  removed_words: Record<string, number>
  fallback_count: number
  fallback: Record<string, any>[]
  suspicious_count: number
  suspicious: Record<string, any>[]
  elapsed: number
  finished_at: number
}

// ── 面试素材（3.6.0）─────────────────────────────────────

export interface InterviewConfig {
  base_url: string
  model: string
  api_key_configured: boolean
  api_key_masked: string
  timeout: number
  max_retries: number
  /** true 表示地址与 Key 继承自 Key 笔记，只用本卡片的模型名 */
  inherited: boolean
  shared_model: string
  path: string
}

export interface InterviewKeywords {
  core: string[]
  related: string[]
  noise: string[]
  enable_related: boolean
  before: number
  after: number
  path: string
}

export interface InterviewHit {
  pid: number
  index: number
  start: number
  end: number
  time: string
  keyword: string
  /** 原文中的实际写法，用于展示被纠回的变体 */
  surface: string
  group: string
  variant: boolean
  context: string
}

export interface InterviewSeg {
  pid: number
  time: string
  text: string
}

export interface InterviewWindow {
  index: number
  pid_start: number
  pid_end: number
  pids: number[]
  keywords: string[]
  chars: number
  start: number
  time: string
  end: number
  hits: Record<string, any>[]
  segments: InterviewSeg[]
}

export interface InterviewHits {
  ok: boolean
  job_id: string
  hits: InterviewHit[]
  windows: InterviewWindow[]
  stats: Record<string, any>
}

export interface InterviewStart {
  ok: boolean
  started: boolean
  job_id: string
  queued: boolean
  position: number
  hit_count: number
  window_count: number
  coverage: number
  chars: number
  batches: number
}

export interface InterviewFile {
  kind: string
  name: string
  path: string
}

export interface InterviewBlockItem {
  stage?: string
  topic?: string
  title: string
  detail: string
  quotes?: string[]
  question?: string
  answer_sketch?: string
  term?: string
  meaning?: string
  pid?: number
  pids?: number[]
}

export interface InterviewResultData {
  interview_tips?: InterviewBlockItem[]
  usable_material?: InterviewBlockItem[]
  likely_questions?: InterviewBlockItem[]
  terms?: InterviewBlockItem[]
}

export interface InterviewResult {
  ok: boolean
  job_id: string
  status: string
  percent: number
  step: string
  error: string
  exists: boolean
  source: string
  hit_count: number
  window_count: number
  coverage: number
  chars: number
  tips: number
  materials: number
  questions: number
  terms: number
  rejected: number
  elapsed: number
  /** 本次提炼消耗的词元、取材两侧字数与素材正文字数 */
  tokens: number
  tokens_estimated: boolean
  calls: number
  orig_chars: number
  polished_chars: number
  material_chars: number
  model: string
  files: InterviewFile[]
  /** 面试材料落盘的任务目录 data/interview/<媒体名>/<job_id>/ */
  dir: string
  /** 相对数据根的两级串「media\媒体名\任务子目录」或「interview\媒体名\任务子目录」 */
  dir_rel?: string
  /** 外层媒体目录名，dir_rel 缺失时的兜底（兼容旧缓存） */
  dir_name?: string
  count: number
  result: InterviewResultData
  windows: Record<string, any>[]
  stats: Record<string, any>
  started_at: number
  finished_at: number
}

export interface InterviewLibraryEntry {
  kind: string
  topic: string
  title: string
  detail: string
  quotes: string[]
  count: number
  sources: Record<string, any>[]
  created_at: number
  updated_at: number
}

export interface InterviewLibrary {
  ok: boolean
  entries: InterviewLibraryEntry[]
  stats: Record<string, any>
  files: InterviewFile[]
  dir: string
}

export interface InterviewLibraryRebuild {
  ok: boolean
  jobs: number
  total: number
}

export interface InterviewLibraryMerge {
  ok: boolean
  job_id: string
  added: number
}

export interface InterviewDeleteResult {
  ok: boolean
  job_id: string
  count: number
  removed: string[]
  /** 删除后回落到的最新一份路径，空串表示该媒体已无面试材料 */
  restored: string
  has_more: boolean
  /** 删完后还剩下的份数 */
  left: number
}


// ── 批量任务 ────────────────────────────────────────────
/** 批次状态。pending 未开始，waiting 让位给别的批次。 */
export type BatchStatus =
  | 'pending'
  | 'running'
  | 'waiting'
  | 'done'
  | 'partial'
  | 'cancelled'
  | 'interrupted'

/** 批次里单项的状态。queued 排队中，skipped 是手动跳过。 */
export type BatchItemStatus =
  | 'queued'
  | 'running'
  | 'done'
  | 'failed'
  | 'skipped'
  | 'cancelled'

export interface BatchScanFile {
  path: string
  name: string
  ext: string
  size: number
}

/** 目录展开时被跳过的条目：子目录不递归，扩展名不在白名单不收 */
export interface BatchScanSkipped {
  name: string
  reason: string
}

export interface BatchScanResult {
  dir: string
  files: BatchScanFile[]
  skipped: BatchScanSkipped[]
}

/** 创建批次时被拒的路径，reason 直接取后端文案 */
export interface BatchRejected {
  path: string
  reason: string
}

export interface BatchItem {
  idx: number
  /** 固定显示序号，创建时定下、之后不再变 */
  no: number
  /** 调度顺序，重试或取消后继续会取新号排到队尾 */
  order: number
  name: string
  source_path: string
  kind: 'audio' | 'video'
  job_id: string
  status: BatchItemStatus
  error: string
  /** 命中已有结果的缓存，直接复用没重跑 */
  cached: boolean
  added_at: number
  started_at: number | null
  finished_at: number | null
  /** 媒体时长（秒），没探测过为 null */
  duration: number | null
}

export interface BatchCounts {
  total: number
  queued: number
  running: number
  done: number
  failed: number
  skipped: number
  cancelled: number
}

/** 当前正在跑的项，进度字段透传任务快照；没有在跑时为 null */
export interface BatchCurrent {
  idx: number
  /** 固定显示序号，与列表左列一致 */
  no: number
  status: string
  percent: number
  detail: string
  elapsed: number
  eta: number
}

export interface BatchRuntime {
  /** 本批次是否占着引擎 */
  busy: boolean
  /** 排队等别的批次让出引擎 */
  waiting_other: boolean
  current: BatchCurrent | null
  counts: BatchCounts
  elapsed_total: number
  /** 剩余时间预估（秒），样本不足为 null */
  eta_remaining: number | null
}

export interface BatchDetail {
  id: string
  created_at: number
  updated_at: number
  status: BatchStatus
  seq: number
  options: TranscribeOptions
  reuse_cache: boolean
  items: BatchItem[]
  runtime: BatchRuntime
}

export interface BatchCreateResult {
  batch_id: string
  items: BatchItem[]
  rejected: BatchRejected[]
}

/** 批次列表项：只有概览字段，详情单独取 */
export interface BatchListEntry {
  id: string
  status: BatchStatus
  counts: BatchCounts
  created_at: number
}

/** start / skip / cancel / retry 统一回这一份摘要 */
export interface BatchActionSummary {
  ok: boolean
  batch_id: string
  status: BatchStatus
  counts: BatchCounts
}

export interface BatchDeleteResult {
  ok: boolean
  batch_id?: string
  message?: string
}

/** 程序更新检查结果（/api/update/check） */
export interface UpdateCheck {
  ok: boolean
  enabled: boolean
  /** 本机版本 */
  current: string
  /** 远端最新版本，取不到时为空 */
  latest: string
  has_update: boolean
  /** 用户点过「取消更新」，同一版本不再提示 */
  suppressed: boolean
  /** Release 正文，纯 Markdown 文本 */
  notes: string
  html_url: string
  asset_name: string
  asset_size: number
  download_url: string
  published_at: string
  /** 命中 6 小时缓存 */
  cached: boolean
  error: string
}

/** 安装包下载进度 */
export interface UpdateDownload {
  status: 'idle' | 'running' | 'done' | 'failed' | string
  received: number
  total: number
  error: string
  path: string
  version: string
}

/** 调起安装的结果：manual = 源码运行只回报路径 */
export interface UpdateInstall {
  ok: boolean
  mode: 'none' | 'manual' | 'launched' | 'failed' | string
  path?: string
  message: string
}
