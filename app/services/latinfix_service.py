"""英文原形校准服务：候选表读取、重扫、应用、撤销。

分工：core/latinfix 负责切分与四道过滤（纯函数），本层负责读精校稿、写回产物、重建格式。
候选表由精校过程顺带产出（合并方案 A），落在任务输出目录的 精校版/latinfix.json，
与精校稿同生同灭，重跑精校就整份刷新。

原文回写的定位：写即生效、不参与撤销链。replace_service 的 segments_original 是
「只存第一次、撤一次就没了」的单一格子，三条链路共用；这里再塞进去会让撤销一路退回
最早那份快照，抹掉中间所有步骤。所以原文回写不存快照、不提供撤销，界面必须明说。
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Optional

from app.core import formats as fmt
from app.core import glossary as GL
from app.core import glossary_store as GS
from app.core import latinfix as LF
from app.core import polish_prompt as PP
from app.core.models import Segment
from app.infra import paths
from app.i18n import t
from app.infra.job_store import JobStore, get_job_store
from app.services.polish_service import (
    LATIN_CAND_FILE, POLISH_DIRNAME, PREFIX as POLISH_PREFIX,
    get_polish_service, level_text,
)

__all__ = ["LatinFixError", "LatinFixService", "get_latinfix_service"]

log = logging.getLogger(__name__)

BAK_FILE = "latinfix_backup.json"


class LatinFixError(Exception):
    """带 HTTP 语义的错误：code=409 表示前置条件不满足（精校未完成）。"""

    def __init__(self, message: str, code: int = 400):
        super().__init__(message)
        self.message = message
        self.code = code


class LatinFixService:
    """单例服务。所有落盘都走临时文件加 os.replace，避免半截 JSON 被前端读到。"""

    def __init__(self) -> None:
        self._store: JobStore = get_job_store()

    # ── 路径 ────────────────────────────────────────────
    def _dir(self, job_id: str) -> Path:
        return get_polish_service()._dir(job_id)

    def _base(self, job) -> str:
        stem = os.path.splitext(os.path.basename(str(getattr(job, "source_path", "") or "")))[0][:40]
        return POLISH_PREFIX + (stem or "transcript")

    def _cand_path(self, job) -> Path:
        return self._dir(job.id) / LATIN_CAND_FILE

    def _polish_path(self, job) -> Path:
        """精校稿真身是 verbose.json：{base}.json 只有正文段落、没有 segments。"""
        d = self._dir(job.id)
        base = self._base(job)
        for name in (f"{base}.verbose.json", f"{base}.verbose_json", f"{base}.json"):
            p = d / name
            if p.exists():
                return p
        return d / f"{base}.verbose.json"

    def _bak_path(self, job) -> Path:
        return self._dir(job.id) / BAK_FILE

    @staticmethod
    def _dump(path: Path, data: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)

    @staticmethod
    def _read(path: Path) -> Optional[dict]:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    # ── 读取 ────────────────────────────────────────────
    def _load_job(self, job_id: str):
        job = self._store.get(job_id)
        if not job:
            raise LatinFixError(t("任务不存在"), 404)
        return job

    def _load_polished(self, job) -> Optional[dict]:
        data = self._read(self._polish_path(job))
        if not isinstance(data, dict) or not isinstance(data.get("segments"), list):
            return None
        return data

    def _domain_of(self, job) -> str:
        """本任务用的行业表，判定口径与转写阶段完全一致。

        写回的词条必须落在任务实际用的那张表里，否则下次同一个任务固化时
        读的是另一张表，写回去的东西等于没用。
        """
        try:
            from app.infra.config_store import get_config
            cfg = get_config().get("glossary") or {}
        except Exception:
            cfg = {}
        try:
            dom, _basis = GL.resolve_domain(
                str(getattr(job, "source_path", "") or ""),
                str(getattr(job, "title", "") or ""),
                str(getattr(getattr(job, "options", None), "domain", "") or ""),
                cfg)
            return dom or "general"
        except Exception:
            return "general"

    def _refresh(self, candidates: list[dict], text: str) -> list[dict]:
        """按当前精校稿重算次数与上下文；已经改掉的（次数为 0）就不再列为待选。

        顺带按最新的形态判据过一遍：旧版本产物里存下来的误报（把本来就说中文的
        「工作流」列成 workflow 这种）在这一步就被清掉，不用重跑精校。
        """
        out: list[dict] = []
        for row in candidates or []:
            find = str(row.get("find") or "")
            if not LF.is_plausible(find, str(row.get("replace") or "")):
                log.info("丢弃不符合判据的旧候选：%s -> %s", find, row.get("replace"))
                continue
            n = LF.count_of(text, find)
            if n <= 0:
                continue
            ok, contexts = LF.context_ok(text, find)
            out.append({**row, "count": n, "contexts": contexts or row.get("contexts") or []})
        out.sort(key=lambda x: (-int(x.get("count") or 0), str(x.get("find") or "")))
        return out

    # ── 对外：取候选与状态 ───────────────────────────────
    def plan(self, job_id: str) -> dict:
        job = self._load_job(job_id)
        pol = self._load_polished(job)
        if pol is None:
            return {"ok": True, "ready": False,
                    "message": t("该任务还没有精校稿。先跑一次自动精校，候选会随精校一起产出。"),
                    "candidates": [], "applied": [], "applied_count": 0,
                    "undoable": False, "source": "", "model": "", "level": "",
                    "created_at": 0.0, "chars": 0}
        cand = self._read(self._cand_path(job)) or {}
        text = str(pol.get("text") or "\n".join(str(s.get("text") or "")
                                                for s in pol.get("segments") or []))
        rows = self._refresh(cand.get("candidates") or [], text)
        applied = list(cand.get("applied") or [])
        return {"ok": True, "ready": True,
                "message": "" if rows else (t("已扫过，没有需要校准的英文原形") if cand else
                                            t("这份精校稿没有附带清单（可能是旧版本产物），重跑精校可补齐")),
                "candidates": rows,
                "applied": applied,
                "applied_count": sum(int(a.get("count") or 0) for a in applied),
                "undoable": self._bak_path(job).exists(),
                "source": str(cand.get("source") or ""),
                "model": str(cand.get("model") or ""),
                "level": str(cand.get("level") or ""),
                "created_at": float(cand.get("created_at") or 0.0),
                "chars": len(text)}

    def scan(self, job_id: str) -> dict:
        """手动重扫：对已有候选按最新精校稿重算，并把结果写回候选文件。

        不做全文重新扫描（合并方案 A 的代价是不再有一遍独立扫描）；
        候选来源仍是精校时模型报出的清单。精校未完成时返回 409。
        """
        job = self._load_job(job_id)
        pol = self._load_polished(job)
        if pol is None:
            raise LatinFixError(t("精校未完成，无法重扫：请先跑一次自动精校"), 409)
        path = self._cand_path(job)
        cand = self._read(path) or {}
        text = str(pol.get("text") or "\n".join(str(s.get("text") or "")
                                                for s in pol.get("segments") or []))
        rows = self._refresh(cand.get("candidates") or [], text)
        cand.update({"candidates": rows, "scanned_at": time.time(), "chars": len(text)})
        self._dump(path, cand)
        # 与 plan() 同形返回：前端重扫后仍要拿到撤销状态与来源，否则按钮会凭空消失
        applied = list(cand.get("applied") or [])
        return {"ok": True, "ready": True,
                "message": t("重扫完成，{count} 条候选", count=len(rows)),
                "candidates": rows,
                "applied": applied,
                "applied_count": sum(int(a.get("count") or 0) for a in applied),
                "undoable": self._bak_path(job).exists(),
                "source": str(cand.get("source") or ""),
                "model": str(cand.get("model") or ""),
                "level": str(cand.get("level") or ""),
                "created_at": float(cand.get("created_at") or 0.0),
                "chars": len(text)}

    # ── 对外：应用 ──────────────────────────────────────
    def apply(self, job_id: str, picks, also_glossary: bool = False,
              also_original: bool = False) -> dict:
        job = self._load_job(job_id)
        pol = self._load_polished(job)
        if pol is None:
            raise LatinFixError(t("还没有精校稿，先跑一次自动精校"), 409)
        cand_path = self._cand_path(job)
        cand = self._read(cand_path) or {}
        table = {str(c.get("find") or ""): c for c in cand.get("candidates") or []}

        norm: list[dict] = []
        for p in picks or []:
            find = str(p.get("find") or "").strip()
            repl = str(p.get("replace") or "").strip()
            if not find or not repl or find == repl:
                continue
            # 前端可能还留着旧的候选缓存，应用前再卡一次判据
            if not LF.is_plausible(find, repl):
                continue
            hit = table.get(find) or {}
            norm.append({"find": find, "replace": repl,
                         "kind": str(hit.get("kind") or "tech")})
        if not norm:
            return {"ok": False, "mode": "error", "message": t("没有选中的条目")}

        segs_in = pol.get("segments") or []
        texts = [str(s.get("text") or "") for s in segs_in]
        new_texts, total, affected = LF.apply_picks(texts, norm)
        if total <= 0:
            return {"ok": False, "mode": "no_match",
                    "message": t("精校稿里已经没有这些写法，可能已应用过")}

        # 备份只留第一次：撤销一次就回到最初，与原文链的口径一致
        bak = self._bak_path(job)
        if not bak.exists():
            self._dump(bak, {"created_at": time.time(),
                             "base": self._base(job),
                             "text": pol.get("text") or "",
                             "segments": segs_in})

        level = str(cand.get("level") or PP.DEFAULT_LEVEL)
        segs = []
        for i, raw in enumerate(segs_in):
            segs.append(Segment(
                start=float(raw.get("start") or 0.0),
                end=float(raw.get("end") or 0.0),
                text=new_texts[i] if i < len(new_texts) else str(raw.get("text") or ""),
                speaker=raw.get("speaker"),
                confidence=raw.get("confidence")))
        self._write_polished(job, segs, level)

        original = {"ok": False, "count": 0, "segments": 0, "warning": ""}
        if also_original:
            try:
                original = self._write_original(job, norm)
            except Exception as e:  # noqa: BLE001 原文写失败不该吞掉已完成的精校版改动
                log.warning("原文回写失败 job=%s：%s", job_id, e, exc_info=True)
                original = {"ok": False, "count": 0, "segments": 0,
                            "warning": t("原转写写回失败，精校版改动已生效")}

        gloss = []
        if also_glossary:
            dom = self._domain_of(job)
            for row in norm:
                # case 类改写实测是负收益：attention 9 对 Attention 4，把句首大写
                # 改回小写。这类映射写进词表，下次会把本来正确的写法改错，不写。
                if str(row.get("kind") or "").lower() == "case":
                    gloss.append({"find": row["find"], "replace": row["replace"],
                                  "updated": False, "skipped": "case"})
                    continue
                try:
                    # tier 默认 guard：写回只是「下次遇到这个错形优先改」，
                    # 累计命中两次且没被撤回才由 tally 升 auto。
                    got = GS.upsert({"canonical": row["replace"],
                                     "variants": [row["find"]],
                                     "tier": "guard",
                                     "domain": dom,
                                     "tag": "latinfix", "prompt": True})
                    gloss.append({"find": row["find"], "replace": row["replace"],
                                  "updated": bool(got.get("updated")),
                                  "domain": got.get("domain") or dom,
                                  "tier": got.get("tier") or "guard"})
                except (ValueError, OSError) as e:
                    log.warning("词表写入失败 %s：%s", row["find"], e)

        applied = list(cand.get("applied") or [])
        for row in norm:
            n = LF.count_of("\n".join(texts), row["find"])
            applied.append({**row, "count": n, "at": time.time(),
                            "also_original": bool(also_original)})
        cand.update({"applied": applied, "applied_at": time.time()})
        self._dump(cand_path, cand)

        msg = t("精校版已改 {count} 处，涉及 {segments} 段", count=total, segments=affected)
        if also_original:
            if original.get("ok"):
                msg += t("；原转写已同步 {count} 处", count=original.get("count"))
            else:
                msg += t("；原转写未改动")
        result = {"ok": True, "mode": "applied", "message": msg,
                  "count": total, "segments": affected, "picks": norm,
                  "original": original, "glossary": gloss,
                  "undoable": True}
        plan = self.plan(job_id)
        result["candidates"] = plan.get("candidates") or []
        result["applied_count"] = plan.get("applied_count") or 0
        return result

    def undo(self, job_id: str) -> dict:
        """只恢复精校版产物。原文回写不在这条链上，要还原原文得走重新转写。"""
        job = self._load_job(job_id)
        bak = self._bak_path(job)
        data = self._read(bak)
        if not isinstance(data, dict) or not data.get("segments"):
            return {"ok": False, "mode": "error", "message": t("没有可撤销的校准记录")}
        level = str((self._read(self._cand_path(job)) or {}).get("level") or PP.DEFAULT_LEVEL)
        segs = []
        for raw in data.get("segments") or []:
            segs.append(Segment(start=float(raw.get("start") or 0.0),
                                end=float(raw.get("end") or 0.0),
                                text=str(raw.get("text") or ""),
                                speaker=raw.get("speaker"),
                                confidence=raw.get("confidence")))
        self._write_polished(job, segs, level)
        try:
            bak.unlink()
        except OSError:
            log.warning("校准备份清理失败 job=%s", job_id, exc_info=True)
        cand_path = self._cand_path(job)
        cand = self._read(cand_path) or {}
        cand.update({"applied": [], "undone_at": time.time()})
        self._dump(cand_path, cand)
        plan = self.plan(job_id)
        return {"ok": True, "mode": "undone", "message": t("精校版已恢复到校准前"),
                "candidates": plan.get("candidates") or [],
                "applied_count": 0, "undoable": False}

    # ── 写盘 ────────────────────────────────────────────
    def _write_polished(self, job, segs: list[Segment], level: str) -> None:
        """重写精校稿：json 正文 + 全部格式 + 阅读版 md，和精校 _write 用同一套约定。"""
        svc = get_polish_service()
        out_dir = self._dir(job.id)
        base = self._base(job)
        seg_dicts = [s.__dict__ for s in segs]
        text = "\n".join(s.text for s in segs if s.text)
        header = t("本结果由 LLM 精校（{level}档）所得，原始转写见同目录未加前缀的文件",
                   level=level_text(level))
        cache = {"json": {"text": text, "segments": seg_dicts},
                 "text": text, "segments": seg_dicts}
        try:
            fmt.build_all_formats(cache, base, str(out_dir), header)
        except Exception as e:  # noqa: BLE001 格式重建失败不该吞掉正文
            log.warning("精校版格式重建失败 job=%s：%s", job.id, e)
        try:
            md = out_dir / f"{base}.md"
            md.write_text(svc._build_md([(i + 1, s.text) for i, s in enumerate(segs)],
                                        level_text(level),
                                        os.path.splitext(base)[0].replace(POLISH_PREFIX, "").strip()
                                        or job.id),
                          encoding="utf-8")
        except OSError:
            log.warning("精校版 Markdown 重写失败 job=%s", job.id, exc_info=True)

    def _write_original(self, job, picks: list[dict]) -> dict:
        """把同一批替换写到原转写段落。不存 segments_original 快照，故不可撤销。"""
        segs_in = list(getattr(job, "segments", None) or [])
        if not segs_in:
            return {"ok": False, "count": 0, "segments": 0, "warning": t("该任务没有段落")}
        texts = [str(getattr(s, "text", "") or "") for s in segs_in]
        new_texts, total, affected = LF.apply_picks(texts, picks)
        if total <= 0:
            return {"ok": False, "count": 0, "segments": 0,
                    "warning": t("原文里已没有这些写法")}
        new_segs = [Segment(start=float(getattr(s, "start", 0.0) or 0.0),
                            end=float(getattr(s, "end", 0.0) or 0.0),
                            text=new_texts[i],
                            speaker=getattr(s, "speaker", None),
                            confidence=getattr(s, "confidence", None))
                    for i, s in enumerate(segs_in)]
        text = "\n".join(s.text for s in new_segs if s.text)
        self._store.set_segments(job.id, new_segs, text=text)
        # 复用替换链的格式重建：txt / srt / vtt / json 与 artifacts 一起刷新
        from app.services.replace_service import get_replace_service
        get_replace_service()._rebuild(job.id, new_segs, text)
        return {"ok": True, "count": total, "segments": affected, "warning": ""}


_service: Optional[LatinFixService] = None


def get_latinfix_service() -> LatinFixService:
    global _service
    if _service is None:
        _service = LatinFixService()
    return _service