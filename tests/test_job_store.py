"""JobStore 单元测试（直接运行即可，无需 pytest）。

    python tests/test_job_store.py

用 set_overrides({"data_dir": TMP}) 把落盘目录整体指到临时目录，
避免污染真实 data/jobs（这曾经导致上一轮 count 断言失败：
jobs_dir() 派生自 data_dir()，只覆盖 "jobs_dir" 在旧版是无效的）。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.models import Job, JobKind, JobStatus  # noqa: E402
from app.infra import paths  # noqa: E402
from app.infra.job_store import JobStore  # noqa: E402

TMP = os.path.join(tempfile.gettempdir(), "ws_jobstore_test")


def setup() -> None:
    shutil.rmtree(TMP, ignore_errors=True)
    os.makedirs(TMP, exist_ok=True)
    paths.set_overrides({"data_dir": TMP})
    assert str(paths.jobs_dir()).startswith(TMP), f"隔离失败: {paths.jobs_dir()}"


def teardown() -> None:
    shutil.rmtree(TMP, ignore_errors=True)


def new_job(jid: str, **kw) -> Job:
    return Job(id=jid, kind=JobKind.AUDIO, source_path=f"{jid}.wav",
               created_at=time.time(), **kw)


def test_concurrent_isolation(store: JobStore) -> None:
    """1) 三个 Job 并存，只改其中一个不影响其余。"""
    for i in range(3):
        store.create(new_job(f"job{i}"))
    assert store.count() == 3, f"count={store.count()}"
    assert len(store.snapshot()) == 3

    store.update_progress("job1", percent=50.0, stage="inferring")
    assert store.get("job1").progress.percent == 50.0
    assert store.get("job0").progress.percent == 0.0
    assert store.get("job2").progress.percent == 0.0
    print("PASS 1 并发 Job 状态互不干扰")


def test_snapshot_isolation(store: JobStore) -> None:
    """2) snapshot 是深拷贝，UI 改返回值不回灌存储。"""
    snap = store.snapshot()
    target = next(j for j in snap if j.id == "job0")
    target.progress.percent = 999.0
    target.artifacts["txt"] = ["/tmp/x.txt"]
    assert store.get("job0").progress.percent == 0.0, "快照未隔离(progress)"
    assert store.get("job0").artifacts == {}, "快照未隔离(artifacts)"
    print("PASS 2 snapshot 深拷贝隔离")


def test_persist_reload() -> None:
    """3) 落盘 + 新实例重载 + 序列化往返。"""
    store = JobStore(persist=True)
    store.update("job0", status=JobStatus.DONE, text="hello")
    store.set_artifacts("job0", "text", [r"C:\x\t.txt"])
    store.set_contents("job0", "text", "hello")
    store.set_segments("job0", [], text="hello")

    reloaded = JobStore(persist=True)
    j0 = reloaded.get("job0")
    assert j0 is not None, "reload 失败"
    assert j0.status is JobStatus.DONE
    assert j0.text == "hello"
    assert j0.artifacts["text"] == [r"C:\x\t.txt"]
    assert j0.contents["text"] == "hello"
    assert j0.finished_at > 0, "终态未自动打 finished_at"
    print("PASS 3 落盘 reload + 序列化往返")
    return reloaded


def test_restart_demote(store: JobStore) -> None:
    """4) 重启恢复：非终态任务降级为 error，不留幽灵运行中。"""
    # job1/job2 落盘时还是 PENDING，reload 后应被降级
    for jid in ("job1", "job2"):
        j = store.get(jid)
        assert j is not None, f"{jid} 未重载"
        assert j.status is JobStatus.FAILED, f"{jid} 未降级: {j.status}"
        assert j.error == "应用重启导致中断"
        assert j.is_terminal
    # 降级必须已回写磁盘：再开一个实例仍是 error，且不会重复改写 finished_at
    again = JobStore(persist=True)
    assert again.get("job1").status is JobStatus.FAILED
    print("PASS 4 重启恢复降级非终态任务")


def test_purge(store: JobStore) -> None:
    """5) purge 只清超时的终态任务。"""
    old = new_job("old")
    old.created_at = time.time() - 999 * 3600
    old.status = JobStatus.DONE
    old.finished_at = time.time() - 999 * 3600
    store.create(old)
    assert (paths.job_dir("old") / "job.json").exists(), "old 未落盘"

    removed = store.purge(older_than_hours=24)
    assert removed == 1, f"purge 应删 1，实际 {removed}"
    assert store.get("old") is None
    assert not paths.job_dir("old").exists(), "purge 未删磁盘目录"
    assert store.get("job0") is not None, "刚完成的任务被误删"
    print("PASS 5 purge 按时间清理终态任务")


def main() -> int:
    setup()
    try:
        store = JobStore(persist=True)
        test_concurrent_isolation(store)
        test_snapshot_isolation(store)
        reloaded = test_persist_reload()
        test_restart_demote(reloaded)
        test_purge(reloaded)
        print("ALL_JOBSTORE_TESTS_OK")
        return 0
    finally:
        teardown()


if __name__ == "__main__":
    raise SystemExit(main())
