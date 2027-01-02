<script setup lang="ts">
/**
 * 媒体转写页。
 *
 * 文件来源统一为「本地路径」：打包态用原生文件对话框取路径，开发态可粘贴路径。
 * 不再上传文件副本，不占数据目录空间。
 *
 * ★ 任务状态存在全局 store（stores/job.ts），不放本组件。
 *   页面切换会卸载组件，若状态只在本组件内，切回来就全空、看起来像转写被终止。
 *   进度推进由后端常驻心跳负责，与前端是否连着无关。
 */
import { t } from '@/i18n'
import { computed, onMounted, ref, watch } from 'vue'

import { api, ApiError } from '@/api/client'
import type { GlossaryDomainOption, JobStatus, UploadResult } from '@/api/types'
import WsButton from '@/components/WsButton.vue'
import TranscribeEngineCard from '@/components/TranscribeEngineCard.vue'
import TranscribeParamsCard from '@/components/TranscribeParamsCard.vue'
import WsCard from '@/components/WsCard.vue'
import WsEmpty from '@/components/WsEmpty.vue'
import WsInput from '@/components/WsInput.vue'
import WsModelLoading from '@/components/WsModelLoading.vue'
import WsPageHeader from '@/components/WsPageHeader.vue'
import WsPill from '@/components/WsPill.vue'
import WsProgressRing from '@/components/WsProgressRing.vue'
import { useToast } from '@/composables/useToast'
import { persistedRef } from '@/composables/persisted'
import { useTranscribeEngine } from '@/composables/useTranscribeEngine'
import { useAppStore } from '@/stores/app'
import { useJobStore } from '@/stores/job'

/** 推理硬件提示。GPU 只显示一种；CPU 按能否取到核心数/线程数分三种措辞 */
const deviceText = computed(() => {
  const s = job.snap
  if (!s || !s.active || !s.kind) return ''
  if (s.kind === 'gpu') return t('GPU推理中')
  const parts: string[] = []
  if (s.cores > 0) parts.push(t('{p1}核心', { p1: s.cores }))
  if (s.threads > 0) parts.push(t('{p1}超线程', { p1: s.threads }))
  if (!parts.length) return t('CPU推理中')
  return t('CPU推理中，当前{p1}参与', { p1: parts.join(t('和')) })
})

const toast = useToast()
const job = useJobStore()
const app = useAppStore()

const STATUS_TEXT: Record<JobStatus, string> = {
  idle: '待开始',
  pending: '排队中',
  probing: '探测媒体',
  converting: '解码音频',
  queued: '排队中',
  inferring: '推理中',
  parsing: '整理结果',
  done: '已完成',
  error: '失败',
  cancelled: '已停止',
}

// ── 媒体文件 ────────────────────────────────────────────
const localPath = ref('')
const inspecting = ref(false)
const starting = ref(false)

/** 桌面窗/打包态才有原生文件对话框（pywebview 注入 js_api） */
const hasNativePicker = ref(false)
function detectNativePicker() {
  hasNativePicker.value = Boolean(
    (window as unknown as { pywebview?: { api?: { choose_media_file?: unknown } } }).pywebview
      ?.api?.choose_media_file,
  )
}

/** 点击选择区域：调系统文件对话框，拿到路径后直接读取媒体信息 */
async function pickNative() {
  const bridge = (
    window as unknown as { pywebview?: { api?: { choose_media_file?: () => Promise<string> } } }
  ).pywebview?.api
  if (!bridge?.choose_media_file) return
  try {
    const picked = await bridge.choose_media_file()
    if (picked) {
      localPath.value = picked
      await useLocalPath()
    }
  } catch {
    toast.error(t('选择文件失败'))
  }
}

/** 直接引用本地路径作为转写源，不复制进数据目录 */
async function useLocalPath() {
  const p = localPath.value.trim().replace(/^"|"$/g, '')
  if (!p) {
    toast.warning(t('请填写文件完整路径'))
    return
  }
  inspecting.value = true
  try {
    const res = await api.inspectMedia(p)
    job.reset({
      upload_id: 'local',
      filename: res.filename,
      path: res.path,
      media: res.media,
    } as UploadResult)
    streamIdx.value = res.media.audio_streams?.[0]?.index ?? 0
    toast.success(t('已引用本地文件：{p1}', { p1: res.filename }))
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('读取失败'))
  } finally {
    inspecting.value = false
  }
}

