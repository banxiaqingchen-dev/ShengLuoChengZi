"""桌面窗模式（P4）。

用 pywebview 开独立窗口，内部在后台线程跑 uvicorn。相比浏览器打开有三个好处：
1. 无地址栏、独立任务栏图标，观感是桌面应用；
2. 可用原生文件对话框拿到本地文件的真实路径，实现「选完即用」，
   彻底免去「上传一份副本」或「手动粘贴路径」；
3. 窗口关闭即退出，不会留下没人管的进程。

pywebview 在本机走 EdgeChromium（WebView2 Runtime 已装 v156），
缺失时它会自行回退到 MSHTML，届时界面样式可能异常，日志里会有提示。
"""
from __future__ import annotations

import logging
import os
import re
import socket
import sys
import tempfile
import threading
import time
import urllib.request

import webview

_log = logging.getLogger(__name__)

# WebView2 Runtime 的注册表键（Edge 更新器维护）。32 位与 64 位两种视图都要查：
# 64 位系统上 Evergreen bootstrapper 可能写 WOW6432Node，也可能写原生视图。
_WEBVIEW2_KEYS = (
    r"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients"
    r"\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}",
    r"SOFTWARE\Microsoft\EdgeUpdate\Clients"
    r"\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}",
)
_WEBVIEW2_URL = "https://go.microsoft.com/fwlink/p/?LinkId=2124703"


def has_webview2() -> bool:
    """检测系统是否已安装 WebView2 Runtime。

    这是唯一无法随包分发的依赖：它是操作系统级组件，需要独立安装。
    Win11 与较新的 Win10 一般自带；缺失时 pywebview 会退回 MSHTML（IE 内核），
    界面样式与 JS 特性都会出问题，因此需要提前检测并明确告知用户。

    判定口径与 `build/installer.iss` 的 `KeyHasPv()` 一致：`pv` 必须存在且
    非空、非 `0.0.0.0`。只查键存在会把空壳键当成已装，那是最容易踩的误判。
    """
    import winreg

    for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for key in _WEBVIEW2_KEYS:
            try:
                with winreg.OpenKey(root, key) as k:
                    pv, _ = winreg.QueryValueEx(k, "pv")
            except OSError:
                continue
            if isinstance(pv, bytes):
                pv = pv.decode("ascii", "ignore")
            if pv and pv != "0.0.0.0":
                return True
    return False


def warn_missing_webview2() -> bool:
    """提示缺少 WebView2，并询问是否现在打开下载页（不依赖 tkinter）。

    返回 True 表示已为用户打开官方下载页。下载页是 Evergreen Bootstrapper，
    约 2MB，装好后重新启动本程序即可。
    """
    import ctypes

    msg = (
        "未检测到 Microsoft Edge WebView2 运行时。\n\n"
        "声落成字的桌面窗口依赖它渲染界面。缺少时窗口可能显示"
        "为旧版 IE 内核样式，甚至空白。\n\n"
        "点“是”打开官方下载页（约 2MB），装好后重新启动本程序。\n"
        "点“否”继续启动，但界面可能一片空白。\n\n"
        f"{_WEBVIEW2_URL}"
    )
    try:
        # MB_YESNO(4) | MB_ICONWARNING(0x30) | MB_SETFOREGROUND(0x10000)
        ret = ctypes.windll.user32.MessageBoxW(
            None, msg, "缺少 WebView2 运行时", 0x04 | 0x30 | 0x10000
        )
        if ret == 6:  # IDYES
            ctypes.windll.shell32.ShellExecuteW(
                None, "open", _WEBVIEW2_URL, None, None, 1
            )
            _log.warning("已打开 WebView2 下载页：%s", _WEBVIEW2_URL)
            return True
    except Exception:  # noqa: BLE001
        _log.error("缺少 WebView2 运行时：%s", _WEBVIEW2_URL)
    return False


# 原生对话框的文件类型过滤（Windows 格式：描述|通配符）
_MEDIA_FILTERS = (
    "媒体文件 (*.mp4;*.mkv;*.mov;*.avi;*.wmv;*.flv;*.mp3;*.wav;*.m4a;*.flac;*.aac;*.ogg)",
    "所有文件 (*.*)",
)


