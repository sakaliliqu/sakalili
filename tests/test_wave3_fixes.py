#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Wave 3 全工程修复离线回归测试（纯 Python 3 标准库，无需 Windows/硬件/GUI）。

覆盖范围：
1. Step 1（核心工具）：key_config（NaN/Inf/原子写）、region_state（非 dict JSON/NaN 坐标）、
   coords（NaN 防溢出）、notify（URL scheme 白名单 / utf-8-sig）、capture（close 后守卫）。
2. Step 2（IPC / 宿主 / 运行器）：ugp1_bridge（ReadFile/WriteFile 超时分类、NaN 坐标、
   缺失 game_type 时回退 _state_game_type）、secure_ipc（解密失败不推进 _last_seq_id、
   非 dict JSON 拒绝）、script_host（_watch_stdin_commands stop_on_eof）、
   script_runner（wait_for_key 响应 stop_requested）。
3. Step 3（小地图 / UI 面板）：minimap_align（CLAMP_SPAN_S 严格校验、dot_local=None 清样本）、
   minimap_reference（+1px 抖动 prepared 形状失配降级重算）、main_window_patrol（
   _on_fullmap_edge_toggle 调 _save_key_config_now、_canvas_topology_payload 限幅 mag）。
4. Step 4（全图拓扑与卷轴）：fullmap_graph（map_id=0、merge_pairs 在 merge_short 前执行、
   斜坡底面穿透拒绝、walk-touch 边跳过自然下落、WorldRoutePlanner map_id 归一化）、
   fullmap_scroll（mag=0、local_to_world / snap_to_foothold NaN 拒绝）。
5. Step 5（追踪 / 战斗 / P9）：fullmap_tracking（FacingArbiter.lock(None) 过期清空、
   真实时间淘汰停滞轨迹、directional_attack_box reach=None）、fullmap_combat（精确扫描线
   不越界且保留原索引、outside_bounds 无条件拉回、now=0.0 empty_for、无 key 掉落 confirm）、
   fullmap_p9（screen_valid=False 过滤、loot_enabled=False 不 confirm、cur_pid=None 填 from_id）。
6. Step 6（demo_follow_me 核心/配置/守卫/拾取）：away_alert_after_s=300、_resolve_runtime_dir、
   fullmap 边开关与 jc_result_esc_hold_ms 解析及 ESC 异常松键、_ptr_client_rect NaN、
   _jz_alert_scan 支持 lkvm/camera 且按 seq 去重、_away_alert_tick 挂绳暂停不重置、
   _dl_layer 中点分层、_dl_drop_list 拒绝 None/NaN、_drop_nowhere_shift 按当前层安全区退绳。
7. Step 6（demo_follow_me_combat_ext1 状态机）：NaN 坐标守卫、同绳保留退避计数且锁绳不清零、
   无中间姿态时小地图绳顶兜底进 ALIGN、ALIGN 不因 top_y=None 跳过稳定窗、无怪不空按攻击键、
   multi_layer ALIGN 使用实时层号判定。

运行方式：
    python3 tests/test_wave3_fixes.py
