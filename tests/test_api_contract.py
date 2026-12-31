"""API 契约测试（不需要转写引擎，可直接运行）。

    python tests/test_api_contract.py

覆盖：
1. 端点全部注册（OpenAPI 路径数）
2. 健康检查与版本号单一来源
3. 只读域端点可访问（settings / engine / models / hardware / replace.jobs）
4. 设置点路径写入生效（历史的 update() 不解析点号，是本轮要修的缺陷）
5. SSE 进度流：连续多帧 percent 递增，且每帧都调用了 tick()
   —— 这条最关键：tick() 是进度写侧唯一入口，漏调会让进度永远停在 8%
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

from app.api import deps  # noqa: E402
from app.api.server import app  # noqa: E402
from app.infra.config_store import get_config  # noqa: E402
from app import __version__  # noqa: E402


def test_endpoints_registered() -> None:
    with TestClient(app) as c:
        spec = c.get("/api/openapi.json").json()
    paths = set(spec["paths"].keys())
    must_have = {
        "/api/health", "/api/media/inspect", "/api/jobs",
        "/api/jobs/{job_id}/events", "/api/jobs/{job_id}/snapshot",
        "/api/jobs/{job_id}/cancel",
        "/api/replace/jobs", "/api/replace/rulesets",
        "/api/replace/{job_id}/preview", "/api/replace/{job_id}/apply",
        "/api/replace/{job_id}/apply-first", "/api/replace/{job_id}/undo",
        "/api/env", "/api/env/fix",
        "/api/hardware", "/api/hardware/apply", "/api/hardware/retry",
        "/api/models", "/api/models/scan", "/api/models/migrate",
        "/api/models/check-updates", "/api/models/download",
        "/api/engine", "/api/engine/start", "/api/engine/stop", "/api/engine/restart",
        "/api/settings",
    }
    missing = must_have - paths
    assert not missing, f"缺少端点：{sorted(missing)}"
    print(f"PASS 1 端点注册完整（共 {len(paths)} 条路径，必备 {len(must_have)} 条齐全）")


def test_health_and_version() -> None:
    with TestClient(app) as c:
        r = c.get("/api/health")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["version"] == __version__, "版本号必须来自 app/__version__.py 单一来源"
    print(f"PASS 2 健康检查可用，版本 {body['version']}")


def test_readonly_domains() -> None:
    with TestClient(app) as c:
        cases = {
            "/api/settings": 200,
            "/api/engine": 200,
            "/api/models": 200,
            "/api/hardware": 200,
            "/api/replace/jobs": 200,
            "/api/replace/rulesets": 200,
        }
        for path, want in cases.items():
            r = c.get(path)
            assert r.status_code == want, f"{path} → {r.status_code} {r.text[:120]}"
    # 结构抽查
    with TestClient(app) as c:
        eng = c.get("/api/engine").json()
        assert {"running", "host", "port"} <= set(eng.keys()), eng
        jobs = c.get("/api/replace/jobs").json()
        assert isinstance(jobs, list)
        if jobs:
            assert {"id", "filename", "status"} <= set(jobs[0].keys()), jobs[0]
    print("PASS 3 只读域端点全部 200，结构字段符合契约")


def test_settings_dot_path() -> None:
    """点路径写入必须真正落到嵌套结构里，而不是生成扁平字面键。"""
    cfg = get_config()
    original = cfg.get("ui.poll_interval_ms")
    try:
        with TestClient(app) as c:
            r = c.patch("/api/settings", json={"patch": {"ui.poll_interval_ms": 1500}})
            assert r.status_code == 200, r.text
            assert cfg.get("ui.poll_interval_ms") == 1500, "点路径未生效"
            # 扁平字面键不应出现
            flat = cfg.as_dict().get("ui.poll_interval_ms")
            assert flat is None, "出现了扁平字面键，说明用错了 update()"
        print("PASS 4 设置点路径写入生效（ui.poll_interval_ms = 1500）")
    finally:
        if original is not None:
            cfg.set("ui.poll_interval_ms", original)


class _FakeSvc:
    """假 service：每帧 percent 递增，第 3 帧进入终态。"""

    def __init__(self) -> None:
        self.tick_calls = 0

    def tick(self, job_id=None):
        self.tick_calls += 1
        pct = self.tick_calls * 30.0
        terminal = self.tick_calls >= 3
        return {
            "job_id": "fake", "status": "done" if terminal else "inferring",
            "percent": min(pct, 100.0), "detail": f"第{self.tick_calls}帧",
            "elapsed": float(self.tick_calls), "eta": 0.0,
            "error": None, "terminal": terminal, "active": not terminal,
            "has_result": terminal, "formats": [], "duration": 60.0,
        }

    def snapshot(self, job_id=None):
        return self.tick(job_id)


def test_sse_progress_advances() -> None:
    """SSE 必须连续推帧且每帧调用 tick()（否则推理期进度永远停在 8%）。"""
    fake = _FakeSvc()
    real = deps.transcribe
    deps.transcribe = lambda: fake
    try:
        frames: list[dict] = []
        with TestClient(app) as c:
            with c.stream("GET", "/api/jobs/fake/events") as r:
                assert r.status_code == 200, r.status_code
                assert "text/event-stream" in r.headers.get("content-type", "")
                for line in r.iter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    if not payload:
                        continue
                    frames.append(json.loads(payload))
                    if frames[-1].get("terminal"):
                        break
        assert len(frames) >= 3, f"SSE 帧数不足：{len(frames)}"
        pcts = [f["percent"] for f in frames]
        assert pcts == sorted(pcts) and pcts[-1] > pcts[0], f"进度未递增：{pcts}"
        assert fake.tick_calls >= 3, f"tick 只被调了 {fake.tick_calls} 次"
        print(f"PASS 6 SSE 连续 {len(frames)} 帧进度递增 {pcts}，"
              f"tick 被调用 {fake.tick_calls} 次")
    finally:
        deps.transcribe = real


def main() -> int:
    test_endpoints_registered()
    test_health_and_version()
    test_readonly_domains()
    test_settings_dot_path()
    test_sse_progress_advances()
    print("ALL_API_CONTRACT_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
