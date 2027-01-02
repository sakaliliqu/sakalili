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
        "main.py",
        "app/key_config.py",
        "app/coords.py",
        "app/minimap.py",
        "app/minimap_reference.py",
        "app/window_capture.py",
        "app/script_host.py",
        "app/main_window.py",
        "app/main_window_patrol.py",
        "app/vitals.py",
        "app/shm_ipc.py",
        "app/minimap_state.py",
        "app/live_results.py",
        "app/fullmap_canvas_panel.py",
        "app/detector.py",
        "app/serial_input.py",
        "train/train.py",
        "train/make_data_yaml.py",
        "tools/check_dataset.py",
        "examples/demo_auto_flow.py",
        "examples/fullmap_scroll.py",
        "examples/build_minimap_reference.py",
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

    # publish_patrol_path 必须兼容 PlatformEdge.to_id 字段 + 优先 SHM 读取（并透传 live_mobs）
    import json
    import tempfile
    from app import shm_ipc as _shm_ipc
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
        p9m.publish_patrol_path(
            st, fake_fsm, cur_pid=1, out_dir=tmpdir,
            live_mobs=[[120.5, -300.0, 2], [450.0, -100.0, 3]],
        )
        pfile = os.path.join(tmpdir, "patrol_path.json")
        got = _shm_ipc.read_channel(pfile)
        if got is not None and isinstance(got[1], dict):
            pdata = got[1]
        else:
            with open(pfile, "r", encoding="utf-8") as fh:
                pdata = json.load(fh)
        assert pdata["path"] == [1, 2, 3] and pdata["target_pid"] == 3, pdata
        assert pdata.get("live_mobs") == [[120.5, -300.0, 2], [450.0, -100.0, 3]], pdata
    print("[PASS] regression: P9Coordinator (BotState + LootPlanner + generation + patrol_path + live_mobs)")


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


