"""面试素材路由：命中预览、启动提炼、进度/结果、取消、素材库、删除。

路径顺序：`/config`、`/keywords`、`/library` 等静态路径写在 `/{job_id}/...` 之前，
避免被路径参数抢先匹配（与笔记、精校路由同一约定）。

三步走的产品约束体现在接口上：`/hits` 只做本地扫描不花 token，`/extract` 才发模型请求，
零命中时 `/extract` 直接 400 拦下，不会产出任何文件。
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query

from app.api import deps, schemas
from app.infra.llm_client import LLMError
from app.services.interview_service import InterviewBusy, InterviewError
from app.i18n import t

router = APIRouter(prefix="/interview", tags=["interview"])

# 与 services 层落盘前缀保持一致，reveal 靠前缀区分成品与状态文件
INTERVIEW_PREFIX = "面试材料 "


def _http(e: Exception) -> HTTPException:
    kind = getattr(e, "kind", "error")
    mapping = {
        "not_found": 404,
        "empty": 400,
        "config": 400,
        "busy": 409,
        "auth": 401,
        "rate_limit": 429,
        "context": 413,
        "content_policy": 400,
        "network": 502,
        "response": 502,
    }
    return HTTPException(status_code=mapping.get(kind, 500),
                         detail=getattr(e, "message", str(e)))


def _reveal(path: Path) -> None:
    """在资源管理器中选中文件；已被外部删掉就退回打开所在目录。"""
    target = Path(path).resolve()
    try:
        if target.is_file():
            subprocess.Popen(f'explorer /select,"{target}"', close_fds=True)
        else:
            os.startfile(str(target.parent))
    except Exception:                   # noqa: BLE001 - 保底只开目录
        os.startfile(str(target.parent))


# ── 配置与词表（静态路径优先）──────────────────────────────
@router.get("/config", response_model=schemas.InterviewConfigOut)
async def get_config() -> schemas.InterviewConfigOut:
    """面试提炼的模型配置；默认继承 Key 笔记的地址与 Key，`inherited` 标记是否继承中。"""
    return schemas.InterviewConfigOut(**deps.interview().config())


@router.put("/config", response_model=schemas.InterviewConfigOut)
async def put_config(inp: schemas.InterviewConfigIn) -> schemas.InterviewConfigOut:
    """保存模型配置。传 api_key 才覆盖；clear_key=true 清掉面试专用 Key，回落到 llm.json。"""
    try:
        return schemas.InterviewConfigOut(**deps.interview().save_config(
            base_url=inp.base_url or "", model=inp.model or "",
            api_key=inp.api_key or "", clear_key=bool(inp.clear_key),
            timeout=inp.timeout, max_retries=inp.max_retries))
    except (InterviewError, LLMError) as e:
        raise _http(e) from e


@router.get("/keywords", response_model=schemas.InterviewKeywordsOut)
async def get_keywords() -> schemas.InterviewKeywordsOut:
    """读取关键词表与默认窗口半径（首次访问会落一份默认值到 config/interview_keywords.json）。"""
    return schemas.InterviewKeywordsOut(**deps.interview().keywords())


@router.put("/keywords", response_model=schemas.InterviewKeywordsOut)
async def put_keywords(inp: schemas.InterviewKeywordsIn) -> schemas.InterviewKeywordsOut:
    """保存关键词表；界面上手工加词后走这里，下次扫描立即生效。"""
    try:
        return schemas.InterviewKeywordsOut(**deps.interview().save_keywords(
            inp.model_dump(exclude_none=True)))
    except (InterviewError, LLMError) as e:
        raise _http(e) from e


# ── 素材库（静态路径优先）─────────────────────────────────
@router.get("/library", response_model=schemas.InterviewLibraryOut)
async def library() -> schemas.InterviewLibraryOut:
    """跨任务沉淀的面试素材库条目与统计。"""
    try:
        return schemas.InterviewLibraryOut(**deps.interview().library())
    except (InterviewError, LLMError) as e:
        raise _http(e) from e


@router.post("/library/rebuild", response_model=schemas.InterviewLibraryRebuildOut)
async def rebuild_library() -> schemas.InterviewLibraryRebuildOut:
    """按全部任务的 `面试材料 *.json` 重建总库（清空后重算，用于修脏数据）。"""
    try:
        return schemas.InterviewLibraryRebuildOut(**deps.interview().rebuild_library())
    except (InterviewError, LLMError) as e:
        raise _http(e) from e


# ── 命中预览（不花 token）───────────────────────────────
@router.get("/{job_id}/hits", response_model=schemas.InterviewHitsOut)
async def hits_default(job_id: str, source: str = Query("original"),
                       force_full: bool = Query(False)) -> schemas.InterviewHitsOut:
    """默认参数下的命中预览（词表取 config/interview_keywords.json）。"""
    try:
        return schemas.InterviewHitsOut(**deps.interview().scan(
            job_id, source=source, force_full=force_full))
    except (InterviewError, LLMError) as e:
        raise _http(e) from e


@router.post("/{job_id}/hits", response_model=schemas.InterviewHitsOut)
async def hits(job_id: str, inp: schemas.InterviewScanIn) -> schemas.InterviewHitsOut:
    """带参数的命中预览：可调窗口半径、临时加词、切换精校版正文、强制全篇。

    只做本地正则扫描与窗口合并，不调用模型，可以反复点。
    """
    try:
        return schemas.InterviewHitsOut(**deps.interview().scan(
            job_id, source=inp.source, before=inp.before, after=inp.after,
            extra=inp.extra_keywords, force_full=bool(inp.force_full),
            enable_related=inp.enable_related))
    except (InterviewError, LLMError) as e:
        raise _http(e) from e


# ── 启动 / 取消 ─────────────────────────────────────────
@router.post("/{job_id}/extract", response_model=schemas.InterviewStartOut)
async def extract(job_id: str, inp: schemas.InterviewStartIn) -> schemas.InterviewStartOut:
    """确认片段合理后真正提炼：先扫一遍命中，零命中直接 400 拦下不生成文件。"""
    payload = inp.model_dump(exclude_none=True)
    try:
        return schemas.InterviewStartOut(**deps.interview().start(job_id, payload))
    except InterviewBusy as e:
        raise _http(e) from e
    except (InterviewError, LLMError) as e:
        raise _http(e) from e


@router.post("/{job_id}/cancel", response_model=schemas.InterviewCancelOut)
async def cancel(job_id: str) -> schemas.InterviewCancelOut:
    """取消提炼：正在跑的在下一批之前停下，排队中的直接移出队列。"""
    try:
        return schemas.InterviewCancelOut(**deps.interview().cancel(job_id))
    except (InterviewError, LLMError) as e:
        raise _http(e) from e


# ── 结果 / 合并 / 删除 ──────────────────────────────────
@router.get("/{job_id}/result", response_model=schemas.InterviewResultOut)
async def result(job_id: str) -> schemas.InterviewResultOut:
    """进度与成品：跑到哪一步、四类条目、溯源窗口、产物文件清单。"""
    try:
        return schemas.InterviewResultOut(**deps.interview().result(job_id))
    except (InterviewError, LLMError) as e:
        raise _http(e) from e


@router.post("/{job_id}/library/merge", response_model=schemas.InterviewLibraryMergeOut)
async def merge_library(job_id: str) -> schemas.InterviewLibraryMergeOut:
    """把本任务已落盘的结果再合并一次到总库（提炼完成时已自动合并，这里供手工补合）。"""
    try:
        svc = deps.interview()
        data = svc.result(job_id)
        if not data.get("exists"):
            raise InterviewError("该任务还没有面试材料，先跑一次提炼", "empty")
        added = svc.merge_library(data.get("result") or {}, job_id,
                                 str(data.get("source") or job_id), {
                                     "stats": data.get("stats") or {},
                                     "rejected": data.get("rejected") or 0,
                                     "source_name": data.get("source") or job_id,
                                 })
        return schemas.InterviewLibraryMergeOut(ok=True, job_id=job_id, added=added)
    except InterviewBusy as e:
        raise _http(e) from e
    except (InterviewError, LLMError) as e:
        raise _http(e) from e


@router.post("/{job_id}/reveal")
async def reveal(job_id: str, kind: str = Query("md", description="md|docx|json|dir")) -> dict:
    """在资源管理器里定位 md / docx / json 产物。kind=dir 直接打开任务输出目录。"""
    try:
        data = deps.interview().result(job_id)
    except (InterviewError, LLMError) as e:
        raise _http(e) from e
    out_dir = Path(str(data.get("dir") or ""))
    if kind == "dir":
        await deps.run_sync(lambda: _reveal(out_dir))
        return {"ok": True, "path": str(out_dir), "dir": str(out_dir)}
    suffixes = {"md": ".md", "markdown": ".md", "docx": ".docx", "json": ".json"}.get(kind, ".md")
    target = None
    for item in data.get("files") or []:
        name = str(item.get("name") or "")
        if name.startswith(INTERVIEW_PREFIX) and name.endswith(suffixes):
            target = Path(str(item.get("path") or ""))
            break
    if target is None:
        raise HTTPException(status_code=404, detail=t("还没有生成面试材料，先提炼一次"))
    await deps.run_sync(lambda: _reveal(target))
    return {"ok": True, "path": str(target), "dir": str(target.parent)}


@router.delete("/{job_id}", response_model=schemas.InterviewDeleteOut)
async def delete(job_id: str) -> schemas.InterviewDeleteOut:
    """删除本任务的面试产物（素材库里已沉淀的条目保留）。"""
    try:
        return schemas.InterviewDeleteOut(**deps.interview().delete(job_id))
    except InterviewBusy as e:
        raise _http(e) from e
    except (InterviewError, LLMError) as e:
        raise _http(e) from e
