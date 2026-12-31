/**
 * 全局应用状态：主题、当前页、引擎状态。
 *
 * 页面切换用 hash 同步（#/transcribe），既能 URL 直达又不引入 vue-router。
 */
import { defineStore } from 'pinia'
import { computed, ref } from 'vue'

import { api } from '@/api/client'
import { t } from '@/i18n'
import type { EngineInfo, EngineStatus, EnginesResponse } from '@/api/types'

export type PageKey =
  | 'transcribe'
  | 'batch'
  | 'replace'
  | 'realtime'
  | 'env'
  | 'hardware'
  | 'models'
  | 'settings'

export const PAGES: Array<{ key: PageKey; label: string; group: 'work' | 'config' }> = [
  { key: 'transcribe', label: '媒体转写', group: 'work' },
  { key: 'batch', label: '批量转写', group: 'work' },
  { key: 'replace', label: '文本精校', group: 'work' },
  // 「实时转写」自 3.6.6 起不再对外开放：入口从导航移除，直接输 #/realtime
  // 会被 readHash 判为未知页回落到媒体转写。视图组件保留，恢复时把这一行加回来即可。
  { key: 'env', label: '环境检查', group: 'config' },
  { key: 'hardware', label: '硬件性能', group: 'config' },
  { key: 'models', label: '模型管理', group: 'config' },
  { key: 'settings', label: '系统设置', group: 'config' },
]

/** 尚未实现功能的页面，界面上打「开发中」标记 */
export const DEV_PAGES: PageKey[] = []

const THEME_KEY = 'ws-theme'
const PAGE_KEYS = PAGES.map((p) => p.key)

