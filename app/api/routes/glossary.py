# -*- coding: utf-8 -*-
"""词表域路由：查看 / 新增 / 删除 / 热重载。

设计目标：以后要固化新词，不必改代码、不必重启——
    词表文件放在 config/glossary/*.json（可任意新增文件，一个主题一个文件），
    本路由负责查看现状、增删单条词条、以及强制重载。
    新增的条目统一落到 config/glossary/user.json，不动内置词表。
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from app.api import schemas
from app.core import glossary
from app.core import glossary_store as store
from app.infra.config_store import get_config

router = APIRouter(prefix="/glossary", tags=["glossary"])


def _cfg() -> dict:
    try:
        return get_config().get("glossary") or {}
    except Exception:
        return {}


def _filter(rows: list, q: str, tier: str, only_custom: bool) -> list:
    keyword = (q or "").strip().lower()
    out = []
    for row in rows:
        if only_custom and row.get("source") != "custom":
            continue
        if tier and row.get("tier") != tier:
            continue
        if keyword:
            hay = " ".join([row.get("canonical", ""), *row.get("aliases", []),
                            str(row.get("tag", ""))]).lower()
            if keyword not in hay:
                continue
        out.append(row)
    return out


@router.get("")
async def glossary_snapshot(q: str = "", tier: str = "", only_custom: bool = False) -> dict:
    """合并后的全量词表 + 词表文件清单（替换页「术语固化」卡片用）。"""
    snap = store.snapshot(_cfg())
    snap["entries"] = _filter(snap.get("entries") or [], q, tier, only_custom)
    snap["filtered"] = len(snap["entries"])
    return snap


@router.get("/sources")
async def glossary_sources() -> list:
    """当前生效的词表文件（文件名、条数、解析错误、是否可写）。"""
    return store.list_sources()


@router.get("/domains")
async def glossary_domains() -> list:
    """可选行业表清单（第一项是「自动判定」，值为空串）。"""
    return glossary.domain_options()


@router.post("/entries", response_model=schemas.GlossaryEntryResult)
async def glossary_upsert(inp: schemas.GlossaryEntryIn) -> schemas.GlossaryEntryResult:
    """新增 / 更新一条词条（写入 config/glossary/user.json，立即生效）。"""
    payload = {
        "canonical": inp.canonical,
        "variants": inp.variants,
        "tier": inp.tier,
        "contexts": inp.contexts,
        "tag": inp.tag,
        "prompt": inp.prompt,
        "domain": inp.domain,
    }
    try:
        result = store.upsert(payload, _cfg())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return schemas.GlossaryEntryResult(**result)


@router.post("/revoke", response_model=schemas.GlossaryEntryResult)
async def glossary_revoke(canonical: str, domain: str = "") -> schemas.GlossaryEntryResult:
    """撤销一条已固化的术语：降回 guard 并记一次负分，满两次删词条。

    这是自动写回的前置条件 —— 先有能撤回的入口，才谈自动写。顺序不能颠倒。
    内置词条不可撤销：它们本来就没有写回记录，撤掉会让通用映射一起失效。
    """
    try:
        result = store.revoke(canonical, domain, _cfg())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return schemas.GlossaryEntryResult(**result)


@router.delete("/entries", response_model=schemas.GlossaryEntryResult)
async def glossary_remove(canonical: str, domain: str = "") -> schemas.GlossaryEntryResult:
    """删除一条自定义词条；内置词条不允许删。

    domain 留空＝删掉该写法的所有行业条目，带上就只删该行业那条。
    """
    try:
        result = store.remove(canonical, domain, _cfg())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return schemas.GlossaryEntryResult(**result)


@router.post("/reload")
async def glossary_reload() -> dict:
    """丢弃缓存重读词表文件（改完 json 不想等自动热加载时用）。"""
    entries = store.reload(_cfg())
    return {"ok": True, "total": len(entries), "sources": store.list_sources()}
