"""分块下载器（infra 层）。

职责边界：
- 断点续传（.part + Range）、sha256 校验、.bak 备份、原子替换。
- 镜像源轮换（download_with_sources）。
- 纯函数/纯 IO，不 import gradio，不依赖业务状态。
- 硬性约束：**校验通过前绝不覆盖现有可用模型**。失败时保留 .part 供续传，
  校验失败时删除 .part（内容已损坏，续传无意义）。

进度回调签名：on_progress(done_bytes:int, total_bytes:int, speed_bps:float)
取消标志：cancel_flag 为 None 或可调用对象 `() -> bool`（返回 True 表示取消）。
"""

from __future__ import annotations

import hashlib
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Optional

__all__ = [
    "DownloadError", "head_meta",
    "download", "download_with_sources", "progress_speed",
]

UA = "whisper-studio/2.0"
CHUNK = 1024 * 1024  # 1 MiB
_TIMEOUT = 30


class DownloadError(Exception):
    """下载错误。network=True 表示网络问题（可轮换镜像），否则为校验/IO 问题。"""

    def __init__(self, message: str, network: bool = False) -> None:
        super().__init__(message)
        self.network = network


def _open(url: str, resume_from: int = 0, timeout: float = _TIMEOUT):
    headers = {"User-Agent": UA}
    if resume_from > 0:
        headers["Range"] = f"bytes={resume_from}-"
    req = urllib.request.Request(url, headers=headers)
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        # 416 表示已超出/文件已完整，405 等由调用方处理
        raise DownloadError(f"HTTP {e.code}：{url}", network=True) from e
    except (urllib.error.URLError, OSError) as e:
        raise DownloadError(f"无法连接：{e}", network=True) from e


def head_meta(url: str, timeout: float = 15) -> dict:
    """HEAD 单个远端文件，返回 {length:int, etag:str, last_modified:str}。失败抛 DownloadError(network=True)。"""
    req = urllib.request.Request(url, headers={"User-Agent": UA}, method="HEAD")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            length = int(resp.headers.get("Content-Length") or 0)
            etag = (resp.headers.get("ETag") or "").strip('"')
            return {"length": length, "etag": etag,
                    "last_modified": resp.headers.get("Last-Modified") or ""}
    except urllib.error.HTTPError as e:
        raise DownloadError(f"HEAD HTTP {e.code}：{url}", network=True) from e
    except (urllib.error.URLError, OSError) as e:
        raise DownloadError(f"HEAD 无法连接：{e}", network=True) from e


def _sha256_of_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(CHUNK)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def download(
    url: str,
    dest: str | Path,
    expect_sha256: str | None = None,
    on_progress: Callable[[int, int, float], None] | None = None,
    cancel_flag: Callable[[], bool] | None = None,
    keep_backup: bool = True,
    timeout: float = _TIMEOUT,
    chunk_size: int = CHUNK,
) -> dict:
    """分块下载到 dest。

    - 断点：沿用已有 dest.part 的字节数，带 Range 请求续传。
    - 服务端忽略 Range（回 200）：截断 part 重新从 0 开始。
    - 完成：可选 sha256 校验 → 旧 dest 改名 .bak → os.replace(part, dest)。
    - 失败：保留 part（网络）或删除 part（校验失败），绝不动已有 dest。

    返回 {"ok": bool, "dest": str, "size": int, "sha256": str|None, "cancelled": bool}。
    网络失败抛 DownloadError(network=True)。
    """
    dest = Path(dest)
    part = dest.with_name(dest.name + ".part")
    part.parent.mkdir(parents=True, exist_ok=True)

    resume_from = part.stat().st_size if part.exists() else 0
    resp = _open(url, resume_from, timeout)
    if resp.status == 200 and resume_from > 0:
        # 服务端忽略 Range：从 0 重来
        resp.close()
        part.unlink(missing_ok=True)
        resume_from = 0
        resp = _open(url, 0, timeout)

    total = resume_from + int(resp.headers.get("Content-Length") or 0)
    mode = "ab" if resume_from > 0 else "wb"
    h = hashlib.sha256()
    done = resume_from
    start_t = time.monotonic()
    speed = 0.0

    def emit() -> None:
        if on_progress:
            on_progress(done, total, speed)

    try:
        with open(part, mode) as f:
            if resume_from > 0:
                # 续传时无法从已写入字节构造 hash 前缀，改为完成后整体校验
                pass
            while True:
                if cancel_flag and cancel_flag():
                    f.flush()
                    os.fsync(f.fileno())
                    emit()
                    return {"ok": False, "dest": str(dest), "size": done,
                            "sha256": None, "cancelled": True}
                b = resp.read(chunk_size)
                if not b:
                    break
                f.write(b)
                if resume_from == 0:
                    h.update(b)
                done += len(b)
                elapsed = max(time.monotonic() - start_t, 1e-6)
                speed = (done - resume_from) / elapsed
                emit()
    finally:
        resp.close()

    # ★ 完整性校验：优先比字节数。
    #   教训：hf-mirror 的 ETag 并不等于文件内容的 sha256（实测同一文件两者不同），
    #   早期把它当 sha256 传入导致每次下载到 100% 后都被判为「损坏」并删除。
    #   因此 expect_sha256 仅在使用方确实拿到官方 sha256 时才传；常规路径靠大小校验。
    if total and done != total:
        part.unlink(missing_ok=True)   # 字节数不符，丢弃重下（续传无意义）
        raise DownloadError(
            f"下载不完整：实际 {done} 字节，期望 {total} 字节", network=True)

    sha = None
    if expect_sha256:
        sha = _sha256_of_file(part)
        if sha.lower() != str(expect_sha256).lower():
            part.unlink(missing_ok=True)  # 损坏，丢弃续传基础
            raise DownloadError("sha256 校验失败（文件已损坏，已删除 .part）",
                                network=False)

    # 替换：旧文件备份后原子替换
    if dest.exists() and keep_backup:
        bak = dest.with_name(dest.name + ".bak")
        if bak.exists():
            bak.unlink(missing_ok=True)
        os.replace(dest, bak)
    os.replace(part, dest)

    emit()
    return {"ok": True, "dest": str(dest), "size": done,
            "sha256": sha, "cancelled": False}


def progress_speed(done: int, total: int, speed: float) -> float:
    """占位速度工具（保留接口一致性，实际速度在 download 内计算）。"""
    return speed


def download_with_sources(
    sources: list[str],
    dest: str | Path,
    expect_sha256: str | None = None,
    on_progress: Callable[[int, int, float], None] | None = None,
    cancel_flag: Callable[[], bool] | None = None,
    keep_backup: bool = True,
) -> dict:
    """依次尝试多个镜像源，第一个成功的返回；网络错误轮换到下一源。

    每个源都基于同一 .part 续传，不重复下载已完成的字节。
    """
    last_err: str = ""
    for src in sources:
        try:
            return download(src, dest, expect_sha256=expect_sha256,
                            on_progress=on_progress, cancel_flag=cancel_flag,
                            keep_backup=keep_backup)
        except DownloadError as e:
            last_err = str(e)
            if not e.network:
                raise  # 校验/IO 硬错误，不轮换
    raise DownloadError(f"所有镜像源均失败：{last_err}", network=True)
