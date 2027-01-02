"""领域模型（core 层，纯数据，无 IO、无 gradio）。

本文件是 T0.4 的数据契约：业务层 / UI 层都通过这些 dataclass 交换状态，
JobStore 负责其实例的线程安全存储与快照。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


class JobKind(str, Enum):
    AUDIO = "audio"
    VIDEO = "video"
    REALTIME = "realtime"


class JobStatus(str, Enum):
    """枚举值直接对齐当前 worker 实际写入的字符串，迁移时无需改文案。

    - DECODING 对应旧 "converting"（音频转码）
    - PARSING 对应旧 "parsing"（解析 verbose_json / 生成格式）
    - FAILED 沿用旧 "error" 文案
    """

    IDLE = "idle"
    PENDING = "pending"
    PROBING = "probing"
    DECODING = "converting"
    QUEUED = "queued"
    INFERRING = "inferring"
    PARSING = "parsing"
    DONE = "done"
    FAILED = "error"
    CANCELLED = "cancelled"


TERMINAL = {JobStatus.DONE, JobStatus.FAILED, JobStatus.CANCELLED}


@dataclass
class Segment:
    start: float
    end: float
    text: str
    speaker: Optional[str] = None
    confidence: Optional[float] = None


@dataclass
class MediaInfo:
    path: str
    duration: float = 0.0
    has_video: bool = False
    audio_streams: list[dict] = field(default_factory=list)
    container: str = ""
    size_bytes: int = 0


@dataclass
class TranscribeOptions:
    language: str = "auto"
    translate: bool = False
    model_id: str = ""
    initial_prompt: str = ""
    vad: bool = True
    audio_stream_index: int = 0
    beam_size: int = -1
    temperature: float = 0.0
    keep_audio: bool = False        # F3：分片转写后是否保留中间音频文件
    # 千问专用：是否启用强制对齐（把 30 秒 chunk 细化成 1~4 秒的字幕段）。
    # 关闭可省 30~45% 时间，代价是时间轴退回约 30 秒粒度，仅够通读、不适合作字幕。
    align: bool = True
    # 术语表行业归属：留空表示自动判定（目录映射 → 标题关键词 → general）。
    # 用户手选优先于自动判定，选错时 general 表仍然参与，不会全表失效。
    domain: str = ""


@dataclass
class Progress:
    percent: float = 0.0
    stage: str = ""
    detail: str = ""
    started_at: float = 0.0          # 任务总起点（用于 elapsed 展示）
    infer_started_at: float = 0.0    # 推理段起点（用于渐近进度曲线求值）
    updated_at: float = 0.0
    eta_seconds: Optional[float] = None
    # 本次进度曲线所依据的估算总时长。估算值可能因探针晚到而从兜底值变为真实值，
    # 记录它才能在变化时按新估算重算（否则早期虚高的 percent 会被永久保留）
    est_total: float = 0.0
    # 真实分片进度：长音频按片推进时由 infra 层回调写入（已处理音频秒 / 总秒）。
    # 一旦 real_total > 0，进度优先按 real_done / real_total 折算，不再依赖时间
    # 曲线 —— 曲线无法感知分片实际处理到哪，曾让 154 分钟音频卡在 91.9% 数十分钟。
    real_done: float = 0.0
    real_total: float = 0.0
    # 片内插值：real_done 只在片与片之间阶跃（一片几十秒到几分钟），光看它
    # ETA 会在片内整段静止（实测 large-v3 跑 40 分钟、ETA 一直停在 9 分多）。
    # tick 用「本片已跑时长 ÷ 实测 RTF」把当前片的推进量插出来，ETA 才能逐秒递减。
    # chunk_seen_done 记录上一帧的 real_done，用来识别片切换并重置计时。
    chunk_elapsed: float = 0.0
    chunk_seen_done: float = 0.0
    # 平均总耗（秒）。只在片边界刷新，片内保持常数：ETA = (1 - frac) × 均值，
    # 均值恒定、frac 线性增长，ETA 才能逐秒线性递减。用滚动值会让 ETA 在
    # 每个片头小幅回弹（实测 2400 秒量级上抖动 16 秒）。
    eta_avg: float = 0.0
    # 收尾补跑：主片全部跑完后，对齐失败块要二分重跑、ASR 失败片要主进程补跑，
    # 这段以前完全没有进度可言（92% 一顶就是几十秒到几分钟）。这里按「块」记账，
    # repair_total=0 表示本次没有补跑，UI 不该显示这条 detail。
    repair_done: float = 0.0
    repair_total: float = 0.0


@dataclass
class Job:
    id: str
    kind: JobKind
    source_path: str
    options: TranscribeOptions = field(default_factory=TranscribeOptions)
    status: JobStatus = JobStatus.PENDING
    progress: Progress = field(default_factory=Progress)
    media: Optional[MediaInfo] = None
    text: str = ""
    segments: list[Segment] = field(default_factory=list)
    segments_original: list[Segment] = field(default_factory=list)  # 替换前快照，供撤销(F9)
    artifacts: dict[str, list[str]] = field(default_factory=dict)    # fmt_code -> [文件路径, ...]
    contents: dict[str, str] = field(default_factory=dict)          # fmt_code -> 预览文本
    error: Optional[str] = None
    cancel_flag: bool = False
    created_at: float = 0.0
    finished_at: float = 0.0
    # 本次推理实际使用的硬件（cpu / gpu）。落盘标注要用，任务结束后
    # runtime_state 已清空，只能随 Job 一起持久化。
    device: str = ""

    @property
    def elapsed(self) -> float:
        """任务总用时（起算到最后一次状态变更）。"""
        if not self.progress.started_at:
            return 0.0
        end = self.finished_at or time.time()
        return max(0.0, end - self.progress.started_at)

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL

    # ── 序列化（供 JobStore 落盘）──
    def to_dict(self) -> dict:
        d = {
            "id": self.id,
            "kind": self.kind.value,
            "source_path": self.source_path,
            "options": self.options.__dict__,
            "status": self.status.value,
            "progress": self.progress.__dict__,
            "media": self.media.__dict__ if self.media else None,
            "text": self.text,
            "segments": [s.__dict__ for s in self.segments],
            "segments_original": [s.__dict__ for s in self.segments_original],
            "artifacts": self.artifacts,
            "contents": self.contents,
            "error": self.error,
            "cancel_flag": self.cancel_flag,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "device": self.device,
        }
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Job":
        opts = TranscribeOptions(**d.get("options", {}))
        prog = Progress(**d.get("progress", {}))
        media = MediaInfo(**d["media"]) if d.get("media") else None
        segments = [Segment(**s) for s in d.get("segments", [])]
        segs_orig = [Segment(**s) for s in d.get("segments_original", [])]
        return cls(
            id=d["id"],
            kind=JobKind(d["kind"]),
            source_path=d["source_path"],
            options=opts,
            status=JobStatus(d["status"]),
            progress=prog,
            media=media,
            text=d.get("text", ""),
            segments=segments,
            segments_original=segs_orig,
            artifacts=d.get("artifacts", {}),
            contents=d.get("contents", {}),
            error=d.get("error"),
            cancel_flag=d.get("cancel_flag", False),
            created_at=d.get("created_at", 0.0),
            finished_at=d.get("finished_at", 0.0),
            device=d.get("device", ""),
        )
