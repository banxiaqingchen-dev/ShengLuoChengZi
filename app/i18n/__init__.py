"""后端多语言：把 Accept-Language 折算成语言，再用词条表翻译固定文案。

口径
----
- key 就是简体原文：zh-CN 不需要词条文件，繁体与英文各一份 json 放在
  `app/i18n/locales/` 下，键与前端 `frontend/src/i18n/*.json` 同源同写法。
- 语言存在 contextvar 里，由 `app/api/server.py` 的中间件按请求头设置。
  服务层直接 `from app.i18n import t` 再 `t("...")`，不用逐层传 lang 参数。
- 占位符与前端保持一致，写 `{name}`，调用时用关键字传值：
  `t("可用 {free} GB", free="12.0")`。只替换传进来的键，其余原样保留。
- 自由文本一律不翻：转写正文、笔记、精校结果、用户输入、路径、型号、
  术语表内容都不走这里。`tr()` 只处理固定字段白名单。
- 词条缺失时回退简体原文，绝不抛异常，最坏结果就是这一句没翻。
"""

from __future__ import annotations

import json
import logging
import re
from contextvars import ContextVar, Token
from typing import Any

_log = logging.getLogger(__name__)

# 简体是原文，不作为目标语言；其余两种需要有词条文件
DEFAULT_LANG = "zh-CN"
SUPPORTED_LANGS = ("zh-CN", "zh-TW", "en")

# 出口层可翻译的固定字段。自由文本字段（如 body / text / content）不在其中。
TRANSLATABLE_KEYS = frozenset({
    "label", "title", "note", "summary", "detail", "fix_label",
    "advice", "message", "hint", "item", "minimum", "recommended", "reason",
})

_PLACEHOLDER = re.compile(r"\{(\w+)\}")
_CJK = re.compile(r"[\u4e00-\u9fff]")

_lang: ContextVar[str] = ContextVar("ws_lang", default=DEFAULT_LANG)
_tables: dict[str, dict[str, str]] = {}
_missing: set[str] = set()


def missing() -> set[str]:
    """运行期出现过的缺失词条，自检与联调用。"""
    return _missing


def clear_missing() -> None:
    _missing.clear()


# ── 语言标识 ────────────────────────────────────────────
def normalize_lang(header: str | None) -> str:
    """把 Accept-Language 头折成 zh-CN / zh-TW / en。

    与前端 `detectLang()` 同口径：zh 系按 hant / tw / hk / mo 判繁体，其余英文。
    头为空或不认识时给简体，保持原有行为。
    """
    raw = (header or "").strip().lower()
    if not raw:
        return DEFAULT_LANG
    # 取权重最高的一段（多数客户端已按 q 排序，这里只做防御）
    first = raw.split(",")[0].strip()
    tag = first.split(";")[0].strip()
    if tag.startswith("zh"):
        tail = tag.replace("_", "-")
        if "hant" in tail or any(x in tail for x in ("-tw", "-hk", "-mo")):
            return "zh-TW"
        return "zh-CN"
    if tag.startswith(("en", "ja", "ko", "fr", "de", "es", "ru", "pt", "it")):
        return "en"
    return DEFAULT_LANG


def set_lang(lang: str) -> Token:
    """设置当前请求的语言，返回 token 供 reset_lang 还原。"""
    return _lang.set(lang if lang in SUPPORTED_LANGS else DEFAULT_LANG)


def reset_lang(token: Token) -> None:
    try:
        _lang.reset(token)
    except (ValueError, RuntimeError):  # 跨上下文 reset 时忽略，不值得炸请求
        pass


def get_lang() -> str:
    return _lang.get()


