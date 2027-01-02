"""用户脚本的独立执行进程。

由 ScriptRunner 拉起，源码运行和打包后命令不同：
- 源码：`python -u -m app.script_host <脚本路径> <父进程PID>`
- 打包：`YoloScreenDetector.exe --script-host <脚本路径> <父进程PID>`
  （没有 python.exe，所以用 exe 自身带内部参数重新拉起自己）

为什么必须单独一个进程
----------------------
线程里的脚本只要阻塞在 C 层调用（time.sleep / ctypes.Sleep / Event.wait /
第三方阻塞 API）或写了 `except BaseException: pass`，Python 侧就没有任何办法
把它停下来。放到独立进程后，主进程可以直接 TerminateProcess，任何阻塞都无效。

本模块职责
----------
1. 建立注入核心、全局监听，组装脚本命名空间（api / kb / ms / input_state / sleep / log）；
2. compile + exec 执行用户脚本，异常打印 traceback 到 stdout（由主进程转发到日志）；
3. 看护父进程：主程序崩溃/被强杀时立刻补发释放并退出，不留按住的键位；
4. 正常退出前统一 release_all()。
"""

from __future__ import annotations

import ctypes
import os
import sys
import threading
import time
import traceback
from ctypes import wintypes

from .input_api import InputCore, PhysicalOutputLost, get_monitor
from .key_config import load_key_config
from .minimap_state import MinimapAPI
from .paths import app_dir
from .script_runner import ScriptInputAPI, ScriptStopped
from .window_capture import (
    WindowCapturer,
    WindowError,
    capture_config_path,
    load_capture_config,
)

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
_kernel32.OpenProcess.restype = wintypes.HANDLE
_kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
_kernel32.WaitForSingleObject.restype = wintypes.DWORD
_kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
_kernel32.CloseHandle.restype = wintypes.BOOL

SYNCHRONIZE = 0x00100000


def force_utf8_stdio() -> None:
    """把 stdout/stderr 固定成 UTF-8。

    PyInstaller `--windowed` 打包后，脚本子进程的 `sys.stdout` 虽然是
    TextIOWrapper，但 encoding 取的是系统 ANSI 代码页（中文机 gbk、日文机
    cp932、繁体机 cp950、英文机 cp1252）。实测 `PYTHONIOENCODING=utf-8` 与
    `PYTHONUTF8=1` 在这种进程里都不生效（sys.flags.utf8_mode 仍为 0），而主进程
    固定按 UTF-8 解管道，两边不一致就会整段乱码；在英文/日文机上中文还会直接
    抛 UnicodeEncodeError，被 `_out` 吞掉后日志整行消失。

    这里在子进程启动最早期显式改回 UTF-8，源码运行与打包运行行为一致。
    """
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is None:
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


# 已经是独立进程，输出必须立刻可见（主进程按行读 stdout）
def _out(text: str) -> None:
    line = text + "\n"
    # 直接写底层字节流：不依赖 sys.stdout.encoding，也不受重新包装影响
    buf = getattr(sys.stdout, "buffer", None)
    if buf is not None:
        try:
            buf.write(line.encode("utf-8", "replace"))
            buf.flush()
            return
        except Exception:
            pass
    stream = sys.stdout
    if stream is not None:
        try:
            stream.write(line)
            stream.flush()
            return
        except Exception:
            pass
    # windowed 打包可能没有 sys.stdout；父进程用管道接 fd 1，直接写描述符
    try:
        os.write(1, line.encode("utf-8", "replace"))
    except Exception:
        pass


def _watch_parent(parent_pid: int, core: InputCore, monitor,
                  screen_api=None) -> None:
    """父进程一消失就自我清理并退出，避免脚本变成孤儿继续操作键鼠。"""
    ctypes.set_last_error(0)
    handle = _kernel32.OpenProcess(SYNCHRONIZE, False, parent_pid)
    if not handle:
        err = ctypes.get_last_error()
        # ERROR_INVALID_PARAMETER (87) 表示父 PID 已不存在，不能静默放弃看门狗，
        # 必须立刻走自我清理并退出；其余权限错误才保守返回。
        if err != 87:
            return
    else:
        try:
            _kernel32.WaitForSingleObject(handle, 0xFFFFFFFF)
        finally:
            _kernel32.CloseHandle(handle)
    try:
        core.release_all()
    except (Exception, PhysicalOutputLost):
        pass
    for button in list(getattr(monitor, "buttons_down", []) or []):
        try:
            core.mouse_up(button)
        except (Exception, PhysicalOutputLost):
            pass
    if screen_api is not None:
        try:
            screen_api.close()
        except Exception:
            pass
    try:
        core.close()
    except (Exception, PhysicalOutputLost):
        pass
    _out("[host] 主程序已退出，脚本进程自行结束")
    os._exit(0)


