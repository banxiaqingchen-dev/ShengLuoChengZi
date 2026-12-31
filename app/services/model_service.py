"""模型服务：扫描/迁移(F6) + 更新检查/下载/调度(F2)（services 层）。

UI 只调本层动词方法 + 纯字典快照；本层可 import infra；不 import gradio。
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Optional

from app.core.model_catalog import (CATALOG, ENGINES, catalog_by_filename,
                                    catalog_by_key)
from app.core.model_types import DownloadTask, MigrationResult, ModelEntry, UpdateInfo
from app.i18n import t
from app.infra import downloader as dl
from app.infra import paths
from app.infra.config_store import get_config

__all__ = ["ModelService", "get_model_service"]

_log = logging.getLogger(__name__)

_MODEL_SUFFIXES = (".bin", ".gguf")  # .bin=whisper ggml；.gguf=CrispASR（千问 Qwen3-ASR）
_SCHED_POLL = 3600                    # 周期检查唤醒间隔（秒）


def _mirror_hosts() -> list[str]:
    """配置镜像源 → host 列表（含自定义源，空则默认 HF）。"""
    cfg = get_config()
    hosts = [str(cfg.get("update.custom_source", "") or "").strip()]
    for n in cfg.get("update.sources", ["hf-mirror", "hf"]) or []:
        k = str(n).strip().lower()
        if k == "hf-mirror":
            hosts.append("https://hf-mirror.com")
        elif k == "hf":
            hosts.append("https://huggingface.co")
    return [h for h in hosts if h] or ["https://huggingface.co"]


def _source_urls(entry, filename: Optional[str] = None) -> list[str]:
    """目录项 → 各镜像 resolve URL。

    filename 为空时用主文件；传值可获取附属文件（mmproj）的 URL。
    另附经典 github raw 兜底，仅对 whisper.cpp 仓库的非 VAD 主文件有效。
    """
    name = filename or entry.filename
    urls = [entry.resolve_sidecar_url(h, name) for h in _mirror_hosts()]
    is_primary_whisper = (name == entry.filename and not entry.vad
                          and "whisper.cpp" in entry.repo)
    if is_primary_whisper:
        urls.append(f"https://github.com/ggerganov/whisper.cpp/raw/main/models/{name}")
    return urls


def _head_first(sources):
    """对源逐个 HEAD，返回首个成功的 (etag, length)；全失败返回 ("", 0)。"""
    for u in sources:
        try:
            m = dl.head_meta(u, timeout=10)
            return m["etag"], m["length"]
        except dl.DownloadError:
            continue
    return "", 0


def _localize(d: dict) -> dict:
    """把目录条目里给界面看的文案按当前语言翻译（就地改并入参字典）。

    只处理 use / note / languages 三个展示字段：其余字段是文件名、体积、
    引擎标识，不翻译。缺词条时 t() 回退简体原文。
    """
    for key in ("use", "note", "languages"):
        val = d.get(key)
        if isinstance(val, str) and val:
            d[key] = t(val)
    return d


class ModelService:
    """模型管理服务。进程内单例。"""

    def __init__(self) -> None:
        self._downloads: dict[str, DownloadTask] = {}
        self._cancel_tokens: dict[str, dict] = {}
        self._sched_started = False
        self._sched_lock = threading.Lock()
        self._last_check: dict = {}
        self._last_check_error: str = ""

    # ── 扫描 ────────────────────────────────────────────
    def _scan_dir(self, d: Path) -> list[ModelEntry]:
        if not d.is_dir():
            return []
        out: list[ModelEntry] = []
        for f in d.iterdir():
            if f.is_file() and f.suffix.lower() in _MODEL_SUFFIXES:
                try:
                    st = f.stat()
                    out.append(ModelEntry(name=f.name, path=str(f),
                                          size_bytes=st.st_size, mtime=st.st_mtime))
                except OSError:
                    continue
        return out

    def scan(self) -> list[ModelEntry]:
        """只扫应用自己的 models 目录，外部目录一律不认。"""
        entries = self._scan_dir(paths.models_dir())
        entries.sort(key=lambda x: x.name)
        return entries

    # ── 迁移（F6）──────────────────────────────────────
    def migrate(self, source_dir: str, dest_dir: str, mode: str = "move") -> MigrationResult:
        mode = (mode or "move").lower()
        src, dst = Path(source_dir), Path(dest_dir)
        if mode == "register":
            return MigrationResult(False, mode,
                                   t("已停用「登记外部目录」：模型只允许存放在 {path}",
                                     path=paths.models_dir()))
        if not src.is_dir():
            return MigrationResult(False, mode, t("源目录不存在：{path}", path=src))
        if not paths.owns_path(dst):
            return MigrationResult(False, mode,
                                   t("目标目录必须位于 {root} 内：{path}",
                                     root=paths.app_root(), path=dst))
        try:
            dst.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            return MigrationResult(False, mode,
                                   t("无法创建目标目录 {path}：{error}", path=dst, error=e))
        moved: list[str] = []
        same_fs = (os.path.abspath(src.drive) == os.path.abspath(dst.drive)
                   if src.drive and dst.drive else True)
        try:
            for f in src.iterdir():
                if not (f.is_file() and f.suffix.lower() in _MODEL_SUFFIXES):
                    continue
                target = dst / f.name
                if mode == "copy":
                    shutil.copy2(f, target)
                elif same_fs:
                    os.replace(f, target)
                else:
                    shutil.copy2(f, target)
                    f.unlink()
                moved.append(str(target))
        except OSError as e:
            return MigrationResult(False, mode, t("迁移中断：{error}", error=e),
                                   moved=moved)
        self.register_extra_dir(str(dst))
        self.build_manifest()
        done = (t("已复制 {count} 个模型到 {path}", count=len(moved), path=dst)
                if mode == "copy"
                else t("已移动 {count} 个模型到 {path}", count=len(moved), path=dst))
        return MigrationResult(True, mode, done, moved=moved)

    def register_extra_dir(self, directory: str) -> None:
        """已停用：不再接受把外部目录登记为模型来源。"""
        _log.warning("忽略外部模型目录登记请求：%s（模型只允许存放在 %s）",
                     directory, paths.models_dir())

    # ── manifest ────────────────────────────────────────
    def _manifest_path(self) -> Path:
        return paths.models_dir() / "manifest.json"

    def _load_manifest(self) -> dict:
        try:
            return json.loads(self._manifest_path().read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save_manifest(self, manifest: dict) -> None:
        p = self._manifest_path()
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

    def _etags(self) -> dict:
        return self._load_manifest().get("etags", {})

    def _record_etag(self, filename: str, etag: str) -> None:
        m = self._load_manifest()
        m.setdefault("etags", {})[filename] = etag
        m["generated_at"] = time.time()
        self._save_manifest(m)

    def build_manifest(self) -> dict:
        entries = self.scan()
        old = self._load_manifest()
        manifest = {"generated_at": time.time(),
                    "etags": old.get("etags", {}),
                    "models": [e.as_dict() for e in entries]}
        self._save_manifest(manifest)
        return manifest

    # ── 快照 ────────────────────────────────────────────
    def snapshot(self) -> dict:
        entries = self.scan()
        return {"models_dir": str(paths.models_dir()),
                "extra_model_dirs": [],
                "count": len(entries),
                "models": [e.as_dict() for e in entries]}

    # ── F2 更新检查 ─────────────────────────────────────
    def check_updates(self) -> dict:
        installed = self.scan()
        etags = self._etags()
        names = {e.name for e in installed}
        sizes = {e.name: e.size_bytes for e in installed}
        updates, new_models = [], []
        for entry in CATALOG:
            if entry.filename not in names:
                if entry.recommend:
                    new_models.append(entry.as_dict())
                continue
            etag, length = _head_first(_source_urls(entry))
            if not length and not etag:
                raise dl.DownloadError(t("无法连接任意模型源，请检查网络或镜像配置"),
                                       network=True)
            local_etag = etags.get(entry.filename, "")
            changed = bool((etag and local_etag and etag != local_etag)
                           or (length and sizes.get(entry.filename, 0) != length))
            updates.append(UpdateInfo(filename=entry.filename,
                local_size=sizes.get(entry.filename, 0), remote_size=length,
                etag_local=local_etag, etag_remote=etag,
                has_update=changed,
                reason=t("远端版本不同") if changed else t("已是最新")).as_dict())
        get_config().set("update.last_check_at", time.time())
        self._last_check = {"checked_at": time.time(), "installed_count": len(names),
                            "updates": updates, "new_models": new_models,
                            "update_count": sum(1 for u in updates if u["has_update"]),
                            "new_model_count": len(new_models)}
        self._last_check_error = ""
        return self._last_check

    # ── F2 下载任务 ─────────────────────────────────────
    def start_download(self, key: str) -> dict:
        entry = catalog_by_key(key)
        if not entry:
            raise ValueError(t("未知模型：{key}", key=key))
        cur = self._downloads.get(key)
        if cur and cur.status in ("pending", "downloading", "verifying"):
            return cur.as_dict()
        dest = paths.models_dir() / entry.filename
        task = DownloadTask(key=key, filename=entry.filename, started_at=time.time())
        self._downloads[key] = task
        token = {"cancelled": False}
        self._cancel_tokens[key] = token
        threading.Thread(target=self._download_worker,
                         args=(entry, dest, task, token), daemon=True).start()
        return task.as_dict()

    def _download_worker(self, entry, dest: Path, task, token):
        """下载主文件与其附属文件（如 Qwen3-ASR 的 mmproj 音频投影器）。

        mmproj 缺失时模型无法识别音频，因此必须与主文件成套下载。
        进度按「已完成字节 + 当前文件进度」累加，UI 始终看到一条整体进度。
        """
        cfg = get_config()
        verify = bool(cfg.get("download.verify_sha256", True))
        keep = bool(cfg.get("update.keep_backup_on_replace", True))

        # 覆盖已有模型前必须卸载正在使用的会话。Windows 下模型文件被 mmap
        # 占用时 os.replace 会失败，用户会看到「更新失败」却不知为何。
        try:
            from app.infra.crispasr_client import crispasr_client

            _cr = crispasr_client()
            if entry.filename in _cr.loaded_models():
                _cr.close_all()
                _log.info("更新模型前已卸载占用中的会话：%s", entry.filename)
        except Exception as e:  # noqa: BLE001 卸载失败不应阻断下载
            _log.warning("卸载会话失败（继续尝试下载）：%s", e)

        jobs: list[tuple[str, Path]] = [(entry.filename, dest)]
        for name in entry.sidecars:
            jobs.append((name, paths.models_dir() / name))

        # 用目录里的预估总大小作为分母，避免每个文件重启分母造成进度回跳
        est_total = entry.total_mb() * 1024 * 1024
        done_total = 0

        for name, target in jobs:
            if token.get("cancelled"):
                task.status = "cancelled"
                return
            local_done = done_total
            task.filename = name if len(jobs) > 1 else entry.filename
            task.status = "downloading"
            task.total_bytes = est_total
            sources = _source_urls(entry, name)
            _etag, head_len = _head_first(sources)

            def on_progress(done, tot, speed, _base=local_done):
                task.done_bytes = _base + done
                task.speed_bps = speed

            try:
                res = dl.download_with_sources(
                    sources, target,
                    # ★ 不传 expect_sha256：hf-mirror 的 ETag 并非文件内容 sha256
                    #   （实测同文件两者不一致），拿它当哈希会导致每次下载都被判损坏。
                    #   完整性由 downloader 内部的「实际字节数 vs Content-Length」保证。
                    expect_sha256=None,
                    on_progress=on_progress,
                    cancel_flag=lambda: bool(token.get("cancelled")),
                    keep_backup=keep)
            except dl.DownloadError as e:
                task.status = "error"
                task.error = f"{name}：{e}"
                return
            if res["cancelled"]:
                task.status = "cancelled"
                return
            if _etag:
                self._record_etag(name, _etag)
            done_total = local_done + int(res["size"] or head_len or 0)

        task.status = "done"
        task.done_bytes = done_total
        task.total_bytes = max(done_total, est_total if not done_total else done_total)
        task.filename = entry.filename
        try:
            self.build_manifest()
        except Exception:
            pass

    def cancel_download(self, key: str) -> bool:
        token = self._cancel_tokens.get(key)
        if token is not None:
            token["cancelled"] = True
            return True
        return False

    def download_progress(self) -> list[dict]:
        return [t.as_dict() for t in self._downloads.values()]

    # ── F2 周期调度 ─────────────────────────────────────
    def start_scheduler(self) -> None:
        with self._sched_lock:
            if self._sched_started:
                return
            self._sched_started = True
        threading.Thread(target=self._scheduler_loop, daemon=True).start()

    def _overdue(self) -> bool:
        cfg = get_config()
        last = float(cfg.get("update.last_check_at", 0) or 0)
        return (time.time() - last) >= float(cfg.get("update.interval_days", 7) or 7) * 86400

    def _scheduler_loop(self) -> None:
        if get_config().get("update.check_on_startup", True) and self._overdue():
            time.sleep(30)  # 避开启动高峰
            self._safe_check()
        while True:
            time.sleep(_SCHED_POLL)
            self._overdue() and self._safe_check()

    def _safe_check(self) -> None:
        try:
            self.check_updates()
        except Exception as e:  # noqa: BLE001 调度线程绝不允许崩溃
            self._last_check_error = str(e)

    # ── 模型切换 / 设置 ─────────────────────────────────
    def has_model(self, filename: str) -> bool:
        """该文件名是否真的在 models 目录里。

        挡的是「配置被写成 __nope__ 这类占位串」的历史事故：这种值一旦落进
        settings.json，引擎每次启动都按它去找模型，必然报找不到，界面看起来
        就像引擎一直连不上。文件名里带路径分隔符或 .. 的一律不认。
        """
        name = str(filename or "").strip()
        if not name or name in (".", "..") or name != os.path.basename(name):
            return False
        try:
            return (paths.models_dir() / name).is_file()
        except OSError:
            return False

    def set_default_model(self, filename: str) -> None:
        """设置全局默认模型，并同步记录该引擎各自的默认模型。

        两个维度分开保存：切到千问之后，快速转写面板仍能显示 whisper 上次
        选定的模型，不会跟着变成千问模型。
        """
        # 对齐模型只补时间轴，VAD 只做静音切分，都不能当转写模型。
        # 前端已过滤，但配置可能被手改或历史数据残留，后端必须拦住。
        if self.is_aligner(filename) or self.is_vad(filename):
            raise ValueError(t("{name} 是对齐/静音检测模型，不能用于转写",
                               name=filename))

        cfg = get_config()
        cfg.set("models.default_model", filename)
        engine = self.engine_of(filename)
        key = ("models.default_crispasr_model" if engine == "crispasr"
               else "models.default_whisper_model")
        cfg.set(key, filename)

    @staticmethod
    def engine_of(filename: str) -> str:
        """模型所属引擎（crispasr / whisper）。

        口径与下方自动启停逻辑共用一份实现，避免两处各写一套判定后跑偏。
        """
        from app.services.engine_service import engine_of_model

        return engine_of_model(filename)

    def default_model(self) -> str:
        return str(get_config().get("models.default_model", "") or "")

    def is_vad(self, filename: str) -> bool:
        """该文件名是否为 VAD 语音活动检测模型（不能当主转写模型）。"""
        from app.core.model_catalog import catalog_by_filename
        entry = catalog_by_filename(filename)
        return bool(entry and entry.vad)

    def is_aligner(self, filename: str) -> bool:
        """该文件名是否为强制对齐模型（只补时间轴，不能当转写模型）。"""
        from app.core.model_catalog import catalog_by_filename
        entry = catalog_by_filename(filename)
        return bool(entry and entry.aligner)

    def update_settings(self, patch: dict) -> None:
        get_config().update(patch)

    def update_status(self) -> dict:
        cfg = get_config()
        entries = self.scan()
        installed_names = {e.name for e in entries}

        # 上次检查得到的「有新版本」名单，用于决定按钮显示「更新」还是仅「删除」
        upd = {u.get("filename"): u for u in (self._last_check.get("updates") or [])}

        available: list[dict] = []
        # 本地是否已有强制对齐模型：决定千问能否产出字幕级时间轴
        aligner_ready = False
        for n in installed_names:
            _e = catalog_by_filename(n)
            if (_e is not None and _e.aligner) or "forced-aligner" in n:
                aligner_ready = True
                break

        for e in CATALOG:
            if e.bundled:
                continue          # 必备项（VAD）不对用户展示，由 ensure_bundled 自动补齐
            d = _localize(e.as_dict())
            d["installed"] = e.filename in installed_names
            d["has_update"] = bool(upd.get(e.filename, {}).get("has_update"))
            # 字幕适配性：SRT/VTT 需要分段级时间轴
            if e.aligner:
                d["srt"], d["srt_label"] = True, t("字幕工具")
            elif e.engine == "whisper":
                # whisper 自带分段与词级时间戳，直接可用
                d["srt"], d["srt_label"] = True, t("适合字幕")
            elif e.engine == "crispasr":
                # 千问原生只有约 30 秒 chunk，要靠对齐模型细化
                d["srt"] = aligner_ready
                d["srt_label"] = t("字幕就绪") if aligner_ready else t("需对齐模型")
            else:
                d["srt"], d["srt_label"] = False, t("不适合字幕")
            available.append(d)

        # 本地存在、但下载目录里没有登记的模型（自训练权重、手动放进 models 目录的文件）
        # 也要列出来：否则页面上只能看到目录里固定那几项，手上的模型无处可见，
        # 更没法切为默认。这类条目没有远端仓库，key 用 local: 前缀区分。
        listed = {e.filename for e in CATALOG}
        for e in entries:
            if e.name in listed:
                continue
            eng = self.engine_of(e.name)
            size_mb = int(round(e.size_bytes / (1024 * 1024)))
            is_aligner = "forced-aligner" in e.name
            d = {
                "key": f"local:{e.name}",
                "filename": e.name,
                "repo": "",
                "quantization": "",
                "use": t("本地模型"),
                "approx_mb": size_mb,
                "recommend": False,
                "vad": False,
                "engine": eng,
                "engine_label": ENGINES.get(eng, eng),
                "sidecars": [],
                "sidecar_mb": 0,
                "total_mb": size_mb,
                "languages": "",
                "note": t("来自本机模型目录，不在下载清单中。"),
                "bundled": False,
                "aligner": is_aligner,
                "installed": True,
                "has_update": False,
            }
            if is_aligner:
                d["srt"], d["srt_label"] = True, t("字幕工具")
            elif eng == "crispasr":
                d["srt"] = aligner_ready
                d["srt_label"] = t("字幕就绪") if aligner_ready else t("需对齐模型")
            else:
                d["srt"], d["srt_label"] = True, t("适合字幕")
            available.append(d)

        # 已下载的排在前面；同组内按体积从大到小（精度优先的直觉）
        available.sort(key=lambda x: (not x["installed"], -int(x.get("total_mb", 0))))

        # 已安装列表同样隐藏必备项，避免用户误删
        bundled_names = {e.filename for e in CATALOG if e.bundled}
        visible_installed = [e for e in entries if e.name not in bundled_names]

        # 已装条目补上类型标记：对齐模型不能设为转写模型，前端据此隐藏按钮
        installed_out: list[dict] = []
        for e in sorted(visible_installed, key=lambda x: x.name):
            d = _localize(e.as_dict())
            cat = catalog_by_filename(e.name)
            # 走统一口径：目录里没有的自训练模型（如 *.gguf）也要判出 crispasr，
            # 否则前端按空 engine 兜底、后端按 catalog 猜，两处会出现分歧
            eng = self.engine_of(e.name)
            d["engine"] = eng
            d["engine_label"] = ENGINES.get(eng, eng)
            d["aligner"] = bool(cat and cat.aligner)
            d["vad"] = bool(cat and cat.vad)
            installed_out.append(d)

        return {"auto_check": cfg.get("update.auto_check", True),
                "auto_download": cfg.get("update.auto_download", False),
                "interval_days": cfg.get("update.interval_days", 7),
                "keep_backup_on_replace": cfg.get("update.keep_backup_on_replace", True),
                "check_on_startup": cfg.get("update.check_on_startup", True),
                "last_check": self._last_check,
                "last_check_error": self._last_check_error,
                "downloads": [t.as_dict() for t in self._downloads.values()],
                "available": available,
                # ★ 必须返回默认模型，否则前端无从判断哪一个该显示「默认」徽章，
                #   会把所有条目都渲染成「设为默认」
                "default_model": self.default_model(),
                # 必须用 as_dict()：早前误传了 sorted(e.name ...) 的字符串列表，
                # 导致前端读 m.name/m.size_mb 全为空、大小显示 NaN MB
                "installed": installed_out}

    # ── 必备模型自动补齐 ─────────────────────────────────
    def ensure_bundled(self) -> dict:
        """确保 bundled=True 的模型存在（当前只有 VAD），缺失则自动下载。

        这类模型是功能前提（没有 VAD 就没有静音切分），不该让用户自己去点下载。
        打包成安装包时会随包内置，因此多数情况下这里只做一次存在性检查。
        """
        from app.infra import downloader as _dl
        from app.infra import paths as _paths

        report = {"checked": [], "missing": [], "downloaded": [], "errors": []}

        # 打包首次运行：把随包内置的模型复制到可写 models 目录。
        # 内置模型在 _internal/models（只读），不复制会被判定为缺失并触发下载。
        synced = _paths.sync_bundled_models()
        if synced:
            report["downloaded"].extend(synced)   # 复用该字段展示"已就位"

        installed = {e.name for e in self.scan()}
        for entry in CATALOG:
            if not entry.bundled:
                continue
            report["checked"].append(entry.filename)
            if entry.filename in installed:
                continue
            report["missing"].append(entry.filename)
            try:
                dest = paths.models_dir() / entry.filename
                sources = _source_urls(entry)
                _dl.download_with_sources(sources, dest, expect_sha256=None,
                                          keep_backup=False)
                report["downloaded"].append(entry.filename)
            except Exception as e:  # noqa: BLE001 必备项下载失败不能阻塞启动
                report["errors"].append(f"{entry.filename}: {e}")
        if report["downloaded"]:
            try:
                self.build_manifest()
            except Exception:  # noqa: BLE001
                pass
        return report

    # ── 删除已装模型 ─────────────────────────────────────
    def delete_model(self, filename: str) -> dict:
        """删除一个已安装的模型文件（含其 .bak 备份）。

        安全约束：只允许删除模型目录下、文件名无路径分隔符的文件，
        防止经 API 传入 `../` 之类的穿越路径。
        """
        import os as _os

        name = _os.path.basename(str(filename or "").strip())
        if not name or name in (".", ".."):
            return {"ok": False, "message": t("非法文件名")}
        if _os.path.sep in filename or "/" in filename:
            return {"ok": False, "message": t("不允许带路径的文件名")}

        target = paths.models_dir() / name
        if not target.is_file():
            # 可能在额外目录里
            found = None
            for e in self.scan():
                if e.name == name:
                    found = e
                    break
            if not found:
                return {"ok": False, "message": t("未找到模型：{name}", name=name)}
            target = Path(found.path)

        # 若该模型是当前默认模型，删前提示（仍允许删除，由用户后续重设）
        was_default = (self.default_model() == name)

        # CrispASR 的 Session 可能 mmap 着该文件，先释放，否则 Windows 删不掉
        try:
            from app.infra.crispasr_client import crispasr_client
            crispasr_client().close_all()
        except Exception:  # noqa: BLE001
            pass

        # 正在下载的任务先取消
        token = self._cancel_tokens.get(name)
        if token:
            token["cancelled"] = True

        removed = []
        for p in (target, Path(str(target) + ".bak")):
            if p.is_file():
                try:
                    p.unlink()
                    removed.append(p.name)
                except OSError as e:
                    return {"ok": False, "message": t("删除失败：{error}", error=e)}

        try:
            self.build_manifest()
        except Exception:  # noqa: BLE001
            pass

        msg = t("已删除 {name}", name=name)
        if was_default:
            msg += t("（它原是默认模型，请重新选择默认模型）")
        return {"ok": True, "message": msg, "removed": removed}


# 进程内单例
_shared: Optional["ModelService"] = None


def get_model_service() -> "ModelService":
    global _shared
    if _shared is None:
        _shared = ModelService()
    return _shared
