"""进程内运行时状态（不落盘）。

快照需要如实反映「当前这一次推理跑在什么硬件上」。这个信息既不在配置文件
里，也不属于某个 Job 的持久字段，用进程内共享状态最合适。infra 层，
services 与 api 都可读写，不产生循环导入。
"""
from __future__ import annotations

import os
import threading

from app.infra.threads import physical_cores

_lock = threading.Lock()
_DEVICE: dict = {"kind": "", "cores": 0, "threads": 0, "backend": ""}


def set_device(kind: str, backend: str = "") -> None:
    """记录当前推理设备。

    cores 是物理核心数，threads 是逻辑线程数，即这台机器投入推理的
    8 核 16 线程。任一项取不到时为 0，界面只显示另一项。
    """
    with _lock:
        _DEVICE.update(kind=kind, cores=physical_cores(),
                       threads=os.cpu_count() or 0, backend=backend)


def clear_device() -> None:
    """任务结束后清空，避免界面停留在上一次的硬件标识。"""
    with _lock:
        _DEVICE.update(kind="", backend="")


def get_device() -> dict:
    with _lock:
        return dict(_DEVICE)
