"""跨进程复现：子进程拉起引擎并退出（引擎成为孤儿），主进程（新解释器）调用 stop。"""
import sys, subprocess, time, os
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
from app.infra import process_supervisor as ps

# A) 子进程拉起引擎后退出
codeA = (
    f"import sys; sys.path.insert(0, {_ROOT!r});"
    "from app.infra import process_supervisor as ps;"
    "s = ps.ProcessSupervisor();"
    "s.start(wait_sec=60);"
    "print('A_ENGINE_PID', s.status()['pid']);"
)
print("[spawn A] 启动引擎子进程 ...")
r = subprocess.run([sys.executable, "-c", codeA],
                   capture_output=True, text=True)
print(r.stdout.strip(), r.stderr.strip()[-200:])
time.sleep(1.0)

# B) 新进程视角
b = ps.ProcessSupervisor()
print("[B] running =", b.is_running(),
      "pidfile_exists =", b.pid_file().exists(),
      "read_pid =", b._read_pid())
print("[B] pids_by_name =", ps._pids_by_name(), "pids_by_port =", ps._pids_by_port(b.port))

ok = b.stop()
print("[B] stop() ->", ok, "running =", b.is_running(), "pidfile_exists =", b.pid_file().exists())

# 手动尝试删除并捕获异常
pf = b.pid_file()
if pf.exists():
    try:
        pf.unlink()
        print("[B] 手动 unlink 成功，文件已删")
    except Exception as e:
        print("[B] 手动 unlink 抛错：", repr(e))
    print("[B] 之后 pidfile_exists =", pf.exists())
