# -*- coding: utf-8 -*-
"""手动键鼠转发（串口 ESP32-S3 HID 桥）。

用途
----
用户勾选后，把本机键盘/鼠标状态按 60Hz 组装成整帧
``S,x,y,btn,mod,k1..k6`` 交给 InputCore 的物理输出通道，由 ESP32-S3
USB HID 桥发到目标机。

约束
----
* **只读转发**：不拦截本机事件、不隐藏光标，本机照常可操作。
* **仅目标窗口前台时转发**：窗口切走/最小化立即补一帧全零状态，避免目标机
  一直按住按键（固件 300ms 收不到状态帧也会自行释放）。
* **不与自动化同时使用**：脚本运行、UGP1 连接、急停、关窗都必须先调用
  :meth:`stop`。同一时刻串口只能有一个整帧写者。
* 回点：钩子回调只更新内存状态，串口写入全部在发送线程里完成。
* F11 / F12 不转发，避免把宿主自己的启动/急停热键送到目标机。
"""

from __future__ import annotations

from collections import deque
import ctypes
import ctypes.wintypes as wt
import json
import os
import sys
import threading
import time

from .paths import app_dir

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

LRESULT = ctypes.c_ssize_t
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wt.WPARAM, wt.LPARAM)

WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14
HC_ACTION = 0

WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_MBUTTONDOWN = 0x0207
WM_MBUTTONUP = 0x0208
WM_MOUSEWHEEL = 0x020A
WM_XBUTTONDOWN = 0x020B
WM_XBUTTONUP = 0x020C
WM_QUIT = 0x0012

LLKHF_EXTENDED = 0x01
LLKHF_INJECTED = 0x10
LLMHF_INJECTED = 0x01

GA_ROOT = 2
ABS_MAX = 32767
WHEEL_DELTA = 120

# 发送节奏：60Hz 整帧。固件 300ms 无状态帧会释放全部键鼠，串口后端另有
# 100ms 心跳，但按住键时保持 60Hz 更接近真实输入。
SEND_INTERVAL_S = 1.0 / 60.0

# 鼠标按键最短按压时间：真实点击常只有 10~30ms，若按抬起事件立刻清零，
# 目标机 HID 轮询可能只看到「已抬起」，表现为点了没反应。这里保证至少
# 保持这么久，再随下一次整帧释放。
MIN_PRESS_S = 0.040

# 前台门控宽限期：GetForegroundWindow 在窗口切换动画、点击任务栏、切屏时
# 会瞬时返回 0 或别的窗口。若此时立刻补零帧，正在按住的键/点击就会丢失。
# 只有持续不活跃超过这个时长才真正暂停。
GATE_GRACE_S = 0.15

# 不转发：本机的暂停/启动/急停热键（F10 / F11 / F12）
_IGNORED_KEYS = {(0x44, False), (0x57, False), (0x58, False)}  # F10 / F11 / F12


# --------------------------------------------------------------------------- #
# Scan Code Set 1 -> USB HID usage（与目标机固件一致，不经过输入法/布局）
# --------------------------------------------------------------------------- #
SCAN_TO_HID: dict[int, int] = {
    0x01: 0x29,
    0x02: 0x1E, 0x03: 0x1F, 0x04: 0x20, 0x05: 0x21, 0x06: 0x22,
    0x07: 0x23, 0x08: 0x24, 0x09: 0x25, 0x0A: 0x26, 0x0B: 0x27,
    0x0C: 0x2D, 0x0D: 0x2E, 0x0E: 0x2A, 0x0F: 0x2B,
    0x10: 0x14, 0x11: 0x1A, 0x12: 0x08, 0x13: 0x15, 0x14: 0x17,
    0x15: 0x1C, 0x16: 0x18, 0x17: 0x0C, 0x18: 0x12, 0x19: 0x13,
    0x1A: 0x2F, 0x1B: 0x30, 0x1C: 0x28,
    0x1E: 0x04, 0x1F: 0x16, 0x20: 0x07, 0x21: 0x09, 0x22: 0x0A,
    0x23: 0x0B, 0x24: 0x0D, 0x25: 0x0E, 0x26: 0x0F,
    0x27: 0x33, 0x28: 0x34, 0x29: 0x35, 0x2B: 0x31,
    0x2C: 0x1D, 0x2D: 0x1B, 0x2E: 0x06, 0x2F: 0x19, 0x30: 0x05,
    0x31: 0x11, 0x32: 0x10, 0x33: 0x36, 0x34: 0x37, 0x35: 0x38,
    0x37: 0x55, 0x39: 0x2C, 0x3A: 0x39,
    0x3B: 0x3A, 0x3C: 0x3B, 0x3D: 0x3C, 0x3E: 0x3D,
    0x3F: 0x3E, 0x40: 0x3F, 0x41: 0x40, 0x42: 0x41,
    0x43: 0x42, 0x44: 0x43, 0x45: 0x53, 0x46: 0x47,
    0x47: 0x5F, 0x48: 0x60, 0x49: 0x61, 0x4A: 0x56,
    0x4B: 0x5C, 0x4C: 0x5D, 0x4D: 0x5E, 0x4E: 0x57,
    0x4F: 0x59, 0x50: 0x5A, 0x51: 0x5B, 0x52: 0x62, 0x53: 0x63,
    0x56: 0x64, 0x57: 0x44, 0x58: 0x45,
}

