"""术语变体自动归一（core 层，纯函数、无副作用）。

背景：中英混说的音频，ASR 会把同一个英文术语写成多种形态 ——
连写与分写混用（vibe coding / vibecoding / vibe-coding）、大小写不一致
（VibeCoding / vibecoding）、近似拼写错误（mvvp / mvp、webpooting / webcoding）。
用户通常给不出一份术语表，因此这里不依赖外部词表，改用「全片自投票」：

1. 收集：把每段的拉丁 token（外加相邻两词以单空格相连的「连写候选」）
   按「去掉分隔符并小写」聚成键；同一键下的不同原始写法即候选变体。
2. 分型：同键内的差异分四类 ——
     merge  分隔符/连写差异（vibe coding ↔ vibecoding ↔ vibe-coding）
     brand  存在内部驼峰的「品牌式」写法（VibeCoding ↔ vibecoding）
     case   只有首字母大写或全大写差异（Coding ↔ coding）—— 默认不改，避免误伤句首
     near   跨键的拼写近似，且频次悬殊（mvvp → mvp）—— 默认不改，由用户确认
3. 投票：每组取出现次数最多的形态为规范形；频次接近时优先驼峰写法。
4. 应用：按 token 边界安全替换，绝不改动中文，也不会在更长的单词里误伤子串。

分层铁律：本模块只处理文本与 Segment 列表，不读写磁盘、不读配置、不依赖
services/ui；Whisper 与 CrispASR 两条引擎共用同一份实现（都经
job_runner._finish_segments 这个统一出口）。
"""

from __future__ import annotations

import re
import zlib
from dataclasses import dataclass, field
from typing import Iterable, Optional

try:  # rapidfuzz 已在项目依赖中（requirements），缺失时退化为精确同键归一
    from rapidfuzz import fuzz as _fuzz
    from rapidfuzz.distance import Levenshtein as _rf_lev
    _levenshtein = _rf_lev.distance
except Exception:  # pragma: no cover - 仅防御性兜底
    _fuzz = None
    _levenshtein = None

__all__ = [
    "TermSurface", "TermGroup", "TermFixPlan",
    "KIND_MERGE", "KIND_BRAND", "KIND_CASE", "KIND_NEAR",
    "AUTO_KINDS", "build_plan", "normalize_segments", "normalize_text",
    "text_signature",
]

KIND_MERGE = "merge"
KIND_BRAND = "brand"
KIND_CASE = "case"
KIND_NEAR = "near"

#: 转写完成后默认自动应用的类别（风险最低、价值最高）
AUTO_KINDS = (KIND_MERGE, KIND_BRAND)

_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9]*")
_CAMEL_RE = re.compile(r"[a-z][A-Z]")
_INNER_UPPER_RE = re.compile(r"[A-Z]{2,}[a-z]")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]")

#: 高频通用词：本身不参与跨键近似聚类，避免把 to/too、ai/ai 之类的常用词合并
PROTECT_WORDS = frozenset("""
a i an the and or but if then else for of to in on at by with from as is are was were be been being
am do does did not no yes ok okay you your we our they their it its this that these those he she his her
me my us can could should would will shall may might must have has had here there what which who whom
when where why how all any some more most other such only own same so than too very just about into over
under between out up down again further once both each few many much nor off while during before after
above below from through against because until unless since though although even also however therefore
ai ui ue ux ps pm pr po pc os it api sdk asr tts ocr sql web http https url uri cli gui gpu cpu npu ram
rom ssd hdd usb usb-c wifi bluetooth hd kb mb gb tb ms px fps cd dvd mp3 mp4 wav png jpg jpeg gif pdf doc
docx ppt pptx xls xlsx csv json xml yml yaml html css js ts vue py exe app apps demo dept dev ops en zh cn
the and you for with this that what when where how why who
""".split())

#: 单字宽度阈值：太短的键不参与近似聚类（ai / ui / pm 这类本身歧义大）
_NEAR_MIN_LEN = 4


