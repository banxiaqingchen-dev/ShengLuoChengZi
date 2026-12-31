"""ffmpeg_runner 分片逻辑单测（F3-b）。

    web/venv/Scripts/python.exe tests/test_ffmpeg_split.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.infra import ffmpeg_runner as ff

_SAMPLE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "_e2e_tone.wav")


def test_plan_chunks_single():
    assert ff.plan_chunks(10, 20) == [(0.0, 10.0)]


def test_plan_chunks_even():
    assert ff.plan_chunks(100, 30, 0.0) == [
        (0.0, 30.0), (30.0, 60.0), (60.0, 90.0), (90.0, 100.0)]


def test_plan_chunks_overlap():
    assert ff.plan_chunks(100, 30, 5.0) == [
        (0.0, 30.0), (25.0, 55.0), (50.0, 80.0), (75.0, 100.0)]


def test_plan_chunks_huge_overlap_no_loop():
    spans = ff.plan_chunks(100, 30, 40.0)  # 重叠 > chunk，必须终止
    assert len(spans) >= 2
    assert spans[-1][1] == 100.0
    # 每段起止单调
    for i in range(1, len(spans)):
        assert spans[i][0] < spans[i][1]
        assert spans[i][0] >= spans[i - 1][0]


def test_extract_chunk_real():
    if not os.path.exists(_SAMPLE):
        print("SKIP test_extract_chunk_real: 样本不存在")
        return
    dur = ff.get_duration(_SAMPLE)
    target = min(1.5, max(0.3, dur / 2.0))
    path = ff.extract_chunk(_SAMPLE, 0.0, target)
    out = ff.get_duration(path)
    assert target * 0.6 <= out <= target * 1.4, f"切出时长 {out} 不符预期 ~{target}"
    os.remove(path)


def test_split_real():
    if not os.path.exists(_SAMPLE):
        print("SKIP test_split_real: 样本不存在")
        return
    spans = ff.split_into_chunks(_SAMPLE, chunk_sec=2.0, overlap_sec=0.5)
    assert len(spans) >= 1
    for _, _, p in spans:
        assert os.path.exists(p)
        os.remove(p)


if __name__ == "__main__":
    test_plan_chunks_single()
    test_plan_chunks_even()
    test_plan_chunks_overlap()
    test_plan_chunks_huge_overlap_no_loop()
    test_extract_chunk_real()
    test_split_real()
    print("ALL_FFMPEG_SPLIT_TESTS_OK")
