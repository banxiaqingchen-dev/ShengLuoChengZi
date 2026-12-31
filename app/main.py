"""应用入口。

两种模式：
- `python -m app.main`            默认 FastAPI + 浏览器（开发态便利）
- `python -m app.main --dev`      同上，但开自动重载（配合前端 5173 热更新）
- `python -m app.main --desktop`  桌面窗（pywebview，支持原生文件选择）

引擎（whisper-server）不在这里拉起：由界面按钮或 start.py 负责，
避免引擎缺失时连界面都打不开。

P5 已移除旧 Gradio 界面（app/ui），--ui 参数不复存在。
"""

from __future__ import annotations

import argparse
import multiprocessing
import os
import sys
from pathlib import Path

# 允许直接 `python app/main.py` 运行（开发态便利，打包态由 __main__ 引导）
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _early_boot_splash() -> bool:
    """在 app 内部模块 import 之前先把启动窗亮出来。

    双击 exe 到主窗口可见之间，原本是一段完全漆黑的等待。把品牌小窗放在
    这里，就省掉了 `app.infra` 那几个模块的 import 时间（打包态冷启动时
    这点时间并不算小）。窗口由 `app.desktop._close_splash` 在主窗可见后关掉。

    只在打包态的桌面模式弹；开发态要显式设 SHENGLUO_BOOT_SPLASH=1 才弹。
    """
    try:
        raw = sys.argv[1:]
        if raw and "--desktop" not in raw:
            return False                      # 浏览器模式：用户预期去浏览器看
        if "--dev" in raw:
            return False
        if not getattr(sys, "frozen", False) and os.environ.get(
                "SHENGLUO_BOOT_SPLASH") != "1":
            return False
        from app.infra import boot_splash

        return boot_splash.show(watchdog_sec=40.0)
    except Exception:  # noqa: BLE001 启动窗只是锦上添花，失败不能影响启动
        return False


_BOOT_SPLASH_SHOWN = _early_boot_splash()


def _ensure_standard_streams() -> None:
    """无控制台打包态下 sys.stdout/stderr 为 None。

    PyInstaller 的 --windowed 模式不创建控制台，此时 print 和
    logging.StreamHandler 都会因拿到 None 抛异常。这里兜底成 devnull，
    真正的运行日志由 logging 的 FileHandler 写进 logs/app.log。
    """
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def _install_excepthook() -> None:
    """无控制台时异常无处显示。改为写日志并弹系统消息框，避免双击后无声无息。
    """
    import logging

    def _hook(exc_type, exc, tb):
        logging.getLogger("app").exception("未捕获异常", exc_info=(exc_type, exc, tb))
        if sys.stderr is not None and sys.stderr.name != os.devnull:
            return  # 有控制台时交给默认处理，保持开发态可见
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(
                None, f"{exc_type.__name__}: {exc}", "声落成字 启动失败", 0x10)
        except Exception:  # noqa: BLE001
            pass

    sys.excepthook = _hook

from app import __version__                              # noqa: E402
from app.infra import paths                              # noqa: E402
from app.infra.config_store import get_config            # noqa: E402
from app.infra.logging_setup import (                     # noqa: E402
    get_logger, session_end, session_start, setup_logging,
)


def _serve_api(host: str, port: int, dev: bool, open_browser: bool = True) -> int:
    """启动 FastAPI（uvicorn）。dev 模式额外开自动重载。"""
    import threading
    import webbrowser

    import uvicorn

    if open_browser and not dev:
        # 延迟打开，避免在服务就绪前访问到空白页
        threading.Timer(1.2, lambda: webbrowser.open(f"http://{host}:{port}")).start()

    if dev:
        uvicorn.run("app.api.server:app", host=host, port=port,
                    reload=True, reload_dirs=[str(paths.app_root() / "app")],
                    log_level="info", log_config=None)
    else:
        from app.api.server import app as fastapi_app
        uvicorn.run(fastapi_app, host=host, port=port,
                    log_level="info", log_config=None)
    return 0


