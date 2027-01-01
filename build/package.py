"""声落成字 打包脚本（P4）。

设计原则：**白名单收集**。只把运行必需的资源打进包，其余一律不带。
明确排除测试数据、模型库（除内置两个）、开发文档、旧 Gradio 代码、虚拟环境。

打包内容：
    app/api/static   前端构建产物
    bin              whisper-server.exe 及依赖 dll
    config           出厂默认配置
    models           仅 ggml-base.bin 与 VAD（作为默认模型，开箱即用）

产物结构（PyInstaller 6.x onedir）：
    dist/WhisperStudio/
        WhisperStudio.exe
        _internal/{app/api/static, bin, config, models}

路径解析由 app/infra/paths.py 的 resource_root()（sys._MEIPASS）负责；
内置模型在首次启动时由 sync_bundled_models() 复制到可写 models 目录。

用法：
    python build/package.py                    # 产出 dist/WhisperStudio
    python build/package.py --distpath dist_x  # 输出到指定目录
    python build/package.py --check            # 只打印清单，不执行
"""
from __future__ import annotations

import argparse
import hashlib
import shutil
import time
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# 内置模型：随包分发，装完即可转写，无需联网
BUILTIN_MODELS = ["ggml-base.bin", "ggml-silero-v5.1.2.bin"]

# 引擎运行必需文件。bin/ 里还有 bench/test-vad/whisper-cli 等开发工具，
# 以及 hi.txt、py_test.txt 等临时文件，一律不带。
ENGINE_FILES = [
    "whisper-server.exe", "whisper.dll", "ggml.dll",
    "ggml-base.dll", "ggml-cpu.dll", "ggml-vulkan.dll",
]

# VC++ 运行库：pefile 扫导入表，whisper-server.exe 与 ggml-*.dll / whisper.dll
# 依赖 msvcp140、vcruntime140、vcruntime140_1，ggml-cpu.dll 还依赖 vcomp140（OpenMP）。
# 目标机没装 VC_redist 时 ggml-cpu.dll 直接加载失败，连 CPU 回退都起不来。
# 放在 bin/ 与 whisper-server.exe 同目录，DLL 搜索路径优先命中，不必改系统环境。
VCRUNTIME_FILES = [
    "msvcp140.dll", "vcruntime140.dll", "vcruntime140_1.dll", "vcomp140.dll",
]

# 白名单：(源路径, 包内目标路径)
INCLUDE: list[tuple[str, str]] = [
    ("frontend/dist", "app/api/static"),
    # 运行时窗口/任务栏图标（paths.ico_path() 默认读仓库根的 whisper.ico）。
    # 不带进包时打包态会退回系统默认图标，与安装包快捷方式的绿色图标不一致。
    ("whisper.ico", "."),
    ("assets/app_icon.ico", "."),
    ("config/settings.default.json", "config"),
    # F11 Key 笔记的提示词正文改由 app/core/prompt_vault.py 内置密文提供，
    # 源码树的 config/prompts 只作开发期源料，一律不进包（否则等于白送明文）。
    # 引擎只带运行必需的 6 个文件。bin/ 里还有 bench/test-vad/whisper-cli
    # 等开发工具与 hi.txt、py_test.txt 等临时文件，一律不带。
    # 多语言词条：app/i18n/__init__.py 的 _locale_dir() 用 __file__ 相对定位
    # app/i18n/locales/，不看 sys._MEIPASS，所以必须按同样的相对路径随包。
    ("app/i18n/locales", "app/i18n/locales"),
    *[(f"bin/{f}", "bin") for f in ENGINE_FILES],
    *[(f"bin/{f}", "bin") for f in VCRUNTIME_FILES],
    # 随包附带 ffmpeg/ffprobe：用户机器不必预装，解压即用（ffplay 用不到）
    ("third_party/ffmpeg/bin/ffmpeg.exe", "third_party/ffmpeg/bin"),
    ("third_party/ffmpeg/bin/ffprobe.exe", "third_party/ffmpeg/bin"),
] + [(f"models/{m}", "models") for m in BUILTIN_MODELS]

