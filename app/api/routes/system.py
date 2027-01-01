"""系统域路由：环境检查、硬件、引擎、模型、设置。

阻塞说明：env.check（多 subprocess + 网络 HEAD）、hardware.apply（单候选 90s）、
engine.restart（120s）、models.check_updates（逐模型 HEAD）全部经 deps.run_sync
丢线程池，避免卡住 uvicorn 事件循环。

设置域刻意走 ConfigStore.set()（支持点路径），不用 update()：
后者不解析点号，历史上把 "update.auto_check" 写成了扁平字面键，属真实缺陷。
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from app.api import deps, schemas
from app.infra.config_store import get_config
from app.i18n import t

router = APIRouter(tags=["system"])


# ── 环境检查 ────────────────────────────────────────────
@router.get("/env")
async def check_env(deep: bool = False) -> dict:
    """13 项环境自检。deep=true 时附加哈希校验等耗时项。"""
    report = await deps.run_sync(lambda: deps.env().check(deep=deep))
    return report.as_dict()


@router.post("/env/fix")
async def fix_env(inp: schemas.FixIn) -> dict:
    """执行修复动作。未知动作会返回 ok=false 与提示文案。"""
    kwargs = {"port": inp.port} if inp.port is not None else {}
    ok, message = await deps.run_sync(lambda: deps.env().fix(inp.action, **kwargs))
    return {"ok": bool(ok), "message": message}


# ── 硬件 ────────────────────────────────────────────────
@router.get("/hardware")
async def get_hardware() -> dict:
    """硬件快照：后端列表、设备、当前选中、是否降级。"""
    return deps.hardware().snapshot()


@router.post("/hardware/apply")
async def apply_hardware(inp: schemas.HardwareApplyIn) -> dict:
    """应用后端。失败会自动走降级链，单候选最长 90 秒，故走线程池。"""
    try:
        return await deps.run_sync(lambda: deps.hardware().apply(inp.backend or "auto"))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=t("应用后端失败：{e}", e=e)) from e


@router.post("/hardware/retry")
async def retry_gpu() -> dict:
    """从降级状态重试首选 GPU。"""
    try:
        return await deps.run_sync(lambda: deps.hardware().retry_gpu())
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=t("重试失败：{e}", e=e)) from e


# ── 引擎 ────────────────────────────────────────────────
@router.get("/engine")
async def engine_status() -> dict:
    """引擎状态：是否在线、端口、PID、后端、模型。"""
    st = deps.engine().status()
    st["description"] = deps.engine().describe()
    return st


@router.post("/engine/start")
async def engine_start(inp: schemas.EngineModelIn) -> dict:
    ok, msg = await deps.run_sync(lambda: deps.engine().start(inp.model))
    return {"ok": bool(ok), "message": msg, "status": deps.engine().status()}


@router.post("/engine/stop")
async def engine_stop() -> dict:
    ok, msg = await deps.run_sync(lambda: deps.engine().stop())
    return {"ok": bool(ok), "message": msg, "status": deps.engine().status()}


@router.post("/engine/restart")
async def engine_restart(inp: schemas.EngineModelIn) -> dict:
    """重启引擎。默认等待 120 秒，必须线程池。"""
    ok, msg = await deps.run_sync(lambda: deps.engine().restart(inp.model))
    return {"ok": bool(ok), "message": msg, "status": deps.engine().status()}


@router.post("/engine/unload")
async def engine_unload() -> dict:
    """卸载千问模型，释放内存与显存。

    CrispASR 是进程内库，没有独立服务进程可停；「停止服务」在此处的语义
    就是关掉已缓存的推理会话。下次转写时会按需重新加载模型。
    """
    from app.infra.crispasr_client import crispasr_client

    if deps.engine().is_busy():
        raise HTTPException(status_code=409,
                            detail=t("转写进行中，无法停止服务。请先取消当前任务。"))

    def _unload() -> list[str]:
        cr = crispasr_client()
        loaded = cr.loaded_models()
        cr.close_all()
        return loaded

    unloaded = await deps.run_sync(_unload)
    return {"ok": True, "unloaded": unloaded}


@router.post("/engine/preload")
async def engine_preload(inp: schemas.EngineModelIn) -> dict:
    """把 CrispASR 模型提前装进内存。

    CrispASR 是进程内库，默认懒加载，第一次转写才现装权重。前端选完模型就调
    这里预加载，把那段几秒到几十秒的等待挪到用户看得见的加载动画里，顺带
    避免首片转写被加载耗时拖慢。
    """
    from app.infra.crispasr_client import CrispAsrError, CrispAsrUnavailable, crispasr_client

    if not inp.model:
        raise HTTPException(status_code=400, detail=t("缺少模型文件名"))
    # 转写进行中再加载一份模型，会在父进程里多占一份权重（1.7B 约 1.2GB），
    # 且与 worker 子进程手里的那份互不相干，纯属浪费。直接拒掉。
    if deps.engine().is_busy():
        raise HTTPException(status_code=409,
                            detail=t("转写进行中，不能再加载模型。请等当前任务结束或先取消。"))
    cr = crispasr_client()
    if not cr.available():
        raise HTTPException(status_code=400, detail=t("未安装 crispasr 库，无法预加载模型"))
    try:
        await deps.run_sync(lambda: cr.preload(inp.model))
    except CrispAsrUnavailable as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except CrispAsrError as e:
        raise HTTPException(status_code=500, detail=str(e)) from e
    return {"ok": True, "loaded_models": cr.loaded_models()}


# ── 模型 ────────────────────────────────────────────────
@router.get("/models")
async def models_snapshot() -> dict:
    """已装模型 + 目录 + 额外目录。"""
    return deps.models().snapshot()


@router.get("/engines")
async def engines_status() -> dict:
    """两类推理引擎的状态。

    三个维度分开表达，避免把「装了」「在跑」「在用」混成一个状态：
    - installed：能力是否具备（whisper 看 exe，crispasr 看库能否导入）
    - running  ：whisper 看端口是否可连；crispasr 看模型是否已加载进内存
    - active   ：当前默认模型属于哪个引擎（即转写实际会走哪个）
    """
    from app.infra import paths
    from app.infra import process_supervisor as ps
    from app.infra.crispasr_client import crispasr_client, gpu_status

    w_exe = paths.vulkan_engine()
    cr = crispasr_client()
    cr_ok = cr.available()
    # gpu_status 首次会跑 whisper-server --help 探测设备（约 1.5 秒），
    # 必须走线程池，否则会阻塞事件循环、拖慢正在进行的上传
    gpu = (await deps.run_sync(gpu_status) if cr_ok
           else {"use_gpu": False, "reason": "未安装", "device": ""})
    whisper_running = await deps.run_sync(lambda: ps.supervisor().is_running())
    # 进程里真正装着的模型。可能和 default_model 不一致（引擎是上次运行遗留、
    # 或用户手动起的），界面必须显示这个，否则「选 large-v3 跑出 small 结果」
    # 这种事在界面上完全看不出来。
    w_loaded = (await deps.run_sync(lambda: ps.supervisor().loaded_model())
                if whisper_running else None)

    # 当前默认模型决定哪个引擎在用。
    # 必须走 engine_of（与 set_default_model / 自动启停同一口径）：目录里查不到的
    # 自训练模型（如 finetuned-asr2-aed-q4_k.gguf）靠 .gguf 后缀判定为 crispasr。
    # 曾经在这里按 catalog 查表 + 猜 whisper，导致切到 CrispASR 后 active_engine
    # 仍报 whisper，前端整页 UI（引擎面板、强制对齐区）不跟着切换。
    default_model = deps.models().default_model()
    active_engine = deps.models().engine_of(default_model)

    # 各引擎自己的默认模型。全局 default_model 只决定「当前用哪个引擎」，
    # 两个面板分别展示各自记住的模型，切到千问后快速转写仍显示 whisper 的选择。
    from app.infra.config_store import get_config

    cfg = get_config()
    w_default = str(cfg.get("models.default_whisper_model", "") or "")
    c_default = str(cfg.get("models.default_crispasr_model", "") or "")
    if not w_default and active_engine == "whisper":
        w_default = default_model
    if not c_default and active_engine == "crispasr":
        c_default = default_model

    # 有任务在跑时 engine_service 会拒绝动进程，前端必须知道这件事：
    # 否则「选了 small、加载计时一直涨」看着像卡死，其实是被挡下来了。
    engine = deps.engine()
    busy = engine.is_busy()

    # 「在跑」与「已加载」是两件事。进程池模式下模型装在 worker 子进程里，主进程
    # 的 loaded_models 为空；池关掉后主进程补跑失败的片、对齐失败块的补齐也还在
    # 占着引擎，同样可能没有登记。只按 loaded_models 判会让界面显示「服务未启动」
    # 并放出「启动服务」按钮，误点就在父进程里再加载一份 1.7B 模型。
    # 所以单独给一个 working：当前引擎正在干活，模型算装载中。
    cr_working = bool(busy) and active_engine == "crispasr"

    return {
        "default_model": default_model,
        "active_engine": active_engine,
        "busy": busy,
        "working": cr_working,
        "blocked_sync": engine.blocked_sync(),
        "whisper": {
            "label": "whisper.cpp",
            "exe": str(w_exe),
            "installed": w_exe.is_file(),
            "running": whisper_running,
            # 在服役：进程在跑，且当前默认引擎就是它。running 只说明端口可连，
            # 上次运行遗留的孤儿进程同样算 running；用它决定「启动/停止服务」
            # 文案，就会出现「当前引擎是 CrispASR，按钮却写停止服务」。
            "serving": whisper_running and active_engine == "whisper",
            "active": active_engine == "whisper",
            "default_model": w_default,
            "loaded_model": w_loaded.name if w_loaded else None,
            "formats": [".bin"],
        },
        "crispasr": {
            "label": "CrispASR",
            "exe": f"python 库 v{cr.version()}" if cr_ok else "未安装",
            "installed": cr_ok,
            # 进程内库没有端口概念，用「模型是否已加载进内存」表达在跑
            "running": (bool(cr.loaded_models()) or cr_working) if cr_ok else False,
            # working：引擎正在跑（含池子进程、主进程补跑、对齐补齐），
            # loaded_models 可能为空，界面据此判断「不能用启动服务」
            "working": cr_working,
            "active": active_engine == "crispasr",
            "default_model": c_default,
            "loaded_models": cr.loaded_models() if cr_ok else [],
            "formats": [".gguf"],
            "use_gpu": bool(gpu.get("use_gpu")),
            "gpu_reason": gpu.get("reason", ""),
            "gpu_device": gpu.get("device", ""),
            "hint": "安装 Vulkan 加速版以获得 GPU 推理：pip install crispasr "
                    "--extra-index-url https://crispstrobe.github.io/CrispASR/whl/vulkan/",
            "download_page": "https://github.com/CrispStrobe/CrispASR",
        },
    }


@router.get("/models/status")
async def models_status() -> dict:
    """模型页全家桶：更新策略、可用列表、已装列表、下载任务。"""
    return deps.models().update_status()


@router.post("/models/scan")
async def models_scan() -> dict:
    """重新扫描模型目录。"""
    entries = await deps.run_sync(lambda: deps.models().scan())
    return {"models": [e.as_dict() for e in entries]}


@router.delete("/models/{filename}")
async def models_delete(filename: str) -> dict:
    """删除已安装模型（含 .bak）。只接受纯文件名，防止路径穿越。"""
    res = await deps.run_sync(lambda: deps.models().delete_model(filename))
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("message") or t("删除失败"))
    return res


@router.post("/models/migrate")
async def models_migrate(inp: schemas.MigrateIn) -> dict:
    """迁移模型目录。move 模式跨盘会真复制，属耗时操作。"""
    dest = inp.dest_dir or deps.models().snapshot().get("models_dir", "")
    res = await deps.run_sync(lambda: deps.models().migrate(inp.source_dir, dest, inp.mode))
    return res.as_dict()


@router.post("/models/check-updates")
async def models_check_updates() -> dict:
    """检查远端更新。无网络时 services 层会抛异常，这里转 502 并给出原因。"""
    try:
        return await deps.run_sync(lambda: deps.models().check_updates())
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=t("检查更新失败（多为网络不可达）：{e}", e=e)) from e


@router.post("/models/download")
async def models_download(inp: schemas.DownloadIn) -> dict:
    """启动模型下载（后台线程，立即返回）。"""
    try:
        return deps.models().start_download(inp.key)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@router.post("/models/download/cancel")
async def models_download_cancel(inp: schemas.DownloadIn) -> dict:
    return {"ok": bool(deps.models().cancel_download(inp.key))}


@router.get("/models/downloads")
async def models_downloads() -> dict:
    """下载进度轮询（前端每 1 秒拉一次）。"""
    return {"downloads": deps.models().download_progress()}


@router.post("/models/default")
async def models_set_default(inp: schemas.EngineModelIn) -> dict:
    """设置默认模型。VAD 与强制对齐模型不能当作转写模型。"""
    if not inp.model:
        raise HTTPException(status_code=400, detail=t("缺少模型文件名"))
    # 先挡「文件根本不在 models 目录」：配置曾被写成 __nope__ 这种占位串，
    # 一旦写进去，引擎每次启动都按它找模型，必然报找不到。宁可在写入前 400，
    # 也不让脏值再落进 settings.json。
    if not deps.models().has_model(inp.model):
        raise HTTPException(status_code=400,
                            detail=t("模型文件不存在：{p1}", p1=inp.model))
    if deps.models().is_vad(inp.model):
        raise HTTPException(status_code=400, detail=t("VAD 模型不能作为主模型"))
    if deps.models().is_aligner(inp.model):
        raise HTTPException(status_code=400,
                            detail=t("强制对齐模型只用于字幕时间轴，不能作为转写模型"))
    engine = deps.models().engine_of(inp.model)
    # 有任务在跑（含暂停中）时换模型，两个引擎都受不了：
    #   whisper —— engine_service 拒绝动进程，配置写了进程没换，前端只能盯着
    #              「正在加载 xxx」的计时等到超时；
    #   CrispASR —— 加载新模型要先中止进程池，实测 2026-12-28 09:09 一次切模型
    #              直接让 7 个在算的片子一起「process in pool terminated
    #              abruptly」，这几分钟的进度全废。
    # 统一在这里拦下并说清楚，别让用户以为只是等一会儿。
    # 唯一的例外是目标正好等于在跑任务固化的模型：那不是换引擎，是「切回原样
    # 接着跑」，续跑弹窗依赖它放行。
    if deps.engine().is_busy():
        info = deps.transcribe().busy_job_info()
        running_model = str(info.get("model_id") or "")
        if running_model != inp.model:
            raise HTTPException(
                status_code=409,
                detail=t("有转写任务在跑/暂停中，需等它停止转写或者你主动停止，" "再切换转写模型。"),
            )
    deps.models().set_default_model(inp.model)
    # 引擎互斥：切到千问就停掉 whisper-server 释放内存，切回 whisper 再拉起。
    # 后台线程执行，改模型的请求不等进程起停。
    deps.engine().sync_with_engine(engine)
    return {"ok": True, "default_model": deps.models().default_model(), "engine": engine}


# ── 路径 ────────────────────────────────────────────────
@router.get("/paths")
async def resolved_paths() -> dict:
    """返回解析成绝对路径的数据目录，供设置页展示与打开。"""
    from app.infra import paths

    return {"data_dir": str(paths.data_dir().resolve())}


@router.get("/logs")
async def log_paths() -> dict:
    """返回两个日志文件的绝对路径与大小，方便排查问题时直接定位。"""
    from app.infra.logging_setup import app_log_file, log_file

    def info(p):
        try:
            return {"path": str(p), "size": p.stat().st_size}
        except OSError:
            return {"path": str(p), "size": 0}

    return {"session": info(log_file()), "app": info(app_log_file())}


@router.post("/storage/reveal-data")
async def reveal_data_dir() -> dict:
    """在资源管理器中打开数据目录。"""
    import os

    from app.infra import paths

    folder = paths.data_dir().resolve()
    folder.mkdir(parents=True, exist_ok=True)
    await deps.run_sync(lambda: os.startfile(str(folder)))
    return {"ok": True, "path": str(folder)}


# ── 设置 ────────────────────────────────────────────────
@router.get("/settings")
async def get_settings() -> dict:
    """全量配置（默认值与用户覆盖深合并后的结果）。"""
    return get_config().as_dict()


@router.patch("/settings")
async def patch_settings(inp: schemas.SettingsPatchIn) -> dict:
    """按点路径写入配置，如 {"models.default_model": "ggml-base.bin"}。"""
    cfg = get_config()
    applied: list[str] = []
    for key, value in (inp.patch or {}).items():
        cfg.set(key, value)          # set() 支持点路径，update() 不支持
        applied.append(key)

    # 硬件相关项必须落到已加载的引擎上。千问的 session 建好后会一直复用旧配置，
    # whisper-server 也只在启动时读一次配置。这里清掉旧会话并按新配置重启引擎，
    # 让设置页保存后立刻生效，用户无需重启软件，也无需再点「应用后端」。
    if any(k.startswith("hardware.") for k in applied):
        if deps.transcribe().is_busy():
            return {"ok": True, "applied": applied, "settings": cfg.as_dict(),
                    "notice": "设置已保存。当前有转写任务在运行，任务结束后再保存一次即可生效"}
        from app.infra import process_supervisor as ps
        from app.infra.crispasr_client import configure_gpu, crispasr_client

        await deps.run_sync(lambda: crispasr_client().close_all())
        configure_gpu()
        # 原本在跑的引擎要按新后端重新拉起；没跑的保持不启动，避免占资源。
        # restart 内部有降级链，目标后端不可用会自动退到下一候选。
        if await deps.run_sync(lambda: ps.supervisor().is_running()):
            backend = str(cfg.get("hardware.preferred_backend", "auto")).lower()
            if backend == "auto":
                backend = None
            await deps.run_sync(lambda: ps.supervisor().restart(backend=backend))

    # 直接改配置把默认模型换成另一套引擎时，同样要联动 whisper-server 的起停
    if "models.default_model" in applied:
        deps.engine().sync_with_engine(deps.models().engine_of(deps.models().default_model()))

    return {"ok": True, "applied": applied, "settings": cfg.as_dict()}
