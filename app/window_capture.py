"""按窗口抓屏：窗口被其它窗口遮挡时也能拿到画面。

为什么需要它
------------
`ScreenCapturer`（mss）抓的是**屏幕像素**，窗口一旦被遮挡/切到后台，抓到的
就是盖在它上面的内容。这里改为向窗口要画面：

1. `PrintWindow(hwnd, hdc, PW_RENDERFULLCONTENT=2)`：让窗口自己把客户区画到
   我们的内存 DC 上。它是窗口渲染而不是屏幕拷贝，所以**被遮挡也能拿到内容**；
   Win10/11 上多数 GDI / DWM 合成窗口（浏览器、Electron、普通桌面程序）可用。
2. `BitBlt`：直接从窗口 DC 拷贝。只在窗口可见时有效（遮挡会拷到遮挡物），
   作为 PrintWindow 返回黑图时的第二选择。
3. Windows Graphics Capture（WGC）不在本模块内实现：它需要 WinRT + D3D11
   互操作，体积与依赖都远超本工程；宿主侧如需 WGC 可另行接入（见 README 说明）。

坐标与 DPI
----------
对外一律是**物理像素**的屏幕绝对坐标（与主程序 / mss / 鼠标注入同一口径）：
- 窗口客户区：`GetClientRect` + `ClientToScreen`；
- 进程若未声明 DPI 感知（脚本子进程就是），Windows 会按系统缩放虚拟化，
  这里在调用前把**当前线程**切到 PER_MONITOR_AWARE_V2（-4），避免 150% 缩放下
  尺寸/原点差 1.5 倍。

最小化窗口不支持：`GetClientRect` 仍有尺寸，但没有可渲染内容，直接报错。
"""

from __future__ import annotations

import ctypes
import json
import os
import threading
import time
from ctypes import wintypes

import numpy as np

from .paths import app_dir

CAPTURE_CONFIG_NAME = "capture_config.json"
CAPTURE_CONFIG_ENV = "YSD_CAPTURE_CONFIG"

PW_RENDERFULLCONTENT = 0x00000002
SRCCOPY = 0x00CC0020
DIB_RGB_COLORS = 0
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010

DEFAULT_CAPTURE_CONFIG = {"mode": "screen", "title": "", "hwnd": 0,
                          "infer_device": "cpu",
                          # 上次关闭时的抓取源（screen/window/camera/lkvm）与
                          # 采集卡/LKVM 的画面内识别区域、小地图子区域、共享内存名。
                          # mode 只保留 screen/window 给脚本用；source 供界面恢复。
                          "source": "", "camera_rect": None,
                          "camera_zones": {}, "lkvm_name": "",
                          # 「发布LKVM」标签页的共享内存名称（默认关闭，不自动发布）
                          "lkvm_publish_name": "LocalKVM_Frame_v1",
                          # 窗口抓取的识别区域与子区域（客户区局部坐标），
                          # 窗口大小不变时下次启动原样恢复
                          "window_rect": None, "window_zones": {},
                          # 上次选择的模型 / 脚本，启动时自动恢复
                          "model_path": "", "script_path": ""}


class WindowError(RuntimeError):
    """窗口不存在 / 已最小化 / 抓取失败（黑图也算失败）。"""


# --------------------------------------------------------------------------- #
# Win32
# --------------------------------------------------------------------------- #
user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

user32.EnumWindows.argtypes = (WNDENUMPROC, wintypes.LPARAM)
user32.EnumWindows.restype = wintypes.BOOL
user32.IsWindow.argtypes = (wintypes.HWND,)
user32.IsWindow.restype = wintypes.BOOL
user32.IsWindowVisible.argtypes = (wintypes.HWND,)
user32.IsWindowVisible.restype = wintypes.BOOL
user32.IsIconic.argtypes = (wintypes.HWND,)
user32.IsIconic.restype = wintypes.BOOL
user32.GetWindowTextLengthW.argtypes = (wintypes.HWND,)
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetClientRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
user32.GetClientRect.restype = wintypes.BOOL
user32.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
user32.GetWindowRect.restype = wintypes.BOOL
user32.SetWindowPos.argtypes = (wintypes.HWND, wintypes.HWND, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                wintypes.UINT)
user32.SetWindowPos.restype = wintypes.BOOL
user32.ClientToScreen.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.POINT))
user32.ClientToScreen.restype = wintypes.BOOL
user32.GetDC.argtypes = (wintypes.HWND,)
user32.GetDC.restype = wintypes.HDC
user32.ReleaseDC.argtypes = (wintypes.HWND, wintypes.HDC)
user32.ReleaseDC.restype = ctypes.c_int
user32.PrintWindow.argtypes = (wintypes.HWND, wintypes.HDC, wintypes.UINT)
user32.PrintWindow.restype = wintypes.BOOL
user32.SetThreadDpiAwarenessContext.argtypes = (ctypes.c_void_p,)
user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p

