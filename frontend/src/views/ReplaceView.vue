<script setup lang="ts">
/**
 * 文本精校页（原「批量替换」）。
 *
 * 三段：任务选择 → 全文与规则编辑 → 预览与产物。
 *
 * 规则引擎与格式重建全在服务端（core/replace.py + replace_service），
 * 本页只负责编辑规则、触发动作、渲染返回结果。
 */
import { t } from '@/i18n'
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'

import { api, ApiError } from '@/api/client'
import type {
  GlossaryDict,
  GlossaryPlan,
  GlossarySample,
  GlossaryTerm,
  InterviewHits,
  InterviewLibrary,
  InterviewResult,
  InterviewResultData,
  InterviewWindow,
  JobListItem,
  LatinFixCandidate,
  LatinFixPlan,
  NoteConfig,
  NoteMaterial,
  NoteSource,
  PolishLevel,
  Rule,
  RuleMode,
  TermFixGroup,
  TermFixPlan,
} from '@/api/types'
import WsButton from '@/components/WsButton.vue'
import WsCard from '@/components/WsCard.vue'
import WsEmpty from '@/components/WsEmpty.vue'
import WsField from '@/components/WsField.vue'
import WsInput from '@/components/WsInput.vue'
import WsPageHeader from '@/components/WsPageHeader.vue'
import WsPill from '@/components/WsPill.vue'
import PromptParamsBox from '@/components/PromptParamsBox.vue'
import WsSearchSelect from '@/components/WsSearchSelect.vue'
import WsSelect from '@/components/WsSelect.vue'
import WsSkeleton from '@/components/WsSkeleton.vue'
import { useToast } from '@/composables/useToast'
import { cacheGet, cacheSet } from '@/composables/viewCache'
import { useNoteStore } from '@/stores/note'
import { usePolishStore } from '@/stores/polish'

const toast = useToast()

const MODES: RuleMode[] = ['普通', '正则', '全词', '大小写']

/**
 * 缓存任务列表与上次看的正文，切页回来下拉项和全文都在，不用从零等一遍。
 * 正文只缓存一份（当前任务），体积就是一篇转写稿，留着比每次重拉划算。
 */
const CACHE = cacheGet<{
  jobs?: JobListItem[]
  jobId?: string
  text?: string
  textJobId?: string
}>('replace') ?? {}

const jobs = ref<JobListItem[]>(CACHE.jobs ?? [])
const jobId = ref(CACHE.jobId ?? '')
const text = ref('')
const previewHtml = ref('')
const previewStat = ref('')
/** 预览是整篇 HTML，命中往往在几万字之后；不主动滚过去，用户只看到开头的普通文本 */
const previewBox = ref<HTMLElement | null>(null)
const previewCard = ref<{ $el?: HTMLElement } | null>(null)
const previewCount = ref(0)
const previewIdx = ref(0)
const loadingJobs = ref(!CACHE.jobs)
const loadingText = ref(false)
const busy = ref('')

/**
 * 术语归一：同一术语在全片被写成多种形式（vibecoding / vibe coding / VibeCoding）
 * 时，按出现次数自投票统一成一种写法。不需要任何外部术语表，只吃本文自身。
 */
const tfPlan = ref<TermFixPlan | null>(null)
const tfPicked = ref<string[]>([])
const tfLoading = ref(false)
const tfBusy = ref(false)
const tfStat = ref('')

const tfGroups = computed(() => tfPlan.value?.groups ?? [])

const KIND_LABEL: Record<string, string> = {
  merge: '连写差异',
  brand: '品牌写法',
  case: '大小写',
  near: '拼写近似',
}

function kindLabel(kind: string): string {
  return t(KIND_LABEL[kind] ?? kind)
}

/**
 * 手改的目标写法：自动识别只吃本文自身，不一定对（例如把 webcoding 认成一组，
 * 正确写法是 vibe coding），所以每组后面给一个编辑入口，由用户定音。
 * 只作用于本次「统一所选写法」，不写回扫描报告。
 */
const tfOverrides = ref<Record<string, string>>({})
const tfEditingKey = ref('')
const tfDraft = ref('')

// ── 术语词典固化（形态误识 + 中文音译 → 英文原形）──
const glPlan = ref<GlossaryPlan | null>(null)
const glPicked = ref<string[]>([])
const glLoading = ref(false)
const glBusy = ref(false)
const glStat = ref('')
// 提示词名额去向：被裁的条数要说清，否则用户不知道自己的词为什么没写进提示词
const glPromptHint = computed(() => {
  const p = glPlan.value
  if (!p || !p.prompt_used) return ''
  return t('提示词 {p1}/{p2}', { p1: p.prompt_used ?? 0, p2: p.prompt_total ?? 0 })
})
const glSamples = computed(() => glPlan.value?.samples ?? [])
// 已点「+词表」的项：本页内立即从列表隐藏，避免同一术语被反复加入同一个词表
const glAdded = ref<string[]>([])
// 手改写：key 为自动识别到的原文形态 find；value 记录「文中的写法 from → 正确写法 to」
// 编辑对象是前面的原文形态（如 Webholding / holding），允许改成文中真实存在的另一形态
// （如自动识别漏掉的 Web holding），否则只能改到 holding，替换出错误结果
const glEdits = ref<Record<string, { from: string; to: string }>>({})
const glEditing = ref('')

// ── 英文原形校准（精校产物里夹带的英文专名 / 技术词 → 英文原形）──
const lfPlan = ref<LatinFixPlan | null>(null)
const lfPicked = ref<string[]>([])
const lfLoading = ref(false)
const lfBusy = ref(false)
const lfStat = ref('')
// 词表默认不写；原文回写默认不勾，每次由用户主动选，因为它没有独立快照
const lfAlsoGlossary = ref(false)
const lfAlsoOriginal = ref(false)
const lfCands = computed<LatinFixCandidate[]>(() => lfPlan.value?.candidates ?? [])
const glDraft = ref('')
const glDraftFrom = ref('')
/** 列表实际渲染项：剔除已进词表的 */
const glVisible = computed(() => glSamples.value.filter((s) => !glAdded.value.includes(s.find)))

/** 这一条在文中用哪个写法替换：手改优先，否则用自动识别到的原文形态 */
function glFromOf(s: { find: string; replace: string }) {
  return (glEdits.value[s.find]?.from || s.find || '').trim()
}
/** 这一条最终改成哪个写法：手改优先，否则用自动识别的英文原形 */
function glTargetOf(s: { find: string; replace: string }) {
  return (glEdits.value[s.find]?.to || s.replace || '').trim()
}
function startGlEdit(s: { find: string; replace: string }) {
  glEditing.value = s.find
  glDraftFrom.value = glFromOf(s)
  glDraft.value = glTargetOf(s)
}
function saveGlEdit(s: { find: string; replace: string }) {
  const from = glDraftFrom.value.trim()
  const to = glDraft.value.trim()
  if (!from) {
    toast.error(t('文中的写法不能为空'))
    return
  }
  if (!to) {
    toast.error(t('正确写法不能为空'))
    return
  }
  if (from === (s.find || '').trim() && to === (s.replace || '').trim()) delete glEdits.value[s.find]
  else glEdits.value[s.find] = { from, to }
  glEditing.value = ''
  glDraft.value = ''
  glDraftFrom.value = ''
}
function cancelGlEdit() {
  glEditing.value = ''
  glDraft.value = ''
  glDraftFrom.value = ''
}
function clearGlEdit(s: { find: string }) {
  delete glEdits.value[s.find]
}
// 词表（可热加载，加词后下次转写即生效）
const glDict = ref<GlossaryDict | null>(null)
const glDictBusy = ref(false)
const glDictHint = computed(() => {
  const d = glDict.value
  if (!d) return ''
  return t('词表 {p1} 条术语（内置 {p2} 条规则 / 自定义 {p3} 条）', { p1: d.total, p2: d.builtin, p3: d.custom })
})

// 写回词表的自定义映射：给出单条撤回入口。
// 顺序不能反 —— 先有能撤回的口子，才谈自动写回，否则写错了只能手改 json。
const glDictOpen = ref(false)
const glRevokeBusy = ref('')
const glCustomRows = computed<GlossaryTerm[]>(() => {
  const rows = (glDict.value?.entries ?? []).filter((e) => e.source === 'custom')
  // 已停用的排前面，让人一眼看到哪条不再生效
  return rows.slice().sort((a, b) => (Number(Boolean(b.disabled)) - Number(Boolean(a.disabled))))
})
const glRowKey = (row: GlossaryTerm) => `${row.canonical}|${row.domain}`

/** 撤回一条写回：第一次降为待确认，第二次整条停用 */
async function revokeGlossaryTerm(row: GlossaryTerm) {
  if (glRevokeBusy.value) return
  glRevokeBusy.value = glRowKey(row)
  try {
    const res = await api.glossaryRevoke(row.canonical, row.domain)
    if (!res.revoked) {
      toast.error(res.reason || t('撤回失败'))
    } else if (res.disabled) {
      toast.warning(t('「{p1}」已停用：这条映射不再自动改写', { p1: row.canonical }))
    } else {
      toast.success(
        t('已撤回「{p1}」：降为待确认，要有上下文证据才改；再撤回一次彻底停用', {
          p1: row.canonical,
        }),
      )
    }
    await Promise.all([loadGlossaryDict(), loadGlossary()])
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('撤回失败'))
  } finally {
    glRevokeBusy.value = ''
  }
}

// ── 全文查找（浏览器式：关键词 + 命中计数 + 上下跳转 + 高亮）──
// 用 v-html 渲染高亮，故先按命中位置切原文、再逐段转义，转义实体不会被误命中
const findOpen = ref(false)
const findTerm = ref('')
const findIndex = ref(0)
const findInput = ref<HTMLInputElement | null>(null)
const textPanel = ref<HTMLElement | null>(null)

/** 命中总数：不区分大小写，按字面匹配（不解释正则，避免用户输入 . * 被当成语法） */
const findTotal = computed(() => {
  const term = findTerm.value.trim().toLowerCase()
  if (!findOpen.value || !term) return 0
  const raw = text.value.toLowerCase()
  let n = 0
  let pos = 0
  for (;;) {
    const at = raw.indexOf(term, pos)
    if (at < 0) break
    n += 1
    pos = at + term.length
  }
  return n
})

/** 条上的「第几条 / 共几条」，没输入时不显示 */
const findCountText = computed(() => {
  if (!findTerm.value.trim()) return ''
  if (!findTotal.value) return '0/0'
  return `${findIndex.value + 1}/${findTotal.value}`
})

function escapeHtml(s: string): string {
  return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
}

const textHtml = computed(() => {
  const raw = text.value || (jobId.value ? t('（该任务没有可显示文本）') : '')
  const term = findOpen.value ? findTerm.value.trim() : ''
  if (!term) return escapeHtml(raw)
  const lowerRaw = raw.toLowerCase()
  const lowerTerm = term.toLowerCase()
  let out = ''
  let pos = 0
  let i = 0
  for (;;) {
    const at = lowerRaw.indexOf(lowerTerm, pos)
    if (at < 0) break
    out += escapeHtml(raw.slice(pos, at))
    const cls = i === findIndex.value ? 'ws-find-hit is-current' : 'ws-find-hit'
    out += `<mark class="${cls}">${escapeHtml(raw.slice(at, at + term.length))}</mark>`
    pos = at + term.length
    i += 1
  }
  return out + escapeHtml(raw.slice(pos))
})

/** 把当前命中滚到面板中线。不用 scrollIntoView：那会连带把整页滚走 */
function scrollToHit(smooth = true): void {
  const panel = textPanel.value
  if (!panel) return
  const el = panel.querySelector<HTMLElement>('.ws-find-hit.is-current')
  if (!el) return
  const pr = panel.getBoundingClientRect()
  const er = el.getBoundingClientRect()
  const top = panel.scrollTop + (er.top - pr.top) - panel.clientHeight / 2 + er.height / 2
  panel.scrollTo({ top: Math.max(0, top), behavior: smooth ? 'smooth' : 'auto' })
}

async function openFind(): Promise<void> {
  findOpen.value = true
  await nextTick()
  findInput.value?.focus()
  findInput.value?.select()
  if (findTerm.value.trim()) scrollToHit(false)
}

function closeFind(): void {
  findOpen.value = false
  findTerm.value = ''
  findIndex.value = 0
}

/** 上一条 / 下一条，循环；没有命中时不动 */
function stepFind(delta: number): void {
  const n = findTotal.value
  if (!n) return
  findIndex.value = (findIndex.value + delta + n) % n
  void nextTick(() => scrollToHit())
}

watch(findTerm, () => {
  findIndex.value = 0
  if (findTotal.value) void nextTick(() => scrollToHit(false))
})

// 全文被替换后命中数会变，游标越界就回到第一条
watch(findTotal, (n) => {
  if (findIndex.value >= n) findIndex.value = 0
})

/** 该组当前实际使用的目标写法 */
function targetOf(g: TermFixGroup): string {
  return (tfOverrides.value[g.key] || g.canonical || '').trim()
}

/** 按当前目标写法统计还有几处要改 */
function pendingOf(g: TermFixGroup): number {
  const target = targetOf(g)
  return (g.surfaces ?? []).reduce((n, x) => n + (x.text === target ? 0 : x.count), 0)
}

function startEdit(g: TermFixGroup): void {
  tfEditingKey.value = g.key
  tfDraft.value = targetOf(g)
}

function cancelEdit(): void {
  tfEditingKey.value = ''
  tfDraft.value = ''
}

/** 保存手改：留空报错；与自动识别一致则不记录覆盖 */
function saveEdit(g: TermFixGroup): void {
  const val = tfDraft.value.trim()
  if (!val) {
    toast.error(t('请填写正确的写法'))
    return
  }
  const next = { ...tfOverrides.value }
  if (val === (g.canonical || '').trim()) delete next[g.key]
  else next[g.key] = val
  tfOverrides.value = next
  if (!tfPicked.value.includes(g.key)) tfPicked.value = [...tfPicked.value, g.key]
  tfEditingKey.value = ''
  tfDraft.value = ''
}

/** 撤销手改，恢复自动识别的写法 */
function clearEdit(g: TermFixGroup): void {
  const next = { ...tfOverrides.value }
  delete next[g.key]
  tfOverrides.value = next
}

/** 规则行。默认一条空行，需要更多手动点「添加规则」 */
const rules = ref<Rule[]>([{ find: '', replace: '', mode: '普通', enabled: true }])

const currentJob = computed(() => jobs.value.find((j) => j.id === jobId.value))
const validRules = computed(() => rules.value.filter((r) => r.find.trim() && r.enabled))
const canAct = computed(() => Boolean(jobId.value) && validRules.value.length > 0 && !busy.value)
const formats = computed(() => currentJob.value?.formats ?? [])

/** 同一视频可能转写过多次，文件名和时长完全一样，这里补上创建时间与已有产物标记用于区分 */
function jobLabel(j: JobListItem): string {
  const parts = [j.filename]
  const dur = humanDuration(j.duration)
  if (dur !== '—') parts.push(dur)
  const stamp = formatJobTime(j.created_at)
  if (stamp) parts.push(stamp)
  const marks: string[] = []
  if (j.has_note) marks.push(t('笔记'))
  if (j.has_polish) marks.push(t('精校'))
  if (j.has_interview) marks.push(t('素材'))
  let label = `${parts[0]}（${parts.slice(1).join(' · ')}）`
  if (marks.length) label += ` [${marks.join('/')}]`
  return label
}