@dataclass
class TermSurface:
    """某个键下的具体写法。"""

    text: str
    count: int = 0
    first_seg: int = -1   # 首次出现的段序号（-1 表示同段内多写法拼接，未知）

    def as_dict(self) -> dict:
        return {"text": self.text, "count": self.count, "seg": self.first_seg}


@dataclass
class TermGroup:
    """一组变体（同一术语的不同写法）。"""

    key: str
    kind: str = KIND_CASE
    canonical: str = ""
    total: int = 0
    surfaces: list = field(default_factory=list)   # list[TermSurface]
    confidence: float = 0.0                        # 0~1，给 UI 排序/默认勾选用

    @property
    def changed(self) -> bool:
        return sum(s.count for s in self.surfaces if s.text != self.canonical)

    def as_dict(self) -> dict:
        return {
            "key": self.key,
            "kind": self.kind,
            "canonical": self.canonical,
            "total": self.total,
            "confidence": round(self.confidence, 3),
            "changed": self.changed,
            "surfaces": [s.as_dict() for s in self.surfaces],
        }

    @staticmethod
    def from_dict(d: dict) -> "TermGroup":
        g = TermGroup(
            key=str(d.get("key") or ""),
            kind=str(d.get("kind") or KIND_CASE),
            canonical=str(d.get("canonical") or ""),
            total=int(d.get("total") or 0),
            confidence=float(d.get("confidence") or 0.0),
        )
        g.surfaces = [
            TermSurface(text=str(s.get("text") or ""),
                        count=int(s.get("count") or 0),
                        first_seg=int(s.get("seg") if s.get("seg") is not None else -1))
            for s in (d.get("surfaces") or [])
            if (s.get("text") or "").strip()
        ]
        g.total = g.total or sum(s.count for s in g.surfaces)
        return g


@dataclass
class TermFixPlan:
    """一次扫描的完整结果。"""

    groups: list = field(default_factory=list)     # list[TermGroup]
    tokens: int = 0
    chars: int = 0

    def by_kind(self, kinds: Iterable[str]) -> list:
        wanted = set(kinds)
        return [g for g in self.groups if g.kind in wanted]

    def as_dict(self) -> dict:
        return {
            "tokens": self.tokens,
            "chars": self.chars,
            "groups": [g.as_dict() for g in self.groups],
            "auto_kinds": list(AUTO_KINDS),
        }

    @staticmethod
    def from_dict(d: dict) -> "TermFixPlan":
        plan = TermFixPlan(tokens=int(d.get("tokens") or 0), chars=int(d.get("chars") or 0))
        plan.groups = [TermGroup.from_dict(g) for g in (d.get("groups") or []) if g]
        return plan


# ── 文本抽取 ────────────────────────────────────────────
def _key_of(surface: str) -> str:
    return _NON_ALNUM_RE.sub("", surface.lower())


def _squash(key: str) -> str:
    """把连续重复字母压成一个（mvvp → mvp、vibecooding → vibecoding）。"""
    return re.sub(r"(.)\1+", r"\1", key)


def _lev(a: str, b: str) -> int:
    """编辑距离；rapidfuzz 不可用时退化为长度差的保守估计。"""
    if _levenshtein is not None:
        return int(_levenshtein(a, b))
    return abs(len(a) - len(b))


def _iter_surfaces(text: str, seg_index: int):
    """产出 (surface, seg_index, is_bigram)。

    除单词外，额外产出「相邻两词 + 单个分隔符」的连写候选，用于把
    ``vibe coding`` / ``vibe-coding`` 与 ``vibecoding`` 归进同一个键。
    """
    toks = list(_TOKEN_RE.finditer(text))
    for m in toks:
        yield m.group(), seg_index, False
    for a, b in zip(toks, toks[1:]):
        sep = text[a.end():b.start()]
        if sep in (" ", "-", "_"):
            yield text[a.start():b.end()], seg_index, True


