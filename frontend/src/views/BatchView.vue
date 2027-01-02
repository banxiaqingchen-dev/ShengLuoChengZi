<script setup lang="ts">
/**
 * 批量任务页。
 *
 * 一次收进多个媒体文件，串行排队转写：同一时刻只有一项在跑，其余排队等让位。
 * 文件来源两条路：打包态用桌面壳的原生多选/选文件夹，开发态粘绝对路径。
 * 目录不进批次，一律先走 /batch/scan 展开成一层文件（子目录跳过）。
 *
 * ★ 批次状态存在全局 store（stores/batch.ts），不放本组件。
 *   页面切换会卸载组件，状态留在组件里就会看着像任务被中断。
 */
import { t } from '@/i18n'
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'

import { api, ApiError } from '@/api/client'
import type { BatchItem, GlossaryDomainOption } from '@/api/types'
import TranscribeEngineCard from '@/components/TranscribeEngineCard.vue'
import TranscribeParamsCard from '@/components/TranscribeParamsCard.vue'
import WsButton from '@/components/WsButton.vue'
import WsCard from '@/components/WsCard.vue'
import WsEmpty from '@/components/WsEmpty.vue'
import WsInput from '@/components/WsInput.vue'
import WsModelLoading from '@/components/WsModelLoading.vue'
import WsPageHeader from '@/components/WsPageHeader.vue'
import WsPill from '@/components/WsPill.vue'
import WsSwitch from '@/components/WsSwitch.vue'
import { persistedRef } from '@/composables/persisted'
import { useTranscribeEngine } from '@/composables/useTranscribeEngine'
import { useToast } from '@/composables/useToast'
import { useAppStore } from '@/stores/app'
import { useBatchStore } from '@/stores/batch'

type PillKind = 'success' | 'warning' | 'danger' | 'info' | 'muted' | 'accent'
type EngineKey = 'whisper' | 'crispasr'

const toast = useToast()
const app = useAppStore()
const store = useBatchStore()

const BATCH_TEXT: Record<string, string> = {
  pending: '待开始',
  running: '进行中',
  waiting: '等待引擎',
  done: '已完成',
  partial: '部分失败',
  cancelled: '已取消',
  interrupted: '已中断',
}

const ITEM_TEXT: Record<string, string> = {
  queued: '排队中',
  running: '转写中',
  done: '已完成',
  failed: '失败',
  skipped: '已跳过',
  cancelled: '已取消',
}

// ── 待添加清单 ──────────────────────────────────────────
const pendingPaths = ref<string[]>([])
const pasteText = ref('')
const scanning = ref(false)

/** 打包态才有原生文件对话框（pywebview 注入 js_api） */
type NativeBridge = {
  choose_media_file?: () => Promise<string>
  choose_media_files?: () => Promise<string[]>
  choose_media_folder?: () => Promise<string>
}
function bridge(): NativeBridge | undefined {
  return (window as unknown as { pywebview?: { api?: NativeBridge } }).pywebview?.api
}
const hasNativePicker = ref(false)
function detectNativePicker() {
  const b = bridge()
  hasNativePicker.value = Boolean(b?.choose_media_files || b?.choose_media_file)
}

/** 收下路径：去首尾引号、批内去重、空行丢弃。返回新增条数 */
function addFiles(paths: string[]): number {
  const set = new Set(pendingPaths.value)
  let added = 0
  for (const raw of paths) {
    const p = (raw || '').trim().replace(/^"|"$/g, '')
    if (!p || set.has(p)) continue
    set.add(p)
    added += 1
  }
  if (added) pendingPaths.value = [...set]
  return added
}

function removeFile(p: string) {
  pendingPaths.value = pendingPaths.value.filter((x) => x !== p)
}

function clearPending() {
  pendingPaths.value = []
  pasteText.value = ''
}

function baseName(p: string): string {
  const seg = p.split(/[\\/]/)
  return seg[seg.length - 1] || p
}

/** 目录走 /batch/scan 展开成一层文件，子目录与不支持的格式进 skipped */
async function expandDir(dir: string) {
  try {
    const r = await api.batchScan(dir)
    const added = addFiles(r.files.map((f) => f.path))
    if (!r.files.length) {
      toast.warning(t('没有可添加的媒体文件，这个目录里没有支持的音视频'))
      return
    }
    if (added) {
      toast.success(t('已加入 {p1} 个文件', { p1: added }))
    } else {
      toast.info(t('这些文件都已在清单里'))
    }
    if (r.skipped.length) {
      const names = r.skipped.slice(0, 3).map((s) => s.name).join('、')
      const more = r.skipped.length > 3 ? t(' 等') : ''
      toast.warning(t('跳过 {p1} 项：{p2}{p3}', { p1: r.skipped.length, p2: names, p3: more }))
    }
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('读取目录失败'))
  }
}

