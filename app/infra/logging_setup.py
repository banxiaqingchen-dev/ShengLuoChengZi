"""统一日志（infra 层）。

设计要点：
1. 配置 root logger。旧版只给 "whisper_studio" 挂 handler 并设 propagate=False，
   而全项目模块都用 logging.getLogger(__name__)，日志向 root 传播后被丢弃，
   这就是运行时一条日志都查不到的原因。
2. 两个文件：app.log 滚动保存全部历史，session.log 每次启动覆盖、只含本次运行，
   排查问题时不用从历史里翻。
3. 所有运行入口（浏览器模式 / dev 重载 / 桌面窗 / 打包 exe）共用同一套配置。
4. uvicorn 默认会用 dictConfig 清空 root handlers，调用方必须传 log_config=None。

路径统一在 data/logs/ 下，可用 log_file() 或 /api/logs 查询。
"""
from __future__ import annotations

import logging
import os
import sys
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

from app.infra import paths

__all__ = [
    "setup_logging", "get_logger", "log_file", "session_start",
    "session_end", "LOG_ROOT",
]

LOG_ROOT = "app"
_CONFIGURED = False
_SESSION_FILE: Path | None = None


def log_file() -> Path:
    """本次会话日志路径。"""
    return _SESSION_FILE or (paths.logs_dir() / "session.log")


def app_log_file() -> Path:
    """滚动全量日志路径。"""
    return paths.logs_dir() / "app.log"


def _read_conf():
    """延迟读取配置，避免导入期副作用。"""
    level, max_bytes, backup_count = "INFO", 5 * 1024 * 1024, 5
    try:
        from app.infra.config_store import get_config

        cfg = get_config()
        level = str(cfg.get("logging.level", level) or level)
        max_bytes = int(cfg.get("logging.max_bytes", max_bytes) or max_bytes)
        backup_count = int(cfg.get("logging.backup_count", backup_count) or backup_count)
    except Exception:  # noqa: BLE001 配置不可用时用保守默认值
        pass
    return level, max_bytes, backup_count


def setup_logging(level: str | None = None,
                  max_bytes: int | None = None,
                  backup_count: int | None = None) -> logging.Logger:
    """配置 root logger。重复调用只生效一次，返回 root。"""
    global _CONFIGURED, _SESSION_FILE

    root = logging.getLogger()
    if _CONFIGURED:
        return root

    cfg_level, cfg_bytes, cfg_backups = _read_conf()
    level = level or cfg_level
    max_bytes = max_bytes or cfg_bytes
    backup_count = backup_count or cfg_backups

    root.setLevel(getattr(logging, str(level).upper(), logging.INFO))
    fmt = logging.Formatter(
        "%(asctime)s | %(levelname)-7s | %(name)-28s | %(message)s",
        "%Y-%m-%d %H:%M:%S",
    )

    # 控制台。无窗口打包态下 stderr 已由 main._ensure_standard_streams 兜底到
    # devnull，写它不会抛异常。
    ch = logging.StreamHandler(sys.stderr)
    ch.setFormatter(fmt)
    root.addHandler(ch)

    try:
        d = paths.logs_dir()
        d.mkdir(parents=True, exist_ok=True)

        fh = RotatingFileHandler(app_log_file(), maxBytes=max_bytes,
                                 backupCount=backup_count, encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)

        # 本次运行单独一份，启动时覆盖
        _SESSION_FILE = d / "session.log"
        sh = logging.FileHandler(_SESSION_FILE, mode="w", encoding="utf-8")
        sh.setFormatter(fmt)
        root.addHandler(sh)
    except Exception:  # noqa: BLE001 目录不可写时退回仅控制台，不让程序起不来
        pass

    # 前端每秒轮询会产生大量访问日志，压低到 WARNING 避免刷屏；
    # uvicorn.error 仍按 INFO 写入文件。
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.error").propagate = True

    _CONFIGURED = True
    return root


def get_logger(name: str | None = None) -> logging.Logger:
    """取 logger。默认返回应用 logger，显式名字时按原名返回。"""
    return logging.getLogger(name or LOG_ROOT)


def session_start(version: str, mode: str, host: str, port: int,
                  extra: dict | None = None) -> None:
    """写会话横幅。只要进程起来就必然留痕，包含定位问题所需的关键信息。"""
    log = logging.getLogger(LOG_ROOT)
    log.info("=" * 78)
    log.info("声落成字 v%s 启动 | PID %d | %s | http://%s:%d",
             version, os.getpid(), mode, host, port)
    log.info("时间 %s | 会话日志 %s | 全量日志 %s",
             datetime.now().strftime("%Y-%m-%d %H:%M:%S"), log_file(), app_log_file())
    if extra:
        log.info("关键配置 %s", " | ".join(f"{k}={v}" for k, v in extra.items()))
    log.info("=" * 78)


def session_end(reason: str = "正常退出") -> None:
    """写会话结束标记，便于区分崩溃退出与主动关闭。"""
    log = logging.getLogger(LOG_ROOT)
    log.info("-" * 78)
    log.info("会话结束 | %s | PID %d | %s",
             reason, os.getpid(), datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    log.info("-" * 78)
    for h in logging.getLogger().handlers:
        try:
            h.flush()
        except Exception:  # noqa: BLE001
            pass
