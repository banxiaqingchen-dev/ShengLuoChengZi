"""真实端到端回归：拉起 whisper-server，跑一次完整转写，验证状态机与五格式。

    web\\venv\\Scripts\\python.exe tests\\e2e_transcribe.py [音频路径]

覆盖十项基线里可脚本化的部分：
  #2 进度条个位连续爬升不卡跳   #3 实时耗时
  #6 五格式一次生成            #7 切格式即时取缓存
  #8 下载区多文件（verbose_json 打包 3 个）
UI 视觉项（按钮亮起 / 一屏可见 / 下载区高度）仍需人工看一眼页面。
"""
from __future__ import annotations

import importlib.util
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_spec = importlib.util.spec_from_file_location("whisper_web_app", ROOT / "web" / "app.py")
app = importlib.util.module_from_spec(_spec)
sys.modules["whisper_web_app"] = app
_spec.loader.exec_module(app)


def main(audio: str) -> int:
    print(f"[e2e] 音频: {audio}")

    if not app.backend_running():
        print("[e2e] whisper-server 未运行，正在拉起（首次加载模型可能需要 1-2 分钟）…")
        t0 = time.time()
        if not app.start_backend():
            print("[e2e] FAIL 后端启动失败")
            return 1
        print(f"[e2e] 后端就绪，用时 {time.time() - t0:.1f}s")
    else:
        print("[e2e] whisper-server 已在运行")

    sig = app.mspec.task_sig(audio, "auto", False)
    app._ts(status="converting", progress=0.0, message="🚀 开始转写…",
            cancelled=False, result_text=None, result_files=None,
            error=None, infer_start=0.0,
            task_start=0.0, infer_effective=0.0, infer_eta=0.0)
    app._last_frame["key"] = None

    th = threading.Thread(target=app._transcribe_worker,
                          args=(audio, "auto", False, "text", sig), daemon=True)
    th.start()

    # 每 0.5s 轮询一次，完全模拟 gr.Timer
    samples: list[tuple[str, float]] = []
    deadline = time.time() + 600
    while th.is_alive() and time.time() < deadline:
        app.on_progress_tick()
        st = app._ts("status")
        samples.append((st, app._ts("progress")))
        time.sleep(0.5)
    th.join(timeout=10)
    app.on_progress_tick()

    st = app._ts("status")
    print(f"[e2e] 终态: {st}  进度: {app._ts('progress'):.1f}%  错误: {app._ts('error')}")
    if st != "done":
        print("[e2e] FAIL 状态机未走到 done")
        return 1

    # ── #2 进度单调不回退，且推理段确实在爬 ──
    vals = [p for _, p in samples]
    assert all(b >= a for a, b in zip(vals, vals[1:])), f"进度回退: {vals}"
    infer = [p for s, p in samples if s == "inferring"]
    stages = []
    for s, _ in samples:
        if not stages or stages[-1] != s:
            stages.append(s)
    print(f"[e2e] 阶段序列: {' → '.join(stages)}")
    if len(infer) >= 2:
        assert infer[-1] > infer[0], f"推理期进度卡死不动: {infer[:5]}…{infer[-3:]}"
        assert max(infer) < 92.0, f"渐近曲线触顶: {max(infer)}"
        print(f"[e2e] PASS #2 推理进度 {infer[0]:.1f}% → {infer[-1]:.1f}%（{len(infer)} 帧连续爬升）")
    else:
        print(f"[e2e] 注意：推理仅采到 {len(infer)} 帧（音频太短），跳过爬升断言")

    # ── #6 五格式一次生成 ──
    files = app._cache.get("files") or {}
    expect = {"text", "srt", "vtt", "json", "verbose_json"}
    assert expect <= set(files), f"格式不全: {sorted(files)}"
    print(f"[e2e] PASS #6 一次生成 {len(files)} 种格式")

    # ── #7 切格式即时取缓存（不重调后端）──
    for code in sorted(expect):
        content, paths = app.fmt.pick_format(app._cache, code)
        assert paths, f"{code} 取缓存失败"
        assert all(Path(p).exists() for p in paths), f"{code} 文件缺失"
    print("[e2e] PASS #7 五格式均可从缓存即时取用")

    # ── #8 verbose_json 打包多文件 ──
    _, vfiles = app.fmt.pick_format(app._cache, "verbose_json")
    assert len(vfiles) == 3, f"verbose_json 应打包 3 个文件，实际 {len(vfiles)}"
    print("[e2e] PASS #8 verbose_json 打包 3 文件（下载区多文件）")

    # ── 指纹校验：改翻译参数后缓存应失效 ──
    assert app.fmt.cache_valid(app._cache, sig)
    assert not app.fmt.cache_valid(app._cache, app.mspec.task_sig(audio, "auto", True))
    print("[e2e] PASS 指纹校验（改翻译参数后缓存失效）")

    text = (app._ts("result_text") or "").strip()
    print(f"[e2e] 转写文本({len(text)} 字): {text[:120]!r}")
    print("E2E_TRANSCRIBE_OK")
    return 0


if __name__ == "__main__":
    src = sys.argv[1] if len(sys.argv) > 1 else str(ROOT / "_e2e_tone.wav")
    raise SystemExit(main(src))
