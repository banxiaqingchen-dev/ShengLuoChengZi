"""硬件适配服务离线单测（不依赖真实引擎 / ffmpeg / 网络）。

用 FakeSupervisor + 替身 probe_all（monkeypatch）验证：
- 探测结果组装
- 自动选后端（vulkan 优先）
- 显式指定不存在的后端 → 正确降级不崩溃（F5 硬性验收）
- 降级原因被正确记录
- 快照含 running / current_backend
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.core import hardware_types as ht
from app.services import hardware_service as HS  # noqa: E402


class FakeSupervisor:
    """记录 restart 调用的假守护。"""

    def __init__(self):
        self.calls = []
        self._running = False
        self.spec_backend = None

    def restart(self, model=None, port=None, backend=None, wait_sec=90.0):
        self.calls.append(backend)
        # 模拟：vulkan / cpu 能起，cuda 起不来
        if backend in ("vulkan", "cpu"):
            self._running = True
            self.spec_backend = backend
            return True
        self._running = False
        self.spec_backend = None
        return False

    def is_running(self):
        return self._running

    @property
    def spec(self):
        class _S:
            backend = self.spec_backend
        return _S()


def _fake_probe_all():
    return {
        "vulkan": ht.BackendStatus("vulkan", installed=True,
                                   devices=[ht.DeviceInfo(0, "AMD Radeon 780M")]),
        "cpu": ht.BackendStatus("cpu", installed=True),
        "cuda": ht.BackendStatus("cuda", installed=False, error="未安装 CUDA 运行时"),
    }


def _make_service():
    HS.hw.probe_all = _fake_probe_all
    sup = FakeSupervisor()
    svc = HS.HardwareService(proc=sup)
    return svc, sup


def test_probe_assembles_backends():
    svc, _ = _make_service()
    rep = svc.probe()
    assert set(rep.backends) == {"vulkan", "cpu", "cuda"}
    assert rep.backends["vulkan"].installed is True
    assert len(rep.backends["vulkan"].devices) == 1
    print("PASS probe 组装后端列表")


def test_auto_select_prefers_vulkan():
    svc, _ = _make_service()
    backend, reason = svc.auto_select()
    assert backend == "vulkan", backend
    assert "Vulkan" in reason
    print("PASS auto_select 优先 Vulkan")


def test_apply_auto_picks_vulkan():
    svc, sup = _make_service()
    snap = svc.apply("auto")
    assert snap["selected"] == "vulkan"
    assert sup.calls == ["vulkan"]
    assert snap["degrade_reason"] == ""
    print("PASS apply(auto) 选 Vulkan，无降级")


def test_apply_missing_backend_degrades():
    """硬性验收：强制指定不存在的 cuda → 降级到 vulkan，不崩溃。"""
    svc, sup = _make_service()
    snap = svc.apply("cuda")
    # 候选顺序应为 cuda → vulkan → cpu；cuda 失败落到 vulkan
    assert "cuda" in sup.calls and "vulkan" in sup.calls
    assert snap["selected"] == "vulkan"
    assert "降级" in snap["degrade_reason"]
    assert "cuda" in snap["degrade_reason"]
    print("PASS apply(cuda) 正确降级到 vulkan 并记录原因")


def test_apply_cpu_when_vulkan_offline():
    """vulkan 也起不来时继续降级到 cpu。"""
    from app.core import hardware_types as ht2

    def fake_probe_cpu_only():
        return {
            "vulkan": ht2.BackendStatus("vulkan", installed=False, error="无 Vulkan 设备"),
            "cpu": ht2.BackendStatus("cpu", installed=True),
            "cuda": ht2.BackendStatus("cuda", installed=False),
        }

    class VulkanFailingSupervisor(FakeSupervisor):
        def restart(self, model=None, port=None, backend=None, wait_sec=90.0):
            self.calls.append(backend)
            if backend == "cpu":
                self._running = True
                self.spec_backend = "cpu"
                return True
            self._running = False
            self.spec_backend = None
            return False

    HS.hw.probe_all = fake_probe_cpu_only
    sup = VulkanFailingSupervisor()
    svc = HS.HardwareService(proc=sup)
    snap = svc.apply("vulkan")
    assert snap["selected"] == "cpu"
    assert "降级" in snap["degrade_reason"]
    print("PASS vulkan 不可用 → 降级到 cpu")


def test_snapshot_has_runtime_fields():
    svc, sup = _make_service()
    svc.apply("vulkan")
    snap = svc.snapshot()
    assert snap["running"] is True
    assert snap["current_backend"] == "vulkan"
    print("PASS snapshot 含 running / current_backend")


def test_retry_gpu_clears_degrade():
    svc, sup = _make_service()
    svc.apply("cuda")  # 降级到 vulkan，并把 preferred 写成 cuda
    assert svc.snapshot()["degrade_reason"]
    # 恢复首选为 vulkan，模拟「用户本来想用显卡」
    from app.infra.config_store import get_config
    get_config().set("hardware.preferred_backend", "vulkan")
    snap = svc.retry_gpu()
    assert snap["selected"] == "vulkan"
    # 重试成功（vulkan 起得来）→ 降级原因清空
    assert snap["degrade_reason"] == ""
    print("PASS retry_gpu 成功清除降级原因")


if __name__ == "__main__":
    try:
        test_probe_assembles_backends()
        test_auto_select_prefers_vulkan()
        test_apply_auto_picks_vulkan()
        test_apply_missing_backend_degrades()
        test_apply_cpu_when_vulkan_offline()
        test_snapshot_has_runtime_fields()
        test_retry_gpu_clears_degrade()
        print("\nALL HARDWARE TESTS PASSED")
    finally:
        # 测试期间 apply() 会改写真实 settings.json（持久化首选后端），
        # 这里复位成默认值，避免污染用户配置。
        from app.infra.config_store import get_config
        get_config().set("hardware.preferred_backend", "vulkan")
