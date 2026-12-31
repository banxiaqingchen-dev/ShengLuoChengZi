"""services 层单元测试（直接运行即可，无需 pytest）。

    python tests/test_services.py

全程离线：ffmpeg 与 whisper-server 都用替身，不碰真实进程。
真实链路验证见 tests/e2e_transcribe.py / tests/e2e_supervisor.py。

覆盖点：
1. services 层零 gradio（分层护栏）
2. 状态机全流程 + 进度单调 + 五格式一次生成
3. 引擎不可用 → 失败态携带中文可读原因
4. 取消 → 终态 CANCELLED（不算失败）
5. 同参数复用缓存（不开线程），改语言则不复用
6. snapshot 为纯字典（无 Job / 无锁 / 无线程对象）
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.models import JobStatus, TranscribeOptions  # noqa: E402
from app.infra import config_store, paths  # noqa: E402
from app.infra.job_store import JobStore  # noqa: E402
from app.infra.whisper_client import EngineUnavailable  # noqa: E402
from app.services import job_runner as jr  # noqa: E402
from app.services.job_runner import JobRunner  # noqa: E402
from app.services.transcribe_service import TranscribeService  # noqa: E402

TMP = os.path.join(tempfile.gettempdir(), "ws_services_test")
SRC_DIR = Path(__file__).resolve().parents[1] / "app" / "services"

RAW = {
    "text": "你好世界",
    "segments": [
        {"start": 0.0, "end": 1.2, "text": "你好"},
        {"start": 1.2, "end": 2.4, "text": "世界"},
    ],
}


# ── 替身 ────────────────────────────────────────────────
class FakeClient:
    def __init__(self, healthy=True, delay=0.0, raise_exc=None):
        self.healthy, self.delay, self.raise_exc = healthy, delay, raise_exc
        self.calls = 0

    def health(self, timeout=1.0):
        return self.healthy

    def transcribe(self, wav_path, options):
        self.calls += 1
        if self.raise_exc:
            raise self.raise_exc
        if self.delay:
            time.sleep(self.delay)
        return dict(RAW)


class FakeMedia:
    def __init__(self, duration=120.0):
        self.duration, self.path = duration, ""
        self.has_video, self.audio_streams, self.container, self.size_bytes = False, [], "", 0


def install_fake_ffmpeg(duration=120.0) -> None:
    """把 job_runner 里的 ffmpeg 依赖整体换成替身。"""
    jr.ff.probe_media = lambda p, timeout=20: FakeMedia(duration)
    jr.ff.get_duration = lambda p, timeout=15: duration
    def _mk(base="whisper"):
        fd, p = tempfile.mkstemp(suffix=".wav", dir=TMP)
        os.close(fd)
        return p
    jr.ff.make_temp_wav = _mk
    def _extract(src, dst, **kw):
        cb = kw.get("on_progress")
        if cb:
            for s in (30.0, 60.0, 90.0, 120.0):
                cb(s)
        Path(dst).write_bytes(b"RIFFfake")
        return dst
    jr.ff.extract_wav = _extract


def setup() -> None:
    shutil.rmtree(TMP, ignore_errors=True)
    os.makedirs(TMP, exist_ok=True)
    config_store.reset_config()
    config_store.get_config()                     # 先 load（会 push 默认 paths）
    paths.set_overrides({"data_dir": TMP})        # 再覆盖，顺序不能反
    assert str(paths.jobs_dir()).startswith(TMP), f"隔离失败: {paths.jobs_dir()}"
    install_fake_ffmpeg()


def teardown() -> None:
    config_store.reset_config()
    shutil.rmtree(TMP, ignore_errors=True)


def make_audio(name="a.wav") -> str:
    """造一个测试音频。

    路径带随机前缀：产物已改为持久化到 data/jobs/<id>/output/，若沿用固定文件名，
    历史任务的指纹（路径+大小+mtime）可能与新任务相同，find_cached 会命中旧任务，
    导致「首次运行应为未缓存」的断言失败。
    """
    p = Path(TMP) / f"{uuid.uuid4().hex[:8]}_{name}"
    p.write_bytes(b"RIFF" + os.urandom(64))
    return str(p)


def new_service(client=None) -> TranscribeService:
    store = JobStore(persist=True)
    return TranscribeService(store=store, runner=JobRunner(store, client=client or FakeClient()))


def wait_terminal(svc: TranscribeService, timeout=10.0) -> dict:
    end = time.time() + timeout
    while time.time() < end:
        snap = svc.snapshot()
        if snap["terminal"]:
            return snap
        time.sleep(0.02)
    raise AssertionError(f"等待终态超时，最后快照={svc.snapshot()}")


# ── 1. 分层护栏 ─────────────────────────────────────────
def test_no_gradio() -> None:
    bad = []
    for f in SRC_DIR.glob("*.py"):
        for i, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            s = line.strip()
            if s.startswith(("import gradio", "from gradio")):
                bad.append(f"{f.name}:{i}")
    assert not bad, f"services 层出现 gradio 依赖：{bad}"
    print("PASS 1 services 层零 gradio 依赖")


# ── 2. 全流程 ───────────────────────────────────────────
def test_full_flow() -> None:
    svc = new_service()
    audio = make_audio()
    jid, cached = svc.start(audio, TranscribeOptions(language="zh"))
    assert not cached and jid
    snap = wait_terminal(svc)
    assert snap["status"] == JobStatus.DONE.value, snap
    assert snap["percent"] == 100.0, snap
    assert snap["has_result"] and set(snap["formats"]) == {
        "text", "srt", "vtt", "json", "verbose_json"}, snap
    text, files = svc.pick("srt")
    assert "00:00:00,000 --> 00:00:01,200" in text, text[:80]
    assert files and all(os.path.exists(p) for p in files)
    assert svc.pick("verbose_json")[1] and len(svc.pick("verbose_json")[1]) == 3
    job = svc.store.get(jid)
    # text 统一按段换行，与 txt/json 落盘、界面预览保持一致
    assert job.text == "你好\n世界" and len(job.segments) == 2, repr(job.text)
    # elapsed 必须是「任务总耗时」，不能被推理段起点覆盖成 0
    assert job.progress.started_at > 0 and job.progress.infer_started_at > 0
    assert job.progress.infer_started_at >= job.progress.started_at
    print(f"PASS 2 全流程 done，五格式齐全，总耗时 {snap['elapsed']}s")


# ── 3. 引擎不可用 ───────────────────────────────────────
def test_engine_down() -> None:
    svc = new_service(FakeClient(healthy=False))
    svc.start(make_audio("b.wav"), TranscribeOptions())
    # _ensure_client() 在引擎不可用时固定轮询 20×0.5s=10s 等冷启动，
    # 与 wait_terminal 默认 10s 超时正好撞线，必然判超时；这里给足余量。
    snap = wait_terminal(svc, timeout=30.0)
    assert snap["status"] == JobStatus.FAILED.value, snap
    assert "引擎" in (snap["error"] or ""), snap["error"]
    assert "Traceback" not in (snap["error"] or ""), "不该把堆栈丢给用户"
    print(f"PASS 3 引擎不可用 → 失败态，提示：{snap['error']}")


# ── 4. 取消 ─────────────────────────────────────────────
def test_cancel() -> None:
    client = FakeClient(delay=1.5)
    svc = new_service(client)
    jid, _ = svc.start(make_audio("c.wav"), TranscribeOptions())
    time.sleep(0.15)
    svc.cancel(wait=3.0)
    snap = svc.snapshot()
    assert snap["status"] == JobStatus.CANCELLED.value, snap
    assert snap["terminal"] and not snap["active"]
    assert snap["error"] is None, "取消不应记为错误"
    print("PASS 4 取消 → CANCELLED 终态，未记为错误")


# ── 5. 缓存复用与指纹 ───────────────────────────────────
def test_cache_reuse() -> None:
    client = FakeClient()
    svc = new_service(client)
    audio = make_audio("e.wav")
    opts = TranscribeOptions(language="zh")
    jid1, cached1 = svc.start(audio, opts)
    wait_terminal(svc)
    assert client.calls == 1 and not cached1

    jid2, cached2 = svc.start(audio, TranscribeOptions(language="zh"))
    assert cached2 and jid2 == jid1, "同参数应复用同一个已完成任务"
    assert client.calls == 1, "命中缓存却又调了引擎"

    jid3, cached3 = svc.start(audio, TranscribeOptions(language="en"))
    assert not cached3 and jid3 != jid1, "改语言仍复用了旧结果（指纹失效）"
    wait_terminal(svc)
    assert client.calls == 2
    print("PASS 6 同参数复用缓存不调引擎；改语言正确重转")


# ── 7. 快照纯净性 ───────────────────────────────────────
def test_snapshot_purity() -> None:
    import threading
    svc = new_service()
    svc.start(make_audio("f.wav"), TranscribeOptions())
    snap = wait_terminal(svc)
    for k, v in snap.items():
        assert isinstance(v, (str, int, float, bool, list, type(None))), \
            f"字段 {k} 不是纯值：{type(v)}"
        assert not isinstance(v, (threading.Thread, threading.Lock().__class__)), k
    assert set(snap) == {
        "job_id", "status", "percent", "detail", "elapsed", "eta",
        "error", "terminal", "active", "has_result", "formats", "duration",
        "kind", "cores", "threads", "backend", "source_note",
        "engine", "model_id",
        "started_at", "finished_at"}, snap.keys()
    # 快照是拷贝：改它不影响存储
    snap["percent"] = -1
    assert svc.snapshot()["percent"] == 100.0
    print("PASS 6 snapshot 为纯字典且与存储隔离")


def main() -> int:
    setup()
    # ★ 固定走 whisper 引擎：job_runner._engine_for 会读全局 models.default_model，
    #   若用户当前默认模型是千问（crispasr），本文件的 fake client 会被绕过、
    #   真的去调 crispasr，导致全流程断言失败。测试结束还原原值。
    from app.infra.config_store import get_config

    cfg = get_config()
    original_default = cfg.get("models.default_model")
    cfg.set("models.default_model", "ggml-base.bin")
    try:
        test_no_gradio()
        test_full_flow()
        test_engine_down()
        test_cancel()
        test_cache_reuse()
        test_snapshot_purity()
        print("ALL_SERVICES_TESTS_OK")
        return 0
    finally:
        if original_default:
            cfg.set("models.default_model", original_default)
        teardown()


if __name__ == "__main__":
    raise SystemExit(main())
