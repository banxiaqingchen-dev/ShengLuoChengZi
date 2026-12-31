"""路径解析唯一来源（infra 层）。

设计约束：
- 全工程禁止出现任何盘符路径字面量。所有路径都必须经本模块解析。
- app_root() 在开发态由本文件位置推导，打包态由 sys.executable 推导，
  因此整个目录整体剪切到任意盘符双击即用（F6 / 解压即用前提）。
- 解析优先级：显式覆盖(绝对) > 显式覆盖(相对 app_root) > 内置默认。
- 为兼容过渡期，引擎/图标等优先取新布局，缺失时回退到旧布局（bin/、仓库根），
  这样 T0.1 落地后新旧两种目录结构都能跑，直到 T1.3 完成迁移。
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from shutil import which

__all__ = [
    "app_root", "set_overrides", "resolve",
    "config_dir", "settings_file", "default_settings_file",
    "models_dir", "runtimes_dir", "vulkan_engine", "cpu_engine", "cuda_engine",
    "ffmpeg_bin", "ffprobe_bin",
    "data_dir", "jobs_dir", "job_dir", "job_output_dir",
    "realtime_dir", "cache_dir", "logs_dir",
    "safe_dir_name", "key_notes_dir", "media_dir", "media_job_dir",
    "legacy_media_job_dir", "interview_media_dir",
    "ico_path", "static_dir", "ensure_dirs",
]

# ConfigStore 加载后写入的覆盖项（键名见各 *_dir 函数）。
_OVERRIDES: dict[str, str] = {}


def app_root() -> Path:
    """应用根目录。开发态：app/infra/paths.py 上溯两级；打包态：可执行文件所在目录。

    这个根用于**可写数据**（data/models/logs/settings.json），打包后就在 exe 旁边。
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def resource_root() -> Path:
    """只读资源根目录（前端产物、默认配置、引擎二进制）。

    PyInstaller 6.x 的 onedir 会把 --add-data 的内容放进 `_internal`，
    与 exe 同级目录不同。资源必须用 sys._MEIPASS 定位，否则打包后找不到。
    开发态与 app_root 相同。
    """
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return app_root()


def set_overrides(mapping: dict[str, str] | None) -> None:
    """由 ConfigStore 在配置加载或写入后调用。

    空字符串会写入，避免用户清空某项覆盖时旧值残留。
    resolve() 会自行判断空值，因此保留空键不会让路径解析出错。
    """
    if not mapping:
        return
    _OVERRIDES.update({k: str(v) for k, v in mapping.items() if v is not None})


def resolve(key: str, *default_parts: str) -> Path:
    """按优先级解析一个逻辑路径键。"""
    if key in _OVERRIDES and _OVERRIDES[key]:
        p = Path(_OVERRIDES[key])
        return p if p.is_absolute() else app_root() / p
    return app_root().joinpath(*default_parts)


def owns_path(p: str | Path) -> bool:
    """路径是否落在应用根目录内。

    模型与运行时只允许放在应用目录下。外部目录（哪怕盘符不同、文件名相同）
    一律不认，避免同一份权重被两处引用、日志里出现来源不明的加载路径。
    """
    try:
        target = Path(p).resolve()
        root = app_root().resolve()
    except (OSError, RuntimeError):
        return False
    return target == root or root in target.parents


# ── 配置 ────────────────────────────────────────────────
def config_dir() -> Path:
    return resolve("config_dir", "config")

def settings_file() -> Path:
    return config_dir() / "settings.json"

def default_settings_file() -> Path:
    """出厂默认配置。随包分发，只读，因此在资源目录里找。"""
    return resource_root() / "config" / "settings.default.json"


# ── 模型 ────────────────────────────────────────────────
def models_dir() -> Path:
    """模型目录，强制落在应用根目录内（配置指向外部时忽略该覆盖）。"""
    d = resolve("models_dir", "models")
    return d if owns_path(d) else app_root() / "models"


# ── 引擎运行时 ──────────────────────────────────────────
def runtimes_dir() -> Path:
    return resolve("runtimes_dir", "runtimes")

def vulkan_engine() -> Path:
    """Vulkan 后端引擎；优先新布局，回退旧布局 bin/。"""
    primary = runtimes_dir() / "vulkan" / "whisper-server.exe"
    if primary.exists():
        return primary
    for base in (app_root(), resource_root()):
        legacy = base / "bin" / "whisper-server.exe"
        if legacy.exists():
            return legacy
    return primary