def _collect(segments: list) -> tuple:
    """把段落序列收集成 {key: {surface: TermSurface}}。"""
    raw: dict = {}
    tokens = 0
    chars = 0
    for idx, seg in enumerate(segments):
        text = _seg_text(seg)
        if not text:
            continue
        chars += len(text)
        for surface, seg_index, _big in _iter_surfaces(text, idx):
            tokens += 1
            key = _key_of(surface)
            if len(key) < 2:
                continue
            bucket = raw.setdefault(key, {})
            item = bucket.get(surface)
            if item is None:
                bucket[surface] = TermSurface(text=surface, count=1, first_seg=seg_index)
            else:
                item.count += 1
    return raw, tokens, chars


def _seg_text(seg) -> str:
    if isinstance(seg, str):
        return seg
    if isinstance(seg, dict):
        return str(seg.get("text") or "")
    return str(getattr(seg, "text", "") or "")


def text_signature(segments) -> dict:
    """段落文本指纹：段数 + 字符数 + CRC32。

    用途是判断磁盘上的扫描报告是否还对应当前文本。报告在转写后处理时落盘，
    之后文本还可能被精校替换、撤销归一、手工改段改掉，指纹对不上就说明报告过期，
    必须按当前段落重算，否则替换页会一直显示已经统一掉的那批建议。
    """
    segs = 0
    chars = 0
    h = 0
    for seg in segments or []:
        txt = _seg_text(seg)
        segs += 1
        chars += len(txt)
        h = zlib.crc32(txt.encode("utf-8"), h)
    return {"segments": segs, "chars": chars, "crc32": h & 0xFFFFFFFF}


# ── 分型 ───────────────────────────────────────────────
def _classify(surfaces: dict) -> str:
    """同键内的差异分型：merge / brand / case。"""
    variants = list(surfaces)
    has_sep_diff = False
    has_camel = False
    for v in variants:
        if _CAMEL_RE.search(v) or _INNER_UPPER_RE.search(v):
            has_camel = True
        if " " in v or "-" in v:
            has_sep_diff = True
    # 分隔符/连写差异：同一术语既出现 "vibe coding" 又出现 "vibecoding"
    if has_sep_diff:
        return KIND_MERGE
    if has_camel:
        return KIND_BRAND
    return KIND_CASE


def _pick_canonical(surfaces: list) -> str:
    """投票：频次优先；频次接近（<=20%）时优先驼峰写法，其次更短的写法。"""
    if not surfaces:
        return ""
    ranked = sorted(surfaces, key=lambda s: (-s.count, -len(s.text)))
    top = ranked[0].count
    near_top = [s for s in ranked if top and s.count >= max(1, top * 0.8)]
    camel = [s for s in near_top if _CAMEL_RE.search(s.text) or _INNER_UPPER_RE.search(s.text)]
    if camel:
        return camel[0].text
    return ranked[0].text


def _make_group(key: str, surfaces: dict) -> TermGroup:
    items = sorted(surfaces.values(), key=lambda s: (-s.count, s.text))
    group = TermGroup(key=key, surfaces=items, total=sum(s.count for s in items))
    group.kind = _classify(surfaces)
    group.canonical = _pick_canonical(items)
    # 置信度：变更处数占比越高越值得动手
    changed = sum(s.count for s in items if s.text != group.canonical)
    group.confidence = (changed / group.total) if group.total else 0.0
    return group