gdi32.CreateCompatibleDC.argtypes = (wintypes.HDC,)
gdi32.CreateCompatibleDC.restype = wintypes.HDC
gdi32.CreateCompatibleBitmap.argtypes = (wintypes.HDC, ctypes.c_int, ctypes.c_int)
gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
gdi32.SelectObject.argtypes = (wintypes.HDC, wintypes.HGDIOBJ)
gdi32.SelectObject.restype = wintypes.HGDIOBJ
gdi32.DeleteObject.argtypes = (wintypes.HGDIOBJ,)
gdi32.DeleteObject.restype = wintypes.BOOL
gdi32.DeleteDC.argtypes = (wintypes.HDC,)
gdi32.DeleteDC.restype = wintypes.BOOL
gdi32.BitBlt.argtypes = (wintypes.HDC, ctypes.c_int, ctypes.c_int,
                         ctypes.c_int, ctypes.c_int, wintypes.HDC,
                         ctypes.c_int, ctypes.c_int, wintypes.DWORD)
gdi32.BitBlt.restype = wintypes.BOOL
gdi32.GetDIBits.argtypes = (wintypes.HDC, wintypes.HBITMAP, wintypes.UINT,
                            wintypes.UINT, ctypes.c_void_p,
                            ctypes.c_void_p, wintypes.UINT)
gdi32.GetDIBits.restype = ctypes.c_int


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", ctypes.c_long),
        ("biHeight", ctypes.c_long),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", ctypes.c_long),
        ("biYPelsPerMeter", ctypes.c_long),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER),
                ("bmiColors", wintypes.DWORD * 3)]


_dpi_local = threading.local()


def enable_dpi_awareness() -> None:
    """进程级 DPI 感知（脚本子进程用；宿主由 Qt 设置，重复设置会失败并忽略）。"""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # 每显示器感知
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass


def _ensure_thread_dpi() -> None:
    """P2-H2: 每条线程独立切到 PER_MONITOR_AWARE_V2，保证子线程抓屏也是物理像素。"""
    if getattr(_dpi_local, "done", False):
        return
    _dpi_local.done = True
    try:
        user32.SetThreadDpiAwarenessContext(
            ctypes.c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2))
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# 窗口枚举 / 定位
# --------------------------------------------------------------------------- #
def _title_of(hwnd: int) -> str:
    length = int(user32.GetWindowTextLengthW(hwnd))
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value.strip()


def list_windows(include_hidden: bool = False) -> list[dict]:
    """枚举顶层窗口：[{hwnd, title, minimized}]，按 EnumWindows 的 Z 序（最上层在前）。"""
    _ensure_thread_dpi()
    out: list[dict] = []

    def _callback(hwnd, _lparam):
        if not include_hidden and not user32.IsWindowVisible(hwnd):
            return True
        title = _title_of(hwnd)
        if not title:
            return True
        out.append({"hwnd": int(hwnd), "title": title,
                    "minimized": bool(user32.IsIconic(hwnd))})
        return True

    user32.EnumWindows(WNDENUMPROC(_callback), 0)
    return out


def find_window(title: str | None = None, hwnd: int = 0) -> int:
    """按句柄或标题（大小写不敏感的子串，优先完全匹配）定位窗口。"""
    _ensure_thread_dpi()
    if hwnd:
        hwnd = int(hwnd)
        if user32.IsWindow(hwnd):
            return hwnd
        if not (title or "").strip():
            raise WindowError(f"窗口句柄不存在：0x{hwnd:X}（窗口可能已关闭）")
    text = (title or "").strip()
    if not text:
        raise WindowError("未指定窗口标题或句柄")
    wins = list_windows()
    want = text.lower()
    hits = [w for w in wins if w["title"].lower() == want] or \
           [w for w in wins if want in w["title"].lower()]
    if not hits:
        raise WindowError(f"找不到标题包含「{text}」的可见窗口")
    return int(hits[0]["hwnd"])


def window_title(hwnd: int) -> str:
    return _title_of(int(hwnd))


