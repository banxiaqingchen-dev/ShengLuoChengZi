"""启动前清场与停止/退出时的端口与进程清理。

三个入口共用同一套判定：

1. 开发态启动：``start-whisper.bat`` → ``start.py`` → ``stop_all(include_dev=True)``
   （先清 7860 / 8080 / 8081 / 8082 / 5173 再启动）
2. 开发态停止：``stop-whisper.bat`` → ``stop.py`` → ``stop_all()``
3. 打包态：``app/desktop.py`` 启动前清场与窗口关闭（点关闭 = 应用退出）→ ``stop_all()``

判定原则（防止误伤别人）：

- 只结束属于本应用的进程，依据是三条之一：可执行文件路径在本应用根内、
  镜像名是本应用的引擎白名单、是本进程的子孙进程；
- 监听本应用端口但拿不到本应用归属证据的，只记录不结束（宁可报告也不误杀）；
- 排除当前进程及其祖先链，避免停止动作把自己杀掉；
- 结束后二次轮询端口与 PID，返回残留明细，由调用方决定是否报错。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

# 本应用自己拉起的引擎类可执行文件（打包后被解到 _MEIxxxx 目录，仍按名字认）
ENGINE_EXES = {
    "whisper-server.exe",
    "whisper-vad.exe",
    "whisper-cli.exe",
    "whisper-bench.exe",
}

# 只在开发态按路径归属结束的运行时（node.exe 是 vite dev）
DEV_RUNTIMES = {"python.exe", "pythonw.exe", "node.exe"}

# 转写过程中会出现的旁支进程，父进程是本应用后端
SIDE_EXES = {"ffmpeg.exe", "ffprobe.exe"}

# 开发态前端 vite dev 端口（frontend/vite.config.ts 的 server.port）
DEV_FRONTEND_PORT = 5173

# 上一次清理干净的时间戳：桌面模式里 desktop 已清过，main 的 finally 不必再扫一遍
_LAST_CLEAN_TS = 0.0


def _touch_cleaned() -> None:
    global _LAST_CLEAN_TS
    _LAST_CLEAN_TS = time.time()


def recently_cleaned(window_sec: float = 30.0) -> bool:
    """刚刚是否已经清干净（同一进程内），用于跳过紧接着的重复全量扫描。"""
    return bool(_LAST_CLEAN_TS) and (time.time() - _LAST_CLEAN_TS) < window_sec


def _run(argv, timeout: float = 10.0) -> str:
    try:
        r = subprocess.run(
            argv, capture_output=True, timeout=timeout, creationflags=_NO_WINDOW,
        )
        out = r.stdout or b""
        for enc in ("utf-8", "gbk"):
            try:
                return out.decode(enc)
            except UnicodeDecodeError:
                continue
        return out.decode("utf-8", "ignore")
    except Exception:
        return ""


def _norm(path) -> str:
    if not path:
        return ""
    try:
        return os.path.normcase(os.path.abspath(str(path).strip().strip('"')))
    except OSError:
        return ""


def _under(path, roots) -> bool:
    p = _norm(path)
    if not p:
        return False
    for root in roots:
        r = _norm(root)
        if not r:
            continue
        if p == r or p.startswith(r.rstrip("\\") + "\\"):
            return True
    return False


def process_table() -> list:
    """进程快照：PID / 父 PID / 镜像名 / 可执行文件路径。"""
    cmd = (
        "$OutputEncoding=[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
        "Get-CimInstance Win32_Process | "
        "Select-Object ProcessId,ParentProcessId,Name,ExecutablePath | "
        "ConvertTo-Json -Compress"
    )
    raw = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd], timeout=25.0).strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except Exception:
        return []
    if isinstance(data, dict):
        data = [data]
    rows = []
    for item in data:
        if not isinstance(item, dict):
            continue
        try:
            pid = int(item.get("ProcessId") or 0)
        except (TypeError, ValueError):
            continue
        if pid <= 0:
            continue
        try:
            ppid = int(item.get("ParentProcessId") or 0)
        except (TypeError, ValueError):
            ppid = 0
        rows.append({
            "pid": pid,
            "ppid": ppid,
            "name": (item.get("Name") or "").strip(),
            "exe": (item.get("ExecutablePath") or "").strip(),
        })
    return rows


def listening_pids() -> dict:
    """端口 -> 监听 PID。只取 LISTENING 行，不碰客户端连接。"""
    out = _run(["netstat", "-ano", "-p", "TCP"])
    mapping = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0].upper() != "TCP":
            continue
        if "LISTEN" not in parts[3].upper():
            continue
        addr = parts[1]
        if ":" not in addr:
            continue
        port = addr.rsplit(":", 1)[1]
        if not port.isdigit() or not parts[4].isdigit():
            continue
        pid = int(parts[4])
        if pid > 0:
            mapping.setdefault(int(port), pid)
    return mapping


def image_listing() -> list:
    """tasklist 全表（镜像名 + PID）。比 CIM 快一个量级，用于低成本预检。"""
    out = _run(["tasklist", "/FO", "CSV", "/NH"])
    rows = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [p.strip('"') for p in line.split('","')]
        if len(parts) < 2:
            continue
        name = parts[0].strip('"').lower()
        if not name:
            continue
        try:
            pid = int(parts[1].strip('"'))
        except ValueError:
            continue
        rows.append({"pid": pid, "name": name})
    return rows


def app_ports(root=None, include_dev=None) -> list:
    """本应用会用的端口：配置里的后端与引擎端口，开发态再加 vite dev 端口。"""
    ports = [7860, 8080, 8081, 8082]
    try:
        cfg_file = Path(root or Path(__file__).resolve().parents[2]) / "config" / "settings.json"
        if cfg_file.exists():
            cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
            server = cfg.get("server") or {}
            for key in ("ui_port", "batch_port", "realtime_port", "llama_port"):
                val = server.get(key)
                if isinstance(val, int) and val > 0:
                    ports.append(val)
    except Exception:
        pass

    frozen = bool(getattr(sys, "frozen", False))
    if include_dev is None:
        include_dev = not frozen
    if include_dev:
        ports.append(DEV_FRONTEND_PORT)

    out = []
    for p in ports:
        if p not in out:
            out.append(p)
    return out


def _ancestors(table, pid: int) -> set:
    parent = {row["pid"]: row["ppid"] for row in table}
    chain = {pid}
    cur = pid
    for _ in range(64):
        nxt = parent.get(cur, 0)
        if not nxt or nxt in chain:
            break
        chain.add(nxt)
        cur = nxt
    return chain


def _descendants(table, pid: int) -> set:
    children = {}
    for row in table:
        children.setdefault(row["ppid"], []).append(row["pid"])
    out = set()
    stack = [pid]
    while stack:
        cur = stack.pop()
        for child in children.get(cur, []):
            if child in out:
                continue
            out.add(child)
            stack.append(child)
    return out


def root_paths(root=None) -> list:
    """本应用的路径归属根：开发态是仓库根，打包态是 exe 所在目录与 _MEIPASS。"""
    roots = []
    if root is not None:
        roots.append(str(root))
    if getattr(sys, "frozen", False):
        roots.append(str(Path(sys.executable).resolve().parent))
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            roots.append(str(meipass))
    else:
        roots.append(str(Path(__file__).resolve().parents[2]))
    out = []
    for r in roots:
        if r and r not in out:
            out.append(r)
    return out


def _kill(pid: int) -> bool:
    out = _run(["taskkill", "/PID", str(pid), "/F", "/T"], timeout=10.0)
    up = out.upper()
    return ("成功" in out) or ("SUCCESS" in up) or ("已终止" in out)


def _alive(pid: int) -> bool:
    out = _run(["tasklist", "/FI", f"PID eq {int(pid)}", "/FO", "CSV", "/NH"], timeout=8.0)
    return str(int(pid)) in out


def stop_all(root=None, ports=None, wait_sec: float = 6.0, self_pid=None,
             include_dev: bool = True, include_engines: bool = True,
             kill_children: bool = True) -> dict:
    """结束本应用的前端、后端与引擎进程，并确认端口释放。

    ``include_dev=True``（默认）是「全停」口径：连开发态 vite dev（5173）与
    仓库根下的 python/node 一起停，给 stop-whisper.bat 用。
    ``include_dev=False`` 是「只清自己」口径：只停引擎、转码旁支与指定端口，
    给后端自身退出用 —— 不能因为后端重启就把别人的前端 dev server 也停掉。
    ``include_engines=False`` 连引擎一起不动：restart_frontend.py 只重启网页
    服务时用，转写引擎不该被顺手端掉。
    ``kill_children=False`` 不动本进程的子孙。退出时要用 True（自己的 WebView2
    子进程必须收掉），**启动前的清场必须用 False**：那时窗口已建好，
    msedgewebview2.exe 已经是本进程的子孙，按子孙清理会把刚起来的浏览器进程
    一起 taskkill /T 掉，主进程随后只看到 "CoreWebView2 ... browser process
    crashed"，界面停在启动页再整片白掉。

    返回 ``{"killed": [...], "skipped": [...], "left_ports": [...], "clean": bool}``，
    进程项形如 ``{"pid": 123, "name": "...", "reason": "port 8080"}``。
    """
    roots = root_paths(root)
    frozen = bool(getattr(sys, "frozen", False))
    me = int(self_pid or os.getpid())
    watch_ports = (list(ports) if ports is not None
                   else app_ports(root, include_dev=include_dev))

    # 打包态快速通道：点关闭时用户就在窗口前等，不该为了查进程树先耗两三秒。
    # 端口没被占、没有引擎/转码镜像、本程序也没多开实例，就没有残留可清。
    if frozen:
        listening = listening_pids()
        busy = [p for p in watch_ports if p in listening]
        rows = image_listing()
        names = {row["name"] for row in rows}
        own_name = Path(sys.executable).name.lower()
        multi_self = sum(1 for row in rows if row["name"] == own_name) > 1
        if not busy and not (names & ENGINE_EXES) and not (names & SIDE_EXES) \
                and not multi_self:
            _touch_cleaned()
            return {"killed": [], "skipped": [], "left_ports": [],
                    "left_pids": [], "ports": watch_ports, "clean": True}

    table = process_table()
    live = {row["pid"]: row for row in table}
    guard = _ancestors(table, me)
    children = _descendants(table, me) if frozen else set()

    targets = {}
    skipped = []

    def add(pid: int, reason: str) -> None:
        if pid in guard or pid <= 0 or pid == me:
            return
        row = live.get(pid) or {}
        targets.setdefault(pid, {
            "pid": pid,
            "name": row.get("name", ""),
            "exe": row.get("exe", ""),
            "reason": reason,
        })

    listen = listening_pids()

    # 归属判定：不能只看进程自己的 exe 路径。venv 的 python.exe 只是个启动器，
    # 真正干活的是它拉起的 base 解释器（在用户目录下的共享 python），只看路径
    # 会把"自己人"判成外人。因此沿父进程链往上找：链上任一环节的可执行文件落在
    # 本应用根内 / 是引擎镜像名，就算本应用。
    parent = {row["pid"]: row["ppid"] for row in table}
    exe_of = {row["pid"]: row.get("exe", "") for row in table}
    name_of = {row["pid"]: (row.get("name") or "").lower() for row in table}

    def owned(pid: int) -> bool:
        if pid in children:
            return True
        # 打包态所有进程的可执行文件都在 exe 同目录，按路径判会把用户另开的
        # 窗口、别的程序的进程也算成自己人。只认自己的子孙与引擎镜像名。
        if frozen:
            return name_of.get(pid) in ENGINE_EXES
        seen = set()
        cur = pid
        for _ in range(8):
            if not cur or cur in seen:
                break
            seen.add(cur)
            if name_of.get(cur) in ENGINE_EXES:
                return True
            if _under(exe_of.get(cur), roots):
                return True
            cur = parent.get(cur, 0)
        return False

    # 1) 监听本应用端口的进程：归属可证才结束
    for port, pid in listen.items():
        if port not in watch_ports:
            continue
        row = live.get(pid) or {}
        if owned(pid):
            add(pid, f"port {port}")
        else:
            skipped.append({"pid": pid, "name": row.get("name", ""),
                            "exe": row.get("exe", ""),
                            "reason": f"port {port} 归属不明，未结束"})

    # 2) 引擎类镜像名（打包态引擎在 _MEIPASS 内，名字本身就是证据）
    if include_engines:
        for row in table:
            name = (row.get("name") or "").lower()
            if name in ENGINE_EXES:
                add(row["pid"], f"engine {name}")

    # 3) 开发态全停口径：本应用的 python / node（后端、vite dev，含 base 解释器子进程）
    # 4) 旁支转码进程：只有清引擎时才一起清，它一定是转写时随引擎拉起的
    for row in table:
        name = (row.get("name") or "").lower()
        if name in SIDE_EXES:
            if include_engines and owned(row["pid"]):
                add(row["pid"], f"side {name}")
        elif name in DEV_RUNTIMES and not frozen and include_dev:
            if owned(row["pid"]):
                add(row["pid"], f"dev runtime {name}")

    # 5) 打包态：本进程的全部子孙（webview、引擎、转码都算）
    #    启动前清场必须关掉这条，否则会把自己刚起来的 WebView2 一起杀掉。
    if kill_children:
        for pid in children:
            add(pid, "child process")

    killed = []
    for pid, info in targets.items():
        if _kill(pid):
            killed.append(info)

    # 二次校验：端口与目标进程都要清空
    deadline = time.time() + max(wait_sec, 0.0)
    left_ports = []
    left_pids = []
    while True:
        listen = listening_pids()
        left_ports = [p for p in watch_ports if p in listen]
        left_pids = [pid for pid in targets if _alive(pid)]
        if (not left_ports and not left_pids) or time.time() >= deadline:
            break
        time.sleep(0.25)

    clean = (not left_ports) and (not left_pids)
    if clean:
        _touch_cleaned()
    return {
        "killed": killed,
        "skipped": skipped,
        "left_ports": left_ports,
        "left_pids": left_pids,
        "ports": watch_ports,
        "clean": clean,
    }


def report(result: dict) -> str:
    """把 stop_all 的结果排成人能读的几行。"""
    lines = []
    for item in result.get("killed", []):
        lines.append(f"  已结束 PID {item['pid']:<7} {item.get('name','')}（{item.get('reason','')}）")
    for item in result.get("skipped", []):
        lines.append(f"  跳过   PID {item['pid']:<7} {item.get('name','')}（{item.get('reason','')}）")
    if not lines:
        lines.append("  没有发现属于本应用的进程或端口占用")
    lines.append("  端口状态：" + "，".join(
        f"{p} {'占用' if p in result.get('left_ports', []) else '已释放'}"
        for p in result.get("ports", [])
    ))
    if result.get("left_pids"):
        lines.append("  仍有进程未结束：" + "，".join(str(p) for p in result["left_pids"]))
    return "\n".join(lines)


def clear_engine_pid_files(root=None) -> list:
    """删掉引擎 PID 文件，避免下次启动按旧 PID 误判「已在运行」。

    启动前与停止后都要清：PID 文件是「上一次运行」的残留证据，
    上一次没退干净时它指向的进程早已不在，留着只会让新实例误判。
    """
    removed = []
    data_dir = Path(root or Path(__file__).resolve().parents[2]) / "data"
    if not data_dir.exists():
        return removed
    for f in data_dir.glob("*.exe.pid"):
        try:
            f.unlink()
            removed.append(f.name)
        except OSError:
            pass
    return removed
