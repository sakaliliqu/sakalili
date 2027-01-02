#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Wave 1 关键修复离线回归测试（纯 Python 3 标准库，无需 Windows/硬件/GUI）。

运行方式：
    python3 tests/test_wave1_fixes.py
"""

from __future__ import annotations

import collections
import ctypes
import math
import os
import sys
import threading
import time
import types

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
EX_DIR = os.path.join(ROOT, "examples")
for p in (ROOT, EX_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)


def _install_win32_stubs() -> None:
    """在 Linux 环境下为仅导入 Win32 DLL 符号的模块提供最小桩，便于纯逻辑单元测试。"""
    if hasattr(ctypes, "windll"):
        return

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
        for _n in ("BOOL", "DWORD", "HWND", "LPARAM", "LRESULT", "POINT", "RECT",
                   "UINT", "WPARAM", "WORD", "LONG", "HANDLE", "HHOOK", "HINSTANCE",
                   "LPCWSTR", "MSG", "BYTE", "SHORT", "INT", "HMODULE", "LPVOID", "LPCVOID"):
            setattr(_wt, _n, ctypes.c_void_p)
        ctypes.wintypes = _wt  # type: ignore[attr-defined]
        sys.modules["ctypes.wintypes"] = _wt
    if not hasattr(ctypes.wintypes, "ULONG_PTR"):
        ctypes.wintypes.ULONG_PTR = ctypes.c_size_t  # type: ignore[attr-defined]
    for _opt in ("numpy", "PIL", "PIL.Image"):
        if _opt not in sys.modules:
            try:
                __import__(_opt)
            except ImportError:
                _m = types.ModuleType(_opt)
                if _opt == "numpy":
                    _m.ndarray = object  # type: ignore[attr-defined]
                    _m.uint8 = int  # type: ignore[attr-defined]
                sys.modules[_opt] = _m


def _test_deleted_modules_and_key_config() -> None:
    """#5/#11: Moonlight SDL 注入与断线重连/DPAPI 已删除，旧配置向后兼容迁移到 serial。"""
    for rel in ("app/moonlight_input.py", "examples/reconnect_fsm.py", "app/dpapi.py"):
        assert not os.path.exists(os.path.join(ROOT, rel)), f"should be deleted: {rel}"

    from app.key_config import _coerce

    cfg_ml = _coerce({"input_backend": "moonlight", "serial_port": "COM4"})
    assert cfg_ml["input_backend"] == "serial", f"expected moonlight->serial, got {cfg_ml['input_backend']}"
    cfg_bg = _coerce({"input_backend": "background", "serial_port": "COM4"})
    assert cfg_bg["input_backend"] == "background"
    print("[PASS] wave1: deleted modules & moonlight->serial key_config migration")


