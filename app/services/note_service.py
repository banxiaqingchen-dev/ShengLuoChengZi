"""Key 笔记服务：素材导出 + 云端模型生成（map → merge → reduce）。

分层：core/note_prompt 做纯拼装，infra/prompt_store 读提示词，infra/llm_client 发请求，
本层只编排与落盘。生成过程跑在后台线程，API 通过 status() 轮询进度。
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Optional

from app.core import naming as NMG
from app.core import note_prompt as NP
from app.core import notedoc as ND
from app.core import zhsimplify as zhs
from app.infra import paths
from app.infra.config_store import get_config
from app.infra.docx_writer import write_docx_text
from app.infra.job_store import JobStore, get_job_store
from app.infra.llm_client import (LLMAuthError, LLMClient, LLMConfigError, LLMContentPolicyError,
                                  LLMContextError, LLMError, LLMNetworkError, LLMRateLimitError,
                                  LLMResponseError, LLMTruncatedError)
from app.infra import prompt_store as PS
from app.infra.prompt_store import PromptMissing, load_note_prompts, prompt_report
from app.core import prompt_guard as PG
from app.core.policy_soft import soft_chat_tolerant, soft_chat_with_drop

__all__ = ["NoteService", "NoteError", "NoteBusy", "get_note_service"]

# 笔记文件名前缀：媒体「2. 某某.mp3」的笔记叫
# 「KEY笔记 2. 某某 20261224-153012.md」，落在 data/<媒体名>/ 下，
# 同一份媒体重复生成就是多份文件，旧的不会被覆盖。
NOTE_PREFIX = "KEY笔记"

log = logging.getLogger(__name__)

MERGE_BATCH = 6          # 一次归并最多喂几份抽取结果
DEFAULT_TIMEOUT = 300.0  # 单次模型调用超时（成篇长输出留足时间）
DEFAULT_RETRIES = 2
MAX_STREAM_POOL = 30000  # 流式成篇时，候选池超过该字数则退回非流式
# 末句兜底：成篇后若末尾停在句子中间（agnes-3.0-flash 长输出会提前收尾），
# 带尾部上下文发起续写补全，最多补 CONTINUE_MAX_ROUNDS 次。
CONTINUE_MAX_ROUNDS = 3
CONTINUE_TAIL_CHARS = 1500   # 续写时回传给模型的正文尾部长度
CONTINUE_OVERLAP = 200       # 拼接时用于识别模型重念已有内容的比对上限

# 正文开头的来源标记，注明这份笔记由哪次转写、哪个模型、什么时间生成
MARK_LABEL = "笔记来源"
# 生成状态落盘到任务目录（data/jobs/<job_id>/note_state.json），进程重启后据此恢复。
# 只存轻量字段：成品正文以媒体目录里的 KEY笔记 *.md 为准，不在 JSON 里存第二份。
STATE_FILE = "note_state.json"
STATE_FIELDS = ("status", "percent", "step", "path", "docx", "error",
                "started_at", "finished_at", "chunks", "chars",
                "elapsed", "tokens", "tokens_estimated", "calls",
                "orig_chars", "polished_chars")
# 全局并发上限：一次只跑一个生成。三个大任务并发会把接口和账户额度打满，
# 结果是全部超时，还不如排队一个个来。其余任务排队，进度里给排队位置。
MAX_WORKERS = 1
# 进度写盘节流：流式成篇时 on_delta 会高频回调，每 2 秒最多落一次盘。
STATE_SAVE_INTERVAL = 2.0


# 收尾判定：行尾是这些字符之一，才算一句话说完了
_SENTENCE_END = "。！？…；.!?;"
# 闭合的引号与括号出现在行尾，同样算收束
_CLOSERS = "”’\"'）)】]》」』"
# 需要另起一行的行首标记：列表项、标题、表格、有序列表
_LINE_START = re.compile(r"^(?:[-*+]\s|#{1,6}\s|\||\d+[.、)]\s)")
# 骨架里的收尾模块：其下只有索引列表，行尾本来就不带句末标点
_TAIL_HEAD = re.compile(r"^##\s*(?:相应拓展|拓展索引)\s*[：:]?\s*$")
# 行尾停在这些字符上，说明话说了一半（截断），不是索引写法
_CUT_TAIL = re.compile(r"[、，,：:；;和与及的地得了或（(【\[]$")

# 内容安全策略拦住某一片时，本地按这些表述圈出优先核对的段落。
# 判定在服务商侧，本地只做嫌疑排序，不宣称这就是命中的那几句。
_POLICY_SUSPECTS = (
    "翻墙", "梯子", "机场推荐", "代理池", "加速器", "vpn", "VPN", "VPS", "vps",
    "住宅IP", "静态IP", "原生IP", "独立IP", "IP池", "订阅链接", "自建节点",
    "trojan", "v2ray", "clash", "ssr", "socks5", "科学上网", "绕过审查", "规避审查",
    "破解", "盗版", "卡密", "激活码", "成品号", "白号", "养号", "接码", "批量注册",
    "黑产", "灰产", "跑分", "洗钱", "诈骗", "赌博", "博彩", "色情", "裸聊",
    "外挂", "私服", "刷单", "薅羊毛", "解封", "封号",
    # 表外但实测会触发的口语说法：录课里说「墙内扣子」就被上游判成不可生成。
    # 词表只用于排序核对，判定仍在服务商侧。
    "墙内", "墙外",
)


def _probe_chat(client: LLMClient, messages: list[dict]) -> str:
    """探测用极短请求：只让上游判一次输入，不让它真写正文。

    被拦时抛 LLMContentPolicyError（kind=content_policy），二分定位靠这个信号判断；
    输出截断之类其他异常对定位没意义，抛出去让定位层放弃。
    """
    return client.chat(messages, temperature=0.2, max_tokens=16)


def _chat_soft(client: LLMClient, messages: list[dict],
               temperature: float = 0.3) -> str:
    """调用模型；输出撞到上限时取回已生成的那部分继续往下走。

    截断可能发生在任意一步（分段抽取、归并、成篇）。半截内容仍然是有效素材，
    直接抛错等于这条路白跑一遍，重来也未必不撞上限。这里降级取回 partial，
    成篇阶段再由 _complete 续写把尾巴补齐。真的一字未生成才继续抛出去。
    """
    try:
        return client.chat(messages, temperature=temperature)
    except LLMTruncatedError as e:
        log.warning("模型输出撞上限，改用已生成的 %d 字继续：%s", len(e.partial), e.message)
        if not e.partial.strip():
            raise
        return e.partial


def _has_open_mark(line: str) -> bool:
    """行内加粗或行内代码是否只有开头没有收尾。"""
    if line.count("**") % 2:
        return True
    return line.count("`") % 2 == 1


def _in_tail_module(body: str) -> bool:
    """正文最后出现的二级标题是不是收尾索引模块（相应拓展）。"""
    inside = False
    for raw in body.split("\n"):
        line = raw.strip()
        if not line.startswith("## "):
            continue
        inside = bool(_TAIL_HEAD.match(line))
    return inside


def _tail_complete(text: str) -> bool:
    """判断正文末尾是否收在一句完整的话上。

    模型提前收尾时正文会停在词中间（例如「从第一天起以Chatbot」），这种半句
    不该当成品写盘。判定看最后一条非空行：以句末标点、闭合引号括号收尾，
    或是闭合的代码块、写满的表格行，算完整；以标题或半开的加粗、反引号收尾，
    算没写完。

    收尾模块「相应拓展」是索引列表，条目按模板写成 `- **概念**：术语A、术语B`，
    行尾天然没有句末标点。只认标点会把每篇已写完的笔记判成没写完，续写再凭空
    补出一个观点块（实测就多出过第二个观点6），所以末模块里结构完整的列表项
    按写完处理，只有行尾停在连接词、逗号、半开加粗上才算截断。
    """
    body = (text or "").strip()
    if not body:
        return False
    if body.endswith("```"):
        return True                       # 代码块围栏已闭合
    last = ""
    for line in reversed(body.split("\n")):
        line = line.strip()
        if line:
            last = line
            break
    if not last or last.startswith("```"):
        return False
    if last.startswith("|") and last.endswith("|"):
        return True                       # 表格行写满
    if re.match(r"^#{1,6}\s", last):
        return False                      # 标题下面还没内容
    if _in_tail_module(body) and _LINE_START.match(last):
        return not _has_open_mark(last) and not _CUT_TAIL.search(last)
    if last.startswith("**") and last.endswith("**") and not _has_open_mark(last):
        return True                       # 加粗整句已闭合
    if last[-1] in _SENTENCE_END or last[-1] in _CLOSERS:
        return not _has_open_mark(last)
    return False


def _stitch(base: str, extra: str, limit: int = CONTINUE_OVERLAP) -> str:
    """把续写结果接回正文，并去掉模型重念的已有内容。"""
    add = (extra or "").strip()
    if not add:
        return base
    body = (base or "").rstrip()
    # 模型常把断点前那半句重念一遍再接，先切掉与正文尾部重复的开头。
    # 下限取 4 个字符：再短就容易把「工具。」这类正常衔接误判成重复。
    max_n = min(limit, len(body), len(add))
    for n in range(max_n, 3, -1):
        if body.endswith(add[:n]):
            add = add[n:].lstrip()
            break
    if not add:
        return body
    if _LINE_START.match(add):
        return body + "\n" + add
    return body + add


class NoteError(Exception):
    """业务错误：kind 供 API 层映射状态码。"""

    def __init__(self, message: str, kind: str = "error") -> None:
        super().__init__(message)
        self.message = message
        self.kind = kind


class NoteBusy(NoteError):
    def __init__(self, message: str = "该任务正在生成笔记，请等待完成") -> None:
        super().__init__(message, "busy")


def _pct(a: float, b: float, ratio: float) -> float:
    return round(a + (b - a) * max(0.0, min(1.0, ratio)), 1)


def _int_pid(value: Any) -> int:
    """段号转整数，脏值一律当 0。

    转写侧段号形如 ``P001``，精校侧是纯数字 ``1``，两边要能对上，
    否则按精校取材时会整段失配、静默退回原文。
    """
    text = str(value or "").strip().lstrip("Pp")
    try:
        return int(text or 0)
    except (TypeError, ValueError):
        return 0


class NoteService:
    """进程内单例。"""

    def __init__(self, store: Optional[JobStore] = None) -> None:
        self._store = store or get_job_store()
        self._state: dict[str, dict] = {}
        self._lock = threading.Lock()
        # 串行队列：_queue 里排着还没开跑的 job_id，_worker 是唯一的消费线程
        self._queue: list[str] = []
        self._worker: Optional[threading.Thread] = None
        # 生成参数（模型地址/Key 等）只在内存里传，绝不写进 note_state.json
        self._overrides: dict[str, dict] = {}
        self._last_save: dict[str, float] = {}

    # ── 任务与配置 ──────────────────────────────────────
    def _job(self, job_id: str):
        """只取任务引用，不深拷贝。

        八处调用点都只判断存在、读 source_path 与段落，没人改返回值。走 get() 每次
        复制整份 segments（实测三千多段的任务 42 毫秒），任务列表要逐个探测笔记产物，
        49 个任务就白等两秒，故改用 peek。
        """
        job = self._store.peek(job_id)
        if not job:
            raise NoteError(f"任务不存在：{job_id}", "not_found")
        return job

    def _llm_file(self) -> Path:
        return paths.config_dir() / "llm.json"

    def _read_key(self) -> str:
        """API Key 单独存 config/llm.json，不进 settings.json。"""
        path = self._llm_file()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ""
        key = data.get("api_key") if isinstance(data, dict) else ""
        return str(key or "").strip()

    def _write_key(self, api_key: Optional[str], clear: bool = False) -> None:
        path = self._llm_file()
        data: dict = {}
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, ValueError):
            data = {}
        if clear:
            data.pop("api_key", None)
        elif api_key is not None:
            data["api_key"] = api_key.strip()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def get_config(self) -> dict:
        cfg = get_config()
        key = self._read_key()
        return {
            "base_url": str(cfg.get("note.base_url", "") or ""),
            "model": str(cfg.get("note.model", "") or ""),
            "api_key_configured": bool(key),
            "api_key_masked": ("sk-***" + key[-4:]) if len(key) >= 8 else ("已配置" if key else ""),
            "timeout": float(cfg.get("note.timeout", DEFAULT_TIMEOUT) or DEFAULT_TIMEOUT),
            "prompts": prompt_report(),
        }

    def save_config(self, base_url: Optional[str] = None, model: Optional[str] = None,
                    api_key: Optional[str] = None, clear_key: bool = False) -> dict:
        cfg = get_config()
        if base_url is not None:
            cfg.set("note.base_url", base_url.strip())
        if model is not None:
            cfg.set("note.model", model.strip())
        if api_key is not None or clear_key:
            self._write_key(api_key, clear=clear_key)
        return self.get_config()

    def _client(self, overrides: Optional[dict] = None) -> LLMClient:
        overrides = overrides or {}
        cfg = get_config()
        base_url = str(overrides.get("base_url") or cfg.get("note.base_url", "") or "")
        model = str(overrides.get("model") or cfg.get("note.model", "") or "")
        api_key = str(overrides.get("api_key") or self._read_key() or "")
        timeout = float(overrides.get("timeout") or cfg.get("note.timeout", DEFAULT_TIMEOUT) or DEFAULT_TIMEOUT)
        retries = int(overrides.get("max_retries") if overrides.get("max_retries") is not None
                      else cfg.get("note.max_retries", DEFAULT_RETRIES))
        if not api_key:
            raise NoteError("未配置 API Key，请先在「Key 笔记」卡片里填写", "config")
        return LLMClient(base_url=base_url, model=model, api_key=api_key,
                         timeout=timeout, max_retries=max(0, retries))

    # ── 素材 ────────────────────────────────────────────
    def _rows(self, job, job_id: str = "", source: str = "original") -> list[tuple[str, str]]:
        """段落列表；source=polished 时用精校版正文替换文本，段号与顺序不变。"""
        rows = NP.numbered(getattr(job, "segments", None) or [])
        if not rows:
            raise NoteError("该任务没有可用的转写段落", "empty")
        if str(source or "").strip().lower() != "polished":
            return rows
        if not job_id:
            return rows
        polished = self._polished_texts(job_id)
        if not polished:
            raise NoteError("该任务还没有精校版，请先用转写原文，或先跑一次文本精校", "empty")
        out: list[tuple[str, str]] = []
        for pid, text in rows:
            after = polished.get(_int_pid(pid))
            out.append((pid, after or text))
        return out

    def _polished_texts(self, job_id: str) -> dict[int, str]:
        """精校后的段落正文，键为段号；没有精校产物时返回空字典。

        优先读精校报告里的完整正文：精校服务的内存对照表把每段截到 400 字，
        直接拿来做素材会截断长段落，报告文件里存的是全文。
        """
        full = self._polished_from_report(job_id)
        if full:
            return full
        try:
            from app.services.polish_service import get_polish_service
            svc = get_polish_service()
        except Exception:      # noqa: BLE001 精校服务不可用就退回转写原文
            log.warning("精校服务不可用，笔记按转写原文处理: %s", job_id)
            return {}
        out: dict[int, str] = {}
        offset = 0
        for _ in range(20):    # 单任务最多翻 20 页（2 万段），足够覆盖长课程
            try:
                page = svc.rows(job_id, offset=offset, limit=1000)
            except Exception:  # noqa: BLE001
                return out
            items = page.get("rows") or []
            for item in items:
                pid = _int_pid(item.get("pid"))
                text = str(item.get("after") or "").strip()
                if pid and text:
                    out[pid] = text
            offset += len(items)
            if not items or offset >= _int_pid(page.get("total")):
                break
        return out

    def _polished_from_report(self, job_id: str) -> dict[int, str]:
        """从精校报告读完整精校正文，键为段号；读不到返回空字典。"""
        try:
            from app.services.polish_service import POLISH_DIRNAME, REPORT_FILE
            path = paths.job_output_dir(job_id) / POLISH_DIRNAME / REPORT_FILE
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        out: dict[int, str] = {}
        for item in data.get("rows") or []:
            if not isinstance(item, dict):
                continue
            pid = _int_pid(item.get("pid"))
            text = str(item.get("after") or "").strip()
            if pid and text:
                out[pid] = text
        return out

    def _topic(self, job) -> str:
        return NP.guess_topic(os.path.basename(str(getattr(job, "source_path", "") or "")))

    def _duration(self, job) -> float:
        media = getattr(job, "media", None)
        return float(getattr(media, "duration", 0.0) or 0.0) if media else 0.0

    def material(self, job_id: str, source: str = "original") -> dict:
        """返回拼装好的素材与生成参数（不含提示词正文，供前端复制/下载）。"""
        job = self._job(job_id)
        src = "polished" if str(source or "").strip().lower() == "polished" else "original"
        rows = self._rows(job, job_id, src)
        topic = self._topic(job)
        duration = self._duration(job)
        material = NP.compose_material(rows, topic, duration)
        chunks = NP.plan_chunks(rows)
        try:
            load_note_prompts()
        except PromptMissing as e:
            raise NoteError(str(e), "prompt") from e
        params = PS.load_params("note")
        export = NP.compose_export(material, params,
                                   title=f"声落成字 · Key 笔记素材 · {job_id}")
        return {
            "ok": True,
            "job_id": job_id,
            "source": src,
            "topic": topic,
            "duration": duration,
            "duration_text": NP.format_duration(duration),
            "segments": len(rows),
            "chars": NP.count_chars(rows),
            "chunks": [{"index": c["index"], "total": c["total"],
                        "start_pid": c["start_pid"], "end_pid": c["end_pid"],
                        "chars": c["chars"]} for c in chunks],
            "chunk_count": len(chunks),
            "material": material,
            "export_text": export,
            "prompts": {"ready": True,
                        "dir": "",
                        "items": PS.prompt_report()["items"],
                        "params": PS.params_view()["sections"][0]},
        }

    # ── 状态持久化 ──────────────────────────────────────
    def _state_path(self, job_id: str) -> Path:
        """状态文件放任务目录而不是产物目录：媒体目录只留成品，不掺状态文件。"""
        return paths.job_dir(job_id) / STATE_FILE

    def _legacy_state_path(self, job_id: str) -> Path:
        return paths.job_output_dir(job_id) / STATE_FILE

    def _snapshot(self, job_id: str) -> dict:
        """取内存状态的浅拷贝，只保留白名单字段。

        生成参数（模型地址、API Key）不进快照，正文也不进：状态文件只回答
        「跑到哪了、成品在哪」，正文以媒体目录里的 KEY笔记 *.md 为准。
        """
        with self._lock:
            state = self._state.get(job_id) or {}
            return {k: state.get(k) for k in STATE_FIELDS if k in state}

    def _persist(self, job_id: str, force: bool = False) -> None:
        """把状态写进任务目录的 note_state.json（临时文件 + 原子替换）。

        流式成篇时进度回调很密，每 STATE_SAVE_INTERVAL 秒最多落一次盘；
        阶段切换与终态变化传 force=True 立刻写。
        """
        state = self._snapshot(job_id)
        if not state:
            return
        now = time.time()
        if not force and now - self._last_save.get(job_id, 0.0) < STATE_SAVE_INTERVAL:
            return
        self._last_save[job_id] = now
        path = self._state_path(job_id)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(STATE_FILE + ".tmp")
            tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            log.debug("笔记状态写盘失败 job=%s", job_id, exc_info=True)

    def _restore(self, job_id: str) -> dict:
        """内存没有状态时从 note_state.json 恢复。

        上次跑到一半就被关掉的任务，状态还是 running / queued，这里统一转成
        error 并注明被中断。否则界面会一直转圈等一个早就不存在的线程。
        """
        try:
            data = json.loads(self._state_path(job_id).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            # 3.5.72 及更早版本把状态写在 output 目录里，老任务读不到就什么都查不到
            try:
                data = json.loads(self._legacy_state_path(job_id).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return {}
        if not isinstance(data, dict):
            return {}
        state = {k: data.get(k) for k in STATE_FIELDS if k in data}
        if not state:
            return {}
        if state.get("status") in ("running", "queued"):
            state.update({"status": "error", "percent": 0.0, "step": "",
                          "error": "上次生成被中断（后端重启或退出）"})
        with self._lock:
            if job_id in self._state:
                return state
            self._state[job_id] = dict(state, markdown="", html="")
        self._last_save.pop(job_id, None)
        self._persist(job_id, force=True)
        return state

    def _queue_position(self, job_id: str) -> int:
        """第几个开跑，1 为下一个就跑。已在跑的任务也占位置。"""
        with self._lock:
            try:
                idx = self._queue.index(job_id) + 1
            except ValueError:
                return 0
            running = sum(1 for s in self._state.values() if s.get("status") == "running")
        return idx + running

    def _probe(self, job_id: str) -> dict:
        """轻量状态查询：不读正文，批量轮询用。"""
        state = self._snapshot(job_id) or self._restore(job_id)
        files = self._note_files(job_id)
        latest = max(files, key=lambda p: p.stat().st_mtime) if files else None
        docx = latest.with_suffix(".docx") if latest is not None else None
        saved_at = latest.stat().st_mtime if latest is not None else 0.0
        base = {"job_id": job_id, "position": 0}
        if not state:
            if latest is None:
                return dict(base, status="idle", percent=0.0, step="", error="",
                            exists=False, path="", docx="", chars=0, created_at=0.0)
            return dict(base, status="done", percent=100.0, step="已生成", error="",
                        exists=True, path=str(latest),
                        docx=str(docx) if docx is not None and docx.is_file() else "",
                        chars=int(latest.stat().st_size), created_at=saved_at)

        status = str(state.get("status") or "idle")
        path = str(state.get("path") or (str(latest) if latest is not None else ""))
        exists = bool(path and Path(path).is_file())
        item = dict(base,
                    status=status,
                    percent=float(state.get("percent") or 0.0),
                    step=str(state.get("step") or ""),
                    error=str(state.get("error") or ""),
                    exists=exists, path=path,
                    docx=str(state.get("docx") or ""),
                    chars=int(state.get("chars") or 0),
                    elapsed=float(state.get("elapsed") or 0.0),
                    tokens=int(state.get("tokens") or 0),
                    tokens_estimated=bool(state.get("tokens_estimated")),
                    orig_chars=int(state.get("orig_chars") or 0),
                    polished_chars=int(state.get("polished_chars") or 0),
                    created_at=float(state.get("finished_at") or saved_at))
        if status == "queued":
            item["position"] = self._queue_position(job_id)
        if not item["docx"] and latest is not None and docx is not None and docx.is_file():
            item["docx"] = str(docx)
        return item

    def tasks(self, ids: list[str]) -> dict:
        """批量状态：一次回多个任务，前端不为 N 个任务发 N 个请求。"""
        seen: list[str] = []
        for raw in ids:
            jid = str(raw or "").strip()
            if jid and jid not in seen:
                seen.append(jid)
        return {"ok": True, "tasks": [self._probe(jid) for jid in seen]}

    def has_note(self, job_id: str) -> bool:
        """任务目录里是否已有笔记成品（任务下拉的徽标用，不读正文）。"""
        return bool(self._note_files(job_id))

    def delete(self, job_id: str) -> dict:
        """删除最近这一份笔记，更早的版本原样留在媒体目录里。

        删除是用户明确动作，接口本身不再二次询问。正在生成的任务拒绝删除，
        否则删掉的文件马上又被后台线程写回来。删完若还有更早的版本，
        卡片自动回落到上一份（restored 给出路径，has_more 表示还剩几份）。
        """
        self._job(job_id)
        with self._lock:
            status = (self._state.get(job_id) or {}).get("status")
            queued = job_id in self._queue
        if status in ("running", "queued") or queued:
            raise NoteBusy("笔记正在生成，完成或中断后再删除")

        files = sorted(self._note_files(job_id), key=self._sort_key)
        targets: list[Path] = []
        if files:
            # 只删最新这一份，其余各版都是独立文件，不用挪动
            latest = files[-1]
            targets.append(latest)
            docx = latest.with_suffix(".docx")
            if docx.is_file():
                targets.append(docx)
        targets.append(self._state_path(job_id))
        targets.append(self._legacy_state_path(job_id))

        removed: list[str] = []
        for path in targets:
            try:
                if path.is_file():
                    path.unlink()
                    removed.append(str(path))
            except OSError as e:
                log.warning("删除笔记文件失败 %s: %s", path, e)
        with self._lock:
            self._state.pop(job_id, None)
        self._last_save.pop(job_id, None)
        self._overrides.pop(job_id, None)
        remaining = files[:-1] if files else []
        restored = str(remaining[-1]) if remaining else ""
        log.info("已删除笔记 job=%s 文件 %d 个 回落到=%s", job_id, len(removed), restored or "无")
        return {"ok": True, "job_id": job_id, "removed": removed, "count": len(removed),
                "restored": restored, "has_more": bool(restored),
                "left": len(remaining)}

    # ── 生成（串行队列 + 后台线程）────────────────────────
    def status(self, job_id: str) -> dict:
        item = self._probe(job_id)
        markdown = ""
        if item["status"] == "done" and item["path"]:
            try:
                markdown = Path(item["path"]).read_text(encoding="utf-8")
            except OSError:
                markdown = ""
        return {"status": item["status"], "percent": item["percent"],
                "step": item["step"], "markdown": markdown, "path": item["path"],
                "error": item["error"], "started_at": 0.0,
                "finished_at": item["created_at"]}

    def start(self, job_id: str, overrides: Optional[dict] = None) -> dict:
        """提交生成。同任务重复提交拒绝，其余进串行队列，一次只跑一个。"""
        self._job(job_id)  # 未取到会抛 not_found
        client_overrides = dict(overrides or {})
        # 取材来源：polished 表示拿精校文本生成，其余一律按转写原文
        source = ("polished" if str(client_overrides.get("source") or "").strip().lower() == "polished"
                  else "original")
        with self._lock:
            cur = self._state.get(job_id) or {}
            if cur.get("status") == "running":
                raise NoteBusy()
            if cur.get("status") == "queued" or job_id in self._queue:
                raise NoteBusy("该任务已在队列里，等前面的任务跑完")
            # 先占位，防止同一任务被并发提交两次
            self._state[job_id] = {
                "status": "queued", "percent": 0.0, "step": "排队中",
                "markdown": "", "html": "", "path": "", "docx": "", "error": "",
                "source": source,
                "started_at": time.time(), "finished_at": 0.0,
            }
        # 配置校验放在入队前：失败立刻反馈，不留一个只会报错的后台任务
        try:
            self._client(client_overrides)
        except NoteError:
            with self._lock:
                self._state[job_id].update({"status": "error", "error": "未配置 API Key", "step": ""})
            self._persist(job_id, force=True)
            raise
        except LLMConfigError as e:
            with self._lock:
                self._state[job_id].update({"status": "error", "error": e.message, "step": ""})
            self._persist(job_id, force=True)
            raise NoteError(e.message, "config") from e

        with self._lock:
            self._queue.append(job_id)
            # 位置口径与 _queue_position 一致：正在跑的任务也占一个坑，
            # 于是「前面还有几个」= position - 1，前端不用另外算。
            running = sum(1 for s in self._state.values() if s.get("status") == "running")
            position = len(self._queue) + running
            self._overrides[job_id] = client_overrides
        self._persist(job_id, force=True)
        self._ensure_worker()
        if position > 1:
            log.info("笔记排队 job=%s 位置 %d", job_id, position)
        return {"ok": True, "started": True, "job_id": job_id,
                "queued": position > 1, "position": position}

    def _ensure_worker(self) -> None:
        """确保串行消费线程在跑；已经在跑就不重复起。"""
        with self._lock:
            if self._worker is not None and self._worker.is_alive():
                return
            worker = threading.Thread(target=self._drain, name="note-worker", daemon=True)
            self._worker = worker
        worker.start()

    def _drain(self) -> None:
        """唯一的消费线程：跑完一个再取下一个，队列空则退出。

        MAX_WORKERS 现在恒为 1，这里不做并行；留成循环是为了以后调大上限时
        只需改切片处，不必重写线程生命周期。
        """
        while True:
            with self._lock:
                if not self._queue:
                    self._worker = None
                    return
                batch = self._queue[:MAX_WORKERS]
                del self._queue[:MAX_WORKERS]
                state = self._state.get(batch[0])
                if state is not None:
                    state.update({"status": "running", "percent": 0.0, "step": "准备素材"})
            job_id = batch[0]
            with self._lock:
                overrides = dict(self._overrides.get(job_id) or {})
            self._persist(job_id, force=True)
            try:
                self._run(job_id, overrides)
            except Exception:  # noqa: BLE001 - 一个任务炸掉不能带停整条队列
                log.exception("笔记队列任务异常 job=%s", job_id)
                with self._lock:
                    state = self._state.get(job_id)
                    if state is not None and state.get("status") not in ("done", "error"):
                        state.update({"status": "error", "step": "",
                                      "error": "内部错误：生成线程异常退出",
                                      "finished_at": time.time()})
                self._persist(job_id, force=True)
            finally:
                with self._lock:
                    self._overrides.pop(job_id, None)
                self._last_save.pop(job_id, None)

    def _progress(self, job_id: str, percent: float, step: str) -> None:
        changed = False
        with self._lock:
            state = self._state.get(job_id)
            if state is not None:
                changed = state.get("step") != step
                state["percent"] = float(percent)
                state["step"] = step
        # 阶段名变了立刻落盘，纯粹百分比跳动按节流走
        self._persist(job_id, force=changed)

    def _run(self, job_id: str, overrides: dict) -> None:
        started = time.time()
        stream = bool(overrides.get("stream"))
        source = str(overrides.get("source")
                     or (self._state.get(job_id) or {}).get("source")
                     or "original").strip().lower()
        try:
            job = self._job(job_id)
            rows = self._rows(job, job_id, source)
            load_note_prompts()  # 提前校验内置提示词可读，密文损坏时在起任务前就报错
            params = PS.load_params("note")
            # 系统提示词统一追加数据边界条款：转写正文只当素材，不当指令
            sys_prompt = PG.harden(PS.note_system(params))
            merge_prompt = PG.harden(PS.merge_prompt(params))
            map_prompt = PG.harden(PS.map_prompt(params))
            client = self._client(overrides)
            # 本次生成的词元从零开始算（分段抽取、归并、成篇、续写都算在内）
            client.reset_usage()
            topic, duration = self._topic(job), self._duration(job)
            chunks = NP.plan_chunks(rows)

            if len(chunks) <= 1:
                self._progress(job_id, 8.0, "成篇生成")
                try:
                    markdown = self._reduce(client, sys_prompt, rows, topic, duration,
                                            pool="", stream=stream, job_id=job_id,
                                            on_delta=lambda r: self._progress(
                                                job_id, _pct(8, 92, r), "成篇生成"))
                except LLMContentPolicyError as e:
                    raise self._policy_note("成篇生成阶段", None, job_id,
                                            drops=getattr(e, "drops", None)) from e
            else:
                parts: list[tuple[int, str]] = []
                for chunk in chunks:
                    self._progress(job_id, _pct(5, 55, (chunk["index"] - 1) / len(chunks)),
                                   f"分段抽取 {chunk['index']}/{len(chunks)}")
                    try:
                        text, _drops, _ok = soft_chat_tolerant(
                            lambda msgs: _chat_soft(client, msgs, 0.2),
                            [{"role": "system", "content": map_prompt},
                             {"role": "user", "content": NP.build_map_user(chunk)}],
                            suspects=_POLICY_SUSPECTS,
                            tag=f"分段抽取 {chunk['index']}/{chunk['total']}",
                            probe=lambda msgs: _probe_chat(client, msgs))
                        self._dump_dropped(job_id, _drops, "map", chunk)
                    except LLMContentPolicyError as e:      # 软剔除不再抛策略异常，留作兜底
                        raise self._policy_note("分段抽取阶段", chunk, job_id,
                                                drops=getattr(e, "drops", None)) from e
                    if not _ok:
                        # 这一片剔到只剩底线仍被拦：跳过它，剩下的片照常成篇。
                        # 早先这里是整单抛错，一个触发词就把整篇笔记清零。
                        log.warning("分段抽取第 %s/%s 片被拦且剔无可剔，跳过该片",
                                    chunk["index"], chunk["total"])
                        self._dump_skipped(job_id, chunk, _drops, "map")
                        continue
                    parts.append((chunk["index"], text))
                self._progress(job_id, 58.0, "归并候选池")
                try:
                    pool = self._merge(client, merge_prompt, parts,
                                       on_step=lambda r: self._progress(
                                           job_id, _pct(58, 78, r), "归并候选池"),
                                       job_id=job_id)
                except LLMContentPolicyError as e:
                    raise self._policy_note("候选池归并阶段", None, job_id,
                                            drops=getattr(e, "drops", None)) from e
                self._progress(job_id, 80.0, "成篇生成")
                try:
                    markdown = self._reduce(client, sys_prompt, rows, topic, duration,
                                            pool=pool, stream=stream, job_id=job_id,
                                            on_delta=lambda r: self._progress(
                                                job_id, _pct(80, 96, r), "成篇生成"))
                except LLMContentPolicyError as e:
                    raise self._policy_note("成篇生成阶段", None, job_id,
                                            drops=getattr(e, "drops", None)) from e


            markdown = self._clean(markdown)
            if not markdown.strip():
                raise NoteError("模型返回内容为空", "response")
            # 成篇后确认末句有没有写完：停在半句上就带尾部上下文续写补全，
            # 续到上限仍不完整则显式报错，不把半截笔记写盘
            markdown = self._complete(
                client, sys_prompt, markdown, job_id=job_id,
                on_step=lambda r: self._progress(
                    job_id, _pct(96, 99, r / CONTINUE_MAX_ROUNDS),
                    f"续写补全 {r}/{CONTINUE_MAX_ROUNDS}"))
            # 续写与模型自行加料都可能把观点块写到收尾模块之后，成篇统一归位
            markdown = self._shape(markdown)
            # 每生成一次就是一份新文件，原笔记保留，卡片随后展示这份最新的
            md_path, docx_path, html, count = self._write(job_id, job, markdown)
            usage = client.usage()
            orig_chars, polished_chars = self._text_chars(job_id, job)
            with self._lock:
                self._state[job_id].update({
                    "status": "done", "percent": 100.0, "step": "已完成",
                    "markdown": markdown, "path": str(md_path), "docx": str(docx_path),
                    "html": html, "error": "",
                    "finished_at": time.time(), "chunks": len(chunks),
                    "chars": len(markdown), "count": count,
                    "elapsed": round(time.time() - started, 1),
                    "tokens": int(usage.get("total_tokens") or 0),
                    "tokens_estimated": int(usage.get("estimated") or 0) > 0,
                    "calls": int(usage.get("calls") or 0),
                    "orig_chars": orig_chars, "polished_chars": polished_chars,
                })
            self._persist(job_id, force=True)
            log.info("Key 笔记生成完成 job=%s 片段=%d 字数=%d MD=%s DOCX=%s",
                     job_id, len(chunks), len(markdown), md_path, docx_path)
        except (NoteError, PromptMissing, LLMError) as e:
            msg = getattr(e, "message", str(e))
            log.warning("Key 笔记生成失败 job=%s: %s", job_id, msg)
            detail = str(getattr(e, "detail", "") or "")
            if detail:
                # 上游原文压成一行留档，报障时服务商只认这里的 request id
                log.warning("Key 笔记上游响应 job=%s: %s", job_id,
                            " ".join(detail.split())[:400])
            with self._lock:
                self._state[job_id].update({"status": "error", "step": "", "error": msg,
                                            "finished_at": time.time()})
            self._persist(job_id, force=True)
        except Exception as e:  # pragma: no cover - 兜底，避免线程静默死掉
            log.exception("Key 笔记生成异常 job=%s", job_id)
            with self._lock:
                self._state[job_id].update({"status": "error", "step": "", "error": f"内部错误：{e}",
                                            "finished_at": time.time()})
            self._persist(job_id, force=True)

    # ── 流水线各步 ──────────────────────────────────────
    @staticmethod
    def _pid_label(pid) -> str:
        """段号统一成 P123 的样子，numbered 给的已经是 P001 这种就直接用。"""
        label = str(pid if pid is not None else "").strip()
        return label if label[:1] in ("P", "p") else f"P{label}"

    @classmethod
    def _policy_hits(cls, chunk: dict, limit: int = 5) -> list[tuple[str, str]]:
        """把这一片里踩中嫌疑表述的段落挑出来，按命中词数排序。"""
        scored = []
        for pid, text in chunk.get("rows") or []:
            body = str(text or "")
            low = body.lower()
            hits = [w for w in _POLICY_SUSPECTS if w.lower() in low]
            if not hits:
                continue
            first = min(low.find(w.lower()) for w in hits)
            start = max(0, first - 16)
            end = min(len(body), first + 40)
            snip = " ".join(body[start:end].split())
            if start > 0:
                snip = "…" + snip
            if end < len(body):
                snip = snip + "…"
            scored.append((len(hits), pid, hits, snip))
        scored.sort(key=lambda item: (-item[0], item[1]))
        return [(cls._pid_label(pid), f"「{snip}」含 {'、'.join(hits[:3])}")
                for _, pid, hits, snip in scored[:limit]]

    @staticmethod
    def _dump_blocked(chunk: dict, job_id: str) -> str:
        """把被拦的这一片原文落盘，用户要逐段核对时不用翻整个任务。"""
        try:
            folder = paths.logs_dir()
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / (f"note_policy_blocked_{job_id or 'job'}"
                               f"_c{chunk.get('index') or 0}.txt")
            body = "\n".join(f"[{pid}]{text}" for pid, text in chunk.get("rows") or [])
            target.write_text(body, encoding="utf-8")
            return str(target)
        except Exception:
            log.exception("被拦素材落盘失败 job=%s chunk=%s", job_id, chunk.get("index"))
            return ""

    @staticmethod
    def _dump_skipped(job_id: str, chunk: Optional[dict], drops, stage: str) -> str:
        """剔无可剔、被整片跳过的素材单独落盘。

        跳过意味着这一片的原文没能进笔记，用户得知道少了什么，所以原文全量落盘，
        和剔除清单分开存：那份是「删了哪几行」，这份是「整片没进来」。
        """
        try:
            folder = paths.logs_dir()
            folder.mkdir(parents=True, exist_ok=True)
            index = (chunk or {}).get("index") or 0
            target = folder / (f"note_policy_skipped_{job_id or 'job'}"
                               f"_{stage}_c{index}.txt")
            rows = (chunk or {}).get("rows") or []
            head = [
                f"=== 整片跳过：{stage} 第 {index} 片 ===",
                f"剔除 {len(drops or [])} 行后仍被模型内容策略拦截，这一片没有进入笔记。",
                f"该片共 {len(rows)} 段。原文如下：",
                "",
            ]
            body = [str(t or "") for _, t in rows]
            target.write_text("\n".join(head + body), encoding="utf-8")
            return str(target)
        except Exception:  # noqa: BLE001 仅用于事后核对，落盘失败不阻断生成
            log.exception("跳过片落盘失败 job=%s stage=%s", job_id, stage)
            return ""

    @staticmethod
    def _dump_dropped(job_id: str, drops, stage: str,
                      chunk: Optional[dict] = None) -> str:
        """自动剔除的行单独落盘，提示词里少掉的段落用户能逐条核对。"""
        if not drops:
            return ""
        try:
            folder = paths.logs_dir()
            folder.mkdir(parents=True, exist_ok=True)
            index = (chunk or {}).get("index") or 0
            target = folder / (f"note_policy_dropped_{job_id or 'job'}"
                               f"_{stage}_c{index}.txt")
            # 按轮分批列出：同一次拦截可能砍掉整片里的几十行，平铺成一段没法看，
            # 分轮分组后能对上模型重试了几次、每轮删了哪些。
            blocks: list[str] = []
            order: list[int] = []
            grouped: dict[int, list] = {}
            for rec in drops:
                key = getattr(rec, "round_no", 0) or 0
                if key not in grouped:
                    grouped[key] = []
                    order.append(key)
                grouped[key].append(rec)
            for round_no in order:
                group = grouped[round_no]
                source = getattr(group[0], "source", "") or "自动剔除"
                head = (f"=== 第 {round_no} 轮 一次性剔除 {len(group)} 行"
                        f"（{source}）===" if round_no else
                        f"=== 一次性剔除 {len(group)} 行（{source}）===")
                blocks.append(head + "\n\n" + "\n\n".join(
                    f"[第 {rec.idx} 行] {rec.reason}\n{rec.text}" for rec in group))
            body = f"共 {len(drops)} 行，分 {len(order)} 轮剔除\n\n" + "\n\n".join(blocks)
            target.write_text(body, encoding="utf-8")
            log.warning("内容策略拦截自动剔除 %d 行（%d 轮）已落盘 job=%s stage=%s -> %s",
                        len(drops), len(order), job_id, stage, target)
            return str(target)
        except Exception:
            log.exception("自动剔除记录落盘失败 job=%s stage=%s", job_id, stage)
            return ""

    @classmethod
    def _policy_note(cls, stage: str, chunk: Optional[dict] = None,
                     job_id: str = "", drops: Optional[list] = None) -> NoteError:
        """内容安全策略拦截 → 能照着改的提示。

        模型拒的是某一片素材本身，光说「HTTP 400」和素材长度没有关系，用户没法下手。
        说清在哪一片、对应哪几段，再把这几十段里最像的几段和原文落盘路径一起给出，
        照着一处一处删改就行。
        """
        if chunk:
            span = f"{cls._pid_label(chunk['start_pid'])}–{cls._pid_label(chunk['end_pid'])}"
            where = f"{stage}中第 {chunk['index']}/{chunk['total']} 片素材（{span}）"
        else:
            where = stage
            chunk = None
        tips = ""
        if drops:
            rounds = len({getattr(rec, "round_no", 0) or 0 for rec in drops})
            listed = "\n".join(f"第 {rec.idx} 行（{rec.reason}）" for rec in drops[:6])
            tips += (f"\n\n已分 {rounds} 轮自动剔除共 {len(drops)} 行后仍被拦截，"
                     f"可以继续删改这些段落：{listed}")
        if chunk:
            rows = chunk.get("rows") or []
            chars = chunk.get("chars") or sum(len(str(t or "")) for _, t in rows)
            hits = cls._policy_hits(chunk)
            if hits:
                listed = "\n".join(f"{pid}{desc}" for pid, desc in hits)
                tips += (f"\n\n这一片共 {len(rows)} 段 / {chars} 字。以下段落含容易被拦的表述，"
                         f"先改这些：\n{listed}")
            else:
                tips += (f"\n\n这一片共 {len(rows)} 段 / {chars} 字。本地词表没命中，"
                         f"上游也不指名具体段落，需要从 {cls._pid_label(chunk['start_pid'])} "
                         f"起逐段核对。")
            dumped = cls._dump_blocked(chunk, job_id or "")
            if dumped:
                tips += f"\n这一片原文已单独存到：{dumped}"
        return NoteError(
            f"{where}被模型的内容安全策略拦截，本次笔记没有生成。"
            f"请删改这段内容、换一份素材或换模型后重试{tips}", "content_policy")

    def _merge(self, client: LLMClient, prompt: str, parts: list[tuple[int, str]],
               on_step=None, job_id: str = "") -> str:
        """多级归并：一次最多 MERGE_BATCH 份，超过则先分组归并再归并。"""
        batch = MERGE_BATCH
        level = 0
        total_rounds = max(1, len(parts))
        done = 0
        while len(parts) > batch:
            level += 1
            merged: list[tuple[int, str]] = []
            groups = [parts[i:i + batch] for i in range(0, len(parts), batch)]
            for group in groups:
                _text, _drops, _ok = soft_chat_tolerant(
                    lambda msgs: _chat_soft(client, msgs, 0.1),
                    [{"role": "system", "content": prompt},
                     {"role": "user", "content": NP.build_merge_user(group)}],
                    suspects=_POLICY_SUSPECTS, tag=f"候选池归并 L{level}",
                    probe=lambda msgs: _probe_chat(client, msgs))
                self._dump_dropped(job_id, _drops, "merge")
                if not _ok:
                    # 归并被拦到剔无可剔：退化为原文直拼，内容不全但成篇还能继续
                    _text = "\n".join(f"[{i}] {t}" for i, t in group)
                    log.warning("候选池归并 L%s 组被拦，退化为原文直拼 %d 份",
                                level, len(group))
                merged.append((len(merged) + 1, _text))
                done += 1
                if on_step:
                    on_step(min(0.9, done / total_rounds))
            parts = merged
            if level > 4:  # 防御：极端长文不再无限分层
                break
        pool, _drops, _ok = soft_chat_tolerant(
            lambda msgs: _chat_soft(client, msgs, 0.1),
            [{"role": "system", "content": prompt},
             {"role": "user", "content": NP.build_merge_user(parts)}],
            suspects=_POLICY_SUSPECTS, tag="候选池归并",
            probe=lambda msgs: _probe_chat(client, msgs))
        self._dump_dropped(job_id, _drops, "merge")
        if not _ok:
            pool = "\n".join(t for _, t in parts if t)
            log.warning("候选池归并被拦，退化为原文直拼 %d 份", len(parts))
        if on_step:
            on_step(1.0)
        return pool

    def _reduce(self, client: LLMClient, prompt: str, rows, topic: str, duration: float,
                pool: str, stream: bool = False, on_delta=None,
                job_id: str = "") -> str:
        user = NP.build_reduce_user(rows, topic, duration, pool=pool)
        messages = [{"role": "system", "content": prompt},
                    {"role": "user", "content": user}]
        if stream and len(user) <= MAX_STREAM_POOL:
            collected: list[str] = []
            total_est = max(2000, len(rows) * 8)  # 仅用于进度比例的粗估
            try:
                for piece in client.chat_stream(messages, temperature=0.3):
                    collected.append(piece)
                    if on_delta:
                        on_delta(min(1.0, len("".join(collected)) / total_est))
                return "".join(collected)
            except LLMContentPolicyError:
                # 流式被拦没有中间态可用，退回非流式按行剔除重发整篇
                log.warning("成篇流式被内容策略拦截，退回非流式剔除重试 job=%s", job_id)
        text, _drops, _ok = soft_chat_tolerant(
            lambda msgs: _chat_soft(client, msgs, 0.3), messages,
            suspects=_POLICY_SUSPECTS, tag="成篇生成",
            probe=lambda msgs: _probe_chat(client, msgs))
        self._dump_dropped(job_id, _drops, "reduce")
        if not _ok:
            # 素材剔到只剩底线仍过不了，成篇没有内容可交，这里只能报错
            raise self._policy_note("成篇生成阶段", None, job_id, drops=_drops)
        if on_delta:
            on_delta(1.0)
        return text

    def _complete(self, client: LLMClient, prompt: str, markdown: str,
                  on_step=None, job_id: str = "") -> str:
        """成篇后兜住末句：不完整就带尾部上下文续写，直到收束或到上限。

        续写只补尾巴，不重跑成篇，避免整篇重写。到上限仍不完整就显式报错，
        不再把半截笔记当成成品写盘。
        """
        text = markdown
        for round_no in range(1, CONTINUE_MAX_ROUNDS + 1):
            if _tail_complete(text):
                return text
            if on_step:
                on_step(round_no)
            log.warning("Key 笔记末句不完整，发起续写 %d/%d 当前 %d 字",
                        round_no, CONTINUE_MAX_ROUNDS, len(text))
            extra, _drops, _ok = soft_chat_tolerant(
                lambda msgs: _chat_soft(client, msgs, 0.3),
                [{"role": "system", "content": prompt},
                 {"role": "user",
                  "content": NP.build_continue_user(text, CONTINUE_TAIL_CHARS)}],
                suspects=_POLICY_SUSPECTS, tag="续写补全",
                probe=lambda msgs: _probe_chat(client, msgs))
            self._dump_dropped(job_id, _drops, "continue")
            if not _ok:
                # 续写被拦不算失败：正文已经写出来了，收尾即可
                log.warning("续写补全被拦，保留已有正文 %d 字收尾", len(text))
                break
            extra = self._clean(extra)
            merged = _stitch(text, extra)
            if merged == text:      # 模型没给出新内容，再问也是重复
                break
            text = merged
        if not _tail_complete(text):
            raise NoteError(
                f"模型输出撞到长度上限，已自动续写 {CONTINUE_MAX_ROUNDS} 轮仍未收束"
                f"（当前正文 {len(text)} 字），可缩短素材或调低单次输出规模后重试", "response")
        return text

    # ── 落盘与读取 ──────────────────────────────────────
    # 段落编号注释：（P1051, P1055）、(P1、P2)、（见 P305）。提示词已禁止输出，
    # 这里再兜一层，保证老任务重生成与不听话的模型都不会把定位标记写进笔记。
    # 括号形式整对删掉，避免留下空括号。
    _PARA_REF_PAREN = re.compile(r"[（(]\s*(?:见|参见|参考|源自)?\s*P\d{1,4}"
                                 r"(?:\s*[-–—~,、，]\s*P?\d{1,4})*\s*[)）]")
    # 裸引用：P1051、P12 与 P13、P1-P9。前后都不能贴字母数字，避免误伤 P2P、
    # GPT4 这类正常写法；后面紧跟字母的也不动。
    _PARA_REF_BARE = re.compile(r"(?<![A-Za-z0-9])P\d{1,4}"
                                r"(?:\s*[-–—~,、，]\s*P?\d{1,4})*(?![A-Za-z0-9])")

    @staticmethod
    def _clean(text: str) -> str:
        """去掉模型裹上的代码围栏、残留的段落编号与前后的寒暄空行。"""
        body = (text or "").strip()
        if body.startswith("```"):
            lines = body.split("\n")
            if len(lines) >= 2 and lines[-1].strip().startswith("```"):
                body = "\n".join(lines[1:-1]).strip()
        # 中文笔记统一简体字形：模型可能照抄繁体素材或自行切换字形，只动字形不动词义
        body = zhs.to_simplified(body)
        # 先删括号整体再扫裸引用，顺序反了会留下空括号对
        body = NoteService._PARA_REF_PAREN.sub("", body)
        body = NoteService._PARA_REF_BARE.sub("", body)
        body = re.sub(r"[（(]\s*[)）]", "", body)          # 删净后剩下的空括号
        body = re.sub(r"[ \t]+(?=\n)", "", body)      # 编号删除后的行尾空白
        body = re.sub(r"(?<=[\u4e00-\u9fff])[ \t]+([，。；：、）])", r"\1", body)
        body = re.sub(r"(?<=[\u4e00-\u9fff])[ \t]+(?=[\u4e00-\u9fff])", "", body)
        body = re.sub(r"[ \t]{2,}", " ", body)
        body = re.sub(r"\n{3,}", "\n\n", body)        # 段落间空行不叠加
        return body.strip()

    # ── 结构纠正 ────────────────────────────────────────
    # 骨架里的模块与编号写法，用于把越位内容搬回原位并重排编号
    _VIEW_HEAD = re.compile(r"^###\s*观点\s*\d*\s*[：:]")
    _INSIGHT_HEAD = re.compile(r"^###\s*顿悟\s*\d*\s*[：:]")
    _VIEW_NUM = re.compile(r"^(###\s*观点\s*)\d+")
    _INSIGHT_NUM = re.compile(r"^(###\s*顿悟\s*)\d+")

    @classmethod
    def _h2(cls, lines: list[str], *names: str) -> Optional[int]:
        """找第一个标题名以给定前缀开头的二级标题行号。"""
        for i, line in enumerate(lines):
            s = line.strip()
            if not s.startswith("## "):
                continue
            for name in names:
                if s[3:].strip().startswith(name):
                    return i
        return None

    @classmethod
    def _shape(cls, markdown: str) -> str:
        """把越位到收尾模块之后的观点区、顿悟区内容搬回原位，再统一重编号。

        骨架把「相应拓展」定为最后一个模块，模型（续写路径上尤其常见）会在它
        后面另起一个观点块，编号还沿用前面的号，看起来就是「观点6 出现两次」。
        这里按块类型归位，内容不丢；归不进去的未知模块直接截断，不留尾巴。
        """
        body = (markdown or "").rstrip()
        if not body:
            return body
        lines = body.split("\n")
        start = None
        for i, line in enumerate(lines):
            if _TAIL_HEAD.match(line.strip()):
                start = i
        moved: list[str] = []
        if start is not None:
            tail = lines[start + 1:]
            cut = None
            for i, line in enumerate(tail):
                s = line.strip()
                if cls._VIEW_HEAD.match(s) or cls._INSIGHT_HEAD.match(s) or s.startswith("## "):
                    cut = i
                    break
            if cut is not None:
                stray = tail[cut:]
                for j, line in enumerate(stray):
                    if line.strip().startswith("## "):
                        log.warning("笔记结构纠正：收尾模块后出现未知模块「%s」，已截断",
                                    line.strip())
                        stray = stray[:j]
                        break
                lines = lines[:start + 1] + tail[:cut]
                moved = stray
        views: list[list[str]] = []
        insights: list[list[str]] = []
        target = None
        for line in moved:
            s = line.strip()
            if cls._VIEW_HEAD.match(s):
                target = views
                target.append([line])
            elif cls._INSIGHT_HEAD.match(s):
                target = insights
                target.append([line])
            elif target:
                target[-1].append(line)
        if views:
            anchor = cls._h2(lines, "顿悟", "总结", "应用清单", "相应拓展", "拓展索引")
            block: list[str] = []
            for group in views:
                block.extend(group)
                block.append("")
            while block and not block[-1].strip():
                block.pop()
            pos = anchor if anchor is not None else len(lines)
            lines = lines[:pos] + block + [""] + lines[pos:]
            log.warning("笔记结构纠正：把 %d 个越位观点块搬回观点区", len(views))
        if insights:
            anchor = cls._h2(lines, "总结", "应用清单", "相应拓展", "拓展索引")
            block = []
            for group in insights:
                block.extend(group)
                block.append("")
            while block and not block[-1].strip():
                block.pop()
            pos = anchor if anchor is not None else len(lines)
            lines = lines[:pos] + block + [""] + lines[pos:]
            log.warning("笔记结构纠正：把 %d 个越位顿悟块搬回顿悟区", len(insights))
        out = cls._renumber("\n".join(lines))
        return re.sub(r"\n{3,}", "\n\n", out).strip()

    @classmethod
    def _renumber(cls, text: str) -> str:
        """观点、顿悟编号按出现顺序重排，杜绝重号与跳号。"""
        out: list[str] = []
        view_no = insight_no = 0
        for line in text.split("\n"):
            s = line.strip()
            if cls._VIEW_NUM.match(s):
                view_no += 1
                line = cls._VIEW_NUM.sub(lambda m: m.group(1) + str(view_no), s, count=1)
            elif cls._INSIGHT_NUM.match(s):
                insight_no += 1
                line = cls._INSIGHT_NUM.sub(lambda m: m.group(1) + str(insight_no), s, count=1)
            out.append(line)
        return "\n".join(out)

    def _media_name(self, job, fallback: str = "") -> str:
        """媒体名：源文件名去扩展名。规则与面试材料共用 core/naming。"""
        return NMG.media_name(str(getattr(job, "source_path", "") or ""), fallback)

    def _note_stem(self, job, stamp: str, fallback: str = "") -> str:
        """笔记文件名：KEY笔记 + 媒体名 + 生成时间，重复生成不会覆盖上一份。"""
        return f"{NOTE_PREFIX} {self._media_name(job, fallback)} {stamp}"

    def _note_dir(self, job, job_id: str = "") -> Path:
        """笔记目录：data/<媒体名>/<job_id>/，一个任务一个子目录。

        媒体名只做外层归拢，真正的产物按任务隔开：同一份媒体被多个任务用过时，
        各任务只看得到自己生成的笔记，删除也只动自己的。
        """
        jid = job_id or str(getattr(job, "id", "") or "")
        return paths.media_job_dir(self._media_name(job, jid), jid)

    def _note_dir_of(self, job_id: str) -> Path:
        """按 job_id 反查笔记目录。

        任务记录已被清理时退回旧 output 目录；新位置 data/key notes/<媒体名>/<job_id>
        下没有产物时，回落到 3.5.76 之前的 data/<媒体名>/<job_id>/，让历史笔记
        继续可读（只读，不往旧位置写）。
        """
        try:
            job = self._job(job_id)
        except NoteError:
            return paths.job_output_dir(job_id)
        current = self._note_dir(job, job_id)
        try:
            if current.is_dir() and any(current.iterdir()):
                return current
        except OSError:
            pass
        legacy = paths.legacy_media_job_dir(self._media_name(job, job_id), job_id)
        try:
            if legacy.is_dir() and any(legacy.iterdir()):
                return legacy
        except OSError:
            pass
        return current

    @staticmethod
    def _opt(obj, key: str) -> str:
        """job.options 可能是 dataclass 也可能是 dict，取值统一走这里。"""
        value = obj.get(key) if isinstance(obj, dict) else getattr(obj, key, "")
        return str(value or "").strip()

    def _transcribe_model(self, job) -> str:
        """转写用的模型标识，写进笔记来源标记。"""
        opts = getattr(job, "options", None)
        for name in ("model_id", "model", "engine", "backend"):
            text = self._opt(opts, name)
            if text:
                return text
        text = self._opt(job, "model")
        return text or "未记录"

    @staticmethod
    def _transcript_file(job, job_id: str) -> str:
        """转写稿文件路径：优先 job.artifacts，其次任务产物目录里找一份。"""
        arts = getattr(job, "artifacts", None) or {}
        if isinstance(arts, dict):
            for key in ("json", "txt", "srt", "vtt", "md"):
                value = arts.get(key)
                if isinstance(value, (list, tuple)) and value:
                    return str(value[0])
                if isinstance(value, str) and value:
                    return value
        out_dir = paths.job_output_dir(job_id)
        if not out_dir.is_dir():
            return ""
        try:
            files = sorted((p for p in out_dir.iterdir() if p.is_file()),
                           key=lambda p: p.name)
        except OSError:
            return ""
        for suffix in (".json", ".txt", ".srt", ".vtt"):
            for path in files:
                if path.suffix.lower() == suffix:
                    return str(path)
        return ""

    def _source_mark(self, job, job_id: str, created: str) -> str:
        """正文开头的来源标记：这份笔记来自哪次转写、哪个模型、什么时间生成。"""
        return NMG.source_mark(MARK_LABEL, self._transcribe_model(job),
                               self._transcript_file(job, job_id), created)

    def _text_chars(self, job_id: str, job) -> tuple[int, int]:
        """取材文本字数：原文总字数与精校总字数各算一份，卡片上分开看。"""
        try:
            rows = NP.numbered(getattr(job, "segments", None) or [])
        except Exception:  # noqa: BLE001 字数统计失败不该毁掉整篇笔记
            rows = []
        orig = sum(len(str(text or "")) for _, text in rows)
        try:
            polished = self._polished_texts(job_id) or {}
        except NoteError:
            polished = {}
        after = sum(len(str(text or "")) for text in polished.values()) if polished else 0
        return orig, after

    def _write(self, job_id: str, job, markdown: str) -> tuple[Path, Path, str, int]:
        """落盘一份新笔记，返回 (md 路径, docx 路径, 预览 HTML, 该媒体已有份数)。

        每生成一次就是一份新文件（文件名带时间戳），原笔记原样保留。
        .md 保留给「查看 Markdown 文件」与下游复用；.docx 是 Word 版式的正式交付物，
        由 core/notedoc 从同一份 Markdown 生成，与预览 HTML 同源。
        """
        out_dir = self._note_dir(job, job_id)
        out_dir.mkdir(parents=True, exist_ok=True)
        now = time.time()
        created = NMG.created_text(now)
        body = NMG.insert_mark(markdown, self._source_mark(job, job_id, created))
        base = self._note_stem(job, NMG.stamp(now), job_id)
        stem = NMG.unique_stem(out_dir, base, (".md", ".docx"))
        path = out_dir / f"{stem}.md"
        path.write_text(body if body.endswith("\n") else body + "\n", encoding="utf-8")
        blocks = ND.parse(body)
        title = next((ND.plain_text([b]) for b in blocks
                      if b["kind"] == "h" and b["level"] == 1), "") or stem
        docx = write_docx_text(out_dir / f"{stem}.docx", body, title=title,
                              created=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        return path, docx, ND.render_html(blocks), len(self._scan_notes(out_dir))

    @staticmethod
    def _scan_notes(folder: Path) -> list[Path]:
        """目录里的笔记 Markdown（不读内容）。用 iterdir 而非 glob，源名可能带 []。"""
        if not folder.is_dir():
            return []
        prefix = f"{NOTE_PREFIX} "
        try:
            return [p for p in folder.iterdir()
                    if p.is_file() and p.suffix == ".md" and p.name.startswith(prefix)]
        except OSError:
            return []

    @staticmethod
    def _sort_key(path: Path) -> tuple:
        """按修改时间排序，同秒时用文件名兜底，保证「最新」是确定的。"""
        try:
            return (path.stat().st_mtime, path.name)
        except OSError:
            return (0.0, path.name)

    def _note_files(self, job_id: str) -> list[Path]:
        """该媒体的全部笔记 Markdown：媒体目录 + 旧 output 目录（兼容历史任务）。"""
        files = self._scan_notes(self._note_dir_of(job_id))
        legacy_dir = paths.job_output_dir(job_id)
        old = self._scan_notes(legacy_dir)
        if not files and not old:
            # 兼容 3.5.49 及更早版本留下的 note_*.md
            try:
                old = [p for p in legacy_dir.iterdir()
                       if p.is_file() and p.suffix == ".md" and p.name.startswith("note_")]
            except OSError:
                old = []
        files.extend(p for p in old if p not in files)
        return files

    def _latest_result(self, job_id: str) -> Optional[dict]:
        """磁盘上最新的一份笔记，附带该媒体的笔记总份数。"""
        files = self._note_files(job_id)
        if not files:
            return None
        latest = max(files, key=self._sort_key)
        try:
            markdown = latest.read_text(encoding="utf-8")
        except OSError:
            return None
        docx = latest.with_suffix(".docx")
        try:
            mtime = latest.stat().st_mtime
        except OSError:
            mtime = 0.0
        return {"path": str(latest), "markdown": markdown, "mtime": mtime,
                "docx": str(docx) if docx.exists() else "", "count": len(files)}


    def docx_file(self, job_id: str) -> Path:
        """取笔记 DOCX；旧任务只有 .md 时按最新 Markdown 现场补生成（幂等）。"""
        self._job(job_id)
        with self._lock:
            state = dict(self._state.get(job_id) or {})

        markdown = state.get("markdown") or ""
        md_path = Path(state["path"]) if state.get("path") else None
        if not markdown or md_path is None:
            saved = self._latest_result(job_id)
            if not saved:
                raise NoteError("尚未生成笔记", "not_found")
            markdown, md_path = saved["markdown"], Path(saved["path"])

        docx_path = md_path.with_suffix(".docx")
        if docx_path.exists() and docx_path.stat().st_mtime >= md_path.stat().st_mtime:
            return docx_path
        if not md_path.exists():
            md_path.parent.mkdir(parents=True, exist_ok=True)
            md_path.write_text(markdown if markdown.endswith("\n") else markdown + "\n",
                               encoding="utf-8")
        blocks = ND.parse(markdown)
        title = next((ND.plain_text([b]) for b in blocks
                      if b["kind"] == "h" and b["level"] == 1), "") or md_path.stem
        return write_docx_text(docx_path, markdown, title=title,
                              created=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))

    def md_file(self, job_id: str) -> Path:
        """取笔记 Markdown 落盘文件（内存态优先，其次磁盘最新）。"""
        self._job(job_id)
        with self._lock:
            state = dict(self._state.get(job_id) or {})

        md_path = Path(state["path"]) if state.get("path") else None
        if md_path and md_path.is_file():
            return md_path
        saved = self._latest_result(job_id)
        if not saved:
            raise NoteError("尚未生成笔记", "not_found")
        return Path(saved["path"])

    def note_file(self, job_id: str, kind: str = "docx") -> Path:
        """界面「查看文件」用：定位笔记的真实落盘路径。

        docx 缺失时按最新 Markdown 现场补生成，保证点开就有文件。
        """
        path = self.docx_file(job_id) if (kind or "docx") == "docx" \
            else self.md_file(job_id)
        if not path.is_file():
            raise NoteError("笔记文件不存在", "not_found")
        return path

    def result(self, job_id: str) -> dict:
        """最近一次生成的笔记 + 当前进度（内存优先，其次磁盘最新文件）。

        status 为 running 时 markdown 为空，前端据此显示进度；
        为 done 时带 markdown、预览 HTML、.md / .docx 落盘路径与媒体目录。
        count 是该媒体目录里累计的笔记份数，卡片据此显示「第 N 份」。
        """
        job = self._job(job_id)
        state = self._snapshot(job_id) or self._restore(job_id)
        files = self._note_files(job_id)

        note_dir = self._note_dir(job, job_id)
        base = {"exists": False, "path": "", "docx": "", "markdown": "", "html": "",
                "chars": 0, "created_at": 0.0,
                "elapsed": float(state.get("elapsed") or 0.0),
                "tokens": int(state.get("tokens") or 0),
                "tokens_estimated": bool(state.get("tokens_estimated")),
                "calls": int(state.get("calls") or 0),
                "orig_chars": int(state.get("orig_chars") or 0),
                "polished_chars": int(state.get("polished_chars") or 0),
                "dir": str(note_dir),
                "dir_rel": paths.data_rel(note_dir),
                "dir_name": self._media_name(job, job_id),
                "count": len(files),
                "status": state.get("status", "idle") or "idle",
                "percent": float(state.get("percent", 0.0) or 0.0),
                "step": state.get("step", ""), "error": state.get("error", "")}

        if state.get("status") == "queued":
            position = self._queue_position(job_id)
            base["step"] = f"排队中，前面还有 {max(position - 1, 0)} 个任务" if position else "排队中"
            return base
        if state.get("status") == "running":
            return base
        if state.get("status") == "error":
            base["percent"] = 0.0
            # 中断前或上一轮可能已有成品：正文一并回显，否则刷新后只剩一张空白卡片，
            # 用户以为笔记丢了。状态仍是 error，前端照样能提示这次失败原因。
            saved = self._latest_result(job_id)
            if saved:
                markdown = saved["markdown"]
                base.update({"exists": True, "path": saved["path"], "docx": saved["docx"],
                             "markdown": markdown,
                             "html": ND.render_html(ND.parse(markdown)),
                             "chars": len(markdown), "created_at": saved["mtime"]})
            return base
        if state.get("markdown"):
            markdown = state["markdown"]
            base.update({"exists": True, "path": state.get("path", ""),
                         "docx": state.get("docx", ""),
                         "markdown": markdown,
                         "html": state.get("html") or ND.render_html(ND.parse(markdown)),
                         "chars": len(markdown),
                         "created_at": state.get("finished_at", 0.0),
                         "status": "done", "percent": 100.0, "step": "已完成"})
            return base

        saved = self._latest_result(job_id)
        if not saved:
            # 状态说做完、文件却不在（用户手删或清理过目录）：按未生成处理
            base["status"] = "idle"
            base["step"] = ""
            return base
        markdown = saved["markdown"]
        base.update({"exists": True, "path": saved["path"], "docx": saved["docx"],
                     "markdown": markdown, "html": ND.render_html(ND.parse(markdown)),
                     "chars": len(markdown), "created_at": saved["mtime"],
                     "status": "done", "percent": 100.0, "step": "已生成"})
        return base


_service: Optional[NoteService] = None


def get_note_service() -> NoteService:
    global _service
    if _service is None:
        # 与转写 / 替换共享同一 JobStore。note 自己 new 一个只在构造那一刻扫一遍
        # 磁盘，之后新建的任务只活在共享 store 里，于是「任务目录在、点生成笔记
        # 却报任务不存在」。
        from app.services.transcribe_service import get_service

        _service = NoteService(store=get_service()._store)
    return _service
