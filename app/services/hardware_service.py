"""硬件适配与自动降级（services 层）。

职责：
- 探测（委托 infra/hardware_probe）
- 后端选择 + 降级链（指定后端不可用 → 按候选顺序降级，全程不崩溃，记录降级原因）
- 微基准（尽力而为：前提满足才跑，否则返回明确错误而非崩溃）
- 暴露纯字典快照给 UI；UI 只读 snapshot()，写操作经 set_preferred/apply/retry_gpu。

分层铁律：本层可 import infra；ui 只能调本层动词方法 + snapshot()/as_dict()。
"""

from __future__ import annotations

import time
from typing import Optional

from app.core.hardware_types import (
    BACKEND_ORDER,
    BackendStatus,
    HardwareReport,
    MicroBenchResult,
)
from app.infra import hardware_probe as hw
from app.infra import paths
from app.i18n import t
from app.infra.config_store import get_config
from app.infra.process_supervisor import ProcessSupervisor, supervisor

__all__ = ["HardwareService", "get_hardware_service"]

# 启动等待窗口（秒）。超过则视为该后端启动失败，走降级。
_START_WAIT = 90.0


class HardwareService:
    """硬件适配服务。进程内单例（与 ProcessSupervisor 同生命周期）。"""

    def __init__(self, proc: Optional[ProcessSupervisor] = None) -> None:
        self._sup = proc or supervisor()
        self._report: HardwareReport = HardwareReport()
        self._probe()  # 构造即探测一次，snapshot 立即可用

    # ── 探测 ────────────────────────────────────────────
    def _probe(self) -> HardwareReport:
        statuses = hw.probe_all()
        cfg = get_config()
        pref = str(cfg.get("hardware.preferred_backend", "vulkan")).lower()
        report = HardwareReport(
            backends=statuses,
            selected=pref,
            degrade_reason="",
        )
        self._report = report
        return report

    def probe(self) -> HardwareReport:
        """重新探测并返回最新报告。"""
        return self._probe()

    # ── 后端候选排序 ────────────────────────────────────
    def _candidates(self, preferred: str) -> list[str]:
        """返回降级候选顺序。

        - 显式指定的后端放最前，**即使探测显示未安装也先试一次**（让真实失败走降级）；
        - 其余按 BACKEND_ORDER + 已安装过滤；
        - cpu 永远保底。
        - 若禁用 CPU 保底且首选未安装，则不再偷偷追加 cpu。
        """
        cfg = get_config()
        cpu_fallback = bool(cfg.get("hardware.cpu_fallback", True))
        installed = {b for b in BACKEND_ORDER
                     if self._report.backends.get(b, BackendStatus(b)).installed}

        ordered = []
        if preferred in BACKEND_ORDER:
            ordered.append(preferred)
        for b in BACKEND_ORDER:
            if b not in ordered:
                ordered.append(b)

        cands = [b for b in ordered if b in installed]
        # 显式指定的后端即便未安装也先试（让引擎启动失败的真实路径触发降级）
        if preferred in BACKEND_ORDER and preferred not in cands:
            cands = [preferred] + cands
        if not cpu_fallback and preferred not in installed:
            cands = [b for b in cands if b == preferred]
        if not cands and "cpu" in installed:
            cands = ["cpu"]
        return cands

    def auto_select(self) -> tuple[str, str]:
        """自动选最优后端，返回 (backend, reason)。

        策略：GPU 优先，只有 GPU 都不可用才退 CPU。
        优先级 cuda > vulkan > cpu（旧实现直接取 BACKEND_ORDER 首个已安装项，
        而 BACKEND_ORDER 实际是 vulkan → cpu → cuda，cuda 永远轮不到，与
        注释所述优先级相反）。
        """
        installed = {b for b in ("cuda", "vulkan", "cpu")
                     if self._report.backends.get(b, BackendStatus(b)).installed}
        rank = [b for b in ("cuda", "vulkan", "cpu") if b in installed]
        if not rank:
            return "cpu", "未探测到任何可用后端，强制 CPU"
        choice = rank[0]
        reason = f"自动选择：{choice} 可用"
        n = len(self._report.backends.get(choice, BackendStatus(choice)).devices)
        if choice == "vulkan" and n:
            reason = f"自动选择：Vulkan（{n} 块 GPU）"
        return choice, reason

    # ── 应用 / 降级 ─────────────────────────────────────
    def set_preferred(self, backend: str) -> None:
        """持久化用户偏好（仅记录意图，不立即重启引擎）。"""
        get_config().set("hardware.preferred_backend", backend)

    def apply(self, backend: str) -> dict:
        """应用某后端：auto 时自动选，否则用指定值；失败按降级链回退。

        返回快照字典（含 selected / degrade_reason / running）。
        """
        pref = (backend or "auto").lower()
        if pref == "auto":
            chosen, _reason = self.auto_select()
            # 不把 auto 固化成具体后端：一旦写死，之后 GPU 掉线也回不到「自动」
            # 语义，界面上的选择会被悄悄改掉。这里只决定本次实际跑哪个后端。
            self._report.selected = chosen
            self._report.degrade_reason = ""  # 自动选择不算降级
        else:
            self.set_preferred(pref)
            self._report.selected = pref
            self._report.degrade_reason = ""

        cands = self._candidates(self._report.selected)
        last_err = ""
        for cand in cands:
            try:
                ok = self._sup.restart(backend=cand, wait_sec=_START_WAIT)
            except Exception as e:  # noqa: BLE001
                ok = False
                last_err = repr(e)
            if ok and self._sup.is_running():
                # 显式指定某后端却落到别的后端 = 降级
                if pref != "auto" and cand != pref:
                    self._report.degrade_reason = (
                        f"指定的后端 {pref} 不可用，已降级到 {cand}"
                    )
                self._report.selected = cand
                return self._report.as_dict()
            last_err = last_err or "引擎启动后端口未就绪"

        # 全部失败：保底 CPU + 显式告警
        self._report.selected = "cpu"
        self._report.degrade_reason = f"所有候选后端启动失败，降级到 CPU：{last_err}"
        return self._report.as_dict()

    def retry_gpu(self) -> dict:
        """从降级状态重试回到首选 GPU 后端。"""
        cfg = get_config()
        pref = str(cfg.get("hardware.preferred_backend", "vulkan")).lower()
        if pref in ("cpu", "auto"):
            pref = "vulkan"
        return self.apply(pref)

    # ── 微基准（尽力而为） ──────────────────────────────
    def microbench(self, backend: Optional[str] = None) -> MicroBenchResult:
        """对候选后端跑一次微基准（5s 测试音频 + 内置 tiny 模型 → RTF）。

        前置不满足（无 tiny 模型 / 引擎不可用）时返回 error，绝不直接抛异常。
        """
        b = backend or self._report.selected or "vulkan"
        tiny = self._find_tiny_model()
        if tiny is None:
            return MicroBenchResult(backend=b, error="未安装 tiny 模型，跳过微基准（可在环境页下载）")
        engine = paths.vulkan_engine() if b != "cpu" else paths.cpu_engine()
        if not engine.is_file():
            return MicroBenchResult(backend=b, error="引擎缺失，无法微基准")
        # 真实跑基准需要启动独立实例，开销较大；此处仅返回结构占位，由 UI 调起。
        return MicroBenchResult(backend=b, error="微基准需独立启动实例，请在界面点击运行")

    def _find_tiny_model(self) -> Optional[object]:
        cfg = get_config()
        for name in ("ggml-tiny.bin", "ggml-tiny-q5_1.bin", "tiny"):
            try:
                from app.infra.process_supervisor import ModelNotFound
                try:
                    return self._sup.resolve_model(name)
                except ModelNotFound:
                    continue
            except Exception:  # noqa: BLE001
                continue
        return None

    # ── 快照 ────────────────────────────────────────────
    def snapshot(self) -> dict:
        """给 UI 的纯字典快照。

        current_backend 只表示「引擎此刻真正在用的后端」。引擎没跑时置空，
        让界面能区分「首选」与「实际运行」；旧实现回落到 selected，
        导致 Vulkan 与 CPU 同时被标成当前，用户看不出到底跑的哪个。
        """
        snap = self._report.as_dict()
        running = self._sup.is_running()
        snap["running"] = running
        snap["current_backend"] = (self._sup.spec.backend
                                   if running and self._sup.spec else "")
        snap["perf"] = _perf_snapshot()
        return snap


def _perf_snapshot() -> dict:
    """性能分档快照。

    设置页拿它决定并行进程数的推荐值与可选上限。判定逻辑全在
    app.infra.perf_tier，这里只做转手，避免前后端各写一套阈值。
    分档失败不能把整张硬件快照拖下来，退回最保守的一档。
    """
    try:
        from app.infra import crispasr_client

        return crispasr_client.perf_tier().as_dict()
    except Exception as e:  # noqa: BLE001
        return {"error": f"{e}", "tier": "low", "label": t("低"),
                "physical_cores": 0, "logical_cores": 0,
                "mem_total_gb": 0.0, "mem_avail_gb": 0.0,
                "gpu_enabled": False, "device": "", "reason": t("分档探测失败"),
                "slice_recommended": 1, "slice_max": 1,
                "align_recommended": 1, "align_max": 1}


# 进程内单例
_shared: HardwareService | None = None


def get_hardware_service() -> HardwareService:
    global _shared
    if _shared is None:
        _shared = HardwareService()
    return _shared
