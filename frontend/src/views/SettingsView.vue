<script setup lang="ts">
/**
 * 设置页。
 *
 * 全部配置项按点路径读写（`models.default_model` 这种），
 * 后端 PATCH /api/settings 逐键调 ConfigStore.set()，点路径是有效写法
 * （历史缺陷是用了不解析点号的 update()，已修）。
 *
 * 表单结构（2026-12-21 重整）：
 * · 字段一律纵向：标签在上、控件在下、说明在最下，单列最大 560px。
 *   横排的「标签左 / 控件右」被去掉——那会让控件边缘随标签长度参差。
 * · 同一张卡片内字段间距 16，卡片之间 16，全部落在 8 的倍数网格上。
 * · 数值项带范围校验：输入过程中不打扰，失焦后若越界才就近给红字；
 *   越界时保存按钮不会把脏值提交出去。
 * · 每项改动可就地撤销（字段右上角「撤销」），不必整页重读。
 * · 保存成功在按钮上停 600ms 的勾，再回默认，不弹打扰性弹窗。
 */
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'

import { api, ApiError } from '@/api/client'
import type { PerfTierSnapshot } from '@/api/types'
import WsButton from '@/components/WsButton.vue'
import WsCard from '@/components/WsCard.vue'
import WsField from '@/components/WsField.vue'
import WsInput from '@/components/WsInput.vue'
import WsPageHeader from '@/components/WsPageHeader.vue'
import WsPill from '@/components/WsPill.vue'
import WsSelect from '@/components/WsSelect.vue'
import WsSkeleton from '@/components/WsSkeleton.vue'
import WsSwitch from '@/components/WsSwitch.vue'
import { useToast } from '@/composables/useToast'
import { cacheGet, cacheSet } from '@/composables/viewCache'
import { useI18n } from '@/i18n'

const toast = useToast()

/** 界面语言是纯前端偏好，存 localStorage，不进后端配置树 */
const { t, pref: langPref, setLang, options: langOptions } = useI18n()

/** 缓存上次读到的配置，切页回来直接渲染表单，不再显示骨架 */
const CACHE =
  cacheGet<{
    form?: Record<string, unknown>
    original?: Record<string, unknown>
    dataDir?: string
  }>('settings') ?? {}

// 两处引擎下拉框共用同一套文案：值不同（whisper 走 vulkan，CrispASR 走 gpu），
// 但用户对比「硬件」和「加速」两张卡片时，看到的选项措辞必须一致。
const BACKENDS = [
  { value: 'auto', label: '自动' },
  { value: 'vulkan', label: 'GPU（显卡）' },
  { value: 'cpu', label: 'CPU（处理器）' },
]

const GPU_MODES = [
  { value: 'auto', label: '自动' },
  { value: 'gpu', label: 'GPU（显卡）' },
  { value: 'cpu', label: 'CPU（处理器）' },
]

/** 受控键：只提交这些，避免误把整棵配置树写回去 */
const DEFAULTS = {
  'transcribe.language': 'auto',
  'transcribe.temperature': 0,
  'transcribe.vad': true,
  'transcribe.keep_audio': false,
  'transcribe.subtitle_max_chars': 18,
  'transcribe.subtitle_max_duration': 8,
  'update.auto_check': true,
  'update.auto_download': false,
  'update.interval_days': 7,
  'update.check_on_startup': true,
  'hardware.preferred_backend': 'auto',
  'hardware.crispasr_gpu_mode': 'auto',
  'hardware.threads': 0,
  'hardware.crispasr_workers': 'auto',
  'hardware.crispasr_align_workers': 'auto',
} as const

/** 这两项在配置里既可能是 'auto' 也可能是数字，统一按字符串处理，直接喂给下拉框 */
const WORKER_KEYS = new Set<string>(['hardware.crispasr_workers', 'hardware.crispasr_align_workers'])

type Key = keyof typeof DEFAULTS

/** 字段描述：控件类型、范围、说明都在这里，模板只负责摆放。section / sectionHint 用于同卡内的小节标题与说明 */
type FieldBase = {
  key: Key
  label: string
  hint?: string
  section?: string
  sectionHint?: string
}

