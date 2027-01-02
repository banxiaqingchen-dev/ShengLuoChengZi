"""面试素材服务：命中定位 → 窗口抽取 → 成篇落盘 → 素材库沉淀。

分层：core/interview_locator 做纯本地定位与窗口合并，core/interview_prompt
拼提示词/解析/归并/成篇，infra/llm_client 发请求，本层负责状态、队列、落盘与库合并。

三条产品约束落在这里：
1. 零命中不生成任何文件（`hits` 只做预览，`start` 直接抛 empty）；
2. 送模型的 pid 必须在窗口集合内，越窗条目丢弃并计数；
3. 单任务一次产出 md + docx + json，另把条目合并进跨任务的 `data/interview/`。

状态写成 `interview_state.json`，进程重启后 running/queued 统一转「被中断」，
与笔记、精校同一套做法。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Iterable, Optional

from app.core import interview_locator as IL
from app.core import interview_prompt as IP
from app.core import naming as NMG
from app.core.policy_soft import soft_chat_tolerant
from app.infra import paths
from app.infra import prompt_store as PS
from app.infra.docx_writer import write_docx_text
from app.infra.job_store import JobStore, get_job_store
from app.infra.config_store import get_config
from app.infra.llm_client import LLMClient, LLMConfigError

__all__ = ["InterviewService", "InterviewError", "InterviewBusy", "get_interview_service"]

log = logging.getLogger(__name__)

PREFIX = "面试材料 "
HITS_FILE = "interview_hits.json"
STATE_FILE = "interview_state.json"
LIB_DIRNAME = "interview"
LIB_MD = "面试素材库.md"
LIB_DOCX = "面试素材库.docx"
LIB_INDEX = "index.json"

DEFAULT_TIMEOUT = 300.0
DEFAULT_RETRIES = 2
BATCH_RETRIES = 2
STATE_SAVE_INTERVAL = 1.0

STATE_FIELDS = ("status", "percent", "step", "error", "source",
                "hit_count", "window_count", "coverage", "chars",
                "tips", "materials", "questions", "terms", "rejected",
                "elapsed", "model", "started_at", "finished_at",
                "tokens", "tokens_estimated", "calls",
                "orig_chars", "polished_chars", "material_chars")

LIBRARY_KINDS = {"tip": "技巧", "material": "素材"}


class InterviewError(Exception):
    def __init__(self, message: str, kind: str = "error") -> None:
        super().__init__(message)
        self.message = message
        self.kind = kind


class InterviewBusy(InterviewError):
    def __init__(self, message: str = "该任务正在提炼面试素材，请等待完成") -> None:
        super().__init__(message, "busy")


def _int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _now() -> float:
    return round(time.time(), 3)


def _stem_of(name: str, limit: int = 80) -> str:
    base = os.path.basename(str(name or "").strip()) or "未命名"
    stem, _ = os.path.splitext(base)
    stem = stem or base
    return stem[:limit]


class InterviewService:
    """进程内单例：状态、队列、取消标记都在内存，落盘只存轻量快照。"""

    def __init__(self, store: Optional[JobStore] = None) -> None:
        self._store = store or get_job_store()
        self._state: dict[str, dict] = {}
        self._preview: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._queue: list[str] = []
        self._pending: dict[str, dict] = {}
        self._worker: Optional[threading.Thread] = None
        self._cancel: dict[str, threading.Event] = {}
        self._last_save: dict[str, float] = {}

    # ── 任务与配置 ───────────────────────────────────────
    def _job(self, job_id: str):
        # 只读引用：提炼结果写产物文件，不回写 Job
        job = self._store.peek(job_id)
        if not job:
            raise InterviewError(f"任务不存在：{job_id}", "not_found")
        return job

    def _cfg_file(self) -> Path:
        return paths.config_dir() / "interview.json"

    def _kw_file(self) -> Path:
        return paths.config_dir() / "interview_keywords.json"

    def _llm_file(self) -> Path:
        return paths.config_dir() / "llm.json"

    def _read_json(self, path: Path) -> dict:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _write_json(self, path: Path, data: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    def _read_key(self) -> str:
        """Key 优先级：面试专用 → 共用 llm.json。首次使用直接继承，用户不用再填一遍。"""
        own = str(self._read_json(self._cfg_file()).get("api_key") or "").strip()
        if own:
            return own
        return str(self._read_json(self._llm_file()).get("api_key") or "").strip()

    def config(self) -> dict:
        own = self._read_json(self._cfg_file())
        shared = self._read_json(self._llm_file())
        cfg = get_config()
        key = self._read_key()
        # 三级继承：interview.json → config/llm.json → ConfigStore 的 note 段（与精校同一套）
        base_url = str(own.get("base_url") or shared.get("base_url")
                       or cfg.get("note.base_url", "") or "").strip()
        model = str(own.get("model") or shared.get("model")
                    or cfg.get("note.model", "") or "").strip()
        inherited = not str(own.get("base_url") or "").strip()
        retries = own.get("max_retries")
        if retries is None:
            retries = cfg.get("note.max_retries", DEFAULT_RETRIES)
        return {
            "base_url": base_url,
            "model": model,
            "api_key_configured": bool(key),
            "api_key_masked": ("*" * 8 + key[-4:]) if len(key) > 4 else ("*" * len(key)),
            "timeout": float(own.get("timeout") or cfg.get("note.timeout", DEFAULT_TIMEOUT)
                             or DEFAULT_TIMEOUT),
            "max_retries": int(retries),
            "inherited": inherited,
            "shared_model": str(shared.get("model") or "").strip(),
            "path": str(self._cfg_file()),
        }

    def save_config(self, base_url: str = "", model: str = "",
                    api_key: str = "", clear_key: bool = False,
                    timeout: Optional[float] = None,
                    max_retries: Optional[int] = None) -> dict:
        data = self._read_json(self._cfg_file())
        if base_url:
            data["base_url"] = str(base_url).strip()
        if model:
            data["model"] = str(model).strip()
        if api_key:
            data["api_key"] = str(api_key).strip()
        if clear_key:
            data.pop("api_key", None)
        if timeout is not None:
            data["timeout"] = float(timeout)
        if max_retries is not None:
            data["max_retries"] = max(0, int(max_retries))
        self._write_json(self._cfg_file(), data)
        return self.config()

    def keywords(self) -> dict:
        """词表读 `config/interview_keywords.json`；文件不存在时落一份默认值。"""
        data = self._read_json(self._kw_file())
        if not data or "core" not in data:
            data = {key: list(value) for key, value in IL.DEFAULT_KEYWORDS.items()}
            data.update({"enable_related": True, "before": 5, "after": 5})
            try:
                self._write_json(self._kw_file(), data)
            except OSError:      # 配置目录只读也不该挡住扫描
                log.warning("面试词表写入失败，使用默认值: %s", self._kw_file())
        out = {key: list(data.get(key) or IL.DEFAULT_KEYWORDS.get(key) or [])
               for key in ("core", "related", "noise")}
        out["enable_related"] = bool(data.get("enable_related", True))
        out["before"] = max(1, min(IL.WINDOW_SCAN_MAX, _int(data.get("before"), 5)))
        out["after"] = max(1, min(IL.WINDOW_SCAN_MAX, _int(data.get("after"), 5)))
        out["path"] = str(self._kw_file())
        return out

    def save_keywords(self, payload: dict) -> dict:
        data = self.keywords()
        for key in ("core", "related", "noise"):
            if isinstance(payload.get(key), list):
                data[key] = [str(x).strip() for x in payload[key] if str(x).strip()]
        if "enable_related" in payload:
            data["enable_related"] = bool(payload.get("enable_related"))
        if payload.get("before") is not None:
            data["before"] = max(1, min(IL.WINDOW_SCAN_MAX, _int(payload.get("before"), 5)))
        if payload.get("after") is not None:
            data["after"] = max(1, min(IL.WINDOW_SCAN_MAX, _int(payload.get("after"), 5)))
        data.pop("path", None)
        self._write_json(self._kw_file(), data)
        return self.keywords()

    def _client(self, overrides: Optional[dict] = None) -> LLMClient:
        ov = overrides or {}
        cfg = self.config()
        base_url = str(ov.get("base_url") or cfg.get("base_url") or "")
        model = str(ov.get("model") or cfg.get("model") or "")
        api_key = str(ov.get("api_key") or self._read_key() or "")
        timeout = float(ov.get("timeout") or cfg.get("timeout") or DEFAULT_TIMEOUT)
        retries = int(ov.get("max_retries") if ov.get("max_retries") is not None
                      else cfg.get("max_retries", DEFAULT_RETRIES))
        if not api_key:
            raise InterviewError("未配置 API Key，请先在「面试素材」卡片里填写（可继承 Key 笔记的配置）",
                                 "config")
        try:
            return LLMClient(base_url=base_url, model=model, api_key=api_key,
                             timeout=timeout, max_retries=max(0, retries))
        except LLMConfigError as e:
            raise InterviewError(e.message, "config") from e

    def _model_name(self, overrides: Optional[dict] = None) -> str:
        ov = overrides or {}
        return str(ov.get("model") or self.config().get("model") or "")

    # ── 段落读取 ─────────────────────────────────────────
    def _seg_rows(self, job_id: str, source: str = "original") -> tuple[list[dict], list[tuple[float, float]]]:
        """取段落文本；source=polished 时用精校版正文，时间轴仍取原转写。

        精校不改段序与时间戳，所以 pid 一一对应，直接用 after 替换 text 即可。
        """
        job = self._job(job_id)
        segs = getattr(job, "segments", None) or []
        rows: list[dict] = []
        times: list[tuple[float, float]] = []
        for i, seg in enumerate(segs):
            start, end, text = IL.seg_fields(seg)
            rows.append({"pid": i + 1, "start": start, "end": end, "text": text})
            times.append((start, end))
        if not rows:
            raise InterviewError("该任务没有可用的转写段落", "empty")

        if str(source or "").strip().lower() == "polished":
            polished = self._polished_texts(job_id)
            if not polished:
                raise InterviewError("该任务还没有精校版，请先用原转写或先跑一次文本精校", "empty")
            for row in rows:
                if row["pid"] in polished:
                    row["text"] = polished[row["pid"]]
        return rows, times

    def _polished_texts(self, job_id: str) -> dict[int, str]:
        try:
            from app.services.polish_service import get_polish_service
            svc = get_polish_service()
        except Exception:      # noqa: BLE001 精校服务不可用就退回原转写
            log.warning("精校服务不可用，面试按原转写处理: %s", job_id)
            return {}
        # 一次取全量。原来按 1000 段翻页：每页都重新解析整份精校报告（1~2 MB），
        # 还逐行算句子 diff，五千段要翻四页，进页面白等一百多毫秒。
        try:
            return svc.after_texts(job_id)
        except Exception:      # noqa: BLE001
            log.warning("精校正文读取失败，面试按原转写处理: %s", job_id)
            return {}

    def _text_chars(self, job_id: str) -> tuple[int, int]:
        """整篇转写原文与精校文本各多少字，卡片上分开显示。"""
        try:
            rows, _times = self._seg_rows(job_id, "original")
            orig = sum(len(str(row.get("text") or "")) for row in rows)
        except InterviewError:
            orig = 0
        polished = self._polished_texts(job_id) or {}
        after = sum(len(str(text or "")) for text in polished.values()) if polished else 0
        return orig, after

    # ── 命中预览 ─────────────────────────────────────────
    def scan(self, job_id: str, source: str = "original", before: Optional[int] = None,
             after: Optional[int] = None, extra: Optional[Iterable[str]] = None,
             force_full: bool = False, enable_related: Optional[bool] = None) -> dict:
        """只做本地扫描，不调模型；结果缓存一份供 extract 复用。"""
        kw = self.keywords()
        rows, times = self._seg_rows(job_id, source)
        scan_result = IL.scan(
            rows,
            keywords={"core": kw["core"], "related": kw["related"], "noise": kw["noise"]},
            before=kw["before"] if before is None else before,
            after=kw["after"] if after is None else after,
            extra=extra,
            enable_related=kw["enable_related"] if enable_related is None else enable_related,
            force_full=force_full,
        )
        scan_result["stats"]["source"] = "polished" if str(source).lower() == "polished" else "original"
        scan_result["job_id"] = job_id
        scan_result["segments"] = [{"pid": row["pid"], "time": IL.format_time(times[i][0])}
                                   for i, row in enumerate(rows)]
        with self._lock:
            self._preview[job_id] = scan_result
        return scan_result

    # ── 状态持久化 ───────────────────────────────────────
    def _dir(self, job_id: str) -> Path:
        """任务目录（放命中表与状态）。产物不放这里。"""
        return paths.job_output_dir(job_id)

    def _media_name(self, job_id: str) -> str:
        """媒体名：与 KEY 笔记同一套规则，取源文件名去扩展名。"""
        try:
            job = self._job(job_id)
        except Exception:  # noqa: BLE001 任务已被清理时退回 job_id 兜底
            return job_id
        return NMG.media_name(str(getattr(job, "source_path", "") or ""), job_id)

    def _out_dir(self, job_id: str) -> Path:
        """面试材料目录：data/interview/<媒体名>/<job_id>/，一个任务一个子目录。

        媒体名只做外层归拢；份数、删除、卡片回显全部限定在本任务目录里，
        同一份媒体被多个任务用过也不会互相串。
        """
        return paths.interview_job_dir(self._media_name(job_id), job_id)

    def _state_path(self, job_id: str) -> Path:
        return self._dir(job_id) / STATE_FILE

    def _snapshot(self, job_id: str) -> dict:
        st = self._state.get(job_id) or {}
        return {key: st.get(key) for key in STATE_FIELDS if key in st}

    def _persist(self, job_id: str, force: bool = False) -> None:
        now = time.time()
        if not force and now - self._last_save.get(job_id, 0.0) < STATE_SAVE_INTERVAL:
            return
        self._last_save[job_id] = now
        try:
            self._write_json(self._state_path(job_id), self._snapshot(job_id))
        except OSError:
            log.warning("面试状态落盘失败: %s", job_id)

    def _restore(self, job_id: str) -> dict:
        data = self._read_json(self._state_path(job_id))
        if not data:
            return {}
        if data.get("status") in ("running", "queued"):
            data["status"] = "error"
            data["error"] = "上次提炼被中断（服务重启），请重新提炼"
            data["step"] = ""
        return data

    def _progress(self, job_id: str, percent: float, step: str = "") -> None:
        with self._lock:
            st = self._state.setdefault(job_id, {})
            st["percent"] = round(max(0.0, min(100.0, float(percent))), 1)
            if step:
                st["step"] = step
        self._persist(job_id)

    # ── 队列 ─────────────────────────────────────────────
    def _ensure_worker(self) -> None:
        with self._lock:
            if self._worker and self._worker.is_alive():
                return
            self._worker = threading.Thread(target=self._drain, name="interview-worker",
                                            daemon=True)
            self._worker.start()

    def _drain(self) -> None:
        while True:
            with self._lock:
                if not self._queue:
                    self._worker = None
                    return
                job_id = self._queue.pop(0)
                payload = self._pending.pop(job_id, {})
            try:
                self._run(job_id, payload)
            except Exception as e:      # noqa: BLE001 兜底，别让线程带着异常死掉
                log.exception("面试提炼失败: %s", job_id)
                with self._lock:
                    st = self._state.setdefault(job_id, {})
                    st.update({"status": "error", "error": str(e)[:300], "step": ""})
                self._persist(job_id, force=True)

    def _queue_position(self, job_id: str) -> int:
        with self._lock:
            if job_id in self._queue:
                return self._queue.index(job_id) + 1
        return 0

    def start(self, job_id: str, payload: Optional[dict] = None) -> dict:
        """校验 + 入队，立即返回。零命中这里就拦下，不产生任何文件。"""
        payload = dict(payload or {})
        job = self._job(job_id)
        with self._lock:
            st = self._state.get(job_id) or {}
            if st.get("status") in ("running", "queued") or job_id in self._queue:
                raise InterviewBusy()
        source = str(payload.get("source") or "original")
        extra = payload.get("extra_keywords") or []
        if isinstance(extra, str):
            extra = [x for x in extra.replace("，", ",").split(",") if x.strip()]
        fired = self.scan(job_id, source=source,
                          before=payload.get("before"), after=payload.get("after"),
                          extra=extra, force_full=bool(payload.get("force_full")),
                          enable_related=payload.get("enable_related"))
        stats = fired["stats"]
        windows = fired["windows"]
        orig_chars, polished_chars = self._text_chars(job_id)
        if not windows:
            raise InterviewError("本篇没有检测到面试相关表述。可以换词表再扫，"
                                 "或勾选「强制全篇」再提炼（成本更高、结果可能不聚焦）", "empty")
        client = self._client(payload)      # 先校验配置，避免排到队里才发现没 Key
        batches = IL.plan_batches(windows)
        with self._lock:
            prev = self._state.get(job_id) or {}
            prev = ({k: v for k, v in prev.items() if k != "prev"}
                    if prev.get("status") == "done" and prev.get("files") else None)
            self._state[job_id] = {
                "status": "queued", "percent": 0.0, "step": "排队中", "error": "",
                "source": stats.get("source") or "original",
                "hit_count": stats["hit_count"], "window_count": stats["window_count"],
                "coverage": stats["coverage"], "chars": stats["chars"],
                "tips": 0, "materials": 0, "questions": 0, "terms": 0, "rejected": 0,
                "elapsed": 0.0, "model": self._model_name(payload),
                "started_at": _now(), "finished_at": 0.0,
                "tokens": 0, "tokens_estimated": False, "calls": 0,
                "orig_chars": orig_chars, "polished_chars": polished_chars,
                "material_chars": 0,
                "prev": prev,
            }
            self._pending[job_id] = {
                "payload": payload, "scan": fired, "batches": batches,
                "source_name": _stem_of(getattr(job, "source_path", "") or job_id),
            }
            self._cancel[job_id] = threading.Event()
            self._queue.append(job_id)
            position = self._queue.index(job_id) + 1
        self._persist(job_id, force=True)
        self._ensure_worker()
        return {"ok": True, "started": True, "job_id": job_id, "queued": position > 1,
                "position": position, "hit_count": stats["hit_count"],
                "window_count": stats["window_count"], "coverage": stats["coverage"],
                "chars": stats["chars"], "batches": len(batches)}

    def cancel(self, job_id: str) -> dict:
        canceled = False
        with self._lock:
            ev = self._cancel.get(job_id)
            if ev:
                ev.set()
                canceled = True
            if job_id in self._queue:
                self._queue.remove(job_id)
                self._pending.pop(job_id, None)
                canceled = True
                self._state[job_id] = dict(self._state.get(job_id) or {})
                self._state[job_id].update({"status": "idle", "percent": 0.0,
                                            "step": "", "error": ""})
        if canceled:
            self._persist(job_id, force=True)
        return {"ok": True, "canceled": canceled}

    # ── 主流程 ───────────────────────────────────────────
    def _run(self, job_id: str, pending: dict) -> None:
        params = PS.load_params("interview")
        sys_prompt = IP.build_system(params)
        payload = pending.get("payload") or {}
        fired = pending.get("scan") or {}
        batches = pending.get("batches") or []
        event = self._cancel.get(job_id) or threading.Event()
        client = self._client(payload)
        model = self._model_name(payload)
        with self._lock:
            st = self._state.setdefault(job_id, {})
            st.update({"status": "running", "percent": 0.0, "step": "准备片段",
                       "error": "", "model": model, "started_at": _now()})
        self._persist(job_id, force=True)
        began = time.time()

        blocks: list[dict] = []
        rejected = 0
        total = max(1, len(batches))
        for i, batch in enumerate(batches, start=1):
            if event.is_set():
                self._settle_cancel(job_id)
                self._persist(job_id, force=True)
                return
            self._progress(job_id, (i - 1) * 100.0 / total,
                           f"抽取第 {i}/{total} 批（{batch.get('chars', 0)} 字）")
            block = self._extract_batch(client, batch, event, sys_prompt)
            if block is None:
                self._settle_cancel(job_id)
                self._persist(job_id, force=True)
                return
            data, drop = block
            rejected += drop
            blocks.append(data)

        merged = IP.merge_blocks(blocks)
        elapsed = round(time.time() - began, 1)
        stats = fired.get("stats") or {}
        usage = client.usage()
        orig_chars, polished_chars = self._text_chars(job_id)
        meta = {
            "job_id": job_id,
            "source_name": pending.get("source_name") or job_id,
            "model": model,
            "stats": stats,
            "windows": fired.get("windows") or [],
            "rejected": rejected,
            "tokens": int(usage.get("total_tokens") or 0),
            "tokens_estimated": int(usage.get("estimated") or 0) > 0,
            "calls": int(usage.get("calls") or 0),
            "orig_chars": orig_chars,
            "polished_chars": polished_chars,
        }
        try:
            # 素材正文就是落盘那份 Markdown，先按同一套拼装算字数
            meta["material_chars"] = len(IP.build_markdown(merged, meta))
        except Exception:  # noqa: BLE001 字数算不出来不影响落盘
            meta["material_chars"] = 0
        try:
            files, merged_lib = self._write(pending, merged, meta)
        except OSError as e:
            with self._lock:
                self._state[job_id].update({"status": "error", "error": f"写入失败：{e}",
                                            "step": ""})
            self._persist(job_id, force=True)
            return

        with self._lock:
            st = self._state.setdefault(job_id, {})
            st.update({
                "status": "done", "percent": 100.0, "step": "完成", "error": "",
                "tips": len(merged.get("interview_tips") or []),
                "materials": len(merged.get("usable_material") or []),
                "questions": len(merged.get("likely_questions") or []),
                "terms": len(merged.get("terms") or []),
                "rejected": rejected, "elapsed": elapsed, "model": model,
                "tokens": meta.get("tokens") or 0,
                "tokens_estimated": bool(meta.get("tokens_estimated")),
                "calls": meta.get("calls") or 0,
                "orig_chars": meta.get("orig_chars") or 0,
                "polished_chars": meta.get("polished_chars") or 0,
                "material_chars": meta.get("material_chars") or 0,
                "finished_at": _now(), "files": files, "library_entries": merged_lib,
            })
        self._persist(job_id, force=True)

    def _settle_cancel(self, job_id: str) -> None:
        """中断收尾：有上次成品就回填并标注，没成品退回空闲态；两种情况都不覆盖原文件。"""
        with self._lock:
            st = self._state.setdefault(job_id, {})
            prev = st.pop("prev", None) or {}
            if prev.get("files"):
                st.update(prev)
            if st.get("files"):
                st.update({"status": "done", "percent": 100.0,
                           "step": "已中断，保留上次结果", "error": ""})
            else:
                st.update({"status": "idle", "percent": 0.0, "step": "", "error": ""})

    def _extract_batch(self, client: LLMClient, batch: dict,
                       event: threading.Event, sys_prompt: str) -> Optional[tuple[dict, int]]:
        """单批抽取：整批失败按 PID 补一轮，仍失败就跳过这一批（不中断整篇）。"""
        user = IP.build_extract_user(batch.get("units") or [])
        allowed = set(batch.get("pids") or [])
        last_err = ""
        for attempt in range(BATCH_RETRIES + 1):
            if event.is_set():
                return None
            messages = [{"role": "system", "content": sys_prompt},
                        {"role": "user", "content": user}]
            if attempt:
                user = user + "\n\n" + IP.build_retry_user(sorted(allowed)[:40], last_err)
                messages[1]["content"] = user
            try:
                # 内容和笔记同一条链路：被内容策略拦住就剔掉命中行重发，
                # 剔到只剩底线仍不过才放弃这一批，不让一个词吃掉整批素材。
                raw, drops, ok = soft_chat_tolerant(
                    lambda msgs: client.chat(msgs, temperature=0.2),
                    messages,
                    tag=f"面试抽取 {batch.get('pids') or ''}",
                    probe=lambda msgs: client.chat(msgs, temperature=0.2, max_tokens=16))
                if drops:
                    log.warning("面试抽取已剔除 %d 行后继续：pid %s", len(drops),
                                batch.get("pids") or "")
                if not ok:
                    last_err = "内容策略拦截，剔除后仍无法生成"
                    log.warning("面试抽取第 %s 次被拦且剔无可剔", attempt + 1)
                    break
            except Exception as e:      # noqa: BLE001 单批失败不拖垮整篇
                last_err = str(getattr(e, "message", e))[:120]
                log.warning("面试抽取请求失败（第 %s 次）: %s", attempt + 1, last_err)
                continue
            try:
                data = IP.parse_extract(raw)
            except ValueError as e:
                last_err = str(e)[:120]
                log.warning("面试抽取解析失败（第 %s 次）: %s", attempt + 1, last_err)
                continue
            data, rejected = IP.prune(data, allowed)
            # 请求在途中点了「中断」：这一批结果直接丢弃，交给 _run 退回空闲态，不落盘
            if event.is_set():
                return None
            return data, rejected
        log.error("面试片段整批放弃：pid %s-%s",
                  batch.get("pids")[0] if batch.get("pids") else 0,
                  batch.get("pids")[-1] if batch.get("pids") else 0)
        return {"interview_tips": [], "usable_material": [],
                "likely_questions": [], "terms": []}, 0

    # ── 落盘 ─────────────────────────────────────────────
    def _files_of(self, job_id: str) -> list[dict]:
        """本任务的面试材料文件：data/interview/<媒体名>/<job_id>/ + 旧任务目录（兼容）。"""
        files: list[dict] = []
        seen: set[str] = set()
        for out in (self._out_dir(job_id), self._dir(job_id)):
            if not out.is_dir():
                continue
            try:
                paths_ = sorted(out.iterdir())
            except OSError:
                continue
            for path in paths_:
                if not path.is_file() or not path.name.startswith(PREFIX):
                    continue
                if str(path) in seen:
                    continue
                seen.add(str(path))
                suffix = path.suffix.lower().lstrip(".")
                if suffix not in ("md", "docx", "json"):
                    continue  # .bak_* 之类历史备份不算本次产物
                kind = {"md": "markdown", "docx": "docx", "json": "json"}[suffix]
                files.append({"kind": kind, "name": path.name, "path": str(path)})
        files.sort(key=lambda item: item["path"])
        return files

    @staticmethod
    def _transcript_file(job) -> str:
        """转写稿路径：优先取 job.artifacts 里的成品文件。"""
        arts = getattr(job, "artifacts", None) or {}
        if isinstance(arts, dict):
            for key in ("json", "txt", "srt", "vtt"):
                value = arts.get(key)
                if isinstance(value, (list, tuple)) and value:
                    return str(value[0])
                if isinstance(value, str) and value:
                    return value
        return ""

    def _source_note(self, meta: dict, job_id: str, created: str) -> str:
        """正文开头的素材来源标记，规则与 KEY 笔记一致。"""
        text = "精校版文本" if str(meta.get("source") or "") == "polished" else "原始转写文本"
        try:
            source = self._transcript_file(self._job(job_id))
        except Exception:  # noqa: BLE001 任务已被清理时退回媒体名
            source = ""
        if not source:
            source = self._media_name(job_id)
        return NMG.source_mark("素材来源", str(meta.get("model") or ""),
                               f"{source}（{text}）", created)

    @staticmethod
    def _mtime(path: Path) -> float:
        """文件修改时间，读不到就当 0，用于在多版本里挑最新一份。"""
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    def _versions(self, job_id: str) -> list[Path]:
        """该媒体各版本面试材料的 md 路径，按修改时间升序，末位即最新一份。

        新媒体目录优先，旧任务目录里的历史材料一并纳入：不合并的话，
        老任务卡片显示 0 份，点删除也定位不到那些文件。
        """
        files: list[Path] = []
        seen: set[str] = set()
        for out in (self._out_dir(job_id), self._dir(job_id)):
            if not out.is_dir():
                continue
            try:
                found = [p for p in out.iterdir()
                         if p.is_file() and p.name.startswith(PREFIX)
                         and p.suffix.lower() == ".md"]
            except OSError:
                continue
            for path in found:
                if str(path) in seen:
                    continue
                seen.add(str(path))
                files.append(path)

        def key(path: Path) -> tuple:
            try:
                return (path.stat().st_mtime, path.name)
            except OSError:
                return (0.0, path.name)

        return sorted(files, key=key)

    def _library_dir(self) -> Path:
        return paths.data_dir() / LIB_DIRNAME

    def _write(self, pending: dict, result: dict, meta: dict) -> tuple[list[dict], int]:
        """落盘一份新面试材料：命名规则与 KEY 笔记一致，重新生成不覆盖旧的一份。"""
        job_id = meta["job_id"]
        out_dir = self._out_dir(job_id)
        out_dir.mkdir(parents=True, exist_ok=True)
        now = time.time()
        created = NMG.created_text(now)
        markdown = NMG.insert_mark(
            IP.build_markdown(result, meta),
            self._source_note(meta, job_id, created))
        name = str(meta.get("source_name") or self._media_name(job_id))
        stem = NMG.unique_stem(out_dir, NMG.build_stem(PREFIX.strip(), name, now),
                               (".md", ".docx", ".json"))
        md_path = out_dir / f"{stem}.md"
        md_path.write_text(markdown, encoding="utf-8")
        docx_path = out_dir / f"{stem}.docx"
        write_docx_text(docx_path, markdown, title=f"面试材料 {name}")
        payload = {
            "job_id": job_id,
            "source_name": meta.get("source_name"),
            "created_at": _now(),
            "model": meta.get("model"),
            "stats": meta.get("stats") or {},
            "tokens": meta.get("tokens") or 0,
            "tokens_estimated": bool(meta.get("tokens_estimated")),
            "calls": meta.get("calls") or 0,
            "orig_chars": meta.get("orig_chars") or 0,
            "polished_chars": meta.get("polished_chars") or 0,
            "material_chars": meta.get("material_chars") or 0,
            "rejected_out_of_window": meta.get("rejected", 0),
            "windows": [
                {k: win.get(k) for k in ("index", "time", "pid_start", "pid_end",
                                         "keywords", "chars")}
                for win in (meta.get("windows") or [])
            ],
            "result": result,
        }
        json_path = out_dir / f"{stem}.json"
        self._write_json(json_path, payload)
        # 命中表是中间索引，留在任务目录，不进媒体产物目录
        self._write_json(self._dir(job_id) / HITS_FILE, {
            "job_id": job_id,
            "created_at": payload["created_at"],
            "stats": meta.get("stats") or {},
            "windows": pending.get("scan", {}).get("windows") or [],
            "hits": pending.get("scan", {}).get("hits") or [],
        })
        entries = self.merge_library(result, job_id,
                                     str(meta.get("source_name") or job_id), payload)
        files = self._files_of(job_id)
        return files, entries

    # ── 素材库 ───────────────────────────────────────────
    def _library_index(self) -> dict:
        data = self._read_json(self._library_dir() / LIB_INDEX)
        if not isinstance(data.get("entries"), list):
            data = {"updated_at": 0.0, "entries": []}
        return data

    def _library_markdown(self, index: dict) -> str:
        entries = index.get("entries") or []
        lines = ["# 面试素材库", "",
                 f"共 {len(entries)} 条，累计来自 "
                 f"{len({s.get('job_id') for e in entries for s in (e.get('sources') or [])})} 个任务。", ""]
        for kind, label in LIBRARY_KINDS.items():
            group = [e for e in entries if e.get("kind") == kind]
            if not group:
                continue
            lines += [f"## {label}", ""]
            topics: list[str] = []
            for entry in group:
                topic = str(entry.get("topic") or "未分类")
                if topic not in topics:
                    topics.append(topic)
            for topic in topics:
                lines += [f"### {topic}", ""]
                for entry in [e for e in group if str(e.get("topic") or "未分类") == topic]:
                    count = int(entry.get("count") or 1)
                    tail = f"（引用 {count} 次）" if count > 1 else ""
                    lines.append(f"- **{entry.get('title')}**{tail}：{entry.get('detail') or ''}")
                    if entry.get("quotes"):
                        lines.append(f"  > 原话：{entry['quotes'][0]}")
                    sources = "、".join(
                        f"{s.get('name') or s.get('job_id')}"
                        for s in (entry.get("sources") or [])[:6])
                    if sources:
                        lines.append(f"  - 来源：{sources}")
                lines.append("")
        return "\n".join(lines).strip() + "\n"

    def _save_library(self, index: dict) -> None:
        lib = self._library_dir()
        lib.mkdir(parents=True, exist_ok=True)
        index["updated_at"] = _now()
        self._write_json(lib / LIB_INDEX, index)
        markdown = self._library_markdown(index)
        (lib / LIB_MD).write_text(markdown, encoding="utf-8")
        write_docx_text(lib / LIB_DOCX, markdown, title="面试素材库")

    def merge_library(self, result: dict, job_id: str, job_name: str,
                      payload: Optional[dict] = None) -> int:
        """按 (类型, 主题, 归一标题) 判重合并，返回本次命中的条目数。

        重复条目只加引用次数与新增来源，正文不重复粘贴，避免总库越滚越水。
        """
        index = self._library_index()
        entries: list[dict] = index.get("entries") or []
        added = 0
        stamp = _now()
        source = {"job_id": job_id, "name": job_name, "time": stamp}
        # 同一任务重跑：以本次结果为准，先摘掉「只来自本任务」的旧条目，
        # 避免模型每次换一种标题写法就把同一条内容再入册一遍。
        entries = [e for e in entries
                   if {s.get("job_id") for s in (e.get("sources") or [])} != {job_id}]
        groups = (
            ("material", result.get("usable_material") or [], "topic", "title"),
            ("tip", result.get("interview_tips") or [], "stage", "title"),
        )
        for kind, items, topic_field, title_field in groups:
            for item in items:
                topic = str(item.get(topic_field) or "").strip() or "未分类"
                title = str(item.get(title_field) or "").strip()
                if not title:
                    continue
                norm = IP.norm_title(title)
                target = None
                # 主判据 (类型, 主题, 归一标题)；同标题跨主题时退回标题级判重，
                # 避免同一条内容被模型归到「自我介绍」「追问应对」两处各存一份。
                loose = None
                for entry in entries:
                    if entry.get("kind") != kind:
                        continue
                    if IP.norm_title(str(entry.get("title") or "")) != norm:
                        continue
                    if str(entry.get("topic") or "") == topic:
                        target = entry
                        break
                    if loose is None:
                        loose = entry
                if target is None:
                    target = loose
                quotes = [q for q in (item.get("quotes") or []) if q]
                if target is None:
                    entries.append({
                        "kind": kind, "topic": topic, "title": title,
                        "detail": str(item.get("detail") or ""),
                        "quotes": quotes[:2],
                        "count": 1,
                        "sources": [source],
                        "created_at": stamp, "updated_at": stamp,
                    })
                    added += 1
                    continue
                known = {s.get("job_id") for s in (target.get("sources") or [])}
                if job_id not in known:
                    target.setdefault("sources", []).append(source)
                    # 引用次数按「来源任务数」算：同一任务重复点「合并」不再虚增计数
                    target["count"] = int(target.get("count") or 1) + 1
                    target["updated_at"] = stamp
                    added += 1
                for quote in quotes[:2]:
                    if quote not in (target.get("quotes") or []):
                        target.setdefault("quotes", []).append(quote)
        index["entries"] = entries
        self._save_library(index)
        return added

    def library(self) -> dict:
        index = self._library_index()
        entries = index.get("entries") or []
        kinds: dict[str, int] = {}
        topics: dict[str, int] = {}
        for entry in entries:
            kind = LIBRARY_KINDS.get(str(entry.get("kind")), str(entry.get("kind") or "其他"))
            kinds[kind] = kinds.get(kind, 0) + 1
            topic = str(entry.get("topic") or "未分类")
            topics[topic] = topics.get(topic, 0) + 1
        lib = self._library_dir()
        return {
            "ok": True,
            "entries": entries,
            "stats": {"total": len(entries), "kinds": kinds, "topics": topics,
                      "updated_at": index.get("updated_at", 0.0)},
            "files": [{"kind": "markdown", "name": LIB_MD, "path": str(lib / LIB_MD)},
                      {"kind": "docx", "name": LIB_DOCX, "path": str(lib / LIB_DOCX)}],
            "dir": str(lib),
        }

    def rebuild_library(self) -> dict:
        """按全部面试材料的 `面试材料 *.json` 重建总库，等价于「全量重建」模式。

        产物现在放在 data/interview/<媒体名>/ 下，同一媒体会有多版本；
        重建时按任务只取最新一份，避免同一内容把引用次数刷高。
        """
        index = {"updated_at": 0.0, "entries": []}
        jobs = 0
        candidates: list[Path] = []
        lib_root = self._library_dir()
        if lib_root.is_dir():
            try:
                subs = sorted(p for p in lib_root.iterdir() if p.is_dir())
            except OSError:
                subs = []
            for sub in subs:
                try:
                    entries = list(sub.iterdir())
                except OSError:
                    continue
                for entry in entries:
                    # 媒体目录下的任务子目录再进一层；旧扁平布局文件直接躺在这里
                    try:
                        items = list(entry.iterdir()) if entry.is_dir() else [entry]
                    except OSError:
                        continue
                    candidates.extend(p for p in items
                                      if p.is_file() and p.name.startswith(PREFIX)
                                      and p.suffix.lower() == ".json")
        # 旧任务目录里的产物仍计入，迁移期两处并存
        for job_dir in sorted(paths.jobs_dir().iterdir()):
            out = job_dir / "output"
            if not out.is_dir():
                continue
            try:
                candidates.extend(p for p in out.iterdir()
                                  if p.is_file() and p.name.startswith(PREFIX)
                                  and p.suffix.lower() == ".json")
            except OSError:
                continue
        picked: dict[str, Path] = {}
        for path in candidates:
            head = self._read_json(path)
            jid = str(head.get("job_id") or "").strip() or path.parent.name
            cur = picked.get(jid)
            if cur is None or self._mtime(path) > self._mtime(cur):
                picked[jid] = path
        for jid, path in picked.items():
            payload = self._read_json(path)
            result = payload.get("result") or {}
            if not result:
                continue
            jobs += 1
            name = str(payload.get("source_name") or jid)
            entries = index["entries"]
            for kind, items, topic_field, title_field in (
                ("material", result.get("usable_material") or [], "topic", "title"),
                ("tip", result.get("interview_tips") or [], "stage", "title"),
            ):
                for item in items:
                    title = str(item.get(title_field) or "").strip()
                    if not title:
                        continue
                    topic = str(item.get(topic_field) or "").strip() or "未分类"
                    norm = IP.norm_title(title)
                    target = next((e for e in entries
                                   if e.get("kind") == kind
                                   and str(e.get("topic")) == topic
                                   and IP.norm_title(str(e.get("title"))) == norm), None)
                    if target is None:
                        # 主题被模型换了说法时退回标题级判重，避免同一条内容重复入册
                        target = next((e for e in entries
                                       if e.get("kind") == kind
                                       and IP.norm_title(str(e.get("title"))) == norm), None)
                    source = {"job_id": jid, "name": name,
                              "time": float(payload.get("created_at") or 0.0)}
                    quotes = [q for q in (item.get("quotes") or []) if q][:2]
                    if target is None:
                        entries.append({"kind": kind, "topic": topic, "title": title,
                                        "detail": str(item.get("detail") or ""),
                                        "quotes": quotes, "count": 1,
                                        "sources": [source],
                                        "created_at": source["time"],
                                        "updated_at": source["time"]})
                        continue
                    target["count"] = int(target.get("count") or 1) + 1
                    known = {s.get("job_id") for s in (target.get("sources") or [])}
                    if jid not in known:
                        target.setdefault("sources", []).append(source)
                    for quote in quotes:
                        if quote not in (target.get("quotes") or []):
                            target.setdefault("quotes", []).append(quote)
        index["entries"] = index["entries"]
        self._save_library(index)
        return {"ok": True, "jobs": jobs, "total": len(index["entries"])}

    # ── 查询 ─────────────────────────────────────────────
    def status(self, job_id: str) -> dict:
        self._job(job_id)
        with self._lock:
            st = dict(self._state.get(job_id) or {})
        if not st:
            st = self._restore(job_id)
            if st:
                with self._lock:
                    self._state[job_id] = st
        return st

    def result(self, job_id: str) -> dict:
        self._job(job_id)
        st = self.status(job_id)
        files = self._files_of(job_id)
        out_dir = self._out_dir(job_id)
        payload: dict = {}
        if files:
            # 同一媒体可能有多份材料，状态与内容都按最新那一份算
            jsons = [f for f in files if f["kind"] == "json"
                     and f["name"].startswith(PREFIX)]
            if jsons:
                latest = max(jsons, key=lambda f: self._mtime(Path(f["path"])))
                payload = self._read_json(Path(latest["path"]))
        preview = None
        with self._lock:
            if job_id in self._preview:
                preview = self._preview[job_id]["stats"]
        return {
            "ok": True,
            "job_id": job_id,
            "status": str(st.get("status") or ("done" if payload else "idle")),
            "percent": float(st.get("percent") or (100.0 if payload else 0.0)),
            "step": str(st.get("step") or ""),
            "error": str(st.get("error") or ""),
            "exists": any(f["kind"] in ("markdown", "docx", "json") for f in files),
            "source": str(st.get("source") or (payload.get("stats") or {}).get("source") or "original"),
            "hit_count": _int(st.get("hit_count") or (payload.get("stats") or {}).get("hit_count")),
            "window_count": _int(st.get("window_count") or (payload.get("stats") or {}).get("window_count")),
            "coverage": float(st.get("coverage") or (payload.get("stats") or {}).get("coverage") or 0.0),
            "chars": _int(st.get("chars") or (payload.get("stats") or {}).get("chars")),
            "tips": _int(st.get("tips") or len((payload.get("result") or {}).get("interview_tips") or [])),
            "materials": _int(st.get("materials") or len((payload.get("result") or {}).get("usable_material") or [])),
            "questions": _int(st.get("questions") or len((payload.get("result") or {}).get("likely_questions") or [])),
            "terms": _int(st.get("terms") or len((payload.get("result") or {}).get("terms") or [])),
            "rejected": _int(st.get("rejected") or payload.get("rejected_out_of_window")),
            "elapsed": float(st.get("elapsed") or 0.0),
            "tokens": _int(st.get("tokens") or payload.get("tokens")),
            "tokens_estimated": bool(st.get("tokens_estimated")
                                     or payload.get("tokens_estimated")),
            "calls": _int(st.get("calls") or payload.get("calls")),
            "orig_chars": _int(st.get("orig_chars") or payload.get("orig_chars")),
            "polished_chars": _int(st.get("polished_chars") or payload.get("polished_chars")),
            "material_chars": _int(st.get("material_chars") or payload.get("material_chars")),
            "model": str(st.get("model") or payload.get("model") or ""),
            "files": files,
            "dir": str(out_dir),
            "dir_rel": paths.data_rel(out_dir),
            "dir_name": self._media_name(job_id),
            "count": len(self._versions(job_id)),
            "result": payload.get("result") or {},
            "windows": payload.get("windows") or [],
            "stats": payload.get("stats") or preview or {},
            "started_at": float(st.get("started_at") or 0.0),
            "finished_at": float(st.get("finished_at") or 0.0),
        }

    def has_interview(self, job_id: str) -> bool:
        return any(f["kind"] == "markdown" for f in self._files_of(job_id))

    def delete(self, job_id: str) -> dict:
        """删除最近这一份面试材料，更早的版本原样留在媒体目录里。

        删除是用户明确动作，接口本身不再二次询问。正在提炼的任务拒绝删除，
        否则删掉的文件马上又被后台线程写回来。删完若还有更早的版本，
        卡片自动回落到上一份（restored 给出路径，has_more 表示是否还有）。
        素材库里的条目不动，那是跨任务资产。
        """
        self._job(job_id)
        with self._lock:
            busy = (self._state.get(job_id) or {}).get("status") in ("running", "queued")
            busy = busy or job_id in self._queue
        if busy:
            raise InterviewBusy("正在提炼，请先中断再删除")
        versions = self._versions(job_id)
        targets: list[Path] = []
        if versions:
            latest = versions[-1]
            targets.append(latest)
            for suffix in (".docx", ".json"):
                mate = latest.with_suffix(suffix)
                if mate.is_file():
                    targets.append(mate)
        removed: list[str] = []
        for path in targets:
            try:
                if path.is_file():
                    path.unlink()
                    removed.append(str(path))
            except OSError as e:
                log.warning("面试材料删除失败 %s: %s", path, e)
        remaining = versions[:-1]
        restored = str(remaining[-1]) if remaining else ""
        with self._lock:
            self._state.pop(job_id, None)
            self._preview.pop(job_id, None)
        self._last_save.pop(job_id, None)
        # 状态文件跟着最新一份走；删掉后状态按磁盘上剩下的文件重算
        state = self._state_path(job_id)
        try:
            if state.is_file():
                state.unlink()
                removed.append(str(state))
        except OSError:
            log.warning("面试状态删除失败: %s", job_id)
        if not remaining:
            # 一份都不剩了，命中表也没有留着的意义
            hits = self._dir(job_id) / HITS_FILE
            try:
                if hits.is_file():
                    hits.unlink()
                    removed.append(str(hits))
            except OSError:
                log.warning("面试命中表删除失败: %s", job_id)
        log.info("已删除面试材料 job=%s 文件 %d 个 回落到=%s", job_id, len(removed),
                 restored or "无")
        return {"ok": True, "job_id": job_id, "count": len(removed), "removed": removed,
                "restored": restored, "has_more": bool(restored), "left": len(remaining)}


_service: Optional[InterviewService] = None
_service_lock = threading.Lock()


def get_interview_service() -> InterviewService:
    """进程内单例，路由与任务列表标志探测共用同一份状态。"""
    global _service
    if _service is None:
        with _service_lock:
            if _service is None:
                _service = InterviewService()
    return _service
