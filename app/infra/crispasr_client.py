"""CrispASR 客户端（infra 层）—— 运行 Qwen3-ASR 等非 Whisper 架构的 GGUF 模型。

为什么用 CrispASR 而不是 llama.cpp：
1. llama.cpp 不支持 Qwen3-ForcedAligner（第三方转换明确标注 not llama.cpp-compatible），
   而 CrispASR 的 qwen3 后端自带 `timestamps-ctc` 能力，**分段与时间轴开箱可得**；
2. 它发布 Windows 预编译 wheel（含 Vulkan），`pip install crispasr` 即可，
   不需要下载压缩包、不需要自编译、不需要额外的服务进程与 HTTP 协议；
3. 同一个库还支持 whisper，将来可作为统一推理层。

能力矩阵（实测自 crispasr 0.8.49 的 backend_capabilities）：
qwen3 → timestamps-ctc / token-confidence / translate / diarize /
        temperature / beam-search / flash-attn / punctuation-toggle / auto-download / parallel-processors

返回结构刻意与 whisper_client 的 verbose_json 对齐（text + segments[].start/end），
使 job_runner 与 core.formats 无需为第三个引擎做分支。
"""

from __future__ import annotations

import gc
import logging
import multiprocessing as mp
import os
import re
import signal
import threading
import time
import wave
from concurrent.futures import (FIRST_COMPLETED, ProcessPoolExecutor,
                                as_completed, wait)
from pathlib import Path
from typing import Optional

import numpy as np

from app.infra import paths
from app.infra.config_store import get_config

__all__ = [
    "CrispAsrClient", "CrispAsrError", "CrispAsrUnavailable",
    "CrispAsrCancelled", "crispasr_client", "gpu_status", "configure_gpu",
]

_log = logging.getLogger(__name__)


def _hotword_boost() -> float:
    """热词偏置强度。返回 0 表示不显式传，交给后端默认值（2.0）。

    这个值原先只存在于后端默认形参里，产品侧从没传过，等于不可调。提成配置项
    `config.glossary.hotword_boost` 是为了能调，不代表已经调过：boost 大于 2.0
    的收益与代价都还没实测（本机命令行会话打开 qwen3 必崩在 Vulkan 初始化，
    得在产品进程内跑 hw_hotword_bench.py）。所以缺省仍是 0。
    """
    try:
        cfg = get_config().get("glossary") or {}
        raw = cfg.get("hotword_boost", 0.0) if isinstance(cfg, dict) else 0.0
        val = float(raw)
    except (TypeError, ValueError, AttributeError):
        return 0.0
    return val if val > 0 else 0.0


def _set_hotwords(sess, hotwords: str) -> None:
    """把术语表按「上下文偏置」送进后端，而不是塞进自由提示词。

    set_ask 是自由提示词，qwen3-asr 会把它当成要接着写的前文，术语表被原样
    念进转写正文（表现为成串术语插在段落里）。set_hotwords 走的是
    contextual biasing：Parakeet 系用它做 trie 加分，Qwen3 系把它放进
    system turn，不参与正文生成。后端没有这个接口时静默跳过。
    """
    if not hotwords:
        return
    boost = _hotword_boost()
    try:
        if boost > 0:
            sess.set_hotwords(hotwords, boost=boost)
        else:
            sess.set_hotwords(hotwords)
    except TypeError:
        # 老后端的热词接口没有 boost 形参：退回不带强度调用，别让整趟转写失败
        try:
            sess.set_hotwords(hotwords)
        except Exception:  # noqa: BLE001
            _log.debug("后端不支持 set_hotwords，术语偏置跳过", exc_info=True)
    except Exception:  # noqa: BLE001 老后端没有热词接口
        _log.debug("后端不支持 set_hotwords，术语偏置跳过", exc_info=True)


def _notify_slice(cb, done: float, total: float) -> None:
    """上报真实分片进度（已处理音频秒 / 总音频秒）。

    长音频一次 transcribe 内部要跑几百片，上层拿不到任何中间信号，只能靠
    时间曲线猜，超长任务必然提前贴顶。这里把真实位置透出去。
    回调异常绝不能影响转写主流程。
    """
    if cb is None:
        return
    try:
        cb(float(done), float(total))
    except Exception:  # noqa: BLE001
        pass


def _notify_repair(cb, done: int, total: int) -> None:
    """上报收尾补跑进度（已补齐块数 / 待补齐块数）。

    对齐失败块二分重跑、ASR 失败片主进程补跑都发生在上报分片进度之后，
    上层不知道还要等多久，界面就卡在 92%。这里按块数把这段透出去。
    回调异常绝不能影响转写主流程。
    """
    if cb is None:
        return
    try:
        cb(int(done), int(total))
    except Exception:  # noqa: BLE001
        pass


class CrispAsrError(RuntimeError):
    """CrispASR 调用失败。"""


class CrispAsrUnavailable(CrispAsrError):
    """crispasr 库未安装或不可用。"""


class CrispAsrCancelled(CrispAsrError):
    """转写被用户取消（由 cancel_check 或 abort_running 触发）。"""


def _kill_pool(ex) -> None:
    """强杀进程池的 worker 子进程。

    ProcessPoolExecutor 退出时会 shutdown(wait=True)，等所有已提交任务跑完；
    cancel_futures 只对还没启动的任务生效。正在跑的那一片没有任何中断信号，
    只能杀进程。不杀的话，取消后 worker 会把剩下几百片照跑完，表现就是
    前端点了停止、进度条停了，CPU 仍然贴着满载十几分钟。
    """
    procs = []
    try:
        procs = list((getattr(ex, "_processes", None) or {}).values())
    except Exception:  # noqa: BLE001 私有结构变化时静默
        procs = []
    for p in procs:
        try:
            if p.pid and p.pid > 0:
                os.kill(p.pid, signal.SIGTERM)
        except Exception:  # noqa: BLE001
            pass
    for p in procs:
        try:
            p.terminate()
        except Exception:  # noqa: BLE001
            pass
    try:
        ex.shutdown(wait=False, cancel_futures=True)
    except Exception:  # noqa: BLE001
        pass


# ── GPU 能力探测与配置（进程级，须在打开 Session 之前调用）──────
_GPU_STATE: dict = {"configured": False, "use_gpu": False, "reason": "未初始化", "device": ""}


def _vulkan_device_name() -> str:
    """探测系统 Vulkan 设备名。

    两条依据，任一成立即认为可用：
    1. hardware_probe 解析 whisper-server --help 的 `ggml_vulkan: N = 名称`（最精确，含设备名）
    2. 系统存在 vulkan-1.dll（Vulkan Loader）+ crispasr 包内有 ggml-vulkan.dll（兜底，
       适用于没装 whisper 引擎但显卡驱动完备的机器）
    """
    try:
        from app.infra import hardware_probe as hp
        devs = hp.probe_vulkan_devices()
        if devs:
            return devs[0].name
    except Exception:  # noqa: BLE001
        pass

    # 兜底：Loader + 我们的 vulkan 后端 dll 都在
    try:
        loader = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "vulkan-1.dll"
        if loader.is_file():
            import crispasr as _cr
            base = Path(_cr.__file__).resolve().parent
            if (base / "ggml-vulkan.dll").is_file():
                return "Vulkan 设备（未能读取名称）"
    except Exception:  # noqa: BLE001
        pass
    return ""


def configure_gpu(force: Optional[str] = None) -> dict:
    """按硬件与配置设置进程级 GPU 偏好。幂等，可重复调用。

    模式（hardware.crispasr_gpu_mode）：
      auto：有 Vulkan 设备就用 GPU，否则 CPU（默认）
      gpu ：强制尝试 GPU，失败自动降级 CPU
      cpu ：强制 CPU

    说明：crispasr 的 Vulkan 版 wheel 同时包含 ggml-vulkan.dll 与 ggml-cpu.dll，
    GPU 初始化失败时 ggml 自身也会回退 CPU，这里额外做一层显式判断与状态上报，
    让界面能如实告诉用户当前跑在哪种硬件上。
    """
    try:
        import crispasr
    except Exception as e:  # noqa: BLE001
        _GPU_STATE.update(configured=True, use_gpu=False,
                          reason=f"crispasr 不可用：{e}", device="")
        return dict(_GPU_STATE)

    cfg = get_config()
    mode = (force or str(cfg.get("hardware.crispasr_gpu_mode", "auto") or "auto")).lower()

    if mode == "cpu":
        # 强制 CPU 时不要探测 Vulkan 设备。探测会拉起 whisper-server --help
        # 枚举显卡，本身会初始化 Vulkan 让 GPU 瞬时满载，用户看到的就是
        # 「明明设了 CPU，偶尔 GPU 冲到 100%」。
        crispasr.set_gpu_backend("")
        # 对齐器是库级进程缓存，若早先以 GPU 建立过，set_gpu_backend 也换不掉
        # 已缓存的会话。这里一并清掉，确保整条链路都落在 CPU。
        try:
            free_cache = getattr(crispasr, "free_aligner_cache", None)
            if free_cache is not None:
                free_cache()
        except Exception:  # noqa: BLE001 清缓存失败不该阻断 CPU 设置
            pass
        _log.info("GPU 决策：mode=%s 强制 CPU，未探测 Vulkan 设备", mode)
        _GPU_STATE.update(configured=True, use_gpu=False, reason="配置为强制 CPU", device="")
        return dict(_GPU_STATE)

    device = _vulkan_device_name()
    _log.info("GPU 决策：mode=%s 设备=%r", mode, device)
    if device:
        crispasr.set_gpu_backend("vulkan")
        _GPU_STATE.update(configured=True, use_gpu=True,
                          reason="Vulkan GPU 已启用", device=device)
        return dict(_GPU_STATE)

    crispasr.set_gpu_backend("")
    reason = ("未检测到 Vulkan 设备，已降级 CPU" if mode == "gpu"
              else "无 Vulkan 设备，使用 CPU")
    _GPU_STATE.update(configured=True, use_gpu=False, reason=reason, device="")
    return dict(_GPU_STATE)


def gpu_status() -> dict:
    """当前 GPU 配置状态（不触发重新探测，供 API 快速返回）。"""
    if not _GPU_STATE["configured"]:
        return configure_gpu()
    return dict(_GPU_STATE)


# 长音频分片阈值（秒）。超过就按片转写，峰值内存只与单片长度相关，
# 整段 float32 数组不会再随音频时长线性膨胀。
#
# 实测（真实课程视频 24.6 分钟，Qwen3-ASR-1.7B + Qwen3-ForcedAligner）：
#   30 秒片：稳定，对齐失败率约 19%，字级时间轴覆盖 87.8%，641 行字幕；
#   90 秒片：开始漏句；600 秒片：对齐失败后整块退回 chunk 级 30 秒时间轴，
#           字幕颗粒度退化到 30 秒，且失败块内的文字拿不到字级时间。
# 因此切片上限取 30 秒，与对齐器的工作尺度一致。
_SLICE_SEC = 30.0
# 切点搜索范围（秒）：在目标切点前后各找这么远，取离目标最近的静音处。
# 30 秒片只需 ±3 秒的微调，实际片长在 27~33 秒之间浮动。
_SLICE_SEARCH = 3.0
# 最短片段（秒）。避免搜索把片切得过碎
_MIN_SLICE_SEC = 12.0