def cpu_engine() -> Path:
    primary = runtimes_dir() / "cpu" / "whisper-server.exe"
    if primary.exists():
        return primary
    for base in (app_root(), resource_root()):
        legacy = base / "bin" / "whisper-server.exe"
        if legacy.exists():
            return legacy
    return primary


def cuda_engine() -> Path:
    """CUDA 后端引擎（可选组件，不随包内置）。

    缺失是正常状态（只有 NVIDIA 用户才需要），hardware_probe 据此判定后端不可用。
    """
    return runtimes_dir() / "cuda" / "whisper-server.exe"


# ── 媒体工具 ────────────────────────────────────────────
def ffmpeg_bin() -> Path:
    cand = resolve("ffmpeg_bin", "third_party", "ffmpeg", "bin", "ffmpeg.exe")
    if cand.exists():
        return cand
    packed = resource_root() / "third_party" / "ffmpeg" / "bin" / "ffmpeg.exe"
    if packed.exists():
        return packed
    found = which("ffmpeg")
    return Path(found) if found else cand

def ffprobe_bin() -> Path:
    cand = resolve("ffprobe_bin", "third_party", "ffmpeg", "bin", "ffprobe.exe")
    if cand.exists():
        return cand
    packed = resource_root() / "third_party" / "ffmpeg" / "bin" / "ffprobe.exe"
    if packed.exists():
        return packed
    found = which("ffprobe")
    return Path(found) if found else cand


# ── 运行数据（可整体删除） ──────────────────────────────
def data_dir() -> Path:
    return resolve("data_dir", "data")

def data_rel(path) -> str:
    """路径相对数据根的展示串，反斜杠分隔、不带前导分隔符。

    卡片要显示「存在哪一层」，用绝对路径太长、只给外层媒体名又不够精确，
    统一由后端给出相对数据根的两级串（媒体目录\\任务子目录）。不在数据根
    下的路径原样返回，避免抛错影响接口。
    """
    p = Path(path)
    try:
        return str(p.relative_to(data_dir())).replace("/", "\\")
    except Exception:
        return str(p)

def _under_data(key: str, sub: str) -> Path:
    """data 子目录解析：显式覆盖键优先，否则派生自 data_dir()。

    这样 settings 里既可以只改 data_dir 整体搬家，也可以单独把 jobs/logs
    指到别的盘（大文件分流），测试也能精确隔离某一个子目录。
    """
    if _OVERRIDES.get(key):
        return resolve(key)
    return data_dir() / sub

def jobs_dir() -> Path:
    return _under_data("jobs_dir", "jobs")

def job_dir(job_id: str) -> Path:
    """单任务落盘目录：data/jobs/<job_id>/。JobStore 用它存 job.json。"""
    return jobs_dir() / job_id

def job_output_dir(job_id: str) -> Path:
    """单任务的产物目录：data/jobs/<job_id>/output/。

    历史缺陷：产物曾用 tempfile.mkstemp 写到 %TEMP%，路径虽持久化进 job.json，
    系统重启清理后 pick_format 全部失效，历史任务无法下载。
    """
    return job_dir(job_id) / "output"

def realtime_dir() -> Path:
    return _under_data("realtime_dir", "realtime")

def cache_dir() -> Path:
    return _under_data("cache_dir", "cache")

def logs_dir() -> Path:
    return _under_data("logs_dir", "logs")


# data 根下已占用的目录名，媒体名撞上时加前缀，避免产物混进 jobs/cache 里
# 笔记产物统一收在 data/key notes/<媒体名>/<job_id>/ 下
_KEY_NOTES_SUBDIR = "key notes"

_RESERVED_DATA_NAMES = {"jobs", "cache", "logs", "realtime", "interview",
                        "key notes", "keys", "notes",
                        "models", "config", "runtimes", "temp", "tmp", "output"}

_WINDOWS_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_dir_name(name: str, fallback: str = "未命名") -> str:
    """把媒体名整理成可用的目录名：去非法字符、去首尾点与空格、避开保留名。"""
    text = _WINDOWS_BAD_CHARS.sub("_", str(name or "")).strip()
    text = text.strip(" .")
    if not text:
        text = fallback
    if text.lower() in _RESERVED_DATA_NAMES:
        text = "媒体_" + text
    return text[:80].rstrip(" .") or fallback