class DesktopApi:
    """暴露给前端的 JS 接口，调用方式 `window.pywebview.api.xxx()`。

    提供三个原生对话框能力：单选文件、多选文件、选文件夹。
    这些是浏览器环境下拿不到的信息（`<input type=file>` 只给 File 对象，无路径）。
    """

    def __init__(self) -> None:
        self._window: "webview.Window | None" = None

    def bind(self, window: "webview.Window") -> None:
        self._window = window

    def choose_media_file(self) -> str:
        """弹原生打开对话框，返回选中文件绝对路径；用户取消时返回空串。"""
        if self._window is None:
            return ""
        try:
            result = self._window.create_file_dialog(
                webview.OPEN_DIALOG, allow_multiple=False, file_types=_MEDIA_FILTERS
            )
        except Exception as e:  # noqa: BLE001
            _log.warning("原生文件对话框打开失败：%s", e)
            return ""
        if not result:
            return ""
        if isinstance(result, (list, tuple)):
            return str(result[0]) if result else ""
        return str(result)

    def choose_media_files(self) -> list[str]:
        """弹原生打开对话框（多选），返回选中文件的绝对路径列表；用户取消时返回空列表。

        批量页一次加多个文件用这个，不要改上面的单选方法：媒体页依赖单选语义。
        """
        if self._window is None:
            return []
        try:
            result = self._window.create_file_dialog(
                webview.OPEN_DIALOG, allow_multiple=True, file_types=_MEDIA_FILTERS
            )
        except Exception as e:  # noqa: BLE001
            _log.warning("原生多选对话框打开失败：%s", e)
            return []
        if not result:
            return []
        if isinstance(result, (list, tuple)):
            return [str(x) for x in result if x]
        return [str(result)]

    def choose_media_folder(self) -> str:
        """弹原生文件夹选择框，返回目录绝对路径；用户取消时返回空串。

        只返回目录本身，展开哪一层由后端 /batch/scan 决定（不递归子目录）。
        """
        if self._window is None:
            return ""
        try:
            result = self._window.create_file_dialog(webview.FOLDER_DIALOG)
        except Exception as e:  # noqa: BLE001
            _log.warning("原生文件夹对话框打开失败：%s", e)
            return ""
        if not result:
            return ""
        if isinstance(result, (list, tuple)):
            return str(result[0]) if result else ""
        return str(result)


def _work_area() -> "tuple[int, int, int, int] | None":
    """取主屏可用工作区 (x, y, 宽, 高)，已扣除任务栏。

    窗口高度若按屏幕物理高度给（例如 920 于 960 的屏），底边会落进任务栏
    所在的那 48px：任务栏始终置顶，压住的部分既看不见也点不到，页面滚到最底
    也露不出来。所以窗口尺寸必须以工作区为准，而不是屏幕分辨率。
    """
    try:
        import ctypes
        from ctypes import wintypes

        class _Rect(ctypes.Structure):
            _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG),
                        ("right", wintypes.LONG), ("bottom", wintypes.LONG)]

        spi_get_work_area = 0x0030
        rect = _Rect()
        ok = ctypes.windll.user32.SystemParametersInfoW(
            spi_get_work_area, 0, ctypes.byref(rect), 0
        )
        if not ok:
            return None
        width = int(rect.right - rect.left)
        height = int(rect.bottom - rect.top)
        if width <= 0 or height <= 0:
            return None
        return int(rect.left), int(rect.top), width, height
    except Exception:  # noqa: BLE001
        return None


def _pick_port(preferred: int) -> int:
    """优先用配置端口；被占用则让系统分配一个空闲端口。"""
    for port in (preferred, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return s.getsockname()[1]
            except OSError:
                continue
    raise RuntimeError("找不到可用端口")


def _proc_age() -> float:
    """本进程从被创建到现在过了多少秒（-1 表示取不到）。

    用来把「双击到出画面」拆开：进到 run() 时进程已经跑了这么久，
    这段就是 bootloader 解包 + 解释器初始化 + 一路 import 的成本，
    不测出来就只能瞎猜该往哪优化。
    """
    try:
        import ctypes
        from ctypes import wintypes

        class FILETIME(ctypes.Structure):
            _fields_ = [("dwLowDateTime", wintypes.DWORD),
                        ("dwHighDateTime", wintypes.DWORD)]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        # 不写 argtypes，进程句柄会按默认 c_int 传，64 位下被截断，
        # 取到的时间是垃圾值（表现为恒定 -1.00s）。
        k32.GetProcessTimes.restype = wintypes.BOOL
        k32.GetProcessTimes.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(FILETIME), ctypes.POINTER(FILETIME),
            ctypes.POINTER(FILETIME), ctypes.POINTER(FILETIME)]
        created = FILETIME()
        exited = FILETIME()
        kernel = FILETIME()
        user = FILETIME()
        ok = k32.GetProcessTimes(k32.GetCurrentProcess(),
                                 ctypes.byref(created), ctypes.byref(exited),
                                 ctypes.byref(kernel), ctypes.byref(user))
        if not ok:
            return -1.0
        born = (created.dwHighDateTime << 32) | created.dwLowDateTime
        now = int((time.time() + 11644473600) * 10_000_000)
        return max(0.0, (now - born) / 1e7)
    except Exception:  # noqa: BLE001
        return -1.0