def is_minimized(hwnd: int) -> bool:
    return bool(user32.IsIconic(int(hwnd)))


def window_client_rect(hwnd: int) -> tuple[int, int, int, int]:
    """客户区在屏幕上的物理像素矩形 (x, y, w, h)。"""
    _ensure_thread_dpi()
    hwnd = int(hwnd)
    if not user32.IsWindow(hwnd):
        raise WindowError(f"窗口不存在：0x{hwnd:X}")
    rc = wintypes.RECT()
    if not user32.GetClientRect(hwnd, ctypes.byref(rc)):
        raise WindowError("GetClientRect 失败")
    w, h = int(rc.right - rc.left), int(rc.bottom - rc.top)
    if w < 2 or h < 2:
        raise WindowError(f"客户区尺寸无效：{w}×{h}（窗口可能已最小化）")
    pt = wintypes.POINT(0, 0)
    if not user32.ClientToScreen(hwnd, ctypes.byref(pt)):
        raise WindowError("ClientToScreen 失败")
    return int(pt.x), int(pt.y), w, h


def resize_client(hwnd: int, width: int, height: int) -> dict:
    """把窗口**客户区（内容区）**调整为 width×height 物理像素。

    先量出边框/标题栏的物理厚度（窗口矩形 − 客户区），再按「目标客户区 + 非客户区」
    设置窗口尺寸，所以输入值就是程序真正可绘制的区域，不受边框影响。
    本函数运行在 PER_MONITOR_AWARE_V2 线程上下文里，跨 100%/150% 显示器都按物理
    像素处理；对 DPI 不感知的老程序，Windows 会按该物理尺寸合成并放大内容。

    成功返回 {"hwnd", "client", "non_client"}；窗口拒绝调整（例如应用在
    WM_GETMINMAXINFO 里锁定尺寸）、最小化或调用失败时抛 WindowError。
    """
    _ensure_thread_dpi()
    hwnd = int(hwnd)
    if not user32.IsWindow(hwnd):
        raise WindowError(f"窗口不存在：0x{hwnd:X}")
    if is_minimized(hwnd):
        raise WindowError("窗口已最小化：请先还原窗口再调整尺寸")
    target_w, target_h = int(width), int(height)
    if target_w < 64 or target_h < 64:
        raise WindowError("目标尺寸太小（宽、高至少 64 像素）")
    wr = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(wr)):
        raise WindowError("GetWindowRect 失败，无法读取窗口边框")
    client = window_client_rect(hwnd)
    nc_w = max(0, int(wr.right - wr.left) - client[2])
    nc_h = max(0, int(wr.bottom - wr.top) - client[3])
    if not user32.SetWindowPos(hwnd, None, 0, 0, target_w + nc_w, target_h + nc_h,
                               SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE):
        raise WindowError(
            f"SetWindowPos 调用失败（错误码 {ctypes.get_last_error()}）："
            "窗口可能不允许调整大小，或权限不足")
    # 有些窗口会异步处理 WM_SIZE，读回最多等 0.8s；差 2px 内视为成功
    deadline = time.monotonic() + 0.8
    actual = window_client_rect(hwnd)
    while (abs(actual[2] - target_w) > 2 or abs(actual[3] - target_h) > 2) \
            and time.monotonic() < deadline:
        time.sleep(0.03)
        actual = window_client_rect(hwnd)
    if abs(actual[2] - target_w) > 2 or abs(actual[3] - target_h) > 2:
        raise WindowError(
            f"窗口没有接受尺寸调整：请求客户区 {target_w}×{target_h}，"
            f"实际 {actual[2]}×{actual[3]}（应用可能固定了窗口大小）")
    return {"hwnd": hwnd, "client": list(actual), "non_client": [nc_w, nc_h]}


# --------------------------------------------------------------------------- #
# 抓取
# --------------------------------------------------------------------------- #
def _is_black(rgb: np.ndarray) -> bool:
    """整幅接近纯黑（PrintWindow 对 D3D/受保护内容失败的典型结果）。"""
    if rgb is None or rgb.size == 0:
        return True
    sample = rgb[::4, ::4] if rgb.shape[0] > 8 and rgb.shape[1] > 8 else rgb
    return float(sample.mean()) < 3.0 and float(sample.std()) < 3.0


def _release_gdi_cache(cache: dict | None) -> None:
    if not isinstance(cache, dict):
        return
    bmp = cache.pop("bmp", 0)
    mem = cache.pop("mem", 0)
    cache.clear()
    if bmp:
        try:
            gdi32.DeleteObject(bmp)
        except Exception:
            pass
    if mem:
        try:
            gdi32.DeleteDC(mem)
        except Exception:
            pass


