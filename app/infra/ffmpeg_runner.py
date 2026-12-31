"""ffmpeg / ffprobe 子进程封装（infra 层）。

职责：本模块是全工程唯一调用 ffmpeg / ffprobe 的地方。
- 可执行文件位置一律走 paths.ffmpeg_bin() / ffprobe_bin()，不出现盘符字面量。
- Windows 下统一加 CREATE_NO_WINDOW，避免 GUI 运行时闪黑框。
- 转码支持 on_progress 回调（解析 ffmpeg -progress 输出），供长音频显示真实进度，
  而不是像旧版那样整个转码阶段死在 2%。

禁止 import gradio / services / ui。
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
from typing import Callable, Optional

from app.core.models import MediaInfo
from app.infra import paths

__all__ = [
    "FFmpegError", "get_duration", "probe_media", "extract_wav", "make_temp_wav",
    "plan_chunks", "extract_chunk", "split_into_chunks",
]

# GUI 进程下调用控制台程序会闪黑框，Windows 用 CREATE_NO_WINDOW 抑制
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

DEFAULT_SAMPLE_RATE = 16000  # whisper.cpp 要求 16k
DEFAULT_CHANNELS = 1


class FFmpegError(RuntimeError):
    """ffmpeg / ffprobe 执行失败。"""


def _run(cmd: list[str], timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd, capture_output=True, text=True, timeout=timeout,
        creationflags=_NO_WINDOW, encoding="utf-8", errors="replace",
    )


def get_duration(path: str, timeout: int = 15) -> float:
    """取媒体时长（秒）。失败返回 0.0（调用方用默认值兜底，不要因此中断转写）。"""
    try:
        out = _run([
            str(paths.ffprobe_bin()), "-v", "quiet",
            "-show_entries", "format=duration", "-of", "csv=p=0", path,
        ], timeout)
        return float((out.stdout or "").strip())
    except Exception:
        return 0.0


def probe_media(path: str, timeout: int = 20) -> MediaInfo:
    """完整探测：时长 / 容器 / 是否含视频 / 音轨列表（多音轨选择用）。"""
    info = MediaInfo(path=path)
    try:
        info.size_bytes = os.path.getsize(path)
    except OSError:
        pass
    try:
        out = _run([
            str(paths.ffprobe_bin()), "-v", "quiet", "-print_format", "json",
            "-show_format", "-show_streams", path,
        ], timeout)
        data = json.loads(out.stdout or "{}")
    except Exception:
        return info

    fmt = data.get("format") or {}
    try:
        info.duration = float(fmt.get("duration") or 0.0)
    except (TypeError, ValueError):
        info.duration = 0.0
    info.container = fmt.get("format_name") or ""

    for st in data.get("streams") or []:
        codec_type = st.get("codec_type")
        if codec_type == "video":
            # 封面图（attached_pic）不算真视频
            if not (st.get("disposition") or {}).get("attached_pic"):
                info.has_video = True
        elif codec_type == "audio":
            info.audio_streams.append({
                "index": st.get("index"),
                "codec": st.get("codec_name") or "",
                "channels": st.get("channels") or 0,
                "sample_rate": st.get("sample_rate") or "",
                "language": ((st.get("tags") or {}).get("language") or ""),
                "title": ((st.get("tags") or {}).get("title") or ""),
            })
    return info


def make_temp_wav(base: str = "whisper") -> str:
    """创建临时 wav 路径（用 mkstemp，避免 mktemp 的竞态）。"""
    fd, path = tempfile.mkstemp(suffix=".wav", prefix=base + "_")
    os.close(fd)
    return path


def extract_wav(
    src: str,
    dst: Optional[str] = None,
    *,
    stream_index: Optional[int] = None,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    channels: int = DEFAULT_CHANNELS,
    duration: float = 0.0,
    on_progress: Optional[Callable[[float], None]] = None,
    timeout: int = 1800,
) -> str:
    """把任意音视频转成 whisper 需要的 16k / 单声道 / s16le wav，返回输出路径。

    duration > 0 且传了 on_progress 时，按 ffmpeg -progress 的 out_time 回调
    0~100 的百分比；否则不回调。失败抛 FFmpegError（带 ffmpeg 的 stderr 摘要）。
    """
    dst = dst or make_temp_wav()
    cmd = [str(paths.ffmpeg_bin()), "-y", "-hide_banner", "-loglevel", "error", "-i", src]
    if stream_index is not None:
        cmd += ["-map", f"0:{stream_index}"]
    cmd += ["-vn", "-ar", str(sample_rate), "-ac", str(channels), "-c:a", "pcm_s16le"]

    want_progress = bool(on_progress and duration > 0)
    if want_progress:
        cmd += ["-progress", "pipe:1", "-nostats"]
    cmd.append(dst)

    if not want_progress:
        try:
            out = _run(cmd, timeout)
        except subprocess.TimeoutExpired as e:
            raise FFmpegError(f"音频转换超时（>{timeout}s）") from e
        if out.returncode != 0:
            raise FFmpegError(_tail(out.stderr))
        return dst

    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        creationflags=_NO_WINDOW, encoding="utf-8", errors="replace",
    )
    try:
        for line in proc.stdout or ():
            micros = _parse_out_time(line)
            if micros is None:
                continue
            pct = min(max(micros / 1e6 / duration * 100.0, 0.0), 100.0)
            on_progress(pct)
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired as e:
        proc.kill()
        raise FFmpegError(f"音频转换超时（>{timeout}s）") from e
    if proc.returncode != 0:
        raise FFmpegError(_tail((proc.stderr.read() if proc.stderr else "")))
    return dst


def _parse_out_time(line: str) -> Optional[float]:
    """从 -progress 输出里取已处理时长（微秒）。

    注意 ffmpeg 的 out_time_ms 实际单位是【微秒】（历史遗留命名），
    所以两个键都按微秒处理，别再除以 1000 一次。
    """
    line = line.strip()
    for key in ("out_time_us=", "out_time_ms="):
        if line.startswith(key):
            raw = line[len(key):]
            try:
                return float(raw)
            except ValueError:
                return None
    return None


def _tail(stderr: str, limit: int = 300) -> str:
    txt = (stderr or "").strip().replace("\r", "")
    if not txt:
        return "ffmpeg 执行失败（无错误输出）"
    return txt[-limit:]


# ── 长视频分片（F3）────────────────────────────────
def plan_chunks(duration: float, chunk_sec: float,
                overlap_sec: float = 0.0) -> list[tuple[float, float]]:
    """把 duration 秒媒体均分为每段约 chunk_sec 的段，段间重叠 overlap_sec。

    返回 [(start, end), ...] 全局秒区间；最后一段不足则收尾。纯函数便于单测。
    静音点优先切分作为后续增强，此处先保证时间轴正确。
    """
    if duration <= 0 or chunk_sec <= 0:
        return []
    if duration <= chunk_sec:
        return [(0.0, float(duration))]
    chunks: list[tuple[float, float]] = []
    pos = 0.0
    while pos < duration - 1e-6:
        end = min(pos + chunk_sec, duration)
        chunks.append((pos, end))
        if end >= duration - 1e-6:
            break
        pos = end - overlap_sec
        if pos <= chunks[-1][0]:
            pos = chunks[-1][1]  # 重叠过大时退化为无重叠推进，防死循环
    return chunks


def extract_chunk(
    src: str, start: float, end: float, dst: Optional[str] = None, *,
    stream_index: Optional[int] = None,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    channels: int = DEFAULT_CHANNELS,
    timeout: int = 600,
) -> str:
    """用 ffmpeg 切出 [start, end] 区间的 16k 单声道 wav（输入侧 seek，快速）。"""
    dst = dst or make_temp_wav("chunk")
    cmd = [str(paths.ffmpeg_bin()), "-y", "-hide_banner", "-loglevel", "error",
           "-ss", f"{start:.3f}", "-i", src]
    if stream_index is not None:
        cmd += ["-map", f"0:{stream_index}"]
    cmd += ["-t", f"{end - start:.3f}", "-vn",
            "-ar", str(sample_rate), "-ac", str(channels), "-c:a", "pcm_s16le", dst]
    try:
        out = _run(cmd, timeout)
    except subprocess.TimeoutExpired as e:
        raise FFmpegError(f"音频切片超时（>{timeout}s）") from e
    if out.returncode != 0:
        raise FFmpegError(_tail(out.stderr))
    return dst


def split_into_chunks(
    src: str, *, chunk_sec: float, overlap_sec: float = 0.0,
    stream_index: Optional[int] = None, timeout: int = 600,
) -> list[tuple[float, float, str]]:
    """探测时长 → 规划分片 → 逐段切 wav。返回 [(start, end, wav_path), ...]。"""
    info = probe_media(src)
    duration = info.duration or get_duration(src)
    spans = plan_chunks(duration, chunk_sec, overlap_sec)
    results: list[tuple[float, float, str]] = []
    for (s, e) in spans:
        path = extract_chunk(src, s, e, stream_index=stream_index, timeout=timeout)
        results.append((s, e, path))
    return results
