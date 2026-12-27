    # 阶段停滞探针已移到 _patrol_tick 尾部：放在这里会被战斗让行分支的早期 return 跳过。


def _patrol_tick(state, snap, mm, settings) -> None:
    """全图巡路 · 阶段1：影子定位（只观察，不注入任何按键）。"""
    global _FULLMAP_LOCATOR, _FULLMAP_LAST_LOG, _FULLMAP_LAST_LOG_KEY, _FULLMAP_STAT_AT

    # 旧版每帧开头无条件 _release_inputs：会把战斗接管的攻击键每帧抬起、attack_lock
    # 也被清空（出招变成按一下→松→愣 120~320ms→再按）。autopilot 模式下动作收尾已由
    # _fullmap_autopilot_step 的 _hard_release_move_keys 兜底，攻击态由攻击循环自己管，
    # 这里只在「影子态」或「刚切入巡路的第一帧」释放一次兜底。
    if (not bool(CONFIG.get("fullmap_autopilot", False))
            or not state.get("patrol_inputs_cleared")):
        _release_inputs(state, "全图巡路阶段1：影子定位")
        state["patrol_inputs_cleared"] = True
    if not bool(CONFIG.get("fullmap_shadow", True)) or ShadowLocator is None:
        _log_once_platform(
            "patrol_stub",
            "全图巡路：影子模块未启用/不可用，脚本保持松键待机。")
        return

    now = time.monotonic()
    loc = getattr(mm, "locator", None) or {}
    mid = str(loc.get("map_id") or "").strip()
    if not mid:
        # 读到空 map_id 不能当成"换到无图"：否则标定步/统计每几秒重置一次
        # （实测 14:14~14:17 出现 20 条 "40000 → -" 抖动）。
        mid = str(state.get("fullmap_calibration_mid") or "").strip()
    if state.get("fullmap_calibration_mid") != mid:
        previous_mid = state.get("fullmap_calibration_mid")
        state["fullmap_calibration_mid"] = mid
        state["fullmap_dir_win"] = None
        state["fullmap_loc_prev_t"] = None
        state["fullmap_miss"] = 0
        if _FULLMAP_LOCATOR is not None:
            _FULLMAP_LOCATOR.reset_map_calibration()
            _FULLMAP_STAT_AT = now
            log("[全图·标定] 换图重置：%s → %s" % (
                str(previous_mid or "-"), str(mid or "-")))
    # 标定步先推进：即使这帧小地图丢了也要按时松键，不能一直按着方向键
    walk_dir = 0
    _walk = state.get("fullmap_walk")
    if (bool(CONFIG.get("fullmap_calib_walk", True))
            and not (isinstance(_walk, dict) and _walk.get("done"))):
        walk_dir = _fullmap_calib_walk_tick(state, now)
    elif state.get("fullmap_walk") is None:
        # 标定步默认关闭（默认沿用 fullmap_calib.csv 的历史样本），
        # 只提示一次，避免每次开脚本都白走 32 秒。
        # checked/skipped：跳过时直接标成「已检」，否则下面的有效性自检会把
        # 空 xspan 当成「横向极差 0.00 → 无效」误报一条。
        state["fullmap_walk"] = {"i": 0, "done": True, "key": None,
                                 "checked": True, "skipped": True}
        _log_once_platform(
            "fullmap_calib_skip",
            "[全图·标定] 已跳过标定步（沿用已有标定数据 %s）"
            % (CONFIG.get("fullmap_calib_csv") or "-"))

    pos = _realme_me_pos(mm)
    if pos is None:
        misses = int(state.get("fullmap_miss", 0) or 0) + 1
        state["fullmap_miss"] = misses
        # 找不到黄点时也要输出自动框，否则无法区分「框没找到」与「框内没黄点」。
        hz = max(0.2, float(CONFIG.get("fullmap_log_hz", 1.0) or 1.0))
        if now - _FULLMAP_LAST_LOG >= 1.0 / hz:
            _FULLMAP_LAST_LOG = now
            loc = getattr(mm, "locator", None) or {}
            key = ("lost", str(loc.get("auto") or "None"),
                   str(loc.get("canvas") or "None"),
                   str(loc.get("reason") or "-"))
            # 连续丢失且框/原因无变化时不重复刷日志
            if key != _FULLMAP_LAST_LOG_KEY:
                _FULLMAP_LAST_LOG_KEY = key
                _diag("[全图·影子] panel=%s canvas=%s reason=%s | 黄菱形丢失（连续%d帧）" % (
                    loc.get("auto") or "None", loc.get("canvas") or "None",
                    str(loc.get("reason") or "-"), misses))
        return
    state["fullmap_miss"] = 0

    if _FULLMAP_LOCATOR is None:
        csv_path = None
        name = str(CONFIG.get("fullmap_calib_csv") or "").strip()
        if name:
            base = os.path.normpath(os.path.join(
                os.path.dirname(os.path.abspath(__file__)), ".."))
            csv_path = os.path.join(base, name)
        _FULLMAP_LOCATOR = ShadowLocator(CONFIG, csv_path)

    # 巡路期间方向由运动层按键决定。注意采样时机：fsm.tick() 里的动作是阻塞的，
    # 每个动作收尾都会松键（_hard_release_move_keys 再兜一次底），所以"本帧采样瞬间"
    # driver 永远是空手；必须取「上一次采样到本次采样」这段区间内实际按住的方向，
    # 否则标定 CSV 的 dir 恒为 0（2026-12-15 实测 97% 是 0，push 段 0 样本）。
    _mcdrv = getattr(globals().get("_FULLMAP_MOTION"), "driver", None)
    _mcdir = 0
    _prev_t = state.get("fullmap_loc_prev_t")
    if _mcdrv is not None:
        if _prev_t and hasattr(_mcdrv, "direction_since"):
            _mcdir = int(_mcdrv.direction_since(float(_prev_t), now) or 0)
        if not _mcdir:
            _mcdir = int(getattr(_mcdrv, "direction", 0) or 0)
    state["fullmap_loc_prev_t"] = now
    direction = walk_dir or _mcdir or (direction_from_state(state) if direction_from_state else 0)
    _walk = state.get("fullmap_walk")
    _walking = isinstance(_walk, dict) and not _walk.get("done")
    if direction == 0 and not _walking:
        # 只有人手动走的时候才用位移反推方向；标定步期间方向以按键为准，
        # 否则减速段会被反推成"还在走"，把 dir 标签污染掉。
        win = state.get("fullmap_dir_win")
        if not isinstance(win, tuple):
            state["fullmap_dir_win"] = (now, float(pos[0]))
        elif now - float(win[0]) >= 0.2:
            if abs(float(pos[0]) - float(win[1])) >= 0.5:
                direction = 1 if float(pos[0]) > float(win[1]) else -1
            state["fullmap_dir_win"] = (now, float(pos[0]))
    sat = _fullmap_dot_saturated(mm)
    # 伪代码 §12：把宿主定位诊断一起写进 CSV（缺字段留空，不臆造 0）。
    _meta = _fullmap_csv_meta(loc)
    res = _FULLMAP_LOCATOR.update(pos[0], pos[1], direction, sat, now, meta=_meta)

    # 标定有效性自检：记录本轮横向极差，走完判一次（净位移会被往返抵消，
    # 所以用 max-min 而不是首尾差）
    _wst = state.get("fullmap_walk")
    if isinstance(_wst, dict):
        _x = float(pos[0])
        if not _wst.get("done"):
            span = _wst.get("xspan")
            if not isinstance(span, list) or len(span) != 2:
                _wst["xspan"] = [_x, _x]
            else:
                span[0] = min(span[0], _x)
                span[1] = max(span[1], _x)
        elif not _wst.get("checked"):
            _wst["checked"] = True
            span = _wst.get("xspan") or [_x, _x]
            width = float(span[1]) - float(span[0])
            if width < 3.0:
                log("[全图·标定] 无效：横向极差仅 %.2f 小地图像素（<3），角色没被推动。"
                    "请换开阔平地、确认串口到目标机可用后，重启脚本重试" % width)
            else:
                log("[全图·标定] 有效：横向极差 %.2f 小地图像素，样本已写入 %s" % (
                    width, str(CONFIG.get("fullmap_calib_csv") or "-")))

    hz = max(0.2, float(CONFIG.get("fullmap_log_hz", 1.0) or 1.0))
    if now - _FULLMAP_LAST_LOG >= 1.0 / hz:
        _FULLMAP_LAST_LOG = now
        loc = getattr(mm, "locator", None) or {}
        wp = loc.get("world_pos")
        if isinstance(wp, (list, tuple)) and len(wp) >= 2:
            world_s = "(%+.1f,%+.1f)" % (float(wp[0]), float(wp[1]))
        else:
            world_s = "None"
        plat = loc.get("platform")
        pid = loc.get("platform_id")
        _parts = []
        if isinstance(plat, dict):
            _parts.append("#%d u=%.2f" % (
                int(plat.get("index", -1)), float(plat.get("u", 0.0))))
        if isinstance(pid, int) or (pid is not None and str(pid).isdigit()):
            _parts.append("P%d" % int(pid))          # 拓扑平台 id（A* 起点）
        plat_s = " ".join(_parts) if _parts else "-"
        # 变化门控：位置/平台/框/匹配状态都没变就不写日志（静止不再刷屏）。
        # filt_x/vx 微抖不参与判定，仅在门控放行时随行打印。
        _dot_key = (int(res["cx"]), int(res["cy"]))
        _rope = 1 if loc.get("on_rope") else 0
        _key = ("ok", str(loc.get("auto") or "None"),
                str(loc.get("canvas") or "None"),
                str(loc.get("map_id") or "-"), world_s,
                str(loc.get("world_reason") or "-"),
                int(bool(loc.get("world_matched_x"))),
                int(bool(loc.get("world_matched_y"))),
                round(float(loc.get("world_match_score", 0.0) or 0.0), 2),
                plat_s, 1 if res["sat"] else 0,
                str(loc.get("edge") or "-"), _dot_key, int(res["dir"]), _rope)
        if _key != _FULLMAP_LAST_LOG_KEY:
            _FULLMAP_LAST_LOG_KEY = _key
            _diag("[全图·影子] panel=%s d=%s | canvas=%s d=%s | map=%s world=%s %s "
                "off=%s match=%d/%d score=%.3f | plat=%s | sat=%d(%s) rope=%d | "
                "dot=(%.1f,%.1f) filt_x=%.1f vx=%+.1f %s dir=%+d" % (
                    loc.get("auto") or "None",
                    loc.get("delta") or "None",
                    loc.get("canvas") or "None",
                    loc.get("canvas_delta") or "None",
                    str(loc.get("map_id") or "-"), world_s,
                    str(loc.get("world_reason") or "-"),
                    loc.get("world_offset") or "None",
                    int(bool(loc.get("world_matched_x"))),
                    int(bool(loc.get("world_matched_y"))),
                    float(loc.get("world_match_score", 0.0) or 0.0),
                    plat_s,
                    1 if res["sat"] else 0,
                    str(loc.get("edge") or "-"), _rope,
                    res["cx"], res["cy"], res["filt_x"], res["vx"],
                    str(res["flag"]), int(res["dir"])))

    # 阶段2：只读对照汇总（默认 10s 一行），用来判断区间卡尔曼是否值得进决策
    stat_s = max(1.0, float(CONFIG.get("fullmap_stat_s", 10.0) or 10.0))
    if _FULLMAP_STAT_AT <= 0.0:
        _FULLMAP_STAT_AT = now          # 首帧只记基准，避免 monotonic 起点直接触发
    elif now - _FULLMAP_STAT_AT >= stat_s:
        _FULLMAP_STAT_AT = now
        st = _FULLMAP_LOCATOR.stats()
        _diag("[全图·对照] %d 帧 / %.0fs / %.1fHz | |filt-raw| p50=%.2f p90=%.2f "
            "p99=%.2f max=%.2f | clamp=%d in_interval=%d reanchor=%d sat=%d | "
            "松键过冲=%.2fpx" % (
                st["n"], st["dur"], st["hz"], st["p50"], st["p90"], st["p99"],
                st["max"], st["clamp"], st["in_interval"], st["reanchor"],
                st["sat"], st["overshoot"]))

    # 跳抓反解参数测试：只做「原地跳 / 方向+跳 / 助跑跳 / 空中按方向」四类跳跃采样。
    if (bool(CONFIG.get("fullmap_jump_param_test", False))
            and bool(CONFIG.get("fullmap_autopilot", False)) and not _walking):
        try:
            _fullmap_jump_param_test_step(state, mm, now)
        except Exception as exc:
            _log_once_platform(
                "fullmap_jump_param_test_err",
                "[跳参测试] 异常：%s: %s" % (type(exc).__name__, exc))
        return

    # 单点跳抓专项测试：只做「找绳 → 走位 → 跳抓 → 记录」，其余环节全部跳过。
    if (bool(CONFIG.get("fullmap_jump_test", False))
            and bool(CONFIG.get("fullmap_autopilot", False)) and not _walking):
        try:
            _fullmap_jump_test_step(state, mm, now)
        except Exception as exc:
            _log_once_platform(
                "fullmap_jump_test_err",
                "[跳抓测试] 异常：%s: %s" % (type(exc).__name__, exc))
        return

    # P3 特殊接管 + P8 三层护栏：先形成决策，再决定攻击、聚怪或交还拓扑巡路。
    if bool(CONFIG.get("fullmap_autopilot", False)) and not _walking:
        _combat_takeover = False
        # 2026-12-21 用户口径：在绳子上或跳抓/抓绳关键期不需要攻击——
        # 绳上与跳抓期间不接管战斗；正在战斗接管中则立刻松攻击键并交还巡路。
        _rope_now = _fullmap_on_rope_now(state, mm)
        _blocked_fn = getattr(_FULLMAP_MOTION, "is_combat_blocked", None)
        _rope_critical_now = (
            bool(_blocked_fn()) if callable(_blocked_fn)
            else bool(getattr(_FULLMAP_MOTION, "rope_critical", False)))
        _rope_or_grabbing = bool(_rope_now or _rope_critical_now)
        state["fullmap_on_rope"] = bool(_rope_now)
        # 战斗接管默认关闭（fullmap_combat_enabled=False）：只推进拓扑巡路。
        if bool(CONFIG.get("fullmap_combat_enabled", False)):
            state["combat_interrupt_ok"] = False
            try:
                if _rope_or_grabbing:
                    # 绳上/跳抓期间不攻击，但仍持续追踪并回显主角色框，避免锚点过期或预览框消失
                    if snap is not None:
                        try:
                            _rthr = float(CONFIG.get("realme_attack_min_conf", 0.25))
                            _rtruth = _outer_class_dets(snap, REALME, _rthr)
                            _rtruth = _realme_prior_filter(state, snap, _rtruth, mm)
                            _update_facing_arbiter(state, _rtruth, getattr(snap, "seq", None))
                            _rsrc, _rbox, _rwhy, _rused = _realme_resolve(
                                state, snap, _rtruth, _rthr, mm, False)
                            if _rused and _rtruth:
                                _rbest = max(_rtruth, key=lambda d: float(getattr(d, "conf", 0.0)))
                                _remember_realme(state, _rbest, mm, False)
                                state["realme_last_truth_at"] = float(now)
                        except Exception:
                            pass
                    _z_release(state, "绳上/跳抓关键期不攻击")
                    if state.get("fullmap_combat_yield"):
                        log("[全图·五步] 在绳上/跳抓中：不攻击，交还巡路")
                        state["fullmap_combat_yield"] = False
                        state["combat_yield_since"] = None
                        state["atk_mouse_seeded"] = False
                        state["atk_mouse_target"] = None
                        try:
                            _fsm = state.get("fullmap_fsm")
                            if _fsm is not None:
                                _fsm.note_combat_end()
                        except Exception:
                            pass
                    decided = None
                    has = False
                    why, mbox, rbox, _detail = "绳上/跳抓关键期不攻击", None, None, None
                    decision = None
                else:
                    decided = _fullmap_combat_decide(state, snap, mm, settings, now)
                    has, why, mbox, rbox, _detail = _attack_probe(
                        snap, state, mm, False,
                        monster_filter=state.get("combat_probe_filter"),
                        filter_key=state.get("combat_probe_filter_key"))
                    decision = decided[0] if decided else None
                    _meta_dec = decided[1] if (decided and len(decided) > 1 and isinstance(decided[1], dict)) else {}
                    _stale_realme_blocked = False
                    if "truth" in _meta_dec:
                        if _meta_dec["truth"]:
                            state["realme_last_truth_at"] = float(now)
                        elif (has and not state.get("fullmap_combat_yield")
                              and (float(now) - float(state.get("realme_last_truth_at") or 0.0) > 0.80)):
                            # realme 超过 0.8s 无真值（仅剩过期记忆框）时不新发起攻击接管，避免原地空挥
                            has = False
                            _stale_realme_blocked = True
                    _raw_m = int(_meta_dec.get("raw_monsters") or 0)
                    if (_raw_m > 0 and not has
                            and float(now) - float(state.get("fullmap_no_atk_log_at") or 0.0) >= 2.5):
                        state["fullmap_no_atk_log_at"] = float(now)
                        _why_na = ("realme记忆框过期(>0.8s)" if _stale_realme_blocked
                                   else (str(why or "无怪进攻击范围")))
                        _diag("[全图·未攻] 检出怪=%d 但未攻击（%s｜truth=%s）" % (
                            _raw_m, _why_na, _meta_dec.get("truth")))
                if has:
                    if state.get("combat_has_since") is None:
                        state["combat_has_since"] = float(now)
                    state["combat_clear_since"] = None
                else:
                    if state.get("combat_clear_since") is None:
                        state["combat_clear_since"] = float(now)
                    state["combat_has_since"] = None
                _hold_s = max(0.0, float(CONFIG.get("combat_takeover_hold_s", 0.0)))
                _clear_s = max(0.0, float(CONFIG.get("combat_release_clear_s", 0.25)))
                _has_since = state.get("combat_has_since")
                _has_held = (bool(has) and _has_since is not None
                             and float(now) - float(_has_since) >= _hold_s - 1e-9)
                _has_ready = bool(has) and (bool(state.get("fullmap_combat_yield"))
                                            or _has_held)
                _clear_since = state.get("combat_clear_since")
                _clear_for = (float(now) - float(_clear_since)
                              if _clear_since is not None else 0.0)
                # 无目标时：attack / idle(combat) / 无怪的 camp、return 都不算战斗接管，直接交还巡路。
                _no_world_mobs = not bool(state.get("combat_world_monsters"))
                _idle_no_target = bool(
                    decision is not None and not has
                    and (decision.action == "attack"
                         or (decision.action == "idle"
                             and decision.layer == "combat")
                         or (decision.action in ("camp", "return")
                             and _no_world_mobs)))
                if _idle_no_target:
                    _log_once_platform(
                        "fullmap_combat_attack_idle",
                        "[全图·五步] 决策=%s 但无攻击目标，交还巡路" % decision.action)
                _yield_since = state.get("combat_yield_since")
                _yield_max = max(1.0, float(CONFIG.get("combat_yield_max_s", 20.0)))
                if (bool(state.get("fullmap_combat_yield")) and not has
                        and _yield_since is not None
                        and float(now) - float(_yield_since) >= _yield_max):
                    log("[全图·五步] 战斗接管超过 %.0fs 仍无攻击目标，强制交还巡路"
                        % _yield_max)
                    _z_release(state, "战斗接管超时强制松攻击键")
                    try:
                        _fsm = state.get("fullmap_fsm")
                        if _fsm is not None:
                            _fsm.note_combat_end()
                    except Exception:
                        pass
                    _brain = state.get("combat_brain")
                    if _brain is not None:
                        _brain.return_target = None
                        _brain.empty_since = None
                    state["fullmap_combat_yield"] = False
                    state["combat_yield_since"] = None
                    state["combat_motion_cooldown_until"] = float(now) + 4.0
                    state["atk_mouse_seeded"] = False
                    state["atk_mouse_target"] = None
                    state["combat_clear_since"] = float(now)
                    decided = None
                    decision = None
                state["combat_interrupt_ok"] = bool(_has_ready)
                if decision is not None and decision.layer == "external":
                    mc = _fullmap_get_motion(mm, state)
                    mc.stop()
                    _release_inputs(state, "P8 人工/外部接管优先")
                    _combat_takeover = True
                # engage 表示当前虽能打到边缘怪，但最大覆盖站位更优；先居中再开打。
                elif _has_ready and (decision is None or decision.action != "engage"):
                    mc = _fullmap_get_motion(mm, state)
                    mc.stop()
                    if not state.get("fullmap_combat_yield"):
                        _diag("[全图·五步] 特殊接管：攻击优先，暂停巡路")
                        state["combat_yield_since"] = float(now)
                        try:
                            _fsm = state.get("fullmap_fsm")
                            if _fsm is not None:
                                _fsm.note_combat_start()
                        except Exception:
                            pass
                    state["fullmap_combat_yield"] = True
                    _attack_cycle(state, why, snap, mbox, rbox)
                    _combat_takeover = True
                # 只有真正需要战斗移动（engage/return/camp）且未处冷却时才取消巡路并走 _fullmap_combat_motion；
                # decision.action == "patrol" 绝不可调用 cancel_async() 误杀后台巡路线程！
                elif (decided and decision is not None
                      and decision.action in ("engage", "return", "camp")
                      and not _idle_no_target
                      and float(now) >= float(state.get("combat_motion_cooldown_until") or 0.0)):
                    _z_release(state, "战斗走位先松攻击键")
                    _fsm_pre = state.get("fullmap_fsm")
                    if _fsm_pre is not None and hasattr(_fsm_pre, "cancel_async"):
                        _fsm_pre.cancel_async()
                    if _fullmap_combat_motion(state, snap, mm, settings, decided):
                        if not state.get("fullmap_combat_yield"):
                            state["combat_yield_since"] = float(now)
                            try:
                                _fsm = state.get("fullmap_fsm")
                                if _fsm is not None:
                                    _fsm.note_combat_start()
                            except Exception:
                                pass
                        state["fullmap_combat_yield"] = True
                        _combat_takeover = True
                    else:
                        if _clear_for < _clear_s - 1e-9:
                            _combat_takeover = bool(state.get("fullmap_combat_yield"))
                        else:
                            if state.get("fullmap_combat_yield"):
                                _diag("[全图·五步] 攻击/聚怪接管结束：按最新黄点重算")
                                try:
                                    _fsm = state.get("fullmap_fsm")
                                    if _fsm is not None:
                                        _fsm.note_combat_end()
                                except Exception:
                                    pass
                            state["fullmap_combat_yield"] = False
                            state["combat_yield_since"] = None
                            state["atk_mouse_seeded"] = False
                            state["atk_mouse_target"] = None
                else:
                    # 攻击范围无怪：立刻松开攻击键（绝不带着按住的攻击键原地空挥）
                    _z_release(state, "攻击范围无怪")
                    if _clear_for < _clear_s - 1e-9:
                        _combat_takeover = bool(state.get("fullmap_combat_yield"))
                    else:
                        if state.get("fullmap_combat_yield"):
                            _diag("[全图·五步] 攻击/聚怪接管结束：按最新黄点重算")
                            try:
                                _fsm = state.get("fullmap_fsm")
                                if _fsm is not None:
                                    _fsm.note_combat_end()
                            except Exception:
                                pass
                        state["fullmap_combat_yield"] = False
                        state["combat_yield_since"] = None
                        state["atk_mouse_seeded"] = False
                        state["atk_mouse_target"] = None
            except Exception as exc:
                import traceback as _tb
                _log_once_platform(
                    "fullmap_auto_err",
                    "全图巡路异常：%s\n%s" % (exc, _tb.format_exc().rstrip()))
        # P9 全局状态仲裁（BotStateMachine + LootPlanner）
        _p9 = _fullmap_get_p9(state)
        _loot_takeover = False
        if _p9 is not None:
            try:
                _dets_p9 = getattr(snap, "detections", None) if snap else None
                # 与 extract_drops 使用同一屏幕检测坐标系（det.cx / det.cy），避免世界坐标混算与跨层误拾
                _px_p9 = None
                _py_p9 = None
                _rc_pref = str(CONFIG.get("realme_class") or "realme").strip().lower()
                _best_r_conf = -1.0
                for _d in (_dets_p9 or ()):
                    _dn = str(getattr(_d, "name", "") or "").strip().lower()
                    if _dn == _rc_pref or _dn.startswith(_rc_pref + "_"):
                        _cf = float(getattr(_d, "conf", 0.0) or 0.0)
                        if _cf > _best_r_conf:
                            _best_r_conf = _cf
                            _px_p9 = float(getattr(_d, "cx", 0.0))
                            _dcy = getattr(_d, "cy", None)
                            _py_p9 = float(_dcy) if _dcy is not None else None
                if _px_p9 is None:
                    _lb = state.get("realme_last_box")
                    _la = float(state.get("realme_last_at") or 0.0)
                    if _lb is not None and (float(now) - _la) <= 0.5:
                        _px_p9 = 0.5 * (float(_lb[0]) + float(_lb[2]))
                        _py_p9 = 0.5 * (float(_lb[1]) + float(_lb[3]))
                _loot_on = bool(
                    settings.get(
                        "loot_enabled",
                        CONFIG.get("loot_enabled",
                                   CONFIG.get("fullmap_loot_enabled", False)),
                    )
                    if isinstance(settings, dict) else
                    CONFIG.get("loot_enabled",
                               CONFIG.get("fullmap_loot_enabled", False)))
                _drops_p9 = (
                    _p9.extract_drops(
                        _dets_p9,
                        prefixes=CONFIG.get("fullmap_loot_prefixes", ("drop", "item", "meso")),
                        now=now,
                    )
                    if _loot_on else []
                )
                if _drops_p9 and _py_p9 is not None:
                    _max_drop_dy = float(CONFIG.get("fullmap_loot_max_dy_px", 70.0) or 70.0)
                    _drops_p9 = [
                        _dr for _dr in _drops_p9
                        if _dr.get("cy") is None
                        or abs(float(_dr["cy"]) - _py_p9) <= _max_drop_dy
                    ]
                _p9_res = _p9.arbitrate(
                    stuck=(state.get("fullmap_phase") == "RECOVER"),
                    patrol_enabled=bool(CONFIG.get("fullmap_autopilot", False)),
                    fresh_in_box=bool(_combat_takeover and state.get("combat_interrupt_ok")),
                    approach_target=bool(_combat_takeover and not state.get("combat_interrupt_ok")),
                    drops=_drops_p9,
                    player_x=_px_p9,
                    loot_enabled=_loot_on,
                    now=now,
                )
                state["fullmap_bot_state"] = _p9_res["state_name"]
                if (not _combat_takeover and _loot_on
                        and _p9_res["state_name"] == "拾取物品"):
                    _lp = _p9_res["loot_plan"]
                    if _lp["action"] in ("pickup", "walk"):
                        _fsm_loot = state.get("fullmap_fsm")
                        if _fsm_loot is not None and hasattr(_fsm_loot, "cancel_async"):
                            _fsm_loot.cancel_async()
                    if _lp["action"] == "pickup" and _lp["press"] is not None:
                        _lkey = str(
                            (settings.get("loot_key") if isinstance(settings, dict) else None)
                            or CONFIG.get("loot_key")
                            or CONFIG.get("fullmap_loot_key")
                            or "z"
                        ).strip().lower()
                        _kb_tap(_lkey, _human_hold_s(0.05, sigma=0.22, min_s=0.03))
                        _p9.note_loot_attempt(_lp["press"], now=now)
                        _loot_takeover = True
                    elif (_lp["action"] == "walk"
                          and _lp["walk_to"] is not None
                          and _px_p9 is not None):
                        _wdir = "right" if float(_lp["walk_to"]) > _px_p9 else "left"
                        _kb_tap(_wdir, _human_hold_s(0.08, sigma=0.22, min_s=0.04))
                        _loot_takeover = True
            except Exception:
                pass
        if not _combat_takeover and not _loot_takeover:
            try:
                _fullmap_autopilot_step(state, mm, now)
            except Exception as exc:
                import traceback as _tb
                _log_once_platform(
                    "fullmap_auto_err",
                    "全图巡路异常：%s\n%s" % (exc, _tb.format_exc().rstrip()))
        else:
            # 战斗接管期间在攻击间隙随机动鼠标（按住攻击键时函数内部会暂停）
            try:
                _attack_mouse_tick(state, snap, mm, now)
            except Exception as exc:
                _log_once_platform("atk_mouse_err", "[攻击鼠标] 异常：%s" % exc)
        # 阶段停滞探针：放在所有 early-return 之后，任何分支（含战斗接管）停摆都能报，
        # 否则探针会被战斗让行分支整个跳过（实测 15:17:31~15:19:30 完全静默）。
        _loc_now = getattr(mm, "locator", None) or {}
        _ph = state.get("fullmap_phase")
        if state.get("fullmap_stall_phase") != _ph:
            state["fullmap_stall_phase"] = _ph
            state["fullmap_stall_at"] = float(now)
        elif float(now) - float(state.get("fullmap_stall_at") or now) >= 12.0:
            state["fullmap_stall_at"] = float(now)
            _wp_now = _loc_now.get("world_pos")
            log("[全图·停滞] 阶段=%s 已 12s 无进展（世界=%s 平台=%s 边=%s 接管=%s）" % (
                _ph,
                ("(%+.0f,%+.0f)" % (_wp_now[0], _wp_now[1])) if _wp_now else "None",
                _loc_now.get("platform_id"),
                (state.get("fullmap_exec") or {}).get("key") or "-",
                "是" if state.get("fullmap_combat_yield") else "否"))


