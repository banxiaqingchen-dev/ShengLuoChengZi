"""API 依赖：service 单例获取、阻塞调用线程池包装、dataclass 序列化辅助。

services 层的六个单例均为进程内共享视图，API 层与它们同进程，
因此这里直接返回单例，不做额外缓存或拷贝。

阻塞说明：以下调用在 services 层是同步阻塞的，必须经 run_sync 丢进线程池，
否则会卡死 uvicorn 事件循环：
- hardware_service.apply（单候选最多 90s）
- engine_service.restart（默认 120s）
- transcribe_service.cancel（join 5s）
- env_service.check（多个 subprocess + HEAD 超时）
- model_service.check_updates（逐模型 HEAD）
"""

from __future__ import annotations

import os
from typing import Any, Callable, TypeVar

from starlette.concurrency import run_in_threadpool

from app.services.engine_service import get_engine_service
from app.services.env_service import get_env_service
from app.services.hardware_service import get_hardware_service
from app.services.interview_service import get_interview_service
from app.services.model_service import get_model_service
from app.services.note_service import get_note_service
from app.services.polish_service import get_polish_service
from app.services.replace_service import get_replace_service
from app.services.transcribe_service import get_service as get_transcribe_service

__all__ = [
    "transcribe", "replace", "env", "hardware", "models", "engine", "note",
    "polish", "interview", "run_sync", "media_to_dict", "job_to_item",
]

T = TypeVar("T")


# ── service 获取（薄封装，便于测试时 monkeypatch）────────────
def transcribe():
    return get_transcribe_service()


def replace():
    return get_replace_service()


def env():
    return get_env_service()


def hardware():
    return get_hardware_service()


def models():
    return get_model_service()


def engine():
    return get_engine_service()


def note():
    """F11 Key 笔记服务（素材拼装 + 云端模型生成）。"""
    return get_note_service()


def polish():
    """文本精校服务（逐段清洗 + 精校版落盘）。"""
    return get_polish_service()


def interview():
    """面试素材服务（命中定位 + 窗口抽取 + 素材库沉淀）。"""
    return get_interview_service()


# ── 阻塞调用包装 ────────────────────────────────────────
async def run_sync(fn: Callable[[], T]) -> T:
    """把同步阻塞调用丢进线程池，避免卡住事件循环。"""
    return await run_in_threadpool(fn)


# ── 序列化辅助 ──────────────────────────────────────────
def media_to_dict(media: Any) -> dict:
    """MediaInfo dataclass → dict（probe 返回的是 dataclass，未实现 as_dict）。"""
    if media is None:
        return {"path": "", "duration": 0.0, "has_video": False,
                "container": "", "size_bytes": 0, "audio_streams": []}
    if isinstance(media, dict):
        return media
    return {
        "path": getattr(media, "path", ""),
        "duration": float(getattr(media, "duration", 0.0) or 0.0),
        "has_video": bool(getattr(media, "has_video", False)),
        "container": getattr(media, "container", ""),
        "size_bytes": int(getattr(media, "size_bytes", 0) or 0),
        "audio_streams": [
            {"index": int(s.get("index", 0)),
             "codec": s.get("codec", ""),
             "language": s.get("language", ""),
             "title": s.get("title", "")}
            for s in (getattr(media, "audio_streams", None) or [])
            if isinstance(s, dict)
        ],
    }


def job_to_item(job: Any) -> dict:
    """Job dataclass → 任务列表项（替换页任务下拉用）。"""
    name = os.path.basename(str(getattr(job, "source_path", "") or ""))
    media = getattr(job, "media", None)
    item = {
        "id": job.id,
        "filename": name or job.id,
        "status": job.status.value if hasattr(job.status, "value") else str(job.status),
        "created_at": float(getattr(job, "created_at", 0.0) or 0.0),
        "duration": float(getattr(media, "duration", 0.0) or 0.0) if media else 0.0,
        "formats": sorted((getattr(job, "artifacts", None) or {}).keys()),
    }
    item.update(_artifact_flags(job.id))
    return item


def _artifact_flags(job_id: str) -> dict:
    """探测三类产物是否已存在，供任务列表徽标用。

    只查文件是否存在，不读正文；任何异常都按「没有」处理，列表不该因为
    一个坏任务整体报错。
    """
    flags = {"has_note": False, "has_polish": False, "has_interview": False}
    try:  # note 服务依赖转写服务，放在模块顶层容易绕成环，这里保持局部化
        flags["has_note"] = bool(note().has_note(str(job_id)))
    except Exception:  # noqa: BLE001
        pass
    try:
        flags["has_polish"] = bool(polish().has_polish(str(job_id)))
    except Exception:  # noqa: BLE001
        pass
    try:
        flags["has_interview"] = bool(interview().has_interview(str(job_id)))
    except Exception:  # noqa: BLE001
        pass
    return flags
