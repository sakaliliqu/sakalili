# -*- coding: utf-8 -*-
"""demo_follow_me 語意模組：鎖敵、攻擊判定、技能施放與 Buff 管理。"""



def _dl_clear_transient(state) -> None:
    """回 IDLE / 中断时清理瞬态切层标记，防止跨轮残留。"""
    for _k, _v in (
        ("dl_climb_latched", False),
        ("dl_on_rope", False),
        ("dl_drop_no_rope", False),
        ("dl_active_rope", None),
        ("dl_tp_target", None),
        ("dl_drop_target", None),
        ("dl_drop_shift_until", None),
        ("dl_drop_shift_dir", None),
        ("dl_climb_saw_mid", False),
        ("dl_align_mid_clear", 0),
        ("dl_align_mid_seq", None),
        ("dl_mid_off_since", None),
        ("dl_top_reach_since", None),
    ):
        state[_k] = _v


def _dl_prepare_rope_grab(state, rope_x, top_y, bot_y) -> None:
    """同一根绳子保留失败退避计数；换了另一根绳子再清零。"""
    rkey = (
        (round(float(rope_x), 1), round(float(top_y), 1), round(float(bot_y), 1))
        if (rope_x is not None and top_y is not None and bot_y is not None)
        else None
    )
    if rkey is None or state.get("dl_grab_rope_key") != rkey:
        state["dl_grab_rope_key"] = rkey
        state["dl_grab_cycle"] = 0
        state["dl_grab_backoff_count"] = 0
        state["dl_grab_backoff_until"] = 0.0


