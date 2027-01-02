"""内置术语词典：形态固化 + 音译拦截（core 层，纯函数，无副作用）。

与 core.termfix 的分工：
- termfix 只吃本文自身，解决「同一术语在这一篇里被写成几种形态」的自投票统一；
- glossary 吃外部正确答案（内置词表 + 用户词表），解决「这一篇里全都写错了」：
  氛围编程 → Vibe Coding、WebCoding → Vibe Coding、
  Pass → PaaS、Reg → RAG，前两类是形态与音译误识，后两类是近形误识。

两级置信度（决定能不能自动改）：
- auto：错得没有歧义（中文音译、连写拆错、多词被并成一词、缩写小写化），
  转写出口直接改写，不需要用户确认；
- guard：形态与某个常用英文词同形（Pass / Reg / coiling / agent / token），
  只有在「本文出现过正确写法」或「命中处邻域出现该术语的搭配词」时才改写，
  否则只进建议清单，等用户在替换页确认，避免把 pass the word 改成 PaaS。

提示词自举（音译拦截的上游）：把词表里最容易被音译的术语拼成 initial_prompt /
CrispASR set_ask 文本，让引擎一开始就倾向于输出英文原形，从源头减少音译。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Optional

__all__ = [
    "TIER_AUTO",
    "TIER_GUARD",
    "GlossaryEntry",
    "DEFAULT_ENTRIES",
    "entries_from_config",
    "apply_segments",
    "prompt_terms",
    "augment_prompt",
    "protect_keys",
    "strip_prompt_leak",
    "LEAK_MIN_RUN",
]

TIER_AUTO = "auto"
TIER_GUARD = "guard"

_SPLIT_RE = re.compile(r"[\s_\-]+")
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
# 两处同一术语之间只隔空白/顿号这类分隔符时，视为重复（「rag 拉格」「RAG、RAG」）
_DUP_GAP_RE = re.compile(r"^[\s、/／,，·]{0,3}$")
_REGEX_META_RE = re.compile(r"[\\\[\]()?*+|^$.{}\-]")
#: 与 termfix 保持一致的开场语：同一段引导语喂给两个引擎
PROMPT_HEAD = "以下是本次音频中的专有名词与英文术语，请统一输出英文原形，不要音译成汉字："
#: 最高优先级的三个术语：提示词列表与可固化清单里一律排在最前
PRIORITY_KEYS = ("vibecoding", "paas", "rag")


def _priority_rank(canonical: str) -> int:
    key = _SPLIT_RE.sub("", str(canonical or "").strip()).lower()
    return PRIORITY_KEYS.index(key) if key in PRIORITY_KEYS else len(PRIORITY_KEYS)


@dataclass(frozen=True)
class GlossaryEntry:
    """一条术语：标准写法 + 需要被改写过来的形态。"""

    canonical: str
    #: 需要改写成 canonical 的形态，元素是正则片段（英文大小写不敏感）
    variants: tuple = ()
    tier: str = TIER_AUTO
    #: guard 级的邻域证据词：命中处前后 8 字内出现其一，才认定是术语
    contexts: tuple = ()
    tag: str = ""
    #: 是否进 whisper 的「提示词自举」清单（224 token 前文窗口，装不下多少）
    prompt: bool = False
    #: 是否进 qwen3 的「热词偏置」通道（system turn，不吃前文窗口，容量大）
    #: 与 prompt 分开两个标记：同一条术语可能在一条通道里有害、在另一条里有用
    hotword: bool = True
    #: 行业归属。general 是跨行业基底表，任何任务都参与；其余只在对应行业
    #: 任务里参与。72.4% 的英文术语只出现在单份稿里，全局表收不下，只能按行业分。
    domain: str = "general"

    @property
    def key(self) -> str:
        """写法的归一键：忽略大小写与分隔符（vibe coding / VibeCoding 同键）。"""
        return _SPLIT_RE.sub("", self.canonical.strip()).lower()


def _e(canonical: str, variants: Iterable[str], tier: str = TIER_AUTO,
       contexts: Iterable[str] = (), tag: str = "ai", prompt: bool = False,
       hotword: bool = True, domain: str = "general") -> GlossaryEntry:
    return GlossaryEntry(canonical=canonical, variants=tuple(variants), tier=tier,
                         contexts=tuple(contexts), tag=tag, prompt=prompt,
                         hotword=hotword, domain=domain)


# ── 内置词表 ───────────────────────────────────────────────
# 排序不代表优先级：编译时会按片段长度降序排，保证「Prompt Engineering」先于
# 「Prompt」命中，不会把长术语拆成两半。
DEFAULT_ENTRIES: tuple = (
    # AI / 大模型（本次实测的形态误识 + 音译全部在这一组）
    _e("Vibe Coding", (
        "氛围编程", "氛围式编程", "氛围式编程范式", "外比扣丁", "外比扣的",
        r"vibe[\s_\-]*coding", r"vibe[\s_\-]*coiling", r"vibe[\s_\-]*holding",
        r"web[\s_\-]*coding", r"web[\s_\-]*coiling", r"web[\s_\-]*holding",
    ), prompt=True, tag="ai"),
    _e("Function Calling", (r"function[\s_\-]*calling", r"functions[\s_\-]*calling"), prompt=True),
    _e("Prompt Engineering", (r"prompt[\s_\-]*engineering",), prompt=True),
    _e("Fine-tuning", (r"fine[\s_\-]*tuning", r"finetuning"), prompt=True),
    _e("Multimodal", (r"multi[\s_\-]*modal",)),
    _e("Transformer", (r"transformer",), TIER_GUARD, hotword=False),
    _e("Embedding", (r"embedding",), TIER_GUARD, ("向量", "索引", "召回", "检索", "模型"),
       hotword=False),
    _e("Token", (r"token",), TIER_GUARD, ("上下文", "计费", "长度", "窗口", "消耗"),
       hotword=False),
    _e("Agent", (r"agent",), TIER_GUARD, ("智能体", "工作流", "编排", "工具", "调用"),
       hotword=False),
    _e("Prompt", (r"prompt",), TIER_GUARD, ("提示词", "指令", "工程", "模板"),
       hotword=False),
    _e("RAG", (r"rag",), prompt=True, tag="abbr"),
    _e("RAG", ("拉格", "瑞格", "雷格"), TIER_GUARD,
       ("检索", "召回", "知识库", "增强", "向量"), "abbr"),
    _e("RAG", (r"reg",), TIER_GUARD, ("检索", "召回", "知识库", "增强生成"), "abbr"),
    # 检索增强被听成 RAM（内存）：只有邻域出现检索类搭配才改，避免误伤内存
    _e("RAG", (r"ram",), TIER_GUARD, ("检索", "召回", "知识库", "增强", "向量"), "abbr"),
    _e("System Prompt", (r"system[\s_\-]*prompt",), tag="ai"),
    # 裸 coiling：coding 被听成 coiling，只在技术枚举语境里改
    _e("Coding", (r"coiling",), TIER_GUARD,
       ("编程", "代码", "开发", "前端", "仿真", "prompt", "rag", "mcp"), "ai",
       hotword=False),
    # 裸 holding：上一段结尾常是 web/vibe，被断句切开（web / holding）
    _e("Vibe Coding", (r"holding",), TIER_GUARD, ("web", "vibe"), "ai"),
    # 连写的 webcoding：ASR 把 vibe 听成 web 又不给空格，键里没有分隔符可拆
    _e("Vibe Coding", (r"web[\s_\-]*codi?ng", r"web[\s_\-]*co?ding"), TIER_GUARD,
       ("编程", "代码", "开发", "ai", "工具", "工作流"), "ai"),
    # n8n：品牌名中间那个 8，会被读成「n 八 n」「恩八恩」，也会被拆成 n / 8 / n 三段
    _e("n8n", (r"n[\s_\-]*8[\s_\-]*n", r"n8n"), prompt=True, tag="brand"),
    _e("n8n", ("恩八恩", "嗯八嗯", "N八N", "n巴n"), TIER_GUARD,
       ("工作流", "自动化", "节点", "编排", "流程", "部署"), "brand"),

    # 云 / 平台口径
    _e("PaaS", (r"paas",), prompt=True, tag="abbr"),
    _e("PaaS", (r"pass",), TIER_GUARD, ("平台", "层", "云", "部署", "架构", "服务", "系统"), "abbr"),
    _e("PaaS", ("帕斯",), TIER_GUARD, ("平台", "层", "云", "服务"), "abbr"),
    _e("SaaS", (r"saas",), tag="abbr"),
    _e("IaaS", (r"iaas",), tag="abbr"),

    # 常见缩写（小写化即视为误识，独立 token 才命中）
    _e("API", (r"api",), prompt=True, tag="abbr"),
    _e("SDK", (r"sdk",), tag="abbr"),
    _e("CLI", (r"cli",), tag="abbr"),
    _e("HTTP", (r"http",), tag="abbr"),
    _e("HTTPS", (r"https",), tag="abbr"),
    _e("JSON", (r"json",), tag="abbr"),
    _e("YAML", (r"yaml",), tag="abbr"),
    _e("GPU", (r"gpu",), tag="abbr"),
    _e("CPU", (r"cpu",), tag="abbr"),
    _e("NPU", (r"npu",), tag="abbr"),
    _e("LLM", (r"llm",), prompt=True, tag="abbr"),
    _e("MCP", (r"mcp",), prompt=True, tag="abbr"),
    _e("PRD", (r"prd",), prompt=True, tag="abbr"),
    _e("MRD", (r"mrd",), tag="abbr"),
    _e("MVP", (r"mvp",), tag="abbr"),
    _e("KPI", (r"kpi",), tag="abbr"),
    _e("ROI", (r"roi",), tag="abbr"),
    _e("DAU", (r"dau",), tag="abbr"),
    _e("MAU", (r"mau",), tag="abbr"),
    _e("GMV", (r"gmv",), tag="abbr"),
    _e("UI", (r"ui",), tag="abbr"),
    _e("UX", (r"ux",), tag="abbr"),

    # 产品 / 工具 / 品牌
    _e("GitHub Copilot", (r"github[\s_\-]*copilot", r"copliot", r"copilot"), tag="brand"),
    _e("GitHub", (r"github", r"git[\s_\-]*hub"), tag="brand"),
    _e("OpenAI", (r"open[\s_\-]*ai",), prompt=True, tag="brand"),
    _e("ChatGPT", (r"chat[\s_\-]*gpt",), tag="brand"),
    _e("GPT", (r"gpt",), tag="brand"),
    _e("DeepSeek", (r"deep[\s_\-]*seek", r"depth[\s_\-]*seek"), prompt=True, tag="brand"),
    _e("Claude", (r"claude", "克劳德"), prompt=True, tag="brand"),
    _e("Cursor", (r"cursor", r"curser"), tag="brand"),
    _e("Figma", (r"figma", "菲格玛", "菲格马"), tag="brand"),
    _e("Notion", (r"notion",), tag="brand"),
    _e("Dify", (r"dify", r"difi"), tag="brand"),
    _e("Coze", (r"coze",), tag="brand"),
    _e("LangChain", (r"lang[\s_\-]*chain",), tag="brand"),
    _e("LlamaIndex", (r"llama[\s_\-]*index",), tag="brand"),
    _e("Hugging Face", (r"hugging[\s_\-]*face",), tag="brand"),
    _e("PyTorch", (r"py[\s_\-]*torch", r"pytorch"), tag="brand"),
    _e("TensorFlow", (r"tensor[\s_\-]*flow", r"tensorflow"), tag="brand"),
    _e("Whisper", (r"whisper",), TIER_GUARD, ("模型", "转写", "识别", "语音"), "brand",
       hotword=False),
)


# ── 行业增量表 ─────────────────────────────────────────────
# 分法：一张 general 基底表（上面的 DEFAULT_ENTRIES）加若干行业增量表，不做
# 每行业一张全量表。依据是实测：43 份有效稿里 72.4% 的英文术语只出现在一份稿
# 内，全局表要覆盖就得几千条、字符预算直接爆；而且同一课程库内部也在分叉，
# SGLang 那节的 kvcache / pageattention 与增长策略那节的 GMV / ROI 没有交集。
#
# 入选标准两条：变体是现场真实错形（termfix 交叉统计、走音统计、OOV 扫描三路
# 取样），且该形态在正常文本里几乎不可能合法出现。大小写混写一律不收 ——
# termfix 的 case 类改写实测是负收益（attention 9 对 Attention 4，把句首大写
# 改回小写）。走音类给 TIER_GUARD 加邻域证据，宁可漏改也不误改。
DOMAIN_ENTRIES: dict = {
    "ai_pm": (
        # termfix 实测（107 份稿交叉统计）：SVLang 7、SBLang 5、SDLang 4、SVGLang 3
        # 等 11 种表面，全是无意义串，无条件改
        _e("SGLang", ("SVLang", "SBLang", "SDLang", "SVGLang", "SAGLang", "SAGlang",
                      "SCVLang", "SELang", "SVDLang", "SbLang", "Svlang"),
           tag="brand", domain="ai_pm"),
        # OOV 扫描：obscore 23 次，全篇单一错形，termfix 按本文自投票抓不到
        _e("Obsidian", ("obscore",), tag="brand", domain="ai_pm"),
        # 走音：coser 38 / costar 12 / co-star 2，靠邻域证据压误改
        _e("CO-STAR", ("coser", "costar", "co-star", "coster"), TIER_GUARD,
           ("提示词", "框架", "角色", "输出", "结构", "任务", "模型"), "abbr",
           domain="ai_pm"),
        # 真错形：promput 42 次。连写形态（UserPromput）不在此列，边界断言会挡住
        _e("Prompt", ("promput", "prompto", "promptu", "promp"), tag="ai",
           domain="ai_pm"),
        _e("Cursor", ("courser",), tag="brand", domain="ai_pm"),
        _e("Notion", ("nothink",), tag="brand", domain="ai_pm"),
        _e("ECharts", ("echarts", "Echarts"), tag="brand", domain="ai_pm"),
        _e("Llama", ("llama", "LLama"), tag="brand", domain="ai_pm"),
        _e("Kimi", ("KiMi",), tag="brand", domain="ai_pm"),
        _e("ModelScope", ("modelscope", "Modelscope"), tag="brand", domain="ai_pm"),
        _e("DeFi", ("Defi", "DEFI"), tag="abbr", domain="ai_pm"),
        _e("AI Agent", ("AIAgent", "AIagent", "AAIAgent"), tag="ai", domain="ai_pm"),
    ),
}

#: 标题 / 文件名关键词，只用于选表（不做内容级判定）。命中数达阈值才认。
DOMAIN_HINTS: dict = {
    "ai_pm": ("产品经理", "prd", "需求评审", "提示词", "大模型", "ai产品",
              "增长", "竞品", "用户画像", "商业化", "智能体"),
}

#: 行业表的显示名（只用于界面下拉，不参与判定）
DOMAIN_LABELS: dict = {
    "ai_pm": "AI 产品经理",
}


def domain_options() -> list:
    """给界面用的行业表清单。

    第一项是「自动判定」，值为空串：交给 resolve_domain 按目录映射与标题
    关键词自己选。后面每项带上该表自带的条数，让人知道选它能多带多少词。
    """
    out = [{"id": "", "label": "自动判定", "entries": 0}]
    for domain, rows in DOMAIN_ENTRIES.items():
        out.append({
            "id": domain,
            "label": DOMAIN_LABELS.get(domain) or domain,
            "entries": len(rows),
        })
    return out

#: 内置表全集（general + 全部行业增量），仓储层合并时用它作基底
ALL_BUILTIN_ENTRIES: tuple = DEFAULT_ENTRIES + tuple(
    entry for rows in DOMAIN_ENTRIES.values() for entry in rows)


def entries_for_domain(entries: Optional[Iterable[GlossaryEntry]] = None,
                       domain: str = "") -> tuple:
    """按行业筛表：general 永远参与，domain 命中时并入该行业的增量条目。

    general 永远参与是误选兜底 —— 选错行业表时不会全表失效，最多多带几十条
    不相关词，收尾固化只按 variants 匹配，不会改错字。
    """
    src = entries if entries is not None else ALL_BUILTIN_ENTRIES
    want = str(domain or "").strip().lower()
    out: list = []
    for entry in src:
        own = (getattr(entry, "domain", "") or "general").strip().lower()
        if own == "general" or (want and own == want):
            out.append(entry)
    return tuple(out)


def resolve_domain(source_path: str = "", title: str = "", manual: str = "",
                   cfg: Optional[dict] = None) -> tuple:
    """判定本次任务用哪张行业表，返回 (domain, 依据)。

    优先级：手选 > 目录映射 > 标题关键词打分 > general。不做 LLM 判定：
    成本不划算，判错了也没法向用户解释。
    """
    want = str(manual or "").strip().lower()
    if want:
        return want, "manual"
    cfg = cfg or {}
    rules = cfg.get("domains") if isinstance(cfg.get("domains"), dict) else {}
    path = str(source_path or "").replace("/", "\\").lower()
    best_len = 0
    hit = ""
    for prefix, name in rules.items():
        p = str(prefix or "").replace("/", "\\").lower()
        if p and path.startswith(p) and len(p) > best_len:
            best_len = len(p)
            hit = str(name or "").strip().lower()
    if hit:
        return hit, "path"
    text = ("%s %s" % (title or "", source_path or "")).lower()
    score: dict = {}
    for name, hints in DOMAIN_HINTS.items():
        n = sum(1 for hint in hints if hint.lower() in text)
        if n:
            score[name] = n
    if score:
        name, n = max(score.items(), key=lambda kv: kv[1])
        if n >= 2:
            return name, "title"
    return "general", "default"


# ── 编译 ───────────────────────────────────────────────────
_ESC_ANY_RE = re.compile(r"\\(.)")
_LITERAL_TOKEN_RE = re.compile(r"[A-Za-z0-9\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_ASCII_ALPHA_RE = re.compile(r"[A-Za-z]")
# 本篇相关片段少于此值时，整篇共用一条正则更快（省掉每段的候选集合运算）
_SINGLE_PAT_MAX = 150
# 候选子集正则的编译缓存上限
_PAT_CACHE_MAX = 256


def _head_of(frag: str):
    """片段可能的起始字符（小写）；无法静态确定时返回 None（进 always 桶）。"""
    if frag[:3].lower() == "re:":
        return None
    if not frag:
        return None
    if frag.startswith("\\") and len(frag) > 1:
        ch = frag[1]
    else:
        ch = frag[0]
    if not _LITERAL_TOKEN_RE.match(ch):
        return None
    return ch.lower()


def _needle_of(frag: str):
    """片段必含的纯 ASCII 子串（用于 C 级 `in` 预筛）；无法保证时返回 None。

    只对 ASCII 片段启用：中文/日文/韩文靠首字符分桶过滤，避免大小写归一带来的
    任何漏检风险。
    """
    if frag[:3].lower() == "re:":
        return None
    body = frag.replace(r"[\s_\-]*", "").replace(r"[\s_\-]+", "")
    body = _ESC_ANY_RE.sub(r"\1", body)
    meta = _REGEX_META_RE.search(body)
    if meta:
        body = body[:meta.start()]
    body = body.strip()
    if len(body) < 2:
        return None
    if body.isascii():
        return (body.lower(), True)        # 纯 ASCII：忽略大小写比较
    if _ASCII_ALPHA_RE.search(body):
        return None                        # 中英混排：保守起见不做子串预筛
    return (body, False)                   # 纯中文等：原样比较


class _Matcher:
    """把条目编译成「长片段优先」的匹配器。

    Python 的 alternation 是左侧优先，不是最长优先；所以这里把所有片段摊平按
    字面长度降序排，让 `prompt engineering` 一定排在 `prompt` 前面，避免长术语
    被拆成「Prompt」+「Engineering」两段各改一半。

    词表会随使用不断变长，若每段都跑同一条上千分支的大正则，耗时会随词表条数
    线性膨胀。这里按「起始字符分桶 + 必含子串预筛」为每段挑出候选片段，只用
    候选子集编译的小正则匹配；候选为空直接跳过。分值排序与边界断言保持不变，
    因此改写结果与大正则完全一致。
    """

    def __init__(self, entries: Iterable[GlossaryEntry]) -> None:
        self.entries = [e for e in entries if e.canonical and e.variants]
        flat: list = []
        for entry in self.entries:
            for frag in entry.variants:
                if frag:
                    flat.append((len(_REGEX_META_RE.sub("", frag)), frag, entry))
        # 长度降序；同长度按片段字符串排序，保证编译结果稳定可复现
        flat.sort(key=lambda x: (-x[0], x[1]))
        self._by_index: dict = {}
        self._frag_by_idx: dict = {}
        self._heads: dict = {}
        self._needles: dict = {}
        self._always: list = []
        self._all_idx: tuple = ()
        self._pat_cache: dict = {}
        self._pattern = None
        parts: list = []
        for idx, (_, frag, entry) in enumerate(flat, start=1):
            parts.append("(?P<g%d>(?:%s))" % (idx, frag))
            self._by_index[idx] = entry
            self._frag_by_idx[idx] = frag
            head = _head_of(frag)
            if head is None:
                self._always.append(idx)
            else:
                self._heads.setdefault(head, []).append(idx)
            needle = _needle_of(frag)
            if needle:
                self._needles[idx] = needle
        self._parts = parts
        self._all_idx = tuple(range(1, len(parts) + 1))
        self._always = tuple(self._always)

    @property
    def pattern(self):
        """全量正则（字段少时直接用它，也便于调试）。"""
        if self._pattern is None and self._parts:
            self._pattern = re.compile(
                r"(?<![A-Za-z0-9])(?:%s)(?![A-Za-z0-9])" % "|".join(self._parts),
                re.IGNORECASE)
        return self._pattern

    def entry_of(self, m) -> Optional[GlossaryEntry]:
        name = m.lastgroup
        if not name:
            return None
        try:
            return self._by_index.get(int(name[1:]))
        except (TypeError, ValueError):        # pragma: no cover - 兜底
            return None

    def _candidates(self, text: str) -> tuple:
        """该段可能命中的片段索引（升序，与大正则的分值顺序一致）。"""
        low = text.lower()
        # 片段里带 [\s_-]* 的变体（web[\s_-]*coding、n[\s_-]*8[\s_-]*n）要能匹配到
        # 「web coding」「n 8 n」这种带分隔符的写法；只拿原串做子串预筛会把它们筛掉。
        squashed_low = _SPLIT_RE.sub("", low)
        picked = set(self._always)
        for ch in set(low):
            bucket = self._heads.get(ch)
            if bucket:
                picked.update(bucket)
        if not picked:
            return ()
        needles = self._needles
        if needles:
            keep = set()
            for i in picked:
                item = needles.get(i)
                if item is None:
                    keep.add(i)
                elif item[1]:
                    if item[0] in low or item[0] in squashed_low:
                        keep.add(i)
                elif item[0] in text:
                    keep.add(i)
            picked = keep
        return tuple(sorted(picked))

    def _compile(self, idxs: tuple):
        pat = self._pat_cache.get(idxs)
        if pat is not None:
            return pat
        body = "|".join(self._parts[i - 1] for i in idxs)
        pat = re.compile(r"(?<![A-Za-z0-9])(?:%s)(?![A-Za-z0-9])" % body, re.IGNORECASE)
        if len(self._pat_cache) >= _PAT_CACHE_MAX:
            self._pat_cache.clear()
        self._pat_cache[idxs] = pat
        return pat

    def sub(self, repl, text: str) -> str:
        """与 `pattern.sub(repl, text)` 同签名，但只匹配本篇相关片段。"""
        if not self._all_idx or not text:
            return text
        if len(self._all_idx) <= _SINGLE_PAT_MAX:
            return self._compile(self._all_idx).sub(repl, text)
        idxs = self._candidates(text)
        if not idxs:
            return text
        return self._compile(idxs).sub(repl, text)

    def activate(self, full_text: str):
        """按整篇正文剔掉「本篇根本不可能命中」的片段，返回收缩后的匹配器。

        词表可以长到几千条，但一次转写真正会命中的往往只有几十条。先按必含子串
        过一遍全文，把不相关的片段整条摘掉，后续每段就不必再为它们付出代价。
        """
        if getattr(self, "_activated", False) or not self._needles:
            return self
        low = full_text.lower()
        squashed_low = _SPLIT_RE.sub("", low)
        chars = set(low)
        keep = []
        for idx in self._all_idx:
            item = self._needles.get(idx)
            if item is None:
                keep.append(idx)
                continue
            needle, ascii_only = item
            if needle[0] not in chars:        # 首字符都不在正文里，直接判死
                continue
            if (needle in low or needle in squashed_low) if ascii_only else (needle in full_text):
                keep.append(idx)
        if len(keep) == len(self._all_idx):
            self._activated = True
            return self
        child = _Matcher.__new__(_Matcher)
        child.entries = self.entries
        child._parts = self._parts
        child._by_index = self._by_index
        child._frag_by_idx = self._frag_by_idx
        child._pat_cache = {}
        child._pattern = None
        child._all_idx = tuple(keep)
        child._heads = {}
        child._always = []
        for idx in keep:
            head = _head_of(child._frag_by_idx[idx])
            if head is None:
                child._always.append(idx)
            else:
                child._heads.setdefault(head, []).append(idx)
        child._always = tuple(child._always)
        child._needles = {i: self._needles[i] for i in keep if i in self._needles}
        child._activated = True
        return child


def _canonical_pattern(canonical: str):
    """标准写法本身的松散匹配（vibe coding / VibeCoding 都算「已出现正确写法」）。"""
    parts = [re.escape(p) for p in _SPLIT_RE.split(canonical.strip()) if p]
    if not parts:
        return None
    body = r"[\s_\-]*".join(parts)
    return re.compile(r"(?<![A-Za-z0-9])(?:%s)(?![A-Za-z0-9])" % body, re.IGNORECASE)


def _text_of(seg) -> str:
    """兼容 str / dict / Segment 三种段落形态取正文。"""
    if isinstance(seg, str):
        return seg
    if isinstance(seg, dict):
        return seg.get("text") or ""
    return getattr(seg, "text", "") or ""


def _replace_seg_text(seg, new_text: str):
    """复制一个段落并替换正文（不改入参）。"""
    if isinstance(seg, str):
        return new_text
    if isinstance(seg, dict):
        copied = dict(seg)
        copied["text"] = new_text
        return copied
    try:
        import dataclasses

        return dataclasses.replace(seg, text=new_text)
    except Exception:                              # pragma: no cover - 兜底
        return seg


def entries_from_config(cfg: Optional[dict], domain: str = "") -> tuple:
    """内置词表 + 用户词表（config/glossary/*.json 与 config.glossary.custom）。

    词表文件改动会在下次调用时自动生效（按 mtime/大小判定），无需重启程序。
    仓储层异常一律降级为「只用内置词表」，绝不拖垮转写主流程。
    domain 非空时并入该行业的增量表；general 表永远参与。不传等于只用 general。
    """
    try:
        from app.core.glossary_store import load_entries
        return entries_for_domain(load_entries(cfg), domain)
    except Exception:
        return entries_for_domain(ALL_BUILTIN_ENTRIES, domain)


# ── 应用 ───────────────────────────────────────────────────
def _bump(bucket: dict, entry: GlossaryEntry, found: str, allowed: bool) -> dict:
    slot = bucket.setdefault((entry.canonical, found),
                             {"find": found, "replace": entry.canonical,
                              "count": 0, "tier": entry.tier, "tag": entry.tag,
                              "allowed": allowed})
    slot["count"] += 1
    return slot


def _near_context(window: str, start: int, end: int, entry: GlossaryEntry) -> bool:
    """命中处前后 8 字内出现搭配词，才算这个术语（guard 级证据）。

    window 是「上一段结尾 + 本段 + 下一段开头」，因为断句会把一个词切成两段：
    「你们要知道web / holding 这件事儿」——单看第二段，holding 没有任何证据。
    """
    if not entry.contexts:
        return False
    seg_window = window[max(0, start - 8): min(len(window), end + 8)]
    return any(c in seg_window for c in entry.contexts)


def apply_segments(segments: list, entries: Optional[Iterable[GlossaryEntry]] = None,
                   force_guard: bool = False, dry_run: bool = False) -> tuple:
    """按词典改写段落，返回 (新段落列表, stats)。

    - force_guard=True：用户显式点了「固化」，guard 级也一并改写；
    - dry_run=True：只统计不改写，全部命中都进 samples（供页面展示可固化点）。

    不修改入参：需要改写的段会被浅拷贝后替换正文，时间轴原样保留。
    """
    ents = list(entries if entries is not None else DEFAULT_ENTRIES)
    matcher = _Matcher(ents)
    stats = {"matched": 0, "segments": 0, "entries": 0, "force_guard": bool(force_guard),
             "dry_run": bool(dry_run), "detail": [], "samples": []}
    if not matcher._parts or not segments:
        return list(segments or []), stats

    # 全片先看哪些术语已经出现过正确写法（guard 级的自动依据）
    joined = "\n".join(_text_of(s) for s in segments)
    matcher = matcher.activate(joined)
    if not matcher._all_idx:
        return list(segments), stats
    seen: set = set()
    # 先按「去分隔符后的必含串」过一遍全篇，命中的才去编译正则精确判定：
    # 词表上千条时，这一层筛选把「每条术语各跑一次全文正则」的开销降到可忽略。
    joined_norm = _SPLIT_RE.sub("", joined).lower()
    for entry in ents:
        cand = _SPLIT_RE.sub("", entry.canonical.strip()).lower()
        if not cand or cand not in joined_norm:
            continue
        pat = _canonical_pattern(entry.canonical)
        if pat is not None and pat.search(joined):
            seen.add(entry.key)

    auto_bucket: dict = {}
    guard_bucket: dict = {}
    # 第三只桶只记「按证据就够改」的那批，和 force_guard 无关。
    # 替换页要同时显示「全量候选」和「当前档位真能改多少」，两遍全文扫描太贵，
    # 一遍扫下来顺手把两个口径都记了。
    strict_bucket: dict = {}
    out: list = []
    texts = [_text_of(s) for s in segments]
    prev_tail = ""
    for idx, seg in enumerate(segments):
        text = texts[idx]
        head = texts[idx + 1][:8] if idx + 1 < len(texts) else ""
        window = prev_tail + text + head
        offset = len(prev_tail)
        prev_tail = text[-8:]
        if not text:
            out.append(seg)
            continue
        changed = 0
        last = {"end": 0, "canon": ""}      # 上一处改写的终点与写法（用于合并重复）

        def _sub(m, _window=window, _offset=offset):
            nonlocal changed
            entry = matcher.entry_of(m)
            if entry is None:
                return m.group(0)
            found = m.group(0)
            if found == entry.canonical:
                return found
            allowed_strict = entry.tier == TIER_AUTO or entry.key in seen or _near_context(
                _window, m.start() + _offset, m.end() + _offset, entry)
            allowed = allowed_strict or force_guard
            slot = _bump(auto_bucket if allowed else guard_bucket, entry, found, allowed)
            strict_slot = _bump(strict_bucket, entry, found, True) if allowed_strict else None
            if not allowed:
                return found
            # 「rag 拉格」「RAG RAG」这类同一术语相邻重复：合并成一处
            gap = text[last["end"]:m.start()]
            if last["canon"] == entry.canonical and _DUP_GAP_RE.match(gap):
                slot["count"] -= 1              # 计为重复合并，不算一处改写
                if strict_slot is not None:
                    strict_slot["count"] -= 1   # 两个口径同步减，否则档位数字会虚高
                last["end"] = m.end()
                return "" if not dry_run else found
            if dry_run:
                last["end"] = m.end()          # 预演也要推进游标，重复判定才准
                last["canon"] = entry.canonical
                return found
            repl = entry.canonical
            # 中英混排补空格：替换后不要出现「的Vibe Coding」这种紧贴
            if m.start() and _CJK_RE.match(text[m.start() - 1]):
                repl = " " + repl
            if m.end() < len(text) and _CJK_RE.match(text[m.end()]):
                repl = repl + " "
            changed += 1
            last["end"] = m.end()
            last["canon"] = entry.canonical
            return repl

        new_text = matcher.sub(_sub, text)
        if new_text != text:
            stats["segments"] += 1
            out.append(_replace_seg_text(seg, new_text))
        else:
            out.append(seg)

    detail = sorted((v for v in auto_bucket.values() if not dry_run),
                    key=lambda x: (_priority_rank(x["replace"]), -x["count"], x["find"]))
    samples = sorted(list(auto_bucket.values()) + list(guard_bucket.values()),
                     key=lambda x: (_priority_rank(x["replace"]), -x["count"], x["find"]))
    stats["detail"] = detail[:40]
    stats["samples"] = samples[:40]
    stats["matched"] = sum(v["count"] for v in auto_bucket.values()) if not dry_run else 0
    stats["entries"] = len({v["replace"] for v in auto_bucket.values()})
    # 提示词名额：进了几条 / 候选几条
    pv = prompt_budget(ents)
    stats["prompt_used"] = pv["used"]
    stats["prompt_total"] = pv["total"]
    stats["prompt_chars"] = pv["chars"]
    if dry_run:
        stats["plan_count"] = sum(v["count"] for v in auto_bucket.values())
        # 不管 force_guard 传的是什么，「按证据就够改」的处数都在这里，
        # 调用方拿它当「当前档位真能改多少」，不必再扫一遍全文
        stats["plan_count_strict"] = sum(v["count"] for v in strict_bucket.values())
    return out, stats


# ── 提示词自举（音译拦截的上游）─────────────────────────────
#: 提示词名额里的类别权重：AI 术语最常被音译，缩写次之，产品名再次
_TAG_WEIGHT = {"ai": 0, "abbr": 1, "brand": 2}


def _prompt_rank(entry: GlossaryEntry) -> tuple:
    """名额排序：误识代价 > 改写确定性 > 类别 > 具体度，同分按字母序保证稳定。"""
    return (
        _priority_rank(entry.canonical),
        0 if entry.tier == TIER_AUTO else 1,
        _TAG_WEIGHT.get((entry.tag or "").strip().lower(), len(_TAG_WEIGHT)),
        -len(entry.canonical),
        entry.key,
    )


def _budget(entries: Optional[Iterable[GlossaryEntry]] = None, flag: str = "prompt",
            limit: int = 18, max_chars: int = 200) -> dict:
    """按标记算名额，返回 words/chars/used/total/dropped。

    名额按价值排序填（见 _prompt_rank）：先塞误识代价最高的词，塞不下的记进
    dropped_entries。flag 决定筛哪条通道：prompt 是 whisper 的前文提示词
    （224 token 窗口），hotword 是 qwen3 的上下文偏置（system turn，容量大）。
    两条通道各算各的预算，互不争夺。
    """
    src = [e for e in (entries if entries is not None else DEFAULT_ENTRIES)
           if getattr(e, flag, False)]
    seen_keys: set = set()
    uniq: list = []
    for entry in src:
        if entry.key in seen_keys:
            continue
        seen_keys.add(entry.key)
        uniq.append(entry)
    uniq.sort(key=_prompt_rank)         # 先按价值排，再按预算从头填
    words: list = []
    used = 0
    budget = max(max_chars - len(PROMPT_HEAD), 0)
    cut = len(uniq)
    for idx, entry in enumerate(uniq):
        word = entry.canonical
        if used + len(word) + 1 > budget or len(words) >= limit:
            cut = idx                   # 这一条和它后面的都没进提示词
            break
        words.append(word)
        used += len(word) + 1
    cut_entries = uniq[cut:]            # 超出名额的词条，热词通道会用另一套预算
    return {
        "words": words,
        "chars": used + len(PROMPT_HEAD) if words else 0,
        "used": len(words),
        "total": len(uniq),
        "dropped": len(cut_entries),
        "dropped_entries": cut_entries,
        "budget": budget,
    }


def prompt_budget(entries: Optional[Iterable[GlossaryEntry]] = None,
                  limit: int = 18, max_chars: int = 200) -> dict:
    """whisper 提示词名额：224 token 前文窗口，默认 18 个 / 200 字符。"""
    return _budget(entries, "prompt", limit, max_chars)


def prompt_terms(entries: Optional[Iterable[GlossaryEntry]] = None,
                 limit: int = 18, max_chars: int = 200) -> str:
    """把词表里的核心术语拼成给 ASR 的提示词，让引擎优先输出英文原形。"""
    words = prompt_budget(entries, limit=limit, max_chars=max_chars)["words"]
    if not words:
        return ""
    return PROMPT_HEAD + "、".join(words)


#: 热词通道的默认预算：qwen3 的热词进 system turn，不吃 224 token 的 prompt
#: 窗口。1500 字符 / 120 条只是本项目的默认值，可被 glossary.hotword_max_chars
#: 与 glossary.hotword_limit 覆盖，后端引擎侧没有硬约束。加长后的解码耗时
#: 还没在产品进程内实测过，调大之前自己量一遍，别拿这两个数当实测结论。
HOTWORD_LIMIT = 120
HOTWORD_MAX_CHARS = 1500


def hotword_budget(entries=None, limit: int = HOTWORD_LIMIT,
                   max_chars: int = HOTWORD_MAX_CHARS) -> dict:
    """qwen3 的热词名额，筛的是 hotword 标记而不是 prompt 标记。

    传进来的 max_chars 是热词串本身的长度。_budget 会先扣掉中文引语的长度，
    这里补回去，让热词串能真正用满预算。
    """
    return _budget(entries, "hotword", limit, max_chars + len(PROMPT_HEAD))


def _hotword_words(entries=None, limit: int = HOTWORD_LIMIT,
                   max_chars: int = HOTWORD_MAX_CHARS) -> list:
    """热词通道实际送进后端的词序（注入与泄漏检测必须用同一个顺序）。"""
    words = hotword_budget(entries, limit=limit, max_chars=max_chars)["words"]
    out: list[str] = []
    used = 0
    for word in words:
        if used + len(word) + 1 > max_chars:
            break
        out.append(word)
        used += len(word) + 1
    return out


def hotword_terms(entries: Optional[Iterable[GlossaryEntry]] = None,
                  limit: int = HOTWORD_LIMIT,
                  max_chars: int = HOTWORD_MAX_CHARS) -> str:
    """拼热词串（纯术语、逗号分隔），给 set_hotwords 的上下文偏置用。

    与 prompt_terms 的区别：不带「以下是…」这类中文引导语。引导语会被 ASR
    当成要接着写的前文，术语表随之被念进正文；热词串只做解码偏置，不进正文。
    """
    return ", ".join(_hotword_words(entries, limit=limit,
                                    max_chars=max_chars))


def augment_prompt(base: str, entries: Optional[Iterable[GlossaryEntry]] = None,
                   limit: int = 18, max_chars: int = 200,
                   base_limit: int = 200) -> str:
    """把词典提示词并进用户自己的术语提示词（幂等，可重复调用）。"""
    text = (base or "").strip()
    block = prompt_terms(entries, limit=limit, max_chars=max_chars)
    if not block or block in text:
        return text
    if not text:
        return block
    # whisper 的 prompt 窗口约 224 token：用户自带提示词已经很长时不再追加，
    # 否则会把真正的上下文挤掉，反而更容易漏字。
    if len(text) >= base_limit:
        return text
    return f"{text} {block}"


def protect_keys(entries: Optional[Iterable[GlossaryEntry]] = None) -> list:
    """交给 termfix 的保护键：已固化的术语不再被自投票改写。"""
    ents = entries if entries is not None else DEFAULT_ENTRIES
    return sorted({e.key for e in ents if e.canonical})


# ── 词表回吐剔除 ────────────────────────────────────────
#: 判定阈值：纯术语段里命中词表的词条数下限。真实发言连着念三个术语很常见
#: （「RAG、Agent、LLM」），连着四个还整段只剩术语，才继续看顺序与密度：
#: 顺序与某份注入词表一致，或者密度高到根本念不完，两条都是「整表回吐」才
#: 会同时满足的特征。
LEAK_MIN_RUN = 4
#: 每个术语的平均时长下限（秒）：真人口播念一个英文术语至少半秒
LEAK_MIN_SEC_PER_TERM = 0.5

_LEAK_SEP_ONLY_RE = re.compile(r"^[\s,，、;；/|&·.。:：\-—＋+()（）\[\]【】]*$")


def _leak_pattern(word: str):
    """术语的正则：多词术语里的空格允许写成空格/连字符/下划线。"""
    body = re.escape((word or "").strip())
    if not body:
        return None
    body = body.replace(r"\ ", r"[\s\-_]{1,3}")
    try:
        return re.compile(r"(?<![0-9A-Za-z])" + body + r"(?![0-9A-Za-z])",
                          re.IGNORECASE)
    except re.error:
        return None


def _leak_words(entries=None) -> list:
    """检测用词表：三份注入通道的词取并集，长词优先匹配。"""
    ents = list(entries if entries is not None else DEFAULT_ENTRIES)
    seen, out = set(), []
    pool = ([e.canonical for e in ents]
            + prompt_budget(ents)["words"]
            + _hotword_words(ents))
    for word in pool:
        key = (word or "").strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(word.strip())
    out.sort(key=len, reverse=True)
    return out


def _leak_orders(entries=None) -> list:
    """候选注入词序：条目定义顺序、提示词通道、热词通道。

    照抄的是哪一份取决于引擎与预算（whisper 走 initial_prompt，qwen3 走
    system turn 的热词），检测时三份都试。
    """
    ents = list(entries if entries is not None else DEFAULT_ENTRIES)
    orders = []
    for words in ([e.canonical for e in ents],
                  prompt_budget(ents)["words"],
                  _hotword_words(ents)):
        idx: dict = {}
        for i, word in enumerate(words):
            idx.setdefault((word or "").strip().lower(), i)
        if idx:
            orders.append(idx)
    return orders


def _leak_hits(text: str, words: list) -> list:
    """在文本里按词表扫描，返回不重叠的 (start, end, 词)。"""
    if not text:
        return []
    found = []
    for word in words:
        pat = _leak_pattern(word)
        if pat is None:
            continue
        for m in pat.finditer(text):
            if m.end() > m.start():
                found.append((m.start(), m.end(), word))
    found.sort(key=lambda x: (x[0], -(x[1] - x[0])))
    picked, last_end = [], -1
    for start, end, word in found:
        if start >= last_end:
            picked.append((start, end, word))
            last_end = end
    return picked


def _leak_residual(text: str, hits: list) -> str:
    """剔除词表词与分隔符后剩下的实义字符（空串＝整段只剩术语）。"""
    parts, pos = [], 0
    for start, end, _w in hits:
        parts.append(text[pos:start])
        pos = end
    parts.append(text[pos:])
    return "".join(_LEAK_SEP_ONLY_RE.sub("", part) for part in parts)


def _lis_len(seq: list) -> int:
    """最长严格递增子序列长度。"""
    import bisect

    tails: list = []
    for x in seq:
        i = bisect.bisect_left(tails, x)
        if i == len(tails):
            tails.append(x)
        else:
            tails[i] = x
    return len(tails)


def _leak_ordered(hits: list, min_run: int, orders: list) -> bool:
    """术语顺序是否与某份注入词表一致（允许跳词）。"""
    keys = [(h[2] or "").strip().lower() for h in hits]
    for idx in orders:
        seq = [idx[k] for k in keys if k in idx]
        if len(seq) >= min_run and _lis_len(seq) >= min_run:
            return True
    return False


def _seg_span(seg) -> tuple:
    if isinstance(seg, dict):
        return (float(seg.get("start") or 0.0), float(seg.get("end") or 0.0))
    return (float(getattr(seg, "start", 0.0) or 0.0),
            float(getattr(seg, "end", 0.0) or 0.0))


def strip_prompt_leak(segments: list, entries=None,
                      min_run: int = LEAK_MIN_RUN) -> tuple:
    """把被模型照抄进正文的词表串剔掉，返回 (新分段, 统计)。

    两种形态都要治：一段里塞了半串术语，或者拆成一串零时长的极短字幕段、
    每段一两个术语（实测一次 14 段共 1.54 秒，塞了 23 个术语）。
    判据：整段／整组只剩术语与分隔符，命中词表 ≥ min_run，且顺序与注入词表
    递增一致或密度高到念不完。只改这类纯术语段，正常发言里连着提到的术语
    （「确实会比 Chatbot 或者 CherryStudio」）原文保留。
    失败一律降级为不处理，绝不影响转写主流程。
    """
    segs = list(segments or [])
    stats = {"terms": 0, "segments": 0, "runs": 0}
    if not segs:
        return segs, stats
    words = _leak_words(entries)
    if not words:
        return segs, stats
    orders = _leak_orders(entries)

    # ① 找出「纯术语段」：整段除了术语就是分隔符，或只剩几个不成句的拉丁词
    #    （回吐串的尾巴常带一个词表里没有的术语，如 Workflow / Chatbot）。
    #    残余里只要有中文，就说明是真人在说话，不算纯术语段。
    pure: list = []
    for seg in segs:
        text = _text_of(seg)
        hits = _leak_hits(text, words) if text.strip() else []
        residual = _leak_residual(text, hits) if hits else text
        pure.append(bool(hits)
                    and len(residual) <= 20
                    and not _CJK_RE.search(residual))

    # ② 相邻纯术语段并成一组（跨段回吐是一串极短的字幕段）
    groups, cur = [], []
    for idx, is_pure in enumerate(pure):
        if not is_pure:
            if cur:
                groups.append(cur)
                cur = []
            continue
        if cur and idx == cur[-1] + 1:
            cur.append(idx)
        else:
            if cur:
                groups.append(cur)
            cur = [idx]
    if cur:
        groups.append(cur)

    for group in groups:
        hits: list = []
        for idx in group:
            hits.extend(_leak_hits(_text_of(segs[idx]), words))
        if len(hits) < min_run:
            continue
        start, _end = _seg_span(segs[group[0]])
        _s, end = _seg_span(segs[group[-1]])
        span = max(end - start, 0.0)
        # 密度判据只对跨段的极短段群用：单段里真人连说四个术语是正常的，
        # 拆成十几段、每段不到 0.1 秒那种才不可能出自真口播。
        dense = (len(group) >= 2 and span > 0
                 and span / max(len(hits), 1) < LEAK_MIN_SEC_PER_TERM)
        if not (dense or _leak_ordered(hits, min_run, orders)):
            continue
        # 回吐串尾巴常挂一个词表里没有的术语（Workflow / Chatbot），紧随其后
        # 且同样是零时长的碎段，一并清掉
        idx = group[-1] + 1
        while idx < len(segs):
            tail = _text_of(segs[idx]).strip()
            tail_start, tail_end = _seg_span(segs[idx])
            prev_start, prev_end = _seg_span(segs[idx - 1])
            if (tail_start - prev_end < 0.4 and tail_end - tail_start < 0.6
                    and len(tail) <= 20 and not _CJK_RE.search(tail)):
                group.append(idx)
                idx += 1
                continue
            break
        for idx in group:
            segs[idx] = None
        stats["segments"] += len(group)
        stats["terms"] += len(hits)
        stats["runs"] += 1

    segs = [s for s in segs if s is not None and _text_of(s).strip()]
    return segs, stats
