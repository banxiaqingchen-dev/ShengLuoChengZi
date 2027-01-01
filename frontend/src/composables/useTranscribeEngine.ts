/**
 * 转写引擎卡的共享逻辑（转写页 / 批量任务页共用）。
 *
 * 两页挂的是同一张卡片（TranscribeEngineCard），因此状态与动作也只留一份：
 * 选引擎、whisper 服务启停、下载模型、选择转写模型弹窗。
 *
 * ★ 模型只有一个来源——站点全局默认模型（配置项 models.default_model）。
 *   这里不做批次级模型选择：批量页曾经的「批次级转写模型下拉」会让同一台机器
 *   出现两套模型口径（页面显示 large-v3、批次实际跑 small），已彻底删除。
 *   两页看到的「当前转写模型」永远是同一个全局模型。
 */
import { t } from '@/i18n'
import { computed, ref, watch } from 'vue'

import { api, ApiError } from '@/api/client'
import type { ModelEntry } from '@/api/types'
import { useToast } from '@/composables/useToast'
import { useAppStore } from '@/stores/app'

export type EngineKey = 'whisper' | 'crispasr'

/** 目录里查不到的模型按扩展名兜底归属引擎 */
function engineOf(m: ModelEntry): EngineKey {
  if (m.engine) return m.engine === 'crispasr' ? 'crispasr' : 'whisper'
  return m.name.endsWith('.gguf') ? 'crispasr' : 'whisper'
}
/** 强制对齐模型不是转写模型，不能出现在转写模型列表里 */
function isAligner(m: ModelEntry): boolean {
  return Boolean(m.aligner) || m.name.includes('forced-aligner')
}
function selectable(m: ModelEntry): boolean {
  return !m.vad && !isAligner(m)
}

