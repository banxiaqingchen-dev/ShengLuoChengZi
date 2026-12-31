# -*- coding: utf-8 -*-
"""model_service F2 离线单测。用 Fake 配置与 Fake HTTP 替身，不碰网络/真实目录。

直接运行：python tests/test_model_f2.py
"""
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.model_catalog import catalog_by_key  # noqa: E402
from app.core.model_types import DownloadTask  # noqa: E402
from app.infra import downloader as dl  # noqa: E402
from app.infra import paths as real_paths  # noqa: E402
import app.services.model_service as ms  # noqa: E402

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


class FakeCfg:
    def __init__(self, data):
        self._d = data

    def get(self, key, default=None):
        cur = self._d
        for part in key.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                return default
        return cur

    def set(self, key, value):
        parts = key.split(".")
        cur = self._d
        for p in parts[:-1]:
            cur = cur.setdefault(p, {})
        cur[parts[-1]] = value

    def update(self, mapping):
        for k, v in mapping.items():
            self.set(k, v)


def _base_cfg():
    return {
        "models": {"extra_model_dirs": [], "default_model": ""},
        "update": {"auto_check": True, "interval_days": 7,
                   "last_check_at": 0, "sources": ["hf-mirror", "hf"]},
        "download": {"verify_sha256": True},
    }


def _make_service(tmp: Path):
    svc = ms.ModelService()
    cfg = FakeCfg(_base_cfg())
    return svc, cfg


def _patch(cfg, tmp, head_meta, dws):
    orig_cfg, orig_md, orig_head, orig_dws = (
        ms.get_config, real_paths.models_dir, dl.head_meta, dl.download_with_sources)
    ms.get_config = lambda: cfg
    real_paths.models_dir = lambda: tmp
    if head_meta is not None:
        dl.head_meta = head_meta
    if dws is not None:
        dl.download_with_sources = dws
    return (orig_cfg, orig_md, orig_head, orig_dws)


def _unpatch(orig):
    ms.get_config, real_paths.models_dir, dl.head_meta, dl.download_with_sources = orig


def test_check_network_error():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        (tmp / "ggml-large-v3-turbo-q8_0.bin").write_bytes(b"x")
        svc, cfg = _make_service(tmp)
        orig = _patch(cfg, tmp, head_meta=lambda url, timeout=15: (_ for _ in ()).throw(
            dl.DownloadError("conn fail", network=True)), dws=None)
        try:
            raised = False
            try:
                svc.check_updates()
            except dl.DownloadError:
                raised = True
            check("check_updates 断网抛 DownloadError", raised)
        finally:
            _unpatch(orig)


def test_check_detects_update():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        (tmp / "ggml-large-v3-turbo-q8_0.bin").write_bytes(b"")  # 本地 0 字节
        svc, cfg = _make_service(tmp)
        orig = _patch(cfg, tmp,
                      head_meta=lambda url, timeout=15: {"length": 999999, "etag": "remote-x"},
                      dws=None)
        try:
            rep = svc.check_updates()
            upd = [u for u in rep["updates"] if u["filename"] == "ggml-large-v3-turbo-q8_0.bin"]
            check("check_updates 检出远程不同大小", len(upd) == 1 and upd[0]["has_update"] is True)
            check("check_updates 更新 last_check_at", cfg.get("update.last_check_at", 0) > 0)
        finally:
            _unpatch(orig)


def test_download_worker_success():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        svc, cfg = _make_service(tmp)
        entry = catalog_by_key("base")
        task = DownloadTask(key="base", filename="ggml-base.bin")
        orig = _patch(cfg, tmp,
                      head_meta=lambda url, timeout=15: {"length": 5, "etag": "sha-abc"},
                      dws=lambda sources, dest, **kw: {"ok": True, "size": 5,
                                                       "sha256": None, "cancelled": False})
        try:
            svc._download_worker(entry, tmp / "ggml-base.bin", task, {"cancelled": False})
            check("download 完成 status=done", task.status == "done")
            check("download 记录 etag", svc._etags().get("ggml-base.bin") == "sha-abc")
        finally:
            _unpatch(orig)


def test_download_cancel():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        svc, cfg = _make_service(tmp)
        entry = catalog_by_key("base")
        task = DownloadTask(key="base", filename="ggml-base.bin")
        orig = _patch(cfg, tmp,
                      head_meta=lambda url, timeout=15: {"length": 5, "etag": "sha-abc"},
                      dws=lambda sources, dest, **kw: {"ok": True, "size": 5,
                                                       "sha256": None, "cancelled": True})
        try:
            svc._download_worker(entry, tmp / "ggml-base.bin", task, {"cancelled": False})
            check("download 取消 status=cancelled", task.status == "cancelled")
            check("download 取消不记录 etag", "ggml-base.bin" not in svc._etags())
        finally:
            _unpatch(orig)


def test_overdue():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        svc, cfg = _make_service(tmp)
        orig = _patch(cfg, tmp, None, None)
        try:
            cfg.set("update.last_check_at", time.time() - 8 * 86400)  # 8 天前
            check("overdue True（8 天 > 7 天）", svc._overdue() is True)
            cfg.set("update.last_check_at", time.time())
            check("overdue False（刚查过）", svc._overdue() is False)
        finally:
            _unpatch(orig)


def test_update_status_keys():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        svc, cfg = _make_service(tmp)
        orig = _patch(cfg, tmp, None, None)
        try:
            st = svc.update_status()
            need = {"auto_check", "auto_download", "interval_days",
                    "downloads", "available", "installed", "last_check"}
            check("update_status 含全部键", need <= set(st))
            # available 只含「用户可自行下载」的条目：必备项（bundled，如 VAD）
            # 由 ensure_bundled 自动补齐且不在界面展示，故不出现
            visible = [e for e in catalog_all() if not getattr(e, "bundled", False)]
            check("available 为可见目录数量", len(st["available"]) == len(visible))
            check("available 不含必备项",
                  all(not x["bundled"] for x in st["available"]))
            check("available 带 installed/has_update 字段",
                  all("installed" in x and "has_update" in x for x in st["available"]))
        finally:
            _unpatch(orig)


def catalog_all():
    from app.core.model_catalog import CATALOG
    return CATALOG


if __name__ == "__main__":
    test_check_network_error()
    test_check_detects_update()
    test_download_worker_success()
    test_download_cancel()
    test_overdue()
    test_update_status_keys()
    print(f"\nMODEL_F2 {_PASS} passed, {_FAIL} failed")
    sys.exit(1 if _FAIL else 0)
