"""Moonlight 后台键鼠注入后端（SDL_PushEvent）。

背景
----
Moonlight 客户端是 SDL2 程序，串流窗口在后台失焦时仍然会消费自己的 SDL 事件队列。
把 ``SDL_Event`` 直接投进它进程内的队列（``SDL_PushEvent``），键盘/鼠标事件就会经
Limelight 协议发往远端，不需要窗口前台、也不需要真实移动系统鼠标。

v6.2.0 源码门槛（mouse.cpp）：
- ``handleMouseButtonEvent`` / ``handleMouseMotionEvent`` / ``handleMouseWheelEvent``
  三处开头都是 ``if (!isCaptureActive()) return;``；
- ``isCaptureActive()``（input.cpp）= ``SDL_GetRelativeMouseMode() || m_FakeMouseCaptureActive``。
所以本模块只把目标进程内的 ``SDL_GetRelativeMouseMode`` 补丁成恒返回 1，
不调用 ``SDL_SetRelativeMouseMode``，本机光标不会被锁定或隐藏。

已确认的 SDL2 事件布局（``SDL_Event`` 联合体 56 字节）：
- KEYDOWN/UP  type@0、windowID@8、state@12、repeat@13、scancode@16、sym@20、mod@24
- MOUSEMOTION type@0、windowID@8、which@12、x@20、y@24、xrel@28、yrel@32
- MOUSEBUTTON type@0、windowID@8、which@12、button@16、state@17
- MOUSEWHEEL  type@0、windowID@8、which@12、x@16、y@20、preciseX@28、preciseY@32
  （Moonlight 的 SDL>=2.0.18，只读 preciseX/preciseY）

文件内自带键/鼠标按钮按下集合，重复 down 不重发，停止/退出时逐个补 up。
绝对鼠标模式（Moonlight 的“远程桌面优化”）不支持：该模式会忽略 xrel/yrel。
"""

from __future__ import annotations

import ctypes
import json
import os
import struct
import threading
import time
from ctypes import wintypes

__all__ = ["MoonlightError", "MoonlightKeyboardBackend"]


class MoonlightError(RuntimeError):
    """目标进程不可用 / 注入失败；调用方应回退前台 SendInput。"""


# --------------------------------------------------------------------------- #
# Win32
# --------------------------------------------------------------------------- #
k32 = ctypes.WinDLL("kernel32", use_last_error=True)

INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
TH32CS_SNAPPROCESS = 0x00000002
TH32CS_SNAPMODULE = 0x00000008
TH32CS_SNAPMODULE32 = 0x00000010
PROCESS_ALL_NEEDED = 0x0002 | 0x0008 | 0x0010 | 0x0020 | 0x0400
MEM_COMMIT = 0x1000
MEM_RESERVE = 0x2000
MEM_RELEASE = 0x8000
PAGE_READWRITE = 0x04
PAGE_EXECUTE_READWRITE = 0x40
STILL_ACTIVE = 259
EVENT_SIZE = 56
SDL_KEYDOWN = 0x300
SDL_KEYUP = 0x301
SDL_MOUSEMOTION = 0x400
SDL_MOUSEBUTTONDOWN = 0x401
SDL_MOUSEBUTTONUP = 0x402
SDL_MOUSEWHEEL = 0x403
SDL_TOUCH_MOUSEID = 0xFFFFFFFF
SDL_PRESSED = 1
SDL_RELEASED = 0

# SDL 鼠标按钮编号（与 input_api 的按钮名对应）
_BUTTON_SDL = {"left": 1, "middle": 2, "right": 3, "x1": 4, "x2": 5}
_BUTTON_NAME = {v: k for k, v in _BUTTON_SDL.items()}

# SDL_GetRelativeMouseMode 补丁：mov eax, 1; ret
_HOOK_BYTES = b"\xB8\x01\x00\x00\x00\xC3"


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_void_p),
        ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260),
    ]


class MODULEENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD), ("th32ModuleID", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD), ("GlblcntUsage", wintypes.DWORD),
        ("ProccntUsage", wintypes.DWORD), ("modBaseAddr", ctypes.c_void_p),
        ("modBaseSize", wintypes.DWORD), ("hModule", wintypes.HMODULE),
        ("szModule", ctypes.c_wchar * 256), ("szExePath", ctypes.c_wchar * 260),
    ]


k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
k32.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
k32.Process32FirstW.argtypes = (wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W))
k32.Process32NextW.argtypes = (wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W))
k32.Module32FirstW.argtypes = (wintypes.HANDLE, ctypes.POINTER(MODULEENTRY32W))
k32.Module32NextW.argtypes = (wintypes.HANDLE, ctypes.POINTER(MODULEENTRY32W))
k32.OpenProcess.restype = wintypes.HANDLE
k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
k32.CloseHandle.argtypes = (wintypes.HANDLE,)
k32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
k32.GetExitCodeProcess.restype = wintypes.BOOL
k32.IsWow64Process.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL))
k32.IsWow64Process.restype = wintypes.BOOL
k32.VirtualAllocEx.restype = ctypes.c_void_p
k32.VirtualAllocEx.argtypes = (wintypes.HANDLE, ctypes.c_void_p, ctypes.c_size_t,
                               wintypes.DWORD, wintypes.DWORD)
k32.VirtualFreeEx.argtypes = (wintypes.HANDLE, ctypes.c_void_p, ctypes.c_size_t,
                              wintypes.DWORD)
k32.WriteProcessMemory.argtypes = (wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                   ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t))
k32.ReadProcessMemory.argtypes = (wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                  ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t))
k32.VirtualProtectEx.argtypes = (wintypes.HANDLE, ctypes.c_void_p, ctypes.c_size_t,
                                 wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
k32.CreateRemoteThread.restype = wintypes.HANDLE
k32.CreateRemoteThread.argtypes = (wintypes.HANDLE, ctypes.c_void_p, ctypes.c_size_t,
                                   ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
                                   ctypes.POINTER(wintypes.DWORD))
k32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
k32.GetExitCodeThread.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))


# --------------------------------------------------------------------------- #
# 进程 / 模块 / PE 导出
# --------------------------------------------------------------------------- #
def find_pid(exe_name: str) -> int:
    """按进程名（不区分大小写）找 PID；找不到返回 0。"""
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == INVALID_HANDLE_VALUE:
        return 0
    entry = PROCESSENTRY32W()
    entry.dwSize = ctypes.sizeof(entry)
    pid = 0
    try:
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            if entry.szExeFile.lower() == exe_name.lower():
                pid = int(entry.th32ProcessID)
                break
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snap)
    return pid


def list_modules(pid: int) -> list[dict]:
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPMODULE | TH32CS_SNAPMODULE32, pid)
    if snap == INVALID_HANDLE_VALUE:
        raise MoonlightError("枚举目标进程模块失败（可能权限不足）")
    me = MODULEENTRY32W()
    me.dwSize = ctypes.sizeof(me)
    out = []
    try:
        ok = k32.Module32FirstW(snap, ctypes.byref(me))
        while ok:
            out.append({"name": me.szModule, "path": me.szExePath,
                        "base": int(me.modBaseAddr or 0)})
            ok = k32.Module32NextW(snap, ctypes.byref(me))
    finally:
        k32.CloseHandle(snap)
    return out