# ── 静音判定（切点识别）────────────────────────────────────────
# 只用 energy.mean()*0.1 会在持续背景音里把单个 20ms 低谷当成静音，
# 切点落进去就是把半个字切开，二分之类的补救也就跟着变多。
# 改为分位阈值（底噪 + 动态范围的 6%）并要求连续静音够长。
_SILENCE_MIN_SEC = 0.12    # 合格静音段的最短时长（秒）
_SILENCE_PCT = 6.0         # 阈值在底噪与说话峰值之间所处的位置（百分比）
# 切点搜索失败时（句长超过常规片长，±3 秒内没有合格静音）扩窗的倍数：3 → 5 秒
_SLICE_SEARCH_EXPAND = 1.67

# ── 片级并行 ───────────────────────────────────────────────────
# 实测 1285 秒音频、每 60 秒一片的等效单进程耗时：
#   1 进程 24.4 秒/片（1.00x）、2 进程 17.5（1.34x）、3 进程 14.3（1.63x）、
#   4 进程 16.6（1.41x）——拐点在 3，第 4 个只会让 GPU 队列饱和。
# 必须用独立进程：同一进程内开线程会在 sess.transcribe 处 access violation，
# Vulkan 上下文不能跨线程共享。
_SLICE_WORKERS = 3
_SLICE_WORKERS_MAX = 4

# ── 对齐流水线（方案 2）────────────────────────────────────────
# 对齐是纯 CPU 活，实测用 CPU 跑和用 GPU 跑的速度相当，而它现在和 ASR
# 挤在同一个进程里串行执行：GPU 算 ASR 时 CPU 闲着，对齐时 GPU 闲着。
# 拆成「GPU 池只跑 ASR + CPU 池只跑对齐」两段流水，两者就能重叠。
# 约束：crispasr 的后端是进程级全局状态，同一个进程里没法一半 GPU 一半
# CPU，所以必须是两个独立进程池。
_PIPELINE_MIN_SLICES = 4     # 片数少于这个值时起进程池的开销盖过收益
_TIER_CACHE: dict = {}


def perf_tier():
    """本机性能分档。按语言进程内各缓存一次，转写开始时算一次就够。

    可用内存是会变的，但判断并行能力只在任务启动那一刻有意义，
    频繁重测反而会让同一任务前后的数字对不上。
    分档结果里的档位标签、达标建议是按当前语言翻好的成品文案，
    所以缓存必须按语言分开存，否则切到英文后还会拿到简体那一份。
    """
    from app.i18n import get_lang

    cached = _TIER_CACHE.get(get_lang())
    if cached is not None:
        return cached
    from app.infra import perf_tier as pt

    gpu = gpu_status()
    tier = pt.detect(gpu_enabled=bool(gpu.get("use_gpu")),
                     device=str(gpu.get("device") or ""))
    _TIER_CACHE[get_lang()] = tier
    _log.info("性能分档：%s", pt.digest(tier))
    return tier


def _read_worker_cfg(key: str) -> str:
    try:
        raw = get_config().get(key, "auto")
    except Exception:  # noqa: BLE001 配置读失败按默认走
        raw = "auto"
    return str(raw if raw is not None else "auto").strip().lower()


def resolve_slice_workers() -> int:
    """片级并行的进程数。配置 hardware.crispasr_workers：auto/数字/1 关闭并行。

    auto 取本机性能分档的推荐值，不再写死 3：同一组常量搬到 4 核 8GB 的
    机器上会直接把内存吃穿。手工填的数字只受分档上限约束，想比推荐值多开
    仍然允许（上限按核数与可用内存算，超出上限的值会被夹回来）。
    """
    tier = perf_tier()
    text = _read_worker_cfg("hardware.crispasr_workers")
    if text in ("", "auto"):
        want = tier.slice_recommended
    elif text in ("off", "none", "false", "serial"):
        want = 1
    else:
        try:
            want = int(float(text))
        except (TypeError, ValueError):
            want = tier.slice_recommended
    return max(1, min(tier.slice_max, max(1, want)))


def resolve_align_workers(slice_workers: int = 0) -> int:
    """对齐流水线的进程数。配置 hardware.crispasr_align_workers。

    返回 0 表示不做流水线（对齐留在 ASR 进程里串行做，即方案 1 的老路径）。
    手工填 0 / off 可关闭流水线，用于对照测试。
    """
    tier = perf_tier()
    text = _read_worker_cfg("hardware.crispasr_align_workers")
    if text in ("off", "none", "false", "serial", "0"):
        return 0
    if text in ("", "auto"):
        want = tier.align_recommended
    else:
        try:
            want = int(float(text))
        except (TypeError, ValueError):
            want = tier.align_recommended
    # 片级只有一个进程时，对齐池再大也没有可重叠的对象
    if slice_workers and slice_workers <= 1:
        want = min(want, 1)
    return max(0, min(tier.align_max, max(0, want)))

# ── 对齐失败降级 ────────────────────────────────────────────────
# 强制对齐失败（返回空或抛错）时，仅打 warning 并退回 30 秒 chunk 级分段
# 会让该块字幕彻底失去字级时间轴。实测把失败块二分到 15 秒 / 7.5 秒可以
# 救回大部分内容，因此改为自动二分重试。
_SPLIT_MIN_SEC = 15.0     # 片长超过它才值得二分，再小切开也没意义
_SPLIT_DEPTH = 2          # 最多二分两层：30 → 15 → 7.5 秒
_SPLIT_SEARCH = 1.0       # 二分点附近的静音搜索范围（秒）
_SPLIT_MIN_PIECE = 2.0    # 二分后的子片最短长度（秒），防止切出空片


def _silence_centers(mask: np.ndarray, lo: float,
                     min_frames: int) -> Optional[np.ndarray]:
    """把静音帧掩码切成连续段，返回每段中心的时间（秒）。

    只保留长度 >= min_frames 的段：单个 20ms 低谷只是波形偶然过零，
    不是换气口，切进去就会把字切开。
    """
    if not mask.any():
        return None
    idx = np.flatnonzero(mask)
    breaks = np.flatnonzero(np.diff(idx) > 1)
    starts = np.concatenate(([0], breaks + 1))
    ends = np.concatenate((breaks, [idx.size - 1]))
    out: list[float] = []
    for a, b in zip(starts, ends):
        if b - a + 1 < min_frames:
            continue
        mid_idx = idx[a] + (idx[b] - idx[a]) // 2
        out.append(lo + float(mid_idx) * 0.02)
    return np.asarray(out) if out else None


def _find_silence_boundary(path: str, target_sec: float,
                           search_sec: Optional[float] = None,
                           lo_limit: float = 0.0,
                           strict: bool = False) -> Optional[float]:
    """在 [target-search, target+search] 内找离 target 最近的静音处作为切点。

    连续讲话时切点会偏离 30 秒基点，但一定是该范围内离它最近的静音，
    宁可片长 27 秒或 33 秒，也不把句子从中间切开。
    只读取搜索窗口来分析，内存开销与片长无关。

    静音判定用分位阈值（底噪 + 动态范围的 6%），并要求静音连续时长达到
    _SILENCE_MIN_SEC，避免把单个 20ms 能量低谷当成换气口。

    strict=True 时窗口内没有够长的静音段返回 None，交给调用方扩窗重试；
    strict=False 保留旧的单帧兜底（窗口内完全没有静音则退回 target_sec）。

    ★ search_sec 默认在运行时取 _SLICE_SEARCH，不用定义时的常量值，
      否则调参改了 _SLICE_SEARCH 而默认参数还绑着旧值，改了等于没改。
    """
    if search_sec is None:
        search_sec = _SLICE_SEARCH
    lo = max(lo_limit, target_sec - search_sec)
    hi = target_sec + search_sec
    pcm = _read_wav_mono_16k(path, lo, hi)
    if pcm.size == 0:
        return None if strict else max(lo_limit, target_sec)

    sr = 16000
    win = max(1, int(sr * 0.02))          # 20ms 能量窗
    n_frames = pcm.size // win
    if n_frames < 2:
        return None if strict else max(lo_limit, target_sec)
    frames = pcm[: n_frames * win].reshape(-1, win)
    energy = (frames ** 2).mean(axis=1)

    # 分位阈值：底噪取 10 分位，说话段取 90 分位，阈值压在底噪上方一点点。
    # 旧的 energy.mean()*0.1 在持续背景音下会让阈值沉到噪声里，
    # 随机一个低谷都能算静音。
    floor = float(np.percentile(energy, 10))
    loud = float(np.percentile(energy, 90))
    if loud > floor * 1.5:
        threshold = floor + (loud - floor) * (_SILENCE_PCT / 100.0)
    elif floor > 0:
        threshold = floor * 1.5
    else:
        threshold = float(energy.max()) * 0.5 if n_frames else 0.0
    mask = energy < threshold

    # 整窗都是静音（覆盖率极高）时切哪都一样，直接落在目标点
    if mask.mean() > 0.8:
        return max(lo_limit, target_sec)

    need = max(1, int(round(_SILENCE_MIN_SEC / 0.02)))
    centers = _silence_centers(mask, lo, need)
    if centers is not None:
        return float(centers[int(np.abs(centers - target_sec).argmin())])

    if strict:
        # 窗口内没有够长的静音段，交给调用方扩窗重试
        return None
    # 兜底：沿用单帧最近值，保证老调用点的行为不变
    silent = np.flatnonzero(mask)
    if silent.size == 0:
        # 该范围内完全没有静音，退回固定切点（此时切哪都伤句子）
        return max(lo_limit, target_sec)
    times = lo + silent.astype(np.float64) * 0.02
    return float(times[int(np.abs(times - target_sec).argmin())])


def _plan_slices(path: str, total: float) -> list[tuple[float, float]]:
    """生成切片计划 [(start, end), ...]，切点落在静音处。

    计划在主进程一次算完，并行时各 worker 只接收区间，切点不会随调度顺序变化。
    ±_SLICE_SEARCH（3 秒）内找不到够长的静音段时扩窗到 ±5 秒重试——句长超过
    33 秒的片就是这种情况，旧逻辑会把切点硬按在 target 上，等于从句子中间下刀。
    扩窗仍失败才退回固定切点。
    """
    if total <= _SLICE_SEC:
        return [(0.0, total)]

    _log.info("音频 %.1f 分钟，按 %.0f 秒左右分片（切点落在静音处）",
              total / 60.0, _SLICE_SEC)
    plan: list[tuple[float, float]] = []
    t = 0.0
    while t < total:
        target = t + _SLICE_SEC
        if target >= total:
            end: Optional[float] = total
        else:
            lo = t + _MIN_SLICE_SEC
            end = _find_silence_boundary(path, target, lo_limit=lo, strict=True)
            if end is None:
                wide = _SLICE_SEARCH * _SLICE_SEARCH_EXPAND
                end = _find_silence_boundary(path, target, search_sec=wide,
                                             lo_limit=lo, strict=True)
                if end is not None:
                    _log.info("切点 %.1f 秒处 ±%.0f 秒内无合格静音，"
                              "扩窗到 ±%.1f 秒后落在 %.1f 秒",
                              target, _SLICE_SEARCH, wide, end)
            if end is None:
                end = target
                _log.info("切点 %.1f 秒附近仍无合格静音，按固定切点处理", target)
            end = max(lo, min(float(end), total))
        plan.append((t, end))
        t = end
    return plan


# 进程池 worker 的进程内状态：同一进程复用已加载的 Session，
# 否则每片都要重新加载 900MB 级模型。
_WORKER_STATE: dict = {}


