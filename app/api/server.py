"""FastAPI 应用装配：中间件、生命周期、路由注册、前端静态托管。

启动顺序与旧 app/main.py 保持一致：ensure_dirs → 装日志 → 读配置（会推送路径覆盖）
→ 起模型更新调度器 → 挂路由。引擎（whisper-server）不在这里同步拉起，由前端按钮、
模型切换时的自动同步或 start.py 负责，避免引擎缺失时连界面都无法打开；但服务就绪
10 秒后会按当前默认引擎做一次对齐（千问→停掉遗留进程，whisper→保证在跑）。
"""

from __future__ import annotations

import logging
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app import __version__, i18n
from app.api.routes import batch as r_batch
from app.api.routes import glossary as r_glossary
from app.api.routes import interview as r_interview
from app.api.routes import note as r_note
from app.api.routes import polish as r_polish
from app.api.routes import replace as r_replace
from app.api.routes import system as r_system
from app.api.routes import transcribe as r_transcribe
from app.api.routes import update as r_update
from app.infra import paths
from app.infra.config_store import get_config
from app.infra.logging_setup import setup_logging
from app.services.model_service import get_model_service

__all__ = ["create_app", "app"]

_log = logging.getLogger(__name__)

# 开发态前端跑在 Vite 的 5173，需要放行跨域
_DEV_ORIGINS = [
    "http://127.0.0.1:5173", "http://localhost:5173",
    "http://127.0.0.1:4173", "http://localhost:4173",
]


@asynccontextmanager
async def _lifespan(_: FastAPI):
    """启动装配与退出清理。"""
    paths.ensure_dirs()
    cfg = get_config()          # load 时会把路径覆盖推给 paths
    setup_logging(level=cfg.get("logging.level", "INFO"))
    try:
        get_model_service().start_scheduler()   # F2 周期检查守护线程（幂等）
    except Exception as e:  # noqa: BLE001
        _log.warning("模型更新调度器启动失败：%s", e)

    # 内置模型同步：打包态首次运行时，把 _internal/models 的 base 与 VAD
    # 复制到可写的 models/。这必须在服务对外就绪前完成，否则界面打开瞬间
    # 会认为一个模型都没有（实测异步执行会短暂空列表）。复制约 142MB，2~3 秒。
    try:
        _synced = paths.sync_bundled_models()
        if _synced:
            _log.info("已从包内同步内置模型：%s", _synced)
    except Exception as e:  # noqa: BLE001
        _log.warning("内置模型同步失败：%s", e)

    # 任务仓库预热：data/jobs 下全部 job.json 的首次解析落在第一个请求上时，
    # 界面就是「点进文本精校先干等一会」。实测 49 个任务、15.5 万段、100 MB，
    # 解析约 1.6 秒。这里在启动阶段后台跑掉，界面就绪时列表能直接返回。
    def _warm_job_store() -> None:
        try:
            from app.infra.job_store import get_job_store

            get_job_store()
        except Exception as e:  # noqa: BLE001
            _log.warning("任务仓库预热失败：%s", e)

    threading.Thread(target=_warm_job_store, daemon=True).start()

    # 必备模型（VAD）自动补齐 + GPU 能力预热。
    # ★ 预热很重要：/api/engines 的 gpu_status() 首次会启动 whisper-server --help
    #   探测 Vulkan 设备（实测约 1.5 秒）。若留到请求路径上执行，会阻塞事件循环，
    #   正在进行的上传会被拖慢一倍以上。这里在启动阶段后台跑掉。
    def _ensure_bundled() -> None:
        try:
            from app.infra.crispasr_client import configure_gpu

            configure_gpu()
        except Exception as e:  # noqa: BLE001
            _log.warning("GPU 能力预热失败：%s", e)
        try:
            rep = get_model_service().ensure_bundled()
            if rep["downloaded"]:
                _log.info("已自动补齐必备模型：%s", rep["downloaded"])
            if rep["errors"]:
                _log.warning("必备模型补齐失败：%s", rep["errors"])
        except Exception as e:  # noqa: BLE001
            _log.warning("必备模型检查异常：%s", e)

    threading.Thread(target=_ensure_bundled, daemon=True).start()

    # 引擎与默认模型对齐：默认是千问就把上次遗留的 whisper-server 孤儿进程
    # 收掉（历史问题：切到千问后旧进程常驻 146.5 MB，后端重启后无人认领）；
    # 默认是 whisper 而进程没起来则拉起，保证界面一打开就是可用状态。
    # 延迟 10 秒：等 gpu_status 预热用的 whisper-server --help 探测先跑完，
    # 否则按镜像名结束进程会把那次探测一起杀掉，Vulkan 能力判定失真。
    def _align_engine_with_default() -> None:
        time.sleep(10)
        try:
            from app.services.engine_service import get_engine_service

            get_engine_service().sync_with_engine(delay=0)
        except Exception as e:  # noqa: BLE001
            _log.warning("启动时对齐引擎与默认模型失败：%s", e)

    threading.Thread(target=_align_engine_with_default, daemon=True).start()

    # ★ 进度心跳：tick() 是进度写侧唯一入口，必须由服务端无条件推进。
    #   早前只在 SSE 生成器里调用，前端切换页面断开连接后进度就冻结，
    #   任务看起来像「被终止」。改为常驻心跳后，任务是否有人看都能正常推进。
    def _progress_heartbeat() -> None:
        from app.services.transcribe_service import get_service as _get_tsvc

        while True:
            time.sleep(1.0)
            try:
                svc = _get_tsvc()
                jid = svc.current_id
                if jid and svc.is_busy():
                    svc.tick(jid)
            except Exception:  # noqa: BLE001 心跳绝不允许崩
                pass

    threading.Thread(target=_progress_heartbeat, daemon=True).start()

    _log.info("声落成字 API 已就绪，版本 %s | 后端 %s | 千问 GPU 模式 %s",
              __version__,
              cfg.get("hardware.preferred_backend", "auto"),
              cfg.get("hardware.crispasr_gpu_mode", "auto"))
    yield

    # 关闭软件时卸载已加载的千问模型，显式释放内存与显存。
    # 界面不再提供「停止服务」，卸载只发生在关闭应用或启用快速转写时。
    try:
        from app.infra.crispasr_client import crispasr_client

        _cr = crispasr_client()
        _loaded = _cr.loaded_models()
        if _loaded:
            _cr.close_all()
            _log.info("已卸载千问模型：%s", _loaded)
    except Exception as e:  # noqa: BLE001
        _log.warning("卸载千问模型失败：%s", e)
    _log.info("声落成字 API 停止")


