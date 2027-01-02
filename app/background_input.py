"""通用窗口后台输入：PostMessage 键盘、客户区鼠标与 Unicode 文本。"""

from __future__ import annotations

import ctypes
import json
import os
import threading
import time
from ctypes import wintypes

from .window_capture import find_window, window_client_rect


class BackgroundInputError(RuntimeError):
    pass


_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT,
                                 wintypes.WPARAM, wintypes.LPARAM)
_user32.PostMessageW.restype = wintypes.BOOL
_user32.IsWindow.argtypes = (wintypes.HWND,)
_user32.IsWindow.restype = wintypes.BOOL
_user32.MapVirtualKeyW.argtypes = (wintypes.UINT, wintypes.UINT)
_user32.MapVirtualKeyW.restype = wintypes.UINT
_user32.GetCursorPos.argtypes = (ctypes.POINTER(wintypes.POINT),)
_user32.GetCursorPos.restype = wintypes.BOOL
_user32.ScreenToClient.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.POINT))
_user32.ScreenToClient.restype = wintypes.BOOL
_user32.ClientToScreen.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.POINT))
_user32.ClientToScreen.restype = wintypes.BOOL

WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_CHAR = 0x0102
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_MBUTTONDOWN = 0x0207
WM_MBUTTONUP = 0x0208
WM_XBUTTONDOWN = 0x020B
WM_XBUTTONUP = 0x020C
WM_MOUSEWHEEL = 0x020A
WM_MOUSEHWHEEL = 0x020E
MK_LBUTTON = 0x0001
MK_RBUTTON = 0x0002
MK_SHIFT = 0x0004
MK_CONTROL = 0x0008
MK_MBUTTON = 0x0010
MK_XBUTTON1 = 0x0020
MK_XBUTTON2 = 0x0040
WHEEL_DELTA = 120

_VK = {
    "backspace": 0x08, "tab": 0x09, "enter": 0x0D, "return": 0x0D,
    "shift": 0x10, "shift_l": 0xA0, "shift_r": 0xA1,
    "ctrl": 0x11, "control": 0x11, "ctrl_l": 0xA2, "ctrl_r": 0xA3,
    "alt": 0x12, "alt_l": 0xA4, "alt_r": 0xA5,
    "pause": 0x13, "caps_lock": 0x14,
    "esc": 0x1B, "escape": 0x1B, "space": 0x20,
    "pageup": 0x21, "pagedown": 0x22, "end": 0x23, "home": 0x24,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "print_screen": 0x2C, "insert": 0x2D, "delete": 0x2E,
    "win": 0x5B, "cmd": 0x5B, "lwin": 0x5B, "rwin": 0x5C,
    "num_lock": 0x90, "scroll_lock": 0x91,
    "-": 0xBD, "=": 0xBB, "[": 0xDB, "]": 0xDD, "\\": 0xDC,
    ";": 0xBA, "'": 0xDE, ",": 0xBC, ".": 0xBE, "/": 0xBF, "`": 0xC0,
}
_ALT_VKS = {0x12, 0xA4, 0xA5}
_EXTENDED = {
    0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28,
    0x2C, 0x2D, 0x2E, 0x5B, 0x5C, 0xA3, 0xA5,
}
_BUTTONS = {
    "left": (WM_LBUTTONDOWN, WM_LBUTTONUP, MK_LBUTTON, 0),
    "right": (WM_RBUTTONDOWN, WM_RBUTTONUP, MK_RBUTTON, 0),
    "middle": (WM_MBUTTONDOWN, WM_MBUTTONUP, MK_MBUTTON, 0),
    "x1": (WM_XBUTTONDOWN, WM_XBUTTONUP, MK_XBUTTON1, 1),
    "x2": (WM_XBUTTONDOWN, WM_XBUTTONUP, MK_XBUTTON2, 2),
}


def _vk_of(key: str) -> int:
    name = str(key).strip().lower()
    if name in _VK:
        return _VK[name]
    if len(name) == 1 and (name.isascii() and name.isalnum()):
        return ord(name.upper())
    if name.startswith("f") and name[1:].isdigit() and 1 <= int(name[1:]) <= 24:
        return 0x6F + int(name[1:])
    raise BackgroundInputError(f"未知按键名: {key!r}")


