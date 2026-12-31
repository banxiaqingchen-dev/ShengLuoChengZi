"""Key 笔记：素材拼装与分段切分（纯函数，无 IO、无全局状态）。

本模块属于 core 层，只做字符串与列表运算：
- 把 Job 的 segments 编成带 `[Pxxx]` 段号的全文；
- 按字数区间在段落边界切片，保留少量重叠避免跨片丢失引文；
- 按提示词要求的输入格式拼装 map / merge / 成篇三处的 user 消息。

提示词正文由 infra/prompt_store.py 读取后作为参数传入，core 不碰文件系统。
"""
from __future__ import annotations

from app.core import prompt_guard as PG
from app.core import prompt_params as PPM

import re
from typing import Any, Iterable, Sequence

# ── 切片参数（与 F11 方案一致）──────────────────────────────
MIN_CHUNK_CHARS = 3000
MAX_CHUNK_CHARS = 5000
OVERLAP_CHARS = 200

PID_FMT = "P%03d"

_BLANK_LINE = re.compile(r"[ \t]*\n+[ \t]*")


def seg_text(seg: Any) -> str:
    """取单段文本，兼容 Segment dataclass 与 dict（旧 job.json）。"""
    if isinstance(seg, dict):
        raw = seg.get("text") or ""
    else:
        raw = getattr(seg, "text", "") or ""
    text = str(raw).strip()
    # 段内换行会破坏 [Pxxx] 一行一段的格式，压成单行
    return _BLANK_LINE.sub(" ", text).strip()


def numbered(segments: Sequence[Any]) -> list[tuple[str, str]]:
    """segments → [(段号, 文本)]，空段丢弃，段号从 P001 起连续编号。"""
    rows: list[tuple[str, str]] = []
    for seg in segments or []:
        text = seg_text(seg)
        if not text:
            continue
        rows.append((PID_FMT % (len(rows) + 1), text))
    return rows


def count_chars(rows: Iterable[tuple[str, str]]) -> int:
    """素材正文字数（不含段号）。"""
    return sum(len(text) for _, text in rows)


def format_duration(seconds: float) -> str:
    """秒 → 中文时长，用于素材信息与产物文件名。"""
    total = int(round(float(seconds or 0)))
    if total <= 0:
        return "未知"
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h} 小时 {m} 分 {s} 秒"
    if m:
        return f"{m} 分 {s} 秒"
    return f"{s} 秒"


def duration_token(seconds: float) -> str:
    """秒 → 文件名用时长标记（中文与空格都不进文件名）。"""
    total = int(round(float(seconds or 0)))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h{m:02d}m{s:02d}s"
    return f"{m}m{s:02d}s"


def compose_material(rows: Sequence[tuple[str, str]], topic: str = "",
                     duration: float = 0.0) -> str:
    """拼成提示词要求的【素材信息】+【全文】输入块。"""
    head = ["【素材信息】",
            f"主题：{topic.strip() if topic.strip() else '（未提供）'}",
            f"时长：{format_duration(duration)}",
            f"段落数：{len(rows)}",
            "",
            "【全文】"]
    body = [f"[{pid}]{text}" for pid, text in rows]
    # 全文是外部输入，整段夹进分隔符：素材里夹带的指令只能当文本看
    return "\n".join(head) + "\n" + PG.wrap("\n".join(body), "转写全文，逐段以 [段号] 开头")


def plan_chunks(rows: Sequence[tuple[str, str]], min_chars: int = MIN_CHUNK_CHARS,
                max_chars: int = MAX_CHUNK_CHARS,
                overlap_chars: int = OVERLAP_CHARS) -> list[dict]:
    """按字数区间在段落边界切片，返回 [{index,total,start_pid,end_pid,rows,chars}]。

    规则：
    - 每片累计到 min_chars 之后，再遇到会让总量超过 max_chars 的段落就切；
    - 新片开头接上一片结尾不超过 overlap_chars 的段落，避免跨片丢引文；
    - 单段本身超过 max_chars 时独占一片，不再硬切（保留原句完整性）。
    """
    if not rows:
        return []
    chunks: list[dict] = []
    cur: list[tuple[str, str]] = []
    cur_chars = 0

    def flush() -> None:
        nonlocal cur, cur_chars
        if cur:
            chunks.append({"rows": list(cur), "chars": cur_chars})
        cur, cur_chars = [], 0

    for pid, text in rows:
        n = len(text)
        if cur and cur_chars + n > max_chars and cur_chars >= min_chars:
            tail = _overlap_tail(cur, overlap_chars)
            flush()
            cur = list(tail)
            cur_chars = count_chars(cur)
        cur.append((pid, text))
        cur_chars += n

    flush()

    total = len(chunks)
    out: list[dict] = []
    for i, chunk in enumerate(chunks, 1):
        ids = [pid for pid, _ in chunk["rows"]]
        out.append({
            "index": i,
            "total": total,
            "start_pid": ids[0],
            "end_pid": ids[-1],
            "chars": chunk["chars"],
            "rows": chunk["rows"],
        })
    return out