// ── 识别方式（快速 / 精准）──────────────────────────────
/**
 * 引擎区的状态与动作全部收在 useTranscribeEngine：批量任务页挂的是同一张卡片、
 * 同一套逻辑，两页看到的「当前转写模型」都是站点全局默认模型。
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
  currentEngine: engineNow,
  currentModel: modelNow,
  applyEngineModel,
} = useTranscribeEngine()

// ── 任务状态 ────────────────────────────────────────────
const busy = computed(() => Boolean(job.snap?.active))
const percent = computed(() => job.snap?.percent ?? 0)
const statusText = computed(() =>
  job.snap ? t(STATUS_TEXT[job.snap.status] ?? job.snap.status) : t('待开始'),
)
const statusKind = computed<'success' | 'warning' | 'danger' | 'info' | 'muted'>(() => {
  const s = job.snap?.status
  if (!s || s === 'idle') return 'muted'
  if (s === 'done') return 'success'
  if (s === 'error') return 'danger'
  if (s === 'cancelled') return 'warning'
  return 'info'
})
const canStart = computed(() => Boolean(job.upload) && !busy.value && !starting.value)
const streams = computed(() => job.upload?.media.audio_streams ?? [])

/** 统一时间格式 HH:MM:SS，超过 999 秒也不会退化成一串秒数 */
function formatClock(sec: number): string {
  if (!Number.isFinite(sec) || sec < 0) sec = 0
  const total = Math.floor(sec)
  return [Math.floor(total / 3600), Math.floor((total % 3600) / 60), total % 60]
    .map((n) => String(n).padStart(2, '0'))
    .join(':')
}

/** 真实时钟（电脑本地时间）：同一天只显示时分秒，跨天补月日；0 值返回空串 */
function formatWall(ts: number): string {
  if (!Number.isFinite(ts) || ts <= 0) return ''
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

/** 任务真实开始时间（转写开始时 computer 的当前时间），未开始为空串 */
const startedClock = computed(() => formatWall(job.snap?.started_at ?? 0))
/** 任务真实结束时间，未结束时为空串，界面据此整项不显示 */
const finishedClock = computed(() => formatWall(job.snap?.finished_at ?? 0))

function humanSize(bytes: number): string {
  if (!bytes) return ''
  const mb = bytes / 1024 / 1024
  return mb >= 1024 ? `${(mb / 1024).toFixed(2)} GB` : `${mb.toFixed(1)} MB`
}

// 转写参数记住上次选择。音轨索引跟具体文件绑定，不持久化
const translate = persistedRef('translate-en', false)
const keepAudio = persistedRef('keep-audio', false)
/** 行业表：空串＝按源目录与标题自动判定 */
const glossaryDomain = persistedRef('glossary-domain', '')
const domainOptions = ref<GlossaryDomainOption[]>([])
async function loadDomainOptions() {
  try {
    domainOptions.value = await api.glossaryDomains()
  } catch {
    domainOptions.value = []
  }
}
const vad = persistedRef('vad', true)
/** 千问专用：是否启用强制对齐，关闭后时间轴变粗但明显更快 */
const align = persistedRef('align-enabled', true)
/**
 * 术语提示词：中英混说时引擎的整段语言判定会把英文判成中文再按音素解码，
 * 于是 vibecoding 变成「外比扣丁」。把英文术语写进提示词即可显著纠正。
 * Whisper 走 whisper-server 的 prompt，CrispASR 走 sess.set_ask，两者共用本字段。
 */
const termPrompt = persistedRef('term-prompt', '')
const TERM_PROMPT_MAX = 600
/**
 * 3.6.6 起「术语提示词」输入框不再显示在媒体转写页。
 * 只摘入口，不摘能力：termPrompt 仍会读本地已存的值并作为 initial_prompt 下发，
 * 想恢复显示把这里改回 true 即可。
 */
const TERM_PROMPT_UI = false
const streamIdx = ref(0)
/** 音轨下拉的选项：序号必须保持数值，后端 audio_stream_index 是整型 */
const streamOptions = computed(() =>
  streams.value.map((s) => ({
    value: s.index,
    label: s.language ? t('音轨 {p1} · {p2}', { p1: s.index, p2: s.language }) : t('音轨 {p1}', { p1: s.index }),
  })),
)
const isQwen = computed(() => app.activeEngine === 'crispasr')

async function start() {
  if (!job.upload || !job.upload.path) return
  starting.value = true
  try {
    const res = await api.createJob({
      source_path: job.upload.path,
      reuse_cache: true,
      options: {
        language: 'auto',
        translate: translate.value,
        audio_stream_index: streamIdx.value,
        keep_audio: keepAudio.value,
        domain: glossaryDomain.value,
        vad: vad.value,
        initial_prompt: termPrompt.value.trim().slice(0, TERM_PROMPT_MAX),
        temperature: 0,
        beam_size: -1,
        model_id: '',
        align: align.value,
      },
    })
    job.attach(res.job_id, res.snapshot, res.cached)
    if (res.cached) toast.info(t('命中缓存，直接复用上次结果'))
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('启动失败'))
  } finally {
    starting.value = false
  }
}