def _slice_worker_init() -> None:
    """子进程日志接管。

    spawn 出来的进程不继承父进程的 logging 配置，不补 handler 的话 worker
    里的 info 全丢；打包成无控制台窗口时 sys.stderr 还是 None，往那儿写直接报错。
    """
    try:
        from logging.handlers import RotatingFileHandler
        root = logging.getLogger()
        if any(getattr(h, "_crispasr_worker", False) for h in root.handlers):
            return
        log_dir = paths.logs_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(log_dir / "app.log",
                                      maxBytes=8 * 1024 * 1024,
                                      backupCount=3, encoding="utf-8")
        handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s [pid:%(process)d] %(name)s: %(message)s"))
        handler._crispasr_worker = True  # type: ignore[attr-defined]
        root.addHandler(handler)
        if root.level in (logging.NOTSET, logging.WARNING):
            root.setLevel(logging.INFO)
    except Exception:  # noqa: BLE001 日志起不来不该影响转写
        pass



def _slice_worker(task: dict) -> dict:
    """进程池 worker：转写并对齐一个片。

    必须是模块顶层函数，spawn 启动的子进程要能按名字找到它。
    每个子进程各自持有 Session，Vulkan 上下文不跨进程共享——这正是必须
    用进程而非线程的原因（同进程内多线程会在 sess.transcribe 处崩溃）。
    """
    cli = _WORKER_STATE.get("cli")
    if cli is None:
        cli = crispasr_client()
        _WORKER_STATE["cli"] = cli

    model = task["model"]
    sess = _WORKER_STATE.get("sess")
    if sess is None or _WORKER_STATE.get("model") != model:
        sess = cli._session(model)
        _WORKER_STATE.update(sess=sess, model=model, prompt=None, hotwords=None)

    prompt = task.get("prompt") or ""
    if prompt != _WORKER_STATE.get("prompt"):
        if prompt:
            try:
                sess.set_ask(prompt)
            except Exception:  # noqa: BLE001 部分后端不支持 prompt
                pass
        _WORKER_STATE["prompt"] = prompt

    hotwords = task.get("hotwords") or ""
    if hotwords != _WORKER_STATE.get("hotwords"):
        _set_hotwords(sess, hotwords)
        _WORKER_STATE["hotwords"] = hotwords

    stats = {"slice_total": 0, "fail_blocks": 0,
             "split_blocks": 0, "split_reuse": 0}
    segs, text, src = cli._transcribe_range(
        sess, task["wav"], task["start"], task["end"], task["lang"],
        task["aligner"], offset=task["start"], stats=stats)
    try:
        detected = sess.detected_language() or ""
    except Exception:  # noqa: BLE001
        detected = ""
    return {"segments": segs, "text": text, "align_source": src,
            "stats": stats, "language": detected}


def _asr_worker(task: dict) -> dict:
    """GPU 池 worker：只跑 ASR，不碰对齐。

    与 _slice_worker 的区别是不加载对齐器。对齐已经在另一个池里做，这里
    再揣一个对齐器只会白占约 1.1GB 常驻内存，还多一次模型加载。
    """
    cli = _WORKER_STATE.get("cli")
    if cli is None:
        cli = crispasr_client()
        _WORKER_STATE["cli"] = cli

    model = task["model"]
    sess = _WORKER_STATE.get("sess")
    if sess is None or _WORKER_STATE.get("model") != model:
        sess = cli._session(model)
        _WORKER_STATE.update(sess=sess, model=model, prompt=None, hotwords=None)

    prompt = task.get("prompt") or ""
    if prompt != _WORKER_STATE.get("prompt"):
        if prompt:
            try:
                sess.set_ask(prompt)
            except Exception:  # noqa: BLE001 部分后端不支持 prompt
                pass
        _WORKER_STATE["prompt"] = prompt

    hotwords = task.get("hotwords") or ""
    if hotwords != _WORKER_STATE.get("hotwords"):
        _set_hotwords(sess, hotwords)
        _WORKER_STATE["hotwords"] = hotwords

    start, end = float(task["start"]), float(task["end"])
    seg_len = max(end - start, 0.01)
    pcm = _read_wav_mono_16k(task["wav"], start, end)
    if pcm.size == 0:
        return {"segments": [], "text": "", "asr_sec": 0.0,
                "duration": seg_len, "language": ""}

    t0 = time.perf_counter()
    try:
        raw = sess.transcribe(pcm, sample_rate=16000, language=task["lang"])
    except Exception as e:  # noqa: BLE001 交给主进程按片补跑
        raise CrispAsrError(f"转写失败：{e}") from e
    asr_sec = time.perf_counter() - t0

    segments = []
    for seg in raw or []:
        text = (getattr(seg, "text", "") or "").strip()
        if not text:
            continue
        segments.append({
            "start": float(getattr(seg, "start", 0.0) or 0.0) + start,
            "end": float(getattr(seg, "end", 0.0) or 0.0) + start,
            "text": text,
        })
    try:
        detected = sess.detected_language() or ""
    except Exception:  # noqa: BLE001
        detected = ""
    _log.info("ASR 片 %.1f~%.1f 秒完成：ASR %.2fs（RTF %.3f）| %d 段 chunk",
              start, end, asr_sec, asr_sec / seg_len, len(segments))
    return {"segments": segments,
            "text": "".join(s["text"] for s in segments),
            "asr_sec": asr_sec, "duration": seg_len, "language": detected}


def _align_worker(task: dict) -> dict:
    """CPU 池 worker：只跑对齐。

    进来先把本进程的推理后端钉到 CPU。crispasr 的后端是进程级全局状态，
    不钉的话子进程会按 auto 走显卡，两个池一起抢 GPU 比串行还慢。强制 CPU
    的分支不探测 Vulkan 设备，所以这一步几乎没有开销。
    """
    cli = _WORKER_STATE.get("cli")
    if cli is None:
        cli = crispasr_client()
        _WORKER_STATE["cli"] = cli
    if not _WORKER_STATE.get("cpu_pinned"):
        configure_gpu("cpu")
        _WORKER_STATE["cpu_pinned"] = True

    return cli._align_piece(
        wav_path=task["wav"], start=float(task["start"]), end=float(task["end"]),
        text=task.get("text") or "",
        chunk_segments=task.get("chunk") or [],
        aligner_filename=task["aligner"],
        depth=int(task.get("depth") or 0),
        threads=task.get("threads"))


def _wav_duration(path: str) -> float:
    """返回 wav 时长（秒）。"""
    try:
        with wave.open(path, "rb") as w:
            sr = w.getframerate() or 16000
            return w.getnframes() / float(sr)
    except (wave.Error, OSError) as e:
        raise CrispAsrError(f"读取音频失败：{e}") from e


def _read_wav_mono_16k(path: str, start_sec: float = 0.0,
                       end_sec: Optional[float] = None) -> np.ndarray:
    """读 wav 为 float32 单声道。ffmpeg 已保证 16k/mono/s16le，这里只做类型转换。

    可指定时间范围（秒），用于长音频分片读取，避免整段一次性进内存。
    """
    try:
        with wave.open(path, "rb") as w:
            channels = w.getnchannels()
            width = w.getsampwidth()
            sr = w.getframerate() or 16000
            total_frames = w.getnframes()
            start_frame = max(0, int(start_sec * sr))
            end_frame = total_frames if end_sec is None else min(total_frames, int(end_sec * sr))
            if start_frame >= end_frame:
                return np.zeros(0, dtype=np.float32)
            w.setpos(start_frame)
            frames = w.readframes(end_frame - start_frame)
    except (wave.Error, OSError) as e:
        raise CrispAsrError(f"读取音频失败：{e}") from e

    if width != 2:
        raise CrispAsrError(f"仅支持 16bit PCM wav，当前位宽 {width * 8}bit")
    pcm = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    if channels > 1:
        # 多声道降混为单声道（正常情况下 ffmpeg 已处理）
        pcm = pcm.reshape(-1, channels).mean(axis=1)
    return pcm


def _guess_backend(filename: str) -> Optional[str]:
    """按文件名推断 crispasr 后端标识。返回 None 交给库自行检测。"""
    name = (filename or "").lower()
    if name.startswith("qwen3-asr") or "qwen3-asr" in name:
        return "qwen3"
    if name.startswith("qwen3-forced-aligner"):
        return "qwen3"      # 对齐模型单独走 align_words，不走 transcribe
    if name.startswith("ggml-") or name.startswith("whisper"):
        return "whisper"
    return None


# ── 强制对齐：文本预处理与字幕段重组 ──────────────────────
_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")
# 句末标点：遇到即断一条字幕
_HARD_BREAK = set("。！？!?…\n")
# 逗号类：仅在当前段已经偏长时才断，避免字幕碎成两三个字
_SOFT_BREAK = set("，、；：,;:")
# 任意标点：切点刚好掐在上限时要看下一个是不是它，是的话把标点让进本行
_ANY_BREAK = _HARD_BREAK | _SOFT_BREAK


def _space_cjk(text: str) -> str:
    """汉字逐字加空格，英文与数字保持整词。

    CrispASR 的 C++ 对齐端按空格切词，中文整句没空格会被当成一个词，
    结果就是只有一个时间点、等于没有字级时间轴。
    """
    out: list[str] = []
    for ch in text:
        if _CJK_RE.match(ch):
            out.append(f" {ch} ")
        else:
            out.append(ch)
    return re.sub(r"\s+", " ", "".join(out)).strip()


def _tidy_join(text: str) -> str:
    """清理对齐分词引入的空格。

    送进 align_words 前我们把汉字逐字加了空格，返回的每个字也是独立词元，
    直接拼回来会变成「你 好 啊，这 是」。这里只删除「两侧均为中文/中文标点」
    之间的空格，中英之间的空格保留（"OK 这件事" 读起来更自然）。
    """
    cjk = r"[\u4e00-\u9fff\u3400-\u4dbf。，、；：！？…“”‘’（）《》【】]"
    t = re.sub(rf"(?<={cjk})[ \t]+(?={cjk})", "", text)
    # 中文标点前后多余空格也一并收掉
    t = re.sub(r"[ \t]+(?=[。，、；：！？…])", "", t)
    return t.strip()


def _trim_boundary_repeat(prev: list[dict], new: list[dict],
                          max_k: int = 4, tol: float = 1.0) -> int:
    """削掉相邻两片在切点处各补一遍的重复词。

    ★ 分片转写时前后两片都会把跨切点的词补全：前片结尾收成「…这种感觉。」，
    后片开头又从「感觉的话」起，拼回来就成了「这种感觉」+「感觉的话」。实测
    720.42 秒处重复 2 字、时间轴重叠 0.04 秒；858.70 秒处「核心功能」重复 4 字。

    比对前先把前片尾部的句读剥掉（前片会把「。」补上，后片不会带），再在
    2~4 字窗口里找最长重叠；只在时间上确实相顶（后片起点不晚于前片终点 +
    tol）时才裁，避免把正常接续的「的」「我们」误当重复删掉。
    返回裁掉的字数（0 表示未触发）。
    """
    if not prev or not new:
        return 0
    last, first = prev[-1], new[0]
    if float(first.get("start", 0.0)) > float(last.get("end", 0.0)) + tol:
        return 0
    punct = "。，、；：！？…,.;:!? \t　"
    tail = _tidy_join(str(last.get("text", ""))).rstrip(punct)
    head = _tidy_join(str(first.get("text", ""))).lstrip(punct)
    for k in range(min(max_k, len(tail), len(head)), 1, -1):
        if tail[-k:] != head[:k]:
            continue
        rest = _tidy_join(head[k:])
        if not rest:
            # 后片整段都是重复内容，直接丢弃这一段
            new.pop(0)
        else:
            span = max(0.0, float(first.get("end", 0.0))
                       - float(first.get("start", 0.0)))
            first["text"] = rest
            # 削掉的字原本占着片头，起点按比例后移，避免这行从切点之前开始
            first["start"] = round(
                float(first.get("start", 0.0)) + span * k / max(1, len(head)), 2)
        _log.info("切点重复已裁 %d 字：%s（后片剩「%s」）",
                  k, tail[-k:], rest or "整段移除")
        return k
    return 0