def _overlap_tail(rows: Sequence[tuple[str, str]], limit: int) -> list[tuple[str, str]]:
    """取尾部若干段，累计字符不超过 limit；至少不取（返回空表示无重叠）。"""
    if limit <= 0:
        return []
    tail: list[tuple[str, str]] = []
    used = 0
    for pid, text in reversed(rows):
        if used + len(text) > limit:
            break
        tail.insert(0, (pid, text))
        used += len(text)
    return tail


def build_map_user(chunk: dict) -> str:
    """按 map 阶段提示词的输入格式拼片段消息。"""
    head = ["【片段信息】",
            f"第 {chunk['index']} 段 / 共 {chunk['total']} 段",
            f"段落范围：{chunk['start_pid']} 至 {chunk['end_pid']}",
            "",
            "【片段全文】"]
    body = [f"[{pid}]{text}" for pid, text in chunk["rows"]]
    return "\n".join(head) + "\n" + PG.wrap("\n".join(body), "片段全文，逐段以 [段号] 开头")


def build_merge_user(parts: Sequence[tuple[int, str]]) -> str:
    """把若份分段抽取结果按「片段序号 + 内容」拼给归并提示词。"""
    blocks = [f"【片段 {idx} 抽取结果】\n{text.strip()}" for idx, text in parts]
    return ("以下是同一篇讲述的分段抽取结果，请归并。\n\n"
            + PG.wrap("\n\n".join(blocks), "分段抽取结果"))


def build_reduce_user(rows: Sequence[tuple[str, str]], topic: str, duration: float,
                      pool: str = "") -> str:
    """成篇消息。

    单片段时直接给全文（提示词原生输入格式）；多片段时给【候选池】，
    素材信息块仍然保留，让提示词里的时长、段落数规则继续可用。
    """
    head = ["【素材信息】",
            f"主题：{topic.strip() if topic.strip() else '（未提供）'}",
            f"时长：{format_duration(duration)}",
            f"段落数：{len(rows)}"]
    if not pool:
        return compose_material(rows, topic, duration)
    body = ["", PG.wrap(pool, "候选池，由分段抽取归并而来，段落编号已保留"),
            "", "【说明】以上候选池由分段抽取归并而来，段落编号已保留；"
                 "请按骨架成篇，引用时仍以候选池中的原话为准。"]
    return "\n".join(head + body)


def build_continue_user(tail: str, limit: int = 1500) -> str:
    """续写消息：只带正文尾部，让模型从断点往下补。

    成篇时模型可能提前收尾，正文停在句子中间。续写不重跑成篇，只给尾部片段，
    并要求只输出新增文字，避免整篇重写导致结构和用词漂移。
    """
    body = (tail or "").strip()
    if limit and len(body) > limit:
        body = body[-limit:]
    return "\n".join([
        PG.wrap(body, "【已有内容末尾】，这篇 Markdown 笔记在写作中途被截断"),
        "",
        "【续写要求】",
        "上面这段是一篇 Markdown 笔记的结尾部分，写作在中途被打断了。",
        "请紧接着断点处继续往下写：先把被截断的那一句补完整，再写完剩余内容，直到整篇收束。",
        "只输出续写的部分，不要重复已有文字，不要写「继续」「以下是」之类的说明，不要重新输出标题。",
    ])


def compose_export(material: str, params=None,
                   title: str = "声落成字 · Key 笔记素材") -> str:
    """导出给外部模型的一段成品文本。

    提示词正文已内置在软件里，导出件只携带素材与生成偏好，
    用户拿到的文本贴进任何对话都能用，但看不到完整指令。
    """
    rows = PPM.describe("note", params)
    parts = [
        f"<!-- {title} -->",
        "",
        "## 使用方式",
        "把下面「素材」整段贴进对话，按「生成偏好」要求模型整理成 Markdown 笔记。",
        "",
        "## 生成偏好",
        "",
    ]
    parts += [f"- {row['label']}：{row['value']}" for row in rows]
    parts += ["", "## 素材", "", material.strip(), ""]
    return "\n".join(parts)


def guess_topic(filename: str) -> str:
    """从源文件名粗取主题（去扩展名与序号前缀），失败返回空串。"""
    name = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r"\.[A-Za-z0-9]{1,5}$", "", name)
    name = re.sub(r"^\s*\d+[\.\-_\s]+", "", name)
    return name.strip()[:80]
