"""英文原形校准（纯函数，不发请求、不落盘）。

合并方案 A：识别清单不另起一遍全文扫描，而是让精校的同一次调用顺手把
「被写坏的中文音译英文术语」列在正文之后，用固定标记隔开。本模块只负责
两件纯计算的事：

1. 切分：把模型输出按 `<<<TERMS` / `>>>` 拆成「正文 + 清单行」。
   标记缺失或格式不对时整段当正文、清单置空，最坏情况等于只跑精校。
2. 过滤：清单要过四道闸才进候选表，宁可少改也不误改人名地名口语词。

边界：只改中文语境里夹带的英文专名与技术词；已是英文原形、缩写型号、
纯中文口语一律不动。大小写归一归 termfix 的 case 类，不在这里做。
"""
from __future__ import annotations

import re
from typing import Iterable, Sequence

__all__ = [
    "MARK_OPEN", "MARK_CLOSE", "KINDS", "extract_marked", "parse_term_lines",
    "build_candidates", "apply_picks", "cn_ratio", "count_of", "context_ok",
]

# 固定标记：写在正文 JSON 之后另起一段。选尖括号加全大写词，正文里几乎不会自然出现。
MARK_OPEN = "<<<TERMS"
MARK_CLOSE = ">>>"

# 模型只能报这五类，其余一律不收
KINDS: tuple[str, ...] = ("tech", "product", "framework", "tool", "concept")

_OPEN_RE = re.compile(r"<<<\s*TERMS\s*", re.IGNORECASE)
_SEP_RE = re.compile(r"\s*[|｜]\s*")
_EN_ONLY = re.compile(r"^[A-Za-z][A-Za-z0-9 .+#/_-]*$")
_ASCII_LETTER = re.compile(r"[A-Za-z]")

# 名单/型号/口语的黑白名单。这里只放「明显不该动」的，
# 判断的主力仍是第四道闸的中文语境占比。
STOP_WORDS: frozenset[str] = frozenset({
    "啊", "嗯", "呃", "哦", "唉", "诶", "欸", "哎", "喂", "诶呦",
    "这个", "那个", "就是", "然后", "所以", "其实", "基本", "上",
    "一个", "一下", "一点", "一些", "什么", "怎么", "我们", "你们",
    "他们", "自己", "今天", "明天", "昨天", "现在", "时候", "地方",
})

# 公司名/产品中文名/常见人名用字：命中即整条丢弃，不做任何尝试
STOP_NAMES: frozenset[str] = frozenset({
    "华为", "腾讯", "阿里", "阿里巴巴", "字节", "字节跳动", "百度", "小米",
    "京东", "美团", "拼多多", "网易", "新浪", "搜狐", "滴滴", "快手", "抖音",
    "微信", "支付宝", "淘宝", "天猫", "飞书", "钉钉", "语雀", "知乎", "微博",
    "苹果", "微软", "谷歌", "英伟达", "英特尔", "高通", "三星", "索尼", "联想",
    "北京", "上海", "广州", "深圳", "杭州", "成都", "武汉", "西安", "南京",
    "中国", "美国", "日本", "韩国", "德国", "英国", "法国", "印度", "新加坡",
    "张", "王", "李", "赵", "刘", "陈", "杨", "黄", "周", "吴", "徐", "孙",
})

# 数字/型号形态：GPT-4、RTX 4090、v3.6.1 这类不进校准
_MODEL_LIKE = re.compile(r"\d")

WINDOW = 12          # 上下文窗口：find 前后各 12 字
CN_MIN_RATIO = 0.30  # 窗口里中文字符占比下限
MAX_CANDIDATES = 120


def cn_ratio(text: str) -> float:
    """窗口内中文字符占非空白字符的比例。"""
    body = [c for c in (text or "") if not c.isspace()]
    if not body:
        return 0.0
    cn = sum(1 for c in body if "\u4e00" <= c <= "\u9fff")
    return cn / len(body)


_ALNUM = "0-9A-Za-z"

def _boundary_re(find: str) -> re.Pattern:
    """按词边界构造 find 的匹配式。

    纯英文/数字开头或结尾的 find 要求外侧不再紧邻字母数字，否则短词会吞进长词内部：
    `nAI` 会匹配到 `OpenAI` 的尾巴、`AI` 会匹配到 `OpenAI`，替换后把 OpenAI 拆成 OpeAI。
    中文开头结尾不设边界，中文之间没有词分隔。
    """
    pat = re.escape(find)
    if find and find[0].isascii() and find[0].isalnum():
        pat = "(?<![%s])" % _ALNUM + pat
    if find and find[-1].isascii() and find[-1].isalnum():
        pat = pat + "(?![%s])" % _ALNUM
    return re.compile(pat)


def _positions(text: str, find: str) -> list[int]:
    """find 在 text 里的有效起始位置，全部满足词边界。"""
    if not find:
        return []
    return [m.start() for m in _boundary_re(find).finditer(text or "")]


def count_of(text: str, find: str) -> int:
    """本地统计出现次数。不采信模型自报的次数，重试与串段都可能让它不准。

    带词边界，与 `apply_picks` 的替换口径一致，避免计数比实际替换多。
    """
    return len(_positions(text, find))


