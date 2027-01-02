"""文本精校服务：逐段调用云端模型清洗口语，产物落盘到任务输出目录的 精校版/ 子目录。

分层：core/polish_prompt 拼提示词，infra/llm_client 发请求，本层做切片、校验、回退、落盘。
原转写产物一律不动：精校结果既不改 job.segments，也不写回 artifacts，
要「应用为正文」是二期的事，本期只交付一份独立精校稿。

为什么逐段原地清洗：段边界承载时间戳，合并或拆分会让 SRT / VTT 对不上音轨。
所以 pid 必须一一对应返回，pid 集合与输入不等就整片作废。

校验三条，任一不过就回退原文并记进 fallback：
  1. pid 集合与输入完全相等；
  2. 段内字数落在原文 40% - 115%（原文不足 8 字不卡下限，避免「嗯」被判死）；
  3. 数字 / 英文 / 括号内容与原文一致，不一致记 suspicious 但仍然采纳
     （模型有时会把「三个」补成「3」，这种改动有价值，交人工看）。
"""
from __future__ import annotations

import json
import difflib
import logging
import os
import re
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Optional

from app.core import formats as fmt
from app.core.policy_soft import soft_chat_with_drop
from app.core import latinfix as LF
from app.infra import prompt_store as PS
from app.core import polish_prompt as PP
from app.core.models import Segment
from app.infra import paths
from app.infra.config_store import get_config
from app.i18n import get_lang, reset_lang, set_lang, t
from app.infra.job_store import JobStore, get_job_store
from app.infra.llm_client import LLMClient, LLMConfigError

__all__ = ["PolishService", "PolishError", "PolishBusy", "get_polish_service"]


def level_text(level: str) -> str:
    """档名走翻译层：JSON 的 level_label 与 Markdown 头共用一份口径。"""
    return t(PP.level_label(level))

# 句末标点切句：标点跟着前一句走，换行当作断句
_SENT_RE = re.compile(r"[^。！？!?；;…\n]+[。！？!?；;…]*")


def _sentences(text: str) -> list[str]:
    """把一段拆成句子，空句丢掉。"""
    return [s.strip() for s in _SENT_RE.findall(text or "") if s.strip()]


def _norm_text(text: str) -> str:
    """去掉标点空白后比内容，避免标点调整干扰相似度。"""
    return PUNCT_RE.sub("", text or "")


def _sim(a: str, b: str) -> float:
    """两段文本的字符级相似度，0-1。"""
    x, y = _norm_text(a), _norm_text(b)
    if not x or not y:
        return 0.0
    if x == y:
        return 1.0
    return difflib.SequenceMatcher(None, x, y).ratio()


def sentence_diffs(before: str, after: str, max_items: int = 8) -> list[dict]:
    """只挑出真正改动过的句子：before 原句、after 改后句；没动的句子不返回。"""
    a, b = _sentences(before), _sentences(after)
    if not a:
        # 纯标点段切不出句子，但它确实被删了，别让 diff 空着
        return [{"before": (before or "").strip(), "after": ""}] if (before or "").strip() else []
    if not b:
        # 整段被删干净：把原文整段当成改动前，别让 diff 空着
        return [{"before": (before or "").strip(), "after": ""}]
    out: list[dict] = []
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        out.append({"before": "".join(a[i1:i2]).strip(),
                    "after": "".join(b[j1:j2]).strip()})
        if len(out) >= max_items:
            break
    return out

log = logging.getLogger(__name__)

POLISH_DIRNAME = "精校版"
PREFIX = "精校版 "
STATE_FILE = "polish_state.json"
REPORT_FILE = "polish_report.json"
# 英文原形校准候选（合并方案 A 的副产品）：精校时顺手抽出的清单落在精校版目录里，
# 与精校稿同生同灭；apply / undo 的后备快照也放这个目录。
LATIN_CAND_FILE = "latinfix.json"
# 替换链（文本替换 / 术语归一 / 术语固化）改精校稿前的原样快照，与精校同生同灭；
# 只存第一次，撤销一次就回到最初，口径与 Job.segments_original 一致。
SWAP_UNDO_FILE = "polish_swap_undo.json"

# 状态落盘字段：正文与 rows 不进来，它们以目录里的成品与 report 为准
STATE_FIELDS = ("status", "percent", "step", "error", "level", "dry_run",
                "chars_before", "chars_after", "fallback", "suspicious",
                "changed", "chunks", "done_chunks", "elapsed", "model",
                "started_at", "finished_at", "latin_candidates",
                "tokens", "tokens_estimated", "calls")

# 切片：按段边界累计到 1000 字就收口，单片最大约 1000 加一个段落的长度。
# 实测 agnes-3.0-flash 逐行 JSON 输出体积约为输入正文的 4 倍以上（每段一套键名与引号），
# 3000 字片必然撞输出上限被硬截断（finish_reason=length），整片回落成原文；
# 1000 字片输出约 4000 字，能稳定落在默认上限内。代价是调用次数变多。
CHUNK_MIN = 1000
CHUNK_SEG_MAX = 150      # 单片段数上限，避免模型输出行数过多时漏行
CHUNK_RETRIES = 2
DRY_CHUNKS = 3           # 试跑只跑前 3 片
DEFAULT_TIMEOUT = 300.0
DEFAULT_RETRIES = 2
MAX_WORKERS = 1
STATE_SAVE_INTERVAL = 1.0

MIN_RATIO = 0.40
MAX_RATIO = 1.15
MIN_CHECK_CHARS = 8      # 原文短于此不卡字数下限
# 错行（串段）检测：模型偶尔把相邻两段合并成一段输出，导致片内 pid 与内容整体前移。
# 判据：被采纳文本与自身原文不像，却与相邻段原文几乎一样。
SHIFT_SELF = 0.55
SHIFT_NEIGHBOR = 0.82
SHIFT_SPAN = 3            # 仅用于日志/兼容，实际按全片搜
SIM_FLOOR = 0.30          # 长段改后与原文相似度低于此值，判为错行并回退
PUNCT_RE = re.compile(r"[\W_]+")
RESULT_ROWS_DEFAULT = 200
# result 内部备行上限：对照行是分页取的，这里只防一次性把几万行灌进内存
ROWS_HARD_CAP = 20000

NUM_RE = re.compile(r"\d+(?:[.,]\d+)*%?")
EN_RE = re.compile(r"[A-Za-z][A-Za-z0-9+#._-]*")
BRACKET_RE = re.compile(r"[（(][^（()）]{0,60}[)）]|[《][^《》]{0,60}[》]|「[^「」]{0,60}」")
CODE_FENCE_RE = re.compile(r"^\s*```[A-Za-z]*\s*|\s*```\s*$")


class PolishError(Exception):
    """业务错误：kind 供 API 层映射状态码。"""

    def __init__(self, message: str, kind: str = "error") -> None:
        super().__init__(message)
        self.message = message
        self.kind = kind


