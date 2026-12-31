"""core.timeline.merge_overlap 单测（不依赖引擎，纯函数验证）。

    web/venv/Scripts/python.exe tests/test_timeline.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.models import Segment
from app.core import timeline


def mk(*triples):
    return [Segment(start=a, end=b, text=t) for a, b, t in triples]


def test_single_chunk_passthrough():
    chunks = [mk((0, 10, "a"), (10, 20, "b"))]
    out = timeline.merge_overlap(chunks)
    assert [(s.start, s.end, s.text) for s in out] == [
        (0, 10, "a"), (10, 20, "b")], out


def test_two_no_overlap():
    chunks = [mk((0, 10, "x")), mk((0, 10, "y"))]
    out = timeline.merge_overlap(chunks, overlaps=[0.0])
    assert [(s.start, s.end, s.text) for s in out] == [
        (0, 10, "x"), (10, 20, "y")], out


def test_overlap_words_not_duplicated():
    # 前片尾句与当前片头句在分片点重叠（都含"我们开会"），
    # 合并后重叠部分只保留一次，且时间轴单调。
    chunk0 = mk((0, 5, "上午"), (5, 10, "我们开会"))
    chunk1 = mk((0, 4, "我们开会"), (4, 8, "讨论预算"))
    out = timeline.merge_overlap([chunk0, chunk1], overlaps=[2.0])
    got = [(s.start, s.end, s.text) for s in out]
    text = "".join(s.text for s in out)
    assert text == "上午我们开会讨论预算", text
    starts = [s.start for s in out]
    assert starts == sorted(starts), got


def test_three_chunks_no_duplicate():
    chunk0 = mk((0, 5, "一"), (5, 10, "二"))
    chunk1 = mk((0, 5, "二"), (5, 10, "三"))      # 与前片重叠"二"
    chunk2 = mk((0, 5, "三"), (5, 10, "四"))      # 与前片重叠"三"
    out = timeline.merge_overlap([chunk0, chunk1, chunk2], overlaps=[2.0, 2.0])
    text = "".join(s.text for s in out)
    assert text == "一二三四", text
    starts = [s.start for s in out]
    assert starts == sorted(starts), starts


def test_tiny_chunk_fallback_keeps_tail():
    # 片极短于 overlap：兜底保留末段，不丢内容（容忍极少量重叠）
    chunk0 = mk((0, 10, "前"))
    chunk1 = mk((0, 3, "后"))
    out = timeline.merge_overlap([chunk0, chunk1], overlaps=[5.0])
    text = "".join(s.text for s in out)
    assert text == "前后", text


def test_empty():
    assert timeline.merge_overlap([]) == []


if __name__ == "__main__":
    test_single_chunk_passthrough()
    test_two_no_overlap()
    test_overlap_words_not_duplicated()
    test_three_chunks_no_duplicate()
    test_tiny_chunk_fallback_keeps_tail()
    test_empty()
    print("ALL_TIMELINE_TESTS_OK")