type Field = FieldBase &
  (
    | { kind: 'select'; options: { value: string; label: string }[] }
    | { kind: 'switch' }
    | { kind: 'number'; min: number; max: number; step?: number; unit?: string }
  )

/** 本机性能分档，来自 GET /api/hardware。取不到时按最保守的一档限幅 */
const perf = ref<PerfTierSnapshot | null>(null)
const sliceRec = computed(() => Math.max(1, Number(perf.value?.slice_recommended || 1)))
const sliceMax = computed(() => Math.max(sliceRec.value, Number(perf.value?.slice_max || 1)))
const alignRec = computed(() => Math.max(1, Number(perf.value?.align_recommended || 1)))
const alignMax = computed(() => Math.max(alignRec.value, Number(perf.value?.align_max || 1)))

/**
 * 配置要求卡片的数据源。后端在分档里一并返回本机硬件快照与要求表，
 * 前端不做二次判断，只负责排版，避免两处各写一套阈值。
 */
const hwRows = computed(() => perf.value?.hardware ?? [])
const reqRows = computed(() => perf.value?.requirements ?? [])
const adviceList = computed(() => perf.value?.advice ?? [])
const meetKind = computed<'success' | 'warning' | 'danger' | 'muted'>(() => {
  switch (perf.value?.meets) {
    case 'recommended':
      return 'success'
    case 'minimum':
      return 'warning'
    case 'below':
      return 'danger'
    default:
      return 'muted'
  }
})
const meetText = computed(() => {
  switch (perf.value?.meets) {
    case 'recommended':
      return t('已达推荐配置')
    case 'minimum':
      return t('仅达最低配置')
    case 'below':
      return t('未达最低配置')
    default:
      return perf.value ? t('配置未知') : t('未探测到硬件')
  }
})

/** 进程数下拉：自动 + 逐个数字。配置里的历史值超出本机上限时也列出来，避免下拉框显示空白 */
function workerOptions(max: number, rec: number, cur: unknown, unit = t('个进程')) {
  const opts = [{ value: 'auto', label: t('自动（本机推荐 {p1}）', { p1: rec }) }]
  for (let i = 1; i <= max; i += 1) opts.push({ value: String(i), label: `${i} ${unit}` })
  const v = String(cur ?? 'auto')
  if (v !== 'auto' && !opts.some((o) => o.value === v)) {
    opts.push({ value: v, label: t('{p1}（超出本机上限）', { p1: v }) })
  }
  return opts
}

const GROUPS = computed<
  { title: string; hint?: string; fields: Field[]; showDataDir?: boolean }[]
