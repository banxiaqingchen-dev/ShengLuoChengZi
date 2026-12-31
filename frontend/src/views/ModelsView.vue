<script setup lang="ts">
/**
 * 模型管理页。
 *
 * 两个区块：可点击切换的引擎状态、按引擎过滤的可用模型目录。
 * 已安装模型区块按要求停用（代码保留在模板注释里）。
 * 千问模型不随安装包分发，需要用户在此页点下载按需获取。
 */
import { t } from '@/i18n'
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'

import { api, ApiError } from '@/api/client'
import type { CatalogModel, DownloadTask, EngineInfo, EnginesResponse, ModelEntry } from '@/api/types'
import WsButton from '@/components/WsButton.vue'
import WsCard from '@/components/WsCard.vue'
import WsEmpty from '@/components/WsEmpty.vue'
import WsPageHeader from '@/components/WsPageHeader.vue'
import WsPill from '@/components/WsPill.vue'
import WsSkeleton from '@/components/WsSkeleton.vue'
import { useToast } from '@/composables/useToast'
import { cacheGet, cacheSet } from '@/composables/viewCache'
import { useAppStore } from '@/stores/app'

const toast = useToast()
const app = useAppStore()

/**
 * 缓存放在模块作用域（composables/viewCache），不能写在 <script setup> 里——
 * 那个块每次组件挂载都会重新执行，缓存就成了每次新建的空对象。
 */
interface ModelsCache {
  engines?: EnginesResponse
  available?: CatalogModel[]
  installed?: ModelEntry[]
  downloads?: DownloadTask[]
  defaultModel?: string
}
const CACHE: ModelsCache = cacheGet<ModelsCache>('models') ?? {}

function saveCache() {
  CACHE.engines = engines.value
  CACHE.available = available.value
  CACHE.installed = installed.value
  CACHE.downloads = downloads.value
  CACHE.defaultModel = defaultModel.value
  cacheSet('models', CACHE)
}

const EMPTY_ENGINES: EnginesResponse = {
  default_model: '',
  active_engine: '',
  whisper: { label: 'whisper.cpp', exe: '', installed: false, running: false, formats: ['.bin'] },
  crispasr: { label: 'CrispASR', exe: '', installed: false, running: false, formats: ['.gguf'] },
}

const engines = ref<EnginesResponse>(CACHE.engines ?? EMPTY_ENGINES)
const available = ref<CatalogModel[]>(CACHE.available ?? [])
const installed = ref<ModelEntry[]>(CACHE.installed ?? [])
const downloads = ref<DownloadTask[]>(CACHE.downloads ?? [])
const defaultModel = ref(CACHE.defaultModel ?? '')
/** 只有「没有任何缓存」的首次进入才显示骨架 */
const loading = ref(!CACHE.available)
const busyKey = ref('')
const deletingKey = ref('')
const checking = ref(false)

/** 主动向模型源比对 ETag / 文件大小，把「有新版本」刷出来 */
async function checkUpdates() {
  checking.value = true
  try {
    const res = await api.modelsCheckUpdates()
    const n = Number(res.update_count || 0)
    const added = Number(res.new_model_count || 0)
    if (n) toast.info(t('发现 {p1} 个模型有更新，可在列表中点「立即更新」', { p1: n }))
    else if (added) toast.info(t('发现 {p1} 个新模型', { p1: added }))
    else toast.success(t('所有模型已是最新'))
    await refreshAll()
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('检查更新失败，请检查网络或镜像配置'))
  } finally {
    checking.value = false
  }
}

let poll: number | undefined

const installedNames = computed(() => new Set(installed.value.map((m) => m.name)))

/** 可用模型按上方选中的引擎过滤，默认展示 whisper.cpp */
const selectedEngine = ref<'whisper' | 'crispasr'>('whisper')
const filteredAvailable = computed(() =>
  available.value.filter((m) => m.engine === selectedEngine.value),
)

/** 对齐模型只补时间轴，前端单独给它一枚「字幕对齐模型」徽章 */
function isAligner(m: CatalogModel): boolean {
  return m.filename.includes('forced-aligner')
}

