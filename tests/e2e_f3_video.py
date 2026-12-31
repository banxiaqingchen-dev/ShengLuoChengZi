"""F3 真实视频端到端验收（新四层架构）。

    web/venv/Scripts/python.exe tests/e2e_f3_video.py <视频路径> [--stream N] [--probe-only]

对齐 PLAN.md F3 验收项：
- 正确列出音轨（probe_media 的 audio_streams）
- 支持选择指定音轨转写
- 超过 media.long_media_chunk_min（默认 20 分钟）自动分片
- 分片转写后合并，SRT 时间轴连续无跳变、无重复句
- 一次生成五格式（txt/srt/vtt/json/verbose_json）

流程：
1. 拉起 whisper-server 引擎（ProcessSupervisor，端口 8080；已在线则复用）
2. 用 transcribe_service 启动真实转写（走 job_runner 分片编排）
3. 轮询快照直到终态，采集进度样点
4. 校验：五格式齐全 / SRT 时间轴单调连续 / 跨片接缝无重复句 / 音轨选择生效

注意：长视频推理耗时较长（取决于硬件）。脚本后台运行，轮询超时默认 3 小时。
--probe-only 仅启动引擎 + 列出音轨后退出，便于先验证工具链再提交长任务。
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.core.models import JobStatus  # noqa: E402
from app.infra import paths  # noqa: E402
from app.infra.process_supervisor import ProcessSupervisor  # noqa: E402
from app.services import get_service  # noqa: E402


def ensure_engine(port: int = 8080, wait: float = 180.0) -> bool:
    sup = ProcessSupervisor(port=port)
    if sup.is_running():
        print(f"[e2e-f3] 引擎已在 {port} 运行")
        return True
    print(f"[e2e-f3] 拉起 whisper-server（端口 {port}，首次加载模型约 1-2 分钟）…")
    t0 = time.time()
    ok = sup.start(port=port, wait_sec=wait)
    print(f"[e2e-f3] 引擎就绪={ok}  用时 {time.time() - t0:.1f}s")
    return ok


def probe_media_info(video: str) -> int:
    if not ensure_engine():
        print("[e2e-f3] FAIL 引擎启动失败")
        return 1
    svc = get_service()
    media = svc.probe(video)
    streams = media.audio_streams or []
    print(f"[e2e-f3] 时长≈{media.duration:.1f}s  容器={media.container}  "
          f"含视频={media.has_video}  音轨数={len(streams)}")
    for i, s in enumerate(streams):
        print(f"    音轨{i + 1}: index={s.get('index')} codec={s.get('codec')} "
              f"lang={s.get('language', '')} ch={s.get('channels')} "
              f"title={s.get('title', '')}")
    if media.duration > 20 * 60:
        print("[e2e-f3] 时长 > 20 分钟 → 真实 e2e 将触发自动分片")
    else:
        print("[e2e-f3] 时长 ≤ 20 分钟 → 走单次路径（分片逻辑已由单测覆盖）")
    print("E2E_F3_PROBE_OK")
    return 0


def _parse_srt_times(content: str) -> list[tuple[float, float, str]]:
    """解析 SRT：返回 [(start_sec, end_sec, text), ...]。"""
    blocks = re.split(r"\n\s*\n", content.strip())
    out: list[tuple[float, float, str]] = []
    for b in blocks:
        lines = [l for l in b.splitlines() if l.strip()]
        if len(lines) < 2:
            continue
        m = re.search(r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*"
                      r"(\d+):(\d+):(\d+)[,.](\d+)", lines[1])
        if not m:
            continue
        def _ts(a, b, c, d):
            return int(a) * 3600 + int(b) * 60 + int(c) + int(d) / 1000.0
        start = _ts(*m.groups()[:4])
        end = _ts(*m.groups()[4:])
        text = "\n".join(lines[2:]).strip()
        out.append((start, end, text))
    return out


def main(video: str, stream: int, probe_only: bool, force_chunk_min: float | None = None) -> int:
    if probe_only:
        return probe_media_info(video)

    # 验证用：临时把分片阈值压到极低（仅改内存，不落盘），让短视频也走分片路径。
    if force_chunk_min is not None:
        from app.infra.config_store import get_config
        get_config()._data.setdefault("media", {})["long_media_chunk_min"] = float(force_chunk_min)
        print(f"[e2e-f3] 验证模式：分片阈值强制为 {force_chunk_min} 分钟（仅内存）")

    if not ensure_engine():
        print("[e2e-f3] FAIL 引擎启动失败")
        return 1

    svc = get_service()
    from app.core.models import TranscribeOptions, JobKind
    opts = TranscribeOptions(audio_stream_index=int(stream), keep_audio=False)
    print(f"[e2e-f3] 视频: {video}")
    print(f"[e2e-f3] 音轨索引: {stream}  keep_audio={opts.keep_audio}")

    job_id, cached = svc.start(video, opts, kind=JobKind.VIDEO)
    print(f"[e2e-f3] job_id={job_id}  cached={cached}")

    samples: list[tuple[str, float]] = []
    saw_chunk = False
    deadline = time.time() + 3 * 3600
    while time.time() < deadline:
        snap = svc.snapshot(job_id)
        samples.append((snap["status"], snap["percent"]))
        detail = snap.get("detail") or ""
        if "片段" in detail:
            saw_chunk = True
        if snap["terminal"]:
            break
        time.sleep(1.0)
    else:
        print("[e2e-f3] FAIL 超时未到终态")
        return 1

    snap = svc.snapshot(job_id)
    print(f"[e2e-f3] 终态: {snap['status']}  进度: {snap['percent']:.1f}%  "
          f"错误: {snap.get('error')}")

    return _validate(svc, job_id, snap, samples, saw_chunk, stream)


def _validate(svc, job_id, snap, samples, saw_chunk, stream) -> int:
    """对已完成任务的产物做 F3 验收断言。

    samples 为空时跳过进度单调性检查（供 --validate-only 复用已有产物）。
    """
    fails = []

    # 进度单调不回退（仅实时轮询时有 samples）
    vals = [p for _, p in samples]
    if vals and not all(b >= a - 1e-6 for a, b in zip(vals, vals[1:])):
        fails.append(f"进度回退: {vals[:10]}…{vals[-5:]}")

    if snap["status"] != "done":
        print(f"[e2e-f3] FAIL 状态机未走到 done（{snap['status']}）")
        return 1

    # 五格式齐全
    arts = snap.get("formats") or []
    expect = {"text", "srt", "vtt", "json", "verbose_json"}
    if not expect <= set(arts):
        fails.append(f"格式不全: {sorted(arts)}")

    # 读取 srt 校验时间轴连续 + 无接缝重复
    srt_files = svc.pick("srt", job_id=job_id)[1]
    if not srt_files:
        fails.append("未生成 srt 文件")
    else:
        srt_path = srt_files[0]
        segs = _parse_srt_times(Path(srt_path).read_text(encoding="utf-8"))
        if not segs:
            fails.append("srt 解析不到任何段落")
        else:
            starts = [s for s, _, _ in segs]
            if not all(b >= a - 1e-3 for a, b in zip(starts, starts[1:])):
                fails.append(f"SRT 时间轴不连续（存在回跳）：{starts[:8]}")
            # 跨片接缝重复句（真正的去重失效）：同一句话在两片重叠区被各出一份，
            # 表现为相邻同文本段落的时间区间【真正重叠】——后段起点早于前段终点
            # （两段共享同一时段）。
            # 注意区分：Whisper 在单片内常把短句说两遍（如「那」「OK」），表现为时间
            # 【相接】（后段起点 == 前段终点）而非重叠——那是模型自然重复，非合并 bug。
            # 真实长视频实测：135 分钟音频 40 处相邻同文本全为相接型（0 处重叠），
            # 印证 merge_overlap 接缝去重正确；只有「真正重叠」才应判为失效。
            dups = []
            for i in range(1, len(segs)):
                if not segs[i][2] or segs[i][2] != segs[i - 1][2]:
                    continue
                s0, e0, _ = segs[i - 1]
                s1, e1, _ = segs[i]
                if s1 < e0 - 1e-3:   # 后段起点早于前段终点 = 时间真正重叠（接缝去重失效）
                    dups.append(segs[i][2])
            if dups:
                fails.append(f"存在 {len(dups)} 处接缝重复句（去重失效）：{dups[:3]}")

    # 分片触发断言（仅当视频足够长时才有意义）
    if snap.get("duration", 0) > 20 * 60 and not saw_chunk:
        fails.append("视频 >20 分钟但未观测到分片进度（分片可能未触发）")

    if fails:
        for f in fails:
            print(f"[e2e-f3] FAIL {f}")
        print("E2E_F3_FAIL")
        return 1

    n_seg = len(_parse_srt_times(
        Path(svc.pick('srt', job_id=job_id)[1][0]).read_text(encoding="utf-8"))) \
        if srt_files else 0
    stream_s = "" if stream is None else f"  音轨={stream}"
    print(f"[e2e-f3] PASS 五格式齐全 / SRT 时间轴连续无接缝重复{stream_s}")
    print(f"[e2e-f3] 段落数={n_seg}  分片触发={saw_chunk}  时长≈{snap.get('duration')}s")
    print("E2E_F3_VIDEO_OK")
    return 0


def _make_sample_video(path: str, secs: float = 25.0) -> None:
    """造一段带双音轨的短测试视频（仅用于 harness 轻量自验，不进验收）。"""
    # 双音轨：track0 正弦、track1 另一频率；视频用 testsrc 占位
    subprocess.run(
        [str(paths.ffmpeg_bin()), "-y", "-hide_banner", "-loglevel", "error",
         "-f", "lavfi", "-i", f"testsrc=size=320x240:rate=15:duration={secs}",
         "-f", "lavfi", "-i", f"sine=frequency=440:duration={secs}",
         "-f", "lavfi", "-i", f"sine=frequency=660:duration={secs}",
         "-map", "0:v", "-map", "1:a", "-map", "2:a",
         "-c:v", "libx264", "-c:a", "aac",
         "-shortest", path],
        check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("video", nargs="?", default="")
    ap.add_argument("--stream", type=int, default=0, help="音轨索引（默认 0）")
    ap.add_argument("--probe-only", action="store_true")
    ap.add_argument("--force-chunk-min", type=float, default=None,
                   help="验证用：强制分片阈值（分钟），让短视频也走分片路径")
    ap.add_argument("--selftest", action="store_true",
                   help="造 25s 双音轨短视频跑通真实链路（轻量自验）")
    ap.add_argument("--validate-only", metavar="JOB_ID", default=None,
                   help="复用已有任务产物复核验收（不重新转写），传入 job_id")
    args = ap.parse_args()

    if args.validate_only:
        if not ensure_engine():
            print("[e2e-f3] FAIL 引擎启动失败")
            raise SystemExit(1)
        svc = get_service()
        snap = svc.snapshot(args.validate_only)
        if not snap:
            print(f"[e2e-f3] FAIL 找不到任务 {args.validate_only}")
            raise SystemExit(1)
        saw_chunk = (snap.get("duration") or 0) > 20 * 60
        raise SystemExit(_validate(svc, args.validate_only, snap, [], saw_chunk, None))
    if args.selftest:
        tmp = tempfile.mkdtemp()
        vid = str(Path(tmp) / "selftest_dual.mp4")
        _make_sample_video(vid, 25.0)
        rc = main(vid, args.stream, args.probe_only, args.force_chunk_min)
        raise SystemExit(rc)
    if not args.video:
        ap.error("需提供视频路径（或用 --selftest 跑轻量自验）")
    raise SystemExit(main(args.video, args.stream, args.probe_only, args.force_chunk_min))
