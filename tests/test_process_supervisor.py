"""ProcessSupervisor 单元测试（直接运行即可，无需 pytest）。

    python tests/test_process_supervisor.py

全部离线：外部命令一律用假的 _run 替身注入，不真的起停引擎。
重点保护两件事：
1. **绝不再出现 wmic**（本机安全策略已禁用，历史上导致"旧进程杀不掉、
   重启后仍跑旧代码"）—— 用源码扫描做回归护栏。
2. tasklist / netstat 两条 PID 查询路径的解析正确（含各种干扰行）。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.infra import config_store, paths  # noqa: E402
from app.infra import process_supervisor as ps  # noqa: E402

TMP = os.path.join(tempfile.gettempdir(), "ws_supervisor_test")
SRC = Path(__file__).resolve().parents[1] / "app" / "infra" / "process_supervisor.py"


def isolate(**extra: str):
    """重建配置后再推临时路径覆盖，并返回新的 ConfigStore。

    ★ 顺序要害：ConfigStore.load() 末尾会 _push_paths()，把
    settings.default.json 里的 paths.* 推给 paths 模块，会盖掉测试的
    临时覆盖。所以必须「先 load 配置，后 set_overrides」，反了就会
    读写到真实 D:\\Whisper\\models、data 目录。
    """
    config_store.reset_config()
    cfg = config_store.get_config()          # 触发 load + _push_paths
    paths.set_overrides({"data_dir": TMP, **extra})   # 再覆盖，确保生效
    ps._shared = None
    return cfg


def setup() -> None:
    shutil.rmtree(TMP, ignore_errors=True)
    os.makedirs(TMP, exist_ok=True)
    isolate()
    assert str(paths.data_dir()).startswith(TMP), f"隔离失败: {paths.data_dir()}"


def teardown() -> None:
    paths._OVERRIDES.pop("runtimes_dir", None)
    paths._OVERRIDES.pop("models_dir", None)
    config_store.reset_config()
    ps._shared = None
    shutil.rmtree(TMP, ignore_errors=True)


def fake_run(mapping: dict[str, str]):
    """按命令首个 token 返回预置输出的 _run 替身。"""
    def _f(argv, timeout=10.0):
        return mapping.get(argv[0], "")
    return _f


# ── 1. 禁 wmic 回归护栏 ─────────────────────────────────
def test_no_wmic() -> None:
    src = SRC.read_text(encoding="utf-8")
    code_lines = [
        ln for ln in src.splitlines()
        if "wmic" in ln.lower() and not ln.lstrip().startswith("#")
    ]
    # 允许注释/文档字符串里提到 wmic（说明为什么不能用），但不允许出现在调用里
    bad = [ln for ln in code_lines if '"wmic"' in ln or "'wmic'" in ln]
    assert not bad, f"源码里出现 wmic 调用：{bad}"
    assert "tasklist" in src and "netstat" in src, "缺少 wmic 的替代实现"
    print("PASS 1 源码零 wmic 调用，tasklist/netstat 替代方案在位")


# ── 2. tasklist 解析 ────────────────────────────────────
def test_pids_by_name(monkey) -> None:
    sample = (
        '"whisper-server.exe","8260","Console","1","1,234,567 K"\n'
        '"whisper-server.exe","9001","Console","1","800,000 K"\n'
        "信息: 没有运行的任务匹配指定标准。\n"          # 中文系统的无匹配提示
        "\n"
    )
    monkey["_run"] = fake_run({"tasklist": sample})
    ps._run = monkey["_run"]
    pids = ps._pids_by_name()
    assert pids == [8260, 9001], pids
    # 无匹配时应返回空列表而不是抛异常
    ps._run = fake_run({"tasklist": "信息: 没有运行的任务匹配指定标准。"})
    assert ps._pids_by_name() == []
    print("PASS 2 tasklist CSV 解析正确（含中文无匹配提示）")


# ── 3. netstat 解析 ─────────────────────────────────────
def test_pids_by_port() -> None:
    sample = """
活动连接

  协议  本地地址          外部地址        状态           PID
  TCP    127.0.0.1:8080         0.0.0.0:0              LISTENING       8260
  TCP    127.0.0.1:18080        0.0.0.0:0              LISTENING       7777
  TCP    127.0.0.1:8080         127.0.0.1:54321        ESTABLISHED     4444
  TCP    0.0.0.0:7860           0.0.0.0:0              LISTENING       5555
  UDP    0.0.0.0:8080           *:*                                    6666
