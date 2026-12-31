/**
 * 界面多语言。
 *
 * 设计要点：
 * · 以「简体中文原文」为词条 key。源码里写的就是中文，包裹一层 t() 即完成接入，
 *   词条 key 与中文文案永远对得上，不会因为起变量名而错配。
 * · 三份语言文档各自独立：zh-CN.json / zh-TW.json / en.json，一份就是全站文案。
 *   新增语言只加一个 json + 一处 DICTS 条目。
 * · 取不到译文时回退简体中文，再退 step 到 key 本身，界面不会出现空白或 undefined。
 * · 默认语言按系统语言判定：系统语言是简体中文/繁体中文/英文时才用对应语言，
 *   其余一律英文。用户在系统设置里手选后记在 localStorage，选「跟随系统」则清掉。
 *
 * 维护规则见同目录 README.md，改文案或加功能时三份文档必须同步。
 */
import { computed, ref } from 'vue'

import en from './en.json'
import zhCN from './zh-CN.json'
import zhTW from './zh-TW.json'

export type Lang = 'zh-CN' | 'zh-TW' | 'en'
/** 用户选择：跟随系统，或锁定某一语言 */
export type LangPref = Lang | 'system'

/** 语言选择器选项。label 是词条 key（简体原文），渲染处用 t(o.label) 取当前语言写法，
 *  所以这里不写译文；这三条词条由 i18n-check.mjs 的 DYNAMIC_KEYS 白名单兜住静态校验。 */
export const LANG_OPTIONS: Array<{ value: LangPref; label: string }> = [
  { value: 'system', label: '跟随系统' },
  { value: 'zh-CN', label: '简体中文' },
  { value: 'zh-TW', label: '繁體中文' },
  { value: 'en', label: 'English' },
]

const STORAGE_KEY = 'ws-lang'

const DICTS: Record<Lang, Record<string, string>> = {
  'zh-CN': zhCN,
  'zh-TW': zhTW,
  en,
}

/**
 * 按系统语言判定默认语言。
 * 只看首选语言（navigator.languages[0]）：系统的第一语言不是这三种时，
 * 直接英文兜底，不再往后找一个能匹配的，避免出现「首选日语却显示中文」的错位。
 */
export function detectLang(): Lang {
  const tag = String(navigator.languages?.[0] ?? navigator.language ?? '').toLowerCase()
  if (tag.startsWith('zh')) {
    // 繁体区：台湾/香港/澳门，或显式 Hant（含 zh-Hant-CN 这种）
    return /hant|tw|hk|mo/.test(tag) ? 'zh-TW' : 'zh-CN'
  }
  if (tag.startsWith('en')) return 'en'
  return 'en'
}

function readPref(): LangPref {
  const stored = localStorage.getItem(STORAGE_KEY)
  if (stored === 'zh-CN' || stored === 'zh-TW' || stored === 'en') return stored
  return 'system'
}

const pref = ref<LangPref>(readPref())
const lang = computed<Lang>(() => (pref.value === 'system' ? detectLang() : pref.value))

function applyHtmlLang() {
  document.documentElement.lang = lang.value
}

/**
 * 取译文。key 就是简体中文原文。
 * 支持 {name} 占位符：t('已处理 {n} 个文件', { n: 3 })
 */
export function t(key: string, vars?: Record<string, string | number>): string {
  const dict = DICTS[lang.value]
  let text = dict[key] ?? DICTS['zh-CN'][key] ?? key
  if (vars) {
    for (const [name, value] of Object.entries(vars)) {
      text = text.split(`{${name}}`).join(String(value))
    }
  }
  return text
}

/** 切语言：'system' 表示跟随系统（清掉本地记录），其余为手动锁定 */
export function setLang(next: LangPref) {
  pref.value = next
  if (next === 'system') localStorage.removeItem(STORAGE_KEY)
  else localStorage.setItem(STORAGE_KEY, next)
  applyHtmlLang()
}

/** 外壳启动时调一次，把 html lang 对齐到当前语言 */
export function initI18n() {
  applyHtmlLang()
}

/**
 * 当前语言码。给非组件模块用（api client 拼 Accept-Language、SSE 拼 ?lang=），
 * 组件里直接用 useI18n() 的 lang。
 */
export function currentLang(): Lang {
  return lang.value
}

/** 组件里用：const { t, lang, pref, setLang } = useI18n() */
export function useI18n() {
  return { t, lang, pref, setLang, options: LANG_OPTIONS, detectLang }
}