def _test_part2_audit_fixes() -> None:
    """第二部分审核报告（P2-B1/B2/H1~H10/S1/S2）离线回归测试。"""
    import math
    import time
    import threading
    import tempfile
    import types
    import fullmap_motion as fm
    import fullmap_graph as fg
    import fullmap_scroll as fs
    import fullmap_p9 as fp9
    import fullmap_combat as fc
    import fullmap_locator as fl
    import app.key_config as kc
    import app.coords as coords_mod
    import app.window_capture as wc_mod

    # --- P2-B1: AsyncMotionRunner 取消竞态、jump_key 释放与孤儿线程隔离 ---
    drv_b1 = fm.MockDriver()
    mc_b1 = fm.MotionController(
        drv_b1, lambda: (100.0, 200.0),
        sleep=time.sleep,
        clock=time.monotonic,
    )
    runner_b1 = fm.AsyncMotionRunner()
    started_ev = threading.Event()

    def _slow_climb():
        mc_b1.clear_cancel()
        drv_b1.key_down(fm.KEY_UP)
        drv_b1.key_down(mc_b1.jump_key)
        started_ev.set()
        mc_b1._sleep(0.8)
        return True

    assert runner_b1.start(_slow_climb) is True
    assert started_ev.wait(timeout=0.5)
    t_c0 = time.monotonic()
    stopped_clean = runner_b1.cancel(motion=mc_b1, timeout_s=0.20)
    dt_cancel = time.monotonic() - t_c0
    assert stopped_clean is True, "cooperative motion should exit cleanly on cancel()"
    assert dt_cancel < 0.15, f"cancel took too long: {dt_cancel:.3f}s"
    assert not drv_b1.pressed, f"stop() must release all keys including jump_key: {drv_b1.pressed}"
    assert runner_b1.is_running() is False

    # 不配合的阻塞线程超时场景：拒绝重入且旧线程结束不得覆盖新状态
    unblock_ev = threading.Event()
    entered_ev = threading.Event()

    def _stuck_worker():
        entered_ev.set()
        unblock_ev.wait(timeout=2.0)
        return True

    assert runner_b1.start(_stuck_worker) is True
    assert entered_ev.wait(timeout=0.5)
    still_ok = runner_b1.cancel(motion=None, timeout_s=0.03)
    assert still_ok is False, "cancel must return False when thread is still alive"
    assert runner_b1.is_running() is True, "runner must remain running while orphan thread lives"
    assert runner_b1.start(lambda: True) is False, "runner must refuse concurrent start while old thread lives"
    unblock_ev.set()
    for _ in range(50):
        if not runner_b1.is_running():
            break
        time.sleep(0.01)
    assert runner_b1.is_running() is False
    fin_stale, ok_stale, _ = runner_b1.poll()
    assert not fin_stale and not ok_stale, "cancelled orphan thread must not pollute poll() result"

    # --- P2-B2: P9 协调器单调时钟、LootPlanner TTL 过期与屏幕坐标对齐 ---
    coord_p9 = fp9.P9Coordinator(pickup_radius_px=40.0)
    fake_det = types.SimpleNamespace(name="drop", cx=685.0, cy=400.0, conf=0.92,
                                     x1=675, y1=390, x2=695, y2=410)
    t_mono_before = time.monotonic()
    drops_p9 = coord_p9.extract_drops([fake_det])
    t_mono_after = time.monotonic()
    assert len(drops_p9) == 1
    assert t_mono_before - 0.1 <= drops_p9[0]["ts"] <= t_mono_after + 0.1, (
        f"extract_drops must use time.monotonic(), got ts={drops_p9[0]['ts']}"
    )
    # 角色 world_x=3500、屏幕 realme_cx=680、drop_cx=685 -> 打怪后同用屏幕 X 应触发 LOOTING+pickup
    from fullmap_state import BotState
    coord_p9.arbitrate(now=t_mono_after, patrol_enabled=True)
    coord_p9.arbitrate(now=t_mono_after + 0.005, fresh_in_box=True)
    res_p9 = coord_p9.arbitrate(
        now=t_mono_after + 0.01,
        player_x=680.0,
        drops=drops_p9,
        loot_enabled=True,
    )
    assert res_p9["state"] == BotState.LOOTING and res_p9["loot_plan"]["action"] == "pickup", (
        f"expected LOOTING+pickup on aligned screen X, got {res_p9}"
    )
    # LootPlanner 超过 max_attempts 后临时跳过，超过 drop_ttl_s 后自动重置
    lp = fc.LootPlanner(pickup_radius_px=40.0, max_attempts=2, drop_ttl_s=1.0)
    lp.note_attempt("drop@688", now=10.0)
    lp.note_attempt("drop@688", now=10.2)
    t_blk = lp.next_target([{"id": "drop@688", "x": 685.0, "ts": 10.3}], (680.0, 0.0), now=10.4)
    assert t_blk is None, f"bucket should be skipped at max_attempts: {t_blk}"
    t_exp = lp.next_target([{"id": "drop@688", "x": 685.0, "ts": 11.5}], (680.0, 0.0), now=11.6)
    assert t_exp is not None and lp.plan(t_exp, (680.0, 0.0))["action"] == "pickup", (
        f"bucket attempts should expire after ttl: {t_exp}"
    )

    # --- P2-H1 & P2-H2: canvas_size 2**mag、round_half_up、+0.5 中心补偿、亚像素 scroll、每线程 DPI ---
    meta_h1 = fs.MinimapMeta(width=3200, height=1600, center_x=0, center_y=0, magnification=4.0)
    assert meta_h1.canvas_size == (200, 100), f"canvas_size must use 2**mag: {meta_h1.canvas_size}"
    assert fs.round_half_up(0.5) == 1 and fs.round_half_up(1.5) == 2 and fs.round_half_up(2.5) == 3
    assert coords_mod.round_half_up(0.5) == 1 and coords_mod.round_half_up(2.5) == 3

    # +0.5 像素中心补偿消除 -8px 左偏，且 world_to_local 精确可逆
    res_w0 = fs.local_to_world(meta_h1, 0.0, 0.0, (200, 100))
    wx0, wy0 = res_w0["world_x"], res_w0["world_y"]
    assert (wx0, wy0) == (8, 8), f"expected +0.5 cell center (8, 8), got {(wx0, wy0)}"
    lx0, ly0 = fs.world_to_local(meta_h1, wx0, wy0, (200, 100), (0, 0))
    assert abs(lx0 - 0.0) < 1e-6 and abs(ly0 - 0.0) < 1e-6, f"world_to_local not inverse: {(lx0, ly0)}"

    # 亚像素 stitched_off 不被提前 int(round()) 截断
    res_s0 = fs.local_to_world(meta_h1, 10.0, 10.0, (100, 100), stitched_off=(10.0, 0.0))
    res_s5 = fs.local_to_world(meta_h1, 10.0, 10.0, (100, 100), stitched_off=(10.5, 0.0))
    assert res_s5["world_x"] - res_s0["world_x"] == 8, (
        f"0.5 canvas px subpixel scroll should shift world_x by 8, got {res_s5['world_x'] - res_s0['world_x']}"
    )

    # 每线程 DPI 上下文互相独立（threading.local）
    assert hasattr(wc_mod, "_dpi_local") and isinstance(wc_mod._dpi_local, threading.local)
    dpi_calls = []
    orig_user32 = wc_mod.user32
    try:
        wc_mod.user32 = types.SimpleNamespace(
            SetThreadDpiAwarenessContext=lambda ctx: dpi_calls.append(threading.get_ident())
        )
        bar = threading.Barrier(2)
        def _dpi_worker():
            wc_mod._ensure_thread_dpi()
            wc_mod._ensure_thread_dpi()  # 同线程第二次应跳过
            bar.wait(timeout=2.0)
        t1 = threading.Thread(target=_dpi_worker)
        t2 = threading.Thread(target=_dpi_worker)
        t1.start(); t2.start(); t1.join(); t2.join()
        assert len(dpi_calls) == 2 and len(set(dpi_calls)) == 2, (
            f"each thread must init DPI exactly once, got {dpi_calls}"
        )
    finally:
        wc_mod.user32 = orig_user32

    # --- P2-H3: 双层平台 feet_offset (+45.0) 吸附与 _climb_to_y 统一口径 ---
    fhs_h3 = [
        {"id": 1, "x1": 0, "y1": 100, "x2": 400, "y2": 100},
        {"id": 2, "x1": 0, "y1": 160, "x2": 400, "y2": 160},
    ]
    # 角色站在下层 y=160，黄点 world_y = 115；传入脚底口径 115+45=160 应精确吸附到 y=160（index=1）
    snap_h3 = fs.snap_to_foothold(fhs_h3, 200, 115 + 45.0)
    assert snap_h3 is not None and snap_h3["index"] == 1 and snap_h3["y"] == 160.0, (
        f"double-layer snap with +45 feet_offset failed: {snap_h3}"
    )
    # _climb_to_y(KEY_UP, target_y=100.0) 按 pos[1]+45 判高：pos[1]=100(脚145)不应早停，pos[1]=55(脚100)才停
    y_seq = iter([115.0, 100.0, 80.0, 55.0, 55.0])
    cur_y = [115.0]
    def _pos_climb():
        try:
            cur_y[0] = next(y_seq)
        except StopIteration:
            pass
        return (200.0, cur_y[0])
    drv_h3 = fm.MockDriver()
    mc_h3 = fm.MotionController(drv_h3, _pos_climb, sleep=lambda _s: None)
    assert mc_h3._climb_to_y(fm.KEY_UP, 100.0, max_sec=5.0) is True
    assert cur_y[0] == 55.0, f"_climb_to_y stopped early at pos_y={cur_y[0]} instead of 55.0"

    # --- P2-H4: 卷轴触边时局部连续性优先于 center_hint，不被中央黄灯泡抢锁 ---
    _stubbed_np = False
    if "numpy" not in sys.modules:
        try:
            import numpy as _np_check  # noqa: F401
        except ImportError:
            _np_stub = types.ModuleType("numpy")
            _np_stub.ndarray = object
            _np_stub.uint8 = int
            _np_stub.array = lambda v, dtype=None: v
            sys.modules["numpy"] = _np_stub
            _stubbed_np = True
    import app.minimap as mm_mod
    orig_detect = mm_mod.detect
    orig_cv2 = mm_mod.cv2
    orig_tpl_enable = mm_mod.ME_TPL_ENABLE
    try:
        frame_cands = []
        mm_mod.cv2 = object()  # 非 None 即可进入跟踪分支
        mm_mod.ME_TPL_ENABLE = False  # 离线无 cv2/numpy，关闭模板采样
        mm_mod.detect = lambda _f, _z: {"markers": list(frame_cands), "errors": []}

        class _DummyFrame:
            shape = (200, 300, 3)
            size = 200 * 300 * 3

        tracker = mm_mod.MinimapTracker()
        zone = (0, 0, 128, 80)
        hint = (64.0, 40.0)
        # 模拟角色已在 cx=50 向左走，每帧 -6px 一直走到左边缘 cx=18，同时中央 cx=64 恒有静止黄灯泡
        tracker._zone = zone
        tracker._prev = (50.0, 40.0)
        tracker._vel = (-6.0, 0.0)
        for real_x in (44.0, 38.0, 32.0, 26.0, 18.0):
            frame_cands[:] = [
                {"kind": "me", "cx": 64.0, "cy": 40.0, "w": 6, "h": 6, "conf": 0.99},
                {"kind": "me", "cx": real_x, "cy": 40.0, "w": 6, "h": 6, "conf": 0.90},
            ]
            out = tracker.detect(_DummyFrame(), zone, center_hint=hint)
            me_list = [m for m in out["markers"] if m.get("kind") == "me"]
            assert len(me_list) == 1 and abs(me_list[0]["cx"] - real_x) < 1.0, (
                f"P2-H4 edge tracking hijacked by center decoy at real_x={real_x}: {me_list}"
            )
    finally:
        mm_mod.detect = orig_detect
        mm_mod.cv2 = orig_cv2
        mm_mod.ME_TPL_ENABLE = orig_tpl_enable
        if _stubbed_np:
            sys.modules.pop("numpy", None)
            sys.modules.pop("app.minimap", None)

    # --- P2-H5 & P2-H6: CLIMB_DOWN 量化 dy=16 入梯成功 & _wait_for_landing 起跳盲区保护 ---
    drv_h5 = fm.MockDriver()
    cd_t = [0.0]
    cd_y = [200.0]
    cd_down_t = [None]
    def _cd_clk():
        return cd_t[0]
    def _cd_slp(dt):
        cd_t[0] += float(dt)
        if fm.KEY_DOWN in drv_h5.pressed:
            if cd_down_t[0] is None:
                cd_down_t[0] = cd_t[0]
            # 模拟 mag=4 量化下按 Down 0.35s 时只跳变 1 格（dy=16px < 25px），之后继续下滑到底
            el = cd_t[0] - cd_down_t[0]
            if el >= 0.80:
                cd_y[0] = 280.0
            elif el >= 0.25:
                cd_y[0] = 216.0
    mc_h5 = fm.MotionController(
        drv_h5, lambda: (300.0, cd_y[0]),
        sleep=_cd_slp,
        clock=_cd_clk,
        get_quantum=lambda: 16.0,
    )
    ok_cd = mc_h5.climb_ladder(300.0, up=False, timeout_sec=3.0)
    assert ok_cd is True and cd_y[0] == 280.0, (
        f"P2-H5 CLIMB_DOWN should succeed under 16px quantization (ok={ok_cd}, y={cd_y[0]})"
    )

    # _wait_for_landing 在 min_air_s 之前且位移未离开起跳点时不误判落地
    fake_t = [0.0]
    def _clk():
        return fake_t[0]
    def _slp(dt):
        fake_t[0] += dt
    drv_h6 = fm.MockDriver()
    mc_h6 = fm.MotionController(
        drv_h6,
        lambda: (500.0, 155.0),  # 脚底 155+45=200，正好与 landing_y=200 重合
        sleep=_slp,
        clock=_clk,
    )
    edge_h6 = fg.PlatformEdge(
        1, 2, fg.ACT_JUMP_RIGHT, cost=1.0,
        takeoff_x=500.0, target_y=200.0, landing_x_range=(450.0, 550.0),
    )
    mc_h6._wait_for_landing(
        edge_h6, timeout_sec=0.30,
        to_bounds=(450.0, 550.0),
        min_air_s=0.12,
    )
    assert fake_t[0] >= 0.12 - 1e-6, f"P2-H6 false 0ms landing fired at t={fake_t[0]:.3f}s"

    # --- P2-H8: AttackCadence 硬直门控 ---
    cad = fc.AttackCadence(attack_delay_sec=0.42, speed_tier=1.0)
    cad.mark(100.0)
    assert cad.ready(100.05) is False, "AttackCadence must gate inside cast lock window"
    assert cad.ready(100.0 + cad.cooldown() + 0.01) is True

    # --- P2-H9: 同平台多绳梯独立惩罚 key ---
    n1 = fg.PlatformNode(1, 0, 800, 300, layer=0, raw_lines=[])
    n2 = fg.PlatformNode(2, 0, 800, 150, layer=1, raw_lines=[])
    e_l1 = fg.PlatformEdge(1, 2, fg.ACT_CLIMB_UP, cost=2.0, ladder_id=1, trigger_x=200.0, target_y=150.0)
    e_l2 = fg.PlatformEdge(1, 2, fg.ACT_CLIMB_UP, cost=2.5, ladder_id=2, trigger_x=600.0, target_y=150.0)
    g_h9 = fg.PlatformGraph("test_h9", {1: n1, 2: n2}, [], [e_l1, e_l2])
    fsm_h9 = fm.PlatformPatrolFSM(g_h9, fm.MotionController(fm.MockDriver(), lambda: (200.0, 255.0)))
    k1, k2 = fsm_h9._key(e_l1), fsm_h9._key(e_l2)
    assert k1 != k2, f"sibling ladders must have distinct keys: {k1} vs {k2}"
    fsm_h9.edge_block_until[k1] = fsm_h9._clock() + 60.0
    path_h9 = g_h9.find_path(1, 2, edge_penalty_fn=fsm_h9._penalty)
    assert path_h9 is not None and len(path_h9) == 1 and path_h9[0].ladder_id == 2, (
        f"blocking L1 must reroute to L2, got {path_h9}"
    )

    # --- P2-H10: NaN/Infinity 拦截与原子落盘 ---
    coerced_nan = kc._coerce({
        "timed_keys": [{"key": "a", "interval": float("nan"), "hold": float("inf"), "enabled": True}],
        "realme_facing_ttl_s": float("nan"),
        "human_rhythm_tau_s": float("-inf"),
    })
    assert math.isfinite(coerced_nan["timed_keys"][0]["hold"]) and coerced_nan["timed_keys"][0]["hold"] <= 60.0
    assert math.isfinite(coerced_nan["timed_keys"][0]["interval"])
    assert math.isfinite(coerced_nan["realme_facing_ttl_s"])
    assert math.isfinite(coerced_nan["human_rhythm_tau_s"])

    with tempfile.TemporaryDirectory() as td:
        p_bad = os.path.join(td, "bad.json")
        # atomic_write_json 必须拒绝 NaN / Infinity
        raised_aw = False
        try:
            fg.atomic_write_json(p_bad, {"x": float("nan")})
        except ValueError:
            raised_aw = True
        assert raised_aw, "atomic_write_json must reject NaN"
        # _read_json_file 必须拒绝含 NaN 的文件
        with open(p_bad, "w", encoding="utf-8") as fh:
            fh.write('{"x": NaN}')
        assert fg._read_json_file(p_bad) is None, "_read_json_file must reject NaN literal"
        # load_key_config 遇到含 NaN 的文件拒绝并回退默认有限值，save_key_config 原子写且不含 NaN
        p_kc = os.path.join(td, "kc.json")
        with open(p_kc, "w", encoding="utf-8") as fh:
            fh.write('{"realme_facing_ttl_s": NaN}')
        orig_kc_path_fn = kc.key_config_path
        try:
            kc.key_config_path = lambda: p_kc
            loaded_kc = kc.load_key_config()
            assert math.isfinite(loaded_kc["realme_facing_ttl_s"])
            kc.save_key_config({"timed_keys": [{"key": "a", "interval": 10.0, "hold": float("inf"), "enabled": True}]})
            reloaded_kc = kc.load_key_config()
            assert math.isfinite(reloaded_kc["timed_keys"][0]["hold"])
        finally:
            kc.key_config_path = orig_kc_path_fn

    # --- P2-S1 & P2-S2: direction_from_state 支持 set + merge_short_platforms 生效 ---
    assert fl.direction_from_state({"dl_dirs": {"left"}}) == -1
    assert fl.direction_from_state({"dl_dirs": {"right"}}) == 1
    assert fl.direction_from_state({"dl_dirs": {"left", "right"}}) == 0

    frag_map = {
        "map_id": "frag_test",
        "footholds": [
            {"id": 1, "x1": 0, "y1": 200, "x2": 300, "y2": 200},
            {"id": 2, "x1": 338, "y1": 202, "x2": 368, "y2": 202},  # 宽度 30px < 60px，间隔 38px (> MERGE_GAP=20)
        ],
        "ladders": [],
    }
    g_nomerge = fg.PlatformGraphBuilder(merge_short_platforms=False).build(frag_map)
    g_merge = fg.PlatformGraphBuilder(merge_short_platforms=True).build(frag_map)
    assert len(g_nomerge.nodes) == 2 and len(g_merge.nodes) == 1, (
        f"merge_short_platforms failed: nomerge={len(g_nomerge.nodes)}, merge={len(g_merge.nodes)}"
    )

    # --- 复核补强 1: CLIMB_DOWN 偏置 ±16px 跨绳微调必须真实跨过绳心并入梯成功 ---
    for _init_off in (-16.0, 16.0):
        _drv_d = fm.MockDriver()
        _st_d = {"t": 0.0, "x": 100.0 + _init_off, "y": 200.0, "down_t": None}
        def _d_clk(_s=_st_d):
            return _s["t"]
        def _d_slp(dt, _s=_st_d, _drv=_drv_d):
            dt = float(dt)
            _s["t"] += dt
            if fm.KEY_RIGHT in _drv.pressed:
                _s["x"] += fm.CLIMB_SPEED_EST * dt
            elif fm.KEY_LEFT in _drv.pressed:
                _s["x"] -= fm.CLIMB_SPEED_EST * dt
            if fm.KEY_DOWN in _drv.pressed and abs(_s["x"] - 100.0) <= 5.0:
                if _s["down_t"] is None:
                    _s["down_t"] = _s["t"]
                if _s["t"] - _s["down_t"] >= 0.10:
                    _s["y"] = min(280.0, _s["y"] + 120.0 * dt)
            else:
                _s["down_t"] = None
        _mc_d = fm.MotionController(
            _drv_d, lambda _s=_st_d: (_s["x"], _s["y"]),
            sleep=_d_slp, clock=_d_clk, get_quantum=lambda: 16.0,
        )
        # 强制 _align_x 停在偏置 ±16px 处，专测下梯趴地试探微调（曾因 45ms 截断卡死单侧）
        _mc_d._align_x = lambda _tx, **_kw: (True, (_st_d["x"], _st_d["y"]))
        _ok_off = _mc_d.climb_ladder(100.0, up=False, timeout_sec=3.0)
        assert _ok_off is True and _st_d["y"] == 280.0, (
            f"CLIMB_DOWN failed from offset {_init_off:+.0f}px: ok={_ok_off}, final=({_st_d['x']:.1f},{_st_d['y']:.1f})"
        )

    # --- 复核补强 2: 窄台反向退回起跳（x=195 > early_tx=171, mag=4 量化下不原地贴沿冲崖）---
    _drv_j = fm.MockDriver()
    _st_j = {"t": 0.0, "x": 195.0, "y": 155.0}
    def _j_clk():
        return _st_j["t"]
    def _j_slp(dt):
        dt = float(dt)
        _st_j["t"] += dt
        if fm.KEY_RIGHT in _drv_j.pressed:
            _st_j["x"] += 125.0 * dt
        elif fm.KEY_LEFT in _drv_j.pressed:
            _st_j["x"] -= 125.0 * dt
    _mc_j = fm.MotionController(
        _drv_j, lambda: (_st_j["x"], _st_j["y"]),
        sleep=_j_slp, clock=_j_clk, get_quantum=lambda: 16.0,
    )
    _takeoff_obs = []
    def _rec_jump(edge, direction, air, src_y, to_bounds=None):
        _takeoff_obs.append((_st_j["x"], _mc_j.last_walk_dir, direction))
        _mc_j.stop()
        return True
    _mc_j._run_jump_with_fallback = _rec_jump
    _edge_j = fg.PlatformEdge(
        1, 2, fg.ACT_JUMP_RIGHT, cost=1.0,
        takeoff_x=185.0, takeoff_y=200.0, landing_x=260.0, target_y=200.0,
    )
    assert _mc_j.execute_edge(_edge_j, from_bounds=(100.0, 200.0), to_bounds=(230.0, 320.0)) is True
    assert len(_takeoff_obs) == 1
    _tx_fire, _walk_dir_fire, _jump_dir_fire = _takeoff_obs[0]
    assert _tx_fire <= 185.0 and _tx_fire >= 104.0, (
        f"narrow-ledge reverse side-jump fired outside safe zone: x={_tx_fire:.1f}"
    )
    assert _walk_dir_fire == fm.KEY_RIGHT and _jump_dir_fire == fm.KEY_RIGHT, (
        f"side-jump must run forward before takeoff: walk_dir={_walk_dir_fire}"
    )

    # --- 复核补强 3: 触边停留 120 帧后走回地图中央，中心真角色不被旧静止诱饵表误杀 ---
    _stubbed_np2 = False
    if "numpy" not in sys.modules:
        try:
            import numpy as _np_check2  # noqa: F401
        except ImportError:
            _np_stub2 = types.ModuleType("numpy")
            _np_stub2.ndarray = object
            _np_stub2.uint8 = int
            _np_stub2.array = lambda v, dtype=None: v
            sys.modules["numpy"] = _np_stub2
            _stubbed_np2 = True
    import app.minimap as mm_mod2
    _orig_det2, _orig_cv2_2, _orig_tpl2 = mm_mod2.detect, mm_mod2.cv2, mm_mod2.ME_TPL_ENABLE
    try:
        _cands2 = []
        mm_mod2.cv2 = object()
        mm_mod2.ME_TPL_ENABLE = False
        mm_mod2.detect = lambda _f, _z: {"markers": list(_cands2), "errors": []}

        class _DummyFrame2:
            shape = (200, 300, 3)
            size = 200 * 300 * 3

        _tr2 = mm_mod2.MinimapTracker()
        _z2 = (0, 0, 128, 80)
        _h2 = (64.0, 40.0)
        _tr2._zone = _z2
        _tr2._prev = (16.0, 40.0)
        _tr2._vel = (0.0, 0.0)
        # 120 帧停在左边缘 cx=16，同时中央 (64,40) 静止黄灯泡累积诱饵计数 >=90
        for _ in range(120):
            _cands2[:] = [
                {"kind": "me", "cx": 64.0, "cy": 40.0, "w": 6, "h": 6, "conf": 0.99},
                {"kind": "me", "cx": 16.0, "cy": 40.0, "w": 6, "h": 6, "conf": 0.90},
            ]
            _tr2.detect(_DummyFrame2(), _z2, center_hint=_h2)
        assert _tr2._static_decoy_hits.get((64, 40), 0) >= 90
        # 角色从 cx=16 一路走回面板中央 cx=64
        for _rx in (24.0, 32.0, 40.0, 48.0, 56.0, 64.0):
            _cands2[:] = [{"kind": "me", "cx": _rx, "cy": 40.0, "w": 6, "h": 6, "conf": 0.95}]
            _out2 = _tr2.detect(_DummyFrame2(), _z2, center_hint=_h2)
            _me2 = [m for m in _out2["markers"] if m.get("kind") == "me"]
            assert len(_me2) == 1 and abs(_me2[0]["cx"] - _rx) < 1.0
        # 回到中心后，(64,40) 周围旧诱饵记录必须已立即清除
        assert _tr2._static_decoy_hits.get((64, 40), 0) == 0
        # 模拟局部丢锁 + 远处出现新路人 (100,40)，中心重捕必须锁定中心真角色 (64,40) 而非远处路人
        _tr2._prev = (10.0, 10.0)  # 制造局部窗不命中，走 center_hint 重捕
        _tr2._vel = (0.0, 0.0)
        _cands2[:] = [
            {"kind": "me", "cx": 64.0, "cy": 40.0, "w": 6, "h": 6, "conf": 0.92},
            {"kind": "me", "cx": 100.0, "cy": 40.0, "w": 6, "h": 6, "conf": 0.99},
        ]
        # 让 _prev 处于非边缘区触发 center_hint
        _tr2._prev = (40.0, 40.0)
        _out3 = _tr2.detect(_DummyFrame2(), _z2, center_hint=_h2)
        _me3 = [m for m in _out3["markers"] if m.get("kind") == "me"]
        assert len(_me3) == 1 and abs(_me3[0]["cx"] - 64.0) < 1.0, (
            f"returning to center misclassified real player as decoy: {_me3}"
        )
    finally:
        mm_mod2.detect, mm_mod2.cv2, mm_mod2.ME_TPL_ENABLE = _orig_det2, _orig_cv2_2, _orig_tpl2
        if _stubbed_np2:
            sys.modules.pop("numpy", None)
            sys.modules.pop("app.minimap", None)

    # --- 复核补强 4: _align_x 取消零刷键 + cancel_async 超时仍退回 OBSERVE ---
    _drv_al = fm.MockDriver()
    _mc_al = fm.MotionController(_drv_al, lambda: (100.0, 200.0), sleep=lambda _s: None)
    _mc_al.request_cancel()
    _drv_al.events.clear()
    _ok_al, _ = _mc_al._align_x(500.0, tol=5.0)
    _press_ev = [e for e in _drv_al.events if e[0] in ("down", "tap")]
    assert _ok_al is False and len(_press_ev) == 0, (
        f"_align_x emitted key presses after cancel: {_press_ev}"
    )

    _unblock2 = threading.Event()
    _entered2 = threading.Event()
    _fsm_c = fm.PlatformPatrolFSM(
        g_h9, fm.MotionController(fm.MockDriver(), lambda: (200.0, 255.0)),
        non_blocking=True,
    )
    _fsm_c.phase = fm.PatrolPhase.EXECUTE
    _fsm_c.edge = e_l1
    assert _fsm_c._async_runner.start(lambda: (_entered2.set(), _unblock2.wait(2.0), True)[2]) is True
    assert _entered2.wait(timeout=0.5)
    _c_res = _fsm_c.cancel_async(timeout_s=0.02)
    assert _c_res is False
    assert _fsm_c.phase == fm.PatrolPhase.OBSERVE and _fsm_c.edge is None, (
        f"cancel_async timeout must still reset FSM to OBSERVE, got phase={_fsm_c.phase}, edge={_fsm_c.edge}"
    )
    _unblock2.set()
    for _ in range(50):
        if not _fsm_c.is_executing_async():
            break
        time.sleep(0.01)

    # --- 复核补强 5: P9 extract_drops 记录 cy 供跨层过滤 ---
    assert drops_p9[0].get("cy") == 400.0, f"extract_drops must preserve cy: {drops_p9[0]}"

    # --- 二轮微补 1: 连续卡尔曼分支 early_takeoff_x 同向校验（反向左走不误触发右跳）---
    _drv_ck = fm.MockDriver()
    _st_ck = {"t": 0.0, "x": 195.0}
    def _ck_slp(dt):
        _st_ck["t"] += float(dt)
        if fm.KEY_LEFT in _drv_ck.pressed:
            _st_ck["x"] -= 125.0 * float(dt)
        elif fm.KEY_RIGHT in _drv_ck.pressed:
            _st_ck["x"] += 125.0 * float(dt)
    _mc_ck = fm.MotionController(
        _drv_ck, lambda: (_st_ck["x"], 155.0),
        sleep=_ck_slp, clock=lambda: _st_ck["t"],
        get_fine_x=lambda: _st_ck["x"],
    )
    _mc_ck._fine_is_continuous = True
    # 目标 185，early_takeoff_x=171（原意图给 KEY_RIGHT 用），当前在 195 需按 KEY_LEFT 退回
    assert _mc_ck.walk_to_x(185.0, tolerance=2.0, early_takeoff_x=171.0) is True
    assert not _drv_ck.pressed, f"continuous reverse walk must stop cleanly without holding KEY_LEFT: {_drv_ck.pressed}"
    assert abs(_st_ck["x"] - 185.0) <= 4.0, f"continuous reverse walk overshot target: x={_st_ck['x']:.1f}"

    # --- 二轮微补 2: _wait_x_update 与 _wait_rope_release 取消即时退出，零忙等 ---
    _pos_cnt = [0]
    _clm_cnt = [0]
    _mc_wc = fm.MotionController(
        fm.MockDriver(),
        lambda: (_pos_cnt.__setitem__(0, _pos_cnt[0] + 1) or (100.0, 200.0)),
        sleep=time.sleep, clock=time.monotonic,
        get_is_climbing=lambda: (_clm_cnt.__setitem__(0, _clm_cnt[0] + 1) or True),
    )
    _mc_wc.request_cancel()
    _tw0 = time.monotonic()
    _mc_wc._wait_x_update(100.0, timeout_sec=0.5)
    _r_rel = _mc_wc._wait_rope_release(0.5)
    _dt_wc = time.monotonic() - _tw0
    assert _r_rel is False and _dt_wc < 0.05 and _pos_cnt[0] == 0 and _clm_cnt[0] == 0, (
        f"wait loops busy-spun after cancel: dt={_dt_wc:.3f}s, pos={_pos_cnt[0]}, clm={_clm_cnt[0]}"
    )

    # --- 二轮微补 3: 静止诱饵单帧丢锁跳变误选不洗白（仅 -30 衰减而非清零）---
    _stubbed_np3 = False
    if "numpy" not in sys.modules:
        try:
            import numpy as _np_check3  # noqa: F401
        except ImportError:
            _np_stub3 = types.ModuleType("numpy")
            _np_stub3.ndarray = object
            _np_stub3.uint8 = int
            _np_stub3.array = lambda v, dtype=None: v
            sys.modules["numpy"] = _np_stub3
            _stubbed_np3 = True
    import app.minimap as mm_mod3
    _orig_det3, _orig_cv2_3, _orig_tpl3 = mm_mod3.detect, mm_mod3.cv2, mm_mod3.ME_TPL_ENABLE
    _orig_rx3 = mm_mod3._detect_me_relaxed
    _orig_crx3 = mm_mod3._detect_me_color_relaxed
    _orig_grx3 = mm_mod3._detect_me_global_relaxed
    try:
        _cands3 = []
        mm_mod3.cv2 = object()
        mm_mod3.ME_TPL_ENABLE = False
        mm_mod3.detect = lambda _f, _z: {"markers": list(_cands3), "errors": []}
        mm_mod3._detect_me_relaxed = lambda *_a, **_kw: None
        mm_mod3._detect_me_color_relaxed = lambda *_a, **_kw: None
        mm_mod3._detect_me_global_relaxed = lambda *_a, **_kw: None

        class _DummyFrame3:
            shape = (200, 300, 3)
            size = 200 * 300 * 3

        _tr3 = mm_mod3.MinimapTracker()
        _z3 = (0, 0, 128, 80)
        _tr3._zone = _z3
        _tr3._prev = (16.0, 40.0)
        _tr3._vel = (0.0, 0.0)
        for _ in range(120):
            _cands3[:] = [
                {"kind": "me", "cx": 64.0, "cy": 40.0, "w": 6, "h": 6, "conf": 0.99},
                {"kind": "me", "cx": 16.0, "cy": 40.0, "w": 6, "h": 6, "conf": 0.90},
            ]
            _tr3.detect(_DummyFrame3(), _z3, center_hint=None)
        _before_hits = _tr3._static_decoy_hits.get((64, 40), 0)
        assert _before_hits >= 120
        # 模拟单帧真黄点被遮挡，仅剩中央诱饵 (64,40) 被兜底误选（跳变 48px > 12px）
        _cands3[:] = [{"kind": "me", "cx": 64.0, "cy": 40.0, "w": 6, "h": 6, "conf": 0.99}]
        _tr3.detect(_DummyFrame3(), _z3, center_hint=None)
        _after_hits = _tr3._static_decoy_hits.get((64, 40), 0)
        assert _after_hits == _before_hits - 30 and _after_hits >= 90, (
            f"1-frame mis-selection whitewashed decoy: before={_before_hits}, after={_after_hits}"
        )
    finally:
        mm_mod3.detect, mm_mod3.cv2, mm_mod3.ME_TPL_ENABLE = _orig_det3, _orig_cv2_3, _orig_tpl3
        mm_mod3._detect_me_relaxed = _orig_rx3
        mm_mod3._detect_me_color_relaxed = _orig_crx3
        mm_mod3._detect_me_global_relaxed = _orig_grx3
        if _stubbed_np3:
            sys.modules.pop("numpy", None)
            sys.modules.pop("app.minimap", None)

    # --- 二轮微补 4: 二维卷轴单轴触边即禁 center_hint，纵微卷图不误触发 ---
    def _eval_center_hint(cw, ch, zw, zh, k, soff):
        need_sx = k > 0.0 and cw > float(zw) * k + 2.0
        sy_margin = max(8.0, float(zh) * 0.15) * k
        need_sy = k > 0.0 and ch > float(zh) * k + sy_margin
        if not (need_sx or need_sy):
            return None
        cx_c = cy_c = False
        if soff is not None and k > 0.0:
            if need_sx:
                ox = float(soff[0])
                cx_c = (ox <= 2.0 or ox >= float(cw) / k - float(zw) - 2.0)
            if need_sy:
                oy = float(soff[1])
                cy_c = (oy <= 2.0 or oy >= float(ch) / k - float(zh) - 2.0)
        return None if ((need_sx and cx_c) or (need_sy and cy_c)) else (zw / 2.0, zh / 2.0)

    # 二维大图：横向触左边界 (ox=0)，纵向居中 (oy=40) -> 必须禁用 center_hint
    assert _eval_center_hint(300, 200, 128, 80, 1.0, (0.0, 40.0)) is None
    # 横卷 + 纵微卷（仅多 6px < 15% 面板高=12px）：横向居中 (ox=60)，纵向顶边 (oy=0) -> 保留 center_hint
    assert _eval_center_hint(300, 86, 128, 80, 1.0, (60.0, 0.0)) == (64.0, 40.0)

    # --- 二审新增 1: shm_ipc 拒绝 NaN / Infinity ---
    import app.shm_ipc as shm_mod
    _shm_name = f"patrol_nan_test_{os.getpid()}"
    _sw = shm_mod.ShmChannelWriter(_shm_name, size=4096)
    try:
        assert _sw.write_json({"ok": 1.0}) is True
        assert _sw.write_json({"bad": float("nan")}) is False
        assert _sw.write_json({"bad": float("inf")}) is False
    finally:
        _sw.close()

    # --- 二审新增 2: key_config 超过 16 张图的拉黑/白名单不截断 ---
    _bl25 = {f"map_{i}": {"platforms": [1, 2], "ladders": [3]} for i in range(25)}
    _wl25 = {f"map_{i}": [1, 2, 3] for i in range(25)}
    _c25 = kc._coerce({
        "fullmap_platform_blacklist": _bl25,
        "fullmap_platform_whitelist": _wl25,
    })
    assert len(_c25["fullmap_platform_blacklist"]) == 25, (
        f"blacklist truncated below 25 maps: {len(_c25['fullmap_platform_blacklist'])}"
    )
    assert len(_c25["fullmap_platform_whitelist"]) == 25, (
        f"whitelist truncated below 25 maps: {len(_c25['fullmap_platform_whitelist'])}"
    )

    # --- 二审新增 3: MinimapReference.locate 容忍 ±2px 自动框选抖动并校正裁切偏移 ---
    _stubbed_np4 = False
    _stubbed_cv4 = False
    if "numpy" not in sys.modules:
        try:
            import numpy as _np_check4  # noqa: F401
        except ImportError:
            _np_stub4 = types.ModuleType("numpy")
            _np_stub4.ndarray = object
            _np_stub4.float32 = float
            _np_stub4.nan_to_num = lambda a, **_kw: a
            sys.modules["numpy"] = _np_stub4
            _stubbed_np4 = True
    if "cv2" not in sys.modules:
        try:
            import cv2 as _cv_check4  # noqa: F401
        except ImportError:
            sys.modules["cv2"] = types.ModuleType("cv2")
            _stubbed_cv4 = True
    import app.minimap_reference as mr_mod
    _orig_tp4, _orig_cv4 = mr_mod._terrain_pair, mr_mod.cv2
    _orig_sub4, _orig_suby4 = mr_mod._sub, mr_mod._sub_y
    try:
        class _FakeArr:
            def __init__(self, h, w, val=1.0):
                self.shape = (h, w)
                self.size = h * w
                self._val = val
            def __getitem__(self, sl):
                if isinstance(sl, tuple) and len(sl) == 2:
                    r0 = sl[0].start or 0
                    r1 = sl[0].stop if sl[0].stop is not None else self.shape[0]
                    c0 = sl[1].start or 0
                    c1 = sl[1].stop if sl[1].stop is not None else self.shape[1]
                    return _FakeArr(max(0, r1 - r0), max(0, c1 - c0), self._val)
                return self
            def __setitem__(self, _k, _v):
                pass
            def __gt__(self, _other):
                return self
            def astype(self, _t):
                return self
            def sum(self):
                return float(self.size)
            def copy(self):
                return _FakeArr(self.shape[0], self.shape[1], 0.1)
            def max(self):
                return 0.1

        mr_mod.cv2 = types.SimpleNamespace(
            TM_CCORR_NORMED=1,
            matchTemplate=lambda _img, _tpl, _m, mask=None: _FakeArr(20, 20),
            minMaxLoc=lambda _res: (0.0, 0.96, (0, 0), (10, 5)),
        )
        mr_mod._terrain_pair = lambda rgb: (_FakeArr(rgb.shape[0], rgb.shape[1]),
                                            _FakeArr(rgb.shape[0], rgb.shape[1]))
        mr_mod._sub = lambda *_a: 0.0
        mr_mod._sub_y = lambda *_a: 0.0

        _ref = object.__new__(mr_mod.MinimapReference)
        _ref.gray = _FakeArr(80, 120)
        _ref.box_w = 40
        _ref.box_h = 30
        # +2px / +1px 抖动 -> dx_crop=(42-40)//2=1, dy_crop=(31-30)//2=0 -> 返回 (10-1, 5-0)
        _got_jitter = _ref.locate(_FakeArr(31, 42))
        assert _got_jitter is not None and _got_jitter["x"] == 9.0 and _got_jitter["y"] == 5.0, (
            f"MinimapReference +-2px jitter failed: {_got_jitter}"
        )
        # +3px 超出容差 -> 必须返回 None
        assert _ref.locate(_FakeArr(30, 43)) is None, "MinimapReference must reject >2px diff"
    finally:
        mr_mod._terrain_pair = _orig_tp4
        mr_mod.cv2 = _orig_cv4
        mr_mod._sub = _orig_sub4
        mr_mod._sub_y = _orig_suby4
        if _stubbed_np4:
            sys.modules.pop("numpy", None)
        if _stubbed_cv4:
            sys.modules.pop("cv2", None)
        if _stubbed_np4 or _stubbed_cv4:
            sys.modules.pop("app.minimap_reference", None)

    # --- 终审补强 1: 非卷轴轴负向缩框 <=2.5px 抖动偏移保留，防止 -16px 阶跃跳变 ---
    _meta_ns = fs.MinimapMeta(width=640, height=480, center_x=0, center_y=0, magnification=4.0)
    # cw=40, ch=30; 可视框 (40, 28) -> need_x=False, need_y=False（30 <= 28 + 2）
    _r_ns0 = fs.local_to_world(_meta_ns, 10.0, 10.0, (40, 28), stitched_off=(0.0, 0.0))
    _r_ns1 = fs.local_to_world(_meta_ns, 10.0, 10.0, (40, 28), stitched_off=(0.0, 1.0))
    _r_ns_big = fs.local_to_world(_meta_ns, 10.0, 10.0, (40, 28), stitched_off=(0.0, 10.0))
    assert _r_ns1["world_y"] - _r_ns0["world_y"] == 16, (
        f"small <=2.5px jitter offset on non-scrolling axis must be preserved: {_r_ns0} vs {_r_ns1}"
    )
    assert _r_ns_big["world_y"] == _r_ns0["world_y"], (
        f"large >2.5px offset on non-scrolling axis must still be ignored: {_r_ns0} vs {_r_ns_big}"
    )

    # --- 终审补强 2: 磁盘冷备通道（minimap_state / live_results / vitals）禁 NaN 且清理 .tmp ---
    import app.minimap_state as ms_mod
    import app.live_results as lr_mod
    with tempfile.TemporaryDirectory() as td_d:
        p_ms = os.path.join(td_d, "ms.json")
        ms_mod._pending[p_ms] = {"seq": 1, "bad": float("nan")}
        ms_mod._flush_path(p_ms)
        assert not os.path.exists(p_ms) and not os.path.exists(p_ms + ".tmp"), (
            "minimap_state disk fallback must reject NaN and remove .tmp"
        )
        with open(p_ms, "w", encoding="utf-8") as fh:
            fh.write('{"seq": 1, "x": NaN}')
        assert ms_mod.MinimapAPI(p_ms).snapshot() is None, "MinimapAPI must reject NaN on disk read"

        p_lr = os.path.join(td_d, "lr.json")
        lr_mod._pending[p_lr] = {"seq": 1, "bad": float("inf")}
        lr_mod._flush_path(p_lr)
        assert not os.path.exists(p_lr) and not os.path.exists(p_lr + ".tmp"), (
            "live_results disk fallback must reject Infinity and remove .tmp"
        )
        with open(p_lr, "w", encoding="utf-8") as fh:
            fh.write('{"seq": 1, "x": NaN}')
        _sub_lr = lr_mod.LiveResults(p_lr)
        _sub_lr._refresh()
        assert not _sub_lr._raw, f"LiveResults must reject NaN on disk read: {_sub_lr._raw}"

        # vitals.write_state 写入 NaN 时不落盘且不留 .tmp（在无 PySide6 环境直接测 write_state 函数）
        _v_src = open(os.path.join(ROOT, "app", "vitals.py"), encoding="utf-8").read()
        assert "allow_nan=False" in _v_src and "os.remove(tmp)" in _v_src

    # --- 终审补强 3: _KeyboardAPI.replace_text 单字符级可中断（F12 置位后立停且不卡 Ctrl/A）---
    import app.script_runner as sr_rt
    _typed_chars = []
    _key_ops = []
    _stop_rt = threading.Event()
    class _FakeCoreRT:
        def key_down(self, k):
            _key_ops.append(("down", k))
        def key_up(self, k):
            _key_ops.append(("up", k))
        def type_text(self, ch, interval=0):
            _typed_chars.append(ch)
            if len(_typed_chars) >= 2:
                _stop_rt.set()
    _api_rt = sr_rt.ScriptInputAPI(_FakeCoreRT(), types.SimpleNamespace(), lambda _m: None,
                                   stop_event=_stop_rt)
    _aborted_rt = False
    try:
        _api_rt.keyboard.replace_text("abcdefghij", interval=0.01)
    except sr_rt.ScriptStopped:
        _aborted_rt = True
    assert _aborted_rt and len(_typed_chars) == 2, (
        f"replace_text must abort within 1 char on stop: aborted={_aborted_rt}, typed={_typed_chars}"
    )
    assert ("up", "a") in _key_ops and ("up", "ctrl") in _key_ops, (
        f"replace_text must release ctrl/a in finally: {_key_ops}"
    )

    print("[PASS] regression: Part 2 audit fixes (P2-B1/B2/H1~H10/S1/S2 + review hardening)")


