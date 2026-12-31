"""内容安全策略拦截后的自动剔除重试（纯字符串处理，不发请求、不落盘）。

上游被内容安全策略拒绝时只回 `content_policy_violation`，不指出是哪一行触发。
发给模型的一整片素材里可能有几十行，逐行剔除要来回请求几十次，实际不可用。
这里按「批」处理：每次被拦都一次性把整片里判定为可疑的那一批行全部剔除，再整体
重发；批的取法优先精准（上游点名词、本地嫌疑词全量命中行），无精准依据时按嫌疑度
一次砍掉一大截，几轮内收敛。

剔除是有损降级：删掉的行原样返回，由调用方写日志并落盘，用户能知道哪几段没进
最终结果。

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

__all__ = ["DropRecord", "soft_chat_with_drop", "MAX_ROUNDS"]

log = logging.getLogger(__name__)

# 最多重发几轮。每轮都是「一次删一批」，三批删完累计砍掉约九成素材，
# 再拦说明触发行藏得比这还深，继续删也生成不出有意义的笔记，直接报错交给用户。
MAX_ROUNDS = 3

# 各轮在剩余候选里砍掉的比例。轮 1 无精准依据时只砍 40%，
# 是因为没有依据时宁可少删一点，避免第一刀就把正经素材全砍光。
_ROUND_RATIO = {1: 0.40, 2: 0.50, 3: 0.60}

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

# 上游错误体偶尔会点名具体敏感词，抠得出来就能一刀切准，省掉后面几轮试探。
# 各家字段名不统一，按见过的几种形态兜一下，抠不到就返回空，走嫌疑度排序。
_UPSTREAM_WORD_RES = (
    re.compile(r'"sensitive[_\s]?words?"\s*:\s*"([^"]{1,40})"', re.I),
    re.compile(r'"sensitive[_\s]?words?"\s*:\s*\[([^\]]{1,200})\]', re.I),
    re.compile(r'"keywords?"\s*:\s*"([^"]{1,40})"', re.I),
    re.compile(r'(?:违规词|敏感词|命中词|关键词)[:：]\s*([^\s，。、；"\'\]\}\)]{1,30})'),
)
_QUOTED = re.compile(r'"([^"]{1,40})"')


@dataclass
class DropRecord:
    """一次自动剔除：第几行（1 起）、原文、依据、第几轮、本批批次说明。"""

    idx: int
    text: str
    hits: list[str] = field(default_factory=list)
    round_no: int = 0
    source: str = ""
    batch: int = 0

    @property
    def preview(self) -> str:
        return " ".join((self.text or "").split())[:60]

    @property
    def reason(self) -> str:
        parts: list[str] = []
        if self.hits:
            parts.append("含 " + "、".join(self.hits[:3]))
        if self.source:
            parts.append(self.source)
        if not parts:
            parts.append("本地无命中，按段落优先级与长度排序")
        if self.round_no:
            parts.append(f"第 {self.round_no} 轮")
        if self.batch > 1:
            parts.append(f"本批共 {self.batch} 行")
        return "；".join(parts)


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


def _extract_upstream_words(detail: Any) -> list[str]:
    """从上游错误体里抠点名的敏感词，抠不到给空列表。

    只认带引号或冒号后紧跟的短词，避免把整段英文说明当成词去匹配。
    """
    text = str(detail or "")
    if not text:
        return []
    found: list[str] = []
    for pattern in _UPSTREAM_WORD_RES:
        for m in pattern.finditer(text):
            raw = m.group(1)
            for piece in _QUOTED.findall(raw) or [raw]:
                word = piece.strip().strip('",，。')
                if 1 < len(word) <= 30 and word not in found:
                    found.append(word)
    return found


def _candidates(messages: Sequence[dict], suspects: Sequence[str]
                ) -> tuple[int, list[str], list[tuple[int, int, str, list[str]]]]:
    """列出当前正文里的候选素材行：`(user 下标, 全部行, [(分数, 下标, 原文, 命中词)])`。"""
    idx = _user_index(messages)
    if idx is None:
        return -1, [], []
    lines = str(messages[idx].get("content") or "").split("\n")
    labels = _label_indexes(lines)
    ranked: list[tuple[int, int, str, list[str]]] = []
    for i, line in enumerate(lines):
        if i in labels or _is_template(line):
            continue
        score, hits = _score(line, suspects)
        ranked.append((score, i, line, hits))
    return idx, lines, ranked


def _keep_one(ranked, picked):
    """精准命中也可能覆盖全片，永远给提示词留至少一行素材。

    候选被删光后剩下的只有骨架，模型只会回一句兜底话术，那一次重发等于白花，
    而且兜底话术是 HTTP 200，会被当成成功写进笔记。
    """
    if len(ranked) > 1 and len(picked) >= len(ranked):
        return picked[:len(ranked) - 1]
    return picked


def _pick_batch(ranked: list[tuple[int, int, str, list[str]]], suspects: Sequence[str],
                round_no: int, upstream_words: Sequence[str]
                ) -> tuple[list[tuple[int, int, str, list[str]]], str]:
    """算出这一轮要一次性剔除的整批行，附带批次依据。"""
    if round_no == 1:
        if upstream_words:
            low_words = [w.lower() for w in upstream_words]
            picked = [c for c in ranked
                      if any(w in c[2].lower() for w in low_words)]
            if picked:
                return _keep_one(ranked, picked), "上游点名敏感词"
        hit = [c for c in ranked if c[3]]
        if hit:
            return _keep_one(ranked, hit), "本地嫌疑词全量命中"

    # 没有精准依据时按位置均匀抽样，而不是按长度或分数取前几名：
    # 上游不说是哪一行，长度和段落形态跟触发与否没关系，按它们排序等于每轮都删
    # 同一批长行，真触发行留在后面，几轮都删不中。均匀抽样让每轮删掉的行铺满
    # 整片，命中概率跟删除行数成正比。
    ratio = _ROUND_RATIO.get(round_no, _ROUND_RATIO[3])
    ordered = sorted(ranked, key=lambda item: item[1])
    n = len(ordered)
    take = max(1, int(n * ratio + 0.999))
    take = min(take, max(0, n - 1))
    if take <= 0:
        return [], ""
    step = n / take
    picked: list[tuple[int, int, str, list[str]]] = []
    seen: set[int] = set()
    for i in range(take):
        cand = ordered[min(int(i * step), n - 1)]
        if cand[1] in seen:
            continue
        seen.add(cand[1])
        picked.append(cand)
    return picked, f"无精准依据，按位置均匀剔除 {int(ratio * 100)}%"


def _drop_batch(messages: Sequence[dict], targets: Sequence[tuple[int, int, str, list[str]]],
                *, round_no: int, source: str) -> tuple[list[dict], list[DropRecord]]:
    """一次性删掉整批行，返回新的 messages 与该批记录。"""
    idx = _user_index(messages)
    if idx is None or not targets:
        return list(messages), []
    lines = str(messages[idx].get("content") or "").split("\n")
    doomed = {t[1] for t in targets}
    records = [
        DropRecord(idx=i + 1, text=lines[i], hits=list(hits),
                   round_no=round_no, source=source, batch=len(doomed))
        for score, i, line, hits in targets
        if 0 <= i < len(lines)
    ]
    kept = [line for i, line in enumerate(lines) if i not in doomed]
    fresh = copy.deepcopy(list(messages))
    fresh[idx] = dict(fresh[idx])
    fresh[idx]["content"] = "\n".join(kept)
    return fresh, records


def soft_chat_with_drop(send: Callable[[list[dict]], str], messages: Sequence[dict],
                        *, suspects: Sequence[str] = (), tag: str = "",
                        max_rounds: int = MAX_ROUNDS) -> tuple[str, list[DropRecord]]:
    """发请求；被内容策略拦截就一次性剔除一整批可疑行后重发。

    返回 `(模型输出, 剔除记录)`。剔除记录为空表示一次通过。轮次用完仍被拦时抛出
    最后一次的原始异常，调用方按原有路径给出提示，不会把半截结果当成功。
    """
    drops: list[DropRecord] = []
    current: list[dict] = copy.deepcopy(list(messages))
    last_exc: Optional[BaseException] = None
    label = tag or "未标注"

    for round_no in range(max_rounds + 1):
        try:
            return send(current), drops
        except Exception as exc:  # noqa: BLE001 - 只接管内容策略，其余原样抛
            if getattr(exc, "kind", "") != "content_policy":
                raise
            last_exc = exc
            if round_no >= max_rounds:
                log.warning("内容策略拦截（%s）已剔除 %d 行仍未通过，停在第 %d 轮",
                            label, len(drops), round_no)
                break
            _, _, ranked = _candidates(current, suspects)
            if not ranked:
                log.warning("内容策略拦截（%s）提示词里已无可剔除的素材行", label)
                break
            upstream = _extract_upstream_words(getattr(exc, "detail", ""))
            batch, source = _pick_batch(ranked, suspects, round_no + 1, upstream)
            if not batch:
                log.warning("内容策略拦截（%s）素材行只剩 1 行，再删就无内容可写", label)
                break
            current, records = _drop_batch(current, batch, round_no=round_no + 1,
                                           source=source)
            if not records:
                log.warning("内容策略拦截（%s）本轮无可剔除行", label)
                break
            drops.extend(records)
            log.warning("内容策略拦截（%s）第 %d 轮一次性剔除 %d 行（%s）：%s",
                        label, round_no + 1, len(records), source,
                        " | ".join(r.preview for r in records[:3]))

    if last_exc is not None:
        setattr(last_exc, "drops", drops)
        raise last_exc
    raise RuntimeError("soft_chat_with_drop 未发起任何请求")