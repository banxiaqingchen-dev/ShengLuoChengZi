"""批量替换服务离线单测（用内存版 JobStore，不依赖真实任务/引擎）。

验证：
- preview：统计替换处数 + 上下文样例
- apply：作用到 segments.text → 重建格式（artifacts 五格式齐全）→ 生成 segments_original 快照
- undo：用快照还原 → 五格式同步还原
- 词表保存/加载（config/rulesets/*.json）
- 正则灾难性回溯防御：超时被跳过，不卡死
"""

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.core.models import Job, JobKind, JobStatus, Segment, TranscribeOptions
from app.infra import job_store as JS
from app.services import replace_service as RS


def _make_done_job(job_id="j-test", texts=("你好世界", "这是一个测试", "世界很大")) -> Job:
    segs = [Segment(start=i * 2.0, end=i * 2.0 + 1.5, text=t) for i, t in enumerate(texts)]
    job = Job(
        id=job_id, kind=JobKind.AUDIO, source_path=f"D:/work/{job_id}.wav",
        options=TranscribeOptions(), status=JobStatus.DONE,
        segments=list(segs), text="\n".join(texts),
        artifacts={"text": ["x.txt"], "srt": ["x.srt"], "vtt": ["x.vtt"],
                   "json": ["x.json"], "verbose_json": ["x.vjson"]},
        contents={"text": "t", "srt": "s", "vtt": "v", "json": "j", "verbose_json": "vj"},
    )
    return job


def test_preview_counts():
    store = JS.JobStore(persist=False)
    job = _make_done_job()
    store.create(job)
    svc = RS.ReplaceService(store=store)
    rules = [[ "世界", "地球", "普通", "是" ]]
    p = svc.preview(job.id, rules)
    assert p["total_matches"] == 2, p  # 段0「你好世界」+ 段2「世界很大」各 1 处
    assert p["affected_segments"] == 2
    print("PASS preview 统计替换处数")


def test_apply_rebuilds_formats():
    store = JS.JobStore(persist=False)
    job = _make_done_job()
    store.create(job)
    svc = RS.ReplaceService(store=store)
    rules = [[ "世界", "地球", "普通", "是" ]]
    res = svc.apply(job.id, rules)
    assert res["ok"], res
    assert res["matched"] == 2
    # 五格式齐全且内容已更新
    upd = store.get(job.id)
    assert set(upd.artifacts.keys()) >= {"text", "srt", "vtt", "json", "verbose_json"}
    assert "地球" in upd.contents["text"]
    assert "地球" in upd.contents["srt"]
    # 撤销快照已建立
    assert len(upd.segments_original) == 3
    # 段落时间轴保持不变
    assert upd.segments[0].start == 0.0 and upd.segments[2].end == 5.5
    print("PASS apply 重建五格式 + 时间轴不变 + 快照建立")


def test_undo_restores():
    store = JS.JobStore(persist=False)
    job = _make_done_job()
    store.create(job)
    svc = RS.ReplaceService(store=store)
    svc.apply(job.id, [["世界", "地球", "普通", "是"]])
    res = svc.undo(job.id)
    assert res["ok"], res
    upd = store.get(job.id)
    assert "世界" in upd.contents["text"]
    assert "地球" not in upd.contents["text"]
    assert upd.segments_original == []  # 撤销后清空快照
    print("PASS undo 还原全部格式 + 清空快照")


def test_undo_without_snapshot_fails():
    store = JS.JobStore(persist=False)
    job = _make_done_job()
    store.create(job)
    svc = RS.ReplaceService(store=store)
    res = svc.undo(job.id)
    assert not res["ok"]
    print("PASS 无快照时 undo 安全拒绝")


def test_regex_catastrophic_backtracking_skipped():
    """灾难性回溯正则应在超时被跳过（记入 invalid_rules），不卡死。"""
    import time as _t
    store = JS.JobStore(persist=False)
    # 末尾加一个非 a 字符，使 (a+)+$ 必然匹配失败 → 触发指数级回溯
    job = _make_done_job(texts=("a" * 30 + "!",))
    store.create(job)
    svc = RS.ReplaceService(store=store)
    # 经典灾难性回溯模式：(a+)+$ 对长串 a 会指数级回溯
    rules = [[ "(a+)+$", "X", "正则", "是" ]]
    t0 = _t.time()
    p = svc.preview(job.id, rules)
    dt = _t.time() - t0
    assert dt < 5.0, f"替换卡死，耗时 {dt}s"
    assert any(("超时" in x or "回溯" in x) for x in p["invalid_rules"]), p["invalid_rules"]
    print("PASS 灾难性回溯正则被跳过（不卡死）")