async function pickFiles() {
  const b = bridge()
  if (!b?.choose_media_files) {
    toast.warning(t('当前环境不支持多选对话框，请在下方粘贴路径'))
    return
  }
  try {
    const picked = await b.choose_media_files()
    if (picked?.length) addFiles(picked)
  } catch {
    toast.error(t('选择文件失败'))
  }
}

async function pickFolder() {
  const b = bridge()
  if (!b?.choose_media_folder) return
  scanning.value = true
  try {
    const dir = await b.choose_media_folder()
    if (dir) await expandDir(dir)
  } catch {
    toast.error(t('选择文件夹失败'))
  } finally {
    scanning.value = false
  }
}

/** 开发态：一行一个路径，目录自动展开 */
async function addPasted() {
  const lines = pasteText.value
    .split(/\r?\n/)
    .map((s) => s.trim())
    .filter(Boolean)
  if (!lines.length) {
    toast.warning(t('请先粘贴文件或目录的完整路径'))
    return
  }
  scanning.value = true
  try {
    let added = 0
    let emptyDirs = 0
    for (const line of lines) {
      const p = line.replace(/^"|"$/g, '')
      try {
        const r = await api.batchScan(p)
        if (!r.files.length) emptyDirs += 1
        added += addFiles(r.files.map((f) => f.path))
      } catch {
        // 不是目录（或不存在）：按单个文件收下，存在性与格式交给创建时后端判
        added += addFiles([p])
      }
    }
    if (added) {
      pasteText.value = ''
      toast.success(t('已加入 {p1} 个文件', { p1: added }))
    } else if (emptyDirs) {
      toast.warning(t('没有可添加的媒体文件，这些目录里没有支持的音视频'))
    } else {
      toast.warning(t('没有新增文件，可能都已在清单里'))
    }
  } finally {
    scanning.value = false
  }
}

// ── 转写参数 ────────────────────────────────────────────
/**
 * 引擎区与转写页共用 useTranscribeEngine：启停服务、下载模型、选择转写模型弹窗
 * 都是同一套动作；模型只认站点全局默认模型，本页不再有批次级「转写模型」下拉。
 */
const {
  engineTab,
  whisperModels,
  qwenModels,
  whisperOnline,
  whisperServing,
  qwenServing,
  qwenHasModel,
  whisperDefaultModel,
  qwenDefaultModel,
  engineBusy,
  engineBusyKind,
  engineBusyAction,
  picker,
  pickModels,
  pickSelected,
  pickBusy,
  selectEngineTab,
  gotoModelDownload,
  openPicker,
  closePicker,
  confirmPicker,
  toggleWhisperService,
  toggleQwenService,
  loadInstalled,
} = useTranscribeEngine()

const reuseCache = persistedRef('batch-reuse-cache', true)
const translate = persistedRef('batch-translate', false)
const vad = persistedRef('batch-vad', true)
const align = persistedRef('batch-align', true)
const keepAudio = persistedRef('batch-keep-audio', false)
/** 行业表：空串＝每个任务各自按源目录与标题自动判定 */
const glossaryDomain = persistedRef('batch-glossary-domain', '')
const domainOptions = ref<GlossaryDomainOption[]>([])
async function loadDomainOptions() {
  try {
    domainOptions.value = await api.glossaryDomains()
  } catch {
    domainOptions.value = []
  }
}

/** 强制对齐只对精准转写（CrispASR）有意义，与转写页口径一致 */
const isQwen = computed(() => engineTab.value === 'crispasr')

/** 建批次提交的模型 = 当前引擎的全局默认模型，与转写页跑单个文件时同一口径 */
const batchModelId = computed(() =>
  engineTab.value === 'whisper' ? whisperDefaultModel.value : qwenDefaultModel.value,
)

/** 等模型列表与引擎信息都到位，卡片上才显示真实的「当前转写模型」 */
async function initEngine() {
  await Promise.all([loadInstalled(), app.refreshEngine().catch(() => undefined)])
}

// ── 批次操作 ────────────────────────────────────────────
const creating = ref(false)
const confirmingDelete = ref(false)
let confirmTimer: number | null = null

