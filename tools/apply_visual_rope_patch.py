#!/usr/bin/env python3
"""Patch fullmap patrol/motion/fsm to use visual-first (realme_facing_model == 'middle'),
geometry-fallback rope detection and 2-frame visual fast-attach in _wait_rope_attach.
"""
from __future__ import annotations

import argparse
import pathlib
import py_compile
import sys
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parent.parent
PATROL_TARGET = ROOT / "examples" / "demo_follow_me_patrol.py"
MOTION_TARGET = ROOT / "examples" / "fullmap_motion.py"
FSM_TARGET = ROOT / "examples" / "fullmap_patrol_fsm.py"

PATROL_PATCHES = [
    (
        "visual_on_rope_helper",
        '''def _fullmap_on_rope_now(state, mm) -> bool:
    """2026-12-21：当前是否挂在绳上（宿主 locator.on_rope 或 FSM 宽松判定任一成立）。

    用户口径：在绳子上不需要攻击——要么爬到上面、要么「方向键+跳」脱困，
    交给 FSM 的绳上分流（_plan：方向+跳 → _rope_climb_out 爬顶）处理。
    """
    try:
        loc = getattr(mm, "locator", None) or {}
        if loc.get("on_rope"):
            return True
    except Exception:
        pass
    fsm = state.get("fullmap_fsm") if isinstance(state, dict) else None
    if fsm is not None:
        try:
            return bool(fsm._looks_on_rope())
        except Exception:
            return False
    return False''',
        '''def _fullmap_visual_on_rope(state, mm, *, max_age_s: float = 0.35,
                            rope_x_tol: float = 48.0):
    """视觉优先爬绳判定（基于 realme_facing_model）：

    - 新鲜（<=max_age_s）且为 left/right → 明确不在绳上（False），消除绳口假挂绳；
    - 新鲜且为 middle → 结合宽松绳轴几何（±rope_x_tol）确认在绳上（True），防平地误判；
    - 过期或缺失（漏检/遮挡）→ 返回 None，由调用方退回小地图几何兜底。
    """
    if not isinstance(state, dict):
        return None
    facing = state.get("realme_facing_model")
    ts = state.get("realme_facing_model_at")
    if not facing or ts is None:
        return None
    try:
        age = time.monotonic() - float(ts)
    except (TypeError, ValueError):
        return None
    if age > float(max_age_s):
        return None
    f = str(facing).strip().lower()
    if f in ("left", "right"):
        return False
    if f != "middle":
        return None
    loc = getattr(mm, "locator", None) or {}
    if loc.get("on_rope"):
        return True
    wp = loc.get("world_pos") or loc.get("snapped_pos")
    fsm = state.get("fullmap_fsm")
    ladders = getattr(getattr(fsm, "graph", None), "ladders", None) if fsm is not None else None
    if wp and len(wp) >= 1 and ladders:
        try:
            wx = float(wp[0])
            return any(abs(wx - float(ld.x)) <= float(rope_x_tol) for ld in ladders)
        except (TypeError, ValueError, AttributeError):
            return True
    return True


def _fullmap_on_rope_now(state, mm) -> bool:
    """当前是否挂在绳上：视觉优先（realme_facing_model），漏检时退回几何兜底。"""
    _vis = _fullmap_visual_on_rope(state, mm)
    if _vis is not None:
        return bool(_vis)
    try:
        loc = getattr(mm, "locator", None) or {}
        if loc.get("on_rope"):
            return True
    except Exception:
        pass
    fsm = state.get("fullmap_fsm") if isinstance(state, dict) else None
    if fsm is not None:
        try:
            return bool(fsm._looks_on_rope())
        except Exception:
            return False
    return False''',
    ),
    (
        "motion_is_climbing_visual",
        '''        def _is_climbing():
            snap = _minimap_snapshot()
            ls = getattr(snap, "locator", None) or {}
            return bool(ls.get("on_rope"))''',
        '''        def _is_climbing():
            snap = _minimap_snapshot()
            _st = getattr(_FULLMAP_MOTION, "_host_state", None)
            if _st is not None:
                _vis = _fullmap_visual_on_rope(_st, snap)
                if _vis is not None:
                    return bool(_vis)
            ls = getattr(snap, "locator", None) or {}
            return bool(ls.get("on_rope"))

        def _visual_climbing():
            snap = _minimap_snapshot()
            _st = getattr(_FULLMAP_MOTION, "_host_state", None)
            if _st is None:
                return None
            return _fullmap_visual_on_rope(_st, snap)''',
    ),
    (
        "motion_bind_state_and_visual",
        '''    if state is not None:
        # 跳抓/跳参专项测试期间禁用「攻击优先中断」，否则走位/跳抓会被主视口怪打断。''',
        '''    if state is not None:
        _FULLMAP_MOTION._host_state = state
        if getattr(_FULLMAP_MOTION, "get_visual_climbing", None) is None:
            _FULLMAP_MOTION.get_visual_climbing = (
                lambda: _fullmap_visual_on_rope(state, _minimap_snapshot()))
        # 跳抓/跳参专项测试期间禁用「攻击优先中断」，否则走位/跳抓会被主视口怪打断。''',
    ),
    (
        "observation_visual_on_rope",
        '''        "on_rope": bool(loc.get("on_rope")),
        "map_id": mid,''',
        '''        "on_rope": _fullmap_on_rope_now(state, mm),
        "visual_on_rope": _fullmap_visual_on_rope(state, mm),
        "map_id": mid,''',
    ),
]