_PLATFORM_LOGGED: set[str] = set()






class _TimedKeys:
    """定时按键槽位：在主循环的空闲点按单调时钟触发，不另开线程。

    只在调用 poll() 的时刻检查，而 poll() 只会插在「没有方向键动作」的位置，
    所以不会和方向键 / Z 的按下状态交叠。间隔按「距上次实际触发」计算：
    last 只在真正触发时更新，被耽搁时最多补一次，不会累积补发。
    间隔 = 界面基准 interval × 右偏随机系数（中位≈基准，偶尔明显延后），
    另有 3% 概率跳过一拍；每次按下的按住时长按 timed_hold_jitter_pct 右偏随机，
    且不低于 timed_hold_min_s。
    """

    def __init__(self, slots, z_key):
        self._slots = []
        self._z_key = str(z_key).strip().lower()
        self._hold_jitter = max(0.0, min(1.0, float(
            CONFIG.get("timed_hold_jitter_pct", 0.15))))
        self._hold_min = max(0.0, float(CONFIG.get("timed_hold_min_s", 0.06)))
        try:
            _ij = CONFIG.get("timed_interval_jitter_pct", (0.15, 0.25))
            self._interval_jitter = (abs(float(_ij[0])), abs(float(_ij[1])))
        except (TypeError, IndexError, ValueError):
            self._interval_jitter = (0.10, 0.20)
        now = time.monotonic()
        for index, raw in enumerate(slots or (), 1):
            if not isinstance(raw, dict) or not raw.get("enabled"):
                continue                      # 关闭的槽位：不建状态、不打日志
            key = str(raw.get("key", "")).strip().lower()
            if not key:
                log(f"定时槽位 #{index} 已启用但没填按键名，忽略该槽位")
                continue
            if key in ("left", "right"):
                log(f"定时槽位 #{index} 的按键 {key} 与 follow 的方向键冲突，忽略该槽位")
                continue
            try:
                interval = float(raw.get("interval", 0.0))
            except (TypeError, ValueError):
                interval = 0.0
            if interval <= 0:
                log(f"定时槽位 #{index}（{key}）的 interval 无效，忽略该槽位")
                continue
            try:
                hold = float(raw.get("hold", 0.02))
            except (TypeError, ValueError):
                hold = 0.02
            self._slots.append({
                "index": index, "key": key, "interval": interval,
                "hold": max(0.0, hold),
                # 2026-12-20：开启挂机时先按一下——首次 delay=0，首轮 poll 立刻触发；
                # 触发后 _fire 会按 interval×随机系数排下一次（不再是启动后随机首相位）。
                "last": now,
                "delay": 0.0,
                "release_at": 0.0,
                "count": 0, "log_at": now, "z_skip": False, "jc_skip": False,
            })
        if self._slots and CONFIG["normal_enable"]:
            pct = self._hold_jitter
            desc = "，".join(
                f"#{s['index']}:{s['key']} 每{s['interval']:.1f}s "
                f"按住{s['hold'] * 1000:.0f}ms"
                + (f"右偏σ{pct:.2f}" if pct > 0 else "")
                for s in self._slots)
            _diag(f"定时按键槽位已启用：{desc}（按住下限 "
                  f"{self._hold_min * 1000:.0f}ms）")

    def release_due(self, state=None, force=False):
        """抬起到期的定时键；主循环顶部无条件调用，保证任何分支都不会漏抬。

        force=True 用于 jc / 停机：不等按住时长，立刻把定时键全部松开。
        """
        now = time.monotonic()
        for slot in self._slots:
            due = float(slot.get("release_at") or 0.0)
            if not due or (not force and now < due):
                continue
            slot["release_at"] = 0.0
            if state is not None:
                held = state.get("timed_held") or {}
                left = int(held.get(slot["key"], 1)) - 1
                if left > 0:
                    # 同一按键被多个槽位同时按住：等最后一个到期再抬
                    held[slot["key"]] = left
                    continue
                held.pop(slot["key"], None)
            try:
                kb.up(slot["key"])
            except Exception as exc:
                log(f"定时槽位 #{slot['index']}（{slot['key']}）抬键失败"
                    f"（停止时会兜底释放）：{exc}")

    def _next_hold(self, hold):
        """本次按下的按住时长：基准（不低于下限）右偏随机。"""
        base = max(float(hold), self._hold_min)
        pct = max(0.0, self._hold_jitter)
        if not (CONFIG["human_enabled"] and CONFIG.get("human_lognorm_enabled", True)):
            value = base if pct <= 0 else base * random.uniform(1.0 - pct, 1.0 + pct)
            return max(self._hold_min, value)
        if pct <= 0:
            pct = 0.20
        return _human_hold_s(base, sigma=pct, min_s=self._hold_min)

    def _next_delay(self, interval):
        """下一次触发间隔：基准 × 右偏随机系数（中位≈基准，偶尔明显延后）。"""
        lo, hi = self._interval_jitter
        sigma = max(0.05, (abs(lo) + abs(hi)) / 2.0)
        if not (CONFIG["human_enabled"] and CONFIG.get("human_lognorm_enabled", True)):
            pct = random.uniform(min(lo, hi), max(lo, hi))
            if random.random() < 0.5:
                pct = -pct
            return max(0.05, float(interval) * (1.0 + pct))
        return _human_hold_s(float(interval), sigma=sigma, min_s=0.05)

    def poll(self, z_held, z_blocked=False, z_key_held=None, direction_keys=None,
             state=None):
        """检查到期槽位并触发，避免与当前按住的攻击键或方向键冲突。

        z_key_held 是当前实际按住的攻击键（群体攻击时可能是群体攻击键）。
        direction_keys 是双层挂机当前按住的方向键集合；冲突槽位延后触发，
        防止定时任务把状态机仍在使用的方向键抬掉。
        """
        if not self._slots:
            return
        # 先处理到期的松键：按住时长不再用 sleep 阻塞主循环，由这里统一抬起
        self.release_due(state)
        keys_in_use = {self._z_key}
        if z_key_held:
            keys_in_use.add(str(z_key_held).strip().lower())
        direction_keys = {
            str(key).strip().lower() for key in (direction_keys or ()) if key
        }
        for slot in self._slots:
            now = time.monotonic()
            if now - slot["last"] < slot["delay"]:
                continue
            if slot["key"] in direction_keys:
                if not slot.get("dir_skip"):
                    slot["dir_skip"] = True
                    _diag(f"定时槽位 #{slot['index']}（{slot['key']}）与按住的 "
                          "双层方向键冲突，松开后补一次")
                continue
            slot["dir_skip"] = False
            if slot["key"] in keys_in_use and z_blocked:
                # jc 在 jc 子区域：Z 槽位暂停（不更新 last，jc 离开后补一次）
                if not slot.get("jc_skip"):
                    slot["jc_skip"] = True
                    _diag(f"定时槽位 #{slot['index']}（{slot['key']}）因 jc 在 jc 子区域暂停")
                continue
            slot["jc_skip"] = False
            if slot["key"] in keys_in_use and z_held:
                # Z 正被 follow 按住：跳过本次，且不更新 last（松开后补一次）
                if not slot["z_skip"]:
                    slot["z_skip"] = True
                    _diag(f"定时槽位 #{slot['index']}（{slot['key']}）与按住中的 "
                        f"{slot['key'].upper()} 冲突，本次跳过，松开后补一次")
                continue
            slot["z_skip"] = False
            if slot.get("release_at"):
                continue                      # 上一次的按住还没抬完，等下一轮
            self._fire(slot, now, state)

    def _fire(self, slot, now, state=None):
        slot["last"] = now                   # 先记时间，避免异常后被反复重试刷屏
        slot["delay"] = self._next_delay(slot["interval"])
        # 3% 概率这次漏按：人类也会漏拍，避免长期严格等间隔
        if random.random() < 0.03:
            _diag(f"定时槽位 #{slot['index']}（{slot['key']}）本次跳过")
            return
        slot["count"] += 1
        hold = self._next_hold(slot["hold"])
        try:
            kb.down(slot["key"])
            # 不 sleep：记录到期时间，由 poll() 下一轮抬起，主循环不再被堵住
            slot["release_at"] = now + max(0.0, hold)
            if state is not None:
                held = state.setdefault("timed_held", {})
                held[slot["key"]] = int(held.get(slot["key"], 0)) + 1
        except Exception as exc:
            slot["release_at"] = 0.0
            try:
                kb.up(slot["key"])
            except Exception:
                pass
            log(f"定时槽位 #{slot['index']}（{slot['key']}）触发失败（忽略）：{exc}")
        # 触发日志按频率汇总：间隔短的多攒几次再打，间隔长的每次都能看到
        if now - slot["log_at"] >= max(5.0, min(slot["interval"], 60.0)):
            slot["log_at"] = now
            _diag(f"定时槽位 #{slot['index']}（{slot['key']}）累计触发 "
                f"{slot['count']} 次（每 {slot['interval']:.1f}s）")


