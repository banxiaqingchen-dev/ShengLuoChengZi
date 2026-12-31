"""DOCX 落盘：把 core 拼好的 OOXML 部件写进 zip 容器。

与外部世界的唯一出入口。生成用标准库 zipfile，不依赖 python-docx，
避免 venv 装包与 build/package.py 白名单受影响。
"""

from __future__ import annotations

import os
import zipfile
from pathlib import Path

from app.core import notedoc

__all__ = ["write_docx", "write_docx_text"]


def write_docx(path: Path | str, blocks: list[dict], title: str = "",
               created: str = "") -> Path:
    """写 DOCX（先写临时文件再原子替换，避免半成品被 WPS/Word 打开）。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    parts = notedoc.build_parts(blocks, title=title, created=created)
    tmp = target.with_name(target.name + ".tmp")
    if tmp.exists():
        try:
            tmp.unlink()
        except OSError:
            pass
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in parts.items():
            zf.writestr(name, data.encode("utf-8"))
    os.replace(tmp, target)
    return target


def write_docx_text(path: Path | str, markdown: str, title: str = "",
                    created: str = "") -> Path:
    """Markdown 文本直接出 DOCX。"""
    return write_docx(path, notedoc.parse(markdown), title=title, created=created)
