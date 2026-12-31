<script setup lang="ts">
/**
 * 应用外壳：左侧栏导航 + 顶栏 + 内容区。
 *
 * 导航分两组（工作区 / 配置），每项一个线性图标。分组靠留白与
 * 一行小标签区分，不加装饰线、不加卡片。
 */
import { computed, onMounted } from 'vue'

import WsButton from '@/components/WsButton.vue'
import WsIcon from '@/components/WsIcon.vue'
import UpdateDialog from '@/components/UpdateDialog.vue'
import WsToast from '@/components/WsToast.vue'
import type { IconName } from '@/components/WsIcon.vue'
import { bootUpdateCheck } from '@/composables/useUpdate'
import { currentLang, initI18n, useI18n } from '@/i18n'
import { DEV_PAGES, PAGES, useAppStore } from '@/stores/app'
import type { PageKey } from '@/stores/app'
import { useJobStore } from '@/stores/job'
import { useNoteStore } from '@/stores/note'
import { usePolishStore } from '@/stores/polish'

import BatchView from '@/views/BatchView.vue'
import EnvView from '@/views/EnvView.vue'
import HardwareView from '@/views/HardwareView.vue'
import ModelsView from '@/views/ModelsView.vue'
import RealtimeView from '@/views/RealtimeView.vue'
import ReplaceView from '@/views/ReplaceView.vue'
import SettingsView from '@/views/SettingsView.vue'
import TranscribeView from '@/views/TranscribeView.vue'

const app = useAppStore()
const job = useJobStore()
const polish = usePolishStore()
const note = useNoteStore()
const { t } = useI18n()

const VIEWS: Record<PageKey, unknown> = {
  transcribe: TranscribeView,
  batch: BatchView,
  replace: ReplaceView,
  realtime: RealtimeView,
  env: EnvView,
  hardware: HardwareView,
  models: ModelsView,
  settings: SettingsView,
}

/** 导航图标：全站同一套线性图标，逐个页面固定一个，不加第二层含义 */
const PAGE_ICONS: Record<PageKey, IconName> = {
  transcribe: 'mic',
  batch: 'layers',
  replace: 'edit',
  realtime: 'broadcast',
  env: 'terminal',
  hardware: 'cpu',
  models: 'box',
  settings: 'sliders',
}

const currentView = computed(() => VIEWS[app.page])
const currentLabel = computed(() => t(PAGES.find((p) => p.key === app.page)?.label ?? ''))
const workPages = PAGES.filter((p) => p.group === 'work')
const configPages = PAGES.filter((p) => p.group === 'config')

function isDev(key: PageKey) {
  return DEV_PAGES.includes(key)
}

onMounted(() => {
  initI18n()
  app.init()
  // 笔记是后台任务：外壳启动时先把当前任务的状态与正文拉一次，再按需开表。
  // 这样生成中切走再切回、甚至刷新页面，进度都接着走，不会出现空框。
  void bootNote()
  // 精校同样是后台任务：启动时先拉一次状态，跑到一半切走再回来也能接上。
  void bootPolish()
  // 程序自身更新：延迟几秒再查，别和首屏渲染、后端就绪抢带宽。
  // 有新版才弹窗，检查失败（离线、GitHub 不通）静默，不打扰正在干活的人。
  bootUpdateCheck()
  // 关闭页面或窗口时请求卸载千问模型。sendBeacon 在页面卸载阶段仍可发出，
  // 但它带不了自定义头，语言只能走 query 传给后端中间件；
  // 后端 lifespan 退出时也有一层兜底（桌面窗模式未必触发 beforeunload）。
  window.addEventListener('beforeunload', () => {
    if (navigator.sendBeacon) {
      navigator.sendBeacon(`/api/engine/unload?lang=${encodeURIComponent(currentLang())}`)
    }
  })
})

async function bootNote() {
  const jobId = job.jobId
  if (!jobId) return
  await note.hydrate(jobId)
  note.ensurePolling()
}

async function bootPolish() {
  const jobId = job.jobId
  if (!jobId) return
  await polish.hydrate(jobId)
  polish.ensurePolling()
}
</script>

