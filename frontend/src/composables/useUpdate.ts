/**
 * 应用更新：启动时检查、下载进度轮询、调起安装向导。
 *
 * 弹窗外壳只挂一次，状态放模块作用域单例，避免多层 provide/inject。
 * 三处判断刻意保守：
 * · 检查失败（离线、GitHub 不通）静默处理，不弹错误，只写一条日志。更新是
 *   加分项，不能因为它失败去打扰正在干活的人。
 * · 只有 has_update 为真才弹窗；点过「取消更新」的版本后端会抑制。
 * · 下载完成后自动调起安装向导，但不静默替换程序本体（后端负责这件事）。
 */
import { reactive } from 'vue'

import { api } from '@/api/client'
import type { UpdateCheck, UpdateDownload } from '@/api/types'
import { useToast } from '@/composables/useToast'
import { t } from '@/i18n'

interface UpdateState {
  open: boolean
  checking: boolean
  check: UpdateCheck | null
  download: UpdateDownload | null
  installing: boolean
  error: string
}

const state = reactive<UpdateState>({
  open: false,
  checking: false,
  check: null,
  download: null,
  installing: false,
  error: '',
})

let pollTimer = 0

function stopPoll() {
  if (pollTimer) {
    window.clearInterval(pollTimer)
    pollTimer = 0
  }
}

/** 已下载字节的百分比，总量未知时按 0 处理 */
export function percentOf(d: UpdateDownload | null): number {
  if (!d || !d.total) return 0
  return Math.min(100, Math.round((d.received / d.total) * 100))
}

/** 查一次。force=true 绕过后端 6 小时缓存（设置页手动点检查时用） */
export async function checkForUpdate(force = false): Promise<UpdateCheck | null> {
  if (state.checking) return state.check
  state.checking = true
  state.error = ''
  try {
    const res = await api.updateCheck(force)
    state.check = res
    if (!res.ok) {
      state.error = res.error
      return res
    }
    if (res.has_update) state.open = true
    return res
  } catch (e) {
    state.error = (e as Error).message
    return null
  } finally {
    state.checking = false
  }
}

/** 外壳启动时调一次。延迟一点，别和后端就绪、首屏渲染抢带宽 */
export function bootUpdateCheck(delayMs = 2500) {
  window.setTimeout(() => {
    void checkForUpdate(false)
  }, delayMs)
}

/** 立即更新：起下载，然后轮询进度，完成即调起安装向导 */
export async function startUpdate() {
  const latest = state.check?.latest
  if (!latest) return
  state.error = ''
  try {
    const res = await api.updateDownload()
    state.download = res
    if (res.status === 'done') {
      await installUpdate()
      return
    }
    if (res.status === 'failed') {
      state.error = res.error || t('下载失败')
      return
    }
    stopPoll()
    pollTimer = window.setInterval(() => {
      void tickProgress()
    }, 900)
  } catch (e) {
    state.error = (e as Error).message
  }
}

async function tickProgress() {
  try {
    const d = await api.updateProgress()
    state.download = d
    if (d.status === 'done') {
      stopPoll()
      await installUpdate()
    } else if (d.status === 'failed') {
      stopPoll()
      state.error = d.error || t('下载失败')
    }
  } catch (e) {
    stopPoll()
    state.error = (e as Error).message
  }
}

async function installUpdate() {
  state.installing = true
  try {
    const res = await api.updateInstall()
    const toast = useToast()
    if (res.ok) {
      toast.success(res.message)
      closeDialog()
    } else {
      state.error = res.message
    }
  } catch (e) {
    state.error = (e as Error).message
  } finally {
    state.installing = false
  }
}

/** 取消更新：记下这个版本，同一版本下次启动不再弹 */
export async function cancelUpdate() {
  const latest = state.check?.latest
  closeDialog()
  if (!latest) return
  try {
    await api.updateSkip(latest)
    if (state.check) {
      state.check.has_update = false
      state.check.suppressed = true
    }
  } catch {
    /* 记录失败不影响关闭，下次可能还会弹 */
  }
}

export function closeDialog() {
  stopPoll()
  state.open = false
  state.download = null
  state.error = ''
}

export function useUpdate() {
  return {
    state,
    checkForUpdate,
    startUpdate,
    cancelUpdate,
    closeDialog,
    percentOf,
  }
}