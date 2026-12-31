"""临时基准：对比强制对齐在 CPU / Vulkan 下的耗时。

只用于诊断「千问 CPU 与 GPU 速度相近」的成因，不参与打包。
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np

import crispasr
from app.infra import paths
from app.infra.threads import resolve_threads


def build_pcm(seconds: int = 30) -> np.ndarray:
    sr = 16000
    t = np.arange(sr * seconds) / sr
    wave_ = 0.3 * np.sin(2 * np.pi * 180 * t)
    gated = np.where((t % 1.0) < 0.7, wave_, 0.0)  # 留出停顿，便于对齐
    return gated.astype(np.float32)


def main() -> int:
    models = sorted(paths.models_dir().glob("*forced-aligner*.gguf"))
    print("对齐模型:", [m.name for m in models])
    if not models:
        print("未找到对齐模型，无法测试")
        return 1

    pcm = build_pcm(30)
    text = " ".join("测试对齐性能需要一段足够长的文字用来观察耗时差异" * 3)
    n = resolve_threads()
    print(f"线程数 {n}，音频 30s，文本 {len(text)} 字")

    for mode in ("cpu", "gpu"):
        crispasr.set_gpu_backend("vulkan" if mode == "gpu" else "")
        try:
            crispasr.free_aligner_cache()
        except Exception:
            pass
        best = None
        for attempt in range(2):  # 第一次含模型加载，取第二次的稳态值
            t0 = time.perf_counter()
            try:
                words = crispasr.align_words(str(models[0]), text, pcm, n_threads=n)
                dt = time.perf_counter() - t0
                best = (dt, len(words))
            except Exception as e:  # noqa: BLE001
                print(f"  {mode}: 失败 {type(e).__name__}: {str(e)[:120]}")
                best = None
                break
        if best:
            print(f"  {mode:>3} -> 稳态 {best[0]:.2f}s，{best[1]} 词元")

    crispasr.set_gpu_backend("")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
