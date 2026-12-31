# -*- coding: utf-8 -*-
"""用户词表仓储：文件化 + 分层合并 + 热加载。

目的：要固化一个新词，不必改代码、不必重启程序——
    1) 往 config/glossary/ 丢一个 json（随时新增文件，可无限扩展）；
    2) 或改已有 json 文件；
    3) 或调 POST /api/glossary/entries（自动写入 user.json）；
    4) 或命令行 python tools/glossary_add.py。
下一次转写、或下一次点「重新固化」，就会用上新词表。

分层加载（后者补充前者，同名词条合并变体）：
    app/core/glossary.py 的 DEFAULT_ENTRIES
    → config/glossary/*.json（按文件名排序，user.json 排最后）
    → config.glossary.custom（旧写法，继续兼容）

单个词表文件格式（三种都收）：
    A  {"name": "ai", "default_tier": "auto",
        "entries": [{"canonical": "PaaS", "variants": ["pass", "帕斯"],
                     "tier": "guard", "contexts": ["平台", "层"], "tag": "云"}]}
    B  {"name": "ai", "terms": [同 A 的条目]}
    C  {"PaaS": ["pass", "帕斯"], "Vibe Coding": ["外比扣丁"]}

条目字段：
    canonical  必填，标准写法
    variants   误写 / 别名，可省（省略时用标准写法自身作为匹配源）
    tier       auto | guard；省略取文件 default_tier，再省则 auto
    contexts   guard 级的邻域证据词（命中处前后 8 字内需出现其一）
    tag        分组标签；省略取文件名
    prompt     是否进 ASR 提示词；省略取文件 prompt，再省则 true

变体写法：字面量（自动转义，空格 / 下划线 / 连字符宽松匹配）；
          以 "re:" 开头则原样当正则。

写盘约束：本模块只写 config/glossary/user.json，绝不回写内置词表与 settings。
单文件解析失败只跳过该文件，不影响其它文件与内置词表。
"""

from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path
from typing import Optional

from app.infra import paths

__all__ = [
    "USER_FILE_NAME",
    "glossary_dir",
    "list_sources",
    "load_entries",
    "snapshot",
    "upsert",
    "remove",
    "reload",
]

USER_FILE_NAME = "user.json"
_MAX_FILE_BYTES = 4 * 1024 * 1024
_SPLIT_RE = re.compile(r"[\s_\-]+")
_KEY_STRIP_RE = re.compile(r"[\s_\-]+")
_TIERS = ("auto", "guard")

_LOCK = threading.RLock()
_CACHE: dict = {
    "sig": None,
    "entries": (),
    "sources": [],
    "items": (),
    "builtin": 0,
    "custom_keys": frozenset(),
}


# ── 基础工具 ────────────────────────────────────────────────
def glossary_dir() -> Path:
    """词表目录：config/glossary（不存在时由写入方创建）。"""
    try:
        base = Path(paths.config_dir())
    except Exception:
        base = Path(__file__).resolve().parents[2] / "config"
    return base / "glossary"


def _key(text: str) -> str:
    """归一化键：忽略空格 / 下划线 / 连字符与大小写，用于判定同一条目。"""
    return _KEY_STRIP_RE.sub("", str(text or "")).lower()


def _norm_tier(value, default: str = "auto") -> str:
    text = str(value or "").strip().lower()
    return text if text in _TIERS else default