"""
    ps._run = fake_run({"netstat": sample})
    got = ps._pids_by_port(8080)
    assert got == [8260], f"应只取 8080 的 LISTENING 行，实际 {got}"
    assert ps._pids_by_port(7860) == [5555]
    assert ps._pids_by_port(9999) == []
    print("PASS 3 netstat 解析只取目标端口 LISTENING（排除 18080/已建立连接/UDP）")


# ── 4. 引擎解析与回退 ───────────────────────────────────
def test_resolve_engine() -> None:
    rt = Path(TMP) / "runtimes"
    (rt / "cpu").mkdir(parents=True, exist_ok=True)
    (rt / "cpu" / "whisper-server.exe").write_bytes(b"x")
    cfg = isolate(runtimes_dir=str(rt))

    sup = ps.ProcessSupervisor()
    exe, backend = sup.resolve_engine()
    # 首选 vulkan 缺失 → 回退 cpu（bin/ 旧布局也可能命中，两者都算通过）
    assert exe.is_file(), exe
    assert backend in ("cpu", "vulkan"), backend

    # 关掉 cpu_fallback 且首选后端缺失 → 明确报错
    cfg._data["hardware"]["cpu_fallback"] = False
    cfg._data["hardware"]["preferred_backend"] = "vulkan"
    real_vulkan = paths.vulkan_engine
    paths.vulkan_engine = lambda: rt / "vulkan" / "whisper-server.exe"  # 指向不存在
    try:
        sup2 = ps.ProcessSupervisor()
        try:
            sup2.resolve_engine()
            raise AssertionError("应抛 EngineNotFound")
        except ps.EngineNotFound as e:
            assert "找不到" in str(e)
    finally:
        paths.vulkan_engine = real_vulkan
        cfg._data["hardware"]["cpu_fallback"] = True
    print("PASS 4 引擎解析：缺失回退 + 关闭回退时明确报错")


# ── 5. 模型解析 ─────────────────────────────────────────
def test_resolve_model() -> None:
    # models_dir() 强制落在应用根目录内（app/infra/paths.py:models_dir → owns_path），
    # 应用外的覆盖（含 extra_model_dirs、传绝对路径的老用法）一律被拒，
    # 因此临时模型目录必须建在根目录内，否则 models_dir() 会回落到根下 models/。
    mdir = Path(paths.app_root()) / f"_tests_models_{os.getpid()}"
    shutil.rmtree(mdir, ignore_errors=True)
    mdir.mkdir(parents=True, exist_ok=True)
    (mdir / "tiny.bin").write_bytes(b"x")
    extra = Path(TMP) / "extra_models"
    extra.mkdir(parents=True, exist_ok=True)
    (extra / "far.bin").write_bytes(b"x")

    cfg = isolate(models_dir=str(mdir))
    cfg._data["models"]["extra_model_dirs"] = [str(extra)]
    sup = ps.ProcessSupervisor()
    try:
        assert sup.resolve_model("tiny.bin") == mdir / "tiny.bin", "根内 models_dir 未生效"
        abs_p = mdir / "tiny.bin"
        assert sup.resolve_model(abs_p) == abs_p, "根内的绝对路径应直用"

        try:
            sup.resolve_model("far.bin")
            raise AssertionError("应用外目录不应被采纳（extra_model_dirs 已废弃）")
        except ps.ModelNotFound:
            pass
        try:
            sup.resolve_model(extra / "far.bin")
            raise AssertionError("应用外的绝对路径必须拒绝")
        except ps.ModelNotFound as e:
            assert "拒绝使用" in str(e), str(e)

        try:
            sup.resolve_model("nope.bin")
            raise AssertionError("应抛 ModelNotFound")
        except ps.ModelNotFound as e:
            msg = str(e)
            assert "nope.bin" in msg and str(mdir) in msg, f"报错未列出候选路径：{msg}"
    finally:
        shutil.rmtree(mdir, ignore_errors=True)
    print("PASS 5 模型解析：根内 models_dir / 根内绝对路径 / 拒外部目录 / 缺失报候选")


# ── 6. 启动参数与旧实现等价 ─────────────────────────────
def test_build_spec() -> None:
    # models_dir() 只认应用根目录内的路径（外部覆盖会被丢弃并回落 models/），
    # 所以这里的假模型目录必须建在根下；假引擎仍放 TMP 由 runtimes_dir 覆盖。
    mdir = Path(paths.app_root()) / f"_tests_models_{os.getpid()}"
    rt = Path(TMP) / "runtimes"
    shutil.rmtree(mdir, ignore_errors=True)
    mdir.mkdir(parents=True, exist_ok=True)
    (mdir / "tiny.bin").write_bytes(b"x")
    (rt / "cpu").mkdir(parents=True, exist_ok=True)
    (rt / "cpu" / "whisper-server.exe").write_bytes(b"x")

    cfg = isolate(models_dir=str(mdir), runtimes_dir=str(rt))
    cfg._data["hardware"]["threads"] = 8
    sup = ps.ProcessSupervisor()
    try:
        spec = sup.build_spec(model="tiny.bin", port=8080)
        argv = spec.to_argv()
        # 旧 app.py: [exe, --host,127.0.0.1, --port,8080, -m,MODEL, -t,8, -l,auto]
        assert argv[1:] == ["--host", "127.0.0.1", "--port", "8080",
                            "-m", str(mdir / "tiny.bin"), "-t", "8", "-l", "auto"], argv
        assert argv[0].endswith("whisper-server.exe")
    finally:
        shutil.rmtree(mdir, ignore_errors=True)
    print("PASS 6 启动参数与旧 start_backend 逐项等价")


# ── 7. 幂等启动 / PID 文件 / status 纯字典 ──────────────
def test_idempotent_and_pidfile() -> None:
    # start() 先 build_spec 再判在线（端口活着但装的是别的模型时要按目标重建），
    # 所以必须给一个能解析出模型与引擎的环境，否则 build_spec 先抛 ModelNotFound。
    mdir = Path(paths.app_root()) / f"_tests_models_{os.getpid()}"
    rt = Path(TMP) / "runtimes"
    shutil.rmtree(mdir, ignore_errors=True)
    mdir.mkdir(parents=True, exist_ok=True)
    (mdir / "ggml-tiny-test.bin").write_bytes(b"x")
    (rt / "cpu").mkdir(parents=True, exist_ok=True)
    (rt / "cpu" / "whisper-server.exe").write_bytes(b"x")
    cfg = isolate(models_dir=str(mdir), runtimes_dir=str(rt))
    cfg._data["models"]["default_model"] = "ggml-tiny-test.bin"
    target = mdir / "ggml-tiny-test.bin"

    sup = ps.ProcessSupervisor()
    sup.is_running = lambda timeout=1.0: True          # 假装已在线
    sup.loaded_model = lambda: target                  # 且装的正是目标模型
    real_popen = ps.subprocess.Popen
    ps.subprocess.Popen = lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("已在线仍试图启动新进程")
    )
    try:
        assert sup.start() is True, "已在线时 start 应直接返回 True"
    finally:
        ps.subprocess.Popen = real_popen

    sup._write_pid(4321)
    assert sup.pid_file().exists()
    assert sup._read_pid() == 4321
    st = sup.status()
    assert isinstance(st, dict) and st["running"] is True and st["pid"] == 4321
    assert set(st) == {"running", "host", "port", "pid", "owned", "backend", "model",
                       "loaded_model", "loaded_model_path"}, st.keys()
    assert all(not hasattr(v, "__module__") or "gradio" not in str(type(v))
               for v in st.values()), "status 混入了 UI 对象"
    sup._clear_pid()
    assert not sup.pid_file().exists() and sup._read_pid() is None
    shutil.rmtree(mdir, ignore_errors=True)
    print("PASS 7 start 幂等 + PID 文件读写清理 + status 为纯字典")


def main() -> int:
    setup()
    real_run = ps._run
    try:
        test_no_wmic()
        test_pids_by_name({})
        test_pids_by_port()
        ps._run = real_run
        test_resolve_engine()
        test_resolve_model()
        test_build_spec()
        test_idempotent_and_pidfile()
        print("ALL_SUPERVISOR_TESTS_OK")
        return 0
    finally:
        ps._run = real_run
        teardown()


if __name__ == "__main__":
    raise SystemExit(main())