async function createBatch() {
  if (!pendingPaths.value.length) {
    toast.warning(t('请先添加文件'))
    return
  }
  if (!batchModelId.value) {
    toast.warning(t('当前引擎还没有可用的转写模型，先在右侧下载或启动服务后再创建批次'))
    return
  }
  creating.value = true
  try {
    const r = await store.create(
      pendingPaths.value,
      {
        model_id: batchModelId.value,
        language: 'auto',
        translate: Boolean(translate.value),
        vad: Boolean(vad.value),
        align: Boolean(align.value),
        keep_audio: Boolean(keepAudio.value),
        domain: glossaryDomain.value,
      },
      Boolean(reuseCache.value),
    )
    pendingPaths.value = []
    toast.success(t('批次已创建，{p1} 个文件排队', { p1: r.items.length }))
    if (r.rejected.length) {
      const head = r.rejected
        .slice(0, 2)
        .map((x) => `${baseName(x.path)}（${x.reason}）`)
        .join('；')
      const more = r.rejected.length > 2 ? t(' 等') : ''
      toast.warning(t('{p1} 个被拒：{p2}{p3}', { p1: r.rejected.length, p2: head, p3: more }))
    }
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('创建批次失败'))
  } finally {
    creating.value = false
  }
}

function report(msg: string, ok: string) {
  if (msg) toast.error(msg)
  else toast.success(ok)
}

// ── 开始/继续 的可用性与引擎核对 ────────────────────────
/** 批次里还有没跑完的项：排队、被取消、失败、跳过都算 */
const unfinished = computed(() => {
  if (!store.batchId) return false
  const c = store.counts
  if (c.queued + c.cancelled + c.failed + c.skipped > 0) return true
  return store.status === 'interrupted'
})

/** 任务列表里只要还有能跑的项，开始按钮就一定可点 */
const canStartBatch = computed(() => unfinished.value && !store.isLive && !store.busy)

/** 已经有取消/中断痕迹时，按钮文案换成「继续转写」 */
const startLabel = computed(() => {
  // 正在跑就明说在跑：这里以前落到「开始转写」，按钮虽是禁用的，
  // 但用户看到「开始转写」会以为任务已经停了，实际后台还在烧显卡。
  if (store.isLive) return t('转写中')
  if (!store.batchId || store.status === 'pending') return t('开始转写')
  const s = store.status || ''
  if (s === 'cancelled' || s === 'interrupted') return t('继续转写')
  const c = store.counts
  if (c.cancelled + c.failed + c.skipped > 0) return t('继续转写')
  return t('开始转写')
})

async function doStart() {
  if (!store.batchId) return
  report(await store.start(), startLabel.value === t('继续转写') ? t('已继续转写') : t('已开始转写'))
}

/** 移除单项：直接从队列里拿掉，转写时不再跑它 */
async function doRemoveItem(it: BatchItem) {
  report(await store.removeItem(it.idx), t('已移除：{p1}', { p1: it.name }))
}

async function doSkip() {
  report(await store.skip(), t('已请求跳过当前项'))
}
async function doCancel() {
  report(await store.cancel(), t('已取消整批'))
}
async function doRetry(it: BatchItem) {
  report(await store.retry(it.idx), t('已重新排队：{p1}', { p1: it.name }))
}

/** 清除列表两步走：先切文案，再点才真清（打包态里不用原生 confirm） */
function askDelete() {
  if (confirmingDelete.value) return
  confirmingDelete.value = true
  if (confirmTimer) window.clearTimeout(confirmTimer)
  confirmTimer = window.setTimeout(() => {
    confirmingDelete.value = false
  }, 4000)
}
async function doDelete() {
  confirmingDelete.value = false
  report(await store.remove(), t('任务列表已清除，重新选择文件或目录再来'))
}

async function reveal(it: BatchItem) {
  if (!it.job_id) return
  try {
    await api.revealArtifacts(it.job_id)
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('打开目录失败'))
  }
}

// ── 展示派生 ────────────────────────────────────────────
const statusKind = computed<PillKind>(() => {
  const s = store.status
  if (s === 'running') return 'info'
  if (s === 'waiting' || s === 'interrupted' || s === 'partial') return 'warning'
  if (s === 'done') return 'success'
  if (s === 'cancelled') return 'danger'
  return 'muted'
})
const statusText = computed(() =>
  store.status ? t(BATCH_TEXT[store.status] || store.status) : t('未开始'),
)

const sortedItems = computed(() => [...store.items].sort((a, b) => a.order - b.order))

/**
 * 批次汇总卡片里进度条下方那一行。原来只透传后端 detail，
 * 中途出现「正在补齐对齐失败块 0/12」时看不出属于哪一项，容易被当成上一项的残留。
 * 现在带上序号、文件名与百分比，detail 退到括号里作补充说明。
 */