def _test_input_core_move_to_screen_and_backends() -> None:
    """#1: move_to_screen 无论 ou_noise=False/True 均逐步发送路径并回调 path_sink。"""
    _install_win32_stubs()
    from app.input_api import InputCore, PhysicalOutputLost

    assert InputCore.BACKENDS == ("serial", "foreground", "background"), InputCore.BACKENDS

    core = InputCore.__new__(InputCore)
    core._lock = threading.RLock()
    core._closed = False
    core._held_keys = {}
    core._held_buttons = {}
    core._log = lambda _m: None
    core._backend = "foreground"
    core._allow_local_fallback = False
    core._background = None
    core._background_hwnd = 0
    core._background_title = ""
    core._background_disabled_reason = ""
    core._background_suspended = False
    core._serial = None
    core._serial_port = ""
    core._serial_disabled_reason = ""
    core._serial_suspended = False
    core._manual_forward = False
    core._serial_h_warned = False
    core._type_text_warned = False
    core._serial_last_used = 0.0
    core._serial_io_lock = threading.RLock()
    core._serial_idle_stop = threading.Event()

    for ou_flag in (False, True):
        sent_pts = []
        sink_pts = []
        core._cursor_x = 100.0
        core._cursor_y = 100.0
        core._ou_offset = (0.0, 0.0)
        core._move_screen_abs = lambda x, y, cr, fs=None: sent_pts.append((x, y))
        ok = core.move_to_screen(
            520, 380, (0, 0, 1280, 720), (1280, 720),
            human=True, lognorm=False, gap_ms=(0, 0),
            turn_windup_ms=(0, 0), overshoot_prob=0.0,
            ou_noise=ou_flag, fitts=False,
            path_sink=lambda x, y: sink_pts.append((x, y)),
        )
        assert ok is True, f"move_to_screen returned False (ou_noise={ou_flag})"
        assert len(sent_pts) >= 3, f"expected multi-step trajectory for ou_noise={ou_flag}, got {len(sent_pts)}"
        assert len(sink_pts) == len(sent_pts), f"path_sink count mismatch: {len(sink_pts)} vs {len(sent_pts)}"
        assert abs(sent_pts[-1][0] - 520) <= 5 and abs(sent_pts[-1][1] - 380) <= 5, sent_pts[-1]

    # hotkey / replace_text finally 捕获 PhysicalOutputLost，且未成功按下的键不误发抬起
    ups = []
    calls = {"n": 0}

    def _kd(k):
        calls["n"] += 1
        if calls["n"] == 2:
            raise PhysicalOutputLost("serial lost")

    def _ku(k):
        ups.append(k)
        raise PhysicalOutputLost("still lost")

    core.key_down = _kd
    core.key_up = _ku
    try:
        core.hotkey("ctrl", "a", human=False)
        assert False, "expected PhysicalOutputLost"
    except PhysicalOutputLost:
        pass
    assert ups == ["ctrl"], f"expected only ctrl released, got {ups}"

    ups.clear()
    calls["n"] = 0
    try:
        core.replace_text("abc", interval=0)
        assert False, "expected PhysicalOutputLost"
    except PhysicalOutputLost:
        pass
    assert ups == ["ctrl"], f"replace_text should only release ctrl (a failed), got {ups}"
    print("[PASS] wave1: InputCore.move_to_screen loop/OU fix & hotkey/replace_text cleanup")


def _install_qt_stubs() -> None:
    if "PySide6" in sys.modules:
        return
    try:
        import PySide6  # noqa: F401
        return
    except ImportError:
        pass
    ps6 = types.ModuleType("PySide6")
    qtc = types.ModuleType("PySide6.QtCore")

    class _BoundSig:
        def emit(self, *args, **kwargs):
            pass

        def connect(self, *args, **kwargs):
            pass

    class _Sig:
        def __init__(self, *args, **kwargs):
            pass

        def __get__(self, obj, objtype=None):
            return _BoundSig()

    class _QObj:
        def __init__(self, *args, **kwargs):
            pass

    qtc.QObject = _QObj  # type: ignore[attr-defined]
    qtc.Signal = _Sig  # type: ignore[attr-defined]
    sys.modules["PySide6"] = ps6
    sys.modules["PySide6.QtCore"] = qtc
    if "app.ugp1" not in sys.modules:
        ugp1_mod = types.ModuleType("app.ugp1")
        ugp1_mod.AuthError = type("AuthError", (Exception,), {})
        ugp1_mod.SecureIpcError = type("SecureIpcError", (Exception,), {})
        ugp1_mod.SecureIpcClient = object
        ugp1_mod.MSG_ENCRYPTED_DATA = 1
        ugp1_mod.MSG_HEARTBEAT = 2
        sys.modules["app.ugp1"] = ugp1_mod


