"""whisper-server 进程守护（infra 层）。

职责边界：
- 本模块是「引擎进程」的唯一出入口：启动 / 停止 / 探活 / 重启。
- 不含任何 UI 概念，不 import gradio；只对外暴露纯数据（bool / dict）。
- 所有路径经 paths 解析，所有可调参数经 config_store.get_config() 读取，
  不出现任何盘符字面量。

★ 硬性约束（踩过的坑，勿回退）：
1. **禁用 wmic**。本机安全策略已禁用 wmic，旧实现 stop_backend() 用
   `wmic process where name=...` 兜底查 PID，静默失败 → 旧进程杀不掉 →
   新进程因端口占用起不来，表现为"重启后仍跑旧代码"。
   这里一律改用 `tasklist /FI`（按镜像名）与 `netstat -ano`（按端口）解析 PID，
   两者都是 CMD 内建/系统自带，不受策略拦截。
2. 子进程一律 CREATE_NO_WINDOW，不再弹黑色控制台窗口；
   引擎 stdout/stderr 重定向到 logs_dir()/engine.log（可配 forward_engine_stderr）。
3. 探活用 socket 连端口，**不要**用 HTTP /health —— 部分 whisper-server 构建没有该路由。
"""

from __future__ import annotations

import os
import re
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from app.i18n import t
from app.infra import paths
from app.infra.config_store import get_config

__all__ = [
    "SupervisorError", "EngineNotFound", "ModelNotFound",
    "EngineSpec", "ProcessSupervisor", "supervisor",
]

# Windows: 不创建控制台窗口 / 独立进程组（便于整组结束）
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_NEW_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

_EXE_NAME = "whisper-server.exe"


class SupervisorError(RuntimeError):
    """进程守护通用错误。"""


class EngineNotFound(SupervisorError):
    """找不到 whisper-server 可执行文件。"""


class ModelNotFound(SupervisorError):
    """找不到模型文件。"""


@dataclass(frozen=True)
class EngineSpec:
    """一次启动所使用的全部实参（快照，便于日志与测试断言）。"""
    exe: Path
    model: Path
    host: str
    port: int
    threads: int
    backend: str          # "vulkan" | "cpu"
    language: str = "auto"

    def to_argv(self) -> list[str]:
        argv = [
            str(self.exe),
            "--host", self.host,
            "--port", str(self.port),
            "-m", str(self.model),
            "-t", str(self.threads),
            "-l", self.language,
        ]
        # 纯 CPU 后端：显式关闭 GPU，避免 whisper.cpp 仍尝试 Vulkan 初始化
        if self.backend == "cpu":
            argv.append("-ng")
        return argv


# ── 无副作用的小工具 ────────────────────────────────────
def _port_open(host: str, port: int, timeout: float = 0.35) -> bool:
    """socket 探活。可连通即认为引擎在线。"""
    s = socket.socket()
    s.settimeout(timeout)
    try:
        s.connect((host, port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _run(argv: list[str], timeout: float = 10.0) -> str:
    """静默执行外部命令，返回 stdout（失败返回空串，绝不抛出）。"""
    try:
        r = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout,
            creationflags=_NO_WINDOW, encoding="utf-8", errors="ignore",
        )
        return r.stdout or ""
    except Exception:
        return ""


def _pids_by_name(name: str = _EXE_NAME) -> list[int]:
    """按镜像名列 PID —— 替代已被禁用的 wmic。

    `tasklist /FO CSV /NH` 输出形如：
        "whisper-server.exe","12345","Console","1","1,234,567 K"
    """
    out = _run(["tasklist", "/FI", f"IMAGENAME eq {name}", "/FO", "CSV", "/NH"])
    pids: list[int] = []
    for line in out.splitlines():
        line = line.strip()
        if not line or not line.startswith('"'):
            continue
        cols = [c.strip('" ') for c in line.split('","')]
        if len(cols) >= 2 and cols[1].isdigit():
            pids.append(int(cols[1]))
    return pids


def _pids_by_port(port: int) -> list[int]:
    """按监听端口列 PID —— wmic 的第二条替代路径。

    `netstat -ano` 输出形如：
        TCP    127.0.0.1:8080    0.0.0.0:0    LISTENING    12345
    只取 LISTENING 行，避免把客户端连接的 PID 一起杀掉。
    """
    out = _run(["netstat", "-ano", "-p", "TCP"])
    suffix = f":{port}"
    pids: set[int] = set()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0].upper() != "TCP":
            continue
        if "LISTEN" not in parts[3].upper():
            continue
        if not parts[1].endswith(suffix):
            continue
        if parts[4].isdigit() and int(parts[4]) > 0:
            pids.add(int(parts[4]))
    return sorted(pids)


