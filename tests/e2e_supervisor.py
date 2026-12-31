"""ProcessSupervisor 真实端到端验证（会真的起停 whisper-server）。

    python tests/e2e_supervisor.py

单测只验解析逻辑，这里验最要命的那件事：**旧进程到底杀不杀得掉**。
历史故障：stop 用 wmic 兜底（已被本机安全策略禁用）→ 静默失败 →
端口仍被占 → 新进程起不来 → 用户看到的是"重启后仍跑旧代码"。
本脚本跑完必须做到 stop 后 tasklist/netstat 都查不到残留 PID。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.infra import process_supervisor as ps  # noqa: E402


def show(tag: str, sup: ps.ProcessSupervisor) -> None:
    print(f"  [{tag}] status={sup.status()}")
    print(f"        pids(name)={ps._pids_by_name()}  pids(port)={ps._pids_by_port(sup.port)}")


def main() -> int:
    sup = ps.supervisor()
    # 防御：若引擎未运行但残留 PID 文件（上次异常退出遗留），先清掉保证起点干净，
    # 避免「引擎死了但 pid 文件还在」导致后续 stop 断言误判。
    if not sup.is_running() and sup.pid_file().exists():
        try:
            sup.pid_file().unlink()
        except Exception:
            pass
    print(f"引擎：{sup.resolve_engine()[0]}")
    print(f"模型：{sup.resolve_model()}")
    show("初始", sup)

    # 1) 确保先有一个在跑（没有就拉起来）
    if not sup.is_running():
        t0 = time.time()
        assert sup.start(), "初次启动失败"
        print(f"PASS 0 冷启动就绪，耗时 {time.time() - t0:.1f}s")

    # 2) 停止：必须彻底
    t0 = time.time()
    ok = sup.stop()
    dt = time.time() - t0
    assert ok, "stop() 返回 False —— 端口仍被占用"
    left_name, left_port = ps._pids_by_name(), ps._pids_by_port(sup.port)
    assert not left_name, f"仍有残留进程（tasklist）：{left_name}"
    assert not left_port, f"端口仍被占用（netstat）：{left_port}"
    assert not sup.pid_file().exists(), "PID 文件未清理"
    print(f"PASS 1 stop 彻底结束进程，耗时 {dt:.1f}s，无残留（这正是 wmic 曾经失手的地方）")

    # 3) 启动：端口刚释放，必须能占回来
    t0 = time.time()
    assert sup.start(), "stop 之后 start 失败"
    dt = time.time() - t0
    st = sup.status()
    assert st["running"] and st["owned"], st
    assert st["pid"] and ps._pid_alive(st["pid"]), f"PID 文件与实际进程不符：{st}"
    print(f"PASS 2 start 就绪，耗时 {dt:.1f}s，PID={st['pid']}，backend={st['backend']}")

    # 4) 幂等：已在线再 start 应立即返回且不新开进程
    before = set(ps._pids_by_name())
    t0 = time.time()
    assert sup.start() is True
    assert time.time() - t0 < 2.0, "已在线的 start 不该阻塞等待"
    assert set(ps._pids_by_name()) == before, "重复 start 多开了进程"
    print("PASS 3 start 幂等，未多开进程")

    # 5) restart：换一个 PID，且中途不出现两份并存
    old_pid = sup.status()["pid"]
    t0 = time.time()
    assert sup.restart(), "restart 失败"
    new_pid = sup.status()["pid"]
    assert new_pid and new_pid != old_pid, f"restart 后 PID 未变：{old_pid} → {new_pid}"
    assert len(ps._pids_by_name()) == 1, f"restart 后存在多份引擎：{ps._pids_by_name()}"
    print(f"PASS 4 restart 成功，PID {old_pid} → {new_pid}，耗时 {time.time() - t0:.1f}s")

    show("收尾", sup)
    print("ALL_SUPERVISOR_E2E_OK（引擎保持运行，供后续 e2e 复用）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
