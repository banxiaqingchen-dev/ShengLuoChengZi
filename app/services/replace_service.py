"""文本精校服务（services 层）。

职责：
- 预览：统计将替换的处数 + 上下文样例 + 非法规则
- 应用：把规则作用到 Job.segments[].text（唯一数据源）→ 重建全部 5 种格式 → 覆盖 artifacts/contents
- 撤销：用 Job.segments_original 快照还原并重建
- 词表持久化：config/rulesets/*.json 命名保存/加载

分层铁律：本层可 import infra（job_store / config_store / formats）；ui 只调本层动词方法 + as_dict()。
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Optional

from app.core import glossary as G
from app.core import replace as R
from app.core import termfix as T
from app.core.models import Job, JobStatus, Segment
from app.core.replace_types import ReplacePreview, ReplaceResult, ReplaceRule
from app.core import formats as fmt
from app.infra import paths
from app.i18n import t
from app.infra.config_store import get_config
from app.infra.job_store import JobStore, get_job_store
from app.services.transcribe_service import get_service

__all__ = ["ReplaceService", "get_replace_service"]

log = logging.getLogger(__name__)

_RULESET_DIR = "config/rulesets"

# 词表术语在本文里的真实写法：允许词内出现空白/连字符/下划线/间隔号等分隔符，
# 只在字母数字边界上命中，避免「RAG」在「storage」里被当成命中
_LOOSE_SEP = r"[\s\-_/·、]*"


def _loose_pattern(needle: str) -> Optional[re.Pattern]:
    """把术语写法编成宽容正则：忽略大小写与词内分隔符，前后加字母数字边界。"""
    chars = [c for c in (needle or "") if c.isalnum()]
    if len(chars) < 2:
        return None
    body = _LOOSE_SEP.join(re.escape(c) for c in chars)
    head = r"(?<![A-Za-z0-9])" if chars[0].isascii() else ""
    tail = r"(?![A-Za-z0-9])" if chars[-1].isascii() else ""
    try:
        return re.compile(head + body + tail, re.IGNORECASE)
    except re.error:
        return None



def _stat_of(stats, *names) -> int:
    """取改写函数的统计值：词典与归一给 dict，文本替换给 ReplacePreview 对象。"""
    if isinstance(stats, dict):
        for name in names:
            if stats.get(name) is not None:
                return int(stats.get(name) or 0)
        return 0
    for name in names:
        value = getattr(stats, name, None)
        if value is not None:
            return int(value or 0)
    return 0


class ReplaceService:
    """文本精校服务。进程内单例（与 JobStore 同生命周期）。"""

    def __init__(self, store: Optional[JobStore] = None) -> None:
        self._store = store or get_job_store()
        # 词典预览缓存的形状是 {任务ID: (签名, 结果)}，签名见 glossary_plan
        self._gloss_cache: dict[str, tuple] = {}

    # ── 规则解析 ────────────────────────────────────────
    @staticmethod
    def _parse_rules(rows) -> list[ReplaceRule]:
        rules: list[ReplaceRule] = []
        for row in rows or []:
            if not row:
                continue
            if isinstance(row, ReplaceRule):
                rules.append(row)
                continue
            if isinstance(row, (list, tuple)):
                rules.append(ReplaceRule.from_row(row))
            elif isinstance(row, dict):
                rules.append(ReplaceRule(**{k: row.get(k, "") for k in
                                           ("find", "replace", "mode", "enabled", "note")}))
        return rules

    # ── 预览 ────────────────────────────────────────────
    def preview(self, job_id: str, rules) -> dict:
        job = self._store.get(job_id)
        if not job or not job.segments:
            return ReplacePreview().as_dict()
        parsed = self._parse_rules(rules)
        _new, preview = R.apply_rules_to_segments(job.segments, parsed)
        return preview.as_dict()

    # ── 全文读取（供 UI 展示转写结果，让用户通读发现错误词）──
    def get_text(self, job_id: str) -> str:
        """返回任务的转写全文（段落文本以换行拼接）。无任务/无段落返回空串。"""
        job = self._store.peek(job_id)
        if not job or not job.segments:
            return ""
        return "\n".join(s.text for s in job.segments)

    def render_highlight(self, job_id: str, rules) -> str:
        """按规则把命中词高亮的 HTML（供「预览」按钮展示）。无规则时仅展示全文。"""
        job = self._store.get(job_id)
        if not job or not job.segments:
            return ("<p style='color:#999'>" + t("（该任务没有可显示文本）")
                + "</p>")
        text = self.get_text(job_id)
        parsed = self._parse_rules(rules)
        if not parsed:
            from html import escape
            return (f"<style>{R._CSS}</style>"
                    f"<div class='rp-hl'>{escape(text)}</div>")
        return R.highlight_html(text, parsed)

    def render_replaced(self, job_id: str, rules) -> str:
        """生成「替换后效果」HTML：原词删除线，新词绿色，让用户直接看到结果。"""
        job = self._store.get(job_id)
        if not job or not job.segments:
            return ("<p style='color:#999'>" + t("（该任务没有可显示文本）")
                + "</p>")
        text = self.get_text(job_id)
        parsed = self._parse_rules(rules)
        if not parsed:
            from html import escape
            return (f"<style>{R._CSS}</style>"
                    f"<div class='rp-hl'>{escape(text)}</div>")
        return R.replaced_html(text, parsed)

    # ── 重建格式（与 job_runner._finish_segments 同一个约定）──
    def _rebuild(self, job_id: str, segments: list[Segment], text: str) -> None:
        job = self._store.get(job_id)
        base = os.path.splitext(os.path.basename(job.source_path))[0][:40] or "transcript"
        seg_dicts = [s.__dict__ for s in segments]
        cache: dict = {
            "json": {"text": text, "segments": seg_dicts},
            "text": text, "segments": seg_dicts,
        }
        # 重建会覆盖 txt，来源标注必须一起写回，否则替换一次就丢了
        from app.services.engine_service import engine_of_model

        header = fmt.source_header(engine_of_model(job.options.model_id or ""),
                                   job.options.model_id, job.device or "")
        fmt.build_all_formats(cache, base, str(paths.job_output_dir(job_id)), header)
        for code, files in (cache.get("files") or {}).items():
            self._store.set_artifacts(job_id, code, files)
        for code, content in (cache.get("contents") or {}).items():
            self._store.set_contents(job_id, code, content)

    # ── 精校稿同步 ──────────────────────────────────────
    def _sync_polish(self, job_id: str, editor, note: str) -> dict:
        """把同一批改写铺到精校稿上（有精校稿才做）。

        editor(segments) -> (new_segments, stats)，stats 至少含 matched / segments。
        精校稿缺失、或这次改写没命中精校正文，都静默跳过，绝不阻断原文替换；
        真出错也只记日志并把「同步失败」带回消息，不让已经落地的原文改动白做。
        """
        try:
            from app.services.polish_service import get_polish_service
            ps = get_polish_service()
            # 精校正跑着的时候别插一脚：它结稿时会按最新原文重写整套产物，
            # 这时候改精校稿只会被覆盖，干脆留给它按改好的原文重跑
            if str((ps.status(job_id) or {}).get("status") or "") in ("running", "queued"):
                return {"exists": True, "matched": 0, "busy": True}
            pol = ps.polished_segments(job_id)
            if not pol:
                return {"exists": False, "matched": 0}
            segs_in = list(pol.get("segments") or [])
            before = [s.text for s in segs_in]
            new_segs, stats = editor(segs_in)
            matched = _stat_of(stats, "matched", "total_matches")
            # 命中不等于改动：规则把「Markdown」再替换成「Markdown」时命中数不为 0，
            # 正文一字未改，这种不该重写整套精校产物，也不该占掉撤销快照
            changed = sum(1 for i, s in enumerate(new_segs)
                          if i >= len(before) or s.text != before[i])
            if matched <= 0 or changed <= 0:
                return {"exists": True, "matched": 0, "unchanged": True}
            # 快照只存第一次：撤销一次回到最初，与 segments_original 同口径
            ps.snapshot_for_swap(job_id, segs_in)
            ps.write_segments(job_id, new_segs, level=str(pol.get("level") or ""), note=note)
            return {"exists": True, "matched": matched,
                    "segments": _stat_of(stats, "segments", "affected_segments")}
        except Exception as e:  # noqa: BLE001 精校侧出错不该回滚原文
            log.warning("精校稿同步失败 job=%s：%s", job_id, e, exc_info=True)
            return {"exists": False, "matched": 0, "error": True}

    @staticmethod
    def _polish_note(sync: dict) -> str:
        """替换结果里追加一句精校版状态，界面上一眼看出精校稿有没有跟着改。"""
        if not sync:
            return ""
        if sync.get("error"):
            return "；" + t("精校版同步失败")
        if not sync.get("exists"):
            return ""
        if sync.get("busy"):
            return "；" + t("精校进行中，未同步精校版")
        if sync.get("unchanged"):
            return "；" + t("精校版无需改动")
        return "；" + t("精校版同步 {count} 处", count=int(sync.get("matched") or 0))

    # ── 应用 ────────────────────────────────────────────
    def apply(self, job_id: str, rules) -> dict:
        job = self._store.get(job_id)
        if not job:
            return ReplaceResult(False, "error", t("任务不存在")).as_dict()
        if job.status is not JobStatus.DONE:
            return ReplaceResult(False, "error", t("仅已完成（done）的任务可替换")).as_dict()
        if not job.segments:
            return ReplaceResult(False, "error", t("该任务没有可替换的段落")).as_dict()

        parsed = self._parse_rules(rules)
        # 替换前先抓一份文本。文本改完再渲染就找不到旧词，界面上点「替换」
        # 会看不到删除线与绿色新词。这里先用旧文本生成对比 HTML 一并返回。
        before_text = "\n".join(s.text for s in job.segments)
        # 首次替换前快照，供撤销
        if not job.segments_original:
            self._store.update(job_id, segments_original=copy.deepcopy(job.segments))

        new_segs, preview = R.apply_rules_to_segments(job.segments, parsed)
        text = "\n".join(s.text for s in new_segs)
        self._store.set_segments(job_id, new_segs, text=text)
        self._rebuild(job_id, new_segs, text)
        # 同一套规则同时落到精校稿：精校正文与读者看到的成品不能只改一半
        sync = self._sync_polish(
            job_id, lambda segs: R.apply_rules_to_segments(segs, parsed), note="replace")
        out = ReplaceResult(
            True, "applied",
            t("已替换 {matches} 处（影响 {segments} 段）",
              matches=preview.total_matches, segments=preview.affected_segments)
            + (t("；{count} 条规则跳过", count=len(preview.invalid_rules))
               if preview.invalid_rules else "")
            + self._polish_note(sync),
            matched=preview.total_matches,
        ).as_dict()
        if parsed:
            out["html"] = R.replaced_html(before_text, parsed)
        return out

    # ── 替换一个（只替换第一处命中）──────────────────────
    def apply_first(self, job_id: str, rules) -> dict:
        """只替换全部命中中的第一处（规则顺序 × 段落顺序取最早出现）。"""
        job = self._store.get(job_id)
        if not job:
            return ReplaceResult(False, "error", t("任务不存在")).as_dict()
        if job.status is not JobStatus.DONE:
            return ReplaceResult(False, "error", t("仅已完成（done）的任务可替换")).as_dict()
        if not job.segments:
            return ReplaceResult(False, "error", t("该任务没有可替换的段落")).as_dict()

        parsed = self._parse_rules(rules)
        if not parsed:
            return ReplaceResult(False, "error", t("请填写至少一条规则（查找内容）")).as_dict()
        # 同 apply：先抓旧文本，替换后仍要能看到对比高亮
        before_text = "\n".join(s.text for s in job.segments)
        # 首次替换前快照，供撤销
        if not job.segments_original:
            self._store.update(job_id, segments_original=copy.deepcopy(job.segments))

        new_segs, preview = R.apply_first_match(job.segments, parsed)
        if preview.total_matches == 0:
            return ReplaceResult(
                False, "no_match",
                t("没有找到匹配内容（规则未命中或已全部替换完）")).as_dict()

        text = "\n".join(s.text for s in new_segs)
        self._store.set_segments(job_id, new_segs, text=text)
        self._rebuild(job_id, new_segs, text)
        # 精校稿同样只改第一处，保持「一次改一处」的节奏
        sync = self._sync_polish(
            job_id, lambda segs: R.apply_first_match(segs, parsed), note="replace-one")
        out = ReplaceResult(
            True, "applied",
            t("已替换第 1 处（第 {seg} 段：「{context}」）",
              seg=preview.samples[0]["seg"] + 1,
              context=preview.samples[0]["context"])
            + self._polish_note(sync),
            matched=1,
        ).as_dict()
        out["html"] = R.replaced_html(before_text, parsed)
        return out

    # ── 撤销 ────────────────────────────────────────────
    def undo(self, job_id: str) -> dict:
        job = self._store.get(job_id)
        if not job:
            return ReplaceResult(False, "error", t("任务不存在")).as_dict()
        if not job.segments_original:
            return ReplaceResult(False, "error", t("没有可撤销的替换（未做过替换或已还原）")).as_dict()
        orig = job.segments_original
        text = "\n".join(s.text for s in orig)
        self._store.set_segments(job_id, orig, text=text)
        self._rebuild(job_id, orig, text)
        # 精校稿一起回滚，否则原文撤了、精校版还留着那批改动
        try:
            from app.services.polish_service import get_polish_service
            get_polish_service().restore_swap(job_id)
        except Exception as e:  # noqa: BLE001 精校稿回滚失败不该挡住原文撤销
            log.warning("精校稿回滚失败 job=%s：%s", job_id, e, exc_info=True)
        # 清空快照，避免二次撤销误用
        self._store.update(job_id, segments_original=[])
        return ReplaceResult(True, "undone", t("已撤销替换并重建全部格式")).as_dict()

    # ── 术语变体自动归一（无需术语表）────────────────────
    _TERMFIX_FILE = "termfix.json"
    _KINDS = (T.KIND_MERGE, T.KIND_BRAND, T.KIND_CASE, T.KIND_NEAR)

    def _termfix_path(self, job_id: str) -> Path:
        return paths.job_dir(job_id) / self._TERMFIX_FILE

    @classmethod
    def _termfix_cfg(cls) -> dict:
        """读 termfix 配置（缺省值与 settings.default.json 保持一致）。"""
        cfg = get_config().get("termfix") or {}
        kinds = [k for k in (cfg.get("auto_kinds") or list(T.AUTO_KINDS)) if k in cls._KINDS]
        return {
            "enabled": bool(cfg.get("enabled", True)),
            "near": bool(cfg.get("near", True)),
            "ratio": float(cfg.get("near_ratio", 90.0) or 90.0),
            "protect": list(cfg.get("protect") or []),
            "auto_kinds": kinds or list(T.AUTO_KINDS),
        }

    def termfix_plan(self, job_id: str, use_cache: bool = True) -> dict:
        """扫描全文，找出同一术语的多种写法（同键变体 + 跨键近似）。

        默认优先返回转写时 job_runner 落盘的报告，避免每次进页面都重扫长文本；
        use_cache=False 时按当前段落重新计算（用户改过文本后要重算）。
        """
        job = self._store.peek(job_id)
        if not job:
            return {"ok": False, "message": t("任务不存在"), "groups": []}
        if not job.segments:
            return {"ok": False, "message": t("该任务还没有可分析的段落"), "groups": []}

        cfg = self._termfix_cfg()
        path = self._termfix_path(job_id)
        # 报告失效有两条判据，命中任一条都要按当前段落重算：
        # 1) 「归一之后写的、但不是按归一后文本重算的」老快照；
        # 2) 文本指纹与报告里记的不一致（精校替换、撤销归一、手工改段都会让旧报告失真）。
        # 少了第 2 条，转写时落盘的报告会一直挂在界面上，用户点「统一」却只会看到「已是统一写法」。
        sig = T.text_signature(job.segments)
        stale = False
        if use_cache and path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                stale = bool(data.get("applied_at")) and not data.get("scanned_after_apply")
                if not stale and data.get("text_sig") != sig:
                    stale = True
                if not stale:
                    data["groups"] = [g for g in (data.get("groups") or [])
                                      if int(g.get("changed") or 0) > 0]
                    # 自举提示词是喂给下一次转写的旁路信息，报告里存过就直接复用。
                    # 原来不管命中缓存与否都把全文英文词重扫一遍，长稿白等几十毫秒。
                    if not data.get("suggested_prompt"):
                        data["suggested_prompt"] = T.suggest_prompt(
                            job.segments, protect_extra=cfg["protect"])
                    data.update({"ok": True, "cached": True})
                    return data
            except (OSError, json.JSONDecodeError):
                pass                                  # 报告坏了就重算，不报错

        # 没有术语表时的替代来源：从本文的高频英文词自举提示词，喂给下一次转写。
        # 只在真要重算时才跑，命中缓存不碰全文。
        prompt = T.suggest_prompt(job.segments, protect_extra=cfg["protect"])
        plan = T.build_plan(job.segments, near=cfg["near"], ratio=cfg["ratio"],
                            protect_extra=cfg["protect"])
        data = plan.as_dict()
        data.update({"ok": True, "cached": False, "auto_kinds": list(cfg["auto_kinds"]),
                     "suggested_prompt": prompt, "text_sig": sig,
                     "groups": [g for g in data["groups"] if g["changed"] > 0]})
        # 重算结果写回，下次进页面直接用，不用再扫
        try:
            kept = data.get("applied_at")
            path.write_text(json.dumps({**data, "cached": False,
                                        "scanned_after_apply": True,
                                        **({"applied_at": kept} if kept else {})},
                                       ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
        return data

    @staticmethod
    def _termfix_samples(groups: list, kinds: list, limit: int = 40) -> list:
        """把待改写项摊平成「旧写法 → 新写法 × 次数」清单，供 UI 直接展示。"""
        wanted = set(kinds)
        out: list = []
        for g in groups:
            if g.get("kind") not in wanted:
                continue
            canonical = g.get("canonical") or ""
            for s in g.get("surfaces") or []:
                if s.get("text") and s["text"] != canonical:
                    out.append({"find": s["text"], "replace": canonical,
                                "count": int(s.get("count") or 0),
                                "kind": g.get("kind"), "key": g.get("key"),
                                "seg": int(s.get("seg") if s.get("seg") is not None else -1)})
        out.sort(key=lambda x: (-x["count"], x["find"]))
        return out[:limit]

    @staticmethod
    def _term_key(text) -> str:
        """写法的归一键：忽略大小写与分隔符（vibe coding / VibeCoding / vibecoding 同键）。"""
        return re.sub(r"[\s_\-]+", "", str(text or "")).lower()

    @classmethod
    def _apply_overrides(cls, groups: list, overrides=None) -> list:
        """把手改的目标写法合进分组，返回新列表（不改动扫描结果本身）。

        用户改的写法可能是个全新词（webcoding -> vibe coding），此时组内所有写法
        都要改过去，可统一处数按新目标重算；同时要把这个新写法从别的组里保护起来，
        否则另一组会把刚统一好的写法又改回它的自动识别结果。
        """
        if not overrides:
            return groups

        manual: dict = {}       # 组键 -> 用户指定的写法
        targets: set = set()    # 用户认可的写法（归一键）
        for g in groups:
            raw = overrides.get(g.get("key"))
            target = raw.strip() if isinstance(raw, str) else ""
            if target and target != (g.get("canonical") or "").strip():
                manual[g.get("key")] = target
                targets.add(cls._term_key(target))
        if not manual:
            return groups

        out: list = []
        for g in groups:
            surfaces = g.get("surfaces") or []
            if g.get("key") in manual:
                target = manual[g.get("key")]
                changed = sum(int(x.get("count") or 0) for x in surfaces
                              if x.get("text") != target)
                out.append({**g, "canonical": target, "changed": changed, "manual": True})
                continue
            kept = [x for x in surfaces if cls._term_key(x.get("text")) not in targets]
            if len(kept) == len(surfaces):
                out.append(g)
                continue
            canonical = g.get("canonical") or ""
            changed = sum(int(x.get("count") or 0) for x in kept
                          if x.get("text") != canonical)
            out.append({**g, "surfaces": kept, "changed": changed})
        return out

    def termfix_apply(self, job_id: str, kinds=None, keys=None,
                      dry_run: bool = False, overrides=None) -> dict:
        """应用术语归一：按类别（或指定术语键）改写段落并重建全部格式。

        overrides 允许用户手工指定某组术语的正确写法（自动识别不一定对，
        如把 webcoding 改成 vibe coding）；只作用于本次调用，不写回扫描报告缓存。

        可撤销 —— 与文本精校共用 job.segments_original 快照。
        """
        job = self._store.get(job_id)
        if not job:
            return {"ok": False, "mode": "error", "message": t("任务不存在")}
        if job.status is not JobStatus.DONE:
            return {"ok": False, "mode": "error", "message": t("仅已完成（done）的任务可归一")}
        if not job.segments:
            return {"ok": False, "mode": "error", "message": t("该任务没有可归一的段落")}

        cfg = self._termfix_cfg()
        # 勾了具体术语键即为用户明确指定，不再按低风险类别过滤
        # （否则用户勾选的「拼写近似」组会被 auto_kinds 挡掉，点了没反应）
        wanted_keys = [str(k) for k in (keys or []) if str(k)]
        pool = list(self._KINDS) if wanted_keys else cfg["auto_kinds"]
        use_kinds = [k for k in (kinds or pool) if k in self._KINDS]
        if not use_kinds:
            return {"ok": False, "mode": "error", "message": t("请至少选择一类待归一的问题")}

        data = self.termfix_plan(job_id, use_cache=False)
        if not data.get("ok"):
            return {"ok": False, "mode": "error", "message": data.get("message", t("扫描失败"))}
        groups = data.get("groups") or []
        if wanted_keys:
            wanted = set(wanted_keys)
            groups = [g for g in groups if g.get("key") in wanted]
        groups = self._apply_overrides(groups, overrides)
        plan = T.TermFixPlan.from_dict({"tokens": data.get("tokens"),
                                        "chars": data.get("chars"), "groups": groups})

        samples = self._termfix_samples(groups, use_kinds)
        new_segs, stats = T.normalize_segments(job.segments, plan, use_kinds)
        result = {"ok": True, "groups": groups, "applied_kinds": use_kinds,
                  "stats": stats, "samples": samples}
        if dry_run:
            result.update({"mode": "preview", "message":
                           t("将改写 {matches} 处（{segments} 段）",
                             matches=stats["matched"], segments=stats["segments"])})
            return result
        if stats["matched"] <= 0:
            result.update({"mode": "no_match", "message": t("没有需要改写的内容（已是统一写法）")})
            return result

        if not job.segments_original:
            self._store.update(job_id, segments_original=copy.deepcopy(job.segments))
        text = "\n".join(s.text for s in new_segs)
        self._store.set_segments(job_id, new_segs, text=text)
        self._rebuild(job_id, new_segs, text)
        # 精校稿按同一份统一计划、同一批类别改写，两处写法不会各统一一半
        sync = self._sync_polish(
            job_id, lambda segs: T.normalize_segments(segs, plan, use_kinds), note="termfix")
        # 报告同步刷新：按改写后的段落重算再落盘，缓存里存的是「应用后」的扫描结果。
        # 若沿用应用前的 data，刷新页面读缓存会再次看到刚统一掉的那批建议。
        try:
            fresh = T.build_plan(new_segs, near=cfg["near"], ratio=cfg["ratio"],
                                 protect_extra=cfg["protect"])
            data = fresh.as_dict()
            data.update({"ok": True, "cached": False,
                         "auto_kinds": list(cfg["auto_kinds"]),
                         "suggested_prompt": T.suggest_prompt(
                             new_segs, protect_extra=cfg["protect"]),
                         "applied_kinds": use_kinds, "applied_stats": stats,
                         "text_sig": T.text_signature(new_segs),
                         "applied_at": time.time(), "scanned_after_apply": True})
            data["groups"] = [g for g in data["groups"] if g.get("changed", 0) > 0]
            self._termfix_path(job_id).write_text(
                json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except (OSError, ValueError, KeyError, TypeError):
            pass
        result.update({"mode": "applied", "message":
                       t("已统一 {matches} 处术语写法（影响 {segments} 段）",
                         matches=stats["matched"], segments=stats["segments"])
                       + self._polish_note(sync)})
        return result

    # ── 词典固化（形态 + 音译）──────────────────────────
    def _glossary_cfg(self) -> dict:
        """词典配置：缺键给默认值，保证老配置文件也能直接用。"""
        cfg = dict(get_config().get("glossary") or {})
        cfg.setdefault("enabled", True)
        cfg.setdefault("force_guard", False)
        cfg.setdefault("prompt_limit", 18)
        cfg.setdefault("prompt_max_chars", 200)
        cfg.setdefault("custom", {})
        return cfg

    def _glossary_path(self, job_id: str) -> Path:
        return paths.job_dir(job_id) / "glossary.json"

    def _glossary_domain(self, job) -> str:
        """本任务用的行业表，判定口径与转写阶段同一套。

        不一致的后果很具体：转写时按 ai_pm 表能认出 SVLang，到了精校页扫描却用
        general 表，候选列表里根本没有这条，用户会觉得词表在转写阶段生效、在精校
        页失效。
        """
        try:
            return G.resolve_domain(
                str(getattr(job, "source_path", "") or ""),
                str(getattr(job, "title", "") or ""),
                str(getattr(getattr(job, "options", None), "domain", "") or ""),
                self._glossary_cfg())[0] or "general"
        except Exception:
            return "general"

    def glossary_plan(self, job_id: str) -> dict:
        """扫描词典可固化的位置：转写时已固化过的记 applied，未固化的记待办。"""
        job = self._store.peek(job_id)
        if not job:
            return {"ok": False, "message": t("任务不存在")}
        if not job.segments:
            return {"ok": False, "message": t("该任务没有可固化的段落")}

        cfg = self._glossary_cfg()
        entries = G.entries_from_config(cfg, self._glossary_domain(job))
        gpath = self._glossary_path(job_id)
        # 预览结果缓存：五千多段扫一遍两百多毫秒，用户在任务之间来回切会反复算同一份东西。
        # 签名带上文本指纹、词表内容、档位开关、已固化报告时间，任一项变了就重扫。
        tsig = T.text_signature(job.segments)
        try:
            gstamp = gpath.stat().st_mtime_ns
        except OSError:
            gstamp = 0
        sig = (tsig["segments"], tsig["crc32"], gstamp, bool(cfg.get("force_guard")),
               tuple((e.canonical, e.tier) for e in entries))
        hit = self._gloss_cache.get(job_id)
        if hit and hit[0] == sig:
            return dict(hit[1])
        # 一遍扫完拿到两个口径：全量候选（含 GUARD 级）+ 按证据就够改的处数。
        # 原来分两遍全文重扫，同样的匹配工作白做一遍，切任务时白等两百毫秒。
        _, scan = G.apply_segments(job.segments, entries, force_guard=True, dry_run=True)
        samples = list(scan.get("samples") or [])
        pending = sum(int(s.get("count") or 0) for s in samples)
        # 当前档位放开 GUARD 时，可改处数就是全量；否则用 strict 口径
        if cfg.get("force_guard"):
            auto_n = int(scan.get("plan_count") or 0)
        else:
            auto_n = int(scan.get("plan_count_strict") or scan.get("plan_count") or 0)
        # 已固化的明细来自转写出口落盘的报告，不能拿"当前还能改多少"冒充已改
        applied: list = []
        matched = 0
        try:
            p = gpath
            if p.exists():
                rep = json.loads(p.read_text(encoding="utf-8"))
                applied = list(rep.get("applied") or [])
                matched = int(rep.get("applied_count")
                              or rep.get("matched") or 0)
                # 替换页手动固化过的，比转写报告更新，优先采信
                last = (rep.get("last_apply") or {}).get("stats") or {}
                if int(last.get("matched") or 0) > 0:
                    applied = list(last.get("detail") or []) or applied
                    matched = int(last.get("matched") or 0)
        except Exception as e:          # noqa: BLE001 - 报告坏了不影响扫描
            log.warning("词典报告读取失败：%s", e)
        if not pending:
            msg = (t("未发现待固化的误识形态与音译") if not matched
                   else t("未发现待固化的误识形态；本次已固化 {count} 处", count=matched))
        elif auto_n >= pending:
            msg = t("{kinds} 类形态、{count} 处可固化",
                    kinds=len(samples), count=pending)
        elif auto_n:
            msg = t("{kinds} 类形态、{count} 处可固化（{auto} 处可直接固化，其余需强制）",
                    kinds=len(samples), count=pending, auto=auto_n)
        else:
            msg = t("{kinds} 类形态、{count} 处可固化（均需强制固化）",
                    kinds=len(samples), count=pending)
        if matched and pending:
            msg += t("；此前已固化 {count} 处", count=matched)
        pv = G.prompt_budget(entries)     # 提示词名额去向
        result = {
            "ok": True, "message": msg,
            "applied": applied, "applied_count": matched,
            "pending_count": pending, "auto_count": auto_n,
            "samples": samples, "entries": len(entries),
            "force_guard": bool(cfg.get("force_guard")),
            "custom": dict(cfg.get("custom") or {}),
            "suggested_prompt": G.prompt_terms(entries),
            "prompt_used": pv["used"],
            "prompt_total": pv["total"],
        }
        self._gloss_cache[job_id] = (sig, result)
        return result

    def glossary_apply(self, job_id: str, keys=None, force_guard: bool = False,
                       dry_run: bool = False) -> dict:
        """把词典固化写回段落并重建全部格式（可撤销，共用 segments_original 快照）。

        keys 为空 = 按配置档位全量固化；给了 keys = 只改用户勾选的误识形态。
        force_guard=True 时连 GUARD 级（无上下文证据的短词，如 reg / pass）也改。
        """
        job = self._store.get(job_id)
        if not job:
            return {"ok": False, "mode": "error", "message": t("任务不存在")}
        if job.status is not JobStatus.DONE:
            return {"ok": False, "mode": "error", "message": t("仅已完成（done）的任务可固化")}
        if not job.segments:
            return {"ok": False, "mode": "error", "message": t("该任务没有可固化的段落")}

        cfg = self._glossary_cfg()
        entries = G.entries_from_config(cfg, self._glossary_domain(job))
        wanted = [str(k) for k in (keys or []) if str(k)]
        if wanted:
            keyset = set(wanted)
            _, scan = G.apply_segments(job.segments, entries,
                                       force_guard=True, dry_run=True)
            picked = [s for s in (scan.get("samples") or [])
                      if str(s.get("find")) in keyset]
            if not picked:
                return {"ok": False, "mode": "error", "message": t("没有选中的误识形态")}
            # 用选中的样本反构造词条：find 是正则片段，原样编译，不再走边界判断
            entries = [G.GlossaryEntry(canonical=str(s.get("replace") or ""),
                                       variants=(str(s.get("find")),),
                                       tier=G.TIER_AUTO, tag=str(s.get("tag") or ""))
                       for s in picked]

        new_segs, stats = G.apply_segments(
            job.segments, entries,
            force_guard=bool(force_guard or cfg.get("force_guard")), dry_run=dry_run)
        result = {"ok": True, "stats": stats,
                  "samples": list(stats.get("samples") or []),
                  "detail": list(stats.get("detail") or [])}
        if dry_run:
            # dry_run 下 matched 恒为 0，可改容量在 plan_count
            result.update({"mode": "preview", "message":
                           t("将固化 {count} 处",
                             count=int(stats.get("plan_count", 0) or 0))})
            return result
        if int(stats.get("matched", 0)) <= 0:
            result.update({"mode": "no_match", "message": t("没有需要固化的内容（已是英文原形）")})
            return result

        if not job.segments_original:
            self._store.update(job_id, segments_original=copy.deepcopy(job.segments))
        text = "\n".join(s.text for s in new_segs)
        self._store.set_segments(job_id, new_segs, text=text)
        self._rebuild(job_id, new_segs, text)
        # 精校稿只改原文这批已确认的形态：detail 是这次真正改写过的 find→replace，
        # 用它们反构造词条再强制，免得在精校正文上重新做一遍证据判定、只改一半
        done = [d for d in (stats.get("detail") or []) if str(d.get("find") or "")]
        ents_done = [G.GlossaryEntry(canonical=str(d.get("replace") or ""),
                                     variants=(str(d.get("find")),),
                                     tier=G.TIER_AUTO) for d in done] or entries
        sync = self._sync_polish(
            job_id,
            lambda segs: G.apply_segments(
                segs, ents_done,
                force_guard=bool(force_guard or cfg.get("force_guard")), dry_run=False),
            note="glossary")
        # 报告同步刷新，替换页回看时不会再重复提示同一批误识
        try:
            plan = self.glossary_plan(job_id)
            plan.update({"last_apply": {"stats": stats, "at": time.time(),
                                        "keys": wanted or "all"},
                         "applied": list(stats.get("detail") or []),
                         "applied_count": int(stats.get("matched", 0) or 0)})
            self._glossary_path(job_id).write_text(
                json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
        result.update({"mode": "applied", "message":
                       t("已固化 {matches} 处术语（影响 {segments} 段）",
                         matches=stats["matched"], segments=stats["segments"])
                       + self._polish_note(sync)})
        return result

    # ── 词表持久化 ──────────────────────────────────────
    def _ruleset_path(self, name: str) -> Path:
        d = paths.app_root() / _RULESET_DIR
        d.mkdir(parents=True, exist_ok=True)
        safe = "".join(c for c in name if c.isalnum() or c in "-_") or "ruleset"
        return d / f"{safe}.json"

    def save_ruleset(self, name: str, rules) -> dict:
        if not name:
            return ReplaceResult(False, "error", t("请填写词表名称")).as_dict()
        parsed = self._parse_rules(rules)
        data = {"name": name, "rules": [r.as_dict() for r in parsed if r.find]}
        try:
            self._ruleset_path(name).write_text(
                json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as e:
            return ReplaceResult(False, "error",
                                 t("保存失败：{error}", error=e)).as_dict()
        return ReplaceResult(True, "saved",
                             t("词表「{name}」已保存（{count} 条）",
                               name=name, count=len(data["rules"]))).as_dict()

    def load_ruleset(self, name: str) -> dict:
        p = self._ruleset_path(name)
        if not p.exists():
            return {"ok": False, "rules": [],
                    "message": t("词表不存在：{name}", name=name)}
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            rules = [ReplaceRule(**r) for r in data.get("rules", [])]
        except (OSError, json.JSONDecodeError) as e:
            return {"ok": False, "rules": [],
                    "message": t("读取失败：{error}", error=e)}
        return {"ok": True, "rules": [r.as_dict() for r in rules],
                "message": t("已加载词表「{name}」（{count} 条）",
                             name=name, count=len(rules))}

    def list_rulesets(self) -> list[str]:
        d = paths.app_root() / _RULESET_DIR
        if not d.is_dir():
            return []
        return sorted(p.stem for p in d.glob("*.json"))


# 进程内单例
_shared: Optional["ReplaceService"] = None


def get_replace_service() -> "ReplaceService":
    global _shared
    if _shared is None:
        # 与转写服务共享同一 JobStore：replace 是「唯一数据源」的就地改写，
        # 必须作用于转写任务所在的同一内存仓库，否则 apply 写入的替换结果
        # 与 transcribe 的 pick/预览读取的是两份不同状态（见 on_download）。
        _shared = ReplaceService(store=get_service()._store)
    return _shared
