"""环境检查用例（services 层）——UI 与系统依赖之间的唯一接口。

对外只暴露两个动词方法：
- check(deep=False) -> EnvReport：组装 13 项检查，返回纯数据报告
- fix(action, **kw) -> (成功?, 说明)：执行某项的修复动作

UI 层**绝不**直接 import infra / subprocess / socket——它通过本服务拿到 EnvReport
（纯字典/列表），再自行渲染表格。所有进程探测、端口试探、网络请求都收敛在这里。

★ 分层铁律：本文件可以 import app.infra（paths/config_store/process_supervisor），
  但 app/ui 只能调 check()/fix()，不能碰这些细节。
★ 可测试性：构造器接受 cfg / sup 注入；离线单测用 FakeSupervisor 替身，
  不依赖真实 ffmpeg / 引擎 / 网络。
"""

from __future__ import annotations

import hashlib
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Optional

from app.core.envtypes import CheckItem, CheckLevel, EnvReport, make_report
from app.i18n import t
from app.infra import paths
from app.infra import process_supervisor as psup
from app.infra.config_store import ConfigStore, get_config

__all__ = ["EnvService", "get_env_service"]

# 镜像源名 -> 探测 URL（HEAD 计时）
_MIRROR_URLS = {
    "hf-mirror": "https://hf-mirror.com",
    "hf": "https://huggingface.co",
    "github": "https://github.com",
}
# Vulkan 设备清单解析（来自 whisper-server --help 的 stderr 首段）
_VK_RE = re.compile(r"ggml_vulkan:\s*(\d+)\s*=\s*([^|]+?)\s*(\|.*)?$")