def _xy_lparam(x: int, y: int) -> int:
    return (int(x) & 0xFFFF) | ((int(y) & 0xFFFF) << 16)


class BackgroundInputBackend:
    """向指定顶层窗口投递输入；所有鼠标坐标均为客户区物理像素。"""

    HELD_ENV = "YSD_HELD_FILE"

    def __init__(self, hwnd: int = 0, title: str = "", log_fn=None,
                 held_file: str | None = None) -> None:
        self._hwnd = int(hwnd or 0)
        self._title = str(title or "").strip()
        self._log = log_fn or (lambda _text: None)
        self._held_file = (held_file if held_file is not None
                           else os.environ.get(self.HELD_ENV) or "")
        self._lock = threading.RLock()
        self._held: dict[str, int] = {}
        self._held_buttons: dict[str, tuple[int, int]] = {}
        self._last_pos = (0, 0)
        self._publish_held()

    @property
    def target(self) -> tuple[int, str]:
        return self._hwnd, self._title

    def set_target(self, hwnd: int = 0, title: str = "") -> None:
        with self._lock:
            if self._held or self._held_buttons:
                try:
                    self.release_all()
                except BackgroundInputError:
                    self._held.clear()
                    self._held_buttons.clear()
            self._hwnd = int(hwnd or 0)
            self._title = str(title or "").strip()
            self._publish_held()

    def _resolve(self) -> int:
        try:
            hwnd = find_window(self._title or None, self._hwnd)
        except Exception as exc:
            raise BackgroundInputError(str(exc)) from exc
        if not hwnd or not _user32.IsWindow(hwnd):
            raise BackgroundInputError("后台输入目标窗口不存在")
        self._hwnd = int(hwnd)
        return self._hwnd

    def _post(self, msg: int, wparam: int = 0, lparam: int = 0) -> None:
        hwnd = self._resolve()
        if not _user32.PostMessageW(hwnd, int(msg), int(wparam), int(lparam)):
            err = ctypes.get_last_error()
            raise BackgroundInputError(f"PostMessageW(0x{msg:X}) 失败: {err}")

    def _key_lparam(self, vk: int, down: bool) -> int:
        scan = int(_user32.MapVirtualKeyW(vk, 0))
        value = 1 | (scan << 16)
        if vk in _EXTENDED:
            value |= 1 << 24
        if not down:
            value |= 0xC0000000
        return value

    def key_down(self, key: str, vk: int | None = None) -> None:
        name = str(key).strip().lower()
        vk = int(vk or _vk_of(name))
        with self._lock:
            if name in self._held:
                return
            msg = WM_SYSKEYDOWN if vk in _ALT_VKS else WM_KEYDOWN
            self._post(msg, vk, self._key_lparam(vk, True))
            self._held[name] = vk
            self._publish_held()

    def key_up(self, key: str, vk: int | None = None) -> None:
        name = str(key).strip().lower()
        with self._lock:
            vk = int(self._held.get(name) or vk or _vk_of(name))
            msg = WM_SYSKEYUP if vk in _ALT_VKS else WM_KEYUP
            try:
                self._post(msg, vk, self._key_lparam(vk, False))
            finally:
                self._held.pop(name, None)
                self._publish_held()

    def key_click(self, key: str) -> None:
        with self._lock:
            self.key_down(key)
            self.key_up(key)

    def _cursor_client_pos(self) -> tuple[int, int]:
        pt = wintypes.POINT()
        if _user32.GetCursorPos(ctypes.byref(pt)) and \
                _user32.ScreenToClient(self._resolve(), ctypes.byref(pt)):
            return int(pt.x), int(pt.y)
        return self._last_pos

    def client_to_screen(self, x: int, y: int) -> tuple[int, int]:
        pt = wintypes.POINT(int(x), int(y))
        if not _user32.ClientToScreen(self._resolve(), ctypes.byref(pt)):
            raise BackgroundInputError("ClientToScreen 失败")
        return int(pt.x), int(pt.y)

    def screen_to_client(self, x: int, y: int) -> tuple[int, int]:
        pt = wintypes.POINT(int(x), int(y))
        if not _user32.ScreenToClient(self._resolve(), ctypes.byref(pt)):
            raise BackgroundInputError("ScreenToClient 失败")
        return int(pt.x), int(pt.y)

    def client_rect(self):
        return window_client_rect(self._resolve())

    def _mods(self) -> int:
        mods = 0
        if any(k in self._held for k in ("ctrl", "control", "ctrl_l", "ctrl_r")):
            mods |= MK_CONTROL
        if any(k in self._held for k in ("shift", "shift_l", "shift_r")):
            mods |= MK_SHIFT
        return mods

    def move_client(self, x: int, y: int) -> None:
        with self._lock:
            self._last_pos = (int(x), int(y))
            self._post(WM_MOUSEMOVE, self._mods(), _xy_lparam(x, y))

    def mouse_down(self, button: str = "left", x=None, y=None) -> None:
        button = str(button).lower()
        if button not in _BUTTONS:
            raise BackgroundInputError(f"未知鼠标键: {button}")
        with self._lock:
            if button in self._held_buttons:
                return
            if x is None or y is None:
                x, y = self._cursor_client_pos()
            self.move_client(int(x), int(y))
            down, _, mk, xb = _BUTTONS[button]
            wp = self._mods() | mk | (xb << 16)
            self._post(down, wp, _xy_lparam(int(x), int(y)))
            self._held_buttons[button] = (int(x), int(y))
            self._publish_held()

    def mouse_up(self, button: str = "left", x=None, y=None) -> None:
        button = str(button).lower()
        if button not in _BUTTONS:
            raise BackgroundInputError(f"未知鼠标键: {button}")
        with self._lock:
            old = self._held_buttons.get(button)
            try:
                if x is None or y is None:
                    x, y = old or self._cursor_client_pos()
                _, up, mk, xb = _BUTTONS[button]
                wp = self._mods() | (xb << 16)
                self._post(up, wp, _xy_lparam(int(x), int(y)))
            finally:
                self._held_buttons.pop(button, None)
                self._publish_held()

    def click_client(self, x: int, y: int, button: str = "left") -> None:
        with self._lock:
            self.mouse_down(button, x, y)
            self.mouse_up(button, x, y)

    def wheel_client(self, x: int, y: int, clicks: float,
                     horizontal: bool = False) -> None:
        delta = int(round(float(clicks) * WHEEL_DELTA))
        if not delta:
            return
        with self._lock:
            sx, sy = self.client_to_screen(int(x), int(y))
            wp = ((delta & 0xFFFF) << 16) | self._mods()
            self._post(WM_MOUSEHWHEEL if horizontal else WM_MOUSEWHEEL,
                       wp, _xy_lparam(sx, sy))

    def wheel(self, clicks: float, horizontal: bool = False) -> None:
        with self._lock:
            x, y = self._cursor_client_pos()
            self.move_client(x, y)
            self.wheel_client(x, y, clicks, horizontal)

    def type_text(self, text: str) -> None:
        with self._lock:
            for ch in str(text):
                if ch == "\n":
                    self.key_click("enter")
                    continue
                if ch == "\t":
                    self.key_click("tab")
                    continue
                raw = ch.encode("utf-16-le")
                for i in range(0, len(raw), 2):
                    self._post(WM_CHAR, int.from_bytes(raw[i:i + 2], "little"), 1)

    def release_all(self) -> None:
        with self._lock:
            errors = []
            for name in reversed(list(self._held)):
                try:
                    self.key_up(name, self._held[name])
                except Exception as exc:
                    errors.append(f"{name}: {exc}")
            for name in reversed(list(self._held_buttons)):
                try:
                    self.mouse_up(name)
                except Exception as exc:
                    errors.append(f"{name}: {exc}")
            if errors:
                raise BackgroundInputError("后台释放失败：" + "；".join(errors))

    def close(self) -> None:
        self.release_all()

    def _publish_held(self) -> None:
        path = self._held_file
        if not path:
            return
        payload = {"backend": "background", "keys": list(self._held),
                   "buttons": list(self._held_buttons), "hwnd": int(self._hwnd),
                   "title": self._title, "updated": time.time()}
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except OSError:
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass
