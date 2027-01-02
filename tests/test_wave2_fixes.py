#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Wave 2 关键修复离线回归测试（纯 Python 3 标准库，无需 Windows/硬件/GUI）。

覆盖范围：
1. SHM IPC / minimap_state / live_results：写端 close 置 seq=0、读端奇数 seq 重试、
   SHM 瞬态 None 不被旧磁盘降级、跨重启负单调时间差回退墙钟、非 dict JSON 校验。
2. vitals / main_window_script：O/o→0 与反斜杠分隔 OCR 解析、VitalWorker 线程安全提交、
   _on_vital_ocr_updated 丢弃过期 seq 回调。
3. minimap / detector：_doc_score 黄色核心交集与 TM_CCOEFF_NORMED + 像素校验、
   多 GPU 流同步 / CUDA Graph device 上下文 / warmup 去重检查。
4. window_capture / background_input：_coerce_config 深拷贝防污染、缺失修饰键/系统键 VK、
   死窗口 key_up/mouse_up 清理与 set_target 恢复。
5. main_window_capture：_zone_origin_screen 防 camera/lkvm 双重偏移、_apply_fullscreen_region
   窗口全图传客户区局部坐标 (0,0,bw,bh)、_ensure_screen_capturer 懒初始化、
   _um_shapes_active 拒绝跨重启未来 ts。
6. fullmap_patrol_fsm / fullmap_state：AsyncMotionRunner 取消竞态与 BaseException 透传、
   BotStateMachine 战斗优先于拾取与 LOOTING 持续态。
7. fullmap_motion / fullmap_locator：stop 单键隔离、walk_to_x 异常松键、down_jump/_run_jump_with_fallback/
   _finish_attached_rope/jump_grab 取消保护、_tap_dir/_top_exit finally 松键、
   _fine_x 与 ShadowLocator 多线程并发安全。
8. demo_follow_me_vision / demo_follow_me_config：jc_result_esc_delay_s=0 立即解除测谎抑制、
   _FullmapKbDriver._turn 释放旧键失败阻断新键按下、_release_inputs 同步 _TimedKeys 且不无条件刷跳键。

运行方式：
    python3 tests/test_wave2_fixes.py
