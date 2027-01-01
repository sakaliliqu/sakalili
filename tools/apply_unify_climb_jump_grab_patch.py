#!/usr/bin/env python3
"""Unify CLIMB_UP and JUMP_GRAB in examples/fullmap_motion.py:
1. Both actions route to jump_grab(..., from_y=from_y).
2. jump_grab fills missing takeoff_y from from_y and missing rope_y_top/bot via _rope_bounds(edge).
3. When tx is None (narrow platform or missing fields), fall back to static_rope_grab(..., max_jumps=2).
"""
from __future__ import annotations

import argparse
import pathlib
import py_compile
import sys
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parent.parent
TARGET = ROOT / "examples" / "fullmap_motion.py"

PATCHES = [
    (
        "jump_grab_sig",
        '''    def jump_grab(self, edge, from_bounds=None, to_bounds=None) -> bool:
        """方案-1：分段加速反解 t* + 空中闭环按 Up，并以 is_climbing 确认。"""''',
        '''    def jump_grab(self, edge, from_bounds=None, to_bounds=None,
                  from_y: Optional[float] = None) -> bool:
        """方案-1：分段加速反解 t* + 空中闭环按 Up，并以 is_climbing 确认。"""''',
    ),
    (
        "jump_grab_from_y_and_bounds",
        '''        if _cur is not None:
            _y0 = getattr(edge, "takeoff_y", None)
            if _y0 is None and from_bounds is not None:
                try:
                    _y0 = float(from_bounds[3])
                except (TypeError, ValueError, IndexError):
                    _y0 = None
            _sol = None
            if _y0 is not None:
                _sol = self._solve_takeoff_live(
                    _cur[0], _y0, rope_x,
                    getattr(edge, "rope_y_top", None),
                    getattr(edge, "rope_y_bot", None),
                    bounds=from_bounds)
            if _sol is not None:
                tx, _grab_t = _sol
                self.log("· [跳抓] 实时反解起跳点：%.0f（当前 x=%.0f，绳 %.0f，"
                         "t*=%.3fs）"
                         % (tx, float(_cur[0]), rope_x, _grab_t))
            elif (_y0 is not None
                  and getattr(edge, "rope_y_top", None) is not None
                  and getattr(edge, "rope_y_bot", None) is not None
                  and abs(float(_cur[0]) - rope_x) < JUMP_GRAB_DX_PREF_MIN + 1.0
                  and _y0 - (JUMP_VY0 * JUMP_VY0) / (2.0 * JUMP_G)
                  <= float(edge.rope_y_bot) + ROPE_Y_TOL):''',
        '''        if _cur is not None:
            _y0 = getattr(edge, "takeoff_y", None)
            if _y0 is None and from_y is not None:
                try:
                    _y0 = float(from_y)
                except (TypeError, ValueError):
                    _y0 = None
            if _y0 is None and from_bounds is not None:
                try:
                    _y0 = float(from_bounds[3])
                except (TypeError, ValueError, IndexError):
                    _y0 = None
            _rb = self._rope_bounds(edge)
            _ry_top = _rb[0] if _rb is not None else getattr(edge, "rope_y_top", None)
            _ry_bot = _rb[1] if _rb is not None else getattr(edge, "rope_y_bot", None)
            _sol = None
            if _y0 is not None:
                _sol = self._solve_takeoff_live(
                    _cur[0], _y0, rope_x,
                    _ry_top, _ry_bot,
                    bounds=from_bounds)
            if _sol is not None:
                tx, _grab_t = _sol
                self.log("· [跳抓] 实时反解起跳点：%.0f（当前 x=%.0f，绳 %.0f，"
                         "t*=%.3fs）"
                         % (tx, float(_cur[0]), rope_x, _grab_t))
            elif (_y0 is not None
                  and _ry_top is not None
                  and _ry_bot is not None
                  and abs(float(_cur[0]) - rope_x) < JUMP_GRAB_DX_PREF_MIN + 1.0
                  and _y0 - (JUMP_VY0 * JUMP_VY0) / (2.0 * JUMP_G)
                  <= float(_ry_bot) + ROPE_Y_TOL):''',
    ),
    (
        "jump_grab_tx_none_fallback",
        '''        if tx is None:
            tx = getattr(edge, "takeoff_x", None)
        if tx is None:
            return False''',
        '''        if tx is None:
            tx = getattr(edge, "takeoff_x", None)
        if tx is None:
            self.log("· [跳抓] 无有效抛物线起跳点，退回绳下原地抓（限 2 跳）")
            return self.static_rope_grab(edge, from_bounds, to_bounds,
                                         walk_to_rope=True, max_jumps=2)''',
    ),
    (
        "unify_execute_edge_climb_up",
        '''        if act == "CLIMB_UP":
            if edge.trigger_x is None:
                return False
            rope_x = float(edge.trigger_x)
            if from_bounds and not (float(from_bounds[0]) <= rope_x <= float(from_bounds[1])):
                return self.jump_grab(edge, from_bounds, to_bounds)
            return self.static_rope_grab(edge, from_bounds, to_bounds,
                                         walk_to_rope=True)
        if act == "CLIMB_DOWN":
            return self.climb_ladder(edge.trigger_x, up=False,
                                     bounds=from_bounds,
                                     target_bounds=to_bounds)
        if act == "JUMP_GRAB":
            return self.jump_grab(edge, from_bounds, to_bounds)''',
        '''        if act in ("CLIMB_UP", "JUMP_GRAB"):
            return self.jump_grab(edge, from_bounds, to_bounds, from_y=from_y)
        if act == "CLIMB_DOWN":
            return self.climb_ladder(edge.trigger_x, up=False,
                                     bounds=from_bounds,
                                     target_bounds=to_bounds)''',
    ),
]