def _bgra_to_rgb(arr: np.ndarray) -> np.ndarray:
    try:
        import cv2
        return cv2.cvtColor(arr, cv2.COLOR_BGRA2RGB)
    except Exception:
        return np.ascontiguousarray(arr[:, :, [2, 1, 0]])


def _capture_gdi(hwnd: int, w: int, h: int, use_printwindow: bool,
                 cache: dict | None = None):
    """用 GDI 抓客户区，返回 (RGB ndarray, 后端调用是否成功)。

    支持按 (hwnd, cap_w, cap_h) 复用内存 DC、位图与像素缓冲，避免 60Hz 下
    反复创建/销毁 GDI 对象；并用 cv2.cvtColor(BGRA2RGB) 替代慢速花式索引。
    """
    hdc_src = user32.GetDC(hwnd)
    if not hdc_src:
        raise WindowError("GetDC 失败")
    cap_w, cap_h = int(w), int(h)
    crop = None
    if use_printwindow:
        wr = wintypes.RECT()
        pt = wintypes.POINT(0, 0)
        if (user32.GetWindowRect(hwnd, ctypes.byref(wr))
                and user32.ClientToScreen(hwnd, ctypes.byref(pt))):
            ox = int(pt.x) - int(wr.left)
            oy = int(pt.y) - int(wr.top)
            ww = int(wr.right) - int(wr.left)
            wh = int(wr.bottom) - int(wr.top)
            if 0 <= ox and 0 <= oy and ox + w <= ww and oy + h <= wh:
                cap_w, cap_h = ww, wh
                crop = (ox, oy)
    key = (int(hwnd), int(cap_w), int(cap_h))
    owned = cache is None
    mem = 0
    bmp = 0
    buf = None
    info = None
    old = 0
    try:
        if not owned:
            if cache.get("key") != key or not cache.get("mem") or not cache.get("bmp"):
                _release_gdi_cache(cache)
                mem = gdi32.CreateCompatibleDC(hdc_src)
                if not mem:
                    raise WindowError("CreateCompatibleDC 失败")
                bmp = gdi32.CreateCompatibleBitmap(hdc_src, cap_w, cap_h)
                if not bmp:
                    gdi32.DeleteDC(mem)
                    raise WindowError("CreateCompatibleBitmap 失败")
                buf = ctypes.create_string_buffer(cap_w * cap_h * 4)
                info = BITMAPINFO()
                info.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
                info.bmiHeader.biWidth = int(cap_w)
                info.bmiHeader.biHeight = -int(cap_h)
                info.bmiHeader.biPlanes = 1
                info.bmiHeader.biBitCount = 32
                info.bmiHeader.biCompression = 0
                cache.update(key=key, mem=mem, bmp=bmp, buf=buf, info=info)
            else:
                mem = cache["mem"]
                bmp = cache["bmp"]
                buf = cache["buf"]
                info = cache["info"]
        else:
            mem = gdi32.CreateCompatibleDC(hdc_src)
            if not mem:
                raise WindowError("CreateCompatibleDC 失败")
            bmp = gdi32.CreateCompatibleBitmap(hdc_src, cap_w, cap_h)
            if not bmp:
                raise WindowError("CreateCompatibleBitmap 失败")
            buf = ctypes.create_string_buffer(cap_w * cap_h * 4)
            info = BITMAPINFO()
            info.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            info.bmiHeader.biWidth = int(cap_w)
            info.bmiHeader.biHeight = -int(cap_h)
            info.bmiHeader.biPlanes = 1
            info.bmiHeader.biBitCount = 32
            info.bmiHeader.biCompression = 0
        old = gdi32.SelectObject(mem, bmp)
        if not old:
            if not owned:
                _release_gdi_cache(cache)
            raise WindowError("SelectObject 失败")
        if use_printwindow:
            ok = bool(user32.PrintWindow(hwnd, mem, PW_RENDERFULLCONTENT))
        else:
            ok = bool(gdi32.BitBlt(mem, 0, 0, w, h, hdc_src, 0, 0, SRCCOPY))
        # GetDIBits 要求位图不被选进 DC（部分驱动不遵守会直接返回 0），先摘出来
        gdi32.SelectObject(mem, old)
        old = 0
        got = int(gdi32.GetDIBits(mem, bmp, 0, cap_h, buf,
                                  ctypes.byref(info), DIB_RGB_COLORS))
        if got == 0:
            if not owned:
                _release_gdi_cache(cache)
            raise WindowError("GetDIBits 失败")
        arr = np.frombuffer(buf, dtype=np.uint8).reshape(cap_h, cap_w, 4)
        if crop is not None:
            ox, oy = crop
            arr = arr[oy:oy + h, ox:ox + w]
        return _bgra_to_rgb(arr), ok
    finally:
        if old and mem:
            gdi32.SelectObject(mem, old)
        if owned:
            if bmp:
                gdi32.DeleteObject(bmp)
            if mem:
                gdi32.DeleteDC(mem)
        user32.ReleaseDC(hwnd, hdc_src)


