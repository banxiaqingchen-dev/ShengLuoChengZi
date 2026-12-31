"""文本精校的纯逻辑（core 层，无 IO、无 gradio、可离线测试）。

★ 灾难性回溯防御（关键）：用户提供的正则会写出灾难性回溯模式（如 (a+)+$），
   Python 的 re 在 C 层执行时**无法被线程打断**——ThreadPoolExecutor 的超时对它无效，
   会一直卡到匹配结束（实测 (a+)+ 对 30 字符耗时 >70s）。

   正确做法：正则替换放到**独立子进程**里跑，超时直接 proc.kill() 硬杀，绝不卡死
   主线程/UI。普通（非正则）模式是字面量替换，不可能回溯，仍走进程内快速路径。
   （另加编译期危险模式初筛作为双保险，但子进程硬超时才是兜底。）

★ 数据源唯一性：替换只作用于 Segment.text（由它派生全部五种格式），改一次即全格式同步。
"""

from __future__ import annotations

import multiprocessing as mp
import re
from dataclasses import dataclass

from app.core.models import Segment
from app.core.replace_types import ReplacePreview, ReplaceRule

# 单条规则匹配超时（秒）：超过即判定为异常并跳过（记入 invalid_rules）
RE_TIMEOUT = 2.0

_MODE_MAP = {
    "普通": (False, False, False),   # regex, whole_word, case_sensitive
    "正则": (True, False, False),
    "全词": (False, True, False),
    "大小写": (False, False, True),
}

# 危险模式初筛：捕获「括号内含量词、括号外再跟量词」这类经典灾难性回溯结构
_DANGER = re.compile(r"\([^)]*?[*+?]\s*\)\s*[*+?{]")


@dataclass
class _Row:
    start: float
    end: float
    text: str
    speaker: object
    confidence: object


def _flags(case_sensitive: bool) -> int:
    return 0 if case_sensitive else re.IGNORECASE


def compile_pattern(rule: ReplaceRule):
    """把规则编译成正则对象；非法正则抛 re.error。"""
    regex, whole_word, case = _MODE_MAP.get(rule.mode, (False, False, False))
    if regex:
        return re.compile(rule.find, flags=_flags(case))
    esc = re.escape(rule.find)
    if whole_word:
        esc = r"\b" + esc + r"\b"
    return re.compile(esc, flags=_flags(case))


# ── 正则子进程 worker（可被硬杀，绝不卡主线程）─────────────
def _regex_worker(q, texts, pat_str, flags, repl):
    import re
    try:
        p = re.compile(pat_str, flags)
        out, total = [], 0

        class _Cnt:
            def __init__(self):
                self.n = 0

            def __call__(self, _m):
                self.n += 1
                return repl  # 始终字面量替换，避免反向引用被误解释

        for t in texts:
            c = _Cnt()
            out.append(p.sub(c, t))
            total += c.n
        q.put((out, total, None))
    except Exception as e:  # noqa: BLE001
        q.put((None, 0, repr(e)))


def _safe_regex_sub(texts, pattern, flags, repl, timeout) -> tuple[list, int]:
    """在子进程里跑正则替换，超时硬杀。返回 (新文本列表, 总替换次数)。"""
    q: "mp.Queue" = mp.Queue()
    proc = mp.Process(target=_regex_worker, args=(q, texts, pattern, flags, repl))
    proc.start()
    proc.join(timeout)
    if proc.is_alive():
        proc.kill()
        proc.join()
        raise TimeoutError(f"正则匹配超时(>{timeout}s)")
    try:
        out, total, err = q.get_nowait()
    except Exception:  # noqa: BLE001
        out, total, err = None, 0, "无结果"
    if err:
        raise RuntimeError(err)
    return out, total


# ── 「替换一个」：只替换世界中第一处命中的子进程 worker ──────
def _first_match_worker(q, texts, pat_str, flags):
    import re
    try:
        p = re.compile(pat_str, flags)
        for i, t in enumerate(texts):
            m = p.search(t)
            if m:
                q.put((i, m.start(), m.end()))
                return
        q.put((None, None, None))
    except Exception as e:  # noqa: BLE001
        q.put(("ERR", repr(e)))


def _safe_first_match(texts, pattern, flags, timeout) -> tuple:
    """子进程里找第一处命中。返回 (段下标, start, end)，无命中 (None,None,None)。"""
    q: "mp.Queue" = mp.Queue()
    proc = mp.Process(target=_first_match_worker, args=(q, texts, pattern, flags))
    proc.start()
    proc.join(timeout)
    if proc.is_alive():
        proc.kill()
        proc.join()
        raise TimeoutError(f"正则匹配超时(>{timeout}s)")
    try:
        res = q.get_nowait()
    except Exception:  # noqa: BLE001
        return None, None, None
    if isinstance(res, tuple) and len(res) == 2 and res[0] == "ERR":
        raise RuntimeError(res[1])
    return res