# ====================================================================== #
# 自动吃药：宿主 OCR 识别血条/蓝条 → 低于设定百分比按加血 / 加蓝键
# ====================================================================== #
_VITAL_CACHE = {"key": None, "data": None}


def _vital_state_path() -> str:
    """宿主发布的血条/蓝条 OCR 状态文件路径（优先宿主注入的 vitals_state_path）。"""
    p = globals().get("vitals_state_path")
    if p:
        return str(p)
    if _KEY_CONFIG_PATH:
        return os.path.join(os.path.dirname(_KEY_CONFIG_PATH), "hpmp_state.json")
    return os.path.normpath(os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "hpmp_state.json"))


def _read_vital_state():
    """读取最新血蓝条状态（优先共享内存，回退 JSON 文件）；缺失/损坏/过期返回 None。"""
    path = _vital_state_path()
    shm_hit = False
    try:
        from app import shm_ipc as _shm_ipc
        got = _shm_ipc.read_channel(path, last_seq=_VITAL_CACHE.get("shm_seq"))
        if got is not None:
            seq, got_data = got
            shm_hit = True
            if got_data is not _shm_ipc.UNCHANGED and isinstance(got_data, dict):
                _VITAL_CACHE["shm_seq"] = seq
                _VITAL_CACHE["data"] = got_data
    except Exception:
        shm_hit = False
    if not shm_hit:
        try:
            st = os.stat(path)
            key = (st.st_mtime_ns, st.st_size)
            if key != _VITAL_CACHE["key"]:
                with open(path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                _VITAL_CACHE["key"] = key
                _VITAL_CACHE["data"] = data if isinstance(data, dict) else None
        except (OSError, ValueError):
            _VITAL_CACHE["key"] = None
            _VITAL_CACHE["data"] = None
    data = _VITAL_CACHE["data"]
    if not isinstance(data, dict):
        return None
    try:
        ts = float(data.get("ts") or 0.0)
    except (TypeError, ValueError):
        return None
    if ts <= 0 or time.time() - ts > float(
            CONFIG.get("potion_state_max_age_s", 3.0)):
        return None
    return data


def _release_potion(state, reason=""):
    """松开自动吃药按住的键（测谎/断线/停机兜底）。"""
    hold = state.get("potion_hold") if isinstance(state, dict) else None
    if not hold:
        return
    key = str(hold.get("key") or "")
    state["potion_hold"] = None
    if key:
        try:
            kb.up(key)
        except Exception:
            pass


def _potion_tick(state):
    """主循环每轮调用：先抬起到期药键，再按最新 OCR 百分比判断是否吃药。

    - 血量低于 hp_potion_pct 按加血键；蓝量低于 mp_potion_pct 按加蓝键；
    - 0 = 关闭；条件不满足 / OCR 状态过期 / 没识别到数字 → 不按；
    - 与攻击/方向键同名的药键跳过并提示一次，避免把按住中的键误抬；
    - 同类药两次触发间隔 potion_cooldown_s；按下后由后续 tick 抬键，不阻塞主循环。
    """
    if state.get("jc_suppress"):
        _release_potion(state, "测谎抑制")
        return
    hold = state.get("potion_hold")
    now = time.monotonic()
    if hold:
        if now >= float(hold.get("release_at") or 0.0):
            _release_potion(state, "按住结束")
        return
    hp_th = int(CONFIG.get("hp_potion_pct", 0) or 0)
    mp_th = int(CONFIG.get("mp_potion_pct", 0) or 0)
    if hp_th <= 0 and mp_th <= 0:
        return
    data = _read_vital_state()
    if not data:
        return
    # 勾选框总开关：宿主每轮实时写入 enabled；运行中勾选/取消都下一轮立即生效
    # （状态文件缺该字段时退回启动时读到的 key_config.potion_enabled）
    if not data.get("enabled", bool(CONFIG.get("potion_enabled", False))):
        return
    next_at = state.get("potion_next_at")
    if not isinstance(next_at, dict):
        next_at = state["potion_next_at"] = {}
    blocked = {str(ATTACK_KEY).strip().lower(),
               str(GROUP_ATTACK_KEY).strip().lower(),
               "left", "right", "up", "down"}
    blocked.update(str(k).strip().lower()
                   for k in (state.get("timed_held") or {}).keys())
    picked = None
    for kind, key_name, th, label in (
            ("hp", "hp", hp_th, "血量"),
            ("mp", "mp", mp_th, "蓝量")):
        if th <= 0:
            continue
        bar = data.get(key_name)
        if not isinstance(bar, dict) or not bar.get("ok"):
            continue
        try:
            pct = float(bar.get("pct"))
        except (TypeError, ValueError):
            continue
        if pct >= th:
            continue
        if now < float(next_at.get(kind) or 0.0):
            continue
        cfg_key = "heal_key" if kind == "hp" else "mana_key"
        key = str(CONFIG.get(cfg_key) or "").strip().lower()
        action = "按加血键" if kind == "hp" else "按加蓝键"
        picked = (kind, key, label, pct, th, action)
        break
    if picked is None:
        return
    kind, key, label, pct, th, action = picked
    if not key:
        _log_once(state, "potion_nokey_" + kind,
                  f"[吃药] {label} {pct:.0f}% < {th}% 但未设置药键，跳过")
        return
    if key in blocked:
        _log_once(state, "potion_key_conflict_" + kind + "_" + key,
                  f"[吃药] {('加血键' if kind == 'hp' else '加蓝键')} {key.upper()} "
                  "与攻击/方向键冲突，已跳过；请在界面换一个药键")
        return
    hold_s = random.uniform(0.06, 0.12)
    try:
        kb.down(key)
        state["potion_hold"] = {"key": key, "kind": kind,
                                "release_at": now + hold_s}
        next_at[kind] = now + float(CONFIG.get("potion_cooldown_s", 1.0))
    except Exception as exc:
        state["potion_hold"] = None
        log(f"[吃药] {action} {key.upper()} 失败（忽略）：{exc}")
        return
    log_at = state.get("potion_log_at")
    if not isinstance(log_at, dict):
        log_at = state["potion_log_at"] = {}
    if now - float(log_at.get(kind, 0.0)) >= 2.0:
        log_at[kind] = now
        log(f"[吃药] {label} {pct:.0f}% < {th}% → {action} {key.upper()}")


def _send_alert(state, zone, text):
    """按状态 + 分区域限频发送提醒。失败只记日志，不影响脚本。

    `notify_enabled=False`（默认）时直接返回：不调用 wechat、不产生阻塞，
    丢失判定的时序与松 Z 的时机保持不变。
    """
    if not CONFIG["notify_enabled"]:
        return
    if zone == "ok":
        state["zone"] = zone
        return
    now = time.monotonic()
    stamps = state.setdefault("alert_at", {})
    gap = now - stamps.get(zone, -1e9)
    limit = CONFIG["alert_repeat"] if zone == state.get("zone") else CONFIG["alert_cooldown"]
    state["zone"] = zone
    if gap < limit:
        return
    try:
        wechat.send(text, to=NOTIFY_TO)
        _diag(f"已发送微信提醒（{zone}，收件人={NOTIFY_TO}）")
    except Exception as exc:
        log(f"微信提醒发送失败（忽略，不影响脚本）：{exc}")
    stamps[zone] = now




def _log_once(state, key, text):
    """同一类提示只在状态变化时打印一次，避免刷屏。"""
    if state.get(key) == text:
        return
    state[key] = text
    log(text)









# ====================================================================== #
# 双层挂机模式（dual_layer）：绳子 + 安全区 + 跳跃切换层
# ====================================================================== #

def _rope_nearest_point(rope, px, py):
    """求绳子上距离 (px, py) 最近的点和距离。

    rope: {"p1": [x,y], "p2": [x,y]}，小地图局部坐标
    返回 ((nx, ny), dist) 或 (None, None)。
    """
    try:
        p1 = [float(v) for v in rope["p1"]]
        p2 = [float(v) for v in rope["p2"]]
    except (KeyError, TypeError, ValueError):
        return None, None
    dx = p2[0] - p1[0]
    dy = p2[1] - p1[1]
    L2 = dx * dx + dy * dy
    if L2 < 1e-6:
        return (p1[0], p1[1]), math.hypot(px - p1[0], py - p1[1])
    t = ((px - p1[0]) * dx + (py - p1[1]) * dy) / L2
    t = max(0.0, min(1.0, t))
    nx = p1[0] + t * dx
    ny = p1[1] + t * dy
    dist = math.hypot(px - nx, py - ny)
    return (nx, ny), dist


def _dl_rope_list(settings):
    """读出绳子列表：新格式 rope_lines 优先，旧版单根 rope_line 兼容。"""
    raw = None
    if isinstance(settings, dict):
        raw = settings.get("rope_lines")
    if not raw:
        raw = CONFIG.get("dual_layer_rope_lines")
    out = []
    if isinstance(raw, list):
        for r in raw:
            if not isinstance(r, dict) or not r.get("p1") or not r.get("p2"):
                continue
            try:
                out.append({
                    "p1": [float(r["p1"][0]), float(r["p1"][1])],
                    "p2": [float(r["p2"][0]), float(r["p2"][1])],
                })
            except (TypeError, ValueError, IndexError):
                continue
    if not out:
        legacy = None
        if isinstance(settings, dict):
            legacy = settings.get("rope_line")
        legacy = legacy or CONFIG.get("dual_layer_rope_line")
        if isinstance(legacy, dict) and legacy.get("p1") and legacy.get("p2"):
            try:
                out.append({
                    "p1": [float(legacy["p1"][0]), float(legacy["p1"][1])],
                    "p2": [float(legacy["p2"][0]), float(legacy["p2"][1])],
                })
            except (TypeError, ValueError, IndexError):
                pass
    return out


def _dl_rope_metrics(rope):
    """绳子几何：x=水平中心，top=上端 Y，bot=下端 Y；无效返回 None。"""
    try:
        p1, p2 = rope["p1"], rope["p2"]
        x1, y1 = float(p1[0]), float(p1[1])
        x2, y2 = float(p2[0]), float(p2[1])
    except (KeyError, TypeError, ValueError, IndexError):
        return None
    if math.hypot(x2 - x1, y2 - y1) <= 2.0:
        return None
    return {"x": (x1 + x2) / 2.0,
            "top": min(y1, y2), "bot": max(y1, y2)}


def _dl_tp_list(settings):
    """读出瞬移点列表（小地图局部坐标）。"""
    raw = None
    if isinstance(settings, dict):
        raw = settings.get("teleport_points")
    if raw is None:
        raw = CONFIG.get("dual_layer_teleport_points")
    out = []
    for p in raw or []:
        try:
            if isinstance(p, dict):
                out.append({"x": float(p.get("x") or 0),
                            "y": float(p.get("y") or 0)})
            else:
                out.append({"x": float(p[0]), "y": float(p[1])})
        except (TypeError, ValueError, IndexError):
            continue
    return out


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
                out.append({"x": float(p.get("x") or 0),
                            "y": float(p.get("y") or 0)})
            else:
                out.append({"x": float(p[0]), "y": float(p[1])})
        except (TypeError, ValueError, IndexError):
            continue
    return out


def _dl_layer(me_cy, safe_zones, ropes):
    """按安全区 Y 判定当前层：离哪个安全区的 Y 区间最近就算哪层。

    安全区按 Y 中点从上到下排序，上半数=upper、下半数=lower；
    只有 1 个安全区时用它自己的 Y 中点分上下；没有安全区时退回绳子几何。
    """
    zones = []
    for z in safe_zones or []:
        if not isinstance(z, dict):
            continue
        try:
            y = float(z.get("y") or 0)
            h = float(z.get("h") or 0)
        except (TypeError, ValueError):
            continue
        if h <= 0:
            continue
        zones.append((y, y + h, y + h / 2.0))
    if len(zones) >= 2:
        zones.sort(key=lambda t: t[2])

        def _dist(z):
            y0, y1, _mid = z
            if y0 <= me_cy <= y1:
                return 0.0
            return min(abs(me_cy - y0), abs(me_cy - y1))

        idx = min(range(len(zones)), key=lambda i: _dist(zones[i]))
        return "upper" if idx < len(zones) / 2.0 else "lower"
    if len(zones) == 1:
        _y0, _y1, mid = zones[0]
        return "upper" if me_cy < mid else "lower"
    tops, bots = [], []
    for r in ropes or []:
        m = _dl_rope_metrics(r)
        if m is None:
            continue
        tops.append(m["top"])
        bots.append(m["bot"])
    if tops:
        tops.sort()
        bots.sort()
        if me_cy <= tops[len(tops) // 2] + 1.0:
            return "upper"
        if me_cy >= bots[len(bots) // 2] - 1.0:
            return "lower"
    return None


def _dl_update_layer(state, raw, mm):
    """判层迟滞：连续 N 个新小地图帧一致 + 持续 window_s 才切换，避免边界抖动来回跳。

    以前只要求连续 2 帧（约 0.15s），层判定在 upper/lower 间 1-2s 内反复抖动，
    导致切层方向错乱。现在额外要求 pending_raw 持续稳定 ≥0.5s 才允许切换，
    抖动时保持旧的稳定层，不跟着噪声来回跳。
    """
    if raw is None:
        return state.get("dl_layer_stable")
    need = max(1, int(CONFIG.get("dual_layer_layer_confirm_frames", 3)))
    if not CONFIG.get("human_enabled", False):
        need = 1
    window_s = max(0.0, float(CONFIG.get("dual_layer_layer_stable_window_s", 0.5)))
    seq = getattr(mm, "seq", None)
    stamp = seq if seq is not None else getattr(mm, "ts", None)
    now = time.monotonic()
    stable = state.get("dl_layer_stable")
    if stable is None:
        state["dl_layer_stable"] = raw
        state["dl_layer_pending_raw"] = raw
        state["dl_layer_confirm"] = need
        state["dl_layer_pending_since"] = now
        state["dl_layer_last_seq"] = stamp
        return raw
    if stamp is not None and stamp == state.get("dl_layer_last_seq"):
        return stable
    state["dl_layer_last_seq"] = stamp
    if raw == state.get("dl_layer_pending_raw"):
        state["dl_layer_confirm"] = int(state.get("dl_layer_confirm") or 0) + 1
    else:
        state["dl_layer_pending_raw"] = raw
        state["dl_layer_confirm"] = 1
        state["dl_layer_pending_since"] = now
    pending_since = float(state.get("dl_layer_pending_since") or now)
    if (int(state.get("dl_layer_confirm") or 0) >= need
            and (window_s <= 0.0 or now - pending_since >= window_s)
            and raw != stable):
        state["dl_layer_stable"] = raw
        log(f"[双层挂机] 判层切换为 {raw}（连续 {need} 帧 + 稳定 {window_s:.1f}s）")
        return raw
    return state.get("dl_layer_stable")


def _dl_idle_wait_eff(base_s):
    """无怪切层阈值：拟人化开启时按右偏对数正态浮动，避免每次都卡在 5.000s。"""
    if not CONFIG.get("human_enabled", False):
        return float(base_s)
    return float(base_s) * _rand_s(
        CONFIG.get("dual_layer_idle_jitter", (0.8, 1.2)), 1.0)


def _dl_interrupt_for_fight(state, snap, mm, now,
                            max_above_px=None, max_below_px=None):
    """切层途中若攻击范围内出现可打的怪：取消切层，回 IDLE 先打。

    max_above_px / max_below_px 用来忽略明显在另一层的目标（屏幕像素）：
    下层阶段忽略“比 realme 高很多”的怪，上层下跳时忽略“比 realme 低很多”的怪。
    """
    if snap is None or mm is None:
        return False
    try:
        res = _attack_probe(snap, state, mm, False)
    except Exception:
        return False
    # 只信“真值/短暂续接”的 realme 位置。兜底（记忆过期后的平台中心/锚点）
    # 很可能落在另一层，拿它判定会反复打断下跳/走位。
    if state.get("probe_source") != "真值":
        return False
    has = bool(res[0])
    if has and (max_above_px is not None or max_below_px is not None):
        mbox, rbox = res[2], res[3]
        if mbox is not None and rbox is not None:
            m_cy = (float(mbox[1]) + float(mbox[3])) / 2.0
            r_cy = (float(rbox[1]) + float(rbox[3])) / 2.0
            dy = m_cy - r_cy
            if max_above_px is not None and dy < -float(max_above_px):
                has = False      # 怪在更上层，不属于当前层
            if max_below_px is not None and dy > float(max_below_px):
                has = False      # 怪在更下层，不打断下跳
    if not has:
        return False
    if state.get("dl_on_rope"):
        # 已经挂在绳子上：不要为打怪取消爬绳，否则下次重新抓绳的跳跃会把人跳下来
        return False
    _dl_release_dirs(state)
    state["dl_phase"] = "IDLE"
    state["dl_tp_target"] = None
    state["dl_drop_target"] = None
    state["dl_active_rope"] = None
    state["dl_drop_no_rope"] = False
    state["dl_drop_shift_until"] = None
    state["dl_drop_shift_dir"] = None
    state["dl_no_monster_since"] = None
    state["dl_idle_wait_eff"] = None
    state["dl_hesitate_until"] = None
    state["dl_tp_settle_until"] = None
    state["dl_tp_nudge_until"] = None
    state["dl_phase_enter_at"] = now
    _z_release(state, "双层挂机：切层途中发现可打目标")
    log("[双层挂机] 切层途中出现可打目标，取消切层先打怪")
    return True


def _dl_far_same_layer_target(snap, state, meta):
    """寻怪矩形里没目标时，找一只同层、更远的怪，避免停在瞬移点/绳子前。

    同层判定用屏幕纵向差（默认 ≤90px）；只认 realme 真值，兜底位置不追。
    返回 ((dx, dy, dist), meta) 或 None。
    """
    if snap is None or not meta.get("truth"):
        return None
    rm = meta.get("realme")
    if not rm:
        return None
    rx, ry = float(rm[0]), float(rm[1])
    # 同层判定要和攻击纵向范围一致，否则 dy 46~90px 的怪会被“追”却永远打不到，
    # 追击期间还会清零无怪计时 → 原地冻结、永不换层。
    _ady = float(CONFIG.get("attack_dy_max_px", 45))
    dy_max = float(CONFIG.get("dual_layer_same_layer_dy_px", _ady + 10.0))
    best = None
    cands = []
    for mon in _outer_class_dets(snap, MONSTER):
        try:
            mb = tuple(float(v) for v in mon.screen_xyxy)
            mx, my = (float(v) for v in mon.screen_center)
        except (TypeError, ValueError):
            continue
        if abs(my - ry) > dy_max:
            continue                      # 纵向差太大，视为另一层
        if _attack_blacklist_hit(state, mb):
            continue
        if _patrol_skip_hit(state, mb):
            continue
        d = math.hypot(mx - rx, my - ry)
        cand = {"box": mb, "center": (mx, my), "dist": d,
                "track_id": getattr(mon, "track_id", None)}
        cands.append(cand)
        if best is None or d < best["dist"]:
            best = cand
    if best is None:
        return None
    cands.sort(key=lambda c: c["dist"])
    d, mb, (mx, my) = best["dist"], best["box"], best["center"]
    return ((rx - mx, ry - my, d),
            {"box": mb, "target": (mx, my), "realme": (rx, ry),
             "truth": True, "candidates": len(cands), "candidate_list": cands,
             "source": meta.get("source")})


def _dl_tp_margin_ok(safe_zones, me_cx, me_cy, dx):
    """追怪瞬移方向的安全区余量是否足够；不够就只走位，防止跳下平台。"""
    if not safe_zones:
        return True
    lo, hi = _safe_zone_x_range(safe_zones, me_cy)
    if lo is None or hi is None:
        return True
    need = float(CONFIG.get("dual_layer_tp_edge_margin_px", 30.0))
    if abs(dx) < 2.0:
        return False
    if dx > 0:      # 怪物在左 → 瞬移方向 left
        return (me_cx - lo) >= need
    return (hi - me_cx) >= need


def _dl_pick_transition(state, me_cx, me_cy, tps, ropes, now, up_bound=None):
    """下层无怪：在瞬移点和绳子入口里选最近的一个。

    距离接近（默认 ≤3px）时瞬移点优先；被拉黑的瞬移点跳过。
    up_bound 为当前层上边界（多层挂机时传入）：向上切层只接受真正能往上爬
    的绳子——绳子必须跨越当前层上边界（绳顶越过上边界、绳底在上边界之下），
    否则整根绳都在本层内或挂在上一层，爬不出去（会表现为原地跳）。
    "人在绳顶之上"只在水平已贴到绳（|dx|≤8px）时才判断：小地图是斜视角，
    人物走到别的 X 后 Y 会变，跨 X 比较 Y 会误杀合法绳。
    返回 (dist, kind, item, priority) 或 None。
    """
    blocked = state.get("dl_tp_blocked") or {}
    # 顺手清掉已过期的拉黑项，避免长期运行一直累积
    for _k in [k for k, until in blocked.items()
               if float(until or 0.0) <= now]:
        blocked.pop(_k, None)
    rope_blocked = state.get("dl_rope_blocked") or {}
    for _k in [k for k, until in rope_blocked.items()
               if float(until or 0.0) <= now]:
        rope_blocked.pop(_k, None)
    tp_best = None
    for tp in tps:
        key = (round(tp["x"], 1), round(tp["y"], 1))
        if now < float(blocked.get(key) or 0.0):
            continue
        d = math.hypot(tp["x"] - me_cx, tp["y"] - me_cy)
        if tp_best is None or d < tp_best[0]:
            tp_best = (d, "tp", tp, 0)
    rope_best = None
    for rope in ropes:
        m = _dl_rope_metrics(rope)
        if m is None:
            continue
        rkey = (round(m["x"], 1), round(m["top"], 1), round(m["bot"], 1))
        if now < float(rope_blocked.get(rkey) or 0.0):
            continue
        # 向上切层只接受"能从下往上抓"的绳：
        #   · 水平已贴绳时，人不能站在绳顶之上（抓不到）；
        #   · 多层模式要求绳子真正跨越当前层上边界：绳顶越过上边界、绳底在上
        #     边界之下。绳顶没越过 → 整根绳在本层内；绳底也在上边界之上 →
        #     绳挂在上一层，本层够不到。两种情况都排除，避免原地跳。
        if (abs(float(m["x"]) - me_cx) <= 8.0
                and me_cy < float(m["top"]) - 1.0):
            continue
        if up_bound is not None and not math.isinf(float(up_bound)):
            if float(m["top"]) >= float(up_bound) - 1.0:
                continue
            if float(m["bot"]) < float(up_bound) - 1.0:
                continue
        d = math.hypot(m["x"] - me_cx, m["bot"] - me_cy)
        if rope_best is None or d < rope_best[0]:
            rope_best = (d, "rope", rope, 1)
    if tp_best is None:
        return rope_best
    if rope_best is None:
        return tp_best
    prefer_px = max(0.0, float(CONFIG.get("dual_layer_tp_prefer_px", 3.0)))
    return tp_best if tp_best[0] <= rope_best[0] + prefer_px else rope_best


def _sleep_cancellable(state, seconds):
    """小步睡眠：测谎抑制开始就提前返回 False，避免长按键里读不到状态。"""
    end = time.monotonic() + max(0.0, float(seconds))
    while True:
        if state.get("jc_suppress"):
            return False
        left = end - time.monotonic()
        if left <= 0:
            return True
        sleep(min(left, 0.02))


def _dl_move_stuck(state, phase, me_cx, now, window_s=1.2, min_px=0.8):
    """水平走位卡住检测（按阶段自动重置）。

    APPROACH / MOVE_TO_TP 原来只有 25s 总超时，撞墙或被地形挡住时会一直按着
    方向键直到超时。这里在同一阶段内观察 X 位移：连续 window_s 秒移动不足
    min_px 就判定被挡，交给调用方换入口。
    """
    token = (phase, state.get("dl_phase_enter_at"))
    if state.get("dl_move_token") != token:
        state["dl_move_token"] = token
        state["dl_move_first_x"] = me_cx
        state["dl_move_first_at"] = now
        return False
    t0 = float(state.get("dl_move_first_at") or now)
    if now - t0 < window_s:
        return False
    moved = abs(me_cx - float(state.get("dl_move_first_x") or me_cx))
    state["dl_move_first_x"] = me_cx
    state["dl_move_first_at"] = now
    return moved < min_px


def _dl_teleport_up(state):
    """在瞬移点按「上 + 瞬移键」切到上层；返回按键注入是否成功。"""
    tele = str(CONFIG.get("teleport_key") or "g").strip().lower()
    gap = _rand_ms(CONFIG.get("patrol_teleport_gap_ms", (24, 56)))
    g_pair = CONFIG.get("patrol_teleport_key_hold_ms") or (40.0, 70.0)
    try:
        g_lo, g_hi = float(g_pair[0]), float(g_pair[1])
    except (TypeError, ValueError, IndexError):
        g_lo, g_hi = 40.0, 70.0
    if g_hi < g_lo:
        g_lo, g_hi = g_hi, g_lo
    g_hold_ms = _rand_ms((max(1.0, g_lo), max(1.0, g_hi))) * 1000.0
    d_hold = _rand_ms(CONFIG.get("patrol_teleport_dir_hold_ms",
                                (70, 110)))
    settle = _rand_ms(CONFIG.get("patrol_teleport_settle_ms",
                                (30, 60)))
    if CONFIG["human_enabled"]:
        pre = _rand_ms((50, 150))
        _diag(f"[拟人化] 换层瞬移起手 {pre*1000:.0f}ms")
        if not _sleep_cancellable(state, pre):
            return False
    _release_inputs(state, "瞬移点换层前松开已有按键")
    ok = True
    try:
        kb.down("up")
        state["dir_held"] = "up"
        if not _sleep_cancellable(state, gap):
            return False
        kb.down(tele)
        state["tp_g_held"] = True
        if not _sleep_cancellable(state, g_hold_ms / 1000.0):
            return False
        kb.up(tele)
        state["tp_g_held"] = False
        if not _sleep_cancellable(state, d_hold):
            return False
        kb.up("up")
        state["dir_held"] = None
    except Exception as exc:
        ok = False
        log(f"[双层挂机] 瞬移点按键失败：{exc}")
    finally:
        _release_teleport_key(state, "瞬移点换层收尾")
        _release_dir(state, "瞬移点换层收尾")
        _sleep_cancellable(state, settle)
    return ok


def _rope_valid(rope):
    """检查绳子数据是否有效（两个端点齐全且不重合）。"""
    if not rope:
        return False
    try:
        p1 = [float(v) for v in rope.get("p1", [])]
        p2 = [float(v) for v in rope.get("p2", [])]
    except (TypeError, ValueError):
        return False
    if len(p1) < 2 or len(p2) < 2:
        return False
    return math.hypot(p2[0] - p1[0], p2[1] - p1[1]) > 2.0


def _safe_zone_x_range(safe_zones, me_cy, y_tol=4.0):
    """按当前层取安全区的 X 范围，返回 (min_left, max_right)。

    只取“一块”安全区，绝不把多块取并集：
    - 多块 Y 区间因容差重叠时，取 Y 中点离 me_cy 最近的那块；
    - 跳跃/换层瞬间一块都不覆盖时，同样取最近的那块。
    并集会把另一层更宽的边界算进来（上层 117 / 下层 158 取并集 → 158），
    角色在上层也能走到 158，直接走出平台。
    """
    if not safe_zones:
        return (None, None)
    zones = []
    for z in safe_zones:
        try:
            zx, zy, zw, zh = (float(z.get("x", 0)), float(z.get("y", 0)),
                              float(z.get("w", 0)), float(z.get("h", 0)))
        except (AttributeError, TypeError, ValueError):
            continue
        if zw <= 0:
            continue
        zones.append((zx, zx + zw, zy, zh))
    if not zones:
        return (None, None)
    covered = [v for v in zones
               if v[3] <= 0 or (v[2] - y_tol <= me_cy <= v[2] + v[3] + y_tol)]
    pool = covered or zones
    zx0, zx1, zy, zh = min(
        pool, key=lambda v: abs(me_cy - (v[2] + v[3] / 2.0)))
    return (zx0, zx1)


def _safe_zone_contains(safe_zones, px, py, padding_px=15.0):
    """检查点 (px, py) 是否在任一安全区内。

    仅检查 X 坐标（水平范围），Y 方向不限制——因为 Y 是绳子上/下切换层的方向，
    跳跃时 Y 必然大幅变化，安全区只管水平范围不跑出。

    padding_px: 安全区边界外的宽容像素（默认 15px），覆盖绳子在安全区边界空档、
                跳跃时 X 轻微漂移等常见情况。
    """
    if not safe_zones:
        return True       # 没设安全区视为不限制
    for z in safe_zones:
        try:
            x, y, w, h = (float(z.get("x", 0)), float(z.get("y", 0)),
                          float(z.get("w", 0)), float(z.get("h", 0)))
        except (AttributeError, TypeError, ValueError):
            continue
        if w <= 0:
            continue
        # 只检查 X 在范围内，Y 完全跳过；加 padding 覆盖边界空档和跳跃漂移
        if x - padding_px <= px <= x + w + padding_px:
            return True
    return False


def _safe_zone_nearest_edge(safe_zones, px, padding_px=15.0):
    """找到离 px 最近的安全区 X 边界。

    返回 (target_x, direction, dist)：
      - target_x: 目标边界的 X 坐标
      - direction: 应该往哪个方向走才能回到安全区 ("left" 或 "right")
      - dist: 距离边界还有多远
    如果 px 已经在某个安全区内（含 padding 宽容）→ 返回 (None, None, 0.0)
    """
    if not safe_zones:
        return (None, None, 0.0)
    best = None   # (target_x, direction, dist)
    for z in safe_zones:
        try:
            x = float(z.get("x", 0))
            w = float(z.get("w", 0))
        except (AttributeError, TypeError, ValueError):
            continue
        if w <= 0:
            continue
        right = x + w
        if px < x - padding_px:
            # 在安全区左边界的 padding 之外 → 往右走到 x（正好到边界）
            d = (x - padding_px) - px
            cand = (x - padding_px, "right", d)
        elif px > right + padding_px:
            # 在安全区右边界的 padding 之外 → 往左走到 right
            d = px - (right + padding_px)
            cand = (right + padding_px, "left", d)
        else:
            # 已经在安全区或 padding 宽容范围内 → 不算越界
            return (None, None, 0.0)
        if best is None or cand[2] < best[2]:
            best = cand
    return best or (None, None, 0.0)


def _dl_get_realme_local(mm, snap):
    """获取 realme 的小地图局部坐标。返回 (lx, ly) 或 None。"""
    zone = getattr(mm, "zone", None)
    if zone is None:
        return None
    ox, oy = float(zone[0]), float(zone[1])
    thr = float(CONFIG.get("realme_attack_min_conf", 0.30))
    realmes = _outer_class_dets(snap, REALME, thr)
    if not realmes:
        return None
    best = max(realmes, key=lambda d: float(getattr(d, "conf", 0.0)))
    try:
        rx, ry = (float(v) for v in best.screen_center)
    except (TypeError, ValueError, IndexError):
        return None
    return (rx - ox, ry - oy)


def _dl_dir_down(state, key):
    """按下一个方向键，管理 state['dl_dirs'] set。

    水平换向（left↔right）与平台/巡逻共用 _human_turn_transition：相反方向还按着时，
    先让旧方向继续走一小段 human_turn_follow_ms，收脚后按 human_turn_windup_ms
    的枢轴间隔再按新方向，可选过冲反按；该层首次起步补一次很短的确认延迟。
    上/下键是爬绳状态切换，不做转身过渡。
    """
    state.setdefault("dl_dirs", set())
    if key not in ("left", "right"):
        try:
            if key not in state["dl_dirs"]:
                kb.down(key)
                state["dl_dirs"].add(key)
        except Exception:
            pass
        return
    opposite = "right" if key == "left" else "left"
    try:
        if key in state["dl_dirs"]:
            # 已经按住目标方向：把可能残留的反方向松开即可
            if opposite in state["dl_dirs"]:
                _dl_dir_up(state, opposite)
            return
        reverse_held = opposite in state["dl_dirs"]
        # old_key 明确给 ""（没有旧键），避免把平台挂机按住的键误当成旧方向；
        # 枢轴优先用 human_turn_windup_ms，缺字段才回退双层自己的间隔。
        turned = _human_turn_transition(
            state, key,
            old_key=opposite if reverse_held else "",
            release=lambda: _dl_dir_up(state, opposite),
            pivot_pair=(CONFIG.get("human_turn_windup_ms")
                        or CONFIG.get("dual_layer_direction_change_gap_ms")))
        if not turned and CONFIG.get("human_enabled", False):
            # 该层首次起步：一次很短的确认延迟，和平台走位保持一致
            sleep(_rand_ms(CONFIG.get("platform_press_reaction_ms", (0, 0))))
        kb.down(key)
        state["dl_dirs"].add(key)
        # 按下方向键后角色转向该侧：同步朝向，回到 IDLE 打怪时可直接复用。
        state["realme_facing"] = key
        state["realme_facing_at"] = time.monotonic()
        state["facing_cmd_at"] = time.monotonic()
    except Exception:
        pass


def _dl_dir_up(state, key):
    """松开一个方向键。"""
    state.setdefault("dl_dirs", set())
    if key in state["dl_dirs"]:
        try:
            kb.up(key)
        except Exception:
            pass
        state["dl_dirs"].discard(key)


def _dl_release_dirs(state):
    """松开所有双层挂机按住的方向键。"""
    for key in list(state.get("dl_dirs", set())):
        _dl_dir_up(state, key)
    state["dl_dirs"] = set()


def _dl_jump(state, grab=False):
    """执行一次跳跃（jump_key 按下 → 松开）。

    grab=True 表示"起跳抓绳"：抓绳本来就要在贴绳位置跳，
    此时只禁止已真正锁绳（dl_climb_latched）的情况，
    不能因为几何贴绳（dl_on_rope 的 climbing 分支）把这一跳吞掉，
    否则甜区起跳只会按方向键、原地左右走，看起来像"跳反"。
    """
    if grab:
        if state.get("dl_climb_latched"):
            return
    elif state.get("dl_on_rope"):
        # 已经挂在绳子上：再按跳就是主动下绳，直接忽略。
        # 但下跳阶段（DROP_DOWN）的跳键被吞会导致“下跳 4 次仍未下去”，
        # 这里打一行诊断，确认是不是残留的锁绳状态把跳键吃了。
        if state.get("dl_phase") == "DROP_DOWN":
            log(f"[双层挂机][诊断] 下跳跳键被 dl_on_rope 吞掉"
                f"（latched={1 if state.get('dl_climb_latched') else 0}，"
                f"phase={state.get('dl_phase')}）")
        return
    # 在绳上的保护由上面的 dl_on_rope 负责（已锁绳 / 几何贴绳即可）；
    # 不再用"外层姿态=中间"无条件禁跳——贴绳抓绳时模型常报中间，
    # 会把抓绳必需的那一跳吞掉，表现为站在绳下不跳。
    key = str(CONFIG.get("jump_key", "c"))
    try:
        kb.down(key)
        # _rand_ms 已返回秒，不能再除 1000（否则跳键按住时长≈0）
        sleep(_rand_ms(CONFIG["platform_jump_hold_ms"]))
        kb.up(key)
    except Exception:
        pass


# 双层挂机按键名映射
_DL_HOLD_KEYS = ("up", "down", "left", "right")


def _dl_rope_region(me_cx, me_cy, me_h, rope_x, top_y, bot_y, x_tol):
    """判断角色相对绳子在哪：above=上层平台 / below=下层平台 / climbing=在绳子上。

    用黄菱形**中心点**判定（不是边缘），避免站在平台边缘时被误判成在绳子上：
      - 中心在绳子上端以上 → above
      - 中心在绳子下端以下 → below
      - 中心在绳子 Y 范围内 + X 对齐绳子 → climbing（挂在绳子上 X 会被吸附到绳子 X）
      - 中心在绳子 Y 范围内但 X 没对齐 → 站在平台边缘，按 Y 归到上层/下层
    """
    mid_y = (top_y + bot_y) / 2.0
    if me_cy < top_y:
        return "above"
    if me_cy > bot_y:
        return "below"
    if abs(me_cx - rope_x) <= x_tol:
        return "climbing"
    return "above" if me_cy < mid_y else "below"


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
            zone = min(safe_zones,
                       key=lambda z: abs(float(z.get("x", 0.0))
                                          + float(z.get("w", 0.0)) / 2.0 - me_cx))
            zone_cx = (float(zone.get("x", 0.0))
                       + float(zone.get("w", 0.0)) / 2.0)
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


def _ml_levels(settings, drops, ropes=None, tps=None) -> list:
    """多层挂机层级表：显式 levels 优先，否则按连接器 Y 聚类自动推导。

    锚点 = 下跳点 Y + 绳子两端 Y + 瞬移点 Y（都是“层”的标志物），
    少于 2 层返回 []。
    """
    raw = settings.get("levels") if isinstance(settings, dict) else None
    if isinstance(raw, list) and raw:
        out = []
        for i, lv in enumerate(raw):
            try:
                out.append({"id": i,
                            "y_min": float(lv["y_min"]),
                            "y_max": float(lv["y_max"])})
            except (TypeError, ValueError, KeyError):
                continue
        if len(out) >= 2:
            out.sort(key=lambda v: v["y_min"])
            for i, lv in enumerate(out):
                lv["id"] = i
            return out
    ys = []
    for dp in drops or []:
        try:
            ys.append(float(dp["y"]))
        except (TypeError, ValueError, KeyError):
            continue
    for r in ropes or []:
        for key in ("p1", "p2"):
            p = r.get(key) if isinstance(r, dict) else None
            if isinstance(p, (list, tuple)) and len(p) >= 2:
                try:
                    ys.append(float(p[1]))
                except (TypeError, ValueError):
                    pass
    for tp in tps or []:
        try:
            ys.append(float(tp["y"]))
        except (TypeError, ValueError, KeyError):
            continue
    # 安全区也算层锚点：每块安全区都画在某一层平台上，
    # 用它的 Y 中点可以补上“该层没有下跳点/绳端/瞬移点”的空缺。
    _zones = settings.get("safe_zones") if isinstance(settings, dict) else None
    if not _zones:
        _zones = CONFIG.get("dual_layer_safe_zones") or []
    for z in _zones or []:
        try:
            ys.append(float(z.get("y", 0)) + float(z.get("h", 0)) / 2.0)
        except (AttributeError, TypeError, ValueError):
            continue
    if len(ys) < 2:
        return []
    ys.sort()
    cluster = float(CONFIG.get("multi_layer_level_cluster_px", 8.0))
    centers = []
    for y in ys:
        if centers and y - centers[-1] <= cluster:
            centers[-1] = (centers[-1] + y) / 2.0
        else:
            centers.append(y)
    if len(centers) < 2:
        return []
    edges = [(a + b) / 2.0 for a, b in zip(centers, centers[1:])]
    out = []
    for i in range(len(centers)):
        out.append({
            "id": i,
            "y_min": float("-inf") if i == 0 else edges[i - 1],
            "y_max": float("inf") if i == len(centers) - 1 else edges[i],
        })
    return out


def _ml_level_of(me_cy, levels):
    for lv in levels or []:
        if float(lv["y_min"]) <= me_cy < float(lv["y_max"]):
            return int(lv["id"])
    return None


def _ml_route_dir(state, level, levels) -> str:
    """多层挂机路由：到顶转下、到底转上，中间层保持当前巡层方向。"""
    if level is None or not levels:
        return "down"
    d = str(state.get("ml_dir") or "down")
    if int(level) <= 0:
        d = "down"
    elif int(level) >= len(levels) - 1:
        d = "up"
    state["ml_dir"] = d
    return d


def _ml_note_transition(state, now) -> bool:
    """只在真正启动一次换层时计数；无入口重试不计入，避免假暂停。"""
    last_sw = float(state.get("ml_switch_at") or 0.0)
    if now - last_sw > 20.0:
        state["ml_switch_n"] = 0
    n_sw = int(state.get("ml_switch_n") or 0) + 1
    if n_sw > int(CONFIG.get("multi_layer_max_transitions", 6)):
        log("[多层挂机] 20s 内连续换层过多，暂停切层 5s"
            "（检查下跳点/绳子/瞬移点配置是否成环）")
        state["ml_switch_n"] = 0
        state["ml_pause_until"] = now + 5.0
        return False
    state["ml_switch_n"] = n_sw
    state["ml_switch_at"] = now
    return True


def _dl_block_failed_connector(state, kind, now):
    """把本轮失败的连接器置入短期冷却，返回可见日志文本。"""
    try:
        if kind == "drop":
            item = state.get("dl_drop_used")
            if item is None:
                return None
            key = (round(float(item[0]), 1), round(float(item[1]), 1))
            block_s = _rand_s(CONFIG.get("multi_layer_drop_block_s", (8.0, 15.0)), 10.0)
            state.setdefault("dl_drop_blocked", {})[key] = now + block_s
            return f"下跳点 ({key[0]:.1f},{key[1]:.1f}) 冷却 {block_s:.0f}s"
        if kind == "tp":
            item = state.get("dl_tp_target")
            if not isinstance(item, dict) or item.get("x") is None:
                return None
            key = (round(float(item["x"]), 1), round(float(item["y"]), 1))
            block_s = _rand_s(CONFIG.get("dual_layer_tp_block_s", 20.0), 20.0)
            state.setdefault("dl_tp_blocked", {})[key] = now + block_s
            return f"瞬移点 ({key[0]:.1f},{key[1]:.1f}) 冷却 {block_s:.0f}s"
        item = state.get("dl_active_rope")
        if not isinstance(item, dict) or item.get("x") is None:
            return None
        key = (round(float(item["x"]), 1), round(float(item["top"]), 1),
               round(float(item["bot"]), 1))
        block_s = _rand_s(CONFIG.get("dual_layer_tp_block_s", 20.0), 20.0)
        state.setdefault("dl_rope_blocked", {})[key] = now + block_s
        return f"绳子 X={key[0]:.1f} 冷却 {block_s:.0f}s"
    except (KeyError, TypeError, ValueError):
        return None