def apply_patch() -> bool:
    text = TARGET.read_text(encoding="utf-8")
    changed = False
    for name, old, new in PATCHES:
        if new in text:
            print(f"[ok] {name} already applied.")
            continue
        if old not in text:
            raise RuntimeError(f"Anchor not found for {name} in examples/fullmap_motion.py")
        text = text.replace(old, new, 1)
        changed = True
        print(f"[patched] {name}")
    if changed:
        TARGET.write_text(text, encoding="utf-8")
    return changed


def run_unit_tests() -> None:
    sys.path.insert(0, str(ROOT / "examples"))
    import fullmap_motion as fm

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

    # Test 1: CLIMB_UP routes through jump_grab with from_y
    clk = FakeClock()
    mc = fm.MotionController(DummyDriver(), get_world_pos=lambda: (100.0, 300.0), sleep=clk.sleep, clock=clk.now)
    called = []
    mc.jump_grab = lambda edge, fb=None, tb=None, from_y=None: (called.append((edge.action, from_y)) or True)
    edge_climb = SimpleNamespace(action="CLIMB_UP", from_id=1, to_id=2, trigger_x=200.0)
    assert mc.execute_edge(edge_climb, from_bounds=(0.0, 300.0), to_bounds=(0.0, 300.0), from_y=345.0) is True
    assert called == [("CLIMB_UP", 345.0)], f"Unexpected dispatch: {called}"

    # Test 2: tx is None falls back to static_rope_grab(max_jumps=2)
    mc2 = fm.MotionController(DummyDriver(), get_world_pos=lambda: (100.0, 300.0), sleep=clk.sleep, clock=clk.now)
    fb_calls = []
    mc2.static_rope_grab = lambda e, fb=None, tb=None, walk_to_rope=True, max_jumps=3: (
        fb_calls.append((walk_to_rope, max_jumps)) or True
    )
    edge_no_tx = SimpleNamespace(action="CLIMB_UP", from_id=1, to_id=2, trigger_x=200.0, takeoff_x=None, takeoff_y=None)
    assert mc2.jump_grab(edge_no_tx, from_bounds=(190.0, 210.0), to_bounds=(0.0, 300.0), from_y=345.0) is True
    assert fb_calls == [(True, 2)], f"Unexpected fallback: {fb_calls}"

    print("[verify] unit tests passed (CLIMB_UP->jump_grab, tx=None->static_rope_grab max_jumps=2).")


def verify() -> None:
    py_compile.compile(str(TARGET), doraise=True)
    text = TARGET.read_text(encoding="utf-8")
    for name, _old, new in PATCHES:
        assert new in text, f"Patched block missing: {name}"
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