def _wait_ready(url: str, timeout: float = 25.0) -> bool:
    """等后端健康检查通过，避免窗口先于服务加载出空白页。

    本地回环探测绕过系统代理，否则 127.0.0.1 会被 Windows 代理设置接管而误判未就绪。
    """
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with opener.open(f"{url}/api/health", timeout=1.5):
                return True
        except Exception:  # noqa: BLE001
            time.sleep(0.2)
    return False


def _splash_badge_uri() -> str:
    """把程序自身的 app_icon.ico 转成 data URI，给启动页当徽章。

    启动页的图标必须和软件图标是同一张图：手抄一份矢量图，改一次图标
    就得同步一次，迟早走样（三角跑出卡片那种）。直接读图标源，读不到
    才回落到 _LOADING_HTML 里内置的那份矢量图。
    """
    try:
        import base64
        import io
        from pathlib import Path

        from PIL import Image
    except Exception:
        return ""
    bases = []
    mei = getattr(sys, "_MEIPASS", None)
    if mei:
        bases.append(Path(mei))
    here = Path(__file__).resolve().parent
    bases.extend([here.parent, here])
    cands = []
    for base in bases:
        cands.extend([base / "assets" / "app_icon.ico", base / "app_icon.ico",
                      base / "whisper.ico"])
    for path in cands:
        try:
            if not path.is_file():
                continue
            im = Image.open(path)
            sizes = sorted(im.info.get("sizes") or [], key=lambda s: s[0])
            if sizes:
                im.size = sizes[-1]
            im = im.convert("RGBA")
            buf = io.BytesIO()
            im.save(buf, "PNG")
            return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
        except Exception:
            continue
    return ""


_BADGE_RE = re.compile(r'(<div class="badge">)(.*?)(</div>)', re.S)


def _splash_html() -> str:
    """启动页 HTML：拿得到真实图标就替换掉内置矢量图。"""
    uri = _splash_badge_uri()
    if not uri:
        return _LOADING_HTML
    return _BADGE_RE.sub(
        lambda m: '%s<img src="%s" alt="">%s' % (m.group(1), uri, m.group(3)),
        _LOADING_HTML, count=1)


_LOADING_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>声落成字</title>
<style>
html,body{height:100%;margin:0;background:#F7F8FC;overflow:hidden;
font-family:"Microsoft YaHei UI","Segoe UI",sans-serif;-webkit-user-select:none;user-select:none}
#splash{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;
background:#F7F8FC}
.box{display:flex;flex-direction:column;align-items:center;gap:16px}
/* 徽章就是软件本体图标：蓝底圆角 + 白卡片 + 播放三角 + 两条字幕线，
   与 logo.svg / app_icon.ico 同源，不再手绘一套近似图形。 */
