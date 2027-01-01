#!/usr/bin/env python3
"""Patch examples/fullmap_motion.py with P0 motion speedup optimizations:
1. _wait_rope_attach early exit on landing + static_rope_grab timeout 1.6s -> 1.05s.
2. jump_grab fallback static_rope_grab limited to max_jumps=2 and skipped if >120px from rope.
3. walk_to_x active-press stuck jump escape threshold 3.5s -> 1.3s.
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
        "walk_stuck_const",
        'WALK_TIMEOUT = 3.5       # 走位超时（s）',
        'WALK_TIMEOUT = 3.5       # 走位超时（s）\nWALK_STUCK_JUMP_S = 1.3  # P0-3：主动按方向键推墙/台阶棱时提前触发首次跳跃脱困（s）',
    ),
    (
        "walk_stuck_thr",
        '''            # 05 §6.1：X/Y 位移跨度均小于 12px，持续 3.5s 才判位移停滞。
            if still_origin is None:
                still_origin = (x, pos[1], self._clock())
            elif abs(x - still_origin[0]) >= 12.0 or abs(pos[1] - still_origin[1]) >= 12.0:
                still_origin = (x, pos[1], self._clock())
            elif self._clock() - still_origin[2] >= 3.5:''',
        '''            # P0-3：主动按住方向键推墙/台阶棱时，1.3s 位移 <12px 即先触发首次跳跃脱困；
            # 脱困后仍无位移则 1.5s 复判失败，避免白白顶墙 3.5s。
            _stuck_thr = (WALK_STUCK_JUMP_S
                          if (not escaped and press_dir is not None)
                          else (1.5 if escaped else 3.5))
            if still_origin is None:
                still_origin = (x, pos[1], self._clock())
            elif abs(x - still_origin[0]) >= 12.0 or abs(pos[1] - still_origin[1]) >= 12.0:
                still_origin = (x, pos[1], self._clock())
            elif self._clock() - still_origin[2] >= _stuck_thr:''',
    ),
    (
        "rope_attach_early_land",
        '''        t0 = self._clock()
        repress_done = False
        last_pos = None
        lock_since = None
        lock_y = None
        lock_xmin = lock_xmax = None
        while self._clock() - t0 < timeout_sec:''',
        '''        t0 = self._clock()
        repress_done = False
        last_pos = None
        lock_since = None
        lock_y = None
        lock_xmin = lock_xmax = None
        ref_y = (float(reference[1])
                 if (reference is not None and len(reference) >= 2) else None)
        land_last_y = None
        land_still_since = None
        while self._clock() - t0 < timeout_sec:''',
    ),
    (
        "rope_attach_land_check",
        '''                else:
                    lock_since = None
                    lock_y = None
                    lock_xmin = lock_xmax = None
            # #14：去掉每 0.12s 定时重发 key_down(up) 的 8Hz 节拍——Up 一直按住即可；''',
        '''                else:
                    lock_since = None
                    lock_y = None
                    lock_xmin = lock_xmax = None
                # P0-1：起跳 ≥0.35s 后若未进入锁绳且 Y 已回落到起跳基准附近并停稳 0.10s，
                # 说明本次已落地未吸附，提前退出避免按住 Up 干等超时。
                if up and lock_since is None and ref_y is not None and (now - t0) >= 0.35:
                    _cur_y = float(pos[1])
                    if _cur_y >= ref_y - 12.0:
                        if land_last_y is None or abs(_cur_y - land_last_y) >= 2.0:
                            land_last_y = _cur_y
                            land_still_since = now
                        elif now - land_still_since >= 0.10:
                            self.log("· [抓绳] 落地提前退出：t=%.2fs x=%.1f y=%.1f"
                                     % (now - t0, x, _cur_y))
                            return False
                    else:
                        land_last_y = None
                        land_still_since = None
                else:
                    land_last_y = None
                    land_still_since = None
            # #14：去掉每 0.12s 定时重发 key_down(up) 的 8Hz 节拍——Up 一直按住即可；''',
    ),
    (
        "static_rope_grab_sig",
        '''    def static_rope_grab(self, edge, from_bounds=None, to_bounds=None,
                         walk_to_rope: bool = True) -> bool:''',
        '''    def static_rope_grab(self, edge, from_bounds=None, to_bounds=None,
                         walk_to_rope: bool = True,
                         max_jumps: int = 3) -> bool:''',
    ),
    (
        "static_rope_grab_timeout",
        'if not self._wait_rope_attach(rope_x, reference, timeout_sec=1.6):',
        'if not self._wait_rope_attach(rope_x, reference, timeout_sec=1.05):',
    ),
    (
        "static_rope_grab_max_jumps",
        '''        if dir_key is None:
            self._wait_rope_fall_landing(timeout_sec=0.45)
            cur_after = _best_x(self._pos())
            first_dir = (KEY_RIGHT if (cur_after is not None and rope_x >= cur_after)
                         else KEY_LEFT)
            second_dir = KEY_LEFT if first_dir == KEY_RIGHT else KEY_RIGHT
            if _do_grab_jump(first_dir):
                return True
            if self._cancel_requested or self.last_walk_priority_interrupted:
                return False
            self._wait_rope_fall_landing(timeout_sec=0.45)
            try:
                self.driver.swap_direction(second_dir)
                self._sleep_hold(0.055)
            finally:
                self.driver.key_up(second_dir)
            if self._cancel_requested or self.last_walk_priority_interrupted:
                return False
            if _do_grab_jump(second_dir):
                return True''',
        '''        max_jumps = max(1, int(max_jumps))
        if dir_key is None and max_jumps >= 2:
            self._wait_rope_fall_landing(timeout_sec=0.45)
            cur_after = _best_x(self._pos())
            first_dir = (KEY_RIGHT if (cur_after is not None and rope_x >= cur_after)
                         else KEY_LEFT)
            second_dir = KEY_LEFT if first_dir == KEY_RIGHT else KEY_RIGHT
            if _do_grab_jump(first_dir):
                return True
            if self._cancel_requested or self.last_walk_priority_interrupted:
                return False
            if max_jumps >= 3:
                self._wait_rope_fall_landing(timeout_sec=0.45)
                try:
                    self.driver.swap_direction(second_dir)
                    self._sleep_hold(0.055)
                finally:
                    self.driver.key_up(second_dir)
                if self._cancel_requested or self.last_walk_priority_interrupted:
                    return False
                if _do_grab_jump(second_dir):
                    return True''',
    ),
    (
        "jump_grab_fallback_limit",
        '''        if self.run_jump_grab_fallback_enabled:
            self.log("· [跳抓] 未抓中，落地后尝试绳下原地抓（单次兜底）")
            return self.static_rope_grab(edge, from_bounds, to_bounds)''',
        '''        if self.run_jump_grab_fallback_enabled:
            _land_pos = self._pos()
            if _land_pos is not None and abs(float(_land_pos[0]) - rope_x) > 120.0:
                self.log("· [跳抓] 落地后距绳轴过远（%.0fpx > 120px），跳过原地抓兜底"
                         % abs(float(_land_pos[0]) - rope_x))
                return False
            self.log("· [跳抓] 未抓中，落地后尝试绳下原地抓（限 2 跳兜底）")
            return self.static_rope_grab(edge, from_bounds, to_bounds, max_jumps=2)''',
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
        def __init__(self) -> None:
            self.events = []
        def key_down(self, k: str) -> None:
            self.events.append(("down", k))
        def key_up(self, k: str) -> None:
            self.events.append(("up", k))
        def tap(self, k: str, d: float) -> None:
            self.events.append(("tap", k, d))
        def swap_direction(self, k: str) -> None:
            self.events.append(("swap", k))

    # Test 1: _wait_rope_attach early exit on landing (<0.6s instead of 1.6s)
    clk = FakeClock()
    drv = DummyDriver()
    mc = fm.MotionController(drv, get_world_pos=lambda: (200.0, 300.0), sleep=clk.sleep, clock=clk.now)
    ok = mc._wait_rope_attach(100.0, (100.0, 300.0), up=True, timeout_sec=1.6)
    assert ok is False, "Expected attach failure"
    assert clk.t < 0.7, f"Expected early landing exit <0.7s, got {clk.t:.2f}s"

    # Test 2: static_rope_grab respects max_jumps=2
    clk2 = FakeClock()
    drv2 = DummyDriver()
    mc2 = fm.MotionController(drv2, get_world_pos=lambda: (100.0, 300.0), sleep=clk2.sleep, clock=clk2.now)
    edge = SimpleNamespace(trigger_x=100.0, takeoff_y=345.0, from_id=1, to_id=2)
    ok2 = mc2.static_rope_grab(edge, from_bounds=(0.0, 300.0), to_bounds=(0.0, 300.0), walk_to_rope=False, max_jumps=2)
    assert ok2 is False
    jump_downs = [e for e in drv2.events if e == ("down", fm.KEY_JUMP)]
    assert len(jump_downs) == 2, f"Expected 2 jumps with max_jumps=2, got {len(jump_downs)}"

    # Test 3: walk_to_x triggers stuck jump escape around 1.3s instead of 3.5s
    clk3 = FakeClock()
    drv3 = DummyDriver()
    mc3 = fm.MotionController(drv3, get_world_pos=lambda: (100.0, 300.0), sleep=clk3.sleep, clock=clk3.now)
    jump_at = []
    orig_jump = mc3.jump_step
    def _spy_jump(*a, **kw):
        jump_at.append(clk3.t)
        return orig_jump(*a, **kw)
    mc3.jump_step = _spy_jump
    ok3 = mc3.walk_to_x(250.0, timeout_sec=5.0)
    assert ok3 is False
    assert jump_at and 1.2 <= jump_at[0] <= 1.6, f"Expected first stuck jump near 1.3s, got {jump_at}"
    print("[verify] unit tests passed (early_land=%.2fs, max_jumps=%d, stuck_jump=%.2fs)."
          % (clk.t, len(jump_downs), jump_at[0]))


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
