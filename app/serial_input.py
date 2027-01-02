"""ESP32-S3 物理输出：S 状态帧（115200 8N1）。

协议与固件 esp32-hid-bridge.ino 一致，每行一条、逗号分隔：
    S,x,y,btn,mod,k1,k2,k3,k4,k5,k6

x/y 为 0~32767 的绝对坐标；btn 为鼠标键掩码；mod 为修饰键掩码；
k1~k6 为 HID usage 码。每帧都是完整状态、幂等；固件 300ms 收不到状态帧
会释放全部键鼠，因此本模块用独立发送线程维持 100ms 心跳。

外部 API 与旧版即时指令完全一致（move_abs/move_rel/click/mouse_down/
mouse_up/wheel/key_click/key_down/key_up/release_all/force_release_all/close），
调用方不需要改动。
"""

from __future__ import annotations

import ctypes
import threading
import time

try:
    import serial
    from serial.tools import list_ports
    SERIAL_IMPORT_ERROR = ""
except Exception as exc:  # pragma: no cover - 环境相关
    serial = None
    list_ports = None
    SERIAL_IMPORT_ERROR = f"{type(exc).__name__}: {exc}"

BAUD = 115200

# 实测：打开 COM4 会让 ESP32-S3 复位，约 1.2s 内发的指令会被丢掉。
# 打开后等它启动完再返回，保证空闲自动释放/重连后的第一条指令也生效。
OPEN_SETTLE_S = 1.2

# 状态帧发送节奏：5ms 轮询（200Hz），有变化立即发；空闲每 100ms 心跳一帧。
SEND_TICK_S = 0.005
HEARTBEAT_S = 0.100

# 旧固件 C / K 指令内部会分别按住 30ms / 20ms。改成状态帧后，如果调用方
# 连续 down+up（click/tap），由发送线程补足同样的最短按住时长，行为保持不变。
BUTTON_MIN_HOLD_S = 0.030
KEY_MIN_HOLD_S = 0.020

# 停止/急停时等零状态帧写出去的上限（串口单次写超时是 0.2s）。
ZERO_FLUSH_TIMEOUT_S = 0.8

# 串口写入异常后的自动重连参数：间隔 1.0s，最多尝试 5 次；重连后立即发全松键零状态帧。
RECONNECT_COOLDOWN_S = 1.0
RECONNECT_MAX_ATTEMPTS = 5

_MAX_KEYS = 6
_ABS_MID = 16384

# btn 掩码
_BUTTON_BITS = {
    "left": 0x01, "right": 0x02, "middle": 0x04,
    "x1": 0x08, "x2": 0x10,
    "back": 0x08, "forward": 0x10, "backward": 0x08,
}

# 修饰键：别名 -> (规范名, mod 位)
_MOD_KEYS = {
    "ctrl": ("lctrl", 0x01), "control": ("lctrl", 0x01),
    "lctrl": ("lctrl", 0x01), "ctrl_l": ("lctrl", 0x01),
    "rctrl": ("rctrl", 0x10), "ctrl_r": ("rctrl", 0x10),
    "shift": ("lshift", 0x02), "lshift": ("lshift", 0x02),
    "shift_l": ("lshift", 0x02),
    "rshift": ("rshift", 0x20), "shift_r": ("rshift", 0x20),
    "alt": ("lalt", 0x04), "lalt": ("lalt", 0x04), "alt_l": ("lalt", 0x04),
    "ralt": ("ralt", 0x40), "alt_r": ("ralt", 0x40),
    "gui": ("lgui", 0x08), "win": ("lgui", 0x08), "cmd": ("lgui", 0x08),
    "meta": ("lgui", 0x08), "lgui": ("lgui", 0x08), "gui_l": ("lgui", 0x08),
    "rgui": ("rgui", 0x80), "gui_r": ("rgui", 0x80),
}

# 命名键别名 -> 规范名
_KEY_ALIASES = {
    "return": "enter", "escape": "esc", "bksp": "backspace",
    "del": "delete", "ins": "insert",
    "page_up": "pageup", "pgup": "pageup",
    "page_down": "pagedown", "pgdn": "pagedown",
    "caps_lock": "capslock", "print_screen": "printscreen",
    "prtsc": "printscreen", "apps": "menu",
}