def main(argv: list[str] | None = None) -> int:
    # 片级并行在 Windows 上靠 spawn 起子进程。打包成 exe 后没有这句，
    # 子进程会重新执行一遍引导逻辑，等于把主界面再开一个出来。
    multiprocessing.freeze_support()
    _ensure_standard_streams()
    _install_excepthook()

    # 启动窗在模块加载时就尝试过了（见 _early_boot_splash），这里只取结果。
    # 它要抢在解析参数、读配置、建 WebView2 之前，那几段加起来一秒多，
    # 期间屏幕上什么都不动，用户会以为没点开。
    boot_splash_shown = _BOOT_SPLASH_SHOWN

    if argv is None:
        argv = sys.argv[1:]
    # 打包后双击 exe 时没有参数，按桌面窗启动：用户要的是原生应用窗口，
    # 不该再去开一个浏览器标签，那种模式还会和已经开着的后端抢 7860。
    if not argv and getattr(sys, "frozen", False):
        argv = ["--desktop"]
    parser = argparse.ArgumentParser(description="声落成字")
    parser.add_argument("--dev", action="store_true",
                        help="开发模式（自动重载，配合前端 npm run dev）")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--no-browser", action="store_true",
                        help="启动后不自动打开浏览器")
    parser.add_argument("--desktop", action="store_true",
                        help="桌面窗模式（pywebview，支持原生文件选择）")
    args = parser.parse_args(argv)

    paths.ensure_dirs()
    cfg = get_config()                    # load 时会把路径覆盖推给 paths
    setup_logging(level=cfg.get("logging.level", "INFO"))

    host = args.host or cfg.get("server.host", "127.0.0.1")
    port = args.port or int(cfg.get("server.ui_port", 7860))
    mode = "dev 重载" if args.dev else ("桌面窗" if args.desktop else "浏览器")
    session_start(__version__, mode, host, port, {
        "backend": cfg.get("hardware.preferred_backend", "auto"),
        "gpu_mode": cfg.get("hardware.crispasr_gpu_mode", "auto"),
        "threads": cfg.get("hardware.threads", 0),
        "slice_workers": cfg.get("hardware.crispasr_workers", "auto"),
        "engine": cfg.get("models.default_model", ""),
        "log_level": cfg.get("logging.level", "INFO"),
    })
    get_logger(__name__).info("日志已就绪，模式 %s", mode)

    reason = "正常退出"
    try:
        if args.desktop:
            # 桌面窗：独立窗口 + 原生文件对话框，窗口关闭即退出
            from app.desktop import run as run_desktop

            print(f"声落成字 v{__version__}  桌面模式")
            return run_desktop(host=host, preferred_port=port)

        print(f"声落成字 v{__version__}  →  http://{host}:{port}")
        if args.dev:
            print("开发模式：后端已开自动重载，前端请另开终端执行 npm run dev（5173）")
        return _serve_api(host, port, args.dev, open_browser=not args.no_browser)
    except KeyboardInterrupt:
        reason = "用户中断"
        return 130
    except SystemExit as e:
        reason = f"SystemExit({e.code})"
        raise
    except BaseException as e:  # noqa: BLE001 兜底，保证异常退出也留痕
        get_logger(__name__).exception("启动/运行失败：%s", e)
        reason = f"异常退出：{type(e).__name__}: {e}"
        raise
    finally:
        # 兜底：异常退出、交给已有实例、或主窗根本没起来时，都别留个孤儿启动窗
        if boot_splash_shown:
            try:
                from app.infra import boot_splash

                boot_splash.close()
            except Exception:  # noqa: BLE001
                pass
        session_end(reason)
        # 退出时只清自己这摊（引擎、转码旁支、后端端口）：开发态的 vite dev
        # 是用户另开的终端，后端退出不该顺手把人家停掉，那种场景走 stop-whisper.bat。
        try:
            from app.infra import shutdown_cleanup

            # 桌面模式里 desktop.run 的 finally 已经清过一遍，别让进程再多活几秒。
            # 另外「已交给已有实例」的那次启动什么都没起，去查端口只会看见
            # 前一个实例正常占着的 7860，然后误报一条残留。
            skip = False
            try:
                from app import desktop as _desk

                skip = _desk.handed_off()
            except Exception:  # noqa: BLE001
                skip = False
            if skip or shutdown_cleanup.recently_cleaned():
                result = {"clean": True, "left_ports": [], "left_pids": []}
            else:
                result = shutdown_cleanup.stop_all(include_dev=False, wait_sec=4.0)
            if not result.get("clean"):
                get_logger(__name__).warning(
                    "退出后仍有残留：端口 %s，进程 %s",
                    result.get("left_ports"), result.get("left_pids"))
        except Exception:  # noqa: BLE001 清理失败不能影响正常退出
            get_logger(__name__).exception("退出清理异常")


if __name__ == "__main__":
    raise SystemExit(main())
