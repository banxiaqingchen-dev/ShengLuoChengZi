"""临时基准：测千问 ASR 在不同模型 / 硬件下的 RTF。

比跑完整视频快得多：喂一段合成音频，只测推理本身。
用于验证「显存调大后 GPU 是否真正吃下模型」，不参与打包。
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np

from app.infra import paths
from app.infra.crispasr_client import crispasr_client


def build_pcm(seconds: int = 120) -> np.ndarray:
    """合成带停顿的语音状信号。不追求可识别，只看推理耗时。"""
    sr = 16000
    t = np.arange(sr * seconds) / sr
    tone = 0.25 * np.sin(2 * np.pi * 220 * t)
    gated = np.where((t % 1.0) < 0.75, tone, 0.0)
    return gated.astype(np.float32)


def main() -> int:
    seconds = int(sys.argv[1]) if len(sys.argv) > 1 else 120
    with_aligner = "--with-aligner" in sys.argv
    pcm = build_pcm(seconds)
    sr = 16000

    models = [p.name for p in sorted(paths.models_dir().glob("qwen3-asr-*.gguf"))]
    if not models:
        print("未找到千问 ASR 模型")
        return 1

    cli = crispasr_client()
    aligner = ""
    if with_aligner:
        import crispasr

        aligns = sorted(paths.models_dir().glob("*forced-aligner*.gguf"))
        if aligns:
            aligner = str(aligns[0])
            print(f"含对齐器：{aligns[0].name}（模拟实际转写时的双模型驻留）")

    for name in models:
        size_mb = (paths.models_dir() / name).stat().st_size / 1024 / 1024
        try:
            sess = cli._session(name)  # 复用内部加载逻辑，含 GPU 决策
        except Exception as e:  # noqa: BLE001
            print(f"  {name}: 加载失败 {type(e).__name__}: {str(e)[:100]}")
            continue

        # 预热一次，把模型加载、显存分配的开销排除在计时之外
        try:
            sess.transcribe(pcm[: sr * 5], sample_rate=sr, language=None)
        except Exception as e:  # noqa: BLE001
            print(f"  {name}: 预热失败 {str(e)[:100]}")
            continue

        # 关键：同时把对齐器加载进显存，复现真实转写时的共存压力
        if aligner:
            try:
                crispasr.align_words(aligner, " ".join("测 试 对 齐" * 4),
                                     pcm[: sr * 5], n_threads=8)
            except Exception as e:  # noqa: BLE001
                print(f"  对齐器预热失败（忽略）：{str(e)[:80]}")

        t0 = time.perf_counter()
        try:
            segs = sess.transcribe(pcm, sample_rate=sr, language=None)
        except Exception as e:  # noqa: BLE001
            print(f"  {name}: 推理失败 {str(e)[:100]}")
            continue
        dt = time.perf_counter() - t0
        n_seg = len(segs or [])
        print(f"  {name:<36} {size_mb:6.0f} MB  {dt:6.2f}s  "
              f"RTF {dt / seconds:.3f}  段落 {n_seg}")

    cli.close_all()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