def _trim_all_repeats(segments: list[dict], tol: float = 0.8) -> int:
    """对整份字幕做一次相邻行重复清理（含片内相邻行，不只是片边界）。

    片边界由切片产生（前后片各补一遍），片内相邻行也可能出现同一种重复：
    断句把「…核心功能。」和「核心功能是什么？」切成两行，读起来仍是重一遍。
    这里统一按 _trim_boundary_repeat 的规则处理，返回总裁剪字数。
    """
    total = 0
    i = len(segments) - 1
    while i >= 1:
        cur = [segments[i]]
        k = _trim_boundary_repeat([segments[i - 1]], cur, tol=tol)
        if k:
            total += k
            if cur:
                segments[i] = cur[0]
            else:
                segments.pop(i)
        i -= 1
    if total:
        _log.info("相邻行重复共裁 %d 字，剩余 %d 段", total, len(segments))
    return total


def _trim_long_repeat(segments: list[dict], min_dup: int = 15) -> int:
    """裁掉「整段把前面若干行又念一遍」的长重复。

    强制对齐失败后兜底重对齐时，若某个子窗口只能拿回整片文本，就会出现
    一行 10 秒以上、开头整段重复前面几行内容的长行（历史实测 15 处，重复
    前缀 32~87 字）。相邻行去重只看上一行、窗口最多 4 字，抓不到这种跨多
    行的长重复，这里单独按「前文尾部 = 本行开头」做一次前缀裁剪。
    返回裁掉的总字数。
    """
    if len(segments) < 2:
        return 0
    norm = lambda x: re.sub(r"[^\w\u4e00-\u9fff]", "", x or "")
    total = 0
    tail = ""
    for seg in segments:
        text = str(seg.get("text", "") or "")
        cur = norm(text)
        if cur and len(cur) >= min_dup:
            k = 0
            for kk in range(min(len(cur), len(tail), 600), min_dup - 1, -1):
                if tail.endswith(cur[:kk]):
                    k = kk
                    break
            if k:
                # 按字数比例定位原文里第 k 个有效字之后的位置
                cnt = 0
                pos = 0
                for i, ch in enumerate(text):
                    if re.match(r"[\w\u4e00-\u9fff]", ch):
                        cnt += 1
                    if cnt >= k:
                        pos = i + 1
                        break
                rest = text[pos:].strip()
                span = max(0.0, float(seg.get("end", 0.0))
                           - float(seg.get("start", 0.0)))
                if rest:
                    seg["text"] = rest
                else:
                    seg["text"] = ""
                total += k
                _log.info("长重复已裁 %d 字（%.1f~%.1f 秒这一段）", k,
                          float(seg.get("start", 0.0)),
                          float(seg.get("end", 0.0)))
                cur = norm(seg["text"])
        tail = (tail + cur)[-3000:]
    segments[:] = [s for s in segments if str(s.get("text", "")).strip()]
    if total:
        _log.info("长重复共裁 %d 字，剩余 %d 段", total, len(segments))
    return total


# ── 引擎幻觉剔除 ─────────────────────────────────────────
# 中文素材上模型会补出训练语料里的英文字幕句（Good. Then, through the large
# model, based on your RAG. / That's good.），也会把中文语音翻译成英文再输出。
# 前者与课程内容毫无关系，是噪声；后者是有效内容，删了就丢信息。判据必须只打
# 前者：命中幻觉模板句式，或整簇都是零碎口水词。
_HALLUC_PATTERNS = re.compile(
    r"based on your|thank(?:s| you) for watching|please subscribe|"
    r"like and subscribe|see you next time|good[.,]? then|that'?s good|"
    r"is jason|is mark|we use this standard framework|amara\.org|字幕",
    re.I)
# 零碎口水英文：整簇每个词都在表里才删。术语（Function Calling、RAG、
# DeepSeek）不在表里，讲师的短英文回答也不会全是这些词。
_IDLE_WORDS = frozenset("""
ok okay good yeah yes no well so then right thank thanks bye ah oh
""".split())
_EN_WORD_RE = re.compile(r"[A-Za-z][A-Za-z'\u2019\-]*")
_SENT_END = set(".!?。！？…")


def _drop_foreign_hallucinations(segments: list[dict],
                                 min_cjk_ratio: float = 0.6,
                                 max_idle_sec: float = 4.0,
                                 max_idle_words: int = 3) -> int:
    """剔除中文素材里被引擎凭空补出的英文噪声段，返回删掉的段数。

    先要求全文汉字占非空白字符 >= min_cjk_ratio（纯英文素材一律不动），
    再按簇判定，命中任一条件才删：
    1. 命中幻觉模板句式（based on your …／That's good／Is Jason 之类）
    2. 整簇时长 <= max_idle_sec 且词数 <= max_idle_words，且每个词都是口水词
    句子被中文段截断时（簇首带前导空格、簇末不带句末标点）一律不删，否则会
    留下「产品经理有不同的 / 然后 t to be a most」这种断口。
    """
    if not segments:
        return 0
    joined = "".join(x.get("text") or "" for x in segments)
    total = len(re.sub(r"\s+", "", joined))
    cjk = len(_CJK_RE.findall(joined))
    if not total or cjk / float(total) < min_cjk_ratio:
        return 0

    drop = set()
    i = 0
    n = len(segments)
    while i < n:
        text = segments[i].get("text") or ""
        if _CJK_RE.search(text) or not _EN_WORD_RE.search(text):
            i += 1
            continue
        # 一句话常被对齐器切成好几段，往前吃连续的纯英文段一起判
        j = i
        while j < n:
            t = segments[j].get("text") or ""
            if _CJK_RE.search(t) or not _EN_WORD_RE.search(t):
                break
            j += 1
        head_raw = segments[i].get("text") or ""
        tail_raw = (segments[j - 1].get("text") or "").strip()
        if head_raw[:1].isspace() or not tail_raw or tail_raw[-1] not in _SENT_END:
            i = j
            continue
        merged = " ".join((segments[k].get("text") or "").strip()
                          for k in range(i, j))
        words = _EN_WORD_RE.findall(merged)
        try:
            dur = (float(segments[j - 1].get("end") or 0.0)
                   - float(segments[i].get("start") or 0.0))
        except (TypeError, ValueError):
            dur = 0.0
        hit_tpl = bool(_HALLUC_PATTERNS.search(merged))
        idle = (dur <= max_idle_sec and 0 < len(words) <= max_idle_words
                and all(w.lower().strip(".,!?") in _IDLE_WORDS for w in words))
        if hit_tpl or idle:
            _log.info("剔除引擎幻觉英文段：%.1f-%.1f 秒，%d 段，%r",
                      segments[i].get("start") or 0.0,
                      segments[j - 1].get("end") or 0.0,
                      j - i, merged[:120])
            drop.update(range(i, j))
        i = j

    if drop:
        segments[:] = [x for k, x in enumerate(segments) if k not in drop]
    return len(drop)


def _chunk_text(text: str, max_chars: int = 18) -> list[str]:
    """按标点优先把长文本切成不超过 max_chars 左右的行。"""
    breaks = _HARD_BREAK | _SOFT_BREAK
    pieces: list[str] = []
    buf = ""
    for ch in text:
        buf += ch
        if ch in breaks and len(buf) >= max(6, int(max_chars * 0.6)):
            pieces.append(buf)
            buf = ""
        elif len(buf) >= max_chars + 4:
            pieces.append(buf)
            buf = ""
    if buf:
        pieces.append(buf)
    merged: list[str] = []
    for piece in pieces:
        if merged and len(piece) < 6 and len(merged[-1]) + len(piece) <= max_chars + 4:
            merged[-1] += piece
        else:
            merged.append(piece)
    return [m for m in merged if m.strip()]


def _split_long_segments(segments: list[dict], max_chars: int = 18,
                         max_dur: float = 8.0) -> int:
    """把兜底长段切成正常长度的字幕行，时间按字数比例摊开。

    对齐失败退回 ASR chunk 时，一个段常常跨十几秒、上百字，界面上一次蹦出
    一大屏。这里只处理超长段（时长 > max_dur 或字数 > 1.6 倍 max_chars），
    已对齐的正常段不受影响。无字级时间只能按字数比例分配，误差在可接受
    范围内，好过一次刷出一屏。
    返回新增的行数。
    """
    out: list[dict] = []
    added = 0
    for seg in segments:
        text = str(seg.get("text", "") or "")
        st = float(seg.get("start", 0.0) or 0.0)
        en = float(seg.get("end", 0.0) or 0.0)
        dur = max(0.0, en - st)
        if not text or (dur <= max_dur and len(text) <= int(max_chars * 1.6)):
            out.append(seg)
            continue
        pieces = _chunk_text(text, max_chars)
        if len(pieces) <= 1:
            out.append(seg)
            continue
        total = max(1, sum(len(x) for x in pieces))
        cur = st
        for idx, piece in enumerate(pieces):
            share = dur * len(piece) / total
            end = en if idx == len(pieces) - 1 else min(en, cur + share)
            out.append({"start": round(cur, 2), "end": round(end, 2),
                        "text": piece})
            cur = end
        added += len(pieces) - 1
    segments[:] = out
    return added


def _split_text_at(segments: list[dict], mid: float) -> tuple[str, str]:
    """把一份已转写文本按时间点 mid 切成左右两份。

    用于对齐失败后复用原片 ASR 文本：子片只需要重新对齐，不必重跑 ASR。
    跨过 mid 的那一段按字数比例分配（中文按字符切，对齐器会重新分配
    词级时间），切成两份空文本时返回空串，调用方据此退回整段重跑。
    """
    left: list[str] = []
    right: list[str] = []
    for seg in segments:
        text = str(seg.get("text", "") or "")
        if not text:
            continue
        start = float(seg.get("start", 0.0) or 0.0)
        end = float(seg.get("end", 0.0) or 0.0)
        if end <= mid:
            left.append(text)
        elif start >= mid:
            right.append(text)
        else:
            span = max(end - start, 0.01)
            cut = int(round(len(text) * (mid - start) / span))
            cut = max(0, min(len(text), cut))
            left.append(text[:cut])
            right.append(text[cut:])
    return "".join(left).strip(), "".join(right).strip()


def _clip_segments(segments: list[dict], lo: float, hi: float) -> list[dict]:
    """取出落在 [lo, hi] 内的段落，并把越界的起止时间夹回来。"""
    out: list[dict] = []
    for seg in segments:
        start = float(seg.get("start", 0.0) or 0.0)
        end = float(seg.get("end", 0.0) or 0.0)
        if end <= lo or start >= hi:
            continue
        out.append({"start": round(max(start, lo), 2),
                    "end": round(min(end, hi), 2),
                    "text": seg.get("text", "")})
    return out


def _slice_segments(segments: list[dict], lo: float, hi: float) -> list[dict]:
    """取出落在 [lo, hi] 内的内容，跨界的段按时间比例切文本。

    与 _clip_segments 的关键区别：_clip_segments 只把起止时间夹回窗口，不动
    文本。一个覆盖整片的 chunk 被夹进后半窗口后，会把前半已经输出过的字
    整段搬进后半，听感上就是「隔一会儿又重念一大段」。这里按时间比例切
    文本，保证窗口内拿到的字与时间严格对应，宁可粗一点也不重复。
    """
    out: list[dict] = []
    if hi <= lo:
        return out
    for seg in segments:
        s = float(seg.get("start", 0.0) or 0.0)
        e = float(seg.get("end", 0.0) or 0.0)
        text = str(seg.get("text", "") or "")
        if not text or e <= lo or s >= hi:
            continue
        cs, ce = max(s, lo), min(e, hi)
        if cs <= s + 1e-6 and ce >= e - 1e-6:
            out.append({"start": round(cs, 2), "end": round(ce, 2), "text": text})
            continue
        span = max(e - s, 0.01)
        n = len(text)
        a = max(0, min(n, int(round(n * (cs - s) / span))))
        b = max(a, min(n, int(round(n * (ce - s) / span))))
        piece = text[a:b].strip()
        if piece:
            out.append({"start": round(cs, 2), "end": round(ce, 2), "text": piece})
    return out