.badge{width:88px;height:88px;border-radius:22px;overflow:hidden;
box-shadow:0 10px 28px rgba(37,99,235,.26)}
.badge svg,.badge img{display:block;width:100%;height:100%}
.t{font-size:15px;color:#3A3D4A;letter-spacing:.5px}
.s{font-size:12px;color:#9AA0B0}
.bar{width:180px;height:4px;border-radius:2px;background:#E4E7F2;overflow:hidden}
.bar i{display:block;height:100%;width:42%;border-radius:2px;background:#2563EB;
animation:run 1.1s ease-in-out infinite}
@keyframes run{0%{transform:translateX(-110%)}100%{transform:translateX(340%)}}
</style></head><body>
<div id="splash"><div class="box">
  <div class="badge"><svg viewBox="0 0 1024 1024" xmlns="http://www.w3.org/2000/svg">
    <defs><linearGradient id="slBg" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#3B82F6"/><stop offset="1" stop-color="#2563EB"/>
    </linearGradient></defs>
    <rect width="1024" height="1024" rx="252" fill="url(#slBg)"/>
    <rect x="226" y="232" width="572" height="560" rx="92" fill="#FFFFFF"/>
    <g transform="translate(508 452)"><g>
      <animateTransform attributeName="transform" type="scale" values="1;1.16;1"
        keyTimes="0;0.45;1" dur="1.8s" repeatCount="indefinite"/>
      <path d="M-104 -110 L104 0 L-104 110 Z" fill="#2563EB"/>
    </g></g>
    <rect x="352" y="626" width="320" height="52" rx="26" fill="#2563EB">
      <animate attributeName="width" values="320;168;320" keyTimes="0;0.45;1"
        dur="2.4s" repeatCount="indefinite"/>
      <animate attributeName="opacity" values="1;0.82;1" dur="2.4s" repeatCount="indefinite"/>
    </rect>
    <rect x="352" y="706" width="214" height="52" rx="26" fill="#2563EB">
      <animate attributeName="width" values="214;306;214" keyTimes="0;0.5;1"
        dur="2.4s" begin="0.35s" repeatCount="indefinite"/>
    </rect>
  </svg></div>
  <div class="t">声落成字 正在启动</div>
  <div class="bar"><i></i></div>
  <div class="s">正在加载转写引擎与模型，请稍等</div>
</div></div>
</body></html>"""


def run(host: str = "127.0.0.1", preferred_port: int = 7860,
        width: int = 1440, height: int = 920, debug: bool = False) -> int:
    """启动桌面窗，阻塞到窗口关闭。

    窗口不等后端：先把带 logo 的启动页弹出来，后端在这一页背后加载，
    就绪后再切到主界面。以前先等后端 health 通过才建窗，用户双击后
    有好几秒什么都看不到，容易被当成没打开。
    """
    # uvicorn 不在这里 import：它要一秒内的十分之几秒，而这段时间全算在
    # 「双击到窗口出现」里。挪到 _serve 线程，跟后端模块一起加载。
    from app import __version__

    if not has_webview2():
        _log.warning("未检测到 WebView2 Runtime，界面渲染可能异常")
        warn_missing_webview2()

    # WebView2 的浏览器子进程会继承本进程的环境变量。PyInstaller 打出来的
    # 程序把自身目录塞进了 PATH，msedgewebview2.exe 按 PATH 找依赖时就会
    # 撞上包里那份 vcruntime / libEGL，起来几秒就崩，日志里只留一句
    # "browser process crashed"，界面停在启动页再整片白掉。
    # 所以建窗之前先把自身目录从 PATH 里摘掉，PYTHON* 那几个也一并清掉。
    _sanitize_child_env()

    # 清场与挑端口都挪到窗口之后：清场最坏要等 6 秒，如果顶在窗口前面，
    # 用户双击后就是一片死寂，很容易当成没打开。现在先出启动页，后台再清。

    # 单实例：连点图标时不该起第二个进程。多开除了多占一份 400MB 运行时，
    # 还会让后起的实例跑去清场，把先起的实例的引擎与端口一起收走。
    # 任何异常都放行，绝不因为这道锁把用户挡在门外。
    _hold = _claim_single_instance(f"声落成字 {__version__}")
    if _hold == "another":
        global _HANDED_OFF
        _HANDED_OFF = True
        # 已有实例的窗口已经叫到前面了，启动窗没必要多留一秒
        _close_splash()
        return 0

    # 按可用工作区收缩窗口：高度不得越进任务栏，位置在主屏工作区内居中。
    work = _work_area()
    if work:
        work_x, work_y, work_w, work_h = work
        width = min(width, max(960, work_w - 32))
        height = min(height, max(600, work_h - 32))
        pos_x = work_x + max(0, (work_w - width) // 2)
        pos_y = work_y + max(0, (work_h - height) // 2)
    else:
        pos_x = pos_y = None

    api = DesktopApi()
    window = webview.create_window(
        f"声落成字 {__version__}",
        html=_splash_html(),
        js_api=api,
        width=width,
        height=height,
        x=pos_x,
        y=pos_y,
        min_size=(1080, 680),
        text_select=True,
    )
    api.bind(window)
    # 更新安装要用：先把桌面窗关掉，主流程才会走完 server 收尾与退出清理。
    global _WINDOW
    _WINDOW = window

    state: dict = {"server": None, "loaded": False}

    def _serve() -> None:
        """窗口已经在转圈了，这里只负责把后端拉起来再切页。"""
        t0 = time.perf_counter()
        # 启动前清场：上次没退干净时旧实例仍占着 7860 / 8080，_pick_port 只能退到
        # 随机端口，用户存下的地址就失效了。这里在后台做，窗口早已显示启动页。
        # 清场放进线程，和下面那步「加载 FastAPI 应用」并行 —— 那步要 import
        # 一整套路由与模型，单独就要一秒多，串着做等于白等。
        cleanup_done = threading.Event()
        cleanup_cost = [0.0]

        def _cleanup_worker() -> None:
            t = time.perf_counter()
            try:
                _pre_start_cleanup()
            except Exception:  # noqa: BLE001
                _log.exception("启动前清理异常，继续启动")
            finally:
                cleanup_cost[0] = time.perf_counter() - t
                cleanup_done.set()

        threading.Thread(target=_cleanup_worker, daemon=True).start()

        import uvicorn

        try:
            from app.api.server import app as fastapi_app
        except Exception:  # noqa: BLE001
            _log.exception("后端模块加载失败")
            _close_splash()
            return
        import_cost = time.perf_counter() - t0

        # 挑端口必须等清场落地：旧实例还占着 7860 时先挑会退到随机端口。
        cleanup_done.wait(timeout=8.0)
        port = _pick_port(preferred_port)
        url = f"http://{host}:{port}"
        server = uvicorn.Server(
            uvicorn.Config(fastapi_app, host=host, port=port, log_level="warning",
                           access_log=False, log_config=None)
        )
        state["server"] = server
        threading.Thread(target=server.run, daemon=True).start()
        if not _wait_ready(url, timeout=60.0):
            _log.error("后端在 60 秒内未就绪，界面可能显示空白页")
        ready_cost = time.perf_counter() - t0
        # pywebview 的 load_url / evaluate_js 都挂在窗口 shown 事件上，只等 20 秒。
        # 首次安装时 WebView2 初始化叠上 400MB 目录的杀软扫描，超过 20 秒很常见，
        # 一超时就抛 Main window failed to start，切页整个作废、界面停在启动页。
        # 这里先按长超时把窗口等出来，再切页就不会被那 20 秒卡死。
        shown_ok = _wait_window_shown(window, timeout=180.0)
        shown_cost = time.perf_counter() - t0
        # 主窗口这一刻已经在屏幕上，才收掉 bootloader 那张启动图。
        # 早收（比如一进这个线程就收）会在 Windows 建窗前留一段什么都没有的空窗，
        # 用户双击后看不到任何画面，正是「以为没启动」的来源。
        _close_splash()
        _boot_total = -1.0
        try:
            from app.infra import boot_splash

            _boot_total = boot_splash.since_shown()
        except Exception:  # noqa: BLE001
            pass
        _log.info("启动耗时：清场 %.2fs（并行）/ 后端模块 %.2fs / 后端就绪 %.2fs / "
                  "窗口显示 %.2fs / 合计 %.2fs；从启动窗出现算起 %.2fs",
                  cleanup_cost[0], import_cost, ready_cost, shown_cost,
                  time.perf_counter() - t0, _boot_total)
        if not shown_ok:
            _log.error("窗口 180 秒内未显示，仍尝试切到主界面")
            threading.Thread(
                target=_alert,
                args=("窗口没能显示出来",
                      "界面组件 WebView2 初始化超时，窗口是空白的。\n\n"
                      "去「设置 → 应用 → 已安装的应用」里找到 "
                      "Microsoft Edge WebView2 Runtime 修复或重装，再重新打开本程序。\n"
                      "日志目录里的 app.log 可以拿来说明情况。"),
                daemon=True).start()

        try:
            # 启动页只是后端起来之前的静态等待页，就绪后整页换成主界面。
            # 主界面的 index.html 自带同一套遮罩，等 Vue 首屏画完才淡出，
            # 所以从启动页切过去是连续的，不会再出现「提示一闪、然后白屏」。
            # 以前用 evaluate_js 注入 iframe 地址，页面还没就绪时调用会抛异常，
            # 地址注不进去，启动页就永远停在那里，用户只看到转圈和重试按钮。
            window.load_url(url)
            state["loaded"] = True
        except Exception:  # noqa: BLE001
            _log.exception("切换到主界面失败，回落到 JS 跳转")
            try:
                window.evaluate_js("location.href=%r" % url)
                state["loaded"] = True
            except Exception:  # noqa: BLE001
                _log.exception("回落跳转主界面也失败，改用系统浏览器打开")
                try:
                    os.startfile(url)
                except Exception:  # noqa: BLE001
                    _log.exception("系统浏览器也没能拉起来")
                _alert("界面没能加载出来",
                       f"内嵌界面没起来，已经用系统浏览器打开同一个地址：{url}\n\n"
                       f"页面能正常用。要查原因的话，把日志目录里的 app.log 发出来。")

    _log.info("桌面窗已打开，后端在后台准备")
    _log_env_snapshot()
    _boot_age = -1.0
    try:
        from app.infra import boot_splash

        _boot_age = boot_splash.since_shown()
    except Exception:  # noqa: BLE001
        pass
    _log.info("启动耗时：进程已运行 %.2fs；启动窗出现后 %.2fs 进入桌面壳", _proc_age(),
              _boot_age)
    # 盯着主窗口什么时候真的出现在屏幕上，一出现就收启动窗。
    # 不能等 pywebview 的 shown 事件：WebView2 下那个事件实测晚到 2~3 秒，
    # 启动窗会一直盖在主窗上面，反而更像卡住了。
    threading.Thread(
        target=_close_splash_when_main_window_ready,
        args=(f"声落成字 {__version__}",),
        name="splash-closer", daemon=True).start()
    try:
        webview.start(_serve, debug=debug,
                      private_mode=False, storage_path=_webview_storage_dir())
    finally:
        # 窗口关闭 = 应用退出：uvicorn 先收尾，再把引擎、转码、端口一起清干净
        server = state.get("server")
        if server is not None:
            server.should_exit = True
            time.sleep(0.3)
        _shutdown_cleanup()
    return 0


def _wait_window_shown(window, timeout: float = 180.0) -> bool:
    """等窗口真正显示出来。shown 已置位时立即返回，不会白等。"""
    try:
        return bool(window.events.shown.wait(timeout))
    except Exception:  # noqa: BLE001
        _log.exception("等待窗口显示异常")
        return False


def _log_env_snapshot() -> None:
    """建窗之前把桌面壳依赖的环境写进日志，装完出问题能直接对上号。"""
    try:
        from app.__version__ import __version__ as ver
    except Exception:  # noqa: BLE001
        ver = "?"
    runtime = ""
    try:
        import winreg

        # GUID 别抄错：WebView2 Runtime 的客户端键是
        # {F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}，与 has_webview2() 保持同源。
        # 早前这里把 GUID 抄错了一位，键永远打不开，日志里天天报「未检测到」，
        # 排查白屏时直接被这条假信息带偏。
        for hive, sub in (
            (winreg.HKEY_LOCAL_MACHINE,
             r"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients"
             r"\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"),
            (winreg.HKEY_LOCAL_MACHINE,
             r"SOFTWARE\Microsoft\EdgeUpdate\Clients"
             r"\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"),
            (winreg.HKEY_CURRENT_USER,
             r"SOFTWARE\Microsoft\EdgeUpdate\Clients"
             r"\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"),
        ):
            try:
                with winreg.OpenKey(hive, sub) as key:
                    pv = str(winreg.QueryValueEx(key, "pv")[0])
                    if pv and pv != "0.0.0.0":
                        runtime = pv
                        break
            except OSError:
                continue
    except Exception:  # noqa: BLE001
        pass
    try:
        _log.info(
            "桌面壳环境: version=%s frozen=%s mei=%s exe=%s PATH段数=%d "
            "WebView2运行时=%s 用户数据目录=%s",
            ver, getattr(sys, "frozen", False), getattr(sys, "_MEIPASS", ""),
            sys.executable,
            len([p for p in os.environ.get("PATH", "").split(os.pathsep) if p.strip()]),
            runtime or "未检测到", _webview_storage_dir(),
        )
    except Exception:  # noqa: BLE001
        _log.exception("写环境快照失败")


def _sanitize_child_env() -> None:
    """把自身程序目录从 PATH 里摘掉，再清掉 PYTHON* 一类的注入变量。

    PyInstaller 的 onedir 产物运行时会把 ``_internal`` 塞进 PATH，
    WebView2 的浏览器子进程 msedgewebview2.exe 继承这份 PATH 后找依赖，
    会先撞上包里的 vcruntime140 / msvcp140 / libEGL 这些副本，
    起不来就直接崩，主进程只收到 "browser process crashed"，
    界面上就是启动页之后一片白。开发态没有这层污染，所以只有装完才犯。
    """
    if not getattr(sys, "frozen", False):
        return

    roots = set()
    for cand in (getattr(sys, "_MEIPASS", ""), os.path.dirname(sys.executable)):
        if cand:
            roots.add(os.path.normcase(os.path.abspath(cand).rstrip("\\/")))
    if not roots:
        return

    kept = []
    for part in os.environ.get("PATH", "").split(os.pathsep):
        if not part.strip():
            continue
        norm = os.path.normcase(os.path.abspath(part).rstrip("\\/"))
        if any(norm == root or norm.startswith(root + os.sep) for root in roots):
            continue
        kept.append(part)
    os.environ["PATH"] = os.pathsep.join(kept)

    for key in ("PYTHONHOME", "PYTHONPATH", "PYTHONEXECUTABLE", "PYTHONSTARTUP"):
        os.environ.pop(key, None)
    for key in [k for k in list(os.environ) if k.upper().startswith(("PYI_", "_PYI_"))]:
        os.environ.pop(key, None)


def _webview_storage_dir() -> str:
    """给 WebView2 一个固定的用户数据目录，别再交给临时目录。

    pywebview 在 private_mode 且没给 storage_path 时，走的是
    ``tempfile.TemporaryDirectory().name``：拿到的只是个路径字符串，
    那个 TemporaryDirectory 对象没人持有，GC 一回收就把目录删了。
    UserDataFolder 在运行中消失，CoreWebView2 的浏览器进程直接崩，
    load_url 抛 "browser process crashed"，界面就停在启动页或者整片白掉。
    这里改成固定目录：装好的走 %LOCALAPPDATA%\\Shengluo\\WebView2，
    开发态走项目 data\\webview2，路径全程不变，跨版本也不打架。
    """
    try:
        if getattr(sys, "frozen", False):
            base = os.environ.get("LOCALAPPDATA") or os.path.join(
                os.path.expanduser("~"), "AppData", "Local")
            path = os.path.join(base, "Shengluo", "WebView2")
        else:
            path = os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                "data", "webview2")
        os.makedirs(path, exist_ok=True)
        return path
    except Exception:  # noqa: BLE001
        _log.exception("准备 WebView2 数据目录失败，退回系统临时目录")
        fallback = os.path.join(tempfile.gettempdir(), "shengluo_webview2")
        try:
            os.makedirs(fallback, exist_ok=True)
        except Exception:  # noqa: BLE001
            pass
        return fallback


_SINGLE_INSTANCE_HOLD: list = []

# 本次启动把活交给了已有实例：main 的收尾清理要跳过，否则它会去查 7860，
# 看见已被前一个实例正常占着，就在日志里写一句「退出后仍有残留」，纯属误导。
_HANDED_OFF = False


def handed_off() -> bool:
    """本次启动是否已交给已有实例（True 时调用方不必再做退出清理）。"""
    return _HANDED_OFF


def _claim_single_instance(title: str, wait_sec: float = 12.0):
    """单实例锁。已有实例在跑就把它的窗口叫到前面，本次启动直接收摊。

    返回值：``"another"`` 表示交给已有实例、本次应退出；其它值（含 None）
    表示没拿到锁但允许继续启动。任何异常都按「允许启动」处理，
    绝不让单实例判断把用户挡在门外。
    """
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        k32.CreateMutexW.restype = wintypes.HANDLE
        k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        handle = k32.CreateMutexW(None, False, "Local\\ShengluoDesktop")
        already = ctypes.get_last_error() == 183  # ERROR_ALREADY_EXISTS
        if not already:
            _SINGLE_INSTANCE_HOLD.append(handle)
            return handle

        u32.FindWindowW.restype = wintypes.HWND
        u32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        deadline = time.time() + max(0.0, wait_sec)
        while True:
            hwnd = u32.FindWindowW(None, title)
            if hwnd and u32.IsWindowVisible(hwnd):
                u32.ShowWindow(hwnd, 9)          # SW_RESTORE
                u32.SetForegroundWindow(hwnd)
                _log.warning("已有实例在运行，已把它的窗口叫到前面，本次启动退出")
                return "another"
            if time.time() >= deadline:
                break
            time.sleep(0.4)
        # 等不到可见窗口：多半是上一个实例卡在初始化或者已经半死，
        # 这时候拦着不让启动更糟，记一条日志放行。
        _log.warning("单实例锁被占，但 %.0f 秒内没等到可见窗口，继续启动", wait_sec)
        return None
    except Exception:  # noqa: BLE001
        _log.exception("单实例判断失败，继续启动")
        return None


def _alert(title: str, text: str) -> None:
    """原生弹窗报错：白屏时用户看不到任何提示，至少要把原因和地址给出来。"""
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, f"声落成字 · {title}", 0x10)
    except Exception:  # noqa: BLE001
        _log.exception("弹窗提示失败")


def _pre_start_cleanup() -> None:
    """启动前清场：结束上次没退干净的引擎、转码与占端口的旧实例。

    与退出清理共用 shutdown_cleanup 的判定，用「只清自己」口径：
    只结束能证明属于本应用的进程，端口被外人占用时只记日志不动手。
    清理失败不阻断启动，用户至少还能看到窗口。
    """
    try:
        from app.infra import shutdown_cleanup as cleanup
    except Exception:  # noqa: BLE001
        _log.exception("启动前清理模块加载失败，继续启动")
        return

    try:
        # kill_children=False 是这里的命门：清场跑在窗口建好之后，此时
        # msedgewebview2.exe 已经是本进程的子孙。按子孙清理会把刚起来的
        # 浏览器进程 taskkill /T 掉，主进程只看到 "browser process crashed"，
        # 界面停在启动页再整片白掉。用户连点几次图标时必然重现。
        result = cleanup.stop_all(wait_sec=6.0, include_dev=False,
                                  kill_children=False)
    except Exception:  # noqa: BLE001
        _log.exception("启动前清理失败，继续启动")
        return

    killed = "、".join(str(item["pid"]) for item in result.get("killed", []))
    if killed:
        _log.warning("启动前已清掉残留进程：%s", killed)
    if result.get("left_ports"):
        _log.warning("启动前仍有端口被占用：%s", result["left_ports"])
    cleanup.clear_engine_pid_files()


def _close_splash_when_main_window_ready(title: str, timeout: float = 120.0) -> None:
    """等主窗口真的可见了，再收启动窗。

    用 FindWindowW 轮询而不是 pywebview 的 shown 事件：后者在 WebView2 上
    要等页面导航完成才触发，启动窗会盖在主窗上面好几秒。轮询 50ms 一次，
    开销可以忽略。
    """
    try:
        import ctypes
        from ctypes import wintypes

        u32 = ctypes.WinDLL("user32", use_last_error=True)
        u32.FindWindowW.restype = wintypes.HWND
        u32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        u32.IsWindowVisible.argtypes = [wintypes.HWND]
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                hwnd = u32.FindWindowW(None, title)
            except Exception:  # noqa: BLE001
                hwnd = None
            if hwnd and u32.IsWindowVisible(hwnd):
                _close_splash()
                _log.info("主窗已上屏，启动窗关闭")
                return
            time.sleep(0.05)
        _log.warning("等了 %.0f 秒没等到主窗上屏，启动窗交给兜底逻辑", timeout)
    except Exception:  # noqa: BLE001
        _log.exception("盯主窗线程异常")


def _close_splash() -> None:
    """关掉启动阶段那张启动窗/启动图。

    现在有两层：一是 `app.infra.boot_splash` 起的原生小窗（双击后 0.3 秒内
    就能看到「正在启动」，解决「点了没反应」的错觉）；二是 PyInstaller 的
    splash（当前解释器没有 tkinter，暂时用不上，留着以后启用）。
    两者都要在主窗口真正可见之后再收。
    """
    try:
        from app.infra import boot_splash

        boot_splash.close()
    except Exception:  # noqa: BLE001
        pass
    try:
        # 只有 spec 里真带了 Splash 才有这个环境变量，否则 pyi_splash.close()
        # 会抛 KeyError: _PYI_SPLASH_IPC 并打一屏 traceback。
        if not os.environ.get("_PYI_SPLASH_IPC"):
            return
        import pyi_splash  # type: ignore
        pyi_splash.close()
    except Exception:  # noqa: BLE001
        pass


_WINDOW = None


def request_quit() -> bool:
    """外部请求退出（更新安装用）：关掉桌面窗，让主流程走完退出清理。

    返回 True 表示已经关窗，主线程随后会停 uvicorn 再跑 `_shutdown_cleanup()`；
    拿不到窗口或关窗失败时，这里自己先跑一遍清理再返回 False，调用方可以直接
    结束进程，不至于把引擎和端口留在原地。
    """
    w = _WINDOW
    if w is not None:
        try:
            w.destroy()
            _log.info("已请求关闭桌面窗")
            return True
        except Exception:  # noqa: BLE001 关不掉就走下面的强制清理
            _log.exception("关闭桌面窗失败，改为直接清理")
    try:
        _shutdown_cleanup()
    except Exception:  # noqa: BLE001
        _log.exception("退出清理失败")
    return False


def _shutdown_cleanup() -> None:
    """退出前停掉引擎、前端与其它残留进程，端口必须全部释放。

    打包成 exe 后，用户点窗口关闭就是「关闭声落成字」：此时 whisper-server、
    转码进程、WebView2 子进程都不能留在后台占端口。第一次没清干净就再补一次，
    仍不干净则把明细写进日志。
    """
    try:
        from app.infra import shutdown_cleanup as cleanup
    except Exception:  # noqa: BLE001
        _log.exception("退出清理模块加载失败")
        return

    for attempt in (1, 2):
        try:
            result = cleanup.stop_all(wait_sec=8.0)
        except Exception:  # noqa: BLE001
            _log.exception("退出清理第 %s 次执行异常", attempt)
            continue
        killed = "、".join(str(item["pid"]) for item in result.get("killed", [])) or "无"
        if result.get("clean"):
            _log.info("退出清理完成（第 %s 次），已结束进程：%s", attempt, killed)
            return
        _log.warning("退出清理第 %s 次后仍残留：端口 %s，进程 %s",
                     attempt, result.get("left_ports"), result.get("left_pids"))
