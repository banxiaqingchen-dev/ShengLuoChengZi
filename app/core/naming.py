"""产物命名与来源标记：笔记、面试材料共用一套规则。

命名 = 前缀 + 媒体名 + 生成时间（20261224-153012）。
同一媒体重复生成不覆盖旧文件，同一秒内连出两份时补 -2、-3。
媒体名取源文件名去扩展名，超 80 字截断，避免路径超 Windows 上限。
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Optional

__all__ = ["STAMP_FMT", "MAX_NAME", "media_name", "stamp", "created_text",
           "build_stem", "unique_stem", "source_mark", "insert_mark"]

STAMP_FMT = "%Y%m%d-%H%M%S"
MAX_NAME = 80


def media_name(source_path: str, fallback: str = "") -> str:
    """媒体名：源文件名去扩展名，超 80 字截断。取不到就退回 fallback。"""
    base = os.path.basename(str(source_path or ""))
    name = os.path.splitext(base)[0].strip()
    if len(name) > MAX_NAME:
        name = name[:MAX_NAME].rstrip()
    return name or (fallback or "未命名")


def stamp(at: Optional[float] = None) -> str:
    """文件名里的时间戳，精确到秒。"""
    return time.strftime(STAMP_FMT, time.localtime(at))


def created_text(at: Optional[float] = None) -> str:
    """正文标记里的可读时间。"""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(at))


def build_stem(prefix: str, name: str, at: Optional[float] = None) -> str:
    """<前缀> <媒体名> <时间戳>，md/docx/json 共用同一个 stem。"""
    return f"{prefix} {name} {stamp(at)}".strip()


def unique_stem(folder: Path, base: str, suffixes: tuple[str, ...] = (".md", ".docx", ".json")) -> str:
    """同一秒内重复生成时的续号：base、base-2、base-3。"""
    if not any((folder / f"{base}{s}").exists() for s in suffixes):
        return base
    seq = 2
    while any((folder / f"{base}-{seq}{s}").exists() for s in suffixes):
        seq += 1
    return f"{base}-{seq}"


def source_mark(label: str, model: str, source: str, created: str) -> str:
    """正文开头的来源标记，写明来自哪次转写、哪个模型、什么时间生成。"""
    return f"> {label}：转写模型 {model or '未记录'} ｜ 转写文件 {source or '未记录'} ｜ 创建时间 {created}"


def insert_mark(markdown: str, mark: str) -> str:
    """把来源标记插到一级标题之后；没有标题就放在全文最前。"""
    lines = markdown.split("\n")
    for i, line in enumerate(lines):
        if line.startswith("# "):
            lines[i + 1:i + 1] = ["", mark]
            return re.sub(r"\n{3,}", "\n\n", "\n".join(lines))
    return mark + "\n\n" + markdown
