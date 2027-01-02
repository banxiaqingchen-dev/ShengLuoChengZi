"""批量任务编排层：队列、状态机、batch.json 落盘与重启恢复。

设计正本：docs/BATCH_SERIAL_PLAN_20261226.md（§3 状态、§5 数据模型、§6 执行循环、§11 恢复）。

四条硬约束，改代码前先读方案对应章节：

1. 进度只由 app/api/server.py 的常驻心跳调 tick() 推进。本模块绝不调 tick()，
   snapshot() 是纯读快照，读多少次都不改变进度（§6.6）。
2. 不裸造 JobStore。任何 JobStore(persist=True) 构造时都会跑 _load_all()，
   把当前进程正在跑的任务写死成 FAILED。任务状态一律走 TranscribeService.snapshot(job_id)。
3. 批次互斥位 _active_batch_id 只在 _run_loop 的 finally 里释放，
   不要在各个 return 之前散着写（§6.1）。
4. 三态用 Submit 枚举，不用空串当哨兵。空串不是 None，
   会让刚标 failed 的项又被主循环改回 running，队列卡死（§6.1 硬约束 1）。
"""

from __future__ import annotations

import enum
import json
import logging
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional
from app.i18n import t

from app.core.models import JobKind, TranscribeOptions
from app.infra import paths
from app.infra.config_store import get_config

logger = logging.getLogger(__name__)

# ── 媒体白名单：只在后端维护一份，前端不做同源判断（方案 §14.2 第 16 条）──
AUDIO_EXTS = {
    ".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg", ".opus",
    ".wma", ".amr", ".aiff", ".aif", ".ape", ".caf",
}
VIDEO_EXTS = {
    ".mp4", ".mkv", ".mov", ".avi", ".flv", ".webm", ".ts",
    ".m4v", ".wmv", ".mpg", ".mpeg", ".3gp", ".rmvb",
}
MEDIA_EXTS = AUDIO_EXTS | VIDEO_EXTS

# 状态全集（方案 §3）：pending/running/waiting 过渡，
# done/partial/cancelled 收敛终态，interrupted 恢复态。
BATCH_ACTIVE = ("running", "waiting")   # 占着批次互斥位的两种
BATCH_TERMINAL = ("done", "partial", "cancelled")
ITEM_RETRYABLE = ("failed", "skipped", "cancelled")

# 与 app/core/models.py 的 TranscribeOptions 一一对齐（方案 §5.1）
OPTION_KEYS = (
    "language", "translate", "model_id", "initial_prompt", "vad",
    "audio_stream_index", "beam_size", "temperature", "keep_audio", "align",
    "domain",
)


# ── 异常：路由层按 status_code 转 HTTP 码 ──
class BatchError(Exception):
    status_code = 400


class BatchBadRequest(BatchError):
    status_code = 400


class BatchNotFound(BatchError):
    status_code = 404


class BatchBusy(BatchError):
    """批次互斥：已有别的批次占着执行位。"""
    status_code = 409


class BatchConflict(BatchError):
    """状态冲突：当前批次状态不允许这个动作。"""
    status_code = 409


class Submit(enum.Enum):
    """_submit_with_wait 的返回值三态。"""
    SUCCESS = "success"            # 已拿到 job_id，可以等终态
    ABORT = "abort"                # 等待期间被取消，退出循环
    ITEM_FAILED = "item_failed"    # 该项已就地标 failed，主循环跳过它


def default_options() -> dict[str, Any]:
    """批次 options 的默认值，字段与 TranscribeOptions 对齐。

    audio_stream_index 与 temperature 首版不对外暴露，落盘写默认值。
    """
    return {
        "language": "auto",
        "translate": False,
        "model_id": "",
        "initial_prompt": "",
        "vad": True,
        "audio_stream_index": 0,
        "beam_size": -1,
        "temperature": 0.0,
        "keep_audio": False,
        "align": True,
        # 行业表：留空＝每个任务各自按目录与标题自动判定
        "domain": "",
    }


