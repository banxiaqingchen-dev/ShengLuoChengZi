"""文本精校路由：启动、进度/结果、对照行、报告、取消、删除、查看产物。

路径顺序：`/tasks` 为静态路径，写在 `/{job_id}/...` 之前，避免被路径参数抢先匹配。
精校在后台线程跑，POST 立即返回，前端轮询 `/api/polish/tasks` 或 `/result`。
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query

from app.api import deps, schemas
from app.infra.llm_client import LLMError
from app.services.polish_service import PolishBusy, PolishError
from app.i18n import t

router = APIRouter(prefix="/polish", tags=["polish"])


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


# ── 批量状态（静态路径优先）────────────────────────────────
@router.get("/tasks", response_model=schemas.PolishTasksOut)
async def tasks(ids: str = Query("", description="逗号分隔的任务 ID，最多 200 个")) -> schemas.PolishTasksOut:
    """批量拉多个任务的精校状态，不带正文。前端全局轮询用。"""
    parts = [p for p in (ids or "").split(",") if p.strip()]
    if len(parts) > 200:
        raise HTTPException(status_code=400, detail=t("一次最多查询 200 个任务"))
    return schemas.PolishTasksOut(**deps.polish().tasks(parts))


# ── 启动 / 取消 ─────────────────────────────────────────
@router.post("/{job_id}/start", response_model=schemas.PolishStartOut)
async def start(job_id: str, inp: schemas.PolishStartIn) -> schemas.PolishStartOut:
    """启动精校（后台线程 + 全局串行队列），立即返回；进度用 GET /result 轮询。

    dry_run=true 只跑前 3 片做试跑，看效果与耗时，不落盘。
    """
    try:
        res = deps.polish().start(job_id, inp.level, inp.model_dump(exclude_none=True),
                                  bool(inp.dry_run))
        return schemas.PolishStartOut(**res)
    except PolishBusy as e:
        raise _http(e) from e
    except (PolishError, LLMError) as e:
        raise _http(e) from e


@router.post("/{job_id}/cancel", response_model=schemas.PolishCancelOut)
async def cancel(job_id: str) -> schemas.PolishCancelOut:
    """取消精校：正在跑的在下一片之前停下，排队中的直接移出队列。"""
    try:
        return schemas.PolishCancelOut(**deps.polish().cancel(job_id))
    except (PolishError, LLMError) as e:
        raise _http(e) from e


# ── 结果 ────────────────────────────────────────────────
@router.get("/{job_id}/result", response_model=schemas.PolishResultOut)
async def result(job_id: str, limit: int = Query(200, ge=1, le=20000,
                                                description="对照行返回条数"),
                 changed_only: bool = Query(False,
                                            description="只返回改动过的段")) -> schemas.PolishResultOut:
    """当前进度或最近一次精校结果 + 对照行（默认前 200 段）。"""
    try:
        return schemas.PolishResultOut(**deps.polish().result(job_id, limit=limit,
                                                          changed_only=changed_only))
    except (PolishError, LLMError) as e:
        raise _http(e) from e


@router.get("/{job_id}/rows", response_model=schemas.PolishRowsOut)
async def rows(job_id: str, offset: int = Query(0, ge=0), limit: int = Query(400, ge=1, le=1000),
               changed_only: bool = Query(False, description="只返回改动过的段")) -> schemas.PolishRowsOut:
    """分页取对照行，供界面「展开更多」使用。"""
    try:
        return schemas.PolishRowsOut(**deps.polish().rows(job_id, offset=offset, limit=limit,
                                                       changed_only=changed_only))
    except (PolishError, LLMError) as e:
        raise _http(e) from e


@router.get("/{job_id}/report", response_model=schemas.PolishReportOut)
async def report(job_id: str) -> schemas.PolishReportOut:
    """精校报告：删词统计、字数对比、回退段、可疑段、耗时与模型。"""
    try:
        return schemas.PolishReportOut(**deps.polish().report(job_id))
    except (PolishError, LLMError) as e:
        raise _http(e) from e


@router.post("/{job_id}/reveal")
async def reveal_file(job_id: str, kind: str = Query("md", description="md|txt|json|srt|vtt|report|dir")) -> dict:
    """在资源管理器中定位精校产物。kind=dir 直接打开精校版目录。"""
    try:
        data = deps.polish().result(job_id, limit=1)
    except (PolishError, LLMError) as e:
        raise _http(e) from e
    out_dir = Path(str(data.get("dir") or ""))
    if kind == "dir":
        await deps.run_sync(lambda: _reveal(out_dir))
        return {"ok": True, "path": str(out_dir), "dir": str(out_dir)}
    wanted = {"md": (".md",), "txt": (".txt",), "json": (".json",), "srt": (".srt",),
              "vtt": (".vtt",), "report": ("report",),
              "verbose_json": (".verbose.json", ".verbose_json")}
    suffixes = wanted.get(kind, (".md",))
    target = None
    for item in data.get("files") or []:
        name = str(item.get("name") or "")
        path = Path(str(item.get("path") or ""))
        if suffixes == ("report",):
            if name.endswith("polish_report.json"):
                target = path
                break
            continue
        # 只认「精校版 源文件名.后缀」，polish_report / polish_state 不算成品
        if name.startswith("精校版 ") and name.endswith(suffixes):
            target = path
            break
    if target is None:
        raise HTTPException(status_code=404, detail=t("还没有精校产物，先跑一次精校"))
    await deps.run_sync(lambda: _reveal(target))
    return {"ok": True, "path": str(target), "dir": str(target.parent)}


# ── 删除 ────────────────────────────────────────────────
@router.delete("/{job_id}", response_model=schemas.PolishDeleteOut)
async def delete(job_id: str) -> schemas.PolishDeleteOut:
    """删除该任务的精校版目录（全部精校产物 + 报告 + 状态），原转写产物不动。"""
    try:
        return schemas.PolishDeleteOut(**deps.polish().delete(job_id))
    except PolishBusy as e:
        raise _http(e) from e
    except (PolishError, LLMError) as e:
        raise _http(e) from e
