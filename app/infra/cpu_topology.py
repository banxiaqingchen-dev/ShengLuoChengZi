"""CPU 拓扑探测：把一台机器的核心拆成丛集（P / E / LP E），供分档与线程决策共用。

为什么单开一层：
- 线程数（threads.py）与并行进程数（perf_tier.py）都依赖「这台机器的核心不是同质的」
  这一事实，两处各写一套 ctypes 会走偏。
- ggml 在 Intel 混合架构上把线程扔到 E 核会掉速（单核弱 + 共享内存带宽争抢），
  所以必须知道 P 核有几个，而不是只知道物理核总数。

数据来源：
- CPU 型号：注册表 ProcessorNameString（不开 WMI，不用慢查询）。
- 丛集划分：GetSystemCpuSetInformation 的 EfficiencyClass。Windows 给的是相对能效值，
  数值越高越快；同 (Group, CoreIndex) 的多个逻辑处理器是同一个物理核的超线程，去重后再统计。
  三档 → P / E / LP E；两档 → P / E（LP E 会并进最低档，权重按 E 计）；一档 → 对称架构
  （AMD Zen 全系、老 Intel 都是这种），物理核全部按 P 计。
- 物理核总数：GetLogicalProcessorInformation 数 RelationProcessorCore。

EfficiencyClass 不保证在每一代 Intel 上都分出三档，所以这里的口径是「Windows 怎么分，
就怎么算」，并把来源写进 source 字段，UI 上不编造不存在的丛集。
"""

from __future__ import annotations

import os
from dataclasses import dataclass

__all__ = ["CpuTopology", "detect_topology", "cpu_name", "physical_cores", "inference_threads"]

# 混合架构下把 E 核按半价计入有效算力：E 核单核性能约为 P 核的 0.5~0.6 倍，
# 且 ASR 推理是内存带宽密集型，热调度把线程在 P/E 之间来回搬会吃掉这部分收益。
_E_WEIGHT = 0.55
# LP E 核（Meteor Lake / Arrow Lake-H 的低功耗岛）单核性能只有 P 核的三成左右，
# 且与主计算模块跨 die，延迟更高，计入权重再打折。
_LP_WEIGHT = 0.3
# 单进程推理线程上限。超过 16 线程后 ggml 的同步开销开始吃掉收益。
_THREADS_HARD_MAX = 16


@dataclass
class CpuTopology:
    vendor: str = "unknown"       # Intel / AMD / unknown
    name: str = ""                # ProcessorNameString 原文
    physical: int = 0             # 物理核总数
    logical: int = 0              # 逻辑处理器总数
    p: int = 0                    # 性能核
    e: int = 0                    # 能效核
    lp: int = 0                   # 低功耗能效核
    source: str = "fallback"      # cpuset-3 / cpuset-2 / symmetric / fallback

    @property
    def effective(self) -> float:
        """折算后的有效核数。对称架构下等于物理核数。"""
        if self.p and not (self.e or self.lp):
            return float(self.p)
        return self.p + _E_WEIGHT * self.e + _LP_WEIGHT * self.lp

    @property
    def layout(self) -> str:
        """紧凑的丛集描述，如 6P+8E+2LP / 8 核 16 线程。"""
        if self.e or self.lp:
            parts = []
            if self.p:
                parts.append(f"{self.p}P")
            if self.e:
                parts.append(f"{self.e}E")
            if self.lp:
                parts.append(f"{self.lp}LP")
            return "+".join(parts)
        if self.physical:
            return f"{self.physical} 核 {self.logical} 线程"
        return "未识别"


def cpu_name() -> str:
    """注册表里的处理器型号原文；取不到返回空串。"""
    if os.name != "nt":
        return ""
    try:
        import winreg

        key = winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
        )
        try:
            val, _ = winreg.QueryValueEx(key, "ProcessorNameString")
            return str(val).strip()
        finally:
            winreg.CloseKey(key)
    except Exception:  # noqa: BLE001
        return ""


def physical_cores() -> int:
    """物理核数：数 RelationProcessorCore 条目，不受 SMT 超线程影响。"""
    if os.name != "nt":
        return 0
    try:
        import ctypes
        from ctypes import wintypes

        class _SLPI(ctypes.Structure):
            _fields_ = [
                ("ProcessorMask", ctypes.c_size_t),
                ("Relationship", ctypes.c_int),
                ("Data", ctypes.c_byte * 20),
            ]

        k32 = ctypes.windll.kernel32
        k32.GetLogicalProcessorInformation.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)]
        k32.GetLogicalProcessorInformation.restype = wintypes.BOOL

        size = wintypes.DWORD(0)
        k32.GetLogicalProcessorInformation(None, ctypes.byref(size))
        if not size.value:
            return 0
        buf = ctypes.create_string_buffer(size.value)
        if not k32.GetLogicalProcessorInformation(buf, ctypes.byref(size)):
            return 0

        step = ctypes.sizeof(_SLPI)
        count = 0
        for off in range(0, size.value - step + 1, step):
            item = ctypes.cast(ctypes.byref(buf, off), ctypes.POINTER(_SLPI)).contents
            if item.Relationship == 0:      # RelationProcessorCore
                count += 1
        logical = os.cpu_count() or 1
        return count if 0 < count <= logical else 0
    except Exception:  # noqa: BLE001
        return 0