def _test_ugp1_remote_pos_sync() -> None:
    """#1: _forward_via_core 失败或抛 PhysicalOutputLost 时不得推进 _remote_pos。"""
    _install_win32_stubs()
    _install_qt_stubs()
    from app.input_api import PhysicalOutputLost

    injected: list[str] = []
    try:
        from app.ugp1_bridge import Ugp1Bridge

        bridge = Ugp1Bridge.__new__(Ugp1Bridge)
        bridge._lock = threading.Lock()
        bridge._remote_pos = (100, 100)
        bridge._remote_pos_ts = 1.0
        bridge._forward_err_at = 0.0
        bridge.log = types.SimpleNamespace(emit=lambda _m: None)
        bridge._traj_append = lambda *args, **kwargs: None

        bridge._client_rect_cache = (0, 0, 1280, 720)
        bridge._frame_size_cache = (1280, 720)
        data = {"client_rect": (0, 0, 1280, 720), "frame_size": (1280, 720)}

        # 场景 1: move_to_screen 返回 False -> _remote_pos 不更新
        bridge.core = types.SimpleNamespace(
            move_to_screen=lambda *a, **kw: False,
            physical_click_human=lambda *a, **kw: None,
        )
        bridge._forward_via_core("MOVE", (300, 300), data, 1)
        assert bridge._remote_pos == (100, 100), f"remote_pos polluted on False: {bridge._remote_pos}"

        # 场景 2: move_to_screen 抛 PhysicalOutputLost -> 捕获且 _remote_pos 不更新
        def _raise_lost(*a, **kw):
            raise PhysicalOutputLost("com down")

        bridge.core = types.SimpleNamespace(
            move_to_screen=_raise_lost,
            physical_click_human=lambda *a, **kw: None,
        )
        bridge._forward_via_core("CLICK", (400, 400), data, 1)
        assert bridge._remote_pos == (100, 100), f"remote_pos polluted on PhysicalOutputLost: {bridge._remote_pos}"

        # 场景 3: move_to_screen 返回 True -> _remote_pos 正常推进
        bridge.core = types.SimpleNamespace(
            move_to_screen=lambda *a, **kw: True,
            physical_click_human=lambda *a, **kw: None,
        )
        bridge._forward_via_core("MOVE", (500, 450), data, 1)
        assert bridge._remote_pos == (500, 450), f"remote_pos not updated on success: {bridge._remote_pos}"
    finally:
        for name in injected:
            sys.modules.pop(name, None)

    print("[PASS] wave1: Ugp1Bridge._forward_via_core cursor sync on failure/PhysicalOutputLost")


def _test_serial_hid_hardening() -> None:
    """#3: SerialHidBackend send() None 防护、滚轮夹紧、重连期 force_release_all 不空等。"""
    import app.serial_input as si

    b = si.SerialHidBackend.__new__(si.SerialHidBackend)
    b.port = "COM_MOCK"
    b.baud = 115200
    b._log = lambda _m: None
    b._lock = threading.RLock()
    b._cv = threading.Condition(b._lock)
    b._wake = threading.Event()
    b._stop = threading.Event()
    b._io_lock = threading.Lock()
    b._ser = None
    b._fault = None
    b._reconnecting = True
    b._units = {"LEFT": ("key", 0x50, False)}
    b._down_at = {}
    b._release_at = {}
    b._buttons = {"left"}
    b._btn_down_at = {}
    b._btn_release_at = {}
    b._x, b._y = 0, 0
    b._wheel = 10
    b._version = 0
    b._written = -1
    b._last_sent = 0.0
    b._key_overflow_warned = False

    # 1) is_reconnecting 线程安全属性
    assert b.is_reconnecting is True
    assert b.link_ok is False

    # 2) send() 在 _ser is None 时抛 SerialHidError 而非 AttributeError
    try:
        b.send("H")
        assert False, "expected SerialHidError when _ser is None"
    except si.SerialHidError:
        pass

    # 3) force_release_all() 在重连期间立即清本地影子并返回（不空等 800ms）
    t0 = time.monotonic()
    res = b.force_release_all()
    dt = time.monotonic() - t0
    assert dt < 0.25, f"force_release_all stalled {dt:.3f}s during reconnect"
    assert b._units == {} and b._buttons == set() and b._wheel == 0, (b._units, b._buttons, b._wheel)
    assert res["keys"] == ["LEFT"] and res["buttons"] == ["left"], res

    # 4) wheel() 累计值夹紧到 [-127, 127]，避免后续 struct.pack('b', ...) 溢出
    b._reconnecting = False
    b._ser = object()
    b.wheel(80)
    b.wheel(80)
    assert b._wheel == 127, f"expected wheel clamped to 127, got {b._wheel}"
    b._wheel = 0
    b.wheel(-90)
    b.wheel(-90)
    assert b._wheel == -127, f"expected wheel clamped to -127, got {b._wheel}"
    print("[PASS] wave1: SerialHidBackend send/wheel/force_release_all/is_reconnecting")