/** 千问等 GGUF 模型需要 CrispASR 引擎，未安装时禁用下载并提示 */
function engineReady(m: CatalogModel): boolean {
  if (m.engine === 'crispasr') return Boolean(engines.value.crispasr?.installed)
  return Boolean(engines.value.whisper?.installed)
}

/**
 * 引擎状态三态：未安装 / 使用中 / 就绪 · 空闲。
 * 同一时刻只有一个引擎真正在用（默认模型决定），所以未选中的引擎即便底层进程还在，
 * 也只显示「就绪 · 空闲」——不能和「使用中」并列出现「运行中」，否则会被理解成两个引擎同时在跑。
 */
function engineState(e?: EngineInfo): { kind: 'success' | 'warning' | 'danger' | 'info' | 'muted'; text: string } {
  if (!e?.installed) return { kind: 'danger', text: t('未安装') }
  // 转写时会同步加载模型，因此「待加载」没有意义，统一显示「使用中」
  if (e.active) return { kind: 'success', text: t('使用中') }
  return { kind: 'muted', text: t('就绪 · 空闲') }
}

function taskOf(key: string): DownloadTask | undefined {
  return downloads.value.find((d) => d.key === key)
}

function isDownloading(key: string): boolean {
  const t = taskOf(key)
  return Boolean(t && ['pending', 'downloading', 'verifying'].includes(t.status))
}

function pctOf(key: string): number {
  const t = taskOf(key)
  if (!t || !t.total_bytes) return 0
  return Math.min(100, Math.round((t.done_bytes / t.total_bytes) * 100))
}

function humanMb(mb: number): string {
  return mb >= 1024 ? `${(mb / 1024).toFixed(2)} GB` : `${Math.round(mb)} MB`
}

async function refreshAll() {
  // 已有数据时不显示骨架（二次进入时后台静默刷新）
  if (!available.value.length) loading.value = true
  try {
    const [eng, status] = await Promise.all([api.engines(), api.modelsStatus()])
    engines.value = eng
    available.value = (status.available ?? []) as CatalogModel[]
    installed.value = (status.installed ?? []) as ModelEntry[]
    downloads.value = (status.downloads ?? []) as DownloadTask[]
    defaultModel.value = String(status.default_model ?? '')
    // 写回缓存，供下次进入直接渲染（不显示骨架）
    saveCache()
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('读取模型信息失败'))
  } finally {
    loading.value = false
  }
}

async function refreshDownloads() {
  try {
    const res = await api.modelsDownloads()
    downloads.value = res.downloads
    // 有任务刚完成时刷新列表
    const done = res.downloads.find((d) => d.status === 'done' && !installedNames.value.has(d.filename))
    if (done) await refreshAll()
  } catch {
    /* 轮询失败静默 */
  }
}

async function startDownload(m: CatalogModel) {
  if (!engineReady(m)) {
    toast.warning(t('该模型需要 {p1} 引擎，请先按下方指引安装引擎', { p1: m.engine_label }))
    return
  }
  busyKey.value = m.key
  try {
    await api.modelsDownload(m.key)
    toast.info(t('已开始下载 {p1}（约 {p2}）', { p1: m.use, p2: humanMb(m.total_mb) }))
    await refreshDownloads()
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('下载启动失败'))
  } finally {
    busyKey.value = ''
  }
}

async function cancelDownload(key: string) {
  try {
    await api.modelsCancelDownload(key)
    toast.info(t('已请求取消下载'))
  } catch {
    toast.error(t('取消失败'))
  }
}

/** 删除已安装模型。名字含路径穿越时后端会拒绝。 */
async function removeModel(m: CatalogModel) {
  deletingKey.value = m.key
  try {
    const res = await api.modelsDelete(m.filename)
    toast.success(res.message || t('已删除 {p1}', { p1: m.filename }))
    await refreshAll()
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('删除失败'))
  } finally {
    deletingKey.value = ''
  }
}

/*
 * 已安装模型区块停用后，设默认模型的入口移到转写页「选择转写模型」弹窗。
async function setDefault(m: ModelEntry) {
  try {
    await api.modelsSetDefault(m.name)
    defaultModel.value = m.name
    toast.success(t('默认模型已设为 {p1}', { p1: m.name }))
  } catch (e) {
    toast.error(e instanceof ApiError ? e.message : t('设置失败'))
  }
}
*/