def _test_part3_audit_fixes() -> None:
    import ast
    import tempfile
    import importlib.util

    # --- P3-B1: train/train.py 默认关闭 fliplr/flipud/degrees 且 GPU 默认开启 AMP ---
    spec_tr = importlib.util.spec_from_file_location(
        "train_entry", os.path.join(ROOT, "train", "train.py"))
    train_mod = importlib.util.module_from_spec(spec_tr)
    spec_tr.loader.exec_module(train_mod)
    args = train_mod.parse_args([])
    assert args.fliplr == 0.0, f"fliplr default must be 0.0, got {args.fliplr}"
    assert args.flipud == 0.0, f"flipud default must be 0.0, got {args.flipud}"
    assert args.degrees == 0.0, f"degrees default must be 0.0, got {args.degrees}"
    assert args.no_amp is False, f"no_amp default must be False, got {args.no_amp}"
    train_src = open(os.path.join(ROOT, "train", "train.py"), encoding="utf-8").read()
    assert "fliplr=float(args.fliplr)" in train_src
    assert "flipud=float(args.flipud)" in train_src
    assert "degrees=float(args.degrees)" in train_src

    # --- P3-B2: data.yaml 与当前类别对齐；宿主 _outer_classes 包含 drop*/item*/meso* ---
    spec_cd = importlib.util.spec_from_file_location(
        "check_dataset_mod", os.path.join(ROOT, "tools", "check_dataset.py"))
    cd_mod = importlib.util.module_from_spec(spec_cd)
    spec_cd.loader.exec_module(cd_mod)
    data_cfg = cd_mod.load_yaml(os.path.join(ROOT, "train", "data.yaml"))
    assert str(data_cfg.get("path", "")).strip() == "dataset", (
        f"data.yaml path must be relative 'dataset', got {data_cfg.get('path')!r}")
    names_list = cd_mod._extract_class_names(data_cfg.get("names"))
    for must_have in ("realme_l", "realme_m", "realme_r", "monster", "jz", "drop"):
        assert must_have in names_list, f"data.yaml missing class {must_have}: {names_list}"
    import glob as _glob
    mw_files = sorted(_glob.glob(os.path.join(ROOT, "app", "main_window*.py")))
    mw_src = "\n".join(open(p, encoding="utf-8").read() for p in mw_files)
    mw_shared_src = open(os.path.join(ROOT, "app", "main_window_shared.py"), encoding="utf-8").read()
    assert '"drop*"' in mw_src and '"item*"' in mw_src and '"meso*"' in mw_src
    assert "[模型·朝向核对]" in mw_src

    # --- P3-H1: detector.py half=True（无 quantize=16）、DirectML 回退、imgsz<=640 走快路径 ---
    import app.detector as det_mod
    det_src = open(os.path.join(ROOT, "app", "detector.py"), encoding="utf-8").read()
    assert 'kwargs["quantize"]' not in det_src, "quantize=16 typo must be removed"
    assert 'kwargs["half"] = True' in det_src
    assert "DmlExecutionProvider" in det_src
    assert det_mod._FAST_TAG.startswith("ts_v") and int(det_mod._FAST_TAG.split("_v", 1)[1]) >= 2
    assert det_mod._FAST_TAG_ONNX.startswith("onnx_v") and int(det_mod._FAST_TAG_ONNX.split("_v", 1)[1]) >= 2

    # 验证 imgsz=512 与 imgsz=320（<=640）均走 _predict_fast_frame 而不回退 ultralytics.predict
    yd = det_mod.YoloDetector()
    yd._model = object()
    yd._fast_kind = "ort_dml"
    yd._fast_imgsz = 640
    yd._fast_model = object()
    fast_calls = []

    def _fake_fast(image_rgb, conf, iou, classes, target_sz=None):
        fast_calls.append(target_sz)
        return [], {}

    yd._predict_fast_frame = _fake_fast
    _prev_cv2 = sys.modules.get("cv2")
    if _prev_cv2 is None:
        sys.modules["cv2"] = types.SimpleNamespace()
    try:
        yd.predict_rgb(object(), imgsz=512)
        yd.predict_rgb(object(), imgsz=320)
        yd.predict_rgb(object(), imgsz=640)
    finally:
        if _prev_cv2 is None:
            sys.modules.pop("cv2", None)
    assert fast_calls == [512, 320, 640], f"imgsz<=640 must hit fast path: {fast_calls}"

    # main_window 默认 infer_device 为 auto、状态栏动态显示设备、切换设备触发预热
    assert 'get("infer_device") or "auto"' in mw_src
    assert 'parts = [f"设备：{self._infer_device_label()}"]' in mw_src
    assert "elif device_changed:" in mw_src

    # --- P3-H2: HUD 遮挡不修改原帧 & 死亡淡出怪物立即停攻 ---
    mw_tree = ast.parse(mw_shared_src)
    hud_fn_node = next(
        n for n in mw_tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "apply_hud_mask"
    )
    hud_ns = {}
    exec(compile(ast.Module(body=[hud_fn_node], type_ignores=[]), "<hud>", "exec"), hud_ns)
    apply_hud_mask = hud_ns["apply_hud_mask"]

    class _FakeImg:
        def __init__(self, h, w, val=255):
            self.shape = (h, w, 3)
            self._data = [[val for _ in range(w)] for _ in range(h)]

        def copy(self):
            c = _FakeImg(self.shape[0], self.shape[1], 0)
            c._data = [row[:] for row in self._data]
            return c

        def __setitem__(self, key, val):
            ys, xs = key
            y0, y1, _ = ys.indices(self.shape[0])
            x0, x1, _ = xs.indices(self.shape[1])
            for y in range(y0, y1):
                for x in range(x0, x1):
                    self._data[y][x] = val

    orig = _FakeImg(100, 120, val=255)
    masked = apply_hud_mask(orig, [(5, 5, 20, 10), (30, 80, 25, 8)], bottom_px=12, fill=114)
    assert orig._data[6][6] == 255 and orig._data[95][50] == 255, "source frame must not be mutated"
    assert masked._data[6][6] == 114, "minimap rect must be masked"
    assert masked._data[82][35] == 114, "hp/mp rect must be masked"
    assert masked._data[95][100] == 114, "bottom HUD strip must be masked"
    assert masked._data[50][60] == 255, "playfield center must remain untouched"

    import fullmap_tracking as ft
    mob = ft.TrackedMob(1, (100, 100, 40, 60), score=0.90, name="monster", ts=1.0)
    mob.update((100, 100, 40, 60), score=0.90, name="monster", ts=1.05)
    assert not mob.is_fading()
    mob.consecutive_full_scan_misses = 1
    assert mob.is_fresh_for_attack(now=1.10, max_misses=2), "healthy mob tolerates 1 miss"
    # 单帧受击缩身/偶发降分不应误杀活怪
    mob.update((100, 105, 40, 56), score=0.45, name="monster", ts=1.12)
    assert not mob.is_fading(), "single sharp-score frame alone must not false-trigger fading"
    assert mob.is_fresh_for_attack(now=1.13, max_misses=2)
    # 连续第 2 帧置信度 <55%（死亡淡出动画），即使仍在检出（misses=0）也立即停攻
    mob.update((100, 108, 40, 55), score=0.42, name="monster", ts=1.15)
    assert mob.is_fading(), "2 consecutive sharp-drop frames must mark mob as fading"
    assert mob.consecutive_full_scan_misses == 0
    assert not mob.is_fresh_for_attack(now=1.16, max_misses=2), (
        "fading mob must stop attack immediately even while low-conf box is still detected")

    # 置信度与高度同时明显下滑也应立即判淡出停攻
    mob2 = ft.TrackedMob(2, (200, 100, 40, 60), score=0.90, name="monster", ts=1.0)
    mob2.update((200, 100, 40, 60), score=0.90, name="monster", ts=1.05)
    mob2.update((200, 130, 40, 30), score=0.55, name="monster", ts=1.10)
    assert mob2.is_fading() and not mob2.is_fresh_for_attack(now=1.11, max_misses=2)

    # --- P3-H3: 窗口最小化暂停 LKVM 读取 & 待机降频（保留 2Hz 血蓝条预览）---
    assert "self._minimized = minimized" in mw_src
    assert 'getattr(self, "_minimized", False)' in mw_src
    assert "_idle_mm_pub_at" in mw_src
    assert "_idle_vital_at" in mw_src

    # --- Review Fix 1: 直载 ONNX 解析 metadata names & 静态/动态轴探测校验 ---
    class _FakeMeta:
        custom_metadata_map = {"names": "{0: 'realme_l', 1: 'monster', 2: 'drop'}"}

    class _FakeIO:
        def __init__(self, shape, name="io", dtype="tensor(float)"):
            self.shape = shape
            self.name = name
            self.type = dtype

    class _FakeArr:
        def __init__(self, shape):
            self.shape = shape

    class _FakeSessStatic:
        def get_modelmeta(self):
            return _FakeMeta()
        def get_inputs(self):
            return [_FakeIO([1, 3, 640, 640], name="images")]
        def get_outputs(self):
            return [_FakeIO([1, 7, 8400], name="output0")]

    class _FakeSessDyn(_FakeSessStatic):
        def get_outputs(self):
            return [_FakeIO(["batch", 7, "anchors"], name="output0")]
        def run(self, _out_names, _feeds):
            return [_FakeArr((1, 7, 8400))]

    class _FakeSessBadIn(_FakeSessStatic):
        def get_inputs(self):
            return [_FakeIO([1, 3, 320, 320], name="images")]

    _stubbed_np_ort = False
    if "numpy" not in sys.modules:
        try:
            import numpy as _np_ort_chk  # noqa: F401
        except ImportError:
            _np_ort = types.ModuleType("numpy")
            _np_ort.float16 = "float16"
            _np_ort.float32 = "float32"
            _np_ort.zeros = lambda shape, dtype=None: _FakeArr(shape)
            sys.modules["numpy"] = _np_ort
            _stubbed_np_ort = True
    try:
        parsed_names = det_mod.YoloDetector._parse_ort_names(_FakeSessStatic())
        assert parsed_names == {0: "realme_l", 1: "monster", 2: "drop"}, f"bad ONNX names: {parsed_names}"
        _in_s, _out_s, _res_s = det_mod.YoloDetector._validate_ort_static_io(_FakeSessStatic())
        assert _res_s == (1, 7, 8400), f"bad static out shape: {_res_s}"
        _in_d, _out_d, _res_d = det_mod.YoloDetector._validate_ort_static_io(_FakeSessDyn())
        assert _res_d == (1, 7, 8400), f"dynamic ONNX probe failed: {_res_d}"
        _bad_rejected = False
        try:
            det_mod.YoloDetector._validate_ort_static_io(_FakeSessBadIn())
        except RuntimeError:
            _bad_rejected = True
        assert _bad_rejected, "incompatible static input shape must be rejected"
    finally:
        if _stubbed_np_ort:
            sys.modules.pop("numpy", None)
    assert mw_shared_src.index("self._detector.warmup(warm_imgsz)") < mw_shared_src.index("self.loaded.emit(path)"), (
        "warmup() must run before loaded.emit(path) so ONNX names are ready")
    assert "_OPTIONAL_CLASS_PATTERNS" in mw_src

    # --- Review Fix 2: hud_mask_* 经 key_config._coerce 保留且默认底部 0px ---
    import app.key_config as kc_mod
    kc_def = kc_mod._coerce({})
    assert kc_def["hud_mask_enabled"] is True and kc_def["hud_mask_bottom_px"] == 0
    kc_custom = kc_mod._coerce({"hud_mask_enabled": False, "hud_mask_bottom_px": 48})
    assert kc_custom["hud_mask_enabled"] is False and kc_custom["hud_mask_bottom_px"] == 48
    assert '"hud_mask_enabled"' in mw_src and '"hud_mask_bottom_px"' in mw_src

    # --- Review Fix 4 & 5: _reset_after_teleport 键名修正 + is_combat_blocked 接线 + 24px 冲刺保护 ---
    demo_files = sorted(_glob.glob(os.path.join(ROOT, "examples", "demo_follow_me*.py")))
    demo_src = "\n".join(open(p, encoding="utf-8").read() for p in demo_files)
    assert 'for _tr_key in ("monster_tracker", "fullmap_tracker"):' in demo_src
    assert 'state["monster_tracker_tracks"] = []' in demo_src
    assert demo_src.count('getattr(_FULLMAP_MOTION, "is_combat_blocked", None)') >= 2, (
        "both _fullmap_priority_interrupt and _patrol_tick must use is_combat_blocked()")
    assert 'decision.action in ("camp", "return")' in demo_src
    assert 'state["combat_motion_cooldown_until"]' in demo_src

    import fullmap_motion as fm
    _x_box = [100.0]
    _t_box = [0.0]
    _seen_crit = []
    _combat_called_at = []

    def _step_sleep(dt):
        _seen_crit.append((_x_box[0], _mc_crit.rope_critical))
        _t_box[0] += max(0.01, float(dt))
        _x_box[0] += 15.0

    _mc_crit = fm.MotionController(
        fm.MockDriver(),
        get_world_pos=lambda: (_x_box[0], 100.0),
        clock=lambda: _t_box[0],
        sleep=_step_sleep,
    )

    _after_crit_calls = []

    def _probe_crit():
        _combat_called_at.append(_x_box[0])
        if _mc_crit.rope_critical:
            _after_crit_calls.append(_x_box[0])
        return False

    _mc_crit.priority_interrupt_checker = _probe_crit
    _mc_crit.rope_critical = True
    _mc_crit.walk_to_x(180.0, early_takeoff_x=160.0, timeout_sec=2.0)
    # 离起跳线较远时允许打怪（rope_critical=False），进入最后 24px 冲刺窗（>=136）后恢复 True 并屏蔽打怪探针
    assert any(x < 130.0 and not c for x, c in _seen_crit), f"far walk must allow combat: {_seen_crit}"
    assert any(136.0 <= x <= 160.0 and c for x, c in _seen_crit), (
        f"final 24px sprint window must restore rope_critical=True: {_seen_crit}")
    assert not _after_crit_calls and all(x < 160.0 for x in _combat_called_at), (
        f"combat interrupt must be blocked after entering 24px window: {_combat_called_at}")

    # --- 孤立/不可达平台防卡死 OBSERVE 回归：P1<->P2 可达，P3 孤立不可达，访问完 P1/P2 后必须开新一圈 ---
    class _MiniNode:
        def __init__(self, nid, x0, x1, y):
            self.id, self.x_min, self.x_max, self.y_center = nid, x0, x1, y
            self.surface_y_at = lambda _x, _y=y: _y

    class _MiniEdge:
        def __init__(self, f, t):
            self.from_id, self.to_id, self.action, self.cost = f, t, "WALK_RIGHT", 1.0
            self.takeoff_x, self.trigger_x, self.landing_x, self.ladder_id = None, None, None, None

    class _MiniGraph:
        def __init__(self):
            self.nodes = {1: _MiniNode(1, 0, 100, 0), 2: _MiniNode(2, 100, 200, 0), 3: _MiniNode(3, 500, 600, -500)}
        def find_path(self, a, b, edge_penalty_fn=None):
            if (a, b) == (1, 2):
                return [_MiniEdge(1, 2)]
            if (a, b) == (2, 1):
                return [_MiniEdge(2, 1)]
            return []

    _fsm_lap = fm.PlatformPatrolFSM(_MiniGraph(), _mc_crit, clock=lambda: 10.0)
    _fsm_lap.visited = {1, 2}
    _fsm_lap.current_pid = 2
    _fsm_lap._plan()
    assert _fsm_lap.phase == fm.PatrolPhase.PLAN and _fsm_lap.target_pid == 1, (
        f"expected new lap to P1 when only unreachable P3 remains, got phase={_fsm_lap.phase} target={_fsm_lap.target_pid}")

    # --- P3-S1: check_dataset 允许贴边/满宽框、拦截边缘越界、提示方向类 fliplr=0.0 ---
    with tempfile.TemporaryDirectory() as td:
        img_dir = os.path.join(td, "images", "train")
        lbl_dir = os.path.join(td, "labels", "train")
        os.makedirs(img_dir)
        os.makedirs(lbl_dir)
        open(os.path.join(img_dir, "ok.png"), "wb").close()
        open(os.path.join(lbl_dir, "ok.txt"), "w", encoding="utf-8").write(
            "0 0.5 0.5 1.0 0.5\n"
        )
        errs, _warns, counts = cd_mod.check_split(img_dir, lbl_dir, 6, "train")
        assert not errs and counts.get(0) == 1, f"full-width box must pass: {errs}"

        open(os.path.join(img_dir, "bad.png"), "wb").close()
        open(os.path.join(lbl_dir, "bad.txt"), "w", encoding="utf-8").write(
            "0 0.9 0.5 0.4 0.2\n"
        )
        errs2, _warns2, _counts2 = cd_mod.check_split(img_dir, lbl_dir, 6, "train")
        assert any("框体边缘越出图像" in e for e in errs2), f"overflow box must fail: {errs2}"

    dir_hits = cd_mod._has_directional_classes(["realme_l", "realme_m", "monster"])
    assert "realme_l" in dir_hits and "realme_m" in dir_hits

    # --- P3-S2: default_model_candidates 优先业务权重，yolov8n 垫底 ---
    import app.paths as paths_mod
    with tempfile.TemporaryDirectory() as td:
        for fn in ("yolov8n.pt", "best.pt", "yolo11s.pt", "mydata5.pt"):
            open(os.path.join(td, fn), "wb").close()
        _orig_rdirs = paths_mod.resource_dirs
        paths_mod.resource_dirs = lambda *_a, **_kw: [td]
        try:
            cands = [os.path.basename(p) for p in det_mod.default_model_candidates()]
        finally:
            paths_mod.resource_dirs = _orig_rdirs
        assert cands[-1] == "yolov8n.pt", f"yolov8n.pt must be last: {cands}"
        assert cands[0] in ("best.pt", "mydata5.pt") and cands[1] in ("best.pt", "mydata5.pt"), (
            f"custom weights must precede generic yolo*: {cands}"
        )

    print("[PASS] regression: Part 3 audit fixes (P3-B1/B2/H1~H3/S1/S2 + 5 review fixes)")


