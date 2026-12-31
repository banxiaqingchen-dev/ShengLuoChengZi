"""whisper-server HTTP 客户端（infra 层）。

职责：本模块是全工程唯一与 whisper-server 通信的地方。

★ 时序契约（血泪教训，勿删）：
  transcribe() 内部的 requests.post 是【阻塞】的，整个 GPU 推理期间不会返回。
  因此调用方必须在调用本函数【之前】就把任务状态写成 inferring 并记下起始时间，
  否则推理期间前端进度条会一直停在上一个值（旧版卡 10% 的根因）。

做成类是为了 T0.5 的双实例（批量 8080 / 实时 8081）能各持一个客户端。
禁止 import gradio / services / ui。
"""
from __future__ import annotations

import os
import socket
import threading
import time
import wave
import logging
from typing import Optional

import requests

from app.core.models import TranscribeOptions
from app.infra.config_store import get_config
from app.infra.net import requests_session

__all__ = [
    "WhisperClient", "EngineUnavailable", "EngineTimeout", "EngineError",
    "batch_client",
]

_log = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 900
# 每 1 秒音频给多少秒推理时间。CPU 跑 large-v3-turbo-q8 这类重模型时，
# 实测可能接近或超过音频时长本身，固定 10 分钟超时会把 20 分钟素材误判为失败。
TIMEOUT_PER_AUDIO_SEC = 3.0
TIMEOUT_FLOOR_SEC = 900


class EngineError(RuntimeError):
    """引擎调用失败的基类。"""


class EngineUnavailable(EngineError):
    """连不上 whisper-server（未启动 / 端口不通）。"""


class EngineTimeout(EngineError):
    """推理超时。"""


class WhisperClient:
    def __init__(self, host: Optional[str] = None, port: Optional[int] = None,
                 timeout: Optional[int] = None) -> None:
        cfg = get_config()
        self.host = host or cfg.get("server.host", "127.0.0.1")
        self.port = int(port or cfg.get("server.batch_port", 8080))
        self.timeout = int(timeout or cfg.get("server.timeout_sec", 0) or DEFAULT_TIMEOUT)
        # 引擎在本机：会话必须无视系统代理，否则开了代理时 /inference 会被代理
        # 接管并回 404（实测故障）。同时复用连接，省掉每次推理的握手开销。
        self._session = requests_session(f"http://{self.host}:{self.port}")

    # ── 探活 ────────────────────────────────────────────
    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def health(self, timeout: float = 1.0) -> bool:
        """端口探活。用裸 socket 而非 HTTP：whisper-server 的 /health
        在部分构建上不存在，而端口通不通才是我们真正关心的。"""
        s = socket.socket()
        s.settimeout(timeout)
        try:
            s.connect((self.host, self.port))
            return True
        except OSError:
            return False
        finally:
            s.close()

    # ── 推理 ────────────────────────────────────────────
    def _timeout_for(self, wav_path: str) -> int:
        """按音频实际时长给超时，下限 15 分钟。配置值仍作为最低保障。"""
        base = max(self.timeout, TIMEOUT_FLOOR_SEC)
        try:
            with wave.open(wav_path, "rb") as w:
                sr = w.getframerate() or 16000
                duration = w.getnframes() / float(sr)
            return max(base, int(duration * TIMEOUT_PER_AUDIO_SEC))
        except Exception:  # noqa: BLE001 读不到时长时退回配置值
            return base

    def transcribe(self, wav_path: str, options: TranscribeOptions) -> dict:
        """阻塞式转写，返回 verbose_json 原始字典（含 text 与 segments）。

        固定请求 verbose_json：一次拿到带时间戳的完整分段，
        txt / srt / vtt / json 全部在本地由 core.formats 派生，
        切换输出格式永远不需要重新调用引擎。
        """
        timeout = self._timeout_for(wav_path)
        data = {
            "language": options.language or "auto",
            "response_format": "verbose_json",
            "temperature": str(options.temperature),
            "translate": "true" if options.translate else "false",
        }
        if options.initial_prompt:
            data["prompt"] = options.initial_prompt

        resp = self._post_inference(wav_path, data, timeout)

        if resp.status_code != 200:
            raise EngineError(f"转写引擎返回 HTTP {resp.status_code}：{resp.text[:200]}")
        try:
            return resp.json()
        except ValueError as e:
            raise EngineError(f"转写引擎返回了非 JSON 内容：{resp.text[:200]}") from e

    def _post_inference(self, wav_path: str, data: dict, timeout: int):
        """发推理请求。读超时自己数：requests 的读超时走墙上时间，模型在慢机器上
        跑大文件时容易把好好的任务判成超时，这里按线程存活与否逐 0.2 秒扣减预算。
        """
        box: dict = {}

        def _do() -> None:
            try:
                with open(wav_path, "rb") as f:
                    box["r"] = self._session.post(
                        f"{self.base_url}/inference",
                        files={"file": (os.path.basename(wav_path), f, "audio/wav")},
                        data=data,
                        timeout=(10, None),
                    )
            except BaseException as e:  # noqa: BLE001 线程里只能自己记下来
                box["e"] = e

        t = threading.Thread(target=_do, daemon=True, name="whisper-infer")
        t.start()
        left = float(timeout)
        last = time.time()
        while t.is_alive():
            time.sleep(0.2)
            now = time.time()
            left -= now - last
            last = now
            if left <= 0:
                raise EngineTimeout(
                    f"转写超时（超过 {timeout // 60} 分钟）。CPU 跑大型模型可能较慢，"
                    "可换用精准转写千问模型，或先切到 GPU 后端。")
        t.join()
        e = box.get("e")
        if isinstance(e, requests.ConnectionError):
            raise EngineUnavailable(
                "无法连接转写服务（whisper-server）。请确认已启动后端。") from e
        if isinstance(e, requests.Timeout):
            raise EngineTimeout(
                f"转写超时（超过 {timeout // 60} 分钟），恢复后仍未返回。") from e
        if isinstance(e, BaseException):
            raise EngineError(f"转写请求失败：{e}") from e
        return box["r"]


_batch: Optional[WhisperClient] = None


def batch_client() -> WhisperClient:
    """批量转写用的共享客户端（端口取 server.batch_port）。"""
    global _batch
    if _batch is None:
        _batch = WhisperClient()
    return _batch