# ── 切分 ────────────────────────────────────────────────
def extract_marked(raw: str) -> tuple[str, list[str]]:
    """把模型输出拆成 (正文, 清单原始行)。

    标记缺失、只有开头没有结尾、或清单段为空时，整段按正文返回、清单为空。
    正文部分原样保留，不做 strip，交给上游的 JSON 解析去容错。
    """
    s = raw or ""
    m = _OPEN_RE.search(s)
    if not m:
        return s, []
    body = s[:m.start()]
    rest = s[m.end():]
    end = rest.find(MARK_CLOSE)
    block = rest if end < 0 else rest[:end]
    if end < 0:
        # 没有结尾标记：只认最后一段不含 JSON 花括号的内容，避免把正文吞进清单
        if "{" in block:
            return s, []
    lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
    return body, lines


def parse_term_lines(lines: Iterable[str]) -> list[dict]:
    """解析清单行。每行 `原词|建议原形|类型`，类型缺省时按 tech 处理。

    第三列兼容旧的三列格式（写成次数），次数只作参考，最终由本地 `text.count` 重算。
    """
    out: list[dict] = []
    for line in lines or []:
        row = (line or "").strip().strip(",`")
        if not row or row.startswith("#"):
            continue
        parts = _SEP_RE.split(row)
        if len(parts) < 2:
            continue
        find = parts[0].strip().strip('"\'` ')
        repl = parts[1].strip().strip('"\'` ')
        kind = "tech"
        if len(parts) > 2:
            tail = parts[2].strip().strip('"\'` ').lower()
            if tail in KINDS:
                kind = tail
        if not find or not repl:
            continue
        out.append({"find": find, "replace": repl, "kind": kind})
    return out


# ── 过滤 ────────────────────────────────────────────────
def _reject(find: str, repl: str) -> bool:
    """第四道闸之前的形态判据：明显不该动的直接拒。"""
    if not find or not repl:
        return True
    if find == repl:
        return True
    if find in STOP_WORDS or find in STOP_NAMES:
        return True
    if len(find) < 2:
        return True
    # 仅大小写差异（costar → Costar）交给 termfix 的 case 类；拼写走音（lider → Leader）仍归校准。
    # 这里不能一刀切拒绝纯英文 find：转写走音的正是纯英文词（costar / lider / Obscore / prompter），
    # 一刀切会让校准只剩中文音译一类，实测 5 万字稿里这类词一个都进不来。
    if (not re.search(r"[\u4e00-\u9fff]", find) and _ASCII_LETTER.search(find)
            and find.lower() == repl.lower()):
        return True
    # 建议原形必须是英文写法
    if not _EN_ONLY.match(repl):
        return True
    # 型号/版本号：任一侧带数字都不碰
    if _MODEL_LIKE.search(find) or _MODEL_LIKE.search(repl):
        return True
    return False


def context_ok(text: str, find: str) -> tuple[bool, list[str]]:
    """第三道闸：任一出现位置的前后 12 字窗口中文占比达标即通过，返回样例上下文。"""
    contexts: list[str] = []
    ok = False
    for i in _positions(text, find):
        lo = max(0, i - WINDOW)
        hi = min(len(text), i + len(find) + WINDOW)
        ctx = text[lo:hi].replace("\n", " ")
        if cn_ratio(ctx) >= CN_MIN_RATIO:
            ok = True
            if len(contexts) < 3:
                contexts.append(ctx)
    return ok, contexts


def build_candidates(rows: Sequence[dict], text: str,
                     max_items: int = MAX_CANDIDATES) -> list[dict]:
    """清单行 + 精校正文 → 候选表。

    按 find 归一（同一词在多个分片里重复出现时合并），次数由本地 `text.count` 重算，
    上下文取真实位置而不是模型抄回来的那一段。
    """
    merged: dict[str, dict] = {}
    for row in rows or []:
        find = str(row.get("find") or "").strip()
        repl = str(row.get("replace") or "").strip()
        kind = str(row.get("kind") or "tech").strip().lower()
        if kind not in KINDS:
            kind = "tech"      # 第一道闸：kind 不在白名单时归到 tech，不因分类不准丢掉候选
        if _reject(find, repl):
            continue
        if find in merged:
            continue
        merged[find] = {"find": find, "replace": repl, "kind": kind}
    out: list[dict] = []
    for find, base in merged.items():
        n = count_of(text, find)
        if n <= 0:             # 第二道闸：正文里找不到，说明模型报的词并不存在
            continue
        ok, contexts = context_ok(text, find)
        if not ok:             # 第三道闸：不在中文语境里，可能只是人名地名
            continue
        out.append({**base, "count": n, "contexts": contexts})
    out.sort(key=lambda x: (-x["count"], x["find"]))
    return out[:max_items]


# ── 应用 ────────────────────────────────────────────────
def apply_picks(texts: Sequence[str], picks: Sequence[dict]) -> tuple[list[str], int, int]:
    """把 picks 逐条作用到段文本上。返回 (新段文本, 命中总数, 影响段数)。

    picks 只带 find/replace，kind 由上游按 find 回查候选表，这里不做判断。
    """
    pairs = [(str(p.get("find") or ""), str(p.get("replace") or ""))
             for p in picks or []]
    pairs = [(f, r) for f, r in pairs if f and f != r]
    if not pairs:
        return list(texts), 0, 0
    new_texts: list[str] = []
    total = 0
    affected = 0
    for raw in texts:
        cur = raw or ""
        hit = 0
        for find, repl in pairs:
            # 用 repl 时避免反斜杠被当成转义组引用
            cur, n = _boundary_re(find).subn(lambda _m, r=repl: r, cur)
            if n:
                hit += n
        if hit:
            affected += 1
            total += hit
        new_texts.append(cur)
    return new_texts, total, affected