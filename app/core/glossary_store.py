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
from app.i18n import t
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
    "tally",
    "revoke",
]

USER_FILE_NAME = "user.json"
_MAX_FILE_BYTES = 4 * 1024 * 1024
_SPLIT_RE = re.compile(r"[\s_\-]+")
_KEY_STRIP_RE = re.compile(r"[\s_\-]+")
_TIERS = ("auto", "guard")
#: 自动写回的晋升闸：guard 级累计命中到这里、且没有被撤销过，才升 auto。
#: 先有撤销入口再开自动写回，这个顺序不能颠倒。
PROMOTE_HITS = 2
#: 撤销负分累计到这里，词条直接删除（用户两次否掉同一个映射，说明它错了）
DROP_NEG = 2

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
               default_prompt: bool = False, source: str = "",
               default_domain: str = "general") -> Optional[dict]:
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
    # 行业归属：缺省落到 general。老数据没有这个字段，读进来就是 general，
    # 与「general 永远参与」的选表规则天然兼容，不需要迁移脚本。
    domain = str(item.get("domain") or default_domain or "general").strip().lower() or "general"
    # 晋升闸计数：hits 是无争议命中次数，neg 是被用户撤销的负分次数。
    try:
        hits = max(int(item.get("hits") or 0), 0)
    except (TypeError, ValueError):
        hits = 0
    try:
        neg = max(int(item.get("neg") or 0), 0)
    except (TypeError, ValueError):
        neg = 0
    # 禁用标记：与内置同名的用户映射被撤回两次后不再删除条目，改为禁用。
    # 删掉的话内置那条 auto 规则会接着改写，用户会觉得撤销没生效。
    disabled = bool(item.get("disabled"))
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
        "domain": domain,
        "hits": hits,
        "neg": neg,
        "disabled": disabled,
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
    """内置词表 + 用户词表合并：同名同行业的条目合变体、tier 取更宽松、contexts 并集。

    索引键是 (归一写法, domain)：同一写法在 general 与某行业各有一条时互不覆盖，
    否则行业表里的 Prompt 会把 general 里那条 guard 级的 Prompt 顶成 auto。
    内置表里同 canonical 的多条规则（RAG / PaaS 各三档）本来就不合并，这里保持。
    """
    from app.core.glossary import ALL_BUILTIN_ENTRIES, GlossaryEntry

    # 被禁用的用户映射连同同键内置条目一起剔除：用户撤回两次的意思是
    # 「这条映射不要再用」，只删 user.json 那行会让内置 auto 规则接着改写。
    dropped_keys = {(_key(it["canonical"]), str(it.get("domain") or "general"))
                    for it in items if it.get("disabled")}
    merged = [e for e in ALL_BUILTIN_ENTRIES
              if (_key(e.canonical), (e.domain or "general")) not in dropped_keys]
    index = {(_key(e.canonical), (e.domain or "general")): i
             for i, e in enumerate(merged)}
    for item in items:
        if item.get("disabled"):
            continue
        domain = str(item.get("domain") or "general")
        key = (_key(item["canonical"]), domain)
        if key in index:
            cur = merged[index[key]]
            # tier 口径（自动写回的正确性靠这三条守着）：
            # 1) 撤回过的映射一律 guard，不再无条件改写；
            # 2) 经晋升闸验证过的 auto 可以越过内置 guard；
            # 3) 其余情况不让内置那条 auto 把用户的 guard 顶回 auto，
            #    否则用户在页面上撤销完，下一轮又被改回去。
            hits = int(item.get("hits") or 0)
            neg = int(item.get("neg") or 0)
            user_tier = str(item.get("tier") or "guard")
            if neg:
                tier = "guard"
            elif user_tier == "auto" and hits >= PROMOTE_HITS:
                tier = "auto"
            elif cur.tier == "auto" and user_tier == "auto":
                tier = "auto"
            else:
                tier = "guard"
            merged[index[key]] = GlossaryEntry(
                canonical=cur.canonical,
                variants=tuple(dict.fromkeys([*cur.variants, *item["variants"]])),
                tier=tier,
                contexts=tuple(dict.fromkeys([*cur.contexts, *item["contexts"]])),
                tag=cur.tag or item["tag"],
                prompt=bool(cur.prompt or item["prompt"]),
                hotword=bool(cur.hotword),
                domain=cur.domain,
            )
        else:
            merged.append(GlossaryEntry(
                canonical=item["canonical"],
                variants=item["variants"],
                tier=item["tier"],
                contexts=item["contexts"],
                tag=item["tag"],
                prompt=item["prompt"],
                domain=domain,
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
        from app.core.glossary import ALL_BUILTIN_ENTRIES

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
            "builtin": len(ALL_BUILTIN_ENTRIES),
            "custom_keys": frozenset((_key(it["canonical"]),
                                      str(it.get("domain") or "general")) for it in items),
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
    """按术语聚合后的词表（同一术语同行业的规则合并成一行）。

    聚合键是 (归一写法, domain)：行业表里的 Prompt 与 general 里那条 Prompt
    是两行，前端可以按 domain 筛，也不会让人误以为是一条被改了 tier。
    """
    entries = load_entries(cfg)
    custom_keys = _CACHE.get("custom_keys") or frozenset()
    gate: dict = {}
    for item in (_CACHE.get("items") or ()):
        gk = (_key(item["canonical"]), str(item.get("domain") or "general"))
        gate[gk] = (int(item.get("hits") or 0), int(item.get("neg") or 0))
    buckets: dict = {}
    for entry in entries:
        domain = entry.domain or "general"
        bucket_key = (_key(entry.canonical), domain)
        is_custom = bucket_key in custom_keys
        row = buckets.get(bucket_key)
        if row is None:
            hits, neg = gate.get(bucket_key, (0, 0))
            buckets[bucket_key] = {
                "canonical": entry.canonical,
                "aliases": [_pretty(v) for v in entry.variants],
                "tier": entry.tier,
                "contexts": list(entry.contexts),
                "tag": entry.tag,
                "prompt": entry.prompt,
                "hotword": entry.hotword,
                "domain": domain,
                "hits": hits,
                "neg": neg,
                "rules": 1,
                "source": "custom" if is_custom else "builtin",
            }
            continue
        row["aliases"] = list(dict.fromkeys([*row["aliases"], *[_pretty(v) for v in entry.variants]]))
        row["contexts"] = list(dict.fromkeys([*row["contexts"], *entry.contexts]))
        row["tier"] = "auto" if "auto" in (row["tier"], entry.tier) else "guard"
        row["prompt"] = bool(row["prompt"] or entry.prompt)
        row["hotword"] = bool(row["hotword"] or entry.hotword)
        row["rules"] += 1
        if is_custom:
            row["source"] = "custom"
            # 撤回过的映射在展示层也必须是 guard，不能让合并把 tier 又抬回 auto
            if gate.get(bucket_key, (0, 0))[1]:
                row["tier"] = "guard"
    # 已禁用的映射不在合并结果里，单独补一行出来，否则页面上看不到「已撤回」
    for item in (_CACHE.get("items") or ()):
        if not item.get("disabled"):
            continue
        bk = (_key(item["canonical"]), str(item.get("domain") or "general"))
        if bk in buckets:
            buckets[bk]["disabled"] = True
            buckets[bk]["tier"] = "guard"
            continue
        buckets[bk] = {
            "canonical": item["canonical"],
            "aliases": [_pretty(v) for v in (item.get("variants") or ())],
            "tier": "guard",
            "contexts": list(item.get("contexts") or ()),
            "tag": item.get("tag") or "custom",
            "prompt": bool(item.get("prompt")),
            "hotword": False,
            "domain": bk[1],
            "hits": 0,
            "neg": int(item.get("neg") or 0),
            "rules": 0,
            "source": "custom",
            "disabled": True,
        }
    rows = []
    for row in buckets.values():
        head = row["canonical"]
        row["aliases"] = [a for a in row["aliases"]
                          if a and _key(a) != _key(head) and a != head]
        row.setdefault("disabled", False)
        rows.append(row)
    rows.sort(key=lambda r: (0 if r["source"] == "custom" else 1,
                             0 if r["domain"] != "general" else 1,
                             r["canonical"].lower()))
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
        item = {
            "canonical": row["canonical"],
            "variants": variants,
            "tier": row["tier"],
            "contexts": list(row.get("contexts") or []),
            "tag": row.get("tag") or "custom",
            "prompt": bool(row.get("prompt", True)),
            "domain": str(row.get("domain") or "general"),
        }
        # 晋升闸的两个计数只在非零时写盘：user.json 是给人看的，没跑过就不占行
        if int(row.get("hits") or 0) > 0:
            item["hits"] = int(row["hits"])
        if int(row.get("neg") or 0) > 0:
            item["neg"] = int(row["neg"])
        if row.get("disabled"):
            item["disabled"] = True
        out.append(item)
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
    """新增或更新一条用户词条，写入 config/glossary/user.json。

    匹配键是 (归一写法, domain)：同名但不同行业的词条各自独立，互不覆盖。
    合并已有条目时保留 hits / neg 计数，且已晋升到 auto 的不会被写回语句降级
    —— 降级只能走 revoke，撤销是用户的显式动作。
    """
    row = _norm_item(payload, "auto", "custom", True, USER_FILE_NAME)
    if not row:
        raise ValueError(t("canonical 不能为空，或 variant 中的正则无法编译"))
    with _LOCK:
        doc = _load_user_doc()
        rows = doc["rows"]
        key = (_key(row["canonical"]), str(row.get("domain") or "general"))
        hit = False
        for idx, cur in enumerate(rows):
            if (_key(cur["canonical"]), str(cur.get("domain") or "general")) == key:
                row["raw"] = list(dict.fromkeys([*cur.get("raw", []), *row.get("raw", [])]))
                row["variants"] = tuple(dict.fromkeys([*cur["variants"], *row["variants"]]))
                row["contexts"] = tuple(dict.fromkeys(
                    [*cur.get("contexts", ()), *row.get("contexts", ())]))
                row["hits"] = int(cur.get("hits") or 0)
                row["neg"] = int(cur.get("neg") or 0)
                if cur.get("tier") == "auto" and row["tier"] != "auto":
                    row["tier"] = "auto"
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
        "domain": row.get("domain") or "general",
        "tier": row["tier"],
        "variants": list(row["variants"]),
        "file": str(path),
        "total": len(entries),
    }


def tally(detail, domain: str = "", cfg=None) -> dict:
    """晋升闸计数：把本次固化命中的次数累加到对应用户词条上。

    规则：guard 级累计命中达到 PROMOTE_HITS 且没有负分，升 auto；
    撤销走 revoke，不在本函数处理。计数不能放在 apply_segments 里 ——
    那是纯函数、不落盘，调一次 dry_run 就会把账目污染。

    detail 是 apply_segments 返回的 stats["detail"]，每项含 find / replace / count。
    只统计 user.json 里的条目：内置条目的 tier 是代码资产，不该被运行时改。
    """
    counts: dict = {}
    for item in (detail or []):
        if not isinstance(item, dict):
            continue
        canonical = str(item.get("replace") or "").strip()
        try:
            n = int(item.get("count") or 0)
        except (TypeError, ValueError):
            n = 0
        if not canonical or n <= 0:
            continue
        counts[_key(canonical)] = counts.get(_key(canonical), 0) + n
    if not counts:
        return {"ok": True, "updated": 0, "promoted": []}
    want = str(domain or "").strip().lower()
    with _LOCK:
        doc = _load_user_doc()
        rows = doc["rows"]
        changed = 0
        promoted: list = []
        for row in rows:
            if row.get("disabled"):
                continue
            if _key(row["canonical"]) not in counts:
                continue
            own = str(row.get("domain") or "general").lower()
            if want and own not in ("general", want):
                continue
            row["hits"] = int(row.get("hits") or 0) + counts[_key(row["canonical"])]
            if (row.get("tier") != "auto" and row["hits"] >= PROMOTE_HITS
                    and not int(row.get("neg") or 0)):
                row["tier"] = "auto"
                promoted.append(row["canonical"])
            changed += 1
        if not changed:
            return {"ok": True, "updated": 0, "promoted": []}
        _write_user_doc(doc["meta"], rows)
    reload(cfg)
    return {"ok": True, "updated": changed, "promoted": promoted}


def revoke(canonical: str, domain: str = "", cfg=None) -> dict:
    """撤销一条固化：降回 guard 并记一次负分，负分满 DROP_NEG 直接删词条。

    这是自动写回的前置条件（先有撤销入口，再开自动写回），顺序不能颠倒。
    内置词条不可撤销：它们没有写回记录，用户看到的「已固化」里出现内置词
    属于表本身就有的映射，删掉会让通用映射一起失效。
    """
    key = _key(canonical)
    if not key:
        raise ValueError(t("canonical 不能为空"))
    want = str(domain or "").strip().lower()
    with _LOCK:
        doc = _load_user_doc()
        rows = doc["rows"]
        target = None
        for idx, cur in enumerate(rows):
            if _key(cur["canonical"]) != key:
                continue
            own = str(cur.get("domain") or "general").lower()
            if want and own != want:
                continue
            target = idx
            break
        if target is None:
            from app.core.glossary import ALL_BUILTIN_ENTRIES
            builtin = any(_key(e.canonical) == key for e in ALL_BUILTIN_ENTRIES)
            return {"ok": False, "revoked": False,
                    "reason": "内置词条不可撤销" if builtin else "未找到该自定义词条"}
        row = rows[target]
        own_domain = str(row.get("domain") or "general")
        row["neg"] = int(row.get("neg") or 0) + 1
        row["hits"] = 0
        row["tier"] = "guard"
        dropped = row["neg"] >= DROP_NEG
        if dropped:
            # 内置表里有同名同域规则时不能删行：删了内置那条 auto 会接着改写，
            # 用户撤回两次等于白撤。改成禁用标记，合并时整条映射摘掉。
            from app.core.glossary import ALL_BUILTIN_ENTRIES
            has_builtin = any(_key(e.canonical) == key
                              and (e.domain or "general") == own_domain
                              for e in ALL_BUILTIN_ENTRIES)
            if has_builtin:
                row["disabled"] = True
            else:
                rows.pop(target)
        _write_user_doc(doc["meta"], rows)
    reload(cfg)
    return {"ok": True, "revoked": True, "canonical": canonical,
            "dropped": dropped, "neg": int(row.get("neg") or 0),
            "tier": "dropped" if dropped else "guard"}


def remove(canonical: str, domain: str = "", cfg=None) -> dict:
    """删除 user.json 中的自定义词条；内置词条不可删。

    domain 留空表示把该写法的所有行业条目一并删掉（老调用方的行为）。
    """
    key = _key(canonical)
    if not key:
        raise ValueError(t("canonical 不能为空"))
    want = str(domain or "").strip().lower()
    with _LOCK:
        doc = _load_user_doc()
        rows = doc["rows"]
        kept = [r for r in rows
                if not (_key(r["canonical"]) == key
                        and (not want or str(r.get("domain") or "general").lower() == want))]
        if len(kept) == len(rows):
            from app.core.glossary import DEFAULT_ENTRIES
            builtin = any(_key(e.canonical) == key for e in DEFAULT_ENTRIES)
            return {"ok": False, "removed": False,
                    "reason": "内置词条不可删除" if builtin else "未找到该自定义词条"}
        _write_user_doc(doc["meta"], kept)
    entries = reload(cfg)
    return {"ok": True, "removed": True, "canonical": canonical, "total": len(entries)}