def _test_obs_bridge_hardening() -> None:
    """#4: ObsBridge 非回环拒绑、Token 鉴权、keepalive connected 状态、NaN 拦截、跨租约 ESC 取消。"""
    _install_win32_stubs()
    _install_qt_stubs()
    from app.obs_bridge import ObsBridge, _is_loopback_host

    assert _is_loopback_host("127.0.0.1") is True
    assert _is_loopback_host("localhost") is True
    assert _is_loopback_host("::1") is True
    assert _is_loopback_host("0.0.0.0") is False
    assert _is_loopback_host("192.168.1.10") is False

    called_ops = []
    dummy_core = types.SimpleNamespace(
        physical_move_abs=lambda *a: called_ops.append(("phys_move", a)) or True,
        physical_click_human=lambda *a, **kw: called_ops.append(("phys_click", a)) or True,
        move_to_screen=lambda *a, **kw: called_ops.append(("move_to_screen", a[:2])) or True,
        click=lambda button="left", count=1, **kw: called_ops.append(("click", button, count)),
        tap=lambda k, **kw: called_ops.append(("tap", k)),
        hotkey=lambda *keys, **kw: called_ops.append(("hotkey", keys)),
        key_down=lambda k: called_ops.append(("key_down", k)),
        key_up=lambda k: called_ops.append(("key_up", k)),
        mouse_down=lambda b: called_ops.append(("mouse_down", b)),
        mouse_up=lambda b: called_ops.append(("mouse_up", b)),
        release_all=lambda: None,
        close_serial=lambda: None,
        backend_info=lambda: {"requested": "serial", "active": "serial"},
        serial_link_ok=True,
    )

    # 1) 非回环无 Token 拒绝启动（返回 False 且不进入 listening）
    prev_tok = os.environ.pop("YSD_OBS_BRIDGE_TOKEN", None)
    try:
        br = ObsBridge(dummy_core)
        assert br.start(host="0.0.0.0", port=19999) is False
        assert br.running is False
    finally:
        if prev_tok is not None:
            os.environ["YSD_OBS_BRIDGE_TOKEN"] = prev_tok

    # 2) keepalive_um_state 在 0 客户端时 connected=False，有客户端时 connected=True
    br2 = ObsBridge(dummy_core)
    br2._listening = True
    written_states = []
    br2._write_um_state = lambda connected, *args, **kwargs: written_states.append({"connected": connected, "args": args})
    br2._keepalive_um_state()
    assert written_states and written_states[-1]["connected"] is False, written_states
    fake_sock = object()
    br2._clients[fake_sock] = ("127.0.0.1", 50000)
    br2._keepalive_um_state()
    assert written_states[-1]["connected"] is True, written_states

    # 3) Token 鉴权（未鉴权拒绝控制/输入指令，auth 后放行）
    addr = ("127.0.0.1", 50000)
    br2._auth_token = "secret-tok"
    unauth = br2._dispatch({"op": "get_status"}, addr, conn=fake_sock)
    assert unauth is not None and unauth["ok"] is False and unauth.get("error") == "unauthorized", unauth
    bad_auth = br2._dispatch({"op": "auth", "token": "wrong"}, addr, conn=fake_sock)
    assert bad_auth is not None and bad_auth["ok"] is False, bad_auth
    good_auth = br2._dispatch({"op": "auth", "token": "secret-tok"}, addr, conn=fake_sock)
    assert good_auth is not None and good_auth["ok"] is True, good_auth
    authed_status = br2._dispatch({"op": "get_status"}, addr, conn=fake_sock)
    assert authed_status is not None and authed_status["ok"] is True, authed_status

    # 4) NaN 防护 + multi-key key_tap + 非左键 click 路由
    br2.set_mouse_forward(True, log=False)
    br2.set_mouse_output(True)
    br2._target_rect_fn = lambda: (0, 0, 1280, 720)
    br2._frame_size = (1280.0, 720.0)
    br2._handle_frame = lambda *a, **kw: None  # 隔离状态写盘

    r_nan1 = br2._op_move_px({"x": float("nan"), "y": 100, "width": 1280, "height": 720}, False)
    assert r_nan1 is not None and r_nan1["ok"] is False, r_nan1
    r_nan2 = br2._op_move_abs({"x": float("inf"), "y": 100})
    assert r_nan2 is not None and r_nan2["ok"] is False, r_nan2
    r_nan3 = br2._op_click({"x": float("nan"), "y": 10, "width": 1280, "height": 720}, False)
    assert r_nan3 is not None and r_nan3["ok"] is False, r_nan3

    r_kt = br2._dispatch({"op": "key_tap", "keys": ["ctrl", "a"]}, addr, conn=fake_sock)
    assert r_kt is not None and r_kt["ok"] is True, r_kt
    assert ("hotkey", ("ctrl", "a")) in called_ops, called_ops

    r_rc = br2._op_click({"button": "right", "count": 2}, False)
    assert r_rc is not None and r_rc["ok"] is True, r_rc
    assert ("click", "right", 2) in called_ops, called_ops

    # 5) 跨租约 ESC 取消：租约 1 结束挂起延迟 ESC 后，新租约 _op_start 立刻取消该 ESC 线程
    called_ops.clear()
    br2._lease_gen = 1
    br2._esc_pending = True
    cancel_ev = threading.Event()
    br2._esc_cancel = cancel_ev
    t = threading.Thread(target=br2._esc_thread, args=(0.6, 0.05, "test", 1, cancel_ev), daemon=True)
    t.start()
    time.sleep(0.05)
    br2._op_start({"ttl_ms": 5000})
    t.join(timeout=1.0)
    assert not t.is_alive(), "pending ESC thread should terminate promptly on new lease"
    assert not any(op[0] in ("key_down", "tap") for op in called_ops), f"cancelled ESC fired: {called_ops}"
    print("[PASS] wave1: ObsBridge auth/loopback/NaN/key_tap/click/ESC-cancel/keepalive")


