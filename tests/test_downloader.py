# -*- coding: utf-8 -*-
"""downloader 离线单测（F2）。全部用 Fake 替身，不碰网络。

直接运行：python tests/test_downloader.py
"""
import hashlib
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.infra import downloader as dl  # noqa: E402

_PASS = 0
_FAIL = 0


def check(name, cond):
    global _PASS, _FAIL
    if cond:
        _PASS += 1
        print(f"PASS {name}")
    else:
        _FAIL += 1
        print(f"FAIL {name}")


class FakeResp:
    def __init__(self, status, chunks, headers=None):
        self.status = status
        self.headers = {"Content-Length": str(sum(len(c) for c in chunks))}
        if headers:
            self.headers.update(headers)
        self._chunks = list(chunks)
        self._i = 0

    def read(self, n):
        if self._i >= len(self._chunks):
            return b""
        c = self._chunks[self._i]
        self._i += 1
        return c

    def close(self):
        pass


def _content():
    return b"hello whisper downloader payload for resume test" * 4


def test_basic():
    data = _content()
    sha = hashlib.sha256(data).hexdigest()
    calls = {}

    def fake_open(url, resume_from=0, timeout=30):
        calls["resume"] = resume_from
        return FakeResp(200, [data])

    orig = dl._open
    dl._open = fake_open
    try:
        with tempfile.TemporaryDirectory() as d:
            dest = Path(d) / "m.bin"
            r = dl.download("http://x/m.bin", dest, expect_sha256=sha)
            check("basic 下载成功", r["ok"] and dest.read_bytes() == data)
            check("basic 无 .part 残留", not (dest.parent / "m.bin.part").exists())
            check("basic 从 0 开始", calls["resume"] == 0)
            check("basic sha256 正确", r["sha256"] == sha)
    finally:
        dl._open = orig


def test_resume():
    data = _content()
    seen = {}

    def fake_open(url, resume_from=0, timeout=30):
        seen["resume"] = resume_from
        tail = data[resume_from:]
        return FakeResp(206, [tail])

    orig = dl._open
    dl._open = fake_open
    try:
        with tempfile.TemporaryDirectory() as d:
            dest = Path(d) / "m.bin"
            part = Path(d) / "m.bin.part"
            part.write_bytes(data[:5])  # 已下载 5 字节
            r = dl.download("http://x/m.bin", dest)
            check("resume 带 Range 续传", seen["resume"] == 5)
            check("resume 结果完整", r["ok"] and dest.read_bytes() == data)
            check("resume 删除 part", not part.exists())
    finally:
        dl._open = orig


def test_server_ignores_range():
    data = _content()
    part = None

    def fake_open(url, resume_from=0, timeout=30):
        return FakeResp(200, [data])  # 忽略 Range，回 200 全量

    orig = dl._open
    dl._open = fake_open
    try:
        with tempfile.TemporaryDirectory() as d:
            dest = Path(d) / "m.bin"
            part = Path(d) / "m.bin.part"
            part.write_bytes(data[:3])
            r = dl.download("http://x/m.bin", dest)
            check("忽略Range 从头重下", r["ok"] and dest.read_bytes() == data)
    finally:
        dl._open = orig


def test_sha_mismatch_keeps_dest():
    data = _content()
    old = b"OLD-GOOD-MODEL"
    dest_file = None

    def fake_open(url, resume_from=0, timeout=30):
        return FakeResp(200, [data])

    orig = dl._open
    dl._open = fake_open
    try:
        with tempfile.TemporaryDirectory() as d:
            dest = Path(d) / "m.bin"
            dest.write_bytes(old)  # 已有可用模型
            try:
                dl.download("http://x/m.bin", dest, expect_sha256="0" * 64)
                check("sha 错误应抛异常", False)
            except dl.DownloadError:
                check("sha 错误应抛异常", True)
            check("sha 错误不覆盖现有模型", dest.read_bytes() == old)
            check("sha 错误删除损坏 part", not (Path(d) / "m.bin.part").exists())
    finally:
        dl._open = orig


def test_cancel_keeps_part():
    data = _content()
    state = {"n": 0}

    def fake_open(url, resume_from=0, timeout=30):
        return FakeResp(200, [data])

    def cancel():
        state["n"] += 1
        return state["n"] >= 2  # 第二次回调时取消

    orig = dl._open
    dl._open = fake_open
    try:
        with tempfile.TemporaryDirectory() as d:
            dest = Path(d) / "m.bin"
            r = dl.download("http://x/m.bin", dest, cancel_flag=cancel)
            check("取消返回 cancelled", r["cancelled"] is True)
            check("取消不产出 dest", not dest.exists())
            check("取消保留 part", (Path(d) / "m.bin.part").exists())
    finally:
        dl._open = orig


def test_backup_old():
    data = _content()
    old = b"OLD"
    sha = hashlib.sha256(data).hexdigest()

    def fake_open(url, resume_from=0, timeout=30):
        return FakeResp(200, [data])

    orig = dl._open
    dl._open = fake_open
    try:
        with tempfile.TemporaryDirectory() as d:
            dest = Path(d) / "m.bin"
            dest.write_bytes(old)
            r = dl.download("http://x/m.bin", dest, expect_sha256=sha)
            check("备份 新文件就位", r["ok"] and dest.read_bytes() == data)
            check("备份 旧文件成 .bak", (Path(d) / "m.bin.bak").read_bytes() == old)
    finally:
        dl._open = orig


def test_mirror_rotation():
    data = _content()
    attempts = []

    def fake_dl(src, dest, **kw):
        attempts.append(src)
        if len(attempts) == 1:
            raise dl.DownloadError("first mirror down", network=True)
        return {"ok": True, "dest": str(dest), "size": len(data),
                "sha256": None, "cancelled": False}

    orig = dl.download
    dl.download = fake_dl
    try:
        with tempfile.TemporaryDirectory() as d:
            r = dl.download_with_sources(["http://a/x", "http://b/x"],
                                         Path(d) / "m.bin")
            check("镜像轮换到第二源", r["ok"] and len(attempts) == 2)
    finally:
        dl.download = orig


if __name__ == "__main__":
    test_basic()
    test_resume()
    test_server_ignores_range()
    test_sha_mismatch_keeps_dest()
    test_cancel_keeps_part()
    test_backup_old()
    test_mirror_rotation()
    print(f"\nDOWNLOADER {_PASS} passed, {_FAIL} failed")
    sys.exit(1 if _FAIL else 0)
