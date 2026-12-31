"""推理线程数决策。

口径统一到 cpu_topology：Intel 混合架构上 P 核和 E 核不是等价资源，
把线程铺到 E 核会被单核性能与共享内存带宽拖住，所以按「P 核 + E 核半价」折算，
再卡到 2~16 区间。对称架构（AMD Zen、老 Intel）折算结果就等于物理核数。

对外三个函数保持原签名，调用方（crispasr_client / whisper_client / job_runner）不用改。
"""

from __future__ import annotations

from app.infra import cpu_topology

__all__ = ["physical_cores", "auto_threads", "resolve_threads"]

# 单进程推理线程的上下界
_MIN_THREADS = 2
_MAX_THREADS = 16


def physical_cores() -> int:
    """物理核数（不含超线程）。取不到返回 0。"""
    return cpu_topology.physical_cores()


def auto_threads() -> int:
    """自动线程数：按有效核数给，不是按逻辑处理器个数。

    为什么不用逻辑核数 × N：ggml 的线程池在物理核打满之后只剩内存带宽争抢，
    实测继续加线程只会让每线程分到更少的缓存，反而变慢。
    """
    t = cpu_topology.detect_topology()
    return cpu_topology.inference_threads(t)


def resolve_threads(config_value=None) -> int:
    """把配置值解析成实际线程数。0 / 空 / 非法值走自动。"""
    if config_value is None:
        try:
            from app.infra.config_store import get_config

            config_value = get_config().get("hardware.threads", 0)
        except Exception:  # noqa: BLE001
            config_value = 0
    try:
        want = int(float(str(config_value).strip()))
    except Exception:  # noqa: BLE001
        want = 0
    if want <= 0:
        want = auto_threads()
    return max(_MIN_THREADS, min(_MAX_THREADS, want))
