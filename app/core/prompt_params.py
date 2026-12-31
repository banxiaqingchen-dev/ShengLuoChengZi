"""提示词参数层（纯函数，零 IO）。

提示词正文不再对外开放，用户能改的是这一层开关。开关只描述「要什么」，
渲染成一段附录追加在正文之后，由模型按附录取值覆盖正文里的固定数字。

设计约束：
- 附录里出现的字句也是提示词，因此只写取值本身，不复述正文规则；
- 未知字段、越界取值一律回落到默认值，绝不让坏参数进请求；
- 三个链路的参数各自独立，互不影响。
"""
from __future__ import annotations

from typing import Any, Iterable, Mapping

from app.i18n import t

__all__ = [
    "SECTIONS",
    "FIELDS",
    "DEFAULTS",
    "spec",
    "normalize",
    "overlay",
    "describe",
]

# ── Key 笔记 ────────────────────────────────────────────────
_NOTE_DEPTH = {
    "compact": "紧凑",
    "standard": "标准",
    "deep": "详尽",
}
_NOTE_VOICE = {
    "original": "原话优先",
    "balanced": "均衡",
    "polished": "书面提炼",
}
_NOTE_MODULES = {
    "views": "观点区",
    "insights": "顿悟区",
    "summary": "总结",
    "actions": "应用清单",
    "extend": "拓展索引",
}

# ── 精校 ────────────────────────────────────────────────────
# 清理档位不在这里：它由精校页的三档按钮随请求走 start 接口，
# 放进参数层会出现「改这里不生效」的假开关。
_POLISH_LOCK = {
    "strict": "严格锁死",
    "loose": "允许规范",
}

# ── 面试素材 ────────────────────────────────────────────────
_INTERVIEW_STAGES = {
    "自我介绍": "自我介绍",
    "项目讲述": "项目讲述",
    "追问应对": "追问应对",
    "反问": "反问",
    "收尾": "收尾",
    "通用": "通用",
}
_INTERVIEW_TOPICS = {
    "方法论": "方法论",
    "案例": "案例",
    "数据": "数据",
    "行业认知": "行业认知",
    "工具链": "工具链",
}
_INTERVIEW_DETAIL = {"short": "精简", "standard": "标准", "long": "完整"}

SECTIONS: tuple[str, ...] = ("note", "polish", "interview")

# 字段定义：type 取 enum / multi / bool / text
FIELDS: dict[str, list[dict[str, Any]]] = {
    "note": [
        {"key": "depth", "type": "enum", "label": "详略", "options": _NOTE_DEPTH,
         "hint": "控制篇幅、观点条数与论证密度"},
        {"key": "voice", "type": "enum", "label": "引文口径", "options": _NOTE_VOICE,
         "hint": "决定引号内是否必须逐字照抄原话"},
        {"key": "modules", "type": "multi", "label": "启用模块", "options": _NOTE_MODULES,
         "hint": "取消勾选的模块不生成"},
        {"key": "taboo", "type": "text", "label": "追加禁词", "hint": "用逗号或换行分隔，出现在成稿里视为不合格"},
        {"key": "custom", "type": "text", "label": "补充要求", "hint": "一句话写清额外偏好，会附在指令末尾"},
    ],
    "polish": [
        {"key": "lock", "type": "enum", "label": "专名锁定", "options": _POLISH_LOCK,
         "hint": "数字、英文、术语是否逐字不动"},
        {"key": "custom", "type": "text", "label": "补充要求", "hint": "一句话写清额外偏好"},
    ],
    "interview": [
        {"key": "stages", "type": "multi", "label": "侧重环节", "options": _INTERVIEW_STAGES,
         "hint": "只抽这些环节的技巧"},
        {"key": "topics", "type": "multi", "label": "侧重主题", "options": _INTERVIEW_TOPICS,
         "hint": "只抽这些主题的素材"},
        {"key": "detail", "type": "enum", "label": "说明长度", "options": _INTERVIEW_DETAIL,
         "hint": "每条 detail 的详细程度"},
        {"key": "with_terms", "type": "bool", "label": "抽取术语",
         "hint": "关掉则术语一栏留空"},
        {"key": "custom", "type": "text", "label": "补充要求", "hint": "一句话写清额外偏好"},
    ],
}

DEFAULTS: dict[str, dict[str, Any]] = {
    "note": {
        "depth": "standard",
        "voice": "balanced",
        "modules": ["views", "insights", "summary", "actions", "extend"],
        "taboo": "",
        "custom": "",
    },
    "polish": {"lock": "strict", "custom": ""},
    "interview": {
        "stages": list(_INTERVIEW_STAGES),
        "topics": list(_INTERVIEW_TOPICS),
        "detail": "standard",
        "with_terms": True,
        "custom": "",
    },
}

_MAX_TEXT = 300


def spec(section: str) -> list[dict[str, Any]]:
    """取某链路的字段定义，给界面渲染用（界面文案按当前语言翻译）。"""
    out: list[dict[str, Any]] = []
    for field in FIELDS.get(section, []):
        view = dict(field)
        view["label"] = t(str(field.get("label") or ""))
        if field.get("hint"):
            view["hint"] = t(str(field["hint"]))
        options = field.get("options")
        if options:
            view["options"] = {k: t(str(v)) for k, v in options.items()}
        out.append(view)
    return out


def _clean_text(value: Any) -> str:
    text = str(value or "").replace("\r\n", "\n").strip()
    return text[:_MAX_TEXT]


