"""多任务状态仓库（infra 层）。线程安全，内存为主，关键节点原子落盘。

职责（对齐 docs/PLAN.md §3 模块表）：
- 持有多个 Job 的生命周期状态，供 service（写）与 UI（只读 snapshot）共享。
- 所有写操作在单把 RLock 下串行，snapshot 返回深拷贝，UI 拿到后随便改不回灌。
- 落盘采用「写 .tmp → replace」原子模式（与 config_store 一致），失败不致命。

线程句柄（Thread）**不进 JobStore**，由 service 用独立 dict[job_id, Thread] 管理。
"""
from __future__ import annotations

import copy
import json
import threading
import time
from typing import Optional

from app.core.models import Job, JobStatus
from app.infra import paths


class JobStore:
    def __init__(self, persist: bool = True):
        self._lock = threading.RLock()
        self._jobs: dict[str, Job] = {}
        self._persist = persist
        if persist:
            self._load_all()

    # ── 写 ─────────────────────────────────────────────
    def create(self, job: Job) -> None:
        with self._lock:
            self._jobs[job.id] = job
            self._save(job)

    def update(self, job_id: str, **fields) -> None:
        """写 Job 顶层字段（status/error/cancel_flag/text/...）。"""
        with self._lock:
            job = self._require(job_id)
            for k, v in fields.items():
                if k == "status" and not isinstance(v, JobStatus):
                    v = JobStatus(v)
                if hasattr(job, k):
                    setattr(job, k, v)
            self._touch(job)
            self._save(job)

    def update_progress(self, job_id: str, percent=None, stage=None,
                        detail=None, persist: bool = True, **extra) -> None:
        """写 Progress 子字段（避免点路径，显式且安全）。

        persist=False 用于高频进度推进（UI 每秒轮询、ffmpeg 进度回调）：
        只更新内存，不落盘。进度本就是易失信息 —— 进程重启后非终态任务
        会被 _load_all 降级为失败，保留一个过期百分比没有意义，反而让
        SSD 每秒挨一次小写。阶段切换与终态仍然落盘。
        """
        with self._lock:
            job = self._require(job_id)
            p = job.progress
            if percent is not None:
                p.percent = float(percent)
            if stage is not None:
                p.stage = stage
            if detail is not None:
                p.detail = detail
            for k, v in extra.items():
                if hasattr(p, k):
                    setattr(p, k, v)
            self._touch(job)
            if persist:
                self._save(job)

    def set_artifacts(self, job_id: str, fmt_code: str, file_paths) -> None:
        with self._lock:
            job = self._require(job_id)
            job.artifacts[fmt_code] = list(file_paths)
            self._save(job)

    def set_contents(self, job_id: str, fmt_code: str, text: str) -> None:
        with self._lock:
            job = self._require(job_id)
            job.contents[fmt_code] = text
            self._save(job)

    def set_segments(self, job_id: str, segments, text: str = "") -> None:
        with self._lock:
            job = self._require(job_id)
            job.segments = list(segments)
            if text:
                job.text = text
            self._save(job)

    # ── 读 ─────────────────────────────────────────────
    def cancel_requested(self, job_id: str) -> bool:
        """读取消标志，不深拷贝、不加锁。

        片循环每片都要问一次，走 get() 会把整个 Job（含 segments）深拷贝一遍，
        几千段的任务上开销很实在。这里只读一个 bool，dict.get 在 GIL 下安全。
        """
        j = self._jobs.get(job_id)
        return bool(j is not None and getattr(j, "cancel_flag", False))

    def peek(self, job_id: str) -> Optional[Job]:
        """只读引用，不深拷贝、不加锁。

        取全文、术语归一预览、词典预览这类接口只读 segments 与状态，走 get()
        等于每次白拷一份几 MB 的对象（三千多段的任务实测六十到九十毫秒）。
        调用方严禁修改返回值，要改一律走 set_segments 等写入口。
        """
        return self._jobs.get(job_id)

    def get(self, job_id: str) -> Optional[Job]:
        with self._lock:
            j = self._jobs.get(job_id)
            return copy.deepcopy(j) if j else None

    def snapshot(self, include_terminal: bool = True) -> list[Job]:
        """返回所有 Job 的深拷贝列表，UI 安全消费。"""
        with self._lock:
            jobs = list(self._jobs.values())
            if not include_terminal:
                jobs = [j for j in jobs if not j.is_terminal]
            return copy.deepcopy(jobs)

    def refs(self) -> list[Job]:
        """返回所有 Job 的只读引用列表，不做深拷贝。

        列表类接口只读 id / 文件名 / 状态 / 时长 / 产物标记，不需要整份 segments。
        实测 49 个任务、15.5 万段时 deepcopy 一次 1.9~2.2 秒，而浅引用不足 1 毫秒。
        与 peek 同一条纪律：调用方严禁修改返回值，要改一律走 set_segments 等写入口。
        """
        with self._lock:
            return list(self._jobs.values())

    def count(self) -> int:
        with self._lock:
            return len(self._jobs)

    # ── 清理 ───────────────────────────────────────────
    def purge(self, older_than_hours: int = 24) -> int:
        """删除超过 N 小时的终态任务（内存 + 落盘目录）。"""
        cutoff = time.time() - older_than_hours * 3600
        removed = 0
        with self._lock:
            stale = [
                j for j in self._jobs.values()
                if j.is_terminal and (j.finished_at or j.created_at) < cutoff
            ]
            for j in stale:
                del self._jobs[j.id]
                self._remove_disk(j.id)
                removed += 1
        return removed

    def remove(self, job_id: str, remove_files: bool = True) -> bool:
        """从内存移除单个任务，可选连同落盘目录一起删。

        内存是权威：此前删掉磁盘目录后，GET /api/replace/jobs 仍会把已删
        任务列出来，只能靠重启进程清干净。有这个入口就不必重启。
        """
        with self._lock:
            if self._jobs.pop(job_id, None) is None:
                return False
            if remove_files:
                self._remove_disk(job_id)
        return True

    def reload(self) -> int:
        """按磁盘现状重建内存索引，返回重建后的任务数。

        只保留磁盘上真实存在的任务，内存里那些磁盘已被删的残留一并消失。
        """
        with self._lock:
            self._jobs.clear()
            self._load_all()
            return len(self._jobs)

    # ── 内部 ───────────────────────────────────────────
    def _require(self, job_id: str) -> Job:
        j = self._jobs.get(job_id)
        if j is None:
            raise KeyError(f"no such job: {job_id}")
        return j

    def _touch(self, job: Job) -> None:
        job.progress.updated_at = time.time()
        if job.is_terminal and not job.finished_at:
            job.finished_at = time.time()

    def _save(self, job: Job) -> None:
        if not self._persist:
            return
        try:
            d = paths.job_dir(job.id)
            d.mkdir(parents=True, exist_ok=True)
            tmp = d / "job.json.tmp"
            tmp.write_text(
                json.dumps(job.to_dict(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            tmp.replace(d / "job.json")
        except Exception:
            # 落盘失败不致命：内存状态仍是权威
            pass

    def _remove_disk(self, job_id: str) -> None:
        try:
            d = paths.job_dir(job_id)
            if d.exists():
                import shutil
                shutil.rmtree(d, ignore_errors=True)
        except Exception:
            pass

    def _load_all(self) -> None:
        """从磁盘恢复历史任务。

        非终态任务的工作线程随上次进程一起消失了，原样载入会让 UI 出现
        永远不动的「幽灵运行中」。这里统一降级为失败并保留记录，用户能
        看到「上次跑到一半」，但不会被当成活任务。
        """
        base = paths.jobs_dir()
        if not base.exists():
            return
        now = time.time()
        for f in base.rglob("job.json"):
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
                job = Job.from_dict(d)
            except Exception:
                continue
            if not job.is_terminal:
                job.status = JobStatus.FAILED
                job.error = "应用重启导致中断"
                job.finished_at = job.finished_at or now
                self._jobs[job.id] = job
                self._save(job)
            else:
                self._jobs[job.id] = job


# ── 进程内唯一仓库 ─────────────────────────────────────
_SHARED: Optional["JobStore"] = None
_SHARED_LOCK = threading.Lock()


def get_job_store() -> "JobStore":
    """返回进程内唯一的持久化仓库。

    ★ 为什么必须唯一：每个 JobStore(persist=True) 在构造时都跑一次
    _load_all()，把磁盘上所有非终态任务降级成 FAILED（"应用重启导致中断"）。
    那条规则只对「上一次进程遗留的任务」成立。只要还有第二处代码 new 一个
    持久化仓库，就会把本进程正在推理的任务写死成失败——2026-12-26 转写跑到
    12% 被标记失败，就是 note/polish/interview 三个服务在模块加载时各自
    JobStore() 造成的。所有服务一律通过本函数取仓库，禁止裸造。
    """
    global _SHARED
    if _SHARED is None:
        with _SHARED_LOCK:
            if _SHARED is None:
                _SHARED = JobStore(persist=True)
    return _SHARED