def pe_exports(path: str) -> dict[str, int]:
    """返回导出名 -> RVA（自己解析 PE，避免额外依赖）。"""
    with open(path, "rb") as fh:
        data = fh.read()
    if data[:2] != b"MZ":
        raise MoonlightError("SDL2.dll 不是有效 PE 文件")
    e_lfanew = struct.unpack_from("<I", data, 0x3C)[0]
    if data[e_lfanew:e_lfanew + 4] != b"PE\0\0":
        raise MoonlightError("SDL2.dll PE 头无效")
    coff = e_lfanew + 4
    nsec = struct.unpack_from("<H", data, coff + 2)[0]
    opt_size = struct.unpack_from("<H", data, coff + 16)[0]
    opt = coff + 20
    magic = struct.unpack_from("<H", data, opt)[0]
    dd = opt + (112 if magic == 0x20B else 96)
    exp_rva = struct.unpack_from("<I", data, dd)[0]
    sec = opt + opt_size
    sections = []
    for i in range(nsec):
        off = sec + i * 40
        vsize, vaddr, rawsize, rawptr = struct.unpack_from("<IIII", data, off + 8)
        sections.append((vaddr, max(vsize, rawsize), rawptr))

    def rva_to_off(rva: int) -> int:
        for vaddr, vsize, rawptr in sections:
            if vaddr <= rva < vaddr + vsize:
                return rawptr + (rva - vaddr)
        return rva

    if not exp_rva:
        return {}
    eoff = rva_to_off(exp_rva)
    nfuncs, nnames, funcs_rva, names_rva, ords_rva = struct.unpack_from(
        "<IIIII", data, eoff + 20)
    out = {}
    for i in range(nnames):
        name_rva = struct.unpack_from("<I", data, rva_to_off(names_rva) + i * 4)[0]
        name_off = rva_to_off(name_rva)
        end = data.index(b"\0", name_off)
        name = data[name_off:end].decode("ascii", "replace")
        ordinal = struct.unpack_from("<H", data, rva_to_off(ords_rva) + i * 2)[0]
        if ordinal >= nfuncs:
            continue
        func_rva = struct.unpack_from("<I", data, rva_to_off(funcs_rva) + ordinal * 4)[0]
        out[name] = func_rva
    return out


def _process_alive(hproc) -> bool:
    if not hproc:
        return False
    code = wintypes.DWORD()
    if not k32.GetExitCodeProcess(hproc, ctypes.byref(code)):
        return False
    return code.value == STILL_ACTIVE


def _write_remote(hproc, addr: int, blob: bytes) -> None:
    n = ctypes.c_size_t()
    if not k32.WriteProcessMemory(hproc, ctypes.c_void_p(addr), blob, len(blob),
                                  ctypes.byref(n)) or n.value != len(blob):
        raise MoonlightError(f"WriteProcessMemory 失败: {ctypes.get_last_error()}")


def _read_remote(hproc, addr: int, size: int) -> bytes:
    buf = ctypes.create_string_buffer(size)
    n = ctypes.c_size_t()
    if not k32.ReadProcessMemory(hproc, ctypes.c_void_p(addr), buf, size,
                                 ctypes.byref(n)) or n.value != size:
        raise MoonlightError(f"ReadProcessMemory 失败: {ctypes.get_last_error()}")
    return buf.raw


def _protect_remote(hproc, addr: int, size: int, new_protect: int) -> int:
    old = wintypes.DWORD()
    if not k32.VirtualProtectEx(hproc, ctypes.c_void_p(addr), size, new_protect,
                                ctypes.byref(old)):
        raise MoonlightError(f"VirtualProtectEx 失败: {ctypes.get_last_error()}")
    return int(old.value)


def _remote_call(hproc, fn_addr: int, arg: int, timeout_ms: int = 3000) -> int:
    tid = wintypes.DWORD()
    th = k32.CreateRemoteThread(hproc, None, 0, ctypes.c_void_p(fn_addr),
                                ctypes.c_void_p(arg), 0, ctypes.byref(tid))
    if not th:
        raise MoonlightError(f"CreateRemoteThread 失败: {ctypes.get_last_error()}")
    try:
        k32.WaitForSingleObject(th, timeout_ms)
        code = wintypes.DWORD()
        if not k32.GetExitCodeThread(th, ctypes.byref(code)):
            raise MoonlightError("GetExitCodeThread 失败")
        return int(code.value)
    finally:
        k32.CloseHandle(th)


def _is_wow64(hproc) -> bool:
    """32 位进程（在 64 位系统上）返回 True。"""
    wow = wintypes.BOOL()
    if not k32.IsWow64Process(hproc, ctypes.byref(wow)):
        return False
    return bool(wow)


def _ticks() -> int:
    return int(time.monotonic() * 1000) & 0xFFFFFFFF


