"""面试素材抽取的提示词、结果解析与成篇（纯函数，不碰 IO）。

三件事都在这里：
1. 把窗口片段拼成带 `[P1051][00:12:31]` 标记的模型输入；
2. 解析模型返回的四类结构化条目，并把越窗的 pid 直接丢弃（硬拦截）；
3. 跨片段归并去重 + 拼成固定六段的 Markdown 成篇。

为什么把「越窗丢弃」放在 core：这是纯数据校验，任何入口（服务层、重试、
未来批处理）都必须走同一条判断，放在解析函数里才不会被绕过。
"""

from __future__ import annotations

import json
import re
from difflib import SequenceMatcher
from typing import Any, Iterable, Mapping, Optional

from app.core import prompt_guard as PG
from app.i18n import t
from app.core import prompt_params as PPM
from app.core import prompt_vault as _vault

__all__ = [
    "STAGES",
    "SYSTEM",
    "build_system",
    "TOPICS",
    "GROUP_LABELS",
    "build_extract_user",
    "build_retry_user",
    "parse_extract",
    "prune",
    "merge_blocks",
    "build_markdown",
    "norm_title",
]

STAGES = ("自我介绍", "项目讲述", "追问应对", "反问", "收尾", "通用")
TOPICS = ("方法论", "案例", "数据", "行业认知", "工具链")

GROUP_LABELS = {
    "interview_tips": "面试技巧",
    "usable_material": "可用素材",
    "likely_questions": "可能被问到的问题",
    "terms": "术语与行业话术",
}

SIMILAR = 0.86          # 同组标题相似度阈值，超了就算同一条，只并引用不重复写正文

SYSTEM = _vault.body("interview_system")


def build_system(params: Mapping[str, Any] | None = None) -> str:
    """面试抽取的系统提示词：正文 + 参数附录 + 数据边界条款。"""
    body = SYSTEM.strip()
    extra = PPM.overlay("interview", params)
    return PG.harden(f"{body}\n\n{extra}" if extra else body)


def build_extract_user(units: Iterable[dict]) -> str:
    """把窗口片段拼成模型输入，每段前面带 [P段号][时:分:秒] 标记。"""
    lines: list[str] = []
    for unit in units:
        head = f"【片段 {unit.get('index')}｜段 {unit.get('pid_start')}-{unit.get('pid_end')}｜命中词：{'、'.join(unit.get('keywords') or []) or '无'}】"
        lines.append(head)
        for seg in unit.get("segments") or []:
            text = str(seg.get("text") or "").strip()
            if not text:
                continue
            lines.append(f"[P{seg.get('pid')}][{seg.get('time')}] {text}")
    # 片段正文来自转写产物，整段夹进分隔符，注入语句只能当文本处理
    body = PG.wrap("\n".join(lines), "面试相关片段，每行以 [P段号][时间] 开头")
    return (f"{body}\n\n"
            "请按系统提示的 JSON 结构输出，pid 只能取上面出现过的段号。")


def build_retry_user(pids: Iterable[int], reason: str) -> str:
    """整片解析失败时补一轮，把失败原因说清楚，避免模型重复同样的错。"""
    nums = "、".join(f"P{int(p)}" for p in pids)
    return (f"上一轮输出无法解析（原因：{reason}）。请只针对 {nums} 这些段重新输出，"
            f"仍然是同一个 JSON 对象，四个键都要有，pid 必须是整数。")


def _strip_fences(raw: str) -> str:
    text = str(raw or "").strip()
    if "```" in text:
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"```\s*$", "", text).strip()
    return text


def _as_int(value: Any) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return 0


def _as_list(value: Any) -> list:
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        return [value]
    return []