function readHash(): PageKey {
  const raw = window.location.hash.replace(/^#\/?/, '')
  return (PAGE_KEYS as string[]).includes(raw) ? (raw as PageKey) : 'transcribe'
}

export const useAppStore = defineStore('app', () => {
  const stored = localStorage.getItem(THEME_KEY)
  const theme = ref<'light' | 'dark'>(
    stored === 'dark' || stored === 'light'
      ? stored
      : window.matchMedia('(prefers-color-scheme: dark)').matches
        ? 'dark'
        : 'light',
  )
  const page = ref<PageKey>(readHash())
  const engine = ref<EngineStatus | null>(null)
  /** 两类引擎的完整状态（含当前默认引擎 active_engine） */
  const engines = ref<EnginesResponse | null>(null)
  const engineBusy = ref(false)
  const version = ref('')
  /** 从转写页「下载模型」跳转过来时，模型管理页应默认选中哪个引擎 */
  const modelEngineHint = ref<'whisper' | 'crispasr' | null>(null)

  const isDark = computed(() => theme.value === 'dark')

  /** 当前默认模型实际走的引擎 */
  const activeEngine = computed<'whisper' | 'crispasr'>(() =>
    engines.value?.active_engine === 'crispasr' ? 'crispasr' : 'whisper',
  )

  const activeEngineInfo = computed<EngineInfo | undefined>(() =>
    engines.value ? engines.value[activeEngine.value] : undefined,
  )

  /**
   * 当前引擎是否可用。
   * whisper 看端口（需要外部进程）；crispasr 是进程内库，装了即在线，
   * 不能因为 8080 没起来就误判为离线。
   */
  const engineOnline = computed(() => {
    const info = activeEngineInfo.value
    if (!info?.installed) return false
    if (activeEngine.value === 'crispasr') return true
    return Boolean(info.running)
  })

  /** 只有 whisper 需要独立进程，才谈得上「启动/停止服务」 */
  const engineNeedsProcess = computed(() => activeEngine.value === 'whisper')

  /** 侧栏状态文案 */
  const engineLabel = computed(() => {
    // 首次探测完成前不要急着报「未安装」，否则会闪一下错误状态
    if (!engines.value) return t('引擎状态检测中')
    const info = activeEngineInfo.value
    if (!info?.installed) {
      return t(activeEngine.value === 'crispasr' ? t('CrispASR 引擎未安装') : t('whisper 引擎未安装'))
    }
    if (activeEngine.value === 'crispasr') return t('CrispASR 引擎 · 就绪')
    return t(info.running ? t('whisper 引擎 · 在线') : t('whisper 引擎 · 离线'))
  })

  /** 侧栏补充说明 */
  const engineHint = computed(() => {
    if (!engines.value) return t('正在读取…')
    const info = activeEngineInfo.value
    if (!info?.installed) return t('请在模型管理页查看安装指引')
    if (activeEngine.value === 'crispasr') {
      // CrispASR 是进程内库，没有独立进程；「启动服务」的实际语义是加载模型，所以这里报模型加载态。
      const loaded = info.loaded_models ?? []
      return loaded.length ? t('已加载 {p1}', { p1: loaded.join(' / ') }) : t('进程内运行 · 未加载模型')
    }
    if (!info.running) return t('未启动')
    // backend / model 只存在于 whisper 的详细状态里。
    // 模型取进程实际加载的那个：换模型时后端会按所选模型重启，两者应一致。
    const st = engine.value
    const loaded = st?.loaded_model ?? st?.model ?? info.loaded_model ?? null
    const parts = [st?.backend, loaded].filter(Boolean)
    return parts.length ? parts.join(' · ') : t('运行中')
  })

  function applyTheme() {
    document.documentElement.classList.toggle('dark', theme.value === 'dark')
    localStorage.setItem(THEME_KEY, theme.value)
  }

  function toggleTheme() {
    theme.value = theme.value === 'dark' ? 'light' : 'dark'
    applyTheme()
  }

  function goto(next: PageKey) {
    if (page.value === next) return
    page.value = next
    window.location.hash = `#/${next}`
  }

  /** 跳到模型管理页并预选引擎（一次性提示，由目标页消费） */
  function gotoModels(engine: 'whisper' | 'crispasr') {
    modelEngineHint.value = engine
    if (page.value === 'models') return
    goto('models')
  }

  let refreshing = false
  /** 每发一次状态请求就自增，用来丢弃乱序返回的旧快照 */
  let enginesSeq = 0
  /**
   * 只拉引擎主状态，不连带的第二段请求。
   * 启停收尾要按这个高频轮询：/api/engine 那段在端口刚关时每次要探活 1~3 秒，
   * 一起拉会把一轮轮询拖到好几秒，按钮就跟不上真实状态。
   */
  async function refreshEnginesOnly(force = false) {
    if (refreshing && !force) return
    refreshing = true
    const seq = ++enginesSeq
    let next: typeof engines.value = null
    try {
      next = await api.engines()
    } catch {
      next = null
    } finally {
      refreshing = false
    }
    // 启停时轮询与定时刷新会并发，慢的那个晚回来会把新状态盖回旧值
    // （表现就是服务已经停了、按钮又跳回「停止服务」），只认最后一次发出的结果
    if (seq === enginesSeq) engines.value = next
  }

  async function refreshEngine(force = false) {
    // 防重入：后端响应慢时不堆叠请求（历史上 engines 首次探测要 1.5 秒）
    // force：启停收尾必须拿到真实状态，防重入会把这一次刷新吞掉，
    // 界面就会停在旧快照上，按钮与后端状态对不上
    await refreshEnginesOnly(force)
    // whisper 的后端/模型细节另取，失败不影响主状态
    try {
      engine.value = await api.engine()
    } catch {
      engine.value = null
    }
  }

  async function refreshVersion() {
    try {
      version.value = (await api.health()).version
    } catch {
      /* 后端未起时静默 */
    }
  }

  async function toggleEngine() {
    // 只有 whisper 需要独立进程；crispasr 是进程内库，没有启停概念
    if (engineBusy.value || !engineNeedsProcess.value) return
    engineBusy.value = true
    try {
      if (engineOnline.value) await api.engineStop()
      else await api.engineStart()
    } finally {
      engineBusy.value = false
      await refreshEngine()
    }
  }

  function init() {
    applyTheme()
    window.addEventListener('hashchange', () => {
      page.value = readHash()
    })
    void refreshEngine()
    void refreshVersion()
    // 引擎状态轮询：5 秒一次。间隔不宜太密——该端点要读硬件状态，
    // 过密会与上传/转写请求争抢后端事件循环，实测能把上传拖慢一倍以上
    window.setInterval(() => void refreshEngine(), 5000)
  }

  return {
    theme, page, engine, engines, engineBusy, version, modelEngineHint,
    isDark, engineOnline, activeEngine, activeEngineInfo,
    engineNeedsProcess, engineLabel, engineHint,
    toggleTheme, goto, gotoModels, refreshEngine, refreshEnginesOnly, refreshVersion, toggleEngine, init,
  }
})
