"""实测推理速度档案（infra 层）。

为什么要有这个模块
------------------
whisper 的实时因子（RTF = 推理耗时 / 音频时长）在不同模型与机器上差一个数量级，
写死一个常量几乎必然失真。2026-12-20 实测：large-v3-turbo 在 Radeon 780M 上
处理 9301 秒（2 小时 35 分）音频端到端只用 483.6 秒，RTF 约 0.052；而代码里的
旧常量是 0.5，于是同一任务被估成 4650 秒（77 分钟），ETA 显示「一个多小时」，
实际 8 分钟就结束了。

做法
----
每次任务成功收尾时把 (引擎, 模型, 音频秒数, 推理秒数) 的比值记进
data/rtf_stats.json，同一引擎+模型保留最近若干条；估算 ETA 时取中位数。
中位数对偶发抖动（首次加载模型、系统占用）不敏感，比均值稳。

没有样本时返回 None，调用方退回 progress 里的保守常量。
"""
from __future__ import annotations

import json
import statistics
import threading
from pathlib import Path
from typing import Optional

from app.infra import paths

__all__ = ["record", "rtf_for", "samples", "clear"]

# 每个 (引擎, 模型) 组合保留的样本条数
_KEEP = 20
# 落盘的 RTF 合理区间，超出视为脏数据丢弃
_MIN_RTF = 0.002
_MAX_RTF = 10.0
# 太短的样本噪声大：音频不到 30 秒或推理不到 3 秒不记
_MIN_MEDIA_SEC = 30.0
_MIN_INFER_SEC = 3.0

_lock = threading.Lock()


def _file() -> Path:
    return paths.data_dir() / "rtf_stats.json"


def _key(engine: str, model: str) -> str:
    return f"{engine or 'whisper'}|{model or ''}"


def _load() -> dict:
    fp = _file()
    if not fp.exists():
        return {}
    try:
        data = json.loads(fp.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save(data: dict) -> None:
    fp = _file()
    tmp = fp.with_suffix(".json.tmp")
    try:
        fp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(fp)
    except Exception:
        # 档案是"锦上添花"，读写失败绝不能影响转写主流程
        if tmp.exists():
            try:
                tmp.unlink()
            except Exception:
                pass


def record(engine: str, model: str, media_sec: float, infer_sec: float) -> None:
    """记录一次实测。参数不合法时静默跳过。"""
    try:
        media_sec = float(media_sec or 0.0)
        infer_sec = float(infer_sec or 0.0)
    except (TypeError, ValueError):
        return
    if media_sec < _MIN_MEDIA_SEC or infer_sec < _MIN_INFER_SEC:
        return
    rtf = infer_sec / media_sec
    if not (_MIN_RTF <= rtf <= _MAX_RTF):
        return
    key = _key(engine, model)
    with _lock:
        data = _load()
        series = data.get(key)
        if not isinstance(series, list):
            series = []
        series.append(round(rtf, 5))
        data[key] = series[-_KEEP:]
        _save(data)


def rtf_for(engine: str, model: str) -> Optional[float]:
    """该引擎+模型的实测中位数；无样本返回 None。"""
    key = _key(engine, model)
    with _lock:
        series = _load().get(key)
    if not isinstance(series, list):
        return None
    vals = [float(v) for v in series
            if isinstance(v, (int, float)) and _MIN_RTF <= float(v) <= _MAX_RTF]
    if not vals:
        return None
    return float(statistics.median(vals))


def samples(engine: str, model: str) -> list:
    """调试用：返回该组合的原始样本列表。"""
    with _lock:
        series = _load().get(_key(engine, model))
    return list(series) if isinstance(series, list) else []


def clear() -> None:
    """清空档案（改机器、换模型基准时用）。"""
    with _lock:
        _save({})