# 命名键 -> HID usage 码
_KEY_NAMES = {
    "enter": 0x28, "esc": 0x29, "backspace": 0x2A, "tab": 0x2B,
    "space": 0x2C, "capslock": 0x39,
    "printscreen": 0x46, "scrolllock": 0x47, "pause": 0x48,
    "insert": 0x49, "home": 0x4A, "pageup": 0x4B, "delete": 0x4C,
    "end": 0x4D, "pagedown": 0x4E,
    "right": 0x4F, "left": 0x50, "down": 0x51, "up": 0x52,
    "numlock": 0x53, "menu": 0x65,
}
for _i in range(1, 13):
    _KEY_NAMES[f"f{_i}"] = 0x3A + _i - 1

# 单字符 -> (HID usage, 是否需要 Shift)，按 US 布局
_CHAR_MAP: dict[str, tuple[int, bool]] = {}
for _i, _ch in enumerate("abcdefghijklmnopqrstuvwxyz"):
    _CHAR_MAP[_ch] = (0x04 + _i, False)
    _CHAR_MAP[_ch.upper()] = (0x04 + _i, True)
for _i, _ch in enumerate("1234567890"):
    _CHAR_MAP[_ch] = (0x1E + _i, False)
for _ch, _usage in {
    " ": 0x2C, "-": 0x2D, "=": 0x2E, "[": 0x2F, "]": 0x30,
    "\\": 0x31, ";": 0x33, "'": 0x34, "`": 0x35,
    ",": 0x36, ".": 0x37, "/": 0x38,
}.items():
    _CHAR_MAP[_ch] = (_usage, False)
for _ch, _usage in {
    "_": 0x2D, "+": 0x2E, "{": 0x2F, "}": 0x30, "|": 0x31,
    ":": 0x33, '"': 0x34, "~": 0x35,
    "<": 0x36, ">": 0x37, "?": 0x38,
    "!": 0x1E, "@": 0x1F, "#": 0x20, "$": 0x21, "%": 0x22,
    "^": 0x23, "&": 0x24, "*": 0x25, "(": 0x26, ")": 0x27,
}.items():
    _CHAR_MAP[_ch] = (_usage, True)


class SerialHidError(RuntimeError):
    """串口不可用：打不开、写入失败或端口被占用。"""


def available_ports() -> list[dict]:
    """列出系统串口：[{device, description, hwid}]。"""
    if list_ports is None:
        return []
    out = []
    try:
        for p in list_ports.comports():
            out.append({"device": str(p.device),
                        "description": str(p.description or ""),
                        "hwid": str(p.hwid or "")})
    except Exception:
        return []
    return out


def pick_port(configured: str = "") -> str:
    """优先用配置值；否则优先 USB 串口（CH343/CH340/CP210/FT232），跳过 COM1。"""
    configured = str(configured or "").strip()
    if configured:
        return configured
    ports = available_ports()
    if not ports:
        return ""
    markers = ("USB", "CH343", "CH340", "CP210", "FT232", "ACM")
    preferred = [p for p in ports
                 if any(m in (p["description"] + " " + p["hwid"]).upper()
                        for m in markers)]
    return (preferred or ports)[0]["device"]


def _parse_key(key: str):
    """键名 -> (规范 token, 类型, 值, 是否需要 Shift)。

    类型 "key" 时值为 HID usage；类型 "mod" 时值为 mod 位。
    """
    raw = str(key or "")
    if not raw:
        return None
    low = raw.strip().lower()
    if low.startswith("key."):
        low = low.split(".", 1)[1]
    if low in _MOD_KEYS:
        token, bit = _MOD_KEYS[low]
        return token, "mod", bit, False
    name = _KEY_ALIASES.get(low, low)
    if name in _KEY_NAMES:
        return name, "key", _KEY_NAMES[name], False
    if len(raw) == 1:
        ent = _CHAR_MAP.get(raw)
        if ent is None:
            ent = _CHAR_MAP.get(raw.lower())
        if ent is not None:
            usage, shift = ent
            return raw.lower(), "key", usage, shift
    return None