<template>
  <div class="flex h-full bg-canvas text-ink-1">
    <!-- ── 左侧栏 ────────────────────────────────────── -->
    <aside
      class="ws-sidebar flex shrink-0 flex-col border-r border-line bg-surface"
      :aria-label="t('主导航')"
    >
      <div class="flex h-14 items-center gap-2 px-4">
        <img src="/logo.svg" alt="" class="h-8 w-8 shrink-0 rounded-md" />
        <span class="text-body font-semibold tracking-tight">{{ t('声落成字') }}</span>
      </div>

      <nav class="flex-1 overflow-y-auto px-2 py-2">
        <p class="px-2 pt-2 pb-2 text-meta font-medium text-ink-3">{{ t('工作区') }}</p>
        <div class="flex flex-col gap-1">
          <button
            v-for="p in workPages"
            :key="p.key"
            type="button"
            class="ws-nowrap-safe relative flex h-10 w-full items-center gap-2 rounded-md px-2 text-left text-body transition-colors"
            :class="
              app.page === p.key
                ? 'bg-accent-soft font-medium text-accent'
                : 'text-ink-2 hover:bg-hover hover:text-ink-1'
            "
            @click="app.goto(p.key)"
          >
            <!-- 选中态由底色、字重、左侧指示条三重确认，不靠单项颜色变化 -->
            <span
              v-if="app.page === p.key"
              class="absolute top-1/2 left-0 h-4 w-[2px] -translate-y-1/2 rounded-full bg-accent"
              aria-hidden="true"
            />
            <WsIcon :name="PAGE_ICONS[p.key]" :size="20" />
            <span class="ws-nav-label min-w-0 flex-1 truncate">{{ t(p.label) }}</span>
            <span v-if="isDev(p.key)" class="text-meta text-ink-3">{{ t('开发中') }}</span>
          </button>
        </div>

        <p class="px-2 pt-6 pb-2 text-meta font-medium text-ink-3">{{ t('配置') }}</p>
        <div class="flex flex-col gap-1">
          <button
            v-for="p in configPages"
            :key="p.key"
            type="button"
            class="ws-nowrap-safe relative flex h-10 w-full items-center gap-2 rounded-md px-2 text-left text-body transition-colors"
            :class="
              app.page === p.key
                ? 'bg-accent-soft font-medium text-accent'
                : 'text-ink-2 hover:bg-hover hover:text-ink-1'
            "
            @click="app.goto(p.key)"
          >
            <span
              v-if="app.page === p.key"
              class="absolute top-1/2 left-0 h-4 w-[2px] -translate-y-1/2 rounded-full bg-accent"
              aria-hidden="true"
            />
            <WsIcon :name="PAGE_ICONS[p.key]" :size="20" />
            <span class="ws-nav-label min-w-0 flex-1 truncate">{{ t(p.label) }}</span>
          </button>
        </div>
      </nav>

      <!-- 当前引擎状态：只给一行状态点和一句说明，不套卡片 -->
      <div class="border-t border-line px-4 py-4">
        <div class="flex items-center gap-2">
          <span
            class="h-2 w-2 shrink-0 rounded-full"
            :style="{ background: app.engineOnline ? 'var(--ws-success)' : 'var(--ws-ink-3)' }"
          />
          <span class="ws-wrap-ok min-w-0 flex-1 truncate text-meta font-medium" :title="app.engineLabel">
            {{ app.engineLabel }}
          </span>
        </div>
        <p class="ws-wrap-ok mt-2 truncate text-meta text-ink-3" :title="app.engineHint">
          {{ app.engineHint }}
        </p>
        <!-- 仅 whisper 需要独立进程；千问是进程内库，不显示启停按钮以免误解 -->
        <WsButton
          v-if="app.engineNeedsProcess && app.activeEngineInfo?.installed"
          class="mt-4"
          size="sm"
          block
          :variant="app.engineOnline ? 'secondary' : 'primary'"
          :loading="app.engineBusy"
          @click="app.toggleEngine()"
        >
          {{ app.engineOnline ? t('停止服务') : t('启动服务') }}
        </WsButton>
      </div>
    </aside>

    <!-- ── 右侧主区 ──────────────────────────────────── -->
    <div class="flex min-w-0 flex-1 flex-col">
      <header
        class="flex h-14 shrink-0 items-center justify-between gap-4 border-b border-line bg-surface px-6"
      >
        <div class="flex min-w-0 items-center gap-2">
          <span class="text-body font-medium text-ink-1">{{ currentLabel }}</span>
          <span v-if="isDev(app.page)" class="text-meta text-ink-3">{{ t('开发中') }}</span>
        </div>
        <div class="flex items-center gap-2">
          <span v-if="app.version" class="text-meta text-ink-3">v{{ app.version }}</span>
          <WsButton size="sm" variant="ghost" @click="app.toggleTheme()">
            <WsIcon :name="app.isDark ? 'sun' : 'moon'" />
            {{ app.isDark ? t('浅色') : t('深色') }}
          </WsButton>
        </div>
      </header>

      <main class="min-w-0 flex-1 overflow-auto">
        <div class="mx-auto w-full max-w-[1360px] px-6 pt-6 pb-10">
          <component :is="currentView" />
        </div>
      </main>
    </div>

    <!-- 更新提示：有新版才渲染，挂在 body 上覆盖整窗 -->
    <UpdateDialog />

    <WsToast />
  </div>
</template>
