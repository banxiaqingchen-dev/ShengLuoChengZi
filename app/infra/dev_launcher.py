# -*- coding: utf-8 -*-
"""开发态拉起网页服务的公共动作。

start.py（一键启动）与 restart_frontend.py（只重启网页服务）共用这里的
端口读取、子进程拉起与健康检查，避免两处各写一份再各自跑偏。
打包态不走这里：打包后由 app/desktop.py 用 uvicorn 内嵌启动，没有子进程。
"""
from __future__ import annotations

import os
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

HOST = "127.0.0.1"
DEFAULT_UI_PORT = 7860
DEFAULT_ENGINE_PORT = 8080

_NEW_CONSOLE = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)

# 本地回环探测必须绕过系统代理：Windows 的 ProxyServer 一旦生效，urllib 会把
# 127.0.0.1 的请求也交给代理，代理返回 404 就变成「启动超时」误判。
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def repo_root() -> Path:
    """仓库根目录（app/infra/ 往上两级）。"""
    return Path(__file__).resolve().parents[2]


def ui_port() -> int:
    """网页服务端口：配置 server.ui_port，缺省 7860（与 app.main 同一来源）。"""
    try:
        from app.infra.config_store import get_config

        port = int(get_config().get("server.ui_port", DEFAULT_UI_PORT))
        if 0 < port < 65536:
            return port
    except Exception:  # noqa: BLE001 配置读不出来就按默认端口走
        pass
    return DEFAULT_UI_PORT


def engine_port(sup=None) -> int:
    """引擎端口：优先问 supervisor，问不到按 8080。"""
    try:
        if sup is not None:
            port = int(sup.port)
            if 0 < port < 65536:
                return port
    except Exception:  # noqa: BLE001
        pass
    return DEFAULT_ENGINE_PORT


def web_url(port: int | None = None) -> str:
    return f"http://{HOST}:{port or ui_port()}"


def wait_health(url: str, timeout: float = 60.0, interval: float = 1.0) -> bool:
    """等网页服务健康检查通过，避免把浏览器开到一个还没起来的地址。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with _LOCAL_OPENER.open(url, timeout=3) as resp:
                if resp.status == 200:
                    return True
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(interval)
    return False


def python_exe(root=None) -> str:
    return os.path.join(str(root or repo_root()), "web", "venv", "Scripts", "python.exe")


def main_py(root=None) -> str:
    return os.path.join(str(root or repo_root()), "app", "main.py")


def backend_log_path(root=None, port: int | None = None) -> str:
    """后端日志落点：data/logs/ui_<端口>_<日期>.log，按天一个文件。"""
    log_dir = Path(str(root or repo_root())) / "data" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    return str(log_dir / f"ui_{port or ui_port()}_{time.strftime('%Y%m%d')}.log")


def start_web_service(root=None, port: int | None = None, timeout: float = 60.0) -> str:
    """拉起 app.main --no-browser 并等健康检查，返回访问地址；失败返回空串。

    浏览器统一由调用方（start.py）在就绪后打开，这里只传 --no-browser。
    """
    root = str(root or repo_root())
    port = port or ui_port()
    url = web_url(port)

    exe, entry = python_exe(root), main_py(root)
    if not os.path.isfile(exe):
        print(f"[声落成字] 错误：找不到 {exe}")
        return ""
    if not os.path.isfile(entry):
        print(f"[声落成字] 错误：找不到 {entry}")
        return ""

    print(f"[声落成字] 启动网页服务（端口 {port}）")
    # 日志由本进程打开文件后交给子进程：子进程拿到的是文件句柄，不是管道。
    # 别改成 stdout=PIPE，也别在外面手写 Start-Process -RedirectStandardOutput /
    # -RedirectStandardError：那样派生进程会继承调用方的管道写端，外层永远等不到
    # EOF，命令本身 2 秒就跑完了，调用方却要挂满 600 秒超时。
    log_path = backend_log_path(root, port)
    log_file = open(log_path, "ab", buffering=0)
    log_file.write(
        f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} 启动 端口 {port} =====\n".encode("utf-8")
    )
    print(f"[声落成字] 后端日志：{log_path}")
    try:
        subprocess.Popen(
            [exe, entry, "--no-browser", "--host", HOST, "--port", str(port)],
            env=os.environ.copy(), cwd=root, creationflags=_NEW_CONSOLE,
            stdin=subprocess.DEVNULL, stdout=log_file, stderr=subprocess.STDOUT,
        )
    finally:
        log_file.close()  # 子进程已持有自己的副本，父进程这份必须关掉
    if wait_health(f"{url}/api/health", timeout=timeout):
        return url
    print("[声落成字] 网页服务启动超时，请检查 logs 下的后端日志。")
    return ""
