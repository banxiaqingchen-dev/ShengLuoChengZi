"""F11 Key 笔记路由：素材导出、生成、进度/结果、模型配置。

路径顺序：`/config` 为静态路径，写在 `/{job_id}/...` 之前，避免被路径参数抢先匹配。
生成走后台线程，POST 立即返回，前端轮询 `/result` 拿进度与成品。
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse

from app.api import deps, schemas
from app.core.notedoc import DOCX_MIME
from app.infra.llm_client import LLMError
from app.services.note_service import NoteBusy, NoteError
from app.i18n import t

router = APIRouter(prefix="/note", tags=["note"])


def _reveal(path: Path) -> None:
    """在资源管理器中打开文件所在目录并选中它。

    explorer /select 的引号只能包路径本身。以前用列表传 ["explorer",
    "/select," + path]，路径里一带空格（"KEY笔记 2. AI产品经理....docx"）
    Python 就把整个 "/select,D:/笔记/KEY笔记 2. AI...docx" 加引号，
    explorer 解析失败后退回默认的「文档」目录——用户看到的就是
    「点查看却打开了系统文档目录」。这里显式拼字符串并校验文件存在，
    失败一律退回打开父目录，与「查看文件」按钮的落点保持一致。
    """
    target = Path(path).resolve()
    try:
        if target.is_file():
            subprocess.Popen(f'explorer /select,"{target}"', close_fds=True)
        else:
            os.startfile(str(target.parent))
    except Exception:                   # noqa: BLE001 - 保底只开目录
        os.startfile(str(target.parent))


def _http(e: Exception) -> HTTPException:
    """业务异常 → HTTP 状态码。已鉴权/限流/超长的失败要在界面上可辨认。"""
    kind = getattr(e, "kind", "error")
    mapping = {
        "not_found": 404,
        "empty": 400,
        "prompt": 500,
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


# ── 模型配置（静态路径优先）──────────────────────────────
@router.get("/config", response_model=schemas.NoteConfigOut)
async def get_config() -> schemas.NoteConfigOut:
    """读取模型地址/模型名（API Key 只回显「是否已配置」）。"""
    return schemas.NoteConfigOut(**deps.note().get_config())


@router.put("/config", response_model=schemas.NoteConfigOut)
async def put_config(inp: schemas.NoteConfigIn) -> schemas.NoteConfigOut:
    """写配置：地址与模型名进 settings.json，API Key 单独存 config/llm.json。"""
    data = deps.note().save_config(base_url=inp.base_url, model=inp.model,
                                   api_key=inp.api_key, clear_key=inp.clear_key)
    return schemas.NoteConfigOut(**data)


# ── 批量状态（静态路径优先，避免被 /{job_id} 吃掉）──────────
@router.get("/tasks", response_model=schemas.NoteTasksOut)
async def tasks(ids: str = Query("", description="逗号分隔的任务 ID，最多 200 个")) -> schemas.NoteTasksOut:
    """批量拉多个任务的笔记状态，不带正文。

    前端全局轮询用：页面切走也能继续推进，且只为真正有任务在跑的那些 ID 发请求。
    """
    parts = [p for p in (ids or "").split(",") if p.strip()]
    if len(parts) > 200:
        raise HTTPException(status_code=400, detail=t("一次最多查询 200 个任务"))
    return schemas.NoteTasksOut(**deps.note().tasks(parts))


# ── 生成参数（提示词正文不外露，只开放开关）────────────
@router.get("/prompts", response_model=schemas.PromptParamsOut)
async def get_prompt_params() -> schemas.PromptParamsOut:
    """三条链路的可调参数与当前取值。"""
    from app.infra import prompt_store as PS
    return schemas.PromptParamsOut(**PS.params_view())


@router.put("/prompts", response_model=schemas.PromptParamsOut)
async def put_prompt_params(inp: schemas.PromptParamsIn) -> schemas.PromptParamsOut:
    """改某条链路的参数，返回更新后的全部视图。"""
    from app.infra import prompt_store as PS
    try:
        PS.save_params(inp.section, inp.values)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return schemas.PromptParamsOut(**PS.params_view())


# ── 素材 ────────────────────────────────────────────────
@router.get("/{job_id}/material", response_model=schemas.NoteMaterialOut)
async def get_material(job_id: str,
                       source: str = Query("original",
                                           description="取材来源：original=转写原文，polished=精校文本")) -> schemas.NoteMaterialOut:
    """拼装好的素材与生成参数（正文不外露，供复制到剪贴板 / 下载 .md）。"""
    try:
        return schemas.NoteMaterialOut(**deps.note().material(job_id, source))
    except (NoteError, LLMError) as e:
        raise _http(e) from e


# ── 生成 ────────────────────────────────────────────────
@router.post("/{job_id}/generate", response_model=schemas.NoteStartOut)
async def generate(job_id: str, inp: schemas.NoteGenerateIn) -> schemas.NoteStartOut:
    """启动生成（后台线程），立即返回；进度用 GET /result 轮询。"""
    try:
        res = deps.note().start(job_id, inp.model_dump(exclude_none=True))
        return schemas.NoteStartOut(**res)
    except NoteBusy as e:
        raise _http(e) from e
    except (NoteError, LLMError) as e:
        raise _http(e) from e


@router.get("/{job_id}/result", response_model=schemas.NoteResultOut)
async def result(job_id: str) -> schemas.NoteResultOut:
    """最近一次生成的笔记 + 当前进度（内存优先，其次磁盘最新的 KEY笔记 *.md）。"""
    try:
        return schemas.NoteResultOut(**deps.note().result(job_id))
    except (NoteError, LLMError) as e:
        raise _http(e) from e


@router.get("/{job_id}/docx")
async def download_docx(job_id: str) -> FileResponse:
    """下载 Word 版笔记。旧任务只有 .md 时按最新 Markdown 现场补生成。

    幂等：同名 .docx 已存在且不比 .md 旧则直接复用，不重复编码。
    """
    try:
        path = deps.note().docx_file(job_id)
    except (NoteError, LLMError) as e:
        raise _http(e) from e
    return FileResponse(str(path), media_type=DOCX_MIME, filename=path.name)


@router.post("/{job_id}/reveal")
async def reveal_note_file(job_id: str, kind: str = Query("docx")) -> dict:
    """在资源管理器中定位笔记文件（kind=docx|md）。

    笔记生成时 .md 与 .docx 都已落盘，这里不重新编码，只把真实路径抛给系统；
    docx 缺失的旧任务由服务层补齐，点开一定有文件。
    """
    try:
        path = deps.note().note_file(job_id, kind)
    except (NoteError, LLMError) as e:
        raise _http(e) from e
    await deps.run_sync(lambda: _reveal(path))
    return {"ok": True, "path": str(path), "dir": str(path.parent)}


@router.delete("/{job_id}", response_model=schemas.NoteDeleteOut)
async def delete_note(job_id: str) -> schemas.NoteDeleteOut:
    """删除该任务的笔记成品（.md / .docx / 状态记录），源音频与转写稿不动。

    生成中的任务拒绝删除，返回 409；界面上的二次确认由前端负责。
    """
    try:
        return schemas.NoteDeleteOut(**deps.note().delete(job_id))
    except NoteBusy as e:
        raise _http(e) from e
    except (NoteError, LLMError) as e:
        raise _http(e) from e