/** created_at 为秒级时间戳 */
function formatJobTime(ts: number): string {
  if (!ts) return ''
  const d = new Date(ts * 1000)
  if (Number.isNaN(d.getTime())) return ''
  const p = (n: number) => String(n).padStart(2, '0')
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`
}

/** 任务下拉选项：文件名 + 时长 + 创建时间 + 产物标记，同名多次转写也能区分 */
const jobOptions = computed(() =>
  jobs.value.map((j) => ({
    value: j.id,
    label: jobLabel(j),
  })),
)

function humanDuration(sec: number): string {
  if (!sec) return '—'
  const m = Math.floor(sec / 60)
  const s = Math.round(sec % 60)
  return m > 0 ? t('{p1} 分 {p2} 秒', { p1: m, p2: s }) : t('{p1} 秒', { p1: s })
}

async function loadJobs() {
  if (!jobs.value.length) loadingJobs.value = true
  try {
    jobs.value = await api.replaceJobs()
    CACHE.jobs = jobs.value
    cacheSet('replace', CACHE)
    if (!jobs.value.length) {
      toast.warning(t('还没有已完成的任务，请先转写一个文件'))
      return
    }
    // 保持当前选中项；刷新后优先回到上次看的任务，否则选第一个
    const want = jobId.value || CACHE.jobId || ''
    const target = jobs.value.some((j) => j.id === want) ? want : jobs.value[0].id
    await selectJob(target)
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('读取任务列表失败'))
  } finally {
    loadingJobs.value = false
  }
}

/**
 * 切换/恢复当前任务。
 *
 * 切页回来时当前任务没变，先把上次的正文摆上去，同时安静地重拉一次磁盘版本：
 * 正文没被别处改过就换成新的，改过（精校、撤销、替换动作都会重写正文）就以后端为准。
 * 只有真正换了任务才显示加载态。
 */
async function selectJob(id: string) {
  jobId.value = id
  CACHE.jobId = id
  cacheSet('replace', CACHE)
  previewHtml.value = ''
  previewStat.value = ''
  previewCount.value = 0
  previewIdx.value = 0
  const cached = CACHE.textJobId === id && typeof CACHE.text === 'string' ? CACHE.text : ''
  if (cached) {
    text.value = cached
    loadingText.value = false
  } else {
    loadingText.value = true
  }
  try {
    const fresh = (await api.replaceText(id)).text
    // 用户没在本地动过正文（后端动作会直接改写 text）才替换，避免覆盖刚拿到的结果
    if (!cached || text.value === cached) text.value = fresh
  } catch (e) {
    if (!cached) {
      text.value = ''
      toast.error(e instanceof ApiError ? e.message : t('读取全文失败'))
    }
  } finally {
    loadingText.value = false
  }
  // 转写出口已扫过一遍并落盘，这里直接读报告，不重算
  void loadTermFix(false)
  void loadGlossary()
  void loadGlossaryDict()
  // 精校时已顺带抽过候选，这里直接读落盘结果，不重算
  void loadLatinFix(false)
}

// 正文只要变了就更新缓存：替换、撤销、精校回写都会直接赋 text，
// 一处 watch 兜住全部入口，切页回来看到的永远是最近一版。
watch(text, (v) => {
  if (!jobId.value) return
  CACHE.text = v
  CACHE.textJobId = jobId.value
  cacheSet('replace', CACHE)
})

/** 读词表统计（自定义条目数、来源文件） */
async function loadGlossaryDict() {
  try {
    glDict.value = await api.glossaryList()
  } catch {
    glDict.value = null
  }
}

/** 写词表：canonical 取正确写法，variants 取文中的写法（手改优先）。失败由调用方处理 */
async function upsertGlossary(s: GlossarySample) {
  const canonical = glTargetOf(s)
  const from = glFromOf(s)
  return await api.glossaryAdd({
    canonical,
    variants: from && from !== canonical ? [from] : [],
    tier: 'auto',
    tag: s.tag || 'custom',
    prompt: true,
  })
}

// ── 自定义术语：词表里没有、扫描也没扫出来的，人工补进去 ──
const glCustomOpen = ref(false)
const glCustomCanon = ref('')
const glCustomVars = ref('')
const glCustomBusy = ref(false)
/** 人工补一条术语：正确写法 + 文中写法（可多个，逗号或换行分隔） */
async function addCustomTerm() {
  const canonical = glCustomCanon.value.trim()
  if (!canonical) {
    toast.error(t('先填正确写法，再加词表'))
    return
  }
  const variants = glCustomVars.value
    .split(/[,，、;；\n]/)
    .map((v) => v.trim())
    .filter((v) => v && v !== canonical)
  glCustomBusy.value = true
  try {
    const res = await api.glossaryAdd({
      canonical,
      variants,
      tier: 'auto',
      tag: t('自定义'),
      prompt: true,
    })
    toast.success(
      res.updated
        ? t('已更新词表：{p1}（下次转写生效，提示词名额内即自动改对）', { p1: res.canonical })
        : t('已加入词表：{p1}（下次转写生效，提示词名额内即自动改对）', { p1: res.canonical }),
    )
    glCustomCanon.value = ''
    glCustomVars.value = ''
    await loadGlossaryDict()
    await loadGlossary()
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('加入词表失败'))
  } finally {
    glCustomBusy.value = false
  }
}

/** 术语归一的一组写进词表：统一写法当正确写法，其余形态当变体，下次转写直接改对 */
async function addGroupToDict(g: TermFixGroup) {
  const canonical = (targetOf(g) || '').trim()
  if (!canonical) {
    toast.error(t('先填正确写法，再加词表'))
    return
  }
  if (glDictBusy.value) return
  const variants = (g.surfaces ?? [])
    .map((x) => (x.text || '').trim())
    .filter((t) => t && t !== canonical)
  glDictBusy.value = true
  try {
    const res = await api.glossaryAdd({
      canonical,
      variants,
      tier: 'auto',
      tag: t('归一'),
      prompt: true,
    })
    toast.success(
      res.updated
        ? t('已更新词表：{p1}（下次转写自动统一写法）', { p1: res.canonical })
        : t('已加入词表：{p1}（下次转写自动统一写法）', { p1: res.canonical }),
    )
    await loadGlossaryDict()
    await loadGlossary()
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('加入词表失败'))
  } finally {
    glDictBusy.value = false
  }
}

/** 把这一条加入词表：以后转写直接按标准写法输出，不必每次手点 */
async function addTermToDict(s: GlossarySample) {
  if (glDictBusy.value) return
  // 手改过的按手改写法入词表，可能是先改再 +词表；变体记录「文中的写法」
  const canonical = glTargetOf(s)
  if (!canonical) {
    toast.error(t('先填正确写法，再点 +词表'))
    return
  }
  glDictBusy.value = true
  try {
    const res = await upsertGlossary(s)
    toast.success(
      res.updated
        ? t('已更新词表：{p1}（下次转写生效，当前文本未改）', { p1: res.canonical })
        : t('已加入词表：{p1}（下次转写生效，当前文本未改）', { p1: res.canonical }),
    )
    // 已进词表：从待处理列表里移除，不再重复提示同一术语
    if (!glAdded.value.includes(s.find)) glAdded.value.push(s.find)
    glPicked.value = glPicked.value.filter((k) => k !== s.find)
    delete glEdits.value[s.find]
    if (glEditing.value === s.find) cancelGlEdit()
    await loadGlossaryDict()
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('加入词表失败'))
  } finally {
    glDictBusy.value = false
  }
}

/**
 * 把这一条改到本次文本并同时写入词表：走文本精校页的替换通道立即改写并重建全部格式、落盘，
 * 成功后自动入词表，保证这一条从列表消失后下次转写也自动改对（不再需要手动 +词表）。
 */
const glTextBusy = ref('')

async function applyTermToText(s: GlossarySample) {
  if (!jobId.value || glTextBusy.value) return
  const target = glTargetOf(s)
  const from = glFromOf(s)
  if (!target) {
    toast.error(t('先填正确写法，再点「改本文」'))
    return
  }
  if (!from) {
    toast.error(t('先填文中的写法，再点「改本文」'))
    return
  }
  if (target === from) {
    toast.warning(t('正确写法与文中写法相同，无需修改'))
    return
  }
  glTextBusy.value = s.find
  try {
    const res = await api.replaceApply(jobId.value, [
      { find: from, replace: target, mode: '普通', enabled: true },
    ])
    text.value = res.text
    await syncPreview(res.html)
    previewStat.value = res.message
    if (!res.ok) {
      toast.warning(res.message || t('本次文本未改动：未在文中找到「{p1}」', { p1: from }))
      return
    }
    // 改本文即视为处理完这一条：同步写词表，避免条目消失后再也没法 +词表
    let dictNote = ''
    glDictBusy.value = true
    try {
      const added = await upsertGlossary(s)
      dictNote = added.updated ? t('已更新词表：{p1}', { p1: added.canonical }) : t('已加入词表：{p1}', { p1: added.canonical })
      await loadGlossaryDict()
    } catch (e) {
      toast.error(
        t('{p1}；本文已改，但词表未写入：{p2}，可重新扫描后再 +词表', { p1: res.message, p2: e instanceof ApiError ? e.message : t('未知错误') }),
      )
    } finally {
      glDictBusy.value = false
    }
    if (dictNote) toast.success(t('{p1}；{p2}（当前文本已改，下次转写自动生效）', { p1: res.message, p2: dictNote }))
    // 本文里已没有这个写法：隐藏，避免重复点
    if (!glAdded.value.includes(s.find)) glAdded.value.push(s.find)
    glPicked.value = glPicked.value.filter((k) => k !== s.find)
    delete glEdits.value[s.find]
    if (glEditing.value === s.find) cancelGlEdit()
    await loadGlossary()
    void loadTermFix(true)
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('改动本文失败'))
  } finally {
    glTextBusy.value = ''
  }
}

/** 读取术语变体报告。refresh=true 按当前文本重算（替换之后必须重算） */
async function loadTermFix(refresh = false) {
  if (!jobId.value) return
  tfLoading.value = true
  try {
    const plan = await api.termfixPlan(jobId.value, refresh)
    tfPlan.value = plan
    // 重扫后分组键会变，旧的手改写法不再对应任何一组，直接清掉
    tfOverrides.value = {}
    tfEditingKey.value = ''
    tfDraft.value = ''
    // 默认只勾低风险类别（连写差异、品牌写法），拼写近似交给人工判断
    const auto = plan.auto_kinds ?? []
    tfPicked.value = (plan.groups ?? [])
      .filter((g) => auto.includes(g.kind))
      .map((g) => g.key)
    const changed = (plan.groups ?? []).reduce((n, g) => n + g.changed, 0)
    tfStat.value = plan.groups?.length
      ? t('{p1} 组术语、{p2} 处可统一{p3}', { p1: plan.groups.length, p2: changed, p3: plan.cached ? t('（转写时已扫描）') : '' })
      : t('未发现同一术语的多种写法')
  } catch (e) {
    tfPlan.value = null
    tfStat.value = e instanceof ApiError ? e.message : t('术语扫描失败')
  } finally {
    tfLoading.value = false
  }
}

async function applyTermFix() {
  if (!jobId.value || !tfPicked.value.length) return
  tfBusy.value = true
  try {
    // 只带勾选项上的手改写，未勾选的组不影响本次结果
    const overrides: Record<string, string> = {}
    for (const key of tfPicked.value) {
      const val = (tfOverrides.value[key] || '').trim()
      if (val) overrides[key] = val
    }
    const res = await api.termfixApply(jobId.value, { keys: tfPicked.value, overrides })
    if (!res.ok) {
      toast.error(res.message || t('统一写法失败'))
      return
    }
    const n = Object.values(res.stats ?? {}).reduce((a, b) => a + Number(b || 0), 0)
    if (n > 0) toast.success(t('已统一 {p1} 处写法，全部格式已同步', { p1: n }))
    else toast.info(res.message || t('没有需要改写的写法'))
    if (res.text) text.value = res.text
    previewHtml.value = ''
    previewStat.value = ''
    previewCount.value = 0
    previewIdx.value = 0
    tfOverrides.value = {}
    await loadTermFix(true)
    // 归一改了文本，固化候选里同批误识应同步消失，两个卡片共用一份结果
    await loadGlossary()
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('统一写法失败'))
  } finally {
    tfBusy.value = false
  }
}

/** 词典固化：把「氛围编程 / Pass / Reg」这类误识与音译改回英文原形 */
async function loadGlossary() {
  if (!jobId.value) return
  glLoading.value = true
  try {
    const plan = await api.glossaryPlan(jobId.value)
    glPlan.value = plan
    // 默认只勾「本次未自动固化」的项：已固化的再点一次没有意义
    glPicked.value = (plan.samples ?? [])
      .filter((s) => s.tier !== 'guard' || plan.force_guard)
      .map((s) => s.find)
    glStat.value = plan.message || ''
  } catch (e) {
    glPlan.value = null
    glStat.value = e instanceof ApiError ? e.message : t('词典扫描失败')
  } finally {
    glLoading.value = false
  }
}

/** 读可疑串报告：转写出口已落过盘就直接读，没有才在本机跑候选 */
async function applyGlossary(forceGuard = false) {
  if (!jobId.value) return
  glBusy.value = true
  try {
    const res = await api.glossaryApply(jobId.value, {
      keys: forceGuard ? [] : glPicked.value,
      force_guard: forceGuard,
    })
    if (!res.ok) {
      toast.error(res.message || t('固化失败'))
      return
    }
    toast.success(t('{p1}，全部格式已同步', { p1: res.message }))
    if (res.text) text.value = res.text
    previewHtml.value = ''
    previewStat.value = ''
    previewCount.value = 0
    previewIdx.value = 0
    await loadGlossary()
    // 固化改了文本，归一里同一批多写法组应同步消失，两个卡片共用一份结果
    await loadTermFix(true)
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('固化失败'))
  } finally {
    glBusy.value = false
  }
}

/**
 * 读英文原形校准报告。
 * 默认读精校时顺带抽出的候选（latinfix.json），refresh=true 按当前文本重扫。
 */
async function loadLatinFix(refresh = false) {
  if (!jobId.value) return
  lfLoading.value = true
  try {
    const plan = refresh ? await api.latinfixScan(jobId.value) : await api.latinfixPlan(jobId.value)
    lfPlan.value = plan
    // 重扫后候选名单会变，旧的勾选不再对应任何一条
    lfPicked.value = (plan.candidates ?? []).map((c) => c.find)
    const n = (plan.candidates ?? []).reduce((a, c) => a + Number(c.count || 0), 0)
    lfStat.value = plan.candidates?.length
      ? t('{p1} 条候选、{p2} 处可改{p3}', {
    p1: plan.candidates.length,
    p2: n,
    p3: plan.source ? t('（{p1}）', { p1: plan.source }) : '',
  })
      : plan.message || t('未发现需要校准的英文写法')
  } catch (e) {
    lfPlan.value = null
    lfStat.value = e instanceof ApiError ? e.message : t('校准扫描失败')
  } finally {
    lfLoading.value = false
  }
}

async function applyLatinFix() {
  if (!jobId.value || !lfPicked.value.length) return
  lfBusy.value = true
  try {
    // 只带勾选项，未勾选的候选一律不动
    const picks = lfCands.value
      .filter((c) => lfPicked.value.includes(c.find))
      .map((c) => ({ find: c.find, replace: c.replace }))
    const res = await api.latinfixApply(jobId.value, {
      picks,
      also_glossary: lfAlsoGlossary.value,
      also_original: lfAlsoOriginal.value,
    })
    if (!res.ok) {
      toast.error(res.message || t('校准失败'))
      return
    }
    toast.success(res.message || t('已校准 {p1} 处，精校版已更新', { p1: res.count }))
    // 原文回写失败时后端返回部分成功，提示必须原样放出来，不静默
    if (lfAlsoOriginal.value && res.original && !res.original.ok) {
      toast.warning(res.original.warning || t('原转写原文回写失败，只有精校版已更新'))
    }
    previewHtml.value = ''
    previewStat.value = ''
    previewCount.value = 0
    previewIdx.value = 0
    // 原文被改写时本页正在编辑的全文也跟着变
    if (lfAlsoOriginal.value) {
      try {
        text.value = (await api.replaceText(jobId.value)).text
      } catch {
        // 读失败不影响校准结果本身，重新选任务即可恢复
      }
    }
    await loadLatinFix(false)
    // 精校文本变了，术语归一与固化候选同步重算
    await loadTermFix(true)
    await loadGlossary()
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('校准失败'))
  } finally {
    lfBusy.value = false
  }
}

/** 撤销上次校准：走 replace_service 的单一快照格，撤一次就没了 */
async function undoLatinFix() {
  if (!jobId.value) return
  lfBusy.value = true
  try {
    const res = await api.latinfixUndo(jobId.value)
    if (!res.ok) {
      toast.error(res.message || t('撤销失败'))
      return
    }
    toast.success(res.message || t('已撤销上次校准'))
    previewHtml.value = ''
    previewStat.value = ''
    previewCount.value = 0
    previewIdx.value = 0
    try {
      text.value = (await api.replaceText(jobId.value)).text
    } catch {
      // 同上
    }
    await loadLatinFix(false)
    await loadTermFix(true)
    await loadGlossary()
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('撤销失败'))
  } finally {
    lfBusy.value = false
  }
}

function addRule() {
  rules.value.push({ find: '', replace: '', mode: '普通', enabled: true })
}

function removeRule(i: number) {
  rules.value.splice(i, 1)
  if (!rules.value.length) addRule()
}

/** 预览框里所有命中节点（替换后效果用 del.rp-old，纯高亮用 mark.rp-hit） */
function previewHits(): HTMLElement[] {
  const box = previewBox.value
  if (!box) return []
  return Array.from(box.querySelectorAll<HTMLElement>('.rp-old, mark.rp-hit'))
}

/** 命中节点的可滚动祖先。后端 HTML 里 .rp-hl 自带 max-height/overflow，
 *  只滚外层卡片内容根本不动，所以要从命中节点往上找真正能滚的那个 */
function scrollParent(el: HTMLElement): HTMLElement | null {
  let cur = el.parentElement
  while (cur) {
    const style = getComputedStyle(cur)
    const scrollable = (style.overflowY === 'auto' || style.overflowY === 'scroll')
      && cur.scrollHeight > cur.clientHeight + 2
    if (scrollable) return cur
    cur = cur.parentElement
  }
  return null
}

/** 把第 i 处命中滚到预览框中间。手写滚动量，scrollIntoView 会连带滚动整页；
 *  直接写 scrollTop，不用 behavior:'smooth'——页面在后台/无绘制帧时平滑动画不推进，
 *  表现为点了不动，等下一次重绘才“补跳”。 */
function jumpPreview(i: number) {
  const box = previewBox.value
  const hits = previewHits()
  if (!box || !hits.length) return
  const idx = Math.min(Math.max(i, 0), hits.length - 1)
  previewIdx.value = idx
  const el = hits[idx]
  const scroller = scrollParent(el) ?? box
  const top0 = scroller.getBoundingClientRect().top
  const elTop = el.getBoundingClientRect().top
  const delta = elTop - top0 - scroller.clientHeight / 2 + el.offsetHeight / 2
  scroller.scrollTop = scroller.scrollTop + delta
}

/** 上一处 / 下一处 */
function jumpPreviewStep(step: number) {
  jumpPreview(previewIdx.value + step)
}

/** 卡片本身在页面可视区外时先把它滚进来，否则预览框内部滚到位用户也看不见 */
function revealPreviewCard() {
  const el = (previewCard.value?.$el ?? (previewCard.value as unknown as HTMLElement | null)) || null
  if (!el || typeof el.getBoundingClientRect !== 'function') return
  const r = el.getBoundingClientRect()
  const vh = window.innerHeight || document.documentElement.clientHeight
  if (r.top >= 0 && r.bottom <= vh) return
  el.scrollIntoView({ behavior: 'auto', block: 'nearest' })
}

/** 预览 HTML 换新后重新数命中，并跳到第一处 */
async function syncPreview(html: string) {
  previewHtml.value = html
  previewIdx.value = 0
  await nextTick()
  previewCount.value = previewHits().length
  revealPreviewCard()
  if (previewCount.value) jumpPreview(0)
}

/** 后端只接受有效规则；空行在这里被过滤，不会污染预览 */
async function doPreview() {
  if (!canAct.value) return
  busy.value = 'preview'
  try {
    const res = await api.replacePreview(jobId.value, validRules.value)
    await syncPreview(res.html)
    const parts = [t('将替换 {p1} 处', { p1: res.total_matches }), t('影响 {p1} 段', { p1: res.affected_segments })]
    if (res.invalid_rules.length) parts.push(t('{p1} 条规则被跳过', { p1: res.invalid_rules.length }))
    previewStat.value = parts.join(' · ')
    if (!res.total_matches) toast.warning(t('没有找到匹配内容'))
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('预览失败'))
  } finally {
    busy.value = ''
  }
}

async function applyAll() {
  if (!canAct.value) return
  busy.value = 'all'
  try {
    const res = await api.replaceApply(jobId.value, validRules.value)
    text.value = res.text
    await syncPreview(res.html)
    previewStat.value = res.message
    if (res.ok) toast.success(res.message)
    else toast.warning(res.message)
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('替换失败'))
  } finally {
    busy.value = ''
  }
}

async function applyOne() {
  if (!canAct.value) return
  busy.value = 'one'
  try {
    const res = await api.replaceApplyFirst(jobId.value, validRules.value)
    text.value = res.text
    await syncPreview(res.html)
    previewStat.value = res.message
    if (res.ok) toast.success(res.message)
    else toast.warning(res.message)
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('替换失败'))
  } finally {
    busy.value = ''
  }
}

async function undo() {
  if (!jobId.value) return
  busy.value = 'undo'
  try {
    const res = await api.replaceUndo(jobId.value)
    text.value = res.text
    await syncPreview(res.html)
    previewStat.value = res.message
    if (res.ok) toast.success(res.message)
    else toast.warning(res.message)
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('撤销失败'))
  } finally {
    busy.value = ''
  }
}

/** 在资源管理器中打开该任务的产物目录 */
async function revealFiles() {
  if (!jobId.value) return
  try {
    const res = await api.revealArtifacts(jobId.value)
    toast.success(t('已打开：{p1}', { p1: res.path }))
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('打开文件夹失败'))
  }
}

/**
 * F11 Key 笔记：先把素材导出（复制 / 下载 .md）贴给网页版模型，
 * 也可以填好 OpenAI 兼容接口后在这里直接生成 Markdown 笔记。
 * 生成跑在后端线程里，这里每 1.5 秒轮询 result 拿进度与成品。
 */
const noteCfg = ref<NoteConfig | null>(null)

const noteBase = ref('')
const noteModel = ref('')
const noteKey = ref('')
const noteKeyReady = ref(false)
const noteMat = ref<NoteMaterial | null>(null)
/** 笔记取材来源：转写原文或精校文本，与面试素材同一套口径 */
const noteSource = ref<NoteSource>('original')
/** 只保留「正在做什么」的按钮态；进度与正文由 store 统一持有 */
const noteBusy = ref('')

/**
 * 笔记是后台任务，进度与正文都存在全局 store 里：
 * 切到别的页面再回来、甚至刷新整个窗口，进度接着走、成品照样回显。
 * 这里把它们桥成只读 computed，模板不用改写法。
 */
const noteStore = useNoteStore()
/**
 * 取值直连 store，不套中间 computed。
 * 中间那层 computed 在切任务后不会把失效通知传下来，下游读到的一直是上一个任务的值。
 * 再加一道显式的状态版本号：只靠 reactive 深层属性通知时，切任务后 store 里正文已经
 * 是新任务的，组件读到的还是旧值（0 字）。版本号一改，所有下游 computed 必然失效重算。
 */
const noteS = () => {
  void noteStore.rev
  return noteStore.peek(jobId.value || '')
}
const noteStatus = computed(() => noteS().status)
const notePercent = computed(() => noteS().percent)
const noteStep = computed(() => noteS().step)
const noteError = computed(() => noteS().error)
const noteMarkdown = computed(() => noteS().markdown)
/** Word 版式预览（后端按同一份 Markdown 渲染，元素与 DOCX 一一对应） */
const noteHtml = computed(() => noteS().html)
const notePath = computed(() => noteS().path)
const noteDocxPath = computed(() => noteS().docx)
/** 正在定位的文件类型（docx / md），空串表示空闲 */
const noteRevealBusy = ref<'' | 'docx' | 'md'>('')
/** 删除要二次确认：首次点击先把按钮变成红字，3 秒内再点才真删 */
const noteDelArm = ref(false)
const noteDelBusy = ref(false)
let noteDelTimer: number | undefined

/** 跑着或排队中：此时按钮置灰、空状态不显示 */
const noteRunning = computed(
  () => noteStatus.value === 'running' || noteStatus.value === 'queued',
)
const noteDone = computed(() => !!noteMarkdown.value)
/** 只展示 DOCX 文件名，完整路径太长会把窄列撑开 */
const noteDocxName = computed(() => noteDocxPath.value.split(/[\\/]/).pop() || '')
/** 笔记媒体目录（data/<媒体名>/），重新生成不覆盖，份数叠加 */
const noteDir = computed(() => noteS().dir)
const noteCount = computed(() => noteS().count)
/** 媒体目录名，用于在卡片上显示「存在哪个文件夹」：后端给 dir_name 就直接用 */
// 「存于」取相对数据根的两级串（媒体目录\任务子目录），旧缓存回退媒体名
const noteDirLabel = computed(() => noteS().dirRel || noteS().dirName || '')
/** 词元六位数带千分位才好读；是否有估算由模板加「约」 */
const noteTokenText = computed(() => Number(noteS().tokens || 0).toLocaleString())

/**
 * 精校（F12）：逐段原地清洗，产物落「精校版/」子目录，原转写产物一律不动。
 * 三档：轻度只删纯语气词与结巴重复；标准再加口头禅、无意义寒暄、自我纠正取后者；
 * 强化再合并段内冗余重述、补全断句。试跑只跑前 3 片看效果，不落盘。
 */
const POLISH_LEVELS: { key: PolishLevel; label: string; hint: string }[] = [
  { key: 'light', label: '轻度', hint: '只删纯语气词与结巴重复' },
  { key: 'standard', label: '标准', hint: '再加口头禅、无意义寒暄、自我纠正取后者' },
  { key: 'strong', label: '强化', hint: '再合并段内冗余重述、补全断句' },
]

/** 上次用的档位记在这里：同一门课连着精校几次，不该每次重选 */
const PCACHE = cacheGet<{ level?: PolishLevel }>('polish') ?? {}

/** 页面右侧竖排导航：滚动的是 App 里的 main，不是 window */
function scrollHost(): HTMLElement {
  const main = document.querySelector('main')
  if (main) return main as HTMLElement
  return (document.scrollingElement as HTMLElement) || document.documentElement
}
function scrollToTop() {
  scrollHost().scrollTo({ top: 0, behavior: 'smooth' })
}
function scrollToBottom() {
  const host = scrollHost()
  host.scrollTo({ top: host.scrollHeight, behavior: 'smooth' })
}
/** dir=1 下一页，-1 上一页；留 12% 重叠，翻页时别把内容切断 */
function scrollPage(dir: number) {
  const host = scrollHost()
  host.scrollBy({ top: Math.round(host.clientHeight * 0.88) * dir, behavior: 'smooth' })
}

const polishStore = usePolishStore()
/** 同 noteS：直接取值，别再套一层 computed，否则切任务后卡片内容不跟 */
const polishS = () => polishStore.stateOf(jobId.value || '')
const polishStatus = computed(() => polishS().status)
const polishPercent = computed(() => Math.round(polishS().percent))
const polishStep = computed(() => polishS().step)
const polishError = computed(() => polishS().error)
const polishRunning = computed(
  () => polishStatus.value === 'running' || polishStatus.value === 'queued',
)
const polishDone = computed(() => polishStatus.value === 'done')
const polishDry = computed(() => polishS().dryRun)
const polishRows = computed(() => polishS().rows)
const polishRowsTotal = computed(() => polishS().rowsTotal)
const polishSegmentsTotal = computed(() => polishS().segmentsTotal || polishS().rowsTotal)
const polishFiles = computed(() => polishS().files)
const polishLevel = ref<PolishLevel>(PCACHE.level ?? 'standard')
const polishLevelHint = computed(() =>
  t(POLISH_LEVELS.find((l) => l.key === polishLevel.value)?.hint ?? ''),
)
/** 字数掉了多少：精校只该小幅下降，掉太多说明清洗过头，页面要一眼看得见 */
const polishDelta = computed(() => polishS().charsBefore - polishS().charsAfter)
const polishRatio = computed(() => {
  const before = polishS().charsBefore
  return before ? Math.round((polishS().charsAfter / before) * 1000) / 10 : 0
})
/** 删词取次数前 8 名，多了页面装不下 */
const polishTokenText = computed(() => Number(polishS().tokens || 0).toLocaleString())
const polishWords = computed(() =>
  Object.entries(polishS().removedWords || {})
    .sort((a, b) => b[1] - a[1])
    .slice(0, 8),
)
const polishMoreBusy = ref(false)
const polishDelArm = ref(false)
const polishBusy = computed(() => polishStore.busy)
const polishDelBusy = computed(() => polishStore.deleting)
let polishDelTimer: number | undefined

watch(polishLevel, (v) => cacheSet('polish', { level: v }))

watch(
  () => jobId.value,
  (id) => {
    if (!id) return
    polishResetDelArm()
    void polishStore.hydrate(id)
    polishStore.ensurePolling()
  },
  { immediate: true },
)

// 候选清单是精校顺带产出的：精校一落盘就重读一次，
// 否则页面停在「该任务还没有精校稿」，只能切任务或刷新才看得到候选。
watch(polishStatus, (v) => {
  if (v === 'done' && jobId.value) void loadLatinFix(false)
})

function polishResetDelArm() {
  if (polishDelTimer !== undefined) {
    window.clearTimeout(polishDelTimer)
    polishDelTimer = undefined
  }
  polishDelArm.value = false
}

async function startPolish(dry = false) {
  if (!jobId.value) {
    toast.warning(t('先选一个已转写任务'))
    return
  }
  polishResetDelArm()
  try {
    const res = await polishStore.submit(jobId.value, {
      level: polishLevel.value,
      dry_run: dry,
    })
    if (res.queued) {
      toast.push(t('已排队，前面还有 {p1} 个任务', { p1: Math.max(0, res.position - 1) }))
    } else {
      toast.success(dry ? t('试跑已开始，只跑前 3 片') : t('精校已开始'))
    }
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('精校没能启动'))
  }
}

async function cancelPolish() {
  if (!jobId.value) return
  await polishStore.cancel(jobId.value)
  toast.push(t('已请求停止，正在跑的片段收尾后就停'))
}

async function deletePolish() {
  if (!jobId.value) return
  if (!polishDelArm.value) {
    polishDelArm.value = true
    polishDelTimer = window.setTimeout(() => (polishDelArm.value = false), 3000)
    return
  }
  polishResetDelArm()
  try {
    await polishStore.remove(jobId.value)
    toast.success(t('精校版已删除，原转写产物没动'))
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('删除失败'))
  }
}

async function revealPolish(kind: string) {
  if (!jobId.value) return
  try {
    await api.polishReveal(jobId.value, kind)
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('没找到这份产物'))
  }
}

async function morePolishRows() {
  if (!jobId.value) return
  polishMoreBusy.value = true
  try {
    await polishStore.loadMore(jobId.value)
  } catch {
    toast.error(t('对照行没读出来，稍后再试'))
  } finally {
    polishMoreBusy.value = false
  }
}

function resetNoteDelArm() {
  if (noteDelTimer !== undefined) {
    window.clearTimeout(noteDelTimer)
    noteDelTimer = undefined
  }
  noteDelArm.value = false
}

function downloadText(name: string, text: string) {
  const blob = new Blob([text], { type: 'text/markdown;charset=utf-8' })
  downloadBlob(name, blob)
}

function downloadBlob(name: string, blob: Blob) {
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = name
  a.click()
  window.setTimeout(() => URL.revokeObjectURL(url), 2000)
}

async function loadNoteConfig() {
  try {
    const cfg = await api.noteConfig()
    noteCfg.value = cfg
    if (!noteBase.value) noteBase.value = cfg.base_url
    if (!noteModel.value) noteModel.value = cfg.model
    noteKeyReady.value = cfg.api_key_configured
  } catch {
    /* 配置读取失败不阻塞页面，用户仍可手填 */
  }
}

/** 切换取材来源：已拼装的素材属于上一个来源，直接作废，等下次按需重取 */
function setNoteSource(src: NoteSource) {
  if (noteSource.value === src) return
  noteSource.value = src
  noteMat.value = null
}

async function fetchNoteMaterial(force = false): Promise<NoteMaterial | null> {
  if (!jobId.value) {
    toast.warning(t('先选一个已转写任务'))
    return null
  }
  if (noteMat.value && !force && noteMat.value.source === noteSource.value) return noteMat.value
  noteBusy.value = 'material'
  try {
    const res = await api.noteMaterial(jobId.value, noteSource.value)
    noteMat.value = res
    return res
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('素材导出失败'))
    return null
  } finally {
    noteBusy.value = ''
  }
}

async function exportMaterial() {
  const res = await fetchNoteMaterial()
  if (!res) return
  try {
    await navigator.clipboard.writeText(res.export_text)
    toast.success(t('已复制提示词与素材（{p1} 字，分 {p2} 片），粘给模型即可成篇', { p1: res.chars, p2: res.chunk_count }))
  } catch {
    toast.error(t('复制失败，请改用「下载 .md」'))
  }
}

async function downloadMaterial() {
  const res = await fetchNoteMaterial()
  if (!res) return
  downloadText(t('Key笔记素材_{p1}_{p2}.md', { p1: jobId.value, p2: Date.now() }), res.export_text)
  toast.success(t('素材已下载，可直接上传给模型'))
}

async function saveNoteConfig() {
  noteBusy.value = 'save'
  try {
    const cfg = await api.saveNoteConfig({
      base_url: noteBase.value,
      model: noteModel.value,
      api_key: noteKey.value || undefined,
    })
    noteCfg.value = cfg
    noteKeyReady.value = cfg.api_key_configured
    noteKey.value = ''
    toast.success(cfg.api_key_configured ? t('配置已保存（Key 只存本地 config/llm.json）') : t('配置已保存，Key 尚未填写'))
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('保存配置失败'))
  } finally {
    noteBusy.value = ''
  }
}

async function generateNote() {
  if (!jobId.value) {
    toast.warning(t('先选一个已转写任务'))
    return
  }
  resetNoteDelArm()
  noteBusy.value = 'generate'
  try {
    const res = await noteStore.submit(jobId.value, {
      base_url: noteBase.value,
      model: noteModel.value,
      api_key: noteKey.value || undefined,
      source: noteSource.value,
    })
    noteKey.value = ''
    toast.success(
      res.queued
        ? t('已排队，前面还有 {p1} 个任务在生成', { p1: Math.max(res.position - 1, 0) })
        : t('已开始生成，可切页等待'),
    )
  } catch (e) {
    // 失败原因落在 store 的状态里，页面上直接看得到，不用另开提示位
    const state = noteStore.stateOf(jobId.value)
    state.status = 'error'
    state.error = e instanceof ApiError ? e.message : t('提交生成失败')
  } finally {
    noteBusy.value = ''
  }
}

/** 删除最近一版笔记；若还有更早版本，后端会把上一版提回原位并回显 */
async function deleteNote() {
  if (!jobId.value) return
  if (!noteDelArm.value) {
    noteDelArm.value = true
    noteDelTimer = window.setTimeout(() => {
      noteDelArm.value = false
    }, 3000)
    return
  }
  resetNoteDelArm()
  noteDelBusy.value = true
  try {
    const res = await noteStore.remove(jobId.value)
    if (!res.count) {
      toast.info(t('没有可删除的笔记文件'))
    } else if (res.hasMore) {
      toast.success(t('已删除最近一版，剩余 {p1} 份，已回显上一版', { p1: res.left }))
    } else {
      toast.success(t('已删除该媒体的全部笔记'))
    }
    void loadJobs()
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('删除失败'))
  } finally {
    noteDelBusy.value = false
  }
}

/** 查看笔记文件：笔记生成时 .md 与 .docx 都已落盘，这里不做下载，
 *  直接在资源管理器中定位真实文件，避免「提示成功但不知道存哪」。 */
async function revealNoteFile(kind: 'docx' | 'md') {
  if (!jobId.value) return
  noteRevealBusy.value = kind
  try {
    const res = await api.noteReveal(jobId.value, kind)
    const name = res.path.split(/[\\/]/).pop() || ''
    toast.success(t('已定位文件：{p1}', { p1: name }))
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('打开文件失败'))
  } finally {
    noteRevealBusy.value = ''
  }
}

// ── F13 面试素材：先本地扫命中（零成本），确认窗口合理后才花 token 提炼 ──
/** 取材来源选项：面试素材与 key 笔记共用同一套文案与样式 */
const SOURCE_OPTS: { key: NoteSource; label: string; hint: string }[] = [
  { key: 'original', label: '转写原文', hint: '拿转写原文直接扫' },
  { key: 'polished', label: '精校文本', hint: '用精校后的文本，句子更干净；该任务没精校过会提示' },
]
const IV_SOURCES = SOURCE_OPTS

const ivSource = ref<'original' | 'polished'>('original')
const ivBefore = ref(5)
const ivAfter = ref(5)
const ivRelated = ref(true)
const ivExtra = ref('')
const ivForceFull = ref(false)

const ivScan = ref<InterviewHits | null>(null)
const ivResult = ref<InterviewResult | null>(null)
const ivScanBusy = ref(false)
const ivExtractBusy = ref(false)
const ivOpen = ref<number[]>([])
const ivMergeBusy = ref(false)
const ivRevealBusy = ref('')
const ivLib = ref<InterviewLibrary | null>(null)
const ivLibBusy = ref(false)
const ivRebuildBusy = ref(false)
const ivDelArm = ref(false)
const ivDelBusy = ref(false)
let ivTimer: number | undefined
let ivDelTimer: number | undefined

const ivExtraList = computed(() => ivExtra.value.split(/[,，、\s]+/).filter(Boolean))
const ivStats = computed<Record<string, any>>(() => ivScan.value?.stats ?? {})
const ivHitCount = computed(() => Number(ivStats.value.hit_count ?? 0))
const ivVariantCount = computed(() => Number(ivStats.value.variant_count ?? 0))
const ivCoverage = computed(() => Number(ivStats.value.coverage ?? 0))
const ivChars = computed(() => Number(ivStats.value.chars ?? 0))

/** 片段以扫描结果为准（带原文），提炼完成后仍可对照 */
const ivWindows = computed<InterviewWindow[]>(() =>
  (ivScan.value?.windows?.length
    ? ivScan.value.windows
    : ivResult.value?.windows ?? []) as InterviewWindow[],
)
const ivWindowCount = computed(() => ivWindows.value.length)
const ivCanExtract = computed(() => ivHitCount.value > 0 || ivForceFull.value)

const ivStatus = computed(() => ivResult.value?.status ?? '')
const ivRunning = computed(() => ivStatus.value === 'running' || ivStatus.value === 'queued')
const ivQueued = computed(() => ivStatus.value === 'queued')
const ivDone = computed(() => ivStatus.value === 'done')
const ivPercent = computed(() => Math.round(ivResult.value?.percent ?? 0))
const ivStep = computed(() => ivResult.value?.step ?? '')
const ivError = computed(() => ivResult.value?.error ?? '')
const ivData = computed<InterviewResultData>(() => ivResult.value?.result ?? {})
const ivTips = computed(() => ivData.value.interview_tips ?? [])
const ivMaterials = computed(() => ivData.value.usable_material ?? [])
const ivQuestions = computed(() => ivData.value.likely_questions ?? [])
const ivTerms = computed(() => ivData.value.terms ?? [])
const ivFiles = computed(() => ivResult.value?.files ?? [])
/** 主推文件：优先 Word（docx），没有则退回 Markdown，再没有就开目录 */
const ivMainKind = computed(() => {
  const kinds = (ivFiles.value || []).map(f => f.kind)
  if (kinds.includes('docx')) return 'docx'
  if (kinds.includes('markdown') || kinds.includes('md')) return 'markdown'
  return 'dir'
})
/** 其余文件按钮，避免与主推按钮重复 */
const ivTailFiles = computed(() => (ivFiles.value || []).filter(f => f.kind !== ivMainKind.value))
/** 面试材料媒体目录与累计份数：重新提炼不覆盖，份数叠加 */
// 「存于」取相对数据根的两级串，旧缓存回退媒体名
const ivDirLabel = computed(() => ivResult.value?.dir_rel || ivResult.value?.dir_name || '')
const ivCount = computed(() => Number(ivResult.value?.count ?? 0))
const ivRejected = computed(() => Number(ivResult.value?.rejected ?? 0))
const ivTokenText = computed(() => Number(ivResult.value?.tokens ?? 0).toLocaleString())

/** 成篇按环节/主题分组：顺序与前端的固定枚举一致，未知取值兜到「其他」 */
const IV_STAGES = ['自我介绍', '项目讲述', '追问应对', '反问', '收尾', '通用', '其他']
const IV_TOPICS = ['方法论', '案例', '数据', '行业认知', '工具链', '其他']

function ivGroupBy(rows: any[], key: string, order: string[]) {
  const bucket = new Map<string, any[]>()
  for (const row of rows) {
    const raw = String(row?.[key] ?? '') || t('其他')
    const name = order.includes(raw) ? raw : t('其他')
    if (!bucket.has(name)) bucket.set(name, [])
    bucket.get(name)!.push(row)
  }
  return order.filter((k) => bucket.has(k)).map((k) => ({ label: k, rows: bucket.get(k)! }))
}

const ivTipGroups = computed(() => ivGroupBy(ivTips.value, 'stage', IV_STAGES))
const ivMaterialGroups = computed(() => ivGroupBy(ivMaterials.value, 'topic', IV_TOPICS))
const ivMerged = ref(0)
const ivSourceLabel = computed(
  () => t(IV_SOURCES.find((s) => s.key === ivSource.value)?.label ?? '转写原文'),
)

function ivToggle(index: number) {
  const at = ivOpen.value.indexOf(index)
  if (at >= 0) ivOpen.value.splice(at, 1)
  else ivOpen.value.push(index)
}

function ivStopPoll() {
  if (ivTimer) {
    window.clearInterval(ivTimer)
    ivTimer = undefined
  }
}

async function ivScanHits() {
  if (!jobId.value) {
    toast.warning(t('先选一个已转写任务'))
    return
  }
  ivScanBusy.value = true
  try {
    ivScan.value = await api.interviewHits(jobId.value, {
      source: ivSource.value,
      before: ivBefore.value,
      after: ivAfter.value,
      extra_keywords: ivExtraList.value,
      enable_related: ivRelated.value,
      force_full: ivForceFull.value,
    })
    ivOpen.value = []
    ivMerged.value = 0
    if (!ivHitCount.value && !ivForceFull.value) {
      toast.warning(t('本篇没有检测到面试相关表述'))
    } else {
      toast.success(t('命中 {p1} 处，合并成 {p2} 个片段', { p1: ivHitCount.value, p2: ivWindowCount.value }))
    }
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('扫描失败'))
  } finally {
    ivScanBusy.value = false
  }
}

function ivStartPoll() {
  ivStopPoll()
  ivTimer = window.setInterval(() => void ivRefresh(true), 2000)
}

async function ivRefresh(quiet = false) {
  if (!jobId.value) return
  const LIVE = ['running', 'queued']
  // 只有「本次会话看着它从运行中转成完成」才弹提示。
  // 切到已有素材的任务时状态本来就是 done，弹一次等于谎报刚生成。
  const wasLive = !!ivResult.value && LIVE.includes(ivResult.value.status)
  try {
    const res = await api.interviewResult(jobId.value)
    ivResult.value = res
    if (!LIVE.includes(res.status)) {
      ivStopPoll()
      if (res.status === 'done') {
        if (wasLive) toast.success(t('面试素材已生成（Markdown + DOCX + JSON 已落盘）'))
        await ivLoadLibrary()
      } else if (res.status === 'error' && res.error && (wasLive || !quiet)) {
        toast.error(res.error)
      }
    }
  } catch {
    ivStopPoll()
  }
}

async function ivExtract() {
  if (!jobId.value) return
  if (!ivCanExtract.value) {
    toast.warning(t('先扫描面试片段，确认有命中再提炼'))
    return
  }
  ivExtractBusy.value = true
  try {
    const res = await api.interviewExtract(jobId.value, {
      source: ivSource.value,
      before: ivBefore.value,
      after: ivAfter.value,
      extra_keywords: ivExtraList.value,
      enable_related: ivRelated.value,
      force_full: ivForceFull.value,
    })
    ivMerged.value = 0
    if (res.queued) {
      toast.push(t('已排队，前面还有 {p1} 个任务', { p1: Math.max(0, res.position - 1) }))
    } else {
      toast.success(t('开始提炼，本次送模型 {p1} 字，共 {p2} 批', { p1: res.chars, p2: res.batches }))
    }
    ivStartPoll()
    await ivRefresh(true)
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('提炼没能启动'))
  } finally {
    ivExtractBusy.value = false
  }
}

async function ivCancel() {
  if (!jobId.value) return
  try {
    await api.interviewCancel(jobId.value)
    toast.push(t('已请求中断，当前批次返回后就停'))
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('取消失败'))
  }
}

async function ivReveal(kind = 'md') {
  if (!jobId.value) return
  ivRevealBusy.value = kind
  try {
    const res = await api.interviewReveal(jobId.value, kind)
    const name = res.path.split(/[\\/]/).pop() || ''
    toast.success(t('已定位文件：{p1}', { p1: name }))
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('打开文件失败'))
  } finally {
    ivRevealBusy.value = ''
  }
}

async function ivMerge() {
  if (!jobId.value) return
  ivMergeBusy.value = true
  try {
    const res = await api.interviewMergeLibrary(jobId.value)
    ivMerged.value = res.added
    toast.success(res.added ? t('已并入素材库，新增 {p1} 条', { p1: res.added }) : t('素材库已是最新，没有重复条目'))
    await ivLoadLibrary()
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('合并失败'))
  } finally {
    ivMergeBusy.value = false
  }
}

async function ivLoadLibrary() {
  ivLibBusy.value = true
  try {
    ivLib.value = await api.interviewLibrary()
  } catch {
    ivLib.value = null
  } finally {
    ivLibBusy.value = false
  }
}

function ivResetDelArm() {
  if (ivDelTimer) window.clearTimeout(ivDelTimer)
  ivDelArm.value = false
}

async function ivDelete() {
  if (!jobId.value) return
  if (!ivDelArm.value) {
    ivDelArm.value = true
    ivDelTimer = window.setTimeout(() => (ivDelArm.value = false), 3000)
    return
  }
  ivResetDelArm()
  ivDelBusy.value = true
  try {
    const res = await api.interviewDelete(jobId.value)
    if (res.has_more) {
      // 还有更早的版本：后端已把上一版回落到可读位置，刷新结果即可
      await ivRefresh(true)
      toast.success(t('已删除最近一版，剩余 {p1} 份，已回显上一版', { p1: res.left }))
    } else {
      ivResult.value = null
      ivScan.value = null
      ivOpen.value = []
      toast.success(t('面试材料已删除，原转写与素材库都不动'))
    }
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('删除失败'))
  } finally {
    ivDelBusy.value = false
  }
}

async function ivRebuildLibrary() {
  ivRebuildBusy.value = true
  try {
    const res = await api.interviewRebuildLibrary()
    toast.success(t('已按 {p1} 个任务重建，共 {p2} 条', { p1: res.jobs, p2: res.total }))
    await ivLoadLibrary()
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('重建失败'))
  } finally {
    ivRebuildBusy.value = false
  }
}

watch(jobId, (id) => {
  ivStopPoll()
  ivResetDelArm()
  ivScan.value = null
  ivResult.value = null
  ivOpen.value = []
  ivMerged.value = 0
  ivForceFull.value = false
  if (id) void ivRefresh(true)
})

watch(
  () => ivSource.value,
  () => {
    ivScan.value = null
    ivOpen.value = []
  },
)

watch(jobId, (id) => {
  resetNoteDelArm()
  noteMat.value = null
  // 切任务：把该任务在 store 里的状态刷一次。没生成过就以磁盘上的成品为准，
  // 于是回到页面看到的是真实结果，而不是空框加「还没有生成笔记」。
  if (id) void noteStore.hydrate(id)
})

// 轮询在 store 里跑，完成事件通过它通知：只有当前任务才弹提示
watch(
  () => noteStore.finished,
  (hit) => {
    if (hit && hit.jobId === jobId.value) {
      toast.success(t('笔记已生成（Markdown + DOCX 已落盘）'))
    }
  },
)

onMounted(async () => {
  // 只有任务列表决定下面各块显示什么，需要先拉；其余都不依赖它，一起发出去，
  // 别串成一条长链，否则切页回来等于把整页重新等一遍。
  void loadNoteConfig()
  void ivLoadLibrary()
  await loadJobs()
  if (jobId.value) void noteStore.hydrate(jobId.value)
})

// 轮询是本页私有的，离开页面必须停，避免后台一直发请求
onUnmounted(() => ivStopPoll())
</script>

<template>
  <div>
    <WsPageHeader :title="t('文本精校')" :subtitle="t('改一次，五种格式同步更新')">
      <WsButton size="sm" :loading="loadingJobs" @click="loadJobs()">{{ t('刷新任务') }}</WsButton>
    </WsPageHeader>

    <!-- 任务选择 -->
    <div
      class="mb-4 flex flex-wrap items-center gap-2 rounded-md bg-subtle px-4 py-2 text-meta text-ink-2"
    >
      <span>{{ t('已转写任务') }}</span>
      <WsSearchSelect
        :model-value="jobId"
        :options="jobOptions"
        :placeholder="loadingJobs && !jobs.length ? t('正在读取任务…') : t('选择任务')"
        :empty-text="t('没有匹配的任务')"
        class="min-w-[560px] max-w-[720px]"
        @update:model-value="selectJob($event)"
      />
      <span v-if="currentJob" class="text-ink-3">
        {{ t('{p1} 种格式', { p1: formats.length }) }} · {{ currentJob.formats.join(' / ') }}
      </span>
    </div>

    <!-- 两列并排，卡片按左右交替排列：左一右一、左二右二；窄屏变单列时按同一顺序纵向排下 -->
    <!-- 瀑布流：左右两列各自纵向堆叠，卡片按左右交替分配；窄屏由 .tf-col 的 display:contents 打平成单列，order 恢复阅读顺序 -->
    <div class="flex flex-col items-stretch gap-4 lg:flex-row lg:items-start">
      <div class="tf-col flex w-full min-w-0 flex-col gap-4 lg:flex-1">
          <WsCard
            :title="t('术语归一（统一后本次文本立即生效）')"
            :hint="t('同一术语被写成多种形式时，按出现次数统一；识别不准可点「编辑」改成正确写法；「+词表」把这一组的写法存进词表，和「术语固化」共用同一份词表，下次转写直接改对')"
            class="order-1 min-w-0"
          >
            <div class="flex flex-wrap items-center gap-2">
              <WsButton size="sm" :loading="tfLoading" :disabled="!jobId" @click="loadTermFix(true)">
                {{ t('重新扫描') }}
              </WsButton>
              <WsButton
                size="sm"
                variant="primary"
                :loading="tfBusy"
                :disabled="!tfPicked.length || !jobId"
                @click="applyTermFix()"
              >
                {{ t('统一所选写法（{p1}）', { p1: tfPicked.length }) }}
              </WsButton>
              <span class="text-meta text-ink-3">{{ tfStat }}</span>
            </div>

            <div
              v-if="tfGroups.length"
              class="mt-4 max-h-[240px] space-y-2 overflow-auto border-t border-line pt-4"
            >
              <div
                v-for="g in tfGroups"
                :key="g.key"
                class="flex items-center gap-2 text-meta"
              >
                <input
                  v-model="tfPicked"
                  type="checkbox"
                  :value="g.key"
                  class="h-4 w-4 shrink-0 accent-[var(--ws-accent)]"
                />

                <!-- 编辑态：手工填写这一组的正确写法 -->
                <template v-if="tfEditingKey === g.key">
                  <input
                    v-model="tfDraft"
                    class="ws-focus-ring h-7 min-w-0 flex-1 rounded-md border border-line bg-surface px-2 text-body"
                    :placeholder="t('填正确写法，如 vibe coding')"
                    @keydown.enter.prevent="saveEdit(g)"
                    @keydown.esc.prevent="cancelEdit()"
                  />
                  <WsButton size="sm" variant="primary" @click="saveEdit(g)">{{ t('保存') }}</WsButton>
                  <WsButton size="sm" variant="ghost" @click="cancelEdit()">{{ t('取消') }}</WsButton>
                  <span class="shrink-0 text-meta text-ink-3">
                    {{ t('自动识别：{p1} · 保存后改 {p2} 处', { p1: g.canonical, p2: pendingOf(g) }) }}
                  </span>
                </template>

                <!-- 常态：识别结果 + 编辑入口 -->
                <template v-else>
                  <span class="shrink-0 font-medium text-ink-1">{{ targetOf(g) }}</span>
                  <span
                    v-if="tfOverrides[g.key]"
                    class="shrink-0 rounded-md bg-hover px-2 py-2 text-meta text-ink-2"
                    :title="t('自动识别为「{p1}」', { p1: g.canonical })"
                  >{{ t('已手改') }}</span>
                  <span class="shrink-0 rounded-md bg-hover px-2 py-2 text-meta text-ink-3">{{ kindLabel(g.kind) }}</span>
                  <!-- 变体占剩余宽度且只占一行，超长省略，鼠标悬停看全文；各行结构因此完全一致 -->
                  <span
                    class="min-w-0 flex-1 truncate text-ink-3"
                    :title="g.surfaces.map((x) => `${x.text}×${x.count}`).join(' / ')"
                  >
                    {{ g.surfaces.map((x) => `${x.text}×${x.count}`).join(' / ') }}
                  </span>
                  <span class="shrink-0 text-ink-2">→ {{ t('{p1} 处可统一', { p1: pendingOf(g) }) }}</span>
                  <span class="flex shrink-0 items-center gap-1">
                    <button
                      type="button"
                      class="h-6 rounded-md px-2 text-meta text-accent transition-colors hover:bg-accent-soft"
                      :title="t('自动识别不一定对，点这里改成正确写法')"
                      @click="startEdit(g)"
                    >
                      {{ t('编辑') }}
                    </button>
                    <button
                      v-if="tfOverrides[g.key]"
                      type="button"
                      class="h-6 rounded-md px-2 text-meta text-ink-3 transition-colors hover:bg-hover hover:text-ink-1"
                      :title="t('撤销手改，恢复自动识别的写法')"
                      @click="clearEdit(g)"
                    >
                      {{ t('恢复') }}
                    </button>
                    <button
                      type="button"
                      class="h-6 rounded-md px-2 text-meta text-ink-3 transition-colors hover:bg-hover hover:text-ink-1 disabled:opacity-50"
                      :disabled="glDictBusy"
                      :title="t('把「{p1}」当正确写法、其余写法当变体存进词表（与术语固化共用），下次转写自动统一；本条不动当前文本', { p1: targetOf(g) })"
                      @click="addGroupToDict(g)"
                    >
                      {{ t('+词表') }}
                    </button>
                  </span>
                </template>
              </div>
            </div>
          </WsCard>
          <WsCard :title="t('转写全文')" :hint="t('把需要改的词填到（文本替换）中替换。')" class="order-3 min-w-0">
            <template #actions>
              <WsButton
                size="sm"
                variant="primary"
                :disabled="!jobId"
                :title="t('在全文里搜索，输入即计数，↑↓ 跳到命中位置')"
                @click="openFind()"
              >
                {{ t('搜索') }}
              </WsButton>
            </template>

            <!-- 查找条：输入即出「第n条/共n条」，↑↓ 跳转，× 关闭 -->
            <div
              v-if="findOpen"
              class="mb-2 flex items-center gap-2 rounded-md border border-line bg-surface px-2 py-2"
            >
              <svg
                class="h-4 w-4 shrink-0 text-ink-3"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                stroke-width="2"
              >
                <circle cx="11" cy="11" r="7" />
                <path d="m20 20-3.6-3.6" stroke-linecap="round" />
              </svg>
              <input
                ref="findInput"
                v-model="findTerm"
                :placeholder="t('输入要查找的文字')"
                class="h-6 min-w-0 flex-1 border-0 bg-transparent text-body text-ink-1 outline-none"
                @keydown.enter.prevent="stepFind(1)"
                @keydown.esc.prevent="closeFind()"
              />
              <span class="shrink-0 text-meta tabular-nums text-ink-3">{{ findCountText }}</span>
              <button
                type="button"
                class="flex h-6 w-6 items-center justify-center rounded-md text-ink-3 transition-colors hover:bg-subtle hover:text-ink-1 disabled:opacity-40"
                :title="t('上一个')"
                :disabled="!findTotal"
                @click="stepFind(-1)"
              >
                <svg class="h-4 w-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                  <path d="m6 15 6-6 6 6" stroke-linecap="round" stroke-linejoin="round" />
                </svg>
              </button>
              <button
                type="button"
                class="flex h-6 w-6 items-center justify-center rounded-md text-ink-3 transition-colors hover:bg-subtle hover:text-ink-1 disabled:opacity-40"
                :title="t('下一个')"
                :disabled="!findTotal"
                @click="stepFind(1)"
              >
                <svg class="h-4 w-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                  <path d="m6 9 6 6 6-6" stroke-linecap="round" stroke-linejoin="round" />
                </svg>
              </button>
              <button
                type="button"
                class="flex h-6 w-6 items-center justify-center rounded-md text-ink-3 transition-colors hover:bg-subtle hover:text-ink-1"
                :title="t('关闭搜索')"
                @click="closeFind()"
              >
                <svg class="h-4 w-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                  <path d="M6 6l12 12M18 6L6 18" stroke-linecap="round" />
                </svg>
              </button>
            </div>

            <WsSkeleton v-if="loadingText" :rows="6" :height="26" />
            <WsEmpty
              v-else-if="!jobId"
              :text="t('先选择一个已完成任务')"
              :hint="t('没有任务请先到媒体转写页转一个')"
            />
            <!-- 高亮走 v-html（内容已逐段转义），命中样式在 tokens.css 的 .ws-find-hit -->
            <div
              v-else
              ref="textPanel"
              class="ws-text-panel mt-4 max-h-[420px] overflow-auto border-t border-line pt-4"
              v-html="textHtml"
            />
          </WsCard>
          <WsCard
            ref="previewCard"
            :title="t('预览效果')"
            class="order-5 min-w-0"
            :hint="t('旧词画删除线、新词绿色，直接看出替换结果。')"
          >
            <p v-if="previewStat" class="mb-2 text-meta text-ink-2">{{ previewStat }}</p>
            <!-- 命中导航：预览是全文，命中可能在几万字之后，光给滚动条等于没预览 -->
            <div
              v-if="previewCount"
              class="mb-2 flex flex-wrap items-center gap-2 text-meta text-ink-2"
            >
              <span>{{ t('第 {p1}/{p2} 处', { p1: previewIdx + 1, p2: previewCount }) }}</span>
              <WsButton size="sm" @click="jumpPreviewStep(-1)">{{ t('上一处') }}</WsButton>
              <WsButton size="sm" @click="jumpPreviewStep(1)">{{ t('下一处') }}</WsButton>
            </div>
            <!-- 后端返回自渲染 HTML（已转义原文），样式自带 -->
            <div
              v-if="previewHtml"
              ref="previewBox"
              class="max-h-[360px] overflow-auto rounded-md border border-line"
              v-html="previewHtml"
            />
            <WsEmpty v-else :text="t('填好规则后点「预览效果」')" :hint="t('也可以直接点「全部替换」立即生效')" />

            <div
              v-if="formats.length"
              class="mt-4 flex flex-wrap items-center justify-between gap-2"
            >
              <span class="text-meta text-ink-2">{{ t('已保存为：TXT SRT VTT JSON 详细JSON') }}</span>
              <WsButton size="sm" @click="revealFiles()">{{ t('查看文件') }}</WsButton>
            </div>
          </WsCard>
          <WsCard
            :title="t('Key 笔记')"
            class="order-7 min-w-0"
            :hint="t('两种用法：导出素材贴给网页版模型；或填好 OpenAI 兼容接口，直接在这里生成结构化笔记（同时落盘 Markdown 与 DOCX）。重新生成会另存一份新文件，旧笔记原样保留。')"
          >
            <p
              class="mb-4 rounded-md border border-warning/40 bg-warning-bg px-4 py-2 text-meta leading-relaxed text-warning"
            >
              {{ t('这里的操作会将转写的内容上传到互联网，谨慎使用。') }}
            </p>
            <div class="mb-3 flex flex-wrap items-center gap-3">
              <span class="text-meta text-ink-3">{{ t('基于') }}</span>
              <div
                class="inline-flex items-center gap-1 rounded-md border border-line bg-subtle p-1"
                role="group"
                :aria-label="t('取材来源')"
              >
                <button
                  v-for="src in SOURCE_OPTS"
                  :key="src.key"
                  type="button"
                  class="h-7 rounded-md px-3 text-meta transition-colors disabled:opacity-50"
                  :class="
                    noteSource === src.key
                      ? 'bg-accent font-medium text-ink-inverse'
                      : 'text-ink-3 hover:bg-hover hover:text-ink-1'
                  "
                  :title="t(src.hint)"
                  :disabled="noteRunning"
                  @click="setNoteSource(src.key)"
                >
                  {{ t(src.label) }}
                </button>
              </div>
            </div>

            <div class="flex flex-wrap items-center gap-2">
              <span class="text-meta text-ink-2">
                <template v-if="noteMat">
                  {{ t('{p1} 段 · {p2} 字 · 分 {p3} 片', { p1: noteMat.segments, p2: noteMat.chars, p3: noteMat.chunk_count }) }}
                </template>
                <template v-else>{{ t('素材尚未读取，点「导出素材」按需拼装') }}</template>
              </span>
              <WsButton size="sm" :loading="noteBusy === 'material'" @click="exportMaterial()">
                {{ t('导出素材（复制）') }}
              </WsButton>
              <WsButton size="sm" :loading="noteBusy === 'material'" @click="downloadMaterial()">
                {{ t('下载 .md') }}
              </WsButton>
            </div>

            <div class="mt-4 grid grid-cols-1 gap-4 md:grid-cols-3">
              <WsField :label="t('模型地址')" html-for="note-base">
                <WsInput
                  id="note-base"
                  v-model="noteBase"
                  placeholder="https://api.deepseek.com/v1"
                />
              </WsField>
              <WsField :label="t('模型名')" html-for="note-model">
                <WsInput id="note-model" v-model="noteModel" placeholder="DeepSeek V4.1 flash" />
              </WsField>
              <WsField label="API Key" html-for="note-key" :hint="noteKeyReady ? t('已配置，留空则不修改') : t('尚未配置')">
                <WsInput
                  id="note-key"
                  v-model="noteKey"
                  type="password"
                  autocomplete="off"
                  :placeholder="noteKeyReady ? t('已配置 {p1}', { p1: noteCfg?.api_key_masked ?? '' }) : t('未配置')"
                />
              </WsField>
            </div>

            <div class="mt-4 flex flex-wrap items-center gap-2">
              <WsButton size="sm" :loading="noteBusy === 'save'" @click="saveNoteConfig()">{{ t('保存配置') }}</WsButton>
              <WsButton
                size="sm"
                variant="primary"
                :loading="noteBusy === 'generate'"
                :disabled="!jobId || noteRunning"
                :title="
                  noteDone ? t('重新生成会另存一份新笔记，旧版原样保留') : t('按当前模型配置生成结构化笔记')
                "
                @click="generateNote()"
              >
                {{ noteDone ? t('重新生成') : t('生成笔记') }}
              </WsButton>
              <WsButton
                v-if="noteDone || noteStatus === 'done' || noteStatus === 'error'"
                size="sm"
                :variant="noteDelArm ? 'danger' : 'ghost'"
                :loading="noteDelBusy"
                :disabled="noteRunning"
                :title="t('删除最新一份笔记（Markdown 与 DOCX），更早的版本保留')"
                @click="deleteNote()"
              >
                {{ noteDelArm ? t('确认删除') : t('删除笔记') }}
              </WsButton>
              <span v-if="noteDelArm" class="text-meta text-danger">
                {{ t('再点一次，只删最新一份') }}<template v-if="noteCount > 1">{{ t('，上一份会自动回到卡片上') }}</template>
              </span>
              <span v-if="noteCfg && !noteCfg.prompts.ready" class="text-meta text-danger">
                {{ t('提示词缺失：{p1}', { p1: noteCfg.prompts.dir }) }}
              </span>
            </div>

            <PromptParamsBox
              section="note"
              :title="t('生成偏好')"
              class="mt-3"
              @saved="noteMat = null"
            />

            <div v-if="noteRunning || (notePercent > 0 && !noteDone)" class="mt-4">
              <div class="flex items-center justify-between text-meta text-ink-2">
                <span>{{ noteStep || (noteStatus === 'queued' ? t('排队中') : t('生成中')) }}</span>
                <span>{{ notePercent }}%</span>
              </div>
              <div class="mt-1 h-1.5 overflow-hidden rounded-full bg-subtle">
                <div
                  class="h-full rounded-full bg-accent transition-all"
                  :style="{ width: `${notePercent}%` }"
                ></div>
              </div>
            </div>

            <p v-if="noteError" class="mt-2 text-meta text-danger">{{ noteError }}</p>

            <div v-if="noteHtml" class="mt-4 grid grid-cols-2 gap-3 md:grid-cols-4">
              <div class="rounded-md border border-line px-3 py-2">
                <p class="text-meta text-ink-3">{{ t('文本字数') }}</p>
                <p class="mt-1 text-body font-medium text-ink-1">
                  {{ t('{p1} 字', { p1: noteS().origChars }) }}
                </p>
                <p class="text-meta text-ink-3">
                  {{ t('原文 {p1} 字 · 精校 {p2} 字', { p1: noteS().origChars, p2: noteS().polishedChars }) }}
                </p>
              </div>
              <div class="rounded-md border border-line px-3 py-2">
                <p class="text-meta text-ink-3">{{ t('耗时') }}</p>
                <p class="mt-1 text-body font-medium text-ink-1">
                  {{ noteS().elapsed ? t('{p1} 秒', { p1: Math.round(noteS().elapsed) }) : '—' }}
                </p>
              </div>
              <div class="rounded-md border border-line px-3 py-2">
                <p class="text-meta text-ink-3">{{ t('词元消耗') }}</p>
                <p class="mt-1 text-body font-medium text-ink-1">
                  <template v-if="noteS().tokens">
                    {{ noteS().tokensEstimated
                      ? t('约 {p1} 词元', { p1: noteTokenText })
                      : t('{p1} 词元', { p1: noteTokenText }) }}
                  </template>
                  <template v-else>—</template>
                </p>
              </div>
              <div class="rounded-md border border-line px-3 py-2">
                <p class="text-meta text-ink-3">{{ t('笔记字数') }}</p>
                <p class="mt-1 text-body font-medium text-ink-1">{{ t('{p1} 字', { p1: noteMarkdown.length }) }}</p>
              </div>
            </div>

            <div v-if="noteHtml" class="mt-4">
              <div class="mb-2 flex flex-wrap items-center justify-between gap-2">
                <span class="text-meta text-ink-2">
                  {{ t('共 {p1} 字', { p1: noteMarkdown.length }) }}<template v-if="noteDocxName">
                    · DOCX {{ noteDocxName }}</template><template v-if="noteCount > 1">
                    {{ t('· 第 {p1} 份', { p1: noteCount }) }}</template><template v-if="noteDirLabel">
                    {{ t('· 存于') }} <span :title="noteDir">{{ noteDirLabel }}</span></template>
                </span>
                <div class="flex flex-wrap items-center gap-2">
                  <WsButton
                    size="sm"
                    variant="primary"
                    :loading="noteRevealBusy === 'docx'"
                    @click="revealNoteFile('docx')"
                  >
                    {{ t('查看 DOCX 文件') }}
                  </WsButton>
                  <WsButton
                    size="sm"
                    :loading="noteRevealBusy === 'md'"
                    @click="revealNoteFile('md')"
                  >
                    {{ t('查看 Markdown 文件') }}
                  </WsButton>
                </div>
              </div>
              <!-- 与 DOCX 同源的 Word 版式预览：标题层级、列表、加粗，无 Markdown 标记符 -->
              <div
                class="note-doc max-h-[420px] overflow-auto rounded-md border border-line px-4 py-4"
                v-html="noteHtml"
              />
            </div>
            <WsEmpty
              v-else-if="!noteRunning"
              class="mt-6"
              :text="t('还没有生成笔记')"
              :hint="t('素材可手动贴给网页版模型，也可填好接口后一键生成')"
            />
          </WsCard>
      </div>
      <div class="tf-col flex w-full min-w-0 flex-col gap-4 lg:flex-1">
              <WsCard
                :title="t('术语固化（固化后下次转写时自动生效）')"
                :hint="t('内置词典把形态误识与中文音译改回英文原形（氛围编程→Vibe Coding、Pass→PaaS、Reg→RAG）；「改本文」立即改当前文本并落盘、同时自动写入词表（等同归一，下次转写直接改对）；「+词表」只影响下次转写、不动当前文本；「编辑」改的是前面的文中写法；词表里有但提示词塞不下、转写时没能固化的术语，会一并列在下面交人工确认；没扫到的术语可用「+自定义术语」手工补进词表')"
                class="order-2 min-w-0"
              >
                <div class="flex flex-wrap items-center gap-2">
                  <WsButton size="sm" :loading="glLoading" :disabled="!jobId" @click="loadGlossary()">
                    {{ t('重新扫描') }}
                  </WsButton>
                  <WsButton
                    size="sm"
                    variant="primary"
                    :loading="glBusy"
                    :disabled="!glPicked.length || !jobId"
                    :title="t('按自动识别到的原文形态固化所选术语；手改过写法的条目请用「改本文」或「+词表」')"
                    @click="applyGlossary(false)"
                  >
                    {{ t('固化所选（{p1}）', { p1: glPicked.length }) }}
                  </WsButton>
                  <WsButton
                    size="sm"
                    :loading="glBusy"
                    :disabled="!glSamples.length || !jobId"
                    :title="t('连 reg / pass 这类没有上下文证据的短词一起改，适合整篇都错的音频')"
                    @click="applyGlossary(true)"
                  >
                    {{ t('整篇强制固化') }}
                  </WsButton>
                  <WsButton
                    size="sm"
                    variant="ghost"
                    :disabled="!jobId && !glCustomOpen"
                    :title="t('词表里没有、扫描也没扫出来的术语，在这里手工补进词表，下次转写直接改对')"
                    @click="glCustomOpen = !glCustomOpen"
                  >
                    {{ glCustomOpen ? t('收起自定义') : t('+自定义术语') }}
                  </WsButton>
                  <span class="text-meta text-ink-3">{{ t(glStat) }}</span>
                  <span
                    v-if="glPromptHint"
                    class="text-meta text-ink-3"
                    :title="t('术语提示词只带 {p1} 条（ASR 的提示词窗口很窄，塞多了会挤掉真正要防的音译）', { p1: glPlan?.prompt_used ?? 0 })"
                  >
                    {{ glPromptHint }}
                  </span>
                  <span
                    v-if="glDictHint"
                    class="text-meta text-ink-3"
                    :title="t('词表目录：{p1}', { p1: glDict?.dir ?? '' }) + t('同名 json 放入该目录即可，无需重启')"

                  >
                    {{ glDictHint }}
                  </span>
                </div>

                <!-- 自定义术语：不在词表、也没被扫描命中的，人工补进词表 -->
                <div v-if="glCustomOpen" class="mt-3 rounded-md bg-subtle px-3 py-2">
                  <div class="flex flex-wrap items-end gap-2">
                    <label class="flex flex-col gap-1 text-meta text-ink-3">
                      {{ t('正确写法') }}
                      <input
                        v-model="glCustomCanon"
                        :placeholder="t('如 Vibe Coding')"
                        class="ws-focus-ring h-8 w-[168px] min-w-0 rounded-md border border-line bg-surface px-2 text-body"
                      />
                    </label>
                    <label class="flex flex-col gap-1 text-meta text-ink-3">
                      {{ t('文中写法（可多个，逗号分隔）') }}
                      <input
                        v-model="glCustomVars"
                        :placeholder="t('如 氛围编程, vibe coding')"
                        class="ws-focus-ring h-8 w-[260px] min-w-0 rounded-md border border-line bg-surface px-2 text-body"
                        @keydown.enter.prevent="addCustomTerm()"
                      />
                    </label>
                    <WsButton size="sm" variant="primary" :loading="glCustomBusy" @click="addCustomTerm()">
                      {{ t('加入词表') }}
                    </WsButton>
                  </div>
                  <p class="mt-1 text-meta text-ink-3">
                    {{ t('写进词表的术语下次转写按标准写法输出。') }}
                  </p>
                </div>

                <!-- 已写回词表的自定义映射：可单条撤回 -->
                <div v-if="glCustomRows.length" class="mt-3 rounded-md bg-subtle px-3 py-2">
                  <button
                    type="button"
                    class="text-meta text-accent transition-colors hover:underline"
                    @click="glDictOpen = !glDictOpen"
                  >
                    {{
                      glDictOpen
                        ? t('收起已写回词条（{p1}）', { p1: glCustomRows.length })
                        : t('查看已写回词条（{p1}）', { p1: glCustomRows.length })
                    }}
                  </button>
                  <div v-if="glDictOpen" class="mt-2 max-h-[200px] space-y-1 overflow-auto">
                    <div
                      v-for="row in glCustomRows"
                      :key="glRowKey(row)"
                      class="flex flex-wrap items-center gap-2 text-meta"
                    >
                      <span class="text-ink-1">{{ row.canonical }}</span>
                      <span class="text-ink-3">{{ row.aliases.join(' / ') || '—' }}</span>
                      <span class="rounded-md bg-hover px-2 py-1 text-ink-3">{{ row.domain }}</span>
                      <span
                        class="rounded-md px-2 py-1"
                        :class="
                          row.tier === 'auto' ? 'bg-accent-soft text-accent' : 'bg-hover text-ink-3'
                        "
                        :title="
                          row.tier === 'auto'
                            ? t('累计命中够了，不用上下文证据也会改')
                            : t('要有上下文证据才改，误改风险低')
                        "
                      >
                        {{ row.tier === 'auto' ? t('自动改写') : t('待确认') }}
                      </span>
                      <span class="text-ink-3" :title="t('累计命中次数')">×{{ row.hits }}</span>
                      <span v-if="row.neg" class="text-danger">
                        {{ t('已撤 {p1}', { p1: row.neg }) }}
                      </span>
                      <span v-if="row.disabled" class="rounded-md bg-hover px-2 py-1 text-ink-3">
                        {{ t('已停用') }}
                      </span>
                      <button
                        v-else
                        type="button"
                        class="h-6 rounded-md px-2 text-meta text-danger transition-colors hover:bg-hover disabled:opacity-50"
                        :disabled="Boolean(glRevokeBusy)"
                        :title="
                          t('撤回后这条映射降为待确认（要有上下文证据才改），再撤回一次彻底停用')
                        "
                        @click="revokeGlossaryTerm(row)"
                      >
                        {{
                          glRevokeBusy === glRowKey(row) ? t('撤回中…') : t('撤回')
                        }}
                      </button>
                    </div>
                  </div>
                  <p class="mt-1 text-meta text-ink-3">
                    {{
                      t(
                        '内置条目不能撤回：它们是代码里的固定规则，撤掉会让通用映射一起失效。',
                      )
                    }}
                  </p>
                </div>

                <div
                  v-if="glVisible.length"
                  class="mt-4 max-h-[220px] space-y-2 overflow-auto border-t border-line pt-4"
                >
                  <div
                    v-for="s in glVisible"
                    :key="s.find"
                    class="flex flex-wrap items-center gap-x-2 gap-y-2 text-meta"
                  >
                    <input
                      v-model="glPicked"
                      type="checkbox"
                      :value="s.find"
                      class="h-4 w-4 accent-[var(--ws-accent)]"
                    />

                    <!-- 编辑态：左边是文中的原文形态（可改成自动识别漏掉的写法），右边是正确的英文原形 -->
                    <template v-if="glEditing === s.find">
                      <input
                        v-model="glDraftFrom"
                        class="ws-focus-ring h-8 w-[168px] rounded-md border border-line bg-surface px-2 text-body"
                        :placeholder="t('文中的写法，如 Web holding')"
                        :title="t('自动识别到的原文形态，可改成文中真实存在的写法（如自动识别漏掉的 Web holding）')"
                        @keydown.enter.prevent="saveGlEdit(s)"
                        @keydown.esc.prevent="cancelGlEdit()"
                      />
                      <span class="text-ink-3">→</span>
                      <input
                        v-model="glDraft"
                        class="ws-focus-ring h-8 w-[168px] rounded-md border border-line bg-surface px-2 text-body"
                        :placeholder="t('正确写法，如 Vibe Coding')"
                        @keydown.enter.prevent="saveGlEdit(s)"
                        @keydown.esc.prevent="cancelGlEdit()"
                      />
                      <WsButton size="sm" variant="primary" @click="saveGlEdit(s)">{{ t('保存') }}</WsButton>
                      <WsButton size="sm" variant="ghost" @click="cancelGlEdit()">{{ t('取消') }}</WsButton>
                      <span class="text-meta text-ink-3">
                        {{ t('自动识别：{p1} → {p2} ·「改本文」按左边写法替换本文并自动进词表，「+词表」只把它记成变体', { p1: s.find, p2: s.replace }) }}
                      </span>
                    </template>

                    <!-- 常态：识别结果 + 编辑入口 + 入词表 -->
                    <template v-else>
                      <span class="text-ink-3">{{ glFromOf(s) }}</span>
                      <span class="text-ink-3">→</span>
                      <span class="font-medium text-ink-1">{{ glTargetOf(s) }}</span>
                      <span
                        v-if="glEdits[s.find]"
                        class="rounded-md bg-hover px-2 py-2 text-meta text-ink-2"
                        :title="t('自动识别为「{p1} → {p2}」；「固化所选」仍按自动识别改，手改写法请用「改本文」或「+词表」', { p1: s.find, p2: s.replace })"
                      >
                        {{ t('已手改') }}
                      </span>
                      <span class="rounded-md bg-hover px-2 py-2 text-meta text-ink-3">×{{ s.count }}</span>
                      <span
                        class="rounded-md px-2 py-2 text-meta"
                        :class="
                          s.tier !== 'guard' ? 'bg-accent-soft text-accent' : 'bg-hover text-ink-3'
                        "
                        :title="
                          s.tier === 'guard'
                            ? t('没有上下文证据，需强制固化才改')
                            : t('上下文已确认，可直接固化')
                        "
                      >
                        {{ s.tier === 'guard' ? t('待确认') : t('可固化') }}
                      </span>
                      <span v-if="s.tag" class="text-meta text-ink-3">{{ s.tag }}</span>
                      <button
                        type="button"
                        class="h-6 rounded-md px-2 text-meta text-accent transition-colors hover:bg-accent-soft"
                        :title="t('编辑这一条的「文中的写法 → 正确写法」：自动识别漏掉的形态（如 Web holding）可在这里补齐')"
                        @click="startGlEdit(s)"
                      >
                        {{ t('编辑') }}
                      </button>
                      <button
                        v-if="glEdits[s.find]"
                        type="button"
                        class="h-6 rounded-md px-2 text-meta text-ink-3 transition-colors hover:bg-hover hover:text-ink-1"
                        :title="t('撤销手改，恢复自动识别的写法')"
                        @click="clearGlEdit(s)"
                      >
                        {{ t('恢复') }}
                      </button>
                      <button
                        class="rounded-md border border-[var(--ws-border)] px-2 py-2 text-meta text-ink-3 hover:text-accent disabled:opacity-50"
                        :disabled="Boolean(glTextBusy)"
                        :title="t('把「{p1} → {p2}」立即改到本次文本并落盘（走替换通道），同时自动写入词表，下次转写也自动改对', { p1: glFromOf(s), p2: glTargetOf(s) })"
                        @click="applyTermToText(s)"
                      >
                        {{ glTextBusy === s.find ? t('改动中…') : t('改本文') }}
                      </button>
                      <button
                        class="rounded-md border border-[var(--ws-border)] px-2 py-2 text-meta text-ink-3 hover:text-accent disabled:opacity-50"
                        :disabled="glDictBusy"
                        :title="t('把「{p1} → {p2}」存进词表（左边记为变体），下次转写自动改对；加入后本条从列表移除', { p1: glFromOf(s), p2: glTargetOf(s) })"
                        @click="addTermToDict(s)"
                      >
                        {{ t('+词表') }}
                      </button>
                    </template>
                  </div>
                </div>

                <!-- 全部已进词表：给个明确收尾，避免列表空着像坏了 -->
                <p v-else-if="glSamples.length" class="mt-2 text-meta text-ink-3">
                  {{ t('本次列出的术语都已处理完：点「+词表」的下次转写自动改对，点「改本文」的已写入当前文本并落盘、同时已进词表；重新扫描可看到新出现的术语。') }}
                </p>

              </WsCard>
          <WsCard :title="t('文本替换')" class="order-4 min-w-0">
            <!-- 表头：与规则行同一套栅格，保证列对齐 -->
            <div class="mb-2 grid grid-cols-[1fr_1fr_76px_44px_28px] gap-2 px-2">
              <span class="text-meta font-semibold text-ink-3">{{ t('查找') }}</span>
              <span class="text-meta font-semibold text-ink-3">{{ t('替换为') }}</span>
              <span class="text-meta font-semibold text-ink-3">{{ t('模式') }}</span>
              <span class="text-meta font-semibold text-ink-3">{{ t('启用') }}</span>
              <span />
            </div>

            <!-- 滚动容器四周留 6px：焦点环是向外扩 3px 的 box-shadow，容器贴边就会
                 把上下两侧裁掉，只看得见左右两条竖边。负外边距把这点留白消化掉，
                 列的左右位置与上方表头保持一致。 -->
            <div class="flex max-h-[260px] flex-col gap-2 overflow-y-auto -mx-1.5 px-1.5 py-1.5">
              <div
                v-for="(r, i) in rules"
                :key="i"
                class="grid grid-cols-[1fr_1fr_76px_44px_28px] items-center gap-2"
              >
                <input
                  v-model="r.find"
                  :placeholder="t('查找内容')"
                  class="ws-focus-ring h-8 min-w-0 rounded-md border border-line bg-surface px-2 text-body"
                />
                <input
                  v-model="r.replace"
                  :placeholder="t('留空即删除')"
                  class="ws-focus-ring h-8 min-w-0 rounded-md border border-line bg-surface px-2 text-body"
                />
                <select
                  v-model="r.mode"
                  class="ws-focus-ring h-8 min-w-0 rounded-md border border-line bg-surface px-2 text-body"
                >
                  <option v-for="m in MODES" :key="m" :value="m">{{ t(m) }}</option>
                </select>
                <input
                  v-model="r.enabled"
                  type="checkbox"
                  class="h-4 w-4 justify-self-center accent-[var(--ws-accent)]"
                />
                <button
                  type="button"
                  class="h-7 w-7 rounded-md text-body leading-none text-ink-3 transition-colors hover:bg-danger-bg hover:text-danger"
                  :title="t('删除该行')"
                  @click="removeRule(i)"
                >
                  ×
                </button>
              </div>
            </div>

            <div class="mt-2 flex items-center justify-between">
              <WsButton size="sm" variant="ghost" @click="addRule()">{{ t('+ 添加规则') }}</WsButton>
              <span class="text-meta text-ink-3">{{ t('{p1} 条生效', { p1: validRules.length }) }}</span>
            </div>

            <!-- 动作 -->
            <div class="mt-4 flex flex-wrap gap-2 border-t border-line pt-4">
              <WsButton size="sm" :loading="busy === 'preview'" :disabled="!canAct" @click="doPreview()">
                {{ t('预览效果') }}
              </WsButton>
              <WsButton
                size="sm"
                :loading="busy === 'one'"
                :disabled="!canAct"
                @click="applyOne()"
              >
                {{ t('替换一个') }}
              </WsButton>
              <WsButton
                size="sm"
                variant="primary"
                :loading="busy === 'all'"
                :disabled="!canAct"
                @click="applyAll()"
              >
                {{ t('全部替换') }}
              </WsButton>
              <WsButton
                size="sm"
                variant="ghost"
                :loading="busy === 'undo'"
                :disabled="!jobId || Boolean(busy)"
                @click="undo()"
              >
                {{ t('撤销') }}
              </WsButton>
            </div>
          </WsCard>
          <WsCard
          v-if="noteKeyReady"
            :title="t('自动精校')"
            class="order-6 min-w-0"
            :hint="t('逐段原地清洗口头禅、结巴重复与口水话，段落边界和时间戳一律不动；产物写进任务目录下的「精校版/」，原转写产物不动。')"
          >
            <p
              class="mb-4 rounded-md border border-warning/40 bg-warning-bg px-4 py-2 text-meta leading-relaxed text-warning"
            >
              {{ t('会把转写内容上传到互联网。长课程按 3000 字一片调用模型，建议先「试跑 3 片」看效果。') }}
            </p>

            <div class="flex flex-wrap items-center gap-3">
              <span class="text-meta text-ink-3">{{ t('档位') }}</span>
              <div
                class="inline-flex items-center gap-1 rounded-md border border-line bg-subtle p-1"
                role="group"
                :aria-label="t('精校档位')"
              >
                <button
                  v-for="lv in POLISH_LEVELS"
                  :key="lv.key"
                  type="button"
                  class="h-7 rounded-md px-3 text-meta transition-colors disabled:opacity-50"
                  :class="
                    polishLevel === lv.key
                      ? 'bg-accent font-medium text-ink-inverse'
                      : 'text-ink-3 hover:bg-hover hover:text-ink-1'
                  "
                  :title="t(lv.hint)"
                  :disabled="polishRunning"
                  @click="polishLevel = lv.key"
                >
                  {{ t(lv.label) }}
                </button>
              </div>
              <span class="text-meta text-ink-3">{{ polishLevelHint }}</span>
            </div>

            <PromptParamsBox section="polish" :title="t('精校偏好')" />

            <!-- 英文原形校准：只把说成英文却写成汉字音近字的术语改回英文原形，本来就说中文的词不动 -->
            <div class="mt-4 rounded-md border border-line px-4 py-3">
              <div class="flex flex-wrap items-center gap-2">
                <span class="text-body font-medium text-ink-1">{{ t('英文原形校准') }}</span>
                <span class="text-meta text-ink-3">{{ lfStat }}</span>
                <span class="flex-1"></span>
                <WsButton
                  size="sm"
                  :loading="lfLoading"
                  :disabled="!jobId || lfLoading"
                  :title="t('按精校产物重扫一遍候选；精校未完成时不可重扫')"
                  @click="loadLatinFix(true)"
                >
                  {{ t('重新扫描') }}
                </WsButton>
                <WsButton
                  size="sm"
                  variant="primary"
                  :loading="lfBusy"
                  :disabled="!jobId || !lfPicked.length"
                  @click="applyLatinFix()"
                >
                  {{ t('校准所选（{p1}）', { p1: lfPicked.length }) }}
                </WsButton>
                <WsButton
                  v-if="lfPlan?.undoable"
                  size="sm"
                  variant="ghost"
                  :loading="lfBusy"
                  :disabled="!jobId"
                  :title="t('退回上一次快照，只保留一次撤销机会')"
                  @click="undoLatinFix()"
                >
                  {{ t('撤销上次校准') }}
                </WsButton>
              </div>

              <p class="mt-2 text-meta text-ink-3">
                {{ t('只把语音里说的是英文、却被写成汉字音近字的术语改回英文原形，例如「方身括领」改回 Function Calling。本来就说中文的词一律不动，像「工作流」不会改成 workflow，「大模型」「竞品」也不会被配上英文，人名、地名、公司名同样不动。候选来自精校产物，识别不准的逐条取消即可。') }}
              </p>

              <div v-if="lfCands.length" class="mt-3 max-h-[200px] space-y-2 overflow-auto">
                <label
                  v-for="c in lfCands"
                  :key="c.find"
                  class="flex items-center gap-2 text-meta"
                >
                  <input
                    v-model="lfPicked"
                    type="checkbox"
                    :value="c.find"
                    class="h-4 w-4 shrink-0 accent-[var(--ws-accent)]"
                  />
                  <span class="shrink-0 font-medium text-ink-1">{{ c.find }}</span>
                  <span class="shrink-0 text-ink-3">→</span>
                  <span class="shrink-0 text-ink-1">{{ c.replace }}</span>
                  <span class="shrink-0 rounded-md bg-hover px-2 py-0.5 text-meta text-ink-3">
                    {{ c.kind }}
                  </span>
                  <span
                    class="min-w-0 flex-1 truncate text-ink-3"
                    :title="c.contexts.join(' / ')"
                  >
                    {{ c.contexts.join(' / ') }}
                  </span>
                  <span class="shrink-0 text-ink-2">{{ t('{p1} 处', { p1: c.count }) }}</span>
                </label>
              </div>
              <p v-else-if="!lfLoading" class="mt-3 text-meta text-ink-3">
                {{ lfPlan?.message ? t(lfPlan.message) : t('暂无候选，点「重新扫描」按当前文本找一遍') }}
              </p>

              <div class="mt-3 flex flex-wrap items-center gap-4 text-meta text-ink-2">
                <label class="flex items-center gap-2">
                  <input
                    v-model="lfAlsoGlossary"
                    type="checkbox"
                    class="h-4 w-4 accent-[var(--ws-accent)]"
                  />
                  {{ t('同时固化到词表') }}
                </label>
                <label class="flex items-center gap-2">
                  <input
                    v-model="lfAlsoOriginal"
                    type="checkbox"
                    class="h-4 w-4 accent-[var(--ws-accent)]"
                  />
                  {{ t('同时改写原转写原文') }}
                </label>
              </div>
            </div>

            <div class="mt-4 flex flex-wrap items-center gap-2">
              <WsButton
                size="sm"
                :loading="polishBusy"
                :disabled="!jobId || polishRunning"
                :title="t('只跑前 3 片，不落盘，用来先看效果')"
                @click="startPolish(true)"
              >
                {{ t('试跑 3 片') }}
              </WsButton>
              <WsButton
                size="sm"
                variant="primary"
                :loading="polishBusy"
                :disabled="!jobId || polishRunning"
                :title="polishDone ? t('重新精校会覆盖同名的精校版文件') : t('按当前档位精校全文并落盘')"
                @click="startPolish(false)"
              >
                {{ polishDone ? t('重新精校') : t('开始精校') }}
              </WsButton>
              <WsButton v-if="polishRunning" size="sm" @click="cancelPolish()">{{ t('停止') }}</WsButton>
              <WsButton
                v-if="polishDone || polishStatus === 'error'"
                size="sm"
                :variant="polishDelArm ? 'danger' : 'ghost'"
                :loading="polishDelBusy"
                :disabled="polishRunning"
                :title="t('删除精校版产物与记录，原转写产物不动')"
                @click="deletePolish()"
              >
                {{ polishDelArm ? t('确认删除') : t('删除精校版') }}
              </WsButton>
              <span v-if="polishDelArm" class="text-meta text-danger">
                {{ t('再点一次，精校版产物一起删除') }}
              </span>
              <WsPill v-if="polishStatus === 'queued'" kind="info" :text="t('排队中')" />
              <WsPill v-else-if="polishRunning" kind="accent" :text="`${polishPercent}%`" />
              <WsPill v-else-if="polishDone && polishDry" kind="muted" :text="t('试跑（未落盘）')" />
              <WsPill v-else-if="polishDone" kind="success" :text="polishS().levelLabel || t('已完成')" />
              <WsPill v-else-if="polishStatus === 'error'" kind="danger" :text="t('失败')" />
            </div>

            <div v-if="polishRunning" class="mt-4">
              <div class="flex items-center justify-between text-meta text-ink-2">
                <span>{{ polishStep || (polishStatus === 'queued' ? t('排队中') : t('精校中')) }}</span>
                <span>{{ polishPercent }}%</span>
              </div>
              <div class="mt-1 h-1.5 overflow-hidden rounded-full bg-subtle">
                <div
                  class="h-full rounded-full bg-accent transition-all"
                  :style="{ width: `${polishPercent}%` }"
                ></div>
              </div>
            </div>

            <p v-if="polishError" class="mt-2 text-meta text-danger">{{ polishError }}</p>

            <template v-if="polishDone">
              <div class="mt-4 grid grid-cols-2 gap-3 md:grid-cols-5">
                <div class="rounded-md border border-line px-3 py-2">
                  <p class="text-meta text-ink-3">{{ t('字数') }}</p>
                  <p class="mt-1 text-body font-medium text-ink-1">
                    {{ t('{p1} 降到 {p2}', { p1: polishS().charsBefore, p2: polishS().charsAfter }) }}
                  </p>
                  <p class="text-meta text-ink-3">{{ t('少 {p1} 字 · 留 {p2}%', { p1: polishDelta, p2: polishRatio }) }}</p>
                </div>
                <div class="rounded-md border border-line px-3 py-2">
                  <p class="text-meta text-ink-3">{{ t('删词') }}</p>
                  <p class="mt-1 text-body font-medium text-ink-1">{{ t('{p1} 处', { p1: polishS().removed }) }}</p>
                  <p class="text-meta text-ink-3">
                    {{ t('{p1} 种', { p1: Object.keys(polishS().removedWords || {}).length }) }}
                  </p>
                </div>
                <div class="rounded-md border border-line px-3 py-2">
                  <p class="text-meta text-ink-3">{{ t('已修改') }}</p>
                  <p
                    class="mt-1 text-body font-medium"
                    :class="polishS().changed ? 'text-success' : 'text-ink-1'"
                  >
                    {{ t('{p1} 段', { p1: polishS().changed }) }}
                  </p>
                  <p class="text-meta text-ink-3">
                    {{ t('保留原文 {p1} 段 · 共 {p2} 片', { p1: polishS().fallback, p2: polishS().chunks }) }}
                  </p>
                </div>
                <div class="rounded-md border border-line px-3 py-2">
                  <p class="text-meta text-ink-3">{{ t('耗时') }}</p>
                  <p class="mt-1 text-body font-medium text-ink-1">
                    {{ polishS().elapsed ? t('{p1} 秒', { p1: Math.round(polishS().elapsed) }) : '—' }}
                  </p>
                  <p class="truncate text-meta text-ink-3" :title="polishS().model">
                    {{ polishS().model || t('未记录模型') }}
                  </p>
                </div>
                <div class="rounded-md border border-line px-3 py-2">
                  <p class="text-meta text-ink-3">{{ t('词元消耗') }}</p>
                  <p class="mt-1 text-body font-medium text-ink-1">
                    <template v-if="polishS().tokens">
                      {{ polishS().tokensEstimated
                        ? t('约 {p1} 词元', { p1: polishTokenText })
                        : t('{p1} 词元', { p1: polishTokenText }) }}
                    </template>
                    <template v-else>—</template>
                  </p>
                </div>
              </div>

              <p
                v-if="polishS().changed > 0 || polishS().fallback > 0"
                class="mt-2 text-meta text-ink-2"
              >
                {{ t('有 {p1} 段被修改，{p2} 段保留了原文。', { p1: polishS().changed, p2: polishS().fallback }) }}
                <span v-if="polishS().suspicious > 0" class="text-ink-3">
                  {{ t('（其中 {p1} 段数字或英文写法跟原文对不上，改完仍需人工看一眼）', { p1: polishS().suspicious }) }}
                </span>
              </p>

              <div v-if="polishWords.length" class="mt-2 flex flex-wrap items-center gap-1">
                <span class="text-meta text-ink-3">{{ t('删掉的词') }}</span>
                <span
                  v-for="pair in polishWords"
                  :key="pair[0]"
                  class="rounded bg-subtle px-2 py-0.5 text-meta text-ink-2"
                >
                  {{ pair[0] }} ×{{ pair[1] }}
                </span>
              </div>

              <div v-if="polishFiles.length" class="mt-4">
                <div class="mb-2 flex flex-wrap items-center justify-between gap-2">
                  <span class="text-meta text-ink-2">{{ t('{p1} 个产物', { p1: polishFiles.length }) }}</span>
                  <div class="flex flex-wrap items-center gap-2">
                    <WsButton size="sm" @click="revealPolish('md')">{{ t('查看 Markdown') }}</WsButton>
                    <WsButton size="sm" @click="revealPolish('srt')">{{ t('查看 SRT') }}</WsButton>
                    <WsButton size="sm" @click="revealPolish('dir')">{{ t('打开文件夹') }}</WsButton>
                  </div>
                </div>
                <ul class="flex flex-wrap gap-1">
                  <li
                    v-for="f in polishFiles"
                    :key="f.path"
                    class="rounded bg-subtle px-2 py-0.5 text-meta text-ink-2"
                  >
                    {{ f.name }}
                  </li>
                </ul>
              </div>

              <div v-if="polishRows.length" class="mt-4">
                <div class="mb-2 flex flex-wrap items-center justify-between gap-2">
                  <span class="text-meta text-ink-2">
                    {{ t('前后对照 · 共 {p1} 段，其中 {p2} 段改了', { p1: polishSegmentsTotal, p2: polishRowsTotal }) }}
                    <span v-if="polishRows.length < polishRowsTotal" class="text-ink-3">
                      {{ t('（已列出 {p1} 段）', { p1: polishRows.length }) }}
                    </span>
                  </span>
                  <WsButton
                    v-if="polishRows.length < polishRowsTotal"
                    size="sm"
                    :loading="polishMoreBusy"
                    @click="morePolishRows()"
                  >
                    {{ t('加载更多') }}
                  </WsButton>
                </div>
                <div class="max-h-[420px] overflow-auto rounded-md border border-line">
                  <div
                    v-for="r in polishRows"
                    :key="r.pid"
                    class="border-b border-line px-3 py-2 last:border-0"
                  >
                    <div class="flex flex-wrap items-center gap-2">
                      <span class="text-meta text-ink-3">#{{ r.pid }}</span>
                      <span v-if="r.fallback" class="text-meta text-warning">{{ t('保留原文') }}</span>
                      <span v-else-if="!r.changed" class="text-meta text-ink-3">{{ t('未改') }}</span>
                      <span
                        v-else
                        class="rounded bg-subtle px-1.5 py-0.5 text-meta text-ink-2"
                      >
                        {{ t('{p1} 句改动', { p1: (r.diffs || []).length }) }}
                      </span>
                    </div>
                    <div v-if="(r.diffs || []).length" class="mt-1 flex flex-col gap-1">
                      <p
                        v-for="(d, i) in r.diffs"
                        :key="i"
                        class="text-meta leading-relaxed"
                      >
                        <span v-if="d.before" class="text-ink-3 line-through">{{ d.before }}</span>
                        <span v-if="d.before && d.after" class="mx-1.5 text-ink-3">→</span>
                        <span v-if="d.after" class="text-body text-ink-1">{{ d.after }}</span>
                        <span v-else class="ml-1.5 text-ink-3">{{ t('整句删除') }}</span>
                      </p>
                    </div>
                    <p v-else class="mt-1 text-meta leading-relaxed text-ink-3">{{ r.before }}</p>
                  </div>
                </div>
              </div>
              <p v-else class="mt-4 text-meta text-ink-3">
                {{ t('这一段没改动：模型输出的内容与原文一致，或整段校验没过、已回退原文。') }}
              </p>
            </template>
            <WsEmpty
              v-else-if="!polishRunning"
              class="mt-6"
              :text="t('还没有精校过')"
              :hint="t('先用「试跑 3 片」看效果，满意再跑全文')"
            />
          </WsCard>
          <WsCard
          v-if="noteKeyReady"
            :title="t('面试素材')"
            class="order-8 min-w-0"
            :hint="t('第一步只在本地扫「面试」相关段落并展开成窗口，不花 token；确认片段合理后再提炼技巧、素材、预判问题与术语。产物与精校版同级落盘，原转写不动。')"
          >
            <p
              class="mb-4 rounded-md border border-warning/40 bg-warning-bg px-4 py-2 text-meta leading-relaxed text-warning"
            >
              {{ t('提炼会把所选片段上传到互联网。窗口外的内容不发请求，模型越窗返回的条目会被直接丢弃。') }}
            </p>

            <!-- 第一步：参数 + 扫描 -->
            <div class="flex flex-wrap items-center gap-3">
              <span class="text-meta text-ink-3">{{ t('基于') }}</span>
              <div
                class="inline-flex items-center gap-1 rounded-md border border-line bg-subtle p-1"
                role="group"
                :aria-label="t('取材来源')"
              >
                <button
                  v-for="src in IV_SOURCES"
                  :key="src.key"
                  type="button"
                  class="h-7 rounded-md px-3 text-meta transition-colors disabled:opacity-50"
                  :class="
                    ivSource === src.key
                      ? 'bg-accent font-medium text-ink-inverse'
                      : 'text-ink-3 hover:bg-hover hover:text-ink-1'
                  "
                  :title="t(src.hint)"
                  :disabled="ivScanBusy || ivRunning"
                  @click="ivSource = src.key as 'original' | 'polished'"
                >
                  {{ t(src.label) }}
                </button>
              </div>

              <span class="text-meta text-ink-3">{{ t('窗口前后') }}</span>
              <select
                v-model.number="ivBefore"
                class="h-8 rounded-md border border-line bg-surface px-2 text-meta text-ink-1"
                :disabled="ivScanBusy || ivRunning"
                :aria-label="t('命中点前扩段数')"
              >
                <option v-for="n in 8" :key="n" :value="n">{{ n }}</option>
              </select>
              <span class="text-meta text-ink-3">+</span>
              <select
                v-model.number="ivAfter"
                class="h-8 rounded-md border border-line bg-surface px-2 text-meta text-ink-1"
                :disabled="ivScanBusy || ivRunning"
                :aria-label="t('命中点后扩段数')"
              >
                <option v-for="n in 8" :key="n" :value="n">{{ n }}</option>
              </select>
              <span class="text-meta text-ink-3">{{ t('段') }}</span>

              <button
                type="button"
                class="h-7 rounded-md border px-3 text-meta transition-colors"
                :class="
                  ivRelated
                    ? 'border-accent bg-accent-soft text-accent'
                    : 'border-line text-ink-3 hover:bg-hover hover:text-ink-1'
                "
                :title="t('校招、简历、笔试、群面、offer、自我介绍、反问等与面试同语境的词，关掉只认「面试」本身')"
                :disabled="ivScanBusy || ivRunning"
                @click="ivRelated = !ivRelated"
              >
                {{ t('强相关词 {p1}', { p1: ivRelated ? t('开') : t('关') }) }}
              </button>
            </div>

            <div class="mt-3 flex flex-wrap items-center gap-2">
              <div class="min-w-56 flex-1 sm:max-w-md">
                <WsInput
                  v-model="ivExtra"
                  :title="ivExtra || t('额外关键词，逗号或空格分隔')"
                  :placeholder="t('额外关键词，逗号或空格分隔')"
                  :disabled="ivScanBusy || ivRunning"
                />
              </div>
              <button
                type="button"
                class="h-7 rounded-md border px-3 text-meta transition-colors"
                :class="
                  ivForceFull
                    ? 'border-warning bg-warning-bg text-warning'
                    : 'border-line text-ink-3 hover:bg-hover hover:text-ink-1'
                "
                :title="t('零命中时的兜底：按全篇送模型，成本更高、结果可能不聚焦')"
                :disabled="ivScanBusy || ivRunning || ivHitCount > 0"
                @click="ivForceFull = !ivForceFull"
              >
                {{ t('强制全篇 {p1}', { p1: ivForceFull ? t('开') : t('关') }) }}
              </button>
              <WsButton
                size="sm"
                :loading="ivScanBusy"
                :disabled="!jobId || ivRunning"
                :title="t('只在本地扫，不发模型请求')"
                @click="ivScanHits()"
              >
                {{ t('扫描面试片段') }}
              </WsButton>
              <WsPill v-if="ivScan" kind="muted" :text="t('命中 {p1} 处', { p1: ivHitCount })" />
              <WsPill v-if="ivScan" kind="muted" :text="t('片段 {p1} 个', { p1: ivWindowCount })" />
              <WsPill
                v-if="ivScan"
                :kind="ivCoverage > 0 ? 'info' : 'muted'"
                :text="t('覆盖 {p1}% 段', { p1: ivCoverage })"
              />
              <WsPill v-if="ivVariantCount > 0" kind="warning" :text="t('纠回变体 {p1} 处', { p1: ivVariantCount })" />
            </div>

            <PromptParamsBox section="interview" :title="t('素材偏好')" />

            <!-- 命中摘要 + 片段清单 -->
            <template v-if="ivScan && (ivHitCount > 0 || ivForceFull)">
              <div class="mt-4 grid grid-cols-2 gap-3 md:grid-cols-4">
                <div class="rounded-md border border-line px-3 py-2">
                  <p class="text-meta text-ink-3">{{ t('命中 / 片段') }}</p>
                  <p class="mt-1 text-body font-medium text-ink-1">
                    {{ t('{p1} 处 → {p2} 段', { p1: ivHitCount, p2: ivWindowCount }) }}
                  </p>
                  <p class="text-meta text-ink-3">{{ t('噪声词已排除 {p1} 处', { p1: ivStats.noise_dropped ?? 0 }) }}</p>
                </div>
                <div class="rounded-md border border-line px-3 py-2">
                  <p class="text-meta text-ink-3">{{ t('覆盖率') }}</p>
                  <p class="mt-1 text-body font-medium text-ink-1">{{ ivCoverage }}%</p>
                  <p class="text-meta text-ink-3">
                    {{ t('共 {p1} 段，覆盖 {p2} 段', { p1: ivStats.total_segments ?? '?', p2: ivStats.covered_segments ?? '?' }) }}
                  </p>
                </div>
                <div class="rounded-md border border-line px-3 py-2">
                  <p class="text-meta text-ink-3">{{ t('送模型字数') }}</p>
                  <p class="mt-1 text-body font-medium text-ink-1">{{ t('{p1} 字', { p1: ivChars }) }}</p>
                  <p class="text-meta text-ink-3">{{ t('单批上限 1.5 万字，超出自动分批串行') }}</p>
                </div>
                <div class="rounded-md border border-line px-3 py-2">
                  <p class="text-meta text-ink-3">{{ t('取材来源') }}</p>
                  <p class="mt-1 text-body font-medium text-ink-1">{{ ivSourceLabel }}</p>
                  <p class="text-meta text-ink-3">{{ t('转写原文始终不受影响') }}</p>
                </div>
              </div>

              <div class="mt-4">
                <div class="mb-2 flex flex-wrap items-center justify-between gap-2">
                  <span class="text-meta text-ink-2">
                    {{ t('片段清单（点开看原文，只读，不发请求）') }}
                  </span>
                  <span class="text-meta text-ink-3">{{ t('相邻片段间隔不超过 3 段即合并') }}</span>
                </div>
                <div class="max-h-[360px] overflow-auto rounded-md border border-line">
                  <div
                    v-for="w in ivWindows"
                    :key="w.index"
                    class="border-b border-line last:border-0"
                  >
                    <button
                      type="button"
                      class="flex w-full flex-wrap items-center gap-2 px-3 py-2 text-left transition-colors hover:bg-hover"
                      @click="ivToggle(w.index)"
                    >
                      <span class="text-meta text-ink-3">#{{ w.index }}</span>
                      <span class="text-body text-ink-1">{{ w.time }}</span>
                      <span class="text-meta text-ink-3">
                        P{{ w.pid_start }}–{{ w.pid_end }} · {{ t('{p1} 字', { p1: w.chars }) }}
                      </span>
                      <span
                        v-for="kw in w.keywords"
                        :key="kw"
                        class="rounded bg-accent-soft px-1.5 py-0.5 text-meta text-accent"
                      >
                        {{ kw }}
                      </span>
                      <span class="ml-auto text-meta text-ink-3">
                        {{ ivOpen.includes(w.index) ? t('收起') : t('展开') }}
                      </span>
                    </button>
                    <div v-if="ivOpen.includes(w.index)" class="border-t border-line px-3 py-2">
                      <p
                        v-for="sg in w.segments"
                        :key="sg.pid"
                        class="mt-1 text-meta leading-relaxed text-ink-2 first:mt-0"
                      >
                        <span class="mr-2 text-ink-3">[{{ sg.pid }}][{{ sg.time }}]</span>{{ sg.text }}
                      </p>
                    </div>
                  </div>
                </div>
              </div>
            </template>

            <!-- 零命中：只给提示与换词表，不出「提炼素材」按钮 -->
            <WsEmpty
              v-else-if="ivScan && !ivRunning"
              class="mt-6"
              :text="t('本篇没有检测到面试相关表述')"
              :hint="t('可改上面的额外关键词再扫，或勾「强制全篇」按全篇提炼（成本更高、结果可能不聚焦）')"
            />

            <!-- 第二步：提炼 -->
            <div v-if="ivScan" class="mt-4 flex flex-wrap items-center gap-2">
              <WsButton
                v-if="ivCanExtract"
                size="sm"
                variant="primary"
                :loading="ivExtractBusy"
                :disabled="!jobId || ivRunning"
                :title="t('送模型约 {p1} 字，窗口外内容不发', { p1: ivChars })"
                @click="ivExtract()"
              >
                {{ ivDone ? t('重新提炼') : t('提炼素材（送 {p1} 字）', { p1: ivChars }) }}
              </WsButton>
              <WsButton v-if="ivRunning" size="sm" @click="ivCancel()">{{ t('中断') }}</WsButton>
              <WsButton
                v-if="ivDone || ivStatus === 'error'"
                size="sm"
                :variant="ivDelArm ? 'danger' : 'ghost'"
                :loading="ivDelBusy"
                :disabled="ivRunning"
                :title="t('删除最新一份面试材料，更早的版本保留；原转写与素材库不动')"
                @click="ivDelete()"
              >
                {{ ivDelArm ? t('确认删除') : t('删除面试材料') }}
              </WsButton>
              <span v-if="ivDelArm" class="text-meta text-danger">
                {{ t('再点一次，只删最新一份') }}<template v-if="ivCount > 1">{{ t('，上一份会自动回到卡片上') }}</template>
              </span>
              <WsPill v-if="ivQueued" kind="info" :text="t('排队中')" />
              <WsPill v-else-if="ivRunning" kind="accent" :text="`${ivPercent}%`" />
              <WsPill v-else-if="ivDone" kind="success" :text="t('已生成')" />
              <WsPill v-else-if="ivStatus === 'error'" kind="danger" :text="t('失败')" />
              <span v-if="ivDone" class="text-meta text-ink-3">
                {{ t('用时 {p1}s · 模型 {p2}', { p1: ivResult?.elapsed ?? 0, p2: ivResult?.model || '—' }) }}<template
                  v-if="ivCount > 1"
                > {{ t('· 第 {p1} 份', { p1: ivCount }) }}</template><template v-if="ivDirLabel">
                  {{ t('· 存于') }} <span :title="ivResult?.dir || ''">{{ ivDirLabel }}</span></template>
              </span>
            </div>

            <div v-if="ivRunning" class="mt-4">
              <div class="flex items-center justify-between text-meta text-ink-2">
                <span>{{ ivStep || (ivQueued ? t('排队中') : t('提炼中')) }}</span>
                <span>{{ ivPercent }}%</span>
              </div>
              <div class="mt-1 h-1.5 overflow-hidden rounded-full bg-subtle">
                <div
                  class="h-full rounded-full bg-accent transition-all"
                  :style="{ width: `${ivPercent}%` }"
                ></div>
              </div>
            </div>

            <p v-if="ivError" class="mt-2 text-meta text-danger">{{ ivError }}</p>

            <!-- 第三步：结果 -->
            <template v-if="ivDone">
              <div class="mt-4 grid grid-cols-2 gap-3 md:grid-cols-4">
                <div class="rounded-md border border-line px-3 py-2">
                  <p class="text-meta text-ink-3">{{ t('面试技巧') }}</p>
                  <p class="mt-1 text-body font-medium text-ink-1">{{ t('{p1} 条', { p1: ivTips.length }) }}</p>
                </div>
                <div class="rounded-md border border-line px-3 py-2">
                  <p class="text-meta text-ink-3">{{ t('可用素材') }}</p>
                  <p class="mt-1 text-body font-medium text-ink-1">{{ t('{p1} 条', { p1: ivMaterials.length }) }}</p>
                </div>
                <div class="rounded-md border border-line px-3 py-2">
                  <p class="text-meta text-ink-3">{{ t('预判问题') }}</p>
                  <p class="mt-1 text-body font-medium text-ink-1">{{ t('{p1} 条', { p1: ivQuestions.length }) }}</p>
                </div>
                <div class="rounded-md border border-line px-3 py-2">
                  <p class="text-meta text-ink-3">{{ t('术语') }}</p>
                  <p class="mt-1 text-body font-medium text-ink-1">{{ t('{p1} 条', { p1: ivTerms.length }) }}</p>
                </div>
                <div class="rounded-md border border-line px-3 py-2">
                  <p class="text-meta text-ink-3">{{ t('文本字数') }}</p>
                  <p class="mt-1 text-body font-medium text-ink-1">
                    {{ t('{p1} 字', { p1: ivResult?.orig_chars ?? 0 }) }}
                  </p>
                  <p class="text-meta text-ink-3">
                    {{ t('原文 {p1} 字 · 精校 {p2} 字', {
                      p1: ivResult?.orig_chars ?? 0, p2: ivResult?.polished_chars ?? 0,
                    }) }}
                  </p>
                </div>
                <div class="rounded-md border border-line px-3 py-2">
                  <p class="text-meta text-ink-3">{{ t('耗时') }}</p>
                  <p class="mt-1 text-body font-medium text-ink-1">
                    {{ ivResult?.elapsed ? t('{p1} 秒', { p1: Math.round(ivResult.elapsed) }) : '—' }}
                  </p>
                </div>
                <div class="rounded-md border border-line px-3 py-2">
                  <p class="text-meta text-ink-3">{{ t('词元消耗') }}</p>
                  <p class="mt-1 text-body font-medium text-ink-1">
                    <template v-if="ivResult?.tokens">
                      {{ ivResult?.tokens_estimated
                        ? t('约 {p1} 词元', { p1: ivTokenText })
                        : t('{p1} 词元', { p1: ivTokenText }) }}
                    </template>
                    <template v-else>—</template>
                  </p>
                </div>
                <div class="rounded-md border border-line px-3 py-2">
                  <p class="text-meta text-ink-3">{{ t('素材字数') }}</p>
                  <p class="mt-1 text-body font-medium text-ink-1">
                    {{ t('{p1} 字', { p1: ivResult?.material_chars ?? 0 }) }}
                  </p>
                </div>
              </div>

              <p v-if="ivRejected > 0" class="mt-2 text-meta text-warning">
                {{ t('{p1} 条越窗条目已丢弃（pid 不在片段集合内）', { p1: ivRejected }) }}
              </p>

              <!-- 预览区：内容在框内滚动，卡片本身不再被撑长 -->
              <div class="mt-5 -mr-1 max-h-[480px] overflow-y-auto pr-1">
              <!-- 面试技巧（按环节分组） -->
              <div v-if="ivTipGroups.length" class="mt-0">
                <p class="mb-2 text-body font-medium text-ink-1">{{ t('面试技巧') }}</p>
                <div v-for="g in ivTipGroups" :key="g.label" class="mt-3 first:mt-0">
                  <p class="text-meta text-ink-3">{{ t(g.label) }}</p>
                  <div class="mt-1 space-y-2">
                    <div
                      v-for="(it, i) in g.rows"
                      :key="`${g.label}-${i}`"
                      class="rounded-md border border-line px-3 py-2"
                    >
                      <p class="text-body font-medium text-ink-1">{{ it.title }}</p>
                      <p class="mt-1 text-meta leading-relaxed text-ink-2">{{ it.detail }}</p>
                      <p v-if="it.quote" class="mt-1 text-meta leading-relaxed text-ink-3">
                        {{ t('原话：{p1}', { p1: it.quote }) }}
                      </p>
                      <p class="mt-1 text-meta text-ink-3">
                        {{ t('出处') }}
                        <span v-for="(pid, k) in it.pids?.length ? it.pids : [it.pid]" :key="k">
                          #{{ pid }}{{ Number(k) + 1 < (it.pids?.length || 1) ? ' · ' : '' }}
                        </span>
                      </p>
                    </div>
                  </div>
                </div>
              </div>

              <!-- 可用素材（按主题分组） -->
              <div v-if="ivMaterialGroups.length" class="mt-5">
                <p class="mb-2 text-body font-medium text-ink-1">{{ t('可用素材') }}</p>
                <div v-for="g in ivMaterialGroups" :key="g.label" class="mt-3 first:mt-0">
                  <p class="text-meta text-ink-3">{{ t(g.label) }}</p>
                  <div class="mt-1 space-y-2">
                    <div
                      v-for="(it, i) in g.rows"
                      :key="`${g.label}-m${i}`"
                      class="rounded-md border border-line px-3 py-2"
                    >
                      <p class="text-body font-medium text-ink-1">{{ it.title }}</p>
                      <p class="mt-1 text-meta leading-relaxed text-ink-2">{{ it.detail }}</p>
                      <p v-if="it.quote" class="mt-1 text-meta leading-relaxed text-ink-3">
                        {{ t('原话：{p1}', { p1: it.quote }) }}
                      </p>
                      <p class="mt-1 text-meta text-ink-3">{{ t('出处 #{p1}', { p1: it.pid ?? '' }) }}</p>
                    </div>
                  </div>
                </div>
              </div>

              <!-- 预判问题 -->
              <div v-if="ivQuestions.length" class="mt-5">
                <p class="mb-2 text-body font-medium text-ink-1">{{ t('可能被问到的问题与答法') }}</p>
                <div class="space-y-2">
                  <div
                    v-for="(it, i) in ivQuestions"
                    :key="`q-${i}`"
                    class="rounded-md border border-line px-3 py-2"
                  >
                    <p class="text-body text-ink-1">{{ it.question }}</p>
                    <p class="mt-1 text-meta leading-relaxed text-ink-2">{{ it.answer_sketch }}</p>
                    <p class="mt-1 text-meta text-ink-3">{{ t('出处 #{p1}', { p1: it.pid ?? '' }) }}</p>
                  </div>
                </div>
              </div>

              <!-- 术语 -->
              <div v-if="ivTerms.length" class="mt-5">
                <p class="mb-2 text-body font-medium text-ink-1">{{ t('术语与行业话术') }}</p>
                <ul class="space-y-1">
                  <li v-for="(it, i) in ivTerms" :key="`t-${i}`" class="text-meta text-ink-2">
                    <span class="font-medium text-ink-1">{{ it.term }}</span>
                    <span class="mx-1 text-ink-3">·</span>{{ it.meaning }}
                    <span class="ml-1 text-ink-3">#{{ it.pid }}</span>
                  </li>
                </ul>
              </div>

              <!-- 溯源表 -->
              <div v-if="ivWindows.length" class="mt-5">
                <p class="mb-2 text-body font-medium text-ink-1">{{ t('面试片段溯源') }}</p>
                <div class="overflow-auto rounded-md border border-line">
                  <table class="w-full text-meta">
                    <thead class="bg-subtle text-ink-3">
                      <tr>
                        <th class="px-3 py-2 text-left font-medium">#</th>
                        <th class="px-3 py-2 text-left font-medium">{{ t('时间点') }}</th>
                        <th class="px-3 py-2 text-left font-medium">{{ t('覆盖段号') }}</th>
                        <th class="px-3 py-2 text-left font-medium">{{ t('命中词') }}</th>
                        <th class="px-3 py-2 text-right font-medium">{{ t('字数') }}</th>
                      </tr>
                    </thead>
                    <tbody>
                      <tr
                        v-for="w in ivWindows"
                        :key="`tr-${w.index}`"
                        class="border-t border-line text-ink-2"
                      >
                        <td class="px-3 py-2">{{ w.index }}</td>
                        <td class="px-3 py-2 whitespace-nowrap">{{ w.time }}</td>
                        <td class="px-3 py-2 whitespace-nowrap">
                          P{{ w.pid_start }}–{{ w.pid_end }}
                        </td>
                        <td class="px-3 py-2">{{ (w.keywords || []).join('、') }}</td>
                        <td class="px-3 py-2 text-right tabular-nums">{{ w.chars }}</td>
                      </tr>
                    </tbody>
                  </table>
                </div>
                <p class="mt-1 text-meta text-ink-3">
                  {{ t('段号即上方正文的 #pid，可回原文逐段核对') }}
                </p>
              </div>

              </div>

              <!-- 文件与素材库 -->
              <div class="mt-4 flex flex-wrap items-center gap-2">
                <WsButton
                  size="sm"
                  variant="primary"
                  :disabled="!ivFiles.length"
                  :loading="ivRevealBusy === ivMainKind"
                  :title="t('在资源管理器中定位本次生成的 Word 文件')"
                  @click="ivReveal(ivMainKind)"
                >
                  {{ t('查看文件') }}
                </WsButton>
                <WsButton
                  v-for="f in ivTailFiles"
                  :key="f.path"
                  size="sm"
                  :loading="ivRevealBusy === f.kind"
                  :title="f.path"
                  @click="ivReveal(f.kind)"
                >
                  {{ t('查看 {p1}', { p1: f.name }) }}
                </WsButton>
                <WsButton
                  size="sm"
                  :loading="ivMergeBusy"
                  :title="t('按「类型 + 主题 + 归一标题」去重后并入跨任务素材库')"
                  @click="ivMerge()"
                >
                  {{ t('合并到素材库') }}
                </WsButton>
              </div>
            </template>

            <!-- 跨任务素材库 -->
            <div class="mt-5 rounded-md border border-line px-3 py-2">
              <div class="flex flex-wrap items-center gap-2">
                <span class="text-body text-ink-1">{{ t('跨任务素材库') }}</span>
                <WsPill kind="muted" :text="t('{p1} 条', { p1: ivLib?.stats?.total ?? 0 })" />
                <WsPill v-if="ivMerged > 0" kind="success" :text="t('本次新增 {p1} 条', { p1: ivMerged })" />
                <span class="text-meta text-ink-3">{{ ivLib?.dir || t('尚未生成') }}</span>
                <div class="ml-auto flex flex-wrap gap-2">
                  <WsButton size="sm" :loading="ivLibBusy" @click="ivLoadLibrary()">
                    {{ t('刷新库') }}
                  </WsButton>
                  <WsButton
                    size="sm"
                    :loading="ivRebuildBusy"
                    :title="t('按 data/jobs 下所有任务的面试材料 JSON 重算总库')"
                    @click="ivRebuildLibrary()"
                  >
                    {{ t('按全部任务重建') }}
                  </WsButton>
                </div>
              </div>
              <ul v-if="ivLib?.entries?.length" class="mt-2 space-y-1">
                <li
                  v-for="(e, i) in ivLib.entries.slice(0, 6)"
                  :key="`lib-${i}`"
                  class="text-meta text-ink-2"
                >
                  <span class="text-ink-3">{{ e.kind }} / {{ e.topic }}</span>
                  <span class="mx-1">·</span>{{ e.title }}
                  <span class="ml-1 text-ink-3">{{ t('引用 {p1} 次', { p1: e.count }) }}</span>
                </li>
              </ul>
              <p v-else class="mt-2 text-meta text-ink-3">
                {{ t('还没有条目。提炼完成点「合并到素材库」，跨任务沉淀到这里。') }}
              </p>
            </div>
          </WsCard>
      </div>
    </div>

    <!-- 页面太长：右侧竖排 回顶 / 上一页 / 下一页 / 到底 -->
    <div class="fixed top-1/2 right-4 z-20 hidden -translate-y-1/2 md:block">
      <div class="flex flex-col gap-2">
        <button type="button" class="page-nav" :title="t('回到顶部')" :aria-label="t('回到顶部')" @click="scrollToTop()">
          <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">
            <path d="M3 2.5h10" />
            <path d="M8 13.5V5.5" />
            <path d="M4.5 9L8 5.5 11.5 9" />
          </svg>
        </button>
        <button type="button" class="page-nav" :title="t('上一页')" :aria-label="t('上一页')" @click="scrollPage(-1)">
          <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">
            <path d="M8 13V3" />
            <path d="M3.5 7.5L8 3l4.5 4.5" />
          </svg>
        </button>
        <button type="button" class="page-nav" :title="t('下一页')" :aria-label="t('下一页')" @click="scrollPage(1)">
          <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">
            <path d="M8 3v10" />
            <path d="M3.5 8.5L8 13l4.5-4.5" />
          </svg>
        </button>
        <button type="button" class="page-nav" :title="t('直达底部')" :aria-label="t('直达底部')" @click="scrollToBottom()">
          <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">
            <path d="M3 13.5h10" />
            <path d="M8 3v7.5" />
            <path d="M4.5 7L8 10.5 11.5 7" />
          </svg>
        </button>
      </div>
    </div>
  </div>
</template>

<style scoped>
/* 预览 HTML 自带 .rp-hl{max-height:520px;overflow:auto}，外面又有一层 360px 滚动框，
   两层叠加会在跳转定位时把命中点裁到可见区外。只留外层当唯一滚动容器。 */
:deep(.rp-hl) {
  max-height: none;
  overflow: visible;
}
/* 右侧竖排翻页按钮：圆形小按钮，贴在内容区右边缘 */
.page-nav {
  display: flex;
  height: 36px;
  width: 36px;
  align-items: center;
  justify-content: center;
  border-radius: 9999px;
  border: 1px solid var(--ws-border);
  background: var(--ws-bg-subtle);
  color: var(--ws-ink-2);
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.08);
  transition:
    background 0.15s ease,
    color 0.15s ease;
}
.page-nav svg {
  height: 16px;
  width: 16px;
}
.page-nav:hover {
  background: var(--ws-border);
  color: var(--ws-ink-1);
}
.page-nav:active {
  transform: translateY(1px);
}

/* 窄屏（<1024px）：列容器打平，卡片直接排进父级单列，order 恢复阅读顺序 */
@media (max-width: 1023px) {
  .tf-col {
    display: contents;
  }
}
/* Word 版式预览：与 core/notedoc 生成的 DOCX 样式一一对应，字距与层级保持同构 */
.note-doc {
  font-size: 13px;
  line-height: 1.7;
  color: var(--ws-ink-1);
}
.note-doc :deep(h1) {
  margin: 0 0 16px;
  font-size: 18px;
  font-weight: 600;
}
.note-doc :deep(h2) {
  margin: 24px 0 8px;
  font-size: 15px;
  font-weight: 600;
  color: var(--ws-accent);
}
.note-doc :deep(h3) {
  margin: 16px 0 8px;
  font-size: 15px;
  font-weight: 600;
}
.note-doc :deep(h4) {
  margin: 16px 0 8px;
  font-size: 13px;
  font-weight: 600;
  color: var(--ws-ink-2);
}
.note-doc :deep(h5) {
  margin: 8px 0;
  font-size: 13px;
  font-weight: 600;
  color: var(--ws-ink-2);
}
.note-doc :deep(.nd-p) {
  margin: 0 0 8px;
}
.note-doc :deep(.nd-tags) {
  margin: 0 0 16px;
  font-size: 13px;
  color: var(--ws-ink-3);
}
.note-doc :deep(ul) {
  margin: 0 0 8px;
  padding-left: 24px;
  list-style: disc;
}
.note-doc :deep(ol) {
  margin: 0 0 8px;
  padding-left: 24px;
  list-style: decimal;
}
.note-doc :deep(li) {
  margin: 0;
}
.note-doc :deep(li::marker) {
  color: var(--ws-ink-3);
}
.note-doc :deep(strong) {
  font-weight: 600;
}
.note-doc :deep(code) {
  padding: 0 4px;
  border-radius: 4px;
  background: var(--ws-bg-subtle);
}
.note-doc :deep(.nd-quote) {
  margin: 0 0 8px;
  padding-left: 8px;
  border-left: 2px solid var(--ws-border);
  color: var(--ws-ink-2);
}
</style>