EXT_SCAN_TO_HID: dict[int, int] = {
    0x1C: 0x58, 0x35: 0x54, 0x37: 0x46, 0x47: 0x4A,
    0x48: 0x52, 0x49: 0x4B, 0x4B: 0x50, 0x4D: 0x4F,
    0x4F: 0x4D, 0x50: 0x51, 0x51: 0x4E, 0x52: 0x49,
    0x53: 0x4C, 0x5D: 0x65,
}

# (scan, 是否 E0 扩展) -> 修饰键 mod 位
MODIFIER_BY_SCAN: dict[tuple[int, bool], int] = {
    (0x1D, False): 0x01, (0x1D, True): 0x10,
    (0x2A, False): 0x02, (0x36, False): 0x20,
    (0x38, False): 0x04, (0x38, True): 0x40,
    (0x5B, True): 0x08, (0x5C, True): 0x80,
}

# 这些 VK 对应的扫描码需要带 E0 扩展位（GetAsyncKeyState 重建状态时用）
_EXT_VKS = {
    0x25, 0x26, 0x27, 0x28, 0x21, 0x22, 0x23, 0x24,
    0x2D, 0x2E, 0x90, 0x2C, 0x6F, 0xA3, 0xA5, 0x5B, 0x5C, 0x5D,
}


def resolve_hid(scan: int, ext: bool, vk: int = 0) -> int | None:
    """扫描码 -> HID usage；无法识别返回 None。"""
    if vk == 0x13:          # Pause：Set1 里与 NumLock 同为 0x45
        return 0x48
    if ext:
        usage = EXT_SCAN_TO_HID.get(scan)
        if usage is not None:
            return usage
    return SCAN_TO_HID.get(scan)


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wt.DWORD),
        ("scanCode", wt.DWORD),
        ("flags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", wt.POINT),
        ("mouseData", wt.DWORD),
        ("flags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wt.HINSTANCE, wt.DWORD]
user32.SetWindowsHookExW.restype = ctypes.c_void_p
user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
user32.UnhookWindowsHookEx.restype = wt.BOOL
user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, wt.WPARAM, wt.LPARAM]
user32.CallNextHookEx.restype = LRESULT
user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
user32.GetMessageW.restype = ctypes.c_int
user32.PeekMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT,
                                wt.UINT, wt.UINT]
