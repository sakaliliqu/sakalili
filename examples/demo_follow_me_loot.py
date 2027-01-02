# -*- coding: utf-8 -*-
"""demo_follow_me 語意模組：掉落物偵測、拾取走位與 P9 仲裁。"""



def _fullmap_get_p9(state):
    """获取或延迟初始化 P9Coordinator（BotState + DetectionGeneration + LootPlanner）。"""
    p9 = state.get("fullmap_p9")
    if p9 is not None:
        return p9
    failed_at = state.get("fullmap_p9_failed_at")
    if failed_at is not None and (time.monotonic() - float(failed_at)) < 30.0:
        return None
    try:
        from fullmap_p9 import P9Coordinator
        p9 = P9Coordinator(
            pickup_radius_px=float(CONFIG.get("fullmap_loot_radius_px", 40.0)),
            drop_ttl_s=float(CONFIG.get("fullmap_loot_ttl_s", 6.0)),
            max_loot_attempts=int(CONFIG.get("fullmap_loot_max_attempts", 2)),
            attack_priority_px=float(CONFIG.get("fullmap_loot_attack_priority_px", 90.0)),
            log=_fullmap_log,
        )
        state["fullmap_p9"] = p9
        state.pop("fullmap_p9_failed_at", None)
        return p9
    except Exception as exc:
        state["fullmap_p9_failed_at"] = time.monotonic()
        if not state.get("fullmap_p9_err_logged"):
            state["fullmap_p9_err_logged"] = True
            log(f"[全图] P9Coordinator 初始化失败（30s 后重试）：{type(exc).__name__}: {exc}")
        return None


def _dl_drop_list(settings):
    """读出下跳点列表（小地图局部坐标，上层→下层用）。"""
    raw = None
    if isinstance(settings, dict):
        raw = settings.get("drop_points")
    if raw is None:
        raw = CONFIG.get("dual_layer_drop_points")
    out = []
    for p in raw or []:
        try:
            if isinstance(p, dict):
                rx = p.get("x")
                ry = p.get("y")
                if rx is None or ry is None:
                    continue
                fx, fy = float(rx), float(ry)
            else:
                fx, fy = float(p[0]), float(p[1])
        except (TypeError, ValueError, IndexError):
            continue
        if not (math.isfinite(fx) and math.isfinite(fy)):
            continue
        out.append({"x": fx, "y": fy})
    return out


def _drop_nowhere_shift(state, ropes, safe_zones, me_cx, me_cy, layer, now) -> bool:
    """未配置下跳点时：若人正站在绳子上，先横移离绳，本次不下跳。

    在绳上「原地 下+跳」只会滑到绳中段（小于绳底），随后被判“仍在绳上”
    再爬上顶层，形成上下死循环（实机约 4s 一轮）。这里改成先朝同层安全区
    中心一侧退开绳子再跳；横移多次仍离不开（被墙/边界挡住）才回退旧的
    原地跳，避免引入新的死锁。

    返回 True 表示已接管本次动作（调用方应直接 return）。
    """
    if not bool(CONFIG.get("dual_layer_drop_nowhere_off_rope", True)):
        return False
    x_tol = float(CONFIG.get("dual_layer_drop_nowhere_rope_x_tol_px", 8.0))
    y_pad = float(CONFIG.get("dual_layer_drop_nowhere_rope_y_pad_px", 3.0))
    near_rope = None
    near_dx = None
    for rope in ropes or []:
        m = _dl_rope_metrics(rope)
        if m is None:
            continue
        dx = abs(float(m["x"]) - me_cx)
        if dx > x_tol:
            continue
        if not (float(m["top"]) - y_pad <= me_cy <= float(m["bot"]) + y_pad):
            continue
        if near_dx is None or dx < near_dx:
            near_dx, near_rope = dx, m
    if near_rope is None:
        return False
    n = int(state.get("dl_drop_nowhere_n") or 0)
    n_max = max(1, int(CONFIG.get("dual_layer_drop_nowhere_shift_max", 2)))
    if n >= n_max:
        return False          # 多次横移仍离不开绳子 → 回退旧的原地跳
    # 朝同层安全区中心一侧退（贴着绳子往平台里走）；取不到就随机
    shift_dir = None
    if safe_zones:
        try:
            zmin, zmax = _safe_zone_x_range(safe_zones, me_cy)
            if zmin is not None and zmax is not None:
                zone_cx = 0.5 * (float(zmin) + float(zmax))
                shift_dir = "left" if zone_cx <= me_cx else "right"
        except (AttributeError, TypeError, ValueError):
            shift_dir = None
    if shift_dir not in ("left", "right"):
        shift_dir = random.choice(("left", "right"))
    shift_s = (_rand_s(CONFIG.get("dual_layer_drop_shift_s", (0.6, 1.0)))
               if CONFIG.get("human_enabled", False) else 0.8)
    state["dl_drop_nowhere_n"] = n + 1
    state["dl_drop_from_layer"] = layer
    state["dl_prepare_first_y"] = me_cy
    state["dl_prepare_jumps"] = 0
    state["dl_prepare_down_at"] = None
    state["dl_active_rope"] = None
    state["dl_drop_no_rope"] = True
    state["dl_drop_shift_dir"] = shift_dir
    state["dl_drop_shift_until"] = now + shift_s
    state["dl_switch_from_y"] = me_cy
    state["dl_drop_used"] = None
    state["dl_drop_chain"] = 0
    # 借用 DROP_DOWN 的横移分支执行这次离绳（不需要新增状态机）
    state["dl_phase"] = "DROP_DOWN"
    log(f"[双层挂机] 未配置下跳点且脚下有绳子 X={float(near_rope['x']):.1f}，"
        f"先向{shift_dir}横移 {shift_s:.1f}s 离开绳子再下跳"
        f"（第 {n + 1}/{n_max} 次）")
    return True
