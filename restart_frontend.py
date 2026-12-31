# -*- coding: utf-8 -*-
r"""仅重启网页服务（默认 7860），不动 whisper-server 引擎（8080）。

用法：
    run_frontend.bat                                        （双击运行）
    web\venv\Scripts\python.exe restart_frontend.py          （直接运行）

改造说明：早期版本这里是「重启 Gradio 前端」，自带一套 netstat + taskkill 的
杀进程实现，路径也写死在脚本里。前端早已换成 Vue + FastAPI（gradio 已从
依赖里摘掉），进程判定统一收在 app/infra/shutdown_cleanup.py，启动动作用
app/infra/dev_launcher.py，这里不再重复实现任何一份。

退出码：0 = 网页服务已就绪；1 = 失败（明细会打印）。
"""
from __future__ import annotations

import sys
import time

# 控制台代码页可能是 GBK，日志里的符号会让 print 抛 UnicodeEncodeError，
# 把重启流程打断在半路。降级成 ?，绝不阻断。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except Exception:  # noqa: BLE001
        pass
del _stream

from app.infra import dev_launcher  # noqa: E402
from app.infra import shutdown_cleanup as cleanup  # noqa: E402

ROOT = dev_launcher.repo_root()


def main() -> int:
    from app.infra import process_supervisor as ps

    port = dev_launcher.ui_port()
    engine = dev_launcher.engine_port(ps.supervisor())
    url = dev_launcher.web_url(port)

    print(f"[声落成字] 重启网页服务（端口 {port}），引擎（端口 {engine}）保持不动 …")

    # 只清网页服务这一个端口：ports=[port] 缩小范围，include_dev=False 与
    # include_engines=False 保证不会顺手把引擎和 vite dev 一起端掉。
    result = cleanup.stop_all(root=str(ROOT), ports=[port], wait_sec=8.0,
                              include_dev=False, include_engines=False)
    print(cleanup.report(result))

    if result.get("left_ports"):
        print("[声落成字] 端口没有释放，放弃重启。先跑 stop-whisper.bat 清干净再试。")
        return 1

    started = dev_launcher.start_web_service(root=str(ROOT), port=port, timeout=60.0)
    if not started:
        return 1

    print(f"[声落成字] 网页服务已就绪：{url}")
    if not ps.supervisor().is_running():
        print("[声落成字] 提醒：引擎没在跑，需要转写请在界面里点「启动服务」。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
