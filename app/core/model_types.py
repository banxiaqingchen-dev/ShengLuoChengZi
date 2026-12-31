"""模型迁移相关的纯数据类型（core 层，无副作用）。

仅承载「模型条目 / 迁移计划 / 迁移结果」的数据结构，供 services 组装、ui 只读消费。
实际的文件搬运（os.replace / copy）放在 services/model_service.py。
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class ModelEntry:
    """一个已发现的模型文件。"""

    name: str
    path: str
    size_bytes: int = 0
    mtime: float = 0.0

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "path": self.path,
            "size_mb": round(self.size_bytes / (1024 * 1024), 1),
            "mtime": self.mtime,
        }


@dataclass
class MigrationPlan:
    """一次迁移的计划。mode: move | copy | register。"""

    source_dir: str
    dest_dir: str
    mode: str = "move"

    def as_dict(self) -> dict:
        return {"source_dir": self.source_dir, "dest_dir": self.dest_dir, "mode": self.mode}


@dataclass
class MigrationResult:
    """迁移执行结果。"""

    ok: bool
    mode: str
    message: str = ""
    moved: list = field(default_factory=list)  # list[str] 已搬运/登记的路径

    def as_dict(self) -> dict:
        return {"ok": self.ok, "mode": self.mode, "message": self.message, "moved": self.moved}


@dataclass
class DownloadTask:
    """一个模型下载任务的可观察状态（F2）。

    status 取值：pending | downloading | verifying | done | error | cancelled
    """

    key: str
    filename: str
    status: str = "pending"
    done_bytes: int = 0
    total_bytes: int = 0          # 未知时为 0（纯增量显示）
    speed_bps: float = 0.0
    error: str = ""
    started_at: float = 0.0

    def as_dict(self) -> dict:
        total = self.total_bytes or 0
        pct = (100.0 * self.done_bytes / total) if total > 0 else 0.0
        return {
            "key": self.key,
            "filename": self.filename,
            "status": self.status,
            "done_bytes": self.done_bytes,
            "total_bytes": total,
            "pct": round(min(100.0, max(0.0, pct)), 1),
            "done_mb": round(self.done_bytes / (1024 * 1024), 1),
            "total_mb": round(total / (1024 * 1024), 1) if total else 0,
            "speed_kb": round(self.speed_bps / 1024, 1),
            "error": self.error,
        }


@dataclass
class UpdateInfo:
    """单个已装模型的更新检查结果（F2）。"""

    filename: str
    local_size: int = 0
    remote_size: int = 0
    etag_local: str = ""
    etag_remote: str = ""
    has_update: bool = False
    reason: str = ""

    def as_dict(self) -> dict:
        return {
            "filename": self.filename,
            "local_size": self.local_size,
            "remote_size": self.remote_size,
            "etag_local": self.etag_local,
            "etag_remote": self.etag_remote,
            "has_update": self.has_update,
            "reason": self.reason,
        }