def parse_extract(raw: str) -> dict:
    """解析模型输出，容错走「先整体 JSON、再抠最外层花括号」两步。

    解析不出来就抛 ValueError，由服务层决定重试还是回退。
    """
    text = _strip_fences(raw)
    data: Any = None
    if text:
        try:
            data = json.loads(text)
        except ValueError:
            start, end = text.find("{"), text.rfind("}")
            if start >= 0 and end > start:
                try:
                    data = json.loads(text[start:end + 1])
                except ValueError:
                    data = None
    if not isinstance(data, dict):
        raise ValueError(t("返回不是合法 JSON 对象"))

    out: dict[str, list[dict]] = {key: [] for key in GROUP_LABELS}
    for item in _as_list(data.get("interview_tips")):
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        pid = _as_int(item.get("pid"))
        if not title or not pid:
            continue
        stage = str(item.get("stage") or "通用").strip()
        out["interview_tips"].append({
            "stage": stage if stage in STAGES else "通用",
            "title": title,
            "detail": str(item.get("detail") or "").strip(),
            "quote": str(item.get("quote") or "").strip(),
            "pid": pid,
        })
    for item in _as_list(data.get("usable_material")):
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        pid = _as_int(item.get("pid"))
        if not title or not pid:
            continue
        topic = str(item.get("topic") or "方法论").strip()
        out["usable_material"].append({
            "topic": topic if topic in TOPICS else "方法论",
            "title": title,
            "detail": str(item.get("detail") or "").strip(),
            "quote": str(item.get("quote") or "").strip(),
            "pid": pid,
        })
    for item in _as_list(data.get("likely_questions")):
        if not isinstance(item, dict):
            continue
        question = str(item.get("question") or "").strip()
        pid = _as_int(item.get("pid"))
        if not question or not pid:
            continue
        out["likely_questions"].append({
            "question": question,
            "answer_sketch": str(item.get("answer_sketch") or "").strip(),
            "pid": pid,
        })
    for item in _as_list(data.get("terms")):
        if not isinstance(item, dict):
            continue
        term = str(item.get("term") or "").strip()
        pid = _as_int(item.get("pid"))
        if not term or not pid:
            continue
        out["terms"].append({
            "term": term,
            "meaning": str(item.get("meaning") or "").strip(),
            "pid": pid,
        })
    return out


def prune(data: dict, allowed_pids: Iterable[int]) -> tuple[dict, int]:
    """把 pid 不在本次窗口集合里的条目剔掉，返回 (清洗后数据, 被拒条数)。

    这是防「模型回退到全篇记忆或自行发挥」的硬拦截：宁可少几条，也不让
    报告里出现窗口外的内容。同一条目多条 pid 的场景不存在，一条一判即可。
    """
    allowed = {int(p) for p in allowed_pids or []}
    out: dict[str, list[dict]] = {key: [] for key in GROUP_LABELS}
    rejected = 0
    for key, items in (data or {}).items():
        if key not in out:
            continue
        for item in items or []:
            if _as_int(item.get("pid")) in allowed:
                out[key].append(dict(item))
            else:
                rejected += 1
    return out, rejected


def norm_title(text: str) -> str:
    """标题归一：去标点空格、统一大小写，用于判重。"""
    raw = str(text or "").strip().lower()
    raw = re.sub(r"[\s，。、；：！？,.;:!?\"'“”‘’（）()\[\]【】\-—_/]+", "", raw)
    return raw