def _kill(pid: int) -> None:
    _run(["taskkill", "/PID", str(pid), "/F", "/T"], timeout=8)


def _pid_alive(pid: int) -> bool:
    out = _run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"])
    return str(pid) in out


# 引擎命令行里的模型参数：-m "D:\...\ggml-large-v3.bin" / -m D:\...\x.bin
_MODEL_ARG = re.compile(r'(?:^|\s)-m\s+(?:"([^"]+)"|(\S+))')


def _pid_command_line(pid: int) -> str:
    """取某个进程的完整命令行。

    只用于核对引擎实际加载的是哪个模型，取不到就返回空串，调用方按「未知」处理。
    wmic 在本机被策略禁用（见模块头注释），用 Get-CimInstance 走 WMI 的现代接口。
    """
    return _run([
        "powershell", "-NoProfile", "-NonInteractive", "-Command",
        f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}')"
        f".CommandLine",
    ], timeout=8.0).strip()


def _parse_model_arg(command_line: str) -> Path | None:
    m = _MODEL_ARG.search(command_line or "")
    if not m:
        return None
    raw = (m.group(1) or m.group(2) or "").strip()
    return Path(raw) if raw else None


def _same_file(a: Path | None, b: Path | None) -> bool:
    """两个模型路径是否指向同一文件（大小写、分隔符、相对写法都可能不同）。"""
    if not a or not b:
        return False
    try:
        return os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(
            os.path.abspath(str(b))
        )
    except OSError:
        return False


