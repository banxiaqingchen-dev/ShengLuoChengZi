"""F1 环境检查离线单测（不依赖真实 ffmpeg / 引擎 / 网络）。

用法：./web/venv/Scripts/python.exe tests/test_env_service.py
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.envtypes import CheckLevel  # noqa: E402
from app.services import env_service as env_service  # noqa: E402
from app.services.env_service import EnvService  # noqa: E402
from app.infra import process_supervisor as psup  # noqa: E402


class FakeSupervisor:
    def __init__(self, engine_exists=True, model_exists=True, running=True,
                 vulkan=()):
        self.engine_exists = engine_exists
        self.model_exists = model_exists
        self._running = running
        self._vulkan = list(vulkan)

    def resolve_engine(self, backend=None):
        if not self.engine_exists:
            raise psup.EngineNotFound("no engine")
        return Path("X:/fake/whisper-server.exe"), backend or "vulkan"

    def resolve_model(self, name):
        if not self.model_exists:
            raise psup.ModelNotFound(f"no model {name}")
        d = Path(tempfile.mkdtemp())
        p = d / name
        p.write_bytes(b"x" * 1024)
        return p

    def is_running(self):
        return self._running


class FakeConfig:
    def __init__(self, data):
        self._data = data

    def get(self, key, default=None):
        cur = self._data
        for part in key.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                return default
        return cur

    def set(self, key, value):
        parts = key.split(".")
        cur = self._data
        for part in parts[:-1]:
            cur = cur.setdefault(part, {})
        cur[parts[-1]] = value


def _cfg(over=None):
    data = {
        "server": {"batch_port": 8080, "realtime_port": 8081, "ui_port": 7860},
        "models": {"default_model": "ggml-large-v3-turbo-q8_0.bin",
                   "vad_model": "ggml-silero-v5.1.2.bin"},
        "hardware": {"preferred_backend": "vulkan"},
        "update": {"sources": ["hf-mirror", "hf", "github"]},
    }
    if over:
        data.update(over)
    return FakeConfig(data)


def make_svc(sup=None, cfg=None):
    return EnvService(cfg=cfg or _cfg(), sup=sup or FakeSupervisor())


# 让 ffmpeg/ffprobe 走不存在路径，保证单测确定性（真实文件也只在 check 时探测）
env_service.paths.ffmpeg_bin = lambda: Path("N:/nope/ffmpeg.exe")
env_service.paths.ffprobe_bin = lambda: Path("N:/nope/ffprobe.exe")


def test_check_count_and_keys():
    rep = make_svc().check()
    # v3.5.36 起 _chk_ports 不再进 check()（界面一打开必然占用 7860，该项恒 WARN），
    # 故 check() 固定 12 项，port.services 只留实现供内部排障调用。
    assert len(rep.items) == 12, len(rep.items)
    keys = {i.key for i in rep.items}
    expected = {
        "runtime.python", "ffmpeg", "ffprobe", "engine.binary",
        "backend.vulkan", "backend.cpu", "backend.cuda",
        "model.primary", "model.vad", "disk.space",
        "network.mirror", "audio.loopback",
    }
    assert keys == expected, keys ^ expected


def test_engine_missing_overall_fail():
    rep = make_svc(sup=FakeSupervisor(engine_exists=False)).check()
    eng = next(i for i in rep.items if i.key == "engine.binary")
    assert eng.level == CheckLevel.FAIL
    assert rep.overall == CheckLevel.FAIL


def test_model_missing():
    rep = make_svc(sup=FakeSupervisor(model_exists=False)).check()
    mp = next(i for i in rep.items if i.key == "model.primary")
    assert mp.level == CheckLevel.FAIL
    assert mp.fix_action == "download_model"


def test_fix_guidance():
    svc = make_svc()
    ok, msg = svc.fix("download_ffmpeg")
    assert ok is False and "ffmpeg" in msg
    ok, msg = svc.fix("reinstall_runtime")
    assert ok is False and "运行时" in msg
    ok, msg = svc.fix("switch_mirror")
    assert ok is True and "切换" in msg


def test_switch_mirror_order():
    cfg = FakeConfig({"update": {"sources": ["a", "b", "c"]}})
    svc = make_svc(cfg=cfg)
    svc.fix("switch_mirror")
    assert cfg.get("update.sources") == ["b", "c", "a"]


def test_deep_sha():
    rep = make_svc().check(deep=True)
    mp = next(i for i in rep.items if i.key == "model.primary")
    assert "sha256" in mp.detail


def test_to_rows_shape():
    rows = make_svc().check().to_rows()
    assert len(rows) == 12
    assert len(rows[0]) == 5


def test_as_dict():
    d = make_svc().check().as_dict()
    assert d["overall"] in ("OK", "WARN", "FAIL", "INFO", "SKIP")
    assert len(d["items"]) == 12
    assert d["items"][0]["key"] == "runtime.python"


def main():
    tests = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and callable(v)]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"  ✓ {t.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"  ✗ {t.__name__}: {e}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"  ✗ {t.__name__}: 异常 {type(e).__name__}: {e}")
    print(f"\nF1 环境检查单测：{len(tests)-failed}/{len(tests)} 通过")
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
