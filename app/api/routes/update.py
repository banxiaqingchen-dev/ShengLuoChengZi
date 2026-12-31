"""程序更新路由：查版本、下载安装包、调起安装、跳过版本。

GitHub 访问在部分网络下会超时（连接上限 8 秒），所以检查与下载的启动都经
`deps.run_sync` 丢线程池，避免阻塞 uvicorn 事件循环；下载本身在独立守护线程里跑，
前端轮询 `/api/update/download/progress` 取进度。
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from app.api import deps, schemas
from app.i18n import t
from app.services.update_service import get_update_service

router = APIRouter(tags=["update"])


@router.get("/update/check")
async def check_update(force: bool = False) -> dict:
    """查最新版本。force=true 跳过 6 小时缓存。失败返回 ok=false 与原因。"""
    return await deps.run_sync(lambda: get_update_service().check(force=force))


@router.get("/update/state")
async def update_state() -> dict:
    """当前版本、仓库、检查结果与下载进度，一次取全。"""
    return await deps.run_sync(lambda: get_update_service().state())


@router.post("/update/skip")
async def skip_update(inp: schemas.UpdateSkipIn) -> dict:
    """点了「取消更新」：记下版本，同一版本下次不再弹窗。"""
    return await deps.run_sync(lambda: get_update_service().skip(inp.version))


@router.post("/update/download")
async def download_update() -> dict:
    """起后台下载。已下好且大小对得上时直接返回 done。"""
    return await deps.run_sync(lambda: get_update_service().start_download())


@router.get("/update/download/progress")
async def download_progress() -> dict:
    """下载进度。纯内存读取，不上线程池。"""
    return get_update_service().progress()


@router.post("/update/install")
async def install_update() -> dict:
    """调起安装向导。源码运行时只回报安装包路径，不自动安装。"""
    try:
        return get_update_service().install()
    except Exception as e:  # noqa: BLE001 调起失败要变成可读文案
        raise HTTPException(status_code=500,
                            detail=t("启动安装程序失败：{p1}", p1=e)) from e