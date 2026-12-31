"""批量任务路由：目录展开、批次创建、串行推进、跳过/取消/重试、删除记录。

9 个端点，全部挂在 /api 前缀下：

    POST   /batch/scan              目录展开（只读当前一层）
    POST   /batch                   创建批次
    GET    /batch                   批次列表（updated_at 倒序）
    GET    /batch/{batch_id}        整份记录 + runtime
    POST   /batch/{batch_id}/start  开始 / 继续
    POST   /batch/{batch_id}/skip   跳过当前项
    POST   /batch/{batch_id}/cancel 取消整批
    POST   /batch/{batch_id}/retry  单条重试，排队尾
    DELETE /batch/{batch_id}        删除记录（只删 batch.json）
    DELETE /batch/{batch_id}/items/{item_idx}  从任务列表移除一项

编排逻辑全在 BatchService 里，这一层只做参数解析、线程池隔离与异常到 HTTP 码的映射。
所有阻塞调用（扫描目录、读快照、cancel 内部 join）都必须过 deps.run_sync，
否则会卡住 uvicorn 事件循环。
"""

from __future__ import annotations

import json

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.api import deps
from app.i18n import localize_errors, tr_error
from app.services.batch_service import (
    BatchError,
    BatchService,
    get_batch_service,
)

router = APIRouter(tags=["batch"])


class ScanIn(BaseModel):
    dir_path: str = ""


class BatchIn(BaseModel):
    paths: list[str] = Field(default_factory=list)
    options: dict[str, Any] = Field(default_factory=dict)
    reuse_cache: bool = True


class RetryIn(BaseModel):
    item_idx: int


def _svc() -> BatchService:
    return get_batch_service()


def _localized(data: Any) -> Any:
    """翻出口里的 detail / error / message。批次记录存的是拼接后的成品句子。

    先深拷贝再就地翻，避免把译文写回服务内的内存记录导致切语言串味。
    """
    if not isinstance(data, (dict, list)):
        return data
    out = json.loads(json.dumps(data, ensure_ascii=False, default=str))
    localize_errors(out)
    return out


def _fail(e: BatchError) -> None:
    raise HTTPException(status_code=getattr(e, "status_code", 400),
                        detail=tr_error(str(e)))


@router.post("/batch/scan")
async def scan_dir(inp: ScanIn) -> dict:
    """把一个目录展开成媒体清单。不递归子目录，子目录进 skipped。"""
    try:
        return _localized(await deps.run_sync(lambda: _svc().scan(inp.dir_path)))
    except BatchError as e:
        _fail(e)


@router.post("/batch")
async def create_batch(inp: BatchIn) -> dict:
    """创建批次。只收文件路径，目录请先走 /batch/scan。"""
    try:
        return _localized(await deps.run_sync(
            lambda: _svc().create(inp.paths, inp.options, inp.reuse_cache)))
    except BatchError as e:
        _fail(e)


@router.get("/batch")
async def list_batches() -> list:
    return _localized(await deps.run_sync(lambda: _svc().list_batches()))


@router.get("/batch/{batch_id}")
async def get_batch(batch_id: str) -> dict:
    try:
        return _localized(await deps.run_sync(lambda: _svc().detail(batch_id)))
    except BatchError as e:
        _fail(e)


@router.post("/batch/{batch_id}/start")
async def start_batch(batch_id: str) -> dict:
    try:
        return _localized(await deps.run_sync(lambda: _svc().start(batch_id)))
    except BatchError as e:
        _fail(e)


@router.post("/batch/{batch_id}/skip")
async def skip_item(batch_id: str) -> dict:
    try:
        return _localized(await deps.run_sync(lambda: _svc().skip(batch_id)))
    except BatchError as e:
        _fail(e)


@router.post("/batch/{batch_id}/cancel")
async def cancel_batch(batch_id: str) -> dict:
    try:
        return _localized(await deps.run_sync(lambda: _svc().cancel(batch_id)))
    except BatchError as e:
        _fail(e)


@router.post("/batch/{batch_id}/retry")
async def retry_item(batch_id: str, inp: RetryIn) -> dict:
    try:
        return _localized(await deps.run_sync(lambda: _svc().retry(batch_id, inp.item_idx)))
    except BatchError as e:
        _fail(e)


@router.delete("/batch/{batch_id}/items/{item_idx}")
async def remove_item(batch_id: str, item_idx: int) -> dict:
    """从任务列表移除一项：之后不再转写它。"""
    try:
        return _localized(await deps.run_sync(lambda: _svc().remove_item(batch_id, item_idx)))
    except BatchError as e:
        _fail(e)


@router.delete("/batch/{batch_id}")
async def delete_batch(batch_id: str) -> dict:
    try:
        return _localized(await deps.run_sync(lambda: _svc().delete(batch_id)))
    except BatchError as e:
        _fail(e)