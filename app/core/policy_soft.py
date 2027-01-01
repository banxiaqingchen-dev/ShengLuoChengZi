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

__all__ = ["DropRecord", "soft_chat_with_drop", "soft_chat_tolerant",
           "MAX_ROUNDS"]

log = logging.getLogger(__name__)

# 最多重发几轮。每轮都是「一次删一批」，三批删完累计砍掉约九成素材，
# 再拦说明触发行藏得比这还深，继续删也生成不出有意义的笔记，直接报错交给用户。
MAX_ROUNDS = 3

# 各轮在剩余候选里砍掉的比例。轮 1 无精准依据时只砍 40%，
# 是因为没有依据时宁可少删一点，避免第一刀就把正经素材全砍光。
_ROUND_RATIO = {1: 0.40, 2: 0.50, 3: 0.60}

# 二分定位的探测请求上限。探测只留 1 个输出 token，代价是输入，十几轮可以接受；
# 超过上限说明触发行不止一条或组合触发，退回按批剔除。
_LOCATE_MAX_CALLS = 16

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


def _keep_only(messages: Sequence[dict], keep: set[int]) -> list[dict]:
    """只留下 keep 里的素材行，用于探测某个子集是否触发拦截。"""
    idx = _user_index(messages)
    if idx is None:
        return list(messages)
    lines = str(messages[idx].get("content") or "").split("\n")
    kept = [line for i, line in enumerate(lines) if i in keep]
    fresh = copy.deepcopy(list(messages))
    fresh[idx] = dict(fresh[idx])
    fresh[idx]["content"] = "\n".join(kept)
    return fresh


def _probe_blocked(probe: Callable[[list[dict]], str], messages: Sequence[dict],
                   subset: Sequence[tuple[int, int, str, list[str]]]) -> Optional[bool]:
    """只把 subset 里的素材行发一次，判断是否被内容策略拦截。

    返回 True=被拦、False=通过、None=探测本身出错（网络/鉴权等），调用方放弃定位。
    """
    if not subset:
        return None
    msgs = _keep_only(messages, {c[1] for c in subset})
    try:
        probe(msgs)
        return False
    except Exception as exc:  # noqa: BLE001 - 只认内容策略，其余一律放弃定位
        if getattr(exc, "kind", "") == "content_policy":
            return True
        return None


def _locate_blocker(probe: Optional[Callable[[list[dict]], str]], messages: Sequence[dict],
                    ranked: list[tuple[int, int, str, list[str]]], label: str
                    ) -> Optional[list[tuple[int, int, str, list[str]]]]:
    """二分定位触发拦截的那一行素材。

    上游只回 content_policy_violation，不说是哪一行；本地嫌疑词表又只覆盖常见词，
    碰上表外的说法（例如「墙内」这类口语）整片就报错。这里用极短的探测请求
    （输出只留 1 个 token）把候选行对半切开逐层试，几轮到十几轮缩到一行，
    代价是输入 token，不会因为探测本身写出一堆废文本。

    定位不到（两侧单独都不触发、探测出错、候选太少）返回 None，交给按批剔除兜底。
    """
    if not probe:
        return None
    ordered = sorted(ranked, key=lambda item: item[1])
    if len(ordered) < 4:
        return None
    if _probe_blocked(probe, messages, ordered) is not True:
        return None
    calls = 0
    cur = ordered
    while len(cur) > 1:
        if calls >= _LOCATE_MAX_CALLS:
            log.warning("内容策略拦截（%s）二分定位到 %d 行仍不够窄，改用按批剔除",
                        label, len(cur))
            return None
        mid = len(cur) // 2
        left, right = cur[:mid], cur[mid:]
        hit_left = _probe_blocked(probe, messages, left)
        calls += 1
        if hit_left is None:
            return None
        if hit_left:
            cur = left
            continue
        hit_right = _probe_blocked(probe, messages, right)
        calls += 1
        if hit_right is None:
            return None
        if hit_right:
            cur = right
            continue
        # 左右单独都不触发：多行组合触发或探测被截断，再切没意义，交给按批剔除。
        return None
    log.warning("内容策略拦截（%s）二分定位命中第 %d 行，探测 %d 次：%s",
                label, cur[0][1] + 1, calls, cur[0][2][:80])
    return cur