const currentLine = computed(() => {
  const cur = store.current
  if (!cur) return ''
  const it = store.items.find((x) => x.idx === cur.idx)
  const pct = Math.round(Math.min(100, Math.max(0, cur.percent)))
  const head = [`#${cur.no ?? cur.idx}`, it?.name || '', `${t('转写中')} ${pct}%`].filter(Boolean).join(' · ')
  const detail = (cur.detail || '').trim()
  const line = detail && detail !== t('转写中') ? `${head}（${detail}）` : head
  // 工序时间：开始时间取该项真实开工时刻；结束时间按「已跑 + 剩余」推算，没预估就不给，避免编数
  const bits: string[] = []
  const startedAt = it?.started_at ?? null
  if (startedAt) bits.push(t('开始时间 {p1}', { p1: fmtWall(startedAt) }))
  const eta = Number.isFinite(cur.eta) ? Math.max(0, Math.round(cur.eta)) : null
  const elapsed = Number.isFinite(cur.elapsed) ? Math.max(0, cur.elapsed) : 0
  if (eta != null) {
    if (startedAt) bits.push(t('预计结束 {p1}', { p1: fmtWall(startedAt + elapsed + eta) }))
    bits.push(`${t('预计剩余')} ${fmtDur(eta)}`)
  }
  return bits.length ? `${line}，${bits.join('，')}` : line
})

const summary = computed(() => {
  const c = store.counts
  return [
    { label: t('总数'), value: String(c.total) },
    { label: t('已完成'), value: String(c.done) },
    { label: t('失败'), value: String(c.failed) },
    { label: t('跳过'), value: String(c.skipped) },
    { label: t('剩余'), value: String(store.remaining) },
    { label: t('已耗时'), value: fmtDur(store.runtime?.elapsed_total) },
    {
      label: t('预计剩余'),
      value: store.runtime?.eta_remaining == null ? '—' : fmtDur(store.runtime.eta_remaining),
    },
    { label: t('复用缓存'), value: String(store.items.filter((it) => it.cached).length) },
  ]
})

const batchHint = computed(() => {
  if (!store.batchId) return t('还没有批次')
  const bits: string[] = [store.batchId]
  if (store.runtime?.busy) bits.push(t('引擎占用中'))
  if (store.runtime?.waiting_other) bits.push(t('前面还有别的批次'))
  return bits.join(' · ')
})

function fmtDur(sec: number | null | undefined): string {
  if (sec == null || !Number.isFinite(sec)) return '—'
  const total = Math.max(0, Math.round(sec))
  const h = Math.floor(total / 3600)
  const m = Math.floor((total % 3600) / 60)
  const s = total % 60
  const mm = String(m).padStart(2, '0')
  const ss = String(s).padStart(2, '0')
  return h ? `${h}:${mm}:${ss}` : `${m}:${ss}`
}

/**
 * 真实时刻：同一天只显示时分秒，跨天补月日；没开工/没结束给「—」。
 * 与转写页 formatWall 同一口径，别在两处用不同的写法描述同一件事。
 */
function fmtWall(ts: number | null | undefined): string {
  if (ts == null || !Number.isFinite(ts) || ts <= 0) return '—'
  const d = new Date(ts * 1000)
  const now = new Date()
  const sameDay =
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate()
  const hms = [d.getHours(), d.getMinutes(), d.getSeconds()]
    .map((n) => String(n).padStart(2, '0'))
    .join(':')
  if (sameDay) return hms
  const md = [d.getMonth() + 1, d.getDate()].map((n) => String(n).padStart(2, '0')).join('-')
  return `${md} ${hms}`
}

function itemPercent(it: BatchItem): string {
  if (it.status === 'done') return '100%'
  if (it.status === 'running') {
    const c = store.current
    if (c && c.idx === it.idx) return `${Math.round(c.percent)}%`
  }
  return '—'
}

function itemElapsed(it: BatchItem): string {
  if (it.status === 'running') {
    const c = store.current
    if (c && c.idx === it.idx) return fmtDur(c.elapsed)
    return '—'
  }
  if (it.cached) return t('复用缓存')
  if (it.started_at != null && it.finished_at != null) {
    return fmtDur(it.finished_at - it.started_at)
  }
  return '—'
}

/** 该项真实开工时刻，与「已耗时」并排放，方便对时间轴 */
function itemStartClock(it: BatchItem): string {
  return fmtWall(it.started_at)
}

/** 该项真实结束时刻；还在跑或没跑过给「—」 */
function itemEndClock(it: BatchItem): string {
  return fmtWall(it.finished_at)
}

// ── 任务列表滚动定位 ────────────────────────────────────
/**
 * 列表跟着进度走：正在转写就滚到那一行；没在跑但还没收尾（暂停、中断、
 * 手动取消、部分完成）就停到最后一条已完成的；整批跑完或还没开始时回顶部。
 * follow 由用户滚动位置决定：手动往上翻历史时不再被拉回底部。
 */
const listBox = ref<HTMLElement | null>(null)
let follow = true
/** 上一次已经定位过的收尾态；同一批次里计数来回变不重复拉扯列表 */
let settledKey = ''