async function stop() {
  if (!job.jobId) return
  try {
    await api.cancelJob(job.jobId)
    toast.info(t('已请求停止'))
    await job.sync()
  } catch {
    toast.error(t('停止失败'))
  }
}

async function refresh() {
  if (!job.jobId) return
  try {
    job.snap = await api.snapshot(job.jobId)
    if (job.snap.has_result) await job.loadResult(job.jobId)
  } catch {
    toast.error(t('刷新失败'))
  }
}

/** 在资源管理器中打开该任务产物所在文件夹 */
async function revealFiles() {
  if (!job.jobId) {
    toast.warning(t('请先完成一次转写'))
    return
  }
  try {
    const res = await api.revealArtifacts(job.jobId)
    toast.success(t('已打开：{p1}', { p1: res.path }))
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('打开文件夹失败'))
  }
}

onMounted(() => {
  void job.sync()
  void loadInstalled()
  void loadDomainOptions()
  // pywebview 的 js_api 注入时机不确定：立即查一次，监听 ready 事件，再兜底延时一次
  detectNativePicker()
  window.addEventListener('pywebviewready', detectNativePicker)
  window.setTimeout(detectNativePicker, 1200)
})
</script>

<template>
  <div>
    <WsPageHeader :title="t('媒体转写')" :subtitle="t('本地运行，媒体文件不出本机')">
      <WsPill :kind="statusKind" :text="statusText" />
      <WsButton v-if="job.jobId" size="sm" variant="ghost" @click="refresh()">{{ t('刷新状态') }}</WsButton>
    </WsPageHeader>

    <div class="grid grid-cols-1 gap-4 lg:grid-cols-[minmax(0,2fr)_minmax(0,3fr)]">
      <!-- ── 左列 ── -->
      <div class="flex flex-col gap-4">
        <WsCard :title="t('媒体文件')">
          <!-- 打包态：点击区域直接打开系统文件对话框，拿到路径即用，不上传副本 -->
          <button
            v-if="hasNativePicker"
            type="button"
            class="flex w-full flex-col items-center justify-center gap-2 rounded-md border border-dashed border-line-strong px-4 py-8 text-center transition-colors hover:bg-hover"
            :disabled="inspecting"
            @click="pickNative()"
          >
            <span class="text-meta font-medium text-ink-1">
              {{ inspecting ? t('正在读取文件…') : t('点击选择音频或视频文件') }}
            </span>
            <span class="text-meta text-ink-3">{{ t('支持 mp3 / wav / m4a / mp4 / mkv 等') }}</span>
          </button>

          <!-- 开发态：浏览器拿不到文件真实路径，保留粘贴输入便于快速测试 -->
          <div v-else class="flex flex-col gap-2">
            <div class="flex items-center gap-2">
              <WsInput
                v-model="localPath"
                :placeholder="t('D:\\视频\\会议记录.mp4')"
                width="full"
                @keyup.enter="useLocalPath()"
              />
              <WsButton size="sm" :loading="inspecting" @click="useLocalPath()">{{ t('读取') }}</WsButton>
            </div>
            <p class="text-meta leading-relaxed text-ink-3">
              {{ t('开发模式：粘贴文件完整路径，直接读取源文件，不复制进数据目录。') }}
            </p>
          </div>

          <div v-if="job.upload" class="mt-4 border-t border-line pt-4">
            <p class="truncate text-meta font-medium">{{ job.upload.filename }}</p>
            <p class="mt-2 text-meta text-ink-2">
              {{ t('时长 {p1}', { p1: formatClock(job.upload.media.duration) }) }}
              <template v-if="job.upload.media.size_bytes">
                · {{ humanSize(job.upload.media.size_bytes) }}
              </template>
              <template v-if="streams.length"> · {{ t('{p1} 条音轨', { p1: streams.length }) }}</template>
            </p>
          </div>
        </WsCard>

        <TranscribeParamsCard
          v-model:stream-idx="streamIdx"
          v-model:translate="translate"
          v-model:vad="vad"
          v-model:align="align"
          v-model:keep-audio="keepAudio"
          v-model:domain="glossaryDomain"
          :domains="domainOptions"
          :stream-options="streamOptions"
          :is-qwen="isQwen"
          id-prefix="tr"
        >
          <template #actions>
            <WsButton variant="primary" :disabled="!canStart" :loading="starting" @click="start()">
              {{ t('开始转写') }}
            </WsButton>
            <WsButton v-if="busy" variant="danger" @click="stop()">{{ t('停止转写') }}</WsButton>
          </template>
        </TranscribeParamsCard>

        <WsCard :title="t('转写结果')">
          <p
            v-if="job.snap?.source_note"
            class="mb-2 text-body font-bold leading-relaxed text-ink-1"
          >
            {{ job.snap.source_note }}
          </p>
          <div
            v-if="job.resultText"
            class="ws-text-panel max-h-[300px] overflow-auto rounded-md bg-subtle px-4 py-4"
          >
            {{ job.resultText }}
          </div>
          <WsEmpty v-else :text="t('转写完成后，全文会显示在这里')" />

          <div
            v-if="job.snap?.has_result"
            class="mt-4 flex flex-wrap items-center justify-between gap-2"
          >
            <span class="text-meta text-ink-2">{{ t('已保存为：TXT SRT VTT JSON 详细JSON') }}</span>
            <WsButton size="sm" @click="revealFiles()">{{ t('查看文件') }}</WsButton>
          </div>
        </WsCard>
      </div>

      <!-- ── 右列 ── -->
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

        <WsCard v-if="TERM_PROMPT_UI" :title="t('术语提示词')">
          <p class="text-meta leading-relaxed text-ink-3">
            {{ t('转写为文本时可能会出现部分术语错误，如（vibecoding →「Web Coding」）。 写在这里的术语，Whisper 与 CrispASR 引擎都按你输入的术语原样输出。 没有术语表不影响转写，后续可以到【文本精校】功能使用（术语归一）和（术语固化）替换术语，或使用（文本替换）修改。') }}
          </p>
          <textarea
            v-model="termPrompt"
            rows="3"
            spellcheck="false"
            class="ws-text-panel mt-2 w-full resize-y rounded-md border border-line bg-subtle px-4 py-2 text-body leading-relaxed text-ink-1 outline-none focus:border-accent"
            :placeholder="t('例如：vibecoding、prompt、RAG、MCP、Cursor、Figma')"
          />
          <div class="mt-2 flex items-center justify-between gap-4">
            <span class="text-meta text-ink-3">
              {{ t('{p1} / {p2} 字（提示窗口有限，术语按重要性排序）', { p1: termPrompt.length, p2: TERM_PROMPT_MAX }) }}
            </span>
            <WsButton v-if="termPrompt" size="sm" @click="termPrompt = ''">{{ t('清空') }}</WsButton>
          </div>
        </WsCard>

        <WsCard :title="t('转写进度')">
          <div class="flex flex-wrap items-center justify-center gap-6 py-2">
            <WsProgressRing
              :percent="percent"
              :label="statusText"
              :sub="
                job.snap && job.snap.elapsed
                  ? t('已用 {p1}', { p1: formatClock(job.snap.elapsed) }) +
                    (job.snap.eta > 0 ? t(' · 预计剩 {p1}', { p1: formatClock(job.snap.eta) }) : '')
                  : t('尚未开始')
              "
            />
            <div class="min-w-[150px] flex-1">
              <p class="text-meta text-ink-2">{{ job.snap?.detail || t('等待开始') }}</p>
              <p v-if="deviceText" class="mt-2 text-meta font-medium text-ink-2">
                {{ deviceText }}
              </p>
              <!-- 真实起止时间：开始时显示开始时间，转写结束写入 finished_at 后才出现结束时间 -->
              <p
                v-if="startedClock"
                class="mt-2 flex flex-wrap items-center gap-x-4 text-meta text-ink-2"
              >
                <span>{{ t('开始时间 {p1}', { p1: startedClock }) }}</span>
                <span v-if="finishedClock">{{ t('结束时间 {p1}', { p1: finishedClock }) }}</span>
              </p>
              <p class="mt-2 text-meta text-ink-3">
                <template v-if="job.snap?.error">{{ job.snap.error }}</template>
                <template v-else-if="job.snap?.duration">
                  {{ t('媒体时长 {p1}', { p1: formatClock(job.snap.duration) }) }}
                </template>
                <template v-else>{{ t('选择文件并点击开始转写') }}</template>
              </p>
            </div>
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
          <div
            v-if="pickBusy"
            class="absolute inset-0 z-10 flex items-center justify-center bg-surface"
          >
            <WsModelLoading :model="pickSelected" />
          </div>
        </div>
      </div>
    </Teleport>

  </div>
</template>
