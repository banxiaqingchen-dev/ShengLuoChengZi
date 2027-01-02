"""提示词仓储：正文加密内置，用户可调的是参数（唯一 IO 出入口）。

正文来自 app/core/prompt_vault.py 的密文，磁盘上不再有明文提示词；
用户能改的只有参数，参数存 config_dir()/prompt_params.json，
改完下一次请求即时生效，不需要重装也不需要重启。

为什么保留 load_note_prompts 这个名字：note_service 与界面接口都在用，
换个名字只会多一处改动，语义仍然是「取三份 Key 笔记正文」。
"""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Mapping, Optional

from app.core import prompt_params as PPM
from app.i18n import t
from app.core import prompt_vault as vault
from app.infra import paths

__all__ = [
    "PromptMissing",
    "note_prompts",
    "load_note_prompts",
    "note_system",
    "polish_system",
    "polish_level_rule",
    "interview_system",
    "prompt_report",
    "read_prompt",
    "params_file",
    "load_params",
    "save_params",
    "all_params",
    "params_view",
]

_LOCK = threading.Lock()
_PARAM_CACHE: dict[str, Any] = {"sig": None, "data": None}

# 正文键与 vault 里的段名一一对应
_BODIES = {
    "system": "note_system",
    "map": "note_map",
    "merge": "note_merge",
}


class PromptMissing(Exception):
    """内置提示词解密失败。正常安装不会出现，出现说明程序文件被改坏。"""


def note_prompts(force: bool = False) -> dict[str, str]:
    """取 Key 笔记三份正文（decrypted）。解不出来抛 PromptMissing。"""
    data: dict[str, str] = {"dir": ""}
    broken: list[str] = []
    for key, name in _BODIES.items():
        text = vault.body(name)
        if not text.strip():
            broken.append(key)
        data[key] = text.strip()
    if broken:
        raise PromptMissing("内置提示词读取失败：" + "、".join(broken) + "，建议重新安装")
    return data


def load_note_prompts(force: bool = False) -> dict[str, str]:
    """note_service 的调用名，等价于 note_prompts。"""
    return note_prompts(force=force)


def note_system(params: Optional[Mapping[str, Any]] = None) -> str:
    """成篇用的系统提示词：正文 + 参数附录。"""
    body = vault.body("note_system").strip()
    extra = PPM.overlay("note", params)
    return f"{body}\n\n{extra}" if extra else body


def polish_system(params: Optional[Mapping[str, Any]] = None) -> str:
    body = vault.body("polish_system").strip()
    extra = PPM.overlay("polish", params)
    return f"{body}\n\n{extra}" if extra else body


def map_prompt(params: Optional[Mapping[str, Any]] = None) -> str:
    """分段抽取用的提示词：正文 + 参数附录。"""
    body = vault.body("note_map").strip()
    extra = PPM.overlay("note", params)
    return f"{body}\n\n{extra}" if extra else body


def merge_prompt(params: Optional[Mapping[str, Any]] = None) -> str:
    """候选池归并用的提示词：正文 + 参数附录。"""
    body = vault.body("note_merge").strip()
    extra = PPM.overlay("note", params)
    return f"{body}\n\n{extra}" if extra else body


def polish_level_rule(level: str) -> str:
    """精简档规则正文，档位非法回落标准档。"""
    key = level if level in ("light", "standard", "strong") else "standard"
    return vault.body("polish_level_" + key).strip()


def interview_system(params: Optional[Mapping[str, Any]] = None) -> str:
    body = vault.body("interview_system").strip()
    extra = PPM.overlay("interview", params)
    return f"{body}\n\n{extra}" if extra else body


def prompt_report() -> dict:
    """提示词状态。正文内置后恒为就绪，字段保留以便旧界面不报错。"""
    items = []
    for key, name in _BODIES.items():
        size = len(vault.body(name))
        items.append({"key": key, "name": name, "exists": bool(size), "bytes": size})
    return {"dir": "", "ready": all(i["exists"] for i in items), "items": items}


def read_prompt(key: str, default_dir: Optional[Path] = None) -> str:
    """按 key 取单份正文。参数 default_dir 已废弃，保留形参兼容旧调用。"""
    return note_prompts().get(key, "")


# ── 参数持久化 ──────────────────────────────────────────────
def params_file() -> Path:
    return paths.config_dir() / "prompt_params.json"


def _read_all(force: bool = False) -> dict[str, Any]:
    path = params_file()
    try:
        st = path.stat()
        sig: Any = (int(st.st_mtime), st.st_size)
    except OSError:
        sig = None
    if not force and _PARAM_CACHE["sig"] == sig and _PARAM_CACHE["data"] is not None:
        return dict(_PARAM_CACHE["data"])  # type: ignore[arg-type]

    data: dict[str, Any] = {}
    if sig is not None:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data = raw
        except (OSError, ValueError):
            data = {}
    _PARAM_CACHE["sig"] = sig
    _PARAM_CACHE["data"] = dict(data)
    return data


def load_params(section: str, force: bool = False) -> dict[str, Any]:
    """取某链路参数，缺字段用默认值补齐。"""
    raw = _read_all(force=force).get(section)
    return PPM.normalize(section, raw if isinstance(raw, Mapping) else None)


def save_params(section: str, values: Mapping[str, Any]) -> dict[str, Any]:
    """写某链路参数并回读校验结果。"""
    if section not in PPM.SECTIONS:
        raise ValueError(t("未知的提示词参数分组：{section}", section=section))
    clean = PPM.normalize(section, values)
    path = params_file()
    with _LOCK:
        data = _read_all(force=True)
        data[section] = clean
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
        _PARAM_CACHE["sig"] = None
        _PARAM_CACHE["data"] = None
    return clean


def all_params() -> dict[str, dict[str, Any]]:
    return {section: load_params(section) for section in PPM.SECTIONS}


def params_view() -> dict[str, Any]:
    """给界面的完整描述：字段定义 + 当前取值 + 中文摘要。"""
    view: dict[str, Any] = {"ok": True, "sections": []}
    for section in PPM.SECTIONS:
        current = load_params(section)
        view["sections"].append({
            "section": section,
            "fields": PPM.spec(section),
            "values": current,
            "summary": PPM.describe(section, current),
        })
    return view
