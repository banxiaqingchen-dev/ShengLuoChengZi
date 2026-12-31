"""面试关键词命中定位与窗口展开（纯本地计算，零 token 成本）。

这是「面试素材提炼」三步流水线的前两步：先把整篇段落扫一遍找出命中点，
再把命中点前后若干段展开成连续窗口并按重叠关系合并。真正的抽词只在这些
窗口里做（见 interview_prompt），窗口外的内容一律不送模型。

为什么不直接在全文上跑模型：155 分钟的课三万来字，全篇送既贵又发散；
面试技巧通常集中在有限的几段里，先收窄到 800 到 1200 字的窗口，命中率反而更高。

设计约束：
- core 层只做纯函数，不读文件、不写文件、不打日志。
- 段号 pid 统一用 1 起的段序号，与转写、精校产物保持同一套编号。
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any, Iterable, Optional

__all__ = [
    "DEFAULT_KEYWORDS",
    "ALIASES",
    "seg_fields",
    "format_time",
    "scan",
    "plan_batches",
]

# 三组默认词表（对应规划文档 4.1）。
# core：命中即算，单独出现就展开窗口；
# related：与面试同一语境，默认启用，缺了会漏掉紧邻的技巧段；
# noise：单独出现多半在讲别的，必须落在已有窗口内才算。
DEFAULT_KEYWORDS: dict[str, list[str]] = {
    "core": ["面试", "面经", "面试官", "interviewer"],
    "related": ["校招", "秋招", "春招", "社招", "群面", "一面", "二面", "三面",
                "终面", "简历", "笔试", "HR面", "offer", "自我介绍", "反问环节", "STAR"],
    "noise": ["岗位", "薪资", "跳槽", "入职"],
}

# ASR 常见错写：把「面试」听成「面视」、把「面经」听成「面精」。
# 命中变体照样算命中，但要记下原写法，报告里单独统计，方便用户判断词表要不要补。
ALIASES: dict[str, tuple[str, ...]] = {
    "面试": ("面视",),
    "面试官": ("面视官",),
    "面经": ("面精", "面径", "面镜"),
    "面试题": ("面视题",),
    "interviewer": ("interviewers", "interviewed", "interview"),
    "自我介绍": ("自我介绍环节",),
}

# 段尾标点：窗口向前后外扩时用它判断是否已经落在语句边界上。
SENT_END = "。！？!?；;…\"'”’）)】]"

_SPACES = " \t\u3000\u00a0"
_CJK = re.compile(r"[\u4e00-\u9fff]")

# 轮次短词（一面/二面/三面）容易撞上「一方面」「一面说一面写」这类日常表达，
# 前后各设一道护栏：前面不能是「方/另/那/这/每/两」，后面不能直接接「说/讲/写/做/谈/笑」。
_ROUND_WORDS = {"一面", "二面", "三面"}
_ROUND_BAD_PREV = "方另那这每两"
_ROUND_BAD_NEXT = "说讲写做谈笑"

WINDOW_SCAN_MAX = 8          # 窗口半径上限（规划文档：界面可调 1 到 8）
MERGE_GAP = 3                # 相邻窗口之间最多允许空 3 段，超过就不再合并
BATCH_MAX_CHARS = 15000      # 单次送模型字数上限，超出按片段顺序切批


# ── 段字段兼容 ─────────────────────────────────────────
def seg_fields(seg: Any) -> tuple[float, float, str]:
    """兼容 dataclass（Segment）与 dict 两种段落形态，取出 (start, end, text)。"""
    if isinstance(seg, dict):
        start = seg.get("start", seg.get("start_time", 0.0))
        end = seg.get("end", seg.get("end_time", 0.0))
        text = seg.get("text", "")
    else:
        start = getattr(seg, "start", getattr(seg, "start_time", 0.0))
        end = getattr(seg, "end", getattr(seg, "end_time", 0.0))
        text = getattr(seg, "text", "")
    try:
        s = float(start or 0.0)
    except (TypeError, ValueError):
        s = 0.0
    try:
        e = float(end or 0.0)
    except (TypeError, ValueError):
        e = 0.0
    return s, e, str(text or "")


def format_time(seconds: float) -> str:
    """秒 → `HH:MM:SS`，与模型输入里的 `[00:12:31]` 标记保持一致。"""
    try:
        total = int(max(0.0, float(seconds or 0.0)))
    except (TypeError, ValueError):
        total = 0
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


# ── 归一化与正则 ───────────────────────────────────────
def _normalize(text: str) -> tuple[str, list[int]]:
    """去掉汉字之间被 ASR 插入的空格，同时保留「归一位置 → 原文位置」映射。

    只删「汉字 空格 汉字」这一种，英文之间的空格必须留着，否则 `HR 面`、
    `AI 产品` 这类术语会被粘成一坨，命中反而更差。
    """
    chars: list[str] = []
    idx: list[int] = []
    n = len(text)
    for i, ch in enumerate(text):
        if ch in _SPACES:
            prev = text[i - 1] if i > 0 else ""
            nxt = text[i + 1] if i + 1 < n else ""
            if _CJK.match(prev) and _CJK.match(nxt):
                continue
        chars.append(ch)
        idx.append(i)
    return "".join(chars), idx


def _pattern(surface: str) -> re.Pattern:
    pat = re.escape(surface)
    if surface in _ROUND_WORDS:
        pat = f"(?<![{_ROUND_BAD_PREV}]){pat}(?![{_ROUND_BAD_NEXT}])"
    flags = re.IGNORECASE if re.search(r"[A-Za-z]", surface) else 0
    return re.compile(pat, flags)


def _compile_terms(core: Iterable[str], related: Iterable[str], noise: Iterable[str],
                   enable_related: bool = True) -> list[tuple[str, str, str, re.Pattern]]:
    """展开成 (组别, 规范词, 实际写法, 正则) 列表，别名一并纳入。"""
    out: list[tuple[str, str, str, re.Pattern]] = []
    groups = [("core", core), ("related", related), ("noise", noise)]
    for group, terms in groups:
        if group == "related" and not enable_related:
            continue
        for keyword in terms:
            kw = str(keyword or "").strip()
            if not kw:
                continue
            surfaces = [kw, *ALIASES.get(kw, ())]
            seen: set[str] = set()
            for surface in surfaces:
                norm = _normalize(str(surface))[0].strip()
                if not norm or norm in seen:
                    continue
                seen.add(norm)
                out.append((group, kw, norm, _pattern(norm)))
    return out


def _ends_sentence(text: str) -> bool:
    return bool(text) and text.rstrip()[-1:] in SENT_END


def _clamp(value: int, low: int, high: int) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError):
        v = low
    return max(low, min(high, v))


# ── 主流程 ─────────────────────────────────────────────
def scan(segments: Iterable[Any], keywords: Optional[dict] = None,
         before: int = 5, after: int = 5, extra: Optional[Iterable[str]] = None,
         enable_related: bool = True, force_full: bool = False) -> dict:
    """扫描整篇段落，返回命中点、合并后的窗口与覆盖率统计。

    extra 是用户手工补的词，按核心词处理（单独出现也展开窗口）。
    force_full 为真时不看词表，直接把全篇做成一个窗口，成本和发散风险由用户承担。
    """
    segs = list(segments or [])
    total = len(segs)
    texts: list[str] = []
    times: list[tuple[float, float]] = []
    for seg in segs:
        start, end, text = seg_fields(seg)
        texts.append(text)
        times.append((start, end))
    total_chars = sum(len(t) for t in texts)

    kw = dict(DEFAULT_KEYWORDS)
    if isinstance(keywords, dict):
        for key in ("core", "related", "noise"):
            if keywords.get(key):
                kw[key] = [str(x) for x in keywords[key]]
    core = list(kw["core"])
    for word in (extra or []):
        word = str(word or "").strip()
        if word and word not in core:
            core.append(word)

    radius_before = _clamp(before, 1, WINDOW_SCAN_MAX)
    radius_after = _clamp(after, 1, WINDOW_SCAN_MAX)

    hits: list[dict] = []
    by_keyword: Counter = Counter()
    variant_count = 0
    terms = _compile_terms(core, kw["related"], kw["noise"], enable_related)
    for i, text in enumerate(texts):
        if not text.strip():
            continue
        norm, idx = _normalize(text)
        taken: set[tuple[int, int, str]] = set()
        for group, keyword, surface, rx in terms:
            for m in rx.finditer(norm):
                key = (m.start(), m.end(), keyword)
                if key in taken:
                    continue
                taken.add(key)
                raw_start = idx[m.start()]
                raw_end = idx[m.end() - 1] + 1
                raw = text[raw_start:raw_end]
                is_variant = raw != keyword and raw != surface
                if is_variant:
                    variant_count += 1
                by_keyword[keyword] += 1
                hits.append({
                    "pid": i + 1,
                    "index": i,
                    "start": round(times[i][0], 2),
                    "end": round(times[i][1], 2),
                    "time": format_time(times[i][0]),
                    "keyword": keyword,
                    "surface": raw,
                    "group": group,
                    "variant": is_variant,
                    "context": text[max(0, raw_start - 24):raw_end + 24].strip(),
                })

    anchors = sorted({h["index"] for h in hits if h["group"] != "noise"})
    if force_full and total:
        ranges = [[0, total - 1]]
    else:
        ranges = []
        for i in anchors:
            a = max(0, i - radius_before)
            b = min(total - 1, i + radius_after)
            # 向语句边界外扩，避免窗口起点把一句话切成半截；最多再多吃 3 段
            step = 0
            while a > 0 and step < 3 and not _ends_sentence(texts[a - 1]):
                a -= 1
                step += 1
            step = 0
            while b < total - 1 and step < 3 and not _ends_sentence(texts[b]):
                b += 1
                step += 1
            ranges.append([a, b])

    windows: list[dict] = []
    for a, b in ranges:
        if windows and a - int(windows[-1]["pid_end"]) - 1 <= MERGE_GAP:
            merged = windows[-1]
            merged["pid_end"] = max(int(merged["pid_end"]), b + 1)
        else:
            windows.append({"pid_start": a + 1, "pid_end": b + 1})
    for order, win in enumerate(windows, start=1):
        a = int(win.pop("pid_start")) - 1
        b = int(win["pid_end"]) - 1
        inner = [h for h in hits if a <= h["index"] <= b]
        words: list[str] = []
        for h in inner:
            if h["keyword"] not in words:
                words.append(h["keyword"])
        win.update({
            "index": order,
            "pid_start": a + 1,
            "pids": [p + 1 for p in range(a, b + 1)],
            "keywords": words,
            "chars": sum(len(texts[p]) for p in range(a, b + 1)),
            "start": round(times[a][0], 2),
            "time": format_time(times[a][0]),
            "end": round(times[b][1], 2),
            "hits": [{"pid": h["pid"], "keyword": h["keyword"],
                      "surface": h["surface"], "time": h["time"]} for h in inner],
            "segments": [{"pid": p + 1, "time": format_time(times[p][0]),
                          "text": texts[p]} for p in range(a, b + 1)],
        })
    # 噪声词只在窗口内计数：单独出现的「岗位」「薪资」不触发，也不进报告
    covered = {p for win in windows for p in win["pids"]}
    kept_hits = [h for h in hits if h["group"] != "noise" or h["pid"] in covered]
    dropped = len(hits) - len(kept_hits)

    covered_segments = len(covered)
    chars = sum(win["chars"] for win in windows)
    stats = {
        "total_segments": total,
        "total_chars": total_chars,
        "hit_count": len(kept_hits),
        "raw_hit_count": len(hits),
        "window_count": len(windows),
        "covered_segments": covered_segments,
        "coverage": round(covered_segments * 100.0 / max(1, total), 1),
        "chars": chars,
        "coverage_chars": round(chars * 100.0 / max(1, total_chars), 1),
        "variant_count": variant_count,
        "noise_dropped": dropped,
        "keyword_counts": dict(by_keyword.most_common()),
        "enable_related": bool(enable_related),
        "before": radius_before,
        "after": radius_after,
        "force_full": bool(force_full),
    }
    return {"hits": kept_hits, "windows": windows, "stats": stats}


def plan_batches(windows: Iterable[dict], max_chars: int = BATCH_MAX_CHARS) -> list[dict]:
    """把窗口按顺序切成若干批，每批字数不超过 max_chars。

    单个窗口本身超标（例如强制全篇模式）时继续按段落切，保证不会一次性
    把几万字塞进一次请求；批次之间在服务层串行执行。
    """
    limit = max(2000, int(max_chars or BATCH_MAX_CHARS))
    units: list[dict] = []
    for win in windows or []:
        if int(win.get("chars") or 0) <= limit:
            units.append(dict(win))
            continue
        buf: list[dict] = []
        chars = 0
        for seg in win.get("segments") or []:
            seg_len = len(str(seg.get("text") or ""))
            if buf and chars + seg_len > limit:
                units.append(_unit(win, buf, chars))
                buf, chars = [], 0
            buf.append(seg)
            chars += seg_len
        if buf:
            units.append(_unit(win, buf, chars))

    batches: list[dict] = []
    cur: list[dict] = []
    chars = 0
    for unit in units:
        if cur and chars + int(unit["chars"]) > limit:
            batches.append(_batch(cur, chars))
            cur, chars = [], 0
        cur.append(unit)
        chars += int(unit["chars"])
    if cur:
        batches.append(_batch(cur, chars))
    return batches


def _unit(win: dict, segs: list[dict], chars: int) -> dict:
    pids = [int(s.get("pid") or 0) for s in segs]
    return {
        "index": win.get("index"),
        "pid_start": min(pids) if pids else 0,
        "pid_end": max(pids) if pids else 0,
        "pids": pids,
        "keywords": list(win.get("keywords") or []),
        "chars": chars,
        "start": win.get("start", 0.0),
        "time": win.get("time", ""),
        "segments": list(segs),
    }


def _batch(units: list[dict], chars: int) -> dict:
    pids: list[int] = []
    for unit in units:
        pids.extend(unit["pids"])
    return {"units": list(units), "pids": pids, "chars": chars}