"""

from __future__ import annotations

import ctypes
import io
import json
import math
import os
import sys
import tempfile
import threading
import time
import types

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
EX_DIR = os.path.join(ROOT, "examples")
for _p in (ROOT, EX_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _install_headless_stubs() -> None:
    """为 Linux 无头环境注入最小 Win32 / PySide6 桩。"""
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
    for _n in (
        "BOOL", "DWORD", "HWND", "LPARAM", "LRESULT", "POINT", "RECT",
        "UINT", "WPARAM", "WORD", "LONG", "HANDLE", "HHOOK", "HINSTANCE",
        "LPCWSTR", "LPWSTR", "MSG", "BYTE", "SHORT", "INT", "HMODULE",
        "LPVOID", "LPCVOID", "HDC", "HBITMAP", "HGDIOBJ",
    ):
        if not hasattr(_wt, _n):
            if _n == "POINT":
                class _Pt(ctypes.Structure):
                    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
                setattr(_wt, _n, _Pt)
            elif _n == "RECT":
                class _Rect(ctypes.Structure):
                    _fields_ = [
                        ("left", ctypes.c_long), ("top", ctypes.c_long),
                        ("right", ctypes.c_long), ("bottom", ctypes.c_long),
                    ]
                setattr(_wt, _n, _Rect)
            else:
                setattr(_wt, _n, ctypes.c_void_p)
    if not hasattr(_wt, "ULONG_PTR"):
        _wt.ULONG_PTR = ctypes.c_size_t  # type: ignore[attr-defined]

    if "PySide6" not in sys.modules:
        try:
            import PySide6  # noqa: F401
        except ImportError:
            class _QObject:
                def __init__(self, *args, **kwargs):
                    pass

            class _StubMod(types.ModuleType):
                def __getattr__(self, name):
                    cls = type(name, (_QObject,), {})
                    setattr(self, name, cls)
                    return cls

            ps6 = types.ModuleType("PySide6")
            qtc = _StubMod("PySide6.QtCore")
            qtw = _StubMod("PySide6.QtWidgets")
            qtg = _StubMod("PySide6.QtGui")

            class _BoundSig:
                def __init__(self):
                    self._cbs = []

                def emit(self, *args, **kwargs):
                    for cb in list(self._cbs):
                        cb(*args, **kwargs)

                def connect(self, cb):
                    self._cbs.append(cb)

            class _SigDesc:
                def __init__(self, *args, **kwargs):
                    self._attr = None

                def __set_name__(self, owner, name):
                    self._attr = "_sig_" + name

                def __get__(self, obj, objtype=None):
                    if obj is None:
                        return self
                    sig = obj.__dict__.get(self._attr)
                    if sig is None:
                        sig = _BoundSig()
                        obj.__dict__[self._attr] = sig
                    return sig

            class _QThread(_QObject):
                def start(self):
                    pass

                def isRunning(self):
                    return False

                def wait(self, ms=0):
                    return True

            class _QTimer(_QObject):
                def __init__(self, *args, **kwargs):
                    self.timeout = _BoundSig()

                def setInterval(self, ms):
                    pass

                def setSingleShot(self, v):
                    pass

                def start(self, ms=None):
                    pass

                def stop(self):
                    pass

                def isActive(self):
                    return False

            qtc.QObject = _QObject  # type: ignore[attr-defined]
            qtc.QThread = _QThread  # type: ignore[attr-defined]
            qtc.QTimer = _QTimer  # type: ignore[attr-defined]
            qtc.Signal = _SigDesc  # type: ignore[attr-defined]
            qtc.Qt = types.SimpleNamespace(
                LeftButton=1, RightButton=2,
                ArrowCursor=0, SizeHorCursor=1, SizeVerCursor=2,
                SizeFDiagCursor=3, SizeBDiagCursor=4, OpenHandCursor=5,
                ClosedHandCursor=6, CrossCursor=7,
                KeepAspectRatio=1, SmoothTransformation=1,
                DockWidgetMovable=1, DockWidgetFloatable=2,
                RightDockWidgetArea=2,
                FramelessWindowHint=1, WindowStaysOnTopHint=2, Tool=4,
                WA_TranslucentBackground=1,
                Key_Escape=0x01000000,
                ItemIsUserCheckable=1, Checked=2, Unchecked=0,
                AlignCenter=0,
            )  # type: ignore[attr-defined]
            ps6.QtCore = qtc  # type: ignore[attr-defined]
            ps6.QtWidgets = qtw  # type: ignore[attr-defined]
            ps6.QtGui = qtg  # type: ignore[attr-defined]
            sys.modules["PySide6"] = ps6
            sys.modules["PySide6.QtCore"] = qtc
            sys.modules["PySide6.QtWidgets"] = qtw
            sys.modules["PySide6.QtGui"] = qtg

    for _opt in ("numpy", "cv2", "mss", "PIL", "PIL.Image", "serial", "serial.tools", "serial.tools.list_ports"):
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
                sys.modules[_opt] = _m

    if "app.ugp1.openssl_crypto" not in sys.modules:
        try:
            import app.ugp1.openssl_crypto  # noqa: F401
        except (ImportError, RuntimeError, OSError):
            _oc = types.ModuleType("app.ugp1.openssl_crypto")
            _oc.InvalidTag = type("InvalidTag", (Exception,), {})  # type: ignore[attr-defined]
            _oc.AESGCM = object  # type: ignore[attr-defined]
            _oc.Ed25519PublicKey = object  # type: ignore[attr-defined]
            _oc.X25519PublicKey = object  # type: ignore[attr-defined]
            _oc.X25519PrivateKey = object  # type: ignore[attr-defined]
            _oc.hkdf_sha256 = lambda *a, **kw: b"\x00" * 32  # type: ignore[attr-defined]
            sys.modules["app.ugp1.openssl_crypto"] = _oc


_install_headless_stubs()


# =====================================================================
# 1. Step 1: key_config / region_state / coords / notify / capture
# =====================================================================
def test_step1_core_utils() -> None:
    import app.key_config as kc
    import app.region_state as rs
    import app.coords as coords
    import app.notify as notify
    import app.capture as capture

    # key_config: NaN/Inf coercion + atomic save rejects NaN
    coerced = kc._coerce({
        "attack_stall_warn_s": float("nan"),
        "away_alert_after_s": float("inf"),
        "tolerance_px": float("nan"),
        "fullmap_enable_jump_grab": False,
    })
    assert math.isfinite(coerced["attack_stall_warn_s"])
    assert math.isfinite(coerced["away_alert_after_s"])
    assert coerced["tolerance_px"] == kc.DEFAULT_KEY_CONFIG["tolerance_px"]
    assert coerced["fullmap_enable_jump_grab"] is False

    # coords: NaN/Inf inputs return None instead of crashing
    assert coords.content_rect((0, 0, float("nan"), 100), (800, 600)) is None
    assert coords.screen_point_to_abs((float("inf"), 10), (0, 0, 800, 600), (800, 600)) is None
    assert coords.content_rect((10, 20, 800, 600), (800, 600)) == (10.0, 20.0, 800.0, 600.0)

    # region_state: finite check + non-dict JSON rejection + atomic publish
    assert rs._finite_floats((1, 2.5, float("nan"))) is None
    assert rs._finite_floats((1, 2.5, 3)) == [1.0, 2.5, 3.0]
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "region.json")
        with open(p, "w", encoding="utf-8") as fh:
            fh.write("[1, 2, 3]")
        api = rs.RegionAPI(path=p)
        bad_root = False
        try:
            api._read_raw()
        except rs.RegionError:
            bad_root = True
        assert bad_root, "RegionAPI._read_raw must reject non-dict JSON with RegionError"
        rs.publish_region((10, 20, 100, 80), reason="ok", path=p)
        snap = api.outer()
        assert snap is not None and snap.w == 100 and snap.h == 80
        # Non-finite region should not corrupt file with NaN JSON
        rs.publish_region((float("nan"), 0, 100, 80), reason="bad", path=p)
        raw_txt = open(p, encoding="utf-8").read()
        assert "NaN" not in raw_txt

    # notify: utf-8-sig BOM support in resolve_webhook + URL scheme allowlist in _send_webhook
    with tempfile.TemporaryDirectory() as td:
        good_file = os.path.join(td, "good.txt")
        with open(good_file, "w", encoding="utf-8-sig") as fh:
            fh.write("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc\n")
        orig_cand = notify.webhook_candidates
        orig_env = os.environ.pop("YSD_WECHAT_WEBHOOK", None)
        try:
            notify.webhook_candidates = lambda: [good_file]
            info = notify.resolve_webhook()
            assert info["url"] == "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc"
            assert info["source"] == "file" and info["path"] == good_file
        finally:
            notify.webhook_candidates = orig_cand
            if orig_env is not None:
                os.environ["YSD_WECHAT_WEBHOOK"] = orig_env
    rejected = False
    try:
        notify.WeChatNotifier._send_webhook("file:///etc/passwd", "hi", 5.0)
    except notify.NotifyError:
        rejected = True
    assert rejected, "_send_webhook must reject non-http/https schemes"

    # capture: ScreenCapturer closed guard prevents grabbing after close()
    cap = capture.ScreenCapturer.__new__(capture.ScreenCapturer)
    cap._closed = True
    cap._lock = threading.Lock()
    cap._local = threading.local()
    raised = False
    try:
        cap.grab((0, 0, 10, 10))
    except RuntimeError:
        raised = True
    assert raised, "ScreenCapturer.grab() must raise RuntimeError after close()"


# =====================================================================
# 2. Step 2: ugp1_bridge / secure_ipc / script_host / script_runner
# =====================================================================
def test_step2_ipc_host_runner() -> None:
    import app.ugp1_bridge as ugp1_bridge
    import app.ugp1.secure_ipc as secure_ipc
    import app.script_host as script_host
    import app.script_runner as script_runner

    # classify_connect_error catches ReadFile/WriteFile timeout
    msg1 = ugp1_bridge.classify_connect_error(
        secure_ipc.SecureIpcError("ReadFile timed out"), "connect")
    assert "握手超时" in msg1, f"unexpected message: {msg1}"
    msg2 = ugp1_bridge.classify_connect_error(
        secure_ipc.SecureIpcError("WriteFile timed out"), "read")
    assert "读帧超时" in msg2, f"unexpected message: {msg2}"

    # resolve_screen_point rejects NaN / Inf
    assert ugp1_bridge.resolve_screen_point({
        "screen_point": [float("nan"), 100]
    }) is None
    assert ugp1_bridge.resolve_screen_point({
        "screen_point": [float("inf"), 10],
    }) is None
    assert ugp1_bridge.resolve_screen_point({
        "screen_point": [120.4, 240.6]
    }) == (120, 241)

    # Ugp1Bridge._handle_frame resolves game_type fallback to _state_game_type on action frames
    bridge = ugp1_bridge.Ugp1Bridge(core=None)
    bridge._mouse_output = False
    bridge._mouse_forward = False
    bridge._main_forward_enabled = False
    recorded = []
    traj_calls = []
    bridge._write_um_state = lambda *a, **kw: recorded.append((a, kw))
    bridge._traj_ensure = lambda *a, **kw: traj_calls.append((a, kw))
    bridge._traj_append = lambda *a, **kw: None
    bridge._handle_frame(ugp1_bridge.MSG_ENCRYPTED_DATA, {"seq": 1, "running": True, "in_minigame": True, "game_type": "shapes"})
    bridge._handle_frame(ugp1_bridge.MSG_ENCRYPTED_DATA, {"seq": 2, "action": "move"})
    assert len(recorded) == 2
    assert recorded[-1][0][2]["game_type"] == "shapes"
    assert recorded[-1][0][2]["in_minigame"] is True
    assert len(traj_calls) >= 2, f"action frame with inherited game_type=shapes must trigger traj: {traj_calls}"

    # SecureIpcClient: post-decrypt seq update + non-dict JSON rejection
    cli = secure_ipc.SecureIpcClient("deadbeef" * 8)
    cli._connected = True
    cli._h_pipe = 1234
    cli._s2c_key = b"\x01" * 32
    cli._s2c_iv_salt = b"\x02" * 4
    cli._last_seq_id = 5
    orig_read = secure_ipc._read_raw_frame
    orig_aes = secure_ipc.AESGCM
    try:
        payload = (9).to_bytes(8, "little") + b"c" * 20
        secure_ipc._read_raw_frame = lambda h, deadline=None: (ugp1_bridge.MSG_ENCRYPTED_DATA, payload)

        # 1) Decryption failure must NOT advance _last_seq_id
        class _BadAes:
            def __init__(self, key):
                pass
            def decrypt(self, nonce, ct, aad):
                raise RuntimeError("bad tag")
        secure_ipc.AESGCM = _BadAes
        failed = False
        try:
            cli.read_frame(timeout_sec=0.1)
        except secure_ipc.AuthError:
            failed = True
        assert failed and cli._last_seq_id == 5

        # 2) Non-object JSON (list) rejected and _last_seq_id stays 5
        class _ListAes:
            def __init__(self, key):
                pass
            def decrypt(self, nonce, ct, aad):
                return b"[1, 2, 3]"
        secure_ipc.AESGCM = _ListAes
        failed_json = False
        try:
            cli.read_frame(timeout_sec=0.1)
        except secure_ipc.SecureIpcError:
            failed_json = True
        assert failed_json and cli._last_seq_id == 5

        # 3) Valid JSON dict advances _last_seq_id to 9
        class _OkAes:
            def __init__(self, key):
                pass
            def decrypt(self, nonce, ct, aad):
                return b'{"ok": true}'
        secure_ipc.AESGCM = _OkAes
        mt, obj = cli.read_frame(timeout_sec=0.1)
        assert mt == ugp1_bridge.MSG_ENCRYPTED_DATA and obj == {"ok": True} and cli._last_seq_id == 9
    finally:
        secure_ipc._read_raw_frame = orig_read
        secure_ipc.AESGCM = orig_aes

    # script_host: _watch_stdin_commands stop_on_eof semantics
    stops = []
    script_host._watch_stdin_commands(
        lambda: stops.append("eof_stop"),
        lambda: None,
        lambda _: None,
        stream=io.StringIO(""),
        stop_on_eof=True,
    )
    assert stops == ["eof_stop"]

    stops2 = []
    script_host._watch_stdin_commands(
        lambda: stops2.append("should_not_stop"),
        lambda: None,
        lambda _: None,
        stream=io.StringIO(""),
        stop_on_eof=False,
    )
    assert stops2 == []

    # script_runner: wait_for_key respects stop_requested promptly
    stop_ev = threading.Event()
    stop_ev.set()
    api = script_runner.ScriptInputAPI(
        core=None, monitor=None, stop_event=stop_ev, log_fn=lambda _: None
    )
    stopped = False
    try:
        api.input_state.wait_for_key("a", timeout=5.0)
    except script_runner.ScriptStopped:
        stopped = True
    assert stopped, "wait_for_key must raise ScriptStopped when stop_event is set"


# =====================================================================
# 3. Step 3: minimap_align / minimap_reference / main_window_patrol
# =====================================================================
def test_step3_minimap_and_ui() -> None:
    import app.minimap_align as ma
    import app.minimap_reference as mr
    import app.main_window_patrol as mwp

    # ScrollAligner: dot_local=None clears samples; CLAMP_SPAN_S rejects monotonic drift
    sa = ma.ScrollAligner()
    sa.set_platform_layers([(40.0, [(0.0, 200.0)])])
    box = (0, 0, 100, 50)
    # 1) Feed NaN -> ignored cleanly
    st0 = types.SimpleNamespace(offset=[0.0, 0.0], conf=0.9)
    sa.update(box, (float("nan"), 10.0), (100.0, 50.0), (200.0, 50.0), st0, now=1.0)
    assert sa._samples == []
    # 2) Feed drifting samples (off_x moves 2px per step > CLAMP_MAP_PX) -> must NOT false-clamp
    for i in range(6):
        st_i = types.SimpleNamespace(offset=[float(i * 2.0), 0.0], conf=0.9)
        sa.update(box, (10.0 + i * 1.5, 40.0), (100.0, 50.0), (200.0, 50.0), st_i, now=1.0 + i * 0.2)
    assert sa.edge == 0, f"drifting ox should not false-clamp, got edge={sa.edge}"
    assert len(sa._samples) > 0
    # 3) dot_local=None clears stale samples
    sa.update(box, None, (100.0, 50.0), (200.0, 50.0), st0, now=3.0)
    assert sa._samples == []

    # MinimapReference.locate: +1px jitter prepared crop slices/falls back cleanly without mismatch
    class _FakeArr:
        def __init__(self, shape):
            self.shape = shape
            self.size = shape[0] * shape[1] if len(shape) >= 2 else 0

        def __getitem__(self, sl):
            if isinstance(sl, tuple) and len(sl) == 2:
                ys, xs = sl
                h = (ys.stop if ys.stop is not None else self.shape[0]) - (ys.start or 0)
                w = (xs.stop if xs.stop is not None else self.shape[1]) - (xs.start or 0)
                return _FakeArr((h, w) + self.shape[2:])
            return self

        def __setitem__(self, key, val):
            pass

        def __gt__(self, other):
            return self

        def astype(self, _dt):
            return self

        def sum(self):
            return float(self.size)

        def copy(self):
            return _FakeArr(self.shape)

        def max(self):
            return 0.2

    class _FakeCv2:
        TM_CCORR_NORMED = 3

        def matchTemplate(self, img, tmpl, method, mask=None):
            assert tmpl.shape[:2] == (40, 80), f"bad tmpl shape: {tmpl.shape}"
            assert mask.shape[:2] == (40, 80), f"bad mask shape: {mask.shape}"
            return _FakeArr((img.shape[0] - tmpl.shape[0] + 1,
                             img.shape[1] - tmpl.shape[1] + 1))

        def minMaxLoc(self, res):
            return (0.0, 0.95, (0, 0), (12, 8))

    orig_cv2 = mr.cv2
    orig_np = mr.np
    orig_tp = mr._terrain_pair
    orig_sub = mr._sub
    orig_sub_y = mr._sub_y
    try:
        mr.cv2 = _FakeCv2()
        mr.np = types.SimpleNamespace(
            float32=float, nan_to_num=lambda a, **kw: a
        )
        mr._terrain_pair = lambda rgb: (_FakeArr(rgb.shape[:2]), _FakeArr(rgb.shape[:2]))
        mr._sub = lambda res, x, y: 0.0
        mr._sub_y = lambda res, x, y: 0.0
        ref = mr.MinimapReference.__new__(mr.MinimapReference)
        ref.gray = _FakeArr((100, 200))
        ref.rgb = _FakeArr((100, 200, 3))
        ref.box_w = 80
        ref.box_h = 40
        ref.origin = (0.0, 0.0)
        # Case A: crop (41, 81, 3) (+1px jitter), prepared (41, 81) -> sliced to (40, 80)
        res_a = ref.locate(
            _FakeArr((41, 81, 3)),
            prepared=(_FakeArr((41, 81)), _FakeArr((41, 81))),
        )
        assert res_a is not None and res_a["x"] == 12.0 and res_a["y"] == 8.0
        # Case B: prepared has mismatched smaller shape (30, 30) -> falls back to _terrain_pair(sub_rgb)
        res_b = ref.locate(
            _FakeArr((41, 81, 3)),
            prepared=(_FakeArr((30, 30)), _FakeArr((30, 30))),
        )
        assert res_b is not None and res_b["x"] == 12.0 and res_b["y"] == 8.0
    finally:
        mr.cv2 = orig_cv2
        mr.np = orig_np
        mr._terrain_pair = orig_tp
        mr._sub = orig_sub
        mr._sub_y = orig_sub_y

    # main_window_patrol: _on_fullmap_edge_toggle calls _save_key_config_now
    saved = []

    class _DummyHost(mwp.FullmapPatrolMixin):
        def _save_key_config_now(self):
            saved.append(True)

    host = _DummyHost()
    host._on_fullmap_edge_toggle()
    assert saved == [True]

    # _canvas_topology_payload clamps mag & handles nodes=None
    host._fullmap_canvas_dock = None
    dummy_graph = types.SimpleNamespace(
        nodes=None, ladders=[], map_id="30000"
    )
    payload = host._canvas_topology_payload(
        dummy_graph, types.SimpleNamespace(magnification=99, center_x=0.0, center_y=0.0)
    )
    assert payload is not None
    assert payload["coord_meta"]["k"] == float(1 << 16)
    assert payload["nodes"] == []


# =====================================================================
# 4. Step 4: fullmap_graph & fullmap_scroll
# =====================================================================
def test_step4_fullmap_graph_and_scroll() -> None:
    import fullmap_graph as fg
    import fullmap_scroll as fs

    # map_id=0 normalization & candidates
    assert fg.normalize_map_id(0) == "0"
    assert fg.normalize_map_id("00000") == "0"
    assert "0.json" in fg.map_id_filename_candidates(0)

    # WorldRoutePlanner normalizes map IDs
    wp = fg.WorldRoutePlanner()
    wp.add_edge("00030000", "00030001", {"name": "p1", "pt": 2, "x": 100.0, "y": 200.0})
    route = wp.find_path("30000", "30001")
    assert route is not None and len(route) == 1

    # _merge_platform_pairs runs BEFORE _merge_short_platforms
    # Node 1 (0..100) and short Node 2 (130..165, 35px < short threshold, gap 30 > merge_gap 20)
    # are explicitly paired in PLATFORM_MERGE_PAIRS["99901"] = [(1, 2)].
    # Running _merge_platform_pairs before _merge_short_platforms merges them into [0..165] instead of
    # losing/renumbering Node 2 first!
    raw = {
        "map_id": "99901",
        "footholds": [
            {"id": 1, "x1": 0, "y1": 200, "x2": 100, "y2": 200, "prev": 0, "next": 0},
            {"id": 2, "x1": 130, "y1": 200, "x2": 165, "y2": 200, "prev": 0, "next": 0},
            {"id": 3, "x1": 0, "y1": 350, "x2": 300, "y2": 350, "prev": 0, "next": 0},
        ],
        "ladders": [],
        "portals": [],
    }
    fg.PLATFORM_MERGE_PAIRS["99901"] = [(1, 2)]
    try:
        builder = fg.PlatformGraphBuilder(merge_short_platforms=True)
        g = builder.build(raw)
        top_nodes = [n for n in g.nodes.values() if abs(n.y - 200.0) < 5.0]
        assert len(top_nodes) == 1 and top_nodes[0].x_min == 0.0 and top_nodes[0].x_max == 165.0
    finally:
        fg.PLATFORM_MERGE_PAIRS.pop("99901", None)

    # _landing_on_raw rejects underside hits of steep ramps where relative downward velocity <= 0
    b2 = fg.PlatformGraphBuilder()
    ramp = {"x1": 100.0, "y1": 120.0, "x2": 220.0, "y2": 360.0}  # slope = +2.0
    hit = b2._landing_on_raw(100.0, 200.0, ramp, +1)
    if hit is not None:
        _lx, _ly, t_hit, _margin = hit
        if t_hit <= fg.JUMP_MAX_AIR_S + 1e-6:
            vy_rel = fg.JUMP_VY0 + fg.JUMP_G * t_hit - (+1) * fg.JUMP_VX * 2.0
            assert vy_rel > 0.0, f"landed from underside of ramp: vy_rel={vy_rel}"

    # Walk-touching adjacent platforms must NOT emit redundant natural drop on touching side
    raw_walk = {
        "map_id": "99999",
        "footholds": [
            {"id": 1, "x1": 0, "y1": 200, "x2": 100, "y2": 200, "prev": 0, "next": 0},
            {"id": 2, "x1": 100, "y1": 200, "x2": 200, "y2": 240, "prev": 0, "next": 0},
            {"id": 3, "x1": 0, "y1": 400, "x2": 300, "y2": 400, "prev": 0, "next": 0},
        ],
        "ladders": [],
        "portals": [],
    }
    gw = fg.PlatformGraphBuilder(merge_short_platforms=False).build(raw_walk)
    p0 = [n.id for n in gw.nodes.values() if n.x_min == 0.0 and n.x_max == 100.0][0]
    p2 = [n.id for n in gw.nodes.values() if abs(n.y - 400.0) < 1.0][0]
    walk_edges = [e for e in gw.get_outgoing_edges(p0) if e.action == fg.ACT_WALK_RIGHT]
    assert walk_edges, "expected walk-touch right edge between p0 and sloped ramp"
    drop_edges = [
        e for e in gw.get_outgoing_edges(p0)
        if e.to_id == p2 and e.action == fg.ACT_WALK_RIGHT_DROP
    ]
    assert not drop_edges, f"walk-touch side should not emit drop edge: {drop_edges}"

    # fullmap_scroll: magnification=0 valid, NaN rejected
    meta0 = fs.MinimapMeta(width=200.0, height=100.0, center_x=100.0, center_y=50.0, magnification=0)
    assert meta0.magnification == 0 and meta0.canvas_size == (200.0, 100.0)
    bad_meta = False
    try:
        fs.MinimapMeta(width=float("nan"), height=100.0, center_x=0.0, center_y=0.0, magnification=4)
    except ValueError:
        bad_meta = True
    assert bad_meta
    res_nan = fs.local_to_world(meta0, float("nan"), 10.0, (200.0, 100.0))
    assert res_nan["ok"] is False and res_nan["world_x"] is None and res_nan["world_y"] is None
    assert fs.snap_to_foothold([], float("nan"), 10.0) is None


# =====================================================================
# 5. Step 5: fullmap_tracking / fullmap_combat / fullmap_p9
# =====================================================================
def test_step5_tracking_combat_p9() -> None:
    import fullmap_tracking as ft
    import fullmap_combat as fc
    import fullmap_p9 as fp9

    # FacingArbiter: lock(None) locks current facing and clears lock_value on expiry
    fa = ft.FacingArbiter()
    assert fa.update(left_score=0.9, right_score=0.0, now=9.0) == "left"
    fa.lock(None, now=10.0, duration=0.5)
    assert fa.lock_value == "left"
    assert fa.update(left_score=0.0, right_score=0.9, now=10.2) == "left"
    assert fa.update(left_score=0.0, right_score=0.9, now=10.6) == "right"
    assert fa.lock_value is None

    # MonsterTracker: true elapsed age pruning (even though predict caps kinematics at 0.5s)
    mt = ft.MonsterTracker(buffer_s=0.8)
    mt.update([{"bbox": (100, 100, 140, 140)}], ts=10.0)
    assert len(mt.tracks) == 1
    mt.update([], ts=10.4)
    assert len(mt.tracks) == 1
    mt.update([], ts=11.0)  # true dt=1.0s > buffer_s=0.8s -> must prune!
    assert len(mt.tracks) == 0, f"stale track not pruned: {mt.tracks}"

    # directional_attack_box: None reach handled safely, negative values clamped
    box = ft.directional_attack_box((100, 100, 140, 160), "right", reach=None, behind_x=-10)
    assert box[0] <= box[2] and box[1] <= box[3]

    # fullmap_combat: exact scanline never overflows legal_bounds & keeps original indices
    plan = fc.scanline_stand([500.0, 100.0, 120.0], radius=50.0,
                             legal_bounds=(95.0, 105.0), current_x=100.0)
    assert 95.0 <= plan.x <= 105.0
    assert 1 in plan.covered and 2 in plan.covered and 0 not in plan.covered

    # CombatBrain: outside_bounds pulls back unconditionally + now=0.0 empty_for works
    brain = fc.CombatBrain(radius=60.0)
    dec = brain.update(now=1.0, current_x=110.0, current_y=200.0,
                       platform_bounds=(100.0, 300.0),
                       monsters=[{"x": 130.0, "y": 200.0}])
    assert dec.action == "engage" and dec.reason == "cliff_or_fence_pullback"
    assert dec.target_x is not None and 125.0 <= dec.target_x <= 275.0
    brain2 = fc.CombatBrain(radius=60.0, clear_confirm_s=0.25, camp_delay_s=1.0)
    d0 = brain2.update(now=0.0, current_x=150.0, current_y=200.0,
                       platform_bounds=(100.0, 300.0), monsters=[])
    d1 = brain2.update(now=2.5, current_x=150.0, current_y=200.0,
                       platform_bounds=(100.0, 300.0), monsters=[])
    assert brain2.empty_since == 0.0 and d0.action == "idle" and d1.action == "camp"

    # LootPlanner: keyless drop confirm uses shared _drop_key
    lp = fc.LootPlanner(pickup_radius_px=40.0)
    drop_item = {"x": 200.0, "y": 300.0}
    key_id = lp._drop_key(drop_item)
    lp.note_attempt(drop_item, now=1.0)
    assert lp.confirm(key_id, []) is True

    # P9Coordinator: screen_valid=False skipped; loot_enabled=False does not confirm
    p9 = fp9.P9Coordinator()
    bad_det = types.SimpleNamespace(
        name="item_gold", screen_center=(100.0, 200.0), screen_valid=False, conf=0.9
    )
    good_det = types.SimpleNamespace(
        name="item_gold", screen_center=(150.0, 200.0), screen_valid=True, conf=0.9
    )
    drops = p9.extract_drops([bad_det, good_det], prefixes="item_")
    assert len(drops) == 1 and drops[0]["x"] == 150.0

    # loot_enabled=False must NOT invoke loot.confirm; loot_enabled=True does
    confirm_calls = []
    orig_confirm = p9.loot.confirm

    def _spy_confirm(tid, dr):
        confirm_calls.append(tid)
        return orig_confirm(tid, dr)

    p9.loot.confirm = _spy_confirm
    p9._active_loot_id = "item_gold@160"
    p9.arbitrate(now=1.5, player_x=150.0, drops=[], loot_enabled=False)
    assert confirm_calls == [], f"loot.confirm should not run when loot_enabled=False: {confirm_calls}"
    p9._active_loot_id = "item_gold@160"
    p9.arbitrate(now=1.6, player_x=150.0, drops=[], loot_enabled=True)
    assert confirm_calls == ["item_gold@160"]

    # publish_patrol_path seeds from_id when cur_pid is None & handles last_at=0.0
    with tempfile.TemporaryDirectory() as td:
        st: dict = {"_patrol_path_at": 0.0}
        fsm = types.SimpleNamespace(
            state="EXECUTE",
            edge=types.SimpleNamespace(from_id=7, to_id=9, action="walk"),
            path=[types.SimpleNamespace(from_id=7, to_id=9, action="walk")],
            saved_path=[],
            route_idx=0,
            patrol_order=[7, 9],
        )
        orig_bak = os.environ.get("YSD_JSON_BACKUP")
        os.environ["YSD_JSON_BACKUP"] = "1"
        try:
            fp9.publish_patrol_path(st, fsm, cur_pid=None, out_dir=td)
            out_path = os.path.join(td, "patrol_path.json")
            assert os.path.exists(out_path)
            data = json.loads(open(out_path, encoding="utf-8").read())
            assert data["path"] == [7, 9]
        finally:
            if orig_bak is None:
                os.environ.pop("YSD_JSON_BACKUP", None)
            else:
                os.environ["YSD_JSON_BACKUP"] = orig_bak
            try:
                from app import shm_ipc as _shm_ipc
                _shm_ipc.close_all()
            except Exception:
                pass


# =====================================================================
# 6 & 7. Step 6: demo_follow_me core/config/guard/loot/combat_ext1
# =====================================================================
def _load_demo_namespace() -> dict:
    """加载 demo_follow_me 语义模块到独立命名空间，避免污染全局。"""
    ns: dict = {
        "__file__": os.path.join(EX_DIR, "demo_follow_me.py"),
        "__name__": "_wave3_demo_test_ns",
        "log": lambda msg: None,
        "sleep": lambda s: None,
        "kb": types.SimpleNamespace(
            down=lambda k: None, up=lambda k: None, release_all_keys=lambda: None
        ),
        "ms": types.SimpleNamespace(click=lambda *a, **kw: None),
        "screen": types.SimpleNamespace(),
        "wechat": types.SimpleNamespace(send=lambda *a, **kw: None),
    }
    for fname in (
        "demo_follow_me_config.py",
        "demo_follow_me_core.py",
        "demo_follow_me_vision.py",
        "demo_follow_me_minimap.py",
        "demo_follow_me_guard.py",
        "demo_follow_me_loot.py",
        "demo_follow_me_combat_ext1.py",
    ):
        fpath = os.path.join(EX_DIR, fname)
        code = compile(open(fpath, encoding="utf-8").read(), fpath, "exec")
        exec(code, ns)
        if fname == "demo_follow_me_config.py":
            # 无头环境无真实 OpenCV/NumPy，避免导入 demo_follow_me_core 时绘制星形模板
            ns["_realme_star_make_tpl"] = lambda *a, **kw: None
    return ns


def test_step6_demo_guard_loot_config() -> None:
    ns = _load_demo_namespace()

    # core defaults & _resolve_runtime_dir
    assert ns["CONFIG"]["away_alert_after_s"] == 300.0
    ns["um_state_path"] = "/tmp/custom_runtime/um_state.json"
    assert ns["_resolve_runtime_dir"]() == "/tmp/custom_runtime"

    # config: fullmap edge bools & jc_result_esc_hold_ms + _um_press_esc finally cleanup
    cfg_orig = dict(ns["CONFIG"])
    orig_kc_env = os.environ.get("YSD_KEY_CONFIG")
    try:
        with tempfile.TemporaryDirectory() as td:
            kc_path = os.path.join(td, "key_config.json")
            with open(kc_path, "w", encoding="utf-8") as fh:
                json.dump({
                    "fullmap_enable_jump_grab": False,
                    "fullmap_enable_rope_jump": "false",
                    "fullmap_enable_long_drop": 0,
                    "jc_result_esc_hold_ms": [45, 55],
                }, fh)
            os.environ["YSD_KEY_CONFIG"] = kc_path
            ns["_apply_external_key_config"]()
        assert ns["CONFIG"]["fullmap_enable_jump_grab"] is False
        assert ns["CONFIG"]["fullmap_enable_rope_jump"] is False
        assert ns["CONFIG"]["fullmap_enable_long_drop"] is False
        assert ns["CONFIG"]["jc_result_esc_hold_ms"] == (45.0, 55.0)

        # Verify _um_press_esc honors jc_result_esc_hold_ms & releases ESC on BaseException
        events = []
        ns["kb"] = types.SimpleNamespace(
            down=lambda k: events.append(("down", k)),
            up=lambda k: events.append(("up", k)),
        )
        ns["sleep"] = lambda s: events.append(("sleep", s))
        ok = ns["_um_press_esc"]()
        assert ok is True
        slept = [v for k, v in events if k == "sleep"][0]
        assert 0.044 <= slept <= 0.056, f"ESC hold did not honor config: {slept}"
        assert ("down", "esc") in events and ("up", "esc") in events

        class _HardStop(BaseException):
            pass

        events.clear()

        def _abort_sleep(s):
            raise _HardStop()

        ns["sleep"] = _abort_sleep
        caught = False
        try:
            ns["_um_press_esc"]()
        except _HardStop:
            caught = True
        assert caught and events == [("down", "esc"), ("up", "esc")]
    finally:
        ns["CONFIG"].clear()
        ns["CONFIG"].update(cfg_orig)
        ns["sleep"] = lambda s: None
        if orig_kc_env is None:
            os.environ.pop("YSD_KEY_CONFIG", None)
        else:
            os.environ["YSD_KEY_CONFIG"] = orig_kc_env

    # guard: _ptr_client_rect rejects NaN
    assert ns["_ptr_client_rect"]({"client_rect": [0, 0, float("nan"), 100]}) is None
    assert ns["_ptr_client_rect"]({"client_rect": [1, 2, 100, 80]}) == (1.0, 2.0, 100.0, 80.0)

    # guard: _jz_alert_scan accepts source="lkvm" & deduplicates absent by snap.seq
    ns["_jc_webhook_url"] = lambda: ""
    ns["_outer_class_dets"] = lambda snap, cls, lim: list(getattr(snap, "hits", []))
    st_jz: dict = {}
    snap_hit = types.SimpleNamespace(
        source="lkvm", seq=1,
        hits=[types.SimpleNamespace(name="jz_scroll", conf=0.9)],
    )
    ns["_jz_alert_scan"](snap_hit, st_jz)
    assert st_jz.get("jz_active") is True
    # Two polls of same seq=2 with no hits must count as only 1 absent frame!
    snap_miss_2 = types.SimpleNamespace(source="lkvm", seq=2, hits=[])
    ns["_jz_alert_scan"](snap_miss_2, st_jz)
    ns["_jz_alert_scan"](snap_miss_2, st_jz)
    assert st_jz["jz_absent"] == 1 and st_jz["jz_active"] is True
    # New seq=3 clears jz_active
    snap_miss_3 = types.SimpleNamespace(source="lkvm", seq=3, hits=[])
    ns["_jz_alert_scan"](snap_miss_3, st_jz)
    assert st_jz["jz_absent"] == 2 and st_jz["jz_active"] is False

    # guard: _away_alert_tick pauses timer when on_rope=True without resetting away_since
    mm_away = types.SimpleNamespace(me={"cx": 10.0, "cy": 20.0, "stale": False})
    settings_sz = {"safe_zones": [{"x": 50, "y": 15, "w": 40, "h": 10}]}
    st_away: dict = {}
    ns["_away_alert_tick"](st_away, mm_away, settings_sz, "dual_layer", now=100.0, on_rope=False)
    assert st_away.get("away_since") == 100.0
    # Hanging on rope for 20s must neither alert nor clear away_since
    ns["_away_alert_tick"](st_away, mm_away, settings_sz, "dual_layer", now=120.0, on_rope=True)
    assert st_away.get("away_since") == 100.0 and st_away.get("away_inside_since") is None

    # guard: _dl_layer rejects NaN & classifies by Y midpoint on asymmetric 3-zone map
    assert ns["_dl_layer"](float("nan"), [], []) is None
    zones_asym = [
        {"x": 0, "y": 10, "w": 50, "h": 4},   # mid=12 (upper)
        {"x": 60, "y": 12, "w": 50, "h": 4},  # mid=14 (upper!)
        {"x": 0, "y": 80, "w": 100, "h": 4},  # mid=82 (lower)
    ]
    # Zone index 1 (mid=14) is strictly above midpoint (47) -> MUST be "upper"!
    assert ns["_dl_layer"](14.0, zones_asym, []) == "upper"
    assert ns["_dl_layer"](82.0, zones_asym, []) == "lower"

    # loot: _dl_drop_list rejects missing x/y & NaN
    drops = ns["_dl_drop_list"]({
        "drop_points": [
            {"x": None, "y": 10},
            {"x": float("nan"), "y": 10},
            {"x": 30, "y": 40},
            [50, 60],
        ]
    })
    assert drops == [{"x": 30.0, "y": 40.0}, {"x": 50.0, "y": 60.0}]

    # loot: _drop_nowhere_shift picks current-layer safe zone center
    st_dn: dict = {}
    ns["_dl_rope_metrics"] = lambda r: r
    sz_two = [
        {"x": 10, "y": 20, "w": 20, "h": 10},   # upper layer center = 20 (LEFT of me_cx=40)
        {"x": 38, "y": 80, "w": 10, "h": 10},   # lower layer center = 43 (closer horizontally, RIGHT)
    ]
    took = ns["_drop_nowhere_shift"](
        st_dn, [{"x": 40.0, "top": 18.0, "bot": 80.0}],
        sz_two, me_cx=40.0, me_cy=22.0, layer="upper", now=10.0,
    )
    assert took is True and st_dn["dl_drop_shift_dir"] == "left"


def test_step6_combat_ext1_fsm() -> None:
    ns = _load_demo_namespace()

    # Stub helper hooks called by _dual_layer_tick
    z_events = []
    dir_events = []
    ns["_dl_release_dirs"] = lambda st: dir_events.append("rel_dirs")
    ns["_release_inputs"] = lambda st, reason: dir_events.append(("rel_in", reason))
    ns["_release_dir"] = lambda st, reason: None
    ns["_dl_dir_down"] = lambda st, d: dir_events.append(("down", d))
    ns["_dl_dir_up"] = lambda st, d: dir_events.append(("up", d))
    ns["_z_release"] = lambda st, reason: z_events.append(("up", reason))
    ns["_attack_key_hold"] = lambda st: z_events.append(("hold",))
    ns["_update_realme_facing_model"] = lambda st, snap: None
    ns["_realme_prior_filter"] = lambda *a, **kw: None
    ns["_outer_class_dets"] = lambda *a, **kw: []
    ns["_dl_rope_list"] = lambda settings: list(settings.get("ropes") or [])
    ns["_dl_tp_list"] = lambda settings: list(settings.get("tps") or [])
    ns["_dl_rope_metrics"] = lambda r: r
    ns["_dl_rope_region"] = lambda cx, cy, h, rx, top, bot, tol: (
        "above" if cy < top else ("below" if cy > bot else "climbing")
    )
    ns["_dl_update_layer"] = lambda st, raw, mm: raw
    ns["_dl_block_failed_connector"] = lambda st, kind, now: ""
    ns["_ml_levels"] = lambda settings, drops, ropes, tps: [
        {"id": 0, "y_min": 10.0, "y_max": 25.0},
        {"id": 1, "y_min": 50.0, "y_max": 70.0},
    ]
    ns["_ml_level_of"] = lambda cy, lvls: (
        0 if cy <= 35.0 else 1
    )
    ns["_jit_s"] = lambda st, name, val, default=0.0, seed=None: (
        float(val[0]) if isinstance(val, (list, tuple)) and val else float(val or default)
    )
    ns["_attack_probe"] = lambda snap, st, mm, allow: (False, "", None, None, {})

    settings = {
        "ropes": [{"x": 50.0, "top": 20.0, "bot": 60.0}],
        "safe_zones": [
            {"x": 10.0, "y": 15.0, "w": 80.0, "h": 10.0},
            {"x": 10.0, "y": 55.0, "w": 80.0, "h": 10.0},
        ],
    }

    # 1) NaN me coordinates abort cleanly without crashing
    st_nan: dict = {"dl_phase": "IDLE"}
    mm_nan = types.SimpleNamespace(me={"cx": float("nan"), "cy": 20.0, "h": 6.0}, seq=1)
    ns["_dual_layer_tick"](st_nan, None, mm_nan, settings)
    assert any(isinstance(e, tuple) and e[0] == "rel_in" for e in dir_events)

    # 2) _dl_prepare_rope_grab preserves backoff for same rope, resets on different rope
    st_rope: dict = {}
    ns["_dl_prepare_rope_grab"](st_rope, 50.0, 20.0, 60.0)
    st_rope["dl_grab_cycle"] = 2
    st_rope["dl_grab_backoff_count"] = 1
    ns["_dl_prepare_rope_grab"](st_rope, 50.0, 20.0, 60.0)
    assert st_rope["dl_grab_cycle"] == 2 and st_rope["dl_grab_backoff_count"] == 1
    ns["_dl_prepare_rope_grab"](st_rope, 80.0, 20.0, 60.0)
    assert st_rope["dl_grab_cycle"] == 0 and st_rope["dl_grab_backoff_count"] == 0

    # 3) ALIGN with dl_drop_no_rope=True (top_y becomes None) MUST NOT skip stability on frame 1
    #    AND must NOT hold attack key when _attack_probe returns False
    z_events.clear()
    t0 = time.monotonic()
    st_align: dict = {
        "dl_phase": "ALIGN",
        "dl_phase_enter_at": t0,
        "dl_drop_no_rope": True,
        "dl_switch_from_y": 20.0,
        "dl_transition_dir": "down",
    }
    mm_drop = types.SimpleNamespace(me={"cx": 50.0, "cy": 60.0, "h": 6.0}, seq=10)
    ns["_dual_layer_tick"](st_align, None, mm_drop, settings, mode="dual_layer")
    assert st_align["dl_phase"] == "ALIGN", "ALIGN must wait for Y stability even when top_y is None"
    assert ("hold",) not in z_events, "ALIGN must not blindly hold attack key without monsters"

    # 4) multi_layer ALIGN uses live _ml_level_of(me_cy) rather than 0.5s-lagged ml_level
    st_ml: dict = {
        "dl_phase": "ALIGN",
        "dl_phase_enter_at": t0,
        "dl_drop_no_rope": True,
        "dl_switch_from_y": 20.0,  # level 0
        "dl_transition_dir": "down",
        "ml_level": 0,             # lagged old level!
        "dl_align_samples": [
            (("seq", 1), t0 - 0.7, 60.0),
            (("seq", 2), t0 - 0.45, 60.0),
            (("seq", 3), t0 - 0.2, 60.0),
        ],
    }
    mm_ml = types.SimpleNamespace(me={"cx": 50.0, "cy": 60.0, "h": 6.0}, seq=4)
    ns["_dual_layer_tick"](st_ml, None, mm_ml, settings, mode="multi_layer")
    assert st_ml["dl_phase"] == "IDLE", f"multi_layer ALIGN misclassified live drop as fake: {st_ml}"
    assert st_ml["ml_level"] == 1, f"ml_level should sync to 1, got {st_ml.get('ml_level')}"

    # 5) JUMP_SWITCH_DOWN minimap top-reach fallback transitions to ALIGN without saw_mid
    st_top: dict = {
        "dl_phase": "JUMP_SWITCH_DOWN",
        "dl_phase_enter_at": t0,
        "dl_climb_latched": True,
        "dl_climb_saw_mid": False,
        "dl_active_rope": {"x": 50.0, "top": 20.0, "bot": 60.0},
        "dl_switch_from_y": 60.0,
        "dl_top_reach_since": t0 - 0.5,
        "dl_rope_still_since": t0,
        "dl_rope_still_y": 20.5,
        "dl_climb_seen_x": 50.0,
    }
    mm_top = types.SimpleNamespace(me={"cx": 50.0, "cy": 20.5, "h": 6.0}, seq=20)
    ns["_dual_layer_tick"](st_top, None, mm_top, settings, mode="dual_layer")
    assert st_top["dl_phase"] == "ALIGN", f"minimap top fallback failed: phase={st_top['dl_phase']}"
    assert st_top["dl_climb_latched"] is False


def main() -> None:
    tests = [
        ("Step 1: key_config / region_state / coords / notify / capture", test_step1_core_utils),
        ("Step 2: ugp1_bridge / secure_ipc / script_host / script_runner", test_step2_ipc_host_runner),
        ("Step 3: minimap_align / minimap_reference / main_window_patrol", test_step3_minimap_and_ui),
        ("Step 4: fullmap_graph / fullmap_scroll", test_step4_fullmap_graph_and_scroll),
        ("Step 5: fullmap_tracking / fullmap_combat / fullmap_p9", test_step5_tracking_combat_p9),
        ("Step 6a: demo_follow_me core / config / guard / loot", test_step6_demo_guard_loot_config),
        ("Step 6b: demo_follow_me_combat_ext1 FSM", test_step6_combat_ext1_fsm),
    ]
    for name, fn in tests:
        fn()
        print(f"[PASS] {name}")
    print(f"ALL WAVE 3 REGRESSION TESTS PASSED ({len(tests)}/{len(tests)}).")


if __name__ == "__main__":
    main()