def _safe_call(fn, default=None):
    try:
        return fn()
    except Exception:
        return default


class _ScreenAPI:
    """统一抓屏：按 capture_config.json 自动选「窗口抓取」或「屏幕区域抓取」。

    宿主界面把抓取源写在程序目录的 capture_config.json（mode=screen|window +
    标题/句柄）。窗口模式即使窗口被其它窗口遮挡，也能向窗口要画面。

    `grab()` 返回 **BGR** ndarray（与 `region.capture()` / cv2 一致）：
    - 窗口模式：默认抓窗口客户区整幅；传 rect（屏幕绝对坐标）时换算成客户区
      局部坐标裁一块，窗口移动后同一块屏幕坐标仍对应窗口内同一位置；
    - 屏幕模式：默认抓外层识别区域；传 rect 时抓那块屏幕。
    `info()` 返回当前模式与窗口/区域信息（排查用）。
    """

    def __init__(self, region_api) -> None:
        self._region = region_api
        self._lock = threading.RLock()
        self._cap: WindowCapturer | None = None
        self._cap_key = None
        self._config = {"mode": "screen", "title": "", "hwnd": 0}
        # 识别区域录像：LKVM 直接挂共享内存，摄像头源按需二次打开（可能被预览占用）
        self._lkvm = None
        self._lkvm_name = ""
        self._lkvm_seq = 0
        # 按 (name, seq, rect) 缓存裁剪后的识别区域帧：seq 没变直接复用，不重复整帧读/裁
        self._lkvm_cache_key = None
        self._lkvm_cache = None
        self._cam = None
        self._cam_index: int | None = None

    def close(self) -> None:
        with self._lock:
            cap, self._cap, self._cap_key = self._cap, None, None
            lkvm, self._lkvm, self._lkvm_name = self._lkvm, None, ""
            self._lkvm_seq = 0
            self._lkvm_cache_key = None
            self._lkvm_cache = None
            cam, self._cam, self._cam_index = self._cam, None, None
        for obj in (cap, lkvm, cam):
            if obj is not None:
                try:
                    obj.close()
                except Exception:
                    pass

    def config(self) -> dict:
        with self._lock:
            self._config = load_capture_config()
            return dict(self._config)

    def mode(self) -> str:
        return self.config().get("mode", "screen")

    def _window(self) -> WindowCapturer:
        cfg = self.config()
        key = (int(cfg.get("hwnd") or 0), str(cfg.get("title") or ""))
        old_cap = None
        with self._lock:
            if self._cap is None or key != self._cap_key:
                old_cap = self._cap
                self._cap = WindowCapturer(hwnd=key[0], title=key[1] or None)
                self._cap_key = key
            cap = self._cap
        if old_cap is not None:
            try:
                old_cap.close()
            except Exception:
                pass
        return cap

    def info(self) -> dict:
        cfg = self.config()
        out = {"mode": cfg.get("mode", "screen"),
               "title": cfg.get("title", ""), "hwnd": cfg.get("hwnd", 0),
               "config": capture_config_path()}
        if out["mode"] == "window":
            try:
                out.update(self._window().info())
            except Exception as exc:
                out["error"] = str(exc)
        else:
            try:
                out["rect"] = list(self._region.outer().screen_rect)
            except Exception as exc:
                out["error"] = str(exc)
        return out

    def grab(self, rect=None):
        """抓一帧，返回 BGR ndarray；失败抛 RuntimeError / WindowError。"""
        import numpy as np

        cfg = self.config()
        if cfg.get("mode") == "window":
            if rect is None:
                # 硬约束：窗口模式也不许抓整窗；默认用外层区域，取不到就报错
                try:
                    rect = self._region.outer().screen_rect
                except Exception as exc:
                    raise RuntimeError(
                        f"没有外层区域，拒绝整窗抓取：{exc}") from exc
            cap = self._window()
            img = cap.grab_screen_rect(rect)
            return np.ascontiguousarray(img[:, :, ::-1])   # RGB -> BGR
        if rect is None:
            rect = self._region.outer().screen_rect
        x, y, w, h = (int(v) for v in rect)
        try:
            import mss
        except Exception as exc:
            raise RuntimeError(f"屏幕抓取不可用：缺少 mss（{exc}）") from exc
        try:
            with mss.mss() as sct:
                shot = sct.grab({"left": x, "top": y, "width": w, "height": h})
                return np.ascontiguousarray(np.array(shot)[:, :, :3])  # BGRA -> BGR
        except Exception as exc:
            raise RuntimeError(
                f"屏幕抓取失败: {type(exc).__name__}: {exc}") from exc

    @staticmethod
    def _camera_rect(cfg: dict):
        raw = cfg.get("camera_rect")
        if not isinstance(raw, (list, tuple)) or len(raw) != 4:
            return None
        try:
            x, y, w, h = (int(v) for v in raw)
        except (TypeError, ValueError):
            return None
        if w <= 0 or h <= 0:
            return None
        return x, y, w, h

    def recognized_rect(self):
        """当前识别区域：camera/lkvm 取 camera_rect；屏幕/窗口取外层区域。"""
        cfg = self.config()
        src = str(cfg.get("source") or "screen").lower()
        if src in ("camera", "lkvm"):
            rect = self._camera_rect(cfg)
            if rect is None:
                raise RuntimeError("camera_rect 未配置或无效")
            return rect
        try:
            return tuple(int(v) for v in self._region.outer().screen_rect)
        except Exception as exc:
            raise RuntimeError(f"没有外层识别区域：{exc}") from exc

    def _lkvm_frame(self, cfg: dict):
        name = str(cfg.get("lkvm_name") or "LocalKVM_Frame_v1")
        with self._lock:
            if self._lkvm is None or self._lkvm_name != name:
                if self._lkvm is not None:
                    try:
                        self._lkvm.close()
                    except Exception:
                        pass
                from .lkvm_shm import LkvmShmReader
                self._lkvm = LkvmShmReader(name)
                self._lkvm_name = name
                self._lkvm_seq = 0
                self._lkvm_cache_key = None
                self._lkvm_cache = None
            reader = self._lkvm
        # 零拷贝读：BGR 帧是共享内存视图，调用方必须立即裁剪/拷贝
        out = reader.read_bgr(wait_new=False, timeout=0.5,
                              last_seq=self._lkvm_seq, copy_payload=True)
        if out is None:
            raise RuntimeError("LKVM 暂无可用画面")
        seq, _ts, _fmt, bgr = out
        with self._lock:
            self._lkvm_seq = seq
        return seq, bgr

    def _camera_frame(self, cfg: dict):
        import numpy as np
        index = int(cfg.get("camera_index", 0) or 0)
        old_cam = None
        with self._lock:
            if self._cam is None or self._cam_index != index:
                from .camera_capture import CameraCapturer
                old_cam = self._cam
                self._cam = CameraCapturer(index=index)
                self._cam_index = index
            cam = self._cam
        if old_cam is not None:
            try:
                old_cam.close()
            except Exception:
                pass
        rgb = cam.grab()
        return np.ascontiguousarray(rgb[:, :, ::-1])

    def grab_recognized(self):
        """抓一帧「识别区域」的 BGR 画面，尺寸严格等于 recognized_rect()。

        屏幕/窗口源：识别区域就是外层区域，走原 grab(rect)；
        采集卡/LKVM：按 camera_rect 从源帧里裁，不再抓屏幕上的外层框。
        """
        cfg = self.config()
        src = str(cfg.get("source") or "screen").lower()
        rect = self.recognized_rect()
        if src not in ("camera", "lkvm"):
            return self.grab(rect)
        lkvm_seq = None
        if src == "lkvm":
            lkvm_seq, frame = self._lkvm_frame(cfg)
        else:
            frame = self._camera_frame(cfg)
        x, y, w, h = rect
        cache_key = None
        if lkvm_seq is not None:
            cache_key = (self._lkvm_name, int(lkvm_seq),
                         (int(x), int(y), int(w), int(h)))
            with self._lock:
                if (self._lkvm_cache_key == cache_key
                        and self._lkvm_cache is not None):
                    return self._lkvm_cache.copy()
        fh, fw = frame.shape[:2]
        if x < 0 or y < 0 or x + w > fw or y + h > fh:
            raise RuntimeError(
                f"识别区域 {x},{y} {w}×{h} 超出源画面 {fw}×{fh}")
        crop = frame[y:y + h, x:x + w]
        if crop.shape[0] != h or crop.shape[1] != w:
            raise RuntimeError("识别区域裁剪尺寸不一致")
        import numpy as np
        if src == "lkvm":
            # LKVM 的 BGR 帧是共享内存视图（会被写入端复用），必须裁成独立可写副本；
            # 整帧选区时切片仍是视图，不能直接复用，否则下一帧会覆盖缓存内容。
            crop = np.array(crop, copy=True, order="C")
        else:
            crop = np.ascontiguousarray(crop)
            # 摄像头源的 BGR 帧可能是只读视图；脚本可能原地修改，这里补成可写副本
            if not crop.flags.writeable:
                crop = crop.copy()
        if cache_key is not None:
            with self._lock:
                self._lkvm_cache_key = cache_key
                self._lkvm_cache = crop.copy()
        return crop


def build_namespace(api: ScriptInputAPI, path: str) -> dict:
    """组装脚本命名空间。

    区域相关（屏幕物理像素）：
    - `me_region`：命名子区域 rect (x, y, w, h)，未绘制为 None；
    - `um_state_path`：UnifiedMonitor 状态文件路径（jc 判据只读这个文件）；
    - `vitals_state_path`：血条/蓝条 OCR 状态文件路径（自动吃药读取）；
    - `capture_region`：子区域包围盒（总抓屏区），未绘制为 None；
    - `capture_mode`："union"（一次抓并集）或 "split"（相距太远，分别抓）；
    - `region`：RegionAPI（旧接口保留），可用 region.zone("me") 动态刷新。
    这些是脚**启动时**的快照；运行中改区域请用 region.zone(...) 重新读取。

    抓屏统一走 `screen`（按 capture_config.json 的抓取源：屏幕区域 / 窗口）：
    `screen.grab()` 返回 BGR，`screen.info()` 给出当前模式与窗口信息。
    """
    region_api = api.region

    def _rect(name):
        info = _safe_call(lambda: region_api.zone(name))
        return tuple(int(v) for v in info.screen_rect) if info is not None else None

    return {
        "__name__": "__user_script__",
        "__file__": path,
        "__builtins__": __builtins__,
        "api": api,
        "kb": api.keyboard,
        "ms": api.mouse,
        "input_state": api.input_state,
        "detect": api.detect,
        "wechat": api.wechat,
        "region": region_api,
        "minimap": MinimapAPI(),
        "screen": api.screen,
        "um_state_path": os.path.join(app_dir(), "um_state.json"),
        # 自动吃药：宿主 OCR 发布的血条/蓝条状态文件（hpmp_state.json）
        "vitals_state_path": os.path.join(app_dir(), "hpmp_state.json"),
        "me_region": _rect("me"),
        "capture_region": _safe_call(region_api.capture_rect),
        "capture_mode": _safe_call(region_api.capture_mode, "union"),
        "sleep": api.sleep,
        "log": api.log,
        "ScriptStopped": ScriptStopped,
        "PhysicalOutputLost": PhysicalOutputLost,
    }