class EnvService:
    def __init__(self, cfg: Optional[ConfigStore] = None,
                 sup: Optional[psup.ProcessSupervisor] = None) -> None:
        self._cfg = cfg or get_config()
        self._sup = sup or psup.supervisor()

    # ── 主入口 ──────────────────────────────────────────
    def check(self, deep: bool = False) -> EnvReport:
        items = [
            self._chk_python(),
            self._chk_ff("ffmpeg", "ffmpeg", paths.ffmpeg_bin),
            self._chk_ff("ffprobe", "ffprobe", paths.ffprobe_bin),
            self._chk_engine(),
            self._chk_vulkan(),
            self._chk_cpu(),
            self._chk_cuda(),
            self._chk_model("model.primary", t("主模型"),
                            "models.default_model", deep),
            self._chk_model("model.vad", t("VAD 模型"),
                            "models.vad_model", deep),
            self._chk_disk(),
            self._chk_network(),
            self._chk_loopback(),
        ]
        return make_report(items)

    def fix(self, action: str, **kw) -> tuple[bool, str]:
        if action == "clean_cache":
            try:
                d = paths.cache_dir()
                if d.exists():
                    shutil.rmtree(d, ignore_errors=True)
                d.mkdir(parents=True, exist_ok=True)
                return True, t("已清理缓存目录")
            except Exception as e:  # noqa: BLE001
                return False, t("清理失败：{err}", err=e)

        if action == "kill_port":
            port = int(kw.get("port") or self._cfg.get("server.batch_port", 8080))
            return self._fix_kill_port(port)

        if action == "switch_mirror":
            return self._fix_switch_mirror()

        # 需专用页面 / 外部操作的修复：明确指引，不假装成功
        guide = {
            "download_ffmpeg": t("请将 ffmpeg.exe / ffprobe.exe 放入 third_party/ffmpeg/bin/ 或加入系统 PATH。"),
            "reinstall_runtime": t("请重新解压 Whisper 运行时到 runtimes/ 目录（vulkan、cpu 子目录）。"),
            "update_gpu_driver": t("请更新显卡驱动（AMD / Intel / NVIDIA 官网），确保 Vulkan 运行时可用。"),
            "download_model": t("请到「模型管理」页下载缺失模型，或手动放置到应用内的 models 目录。"),
            "enable_loopback_guide": t("在 Windows 声音设置 → 录制中右键启用「立体声混音」（Stereo Mix）。"),
        }
        return False, guide.get(action, t("未知修复动作：{action}", action=action))

    # ── 检查项实现 ──────────────────────────────────────
    def _run(self, exe, *args, timeout: int = 20) -> tuple[int, str]:
        """跑一个外部命令，返回 (退出码, 合并输出)。异常归一为错误码。"""
        try:
            r = subprocess.run([str(exe), *args], capture_output=True, text=True,
                               timeout=timeout)
            return r.returncode, (r.stdout or "") + (r.stderr or "")
        except FileNotFoundError:
            return 127, ""
        except subprocess.TimeoutExpired:
            return 124, ""
        except Exception as e:  # noqa: BLE001
            return 1, str(e)

    def _resolve_engine(self) -> Optional[Path]:
        """解析当前首选后端对应的引擎路径；解析失败（两类引擎都缺失）返回 None。"""
        try:
            engine, _ = self._sup.resolve_engine(
                self._cfg.get("hardware.preferred_backend", "vulkan"))
            return engine
        except Exception:  # noqa: BLE001
            return None

    def _chk_python(self) -> CheckItem:
        ver = ".".join(str(x) for x in sys.version_info[:3])
        bits = "64-bit" if sys.maxsize > 2 ** 32 else "32-bit"
        embedded = (sys.prefix != sys.base_prefix) or getattr(sys, "frozen", False)
        summary = f"Python {ver} ({bits})"
        detail = summary + (t(" · 嵌入式运行时") if embedded
                            else t(" · 标准解释器"))
        return CheckItem("runtime.python", t("Python 运行时"), CheckLevel.OK,
                         summary, detail)

    def _chk_ff(self, key: str, label: str, get_path) -> CheckItem:
        p = get_path()
        if not p.exists():
            return CheckItem(key, label, CheckLevel.FAIL, t("未找到可执行文件"),
                             t("期望位置：{p}", p=p),
                             fix_action="download_ffmpeg",
                             fix_label=t("下载内置 ffmpeg"))
        rc, blob = self._run(p, "-version", timeout=15)
        if rc != 0:
            return CheckItem(key, label, CheckLevel.WARN, t("可执行但版本探测失败"),
                             t("路径：{p}，退出码 {rc}", p=p, rc=rc),
                             fix_action="download_ffmpeg",
                             fix_label=t("重装 ffmpeg"))
        first = blob.splitlines()[0] if blob else ""
        return CheckItem(key, label, CheckLevel.OK,
                        first.strip() or t("已安装"),
                        t("路径：{p}", p=p))

    def _chk_engine(self) -> CheckItem:
        engine = self._resolve_engine()
        if engine is None or not engine.exists():
            return CheckItem("engine.binary", t("转写引擎"), CheckLevel.FAIL,
                             t("引擎可执行文件缺失"),
                             t("期望位置：{p}", p=engine or paths.vulkan_engine()),
                             fix_action="reinstall_runtime",
                             fix_label=t("重新安装运行时"))
        rc, _ = self._run(engine, "--help", timeout=25)
        if rc != 0:
            return CheckItem("engine.binary", t("转写引擎"), CheckLevel.WARN,
                             t("引擎存在但 --help 异常"),
                             t("退出码 {rc}", rc=rc),
                             fix_action="reinstall_runtime",
                             fix_label=t("重新安装运行时"))
        backend = self._cfg.get("hardware.preferred_backend", "vulkan")
        return CheckItem("engine.binary", t("转写引擎"), CheckLevel.OK,
                         t("就绪（{backend} 后端）", backend=backend),
                         t("路径：{p}", p=engine))

    def _probe_vulkan(self, engine: Path) -> list[str]:
        _, blob = self._run(engine, "--help", timeout=25)
        names: list[str] = []
        for line in blob.splitlines():
            m = _VK_RE.match(line.strip())
            if m:
                names.append(m.group(2).strip())
        return names

    def _chk_vulkan(self) -> CheckItem:
        engine = self._resolve_engine()
        if engine is None or not engine.exists():
            return CheckItem("backend.vulkan", t("Vulkan 后端"), CheckLevel.WARN,
                             t("引擎缺失，无法探测 Vulkan"), "",
                             fix_action="reinstall_runtime",
                             fix_label=t("重新安装运行时"))
        names = self._probe_vulkan(engine)
        if names:
            return CheckItem("backend.vulkan", t("Vulkan 后端"), CheckLevel.OK,
                             t("可用：{n} 块 GPU", n=len(names)),
                             "；".join(names))
        return CheckItem("backend.vulkan", t("Vulkan 后端"), CheckLevel.WARN,
                         t("未检测到 Vulkan 设备（将回退 CPU）"),
                         t("独显/核显请检查驱动"),
                         fix_action="update_gpu_driver",
                         fix_label=t("查看驱动指引"))

    def _chk_cpu(self) -> CheckItem:
        cand = paths.runtimes_dir() / "cpu" / "ggml-cpu.dll"
        if not cand.exists():
            eng = self._resolve_engine()
            base = (eng or paths.cpu_engine()).parent
            cand = base / "ggml-cpu.dll"
        if cand.exists():
            return CheckItem("backend.cpu", t("CPU 后端"), CheckLevel.OK,
                             t("CPU 回退可用"), f"{cand}")
        return CheckItem("backend.cpu", t("CPU 后端"), CheckLevel.WARN,
                         t("未找到 ggml-cpu.dll（纯 CPU 推理将失败）"),
                         t("请重新安装运行时"),
                         fix_action="reinstall_runtime",
                         fix_label=t("重新安装运行时"))

    def _chk_cuda(self) -> CheckItem:
        d = paths.runtimes_dir() / "cuda"
        if d.exists():
            return CheckItem("backend.cuda", t("CUDA 后端（可选）"), CheckLevel.OK,
                             t("CUDA 运行时已就绪"), f"{d}")
        return CheckItem("backend.cuda", t("CUDA 后端（可选）"), CheckLevel.INFO,
                         t("未安装 CUDA 运行时（可选，不影响 Vulkan/CPU）"),
                         t("需要 NVIDIA 显卡时再安装"))

    def _chk_model(self, key: str, label: str, cfg_key: str, deep: bool) -> CheckItem:
        name = self._cfg.get(cfg_key, "")
        if not name:
            return CheckItem(key, label, CheckLevel.FAIL, t("未配置模型"),
                             t("配置项 {key} 为空", key=cfg_key),
                             fix_action="download_model",
                             fix_label=t("下载模型"))
        try:
            p = self._sup.resolve_model(name)
        except Exception as e:  # noqa: BLE001
            if isinstance(e, psup.ModelNotFound):
                return CheckItem(key, label, CheckLevel.FAIL,
                                 t("模型缺失：{name}", name=name),
                                 t("未在应用内的 models 目录中找到"),
                                 fix_action="download_model",
                                 fix_label=t("下载模型"))
            return CheckItem(key, label, CheckLevel.WARN,
                                 t("解析失败：{name}", name=name), str(e))
        size = p.stat().st_size
        sz = f"{size/1e9:.2f} GB" if size >= 1e9 else f"{size/1e6:.1f} MB"
        detail = f"{p} · {sz}"
        if deep:
            h = hashlib.sha256()
            with open(p, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            detail += f" · sha256={h.hexdigest()[:16]}…"
        return CheckItem(key, label, CheckLevel.OK,
                    t("已安装：{name}", name=name), detail)

    def _chk_disk(self) -> CheckItem:
        d = paths.data_dir()
        try:
            du = shutil.disk_usage(str(d))
        except Exception as e:  # noqa: BLE001
            return CheckItem("disk.space", t("磁盘空间"), CheckLevel.WARN,
                             t("无法读取磁盘信息"), str(e))
        free = du.free / 1e9
        total = du.total / 1e9
        if free < 1:
            lvl = CheckLevel.FAIL
        elif free < 5:
            lvl = CheckLevel.WARN
        else:
            lvl = CheckLevel.OK
        item = CheckItem("disk.space", t("磁盘空间"), lvl,
                         t("可用 {free} GB", free=f"{free:.1f}"),
                         t("{d} · 共 {total} GB", d=d, total=f"{total:.0f}"))
        if lvl != CheckLevel.OK:
            item.fix_action = "clean_cache"
            item.fix_label = t("清理缓存")
        return item

    def _port_in_use(self, port: int) -> bool:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.4)
        try:
            s.connect(("127.0.0.1", port))
            return True
        except (ConnectionRefusedError, OSError):
            return False
        finally:
            s.close()

    def _chk_ports(self) -> CheckItem:
        """端口占用自检。

        注意：不参与 check() 报告。界面一打开就必然占用 7860，这项恒为警告，
        对用户没有诊断价值（属自证占用），故从环境检查列表中移除；
        保留实现供内部排障或后续「端口冲突」专项排查直接调用。
        """
        ports = {
            int(self._cfg.get("server.batch_port", 8080)): t("转写引擎(8080)"),
            int(self._cfg.get("server.realtime_port", 8081)): t("实时引擎(8081)"),
            int(self._cfg.get("server.ui_port", 7860)): t("界面(7860)"),
        }
        parts: list[str] = []
        worst = CheckLevel.OK
        for port, name in ports.items():
            if self._port_in_use(port):
                if port in (8080, 8081) and self._sup.is_running():
                    st, lvl = t("本应用引擎占用"), CheckLevel.INFO
                elif port == 7860:
                    st, lvl = t("界面端口被占用"), CheckLevel.WARN
                else:
                    st, lvl = t("被未知进程占用"), CheckLevel.WARN
                parts.append(t("{name}: 占用({st})", name=name, st=st))
                worst = max(worst, lvl, key=int)
            else:
                parts.append(t("{name}: 空闲可用", name=name))
        return CheckItem("port.services", t("服务端口"), worst,
                         t("全部空闲") if worst == CheckLevel.OK
                         else t("存在占用"),
                         "；".join(parts),
                         fix_action=("kill_port" if worst >= CheckLevel.WARN else None),
                         fix_label=(t("释放端口") if worst >= CheckLevel.WARN else None))

    def _chk_network(self) -> CheckItem:
        sources = self._cfg.get("update.sources", []) or []
        results: list[str] = []
        best: Optional[tuple[float, str]] = None
        for s in sources:
            url = _MIRROR_URLS.get(s) or s
            t0 = time.time()
            try:
                req = urllib.request.Request(
                    url, method="HEAD",
                    headers={"User-Agent": "WhisperEnvProbe/1.0"})
                with urllib.request.urlopen(req, timeout=3) as _:
                    dt = time.time() - t0
                    results.append(t("{src}: 可达 {ms}ms", src=s, ms=f"{dt*1000:.0f}"))
                    if best is None or dt < best[0]:
                        best = (dt, s)
            except Exception:  # noqa: BLE001
                results.append(t("{src}: 不可达", src=s))
        if best is None:
            lvl, summary = CheckLevel.WARN, t("无法连接任何镜像站")
        else:
            lvl, summary = CheckLevel.OK, t("镜像可达（{src} {ms}ms）",
                                            src=best[1],
                                            ms=f"{best[0]*1000:.0f}")
        return CheckItem("network.mirror", t("镜像站网络"), lvl, summary,
                         "；".join(results) or t("无配置源"),
                         fix_action=("switch_mirror" if lvl != CheckLevel.OK else None),
                         fix_label=(t("切换镜像源") if lvl != CheckLevel.OK else None))

    def _chk_loopback(self) -> CheckItem:
        ff = paths.ffmpeg_bin()
        if not ff.exists():
            return CheckItem("audio.loopback", t("回环录音设备"), CheckLevel.INFO,
                             t("未安装 ffmpeg，无法枚举音频设备"),
                             t("实时转写需在系统声音设置启用「立体声混音」"))
        _, blob = self._run(ff, "-list_devices", "true", "-f", "dshow",
                            "-i", "dummy", timeout=12)
        txt = (blob or "").lower()
        found = any(k in txt for k in
                    ("立体声混音", "stereo mix", "loopback", "virtual"))
        if found:
            return CheckItem("audio.loopback", t("回环录音设备"), CheckLevel.OK,
                             t("检测到回环/立体声混音设备"),
                             t("可用于实时转写（后续功能）"))
        return CheckItem("audio.loopback", t("回环录音设备"), CheckLevel.INFO,
                         t("未检测到回环设备（实时转写需启用）"),
                         t("在系统声音设置 → 录制中启用「立体声混音」"),
                         fix_action="enable_loopback_guide",
                         fix_label=t("查看启用指引"))

    # ── 修复动作实现 ────────────────────────────────────
    def _fix_kill_port(self, port: int) -> tuple[bool, str]:
        try:
            out = subprocess.run(
                ["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True,
                timeout=10, encoding="utf-8", errors="ignore").stdout
            pid = None
            for line in out.splitlines():
                if f":{port} " in line and "LISTENING" in line:
                    pid = line.split()[-1]
                    break
            if not pid:
                return False, t("端口 {port} 未找到监听进程", port=port)
            r = subprocess.run(["taskkill", "/PID", pid, "/F", "/T"],
                               capture_output=True, text=True, timeout=10)
            if r.returncode == 0:
                return True, t("已结束占用端口 {port} 的进程 (PID {pid})",
                           port=port, pid=pid)
            return False, t("taskkill 失败：{err}", err=r.stderr.strip())
        except Exception as e:  # noqa: BLE001
            return False, t("释放端口失败：{err}", err=e)

    def _fix_switch_mirror(self) -> tuple[bool, str]:
        srcs = list(self._cfg.get("update.sources", []) or [])
        if not srcs:
            return False, t("未配置镜像源")
        srcs = srcs[1:] + [srcs[0]]  # 轮换顺序
        self._cfg.set("update.sources", srcs)
        return True, t("已切换镜像源顺序：{srcs}", srcs=srcs)


# 进程内单例：UI 与后台线程共用同一份环境视图
_shared: Optional[EnvService] = None


def get_env_service() -> EnvService:
    global _shared
    if _shared is None:
        _shared = EnvService()
    return _shared
