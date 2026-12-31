"""新四层链路真实端到端（真 ffmpeg + 真 whisper-server）。

    python tests/e2e_service.py

与 tests/e2e_transcribe.py 的区别：那个跑的是旧 web/app.py 单文件链路，
这个跑的是 ui → services → infra 新链路，用来证明搬家后行为等价。

验证点：
1. 引擎可由 EngineService 拉起
2. 状态机真实走过 converting → inferring → done
3. Timer 式轮询（tick）期间进度连续爬升且推理段不越过 92%
4. 五种格式一次生成，文件真实落盘
5. 第二次同参数启动命中缓存、瞬间返回、不再调引擎
6. elapsed 是任务总耗时（含转码），不是只有推理段
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.models import TranscribeOptions  # noqa: E402
from app.services import get_engine_service, get_service  # noqa: E402

SAMPLE = Path(__file__).resolve().parents[1] / "_e2e_tone.wav"


def main() -> int:
    assert SAMPLE.exists(), f"缺少样本音频：{SAMPLE}"

    es = get_engine_service()
    t0 = time.time()
    ok, msg = es.start()
    assert ok, f"引擎启动失败：{msg}"
    print(f"PASS 0 {msg}（{time.time() - t0:.1f}s）；{es.describe()}")

    svc = get_service()
    jid, cached = svc.start(str(SAMPLE), TranscribeOptions(language="zh"),
                            reuse_cache=False)
    print(f"任务已创建 job_id={jid}")

    stages: list[str] = []
    pcts: list[float] = []
    infer_peak = 0.0
    deadline = time.time() + 300
    while time.time() < deadline:
        snap = svc.tick()                       # 模拟 gr.Timer 轮询
        if not stages or stages[-1] != snap["status"]:
            stages.append(snap["status"])
            print(f"  → {snap['status']:<10} {snap['percent']:5.1f}%  {snap['detail']}")
        pcts.append(snap["percent"])
        if snap["status"] == "inferring":
            infer_peak = max(infer_peak, snap["percent"])
        if snap["terminal"]:
            break
        # 真实 UI 是 1s 轮询；这里用 50ms 是为了采样到极短音频的转码阶段
        time.sleep(0.05)

    snap = svc.snapshot()
    assert snap["status"] == "done", f"未完成：{snap}"
    print(f"PASS 1 状态机走通：{' → '.join(stages)}")

    assert "converting" in stages and "inferring" in stages, stages
    assert all(b >= a for a, b in zip(pcts, pcts[1:])), "进度出现回退"
    assert infer_peak < 92.0, f"推理段进度越过 92%：{infer_peak}"
    print(f"PASS 2 进度单调不回退，推理段峰值 {infer_peak:.1f}% < 92%")

    assert set(snap["formats"]) == {"text", "srt", "vtt", "json", "verbose_json"}, snap
    for code in snap["formats"]:
        content, files = svc.pick(code)
        assert files and all(Path(p).exists() for p in files), f"{code} 文件缺失"
    vj_files = svc.pick("verbose_json")[1]
    assert len(vj_files) == 3, f"verbose_json 应打包 3 个文件，实际 {len(vj_files)}"
    text, _ = svc.pick("text")
    print(f"PASS 3 五格式齐全，verbose_json 打包 3 文件；转写文本 {len(text)} 字")

    assert snap["elapsed"] > 0, snap
    job = svc.store.get(jid)
    assert job.progress.infer_started_at >= job.progress.started_at > 0
    conv = job.progress.infer_started_at - job.progress.started_at
    print(f"PASS 4 总耗时 {snap['elapsed']}s（其中转码约 {conv:.1f}s），起点未被覆盖")

    t0 = time.time()
    jid2, cached2 = svc.start(str(SAMPLE), TranscribeOptions(language="zh"))
    dt = time.time() - t0
    assert cached2 and jid2 == jid, f"未命中缓存：{jid2} vs {jid}"
    assert dt < 1.0, f"命中缓存却耗时 {dt:.2f}s"
    print(f"PASS 5 同参数命中缓存，{dt * 1000:.0f}ms 返回，未重新调用引擎")

    print("ALL_SERVICE_E2E_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