def create_app() -> FastAPI:
    app = FastAPI(
        title="声落成字 API",
        version=__version__,
        lifespan=_lifespan,
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_DEV_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # ── 语言中间件：按请求头设定本次请求的返回语言 ──
    # 服务层用 app.i18n.t() 取当前语言，不必逐层传参；不带头时按简体，
    # 与中间件接入前行为一致。
    @app.middleware("http")
    async def _lang_middleware(request: Request, call_next):
        # 头优先；SSE（EventSource）加不了自定义头，允许用 ?lang= 兜一层
        lang = i18n.normalize_lang(
            request.headers.get("accept-language") or request.query_params.get("lang"))
        token = i18n.set_lang(lang)
        request.state.lang = lang
        try:
            response = await call_next(request)
            response.headers["Content-Language"] = lang
            return response
        finally:
            i18n.reset_lang(token)

    # ── API 路由 ──
    app.include_router(r_transcribe.router, prefix="/api")
    app.include_router(r_replace.router, prefix="/api")
    app.include_router(r_system.router, prefix="/api")
    app.include_router(r_glossary.router, prefix="/api")
    app.include_router(r_note.router, prefix="/api")
    app.include_router(r_polish.router, prefix="/api")
    app.include_router(r_interview.router, prefix="/api")
    app.include_router(r_batch.router, prefix="/api")
    app.include_router(r_update.router, prefix="/api")

    @app.get("/api/health")
    async def health() -> dict:
        return {"ok": True, "version": __version__,
                "static": paths.static_dir().is_dir()}

    # ── 前端静态托管（构建产物存在时）──
    dist = paths.static_dir()
    if dist.is_dir():
        assets = dist / "assets"
        if assets.is_dir():
            app.mount("/assets", StaticFiles(directory=str(assets)), name="assets")

        @app.get("/{full_path:path}")
        async def spa(full_path: str):
            """SPA 回退：静态文件优先，找不到一律返回 index.html 交给前端路由。

            index.html 必须禁用缓存：它引用带 hash 的 JS 文件名，一旦被浏览器
            缓存，重新构建后用户会一直加载旧前端（历史现象：改了界面刷新看不到）。
            /assets 下的文件名自带 hash，可以放心长缓存。
            """
            if full_path:
                candidate = (dist / full_path).resolve()
                try:
                    candidate.relative_to(dist.resolve())
                    if candidate.is_file():
                        return FileResponse(str(candidate))
                except ValueError:
                    pass
            index = dist / "index.html"
            if index.is_file():
                return FileResponse(
                    str(index),
                    headers={"Cache-Control": "no-cache, must-revalidate"},
                )
            return JSONResponse({"detail": "前端尚未构建"}, status_code=404)
    else:
        @app.get("/")
        async def no_frontend() -> dict:
            """前端未构建时的占位响应，方便纯后端联调。"""
            return {"ok": True, "version": __version__,
                    "hint": "前端尚未构建。开发态请运行 npm run dev（5173），"
                            "生产态请 npm run build 并确保 frontend/dist 存在。"}

    return app


app = create_app()