def _window(before: str, after: str, width: int = 15) -> str:
    """取首个差异点附近的上下文窗口，用于预览展示。"""
    n = min(len(before), len(after))
    diff = 0
    while diff < n and before[diff] == after[diff]:
        diff += 1
    start = max(0, diff - width)
    end = min(len(before), diff + width)
    return before[start:end]


def apply_rules_to_segments(segments: list, rules: list[ReplaceRule]):
    """把规则集应用到全部段落，返回 (新段落列表, ReplacePreview)。

    新段落仅 text 被替换，start/end 等时间轴保持不变。非法正则/超时规则记入
    preview.invalid_rules，不影响其它规则执行。
    """
    preview = ReplacePreview()
    # 工作行：start, end, text, speaker, confidence（可变文本）
    rows = [_Row(s.start, s.end, s.text, s.speaker, s.confidence) for s in segments]

    for r in rules:
        if not r.enabled or not r.find:
            continue
        regex, _ww, case = _MODE_MAP.get(r.mode, (False, False, False))
        flags = _flags(case)
        try:
            compile_pattern(r)  # 语法预检，提前捕获非法正则
        except re.error as e:  # noqa: BLE001
            preview.invalid_rules.append(f"{r.find!r}: 正则语法错误 {e}")
            continue

        # 危险模式初筛（双保险，非必须但快）
        if regex and _DANGER.search(r.find):
            preview.invalid_rules.append(f"{r.find!r}: 可能存在灾难性回溯，已跳过")
            continue

        if regex:
            try:
                new_texts, cnt = _safe_regex_sub(
                    [row.text for row in rows], r.find, flags, r.replace, RE_TIMEOUT)
            except TimeoutError as e:
                preview.invalid_rules.append(f"{r.find!r}: {e}，已跳过")
                continue
            except Exception as e:  # noqa: BLE001
                preview.invalid_rules.append(f"{r.find!r}: {e}")
                continue
            for i, nt in enumerate(new_texts):
                rows[i].text = nt
            preview.total_matches += cnt
        else:
            # 普通/全词/大小写：字面量替换，进程内快速路径（不会回溯）
            pat = compile_pattern(r)

            class _Cnt:
                def __init__(self):
                    self.n = 0

                def __call__(self, _m):
                    self.n += 1
                    return r.replace

            for row in rows:
                c = _Cnt()
                row.text = pat.sub(c, row.text)
                preview.total_matches += c.n

    new_segs: list[Segment] = []
    for i, row in enumerate(rows):
        orig = segments[i].text
        if row.text != orig:
            preview.affected_segments += 1
            if len(preview.samples) < 20:
                preview.samples.append({
                    "seg": i, "before": orig, "after": row.text,
                    "context": _window(orig, row.text),
                })
        new_segs.append(Segment(
            start=row.start, end=row.end, text=row.text,
            speaker=row.speaker, confidence=row.confidence,
        ))
    return new_segs, preview


def apply_first_match(segments: list, rules: list[ReplaceRule]):
    """只替换【第一处命中】：多条规则时按顺序取第一条有命中的规则，只替换它
    在全文（按段落顺序）中出现的第一个位置，其余一律不动。

    返回 (新段落列表, ReplacePreview)。total_matches ∈ {0, 1}。
    用于「替换一个」按钮：不管查找到多少个，只替换第一个。
    """
    preview = ReplacePreview()
    rows = [_Row(s.start, s.end, s.text, s.speaker, s.confidence) for s in segments]

    for r in rules:
        if not r.enabled or not r.find:
            continue
        regex, _ww, case = _MODE_MAP.get(r.mode, (False, False, False))
        flags = _flags(case)
        try:
            compile_pattern(r)  # 语法预检
        except re.error as e:  # noqa: BLE001
            preview.invalid_rules.append(f"{r.find!r}: 正则语法错误 {e}")
            continue
        if regex and _DANGER.search(r.find):
            preview.invalid_rules.append(f"{r.find!r}: 可能存在灾难性回溯，已跳过")
            continue

        # 找第一条规则的首个命中（跨段落，取最早出现的段）
        found: tuple = (None, None, None, None)  # (seg_idx, start, end, repl)
        if regex:
            try:
                texts = [row.text for row in rows]
                seg_i, s, e = _safe_first_match(texts, r.find, flags, RE_TIMEOUT)
                if seg_i is not None:
                    found = (seg_i, s, e, r.replace)
            except TimeoutError as e:
                preview.invalid_rules.append(f"{r.find!r}: {e}，已跳过")
                continue
            except Exception as e:  # noqa: BLE001
                preview.invalid_rules.append(f"{r.find!r}: {e}")
                continue
        else:
            pat = compile_pattern(r)
            for i, row in enumerate(rows):
                m = pat.search(row.text)
                if m:
                    found = (i, m.start(), m.end(), r.replace)
                    break

        if found[0] is None:
            continue  # 该规则无命中，尝试下一条

        seg_i, s, e, repl = found
        orig = rows[seg_i].text
        rows[seg_i].text = orig[:s] + repl + orig[e:]
        preview.total_matches = 1
        new_segs = []
        for i, row in enumerate(rows):
            if i == seg_i:
                preview.affected_segments = 1
                if len(preview.samples) < 20:
                    preview.samples.append({
                        "seg": i, "before": orig, "after": row.text,
                        "context": _window(orig, row.text),
                    })
            new_segs.append(Segment(
                start=row.start, end=row.end, text=row.text,
                speaker=row.speaker, confidence=row.confidence,
            ))
        return new_segs, preview

    # 没有任何规则命中：原样返回
    new_segs = [Segment(
        start=s.start, end=s.end, text=s.text,
        speaker=s.speaker, confidence=s.confidence,
    ) for s in segments]
    return new_segs, preview