class WindowCapturer:
    """抓一个窗口的客户区；被遮挡时仍返回窗口自身画面。

    用法：
        cap = WindowCapturer(title="游戏窗口")
        frame = cap.grab()                     # RGB，客户区整幅
        crop = cap.grab_screen_rect((x, y, w, h))  # 屏幕绝对坐标裁一块
    句柄失效时会按标题重新定位（窗口重开也能接上）。
    """

    def __init__(self, hwnd: int = 0, title: str | None = None) -> None:
        enable_dpi_awareness()
        _ensure_thread_dpi()
        self._lock = threading.RLock()
        self.hwnd = int(hwnd or 0)
        self.title = str(title or "")
        self.backend = ""
        self._preferred = "printwindow"
        self._gdi_cache: dict = {}

    # ------------------------------------------------------------------ #
    def resolve(self) -> int:
        """返回有效句柄；句柄失效且给了标题时重新按标题查找。"""
        with self._lock:
            if self.hwnd and user32.IsWindow(self.hwnd):
                return self.hwnd
            self.hwnd = find_window(title=self.title or None, hwnd=self.hwnd)
            return self.hwnd

    def rect(self) -> tuple[int, int, int, int]:
        """客户区屏幕矩形（物理像素）；最小化时报错。"""
        hwnd = self.resolve()
        if is_minimized(hwnd):
            raise WindowError("窗口已最小化：最小化窗口不支持按窗口抓取")
        return window_client_rect(hwnd)

    def info(self) -> dict:
        out = {"hwnd": self.hwnd, "title": self.title, "backend": self.backend}
        try:
            hwnd = self.resolve()
            out["hwnd"] = hwnd
            out["title"] = window_title(hwnd) or self.title
            out["client"] = list(window_client_rect(hwnd))
            out["minimized"] = is_minimized(hwnd)
        except Exception as exc:
            out["error"] = str(exc)
        return out

    # ------------------------------------------------------------------ #
    def _grab_with_rect(self):
        with self._lock:
            hwnd = self.resolve()
            if is_minimized(hwnd):
                raise WindowError("窗口已最小化：最小化窗口不支持按窗口抓取")
            rect = window_client_rect(hwnd)
            w, h = rect[2], rect[3]
            order = ["printwindow", "bitblt"]
            if self._preferred in order:
                order.remove(self._preferred)
                order.insert(0, self._preferred)
            errors: list[str] = []
            for name in order:
                try:
                    img, ok = _capture_gdi(hwnd, w, h, name == "printwindow",
                                           cache=self._gdi_cache)
                except WindowError as exc:
                    errors.append(f"{name}: {exc}")
                    continue
                if not ok:
                    errors.append(f"{name}: 调用返回失败")
                    continue
                if _is_black(img):
                    errors.append(f"{name}: 黑图")
                    continue
                self._preferred = name
                self.backend = name
                return img, rect
            raise WindowError(
                "窗口抓取失败（" + "；".join(errors) + "）。"
                "常见原因：D3D/独占全屏或受保护内容无法用 GDI 取画面，"
                "或窗口已最小化。")

    def grab(self) -> np.ndarray:
        """抓客户区整幅，返回 RGB (h, w, 3)。"""
        return self._grab_with_rect()[0]

    def grab_screen_rect(self, rect) -> np.ndarray:
        """抓客户区内的一块（rect 为屏幕绝对坐标），返回 RGB。"""
        img, (cx, cy, cw, ch) = self._grab_with_rect()
        rx, ry, rw, rh = (int(round(float(v))) for v in rect)
        x1, y1 = max(rx, cx), max(ry, cy)
        x2, y2 = min(rx + rw, cx + cw), min(ry + rh, cy + ch)
        if x2 - x1 < 2 or y2 - y1 < 2:
            raise WindowError("目标矩形不在窗口客户区内")
        return np.ascontiguousarray(img[y1 - cy:y2 - cy, x1 - cx:x2 - cx])

    def close(self) -> None:
        """释放复用的 GDI 内存 DC / 位图句柄。"""
        with self._lock:
            _release_gdi_cache(getattr(self, "_gdi_cache", None))
            self.hwnd = 0

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# 抓取源配置（宿主界面写，宿主预视图 / 脚本都读这一份）
# --------------------------------------------------------------------------- #
def capture_config_path() -> str:
    return os.environ.get(CAPTURE_CONFIG_ENV) or os.path.join(
        app_dir(), CAPTURE_CONFIG_NAME)