function onListScroll() {
  const box = listBox.value
  if (!box) return
  follow = box.scrollTop + box.clientHeight >= box.scrollHeight - 80
}

/** 行不在视野里就把它挪到中间；已在视野里不动，避免每次轮询都重排滚动 */
function scrollRowIntoCenter(box: HTMLElement, el: HTMLElement | null | undefined) {
  if (!el) return
  const boxRect = box.getBoundingClientRect()
  const rowRect = el.getBoundingClientRect()
  if (rowRect.top >= boxRect.top && rowRect.bottom <= boxRect.bottom) return
  const next = box.scrollTop + (rowRect.top - boxRect.top) - box.clientHeight / 2 + rowRect.height / 2
  box.scrollTop = Math.max(0, next)
}

function scrollListToProgress() {
  const box = listBox.value
  const rows = sortedItems.value
  if (!box || !rows.length) return
  const c = store.counts
  const status = store.status || ''
  const live = c.running > 0 || c.queued > 0 || status === 'running' || status === 'waiting'
  const lastDone = () => {
    const doneRows = rows.filter((x) => x.status === 'done')
    return doneRows[doneRows.length - 1]
  }
  const rowEl = (idx: number) => box.querySelector<HTMLElement>(`tr[data-idx="${idx}"]`)

  if (live) {
    if (!follow) return
    const cur = store.current
    const target = (cur ? rows.find((x) => x.idx === cur.idx) : undefined) ?? lastDone()
    if (!target) return
    scrollRowIntoCenter(box, rowEl(target.idx))
    return
  }

  // 没在跑也没排队。只有「全跑完」和「还没开始」该回顶部；暂停 / 中断 / 取消 /
  // 部分完成都要停在最后完成那一行，否则用户点完暂停看到的是列表顶端。
  if (!status || status === 'pending' || status === 'done') {
    settledKey = ''
    box.scrollTop = 0
    follow = true
    return
  }
  const key = `${store.batchId}|${status}|${c.done}|${rows.length}`
  if (key === settledKey) return
  settledKey = key
  const target = lastDone()
  if (!target) return
  scrollRowIntoCenter(box, rowEl(target.idx))
  follow = true
}

watch(
  () =>
    [
      store.batchId,
      store.status,
      store.counts.done,
      store.counts.failed,
      store.counts.cancelled,
      store.counts.skipped,
      store.counts.running,
      store.counts.queued,
      store.current?.idx ?? -1,
      sortedItems.value.length,
    ].join('|'),
  () => nextTick(scrollListToProgress),
)

function dotCls(status: string): string {
  if (status === 'done') return 'text-success'
  if (status === 'failed') return 'text-danger'
  if (status === 'running') return 'text-info'
  if (status === 'skipped' || status === 'cancelled') return 'text-warning'
  return 'text-ink-3'
}

function canRetry(it: BatchItem): boolean {
  if (it.status === 'failed' || it.status === 'skipped') return true
  if (it.status === 'cancelled') return store.status !== 'cancelled'
  return false
}

function itemError(it: BatchItem): string {
  return it.status === 'failed' ? it.error || t('失败') : ''
}

// ── 生命周期 ────────────────────────────────────────────
onMounted(() => {
  detectNativePicker()
  void loadDomainOptions()
  void initEngine()
  if (store.batchId) void store.openBatch(store.batchId)
  else void store.restoreLatest()
})

onBeforeUnmount(() => {
  store.stopPolling()
  if (confirmTimer) window.clearTimeout(confirmTimer)
})
</script>

