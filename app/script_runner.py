"""用户脚本的加载 / 运行 / 停止。

为什么放在独立子进程里跑
------------------------
线程方案有三个无法绕过的缺陷，都会被用户感知成"点了停止没用"：
1. 脚本阻塞在 C 层调用（time.sleep / ctypes.Sleep / Event.wait / 第三方阻塞 API）时，
   没有任何 Python 级钩子能打断它；
2. 线程无法被强制杀死，CPython 也不行（PyThreadState_SetAsyncExc 仍要等 GIL 与字节码）；
3. 脚本里 `except BaseException: pass` 能把停止异常吞掉，永远停不下来。

因此这里把脚本放到**独立子进程**（同解释器、cwd 指向程序根目录），停止时直接
`terminate()` / `kill()`，是操作系统层面的强杀，任何阻塞都挡不住。

停止后不残留输入
----------------
主进程的全局键鼠监听（pynput）能看到子进程注入的每一个事件，所以停止时按
"当前真实按下"的键位补发释放，再叠加一次 InputCore.release_all() 兜底，
鼠标拖拽中被打断也不会留下按住的左键。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time

from .input_api import InputCore, InputStateMonitor, PhysicalOutputLost
from .live_results import DetectAPI
from .notify import WeChatNotifier
from .paths import app_dir
from .region_state import RegionAPI

# 源码运行 = outputs/；打包后 = exe 所在目录（脚本子进程的 cwd）
BASE_DIR = app_dir()

CREATE_NO_WINDOW = 0x08000000


class ScriptStopped(BaseException):
    """保留给脚本兼容使用（新实现是直接终止进程，不会再抛这个异常）。"""


class ScriptInputAPI:
    """注入到脚本运行环境的对象，通过 `api` / `kb` / `ms` / `input_state` 使用。"""

    def __init__(self, core: InputCore, monitor: InputStateMonitor, log_fn,
                 stop_event: "threading.Event | None" = None,
                 pause_event: "threading.Event | None" = None) -> None:
        self._core = core
        self._monitor = monitor
        self._log_fn = log_fn
        # 子进程优雅停止：script_host 注册的 F12 / stdin STOP 回调置位后，check_stop() 抛
        # ScriptStopped unwind 主循环，让 script_host 的 finally 跑 release_all+close，
        # 主动释放 COM4，避免主程序补发和子进程抢串口导致 PermissionError/补发延迟。
        self._stop_event = stop_event
        # H7: 人工抢权/暂停事件（F10 或主程序控制管道切换）
        self._pause_event = pause_event
        self.mouse = _MouseAPI(self)
        self.keyboard = _KeyboardAPI(self)
        self.input_state = _InputStateAPI(self)
        self.detect = DetectAPI()
        self.wechat = WeChatNotifier(core)
        self.region = RegionAPI()
        # 统一抓屏（屏幕区域 / 按窗口），实现见 app.script_host._ScreenAPI
        from .script_host import _ScreenAPI

        self.screen = _ScreenAPI(self.region)

    # ------------------------------ 基础设施 ------------------------------ #
    def check_stop(self) -> None:
        """F12 / 停止信号置位后抛 ScriptStopped，unwind 主循环走 script_host 的 finally 释放。"""
        if self._stop_event is not None and self._stop_event.is_set():
            raise ScriptStopped()

    def stop_requested(self) -> bool:
        return bool(self._stop_event is not None and self._stop_event.is_set())

    def is_paused(self) -> bool:
        """H7: 是否处于人工抢权/暂停状态（F10 切换）。"""
        return bool(self._pause_event is not None and self._pause_event.is_set())

    def set_paused(self, paused: bool) -> None:
        if self._pause_event is None:
            return
        if paused:
            self._pause_event.set()
        else:
            self._pause_event.clear()

    def link_ok(self) -> bool:
        """S1: 物理串口链路当前是否健康（重连中或已断线返回 False）。"""
        return bool(getattr(self._core, "serial_link_ok", True))

    def sleep(self, seconds: float) -> None:
        """可中断睡眠：停止标志置位后提前返回，让主循环尽快退出释放串口。"""
        end = time.monotonic() + max(0.0, float(seconds))
        while True:
            if self.stop_requested():
                return
            left = end - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(left, 0.01))

    def log(self, *args) -> None:
        self._log_fn(" ".join(str(a) for a in args))

    def _core_or_stop(self) -> InputCore:
        self.check_stop()
        return self._core


class _MouseAPI:
    """鼠标注入。坐标一律是物理像素，原点为主屏左上角。"""

    def __init__(self, api: ScriptInputAPI) -> None:
        self._api = api

    def position(self) -> tuple[int, int]:
        return self._api._monitor.mouse_position

    def move_to(self, x: int, y: int) -> None:
        """绝对移动到 (x, y)。"""
        core = self._api._core_or_stop()
        if self._api.is_paused():
            return
        core.move_to(x, y)

    def move_to_screen(self, x: int, y: int, client_rect,
                       frame_size=None, **kwargs) -> bool:
        """按 UM 客户区/画面尺寸移动到屏幕点（与主程序转发同一换算）。

        ``client_rect`` 是本机桌面绝对矩形 ``[left, top, w, h]``，``frame_size``
        是画面尺寸 ``[w, h]``（可空）。支持 human/lognorm 等拟人化参数透传。
        返回 False 表示客户区无效、本帧未发送。
        """
        core = self._api._core_or_stop()
        if self._api.is_paused():
            return False
        return core.move_to_screen(
            x, y, client_rect, frame_size, **kwargs)

    def move(self, dx: int, dy: int) -> None:
        """相对移动 (dx, dy)，受系统指针加速度影响。"""
        core = self._api._core_or_stop()
        if self._api.is_paused():
            return
        core.move_by(dx, dy)

    def down(self, button: str = "left") -> None:
        core = self._api._core_or_stop()
        if self._api.is_paused():
            return
        core.mouse_down(button)

    def up(self, button: str = "left") -> None:
        # H2: 释放操作不经过 _core_or_stop，保证停止标志置位后 finally 里的抬键仍能执行
        self._api._core.mouse_up(button)

    def click(self, button: str = "left", count: int = 1,
              interval: float = 0.08, **kwargs) -> None:
        core = self._api._core_or_stop()
        if self._api.is_paused():
            return
        core.click(button, count, interval, **kwargs)

    def double_click(self, button: str = "left", **kwargs) -> None:
        core = self._api._core_or_stop()
        if self._api.is_paused():
            return
        core.double_click(button, **kwargs)

    def click_client(self, x: int, y: int, button: str = "left", count: int = 1,
                     interval: float = 0.08, **kwargs) -> None:
        core = self._api._core_or_stop()
        if self._api.is_paused():
            return
        core.click_client(
            x, y, button, count, interval, **kwargs)

    def wheel_client(self, x: int, y: int, clicks: float,
                     horizontal: bool = False, **kwargs) -> None:
        core = self._api._core_or_stop()
        if self._api.is_paused():
            return
        core.mouse_wheel_client(
            x, y, clicks, horizontal, **kwargs)

    def scroll(self, clicks: float, horizontal: bool = False) -> None:
        """clicks > 0 向上/向左滚动。"""
        core = self._api._core_or_stop()
        if self._api.is_paused():
            return
        core.scroll(clicks, horizontal)

    def drag_to(self, x: int, y: int, button: str = "left", duration: float = 0.2) -> None:
        """按住按钮拖拽到绝对坐标。"""
        core = self._api._core_or_stop()
        if self._api.is_paused():
            return
        start_x, start_y = self._api._monitor.mouse_position
        core.mouse_down(button)
        try:
            steps = max(1, int(duration / 0.02))
            for i in range(1, steps + 1):
                if self._api.stop_requested() or self._api.is_paused():
                    break
                core.move_to(
                    int(start_x + (x - start_x) * i / steps),
                    int(start_y + (y - start_y) * i / steps),
                )
                time.sleep(0.02)
        finally:
            core.mouse_up(button)


class _KeyboardAPI:
    """键盘注入。键名见 README: 'a'..'z', '0'..'9', 'ctrl', 'shift', 'alt', 'enter',
    'tab', 'esc', 'space', 'backspace', 'delete', 'up/down/left/right', 'f1'..'f24' 等。"""

    def __init__(self, api: ScriptInputAPI) -> None:
        self._api = api

    def down(self, key: str) -> None:
        core = self._api._core_or_stop()
        if self._api.is_paused():
            return
        core.key_down(key)

    def up(self, key: str) -> None:
        # H2: 释放操作不经过 _core_or_stop，保证停止标志置位后 finally 里的抬键仍能执行
        self._api._core.key_up(key)

    def press(self, *keys: str) -> None:
        core = self._api._core_or_stop()
        if self._api.is_paused():
            return
        core.press(*keys)

    def release(self, *keys: str) -> None:
        # H2: 同上，释放类操作始终放行
        self._api._core.release(*keys)

    def tap(self, key: str, times: int = 1, interval: float = 0.08, **kwargs) -> None:
        core = self._api._core_or_stop()
        if self._api.is_paused():
            return
        core.tap(key, times, interval, **kwargs)

    def hotkey(self, *keys: str, **kwargs) -> None:
        """组合键，例如 hotkey('ctrl', 'c')。"""
        core = self._api._core_or_stop()
        if self._api.is_paused():
            return
        core.hotkey(*keys, **kwargs)

    def type_text(self, text: str, interval: float = 0.085, **kwargs) -> None:
        """输入文本 (Unicode，支持中文)。"""
        core = self._api._core_or_stop()
        if self._api.is_paused():
            return
        core.type_text(text, interval, **kwargs)

    def replace_text(self, text: str, interval: float = 0.045) -> None:
        """全选并逐字替换文本；每字符前检查停止信号并使用可中断 sleep，F12 可在单字符内中止。"""
        core = self._api._core_or_stop()
        if self._api.is_paused():
            return
        ctrl_down = False
        a_down = False
        try:
            core.key_down("ctrl")
            ctrl_down = True
            self._api.sleep(0.025)
            if self._api.is_paused():
                return
            self._api._core_or_stop().key_down("a")
            a_down = True
            self._api.sleep(0.055)
        finally:
            if a_down:
                try:
                    self._api._core.key_up("a")
                except (Exception, PhysicalOutputLost):
                    pass
            if ctrl_down:
                try:
                    self._api._core.key_up("ctrl")
                except (Exception, PhysicalOutputLost):
                    pass
        self._api.sleep(0.045)
        iv = max(0.0, float(interval))
        for ch in str(text):
            self._api.check_stop()
            if self._api.is_paused():
                return
            self._api._core_or_stop().type_text(ch, interval=0)
            if iv > 0.0:
                self._api.sleep(iv)

    def release_all_keys(self) -> None:
        # H2: 停止后兜底全释放始终放行
        self._api._core.release_all_keys()


class _InputStateAPI:
    """只读的键鼠状态 / 事件接口。"""

    def __init__(self, api: ScriptInputAPI) -> None:
        self._api = api

    @property
    def mouse_position(self) -> tuple[int, int]:
        return self._api._monitor.mouse_position

    @property
    def keys_down(self) -> list[str]:
        return self._api._monitor.keys_down

    @property
    def mouse_buttons_down(self) -> list[str]:
        return self._api._monitor.buttons_down

    def is_down(self, key: str) -> bool:
        """某个键当前是否按下，例如 is_down('ctrl') / is_down('a')。"""
        return self._api._monitor.is_down(key)

    def is_mouse_down(self, button: str = "left") -> bool:
        return button in self._api._monitor.buttons_down

    def poll_events(self, max_items: int = 200) -> list[dict]:
        """取走自上次调用以来的键鼠事件 (key_down/key_up/mouse_down/mouse_up/scroll)。"""
        return self._api._monitor.poll_events(max_items)

    def wait_for_key(self, key: str | None = None, timeout: float = 10.0) -> str | None:
        """阻塞等待某个键按下；key=None 表示任意键。超时返回 None。"""
        deadline = time.monotonic() + max(0.0, float(timeout))
        wanted = key.lower() if key else None
        while time.monotonic() < deadline:
            self._api.check_stop()
            for ev in self.poll_events():
                if ev["type"] == "key_down" and (wanted is None or ev["key"] == wanted):
                    return ev["key"]
            time.sleep(0.02)
        return None

    def wait_for_click(self, button: str | None = None, timeout: float = 10.0) -> dict | None:
        deadline = time.monotonic() + max(0.0, float(timeout))
        while time.monotonic() < deadline:
            self._api.check_stop()
            for ev in self.poll_events():
                if ev["type"] == "mouse_down" and (button is None or ev["button"] == button):
                    return ev
            time.sleep(0.02)
        return None


class ScriptRunner:
    """以独立子进程运行用户脚本，支持强杀式停止。"""

    def __init__(self, core: InputCore, monitor: InputStateMonitor, log_fn) -> None:
        self._core = core
        self._monitor = monitor
        self._log = log_fn
        self._proc: subprocess.Popen | None = None
        self._reader: threading.Thread | None = None
        self._path = ""
        self._run: dict = {}
        self._lock = threading.RLock()
        # 后台补发计数：停止流程可等它结束，保证串口"补发复用句柄、最后只关一次"
        self._release_waiters_lock = threading.Lock()
        self._release_active = 0
        self._release_idle = threading.Event()
        self._release_idle.set()
        # 窗口后台模式下，子进程把“当前按住的键”写到这里；
        # 停止/急停时父进程按它补 key-up，不依赖子进程是否还活着。
        self._held_file = ""
        self.on_finished = None  # callable(path, ok, message)

    # ------------------------------ 状态 -------------------------------- #
    @property
    def running(self) -> bool:
        proc = self._proc
        return proc is not None and proc.poll() is None

    @property
    def path(self) -> str:
        return self._path

    @property
    def pid(self) -> int | None:
        proc = self._proc
        return proc.pid if proc is not None else None

    # ------------------------------ 控制 -------------------------------- #
    def start(self, path: str) -> None:
        with self._lock:
            if self.running:
                raise RuntimeError("已有脚本在运行，请先停止")
            if not os.path.isfile(path):
                raise FileNotFoundError(path)

            env = dict(os.environ)
            env["PYTHONUNBUFFERED"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            # 双保险：打包后的子进程实测不认这两个变量（见 script_host.force_utf8_stdio），
            # 真正兜底的是子进程里显式 reconfigure；这里保留是为了源码运行时也一致。
            env["PYTHONUTF8"] = "1"
            # 后台注入后端会把按住的键写到这个文件；父进程停止时据此补 up。
            held_file = os.path.join(
                tempfile.gettempdir(),
                f"ysd_held_{os.getpid()}_{time.time_ns()}.json")
            self._held_file = held_file
            self._remove_held_file(held_file)
            env["YSD_HELD_FILE"] = held_file

            run = {"stopped": False, "held_file": held_file, "releasing": False}
            self._run = run
            self._path = path
            self._monitor.drain()  # 丢掉历史事件，避免脚本一启动误读旧按键
            # 打包后没有 python.exe：用 exe 自身带内部参数重新拉起自己。
            # 正常启动（不带 --script-host）完全不走这条分支。
            if getattr(sys, "frozen", False):
                cmd = [sys.executable, "--script-host", path, str(os.getpid())]
            else:
                cmd = [sys.executable, "-u", "-m", "app.script_host", path,
                       str(os.getpid())]
            self._proc = subprocess.Popen(
                cmd,
                cwd=BASE_DIR,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=CREATE_NO_WINDOW,
            )
            self._log(f"[脚本] 已启动独立进程 PID={self._proc.pid}: {os.path.basename(path)}")
            self._reader = threading.Thread(
                target=self._read_output, args=(self._proc, path, run), daemon=True,
                name="script-output",
            )
            self._reader.start()

    @staticmethod
    def _send_control_cmd(proc: subprocess.Popen | None, cmd: str) -> bool:
        """H1/H7: 通过 stdin 控制管道向子进程发送指令（STOP / PAUSE / RESUME / TOGGLE_PAUSE）。"""
        if proc is None or proc.poll() is not None:
            return False
        pipe = getattr(proc, "stdin", None)
        if pipe is None:
            return False
        try:
            pipe.write(f"{cmd}\n")
            pipe.flush()
            return True
        except Exception:
            return False

    def toggle_pause(self) -> bool:
        """H7: 通知运行中的子进程切换人工抢权/暂停状态。"""
        with self._lock:
            proc = self._proc
        return self._send_control_cmd(proc, "TOGGLE_PAUSE")

    def set_paused(self, paused: bool) -> bool:
        """通过 stdin 控制管道显式暂停或恢复运行中的脚本子进程。"""
        with self._lock:
            proc = self._proc
        return self._send_control_cmd(proc, "PAUSE" if paused else "RESUME")

    def stop(self, wait: float = 0.0) -> bool:
        """停止脚本进程：先经 stdin 管道发 STOP 触发优雅释放，超时再强杀兜底（H1）。

        wait=0（GUI 默认）：锁内只做「标记 stopped + 取进程」，锁外发 STOP 并把
        宽限等待与补发键位释放丢到后台 daemon 线程后立即返回，绝不阻塞 UI 线程。
        wait>0：阻塞等待最多 wait 秒，超时再 kill，用于命令行/测试场景。
        返回是否已确认结束（非阻塞模式返回 True 表示终止请求已发出）。
        """
        already_releasing = False
        with self._lock:
            proc = self._proc
            run = self._run
            held_file = str(run.get("held_file") or self._held_file or "")
            if proc is not None and proc.poll() is not None:
                proc = None
            if proc is not None:
                run["stopped"] = True
                if wait <= 0:
                    if run.get("releasing"):
                        already_releasing = True
                    else:
                        run["releasing"] = True
        if proc is None:
            if wait <= 0:
                self._release_async(None, held_file)
                return True
            self._release_stuck_input()
            self._release_background_held(held_file)
            return True
        # H1: 无论点「停止」按钮还是 F12，先通过 stdin 管道立即通知子进程置 stop_event 并释放键鼠
        self._send_control_cmd(proc, "STOP")
        if wait <= 0:
            if not already_releasing:
                self._release_async(proc, held_file)
            return True
        try:
            proc.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except Exception:
                pass
        except Exception:
            pass
        # 进程可能在被杀前刚好按下新键，进程结束后再补一次
        self._release_stuck_input()
        self._release_background_held(held_file)
        with self._lock:
            if self._proc is proc:
                self._proc = None
        return True if proc is None else not self._is_alive(proc)

    def _release_async(self, proc: subprocess.Popen | None = None,
                       held_file: str | None = None) -> None:
        """后台补发键位/鼠标释放：调用线程（UI）只负责 terminate，不碰串口。"""
        with self._release_waiters_lock:
            self._release_active += 1
            self._release_idle.clear()

        def run() -> None:
            try:
                self._release_in_background(proc, held_file)
            finally:
                with self._release_waiters_lock:
                    self._release_active = max(0, self._release_active - 1)
                    if self._release_active == 0:
                        self._release_idle.set()

        threading.Thread(target=run, daemon=True, name="script-release").start()

    def wait_release_idle(self, timeout: float = 10.0) -> bool:
        """等本对象的后台补发结束。

        停止流程在关闭串口前调用它：先让脚本侧补发把要写的都写完（复用同一个
        已打开句柄），再补一轮并关闭，避免"刚关掉又被后台补发重新打开"。
        """
        return bool(self._release_idle.wait(timeout))

    # 子进程看到 F12 后自行释放键鼠并退出的宽限期；超时仍存活则强杀兜底。
    _GRACE_EXIT_S = 1.2

    def _release_in_background(self, proc: subprocess.Popen | None = None,
                               held_file: str | None = None) -> None:
        # 宽限等待：子进程自己的 F12 监听会触发释放+退出，让它先干净退出（释放 COM4），
        # 主程序补发时串口已空闲，避免 PermissionError / 补发延迟 ~1s。
        if proc is not None:
            deadline = time.monotonic() + self._GRACE_EXIT_S
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    break
                time.sleep(0.05)
            # 宽限期到仍存活 → 强杀兜底
            if proc.poll() is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=1.0)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass
            if proc.poll() is not None:
                with self._lock:
                    if self._proc is proc:
                        self._proc = None
        try:
            self._release_stuck_input()
        except Exception:
            pass
        try:
            self._release_background_held(held_file)
        except Exception:
            pass

    @staticmethod
    def _is_alive(proc: subprocess.Popen) -> bool:
        try:
            return proc.poll() is None
        except Exception:
            return False

    def _release_stuck_input(self) -> None:
        """按"当前真实按下"的状态补发释放，覆盖子进程注入残留的键与鼠标键。

        仅在前台后端下按本机 monitor 补发 mouse_up/key_up；双机串口模式下不把控制机
        人手正按着的鼠标/F12 发往串口，也不在子进程尚未退出前用无重试的单键调用抢 COM 口，
        统一交由带端口占用重试的 force_release_all() 兜底。
        """
        active_backend = "foreground"
        try:
            active_backend = str(self._core.backend_info().get("active") or "foreground")
        except Exception:
            pass
        if active_backend == "foreground":
            try:
                buttons = list(self._monitor.buttons_down)
            except Exception:
                buttons = []
            for button in buttons:
                try:
                    self._core.mouse_up(button)
                except (Exception, PhysicalOutputLost):
                    pass
            try:
                keys = list(self._monitor.keys_down)
            except Exception:
                keys = []
            for key in keys:
                try:
                    self._core.key_up(key)
                except (Exception, PhysicalOutputLost):
                    pass
        try:
            self._core.release_all()
        except (Exception, PhysicalOutputLost):
            pass
        # 兜底：串口带 6 次端口占用重试补全零帧，前台扫描系统真实按下状态
        try:
            self._core.force_release_all()
        except (Exception, PhysicalOutputLost):
            pass

    def _release_background_held(self, path: str | None = None) -> None:
        """按子进程发布的按下集合，用窗口后台 PostMessage 通道补发 key/mouse-up。

        子进程可能已被强杀，所以这里不依赖它的任何配合；窗口后台文件带目标 hwnd/title。
        """
        target_path = self._held_file if path is None else path
        if not target_path:
            return
        try:
            with open(target_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                self._remove_held_file(target_path)
                return
            keys = [str(k) for k in (data.get("keys") or [])]
            buttons = [str(b) for b in (data.get("buttons") or [])]
        except (OSError, ValueError):
            return
        if not keys and not buttons:
            self._remove_held_file(target_path)
            return
        kind = str(data.get("backend") or "").strip().lower()
        if kind != "background":
            self._remove_held_file(target_path)
            return
        from .background_input import BackgroundInputBackend

        backend = BackgroundInputBackend(
            hwnd=int(data.get("hwnd") or 0),
            title=str(data.get("title") or ""), held_file="")
        released = []
        expected = len(keys) + len(buttons)
        try:
            for key in keys:
                try:
                    backend.key_up(key)
                except Exception as exc:  # noqa: BLE001 - 进程可能已经退出
                    self._log(f"[输入] 停止时补发 {key} 的 key-up 失败：{exc}")
                    break
                released.append(key)
            if len(released) == len(keys):
                for button in buttons:
                    try:
                        backend.mouse_up(button)
                    except Exception as exc:  # noqa: BLE001
                        self._log(f"[输入] 停止时补发 {button} 的 mouse-up 失败：{exc}")
                        break
                    released.append(button)
        finally:
            backend.close()
        if released:
            self._log(f"[输入] 已通过 {kind} 后台补发抬起："
                      + "、".join(released))
        if len(released) == expected:
            self._remove_held_file(target_path)

    def _remove_held_file(self, path: str | None = None) -> None:
        target_path = self._held_file if path is None else path
        if not target_path:
            return
        for target in (target_path, target_path + ".tmp"):
            try:
                os.remove(target)
            except OSError:
                pass

    # ------------------------------ 输出 -------------------------------- #
    def _read_output(self, proc: subprocess.Popen, path: str, run: dict) -> None:
        try:
            for line in proc.stdout:  # 进程结束/被 kill 后自动 EOF
                line = line.rstrip("\r\n")
                if line:
                    self._log(line)
        except Exception:
            pass
        finally:
            for pipe in (getattr(proc, "stdin", None), getattr(proc, "stdout", None)):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass
        try:
            code = proc.wait(timeout=5)
        except Exception:
            code = -1

        # 进程已结束：按本轮次绑定的按下集合再补一次，覆盖“终止瞬间刚按下”的键
        held_file = str(run.get("held_file") or "")
        try:
            self._release_background_held(held_file)
        except Exception:
            pass
        self._remove_held_file(held_file)

        stopped = run["stopped"]
        if stopped:
            message, ok = "已停止（进程已强制终止）", False
        elif code == 0:
            message, ok = "执行结束", True
        else:
            message, ok = f"异常退出 (exit code {code})", False
        self._log(f"[脚本] {message}")
        with self._lock:
            if self._proc is proc:
                self._proc = None
        if self.on_finished is not None:
            try:
                self.on_finished(path, ok, message)
            except Exception:
                pass
