"""性能分档：把 CPU 丛集、显存、内存三路约束折算成并行进程数与线程数。

旧版只看物理核与内存总量，显卡显存完全不参与，导致 2GB 独显和 24GB 独显拿到同一档。
这一版把约束拆开，每一路各算一个上限，取最小值，并把卡在哪一路写进 reason：

    n_vram  ← 显存（独显按专用显存算；核显是 UMA，权重落在系统内存里，单独走算力档）
    n_ram   ← 内存总量减去系统余量、对齐进程占用、每进程运行时开销
    n_eff   ← 有效核数（P 核 + E 核半价 + LP E 核三折），喂数据、做前处理也要核
    n_cap   ← 显存档位对应的算力上限，防止「显存很大但卡很弱」时派出过多进程

分层口径：
- 对称架构（AMD Zen、老 Intel）：物理核全部按 P 核算，有效核数 = 物理核数。
- Intel 混合架构：由 cpu_topology 给出 P / E / LP E 三个数，E 核 0.55 折、LP E 核 0.3 折。
- 纯 CPU 推理：不追并发，追单进程线程吃满有效核数；进程数按有效核数切，最多 3 个。

本模块只做纯计算 + 只读探测，不碰引擎、不写配置。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

from app.i18n import t

from app.infra import cpu_topology as topo

__all__ = ["PerfTier", "detect", "digest", "requirements", "REQUIREMENTS"]

# 系统与其他程序要留的余量。Windows 本身 + 一个浏览器就能吃掉 4GB。
_MEM_RESERVE_GB = 4.0
# 单个对齐进程（forced aligner 0.6B）的常驻内存
_ALIGN_MEM_GB = 1.2
# 每进程的上下文 / KV / 运行时开销
_CTX_MEM_GB = 0.9
# 显卡留给桌面合成的余量
_VRAM_RESERVE_GB = 0.6
# 权重常驻的放大系数：ggml 的 mmap 页、计算缓冲区、KQ mask 都会额外吃一点
_VRAM_FACTOR = 1.12
# 并行进程硬上限
_WORKERS_HARD_MAX = 8
# 对齐进程硬上限
_ALIGN_HARD_MAX = 3
# 默认模型体积（qwen3-asr-1.7b-q8_0 实测 2.33GB），探测不到实际模型时的兜底
_MODEL_FALLBACK_GB = 2.33
# 小模型体积（qwen3-asr-0.6b-q4_k 实测 0.59GB），显存不够时的替代建议
_MODEL_SMALL_GB = 0.59

_ADAPTER_KEY = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"

# 独显关键词。命中即独占，不再看核显关键词（"Intel(R) Arc(TM) A770" 里也有 ARC）。
_DGPU_TOKENS = (
    "NVIDIA", "GEFORCE", "RTX", "GTX", "QUADRO", "TESLA",
    "RADEON RX", "RADEON PRO", "FIREPRO",
    "ARC(TM) A", "ARC(TM) B", "ARC A", "ARC B", "ARC PRO",
)
# 核显关键词。Intel UHD/Iris、AMD 的 Radeon Graphics 系列、Arc 核显都在这里。
_IGPU_TOKENS = (
    "UHD", "IRIS", "ARC(TM) GRAPHICS", "ARC GRAPHICS",
    "RADEON GRAPHICS", "RADEON(TM) GRAPHICS", "VEGA",
    "780M", "760M", "740M", "680M", "660M", "610M", "890M", "880M", "860M",
)

REQUIREMENTS: list[dict] = [
    {
        "item": "系统",
        "minimum": "Windows 10 1809 64 位",
        "recommended": "Windows 11 22H2 及以上",
        "note": "低于 1809 拿不到新版 Vulkan 运行库与 CPU 集信息接口。",
    },
    {
        "item": "处理器",
        "minimum": "4 核 8 线程，支持 AVX2",
        "recommended": "8 核以上：Intel 4P+8E 起，或 AMD 8 核 Zen3+",
        "note": "Intel 12 代起分 P/E/LP E 三种核，按 1 / 0.55 / 0.3 折算有效核：4P+8E 约 8.4，2P+8E+2LP 只有 7.0。AMD 对称架构按物理核算。",
    },
    {
        "item": "内存",
        "minimum": "8 GB",
        "recommended": "16 GB 及以上",
        "note": "0.6B q4 单进程常驻约 1.5 GB；1.7B q8 每进程约 3.3 GB，再并行一个就要 6.6 GB。",
    },
    {
        "item": "显卡",
        "minimum": "不限，纯 CPU 可跑",
        "recommended": "Intel Arc / Iris Xe、AMD 780M 级核显，或 8 GB 独显",
        "note": "核显够用就行，独显按专用显存分档，弱于 UHD 620 的核显不如直接纯 CPU。",
    },
    {
        "item": "核显显存",
        "minimum": "默认分配即可（Intel 128~512 MB / AMD 512 MB~2 GB）",
        "recommended": "不需要进 BIOS 调，保持默认",
        "note": "核显在 Windows 下用共享内存当显存，分配值只是预留上限，驱动按需借用；瓶颈是内存带宽，不是显存大小。",
    },
    {
        "item": "独显显存",
        "minimum": "2 GB（只够 0.6B，单进程）",
        "recommended": "8 GB（1.7B 并 2 进程）；12 GB 以上并 3 进程",
        "note": "按 2 GB→1 进程、4~6 GB→1 进程、8 GB→2、12 GB→3、16~24 GB→4~6 进程分配，每进程按模型 × 1.12 + 0.4 GB 估算。",
    },
    {
        "item": "可用磁盘",
        "minimum": "8 GB",
        "recommended": "20 GB",
        "note": "全部模型约 5.6 GB，引擎与运行库约 1.2 GB，另留任务产物空间。",
    },
    {
        "item": "模型档位",
        "minimum": "0.6B q4_k",
        "recommended": "1.7B q8_0",
        "note": "0.6B 快但长音频错字多；1.7B 是准确率与速度的平衡点。",
    },
    {
        "item": "预期速度",
        "minimum": "RTF 约 0.5~1.0（4 核纯 CPU + 0.6B q4_k模型，估算）",
        "recommended": "RTF 约 0.17（AMD 8 核CPU + AMD 780M 级核显 + 1.7B q8_0模型，估算）",
        "note": "RTF = 处理耗时 / 音频时长，越小越快。",
    },
]


@dataclass
class PerfTier:
    # 兼容旧字段（UI 与 crispasr_client 都在读）
    tier: str = "low"
    label: str = "低"
    physical_cores: int = 0
    logical_cores: int = 0
    mem_total_gb: float = 0.0
    mem_avail_gb: float = 0.0
    gpu_enabled: bool = False
    device: str = ""
    reason: str = ""
    slice_recommended: int = 1
    slice_max: int = 1
    align_recommended: int = 1
    align_max: int = 1
    # 新增：CPU 丛集
    cpu_vendor: str = "unknown"
    cpu_name: str = ""
    cores_p: int = 0
    cores_e: int = 0
    cores_lp: int = 0
    cpu_layout: str = ""
    cpu_source: str = ""
    effective_cores: float = 0.0
    # 新增：显卡与模型
    gpu_kind: str = "none"          # dgpu / igpu / none
    gpu_available: bool = False     # 硬件上有没有可用显卡（与是否启用加速无关）
    hw_gpu_name: str = ""           # 硬件探测到的显卡型号
    vram_gb: float = 0.0
    model_gb: float = 0.0
    # 新增：线程与各路上限
    threads_cpu: int = 0            # 纯 CPU 单进程推理线程
    slice_threads: int = 0          # 并行时的每进程线程
    align_threads: int = 0
    limits: dict = field(default_factory=dict)
    meets: str = "minimum"          # recommended / minimum / below
    advice: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        data = {
            "tier": self.tier,
            "label": self.label,
            "physical_cores": self.physical_cores,
            "logical_cores": self.logical_cores,
            "mem_total_gb": self.mem_total_gb,
            "mem_avail_gb": self.mem_avail_gb,
            "gpu_enabled": self.gpu_enabled,
            "device": self.device,
            "reason": self.reason,
            "slice_recommended": self.slice_recommended,
            "slice_max": self.slice_max,
            "align_recommended": self.align_recommended,
            "align_max": self.align_max,
            "cpu_vendor": self.cpu_vendor,
            "cpu_name": self.cpu_name,
            "cores_p": self.cores_p,
            "cores_e": self.cores_e,
            "cores_lp": self.cores_lp,
            "cpu_layout": self.cpu_layout,
            "cpu_source": self.cpu_source,
            "effective_cores": self.effective_cores,
            "gpu_kind": self.gpu_kind,
            "gpu_available": self.gpu_available,
            "hw_gpu_name": self.hw_gpu_name,
            "vram_gb": self.vram_gb,
            "model_gb": self.model_gb,
            "threads_cpu": self.threads_cpu,
            "slice_threads": self.slice_threads,
            "align_threads": self.align_threads,
            "limits": self.limits,
            "meets": self.meets,
            "advice": self.advice,
            "hardware": self._hardware_rows(),
            "requirements": requirements(),
        }
        return data

    def _hardware_rows(self) -> list[dict]:
        """给设置页「配置要求」卡片直接渲染的本机硬件行。"""
        if self.gpu_kind == "dgpu":
            gpu = (t("{device}（独显 {vram} GB）", device=self.device,
                     vram=f"{self.vram_gb:.1f}") if self.device
                   else t("独显 {vram} GB", vram=f"{self.vram_gb:.1f}"))
        elif self.gpu_kind == "igpu":
            gpu = (t("{device}（核显，共享系统内存）", device=self.device)
                   if self.device else t("核显（共享系统内存）"))
        elif self.gpu_available:
            gpu = t("{device}（当前未启用 GPU 加速）",
                    device=self.hw_gpu_name or t("已检测到显卡"))
        else:
            gpu = t("未检测到可用显卡，纯 CPU 运行")
        return [
            {"item": t("处理器"),
             "value": t("{cpu}（{layout}）", cpu=self.cpu_name,
                        layout=self.cpu_layout)},
            {"item": t("内存"),
             "value": t("总量 {total} GB，当前可用 {avail} GB",
                        total=f"{self.mem_total_gb:.1f}",
                        avail=f"{self.mem_avail_gb:.1f}")},
            {"item": t("显卡"), "value": gpu},
            {"item": t("推理配置"), "value": self._threads_text()},
        ]

    def _threads_text(self) -> str:
        if self.gpu_kind == "none":
            return t("纯 CPU，单进程 {threads} 线程；并行 {procs} 进程 × {each} 线程",
                     threads=self.threads_cpu, procs=self.slice_recommended,
                     each=self.slice_threads)
        return t("GPU 加速，并行 {procs} 进程（每进程 {each} 线程），对齐 {align} 进程",
                 procs=self.slice_recommended, each=self.slice_threads,
                 align=self.align_recommended)


def requirements() -> list[dict]:
    """最低配置 / 推荐配置对照表，前后端共用一份，不各写一套。

    表体以简体原文为 key 存着，出口按当前请求语言翻一遍再给前端。
    """
    return [{"item": t(r["item"]), "minimum": t(r["minimum"]),
             "recommended": t(r["recommended"]), "note": t(r["note"])}
            for r in REQUIREMENTS]


def _memory_gb() -> tuple[float, float]:
    """(物理内存总量, 当前可用)，单位 GB。取不到返回 (0, 0)。"""
    if os.name != "nt":
        return 0.0, 0.0
    try:
        import ctypes

        class _MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        stat = _MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            return 0.0, 0.0
        gb = 1024.0 ** 3
        return round(stat.ullTotalPhys / gb, 1), round(stat.ullAvailPhys / gb, 1)
    except Exception:  # noqa: BLE001
        return 0.0, 0.0


def _adapters() -> list[tuple[str, float]]:
    """枚举显示适配器及其显存（GB）。

    显存从注册表 HardwareInformation.qwMemorySize 取：这是 D3DKMT 上报的总量，
    且是 64 位，不会像 Win32_VideoController.AdapterRAM 那样在 4GB 处溢出。
    核显拿到的是共享总量（通常等于物理内存的一半），不是 BIOS 里分配的 UMA 帧缓冲。
    """
    if os.name != "nt":
        return []
    try:
        import winreg
    except Exception:  # noqa: BLE001
        return []
    out: list[tuple[str, float]] = []
    try:
        root = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _ADAPTER_KEY)
    except Exception:  # noqa: BLE001
        return []
    try:
        idx = 0
        while True:
            try:
                sub = winreg.EnumKey(root, idx)
            except OSError:
                break
            idx += 1
            if len(sub) != 4 or not sub.isdigit():
                continue
            try:
                key = winreg.OpenKey(root, sub)
            except Exception:  # noqa: BLE001
                continue
            try:
                try:
                    desc, _ = winreg.QueryValueEx(key, "DriverDesc")
                except Exception:  # noqa: BLE001
                    desc = ""
                size = 0
                try:
                    mem, _ = winreg.QueryValueEx(key, "HardwareInformation.qwMemorySize")
                    size = int(mem)
                except Exception:  # noqa: BLE001
                    size = 0
                if desc and size > 0:
                    out.append((str(desc).strip(), round(size / (1024.0 ** 3), 1)))
            finally:
                winreg.CloseKey(key)
    finally:
        winreg.CloseKey(root)
    return out


def _gpu_kind(name: str) -> str:
    """按型号名判独显 / 核显。判断不出来时按核显处理（更保守，不会高估显存）。"""
    upper = (name or "").upper()
    if not upper:
        return "none"
    for token in _DGPU_TOKENS:
        if token in upper:
            return "dgpu"
    for token in _IGPU_TOKENS:
        if token in upper:
            return "igpu"
    return "igpu"


def _primary_adapter() -> tuple[str, str, float]:
    """硬件层面挑一张主力显卡：(型号, 类型, 显存)。独显优先，其次核显，都没有返回空。"""
    adapters = _adapters()
    if not adapters:
        return "", "none", 0.0
    best: tuple[str, str, float] | None = None
    rank = {"dgpu": 2, "igpu": 1, "none": 0}
    for desc, gb in adapters:
        kind = _gpu_kind(desc)
        if kind == "none":
            continue
        cand = (desc, kind, gb)
        if best is None:
            best = cand
            continue
        if rank[kind] > rank[best[1]] or (rank[kind] == rank[best[1]] and gb > best[2]):
            best = cand
    return best or ("", "none", 0.0)


def _match_vram(device: str, kind: str) -> float:
    """在注册表适配器里找与 device 对应的显存；找不到就返回 0。"""
    adapters = _adapters()
    if not adapters:
        return 0.0
    key = (device or "").strip().upper()
    if key:
        for desc, gb in adapters:
            d = desc.upper()
            if key and (key in d or d in key):
                return gb
        # 型号名对不上时退化到关键词：核显取最大共享量，独显取最大专用显存
        tokens = [t for t in _DGPU_TOKENS + _IGPU_TOKENS if t in key]
        for token in tokens:
            hits = [gb for desc, gb in adapters if token in desc.upper()]
            if hits:
                return max(hits)
    if kind == "dgpu":
        return max(gb for _, gb in adapters)
    return max(gb for _, gb in adapters) if adapters else 0.0


def _model_gb() -> float:
    """当前默认模型的体积，用来算每进程显存 / 内存。取不到按 1.7B q8 兜底。"""
    try:
        from app.infra import paths
        from app.infra.config_store import get_config

        cfg = get_config()
        cands = []
        for key in ("models.default_crispasr_model", "models.default_model"):
            val = str(cfg.get(key, "") or "").strip()
            if val:
                cands.append(val)
        for name in cands:
            try:
                path = paths.models_dir() / name
            except Exception:  # noqa: BLE001
                continue
            if path.is_file():
                return round(path.stat().st_size / (1024.0 ** 3), 2)
    except Exception:  # noqa: BLE001
        pass
    return _MODEL_FALLBACK_GB


def _vram_cap(vram_gb: float, kind: str) -> int:
    """显存档对应的算力上限。显存越大的卡通常也越快，但这不是线性的，所以分档给。"""
    if kind == "igpu":
        return 4
    if vram_gb < 2.5:
        return 1
    if vram_gb < 4.5:
        return 2
    if vram_gb < 7.0:
        return 3
    if vram_gb < 10.0:
        return 4
    if vram_gb < 14.0:
        return 5
    if vram_gb < 18.0:
        return 6
    if vram_gb < 24.0:
        return 7
    return _WORKERS_HARD_MAX


def _cpu_plan(eff: float, phys: int) -> tuple[int, int]:
    """纯 CPU 时的 (进程数, 每进程线程数)。

    ASR 在 CPU 上是内存带宽密集型，2 个进程各吃一半核通常优于 1 个进程吃满：
    一进程的切片解码与对齐阶段有串行空档，另一进程能填上。
    有效核数超过 12 后再加进程，收益被带宽吃光，所以最多 3 个。
    """
    eff = max(1.0, eff)
    procs = int(min(3, max(1, eff // 4)))
    threads = int(max(2, min(16, round(eff / procs))))
    if phys and threads > phys * 2:      # 超线程上限，别把线程数虚报得离谱
        threads = phys * 2
    return procs, threads


def _tier_of(rec: int, gpu_kind: str, eff: float, vram_ok: bool = False) -> str:
    if gpu_kind != "none":
        if rec >= 3:
            return "high"
        if rec == 2:
            return "mid"
        # 独显只跑得动 1 个进程但显存装得下模型时算中档：4~6 GB 卡跑 1.7B 只有
        # 一个进程，可单进程能吃满 GPU，实际比核显三进程还快，不该判成「低」。
        if gpu_kind == "dgpu" and vram_ok:
            return "mid"
        return "low"
    # 纯 CPU：没有 GPU 那一档的余量，16 核以上并且能并 3 进程才算高，
    # 8~15 有效核是中，再往下是低。机器有核显但用户手动走纯 CPU 时，
    # 档位按纯 CPU 算，达标结论仍按硬件（有核显就算摸到推荐线）。
    if eff >= 16 and rec >= 3:
        return "high"
    return "mid" if rec >= 2 else "low"


def _layout_text(tp) -> str:
    """丛集描述转当前语言。

    cpu_topology 只负责探测，不依赖 i18n；对称架构会把物理核直接拼成
    「8 核 16 线程」这类中文串，所以要到出口这里换成带占位符的词条，
    P / E / LP 丛集串（如 6P+8E）本身不含中文，原样透传。
    """
    raw = tp.layout
    hit = re.fullmatch(r"(\d+) 核 (\d+) 线程", raw)
    if hit:
        return t("{p} 核 {l} 线程", p=hit.group(1), l=hit.group(2))
    if raw == "未识别":
        return t("未识别")
    return raw


def detect(gpu_enabled: bool, device: str = "", model_gb: float = 0.0) -> PerfTier:
    """探测并折算本机分档。纯只读，随时可调。"""
    tp = topo.detect_topology()
    mem_total, mem_avail = _memory_gb()
    phys = tp.physical or topo.physical_cores() or 0
    eff = tp.effective or float(phys or 1)
    model = model_gb if model_gb and model_gb > 0 else _model_gb()

    kind = _gpu_kind(device) if gpu_enabled else "none"
    vram = _match_vram(device, kind) if kind != "none" else 0.0
    # 加速没开也要知道机器上有没有显卡：达标判定看的是硬件能力，不是当前开关。
    hw_gpu_name, hw_kind, hw_vram = _primary_adapter()
    gpu_available = kind != "none" or hw_kind != "none"

    tier = PerfTier(
        physical_cores=phys,
        logical_cores=tp.logical or (os.cpu_count() or 0),
        mem_total_gb=mem_total,
        mem_avail_gb=mem_avail,
        gpu_enabled=bool(gpu_enabled),
        device=device or "",
        cpu_vendor=tp.vendor,
        cpu_name=tp.name,
        cores_p=tp.p,
        cores_e=tp.e,
        cores_lp=tp.lp,
        cpu_layout=_layout_text(tp),
        cpu_source=tp.source,
        effective_cores=round(eff, 1),
        gpu_kind=kind,
        gpu_available=gpu_available,
        hw_gpu_name=(device or hw_gpu_name),
        vram_gb=vram,
        model_gb=round(model, 2),
        threads_cpu=topo.inference_threads(tp),
    )

    per_proc_vram = model * _VRAM_FACTOR + 0.4
    per_proc_ram = model + _CTX_MEM_GB
    ram_room = max(0.0, mem_total - _MEM_RESERVE_GB - _ALIGN_MEM_GB)
    n_ram = int(ram_room // per_proc_ram) if per_proc_ram > 0 else 1
    n_ram = max(1, n_ram)

    if kind == "dgpu":
        usable = max(0.0, vram - _VRAM_RESERVE_GB)
        n_vram = int(usable // per_proc_vram) if per_proc_vram > 0 else 1
        n_vram = max(1, n_vram)
        cap = _vram_cap(vram, kind)
        n_cpu = max(1, int(eff // 2))
        rec = max(1, min(n_vram, n_ram, cap, n_cpu))
        tier.slice_threads = max(2, int(round(eff / max(1, rec))))
        tier.limits = {"vram": n_vram, "ram": n_ram, "cap": cap, "cpu": n_cpu}
        if vram and vram < model * 1.35:
            rec = 1
            tier.advice.append(
                t("显存 {vram} GB 装不下 {model} GB 的模型，换 0.6B q4 模型可少一半占用，或直接走纯 CPU。",
                  vram=f"{vram:.1f}", model=f"{model:.2f}"))
        bottleneck = min(
            ((t("显存"), n_vram), (t("内存"), n_ram), (t("算力档"), cap),
             (t("CPU"), n_cpu)),
            key=lambda kv: kv[1],
        )[0]
        detail = t("显存允许 {vram} 个、内存允许 {ram} 个、算力上限 {cap} 个、"
                   "CPU 允许 {cpu} 个，取 {rec}，卡在{bottleneck}",
                   vram=n_vram, ram=n_ram, cap=cap, cpu=n_cpu, rec=rec,
                   bottleneck=bottleneck)
    elif kind == "igpu":
        # 核显是 UMA：权重落在系统内存里，显存总量不是硬约束，只用来定算力档。
        # 3 个进程是 780M 这一档核显的实测拐点（再多就互相抢带宽），弱核显按有效核数退档。
        if eff < 4:
            n_uma = 1
        elif eff < 8:
            n_uma = 2
        else:
            n_uma = 3
        cap = _vram_cap(vram, kind)
        rec = max(1, min(n_uma, n_ram, cap))
        tier.slice_threads = max(2, int(round(eff / max(1, rec))))
        tier.limits = {"vram": 0, "ram": n_ram, "cap": cap, "cpu": n_uma}
        detail = t("核显共享内存，按有效核数给 {uma} 个、内存允许 {ram} 个，取 {rec}",
                   uma=n_uma, ram=n_ram, rec=rec)
        tier.advice.append(
            t("核显与系统内存共用带宽，BIOS 里调大显存分配不会提高本软件的上限，瓶颈在内存带宽。"))
    else:
        procs, threads = _cpu_plan(eff, phys)
        rec = procs
        tier.slice_threads = threads      # 并行时每进程线程
        cap = min(4, procs + 1)
        tier.limits = {"vram": 0, "ram": n_ram, "cap": cap, "cpu": procs}
        detail = t("纯 CPU，有效核数 {eff}，单进程 {threads} 线程、并行 {procs} 进程",
                   eff=f"{eff:.1f}", threads=threads, procs=procs)
        if eff >= 8 and hw_kind == "none":
            tier.advice.append(t("纯 CPU 下多进程收益有限，有核显的话在硬件卡里开 Vulkan 加速通常明显更快。"))

    tier.slice_recommended = max(1, min(_WORKERS_HARD_MAX, rec))
    tier.slice_max = max(tier.slice_recommended, min(_WORKERS_HARD_MAX, cap))
    # 上限比推荐多留一个，方便用户手动压测；封死在硬上限
    tier.slice_max = min(_WORKERS_HARD_MAX, max(tier.slice_max, tier.slice_recommended))

    if kind == "none":
        tier.align_recommended = 1
        tier.align_max = min(_ALIGN_HARD_MAX, 2 if eff >= 10 else 1)
        tier.align_threads = max(2, int(round(eff / 4)))
    else:
        tier.align_recommended = 2 if eff >= 8 else 1
        tier.align_max = max(tier.align_recommended, min(_ALIGN_HARD_MAX, max(1, int(eff // 4))))
        tier.align_threads = max(2, int(round(eff / max(1, tier.align_recommended))))
        if tier.slice_recommended <= 1:
            tier.align_recommended = min(tier.align_recommended, 1)
    tier.align_recommended = max(0, min(tier.align_max, tier.align_recommended))

    tier.tier = _tier_of(tier.slice_recommended, kind, eff,
                         vram_ok=(kind == "dgpu" and vram >= model * 1.35))
    gpu_short = {"dgpu": t("独显 {vram}GB", vram=f"{vram:.0f}"),
                 "igpu": t("核显"), "none": t("纯 CPU")}[kind]
    name_short = {"high": t("高"), "mid": t("中"), "low": t("低")}[tier.tier]
    tier.label = t("{name}｜{gpu}", name=name_short, gpu=gpu_short)
    tier.reason = t("{gpu} / {layout}：{detail}。", gpu=gpu_short,
                    layout=tier.cpu_layout, detail=detail)

    # 是否达标：这台机器能不能跑、跑得舒不舒服，卡片上必须给个明确结论
    # 按当前模型算实际余量，不只看显卡类型：独显要装得下模型并留有并行余量，
    # 核显看有效核数与内存，纯 CPU 只判最低（内存带宽决定它到不了推荐档）。
    if kind != "none":
        hw_kind_eff, hw_vram_eff = kind, vram
    else:
        hw_kind_eff, hw_vram_eff = hw_kind, hw_vram
    need_one = model * 1.35          # 单进程装下当前模型的最低显存
    dgpu_one = hw_kind_eff == "dgpu" and hw_vram_eff >= need_one
    dgpu_two = hw_kind_eff == "dgpu" and hw_vram_eff >= need_one * 2
    has_gpu = hw_kind_eff == "igpu" or dgpu_two
    if mem_total >= 16 and eff >= 8 and has_gpu:
        tier.meets = "recommended"
    elif mem_total >= 8 and phys >= 2 and (hw_kind_eff != "dgpu" or dgpu_one):
        tier.meets = "minimum"
        if mem_total < 16:
            tier.advice.append(t("内存 {mem} GB 低于推荐的 16 GB，长音频并行时会频繁换页。",
                                 mem=f"{mem_total:.0f}"))
    else:
        tier.meets = "below"
        # 独显显存装不下模型的情况，dgpu 分支已经给过具体建议，这里不再重复。
        if not (hw_kind_eff == "dgpu" and not dgpu_one):
            tier.advice.append(t("未达到最低配置，长音频转写会非常慢，建议先加内存或换机器。"))
    if kind == "none" and hw_kind != "none":
        tier.advice.append(
            t("检测到 {gpu}，但当前走的是纯 CPU；到硬件卡把首选后端切到 Vulkan 可以明显提速。",
              gpu=hw_gpu_name or t("显卡")))
    return tier


def digest(tier: PerfTier) -> str:
    """一行日志摘要。"""
    return (
        f"{tier.label} tier={tier.tier} cpu={tier.cpu_layout}({tier.cpu_source}) "
        f"eff={tier.effective_cores} mem={tier.mem_total_gb}/{tier.mem_avail_gb}GB "
        f"gpu={tier.gpu_kind} vram={tier.vram_gb}GB model={tier.model_gb}GB "
        f"slice={tier.slice_recommended}/{tier.slice_max} align={tier.align_recommended}/{tier.align_max} "
        f"threads={tier.threads_cpu} meets={tier.meets}"
    )