def _read_cpusets() -> list[tuple[int, int, int]]:
    """返回 [(Group, CoreIndex, EfficiencyClass)]，每个物理核一条。

    GetSystemCpuSetInformation 返回的是变长结构数组，必须按每条的 Size 字段步进，
    不能按 sizeof 均摊（winnt.h 明确要求用 Size 走）。结构里只读我们需要的三个字段，
    尾部新版本新增的字段不影响解析。
    """
    import ctypes
    from ctypes import wintypes

    class _CPU_SET(ctypes.Structure):
        _fields_ = [
            ("Id", wintypes.DWORD),
            ("Group", wintypes.WORD),
            ("LogicalProcessorIndex", ctypes.c_ubyte),
            ("CoreIndex", ctypes.c_ubyte),
            ("LastLevelCacheIndex", ctypes.c_ubyte),
            ("NumaNodeIndex", ctypes.c_ubyte),
            ("EfficiencyClass", ctypes.c_ubyte),
            ("AllFlags", ctypes.c_ubyte),
            ("Reserved", wintypes.DWORD),
            ("AllocationTag", ctypes.c_ulonglong),
        ]

    class _INFO(ctypes.Structure):
        _fields_ = [
            ("Size", wintypes.DWORD),
            ("Type", wintypes.DWORD),
            ("CpuSet", _CPU_SET),
        ]

    k32 = ctypes.windll.kernel32
    k32.GetSystemCpuSetInformation.argtypes = [
        ctypes.c_void_p, wintypes.ULONG, ctypes.POINTER(wintypes.ULONG),
        wintypes.HANDLE, wintypes.ULONG,
    ]
    k32.GetSystemCpuSetInformation.restype = wintypes.BOOL

    need = wintypes.ULONG(0)
    k32.GetSystemCpuSetInformation(None, 0, ctypes.byref(need), None, 0)
    if not need.value:
        return []
    buf = ctypes.create_string_buffer(need.value)
    if not k32.GetSystemCpuSetInformation(ctypes.byref(buf), need.value,
                                          ctypes.byref(need), None, 0):
        return []

    out: dict[tuple[int, int], int] = {}
    off = 0
    total = need.value
    while off + 8 <= total:
        size = int.from_bytes(buf.raw[off:off + 4], "little")
        typ = int.from_bytes(buf.raw[off + 4:off + 8], "little")
        if size < 8:
            break
        if typ == 0 and off + 20 <= total:      # CpuSet 条目
            grp = int.from_bytes(buf.raw[off + 12:off + 14], "little")
            core = buf.raw[off + 15]
            eff = buf.raw[off + 18]
            out[(grp, core)] = eff
        off += size
    return [(g, c, e) for (g, c), e in out.items()]


def detect_topology() -> CpuTopology:
    """探测 CPU 丛集结构。任何一步失败都退回到「物理核全部算 P 核」的保守口径。"""
    name = cpu_name()
    logical = os.cpu_count() or 0
    physical = physical_cores() or max(1, logical // 2)
    upper = name.upper()
    if "INTEL" in upper:
        vendor = "Intel"
    elif "AMD" in upper:
        vendor = "AMD"
    elif name:
        vendor = "other"
    else:
        vendor = "unknown"

    topo = CpuTopology(vendor=vendor, name=name or f"{logical} 逻辑处理器",
                       physical=physical, logical=logical)
    if os.name != "nt":
        topo.p = physical
        topo.source = "symmetric"
        return topo

    try:
        sets = _read_cpusets()
    except Exception:  # noqa: BLE001
        sets = []

    classes = [c for _, _, c in sets]
    if not classes:
        topo.p = physical
        topo.source = "fallback"
        return topo

    levels = sorted(set(classes), reverse=True)      # 高 → 低 = 快 → 省电
    if len(levels) >= 3:
        top = levels[0]
        mid = levels[1]
        low = levels[2]
        topo.p = sum(1 for c in classes if c == top)
        topo.e = sum(1 for c in classes if c == mid)
        topo.lp = sum(1 for c in classes if c == low)
        topo.source = "cpuset-3"
    elif len(levels) == 2:
        top, low = levels
        topo.p = sum(1 for c in classes if c == top)
        topo.e = sum(1 for c in classes if c == low)
        topo.source = "cpuset-2"
    else:
        topo.p = physical
        topo.source = "symmetric"

    # 统计出来的丛集总数必须与物理核数对得上，否则说明解析错位，宁可按对称架构处理
    counted = topo.p + topo.e + topo.lp
    if counted != physical:
        topo.p, topo.e, topo.lp = physical, 0, 0
        topo.source = "fallback"
    return topo


def inference_threads(topo: CpuTopology | None = None) -> int:
    """单进程推理线程数：把有效核数取整，卡在 2~16。

    不用逻辑核数：ggml 超过物理核数后只有内存带宽争抢，实测都是掉速。
    混合架构上只把 E 核算半价，等价于「尽量不把线程铺到 E 核」。
    """
    t = topo or detect_topology()
    n = int(round(t.effective))
    if n <= 0:
        n = t.physical or 4
    return max(2, min(_THREADS_HARD_MAX, n))
