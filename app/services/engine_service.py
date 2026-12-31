"""引擎（whisper-server）管理用例（services 层）。

存在的理由：UI 需要"启动 / 停止 / 重启服务"三个按钮，但 UI 不允许直接
调 infra.process_supervisor —— 跨层调用会让 UI 依赖进程细节。这里做一层
极薄封装，把结果统一成 (成功?, 纯文本说明) 供 UI 套文案。

★ 引擎与进程必须联动（2026-12-18）：
  whisper-server 是**外部进程**，千问（CrispASR）是**进程内库**，两者互斥。
  早前只有 UI 按钮能起停，于是「切到千问」之后 whisper-server 会留成孤儿
  常驻内存（实测 146.5 MB / PID 26996 一类），后端重启后更无人认领。
  现在把「按引擎自动启停」收敛到本层，作为唯一真相源：
    - 默认模型切到 crispasr（千问）→ 停掉 whisper-server，释放内存/显存；
    - 默认模型切回 whisper → 拉起 whisper-server（模型取 whisper 各自默认）；
    - 服务启动时按当前默认引擎对齐一次，顺手清掉上次遗留的孤儿进程。
  起停一律经 _OP_LOCK 串行化：前端按钮与自动同步同时到达也不会起出两份。
"""

from __future__ import annotations

import threading
import time
from typing import Optional

from app.infra import process_supervisor as psup
from app.infra.config_store import get_config
from app.infra.logging_setup import get_logger

__all__ = ["EngineService", "get_engine_service", "engine_of_model", "current_engine"]

_log = get_logger("engine_service")

# 起停串行化：自动同步与手动按钮可能同时到达，进程级只允许存在一份
_OP_LOCK = threading.RLock()

# 切换引擎后先等一会儿再动进程：给前端显式「启动服务」先手机会，
# 避免两条路径同时 Popen（后一个会因端口占用直接退出）。
_SYNC_DELAY = 1.0

# 任务在跑时把进程同步挡回去之后，隔多久补做一次。
# 不补做的话，长任务（实测 164 分钟音频）跑完引擎仍是旧模型，用户只能再切一次。
_BUSY_RETRY_DELAY = 30.0


def engine_of_model(filename: str) -> str:
    """按模型文件名判定所属引擎，口径与 model_service.set_default_model 一致。"""
    name = str(filename or "").strip()
    if not name:
        return "whisper"
    from app.core.model_catalog import catalog_by_filename

    entry = catalog_by_filename(name)
    if entry:
        return entry.engine
    return "crispasr" if name.endswith(".gguf") else "whisper"


def current_engine() -> str:
    """当前默认模型实际走的引擎。"""
    return engine_of_model(str(get_config().get("models.default_model", "") or ""))


