"""打包后的离屏自检（内部参数 --selftest）。

为什么要它
----------
PyInstaller 打包最容易坏的三处是：Qt 插件、模型/资源路径、脚本子进程自拉起。
这里在**离屏** Qt 下把这三条链路各跑一遍，结果写到 exe 旁边的 logs/selftest.log，
正常双击运行不会触发。

覆盖内容
--------
1. 界面构建并显示（不弹到前台，QT_QPA_PLATFORM=offscreen）；
2. 默认模型按钮 → 路径解析 → 真实加载 + 推理；
3. 框选遮罩：模拟按下/拖动/松开，校验返回的物理像素区域，并用它抓一帧屏幕；
4. 脚本子进程：加载一个无害示例脚本 → 运行 → 收到日志 → 停止 → 确认进程退出；
5. 进程清理：停止后不应残留 --script-host 子进程。
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import time
import traceback

RESULTS: list[tuple[str, bool, str]] = []
T0 = time.perf_counter()


def _log_path() -> str:
    from .paths import app_dir

    log_dir = os.path.join(app_dir(), "logs")
    os.makedirs(log_dir, exist_ok=True)
    return os.path.join(log_dir, "selftest.log")


def _write(text: str) -> None:
    try:
        with open(_log_path(), "a", encoding="utf-8") as fh:
            fh.write(text + "\n")
    except Exception:
        pass


def _check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((name, bool(ok), detail))
    _write(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" | {detail}" if detail else ""))
    return bool(ok)


def _pump(app, seconds: float) -> None:
    end = time.perf_counter() + max(0.0, seconds)
    while time.perf_counter() < end:
        app.processEvents()
        time.sleep(0.01)


def _wait(app, pred, timeout: float, step: float = 0.02) -> bool:
    end = time.perf_counter() + timeout
    while time.perf_counter() < end:
        app.processEvents()
        try:
            if pred():
                return True
        except Exception:
            pass
        time.sleep(step)
    app.processEvents()
    try:
        return bool(pred())
    except Exception:
        return False


def _watchdog(seconds: float) -> None:
    def _kill() -> None:
        _write(f"[FAIL] 自检超时（>{seconds:.0f}s），强制退出")
        os._exit(3)

    timer = threading.Timer(seconds, _kill)
    timer.daemon = True
    timer.start()


def _region_test(app, win, out: dict) -> None:
    """驱动一次真实的框选：按下 (100,100) → 松开 (300,300)。"""
    from PySide6.QtCore import QEvent, QPointF, Qt, QTimer
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtWidgets import QApplication

    from . import region_selector as rs

    # 用可变状态模拟光标：单击/拖拽预览绘制时也会读取光标位置，
    # 若按调用次数取点，预览会提前消耗点位导致起点错位、终点取点耗尽。
    cursor = {"pos": (100, 100)}

    def _fake_cursor():
        return cursor["pos"]

    original = rs.cursor_pos
    rs.cursor_pos = _fake_cursor

    def _find_dialog():
        dlg = QApplication.activeModalWidget()
        if isinstance(dlg, rs.RegionSelector):
            return dlg
        # 离屏平台下 activeModalWidget() 可能为 None，退化为扫描顶层窗口
        for widget in QApplication.topLevelWidgets():
            if isinstance(widget, rs.RegionSelector) and widget.isVisible():
                return widget
        return None

    def _drive() -> None:
        dlg = None
        for _ in range(50):
            dlg = _find_dialog()
            if dlg is not None:
                break
            app.processEvents()
            time.sleep(0.02)
        if dlg is None:
            out["error"] = "框选遮罩没有出现"
            return
        try:
            out["painted"] = not dlg.grab().isNull()
            for etype, pos in ((QEvent.MouseButtonPress, QPointF(10, 10)),
                               (QEvent.MouseMove, QPointF(150, 150)),
                               (QEvent.MouseButtonRelease, QPointF(200, 200))):
                cursor["pos"] = (100, 100) if etype == QEvent.MouseButtonPress else (300, 300)
                event = QMouseEvent(etype, pos, Qt.LeftButton, Qt.LeftButton,
                                    Qt.NoModifier)
                QApplication.sendEvent(dlg, event)
                app.processEvents()
        except Exception as exc:
            out["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            if dlg.isVisible():       # 兜底：任何意外都不能让自检卡在模态里
                dlg.reject()

    QTimer.singleShot(200, _drive)
    try:
        win._choose_region()
    finally:
        rs.cursor_pos = original
        app.processEvents()


_KEEPALIVE: list = []


def _win32_test_window(title: str, x: int, y: int, w: int, h: int,
                       bg: int, fg: int, style: int = 0x90000000) -> dict:
    """创建一个真实顶层窗口（默认 WS_POPUP|WS_VISIBLE，无边框，客户区=窗口矩形）。

    背景填 bg，中间 60×60 填 fg，左上角 (8,8)-(28,28) 填白色：同时验证
    「遮挡后仍能抓到内容」与「客户区裁剪坐标换算」。颜色是 COLORREF(0x00BBGGRR)。
    窗口在后台线程里跑消息循环，返回 {"hwnd", "close"}。
    """
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT,
                                 wintypes.WPARAM, wintypes.LPARAM)

    class WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HANDLE),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", wintypes.HANDLE),
        ]

    class PAINTSTRUCT(ctypes.Structure):
        _fields_ = [
            ("hdc", wintypes.HDC),
            ("fErase", wintypes.BOOL),
            ("rcPaint", wintypes.RECT),
            ("fRestore", wintypes.BOOL),
            ("fIncUpdate", wintypes.BOOL),
            ("rgbReserved", ctypes.c_byte * 32),
        ]

    user32.DefWindowProcW.argtypes = (wintypes.HWND, wintypes.UINT,
                                      wintypes.WPARAM, wintypes.LPARAM)
    user32.DefWindowProcW.restype = ctypes.c_ssize_t
    user32.RegisterClassExW.argtypes = (ctypes.POINTER(WNDCLASSEXW),)
    user32.RegisterClassExW.restype = wintypes.ATOM
    user32.CreateWindowExW.argtypes = (
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID)
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.BeginPaint.argtypes = (wintypes.HWND, ctypes.POINTER(PAINTSTRUCT))
    user32.BeginPaint.restype = wintypes.HDC
    user32.EndPaint.argtypes = (wintypes.HWND, ctypes.POINTER(PAINTSTRUCT))
    user32.EndPaint.restype = wintypes.BOOL
    user32.FillRect.argtypes = (wintypes.HDC, ctypes.POINTER(wintypes.RECT),
                                wintypes.HBRUSH)
    user32.FillRect.restype = ctypes.c_int
    user32.GetMessageW.argtypes = (ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                                   wintypes.UINT, wintypes.UINT)
    user32.GetMessageW.restype = wintypes.BOOL

    def _fill(hdc, rect, color) -> None:
        brush = gdi32.CreateSolidBrush(color)
        try:
            user32.FillRect(hdc, ctypes.byref(rect), brush)
        finally:
            gdi32.DeleteObject(brush)

    def _proc(hwnd, msg, wparam, lparam):
        if msg == 0x000F:                      # WM_PAINT
            ps = PAINTSTRUCT()
            hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
            rc = wintypes.RECT()
            user32.GetClientRect(hwnd, ctypes.byref(rc))
            _fill(hdc, rc, bg)
            cw, ch = rc.right - rc.left, rc.bottom - rc.top
            _fill(hdc, wintypes.RECT(cw // 2 - 30, ch // 2 - 30,
                                     cw // 2 + 30, ch // 2 + 30), fg)
            _fill(hdc, wintypes.RECT(8, 8, 28, 28), 0x00FFFFFF)
            user32.EndPaint(hwnd, ctypes.byref(ps))
            return 0
        if msg == 0x0002:                      # WM_DESTROY
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    proc = WNDPROC(_proc)
    _KEEPALIVE.append(proc)

    state = {"hwnd": 0}
    ready = threading.Event()

    def _run() -> None:
        # 与 WindowCapturer 同一套坐标口径（物理像素），否则缩放屏上位置/尺寸会差一倍
        try:
            user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
        except Exception:
            pass
        hinst = kernel32.GetModuleHandleW(None)
        cls = f"YsdSelftestWin{id(state)}"
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = proc
        wc.hInstance = hinst
        wc.lpszClassName = cls
        if not user32.RegisterClassExW(ctypes.byref(wc)):
            ready.set()
            return
        # WS_POPUP | WS_VISIBLE：无边框，客户区就是 x/y/w/h
        hwnd = user32.CreateWindowExW(0, cls, title, style,
                                      int(x), int(y), int(w), int(h),
                                      None, None, hinst, None)
        state["hwnd"] = int(hwnd or 0)
        ready.set()
        if not hwnd:
            return
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

    threading.Thread(target=_run, daemon=True, name="selftest-window").start()
    ready.wait(5.0)

    def _close() -> None:
        hwnd = state["hwnd"]
        if hwnd and user32.IsWindow(hwnd):
            user32.PostMessageW(hwnd, 0x0010, 0, 0)   # WM_CLOSE → DestroyWindow

    return {"hwnd": state["hwnd"], "close": _close}


def _occlusion_test(app, out: dict) -> None:
    """可被遮挡的普通窗口：先置顶遮挡，再按窗口抓，确认不是黑图且内容正确。"""
    import ctypes
    from ctypes import wintypes

    from .window_capture import WindowCapturer, enable_dpi_awareness, find_window

    enable_dpi_awareness()
    bg = (220 << 16) | (120 << 8) | 30     # RGB(30,120,220)
    fg = (40 << 16) | (210 << 8) | 240     # RGB(240,210,40)
    target = _win32_test_window("YSD selftest target", 160, 120, 320, 240, bg, fg)
    occluder = _win32_test_window("YSD selftest occluder", 158, 118, 324, 244,
                                  0x000000, 0x000000)
    try:
        if not target["hwnd"] or not occluder["hwnd"]:
            out["error"] = "测试窗口创建失败"
            return
        _pump(app, 0.5)
        # 遮挡窗口置顶并完全盖住目标窗口
        u = ctypes.WinDLL("user32", use_last_error=True)
        u.SetWindowPos.argtypes = (wintypes.HWND, ctypes.c_void_p, ctypes.c_int,
                                   ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                   wintypes.UINT)
        u.SetWindowPos(occluder["hwnd"], ctypes.c_void_p(-1), 158, 118, 324, 244,
                       0x0002 | 0x0010 | 0x0040)   # NOMOVE|NOACTIVATE|SHOWWINDOW
        _pump(app, 0.5)
        cap = WindowCapturer(hwnd=target["hwnd"])
        rect = cap.rect()
        img = cap.grab()
        out["rect"] = rect
        out["shape"] = tuple(int(v) for v in img.shape[:2])
        out["mean"] = float(img.mean())
        out["backend"] = cap.backend
        out["center"] = tuple(int(v) for v in img[img.shape[0] // 2, img.shape[1] // 2])
        out["corner"] = tuple(int(v) for v in img[15, 15])
        crop = cap.grab_screen_rect((rect[0] + 12, rect[1] + 12, 10, 10))
        out["crop"] = tuple(int(v) for v in crop.reshape(-1, 3).mean(axis=0))
        out["found"] = find_window(title="YSD selftest target") == target["hwnd"]
        # 按内容区尺寸调整窗口本体，并确认抓图跟着变
        from .window_capture import resize_client

        resized = resize_client(target["hwnd"], 400, 300)
        out["resized_client"] = tuple(int(v) for v in resized["client"][2:])
        out["resized_shape"] = tuple(int(v) for v in cap.grab().shape[:2])

        # 带边框窗口：输入的是内容区，窗口矩形应比客户区大（标题栏/边框被正确扣除）
        bordered = _win32_test_window(
            "YSD selftest bordered", 420, 180, 360, 260, bg, fg, style=0x10CF0000)
        try:
            if bordered["hwnd"]:
                info = resize_client(bordered["hwnd"], 360, 280)
                out["bordered_client"] = tuple(int(v) for v in info["client"][2:])
                out["bordered_nonclient"] = tuple(int(v) for v in info["non_client"])
        finally:
            bordered["close"]()
    except Exception:
        out["error"] = traceback.format_exc(limit=4)
    finally:
        for item in (occluder, target):
            try:
                item["close"]()
            except Exception:
                pass
        _pump(app, 0.3)


def run() -> int:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    _write(f"\n===== selftest {time.strftime('%Y-%m-%d %H:%M:%S')} =====")
    _write(f"[i] frozen={getattr(sys, 'frozen', False)} exe={sys.executable}")
    _watchdog(180.0)

    from PySide6.QtWidgets import QApplication

    from .detector import YoloDetector, default_model_candidates
    from .main_window import DEFAULT_CONF, DEFAULT_IOU, MainWindow
    from .paths import app_dir, resource

    app = QApplication([])
    t_ui = time.perf_counter()

    # 自检会真实走一次框选，从而把伪造的 200×200 区域写进 zones.json；
    # 这里先备份真文件，进程退出时（含异常）原样恢复，避免覆盖用户已存的区域记录。
    import atexit

    zones_path = os.path.join(app_dir(), "zones.json")
    try:
        with open(zones_path, "rb") as fh:
            _zones_raw = fh.read()
    except OSError:
        _zones_raw = None

    def _restore_zones() -> None:
        try:
            if _zones_raw is None:
                if os.path.exists(zones_path):
                    os.remove(zones_path)
            else:
                with open(zones_path, "wb") as fh:
                    fh.write(_zones_raw)
        except OSError:
            pass

    atexit.register(_restore_zones)

    # 框选流程还会把抓取源写回 capture_config.json，同样备份/恢复，
    # 不能让自检把用户选好的「窗口抓取」配置改回屏幕模式。
    from .window_capture import capture_config_path

    capture_path = capture_config_path()
    try:
        with open(capture_path, "rb") as fh:
            _capture_raw = fh.read()
    except OSError:
        _capture_raw = None

    def _restore_capture() -> None:
        try:
            if _capture_raw is None:
                if os.path.exists(capture_path):
                    os.remove(capture_path)
            else:
                with open(capture_path, "wb") as fh:
                    fh.write(_capture_raw)
        except OSError:
            pass

    atexit.register(_restore_capture)

    # 滚轮回归测试会触发数值框 valueChanged → 落盘 key_config.json，
    # 同样先备份真文件、退出时恢复。
    from .key_config import key_config_path

    key_path = key_config_path()
    try:
        with open(key_path, "rb") as fh:
            _key_raw = fh.read()
    except OSError:
        _key_raw = None

    def _restore_key_config() -> None:
        try:
            if _key_raw is None:
                if os.path.exists(key_path):
                    os.remove(key_path)
            else:
                with open(key_path, "wb") as fh:
                    fh.write(_key_raw)
        except OSError:
            pass

    atexit.register(_restore_key_config)

    # 巡图图层的位置文件同样备份/恢复（自检会真实走一次保存）
    overlay_path = os.path.join(app_dir(), "overlay_state.json")
    try:
        with open(overlay_path, "rb") as fh:
            _overlay_raw = fh.read()
    except OSError:
        _overlay_raw = None

    def _restore_overlay_state() -> None:
        try:
            if _overlay_raw is None:
                if os.path.exists(overlay_path):
                    os.remove(overlay_path)
            else:
                with open(overlay_path, "wb") as fh:
                    fh.write(_overlay_raw)
        except OSError:
            pass

    atexit.register(_restore_overlay_state)

    # 小地图状态也备份/恢复：自检会真实发布一帧
    mm_path = os.path.join(app_dir(), "minimap_state.json")
    try:
        with open(mm_path, "rb") as fh:
            _mm_raw = fh.read()
    except OSError:
        _mm_raw = None

    def _restore_minimap_state() -> None:
        try:
            if _mm_raw is None:
                if os.path.exists(mm_path):
                    os.remove(mm_path)
            else:
                with open(mm_path, "wb") as fh:
                    fh.write(_mm_raw)
        except OSError:
            pass

    atexit.register(_restore_minimap_state)

    win = MainWindow()
    win.show()
    _pump(app, 0.4)
    _check("界面创建并显示", win.isVisible(), f"{int((time.perf_counter() - T0) * 1000)} ms")
    _check("界面已移除刷新频率/置信度/IoU 三个输入项",
          not any(hasattr(win, n) for n in ("fps_spin", "conf_spin", "iou_spin")))
    _check("小地图子区域绘制按钮仍可见",
          hasattr(win, "btn_zone_me") and win.btn_zone_me.isVisible())
    _check("攻击键 / 四向范围 / 4 个定时槽位（含间隔）配置项已就位",
          all(hasattr(win, n) for n in
              ("attack_key_edit", "range_spins",
               "timed_enabled", "timed_key_edit", "timed_hold", "timed_interval"))
          and len(win.range_spins) == 4 and len(win.timed_hold) == 4
          and len(win.timed_interval) == 4)
    _check("跳跃键 / 瞬移键 / 模式切换 / 容错半径 / 平台中心点选已就位",
          all(hasattr(win, n) for n in
              ("jump_key_edit", "teleport_key_edit", "mode_combo",
               "tolerance_spin", "btn_pick_center", "btn_zoom_pick",
               "center_label")))
    _check("图片模式已移除（控件与加载入口均不存在）",
          not any(hasattr(win, n) for n in
                  ("btn_open_image", "image_label", "image_path")))
    _check("realme / monster / jz 输入框已移除，默认值仍从配置生效",
          not any(hasattr(win, n) for n in
                  ("realme_edit", "monster_edit", "jz_edit"))
          and win.realme_class == "realme"
          and win.monster_prefix == "monster"
          and win.jz_prefix == "jz")
    _check("定时槽位的间隔时间可编辑并会写回配置",
          len(win.timed_interval) == 4
          and abs(win.timed_interval[0].value()
                  - float(win.key_config["timed_keys"][0]["interval"])) < 1e-6
          and float(win._collect_key_config()["timed_keys"][0]["interval"])
          == float(win.timed_interval[0].value()))
    old_names = win.detect_worker._detector.names
    try:
        win.detect_worker._detector.names = {
            0: "monster", 1: "monster1", 2: "monster2", 3: "realme",
            4: "jz", 5: "jz10"}
        outer_classes = win._outer_classes()
        outer_ids = win.detect_worker._class_ids(outer_classes)
    finally:
        win.detect_worker._detector.names = old_names
    _check("monster* / jz* 展开为模型里对应前缀的全部类别",
          outer_classes[0].endswith("*") and outer_classes[1].endswith("*")
          and sorted(outer_ids) == [0, 1, 2, 3, 4, 5] and len(outer_ids) == 6,
          f"classes={outer_classes} ids={outer_ids}")
    device_ok = (hasattr(win, "infer_device") and win.infer_device.count() >= 3
                 and win.infer_device.findData("cpu") >= 0
                 and win.infer_device.findData("0") >= 0)
    win.infer_device.setCurrentIndex(win.infer_device.findData("0"))
    gpu_ok = win.detect_worker._device == "0"
    win.infer_device.setCurrentIndex(win.infer_device.findData("auto"))
    auto_ok = win.detect_worker._device is None
    win.infer_device.setCurrentIndex(win.infer_device.findData("cpu"))
    cpu_ok = win.detect_worker._device == "cpu"
    _check("推理设备可选 CPU / GPU / 自动并下发到识别线程",
          device_ok and gpu_ok and auto_ok and cpu_ok,
          f"gpu={gpu_ok} auto={auto_ok} cpu={cpu_ok}")

    # 滚轮不再改值：数值框 / 下拉框收到滚轮后取值不变（含新建控件）
    from PySide6.QtCore import QPoint, QPointF, Qt
    from PySide6.QtGui import QWheelEvent
    from PySide6.QtWidgets import QSpinBox

    def _wheel(widget) -> None:
        pos = QPointF(5, 5)
        event = QWheelEvent(pos, pos, QPoint(0, 0), QPoint(0, 120),
                            Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)
        QApplication.sendEvent(widget, event)

    spin_before = win.tolerance_spin.value()
    _wheel(win.tolerance_spin)
    combo_before = win.infer_device.currentIndex()
    _wheel(win.infer_device)
    fresh = QSpinBox()
    fresh.setRange(0, 100)
    fresh.setValue(37)
    _wheel(fresh)
    wheel_ok = (win.tolerance_spin.value() == spin_before
                and win.infer_device.currentIndex() == combo_before
                and fresh.value() == 37)
    _check("滚轮不再改数值框 / 下拉框取值（含动态新建控件）", wheel_ok,
          f"spin={spin_before}->{win.tolerance_spin.value()} "
          f"combo={combo_before}->{win.infer_device.currentIndex()} "
          f"fresh={fresh.value()}")
    from .key_config import DEFAULT_KEY_CONFIG, _coerce
    _check("monster 前缀配置：默认值与旧字段兼容",
          _coerce(None)["monster_prefix"] == "monster"
          and _coerce({"monster_name": "mob"})["monster_prefix"] == "mob"
          and _coerce({"monster_prefix": "boss*"})["monster_prefix"] == "boss")
    _check("jz 前缀配置：默认值与通配写法",
          _coerce(None)["jz_prefix"] == "jz"
          and _coerce({"jz_prefix": "scroll*"})["jz_prefix"] == "scroll")
    from .region_selector import fit_click_region_in
    b = (100, 100, 400, 300)
    r1 = fit_click_region_in(b, 700, 700, (1366, 768), relative=True)
    r2 = fit_click_region_in(b, 350, 250, (120, 80), relative=True)
    _check("窗口内选区：越界夹到客户区并输出局部坐标",
          r1 == (0, 0, 400, 300) and r2 == (250, 150, 120, 80),
          f"越界={r1} 内移={r2}")
    _check("跳跃/瞬移默认键为 C / G",
          str(DEFAULT_KEY_CONFIG.get("jump_key")).lower() == "c"
          and str(DEFAULT_KEY_CONFIG.get("teleport_key")).lower() == "g",
          f"jump={DEFAULT_KEY_CONFIG.get('jump_key')} "
          f"teleport={DEFAULT_KEY_CONFIG.get('teleport_key')}")
    _check("抓取源（屏幕区域 / 窗口）配置项已就位",
          all(hasattr(win, n) for n in
              ("capture_mode_combo", "window_title_edit", "window_hwnd_edit",
               "btn_pick_window", "btn_apply_window")))

    # ---------------- 滚轮不误改数值 / 下拉 ---------------- #
    from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
    from PySide6.QtGui import QKeyEvent, QWheelEvent
    from PySide6.QtWidgets import QScrollArea

    win.resize(1100, 560)          # 保证右侧面板出现纵向滚动条
    _pump(app, 0.3)
    scroll = win.findChild(QScrollArea)
    bar = scroll.verticalScrollBar() if scroll else None
    spin = win.range_spins["up"]
    combo = win.capture_mode_combo
    spin_before, combo_before = spin.value(), combo.currentIndex()
    bar_before = bar.value() if bar else 0

    def _wheel_over(widget) -> None:
        pos = QPointF(widget.rect().center())
        QApplication.sendEvent(widget, QWheelEvent(
            pos, pos, QPoint(0, 0), QPoint(0, -120),
            Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False))

    _wheel_over(spin)
    _wheel_over(combo)
    _pump(app, 0.2)
    _check("滚轮不改变数值框 / 下拉框取值",
          spin.value() == spin_before and combo.currentIndex() == combo_before,
          f"数值 {spin_before}->{spin.value()}，"
          f"下拉 {combo_before}->{combo.currentIndex()}")
    _check("滚轮划过数值框时页面照常滚动",
          bar is not None and bar.value() != bar_before,
          f"滚动条 {bar_before}->{None if bar is None else bar.value()}")
    # 键盘输入与上下箭头（点击）不受影响
    spin.setFocus()
    spin.lineEdit().selectAll()      # 先全选，避免数字追加导致“看似没变”
    QApplication.sendEvent(spin, QKeyEvent(
        QEvent.KeyPress, Qt.Key_7, Qt.NoModifier, "7"))
    QApplication.sendEvent(spin, QKeyEvent(
        QEvent.KeyRelease, Qt.Key_7, Qt.NoModifier, "7"))
    app.processEvents()
    typed = spin.value()
    spin.stepUp()
    _check("数值框键盘输入与点击调节仍可用",
          typed != spin_before and spin.value() == typed + 5,
          f"键入后={typed}（原 {spin_before}），stepUp 后={spin.value()}")
    win.resize(1280, 820)
    _pump(app, 0.2)

    # ---------------- 资源与默认模型 ---------------- #
    _write(f"[i] 程序目录={app_dir()}")
    _write(f"[i] 资源目录={resource('.')}")
    candidates = default_model_candidates()
    _check("找到默认模型候选", bool(candidates),
          "; ".join(os.path.basename(p) for p in candidates[:4]))
    if candidates:
        _write(f"[i] 默认模型={candidates[0]}")

    if not win.model_path:
        win._preselect_model()
    _check("默认模型按钮路径已填入", bool(win.model_path) and os.path.isfile(win.model_path),
          str(win.model_path))

    # 真实加载 + 一次推理（直接走检测器，避免任何弹窗把自检卡住）
    import numpy as np

    detector = YoloDetector()
    load_error = ""
    try:
        detector.load(win.model_path)
        frame = np.full((320, 320, 3), 96, dtype=np.uint8)
        detections, speed = detector.predict(frame, conf=DEFAULT_CONF,
                                            iou=DEFAULT_IOU)
    except Exception:
        load_error = traceback.format_exc(limit=3)
        detections, speed = [], {}
    _check("默认模型加载并推理", not load_error,
          load_error.strip().splitlines()[-1] if load_error else
          f"检出 {len(detections)} 个目标，耗时 {speed}")
    if load_error:
        _write(load_error)

    # ---------------- 框选 + 抓屏 ---------------- #
    win.auto_check.setChecked(False)
    region_out: dict = {}
    _region_test(app, win, region_out)
    win.capture_timer.stop()
    expected = (100, 100, 200, 200)
    _check("框选遮罩可绘制", region_out.get("painted") is True,
          str(region_out.get("error", "")))
    _check("框选返回正确区域", win.region == expected,
          f"region={win.region} 期望={expected}")
    _check("按框选区域抓到画面", win.frame is not None and win.frame.shape[:2] == (200, 200),
          f"{None if win.frame is None else win.frame.shape}")

    # ---------------- 巡图叠加层：叠加 / 拖动 / 持久化 ---------------- #
    from PySide6.QtCore import QEvent as _QEvent, QPoint, QPointF, Qt
    from PySide6.QtGui import QColor, QImage, QMouseEvent

    ov_img = QImage(40, 30, QImage.Format_ARGB32)
    ov_img.fill(QColor(255, 60, 60, 128))       # 半透明红：验证透明通道可显示
    win.display.set_overlay(ov_img, (10, 20))
    _check("巡图图层：可叠加显示并定位",
          win.display.has_overlay()
          and win.display.overlay_position() == QPoint(10, 20),
          f"尺寸={ov_img.width()}×{ov_img.height()} "
          f"位置={win.display.overlay_position().x()},"
          f"{win.display.overlay_position().y()}")

    # 在预览里从图像 (30,35) 拖到 (50,55) → 图层左上角应变成 (30,40)
    target = win.display.image_display_rect()
    scale = target.width() / 200.0
    start_w = QPointF(target.x() + 30 * scale, target.y() + 35 * scale)
    end_w = QPointF(target.x() + 50 * scale, target.y() + 55 * scale)
    for etype, pos in ((_QEvent.MouseButtonPress, start_w),
                       (_QEvent.MouseMove, end_w),
                       (_QEvent.MouseButtonRelease, end_w)):
        QApplication.sendEvent(win.display, QMouseEvent(
            etype, pos, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
    app.processEvents()
    dragged = win.display.overlay_position()
    _check("巡图图层：可在预览里拖动位置（限制在画面内）",
          (dragged.x(), dragged.y()) == (30, 40),
          f"拖动后=({dragged.x()},{dragged.y()})，期望 (30,40)")

    # 位置保存 → 清空 → 恢复
    ov_dir = tempfile.mkdtemp(prefix="ysd_overlay_")
    ov_file = os.path.join(ov_dir, "layer.png")
    ov_img.save(ov_file, "PNG")
    win.overlay_path = ov_file
    win.overlay_image = ov_img
    win._save_overlay_state()
    win.display.clear_overlay()
    win._restore_overlay()
    restored = win.display.overlay_position()
    _check("巡图图层：位置已保存并在下次启动恢复",
          win.display.has_overlay()
          and (restored.x(), restored.y()) == (30, 40),
          f"恢复位置=({restored.x()},{restored.y()})")
    win.display.clear_overlay()
    win.overlay_path = ""
    win.overlay_image = None

    # ---------------- 小地图纯 CV：三类标记 / 状态发布 / 平台中心点选 ---------------- #
    from .minimap import MinimapTracker
    from .minimap import detect as minimap_detect
    from .minimap_state import MinimapAPI

    mm_img = np.full((130, 130, 3), 40, dtype=np.uint8)
    for dy, (a, b) in enumerate([(2, 3), (1, 4), (0, 5), (0, 5), (1, 4), (2, 3)]):
        mm_img[10 + dy, 10 + a:10 + b + 1] = (255, 255, 0)
    mm_img[12:14, 12:14] = (255, 255, 136)          # 菱形中心白心
    mm_img[12:14, 12:14] = (255, 255, 136)        # 菱形白心
    for cy, col in ((12, (255, 0, 0)), (12, (255, 170, 0))):
        cx = 30 if col[0] == 255 and col[1] == 0 else 50
        for dy, a, b in [(-2, 1, 3), (-1, 0, 4), (0, 0, 4), (1, 0, 4), (2, 1, 3)]:
            mm_img[cy + dy, cx + a:cx + b + 1] = col
    mm_img[5:8, 5:8] = 0                           # 黄色小加号（应被面积排除）
    mm_img[6, 5:8] = (255, 204, 0)
    mm_img[5:8, 6] = (255, 204, 0)
    mm_res = minimap_detect(mm_img, (0, 0, 130, 130))
    kinds = sorted(m["kind"] for m in mm_res.get("markers", []))
    _check("小地图纯 CV 区分黄菱形/红圆/橙圆（黄色加号被排除）",
          kinds == ["me", "other", "teammate"],
          f"检出={kinds} 错误={mm_res.get('errors')}")

    # 黄菱形加固：白心确认 + 连续 3 帧丢帧才失效
    no_white = mm_img.copy()
    no_white[12:14, 12:14] = (255, 255, 0)
    no_white_me = [m for m in minimap_detect(no_white, (0, 0, 130, 130))["markers"]
                   if m["kind"] == "me"]
    tracker = MinimapTracker()
    hit = [m for m in tracker.detect(mm_img, (0, 0, 130, 130))["markers"]
           if m["kind"] == "me"]
    blank = np.full_like(mm_img, 40)
    miss1 = [m for m in tracker.detect(blank, (0, 0, 130, 130))["markers"]
             if m["kind"] == "me"]
    miss2 = [m for m in tracker.detect(blank, (0, 0, 130, 130))["markers"]
             if m["kind"] == "me"]
    miss3 = [m for m in tracker.detect(blank, (0, 0, 130, 130))["markers"]
             if m["kind"] == "me"]
    _check("黄菱形白心确认 + 连续 3 帧未命中才判失效",
          not no_white_me and bool(hit) and bool(miss1) and bool(miss2) and not miss3
          and miss1[0].get("stale") and miss1[0].get("misses") == 1
          and miss2[0].get("misses") == 2,
          f"无白心={len(no_white_me)} 命中={len(hit)} "
          f"丢1/2/3={len(miss1)}/{len(miss2)}/{len(miss3)}")

    old_region, old_frame, old_me = win.region, win.frame, win.zones.get("me")
    test_frame = np.full((200, 200, 3), 40, dtype=np.uint8)
    test_frame[20:150, 20:150] = mm_img
    win.region = (0, 0, 200, 200)
    win.zones["me"] = (20, 20, 130, 130)
    win.frame = test_frame
    win._publish_minimap(test_frame)
    snap = MinimapAPI().latest(2000)
    _check("小地图状态（黄/红/橙 + 区域）已发布给脚本",
          snap is not None and snap.me is not None
          and len(snap.others) == 1 and len(snap.teammates) == 1,
          f"me={snap.me if snap else None}")

    marks = win.display.minimap_me()
    painted = not win.display.grab().isNull()
    _check("预览小地图：黄菱形红圈标记（图像像素，随每帧更新）",
          painted and len(marks) == 1
          and abs(marks[0]["x"] - 32.5) <= 2.0
          and abs(marks[0]["y"] - 32.5) <= 2.0,
          f"markers={marks} 可绘制={painted}")

    # 移动中的黄菱形：5 顶点 + 白心亚像素漂移 + 轻模糊也要持续检出
    import cv2

    small = np.full((130, 130, 3), 40, dtype=np.uint8)
    small_rows = [
        [0, 0, 0, 1, 0, 0],
        [0, 0, 1, 1, 1, 0],
        [0, 1, 1, 1, 1, 1],
        [1, 1, 1, 1, 1, 1],
        [0, 1, 1, 1, 1, 0],
        [0, 1, 1, 1, 1, 0],
    ]
    for dy, row in enumerate(small_rows):
        for dx, on in enumerate(row):
            if on:
                small[20 + dy, 20 + dx] = (255, 240, 40)
    small[22:24, 22:24] = (255, 255, 120)   # 白心：移动时 S 会漂到 145~216
    cold = MinimapTracker()
    cold_me = [m for m in cold.detect(small, (0, 0, 130, 130))["markers"]
               if m["kind"] == "me"]
    _check("小目标 5 顶点黄菱形：冷启动即可检出（顶点 3~6 / 白心 5×5）",
          bool(cold_me) and cold_me[0].get("vertices") == 5,
          f"me={cold_me[0] if cold_me else None}")

    def _move_frame(x, y):
        canvas = np.full((130, 130, 3), 40, dtype=np.uint8)
        m = np.float32([[1, 0, x - 20], [0, 1, y - 20]])
        moved = cv2.warpAffine(small, m, (130, 130), flags=cv2.INTER_LINEAR,
                               borderMode=cv2.BORDER_TRANSPARENT)
        mask = moved.sum(axis=2) > 0
        canvas[mask] = moved[mask]
        return cv2.GaussianBlur(canvas, (3, 3), 0.5)

    seq = MinimapTracker()
    hits = 0
    missing = 0
    for i in range(40):
        frame = _move_frame(20 + i * 1.2, 20 + i * 0.5)
        got = [m for m in seq.detect(frame, (0, 0, 130, 130))["markers"]
               if m["kind"] == "me"]
        if got and not got[0].get("stale"):
            hits += 1
        if not got:
            missing += 1
    _check("黄菱形移动 40 帧（亚像素+轻模糊）：每帧都发布 me，不丢",
          missing == 0 and hits >= 34,
          f"实体命中={hits}/40 无me帧={missing}")

    # 确认丢失（连续 3 帧）后，菱形在 ±24px 局部窗口之外重新出现：
    # 之前的实现只在 _prev 附近找，跑出窗口就再也接不回来（隔几秒丢一次）
    lost = MinimapTracker()
    lost.detect(small, (0, 0, 130, 130))
    for _ in range(3):
        lost.detect(blank, (0, 0, 130, 130))
    far_res = lost.detect(_move_frame(95, 100), (0, 0, 130, 130))
    far_me = [m for m in far_res["markers"] if m["kind"] == "me"]
    _check("黄菱形丢失 3 帧后在远处重现：全局放宽补搜能接回",
          bool(far_me) and not far_me[0].get("stale"),
          f"me={far_me[0] if far_me else None} prev={lost._prev}")

    # 丢失诊断：取证要能指出具体是哪条判据没过（这里构造无白心的菱形）
    no_white_diag = MinimapTracker().detect(
        no_white, (0, 0, 130, 130)).get("diag") or {}
    no_white_best = no_white_diag.get("best") or {}
    _check("黄菱形丢失诊断：能指出未通过的判据（无白心）",
          "无白心" in (no_white_best.get("fails") or []),
          f"best={no_white_best}")

    # 正常判据不过（aspect 1.6）时，冷启动全局放宽补搜要能接住并写入记忆
    wide = np.full((130, 130, 3), 40, dtype=np.uint8)
    wide_rows = [
        [0, 0, 1, 1, 1, 1, 1, 0, 0],
        [0, 1, 1, 1, 1, 1, 1, 1, 0],
        [1, 1, 1, 1, 1, 1, 1, 1, 1],
        [0, 1, 1, 1, 1, 1, 1, 1, 0],
        [0, 0, 1, 1, 1, 1, 1, 0, 0],
    ]
    for dy, row in enumerate(wide_rows):
        for dx, on in enumerate(row):
            if on:
                wide[30 + dy, 30 + dx] = (255, 240, 40)
    wide[31:34, 33:34] = (255, 255, 120)
    cold_wide = MinimapTracker()
    wide_me = [m for m in cold_wide.detect(wide, (0, 0, 130, 130))["markers"]
               if m["kind"] == "me"]
    _check("冷启动全局放宽补搜：正常判据不过也能捕获并写入记忆",
          bool(wide_me) and bool(wide_me[0].get("relaxed"))
          and cold_wide._prev is not None,
          f"me={wide_me[0] if wide_me else None} prev={cold_wide._prev}")

    win.platform_center = {}
    win.btn_pick_center.setChecked(True)
    win.display.set_frame(test_frame)
    target = win.display.image_display_rect()
    scale = target.width() / 200.0
    click = QPointF(target.x() + 85 * scale, target.y() + 85 * scale)
    QApplication.sendEvent(win.display, QMouseEvent(
        _QEvent.MouseButtonPress, click, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
    app.processEvents()
    center = dict(win.platform_center or {})
    _check("在预览里点选平台中心并保存为小地图局部坐标",
          center.get("x") is not None
          and abs(float(center["x"]) - 65.0) <= 2.0
          and abs(float(center["y"]) - 65.0) <= 2.0,
          f"center={center}")

    # 放大选点：4× 画布上的点击要准确换算回小地图局部坐标
    win.platform_center = {}
    win._open_zoom_picker()
    app.processEvents()
    dlg = win._zoom_dialog
    if dlg is None:
        _check("放大视图点击换算回小地图局部坐标", False, "对话框未创建")
    else:
        dlg.zoom_spin.setValue(4)
        app.processEvents()
        canvas = dlg.canvas
        origin = canvas.image_origin()
        zoom = canvas.zoom_value()
        pos = QPointF(origin.x() + 40.0 * zoom, origin.y() + 90.0 * zoom)
        QApplication.sendEvent(canvas, QMouseEvent(
            _QEvent.MouseButtonPress, pos, Qt.LeftButton, Qt.LeftButton,
            Qt.NoModifier))
        app.processEvents()
        zoom_center = dict(win.platform_center or {})
        _check("放大视图点击换算回小地图局部坐标",
              zoom_center.get("x") is not None
              and abs(float(zoom_center["x"]) - 40.0) <= 1.5
              and abs(float(zoom_center["y"]) - 90.0) <= 1.5,
              f"zoom={zoom} center={zoom_center}")
        dlg.close()
    win.display.set_platform_marker(None)
    win.zones["me"] = old_me
    win.region, win.frame = old_region, old_frame
    if old_frame is not None:
        win.display.set_frame(old_frame)
    win.platform_center = {}
    win.display.clear_overlay()

    # ---------------- 界面识别链路（屏幕帧） ---------------- #
    tmp_dir = tempfile.mkdtemp(prefix="ysd_selftest_")
    if not load_error:
        _check("界面识别：已有可识别的屏幕帧", win.frame is not None,
              f"{None if win.frame is None else win.frame.shape}")
        win._detect_now()
        loaded = _wait(app, lambda: "已加载" in win.model_status.text(), 120.0)
        finished = _wait(app, lambda: not win._busy, 60.0)
        _check("界面识别完成（模型经工作线程加载）", loaded and finished,
              win.model_status.text().strip())
    else:
        # 模型都加载不了就不要再点识别：工作线程失败会弹模态框，把自检卡死
        _write("[i] 模型加载失败，跳过界面识别，继续验证脚本子进程")

    # ---------------- 按窗口抓取：遮挡后不是黑图 ---------------- #
    occlusion_out: dict = {}
    _occlusion_test(app, occlusion_out)
    center = occlusion_out.get("center") or (0, 0, 0)
    corner = occlusion_out.get("corner") or (0, 0, 0)
    crop = occlusion_out.get("crop") or (0, 0, 0)
    _check("窗口抓取：遮挡后仍能拿到画面（非黑图）",
          not occlusion_out.get("error") and occlusion_out.get("mean", 0) > 10,
          occlusion_out.get("error") or
          f"mean={occlusion_out.get('mean', 0):.1f} "
          f"后端={occlusion_out.get('backend')} "
          f"尺寸={occlusion_out.get('shape')} 客户区={occlusion_out.get('rect')}")
    _check("窗口抓取：画面内容与窗口绘制一致（黄块 + 白块）",
          center[0] > 180 and center[1] > 150 and center[2] < 100
          and all(v > 200 for v in corner),
          f"center={center} corner={corner}")
    _check("窗口抓取：屏幕坐标 → 客户区裁剪换算正确",
          all(v > 200 for v in crop),
          f"crop={crop}（应取到客户区 (12,12) 起 10×10 的白块）")
    _check("窗口抓取：可按标题定位窗口",
          occlusion_out.get("found") is True, "")
    _check("窗口抓取：可按内容区像素调整目标窗口尺寸",
          occlusion_out.get("resized_client") == (400, 300)
          and occlusion_out.get("resized_shape") == (300, 400),
          f"调整后客户区={occlusion_out.get('resized_client')} "
          f"抓图={occlusion_out.get('resized_shape')}")
    _check("窗口尺寸：输入内容区尺寸时正确扣除边框/标题栏",
          occlusion_out.get("bordered_client") == (360, 280)
          and sum(occlusion_out.get("bordered_nonclient") or (0, 0)) > 0,
          f"客户区={occlusion_out.get('bordered_client')} "
          f"非客户区={occlusion_out.get('bordered_nonclient')}")

    # ---------------- 脚本子进程：运行 → 日志 → 停止 ---------------- #
    script_path = os.path.join(tmp_dir, "selftest_script.py")
    with open(script_path, "w", encoding="utf-8") as fh:
        fh.write(
            "for i in range(600):\n"
            "    log(f'selftest tick {i}')\n"
            "    sleep(0.05)\n"
        )
    win._set_script(script_path)
    win.risk_check.setChecked(True)
    _check("脚本按钮可用", win.btn_run.isEnabled())
    t_start = time.perf_counter()
    win.btn_run.click()
    started = _wait(app, lambda: win.script_runner.running, 20.0)
    child_pid = win.script_runner.pid
    _check("脚本子进程已拉起", started,
          f"pid={child_pid} {int((time.perf_counter() - t_start) * 1000)} ms")
    saw_tick = _wait(app, lambda: "selftest tick" in win.log_view.toPlainText(), 90.0)
    text = win.log_view.toPlainText()
    _check("收到子进程输出", saw_tick,
          next((ln for ln in text.splitlines() if "selftest tick" in ln), ""))

    t_stop = time.perf_counter()
    win.btn_stop.click()
    # running 先变 false、日志后到，等日志文案一起满足，避免竞态误判
    stopped = _wait(
        app,
        lambda: (not win.script_runner.running
                 and "已停止（进程已强制终止）" in win.log_view.toPlainText()),
        15.0)
    stop_ms = int((time.perf_counter() - t_stop) * 1000)
    _check("脚本已停止", stopped, f"{stop_ms} ms")

    def _pid_alive(pid: int) -> bool:
        if not pid:
            return False
        try:
            raw = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True, timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ).stdout
            # tasklist 在中文系统输出 GBK（ANSI），不能用默认 UTF-8 解码
            text = raw.decode("mbcs", "replace")
            return f'"{pid}"' in text
        except Exception:
            return True

    gone = _wait(app, lambda: not _pid_alive(child_pid), 15.0, step=0.25)
    _check("脚本子进程已退出且无残留", gone,
          f"pid={child_pid} 仍在运行" if not gone else f"pid={child_pid}")

    # ---------------- 收尾 ---------------- #
    _pump(app, 0.2)
    win.close()
    _pump(app, 0.2)
    total = time.perf_counter() - T0
    _write(f"[i] 界面就绪 {int((t_ui - T0) * 1000)} ms，总计 {total:.1f}s")
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    _write(f"===== {passed}/{len(RESULTS)} PASS =====")
    return 0 if passed == len(RESULTS) else 1
