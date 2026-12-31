"""分片转写的片段合并（core 层，纯函数，无 IO、无 gradio）。

F3 长视频转写：超过阈值自动分片，每片带 chunk_overlap_sec 重叠，
各自独立转写后在此合并成一条连续时间轴。

合并策略（简单优先、可验证）：
- 每片 segments 加上该片在整段中的全局时间偏移；
- 重叠区（[prev_end-ov, prev_end]）由【前一片】贡献，当前片在该区间的
  segments 直接丢弃，避免重复句；
- 当前片从 prev_end 处无缝接续，时间轴连续无跳变。

分片应优先落在静音点（silencedetect / VAD）以进一步降低接缝处措辞
重复风险。后续如需更精细的文本级接缝对齐，可在接缝处加最长公共子串
去重（不影响本函数的时间轴连续性保证）。
"""
from __future__ import annotations

from typing import List, Optional, Sequence

from app.core.models import Segment


def _shift(segs: Sequence[Segment], offset: float) -> List[Segment]:
    """把一段局部时间的 segments 整体平移 offset 秒，得到全局时间。"""
    return [
        Segment(start=s.start + offset, end=s.end + offset, text=s.text,
                speaker=s.speaker, confidence=s.confidence)
        for s in sorted(segs, key=lambda x: x.start)
    ]


def merge_overlap(
    chunks: Sequence[Sequence[Segment]],
    *,
    overlaps: Optional[Sequence[float]] = None,
) -> List[Segment]:
    """合并多片段转写结果。

    chunks:   每片的 Segment 列表（局部时间，start 从 0 起）
    overlaps: 每片与前一片的重叠秒数（len(chunks)-1）；默认全 0
    返回全局连续时间的 Segment 列表，重叠区只保留前片内容、无重复句。
    """
    if not chunks:
        return []
    if len(chunks) == 1:
        return _shift(chunks[0], 0.0)

    overlaps = list(overlaps or [0.0] * (len(chunks) - 1))
    merged: List[Segment] = _shift(chunks[0], 0.0)
    prev_end = merged[-1].end if merged else 0.0

    for i in range(1, len(chunks)):
        ov = overlaps[i - 1] if i - 1 < len(overlaps) else 0.0
        offset = prev_end - ov
        shifted = _shift(chunks[i], offset)
        # 丢重叠区（前片已覆盖），从 prev_end 无缝接续
        kept = [s for s in shifted if s.start >= prev_end - 1e-6]
        if not kept and shifted:
            # 整片落在重叠区内（片极短于 overlap，正常分片不会触发）：
            # 保留末段防止内容完全丢失，容忍极少量重叠。
            kept = [shifted[-1]]
        merged.extend(kept)
        if kept:
            prev_end = kept[-1].end

    return merged