export function useTranscribeEngine() {
  const toast = useToast()
  const app = useAppStore()

  const engineTab = ref<EngineKey>('whisper')
  const installedModels = ref<ModelEntry[]>([])
  const engineBusy = ref(false)
  /** 谁在加载：两个引擎卡片各显示自己的占位，避免共用一个 loading 时互相串文案 */
  const engineBusyKind = ref<'' | EngineKey>('')
  /**
   * 这一趟 busy 的方向：start 还是 stop。
   * 卡片上的提示文案与按钮文案都按它判，不拿「是否在服役」反推——
   * 启动成功的最后半秒 serving 已经翻真，按 serving 判会冒出「正在停止服务」。
   */
  const engineBusyAction = ref<'' | 'start' | 'stop'>('')
  const picker = ref<EngineKey | null>(null)
  const pickSelected = ref('')
  const pickBusy = ref(false)

  const whisperModels = computed(() =>
    installedModels.value.filter((m) => engineOf(m) === 'whisper' && selectable(m)),
  )
  const qwenModels = computed(() =>
    installedModels.value.filter((m) => engineOf(m) === 'crispasr' && selectable(m)),
  )
  const pickModels = computed(() =>
    picker.value === 'crispasr' ? qwenModels.value : whisperModels.value,
  )

  const whisperOnline = computed(() => Boolean(app.engines?.whisper?.running))
  const qwenActive = computed(() => app.activeEngine === 'crispasr')
  /**
   * CrispASR 是否在服役：它既是当前引擎，模型也真装进了内存。
   * 进程内库没有独立进程可看，只能靠 loaded_models 判；单看 active_engine
   * 会出现「模型已卸载、按钮还写着停止服务」这种停不下来的状态。
   */
  const qwenServing = computed(
    () => qwenActive.value
      && ((app.engines?.crispasr?.loaded_models?.length ?? 0) > 0
        || Boolean(app.engines?.crispasr?.working)),
  )
  /**
   * whisper 是否在服役：进程在跑，且当前默认引擎就是 whisper。
   * 「启动服务 / 停止服务」的文案必须按它判。running 只代表 8080 端口能连，
   * 上次运行遗留的孤儿进程同样算 running，按它判就会出现「当前引擎是
   * CrispASR，whisper 卡片却显示停止服务」这种自相矛盾的界面。
   */
  const whisperServing = computed(() => {
    const v = app.engines?.whisper?.serving
    if (typeof v === 'boolean') return v
    // 旧后端没有 serving 字段时的退路：在跑且默认引擎不是千问
    return whisperOnline.value && app.activeEngine !== 'crispasr'
  })
  /** 本机是否已有可选的千问转写模型（对齐模型不算） */
  const qwenHasModel = computed(() => qwenModels.value.length > 0)
  /** 当前转写模型按引擎各自记住，切换引擎后另一边仍显示自己的默认模型 */
  const whisperDefaultModel = computed(
    () => app.engines?.whisper?.default_model || whisperModels.value[0]?.name || '',
  )
  const qwenDefaultModel = computed(
    () => app.engines?.crispasr?.default_model || qwenModels.value[0]?.name || '',
  )

  /**
   * 首次拿到引擎状态时，标签跟随当前激活的引擎。
   * 只同步一次，之后用户手动切换标签不再被 5 秒轮询拉回去。
   */
  let tabSynced = false
  watch(
    () => app.engines,
    (v) => {
      if (tabSynced || !v) return
      engineTab.value = v.active_engine === 'crispasr' ? 'crispasr' : 'whisper'
      tabSynced = true
    },
    { immediate: true },
  )

  /** 切标签时刷新已安装模型。用户下载完模型回来，点一下标签即可刷新按钮状态 */
  function selectEngineTab(tab: EngineKey) {
    engineTab.value = tab
    if (tab === 'crispasr') void loadInstalled()
  }

  /** 没装千问模型时，引导到模型管理页的千问可用模型列表 */
  function gotoModelDownload() {
    app.gotoModels('crispasr')
  }

  function openPicker(which: EngineKey) {
    const list = which === 'crispasr' ? qwenModels.value : whisperModels.value
    if (list.length <= 1) return
    const preferred = which === 'crispasr' ? qwenDefaultModel.value : whisperDefaultModel.value
    pickSelected.value = list.find((m) => m.name === preferred)?.name ?? list[0]?.name ?? ''
    picker.value = which
  }
  function closePicker() {
    if (!pickBusy.value) picker.value = null
  }

  /** 上一次等待模型加载被挡下的原因（有任务在跑时后端拒绝动进程），空串表示不是这类失败 */
  const loadBlockedReason = ref('')

  /** 等引擎把选中的模型真的装起来：后端按新模型重启进程，冷加载要十几秒。 */
  async function waitEngineLoaded(name: string, timeoutMs = 180000): Promise<boolean> {
    loadBlockedReason.value = ''
    const deadline = Date.now() + timeoutMs
    while (Date.now() < deadline) {
      await app.refreshEngine(true)
      if (app.engines?.whisper?.loaded_model === name) return true
      // 有转写任务在跑时后端的同步会被挡下，再等也不会变。立刻退出并给出
      // 原因，否则用户只能盯着「正在加载 xxx」的倒计时等满三分钟。
      const running = Boolean(app.engines?.whisper?.running)
      const loaded = app.engines?.whisper?.loaded_model
      if (app.engines?.busy && running && loaded && loaded !== name) {
        loadBlockedReason.value =
          t('有转写任务在跑，引擎仍装着 {p1}。等任务结束，或先停止转写再换 {p2}', { p1: loaded, p2: name })
        return false
      }
      await new Promise((r) => window.setTimeout(r, 1500))
    }
    return false
  }

  /**
   * 等 whisper 进程真的停下。
   * 后端 /api/engine/stop 要同步等进程退出（最长十几秒）才返回，界面不能跟着干等：
   * 那段时间里服务其实一两秒就没了，按钮却还挂着「正在停止服务」，看着像卡死。
   * 所以只轮询轻量状态接口，按 serving 判真实状态，接口返回值只用来补报失败原因。
   */
  async function waitEngineStopped(timeoutMs = 8000): Promise<boolean> {
    const deadline = Date.now() + timeoutMs
    while (Date.now() < deadline) {
      await app.refreshEnginesOnly(true)
      if (!whisperServing.value) return true
      await new Promise((r) => window.setTimeout(r, 200))
    }
    return false
  }

  /** CrispASR 是进程内库：预加载完成后模型会进内存缓存，据此确认它真的装好了。 */
  async function waitCrispModelLoaded(name: string, timeoutMs = 180000): Promise<boolean> {
    const deadline = Date.now() + timeoutMs
    while (Date.now() < deadline) {
      await app.refreshEngine(true)
      if (app.engines?.crispasr?.loaded_models?.includes(name)) return true
      await new Promise((r) => window.setTimeout(r, 500))
    }
    return false
  }

  async function confirmPicker() {
    if (!pickSelected.value) return
    const picked = pickSelected.value
    const isWhisper = picker.value === 'whisper'
    pickBusy.value = true
    try {
      // 选哪个模型就把哪个模型装进引擎，不是等到开转写才换
      await api.modelsSetDefault(picked)
      // whisper 按新模型重启独立进程；crispasr 是进程内库，直接预加载进内存
      let ready: boolean
      if (isWhisper) {
        ready = await waitEngineLoaded(picked)
      } else {
        await api.enginePreload(picked)
        ready = await waitCrispModelLoaded(picked)
      }
      if (ready) {
        toast.success(t('转写模型已加载 {p1}', { p1: picked }))
      } else {
        // 被任务挡下时给准确原因，别让「仍在加载」这种含糊话糊过去
        toast.warning(loadBlockedReason.value || t('转写模型 {p1} 仍在加载，加载完成后再开始转写', { p1: picked }))
      }
      picker.value = null
    } catch (e) {
      toast.error(e instanceof ApiError ? e.message : t('设置失败'))
    } finally {
      pickBusy.value = false
    }
  }

  /**
   * 快速转写：启动 whisper 独立进程。
   * 若当前在用千问，先卸载千问模型并把默认模型切回 whisper。
   * 引擎切换是互斥的，两边都要释放对方已加载的模型（另一个方向见 startQwen）。
   */
  async function toggleWhisperService() {
    const action: 'start' | 'stop' = whisperServing.value ? 'stop' : 'start'
    engineBusy.value = true
    engineBusyKind.value = 'whisper'
    engineBusyAction.value = action
    try {
      if (whisperServing.value) {
        // 后端 stop 可能在「进程杀不掉」时返回 ok:false，不能一律报成功。
        // 不 await 等它返回：那里面要同步等进程退出，界面会被拖住十几秒。
        const stopper = api.engineStop().then(
          (r) => r as { ok?: boolean; message?: string },
          (e) => ({ ok: false, message: e instanceof Error ? e.message : '' }) as { ok?: boolean; message?: string },
        )
        const stopped = await waitEngineStopped()
        if (stopped) {
          // 端口已经关了就是真停了，按钮立刻翻回「启动服务」。
          // 后端的 ok:false 只在确实杀不掉时才追加报错，不让它拖住收尾。
          toast.success(t('whisper 服务已停止'))
          void stopper.then((r) => {
            if (r && r.ok === false) {
              toast.error(r.message || t('whisper 服务未能停止（端口仍被占用）'))
            }
          })
        } else {
          const r = await stopper
          toast.error(r?.message || t('whisper 服务未能停止（端口仍被占用）'))
        }
        void app.refreshEngine(true)
      } else {
        // 有任务在跑时后端拒绝动引擎进程，先把话说清楚：否则下面的 stop/start
        // 会白做一遍，最后只弹一句 409。
        if (app.engines?.busy) {
          toast.warning(t('有转写任务在跑，需等它停止转写或者你主动停止，再启动Whisper服务'))
          return
        }
        // 端口上可能挂着上次运行遗留的 whisper-server（装着别的模型）。
        // 不停干净就 start，会把旧进程当成就绪，界面显示已启动、模型还是旧的。
        if (whisperOnline.value) {
          const cleaner = api.engineStop().then(
            (r) => r as { ok?: boolean; message?: string },
            () => ({ ok: true }) as { ok?: boolean; message?: string },
          )
          const cleared = await waitEngineStopped()
          if (!cleared) {
            const r = await cleaner
            toast.error(r?.message || t('whisper 服务未能停止（端口仍被占用），已中止启动'))
            return
          }
        }
        if (qwenActive.value) await api.engineUnload()
        // 默认模型必须指回 whisper，否则 active_engine 还是 crisp，按钮文案不会翻
        if (app.activeEngine !== 'whisper') {
          const target =
            whisperModels.value.find((m) => m.name === whisperDefaultModel.value) ??
            whisperModels.value[0]
          if (target) await api.modelsSetDefault(target.name)
        }
        const started = await api.engineStart()
        if (started && started.ok === false) {
          // 后端启动超时或进程没起来时不能一律报成功，否则界面显示已启动、
          // 端口其实是空的，时间和状态就对不上
          toast.error(started.message || t('whisper 服务启动失败，请查看日志'))
          await app.refreshEngine(true)
          return
        }
        await app.refreshEngine(true)
        if (!whisperServing.value) {
          // 拿到真实状态再决定按钮文案：没真正起来就留在「启动服务」
          toast.error(t('whisper 服务未就绪，请稍后重试'))
          return
        }
        toast.success(t('whisper 服务已启动'))
      }
      await app.refreshEngine(true)
      // 同上：启动 whisper 服务后页签跟着回到快速转写
      if (app.activeEngine !== 'crispasr') engineTab.value = 'whisper'
    } catch (e) {
      toast.error(e instanceof ApiError ? e.message : t('操作失败'))
    } finally {
      engineBusy.value = false
      engineBusyKind.value = ''
      engineBusyAction.value = ''
    }
  }

  /** 精准转写：CrispASR 是进程内库，「启动服务」即把默认模型切到千问 */
  async function startQwen() {
    const target =
      qwenModels.value.find((m) => m.name === qwenDefaultModel.value) ?? qwenModels.value[0]
    if (!target) {
      toast.warning(t('请先在模型管理页下载千问模型'))
      return
    }
    engineBusy.value = true
    engineBusyKind.value = 'crispasr'
    engineBusyAction.value = 'start'
    try {
      // 两套引擎互斥：切到千问前先停掉 whisper-server，释放它已加载的模型与显存
      if (whisperOnline.value) {
        const r = await api.engineStop()
        if (r && r.ok === false) {
          // whisper 没停干净就切过去，两边一起占内存，直接中止并说出真实原因
          toast.error(r.message || t('whisper 服务未能停止（端口仍被占用），已中止切换'))
          return
        }
      }
      await api.modelsSetDefault(target.name)
      // CrispASR 是进程内库，不预加载的话 loaded_models 永远为空、提示行一闪而过
      await api.enginePreload(target.name)
      await app.refreshEngine(true)
      // 标签跟随实际引擎，否则切完仍停在 whisper 页签，看着像没生效
      engineTab.value = 'crispasr'
      const ready = await waitCrispModelLoaded(target.name)
      toast[ready ? 'success' : 'warning'](
        ready
          ? t('已切换到 CrispASR 引擎，模型已就绪：{p1}', { p1: target.name })
          : t('已切换到 CrispASR 引擎，模型 {p1} 仍在加载', { p1: target.name }),
      )
    } catch (e) {
      toast.error(e instanceof ApiError ? e.message : t('切换失败'))
    } finally {
      engineBusy.value = false
      engineBusyKind.value = ''
      engineBusyAction.value = ''
    }
  }

  /**
   * 精准转写：CrispASR 没有独立服务进程，「停止服务」= 卸载进程内已缓存的
   * 推理会话（后端 /api/engine/unload）。内存与显存立刻释放，下次转写按需
   * 重新加载；默认模型不动，所以重启页面仍是同一套引擎配置。
   */
  async function stopQwen() {
    // 有任务在跑时卸载模型会把正在推理的会话拆掉，说清楚原因再退出
    if (app.engines?.busy) {
      toast.warning(t('有转写任务在跑，需等它停止转写或者你主动停止，再停止 CrispASR 引擎'))
      return
    }
    engineBusy.value = true
    engineBusyKind.value = 'crispasr'
    engineBusyAction.value = 'stop'
    try {
      const r = await api.engineUnload()
      await app.refreshEngine(true)
      const freed = r?.unloaded?.length ?? 0
      toast.success(freed ? t('CrispASR 模型已卸载，内存已释放') : t('CrispASR 引擎已停止'))
    } catch (e) {
      toast.error(e instanceof ApiError ? e.message : t('操作失败'))
    } finally {
      engineBusy.value = false
      engineBusyKind.value = ''
      engineBusyAction.value = ''
    }
  }

  /** 卡片上那一个按钮管启停，按此刻是否在服役分流 */
  async function toggleQwenService() {
    if (qwenServing.value) return stopQwen()
    return startQwen()
  }

  async function loadInstalled() {
    try {
      const s = await api.modelsStatus()
      installedModels.value = (s.installed ?? []) as ModelEntry[]
    } catch {
      /* 后端未起时静默 */
    }
  }

  /** 站点此刻真正在用的引擎与模型 */
  const currentEngine = computed<EngineKey>(() =>
    app.activeEngine === 'crispasr' ? 'crispasr' : 'whisper',
  )
  const currentModel = computed(() =>
    currentEngine.value === 'crispasr' ? qwenDefaultModel.value : whisperDefaultModel.value,
  )

  /**
   * 把引擎和模型切回指定值（「回到原引擎和模型」用）。
   * 涉及引擎切换时，先让引擎卡把「正在启动引擎，冷启动约需十秒」显示出来，
   * 再由模型弹窗接上冷加载动画，最后确认模型真的装好了才返回 true。
   */
  async function applyEngineModel(engine: EngineKey, model: string): Promise<boolean> {
    const needSwitch = engine !== currentEngine.value
    engineBusy.value = true
    engineBusyKind.value = engine
    engineBusyAction.value = 'start'
    try {
      if (needSwitch) await new Promise((r) => window.setTimeout(r, 900))
      picker.value = engine
      pickSelected.value = model
      pickBusy.value = true
      // 两套引擎互斥：切回 whisper 先卸千问，切回千问先停 whisper-server
      if (engine === 'whisper') {
        if (qwenActive.value) await api.engineUnload()
      } else if (whisperOnline.value) {
        await api.engineStop()
      }
      await api.modelsSetDefault(model)
      let ready: boolean
      if (engine === 'whisper') {
        await api.engineStart()
        ready = await waitEngineLoaded(model)
      } else {
        await api.enginePreload(model)
        ready = await waitCrispModelLoaded(model)
      }
      engineTab.value = engine
      await app.refreshEngine(true)
      if (!ready) toast.warning(t('模型 {p1} 仍在加载，加载完成后再开始转写', { p1: model }))
      return ready
    } catch (e) {
      toast.error(e instanceof ApiError ? e.message : t('切回原引擎和模型失败'))
      return false
    } finally {
      pickBusy.value = false
      engineBusy.value = false
      engineBusyKind.value = ''
      engineBusyAction.value = ''
      picker.value = null
    }
  }

  return {
    engineTab,
    installedModels,
    whisperModels,
    qwenModels,
    pickModels,
    whisperOnline,
    whisperServing,
    qwenActive,
    qwenServing,
    qwenHasModel,
    whisperDefaultModel,
    qwenDefaultModel,
    engineBusy,
    engineBusyKind,
    engineBusyAction,
    picker,
    pickSelected,
    pickBusy,
    selectEngineTab,
    gotoModelDownload,
    openPicker,
    closePicker,
    confirmPicker,
    toggleWhisperService,
    toggleQwenService,
    startQwen,
    loadInstalled,
    currentEngine,
    currentModel,
    applyEngineModel,
  }
}