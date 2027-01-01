#!/usr/bin/env python3
"""Patch examples/fullmap_motion.py and examples/fullmap_patrol_fsm.py with 4 rope-climb optimizations:
1. ROPE_STUCK_S: 5.0 -> 2.0
2. CLIMB_STUCK_S: 2.0 -> 1.2
3. CLIMB_POLL_S: 0.10 -> 0.04
4. VERIFY landing extend window also covers rope_seen.
"""
from __future__ import annotations

import argparse
import pathlib
import py_compile
import sys
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parent.parent
MOTION_TARGET = ROOT / "examples" / "fullmap_motion.py"
FSM_TARGET = ROOT / "examples" / "fullmap_patrol_fsm.py"

MOTION_PATCHES = [
    (
        "climb_stuck_s",
        'CLIMB_STUCK_S = 2.0      # 文档 05 §6.1：抓住后从未产生 Y 进度，2.0s 判卡死',
        'CLIMB_STUCK_S = 1.2      # 优化：抓住后从未产生 Y 进度，1.2s 判卡死（原 2.0s）',
    ),
    (
        "climb_poll_s",
        'CLIMB_POLL_S = 0.10      # 文档 05 §4.4：爬行监控每 100ms 读取位置',
        'CLIMB_POLL_S = 0.04      # 优化：爬行监控每 40ms 读取位置，减少到顶松键滞后（原 100ms）',
    ),
    (
        "rope_stuck_s",
        'ROPE_STUCK_S = 5.0           # 黄点连续挂在绳上超过这么久 → 主动爬到绳顶脱困',
        'ROPE_STUCK_S = 2.0           # 优化：非执行态连续挂在绳上 2.0s 即触发脱困（原 5.0s）',
    ),
]

FSM_PATCHES = [
    (
        "verify_extend_rope_seen",
        '''        if (evidence.get("landing_seen")
                and self.current_pid is not None
                and int(self.current_pid) == int(edge.from_id)
                and elapsed < self.verify_window + VERIFY_LANDING_EXTEND_S):''',
        '''        if ((evidence.get("landing_seen") or evidence.get("rope_seen"))
                and self.current_pid is not None
                and int(self.current_pid) == int(edge.from_id)
                and elapsed < self.verify_window + VERIFY_LANDING_EXTEND_S):''',
    ),
]


def _apply_file(path: pathlib.Path, patches: list[tuple[str, str, str]]) -> bool:
    text = path.read_text(encoding="utf-8")
    changed = False
    for name, old, new in patches:
        if new in text:
            print(f"[ok] {path.name}:{name} already applied.")
            continue
        if old not in text:
            raise RuntimeError(f"Anchor not found for {name} in {path}")
        text = text.replace(old, new, 1)
        changed = True
        print(f"[patched] {path.name}:{name}")
    if changed:
        path.write_text(text, encoding="utf-8")
    return changed


def apply_patch() -> bool:
    c1 = _apply_file(MOTION_TARGET, MOTION_PATCHES)
    c2 = _apply_file(FSM_TARGET, FSM_PATCHES)
    return c1 or c2


def run_unit_tests() -> None:
    sys.path.insert(0, str(ROOT / "examples"))
    import fullmap_motion as fm
    import fullmap_patrol_fsm as fsm_mod

    # Test 1: Constants updated
    assert fm.ROPE_STUCK_S == 2.0, f"ROPE_STUCK_S={fm.ROPE_STUCK_S}"
    assert fm.CLIMB_STUCK_S == 1.2, f"CLIMB_STUCK_S={fm.CLIMB_STUCK_S}"
    assert fm.CLIMB_POLL_S == 0.04, f"CLIMB_POLL_S={fm.CLIMB_POLL_S}"
    assert fsm_mod.ROPE_STUCK_S == 2.0, f"fsm.ROPE_STUCK_S={fsm_mod.ROPE_STUCK_S}"

    class FakeClock:
        def __init__(self) -> None:
            self.t = 0.0
        def now(self) -> float:
            return self.t
        def sleep(self, s: float) -> None:
            self.t += max(0.0, float(s))

    class DummyDriver:
        def key_down(self, k: str) -> None: pass
        def key_up(self, k: str) -> None: pass
        def tap(self, k: str, d: float) -> None: pass
        def swap_direction(self, k: str) -> None: pass

    # Test 2: _climb_until_top exits stuck around 1.2s
    clk = FakeClock()
    mc = fm.MotionController(DummyDriver(), get_world_pos=lambda: (100.0, 300.0), sleep=clk.sleep, clock=clk.now)
    ok = mc._climb_until_top(fm.KEY_UP, max_sec=8.0)
    assert ok is False
    assert 1.15 <= clk.t <= 1.35, f"Expected stuck exit near 1.2s, got {clk.t:.2f}s"

    # Test 3: VERIFY extends window for rope_seen when pid lags on source platform
    clk2 = FakeClock()
    node1 = SimpleNamespace(id=1, x_min=0.0, x_max=200.0, y=300.0)
    node2 = SimpleNamespace(id=2, x_min=0.0, x_max=200.0, y=150.0)
    graph = SimpleNamespace(nodes={1: node1, 2: node2}, ladders=[], edges=[])
    mc2 = fm.MotionController(DummyDriver(), get_world_pos=lambda: (100.0, 105.0), sleep=clk2.sleep, clock=clk2.now)
    fsm = fsm_mod.PlatformPatrolFSM(graph, mc2, clock=clk2.now, verify_window=0.30)
    edge = SimpleNamespace(action="CLIMB_UP", from_id=1, to_id=2, target_y=150.0, trigger_x=100.0)
    fsm.current_pid = 1
    fsm.observation = {"platform_id": 1, "world_pos": (100.0, 105.0)}
    fsm.phase = fsm_mod.PatrolPhase.VERIFY
    fsm.pending = {
        "edge": edge,
        "from": 1,
        "to": 2,
        "key": fsm._key(edge),
        "execute_ok": True,
        "evidence": {"ok": True, "rope_seen": True, "dy": -150.0},
        "verify_started": 0.0,
    }
    clk2.t = 0.45  # past 0.30s verify_window, within 0.30 + 0.50s extend window
    fsm._verify()
    assert fsm.phase == fsm_mod.PatrolPhase.VERIFY, f"Expected VERIFY extend on rope_seen, got {fsm.phase}"

    print("[verify] unit tests passed (climb_stuck=%.2fs, rope_seen_extend=VERIFY)." % clk.t)


def verify() -> None:
    py_compile.compile(str(MOTION_TARGET), doraise=True)
    py_compile.compile(str(FSM_TARGET), doraise=True)
    m_text = MOTION_TARGET.read_text(encoding="utf-8")
    for name, _old, new in MOTION_PATCHES:
        assert new in m_text, f"Patched block missing in motion: {name}"
    f_text = FSM_TARGET.read_text(encoding="utf-8")
    for name, _old, new in FSM_PATCHES:
        assert new in f_text, f"Patched block missing in fsm: {name}"
    run_unit_tests()
    print("[verify] py_compile, anchor checks, and unit tests all passed.")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    apply_patch()
    if args.verify:
        verify()
    return 0


if __name__ == "__main__":
    sys.exit(main())