onMounted(async () => {
  // 转写页「下载模型」带过来的引擎提示，消费一次后清空
  if (app.modelEngineHint) {
    selectedEngine.value = app.modelEngineHint
    app.modelEngineHint = null
  }
  await refreshAll()
  poll = window.setInterval(refreshDownloads, 1000)
})
onBeforeUnmount(() => {
  if (poll) window.clearInterval(poll)
})
</script>

<template>
  <div>
    <WsPageHeader :title="t('模型管理')" :subtitle="t('下载、安装与默认模型选择')">
      <div class="flex items-center gap-2">
        <WsButton size="sm" :loading="checking" @click="checkUpdates()">{{ t('检查更新') }}</WsButton>
        <WsButton size="sm" :loading="loading" @click="refreshAll()">{{ t('刷新') }}</WsButton>
      </div>
    </WsPageHeader>

    <!-- ── 当前默认模型 → 实际走哪个引擎 ── -->
    <div
      class="mb-4 flex flex-wrap items-center gap-2 rounded-md bg-subtle px-4 py-2 text-meta text-ink-2"
    >
      <span>{{ t('当前默认模型') }}</span>
      <span class="font-medium text-ink-1">{{ engines.default_model || t('未设置') }}</span>
      <span>{{ t('· 转写实际走') }}</span>
      <WsPill kind="accent" :text="engines.active_engine || t('未知')" />
    </div>

    <!-- ── 引擎状态：点击卡片切换下方可用模型的引擎归属 ── -->
    <div class="mb-4 grid grid-cols-1 gap-4 md:grid-cols-2">
      <WsCard
        dense
        :title="t('whisper.cpp 引擎')"
        class="cursor-pointer transition-colors"
        :class="selectedEngine === 'whisper'
          ? '!border-accent !bg-accent-soft'
          : ''"
        @click="selectedEngine = 'whisper'"
      >
        <div class="flex items-center justify-between">
          <WsPill
            :kind="engineState(engines.whisper).kind"
            :text="engineState(engines.whisper).text"
          />
        </div>
      </WsCard>

      <WsCard
        dense
        :title="t('CrispASR 引擎')"
        class="cursor-pointer transition-colors"
        :class="selectedEngine === 'crispasr'
          ? '!border-accent !bg-accent-soft'
          : ''"
        @click="selectedEngine = 'crispasr'"
      >
        <div class="flex items-center justify-between">
          <WsPill
            :kind="engineState(engines.crispasr).kind"
            :text="engineState(engines.crispasr).text"
          />
        </div>
        <div v-if="!engines.crispasr?.installed" class="mt-2 rounded-md bg-warning-bg px-2 py-2">
          <p class="text-body leading-relaxed text-warning">{{ engines.crispasr?.hint }}</p>
          <a
            v-if="engines.crispasr?.download_page"
            :href="engines.crispasr.download_page"
            target="_blank"
            rel="noreferrer"
            class="mt-2 inline-block text-meta font-medium text-accent underline"
            >{{ t('查看 CrispASR 项目') }}</a
          >
        </div>
      </WsCard>
    </div>

    <!-- ── 可用模型 ── -->
    <WsCard
      :title="t('可用模型')"
      :hint="selectedEngine === 'crispasr'
        ? t('CrispASR 引擎推荐使用 qwen3-asr 模型，不随安装包分发，需要时点下载获取。')
        : t('Whisper.cpp 引擎模型，随包内置 base 模型，base 模型效果相对差，建议下载更大的模型')"
      class="mb-4"
    >
      <WsSkeleton v-if="loading && !available.length" :rows="4" :height="56" />
      <div v-else-if="!filteredAvailable.length" class="text-meta text-ink-2">{{ t('没有可下载的模型') }}</div>
      <div v-else class="flex flex-col gap-2">
        <div
          v-for="m in filteredAvailable"
          :key="m.key"
          class="rounded-md border border-line px-4 py-2"
        >
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex min-w-0 items-center gap-2">
              <span class="truncate text-meta font-medium">{{ m.filename }}</span>
              <!-- 引擎徽章与推荐徽章按要求隐藏；对齐模型单独标一枚 -->
              <WsPill v-if="isAligner(m)" kind="info" :text="t('字幕对齐模型')" />
            </div>
            <div class="flex items-center gap-2">
              <span class="text-meta text-ink-3">{{ humanMb(m.total_mb) }}</span>
              <!-- 下载中：进度 + 取消 -->
              <template v-if="isDownloading(m.key)">
                <span class="text-meta text-accent">{{ pctOf(m.key) }}%</span>
                <WsButton size="sm" variant="ghost" @click="cancelDownload(m.key)">{{ t('取消') }}</WsButton>
              </template>
              <!-- 已下载：有更新时直接给「立即更新」，点击覆盖为远端最新版 -->
              <template v-else-if="m.installed">
                <WsButton
                  v-if="m.has_update"
                  size="sm"
                  variant="primary"
                  :loading="busyKey === m.key || isDownloading(m.key)"
                  @click="startDownload(m)"
                >
                  {{ t('立即更新') }}
                </WsButton>
                <WsPill v-else kind="success" :text="t('已安装')" />
                <WsButton
                  size="sm"
                  variant="ghost"
                  :loading="deletingKey === m.key"
                  @click="removeModel(m)"
                >
                  {{ t('删除') }}
                </WsButton>
              </template>
              <!-- 未下载：下载 -->
              <template v-else>
                <WsButton
                  size="sm"
                  variant="primary"
                  :loading="busyKey === m.key"
                  :disabled="!engineReady(m)"
                  @click="startDownload(m)"
                >
                  {{ t('下载') }}
                </WsButton>
              </template>
            </div>
          </div>
          <p class="mt-2 text-meta text-ink-2">
            {{ m.use }}
            <template v-if="m.languages"> · {{ m.languages }}</template>
            <template v-if="m.quantization"> · {{ m.quantization }}</template>
            <template v-if="m.sidecars.length"> · {{ t('含 {p1} 个配套文件', { p1: m.sidecars.length }) }}</template>
          </p>
          <p
            v-if="m.note"
            class="mt-2 text-body leading-relaxed"
            :class="isAligner(m) ? 'text-accent' : 'text-ink-3'"
          >
            {{ m.note }}
          </p>
          <div v-if="isDownloading(m.key)" class="mt-2 h-1 overflow-hidden rounded-full bg-subtle">
            <div
              class="h-full rounded-full bg-accent transition-all"
              :style="{ width: pctOf(m.key) + '%' }"
            />
          </div>
        </div>
      </div>
    </WsCard>

    <!--
      已安装模型区块按要求停用，保留代码便于需要时恢复。
      注意：原区块内含 HTML 注释，若整段注释需一并去掉内层注释标记，避免提前闭合。
    <WsCard :title="t('已安装模型')" :hint="t('共 {p1} 个', { p1: installed.length })">
      <WsSkeleton v-if="loading && !installed.length" :rows="3" :height="40" />
      <WsEmpty
        v-else-if="!installed.length"
        :text="t('还没有已安装的模型')"
        :hint="t('从上方可用模型列表点下载')"
      />
      <div v-else class="flex flex-col gap-2">
        <div
          v-for="m in installed"
          :key="m.name"
          class="flex flex-wrap items-center justify-between gap-2 rounded-md border border-line px-4 py-2"
        >
          <div class="flex min-w-0 items-center gap-2">
            <span class="truncate text-meta">{{ m.name }}</span>
            <WsPill v-if="m.name === defaultModel" kind="accent" :text="t('默认')" />
            <WsPill v-if="m.aligner" kind="info" :text="t('对齐工具')" />
            <WsPill v-if="m.engine_label" kind="muted" :text="m.engine_label" />
          </div>
          <div class="flex items-center gap-2">
            <span class="text-meta text-ink-3">{{ Math.round(m.size_mb) }} MB</span>
            <WsButton
              v-if="m.name !== defaultModel && !m.aligner"
              size="sm"
              variant="ghost"
              @click="setDefault(m)"
            >
              {{ t('设为默认') }}
            </WsButton>
          </div>
        </div>
      </div>
    </WsCard>
    -->
  </div>
</template>