def _key_event(down: bool, window_id: int, scancode: int, sym: int, mod: int) -> bytes:
    buf = bytearray(EVENT_SIZE)
    struct.pack_into("<I", buf, 0, SDL_KEYDOWN if down else SDL_KEYUP)
    struct.pack_into("<I", buf, 4, _ticks())
    struct.pack_into("<I", buf, 8, int(window_id))
    buf[12] = 1 if down else 0
    buf[13] = 0
    struct.pack_into("<I", buf, 16, int(scancode))
    struct.pack_into("<i", buf, 20, int(sym))
    struct.pack_into("<H", buf, 24, int(mod) & 0xFFFF)
    return bytes(buf)


def _motion_event(window_id: int, dx: int, dy: int, which: int = 1) -> bytes:
    """相对位移事件：只用 xrel/yrel（相对鼠标模式）。x/y 填 0 即可。"""
    buf = bytearray(EVENT_SIZE)
    struct.pack_into("<I", buf, 0, SDL_MOUSEMOTION)
    struct.pack_into("<I", buf, 4, _ticks())
    struct.pack_into("<I", buf, 8, int(window_id))
    struct.pack_into("<I", buf, 12, int(which))     # 避开 SDL_TOUCH_MOUSEID
    struct.pack_into("<I", buf, 16, 0)              # state
    struct.pack_into("<i", buf, 20, 0)              # x（相对模式忽略）
    struct.pack_into("<i", buf, 24, 0)              # y
    struct.pack_into("<i", buf, 28, int(dx))        # xrel
    struct.pack_into("<i", buf, 32, int(dy))        # yrel
    return bytes(buf)


def _button_event(down: bool, window_id: int, button: int, which: int = 1) -> bytes:
    buf = bytearray(EVENT_SIZE)
    struct.pack_into("<I", buf, 0, SDL_MOUSEBUTTONDOWN if down else SDL_MOUSEBUTTONUP)
    struct.pack_into("<I", buf, 4, _ticks())
    struct.pack_into("<I", buf, 8, int(window_id))
    struct.pack_into("<I", buf, 12, int(which))
    buf[16] = int(button) & 0xFF          # button
    buf[17] = SDL_PRESSED if down else SDL_RELEASED  # state
    buf[18] = 1                           # clicks
    struct.pack_into("<i", buf, 20, 0)    # x
    struct.pack_into("<i", buf, 24, 0)    # y
    return bytes(buf)


def _wheel_event(window_id: int, x: float, y: float, which: int = 1) -> bytes:
    """滚轮事件。Moonlight 编译时 SDL>=2.0.18，只读 preciseX/preciseY。

    1.0 = 一个滚轮格 = 120（WHEEL_DELTA）；正值=向上/向右，与 SendInput 一致。
    """
    buf = bytearray(EVENT_SIZE)
    struct.pack_into("<I", buf, 0, SDL_MOUSEWHEEL)
    struct.pack_into("<I", buf, 4, _ticks())
    struct.pack_into("<I", buf, 8, int(window_id))
    struct.pack_into("<I", buf, 12, int(which))
    struct.pack_into("<i", buf, 16, int(x))       # x（旧字段，兼容）
    struct.pack_into("<i", buf, 20, int(y))       # y（旧字段，兼容）
    struct.pack_into("<I", buf, 24, 0)            # direction = NORMAL
    struct.pack_into("<f", buf, 28, float(x))     # preciseX
    struct.pack_into("<f", buf, 32, float(y))     # preciseY
    return bytes(buf)


# --------------------------------------------------------------------------- #
# 键名 -> SDL 扫描码 / keysym / 修饰位
# --------------------------------------------------------------------------- #
# 修饰位（SDL_Keymod）
KMOD_LSHIFT = 0x0001
KMOD_RSHIFT = 0x0002
KMOD_LCTRL = 0x0040
KMOD_RCTRL = 0x0080
KMOD_LALT = 0x0100
KMOD_RALT = 0x0200
KMOD_LGUI = 0x0400
KMOD_RGUI = 0x0800

_SDLK_SCANCODE_MASK = 0x40000000

_KEY_ALIASES = {
    "return": "enter", "escape": "esc", "control": "ctrl",
    "cmd": "win", "cmd_l": "win", "cmd_r": "win",
    "page_up": "pageup", "page_down": "pagedown",
    "alt_gr": "alt_r",
}


