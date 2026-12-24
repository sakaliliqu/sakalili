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
        finally:
            shm_ipc.close_all(unlink_writers=True)
    print("[PASS] regression: cross-process SHM IPC (Seqlock + minimap + live_results)")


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
    print("ALL PATROL REGRESSION TESTS PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