# ── 跨键近似聚类（near）────────────────────────────────
def _merge_near(base: dict, ratio: float, min_len: int, protect=frozenset()) -> dict:
    """把「拼写近似且频次悬殊」的键并到高频键。返回 {key: root_key}。

    进 base 的是**全部**键（含只有一种写法的键）—— 拼写错误的典型形态正是
    「错的那种只出现一两次」，它自己不成组，必须能被上面的高频键吸收。
    """
    parent = {k: k for k in base}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra == rb:
            return
        if base[ra].total >= base[rb].total:
            parent[rb] = ra
        else:
            parent[ra] = rb

    keys = [k for k in base
            if len(k) >= min_len and k not in protect and not k.isdigit()]
    keys.sort(key=lambda k: -base[k].total)

    # ① 重复字母压缩后相同 —— ASR 多打一个字母是最常见的错拼形态，
    #    这一条精准且低风险（mvvp/mvp、vibecooding/vibecoding）。
    squashed: dict = {}
    for k in keys:
        squashed.setdefault(_squash(k), []).append(k)
    for same in squashed.values():
        if len(same) < 2:
            continue
        same.sort(key=lambda k: -base[k].total)
        head = same[0]
        for other in same[1:]:
            hi, lo = base[head].total, base[other].total
            if lo <= 2 and hi >= max(2, lo * 2):
                union(head, other)

    # ② 通用模糊相似度：只把「偶发低频键」往高频键上并，避免 O(n²) 全量比较
    frequent = [k for k in keys if base[k].total > 2]
    rare = [k for k in keys if base[k].total <= 2]
    by_first: dict = {}
    for k in frequent:
        by_first.setdefault(k[0], []).append(k)
    if _fuzz is not None:
        for rk in rare:
            peers = by_first.get(rk[0])
            if not peers:
                continue
            for ck in peers:
                if abs(len(ck) - len(rk)) > 2:        # 长度差太大不可能只错一两个字
                    continue
                hi, lo = base[ck].total, base[rk].total
                if hi < max(3, lo * 2):
                    continue
                # 单字符编辑距离：长度够长时几乎必然是同一个词写错
                if len(ck) >= 6 and _lev(ck, rk) <= 1:
                    union(ck, rk)
                    continue
                if _fuzz.ratio(ck, rk) >= ratio:
                    union(ck, rk)


    # ③ 子序列（吞字）：短键是长键的保序子序列，说明中间漏掉了几个字符。
    #    vibcoding / vibecoding 这类只差一两个字符、又不是重复字母的情况，
    #    编辑距离会被算成替换，达不到 ratio 门槛，靠这条兜住。
    def _subseq_of(short: str, long: str) -> bool:
        it = iter(long)
        return all(ch in it for ch in short)

    for rk in rare:
        peers = by_first.get(rk[0])
        if not peers:
            continue
        for ck in peers:
            if len(ck) < 6 or ck == rk:
                continue
            gap = len(ck) - len(rk)
            if gap < 1 or gap > 3:            # 漏字一到三个，再多就不像同一个词
                continue
            if ck[0] != rk[0] or ck[-1] != rk[-1]:
                continue                      # 首尾骨架要一致，避免乱配
            hi, lo = base[ck].total, base[rk].total
            if hi < max(3, lo * 3):
                continue
            if _subseq_of(rk, ck):
                union(ck, rk)
    return {k: find(k) for k in base}


_KIND_STRENGTH = {KIND_MERGE: 3, KIND_BRAND: 2, KIND_NEAR: 1, KIND_CASE: 0}


def _merge_group(host: TermGroup, others: list) -> TermGroup:
    """把近似键的写法并入 host，重算规范形与置信度。

    kind 取成员中最"强"的一档：只要组内存在连写/分隔差异（merge）或驼峰品牌
    写法（brand），就仍属可自动应用的类别；只有全部成员都是「同一写法」或
    「仅大小写差异」时，才降级为 near（只建议、不自动改）。
    """
    members = [host] + others
    strongest = max(members, key=lambda g: _KIND_STRENGTH.get(g.kind, 0)).kind
    # 跨键合并本身说明是"写错了"：只有组内存在连写/品牌差异时才保持可自动应用，
    # 否则标记为 near（进建议区，由用户确认）。
    merged_kind = strongest if strongest in (KIND_MERGE, KIND_BRAND) else KIND_NEAR
    surface_map: dict = {}
    for g in members:
        for s in g.surfaces:
            cur = surface_map.get(s.text)
            if cur is None:
                surface_map[s.text] = TermSurface(s.text, s.count, s.first_seg)
            else:
                cur.count += s.count
                cur.first_seg = min(cur.first_seg, s.first_seg)
    merged = TermGroup(key=host.key, kind=merged_kind,
                       surfaces=sorted(surface_map.values(), key=lambda x: (-x.count, x.text)))
    merged.total = sum(s.count for s in merged.surfaces)
    merged.canonical = _pick_canonical(merged.surfaces)
    changed = sum(s.count for s in merged.surfaces if s.text != merged.canonical)
    merged.confidence = (changed / merged.total) if merged.total else 0.0
    return merged


