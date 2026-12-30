"""键盘/鼠标能力层。

两件事:
1. 真实输入注入 (Win32 SendInput)，不是模拟只读监听。
   - 每次按键/按钮都会记录在 _held 集合里，停止脚本时统一补发释放，
     避免出现"按下未释放"导致系统被卡住的键位。
2. 全局输入状态读取 (pynput 监听)，供脚本查询键盘按下状态、鼠标位置与事件队列。

坐标约定
--------
* 所有坐标都是物理像素 (physical pixels)，原点为主显示器左上角 (0, 0)。
* 绝对移动既支持 "虚拟桌面坐标"(推荐，跨多显示器正确)，也支持相对位移。
* 区域框选、YOLO 检测框坐标与这里保持同一套物理像素坐标。
"""

from __future__ import annotations

import collections
import ctypes
import math
import random
import threading
import time
from contextlib import contextmanager
from ctypes import wintypes

from .background_input import BackgroundInputBackend, BackgroundInputError
from .coords import screen_point_to_abs
from .moonlight_input import MoonlightError, MoonlightKeyboardBackend
from .serial_input import (SerialHidBackend, SerialHidError, pick_port)


# --------------------------------------------------------------------------- #
# 拟人化时长采样：右偏对数正态（均值保持，P1~P99 软截断）
# 与脚本 demo_follow_me 的 _rand_lognorm_ms 同语义；这里独立实现一份是为了
# 让能力层（主程序转发 / 脚本 ms）共用同一套鼠标拟人化，不依赖脚本是否加载。
# --------------------------------------------------------------------------- #
def _lognorm_median_for_mean(mean: float, sigma: float) -> float:
    """已知均值与 sigma，反推对数正态中位数，使采样后的均值仍为 mean。"""
    return float(mean) * math.exp(-0.5 * sigma * sigma)


def _rand_lognorm(mean: float, sigma: float,
                  lo: float | None = None, hi: float | None = None) -> float:
    """右偏对数正态采样（均值=mean）；[lo, hi] 软截断（8 次重试后夹取）。"""
    mean = float(mean)
    if mean <= 0:
        return 0.0 if lo is None else max(float(lo), 0.0)
    med = _lognorm_median_for_mean(mean, sigma)
    lo_v = None if lo is None else float(lo)
    hi_v = None if hi is None else float(hi)
    for _ in range(8):
        v = med * random.lognormvariate(0.0, sigma)
        if (lo_v is None or v >= lo_v) and (hi_v is None or v <= hi_v):
            return v
    v = med * random.lognormvariate(0.0, sigma)
    if lo_v is not None:
        v = max(v, lo_v)
    if hi_v is not None:
        v = min(v, hi_v)
    return v


def _rand_range(mean, lo, hi, lognorm: bool, sigma: float = 0.4) -> float:
    """右偏对数正态（lognorm=True）或均匀（False）采样，统一截断到 [lo, hi]。"""
    lo = float(lo)
    hi = float(hi)
    if not lognorm:
        return random.uniform(lo, hi)
    return _rand_lognorm(float(mean), sigma, lo, hi)

# --------------------------------------------------------------------------- #
# Win32 基础结构
# --------------------------------------------------------------------------- #
_user32 = ctypes.WinDLL("user32", use_last_error=True)

ULONG_PTR = ctypes.c_ulonglong if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_ulong


def _looks_port_busy(exc: BaseException) -> bool:
    """串口被其它进程占用（可重试）。子进程刚被强杀时句柄还没释放就是这一类。"""
    text = f"{type(exc).__name__}: {exc}"
    return any(mark in text for mark in (
        "PermissionError", "拒绝访问", "Access is denied", "被占用",
        "cannot open port", "could not open port"))


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("union", _INPUTUNION)]


class POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class RECT(ctypes.Structure):
    _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG),
                ("right", wintypes.LONG), ("bottom", wintypes.LONG)]


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", RECT),
                ("rcWork", RECT), ("dwFlags", wintypes.DWORD)]


INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

# 鼠标事件标志
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_XDOWN = 0x0080
MOUSEEVENTF_XUP = 0x0100
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_VIRTUALDESK = 0x4000

# 键盘事件标志
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

_user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
_user32.SendInput.restype = wintypes.UINT
_user32.GetCursorPos.argtypes = (ctypes.POINTER(POINT),)
_user32.GetCursorPos.restype = wintypes.BOOL
_user32.GetAsyncKeyState.argtypes = (ctypes.c_int,)
_user32.GetAsyncKeyState.restype = ctypes.c_short
_user32.MonitorFromPoint.argtypes = (POINT, wintypes.DWORD)
_user32.MonitorFromPoint.restype = ctypes.c_void_p
_user32.GetMonitorInfoW.argtypes = (ctypes.c_void_p, ctypes.POINTER(MONITORINFO))
_user32.GetMonitorInfoW.restype = wintypes.BOOL


def virtual_screen_rect() -> tuple[int, int, int, int]:
    """返回虚拟桌面 (所有显示器合并) 的 (x, y, w, h)，物理像素。"""
    return (
        _user32.GetSystemMetrics(SM_XVIRTUALSCREEN),
        _user32.GetSystemMetrics(SM_YVIRTUALSCREEN),
        _user32.GetSystemMetrics(SM_CXVIRTUALSCREEN),
        _user32.GetSystemMetrics(SM_CYVIRTUALSCREEN),
    )


def cursor_pos() -> tuple[int, int]:
    """当前鼠标物理像素坐标 (直接问系统，绕开 Qt 的逻辑坐标缩放)。"""
    p = POINT()
    _user32.GetCursorPos(ctypes.byref(p))
    return int(p.x), int(p.y)


MONITOR_DEFAULTTONEAREST = 2


def monitor_rect_at(x: int, y: int) -> tuple[int, int, int, int]:
    """包含物理点 (x, y) 的显示器矩形 (left, top, w, h)，物理像素。

    用 Win32 MonitorFromPoint 而不是 Qt 的 screen.geometry()：Qt6 的屏幕几何是
    DIP 逻辑坐标，混合 DPI 下换回物理像素容易差一半；系统接口直接给物理像素。
    """
    hmon = _user32.MonitorFromPoint(POINT(int(x), int(y)), MONITOR_DEFAULTTONEAREST)
    info = MONITORINFO()
    info.cbSize = ctypes.sizeof(MONITORINFO)
    if not hmon or not _user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
        return virtual_screen_rect()
    r = info.rcMonitor
    return int(r.left), int(r.top), int(r.right - r.left), int(r.bottom - r.top)


# --------------------------------------------------------------------------- #
# 键名 -> 虚拟键码
# --------------------------------------------------------------------------- #
_VK = {
    "backspace": 0x08, "tab": 0x09, "enter": 0x0D, "return": 0x0D, "shift": 0x10,
    "ctrl": 0x11, "control": 0x11, "alt": 0x12, "pause": 0x13, "caps_lock": 0x14,
    "esc": 0x1B, "escape": 0x1B, "space": 0x20, "pageup": 0x21, "pagedown": 0x22,
    "end": 0x23, "home": 0x24, "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "print_screen": 0x2C, "insert": 0x2D, "delete": 0x2E, "win": 0x5B, "cmd": 0x5B,
    "rwin": 0x5C, "num_lock": 0x90, "scroll_lock": 0x91,
    "shift_l": 0x10, "shift_r": 0x10, "ctrl_l": 0x11, "ctrl_r": 0x11,
    "alt_l": 0x12, "alt_r": 0x12,
    "-": 0xBD, "=": 0xBB, "[": 0xDB, "]": 0xDD, "\\": 0xDC, ";": 0xBA, "'": 0xDE,
    ",": 0xBC, ".": 0xBE, "/": 0xBF, "`": 0xC0,
}

# 需要带 EXTENDEDKEY 标志的键
_EXTENDED = {
    0x2D, 0x2E, 0x24, 0x23, 0x21, 0x22, 0x25, 0x26, 0x27, 0x28,
    0x90, 0x2C, 0x5B, 0x5C, 0xA3, 0xA5,
}

# pynput 的 Key.xxx 名字 -> 规范化名字
_KEY_ALIASES = {
    "ctrl_l": "ctrl", "ctrl_r": "ctrl", "alt_l": "alt", "alt_r": "alt", "alt_gr": "alt",
    "shift_l": "shift", "shift_r": "shift", "cmd": "win", "cmd_l": "win", "cmd_r": "win",
    "esc": "esc", "return": "enter", "page_up": "pageup", "page_down": "pagedown",
    "print_screen": "print_screen", "scroll_lock": "scroll_lock",
}


def _vk_of(key: str) -> int:
    name = str(key).strip().lower()
    if name in _VK:
        return _VK[name]
    if len(name) == 1:
        ch = name.upper()
        if "A" <= ch <= "Z" or "0" <= ch <= "9":
            return ord(ch)
    if name.startswith("f") and name[1:].isdigit() and 1 <= int(name[1:]) <= 24:
        return 0x6F + int(name[1:])
    raise ValueError(f"未知按键名: {key!r}")


_BUTTONS = {
    "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP, 0),
    "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP, 0),
    "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP, 0),
    "x1": (MOUSEEVENTF_XDOWN, MOUSEEVENTF_XUP, 1),
    "x2": (MOUSEEVENTF_XDOWN, MOUSEEVENTF_XUP, 2),
}

# 鼠标键对应的虚拟键码 (GetAsyncKeyState 用)
_BUTTONS_VK = {"left": 0x01, "right": 0x02, "middle": 0x04, "x1": 0x05, "x2": 0x06}


def normalize_key_name(name: str) -> str:
    name = str(name).strip().lower()
    return _KEY_ALIASES.get(name, name)


# 物理输出空闲多久自动释放串口（秒）：脚本不跟随/小游戏结束后不再一直独占 COM 口，
# 下次发送时 _serial_backend() 会自动重连。
SERIAL_IDLE_CLOSE_S = 10.0


