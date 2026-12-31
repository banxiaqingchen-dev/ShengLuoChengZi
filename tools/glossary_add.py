# -*- coding: utf-8 -*-
"""词表命令行：批量加词 / 查词 / 删词 / 重载。

用法（在项目根 D:\\Whisper 下执行）：
    python tools/glossary_add.py list                       # 列出全部词条
    python tools/glossary_add.py list -q 编程                # 按关键词过滤
    python tools/glossary_add.py sources                     # 列出词表文件
    python tools/glossary_add.py add "PaaS" "pass,帕斯" --tier guard --contexts 平台,层,云
    python tools/glossary_add.py add "Vibe Coding" "外比扣丁,外比扣的" --no-prompt
    python tools/glossary_add.py batch terms.json             # 从 json 批量导入
    python tools/glossary_add.py remove "PaaS"
    python tools/glossary_add.py reload

词条统一写入 config/glossary/user.json，可热加载，不必重启程序。
batch 的 json 支持三种写法：
    ["PaaS", "RAG"]                                    # 只要标准写法
    [{"canonical": "PaaS", "variants": ["pass"], "tier": "guard"}]
    {"PaaS": ["pass", "帕斯"], "RAG": ["拉格", "瑞格"]}
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:  # Windows 控制台中文输出兜底
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from app.core import glossary_store as store  # noqa: E402


def _split(text: str) -> list:
    return [p.strip() for p in str(text or "").replace("，", ",").split(",") if p.strip()]


def _load_batch(path: str) -> list:
    raw = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if isinstance(raw, dict) and ("entries" in raw or "terms" in raw):
        raw = raw.get("entries") or raw.get("terms") or []
    if isinstance(raw, dict):
        return [{"canonical": k, "variants": v} for k, v in raw.items()]
    return list(raw or [])


def cmd_list(args) -> int:
    snap = store.snapshot()
    keyword = (args.q or "").strip().lower()
    rows = snap["entries"]
    if keyword:
        rows = [r for r in rows
                if keyword in " ".join([r["canonical"], *r["aliases"], r["tag"]]).lower()]
    for row in rows:
        print("%-22s %-6s %-7s %s" % (row["canonical"], row["tier"], row["source"],
                                      ", ".join(row["aliases"]) or "-"))
    print("\n共 %d 条术语（内置 %d / 自定义 %d），词表目录 %s"
          % (snap["total"], snap["builtin"], snap["custom"], snap["dir"]))
    return 0


def cmd_sources(args) -> int:
    for src in store.list_sources():
        flag = "可写" if src["writable"] else "只读"
        err = ("  错误: " + src["error"]) if src["error"] else ""
        print("%-24s %3d 条  %s%s" % (src["file"], src["count"], flag, err))
    if not store.list_sources():
        print("词表目录为空：%s" % store.glossary_dir())
    return 0


def cmd_add(args) -> int:
    payload = {
        "canonical": args.canonical,
        "variants": _split(args.variants),
        "tier": args.tier,
        "contexts": _split(args.contexts),
        "tag": args.tag,
        "prompt": not args.no_prompt,
    }
    result = store.upsert(payload)
    print("%s %s（tier=%s）→ 词表共 %d 条"
          % ("已更新" if result["updated"] else "已新增",
             result["canonical"], result["tier"], result["total"]))
    print("写入: %s" % result["file"])
    return 0


def cmd_batch(args) -> int:
    items = _load_batch(args.path)
    ok = fail = 0
    for item in items:
        payload = item if isinstance(item, dict) else {"canonical": str(item)}
        payload.setdefault("tier", args.tier)
        payload.setdefault("tag", args.tag)
        payload.setdefault("prompt", not args.no_prompt)
        try:
            result = store.upsert(payload)
            ok += 1
            print("  + %s" % result["canonical"])
        except ValueError as exc:
            fail += 1
            print("  ! %s -> %s" % (payload.get("canonical"), exc))
    print("\n完成：成功 %d 条，失败 %d 条，词表共 %d 条"
          % (ok, fail, len(store.reload())))
    return 0 if fail == 0 else 1


def cmd_remove(args) -> int:
    result = store.remove(args.canonical)
    if result["removed"]:
        print("已删除 %s" % result["canonical"])
        return 0
    print("未删除：%s" % result.get("reason", ""))
    return 1


def cmd_reload(args) -> int:
    entries = store.reload()
    print("已重载，共 %d 条" % len(entries))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="glossary_add",
                                     description="声落成字 词表命令行（可热加载）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("list", help="列出词条")
    p.add_argument("-q", "--q", default="", help="按关键词过滤")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("sources", help="列出词表文件")
    p.set_defaults(func=cmd_sources)

    for name, func, helptext in (("add", cmd_add, "新增/更新一条"),
                                 ("batch", cmd_batch, "从 json 批量导入")):
        p = sub.add_parser(name, help=helptext)
        if name == "add":
            p.add_argument("canonical", help="标准写法")
            p.add_argument("variants", nargs="?", default="", help="误写/别名，逗号分隔")
        else:
            p.add_argument("path", help="json 文件路径")
        p.add_argument("--tier", default="auto", choices=["auto", "guard"],
                       help="auto 直接改；guard 需要上下文证据")
        p.add_argument("--contexts", default="", help="guard 级邻域证据词，逗号分隔")
        p.add_argument("--tag", default="custom", help="分组标签")
        p.add_argument("--no-prompt", action="store_true", help="不进 ASR 提示词")
        p.set_defaults(func=func)

    p = sub.add_parser("remove", help="删除自定义词条")
    p.add_argument("canonical")
    p.set_defaults(func=cmd_remove)

    p = sub.add_parser("reload", help="强制重载词表")
    p.set_defaults(func=cmd_reload)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