def key_notes_dir() -> Path:
    """笔记产物的总目录：data/key notes/。

    转写产物在 data/jobs 里自成一体，笔记是人要看的成品，单独归一层，
    免得 data 根下和媒体名平铺在一起分不清。
    """
    return _under_data("key_notes_dir", _KEY_NOTES_SUBDIR)


def media_dir(name: str) -> Path:
    """按媒体名称立目录：data/key notes/<媒体名>/，同一份媒体的笔记都归到这里。

    媒体目录只做外层容器，具体产物按任务再分一层子目录，见 media_job_dir：
    同一份媒体会被多个任务用到（不同模型、不同时间重跑），任务之间必须隔离，
    否则 A 任务看到 B 任务的笔记、删 A 也动不了 B 的东西。
    """
    return key_notes_dir() / safe_dir_name(name)


def media_job_dir(name: str, job_id: str) -> Path:
    """笔记所在的任务目录：data/key notes/<媒体名>/<job_id>/。

    一个任务一个子目录，卡片上的「份数」就只算本任务生成的几份；
    删除也只在本目录里进行，不会碰到同媒体下别的任务。
    """
    return media_dir(name) / safe_dir_name(job_id, "任务")


def legacy_media_job_dir(name: str, job_id: str) -> Path:
    """3.5.76 之前的笔记任务目录：data/<媒体名>/<job_id>/。

    只用于读取历史产物，写入一律走 media_job_dir。
    """
    return data_dir() / safe_dir_name(name) / safe_dir_name(job_id, "任务")


def interview_media_dir(name: str) -> Path:
    """面试材料的媒体目录：data/interview/<媒体名>/，与笔记同一套命名逻辑。"""
    return _under_data("interview_dir", "interview") / safe_dir_name(name)


def interview_job_dir(name: str, job_id: str) -> Path:
    """面试材料的任务目录：data/interview/<媒体名>/<job_id>/，与笔记同构。"""
    return interview_media_dir(name) / safe_dir_name(job_id, "任务")


# ── 资源 ────────────────────────────────────────────────
def ico_path() -> Path:
    """应用图标；默认在仓库根（与旧布局 whisper.ico 同位置）。"""
    return resolve("ico_path", "whisper.ico")


def static_dir() -> Path:
    """前端静态产物目录（Vue 构建后的 dist）。

    解析顺序：显式覆盖 > app/api/static（打包态，PyInstaller datas 收集）
    > frontend/dist（开发态，npm run build 的默认输出）。
    两者都不存在时返回打包态路径，由 API 层决定是否降级为纯 API 模式。
    """
    if _OVERRIDES.get("static_dir"):
        return resolve("static_dir")
    packaged = resource_root() / "app" / "api" / "static"
    if packaged.is_dir():
        return packaged
    dev = resource_root() / "frontend" / "dist"
    return dev if dev.is_dir() else packaged


def ensure_dirs() -> None:
    """创建全部运行时目录（幂等）。"""
    for d in (config_dir(), models_dir(), runtimes_dir(),
             data_dir(), jobs_dir(), key_notes_dir(),
             realtime_dir(), cache_dir(), logs_dir()):
        d.mkdir(parents=True, exist_ok=True)
    # 自定义输出根目录由 build_all_formats 按需创建（os.makedirs），
    # 这里不主动创建，避免用户填了无效路径时启动即失败


def sync_bundled_models() -> list[str]:
    """把随包内置的模型复制到可写 models 目录（目标已存在则跳过）。

    打包后内置模型位于 `_internal/models`（只读），而运行时读写的是 exe 同级的
    `models/`。不同步的话首次启动会认为模型缺失，重新下载 141MB 的 base 模型。
    开发态两者是同一目录，直接返回空列表。

    返回实际复制过去的文件名，供日志展示。
    """
    import shutil

    src = resource_root() / "models"
    dst = models_dir()
    try:
        if not src.is_dir() or src.resolve() == dst.resolve():
            return []
    except OSError:
        return []

    dst.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []
    for f in src.iterdir():
        if not f.is_file():
            continue
        target = dst / f.name
        if target.exists():
            continue
        try:
            shutil.copy2(f, target)
            copied.append(f.name)
        except OSError:
            continue
    return copied


if __name__ == "__main__":
    print("app_root   :", app_root())
    print("vulkan     :", vulkan_engine(), "exists=", vulkan_engine().exists())
    print("ffmpeg     :", ffmpeg_bin(), "exists=", ffmpeg_bin().exists())
    print("models_dir :", models_dir())
    print("data_dir   :", data_dir())