class PhysicalOutputLost(BaseException):
    """物理串口输出不可用且禁止回退本机 SendInput 时抛出的阻断异常（B1）。

    继承自 BaseException（与 ScriptStopped 对齐），确保不会被脚本业务层的
    ``except Exception:`` 静默吞掉，串口故障时能立即中止主循环并停机告警。
    """


# --------------------------------------------------------------------------- #
# 注入核心
# --------------------------------------------------------------------------- #
class InputCore:
    """线程安全的真实输入注入器，并记录"未释放"的键与按钮。

    键盘/鼠标有四个后端：
    - ``serial``：物理输出，串口 ASCII 指令发给 ESP32-S3（默认，115200 8N1）；
    - ``foreground``：Win32 SendInput，把按键发给当前前台窗口；
    - ``background``：Win32 PostMessage，直接投递到指定窗口；
    - ``moonlight``：把 SDL 键盘事件投进 Moonlight 进程，失焦也能送到远端。

    ``serial`` 首次发送时才打开串口；``allow_local_fallback=False``（默认）时，
    串口不可用直接抛 ``PhysicalOutputLost``，绝不静默回退本机 ``SendInput``。
    """

    BACKENDS = ("serial", "foreground", "background", "moonlight")

    def __init__(self, backend: str = "foreground", log_fn=None,
                 serial_port: str | None = None, background_hwnd: int = 0,
                 background_title: str = "",
                 allow_local_fallback: bool | None = None) -> None:
        self._lock = threading.RLock()
        self._closed = False
        self._held_keys: dict[int, int] = {}      # vk -> 计数（仅前台后端使用）
        self._held_buttons: dict[str, int] = {}   # button -> 计数
        self._log = log_fn or (lambda _text: None)
        self._backend = "foreground"
        # B1: serial 后端下默认禁止回退本机 SendInput，防止按键误发到控制机前台窗口
        self._allow_local_fallback = (
            bool(allow_local_fallback) if allow_local_fallback is not None else False
        )
        self._ml_disabled_reason = ""
        self._ml: MoonlightKeyboardBackend | None = None
        self._background: BackgroundInputBackend | None = None
        self._background_hwnd = int(background_hwnd or 0)
        self._background_title = str(background_title or "").strip()
        self._background_disabled_reason = ""
        self._background_suspended = False
        self._serial: SerialHidBackend | None = None
        self._serial_port = str(serial_port or "").strip()
        self._serial_disabled_reason = ""
        self._serial_suspended = False
        self._ml_suspended = False
        # 手动键盘鼠标转发：整帧接管物理串口影子状态，与增量 API 互斥
        self._manual_forward = False
        self._serial_h_warned = False
        self._type_text_warned = False
        self._move_to_warned = False
        # 串口空闲自动释放：最后一次成功发送的时间 + 收发互斥锁 + 看门狗停止信号
        self._serial_last_used = 0.0
        self._serial_io_lock = threading.RLock()
        self._serial_idle_stop = threading.Event()
        self.set_backend(backend, log=False)
        self._log(f"[输入] 输入后端={self.backend_label()}")
        threading.Thread(target=self._serial_idle_loop, daemon=True,
                         name="serial-idle-close").start()

    @property
    def serial_link_ok(self) -> bool:
        """物理串口链路当前是否健康（S1：非串口后端恒为 True，串口重连中/已断线返回 False）。"""
        if self._closed:
            return False
        if self._backend != "serial":
            return True
        if self._serial_disabled_reason:
            return False
        ser = self._serial
        if ser is None:
            return True
        return bool(getattr(ser, "link_ok", True))

    # ------------------------------ 后端管理 ------------------------------ #
    def backend_label(self) -> str:
        if self._backend == "serial":
            if self._serial_disabled_reason:
                return "前台 SendInput（串口不可用，已回退）"
            port = self._serial_port or "自动"
            state = "已连接" if self._serial is not None else "按需连接"
            return f"物理输出（串口 {port}，{state}）"
        if self._backend == "background":
            if self._background_disabled_reason:
                return "前台 SendInput（窗口后台不可用，已回退）"
            target = self._background_title or (
                f"0x{self._background_hwnd:X}" if self._background_hwnd else "未选择")
            return f"窗口后台 PostMessage（{target}）"
        if self._backend == "moonlight" and not self._ml_disabled_reason:
            return "Moonlight 后台注入（SDL_PushEvent）"
        if self._backend == "moonlight":
            return "前台 SendInput（Moonlight 不可用，已回退）"
        return "前台 SendInput"

    @property
    def backend(self) -> str:
        """请求的后端名（serial / foreground / background / moonlight）。"""
        return self._backend

    def backend_info(self) -> dict:
        reason = (self._ml_disabled_reason or self._background_disabled_reason
                  or self._serial_disabled_reason)
        if self._backend == "serial" and self._serial_disabled_reason and not self._allow_local_fallback:
            active = "disabled"
        else:
            active = "foreground" if reason else self._backend
        return {"requested": self._backend, "active": active,
                "label": self.backend_label(),
                "fallback_reason": reason,
                "allow_local_fallback": self._allow_local_fallback,
                "serial_port": self._serial_port,
                "background_hwnd": self._background_hwnd,
                "background_title": self._background_title}

    def set_backend(self, name: str, log: bool = True,
                    serial_port: str | None = None) -> None:
        """切换键鼠后端；切换前先释放旧后端按住的键并关闭旧串口。

        ``serial`` 只记录端口，首次真正发送时才打开串口（避免主程序与
        脚本子进程同时抢占同一个 COM 口）。
        """
        name = str(name or "").strip().lower()
        if name not in self.BACKENDS:
            name = "foreground"
        port = str(serial_port if serial_port is not None
                   else self._serial_port).strip()
        if (name == self._backend and not self._ml_disabled_reason
                and not self._background_disabled_reason
                and not self._serial_disabled_reason
                and (name != "serial" or port == self._serial_port)):
            return
        if self._background is not None:
            try:
                self._background.release_all()
            except Exception:
                pass
        if self._backend == "moonlight":
            self._release_moonlight()
            if self._ml is not None:
                try:
                    self._ml.close()
                except Exception:
                    pass
                self._ml = None
        with self._serial_io_lock:
            if self._serial is not None:
                try:
                    self._serial.release_all()
                except Exception:
                    pass
                try:
                    self._serial.close()
                except Exception:
                    pass
                self._serial = None
        self._backend = name
        self._serial_port = port
        self._ml_disabled_reason = ""
        self._background_disabled_reason = ""
        self._serial_disabled_reason = ""
        if log:
            if name == "serial":
                self._log(
                    f"[输入] 已切换输入后端：物理输出（串口 {port or '自动选择'}，"
                    "首次发送时连接）")
            else:
                self._log(f"[输入] 已切换输入后端：{self.backend_label()}")

    def _ml_active(self) -> bool:
        return (self._backend == "moonlight" and not self._ml_disabled_reason
                and not self._ml_suspended)

    def _ml_backend(self) -> MoonlightKeyboardBackend:
        if self._ml is None:
            self._ml = MoonlightKeyboardBackend(log_fn=self._log)
        return self._ml

    def set_background_target(self, hwnd: int = 0, title: str = "") -> None:
        self._background_hwnd = int(hwnd or 0)
        self._background_title = str(title or "").strip()
        self._background_disabled_reason = ""
        if self._background is not None:
            self._background.set_target(self._background_hwnd, self._background_title)

    def _background_active(self) -> bool:
        return (self._backend == "background"
                and not self._background_disabled_reason
                and not self._background_suspended)

    def _background_backend(self) -> BackgroundInputBackend:
        if self._background is None:
            self._background = BackgroundInputBackend(
                hwnd=self._background_hwnd, title=self._background_title,
                log_fn=self._log)
        return self._background

    def _release_background(self) -> None:
        if self._background is None:
            return
        try:
            self._background.release_all()
        except Exception as exc:
            self._log(f"[输入] 窗口后台补发抬起失败：{exc}")

    def _degrade_background(self, exc: Exception) -> None:
        if self._background_disabled_reason:
            return
        self._release_background()
        self._background_disabled_reason = f"{type(exc).__name__}: {exc}"
        self._log(f"[输入] 窗口后台输入不可用：{self._background_disabled_reason} → "
                  "已回退前台 SendInput")

    def _release_moonlight(self) -> None:
        if self._ml is None:
            return
        try:
            self._ml.release_all()
        except Exception as exc:  # noqa: BLE001 - 兜底释放失败只记日志
            self._log(f"[输入] Moonlight 补发抬起失败：{exc}")

    def _serial_active(self) -> bool:
        return (self._backend == "serial" and not self._serial_disabled_reason
                and not self._serial_suspended)

    @contextmanager
    def local_input(self):
        """临时绕过物理串口和 Moonlight，只走前台 SendInput。

        UGP1 串口不可用时的回退路径用它，保证回退动作是前台绝对移动 + 点击，
        不会又落到 Moonlight 后台注入。
        """
        with self._lock:
            prev_serial = self._serial_suspended
            prev_ml = self._ml_suspended
            prev_background = self._background_suspended
            self._serial_suspended = True
            self._ml_suspended = True
            self._background_suspended = True
        try:
            yield
        finally:
            with self._lock:
                self._serial_suspended = prev_serial
                self._ml_suspended = prev_ml
                self._background_suspended = prev_background

    def physical_label(self) -> str:
        """物理输出通道状态文案（UGP1 用，不受输入后端选择影响）。"""
        if self._serial_disabled_reason:
            return "前台 SendInput（物理输出不可用，已回退）"
        port = self._serial_port or "自动"
        state = "已连接" if self._serial is not None else "按需连接"
        return f"物理输出（串口 {port}，{state}）"

    def _serial_send(self, action) -> bool:
        """不看输入后端，强制走物理串口；失败记日志并返回 False。"""
        if self._serial_disabled_reason:
            return False
        try:
            with self._serial_io_lock:
                action(self._serial_backend())
                self._serial_last_used = time.monotonic()
            return True
        except PhysicalOutputLost:
            return False
        except Exception as exc:  # noqa: BLE001 - 依 allow_local_fallback 决定记录或返回 False
            try:
                self._degrade_serial(exc)
            except PhysicalOutputLost:
                pass
            return False

    def physical_move_abs(self, nx: int, ny: int) -> bool:
        """物理输出绝对坐标（0~32767，16384 为屏幕中心）。"""
        nx = max(0, min(32767, int(nx)))
        ny = max(0, min(32767, int(ny)))
        return self._serial_send(lambda s: s.move_abs(nx, ny))

    def physical_click(self, button: str = "left") -> bool:
        """物理输出单击（Win32 按钮名 left/right/middle）。"""
        return self._serial_send(lambda s: s.click(button))

    def physical_key_down(self, key: str) -> bool:
        """物理输出按下一个键（强制走串口、不看输入后端；发往远端）。"""
        return self._serial_send(lambda s: s.key_down(key))

    def physical_key_up(self, key: str) -> bool:
        """物理输出释放一个键（强制走串口、不看输入后端；发往远端）。"""
        return self._serial_send(lambda s: s.key_up(key))

    def physical_mouse_down(self, button: str = "left") -> bool:
        button = str(button).lower()
        return self._serial_send(lambda s: s.mouse_down(button))

    def physical_mouse_up(self, button: str = "left") -> bool:
        button = str(button).lower()
        return self._serial_send(lambda s: s.mouse_up(button))

    def physical_click_human(self, button: str = "left", *,
                             lognorm: bool = True,
                             reaction_ms=(60, 180),
                             hold_ms=(50, 120)) -> bool:
        """物理串口拟人化点击：反应延迟 + 右偏对数正态按住时长。

        与 click(human=True) 同分布，但强制走串口（远端），
        不按输入后端选择路由，避免远端转发时点到本机前端。
        """
        button = str(button).lower()
        rxn = _rand_range(
            (float(reaction_ms[0]) + float(reaction_ms[1])) / 2.0,
            float(reaction_ms[0]), float(reaction_ms[1]), lognorm) / 1000.0
        time.sleep(max(0.0, rxn))
        hold = _rand_range(
            (float(hold_ms[0]) + float(hold_ms[1])) / 2.0,
            float(hold_ms[0]), float(hold_ms[1]), lognorm) / 1000.0
        if not self.physical_mouse_down(button):
            return False
        try:
            time.sleep(max(0.0, hold))
        finally:
            ok = self.physical_mouse_up(button)
        return bool(ok)

    def close_serial(self, reason: str = "") -> None:
        """主动释放串口句柄（只关串口，不动后端/Moonlight）。

        把转发交给脚本前调用：主程序懒打开的句柄会一直占着 COM 口，
        不主动关的话脚本启动时要等空闲超时才释放，容易抢口失败。
        下次发送会按需重新打开。
        """
        with self._serial_io_lock:
            if self._serial is None:
                return
            if self._manual_forward:
                # 2026-12-18 #38：手动键鼠转发启用中不关串口——F12/停止的延迟收尾线程
                # 可能在用户重新勾选「键鼠转发」之后才跑到关闭这一步，之前会把转发刚
                # 打开的串口关掉，表现为「勾了转发没反应/过一会儿才好」。此时转发在
                # 持续发整帧状态（等价于清残留键），零帧也已按需补过，只跳过关闭。
                if reason:
                    self._log(f"[输入] 手动转发中，跳过关闭串口（{reason}）")
                return
            try:
                self._serial.release_all()
            except Exception:
                pass
            try:
                self._serial.close()
            except Exception:
                pass
            self._serial = None
        if reason:
            self._log(f"[输入] 已释放串口（{reason}），下次发送自动重连")

    # ------------------------ 手动键鼠转发（整帧接管） ------------------------ #
    def begin_manual_forward(self) -> tuple[bool, str]:
        """开始手动转发：释放残留键位并提前打开串口。

        返回 ``(ok, 失败原因)``。调用方必须保证脚本未运行、UGP1 未连接，
        否则会出现两个整帧写者互相覆盖。
        """
        self._manual_forward = True
        try:
            self.release_all()
            with self._serial_io_lock:
                self._serial_backend()
                self._serial_last_used = time.monotonic()
        except (Exception, PhysicalOutputLost) as exc:  # noqa: BLE001 - 打不开串口就不启用
            self._manual_forward = False
            return False, f"{type(exc).__name__}: {exc}"
        return True, ""

    def manual_forward_state(self, nx: int, ny: int, buttons: int = 0,
                             mod: int = 0, usages=(), wheel: int = 0) -> bool:
        """写一帧手动转发状态（0~32767 坐标 + btn/mod/k1..k6）。"""
        if not self._manual_forward:
            return False
        try:
            with self._serial_io_lock:
                ser = self._serial_backend()
                ser.set_state(nx, ny, buttons, mod, usages)
                if wheel:
                    ser.wheel(int(wheel))
                self._serial_last_used = time.monotonic()
            return True
        except PhysicalOutputLost:
            self._manual_forward = False
            return False
        except Exception as exc:  # noqa: BLE001 - 串口失效即停止转发
            self._manual_forward = False
            try:
                self._degrade_serial(exc)
            except PhysicalOutputLost:
                pass
            return False

    def end_manual_forward(self) -> None:
        """结束手动转发：补一帧零状态（若串口还开着）。"""
        if not self._manual_forward and self._serial is None:
            return
        self._manual_forward = False
        with self._serial_io_lock:
            if self._serial is not None:
                try:
                    self._serial.release_all()
                except Exception:
                    pass

    def _serial_backend(self) -> SerialHidBackend:
        """首次发送时才打开串口（避免多进程抢同一个 COM 口）。"""
        with self._lock:
            if self._closed:
                raise PhysicalOutputLost("InputCore 已关闭，拒绝重新打开串口")
        if self._serial is not None:
            return self._serial
        port = pick_port(self._serial_port)
        if not port:
            raise SerialHidError(
                "没有可用串口（请检查 ESP32 是否插好、驱动是否安装）")
        try:
            ser = SerialHidBackend(port, log_fn=self._log)
        except SerialHidError as exc:
            raise SerialHidError(str(exc)) from exc
        with self._lock:
            if self._closed:
                try:
                    ser.close()
                except Exception:
                    pass
                raise PhysicalOutputLost("InputCore 已关闭，拒绝使用新打开的串口")
        self._serial = ser
        self._serial_port = port
        self._serial_last_used = time.monotonic()
        # 打开成功即清掉"此前不可用"标记：急停时子进程还没释放 COM 口会短暂
        # PermissionError，等它退出后重试成功，若不清标记后续按键仍会走 SendInput。
        if self._serial_disabled_reason:
            self._log("[输入] 串口已恢复可用（%s）" % self._serial_disabled_reason)
            self._serial_disabled_reason = ""
        self._log(f"[输入] 物理输出已连接：{port}（115200 8N1）")
        return ser

    def _serial_try(self, action) -> bool:
        """走串口且成功返回 True；未启用或允许回退失败返回 False。

        B1: serial 后端且 allow_local_fallback=False 时，串口已失活或本次发送失败
        直接抛 PhysicalOutputLost，绝不静默落到本机 SendInput。
        """
        with self._lock:
            if self._closed:
                raise PhysicalOutputLost("InputCore 已关闭，拒绝发送键鼠输入")
        if self._backend == "serial" and not self._serial_suspended:
            if self._serial_disabled_reason and not self._allow_local_fallback:
                raise PhysicalOutputLost(
                    f"物理串口输出不可用：{self._serial_disabled_reason}")
        if not self._serial_active():
            return False
        try:
            with self._serial_io_lock:      # 和空闲释放互斥，避免发送途中被关
                action(self._serial_backend())
                self._serial_last_used = time.monotonic()
            return True
        except PhysicalOutputLost:
            raise
        except Exception as exc:  # noqa: BLE001 - 依 allow_local_fallback 决定抛异常或回退
            self._degrade_serial(exc)
            return False

    def _serial_idle_loop(self) -> None:
        """串口空闲超过 SERIAL_IDLE_CLOSE_S 就关闭句柄，下次发送自动重连。"""
        while not self._serial_idle_stop.wait(0.5):
            if self._serial is None:
                continue
            # 手动转发期间保持串口常开：目标窗口切走会暂停发帧，若此时因空闲
            # 关串口，切回来要重新等 1.2s 稳定，前几帧会丢。
            if self._manual_forward:
                continue
            with self._serial_io_lock:
                if self._serial is None:
                    continue
                ser = self._serial
                # H3: 底层串口仍有按住的键/鼠标按键或正在自动重连时绝不因空闲关闭串口
                # （避免长按爬绳/持续攻击 >10s 被悄悄松开，或与 _try_reconnect 对撞关闭）
                if (getattr(ser, "_reconnecting", False)
                        or getattr(ser, "has_held_inputs", False)
                        or bool(getattr(ser, "_units", None))
                        or bool(getattr(ser, "_buttons", None))):
                    self._serial_last_used = time.monotonic()
                    continue
                idle = time.monotonic() - self._serial_last_used
                if idle < SERIAL_IDLE_CLOSE_S:
                    continue
                self._serial = None
                try:
                    ser.close()          # 内部先 release_all，避免留下按住的键
                except Exception:
                    pass
            self._log(f"[输入] 物理输出空闲 {SERIAL_IDLE_CLOSE_S:g}s，已释放串口"
                      "（下次发送自动重连）")

    def _degrade_serial(self, exc: Exception) -> None:
        """串口打不开/写入失败：清理串口；禁止回退时抛 PhysicalOutputLost（B1）。"""
        first = not bool(self._serial_disabled_reason)
        if first:
            self._serial_disabled_reason = f"{type(exc).__name__}: {exc}"
        with self._serial_io_lock:
            if self._serial is not None:
                try:
                    self._serial.release_all()
                except Exception:
                    pass
                try:
                    self._serial.close()
                except Exception:
                    pass
                self._serial = None
        if not self._allow_local_fallback:
            if first:
                self._log(
                    f"[输入] 物理输出不可用：{self._serial_disabled_reason} → "
                    "已禁止回退本机 SendInput（抛出 PhysicalOutputLost）")
            raise PhysicalOutputLost(
                f"物理串口输出不可用：{self._serial_disabled_reason}") from exc
        if first:
            self._log(
                f"[输入] 物理输出不可用：{self._serial_disabled_reason} → "
                "已回退前台 SendInput（本次进程剩余键鼠走前台）")

    def close(self) -> None:
        """脚本退出时调用：标记已关闭，释放残留键鼠，关闭串口句柄并还原目标进程内的鼠标捕获补丁。"""
        # H4: 先置 _closed 标志，防止释放/退出窗口期被其他线程重新打开串口或发键；
        # 同时原子取出前台按住的键/按钮集合，避免跳过前台 SendInput 释放。
        with self._lock:
            self._closed = True
            fg_keys = list(self._held_keys.keys())
            fg_buttons = list(self._held_buttons.keys())
            self._held_keys.clear()
            self._held_buttons.clear()
        self._serial_idle_stop.set()
        with self._serial_io_lock:
            if self._serial is not None:
                try:
                    self._serial.close()
                except Exception:
                    pass
                self._serial = None
        if self._background is not None:
            self._release_background()
        if self._ml is not None:
            try:
                self._ml.release_all()
            except Exception:
                pass
            try:
                self._ml.close()
            except Exception:
                pass
            self._ml = None
        # 仅当确实通过前台 SendInput 按下过键/鼠标键时补发抬起，不破坏 serial 后端防火墙
        if fg_buttons or fg_keys:
            release_inputs: list[INPUT] = []
            for button in fg_buttons:
                spec = _BUTTONS.get(button)
                if spec is not None:
                    release_inputs.append(self._mouse_input(spec[1], data=spec[2]))
            for vk in fg_keys:
                release_inputs.append(self._key_input(vk, up=True))
            if release_inputs:
                try:
                    n = len(release_inputs)
                    arr = (INPUT * n)(*release_inputs)
                    _user32.SendInput(n, arr, ctypes.sizeof(INPUT))
                except Exception:
                    pass

    def _degrade(self, exc: Exception) -> None:
        """Moonlight 注入失败：清掉已按住键，永久回退前台 SendInput。"""
        if self._ml_disabled_reason:
            return
        self._ml_disabled_reason = f"{type(exc).__name__}: {exc}"
        self._release_moonlight()
        if self._ml is not None:
            try:
                self._ml.close()      # 还原目标进程里的鼠标捕获补丁
            except Exception:
                pass
            self._ml = None
        self._log(
            f"[输入] Moonlight 后台注入不可用：{self._ml_disabled_reason} → "
            "已回退前台 SendInput（本次进程剩余键鼠走前台）")

    # ------------------------------ 底层发送 ------------------------------ #
    def _send(self, inputs: list[INPUT]) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("InputCore 已关闭，拒绝发送本机 SendInput")
            # B1 硬防火墙：serial 后端且未显式进入 local_input()、且禁止本地回退时，
            # 任何键鼠路径（包括 move_to/move_by/scroll）均绝不允许落到本机 SendInput。
            if (self._backend == "serial"
                    and not self._serial_suspended
                    and not self._allow_local_fallback):
                reason = self._serial_disabled_reason or "serial 后端禁止走本机 SendInput"
                raise PhysicalOutputLost(f"物理串口输出不可用：{reason}")
        n = len(inputs)
        if n == 0:
            return
        arr = (INPUT * n)(*inputs)
        sent = _user32.SendInput(n, arr, ctypes.sizeof(INPUT))
        if sent != n:
            raise OSError(ctypes.get_last_error(), "SendInput 调用失败")

    @staticmethod
    def _mouse_input(flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> INPUT:
        inp = INPUT()
        inp.type = INPUT_MOUSE
        inp.union.mi = MOUSEINPUT(dx, dy, data & 0xFFFFFFFF, flags, 0, 0)
        return inp

    @staticmethod
    def _key_input(vk: int, up: bool, unicode_scan: int | None = None) -> INPUT:
        inp = INPUT()
        inp.type = INPUT_KEYBOARD
        flags = 0
        if up:
            flags |= KEYEVENTF_KEYUP
        if unicode_scan is not None:
            flags |= KEYEVENTF_UNICODE
            scan = unicode_scan
        else:
            scan = _user32.MapVirtualKeyW(vk, 0) if vk else 0
            if vk in _EXTENDED:
                flags |= KEYEVENTF_EXTENDEDKEY
        inp.union.ki = KEYBDINPUT(vk, scan, flags, 0, 0)
        return inp

    # ------------------------------ 鼠标 --------------------------------- #
    def move_to(self, x: int, y: int) -> None:
        """移动到虚拟桌面绝对坐标 (物理像素)。

        Moonlight 后台通道只支持相对位移；绝对移动没有等价事件，
        这里保持前台 SendInput，并在后台模式下首次调用时说明一次。
        """
        if self._serial_active():
            vx, vy, vw, vh = virtual_screen_rect()
            vw = max(vw - 1, 1)
            vh = max(vh - 1, 1)
            nx = max(0, min(32767, int(round((int(x) - vx) * 32767 / vw))))
            ny = max(0, min(32767, int(round((int(y) - vy) * 32767 / vh))))
            if self._serial_try(lambda s: s.move_abs(nx, ny)):
                return
        if self._background_active():
            try:
                bg = self._background_backend()
                cx, cy = bg.screen_to_client(int(x), int(y))
                bg.move_client(cx, cy)
                return
            except Exception as exc:
                self._degrade_background(exc)
        if self._backend == "moonlight" and not self._move_to_warned:
            self._move_to_warned = True
            self._log("[输入] move_to 无后台通道，仍使用前台绝对移动；"
                      "后台模式请用 move_by 相对位移")
        vx, vy, vw, vh = virtual_screen_rect()
        vw = max(vw - 1, 1)
        vh = max(vh - 1, 1)
        nx = int(round((int(x) - vx) * 65535 / vw))
        ny = int(round((int(y) - vy) * 65535 / vh))
        nx = max(0, min(65535, nx))
        ny = max(0, min(65535, ny))
        self._send([
            self._mouse_input(
                MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, nx, ny
            )
        ])

    def _move_screen_abs(self, x, y, client_rect, frame_size=None) -> None:
        """把屏幕点换算成 0~32767 后物理绝对发送；串口失败回退前台 move_to。

        拟人化分段移动的每一段都走这里，保证坐标换算只有一个入口。
        """
        abs_pt = screen_point_to_abs((x, y), client_rect, frame_size)
        if abs_pt is None:
            return
        if not self.physical_move_abs(*abs_pt):
            self.move_to(int(round(x)), int(round(y)))

    def move_to_screen(self, x: int, y: int, client_rect,
                       frame_size=None, *,
                       human: bool = True, lognorm: bool = True,
                       step_px: float = 30.0, step_sigma: float = 0.45,
                       gap_ms=(5, 15),
                       turn_follow_px=(3, 10), turn_windup_ms=(20, 60),
                       overshoot_px=(2, 8), overshoot_prob: float = 0.3,
                       max_steps: int = 28,
                       arc_px=(0.02, 0.06), arc_prob: float = 0.6,
                       arc_max_px: float = 24.0, tail_slow: float = 0.55,
                       min_jerk: bool = True,
                       ballistic: bool = False,
                       bezier: bool = True,
                       curvature_slow: bool = False,
                       ou_noise: bool = True, ou_tau_s: float = 0.08,
                       ou_gain: float = 0.05,
                       fitts: bool = True, fitts_a: float = 0.10,
                       fitts_b: float = 0.06,
                       target_size_px=None,
                       start_xy=None,
                       path_sink=None) -> bool:
        """按 Moonlight 客户区/画面尺寸移动到屏幕点。

        与主程序 UGP1 转发共用 ``app.coords`` 的换算。human=True 时走
        光标移动拟人化（与键盘方向键的全链路转身对齐）：
        - 换向（目标方向与上一次移动方向相反）时，先沿旧方向惯性走一小段，
          再枢轴停顿，然后朝新目标走；
        - 长距离分段移动，每段位移与段间间隔都走右偏对数正态（多数小段、偶尔大段）；
        - 部分移动叠加垂直于路径的正弦弧线（人类轨迹通常带曲率），
          末段步长递减收敛（接近目标放慢）；
        - 落点可选过冲再拉回。
        human=False 时一次性绝对定位，保持旧行为。
        客户区/画面尺寸无效时返回 False。
        """
        abs_pt = screen_point_to_abs((x, y), client_rect, frame_size)
        if abs_pt is None:
            return False
        if not human:
            if self.physical_move_abs(*abs_pt):
                return True
            self.move_to(x, y)
            return True

        cx = getattr(self, '_cursor_x', None)
        cy = getattr(self, '_cursor_y', None)
        if cx is None or cy is None:
            # 首次移动：起点优先取调用方给的上次落点（start_xy，即上一次转发
            # 的最终位置）——从那里起步，光标不会瞬移；没有历史落点时才在
            # 目标附近随机建点兜底（仍不是直接瞬移到最终落点）。
            sx, sy = None, None
            if isinstance(start_xy, (list, tuple)) and len(start_xy) >= 2:
                try:
                    sx, sy = float(start_xy[0]), float(start_xy[1])
                except (TypeError, ValueError):
                    sx, sy = None, None
            if sx is None or sy is None:
                left, top, width, height = [float(v) for v in client_rect[:4]]
                radius = _rand_range(100.0, 60.0, 150.0, lognorm, sigma=0.35)
                angle = random.uniform(0.0, math.tau)
                sx = min(max(float(x) + math.cos(angle) * radius, left + 1),
                         left + width - 2)
                sy = min(max(float(y) + math.sin(angle) * radius, top + 1),
                         top + height - 2)
                self._move_screen_abs(sx, sy, client_rect, frame_size)
            cx, cy = float(sx), float(sy)
            self._cursor_x = float(cx)
            self._cursor_y = float(cy)
            self._cursor_last_dx = 0.0
            self._cursor_last_dy = 0.0

        dx = float(x) - cx
        dy = float(y) - cy
        dist = math.hypot(dx, dy)
        ldx = float(getattr(self, '_cursor_last_dx', 0.0) or 0.0)
        ldy = float(getattr(self, '_cursor_last_dy', 0.0) or 0.0)
        base_x, base_y = cx, cy

        # 换向拟人化：旧方向惯性 → 枢轴停顿
        if dist > 1.0 and (ldx * dx + ldy * dy) < 0.0:
            old_len = math.hypot(ldx, ldy)
            if old_len > 1e-6:
                ux, uy = ldx / old_len, ldy / old_len
                follow_mean = (float(turn_follow_px[0])
                               + float(turn_follow_px[1])) / 2.0
                follow = _rand_range(follow_mean,
                                     float(turn_follow_px[0]),
                                     float(turn_follow_px[1]), lognorm)
                ix = base_x + ux * follow
                iy = base_y + uy * follow
                self._move_screen_abs(ix, iy, client_rect, frame_size)
                base_x, base_y = ix, iy
                windup = _rand_range(
                    (float(turn_windup_ms[0]) + float(turn_windup_ms[1])) / 2.0,
                    float(turn_windup_ms[0]),
                    float(turn_windup_ms[1]), lognorm) / 1000.0
                time.sleep(max(0.0, windup))
                dx = float(x) - base_x
                dy = float(y) - base_y
                dist = math.hypot(dx, dy)

        # 分段移动（右偏对数正态段长，归一化保证终点精确）
        if dist > 1.0:
            step_px = max(1.0, float(step_px))
            n = max(1, int(round(dist / step_px)))
            n = min(n, max(1, int(max_steps)))
            # Fitts 律时长模型（默认关）：移动耗时随 距离/目标尺寸 对数增长，
            # 折回采样点数（段间隔仍走右偏对数正态，节奏不变只改时长）。
            if bool(fitts):
                try:
                    _w = float(target_size_px) if target_size_px is not None \
                        else random.uniform(16.0, 24.0)
                except (TypeError, ValueError):
                    _w = random.uniform(16.0, 24.0)
                if _w <= 1.0:
                    _w = random.uniform(16.0, 24.0)
                _mt = max(0.08, float(fitts_a) + float(fitts_b)
                          * math.log2(1.0 + dist / _w))
                _gap_mean = ((float(gap_ms[0]) + float(gap_ms[1])) / 2.0) / 1000.0
                n = max(2, min(max(1, int(max_steps)),
                               int(round(_mt / max(0.005, _gap_mean)))))
            # 弧线偏转：贝塞尔曲线（默认关，替代直线+正弦弧）或原正弦弧
            bez = bool(bezier)
            ctrl = None
            arc_amp = 0.0
            try:
                _alo, _ahi = float(arc_px[0]), float(arc_px[1])
                if _ahi > 0.0 and random.random() < float(arc_prob):
                    _ratio = _rand_range((_alo + _ahi) / 2.0, _alo, _ahi,
                                         lognorm, sigma=0.4)
                    _amp = (min(float(arc_max_px), dist * _ratio)
                            * random.choice((-1.0, 1.0)))
                    if bez:
                        # 二次贝塞尔控制点 = 路径中点 + 垂直随机偏置
                        ctrl = (0.5 * (base_x + x) + (-dy / dist) * _amp,
                                0.5 * (base_y + y) + (dx / dist) * _amp)
                    else:
                        arc_amp = _amp
            except (TypeError, ValueError):
                ctrl = None
                arc_amp = 0.0
            # 两阶段瞄准（默认关）：弹道段先到目标邻域 86%~96%，再 1~3 次慢速修正。
            e_x, e_y = x, y
            if bool(ballistic):
                _frac = random.uniform(0.86, 0.96)
                e_x = base_x + dx * _frac
                e_y = base_y + dy * _frac
            e_dx = float(e_x) - base_x
            e_dy = float(e_y) - base_y
            e_dist = math.hypot(e_dx, e_dy)
            if n <= 1 or e_dist <= 1.0:
                if callable(path_sink):
                    try:
                        path_sink(float(e_x), float(e_y))
                    except Exception:
                        pass
                self._move_screen_abs(e_x, e_y, client_rect, frame_size)
            else:
                sigma = float(step_sigma)
                if bool(min_jerk):
                    # min-jerk 钟形速度剖面（默认关）：位置按五阶多项式推进，
                    # 段权重取相邻累计差，天然「起步慢-中段快-收尾慢」。
                    _acc_p = [10.0 * (i / n) ** 3 - 15.0 * (i / n) ** 4
                              + 6.0 * (i / n) ** 5 for i in range(1, n + 1)]
                    weights = [_acc_p[0]]
                    for _i in range(1, n):
                        weights.append(_acc_p[_i] - _acc_p[_i - 1])
                else:
                    if lognorm:
                        weights = [_rand_lognorm(1.0, sigma, 0.3, 3.0)
                                   for _ in range(n)]
                    else:
                        weights = [random.uniform(0.3, 3.0) for _ in range(n)]
                    # 末段减速：随机段长叠加递减包络后，强制序列非递增
                    # （人类收手前只减不增，随机性保留在相邻段的比值上）。
                    # 单纯乘减速因子会被 0.3~3.0 的随机跨度压过，减速不稳定。
                    _slow = max(0.0, min(0.9, float(tail_slow)))
                    if _slow > 0.0 and n > 1:
                        for _i in range(n):
                            weights[_i] *= 1.0 - _slow * _i / n
                        for _i in range(n - 2, -1, -1):
                            if weights[_i] < weights[_i + 1]:
                                weights[_i] = weights[_i + 1] * random.uniform(1.0, 1.35)
                        if sum(weights) <= 0.0:
                            weights = [1.0] * n
                wsum = sum(weights)
                # OU 低频噪声：沿轨迹逐段推进均值回归过程，配合 sin(pi*t) 包络保证起终点精确
                ou_on = bool(ou_noise)
                ou_off = 0.0
                _ou_decay = 1.0
                _ou_sigma = 0.0
                if ou_on:
                    try:
                        ou_off = float(getattr(self, "_ou_offset", 0.0) or 0.0)
                    except (TypeError, ValueError):
                        ou_off = 0.0
                    _tau = max(0.02, float(ou_tau_s))
                    _gain = max(0.0, float(ou_gain))
                    _dt = max(0.004, ((float(gap_ms[0]) + float(gap_ms[1]))
                                      / 2.0) / 1000.0)
                    _ratio = min(1.0, _dt / _tau)
                    _ou_decay = 1.0 - _ratio
                    _ou_sigma = _gain * step_px * math.sqrt(_ratio)
                # 曲率耦合系数每条轨迹采样一次，避免循环内重抽导致参数 t 局部抖动/倒退
                _kc = random.uniform(0.45, 0.75) if bool(curvature_slow) else 0.0
                acc = 0.0
                for i in range(n):
                    acc += weights[i]
                    t = acc / wsum
                    if bez:
                        if _kc > 0.0:
                            t = t + (_kc / (2.0 * math.pi)) * math.sin(
                                2.0 * math.pi * t)
                            t = min(max(t, 0.0), 1.0)
                        if ctrl is not None:
                            _cx0, _cy0 = ctrl
                            wx = ((1.0 - t) ** 2 * base_x
                                  + 2.0 * (1.0 - t) * t * _cx0 + t * t * e_x)
                            wy = ((1.0 - t) ** 2 * base_y
                                  + 2.0 * (1.0 - t) * t * _cy0 + t * t * e_y)
                        else:
                            wx = base_x + e_dx * t
                            wy = base_y + e_dy * t
                    else:
                        wx = base_x + e_dx * t
                        wy = base_y + e_dy * t
                        if arc_amp:
                            _s = math.sin(math.pi * t)
                            wx += (-e_dy / e_dist) * arc_amp * _s
                            wy += (e_dx / e_dist) * arc_amp * _s
                    if ou_on:
                        ou_off = ou_off * _ou_decay + _ou_sigma * random.gauss(0.0, 1.0)
                        _env = math.sin(math.pi * t)
                        wx += (-e_dy / e_dist) * ou_off * _env
                        wy += (e_dx / e_dist) * ou_off * _env
                if ou_on:
                    self._ou_offset = ou_off
                    if callable(path_sink):
                        try:
                            path_sink(float(wx), float(wy))
                        except Exception:
                            pass
                    self._move_screen_abs(wx, wy, client_rect, frame_size)
                    if i < n - 1:
                        gap = _rand_range(
                            (float(gap_ms[0]) + float(gap_ms[1])) / 2.0,
                            float(gap_ms[0]),
                            float(gap_ms[1]), lognorm) / 1000.0
                        time.sleep(max(0.0, gap))
            # 两阶段修正段：1~3 次小步逼近真实目标（每次吃掉剩余误差的 40%~85%），
            # 段间停顿右偏对数正态 60~180ms，最后强制精确落点。
            if bool(ballistic) and (abs(x - e_x) > 1.5 or abs(y - e_y) > 1.5):
                for _ in range(random.randint(1, 3)):
                    _rx = x - e_x
                    _ry = y - e_y
                    if math.hypot(_rx, _ry) <= 1.5:
                        break
                    _k = random.uniform(0.4, 0.85)
                    e_x += _rx * _k
                    e_y += _ry * _k
                    if callable(path_sink):
                        try:
                            path_sink(float(e_x), float(e_y))
                        except Exception:
                            pass
                    self._move_screen_abs(e_x, e_y, client_rect, frame_size)
                    time.sleep(_rand_range(0.12, 0.06, 0.18, lognorm, sigma=0.4))
                self._move_screen_abs(x, y, client_rect, frame_size)
        else:
            if callable(path_sink):
                try:
                    path_sink(float(x), float(y))
                except Exception:
                    pass
            self._move_screen_abs(x, y, client_rect, frame_size)

        # 落点过冲（只在有明显位移时）
        if (overshoot_px and dist > float(step_px)
                and random.random() < float(overshoot_prob)):
            olen = math.hypot(dx, dy)
            if olen > 1e-6:
                om = (float(overshoot_px[0]) + float(overshoot_px[1])) / 2.0
                opx = _rand_range(om, float(overshoot_px[0]),
                                  float(overshoot_px[1]), lognorm, sigma=0.5)
                ox = float(x) + (dx / olen) * opx
                oy = float(y) + (dy / olen) * opx
                self._move_screen_abs(ox, oy, client_rect, frame_size)
                gap = _rand_range(
                    (float(gap_ms[0]) + float(gap_ms[1])) / 2.0,
                    float(gap_ms[0]), float(gap_ms[1]), lognorm) / 1000.0
                time.sleep(max(0.0, gap))
                self._move_screen_abs(x, y, client_rect, frame_size)

        self._cursor_x = float(x)
        self._cursor_y = float(y)
        self._cursor_last_dx = float(x) - cx
        self._cursor_last_dy = float(y) - cy
        return True

    def set_cursor_model(self, x: float, y: float) -> None:
        """同步指针模型位置（键鼠转发/外部链路移动过远端光标后交接）。

        下次 move_to_screen 的拟人化移动从该点起步，不再从旧模型或随机近点出发。
        """
        try:
            self._cursor_x = float(x)
            self._cursor_y = float(y)
            self._cursor_last_dx = 0.0
            self._cursor_last_dy = 0.0
        except (TypeError, ValueError):
            pass

    def move_by(self, dx: int, dy: int) -> None:
        """相对当前光标移动 (像素)。物理输出按 0~32767 单位换算后发 MR。"""
        if self._serial_active():
            _, _, vw, vh = virtual_screen_rect()
            vw = max(vw - 1, 1)
            vh = max(vh - 1, 1)
            ndx = int(round(int(dx) * 32767 / vw))
            ndy = int(round(int(dy) * 32767 / vh))
            if not (ndx or ndy):
                return          # 位移小到不足一个单位，别漏回前台再动一次
            if self._serial_try(lambda s: s.move_rel(ndx, ndy)):
                return
        if self._background_active():
            try:
                bg = self._background_backend()
                sx, sy = cursor_pos()
                cx, cy = bg.screen_to_client(sx, sy)
                bg.move_client(cx + int(dx), cy + int(dy))
                return
            except Exception as exc:
                self._degrade_background(exc)
        if self._ml_active():
            try:
                self._ml_backend().move_by(int(dx), int(dy))
                return
            except Exception as exc:  # noqa: BLE001 - 统一回退前台
                self._degrade(exc)
        self._send([self._mouse_input(MOUSEEVENTF_MOVE, int(dx), int(dy))])

    def mouse_down(self, button: str = "left") -> None:
        button = button.lower()
        if button not in _BUTTONS:
            raise ValueError(f"未知鼠标键: {button}")
        if self._serial_try(lambda s: s.mouse_down(button)):
            return
        if self._background_active():
            try:
                self._background_backend().mouse_down(button)
                return
            except Exception as exc:
                self._degrade_background(exc)
        if self._ml_active():
            try:
                self._ml_backend().mouse_down(button)
                return
            except Exception as exc:  # noqa: BLE001
                self._degrade(exc)
        down_flag, _, xdata = _BUTTONS[button]
        self._send([self._mouse_input(down_flag, data=xdata)])
        with self._lock:
            self._held_buttons[button] = self._held_buttons.get(button, 0) + 1

    def mouse_up(self, button: str = "left") -> None:
        button = button.lower()
        if button not in _BUTTONS:
            raise ValueError(f"未知鼠标键: {button}")
        if self._serial_try(lambda s: s.mouse_up(button)):
            return
        if self._background_active():
            try:
                self._background_backend().mouse_up(button)
                return
            except Exception as exc:
                self._degrade_background(exc)
        if self._ml_active():
            try:
                self._ml_backend().mouse_up(button)
                return
            except Exception as exc:  # noqa: BLE001
                self._degrade(exc)
        _, up_flag, xdata = _BUTTONS[button]
        self._send([self._mouse_input(up_flag, data=xdata)])
        with self._lock:
            self._held_buttons.pop(button, None)

    def click(self, button: str = "left", count: int = 1,
              interval: float = 0.08, *,
              human: bool = True, lognorm: bool = True,
              reaction_ms=(60, 180), hold_ms=(50, 120)) -> None:
        """鼠标点击。human=False（默认）保持原即时行为。

        human=True 时走拟人化：先等一段右偏对数正态的「反应延迟」再按下，
        按住时长也是右偏对数正态（多数短按、偶尔长按），模拟人点鼠标的节奏。
        """
        button = str(button).lower()
        if not human:
            if self._serial_active():
                serial_done = True
                for i in range(max(1, int(count))):
                    if not self._serial_try(lambda s, b=button: s.click(b)):
                        serial_done = False
                        break
                    if i < count - 1:
                        time.sleep(max(0.0, interval))
                if serial_done:
                    return
            for i in range(max(1, int(count))):
                self.mouse_down(button)
                try:
                    pass
                finally:
                    self.mouse_up(button)
                if i < count - 1:
                    time.sleep(max(0.0, interval))
            return
        # 拟人化点击：反应延迟 + 按住时长（右偏对数正态，lognorm=False 时均匀）
        rxn = _rand_range(
            (float(reaction_ms[0]) + float(reaction_ms[1])) / 2.0,
            float(reaction_ms[0]), float(reaction_ms[1]), lognorm) / 1000.0
        time.sleep(max(0.0, rxn))
        for i in range(max(1, int(count))):
            hold = _rand_range(
                (float(hold_ms[0]) + float(hold_ms[1])) / 2.0,
                float(hold_ms[0]), float(hold_ms[1]), lognorm) / 1000.0
            self.mouse_down(button)
            try:
                time.sleep(max(0.0, hold))
            finally:
                try:
                    self.mouse_up(button)
                except (Exception, PhysicalOutputLost):
                    pass
            if i < count - 1:
                if lognorm and interval > 0:
                    gap = _rand_lognorm(float(interval), 0.35,
                                        float(interval) * 0.5,
                                        float(interval) * 2.0)
                else:
                    gap = float(interval)
                time.sleep(max(0.0, gap))

    def double_click(self, button: str = "left", interval: float = 0.08,
                     *, human: bool = True) -> None:
        self.click(button, count=2, interval=interval, human=human)

    def _human_move_abs(self, x: int, y: int, lognorm: bool = True) -> None:
        """前台/串口的客户区点击兜底：分段移动、换向停顿、右偏时长。"""
        cx, cy = cursor_pos()
        dx, dy = float(x - cx), float(y - cy)
        dist = math.hypot(dx, dy)
        if dist <= 1.0:
            self.move_to(int(x), int(y))
            return
        last_dx = float(getattr(self, "_client_last_dx", 0.0) or 0.0)
        last_dy = float(getattr(self, "_client_last_dy", 0.0) or 0.0)
        base_x, base_y = float(cx), float(cy)
        if last_dx * dx + last_dy * dy < 0.0:
            old_len = math.hypot(last_dx, last_dy)
            if old_len > 1e-6:
                follow = _rand_range(6.0, 3.0, 10.0, lognorm)
                base_x += last_dx / old_len * follow
                base_y += last_dy / old_len * follow
                self.move_to(int(round(base_x)), int(round(base_y)))
                pause = _rand_range(40.0, 20.0, 60.0, lognorm) / 1000.0
                time.sleep(max(0.0, pause))
                dx, dy = float(x) - base_x, float(y) - base_y
        n = max(1, min(12, int(round(math.hypot(dx, dy) / 35.0))))
        weights = ([_rand_lognorm(1.0, 0.4, 0.35, 2.8) for _ in range(n)]
                   if lognorm else [random.uniform(0.35, 2.8) for _ in range(n)])
        # 末段减速 + 弧线偏转：与 move_to_screen 同口径（人类收手放慢、轨迹带曲率）。
        # 减速用「递减包络 + 强制非递增」保证末段一定最小，不被随机跨度压过。
        if n > 1:
            for _i in range(n):
                weights[_i] *= 1.0 - 0.55 * _i / n
            for _i in range(n - 2, -1, -1):
                if weights[_i] < weights[_i + 1]:
                    weights[_i] = weights[_i + 1] * random.uniform(1.0, 1.35)
            if sum(weights) <= 0.0:
                weights = [1.0] * n
        arc_amp = 0.0
        if dist > 40.0 and random.random() < 0.6:
            arc_amp = min(20.0, dist * random.uniform(0.02, 0.06)) \
                * random.choice((-1.0, 1.0))
        total = sum(weights)
        acc = 0.0
        for i, weight in enumerate(weights):
            acc += weight
            t = acc / total
            wx = base_x + dx * t
            wy = base_y + dy * t
            if arc_amp:
                _s = math.sin(math.pi * t)
                wx += (-dy / dist) * arc_amp * _s
                wy += (dx / dist) * arc_amp * _s
            self.move_to(int(round(wx)), int(round(wy)))
            if i < n - 1:
                gap = _rand_range(9.0, 5.0, 15.0, lognorm) / 1000.0
                time.sleep(max(0.0, gap))
        self._client_last_dx = float(x) - float(cx)
        self._client_last_dy = float(y) - float(cy)

    def click_client(self, x: int, y: int, button: str = "left", count: int = 1,
                     interval: float = 0.08, *, human: bool = True,
                     lognorm: bool = True, reaction_ms=(60, 180),
                     hold_ms=(50, 120)) -> None:
        """点击目标窗口客户区坐标；后台用 PostMessage，其它后端拟人移动后点击。"""
        if self._background_active():
            try:
                bg = self._background_backend()
                bg.move_client(int(x), int(y))
                for i in range(max(1, int(count))):
                    if human:
                        delay = _rand_range(
                            (float(reaction_ms[0]) + float(reaction_ms[1])) / 2.0,
                            float(reaction_ms[0]), float(reaction_ms[1]), lognorm)
                        time.sleep(max(0.0, delay / 1000.0))
                    bg.mouse_down(button, int(x), int(y))
                    try:
                        if human:
                            hold = _rand_range(
                                (float(hold_ms[0]) + float(hold_ms[1])) / 2.0,
                                float(hold_ms[0]), float(hold_ms[1]), lognorm)
                            time.sleep(max(0.0, hold / 1000.0))
                    finally:
                        bg.mouse_up(button, int(x), int(y))
                    if i + 1 < count:
                        gap = (_rand_lognorm(float(interval), 0.35,
                                             float(interval) * 0.5,
                                             float(interval) * 2.0)
                               if lognorm else float(interval))
                        time.sleep(max(0.0, gap))
                return
            except Exception as exc:
                self._degrade_background(exc)
        try:
            sx, sy = self._background_backend().client_to_screen(int(x), int(y))
        except Exception as exc:
            raise BackgroundInputError(f"客户区坐标换算失败：{exc}") from exc
        if human:
            self._human_move_abs(sx, sy, lognorm)
        else:
            self.move_to(sx, sy)
        self.click(button, count, interval, human=human, lognorm=lognorm,
                   reaction_ms=reaction_ms, hold_ms=hold_ms)

    def mouse_wheel_client(self, x: int, y: int, clicks: float,
                           horizontal: bool = False, *, human: bool = True) -> None:
        """向客户区坐标滚轮；WM_MOUSEWHEEL 的 lParam 自动换算为屏幕坐标。"""
        if self._background_active():
            try:
                bg = self._background_backend()
                bg.move_client(int(x), int(y))
                bg.wheel_client(int(x), int(y), clicks, horizontal)
                return
            except Exception as exc:
                self._degrade_background(exc)
        sx, sy = self._background_backend().client_to_screen(int(x), int(y))
        if human:
            self._human_move_abs(sx, sy)
        else:
            self.move_to(sx, sy)
        self.scroll(clicks, horizontal)

    def scroll(self, clicks: float, horizontal: bool = False) -> None:
        if self._serial_active():
            if horizontal:
                if not self._serial_h_warned:
                    self._serial_h_warned = True
                    self._log("[输入] 物理输出（串口）不支持水平滚轮，已忽略")
            else:
                delta = int(round(float(clicks)))  # 固件 W 为 -127~127 的滚轮增量
                if delta and self._serial_try(lambda s: s.wheel(delta)):
                    return
            return
        data = int(round(float(clicks) * 120))
        if data == 0:
            return
        if self._background_active():
            try:
                self._background_backend().wheel(float(clicks), bool(horizontal))
                return
            except Exception as exc:
                self._degrade_background(exc)
        if self._ml_active():
            try:
                self._ml_backend().wheel(float(clicks), bool(horizontal))
                return
            except Exception as exc:  # noqa: BLE001
                self._degrade(exc)
        flag = MOUSEEVENTF_HWHEEL if horizontal else MOUSEEVENTF_WHEEL
        self._send([self._mouse_input(flag, data=data)])

    # ------------------------------ 键盘 --------------------------------- #
    def key_down(self, key: str) -> None:
        serial_ok = self._serial_try(lambda s: s.key_down(key))
        if str(key).strip().lower() in ("esc", "escape"):
            # 测谎结束按 ESC 时记录实际下发路径，便于排查「像是没按」的问题
            if serial_ok:
                path = f"物理串口 {self._serial_port or '(自动)'}"
            elif self._ml_active():
                path = "Moonlight 后台注入"
            else:
                path = "前台 SendInput（本机，不是远端游戏）"
            self._log(f"[输入] ESC 下发路径={path}")
        if serial_ok:
            return
        vk = _vk_of(key)
        if self._background_active():
            try:
                self._background_backend().key_down(key, vk)
                return
            except Exception as exc:
                self._degrade_background(exc)
        if self._ml_active():
            try:
                self._ml_backend().key_down(key)
                return
            except Exception as exc:  # noqa: BLE001 - 统一回退前台
                self._degrade(exc)
        self._send([self._key_input(vk, up=False)])
        with self._lock:
            self._held_keys[vk] = self._held_keys.get(vk, 0) + 1

    def key_up(self, key: str) -> None:
        if self._serial_try(lambda s: s.key_up(key)):
            return
        vk = _vk_of(key)
        if self._background_active():
            try:
                self._background_backend().key_up(key, vk)
                return
            except Exception as exc:
                self._degrade_background(exc)
        if self._ml_active():
            try:
                self._ml_backend().key_up(key)
                return
            except Exception as exc:  # noqa: BLE001 - 统一回退前台
                self._degrade(exc)
        self._send([self._key_input(vk, up=True)])
        with self._lock:
            self._held_keys.pop(vk, None)

    def press(self, *keys: str) -> None:
        for k in keys:
            self.key_down(k)

    def release(self, *keys: str) -> None:
        for k in keys:
            self.key_up(k)

    def tap(self, key: str, times: int = 1, interval: float = 0.08,
            *, human: bool = True) -> None:
        for i in range(max(1, int(times))):
            self.key_down(key)
            try:
                if human:
                    time.sleep(_rand_lognorm(0.065, 0.35, 0.038, 0.130))
            finally:
                try:
                    self.key_up(key)
                except (Exception, PhysicalOutputLost):
                    pass
            if i < times - 1:
                if human and interval > 0:
                    gap = _rand_lognorm(max(0.04, float(interval)), 0.35,
                                        max(0.03, float(interval) * 0.5),
                                        max(0.08, float(interval) * 2.0))
                else:
                    gap = max(0.0, float(interval))
                time.sleep(gap)

    def hotkey(self, *keys: str, human: bool = True) -> None:
        """组合键，例如 hotkey('ctrl', 'c')。按顺序按下，逆序释放。"""
        pressed: list[str] = []
        try:
            for k in keys:
                self.key_down(k)
                pressed.append(k)
                time.sleep(_rand_lognorm(0.032, 0.35, 0.018, 0.070) if human else 0.01)
            if human and pressed:
                time.sleep(_rand_lognorm(0.055, 0.35, 0.035, 0.110))
        finally:
            for idx, k in enumerate(reversed(pressed)):
                try:
                    self.key_up(k)
                except Exception:
                    pass
                if human and idx < len(pressed) - 1:
                    time.sleep(_rand_lognorm(0.025, 0.35, 0.012, 0.055))

    def type_text(self, text: str, interval: float = 0.085, *, human: bool = True) -> None:
        """以 Unicode 方式输入任意文本 (支持中文/emoji，不受键盘布局影响)。

        物理输出（串口）只支持可打印 ASCII，非 ASCII 字符会跳过并提示一次。
        窗口后台用 WM_CHAR；Moonlight 后台通道没有 Unicode 注入路径，仍走前台。
        """
        if self._background_active():
            try:
                bg = self._background_backend()
                for ch in str(text):
                    bg.type_text(ch)
                    if interval > 0:
                        pause = _rand_lognorm(float(interval), 0.4,
                                              float(interval) * 0.5,
                                              float(interval) * 2.0)
                        time.sleep(max(0.0, pause))
                return
            except Exception as exc:
                self._degrade_background(exc)
        if self._backend == "serial" and not self._serial_suspended:
            if self._serial_disabled_reason and not self._allow_local_fallback:
                raise PhysicalOutputLost(
                    f"物理串口输出不可用：{self._serial_disabled_reason}")
        if self._serial_active():
            try:
                skipped = 0
                for ch in str(text):
                    tok = None
                    if ch == "\n":
                        tok = "ENTER"
                    elif ch == "\t":
                        tok = "TAB"
                    elif 0x20 <= ord(ch) < 0x7F:
                        tok = ch
                    else:
                        skipped += 1
                    if tok is not None:
                        with self._serial_io_lock:
                            self._serial_backend().key_click(tok)
                            self._serial_last_used = time.monotonic()
                    if interval > 0:
                        pause = (_rand_lognorm(float(interval), 0.4,
                                               float(interval) * 0.5,
                                               float(interval) * 2.0)
                                 if human else float(interval))
                        time.sleep(max(0.0, pause))
                if skipped and not self._type_text_warned:
                    self._type_text_warned = True
                    self._log(f"[输入] 物理输出只支持 ASCII，已跳过 {skipped} 个非 ASCII 字符")
                return
            except PhysicalOutputLost:
                raise
            except Exception as exc:  # noqa: BLE001 - 依 allow_local_fallback 决定抛异常或回退
                self._degrade_serial(exc)
        if self._backend == "moonlight" and not self._type_text_warned:
            self._type_text_warned = True
            self._log("[输入] type_text 无后台通道，仍使用前台 Unicode 注入")
        for ch in str(text):
            if ch == "\n":
                self.tap("enter")
                continue
            if ch == "\t":
                self.tap("tab")
                continue
            encoded = ch.encode("utf-16-le")
            units = [int.from_bytes(encoded[i:i + 2], "little") for i in range(0, len(encoded), 2)]
            downs = [self._key_input(0, up=False, unicode_scan=u) for u in units]
            ups = [self._key_input(0, up=True, unicode_scan=u) for u in units]
            self._send(downs + ups)
            if interval > 0:
                pause = (_rand_lognorm(float(interval), 0.4,
                                       float(interval) * 0.5,
                                       float(interval) * 2.0)
                         if human else float(interval))
                time.sleep(max(0.0, pause))

    def replace_text(self, text: str, interval: float = 0.045) -> None:
        """全选当前字段并替换文本；组合键和逐字间隔均为右偏对数正态。"""
        ctrl_down = False
        a_down = False
        try:
            ctrl_down = True
            self.key_down("ctrl")
            time.sleep(_rand_lognorm(0.025, 0.35, 0.012, 0.060))
            a_down = True
            self.key_down("a")
            time.sleep(_rand_lognorm(0.055, 0.4, 0.030, 0.120))
        finally:
            if a_down:
                try:
                    self.key_up("a")
                except Exception:
                    pass
            if ctrl_down:
                try:
                    self.key_up("ctrl")
                except Exception:
                    pass
        time.sleep(_rand_lognorm(0.045, 0.35, 0.020, 0.100))
        for ch in str(text):
            self.type_text(ch, interval=0)
            if float(interval) > 0:
                time.sleep(_rand_lognorm(float(interval), 0.4,
                                         float(interval) * 0.5,
                                         float(interval) * 2.0))

    def release_all_keys(self) -> None:
        """05 §7 统一命名：立即释放全部键鼠，不做拟人化延迟。"""
        self.release_all()

    # ------------------------------ 安全释放 ----------------------------- #
    def release_all(self) -> None:
        """补发所有未释放的键与鼠标按钮。停止脚本/退出程序时必调。"""
        with self._serial_io_lock:
            ser = self._serial
        if ser is not None:
            try:
                ser.release_all()
            except Exception:
                pass
        # 两个后台后端各自保存按下集合；释放失败只记日志，继续清其它通道。
        self._release_background()
        if self._ml is not None:
            self._release_moonlight()
        with self._lock:
            keys = list(self._held_keys.keys())
            buttons = list(self._held_buttons.keys())
            self._held_keys.clear()
            self._held_buttons.clear()
        for button in buttons:
            try:
                _, up_flag, xdata = _BUTTONS[button]
                self._send([self._mouse_input(up_flag, data=xdata)])
            except (Exception, PhysicalOutputLost):
                pass
        # 后台模式下 _held_keys 应为空；有值说明已降级到前台，这里照常补 up
        for vk in keys:
            try:
                self._send([self._key_input(vk, up=True)])
            except (Exception, PhysicalOutputLost):
                pass

    def force_release_all(self, extra_keys=()) -> dict | None:
        """停止/急停：补发完整释放（串口 + Moonlight + 系统真实按下的键）。

        串口段不依赖本进程是否记录过按键：脚本可能被强杀，来不及发 KU。
        会按需打开串口，按固定键表 + extra_keys 补 KU/U；返回补发清单。
        """
        info: dict | None = None
        if self._serial_disabled_reason:
            self._log(f"[输入] 串口此前标记不可用（{self._serial_disabled_reason}），"
                      "急停仍尝试重连补发")
        sent: dict = {}

        def action(s):
            sent.update(s.force_release_all(extra_keys))

        # 急停时子进程可能还没真正退出，COM 口仍被它占着（PermissionError 13）。
        # 这里重试几轮等它释放句柄再补发，避免"补发失败"留下卡键风险。
        # 只在"端口被占用"这类可恢复错误上重试，其他错误立即放弃。
        info = None
        delay = 0.25
        for attempt in range(1, 7):
            try:
                with self._serial_io_lock:
                    if (self._serial is not None
                            and getattr(self._serial, "_fault", None) is not None):
                        old_ser = self._serial
                        self._serial = None
                        try:
                            old_ser.close()
                        except Exception:
                            pass
                    action(self._serial_backend())
                    self._serial_last_used = time.monotonic()
                info = sent or None
                break
            except (Exception, PhysicalOutputLost) as exc:  # noqa: BLE001 - 补发失败只记日志
                if attempt >= 6 or not _looks_port_busy(exc):
                    self._log(
                        f"[输入] 补发按键释放失败：{type(exc).__name__}: {exc}")
                    break
                if attempt == 1:
                    self._log(
                        f"[输入] 串口被占用（子进程尚未释放句柄），"
                        f"后台重试补发：{type(exc).__name__}")
                time.sleep(delay)
                delay = min(0.8, delay * 1.3)
        self._release_background()
        if self._ml is not None:
            self._release_moonlight()
        # H5: 仅在实际生效后端为 foreground 时才扫本机 GetAsyncKeyState 并补发 SendInput，
        # 双机串口部署下不再往控制机发合成按键（也不会把用户正按着的 F12/修饰键强行抬起）。
        active_backend = self.backend_info().get("active", self._backend)
        if active_backend == "foreground":
            for button, vk in _BUTTONS_VK.items():
                try:
                    if _user32.GetAsyncKeyState(vk) & 0x8000:
                        _, up_flag, xdata = _BUTTONS[button]
                        self._send([self._mouse_input(up_flag, data=xdata)])
                except Exception:
                    pass
            for vk in range(0x08, 0x100):  # 0x01~0x06 是鼠标键，已单独处理
                try:
                    if _user32.GetAsyncKeyState(vk) & 0x8000:
                        self._send([self._key_input(vk, up=True)])
                except Exception:
                    pass
        with self._lock:
            self._held_keys.clear()
            self._held_buttons.clear()
        return info


# --------------------------------------------------------------------------- #
# 全局输入状态监听
# --------------------------------------------------------------------------- #
class InputStateMonitor:
    """基于 pynput 的全局键鼠状态/事件读取。只读，不会拦截用户输入。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._keys: dict[str, int] = {}
        self._buttons: dict[str, int] = {}
        self._pos: tuple[int, int] = (0, 0)
        self._events: collections.deque = collections.deque(maxlen=2000)
        self._panic_key = "f12"
        self._panic_callbacks: list = []
        self._start_key = "f11"
        self._start_callbacks: list = []
        self._pause_key = "f10"
        self._pause_callbacks: list = []
        self.running = False
        self.error = ""
        self._listeners: list = []

    # ------------------------------ 生命周期 ----------------------------- #
    def start(self) -> bool:
        if self.running:
            return True
        try:
            from pynput import keyboard, mouse  # noqa: WPS433

            self._kb_listener = keyboard.Listener(
                on_press=self._on_key_down, on_release=self._on_key_up
            )
            self._ms_listener = mouse.Listener(
                on_move=self._on_move, on_click=self._on_click, on_scroll=self._on_scroll
            )
            self._kb_listener.daemon = True
            self._ms_listener.daemon = True
            self._kb_listener.start()
            self._ms_listener.start()
            self._listeners = [self._kb_listener, self._ms_listener]
            self.running = True
            return True
        except Exception as exc:  # pragma: no cover - 环境相关
            self.error = f"{type(exc).__name__}: {exc}"
            self.running = False
            return False

    def stop(self) -> None:
        for listener in self._listeners:
            try:
                listener.stop()
            except Exception:
                pass
        self._listeners = []
        self.running = False

    # ------------------------------ 设置 -------------------------------- #
    def set_panic_key(self, name: str) -> None:
        self._panic_key = normalize_key_name(name)

    @property
    def panic_key(self) -> str:
        return self._panic_key

    def on_panic(self, callback) -> None:
        self._panic_callbacks.append(callback)

    def set_start_key(self, name: str) -> None:
        self._start_key = normalize_key_name(name)

    @property
    def start_key(self) -> str:
        return self._start_key

    def on_start(self, callback) -> None:
        """注册「启动脚本」热键（默认 F11）回调；与 panic 互不影响。"""
        self._start_callbacks.append(callback)

    def set_pause_key(self, name: str) -> None:
        self._pause_key = normalize_key_name(name)

    @property
    def pause_key(self) -> str:
        return self._pause_key

    def on_pause(self, callback) -> None:
        """注册「人工抢权/暂停切换」热键（默认 F10）回调（H7）。"""
        self._pause_callbacks.append(callback)

    # ------------------------------ 事件 -------------------------------- #
    @staticmethod
    def _norm(key) -> str:
        char = getattr(key, "char", None)
        if char:
            return char.lower() if char.isalpha() else char
        raw = str(key)
        if raw.startswith("Key."):
            name = raw[4:]
            return _KEY_ALIASES.get(name, name)
        return raw

    def _on_key_down(self, key) -> None:
        name = self._norm(key)
        with self._lock:
            first = name not in self._keys
            # 按住时的系统自动重复会持续发 key_down：只记「是否按下」，不再累加，
            # 否则一次抬起抵不掉多次重复，这个键会永远显示按下、热键也不再触发。
            self._keys[name] = 1
            self._events.append({"type": "key_down", "key": name, "time": time.time()})
        if first and normalize_key_name(name) == self._panic_key:
            for cb in list(self._panic_callbacks):
                try:
                    cb()
                except Exception:
                    pass
        if first and normalize_key_name(name) == self._start_key:
            for cb in list(self._start_callbacks):
                try:
                    cb()
                except Exception:
                    pass
        if first and normalize_key_name(name) == self._pause_key:
            for cb in list(self._pause_callbacks):
                try:
                    cb()
                except Exception:
                    pass

    def _on_key_up(self, key) -> None:
        name = self._norm(key)
        with self._lock:
            self._keys.pop(name, None)
            self._events.append({"type": "key_up", "key": name, "time": time.time()})

    def _on_move(self, x, y) -> None:
        with self._lock:
            self._pos = (int(x), int(y))

    def _on_click(self, x, y, button, pressed) -> None:
        name = getattr(button, "name", str(button)).replace("Button.", "")
        with self._lock:
            self._pos = (int(x), int(y))
            if pressed:
                self._buttons[name] = self._buttons.get(name, 0) + 1
            else:
                self._buttons.pop(name, None)
            self._events.append({
                "type": "mouse_down" if pressed else "mouse_up",
                "button": name, "x": int(x), "y": int(y), "time": time.time(),
            })

    def _on_scroll(self, x, y, dx, dy) -> None:
        with self._lock:
            self._pos = (int(x), int(y))
            self._events.append({
                "type": "scroll", "x": int(x), "y": int(y), "dx": int(dx), "dy": int(dy),
                "time": time.time(),
            })

    # ------------------------------ 查询 -------------------------------- #
    def is_down(self, name: str) -> bool:
        name = normalize_key_name(name)
        with self._lock:
            return any(normalize_key_name(k) == name for k in self._keys)

    @property
    def keys_down(self) -> list[str]:
        with self._lock:
            return sorted(self._keys.keys())

    @property
    def buttons_down(self) -> list[str]:
        with self._lock:
            return sorted(self._buttons.keys())

    @property
    def mouse_position(self) -> tuple[int, int]:
        with self._lock:
            pos = self._pos
        if pos == (0, 0):
            return cursor_pos()
        return pos

    def poll_events(self, max_items: int = 200) -> list[dict]:
        out = []
        with self._lock:
            while self._events and len(out) < max_items:
                out.append(self._events.popleft())
        return out

    def drain(self) -> None:
        with self._lock:
            self._events.clear()


_monitor_singleton: InputStateMonitor | None = None


def get_monitor() -> InputStateMonitor:
    global _monitor_singleton
    if _monitor_singleton is None:
        _monitor_singleton = InputStateMonitor()
    return _monitor_singleton
