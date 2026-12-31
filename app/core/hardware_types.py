"""硬件相关的纯数据类型（core 层，无副作用、不 import gradio/infra）。

仅承载「硬件探测结果 / 后端状态 / 降级报告」的数据结构，供 services 组装、
ui 只读消费。所有探测动作（shell-out）放在 infra/hardware_probe.py。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

# 后端优先级由高到低（用于自动选择）
BACKEND_ORDER = ("vulkan", "cpu", "cuda")


@dataclass(frozen=True)
class DeviceInfo:
    """单个计算设备。"""

    index: int
    name: str


@dataclass
class BackendStatus:
    """某后端的可用状态。"""

    name: str
    installed: bool = False
    devices: list = field(default_factory=list)  # list[DeviceInfo]
    error: str = ""

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "installed": self.installed,
            "device_count": len(self.devices),
            "devices": [{"index": d.index, "name": d.name} for d in self.devices],
            "error": self.error,
        }


@dataclass
class HardwareReport:
    """一次完整硬件探测的快照。"""

    backends: dict = field(default_factory=dict)  # name -> BackendStatus
    selected: str = ""
    degrade_reason: str = ""

    def as_dict(self) -> dict:
        return {
            "backends": {k: v.as_dict() for k, v in self.backends.items()},
            "selected": self.selected,
            "degrade_reason": self.degrade_reason,
        }


@dataclass
class MicroBenchResult:
    """微基准结果（实时因子 RTF：推理耗时 / 音频时长，越小越快）。"""

    backend: str
    audio_sec: float = 0.0
    infer_sec: float = 0.0
    rtf: float = 0.0
    error: str = ""

    def as_dict(self) -> dict:
        return {
            "backend": self.backend,
            "audio_sec": round(self.audio_sec, 2),
            "infer_sec": round(self.infer_sec, 2),
            "rtf": round(self.rtf, 3),
            "error": self.error,
        }