REQUIRED = [
    "app/main.py",
    "app/desktop.py",
    # 退出/启动前清场：desktop.py 与 main.py 都在函数体内 import，
    # 静态分析容易漏，先保证源文件在，出包后再用 --check 复核。
    "app/infra/shutdown_cleanup.py",
    # 原生启动窗：双击后 0.3 秒内给画面，同样在函数体内 import
    "app/infra/boot_splash.py",
    "app/i18n/locales/en.json",
    "frontend/dist/index.html",
    "bin/whisper-server.exe",
    *[f"bin/{f}" for f in VCRUNTIME_FILES],
    "config/settings.default.json",
    "third_party/ffmpeg/bin/ffmpeg.exe",
    "third_party/ffmpeg/bin/ffprobe.exe",
] + [f"models/{m}" for m in BUILTIN_MODELS]

# 强制排除的模块（旧 Gradio 界面、开发期依赖）
EXCLUDE_MODULES = [
    "gradio", "gradio_client", "pytest", "matplotlib", "IPython",
    "notebook", "pandas", "scipy", "tkinter",
    # 英文原形校准只用 jieba 的词频词典（app/core/translit._in_dict），
    # 拼音比对那条链路已弃用，pypinyin 与 jieba 的分词/词性/LAC 子包都是纯负重：
    # 实测整包不带时 627.0 MB，全带时 660.3 MB，这四样占 28 MB。
    "pypinyin",
    "jieba.analyse", "jieba.posseg", "jieba.lac_small",
]

# 产物里绝不允许出现的目录名
FORBIDDEN_DIRS = {
    "data", "tests", "docs", "_backup", "legacy", "logs",
    "web", "node_modules", "__pycache__", ".git", "uploads", "jobs",
}

# models 目录里只允许这些文件存在
ALLOWED_MODEL_FILES = set(BUILTIN_MODELS)

# bin 目录里只允许这些文件（排除 bench/test-vad/whisper-cli 等开发工具）
ALLOWED_BIN_FILES = set(ENGINE_FILES) | set(VCRUNTIME_FILES)