def _pattern_of(text: str) -> Optional[str]:
    """字面量 → 宽松正则；"re:" 前缀 → 原样正则（编译失败返回 None）。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    if raw[:3].lower() == "re:":
        pat = raw[3:].strip()
        if not pat:
            return None
        try:
            re.compile(pat, re.IGNORECASE)
        except re.error:
            return None
        return pat
    parts = [re.escape(p) for p in _SPLIT_RE.split(raw) if p]
    return r"[\s_\-]*".join(parts) if parts else None


def _as_list(value) -> list:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def _norm_item(item, default_tier: str = "auto", default_tag: str = "custom",
               default_prompt: bool = False, source: str = "") -> Optional[dict]:
    """把一条原始条目规范化为内部结构；无法使用时返回 None。"""
    if isinstance(item, str):
        item = {"canonical": item}
    if not isinstance(item, dict):
        return None
    canonical = str(item.get("canonical") or item.get("name") or item.get("word") or "").strip()
    if not canonical:
        return None
    tier = _norm_tier(item.get("tier"), default_tier)
    tag = str(item.get("tag") or item.get("group") or "").strip() or default_tag or "custom"
    prompt = bool(item.get("prompt", default_prompt))
    contexts = tuple(dict.fromkeys(
        str(c).strip() for c in _as_list(item.get("contexts") if "contexts" in item else item.get("context"))
        if str(c).strip()))
    raw_variants = [canonical]
    for alias in _as_list(item.get("variants") if "variants" in item else item.get("aliases")):
        text = str(alias or "").strip()
        if text and text not in raw_variants:
            raw_variants.append(text)
    patterns: list = []
    for text in raw_variants:
        pat = _pattern_of(text)
        if pat and pat not in patterns:
            patterns.append(pat)
    if not patterns:
        return None
    return {
        "canonical": canonical,
        "variants": tuple(patterns),
        "raw": raw_variants,
        "tier": tier,
        "contexts": contexts,
        "tag": tag,
        "prompt": prompt,
        "source": source,
    }


# ── 文件读取 ────────────────────────────────────────────────
def _iter_files() -> list:
    directory = glossary_dir()
    try:
        if not directory.is_dir():
            return []
        files = [p for p in directory.glob("*.json")
                 if p.is_file() and not p.name.startswith(".")]
    except OSError:
        return []
    return sorted(files, key=lambda p: (0 if p.name.lower() == USER_FILE_NAME else 1,
                                       p.name.lower()))


def _parse_doc(raw, path: Path) -> tuple:
    # 默认不进提示词：提示词窗口只有 224 token，进清单必须是显式声明过的精选词
    default_tier, default_tag, default_prompt = "auto", path.stem, False
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict):
        if "entries" in raw or "terms" in raw:
            default_tier = _norm_tier(raw.get("default_tier") or raw.get("tier"), "auto")
            default_tag = str(raw.get("tag") or raw.get("name") or path.stem).strip() or path.stem
            default_prompt = bool(raw.get("prompt", False))
            items = raw.get("entries") if "entries" in raw else raw.get("terms")
        else:
            items = [{"canonical": k, "variants": v}
                     for k, v in raw.items() if not str(k).startswith("$")]
    else:
        return [], "根节点须为对象或数组"
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list):
        return [], "entries 须为数组"
    rows = []
    for item in items:
        row = _norm_item(item, default_tier, default_tag, default_prompt, path.name)
        if row:
            rows.append(row)
    return rows, ""


def _read_file(path: Path) -> tuple:
    """返回 (条目列表, 错误说明)。"""
    try:
        if path.stat().st_size > _MAX_FILE_BYTES:
            return [], "文件过大，已跳过"
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        return [], "读取失败：%s" % exc.__class__.__name__
    if not text.strip():
        return [], ""
    try:
        raw = json.loads(text)
    except ValueError as exc:
        return [], "JSON 解析失败：%s" % getattr(exc, "msg", "invalid")
    return _parse_doc(raw, path)


def _legacy_custom(cfg) -> list:
    """兼容旧写法 config.glossary.custom: {标准写法: [误写1, 误写2]}。"""
    custom = (cfg or {}).get("custom") or {}
    if not isinstance(custom, dict):
        return []
    rows = []
    for canonical, aliases in custom.items():
        row = _norm_item({"canonical": canonical, "variants": aliases},
                         "auto", "custom", False, "settings.glossary.custom")
        if row:
            rows.append(row)
    return rows


# ── 合并与缓存 ──────────────────────────────────────────────
def _merge(items) -> tuple:
    """内置词表 + 用户词表合并：同名词条合变体、tier 取更宽松、contexts 并集。"""
    from app.core.glossary import DEFAULT_ENTRIES, GlossaryEntry

    merged = list(DEFAULT_ENTRIES)
    index = {_key(e.canonical): i for i, e in enumerate(merged)}
    for item in items:
        key = _key(item["canonical"])
        if key in index:
            cur = merged[index[key]]
            tier = "auto" if "auto" in (cur.tier, item["tier"]) else "guard"
            merged[index[key]] = GlossaryEntry(
                canonical=cur.canonical,
                variants=tuple(dict.fromkeys([*cur.variants, *item["variants"]])),
                tier=tier,
                contexts=tuple(dict.fromkeys([*cur.contexts, *item["contexts"]])),
                tag=cur.tag or item["tag"],
                prompt=bool(cur.prompt or item["prompt"]),
            )
        else:
            merged.append(GlossaryEntry(
                canonical=item["canonical"],
                variants=item["variants"],
                tier=item["tier"],
                contexts=item["contexts"],
                tag=item["tag"],
                prompt=item["prompt"],
            ))
            index[key] = len(merged) - 1
    return tuple(merged)


def _signature(cfg) -> tuple:
    sig = []
    for path in _iter_files():
        try:
            st = path.stat()
            sig.append((path.name, st.st_mtime_ns, st.st_size))
        except OSError:
            sig.append((path.name, 0, 0))
    try:
        custom = json.dumps((cfg or {}).get("custom") or {},
                            sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        custom = repr((cfg or {}).get("custom"))
    return (str(glossary_dir()), tuple(sig), custom)


def load_entries(cfg=None, force: bool = False) -> tuple:
    """返回合并后的词条元组；文件变动（mtime / 大小）即自动重载，无需重启。"""
    sig = _signature(cfg)
    with _LOCK:
        if not force and _CACHE["sig"] == sig:
            return _CACHE["entries"]
        from app.core.glossary import DEFAULT_ENTRIES

        items: list = []
        for path in _iter_files():
            rows, _err = _read_file(path)
            items.extend(rows)
        items.extend(_legacy_custom(cfg))
        entries = _merge(items)
        _CACHE.update({
            "sig": sig,
            "entries": entries,
            "items": tuple(items),
            "builtin": len(DEFAULT_ENTRIES),
            "custom_keys": frozenset(_key(it["canonical"]) for it in items),
        })
        return entries


def reload(cfg=None) -> tuple:
    """强制丢弃缓存重新加载。"""
    return load_entries(cfg, force=True)


def list_sources() -> list:
    """列出当前生效的词表文件（含条数与解析错误）。"""
    out = []
    for path in _iter_files():
        rows, err = _read_file(path)
        try:
            mtime = int(path.stat().st_mtime)
        except OSError:
            mtime = 0
        out.append({
            "file": path.name,
            "path": str(path),
            "count": len(rows),
            "error": err or "",
            "mtime": mtime,
            "writable": path.name.lower() == USER_FILE_NAME,
        })
    return out


def _pretty(pattern: str) -> str:
    """正则片段 → 人类可读的写法（只用于展示，不参与匹配）。"""
    text = str(pattern or "").replace(r"[\s_\-]*", " ").replace(r"[\s_\-]+", " ")
    text = re.sub(r"\\(.)", r"\1", text)
    return text.strip()


def snapshot(cfg=None) -> dict:
    """按术语聚合后的词表（同一术语的内置多条规则合并成一行）。"""
    entries = load_entries(cfg)
    custom_keys = _CACHE.get("custom_keys") or frozenset()
    buckets: dict = {}
    for entry in entries:
        key = _key(entry.canonical)
        is_custom = key in custom_keys
        row = buckets.get(key)
        if row is None:
            buckets[key] = {
                "canonical": entry.canonical,
                "aliases": [_pretty(v) for v in entry.variants],
                "tier": entry.tier,
                "contexts": list(entry.contexts),
                "tag": entry.tag,
                "prompt": entry.prompt,
                "rules": 1,
                "source": "custom" if is_custom else "builtin",
            }
            continue
        row["aliases"] = list(dict.fromkeys([*row["aliases"], *[_pretty(v) for v in entry.variants]]))
        row["contexts"] = list(dict.fromkeys([*row["contexts"], *entry.contexts]))
        row["tier"] = "auto" if "auto" in (row["tier"], entry.tier) else "guard"
        row["prompt"] = bool(row["prompt"] or entry.prompt)
        row["rules"] += 1
        if is_custom:
            row["source"] = "custom"
    rows = []
    for row in buckets.values():
        head = row["canonical"]
        row["aliases"] = [a for a in row["aliases"]
                          if a and _key(a) != _key(head) and a != head]
        rows.append(row)
    rows.sort(key=lambda r: (0 if r["source"] == "custom" else 1, r["canonical"].lower()))
    return {
        "ok": True,
        "total": len(rows),
        "rules": len(entries),
        "builtin": _CACHE.get("builtin", 0),
        "custom": len(custom_keys),
        "dir": str(glossary_dir()),
        "sources": list_sources(),
        "entries": rows,
    }


# ── 写入（只动 user.json）────────────────────────────────────
def _load_user_doc() -> dict:
    path = glossary_dir() / USER_FILE_NAME
    meta = {"name": "user",
            "description": "页面上新增的术语，自动维护；也可直接手改本文件"}
    if not path.is_file():
        return {"meta": meta, "rows": []}
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig") or "{}")
    except (OSError, ValueError):
        return {"meta": meta, "rows": []}
    if isinstance(raw, dict):
        for name in ("name", "description"):
            if raw.get(name):
                meta[name] = str(raw[name])
    rows, _err = _parse_doc(raw, path)
    return {"meta": meta, "rows": rows}


def _dump_rows(rows) -> list:
    out = []
    for row in rows:
        key = _key(row["canonical"])
        variants = [v for v in row.get("raw", []) if _key(v) != key]
        out.append({
            "canonical": row["canonical"],
            "variants": variants,
            "tier": row["tier"],
            "contexts": list(row.get("contexts") or []),
            "tag": row.get("tag") or "custom",
            "prompt": bool(row.get("prompt", True)),
        })
    return out


def _write_user_doc(meta, rows) -> Path:
    directory = glossary_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / USER_FILE_NAME
    payload = {
        "name": meta.get("name") or "user",
        "description": meta.get("description") or "",
        "entries": _dump_rows(rows),
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(str(tmp), str(path))
    return path


def upsert(payload: dict, cfg=None) -> dict:
    """新增或更新一条用户词条，写入 config/glossary/user.json。"""
    row = _norm_item(payload, "auto", "custom", True, USER_FILE_NAME)
    if not row:
        raise ValueError("canonical 不能为空，或 variant 中的正则无法编译")
    with _LOCK:
        doc = _load_user_doc()
        rows = doc["rows"]
        key = _key(row["canonical"])
        hit = False
        for idx, cur in enumerate(rows):
            if _key(cur["canonical"]) == key:
                row["raw"] = list(dict.fromkeys([*cur.get("raw", []), *row.get("raw", [])]))
                row["variants"] = tuple(dict.fromkeys([*cur["variants"], *row["variants"]]))
                row["contexts"] = tuple(dict.fromkeys(
                    [*cur.get("contexts", ()), *row.get("contexts", ())]))
                rows[idx] = row
                hit = True
                break
        if not hit:
            rows.append(row)
        path = _write_user_doc(doc["meta"], rows)
    entries = reload(cfg)
    return {
        "ok": True,
        "updated": hit,
        "canonical": row["canonical"],
        "tier": row["tier"],
        "variants": list(row["variants"]),
        "file": str(path),
        "total": len(entries),
    }


def remove(canonical: str, cfg=None) -> dict:
    """删除 user.json 中的自定义词条；内置词条不可删。"""
    key = _key(canonical)
    if not key:
        raise ValueError("canonical 不能为空")
    with _LOCK:
        doc = _load_user_doc()
        rows = doc["rows"]
        kept = [r for r in rows if _key(r["canonical"]) != key]
        if len(kept) == len(rows):
            from app.core.glossary import DEFAULT_ENTRIES
            builtin = any(_key(e.canonical) == key for e in DEFAULT_ENTRIES)
            return {"ok": False, "removed": False,
                    "reason": "内置词条不可删除" if builtin else "未找到该自定义词条"}
        _write_user_doc(doc["meta"], kept)
    entries = reload(cfg)
    return {"ok": True, "removed": True, "canonical": canonical, "total": len(entries)}
