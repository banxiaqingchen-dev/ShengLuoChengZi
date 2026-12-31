"""F3-c job_runner 分片编排单测（不启动真实引擎，用替身客户端）。

    web/venv/Scripts/python.exe tests/test_job_runner_chunked.py
"""
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app.core.models import Job, JobKind, JobStatus, Segment, TranscribeOptions
from app.infra import paths
from app.infra.job_store import JobStore
from app.services.job_runner import JobRunner


def _make_sample(path: str, secs: float = 12.0) -> None:
    subprocess.run(
        [str(paths.ffmpeg_bin()), "-y", "-hide_banner", "-loglevel", "error",
         "-f", "lavfi", "-i", f"sine=frequency=440:duration={secs}",
         "-ac", "1", "-ar", "16000", path],
        check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


class FakeChunkClient:
    """每片返回两个 segment，相邻片共享一个词，模拟分片重叠接缝。"""

    def __init__(self):
        self.calls = 0
        self.health_ok = True

    def health(self, timeout: float = 1.0):
        return self.health_ok

    def transcribe(self, wav_path, options):
        self.calls += 1
        n = self.calls
        w = ["零", "一", "二", "三", "四", "五", "六", "七", "八", "九", "十"]
        a = w[(n - 1) % len(w)]
        b = w[n % len(w)]
        return {"text": a + b, "segments": [
            {"start": 0.0, "end": 1.0, "text": a},
            {"start": 1.0, "end": 2.0, "text": b},
        ]}


def test_transcribe_chunked_merges_overlap():
    tmp = tempfile.mkdtemp()
    sample = os.path.join(tmp, "s.wav")
    _make_sample(sample, 12.0)
    store = JobStore(persist=False)
    job = Job(id="j1", kind=JobKind.VIDEO, source_path=sample,
              options=TranscribeOptions())
    store.create(job)
    client = FakeChunkClient()
    runner = JobRunner(store, client)

    # duration 仅用于阈值判断占位；分片规划用样本真实时长
    segs = runner._transcribe_chunked("j1", job, duration=100.0, chunk_min=3.0)

    # 1) 多片触发
    assert client.calls >= 2, f"未触发分片，transcribe 调用 {client.calls} 次"
    # 2) 时间轴单调
    starts = [s.start for s in segs]
    assert starts == sorted(starts), starts
    # 3) 重叠词每词只出现一次（接缝去重生效）
    text = "".join(s.text for s in segs)
    for w in ["零", "一", "二", "三", "四", "五"]:
        assert text.count(w) == 1, (w, text)


def test_finish_segments_writes_formats():
    store = JobStore(persist=False)
    tmp = tempfile.mkdtemp()
    sample = os.path.join(tmp, "s.wav")
    _make_sample(sample, 3.0)
    job = Job(id="j2", kind=JobKind.VIDEO, source_path=sample,
              options=TranscribeOptions())
    store.create(job)
    runner = JobRunner(store, FakeChunkClient())
    segs = [Segment(0.0, 1.0, "你好"), Segment(1.0, 2.0, "世界")]
    runner._finish_segments("j2", job, segs, "你好世界")
    j = store.get("j2")
    assert j.status == JobStatus.DONE, j.status
    # 五格式之一存在（srt）即说明 build_all_formats 被调用
    assert "srt" in j.artifacts, list(j.artifacts.keys())


if __name__ == "__main__":
    test_transcribe_chunked_merges_overlap()
    test_finish_segments_writes_formats()
    print("ALL_JOBRUNNER_CHUNKED_TESTS_OK")
