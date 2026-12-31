"""临时诊断：连续多片转写，观察片间显存/耗时是否累积。

验证「3 小时长音频分 18 片后，峰值显存是否会随片数增长」。
不参与打包。
"""
import ctypes
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np

from app.infra import paths
from app.infra.crispasr_client import crispasr_client


class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_ulong),
        ("PageFaultCount", ctypes.c_ulong),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def rss_mb() -> float:
    """当前进程工作集（MB）。psapi 调用需先声明 argtypes，否则 64 位下返回 0。"""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    psapi.GetProcessMemoryInfo.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(PROCESS_MEMORY_COUNTERS), ctypes.c_ulong]
    psapi.GetProcessMemoryInfo.restype = ctypes.c_bool
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p

    pmc = PROCESS_MEMORY_COUNTERS()
    pmc.cb = ctypes.sizeof(pmc)
    ok = psapi.GetProcessMemoryInfo(
        kernel32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb)
    return pmc.WorkingSetSize / 1024 / 1024 if ok else -1.0


def build_pcm(seconds: int, sr: int = 16000) -> np.ndarray:
    t = np.arange(sr * seconds) / sr
    tone = 0.25 * np.sin(2 * np.pi * 220 * t)
    gated = np.where((t % 1.0) < 0.75, tone, 0.0)
    return gated.astype(np.float32)


def main() -> int:
    slices = int(sys.argv[1]) if len(sys.argv) > 1 else 5
    seg_sec = 600
    sr = 16000

    models = sorted(paths.models_dir().glob("qwen3-asr-1.7b*.gguf"))
    if not models:
        print("未找到 1.7B 模型")
        return 1
    name = models[0].name

    cli = crispasr_client()
    sess = cli._session(name)
    pcm = build_pcm(seg_sec, sr)

    print(f"模型 {name}，每片 {seg_sec}s，连续 {slices} 片")
    print(f"{'片':>3} {'耗时s':>7} {'RTF':>6} {'RSS MB':>8}")

    base = None
    for i in range(slices):
        t0 = time.perf_counter()
        sess.transcribe(pcm, sample_rate=sr, language=None)
        dt = time.perf_counter() - t0
        mem = rss_mb()
        if base is None:
            base = mem
        print(f"{i + 1:>3} {dt:>7.2f} {dt / seg_sec:>6.3f} {mem:>8.0f}"
              f"  (+{mem - base:.0f})")
        del pcm
        pcm = build_pcm(seg_sec, sr)  # 模拟下一片读入新数组

    cli.close_all()
    print("完成。RSS 不随片数线性上涨即说明单片内存已回收。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