def _dual_layer_tick(state, snap, mm, settings, mode: str = "dual_layer") -> None:
    """双层/多层挂机主循环。

    状态机 phase:
      - "IDLE": 待机/寻怪；无怪超时后按下层/上层决定换层方式
      - "MOVE_TO_TP": 下层无怪，走向最近的瞬移点
      - "TP_UP": 在瞬移点按「上 + 瞬移键」，等层判定变成上层
      - "APPROACH": 下层无怪，走向最近的绳子 X
      - "JUMP_SWITCH_DOWN": 在绳子下方，方向键+跳跃抓绳并往上爬
      - "DROP_DOWN": 在上层，原地按住 下+跳跃 下到下层（不再爬绳）
      - "ALIGN": 切换后对齐，等 Y 稳定后回 IDLE

    所有阶段都有超时兜底 + 卡住检测，防止在游戏异常时卡死。
    """
    # === 基础守卫 ===
    if state.get("jc_suppress"):
        _dl_release_dirs(state)
        _z_release(state, "jc 抑制")
        return

    if mm is None or mm.me is None:
        _dl_release_dirs(state)
        _release_inputs(state, "双层挂机：小地图丢失")
        _dl_clear_transient(state)
        state["dl_phase"] = "IDLE"
        _sleep_cancellable(state, CONFIG["platform_missing_wait"])
        return

    # === 读取多根绳子 / 瞬移点 / 安全区 ===
    ropes = _dl_rope_list(settings)
    tps = _dl_tp_list(settings)
    drops = _dl_drop_list(settings)
    safe_zones = settings.get("safe_zones") or CONFIG.get("dual_layer_safe_zones")
    if not ropes and not tps and not drops:
        # 既没有绳子也没有瞬移点：没有任何换层手段，退回平台巡逻
        _dl_release_dirs(state)
        _dl_clear_transient(state)
        state["dl_phase"] = "IDLE"
        _platform_patrol_tick(state, snap, mm, settings)
        return

    # 安全区检查已在主循环全局门控里做了，这里不需要重复
    me = mm.me
    try:
        me_cx, me_cy = float(me["cx"]), float(me["cy"])
        me_h = float(me.get("h") or 6.0)
    except (KeyError, TypeError, ValueError):
        _dl_release_dirs(state)
        _release_inputs(state, "双层挂机：小地图角色坐标无效")
        return
    if not (math.isfinite(me_cx) and math.isfinite(me_cy) and math.isfinite(me_h)):
        _dl_release_dirs(state)
        _release_inputs(state, "双层挂机：小地图角色坐标非有限值")
        return
    now = time.monotonic()

    # 每帧刷新 realme 先验锚点：爬绳/切层期间这条路径原本不调用先验，
    # 锚点会停留在最后一次攻击判定时的位置；爬完回到平台时锚点早已过时，
    # 表现为"YOLO 明明认到了，脚本过一会才认到主角色"。
    # 这里只让它更新锚点，返回值不驱动任何动作。
    try:
        # 爬绳/切层期间也要读模型姿态，否则到顶判定用的姿态会停在爬绳前的旧值。
        _update_realme_facing_model(state, snap)
        _realme_prior_filter(
            state, snap,
            _outer_class_dets(snap, REALME,
                              CONFIG.get("realme_attack_min_conf", 0.30)),
            mm)
    except Exception:
        pass

    # 当前绳子：切层阶段用进入时锁定的那根；待机时取水平最近的一根
    _rope_info = None                      # (metrics, region, |dx|)
    _xtol = max(float(CONFIG.get("dual_layer_rope_arrive_px", 6.0)), 6.0)
    for r in ropes:
        m = _dl_rope_metrics(r)
        if m is None:
            continue
        reg = _dl_rope_region(me_cx, me_cy, me_h, m["x"], m["top"],
                              m["bot"], _xtol)
        d = abs(me_cx - m["x"])
        if _rope_info is None or d < _rope_info[2]:
            _rope_info = (m, reg, d)
    # 物理最近绳独立保留：切层阶段 _rope_info 会被目标绳覆盖，但"角色是否
    # 正挂在绳上"必须看真实最近绳，否则挂在 A 绳、目标是 B 绳时会误判在平台。
    _physical_rope_info = _rope_info
    _active_m = state.get("dl_active_rope")
    if isinstance(_active_m, dict) and _active_m.get("x") is not None:
        _rope_info = (_active_m,
                      _dl_rope_region(me_cx, me_cy, me_h, _active_m["x"],
                                      _active_m["top"], _active_m["bot"], _xtol),
                      0.0)
    _rope_region_now = (_physical_rope_info[1] if _physical_rope_info
                        else "below")

    # === 诊断：小地图实际帧率（每 10s 一次；直接 log，不受 log_verbose 控制） ===
    _mm_seq_now = getattr(mm, "seq", None)
    _mm_fps = float(state.get("dl_mm_fps") or 0.0)
    if _mm_seq_now is not None and _mm_seq_now != state.get("dl_dbg_mm_seq"):
        state["dl_dbg_mm_seq"] = _mm_seq_now
        state["dl_dbg_mm_frames"] = int(state.get("dl_dbg_mm_frames") or 0) + 1
        # 实时帧率估计（EMA）：起跳的延迟补偿与对齐窗口按它自适应。
        # 11FPS 时一帧 90ms，补偿必须多算"一帧采样延迟"，否则永远慢一帧。
        _seq_at = state.get("dl_mm_seq_at")
        if _seq_at is not None:
            _dt = now - float(_seq_at)
            if 0.02 <= _dt <= 1.0:
                _fps_now = 1.0 / _dt
                _mm_fps = (0.8 * _mm_fps + 0.2 * _fps_now) if _mm_fps > 0 else _fps_now
                state["dl_mm_fps"] = _mm_fps
        state["dl_mm_seq_at"] = now
        _mm_t0 = state.get("dl_dbg_mm_t0")
        if _mm_t0 is None:
            state["dl_dbg_mm_t0"] = now
        elif now - _mm_t0 >= 10.0:
            _fps10 = state["dl_dbg_mm_frames"] / max(0.001, now - _mm_t0)
            _diag(f"[双层挂机][诊断] 小地图实际 {_fps10:.1f} FPS"
                  f"（{state['dl_dbg_mm_frames']} 帧 / {now - _mm_t0:.1f}s）")
            state["dl_dbg_mm_t0"] = now
            state["dl_dbg_mm_frames"] = 0

    # 帧间隔：起跳延迟补偿/对齐窗口按它自适应；帧率还没估出来时按 0 处理。
    _mm_frame_dt = (1.0 / _mm_fps) if _mm_fps >= 3.0 else 0.0
    _mm_frame_dt = min(0.35, _mm_frame_dt)

    # === 诊断：起跳后 1s 内逐帧打印 Y，判断是"跳不上去"还是"抓住了又掉" ===
    _dbg_until = state.get("dl_dbg_jump_until")
    if _dbg_until is not None:
        if now > _dbg_until:
            state["dl_dbg_jump_until"] = None
        else:
            # 逐帧打印太吵：同一轮里按间隔节流，只留少量采样点
            _diag_gap = float(CONFIG.get("dual_layer_jump_diag_interval_s", 0.3))
            if now - float(state.get("dl_dbg_jump_log_at") or 0.0) >= _diag_gap:
                state["dl_dbg_jump_log_at"] = now
                _jfy = state.get("dl_dbg_jump_y0")
                _rise_px = (float(_jfy) - me_cy) if _jfy is not None else 0.0
                _rm = _rope_info[0] if _rope_info else None
                _diag(f"[双层挂机][诊断] 跳后帧"
                      f" t={now - float(state.get('dl_dbg_jump_t0') or now):.2f}s"
                      f" me=({me_cx:.1f},{me_cy:.1f}) rise={_rise_px:+.1f}px"
                      f" rope_top={(_rm['top'] if _rm else -1):.1f}"
                      f" rope_bot={(_rm['bot'] if _rm else -1):.1f}"
                      f" latched={1 if state.get('dl_climb_latched') else 0}"
                      f" phase={state.get('dl_phase')}")
    # 当前层：优先按安全区 Y 判定（用户口径），没有安全区时退回绳子几何；
    # 连续 N 个新小地图帧一致才真正切换，避免边界处来回跳。
    layer_raw = _dl_layer(me_cy, safe_zones, ropes)
    if layer_raw is None and ropes:
        layer_raw = ("upper" if _rope_region_now == "above"
                     else "lower" if _rope_region_now == "below" else None)
    if layer_raw is None and tps and _rope_region_now != "climbing":
        # 没有安全区也没有绳子：瞬移点默认在下层，用最近点的 Y 反推当前层
        near_tp = min(tps, key=lambda p: abs(float(p.get("x", 0.0)) - me_cx))
        layer_raw = ("upper"
                     if me_cy < float(near_tp.get("y", me_cy)) - 15.0
                     else "lower")
    if not safe_zones and not state.get("dl_warned_no_zone"):
        state["dl_warned_no_zone"] = True
        log("[双层挂机] 未配置安全区：判层只能靠绳子/瞬移点推断，"
            "建议上层和下层各画一个安全区")
    layer = _dl_update_layer(state, layer_raw, mm) if layer_raw else None

    # === 多层挂机：层级表 + 当前层号（0.5s 滞回，避免边界抖动） ===
    ml_levels = []
    ml_level = None
    if mode == "multi_layer":
        ml_levels = _ml_levels(settings, drops, ropes, tps)
        if ml_levels and not state.get("ml_levels_logged"):
            state["ml_levels_logged"] = True
            _desc = "，".join(
                f"第{lv['id']}层[{lv['y_min']:.0f}~{lv['y_max']:.0f}]"
                for lv in ml_levels)
            log(f"[多层挂机] 层级表：{_desc}")
        if ml_levels:
            _lvl_raw = _ml_level_of(me_cy, ml_levels)
            if _lvl_raw is not None:
                if _lvl_raw == state.get("ml_level"):
                    state["ml_level_pending"] = None
                    state["ml_level_since"] = None
                elif state.get("ml_level_pending") == _lvl_raw:
                    if now - float(state.get("ml_level_since") or now) >= 0.5:
                        _old_lvl = state.get("ml_level")
                        state["ml_level"] = _lvl_raw
                        state["ml_level_pending"] = None
                        state["ml_level_since"] = None
                        if _old_lvl is not None:
                            log(f"[多层挂机] 层号变化：{_old_lvl} → {_lvl_raw}"
                                f"（me_cy={me_cy:.1f}）")
                else:
                    state["ml_level_pending"] = _lvl_raw
                    state["ml_level_since"] = now
            ml_level = state.get("ml_level")

    # IDLE 寻怪；切层阶段若攻击范围内出现新怪，会被 _dl_interrupt_for_fight 打断回 IDLE，
    # 避免“旁边刷怪了还在走向瞬移点/绳子”的机器人行为。
    if mode == "multi_layer":
        idle_wait_s = float(CONFIG.get(
            "multi_layer_switch_wait_s",
            CONFIG.get("dual_layer_idle_wait_s", 5.0)))
    else:
        idle_wait_s = float(CONFIG.get("dual_layer_idle_wait_s", 5.0))
    phase = state.get("dl_phase") or "IDLE"
    # 爬绳与到顶对齐期间，realme 可能因爬绳姿态持续低检出；未检出计时不能
    # 跨阶段累积，否则一回到 IDLE 就会立即触发强制换层、再次打断下绳。
    if phase in ("JUMP_SWITCH_DOWN", "ALIGN") or state.get("dl_climb_latched"):
        state["dl_rm_missing_since"] = None
    patrol_delta, patrol_meta = None, {}
    rm_missing_switch = False
    _phys_hanging = False
    if phase == "IDLE":
        patrol_delta, patrol_meta = _patrol_target(snap, state, mm, settings)
        # 寻怪矩形内没目标时，再看一眼同层更远的怪：有就继续追，
        # 不要直接走向瞬移点/绳子（否则看起来像“瞬移点是边界”）。
        if (patrol_delta is None
                and CONFIG.get("dual_layer_chase_out_of_rect", True)):
            far = _dl_far_same_layer_target(snap, state, patrol_meta)
            if far is not None:
                patrol_delta, patrol_meta = far
                _diag("[双层挂机] 寻怪矩形外有同层目标，继续追")

        # 与平台巡逻共用扫描线站位：边缘怪刚进攻击圈时仍先向最大覆盖点居中。
        # 仅 IDLE 的平台追怪进入这里；爬绳/换层与安全区门控保持原优先级。
        patrol_delta = _combat_screen_group_delta(state, patrol_delta, patrol_meta)

        # === realme 长时间未检出（真值）→ 计时，超过阈值强制换层 ===
        # 只认真值：记忆/兜底位置不算检出，否则会一直用旧位置空打，永远不换层。
        # 另外必须“有新识别帧”才累计：推理卡住（例如 0 FPS）时没有新帧，
        # 只是没数据而不是没检出，不能据此强制换层。
        # 爬绳/挂绳时姿态检出率天然偏低，不能把 realme 未检出当成换层依据。
        # 物理挂绳由后续分支继续爬到顶；这里只清计时，禁止强制换层。
        _phys_hanging = bool(
            _physical_rope_info is not None
            and _physical_rope_info[1] == "climbing"
            and abs(me_cx - float(_physical_rope_info[0]["x"]))
            <= float(CONFIG.get("dual_layer_climb_x_tol_px", 3.0)))
        _climb_busy = bool(state.get("dl_climb_latched")) or _phys_hanging
        rm_switch_s = _jit_s(state, "rm_switch",
                             CONFIG.get("dual_layer_realme_missing_switch_s", 10.0),
                             10.0, seed=state.get("dl_rm_missing_since"))
        # 累计丢帧兜底：判定区里有怪时真值会反复“丢一下、回一下”，
        # 连续 6~10s 的阈值永远凑不满。这里在滑动窗口内累计丢失时长。
        _acc_win = max(1.0, float(CONFIG.get("dual_layer_realme_missing_window_s", 30.0)))
        _acc_need = max(0.5, float(CONFIG.get("dual_layer_realme_missing_accum_s", 8.0)))
        _tick_prev = state.get("dl_rm_acc_tick")
        _tick_dt = min(0.5, max(0.0, now - float(_tick_prev))) if _tick_prev is not None else 0.0
        state["dl_rm_acc_tick"] = now
        _win0 = state.get("dl_rm_acc_window")
        if _win0 is None or now - float(_win0) >= _acc_win:
            state["dl_rm_acc_window"] = now
            state["dl_rm_acc"] = 0.0
        if patrol_meta.get("truth") or _climb_busy:
            state["dl_rm_missing_since"] = None
        else:
            # 不再因为“小地图没有新帧”而无限暂停未检出计时：识别链路停更时
            # 同样会饿死主角。实测 20:07 外层 realme 连续丢失 38s、小地图 seq
            # 也不更新，两套计时同时被冻结，角色站着不动直到看门狗报 60s 没攻击。
            # 这里只按真实时间累计，连续丢满阈值就强制换层。
            if state.get("dl_rm_missing_since") is None:
                state["dl_rm_missing_since"] = now
            state["dl_rm_acc"] = float(state.get("dl_rm_acc") or 0.0) + _tick_dt
        _rm_since = state.get("dl_rm_missing_since")
        rm_missing_dur = (now - float(_rm_since)) if _rm_since is not None else 0.0
        rm_missing_acc = float(state.get("dl_rm_acc") or 0.0)
        rm_missing_switch = (rm_missing_dur >= rm_switch_s
                             or rm_missing_acc >= _acc_need)

    if (phase == "IDLE" and patrol_delta is not None
            and not state.get("jc_suppress") and not rm_missing_switch):
        # 注意：无怪计时不能在这里无条件清零。改成“边框相交”后，寻怪矩形里
        # 总有怪（很多是够不着/在另一层/被边界挡住），每帧都清零会让 5 秒
        # 切层计时永远攒不满 → 不换层。现在只在“真的在打/真的能走过去”时清零。
        # 如果角色真的挂在绳子上 → 有怪也先爬绳子（与 _phys_hanging 口径对齐，避免贴绳 4-6px 跳过平台战斗）
        if _phys_hanging:
            pass  # 不 return，继续往下走绳子解析代码
        else:
            # 角色已在平台上：远则走过去，近则原地打
            rope_x = _rope_info[0]["x"] if _rope_info else None

            dx, dy, dist = (float(patrol_delta[0]), float(patrol_delta[1]),
                            float(patrol_delta[2]))
            # dx = realme.x - monster.x（和 _patrol_target 返回一致）
            # dx > 0 → 怪物在左 → 走 left；dx < 0 → 怪物在右 → 走 right
            walk_dir = "left" if dx > 0 else ("right" if dx < 0 else None)
            blocked = False
            pull_frozen = False
            block_reason = ""

            # === 安全区边界门控 ===
            # 核心逻辑：算 me_cx 到安全区边缘还有多少小地图像素余量
            # 如果走方向的余量 < 20px（足够走过去打怪+退回）→ 不让走
            if walk_dir is not None and safe_zones:
                # --- 拉回冷却：刚被全局门控从某一侧拉回 → 1 秒内只冻结“朝那一侧走”，
                # 防止边缘拉锯；反方向（往区内/另一侧）有怪照常追。 ---
                pull_until = state.get("safety_pull_until", 0.0)
                if now < pull_until and walk_dir == state.get("safety_pull_block_dir"):
                    blocked = True
                    pull_frozen = True
                    remaining = pull_until - now
                    block_reason = f"刚被安全区拉回，冻结往{walk_dir} {remaining:.1f}s"
                else:
                    # 按当前所在层的 Y 取该层安全区的 X 范围（两层边界不同，
                    # 不能简单取并集，否则下层会按上层的更宽边界多走一段）。
                    min_left, max_right = _safe_zone_x_range(safe_zones, me_cy)
                    if min_left is None or max_right is None:
                        min_left, max_right = float("-inf"), float("inf")

                    # me_cx 在本层安全区内吗
                    in_zone = min_left <= me_cx <= max_right
                    if not in_zone:
                        blocked = True
                        block_reason = f"黄菱形已在安全区外 (me_cx={me_cx:.1f}, zone=[{min_left:.0f}-{max_right:.0f}])"
                    else:
                        # 算走方向的余量
                        # 走方向的边界余量：原来固定 20px 太宽——绳子在 x≈45，
                        # 离最左边界 31 只有 14px，导致角色一到绳子就拒绝往左追怪。
                        # 现在改成 5px（可配），只挡“走到边界上”的情况，
                        # 真正的越界由全局安全区门控 + 4px 提前回走兜底。
                        min_margin_px = float(CONFIG.get("dual_layer_patrol_edge_margin_px", 0.0))
                        if walk_dir == "left":
                            margin_left = me_cx - min_left
                            if margin_left < min_margin_px:
                                blocked = True
                                block_reason = f"左边界余量不足 ({margin_left:.1f}px < {min_margin_px}px)"
                        else:  # right
                            margin_right = max_right - me_cx
                            if margin_right < min_margin_px:
                                blocked = True
                                block_reason = f"右边界余量不足 ({margin_right:.1f}px < {min_margin_px}px)"
            # 没画安全区时不做任何左右边界限制：没有可信的平台边界，
            # 用绳子 X 造虚拟墙会把角色困在绳子附近，出现“有怪不打”。
            # 越界风险交给“追击 3s 无位移 → 拉黑换层”和掉层判定兜底。

            if blocked:
                has, why, mbox, rbox, _detail = _attack_probe(snap, state, mm, False)
                _dl_release_dirs(state)
                _release_dir(state, f"双层挂机：{block_reason}")
                state["dl_phase"] = "IDLE"
                if has:
                    state["dl_no_monster_since"] = None   # 真的在打 → 清零
                    _attack_cycle(state, why, snap, mbox, rbox)
                    return
                _z_release(state, "双层挂机：目标不在攻击范围")
                if pull_frozen:
                    # 安全区拉回后的短暂冻结只是等待，不应把目标拉黑。
                    return
                # 不可达且打不到的目标不能阻断无怪计时：短暂拉黑并落到 IDLE，
                # 让其他候选或正常的无怪切层逻辑接管。
                lock = state.get("patrol_lock") or {}
                skip_box = patrol_meta.get("box") or lock.get("box")
                skip_s = max(3.0, idle_wait_s + 1.0)
                if skip_box is not None:
                    _patrol_skip_add(state, skip_box, skip_s)
                _patrol_clear_lock(state, f"双层挂机：目标不可达（{block_reason}）")
                _diag(f"[双层挂机] 目标不可达且不在攻击范围，暂停追赶 {skip_s:.1f}s：{block_reason}")
                patrol_delta = None
            else:
                # 怪物在可走范围内 → 先试「方向键+瞬移键」接近，再普通走位
                # 目标在 realme 上方且黄点 X 卡住不动 → 朝目标方向 + 跳跃尝试上平台
                if _upjump_try(state, snap, mm, settings):
                    state["dl_no_monster_since"] = None
                    state["dl_chase_cx"] = None
                    state["dl_chase_at"] = None
                    _dl_release_dirs(state)
                    return
                _dx_abs = abs(float(patrol_delta[0] or 0.0))
                _enter_px = max(1.0, float(CONFIG.get(
                    "platform_hold_enter_px", 3.0)))
                _probe_hit = bool((state.get("probe") or (False,))[0])
                # 目标在正上/正下方（dx≈0）且打不到时，“接近”无法产生任何动作，
                # 不能算“在追”，否则会一直清零无怪计时 → 原地冻结、永不换层。
                _actable = (_dx_abs >= _enter_px or _probe_hit)
                # 追击无进展：3s 内 me_cx 变化 <1px → 目标实际不可达
                # 原地打怪（_probe_hit 或 z_held）时不推进追击卡住计时，避免站桩打怪被误拉黑
                _chase_stall = False
                if _actable:
                    if _probe_hit or state.get("z_held"):
                        state["dl_chase_cx"] = me_cx
                        state["dl_chase_at"] = now
                    else:
                        _last_cx = state.get("dl_chase_cx")
                        if (_last_cx is None
                                or abs(me_cx - float(_last_cx)) >= 1.0):
                            state["dl_chase_cx"] = me_cx
                            state["dl_chase_at"] = now
                        elif now - float(state.get("dl_chase_at") or now) >= 3.0:
                            _chase_stall = True
                            _skip_box = (patrol_meta.get("box")
                                         or (state.get("patrol_lock") or {}).get("box"))
                            if _skip_box is not None:
                                _patrol_skip_add(state, _skip_box, 3.0)
                            _patrol_clear_lock(state, "双层挂机：追击 3s 无位移")
                            log("[双层挂机] 追击 3s 角色没有移动（dx≈0 或受阻），"
                                "拉黑该目标 3s，准备换层")
                if _chase_stall or not _actable:
                    # 目标不可行动：不清零无怪计时、也不 return，
                    # 交给后面的“无怪计时 → 切层”逻辑，避免原地冻结。
                    state["dl_chase_cx"] = None
                    state["dl_chase_at"] = None
                    _dl_release_dirs(state)
                    _z_release(state, "双层挂机：目标不可行动")
                    patrol_delta = None
                else:
                    state["dl_no_monster_since"] = None   # 真的在追 → 清零
                    state["dl_idle_wait_eff"] = None
                    state["dl_hesitate_until"] = None
                    if CONFIG.get("dual_layer_chase_teleport", True):
                        # 先强制重算本帧攻击判定（probe_key 置空），再交给瞬移判定：
                        # _patrol_teleport_tick 会据此保证“攻击范围内已有怪就不瞬移”，
                        # 避免为了追远处目标把身边能打的怪丢下。
                        state["probe_key"] = None
                        try:
                            _attack_probe(snap, state, mm, False)
                        except Exception:
                            pass
                        dx_tp = float(patrol_delta[0] or 0.0)
                        if (_dl_tp_margin_ok(safe_zones, me_cx, me_cy, dx_tp)
                                and _patrol_teleport_tick(
                                    state, patrol_delta, getattr(mm, "seq", None),
                                    patrol_meta.get("box"), settings,
                                    ignore_probe_hit=bool(state.get("patrol_group_move")))):
                            _dl_release_dirs(state)
                            return
                    _dl_release_dirs(state)
                    state["dl_phase"] = "IDLE"
                    _platform_tick(state, snap, mm, settings, patrol_delta=patrol_delta)
                    return

    # === 无怪：进入双层挂机状态机 ===
    _release_dir(state, "双层挂机接管方向键")
    if phase != "ALIGN":
        _z_release(state, "双层挂机：无怪")

    # 当前绳子端点属性（切层阶段用；没有绳子时为 None）
    if _rope_info is not None:
        _m = _rope_info[0]
        rope_x = _m["x"]
        top_y = _m["top"]
        bot_y = _m["bot"]
        mid_y = (top_y + bot_y) / 2.0
    else:
        rope_x = top_y = bot_y = mid_y = None
    # 原地 下+跳 换层时不做绳子几何对齐（可能落在绳子 X 之外）
    if state.get("dl_drop_no_rope"):
        rope_x = top_y = bot_y = mid_y = None

    # 黄菱形高度：用边缘而非中心点判定爬绳到达
    me_box = getattr(mm, "me", None) or {}
    me_h = float(me_box.get("h") or 6.0)     # 默认 6px（实际 3~10px）
    me_bottom = me_cy + me_h / 2.0           # 菱形下边缘 Y
    me_top    = me_cy - me_h / 2.0           # 菱形上边缘 Y
    arrive_px = float(CONFIG.get("dual_layer_rope_arrive_px", 6.0))
    y_tol = float(CONFIG.get("dual_layer_rope_y_tolerance", 4.0))

    # 在绳子上判定：菱形边缘和绳子端点有重叠
    rope_region = _rope_info[1] if _rope_info else "below"
    # 已挂在绳子上（含爬绳锁存）时，本帧任何跳跃都必须禁止：在绳子上按跳=主动下绳。
    # 例外：下跳阶段（DROP_DOWN / MOVE_TO_DROP）且并未真正锁存时，落点贴着绳子
    # 会被几何判定成 climbing；若仍禁跳，下+跳永远发不出去，角色原地卡到超时。
    _in_drop_phase = state.get("dl_phase") in ("DROP_DOWN", "MOVE_TO_DROP")
    # “在绳上”必须 X 也贴近绳子：只看 Y 会把站在绳旁/平台的角色也算成已抓住，
    # 于是只按 up、不纠偏，Y 永远不动，最后被停滞逻辑判失败。
    _climb_x_tol = float(CONFIG.get("dual_layer_climb_x_tol_px", 3.0))
    _climb_x_ok = (rope_x is not None
                   and abs(me_cx - float(rope_x)) <= _climb_x_tol)
    state["dl_on_rope"] = bool(
        state.get("dl_climb_latched")
        or (rope_region == "climbing" and _climb_x_ok and not _in_drop_phase))
    on_rope = bool(
        _rope_info is not None and rope_x is not None
        and rope_region == "climbing"
        and _climb_x_ok
        and abs(me_cx - rope_x) <= arrive_px)

    phase = state.get("dl_phase") or "IDLE"
    if phase != "ALIGN":
        state.pop("dl_align_samples", None)

    # 超时 / 卡住 参数
    jump_timeout_s = _jit_s(state, "jump_timeout",
                            CONFIG.get("dual_layer_jump_timeout_s", 25.0), 25.0)
    stuck_y_window_s = float(CONFIG.get("dual_layer_stuck_y_window_s", 1.5))
    stuck_y_min_px = float(CONFIG.get("dual_layer_stuck_y_min_px", 2.0))
    align_timeout_s = float(CONFIG.get("dual_layer_align_timeout_s", 10.0))
    if CONFIG.get("human_enabled", False):
        align_timeout_s *= random.uniform(0.9, 1.1)
    stable_y_tol = float(CONFIG.get("dual_layer_y_stable_tol_px", 2.5))

    # IDLE 阶段：先处理"角色在绳子上"的情况 → 必须先爬到平台，再打怪
    if phase == "IDLE":
        _dl_release_dirs(state)

        # 如果角色在绳子上（climbing：中心在绳子 Y 范围内 + X 对齐绳子），
        # 不管有没有怪都先爬到平台站稳，防止角色卡在绳子上一直打怪。
        # 上层→下层已改成原地「下+跳」，所以卡在绳上统一先往上爬到上层。
        # 例外：当前高度正好是某个下跳点所在层，说明是站在平台上（绳子
        # 几何把平台也算进 Y 范围），此时应该继续下跳而不是往上爬。
        at_drop_level = False
        if drops:
            _cpy = float(CONFIG.get("dual_layer_drop_chain_py", 12.0))
            _cpx = float(CONFIG.get("dual_layer_drop_stand_px", 20.0))
            for _dp in drops:
                try:
                    # 必须 X、Y 都贴近才算“站在下跳点”：
                    # 只比 Y 会把挂在绳子上、恰好同高的角色误判成站在平台，
                    # 从而不走爬绳分支、转去下跳（从绳上跳下去）。
                    if (abs(me_cy - float(_dp["y"])) > _cpy
                            or abs(me_cx - float(_dp["x"])) > _cpx):
                        continue
                    # 绳顶 Y 与下跳点高度常常只差几像素，20px 的 X 容差会把
                    # “正挂在绳上”也算成站在下跳点平台。实测 10:26 角色爬到
                    # 绳顶 (57.7, 32.5)，命中下跳点 (67.2, 33.0)，于是跳过爬绳
                    # 分支、又不肯下跳，零按键静止到看门狗杀脚本。
                    # 贴绳（X 对齐且 Y 在绳段内）一律按挂绳优先，先爬完当前绳。
                    _hang_geo = (
                        rope_x is not None and top_y is not None
                        and bot_y is not None
                        and abs(me_cx - float(rope_x)) <= _climb_x_tol
                        and (float(top_y) - y_tol) <= me_cy <= (float(bot_y) + y_tol))
                    if _hang_geo:
                        continue
                    at_drop_level = True
                    break
                except (TypeError, ValueError, KeyError):
                    continue
        # “在绳上”必须 X 也对齐（_climb_x_ok，X差<=climb_x_tol_px）：
        # 只看 rope_region(Y范围) 会把离绳 7~11px、被起跳推偏的角色也算成在绳上，
        # 于是 15s 超时回 IDLE 的同一帧又被拉回 JUMP_SWITCH_DOWN，死循环按住 up
        # 把角色推出当前地图（实测 realme 检出掉到 0%、小地图黄菱形丢失）。
        # 挂绳判断必须基于物理最近绳，而不是当前目标绳。若目标已切到 B 绳、
        # 角色实际还挂在 A 绳，先把 _rope_info 切回 A 并爬完它；否则会用 B 的
        # 水平误差起跳/走位，而挂绳时左右键无效，最终原地卡死。
        _hang_m = None
        if (_physical_rope_info is not None
                and _physical_rope_info[1] == "climbing"):
            _candidate_m = _physical_rope_info[0]
            if abs(me_cx - float(_candidate_m["x"])) <= _climb_x_tol:
                _hang_m = _candidate_m
        if _hang_m is not None and not at_drop_level:
            _old_active = state.get("dl_active_rope")
            if (isinstance(_old_active, dict)
                    and _old_active.get("x") is not None
                    and abs(float(_old_active["x"]) - float(_hang_m["x"])) > 0.5):
                log(f"[双层挂机] 实际挂在非目标绳 X={float(_hang_m['x']):.1f}，"
                    "先爬当前绳到顶下绳，再重新选入口")
            _rope_info = _physical_rope_info
            rope_x = _hang_m["x"]
            top_y = _hang_m["top"]
            bot_y = _hang_m["bot"]
            mid_y = (top_y + bot_y) / 2.0
            rope_region = "climbing"
            state["dl_rm_missing_since"] = None
            # 黑名单只阻止重新选择该入口；角色已经物理挂绳时，左右键通常无效，
            # 不能靠横移离绳。继续爬当前绳到顶再下绳，且保留停滞重发计数，
            # 避免每次回 IDLE 都重置次数后无限爬一根失效绳。
            _rb = state.get("dl_rope_blocked") or {}
            _rb_key = None
            if rope_x is not None and top_y is not None and bot_y is not None:
                _rb_key = (round(float(rope_x), 1), round(float(top_y), 1),
                           round(float(bot_y), 1))
            if _rb_key is not None and now < float(_rb.get(_rb_key) or 0.0):
                if now - float(state.get("dl_blocked_hang_log_at") or 0.0) >= 3.0:
                    state["dl_blocked_hang_log_at"] = now
                    log(f"[双层挂机] 当前仍挂在冷却绳 X={float(rope_x):.1f}，"
                        "横移无法离绳，先爬当前绳到顶下绳")
            _patrol_clear_lock(state, "双层挂机：绳上先完成切层")
            state["dl_drop_no_rope"] = False
            state["dl_dismount_done"] = False
            state["dl_active_rope"] = {
                "x": rope_x, "top": top_y, "bot": bot_y}
            _dl_release_dirs(state)
            if state.get("dl_phase") != "JUMP_SWITCH_DOWN":
                log("[双层挂机] IDLE 但在绳子上，先往上爬到上层平台再打怪")
            state["dl_phase"] = "JUMP_SWITCH_DOWN"
            state["dl_stuck_first_y"] = None
            state["dl_stuck_first_at"] = None
            state["dl_jump_cooldown_until"] = 0.0
            state["dl_grab_fail_since"] = None
            state["dl_grab_start_y"] = None
            state["dl_climb_latched"] = False
            state["dl_climb_saw_mid"] = False
            state["dl_mid_off_since"] = None
            state["dl_climb_off_since"] = None
            state["dl_climb_confirm"] = 0
            state["dl_climb_last_seq"] = None
            state["dl_grab_rose_confirm"] = 0
            state["dl_grab_rose_last_seq"] = None
            _dl_prepare_rope_grab(state, rope_x, top_y, bot_y)
            state["dl_top_reach_since"] = None
            state["dl_switch_from_y"] = me_cy
            state["dl_outside_sweet_since"] = None   # 甜点外计时：进入时还没走
            state["dl_sweet_zone"] = None            # 甜区滞回状态：进入时按实测误差重新归区
            state["dl_sweet_hold_since"] = None      # 松手静置计时：进入时清零
            state["dl_force_brake_at"] = None        # 超时刹车计时：进入时清零
            state["dl_phase_enter_at"] = now
            phase = state["dl_phase"]
            return

        # 平台上的寻怪与攻击已在函数前段统一处理；这里只累计无有效目标时间，
        # 避免第二条寻怪分支重复选目标、再次阻断计时。
        # 没怪 → 开始计时。但若本帧连玩家 realme 框都没有（source=无，
        # 即画面根本看不清），不能据此判“无怪”——暂停计时（保持已累计时长，
        # 不是清零），避免 realme 丢帧时把 5 秒计时反复清零导致永远不换层；
        # realme 真丢满 10s 仍由 rm_missing_switch 兜底切层，不会永久卡住。
        box_usable = patrol_meta.get("realme") is not None
        no_since = state.get("dl_no_monster_since")
        prev_tick = float(state.get("dl_no_monster_tick_at") or now)
        state["dl_no_monster_tick_at"] = now
        if box_usable:
            state["dl_no_monster_freeze_since"] = None
        elif state.get("dl_no_monster_freeze_since") is None:
            state["dl_no_monster_freeze_since"] = now
        # 冻结必须有上限：realme 完全 0 检出时既不换层也不爬绳，会变成永久静止
        # （10:26 停止就是这条 + 绳顶被误判成下跳点叠加）。超过上限后恢复累计，
        # 让“无怪 → 切层”能继续推进。
        _freeze_max = float(CONFIG.get("dual_layer_no_monster_freeze_max_s", 15.0))
        _frozen_long = (
            not box_usable
            and state.get("dl_no_monster_freeze_since") is not None
            and now - float(state["dl_no_monster_freeze_since"]) >= _freeze_max)
        if not box_usable and not _frozen_long:
            # 冻结（暂停）而不是重置：把起点后移同样时长，已累计的等待时间保持不变。
            # 以前写的是 no_since=now，等于每次 realme 丢一帧就把 5 秒计时清零；
            # 实测 realme 检出率只有 50% 左右、几秒一丢，计时永远攒不满 → 不换层。
            if no_since is not None:
                state["dl_no_monster_since"] = (
                    float(no_since) + max(0.0, now - prev_tick))
                no_since = state["dl_no_monster_since"]
            else:
                # 还没开始计时就丢帧：先起个头，避免 None 参与减法
                no_since = now
                state["dl_no_monster_since"] = now
                state["dl_idle_wait_eff"] = _dl_idle_wait_eff(idle_wait_s)
                state["dl_hesitate_until"] = None
        elif no_since is None:
            no_since = now
            state["dl_no_monster_since"] = now
            state["dl_idle_wait_eff"] = _dl_idle_wait_eff(idle_wait_s)
            state["dl_hesitate_until"] = None

        # 刚落地保护期（1.0s）：切完层后原地等一下给怪刷出来的时间
        landed_until = state.get("dl_landed_until")
        if landed_until is not None:
            if now < float(landed_until):
                return
            state["dl_landed_until"] = None
        else:
            landed_at = state.get("dl_landed_at")
            if landed_at is not None and now - landed_at < 1.0:
                return

        # 没怪持续了 idle_wait_eff，或 realme 长时间检不到 → 切层
        no_dur = now - no_since
        wait_eff = float(state.get("dl_idle_wait_eff") or idle_wait_s)
        if (no_dur >= wait_eff or rm_missing_switch):
            # 拟人化：到点后再“犹豫”一小段，不是精确卡点立刻转身
            if (not rm_missing_switch
                    and CONFIG.get("human_enabled", False)):
                hesitate = state.get("dl_hesitate_until")
                if hesitate is None:
                    state["dl_hesitate_until"] = now + _rand_s(
                        CONFIG.get("dual_layer_hesitate_s", (0.1, 0.3)))
                    return
                if now < float(hesitate):
                    return
            # 拟人化：15% 概率再多“懒得动”一次（0.4~1.2s），不是精确卡点转身
            _extra = state.get("dl_extra_until")
            if _extra is not None:
                if now < float(_extra):
                    return
                state["dl_extra_until"] = None
            elif (CONFIG.get("human_enabled", False)
                  and random.random() < float(CONFIG.get(
                      "dual_layer_switch_extra_prob", 0.15))):
                state["dl_extra_until"] = now + _rand_s(
                    CONFIG.get("dual_layer_switch_extra_s", (0.4, 1.2)))
                return
            state["dl_idle_wait_eff"] = None
            state["dl_hesitate_until"] = None
            _patrol_clear_lock(state, "双层挂机：开始切层，清除旧层目标")
            if mode == "multi_layer" and ml_levels:
                # 多层：按层级表路由（到顶转下、到底转上，中间层保持方向）。
                # 暂停期间先返回再写日志，否则 realme 丢失时每帧都刷"强制换层"。
                if now < float(state.get("ml_pause_until") or 0.0):
                    return
            if rm_missing_switch:
                if rm_missing_dur >= rm_switch_s:
                    log(f"[双层挂机] realme 已 {rm_missing_dur:.0f}s 未检出（阈值 {rm_switch_s:.0f}s），强制换层")
                else:
                    log(f"[双层挂机] realme {_acc_win:.0f}s 内累计未检出 {rm_missing_acc:.1f}s"
                        f"（阈值 {_acc_need:.1f}s），强制换层")
                state["dl_rm_missing_since"] = None
                state["dl_rm_acc"] = 0.0
                state["dl_rm_acc_window"] = now
            else:
                log(f"[双层挂机] 寻怪范围内无怪持续 {no_dur:.1f}s（阈值 {wait_eff:.1f}s），切另一侧；"
                    f"切层时 realme={patrol_meta.get('source')} truth={patrol_meta.get('truth')} "
                    f"cands={patrol_meta.get('candidates')} center={patrol_meta.get('realme')}")
            if mode == "multi_layer" and ml_levels:
                _go_down = (_ml_route_dir(state, ml_level, ml_levels) == "down")
                _cur_layer = "upper" if _go_down else "lower"
            else:
                _cur_layer = layer or (
                    "upper" if rope_region == "above" else "lower")
                _go_down = (_cur_layer == "upper")
            if _go_down:
                # 上层→下层：有下跳点就先走到最近的点再 下+跳；没有就原地跳
                near_dp = None
                near_dist = None
                # 多层：优先只选“当前层”的下跳点，避免走到另一层同 X 的点上做无效下跳。
                # 若当前层没有配置点，则退回全部点（保持原行为）。
                _dp_pool = drops
                if mode == "multi_layer" and len(ml_levels) >= 2:
                    _lvl_tol = float(CONFIG.get(
                        "multi_layer_drop_level_tol_py", 15.0))
                    _same_lvl = [dp for dp in _dp_pool
                                 if abs(float(dp["y"]) - me_cy) <= _lvl_tol]
                    if _same_lvl:
                        _dp_pool = _same_lvl
                _drop_blocked = state.get("dl_drop_blocked") or {}
                for _dk in [k for k, until in _drop_blocked.items()
                            if float(until or 0.0) <= now]:
                    _drop_blocked.pop(_dk, None)
                # 必须在同层筛选之后再过滤冷却点，且不能从原始 drops 重新取值，
                # 否则刚拉黑的失败点会被同层候选重新引入。
                _dp_pool = [dp for dp in _dp_pool
                            if now >= float(_drop_blocked.get(
                                (round(float(dp["x"]), 1), round(float(dp["y"]), 1))) or 0.0)]
                if not _dp_pool and drops and mode == "multi_layer":
                    state["dl_no_monster_since"] = None
                    if ml_level is not None and int(ml_level) > 0:
                        state["ml_dir"] = "up"
                        log("[多层挂机] 本层下跳点均在失败冷却中，改为向上寻找入口")
                    elif now - float(state.get("dl_no_route_log_at") or 0.0) >= 3.0:
                        state["dl_no_route_log_at"] = now
                        log("[多层挂机] 顶层下跳点均在失败冷却中，等待冷却结束后重试")
                    return
                if not _dp_pool:
                    _dp_pool = drops
                _dp_cand = []
                for dp in _dp_pool:
                    d = abs(float(dp["x"]) - me_cx)
                    _dp_cand.append((d, dp))
                    if near_dist is None or d < near_dist:
                        near_dp, near_dist = dp, d
                # 拟人化：两个下跳点距离接近时，偶尔不选最近那个
                if CONFIG.get("human_enabled", False) and len(_dp_cand) >= 2:
                    _dp_cand.sort(key=lambda v: v[0])
                    if (abs(_dp_cand[1][0] - _dp_cand[0][0]) <= 12.0
                            and random.random() < float(CONFIG.get(
                                "dual_layer_connector_random_prob", 0.2))):
                        near_dp, near_dist = _dp_cand[1][1], _dp_cand[1][0]
                drop_arrive = float(CONFIG.get("dual_layer_drop_arrive_px", 6.0))
                if mode == "multi_layer" and ml_levels and not _ml_note_transition(state, now):
                    return
                # 新连接器才清零停滞重发次数；IDLE 物理挂绳恢复不会经过这里，
                # 因而同一根失效绳不能借反复回 IDLE 获得无限重试。
                state["dl_rope_stall_recover_n"] = 0
                state["dl_rope_still_since"] = None
                state["dl_rope_still_y"] = None
                if near_dp is not None and float(near_dist) > drop_arrive:
                    state["dl_drop_target"] = {
                        "x": float(near_dp["x"]), "y": float(near_dp["y"]),
                        "at": now}
                    state["dl_phase"] = "MOVE_TO_DROP"
                    state["dl_drop_used"] = (float(near_dp["x"]), float(near_dp["y"]))
                    state["dl_drop_chain"] = 0
                    state["dl_active_rope"] = None
                    state["dl_drop_no_rope"] = True
                    state["dl_drop_shift_until"] = None
                    state["dl_drop_shift_dir"] = None
                    log(f"[双层挂机] 上层无怪 → 走向最近下跳点 "
                        f"({near_dp['x']:.1f},{near_dp['y']:.1f})，"
                        f"距离 {float(near_dist):.1f}px，到位 下+跳跃")
                else:
                    if near_dp is not None:
                        log("[双层挂机] 已在最近下跳点，直接 下+跳跃 下到下层")
                    elif _drop_nowhere_shift(state, ropes, safe_zones, me_cx, me_cy,
                                             layer, now):
                        # 没配下跳点且人正站在绳子上：先横移离绳，本次不跳。
                        state["dl_phase_enter_at"] = now
                        return
                    else:
                        log("[双层挂机] 未配置下跳点，原地按 下+跳跃 下到下层")
                    state["dl_drop_from_layer"] = layer
                    state["dl_phase"] = "DROP_DOWN"
                    state["dl_prepare_first_y"] = me_cy
                    state["dl_prepare_jumps"] = 0
                    state["dl_prepare_down_at"] = None
                    state["dl_active_rope"] = None
                    state["dl_drop_no_rope"] = True
                    state["dl_drop_shift_until"] = None
                    state["dl_drop_shift_dir"] = None
                    state["dl_switch_from_y"] = me_cy
                    state["dl_drop_used"] = (
                        (float(near_dp["x"]), float(near_dp["y"]))
                        if near_dp is not None else None)
                    state["dl_drop_chain"] = 0
                state["dl_phase_enter_at"] = now
            else:
                # 多层挂机向上切层：把当前层上边界传入选绳过滤，
                # 避免把"整根都在本层内"的短绳当成向上入口（会原地跳）。
                _up_bound = None
                if mode == "multi_layer" and ml_levels and ml_level is not None:
                    try:
                        _up_bound = float(ml_levels[int(ml_level)]["y_min"])
                    except (KeyError, IndexError, TypeError, ValueError):
                        _up_bound = None
                best = _dl_pick_transition(state, me_cx, me_cy, tps, ropes, now,
                                           up_bound=_up_bound)
                if best is not None:
                    state["dl_no_route_since"] = None
                if best is None:
                    # 自动层表可能与真实地图不一致：严格跨层过滤全部拒绝时，
                    # 先放宽层边界选最近可抓入口，避免最底层被方向锁死。
                    best = _dl_pick_transition(state, me_cx, me_cy, tps, ropes, now,
                                               up_bound=None)
                    if best is not None:
                        state["dl_no_route_since"] = None
                        log("[多层挂机] 严格层边界下无合格入口，"
                            "改用最近可抓绳/瞬移点兜底（请核对层级表）")
                if best is None:
                    no_route_at = state.get("dl_no_route_since")
                    if no_route_at is None:
                        no_route_at = now
                        state["dl_no_route_since"] = now
                    recover_s = float(CONFIG.get("multi_layer_no_route_recover_s", 10.0))
                    if now - float(no_route_at) >= recover_s:
                        # 所有入口可能都被短期黑名单盖住；持续无路线时清一次，
                        # 否则“失败→拉黑→无入口→继续失败”会永久自锁。
                        state["dl_tp_blocked"] = {}
                        state["dl_rope_blocked"] = {}
                        state["dl_no_route_since"] = now
                        best = _dl_pick_transition(state, me_cx, me_cy, tps, ropes, now,
                                                   up_bound=None)
                        if best is not None:
                            log("[多层挂机] 持续无可用入口，已清空入口黑名单并重试")
                    if best is None:
                        if now - float(state.get("dl_no_route_log_at") or 0.0) >= 3.0:
                            state["dl_no_route_log_at"] = now
                            log(f"[多层挂机] 无可用换层入口：层号={ml_level} "
                                f"方向={state.get('ml_dir')} 位置=({me_cx:.1f},{me_cy:.1f}) "
                                f"绳={len(ropes)} 瞬移={len(tps)}；持续 {now - float(no_route_at):.0f}s")
                        if (mode == "multi_layer" and ml_level is not None
                                and ml_levels
                                and int(ml_level) < len(ml_levels) - 1):
                            state["ml_dir"] = "down"
                            log("[多层挂机] 当前层没有可用的向上入口（绳子/瞬移点），"
                                "改为向下换层")
                            return
                        state["dl_no_monster_since"] = None
                        return
                if mode == "multi_layer" and ml_levels and not _ml_note_transition(state, now):
                    return
                # 新连接器才清零停滞重发次数；IDLE 物理挂绳恢复不会经过这里，
                # 因而同一根失效绳不能借反复回 IDLE 获得无限重试。
                state["dl_rope_stall_recover_n"] = 0
                state["dl_rope_still_since"] = None
                state["dl_rope_still_y"] = None
                _dist, _kind, _item, _ = best
                if _kind == "tp":
                    state["dl_active_rope"] = None
                    state["dl_drop_no_rope"] = False
                    _tx = float(_item["x"])
                    _aj = float(CONFIG.get("dual_layer_tp_arrive_jitter_px", 2.0))
                    state["dl_tp_target"] = {
                        "x": _tx, "y": float(_item["y"]),
                        "aim_x": (_tx + random.uniform(-_aj, _aj)
                                  if CONFIG.get("human_enabled", False) else _tx),
                        "tries": 0, "since": now}
                    state["dl_phase"] = "MOVE_TO_TP"
                    log(f"[双层挂机] 下层无怪 → 走向最近瞬移点 "
                        f"({_item['x']:.1f},{_item['y']:.1f})，距离 {_dist:.1f}px，"
                        f"到位按 上+{str(CONFIG.get('teleport_key') or 'g').upper()}")
                else:
                    _m = _dl_rope_metrics(_item)
                    state["dl_active_rope"] = _m
                    state["dl_drop_no_rope"] = False
                    state["dl_phase"] = "APPROACH"
                    # 新入口必须重置阶段时间：否则 _dl_move_stuck 会沿用上一轮
                    # 的起点，进入走绳后第一帧就判“1.2s 没位移”直接放弃。
                    state["dl_phase_enter_at"] = now
                    state["dl_move_token"] = None
                    log(f"[双层挂机] 下层无怪 → 走向最近绳子 X={_m['x']:.1f}，"
                        f"距离 {_dist:.1f}px，到位跳起抓绳爬上去")
                state["dl_switch_from_y"] = me_cy
                state["dl_phase_enter_at"] = now
            # 重置切层相关
            state["dl_y_stable_start"] = None
            state["dl_last_rm_y"] = None
            state["dl_jump_cooldown_until"] = 0.0
            state["dl_stuck_first_y"] = None
            state["dl_stuck_first_at"] = None
            state["dl_no_monster_since"] = None
            state["dl_landed_at"] = None
            state["dl_rm_missing_since"] = None
            phase = state["dl_phase"]
        else:
            # 没怪但还没到阈值 → 继续等
            return

    # 切层状态机一旦启动，必须爬完绳子到上下平台。
    # 不再允许寻怪打断——否则 IDLE climbing 强制爬绳又把它拉回切层，死循环。

    # --- 通用超时检查（任何非 IDLE 阶段超时强制回 IDLE） ---
    enter_at = state.get("dl_phase_enter_at") or now
    if now - enter_at > jump_timeout_s and phase not in ("ALIGN",):
        log(f"[双层挂机] {phase} 阶段已超过 {jump_timeout_s:.0f}s，强制回 IDLE 重新来")
        # 超时必须冷却本轮连接器，否则回 IDLE 后会立即选回同一失败入口。
        _fail_kind = ("drop" if phase in ("MOVE_TO_DROP", "DROP_DOWN")
                      else ("tp" if phase in ("MOVE_TO_TP", "TP_UP") else "rope"))
        _failed_connector = _dl_block_failed_connector(state, _fail_kind, now)
        if _failed_connector:
            log(f"[双层挂机] {phase} 超时未生效，{_failed_connector}")
        _dl_release_dirs(state)
        state["dl_phase"] = "IDLE"
        state["dl_prepare_jumps"] = 0
        state["dl_y_stable_count"] = 0
        state["dl_last_rm_y"] = None
        state["dl_jump_cooldown_until"] = 0.0
        state["dl_stuck_first_y"] = None
        state["dl_stuck_first_at"] = None
        state["dl_grab_fail_since"] = None
        state["dl_grab_start_y"] = None
        state["dl_climb_latched"] = False
        state["dl_climb_off_since"] = None
        state["dl_grab_rose_confirm"] = 0
        state["dl_grab_rose_last_seq"] = None
        state["dl_grab_cycle"] = 0
        state["dl_grab_backoff_count"] = 0
        state["dl_grab_backoff_until"] = 0.0
        state["dl_switch_from_y"] = None
        state["dl_transition_dir"] = None
        state["dl_tp_target"] = None
        state["dl_drop_target"] = None
        state["dl_drop_used"] = None
        state["dl_active_rope"] = None
        state["dl_rope_still_since"] = None
        state["dl_rope_still_y"] = None
        state["dl_drop_no_rope"] = False
        state["dl_drop_shift_until"] = None
        state["dl_drop_shift_dir"] = None
        state["dl_tp_settle_until"] = None
        state["dl_tp_nudge_until"] = None
        state["dl_idle_wait_eff"] = None
        state["dl_hesitate_until"] = None
        return

    # ============================================================
    # MOVE_TO_DROP: 上层→下层前，先走到最近的下跳点 X
    #   到达后转入 DROP_DOWN 原地 下+跳；超时/被挡则原地跳兜底
    # ============================================================
    if phase == "MOVE_TO_DROP":
        _gap = float(CONFIG.get("dual_layer_interrupt_layer_px", 50.0))
        if _dl_interrupt_for_fight(
                state, snap, mm, now, max_below_px=_gap):
            return
        tgt = state.get("dl_drop_target") or {}

        def _drop_in_place(reason=""):
            _dl_release_dirs(state)
            state["dl_drop_target"] = None
            state["dl_prepare_first_y"] = me_cy
            state["dl_prepare_jumps"] = 0
            state["dl_prepare_down_at"] = None
            state["dl_drop_no_rope"] = True
            state["dl_drop_shift_until"] = None
            state["dl_drop_shift_dir"] = None
            state["dl_switch_from_y"] = me_cy
            state["dl_jump_cooldown_until"] = 0.0
            state["dl_stuck_first_y"] = None
            state["dl_stuck_first_at"] = None
            state["dl_drop_from_layer"] = layer
            state["dl_phase"] = "DROP_DOWN"
            state["dl_phase_enter_at"] = now
            if reason:
                log(f"[双层挂机] 走向下跳点未完成（{reason}），改原地 下+跳跃")

        try:
            tx = float(tgt.get("x"))
        except (TypeError, ValueError):
            _drop_in_place("下跳点无效")
            return
        arrive = float(CONFIG.get("dual_layer_drop_arrive_px", 6.0))
        dx = tx - me_cx
        started = float(tgt.get("at") or now)
        timeout = float(CONFIG.get("dual_layer_drop_walk_timeout_s", 8.0))
        if abs(dx) <= arrive:
            log(f"[双层挂机] 已到下跳点 X={tx:.1f}（me_cx={me_cx:.1f}），开始 下+跳跃")
            _drop_in_place()
            return
        if now - started >= timeout:
            _drop_in_place(f"走到下跳点超时 {timeout:.0f}s")
            return
        _dl_dir_down(state, "right" if dx > 0 else "left")
        _dl_dir_up(state, "left" if dx > 0 else "right")
        _dl_dir_up(state, "up")
        _dl_dir_up(state, "down")
        if _dl_move_stuck(state, "MOVE_TO_DROP", me_cx, now):
            _drop_in_place("被地形挡住")
        return

    # ============================================================
    # ============================================================
    # DROP_DOWN: 在上层，原地按住 down + 跳 下到下层
    #   上层→下层不再走绳子：原地 下+跳，成功看层判定或 Y 明显下移
    # ============================================================
    if phase == "DROP_DOWN":
        # 强制清残留锁绳：上层下跳的语义就是“主动下绳”，不能被“在绳上禁跳”
        # 保护拦住。若之前一次爬绳判顶漏判（姿态没刷新），dl_climb_latched
        # 会卡死 True → dl_on_rope 恒 True → _dl_jump 把每一跳都吞掉，
        # 表现为“下跳 4 次仍未下去”，但手动按能下去。每帧进入 DROP_DOWN
        # 都清一次，保证跳键一定能发出去。
        state["dl_climb_latched"] = False
        state["dl_on_rope"] = False
        if _dl_interrupt_for_fight(
                state, snap, mm, now,
                max_below_px=float(CONFIG.get("dual_layer_interrupt_layer_px", 50.0))):
            return
        count = int(state.get("dl_prepare_jumps") or 0)
        max_jumps = max(1, int(CONFIG.get("dual_layer_drop_max_jumps", 4)))
        shift_until = state.get("dl_drop_shift_until")
        if shift_until is not None:
            # 连跳没下去：先横向挪一小段换个落点，再回 IDLE 重新判断
            if now < float(shift_until):
                _dl_dir_down(state, state.get("dl_drop_shift_dir") or "left")
                _dl_dir_up(state, "up")
                _dl_dir_up(state, "down")
                _dl_dir_up(state, "right" if state.get("dl_drop_shift_dir") == "left"
                           else "left")
                return
            _dl_release_dirs(state)
            _dl_clear_transient(state)
            state["dl_prepare_down_at"] = None
            state["dl_prepare_jumps"] = 0
            state["dl_no_monster_since"] = None
            state["dl_idle_wait_eff"] = None
            state["dl_phase"] = "IDLE"
            state["dl_phase_enter_at"] = now
            return

        if count >= max_jumps:
            # 连跳上限：记录失败点，回 IDLE 后不要立刻又选同一个点。
            _used_dp = state.get("dl_drop_used")
            if _used_dp is not None:
                _dp_key = (round(float(_used_dp[0]), 1), round(float(_used_dp[1]), 1))
                _dp_block = _rand_s(CONFIG.get("multi_layer_drop_block_s", (8.0, 15.0)), 10.0)
                state.setdefault("dl_drop_blocked", {})[_dp_key] = now + _dp_block
                log(f"[双层挂机] 下跳点 ({_dp_key[0]:.1f},{_dp_key[1]:.1f}) "
                    f"连续失败，拉黑 {_dp_block:.0f}s")
            # 不再原地无限跳，横向挪一段换落点（时长按“能真正走开”标定）
            d = random.choice(("left", "right"))
            shift_s = (_rand_s(CONFIG.get("dual_layer_drop_shift_s", (0.9, 1.5)))
                       if CONFIG.get("human_enabled", False) else 1.2)
            state["dl_drop_shift_dir"] = d
            state["dl_drop_shift_until"] = now + shift_s
            log(f"[双层挂机] 下跳 {count} 次仍未下去，向{d}挪 {shift_s:.1f}s 换落点")
            _dl_release_dirs(state)
            return

        _dl_dir_down(state, "down")
        _dl_dir_up(state, "up")
        _dl_dir_up(state, "left")
        _dl_dir_up(state, "right")

        if state.get("dl_prepare_down_at") is None:
            state["dl_prepare_down_at"] = now   # 记录开始按住 down 的时刻
        if not CONFIG.get("human_enabled", False):
            _hold_need = 0.15
        elif CONFIG.get("human_lognorm_enabled", True):
            _hold_need = _rand_lognorm_s(0.15, 0.25, 0.12, 0.20)
        else:
            _hold_need = 0.15 * random.uniform(0.85, 1.15)
        down_ready = (now - float(state["dl_prepare_down_at"])) >= _hold_need

        if down_ready and now >= state.get("dl_jump_cooldown_until", 0):
            _dl_jump(state)
            pause = (_rand_s(CONFIG.get("dual_layer_drop_pause_s", (0.45, 0.65)))
                     if CONFIG.get("human_enabled", False) else 0.5)
            cool = max(_rand_s(CONFIG["dual_layer_jump_cooldown_s"]), pause)
            state["dl_jump_cooldown_until"] = now + cool
            state["dl_prepare_jumps"] = count + 1

        first_y = state.get("dl_prepare_first_y")
        dropped = (first_y is not None
                   and me_cy - float(first_y) >= 8.0)
        # 只有“进入时不是 lower、现在判成 lower”才算层判定成功；避免层判定
        # 抖动（upper→lower 一秒内来回）时 0 帧就宣布下跳成功，随后又原地
        # 触发下一次下跳。并且至少真的跳过一次才允许判定。
        _from_layer = state.get("dl_drop_from_layer")
        _layer_ok = (layer == "lower" and _from_layer != "lower")
        _jumped = int(state.get("dl_prepare_jumps") or 0) >= 1
        if ((_layer_ok or dropped) and _jumped):
            log(f"[双层挂机] 已下到下层（me_cy={me_cy:.1f}，"
                f"层判定={layer or '未知'}，起始层={_from_layer or '未知'}），"
                "对齐等待稳定")
            _dl_release_dirs(state)
            state["dl_y_stable_count"] = 0
            state["dl_last_rm_y"] = None
            state["dl_jump_cooldown_until"] = 0.0
            state["dl_stuck_first_y"] = None
            state["dl_stuck_first_at"] = None
            state["dl_prepare_down_at"] = None
            state["dl_prepare_jumps"] = 0
            state["dl_drop_shift_until"] = None
            state["dl_drop_shift_dir"] = None
            state["dl_drop_from_layer"] = None
            state["dl_drop_nowhere_n"] = 0   # 本次下跳已成功，离绳重试计数归零
            state["dl_transition_dir"] = "down"   # 本次是上层→下层
            state.pop("dl_align_samples", None)    # 新一次切层，别复用上一轮稳定样本
            state["dl_align_mid_clear"] = 0
            state["dl_align_mid_seq"] = None
            state["dl_phase"] = "ALIGN"
            state["dl_phase_enter_at"] = now
        return

    # ============================================================
    # MOVE_TO_TP: 走到瞬移点 X（下层平台水平移动）
    # ============================================================
    if phase == "MOVE_TO_TP":
        _gap = float(CONFIG.get("dual_layer_interrupt_layer_px", 50.0))
        if _dl_interrupt_for_fight(
                state, snap, mm, now,
                max_above_px=(_gap if layer == "lower" else None),
                max_below_px=(_gap if layer == "upper" else None)):
            return
        tp = state.get("dl_tp_target") or {}
        try:
            tx = float(tp.get("x"))
            ty_raw = tp.get("y")
            ty = float(ty_raw) if ty_raw is not None else me_cy
        except (TypeError, ValueError):
            _dl_release_dirs(state)
            state["dl_phase"] = "IDLE"
            return
        tp_arrive = float(CONFIG.get("dual_layer_tp_arrive_px", 6.0))
        try:
            aim_x = float(tp.get("aim_x"))
        except (TypeError, ValueError):
            aim_x = tx
        dx = aim_x - me_cx
        if abs(dx) <= tp_arrive:
            # 到达点先做 Y 校验：轻微偏差只告警，差得离谱（点画错）才拉黑
            y_diff = abs(me_cy - ty)
            y_warn = float(CONFIG.get("dual_layer_tp_y_warn_px", 15.0))
            y_block = float(CONFIG.get("dual_layer_tp_y_block_px", 30.0))
            if y_diff > y_block:
                key = (round(tx, 1), round(ty, 1))
                block_s = _rand_s(CONFIG.get("dual_layer_tp_block_s", 20.0), 20.0)
                state.setdefault("dl_tp_blocked", {})[key] = now + block_s
                log(f"[双层挂机] 瞬移点 Y 与角色差 {y_diff:.1f}px"
                    f"（>{y_block:.0f}），疑似点画错，拉黑 {block_s:.0f}s")
                _dl_release_dirs(state)
                state["dl_tp_target"] = None
                state["dl_tp_settle_until"] = None
                state["dl_no_monster_since"] = None
                state["dl_phase"] = "IDLE"
                return
            if y_diff > y_warn:
                log(f"[双层挂机] 瞬移点 Y 偏差 {y_diff:.1f}px，仍按一次试试")
            _dl_release_dirs(state)
            settle = state.get("dl_tp_settle_until")
            if settle is None:
                # 到位先"瞄一下"再按键，不秒按
                state["dl_tp_settle_until"] = now + (
                    _rand_ms(CONFIG.get("dual_layer_tp_settle_ms", (120, 250)))
                    if CONFIG.get("human_enabled", False) else 0.05)
                return
            if now < float(settle):
                return
            state["dl_tp_settle_until"] = None
            state["dl_tp_target"] = dict(tp, at=now, pressed=False)
            state["dl_phase"] = "TP_UP"
            state["dl_phase_enter_at"] = now
            return
        # 接近点改短点按，避免小地图低频导致过冲左右抖
        # 阈值拉宽到 nudge_zone_px（默认 20px），让连续按住更早介入；
        # 间隔走右偏对数正态（150~500ms）并加跳过概率，避免节拍器碎步。
        state["dl_tp_settle_until"] = None
        _tp_nudge_zone = float(CONFIG.get("dual_layer_tp_nudge_zone_px", 20.0))
        if abs(dx) <= _tp_nudge_zone:
            # 点按也可能被地形挡住：同样要接卡住检测，否则会一直循环到 25s 超时
            if _dl_move_stuck(state, "MOVE_TO_TP", me_cx, now,
                              window_s=3.0, min_px=0.4):
                key_tp = (round(tx, 1), round(ty, 1))
                block_s = _rand_s(CONFIG.get("dual_layer_tp_block_s", 20.0), 20.0)
                state.setdefault("dl_tp_blocked", {})[key_tp] = now + block_s
                log(f"[双层挂机] 接近瞬移点 3.0s 没位移（可能被挡），"
                    f"拉黑 {block_s:.0f}s 后换入口")
                _dl_release_dirs(state)
                state["dl_tp_target"] = None
                state["dl_tp_settle_until"] = None
                state["dl_tp_nudge_until"] = None
                state["dl_no_monster_since"] = None
                state["dl_phase"] = "IDLE"
                state["dl_phase_enter_at"] = now
                return
            _dl_release_dirs(state)
            if now < float(state.get("dl_tp_nudge_until") or 0.0):
                return
            key = "right" if dx > 0 else "left"
            if CONFIG.get("human_enabled"):
                # 20% 概率「懒得动」跳过这一拍：只刷新间隔，不按键
                _skip_p = float(CONFIG.get("dual_layer_tp_nudge_skip_prob", 0.20))
                if random.random() < _skip_p:
                    state["dl_tp_nudge_until"] = now + _rand_ms(
                        CONFIG.get("dual_layer_tp_nudge_interval_ms",
                                   (150, 500)))
                    return
                # 接近瞬移点的左右微调也走统一转身过渡：朝向相反时先收脚再点
                _human_turn_transition(state, key, old_key="",
                                       release=lambda: None)
                # 按住时长右偏对数正态：50~120ms（均值 85ms，中位数 ≈72ms）
                try:
                    _nudge_ms = max(
                        float(CONFIG.get("human_min_press_ms", 60) or 0),
                        _rand_ms(CONFIG.get(
                            "dual_layer_tp_nudge_hold_ms", (50, 120))) * 1000.0)
                    kb.down(key)
                    try:
                        sleep(_nudge_ms / 1000.0)
                    finally:
                        kb.up(key)
                except Exception:
                    try:
                        kb.up(key)
                    except Exception:
                        pass
                # 间隔右偏对数正态：150~500ms（均值 325ms，中位数 ≈280ms）
                state["dl_tp_nudge_until"] = now + _rand_ms(
                    CONFIG.get("dual_layer_tp_nudge_interval_ms", (150, 500)))
            else:
                # 非拟人化：保持旧固定节奏（间隔 120ms，按住 60ms），但阈值已放宽
                try:
                    kb.down(key)
                    try:
                        sleep(0.06)
                    finally:
                        kb.up(key)
                except Exception:
                    try:
                        kb.up(key)
                    except Exception:
                        pass
                state["dl_tp_nudge_until"] = now + 0.12
            return
        _dl_dir_down(state, "right" if dx > 0 else "left")
        _dl_dir_up(state, "left" if dx > 0 else "right")
        _dl_dir_up(state, "up")
        _dl_dir_up(state, "down")
        if _dl_move_stuck(state, "MOVE_TO_TP", me_cx, now):
            # 被地形挡住：拉黑该瞬移点，回 IDLE 换下一个入口
            key_tp = (round(tx, 1), round(ty, 1))
            block_s = _rand_s(CONFIG.get("dual_layer_tp_block_s", 20.0), 20.0)
            state.setdefault("dl_tp_blocked", {})[key_tp] = now + block_s
            log(f"[双层挂机] 走向瞬移点 1.2s 没位移（可能被挡），"
                f"拉黑 {block_s:.0f}s 后换入口")
            _dl_release_dirs(state)
            state["dl_tp_target"] = None
            state["dl_tp_settle_until"] = None
            state["dl_tp_nudge_until"] = None
            state["dl_no_monster_since"] = None
            state["dl_phase"] = "IDLE"
            state["dl_phase_enter_at"] = now
            return
        return

    # ============================================================
    # TP_UP: 在瞬移点按 上+瞬移键，等层判定变成 upper
    # ============================================================
    if phase == "TP_UP":
        tp = state.get("dl_tp_target") or {}
        seq = getattr(mm, "seq", None)
        if not tp.get("pressed"):
            if now < float(tp.get("retry_at") or 0.0):
                return
            _dl_release_dirs(state)
            _dl_teleport_up(state)
            state["dl_tp_target"] = dict(
                tp, pressed=True, press_y=me_cy, press_seq=seq,
                at=time.monotonic())
            return
        at = float(tp.get("at") or now)
        wait_s = float(CONFIG.get("dual_layer_tp_wait_s", 0.6))
        if CONFIG.get("human_enabled", False):
            wait_s *= random.uniform(0.9, 1.1)
        press_y = tp.get("press_y")
        press_y = float(press_y) if press_y is not None else me_cy
        press_seq = tp.get("press_seq")
        new_frame = (seq is not None and press_seq is not None
                     and seq != press_seq)
        y_gain = press_y - me_cy          # 正数 = 比按下时往上走了
        # 成功判据：出现新小地图帧，且（判层变上层 或 相对按下时上升 ≥4px）。
        # 不再用“绝对 Y ≤ 点Y-4”，避免点画偏时假成功→走回来→再按的死循环。
        _tp_done = (layer == "upper" or y_gain >= 4.0)
        if mode == "multi_layer" and ml_levels and ml_level is not None:
            # 多层：必须离开当前层（层号变小）才算瞬移成功，
            # 不能再用二元 layer=="upper"（中层也会被判成 upper）
            _tp_lv = _ml_level_of(me_cy, ml_levels)
            _tp_done = bool(_tp_lv is not None
                            and int(_tp_lv) < int(ml_level)
                            and str(state.get("ml_dir") or "") == "up")
        if (new_frame or seq is None) and _tp_done:
            log(f"[双层挂机] 瞬移成功，已到上层（上升 {y_gain:.1f}px，"
                f"层判定={layer or '未知'}）")
            _dl_release_dirs(state)
            # 保留 dl_tp_target 供 ALIGN 超时/假切层时准确拉黑该瞬移点（ALIGN 退出路径统一清零）
            state["dl_active_rope"] = None
            state["dl_drop_no_rope"] = False
            state["dl_tp_settle_until"] = None
            state["dl_tp_nudge_until"] = None
            state["dl_transition_dir"] = "up"     # 本次是下层→上层（瞬移）
            state.pop("dl_align_samples", None)    # 新一次切层，别复用上一轮稳定样本
            state["dl_align_mid_clear"] = 0
            state["dl_align_mid_seq"] = None
            state["dl_phase"] = "ALIGN"
            state["dl_phase_enter_at"] = now
            return
        if now - at < wait_s:
            return
        tries = int(tp.get("tries") or 0) + 1
        max_tries = max(1, int(CONFIG.get("dual_layer_tp_tries", 2)))
        if tries < max_tries:
            log(f"[双层挂机] 瞬移点没生效，稍等再试（{tries}/{max_tries}）")
            if CONFIG.get("human_enabled", False):
                if random.random() < float(CONFIG.get(
                        "dual_layer_tp_retry_long_prob", 0.2)):
                    retry_pause = _rand_s((0.8, 1.2))
                else:
                    retry_pause = _rand_s((0.2, 0.6))
            else:
                retry_pause = 0.2
            state["dl_tp_target"] = dict(
                tp, tries=tries, pressed=False,
                retry_at=time.monotonic() + retry_pause)
            return
        # 失败：先朝当前层安全区中心退 5~15px 再拉黑（拟人化：不原地机械连按，不走出安全区）
        if CONFIG.get("human_enabled", False):
            try:
                _back = None
                if safe_zones:
                    _bzmin, _bzmax = _safe_zone_x_range(safe_zones, me_cy)
                    if _bzmin is not None and _bzmax is not None:
                        _bzcx = 0.5 * (float(_bzmin) + float(_bzmax))
                        _back = "left" if _bzcx <= me_cx else "right"
                if _back not in ("left", "right"):
                    _back = "right" if me_cx >= float(tp.get("x") or 0) else "left"
                _back_s = random.uniform(
                    *CONFIG.get("dual_layer_tp_retreat_px", (5.0, 15.0)))
                _spd = _clamp(float(state.get("speed_est")
                                    or CONFIG["speed_px_per_sec"]), 5.0, 120.0)
                _dl_dir_down(state, _back)
                _dl_dir_up(state, "left" if _back == "right" else "right")
                _sleep_cancellable(state, min(0.6, _back_s / _spd))
            except Exception:
                pass
            finally:
                _dl_release_dirs(state)
        # 失败：拉黑该点，回 IDLE 重新选最近的入口
        block_s = _rand_s(CONFIG.get("dual_layer_tp_block_s", 20.0), 20.0)
        key = (round(float(tp.get("x") or 0), 1),
               round(float(tp.get("y") or 0), 1))
        state.setdefault("dl_tp_blocked", {})[key] = now + block_s
        log(f"[双层挂机] 瞬移点 ({key[0]},{key[1]}) 连续 {max_tries} 次无效，"
            f"拉黑 {block_s:.0f}s 后换下一个")
        _dl_release_dirs(state)
        state["dl_tp_target"] = None
        state["dl_tp_settle_until"] = None
        state["dl_tp_nudge_until"] = None
        state["dl_no_monster_since"] = None
        state["dl_phase"] = "IDLE"
        return

    # ============================================================
    # APPROACH: 走向绳子 X 位置（竖绳：只需要走到绳子水平位置，不管 Y）
    # ============================================================
    if phase == "APPROACH":
        _gap = float(CONFIG.get("dual_layer_interrupt_layer_px", 50.0))
        if _dl_interrupt_for_fight(
                state, snap, mm, now,
                max_above_px=(_gap if layer == "lower" else None),
                max_below_px=(_gap if layer == "upper" else None)):
            return
        if rope_x is None:
            _dl_release_dirs(state)
            state["dl_phase"] = "IDLE"
            return
        dx_to_rope = rope_x - me_cx  # 走到绳子水平位置

        if abs(dx_to_rope) <= arrive_px:
            # 到达绳子 X 位置 → 往上爬（上层→下层已改为原地 下+跳）
            _dl_release_dirs(state)
            state["dl_phase_enter_at"] = now
            state["dl_stuck_first_y"] = None
            state["dl_stuck_first_at"] = None
            state["dl_y_stable_count"] = 0
            state["dl_last_rm_y"] = None
            state["dl_jump_cooldown_until"] = 0.0
            state["dl_x_align_count"] = 0
            state["dl_x_align_seq"] = None
            state["dl_grab_fail_since"] = None
            state["dl_grab_start_y"] = None
            state["dl_grab_dir"] = None
            # 防假抓绳：以进入抓绳阶段的 Y 为基准，必须真的跳起并上升
            # grab_rise_px 才允许锁绳。否则站在绳底（Y 恰好落在绳段内）
            # 会被直接判“已抓住”，只按 up 不跳，永远爬不上去。
            state["dl_jump_from_y"] = me_cy
            state["dl_climb_latched"] = False
            state["dl_climb_off_since"] = None
            state["dl_climb_confirm"] = 0
            state["dl_climb_last_seq"] = None
            state["dl_grab_rose_confirm"] = 0
            state["dl_grab_rose_last_seq"] = None
            _dl_prepare_rope_grab(state, rope_x, top_y, bot_y)
            state["dl_top_reach_since"] = None
            state["dl_switch_from_y"] = me_cy
            state["dl_outside_sweet_since"] = None    # 甜点外计时：进入时还没走，不计时
            state["dl_sweet_zone"] = None             # 甜区滞回状态：进入时重新归区
            state["dl_sweet_hold_since"] = None       # 松手静置计时：进入时清零
            state["dl_force_brake_at"] = None         # 超时刹车计时：进入时清零
            state["dl_last_jump_at"] = 0.0            # 起跳计时重置，避免继承上一轮超时
            state["dl_climb_saw_mid"] = False         # 本次爬绳是否见过"中间"（爬绳姿态）
            state["dl_dismount_done"] = False         # 新一轮爬绳，允许到顶后补一次下绳
            state["dl_mid_off_since"] = None          # 中间姿态消失计时（到顶判定）
            log("[双层挂机] 到达绳子 X，往上爬（JUMP_SWITCH_DOWN）")
            state["dl_phase"] = "JUMP_SWITCH_DOWN"  # 往上爬
            return

        # 水平方向
        if abs(dx_to_rope) > 1.5:
            _dl_dir_down(state, "right" if dx_to_rope > 0 else "left")
            _dl_dir_up(state, "left" if dx_to_rope > 0 else "right")
            if _dl_move_stuck(state, "APPROACH", me_cx, now,
                              window_s=2.5, min_px=0.4):
                # 被地形挡住：拉黑这根绳子一段时间，回 IDLE 换别的入口
                if rope_x is not None and top_y is not None and bot_y is not None:
                    rkey = (round(float(rope_x), 1), round(float(top_y), 1),
                            round(float(bot_y), 1))
                    block_s = _rand_s(CONFIG.get("dual_layer_tp_block_s", 20.0), 20.0)
                    state.setdefault("dl_rope_blocked", {})[rkey] = now + block_s
                log("[双层挂机] 走向绳子 1.2s 没位移（可能被挡），"
                    "回 IDLE 换入口")
                _dl_release_dirs(state)
                state["dl_active_rope"] = None
                state["dl_no_monster_since"] = None
                state["dl_phase"] = "IDLE"
                state["dl_phase_enter_at"] = now
                return
        else:
            _dl_dir_up(state, "left")
            _dl_dir_up(state, "right")
        # 走向绳子 X 的过程中不带上/下键：避免还没对齐就提前下平台或爬绳
        _dl_dir_up(state, "up")
        _dl_dir_up(state, "down")
        return

    # ============================================================
    # JUMP_SWITCH_DOWN: 在绳子下方 → 跳起抓绳，然后按住 up 爬上去
    #   跳只用于"还没上绳"的那一下；爬上绳子后绝不再按跳
    #   （在绳子上按跳会松手掉回下层，反复几次就变成原地跳）
    # ============================================================
    if phase == "JUMP_SWITCH_DOWN":
        if rope_x is None or top_y is None:
            _dl_release_dirs(state)
            state["dl_phase"] = "IDLE"
            return
        # 后续挂绳/死锁判断都要用水平误差，必须在所有分支引用前完成赋值。
        x_error = me_cx - rope_x

        # 挂绳恢复必须在本帧完成目标切换并继续执行爬绳，不能回 IDLE：
        # IDLE 会把靠近下跳点的位置视为平台而跳过挂绳分支，下一帧又重新选
        # 原来的目标绳，形成"选 B → 发现挂在 A → IDLE → 再选 B"死循环。
        if not state.get("dl_climb_latched") and _physical_rope_info is not None:
            _physical_m = _physical_rope_info[0]
            if (_physical_rope_info[1] == "climbing"
                    and abs(me_cx - float(_physical_m["x"])) <= _climb_x_tol
                    and abs(float(_physical_m["x"]) - float(rope_x)) > 0.5):
                log(f"[双层挂机] 目标绳 X={float(rope_x):.1f} 与实际挂绳 "
                    f"X={float(_physical_m['x']):.1f} 不一致，本帧改爬当前绳到顶下绳")
                _dl_release_dirs(state)
                rope_x = float(_physical_m["x"])
                top_y = float(_physical_m["top"])
                bot_y = float(_physical_m["bot"])
                mid_y = (top_y + bot_y) / 2.0
                rope_region = "climbing"
                _rope_info = _physical_rope_info
                x_error = me_cx - rope_x
                state["dl_active_rope"] = {
                    "x": rope_x, "top": top_y, "bot": bot_y}
                state["dl_climb_latched"] = False
                state["dl_climb_saw_mid"] = False
                state["dl_mid_off_since"] = None
                state["dl_climb_confirm"] = 0
                state["dl_climb_last_seq"] = None
                state["dl_grab_rose_confirm"] = 0
                state["dl_grab_rose_last_seq"] = None
                state["dl_grab_fail_since"] = None
                state["dl_grab_start_y"] = me_cy
                state["dl_grab_cycle"] = 0
                state["dl_jump_from_y"] = None
                state["dl_far_stall_since"] = None
                state["dl_rope_above_key"] = None
                state["dl_rope_above_since"] = None
                state["dl_dismount_done"] = False
                state["dl_no_monster_since"] = None
                state["dl_rm_missing_since"] = None
                state["dl_rope_stall_recover_n"] = 0
                state["dl_rope_still_since"] = None
                state["dl_rope_still_y"] = None
                state["dl_phase_enter_at"] = now
                # 不 return：继续使用下面已有的锁绳、按 up、到顶与 ALIGN 逻辑。

        # 方案B：人在绳顶之上且尚未锁定爬绳 → 这根绳从下方永远抓不到，
        # 禁止原地起跳。否则 4s 抓绳失败 → IDLE → 2s 无怪又选回同一根，
        # 表现为"卡在绳子上面一直跳"，层号也永远不变。
        # 已锁绳（爬到顶附近）或距绳顶 ≤1px 的检测抖动不在拦截范围。
        _above_top = (rope_region == "above"
                      and not state.get("dl_climb_latched")
                      and me_cy < float(top_y) - 1.0)
        if _above_top:
            _above_key = (round(float(rope_x), 1), round(float(top_y), 1))
            if state.get("dl_rope_above_key") != _above_key:
                state["dl_rope_above_key"] = _above_key
                state["dl_rope_above_since"] = now
            elif now - float(state["dl_rope_above_since"]) >= 0.35:
                _rkey_b = ((round(float(rope_x), 1), round(float(top_y), 1),
                            round(float(bot_y), 1)) if bot_y is not None else None)
                if _rkey_b is not None:
                    state.setdefault("dl_rope_blocked", {})[_rkey_b] = (
                        now + _rand_s(CONFIG.get("dual_layer_rope_above_block_s", 20.0), 20.0))
                log(f"[双层挂机] 人在绳顶之上（me_cy={me_cy:.1f} < 绳顶={float(top_y):.1f}），"
                    "无法从下方抓取，拉黑该绳并回 IDLE 换入口")
                _dl_release_dirs(state)
                state["dl_rope_above_key"] = None
                state["dl_rope_above_since"] = None
                state["dl_climb_latched"] = False
                state["dl_climb_saw_mid"] = False
                state["dl_climb_confirm"] = 0
                state["dl_climb_last_seq"] = None
                state["dl_grab_rose_confirm"] = 0
                state["dl_grab_rose_last_seq"] = None
                state["dl_grab_fail_since"] = None
                state["dl_grab_start_y"] = None
                state["dl_grab_cycle"] = 0
                state["dl_jump_from_y"] = None
                state["dl_active_rope"] = None
                state["dl_switch_from_y"] = None
                state["dl_no_monster_since"] = None
                state["dl_phase"] = "IDLE"
                state["dl_phase_enter_at"] = now
                return
        else:
            state["dl_rope_above_key"] = None
            state["dl_rope_above_since"] = None

        # 远距离死锁脱离：误差超出方向跳带后，现有门控不会起跳；若此时挂在
        # 别的绳上或被地形挡住，方向键也不会产生位移。持续 2s X/Y 完全不动
        # 就主动带方向跳一次，脱离当前状态后回 IDLE 重选，避免永久静止。
        _far_stall = (not state.get("dl_climb_latched")
                      and abs(x_error) > max(6.0, 2.0 * _climb_x_tol))
        if _far_stall:
            _stall_at = state.get("dl_far_stall_since")
            _stall_x = state.get("dl_far_stall_x")
            _stall_y = state.get("dl_far_stall_y")
            _moved = (_stall_x is not None and _stall_y is not None
                      and (abs(me_cx - float(_stall_x)) > 0.4
                           or abs(me_cy - float(_stall_y)) > 0.4))
            if _stall_at is None or _moved:
                state["dl_far_stall_since"] = now
                state["dl_far_stall_x"] = me_cx
                state["dl_far_stall_y"] = me_cy
            elif now - float(_stall_at) >= 2.0:
                _escape_dir = "right" if x_error < 0 else "left"
                log(f"[双层挂机] 抓绳水平误差 {x_error:+.1f}px 且 2s 无位移，"
                    f"按 {_escape_dir}+跳跃 脱离后重选入口")
                _dl_release_dirs(state)
                state["dl_on_rope"] = False
                try:
                    _dl_dir_down(state, _escape_dir)
                    _dl_jump(state, grab=True)
                finally:
                    _dl_dir_up(state, _escape_dir)
                    _dl_release_dirs(state)
                state["dl_jump_cooldown_until"] = now + 0.8
                _dl_clear_transient(state)
                state["dl_phase"] = "IDLE"
                state["dl_no_monster_since"] = None
                state["dl_rm_missing_since"] = None
                state["dl_grab_fail_since"] = None
                state["dl_grab_start_y"] = None
                state["dl_switch_from_y"] = None
                state["dl_far_stall_since"] = None
                return
        else:
            state["dl_far_stall_since"] = None

        # 抓绳把「是否已上绳」与「是否起跳」解耦，避免绕绳转圈：
        #   on_rope（维护用）：几何 Y 落在绳段内即视为已抓绳，只按 up 爬，
        #                      绝不按跳、绝不左右动，X 微小抖动不影响。
        #   起跳：没上绳就朝绳修正 X + 按住 up，冷却到了就跳（不卡 X 精度，
        #         否则小地图抖动会让起跳几乎永不发生）。
        # 几何在绳段内还不够，X 也要贴近（否则绳旁按 up 不动会被当成已抓绳）
        # SKILL 绳锚定：已落在绳段内且 X 误差 <= 锚定带时，把“判定用误差”当作 0。
        # 黄菱形与绳子存在 1~2px 系统偏差 + 视觉抖动，严格比 2px 会反复闪断，
        # 导致 confirm/rose_n 计数被打断、永远锁不上绳（实测的“原地跳”）。
        _anchor_ok = (rope_region == "climbing"
                      and abs(x_error) <= _climb_x_tol)
        climbing_now = _anchor_ok
        seq = getattr(mm, "seq", None)

        # 爬绳粘性锁（滞回）+ 防误触：
        #   1) 单帧检测抖动（me_cy 偶发落到绳段内）不能锁死——必须连续
        #      confirm_frames 个新小地图帧都判定 climbing 才锁定，避免角色
        #      明明在下层平台（me_cy=46.5）却因一帧抖到 43.5 被锁 25s 死循环。
        #   2) 锁定后只按 up、绝不跳、不动左右；仅两种情况解锁恢复起跳抓绳：
        #        a. 爬到顶进入 ALIGN（退出 phase，下面复位）；
        #        b. 确认真掉回下层：rope_region=="below" 持续超过宽限时间。
        #      注意 above（接近顶端、me_cy<top_y）不算脱离——那是快到顶了，
        #      让它正常爬到 ALIGN；脱离判定用 rope_region 而非 me_cy>bot_y+margin，
        #      避免下层平台 me_cy 恰好卡在边界（46.5 vs bot_y+3=46.5）永不解锁。
        confirm_frames = max(1, int(CONFIG.get("dual_layer_climb_confirm_frames", 1)))
        dismount_grace = float(CONFIG.get("dual_layer_dismount_grace_s", 1.0))
        grab_settle = float(CONFIG.get("dual_layer_grab_settle_s", 0.6))
        # 抓绳失败退避参数：连续 N 次"抓住又掉"后横移退避，退避 M 次仍失败则拉黑绳子换入口
        backoff_after = max(1, int(CONFIG.get("dual_layer_grab_backoff_after", 3)))
        max_backoffs = max(0, int(CONFIG.get("dual_layer_grab_max_backoffs", 2)))
        backoff_s = float(CONFIG.get("dual_layer_grab_backoff_s", 1.2))

        if climbing_now and seq is not None and seq != state.get("dl_climb_last_seq"):
            state["dl_climb_confirm"] = int(state.get("dl_climb_confirm") or 0) + 1
            state["dl_climb_last_seq"] = seq
        elif not climbing_now:
            state["dl_climb_confirm"] = 0
            state["dl_climb_last_seq"] = None

        # 排除"跳跃抛物线假抓绳"：
        #   起跳后黄菱形会一路升到抛物线顶点（小地图上约升 6-7px），途中必然穿过
        #   绳子 Y 区间。若单帧满足"Y 上升 ≥1px"就判抓到，会停止起跳、只按 up，
        #   结果只是普通跳落回平台，dismount_grace 后再判"脱离"又跳——原地跳死循环。
        #   因此要求：①距上次起跳已过 grab_settle；②Y 比起跳点确实上升 ≥6px
        #   （超过普通跳跃弧度）；③连续 grab_rose_frames 个新小地图帧都保持在该
        #   阈值之上且判定 climbing，不回落，才锁定。
        last_jump_at = float(state.get("dl_last_jump_at") or 0.0)
        jump_from_y = state.get("dl_jump_from_y")
        grab_settled = (last_jump_at <= 0.0) or (now - last_jump_at >= grab_settle)
        _rise_mag = int(CONFIG.get("dual_layer_minimap_mag", 4))
        grab_rise_px = (float(CONFIG.get("dual_layer_grab_world_rise_px", 40))
                        / float(2 ** _rise_mag))
        grab_rise_px = max(1.5, grab_rise_px)
        grab_rose_need = max(1, int(CONFIG.get("dual_layer_grab_rose_frames", 2)))
        # 外层模型姿态：配置里“中间”= 爬绳动作。TTL 内报过中间且持续 0.2s，
        # 只要小地图在绳段附近（不要求精确 2px、不要求上升量）就直接锁绳。
        _outer_ttl = float(CONFIG.get("realme_facing_ttl_s", 1.5))
        _outer_rope = (
            state.get("realme_facing_model") == "middle"
            and now - float(state.get("realme_facing_model_at") or 0.0) <= _outer_ttl)
        if _outer_rope:
            if state.get("dl_outer_mid_since") is None:
                state["dl_outer_mid_since"] = now
            # 本次抓绳开始后（已起跳或已锁绳）只要报过"中间"就记下。
            # 小地图上升锁绳的路径常常在锁绳前就报过中间，若只认锁绳之后，
            # 到顶判定永远起不来，表现为"realme 已切走但脚本还在等 Y"。
            if (state.get("dl_climb_latched")
                    or str(state.get("dl_phase") or "") == "JUMP_SWITCH_DOWN"):
                state["dl_climb_saw_mid"] = True
        else:
            state["dl_outer_mid_since"] = None
        _outer_ready = (
            _outer_rope
            and now - float(state.get("dl_outer_mid_since") or now) >= 0.2
            and rope_region in ("climbing", "above")
            and abs(x_error) <= arrive_px)
        # 没有起跳基准（没真正跳过）不算上升，避免绳底几何误判为已抓绳
        grab_rose = (jump_from_y is not None
                     and me_cy <= float(jump_from_y) - grab_rise_px)
        # 连续帧计数：只在新小地图帧（seq 变化）上累计，且必须 climbing + 升够
        if climbing_now and grab_rose and seq is not None and seq != state.get("dl_grab_rose_last_seq"):
            state["dl_grab_rose_confirm"] = int(state.get("dl_grab_rose_confirm") or 0) + 1
            state["dl_grab_rose_last_seq"] = seq
        elif not (climbing_now and grab_rose):
            state["dl_grab_rose_confirm"] = 0
            state["dl_grab_rose_last_seq"] = None

        # 抓绳诊断：未锁绳时每 0.5s 打一行，直接看出卡在哪个条件。
        # 排查完可以从这里删掉，不影响任何判定。
        if (not state.get("dl_climb_latched")
                and seq is not None
                and seq != state.get("dl_grab_diag_seq")
                and now - float(state.get("dl_grab_diag_at") or 0.0) >= 0.5):
            state["dl_grab_diag_seq"] = seq
            state["dl_grab_diag_at"] = now
            _from_txt = ("%.1f" % float(jump_from_y)
                         if jump_from_y is not None else "无")
            _rise_txt = ("%.1f" % (float(jump_from_y) - me_cy)
                         if jump_from_y is not None else "-")
            _diag(f"[双层挂机] 抓绳诊断：region={rope_region} "
                  f"err={x_error:+.1f} x_ok={int(bool(_climb_x_ok))} "
                  f"anchor={int(bool(_anchor_ok))} "
                  f"me_cy={me_cy:.1f} from_y={_from_txt} rise={_rise_txt} "
                  f"rose={int(bool(grab_rose))} "
                  f"confirm={int(state.get('dl_climb_confirm') or 0)}/"
                  f"{confirm_frames} rose_n={int(state.get('dl_grab_rose_confirm') or 0)}/"
                  f"{grab_rose_need}")

        _lock_by_map = (
            int(state.get("dl_climb_confirm") or 0) >= confirm_frames
            and grab_settled
            and int(state.get("dl_grab_rose_confirm") or 0) >= grab_rose_need)
        if (not state.get("dl_climb_latched")
                and (_lock_by_map or _outer_ready)):
            log(f"[双层挂机] 已抓住绳子（"
                f"{'外层姿态=中间' if _outer_ready else '小地图上升'}），"
                f"锁定只按 up 不跳（me_cy={me_cy:.1f}）")
            state["dl_climb_latched"] = True
            state["dl_climb_seen_x"] = me_cx      # 爬绳 X 基准：用于识别"被撞下绳"
            state["dl_climb_off_since"] = None
            state["dl_last_jump_at"] = 0.0
            state["dl_jump_from_y"] = None
            state["dl_grab_dir"] = None
            state["dl_grab_rose_confirm"] = 0
            state["dl_grab_rose_last_seq"] = None
            # 注意：不在此处清零 dl_grab_cycle（抓住后立刻掉绳需累计至退避/拉黑，仅在爬到顶确认时清零）
            # 刚锁绳时重置爬绳停滞计时：否则会把“还没抓住时在绳底等待”的时间
            # 算进来，出现“明明刚抓住，2s 后就被判停滞并改向下跳”。
            state["dl_rope_still_since"] = now
            state["dl_rope_still_y"] = me_cy
            state["dl_top_reach_since"] = None
        elif state.get("dl_climb_latched"):
            if _outer_rope:
                # 外层模型仍报“中间”（爬绳姿态）：小地图 Y 抖动不算脱离
                state["dl_climb_off_since"] = None
            elif rope_region == "below":    # 掉回下层平台才累计脱离
                if state.get("dl_climb_off_since") is None:
                    state["dl_climb_off_since"] = now
                elif now - state["dl_climb_off_since"] >= dismount_grace:
                    log(f"[双层挂机] 确认已脱离绳子，恢复起跳抓绳（me_cy={me_cy:.1f}）")
                    state["dl_climb_latched"] = False
                    state["dl_climb_off_since"] = None
                    state["dl_climb_confirm"] = 0
                    state["dl_climb_last_seq"] = None
                    state["dl_grab_rose_confirm"] = 0
                    state["dl_grab_rose_last_seq"] = None
                    # 计数一次"抓住又掉"的失败循环；达到阈值先横移退避，退避次数
                    # 用尽仍失败则拉黑当前绳子回 IDLE 换入口（瞬移点/另一根绳），
                    # 不再原地空转到 25s 超时。
                    state["dl_grab_cycle"] = int(state.get("dl_grab_cycle") or 0) + 1
                    if int(state["dl_grab_cycle"]) >= backoff_after:
                        bc = int(state.get("dl_grab_backoff_count") or 0) + 1
                        state["dl_grab_backoff_count"] = bc
                        state["dl_grab_cycle"] = 0
                        if bc > max_backoffs:
                            if (rope_x is not None and top_y is not None
                                    and bot_y is not None):
                                rkey = (round(float(rope_x), 1),
                                        round(float(top_y), 1),
                                        round(float(bot_y), 1))
                                block_s = _rand_s(
                                    CONFIG.get("dual_layer_tp_block_s", 20.0), 20.0)
                                state.setdefault("dl_rope_blocked", {})[rkey] = (
                                    now + block_s)
                            log("[双层挂机] 抓绳多次失败（退避仍无效），"
                                "拉黑当前绳子回 IDLE 换入口")
                            _dl_release_dirs(state)
                            _dl_clear_transient(state)
                            state["dl_phase"] = "IDLE"
                            state["dl_no_monster_since"] = None
                            state["dl_jump_cooldown_until"] = 0.0
                            state["dl_grab_fail_since"] = None
                            state["dl_grab_start_y"] = None
                            state["dl_grab_cycle"] = 0
                            state["dl_grab_backoff_count"] = 0
                            state["dl_grab_backoff_until"] = 0.0
                            state["dl_grab_rope_key"] = None
                            state["dl_climb_off_since"] = None
                            return
                        state["dl_grab_backoff_until"] = now + backoff_s
                        log(f"[双层挂机] 抓绳连续 {backoff_after} 次未成功，"
                            f"横移退避 {backoff_s:.1f}s 后重试")
            else:
                # climbing 中 / above（接近顶端）：不算脱离，清零计时
                state["dl_climb_off_since"] = None

        # 抓绳延迟补偿：小地图/识别链路约有 0.1s 滞后，直接拿当前 X 判方向会
        # “按过头”——按到误差为 0 时角色其实已经冲过绳子。用最近 0.5s 的 X
        # 轨迹估水平速度，预测滞后之后的 X 再判断方向与起跳时机。
        _lag = float(CONFIG.get("dual_layer_obs_lag_s", 0.115)) + _mm_frame_dt
        _lag = min(0.40, _lag)
        _hist = list(state.get("dl_cx_hist") or [])
        _hist.append((now, me_cx))
        while len(_hist) > 2 and now - float(_hist[0][0]) > 0.5:
            _hist.pop(0)
        state["dl_cx_hist"] = _hist[-8:]
        _vx = 0.0
        if len(_hist) >= 2:
            _dt = now - float(_hist[0][0])
            if _dt >= 0.06:
                _vx = max(-80.0, min(80.0,
                                     (me_cx - float(_hist[0][1])) / _dt))
        _pred_x_error = (None if rope_x is None
                         else (me_cx + _vx * _lag) - rope_x)

        on_rope = climbing_now or bool(state.get("dl_climb_latched"))

        if on_rope:
            # 已抓绳：只按住 up 向上爬，不按跳、不动左右。
            _dl_dir_down(state, "up")
            _dl_dir_up(state, "left")
            _dl_dir_up(state, "right")
            _dl_dir_up(state, "down")
            state["dl_grab_fail_since"] = None
            state["dl_grab_start_y"] = None
        else:
            # 没上绳：持续朝绳子 X 修正 + 按住 up，冷却到了就跳。
            # 起跳不要求 X 精确居中：曾加过「连续 2 帧 ≤2.5px 才跳」，但小地图 X
            # 抖动会让该条件几乎永不满足 → 根本不跳 → 抓不到绳。on_rope 已与 X
            # 解耦（宽容差），上绳后 X 抖动不会被推下绳，放开起跳门槛不会回到绕绳转圈。
            # 水平修正：没上绳时一直朝绳推；死区内沿用上一次方向（滞回），
            # 不要松开左右键——否则“误差很小→松开左右→原地跳”，永远够不到绳子。
            # 抓绳失败退避：连续多次"抓住又掉"后，先朝远离绳子的方向横移一段，
            # 再重新对齐起跳（退避期间不跳、不计抓绳超时），避免同一 X 反复原地跳。
            if now < float(state.get("dl_grab_backoff_until") or 0.0):
                away = "right" if x_error >= 0 else "left"   # 远离绳子：与误差同号
                _dl_dir_down(state, away)
                _dl_dir_up(state, "left" if away == "right" else "right")
                _dl_dir_down(state, "up")
                _dl_dir_up(state, "down")
                state["dl_grab_fail_since"] = now   # 退避期间不计入 6s 抓绳超时
                state["dl_grab_start_y"] = me_cy
                return
            # === 起跳对齐（方案1+2）===
            # 起跳点必须已对齐绳子(|err|<=sweet_max)：跳起来 X 就在绳上，才能满足
            # climbing 判定、累加 confirm 锁绳。若在 4~6px 处起跳，角色静止不横移，
            # 跳起来 X 仍差 4~6px → x_ok=0 → 永远不算 climbing（实测 0 次抓住）。
            # 方案2：对齐区外【持续朝绳推、不松手】，一直靠近到对齐区，绝不停在远处。
            # 方案C：方向用实测 x_error + 对齐区边界滞回，避免边界翻方向。
            sweet_max = float(CONFIG.get("dual_layer_jump_sweet_max_px", 0.6))
            _hyst = float(CONFIG.get("dual_layer_sweet_hysteresis_px", 0.3))
            # SKILL（_eff_wx）：起跳判定用“滞后补偿后的 X”，否则按到误差为 0 时
            # 角色其实已经冲过绳子。已锚定（贴绳）时直接用 0；否则用预测值并 clamp
            # ±2px，避免速度估计噪声把判定拉飞。方向选择仍用原始误差（见下）。
            if _anchor_ok:
                _xerr = 0.0
            elif _pred_x_error is not None:
                _xerr = max(-2.0, min(2.0, float(_pred_x_error)))
            else:
                _xerr = x_error
            _dir_err = x_error
            _aerr = abs(_xerr)
            _zone = state.get("dl_sweet_zone")
            if _zone == "sweet":
                # 已对齐：只有明显偏离(越过上界+滞回)才离开，避免边界抖动
                if _aerr > sweet_max + _hyst:
                    _zone = "far"
            elif _zone == "far":
                if _aerr <= sweet_max:
                    _zone = "sweet"
            else:
                _zone = "sweet" if _aerr <= sweet_max else "far"
            state["dl_sweet_zone"] = _zone

            # 松手/推绳只看"原始误差"：锚定会把 _xerr 当 0，若用它判断，
            # 2~3px 就会提前松手，最后 1~2px 没人推，起跳点永远偏。
            # 但小地图/串口/按键都有延迟：等"看到的误差"到 1.5px 时，人其实已经
            # 冲过绳子了（表现为"走到绳右边才按反方向"）。所以按 vx 做滞后补偿：
            # 判定用的误差 = 当前误差 + vx * lag，提前松手/反向刹车。
            _mag = int(CONFIG.get("dual_layer_minimap_mag", 4))
            _wpp = float(2 ** _mag)                      # 世界像素/小地图像素
            # 抓绳判定半宽（世界px）→ 小地图像素；不同地图 mag 不同，阈值自动跟着变
            _near_px = float(CONFIG.get("dual_layer_grab_world_px", 12.5)) / _wpp
            _near_px = max(0.5, min(2.0, _near_px))
            # 方向跳档：预测偏差在 near ~ dir 之间时，带方向起跳（mag4 ≈1.5px）
            _dir_px = float(CONFIG.get("dual_layer_jump_dir_world_px", 24)) / _wpp
            _dir_px = max(_near_px, min(4.0, _dir_px))
            # 帧率自适应窗口：11FPS 时一帧位移可能跨过整个窗口，near 至少要覆盖
            # 半帧位移（上限 dir_px），否则状态机永远采不到"已对齐"那一帧。
            _frame_move = abs(_vx) * _mm_frame_dt
            if _frame_move > _near_px:
                _near_px = min(_dir_px, _frame_move * 0.75)
            _lag = float(CONFIG.get("dual_layer_jump_lag_s", 0.115)) + _mm_frame_dt
            _lag = min(0.40, _lag)
            _lead_max = max(1.5, _dir_px)          # 补偿量限幅
            _lead = max(-_lead_max, min(_lead_max, _vx * _lag))
            _eff_err = x_error + _lead
            _near = abs(_eff_err) <= _near_px      # 原地跳档（≤0.8px@mag4）
            _dir_in = abs(_eff_err) <= _dir_px     # 方向跳档（≤1.5px@mag4）
            if _near:
                # ≤0.8px：松手、原地起跳，不补方向
                state["dl_grab_dir"] = None
            elif _dir_in:
                # 0.8~1.5px：方向起跳，跳的瞬间补方向 tap，不等静置
                state["dl_grab_dir"] = None
            else:
                # >1.5px：继续朝预测位置推（预测已过冲时自动反向刹车）
                state["dl_grab_dir"] = "left" if _eff_err >= 0 else "right"

            # 方案A：起跳方向门控。只有"速度朝绳（vx 与误差异号）"或"接近静止
            # （|vx|<=vx_tol）"才允许起跳；仍在朝远离绳方向高速移动时不起跳，
            # 否则起跳必然朝反方向飞离绳子（日志：旧逻辑 64% 甜区起跳是背离方向）。
            _vx_tol = float(CONFIG.get("dual_layer_jump_vx_tol_px_s", 2.5))
            _vx_toward = (abs(_vx) <= _vx_tol) or (_dir_err * _vx < 0)

            # 起跳触发条件：甜区内 或 甜区外停留超时兜底
            _in_sweet = (_zone == "sweet")
            if _in_sweet:
                state["dl_outside_sweet_since"] = None   # 在甜区，重置"在外面多久"计时
            elif state.get("dl_outside_sweet_since") is None:
                state["dl_outside_sweet_since"] = now     # 刚走到甜区外，开始计时
            _sweet_timeout = float(CONFIG.get("dual_layer_jump_sweet_timeout_s", 1.5))
            _jump_overdue = (state.get("dl_outside_sweet_since") is not None
                             and now - float(state["dl_outside_sweet_since"]) >= _sweet_timeout)

            # 方案B：超时兜底但仍在高速背离绳 → 先强制松手刹车。刹车用独立计时
            # （dl_force_brake_at，不受方向键恢复影响），满 force_settle 后无论 vx
            # 都硬跳一次——否则 near 区一"背离"就被强制松手、速度一降又恢复方向键，
            # 会在"刹车↔按方向"之间无限摇摆、永远不跳。
            _brake_at = state.get("dl_force_brake_at")
            if _jump_overdue and not _vx_toward:
                if _brake_at is None:
                    state["dl_force_brake_at"] = now
                    _brake_at = now
            else:
                state["dl_force_brake_at"] = None
                _brake_at = None
            _force_settle = float(CONFIG.get("dual_layer_jump_force_settle_s", 0.3))
            _braking = (_brake_at is not None
                        and now - float(_brake_at) < _force_settle)
            if _braking:
                state["dl_grab_dir"] = None      # 刹车中：强制松手减小横向惯性

            # 按 up 的条件：已锁绳 / X 对齐(贴绳可向上滑) / 在甜区内(准备起跳蓄力)。
            # X 没对齐且在横向退避时不按 up，避免角色在地面被持续往上推、走出地图
            # （旧版贴绳 |err|<=0.1 时按 up 是沿绳爬；甜点退到 4~6px 没抓住时按 up
            #  是在地面走，实测把角色推出当前地图，realme 检掉到 0%）。
            _hold_up = (state.get("dl_climb_latched")
                        or _climb_x_ok
                        or _in_sweet
                        or now < float(state.get("dl_jump_up_until") or 0.0))
            grab_dir = state.get("dl_grab_dir")
            if grab_dir in ("left", "right"):
                _dl_dir_down(state, grab_dir)
                _dl_dir_up(state, "right" if grab_dir == "left" else "left")
            else:
                _dl_dir_up(state, "left")
                _dl_dir_up(state, "right")
            if _hold_up:
                _dl_dir_down(state, "up")
            else:
                _dl_dir_up(state, "up")
            _dl_dir_up(state, "down")

            # 方案B：松手静置计时（仅持续松手时累加），供起跳前等惯性衰减。
            if grab_dir is None:
                if state.get("dl_sweet_hold_since") is None:
                    state["dl_sweet_hold_since"] = now
                _hold_s = now - float(state["dl_sweet_hold_since"])
            else:
                state["dl_sweet_hold_since"] = None
                _hold_s = 0.0

            # 起跳放行：
            #   甜区：松手 >= settle 且 速度不背离绳（A+B 双重门控）；
            #   超时兜底：刹车满 force_settle（_braking=False）后硬跳。
            _settle = float(CONFIG.get("dual_layer_jump_settle_s", 0.15))
            # 两档起跳（都用滞后补偿后的 _eff_err）：
            #   原地跳：|判定X| <= near，松手静置 >= settle 且速度不背离；
            #   方向跳：near < |判定X| <= dir，立即带方向起跳，不等静置。
            _can_jump = ((_near and _hold_s >= _settle and _vx_toward)
                         or (_dir_in and not _near)
                         or (_jump_overdue and not _braking
                             and abs(_eff_err) <= max(_dir_px, 1.25)))
            if (now >= state.get("dl_jump_cooldown_until", 0)
                    and _can_jump):
                state["dl_jump_from_y"] = me_cy          # 记录起跳前 Y，用于判断是否真上升
                # 诊断：起跳后 1s 内逐帧打印 me/rise/rope_top/rope_bot
                state["dl_dbg_jump_y0"] = me_cy
                state["dl_dbg_jump_t0"] = now
                state["dl_dbg_jump_until"] = now + 1.0
                state["dl_last_jump_at"] = now
                # 起跳后 150ms 内保持按上：刚离地时还没贴到绳，提前松开会掉回去
                state["dl_jump_up_until"] = now + 0.15
                state["dl_outside_sweet_since"] = None   # 起跳后重置"在甜区外"计时
                state["dl_force_brake_at"] = None        # 起跳后清刹车计时
                # SKILL 原子组合键：起跳这一下必须带“上”，否则是无方向空跳（抓不到绳）。
                # 甜区内 up 本来就按着；far 区/刹车中 up 是松的，这里补按一下，
                # 下一帧按 _hold_up 重算会自动松开，不会长时间按住把角色推出地图。
                if "up" not in state.get("dl_dirs", set()):
                    _dl_dir_down(state, "up")
                # 贴绳（_near）直接"上+跳"，不补方向；只有超时兜底、误差仍 >近阈值
                # 时才补一个朝绳的方向短 tap（与跳键按住时长重叠）。
                _tap_dir = grab_dir
                _tap_added = False
                try:
                    if _tap_dir is None and not _near:
                        _tap_dir = "left" if _eff_err >= 0 else "right"
                        _dl_dir_down(state, _tap_dir)
                        _tap_added = True
                    _dl_jump(state, grab=True)
                finally:
                    if _tap_added:
                        _dl_dir_up(state, _tap_dir)
                cool = _rand_s(CONFIG["dual_layer_jump_cooldown_s"])
                # 冷却不少于 grab_settle：保证起跳后有足够时间观察是否真的抓住绳子
                state["dl_jump_cooldown_until"] = now + max(cool, grab_settle)
                # 可见诊断（节流 0.8s）：确认起跳确实发生、当前 X 误差与 Y。
                if now - float(state.get("dl_jump_log_at") or 0.0) >= 0.8:
                    _sweet_txt = ("近跳" if _near
                                  else ("方向跳" if _dir_in
                                        else f"强制(超时{_sweet_timeout:.1f}s)"))
                    # vxdir 便于验证方向门控：朝绳/静止=方向正确，背离=被拦下过
                    _vxdir_txt = ("静止" if abs(_vx) <= _vx_tol
                                  else ("朝绳" if _dir_err * _vx < 0 else "背离"))
                    log(f"[双层挂机] 起跳抓绳[{_sweet_txt}]：me_cx={me_cx:.1f} "
                        f"rope_x={rope_x:.1f} 误差={x_error:+.1f}px "
                        f"补偿={_lead:+.1f}px 判定X={_eff_err:+.1f}px "
                        f"near={_near_px:.2f}(mag{_mag}) "
                        f"fps={_mm_fps:.1f} lag={_lag:.2f}s "
                        f"vx={_vx:+.1f} vxdir={_vxdir_txt} "
                        f"zone={_zone} hold={_hold_s:.2f}s me_cy={me_cy:.1f}")
                    state["dl_jump_log_at"] = now

            # 抓绳失败兜底：长时间上不去且 Y 无上升 → 放弃本次切层回 IDLE，
            # 让寻怪/打怪接管，避免卡在切层 25s 无视怪物。
            grab_to = _jit_s(state, "grab_timeout",
                             CONFIG.get("dual_layer_grab_timeout_s", 6.0), 6.0,
                             seed=state.get("dl_grab_fail_since"))
            if state.get("dl_grab_fail_since") is None:
                state["dl_grab_fail_since"] = now
                state["dl_grab_start_y"] = me_cy
            elif (now - state["dl_grab_fail_since"] >= grab_to
                  and me_cy >= float(state.get("dl_grab_start_y") or me_cy) - 0.5):
                # 抓绳失败统一计数（包括“从未锁绳”）：连续失败先横移退避换落点，
                # 退避次数用尽再拉黑该绳，避免每 4s 原地重试同一根绳。
                state["dl_grab_cycle"] = int(state.get("dl_grab_cycle") or 0) + 1
                _do_backoff = False
                _do_block = False
                if int(state["dl_grab_cycle"]) >= backoff_after:
                    _bc = int(state.get("dl_grab_backoff_count") or 0) + 1
                    state["dl_grab_backoff_count"] = _bc
                    state["dl_grab_cycle"] = 0
                    if _bc > max_backoffs:
                        _do_block = True
                    else:
                        _do_backoff = True
                log(f"[双层挂机] 抓绳 {grab_to:.0f}s 未成功（me_cy 无上升）"
                    + ("，拉黑该绳回 IDLE" if _do_block else
                       ("，横移退避后重试" if _do_backoff else "，回 IDLE")))
                _dl_release_dirs(state)
                _dl_clear_transient(state)
                state["dl_phase"] = "IDLE"
                state["dl_no_monster_since"] = None
                state["dl_jump_cooldown_until"] = 0.0
                state["dl_x_align_count"] = 0
                state["dl_x_align_seq"] = None
                state["dl_grab_fail_since"] = None
                state["dl_grab_start_y"] = None
                state["dl_climb_off_since"] = None
                state["dl_grab_rose_confirm"] = 0
                state["dl_grab_rose_last_seq"] = None
                state["dl_switch_from_y"] = None
                state["dl_jump_from_y"] = None
                if _do_block:
                    if (rope_x is not None and top_y is not None
                            and bot_y is not None):
                        _rkey_s = (round(float(rope_x), 1),
                                   round(float(top_y), 1),
                                   round(float(bot_y), 1))
                        _block_s = _rand_s(
                            CONFIG.get("dual_layer_tp_block_s", 12.0), 12.0)
                        state.setdefault("dl_rope_blocked", {})[_rkey_s] = (
                            now + _block_s)
                    state["dl_grab_cycle"] = 0
                    state["dl_grab_backoff_count"] = 0
                    state["dl_grab_backoff_until"] = 0.0
                    state["dl_grab_rope_key"] = None
                elif _do_backoff:
                    state["dl_grab_backoff_until"] = now + backoff_s
                else:
                    state["dl_grab_backoff_until"] = 0.0
                return

        # 爬绳中被撞下绳：X 突然横移 → 立刻松开上键，不再按着 up 贴墙/走出地图。
        # 正常爬绳 X 几乎不动，只有被撞/掉绳才会单帧横移超过阈值。
        if state.get("dl_climb_latched"):
            _seen_x = state.get("dl_climb_seen_x")
            _xj_px = max(1.5, float(CONFIG.get(
                "dual_layer_climb_x_jump_world_px", 40.0))
                / (2.0 ** int(CONFIG.get("dual_layer_minimap_mag", 4))))
            if (_seen_x is not None
                    and abs(me_cx - float(_seen_x)) > _xj_px):
                log(f"[双层挂机] 爬绳中 X 突变（{float(_seen_x):.1f}→{me_cx:.1f}"
                    f"，阈值 {_xj_px:.1f}px），判定被撞下绳，松开上键")
                _dl_release_dirs(state)
                _dl_clear_transient(state)
                state["dl_climb_seen_x"] = None
                state["dl_climb_confirm"] = 0
                state["dl_climb_last_seq"] = None
                state["dl_grab_rose_confirm"] = 0
                state["dl_grab_rose_last_seq"] = None
                state["dl_grab_cycle"] = 0
                state["dl_rope_still_since"] = None
                state["dl_rope_still_y"] = None
                state["dl_jump_cooldown_until"] = now + 0.4
                state["dl_phase"] = "IDLE"
                state["dl_phase_enter_at"] = now
                return
            state["dl_climb_seen_x"] = (me_cx if _seen_x is None
                                        else 0.7 * float(_seen_x) + 0.3 * me_cx)

        # 爬绳停滞逃生：按住 up 但 Y 连续不动 → 判定爬绳无效，改向下 下+跳
        rope_stall_s = _jit_s(state, "rope_stall",
                              CONFIG.get("dual_layer_rope_stall_s", 2.0), 2.0,
                              seed=state.get("dl_rope_still_since"))
        if on_rope:
            _still_y = state.get("dl_rope_still_y")
            if (_still_y is None
                    or abs(me_cy - float(_still_y)) >= 1.0):
                state["dl_rope_still_since"] = now
                state["dl_rope_still_y"] = me_cy
                state["dl_rope_stall_recover_n"] = 0
            elif now - float(state.get("dl_rope_still_since") or now) >= rope_stall_s:
                # 姿态仍是"中间"（或暂时没有新的姿态结果）时，说明人还挂在绳上，
                # 只是这一刻没有位移：继续按住 up 并重发一次，不松键、不拉黑。
                # 只有姿态明确变成非中间，才松上键走下面原有的失败处理。
                _pose_ttl = float(CONFIG.get("realme_facing_ttl_s", 1.5))
                _pose_age = now - float(state.get("realme_facing_model_at") or 0.0)
                _pose_fresh = (state.get("realme_facing_model") is not None
                               and _pose_age <= _pose_ttl)
                _pose_mid = bool(_pose_fresh
                                 and state.get("realme_facing_model") == "middle")
                if _pose_mid or not _pose_fresh:
                    _recover_n = int(state.get("dl_rope_stall_recover_n") or 0) + 1
                    state["dl_rope_stall_recover_n"] = _recover_n
                    _recover_max = max(1, int(CONFIG.get("multi_layer_rope_stall_recovers", 3)))
                    if _recover_n <= _recover_max:
                        _dl_dir_up(state, "up")
                        sleep(_human_hold_s(0.02, sigma=0.25))
                        _dl_dir_down(state, "up")
                        state["dl_rope_still_since"] = now
                        state["dl_rope_still_y"] = me_cy
                        if now - float(state.get("dl_rope_still_log_at") or 0.0) >= 2.0:
                            state["dl_rope_still_log_at"] = now
                            log(f"[双层挂机] 在绳上 Y 连续 {rope_stall_s:.0f}s 不动"
                                f"（me_cy={me_cy:.1f}，姿态="
                                f"{state.get('realme_facing_model') or '无'}"
                                f" age={_pose_age:.2f}s），姿态未变，重发 up "
                                f"（{_recover_n}/{_recover_max}）")
                        return
                    log(f"[双层挂机] 爬绳停滞已连续重发 up {_recover_max} 次仍无位移，"
                        "按爬绳失败处理，不再无限保持")
                else:
                    state["dl_rope_stall_recover_n"] = 0
                _up_stall = (mode == "multi_layer"
                             and str(state.get("ml_dir") or "down") == "up")
                # 在下层爬绳却上不去（日志里常见 me_cy≈36.5 反复假抓）：
                # 此时「下+跳」等于空转——层判定本来就是 lower，DROP_DOWN 第一帧
                # 就会判“已下到下层”回 IDLE，再重选同一根绳，形成死循环。
                # 所以统一拉黑该绳一段时间并回 IDLE，换入口或等冷却。
                _block_rope = _up_stall or (layer == "lower")
                log(f"[双层挂机] 在绳上 Y 连续 {rope_stall_s:.0f}s 不动"
                    f"（me_cy={me_cy:.1f}，姿态="
                    f"{state.get('realme_facing_model') or '无'}），姿态已改变，判定爬绳无效，"
                    + ("回 IDLE 换入口" if _up_stall else
                       ("拉黑当前绳子回 IDLE" if _block_rope else "改向下 下+跳")))
                _dl_release_dirs(state)
                state["dl_rope_still_since"] = None
                state["dl_rope_still_y"] = None
                state["dl_climb_latched"] = False
                state["dl_climb_confirm"] = 0
                state["dl_climb_last_seq"] = None
                state["dl_grab_rose_confirm"] = 0
                state["dl_grab_rose_last_seq"] = None
                state["dl_grab_cycle"] = 0
                state["dl_grab_backoff_count"] = 0
                state["dl_grab_backoff_until"] = 0.0
                state["dl_grab_rope_key"] = None
                state["dl_grab_fail_since"] = None
                state["dl_grab_start_y"] = None
                state["dl_drop_no_rope"] = True
                state["dl_prepare_first_y"] = me_cy
                state["dl_prepare_jumps"] = 0
                state["dl_prepare_down_at"] = None
                state["dl_drop_shift_until"] = None
                state["dl_drop_shift_dir"] = None
                state["dl_switch_from_y"] = me_cy
                state["dl_transition_dir"] = "down"
                state["dl_jump_cooldown_until"] = now + 0.3
                state["dl_stuck_first_y"] = None
                state["dl_stuck_first_at"] = None
                state["dl_phase_enter_at"] = now
                if _block_rope:
                    if (rope_x is not None and top_y is not None
                            and bot_y is not None):
                        _rkey = (round(float(rope_x), 1),
                                 round(float(top_y), 1),
                                 round(float(bot_y), 1))
                        _block_s = _rand_s(CONFIG.get("dual_layer_tp_block_s", 20.0), 20.0)
                        state.setdefault("dl_rope_blocked", {})[_rkey] = now + _block_s
                        log(f"[双层挂机] 拉黑绳子 X={rope_x:.1f} "
                            f"{_block_s:.0f}s，换其他入口")
                    _dl_clear_transient(state)
                    state["dl_phase"] = "IDLE"
                    state["dl_landed_at"] = None
                    state["dl_no_monster_since"] = None
                    state["dl_switch_from_y"] = None
                    state["dl_transition_dir"] = None
                    state["ml_pause_until"] = now + 1.0
                else:
                    state["dl_drop_from_layer"] = layer
                    state["dl_phase"] = "DROP_DOWN"
                return
        else:
            state["dl_rope_still_since"] = None
            state["dl_rope_still_y"] = None

        # 卡住检测：只记录，不补跳（在绳子上补跳 = 松手掉下去）
        if state.get("dl_stuck_first_at") is None:
            state["dl_stuck_first_y"] = me_cy
            state["dl_stuck_first_at"] = now
        elif now - state["dl_stuck_first_at"] >= stuck_y_window_s:
            if on_rope and abs(me_cy - state["dl_stuck_first_y"]) < stuck_y_min_px:
                log(f"[双层挂机] 在绳子上但 Y 不动（me_cy={me_cy:.1f}），保持按住 up 等待")
            state["dl_stuck_first_y"] = me_cy
            state["dl_stuck_first_at"] = now

        # 往上爬：到顶优先看外层姿态 —— 本次爬绳确实见过"中间"（爬绳姿态），
        # 随后"中间"消失（变为其他姿态）并持续 0.25s，即判到顶。
        # 若本次全程未识别到“中间”姿态（例如模型未标该类），兜底使用小地图
        # 绳顶几何（me_cy <= top_y + 1.5 持续 0.4s），避免永远无法脱离爬绳。
        _mid_ttl = float(CONFIG.get("realme_facing_ttl_s", 1.5))
        _mid_now = (
            state.get("realme_facing_model") == "middle"
            and now - float(state.get("realme_facing_model_at") or 0.0)
            <= _mid_ttl)
        # 爬绳诊断（10s 节流）：确认到顶判定卡在哪一环
        if (state.get("dl_climb_latched")
                and now - float(state.get("dl_climb_diag_at") or 0.0) >= 10.0):
            state["dl_climb_diag_at"] = now
            _diag(f"[双层挂机][诊断] 爬绳中 me_cy={me_cy:.1f} latched=1 "
                  f"saw_mid={int(bool(state.get('dl_climb_saw_mid')))} "
                  f"姿态={state.get('realme_facing_model') or '无'} "
                  f"age={now - float(state.get('realme_facing_model_at') or 0.0):.2f}s "
                  f"mid_now={int(bool(_mid_now))}")
        if (state.get("dl_climb_latched") and state.get("dl_climb_saw_mid")
                and not _mid_now):
            if state.get("dl_mid_off_since") is None:
                state["dl_mid_off_since"] = now
        else:
            state["dl_mid_off_since"] = None
        _reached_top_by_pose = bool(
            state.get("dl_climb_latched") and state.get("dl_climb_saw_mid")
            and state.get("dl_mid_off_since") is not None
            and now - float(state["dl_mid_off_since"]) >= 0.25)
        _reached_top_by_map = False
        if (state.get("dl_climb_latched") and not state.get("dl_climb_saw_mid")
                and top_y is not None and me_cy <= float(top_y) + 1.5):
            if state.get("dl_top_reach_since") is None:
                state["dl_top_reach_since"] = now
            elif now - float(state["dl_top_reach_since"]) >= 0.4:
                _reached_top_by_map = True
        else:
            state["dl_top_reach_since"] = None
        if _reached_top_by_pose or _reached_top_by_map:
            if _reached_top_by_pose:
                log(f"[双层挂机] 往上爬：外层姿态从中间切成其他"
                    f"（已离开中间 {now - float(state['dl_mid_off_since']):.2f}s），"
                    f"判定到顶（me_cy={me_cy:.1f}），对齐等待稳定")
            else:
                log(f"[双层挂机] 往上爬：未检测到中间姿态，小地图抵达绳顶"
                    f"（me_cy={me_cy:.1f} <= top_y={float(top_y):.1f}+1.5 持续 0.4s），"
                    f"兜底判定到顶，对齐等待稳定")
            _dl_release_dirs(state)
            state["dl_y_stable_count"] = 0
            state["dl_last_rm_y"] = None
            state["dl_jump_cooldown_until"] = 0.0
            state["dl_climb_latched"] = False
            state["dl_climb_off_since"] = None
            state["dl_mid_off_since"] = None
            state["dl_top_reach_since"] = None
            state["dl_climb_confirm"] = 0
            state["dl_climb_last_seq"] = None
            state["dl_grab_rose_confirm"] = 0
            state["dl_grab_rose_last_seq"] = None
            state["dl_grab_cycle"] = 0
            state["dl_grab_backoff_count"] = 0
            state["dl_grab_backoff_until"] = 0.0
            state["dl_grab_rope_key"] = None
            state["dl_transition_dir"] = "up"     # 本次是下层→上层（爬绳）
            state.pop("dl_align_samples", None)    # 新一次切层，别复用上一轮稳定样本
            state["dl_align_mid_clear"] = 0
            state["dl_align_mid_seq"] = None
            state["dl_phase"] = "ALIGN"
            state["dl_phase_enter_at"] = now
        return

    # ============================================================
    # ALIGN: 对齐阶段，等黄菱形 Y 稳定
    # ============================================================
    if phase == "ALIGN":
        # ALIGN 超时兜底
        if now - enter_at > align_timeout_s:
            log(f"[双层挂机] ALIGN 超过 {align_timeout_s:.0f}s，强制结束回 IDLE")
            _fail_kind = ("drop" if state.get("dl_transition_dir") == "down"
                          else ("tp" if isinstance(state.get("dl_tp_target"), dict)
                                else "rope"))
            _failed_connector = _dl_block_failed_connector(state, _fail_kind, now)
            if _failed_connector:
                log(f"[双层挂机] ALIGN 未完成，{_failed_connector}")
            _dl_release_dirs(state)
            _z_release(state, "双层挂机：ALIGN 超时")
            _dl_clear_transient(state)
            state["dl_y_stable_count"] = 0
            state["dl_last_rm_y"] = None
            state["dl_align_samples"] = []
            state["dl_switch_from_y"] = None
            state["dl_transition_dir"] = None
            state["dl_drop_used"] = None
            state["dl_no_monster_since"] = None
            state["dl_phase"] = "IDLE"
            state["dl_phase_enter_at"] = now
            return

        # 切层后的稳定等待：只有攻击范围内确实有怪才按住攻击键，避免无怪空打
        if not state.get("jc_suppress"):
            try:
                _align_has = bool(_attack_probe(snap, state, mm, False)[0])
            except Exception:
                _align_has = False
            if _align_has:
                _attack_key_hold(state)
            else:
                _z_release(state, "双层挂机：ALIGN 无怪")

        # 仅新的小地图识别帧进入稳定窗口；同一快照重复轮询不计帧。
        # 稳定性按整个时间窗的 Y 极差判断，避免持续同向漂移被误判为稳定。
        needed = max(1, int(CONFIG.get("dual_layer_y_stable_frames", 3)))
        window_s = max(0.0, _jit_s(state, "y_stable",
                                   CONFIG.get("dual_layer_y_stable_window_s", 0.6),
                                   0.6))
        samples = state.setdefault("dl_align_samples", [])
        seq = getattr(mm, "seq", None)
        stamp = ("seq", seq) if seq is not None else ("ts", getattr(mm, "ts", None))
        new_sample = not samples or samples[-1][0] != stamp
        stable = False
        if new_sample:
            # 识别断流超过一个窗口后重新累计，避免把断流前后的样本拼在一起。
            if samples and window_s > 0.0 and now - samples[-1][1] > window_s:
                samples.clear()
            samples.append((stamp, now, float(me_cy)))
            if len(samples) > 1200:  # ALIGN 有超时，再限制一次异常输入下的内存上限
                del samples[:-1200]
            recent = ([item for item in samples if item[1] >= now - window_s]
                      if window_s > 0.0 else samples[-needed:])
            state["dl_y_stable_count"] = len(samples)
            elapsed = now - samples[0][1] if samples else 0.0
            ys = [item[2] for item in recent]
            stable = (len(samples) >= needed
                      and (window_s <= 0.0 or elapsed >= window_s)
                      and max(ys) - min(ys) <= stable_y_tol)

        # 外层模型从“中间”（爬绳姿态）变回左/右，连续 2 个新帧，且层判定=upper：
        # 说明已经站上上层平台，不必再等 0.6s 的 Y 稳定窗。
        # 加严：本次爬绳必须真的见过“中间”，没见过的（模型没报出来）不走这条加速，
        # 继续按 Y 稳定窗判定，避免把“从未进入爬绳姿态”也当成“已切走”。
        _align_ttl = float(CONFIG.get("realme_facing_ttl_s", 1.5))
        _align_mid = (
            state.get("realme_facing_model") == "middle"
            and now - float(state.get("realme_facing_model_at") or 0.0)
            <= _align_ttl)
        if _align_mid:
            state["dl_align_mid_clear"] = 0
            state["dl_align_mid_seq"] = None
        elif (state.get("dl_climb_saw_mid")
              and seq is not None and seq != state.get("dl_align_mid_seq")):
            state["dl_align_mid_seq"] = seq
            state["dl_align_mid_clear"] = int(
                state.get("dl_align_mid_clear") or 0) + 1
        if (not stable
                and state.get("dl_climb_saw_mid")
                and state.get("dl_transition_dir") == "up"
                and layer == "upper"
                and state.get("dl_switch_from_y") is not None
                and int(state.get("dl_align_mid_clear") or 0) >= 2):
            stable = True
            log("[双层挂机] 外层姿态已离开中间且层判定=upper，"
                "跳过 Y 稳定等待")

        if stable:
            state["dl_climb_saw_mid"] = False   # 本轮爬绳结束，标记不复用
            # 记录切层后在绳子哪一侧（用边缘判定整个菱形位置）；
            # 没有绳子（纯瞬移点/原地跳下）时不做绳子几何判断。
            if top_y is not None and bot_y is not None:
                if me_top > bot_y:
                    state["dl_last_cross_dir"] = "below"   # 切完整个菱形在下层
                elif me_bottom < top_y:
                    state["dl_last_cross_dir"] = "above"   # 切完整个菱形在上层
                else:
                    state["dl_last_cross_dir"] = ("below" if me_cy >= mid_y
                                                  else "above")
            else:
                state["dl_last_cross_dir"] = None
            # 校验切层是否真的发生：Y 必须沿 transition_dir 变化 ≥min_switch_px，
            # 否则视为假切层（还在同一层，典型如抓绳误判后 Y 没动），不宣告完成，
            # 回 IDLE 让它重新选入口重试，避免在原地僵住。
            from_y = state.get("dl_switch_from_y")
            tdir = state.get("dl_transition_dir")
            min_switch_px = float(CONFIG.get("dual_layer_min_switch_px", 6.0))
            _layer_pair_known = False
            if mode == "multi_layer" and ml_levels:
                # 多层：优先看“当前实时层号是否变化”（避免 0.5s 滞回导致刚切层完误判失败）。
                # 同一层内掉 6px（小台阶/边缘）不再误判为切层成功；层号不可比时才退回 Y 位移阈值。
                target_layer = None
                min_switch_px = float(CONFIG.get("multi_layer_min_switch_px", 6.0))
                _from_lvl = (_ml_level_of(float(from_y), ml_levels)
                             if from_y is not None else None)
                _cur_lvl = _ml_level_of(me_cy, ml_levels)
                if _cur_lvl is None:
                    _cur_lvl = ml_level
                layer_confirmed = False
                if _from_lvl is not None and _cur_lvl is not None:
                    _layer_pair_known = True
                    if tdir == "up":
                        layer_confirmed = int(_cur_lvl) < int(_from_lvl)
                    elif tdir == "down":
                        layer_confirmed = int(_cur_lvl) > int(_from_lvl)
                    else:
                        layer_confirmed = int(_cur_lvl) != int(_from_lvl)
                    if layer_confirmed:
                        state["ml_level"] = _cur_lvl
                        state["ml_level_pending"] = None
                        state["ml_level_since"] = None
            else:
                target_layer = ("upper" if tdir == "up"
                                else ("lower" if tdir == "down" else None))
                # 判层已确认落到目标层时直接算成功：不同地图两层间距可能只有 5~6px，
                # 只按 10px 的 Y 位移卡会把真实切层误判成失败（实机已出现 23.3→17.5
                # 被误判）。Y 阈值只作为判层不可用时的兜底。
                layer_confirmed = bool(target_layer and layer == target_layer)
                # 向上切层再加一道：层判定可能被跳跃顶点抖成 upper，必须 Y 真的
                # 上升至少 min_up_px，否则按假切层处理回 IDLE 重试。
                if tdir == "up" and layer_confirmed:
                    _min_up = float(
                        CONFIG.get("dual_layer_min_up_switch_px", 4.0))
                    if (from_y is None
                            or me_cy > float(from_y) - _min_up):
                        layer_confirmed = False
            fake_switch = False
            if from_y is not None and tdir and not layer_confirmed:
                if _layer_pair_known:
                    # 层号可比时不接受 Y 兜底：同层内移动再远也不是切层，
                    # 反向换层更不能算成功。
                    fake_switch = True
                elif tdir == "up" and me_cy > float(from_y) - min_switch_px:
                    fake_switch = True
                elif tdir == "down" and me_cy < float(from_y) + min_switch_px:
                    fake_switch = True
            if fake_switch:
                log(f"[双层挂机] 切层失败：Y 未明显变化（当前 {me_cy:.1f}，切层前 "
                    f"{float(from_y):.1f}，方向={tdir}，阈值 {min_switch_px:.0f}px），"
                    f"可能仍在同一层，回 IDLE 重试")
                _fail_kind = ("drop" if tdir == "down"
                              else ("tp" if isinstance(state.get("dl_tp_target"), dict)
                                    else "rope"))
                _failed_connector = _dl_block_failed_connector(state, _fail_kind, now)
                if _failed_connector:
                    log(f"[双层挂机] 假切层，{_failed_connector}，避免立即重选同一入口")
                _dl_release_dirs(state)
                _z_release(state, "双层挂机：切层失败")
                _dl_clear_transient(state)
                state["dl_phase"] = "IDLE"
                state["dl_phase_enter_at"] = now
                state["dl_y_stable_count"] = 0
                state["dl_last_rm_y"] = None
                state["dl_align_samples"] = []
                state["dl_no_monster_since"] = None
                state["dl_switch_from_y"] = None
                state["dl_transition_dir"] = None
                state["dl_rope_still_since"] = None
                state["dl_rope_still_y"] = None
                state["dl_drop_chain"] = 0
                state["dl_drop_used"] = None
                return
            # 落到另一个下跳点 → 继续往下跳（支持多级下落）；有次数上限防死循环
            chain_n = int(state.get("dl_drop_chain") or 0)
            chain_max = int(CONFIG.get("dual_layer_drop_chain_max", 3))
            chained = None
            if tdir == "down" and chain_n < chain_max:
                cpx = float(CONFIG.get("dual_layer_drop_chain_px", 8.0))
                cpy = float(CONFIG.get("dual_layer_drop_chain_py", 8.0))
                used = state.get("dl_drop_used")
                for _dp in drops:
                    try:
                        dpx = float(_dp["x"])
                        dpy = float(_dp["y"])
                    except (TypeError, ValueError, KeyError):
                        continue
                    if (used is not None
                            and abs(dpx - float(used[0])) < 0.5
                            and abs(dpy - float(used[1])) < 0.5):
                        continue          # 跳过刚刚用过的那个点
                    if abs(me_cx - dpx) <= cpx and abs(me_cy - dpy) <= cpy:
                        chained = (_dp, dpx, dpy)
                        break
            if chained is not None:
                _dp, dpx, dpy = chained
                dxp = dpx - me_cx
                drop_arrive = float(CONFIG.get("dual_layer_drop_arrive_px", 6.0))
                _dl_release_dirs(state)
                _z_release(state, "双层挂机：继续下跳")
                state["dl_drop_used"] = (dpx, dpy)
                state["dl_drop_chain"] = chain_n + 1
                state["dl_drop_target"] = (
                    {"x": dpx, "y": dpy, "at": now}
                    if abs(dxp) > drop_arrive else None)
                state["dl_prepare_first_y"] = me_cy
                state["dl_prepare_jumps"] = 0
                state["dl_prepare_down_at"] = None
                state["dl_drop_no_rope"] = True
                state["dl_drop_shift_until"] = None
                state["dl_drop_shift_dir"] = None
                state["dl_switch_from_y"] = me_cy
                state["dl_transition_dir"] = "down"
                state["dl_jump_cooldown_until"] = now + 0.35
                state["dl_y_stable_count"] = 0
                state["dl_last_rm_y"] = None
                state["dl_drop_from_layer"] = layer
                state["dl_phase"] = ("MOVE_TO_DROP"
                                     if abs(dxp) > drop_arrive else "DROP_DOWN")
                state["dl_phase_enter_at"] = now
                if abs(dxp) > drop_arrive:
                    log(f"[双层挂机] 落到下跳点层 ({me_cx:.1f},{me_cy:.1f})，"
                        f"走向下跳点 ({dpx:.1f},{dpy:.1f}) 继续下跳"
                        f"（第 {chain_n + 1}/{chain_max} 次）")
                else:
                    log(f"[双层挂机] 落到下跳点 ({dpx:.1f},{dpy:.1f})，继续下跳"
                        f"（第 {chain_n + 1}/{chain_max} 次）")
                return
            # 向上爬绳到顶后，若几何上仍挂在绳上，先补一次短跳下绳再回 IDLE。
            # 若外层姿态已明确离开爬绳态（变为 left/right 且在 TTL 内），说明已自然站上平台，
            # 只是站在绳口上方触发几何 climbing，此时不再补跳（避免爬绳结束后多跳一下）。
            _dismount_pose = state.get("realme_facing_model")
            _dismount_pose_fresh = (
                _dismount_pose in ("left", "right")
                and now - float(state.get("realme_facing_model_at") or 0.0)
                <= float(CONFIG.get("realme_facing_ttl_s", 1.5)))
            if (tdir == "up" and not state.get("dl_dismount_done")
                    and not _dismount_pose_fresh
                    and _physical_rope_info is not None
                    and _physical_rope_info[1] == "climbing"
                    and abs(me_cx - float(_physical_rope_info[0]["x"]))
                    <= _climb_x_tol):
                _exit_dir = None
                _exit_points = []
                for _dp in drops:
                    try:
                        if abs(float(_dp["y"]) - me_cy) <= float(
                                CONFIG.get("dual_layer_drop_chain_py", 12.0)):
                            _exit_points.append(float(_dp["x"]))
                    except (TypeError, ValueError, KeyError):
                        continue
                if _exit_points:
                    _exit_x = min(_exit_points, key=lambda x: abs(x - me_cx))
                    _exit_dir = "right" if _exit_x >= me_cx else "left"
                elif safe_zones:
                    try:
                        _ezmin, _ezmax = _safe_zone_x_range(safe_zones, me_cy)
                        if _ezmin is not None and _ezmax is not None:
                            _zone_cx = 0.5 * (float(_ezmin) + float(_ezmax))
                            _exit_dir = "right" if _zone_cx >= me_cx else "left"
                    except (AttributeError, TypeError, ValueError):
                        _exit_dir = None
                if _exit_dir not in ("left", "right"):
                    _exit_dir = (state.get("dl_grab_dir")
                                 if state.get("dl_grab_dir") in ("left", "right")
                                 else "right")
                state["dl_dismount_done"] = True
                log(f"[双层挂机] 到顶后仍挂在绳上，按 {_exit_dir}+跳跃 短跳下绳，"
                    "稳定后再回 IDLE")
                _dl_release_dirs(state)
                _z_release(state, "双层挂机：到顶下绳")
                state["dl_on_rope"] = False
                try:
                    _dl_dir_down(state, _exit_dir)
                    _dl_jump(state, grab=True)
                finally:
                    _dl_dir_up(state, _exit_dir)
                    _dl_release_dirs(state)
                state["dl_align_samples"] = []
                state["dl_y_stable_count"] = 0
                state["dl_phase_enter_at"] = now
                return
            log(f"[双层挂机] 黄菱形 Y 稳定（{me_cy:.1f}），切层完成进入 IDLE（有怪立刻打；无怪持续 {idle_wait_s:.0f}s 才切另一侧）")
            _dl_release_dirs(state)
            state["dl_phase"] = "IDLE"
            state["dl_drop_chain"] = 0
            state["dl_drop_used"] = None
            state["dl_y_stable_count"] = 0
            state["dl_last_rm_y"] = None
            state["dl_landed_at"] = now          # 落地时间（保护期内不切层）
            state["dl_landed_until"] = now + (
                _rand_s(CONFIG.get("dual_layer_post_switch_pause_s",
                                   (0.2, 0.6)))
                if CONFIG.get("human_enabled", False) else 1.0)
            state["dl_no_monster_since"] = None   # 重置没怪计时器
            state["dl_idle_wait_eff"] = None
            state["dl_hesitate_until"] = None
            state["dl_active_rope"] = None
            state["dl_tp_target"] = None
            state["dl_drop_no_rope"] = False
            state["dl_drop_shift_until"] = None
            state["dl_drop_shift_dir"] = None
            state["dl_tp_settle_until"] = None
            state["dl_tp_nudge_until"] = None
            state["dl_align_mid_clear"] = 0
            state["dl_align_mid_seq"] = None
            return

        if top_y is None or bot_y is None:
            # 没有绳子几何：稳定前只保持松键等待
            _dl_dir_up(state, "up")
            _dl_dir_up(state, "down")
            return

        # 对齐阶段：菱形边缘硬边界判定
        if me_top > bot_y:
            # 整个菱形在下层平台 → 松键不动
            _dl_dir_up(state, "up")
            _dl_dir_up(state, "down")
        elif me_bottom < top_y:
            # 整个菱形在上层平台 → 松键不动
            _dl_dir_up(state, "up")
            _dl_dir_up(state, "down")
        elif me_cy >= mid_y:
            # 在绳子下半段：只有「上层→下层」才允许按 down；向上切层时不再按上/下
            if state.get("dl_transition_dir") == "down":
                _dl_dir_down(state, "down")
            else:
                _dl_dir_up(state, "down")
            _dl_dir_up(state, "up")
        else:
            # 在绳子上半段：只有「下层→上层」（爬绳/瞬移）才允许按 up；
            # 其它情况（尤其上层→下层）一律不按上
            if state.get("dl_transition_dir") == "up":
                _dl_dir_down(state, "up")
            else:
                _dl_dir_up(state, "up")
            _dl_dir_up(state, "down")
        return

    # ============================================================
    # end of _dual_layer_tick

    # 未知 phase → 复位
    _dl_release_dirs(state)
    state["dl_phase"] = "IDLE"