def _coerce_config(data) -> dict:
    out = dict(DEFAULT_CAPTURE_CONFIG)
    for k, v in list(out.items()):
        if isinstance(v, dict):
            out[k] = dict(v)
        elif isinstance(v, list):
            out[k] = list(v)
    if not isinstance(data, dict):
        return out
    mode = str(data.get("mode") or "screen").strip().lower()
    out["mode"] = mode if mode in ("screen", "window") else "screen"
    out["title"] = str(data.get("title") or "").strip()
    try:
        out["hwnd"] = max(0, int(data.get("hwnd") or 0))
    except (TypeError, ValueError):
        out["hwnd"] = 0
    # YOLO 推理设备：auto / cpu / 0、1…（GPU 序号）；非法值回退 cpu
    dev = str(data.get("infer_device") or "cpu").strip().lower()
    out["infer_device"] = dev if dev in ("auto", "cpu") or dev.isdigit() else "cpu"
    # 界面恢复用的抓取源；旧配置没有该字段时留空，由界面按默认采集卡启动
    src = str(data.get("source") or "").strip().lower()
    out["source"] = src if src in ("screen", "window", "camera", "lkvm") else ""
    # 采集卡/LKVM 的画面内识别区域（像素）。这里只做非负/整数收敛，
    # 真正按当前帧尺寸夹取由界面在拿到首帧后完成。
    rect = data.get("camera_rect")
    out["camera_rect"] = None
    if isinstance(rect, (list, tuple)) and len(rect) >= 4:
        try:
            out["camera_rect"] = [max(0, int(v)) for v in rect[:4]]
        except (TypeError, ValueError):
            pass
    zones = data.get("camera_zones")
    out["camera_zones"] = {}
    if isinstance(zones, dict):
        for name, vals in zones.items():
            if not isinstance(vals, (list, tuple)) or len(vals) < 4:
                continue
            try:
                out["camera_zones"][str(name)] = [max(0, int(v)) for v in vals[:4]]
            except (TypeError, ValueError):
                continue
    out["lkvm_name"] = str(data.get("lkvm_name") or "").strip()[:128]
    out["lkvm_publish_name"] = (str(data.get("lkvm_publish_name") or "").strip()[:128]
                                or "LocalKVM_Frame_v1")
    # 窗口抓取的识别区域 / 子区域（客户区局部坐标），与采集卡字段同一套收敛规则
    wrect = data.get("window_rect")
    out["window_rect"] = None
    if isinstance(wrect, (list, tuple)) and len(wrect) >= 4:
        try:
            out["window_rect"] = [max(0, int(v)) for v in wrect[:4]]
        except (TypeError, ValueError):
            pass
    wzones = data.get("window_zones")
    out["window_zones"] = {}
    if isinstance(wzones, dict):
        for name, vals in wzones.items():
            if not isinstance(vals, (list, tuple)) or len(vals) < 4:
                continue
            try:
                out["window_zones"][str(name)] = [max(0, int(v)) for v in vals[:4]]
            except (TypeError, ValueError):
                continue
    # 上次选择的模型/脚本路径（只做字符串收敛，文件是否存在由界面校验）
    out["model_path"] = str(data.get("model_path") or "").strip()[:1024]
    out["script_path"] = str(data.get("script_path") or "").strip()[:1024]
    return out


def load_capture_config() -> dict:
    """读取抓取源配置；文件不存在 / 损坏时回到「屏幕区域」。"""
    try:
        with open(capture_config_path(), "r", encoding="utf-8") as fh:
            return _coerce_config(json.load(fh))
    except (OSError, ValueError):
        return _coerce_config(None)


def save_capture_config(data: dict) -> dict:
    """原子写入；失败只抛 OSError，由调用方记日志。"""
    payload = _coerce_config(data)
    path = capture_config_path()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    return payload