# ── 对外入口 ───────────────────────────────────────────
def build_plan(segments: list, near: bool = True, ratio: float = 90.0,
               min_len: int = _NEAR_MIN_LEN,
               protect_extra: Optional[Iterable[str]] = None) -> TermFixPlan:
    """扫描段落，产出术语归一计划（纯计算，不改动入参）。"""
    raw, tokens, chars = _collect(segments)
    if not raw:
        return TermFixPlan(groups=[], tokens=tokens, chars=chars)

    extra = {_key_of(w) for w in (protect_extra or []) if w and _key_of(w)}
    protect = PROTECT_WORDS | extra if extra else PROTECT_WORDS

    # 1) 全部键（含只有一种写法的）先各自成组
    base = {key: _make_group(key, surfaces) for key, surfaces in raw.items()}

    # 2) 跨键近似聚类（near）—— 只有开启时才把低频错拼并到高频词
    root = _merge_near(base, ratio=ratio, min_len=min_len, protect=protect) if near \
        else {k: k for k in base}

    # 3) 按根聚合
    buckets: dict = {}
    for key, group in base.items():
        buckets.setdefault(root.get(key, key), []).append(group)

    groups: list = []
    for root_key, members in buckets.items():
        if len(members) == 1:
            group = members[0]
        else:
            members.sort(key=lambda g: (-g.total, g.key))
            group = _merge_group(members[0], members[1:])
        if group.changed <= 0:
            continue                              # 没有需要改写的形态
        # 通用词只做形式归一，不做大小写改写（避免 ai → Ai 这类无意义变动）
        if group.key in protect and group.kind == KIND_CASE:
            continue
        groups.append(group)

    plan = TermFixPlan(groups=sorted(groups, key=lambda g: (-g.total, g.key)),
                       tokens=tokens, chars=chars)
    return plan


def _compile_pairs(groups: list, kinds: Iterable[str]) -> tuple:
    """把计划编译成 (正则, {surface: canonical}, 处理组数)。"""
    wanted = set(kinds)
    table: dict = {}
    hit_groups = 0
    for group in groups:
        if group.kind not in wanted or not group.canonical:
            continue
        picked = [(s.text, group.canonical) for s in group.surfaces
                  if s.text and s.text != group.canonical]
        if not picked:
            continue
        hit_groups += 1
        for src, dst in picked:
            table[src] = dst
    if not table:
        return None, {}, 0
    alts = "|".join(re.escape(s) for s in sorted(table, key=len, reverse=True))
    # 词边界：前后都不能是字母/数字，保证中文紧贴（用vibecoding）也能命中，
    # 且不会命中更长的拉丁词（saas 里的 ai 之类）。
    pattern = re.compile(r"(?<![A-Za-z0-9])(?:%s)(?![A-Za-z0-9])" % alts)
    return pattern, table, hit_groups


def normalize_text(text: str, plan: TermFixPlan, kinds: Iterable[str] = AUTO_KINDS) -> tuple:
    """按计划替换单段文本，返回 (新文本, 替换处数)。"""
    pattern, table, _ = _compile_pairs(plan.groups, kinds)
    if pattern is None or not text:
        return text, 0
    matched = 0

    def _sub(m):
        nonlocal matched
        matched += 1
        return table[m.group(0)]

    return pattern.sub(_sub, text), matched


def normalize_segments(segments: list, plan: TermFixPlan,
                       kinds: Iterable[str] = AUTO_KINDS) -> tuple:
    """按计划替换段落列表，返回 (新段落列表, stats)。

    不修改入参：Segment 会被浅拷贝后替换 text，其它字段（时间轴/说话人）原样保留。
    """
    pattern, table, hit_groups = _compile_pairs(plan.groups, kinds)
    stats = {"matched": 0, "segments": 0, "groups": hit_groups}
    if pattern is None:
        return list(segments), stats

    out: list = []
    for seg in segments:
        text = _seg_text(seg)
        if not text:
            out.append(seg)
            continue
        count = 0

        def _sub(m, _text=None):
            nonlocal count
            count += 1
            return table[m.group(0)]

        new_text = pattern.sub(_sub, text)
        if count <= 0 or new_text == text:
            out.append(seg)
            continue
        stats["matched"] += count
        stats["segments"] += 1
        out.append(_replace_seg_text(seg, new_text))
    return out, stats