def normalize(section: str, raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """把界面传来的参数收敛成合法取值。任何异常输入都不抛错。"""
    fields = FIELDS.get(section)
    if not fields:
        return {}
    raw = raw if isinstance(raw, Mapping) else {}
    out: dict[str, Any] = {}
    for field in fields:
        key, kind = field["key"], field["type"]
        value = raw.get(key, DEFAULTS[section].get(key))
        if kind == "enum":
            options = field["options"]
            out[key] = value if value in options else DEFAULTS[section][key]
        elif kind == "multi":
            options = field["options"]
            picked: Iterable[Any] = value if isinstance(value, (list, tuple)) else []
            items = [str(v) for v in picked if str(v) in options]
            out[key] = items or list(DEFAULTS[section][key])
        elif kind == "bool":
            out[key] = bool(value) if isinstance(value, bool) else DEFAULTS[section][key]
        else:
            out[key] = _clean_text(value)
    return out


def _note_overlay(p: Mapping[str, Any]) -> list[str]:
    depth = p.get("depth", "standard")
    voice = p.get("voice", "balanced")
    modules = list(p.get("modules") or [])
    lines = ["【生成参数】以下取值覆盖上文出现的固定数量、字数、条目数要求。"]

    if depth == "compact":
        lines.append("- 篇幅 1200 到 1800 字。观点 3 条，每条论证 2 到 3 条，顿悟 2 条。")
    elif depth == "deep":
        lines.append("- 篇幅 3500 字以上。观点 5 到 6 条，每条论证 4 到 5 条，顿悟 4 到 5 条。")
    else:
        lines.append("- 篇幅 2000 到 3000 字。观点 4 到 5 条，每条论证 2 到 4 条，顿悟 3 条。")

    if voice == "original":
        lines.append("- 引号内一律逐字照抄原话，一个字都不许改；改不动的地方取消引号写转述。")
    elif voice == "polished":
        lines.append("- 引号内允许把明显的口语啰嗦压缩成通顺短句，数字与专有名词保持原样。")
    else:
        lines.append("- 引号内尽量保留原话，只允许删掉重复词与语气词。")

    dropped = [label for key, label in _NOTE_MODULES.items() if key not in modules]
    if dropped:
        lines.append("- 不生成以下模块：" + "、".join(dropped) + "。骨架其余部分照写。")

    words = [w.strip() for w in str(p.get("taboo") or "").replace("\n", ",").split(",") if w.strip()]
    if words:
        lines.append("- 成稿里出现下列词一律改写：" + "、".join(words[:40]))

    custom = str(p.get("custom") or "").strip()
    if custom:
        lines.append("- 附加要求：" + custom)
    return lines


def _polish_overlay(p: Mapping[str, Any]) -> list[str]:
    lines = ["【清理参数】以下取值覆盖上文与该档位冲突的描述。"]
    lock = p.get("lock", "strict")
    if lock == "strict":
        lines.append("- 数字、英文缩写、括号内容、专有名词逐字不动，宁可整句保留也不改动它们。")
    else:
        lines.append("- 英文大小写与全角半角可以规范统一，数字与专有名词仍保持原值。")
    custom = str(p.get("custom") or "").strip()
    if custom:
        lines.append("- 附加要求：" + custom)
    return lines


def _interview_overlay(p: Mapping[str, Any]) -> list[str]:
    lines = ["【抽取参数】以下取值覆盖上文的环节与主题范围。"]
    stages = list(p.get("stages") or [])
    topics = list(p.get("topics") or [])
    if stages:
        lines.append("- 面试技巧只取这些环节：" + "、".join(stages) + "。")
    if topics:
        lines.append("- 可用素材只取这些主题：" + "、".join(topics) + "。")
    detail = p.get("detail", "standard")
    if detail == "short":
        lines.append("- detail 每条不超过 50 字，只写怎么用。")
    elif detail == "long":
        lines.append("- detail 每条 120 字以内，写清使用场景与话术。")
    else:
        lines.append("- detail 每条 80 字以内。")
    if not p.get("with_terms", True):
        lines.append("- 术语一栏给空数组，不抽取术语。")
    custom = str(p.get("custom") or "").strip()
    if custom:
        lines.append("- 附加要求：" + custom)
    return lines


_BUILDERS = {
    "note": _note_overlay,
    "polish": _polish_overlay,
    "interview": _interview_overlay,
}


def overlay(section: str, params: Mapping[str, Any] | None) -> str:
    """渲染参数附录。参数全是默认值时返回空串，保持请求与出厂行为一致。"""
    clean = normalize(section, params)
    if not clean:
        return ""
    if clean == DEFAULTS.get(section):
        return ""
    builder = _BUILDERS.get(section)
    if not builder:
        return ""
    return "\n".join(builder(clean))


def describe(section: str, params: Mapping[str, Any] | None) -> list[dict[str, str]]:
    """给界面/日志用的摘要，不含任何提示词正文（文案按当前语言）。"""
    clean = normalize(section, params)
    sep = t("、")
    out: list[dict[str, str]] = []
    for field in spec(section):
        key, kind = field["key"], field["type"]
        value = clean.get(key)
        if kind == "enum":
            text = str(field["options"].get(value, value))
        elif kind == "multi":
            picked = [str(field["options"].get(v, v)) for v in (value or [])]
            text = sep.join(picked) if picked else t("无")
        elif kind == "bool":
            text = t("开") if value else t("关")
        else:
            text = str(value or "").strip() or t("无")
        out.append({"label": field["label"], "value": text})
    return out
