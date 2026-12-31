# -*- coding: utf-8 -*-
r"""声落成字 一键启动器。

用法：
  - 双击 start-whisper.bat（内部用 web\venv 的 python 调本脚本）
  - 或 web\venv\Scripts\python.exe start.py

流程：
  1) 启动前清场：把 7860（网页服务）、8080 / 8081 / 8082（引擎与实时端口）、
     5173（前端 dev）上属于本应用的残留进程全部结束，并确认端口释放；
  2) 拉起 whisper-server 引擎（复用 app.infra.process_supervisor，与界面
     「启动服务」同一套逻辑：无黑框、自动选 Vulkan 或 CPU、自动定位模型）；
  3) 拉起网页服务 app.main（FastAPI 托管 frontend/dist 静态资源），就绪后打开浏览器。

本脚本不常驻：网页服务与引擎都是独立子进程，关闭本窗口不会终止它们。
停止请双击 stop-whisper.bat，或在界面里点「停止服务」。
"""
from __future__ import annotations

import sys
import time
import webbrowser

# Windows 控制台的代码页默认是 GBK（936），日志里的符号会在 print 时抛
# UnicodeEncodeError，把启动流程打断在 start_backend()，结果是旧服务已清、
# 新服务从未起来的空页面。两条流都改成 replace，编不出来降级成 ?，绝不阻断。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except Exception:  # noqa: BLE001 老环境没有 reconfigure 就算了
        pass
del _stream

from app.infra import dev_launcher  # noqa: E402
from app.infra import shutdown_cleanup as cleanup  # noqa: E402

ROOT = dev_launcher.repo_root()


def cleanup_existing(ports=None) -> dict:
    """启动前清场：先清端口再启动。

    ``ports`` 缺省是全停口径；传入端口列表时只清这几个端口，连带不动引擎
    与 vite dev server，给 ``--ui-only``（只起界面）用。

    端口清单统一从 shutdown_cleanup.app_ports() 取（7860 / 8080 / 8081 / 8082，
    开发态追加 vite dev 的 5173），判定规则与 stop-whisper.bat 完全一致：
    只结束能证明属于本应用的进程，归属不明的只报告不动手。
    """
    t0 = time.time()
    if ports is None:
        ports = cleanup.app_ports(str(ROOT), include_dev=True)
        print(f"[声落成字] 检查端口 {'、'.join(str(p) for p in ports)}")
        result = cleanup.stop_all(root=str(ROOT), ports=ports, wait_sec=8.0,
                                  include_dev=True)
    else:
        ports = list(ports)
        print(f"[声落成字] 检查端口 {'、'.join(str(p) for p in ports)}（引擎不动）")
        result = cleanup.stop_all(root=str(ROOT), ports=ports, wait_sec=8.0,
                                  include_dev=False, include_engines=False)
    print(cleanup.report(result))
    gone = cleanup.clear_engine_pid_files(str(ROOT))
    if gone:
        print("  已清理引擎 PID 文件：" + "、".join(gone))
    print(f"[声落成字] 清理阶段耗时 {time.time() - t0:.1f}s")
    return result


def start_backend() -> bool:
    """拉起 whisper-server 引擎（复用 ProcessSupervisor）。已运行则跳过。"""
    from app.infra import process_supervisor as ps

    sup = ps.supervisor()
    port = dev_launcher.engine_port(sup)
    if sup.is_running():
        print(f"[声落成字] 引擎已在运行（端口 {port}），跳过。")
        return True
    print("[声落成字] 启动引擎 whisper-server（自动选 Vulkan 或 CPU）")
    try:
        ok = sup.start(wait_sec=120)
    except Exception as e:  # noqa: BLE001
        print(f"[声落成字] 引擎启动失败：{e}")
        return False
    if ok:
        st = sup.status()
        print(f"[声落成字] 引擎就绪（PID={st.get('pid')}，backend={st.get('backend')}）")
    else:
        print("[声落成字] 引擎启动超时，详情见 logs/engine.log；"
              "网页仍会打开，可在界面里手动启动。")
    return ok


