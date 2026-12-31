"""版本号推进脚本：改一处，其余自动同步。

版本号唯一来源是 ``app/__version__.py``（见该文件顶部约定）。这个脚本只做两件事：

1. 把 ``app/__version__.py`` 里的 ``__version__`` 按规则 +1；
2. 把 ``build/installer.iss`` 的 ``#define MyAppVersion`` 改成同一个新值。

不碰 PROJECT_STATE.md（文档口径由人写，脚本改了容易写错上下文）。

用法::

    python bump_version.py              # 补丁位 +1：3.5.59 -> 3.5.60
    python bump_version.py --minor      # 次版本位 +1：3.5.59 -> 3.6.0
    python bump_version.py --major      # 主版本位 +1：3.5.59 -> 4.0.0
    python bump_version.py --set 3.5.70 # 直接指定
    python bump_version.py --dry-run    # 只打印将发生的改动

退出码：0 成功（含 dry-run），1 版本串不合规或文件缺失。
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VERSION_FILE = ROOT / "app" / "__version__.py"
ISS_FILE = ROOT / "build" / "installer.iss"
PKG_FILE = ROOT / "frontend" / "package.json"

#: ``__version__ = "3.5.59"`` —— 只认这一行的双引号写法
_VERSION_RE = re.compile(r'(?m)^__version__\s*=\s*"(\d+)\.(\d+)\.(\d+)"')
#: Inno Setup 里的 ``#define MyAppVersion "3.5.59"``
_ISS_RE = re.compile(r'(?m)^(#define\s+MyAppVersion\s+")[^"]+(")')
#: package.json 顶层的 ``"version": "3.5.59"``（第一处）
_PKG_RE = re.compile(r'(?m)^(\s*"version"\s*:\s*")[^"]+(")')


def _parse(version: str) -> tuple:
    m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", version.strip())
    if not m:
        raise ValueError("版本串必须是 X.Y.Z 三段数字：%r" % version)
    return tuple(int(x) for x in m.groups())


def _bump(version: str, part: str) -> str:
    major, minor, patch = _parse(version)
    if part == "major":
        major, minor, patch = major + 1, 0, 0
    elif part == "minor":
        minor, patch = minor + 1, 0
    else:
        patch += 1
    return "%d.%d.%d" % (major, minor, patch)


def _read_version() -> str:
    if not VERSION_FILE.exists():
        raise FileNotFoundError("找不到版本文件：%s" % VERSION_FILE)
    m = _VERSION_RE.search(VERSION_FILE.read_text(encoding="utf-8"))
    if not m:
        raise ValueError("版本文件里没有 __version__ = \"X.Y.Z\" 这一行")
    return ".".join(m.groups())


def _write_version(old: str, new: str) -> bool:
    """只替换版本串本身，其余注释与空行原样保留。返回是否真的写了。"""
    text = VERSION_FILE.read_text(encoding="utf-8")
    if old == new:
        return False
    updated = _VERSION_RE.sub('__version__ = "%s"' % new, text, count=1)
    if updated == text:
        raise ValueError("版本文件替换失败，检查 __version__ 行格式")
    VERSION_FILE.write_text(updated, encoding="utf-8", newline="")
    return True


def _read_iss() -> "tuple[str, str]":
    """iss 可能是 UTF-8 也可能是 GBK（Inno 按 ANSI 读无 BOM 文件），按实际编码解码。"""
    raw = ISS_FILE.read_bytes()
    for enc in ("utf-8-sig", "gbk"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    raise ValueError("installer.iss 编码无法识别（既不是 UTF-8 也不是 GBK）")


def _sync_iss(new: str) -> str:
    """返回状态描述：updated / unchanged / missing。"""
    if not ISS_FILE.exists():
        return "missing"
    text, enc = _read_iss()
    m = _ISS_RE.search(text)
    if not m:
        return "no-field"
    current = text[m.end(1):m.start(2)]
    if current == new:
        return "unchanged"
    updated = _ISS_RE.sub(lambda mm: mm.group(1) + new + mm.group(2), text, count=1)
    ISS_FILE.write_text(updated, encoding=enc, newline="")
    return "updated"


def _sync_package_json(new: str) -> str:
    """前端 package.json 顶层 version 也跟随，返回 updated / unchanged / missing / no-field。"""
    if not PKG_FILE.exists():
        return "missing"
    text = PKG_FILE.read_text(encoding="utf-8-sig")
    m = _PKG_RE.search(text)
    if not m:
        return "no-field"
    if text[m.end(1):m.start(2)] == new:
        return "unchanged"
    updated = _PKG_RE.sub(lambda mm: mm.group(1) + new + mm.group(2), text, count=1)
    PKG_FILE.write_text(updated, encoding="utf-8", newline="")
    return "updated"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="推进版本号并同步 installer.iss 与 package.json")
    group = ap.add_mutually_exclusive_group()
    group.add_argument("--major", action="store_true", help="主版本位 +1")
    group.add_argument("--minor", action="store_true", help="次版本位 +1")
    group.add_argument("--set", metavar="X.Y.Z", help="直接指定新版本")
    ap.add_argument("--dry-run", action="store_true", help="只打印，不写文件")
    args = ap.parse_args(argv) if argv is not None else ap.parse_args()

    try:
        old = _read_version()
    except (OSError, ValueError) as exc:
        print("读取版本失败：%s" % exc, file=sys.stderr)
        return 1

    try:
        if args.set:
            _parse(args.set)                    # 先校验再落盘
            new = args.set.strip()
        else:
            part = "major" if args.major else "minor" if args.minor else "patch"
            new = _bump(old, part)
    except ValueError as exc:
        print("版本串不合规：%s" % exc, file=sys.stderr)
        return 1

    print("旧版本：%s" % old)
    print("新版本：%s" % new)
    if args.dry_run:
        print("[dry-run] 未写入任何文件")
        return 0

    try:
        wrote = _write_version(old, new)
    except (OSError, ValueError) as exc:
        print("写入版本失败：%s" % exc, file=sys.stderr)
        return 1

    iss_state = _sync_iss(new)
    pkg_state = _sync_package_json(new)
    label = {
        "updated": "已同步",
        "unchanged": "已是目标值",
        "missing": "文件不存在，跳过",
        "no-field": "找不到 MyAppVersion，跳过",
    }[iss_state]
    pkg_label = {
        "updated": "已同步",
        "unchanged": "已是目标值",
        "missing": "文件不存在，跳过",
        "no-field": "找不到 version 字段，跳过",
    }[pkg_state]
    print("app/__version__.py：%s" % ("已写入" if wrote else "已是目标值"))
    print("build/installer.iss：%s" % label)
    print("frontend/package.json：%s" % pkg_label)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
