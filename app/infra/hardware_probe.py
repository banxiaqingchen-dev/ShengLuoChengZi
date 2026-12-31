"""硬件探测（infra 层）：枚举已安装后端与设备清单。

只做「读取系统状态」这类有副作用但无状态变更的操作；不启动引擎、不写配置。
所有路径经 paths 解析，所有参数经 config_store 读取，不出现盘符字面量。
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from app.core.hardware_types import BackendStatus, DeviceInfo
from app.infra import paths
from app.infra.config_store import get_config

__all__ = [
    "probe_vulkan_devices",
    "backend_installed",
    "probe_all",
]

# whisper-server --help 输出中设备清单形如：
#   ggml_vulkan: Found 1 Vulkan devices:
#   ggml_vulkan: 0 = AMD Radeon 780M Graphics (...) | uma: 1 | fp16: 1 | ...
# 注意：用 [^|]+ 截到第一个管道符即可（设备名里不含 |）；不要加 $ 锚点，
# 否则在多行帮助文本里只会匹配到末尾那一行，漏掉设备行。
_VK_RE = re.compile(r"ggml_vulkan:\s*(\d+)\s*=\s*([^|]+)")
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# --help 会拉起一次 whisper-server 并初始化 Vulkan，反复探测会让 GPU 周期性
# 瞬时满载。同一进程的硬件清单不会变，缓存起来即可。
_VK_CACHE: dict[str, list[DeviceInfo]] = {}


def _run_help(engine: Path) -> str:
    """跑一次 whisper-server --help 拿 stderr/stdout（含后端设备清单）。"""
    try:
        r = subprocess.run(
            [str(engine), "--help"],
            capture_output=True, text=True, timeout=25,
            creationflags=_NO_WINDOW, encoding="utf-8", errors="ignore",
        )
        return (r.stdout or "") + (r.stderr or "")
    except Exception:  # noqa: BLE001
        return ""


def probe_vulkan_devices(engine: Path | None = None) -> list[DeviceInfo]:
    """枚举 Vulkan 设备清单（来自引擎 --help 的 ggml_vulkan: N = name 行）。"""
    eng = engine or paths.vulkan_engine()
    if not eng.is_file():
        return []
    key = str(eng)
    if key in _VK_CACHE:
        return list(_VK_CACHE[key])
    out = _run_help(eng)
    devices: list[DeviceInfo] = []
    for m in _VK_RE.finditer(out):
        devices.append(DeviceInfo(index=int(m.group(1)), name=m.group(2).strip()))
    _VK_CACHE[key] = devices
    return list(devices)


def backend_installed(backend: str, engine: Path | None = None) -> bool:
    """判断某后端是否可用：引擎文件存在 + （Vulkan 需至少 1 设备）。"""
    if backend == "vulkan":
        eng = engine or paths.vulkan_engine()
        if not eng.is_file():
            return False
        return len(probe_vulkan_devices(eng)) > 0
    if backend == "cpu":
        eng = engine or paths.cpu_engine()
        return eng.is_file()
    if backend == "cuda":
        # 本机不内置 CUDA 运行时；存在 cuda 变体引擎即视为可用
        eng = engine or paths.cuda_engine()
        return eng.is_file()
    return False


def probe_all() -> dict[str, BackendStatus]:
    """探测全部已知后端，返回 name -> BackendStatus。"""
    cfg = get_config()
    pref = str(cfg.get("hardware.preferred_backend", "vulkan")).lower()
    order = ["vulkan", "cpu", "cuda"]
    # 把首选排前面，便于 UI 高亮，但不影响安装性判定
    result: dict[str, BackendStatus] = {}
    for name in order:
        try:
            installed = backend_installed(name)
        except Exception as e:  # noqa: BLE001
            result[name] = BackendStatus(name=name, installed=False, error=repr(e))
            continue
        if name == "vulkan" and installed:
            devs = probe_vulkan_devices()
            result[name] = BackendStatus(name=name, installed=True, devices=devs)
        else:
            result[name] = BackendStatus(name=name, installed=installed)
    # 标记首选（仅用于展示）
    if pref in result:
        result[pref].name = pref
    return result