# ── 命中高亮（供 UI 预览，让用户直接看到将被替换的词）────────
_CSS = """
.rp-hl{max-height:520px;overflow:auto;padding:12px 14px;
  font:14px/1.9 -apple-system,'Segoe UI','Microsoft YaHei',sans-serif;
  white-space:pre-wrap;word-break:break-word;background:#fff;border:1px solid #e3e3e3;
  border-radius:8px;color:#222}
.rp-hl mark.rp-hit{background:#ffe08a;color:#1a1a1a;border-radius:3px;
  padding:0 2px;box-shadow:0 0 0 1px #f0c040 inset}
.rp-hl mark.rp-del{background:#ffd0d0;color:#7a1a1a}
.rp-hl .rp-note{color:#b8860b;margin-left:4px;font-size:12px}
/* 「替换后效果」预览：原词删除线红底，新词绿底 */
.rp-hl del.rp-old{background:#fee2e2;color:#b91c1c;text-decoration:line-through;
  border-radius:3px;padding:0 2px}
.rp-hl ins.rp-new{background:#dcfce7;color:#15803d;text-decoration:none;
  border-radius:3px;padding:0 2px;font-weight:600}
.rp-hl .rp-arrow{color:#94a3b8;margin:0 4px}
"""

_MAX_HL = 500_000  # 超长文本保护，超出只高亮前文


def _collect_hits(text: str, rules: list[ReplaceRule]) -> list:
    """收集所有命中区间 (start, end, rule_idx)，重叠处左优先。"""
    hits: list = []
    for ri, r in enumerate(rules):
        if not r.enabled or not r.find:
            continue
        try:
            pat = compile_pattern(r)
        except re.error:  # noqa: BLE001
            continue
        for m in pat.finditer(text):
            hits.append((m.start(), m.end(), ri))
    hits.sort(key=lambda h: (h[0], h[1]))
    chosen: list = []
    last_end = -1
    for s, e, ri in hits:
        if s < last_end:  # 重叠，左优先跳过
            continue
        chosen.append((s, e, ri))
        last_end = e
    return chosen


def highlight_html(text: str, rules: list[ReplaceRule]) -> str:
    """把命中规则词在全文里用 <mark> 高亮，返回 HTML 片段（已转义）。

    供文本精校页「预览」使用：用户填规则后点预览，能看到全文里哪些词会被改，
    确认无误再「应用替换」。多规则命中的重叠处左优先（跳过被覆盖的区间）。
    """
    from html import escape

    if not text:
        return "<p style='color:#999'>（该任务没有可显示文本）</p>"
    if len(text) > _MAX_HL:
        text = text[:_MAX_HL] + "\n…（文本过长，仅高亮前段）"

    chosen = _collect_hits(text, rules)
    out = []
    prev = 0
    for s, e, ri in chosen:
        out.append(escape(text[prev:s]))
        out.append(f'<mark class="rp-hit" title="规则{rules[ri].find!r}">{escape(text[s:e])}</mark>')
        prev = e
    out.append(escape(text[prev:]))
    return f"<style>{_CSS}</style><div class='rp-hl'>{''.join(out)}</div>"


def replaced_html(text: str, rules: list[ReplaceRule]) -> str:
    """生成「替换后效果」HTML：原词删除线 + 新词绿色，一眼看到结果。

    与 highlight_html 同源（同一命中区间），但高亮内容换成替换结果，
    让用户在看预览时直接看到 OK → 好 的变化，而非仅标黄原文。
    """
    from html import escape

    if not text:
        return "<p style='color:#999'>（该任务没有可显示文本）</p>"
    if len(text) > _MAX_HL:
        text = text[:_MAX_HL] + "\n…（文本过长，仅预览前段）"

    chosen = _collect_hits(text, rules)
    out = []
    prev = 0
    for s, e, ri in chosen:
        out.append(escape(text[prev:s]))
        old = escape(text[s:e])
        new = escape(rules[ri].replace or "")
        if new:
            out.append(f'<del class="rp-old">{old}</del>'
                       f'<span class="rp-arrow">→</span>'
                       f'<ins class="rp-new">{new}</ins>')
        else:
            out.append(f'<del class="rp-old">{old}</del>')
        prev = e
    out.append(escape(text[prev:]))
    return f"<style>{_CSS}</style><div class='rp-hl'>{''.join(out)}</div>"

