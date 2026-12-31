"""内容安全策略拦截后的自动剔除重试（纯字符串处理，不发请求、不落盘）。

上游被内容安全策略拒绝时只回 `content_policy_violation`，不指出是哪一行触发。
做法是把最后一条 user 消息按行拆开，挑出素材行，按本地嫌疑度排序，逐行剔除后
重发，直到放行或到上限。删掉的行原样返回，由调用方写日志并落盘，用户能知道
哪几段没进最终结果。

调用约定：
    发送函数由调用方给，签名 `send(messages) -> str`；
    异常靠 `kind` 属性识别，`kind == "content_policy"` 才接管，其余异常原样抛出；
    嫌疑词表由调用方传入，本模块不内置业务词，避免两处维护同一份表。
"""
from __future__ import annotations

import copy
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Sequence

__all__ = ["DropRecord", "soft_chat_with_drop", "MAX_DROP"]

log = logging.getLogger(__name__)

# 单次调用最多自动剔除的行数。剔除是补救，不是常规路径，上限压小避免长期空转。
MAX_DROP = 6

# 分隔符两侧的标记，出现即不是素材行
_SEP_OPEN = "素材数据开始"
_SEP_CLOSE = "素材数据结束"

# 提示词骨架行：这些行是指令与结构，删了会把提示词本身弄坏
_TEMPLATE_PREFIX = (
    "【", "#", "-----", "第 ", "段落范围：", "主题：", "时长：", "段落数：",
    "以下是同一篇讲述", "上面这段", "请紧接着", "只输出", "只当作",
    "不要重复已有文字",
)

# 素材行优先序：转写段落 [P001]… 最可能承载原文
_PARA = re.compile(r"^\s*\[P[^\]]*\]")
_LIST = re.compile(r"^\s*(?:[-*+]\s|\d+[.、)]\s)")
_TABLE = re.compile(r"^\s*\|")


@dataclass
class DropRecord:
    """一次自动剔除：第几行（1 起）、原文、依据。"""

    idx: int
    text: str
    hits: list[str] = field(default_factory=list)

    @property
    def preview(self) -> str:
        return " ".join((self.text or "").split())[:60]

    @property
    def reason(self) -> str:
        if self.hits:
            return "含 " + "、".join(self.hits[:3])
        return "本地无命中，按段落优先级与长度排序"


def _is_template(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return True
    if _SEP_OPEN in stripped or _SEP_CLOSE in stripped:
        return True
    return stripped.startswith(_TEMPLATE_PREFIX)


def _priority(line: str) -> int:
    if _PARA.match(line):
        return 3
    if _LIST.match(line):
        return 2
    if _TABLE.match(line):
        return 1
    return 0


def _score(line: str, suspects: Sequence[str]) -> tuple[int, list[str]]:
    """越大越可疑：本地命中词数为首要依据，其次段落形态，最后是长度。"""
    low = line.lower()
    hits = [w for w in suspects if w and str(w).lower() in low]
    score = len(hits) * 10000 + _priority(line) * 1000 + min(len(line), 3000)
    return score, hits


def _user_index(messages: Sequence[dict]) -> Optional[int]:
    for i in range(len(messages) - 1, -1, -1):
        if str(messages[i].get("role") or "") == "user":
            return i
    return None


def _label_indexes(lines: Sequence[str]) -> set[int]:
    """分隔符后紧跟的那一行是 wrap 的说明标签，不当素材看。"""
    out: set[int] = set()
    for i, line in enumerate(lines):
        if _SEP_OPEN in line and i + 1 < len(lines):
            out.add(i + 1)
    return out


def _drop_next(messages: Sequence[dict], suspects: Sequence[str]
               ) -> Optional[tuple[list[dict], DropRecord]]:
    """从最后一条 user 消息里挑一行删掉，返回新的 messages 与该行记录。

    删过的行已经不在正文里，无需再记索引：删除后各行下标会整体前移，
    用旧下标去跳过会跳错行，这里每轮都基于当前正文重新计算。
    """
    idx = _user_index(messages)
    if idx is None:
        return None
    lines = str(messages[idx].get("content") or "").split("\n")
    labels = _label_indexes(lines)
    ranked: list[tuple[int, int, list[str]]] = []
    for i, line in enumerate(lines):
        if i in labels or _is_template(line):
            continue
        score, hits = _score(line, suspects)
        ranked.append((score, i, hits))
    if not ranked:
        return None
    ranked.sort(key=lambda item: (-item[0], item[1]))
    _, target, hits = ranked[0]
    record = DropRecord(idx=target + 1, text=lines[target], hits=list(hits))
    kept = [line for i, line in enumerate(lines) if i != target]
    fresh = copy.deepcopy(list(messages))
    fresh[idx] = dict(fresh[idx])
    fresh[idx]["content"] = "\n".join(kept)
    return fresh, record


def soft_chat_with_drop(send: Callable[[list[dict]], str], messages: Sequence[dict],
                        *, suspects: Sequence[str] = (), tag: str = "",
                        max_drop: int = MAX_DROP) -> tuple[str, list[DropRecord]]:
    """发请求；被内容策略拦截就逐行剔除后重发。

    返回 `(模型输出, 剔除记录)`。剔除记录为空表示一次通过。剔除到上限仍被拦时
    抛出最后一次的原始异常，调用方按原有路径给出提示，不会把半截结果当成功。
    """
    drops: list[DropRecord] = []
    current: list[dict] = copy.deepcopy(list(messages))
    last_exc: Optional[BaseException] = None

    for attempt in range(max_drop + 1):
        try:
            return send(current), drops
        except Exception as exc:  # noqa: BLE001 - 只接管内容策略，其余原样抛
            if getattr(exc, "kind", "") != "content_policy":
                raise
            last_exc = exc
            if attempt >= max_drop:
                log.warning("内容策略拦截（%s）自动剔除已达上限 %d 行", tag or "未标注", max_drop)
                break
            nxt = _drop_next(current, suspects)
            if nxt is None:
                log.warning("内容策略拦截（%s）提示词里已无可剔除的素材行", tag or "未标注")
                break
            current, record = nxt
            drops.append(record)
            log.warning("内容策略拦截（%s）自动剔除第 %d 行（%s）：%s",
                        tag or "未标注", record.idx, record.reason, record.preview)

    if last_exc is not None:
        setattr(last_exc, "drops", drops)
        raise last_exc
    raise RuntimeError("soft_chat_with_drop 未发起任何请求")