class EngineService:
    def __init__(self, supervisor: Optional[psup.ProcessSupervisor] = None) -> None:
        self._sup = supervisor or psup.supervisor()
        # 最近一次进程同步被挡下来的原因（None 表示没有待办）。
        # /api/engines 会把它带给前端：否则「切换模型没生效」在 UI 上只剩
        # 一句加载计时，用户只能看着秒数涨。
        self._blocked: Optional[dict] = None

    # ── 查询 ────────────────────────────────────────────
    def is_running(self) -> bool:
        return self._sup.is_running()

    @staticmethod
    def is_busy() -> bool:
        """有转写任务在跑。公开给 API 层：会打断任务的模型切换要据此拒绝。"""
        return EngineService._busy()

    def blocked_sync(self) -> Optional[dict]:
        """最近一次被挡下的引擎同步；None 表示没有待办。"""
        return dict(self._blocked) if self._blocked else None

    def status(self) -> dict:
        return self._sup.status()

    def describe(self) -> str:
        """一句话状态（纯文本，UI 自行加 emoji）。"""
        st = self._sup.status()
        if not st["running"]:
            return f"引擎未运行（端口 {st['port']}）"
        pid = st.get("pid")
        return f"引擎运行中（端口 {st['port']}" + (f"，PID {pid}）" if pid else "）")

    # ── 动作 ────────────────────────────────────────────
    def start(self, model: str | None = None) -> tuple[bool, str]:
        with _OP_LOCK:
            try:
                ok = self._sup.start(model=model)
            except psup.ModelNotFound as e:
                return False, str(e)
            except psup.EngineNotFound as e:
                return False, str(e)
            except psup.SupervisorError as e:
                return False, f"启动失败：{e}"
        return (True, "引擎已启动") if ok else (False, "引擎启动超时，请查看 logs/engine.log")

    def stop(self) -> tuple[bool, str]:
        with _OP_LOCK:
            if not self._sup.is_running():
                return True, "引擎本就未运行"
            ok = self._sup.stop()
        return (True, "引擎已停止") if ok else (False, "引擎无法结束，端口仍被占用")

    def restart(self, model: str | None = None) -> tuple[bool, str]:
        with _OP_LOCK:
            try:
                ok = self._sup.restart(model=model)
            except psup.SupervisorError as e:
                return False, str(e)
        return (True, "引擎已重启") if ok else (False, "引擎重启失败，请查看 logs/engine.log")

    # ── 按引擎自动启停（切换引擎 / 服务启动时对齐）──────
    def sync_with_engine(self, engine: str | None = None,
                         delay: float = _SYNC_DELAY) -> None:
        """让 whisper-server 跟上当前默认引擎：千问→停，whisper→起。

        异步执行：切模型是设置接口的热路径，不能让 UI 干等进程起停
        （stop 最多十几秒、start 最长 120 秒）。真正的判定放在后台线程里
        重读配置，中途又被切走就直接放弃，避免「后发先至」把进程拉起来。
        """
        target = engine or current_engine()
        threading.Thread(
            target=self._sync_worker, args=(target, delay, True), daemon=True,
            name=f"engine-sync-{target}",
        ).start()

    def _sync_worker(self, target: str, delay: float, retry: bool = False) -> None:
        try:
            if delay > 0:
                time.sleep(delay)
            if current_engine() != target:
                _log.info("默认引擎又变了，跳过本次进程同步（原目标 %s）", target)
                return
            if self._busy():
                # 任务在跑时不动进程是对的，但不能就此静默收工：前端正等着
                # loaded_model 变成所选模型，没有下文就只能干等满超时。
                # 记下被挡的原因供 /api/engines 暴露，任务结束后再补做一次。
                self._blocked = {
                    "engine": target,
                    "reason": "busy",
                    "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                }
                _log.info("有转写任务在跑，暂不调整 whisper-server（目标 %s），稍后补做一次", target)
                if not retry:
                    return
                time.sleep(_BUSY_RETRY_DELAY)
                if current_engine() != target:
                    return
                if self._busy():
                    _log.info("转写任务仍在跑，本轮放弃调整 whisper-server（目标 %s）", target)
                    return
            with _OP_LOCK:
                if current_engine() != target:
                    return
                if target == "crispasr":
                    self._retire_whisper()
                else:
                    self._ensure_whisper()
            self._blocked = None
        except Exception as e:  # noqa: BLE001 后台线程绝不允许抛
            _log.warning("按引擎同步 whisper-server 失败：%s", e)

    def _retire_whisper(self) -> None:
        """切到千问：停掉 whisper-server，释放它常驻的内存与显存。

        不只看 is_running（只探端口）：进程可能正在冷启动、还没监听端口，这时
        也要按本实例句柄 / PID 文件 / 镜像名结束，否则它会熬到下次会话变孤儿。
        """
        st = self._sup.status()
        if not st["running"] and not st.get("owned"):
            return
        ok = self._sup.stop()
        if ok:
            _log.info("已切到CrispASR 引擎：whisper-server 已停止，内存已释放")
        else:
            _log.warning("已切到CrispASR 引擎，但 whisper-server 未能结束（端口仍被占用）")

    def _ensure_whisper(self) -> None:
        """切回 whisper：把 whisper-server 对齐到 whisper 自己的默认模型。

        选中哪个模型就让进程装上哪个：已在跑且装的是同一个模型才跳过，
        装的是别的模型（用户刚换了选择、或端口上留着上次的遗留进程）就按
        目标模型重启。owned 但还没监听端口的窗口里不能再 Popen 一份。
        """
        st = self._sup.status()
        if st.get("owned") and not st["running"]:
            return
        before = st.get("loaded_model")
        model = self._whisper_default_model()
        try:
            ok = self._sup.start(model=model)
        except (psup.SupervisorError, OSError) as e:
            _log.warning("按所选模型拉起 whisper-server 失败：%s", e)
            return
        if ok:
            _log.info(
                "whisper-server 就绪（所选模型 %s；此前加载 %s）",
                model or "默认", before or "无",
            )
        else:
            _log.warning("whisper-server 启动超时，请查看 logs/engine.log")

    @staticmethod
    def _whisper_default_model() -> str | None:
        """whisper 自己的默认模型；缺省时才退回全局默认（且须确实属于 whisper）。"""
        cfg = get_config()
        name = str(cfg.get("models.default_whisper_model", "") or "").strip()
        if not name:
            cur = str(cfg.get("models.default_model", "") or "").strip()
            name = cur if engine_of_model(cur) == "whisper" else ""
        return name or None

    @staticmethod
    def _busy() -> bool:
        """有转写任务在跑时不动引擎，避免把正在服务的进程杀掉。"""
        try:
            from app.services.transcribe_service import get_service

            return bool(get_service().is_busy())
        except Exception:  # noqa: BLE001
            return False


_shared: Optional[EngineService] = None


def get_engine_service() -> EngineService:
    global _shared
    if _shared is None:
        _shared = EngineService()
    return _shared