def _parse_button(button: str):
    name = str(button or "").strip().lower()
    name = {"l": "left", "r": "right", "m": "middle"}.get(name, name)
    return name if name in _BUTTON_BITS else None


def _cursor_abs() -> tuple[int, int]:
    """当前系统光标换算成 0~32767 绝对坐标，避免首帧心跳把指针甩到屏幕中心。"""
    try:
        user32 = ctypes.windll.user32

        class _POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        pt = _POINT()
        if not user32.GetCursorPos(ctypes.byref(pt)):
            return _ABS_MID, _ABS_MID
        vx = int(user32.GetSystemMetrics(76))
        vy = int(user32.GetSystemMetrics(77))
        vw = max(int(user32.GetSystemMetrics(78)) - 1, 1)
        vh = max(int(user32.GetSystemMetrics(79)) - 1, 1)
        nx = max(0, min(32767, int(round((pt.x - vx) * 32767 / vw))))
        ny = max(0, min(32767, int(round((pt.y - vy) * 32767 / vh))))
        return nx, ny
    except Exception:
        return _ABS_MID, _ABS_MID


class SerialHidBackend:
    """一条串口连接；影子状态 + 独立状态帧发送线程。"""

    def __init__(self, port: str, log_fn=None, baud: int = BAUD) -> None:
        if serial is None:
            raise SerialHidError(f"pyserial 未安装：{SERIAL_IMPORT_ERROR}")
        if not port:
            raise SerialHidError("没有可用串口")
        self.port = str(port)
        self._baud = int(baud)
        self._log = log_fn or (lambda _text: None)
        self._ser = None
        try:
            self._ser = serial.Serial(
                port=self.port, baudrate=self._baud, bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE, stopbits=serial.STOPBITS_ONE,
                timeout=0, write_timeout=0.2)
        except Exception as exc:
            raise SerialHidError(
                f"打开 {self.port} 失败：{type(exc).__name__}: {exc}") from exc
        try:
            self._ser.dtr = False
            self._ser.rts = False
        except Exception:
            pass
        # 等板子从“开串口引起的复位”中启动，避免第一条指令被丢
        time.sleep(OPEN_SETTLE_S)

        self._lock = threading.RLock()
        self._cv = threading.Condition(self._lock)
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._io_lock = threading.Lock()

        # 影子状态
        self._units: dict[str, tuple[str, int, bool]] = {}
        self._down_at: dict[str, float] = {}
        self._release_at: dict[str, float] = {}
        self._buttons: set[str] = set()
        self._btn_down_at: dict[str, float] = {}
        self._btn_release_at: dict[str, float] = {}
        self._x, self._y = _cursor_abs()
        self._wheel = 0

        self._version = 0
        self._written = -1
        self._last_sent = 0.0
        self._fault: Exception | None = None
        self._reconnecting = False
        self._key_overflow_warned = False
        self._rx_buf = b""
        self._rx_err_at = 0.0

        self._thread = threading.Thread(
            target=self._run, name=f"serial-hid-{self.port}", daemon=True)
        self._thread.start()

    # ------------------------------ 发送线程 ------------------------------ #
    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._pump()
            except Exception as exc:  # noqa: BLE001 - 串口异常先尝试自动重连，失败再走失效流程
                if not self._stop.is_set() and self._try_reconnect(exc):
                    continue
                self._fail(exc)
                break
            if self._stop.is_set():
                break
            with self._lock:
                active = bool(self._units or self._buttons
                              or self._release_at or self._btn_release_at
                              or self._wheel
                              or self._version != self._written)
            if active:
                # 有键/鼠标键按住或待释放：高精度 sleep 维持 200Hz 发送节奏。
                # 不用 Event.wait，Windows 上它的毫秒超时会被量化到 ~15ms。
                time.sleep(SEND_TICK_S)
            else:
                # 空闲：事件唤醒（API 调用立即发），否则每 50ms 醒一次维持心跳
                self._wake.wait(HEARTBEAT_S * 0.5)
                self._wake.clear()

    def _pump(self) -> None:
        now = time.monotonic()
        with self._lock:
            if self._fault is not None:
                return
            changed = self._expire(now)
            heartbeat = (now - self._last_sent) >= HEARTBEAT_S
            wheel = self._wheel
            if not (changed or heartbeat or wheel or
                    self._version != self._written):
                return
            line = self._frame_locked()
            version = self._version
            self._wheel = 0
            ser = self._ser
        if ser is None:
            raise SerialHidError("串口已关闭")
        self._write(ser, line)
        if wheel:
            self._write(ser, f"W,{wheel}\n")
        self._drain_rx(ser)
        with self._lock:
            if version > self._written:
                self._written = version
            self._last_sent = now
            self._cv.notify_all()

    def _expire(self, now: float) -> bool:
        """处理到期的最短按住释放；返回状态是否变化。"""
        changed = False
        for token, due in list(self._release_at.items()):
            if now >= due:
                self._release_at.pop(token, None)
                self._down_at.pop(token, None)
                if self._units.pop(token, None) is not None:
                    changed = True
        for button, due in list(self._btn_release_at.items()):
            if now >= due:
                self._btn_release_at.pop(button, None)
                self._btn_down_at.pop(button, None)
                if button in self._buttons:
                    self._buttons.discard(button)
                    changed = True
        if changed:
            self._version += 1
        return changed

    def _frame_locked(self) -> str:
        usages = sorted({value for kind, value, _ in self._units.values()
                         if kind == "key"})
        if len(usages) > _MAX_KEYS:
            if not self._key_overflow_warned:
                self._key_overflow_warned = True
                self._log(f"[串口] 同时按住超过 {_MAX_KEYS} 个键，"
                          "状态帧只保留前 6 个 HID usage")
            usages = usages[:_MAX_KEYS]
        mods = 0
        for kind, value, shift in self._units.values():
            if kind == "mod":
                mods |= value
            elif shift:
                mods |= 0x02
        btn = 0
        for button in self._buttons:
            btn |= _BUTTON_BITS.get(button, 0)
        slots = usages + [0] * (_MAX_KEYS - len(usages))
        return (f"S,{int(self._x)},{int(self._y)},{btn},{mods},"
                + ",".join(str(v) for v in slots) + "\n")

    def _write(self, ser, data: str) -> None:
        raw = data.encode("ascii")
        with self._io_lock:
            n = ser.write(raw)
        if n != len(raw):
            raise SerialHidError(f"写入不完整：{n}/{len(raw)}")

    def _drain_rx(self, ser) -> None:
        """非阻塞排空固件回传日志，保留半包防截断 [WD]/[ERR]/[WARN] 告警。"""
        try:
            with self._io_lock:
                waiting = getattr(ser, "in_waiting", 0)
                if not waiting:
                    return
                raw = ser.read(min(int(waiting), 512))
            if not raw:
                return
            self._rx_buf += raw
            if b"\n" not in self._rx_buf:
                if len(self._rx_buf) > 4096:
                    self._rx_buf = self._rx_buf[-1024:]
                return
            parts = self._rx_buf.split(b"\n")
            self._rx_buf = parts.pop()
            for chunk in parts:
                text = chunk.decode("utf-8", errors="ignore").strip()
                if text and ("[WD]" in text or "[ERR]" in text or "[WARN]" in text):
                    self._log(f"[ESP32] {text}")
        except Exception as exc:
            now = time.monotonic()
            if now - self._rx_err_at >= 5.0:
                self._rx_err_at = now
                self._log(f"[串口·RX异常] {type(exc).__name__}: {exc}")

    def send(self, line: str) -> None:
        """原始行下发：仅供离线测量/调试，正常键鼠路径不要用。"""
        line = str(line)
        if not line:
            return
        with self._lock:
            self._ensure_ok()
            ser = self._ser
            if ser is None:
                raise SerialHidError("串口重连中，暂不可发送原始指令")
        self._write(ser, line + "\n")

    def _try_reconnect(self, exc: Exception) -> bool:
        """串口瞬断时自动重连，成功后立即下发全松键零状态帧防卡键。"""
        self._rx_buf = b""
        with self._lock:
            self._reconnecting = True
            self._units.clear()
            self._buttons.clear()
            self._down_at.clear()
            self._release_at.clear()
            self._btn_down_at.clear()
            self._btn_release_at.clear()
            self._wheel = 0
            old_ser = self._ser
            self._ser = None
            zero_line = self._frame_locked()
        if old_ser is not None:
            try:
                self._write(old_ser, "\n" + zero_line)
            except Exception:
                pass
            try:
                old_ser.close()
            except Exception:
                pass
        self._log(f"[串口] 写入异常，开始自动重连 {self.port}：{type(exc).__name__}: {exc}")

        for attempt in range(1, RECONNECT_MAX_ATTEMPTS + 1):
            if self._stop.wait(RECONNECT_COOLDOWN_S):
                break
            new_ser = None
            try:
                new_ser = serial.Serial(
                    port=self.port, baudrate=self._baud, bytesize=serial.EIGHTBITS,
                    parity=serial.PARITY_NONE, stopbits=serial.STOPBITS_ONE,
                    timeout=0, write_timeout=0.2)
                try:
                    new_ser.dtr = False
                    new_ser.rts = False
                except Exception:
                    pass
                if self._stop.wait(OPEN_SETTLE_S):
                    try:
                        new_ser.close()
                    except Exception:
                        pass
                    break
                with self._lock:
                    if self._stop.is_set():
                        close_now = new_ser
                    else:
                        close_now = None
                        self._units.clear()
                        self._buttons.clear()
                        self._down_at.clear()
                        self._release_at.clear()
                        self._btn_down_at.clear()
                        self._btn_release_at.clear()
                        self._wheel = 0
                        self._version += 1
                        ver = self._version
                        reset_line = self._frame_locked()
                if close_now is not None:
                    try:
                        close_now.close()
                    except Exception:
                        pass
                    break
                self._write(new_ser, "\n" + reset_line)
                with self._lock:
                    if self._stop.is_set():
                        self._reconnecting = False
                        self._cv.notify_all()
                        aborted = new_ser
                    else:
                        aborted = None
                        self._ser = new_ser
                        self._fault = None
                        self._reconnecting = False
                        self._written = max(self._written, ver)
                        self._last_sent = time.monotonic()
                        self._cv.notify_all()
                if aborted is not None:
                    try:
                        aborted.close()
                    except Exception:
                        pass
                    return False
                self._log(f"[串口] 自动重连 {self.port} 成功（第 {attempt} 次），已下发全松键零状态帧")
                return True
            except Exception as re_exc:  # noqa: BLE001
                if new_ser is not None:
                    try:
                        new_ser.close()
                    except Exception:
                        pass
                self._log(
                    f"[串口] 自动重连 {self.port} 第 {attempt}/{RECONNECT_MAX_ATTEMPTS} 次失败："
                    f"{type(re_exc).__name__}: {re_exc}")

        with self._lock:
            self._reconnecting = False
            self._cv.notify_all()
        return False

    def _fail(self, exc: Exception) -> None:
        """写失败：尽力补一帧零状态，然后关闭串口并让后续调用快速失败。"""
        self._rx_buf = b""
        with self._lock:
            self._reconnecting = False
            if self._fault is None:
                self._fault = exc
            self._units.clear()
            self._buttons.clear()
            self._down_at.clear()
            self._release_at.clear()
            self._btn_down_at.clear()
            self._btn_release_at.clear()
            self._version += 1
            line = self._frame_locked()
            ser = self._ser
            self._ser = None
            self._cv.notify_all()
        if ser is not None:
            try:
                # 先补一个换行，截断可能写了一半的上一帧，再发零状态
                self._write(ser, "\n" + line)
            except Exception:
                pass
            try:
                ser.close()
            except Exception:
                pass
        self._log(f"[串口] 状态帧发送失败，串口已关闭：{type(exc).__name__}: {exc}")

    @property
    def link_ok(self) -> bool:
        """当前串口链路是否可用（已打开、无故障且未处于自动重连中）。"""
        with self._lock:
            return (self._ser is not None
                    and self._fault is None
                    and not self._reconnecting)

    @property
    def is_reconnecting(self) -> bool:
        """当前是否正处于自动重连阶段（供空闲回收线程持锁检查）。"""
        with self._lock:
            return bool(self._reconnecting)

    @property
    def has_held_inputs(self) -> bool:
        """当前是否仍有键盘按键或鼠标按键处于按下状态（供空闲关口保护检查）。"""
        with self._lock:
            return bool(self._units or self._buttons)

    def _ensure_ok(self) -> None:
        if self._fault is not None:
            raise SerialHidError(
                f"串口写入失败：{type(self._fault).__name__}: {self._fault}")
        if self._ser is None and not self._reconnecting:
            raise SerialHidError("串口已关闭")

    def _bump(self) -> None:
        self._version += 1
        self._wake.set()

    # ------------------------------ 鼠标 ------------------------------ #
    def move_abs(self, nx: int, ny: int) -> None:
        with self._lock:
            self._ensure_ok()
            self._x = max(0, min(32767, int(nx)))
            self._y = max(0, min(32767, int(ny)))
            self._bump()

    def move_rel(self, dx: int, dy: int) -> None:
        with self._lock:
            self._ensure_ok()
            self._x = max(0, min(32767, self._x + int(dx)))
            self._y = max(0, min(32767, self._y + int(dy)))
            self._bump()

    def click(self, button: str) -> None:
        b = _parse_button(button)
        if not b:
            return
        with self._lock:
            self._ensure_ok()
            now = time.monotonic()
            self._buttons.add(b)
            self._btn_down_at[b] = now
            self._btn_release_at[b] = now + BUTTON_MIN_HOLD_S
            self._bump()

    def mouse_down(self, button: str) -> None:
        b = _parse_button(button)
        if not b:
            return
        with self._lock:
            self._ensure_ok()
            if b in self._buttons and b not in self._btn_release_at:
                return
            self._buttons.add(b)
            self._btn_down_at[b] = time.monotonic()
            self._btn_release_at.pop(b, None)
            self._bump()

    def mouse_up(self, button: str) -> None:
        b = _parse_button(button)
        if not b:
            return
        with self._lock:
            self._ensure_ok()
            if b not in self._buttons:
                # 即使本地影子未记录，仍强制刷一帧同步释放，防止跨进程/丢包后远端卡鼠标键
                self._btn_down_at.pop(b, None)
                self._btn_release_at.pop(b, None)
                self._bump()
                return
            now = time.monotonic()
            down = self._btn_down_at.pop(b, None)
            if down is not None and (now - down) < BUTTON_MIN_HOLD_S:
                self._btn_release_at[b] = down + BUTTON_MIN_HOLD_S
            else:
                self._buttons.discard(b)
                self._btn_release_at.pop(b, None)
                self._bump()

    def wheel(self, delta: int) -> None:
        d = max(-127, min(127, int(delta)))
        if not d:
            return
        with self._lock:
            self._ensure_ok()
            self._wheel = max(-127, min(127, self._wheel + d))
            self._wake.set()

    # ------------------------------ 键盘 ------------------------------ #
    def key_click(self, key: str) -> None:
        unit = _parse_key(key)
        if unit is None:
            return
        token, kind, value, shift = unit
        with self._lock:
            self._ensure_ok()
            now = time.monotonic()
            self._units[token] = (kind, value, shift)
            self._down_at[token] = now
            self._release_at[token] = now + KEY_MIN_HOLD_S
            self._bump()

    def key_down(self, key: str) -> None:
        unit = _parse_key(key)
        if unit is None:
            return
        token, kind, value, shift = unit
        with self._lock:
            self._ensure_ok()
            if token in self._units and token not in self._release_at:
                return
            self._units[token] = (kind, value, shift)
            self._down_at[token] = time.monotonic()
            self._release_at.pop(token, None)
            self._bump()

    def key_up(self, key: str) -> None:
        unit = _parse_key(key)
        if unit is None:
            return
        token = unit[0]
        with self._lock:
            self._ensure_ok()
            if token not in self._units:
                # 即使本地影子未记录，仍强制刷一帧同步释放，防止跨进程/丢包后远端卡键
                self._down_at.pop(token, None)
                self._release_at.pop(token, None)
                self._bump()
                return
            now = time.monotonic()
            down = self._down_at.pop(token, None)
            if down is not None and (now - down) < KEY_MIN_HOLD_S:
                self._release_at[token] = down + KEY_MIN_HOLD_S
            else:
                self._units.pop(token, None)
                self._release_at.pop(token, None)
                self._bump()

    # ------------------------------ 释放 / 关闭 ------------------------------ #
    def set_state(self, nx: int, ny: int, buttons: int = 0, mod: int = 0,
                  usages=()) -> None:
        """外部整帧接管（手动键鼠转发专用）。

        直接改写影子状态，由发送线程按 heartbeat/version 发完整 ``S`` 帧。
        与 :meth:`key_down` / :meth:`mouse_down` 那套增量 API **不能混用**：
        手动转发期间不能有脚本/UGP1 同时写同一串口。
        """
        with self._lock:
            self._ensure_ok()
            self._x = max(0, min(32767, int(nx)))
            self._y = max(0, min(32767, int(ny)))
            self._units.clear()
            for bit in (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80):
                if int(mod) & bit:
                    self._units[f"mf-mod-{bit}"] = ("mod", bit, False)
            for index, usage in enumerate(list(usages)[:6]):
                value = int(usage) & 0xFF
                if value:
                    self._units[f"mf-key-{index}-{value}"] = (
                        "key", value, False)
            old_btns = set(self._buttons)
            self._buttons = {
                name for name, bit in (("left", 0x01), ("right", 0x02),
                                       ("middle", 0x04), ("x1", 0x08),
                                       ("x2", 0x10))
                if int(buttons) & bit
            }
            if old_btns != self._buttons:
                self._log(
                    f"[串口·mf] buttons={buttons}(0x{buttons:02X})  "
                    f"→ {sorted(self._buttons)}  mod={mod}(0x{mod:02X})")
            self._down_at.clear()
            self._release_at.clear()
            self._btn_down_at.clear()
            self._btn_release_at.clear()
            self._version += 1
            self._wake.set()

    def force_release_all(self, extra_keys=()) -> dict:
        """发一帧零状态并等它写出去；返回清掉的键/鼠标键供日志使用。

        零状态帧保留当前 x/y，避免急停时把目标机指针甩到屏幕左上角。
        """
        extra_tokens: list[str] = []
        for key in extra_keys or ():
            unit = _parse_key(key)
            if unit is not None and unit[0] not in extra_tokens:
                extra_tokens.append(unit[0])

        with self._lock:
            self._ensure_ok()
            keys = [token for token, unit in self._units.items()
                    if unit[0] == "key"]
            buttons = sorted(self._buttons)
            self._units.clear()
            self._buttons.clear()
            self._down_at.clear()
            self._release_at.clear()
            self._btn_down_at.clear()
            self._btn_release_at.clear()
            self._wheel = 0
            # 重连阶段 _ser 为空且重连成功会主动补发全零帧；直接清空本地影子并返回，
            # 避免在 _cv 上白等 800ms 后超时抛错。
            if self._ser is None and self._reconnecting:
                return {"keys": keys + extra_tokens, "buttons": buttons}
            self._version += 1
            target = self._version
            self._wake.set()

            deadline = time.monotonic() + ZERO_FLUSH_TIMEOUT_S
            while (self._written < target and self._fault is None
                   and not self._stop.is_set() and self._ser is not None):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cv.wait(remaining)
            if self._fault is not None:
                raise SerialHidError(
                    f"串口写入失败：{type(self._fault).__name__}: {self._fault}")
            if self._written < target:
                raise SerialHidError(
                    f"零状态帧写入超时（{int(ZERO_FLUSH_TIMEOUT_S * 1000)}ms）")
        return {"keys": keys + extra_tokens, "buttons": buttons}

    def release_all(self) -> None:
        try:
            self.force_release_all()
        except Exception as exc:  # noqa: BLE001 - 退出路径只记日志
            self._log(f"[串口] 补发零状态失败：{type(exc).__name__}: {exc}")

    def close(self) -> None:
        if self.link_ok:
            self.release_all()
        self._stop.set()
        self._wake.set()
        with self._lock:
            self._cv.notify_all()
        thread = getattr(self, "_thread", None)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.5)
        with self._lock:
            ser = self._ser
            self._ser = None
        if ser is not None:
            try:
                ser.close()
            except Exception:
                pass