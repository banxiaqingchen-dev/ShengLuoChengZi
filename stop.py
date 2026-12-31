"""开发态停止器：停掉声落成字的前端、后端与引擎，并确认端口全部释放。

用法：
    D:\\Whisper\\stop-whisper.bat        （双击运行）
    web\\venv\\Scripts\\python.exe stop.py （直接运行）

与打包态（app/desktop.py 窗口关闭）共用 app/infra/shutdown_cleanup.py 的同一套判定，
这里只负责「按开发态口径跑一遍 + 清 PID 文件 + 打印结果」。

退出码：0 = 端口与进程都干净；1 = 仍有残留（明细会打印）。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.infra import shutdown_cleanup as cleanup


def main() -> int:
    print("[声落成字] 正在停止前端、后端与引擎 …")
    result = cleanup.stop_all(root=ROOT, wait_sec=8.0)
    print(cleanup.report(result))

    gone = cleanup.clear_engine_pid_files(ROOT)
    if gone:
        print("  已清理 PID 文件：" + "，".join(gone))

    if result.get("clean"):
        print("[声落成字] 已全部停止，相关端口已释放。")
        return 0

    print("[声落成字] 仍有残留，见上面「占用 / 未结束」明细。")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
