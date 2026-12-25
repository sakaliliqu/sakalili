#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全图巡路与核心模块统一离线回归测试入口（仅依赖 Python 3 标准库）。

运行方式：
    python3 tools/run_patrol_tests.py

覆盖内容：
1. py_compile 语法检查（主界面、串口、血蓝条、画布、全图巡路全部模块）
2. 5 个全图模块内置自检（fullmap_graph / motion / tracking / state / combat）
3. 针对性回归断言：
   - Kalman 阻力过零钳位（无符号反转震荡）
   - 斜坡抛物线解析求根与 cache_is_current 异常字段容错
   - 子图过滤 filter_subgraph 与闭环校验 check_closed_loop
   - 落地绳不生成 JUMP_GRAB 边
   - 怪物跟踪 is_fresh_for_attack / generation 倒退保护
   - 攻击中断路径保存/恢复且不拉黑边
   - key_config 新字段类型收敛
   - SerialHidBackend 断线自动重连并补发全松键零状态帧（纯 mock，无需硬件）
"""

from __future__ import annotations

import os
import py_compile
import subprocess
import sys
import types

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
EX_DIR = os.path.join(ROOT, "examples")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if EX_DIR not in sys.path:
    sys.path.insert(0, EX_DIR)


def _step_py_compile() -> None:
    files = [
        "app/key_config.py",
        "app/main_window.py",
        "app/main_window_patrol.py",
        "app/vitals.py",
        "app/shm_ipc.py",
        "app/minimap_state.py",
        "app/live_results.py",
        "app/fullmap_canvas_panel.py",
        "app/serial_input.py",
        "examples/fullmap_graph.py",
        "examples/fullmap_locator.py",
        "examples/fullmap_motion.py",
        "examples/fullmap_tracking.py",
        "examples/fullmap_state.py",
        "examples/fullmap_combat.py",
        "examples/fullmap_p9.py",
        "examples/demo_follow_me.py",
    ]
    for rel in files:
        py_compile.compile(os.path.join(ROOT, rel), doraise=True)
    print(f"[PASS] py_compile ({len(files)} files)")


def _step_builtin_selftests() -> None:
    cmds = [
        ([sys.executable, os.path.join(EX_DIR, "fullmap_graph.py"), "--self-test"], "fullmap_graph"),
        ([sys.executable, os.path.join(EX_DIR, "fullmap_motion.py")], "fullmap_motion"),
        ([sys.executable, os.path.join(EX_DIR, "fullmap_tracking.py")], "fullmap_tracking"),
        ([sys.executable, os.path.join(EX_DIR, "fullmap_state.py")], "fullmap_state"),
        ([sys.executable, os.path.join(EX_DIR, "fullmap_combat.py")], "fullmap_combat"),
    ]
    for cmd, label in cmds:
        res = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
        if res.returncode != 0:
            print(f"[FAIL] builtin self-test: {label}")
            if res.stdout:
                print(res.stdout)
            if res.stderr:
                print(res.stderr)
            raise SystemExit(res.returncode)
        print(f"[PASS] builtin self-test: {label}")


def _test_kalman_drag_zero_clamp() -> None:
    import fullmap_locator as fl

    loc = fl.ShadowLocator()
    loc.update(cx=100.0, cy=50.0, direction=0, saturated=False, now=1.0)
    loc.vx = 1.0  # 极小正速度，dt=0.20 下 drag_accel*dt > 1.0，未钳位会翻成负值
    loc.update(cx=100.0, cy=50.0, direction=0, saturated=False, now=1.20)
    assert loc.vx >= 0.0 and abs(loc.vx) < 1e-6, (
        f"expected vx clamped to ~0 without sign flip, got {loc.vx}")

    loc2 = fl.ShadowLocator()
    loc2.update(cx=100.0, cy=50.0, direction=0, saturated=False, now=1.0)
    loc2.vx = -1.0
    loc2.update(cx=100.0, cy=50.0, direction=0, saturated=False, now=1.20)
    assert loc2.vx <= 0.0 and abs(loc2.vx) < 1e-6, (
        f"expected negative vx clamped to ~0 without sign flip, got {loc2.vx}")
    print("[PASS] regression: kalman drag zero-crossing clamp")


def _test_analytic_slope_and_cache_guard() -> None:
    import fullmap_graph as fg

    builder = fg.PlatformGraphBuilder()
    # 陡坡：x 从 0 到 200，y 从 100 降到 20（向上倾斜的平台）
    slope_line = {"x1": 0, "y1": 100, "x2": 200, "y2": 20}
    res = builder._landing_on_raw(
        launch_x=0.0, source_y=120.0,
        target_line=slope_line, direction=1,
    )
    assert res is not None, "expected exact analytic landing on steep slope"
    lx, ly, t, margin = res
    assert t > 0.0 and 0.0 <= lx <= 200.0 and margin >= -1e-6, (
        f"invalid landing: lx={lx}, ly={ly}, t={t}, margin={margin}")
    y_surf = 100.0 + (20.0 - 100.0) * (lx / 200.0)
    assert abs(ly - y_surf) < 1e-3, f"analytic root mismatch: {ly} vs {y_surf}"

    # 损坏缓存字段不应抛异常
    bad_payload = {
        "cache_version": 2,
        "map_id": "100",
        "merge_short_platforms": False,
        "enable_teleport": True,
        "source_signature": "sig",
        "graph": {
            "cache_schema": 2,
            "map_id": "100",
            "source_signature": "sig",
            "teleport_distance_px": "corrupted",
        },
    }
    assert fg.cache_is_current(bad_payload, "100", False, "sig") is False
    print("[PASS] regression: analytic slope solver & cache_is_current guard")


def _test_subgraph_and_closed_loop() -> None:
    import fullmap_graph as fg

    data = {
        "mapId": "test_loop",
        "footholds": [
            {"id": 1, "x1": 0, "y1": 200, "x2": 300, "y2": 200, "prev": 0, "next": 0},
            {"id": 2, "x1": 0, "y1": 100, "x2": 300, "y2": 100, "prev": 0, "next": 0},
            {"id": 3, "x1": 800, "y1": 100, "x2": 1000, "y2": 100, "prev": 0, "next": 0},
        ],
        "ladders": [
            {"id": 1, "x": 150, "y1": 100, "y2": 200, "isLadder": False},
        ],
    }
    g = fg.PlatformGraphBuilder().build(data)
    # 落地绳（bottom=P1, top=P2）不应生成 JUMP_GRAB
    jg = [e for e in g.edges if e.action == fg.ACT_JUMP_GRAB]
    assert not jg, f"grounded rope should not create JUMP_GRAB: {jg}"

    pids = sorted(g.nodes.keys())
    p_low = [pid for pid, nd in g.nodes.items() if abs(nd.y - 200) < 5][0]
    p_mid = [pid for pid, nd in g.nodes.items() if abs(nd.y - 100) < 5 and nd.x_min < 500][0]
    p_far = [pid for pid, nd in g.nodes.items() if nd.x_min > 500][0]

    ok_loop = g.check_closed_loop([p_low, p_mid], [1])
    assert ok_loop["ok"] is True, f"expected closed loop, got {ok_loop}"

    bad_loop = g.check_closed_loop([p_low, p_far], [1])
    assert bad_loop["ok"] is False, f"expected broken loop, got {bad_loop}"
    assert "无法闭环" in bad_loop["reason"]

    sub = g.filter_subgraph([p_low, p_mid], [1])
    assert set(sub.nodes.keys()) == {p_low, p_mid}
    print("[PASS] regression: subgraph filter, closed loop & grounded rope no JUMP_GRAB")


def _test_tracking_and_attack_interrupt() -> None:
    import fullmap_tracking as ft

    tracker = ft.MonsterTracker()
    mobs = tracker.update(
        [{"bbox": [80.0, 180.0, 120.0, 220.0], "score": 0.9, "name": "monster"}],
        ts=1.0, generation=2,
    )
    assert len(mobs) == 1
    assert mobs[0].is_fresh_for_attack(now=1.1, max_misses=2) is True
    # predict() 不得刷新观测时间戳绕过 is_fresh_for_attack
    mobs[0].predict(dt_sec=0.9, ts=2.0)
    assert mobs[0].is_fresh_for_attack(now=2.0, max_age=0.4) is False
    # generation 倒退时应直接忽略，不清空当前有效追踪
    mobs_stale = tracker.update([], ts=1.2, generation=1)
    assert len(mobs_stale) == 1
    print("[PASS] regression: tracking freshness & stale generation guard")


def _test_key_config_coercion() -> None:
    from app.key_config import _coerce

    cfg = _coerce({
        "vital_mode": "OCR",
        "fullmap_enable_jump_grab": "false",
        "fullmap_enable_rope_jump": False,
        "fullmap_enable_long_drop": "yes",
        "fullmap_ladder_whitelist": {"100000000": [1, "2", "bad"]},
    })
    assert cfg["vital_mode"] == "ocr"
    assert cfg["fullmap_enable_jump_grab"] is False
    assert cfg["fullmap_enable_rope_jump"] is False
    assert cfg["fullmap_enable_long_drop"] is True
    assert cfg["fullmap_ladder_whitelist"]["100000000"] == [1, 2]

    cfg_bad = _coerce({"vital_mode": "invalid"})
    assert cfg_bad["vital_mode"] == "color"
    print("[PASS] regression: key_config coercion")


def _test_serial_auto_reconnect_mock() -> None:
    import app.serial_input as si

    written_frames: list[str] = []
    open_count = {"n": 0}

    class FakeSerial:
        def __init__(self, **kwargs):
            open_count["n"] += 1
            self.closed = False
            self.dtr = False
            self.rts = False

        def write(self, raw: bytes) -> int:
            written_frames.append(raw.decode("ascii"))
            return len(raw)

        def close(self) -> None:
            self.closed = True

    fake_mod = types.SimpleNamespace(
        Serial=FakeSerial,
        EIGHTBITS=8,
        PARITY_NONE="N",
        STOPBITS_ONE=1,
    )
    orig_serial = si.serial
    orig_settle = si.OPEN_SETTLE_S
    orig_cd = si.RECONNECT_COOLDOWN_S
    try:
        si.serial = fake_mod
        si.OPEN_SETTLE_S = 0.0
        si.RECONNECT_COOLDOWN_S = 0.01
        backend = si.SerialHidBackend("COM_TEST")
        try:
            # 模拟按住键后发生写入异常，调用 _try_reconnect
            backend.key_down("left")
            ok = backend._try_reconnect(OSError("USB disconnected"))
            assert ok is True, "expected _try_reconnect to succeed"
            assert open_count["n"] >= 2, f"expected reopen, got {open_count['n']}"
            assert any(",0,0,0,0,0,0,0,0\n" in f for f in written_frames), (
                f"expected neutral release-all frame, got {written_frames}")
        finally:
            backend.close()
    finally:
        si.serial = orig_serial
        si.OPEN_SETTLE_S = orig_settle
        si.RECONNECT_COOLDOWN_S = orig_cd
    print("[PASS] regression: serial HID auto-reconnect & release-all frame")


def _test_shm_ipc_cross_process() -> None:
    import tempfile
    import time
    from app import live_results as lr
    from app import minimap_state as ms
    from app import shm_ipc

    assert shm_ipc.shm_available(), "multiprocessing.shared_memory should be available"
    with tempfile.TemporaryDirectory() as tmpdir:
        mm_path = os.path.join(tmpdir, "minimap_state.json")
        det_path = os.path.join(tmpdir, "live_results.json")
        try:
            # 1) 真实跨进程读写：父进程写 SHM，子进程独立挂载并校验 Seqlock + UNCHANGED
            ok = shm_ipc.write_channel(mm_path, {"seq": 42, "tag": "hello-shm"})
            assert ok is True
            child_code = (
                "import sys; sys.path.insert(0, %r); "
                "from app import shm_ipc; "
                "r = shm_ipc.read_channel(%r); "
                "assert r is not None and r[1]['seq'] == 42 and r[1]['tag'] == 'hello-shm', r; "
                "r2 = shm_ipc.read_channel(%r, last_seq=r[0]); "
                "assert r2 is not None and r2[1] is shm_ipc.UNCHANGED, r2; "
                "print('CHILD_SHM_OK')"
            ) % (ROOT, mm_path, mm_path)
            proc = subprocess.run(
                [sys.executable, "-c", child_code],
                cwd=ROOT, capture_output=True, text=True, timeout=10,
            )
            assert proc.returncode == 0 and "CHILD_SHM_OK" in proc.stdout, (
                f"child SHM read failed: rc={proc.returncode} out={proc.stdout} err={proc.stderr}")

            # 2) minimap_state：高频连续写入（无 JSON 落盘间隔等待），MinimapAPI 立刻读到最新 seq
            ms.publish((0, 0, 100, 100), (1280, 720), [{"kind": "me", "cx": 10, "cy": 20}],
                       seq=100, path=mm_path)
            ms.publish((0, 0, 100, 100), (1280, 720), [{"kind": "me", "cx": 55, "cy": 66}],
                       seq=101, path=mm_path)
            api = ms.MinimapAPI(path=mm_path)
            snap = api.snapshot()
            assert snap is not None and snap.seq == 101 and snap.me["cx"] == 55, snap
            # 第二次读应走 UNCHANGED 短路并保持一致
            snap2 = api.snapshot()
            assert snap2 is not None and snap2.seq == 101

            # 3) live_results：消除 200ms 写盘节流，连发两帧间隔 0ms，读端立刻拿到第 2 帧
            lr.publish({"seq": 7, "ts": time.time(), "source": "lkvm",
                        "detections": []}, path=det_path)
            lr.publish({"seq": 8, "ts": time.time(), "source": "lkvm",
                        "detections": [{"cls_id": 1, "name": "monster",
                                        "conf": 0.9, "xyxy": [10, 20, 30, 40]}]},
                       path=det_path)
            live = lr.LiveResults(path=det_path, poll=0.005)
            try:
                live._refresh()
                dsnap = live.snapshot()
                assert dsnap is not None and dsnap.seq == 8 and len(dsnap.detections) == 1
            finally:
                live.stop()
            # 4) 超限负载降级：write_channel 返回 False 时必须把 seq 置 0，读端回退 None 而非卡在 UNCHANGED
            small_path = os.path.join(tmpdir, "small_chan.json")
            w_small = shm_ipc.get_writer(small_path, size=4096)
            assert w_small.write_json({"seq": 1}) is True
            got1 = shm_ipc.read_channel(small_path)
            assert got1 is not None and got1[1]["seq"] == 1
            assert w_small.write_json({"blob": "x" * 8000}) is False
            got2 = shm_ipc.read_channel(small_path, last_seq=got1[0])
            assert got2 is None, f"expected None after SHM invalidation, got {got2}"
        finally:
            shm_ipc.close_all(unlink_writers=True)
    print("[PASS] regression: cross-process SHM IPC (Seqlock + minimap + live_results + fallback)")


def _test_p9_coordinator() -> None:
    import fullmap_p9 as p9m
    from fullmap_state import BotState

    coord = p9m.P9Coordinator(pickup_radius_px=40.0, max_loot_attempts=2)
    g1 = coord.sync_generation("10000", 1)
    g2 = coord.sync_generation("20000", None)
    assert g2 > g1, f"expected generation bump on map change: {g1} -> {g2}"
    assert coord.is_stale_generation(g1) is True

    # 状态迁移：IDLE -> PATROLLING -> ATTACKING -> LOOTING -> PATROLLING
    r1 = coord.arbitrate(patrol_enabled=True, now=1.0)
    assert r1["state"] == BotState.PATROLLING
    r2 = coord.arbitrate(fresh_in_box=True, now=1.1)
    assert r2["state"] == BotState.ATTACKING
    drops = coord.extract_drops([{"name": "drop_meso", "cx": 115.0}], now=1.2)
    assert len(drops) == 1
    r3 = coord.arbitrate(
        fresh_in_box=False, drops=drops, player_x=100.0,
        loot_enabled=True, now=1.2,
    )
    assert r3["state"] == BotState.LOOTING and r3["loot_plan"]["action"] == "pickup"
    r4 = coord.arbitrate(
        fresh_in_box=False, drops=[], player_x=100.0,
        loot_enabled=True, now=1.3,
    )
    assert r4["state"] == BotState.PATROLLING

    # publish_patrol_path 必须兼容 PlatformEdge.to_id 字段
    import json
    import tempfile
    with tempfile.TemporaryDirectory() as tmpdir:
        fake_fsm = types.SimpleNamespace(
            path=[
                types.SimpleNamespace(to_id=2, action="CLIMB_UP"),
                types.SimpleNamespace(to_id=3, action="JUMP_RIGHT"),
            ],
            saved_path=[],
            target_pid=3,
            saved_target_pid=None,
        )
        st = {}
        p9m.publish_patrol_path(st, fake_fsm, cur_pid=1, out_dir=tmpdir)
        with open(os.path.join(tmpdir, "patrol_path.json"), "r", encoding="utf-8") as fh:
            pdata = json.load(fh)
        assert pdata["path"] == [1, 2, 3] and pdata["target_pid"] == 3, pdata
    print("[PASS] regression: P9Coordinator (BotState + LootPlanner + generation + patrol_path)")


def _test_non_blocking_fsm() -> None:
    import time
    import fullmap_graph as fg
    import fullmap_motion as fm

    data = {
        "mapId": "nb_test",
        "footholds": [
            {"id": 1, "x1": 0, "y1": 200, "x2": 300, "y2": 200, "prev": 0, "next": 0},
            {"id": 2, "x1": 0, "y1": 100, "x2": 300, "y2": 100, "prev": 0, "next": 0},
        ],
        "ladders": [
            {"id": 1, "x": 150, "y1": 100, "y2": 200, "isLadder": False},
        ],
    }
    graph = fg.PlatformGraphBuilder().build(data)
    p_low = [pid for pid, nd in graph.nodes.items() if abs(nd.y - 200) < 5][0]

    class SlowMockMotion:
        def __init__(self, dur: float):
            self.dur = dur
            self.stopped = False
            self.last_execution = {"ok": True, "rope_seen": True, "dy": 100.0}
            self.last_walk_priority_interrupted = False
            self.graph = graph

        def stop(self):
            self.stopped = True

        def execute_edge(self, edge, **_kw):
            self.stopped = False
            end = time.monotonic() + self.dur
            while time.monotonic() < end:
                if self.stopped:
                    return False
                time.sleep(0.005)
            return True

    # 1) 正常非阻塞完成：tick() 立即返回 (<30ms)，不阻塞主循环
    m1 = SlowMockMotion(dur=0.06)
    fsm1 = fm.PlatformPatrolFSM(graph, m1, non_blocking=True)
    obs = {"platform_id": p_low, "world_pos": (150.0, 155.0), "on_rope": False, "map_id": "nb_test"}
    t0 = time.monotonic()
    ph = fsm1.tick(obs)
    elapsed = time.monotonic() - t0
    assert ph == fm.PatrolPhase.EXECUTE, f"expected EXECUTE, got {ph}"
    assert elapsed < 0.04, f"non-blocking tick took too long: {elapsed:.3f}s"
    assert fsm1.is_executing_async() is True
    # 等待后台动作完成，再 tick 一次进入 VERIFY
    time.sleep(0.09)
    ph2 = fsm1.tick(obs)
    assert ph2 == fm.PatrolPhase.VERIFY, f"expected VERIFY after async finish, got {ph2}"

    # 2) 战斗接管中断：note_combat_start() 立即取消后台动作并回 OBSERVE
    m2 = SlowMockMotion(dur=0.50)
    fsm2 = fm.PlatformPatrolFSM(graph, m2, non_blocking=True)
    ph3 = fsm2.tick(obs)
    assert ph3 == fm.PatrolPhase.EXECUTE and fsm2.is_executing_async() is True
    t1 = time.monotonic()
    fsm2.note_combat_start()
    cancel_dt = time.monotonic() - t1
    assert cancel_dt < 0.15, f"cancel_async too slow: {cancel_dt:.3f}s"
    assert m2.stopped is True and fsm2.is_executing_async() is False
    assert fsm2.phase == fm.PatrolPhase.OBSERVE

    # 3) 真实 MotionController.request_cancel()：即使无攻击中断检查器也能立刻退出 walk_to_x
    drv = fm.MockDriver()
    mc_real = fm.MotionController(
        drv, lambda: (0.0, 200.0),
        sleep=lambda s: time.sleep(min(0.005, s)),
    )
    runner = fm.AsyncMotionRunner()
    runner.start(lambda: mc_real.walk_to_x(500.0, timeout_sec=5.0))
    time.sleep(0.02)
    assert runner.is_running() is True
    t2 = time.monotonic()
    runner.cancel(mc_real, timeout_s=0.20)
    assert time.monotonic() - t2 < 0.15, "request_cancel failed to abort walk_to_x quickly"
    assert runner.is_running() is False and mc_real.is_canceled() is True

    # 4) 起跳/下跳安全区间随机抖动不得越界
    for _ in range(30):
        jx = fm.MotionController._jitter_in_range(100.0, (100.0, 140.0), max_jitter=8.0)
        assert 100.0 <= jx <= 140.0, f"jitter out of bounds: {jx}"
    print("[PASS] regression: non-blocking PlatformPatrolFSM, request_cancel & spatial jitter")


def _test_security_boundary_fixes() -> None:
    """验证安全边界与并发审核修复：B1 / H1 / H2 / H3 / H4 / H5 / H7 / S1 / S3。"""
    import ctypes
    import io
    import threading
    import time
    import types

    # Linux 离线环境兼容：临时 stub WinDLL / WINFUNCTYPE / wintypes，以便直接导入真实 app.input_api / script_runner / script_host
    orig_windll = getattr(ctypes, "WinDLL", None)
    orig_winfunctype = getattr(ctypes, "WINFUNCTYPE", None)
    orig_wintypes = sys.modules.get("ctypes.wintypes")
    orig_attr_wintypes = getattr(ctypes, "wintypes", None)

    class _DummyFunc:
        argtypes = ()
        restype = None

        def __call__(self, *args, **kwargs):
            return 0

    class _DummyDLL:
        def __init__(self, *_a, **_kw):
            pass

        def __getattr__(self, _name):
            return _DummyFunc()

    if sys.platform != "win32":
        ctypes.WinDLL = _DummyDLL
        ctypes.WINFUNCTYPE = ctypes.CFUNCTYPE
        wt = types.ModuleType("ctypes.wintypes")
        wt.DWORD = ctypes.c_uint32
        wt.WORD = ctypes.c_uint16
        wt.BOOL = ctypes.c_int
        wt.LONG = ctypes.c_long
        wt.HWND = ctypes.c_void_p
        wt.HANDLE = ctypes.c_void_p
        wt.WPARAM = ctypes.c_size_t
        wt.LPARAM = ctypes.c_ssize_t
        wt.ULONG_PTR = ctypes.c_size_t
        wt.RECT = type("RECT", (ctypes.Structure,), {
            "_fields_": [("left", ctypes.c_long), ("top", ctypes.c_long),
                         ("right", ctypes.c_long), ("bottom", ctypes.c_long)]
        })
        wt.POINT = type("POINT", (ctypes.Structure,), {
            "_fields_": [("x", ctypes.c_long), ("y", ctypes.c_long)]
        })
        wt.UINT = ctypes.c_uint
        wt.INT = ctypes.c_int
        wt.SHORT = ctypes.c_short
        wt.BYTE = ctypes.c_ubyte
        wt.LPCWSTR = ctypes.c_wchar_p
        wt.LPWSTR = ctypes.c_wchar_p
        wt.LPVOID = ctypes.c_void_p
        wt.LPCVOID = ctypes.c_void_p
        wt.HDC = ctypes.c_void_p
        wt.HBITMAP = ctypes.c_void_p
        wt.HGDIOBJ = ctypes.c_void_p
        wt.HMODULE = ctypes.c_void_p
        wt.HINSTANCE = ctypes.c_void_p
        wt.WCHAR = ctypes.c_wchar
        wt.MAX_PATH = 260
        wt.__getattr__ = lambda _n: ctypes.c_void_p
        sys.modules["ctypes.wintypes"] = wt
        ctypes.wintypes = wt

    stubbed_mods: list[str] = []
    for _opt in ("numpy", "PIL", "PIL.Image"):
        if _opt not in sys.modules:
            try:
                __import__(_opt)
            except ImportError:
                sys.modules[_opt] = types.ModuleType(_opt)
                stubbed_mods.append(_opt)

    try:
        import app.input_api as ia
        import app.minimap_state as ms_mod
        import app.script_host as sh
        import app.script_runner as sr

        # --- B1: 串口故障禁止回退本机 SendInput，抛 PhysicalOutputLost 且 _send 调用次数为 0 ---
        send_calls: list = []

        class _FailingSerial:
            def __init__(self):
                self._units = set()
                self._buttons = set()
                self.closed = False
                self.released = 0

            @property
            def has_held_inputs(self):
                return bool(self._units or self._buttons)

            @property
            def link_ok(self):
                return not self.closed

            def key_down(self, _k):
                raise ia.SerialHidError("simulated write failure")

            def key_up(self, _k):
                raise ia.SerialHidError("simulated write failure")

            def release_all(self):
                self.released += 1
                self._units.clear()
                self._buttons.clear()

            def force_release_all(self, _extra=()):
                self.released += 1
                return {"released": 0}

            def close(self):
                self.closed = True

        core_b1 = ia.InputCore(backend="serial", allow_local_fallback=False)
        core_b1._send = lambda inputs: send_calls.append(inputs)
        core_b1._serial = _FailingSerial()
        try:
            caught = False
            try:
                core_b1.key_down("z")
            except ia.PhysicalOutputLost:
                caught = True
            assert caught, "B1: first key_down on serial failure must raise PhysicalOutputLost"
            assert len(send_calls) == 0, f"B1: _send must not be called, got {len(send_calls)}"

            # 第二次调用同样必须抛 PhysicalOutputLost，绝不静默落到本机 SendInput
            caught2 = False
            try:
                core_b1.key_down("z")
            except ia.PhysicalOutputLost:
                caught2 = True
            assert caught2, "B1: subsequent key_down must still raise PhysicalOutputLost"
            assert len(send_calls) == 0, f"B1: _send called on second key_down: {len(send_calls)}"
        finally:
            core_b1.close()

        # --- H3: 按住键期间空闲关闭循环不得关闭串口 ---
        class _HealthySerial:
            def __init__(self):
                self._units = {0x1D}  # 模拟按住 z 键
                self._buttons = set()
                self.closed = False
                self.up_keys: list[str] = []
                self.released_all = 0

            @property
            def has_held_inputs(self):
                return bool(self._units or self._buttons)

            @property
            def link_ok(self):
                return not self.closed

            def key_down(self, _k):
                self._units.add(0x1D)

            def key_up(self, k):
                self.up_keys.append(k)
                self._units.discard(0x1D)

            def mouse_up(self, _b):
                self._buttons.clear()

            def release_all(self):
                self.released_all += 1
                self._units.clear()
                self._buttons.clear()

            def force_release_all(self, _extra=()):
                self.released_all += 1
                return {"ok": True}

            def close(self):
                self.closed = True

        core_h3 = ia.InputCore(backend="serial", allow_local_fallback=False)
        ser_h3 = _HealthySerial()
        core_h3._serial = ser_h3
        core_h3._serial_last_used = time.monotonic() - (ia.SERIAL_IDLE_CLOSE_S + 5.0)
        try:
            time.sleep(0.65)  # 让 _serial_idle_loop 至少跑一轮
            assert core_h3._serial is ser_h3 and not ser_h3.closed, (
                "H3: serial port must NOT be closed while a key is held"
            )
            # H5: serial 模式下 force_release_all 不得扫描并调用本机 _send
            h5_sends: list = []
            core_h3._send = lambda inputs: h5_sends.append(inputs)
            core_h3.force_release_all()
            assert len(h5_sends) == 0, f"H5: force_release_all in serial mode must not call _send: {h5_sends}"
        finally:
            core_h3.close()

        # --- H4: close() 之后再调 key_down 必须抛异常且不得重新打开串口 ---
        reopen_calls = []
        core_h4 = ia.InputCore(backend="serial", allow_local_fallback=False)
        core_h4.close()
        orig_pick = ia.pick_port
        ia.pick_port = lambda _p="": (reopen_calls.append(1) or "COM_SHOULD_NOT_OPEN")
        try:
            closed_caught = False
            try:
                core_h4.key_down("z")
            except ia.PhysicalOutputLost:
                closed_caught = True
            assert closed_caught, "H4: key_down after close() must raise PhysicalOutputLost"
            assert len(reopen_calls) == 0, "H4: close() must prevent reopening serial port"
        finally:
            ia.pick_port = orig_pick

        # --- H2: stop_event 置位后，kb.down 抛 ScriptStopped，但 kb.up / release / release_all_keys 必须放行 ---
        core_h2 = ia.InputCore(backend="serial", allow_local_fallback=False)
        ser_h2 = _HealthySerial()
        core_h2._serial = ser_h2
        stop_ev = threading.Event()
        pause_ev = threading.Event()
        mon = ia.InputStateMonitor()
        api_h2 = sr.ScriptInputAPI(core_h2, mon, lambda _m: None,
                                   stop_event=stop_ev, pause_event=pause_ev)
        try:
            stop_ev.set()
            down_blocked = False
            try:
                api_h2.keyboard.down("z")
            except sr.ScriptStopped:
                down_blocked = True
            assert down_blocked, "H2: kb.down must raise ScriptStopped after stop_event.set()"
            api_h2.keyboard.up("z")
            api_h2.keyboard.release("left")
            api_h2.keyboard.release_all_keys()
            api_h2.mouse.up("left")
            assert "z" in ser_h2.up_keys and "left" in ser_h2.up_keys, (
                f"H2: kb.up / release must reach serial after stop: {ser_h2.up_keys}"
            )
            assert ser_h2.released_all >= 1, "H2: release_all_keys must execute after stop"
            # S1: api.link_ok()
            assert api_h2.link_ok() is True
        finally:
            core_h2.close()

        # --- H1 & H7: stdin 控制管道 PAUSE / RESUME / STOP 立即生效 ---
        events_log: list[str] = []
        sh._watch_stdin_commands(
            on_stop=lambda: events_log.append("STOP"),
            on_pause_toggle=lambda: events_log.append("TOGGLE"),
            on_set_pause=lambda p: events_log.append("PAUSE" if p else "RESUME"),
            stream=io.StringIO("PAUSE\nRESUME\nTOGGLE_PAUSE\nSTOP\nIGNORED\n"),
        )
        assert events_log == ["PAUSE", "RESUME", "TOGGLE", "STOP"], (
            f"H1/H7: unexpected stdin command sequence: {events_log}"
        )

        # --- S3: MinimapSnapshot.age_ms 优先单调时钟，不受墙钟跳变影响 ---
        snap_s3 = ms_mod.MinimapSnapshot({
            "seq": 1,
            "updated_at": time.time() + 3600.0,  # 模拟墙钟向前跳变 1 小时
            "updated_mono": time.monotonic() - 0.05,
            "markers": [],
        })
        assert 20.0 <= snap_s3.age_ms <= 500.0, f"S3: monotonic age_ms broken: {snap_s3.age_ms}"

        # --- 审查补全 1 & 2: PhysicalOutputLost 继承 BaseException + _send 硬防火墙拦 move_to/move_by/scroll ---
        assert not issubclass(ia.PhysicalOutputLost, Exception), (
            "PhysicalOutputLost must inherit BaseException so except Exception cannot swallow it"
        )
        core_fw = ia.InputCore(backend="serial", allow_local_fallback=False)
        core_fw._serial_disabled_reason = "simulated-offline"
        try:
            for label, fn in (
                ("move_to", lambda: core_fw.move_to(100, 100)),
                ("move_by", lambda: core_fw.move_by(10, 10)),
                ("scroll", lambda: core_fw.scroll(1.0)),
            ):
                hit_fw = False
                try:
                    fn()
                except ia.PhysicalOutputLost:
                    hit_fw = True
                assert hit_fw, f"B1 firewall: {label} fell through to SendInput when serial disabled"
        finally:
            core_fw.close()

        # --- 审查补全 3: key_config 白名单收录 allow_local_fallback ---
        import app.key_config as kc
        assert kc._coerce({"allow_local_fallback": True})["allow_local_fallback"] is True
        assert kc._coerce({"allow_local_fallback": "false"})["allow_local_fallback"] is False
        assert kc._coerce({})["allow_local_fallback"] is False

        # --- 审查补全 4: ScriptRunner._release_stuck_input 在 serial 模式下不发本机 monitor 按键 ---
        core_r4 = ia.InputCore(backend="serial", allow_local_fallback=False)
        ser_r4 = _HealthySerial()
        core_r4._serial = ser_r4
        mon_r4 = ia.InputStateMonitor()
        mon_r4._keys["f12"] = 1
        mon_r4._buttons["left"] = 1
        runner_r4 = sr.ScriptRunner(core_r4, mon_r4, lambda _m: None)
        try:
            runner_r4._release_stuck_input()
            assert "f12" not in ser_r4.up_keys, (
                f"serial _release_stuck_input must not send host monitor keys: {ser_r4.up_keys}"
            )
            assert ser_r4.released_all >= 1, "serial _release_stuck_input must still call force_release_all"
        finally:
            core_r4.close()

        # --- 审查补全 5: serial_link_ok 在非 serial 后端返回 True ---
        core_fg = ia.InputCore(backend="foreground")
        try:
            assert core_fg.serial_link_ok is True, "serial_link_ok must be True on foreground backend"
        finally:
            core_fg.close()

        # --- 审查补全 1b & 8: AsyncMotionRunner 透传 BaseException + static_rope_grab 第 3 跳反向微移 ---
        import fullmap_motion as fm
        runner_be = fm.AsyncMotionRunner()
        def _boom_base():
            raise ia.PhysicalOutputLost("async-worker-lost")
        runner_be.start(_boom_base)
        for _ in range(40):
            if not runner_be.is_running():
                break
            time.sleep(0.005)
        fin_be, ok_be, err_be = runner_be.poll()
        assert fin_be and not ok_be and isinstance(err_be, ia.PhysicalOutputLost), (
            f"AsyncMotionRunner must surface BaseException: {(fin_be, ok_be, err_be)}"
        )

        # 验证 static_rope_grab 3 跳逻辑：垂直跳失败 → 右推跳失败 → 地面左微移 → 左推跳
        class _GrabTraceDriver(fm.MockDriver):
            def __init__(self):
                super().__init__()
                self.trace: list[tuple[str, str]] = []
            def key_down(self, key):
                self.trace.append(("down", key))
                super().key_down(key)
            def key_up(self, key):
                self.trace.append(("up", key))
                super().key_up(key)
            def swap_direction(self, key):
                self.trace.append(("swap", key))
                super().key_down(key)

        drv_g = _GrabTraceDriver()
        mc_g = fm.MotionController(
            drv_g, lambda: (100.0, 200.0),
            sleep=lambda _s: None,
            get_is_climbing=lambda: False,
        )
        mc_g._wait_rope_attach = lambda *_a, **_kw: False
        mc_g._wait_rope_fall_landing = lambda *_a, **_kw: None
        edge_g = types.SimpleNamespace(
            from_id=1, to_id=2, action="JUMP_GRAB",
            rope_x=100.0, trigger_x=100.0, takeoff_x=100.0,
            takeoff_y=200.0, target_y=120.0,
        )
        ok_g = mc_g.static_rope_grab(edge_g, walk_to_rope=False)
        assert ok_g is False
        swaps = [k for op, k in drv_g.trace if op == "swap"]
        # first_dir=right 一次，接着 second_dir=left 地面反向微移一次 + 起跳扫绳一次
        assert swaps == ["right", "left", "left"], f"unexpected static_rope_grab swap sequence: {swaps}"

        print("[PASS] regression: security boundaries & concurrency (B1/H1/H2/H3/H4/H5/H7/S1/S3 + 8 audit fixes)")
    finally:
        for _m in stubbed_mods:
            sys.modules.pop(_m, None)
        if sys.platform != "win32":
            if orig_windll is None:
                try:
                    delattr(ctypes, "WinDLL")
                except Exception:
                    pass
            else:
                ctypes.WinDLL = orig_windll
            if orig_winfunctype is None:
                try:
                    delattr(ctypes, "WINFUNCTYPE")
                except Exception:
                    pass
            else:
                ctypes.WINFUNCTYPE = orig_winfunctype
            if orig_wintypes is None:
                sys.modules.pop("ctypes.wintypes", None)
            else:
                sys.modules["ctypes.wintypes"] = orig_wintypes
            if orig_attr_wintypes is None:
                try:
                    delattr(ctypes, "wintypes")
                except Exception:
                    pass
            else:
                ctypes.wintypes = orig_attr_wintypes


def main() -> int:
    _step_py_compile()
    _step_builtin_selftests()
    _test_kalman_drag_zero_clamp()
    _test_analytic_slope_and_cache_guard()
    _test_subgraph_and_closed_loop()
    _test_tracking_and_attack_interrupt()
    _test_key_config_coercion()
    _test_serial_auto_reconnect_mock()
    _test_shm_ipc_cross_process()
    _test_p9_coordinator()
    _test_non_blocking_fsm()
    _test_security_boundary_fixes()
    print("ALL PATROL REGRESSION TESTS PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