>(() => [
  {
    title: t('转写设置'),
    hint: t('新建任务时的初始参数与字幕切段规则，可在转写页逐次调整。'),
    fields: [
      {
        key: 'transcribe.temperature',
        label: t('温度'),
        kind: 'number',
        min: 0,
        max: 1,
        step: 0.1,
        hint: t('0 最稳定，越接近 1 结果越发散。'),
      },
      { key: 'transcribe.vad', label: t('静音切分（VAD）'), kind: 'switch' },
      { key: 'transcribe.keep_audio', label: t('保留中间音频文件'), kind: 'switch', hint: t('开启后把 VAD 切出来的音频片段留在任务目录里，方便逐段回听核对；关闭则任务结束自动清理，更省磁盘空间。') },
      // ── 字幕粒度：原独立卡片整体并入本卡，小节标题与说明沿用原格式 ──
      {
        key: 'transcribe.subtitle_max_chars',
        label: t('每段目标字数'),
        kind: 'number',
        min: 6,
        max: 60,
        unit: t('字'),
        section: t('字幕粒度'),
        sectionHint: t('仅对 CrispASR 引擎生效：强制对齐后按这两个阈值切段，字数是标准而非硬上限。'),
        hint: t('实际按语义浮动，一般不超过设置的 1.35 倍。'),
      },
      {
        key: 'transcribe.subtitle_max_duration',
        label: t('每段最长时长'),
        kind: 'number',
        min: 1,
        max: 30,
        step: 0.5,
        unit: t('秒'),
        hint: t('只在字数没到但时长明显超限时强制断开。'),
      },
    ],
  },
  {
    title: t('硬件与加速'),
    hint: t('后端设置的唯一入口。保存后立即重启引擎生效，无需重启软件；有任务在跑时需等任务结束再保存一次。'),
    fields: [
      {
        key: 'hardware.threads',
        label: t('CPU 推理线程数'),
        kind: 'number',
        min: 0,
        max: 64,
        hint: t('0 为自动，按本机有效核数给（当前折算 {p1} 线程；Intel 混合架构上 E 核按半价计）。超过物理核数只会抢内存带宽，更慢。', { p1: perf.value?.threads_cpu ?? '—' }),
      },
      {
        key: 'hardware.preferred_backend',
        label: t('Whisper 引擎首选后端'),
        kind: 'select',
        options: BACKENDS,
      },
      {
        key: 'hardware.crispasr_gpu_mode',
        label: t('CrispASR 引擎首选后端'),
        kind: 'select',
        options: GPU_MODES,
      },
      {
        key: 'hardware.crispasr_workers',
        label: t('转写并行进程数'),
        kind: 'select',
        options: workerOptions(sliceMax.value, sliceRec.value, form['hardware.crispasr_workers']),
        hint: t('本机推荐 {p1}，最多 {p2}。{p3}。选 1 等于关掉并行。', { p1: sliceRec.value, p2: sliceMax.value, p3: perf.value?.reason?.replace(/[。.\s]+$/, '') || t('分档未探测到时按单进程跑') }),
      },
      {
        key: 'hardware.crispasr_align_workers',
        label: t('对齐流水线进程数'),
        kind: 'select',
        options: [
          { value: 'auto', label: t('自动（本机推荐 {p1}）', { p1: alignRec.value }) },
          { value: 'off', label: t('关闭（对齐与转写串行）') },
          ...workerOptions(alignMax.value, alignRec.value, form['hardware.crispasr_align_workers'])
            .filter((o) => o.value !== 'auto'),
        ],
        hint: t('强制对齐搬到独立 CPU 进程，与显卡上的转写重叠执行。关闭后对齐留在转写进程里串行做，速度更慢但内存占用更低。'),
      },
    ],
  },
  {
    title: t('模型更新'),
    hint: t('周期检查在后台线程执行，不阻塞界面。'),
    showDataDir: true,
    fields: [
      { key: 'update.auto_check', label: t('自动检查更新'), kind: 'switch' },
      { key: 'update.check_on_startup', label: t('启动时检查'), kind: 'switch' },
      {
        key: 'update.interval_days',
        label: t('检查间隔'),
        kind: 'number',
        min: 1,
        max: 90,
        unit: t('天'),
      },
      {
        key: 'update.auto_download',
        label: t('检出更新后自动下载'),
        kind: 'switch',
        hint: t('默认关闭，避免意外占用带宽。'),
      },
    ],
  },
])

const form = reactive<Record<string, unknown>>({ ...DEFAULTS, ...(CACHE.form ?? {}) })
const original = ref<Record<string, unknown>>(CACHE.original ?? {})
const loading = ref(false)
const saving = ref(false)
/** 请求超过 800ms 才把按钮切成转圈，短请求不闪一下进度 */
const showSpinner = ref(false)
/** 保存成功后按钮上的勾，600ms 后自动落回 */
const saved = ref(false)
let spinnerTimer: number | undefined
let savedTimer: number | undefined
/** 首次读取完成前显示骨架，避免默认值闪一下再被真实值覆盖 */
const loaded = ref(Boolean(CACHE.form))
const dataDir = ref(CACHE.dataDir ?? '')
/** 已失焦过的字段才显示校验红字，避免刚打开页面就一片红 */
const touched = reactive<Record<string, boolean>>({})

/** 从嵌套配置树按点路径取值 */
function pick(tree: Record<string, any>, path: string): unknown {
  return path.split('.').reduce<any>((acc, k) => (acc == null ? undefined : acc[k]), tree)
}

