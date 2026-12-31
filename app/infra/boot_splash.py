"""原生启动窗：双击后立刻给可见反馈。

为什么不用 PyInstaller 的 `--splash`：它依赖 tkinter，当前打包解释器
（便携版 3.13）没有 tcl/tk，加了会直接打包失败。

这里用纯 ctypes 起一个无边框置顶小窗，在 `app.main` 最早的时机显示，
主窗可见后由 `app.desktop` 关闭。窗口画的是品牌卡片：靛蓝底 + 白圆角卡片 +
播放三角 + 「声落成字 / 正在启动，请稍候」，和 `assets/splash.png` 一致。

约束：不能阻塞主线程（窗口在自己的线程里跑消息循环），失败一律静默放行，
启动窗只是锦上添花，任何异常都不能影响软件本身起来。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import threading
import time

__all__ = ["show", "close", "is_shown", "since_shown"]

_TITLE = "声落成字"
_CLASS = "ShengluoBootSplash"

_WS_POPUP = 0x80000000
_WS_VISIBLE = 0x10000000
_WS_EX_TOPMOST = 0x00000008
_WS_EX_TOOLWINDOW = 0x00000080
_CS_HREDRAW = 0x0002
_CS_VREDRAW = 0x0001
_WM_PAINT = 0x000F
_WM_CLOSE = 0x0010
_WM_DESTROY = 0x0002
_SW_SHOWNOACTIVATE = 4
_DT_CENTER = 0x0001
_DT_VCENTER = 0x0004
_DT_SINGLELINE = 0x0020
_DT_NOPREFIX = 0x0800
_TRANSPARENT = 1
_SM_CXSCREEN = 0
_SM_CYSCREEN = 1
_FW_SEMIBOLD = 600

# 逻辑尺寸（96 DPI 下），实际按系统 DPI 缩放
_W = 420
_H = 240

_BG = 0x00E5464F      # #4F46E5 的 COLORREF(0x00BBGGRR)
_CARD = 0x00FFFFFF
_SUB = 0x00FED2C7     # #C7D2FE

_LRESULT = ctypes.c_longlong if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_long


class _RECT(ctypes.Structure):
    _fields_ = [("left", wt.LONG), ("top", wt.LONG),
                ("right", wt.LONG), ("bottom", wt.LONG)]


class _PAINTSTRUCT(ctypes.Structure):
    _fields_ = [("hdc", wt.HDC), ("fErase", wt.BOOL), ("rcPaint", _RECT),
                ("fRestore", wt.BOOL), ("fIncUpdate", wt.BOOL),
                ("rgbReserved", ctypes.c_byte * 32)]


class _POINT(ctypes.Structure):
    _fields_ = [("x", wt.LONG), ("y", wt.LONG)]


_WNDPROC = ctypes.WINFUNCTYPE(_LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)


class _WNDCLASSEX(ctypes.Structure):
    _fields_ = [("cbSize", wt.UINT), ("style", wt.UINT),
                ("lpfnWndProc", _WNDPROC),
                ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                ("hInstance", wt.HINSTANCE), ("hIcon", wt.HICON),
                ("hCursor", wt.HANDLE), ("hbrBackground", wt.HBRUSH),
                ("lpszMenuName", wt.LPCWSTR), ("lpszClassName", wt.LPCWSTR),
                ("hIconSm", wt.HICON)]


_user32 = ctypes.WinDLL("user32", use_last_error=True)
_gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

_user32.CreateWindowExW.restype = wt.HWND
_user32.CreateWindowExW.argtypes = [
    wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID]
_user32.DefWindowProcW.restype = _LRESULT
_user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
_user32.BeginPaint.restype = wt.HDC
_user32.BeginPaint.argtypes = [wt.HWND, ctypes.POINTER(_PAINTSTRUCT)]
_user32.EndPaint.argtypes = [wt.HWND, ctypes.POINTER(_PAINTSTRUCT)]
_user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
_user32.UpdateWindow.argtypes = [wt.HWND]
_user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
_user32.PostQuitMessage.argtypes = [ctypes.c_int]
_user32.SetWindowRgn.argtypes = [wt.HWND, wt.HRGN, wt.BOOL]
_user32.GetSystemMetrics.argtypes = [ctypes.c_int]
_user32.GetDC.restype = wt.HDC
_user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
_user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
_user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
_user32.DispatchMessageW.restype = _LRESULT
_user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
# 少了 argtypes，HDC 会按 c_int 传，64 位句柄被截断，文字直接画不出来
_user32.DrawTextW.restype = ctypes.c_int
_user32.DrawTextW.argtypes = [wt.HDC, wt.LPCWSTR, ctypes.c_int,
                              ctypes.POINTER(_RECT), wt.UINT]
_user32.FillRect.restype = ctypes.c_int
_user32.FillRect.argtypes = [wt.HDC, ctypes.POINTER(_RECT), wt.HBRUSH]
_kernel32.GetModuleHandleW.restype = wt.HMODULE
_gdi32.GetStockObject.restype = wt.HGDIOBJ
_gdi32.GetStockObject.argtypes = [ctypes.c_int]
_gdi32.GetDeviceCaps.restype = ctypes.c_int
_gdi32.GetDeviceCaps.argtypes = [wt.HDC, ctypes.c_int]
_gdi32.CreateSolidBrush.restype = wt.HBRUSH
_gdi32.CreateSolidBrush.argtypes = [wt.DWORD]
_gdi32.CreatePen.restype = wt.HPEN
_gdi32.CreatePen.argtypes = [ctypes.c_int, ctypes.c_int, wt.DWORD]
_gdi32.CreateRoundRectRgn.restype = wt.HRGN
_gdi32.CreateRoundRectRgn.argtypes = [ctypes.c_int] * 6
_gdi32.CreateFontW.restype = wt.HFONT
_gdi32.CreateFontW.argtypes = (
    [ctypes.c_int] * 5                                    # 高、宽、倾角、基线、字重
    + [wt.DWORD] * 8                                      # 斜体、下划线、删除线、字符集…
    + [wt.LPCWSTR])                                       # 字体名
_gdi32.SelectObject.restype = wt.HGDIOBJ
_gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
_gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
_gdi32.SetBkMode.argtypes = [wt.HDC, ctypes.c_int]
_gdi32.SetTextColor.argtypes = [wt.HDC, wt.DWORD]
_gdi32.RoundRect.argtypes = [wt.HDC] + [ctypes.c_int] * 4 + [ctypes.c_int] * 2
_gdi32.Polygon.argtypes = [wt.HDC, ctypes.POINTER(_POINT), ctypes.c_int]

_lock = threading.Lock()
_shown = False
_shown_at = -1.0
_hwnd = None
_close_flag = threading.Event()


def _scale() -> float:
    """系统 DPI 缩放，取不到就按 96 DPI。"""
    try:
        get_dpi = _user32.GetDpiForSystem          # Win10 1607+
        get_dpi.restype = wt.UINT
        return max(1.0, get_dpi() / 96.0)
    except Exception:  # noqa: BLE001
        try:
            hdc = _user32.GetDC(None)
            dpi = _gdi32.GetDeviceCaps(hdc, 88)    # LOGPIXELSX
            _user32.ReleaseDC(None, hdc)
            return max(1.0, dpi / 96.0)
        except Exception:  # noqa: BLE001
            return 1.0


def _paint(hwnd: int) -> None:
    ps = _PAINTSTRUCT()
    hdc = _user32.BeginPaint(hwnd, ctypes.byref(ps))
    if not hdc:
        return
    s = _scale()
    w = int(_W * s)
    h = int(_H * s)

    bg = _gdi32.CreateSolidBrush(_BG)
    full = _RECT(0, 0, w, h)
    _user32.FillRect(hdc, ctypes.byref(full), bg)
    _gdi32.DeleteObject(bg)

    # 白圆角卡片，托住播放三角
    card_w = int(76 * s)
    card_h = int(76 * s)
    card_x = (w - card_w) // 2
    card_y = int(52 * s)
    brush = _gdi32.CreateSolidBrush(_CARD)
    old_brush = _gdi32.SelectObject(hdc, brush)
    null_pen = _gdi32.GetStockObject(8)            # NULL_PEN
    old_pen = _gdi32.SelectObject(hdc, null_pen)
    _gdi32.RoundRect(hdc, card_x, card_y, card_x + card_w, card_y + card_h,
                     int(20 * s), int(20 * s))

    # 卡片里描一个向右的播放三角
    cx = card_x + card_w // 2
    cy = card_y + card_h // 2
    r = int(13 * s)
    tri = (_POINT * 3)(
        _POINT(cx - int(r * 0.55), cy - r),
        _POINT(cx - int(r * 0.55), cy + r),
        _POINT(cx + r, cy),
    )
    tri_brush = _gdi32.CreateSolidBrush(_BG)
    _gdi32.SelectObject(hdc, tri_brush)
    _gdi32.Polygon(hdc, tri, 3)
    _gdi32.DeleteObject(tri_brush)
    _gdi32.SelectObject(hdc, old_pen)
    _gdi32.SelectObject(hdc, old_brush)
    _gdi32.DeleteObject(brush)

    _gdi32.SetBkMode(hdc, _TRANSPARENT)

    title_font = _gdi32.CreateFontW(
        -int(21 * s), 0, 0, 0, _FW_SEMIBOLD, 0, 0, 0,
        134, 0, 0, 5, 0, "Microsoft YaHei")
    old_font = _gdi32.SelectObject(hdc, title_font)
    _gdi32.SetTextColor(hdc, _CARD)
    tr = _RECT(0, int(142 * s), w, int(176 * s))
    _user32.DrawTextW(hdc, _TITLE, -1, ctypes.byref(tr),
                      _DT_CENTER | _DT_VCENTER | _DT_SINGLELINE | _DT_NOPREFIX)
    _gdi32.SelectObject(hdc, old_font)
    _gdi32.DeleteObject(title_font)

    sub_font = _gdi32.CreateFontW(
        -int(10 * s), 0, 0, 0, 400, 0, 0, 0,
        134, 0, 0, 5, 0, "Microsoft YaHei")
    old_font = _gdi32.SelectObject(hdc, sub_font)
    _gdi32.SetTextColor(hdc, _SUB)
    sr = _RECT(0, int(178 * s), w, int(200 * s))
    _user32.DrawTextW(hdc, "正在启动，请稍候", -1, ctypes.byref(sr),
                      _DT_CENTER | _DT_VCENTER | _DT_SINGLELINE | _DT_NOPREFIX)
    _gdi32.SelectObject(hdc, old_font)
    _gdi32.DeleteObject(sub_font)

    _user32.EndPaint(hwnd, ctypes.byref(ps))


def _wndproc(hwnd, msg, wparam, lparam):
    try:
        if msg == _WM_PAINT:
            _paint(hwnd)
            return 0
        if msg in (_WM_CLOSE, _WM_DESTROY):
            _user32.PostQuitMessage(0)
            return 0
    except Exception:  # noqa: BLE001
        _debug_log()
    return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)


def _debug_log() -> None:
    """绘制异常时留个痕迹，否则启动窗画错只能靠猜。"""
    try:
        import os
        import tempfile
        import traceback
        p = os.path.join(tempfile.gettempdir(), "shengluo_splash_err.log")
        with open(p, "a", encoding="utf-8") as f:
            f.write(traceback.format_exc() + "\n")
    except Exception:  # noqa: BLE001
        pass


_wndproc_ref = _WNDPROC(_wndproc)   # 必须持引用，否则被回收后窗口过程野指针


def _run() -> None:
    global _hwnd
    try:
        inst = _kernel32.GetModuleHandleW(None)
        wc = _WNDCLASSEX()
        wc.cbSize = ctypes.sizeof(_WNDCLASSEX)
        wc.style = _CS_HREDRAW | _CS_VREDRAW
        wc.lpfnWndProc = _wndproc_ref
        wc.hInstance = inst
        wc.hbrBackground = None
        wc.lpszClassName = _CLASS
        if not _user32.RegisterClassExW(ctypes.byref(wc)):
            err = ctypes.get_last_error()
            if err != 1410:                        # 1410 = 类已注册
                return
        s = _scale()
        w = int(_W * s)
        h = int(_H * s)
        x = (_user32.GetSystemMetrics(_SM_CXSCREEN) - w) // 2
        y = (_user32.GetSystemMetrics(_SM_CYSCREEN) - h) // 3
        hwnd = _user32.CreateWindowExW(
            _WS_EX_TOPMOST | _WS_EX_TOOLWINDOW, _CLASS, _TITLE,
            _WS_POPUP | _WS_VISIBLE, x, y, w, h, None, None, inst, None)
        if not hwnd:
            return
        _hwnd = hwnd
        rgn = _gdi32.CreateRoundRectRgn(0, 0, w + 1, h + 1,
                                        int(18 * s), int(18 * s))
        if rgn:
            _user32.SetWindowRgn(hwnd, rgn, True)
        _user32.ShowWindow(hwnd, _SW_SHOWNOACTIVATE)
        _user32.UpdateWindow(hwnd)
        if _close_flag.is_set():                   # show 之后立刻要求关闭
            _user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0)
        msg = wt.MSG()
        while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            _user32.TranslateMessage(ctypes.byref(msg))
            _user32.DispatchMessageW(ctypes.byref(msg))
    except Exception:  # noqa: BLE001
        return
    finally:
        _hwnd = None


def show(watchdog_sec: float = 40.0) -> bool:
    """显示启动窗，立刻返回。失败返回 False，不影响启动继续走。"""
    global _shown, _shown_at
    with _lock:
        if _shown:
            return True
        _shown = True
        _shown_at = time.monotonic()
    try:
        t = threading.Thread(target=_run, name="boot-splash", daemon=True)
        t.start()
        if watchdog_sec > 0:
            # 主窗迟迟不出来时别留个孤儿小窗挂着。
            # 必须显式 daemon：threading.Timer 默认继承主线程的 daemon=False，
            # 会让「连点第二次」那种本应立即退出的进程被这个定时器多拖 40 秒，
            # 任务管理器里就多出一个看起来没用的 WhisperStudio.exe。
            watchdog = threading.Timer(watchdog_sec, close)
            watchdog.daemon = True
            watchdog.start()
        return True
    except Exception:  # noqa: BLE001
        return False


def close() -> None:
    """主窗可见后调用；可重复调用。"""
    _close_flag.set()
    hwnd = _hwnd
    if hwnd:
        try:
            _user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0)
        except Exception:  # noqa: BLE001
            pass


def is_shown() -> bool:
    return _shown


def since_shown() -> float:
    """从启动窗出现到现在过了多久（秒）；没显示过返回 -1。

    启动窗出现的时刻基本等于「用户双击的那一刻」，拿它算后面各段耗时，
    比读进程创建时间更贴近用户感受。
    """
    if _shown_at < 0:
        return -1.0
    return max(0.0, time.monotonic() - _shown_at)