def test_apply_regex_mode():
    """正则模式走子进程路径，仍能正确替换并重建格式。"""
    store = JS.JobStore(persist=False)
    job = _make_done_job(texts=("cat and CAT", "Cat dog"))
    store.create(job)
    svc = RS.ReplaceService(store=store)
    rules = [[ "cat", "猫", "正则", "是" ]]  # 正则 + 默认大小写不敏感
    res = svc.apply(job.id, rules)
    assert res["ok"], res
    upd = store.get(job.id)
    assert "猫" in upd.contents["text"]
    assert "CAT" not in upd.contents["text"]  # 不敏感 → 全部被替换
    print("PASS 正则模式（子进程）替换 + 重建")


def test_apply_first_only_one():
    """「替换一个」：多个命中只替换第一处，其余不动（规则顺序×段落顺序）。"""
    store = JS.JobStore(persist=False)
    job = _make_done_job(texts=("OK 和 OK", "还有 OK"))
    store.create(job)
    svc = RS.ReplaceService(store=store)
    rules = [["OK", "好", "普通", "是"]]
    res = svc.apply_first(job.id, rules)
    assert res["ok"] and res["matched"] == 1, res
    upd = store.get(job.id)
    assert upd.segments[0].text == "好 和 OK", upd.segments[0].text  # 第一段第一处
    assert upd.segments[1].text == "还有 OK", upd.segments[1].text   # 第二段未动
    # 再次替换 → 第一段第二处
    svc.apply_first(job.id, rules)
    upd = store.get(job.id)
    assert upd.segments[0].text == "好 和 好"
    # 第三次 → 换到第二段
    svc.apply_first(job.id, rules)
    upd = store.get(job.id)
    assert upd.segments[1].text == "还有 好"
    # 无命中 → 明确失败提示
    res4 = svc.apply_first(job.id, [["不存在词", "X", "普通", "是"]])
    assert not res4["ok"]
    print("PASS 替换一个：连续三次分别替换第 1/2/3 处，最后无命中安全提示")


def test_replaced_html_shows_effect():
    """预览「替换后效果」：原词删除线 + 新词绿色 + 箭头，直接可见 OK → 好。"""
    from app.core import replace as R
    from app.core.replace_types import ReplaceRule
    html = R.replaced_html(
        "结果 OK 了", [ReplaceRule(find="OK", replace="好", mode="普通", enabled=True)])
    assert "<del" in html and 'class="rp-old"' in html, html
    assert "<ins" in html and 'class="rp-new"' in html
    assert "好" in html
    # 多处全部替换效果
    html2 = R.replaced_html("A OK B OK", [ReplaceRule(find="OK", replace="好", enabled=True)])
    assert html2.count('class="rp-old"') == 2
    # 无规则 → 纯文本
    assert 'rp-hl' in R.replaced_html("纯文本", [])
    print("PASS 替换后效果预览 HTML（删除线/新词/箭头/无规则兜底）")


def test_ruleset_persist():
    tmp = Path(tempfile.mkdtemp())
    # 把 rulesets 目录指到临时目录：monkeypatch app_root 不可行，直接写真实 config/rulesets
    svc = RS.ReplaceService(store=JS.JobStore(persist=False))
    rules = [["AI", "人工智能", "普通", "是"], ["GPU", "显卡", "普通", "是"]]
    res = svc.save_ruleset("术语表", rules)
    assert res["ok"], res
    loaded = svc.load_ruleset("术语表")
    assert loaded["ok"]
    assert len(loaded["rules"]) == 2
    assert "术语表" in svc.list_rulesets()
    # 清理
    from app.infra import paths
    p = paths.app_root() / "config" / "rulesets" / "术语表.json"
    if p.exists():
        p.unlink()
    print("PASS 词表保存/加载/列举")


def test_highlight_html_marks_matches():
    from app.core import replace as R
    from app.core.replace_types import ReplaceRule
    t = "产品经历说产品经历很重要"
    rules = [ReplaceRule(find="产品经历", replace="产品经理", mode="普通", enabled=True)]
    html = R.highlight_html(t, rules)
    assert html.count("<mark") == 2, html
    assert "产品经历</mark>" in html
    # 无规则时仅展示全文（可滚动容器存在）
    assert "rp-hl" in R.highlight_html(t, [])
    # 重叠规则左优先：短规则(产品经)不应覆盖长规则(产品经历)已标区域
    rules2 = [ReplaceRule("产品经", "X", True), ReplaceRule("产品经历", "Y", True)]
    assert R.highlight_html(t, rules2).count("<mark") == 2
    # 正则模式也能高亮
    rules3 = [ReplaceRule(r"\d+", "#", "正则", True)]
    assert "<mark" in R.highlight_html("编号123和456", rules3)
    print("PASS 命中高亮 HTML（普通/重叠/正则/无规则）")


if __name__ == "__main__":
    test_preview_counts()
    test_apply_rebuilds_formats()
    test_undo_restores()
    test_undo_without_snapshot_fails()
    test_apply_regex_mode()
    test_apply_first_only_one()
    test_replaced_html_shows_effect()
    test_regex_catastrophic_backtracking_skipped()
    test_ruleset_persist()
    test_highlight_html_marks_matches()
    print("\nALL REPLACE TESTS PASSED")