def _iter_aligned_tokens(words):
    """把对齐器返回的词元展开成「汉字单字 / 英文数字整词 / 单个标点」。

    ★ 对齐器的返回值不可直接当字符用：实测 Qwen3-ForcedAligner 回来的
    text 形如 ' 好，'、' 课，'、' 大 家'——带前导空格、标点粘在字屁股上，
    偶尔还会把两个字并成一个词元。直接 `t in _HARD_BREAK` 永远不成立，
    断句只剩 18 字 / 8 秒两条硬阈值，字幕全部切在句子中间（实测行末句末
    标点率仅 13.8%）。这里统一炸成单字符后，断句规则才真正生效。
    时间按字符数在原词元区间内均分，误差在 0.1 秒量级。

    生成 (text, start, end)，text 保留英文词前的那个空格，供 _tidy_join 用。
    """
    for w in words:
        raw = getattr(w, "text", "") or ""
        body = raw.strip()
        if not body:
            continue
        ws = float(getattr(w, "start", 0.0) or 0.0)
        we = float(getattr(w, "end", 0.0) or 0.0)
        lead_space = raw[:1].isspace()

        parts: list[str] = []
        acc = ""
        for c in body:
            if c.isspace():
                continue
            if _CJK_RE.match(c):
                if acc:
                    parts.append(acc)
                    acc = ""
                parts.append(c)
            elif c.isalnum():
                acc += c
            else:                     # 中文/英文标点各自独立成 token
                if acc:
                    parts.append(acc)
                    acc = ""
                parts.append(c)
        if acc:
            parts.append(acc)
        if not parts:
            continue

        total_chars = sum(len(p) for p in parts) or 1
        step = max(we - ws, 0.0) / total_chars
        cursor = ws
        for idx, p in enumerate(parts):
            s = cursor
            cursor = s + step * len(p)
            yield ((" " + p) if (idx == 0 and lead_space) else p), s, cursor


def _splits_word(joined: str, next_text: str) -> bool:
    """断点是否落在连续英文/数字词串中间（切了整词或连着的词组）。

    对齐器已把 alnum 连续体并成整词，所以两侧同时是英文字母/数字，就意味着
    断点卡在「Crisp ASR」「Qwen3-ASR」这类词串中间，读起来最别扭。
    """
    cur = (joined or "").rstrip()
    nxt = (next_text or "").lstrip()
    if not cur or not nxt:
        return False
    a, b = cur[-1], nxt[0]
    return a.isascii() and b.isascii() and a.isalnum() and b.isalnum()


def _segments_from_aligned(words, max_chars: Optional[int] = None,
                           max_duration: Optional[float] = None) -> list[dict]:
    """把字级时间轴重组成字幕友好的分段。

    断句规则：
    - 遇到句末标点（。！？…）必断
    - 每段字数以 max_chars 为标准，但按语义浮动（最多到标准的 135%）：
      到标准字数时若近处（≤4 个词元）就是标点，让到标点再断；若断点会劈开
      连续英文/数字词串，继续等到词串结束
    - 每段时长达到 max_duration 秒也要断，超过 1.5 倍时长上限时不再迁就
    逗号类软标点只在段已偏长（超过 max_chars 的 6 成）时才断，避免字幕过碎。

    两个阈值缺省从 settings.transcribe.subtitle_max_chars / _max_duration 读，
    用户可据此在「段更细」与「一句完整」之间取舍。
    """
    if max_chars is None or max_duration is None:
        cfg = get_config()
        if max_chars is None:
            max_chars = int(cfg.get("transcribe.subtitle_max_chars", 18) or 18)
        if max_duration is None:
            max_duration = float(cfg.get("transcribe.subtitle_max_duration", 8.0) or 8.0)
    max_chars = max(6, int(max_chars))
    max_duration = max(1.0, float(max_duration))

    # 字数只作「标准」，实际允许按语义浮动：到标准字数时不立刻下刀，先看
    # 近处有没有标点可以顺手收尾（句子更完整），或断点会不会把一串连着的
    # 英文/数字词劈成两半（"Crisp ASR" 切成 "Crisp" + "ASR" 最难读）。
    # 浮动上限取标准的 35%，兜住极端情况仍然断开。
    float_limit = max_chars + max(2, int(round(max_chars * 0.35)))

    segs: list[dict] = []
    buf: list[str] = []
    start: Optional[float] = None
    end: Optional[float] = None

    def flush() -> None:
        nonlocal buf, start, end
        if buf:
            text = _tidy_join("".join(buf))
            if text:
                segs.append({"start": round(start or 0.0, 2),
                             "end": round(end or start or 0.0, 2), "text": text})
        buf, start, end = [], None, None

    toks = list(_iter_aligned_tokens(words))
    for idx, (t, ws, we) in enumerate(toks):
        if start is None:
            start = ws
        end = we
        buf.append(t)

        joined = _tidy_join("".join(buf))
        n = len(joined)
        dur = (end or 0.0) - (start or 0.0)
        tc = t.strip()
        is_hard = tc in _HARD_BREAK
        is_soft = tc in _SOFT_BREAK and n >= max_chars * 0.6

        if not (is_hard or is_soft) and (n >= max_chars or dur >= max_duration):
            ahead = 0
            hit_break = False
            for j in range(idx + 1, min(idx + 5, len(toks))):
                nt = toks[j][0].strip()
                ahead += len(nt)
                if nt and nt in _ANY_BREAK:
                    hit_break = True
                    break
            nxt = toks[idx + 1][0] if idx + 1 < len(toks) else ""
            # ① 让到标点：后面几字内就是标点，且总长仍在浮动上限内
            if hit_break and n + ahead <= float_limit + 2:
                continue
            # ② 不劈词：断点落在连续英文/数字词串中间，且仍在浮动上限、时长
            #    也没超太多时，继续等到词串结束
            if (n < float_limit and dur < max_duration * 1.5
                    and _splits_word(joined, nxt)):
                continue

        if is_hard or is_soft or n >= max_chars or dur >= max_duration:
            flush()

    flush()
    return segs


