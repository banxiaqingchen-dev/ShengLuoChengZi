"""替换域路由：任务列表、全文、预览、应用、撤销、词表。

注意路由定义顺序：静态路径（/jobs、/rulesets）必须写在 /{job_id} 之前，
否则会被路径参数抢先匹配。

词表端点补上了旧 Gradio UI 的缺口：services 层早已实现 save/load/list，
但 tab_replace.py 从未提供控件，用户不可达。
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from app.api import deps, schemas
from app.services.latinfix_service import LatinFixError, get_latinfix_service
from app.i18n import t

router = APIRouter(prefix="/replace", tags=["replace"])


def _latin_out(cls, res: dict):
    """服务层 dict → 响应模型，只挑模型认识的字段。"""
    return cls(**{k: v for k, v in (res or {}).items() if k in cls.model_fields})


def _rules(inp: schemas.RulesIn) -> list[dict]:
    """Pydantic 规则 → ReplaceService._parse_rules 可消费的 dict 列表。"""
    return [r.model_dump() for r in inp.rules]


# ── 静态路径必须先定义 ──────────────────────────────────
@router.get("/jobs", response_model=list[schemas.JobListItem])
async def list_jobs() -> list[schemas.JobListItem]:
    """已完成任务列表（替换页的任务下拉）。"""
    items = []
    for job in deps.transcribe().list_job_refs():
        if getattr(job, "status", None) is None:
            continue
        if getattr(job.status, "value", "") != "done" or not getattr(job, "artifacts", None):
            continue
        items.append(schemas.JobListItem(**deps.job_to_item(job)))
    items.sort(key=lambda x: x.created_at, reverse=True)
    return items


@router.get("/rulesets", response_model=list[str])
async def list_rulesets() -> list[str]:
    """已保存的词表名列表。"""
    return deps.replace().list_rulesets()


@router.post("/rulesets", response_model=schemas.RulesetOut)
async def save_ruleset(inp: schemas.RulesetIn) -> schemas.RulesetOut:
    """保存词表到 config/rulesets/<name>.json。"""
    res = deps.replace().save_ruleset(inp.name, _rules(schemas.RulesIn(rules=inp.rules)))
    return schemas.RulesetOut(ok=bool(res.get("ok")), name=inp.name,
                              rules=inp.rules, message=res.get("message", ""))


@router.get("/rulesets/{name}", response_model=schemas.RulesetOut)
async def load_ruleset(name: str) -> schemas.RulesetOut:
    """按名加载词表。"""
    res = deps.replace().load_ruleset(name)
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=res.get("message") or t("词表不存在"))
    return schemas.RulesetOut(
        ok=True, name=name,
        rules=[schemas.RuleIn(**r) for r in res.get("rules", [])],
        message=res.get("message", ""),
    )


# ── 任务相关 ────────────────────────────────────────────
@router.get("/{job_id}/text", response_model=schemas.TextOut)
async def get_text(job_id: str) -> schemas.TextOut:
    """任务转写全文。"""
    return schemas.TextOut(text=deps.replace().get_text(job_id))


@router.post("/{job_id}/preview", response_model=schemas.PreviewOut)
async def preview(job_id: str, inp: schemas.RulesIn) -> schemas.PreviewOut:
    """预览：命中统计 + 替换后效果 HTML（旧词删除线、新词绿色）。"""
    svc = deps.replace()
    rules = _rules(inp)
    stat = await deps.run_sync(lambda: svc.preview(job_id, rules))
    html = await deps.run_sync(lambda: svc.render_replaced(job_id, rules))
    return schemas.PreviewOut(
        total_matches=int(stat.get("total_matches", 0)),
        affected_segments=int(stat.get("affected_segments", 0)),
        samples=stat.get("samples", []),
        invalid_rules=stat.get("invalid_rules", []),
        html=html,
    )


def _action_result(res: dict, svc) -> schemas.ActionResult:
    """把 ReplaceResult 字典 + 最新全文/预览打包成统一响应。"""
    return schemas.ActionResult(
        ok=bool(res.get("ok")), mode=res.get("mode", ""),
        message=res.get("message", ""), matched=int(res.get("matched", 0)),
    )


@router.post("/{job_id}/apply", response_model=schemas.ActionResult)
async def apply(job_id: str, inp: schemas.RulesIn) -> schemas.ActionResult:
    """全部替换：所有命中全部改掉。"""
    svc = deps.replace()
    rules = _rules(inp)
    res = await deps.run_sync(lambda: svc.apply(job_id, rules))
    out = _action_result(res, svc)
    out.text = svc.get_text(job_id)
    # service 已用替换前的文本生成对比 HTML，优先用它
    out.html = res.get("html") or svc.render_replaced(job_id, rules)
    return out


@router.post("/{job_id}/apply-first", response_model=schemas.ActionResult)
async def apply_first(job_id: str, inp: schemas.RulesIn) -> schemas.ActionResult:
    """替换一个：不管查到多少处，只替换第一处。"""
    svc = deps.replace()
    rules = _rules(inp)
    res = await deps.run_sync(lambda: svc.apply_first(job_id, rules))
    out = _action_result(res, svc)
    out.text = svc.get_text(job_id)
    out.html = res.get("html") or svc.render_replaced(job_id, rules)
    return out


@router.post("/{job_id}/undo", response_model=schemas.ActionResult)
async def undo(job_id: str) -> schemas.ActionResult:
    """撤销替换，还原到首次替换前的快照。"""
    svc = deps.replace()
    res = await deps.run_sync(lambda: svc.undo(job_id))
    out = _action_result(res, svc)
    out.text = svc.get_text(job_id)
    out.html = svc.render_replaced(job_id, [])
    return out

# ── 术语变体自动归一（无需术语表）────────────────────────
@router.get("/{job_id}/termfix", response_model=schemas.TermFixOut)
async def termfix_plan(job_id: str, refresh: bool = False) -> schemas.TermFixOut:
    """扫描全文的术语变体；默认读转写时落盘的报告，refresh=true 按当前文本重算。"""
    svc = deps.replace()
    res = await deps.run_sync(lambda: svc.termfix_plan(job_id, use_cache=not refresh))
    return schemas.TermFixOut(**{k: v for k, v in res.items()
                                 if k in schemas.TermFixOut.model_fields})


@router.post("/{job_id}/termfix/apply", response_model=schemas.TermFixApplyOut)
async def termfix_apply(job_id: str,
                        inp: schemas.TermFixApplyIn) -> schemas.TermFixApplyOut:
    """按类别或指定术语键统一写法，并重建全部格式；dry_run=true 只回预测。

    overrides 允许用户把自动识别的写法手工改成正确写法（如 webcoding → vibe coding）。
    """
    svc = deps.replace()
    res = await deps.run_sync(lambda: svc.termfix_apply(
        job_id, kinds=inp.kinds or None, keys=inp.keys or None,
        dry_run=inp.dry_run, overrides=inp.overrides or None))
    out = schemas.TermFixApplyOut(**{k: v for k, v in res.items()
                                     if k in schemas.TermFixApplyOut.model_fields})
    if res.get("mode") == "applied":
        out.text = svc.get_text(job_id)
    return out

# ── 术语词典固化（形态 + 音译拦截）─────────────────────────
@router.get("/{job_id}/glossary", response_model=schemas.GlossaryOut)
async def glossary_plan(job_id: str) -> schemas.GlossaryOut:
    """看这篇转写还有哪些术语能按内置词典改回英文原形（含音译）。"""
    svc = deps.replace()
    res = await deps.run_sync(lambda: svc.glossary_plan(job_id))
    return schemas.GlossaryOut(**{k: v for k, v in res.items()
                                 if k in schemas.GlossaryOut.model_fields})


@router.post("/{job_id}/glossary/apply", response_model=schemas.GlossaryApplyOut)
async def glossary_apply(job_id: str,
                         inp: schemas.GlossaryApplyIn) -> schemas.GlossaryApplyOut:
    """按词典固化术语并重建全部格式；dry_run=true 只回预测。

    force_guard=true 连 guard 级（reg / pass 这类短词）一起改，用于「整篇都错」的音频。
    """
    svc = deps.replace()
    res = await deps.run_sync(lambda: svc.glossary_apply(
        job_id, keys=inp.keys or None, force_guard=inp.force_guard,
        dry_run=inp.dry_run))
    out = schemas.GlossaryApplyOut(**{k: v for k, v in res.items()
                                     if k in schemas.GlossaryApplyOut.model_fields})
    if res.get("mode") == "applied":
        out.text = svc.get_text(job_id)
    return out


# ── 英文原形校准（精校顺带产出的清单）──────────────────────
@router.get("/{job_id}/latinfix", response_model=schemas.LatinFixOut)
async def latinfix_plan(job_id: str) -> schemas.LatinFixOut:
    """读精校时顺带产出的候选清单，并按当前精校稿重算次数。"""
    svc = get_latinfix_service()
    try:
        res = await deps.run_sync(lambda: svc.plan(job_id))
    except LatinFixError as e:
        raise HTTPException(status_code=e.code, detail=e.message)
    return _latin_out(schemas.LatinFixOut, res)


@router.post("/{job_id}/latinfix/scan", response_model=schemas.LatinFixOut)
async def latinfix_scan(job_id: str) -> schemas.LatinFixOut:
    """重扫候选：按最新精校稿重算出现次数与上下文。精校未完成返回 409。"""
    svc = get_latinfix_service()
    try:
        res = await deps.run_sync(lambda: svc.scan(job_id))
    except LatinFixError as e:
        raise HTTPException(status_code=e.code, detail=e.message)
    return _latin_out(schemas.LatinFixOut, res)


@router.post("/{job_id}/latinfix/apply", response_model=schemas.LatinFixApplyOut)
async def latinfix_apply(job_id: str,
                         inp: schemas.LatinFixApplyIn) -> schemas.LatinFixApplyOut:
    """把勾选的英文原形写进精校版产物。

    also_original 默认 false：原转写写即生效、不参与撤销链，由用户每次主动选。
    """
    svc = get_latinfix_service()
    try:
        res = await deps.run_sync(lambda: svc.apply(
            job_id,
            picks=[p.model_dump() for p in inp.picks],
            also_glossary=inp.also_glossary,
            also_original=inp.also_original))
    except LatinFixError as e:
        raise HTTPException(status_code=e.code, detail=e.message)
    return _latin_out(schemas.LatinFixApplyOut, res)


@router.post("/{job_id}/latinfix/undo", response_model=schemas.LatinFixApplyOut)
async def latinfix_undo(job_id: str) -> schemas.LatinFixApplyOut:
    """撤销校准：只恢复精校版产物，原转写不动。"""
    svc = get_latinfix_service()
    try:
        res = await deps.run_sync(lambda: svc.undo(job_id))
    except LatinFixError as e:
        raise HTTPException(status_code=e.code, detail=e.message)
    return _latin_out(schemas.LatinFixApplyOut, res)