class ProcessSupervisor:
    """whisper-server 生命周期管理。线程安全性由调用方（service 层）保证串行化。"""

    def __init__(self, port: int | None = None) -> None:
        cfg = get_config()
        self._host: str = cfg.get("server.host", "127.0.0.1")
        self._port: int = int(port or cfg.get("server.batch_port", 8080))
        self._proc: subprocess.Popen | None = None
        self._spec: EngineSpec | None = None

    # ── 只读属性 ────────────────────────────────────────
    @property
    def host(self) -> str:
        return self._host

    @property
    def port(self) -> int:
        return self._port

    @property
    def spec(self) -> EngineSpec | None:
        return self._spec

    def pid_file(self) -> Path:
        """PID 落盘位置。放 data/ 下，随 data 目录整体可删。"""
        return paths.data_dir() / f"{_EXE_NAME}.pid"

    # ── 解析：引擎 / 模型 / 线程数 ──────────────────────
    def resolve_engine(self, backend: str | None = None) -> tuple[Path, str]:
        """按偏好挑引擎，缺失时按 cpu_fallback 回退。返回 (exe, 实际后端名)。

        ★ 显式指定具体后端时（backend 非 None）：若该后端引擎文件不存在，直接抛
        EngineNotFound —— 让上层（hardware_service 的降级链）捕获并回退到其它后端，
        而不是静默替成另一个后端导致「实际运行后端」与「用户选择」错位。
        """
        cfg = get_config()
        # 显式指定：严格匹配，不存在即报错
        if backend is not None:
            be = str(backend).strip().lower()
            if be in ("auto", "gpu", ""):
                be = ""  # auto/gpu 不是具体后端，交给下面的自动分支
            if be in ("vulkan", "cpu", "cuda"):
                exe = (paths.vulkan_engine() if be == "vulkan"
                       else paths.cpu_engine() if be == "cpu"
                       else paths.cuda_engine())
                if exe.is_file():
                    return exe, be
                raise EngineNotFound(f"后端 {be} 引擎不存在：{exe}")
        # 自动分支：GPU 优先，GPU 不可用才退 CPU。
        # pref 只有显式 CPU 才排到前面；auto / gpu / 未知值一律 GPU 优先
        # （旧实现把 auto 当成 CPU 优先，与界面「自动」的语义相反）。
        pref = str(cfg.get("hardware.preferred_backend", "auto") or "auto").strip().lower()
        if pref == "cpu":
            order = ["cpu", "vulkan"]
        else:
            order = ["vulkan", "cpu"]
            if pref not in ("vulkan", "cuda"):
                # auto：先确认 Vulkan 真有可用设备（引擎在 + 至少 1 块 GPU），
                # 否则不浪费一次必然失败的启动，直接 CPU。
                try:
                    from app.infra import hardware_probe as _hw

                    if not _hw.backend_installed("vulkan"):
                        order = ["cpu", "vulkan"]
                except Exception:  # noqa: BLE001 探测失败不阻断，按 GPU 优先照试
                    pass
        if not cfg.get("hardware.cpu_fallback", True):
            order = order[:1]
        for name in order:
            exe = paths.vulkan_engine() if name == "vulkan" else paths.cpu_engine()
            if exe.is_file():
                return exe, name
        raise EngineNotFound(
            f"找不到 {_EXE_NAME}，已查找：runtimes/vulkan、runtimes/cpu、bin/"
        )

    def resolve_model(self, model: str | Path | None = None) -> Path:
        """定位模型文件：只在 models_dir 内查找。

        应用目录外的路径一律拒绝，包括配置里传绝对路径的老用法——模型必须
        收在应用自己的 models 目录，来源单一才能保证日志与缓存对得上。
        """
        cfg = get_config()
        name = str(model or cfg.get("models.default_model", "")).strip()
        # whisper.cpp 只认 GGML(.bin)。若默认模型被设成其他引擎的 .gguf
        # （如千问 qwen3-asr），直接喂给 whisper 引擎会 bad magic 启动失败，
        # 此处回落到 default_whisper_model。
        if not model and name.lower().endswith(".gguf"):
            whisper_name = str(cfg.get("models.default_whisper_model", "") or "").strip()
            if whisper_name:
                name = whisper_name
        if not name:
            raise ModelNotFound(t("未配置模型（models.default_model 为空）"))

        p = Path(name)
        if p.is_absolute():
            if p.is_file() and paths.owns_path(p):
                return p
            raise ModelNotFound(
                t("模型必须位于 {p1} 内，拒绝使用：{p2}", p1=paths.app_root(), p2=p)
            )

        cand = paths.models_dir() / name
        if cand.is_file():
            return cand
        raise ModelNotFound(t("找不到模型 {p1}；只查找：{p2}", p1=name, p2=cand))

    def _threads(self) -> int:
        from app.infra.threads import resolve_threads

        return resolve_threads()

    def build_spec(self, model=None, port=None, backend=None) -> EngineSpec:
        exe, actual = self.resolve_engine(backend)
        return EngineSpec(
            exe=exe,
            model=self.resolve_model(model),
            host=self._host,
            port=int(port or self._port),
            threads=self._threads(),
            backend=actual,
            language=get_config().get("transcribe.language", "auto") or "auto",
        )

    # ── 探活 ────────────────────────────────────────────
    def is_running(self, timeout: float = 0.35) -> bool:
        """端口能连通即在线（无论进程是不是本实例拉起的）。"""
        return _port_open(self._host, self._port, timeout)

    def status(self) -> dict:
        """给 service/UI 用的纯字典快照。"""
        running = self.is_running()
        loaded = self.loaded_model() if running else None
        return {
            "running": running,
            "host": self._host,
            "port": self._port,
            "pid": self._read_pid() if running else None,
            "owned": self._proc is not None and self._proc.poll() is None,
            "backend": self._spec.backend if self._spec else None,
            # 未运行时不要报期望模型：那会让人以为引擎正装着它
            "model": str(self._spec.model) if (self._spec and running) else None,
            # 进程里真正装着的模型（外部拉起 / 上次遗留的进程靠命令行反查）。
            # 界面显示「正在用哪个模型」必须看这个，不能看配置里的期望值。
            "loaded_model": loaded.name if loaded else None,
            "loaded_model_path": str(loaded) if loaded else None,
        }

    # ── 实际加载的模型 ──────────────────────────────────
    def _candidate_pids(self) -> list[int]:
        """当前引擎进程的可能 PID：PID 文件 → 监听端口 → 镜像名，逐级兜底。"""
        pids: list[int] = []
        pid = self._read_pid()
        if pid and _pid_alive(pid):
            pids.append(pid)
        for p in _pids_by_port(self._port) + _pids_by_name():
            if p not in pids:
                pids.append(p)
        return pids

    def loaded_model(self) -> Path | None:
        """引擎进程里实际加载的模型文件。查不到返回 None（调用方按「未知」处理）。

        !! 这里存在的理由：`self._spec` 只反映本实例启动时 build 的那份 spec，
        进程是别人（上次运行遗留、用户手动起、别的服务拉起）的时候它是 None，
        而任务执行侧只探活不看模型，就会出现「前端选 large-v3、引擎里装 small」
        却一路跑完的情况。核对模型必须以进程命令行里的 -m 为准。
        """
        if self._proc is not None and self._proc.poll() is None and self._spec:
            return Path(self._spec.model)
        for pid in self._candidate_pids():
            model = _parse_model_arg(_pid_command_line(pid))
            if model is not None:
                return model
        return None

    # ── PID 文件 ────────────────────────────────────────
    def _write_pid(self, pid: int) -> None:
        try:
            f = self.pid_file()
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(str(pid), encoding="utf-8")
        except Exception:
            pass

    def _read_pid(self) -> int | None:
        try:
            txt = self.pid_file().read_text(encoding="utf-8").strip()
            return int(txt) if txt.isdigit() else None
        except Exception:
            return None

    def _clear_pid(self) -> None:
        """删除 PID 文件。

        Windows 上进程刚被 taskkill 结束时，该 .pid 文件可能短暂被系统/索引
        服务占用导致 DeleteFile 失败（ERROR_SHARING_VIOLATION）。重试若干次
        覆盖瞬时占用即可；端口已释放、引擎已停，残留是次要问题。
        """
        p = self.pid_file()
        if not p.exists():
            return
        for _ in range(30):
            try:
                p.unlink()
                return
            except OSError:
                time.sleep(0.1)

    # ── 启动 ────────────────────────────────────────────
    def start(self, model=None, port=None, backend=None,
              wait_sec: float = 120.0, poll: float = 0.5) -> bool:
        """启动引擎并阻塞等待端口就绪。

        已在线且装的正是目标模型才直接返回 True（幂等）。端口上活着但装的是
        别的模型时按目标模型重建：界面写的模型和实际在跑的那个必须是一回事，
        不能为了省一次冷启动就把遗留进程原样接管。
        """
        if port:
            self._port = int(port)

        spec = self.build_spec(model=model, port=self._port, backend=backend)
        if self.is_running():
            loaded = self.loaded_model()
            if loaded is not None and _same_file(loaded, spec.model):
                self._spec = spec
                return True
            stale = loaded.name if loaded else None
            if not self.stop():
                # 报错要说清是「谁还占着端口」，含糊成「装的是未知模型」会让人
                # 误以为是模型问题，实际是进程杀不掉
                busy = sorted(set(_pids_by_name()) | set(_pids_by_port(self._port)))
                who = "、".join(str(p) for p in busy) if busy else "未知进程"
                extra = f"，装的是 {stale}" if stale else ""
                raise SupervisorError(
                    f"端口 {self._port} 被进程 {who} 占用且无法结束{extra}，"
                    f"已放弃按 {Path(spec.model).name} 启动"
                )
        self._spec = spec

        env = os.environ.copy()
        ff = paths.ffmpeg_bin()
        if ff.is_file():
            env["PATH"] = str(ff.parent) + os.pathsep + env.get("PATH", "")

        log_fp = None
        if get_config().get("logging.forward_engine_stderr", True):
            try:
                paths.logs_dir().mkdir(parents=True, exist_ok=True)
                log_fp = open(paths.logs_dir() / "engine.log", "ab", buffering=0)
            except Exception:
                log_fp = None

        try:
            proc = subprocess.Popen(
                spec.to_argv(),
                cwd=str(spec.exe.parent),
                env=env,
                stdout=log_fp or subprocess.DEVNULL,
                stderr=subprocess.STDOUT if log_fp else subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                creationflags=_NO_WINDOW | _NEW_GROUP,
            )
        except OSError as e:
            if log_fp:
                log_fp.close()
            raise SupervisorError(f"启动引擎失败：{e}") from e

        self._proc = proc
        self._write_pid(proc.pid)

        deadline = time.time() + wait_sec
        while time.time() < deadline:
            if self.is_running():
                return True
            if proc.poll() is not None:      # 进程已退出 → 不必再等
                self._clear_pid()
                return False
            time.sleep(poll)
        return self.is_running()

    # ── 停止 ────────────────────────────────────────────
    def stop(self, wait_sec: float = 12.0) -> bool:
        """三级递进结束：本实例句柄 → PID 文件 → 兜底扫描（镜像名 + 端口）。"""
        # 1) 自己拉起的进程
        if self._proc is not None and self._proc.poll() is None:
            _kill(self._proc.pid)
        self._proc = None

        # 2) PID 文件记录的进程（上次运行遗留）
        pid = self._read_pid()
        if pid and _pid_alive(pid):
            _kill(pid)

        # 3) 常规按镜像名整组结束 + 按端口锁定的 PID 逐个结束。
        #    端口 PID 必须在这里一起处理：引擎可能不是以标准镜像名在跑（换构建 /
        #    被别的启动器改过名字 / 名字查不到），只按镜像名杀会漏，白等满 wait_sec
        #    再报「无法结束」，日志里就是那条「端口 8080 仍被占用」。
        _run(["taskkill", "/IM", _EXE_NAME, "/F", "/T"], timeout=10)
        for p in set(_pids_by_port(self._port)) | set(_pids_by_name()):
            _kill(p)

        deadline = time.time() + wait_sec
        while time.time() < deadline:
            if not self.is_running():
                self._clear_pid()
                return True
            time.sleep(0.5)

        # 4) 兜底：wmic 的替代路径 —— 镜像名 + 端口双向查 PID 逐个杀
        for p in set(_pids_by_name()) | set(_pids_by_port(self._port)):
            _kill(p)
        for _ in range(int(wait_sec * 2)):
            if not self.is_running():
                break
            time.sleep(0.5)

        ok = not self.is_running()
        if ok:
            self._clear_pid()
        return ok

    # ── 重启 ────────────────────────────────────────────
    def restart(self, model=None, port=None, backend=None, wait_sec: float = 120.0) -> bool:
        """先确保停干净再启动。停不掉就不启动，避免"新旧两份"同时在跑。"""
        if not self.stop():
            raise SupervisorError(
                f"旧引擎无法结束（端口 {self._port} 仍被占用），已放弃启动新实例"
            )
        return self.start(model=model, port=port, backend=backend, wait_sec=wait_sec)


# 进程内单例：service 层共用，避免多份 Popen 句柄互相不知情
_shared: ProcessSupervisor | None = None


def supervisor(port: int | None = None) -> ProcessSupervisor:
    global _shared
    if _shared is None:
        _shared = ProcessSupervisor(port=port)
    return _shared