def soft_chat_with_drop(send: Callable[[list[dict]], str], messages: Sequence[dict],
                        *, suspects: Sequence[str] = (), tag: str = "",
                        max_rounds: int = MAX_ROUNDS,
                        probe: Optional[Callable[[list[dict]], str]] = None
                        ) -> tuple[str, list[DropRecord]]:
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
            batch: list[tuple[int, int, str, list[str]]] = []
            source = ""
            # 首轮又没有任何精准依据时，先二分定位到具体某一行，只删那一行。
            # 表外触发词（「墙内」这类）本地嫌疑词表命中不了，靠这一步才不会整片报废。
            # 任意轮都可以二分，前一轮剔完可能露出新的触发行；只在没有上游点名、
            # 本地词表也没命中时才用，避免多花探测请求。
            if (round_no < 2 and not upstream
                    and not any(item[3] for item in ranked)):
                located = _locate_blocker(probe, current, ranked, label)
                if located:
                    batch, source = located, "二分定位命中"
            if not batch:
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

def _trim_halves(ranked: Sequence[tuple], floor: int = 1) -> list[tuple]:
    """按正文位置砍掉后半，至少留 floor 行。

    走到这一步说明按批剔除已经挑不出「更可疑」的行：样本稀、触发词也不在表里。
    此时按位置均匀丢弃，比整单失败划算；保留前半是因为开头的概述段往往承载最多信息。
    """
    n = len(ranked)
    keep = max(floor, n // 2)
    if keep >= n:
        return []
    return list(ranked[keep:])


def soft_chat_tolerant(send: Callable[[list[dict]], str], messages: Sequence[dict],
                       *, suspects: Sequence[str] = (), tag: str = "",
                       max_rounds: int = MAX_ROUNDS,
                       probe: Optional[Callable[[list[dict]], str]] = None,
                       floor: int = 1
                       ) -> tuple[str, list[DropRecord], bool]:
    """尽量把素材剔到能过，剔不动返回 `(空串, 剔除记录, False)`，不抛异常。

    与 soft_chat_with_drop 只差收尾：那边轮次用完就抛，调用方整单失败；这里是
    「能写多少写多少」：轮次用完后继续按位置砍半，砍到 floor 行仍被拦才罢手。
    生成笔记、面试素材这类多片任务用它，单片被拦不该让整篇归零。
    """
    label = tag or "未标注"
    drops: list[DropRecord] = []
    current: list[dict] = copy.deepcopy(list(messages))
    total = max_rounds + 6          # 软轮次上限，防极端素材无限重试

    for round_no in range(total):
        try:
            return send(current), drops, True
        except Exception as exc:  # noqa: BLE001 - 只接管内容策略，其余原样抛
            if getattr(exc, "kind", "") != "content_policy":
                raise
            _, _, ranked = _candidates(current, suspects)
            if len(ranked) <= floor:
                log.warning("内容策略拦截（%s）素材只剩 %d 行，再剔就没内容可写",
                            label, len(ranked))
                break
            upstream = _extract_upstream_words(getattr(exc, "detail", ""))
            batch: list[tuple[int, int, str, list[str]]] = []
            source = ""
            if round_no < 2 and not upstream and not any(item[3] for item in ranked):
                located = _locate_blocker(probe, current, ranked, label)
                if located:
                    batch, source = located, "二分定位命中"
            if not batch:
                batch, source = _pick_batch(ranked, suspects, round_no + 1, upstream)
            if not batch:
                batch, source = _trim_halves(ranked, floor), "位置砍半"
            if not batch:
                log.warning("内容策略拦截（%s）已无可剔除行", label)
                break
            current, records = _drop_batch(current, batch, round_no=round_no + 1,
                                           source=source)
            if not records:
                break
            drops.extend(records)
            log.warning("内容策略拦截（%s）第 %d 轮剔除 %d 行（%s）：%s",
                        label, round_no + 1, len(records), source,
                        " | ".join(r.preview for r in records[:3]))

    log.warning("内容策略拦截（%s）已剔除 %d 行仍无法生成，按跳过处理", label, len(drops))
    return "", drops, False