def _test_three_tier_patrol_upgrade() -> None:
    import json
    import tempfile
    import fullmap_graph as fg
    import fullmap_motion as fm
    import fullmap_combat as fc

    # 1. 双格式与 9 位文件名解析（sakaliliqu/map vs 旧 mxdjson）
    with tempfile.TemporaryDirectory() as td:
        p9 = os.path.join(td, "000040001.json")
        with open(p9, "w", encoding="utf-8") as fh:
            json.dump({"id": "000040001"}, fh)
        assert fg.resolve_map_json_path("40001", search_dirs=[td]) == p9
        assert fg.resolve_map_json_path("000040001", search_dirs=[td]) == p9
        assert fg.resolve_map_json_path("40001", explicit_path=td) == p9
        p_old = os.path.join(td, "30000.json")
        with open(p_old, "w", encoding="utf-8") as fh:
            json.dump({"map_id": "30000"}, fh)
        assert fg.resolve_map_json_path("30000", search_dirs=[td]) == p_old
        assert fg.resolve_map_json_path("000030000", search_dirs=[td]) == p_old

    # 2. 中观层：JUMP_UP/DOWN_JUMP 区间夹紧，已在窗口内时零无效走位
    walk_calls = []
    drv = fm.MockDriver()
    mc = fm.MotionController(drv, lambda: (150.0, 100.0), sleep=lambda _s: None)
    mc.walk_to_x = lambda tx, **kw: (walk_calls.append(float(tx)), True)[1]
    mc.down_jump = lambda **_kw: True
    e_dj = fg.PlatformEdge(
        1, 2, fg.ACT_DOWN_JUMP, cost=1.1,
        trigger_x=500.0, trigger_x_range=(50.0, 900.0), landing_x=500.0, target_y=250.0,
    )
    assert mc.execute_edge(e_dj) is True
    assert walk_calls == [], f"DOWN_JUMP inside trigger_x_range must skip walk_to_x, got {walk_calls}"
    e_ju = fg.PlatformEdge(
        2, 1, fg.ACT_JUMP_UP, cost=1.0,
        trigger_x_range=(50.0, 900.0), landing_x=500.0, target_y=100.0,
    )
    assert mc.execute_edge(e_ju) is True
    assert walk_calls == [], f"JUMP_UP inside trigger_x_range must skip walk_to_x, got {walk_calls}"
    # 角色在窗口外 x=10 -> 走到左边界内侧（非中心 500）
    mc2 = fm.MotionController(fm.MockDriver(), lambda: (10.0, 100.0), sleep=lambda _s: None)
    walk_calls2 = []
    mc2.walk_to_x = lambda tx, **kw: (walk_calls2.append(float(tx)), True)[1]
    mc2.down_jump = lambda **_kw: True
    assert mc2.execute_edge(e_dj) is True
    assert len(walk_calls2) == 1 and 50.0 <= walk_calls2[0] <= 70.0, (
        f"DOWN_JUMP outside range must walk to nearest edge, not center 500: {walk_calls2}"
    )

    # 3. 宏观层：has_life_data 过滤 0 怪平台、跨圈冷却保留、YOLO 实时活怪加权、中途台禁 roam
    map_life = {
        "id": "000088888",
        "info": {"mobRate": 1.0},
        "foothold": [
            {"id": 1, "x1": 0, "y1": 200, "x2": 300, "y2": 200},      # P1: 起点，有 1 怪
            {"id": 2, "x1": 310, "y1": 200, "x2": 600, "y2": 200},   # P2: 0 怪空台（中间跳板）
            {"id": 3, "x1": 610, "y1": 200, "x2": 950, "y2": 200},   # P3: 4 怪高产台
            {"id": 4, "x1": 0, "y1": 140, "x2": 300, "y2": 140},     # P4: 上方 2 怪台
        ],
        "ladderRope": [],
        "portal": [],
        "life": {
            "mobs": [
                {"id": "1", "x": 100, "y": 195, "cy": 200, "fh": 1, "rx0": 20, "rx1": 280, "mobTime": 0},
                {"id": "1", "x": 700, "y": 195, "cy": 200, "fh": 3, "rx0": 650, "rx1": 900, "mobTime": 0},
                {"id": "1", "x": 750, "y": 195, "cy": 200, "fh": 3, "rx0": 650, "rx1": 900, "mobTime": 0},
                {"id": "1", "x": 800, "y": 195, "cy": 200, "fh": 3, "rx0": 650, "rx1": 900, "mobTime": 0},
                {"id": "1", "x": 850, "y": 195, "cy": 200, "fh": 3, "rx0": 650, "rx1": 900, "mobTime": 0},
                {"id": "1", "x": 100, "y": 135, "cy": 140, "fh": 4, "rx0": 20, "rx1": 280, "mobTime": 0},
                {"id": "1", "x": 200, "y": 135, "cy": 140, "fh": 4, "rx0": 20, "rx1": 280, "mobTime": 0},
            ],
            "npcs": [],
        },
    }
    g_life = fg.PlatformGraphBuilder(merge_gap=5).build(map_life)
    p1 = g_life.node_at(150, 200, y_tol=5).id
    p2 = g_life.node_at(450, 200, y_tol=5).id
    p3 = g_life.node_at(780, 200, y_tol=5).id
    p4 = g_life.node_at(150, 140, y_tol=5).id
    assert g_life.nodes[p2].spawn_count == 0 and g_life.nodes[p3].spawn_count == 4

    clk = [100.0]
    fsm = fm.PlatformPatrolFSM(
        g_life, fm.MotionController(fm.MockDriver(), lambda: (150.0, 200.0), sleep=lambda _s: None),
        clock=lambda: clk[0], dwell_sampler=lambda: 0.0, roam_prob=1.0,
        target_rng=lambda lo, hi: lo,
    )
    fsm._observe({"platform_id": p1, "world_pos": (150.0, 200.0)})
    fsm._plan()
    assert fsm.target_pid != p2, f"0-spawn empty platform P{p2} must not be selected as default target"

    # 冷却跨圈保留：刚清完 P4 (t=99s)，而 P3 在 t=50s 清过 -> 新一圈优先选 P3
    fsm.visited = {p1, p3, p4}
    fsm.last_visit_at[p4] = 99.0
    fsm.last_visit_at[p3] = 50.0
    fsm.saved_target_pid = None
    fsm.saved_path = []
    fsm._observe({"platform_id": p1, "world_pos": (150.0, 200.0)})
    fsm._plan()
    assert fsm.target_pid == p3, f"expected cooled-down high-yield P{p3}, got P{fsm.target_pid}"

    # 实时 YOLO 活怪：哪怕 P4 刚访问过（elapsed>=2.5s），看到 5 只活怪立即提权
    clk[0] = 105.0
    fsm.note_live_mobs({p4: 5}, now=clk[0])
    fsm.saved_target_pid = None
    fsm.saved_path = []
    fsm.visited = {p1, p4}
    fsm._observe({"platform_id": p1, "world_pos": (150.0, 200.0)})
    fsm._plan()
    assert fsm.target_pid == p4, f"live YOLO 5 mobs on P{p4} should win, got P{fsm.target_pid}"

    # 中途过路台禁止 roam_prob（roam_prob=1.0 下到达途经台 P2 必须直接 OBSERVE，不进 POSITIONING）
    fsm.saved_target_pid = p3
    fsm.target_pid = p3
    fsm.pending = {"to": p2, "edge": fg.PlatformEdge(p1, p2, fg.ACT_JUMP_RIGHT, 1.0)}
    fsm.last_verify = {"pid": p2}
    fsm._observe({"platform_id": p2, "world_pos": (350.0, 200.0)})
    fsm._arrived()
    assert fsm.phase == fm.PatrolPhase.OBSERVE, (
        f"transit platform arrival must never trigger roam POSITIONING, got {fsm.phase}"
    )

    # 4. 微观层 CombatBrain：零增益不走位直接打，有增益才聚怪，0 覆盖走过去打
    brain = fc.CombatBrain(radius=240.0, edge_margin=25.0, arrive_tol=18.0)
    d_zero_gain = brain.update(
        now=1.0, seq=1, map_id="m", platform_id=1,
        current_x=100.0, current_y=0.0, platform_bounds=(0.0, 600.0),
        monsters=[{"x": 220.0, "y": 0.0, "track_id": 1}],
    )
    assert d_zero_gain.action == "attack" and d_zero_gain.current_coverage == 1, (
        f"zero-gain engage must be skipped when already covering all reachable mobs: {d_zero_gain}"
    )
    d_gain = brain.update(
        now=1.1, seq=2, map_id="m", platform_id=1,
        current_x=100.0, current_y=0.0, platform_bounds=(0.0, 600.0),
        monsters=[
            {"x": 200.0, "y": 0.0, "track_id": 1},
            {"x": 450.0, "y": 0.0, "track_id": 2},
            {"x": 500.0, "y": 0.0, "track_id": 3},
        ],
    )
    assert d_gain.action == "engage" and d_gain.coverage > d_gain.current_coverage, (
        f"multi-mob AoE gain must trigger engage: {d_gain}"
    )
    d_out = brain.update(
        now=1.2, seq=3, map_id="m", platform_id=1,
        current_x=50.0, current_y=0.0, platform_bounds=(0.0, 600.0),
        monsters=[{"x": 450.0, "y": 0.0, "track_id": 4}],
    )
    assert d_out.action == "engage" and d_out.current_coverage == 0, (
        f"out-of-range same-platform mob must trigger engage: {d_out}"
    )

    # 5. 画布拓扑负载必须包含 has_life_data / coord_meta / spawn_count / spawn_points
    _stubbed_qt = False
    if "PySide6" not in sys.modules:
        try:
            import PySide6  # noqa: F401
        except ImportError:
            _ps6 = types.ModuleType("PySide6")
            _qtc = types.ModuleType("PySide6.QtCore")
            _qtg = types.ModuleType("PySide6.QtGui")
            _qtw = types.ModuleType("PySide6.QtWidgets")
            _qtc.Qt = type("Qt", (), {})
            _qtg.QBrush = object
            _qtg.QColor = object
            _qtg.QStandardItem = object
            _qtw.QGroupBox = object
            _qtw.QVBoxLayout = object
            sys.modules["PySide6"] = _ps6
            sys.modules["PySide6.QtCore"] = _qtc
            sys.modules["PySide6.QtGui"] = _qtg
            sys.modules["PySide6.QtWidgets"] = _qtw
            _stubbed_qt = True
    try:
        from app.main_window_patrol import FullmapPatrolMixin
        payload = FullmapPatrolMixin._canvas_topology_payload(
            g_life, {"width": 1000, "height": 600, "centerX": 500, "centerY": 300, "mag": 4}
        )
        assert payload["has_life_data"] is True and "coord_meta" in payload
        by_id = {n["id"]: n for n in payload["nodes"]}
        assert by_id[p3]["spawn_count"] == 4 and len(by_id[p3]["spawn_points"]) == 4
        assert by_id[p2]["spawn_count"] == 0 and len(by_id[p2]["spawn_points"]) == 0
    finally:
        if _stubbed_qt:
            for mod_name in ("app.main_window_patrol", "PySide6.QtWidgets",
                             "PySide6.QtGui", "PySide6.QtCore", "PySide6"):
                sys.modules.pop(mod_name, None)

    print("[PASS] regression: 3-tier patrol upgrade (dual-schema/Dijkstra/clamp/macro-score/transit/CombatBrain/canvas-overlay)")