const dirtyKeys = computed(() => (Object.keys(DEFAULTS) as Key[]).filter((k) => form[k] !== original.value[k]))
const dirtyCount = computed(() => dirtyKeys.value.length)

function isDirty(k: Key) {
  return form[k] !== original.value[k]
}

/** 数值项的越界判断。空值与未定义不报错，交给后端默认值兜底 */
function fieldError(f: Field): string {
  if (f.kind !== 'number' || !touched[f.key]) return ''
  const raw = form[f.key]
  if (raw === null || raw === undefined || raw === '') return t('不能为空')
  const v = Number(raw)
  if (Number.isNaN(v)) return t('请输入数字')
  if (v < f.min || v > f.max) return t('需在 {p1} 到 {p2} 之间', { p1: f.min, p2: f.max })
  return ''
}

const hasError = computed(() =>
  GROUPS.value.some((g) => g.fields.some((f) => fieldError(f) !== '')),
)

/** 就地撤销单项：把它改回上次读到（或上次保存）的值 */
function restore(k: Key) {
  form[k] = original.value[k]
  touched[k] = false
}

async function load() {
  loading.value = true
  try {
    const tree = await api.settings()
    const snap: Record<string, unknown> = {}
    for (const k of Object.keys(DEFAULTS) as Key[]) {
      const v = pick(tree, k)
      const raw = v === undefined || v === null ? DEFAULTS[k] : v
      snap[k] = WORKER_KEYS.has(k) ? String(raw) : raw
      form[k] = snap[k]
    }
    original.value = snap
    // 分档决定并行进程数的可选上限，读不到就退回保守限幅，不影响其它项
    try {
      perf.value = (await api.hardware()).perf ?? null
    } catch {
      perf.value = null
    }
    // 绝对路径由后端解析后返回，打包态与开发态的程序目录不同，不能由前端猜
    try {
      dataDir.value = (await api.resolvedPaths()).data_dir
    } catch {
      dataDir.value = String(pick(tree, 'paths.data_dir') || '')
    }
    loaded.value = true
    for (const k of Object.keys(touched)) delete touched[k]
    // 写回缓存
    CACHE.form = { ...snap }
    CACHE.original = snap
    CACHE.dataDir = dataDir.value
    cacheSet('settings', CACHE)
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('读取设置失败'))
  } finally {
    loading.value = false
  }
}

async function save() {
  // 先让越界项全部暴露出来，再决定要不要发请求
  for (const g of GROUPS.value) for (const f of g.fields) touched[f.key] = true
  if (hasError.value) {
    toast.error(t('有参数超出允许范围，请按提示修正后再保存'))
    return
  }
  const patch: Record<string, unknown> = {}
  for (const k of Object.keys(DEFAULTS) as Key[]) {
    if (form[k] !== original.value[k]) patch[k] = form[k]
  }
  if (!Object.keys(patch).length) {
    toast.info(t('没有改动需要保存'))
    return
  }
  saving.value = true
  showSpinner.value = false
  window.clearTimeout(spinnerTimer)
  spinnerTimer = window.setTimeout(() => (showSpinner.value = true), 800)
  try {
    const res = await api.patchSettings(patch)
    original.value = { ...form }
    CACHE.form = { ...form }
    CACHE.original = { ...form }
    cacheSet('settings', CACHE)
    saved.value = true
    window.clearTimeout(savedTimer)
    savedTimer = window.setTimeout(() => (saved.value = false), 600)
    toast.success(t('已保存 {p1} 项设置', { p1: res.applied.length }))
    if (res.notice) toast.info(res.notice)
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('保存失败'))
  } finally {
    saving.value = false
    showSpinner.value = false
    window.clearTimeout(spinnerTimer)
  }
}

/** 打开数据目录 */
async function revealDataDir() {
  try {
    const res = await api.revealDataDir()
    toast.success(t('已打开：{p1}', { p1: res.path }))
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('打开目录失败'))
  }
}

/**
 * 未保存就关窗会静默丢掉改动，这里加一层拦截。
 * 页面内切换导航由外壳负责，不做二次拦截，只保留「未保存」计数提示。
 */