def _watch_stdin_commands(on_stop, on_pause_toggle, on_set_pause,
                          stream=None, stop_on_eof: bool = False) -> None:
    """H1/H7: 监听父进程通过 stdin 管道发来的控制指令（STOP / PAUSE / RESUME / TOGGLE_PAUSE）。"""
    src = sys.stdin if stream is None else stream
    if src is None:
        return
    try:
        for raw in src:
            cmd = str(raw).strip().upper()
            if not cmd:
                continue
            if cmd == "STOP":
                on_stop()
                return
            if cmd == "TOGGLE_PAUSE":
                on_pause_toggle()
            elif cmd == "PAUSE":
                on_set_pause(True)
            elif cmd == "RESUME":
                on_set_pause(False)
        if stop_on_eof:
            on_stop()
    except Exception:
        pass


_CONSOLE_CTRL_HANDLER_REF = None


def _register_console_ctrl_handler(on_stop) -> None:
    """S4: 注册 Windows SetConsoleCtrlHandler，控制台直接关闭时立刻释放键鼠。"""
    global _CONSOLE_CTRL_HANDLER_REF
    if sys.platform != "win32":
        return
    try:
        handler_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)
        _kernel32.SetConsoleCtrlHandler.argtypes = (handler_type, wintypes.BOOL)
        _kernel32.SetConsoleCtrlHandler.restype = wintypes.BOOL

        def _handler(_ctrl_type: int) -> bool:
            try:
                on_stop()
            except Exception:
                pass
            return False  # 继续走系统默认关闭流程

        cb = handler_type(_handler)
        if _kernel32.SetConsoleCtrlHandler(cb, True):
            _CONSOLE_CTRL_HANDLER_REF = cb
    except Exception:
        pass