def _normalize(name: str) -> str:
    name = str(name).strip().lower()
    return _KEY_ALIASES.get(name, name)


def _build_keymap() -> dict[str, tuple[int, int, int]]:
    """key -> (SDL scancode, SDLK sym, 修饰位)。

    字母/数字按顺序生成，避免手写几十行；其余是固定表。
    修饰位只用于“这个键自身代表哪个修饰键”，普通键为 0。
    """
    table: dict[str, tuple[int, int, int]] = {}
    for ch in "abcdefghijklmnopqrstuvwxyz":
        table[ch] = (4 + ord(ch) - ord("a"), ord(ch), 0)
    for d in "123456789":
        table[d] = (30 + int(d) - 1, ord(d), 0)
    table["0"] = (39, ord("0"), 0)

    punct = {
        "-": (45, ord("-")), "=": (46, ord("=")),
        "[": (47, ord("[")), "]": (48, ord("]")),
        "\\": (49, ord("\\")), ";": (51, ord(";")),
        "'": (52, ord("'")), "`": (53, ord("`")),
        ",": (54, ord(",")), ".": (55, ord(".")), "/": (56, ord("/")),
    }
    for name, (scan, sym) in punct.items():
        table[name] = (scan, sym, 0)

    fixed = {
        "enter": (40, 13, 0), "esc": (41, 27, 0), "backspace": (42, 8, 0),
        "tab": (43, 9, 0), "space": (44, 32, 0), "caps_lock": (57, 0x40000039, 0),
        "delete": (76, 0x4000004C, 0), "insert": (73, 0x40000049, 0),
        "home": (74, 0x4000004A, 0), "end": (77, 0x4000004D, 0),
        "pageup": (75, 0x4000004B, 0), "pagedown": (78, 0x4000004E, 0),
        "right": (79, 0x4000004F, 0), "left": (80, 0x40000050, 0),
        "down": (81, 0x40000051, 0), "up": (82, 0x40000052, 0),
        "print_screen": (70, 0x40000046, 0), "scroll_lock": (71, 0x40000047, 0),
        "pause": (72, 0x40000048, 0), "num_lock": (83, 0x40000053, 0),
        "ctrl": (224, 0x400000E0, KMOD_LCTRL), "ctrl_l": (224, 0x400000E0, KMOD_LCTRL),
        "ctrl_r": (228, 0x400000E4, KMOD_RCTRL),
        "shift": (225, 0x400000E1, KMOD_LSHIFT), "shift_l": (225, 0x400000E1, KMOD_LSHIFT),
        "shift_r": (229, 0x400000E5, KMOD_RSHIFT),
        "alt": (226, 0x400000E2, KMOD_LALT), "alt_l": (226, 0x400000E2, KMOD_LALT),
        "alt_r": (230, 0x400000E6, KMOD_RALT),
        "win": (227, 0x400000E3, KMOD_LGUI), "rwin": (231, 0x400000E7, KMOD_RGUI),
    }
    table.update(fixed)

    for n in range(1, 25):
        sym = 0x4000003A + (n - 1) if n <= 12 else 0x40000068 + (n - 13)
        scan = 58 + (n - 1) if n <= 12 else 104 + (n - 13)
        table[f"f{n}"] = (scan, sym, 0)
    return table


_KEYMAP = _build_keymap()