def start_frontend() -> str:
    """拉起网页服务，返回可访问地址；失败返回空串。已在运行则不重复拉起。"""
    port = dev_launcher.ui_port()
    if port in cleanup.listening_pids():
        print(f"[声落成字] 网页服务已在运行（端口 {port}），跳过启动。")
        return dev_launcher.web_url(port)
    return dev_launcher.start_web_service(root=str(ROOT), port=port)


def open_browser(url: str) -> bool:
    """用系统默认浏览器打开网页服务地址。"""
    try:
        if webbrowser.open(url, new=2):
            print(f"[声落成字] 已在浏览器中打开：{url}")
            return True
        print(f"[声落成字] 未能自动打开浏览器，请手动访问：{url}")
    except Exception as e:  # noqa: BLE001
        print(f"[声落成字] 打开浏览器失败（{e}），请手动访问：{url}")
    return False


def run_ui_only(no_browser: bool = False) -> int:
    """只启动网页界面，不拉起 whisper-server 引擎。

    与全量启动的差别有两处：只清网页服务这一个端口，引擎与 vite dev 不受影响；
    已有健康的网页服务时直接开浏览器，不再重复拉起（重复拉起会撞 10048）。
    """
    port = dev_launcher.ui_port()
    url = dev_launcher.web_url(port)

    if dev_launcher.wait_health(url, timeout=3.0):
        print(f"[声落成字] 网页服务已在运行：{url}")
        print("[声落成字] 直接打开，不重复启动。")
        if not no_browser:
            open_browser(url)
        return 0

    cleanup_existing(ports=[port])
    started = start_frontend()
    if not started:
        print()
        print("[声落成字] 网页服务未起来，启动未完成。")
        print("[声落成字] 先双击 stop-whisper.bat 清干净，再试一次。")
        return 1
    if not no_browser:
        open_browser(started)
    print()
    print("=" * 50)
    print("  声落成字 网页界面 已就绪")
    print(f"  网页地址：{started}")
    print("  引擎未启动：要转写请在界面里点「启动服务」，或改用 start-whisper.bat。")
    print()
    print("  关闭此窗口不会停止服务。停止请双击 stop-whisper.bat。")
    print("=" * 50)
    print()
    return 0


def main() -> int:
    flags = set(sys.argv[1:])
    ui_only = "--ui-only" in flags
    no_browser = "--no-browser" in flags

    print("=" * 50)
    print("  声落成字 网页界面启动器" if ui_only else "  声落成字 一键启动器")
    print("=" * 50)
    if ui_only:
        return run_ui_only(no_browser=no_browser)

    # 1) 先清端口再启动
    cleanup_existing()

    # 2) 启动引擎：best-effort，失败不阻塞网页服务。
    #    这一阶段任何异常都不能把网页服务拖死：旧服务已经清干净，
    #    一旦这里抛出去，用户只剩一个打不开的地址。
    try:
        start_backend()
    except Exception as e:  # noqa: BLE001
        print(f"[声落成字] 引擎启动阶段异常（{e}），网页服务照常启动。")

    # 3) 启动网页服务
    url = start_frontend()
    if not url:
        print()
        print("[声落成字] 网页服务未起来，启动未完成。")
        return 1

    # 4) 网页服务无论是新起还是本来就在跑，都把页面拉起来（--no-browser 跳过）
    if not no_browser:
        open_browser(url)

    engine = dev_launcher.DEFAULT_ENGINE_PORT
    try:
        from app.infra import process_supervisor as ps

        engine = dev_launcher.engine_port(ps.supervisor())
    except Exception:  # noqa: BLE001
        pass

    print()
    print("=" * 50)
    print("  声落成字 已就绪")
    print(f"  网页地址：{url}")
    print(f"  引擎地址：http://{dev_launcher.HOST}:{engine}")
    print()
    print("  关闭此窗口不会停止服务。停止服务请：")
    print("    ① 在界面里点「停止服务」；或")
    print("    ② 双击 stop-whisper.bat")
    print("=" * 50)
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