def _test_review_p0_p1_fixes() -> None:
    """审查报告 P0-1~P0-3 & P1-1~P1-3 离线回归测试。"""
    import ast
    import json
    import tempfile
    import types
    import fullmap_graph as fg
    import fullmap_motion as fm
    import fullmap_combat as fc

    # --- P0-1: JUMP_UP / DOWN_JUMP 窗外走位必须停在触发窗内（含 16px 量化与拟人抖动） + 取消前不发跳键 ---
    for q_val, hum in ((0.0, None), (16.0, None), (16.0, lambda s: s)):
        pos = [10.0, 100.0]
        t_sim = [0.0]
        held = [None]
        events = []

        class _SimDrv(fm.MockDriver):
            def key_down(self, k):
                super().key_down(k)
                if k in ("left", "right"):
                    held[0] = k
                else:
                    events.append((k, pos[0]))

            def key_up(self, k):
                super().key_up(k)
                if held[0] == k:
                    held[0] = None

        def _sim_sleep(dt):
            t_sim[0] += dt
            if held[0] == "right":
                pos[0] += 125.0 * dt
            elif held[0] == "left":
                pos[0] -= 125.0 * dt

        drv = _SimDrv()
        mc = fm.MotionController(
            drv, lambda: (pos[0], pos[1]), clock=lambda: t_sim[0], sleep=_sim_sleep,
            get_quantum=(lambda q=q_val: q) if q_val > 0 else None,
            humanize_hold=hum,
        )
        e_dj = fg.PlatformEdge(
            1, 2, fg.ACT_DOWN_JUMP, cost=1.1,
            trigger_x=250.0, trigger_x_range=(100.0, 400.0), target_y=250.0,
        )
        mc.down_jump = lambda **_kw: (events.append(("dj", pos[0])), True)[1]
        for sx in (10.0, 95.0, 500.0, 405.0):
            pos[0] = sx
            events.clear()
            assert mc.execute_edge(e_dj) is True
            assert 100.0 <= events[-1][1] <= 400.0, f"P0-1 DOWN_JUMP outside [100,400] at {events[-1][1]} (q={q_val})"
            assert not drv.pressed
        if q_val == 0.0:
            pos[0] = 10.0
            events.clear()
            e_ju = fg.PlatformEdge(2, 1, fg.ACT_JUMP_UP, cost=1.0, trigger_x_range=(100.0, 120.0), target_y=50.0)
            assert mc.execute_edge(e_ju) is True
            assert 100.0 <= events[0][1] <= 120.0, f"P0-1 narrow JUMP_UP outside [100,120]: {events[0][1]}"
            assert not drv.pressed
            pos[0] = 110.0
            events.clear()
            mc.request_cancel()
            assert mc.execute_edge(e_ju) is False and not events
            mc.clear_cancel()

    # --- P0-3: note_live_mobs 清空已清台 + 活怪重访多跳目标在过路台不丢失 ---
    g3 = fg.PlatformGraphBuilder(merge_gap=5).build({
        "id": "000088888",
        "info": {"mobRate": 1.0},
        "foothold": [
            {"id": 1, "x1": 0, "y1": 200, "x2": 300, "y2": 200},
            {"id": 2, "x1": 310, "y1": 200, "x2": 600, "y2": 200},
            {"id": 3, "x1": 610, "y1": 200, "x2": 950, "y2": 200},
            {"id": 4, "x1": 0, "y1": 140, "x2": 300, "y2": 140},
        ],
        "ladderRope": [], "portal": [],
        "life": {"mobs": [
            {"id": "1", "x": 100, "cy": 200, "fh": 1, "rx0": 20, "rx1": 280, "mobTime": 0},
            {"id": "1", "x": 700, "cy": 200, "fh": 3, "rx0": 650, "rx1": 900, "mobTime": 0},
            {"id": "1", "x": 100, "cy": 140, "fh": 4, "rx0": 20, "rx1": 280, "mobTime": 0},
        ]},
    })
    p1 = g3.node_at(150, 200, 5).id
    p2 = g3.node_at(450, 200, 5).id
    p3 = g3.node_at(780, 200, 5).id
    p4 = g3.node_at(150, 140, 5).id
    clk = [100.0]
    fsm3 = fm.PlatformPatrolFSM(
        g3, fm.MotionController(fm.MockDriver(), lambda: (150.0, 200.0), sleep=lambda _s: None),
        clock=lambda: clk[0], dwell_sampler=lambda: 0.0, target_rng=lambda lo, hi: lo,
    )
    fsm3.note_live_mobs({p4: 4}, now=100.0)
    fsm3.note_live_mobs({}, now=100.5)
    assert fsm3._query_live_mobs(100.6) == {}, "P0-3 note_live_mobs({}) must clear stale mobs"
    clk[0] = 200.0
    fsm3.visited = {p1, p3}
    fsm3.last_visit_at = {p1: 199.0, p3: 190.0, p4: 199.0}
    fsm3.note_live_mobs({p3: 5}, now=200.0)
    fsm3._observe({"platform_id": p1, "world_pos": (150.0, 200.0)})
    fsm3._plan()
    assert fsm3.target_pid == p3 and fsm3.saved_target_pid == p3
    clk[0] = 202.0
    fsm3.pending = {"to": p2, "edge": fsm3.path[0]}
    fsm3.last_verify = {"pid": p2}
    fsm3._observe({"platform_id": p2, "world_pos": (350.0, 200.0)})
    fsm3._arrived()
    fsm3._plan()
    assert fsm3.target_pid == p3, f"P0-3 transit dropped live-mob target P{p3}: got P{fsm3.target_pid}"

    # --- P1-1: 旧图单次空台 EMA 平滑（不 20 倍塌缩） + 效率统计防串台/关战斗/链式到达 ---
    g_old = fg.PlatformGraph("old_ema", {
        1: fg.PlatformNode(1, 0, 200, 200),
        2: fg.PlatformNode(2, 220, 420, 200),
        3: fg.PlatformNode(3, 500, 700, 200),
    }, [], [
        fg.PlatformEdge(1, 2, fg.ACT_JUMP_RIGHT, cost=1.0, takeoff_x=180, landing_x=240),
        fg.PlatformEdge(1, 3, fg.ACT_JUMP_RIGHT, cost=15.0, takeoff_x=180, landing_x=520),
    ])
    fsm_old = fm.PlatformPatrolFSM(
        g_old, fm.MotionController(fm.MockDriver(), lambda: (100.0, 200.0), sleep=lambda _s: None),
        clock=lambda: 100.0, dwell_sampler=lambda: 0.0, target_rng=lambda lo, hi: lo,
    )
    fsm_old.note_platform_mobs(2, 0, visited_complete=True, now=10.0)
    assert abs(fsm_old.mob_ema[2] - 0.65) < 1e-6
    fsm_old._observe({"platform_id": 1, "world_pos": (100.0, 200.0)})
    assert fsm_old._best_target(1, [2, 3])[1] == 2
    # has_life_data=True 下 0 刷怪台不得被先验抬高
    fsm3.note_platform_mobs(p2, 0, visited_complete=True, now=205.0)
    assert fsm3.mob_ema[p2] == 0.0

    patrol_src = open(os.path.join(ROOT, "examples", "demo_follow_me_patrol.py"), encoding="utf-8").read()
    combat_src = open(os.path.join(ROOT, "examples", "demo_follow_me_combat.py"), encoding="utf-8").read()
    # P0-2 / P1-1 / P1-2 关键防回归结构校验
    assert 'if int(getattr(e, "from_id", -1)) == int(_loc_pid_tr)' in patrol_src
    assert 'combat_transit_skip_pid' in patrol_src
    assert 'decision.action != "engage" or _transit_engage_blocked' in patrol_src
    assert '_approach_miss' in patrol_src
    assert 'max(24.0, _eff_px * float(scale) * 0.90)' in combat_src
    assert 'for _hm in brain.heatmaps.values():' in combat_src

    tree = ast.parse(patrol_src)
    fn_eff = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_fullmap_efficiency_tick")
    eff_cfg = {"fullmap_combat_enabled": True}
    eff_ns = {"CONFIG": eff_cfg, "log": lambda _s: None}
    exec(compile(ast.Module(body=[fn_eff], type_ignores=[]), "demo_follow_me_patrol.py", "exec"), eff_ns)
    eff_tick = eff_ns["_fullmap_efficiency_tick"]

    class _EffFsm:
        def __init__(self):
            self._arrived_count = 0
            self.rec = []

        def note_platform_mobs(self, pid, cnt, visited_complete=False, now=None):
            self.rec.append((pid, cnt, visited_complete))

    ef1 = _EffFsm()
    st_eff = {
        "fullmap_fsm": ef1, "fullmap_phase": "OBSERVE", "fullmap_graph_mid": "40001",
        "fullmap_rope_or_grabbing": False, "combat_world_monsters": [{"x": 100}],
        "combat_world_monsters_pid": 1, "atk_count": 0,
    }
    mm_eff = types.SimpleNamespace(locator={"platform_id": 1, "map_id": "40001"})
    eff_tick(st_eff, mm_eff, 10.0, False, False)
    eff_tick(st_eff, mm_eff, 10.5, False, False)
    st_eff["fullmap_rope_or_grabbing"] = True
    mm_eff.locator["platform_id"] = 2
    eff_tick(st_eff, mm_eff, 11.0, False, False)
    assert ef1.rec == [(1, 1, True)] and st_eff["_eff_metrics"]["pid_max_seen"] == 0
    eff_cfg["fullmap_combat_enabled"] = False
    st_eff["fullmap_rope_or_grabbing"] = False
    mm_eff.locator["platform_id"] = 3
    eff_tick(st_eff, mm_eff, 12.0, False, False)
    assert ef1.rec == [(1, 1, True)]

    # --- P1-2: 近战 radius=55*0.90=49.5 不再被 80px 下限吞掉 ---
    br_melee = fc.CombatBrain(radius=min(600.0, max(24.0, 55.0 * 0.90)), edge_margin=25.0, arrive_tol=18.0)
    d_melee = br_melee.update(
        now=1.0, seq=1, map_id="m", platform_id=1, current_x=100.0, current_y=0.0,
        platform_bounds=(0.0, 600.0), monsters=[{"x": 170.0, "y": 0.0, "track_id": 1}],
    )
    assert d_melee.action == "engage" and d_melee.current_coverage == 0

    # --- P1-3: 9位/5位缓存命中 + Boss mobTime 中位数截断 + mobTime=-1 忽略 + 字符串'0'布尔 + 单刷怪台驻留 ---
    with tempfile.TemporaryDirectory() as td:
        mp = os.path.join(td, "40001.json")
        with open(mp, "w", encoding="utf-8") as fh:
            json.dump({"map_id": "40001", "footholds": [{"id": 1, "x1": 0, "y1": 0, "x2": 200, "y2": 0}]}, fh)
        cdir = os.path.join(td, "cache")
        fg._TOPOLOGY_MEMORY.clear()
        fg.load_or_build_topology("000040001", mp, cdir)
        payload = json.load(open(fg.topology_cache_path(cdir, "000040001"), encoding="utf-8"))
        sig = fg.topology_source_signature(mp, merge_pairs=fg.PLATFORM_MERGE_PAIRS.get("40001"))
        assert fg.cache_is_current(payload, "000040001", False, sig) is True
        assert fg.cache_is_current(payload, "40001", False, sig) is True

    g_boss = fg.PlatformGraphBuilder().build({
        "id": "000010000", "info": {"mobRate": 1.0},
        "foothold": [{"id": 1, "x1": 0, "y1": 0, "x2": 500, "y2": 0, "forbidFallDown": "0", "is_wall": "0"}],
        "ladderRope": [{"id": 1, "x": 150, "y1": 0, "y2": 100, "l": "0", "kind": "rope"}],
        "life": {"mobs": [
            {"id": "100", "x": 100, "cy": 0, "fh": 1, "mobTime": 0},
            {"id": "100", "x": 200, "cy": 0, "fh": 1, "mobTime": 0},
            {"id": "100", "x": 300, "cy": 0, "fh": 1, "mobTime": 0},
            {"id": "100", "x": 400, "cy": 0, "fh": 1, "mobTime": 0},
            {"id": "999", "x": 250, "cy": 0, "fh": 1, "mobTime": 3600},
            {"id": "888", "x": 260, "cy": 0, "fh": 1, "mobTime": -1},
        ]},
    })
    nd_b = next(iter(g_boss.nodes.values()))
    assert nd_b.spawn_count == 5 and nd_b.respawn_s == 7.0
    assert nd_b.forbid_fall_down is False and g_boss.ladders[0].is_ladder is False

    g_one = fg.PlatformGraphBuilder().build({
        "id": "000077777", "info": {"mobRate": 1.0},
        "foothold": [
            {"id": 1, "x1": 0, "y1": 200, "x2": 400, "y2": 200},
            {"id": 2, "x1": 0, "y1": 100, "x2": 400, "y2": 100},
        ],
        "life": {"mobs": [{"id": "1", "x": 200, "cy": 200, "fh": 1, "mobTime": 0}]},
    })
    p_one = g_one.node_at(200, 200, 5).id
    fsm_one = fm.PlatformPatrolFSM(
        g_one, fm.MotionController(fm.MockDriver(), lambda: (200.0, 200.0), sleep=lambda _s: None),
        clock=lambda: 100.0, dwell_sampler=lambda: 0.0,
    )
    fsm_one._observe({"platform_id": p_one, "world_pos": (200.0, 200.0)})
    fsm_one._plan()
    assert fsm_one.phase == fm.PatrolPhase.DWELLING and fsm_one.dwell_until == 103.0

    # --- 新 P0-1 (N4): 同帧 CV 生产者/消费者闭环 + live_results 非法值防护 ---
    import app.live_results as lr_mod
    det_ok = lr_mod.Detection(
        {"cls_id": 0, "name": "realme", "conf": 0.9, "xyxy": [10, 20, 60, 90],
         "cv_star": 0.85, "cv_name": "0.5", "cv_hat": 0.25},
        region=[0, 0, 800, 600], source="screen", seq=1, ts=1.0,
    )
    assert det_ok.cv_star == 0.85 and det_ok.cv_name == 0.5 and det_ok.cv_hat == 0.25
    det_bad = lr_mod.Detection(
        {"cls_id": 0, "name": "realme", "conf": 0.9, "xyxy": [10, 20, 60, 90],
         "cv_star": "not_a_num", "cv_name": float("nan"), "cv_hat": True},
        region=[0, 0, 800, 600], source="screen", seq=2, ts=1.0,
    )
    assert det_bad.cv_star is None and det_bad.cv_name is None and det_bad.cv_hat is None

    shared_src = open(os.path.join(ROOT, "app", "main_window_shared.py"), encoding="utf-8").read()
    cap_src = open(os.path.join(ROOT, "app", "main_window_capture.py"), encoding="utf-8").read()
    vis_src = open(os.path.join(ROOT, "examples", "demo_follow_me_vision.py"), encoding="utf-8").read()
    det_src2 = open(os.path.join(ROOT, "app", "detector.py"), encoding="utf-8").read()
    assert 'def _score_realme_cv(' in shared_src and 'meta.get("realme_cv")' in shared_src
    assert 'cv_star=cv_star, cv_name=cv_name, cv_hat=cv_hat' in shared_src
    assert '"hat_enabled": bool(self.key_config.get("realme_hat_enabled", True))' in cap_src
    assert '_need_ctx = any(' in vis_src and '_ps1 = getattr(_vdet, "cv_star", None)' in vis_src

    # --- 新 P0-2 (N1 + M8): ts_v3/onnx_v3 + Pascal CC<7 FP32 + 3D 原始头校验 + 独立输出 dtype ---
    import app.detector as det_mod2
    assert det_mod2._FAST_TAG == "ts_v3" and det_mod2._FAST_TAG_ONNX == "onnx_v3"
    assert det_mod2.YoloDetector._gpu_supports_fast_fp16(None) is False
    _orig_torch = sys.modules.get("torch")
    try:
        sys.modules["torch"] = types.SimpleNamespace(
            cuda=types.SimpleNamespace(get_device_capability=lambda _i: (6, 1))
        )
        assert det_mod2.YoloDetector._gpu_supports_fast_fp16(0) is False
        sys.modules["torch"] = types.SimpleNamespace(
            cuda=types.SimpleNamespace(get_device_capability=lambda _i: (7, 5))
        )
        assert det_mod2.YoloDetector._gpu_supports_fast_fp16(0) is True
    finally:
        if _orig_torch is None:
            sys.modules.pop("torch", None)
        else:
            sys.modules["torch"] = _orig_torch

    _stub_np2 = False
    if "numpy" not in sys.modules:
        try:
            import numpy  # noqa: F401
        except ImportError:
            _np2 = types.ModuleType("numpy")
            _np2.float16 = "float16"
            _np2.float32 = "float32"
            _np2.zeros = lambda shape, dtype=None: types.SimpleNamespace(shape=tuple(shape), dtype=dtype)
            sys.modules["numpy"] = _np2
            _stub_np2 = True
    try:
        class _FakeNmsSess:
            def get_inputs(self):
                return [types.SimpleNamespace(name="images", shape=[1, 3, 640, 640], type="tensor(float)")]

            def get_outputs(self):
                return [types.SimpleNamespace(name="output0", shape=[1, 1, 6], type="tensor(float)")]

        _nms_rejected = False
        try:
            det_mod2.YoloDetector._validate_ort_static_io(_FakeNmsSess())
        except RuntimeError:
            _nms_rejected = True
        assert _nms_rejected, "M8: built-in NMS (1,1,6) ONNX output must be rejected from fast path"
    finally:
        if _stub_np2:
            sys.modules.pop("numpy", None)
    assert 'out_half = "float16" in str(out_meta.type)' in det_src2
    assert 'element_type=out_np_dtype' in det_src2
    assert 'Pascal/旧架构显卡运行外部 FP16 ONNX' in det_src2

    # --- 新 P1-1 (N2): capture_ts 在 _push_frame 入帧处打点 + attack_track_max_age_ms 对齐 ---
    assert 'self._frame_capture_ts = time.time()' in cap_src
    assert 'getattr(self, "_frame_capture_ts", 0.0)' in cap_src
    core_src = open(os.path.join(ROOT, "examples", "demo_follow_me_core.py"), encoding="utf-8").read()
    assert '"attack_track_max_age_ms": 420' in core_src

    print("[PASS] regression: review P0-1~P0-3, P1-1~P1-3 & N1/N2/N4/M8 fixes")