class BatchService:
    """串行批次编排。一个进程一份，通过 get_batch_service() 取。"""

    def __init__(self, tsvc: Any = None) -> None:
        self._lock = threading.RLock()
        self._batches: dict[str, dict] = {}
        self._loaded = False
        # 与 transcribe_service 同源单例，延迟取，避免导入期就把服务建起来
        self._tsvc = tsvc
        self._active_batch_id: Optional[str] = None
        # 两个内存标记，不落盘：重启后 cancel 早已无意义（方案 §6.3）
        self._skip_requested: dict[str, int] = {}
        self._cancel_requested: dict[str, bool] = {}
        # 当前项 job_id：cancel/skip 必须显式传它，不能靠 tsvc 回落 _current（§6.3）
        self._current_job_id: dict[str, str] = {}

    # ── 基础设施 ──

    @property
    def tsvc(self) -> Any:
        if self._tsvc is None:
            from app.services.transcribe_service import get_service
            self._tsvc = get_service()
        return self._tsvc

    @staticmethod
    def _root() -> Path:
        return paths.data_dir() / "batches"

    def _path(self, batch_id: str) -> Path:
        return self._root() / batch_id / "batch.json"

    def _ensure_loaded(self) -> None:
        """惰性加载 + 重启恢复。首次请求或首次 start 时跑一次。"""
        with self._lock:
            if self._loaded:
                return
            self._loaded = True
            root = self._root()
            if not root.is_dir():
                return
            for sub in sorted(root.iterdir()):
                if not sub.is_dir():
                    continue
                f = sub / "batch.json"
                if not f.is_file():
                    continue
                try:
                    data = json.loads(f.read_text(encoding="utf-8"))
                    if not isinstance(data, dict) or not data.get("id"):
                        raise ValueError(t("缺少 id 字段"))
                except Exception as e:  # noqa: BLE001
                    # 坏文件跳过并留路径，不删除不覆盖（方案 §11 第三处边界）
                    logger.warning("批次记录解析失败，已跳过：%s（%s）", f, e)
                    continue
                self._normalize(data)
                self._batches[data["id"]] = data
            for bid in list(self._batches):
                try:
                    self._recover(self._batches[bid])
                except Exception:  # noqa: BLE001
                    logger.exception("批次恢复失败：%s", bid)

    def _normalize(self, batch: dict) -> None:
        """补字段，兜住手工改坏或旧版本数据。"""
        batch.setdefault("created_at", time.time())
        batch.setdefault("updated_at", batch.get("created_at"))
        batch.setdefault("status", "pending")
        opts = default_options()
        for k, v in (batch.get("options") or {}).items():
            if k in OPTION_KEYS:
                opts[k] = v
        batch["options"] = opts
        batch.setdefault("reuse_cache", True)
        items = batch.get("items") or []
        batch["items"] = items
        seq = int(batch.get("seq") or 0)
        for i, it in enumerate(items):
            it.setdefault("idx", i + 1)
            it.setdefault("order", it["idx"])
            # no 是显示序号，创建时按列表位置冻结，之后不再变。
            # 旧批次没有这个字段，按加载时的列表位置回填，正好回到创建顺序。
            it.setdefault("no", i + 1)
            it.setdefault("name", Path(str(it.get("source_path") or "")).name)
            it.setdefault("source_path", "")
            it.setdefault("kind", "audio")
            it.setdefault("job_id", "")
            it.setdefault("status", "queued")
            it.setdefault("error", "")
            it.setdefault("cached", False)
            it.setdefault("added_at", batch.get("created_at"))
            it.setdefault("started_at", None)
            it.setdefault("finished_at", None)
            it.setdefault("duration", None)
            seq = max(seq, int(it.get("order") or 0))
        batch["seq"] = seq

    def _save(self, batch: dict) -> None:
        """原子写：先写 batch.json.tmp 再 os.replace。"""
        batch["updated_at"] = time.time()
        p = self._path(batch["id"])
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.parent / "batch.json.tmp"
        tmp.write_text(json.dumps(batch, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)

    def _batch(self, batch_id: str) -> dict:
        b = self._batches.get(batch_id)
        if b is None:
            raise BatchNotFound(f"批次不存在：{batch_id}")
        return b

    @staticmethod
    def _counts(batch: dict) -> dict[str, int]:
        c = {"total": 0, "queued": 0, "running": 0, "done": 0,
             "failed": 0, "skipped": 0, "cancelled": 0}
        for it in batch.get("items") or []:
            c["total"] += 1
            st = str(it.get("status") or "")
            if st in c:
                c[st] += 1
        return c

    def _summary(self, batch_id: str) -> dict:
        with self._lock:
            b = self._batch(batch_id)
            return {"ok": True, "batch_id": batch_id,
                    "status": b.get("status"), "counts": self._counts(b)}

    def _get_status(self, batch_id: str) -> str:
        with self._lock:
            return str(self._batch(batch_id).get("status") or "")

    def _set_status(self, batch_id: str, status: str, **fields: Any) -> None:
        with self._lock:
            b = self._batch(batch_id)
            if b.get("status") == status and not fields:
                return          # 状态没变就不重写 batch.json（方案 §14.6 第 5 条）
            b["status"] = status
            b.update(fields)
            self._save(b)

    def _mark(self, batch_id: str, idx: int, status: str, **fields: Any) -> None:
        """统一签名：收 idx 不收 item 对象。

        _next_queued 返回的是拷贝，改拷贝不写盘，重启就全丢（§6.1 硬约束 2）。
        """
        with self._lock:
            b = self._batch(batch_id)
            for it in b.get("items") or []:
                if int(it.get("idx") or 0) == int(idx):
                    it["status"] = status
                    it.update(fields)
                    self._save(b)
                    return
            logger.warning("批次 %s 没有第 %s 项，状态迁移被丢弃", batch_id, idx)

    def _patch(self, batch_id: str, idx: int, **fields: Any) -> None:
        """只改字段不动 status。"""
        with self._lock:
            b = self._batch(batch_id)
            for it in b.get("items") or []:
                if int(it.get("idx") or 0) == int(idx):
                    it.update(fields)
                    self._save(b)
                    return

    # ── 目录展开与创建 ──

    def scan(self, dir_path: str) -> dict:
        """把一个目录展开成媒体清单，只读当前一层，不递归。"""
        raw = (dir_path or "").strip().strip('"')
        if not raw:
            raise BatchBadRequest("请填写目录路径")
        d = Path(raw).expanduser()
        if not d.is_dir():
            raise BatchBadRequest(f"目录不存在：{raw}")
        try:
            entries = sorted(d.iterdir(), key=lambda p: p.name.lower())
        except OSError as e:
            raise BatchBadRequest(f"无法读取目录：{e}") from e

        files: list[dict] = []
        skipped: list[dict] = []
        for p in entries:
            try:
                if p.is_dir():
                    skipped.append({"name": p.name, "reason": "子目录不展开"})
                    continue
                ext = p.suffix.lower()
                if ext not in MEDIA_EXTS:
                    skipped.append({"name": p.name, "reason": "不支持的格式"})
                    continue
                st = p.stat()
                files.append({"path": str(p), "name": p.name,
                              "ext": ext.lstrip("."), "size": int(st.st_size)})
            except OSError as e:
                skipped.append({"name": p.name, "reason": f"读不出文件信息：{e}"})
        return {"dir": str(d), "files": files, "skipped": skipped}

    def create(self, paths_list: list[str], options: Optional[dict] = None,
               reuse_cache: bool = True) -> dict:
        """创建批次。只收文件路径，目录一律先走 /batch/scan。"""
        self._ensure_loaded()
        opts = self._clean_options(options or {})

        # model_id 是唯一引擎真相，创建时固化（方案 §14.6 第 1 条）
        model_id = str(opts.get("model_id") or "").strip()
        if not model_id:
            model_id = str(get_config().get("models.default_model", "") or "").strip()
        if not model_id:
            raise BatchBadRequest("未配置默认模型，请先在设置里选择转写模型")
        if not (paths.models_dir() / model_id).is_file():
            raise BatchBadRequest(f"模型文件不存在：{model_id}")
        opts["model_id"] = model_id

        now = time.time()
        items: list[dict] = []
        rejected: list[dict] = []
        for raw in paths_list or []:
            p_raw = str(raw or "").strip().strip('"')
            if not p_raw:
                continue
            p = Path(p_raw).expanduser()
            if p.is_dir():
                rejected.append({"path": str(p), "reason": "是目录，请先用 /batch/scan 展开"})
                continue
            if not p.is_file():
                rejected.append({"path": str(p), "reason": "文件不存在"})
                continue
            ext = p.suffix.lower()
            if ext not in MEDIA_EXTS:
                rejected.append({"path": str(p),
                                 "reason": f"不支持的格式：{ext or '无扩展名'}"})
                continue
            idx = len(items) + 1
            items.append({
                "idx": idx,
                "order": idx,
                "no": idx,
                "name": p.name,
                "source_path": str(p),
                "kind": "video" if ext in VIDEO_EXTS else "audio",
                "job_id": "",
                "status": "queued",
                "error": "",
                "cached": False,
                "added_at": now,
                "started_at": None,
                "finished_at": None,
                "duration": None,
            })

        if not items:
            raise BatchBadRequest("没有可转写的文件")

        batch = {
            "id": uuid.uuid4().hex[:12],
            "created_at": now,
            "updated_at": now,
            "status": "pending",
            "seq": len(items),
            "options": opts,
            "reuse_cache": bool(reuse_cache),
            "items": items,
        }
        with self._lock:
            self._batches[batch["id"]] = batch
            self._save(batch)
        return {"batch_id": batch["id"], "items": items, "rejected": rejected}

    def _clean_options(self, incoming: dict) -> dict:
        opts = default_options()
        for k in OPTION_KEYS:
            if k in incoming and incoming[k] is not None:
                opts[k] = incoming[k]
        opts["language"] = str(opts.get("language") or "auto")
        opts["translate"] = bool(opts.get("translate"))
        opts["vad"] = bool(opts.get("vad"))
        opts["keep_audio"] = bool(opts.get("keep_audio"))
        opts["align"] = bool(opts.get("align"))
        opts["initial_prompt"] = str(opts.get("initial_prompt") or "")
        opts["model_id"] = str(opts.get("model_id") or "")
        opts["domain"] = str(opts.get("domain") or "")
        try:
            opts["audio_stream_index"] = int(opts.get("audio_stream_index") or 0)
        except (TypeError, ValueError):
            opts["audio_stream_index"] = 0
        try:
            bs = opts.get("beam_size")
            opts["beam_size"] = int(-1 if bs is None else bs)
        except (TypeError, ValueError):
            opts["beam_size"] = -1
        try:
            opts["temperature"] = float(opts.get("temperature") or 0.0)
        except (TypeError, ValueError):
            opts["temperature"] = 0.0
        return opts

    # ── 查询 ──

    def list_batches(self) -> list[dict]:
        self._ensure_loaded()
        with self._lock:
            rows = sorted(self._batches.values(),
                          key=lambda b: float(b.get("updated_at") or 0), reverse=True)
            return [{"id": b["id"], "status": b.get("status"),
                     "counts": self._counts(b), "created_at": b.get("created_at")}
                    for b in rows]

    def detail(self, batch_id: str) -> dict:
        self._ensure_loaded()
        with self._lock:
            b = self._batch(batch_id)
            snapshot = json.loads(json.dumps(b, ensure_ascii=False))
        snapshot["runtime"] = self._runtime(snapshot)
        return snapshot

    def _runtime(self, batch: dict) -> dict:
        counts = self._counts(batch)
        cur = next((it for it in batch.get("items") or []
                    if it.get("status") == "running"), None)
        current = None
        elapsed_current = 0.0
        eta_current = 0.0
        if cur is not None:
            jid = str(cur.get("job_id") or "")
            snap = {}
            if jid:
                try:
                    snap = self.tsvc.snapshot(jid) or {}
                except Exception:  # noqa: BLE001
                    logger.exception("读快照失败：%s", jid)
            if snap.get("job_id"):
                current = {
                    "idx": cur.get("idx"),
                    "no": cur.get("no") or cur.get("idx"),
                    "status": snap.get("status"),
                    "percent": float(snap.get("percent") or 0.0),
                    "detail": str(snap.get("detail") or ""),
                    "elapsed": float(snap.get("elapsed") or 0.0),
                    "eta": float(snap.get("eta") or 0.0),
                }
                # 运行中就把时长补进批次项。视频时长在任务提交时已由 ffprobe 探测过，
                # 没必要等终态才回写，否则列表里正在跑的那行一直是「—」。
                # 只在缺失时写一次，避免每次轮询都落盘。
                if not cur.get("duration"):
                    try:
                        dv = float(snap.get("duration") or 0.0)
                    except (TypeError, ValueError):
                        dv = 0.0
                    if dv > 0:
                        try:
                            self._patch(batch.get("id"), cur.get("idx"), duration=dv)
                        except Exception:  # noqa: BLE001 仅显示用，失败不阻断汇总
                            logger.exception("运行中回写时长失败：%s", jid)
                elapsed_current = float(snap.get("elapsed") or 0.0)
                # eta 判空按 0 判，不按 None 判：两处快照都不会给 None（§14.6 第 8 条）
                if str(snap.get("status") or "") == "inferring":
                    e = float(snap.get("eta") or 0.0)
                    eta_current = e if e > 0 else 0.0
            else:
                current = {"idx": cur.get("idx"),
                           "no": cur.get("no") or cur.get("idx"),
                           "status": cur.get("status"),
                           "percent": 0.0, "detail": "", "elapsed": 0.0, "eta": 0.0}

        # elapsed 口径（§14.7 第 9 条）：已花时间按「时间戳均非 null 且非 cached」统计，
        # 失败/跳过项花掉的时间也要算进去，不能只取 done 项，否则 partial 批次会显示 0。
        elapsed_samples = []
        # 均值样本（只用于 eta）：done 且非 cached，且 started_at / finished_at 都非 null
        samples = []
        for it in batch.get("items") or []:
            if it.get("cached"):
                continue
            s, f0 = it.get("started_at"), it.get("finished_at")
            if s is None or f0 is None:
                continue
            delta = max(0.0, float(f0) - float(s))
            elapsed_samples.append(delta)
            if it.get("status") == "done":
                samples.append(delta)

        elapsed_total = sum(elapsed_samples) + elapsed_current
        eta_remaining = None
        if samples:
            avg = sum(samples) / len(samples)
            rest = int(counts.get("queued") or 0)
            if rest > 0 or eta_current > 0:
                eta_remaining = round(eta_current + rest * avg, 1)

        return {
            "busy": self._active_batch_id == batch.get("id"),
            "waiting_other": batch.get("status") == "waiting",
            "current": current,
            "counts": counts,
            "elapsed_total": round(elapsed_total, 1),
            "eta_remaining": eta_remaining,
        }

    # ── 状态机 ──

    def _is_cancelled(self, batch_id: str) -> bool:
        """统一口径：批次状态是 cancelled，或取消标记为真（§6.1）。"""
        with self._lock:
            b = self._batches.get(batch_id)
            if b is None:
                return True
            return b.get("status") == "cancelled" or bool(self._cancel_requested.get(batch_id))

    def _next_queued(self, batch_id: str) -> Optional[dict]:
        """queued 中 order 最小者，返回轻量拷贝（含 idx）。"""
        with self._lock:
            b = self._batch(batch_id)
            cand = [it for it in b.get("items") or [] if it.get("status") == "queued"]
            if not cand:
                return None
            it = min(cand, key=lambda x: float(x.get("order") or 0))
            return dict(it)

    def _running_item(self, batch_id: str) -> Optional[dict]:
        with self._lock:
            b = self._batch(batch_id)
            it = next((x for x in b.get("items") or [] if x.get("status") == "running"), None)
            return dict(it) if it else None

    def start(self, batch_id: str) -> dict:
        """开始 / 继续。检查互斥位与置位必须同一次持锁内完成。"""
        self._ensure_loaded()
        kill_job = ""
        with self._lock:
            b = self._batch(batch_id)
            st = str(b.get("status") or "")

            if st in BATCH_ACTIVE:
                # 幂等返回：running/waiting 都不重复起线程（按 status 判，不按互斥位判）
                return self._summary(batch_id)
            if st == "done":
                raise BatchConflict("批次已结束（done），请新建批次")

            if self._active_batch_id and self._active_batch_id != batch_id:
                raise BatchBusy("已有批次在执行")

            # 整批取消后重新开始：取消的项排回队列，按「继续转写」语义重跑（不改互斥位）
            if st == "cancelled":
                # 原位恢复，不排到队尾：显示序号与调度顺序都接着前面的走
                self._requeue_items(b, lambda it: it.get("status") == "cancelled")
                self._cancel_requested.pop(batch_id, None)

            # 上一次被打断留下的 running 项：回队列从零跑
            cur = next((x for x in b.get("items") or [] if x.get("status") == "running"), None)
            if cur is not None:
                kill_job = str(cur.get("job_id") or "")
                self._requeue_items(b, lambda it: it.get("status") == "running")

            queued = [it for it in b.get("items") or [] if it.get("status") == "queued"]
            if not queued:
                # 没有可跑的项：直接收敛，不要停在 pending
                self._save(b)
                self._finish_batch(batch_id)
                return self._summary(batch_id)

            # 清标记与改状态同锁完成，且必须在起线程之前（§6.4、§8 第 3 条）
            self._skip_requested.pop(batch_id, None)
            self._cancel_requested.pop(batch_id, None)
            self._active_batch_id = batch_id
            b["status"] = "running"
            self._save(b)

        if kill_job:
            try:
                self.tsvc.cancel(kill_job)
            except Exception:  # noqa: BLE001
                logger.exception("重置被打断的任务失败：%s", kill_job)
        threading.Thread(target=self._run_loop, args=(batch_id,), daemon=True).start()
        return self._summary(batch_id)

    def _requeue_items(self, b: dict, match, to_tail: bool = False) -> None:
        """把命中的项排回队列，清掉上一轮的 job 痕迹。调用方负责持锁与落盘。

        to_tail 决定是否重排调度顺序：
        - 取消整批后继续、被打断的项恢复，都按原位排（to_tail=False）：
          剩余项原本排在已完成项之后，order 不动就是「接着前面的跑」。
          重排到队尾会让显示序号从 45 跳起来，看着像任务变多了。
        - 单条重试才排到队尾（to_tail=True）。
        显示序号 no 一律不动，它是创建时冻结的。
        """
        for it in b.get("items") or []:
            if not match(it):
                continue
            if to_tail:
                b["seq"] = int(b.get("seq") or 0) + 1
                it["order"] = b["seq"]
            it.update({
                "status": "queued",
                "job_id": "",
                "error": "",
                "cached": False,
                "started_at": None,
                "finished_at": None,
            })

    def skip(self, batch_id: str) -> dict:
        """跳过当前项：立刻停掉当前任务，直接跑下一项。"""
        self._ensure_loaded()
        job_id = ""
        idx = 0
        with self._lock:
            b = self._batch(batch_id)
            st = str(b.get("status") or "")
            if st not in ("running", "waiting"):
                return self._summary(batch_id)
            cur = next((x for x in b.get("items") or [] if x.get("status") == "running"), None)
            if cur is not None:
                job_id = str(cur.get("job_id") or "")
                idx = int(cur.get("idx") or 0)
                # 标记一律要写：_settle 只靠它区分「跳过」与「取消整批」。
                # 之前只在没拿到 job 时才写，有 job 的跳过被判成 failed（2026-12-27 实测）。
                self._skip_requested[batch_id] = idx
        if job_id:
            try:
                # 必须显式传 job_id：省略会回落 tsvc._current，误杀媒体页的任务
                self.tsvc.cancel(job_id)
            except Exception:  # noqa: BLE001
                logger.exception("跳过时取消失败：%s", job_id)
        return self._summary(batch_id)

    def cancel(self, batch_id: str) -> dict:
        """取消整批。写标记、落 cancelled、在跑与排队项全标 cancelled，再取消当前 job。"""
        self._ensure_loaded()
        job_id = ""
        with self._lock:
            b = self._batch(batch_id)
            if str(b.get("status") or "") in BATCH_TERMINAL:
                return self._summary(batch_id)
            self._cancel_requested[batch_id] = True
            now = time.time()
            # 先在原位取当前项的 job，再统一改状态，别改成 cancelled 之后回查
            cur = next((x for x in b.get("items") or [] if x.get("status") == "running"), None)
            job_id = str((cur or {}).get("job_id") or "")
            for it in b.get("items") or []:
                if it.get("status") in ("queued", "running"):
                    # running 项也要落 cancelled：否则重启后残留在 running，
                    # 主循环一进去就对着一个已死的 job 等终态
                    it["status"] = "cancelled"
                    it["finished_at"] = now
                    it["error"] = "批次已取消"
            b["status"] = "cancelled"
            self._save(b)
        if job_id:
            try:
                self.tsvc.cancel(job_id)
            except Exception:  # noqa: BLE001
                logger.exception("取消批次任务失败：%s", job_id)
        return self._summary(batch_id)

    def retry(self, batch_id: str, item_idx: int) -> dict:
        """重试某一条：状态回 queued 并排到队尾。"""
        self._ensure_loaded()
        need_start = False
        with self._lock:
            b = self._batch(batch_id)
            st = str(b.get("status") or "")
            if st == "cancelled":
                raise BatchConflict("批次已取消，不能重试单条，请新建批次")
            it = next((x for x in b.get("items") or []
                       if int(x.get("idx") or 0) == int(item_idx)), None)
            if it is None:
                raise BatchNotFound(f"批次内没有第 {item_idx} 项")
            cur_st = str(it.get("status") or "")
            if cur_st not in ITEM_RETRYABLE:
                raise BatchBadRequest(
                    f"第 {item_idx} 项当前是 {cur_st}，只能重试 failed / skipped / cancelled；"
                    f"已完成的项请新建批次")
            # 单条重试排到队尾：只改调度顺序 order，显示序号 no 保持创建时的值
            b["seq"] = int(b.get("seq") or 0) + 1
            it.update({
                "status": "queued",
                "order": b["seq"],
                "job_id": "",
                "error": "",
                "cached": False,
                "started_at": None,
                "finished_at": None,
                "duration": None,
            })
            if st in ("done", "partial"):
                # 收敛终态拉回 pending，让用户能再点开始（撞忙就停在 pending）
                b["status"] = "pending"
                need_start = True
            self._save(b)
        if need_start:
            try:
                self.start(batch_id)
            except BatchBusy:
                pass
        return self._summary(batch_id)

    def remove_item(self, batch_id: str, item_idx: int) -> dict:
        """从任务列表移除一条：转写时不再转写它，记录里也不留。

        正在跑的那条要真停掉，否则它会继续烧 GPU，转完的结果还没人收。
        """
        self._ensure_loaded()
        kill_job = ""
        with self._lock:
            b = self._batch(batch_id)
            it = next((x for x in b.get("items") or []
                       if int(x.get("idx") or 0) == int(item_idx)), None)
            if it is None:
                raise BatchNotFound(f"批次内没有第 {item_idx} 项")
            if it.get("status") == "running":
                kill_job = str(it.get("job_id") or "")
            b["items"] = [x for x in (b.get("items") or [])
                          if int(x.get("idx") or 0) != int(item_idx)]
            self._save(b)
        if kill_job:
            try:
                self.tsvc.cancel(kill_job)
            except Exception:  # noqa: BLE001
                logger.exception("移除正在转写的项时取消失败：%s", kill_job)
        return self._summary(batch_id)

    def delete(self, batch_id: str) -> dict:
        """删除批次记录。只删 batch.json，不删 job 与产物。"""
        self._ensure_loaded()
        with self._lock:
            b = self._batch(batch_id)
            if str(b.get("status") or "") in BATCH_ACTIVE:
                raise BatchConflict("批次正在执行，请先取消再删除")
            p = self._path(batch_id)
            try:
                if p.is_file():
                    p.unlink()
                # 目录空了就一起收掉，避免 data/batches 下攒一堆空壳目录
                folder = p.parent
                if folder.is_dir() and not any(folder.iterdir()):
                    folder.rmdir()
            except OSError as e:
                raise BatchBadRequest(f"删除失败：{e}") from e
            self._batches.pop(batch_id, None)
            # DELETE 不写任何标记，只清内存痕迹（§14.5 第 3 条）
            self._skip_requested.pop(batch_id, None)
            self._cancel_requested.pop(batch_id, None)
            self._current_job_id.pop(batch_id, None)
        return {"ok": True, "batch_id": batch_id, "deleted": True}

    # ── 主循环（§6.1）──

    def _run_loop(self, batch_id: str) -> None:
        try:
            while True:
                if self._is_cancelled(batch_id):
                    return

                item = self._next_queued(batch_id)
                if item is None:
                    self._finish_batch(batch_id)
                    return

                idx = int(item.get("idx") or 0)
                outcome, job_id, cached = self._submit_with_wait(batch_id, idx)

                if outcome is Submit.ABORT:
                    # 取消已由接口落盘，这里直接收线程
                    return
                if outcome is Submit.ITEM_FAILED:
                    continue

                if cached:
                    now = time.time()
                    self._mark(batch_id, idx, "done", job_id=job_id, cached=True,
                               started_at=now, finished_at=now)
                    self._backfill_duration(batch_id, idx, job_id)
                    continue

                self._mark(batch_id, idx, "running", job_id=job_id, started_at=time.time())
                with self._lock:
                    self._current_job_id[batch_id] = job_id

                status = self._wait_terminal(batch_id, job_id)
                error = self._error_of(job_id) if status == "failed" else ""
                self._settle(batch_id, idx, status, error)
                self._backfill_duration(batch_id, idx, job_id)
                with self._lock:
                    self._current_job_id.pop(batch_id, None)
                # 给旧线程的 finally（close_all）留窗口，任务边界才干净（§6.5）
                time.sleep(0.8)
        except BaseException as exc:  # noqa: BLE001
            self._abort_on_error(batch_id, exc)
            raise
        finally:
            with self._lock:
                if self._active_batch_id == batch_id:
                    self._active_batch_id = None
                self._current_job_id.pop(batch_id, None)

    def _options_obj(self, batch_id: str) -> TranscribeOptions:
        with self._lock:
            o = dict(self._batch(batch_id).get("options") or {})
        return TranscribeOptions(
            language=str(o.get("language") or "auto"),
            translate=bool(o.get("translate")),
            model_id=str(o.get("model_id") or ""),
            initial_prompt=str(o.get("initial_prompt") or ""),
            vad=bool(o.get("vad")),
            audio_stream_index=int(o.get("audio_stream_index") or 0),
            beam_size=int(-1 if o.get("beam_size") is None else o.get("beam_size")),
            temperature=float(o.get("temperature") or 0.0),
            keep_audio=bool(o.get("keep_audio")),
            align=bool(o.get("align")),
            domain=str(o.get("domain") or ""),
        )

    @staticmethod
    def _job_kind(item: dict) -> JobKind:
        """batch.json 里 kind 是字符串，start() 收的是 JobKind。

        直接传字符串不会当场报错：Job.to_dict() 里 self.kind.value 抛 AttributeError，
        被 JobStore._save() 的兜底吞掉，表现是任务照跑、job.json 静默不落盘（§6.2）。
        """
        return JobKind.VIDEO if str(item.get("kind") or "") == "video" else JobKind.AUDIO

    def _submit_with_wait(self, batch_id: str, idx: int) -> tuple[Submit, str, bool]:
        while True:
            if self._is_cancelled(batch_id):
                return Submit.ABORT, "", False
            with self._lock:
                b = self._batch(batch_id)
                item = next((x for x in b.get("items") or []
                             if int(x.get("idx") or 0) == int(idx)), None)
                item = dict(item) if item else None
            if item is None:
                return Submit.ITEM_FAILED, "", False
            try:
                job_id, cached = self.tsvc.start(
                    str(item.get("source_path") or ""),
                    self._options_obj(batch_id),
                    kind=self._job_kind(item),
                    reuse_cache=bool(self._batches[batch_id].get("reuse_cache", True)),
                )
            except RuntimeError:
                # 只可能是「已有转写任务进行中」，保持 queued 等引擎空出来
                if self._get_status(batch_id) != "waiting":
                    self._set_status(batch_id, "waiting")
                time.sleep(2.0)
                continue
            except ValueError as e:
                # 只可能是「未提供音频文件」，不进等待循环
                self._mark(batch_id, idx, "failed", error=str(e), finished_at=time.time())
                return Submit.ITEM_FAILED, "", False
            if self._get_status(batch_id) == "waiting":
                # 退等待态，否则一直挂 waiting，互斥检查与前端停表条件都读它
                self._set_status(batch_id, "running")
            return Submit.SUCCESS, job_id, cached

    def _wait_terminal(self, batch_id: str, job_id: str) -> str:
        """每 1 秒读一次快照，只在终态或取消时返回归一化字符串。"""
        while True:
            if self._is_cancelled(batch_id):
                return "cancelled"
            try:
                snap = self.tsvc.snapshot(job_id) or {}
            except Exception:  # noqa: BLE001
                logger.exception("等终态时读快照失败：%s", job_id)
                return "failed"
            # idle 出口：任务从内存消失时 snapshot 返回 _empty_snapshot，
            # 永远等不到终态，消费线程会原地转到重启（§14.6 第 3 条）
            if not snap.get("job_id") or str(snap.get("status") or "") == "idle":
                return "failed"
            st = str(snap.get("status") or "")
            if st == "done":
                return "done"
            if st == "error":          # JobStatus.FAILED 的值是 error，不是 failed
                return "failed"
            if st == "cancelled":
                return "cancelled"
            time.sleep(1.0)

    def _error_of(self, job_id: str) -> str:
        try:
            snap = self.tsvc.snapshot(job_id) or {}
        except Exception:  # noqa: BLE001
            return "转写失败"
        if not snap.get("job_id") or str(snap.get("status") or "") == "idle":
            return "任务记录不存在"
        if str(snap.get("status") or "") == "cancelled":
            return "任务被外部取消"
        return str(snap.get("error") or "") or "转写失败"

    def _settle(self, batch_id: str, idx: int, status: str, error: str = "") -> None:
        """只写盘、置 error、更新 finished_at，不读 snapshot。"""
        now = time.time()
        if status == "cancelled":
            # 跳过与取消整批在 job 侧痕迹相同，只能靠批次自己的标记区分（§6.3）
            with self._lock:
                whole = bool(self._cancel_requested.get(batch_id))
                skip_idx = self._skip_requested.get(batch_id)
            if whole:
                self._mark(batch_id, idx, "cancelled", finished_at=now, error="批次已取消")
                return
            if skip_idx is not None and int(skip_idx) == int(idx):
                with self._lock:
                    self._skip_requested.pop(batch_id, None)
                self._mark(batch_id, idx, "skipped", finished_at=now)
                return
            # 两处标记都没有：用户在媒体转写页手动取消了这个 job
            self._mark(batch_id, idx, "failed", finished_at=now,
                       error=error or "任务被外部取消")
            return
        if status == "failed":
            self._mark(batch_id, idx, "failed", finished_at=now, error=error or "转写失败")
            return
        self._mark(batch_id, idx, "done", finished_at=now)

    def _backfill_duration(self, batch_id: str, idx: int, job_id: str) -> None:
        """终态之后回写 duration，取不到保持 null。"""
        try:
            snap = self.tsvc.snapshot(job_id) or {}
            d = snap.get("duration")
            if d is None:
                return
            d = float(d)
            if d <= 0:
                return
            self._patch(batch_id, idx, duration=d)
        except Exception:  # noqa: BLE001
            logger.exception("回写耗时失败：%s", job_id)

    def _finish_batch(self, batch_id: str) -> None:
        """队列空了收敛：有 failed 就是 partial，否则 done。skipped/cached 不算失败。"""
        with self._lock:
            if self._is_cancelled(batch_id):
                return
            b = self._batch(batch_id)
            failed = sum(1 for it in b.get("items") or [] if it.get("status") == "failed")
            self._set_status(batch_id, "partial" if failed else "done")

    def _abort_on_error(self, batch_id: str, exc: BaseException) -> None:
        """异常出口：当前项标 failed，队列不动，批次收敛成 partial。"""
        msg = f"{type(exc).__name__}: {str(exc) or '异常'}"[:200]
        try:
            cur = self._running_item(batch_id)
            if cur is not None:
                self._mark(batch_id, int(cur.get("idx") or 0), "failed",
                           finished_at=time.time(), error=msg)
            self._finish_batch(batch_id)
        except Exception:  # noqa: BLE001
            logger.exception("批次异常收敛失败：%s", batch_id)

    # ── 重启恢复（§11）──

    def _recover(self, batch: dict) -> None:
        changed = False
        now = time.time()
        for it in batch.get("items") or []:
            if str(it.get("status") or "") not in ("running", "waiting"):
                continue
            # 不分批次状态，凡 running/waiting 项一律查账收敛（§14.7 第 7 条）
            jid = str(it.get("job_id") or "")
            if not jid:
                it.update({"status": "failed", "error": "提交阶段被重启打断",
                           "finished_at": now})
                changed = True
                continue
            try:
                snap = self.tsvc.snapshot(jid) or {}
            except Exception:  # noqa: BLE001
                logger.exception("恢复查账失败：%s", jid)
                it.update({"status": "failed", "error": "应用重启中断", "finished_at": now})
                changed = True
                continue
            st = str(snap.get("status") or "")
            if not snap.get("job_id") or st == "idle":
                it.update({"status": "failed", "error": "任务记录不存在",
                           "finished_at": now})
            elif st == "done":
                it.update({"status": "done",
                           "finished_at": snap.get("finished_at") or now})
                d = snap.get("duration")
                if d:
                    try:
                        it["duration"] = float(d)
                    except (TypeError, ValueError):
                        pass
            else:
                it.update({"status": "failed", "error": "应用重启中断",
                           "finished_at": now})
            changed = True
        if str(batch.get("status") or "") in BATCH_ACTIVE:
            batch["status"] = "interrupted"
            changed = True
        if changed:
            self._save(batch)


# ── 进程内单例 ──
_service: Optional[BatchService] = None
_service_lock = threading.Lock()


def get_batch_service() -> BatchService:
    global _service
    if _service is None:
        with _service_lock:
            if _service is None:
                _service = BatchService()
    return _service