"""程序自身的更新检测（与模型更新是两件事）。

`model_service.check_updates()` 管 ggml 权重，这里管程序安装包本身：读本仓库
GitHub Releases 的最新一条，与 `app.__version__` 比对，有新版就交给界面弹窗。

三条边界：
- 来源固定为本仓库（`app_update.repo`，默认本仓库），不接受任何外部传入 URL。
  这不是通用下载器，避免被当成任意文件落地通道。
- 下载只落到 `data/updates/`，先写 `.part` 再改名，并校验字节数与资产声明一致。
  半截文件不会被当成安装包。
- 安装只调起安装向导（Inno Setup），**不静默替换**。顺序反过来：先把本进程
  退干净，再由独立的 cmd 延时拉起安装向导。旧做法是拉着安装器等 Restart
  Manager 关自己，实测卡在「正在释放文件」0%：主进程还在收尾，引擎进程池与
  WebView2 子进程继续占着 exe 与 `_internal` 里的 dll。开发态（非打包）只
  回报路径，由人手动运行。

检查结果有内存缓存与磁盘缓存两层（默认 6 小时）：GitHub 未认证 API 每小时
只有 60 次，界面每次启动都打一遍会撞限流。
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

import requests

from app import __version__
from app.i18n import t
from app.infra import paths
from app.infra.config_store import get_config

_log = logging.getLogger(__name__)

_GITHUB_API = "https://api.github.com/repos/{repo}/releases/latest"
DEFAULT_REPO = "banxiaqingchen-dev/ShengLuoChengZi"
_CHUNK = 1 << 20
_CONNECT_TIMEOUT = 8
_READ_TIMEOUT = 60

# 关窗到进程真正退出实测 1~3 秒（停引擎、收 WebView2 子进程、释放 7860/8080），
# 留 5 秒再拉安装向导，避免它一上来就撞上被占用的文件。
_SETUP_DELAY_SEC = 5
_DETACHED_PROCESS = 0x00000008
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_SETUP_ARGS = "/CLOSEAPPLICATIONS /NORESTART"


def _launch_setup_later(path: Path, delay_sec: int = _SETUP_DELAY_SEC) -> None:
    """用一个脱离本进程的 cmd 延时拉起安装向导。

    不能直接把安装器挂在本进程下面：本进程马上要退出，收尾会牵连子进程，
    安装器还没释放完文件就断了。`DETACHED_PROCESS` 让 cmd 独立存活；
    `ping -n` 只用来占时间，不依赖控制台，静默窗口下也能用。
    """
    inner = 'ping -n %d 127.0.0.1 >nul & start "" "%s" %s' % (
        max(2, int(delay_sec)), path, _SETUP_ARGS)
    subprocess.Popen(["cmd.exe", "/c", inner],
                     creationflags=_DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP,
                     close_fds=True, cwd=str(path.parent))


def _schedule_self_quit() -> None:
    """等安装请求的响应写回界面之后退出本进程。

    关窗走正常退出路径，主线程会接着停 uvicorn、跑 `_shutdown_cleanup()`；
    拿不到窗口时由 `desktop.request_quit()` 自己跑一遍清理。最后 `os._exit`
    兜底，保证旧进程不会一直占着文件让安装器干等。
    """
    def _quit() -> None:
        time.sleep(0.8)  # 先让 /update/install 的响应回到界面
        try:
            from app import desktop
            closed = desktop.request_quit()
            _log.info("更新安装：请求退出桌面窗 -> %s", closed)
            if closed:
                time.sleep(_SETUP_DELAY_SEC + 4)
        except Exception:  # noqa: BLE001 退出路径一律不抛
            _log.exception("更新安装：请求退出失败，直接结束进程")
        _log.info("更新安装：结束进程，交棒给安装向导")
        os._exit(0)

    threading.Thread(target=_quit, name="quit-for-update").start()


def _ver_tuple(text: str) -> tuple[int, ...]:
    """把 "v3.6.8" / "3.6.8-beta" 一类字符串取成数字元组。取不到数字按 0。"""
    nums = re.findall(r"\d+", str(text or ""))
    return tuple(int(n) for n in nums[:4]) or (0,)


def is_newer(latest: str, current: str) -> bool:
    """latest 是否比 current 新。逐段比较，短的一段补 0。"""
    a, b = _ver_tuple(latest), _ver_tuple(current)
    n = max(len(a), len(b))
    a = a + (0,) * (n - len(a))
    b = b + (0,) * (n - len(b))
    return a > b


def _asset_size(asset: dict) -> int:
    try:
        return int(asset.get("size") or 0)
    except (TypeError, ValueError):
        return 0


def _pick_assets(assets: list) -> list:
    """挑出本次要下载的附件。

    分包发布是「引导 exe + 同名 -1.bin」，Inno 按文件名配对，缺 bin 装不起来；
    早期单文件 Release 只有 exe，没有 bin，退回只下 exe。
    """
    def _nm(a: dict) -> str:
        return str(a.get("name") or "")

    exes = [a for a in assets
            if _nm(a).lower().endswith(".exe") and "-single" not in _nm(a).lower()]
    if not exes:
        exes = [a for a in assets if _nm(a).lower().endswith(".exe")]
    if not exes:
        return []
    main = min(exes, key=_asset_size)  # 分包引导 exe 是所有 exe 里最小的
    want = (_nm(main)[:-4] + "-1.bin").lower()
    return [main] + [a for a in assets if _nm(a).lower() == want][:1]


def _parts_of(info: dict) -> list:
    """把 check 结果取成 [{name,size,url}]。老缓存里只有单文件字段时补一条。"""
    parts = info.get("parts")
    if isinstance(parts, list) and parts:
        return [p for p in parts if p.get("name") and p.get("url")]
    name = str(info.get("asset_name") or "")
    url = str(info.get("download_url") or "")
    if name and url:
        return [{"name": name, "size": int(info.get("asset_size") or 0), "url": url}]
    return []


class UpdateService:
    """更新检查、安装包下载与调起安装。进程内单例。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cache: Optional[dict] = None
        self._cache_at = 0.0
        self._dl: dict = {
            "status": "idle", "received": 0, "total": 0,
            "error": "", "path": "", "version": "",
        }
        self._dl_thread: Optional[threading.Thread] = None

    # ── 配置 ────────────────────────────────────────────
    def _cfg(self, key: str, default):
        try:
            return get_config().get(f"app_update.{key}", default)
        except Exception:  # noqa: BLE001 配置读不到就用默认值
            return default

    @property
    def repo(self) -> str:
        return str(self._cfg("repo", DEFAULT_REPO) or DEFAULT_REPO)

    @property
    def enabled(self) -> bool:
        return bool(self._cfg("enabled", True))

    @property
    def cache_hours(self) -> float:
        try:
            return float(self._cfg("cache_hours", 6) or 6)
        except (TypeError, ValueError):
            return 6.0

    def _proxies(self) -> Optional[dict]:
        """GitHub 直连在部分网络下会超时，代理只从配置读，不猜系统代理。"""
        raw = str(self._cfg("proxy", "") or "").strip()
        if not raw:
            return None
        return {"http": raw, "https": raw}

    def _ca_bundle(self) -> Optional[str]:
        """CA 包路径：certifi 与 Windows 系统根合并后的 pem。

        项目 venv 与打包态的 requests 都只用 certifi 的 cacert.pem，而本机链路
        要验过 GitHub 得靠 Windows ROOT 库：实测同一地址 requests 报
        CERTIFICATE_VERIFY_FAILED，`ssl.create_default_context()` 却是 200。
        首次调用时合并一次写进 data/ca_bundle.pem，之后直接复用。
        """
        custom = str(self._cfg("ca_bundle", "") or "").strip()
        if custom and Path(custom).is_file():
            return custom
        target = paths.data_dir() / "ca_bundle.pem"
        try:
            if target.is_file() and target.stat().st_size > 0:
                return str(target)
        except Exception:  # noqa: BLE001 读不到就当没缓存
            pass

        parts: list[str] = []
        try:
            import certifi

            parts.append(Path(certifi.where()).read_text(encoding="utf-8", errors="ignore"))
        except Exception as e:  # noqa: BLE001 没有 certifi 时只剩系统根
            _log.warning("读取 certifi 失败：%s", e)

        added = 0
        try:
            # 实测返回是 (DER 字节, 编码名, 信任标记) 三段
            for item in ssl.enum_certificates("ROOT") or []:
                der = item[0] if item and isinstance(item[0], (bytes, bytearray)) else None
                if not der:
                    continue
                b64 = base64.encodebytes(bytes(der)).decode("ascii").replace("\n", "")
                parts.append("-----BEGIN CERTIFICATE-----\n")
                parts.extend(b64[i:i + 64] + "\n" for i in range(0, len(b64), 64))
                parts.append("-----END CERTIFICATE-----\n")
                added += 1
        except Exception as e:  # noqa: BLE001 非 Windows 或枚举失败就退回默认
            _log.warning("枚举系统根证书失败：%s", e)
        if added == 0:
            # 没有系统根，合并没意义，交给 requests 默认行为
            return None
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("".join(parts), encoding="utf-8")
            _log.info("已合并 CA 包：%s（系统根 %d 张）", target, added)
            return str(target)
        except Exception as e:  # noqa: BLE001
            _log.warning("写 CA 包失败：%s", e)
            return None

    def _verify(self):
        """requests 的 verify 参数：有合并包就用它，否则用默认 True。"""
        bundle = self._ca_bundle()
        return bundle if bundle else True

    def _headers(self) -> dict:
        return {
            "Accept": "application/vnd.github+json",
            "User-Agent": f"Shengluo/{__version__}",
        }

    # ── 跳过版本与缓存的落盘 ────────────────────────────
    def _state_file(self) -> Path:
        return paths.data_dir() / "update_state.json"

    def _load_state(self) -> dict:
        try:
            raw = self._state_file().read_text(encoding="utf-8")
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001 状态文件坏了当作没有
            return {}

    def _save_state(self, state: dict) -> None:
        try:
            path = self._state_file()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as e:  # noqa: BLE001 落盘失败不影响本次判断
            _log.warning("写更新状态失败：%s", e)

    def skipped_version(self) -> str:
        return str(self._load_state().get("skipped_version") or "")

    def skip(self, version: str) -> dict:
        """用户点了「取消更新」。记下来，同一版本下次不再打扰。"""
        ver = str(version or "").strip()
        state = self._load_state()
        state["skipped_version"] = ver
        self._save_state(state)
        with self._lock:
            if self._cache:
                self._cache["has_update"] = False
                self._cache["suppressed"] = True
        return {"ok": True, "skipped_version": ver}

    # ── 检查 ────────────────────────────────────────────
    def check(self, force: bool = False) -> dict:
        """查最新版本。失败不抛异常，返回 ok=false 与原因，界面照常可用。"""
        if not self.enabled:
            return {"ok": False, "enabled": False, "current": __version__,
                    "latest": "", "has_update": False, "suppressed": False,
                    "notes": "", "html_url": "", "asset_name": "", "asset_size": 0,
                    "download_url": "", "published_at": "", "cached": False,
                    "error": ""}

        fresh = False
        with self._lock:
            if self._cache and not force:
                fresh = (time.time() - self._cache_at) < self.cache_hours * 3600
                if fresh:
                    out = dict(self._cache)
                    out["cached"] = True
                    return out

        data = self._fetch_latest()
        if data.get("ok"):
            with self._lock:
                self._cache = dict(data)
                self._cache_at = time.time()
            state = self._load_state()
            state["last_check_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            state["last_latest"] = data.get("latest", "")
            self._save_state(state)
        return data

    def _fetch_latest(self) -> dict:
        url = _GITHUB_API.format(repo=self.repo)
        base = {"ok": False, "enabled": True, "current": __version__, "latest": "",
                "has_update": False, "suppressed": False, "notes": "", "html_url": "",
                "asset_name": "", "asset_size": 0, "download_url": "",
                "published_at": "", "cached": False, "error": ""}
        try:
            resp = requests.get(url, headers=self._headers(),
                                timeout=_CONNECT_TIMEOUT, proxies=self._proxies(),
                                verify=self._verify())
        except requests.RequestException as e:
            base["error"] = t("连接 GitHub 失败：{p1}（如需代理，请在 config/settings.json "
                              "的 app_update.proxy 填写）", p1=e)
            return base
        if resp.status_code == 404:
            base["error"] = t("仓库 {p1} 没有找到 Release", p1=self.repo)
            return base
        if resp.status_code != 200:
            base["error"] = t("读取版本信息失败（HTTP {p1}）", p1=resp.status_code)
            return base
        try:
            payload = resp.json()
        except Exception as e:  # noqa: BLE001 返回体不是 JSON
            base["error"] = t("读取版本信息失败：{p1}", p1=e)
            return base

        tag = str(payload.get("tag_name") or payload.get("name") or "").strip()
        latest = tag.lstrip("vV") or tag
        notes = str(payload.get("body") or "")
        assets = list(payload.get("assets") or [])
        picked = _pick_assets(assets)
        if not picked:
            base["error"] = t("Release {p1} 里没有可用的安装包", p1=tag or latest)
            base["latest"] = latest
            return base

        parts = [{"name": str(a.get("name") or ""),
                  "size": _asset_size(a),
                  "url": str(a.get("browser_download_url") or "")}
                 for a in picked]
        total_size = sum(int(p["size"] or 0) for p in parts)

        newer = is_newer(latest, __version__)
        skipped = self.skipped_version()
        base.update({
            "ok": True,
            "latest": latest,
            "has_update": bool(newer and latest != skipped),
            "suppressed": bool(newer and latest == skipped),
            "notes": notes,
            "html_url": str(payload.get("html_url") or ""),
            "asset_name": parts[0]["name"],
            "asset_size": total_size,
            "download_url": parts[0]["url"],
            "parts": parts,
            "published_at": str(payload.get("published_at") or ""),
            "error": "",
        })
        _log.info("更新检查：当前 %s，最新 %s，has_update=%s",
                  __version__, latest, base["has_update"])
        return base

    # ── 下载 ────────────────────────────────────────────
    def _target_dir(self) -> Path:
        return paths.data_dir() / "updates"

    def progress(self) -> dict:
        with self._lock:
            return dict(self._dl)

    def start_download(self) -> dict:
        """起后台线程下安装包。重复点不会叠加线程。"""
        with self._lock:
            if self._dl["status"] == "running":
                return {"ok": True, "status": "running", **dict(self._dl)}
        info = self.check()
        if not info.get("ok"):
            return {"ok": False, "status": "failed",
                    "error": info.get("error") or t("没有可下载的更新")}
        if not info.get("has_update"):
            return {"ok": False, "status": "failed",
                    "error": t("当前已是最新版本")}
        parts = _parts_of(info)
        if not parts:
            return {"ok": False, "status": "failed",
                    "error": info.get("error") or t("没有可下载的更新")}
        target_dir = self._target_dir()
        if all(self._part_ready(target_dir, p) for p in parts):
            target = target_dir / parts[0]["name"]
            done_bytes = sum(int(p.get("size") or 0) for p in parts) or \
                target.stat().st_size
            with self._lock:
                self._dl.update(status="done", received=done_bytes,
                                total=done_bytes, error="",
                                path=str(target), version=info.get("latest", ""))
            return {"ok": True, "status": "done", **self.progress()}

        total_all = int(info.get("asset_size") or 0) or \
            sum(int(p.get("size") or 0) for p in parts)
        with self._lock:
            self._dl.update(status="running", received=0,
                            total=total_all, error="",
                            path="", version=info.get("latest", ""))
            thread = threading.Thread(target=self._download_worker, args=(dict(info),),
                                      daemon=True, name="app-update-download")
            self._dl_thread = thread
        thread.start()
        return {"ok": True, "status": "running", **self.progress()}

    @staticmethod
    def _part_ready(target_dir: Path, part: dict) -> bool:
        """这个附件是不是已经完整躺在下载目录里。"""
        path = target_dir / str(part.get("name") or "")
        want = int(part.get("size") or 0)
        if not path.is_file():
            return False
        size = path.stat().st_size
        return bool(size) and (not want or size == want)

    def _download_worker(self, info: dict) -> None:
        """按顺序把引导 exe 与 -1.bin 下到同一目录。Inno 靠文件名配对，两个都得在。"""
        parts = _parts_of(info)
        target_dir = self._target_dir()
        total_all = int(info.get("asset_size") or 0) or \
            sum(int(p.get("size") or 0) for p in parts)
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            with self._lock:
                self._dl["total"] = total_all
            done = 0
            for part in parts:
                done = self._fetch_part(part, target_dir, done, total_all)
            main = target_dir / str(parts[0]["name"])
            with self._lock:
                self._dl.update(status="done", received=done,
                                total=total_all or done, error="",
                                path=str(main), version=info.get("latest", ""))
            _log.info("安装包已下载：%s（%d 个文件，共 %d B）", main, len(parts), done)
        except Exception as e:  # noqa: BLE001 下载失败只在界面提示
            _log.warning("下载安装包失败：%s", e)
            with self._lock:
                self._dl.update(status="failed", error=t("下载失败：{p1}", p1=e))

    def _fetch_part(self, part: dict, target_dir: Path, base_bytes: int,
                    total_all: int) -> int:
        """下一个附件，返回累计已收字节。单文件下完才换名，中途失败不留半成品。"""
        name = str(part.get("name") or "")
        tmp = target_dir / (name + ".part")
        dest = target_dir / name
        try:
            with requests.get(str(part.get("url") or ""), stream=True,
                              headers={"User-Agent": f"Shengluo/{__version__}"},
                              timeout=(_CONNECT_TIMEOUT, _READ_TIMEOUT),
                              proxies=self._proxies(), verify=self._verify(),
                              allow_redirects=True) as resp:
                resp.raise_for_status()
                got = 0
                with tmp.open("wb") as fh:
                    for chunk in resp.iter_content(_CHUNK):
                        if not chunk:
                            continue
                        fh.write(chunk)
                        got += len(chunk)
                        with self._lock:
                            self._dl["received"] = base_bytes + got
                            if total_all:
                                self._dl["total"] = total_all
            expect = int(part.get("size") or 0)
            actual = tmp.stat().st_size
            if expect and actual != expect:
                raise RuntimeError(t("安装包大小不符：期望 {p1} B，实际 {p2} B",
                                     p1=expect, p2=actual))
            if dest.exists():
                dest.unlink()
            tmp.replace(dest)
            return base_bytes + actual
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:  # noqa: BLE001 清临时文件失败无所谓
                pass
            raise

    # ── 安装 ────────────────────────────────────────────
    def install(self) -> dict:
        """先排好延时拉起安装向导，再让本进程退出。

        旧做法是拉起安装器、自己继续跑，指望 `/CLOSEAPPLICATIONS` 通过 Restart
        Manager 把客户端关掉。实测卡死：安装器已经进到「正在释放文件」，进度停在
        0%，而主进程、引擎进程池、WebView2 子进程都还占着 exe 与 `_internal` 里的
        dll，安装器重试也过不去。现在反过来，本进程先退干净。
        """
        prog = self.progress()
        path = Path(prog.get("path") or "")
        if prog.get("status") != "done" or not path.is_file():
            return {"ok": False, "mode": "none",
                    "message": t("没有待安装的安装包，请先下载")}
        if not getattr(sys, "frozen", False):
            return {"ok": True, "mode": "manual", "path": str(path),
                    "message": t("已下载安装包。当前是源码运行，不自动安装，"
                                 "请手动运行：{p1}", p1=str(path))}
        try:
            _launch_setup_later(path)
        except Exception as e:  # noqa: BLE001
            _log.warning("调起安装包失败：%s", e)
            return {"ok": False, "mode": "failed", "path": str(path),
                    "message": t("调起安装包失败：{p1}", p1=e)}
        _log.info("已排入安装向导：%s（本进程即将退出）", path)
        _schedule_self_quit()
        return {"ok": True, "mode": "launched", "path": str(path),
                "message": t("正在关闭本程序，安装向导将在约 {p1} 秒后自动弹出",
                             p1=_SETUP_DELAY_SEC)}

    # ── 一次性取全量状态 ────────────────────────────────
    def state(self) -> dict:
        check = self.check()
        return {"current": __version__,
                "enabled": self.enabled,
                "repo": self.repo,
                "check": check,
                "download": self.progress()}


_shared: Optional[UpdateService] = None


def get_update_service() -> UpdateService:
    global _shared
    if _shared is None:
        _shared = UpdateService()
    return _shared