user32.PeekMessageW.restype = wt.BOOL
user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
user32.PostThreadMessageW.argtypes = [wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.PostThreadMessageW.restype = wt.BOOL
user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wt.HWND
user32.GetAncestor.argtypes = [wt.HWND, wt.UINT]
user32.GetAncestor.restype = wt.HWND
user32.IsWindow.argtypes = [wt.HWND]
user32.IsWindow.restype = wt.BOOL
user32.IsIconic.argtypes = [wt.HWND]
user32.IsIconic.restype = wt.BOOL
user32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
user32.GetCursorPos.restype = wt.BOOL
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short
user32.MapVirtualKeyW.argtypes = [ctypes.c_uint, ctypes.c_uint]
user32.MapVirtualKeyW.restype = ctypes.c_uint
kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
kernel32.GetModuleHandleW.restype = wt.HINSTANCE
kernel32.GetCurrentThreadId.argtypes = []
kernel32.GetCurrentThreadId.restype = wt.DWORD


class ManualForwarder:
    """只读采集 + 前台门控 + 60Hz 整帧输出。"""

    def __init__(self, core, log_fn=None, on_fault=None) -> None:
        self._core = core
        self._log = log_fn or (lambda _text: None)
        self._on_fault = on_fault
        self._lock = threading.RLock()
        self._seen_logs: set[str] = set()
        # 钩子回调（WH_KEYBOARD_LL / WH_MOUSE_LL）绝不持锁直接触发 Qt 信号或 I/O，
        # 统一写入无锁有界队列，由发送线程或 stop() 在锁外排出。
        self._pending_logs: deque[tuple[str, object]] = deque(maxlen=256)

        # 采集状态
        self._keys: dict[tuple[int, bool], int] = {}
        self._mods: set[tuple[int, bool]] = set()
        self._btn = 0
        self._wheel = 0
        self._wheel_acc = 0
        self._btn_down_at: dict[int, float] = {}
        self._btn_hold: dict[int, float] = {}
        # 按键/鼠标事件一发生就唤醒发送线程，避免 60Hz 轮询漏掉短按
        self._dirty = threading.Event()

        # 目标窗口与映射
        self._target_hwnd = 0
        self._client_rect: tuple[int, int, int, int] = (0, 0, 0, 0)
        self._last_xy = (16384, 16384)
        self._last_sent_sig = (-1, -1, ())  # (btn, mod, usages) 变化时才打日志
        self._handoff_at = 0.0              # 光标位置交接落盘的节流时间
        # 注入鼠标事件只提示一次（触摸板点按等）
        self._injected_warned = False

        # 生命周期
        self._running = False
        self._thread: threading.Thread | None = None
        self._send_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._start_error: Exception | None = None
        self._tid = 0
        self._hook_kb = None
        self._hook_mouse = None
        self._kb_proc = HOOKPROC(self._keyboard_proc)
        self._mouse_proc = HOOKPROC(self._mouse_proc)

        self._active = False
        self._inactive_since = 0.0  # 门控宽限期起点（0 表示未进入宽限）
        self._state_text = "未启用"

    def _enqueue_log_once(self, text: str, key: object = None) -> None:
        """供低级钩子回调调用：仅入队，不抢锁、不发 Qt 信号。"""
        self._pending_logs.append((text, key))

    def _drain_pending_logs(self) -> None:
        while self._pending_logs:
            try:
                text, key = self._pending_logs.popleft()
            except IndexError:
                break
            self._log_once(text, key=key)

    def _log_once(self, text: str, key: object = None) -> None:
        """同一次启用期间，同一去重键（默认整行文本）只输出一次，并限制集合上限防内存泄漏。"""
        dedup_key = text if key is None else key
        with self._lock:
            if dedup_key in self._seen_logs:
                return
            if len(self._seen_logs) >= 512:
                self._seen_logs.clear()
            self._seen_logs.add(dedup_key)
        self._log(text)

    # ------------------------------------------------------------------ 生命周期
    @property
    def running(self) -> bool:
        """钩子线程还活着就算运行中（故障后仍需要 stop 收尾）。"""
        return bool(self._running or (self._thread is not None
                                      and self._thread.is_alive()))

    @property
    def status_text(self) -> str:
        return self._state_text

    def start(self, hwnd: int, client_rect) -> tuple[bool, str]:
        """安装钩子并开始转发；失败返回 (False, 原因)。"""
        if self.running:
            self.set_target(hwnd, client_rect)
            return True, ""
        ok, msg = self._core.begin_manual_forward()
        if not ok:
            return False, msg
        with self._lock:
            self._seen_logs.clear()
            self._pending_logs.clear()
            self._keys.clear()
            self._mods.clear()
            self._btn = 0
            self._wheel = 0
            self._wheel_acc = 0
            self._btn_down_at.clear()
            self._btn_hold.clear()
        self._dirty.clear()
        self._last_sent_sig = (-1, -1, ())
        self._injected_warned = False
        self._target_hwnd = int(hwnd or 0)
        self._client_rect = _rect_tuple(client_rect)
        self._start_error = None
        self._stop.clear()
        self._ready.clear()
        self._thread = threading.Thread(
            target=self._hook_thread, name="manual-forward-hooks", daemon=True)
        self._thread.start()
        if not self._ready.wait(3.0):
            self._abort_start("输入钩子初始化超时")
            return False, "输入钩子初始化超时"
        if self._start_error is not None:
            err = str(self._start_error)
            self._abort_start(err)
            return False, err
        self._running = True
        self._state_text = "已启用"
        self._send_thread = threading.Thread(
            target=self._send_loop, name="manual-forward-send", daemon=True)
        self._send_thread.start()
        return True, ""

    def stop(self, reason: str = "") -> None:
        """停止转发并释放按键；可在任意线程调用，幂等。"""
        was = self.running
        self._running = False
        self._stop.set()
        self._dirty.set()        # 唤醒发送线程尽快退出
        tid = self._tid
        if tid:
            try:
                user32.PostThreadMessageW(int(tid), WM_QUIT, 0, 0)
            except Exception:
                pass
        hook = self._thread
        if hook is not None and hook is not threading.current_thread():
            hook.join(timeout=2.0)
        send = self._send_thread
        if send is not None and send is not threading.current_thread():
            send.join(timeout=2.0)
        if hook is None or not hook.is_alive():
            self._tid = 0
            self._unhook()
        self._thread = None
        self._send_thread = None
        self._drain_pending_logs()
        if was:
            # 停止前把最后一帧位置交给脚本：下次启动可直接从这里续接
            self._save_cursor_handoff()
            # 同时交接给主程序能力层指针模型：随后 OBS/UM 转发从这里起步，不瞬移
            self._sync_core_cursor()
        try:
            self._core.end_manual_forward()
        except Exception:
            pass
        self._active = False
        self._inactive_since = 0.0
        self._state_text = "未启用"
        if was and reason:
            self._log_once(f"[转发] 已停止（{reason}）")

    def set_target(self, hwnd: int, client_rect) -> None:
        """更新目标窗口与客户区（GUI 线程每 500ms 刷新一次）。"""
        self._target_hwnd = int(hwnd or 0)
        self._client_rect = _rect_tuple(client_rect) if client_rect else (0, 0, 0, 0)

    def _abort_start(self, reason: str) -> None:
        self._running = False
        self._stop.set()
        self._dirty.set()
        tid = self._tid
        if tid:
            try:
                user32.PostThreadMessageW(int(tid), WM_QUIT, 0, 0)
            except Exception:
                pass
        hook = self._thread
        if hook is not None and hook is not threading.current_thread():
            hook.join(timeout=2.0)
        if hook is None or not hook.is_alive():
            self._tid = 0
            self._unhook()
        self._thread = None
        try:
            self._core.end_manual_forward()
        except Exception:
            pass
        self._state_text = "未启用"
        self._log_once(f"[转发] 启动失败：{reason}")

    # ------------------------------------------------------------------ 钩子线程
    def _hook_thread(self) -> None:
        self._tid = int(kernel32.GetCurrentThreadId())
        try:
            hinst = kernel32.GetModuleHandleW(None)
            self._hook_kb = user32.SetWindowsHookExW(
                WH_KEYBOARD_LL, self._kb_proc, hinst, 0)
            if not self._hook_kb:
                raise RuntimeError(
                    f"安装键盘钩子失败：{ctypes.get_last_error()}")
            self._hook_mouse = user32.SetWindowsHookExW(
                WH_MOUSE_LL, self._mouse_proc, hinst, 0)
            if not self._hook_mouse:
                raise RuntimeError(
                    f"安装鼠标钩子失败：{ctypes.get_last_error()}")
        except Exception as exc:  # noqa: BLE001 - 交给 start 返回给界面
            self._start_error = exc
            self._ready.set()
            self._unhook()
            self._tid = 0
            return
        msg = wt.MSG()
        # 先建出线程消息队列：否则 stop() 的 PostThreadMessage(WM_QUIT) 会失败，
        # 钩子线程会一直卡在 GetMessageW 上。
        try:
            user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
        except Exception:
            pass
        self._ready.set()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        except Exception:
            self._enqueue_log_once(f"[转发] 钩子消息循环异常：{_exc_text()}")
        finally:
            self._unhook()
            self._tid = 0

    def _unhook(self) -> None:
        if self._hook_kb:
            try:
                user32.UnhookWindowsHookEx(self._hook_kb)
            except Exception:
                pass
            self._hook_kb = None
        if self._hook_mouse:
            try:
                user32.UnhookWindowsHookEx(self._hook_mouse)
            except Exception:
                pass
            self._hook_mouse = None

    # ------------------------------------------------------------------ 发送线程
    def _send_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._drain_pending_logs()
                active, reason = self._gate()
                if not active:
                    now = time.monotonic()
                    if self._active:
                        # 前台瞬时抖动（GetForegroundWindow 返回 0、窗口切换
                        # 动画、点击任务栏）不该立刻把正在按住的键/点击补零，
                        # 否则短按会整个丢掉。先给一段宽限期继续按原状态发送。
                        if self._inactive_since == 0.0:
                            self._inactive_since = now
                            self._log_once(
                                f"[转发·门控] 疑似暂停：{reason}"
                                f"（宽限 {GATE_GRACE_S * 1000:.0f}ms 防丢键）")
                        if now - self._inactive_since < GATE_GRACE_S:
                            active = True
                    if not active:
                        self._inactive_since = 0.0
                        if self._state_text != reason:
                            self._state_text = reason
                            self._log_once(f"[转发·门控] 暂停：{reason}")
                        if self._active:
                            # 真正切走/最小化：补一帧全零状态，避免目标机卡键
                            self._active = False
                            self._wheel = 0
                            self._wheel_acc = 0
                            self._push_zero()
                        self._stop.wait(1.0 / 30.0)
                        continue
                if self._inactive_since:
                    self._inactive_since = 0.0
                    self._log_once("[转发·门控] 瞬时抖动已恢复，继续转发")
                if not self._active:
                    # 切回来：物理按住的键不会再产生 keydown，必须主动重建一次
                    self._resync()
                    self._dirty.clear()
                    self._active = True
                    self._log_once("[转发·门控] 恢复：目标窗口已在前台，开始转发")
                xy = self._map_cursor()
                if xy is None:
                    self._state_text = "目标窗口客户区无效"
                    self._stop.wait(1.0 / 30.0)
                    continue
                self._last_xy = xy
                now_m = time.monotonic()
                if (now_m - self._handoff_at >= 3.0
                        and xy != getattr(self, "_last_handoff_xy", None)):
                    self._handoff_at = now_m
                    self._save_cursor_handoff()
                self._tick_button_holds()
                btn, mod, usages, wheel = self._snapshot()
                sig = (btn, mod, usages)
                if sig != self._last_sent_sig:
                    self._last_sent_sig = sig
                    self._log_once(
                        f"[转发·发] S帧  btn=0x{btn:02X}  mod=0x{mod:02X}  "
                        f"keys={[hex(u) for u in usages]}  wheel={wheel}  xy={xy}",
                        key=("S", btn, mod, usages))
                if not self._core.manual_forward_state(
                        xy[0], xy[1], btn, mod, usages, wheel):
                    self._state_text = "串口不可用"
                    self._fault("物理输出串口已断开，手动转发已停止")
                    return
                self._state_text = "转发中"
            except Exception as exc:  # noqa: BLE001 - 发送线程不能崩
                self._state_text = "发送异常"
                self._fault(f"{type(exc).__name__}: {exc}")
                return
            # 有键鼠事件时立即醒来补发一帧，否则按 60Hz 维持
            if self._dirty.wait(SEND_INTERVAL_S):
                self._dirty.clear()

    def last_cursor_norm(self):
        """最后一帧转发的归一化位置 (u, v)（0~1）；无有效客户区返回 None。"""
        left, top, w, h = self._client_rect
        if w <= 1 or h <= 1:
            return None
        nx, ny = self._last_xy
        u = min(max(float(nx) / ABS_MAX, 0.0), 1.0)
        v = min(max(float(ny) / ABS_MAX, 0.0), 1.0)
        return u, v

    def last_cursor_screen(self):
        """最后一帧转发对应的屏幕坐标 (x, y)；客户区无效返回 None。"""
        left, top, w, h = self._client_rect
        if w <= 1 or h <= 1:
            return None
        nx, ny = self._last_xy
        u = min(max(float(nx) / ABS_MAX, 0.0), 1.0)
        v = min(max(float(ny) / ABS_MAX, 0.0), 1.0)
        return left + u * (w - 1), top + v * (h - 1)

    def _sync_core_cursor(self) -> None:
        """把转发最后一帧位置写回能力层指针模型（OBS/UM 转发起点续接）。"""
        pt = self.last_cursor_screen()
        if pt is None:
            return
        setter = getattr(self._core, "set_cursor_model", None)
        if callable(setter):
            try:
                setter(pt[0], pt[1])
            except Exception:
                pass

    def _save_cursor_handoff(self) -> None:
        """把最后一帧转发坐标（归一化 u,v）落盘，供脚本启动时续接光标模型。

        串口是只写通道，远端光标读不回来；但转发发的是绝对坐标，
        我们知道自己把它放到了哪里，所以按归一化比例记下来，
        脚本侧用当前 client_rect 换算即可，避免启动时再瞬移一次校准。
        """
        try:
            _, _, w, h = self._client_rect
            if w <= 1 or h <= 1:
                return
            nx, ny = self._last_xy
            path = os.path.join(app_dir(), "mouse_cursor_state.json")
            data = {
                "u": round(float(nx) / ABS_MAX, 6),
                "v": round(float(ny) / ABS_MAX, 6),
                "source": "manual_forward",
                "ts": time.time(),
            }
            self._last_handoff_xy = (nx, ny)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh)
            os.replace(tmp, path)
        except Exception:
            pass

    def _fault(self, message: str) -> None:
        self._running = False
        self._stop.set()
        self._dirty.set()
        tid = self._tid
        if tid:
            try:
                user32.PostThreadMessageW(int(tid), WM_QUIT, 0, 0)
            except Exception:
                pass
        try:
            self._core.end_manual_forward()
        except Exception:
            pass
        self._drain_pending_logs()
        self._log_once(f"[转发] {message}")
        callback = self._on_fault
        if callback is not None:
            try:
                callback(message)
            except Exception:
                pass

    def _gate(self) -> tuple[bool, str]:
        hwnd = int(self._target_hwnd)
        if not hwnd:
            return False, "未选择目标窗口"
        if not user32.IsWindow(hwnd):
            return False, "目标窗口不存在"
        if user32.IsIconic(hwnd):
            return False, "目标窗口已最小化"
        fg = user32.GetForegroundWindow()
        if not fg:
            return False, "没有前台窗口"
        if user32.GetAncestor(fg, GA_ROOT) != user32.GetAncestor(hwnd, GA_ROOT):
            return False, "目标窗口不在前台"
        _, _, w, h = self._client_rect
        if w < 2 or h < 2:
            return False, "目标窗口客户区无效"
        return True, "转发中"

    def _map_cursor(self) -> tuple[int, int] | None:
        left, top, w, h = self._client_rect
        if w <= 1 or h <= 1:
            return None
        pt = wt.POINT()
        if not user32.GetCursorPos(ctypes.byref(pt)):
            return None
        u = (pt.x - left) / float(w - 1)
        v = (pt.y - top) / float(h - 1)
        u = min(max(u, 0.0), 1.0)
        v = min(max(v, 0.0), 1.0)
        return int(round(u * ABS_MAX)), int(round(v * ABS_MAX))

    def _snapshot(self) -> tuple[int, int, tuple[int, ...], int]:
        with self._lock:
            mod = 0
            for key in self._mods:
                mod |= MODIFIER_BY_SCAN.get(key, 0)
            usages = tuple(list(self._keys.values())[:6])
            btn = self._btn
            wheel = self._wheel
            self._wheel = 0
        return btn, mod, usages, wheel

    def _tick_button_holds(self) -> None:
        """最短按压时间到点后释放鼠标键。"""
        if not self._btn_hold:
            return
        now = time.monotonic()
        with self._lock:
            for bit, due in list(self._btn_hold.items()):
                if now >= due:
                    self._btn &= ~bit
                    self._btn_hold.pop(bit, None)

    def _push_zero(self) -> None:
        with self._lock:
            # 切走/停止时安全优先：最短按压保持也立即放弃
            self._btn = 0
            self._btn_hold.clear()
            self._btn_down_at.clear()
        try:
            self._core.manual_forward_state(
                self._last_xy[0], self._last_xy[1], 0, 0, (), 0)
        except Exception:
            pass

    def _resync(self) -> None:
        """用 GetAsyncKeyState 重建当前物理按键/鼠标键状态。"""
        keys: dict[tuple[int, bool], int] = {}
        mods: set[tuple[int, bool]] = set()
        for vk in range(0x08, 0x100):
            if vk in (0x10, 0x11, 0x12):
                continue        # 用左右分键 VK 代替通用修饰键
            try:
                if not (int(user32.GetAsyncKeyState(vk)) & 0x8000):
                    continue
            except Exception:
                continue
            scan = int(user32.MapVirtualKeyW(int(vk), 0)) & 0xFF
            if not scan:
                continue
            key = (scan, bool(vk in _EXT_VKS))
            if key in MODIFIER_BY_SCAN:
                mods.add(key)
                continue
            usage = resolve_hid(scan, key[1], int(vk))
            if usage is None or key in _IGNORED_KEYS:
                continue
            keys[key] = usage
        btn = 0
        for vk, bit in ((0x01, 0x01), (0x02, 0x02), (0x04, 0x04),
                        (0x05, 0x08), (0x06, 0x10)):
            try:
                if int(user32.GetAsyncKeyState(vk)) & 0x8000:
                    btn |= bit
            except Exception:
                pass
        with self._lock:
            self._keys = keys
            self._mods = mods
            self._btn = btn
            self._btn_down_at = {bit: time.monotonic()
                                 for bit in (0x01, 0x02, 0x04, 0x08, 0x10)
                                 if btn & bit}
            self._btn_hold.clear()
            self._wheel = 0
            self._wheel_acc = 0

    # ------------------------------------------------------------------ 钩子回调
    def _keyboard_proc(self, code, wparam, lparam):
        try:
            if code == HC_ACTION:
                info = ctypes.cast(
                    lparam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                # 和鼠标一样不能一刀切跳过注入事件：部分键盘驱动、远程桌面、
                # 虚拟机的键盘输入都带 INJECTED 标记，跳过会表现成「键盘完全
                # 没反应」。本功能只读、从不注入键盘，不存在自身回环。
                down = wparam in (WM_KEYDOWN, WM_SYSKEYDOWN)
                self._on_key(down, int(info.scanCode),
                             bool(info.flags & LLKHF_EXTENDED),
                             int(info.vkCode))
        except Exception:
            self._enqueue_log_once(f"[转发] 键盘钩子异常：{_exc_text()}")
        return user32.CallNextHookEx(self._hook_kb, code, wparam, lparam)

    def _mouse_proc(self, code, wparam, lparam):
        try:
            if code == HC_ACTION:
                info = ctypes.cast(
                    lparam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                # 不能用 INJECTED 一刀切跳过：笔记本触摸板的「点按」、部分鼠标
                # 驱动的按键都是驱动注入的事件，跳过会表现成「能移动能滚轮、
                # 就是点不了」。本功能只读、从不注入鼠标，不存在自身回环，
                # 因此这里照常按真实输入处理，仅在首次遇到时提示一次。
                if info.flags & LLMHF_INJECTED and not self._injected_warned:
                    self._injected_warned = True
                    self._enqueue_log_once(
                        "[转发·钩] 首次收到注入鼠标事件（触摸板点按/鼠标驱动），"
                        "已按真实输入转发")
                self._on_mouse(wparam, int(info.mouseData))
        except Exception:
            self._enqueue_log_once(f"[转发] 鼠标钩子异常：{_exc_text()}")
        return user32.CallNextHookEx(self._hook_mouse, code, wparam, lparam)

    def _on_key(self, down: bool, scan: int, ext: bool, vk: int) -> None:
        key = (int(scan), bool(ext))
        if not scan or key in _IGNORED_KEYS:
            return
        with self._lock:
            if key in MODIFIER_BY_SCAN:
                if down:
                    if key not in self._mods:
                        self._mods.add(key)
                        self._dirty.set()
                        self._enqueue_log_once(
                            f"[转发·钩] 修饰键按下 scan=0x{scan:02X} ext={ext}")
                elif key in self._mods:
                    self._mods.discard(key)
                    self._dirty.set()
                    self._enqueue_log_once(
                        f"[转发·钩] 修饰键抬起 scan=0x{scan:02X} ext={ext}")
                return
            if down:
                usage = resolve_hid(key[0], key[1], int(vk))
                if usage is not None:
                    # 按住键时系统会持续补 keydown；状态未变，不重复记录日志。
                    if key in self._keys:
                        return
                    self._keys[key] = usage
                    self._dirty.set()
                    self._enqueue_log_once(
                        f"[转发·钩] 键按下 vk=0x{vk:02X} scan=0x{scan:02X} "
                        f"ext={ext} hid=0x{usage:02X}")
                else:
                    self._enqueue_log_once(
                        f"[转发·钩] 键按下 vk=0x{vk:02X} scan=0x{scan:02X} "
                        f"ext={ext} → 未映射，跳过")
            elif self._keys.pop(key, None) is not None:
                self._dirty.set()
                self._enqueue_log_once(
                    f"[转发·钩] 键抬起 vk=0x{vk:02X} scan=0x{scan:02X} ext={ext}")

    def _on_mouse(self, msg: int, data: int) -> None:
        if msg == WM_MOUSEMOVE:
            return
        if msg == WM_MOUSEWHEEL:
            raw = (data >> 16) & 0xFFFF
            if raw & 0x8000:
                raw -= 0x10000
            with self._lock:
                self._wheel_acc += raw
                notches = int(self._wheel_acc / WHEEL_DELTA)
                if notches:
                    self._wheel_acc -= notches * WHEEL_DELTA
                    self._wheel = max(-127, min(127, self._wheel + notches))
                    self._dirty.set()
            return
        if msg in (WM_LBUTTONDOWN, WM_LBUTTONUP):
            bit = 0x01
            name = "左键"
        elif msg in (WM_RBUTTONDOWN, WM_RBUTTONUP):
            bit = 0x02
            name = "右键"
        elif msg in (WM_MBUTTONDOWN, WM_MBUTTONUP):
            bit = 0x04
            name = "中键"
        elif msg in (WM_XBUTTONDOWN, WM_XBUTTONUP):
            xbutton = (data >> 16) & 0xFFFF
            bit = 0x08 if xbutton == 1 else 0x10 if xbutton == 2 else 0
            name = f"侧键{xbutton}"
            if not bit:
                return
        else:
            return
        down = msg in (WM_LBUTTONDOWN, WM_RBUTTONDOWN,
                       WM_MBUTTONDOWN, WM_XBUTTONDOWN)
        now = time.monotonic()
        with self._lock:
            if down:
                self._btn |= bit
                self._btn_down_at[bit] = now
                self._btn_hold.pop(bit, None)
                self._enqueue_log_once(
                    f"[转发·钩] {name}按下  btn=0x{self._btn:02X}  "
                    f"down_at={now:.3f}",
                    key=("btn_down", bit, self._btn))
            else:
                pressed_at = self._btn_down_at.pop(bit, None)
                due = (pressed_at + MIN_PRESS_S) if pressed_at is not None else 0.0
                hold_ms = (due - now) * 1000 if due > now else 0
                if due > now:
                    # 短按：先保持到最短按压时间，再随整帧释放
                    self._btn_hold[bit] = due
                    self._enqueue_log_once(
                        f"[转发·钩] {name}抬起  保持{hold_ms:.0f}ms  "
                        f"btn=0x{self._btn:02X}(hold中)",
                        key=("btn_up_hold", bit, self._btn))
                else:
                    self._btn &= ~bit
                    self._enqueue_log_once(
                        f"[转发·钩] {name}抬起  长按直接释放  "
                        f"btn=0x{self._btn:02X}",
                        key=("btn_up", bit, self._btn))
            self._dirty.set()


def _rect_tuple(rect) -> tuple[int, int, int, int]:
    try:
        left, top, w, h = rect
        return int(left), int(top), int(w), int(h)
    except Exception:
        return 0, 0, 0, 0


def _exc_text() -> str:
    exc = sys.exc_info()[1]
    return f"{type(exc).__name__}: {exc}" if exc else "未知异常"