function guardUnload(e: BeforeUnloadEvent) {
  if (!dirtyCount.value) return
  e.preventDefault()
  e.returnValue = ''
}

onMounted(() => {
  load()
  window.addEventListener('beforeunload', guardUnload)
})

onBeforeUnmount(() => {
  window.removeEventListener('beforeunload', guardUnload)
})
</script>

<template>
  <div>
    <WsPageHeader :title="t('系统设置')" :subtitle="t('默认参数与存储策略')">
      <WsPill v-if="dirtyCount" kind="warning" :text="t('{p1} 项未保存', { p1: dirtyCount })" />
      <WsButton size="sm" :loading="loading" @click="load()">{{ t('重新读取') }}</WsButton>
      <WsButton
        size="sm"
        variant="primary"
        :loading="showSpinner"
        :success="saved"
        @click="save()"
      >
        {{ saved ? t('已保存') : t('保存设置') }}
      </WsButton>
    </WsPageHeader>

    <div v-if="!loaded" class="columns-1 gap-4 lg:columns-2">
      <WsSkeleton v-for="i in 5" :key="i" :rows="4" :height="40" />
    </div>

    <div v-else class="columns-1 gap-4 lg:columns-2">

      <WsCard
        v-for="g in GROUPS"
        :key="g.title"
        class="mb-4 break-inside-avoid"
        :title="g.title"
        :hint="g.hint"
      >
        <div class="flex max-w-[560px] flex-col gap-4">
          <template v-for="f in g.fields" :key="f.key">
            <!-- 小节标题沿用卡片标题的字体格式（18px / 600 / ink-1），与左栏卡片名同档 -->
            <div v-if="f.section" class="mt-2 flex flex-col gap-2 border-t border-line pt-4">
              <div class="text-title font-semibold text-ink-1">{{ t(f.section) }}</div>
              <p v-if="f.sectionHint" class="text-meta leading-relaxed text-ink-3">
                {{ t(f.sectionHint) }}
              </p>
            </div>
            <WsField
              :label="t(f.label ?? '')"
              :hint="t(f.hint ?? '')"
              :error="fieldError(f)"
              :html-for="f.key"
              :inline="f.kind === 'switch'"
            >
              <template v-if="isDirty(f.key)" #action>
                <button
                  type="button"
                  class="text-meta text-ink-3 transition-colors hover:text-accent"
                  @click="restore(f.key)"
                >
                  {{ t('撤销') }}
                </button>
              </template>

              <!-- 下拉：语义固定的枚举项 -->
              <WsSelect
                v-if="f.kind === 'select'"
                :id="f.key"
                v-model="form[f.key]"
                :options="f.options"
                :invalid="Boolean(fieldError(f))"
              />

              <!-- 开关：是/否类配置，不用勾选框 -->
              <div v-else-if="f.kind === 'switch'" class="flex h-10 items-center">
                <WsSwitch :id="f.key" v-model="form[f.key]" :label="t(f.label ?? '')" />
              </div>

              <!-- 数值：范围约束写在控件右侧的单位后，越界时只红不留白 -->
              <WsInput
                v-else
                :id="f.key"
                v-model="form[f.key]"
                type="number"
                :min="f.min"
                :max="f.max"
                :step="f.step"
                :unit="f.unit"
                :invalid="Boolean(fieldError(f))"
                width="sm"
                @blur="touched[f.key] = true"
              />
            </WsField>
          </template>

          <!-- 数据目录：并入「模型更新」卡，标题沿用卡片标题格式，上方用分隔线断开 -->
          <div
            v-if="g.showDataDir"
            class="mt-2 flex max-w-[560px] flex-col gap-2 border-t border-line pt-4"
          >
            <div class="text-title font-semibold text-ink-1">{{ t('数据目录') }}</div>
            <p class="text-meta leading-relaxed text-ink-3">
              {{ t('任务产物、日志与模型缓存都落在这个目录下。') }}
            </p>
            <div class="flex h-10 items-center gap-2">
              <span class="min-w-0 flex-1 truncate font-mono text-meta text-ink-2" :title="dataDir">
                {{ dataDir || t('读取中…') }}
              </span>
              <WsButton size="sm" variant="ghost" @click="revealDataDir()">{{ t('查看') }}</WsButton>
            </div>
          </div>

        </div>
      </WsCard>

      <!-- 显示语言：纯前端偏好，不进 GROUPS，也不参与保存/撤销 -->
      <WsCard class="mb-4 break-inside-avoid" :title="t('显示语言')" :hint="t('切换后立即生效，无需重启。')">
          <div class="flex max-w-[560px] flex-col gap-3">
            <p class="text-meta leading-relaxed text-ink-3">
              {{
                t(
                  '界面显示语言。选择「跟随系统」时按系统语言自动匹配；系统语言不是简体中文、繁体中文或英文时，显示英文。',
                )
              }}
            </p>
            <div class="flex flex-wrap gap-2">
              <button
                v-for="o in langOptions"
                :key="o.value"
                type="button"
                class="h-9 rounded-md border px-3 text-body transition-colors"
                :class="
                  langPref === o.value
                    ? 'border-accent bg-accent-soft font-medium text-accent'
                    : 'border-line text-ink-2 hover:bg-hover hover:text-ink-1'
                "
                @click="setLang(o.value)"
              >
                {{ t(o.label) }}
              </button>
            </div>
          </div>
      </WsCard>
      <!-- 本机硬件：这台机器有什么，放在最后作为参考 -->
      <WsCard class="mb-4 break-inside-avoid" :title="t('本机硬件')" :hint="t('每次打开页面重新探测。')">
        <div v-if="!perf" class="text-meta text-ink-3">
          {{ t('硬件信息尚未探测到，先启动一次引擎，再回来看这页。') }}
        </div>
        <div v-else class="flex flex-col gap-5">
          <div class="flex flex-wrap items-center gap-x-3 gap-y-2">
            <WsPill :kind="meetKind" :text="meetText" />
            <span class="text-body text-ink-1">{{ t(perf.label) }}</span>
            <span class="text-meta text-ink-3">
              {{ t('并行推荐 {p1} 进程 / 上限 {p2}，对齐推荐 {p3} 进程', { p1: sliceRec, p2: sliceMax, p3: alignRec }) }}
            </span>
          </div>

          <div class="grid grid-cols-[64px_1fr] gap-x-4 gap-y-2">
            <template v-for="row in hwRows" :key="`hw-${row.item}`">
              <span class="text-meta text-ink-3">{{ row.item }}</span>
              <span class="text-body text-ink-1">{{ row.value }}</span>
            </template>
          </div>
        </div>
      </WsCard>

      <!-- 配置要求：软件要什么，逐项对照最低与推荐 -->
      <WsCard
        :title="t('配置要求')"
        :hint="t('最低配置是能跑起来的下限，推荐配置是跑得舒服的那一档。')"
      >
        <div v-if="!reqRows.length" class="text-meta text-ink-3">
          {{ t('要求表随硬件探测一起返回，先启动一次引擎，再回来看这页。') }}
        </div>
        <div v-else class="flex flex-col gap-5">
          <div class="grid grid-cols-[88px_1fr_1fr] gap-x-4 gap-y-2">
            <span></span>
            <span class="text-meta font-medium text-ink-2">{{ t('最低配置') }}</span>
            <span class="text-meta font-medium text-ink-2">{{ t('推荐配置') }}</span>
            <template v-for="r in reqRows" :key="`req-${r.item}`">
              <span class="text-meta text-ink-3">{{ r.item }}</span>
              <span class="text-meta text-ink-2" :title="r.note">{{ r.minimum }}</span>
              <span class="text-meta text-ink-1" :title="r.note">{{ r.recommended }}</span>
            </template>
          </div>

          <ul v-if="adviceList.length" class="flex flex-col gap-1.5 border-t border-line pt-4">
            <li
              v-for="(a, i) in adviceList"
              :key="`adv-${i}`"
              class="text-meta leading-relaxed text-ink-3"
            >
              {{ a }}
            </li>
          </ul>
        </div>
      </WsCard>

    </div>
  </div>
</template>
