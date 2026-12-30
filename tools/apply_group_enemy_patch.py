#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""聚怪站位高优先级修复补丁（幂等 + 自检）。

修复内容：
1) 屏幕聚怪（_combat_screen_group_delta）：
   - 启用群攻时使用 _effective_attack_reach_px() 读取 GROUP_ATTACK_RANGE；
   - 补齐覆盖增量判断（current_coverage == 0 or coverage > current_coverage），
     避免单怪/已满覆盖时仍强行贴脸走位并压制攻击。
2) 全图模式冷却期空窗 & 瞬移拦截：
   - _patrol_tick 的 _defer_for_aoe 增加战斗走位冷却检查，冷却期直接原地开打，
     消除 2s 既不走也不打并交还巡路的空窗；
   - _patrol_teleport_tick 增加 ignore_probe_hit 参数，聚怪奔向更高覆盖点
     或悬崖/围栏安全拉回时允许瞬移，不再被当前单怪 probe 命中拦死。
3) 悬崖/围栏外安全拉回：
   - CombatBrain.update 检查 current_x 是否落在合法 bounds 内，越界时强制
     engage 并标记 reason='cliff_or_fence_pullback'；
   - 单体覆盖分支、_patrol_tick 及 _fullmap_combat_motion 均尊重该安全拉回，
     不被攻击盒早停打断。
