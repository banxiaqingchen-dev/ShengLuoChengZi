"""ETA 估算回归测试：whisper 不能再把 2 小时 35 分音频估成一个多小时。

背景（2026-12-20）：实测 9301 秒音频端到端 483.6 秒跑完（RTF 0.052），
旧常量 0.5 把 ETA 放大近 10 倍。
"""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from app.core import progress as prog  # noqa: E402


DURATION = 9301.5          # 2 小时 35 分
REAL_SECONDS = 483.6       # 实测端到端


def test_whisper_default_close_to_reality():
    total = prog.est_total_from_duration(DURATION, 'whisper')
    # 默认常量 0.055 → 约 512 秒，与实测 484 秒的偏差必须在 15% 以内
    assert abs(total - REAL_SECONDS) / REAL_SECONDS < 0.15, total


def test_measured_rtf_overrides_default():
    rtf = REAL_SECONDS / DURATION          # 0.052
    total = prog.est_total_from_duration(DURATION, 'whisper', rtf)
    assert abs(total - REAL_SECONDS) < 1.0, total


def test_invalid_rtf_falls_back():
    for bad in (0.0, -1.0, 99.0, None, 'x'):
        total = prog.est_total_from_duration(60.0, 'whisper', bad)
        assert total == 60.0 * prog.RTF_WHISPER or total == 8.0


def test_progress_linear_hits_ceiling_at_estimate():
    total = 500.0
    pct_at_end = prog.inference_progress(total, total)
    # 预估耗尽时进度应已接近上限（留 2% 给收尾），不能才七成
    assert pct_at_end > prog.BAR_CEIL * 0.95, pct_at_end


def test_progress_monotonic_and_capped():
    total = 500.0
    prev = 0.0
    for eff in range(0, 3000, 10):
        cur = prog.inference_progress(eff, total, prev)
        assert cur >= prev - 1e-9, (eff, cur, prev)
        assert cur <= prog.BAR_CEIL, (eff, cur)
        prev = cur


def test_crispasr_keeps_its_constant():
    total = prog.est_total_from_duration(1000.0, 'crispasr')
    assert abs(total - 800.0) < 1e-6, total


if __name__ == '__main__':
    for name, fn in list(globals().items()):
        if name.startswith('test_'):
            fn()
            print('ok', name)
