"""转写域路由：本地路径探测、创建任务、SSE 进度流、取消、全文与产物定位。

关键约束（来自 services 层设计）：
- tick() 是进度写侧的唯一入口。SSE 生成器每 1 秒必须调一次 tick()，
  否则推理阶段的 percent 会永远停在 8%（初始值），前端进度条不动。
- cancel 内部 join 线程最多 5 秒，必须走线程池。
- 分片转写会在 converting 与 inferring 之间往复，前端不能假设 status 单调。

上传端点已移除：文件一律通过 /media/inspect 直接引用本地路径，不再复制副本。
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from app import i18n
from app.api import deps, schemas
from app.core.models import JobKind, TranscribeOptions
from app.i18n import t

router = APIRouter(tags=["transcribe"])

# SSE 轮询间隔（秒）。与旧 Gradio Timer 的 1s 保持一致。
_TICK_INTERVAL = 1.0
# SSE 最长存活时间（秒），防止前端异常断开后生成器长期占用线程
_SSE_MAX_SECONDS = 60 * 60 * 6


def _localize_errors(node: object, depth: int = 0) -> None:
    """就地翻译错误链字段。job.json 里存的是拼接后的成品句子，tr() 翻不动。"""
    i18n.localize_errors(node, depth)


def _localize_snap(snap: dict) -> dict:
    """按请求语言翻快照里给人看的文案。

    历史任务存的 detail 是写入当时的语言，重启不会改写，出口过一遍 tr()
    才能让已完成任务也跟着界面语言走。tr() 只翻白名单字段，
    转写正文一类自由文本原样透传。
    """
    out = i18n.tr(dict(snap))
    _localize_errors(out)
    if out.get("source_note"):
        from app.core import formats as fmt

        eng = (out.get("engine") or "").strip()
        mid = (out.get("model_id") or "").strip()
        dev = (out.get("source_device") or "").strip()
        if eng or mid:
            out["source_note"] = fmt.source_header(eng, mid, dev, localized=True)
    return out


def _options(inp: schemas.OptionsIn) -> TranscribeOptions:
    return TranscribeOptions(
        language=inp.language or "auto",
        translate=bool(inp.translate),
        model_id=inp.model_id or "",
        initial_prompt=inp.initial_prompt or "",
        vad=bool(inp.vad),
        audio_stream_index=int(inp.audio_stream_index or 0),
        beam_size=int(inp.beam_size if inp.beam_size is not None else -1),
        temperature=float(inp.temperature or 0.0),
        keep_audio=bool(inp.keep_audio),
        align=bool(inp.align),
        domain=str(inp.domain or ""),
    )


@router.post("/media/inspect")
async def inspect_media(inp: schemas.PathIn) -> dict:
    """检查本地路径是否可用作转写源（不复制文件）。

    后端与用户在同一台机器，直接读取源文件既省一次磁盘副本，也省传输时间。
    """
    raw = (inp.path or "").strip().strip('"')
    if not raw:
        raise HTTPException(status_code=400, detail=t("请填写文件路径"))

    p = Path(raw).expanduser()
    if not p.is_file():
        raise HTTPException(status_code=404, detail=t("文件不存在：{raw}", raw=raw))

    try:
        info = await deps.run_sync(lambda: deps.transcribe().probe(str(p)))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=t("无法读取媒体信息：{e}", e=e)) from e

    return {
        "ok": True,
        "path": str(p),
        "filename": p.name,
        "media": deps.media_to_dict(info),
    }


@router.post("/jobs", response_model=schemas.JobCreateOut)
async def create_job(inp: schemas.JobCreateIn) -> schemas.JobCreateOut:
    """创建转写任务。任务已存在进行中的转写时返回 409。"""
    if not inp.source_path or not os.path.exists(inp.source_path):
        raise HTTPException(status_code=400, detail=t("源文件不存在，请重新选择文件"))

    svc = deps.transcribe()
    kind = JobKind.VIDEO if inp.kind == "video" else JobKind.AUDIO
    try:
        job_id, cached = await deps.run_sync(
            lambda: svc.start(inp.source_path, _options(inp.options),
                              kind=kind, reuse_cache=inp.reuse_cache))
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    return schemas.JobCreateOut(
        job_id=job_id, cached=cached,
        snapshot=schemas.SnapshotOut(**_localize_snap(svc.snapshot(job_id))),
    )


@router.get("/jobs/{job_id}/snapshot", response_model=schemas.SnapshotOut)
async def get_snapshot(job_id: str) -> schemas.SnapshotOut:
    """只读快照（页面首次加载或断线重连用）。"""
    return schemas.SnapshotOut(**_localize_snap(deps.transcribe().snapshot(job_id)))


@router.get("/jobs/{job_id}/events")
async def stream_events(job_id: str, request: Request) -> StreamingResponse:
    """SSE 进度流。每 1 秒调 tick() 推进并推送一帧，终态后关闭。"""

    async def gen():
        elapsed_frames = 0.0
        while True:
            if await request.is_disconnected():
                break
            # tick 是同步方法，放线程池避免阻塞事件循环（虽快，但保持规范）
            snap = await asyncio.to_thread(deps.transcribe().tick, job_id)
            yield f"data: {json.dumps(_localize_snap(snap), ensure_ascii=False)}\n\n"
            # 终态或任务已不存在（idle）时收尾
            if snap.get("terminal") or snap.get("status") == "idle":
                break
            elapsed_frames += _TICK_INTERVAL
            if elapsed_frames > _SSE_MAX_SECONDS:
                yield "event: timeout\ndata: {}\n\n"
                break
            await asyncio.sleep(_TICK_INTERVAL)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


@router.post("/jobs/{job_id}/cancel", response_model=schemas.ActionResult)
async def cancel_job(job_id: str) -> schemas.ActionResult:
    """取消任务。内部会 join 线程最多 5 秒，必须线程池。"""
    try:
        await deps.run_sync(lambda: deps.transcribe().cancel(job_id))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=t("取消失败：{e}", e=e)) from e
    return schemas.ActionResult(ok=True, mode="cancelled", message=t("已请求停止"))


@router.get("/jobs/{job_id}/text", response_model=schemas.TextOut)
async def get_text(job_id: str) -> schemas.TextOut:
    """任务转写全文（结果区预览用）。产物失效时返回空串而非报错。"""
    content, _files = deps.transcribe().pick("text", job_id)
    return schemas.TextOut(text=content or "")


@router.post("/jobs/{job_id}/reveal")
async def reveal_artifacts(job_id: str) -> dict:
    """在资源管理器中打开该任务产物所在文件夹。

    目录从已记录的产物路径反推，因此历史任务都能正确定位。
    """
    files: list = []
    for fmt_code in ("text", "srt", "vtt", "json", "verbose_json"):
        _content, found = deps.transcribe().pick(fmt_code, job_id)
        if found:
            files = found
            break
    if not files:
        raise HTTPException(status_code=404, detail=t("该任务还没有生成产物文件"))

    folder = Path(files[0]).resolve().parent
    if not folder.is_dir():
        raise HTTPException(status_code=404, detail=t("产物目录不存在"))
    await deps.run_sync(lambda: os.startfile(str(folder)))
    return {"ok": True, "path": str(folder)}


@router.post("/jobs/reload", response_model=schemas.ActionResult)
async def reload_jobs() -> schemas.ActionResult:
    """按磁盘现状重建任务索引，清掉内存里已删任务的残留。"""
    try:
        info = await deps.run_sync(lambda: deps.transcribe().reload_jobs())
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=t("重载失败：{e}", e=e)) from e
    return schemas.ActionResult(
        ok=True, mode="reloaded",
        message=t("任务索引已重建：{before} → {after}", before=info["before"], after=info["after"]))


@router.delete("/jobs/{job_id}", response_model=schemas.ActionResult)
async def delete_job(job_id: str, remove_files: bool = True) -> schemas.ActionResult:
    """删除单个任务。内存索引与落盘目录一起清，不必重启进程。

    运行中的任务拒绝删除，需先取消。
    """
    try:
        await deps.run_sync(
            lambda: deps.transcribe().delete_job(job_id, remove_files=remove_files))
    except KeyError as e:
        raise HTTPException(status_code=404, detail=t("任务不存在：{job_id}", job_id=job_id)) from e
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return schemas.ActionResult(ok=True, mode="deleted", message=t("任务已删除"))