def _replace_seg_text(seg, new_text: str):
    """复制一个 Segment（或 dict / str）并替换其 text。"""
    if isinstance(seg, str):
        return new_text
    if isinstance(seg, dict):
        copied = dict(seg)
        copied["text"] = new_text
        return copied
    try:
        copied = copy_seg(seg)
        copied.text = new_text
        return copied
    except Exception:                              # pragma: no cover - 兜底
        return seg


def copy_seg(seg):
    """Segment 的浅拷贝（Segment 是 dataclass，用 replace 更稳）。"""
    try:
        import dataclasses
        return dataclasses.replace(seg)
    except Exception:                              # pragma: no cover
        import copy as _copy
        return _copy.copy(seg)

# ── 术语提示词自举（用户没有术语表时的替代来源）────────────
_PROMPT_STOP = frozenset("""
hello hi hey yeah yep nope ok okay um uh hmm mm well just really actually maybe
gonna wanna gonna ya oh ah eh wow thanks thank please sorry bye
one two three four five six seven eight nine ten first second third
""".split())

_PROMPT_HEAD = "以下是本次音频中的专有名词与英文术语，请统一输出英文原形，不要音译成汉字："

#: 即便是英文原文也不需要提示的泛用词（写错也不影响理解，白占 prompt 窗口）
_COMMON_EN = frozenset("""
code coding call calling button line point word words text note notes
team data file files name type size case step plan level page list item items flow
time times date week month year day part piece thing things people person
good bad big small new old first last next more less much very
system user users model models test tests input output result results
""".split())


def _text_of(seg) -> str:
    """兼容 str / dict / Segment 三种段落形态取正文。"""
    if isinstance(seg, str):
        return seg
    if isinstance(seg, dict):
        return seg.get("text") or ""
    return getattr(seg, "text", "") or ""


def suggest_prompt(segments, min_count: int = 3, min_len: int = 3, limit: int = 24,
                   protect_extra=None, max_chars: int = 240) -> str:
    """从转写结果里自举「高频英文术语」，拼成可直接喂给 ASR 的提示词。

    场景：用户拿不出术语表时，用已有的转写结果统计高频拉丁词（同一门课、同一
    系列会议里术语高度复用），生成 initial_prompt / CrispASR set_ask 文本，
    下一份音频转写时引擎就会把这些词按英文输出，而不是音译成「外比扣丁」。

    纯计算、无副作用；结果受 max_chars 约束（whisper.cpp 的 prompt 窗口约
    224 token，中文引导语 + 术语清单需留余量）。
    """
    extra = {str(w).strip().lower() for w in (protect_extra or []) if str(w).strip()}
    counts: dict = {}
    forms: dict = {}
    for seg in segments or []:
        for m in _TOKEN_RE.finditer(_text_of(seg)):
            tok = m.group(0)
            low = tok.lower()
            if (len(low) < min_len or low in PROTECT_WORDS or low in _PROMPT_STOP
                    or low in _COMMON_EN or low in extra):
                continue
            if len(low) == 1:
                continue
            counts[low] = counts.get(low, 0) + 1
            # 保留出现最多的书写形态（大小写以高频形态为准）
            slot = forms.setdefault(low, {})
            slot[tok] = slot.get(tok, 0) + 1
    ranked = [(low, c) for low, c in counts.items() if c >= min_count]
    ranked.sort(key=lambda kv: (-kv[1], kv[0]))
    words: list = []
    used = 0
    for low, c in ranked:
        form = max(forms[low].items(), key=lambda kv: kv[1])[0]
        if form in words:
            continue
        if used + len(form) + 1 > max_chars - len(_PROMPT_HEAD):
            break
        words.append(form)
        used += len(form) + 1
        if len(words) >= limit:
            break
    if not words:
        return ""
    return _PROMPT_HEAD + "、".join(words)