<template>
  <div class="flex flex-col gap-4">
    <WsPageHeader :title="t('批量转写')" :subtitle="t('多文件排队转写，同一时刻只跑一项')">
      <WsPill :kind="statusKind" :text="statusText" />
    </WsPageHeader>

    <div class="grid grid-cols-1 gap-4 lg:grid-cols-[minmax(0,2fr)_minmax(0,3fr)]">
      <div class="flex flex-col gap-4">
        <WsCard :title="t('添加文件')" :hint="t('待加入 {p1} 个', { p1: pendingPaths.length })">
          <div class="flex flex-col gap-3">
            <div v-if="hasNativePicker" class="flex flex-wrap items-center gap-2">
              <WsButton size="sm" :loading="scanning" @click="pickFiles()">{{ t('选择文件（可多选）') }}</WsButton>
              <WsButton size="sm" variant="secondary" :loading="scanning" @click="pickFolder()">
                {{ t('选择文件夹') }}
              </WsButton>
              <WsButton
                v-if="pendingPaths.length"
                size="sm"
                variant="ghost"
                @click="clearPending()"
              >
                {{ t('清空') }}
              </WsButton>
            </div>
            <div v-else class="flex flex-col gap-2">
              <textarea
                v-model="pasteText"
                rows="3"
                class="w-full resize-y rounded-md border border-line-strong bg-transparent px-3 py-2 text-meta leading-relaxed text-ink-1 outline-none focus:border-accent"
                :placeholder="t('D:\\录音\\会议一.wav\nD:\\录音\\会议二.mp4\nD:\\录音（目录会自动展开）')"
              />
              <div class="flex items-center gap-2">
                <WsButton size="sm" :loading="scanning" @click="addPasted()">{{ t('加入清单') }}</WsButton>
                <WsButton v-if="pendingPaths.length" size="sm" variant="ghost" @click="clearPending()">
                  {{ t('清空') }}
                </WsButton>
              </div>
              <p class="text-meta leading-relaxed text-ink-3">
                {{ t('开发模式：一行一个路径。目录会自动展开为当前一层的媒体文件，子文件夹不进队列。') }}
              </p>
            </div>

            <ul
              v-if="pendingPaths.length"
              class="max-h-48 divide-y divide-line overflow-y-auto rounded-md border border-line"
            >
              <li
                v-for="p in pendingPaths"
                :key="p"
                class="flex items-center gap-2 px-3 py-1.5"
              >
                <span class="min-w-0 flex-1 truncate text-meta text-ink-1" :title="p">
                  {{ baseName(p) }}
                </span>
                <button
                  type="button"
                  class="shrink-0 text-meta text-ink-3 transition-colors hover:text-danger"
                  @click="removeFile(p)"
                >
                  {{ t('移除') }}
                </button>
              </li>
            </ul>
          </div>

          <div class="mt-4 flex flex-wrap items-center gap-2 border-t border-line pt-4">
            <WsButton
              :loading="creating"
              :disabled="!pendingPaths.length || !batchModelId"
              @click="createBatch()"
            >
              {{ t('创建批次') }}
            </WsButton>
            <span class="text-meta leading-relaxed text-ink-3">
              {{ t('创建后立即进排队，同一时刻只跑一项。') }}
            </span>
          </div>
        </WsCard>

        <TranscribeParamsCard
          v-model:translate="translate"
          v-model:vad="vad"
          v-model:align="align"
          v-model:keep-audio="keepAudio"
          v-model:domain="glossaryDomain"
          :domains="domainOptions"
          :is-qwen="isQwen"
          :hint="t('整批共用同一套参数。')"
          id-prefix="bt"
        >
          <template #extra>
            <div class="border-t border-line pt-4">
              <div class="flex items-center gap-2">
                <WsSwitch id="bt-reuse" v-model="reuseCache" :label="t('复用已有转写结果')" />
                <label for="bt-reuse" class="cursor-pointer text-body text-ink-1">
                  {{ t('复用已有转写结果') }}
                </label>
              </div>
              <p class="mt-2 pl-12 text-meta leading-relaxed text-ink-3">
                {{ t('同一文件此前转过就沿用旧结果，不再占用引擎时间。关掉则全部重新跑。') }}
              </p>
            </div>
          </template>

          <template #actions>
            <WsButton
              variant="primary"
              :disabled="!canStartBatch"
              @click="doStart()"
            >
              {{ startLabel }}
            </WsButton>
            <WsButton
              size="sm"
              variant="secondary"
              :disabled="!store.isLive || store.busy"
              @click="doSkip()"
            >
              {{ t('跳过当前') }}
            </WsButton>
            <WsButton
              size="sm"
              variant="danger"
              :disabled="!store.isLive || store.busy"
              @click="doCancel()"
            >
              {{ t('取消整批') }}
            </WsButton>
          </template>

          <template #note>
            {{ t('取消只停批次，已产出的转写结果不删；再点开始，剩下没跑完的项会重新排队。') }}
          </template>
        </TranscribeParamsCard>
      </div>

      <div class="flex flex-col gap-4">
        <TranscribeEngineCard
          :engine-tab="engineTab"
          :whisper-online="whisperOnline"
          :whisper-serving="whisperServing"
          :whisper-default-model="whisperDefaultModel"
          :whisper-model-count="whisperModels.length"
          :qwen-has-model="qwenHasModel"
          :qwen-serving="qwenServing"
          :qwen-default-model="qwenDefaultModel"
          :qwen-model-count="qwenModels.length"
          :engine-busy="engineBusy"
          :engine-busy-kind="engineBusyKind"
          :engine-busy-action="engineBusyAction"
          @select="selectEngineTab"
          @pick="openPicker"
          @toggle-service="toggleWhisperService()"
          @download-model="gotoModelDownload()"
          @toggle-crispasr-service="toggleQwenService()"
        />
        <WsCard :title="t('批次汇总')" :hint="batchHint">
          <div class="grid grid-cols-2 gap-3 sm:grid-cols-4">
            <div v-for="c in summary" :key="c.label" class="flex flex-col gap-0.5">
              <span class="text-meta text-ink-3">{{ c.label }}</span>
              <span class="text-meta font-medium tabular-nums text-ink-1">{{ c.value }}</span>
            </div>
          </div>
          <div class="mt-4 h-1.5 w-full overflow-hidden rounded-full bg-subtle">
            <div
              class="h-full rounded-full bg-current text-accent transition-all"
              :style="{ width: `${store.percent}%` }"
            />
          </div>
          <p v-if="store.current" class="mt-2 text-meta leading-relaxed text-ink-3">
            {{ currentLine }}
          </p>
        </WsCard>

        <WsCard :title="t('任务列表')" :hint="store.counts.total ? t('共 {p1} 项', { p1: store.counts.total }) : ''">
          <template #actions>
            <WsButton
              v-if="store.batchId"
              size="sm"
              :variant="confirmingDelete ? 'danger' : 'ghost'"
              :disabled="store.isLive || store.busy"
              @click="confirmingDelete ? doDelete() : askDelete()"
            >
              {{ confirmingDelete ? t('确认清除列表') : t('清除列表') }}
            </WsButton>
          </template>
          <WsEmpty
            v-if="!sortedItems.length"
            :text="t('还没有任务')"
            :hint="t('左侧添加文件、创建批次后开始')"
          />
          <div v-else ref="listBox" class="max-h-[440px] overflow-auto" @scroll.passive="onListScroll()">
            <!-- 列宽在 colgroup 里锁死。table-fixed 下若靠 th 的 w-* 分配，
                 运行态文案一变长（转写中、复用缓存、两位以上时长）就会把相邻列挤过去，
                 表现为正在转写那一行与其它行对不齐、文字压到隔壁列。 -->
            <table class="w-full min-w-[1000px] table-fixed text-meta">
              <!-- 列宽用百分比不用 px：英文表头（Duration / Elapsed）比中文长，写死宽度会被 nowrap 挤出去 -->
              <colgroup>
                <col style="width: 5%">
                <col style="width: 17%">
                <col style="width: 7%">
                <col style="width: 8%">
                <col style="width: 10%">
                <col style="width: 7%">
                <col style="width: 8%">
                <col style="width: 12%">
                <col style="width: 12%">
                <col style="width: 14%">
              </colgroup>
              <thead class="sticky top-0 z-10 bg-surface text-left text-ink-3">
                <tr class="border-b border-line">
                  <th class="whitespace-nowrap py-1.5 pl-2 pr-2 text-left font-medium">#</th>
                  <th class="whitespace-nowrap py-1.5 pl-2 pr-2 text-left font-medium">{{ t('文件名') }}</th>
                  <th class="whitespace-nowrap py-1.5 pl-2 pr-2 text-left font-medium">{{ t('类型') }}</th>
                  <th class="whitespace-nowrap py-1.5 pl-2 pr-2 text-left font-medium">{{ t('时长') }}</th>
                  <th class="whitespace-nowrap py-1.5 pl-2 pr-2 text-left font-medium">{{ t('状态') }}</th>
                  <th class="whitespace-nowrap py-1.5 pl-2 pr-2 text-left font-medium">{{ t('进度') }}</th>
                  <th class="whitespace-nowrap py-1.5 pl-2 pr-2 text-left font-medium">{{ t('已耗时') }}</th>
                  <th class="whitespace-nowrap py-1.5 pl-2 pr-2 text-left font-medium">{{ t('开始时间') }}</th>
                  <th class="whitespace-nowrap py-1.5 pl-2 pr-2 text-left font-medium">{{ t('结束时间') }}</th>
                  <th class="whitespace-nowrap py-1.5 pl-2 pr-2 text-left font-medium">{{ t('操作') }}</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="it in sortedItems" :key="it.idx" :data-idx="it.idx" class="border-t border-line align-middle">
                  <td class="whitespace-nowrap py-1.5 pl-2 pr-2 text-ink-3 tabular-nums">{{ it.no }}</td>
                  <td class="min-w-0 py-1.5 pl-2 pr-2">
                    <span class="block truncate text-ink-1" :title="it.source_path">{{ it.name }}</span>
                    <span v-if="itemError(it)" class="block truncate text-warning" :title="itemError(it)">{{ itemError(it) }}</span>
                  </td>
                  <td class="overflow-hidden whitespace-nowrap py-1.5 pl-2 pr-2 text-ink-3">{{ it.kind === 'video' ? t('视频') : t('音频') }}</td>
                  <td class="whitespace-nowrap py-1.5 pl-2 pr-2 text-ink-2 tabular-nums">{{ fmtDur(it.duration) }}</td>
                  <td class="overflow-hidden whitespace-nowrap py-1.5 pl-2 pr-2">
                    <span class="block truncate" :class="dotCls(it.status)">{{ t(ITEM_TEXT[it.status] || it.status) }}</span>
                  </td>
                  <td class="whitespace-nowrap py-1.5 pl-2 pr-2 text-ink-2 tabular-nums">{{ itemPercent(it) }}</td>
                  <td class="whitespace-nowrap py-1.5 pl-2 pr-2 text-ink-2 tabular-nums">{{ itemElapsed(it) }}</td>
                  <td class="whitespace-nowrap py-1.5 pl-2 pr-2 text-ink-2 tabular-nums">{{ itemStartClock(it) }}</td>
                  <td class="whitespace-nowrap py-1.5 pl-2 pr-2 text-ink-2 tabular-nums">{{ itemEndClock(it) }}</td>
                  <td class="overflow-hidden whitespace-nowrap py-1.5 pl-2 pr-2">
                    <div class="flex flex-nowrap items-center justify-start gap-3 -ml-px">
                      <WsButton v-if="it.status==='done'" size="sm" variant="ghost" class="!px-0" @click="reveal(it)">{{ t('结果') }}</WsButton>
                      <WsButton v-if="canRetry(it)" size="sm" variant="ghost" class="!px-0" :disabled="store.busy" @click="doRetry(it)">{{ t('重试') }}</WsButton>
                      <WsButton v-if="it.status!=='done' && it.status!=='skipped'" size="sm" variant="ghost" class="!px-0" :disabled="store.busy" @click="doRemoveItem(it)">{{ t('移除') }}</WsButton>
                    </div>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </WsCard>
      </div>
    </div>
  

    <!-- 选择转写模型弹窗：遮罩点击与右上角按钮都可关闭 -->
    <Teleport to="body">
      <div
        v-if="picker"
        class="fixed inset-0 z-50 flex items-center justify-center bg-black/40 px-4"
        @click.self="closePicker()"
      >
        <div
          class="relative w-full max-w-md overflow-hidden rounded-lg border border-line bg-surface p-4 shadow-md"
        >
          <!-- 换模型要冷加载权重（whisper 重启进程、CrispASR 装进内存）。
               这段等待整窗遮挡：标题、引擎说明、模型列表与底部按钮统统不露出。 -->
          <div :class="pickBusy ? 'invisible' : ''" :aria-hidden="pickBusy || undefined">
            <div class="flex items-center justify-between">
              <h3 class="text-body font-medium text-ink-1">{{ t('选择转写模型') }}</h3>
              <button
                type="button"
                class="flex h-6 w-6 items-center justify-center rounded-md leading-none text-ink-3 hover:bg-hover hover:text-ink-1"
                :aria-label="t('关闭')"
                @click="closePicker()"
              >
                ×
              </button>
            </div>
            <p class="mt-2 text-meta text-ink-3">
              {{ picker === 'crispasr' ? t('CrispASR 引擎') : t('whisper.cpp 引擎') }} ·
              {{ t('本机已下载模型') }}
            </p>
            <div class="mt-4 flex max-h-[280px] flex-col gap-2 overflow-auto">
              <label
                v-for="m in pickModels"
                :key="m.name"
                class="flex cursor-pointer items-center gap-2 rounded-md border px-4 py-2 transition-colors"
                :class="
                  pickSelected === m.name ? 'border-accent bg-subtle' : 'border-line hover:bg-hover'
                "
              >
                <input
                  v-model="pickSelected"
                  type="radio"
                  :value="m.name"
                  class="h-4 w-4 accent-[var(--ws-accent)]"
                />
                <span class="min-w-0 flex-1 truncate text-meta text-ink-1">{{ m.name }}</span>
                <span class="shrink-0 text-meta text-ink-3">{{ Math.round(m.size_mb) }} MB</span>
              </label>
            </div>
            <div class="mt-4 flex justify-end gap-2">
              <WsButton size="sm" :disabled="pickBusy" @click="closePicker()">{{
                t('取消')
              }}</WsButton>
              <WsButton
                size="sm"
                variant="primary"
                :loading="pickBusy"
                :disabled="!pickSelected"
                @click="confirmPicker()"
              >
                {{ t('确认') }}
              </WsButton>
            </div>
          </div>
          <div v-if="pickBusy" class="absolute inset-0 z-10 flex items-center justify-center bg-surface">
            <WsModelLoading :model="pickSelected" />
          </div>
        </div>
      </div>
    </Teleport>
  </div>
</template>