class PolishBusy(PolishError):
    def __init__(self, message: str = "") -> None:
        super().__init__(message or t("该任务正在精校，请等待完成"), "busy")


def _pct(a: float, b: float, ratio: float) -> float:
    return round(a + (b - a) * max(0.0, min(1.0, ratio)), 1)


def _pid_of(value) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return 0


class PolishService:
    """进程内单例：状态、队列、取消标记都在内存，落盘只存轻量快照。"""

    def __init__(self, store: Optional[JobStore] = None) -> None:
        self._store = store or get_job_store()
        self._state: dict[str, dict] = {}
        self._rows: dict[str, list] = {}
        # 精校报告解析缓存：{job_id: ((mtime_ns, size), data)}。
        # 报告动辄 1~2 MB，解析一次三十毫秒上下；面试素材取精校文本要分页读四遍，
        # 英文原形校准也要读一遍，没有这层缓存等于同一个文件反复解压四遍。
        self._report_cache: dict[str, tuple] = {}
        self._lock = threading.Lock()
        self._queue: list[str] = []
        self._pending: dict[str, dict] = {}
        self._worker: Optional[threading.Thread] = None
        self._cancel: dict[str, threading.Event] = {}
        self._last_save: dict[str, float] = {}

    # ── 任务与配置 ──────────────────────────────────────
    def _job(self, job_id: str):
        # 只读引用：精校服务的所有写回都走 set_segments 等 store 写入口，
        # 这里拿副本等于每次进页面白拷一份几 MB 的 Job。
        job = self._store.peek(job_id)
        if not job:
            raise PolishError(t("任务不存在：{job_id}", job_id=job_id), "not_found")
        return job

    def _llm_file(self) -> Path:
        return paths.config_dir() / "llm.json"

    def _read_key(self) -> str:
        try:
            data = json.loads(self._llm_file().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ""
        return str((data.get("api_key") if isinstance(data, dict) else "") or "").strip()

    def _client(self, overrides: Optional[dict] = None) -> LLMClient:
        """精校与 Key 笔记共用一套模型配置，避免两处填两遍 key。"""
        ov = overrides or {}
        cfg = get_config()
        base_url = str(ov.get("base_url") or cfg.get("note.base_url", "") or "")
        model = str(ov.get("model") or cfg.get("note.model", "") or "")
        api_key = str(ov.get("api_key") or self._read_key() or "")
        timeout = float(ov.get("timeout") or cfg.get("note.timeout", DEFAULT_TIMEOUT)
                        or DEFAULT_TIMEOUT)
        retries = int(ov.get("max_retries") if ov.get("max_retries") is not None
                      else cfg.get("note.max_retries", DEFAULT_RETRIES))
        if not api_key:
            raise PolishError(t("未配置 API Key，请先在「Key 笔记」卡片里填写"), "config")
        try:
            return LLMClient(base_url=base_url, model=model, api_key=api_key,
                             timeout=timeout, max_retries=max(0, retries))
        except LLMConfigError as e:
            raise PolishError(e.message, "config") from e

    def _model_name(self, overrides: Optional[dict] = None) -> str:
        ov = overrides or {}
        return str(ov.get("model") or get_config().get("note.model", "") or "")

    # ── 段落与切片 ──────────────────────────────────────
    def _seg_rows(self, job) -> list[tuple[int, str]]:
        """pid 用 1 起的段序号，与转写产物里的顺序一致，空段也占位以保持对齐。"""
        segs = getattr(job, "segments", None) or []
        rows = [(i + 1, PP.seg_text(s)) for i, s in enumerate(segs)]
        if not any(text for _, text in rows):
            raise PolishError(t("该任务没有可用的转写段落"), "empty")
        return rows

    def _terms(self) -> list[str]:
        """术语保护清单：词表里的规范写法，模型见了必须逐字保留。"""
        try:
            from app.core import glossary_store as GS
            entries = GS.load_entries()
        except Exception:  # noqa: BLE001 词表读不到不该挡住精校
            return []
        out = []
        for item in entries or []:
            # 词表条目是 GlossaryEntry 数据类（有 canonical 属性，无 get 方法），
            # 早期实现里是 dict；两种形态都认，别让词表格式挡住精校。
            name = getattr(item, "canonical", None)
            if name is None and isinstance(item, dict):
                name = item.get("canonical")
            name = str(name or "").strip()
            if name and name not in out:
                out.append(name)
        return out[:60]

    def _plan(self, rows: list[tuple[int, str]], limit: Optional[int] = None) -> list[dict]:
        chunks: list[dict] = []
        cur: list[tuple[int, str]] = []
        chars = 0
        for pid, text in rows:
            cur.append((pid, text))
            chars += len(text)
            if chars >= CHUNK_MIN or len(cur) >= CHUNK_SEG_MAX:
                chunks.append({"rows": cur, "chars": chars})
                cur, chars = [], 0
        if cur:
            chunks.append({"rows": cur, "chars": chars})
        if limit:
            chunks = chunks[:limit]
        total = len(chunks)
        for i, c in enumerate(chunks):
            c["index"] = i + 1
            c["total"] = total
        return chunks

    # ── 输出解析与校验 ──────────────────────────────────
    def _parse(self, raw: str) -> dict[int, str]:
        s = CODE_FENCE_RE.sub("", (raw or "").strip())
        pairs: dict[int, str] = {}

        def take(obj) -> None:
            if isinstance(obj, dict):
                # 各家模型键名不统一：约定是 pid/text，实测 agnes 系列吐 id/text 与 id/content。
                # 两种都认，否则整片解析为 0 段，静默回退成原文。
                pid_key = "pid" if "pid" in obj else ("id" if "id" in obj else None)
                txt_key = "text" if "text" in obj else ("content" if "content" in obj else None)
                if pid_key and txt_key:
                    pid = _pid_of(obj.get(pid_key))
                    if pid:
                        pairs[pid] = str(obj.get(txt_key) or "")
                elif obj and all(isinstance(v, str) for v in obj.values()) \
                        and all(_pid_of(k) for k in obj):
                    # 第三种形态：{"132": "文本", "133": "文本"}，段号直接做键。
                    for k, v in obj.items():
                        pairs[_pid_of(k)] = v
                else:
                    for v in obj.values():
                        if isinstance(v, (list, dict)):
                            take(v)
            elif isinstance(obj, list):
                for v in obj:
                    take(v)

        try:
            whole = json.loads(s)
        except (ValueError, TypeError):
            whole = None
        if whole is not None:
            take(whole)
            if pairs:
                return pairs
        for line in s.splitlines():
            line = line.strip().rstrip(",")
            if not line.startswith("{"):
                continue
            try:
                take(json.loads(line))
                continue
            except (ValueError, TypeError):
                pass
            m_pid = re.search(r'"(?:pid|id)"\s*:\s*"?(?P<pid>\d+)"?', line)
            m_text = re.search(r'"(?:text|content)"\s*:\s*"(?P<text>.*)"\s*\}?\s*$', line)
            if m_pid and m_text:
                pairs[int(m_pid.group("pid"))] = m_text.group("text")
        return pairs

    def _check(self, before: str, after: str) -> tuple[bool, str, list[str]]:
        """返回 (是否采纳, 回退原因, 可疑字段)。可疑不阻止采纳，回退才阻止。"""
        text = (after or "").strip()
        if not text:
            # 短段（口头语、标点）被清空就当删除，界面上留空；长段清空一律回退，
            # 因为解析层看不出那是模型真删还是漏输出，丢了内容比多留一行原文糟
            if len(before.strip()) < MIN_CHECK_CHARS:
                return True, "", []
            return False, t("整段被清空"), []
        if text == before.strip():
            return True, "", []
        # 长段改后与原文连字面都几乎不重合：多半是串到别段去了，宁可保留原文
        if len(_norm_text(before)) >= 12 and len(_norm_text(text)) >= 6 \
                and _sim(text, before) < SIM_FLOOR:
            return False, t("内容与原文对不上（疑似错行）"), []
        lb = len(before.strip())
        la = len(text)
        if lb >= MIN_CHECK_CHARS and la < lb * MIN_RATIO:
            return False, t("字数缩减过大（{lb}→{la}）", lb=lb, la=la), []
        if la > lb * MAX_RATIO:
            return False, t("字数增长异常（{lb}→{la}）", lb=lb, la=la), []
        suspects = []
        if Counter(NUM_RE.findall(before)) != Counter(NUM_RE.findall(text)):
            suspects.append(t("数字"))
        if Counter(x.lower() for x in EN_RE.findall(before)) != \
                Counter(x.lower() for x in EN_RE.findall(text)):
            suspects.append(t("英文"))
        if Counter(BRACKET_RE.findall(before)) != Counter(BRACKET_RE.findall(text)):
            suspects.append(t("括号"))
        return True, "", suspects

    def _shifted_pid(self, cand: str, before: str, rows: list[tuple[int, str]],
                     idx: int) -> Optional[tuple[int, float]]:
        """采到的内容若与自身原文不像、却和片内另一段原文几乎一样，返回 (那一行 pid, 相似度)。

        模型偶尔会把相邻两段并成一段输出，之后的行号就连续前移，偏移量还会累积；
        所以按内容在整个片内找回它真正的主人，比按固定偏移猜更稳。
        """
        if not cand.strip():
            return None
        if _sim(cand, before) >= SHIFT_SELF:
            return None
        nc = _norm_text(cand)
        if len(nc) < 2:
            return None
        best: Optional[tuple[int, float]] = None
        for j, (nb_pid, nb_text) in enumerate(rows):
            if j == idx or len(nb_text.strip()) < 4:
                continue
            score = _sim(cand, nb_text)
            nn = _norm_text(nb_text)
            if len(nn) >= 6 and nn in nc and len(nn) >= len(nc) * 0.35:
                score = max(score, SHIFT_NEIGHBOR + 0.1)  # 整段被并进邻段：按命中处理
            if score < SHIFT_NEIGHBOR:
                continue
            if best is None or score > best[1]:
                best = (nb_pid, score)
        return best


    def _removed_words(self, before: str, after: str) -> dict[str, int]:
        hit = {}
        for word in PP.FILLER_WORDS:
            diff = before.count(word) - after.count(word)
            if diff > 0:
                hit[word] = diff
        return hit

    # ── 状态快照 ────────────────────────────────────────
    def _state_path(self, job_id: str) -> Path:
        return paths.job_output_dir(job_id) / POLISH_DIRNAME / STATE_FILE

    def _dir(self, job_id: str) -> Path:
        return paths.job_output_dir(job_id) / POLISH_DIRNAME

    def _snapshot(self, job_id: str) -> dict:
        cur = self._state.get(job_id) or {}
        return {k: cur.get(k) for k in STATE_FIELDS if k in cur}

    def _persist(self, job_id: str, force: bool = False) -> None:
        now = time.time()
        if not force and now - self._last_save.get(job_id, 0.0) < STATE_SAVE_INTERVAL:
            return
        self._last_save[job_id] = now
        path = self._state_path(job_id)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._snapshot(job_id), ensure_ascii=False, indent=2),
                           encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            log.warning("精校状态落盘失败 job=%s", job_id, exc_info=True)

    def _restore(self, job_id: str) -> None:
        if job_id in self._state:
            return
        try:
            data = json.loads(self._state_path(job_id).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        if data.get("status") in ("running", "queued"):
            data["status"] = "error"
            data["error"] = t("上次精校被中断，请重新开始")
            data["step"] = ""
        self._state[job_id] = {k: data.get(k) for k in STATE_FIELDS}

    def _progress(self, job_id: str, percent: float, step: str = "") -> None:
        with self._lock:
            cur = self._state.setdefault(job_id, {})
            force = bool(step) and step != cur.get("step")
            cur["percent"] = round(float(percent), 1)
            if step:
                cur["step"] = step
        self._persist(job_id, force=force)

    # ── 队列 ────────────────────────────────────────────
    def _ensure_worker(self) -> None:
        with self._lock:
            if self._worker and self._worker.is_alive():
                return
            self._worker = threading.Thread(target=self._drain, name="polish-worker",
                                            daemon=True)
            self._worker.start()

    def _drain(self) -> None:
        while True:
            with self._lock:
                if not self._queue:
                    self._worker = None
                    return
                job_id = self._queue.pop(0)
                params = self._pending.pop(job_id, {})
            # 入队在请求线程里完成，语言上下文要跟着任务进后台线程，
            # 否则 _write() 里的 t() 会退回默认 zh-CN
            token = set_lang(params.pop("lang", None) or get_lang())
            try:
                self._run(job_id, **params)
            except Exception as e:  # noqa: BLE001 兜底：线程不能静默死掉
                log.exception("精校异常 job=%s", job_id)
                with self._lock:
                    cur = self._state.setdefault(job_id, {})
                    cur.update({"status": "error", "step": "", "percent": 0.0,
                                "error": str(e) or t("精校失败")})
                    cur["finished_at"] = time.time()
                self._persist(job_id, force=True)
            finally:
                reset_lang(token)

    def _queue_position(self, job_id: str) -> int:
        try:
            idx = self._queue.index(job_id)
        except ValueError:
            return 1
        running = sum(1 for s in self._state.values() if s.get("status") == "running")
        return idx + 1 + running

    # ── 启动 / 取消 ─────────────────────────────────────
    def start(self, job_id: str, level: str = PP.DEFAULT_LEVEL,
              overrides: Optional[dict] = None, dry_run: bool = False) -> dict:
        job = self._job(job_id)
        level = level if level in PP.LEVELS else PP.DEFAULT_LEVEL
        rows = self._seg_rows(job)
        client_overrides = dict(overrides or {})
        with self._lock:
            cur = self._state.get(job_id) or {}
            if cur.get("status") == "running":
                raise PolishBusy()
            if cur.get("status") == "queued" or job_id in self._queue:
                raise PolishBusy(t("该任务已在精校队列里，等前面的任务跑完"))
            self._state[job_id] = {
                "status": "queued", "percent": 0.0, "step": t("排队中"),
                "error": "", "level": level, "dry_run": bool(dry_run),
                "chars_before": sum(len(t) for _, t in rows), "chars_after": 0,
                "fallback": 0, "suspicious": 0, "chunks": 0, "done_chunks": 0,
                "elapsed": 0.0, "model": self._model_name(client_overrides),
                "started_at": time.time(), "finished_at": 0.0,
            }
            self._cancel[job_id] = threading.Event()
        # 配置校验放前面：缺 key 立刻报，不留一个只会报错的后台任务
        try:
            self._client(client_overrides)
        except PolishError as e:
            with self._lock:
                self._state[job_id].update({"status": "error", "step": "",
                                            "error": e.message})
            self._persist(job_id, force=True)
            raise
        with self._lock:
            self._queue.append(job_id)
            self._pending[job_id] = {"level": level, "overrides": client_overrides,
                                     "dry_run": bool(dry_run), "lang": get_lang()}
            position = self._queue_position(job_id)
        self._persist(job_id, force=True)
        self._ensure_worker()
        return {"ok": True, "started": True, "job_id": job_id, "dry_run": bool(dry_run),
                "queued": position > 1, "position": position}

    def cancel(self, job_id: str) -> dict:
        self._job(job_id)
        canceled = False
        with self._lock:
            event = self._cancel.get(job_id)
            if event:
                event.set()
                canceled = True
            if job_id in self._queue:
                self._queue.remove(job_id)
                self._pending.pop(job_id, None)
                cur = self._state.setdefault(job_id, {})
                if cur.get("status") == "queued":
                    cur.update({"status": "idle", "percent": 0.0, "step": "",
                                "error": ""})
                canceled = True
        self._persist(job_id, force=True)
        return {"ok": True, "canceled": canceled}

    # ── 主流程 ──────────────────────────────────────────
    def _run(self, job_id: str, level: str = PP.DEFAULT_LEVEL,
             overrides: Optional[dict] = None, dry_run: bool = False) -> None:
        job = self._job(job_id)
        rows = self._seg_rows(job)
        event = self._cancel.get(job_id) or threading.Event()
        before_chars = sum(len(t) for _, t in rows)
        started = time.time()
        with self._lock:
            self._state[job_id].update({"status": "running", "percent": 1.0,
                                        "step": t("准备精校"), "error": "",
                                        "level": level, "dry_run": bool(dry_run),
                                        "model": self._model_name(overrides),
                                        "chars_before": before_chars,
                                        "started_at": started})
            self._persist(job_id, force=True)

        terms = self._terms()
        params = PS.load_params("polish")
        sys_prompt = PP.system_prompt(params)
        chunks = self._plan(rows, limit=DRY_CHUNKS if dry_run else None)
        with self._lock:
            self._state[job_id]["chunks"] = len(chunks)
        client = self._client(overrides)
        # 本次精校的词元从零开始算：重试、被拦后重发、探测请求都算在同一次里
        client.reset_usage()

        picked: dict[int, str] = {}
        fallback: list[dict] = []
        suspects: list[dict] = []
        removed_total: dict[str, int] = {}
        term_rows: list[dict] = []   # 各片附带的音译术语清单，最后统一过滤
        done = 0

        for chunk in chunks:
            if event.is_set():
                with self._lock:
                    self._state[job_id].update({"status": "idle", "step": "",
                                                "percent": 0.0, "error": ""})
                self._persist(job_id, force=True)
                log.info("精校已取消 job=%s", job_id)
                return
            done += 1
            pids = [pid for pid, _ in chunk["rows"]]
            self._progress(job_id, _pct(3.0, 90.0, done / max(1, len(chunks))),
                           t("精校第 {index}/{total} 片", index=chunk["index"], total=chunk["total"]))
            got: dict[int, str] = {}
            reason = ""
            for attempt in range(CHUNK_RETRIES + 1):
                msgs = [{"role": "system", "content": sys_prompt},
                        {"role": "user", "content": PP.build_polish_user(
                            chunk["rows"], level, terms)}]
                if attempt:
                    msgs.append({"role": "assistant", "content": "（上次输出不合格）"})
                    msgs.append({"role": "user", "content": PP.build_polish_retry_user(
                        sorted(set(pids) - set(got)) or pids, reason)})
                try:
                    # 被内容策略拦住时先定位并只剔除命中那几行，再重发这一片。
                    # 以前这里是 client.chat 直调，一片被拦就整片丢掉，精校「完成」
                    # 了却悄悄少了上百字（回退字数里混着这部分，用户看不出原因）。
                    raw, drops = soft_chat_with_drop(
                        lambda m: client.chat(m, temperature=0.1), msgs,
                        tag=f"精校第 {chunk['index']}/{chunk['total']} 片",
                        probe=lambda m: client.chat(m, temperature=0.1, max_tokens=16))
                    if drops:
                        log.warning("精校第 %d 片被拦，已剔除 %d 行后继续：%s",
                                    chunk["index"], len(drops),
                                    " | ".join(r.preview for r in drops[:3]))
                except Exception as e:  # noqa: BLE001 单片失败不该毁掉整个任务
                    reason = t("请求失败：{err}", err=e)
                    log.warning("精校第 %d 片请求失败：%s", chunk["index"], e)
                    continue
                # 历次尝试各漏不同段，合并留存，别让最后一次覆盖掉前面已拿到的
                # 模型输出可能带「附带任务」的术语清单：先切走标记段，正文再照原样解析。
                # 标记缺失时 extract_marked 原样返回整段，等于只跑精校。
                body, term_lines = LF.extract_marked(raw)
                if term_lines:
                    term_rows.extend(LF.parse_term_lines(term_lines))
                got.update({p: t for p, t in self._parse(body).items() if p in pids})
                missing = [p for p in pids if p not in got]
                extra = [p for p in got if p not in pids]
                if missing or extra:
                    reason = t("段号不匹配（缺 {missing} 段，多 {extra} 段）", missing=len(missing), extra=len(extra))
                    log.warning("精校第 %d 片%s", chunk["index"], reason)
                    continue
                reason = ""
                break
            if reason and not got:  # 重试用尽且一句都没拿到：只能整片回退
                fallback.extend({"pid": pid, "reason": reason} for pid in pids)
                with self._lock:
                    self._state[job_id]["fallback"] = len(fallback)
                continue
            if reason:  # 段号部分对齐：已对齐的段照常采纳，只退缺失的那几段
                miss_reason = reason
                log.warning("精校第 %d 片%s，改为按段回填", chunk["index"], reason)
            else:
                miss_reason = t("模型未返回该段")
            # 串段归位：模型把第 i 段的改后内容写到了别的 pid 上，先弄清每段真正的内容
            claimed: dict[int, tuple[float, str]] = {}  # target_pid -> (相似度, 改后文本)
            shifted: dict[int, int] = {}                 # src_pid -> target_pid
            for idx, (pid, before) in enumerate(chunk["rows"]):
                cand = got.get(pid)
                if cand is None:
                    continue
                hit = self._shifted_pid(cand, before, chunk["rows"], idx)
                if hit is None:
                    continue
                tgt_pid, score = hit
                shifted[pid] = tgt_pid
                old = claimed.get(tgt_pid)
                if old is None or score > old[0]:
                    claimed[tgt_pid] = (score, cand)
            # 归位后的候选：没串段的用自己那份，串段的用别人还给它的那份
            final: dict[int, str] = {}
            for pid, before in chunk["rows"]:
                cand = got.get(pid)
                if pid not in shifted and cand is not None:
                    final[pid] = cand
                    continue
                give = claimed.get(pid)
                if give is not None:
                    final[pid] = give[1]
            chunk_suspects: list[dict] = []
            for pid, before in chunk["rows"]:
                cand = final.get(pid)
                if cand is None:
                    why = (t("内容串到第 {pid} 段", pid=shifted[pid]) if pid in shifted else miss_reason)
                    fallback.append({"pid": pid, "reason": why})
                    continue
                ok, why, sus = self._check(before, cand)
                if ok:
                    picked[pid] = (cand or "").strip()
                    if sus:
                        chunk_suspects.append({"pid": pid, "fields": sus})
                else:
                    fallback.append({"pid": pid, "reason": why})
            suspects.extend(chunk_suspects)
            for pid, before in chunk["rows"]:
                if pid in picked:
                    for word, num in self._removed_words(before, picked[pid]).items():
                        removed_total[word] = removed_total.get(word, 0) + num
            with self._lock:
                self._state[job_id].update({"fallback": len(fallback),
                                            "suspicious": len(suspects),
                                            "done_chunks": done})
            self._persist(job_id)

        # 汇总：没被采纳的段一律保留原文
        after_rows = [(pid, picked.get(pid, text)) for pid, text in rows]
        after_chars = sum(len(t) for _, t in after_rows)
        elapsed = round(time.time() - started, 1)
        usage = client.usage()
        tokens = int(usage.get("total_tokens") or 0)
        tokens_estimated = int(usage.get("estimated") or 0) > 0
        calls = int(usage.get("calls") or 0)
        with self._lock:
            self._state[job_id].update({"chars_after": after_chars,
                                        "elapsed": elapsed, "tokens": tokens,
                                        "tokens_estimated": tokens_estimated,
                                        "calls": calls})
        fb_pids = {int(f.get("pid") or 0) for f in fallback}
        changed_count = 0
        row_list: list[dict] = []
        for pid, text in rows:
            got_text = picked.get(pid, text)
            # 只差首尾空白的段不算改动：空白段被清空在对照表里只会显示成「有改动却无差异」
            changed = bool(got_text.strip() != text.strip())
            if changed:
                changed_count += 1
            row_list.append({"pid": pid,
                             "before": text[:400],
                             "after": got_text[:400],
                             "changed": changed,
                             "fallback": pid in fb_pids})
        self._rows[job_id] = row_list

        files: list[dict] = []
        latin_count = 0
        if not dry_run:
            self._progress(job_id, 93.0, t("写入精校版产物"))
            files = self._write(job, level, rows, after_rows, fallback, suspects,
                                removed_total, before_chars, after_chars, elapsed,
                                dry_run, self._model_name(overrides),
                                tokens, tokens_estimated)
            # 英文原形校准候选：次数与上下文都在精校后的正文上重算，不采信模型自报
            self._progress(job_id, 97.0, t("整理英文原形候选"))
            latin_count = self._write_latin(job, term_rows, after_rows, level,
                                            self._model_name(overrides))
        self._progress(job_id, 99.0, t("收尾"))
        finished = time.time()
        with self._lock:
            cur = self._state.setdefault(job_id, {})
            if event.is_set():
                cur.update({"status": "idle", "percent": 0.0, "step": "", "error": ""})
            else:
                cur.update({"status": "done", "percent": 100.0,
                            "step": t("试跑完成") if dry_run else t("精校完成"),
                            "error": "", "finished_at": finished,
                            "chars_after": after_chars, "elapsed": elapsed,
                            "tokens": tokens, "tokens_estimated": tokens_estimated,
                            "calls": calls, "changed": changed_count,
                            "fallback": len(fallback), "suspicious": len(suspects),
                            "latin_candidates": latin_count})
                if dry_run:
                    cur["percent"] = 100.0
            cur["files"] = files
            cur["created_at"] = finished
        self._persist(job_id, force=True)
        log.info("精校完成 job=%s 段=%d 字 %d→%d 回退=%d 耗时=%.1fs",
                 job_id, len(rows), before_chars, after_chars, len(fallback), elapsed)

    # ── 落盘 ────────────────────────────────────────────
    def _write(self, job, level: str, rows, after_rows, fallback, suspects,
               removed_total, before_chars: int, after_chars: int,
               elapsed: float, dry_run: bool, model: str = "",
               tokens: int = 0, tokens_estimated: bool = False) -> list[dict]:
        out_dir = self._dir(job.id)
        out_dir.mkdir(parents=True, exist_ok=True)
        stem = os.path.splitext(os.path.basename(str(getattr(job, "source_path", "") or "")))[0][:40]
        base = PREFIX + (stem or "transcript")
        label = level_text(level)
        mapping = dict(after_rows)
        segs: list[Segment] = []
        for i, seg in enumerate(getattr(job, "segments", None) or []):
            text = mapping.get(i + 1, PP.seg_text(seg))
            segs.append(Segment(
                start=float(getattr(seg, "start", 0.0) or 0.0),
                end=float(getattr(seg, "end", 0.0) or 0.0),
                text=text,
                speaker=getattr(seg, "speaker", None),
                confidence=getattr(seg, "confidence", None),
            ))
        seg_dicts = [s.__dict__ for s in segs]
        text = "\n".join(s.text for s in segs if s.text)
        header = t("本结果由 LLM 精校（{level}档）所得，原始转写见同目录未加前缀的文件", level=label)
        cache = {"json": {"text": text, "segments": seg_dicts},
                 "text": text, "segments": seg_dicts}
        try:
            fmt.build_all_formats(cache, base, str(out_dir), header)
        except Exception as e:  # noqa: BLE001 格式重建失败不该吞掉精校结果
            log.warning("精校产物写盘失败 job=%s：%s", job.id, e)

        md_path = out_dir / f"{base}.md"
        try:
            md_path.write_text(self._build_md(after_rows, label, stem or job.id),
                               encoding="utf-8")
        except OSError:
            log.warning("精校 Markdown 写盘失败 job=%s", job.id, exc_info=True)

        fb_pid_set = {int(f.get("pid") or 0) for f in fallback}
        report = {
            "job_id": job.id,
            "level": level,
            "level_label": label,
            "model": model or self._model_name(),
            "segments": len(rows),
            "chars_before": before_chars,
            "chars_after": after_chars,
            "ratio": round(after_chars / before_chars, 4) if before_chars else 0.0,
            "removed_total": sum(removed_total.values()),
            "removed_words": dict(sorted(removed_total.items(), key=lambda kv: -kv[1])[:20]),
            "fallback_count": len(fallback),
            "changed_count": sum(1 for pid, text in rows
                                 if mapping.get(pid, text).strip() != text.strip()),
            "fallback": fallback,
            "suspicious_count": len(suspects),
            "suspicious": suspects[:200],
            "elapsed": elapsed,
            "tokens": int(tokens or 0),
            "tokens_estimated": bool(tokens_estimated),
            "finished_at": time.time(),
            "rows": [{"pid": pid, "before": text, "after": mapping.get(pid, text),
                      "fallback": pid in fb_pid_set}
                     for pid, text in rows],
        }
        report_path = out_dir / REPORT_FILE
        try:
            report_path.write_text(json.dumps(report, ensure_ascii=False, indent=1),
                                   encoding="utf-8")
        except OSError:
            log.warning("精校报告写盘失败 job=%s", job.id, exc_info=True)

        files = []
        verbose_name = f"{base}.verbose.json"
        if not (out_dir / verbose_name).exists() and (out_dir / f"{base}.verbose_json").exists():
            verbose_name = f"{base}.verbose_json"
        for kind, name in (("json", f"{base}.json"), ("txt", f"{base}.txt"),
                           ("srt", f"{base}.srt"), ("vtt", f"{base}.vtt"),
                           ("verbose_json", verbose_name),
                           ("md", f"{base}.md"), ("report", REPORT_FILE),
                           ("state", STATE_FILE)):
            p = out_dir / name
            if p.exists():
                files.append({"kind": kind, "name": name, "path": str(p)})
        return files

    def _write_latin(self, job, term_rows, after_rows, level: str, model: str) -> int:
        """把各片清单过滤成候选表，落到精校版目录的 latinfix.json。

        次数与上下文一律按精校后的正文重算；候选为空也写文件，
        界面上要能显示「已扫过、无候选」，而不是当成没扫。
        """
        out_dir = self._dir(job.id)
        path = out_dir / LATIN_CAND_FILE
        try:
            text = "\n".join(t for _, t in after_rows)
            cands = LF.build_candidates(term_rows, text)
            data = {"job_id": job.id, "created_at": time.time(), "source": "polish",
                    "level": level, "model": model or self._model_name(),
                    "term_lines": len(term_rows), "chars": len(text),
                    "candidates": cands, "applied": [], "applied_at": 0.0}
            out_dir.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1),
                           encoding="utf-8")
            os.replace(tmp, path)
            log.info("英文原形候选 job=%s 清单行=%d 候选=%d",
                     job.id, len(term_rows), len(cands))
            return len(cands)
        except OSError:
            log.warning("英文原形候选写盘失败 job=%s", job.id, exc_info=True)
            return 0

    def _build_md(self, after_rows, label: str, title: str) -> str:
        """阅读版：无时间戳，按 260 字左右的语义停顿断段，便于直接贴给模型或人看。"""
        blocks: list[str] = []
        buf: list[str] = []
        size = 0
        for _, text in after_rows:
            text = (text or "").strip()
            if not text:
                continue
            buf.append(text)
            size += len(text)
            if size >= 260 or text.endswith(("？", "?")):
                blocks.append("".join(buf))
                buf, size = [], 0
        if buf:
            blocks.append("".join(buf))
        head = (f"# {title}\n\n"
                + t("> LLM 精校 · {level}档 · 共 {count} 段 · 无时间戳",
                    level=label, count=len(after_rows)) + "\n")
        return head + "\n" + "\n\n".join(blocks) + "\n"

    # ── 查询 ────────────────────────────────────────────
    def _files_of(self, job_id: str) -> list[dict]:
        cur = self._state.get(job_id) or {}
        files = cur.get("files")
        if files:
            return files
        out_dir = self._dir(job_id)
        found = []
        if out_dir.is_dir():
            for p in sorted(out_dir.iterdir()):
                if p.is_file() and (p.name.startswith(PREFIX) or p.name == REPORT_FILE):
                    found.append({"kind": p.suffix.lstrip(".") or "file",
                                  "name": p.name, "path": str(p)})
        return found

    def _report(self, job_id: str) -> dict:
        """读精校报告，按 (mtime, size) 缓存解析结果。

        报告是 1~2 MB 的 JSON，解析一次三十毫秒；翻页读对照表、取精校正文、
        校准读段落都走这里，缓存按文件签名失效，重跑精校换文件后自然重读。
        返回的是缓存本体，调用方只读；要改动请先 copy。
        """
        path = self._dir(job_id) / REPORT_FILE
        try:
            st = path.stat()
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            self._report_cache.pop(job_id, None)
            return {}
        hit = self._report_cache.get(job_id)
        if hit and hit[0] == sig:
            return hit[1]
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        data = data if isinstance(data, dict) else {}
        self._report_cache[job_id] = (sig, data)
        return data

    def after_texts(self, job_id: str) -> dict[int, str]:
        """pid → 精校后正文。一次拿全量，供面试素材与英文校准取精校文本。

        原来调用方走 rows() 分页：每页都重新解析整份报告，还逐行算句子 diff，
        五千段要翻四页，进页面白等一百多毫秒，且算出来的 diff 根本没人用。
        """
        out: dict[int, str] = {}
        rows = self._rows.get(job_id) or []
        if not rows:
            rows = self._report(job_id).get("rows") or []
        for r in rows:
            if not isinstance(r, dict):
                continue
            pid = _pid_of(r.get("pid"))
            text = str(r.get("after") or "").strip()
            if pid and text:
                out[pid] = text
        return out

    def status(self, job_id: str) -> dict:
        self._restore(job_id)
        with self._lock:
            cur = dict(self._state.get(job_id) or {})
        if not cur:
            exists = self.has_polish(job_id)
            return {"status": "done" if exists else "idle", "percent": 100.0 if exists else 0.0,
                    "step": "", "error": "", "exists": exists}
        cur["exists"] = self.has_polish(job_id)
        if cur.get("status") == "done" and not cur["exists"] and not cur.get("dry_run"):
            cur.update({"status": "idle", "percent": 0.0, "step": "", "error": ""})
        return cur

    def result(self, job_id: str, limit: int = RESULT_ROWS_DEFAULT,
               changed_only: bool = False) -> dict:
        self._job(job_id)
        st = self.status(job_id)
        rows = self._rows.get(job_id) or []
        report = {}
        if not rows:
            report = self._report(job_id)
            src = report.get("rows") or []
            rows = [{"pid": int(r.get("pid") or 0), "before": str(r.get("before") or ""),
                     "after": str(r.get("after") or ""),
                     "changed": str(r.get("before") or "").strip() != str(r.get("after") or "").strip(),
                     "fallback": False} for r in src if isinstance(r, dict)]
            fallback_pids = {int(f.get("pid") or 0) for f in (report.get("fallback") or [])
                             if isinstance(f, dict)}
            for r, src_row in zip(rows, src):
                # 新报告每行自带 fallback，旧报告没有就退回按 pid 集合判
                r["fallback"] = bool(src_row.get("fallback")) or r["pid"] in fallback_pids
        seg_total = len(rows)
        # 只列改动过的段：几千段原样保留的行堆在对照表里，把真正的改动淹掉了
        if changed_only:
            rows = [r for r in rows if r.get("changed") and not r.get("fallback")]
        # 对照行是分页取的，内部一次最多备 20000 行，够长的课程翻到头
        limit = max(1, min(int(limit or RESULT_ROWS_DEFAULT), ROWS_HARD_CAP))
        files = self._files_of(job_id)
        # 对照行只带「改过的句子」：整段照抄回去看两遍没意义
        view: list[dict] = []
        for r in rows[:limit]:
            item = dict(r)
            item["diffs"] = (sentence_diffs(r.get("before") or "", r.get("after") or "")
                             if r.get("changed") else [])
            view.append(item)
        return {
            "ok": True,
            "job_id": job_id,
            "status": st.get("status", "idle"),
            "percent": float(st.get("percent") or 0.0),
            "step": str(st.get("step") or ""),
            "error": str(st.get("error") or ""),
            "exists": bool(st.get("exists")),
            "level": str(st.get("level") or ""),
            "level_label": level_text(str(st.get("level") or "")),
            "dry_run": bool(st.get("dry_run")),
            "chars_before": int(st.get("chars_before") or report.get("chars_before") or 0),
            "chars_after": int(st.get("chars_after") or report.get("chars_after") or 0),
            "fallback": int(st.get("fallback") or report.get("fallback_count") or 0),
            # 旧任务的状态文件里没有 changed，就按对照行现数一遍
            "changed": int(st.get("changed") or report.get("changed_count")
                           or sum(1 for r in rows if r.get("changed"))),
            "suspicious": int(st.get("suspicious") or report.get("suspicious_count") or 0),
            "removed": int(report.get("removed_total") or 0),
            "removed_words": report.get("removed_words") or {},
            "chunks": int(st.get("chunks") or report.get("chunks") or 0),
            "elapsed": float(st.get("elapsed") or report.get("elapsed") or 0.0),
            "tokens": int(st.get("tokens") or report.get("tokens") or 0),
            "tokens_estimated": bool(st.get("tokens_estimated")
                                     or report.get("tokens_estimated")),
            "calls": int(st.get("calls") or report.get("calls") or 0),
            "model": str(st.get("model") or report.get("model") or ""),
            "files": files,
            "dir": str(self._dir(job_id)),
            "rows": view,
            "rows_total": len(rows),
            "segments_total": seg_total,
            "started_at": float(st.get("started_at") or 0.0),
            "finished_at": float(st.get("finished_at") or 0.0),
        }

    def rows(self, job_id: str, offset: int = 0, limit: int = 400,
             changed_only: bool = False) -> dict:
        data = self.result(job_id, limit=ROWS_HARD_CAP, changed_only=changed_only)
        rows = data.get("rows") or []
        offset = max(0, int(offset or 0))
        limit = max(1, min(int(limit or 400), 1000))
        return {"ok": True, "job_id": job_id, "offset": offset,
                "total": len(rows), "rows": rows[offset:offset + limit]}

    def report(self, job_id: str) -> dict:
        self._job(job_id)
        # 复制一份再摘 rows：_report 现在返回缓存本体，就地 pop 会把缓存改成没有 rows 的版本
        data = dict(self._report(job_id))
        if not data:
            return {"ok": False, "job_id": job_id, "message": t("还没有精校报告")}
        data.pop("rows", None)
        data["ok"] = True
        return data

    def tasks(self, ids: list[str]) -> dict:
        out = []
        for job_id in ids:
            job_id = str(job_id or "").strip()
            if not job_id:
                continue
            st = self.status(job_id)
            out.append({
                "job_id": job_id,
                "status": str(st.get("status") or "idle"),
                "percent": float(st.get("percent") or 0.0),
                "step": str(st.get("step") or ""),
                "error": str(st.get("error") or ""),
                "exists": bool(self.has_polish(job_id)),
                "level": str(st.get("level") or ""),
                "dry_run": bool(st.get("dry_run")),
                "chars_before": int(st.get("chars_before") or 0),
                "chars_after": int(st.get("chars_after") or 0),
                "fallback": int(st.get("fallback") or 0),
                "elapsed": float(st.get("elapsed") or 0.0),
                "tokens": int(st.get("tokens") or 0),
                "tokens_estimated": bool(st.get("tokens_estimated")),
                "position": self._queue_position(job_id) if st.get("status") == "queued" else 0,
            })
        return {"ok": True, "tasks": out}

    # ── 精校稿段落的读写（供替换链同步）─────────────────
    def _polish_base(self, job) -> str:
        stem = os.path.splitext(os.path.basename(
            str(getattr(job, "source_path", "") or "")))[0][:40]
        return PREFIX + (stem or "transcript")

    def _polish_json(self, job) -> Path:
        """精校稿真身是 verbose.json：{base}.json 只有正文段落，没有时间轴。"""
        d = self._dir(job.id)
        base = self._polish_base(job)
        for name in (f"{base}.verbose.json", f"{base}.verbose_json", f"{base}.json"):
            p = d / name
            if p.exists():
                return p
        return d / f"{base}.verbose.json"

    def polished_segments(self, job_id: str) -> Optional[dict]:
        """取精校稿段落：{"base", "level", "segments"}；没有精校稿返回 None。

        段序与 Job.segments 一一对应（精校按 pid 逐段改写，段数不变），
        替换链据此把同一批改动落到精校正文上。
        """
        if not self.has_polish(job_id):
            return None
        job = self._store.peek(job_id)
        if job is None:
            return None
        segs = self._read_polish_segs(self._polish_json(job))
        if not segs:
            # 旧产物没有 verbose.json：退回报告里的精校正文，时间轴按序号对齐原文
            orig = list(getattr(job, "segments", None) or [])
            for i, row in enumerate((self._report(job_id) or {}).get("rows") or []):
                if not isinstance(row, dict):
                    continue
                base = orig[i] if i < len(orig) else None
                segs.append(Segment(
                    start=float(getattr(base, "start", 0.0) or 0.0),
                    end=float(getattr(base, "end", 0.0) or 0.0),
                    text=str(row.get("after") or ""),
                    speaker=getattr(base, "speaker", None),
                    confidence=getattr(base, "confidence", None)))
        if not segs:
            return None
        report = self._report(job_id) or {}
        level = str(report.get("level") or (self._state.get(job_id) or {}).get("level")
                    or PP.DEFAULT_LEVEL)
        return {"base": self._polish_base(job), "level": level, "segments": segs}

    @staticmethod
    def _read_polish_segs(path: Path) -> list:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        rows = data.get("segments") if isinstance(data, dict) else None
        out = []
        for raw in rows or []:
            if not isinstance(raw, dict):
                continue
            out.append(Segment(start=float(raw.get("start") or 0.0),
                               end=float(raw.get("end") or 0.0),
                               text=str(raw.get("text") or ""),
                               speaker=raw.get("speaker"),
                               confidence=raw.get("confidence")))
        return out

    def write_segments(self, job_id: str, segments, level: str = "",
                       note: str = "") -> dict:
        """把精校稿整体换成新段落，重建全部格式，报告里的精校正文一起跟着改。

        替换链改完原文后调这里：精校版与面试素材读的是同一份 rows，
        不同步就会出现「原文改了、精校版和素材还是旧的」。
        """
        job = self._store.peek(job_id)
        out_dir = self._dir(job_id)
        if job is None or not segments or not out_dir.is_dir():
            return {}
        base = self._polish_base(job)
        report = self._report(job_id) or {}
        lv = level or str(report.get("level") or PP.DEFAULT_LEVEL)
        segs = []
        for s in segments:
            if isinstance(s, Segment):
                segs.append(s)
                continue
            segs.append(Segment(start=float(getattr(s, "start", 0.0) or 0.0),
                                end=float(getattr(s, "end", 0.0) or 0.0),
                                text=str(getattr(s, "text", "") or ""),
                                speaker=getattr(s, "speaker", None),
                                confidence=getattr(s, "confidence", None)))
        seg_dicts = [s.__dict__ for s in segs]
        text = "\n".join(s.text for s in segs if s.text)
        header = t("本结果由 LLM 精校（{level}档）所得，原始转写见同目录未加前缀的文件",
                   level=level_text(lv))
        cache = {"json": {"text": text, "segments": seg_dicts},
                 "text": text, "segments": seg_dicts}
        files = 0
        try:
            files = fmt.build_all_formats(cache, base, str(out_dir), header)
        except Exception as e:  # noqa: BLE001 格式重建失败不该吞掉正文
            log.warning("精校版格式重建失败 job=%s：%s", job_id, e, exc_info=True)
        try:
            (out_dir / f"{base}.md").write_text(
                self._build_md([(i + 1, s.text) for i, s in enumerate(segs)],
                               level_text(lv),
                               os.path.splitext(base)[0].replace(PREFIX, "").strip() or job_id),
                encoding="utf-8")
        except OSError:
            log.warning("精校版 Markdown 重写失败 job=%s", job_id, exc_info=True)
        changed = self._sync_report(job_id, segs, note=note)
        return {"files": files, "chars": sum(len(s.text) for s in segs),
                "segments": len(segs), "changed": changed}

    def _sync_report(self, job_id: str, segs: list, note: str = "") -> int:
        """报告 rows.after 跟着新段落走，字数与改动段数同步重算。

        面试素材走 after_texts 读的就是这份 rows，不更新等于精校版改了、
        素材还是旧的。字数口径与 _write 一致：逐段 len 相加，不算换行。
        """
        path = self._dir(job_id) / REPORT_FILE
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return 0
        rows = report.get("rows") if isinstance(report, dict) else None
        if not isinstance(rows, list):
            return 0
        by_pid = {i + 1: s.text for i, s in enumerate(segs)}
        changed = 0
        chars = 0
        for row in rows:
            if not isinstance(row, dict):
                continue
            new = by_pid.get(_pid_of(row.get("pid")))
            if new is None:
                continue
            row["after"] = new
            chars += len(new)
            if str(row.get("before") or "").strip() != new.strip():
                changed += 1
        before = int(report.get("chars_before") or 0)
        report.update({"chars_after": chars,
                       "ratio": round(chars / before, 4) if before else 0.0,
                       "changed_count": changed, "swapped_at": time.time()})
        if note:
            report["swapped_by"] = note
        try:
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            log.warning("精校报告同步失败 job=%s", job_id, exc_info=True)
            return 0
        self._report_cache.pop(job_id, None)
        return changed

    def snapshot_for_swap(self, job_id: str, segments) -> bool:
        """替换链第一次改精校稿前留原样快照，撤销时用它回滚。只存第一次。"""
        path = self._dir(job_id) / SWAP_UNDO_FILE
        if path.exists():
            return False
        payload = {"job_id": job_id, "created_at": time.time(),
                   "level": str((self._report(job_id) or {}).get("level") or ""),
                   "segments": [s.__dict__ for s in segments]}
        try:
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            log.warning("精校快照写入失败 job=%s", job_id, exc_info=True)
            return False
        return True

    def restore_swap(self, job_id: str) -> int:
        """撤销替换链对精校稿的改动，返回恢复的段数；没有快照返回 0。"""
        path = self._dir(job_id) / SWAP_UNDO_FILE
        if not path.exists():
            return 0
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return 0
        segs = []
        for raw in (data.get("segments") or []) if isinstance(data, dict) else []:
            if not isinstance(raw, dict):
                continue
            segs.append(Segment(start=float(raw.get("start") or 0.0),
                                end=float(raw.get("end") or 0.0),
                                text=str(raw.get("text") or ""),
                                speaker=raw.get("speaker"),
                                confidence=raw.get("confidence")))
        if not segs:
            try:
                path.unlink()
            except OSError:
                pass
            return 0
        self.write_segments(job_id, segs, level=str(data.get("level") or ""),
                            note="replace-undo")
        try:
            path.unlink()
        except OSError:
            log.warning("精校快照清理失败 job=%s", job_id, exc_info=True)
        return len(segs)

    def has_polish(self, job_id: str) -> bool:
        """只认带前缀的成品：试跑留下的 polish_state.json 不算有精校版。"""
        out_dir = self._dir(job_id)
        try:
            if not out_dir.is_dir():
                return False
            for p in out_dir.iterdir():
                if p.is_file() and p.name.startswith(PREFIX):
                    return True
        except OSError:
            return False
        return False

    def delete(self, job_id: str) -> dict:
        self._job(job_id)
        with self._lock:
            cur = self._state.get(job_id) or {}
            if cur.get("status") in ("running", "queued") or job_id in self._queue:
                raise PolishBusy(t("正在精校，先取消再删除"))
        removed = []
        out_dir = self._dir(job_id)
        if out_dir.is_dir():
            for p in sorted(out_dir.iterdir()):
                if not p.is_file():
                    continue
                try:
                    p.unlink()
                    removed.append(str(p))
                except OSError:
                    log.warning("精校产物删除失败：%s", p)
            try:
                out_dir.rmdir()
            except OSError:
                pass
        with self._lock:
            self._state.pop(job_id, None)
            self._rows.pop(job_id, None)
            self._last_save.pop(job_id, None)
            self._cancel.pop(job_id, None)
        return {"ok": True, "job_id": job_id, "count": len(removed), "removed": removed}


_service: Optional[PolishService] = None
_service_lock = threading.Lock()


def get_polish_service() -> PolishService:
    global _service
    if _service is None:
        with _service_lock:
            if _service is None:
                _service = PolishService()
    return _service