# --------------------------------------------------------------------------- #
# 后端
# --------------------------------------------------------------------------- #
class MoonlightKeyboardBackend:
    """把键盘/鼠标事件投进目标 Moonlight 进程的 SDL 队列。"""

    PROCESS_NAME = "Moonlight.exe"
    HELD_ENV = "YSD_HELD_FILE"

    def __init__(self, process_name: str | None = None,
                 log_fn=None, held_file: str | None = None) -> None:
        self._process_name = process_name or self.PROCESS_NAME
        self._log = log_fn or (lambda _text: None)
        self._lock = threading.RLock()
        self._pid = 0
        self._hproc = None
        self._sdl_base = 0
        self._push_addr = 0
        self._getwin_addr = 0
        self._event_buf = 0
        self._window_id = 0
        # key -> (scancode, sym)；唯一权威按下集合
        self._held: dict[str, tuple[int, int]] = {}
        # 修饰键 -> 它的修饰位
        self._mods: dict[str, int] = {}
        # 鼠标按钮名 -> SDL 按钮号
        self._held_buttons: dict[str, int] = {}
        # SDL_GetRelativeMouseMode 补丁状态
        self._hook_addr = 0
        self._hook_orig = b""
        self._hook_owned = False
        self._held_file = (held_file if held_file is not None
                           else os.environ.get(self.HELD_ENV) or "")
        self._publish_held()

    # ------------------------------ 对外接口 ------------------------------ #
    @property
    def held_keys(self) -> list[str]:
        with self._lock:
            return list(self._held)

    @property
    def held_buttons(self) -> list[str]:
        with self._lock:
            return list(self._held_buttons)

    def key_down(self, key: str) -> None:
        with self._lock:
            self._send_key(key, down=True)

    def key_up(self, key: str) -> None:
        with self._lock:
            self._send_key(key, down=False)

    def move_by(self, dx: int, dy: int) -> None:
        """相对移动：推 SDL_MOUSEMOTION 的 xrel/yrel。"""
        with self._lock:
            if not dx and not dy:
                return
            self._push_event(_motion_event(self._window_id_or_connect(), dx, dy))

    def mouse_down(self, button: str = "left") -> None:
        with self._lock:
            self._send_button(button, down=True)

    def mouse_up(self, button: str = "left") -> None:
        with self._lock:
            self._send_button(button, down=False)

    def wheel(self, clicks: float, horizontal: bool = False) -> None:
        """滚轮：1.0 = 一格（120）；正值向上/向右。"""
        with self._lock:
            value = float(clicks)
            if value == 0.0:
                return
            x = value if horizontal else 0.0
            y = 0.0 if horizontal else value
            self._push_event(_wheel_event(self._window_id_or_connect(), x, y))

    def release_all(self) -> None:
        """把当前按住的键和鼠标按钮逐个补 up；失败时保留集合交给上层兜底。"""
        with self._lock:
            errors = []
            for key in reversed(list(self._held)):
                scan, sym = self._held[key]
                mod = self._mod_bits() & ~(self._mods.get(key, 0))
                try:
                    self._push_event(_key_event(False, self._window_id_or_connect(),
                                                scan, sym, mod))
                except Exception as exc:  # noqa: BLE001 - 汇总后统一抛
                    errors.append(f"{key}: {exc}")
                    continue
                self._held.pop(key, None)
                self._mods.pop(key, None)
                self._publish_held()
            for name in reversed(list(self._held_buttons)):
                button = self._held_buttons[name]
                try:
                    self._push_event(_button_event(False, self._window_id_or_connect(),
                                                   button))
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{name}: {exc}")
                    continue
                self._held_buttons.pop(name, None)
                self._publish_held()
            if errors:
                raise MoonlightError("释放按键/鼠标失败：" + "；".join(errors))

    def close(self) -> None:
        with self._lock:
            self._restore_hook()
            if self._hproc and self._event_buf:
                try:
                    k32.VirtualFreeEx(self._hproc, ctypes.c_void_p(self._event_buf),
                                      0, MEM_RELEASE)
                except Exception:
                    pass
            if self._hproc:
                try:
                    k32.CloseHandle(self._hproc)
                except Exception:
                    pass
            self._hproc = None
            self._event_buf = 0
            self._pid = 0
            self._window_id = 0
            self._sdl_base = 0
            self._push_addr = 0
            self._getwin_addr = 0

    def _window_id_or_connect(self) -> int:
        self._ensure_target()
        return self._window_id

    # ------------------------------ 内部 ------------------------------ #
    def _send_button(self, button: str, down: bool) -> None:
        name = str(button).strip().lower()
        if name not in _BUTTON_SDL:
            raise MoonlightError(f"后台注入不支持鼠标键 {button!r}")
        code = _BUTTON_SDL[name]
        if down:
            if name in self._held_buttons:
                return  # 已按住：不重复发 down
            self._held_buttons[name] = code
            self._publish_held()
            try:
                self._push_event(_button_event(True, self._window_id_or_connect(), code))
            except Exception:
                self._held_buttons.pop(name, None)
                self._publish_held()
                raise
            return
        self._push_event(_button_event(False, self._window_id_or_connect(), code))
        self._held_buttons.pop(name, None)
        self._publish_held()
    def _send_key(self, key: str, down: bool) -> None:
        name = _normalize(key)
        info = _KEYMAP.get(name)
        if info is None:
            raise MoonlightError(f"后台注入不支持按键 {key!r}")
        scan, sym, mod_bit = info

        if down:
            if name in self._held:
                return  # 同一方向持续按住：不重复发 down
            mod = self._mod_bits() | mod_bit
            self._held[name] = (scan, sym)
            if mod_bit:
                self._mods[name] = mod_bit
            self._publish_held()
            try:
                self._push_event(_key_event(True, self._window_id_or_connect(),
                                            scan, sym, mod))
            except Exception:
                # 注入失败：回滚集合，避免父进程停止时对没按下的键补 up
                self._held.pop(name, None)
                self._mods.pop(name, None)
                self._publish_held()
                raise
            return

        if name in self._held:
            scan, sym = self._held[name]
            mod = self._mod_bits() & ~(self._mods.get(name, 0))
            self._push_event(_key_event(False, self._window_id_or_connect(),
                                        scan, sym, mod))  # 失败时保留集合
            self._held.pop(name, None)
            self._mods.pop(name, None)
            self._publish_held()
        else:
            # 没记录也补一次 up：幂等兜底，避免远端因为状态丢失而卡键
            self._push_event(_key_event(False, self._window_id_or_connect(),
                                        scan, sym, self._mod_bits()))

    def _mod_bits(self) -> int:
        bits = 0
        for value in self._mods.values():
            bits |= value
        return bits

    def _push_event(self, blob: bytes) -> None:
        self._ensure_target()
        _write_remote(self._hproc, self._event_buf, blob)
        ret = _remote_call(self._hproc, self._push_addr, self._event_buf)
        # SDL_PushEvent: 1=成功，0=被过滤，-1(0xFFFFFFFF)=错误
        if ret == 0 or ret >= 0xFFFFFFFF:
            self._reset()
            raise MoonlightError(
                f"SDL_PushEvent 返回 {ret}（窗口 id={self._window_id}）")

    def _ensure_target(self) -> None:
        """句柄/进程失效时按进程名重新定位，并重新探测 SDL 窗口 id。"""
        if self._hproc and self._window_id and _process_alive(self._hproc):
            return
        self._reset()

        pid = find_pid(self._process_name)
        if not pid:
            raise MoonlightError(f"未找到进程 {self._process_name}")
        modules = list_modules(pid)
        sdl = next((m for m in modules
                    if str(m["name"]).lower() == "sdl2.dll"), None)
        if sdl is None:
            raise MoonlightError(f"目标进程 {self._process_name} 未加载 SDL2.dll")
        exports = pe_exports(sdl["path"])
        push_rva = exports.get("SDL_PushEvent")
        getwin_rva = exports.get("SDL_GetWindowFromID")
        relmode_rva = exports.get("SDL_GetRelativeMouseMode")
        if push_rva is None or getwin_rva is None:
            raise MoonlightError("SDL2.dll 缺少 SDL_PushEvent / SDL_GetWindowFromID 导出")
        if relmode_rva is None:
            raise MoonlightError("SDL2.dll 缺少 SDL_GetRelativeMouseMode 导出")

        hproc = k32.OpenProcess(PROCESS_ALL_NEEDED, False, pid)
        if not hproc:
            raise MoonlightError(f"OpenProcess 失败: {ctypes.get_last_error()}")
        if ctypes.sizeof(ctypes.c_void_p) == 8 and _is_wow64(hproc):
            k32.CloseHandle(hproc)
            raise MoonlightError("目标是 32 位进程，SDL_Event 布局不匹配")

        buf = k32.VirtualAllocEx(hproc, None, EVENT_SIZE,
                                 MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE)
        if not buf:
            k32.CloseHandle(hproc)
            raise MoonlightError("VirtualAllocEx 失败")

        getwin_addr = int(sdl["base"]) + getwin_rva
        window_ids = []
        try:
            for i in range(1, 33):
                if _remote_call(hproc, getwin_addr, i):
                    window_ids.append(i)
        except MoonlightError:
            # 探测中途失败：按没有窗口处理，走清理
            window_ids = []
        if not window_ids:
            k32.VirtualFreeEx(hproc, ctypes.c_void_p(buf), 0, MEM_RELEASE)
            k32.CloseHandle(hproc)
            raise MoonlightError("找不到 Moonlight 串流窗口（SDL window id 探测为空）")

        self._pid = pid
        self._hproc = hproc
        self._sdl_base = int(sdl["base"])
        self._push_addr = int(sdl["base"]) + push_rva
        self._getwin_addr = getwin_addr
        self._event_buf = int(buf)
        self._window_id = window_ids[-1]
        # 鼠标按键/滚轮/位移在 Moonlight 里都要过 isCaptureActive()，
        # 而它等于 SDL_GetRelativeMouseMode() || m_FakeMouseCaptureActive。
        # 只把这个函数改成恒返回 1，不调用 SDL_SetRelativeMouseMode，
        # 所以本机光标不会被锁住或隐藏。
        try:
            self._install_hook(int(sdl["base"]) + relmode_rva)
        except Exception:
            self._reset()
            raise
        self._publish_held()

    def _install_hook(self, addr: int) -> None:
        """把目标进程内 SDL_GetRelativeMouseMode 改成恒返回 1。"""
        current = _read_remote(self._hproc, addr, len(_HOOK_BYTES))
        if current == _HOOK_BYTES:
            # 已经被别的实例打过补丁：不重复安装，也不在关闭时恢复别人的补丁
            self._hook_addr = addr
            self._hook_owned = False
            return
        old_protect = _protect_remote(self._hproc, addr, len(_HOOK_BYTES),
                                      PAGE_EXECUTE_READWRITE)
        try:
            _write_remote(self._hproc, addr, _HOOK_BYTES)
        finally:
            try:
                _protect_remote(self._hproc, addr, len(_HOOK_BYTES), old_protect)
            except Exception:
                pass
        self._hook_addr = addr
        self._hook_orig = current
        self._hook_owned = True

    def _restore_hook(self) -> None:
        if not (self._hook_owned and self._hproc and self._hook_addr and self._hook_orig):
            return
        try:
            old_protect = _protect_remote(self._hproc, self._hook_addr,
                                          len(self._hook_orig), PAGE_EXECUTE_READWRITE)
            try:
                _write_remote(self._hproc, self._hook_addr, self._hook_orig)
            finally:
                try:
                    _protect_remote(self._hproc, self._hook_addr,
                                    len(self._hook_orig), old_protect)
                except Exception:
                    pass
        except Exception:
            pass
        self._hook_owned = False
        self._hook_addr = 0
        self._hook_orig = b""

    def _reset(self) -> None:
        """丢弃连接状态；不动按下集合（集合由调用方决定保留还是释放）。"""
        hproc = self._hproc
        buf = self._event_buf
        self._restore_hook()
        if hproc and buf:
            try:
                k32.VirtualFreeEx(hproc, ctypes.c_void_p(buf), 0, MEM_RELEASE)
            except Exception:
                pass
        if hproc:
            try:
                k32.CloseHandle(hproc)
            except Exception:
                pass
        self._hproc = None
        self._event_buf = 0
        self._window_id = 0
        self._pid = 0
        self._sdl_base = 0
        self._push_addr = 0
        self._getwin_addr = 0

    def _publish_held(self) -> None:
        """把按下集合原子写到 YSD_HELD_FILE，供父进程在强杀后补 up。"""
        path = self._held_file
        if not path:
            return
        payload = {"keys": list(self._held),
                   "buttons": list(self._held_buttons),
                   "pid": int(self._pid), "updated": time.time()}
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except OSError:
            pass