def _test_visual_first_rope_dedup_and_y_bounds() -> None:
    """#2/#12: 视觉快速吸附 2 帧去重、起跳前残帧过滤、梯子 Y 范围校验、缺失时不盲放 True。"""
    from fullmap_graph import LadderRopeNode, PlatformGraph
    from fullmap_motion import MotionController
    from demo_follow_me_patrol import _fullmap_visual_on_rope_sample

    # 构造一条 x=500, y=[100, 300] 的绳子（PlatformGraph.ladders 为 list[LadderRopeNode]）
    g = PlatformGraph(
        map_id="test",
        nodes={},
        ladders=[LadderRopeNode(id=1, x=500, y1=100, y2=300)],
        edges=[],
    )
    fsm_ok = types.SimpleNamespace(graph=g)
    mm = types.SimpleNamespace(locator={"world_pos": (502.0, 200.0), "on_rope": False})  # foot_y = 245 in [52, 348]

    now = time.monotonic()
    state = {"fullmap_fsm": fsm_ok, "realme_facing_model_sample": ("middle", now, 42)}
    v, ts, seq = _fullmap_visual_on_rope_sample(state, mm)
    assert v is True and seq == 42, (v, ts, seq)

    # 同 X 但玩家在完全不同的楼层（y=500 -> foot_y=545，远离 [100, 300]）-> False！
    mm_wrong_floor = types.SimpleNamespace(locator={"world_pos": (502.0, 500.0), "on_rope": False})
    v2, _, _ = _fullmap_visual_on_rope_sample(state, mm_wrong_floor)
    assert v2 is False, f"wrong floor Y should not match rope: {v2}"

    # 缺少 world_pos 或 ladders 为空 -> None（绝不盲返回 True）
    mm_no_wp = types.SimpleNamespace(locator={"world_pos": None, "on_rope": False})
    assert _fullmap_visual_on_rope_sample(state, mm_no_wp)[0] is None
    state_empty_g = {
        "fullmap_fsm": types.SimpleNamespace(
            graph=PlatformGraph(map_id="empty", nodes={}, ladders=[], edges=[])
        ),
        "realme_facing_model_sample": ("middle", now, 42),
    }
    assert _fullmap_visual_on_rope_sample(state_empty_g, mm)[0] is None

    # 样本过期 -> None（退回几何兜底）
    state_stale = {"fullmap_fsm": fsm_ok, "realme_facing_model_sample": ("middle", now - 1.0, 43)}
    assert _fullmap_visual_on_rope_sample(state_stale, mm, max_age_s=0.35)[0] is None

    # 测试 MotionController._wait_rope_attach 2 帧去重与残帧拦截
    class _FakeClock:
        def __init__(self, start=100.0):
            self.t = start

        def clock(self):
            return self.t

        def sleep(self, dt):
            self.t += max(0.0, float(dt))

    class _DummyDrv:
        def key_down(self, k):
            pass

        def key_up(self, k):
            pass

        def release_all_keys(self):
            pass

    # 场景 A: 同一视觉帧 (seq=10) 被 30ms 轮询连读多次 -> 绝不误触发 2 帧快速吸附
    fc = _FakeClock(100.0)
    mc = MotionController(
        _DummyDrv(),
        get_world_pos=lambda: (500.0, 200.0),
        get_is_climbing=lambda: False,
        clock=fc.clock,
        sleep=fc.sleep,
    )
    mc.get_visual_climbing = lambda: (True, 100.02, 10)
    ok_same = mc._wait_rope_attach(500.0, (500.0, 200.0), timeout_sec=0.30)
    assert ok_same is False, "same-frame repeated poll must NOT trigger 2-frame visual attach"

    # 场景 B: 两个不同视觉帧 (seq=11, seq=12) -> 立刻确认 rope_seen 并返回 True
    fc2 = _FakeClock(100.0)
    samples = iter([(True, 100.01, 11), (True, 100.01, 11), (True, 100.05, 12)])
    last_sample = [(True, 100.05, 12)]

    def _vis_two_frames():
        try:
            s = next(samples)
            last_sample[0] = s
            return s
        except StopIteration:
            return last_sample[0]

    mc2 = MotionController(
        _DummyDrv(),
        get_world_pos=lambda: (500.0, 200.0),
        get_is_climbing=lambda: False,
        clock=fc2.clock,
        sleep=fc2.sleep,
    )
    mc2.get_visual_climbing = _vis_two_frames
    ok_two = mc2._wait_rope_attach(500.0, (500.0, 200.0), timeout_sec=0.30)
    assert ok_two is True and mc2.last_execution.get("rope_seen") is True, (ok_two, mc2.last_execution)

    # 场景 C: 真实 monotonic 时钟下，起跳前残帧 (ts < t0 - 0.05) 即使 seq 递增也被拒绝
    seq_box = [1]
    stale_ts = time.monotonic() - 0.50

    def _vis_pre_jump():
        seq_box[0] += 1
        return (True, stale_ts, seq_box[0])

    mc3 = MotionController(
        _DummyDrv(),
        get_world_pos=lambda: (500.0, 200.0),
        get_is_climbing=lambda: False,
        clock=time.monotonic,
        sleep=lambda dt: time.sleep(min(dt, 0.01)),
    )
    mc3.get_visual_climbing = _vis_pre_jump
    ok_stale = mc3._wait_rope_attach(500.0, (500.0, 200.0), timeout_sec=0.12)
    assert ok_stale is False, "pre-jump residual frames must be rejected"
    print("[PASS] wave1: visual-first rope 2-frame dedup, pre-jump guard & ladder Y bounds")


