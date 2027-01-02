/**
 * 多语言词条校验。改文案或加功能后跑一遍：npm run i18n:check
 *
 * 查四件事：
 * 1. 源码里 t('...') 用到、但语言文档里没有的词条 —— 会退化成显示 key 本身，属必须修
 * 2. 语言文档里有、但源码已经不用的词条 —— 冗余，顺手清掉
 * 3. 繁体/英文文档相对简体缺的词条 —— 未翻译
 * 4. 英文译文过长的词条 —— 窄容器里容易截断或错位，需复核排版
 *
 * 任一类有问题都以非 0 退出，方便挂进构建流程。
 */
import fs from 'node:fs'
import path from 'node:path'

const ROOT = path.resolve(import.meta.dirname, '..')
const SRC = path.join(ROOT, 'src')
const I18N = path.join(SRC, 'i18n')
/**
 * 英文长度分档上限。窄容器（按钮、导航、表头、标签）放不下长英文，
 * 中文原文越短说明它越是短标签，英文留给它的余量也越小。
 * 长段说明可自然换行，不设上限。
 */
const EN_LIMIT_SHORT = 46 // 中文 ≤10 字：按钮 / 导航 / 表头
const EN_LIMIT_MID = 56 // 中文 11~20 字：提示句 / 卡片副标题
const EN_LIMIT_LONG = 0 // 中文 >20 字：段落说明，不卡长度

const readDict = (name) => JSON.parse(fs.readFileSync(path.join(I18N, name), 'utf8'))
const zhCN = readDict('zh-CN.json')
const zhTW = readDict('zh-TW.json')
const en = readDict('en.json')

/** 三语同形的词条不算漏译（语言自称、品牌、专有名词） */
const SAME_OK = new Set(['简体中文', '繁體中文', 'English', 'CrispASR', 'whisper'])

/**
 * 通过变量间接调用的词条，静态扫描抓不到 t('...') 字面量。
 * 两类：语言选择器的选项（t(o.label)）；以及各页把状态、档位、后端标签存成中文常量再 t(常量) 的映射表
 * （任务状态、环境检查等级、替换模式、精校档位、取材来源、后端厂商名等）。补进白名单避免误报。
 */
const DYNAMIC_KEYS = new Set([
  '跟随系统', '简体中文', '繁體中文', 'English',
  // 转写任务状态 / 批量任务状态
  '待开始', '排队中', '探测媒体', '解码音频', '推理中', '整理结果', '已完成', '失败', '已停止',
  '进行中', '等待引擎', '部分失败', '已取消', '已中断', '转写中', '已跳过',
  // 环境检查等级与总评
  '正常', '提示', '警告', '异常', '跳过', '全部正常', '基本正常', '存在警告', '存在异常',
  // 替换模式与候选分类
  '普通', '正则', '全词', '大小写', '连写差异', '品牌写法', '拼写近似',
  // 精校档位与说明
  '轻度', '标准', '强化', '只删纯语气词与结巴重复',
  '再加口头禅、无意义寒暄、自我纠正取后者', '再合并段内冗余重述、补全断句',
  // 取材来源
  '转写原文', '精校文本', '拿转写原文直接扫', '用精校后的文本，句子更干净；该任务没精校过会提示',
  // 语言与推理设备选项
  '自动', '自动检测', '中文', '英文', '日文', '韩文', '粤语',
  // 硬件后端名与说明
  'Vulkan（GPU 显卡推理）', 'AMD / Intel / NVIDIA 通用，走显卡',
  'CPU（处理器推理）', '不用显卡，纯处理器计算，兼容性最好',
  'CUDA（NVIDIA 显卡推理）', '仅 NVIDIA，需另装运行时', 'GPU（显卡）', 'CPU（处理器）',
  // 实时转写占位页的功能清单
  '麦克风与本地文件两种音频源', '环形缓冲与滑窗切分（窗口与重叠可调）',
  '实时文字面板，逐行淡入并自动滚动', 'transcript.jsonl 增量落盘，中断可续',
  'WASAPI 回环采集与 live.srt 定时重建', '悬浮置顶字幕窗（独立窗口）',
  '前置条件：process_supervisor 需支持 8081 第二实例',
  // 模型加载文案轮播
  '它赖床了一小会儿，正在被叫醒', '正在把权重搬进内存，马上就位',
  '伸个懒腰，很快就能开口说话', '别眨眼，它正在热身', '快好了，先搓搓手等一下',
  // 通用控件默认文案
  '请选择', '没有匹配的项', '多数情况保持默认即可。',
  // 后端返回的中文提示（前端 t() 包裹后按词条翻译）
  '未发现待固化的误识形态与音译', '该任务还没有精校稿。先跑一次自动精校，候选会随精校一起产出。',
  // 行业表下拉：label 由后端 domains 接口给，前端 t(d.label) 包裹
  '自动判定', 'AI 产品经理',
  // 面试素材分组标题：IV_STAGES / IV_TOPICS 常量，前端 t(g.label) 包裹
  '自我介绍', '项目讲述', '追问应对', '反问', '收尾', '通用', '其他',
  '方法论', '案例', '数据', '行业认知', '工具链',
])