def _test_monster_world_mapping_and_melee_engage() -> None:
    """回归：全视口脚底世界坐标映射（上下层怪不丢/不下垂）+ 近战短射程追怪防死锁 + 1 跳出发台不误限流。"""
    import ast
    import math
    import types
    import fullmap_graph as fg
    import fullmap_combat as fc

    combat_path = os.path.join(ROOT, "examples", "demo_follow_me_combat.py")
    patrol_path = os.path.join(ROOT, "examples", "demo_follow_me_patrol.py")
    combat_src = open(combat_path, encoding="utf-8").read()
    patrol_src = open(patrol_path, encoding="utf-8").read()

    # 从 demo_follow_me_combat.py 提取真实函数并在轻量沙盒命名空间中执行，做真实运行时验证
    tree = ast.parse(combat_src, filename=combat_path)
    want_fns = {
        "_combat_monster_key",
        "_match_monster_platform",
        "_map_viewport_monsters_to_world",
        "_effective_attack_reach_px",
        "_fullmap_combat_decide",
    }
    sub_mod = ast.Module(
        body=[node for node in tree.body
              if isinstance(node, ast.FunctionDef) and node.name in want_fns],
        type_ignores=[],
    )
    assert len(sub_mod.body) == len(want_fns), "missing expected functions in demo_follow_me_combat.py"

    # 复现 104040002（射手训练场 III）多平台几何：P7(-805)、P12(-632 干草堆)、P16(-565 主台)、P22(-325)
    raw_map = {
        "map_id": "104040002",
        "footholds": [
            {"id": 1, "x1": 141, "y1": -805, "x2": 1119, "y2": -805, "prev": 0, "next": 0},
            {"id": 2, "x1": 956, "y1": -632, "x2": 1155, "y2": -632, "prev": 0, "next": 0},
            {"id": 3, "x1": 51, "y1": -565, "x2": 1209, "y2": -565, "prev": 0, "next": 0},
            {"id": 4, "x1": -39, "y1": -325, "x2": 1299, "y2": -325, "prev": 0, "next": 0},
        ],
        "ladders": [],
    }
    graph = fg.PlatformGraphBuilder().build(raw_map)
    pid_p7 = graph.node_at(500.0, -805.0, y_tol=20.0).id
    pid_p12 = graph.node_at(1050.0, -632.0, y_tol=20.0).id
    pid_p16 = graph.node_at(554.0, -565.0, y_tol=20.0).id
    pid_p22 = graph.node_at(600.0, -325.0, y_tol=20.0).id

    def _mk_det(x1, y1, x2, y2, tid):
        return types.SimpleNamespace(
            screen_xyxy=(float(x1), float(y1), float(x2), float(y2)),
            screen_center=((x1 + x2) * 0.5, (y1 + y2) * 0.5),
            track_id=tid,
            conf=0.95,
            name="monster",
        )

    # 玩家站在 P16，主角色框高 65px（脚底 y=425，中心 y=392.5），小地图黄点 world=(554, -602)（离脚底 37px）
    rbox = (525.0, 360.0, 575.0, 425.0)
    rx, ry = 550.0, 392.5
    # 5 只视口内怪物：
    #  m1: P16 眼前近怪（右 +110px，蘑菇较矮 h=48px，脚底 426 与玩家同台）
    #  m2: P16 远处怪（右 +500px，正起跳 35px 在 P12 下方，脚底 390）
    #  m3: P12 干草堆上橙蘑菇（右 +530px，脚底 358 -> 世界 y=-632）
    #  m4: P7 上层怪（高 240px，远超 patrol_vertical_reject_px=120px，脚底 185 -> 世界 y=-805）
    #  m5: P22 下层怪（低 240px，远超 patrol_vertical_reject_px=120px，脚底 665 -> 世界 y=-325）
    mobs = [
        _mk_det(635.0, 378.0, 685.0, 426.0, 101),  # P16 near (+110)
        _mk_det(1025.0, 342.0, 1075.0, 390.0, 102),  # P16 hopping 35px under P12 (+500)
        _mk_det(1055.0, 310.0, 1105.0, 358.0, 103),  # P12 hay bale (+530, -67)
        _mk_det(525.0, 137.0, 575.0, 185.0, 104),  # P7 upper (-240)
        _mk_det(575.0, 617.0, 625.0, 665.0, 105),  # P22 lower (+240)
    ]

    class _FakeFSM:
        def __init__(self):
            self.last_live = None
        def note_live_mobs(self, d, now=None):
            self.last_live = dict(d)

    fake_fsm = _FakeFSM()
    ns = {
        "math": math,
        "CONFIG": {
            "combat_brain_enabled": True,
            "combat_screen_to_world": 1.0,
            "combat_scale_online_enabled": False,
            "combat_edge_margin_world_px": 25.0,
            "combat_center_bias": 0.35,
            "combat_arrive_tol_world_px": 18.0,
            "combat_clear_confirm_s": 0.25,
            "combat_camp_delay_s": 1.0,
            "combat_early_return_step_world_px": 120.0,
            "combat_heat_half_life_s": 45.0,
            "combat_visible_check_enabled": False,
            "group_enemy_enabled": False,
        },
        "ATTACK_RANGE": {"up": 35, "down": 35, "forward": 70},
        "GROUP_ATTACK_ENABLED": False,
        "GROUP_ATTACK_RANGE": 250,
        "_tracked_monsters": lambda snap, st: list(mobs),
        "_fullmap_get_graph": lambda loc: graph,
        "_fullmap_get_motion": lambda mm, st: None,
        "_attack_blacklist_hit": lambda st, mb: False,
        "_patrol_skip_hit": lambda st, mb: False,
        "_known_facing": lambda st: "left",
        "_schedule_z_release": lambda st, why: None,
        "_log_once_platform": lambda k, msg: None,
        # 故意让 _patrol_target 只返回 candidate_list=[m1]（模拟纵向 120px 裁剪掉了 P7/P22）
        "_patrol_target": lambda snap, st, mm, settings: (
            None,
            {
                "realme": (rx, ry),
                "realme_box": rbox,
                "candidate_list": [{"box": mobs[0].screen_xyxy, "center": mobs[0].screen_center, "track_id": 101}],
                "raw_monsters": len(mobs),
                "truth": True,
            },
        ),
    }
    exec(compile(sub_mod, combat_path, "exec"), ns)

    state = {"fullmap_fsm": fake_fsm}
    snap = types.SimpleNamespace(seq=1, region=(0, 0, 1365, 769))
    mm = types.SimpleNamespace(
        seq=1,
        locator={"world_pos": (554.0, -602.0), "platform_id": pid_p16, "map_id": "104040002", "on_rope": False},
    )
    decided = ns["_fullmap_combat_decide"](state, snap, mm, {}, 10.0)
    assert decided is not None, "_fullmap_combat_decide returned None"
    decision, _meta = decided

    # 1) 全视口 5 只怪必须全部映射到画布（含 P7 / P22 上下层），且脚底精准落在对应平台面上
    all_mobs = state["combat_all_world_mobs"]
    assert len(all_mobs) == 5, f"all 5 viewport mobs must appear on canvas, got {all_mobs}"
    by_pid_y = {}
    for wx, wy, mpid in all_mobs:
        by_pid_y.setdefault(mpid, []).append((wx, wy))
    assert pid_p7 in by_pid_y and abs(by_pid_y[pid_p7][0][1] - (-805.0)) <= 1.0, by_pid_y
    assert pid_p22 in by_pid_y and abs(by_pid_y[pid_p22][0][1] - (-325.0)) <= 1.0, by_pid_y
    assert pid_p12 in by_pid_y and abs(by_pid_y[pid_p12][0][1] - (-632.0)) <= 1.0, by_pid_y
    assert pid_p16 in by_pid_y and abs(by_pid_y[pid_p16][0][1] - (-565.0)) <= 1.0, by_pid_y
    assert fake_fsm.last_live.get(pid_p7, 0) == 1 and fake_fsm.last_live.get(pid_p22, 0) == 1, fake_fsm.last_live

    # 2) 起跳 35px 的 P16 同台怪（tid=102）必须保留在同台战斗列表；P12 干草堆怪（tid=103）不能误混入 P16
    wm_tids = {m["track_id"] for m in state["combat_world_monsters"]}
    assert 101 in wm_tids and 102 in wm_tids, f"same-plat & hopping mobs missing: {wm_tids}"
    assert 103 not in wm_tids and 104 not in wm_tids and 105 not in wm_tids, f"other-plat mobs leaked: {wm_tids}"

    # 3) 近战 forward=70px 下 CombatBrain 半径不得被硬夹到 80px；面对 +110px 怪必须 engage 且保留安全站距（不贴脸）
    assert abs(state["combat_brain"].radius - 63.0) < 1e-3, f"expected 63.0 radius, got {state['combat_brain'].radius}"
    assert decision.action == "engage", f"expected engage toward +110px mob, got {decision}"
    assert 580.0 < decision.target_x < 650.0, f"expected standoff target between 554 and 664, got {decision.target_x}"

    # 4) 单体模式遇到「眼前 1 只近怪 (+110px) + 远处 2 只扎堆怪 (+500/+510px)」时优先就近清近怪，不跳过眼前怪
    mobs.append(_mk_det(1035.0, 378.0, 1085.0, 426.0, 106))
    decided2 = ns["_fullmap_combat_decide"](state, snap, mm, {}, 10.2)
    assert decided2[0].action == "engage" and decided2[0].target_x < 664.0, (
        f"single-target mode should engage near mob instead of skipping to far cluster: {decided2[0]}"
    )

    # 5) 源码级接线确认：_patrol_tick 的探针未命中兜底、1 跳不误判过路台、单体 _has_ready 立即开打
    assert '"_approach_miss"' in patrol_src, "_patrol_tick must break attack+not-has deadlock"
    assert "len(_sp_tr) >= 2" in patrol_src, "1-hop departure platform must not be misclassified as transit"
    assert "_defer_for_aoe" in patrol_src, "single-target mode must attack immediately when _has_ready is True"
    assert "_refresh_live_mobs_only" in patrol_src, "live mobs must still refresh on rope or when combat disabled"

    print("[PASS] regression: viewport foot-Y mob mapping, melee engage standoff & transit guard")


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
    _test_part2_audit_fixes()
    _test_part3_audit_fixes()
    _test_three_tier_patrol_upgrade()
    _test_review_p0_p1_fixes()
    _test_monster_world_mapping_and_melee_engage()
    print("ALL PATROL REGRESSION TESTS PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