"""

from __future__ import annotations

import argparse
import math
import os
import py_compile
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _apply_replacements(rel_path: str, pairs: list[tuple[str, str, str]]) -> bool:
    path = REPO_ROOT / rel_path
    text = path.read_text(encoding="utf-8")
    newline = "\r\n" if "\r\n" in text else "\n"
    norm = text.replace("\r\n", "\n")
    changed = False
    for label, old, new in pairs:
        if new in norm:
            print(f"[skip] {rel_path}: {label} already applied")
            continue
        count = norm.count(old)
        if count != 1:
            raise RuntimeError(
                f"Anchor mismatch in {rel_path} [{label}]: expected 1, found {count}"
            )
        norm = norm.replace(old, new, 1)
        changed = True
        print(f"[ok]   {rel_path}: {label}")
    if changed:
        out = norm.replace("\n", newline)
        path.write_text(out, encoding="utf-8")
    return changed


PATCHES: dict[str, list[tuple[str, str, str]]] = {
    "examples/fullmap_combat.py": [
        (
            "cliff_or_fence_pullback",
            """            need_move = (
                abs(plan.x - current_x) > self.arrive_tol
                and (plan.current_coverage == 0 or plan.coverage > plan.current_coverage)
            )
            direction = 0 if not need_move else (1 if plan.x > current_x else -1)
            if direction:
                self.last_dir = direction
            action = "attack" if not need_move else "engage"
            reason = ("scanline_in_range"
                      if (not need_move and abs(plan.x - current_x) > self.arrive_tol)
                      else "scanline_center_biased")""",
            """            outside_bounds = not (bounds[0] <= float(current_x) <= bounds[1])
            need_move = (
                abs(plan.x - current_x) > self.arrive_tol
                and (outside_bounds or plan.current_coverage == 0
                     or plan.coverage > plan.current_coverage)
            )
            direction = 0 if not need_move else (1 if plan.x > current_x else -1)
            if direction:
                self.last_dir = direction
            action = "attack" if not need_move else "engage"
            if need_move and outside_bounds:
                reason = "cliff_or_fence_pullback"
            elif not need_move and abs(plan.x - current_x) > self.arrive_tol:
                reason = "scanline_in_range"
            else:
                reason = "scanline_center_biased"""",
        ),
    ],
    "examples/demo_follow_me_combat.py": [
        (
            "screen_group_use_group_attack_range",
            """        _fwd_r = float(ATTACK_RANGE.get("forward", 240) or 240)
        radius = max(1.0, min(float(ATTACK_RANGE.get("left", _fwd_r) or _fwd_r),
                              float(ATTACK_RANGE.get("right", _fwd_r) or _fwd_r)))""",
            """        if GROUP_ATTACK_ENABLED:
            radius = max(1.0, float(_effective_attack_reach_px()))
        else:
            _fwd_r = float(ATTACK_RANGE.get("forward", 240) or 240)
            radius = max(1.0, min(float(ATTACK_RANGE.get("left", _fwd_r) or _fwd_r),
                                  float(ATTACK_RANGE.get("right", _fwd_r) or _fwd_r)))""",
        ),
        (
            "screen_group_coverage_delta_check",
            """    needs_move = abs(plan.x - rx) > max(0.0, float(
        CONFIG.get("combat_screen_arrive_tol_px", 18.0)))""",
            """    _screen_tol = max(0.0, float(
        CONFIG.get("combat_screen_arrive_tol_px", 18.0)))
    needs_move = (
        abs(plan.x - rx) > _screen_tol
        and (plan.current_coverage == 0 or plan.coverage > plan.current_coverage)
    )""",
        ),
        (
            "preserve_pullback_in_single_mode",
            """        if (not CONFIG.get("group_enemy_enabled", False)
                and decision.layer == "combat"
                and decision.action in ("engage", "attack")
                and world_monsters
                and bounds is not None):""",
            """        if (not CONFIG.get("group_enemy_enabled", False)
                and decision.layer == "combat"
                and decision.action in ("engage", "attack")
                and decision.reason != "cliff_or_fence_pullback"
                and world_monsters
                and bounds is not None):""",
        ),
        (
            "motion_teleport_ignore_probe_hit",
            """            if _patrol_teleport_tick(
                    state, delta, (getattr(snap, "seq", None), getattr(mm, "seq", None)),
                    (stand_screen_x, float((meta.get("realme") or (0.0, 0.0))[1])),
                    settings, landing_guard=_landing_guard):
                return True""",
            """            _tp_ignore_probe = bool(
                getattr(decision, "reason", "") == "cliff_or_fence_pullback"
                or (bool(CONFIG.get("group_enemy_enabled", False))
                    and int(getattr(decision, "coverage", 0) or 0)
                    > max(1, int(getattr(decision, "current_coverage", 0) or 0)))
            )
            if _patrol_teleport_tick(
                    state, delta, (getattr(snap, "seq", None), getattr(mm, "seq", None)),
                    (stand_screen_x, float((meta.get("realme") or (0.0, 0.0))[1])),
                    settings, landing_guard=_landing_guard,
                    ignore_probe_hit=_tp_ignore_probe):
                return True""",
        ),
        (
            "motion_allow_hit_interrupt_respect_pullback",
            """    _allow_hit_interrupt = (
        decision.action == "engage"
        and not (bool(CONFIG.get("group_enemy_enabled", False))
                 and int(getattr(decision, "coverage", 0) or 0) > 1)
    )""",
            """    _allow_hit_interrupt = (
        decision.action == "engage"
        and getattr(decision, "reason", "") != "cliff_or_fence_pullback"
        and not (bool(CONFIG.get("group_enemy_enabled", False))
                 and int(getattr(decision, "coverage", 0) or 0) > 1)
    )""",
        ),
    ],
    "examples/demo_follow_me_patrol.py": [
        (
            "teleport_tick_ignore_probe_hit_param",
            """def _patrol_teleport_tick(state, delta, seq, target, settings,
                          landing_guard=None) -> bool:
    \"\"\"平台巡逻的瞬移接近；返回 True 表示本帧由瞬移流程接管。

    - 只在「瞬移完成 +60ms 后采集的新识别帧」上判定瞬移是否有效（P2-H7），
      避免异步检测线程刚吐出的瞬移前旧帧误判撞墙/反向拉回；
    - 触发条件：距离 > 阈值、无 jc 抑制、冷却已过、未在退避期；
    - 触发后清空定位/怪物追踪缓存并等新鲜帧再决策。
    \"\"\"
    enabled, threshold, order = _patrol_teleport_conf(settings)
    if not enabled or threshold <= 0:
        state["patrol_tp_pending"] = None
        return False
    probe = state.get("probe")
    if probe and probe[0] and not state.get("jc_suppress"):""",
            """def _patrol_teleport_tick(state, delta, seq, target, settings,
                          landing_guard=None,
                          ignore_probe_hit: bool = False) -> bool:
    \"\"\"平台巡逻的瞬移接近；返回 True 表示本帧由瞬移流程接管。

    - 只在「瞬移完成 +60ms 后采集的新识别帧」上判定瞬移是否有效（P2-H7），
      避免异步检测线程刚吐出的瞬移前旧帧误判撞墙/反向拉回；
    - 触发条件：距离 > 阈值、无 jc 抑制、冷却已过、未在退避期；
    - 触发后清空定位/怪物追踪缓存并等新鲜帧再决策。
    \"\"\"
    enabled, threshold, order = _patrol_teleport_conf(settings)
    if not enabled or threshold <= 0:
        state["patrol_tp_pending"] = None
        return False
    probe = state.get("probe")
    if not ignore_probe_hit and probe and probe[0] and not state.get("jc_suppress"):""",
        ),
        (
            "platform_patrol_tp_ignore_probe_when_grouping",
            """    # 距离超过阈值时先走「方向键 + 瞬移键」接近；小于阈值/冷却中自动回落普通走位
    if _patrol_teleport_tick(state, delta, getattr(mm, "seq", None),
                             target, settings):
        return""",
            """    # 距离超过阈值时先走「方向键 + 瞬移键」接近；小于阈值/冷却中自动回落普通走位
    if _patrol_teleport_tick(state, delta, getattr(mm, "seq", None),
                             target, settings,
                             ignore_probe_hit=group_move):
        return""",
        ),
        (
            "patrol_tick_defer_for_aoe_cooldown_and_pullback",
            """                # 仅开启群攻聚怪且确实在奔向更高多怪覆盖点时才暂缓立刻出手；
                # 单体/非聚怪模式或途经台逆向聚怪被拦截时，只要 _has_ready 为真就立刻停步开打。
                _defer_for_aoe = bool(
                    decision is not None and decision.action == "engage"
                    and bool(CONFIG.get("group_enemy_enabled", False))
                    and int(getattr(decision, "coverage", 0) or 0)
                    > max(1, int(getattr(decision, "current_coverage", 0) or 0))
                )""",
            """                # 仅当战斗走位未处冷却，且「悬崖/围栏安全拉回」或「开启聚怪正奔向更高多怪覆盖点」时
                # 才暂缓立刻出手；走位冷却期内直接原地开打，避免 2s 既不走也不打的空窗。
                _combat_motion_ready = float(now) >= float(
                    state.get("combat_motion_cooldown_until") or 0.0)
                _need_safe_pullback = bool(
                    decision is not None and decision.action == "engage"
                    and getattr(decision, "reason", "") == "cliff_or_fence_pullback"
                )
                _defer_for_aoe = bool(
                    _combat_motion_ready
                    and decision is not None and decision.action == "engage"
                    and (
                        _need_safe_pullback
                        or (bool(CONFIG.get("group_enemy_enabled", False))
                            and int(getattr(decision, "coverage", 0) or 0)
                            > max(1, int(getattr(decision, "current_coverage", 0) or 0)))
                    )
                )""",
        ),
    ],
    "examples/demo_follow_me_combat_ext1.py": [
        (
            "dual_layer_tp_ignore_probe_when_grouping",
            """                        if (_dl_tp_margin_ok(safe_zones, me_cx, me_cy, dx_tp)
                                and _patrol_teleport_tick(
                                    state, patrol_delta, getattr(mm, "seq", None),
                                    patrol_meta.get("box"), settings)):
                            _dl_release_dirs(state)
                            return""",
            """                        if (_dl_tp_margin_ok(safe_zones, me_cx, me_cy, dx_tp)
                                and _patrol_teleport_tick(
                                    state, patrol_delta, getattr(mm, "seq", None),
                                    patrol_meta.get("box"), settings,
                                    ignore_probe_hit=bool(state.get("patrol_group_move")))):
                            _dl_release_dirs(state)
                            return""",
        ),
    ],
}


def verify() -> None:
    for rel in PATCHES:
        py_compile.compile(str(REPO_ROOT / rel), doraise=True)
    print("[verify] py_compile passed for all patched files")

    examples_dir = str(REPO_ROOT / "examples")
    if examples_dir not in sys.path:
        sys.path.insert(0, examples_dir)

    import fullmap_combat as fc

    # 1) 悬崖/围栏外安全拉回测试：即使当前覆盖已达最大，也要往合法边界内拉回
    brain = fc.CombatBrain(radius=240.0, edge_margin=25.0, arrive_tol=18.0)
    dec = brain.update(
        now=1.0, seq=1, map_id="m1", platform_id=1,
        current_x=5.0, current_y=100.0,
        platform_bounds=(0.0, 400.0),
        monsters=[{"x": 120.0, "y": 100.0, "track_id": 1}],
    )
    assert dec.action == "engage", f"Expected engage pullback, got {dec}"
    assert dec.reason == "cliff_or_fence_pullback", f"Unexpected reason: {dec}"
    assert 25.0 <= dec.target_x <= 375.0, f"Target out of safe bounds: {dec}"

    # 围栏外同理拉回
    fence = fc.WorldRect(x=100.0, y=0.0, w=200.0, h=300.0)
    dec_f = brain.update(
        now=2.0, seq=2, map_id="m1", platform_id=1,
        current_x=50.0, current_y=100.0,
        platform_bounds=(0.0, 400.0),
        monsters=[{"x": 180.0, "y": 100.0, "track_id": 1}],
        fence=fence, fence_configured=True,
    )
    assert dec_f.action == "engage" and dec_f.reason == "cliff_or_fence_pullback", dec_f
    assert 100.0 <= dec_f.target_x <= 300.0, dec_f

    # 合法边界内且已满覆盖 → 保持 attack，不反复挪位
    dec_in = brain.update(
        now=3.0, seq=3, map_id="m1", platform_id=1,
        current_x=110.0, current_y=100.0,
        platform_bounds=(0.0, 400.0),
        monsters=[{"x": 180.0, "y": 100.0, "track_id": 1}],
        fence=fence, fence_configured=True,
    )
    assert dec_in.action == "attack", f"Expected attack inside bounds, got {dec_in}"

    # 2) 验证 _combat_screen_group_delta（覆盖数增量 + GROUP_ATTACK_RANGE）
    combat_src = (REPO_ROOT / "examples/demo_follow_me_combat.py").read_text(encoding="utf-8")
    ns = {
        "math": math,
        "CONFIG": {"group_enemy_enabled": True, "combat_center_bias": 0.35,
                   "combat_screen_arrive_tol_px": 18.0},
        "ATTACK_RANGE": {"up": 140, "down": 140, "forward": 100},
        "GROUP_ATTACK_ENABLED": True,
        "GROUP_ATTACK_RANGE": 250,
        "_log_once_platform": lambda *_a, **_kw: None,
    }
    exec(compile(combat_src, "demo_follow_me_combat.py", "exec"), ns)

    # 单怪在攻击范围内（距 120px <= 250px）：不应强制贴脸挪位
    st1 = {"active_mode": "platform_patrol"}
    m1 = {"realme": (100.0, 200.0), "candidate_list": [{"center": (220.0, 200.0)}]}
    ns["_combat_screen_group_delta"](st1, (-120.0, 0.0, 120.0), m1)
    assert m1["combat_group"]["coverage"] == 1 and m1["combat_group"]["current"] == 1
    assert st1["patrol_group_move"] is False, "Single monster in range must not force move"

    # 群攻范围 250px 生效：当前打到 1 只(220)，走到 350 可打 2 只(220, 560) → 应移动
    st2 = {"active_mode": "platform_patrol"}
    m2 = {
        "realme": (100.0, 200.0),
        "candidate_list": [{"center": (220.0, 200.0)}, {"center": (560.0, 200.0)}],
    }
    ns["_combat_screen_group_delta"](st2, (-120.0, 0.0, 120.0), m2)
    assert m2["combat_group"]["coverage"] == 2, f"Expected GROUP_ATTACK_RANGE=250 to cover 2, got {m2}"
    assert m2["combat_group"]["current"] == 1
    assert st2["patrol_group_move"] is True, "Higher coverage should trigger group move"

    # 3) 验证 _patrol_teleport_tick 的 ignore_probe_hit
    patrol_src = (REPO_ROOT / "examples/demo_follow_me_patrol.py").read_text(encoding="utf-8")
    tp_called = []
    pns = {
        "math": math,
        "time": __import__("time"),
        "CONFIG": {
            "patrol_teleport_enabled": True,
            "patrol_teleport_dist_px": 200.0,
            "patrol_teleport_order": "dir_then_key",
            "patrol_teleport_min_h_ratio": 0.5,
            "patrol_teleport_cooldown_s": (0.5, 0.6),
            "patrol_teleport_fail_backoff_s": 4.0,
            "teleport_key": "g",
        },
        "_diag": lambda *_a, **_kw: None,
        "log": lambda *_a, **_kw: None,
        "_log_once_platform": lambda *_a, **_kw: None,
        "_rand_s": lambda *_a, **_kw: 0.5,
        "_reset_jump_state": lambda *_a, **_kw: None,
        "_reset_after_teleport": lambda *_a, **_kw: None,
    }
    exec(compile(patrol_src, "demo_follow_me_patrol.py", "exec"), pns)
    pns["_do_patrol_teleport"] = lambda state, key, order, reason: (tp_called.append(key) or True)

    st_tp = {"probe": (True, "hit", None, None, [])}
    res_block = pns["_patrol_teleport_tick"](st_tp, (-260.0, 0.0, 260.0), 10, (360.0, 200.0), {})
    assert res_block is False and not tp_called, "Default mode should still block teleport on probe hit"
    res_allow = pns["_patrol_teleport_tick"](
        st_tp, (-260.0, 0.0, 260.0), 10, (360.0, 200.0), {}, ignore_probe_hit=True
    )
    assert res_allow is True and tp_called == ["right"], "ignore_probe_hit=True should allow group teleport"

    print("[verify] all group-enemy positioning assertions PASSED")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    for rel, pairs in PATCHES.items():
        _apply_replacements(rel, pairs)
    if args.verify:
        verify()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