const files = []
;(function walk(dir) {
  for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
    const p = path.join(dir, e.name)
    if (e.isDirectory()) {
      if (e.name !== 'i18n') walk(p)
    } else if (/\.(vue|ts)$/.test(e.name)) files.push(p)
  }
})(SRC)

// 反斜杠要先还原，否则 Windows 路径示例这类写成 D:\\\\xxx 的词条对不上文档
const unescape = (s) =>
  s.replace(/\\\\/g, '\u0000').replace(/\\(['"\\])/g, '$1').replace(/\\n/g, '\n').replace(/\\t/g, '\t').replace(/\u0000/g, '\\')
const used = new Map()
// translate 是 t 的别名（个别文件里 t 已被局部变量占用）
const T_CALL = /(?<![\w.$])(?:t|translate)\(\s*(['"])((?:\\.|(?!\1)[^\\])*)\1/g

for (const file of files) {
  const text = fs.readFileSync(file, 'utf8')
  for (const m of text.matchAll(T_CALL)) {
    const key = unescape(m[2])
    if (!used.has(key)) used.set(key, new Set())
    used.get(key).add(path.relative(ROOT, file))
  }
}

const missing = [...used.keys()].filter((k) => !(k in zhCN)).sort()
const unused = Object.keys(zhCN)
  .filter((k) => !used.has(k) && !DYNAMIC_KEYS.has(k))
  .sort()
const twMissing = Object.keys(zhCN).filter((k) => !(k in zhTW)).sort()
const enMissing = Object.keys(zhCN).filter((k) => !(k in en)).sort()
const enLimitOf = (k) => (k.length <= 10 ? EN_LIMIT_SHORT : k.length <= 20 ? EN_LIMIT_MID : EN_LIMIT_LONG)
const tooLong = Object.keys(en)
  .filter((k) => k.length <= 20 && (en[k] ?? '').length > enLimitOf(k))
  .sort((a, b) => en[b].length - en[a].length)
const extraTW = Object.keys(zhTW).filter((k) => !(k in zhCN)).sort()
const extraEN = Object.keys(en).filter((k) => !(k in zhCN)).sort()
const untranslated = Object.keys(en).filter(
  (k) => en[k] === k && /[\u4e00-\u9fa5]/.test(k) && !SAME_OK.has(k),
)

const section = (title, list, extra) => {
  if (!list.length) return 0
  console.log(`\n[${title}] ${list.length} 条`)
  for (const k of list.slice(0, 40)) {
    const where = extra?.(k)
    console.log(`  · ${k}${where ? `   ← ${where}` : ''}`)
  }
  if (list.length > 40) console.log(`  … 另有 ${list.length - 40} 条`)
  return list.length
}

console.log(`扫描 ${files.length} 个源文件，源码使用词条 ${used.size} 条；`
  + `简体 ${Object.keys(zhCN).length} / 繁体 ${Object.keys(zhTW).length} / 英文 ${Object.keys(en).length}`)

let bad = 0
bad += section('源码用到但文档缺失', missing, (k) => [...(used.get(k) ?? [])].join(', '))
bad += section('文档有但源码未用', unused)
bad += section('繁体缺译', twMissing)
bad += section('英文缺译', enMissing)
bad += section('繁体多出简中没有的词条', extraTW)
bad += section('英文多出简中没有的词条', extraEN)
bad += section('英文疑似未译', untranslated)
section('英文超长（窄容器可能截断，需复核排版）', tooLong, (k) => `${en[k].length} 字符`)

if (bad) {
  console.error(`\n校验未通过：${bad} 处需处理`)
  process.exit(1)
}
console.log('\n校验通过：三份语言文档与源码词条一致')
