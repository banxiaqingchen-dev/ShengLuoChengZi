"""本地回环与系统代理的处理（infra 层）。

★ 为什么要这个模块（血泪教训）：
  Windows 上只要 `HKCU\\...\\Internet Settings` 里 ProxyEnable=1，Python 的
  requests / urllib 就会**把 127.0.0.1 的请求也交给代理**（ProxyOverride 里没写
  回环地址时）。实测后果：
    · start.py 探测前端 7860 → 代理回 404 → 误报「前端启动超时」
    · whisper_client 调 8080/inference → 代理回 404 → 转写直接失败
  访问本机服务的请求必须显式绕过代理，访问外网的请求（模型下载、云端 LLM）
  则要保留系统代理。两类请求共用同一份代码，所以统一收在这一个模块里判断。

约定：
  · 回环地址：127.0.0.0/8、::1、localhost、0.0.0.0、本机私有网段以外的显式 loopback
  · 外部地址：一律走系统默认（不做任何干预）
"""
from __future__ import annotations

import ipaddress
import urllib.parse
import urllib.request

__all__ = [
    "is_loopback_host",
    "is_loopback_url",
    "local_opener",
    "proxies_for_url",
    "requests_session",
]

_LOOPBACK_NAMES = {"localhost", "localhost.localdomain", "ip6-localhost"}


def is_loopback_host(host: str) -> bool:
    """判断主机名是否为本地回环。"""
    if not host:
        return False
    h = host.strip().strip("[]").lower()
    if h in _LOOPBACK_NAMES:
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False
    return ip.is_loopback or h == "0.0.0.0"


def is_loopback_url(url: str) -> bool:
    """判断 URL 是否指向本机（含无 scheme 的 host:port 写法）。"""
    if not url:
        return False
    text = url.strip()
    if "://" not in text:
        text = "//" + text
    try:
        parsed = urllib.parse.urlparse(text)
    except ValueError:
        return False
    return is_loopback_host(parsed.hostname or "")


def local_opener() -> urllib.request.OpenerDirector:
    """返回一个不走任何代理的 urllib opener，专供本地回环探测使用。"""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def proxies_for_url(url: str) -> dict | None:
    """给 requests 用的 proxies 参数：回环地址返回禁用代理的字典，外部地址返回 None。"""
    if is_loopback_url(url):
        return {"http": None, "https": None, "ftp": None}
    return None


def requests_session(url: str = "", **kwargs):
    """按目标 URL 构造 requests.Session。

    回环目标：trust_env=False，彻底不读系统代理与环境变量。
    外部目标：保持默认（trust_env=True），沿用系统代理。
    """
    import requests

    session = requests.Session(**kwargs)
    if not url or is_loopback_url(url):
        session.trust_env = False
    return session