class CrispAsrClient:
    """进程内模型会话管理。Session 加载较慢，按模型缓存复用。"""

    def __init__(self) -> None:
        self._sessions: dict[str, object] = {}
        self._lock = threading.Lock()
        # 正在跑的进程池集合，供 abort_running 强杀
        self._pools: set = set()
        # 进程级取消信号：置位后各片循环立刻跳出，进程池被强杀
        self._abort = threading.Event()
        # 进程池里正在用的模型名 -> 引用计数。模型由 worker 子进程加载，
        # 父进程 _sessions 永远是空的，光看它会一直报「未加载模型」。
        self._pool_models: dict[str, int] = {}
        self._pool_lock = threading.Lock()

    # ── 取消 ────────────────────────────────────────────
    def abort_running(self) -> int:
        """中止正在跑的转写。返回被强杀的进程池数量。

        用户点「停止转写」时由上层调用：先置 abort 标志让片循环尽快跳出，
        再把 worker 子进程杀掉。只置标志不够——单片推理在子进程里跑，
        没有任何可中断点；只落任务状态更不够，进程照跑，CPU 不降。
        """
        self._abort.set()
        pools = list(self._pools)
        for ex in pools:
            _kill_pool(ex)
        _log.info("已中止 %d 个转写进程池", len(pools))
        return len(pools)

    def clear_abort(self) -> None:
        """复位取消信号。每次新转写开始前调用。"""
        self._abort.clear()

    # ── 进程池模型登记 ──────────────────────────────────
    def _hold_pool_models(self, filenames) -> None:
        """进程池建好后登记它要用的模型，供界面判断「已加载」。"""
        with self._pool_lock:
            for fn in filenames:
                if fn:
                    self._pool_models[fn] = self._pool_models.get(fn, 0) + 1

    def _release_pool_models(self, filenames) -> None:
        """进程池关闭后注销。计数归零才移除，同名池可并存。"""
        with self._pool_lock:
            for fn in filenames:
                if not fn:
                    continue
                left = self._pool_models.get(fn, 0) - 1
                if left > 0:
                    self._pool_models[fn] = left
                else:
                    self._pool_models.pop(fn, None)

    def _cancelled(self, cancel_check) -> bool:
        """是否已取消。cancel_check 为上层传入的 `() -> bool` 谓词。"""
        if self._abort.is_set():
            return True
        if cancel_check is None:
            return False
        try:
            return bool(cancel_check())
        except Exception:  # noqa: BLE001 谓词异常不能拖垮转写
            return False

    def _raise_if_cancelled(self, cancel_check) -> None:
        if not self._cancelled(cancel_check):
            return
        for ex in list(self._pools):
            _kill_pool(ex)
        raise CrispAsrCancelled("转写已取消")

    # ── 库可用性 ────────────────────────────────────────
    @staticmethod
    def available() -> bool:
        try:
            import crispasr  # noqa: F401
            return True
        except Exception:  # noqa: BLE001
            return False

    @staticmethod
    def version() -> str:
        try:
            import crispasr
            return str(getattr(crispasr, "__version__", "?"))
        except Exception:  # noqa: BLE001
            return ""

    @staticmethod
    def backends() -> list[str]:
        try:
            from crispasr import Session
            return list(Session.available_backends())
        except Exception:  # noqa: BLE001
            return []

    # ── 模型定位 ────────────────────────────────────────
    def resolve_model(self, filename: str):
        from app.i18n import t

        if not filename:
            raise CrispAsrError(t("未指定模型文件"))
        if Path(filename).is_absolute():
            p = Path(filename)
            if p.is_file() and paths.owns_path(p):
                return p
            raise CrispAsrError(
                t("模型必须位于 {p1} 内，拒绝使用：{p2}", p1=paths.app_root(), p2=p)
            )
        cand = paths.models_dir() / filename
        if cand.is_file():
            return cand
        raise CrispAsrError(t("找不到模型文件：{p1}", p1=cand))

    # ── 会话 ────────────────────────────────────────────
    def _session(self, filename: str):
        """懒加载并缓存 Session。同一模型只加载一次。"""
        if not self.available():
            raise CrispAsrUnavailable(
                "未安装 crispasr 库。请执行："
                "pip install crispasr --extra-index-url "
                "https://crispstrobe.github.io/CrispASR/whl/vulkan/")

        with self._lock:
            sess = self._sessions.get(filename)
            if sess is not None:
                return sess

            from crispasr import Session

            model_path = self.resolve_model(filename)
            from app.infra.threads import resolve_threads

            threads = resolve_threads()
            backend = _guess_backend(filename)
            # 进程级 GPU 偏好必须在打开会话之前设定
            gpu = configure_gpu()
            use_gpu = bool(gpu["use_gpu"])

            _log.info("加载 CrispASR 模型 %s（backend=%s, 硬件=%s, 线程=%d）",
                      model_path.name, backend, gpu["reason"], threads)
            try:
                sess = Session(
                    str(model_path),
                    n_threads=threads,
                    backend=backend,
                    use_gpu=use_gpu,
                    n_gpu_layers=99 if use_gpu else 0,
                )
            except Exception as e:  # noqa: BLE001
                # GPU 初始化失败时再退一次纯 CPU，避免整体不可用
                if use_gpu:
                    _log.warning("GPU 加载失败（%s），回退 CPU 重试", e)
                    try:
                        import crispasr as _cr
                        _cr.set_gpu_backend("")
                        _GPU_STATE.update(use_gpu=False,
                                          reason=f"GPU 加载失败已回退 CPU：{e}")
                        sess = Session(
                            str(model_path),
                            n_threads=threads,
                            backend=backend,
                            use_gpu=False,
                            n_gpu_layers=0,
                        )
                    except Exception as e2:  # noqa: BLE001
                        raise CrispAsrError(f"加载模型失败：{e2}") from e2
                else:
                    raise CrispAsrError(f"加载模型失败：{e}") from e

            self._sessions[filename] = sess
            return sess

    def close_all(self) -> None:
        with self._lock:
            n = len(self._sessions)
            for s in self._sessions.values():
                try:
                    s.close()
                except Exception:
                    pass
            self._sessions.clear()

        # 对齐模型由 crispasr 库按进程缓存，Python 侧的 Session.close() 管不到。
        # 不显式释放，转写结束后那 940MB 权重与 KV cache 会一直常驻，
        # 表现为「队列跑完了内存只降一点点」。
        try:
            import crispasr

            free = getattr(crispasr, "free_aligner_cache", None)
            if free is not None:
                try:
                    free()
                except TypeError:
                    free(None)
                _log.info("已释放 %d 个模型会话与强制对齐缓存", n)
            else:
                _log.info("已释放 %d 个模型会话（当前库无对齐缓存接口）", n)
        except Exception as e:  # noqa: BLE001
            _log.warning("释放对齐缓存失败：%s", e)

    # ── 转写 ────────────────────────────────────────────
    def transcribe(self, wav_path: str, model_filename: str, language="auto",
                   prompt="", aligner_filename="", on_slice=None,
                   hotwords="", cancel_check=None, on_repair=None) -> dict:
        """转写入口：整趟期间登记模型，供界面判断「已加载」。

        池内登记只覆盖池存活的那段；池关闭后主进程补跑失败的片、以及对齐失败块
        的补齐仍在占着引擎，那两段没有登记会让界面掉回「未加载模型」、按钮错成
        「启动服务」。所以在入口统一登记一次，出口注销，与池内的引用计数叠加。
        """
        held = [f for f in (model_filename, aligner_filename) if f]
        self._hold_pool_models(held)
        try:
            return self._transcribe_impl(
                wav_path=wav_path, model_filename=model_filename,
                language=language, prompt=prompt,
                aligner_filename=aligner_filename, on_slice=on_slice,
                hotwords=hotwords, cancel_check=cancel_check,
                on_repair=on_repair)
        finally:
            self._release_pool_models(held)

    def _transcribe_impl(self, wav_path: str, model_filename: str, language="auto",
                         prompt="", aligner_filename="", on_slice=None,
                         hotwords="", cancel_check=None, on_repair=None) -> dict:
        """转写，返回 verbose_json 兼容字典（含分段与时间轴）。

        qwen3 后端的 SessionSegment 只有约 30 秒的 chunk 级时间轴，做字幕不可用。
        若提供 aligner_filename（Qwen3-ForcedAligner），则再做一次强制对齐，
        把结果重组成 5-10 秒级的字幕段；对齐失败时安全退回 chunk 级分段。

        超过 _SLICE_SEC 秒的音频按片处理：切点在主进程一次算完（_plan_slices），
        片与片之间没有数据依赖，走进程池并行。单进程内多线程会在
        sess.transcribe 处 access violation（Vulkan 上下文不能跨线程），
        所以并行必须是独立进程。
        单片内对齐失败时把该片二分（30 → 15 → 7.5 秒）：先复用原片 ASR 文本
        只在两个子区间补对齐，救不回来才重跑子片。

        on_slice：可选回调 (已处理音频秒, 总音频秒)，每片处理完调用一次，
        供上层做真实进度上报。

        on_repair：可选回调 (已补齐块数, 待补齐块数)，主片跑完后的收尾补跑阶段
        （对齐失败块二分重跑、ASR 失败片主进程补跑）每完成一块调用一次。没有
        补跑就一次都不会调用，上层据此决定要不要显示这条进度。

        cancel_check：可选谓词 `() -> bool`，True 表示用户已请求停止。
        每个片完成时检查，命中即强杀进程池并抛 CrispAsrCancelled。
        """
        # 新任务的取消信号必须是干净的，否则上一次取消会把这一次带死
        self.clear_abort()

        # 语言：crispasr 用 None 表示自动检测
        lang = None if (not language or language == "auto") else language

        total = _wav_duration(wav_path)
        plan = _plan_slices(wav_path, total)
        stats = {"slice_total": len(plan), "fail_blocks": 0,
                 "split_blocks": 0, "split_reuse": 0, "repair_blocks": 0}

        workers = min(resolve_slice_workers(), len(plan))
        # 对齐流水线需要对齐器，且片数太少时起两个进程池的开销盖过收益
        align_workers = resolve_align_workers(workers)
        use_pipeline = (bool(aligner_filename)
                        and len(plan) >= _PIPELINE_MIN_SLICES
                        and align_workers >= 1)
        if use_pipeline:
            try:
                segments, align_source, detected = self._transcribe_pipeline(
                    workers=workers, align_workers=align_workers,
                    wav_path=wav_path, model_filename=model_filename,
                    lang=lang, prompt=prompt, hotwords=hotwords,
                    aligner_filename=aligner_filename, plan=plan,
                    on_slice=on_slice, stats=stats, total=total,
                    cancel_check=cancel_check, on_repair=on_repair)
            except CrispAsrCancelled:
                raise  # 取消不是「池子起不来」，不能退回重跑
            except Exception as e:  # noqa: BLE001 池子起不来就退回片级并行
                _log.warning("对齐流水线不可用（%s），退回片级并行", e)
                use_pipeline = False

        if not use_pipeline:
            align_workers = 0
            if workers > 1:
                segments, align_source, detected = self._transcribe_parallel(
                    workers=workers, wav_path=wav_path,
                    model_filename=model_filename, lang=lang, prompt=prompt,
                    hotwords=hotwords,
                    aligner_filename=aligner_filename, plan=plan,
                    on_slice=on_slice, stats=stats, total=total,
                    cancel_check=cancel_check)
            else:
                segments, align_source, detected = self._transcribe_serial(
                    wav_path=wav_path, model_filename=model_filename, lang=lang,
                    prompt=prompt, hotwords=hotwords,
                    aligner_filename=aligner_filename, plan=plan,
                    on_slice=on_slice, stats=stats, total=total,
                    cancel_check=cancel_check)

        _trim_all_repeats(segments)
        _trim_long_repeat(segments)
        segments = [s for s in segments if (s.get("text") or "").strip()]
        _drop_foreign_hallucinations(segments)
        _split_long_segments(segments)
        text = "".join(s["text"] for s in segments)
        _log.info("转写完成：%d 片 / %d 进程%s | 对齐失败 %d，二分救回 %d"
                  "（其中复用文本 %d）| %d 个字幕段 | 对齐来源 %s",
                  stats["slice_total"], workers,
                  (f" + 对齐池 {align_workers} 进程" if align_workers else ""),
                  stats["fail_blocks"], stats["split_blocks"],
                  stats["split_reuse"], len(segments), align_source or "chunk")
        return {
            "text": text,
            "segments": segments,
            "engine": "crispasr",
            "language": detected or (lang or "auto"),
            "align_source": align_source or "chunk",
            "align_fail_blocks": stats["fail_blocks"],
            "align_split_blocks": stats["split_blocks"],
            "align_split_reuse": stats["split_reuse"],
            "repair_blocks": stats.get("repair_blocks", 0),
            "slice_total": stats["slice_total"],
            "slice_workers": workers,
            "align_workers": align_workers,
            "pipeline": bool(align_workers),
        }

    def _transcribe_serial(self, wav_path: str, model_filename: str, lang,
                           prompt: str, hotwords: str,
                           aligner_filename: str, plan, on_slice,
                           stats: dict, total: float, cancel_check=None
                           ) -> tuple[list[dict], str, str]:
        """单进程逐片转写。算力只够一个模型实例时走这里。"""
        sess = self._session(model_filename)
        if prompt:
            try:
                sess.set_ask(prompt)
            except Exception:  # noqa: BLE001 部分后端不支持 prompt
                pass
        _set_hotwords(sess, hotwords)
        segments: list[dict] = []
        align_source = ""
        for start, end in plan:
            self._raise_if_cancelled(cancel_check)
            # 串行模式整片跑在本进程里，片与片之间是唯一的调度点。
            _log.info("分片转写 %.1f ~ %.1f 秒（长 %.1f 秒）", start, end, end - start)
            segs, _text, a_src = self._transcribe_range(
                sess, wav_path, start, end, lang, aligner_filename,
                offset=start, stats=stats)
            segments.extend(segs)
            align_source = align_source or a_src
            _notify_slice(on_slice, end, total)
        try:
            detected = sess.detected_language() or ""
        except Exception:  # noqa: BLE001
            detected = ""
        return segments, align_source, detected

    def _transcribe_parallel(self, workers: int, wav_path: str,
                             model_filename: str, lang, prompt: str,
                             hotwords: str,
                             aligner_filename: str, plan, on_slice,
                             stats: dict, total: float, cancel_check=None
                             ) -> tuple[list[dict], str, str]:
        """进程池逐片转写。

        单片失败不放弃整次任务：回到主进程串行补跑该片，只慢不掉内容。
        进程池整个起不来时（权限或打包环境限制）退回单进程路径。
        用户取消时强杀 worker 子进程后抛 CrispAsrCancelled，不再补跑。
        """
        tasks = [{"wav": wav_path, "model": model_filename,
                  "start": start, "end": end, "lang": lang,
                  "aligner": aligner_filename, "prompt": prompt,
                  "hotwords": hotwords}
                 for start, end in plan]
        _log.info("片级并行：%d 片分给 %d 个进程", len(tasks), workers)

        results: list = [None] * len(tasks)
        failed: list[int] = []
        done = 0.0
        pool_error = ""
        aborted = False
        ex = None
        # 铺开进程池前先确认还有空位，worker 全忙时 as_completed 会一直等，不如
        # 干脆等用户点继续再提交，省掉一批被冻住的子进程。
        try:
            ctx = mp.get_context("spawn")
            ex = ProcessPoolExecutor(max_workers=workers, mp_context=ctx,
                                     initializer=_slice_worker_init)
            self._pools.add(ex)
            self._hold_pool_models([model_filename])
            futures = {ex.submit(_slice_worker, t): k
                       for k, t in enumerate(tasks)}
            for fut in as_completed(futures):
                idx = futures[fut]
                try:
                    results[idx] = fut.result()
                except Exception as e:  # noqa: BLE001 单片失败不影响其它片
                    failed.append(idx)
                    _log.warning("并行片 %d（%.1f~%.1f 秒）失败：%s",
                                 idx, plan[idx][0], plan[idx][1], e)
                    continue
                done += plan[idx][1] - plan[idx][0]
                _notify_slice(on_slice, done, total)
                if self._cancelled(cancel_check):
                    aborted = True
                    break
        except Exception as e:  # noqa: BLE001 进程池整体不可用
            pool_error = str(e)
        finally:
            if ex is not None:
                self._pools.discard(ex)
                self._release_pool_models([model_filename])
                if aborted or self._abort.is_set():
                    # 取消：杀掉 worker，否则它们会把剩下的片全部跑完
                    _kill_pool(ex)
                else:
                    ex.shutdown(wait=True)

        if aborted or self._abort.is_set():
            raise CrispAsrCancelled("转写已取消")

        if pool_error and all(r is None for r in results):
            _log.warning("片级并行不可用（%s），回退单进程转写", pool_error)
            return self._transcribe_serial(
                wav_path=wav_path, model_filename=model_filename, lang=lang,
                prompt=prompt, aligner_filename=aligner_filename, plan=plan,
                on_slice=on_slice, stats=stats, total=total,
                cancel_check=cancel_check)

        for idx in failed:
            if results[idx] is not None:
                continue
            self._raise_if_cancelled(cancel_check)
            # 主进程补跑自己算自己的，只受 cancel_check 约束。
            _log.info("主进程补跑片 %d（%.1f~%.1f 秒）",
                      idx, plan[idx][0], plan[idx][1])
            results[idx] = _slice_worker(tasks[idx])
            done += plan[idx][1] - plan[idx][0]
            _notify_slice(on_slice, done, total)

        segments: list[dict] = []
        align_source = ""
        detected = ""
        for res in results:
            if not res:
                continue
            segments.extend(res.get("segments") or [])
            align_source = align_source or res.get("align_source") or ""
            detected = detected or (res.get("language") or "")
            sub_stats = res.get("stats") or {}
            for key in ("fail_blocks", "split_blocks", "split_reuse"):
                stats[key] = stats.get(key, 0) + int(sub_stats.get(key, 0) or 0)
        return segments, align_source, detected

    def _transcribe_pipeline(self, workers: int, align_workers: int,
                             wav_path: str, model_filename: str, lang,
                             prompt: str, hotwords: str,
                             aligner_filename: str, plan,
                             on_slice, stats: dict, total: float,
                             cancel_check=None, on_repair=None
                             ) -> tuple[list[dict], str, str]:
        """流水线转写：GPU 池只跑 ASR，CPU 池只跑对齐，两段重叠。

        每个片先在 GPU 池拿到文本与 chunk 级分段，立刻交给 CPU 池做对齐，
        GPU 不等对齐结果就去接下一片。原来对齐和 ASR 挤在同一个进程里串行，
        GPU 算 ASR 时 CPU 闲着，对齐时 GPU 闲着，这条流水线就是把那段空转
        填上。

        对齐失败的片按静音点二分：先复用原文本补对齐，救不回来再把两个
        子区间送回 GPU 池重跑（子片更短，两侧都更容易成功）。彻底失败的片
        退回 chunk 级分段，只慢不掉内容。

        返回 (segments, align_source, detected)。
        """
        from app.infra.threads import physical_cores, resolve_threads

        n_slices = len(plan)
        # 对齐是纯 CPU 负载，线程按「物理核 / 对齐进程数」平分。不分的的话
        # 每个对齐进程都按全核开线程，抢占之后比单进程还慢。
        cores = max(1, int(physical_cores() or os.cpu_count() or 4))
        align_threads = max(2, min(resolve_threads(),
                                   cores // max(1, align_workers)))

        buckets: list[list[tuple[float, list[dict]]]] = [[] for _ in range(n_slices)]
        align_source_of: list[str] = [""] * n_slices
        detected = ""
        asr_sec_total = 0.0
        align_sec_total = 0.0
        failed_top: list[int] = []
        done = 0.0
        # 收尾补跑记账：主片之外的工作（二分子片、主进程补跑片）单独按块计数，
        # 主片进度照旧只算 depth==0，两条曲线不混。
        rep = {"done": 0, "total": 0}

        ctx = mp.get_context("spawn")
        _log.info("流水线转写：%d 片 | ASR 池 %d 进程 | 对齐池 %d 进程"
                  "（对齐每进程 %d 线程）",
                  n_slices, workers, align_workers, align_threads)

        asr_ex = ProcessPoolExecutor(max_workers=workers, mp_context=ctx,
                                     initializer=_slice_worker_init)
        align_ex = ProcessPoolExecutor(max_workers=align_workers, mp_context=ctx,
                                       initializer=_slice_worker_init)
        self._pools.update({asr_ex, align_ex})
        self._hold_pool_models([model_filename, aligner_filename])
        aborted = False
        try:
            asr_jobs: dict = {}
            align_jobs: dict = {}

            def submit_asr(idx: int, start: float, end: float, depth: int) -> None:
                if depth > 0:
                    # 二分子片：主片之外多出来的一块活，先记总数再提交
                    rep["total"] += 1
                    _notify_repair(on_repair, rep["done"], rep["total"])
                task = {"wav": wav_path, "model": model_filename,
                        "start": start, "end": end, "lang": lang,
                        "prompt": prompt, "hotwords": hotwords}
                asr_jobs[asr_ex.submit(_asr_worker, task)] = (idx, start, end, depth)

            def submit_align(idx: int, start: float, end: float, text: str,
                             chunk: list[dict], depth: int) -> None:
                task = {"wav": wav_path, "start": start, "end": end,
                        "text": text, "chunk": chunk,
                        "aligner": aligner_filename, "depth": depth,
                        "threads": align_threads}
                align_jobs[align_ex.submit(_align_worker, task)] = \
                    (idx, start, end, chunk)

            for idx, (start, end) in enumerate(plan):
                submit_asr(idx, start, end, 0)

            while asr_jobs or align_jobs:
                if self._cancelled(cancel_check):
                    aborted = True
                    break
                # worker 全忙：这里别再空转 wait(timeout=1.0)。
                finished, _pending = wait(set(asr_jobs) | set(align_jobs),
                                          return_when=FIRST_COMPLETED,
                                          timeout=1.0)
                for fut in finished:
                    if fut in asr_jobs:
                        idx, start, end, depth = asr_jobs.pop(fut)
                        try:
                            res = fut.result()
                        except Exception as e:  # noqa: BLE001 单片失败不拖垮整次
                            _log.warning("ASR 片 %d（%.1f~%.1f 秒）失败：%s",
                                         idx, start, end, e)
                            if depth == 0:
                                failed_top.append(idx)
                                done += end - start
                                _notify_slice(on_slice, done, total)
                            else:
                                # 子片失败也算这一块跑完，否则收尾进度会卡住
                                rep["done"] += 1
                                _notify_repair(on_repair, rep["done"], rep["total"])
                            continue
                        if depth == 0:
                            done += end - start
                            _notify_slice(on_slice, done, total)
                        else:
                            rep["done"] += 1
                            _notify_repair(on_repair, rep["done"], rep["total"])
                        asr_sec_total += float(res.get("asr_sec") or 0.0)
                        detected = detected or (res.get("language") or "")
                        text = res.get("text") or ""
                        chunk = res.get("segments") or []
                        if not text:
                            buckets[idx].append((start, chunk))
                            continue
                        submit_align(idx, start, end, text, chunk, depth)
                        continue

                    idx, start, end, chunk = align_jobs.pop(fut)
                    try:
                        res = fut.result()
                    except Exception as e:  # noqa: BLE001 对齐失败退回 chunk
                        _log.warning("对齐片 %.1f~%.1f 秒失败：%s", start, end, e)
                        res = {"segments": [], "retry": [], "failed": True}
                    align_sec_total += float(res.get("align_sec") or 0.0)
                    stats["split_blocks"] += int(res.get("split_blocks") or 0)
                    stats["split_reuse"] += int(res.get("split_reuse") or 0)
                    segs = res.get("segments") or []
                    if segs:
                        buckets[idx].append((start, segs))
                        align_source_of[idx] = res.get("align_source") or ""
                        continue
                    retry = res.get("retry") or []
                    if retry:
                        _log.info("对齐失败块 %.1f~%.1f 秒，二分后重跑子片",
                                  start, end)
                        for sub_start, sub_end, sub_depth in retry:
                            submit_asr(idx, sub_start, sub_end, sub_depth)
                        continue
                    stats["fail_blocks"] += 1
                    buckets[idx].append((start, chunk))
        finally:
            self._pools.discard(asr_ex)
            self._pools.discard(align_ex)
            self._release_pool_models([model_filename, aligner_filename])
            if aborted or self._abort.is_set():
                # 取消：两个池的 worker 一起杀掉，不等它们跑完手上的片
                _kill_pool(asr_ex)
                _kill_pool(align_ex)
            else:
                asr_ex.shutdown(wait=True)
                align_ex.shutdown(wait=True)

        if aborted or self._abort.is_set():
            raise CrispAsrCancelled("转写已取消")

        # 主进程补跑 ASR 失败的片：池子没能救回来的，串行也要跑完
        rep["total"] += len(failed_top)
        if failed_top:
            _notify_repair(on_repair, rep["done"], rep["total"])
        for idx in failed_top:
            self._raise_if_cancelled(cancel_check)
            start, end = plan[idx]
            _log.info("主进程补跑片 %d（%.1f~%.1f 秒）", idx, start, end)
            try:
                res = _asr_worker({"wav": wav_path, "model": model_filename,
                                   "start": start, "end": end, "lang": lang,
                                   "prompt": prompt, "hotwords": hotwords})
            except Exception as e:  # noqa: BLE001
                _log.warning("补跑片 %d 仍失败：%s", idx, e)
                stats["fail_blocks"] += 1
                rep["done"] += 1
                _notify_repair(on_repair, rep["done"], rep["total"])
                continue
            rep["done"] += 1
            _notify_repair(on_repair, rep["done"], rep["total"])
            chunk = res.get("segments") or []
            if res.get("text") and aligner_filename:
                piece = self._align_piece(wav_path, start, end, res["text"],
                                          chunk, aligner_filename, 0,
                                          align_threads)
                segs = piece.get("segments") or []
                if segs:
                    buckets[idx].append((start, segs))
                    align_source_of[idx] = piece.get("align_source") or ""
                    continue
            buckets[idx].append((start, chunk))

        segments: list[dict] = []
        for idx in range(n_slices):
            for _start, segs in sorted(buckets[idx], key=lambda x: x[0]):
                segments.extend(segs)
        align_source = next((s for s in align_source_of if s), "")
        stats["repair_blocks"] = rep["done"]
        _log.info("流水线完成：ASR 累计 %.1f 秒、对齐累计 %.1f 秒 | 收尾补跑 %d 块"
                  " | %d 个字幕段",
                  asr_sec_total, align_sec_total, rep["done"], len(segments))
        return segments, align_source, detected


    def _split_reuse(self, wav_path: str, start: float, mid: float, end: float,
                     segments: list[dict], aligner_filename: str,
                     stats: Optional[dict] = None,
                     threads: Optional[int] = None) -> tuple[list[dict], bool]:
        """二分后不重跑 ASR：原片文本按 mid 切成两半，各自补一次对齐。

        1285 秒音频实测二分 7 次、每次重跑子片 ASR 约 8 秒，合计约 60 秒；
        复用文本只在两个子区间各做一次对齐，几乎不花时间。字幕段与重跑
        接近，字数略多，所以二分优先走这条路。
        """
        if not aligner_filename:
            return [], False
        left_text, right_text = _split_text_at(segments, mid)
        if not left_text and not right_text:
            return [], False
        left = self._align_range(wav_path, start, mid, left_text,
                                 aligner_filename, threads)
        right = self._align_range(wav_path, mid, end, right_text,
                                  aligner_filename, threads)
        if not left and not right:
            _log.info("复用文本二分（%.1f~%.1f 秒）两侧都没对齐成功，改走重跑",
                      start, end)
            return [], False
        merged = ((left or _slice_segments(segments, start, mid))
                  + (right or _slice_segments(segments, mid, end)))
        if stats is not None:
            stats["split_blocks"] = stats.get("split_blocks", 0) + 1
            stats["split_reuse"] = stats.get("split_reuse", 0) + 1
        _log.info("复用文本二分救回 %d 个字幕段（左 %d / 右 %d），省掉两段 ASR",
                  len(merged), len(left), len(right))
        return merged, True

    def _align_range(self, wav_path: str, start: float, end: float,
                     text: str, aligner_filename: str,
                     threads: Optional[int] = None) -> list[dict]:
        """在 [start, end) 区间上对给定文本做一次强制对齐，失败返回空列表。"""
        if not text:
            return []
        pcm = _read_wav_mono_16k(wav_path, start, end)
        if pcm.size == 0:
            return []
        try:
            aligned = self._align(pcm, text, aligner_filename, threads)
        except Exception as e:  # noqa: BLE001
            _log.info("复用对齐失败（%.1f~%.1f 秒）：%s", start, end, e)
            return []
        if not aligned:
            return []
        segs = _segments_from_aligned(aligned)
        if not segs:
            return []
        for seg in segs:
            seg["start"] = round(float(seg["start"]) + start, 2)
            seg["end"] = round(float(seg["end"]) + start, 2)
        return segs

    def _align_piece(self, wav_path: str, start: float, end: float, text: str,
                     chunk_segments: list[dict], aligner_filename: str,
                     depth: int = 0,
                     threads: Optional[int] = None) -> dict:
        """对一段已有 ASR 文本做强制对齐，只碰对齐，不再跑 ASR。

        流水线里 ASR 在 GPU 池、对齐在 CPU 池，是两条不同的进程，所以对齐
        侧手里只有「区间 + 文本 + chunk 级分段」。失败时的两级挽回：
        1. 按静音点二分，原文本按时间切给两侧各补一次对齐（不重跑 ASR）
        2. 复用也救不回来，返回 retry 请求，由主进程把两个子区间重新送回
           ASR 池（子片更短，ASR 与对齐都更容易成功）
        """
        seg_len = max(end - start, 0.01)
        t0 = time.perf_counter()
        segs = self._align_range(wav_path, start, end, text,
                                 aligner_filename, threads)
        align_sec = time.perf_counter() - t0
        if segs:
            _log.info("对齐片 %.1f~%.1f 秒完成：对齐 %.2fs | %d 段",
                      start, end, align_sec, len(segs))
            return {"segments": segs, "align_source": "forced-aligner",
                    "failed": False, "retry": [],
                    "split_blocks": 0, "split_reuse": 0,
                    "align_sec": align_sec}

        if not (depth < _SPLIT_DEPTH and seg_len > _SPLIT_MIN_SEC):
            return {"segments": [], "align_source": "", "failed": True,
                    "retry": [], "split_blocks": 0, "split_reuse": 0,
                    "align_sec": align_sec}

        mid_raw = _find_silence_boundary(wav_path, (start + end) / 2.0,
                                         search_sec=_SPLIT_SEARCH,
                                         lo_limit=start + _SPLIT_MIN_PIECE)
        if mid_raw is None:
            mid_raw = (start + end) / 2.0
        mid = min(max(mid_raw, start + _SPLIT_MIN_PIECE),
                  end - _SPLIT_MIN_PIECE)
        if not (start < mid < end):
            return {"segments": [], "align_source": "", "failed": True,
                    "retry": [], "split_blocks": 0, "split_reuse": 0,
                    "align_sec": align_sec}

        # ① 复用原文本：只在两个子区间各补一次对齐
        merged, hit = self._split_reuse(wav_path, start, mid, end,
                                        chunk_segments, aligner_filename,
                                        None, threads)
        if merged:
            return {"segments": merged, "align_source": "forced-aligner-split",
                    "failed": False, "retry": [],
                    "split_blocks": 1, "split_reuse": 1 if hit else 0,
                    "align_sec": align_sec}
        # ② 交回主进程，把两个子片重新送去 ASR
        return {"segments": [], "align_source": "", "failed": True,
                "retry": [(start, mid, depth + 1), (mid, end, depth + 1)],
                "split_blocks": 1, "split_reuse": 0,
                "align_sec": align_sec}

    def _transcribe_range(self, sess, wav_path: str, start: float, end: float,
                          lang, aligner_filename: str,
                          offset: float = 0.0, depth: int = 0,
                          stats: Optional[dict] = None
                          ) -> tuple[list[dict], str, str]:
        """转写指定时间范围。段落时间加上 offset 秒，便于分片后连续拼接。

        对齐失败（返回空或抛错）且该片还够长（> _SPLIT_MIN_SEC）、二分层次
        未用尽（< _SPLIT_DEPTH）时，把区间一分为二分别重跑，尽量救回字级
        时间轴；实在救不回才退回 chunk 级分段。depth/stats 用于递归与统计。
        """
        pcm = _read_wav_mono_16k(wav_path, start, end)
        if pcm.size == 0:
            return [], "", ""
        seg_len = max(end - start, 0.01)
        t0 = time.perf_counter()
        try:
            raw_segments = sess.transcribe(pcm, sample_rate=16000, language=lang)
        except Exception as e:  # noqa: BLE001
            raise CrispAsrError(f"转写失败：{e}") from e
        asr_sec = time.perf_counter() - t0

        segments: list[dict] = []
        for seg in raw_segments or []:
            text = (getattr(seg, "text", "") or "").strip()
            if not text:
                continue
            segments.append({
                "start": float(getattr(seg, "start", 0.0) or 0.0) + start,
                "end": float(getattr(seg, "end", 0.0) or 0.0) + start,
                "text": text,
            })
        text = "".join(s["text"] for s in segments)
        align_source = ""

        # ── 强制对齐：把 30s chunk 细化成字幕级分段 ──
        align_sec = 0.0
        align_failed = ""
        if aligner_filename and text:
            try:
                t1 = time.perf_counter()
                aligned = self._align(pcm, text, aligner_filename)
                align_sec = time.perf_counter() - t1
                new_segs = _segments_from_aligned(aligned) if aligned else []
                if new_segs:
                    segments = new_segs
                    for s in segments:
                        s["start"] = round(s["start"] + start, 2)
                        s["end"] = round(s["end"] + start, 2)
                    text = "".join(s["text"] for s in segments)
                    align_source = "forced-aligner"
                    _log.info("强制对齐完成，重组为 %d 个字幕段", len(segments))
                else:
                    # 对齐器给了词元却切不出段，等同于失败，交给二分去救
                    align_failed = "对齐器返回空结果" if not aligned else "对齐分词结果为空"
            except Exception as e:  # noqa: BLE001 对齐失败不该让整次转写作废
                align_failed = str(e)

        # 分阶段耗时：ASR 与对齐是两种完全不同的负载，混在一个总时长里
        # 无法判断 CPU/GPU 切换到底改变了哪一段。
        _log.info("片段 %.1fs 完成：ASR %.2fs（RTF %.3f）| 对齐 %.2fs | 硬件 %s",
                  seg_len, asr_sec, asr_sec / seg_len, align_sec,
                  "GPU" if _GPU_STATE.get("use_gpu") else "CPU")

        # ── 降级：二分重试，把失败块救回字级时间轴 ──
        if align_failed and seg_len > _SPLIT_MIN_SEC and depth < _SPLIT_DEPTH:
            mid_raw = _find_silence_boundary(wav_path, (start + end) / 2.0,
                                             search_sec=_SPLIT_SEARCH,
                                             lo_limit=start + _SPLIT_MIN_PIECE)
            if mid_raw is None:
                mid_raw = (start + end) / 2.0
            mid = min(max(mid_raw, start + _SPLIT_MIN_PIECE),
                      end - _SPLIT_MIN_PIECE)
            if mid > start and mid < end:
                _log.info("对齐失败块 %.1f~%.1f 秒，二分到 %.1f 秒重试（第 %d 层）",
                          start, end, mid, depth + 1)
                pcm = None            # 先放掉整片 PCM，让子片各自重新读
                gc.collect()

                # ① 复用原片 ASR 文本，只在两个子区间各补一次对齐
                merged, hit = self._split_reuse(
                    wav_path, start, mid, end, segments, aligner_filename, stats)
                if merged:
                    return (merged,
                            "".join(s["text"] for s in merged),
                            "forced-aligner-split" if hit else "")

                # ② 复用没救回来，才重跑两个子片
                left_segs, _, left_src = self._transcribe_range(
                    sess, wav_path, start, mid, lang, aligner_filename,
                    offset, depth + 1, stats)
                right_segs, _, right_src = self._transcribe_range(
                    sess, wav_path, mid, end, lang, aligner_filename,
                    offset, depth + 1, stats)
                merged = left_segs + right_segs
                if merged:
                    if stats is not None:
                        stats["split_blocks"] = stats.get("split_blocks", 0) + 1
                    hit = (left_src or right_src).startswith("forced-aligner")
                    _log.info("二分重跑救回 %d 个字幕段（字级时间轴 %s）",
                              len(merged), "可用" if hit else "仍不可用")
                    return (merged,
                            "".join(s["text"] for s in merged),
                            "forced-aligner-split" if hit else "")

        if align_failed:
            if stats is not None:
                stats["fail_blocks"] = stats.get("fail_blocks", 0) + 1
            _log.warning("对齐失败（%.1f~%.1f 秒，第 %d 层，原因：%s），"
                         "退回 chunk 级分段", start, end, depth, align_failed)

        gc.collect()
        return segments, text, align_source

    def _align(self, pcm, text: str, aligner_filename: str,
               threads: Optional[int] = None) -> list:
        """调用 Qwen3-ForcedAligner 得到字级时间轴。

        threads 显式给出时按它开线程：对齐流水线里一个 CPU 进程只该分到一部分
        核，不然每个对齐进程都按全核开线程，抢完比单进程还慢。
        """
        aligner_path = self.resolve_model(aligner_filename)
        spaced = _space_cjk(text)
        if not spaced:
            return []
        if threads:
            n = int(threads)
        else:
            from app.infra.threads import resolve_threads

            n = resolve_threads()
        # 必须在函数内导入：对齐池的子进程没有模块级全局 crispasr
        import crispasr

        return list(crispasr.align_words(str(aligner_path), spaced, pcm,
                                         n_threads=max(1, n)) or [])

    def has_model(self, filename: str) -> bool:
        """模型文件是否已就位（不加载、不抛异常）。"""
        if not filename:
            return False
        try:
            return self.resolve_model(filename).is_file()
        except CrispAsrError:
            return False

    def first_aligner(self) -> str:
        """返回模型目录里第一个强制对齐模型的文件名；没有则空串。

        对齐模型只补时间轴，不参与文本生成，因此不必让用户显式选择，
        存在即自动启用。
        """
        try:
            for f in sorted(paths.models_dir().glob("*forced-aligner*.gguf")):
                return f.name
        except Exception:  # noqa: BLE001
            pass
        return ""

    def preload(self, filename: str) -> str:
        """把模型预先装进内存并缓存，让选模型时的等待落在前台可见的加载动画里。

        `_session` 自身加锁且按文件名幂等，已加载过的模型直接命中缓存返回。
        """
        self._session(filename)
        return filename

    def loaded_models(self) -> list[str]:
        """已加载进内存的模型文件名（用于界面区分「就绪」与「在跑」）。

        父进程会话与进程池模型取并集：流水线/并行路径的模型加载在 worker
        子进程里，父进程 _sessions 恒空，只看它会把正在满负荷转写判成
        「未加载模型」，界面按钮也跟着错成「启动服务」。
        """
        with self._lock:
            names = list(self._sessions.keys())
        with self._pool_lock:
            pool = [m for m in self._pool_models if m not in names]
        return names + pool


_shared: Optional[CrispAsrClient] = None


def crispasr_client() -> CrispAsrClient:
    global _shared
    if _shared is None:
        _shared = CrispAsrClient()
    return _shared