"""

from __future__ import annotations

import ctypes
import json
import os
import struct
import sys
import tempfile
import threading
import time
import types
import zlib

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
EX_DIR = os.path.join(ROOT, "examples")
for p in (ROOT, EX_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)


def _install_win32_and_qt_stubs() -> None:
    """为 Linux 无头环境注入最小 Win32 / PySide6 / 可选依赖桩。"""
    if not hasattr(ctypes, "windll"):
        class _DummyFunc:
            def __call__(self, *args, **kwargs):
                return 0

        class _DummyDll:
            def __getattr__(self, name):
                fn = _DummyFunc()
                setattr(self, name, fn)
                return fn

        class _DummyLoader:
            def __init__(self):
                self.user32 = _DummyDll()
                self.kernel32 = _DummyDll()
                self.gdi32 = _DummyDll()

            def __call__(self, name, **kwargs):
                return _DummyDll()

        ctypes.WinDLL = _DummyLoader()  # type: ignore[attr-defined]
        ctypes.windll = _DummyLoader()  # type: ignore[attr-defined]
    if not hasattr(ctypes, "WINFUNCTYPE"):
        ctypes.WINFUNCTYPE = ctypes.CFUNCTYPE  # type: ignore[attr-defined]
    if not hasattr(ctypes, "get_last_error"):
        ctypes.get_last_error = lambda: 0  # type: ignore[attr-defined]
    try:
        import ctypes.wintypes as _wt
    except Exception:
        _wt = types.ModuleType("ctypes.wintypes")
        ctypes.wintypes = _wt  # type: ignore[attr-defined]
        sys.modules["ctypes.wintypes"] = _wt
    for _n in ("BOOL", "DWORD", "HWND", "LPARAM", "LRESULT", "POINT", "RECT",
               "UINT", "WPARAM", "WORD", "LONG", "HANDLE", "HHOOK", "HINSTANCE",
               "LPCWSTR", "LPWSTR", "MSG", "BYTE", "SHORT", "INT", "HMODULE",
               "LPVOID", "LPCVOID", "HDC", "HBITMAP", "HGDIOBJ"):
        if not hasattr(_wt, _n):
            if _n == "POINT":
                class _Pt(ctypes.Structure):
                    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
                setattr(_wt, _n, _Pt)
            elif _n == "RECT":
                class _Rect(ctypes.Structure):
                    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]
                setattr(_wt, _n, _Rect)
            else:
                setattr(_wt, _n, ctypes.c_void_p)
    if not hasattr(_wt, "ULONG_PTR"):
        _wt.ULONG_PTR = ctypes.c_size_t  # type: ignore[attr-defined]

    if "PySide6" not in sys.modules:
        try:
            import PySide6  # noqa: F401
        except ImportError:
            ps6 = types.ModuleType("PySide6")
            qtc = types.ModuleType("PySide6.QtCore")
            qtw = types.ModuleType("PySide6.QtWidgets")
            qtg = types.ModuleType("PySide6.QtGui")

            class _BoundSig:
                def __init__(self):
                    self._cbs = []

                def emit(self, *args, **kwargs):
                    for cb in list(self._cbs):
                        cb(*args, **kwargs)

                def connect(self, cb):
                    self._cbs.append(cb)

            class _Sig:
                def __init__(self, *args, **kwargs):
                    self._attr = None

                def __set_name__(self, owner, name):
                    self._attr = f"__sig_{name}"

                def __get__(self, obj, objtype=None):
                    if obj is None:
                        return self
                    attr = self._attr or "__sig_anon"
                    bound = obj.__dict__.get(attr)
                    if bound is None:
                        bound = _BoundSig()
                        obj.__dict__[attr] = bound
                    return bound

            class _QObj:
                def __init__(self, *args, **kwargs):
                    pass

                def __getattr__(self, name):
                    return lambda *a, **kw: None

            class _StubMod(types.ModuleType):
                def __getattr__(self, name):
                    if name.startswith("__"):
                        raise AttributeError(name)
                    cls = type(name, (_QObj,), {})
                    setattr(self, name, cls)
                    return cls

            qtc = _StubMod("PySide6.QtCore")
            qtw = _StubMod("PySide6.QtWidgets")
            qtg = _StubMod("PySide6.QtGui")
            qtc.QObject = _QObj  # type: ignore[attr-defined]
            qtc.Signal = _Sig  # type: ignore[attr-defined]
            qtc.Qt = types.SimpleNamespace(
                ItemIsUserCheckable=1, Checked=2, Unchecked=0,
                AlignCenter=0, KeepAspectRatio=1, SmoothTransformation=1,
            )  # type: ignore[attr-defined]
            qtw.QMessageBox = types.SimpleNamespace(information=lambda *a, **kw: None)  # type: ignore[attr-defined]
            sys.modules["PySide6"] = ps6
            sys.modules["PySide6.QtCore"] = qtc
            sys.modules["PySide6.QtWidgets"] = qtw
            sys.modules["PySide6.QtGui"] = qtg

    for _opt in ("numpy", "cv2", "mss", "PIL", "PIL.Image", "app.ugp1"):
        if _opt not in sys.modules:
            try:
                __import__(_opt)
            except (ImportError, RuntimeError, OSError):
                _m = types.ModuleType(_opt)
                if _opt == "numpy":
                    _m.ndarray = object  # type: ignore[attr-defined]
                    _m.uint8 = int  # type: ignore[attr-defined]
                    _m.float32 = float  # type: ignore[attr-defined]
                    _m.ones = lambda *a, **kw: None  # type: ignore[attr-defined]
                elif _opt == "cv2":
                    _m.TM_CCOEFF_NORMED = 5  # type: ignore[attr-defined]
                elif _opt == "app.ugp1":
                    _m.AuthError = type("AuthError", (Exception,), {})  # type: ignore[attr-defined]
                    _m.SecureIpcError = type("SecureIpcError", (Exception,), {})  # type: ignore[attr-defined]
                    _m.SecureIpcClient = object  # type: ignore[attr-defined]
                    _m.MSG_ENCRYPTED_DATA = 1  # type: ignore[attr-defined]
                    _m.MSG_HEARTBEAT = 2  # type: ignore[attr-defined]
                sys.modules[_opt] = _m


def _test_shm_ipc_and_state_freshness() -> None:
    """1. SHM close 失效 + 奇数 seq 重试 + minimap_state/live_results 新鲜度防降级。"""
    import app.shm_ipc as shm_ipc
    import app.minimap_state as minimap_state
    import app.live_results as live_results

    if shm_ipc.shm_available():
        name = f"ysd_w2_t_{os.getpid()}_{int(time.time() * 1000) % 100000}"
        writer = shm_ipc.ShmChannelWriter(name, size=8192)
        reader = shm_ipc.ShmChannelReader(name, retry_interval_s=0.05)
        shm_ipc._WRITERS[name] = writer
        try:
            assert writer.write_json({"seq": 10, "ok": True}) is True
            got = reader.read_json()
            assert got is not None and got[1]["seq"] == 10, got

            # 模拟奇数 seq（写进行中）短暂持续 1.5ms，读端应在 10 次重试内等到偶数提交
            buf = writer._shm.buf
            struct.pack_into("<I", buf, 4, 3)  # odd seq

            def _commit_later():
                time.sleep(0.0015)
                raw = json.dumps({"seq": 11, "ok": True}).encode("utf-8")
                crc = zlib.crc32(raw) & 0xFFFFFFFF
                buf[16:16 + len(raw)] = raw
                struct.pack_into("<4s", buf, 0, b"YSD1")
                struct.pack_into("<II", buf, 8, len(raw), crc)
                struct.pack_into("<I", buf, 4, 4)  # even seq

            t = threading.Thread(target=_commit_later, daemon=True)
            t.start()
            got2 = reader.read_json(last_seq=got[0])
            t.join(timeout=1.0)
            assert got2 is not None and got2[1]["seq"] == 11, f"expected retry hit seq=11, got {got2}"

            # 写端 close() 前将 seq 置 0，读端即便仍持句柄也立即读不到陈旧数据
            writer.close(unlink=True)
            assert reader.read_json() is None, "closed writer must invalidate seq=0 for existing reader"
        finally:
            shm_ipc._WRITERS.pop(name, None)
            reader.close()
            writer.close(unlink=True)

    # MinimapSnapshot.age_ms：跨系统重启残留的未来 updated_mono 应回退到墙钟时间
    old_wall = time.time() - 120.0
    future_mono = time.monotonic() + 3600.0
    snap_reboot = minimap_state.MinimapSnapshot({
        "seq": 5, "updated_at": old_wall, "updated_mono": future_mono,
        "source": "screen", "markers": [],
    })
    assert snap_reboot.age_ms > 60_000.0, f"reboot stale snapshot must fallback to wall clock: {snap_reboot.age_ms}"

    # MinimapAPI / LiveResults：SHM 瞬态返回 None 时，不得用更旧的磁盘 JSON 降级覆盖已缓存的新 SHM 快照
    with tempfile.TemporaryDirectory() as td:
        ms_path = os.path.join(td, "mm.json")
        with open(ms_path, "w", encoding="utf-8") as fh:
            json.dump({"seq": 5, "updated_at": time.time() - 10.0,
                       "updated_mono": time.monotonic() - 10.0, "markers": []}, fh)
        api = minimap_state.MinimapAPI(ms_path)
        fresh_raw = {
            "seq": 20, "updated_at": time.time(), "updated_mono": time.monotonic(), "markers": []
        }
        orig_read = shm_ipc.read_channel
        try:
            # 先经 SHM 正常缓存 seq=20，再模拟 SHM 瞬态撞写返回 None
            shm_ipc.read_channel = lambda *a, **kw: (40, fresh_raw)
            cur0 = api.snapshot()
            assert cur0 is not None and cur0.seq == 20
            shm_ipc.read_channel = lambda *a, **kw: None
            cur = api.snapshot()
            assert cur is not None and cur.seq == 20, f"stale disk JSON overwrote fresher SHM snap: {cur.seq if cur else None}"
        finally:
            shm_ipc.read_channel = orig_read

        lr_path = os.path.join(td, "lr.json")
        with open(lr_path, "w", encoding="utf-8") as fh:
            fh.write("[1, 2, 3]")
        lr = live_results.LiveResults(lr_path)
        lr._refresh()
        assert not lr._raw, f"non-dict JSON should be ignored, got {lr._raw}"

        # LiveResults 保留较新 SHM 快照，不被旧盘覆盖
        lr._raw = {"seq": 30, "ts": time.time(), "detections": []}
        lr._shm_seq = 60
        with open(lr_path, "w", encoding="utf-8") as fh:
            json.dump({"seq": 10, "ts": time.time() - 20.0, "detections": []}, fh)
        orig_read2 = shm_ipc.read_channel
        try:
            shm_ipc.read_channel = lambda *a, **kw: None
            lr._refresh()
            assert lr._raw.get("seq") == 30, f"LiveResults downgraded by stale disk JSON: {lr._raw}"
        finally:
            shm_ipc.read_channel = orig_read2

    print("[PASS] wave2: SHM IPC close/retry, reboot age_ms fallback & SHM freshness guards")


def _test_vitals_parse_worker_and_seq_guard() -> None:
    """2. vitals OCR 解析（O/o→0、反斜杠）、VitalWorker 线程安全与过期 seq 丢弃。"""
    _install_win32_and_qt_stubs()
    from app.vitals import parse_bar_text, VitalWorker

    r1 = parse_bar_text("4O4/444")
    assert r1 is not None and r1[0] == 404 and r1[1] == 444, r1
    r2 = parse_bar_text("444\\444")
    assert r2 is not None and r2[0] == 444 and r2[1] == 444, r2
    r3 = parse_bar_text("12o|300")
    assert r3 is not None and r3[0] == 120 and r3[1] == 300, r3
    r4 = parse_bar_text("HP [444/4O4]")
    assert r4 is not None and r4[0] == 444 and r4[1] == 404, r4

    # VitalWorker 线程安全 submit + run + shutdown
    worker = VitalWorker()
    received = []
    worker.updated.connect(lambda res: received.append(res))
    t = threading.Thread(target=worker.run, daemon=True)
    t.start()
    worker.submit({"seq": 7, "ts": 123.0, "mode": "color", "hp_crop": "dummy", "mp_crop": None})
    deadline = time.monotonic() + 1.5
    while not received and time.monotonic() < deadline:
        time.sleep(0.01)
    worker.shutdown()
    t.join(timeout=1.5)
    assert not t.is_alive(), "VitalWorker failed to exit on shutdown()"
    assert received and received[-1]["seq"] == 7, received

    # MainWindowScriptMixin._on_vital_ocr_updated 丢弃 < _vital_min_seq 的过期回调
    from app.main_window_script import MainWindowScriptMixin
    published = []
    dummy = types.SimpleNamespace(
        _vital_seq=5,
        _vital_min_seq=0,
        _vital_result=None,
        zones={"hp_bar": (0, 0, 10, 10), "mp_bar": None},
        _potion_enabled=lambda: True,
        _publish_vital_state=lambda: published.append(dict(dummy._vital_result)),
        _refresh_vital_label=lambda: None,
        _log_vital_result_changes=lambda prev, cur: None,
    )
    MainWindowScriptMixin._bump_vital_min_seq(dummy)
    assert dummy._vital_min_seq == 6, dummy._vital_min_seq
    # 过期 seq=5 被丢弃
    MainWindowScriptMixin._on_vital_ocr_updated(
        dummy, {"seq": 5, "hp": {"ok": True, "pct": 10.0}, "ts": 1.0})
    assert dummy._vital_result is None and not published, "stale vital seq must be dropped"
    # 新 seq=6 正常生效
    MainWindowScriptMixin._on_vital_ocr_updated(
        dummy, {"seq": 6, "hp": {"ok": True, "pct": 88.0}, "ts": 2.0})
    assert dummy._vital_result is not None and dummy._vital_result["hp"]["pct"] == 88.0
    assert len(published) == 1

    print("[PASS] wave2: vitals parse_bar_text (O/backslash), VitalWorker & stale seq guard")


def _test_minimap_and_detector_hardening() -> None:
    """3. app/minimap.py CoreRatio/TM_CCOEFF_NORMED+黄像素校验 与 app/detector.py 多GPU/warmup 修复。"""
    mm_src = open(os.path.join(ROOT, "app", "minimap.py"), encoding="utf-8").read()
    assert "core_sel = sel & (s_win >= ME_CORE_S_MIN)" in mm_src, "missing sel & in _doc_score CoreRatio"
    assert "cv2.TM_CCOEFF_NORMED" in mm_src, "_match_me_template must use TM_CCOEFF_NORMED"
    assert "_me_mask(cv2.cvtColor(hit_patch, cv2.COLOR_RGB2HSV))" in mm_src, (
        "_match_me_template must verify yellow pixel count in matched patch"
    )

    det_src = open(os.path.join(ROOT, "app", "detector.py"), encoding="utf-8").read()
    assert "torch.cuda.current_stream(self._fast_dev).synchronize()" in det_src, (
        "_predict_ort must synchronize self._fast_dev stream"
    )
    assert "with torch.cuda.device(self._fast_dev):" in det_src, (
        "_fast_graph.replay() must bind self._fast_dev"
    )
    assert "if fast_done and self.names:" in det_src, (
        "warmup() should skip redundant self._model.predict when fast backend is already warm"
    )
    print("[PASS] wave2: minimap CoreRatio/TM_CCOEFF_NORMED+yellow check & detector multi-GPU/warmup")


def _test_capture_config_and_background_input() -> None:
    """4. window_capture._coerce_config 深拷贝隔离 + background_input VK/死窗口恢复/锁保护。"""
    _install_win32_and_qt_stubs()
    from app.window_capture import _coerce_config, DEFAULT_CAPTURE_CONFIG
    import app.background_input as bg

    c1 = _coerce_config(None)
    c1["camera_zones"]["minimap"] = [1, 2, 3, 4]
    c2 = _coerce_config(None)
    assert c2["camera_zones"] == {}, f"DEFAULT_CAPTURE_CONFIG mutated via shallow copy: {c2}"
    assert DEFAULT_CAPTURE_CONFIG["camera_zones"] == {}

    # 补齐修饰键与系统键 VK + _EXTENDED + _ALT_VKS
    assert bg._vk_of("ctrl_l") == 0xA2
    assert bg._vk_of("ctrl_r") == 0xA3
    assert bg._vk_of("shift_l") == 0xA0
    assert bg._vk_of("shift_r") == 0xA1
    assert bg._vk_of("alt_l") == 0xA4
    assert bg._vk_of("alt_r") == 0xA5
    assert bg._vk_of("win") == 0x5B and bg._vk_of("rwin") == 0x5C
    assert bg._vk_of("print_screen") == 0x2C
    for ext_vk in (0xA3, 0xA5, 0x5B, 0x5C, 0x2C):
        assert ext_vk in bg._EXTENDED, f"missing extended flag for 0x{ext_vk:X}"
    assert {0x12, 0xA4, 0xA5}.issubset(bg._ALT_VKS)

    # 死窗口时 key_up/mouse_up 必须仍在 finally 清除 _held/_held_buttons，且 set_target 能恢复
    backend = bg.BackgroundInputBackend(hwnd=100, title="OldWin", held_file="")
    posted = []
    dead = {"flag": False}

    def _fake_post(msg, wp=0, lp=0):
        if dead["flag"]:
            raise bg.BackgroundInputError("window closed")
        posted.append((msg, wp, lp))

    backend._post = _fake_post
    backend._key_lparam = lambda vk, down: 0
    backend._cursor_client_pos = lambda: (10, 20)

    backend.key_down("alt_l")
    assert posted[-1][0] == bg.WM_SYSKEYDOWN and posted[-1][1] == 0xA4
    backend.mouse_down("left", 10, 20)
    assert "alt_l" in backend._held and "left" in backend._held_buttons

    dead["flag"] = True
    try:
        backend.key_up("alt_l")
        assert False, "expected BackgroundInputError on dead window"
    except bg.BackgroundInputError:
        pass
    assert "alt_l" not in backend._held, "key_up finally must purge _held on failure"

    try:
        backend.mouse_up("left")
        assert False, "expected BackgroundInputError on dead window"
    except bg.BackgroundInputError:
        pass
    assert "left" not in backend._held_buttons, "mouse_up finally must purge _held_buttons on failure"

    # set_target 在旧窗口已关闭、release_all 抛错时仍成功切换到新目标并清空持键
    backend._held["ctrl_l"] = 0xA2
    backend._held_buttons["right"] = (1, 1)
    backend.set_target(hwnd=200, title="NewWin")
    assert backend.target == (200, "NewWin")
    assert not backend._held and not backend._held_buttons

    print("[PASS] wave2: window_capture deep copy & background_input VKs/dead-window recovery")


def _test_main_window_capture_coord_and_um_guards() -> None:
    """5. MainWindowCaptureMixin 坐标原点、窗口全图区域、ScreenCapturer 懒初始化与跨重启 um_state 防护。"""
    _install_win32_and_qt_stubs()
    import app.main_window_capture as mwc

    # _zone_origin_screen: camera/lkvm 恒为 (0, 0)，screen/window 走 _outer_origin_screen
    obj_cam = types.SimpleNamespace(
        capture_source="camera",
        _outer_origin_screen=lambda: (100, 200),
    )
    assert mwc.MainWindowCaptureMixin._zone_origin_screen(obj_cam) == (0, 0)
    obj_lkvm = types.SimpleNamespace(
        capture_source="lkvm",
        _outer_origin_screen=lambda: (100, 200),
    )
    assert mwc.MainWindowCaptureMixin._zone_origin_screen(obj_lkvm) == (0, 0)
    obj_scr = types.SimpleNamespace(
        capture_source="screen",
        _outer_origin_screen=lambda: (100, 200),
    )
    assert mwc.MainWindowCaptureMixin._zone_origin_screen(obj_scr) == (100, 200)

    # _apply_fullscreen_region in window mode: 传局部 (0, 0, bw, bh) 而非屏幕绝对 (bx, by, bw, bh)
    applied_args = []
    obj_win = types.SimpleNamespace(
        capture_source="window",
        window_capturer=types.SimpleNamespace(rect=lambda: (320, 180, 1280, 720)),
        _regions_locked=lambda: False,
        _apply_window_subregion=lambda sub, bounds: applied_args.append((sub, bounds)),
        _log_script=lambda _m: None,
    )
    mwc.MainWindowCaptureMixin._apply_fullscreen_region(obj_win)
    assert applied_args == [((0, 0, 1280, 720), (320, 180, 1280, 720))], applied_args

    # _ensure_screen_capturer: capturer 为 None 时按需创建
    orig_sc = mwc.ScreenCapturer
    try:
        mwc.ScreenCapturer = lambda: "FAKE_CAPTURER"
        obj_sc = types.SimpleNamespace(capturer=None, _log_script=lambda _m: None)
        assert mwc.MainWindowCaptureMixin._ensure_screen_capturer(obj_sc) is True
        assert obj_sc.capturer == "FAKE_CAPTURER"
    finally:
        mwc.ScreenCapturer = orig_sc

    # _um_shapes_active: 跨重启残留 um_state.json（ts 远超当前 monotonic）必须判 False
    with tempfile.TemporaryDirectory() as td:
        um_path = os.path.join(td, "um_state.json")
        with open(um_path, "w", encoding="utf-8") as fh:
            json.dump({
                "ts": time.monotonic() + 500.0,
                "wall": time.time(),
                "connected": True,
                "running": True,
                "in_minigame": True,
                "game_type": "shapes",
            }, fh)
        orig_app_dir = mwc.app_dir
        try:
            mwc.app_dir = lambda: td
            obj_um = types.SimpleNamespace(
                _um_pause_check_at=0.0,
                _um_pause_active=False,
                _log_script=lambda _m: None,
            )
            assert mwc.MainWindowCaptureMixin._um_shapes_active(obj_um) is False, (
                "future monotonic ts from pre-reboot um_state.json must not activate UM pause"
            )
            # 正常新鲜 ts 应返回 True
            with open(um_path, "w", encoding="utf-8") as fh:
                json.dump({
                    "ts": time.monotonic(),
                    "wall": time.time(),
                    "connected": True,
                    "running": True,
                    "in_minigame": True,
                    "game_type": "shapes",
                }, fh)
            obj_um._um_pause_check_at = 0.0
            assert mwc.MainWindowCaptureMixin._um_shapes_active(obj_um) is True
        finally:
            mwc.app_dir = orig_app_dir

    print("[PASS] wave2: MainWindowCaptureMixin origin/fullscreen/lazy-capturer/um_shapes_active")


def _test_async_motion_runner_and_bot_state_machine() -> None:
    """6. AsyncMotionRunner 取消竞态与 BaseException 透传 + BotStateMachine P9 拾取/打怪仲裁。"""
    from fullmap_motion import AsyncMotionRunner
    from fullmap_state import BotStateMachine, BotState

    # 6a. AsyncMotionRunner: BaseException 不被静默吞掉，cancel() 时透传；且无死锁
    class _SpecialStop(BaseException):
        pass

    class _FakeMotion:
        def __init__(self):
            self.canceled = False
            self.stopped = 0

        def clear_cancel(self):
            self.canceled = False

        def request_cancel(self):
            self.canceled = True

        def stop(self):
            self.stopped += 1

    fm = _FakeMotion()
    runner = AsyncMotionRunner()
    entered = threading.Event()

    def _boom_task():
        entered.set()
        time.sleep(0.02)
        raise _SpecialStop("abort!")

    assert runner.start(_boom_task) is True
    assert entered.wait(timeout=1.0)
    time.sleep(0.06)
    assert runner.is_running() is False
    raised = False
    try:
        runner.cancel(fm, timeout_s=0.5)
    except _SpecialStop:
        raised = True
    assert raised, "AsyncMotionRunner.cancel() must re-raise pending non-Exception BaseException"

    # 6b. 竞态检查：_thread 为 None 但 _running 尚未清零时 is_running() 返回 False
    runner._running = True
    runner._thread = None
    assert runner.is_running() is False, "is_running() must return False when _thread is None"
    runner._running = False

    # 6c. BotStateMachine: fresh_in_box 优先于 loot_available，且 LOOTING 状态可持续保持
    bsm = BotStateMachine()
    bsm.set(BotState.ATTACKING, "fight", force=True)
    st_both = bsm.suggest({"fresh_in_box": True, "loot_available": True})
    assert st_both == BotState.ATTACKING, f"fresh_in_box must beat loot_available, got {st_both}"

    bsm.set(BotState.LOOTING, "pickup")
    st_stay = bsm.suggest({"fresh_in_box": False, "loot_available": True})
    assert st_stay == BotState.LOOTING, f"must stay in LOOTING while loot_available=True, got {st_stay}"

    st_done = bsm.suggest({"fresh_in_box": False, "loot_available": False})
    assert st_done == BotState.PATROLLING, f"expected PATROLLING after loot cleared, got {st_done}"

    print("[PASS] wave2: AsyncMotionRunner race/BaseException & BotStateMachine combat>loot")


def _test_motion_controller_cancel_guards_and_locks() -> None:
    """7. MotionController stop 隔离、walk_to_x 异常松键、取消保护、_fine_x 与 ShadowLocator 线程安全。"""
    import fullmap_motion as fm
    from fullmap_locator import ShadowLocator

    class _FlakyDriver:
        def __init__(self, fail_key=None):
            self.fail_key = fail_key
            self.down_events = []
            self.up_events = []
            self.held = set()

        def key_down(self, k):
            self.down_events.append(k)
            self.held.add(k)

        def key_up(self, k):
            self.up_events.append(k)
            if k == self.fail_key:
                raise RuntimeError(f"serial error on {k}")
            self.held.discard(k)

        def swap_direction(self, k):
            self.key_down(k)

        def tap(self, k, dur):
            self.key_down(k)
            self.key_up(k)

    # 7a. stop() 首键异常不阻断其余键释放
    drv = _FlakyDriver(fail_key=fm.KEY_LEFT)
    mc = fm.MotionController(drv, get_world_pos=lambda: (100.0, 200.0), sleep=lambda _s: None)
    mc.stop()
    for expected in (fm.KEY_LEFT, fm.KEY_RIGHT, fm.KEY_UP, fm.KEY_DOWN, mc.jump_key):
        assert expected in drv.up_events, f"stop() skipped {expected}: {drv.up_events}"

    # 7b. walk_to_x 异常时自动调用 stop() 释放持键
    drv2 = _FlakyDriver()
    mc2 = fm.MotionController(drv2, get_world_pos=lambda: (100.0, 200.0), sleep=lambda _s: None)

    def _raise_body(*args, **kwargs):
        drv2.key_down(fm.KEY_RIGHT)
        raise RuntimeError("boom during walk")

    mc2._walk_to_x_body = _raise_body
    try:
        mc2.walk_to_x(300.0)
        assert False, "expected RuntimeError"
    except RuntimeError:
        pass
    assert not drv2.held, f"walk_to_x exception left keys held: {drv2.held}"

    # 7c. down_jump 在 lag-wait 中被取消立即返回 False，不补跳
    drv3 = _FlakyDriver()
    clk = {"t": 0.0}
    mc3 = None

    def _fake_sleep_cancel(s):
        clk["t"] += s
        # 第一次进入 lag-wait 轮询即置取消
        if len(drv3.down_events) >= 2:
            mc3._cancel_requested = True

    mc3 = fm.MotionController(
        drv3, get_world_pos=lambda: (100.0, 200.0),
        sleep=_fake_sleep_cancel, clock=lambda: clk["t"],
    )
    ok_dj = mc3.down_jump(retry_enabled=True, timings={
        "pre_neutral_ms": 0, "down_prep_ms": 10, "jump_hold_ms": 10,
        "retry_jump_hold_ms": 10, "post_down_hold_ms": 140,
        "post_neutral_ms": 0, "wait_land_ms": 100,
    })
    assert ok_dj is False
    # jump_key 只按过 1 次（没有执行 retry jump）
    assert drv3.down_events.count(mc3.jump_key) == 1, f"canceled down_jump must not retry jump: {drv3.down_events}"
    assert not drv3.held, f"down_jump left keys held: {drv3.held}"

    # 7d. _run_jump_with_fallback / _finish_attached_rope 在取消后不进入兜底跳/重试脱离
    drv4 = _FlakyDriver()
    mc4 = fm.MotionController(drv4, get_world_pos=lambda: (100.0, 200.0), sleep=lambda _s: None)
    mc4.jump_step = lambda *a, **kw: setattr(mc4, "_cancel_requested", True) or True
    mc4._wait_for_landing = lambda *a, **kw: False
    fallback_called = {"n": 0}
    mc4.stationary_jump = lambda *a, **kw: fallback_called.__setitem__("n", fallback_called["n"] + 1)
    edge = types.SimpleNamespace(takeoff_x=100.0, to_id=2)
    assert mc4._run_jump_with_fallback(edge, fm.KEY_RIGHT, 0.3, source_y=245.0) is False
    assert fallback_called["n"] == 0, "_run_jump_with_fallback ran stationary_jump after cancel"

    mc4._cancel_requested = True
    mc4._reached_rope_target = lambda *a, **kw: False
    mc4._external_climbing = lambda: True
    assert mc4._finish_attached_rope(target_bounds=(0.0, 200.0), already_climbed=True) is False
    assert not drv4.down_events, f"_finish_attached_rope pressed keys while canceled: {drv4.down_events}"

    # 7e. _tap_dir / _top_exit 在 sleep 异常时仍松键
    drv5 = _FlakyDriver()
    mc5 = fm.MotionController(drv5, get_world_pos=lambda: (10.0, 200.0), sleep=lambda _s: None)
    mc5._sleep_hold = lambda _s: (_ for _ in ()).throw(RuntimeError("sleep aborted"))
    try:
        mc5._tap_dir(fm.KEY_RIGHT, 0.1)
    except RuntimeError:
        pass
    assert not drv5.held, f"_tap_dir leaked held key: {drv5.held}"

    mc5._tap_dir = lambda *a, **kw: None
    mc5._sleep_hold = lambda s: (
        (_ for _ in ()).throw(RuntimeError("jump aborted"))
        if s == fm.CLIMB_TOP_JUMP_S else 0.0
    )
    try:
        mc5._top_exit((0.0, 200.0))
    except RuntimeError:
        pass
    assert not drv5.held, f"_top_exit leaked jump key: {drv5.held}"

    # 7f. _fine_x + reset_motion_cache 与 ShadowLocator 并发压力测试
    mc6 = fm.MotionController(
        _FlakyDriver(),
        get_world_pos=lambda: (120.0, 200.0),
        get_fine_x=lambda: 12.5,
        get_world_scale=lambda: (0.1, 0.1),
        sleep=lambda _s: None,
    )
    loc = ShadowLocator({})
    errors = []

    def _worker_fine():
        try:
            for i in range(400):
                if i % 5 == 0:
                    mc6.reset_motion_cache()
                else:
                    v = mc6._fine_x((120.0 + (i % 10), 200.0))
                    assert v is not None
        except Exception as exc:
            errors.append(exc)

    def _worker_loc():
        try:
            for i in range(400):
                if i % 20 == 0:
                    loc.reset()
                else:
                    loc.update(100.0 + (i % 5), 50.0, 1,
                               now=float(i) * 0.02, calibrate=False)
                    _ = loc.stats()
        except Exception as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=_worker_fine),
        threading.Thread(target=_worker_fine),
        threading.Thread(target=_worker_loc),
        threading.Thread(target=_worker_loc),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)
    assert not errors, f"concurrency errors: {errors}"

    print("[PASS] wave2: MotionController cancel guards/key cleanup & _fine_x/ShadowLocator thread-safety")


def _test_jc_zero_delay_driver_turn_and_release_inputs() -> None:
    """8. jc_result_esc_delay_s=0 立即解除抑制 + _FullmapKbDriver._turn 防左右同按 + _release_inputs 行为。"""
    kb_ops = []
    fail_up = {"key": None}

    class _FakeKb:
        def down(self, k):
            kb_ops.append(("down", k))

        def up(self, k):
            kb_ops.append(("up", k))
            if k == fail_up["key"]:
                raise RuntimeError("serial busy")

    import random as _random
    ns = {
        "__name__": "wave2_test_demo",
        "__file__": os.path.join(EX_DIR, "demo_follow_me.py"),
        "threading": threading,
        "time": time,
        "random": _random,
        "CONFIG": {
            "human_enabled": False,
            "jump_key": "alt",
            "jc_result_esc_delay_s": 0.0,
            "jc_result_esc_key": "esc",
            "jc_um_shapes_max_s": 30.0,
            "jc_um_disconnect_grace_s": 30.0,
        },
        "kb": _FakeKb(),
        "log": lambda _m: None,
        "_diag": lambda _m: None,
        "sleep": lambda _s: None,
        "_rand_s": lambda val, default=0.0: float(val),
        "_human_hold_s": lambda d, **kw: float(d),
        "_interruptible_sleep": lambda _s, **kw: None,
        "api": types.SimpleNamespace(stop_requested=lambda: False, is_paused=lambda: False),
        "_z_release": lambda *a, **kw: None,
        "_dl_release_dirs": lambda *a, **kw: None,
        "_release_dir": lambda *a, **kw: None,
        "_release_rest_jump": lambda *a, **kw: None,
        "_release_teleport_key": lambda *a, **kw: None,
        "_release_potion": lambda *a, **kw: None,
    }
    for _mod_name in ("demo_follow_me_config.py", "demo_follow_me_vision.py"):
        _p = os.path.join(EX_DIR, _mod_name)
        exec(compile(open(_p, encoding="utf-8").read(), _p, "exec"), ns)

    # 8a. jc_result_esc_delay_s == 0 时 shapes 结束当拍立即 _um_finish_shapes，不锁死 jc_suppress
    ns["CONFIG"]["jc_result_esc_delay_s"] = 0.0
    ns["CONFIG"]["jc_result_esc_key"] = "esc"
    ns["_um_state"] = lambda: {"_online": True, "in_minigame": False, "game_type": "shapes", "round_id": 1}
    ns["_um_is_shapes"] = lambda um: bool(um and um.get("in_minigame"))
    ns["_um_round_key"] = lambda um: (1, 1)
    finished = []

    def _fake_finish(st, key, now):
        finished.append((key, now))
        st["um_jc_active"] = False
        st["jc_suppress"] = False
        st["um_jc_end_at"] = 0.0

    ns["_um_finish_shapes"] = _fake_finish
    st_jc = {"um_jc_active": True, "jc_suppress": True, "um_jc_end_at": 0.0, "um_jc_esc_delay": 0.0}
    ns["_um_jc_tick"](st_jc)
    assert len(finished) == 1, f"jc_result_esc_delay_s=0 must finish immediately, finished={finished}"
    assert st_jc["jc_suppress"] is False and st_jc["um_jc_active"] is False

    # 8b. _FullmapKbDriver._turn: 释放旧方向失败时，绝不按下相反方向键
    ns["CONFIG"]["human_enabled"] = False
    ns["CONFIG"]["jump_key"] = "alt"
    drv = ns["_FullmapKbDriver"]()
    drv.key_down("left")
    assert ("down", "left") in kb_ops
    kb_ops.clear()
    fail_up["key"] = "left"
    drv.key_down("right")
    assert ("down", "right") not in kb_ops, f"must not press right when releasing left failed: {kb_ops}"
    fail_up["key"] = None

    # 8c. _release_inputs: 同步释放 _timed_keys，且 force_jump=False 时不无条件刷 kb.up(jump_key)
    kb_ops.clear()
    tk_forced = []
    fake_tk = types.SimpleNamespace(release_due=lambda st, force=False: tk_forced.append(force))
    ns["_FULLMAP_MOTION"] = types.SimpleNamespace(
        jump_key="alt",
        driver=types.SimpleNamespace(held_keys=lambda: [], release_held=lambda: []),
    )
    st_rel = {"_timed_keys": fake_tk, "timed_held": {}}
    ns["_release_inputs"](st_rel, "test idle", force_jump=False)
    assert tk_forced == [True], f"_release_inputs must sync _timed_keys.release_due(force=True): {tk_forced}"
    assert ("up", "alt") not in kb_ops, f"force_jump=False should not spam kb.up(alt): {kb_ops}"

    ns["_release_inputs"](st_rel, "test exit", force_jump=True)
    assert ("up", "alt") in kb_ops, f"force_jump=True must release jump_key: {kb_ops}"

    print("[PASS] wave2: jc delay=0 immediate finish, _FullmapKbDriver._turn & _release_inputs")


def main() -> int:
    _test_shm_ipc_and_state_freshness()
    _test_vitals_parse_worker_and_seq_guard()
    _test_minimap_and_detector_hardening()
    _test_capture_config_and_background_input()
    _test_main_window_capture_coord_and_um_guards()
    _test_async_motion_runner_and_bot_state_machine()
    _test_motion_controller_cancel_guards_and_locks()
    _test_jc_zero_delay_driver_turn_and_release_inputs()
    print("ALL WAVE 2 VERIFICATION TESTS PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