# ── 词条表 ──────────────────────────────────────────────
def _table(lang: str) -> dict[str, str]:
    if lang in _tables:
        return _tables[lang]
    table: dict[str, str] = {}
    if lang != DEFAULT_LANG:
        path = _locale_dir() / f"{lang}.json"
        try:
            with open(path, encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                table = {str(k): str(v) for k, v in raw.items()}
        except FileNotFoundError:
            _log.warning("缺少多语言词条文件：%s（回退简体）", path)
        except Exception:  # noqa: BLE001 词条坏了不该影响接口
            _log.exception("多语言词条读取失败：%s", path)
    _tables[lang] = table
    return table


def _locale_dir():
    from pathlib import Path

    return Path(__file__).resolve().parent / "locales"


def reload_tables() -> None:
    """清空缓存，改完词条不用重启（开发态用）。"""
    _tables.clear()


# ── 翻译 ────────────────────────────────────────────────
def t(key: str, **vars: Any) -> str:
    """翻译一条固定文案。缺失词条时返回原文，占位符按传入值替换。"""
    if not isinstance(key, str) or not key:
        return key
    lang = _lang.get()
    if lang == DEFAULT_LANG:
        text = key
    else:
        hit = _table(lang).get(key)
        if hit is None:
            text = key
            if key not in _missing and _CJK.search(key):
                _missing.add(key)
                _log.warning("多语言词条缺失 %s：%s", lang, key)
        else:
            text = hit
    if vars:
        text = _PLACEHOLDER.sub(
            lambda m: str(vars[m.group(1)]) if m.group(1) in vars else m.group(0),
            text)
    return text


def tr(value: Any, _depth: int = 0) -> Any:
    """按固定字段白名单递归翻译结构化返回值，自由文本原样透传。"""
    if _depth > 8:
        return value
    if isinstance(value, str):
        return t(value)
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if k in TRANSLATABLE_KEYS:
                if isinstance(v, str):
                    out[k] = t(v)
                elif isinstance(v, list):
                    out[k] = [t(x) if isinstance(x, str) else tr(x, _depth + 1)
                              for x in v]
                else:
                    out[k] = tr(v, _depth + 1)
            else:
                out[k] = tr(v, _depth + 1) if isinstance(v, (dict, list)) else v
        return out
    if isinstance(value, (list, tuple)):
        return [tr(v, _depth + 1) for v in value]
    return value


# ── 拼接型错误文案 ──────────────────────────────────────
# 后端把错误按「外层前缀：内层原因」逐层拼成一句话写进 job.json，
# 拼接后的整串不在词条表里，tr() 只能原样透传，英文界面就会漏出简体。
# 这里按模式拆出内层递归重组；参数是模型名或路径的规则不再递归，避免无谓查表。
# 第三项 True 表示该参数本身可能又是一句错误，需要递归。
_ERR_RULES: tuple[tuple[re.Pattern[str], str, bool], ...] = (
    (re.compile(r"^无法连接转写引擎[：:]\s*(.+)$"), "无法连接转写引擎：{p1}", True),
    (re.compile(r"^所选模型不可用[：:]\s*(.+)$"), "所选模型不可用：{p1}", True),
    (re.compile(r"^转写引擎返回错误[：:]\s*(.+)$"), "转写引擎返回错误：{p1}", True),
    (re.compile(r"^找不到模型 (.+?)；只查找：(.+)$"), "找不到模型 {p1}；只查找：{p2}", False),
    (re.compile(r"^找不到模型文件[：:]\s*(.+)$"), "找不到模型文件：{p1}", False),
    (re.compile(r"^音频转换失败[：:]\s*(.+)$"), "音频转换失败：{p1}", False),
    (re.compile(r"^转写失败[：:]\s*(.+)$"), "转写失败：{p1}", False),
    (re.compile(r"^所选模型 (.+?) 启动失败[：:]\s*(.+)$"), "所选模型 {p1} 启动失败：{p2}",
     True),
    (re.compile(
        r"^旧引擎无法结束（端口 (.+?) 仍被占用），已放弃启动新实例；"
        r"已终止引擎进程，未改用它模型。请改选更小的模型后重试$"),
     "旧引擎无法结束（端口 {p1} 仍被占用），已放弃启动新实例；"
     "已终止引擎进程，未改用它模型。请改选更小的模型后重试",
     False),
    (re.compile(r"^批次不存在[：:]\s*(.+)$"), "批次不存在：{p1}", False),
    (re.compile(r"^目录不存在[：:]\s*(.+)$"), "目录不存在：{p1}", False),
    (re.compile(r"^无法读取目录[：:]\s*(.+)$"), "无法读取目录：{p1}", False),
    (re.compile(r"^模型文件不存在[：:]\s*(.+)$"), "模型文件不存在：{p1}", False),
    (re.compile(r"^批次内没有第 (.+?) 项$"), "批次内没有第 {p1} 项", False),
    (re.compile(r"^删除失败[：:]\s*(.+)$"), "删除失败：{p1}", False),
)


def tr_error(text: Any, _depth: int = 0) -> Any:
    """翻译拼接出来的错误文案：拆层 → 递归 → 用当前语言重新拼。

    不是错误链的普通字符串走 t()，等价于 tr() 对单值的处理。
    """
    if not isinstance(text, str) or not text or _depth > 5:
        return text
    for pattern, key, recurse in _ERR_RULES:
        m = pattern.match(text)
        if not m:
            continue
        args: dict[str, Any] = {}
        for i, group in enumerate(m.groups()):
            raw = group.strip()
            args[f"p{i + 1}"] = tr_error(raw, _depth + 1) if recurse else raw
        return t(key, **args)
    return t(text)


def localize_errors(node: Any, _depth: int = 0) -> None:
    """就地翻译结构里的错误链字段（detail / error / message）。

    job.json 与批次 json 存的是拼接后的成品句子，tr() 按整串查表翻不动，
    接口出口统一过一遍 tr_error()，历史记录才能跟着界面语言走。
    """
    if _depth > 6:
        return
    if isinstance(node, dict):
        for key, val in node.items():
            if key in ("detail", "error", "message") and isinstance(val, str) and val:
                node[key] = tr_error(val)
            else:
                localize_errors(val, _depth + 1)
    elif isinstance(node, list):
        for item in node:
            localize_errors(item, _depth + 1)


__all__ = [
    "DEFAULT_LANG", "SUPPORTED_LANGS", "TRANSLATABLE_KEYS",
    "get_lang", "normalize_lang", "reload_tables", "reset_lang", "set_lang",
    "t", "tr", "tr_error", "localize_errors",
]