def _similar(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a == b:
        return True
    return SequenceMatcher(None, a, b).ratio() >= SIMILAR


def _merge_group(items: list[dict], key_fields: tuple[str, ...],
                 title_field: str) -> list[dict]:
    """同组按 (分组字段 + 归一标题) 归并，保留全部 quote 与 pid。"""
    out: list[dict] = []
    for item in items:
        group_key = tuple(str(item.get(f) or "") for f in key_fields)
        norm = norm_title(item.get(title_field))
        target = None
        for exist in out:
            if tuple(str(exist.get(f) or "") for f in key_fields) != group_key:
                continue
            if _similar(norm_title(exist.get(title_field)), norm):
                target = exist
                break
        if target is None:
            fresh = dict(item)
            fresh["pids"] = [int(item.get("pid") or 0)]
            fresh["quotes"] = [item.get("quote")] if item.get("quote") else []
            out.append(fresh)
            continue
        pid = int(item.get("pid") or 0)
        if pid not in target["pids"]:
            target["pids"].append(pid)
        quote = item.get("quote")
        if quote and quote not in target["quotes"]:
            target["quotes"].append(quote)
        if not target.get("detail") and item.get("detail"):
            target["detail"] = item.get("detail")
        if not target.get("answer_sketch") and item.get("answer_sketch"):
            target["answer_sketch"] = item.get("answer_sketch")
        if not target.get("meaning") and item.get("meaning"):
            target["meaning"] = item.get("meaning")
    return out


def merge_blocks(blocks: Iterable[dict]) -> dict:
    """跨片段/跨批次归并四类条目，去重后按原顺序返回。"""
    tips: list[dict] = []
    mats: list[dict] = []
    questions: list[dict] = []
    terms: list[dict] = []
    for block in blocks or []:
        tips.extend(block.get("interview_tips") or [])
        mats.extend(block.get("usable_material") or [])
        questions.extend(block.get("likely_questions") or [])
        terms.extend(block.get("terms") or [])
    return {
        "interview_tips": _merge_group(tips, ("stage",), "title"),
        "usable_material": _merge_group(mats, ("topic",), "title"),
        "likely_questions": _merge_group(questions, (), "question"),
        "terms": _merge_group(terms, (), "term"),
    }


# ── 成篇 ───────────────────────────────────────────────
def _clip(text: str, limit: int = 200) -> str:
    raw = " ".join(str(text or "").split())
    return raw if len(raw) <= limit else raw[:limit] + "…"


def build_markdown(result: dict, meta: dict) -> str:
    """按固定六段拼成 Markdown（docx 由 infra/docx_writer 从同一份 Markdown 转）。"""
    stats = meta.get("stats") or {}
    tips = result.get("interview_tips") or []
    mats = result.get("usable_material") or []
    questions = result.get("likely_questions") or []
    terms = result.get("terms") or []
    source = str(meta.get("source_name") or meta.get("job_id") or "")
    lines: list[str] = [f"# 面试材料 {source}", ""]

    conclusion = (f"本篇共命中 {stats.get('hit_count', 0)} 处面试相关表述，"
                  f"合并为 {stats.get('window_count', 0)} 个片段，"
                  f"覆盖 {stats.get('covered_segments', 0)}/{stats.get('total_segments', 0)} 段"
                  f"（{stats.get('coverage', 0)}%）；"
                  f"送模型 {stats.get('chars', 0)} 字，"
                  f"抽出技巧 {len(tips)} 条、素材 {len(mats)} 条、"
                  f"预判问题 {len(questions)} 条、术语 {len(terms)} 条。")
    if meta.get("model"):
        conclusion += f" 本次使用模型 {meta['model']}。"
    lines += ["## 一、一句话结论", "", conclusion, ""]

    lines += ["## 二、面试技巧", ""]
    if not tips:
        lines += ["本篇片段里没有抽到成型的面试技巧。", ""]
    else:
        for stage in STAGES:
            group = [t for t in tips if t.get("stage") == stage]
            if not group:
                continue
            lines += [f"### {stage}", ""]
            for item in group:
                lines.append(f"- **{_clip(item.get('title'), 60)}**：{_clip(item.get('detail'), 160)}")
                quote = _clip((item.get("quotes") or [item.get("quote")])[0] if (item.get("quotes") or item.get("quote")) else "", 120)
                if quote:
                    lines.append(f"  > 原话：{quote}")
            lines.append("")

    lines += ["## 三、可用素材", ""]
    if not mats:
        lines += ["本篇片段里没有抽到可直接复用的素材。", ""]
    else:
        for topic in TOPICS:
            group = [m for m in mats if m.get("topic") == topic]
            if not group:
                continue
            lines += [f"### {topic}", ""]
            for item in group:
                lines.append(f"- **{_clip(item.get('title'), 60)}**：{_clip(item.get('detail'), 160)}")
                quote = _clip((item.get("quotes") or [item.get("quote")])[0] if (item.get("quotes") or item.get("quote")) else "", 120)
                if quote:
                    lines.append(f"  > 原话：{quote}")
            lines.append("")

    lines += ["## 四、可能被问到的问题与答法", ""]
    if not questions:
        lines += ["暂无预判问题。", ""]
    else:
        for i, item in enumerate(questions, start=1):
            lines.append(f"{i}. **{_clip(item.get('question'), 80)}**")
            sketch = _clip(item.get("answer_sketch"), 220)
            if sketch:
                lines.append(f"   - 答法：{sketch}")
        lines.append("")

    lines += ["## 五、术语与行业话术", ""]
    if not terms:
        lines += ["暂无术语条目。", ""]
    else:
        for item in terms:
            lines.append(f"- **{_clip(item.get('term'), 40)}**：{_clip(item.get('meaning'), 160)}")
        lines.append("")

    lines += ["## 六、面试片段溯源表", ""]
    windows = meta.get("windows") or []
    if not windows:
        lines += ["本篇没有检测到面试相关表述，溯源表为空。", ""]
    else:
        for win in windows:
            words = "、".join(win.get("keywords") or []) or "无"
            lines.append(f"- 片段 {win.get('index')}：{win.get('time', '')} 起，"
                         f"命中词 {words}，覆盖段 P{win.get('pid_start')}-P{win.get('pid_end')}"
                         f"（{win.get('chars', 0)} 字，{len(win.get('pids') or [])} 段）")
        lines.append("")
    if meta.get("rejected"):
        lines += [f"> 本次另有 {meta['rejected']} 条输出因 pid 不在窗口内被丢弃（越窗拦截）。", ""]
    return "\n".join(lines).strip() + "\n"