def _test_hook_and_signal_async_decoupling() -> None:
    """#6/#10: 验证 F10 屏蔽、Hook 异步队列、script_host 异步释放与 Qt 跨线程暂停信号接线。"""
    _install_win32_stubs()
    from app.manual_forward import _IGNORED_KEYS

    assert (0x44, False) in _IGNORED_KEYS, "F10 (scancode 0x44) must be in _IGNORED_KEYS"

    def _read(rel: str) -> str:
        with open(os.path.join(ROOT, rel), "r", encoding="utf-8") as fh:
            return fh.read()

    sh_src = _read("app/script_host.py")
    assert "SetConsoleCtrlHandler.argtypes" in sh_src, "missing 64-bit argtypes for SetConsoleCtrlHandler"
    assert "host-async-release" in sh_src, "missing async release thread in script_host"

    mf_src = _read("app/manual_forward.py")
    assert "_enqueue_log_once" in mf_src and "_drain_pending_logs" in mf_src, "missing lock-free log queue in manual_forward"

    io_src = _read("app/main_window_io.py")
    assert "self.bridge.toggle_pause.emit()" in io_src, "on_pause must emit Qt signal instead of direct cross-thread call"

    ms_src = _read("app/main_window_script.py")
    assert "wait_input_idle" in ms_src and "main_forward=False" in ms_src, "COM handoff must wait_input_idle and start bridge with main_forward=False"
    print("[PASS] wave1: hook/signal async decoupling, F10 ignore & COM handoff wiring")


def main() -> int:
    _test_deleted_modules_and_key_config()
    _test_input_core_move_to_screen_and_backends()
    _test_ugp1_remote_pos_sync()
    _test_serial_hid_hardening()
    _test_obs_bridge_hardening()
    _test_visual_first_rope_dedup_and_y_bounds()
    _test_hook_and_signal_async_decoupling()
    print("ALL WAVE 1 VERIFICATION TESTS PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
