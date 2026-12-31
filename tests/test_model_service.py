"""模型迁移服务离线单测（用临时目录，不触碰真实模型）。

验证：
- scan 扫描已配置目录（含 extra_model_dirs）
- migrate move：同盘 os.replace 秒级搬运 + 源消失、目标出现
- migrate copy：保留原文件
- migrate register：仅登记 extra_model_dirs，不搬文件
- build_manifest 写出 manifest.json
"""

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.services import model_service as MS


def _seed(d: Path, names):
    d.mkdir(parents=True, exist_ok=True)
    for n in names:
        (d / n).write_bytes(b"\x00" * 1024)


def _fake_config_dirs(tmp, extra):
    # 用一个假的 ModelService，把 models_dir / extra 指向临时目录
    svc = MS.ModelService()
    svc._tmp_root = tmp

    def fake_scan_dir(self, d: Path):
        return MS.ModelService._scan_dir(svc, d)

    # 直接覆盖 paths 调用：monkeypatch paths.models_dir & config
    return svc


class _Cfg:
    def __init__(self, extra):
        self._extra = list(extra)

    def get(self, key, default=None):
        if key == "models.extra_model_dirs":
            return list(self._extra)
        return default

    def set(self, key, value):
        if key == "models.extra_model_dirs":
            self._extra = list(value)


def test_scan_lists_models():
    tmp = Path(tempfile.mkdtemp())
    src = tmp / "models"
    _seed(src, ["a.bin", "b.bin", "notes.txt"])
    cfg = _Cfg([])
    # monkeypatch paths.models_dir：扫描只认 models 目录，外部目录不再参与
    import app.infra.paths as P
    orig_md = P.models_dir
    P.models_dir = lambda: src
    try:
        svc = MS.ModelService()
        entries = svc.scan()
        names = sorted(e.name for e in entries)
        assert names == ["a.bin", "b.bin"], names
    finally:
        P.models_dir = orig_md
    print("PASS scan 只列 models 目录（忽略非 .bin）")


def test_migrate_move_same_fs():
    tmp = Path(tempfile.mkdtemp())
    src = tmp / "src"
    dst = tmp / "dst"
    _seed(src, ["m.bin"])
    cfg = _Cfg([])
    import app.infra.paths as P
    import app.infra.config_store as CS
    orig_md, orig_gc, orig_op = P.models_dir, MS.get_config, P.owns_path
    P.models_dir = lambda: dst
    P.owns_path = lambda p: True
    MS.get_config = lambda: cfg
    try:
        svc = MS.ModelService()
        res = svc.migrate(str(src), str(dst), "move")
        assert res.ok, res.message
        assert (dst / "m.bin").exists()
        assert not (src / "m.bin").exists(), "move 应删除源文件"
    finally:
        P.models_dir, MS.get_config, P.owns_path = orig_md, orig_gc, orig_op
    print("PASS migrate(move) 搬运并删源")


def test_migrate_copy_keeps_source():
    tmp = Path(tempfile.mkdtemp())
    src = tmp / "src"
    dst = tmp / "dst"
    _seed(src, ["c.bin"])
    cfg = _Cfg([])
    import app.infra.paths as P
    import app.infra.config_store as CS
    orig_md, orig_gc, orig_op = P.models_dir, MS.get_config, P.owns_path
    P.models_dir = lambda: dst
    P.owns_path = lambda p: True
    MS.get_config = lambda: cfg
    try:
        svc = MS.ModelService()
        res = svc.migrate(str(src), str(dst), "copy")
        assert res.ok
        assert (dst / "c.bin").exists() and (src / "c.bin").exists()
    finally:
        P.models_dir, MS.get_config, P.owns_path = orig_md, orig_gc, orig_op
    print("PASS migrate(copy) 保留源文件")


def test_migrate_register_disabled():
    tmp = Path(tempfile.mkdtemp())
    src = tmp / "src"
    _seed(src, ["r.bin"])
    cfg = _Cfg([])
    import app.infra.paths as P
    import app.infra.config_store as CS
    orig_md, orig_gc = P.models_dir, MS.get_config
    P.models_dir = lambda: tmp / "models"
    MS.get_config = lambda: cfg
    try:
        svc = MS.ModelService()
        res = svc.migrate(str(src), str(tmp / "models"), "register")
        assert not res.ok, "register 模式已停用，必须失败"
        assert "停用" in res.message, res.message
        assert (src / "r.bin").exists(), "失败时不得动源文件"
    finally:
        P.models_dir, MS.get_config = orig_md, orig_gc
    print("PASS migrate(register) 已停用并拒绝外部目录")


def test_build_manifest():
    tmp = Path(tempfile.mkdtemp())
    mdir = tmp / "models"
    _seed(mdir, ["x.bin"])
    # scan() 只认应用自己的 models 目录（外部目录一律不认），
    # 所以被测模型必须直接落在 models_dir 里，extra 置空。
    cfg = _Cfg([])
    import app.infra.paths as P
    orig_md, orig_gc = P.models_dir, MS.get_config
    P.models_dir = lambda: mdir
    MS.get_config = lambda: cfg
    try:
        svc = MS.ModelService()
        manifest = svc.build_manifest()
        assert "models" in manifest
        assert len(manifest["models"]) == 1, manifest["models"]
        assert manifest["models"][0]["name"] == "x.bin", manifest["models"][0]
        assert (mdir / "manifest.json").exists()
    finally:
        P.models_dir, MS.get_config = orig_md, orig_gc
    print("PASS build_manifest 写出 manifest.json")


if __name__ == "__main__":
    test_scan_lists_models()
    test_migrate_move_same_fs()
    test_migrate_copy_keeps_source()
    test_migrate_register_disabled()
    test_build_manifest()
    print("\nALL MODEL TESTS PASSED")