def _md5(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest().upper()


# 逐文件比对的目录：开发侧（ROOT.parent）与打包源（ROOT）必须一致
SYNC_DIRS = ["app", "frontend/dist"]

# 这两份 iss 的基准目录不同，OutDir / SourceDir 行天然不一样，比对时跳过
ISS_SKIP_PREFIX = ("OutDir", "SourceDir")

# 解释器缓存与构建中间产物不进比对：同一份源码被不同版本解释器跑过，pyc 内容
# 必然不同，比了只会淹掉真正的源码差异。
SKIP_DIR_NAMES = {"__pycache__", ".pytest_cache", ".mypy_cache", "node_modules"}
SKIP_SUFFIXES = (".pyc", ".pyo", ".map")


def _walk(base: Path, rel: str) -> dict:
    root = base / rel
    if not root.exists():
        return {}
    if root.is_file():
        return {rel: root}
    out = {}
    for p in root.rglob("*"):
        if not p.is_file():
            continue
        if SKIP_DIR_NAMES & set(p.parts):
            continue
        if p.suffix.lower() in SKIP_SUFFIXES:
            continue
        key = str(p.relative_to(base)).replace("\\", "/")
        out[key] = p
    return out


def sync_check() -> bool:
    """开发侧与打包源逐文件哈希比对。

    出过事：app/ 漏同步就打包，包里跑的是旧后端，界面症状诡异到要从二进制里
    检索函数名才能确认。原来的 --check 只验证必需文件在不在，不比内容，这份
    检查补上「内容是否一致」。
    """
    dev = ROOT.parent
    ok = True
    print("\n=== 开发侧 / 打包源 哈希比对 ===")
    for rel in SYNC_DIRS:
        dev_files = _walk(dev, rel)
        pack_files = _walk(ROOT, rel)
        if not dev_files and not pack_files:
            print("  [跳过] %s（两侧都没有）" % rel)
            continue
        only_dev = sorted(set(dev_files) - set(pack_files))
        only_pack = sorted(set(pack_files) - set(dev_files))
        diffs = [k for k in sorted(set(dev_files) & set(pack_files))
                 if _md5(dev_files[k]) != _md5(pack_files[k])]
        tag = "一致" if not (only_dev or only_pack or diffs) else "不一致"
        print("  [%s] %s：开发侧 %d / 打包源 %d 文件"
              % (tag, rel, len(dev_files), len(pack_files)))
        if only_dev:
            ok = False
            print("    打包源缺 %d 个：%s" % (len(only_dev), ", ".join(only_dev[:8])))
        if only_pack:
            ok = False
            print("    打包源多 %d 个：%s" % (len(only_pack), ", ".join(only_pack[:8])))
        if diffs:
            ok = False
            print("    内容不同 %d 个：%s" % (len(diffs), ", ".join(diffs[:8])))

    iss_dev = dev / "build" / "installer.iss"
    iss_pack = ROOT / "build" / "installer.iss"
    if iss_dev.is_file() and iss_pack.is_file():
        a = [l for l in iss_dev.read_text(encoding="utf-8-sig").splitlines()
             if not any(k in l for k in ISS_SKIP_PREFIX)]
        b = [l for l in iss_pack.read_text(encoding="utf-8-sig").splitlines()
             if not any(k in l for k in ISS_SKIP_PREFIX)]
        if a == b:
            print("  [一致] build/installer.iss（忽略 OutDir/SourceDir 两行差异）")
        else:
            ok = False
            bad = [str(i) for i, (x, y) in enumerate(zip(a, b), 1) if x != y]
            print("  [不一致] build/installer.iss 有 %d 行不同：%s"
                  % (len(bad), ", ".join(bad[:8])))
    else:
        ok = False
        print("  [缺失] build/installer.iss 有一侧不存在")

    print("  " + ("同步检查通过" if ok else "同步检查未通过：先同步再打包"))
    return ok


def _has_tk() -> bool:
    """当前解释器是否带 tkinter（PyInstaller 的 splash 靠 Tk 绘制）。"""
    try:
        import tkinter  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


def human(nbytes: int) -> str:
    return f"{nbytes / 1024 / 1024:.1f} MB"


def dir_size(p: Path) -> int:
    if p.is_file():
        return p.stat().st_size
    total = 0
    for f in p.rglob("*"):
        if f.is_file():
            try:
                total += f.stat().st_size
            except OSError:
                pass
    return total


def move_aside(path: Path) -> "Path | None":
    """把已有目录重命名移开，返回新路径。

    为什么不用删除：当前环境对「单次调用累计删除文件数」有硬阈值（50 个），
    产物有 800+ 文件，无论怎么分批都过不去。重命名是原子操作，不受该限制。
    移开后的旧目录可在资源管理器里手动删除，或保留作为回滚备份。
    """
    import time

    if not path.exists():
        return None
    stamp = time.strftime("%Y%m%d_%H%M%S")
    target = path.with_name(f"{path.name}_old_{stamp}")
    try:
        path.rename(target)
        return target
    except OSError as e:
        print(f"  [警告] 无法移开旧目录 {path.name}：{e}")
        return None


def check_inputs() -> bool:
    ok = True
    for rel in REQUIRED:
        p = ROOT / rel
        if not p.exists():
            print(f"  [缺失] {rel}")
            ok = False
        else:
            print(f"  [存在] {rel:42} {human(dir_size(p))}")
    return ok


def print_manifest() -> None:
    print("\n=== 打包内容（白名单）===")
    total = 0
    for src, dest in INCLUDE:
        p = ROOT / src
        if not p.exists():
            print(f"  [跳过] {src}（不存在）")
            continue
        sz = dir_size(p)
        total += sz
        print(f"  {src:42} -> {dest:18} {human(sz):>9}")
    print(f"  合计约 {human(total)}")
    print("\n=== 明确不打包 ===")
    print("  data/（任务与上传）、models 里的千问与 large-v3、tests/、docs/、")
    print("  _backup/、legacy/、logs/、web/（venv）、frontend/src、node_modules、")
    print("  以及 gradio 等开发期依赖（--exclude-module）")


def verify_output(dist: Path) -> int:
    """校验产物：没有混入禁止目录，models 里只有内置模型。"""
    print("\n=== 产物校验 ===")
    problems = 0

    for p in dist.rglob("*"):
        if p.is_dir() and p.name.lower() in FORBIDDEN_DIRS:
            print(f"  [不该出现] {p.relative_to(dist)}")
            problems += 1

    for md in dist.rglob("models"):
        if not md.is_dir():
            continue
        extra = [f.name for f in md.iterdir()
                 if f.is_file() and f.name not in ALLOWED_MODEL_FILES]
        if extra:
            print(f"  [models 混入非内置模型] {extra}")
            problems += len(extra)

    for bd in dist.rglob("bin"):
        if not bd.is_dir():
            continue
        # third_party/ffmpeg/bin 是 ffmpeg 自己的目录，不按引擎白名单校验
        if "third_party" in bd.parts:
            continue
        extra = [f.name for f in bd.rglob("*")
                 if f.is_file() and f.name not in ALLOWED_BIN_FILES]
        if extra:
            print(f"  [bin 混入开发工具] {extra}")
            problems += len(extra)

    exe = dist / "WhisperStudio.exe"
    checks = {
        "可执行文件": exe.is_file(),
        "前端产物": bool(list(dist.rglob("app/api/static/index.html"))),
        "多语言词条": bool(list(dist.rglob("app/i18n/locales/zh-TW.json"))),
        "推理引擎": bool(list(dist.rglob("bin/whisper-server.exe"))),
        "VC 运行库": bool(list(dist.rglob("bin/vcruntime140.dll"))),
        "默认配置": bool(list(dist.rglob("config/settings.default.json"))),
        "base 模型": bool(list(dist.rglob("models/ggml-base.bin"))),
        "VAD 模型": bool(list(dist.rglob("models/ggml-silero-v5.1.2.bin"))),
    }
    for name, ok in checks.items():
        print(f"  {name:8} {'已包含' if ok else '缺失'}")
        if not ok:
            problems += 1

    print(f"  产物总大小 {human(dir_size(dist))}")
    print(f"\n{'PASS' if problems == 0 else 'FAIL'} 产物完整性")
    return problems


def trim_jieba_data(dist_target: Path) -> None:
    """剪掉 jieba 里用不到的数据文件。

    PyInstaller 的 jieba hook 会把整个包的数据都收进来，但英文原形校准只查词频：
    运行时只读 jieba/dict.txt（5.1 MB）和 finalseg 的 HMM 三件套（1.3 MB）。
    词性标注、关键词抽取、LAC 模型一次都用不到，留着就是 23 MB 白送。
    """
    pkg = dist_target / "_internal" / "jieba"
    if not pkg.is_dir():
        print("\n=== 裁剪 jieba 冗余数据 ===")
        print("  未找到 jieba 包，跳过")
        return
    dropped = 0
    stuck: list[str] = []
    for name in ("analyse", "posseg", "lac_small", "finalseg/lac_small"):
        target = pkg / name
        if not target.exists():
            continue
        size = sum(f.stat().st_size for f in target.rglob("*") if f.is_file())
        # PyInstaller 刚写完 COLLECT，文件句柄与杀软扫描可能还压着，rmtree 会静默失败；
        # 早先带 ignore_errors=True 时账面释放 23.5 MB、目录其实一个没少。这里退避重试。
        for attempt in range(4):
            try:
                shutil.rmtree(target)
                break
            except Exception as exc:                       # noqa: BLE001
                if attempt == 3:
                    stuck.append(f"{name}（{type(exc).__name__}）")
                else:
                    time.sleep(0.5 * (attempt + 1))
        if target.exists():
            stuck.append(f"{name}（仍存在）")
        else:
            dropped += size
    print("\n=== 裁剪 jieba 冗余数据 ===")
    print(f"  释放 {dropped / 1024 / 1024:.1f} MB")
    if stuck:
        print("  [警告] 以下目录没删掉，产物会偏大：" + "、".join(stuck))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", default="WhisperStudio")
    ap.add_argument("--distpath", default=str(ROOT / "dist"))
    ap.add_argument("--workpath", default=str(ROOT / "build_pyinstaller"))
    ap.add_argument("--onefile", action="store_true", help="单文件模式（启动慢，不推荐）")
    ap.add_argument("--icon", default=str(ROOT / "assets" / "app_icon.ico"))
    ap.add_argument("--console", action="store_true",
                    help="保留控制台窗口（仅调试用，正式包默认无窗口）")
    ap.add_argument("--check", action="store_true", help="只打印清单，不执行打包")
    args = ap.parse_args()

    print("=== 输入检查 ===")
    if not check_inputs():
        print("\n缺少必需文件，终止")
        return 1

    print_manifest()
    if args.check:
        return 0 if sync_check() else 2

    if not sync_check():
        print("\n开发侧与打包源不一致，终止（先同步再打包）")
        return 2

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--onefile" if args.onefile else "--onedir",
        "--name", args.name,
        "--distpath", args.distpath,
        "--workpath", args.workpath,
        "--noconfirm",
        # --windowed 不创建控制台窗口。带 --console 时双击会弹黑框，
        # 用户一旦关掉那个窗口进程就被杀，软件随即失效。
        "--console" if args.console else "--windowed",
    ]
    icon = Path(args.icon)
    if icon.is_file():
        cmd += ["--icon", str(icon)]

    # 启动图：PyInstaller 的 splash 由 bootloader 显示，比 Python 解释器与
    # 所有 import 都早，用户双击后 0.2~0.5 秒就能看到画面，不用干等
    # pywebview 把窗口建出来。主窗口一出来 desktop.py 就调 pyi_splash.close() 收掉。
    # 前提是解释器带 tkinter（PyInstaller 的 splash 靠 Tk 画），
    # 本项目 venv 用的是 workbuddy 便携 Python，没有 tcl/tk，所以要先探一下，
    # 否则 PyInstaller 会直接以「platform does not support splash」退出。
    splash = ROOT / "assets" / "splash.png"
    if splash.is_file() and _has_tk():
        cmd += ["--splash", str(splash)]
    elif not splash.is_file():
        print(f"  [提示] 缺少启动图 {splash}，本次不带 splash")
    else:
        print("  [提示] 当前解释器没有 tkinter，PyInstaller splash 用不了，"
              "本次不带启动图（desktop.py 会用自己的原生启动窗兜底）")

    sep = ";" if sys.platform == "win32" else ":"
    for src, dest in INCLUDE:
        p = ROOT / src
        if p.exists():
            cmd += ["--add-data", f"{p}{sep}{dest}"]

    for m in EXCLUDE_MODULES:
        cmd += ["--exclude-module", m]

    # 这几个模块都是在函数体内 import（为了不拖慢启动、也为了拿不到模块时能降级），
    # PyInstaller 的静态分析偶尔会漏，显式点名保证进包。
    for mod in ("app.infra.boot_splash", "app.infra.shutdown_cleanup"):
        cmd += ["--hidden-import", mod]

    # pywebview 走 EdgeChromium 需要 pythonnet/clr-loader 的运行时文件；
    # crispasr 包内自带 crispasr.dll / whisper.dll / ggml-*.dll（约 79MB），
    # 它们是 ctypes 加载的数据文件，不 collect 会导致运行时
    # "Failed to load dynlib 'crispasr.dll'"。
    for pkg in ("webview", "clr_loader", "crispasr"):
        cmd += ["--collect-all", pkg]

    cmd += [str(ROOT / "app" / "main.py")]

    # 旧产物重命名移开，避免 PyInstaller 内部批量删除触发安全阈值
    dist_target = Path(args.distpath) / args.name
    work_target = Path(args.workpath) / args.name
    print(f"\n=== 移开旧产物 ===")
    for t in (dist_target, work_target):
        moved = move_aside(t)
        if moved:
            print(f"  {t.name} -> {moved.name}")
    print("  旧目录可在资源管理器里手动删除")

    print("\n=== 执行 PyInstaller ===")
    ret = subprocess.run(cmd, cwd=str(ROOT)).returncode
    if ret != 0:
        print(f"PyInstaller 失败，退出码 {ret}")
        return ret

    trim_jieba_data(dist_target)
    return 0 if verify_output(dist_target) == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
