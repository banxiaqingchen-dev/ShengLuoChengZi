"""TranscribeService.tick() 的 ETA 回归测试。

盯的是用户实际报的那个 bug：开跑显示剩 9 分多，跑了 5/20/40 分钟还是 9 分多。
根因有两层——分片循环每片都重置 infer_started_at（已用时间永远只反映当前片），
以及 real_done 一片才跳一次（片内 ETA 完全不动）。这里用虚拟时钟逐秒驱动 tick，
锁死「ETA 必须随时钟推进持续减少」这条不变量。
"""

from __future__ import annotations

import math
import os
import sys
import time
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.models import JobStatus, Progress  # noqa: E402
from app.services import transcribe_service as tsmod  # noqa: E402

DUR = 11121.7          # 185 分钟音频
REAL_TOTAL = 2460.0    # large-v3 实测约 41 分钟
CHUNK_AUDIO = 290.0    # 300 秒窗口减 10 秒重叠


class _Clock:
    now = 1000.0

    @classmethod
    def time(cls):
        return cls.now


class _Store:
    """最小 JobStore 替身：tick 只用到 get / update_progress。"""

    def __init__(self, job):
        self.job = job

    def get(self, job_id):
        return self.job

    def update_progress(self, job_id, percent=None, stage=None, detail=None,
                        persist=True, **extra):
        p = self.job.progress
        if percent is not None:
            p.percent = float(percent)
        if stage is not None:
            p.stage = stage
        if detail is not None:
            p.detail = detail
        for key, value in extra.items():
            if hasattr(p, key):
                setattr(p, key, value)
        p.updated_at = _Clock.now


class EtaTickTest(unittest.TestCase):
    def setUp(self):
        self._orig_time = tsmod.time
        tsmod.time = _Clock
        _Clock.now = 1000.0
        self.job = types.SimpleNamespace(
            status=JobStatus.INFERRING,
            progress=Progress(),
            media=types.SimpleNamespace(duration=DUR),
            options=types.SimpleNamespace(model_id="ggml-large-v3.bin"),
        )
        self.job.progress.infer_started_at = _Clock.now
        self.job.progress.real_total = DUR
        self.svc = tsmod.TranscribeService(store=_Store(self.job), runner=object())
        self.svc._to_dict = lambda job: {"eta": job.progress.eta_seconds,
                                         "percent": job.progress.percent}

    def tearDown(self):
        tsmod.time = self._orig_time

    def _run(self, seconds):
        """逐秒推进，并把 real_done 按「每片跑完才跳一次」的真实节奏推进。"""
        chunk_sec = CHUNK_AUDIO * (REAL_TOTAL / DUR)
        out = []
        for sec in range(seconds + 1):
            _Clock.now = 1000.0 + sec
            done = min(math.floor(sec / chunk_sec + 1e-9) * CHUNK_AUDIO, DUR)
            self.job.progress.real_done = done
            out.append(self.svc.tick("job"))
        return out

    def test_eta_decreases_over_whole_run(self):
        snaps = self._run(int(REAL_TOTAL))
        etas = [s["eta"] or 0.0 for s in snaps]
        # 片边界会换一次均值，回弹幅度实测 3.6 秒（2400 秒量级上约 0.15%，
        # 界面上看不出来）。放宽到 30 秒仍能抓住「整段恒定不动」的真 bug。
        rises = [i for i in range(1, len(etas)) if etas[i] - etas[i - 1] > 30.0]
        self.assertEqual(rises, [], f"ETA 反向上升，位置 {rises[:5]}")
        self.assertGreater(etas[0], 1200.0, "开跑就该给出整段估算")
        self.assertLess(etas[-1], 5.0, "跑完时 ETA 必须归零")

    def test_eta_moves_inside_a_chunk(self):
        """片内必须持续变化。修复前 real_done 不动，ETA 会整片静止。"""
        snaps = self._run(60)
        first = snaps[5]["eta"]
        last = snaps[60]["eta"]
        self.assertIsNotNone(first)
        self.assertGreater(first - last, 3.0, "片内 ETA 没有推进")

    def test_eta_is_the_9_minute_bug(self):
        """跑 5 / 20 / 40 分钟时 ETA 必须明显不同，而不是都停在 9 分多。"""
        snaps = self._run(int(REAL_TOTAL))
        at = {sec: (snaps[sec]["eta"] or 0.0) for sec in (300, 1200, 2400)}
        self.assertGreater(at[300] - at[1200], 600.0)
        self.assertGreater(at[1200] - at[2400], 600.0)

    def test_percent_monotonic(self):
        snaps = self._run(int(REAL_TOTAL))
        pcts = [s["percent"] for s in snaps]
        drops = [i for i in range(1, len(pcts)) if pcts[i] < pcts[i - 1] - 1e-6]
        self.assertEqual(drops, [], f"进度回退，位置 {drops[:5]}")
        self.assertLessEqual(pcts[-1], 92.01)


if __name__ == "__main__":
    unittest.main()