def main(argv: list[str]) -> int:
    force_utf8_stdio()
    # P0-06: 脚本子进程启用进程级 DPI 感知，确保 GetSystemMetrics 与宿主物理像素口径一致
    try:
        from .window_capture import enable_dpi_awareness
        enable_dpi_awareness()
    except Exception:
        pass
    # H8: 限制 OpenCV 内部线程池为 1，避免与主进程/YOLO/OCR 线程争抢 CPU
    try:
        import cv2
        cv2.setNumThreads(1)
    except Exception:
        pass
    if len(argv) < 3:
        _out("用法: python -m app.script_host <脚本路径> [父进程PID]")
        return 2
    path = os.path.abspath(argv[1])
    parent_pid = int(argv[2]) if argv[2].isdigit() else 0
    if not os.path.isfile(path):
        _out(f"[host] 脚本不存在: {path}")
        return 2

    cfg = _safe_call(load_key_config, {}) or {}
    capture_cfg = _safe_call(load_capture_config, {}) or {}
    core = InputCore(
        backend=str(cfg.get("input_backend") or "serial"),
        log_fn=_out,
        serial_port=str(cfg.get("serial_port") or ""),
        background_hwnd=int(capture_cfg.get("hwnd") or 0),
        background_title=str(capture_cfg.get("title") or ""),
        allow_local_fallback=bool(cfg.get("allow_local_fallback", False)))
    monitor = get_monitor()
    if not monitor.start():
        _out(f"[host] 键鼠监听不可用（input_state 只能读到空状态）: {monitor.error}")

    # 优雅停止：F12 / 信号 / stdin STOP 仅置位事件，由独立异步释放线程执行
    # core.release_all() 与日志输出，绝不在 WH_KEYBOARD_LL 钩子或信号处理器内
    # 同步阻塞或抢锁（防超 300ms 被 Windows 静默脱钩或信号重入死锁）。
    from collections import deque

    stop_event = threading.Event()
    pause_event = threading.Event()
    pause_lock = threading.Lock()
    pause_toggle_at = [0.0]
    release_wake = threading.Event()
    release_need = threading.Event()
    release_stop = threading.Event()
    async_logs: deque[str] = deque(maxlen=64)

    def _async_release_worker() -> None:
        while not release_stop.is_set():
            release_wake.wait(0.2)
            release_wake.clear()
            if release_stop.is_set():
                break
            if release_need.is_set():
                release_need.clear()
                try:
                    core.release_all()
                except (Exception, PhysicalOutputLost):
                    pass
            while async_logs:
                try:
                    msg = async_logs.popleft()
                except IndexError:
                    break
                try:
                    _out(msg)
                except Exception:
                    pass

    async_release_thread = threading.Thread(
        target=_async_release_worker, daemon=True, name="host-async-release",
    )
    async_release_thread.start()

    def _on_panic_stop() -> None:
        if stop_event.is_set():
            return
        stop_event.set()
        release_need.set()
        async_logs.append("[脚本] 收到停止信号，正在异步释放键鼠并退出")
        release_wake.set()

    def _set_pause(paused: bool) -> None:
        changed = False
        with pause_lock:
            if paused:
                if not pause_event.is_set():
                    pause_event.set()
                    changed = True
            else:
                if pause_event.is_set():
                    pause_event.clear()
                    changed = True
        if not changed:
            return
        if paused:
            release_need.set()
            async_logs.append("[脚本] 人工抢权暂停（F10）：已释放键鼠，再按 F10 恢复挂机")
        else:
            async_logs.append("[脚本] 人工抢权解除（F10）：恢复挂机")
        release_wake.set()

    def _on_pause_toggle() -> None:
        now_m = time.monotonic()
        with pause_lock:
            # H7 防抖：主进程与子进程可能同时捕获同一次 F10 按键，200ms 内合并为一次切换
            if now_m - pause_toggle_at[0] < 0.20:
                return
            pause_toggle_at[0] = now_m
            target = not pause_event.is_set()
        _set_pause(target)

    monitor.on_panic(_on_panic_stop)
    monitor.on_pause(_on_pause_toggle)
    _register_console_ctrl_handler(_on_panic_stop)
    _in_finally = [False]
    _term_raised = [False]
    # P1-H2: 注册 SIGINT/SIGTERM（及 Windows SIGBREAK）信号处理；信号帧内只置位无锁事件，
    # 不做任何同步锁/串口 I/O，交由异步线程与主线程 finally 安全收尾。
    try:
        import signal as _sig

        def _on_term_signal(_signum, _frame):
            if _in_finally[0]:
                return
            _on_panic_stop()
            if not _term_raised[0]:
                _term_raised[0] = True
                raise SystemExit(0)

        for _sname in ("SIGINT", "SIGTERM", "SIGBREAK"):
            _s = getattr(_sig, _sname, None)
            if _s is not None:
                try:
                    _sig.signal(_s, _on_term_signal)
                except (OSError, ValueError, RuntimeError):
                    pass
    except Exception:
        pass

    api = ScriptInputAPI(core, monitor, _out,
                         stop_event=stop_event, pause_event=pause_event)

    # H1/H7: 监听父进程 stdin 控制管道（点 GUI「停止」按钮时立即生效，不依赖 pynput）
    threading.Thread(
        target=_watch_stdin_commands,
        args=(_on_panic_stop, _on_pause_toggle, _set_pause),
        kwargs={"stop_on_eof": bool(parent_pid)},
        daemon=True, name="stdin-control",
    ).start()

    if parent_pid:
        threading.Thread(
            target=_watch_parent, args=(parent_pid, core, monitor, api.screen),
            daemon=True, name="parent-watchdog",
        ).start()

    namespace = build_namespace(api, path)

    code = 0
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            source = fh.read()
        exec(compile(source, path, "exec"), namespace)
    except SystemExit as exc:
        code = int(exc.code or 0) if isinstance(exc.code, int) else 1
    except ScriptStopped:
        # 优雅停止：主循环被 check_stop 中断，finally 已释放键鼠并关串口
        code = 0
    except PhysicalOutputLost as exc:
        # B1: 物理串口失活且禁止回退本机 SendInput，立即停机告警
        _out(f"[host] ⛔ 物理输出中断，已安全停机（未回退本机 SendInput）：{exc}")
        code = 3
    except BaseException:
        _out("[host] 脚本抛出异常:\n" + traceback.format_exc().rstrip())
        code = 1
    finally:
        _in_finally[0] = True
        release_stop.set()
        release_wake.set()
        try:
            async_release_thread.join(timeout=1.0)
        except Exception:
            pass
        while async_logs:
            try:
                _out(async_logs.popleft())
            except Exception:
                break
        try:
            api.screen.close()
        except Exception:
            pass
        try:
            core.release_all()
        except (Exception, PhysicalOutputLost):
            pass
        try:
            core.close()
        except (Exception, PhysicalOutputLost):
            pass
        try:
            monitor.stop()
        except (Exception, PhysicalOutputLost):
            pass
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv))