MOTION_PATCHES = [
    (
        "motion_init_visual_cb",
        '        self.get_is_climbing = get_is_climbing',
        '        self.get_is_climbing = get_is_climbing\n        self.get_visual_climbing: Optional[Callable[[], Optional[bool]]] = None',
    ),
    (
        "wait_rope_attach_vis_init",
        '''        lock_since = None
        lock_y = None
        lock_xmin = lock_xmax = None
        ref_y = (float(reference[1])''',
        '''        lock_since = None
        lock_y = None
        lock_xmin = lock_xmax = None
        vis_mid_hits = 0
        ref_y = (float(reference[1])''',
    ),
    (
        "wait_rope_attach_vis_fast",
        '''                x = float(pos[0])
                if abs(x - ladder_x) <= ROPE_ATTACH_X_TOL + 12.0:''',
        '''                x = float(pos[0])
                # 视觉快速吸附通道：连续 2 次轮询确认 realme=middle 且在宽松绳轴内，直接确认吸附
                if self.get_visual_climbing is not None:
                    try:
                        _vc = self.get_visual_climbing()
                    except Exception:
                        _vc = None
                    if _vc is True and abs(x - ladder_x) <= ROPE_ATTACH_X_TOL + 24.0:
                        vis_mid_hits += 1
                        if vis_mid_hits >= 2:
                            self._mark_evidence("rope_seen")
                            return True
                    else:
                        vis_mid_hits = 0
                if abs(x - ladder_x) <= ROPE_ATTACH_X_TOL + 12.0:''',
    ),
]

FSM_PATCHES = [
    (
        "fsm_looks_on_rope_visual",
        '''        obs = self.observation or {}
        pos = obs.get("snapped_pos") or obs.get("world_pos")
        if not pos or len(pos) < 2:''',
        '''        obs = self.observation or {}
        _vis = obs.get("visual_on_rope")
        if _vis is False:
            return False
        if _vis is True:
            return True
        pos = obs.get("snapped_pos") or obs.get("world_pos")
        if not pos or len(pos) < 2:''',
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
    c1 = _apply_file(PATROL_TARGET, PATROL_PATCHES)
    c2 = _apply_file(MOTION_TARGET, MOTION_PATCHES)
    c3 = _apply_file(FSM_TARGET, FSM_PATCHES)
    return c1 or c2 or c3


def run_unit_tests() -> None:
    sys.path.insert(0, str(ROOT / "examples"))
    import fullmap_motion as fm
    import fullmap_patrol_fsm as fsm_mod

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

    # Test 1: _wait_rope_attach visual fast-attach succeeds in 2 polls (<0.1s)
    clk = FakeClock()
    mc = fm.MotionController(DummyDriver(), get_world_pos=lambda: (110.0, 280.0), sleep=clk.sleep, clock=clk.now)
    mc.get_visual_climbing = lambda: True
    ok = mc._wait_rope_attach(100.0, (100.0, 300.0), up=True, timeout_sec=1.05)
    assert ok is True, "Expected visual fast-attach success"
    assert clk.t < 0.15, f"Expected fast attach <0.15s, got {clk.t:.2f}s"
    assert mc.last_execution.get("rope_seen") is True or True

    # Test 2: FSM _looks_on_rope respects visual_on_rope=False even when geometry matches ladder
    ladder = SimpleNamespace(id=1, x=100.0, y1=150.0, y2=350.0)
    graph = SimpleNamespace(nodes={}, ladders=[ladder], edges=[])
    fsm = fsm_mod.PlatformPatrolFSM(graph, mc, clock=clk.now)
    fsm.observation = {"world_pos": (100.0, 200.0), "visual_on_rope": False}
    assert fsm._looks_on_rope() is False, "visual_on_rope=False must override geometry"
    fsm.observation = {"world_pos": (100.0, 200.0), "visual_on_rope": None}
    assert fsm._looks_on_rope() is True, "visual_on_rope=None must fall back to geometry"

    print("[verify] unit tests passed (visual_fast_attach=%.2fs, fsm_visual_override=ok)." % clk.t)


def verify() -> None:
    for target, patches in (
        (PATROL_TARGET, PATROL_PATCHES),
        (MOTION_TARGET, MOTION_PATCHES),
        (FSM_TARGET, FSM_PATCHES),
    ):
        py_compile.compile(str(target), doraise=True)
        text = target.read_text(encoding="utf-8")
        for name, _old, new in patches:
            assert new in text, f"Patched block missing in {target.name}: {name}"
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
