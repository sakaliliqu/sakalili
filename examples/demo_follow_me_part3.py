

def _attack_cycle(state, why: str, snap, mbox, rbox) -> None:
    """锁定最近 monster → 按一次左右方向键 → 按住攻击键持续打。

    寻怪优化（均可用配置关掉退回原行为）：
    - 锁定迟滞：新目标明显更近才换目标，否则保持锁定；
    - 速度预测：按锁定目标最近几帧估速，预测点用于判左右与算纵向差；
    - 纵向判定：纵向差超阈值时不空挥，释放并跳跃走位（保持锁定）；
    - 打不到退避：同一目标攻击太久没消失 → 拉黑该位置并换目标；
    - 范围缓冲带：保持锁定时攻击范围四周内缩，防边界反复进出（默认关闭）。
    - _z_release 负责打印“何时释放、为什么”，本函数打印“锁定/换目标”。
    """
    if state.get("jc_suppress"):
        return
    # 调用方（巡逻到站定）已经等过一次时，用这个标记跳过多余的「新目标反应」；
    # 在这里统一消费，避免提前 return 的路径把标记留到下一次锁定。
    no_extra_reaction = bool(state.pop("atk_no_reaction", False))
    lock = state.get("attack_lock")
    prev_lock = lock
    switched = False
    seq = getattr(snap, "seq", None)
    now = time.monotonic()
    facing_db = max(0.0, float(CONFIG.get("attack_facing_deadband_px", 12.0)))
    if lock:
        found = _find_locked_monster(snap, lock.get("box"), rbox, state=state,
                                     track_id=lock.get("track_id"))
        if found is not None:
            rcx, rcy = _box_center(rbox) if rbox is not None else (0.0, 0.0)
            lcx, lcy = _box_center(found)
            locked_dist = _dist((lcx, lcy), (rcx, rcy))
            switch = False
            if (CONFIG.get("attack_lock_hysteresis", True)
                    and now >= float(lock.get("hold_until") or 0.0)
                    and mbox is not None and rbox is not None
                    and not _same_monster(lock.get("box"), mbox)):
                ncx, ncy = _box_center(mbox)
                new_dist = _dist((ncx, ncy), (rcx, rcy))
                margin = float(CONFIG.get("attack_switch_margin", 0.4))
                threshold = locked_dist * (1.0 - margin)
                near_pct = ((1.0 - new_dist / locked_dist) * 100.0
                            if locked_dist > 0 else 0.0)
                if new_dist < threshold:
                    switch = True
                    switched = True
                    state["atk_switch_reason"] = (
                        f"换目标→新目标近 {near_pct:.0f}%"
                        f"（阈值 {margin * 100:.0f}%）")
                    _diag(f"[攻击] 换目标→新目标近 {near_pct:.0f}%"
                        f"（阈值 {margin * 100:.0f}%）：{MONSTER} 距 {REALME} "
                        f"{locked_dist:.0f}→{new_dist:.0f}px")
                    _z_release(state, f"换目标：新目标近 {near_pct:.0f}%"
                                      f"（阈值 {margin * 100:.0f}%）")
                    # 换目标犹豫：释放旧锁后随机等一下再建
                    # 新锁，避免"秒切"像自动瞄准。
                    if CONFIG["human_enabled"]:
                        try:
                            _n_tgt = len(_outer_class_dets(snap, MONSTER, 0.30))
                        except Exception:
                            _n_tgt = 0
                        pause = _human_switch_s(CONFIG["human_attack_switch_ms"],
                                                _n_tgt)
                        _diag(f"[拟人化] 换目标犹豫 {pause*1000:.0f}ms"
                              + (f"（候选 {_n_tgt}）" if _n_tgt else ""))
                        sleep(pause)
                else:
                    _log_keep_lock(state, near_pct, margin)
            if not switch:
                if now >= float(lock.get("hold_until") or 0.0):
                    lock["hold_until"] = now + float(CONFIG.get("attack_lock_hold_s", 0.15))
                lock["box"] = found      # 跟踪锁定怪位置，避免框抖动导致误换目标
                held = now - float(lock.get("since", lock.get("t", now)))
                giveup_s = _jit_s(state, "atk_giveup",
                                  CONFIG.get("attack_giveup_s", 6.0), 6.0,
                                  seed=lock.get("since", lock.get("t")))
                if (CONFIG.get("attack_giveup_enabled", True)
                        and held >= giveup_s):
                    retreat_s = _rand_s(CONFIG.get("attack_retreat_s", 3.0), 3.0)
                    bl = state.setdefault("attack_blacklist", [])
                    bl.append((tuple(float(v) for v in found), now + retreat_s))
                    state["attack_blacklist_ver"] = int(
                        state.get("attack_blacklist_ver", 0)) + 1
                    state["atk_retreat"] = True
                    state["atk_switch_reason"] = "退避"
                    state["atk_dy"] = None
                    _diag(f"[攻击] 退避触发：同一目标 {held:.0f}s 未消失 → "
                        f"换目标/换站位（黑名单 {retreat_s:.0f}s）")
                    _z_release(state, f"同一目标攻击 {held:.0f}s 未消失，退避")
                    return           # 本帧不攻击，下一帧由 probe 重新选目标
                px, py, vx, vy = _predict_attack_point(lock, found, seq, now)
                state["atk_predict_xy"] = (px, py)
                ady = abs(py - rcy)
                state["atk_dy"] = ady
                if _attack_skirmish_retreat(state, found, rbox):
                    state["attack_lock"] = lock
                    return
                _diag(f"[攻击] 预测=({px:.0f},{py:.0f}) "
                      f"v=({vx:.0f},{vy:.0f})")
                # 用预测点判左右：方向真的翻转才补按一次（间隔右偏随机，中位约 0.42s）。
                # 目标在正前死区内时保持原朝向，避免抖动几像素就左右来回点。
                _dx_pred = px - rcx
                side = (lock.get("key") if abs(_dx_pred) <= facing_db
                        else ("left" if _dx_pred < 0 else "right"))
                tap_gap_s = float(lock.get("tap_gap_s") or _attack_tap_gap_s())
                _cad_turn = _get_attack_cadence(state)
                _cad_ready = (_cad_turn is None or _cad_turn.ready(now))
                if (CONFIG.get("attack_predict_enabled", True)
                        and _cad_ready
                        and lock.get("key") != side
                        and now - float(lock.get("tap_at", 0.0)) >= tap_gap_s):
                    old_side = lock.get("key")
                    lock["key"] = side
                    lock["tap_at"] = now
                    lock["tap_gap_s"] = _attack_tap_gap_s()
                    state["atk_key"] = side
                    _diag(f"[攻击] 方向跟随预测点：x={px:.0f} vs {REALME} "
                        f"x={rcx:.0f} → {side.upper()}")
                    facing = _known_facing(state)
                    if facing == side:
                        # realme 后缀显示角色本来就朝目标这一侧：不补方向键，
                        # 避免多余的左右点按造成画面抽动。
                        _diag(f"[拟人化] 朝向已对正 {side.upper()}，不补方向键")
                    else:
                        # P2-H8: 若当前持续按住攻击键，先松开攻击键再发转向点按，
                        # 根治连发按住状态吞转向键的问题；下一拍由 _attack_key_hold 重按并 mark()。
                        if state.get("z_held"):
                            _hk = (str(state.get("atk_key_held") or ATTACK_KEY)
                                   .strip().lower() or ATTACK_KEY)
                            try:
                                kb.up(_hk)
                            except Exception as exc:
                                log(f"换向松开 {_hk.upper()} 失败（忽略）：{exc}")
                            state["z_held"] = False
                            state["atk_key_held"] = None
                            sleep(0.02)
                        # 拟人化：攻击换向枢轴 + 可选反按（连续过渡，不等识别帧）
                        if CONFIG["human_enabled"] and old_side:
                            gap = _rand_ms(CONFIG["human_atk_turn_windup_ms"])
                            _diag(f"[拟人化] 攻击换向枢轴 {gap*1000:.0f}ms "
                                  f"（{old_side.upper()}→{side.upper()}）")
                            sleep(gap)
                            ovs = float(CONFIG.get("human_turn_overshoot_tap_ms", 0) or 0)
                            if (ovs > 0 and random.random() < float(
                                    CONFIG.get("human_turn_overshoot_prob", 0.3))):
                                try:
                                    _tap_key(old_side, f"攻击换向反按 {old_side.upper()}", ovs)
                                except Exception as exc:
                                    log(f"攻击换向反按 {old_side.upper()} 失败（忽略）：{exc}")
                        _tap_dir_once(state, side)
                        _tap_hesitation("攻击换向")
                dy_max = float(CONFIG.get("attack_dy_max_px", 45))
                # 按“框边缘纵向间隙”判断是否真的打不到：探针能命中就说明在
                # 攻击范围内，不能只因为中心差大就跳（realme 框很高，中心差
                # 经常 >45px 但其实完全打得到，之前会边打边不停跳）。
                try:
                    _rh = max(0.0, float(rbox[3]) - float(rbox[1]))
                    _mh = max(0.0, float(mbox[3]) - float(mbox[1]))
                    vgap = max(0.0, ady - (_rh + _mh) / 2.0)
                except (TypeError, ValueError, IndexError):
                    vgap = ady
                if (CONFIG.get("attack_vertical_enabled", True)
                        and vgap > max(
                            dy_max,
                            float(ATTACK_RANGE.get("up", 0.0)),
                            float(ATTACK_RANGE.get("down", 0.0)))):
                    state["atk_switch_reason"] = "纵向走位"
                    if not state.get("atk_vertical_active"):
                        # 同一段纵向偏差只在进入时释放/记一条，避免逐帧刷屏
                        state["atk_vertical_active"] = True
                        state["atk_vjump_gap_s"] = _attack_vertical_jump_gap_s()
                        _z_release(state, f"纵向间隙 {vgap:.0f}px 超过阈值，先走位")
                        state["attack_lock"] = lock     # 保持锁定，下一帧重新判定
                        _diag(f"[攻击] 纵向边缘间隙 {vgap:.0f}px>{dy_max:.0f}px → "
                            f"跳跃走位（不空挥）")
                    jump_s = float(state.get("atk_vjump_gap_s")
                                   or _attack_vertical_jump_gap_s())
                    if now - float(state.get("atk_vjump_at", 0.0)) >= jump_s:
                        state["atk_vjump_at"] = now
                        state["atk_vjump_gap_s"] = _attack_vertical_jump_gap_s()
                        _tap_jump(f"纵向间隙 {vgap:.0f}px", state)
                    return
                state["atk_vertical_active"] = False
                _attack_key_hold(state)
                return
        else:
            # 锁定怪消失，或已越出「保持小框」（范围缓冲带）
            band = CONFIG.get("attack_band_enabled", False)
            still = (_find_locked_monster(snap, lock.get("box"), rbox,
                                          band_margin=0.0, state=state,
                                          track_id=lock.get("track_id"))
                     if band else None)
            reason = ("保持小框超界" if still is not None
                      else "锁定的 monster 已消失/离开攻击范围")
            if still is not None:
                # 刚越出保持小框：给同一目标一个短冷却，避免逐帧「释放→重锁」抖动
                block_s = float(CONFIG.get("attack_band_block_s", 0.8))
                state["attack_band_block"] = {
                    "box": tuple(float(v) for v in still),
                    "until": now + block_s,
                }
            state["atk_switch_reason"] = reason
            _schedule_z_release(state, reason)
    if mbox is None or rbox is None:
        return
    blk = state.get("attack_band_block")
    if blk:
        bbox = blk.get("box")
        until = float(blk.get("until") or 0.0)
        if (now < until and bbox is not None
                and _same_monster(bbox, mbox)):
            if now - float(state.get("atk_band_log_at", 0.0)) >= 1.0:
                state["atk_band_log_at"] = now
                _diag(f"[攻击] 缓冲带冷却：同一目标刚越出保持小框，"
                    f"剩余 {until - now:.1f}s 暂不重新锁定")
            return
        state["attack_band_block"] = None
    mx, my = _box_center(mbox)
    rx, ry = _box_center(rbox)
    dx_lock = mx - rx
    key = "left" if dx_lock < 0 else "right"
    if _attack_skirmish_retreat(state, mbox, rbox):
        return
    side = "左侧" if key == "left" else "右侧"
    now = time.monotonic()
    state["attack_lock"] = {"box": tuple(float(v) for v in mbox),
                            "key": key, "t": now, "since": now,
                            "track_id": state.get("attack_probe_track_id"),
                            "hold_until": now + float(CONFIG.get("attack_lock_hold_s", 0.15)),
                            "hist": [(seq, now, mx, my)], "tap_at": now,
                            "tap_gap_s": _attack_tap_gap_s()}
    state["attack_band_block"] = None
    state["atk_key"] = key
    state["atk_count"] = int(state.get("atk_count", 0)) + 1
    state["atk_predict_xy"] = (mx, my)
    state["atk_dy"] = abs(my - ry)
    state["atk_retreat"] = False
    state["atk_vertical_active"] = False
    if prev_lock is None:
        state["atk_switch_reason"] = "锁定"
    dist = _dist((mx, my), (rx, ry))
    tag = "换目标→" if prev_lock is not None else "锁定"
    tap_ms = _tap_hold_ms()
    atk_key = _attack_key_for_state(state)
    # 目标基本在正前、刚朝该方向移动，或 realme 后缀显示角色已朝向该侧：
    # 不再补一次方向点按，直接按住攻击键，避免「停 → 点一下 → 再打」的顿挫。
    centered = abs(dx_lock) <= facing_db
    facing = _known_facing(state)
    last_key = state.get("last_dir_released")
    last_at = float(state.get("last_dir_released_at") or 0.0)
    already_facing = (not centered and last_key == key
                      and time.monotonic() - last_at <= 0.35)
    facing_ok = (not centered and facing == key)
    delay_done = 0.0          # 已经花掉的转身/点按时长，用来抵扣下面的反应停顿
    if centered or already_facing or facing_ok:
        why_tap = ("目标基本在正前" if centered
                   else ("刚朝该方向移动" if already_facing
                         else f"{REALME} 朝向已对正"))
        _diag(f"[攻击] {tag}最近 {MONSTER}：中心 x={mx:.0f} vs {REALME} 中心 x={rx:.0f}"
            f" → {side}，{why_tap}，不再补方向键，直接按住 {atk_key.upper()} "
            f"持续攻击（距 {REALME} {dist:.0f}px，框={_fmt_xyxy(mbox)}；{why}）")
    else:
        # 确实要转身：先用极短枢轴间隔做连续过渡，再点一次方向键
        if CONFIG["human_enabled"] and facing in ("left", "right"):
            gap = _rand_ms(CONFIG["human_atk_turn_windup_ms"])
            _diag(f"[拟人化] 攻击转身枢轴 {gap*1000:.0f}ms"
                  f"（{facing.upper()}→{key.upper()}）")
            sleep(gap)
            delay_done += gap
        _diag(f"[攻击] {tag}最近 {MONSTER}：中心 x={mx:.0f} vs {REALME} 中心 x={rx:.0f}"
            f" → {side}，按一次 {key.upper()}（按住 {tap_ms:.0f}ms，拟人化随机），"
            f"随后按住 {atk_key.upper()} 持续攻击"
            f"（距 {REALME} {dist:.0f}px，框={_fmt_xyxy(mbox)}；{why}）")
        _tap_dir_once(state, key, tap_ms)
        delay_done += tap_ms / 1000.0
        delay_done += _tap_hesitation(tag.strip())
    # 新锁定/换目标反应停顿：和上面的转身/点按**重叠**，只补差额，
    # 避免「点一下方向 80~150ms，再原地站 30~90ms」看起来连停两下。
    # 换目标犹豫 / 巡逻到站定已经等过一次，这里不再叠加第二段停顿。
    if CONFIG["human_enabled"] and not switched and not no_extra_reaction:
        pause = max(0.0, _human_reaction_s(CONFIG["human_attack_reaction_ms"]) - delay_done)
        if pause > 0:
            _diag(f"[拟人化] 新目标反应补 {pause*1000:.0f}ms（{tag.strip()}）")
            sleep(pause)
    _attack_key_hold(state)


def _capture_realme_memory(snap, state, mm, at_center: bool) -> None:
    """每帧记录最后一次真值 realme（含移动过程）；中心时同时刷新锚点。"""
    realmes = _outer_class_dets(
        snap, REALME, CONFIG.get("realme_attack_min_conf", 0.30))
    realmes = _realme_prior_filter(state, snap, realmes, mm)
    _update_facing_arbiter(state, realmes, getattr(snap, "seq", None))
    if not realmes:
        return
    best = max(realmes, key=lambda d: float(getattr(d, "conf", 0.0)))
    _remember_realme(state, best, mm, at_center)


def _upjump_try(state, snap, mm, settings) -> bool:
    """目标在 realme 上方且黄点 X 卡住不动时，朝目标方向 + 跳跃尝试上平台。

    返回 True 表示本帧已执行一次“方向+跳跃”，调用方应跳过本帧其余走位。
    只在目标位于寻怪范围内、明显高于 realme、攻击范围外、且角色不在绳上时生效；
    同一目标最多尝试 upjump_max_tries 次，超过后交回原有拉黑/换层逻辑。
    """
    if not bool(CONFIG.get("upjump_enabled", True)):
        return False
    if state.get("jc_suppress"):
        return False
    if (state.get("dl_climb_latched") or state.get("dl_on_rope")
            or state.get("dl_phase") in ("JUMP_SWITCH_DOWN", "DROP_DOWN")):
        return False
    if snap is None or mm is None or getattr(mm, "me", None) is None:
        return False
    try:
        me_cx = float(mm.me["cx"])
    except (TypeError, ValueError, KeyError):
        return False
    now = time.monotonic()
    # 黄点 X 停滞统计：只在新识别帧上更新
    seq = getattr(mm, "seq", None)
    if state.get("upjump_seq") != seq:
        state["upjump_seq"] = seq
        last_cx = state.get("upjump_last_cx")
        if last_cx is None or abs(me_cx - float(last_cx)) >= 1.0:
            state["upjump_last_cx"] = me_cx
            state["upjump_last_at"] = now
    thr = float(CONFIG.get("realme_attack_min_conf", 0.30))
    truth = _outer_class_dets(snap, REALME, thr)
    if not truth:
        return False
    rbox = tuple(float(v) for v in truth[0].screen_xyxy)
    rx, ry = _box_center(rbox)
    # 寻怪范围（与 _patrol_target 同一套：中心=realme，长宽来自设置）
    half_w, half_h = _patrol_search_half(settings)
    # 选寻怪范围内、realme 上方、水平最近的怪
    best = None
    for mon in _outer_class_dets(snap, MONSTER):
        try:
            mb = tuple(float(v) for v in mon.screen_xyxy)
            mx, my = (float(v) for v in mon.screen_center)
        except (TypeError, ValueError):
            continue
        # 怪物边框必须与寻怪矩形相交，范围外的怪不参与上跳
        if (mb[2] < rx - half_w or mb[0] > rx + half_w
                or mb[3] < ry - half_h or mb[1] > ry + half_h):
            continue
        dy = ry - my
        if dy < float(CONFIG.get("upjump_dy_min_px", 60.0)):
            continue
        dx = mx - rx
        cand = (abs(dx), dx, mx, my, dy)
        if best is None or cand[0] < best[0]:
            best = cand
    if best is None:
        state["upjump_tries"] = 0
        state["upjump_target"] = None
        return False
    _adx, dx, mx, my, dy = best
    # 换目标（按 40px 网格）就重置尝试次数
    tgt = (round(mx / 40.0), round(my / 40.0))
    if state.get("upjump_target") != tgt:
        state["upjump_target"] = tgt
        state["upjump_tries"] = 0
    tries = int(state.get("upjump_tries") or 0)
    max_tries = int(CONFIG.get("upjump_max_tries", 3))
    if tries >= max_tries:
        return False
    last_at = float(state.get("upjump_last_at") or now)
    if now - last_at < _jit_s(state, "upjump_stall",
                              CONFIG.get("upjump_stall_s", 1.2), 1.2,
                              seed=state.get("upjump_last_at")):
        return False
    if now < float(state.get("upjump_cooldown_until") or 0.0):
        return False
    # 屏幕 X 同向：目标在左（dx<0）→ 按 left
    dir_key = "left" if dx < 0 else "right"
    jump_key = str(CONFIG.get("jump_key", "c"))
    try:
        # 先按住方向键走一小段，再在方向键保持按下的状态下按跳；
        # 跳起后方向键继续按住，落地后再松，避免半空松键跳不上平台。
        _press_dir(state, dir_key, "向上补跳")
        sleep(_rand_ms(CONFIG.get("upjump_dir_hold_ms", (80, 160))))
        kb.down(jump_key)
        sleep(_rand_ms(CONFIG["platform_jump_hold_ms"]))
        kb.up(jump_key)
        sleep(_rand_ms(CONFIG.get("upjump_dir_keep_ms", (220, 380))))
        _release_dir(state, "向上补跳收尾")
    except Exception:
        try:
            kb.up(jump_key)
            _release_dir(state, "向上补跳异常收尾")
        except Exception:
            pass
        return False
    state["upjump_tries"] = tries + 1
    state["upjump_last_at"] = time.monotonic()
    state["upjump_cooldown_until"] = (time.monotonic()
                                      + _rand_s(CONFIG.get("upjump_cooldown_s", 2.0), 2.0))
    log(f"[挂机] 目标在上方且黄点 X {now - last_at:.1f}s 未移动，"
        f"朝{dir_key}+跳跃接近（第 {tries + 1}/{max_tries} 次，"
        f"dx={dx:+.0f} dy={dy:+.0f}px）")
    return True


def _platform_tick(state, snap, mm, settings, patrol_delta=None,
                   allow_jump=None) -> None:
    """平台挂机（连续按住）：超出容差圈就持续走，回圈/水平到位才松键。

    patrol_delta=(dx, dy, dist) 时由「平台巡逻」传入目标相对 realme 的屏幕差值：
    移动/卡住/补跳沿用同一套水平控制器，但不刷新平台锚点；一旦 realme
    攻击范围出现 monster 就停下开打。巡逻目标由 realme 寻怪范围给出（屏幕像素），
    这里只负责接近；不能用小地图容差当巡逻的到达阈值。

    - 只在新的小地图识别帧（mm.seq 变化）上做决策，中间帧保持按键状态；
    - |dx| > enter(3px) 开始按住，按到 |dx| ≤ release(1px) 才松；
    - 方向反了不先松键站着等：交给 _press_dir 做「惯性跟随→收脚→转向」的连续过渡；
    - 松键带 5FPS 盲走提前量（speed × 0.2s），避免冲过中心；
    - 补跳前先松方向键，跳完等一帧新结果再决策（巡逻纵向差大时改为保持方向键边走边跳）；
    - 卡住按时间窗统计（1s 内位移 <1px 才算没进展），连续 2 个窗无进展就补跳；
    - 补跳后按新帧距离评估收益，连续无收益时暂停补跳/放弃巡逻目标，避免无限跳。
    """
    # 平台巡逻默认不跳（patrol_jump_enabled=False，只靠左右走接近）；
    # 平台挂机、双层挂机仍保持原有补跳。调用方也可显式传入 allow_jump。
    if allow_jump is None:
        allow_jump = (bool(CONFIG.get("patrol_jump_enabled", False))
                      or state.get("active_mode") != "platform_patrol")
    if not allow_jump and _jump_state(state).get("pending"):
        _reset_jump_state(state, "平台巡逻不需要跳跃")
        state["plat_wait_after_jump"] = False
    patrol = patrol_delta is not None
    now = time.monotonic()
    state["probe_diag"] = None          # 本帧是否真的调用了 probe，由下面重新写入
    if mm is None or mm.me is None:
        _attack_diag(state, "mm_lost")
        _release_inputs(state, "小地图里看不到角色（黄菱形）")
        state["converged"] = False
        state["plat_seq"] = None
        state["plat_stuck_t0"] = None
        _log_once_platform("mm_lost", "小地图里看不到角色（黄菱形）"
                           + _mm_diag_text(mm))
        _sleep_cancellable(state, CONFIG["platform_missing_wait"])
        return
    _PLATFORM_LOGGED.discard("mm_lost")
    target = None
    if patrol_delta is None:
        target = _platform_target(mm, settings)
        if target is None:
            _attack_diag(state, "no_center")
            _release_inputs(state, "还没有设置平台中心")
            state["plat_seq"] = None
            _log_once_platform("no_center", "还没有平台中心：在预览里点「点选平台中心」后点小地图")
            _sleep_cancellable(state, CONFIG["platform_missing_wait"])
            return
        _PLATFORM_LOGGED.discard("no_center")

    # 识别节拍停滞守卫：一直没新 seq 就不再盲走
    seq = getattr(mm, "seq", None)
    if seq is not None and state.get("mm_seq_seen") != seq:
        state["mm_seq_seen"] = seq
        state["mm_seq_at"] = now
    if (state.get("plat_dir")
            and now - float(state.get("mm_seq_at", now)) > CONFIG["platform_stale_release_s"]):
        _release_dir(state, "小地图识别节拍停滞")

    if state.get("jc_suppress"):
        _attack_diag(state, "jc_suppress", in_circle=None)
        _release_dir(state, "jc 抑制")
        _z_release(state, "jc 抑制")
        _reset_jump_state(state, "jc 抑制")
        return

    me = mm.me
    # 目标在上方且黄点 X 卡住 → 朝目标方向 + 跳跃尝试上平台
    if _upjump_try(state, snap, mm, settings):
        _release_dir(state, "上跳接近目标")
        state["plat_seq"] = None
        state["plat_stuck_t0"] = None
        state["platform_stuck"] = 0
        return
    if patrol_delta is not None:
        # 巡逻：dx/dy/dist 都是 realme→monster 的屏幕坐标差（YOLO 框中心）
        dx, dy, dist = (float(patrol_delta[0]), float(patrol_delta[1]),
                        float(patrol_delta[2]))
        # 巡逻落点低频小抖动：屏幕像素 ±2.5px，远小于攻击范围，避免走成直线
        if CONFIG["human_enabled"]:
            if now >= float(state.get("patrol_jit_until") or 0.0):
                state["patrol_jit_x"] = random.uniform(-2.5, 2.5)
                state["patrol_jit_until"] = now + random.uniform(1.0, 2.0)
            if abs(dx) > 10.0:
                dx += float(state.get("patrol_jit_x") or 0.0)
    else:
        tx, ty = target
        dx, dy = float(me["cx"]) - tx, float(me["cy"]) - ty
        dist = math.hypot(dx, dy)
        # 拟人化：平台目标落点给 ±1~2px 抖动（巡逻的 dx 是屏幕像素，不抖）
        dx = _human_move_dx(state, dx, now)
    tol = float(settings.get("tolerance_px", CONFIG["tolerance_px"]) or 0.0)
    tol = max(0.0, tol)
    # 平台挂机的 dist 是小地图像素，直接和容错比；
    # 平台巡逻的 dist 是 realme→monster 的屏幕像素，不能用小地图容差当阈值，
    # 只在小到 1px 噪声范围内才停（正常情况下由攻击范围判定抢先结束）。
    arrive_px = 1.0 if patrol else max(tol, 1.0)
    # 真值 realme 出现就记录（走位过程也记）；只有平台挂机中心才刷新锚点，
    # 巡逻走到怪物附近不能把平台锚点搬过去。
    _capture_realme_memory(snap, state, mm,
                           (not patrol) and dist <= max(tol, 1.0))

    # 平台巡逻：当前攻击范围里已经有 monster* → 立即停止走位、按现有攻击逻辑开打；
    # 不要求先回到平台中心，否则会从怪物身边走回去。
    if patrol:
        has = False
        why = "没有识别结果"
        if snap is not None:
            has, why, mbox, rbox, _detail = _attack_probe(
                snap, state, mm, False)
        group_hold = (state.get("active_mode") in
                      ("platform_patrol", "dual_layer", "multi_layer")
                      and state.get("patrol_group_move"))
        if has and not state.get("jc_suppress") and not group_hold:
            _attack_diag(state, "patrol_has",
                         in_circle=_me_in_platform_circle(mm, settings))
            _release_dir(state, "巡逻进入攻击范围")
            state["plat_seq"] = None
            state["plat_stuck_t0"] = None
            state["platform_stuck"] = 0
            just_arrived = not bool(state.get("converged"))
            state["converged"] = True
            # 巡逻→攻击站定：只在刚到位那一次停，攻击期间不重复停
            if just_arrived and CONFIG["human_enabled"]:
                pause = _rand_ms(CONFIG["human_attack_stand_ms"])
                _diag(f"[拟人化] 巡逻到站定 {pause*1000:.0f}ms 再开打")
                sleep(pause)
                state["atk_no_reaction"] = True
            _attack_cycle(state, why, snap, mbox, rbox)
            return
        _attack_diag(state, "patrol_has_but_suppressed" if has else "patrol_no_hit",
                     in_circle=_me_in_platform_circle(mm, settings))
        _schedule_z_release(state, "巡逻目标不在攻击范围，继续接近")

    # 追怪安全边界（仅巡逻）：角色(小地图)贴到容差圈边缘就不再往外追，
    # 防止一路追出平台掉下去（平台小、掉下去跳不回来，宁可打不到也不越界）。
    # 配置了安全区时，边界由安全区负责（_dual_layer_tick 的余量门控 + 主循环全局门控）。
    # 平台中心是老「平台挂机」配置，可能早已偏离实际活动区（实测 center x≈149，
    # 而安全区只有 27~78）：角色永远在中心左边，于是“远离中心”的整侧追击（往左）
    # 会被全部挡掉，表现就是绳子左边的怪从不去找。
    _sz_for_chase = settings.get("safe_zones") if isinstance(settings, dict) else None
    # 注意：这条“平台中心 + 容错半径”的追击边界只适用于「平台巡逻」——
    # 它的平台通常很小，掉下去跳不回来。双层/多层挂机传进来的 patrol_delta
    # 只是“朝怪走”，此时再用平台中心当边界会把角色困在中心附近（平台中心
    # 往往早就偏离实际活动区），表现就是“有怪不走、原地被堵”。
    if (patrol and not _sz_for_chase
            and state.get("active_mode") == "platform_patrol"):
        _pc = _platform_target(mm, settings)
        if _pc is not None:
            _me_dx = float(me["cx"]) - _pc[0]
            _me_dist = math.hypot(_me_dx, float(me["cy"]) - _pc[1])
            _chase_limit = max(1.0, tol - float(CONFIG.get("patrol_chase_margin_px", 2.0)))
            # 追击方向远离中心（屏幕与小地图 X 同向：巡逻 dx 与 me_dx 异号 = 往外追）
            if _me_dist >= _chase_limit and dx * _me_dx < 0:
                _release_dir(state, "追怪到安全边界，停下防止掉出平台")
                _z_release(state, "边界外目标不强追")
                state["plat_stuck_t0"] = None
                state["platform_stuck"] = 0
                _diag(f"追怪到边界：me={_me_dist:.1f}px ≥ 限{_chase_limit:.1f}px，停下")
                return

    if dist <= arrive_px:
        if patrol:
            # 已到怪物标记附近但 YOLO 仍没给出攻击框：停住等下一帧，不左右乱走
            _attack_diag(state, "patrol_near_no_monster", in_circle=True,
                         dist=dist)
            _release_dir(state, "已到巡逻目标附近")
            state["plat_seq"] = None
            state["plat_stuck_t0"] = None
            state["platform_stuck"] = 0
            state["converged"] = True
            _schedule_z_release(state, "巡逻目标附近没有 monster*")
            return
        # 已在容错圈内：停止移动；有怪就按住攻击，没有就待机
        _release_dir(state, "已回到平台容差圈")
        state["plat_seq"] = None
        state["plat_stuck_t0"] = None
        state["platform_stuck"] = 0
        state["converged"] = True
        has = False
        why = "没有识别结果"
        if snap is not None:
            has, why, mbox, rbox, _detail = _attack_probe(
                snap, state, mm, bool(state.get("converged")))
        if has and not state.get("jc_suppress"):
            _attack_diag(state, "center_has", in_circle=True, dist=dist)
            _attack_cycle(state, why, snap, mbox, rbox)
        else:
            _attack_diag(state, "center_has_but_suppressed" if has else "center_idle",
                         in_circle=True, dist=dist)
            if not has:
                _schedule_z_release(state, "平台中心范围内没有 monster*")
            else:
                _z_release(state, "jc 抑制")
            if allow_jump:
                _maybe_center_vertical_jump(state, snap, mm, now)
            _idle_micro(state, dx)
        return

    _schedule_z_release(state, "巡逻目标不在攻击范围，继续移动" if patrol
                        else "离开平台中心，先移动")
    state["converged"] = False

    # 补跳后等一帧新识别结果，避免用旧位置立刻继续按
    if state.get("plat_wait_after_jump"):
        if seq is None or seq == state.get("plat_jump_seq"):
            _attack_diag(state, "jump_wait", in_circle=False, dist=dist)
            return
        state["plat_wait_after_jump"] = False
        _eval_platform_jump(state, dist, seq, patrol=patrol)
        # 巡逻补跳无收益会直接放弃目标，本帧不要再朝旧目标走
        if (patrol and CONFIG.get("patrol_lock_enabled", True)
                and state.get("patrol_lock") is None):
            _attack_diag(state, "jump_abandoned", in_circle=False, dist=dist)
            return

    # 同一识别帧只维持按键状态，不重复决策
    if seq is not None and seq == state.get("plat_seq"):
        _attack_diag(state, "seq_wait", in_circle=False, dist=dist)
        return
    if seq is not None:
        state["plat_seq"] = seq
    _attack_diag(state, "move", in_circle=False, dist=dist)
    # 拟人化：途中“看一眼”的小停顿（只松键，不反向）
    if (CONFIG["human_enabled"]
            and now < float(state.get("human_move_pause_until") or 0.0)):
        _release_dir(state, "拟人化：途中小停")
        return

    # 速度在线估计：按住期间用相邻识别帧的位移（像素/秒）
    held = state.get("plat_dir")
    last = state.get("plat_me")
    last_t = float(state.get("plat_me_at") or 0.0)
    if (held and last and CONFIG["speed_adapt"] and now - last_t > 0.05):
        moved = ((last[0] - float(me["cx"])) if held == "left"
                 else (float(me["cx"]) - last[0]))
        if moved > 0.15:
            meas = moved / (now - last_t)
            prev = float(state.get("speed_est") or CONFIG["speed_px_per_sec"])
            alpha = float(CONFIG["speed_alpha"])
            state["speed_est"] = _clamp(
                alpha * meas + (1.0 - alpha) * prev, 3.0, 20.0)
    state["plat_me"] = (float(me["cx"]), float(me["cy"]))
    state["plat_me_at"] = now

    speed = float(state.get("speed_est") or CONFIG["speed_px_per_sec"])
    blind = max(0.0, speed * float(CONFIG["platform_blind_s"]))
    enter_px = float(CONFIG["platform_hold_enter_px"])
    release_px = float(CONFIG["platform_hold_release_px"])
    # 停键带：至少回到死区(2px)内；速度越高盲走越多，按 blind 提前
    release_band = max(release_px, float(CONFIG["platform_deadband_px"]), blind)
    start_dir = ("left" if dx > 0 else "right") if abs(dx) > enter_px else None

    # 近中心点动（仅回平台中心）：连续按住 + 换向延迟 + 惯性会冲过中心形成 ±8~10px
    # 振荡，把角色甩出平台。改为单步点动，单步位移钳到「不超过剩余误差90%」，
    # 保证每步都更靠近中心、永不过冲，单调逼近直到停进死区。远中心仍按住快走。
    if (not patrol and CONFIG.get("platform_tap_enabled", False)
            and start_dir is not None):
        _tap_zone = max(float(CONFIG.get("platform_tap_zone_px", 10.0)), 2.0 * tol)
        if abs(dx) <= _tap_zone:
            if (state.get("dir_held") == start_dir
                    or state.get("plat_dir") == start_dir):
                _release_dir(state, "近中心改点动")
            state["plat_stuck_t0"] = None
            state["platform_stuck"] = 0
            if abs(dx) > release_px:
                _spd = _clamp(speed, 5.0, 120.0)
                _ms = min(float(CONFIG.get("platform_tap_max_ms", 80.0)),
                          abs(dx) * 0.9 / _spd * 1000.0)
                _ms = max(_ms, float(CONFIG["human_min_press_ms"]))
                _tap_dir_once(state, start_dir, hold_ms=_ms, max_hold_ms=_ms)
                state["dir_held"] = None
                state["plat_dir"] = None
            return

    # 已按住：误差进停键带 → 松开；方向反了 → 交给 _press_dir 连续转身，
    # 不在原地松键等识别节拍。
    if held is not None:
        same_dir = ((dx > 0 and held == "left") or (dx < 0 and held == "right"))
        # 拟人化：走到约一半路程时，15% 概率停 60~140ms 再继续
        _start_err = float(state.get("human_move_start_err") or 0.0)
        if (CONFIG["human_enabled"] and _start_err >= 8.0
                and not state.get("human_move_micro_done")
                and abs(dx) <= _start_err * 0.5):
            state["human_move_micro_done"] = True
            if random.random() < float(CONFIG.get("human_move_microfix_prob", 0.15)):
                _release_dir(state, "拟人化：途中看一眼")
                state["human_move_pause_until"] = now + _rand_ms(
                    CONFIG.get("human_move_microfix_ms", (60, 140)))
                return
        if abs(dx) <= release_band or (not same_dir and start_dir is None):
            _release_dir(state, "水平到位" if same_dir else "回到死区")
            held = None
        elif not same_dir:
            held = None
    if held is None and start_dir is not None:
        # 拟人化：新目标先“看到”再动，起步延迟 80~240ms
        if CONFIG["human_enabled"]:
            arm = state.get("human_move_arm_at")
            if arm is None:
                state["human_move_arm_at"] = now + _rand_ms(
                    CONFIG.get("human_move_start_ms", (80, 240)))
                state["human_move_micro_done"] = None
                return
            if now < float(arm):
                return
            state["human_move_arm_at"] = None
        _press_dir(state, start_dir,
                   f"距{'巡逻目标' if patrol else '中心'} {dist:.0f}px，误差 {dx:+.1f}px")
        held = start_dir
        state["human_move_start_err"] = abs(dx)

    # 巡逻斜向接近：纵向偏差大时保持方向键边走边跳（不参与收益评估）
    jst = _jump_state(state)
    try:
        diag_dy = float(CONFIG.get("patrol_jump_hold_dir_dy_px", 0.0) or 0.0)
    except (TypeError, ValueError):
        diag_dy = 0.0
    if (allow_jump and patrol and held and not jst.get("pending")
            and diag_dy > 0.0 and abs(dy) > diag_dy
            and now >= float(state.get("patrol_move_jump_next", 0.0))):
        state["patrol_move_jump_next"] = now + _rand_s(
            CONFIG["patrol_move_jump_cooldown_s"])
        _do_platform_jump(state, dist, dy, seq,
                          f"巡逻纵向差 {dy:+.0f}px，边走边跳",
                          patrol=True, keep_dir=True)

    # 卡住：按住期间每 1s 比较一次，窗内位移 <1px 记一次没进展
    if held:
        me_xy = (float(me["cx"]), float(me["cy"]))
        if state.get("plat_stuck_t0") is None:
            state["plat_stuck_t0"] = now
            state["plat_stuck_dist"] = dist
            state["plat_stuck_me"] = me_xy
        elif now - float(state["plat_stuck_t0"]) >= CONFIG["platform_stuck_window_s"]:
            progressed = float(state.get("plat_stuck_dist", dist)) - dist
            if CONFIG.get("platform_stuck_use_displacement", True):
                # 按真实位移判卡住：过冲振荡时角色在动，只是没靠近目标，
                # 用距离缩短量会误判为卡住而频繁补跳。
                sx, sy = state.get("plat_stuck_me") or me_xy
                no_progress = math.hypot(me_xy[0] - sx, me_xy[1] - sy) < 1.0
            else:
                no_progress = progressed < 1.0
            if no_progress:
                state["platform_stuck"] = int(state.get("platform_stuck", 0)) + 1
            else:
                state["platform_stuck"] = 0
            state["plat_stuck_t0"] = now
            state["plat_stuck_dist"] = dist
            state["plat_stuck_me"] = me_xy
            if state["platform_stuck"] >= CONFIG["platform_stuck_attempts"]:
                state["platform_stuck"] = 0
                state["plat_stuck_t0"] = None
                if allow_jump:
                    keep_dir = bool(patrol and diag_dy > 0.0 and abs(dy) > diag_dy)
                    jumped = _do_platform_jump(
                        state, dist, dy, seq, "连续移动没有进展",
                        patrol=patrol, keep_dir=keep_dir)
                    if jumped and not keep_dir:
                        held = None
    else:
        state["plat_stuck_t0"] = None
        state["platform_stuck"] = 0
        # 水平已在死区但垂直偏差仍在：松键状态下补跳
        try:
            need_dy = float(CONFIG.get(
                "patrol_jump_hold_dir_dy_px" if patrol
                else "platform_center_jump_dy_px", 0.0) or 0.0)
        except (TypeError, ValueError):
            need_dy = 0.0
        if (allow_jump and abs(dx) <= enter_px and abs(dy) > need_dy
                and now >= float(state.get("platform_next_jump", 0.0))):
            state["platform_next_jump"] = now + _rand_s(
                CONFIG["platform_jump_cooldown_s"])
            _do_platform_jump(state, dist, dy, seq,
                              f"水平已对齐但纵向偏差 {dy:+.0f}px",
                              patrol=patrol)

    _diag(f"{'平台巡逻' if patrol else '平台挂机(连续)'}："
          f"距{'巡逻目标' if patrol else '中心'} {dist:.0f}px，"
          f"误差 {dx:+.1f},{dy:+.1f}px，"
          f"按住={held or '无'}，速度估计 {speed:.1f}px/s")


def _patrol_search_half(settings):
    """平台巡逻寻怪长方形的半长/半宽（屏幕像素）：(水平总宽/2, 垂直总高/2)。"""
    def _val(key):
        return max(0.0, float(settings.get(key, CONFIG[key]) or 0.0))
    return _val("patrol_range_w_px") / 2.0, _val("patrol_range_h_px") / 2.0


def _patrol_frame_key(snap):
    """识别帧唯一键：宿主可能有多路发布者，seq 会撞号，必须带上 ts。"""
    return (getattr(snap, "seq", None), getattr(snap, "ts", None))


def _patrol_boxes_match(a, b) -> bool:
    """两个 monster 框是否算同一只：IoU 或中心距离（阈值随框尺寸自适应）。"""
    if not a or not b:
        return False
    if _box_iou(a, b) >= 0.25:
        return True
    try:
        aw = max(float(a[2]) - float(a[0]), float(a[3]) - float(a[1]))
    except (TypeError, ValueError, IndexError):
        aw = 0.0
    try:
        ratio = float(CONFIG.get("patrol_lock_match_ratio", 0.9))
        floor = float(CONFIG.get("patrol_lock_match_min_px", 40.0))
    except (TypeError, ValueError):
        ratio, floor = 0.9, 40.0
    thr = max(1.0, max(floor, ratio * aw))
    return _dist(_box_center(a), _box_center(b)) <= thr


def _prune_patrol_skip(state) -> None:
    lst = state.get("patrol_skip") or []
    if not lst:
        return
    now = time.monotonic()
    live = [(box, until) for box, until in lst if float(until) > now]
    if len(live) != len(lst):
        state["patrol_skip"] = live


def _patrol_skip_hit(state, box) -> bool:
    """补跳放弃黑名单：中心/框接近就跳过该目标。"""
    for bl_box, _until in state.get("patrol_skip") or []:
        if _patrol_boxes_match(bl_box, box):
            return True
    return False


def _patrol_skip_add(state, box, seconds) -> None:
    _prune_patrol_skip(state)
    try:
        until = time.monotonic() + max(0.0, float(seconds))
        state.setdefault("patrol_skip", []).append(
            (tuple(float(v) for v in box), until))
    except (TypeError, ValueError):
        pass


def _patrol_set_lock(state, cand, frame_key, reason: str) -> None:
    """锁定/换目标：写入锁定、同步 patrol_target，并重置走位与补跳计数。"""
    now = time.monotonic()
    state["patrol_lock"] = {
        "box": tuple(float(v) for v in cand["box"]),
        "center": tuple(float(v) for v in cand["center"]),
        "dist": float(cand["dist"]),
        "since": now,
        "lost_n": 0,
        "lost_at": None,
        "lost_logged": False,
        "frame": frame_key,
    }
    state["patrol_new"] = None
    state["patrol_target"] = tuple(float(v) for v in cand["center"])
    state["plat_stuck_t0"] = None
    state["platform_stuck"] = 0
    state["plat_seq"] = None
    state["patrol_tp_pending"] = None
    _reset_jump_state(state, "巡逻目标变化")
    cx, cy = cand["center"]
    _diag(f"[巡逻] {reason}：目标=({cx:.0f},{cy:.0f}) "
        f"距 realme {float(cand['dist']):.0f}px")


def _patrol_clear_lock(state, reason: str) -> None:
    had = state.get("patrol_lock") is not None
    state["patrol_lock"] = None
    state["patrol_new"] = None
    state["patrol_target"] = None
    state["plat_stuck_t0"] = None
    state["platform_stuck"] = 0
    state["plat_seq"] = None
    _reset_jump_state(state, reason)
    if had:
        _diag(f"[巡逻] 释放目标（{reason}）")


def _patrol_target(snap, state, mm, settings):
    """从 YOLO 检出的 monster* 里选巡逻目标（带锁定与切换迟滞）。

    寻怪范围是屏幕坐标里的长方形：中心=realme 当前框中心，
    水平总宽=patrol_range_w_px、垂直总高=patrol_range_h_px。
      - 候选过滤：怪物边框与「中心=realme 中心、宽/高=寻怪范围」的矩形相交
        （不是只看怪物中心点，避免中心偏出范围就漏怪）；
      - 过滤攻击退避黑名单、补跳放弃黑名单；
      - 有锁定时保持当前目标，只有新目标明显更近且连续多帧领先才切换；
      - 目标短暂丢帧时沿用最后位置，超过保持帧数才重新选。
    返回 ((dx, dy, dist), meta)；dx=realme.x-monster.x、dy=realme.y-monster.y，
    与平台控制器的符号一致（dx>0 表示目标在左边，按 left）；dist 为屏幕距离。
    """
    half_w, half_h = _patrol_search_half(settings)
    meta = {"half_w": half_w, "half_h": half_h,
            "w": half_w * 2.0, "h": half_h * 2.0,
            "candidates": 0, "target": None, "realme": None}
    if snap is None:
        return None, meta
    thr = float(CONFIG.get("realme_attack_min_conf", 0.30))
    truth = _outer_class_dets(snap, REALME, thr)
    truth = _realme_prior_filter(state, snap, truth, mm)
    source, box, _reason, _used_truth = _realme_resolve(
        state, snap, truth, thr, mm, False)
    meta["truth"] = bool(_used_truth)   # 本帧是否真值检出（记忆/兜底不算）
    if box is None:
        meta["source"] = source
        return None, meta
    rx, ry = _box_center(box)
    meta["realme"] = (rx, ry)
    meta["source"] = source

    _prune_patrol_skip(state)
    raw_monsters = list(_tracked_monsters(snap, state))
    cands = []
    out_of_range = 0
    # 超范围怪物里最接近矩形的那只的偏移量（屏幕像素），诊断“到底差在水平还是垂直”
    nearest_dx = None
    nearest_dy = None
    nearest_box = None
    for monster in raw_monsters:
        try:
            mb = tuple(float(v) for v in monster.screen_xyxy)
            mx, my = (float(v) for v in monster.screen_center)
        except (TypeError, ValueError):
            continue
        # 明显打不到的纵向目标不选：同一平台只能左右走，攻击纵向上限
        # attack_dy_max_px 之外（默认留 120px 余量）的目标走过去也够不着，
        # 典型是另一层的怪；选中它会让角色贴着平台边缘来回走、始终不攻击。
        _vlim = float(CONFIG.get("patrol_vertical_reject_px", 120.0))
        if _vlim > 0:
            _vgap = (ry - mb[3]) if my < ry else (mb[1] - ry)
            if _vgap > _vlim:
                out_of_range += 1
                continue
        # 候选过滤：怪物「边框」与寻怪矩形相交即算候选，而不是只看中心点。
        # 3D 视角下怪物远近视差会让它的屏幕 Y 与玩家中心差很多，中心常常
        # 超过 ±half_h 被判成超范围——实测「检出怪物=5~15、进入范围=0」就是
        # 怪在身边却全被中心点过滤掉。改用边框相交后，只要框碰到矩形就打。
        if (mb[2] < rx - half_w or mb[0] > rx + half_w
                or mb[3] < ry - half_h or mb[1] > ry + half_h):
            out_of_range += 1
            _adx = abs(mx - rx)
            _ady = abs(my - ry)
            if nearest_dx is None or _adx < nearest_dx:
                nearest_dx = _adx
                nearest_box = mb
            if nearest_dy is None or _ady < nearest_dy:
                nearest_dy = _ady
            continue
        # 安全区只检查黄菱形（主循环全局门控已做），不在此过滤怪物
        # 因为怪物中心是屏幕像素坐标，安全区是小地图局部坐标，两者不可比
        if _attack_blacklist_hit(state, mb):
            continue
        if _patrol_skip_hit(state, mb):
            continue
        cands.append({"box": mb, "center": (mx, my),
                      "dist": math.hypot(mx - rx, my - ry),
                      "track_id": getattr(monster, "track_id", None)})
    cands.sort(key=lambda c: c["dist"])
    meta["candidates"] = len(cands)
    meta["candidate_list"] = cands
    meta["raw_monsters"] = len(raw_monsters)
    # 诊断（节流 2s，仅在没选中目标时）：区分「YOLO 没检出怪物」还是
    # 「检出了但被寻怪矩形过滤」，便于定位“有怪却切层/不打怪”。
    if not cands and time.monotonic() - float(state.get("dl_patrol_diag_at") or 0.0) >= 2.0:
        _diag(f"[双层挂机] 寻怪诊断：检出怪物={len(raw_monsters)} 进入范围={len(cands)} "
            f"超范围={out_of_range} realme中心=({rx:.0f},{ry:.0f}) "
            f"范围±{half_w:.0f}×{half_h:.0f}px 来源={source} truth={meta.get('truth')}"
            + (f"｜超范围里最近偏移 dx={nearest_dx:.0f} dy={nearest_dy:.0f}"
               f" 框=({nearest_box[0]:.0f},{nearest_box[1]:.0f},"
               f"{nearest_box[2]:.0f},{nearest_box[3]:.0f})"
               if nearest_dx is not None and nearest_box is not None else ""))
        state["dl_patrol_diag_at"] = time.monotonic()

    key = _patrol_frame_key(snap)
    new_frame = state.get("patrol_frame_key") != key
    if new_frame:
        state["patrol_frame_key"] = key

    def _delta(cand):
        cx, cy = cand["center"]
        meta["box"] = tuple(cand["box"])
        return (rx - cx, ry - cy, float(cand["dist"])), meta

    if not CONFIG.get("patrol_lock_enabled", True):
        state["patrol_lock"] = None
        if not cands:
            return None, meta
        best = cands[0]
        meta["target"] = best["center"]
        meta["dist"] = best["dist"]
        return _delta(best)

    lock = state.get("patrol_lock")
    if lock is not None and (
            _attack_blacklist_hit(state, lock.get("box"))
            or _patrol_skip_hit(state, lock.get("box"))):
        _patrol_clear_lock(state, "锁定目标已拉黑")
        lock = None
    # 锁定目标的安全区检查已删除（怪物是屏幕像素坐标，安全区是小地图局部坐标，不可比）
    # 安全区约束由主循环全局门控负责（只查黄菱形）
    if lock is None:
        if not cands:
            return None, meta
        best = cands[0]
        _patrol_set_lock(state, best, key, "锁定最近目标")
        meta["target"] = best["center"]
        meta["dist"] = best["dist"]
        return _delta(best)

    cur = None
    for cand in cands:
        if _patrol_boxes_match(lock.get("box"), cand["box"]):
            cur = cand
            break
    if cur is not None:
        lock.update({"box": cur["box"], "center": cur["center"],
                     "dist": cur["dist"], "lost_n": 0,
                     "lost_at": None, "lost_logged": False})
        state["patrol_target"] = tuple(cur["center"])
        best = cands[0]
        switched = False
        if best is not cur and cur["dist"] > 1e-6:
            try:
                margin = float(CONFIG.get("patrol_switch_margin", 0.35))
            except (TypeError, ValueError):
                margin = 0.35
            margin = max(0.0, min(0.9, margin))
            if best["dist"] < cur["dist"] * (1.0 - margin):
                nw = state.get("patrol_new")
                if new_frame:
                    if (isinstance(nw, dict)
                            and _patrol_boxes_match(nw.get("box"), best["box"])):
                        nw["run"] = int(nw.get("run", 0)) + 1
                    else:
                        nw = {"box": best["box"], "run": 1}
                    state["patrol_new"] = nw
                need = max(1, int(CONFIG.get("patrol_switch_confirm_frames", 2)))
                if isinstance(nw, dict) and int(nw.get("run", 0)) >= need:
                    old_dist = float(cur["dist"])
                    _patrol_set_lock(
                        state, best, key,
                        f"切换目标（{old_dist:.0f}→{best['dist']:.0f}px，"
                        f"近 {(1.0 - best['dist'] / old_dist) * 100.0:.0f}%）")
                    cur = best
                    switched = True
            else:
                state["patrol_new"] = None
        else:
            state["patrol_new"] = None
        use = cur
        if switched:
            meta["target"] = use["center"]
            meta["dist"] = use["dist"]
            return _delta(use)
        meta["target"] = use["center"]
        meta["dist"] = use["dist"]
        return _delta(use)

    # 当前锁定目标本帧没匹配到：按“秒”保持，避免帧率变化导致保持时长漂移
    # （原来按帧数：12FPS≈0.5s、40FPS≈0.15s，行为不稳定）。
    _now_p = time.monotonic()
    if new_frame:
        lock["lost_n"] = int(lock.get("lost_n", 0)) + 1
        if not lock.get("lost_at"):
            lock["lost_at"] = _now_p
    hold_s = max(0.05, float(CONFIG.get("patrol_lock_hold_s", 0.4)))
    lost_for = _now_p - float(lock.get("lost_at") or _now_p)
    if lost_for <= hold_s and lock.get("center"):
        if not lock.get("lost_logged"):
            lock["lost_logged"] = True
            _diag(f"巡逻目标短暂丢帧 {lost_for * 1000:.0f}ms/{hold_s * 1000:.0f}ms，"
                  f"沿用最后位置继续")
        cx, cy = lock["center"]
        d = math.hypot(rx - cx, ry - cy)
        meta["target"] = lock["center"]
        meta["box"] = tuple(lock["box"])
        meta["dist"] = d
        return (rx - cx, ry - cy, d), meta

    state["patrol_lock"] = None
    if not cands:
        _patrol_clear_lock(state, "目标丢失且无其他候选")
        return None, meta
    best = cands[0]
    _patrol_set_lock(state, best, key, "原目标丢失，改锁最近目标")
    meta["target"] = best["center"]
    meta["dist"] = best["dist"]
    return _delta(best)


def _me_in_platform_circle(mm, settings) -> bool:
    """黄菱形是否落在平台中心容错圈内（两边都是小地图局部像素）。"""
    pc = _platform_target(mm, settings)
    me = _realme_me_pos(mm)
    if pc is None or me is None:
        return False
    tol = max(0.0, float(settings.get("tolerance_px",
                                      CONFIG["tolerance_px"]) or 0.0))
    return math.hypot(me[0] - pc[0], me[1] - pc[1]) <= max(tol, 1.0)


def _patrol_teleport_conf(settings):
    """瞬移接近的开关/阈值/时序：界面设置优先，回落到 CONFIG。"""
    enabled = settings.get("patrol_teleport_enabled",
                           CONFIG["patrol_teleport_enabled"])
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() in ("1", "true", "yes", "on")
    try:
        dist = float(settings.get("patrol_teleport_dist_px",
                                  CONFIG["patrol_teleport_dist_px"]) or 0.0)
    except (TypeError, ValueError):
        dist = float(CONFIG["patrol_teleport_dist_px"] or 0.0)
    order = str(settings.get("patrol_teleport_order")
                or CONFIG["patrol_teleport_order"]
                or "dir_then_key").strip().lower()
    if order not in ("dir_then_key", "key_then_dir"):
        order = "dir_then_key"
    return bool(enabled), max(0.0, dist), order


def _do_patrol_teleport(state, key, order, reason) -> bool:
    """执行一次「方向键 + 瞬移键」接近；无论成败都保证按键全部松开。

    两种时序（中间留短间隔，避免同帧冲突）：
      - dir_then_key：先按住方向键，再点瞬移键，最后松方向键；
      - key_then_dir：先点瞬移键，再按住方向键一小段，最后松开。
    返回 False 表示按键注入过程抛了异常。
    """
    tele = str(CONFIG["teleport_key"] or "g").strip().lower()
    gap = _rand_ms(CONFIG["patrol_teleport_gap_ms"])
    # 组合键内时差（默认关）：与瞬移自身 gap 取 max，模拟两键先后手差异
    _combo = CONFIG.get("human_combo_gap_ms", 0)
    if _combo:
        try:
            _combo_s = (_rand_ms(_combo) if isinstance(_combo, (list, tuple))
                        else max(0.0, float(_combo)))
        except (TypeError, ValueError):
            _combo_s = 0.0
        gap = max(gap, _combo_s)
    # 瞬移键按住时长用配置区间（默认 40~70ms），不再套用 100~200ms 的点按默认值
    g_pair = CONFIG.get("patrol_teleport_key_hold_ms") or (40.0, 70.0)
    try:
        g_lo, g_hi = float(g_pair[0]), float(g_pair[1])
    except (TypeError, ValueError, IndexError):
        g_lo, g_hi = 40.0, 70.0
    if g_hi < g_lo:
        g_lo, g_hi = g_hi, g_lo
    g_hold_ms = _rand_ms((max(1.0, g_lo), max(1.0, g_hi))) * 1000.0
    g_hold = g_hold_ms / 1000.0
    d_hold = _rand_ms(CONFIG["patrol_teleport_dir_hold_ms"])
    _diag(f"[拟人化] 瞬移键 {tele.upper()} 按住 {g_hold_ms:.0f}ms"
          f"（配置 {g_lo:.0f}~{g_hi:.0f}ms）")
    # 15% 概率交换两种时序；起手再加 50~150ms 停顿（人类会先瞄一下距离）
    if CONFIG["human_enabled"] and random.random() < 0.15:
        order = "key_then_dir" if order != "key_then_dir" else "dir_then_key"
        _diag(f"[拟人化] 瞬移时序随机切换为 {order}")
    if CONFIG["human_enabled"]:
        pre = _rand_ms((50, 150))
        _diag(f"[拟人化] 瞬移起手 {pre*1000:.0f}ms")
        if not _sleep_cancellable(state, pre):
            return True
    # 先确保没有 Z / 旧方向键残留，避免瞬移键和攻击/走位叠在同一帧
    old_dir = state.get("dir_held") or state.get("plat_dir")
    if old_dir and old_dir != key and CONFIG.get("human_enabled", True):
        _human_turn_transition(state, key, old_key=old_dir)
    _release_inputs(state, "瞬移接近前松开已有按键")
    ok = True
    try:
        if order == "key_then_dir":
            kb.down(tele)
            state["tp_g_held"] = True
            if not _sleep_cancellable(state, g_hold):
                return True          # 测谎开始：按键由 finally 统一松开
            kb.up(tele)
            state["tp_g_held"] = False
            if not _sleep_cancellable(state, gap):
                return True
            kb.down(key)
            state["dir_held"] = key
            if not _sleep_cancellable(state, d_hold):
                return True
            kb.up(key)
            state["dir_held"] = None
        else:
            kb.down(key)
            state["dir_held"] = key
            if not _sleep_cancellable(state, gap):
                return True
            kb.down(tele)
            state["tp_g_held"] = True
            if not _sleep_cancellable(state, g_hold):
                return True
            kb.up(tele)
            state["tp_g_held"] = False
            if not _sleep_cancellable(state, d_hold):
                return True
            kb.up(key)
            state["dir_held"] = None
    except Exception as exc:
        ok = False
        log(f"瞬移接近按键失败（{reason}）：{exc}")
    finally:
        _release_teleport_key(state, "瞬移收尾")
        _release_dir(state, "瞬移收尾")
        # 追怪瞬移不再固定发呆；调用方的 pending 会在新鲜识别帧到来时立即解锁。
    return ok


def _reset_after_teleport(state) -> None:
    """P2-H7: 瞬移后立刻清空旧视口追踪与定位速度外推缓存，避免旧帧反向拉回。"""
    state["realme_last_box"] = None
    state["realme_last_at"] = 0.0
    state["monster_tracker_tracks"] = []
    state["monster_tracker_stamp"] = None
    for _tr_key in ("monster_tracker", "fullmap_tracker"):
        _tr = state.get(_tr_key)
        if _tr is None:
            continue
        try:
            if hasattr(_tr, "bump_generation"):
                _tr.bump_generation()
            elif hasattr(_tr, "reset"):
                _tr.reset()
        except Exception:
            pass
    for _loc_obj in (globals().get("_FULLMAP_LOCATOR"), state.get("fullmap_locator_obj")):
        if _loc_obj is not None and hasattr(_loc_obj, "reset"):
            try:
                _loc_obj.reset()
            except Exception:
                pass
    _mc = globals().get("_FULLMAP_MOTION")
    if _mc is not None and hasattr(_mc, "reset_motion_cache"):
        try:
            _mc.reset_motion_cache()
        except Exception:
            pass


def _patrol_teleport_tick(state, delta, seq, target, settings,
                          landing_guard=None) -> bool:
    """平台巡逻的瞬移接近；返回 True 表示本帧由瞬移流程接管。

    - 只在「瞬移完成 +60ms 后采集的新识别帧」上判定瞬移是否有效（P2-H7），
      避免异步检测线程刚吐出的瞬移前旧帧误判撞墙/反向拉回；
    - 触发条件：距离 > 阈值、无 jc 抑制、冷却已过、未在退避期；
    - 触发后清空定位/怪物追踪缓存并等新鲜帧再决策。
    """
    enabled, threshold, order = _patrol_teleport_conf(settings)
    if not enabled or threshold <= 0:
        state["patrol_tp_pending"] = None
        return False
    probe = state.get("probe")
    if probe and probe[0] and not state.get("jc_suppress"):
        if state.get("patrol_tp_pending") is not None:
            _diag("攻击范围内已有怪物，取消待判定的瞬移")
            state["patrol_tp_pending"] = None
        return False
    dist = float(delta[2] or 0.0)
    now = time.monotonic()

    pending = state.get("patrol_tp_pending")
    if pending:
        tp_done_ts = float(pending.get("done_ts") or pending.get("at") or 0.0)
        snap_ts = state.get("_latest_snap_mono")
        mm_ts = state.get("_latest_mm_mono")
        # P2-H7: 不仅要求 seq 变化，还要求 snap 与 mm 采集时刻均晚于 tp_done_ts + 0.06s
        _frame_fresh = (
            (snap_ts is None or float(snap_ts) >= tp_done_ts + 0.06)
            and (mm_ts is None or float(mm_ts) >= tp_done_ts + 0.06)
        )
        if state.get("jc_suppress"):
            state["patrol_tp_pending"] = None
        elif (target is not None and pending.get("target") is not None
              and _frame_fresh
              and math.hypot(float(target[0]) - float(pending["target"][0]),
                             float(target[1]) - float(pending["target"][1])) > 40.0):
            state["patrol_tp_pending"] = None
        elif seq is None or seq == pending.get("seq") or not _frame_fresh:
            wait_s = max(0.08, float(CONFIG.get(
                "patrol_teleport_pending_max_s", 0.55)))
            if now - float(pending.get("at") or now) > wait_s:
                state["patrol_tp_pending"] = None
            else:
                return True
        else:
            state["patrol_tp_pending"] = None
            state["patrol_tp_last_seq"] = seq
            before = float(pending.get("dist") or 0.0)
            gained = before - dist
            need = max(float(CONFIG["patrol_teleport_min_gain_px"]),
                       before * 0.10)
            if gained >= need:
                _diag(f"瞬移接近生效：{before:.0f}→{dist:.0f}px"
                      f"（缩短 {gained:.0f}px）")
            else:
                backoff = float(CONFIG["patrol_teleport_fail_backoff_s"])
                state["patrol_tp_block_until"] = time.monotonic() + backoff
                log(f"平台巡逻：瞬移未见效（{before:.0f}→{dist:.0f}px，"
                    f"缩短不足 {need:.0f}px，可能撞墙）；"
                    f"退回普通走位，{backoff:g}s 内不再瞬移")

    if state.get("jc_suppress"):
        return False
    if dist <= threshold:
        return False
    if seq is None or seq == state.get("patrol_tp_last_seq"):
        return False
    dx = float(delta[0] or 0.0)
    h_ratio = max(0.0, min(1.0, float(CONFIG.get(
        "patrol_teleport_min_h_ratio", 0.5))))
    if dist <= 0.0 or abs(dx) < max(2.0, dist * h_ratio):
        if abs(dx) >= 2.0:
            _diag(f"瞬移跳过：横向 {abs(dx):.0f}px 不足总距离 {dist:.0f}px 的 "
                  f"{h_ratio * 100:.0f}%")
        return False
    if now < float(state.get("patrol_tp_next_at") or 0.0):
        return False
    if now < float(state.get("patrol_tp_block_until") or 0.0):
        return False

    key = "left" if dx > 0 else "right"
    if landing_guard is not None and not landing_guard(key, dx, dist):
        _log_once_platform("combat_tp_cliff", "P8 瞬移落点预演被悬崖/围栏护栏否决，退回闭环走位")
        return False
    reason = f"距目标 {dist:.0f}px > {threshold:.0f}px"
    ok = _do_patrol_teleport(state, key, order, reason)
    tp_done_ts = time.monotonic()
    # patrol_teleport_cooldown_s 的单位是秒，用 _rand_s（右偏对数正态，秒制不换算）
    cooldown = _rand_s(CONFIG["patrol_teleport_cooldown_s"])
    state["patrol_tp_next_at"] = tp_done_ts + cooldown
    state["patrol_tp_last_seq"] = seq
    # 瞬移是跳变：旧的方向/速度/补跳/追踪基线全部作废，下一帧重新判定
    state["plat_seq"] = None
    state["plat_me"] = None
    _reset_jump_state(state, "瞬移")
    _reset_after_teleport(state)
    if not ok:
        state["patrol_tp_pending"] = None
        state["patrol_tp_block_until"] = tp_done_ts + float(
            CONFIG["patrol_teleport_fail_backoff_s"])
        return True
    state["patrol_tp_pending"] = {"seq": seq, "dist": dist,
                                  "target": target,
                                  "at": tp_done_ts,
                                  "done_ts": tp_done_ts}
    _diag(f"平台巡逻：{reason}，瞬移接近（{key} + "
          f"{str(CONFIG['teleport_key']).upper()}，时序={order}），"
          f"冷却 {cooldown * 1000:.0f}ms")
    return True


def _combat_screen_group_delta(state, delta, meta):
    """平台巡逻/双层/多层的屏幕坐标聚怪；安全边界仍由原模式执行。"""
    state["patrol_group_move"] = False
    state["patrol_combat_plan"] = None
    if delta is None or not CONFIG.get("group_enemy_enabled", False):
        return delta
    cands = list(meta.get("candidate_list") or [])
    realme = meta.get("realme")
    if not cands or realme is None:
        return delta
    try:
        from fullmap_combat import scanline_stand
        rx, ry = (float(realme[0]), float(realme[1]))
        if state.get("active_mode") in ("dual_layer", "multi_layer"):
            # 多层画面的其他层怪物不能参与本层站位，否则会把角色拉到平台边缘空挥。
            dy_max = max(0.0, float(CONFIG.get(
                "dual_layer_same_layer_dy_px",
                float(CONFIG.get("attack_dy_max_px", 45)) + 10.0)))
            cands = [c for c in cands
                     if abs(float(c["center"][1]) - ry) <= dy_max]
            if not cands:
                return delta
        radius = max(1.0, min(float(ATTACK_RANGE.get("left", 240)),
                              float(ATTACK_RANGE.get("right", 240))))
        plan = scanline_stand([float(c["center"][0]) for c in cands], radius,
                              current_x=rx,
                              center_bias=float(CONFIG.get("combat_center_bias", 0.35)))
    except Exception as exc:
        _log_once_platform("combat_screen_err", f"P8 屏幕聚怪不可用：{type(exc).__name__}: {exc}")
        return delta
    if plan is None:
        return delta
    covered = [cands[i] for i in plan.covered if 0 <= i < len(cands)] or cands
    target_y = sum(float(c["center"][1]) for c in covered) / len(covered)
    target = (float(plan.x), float(target_y))
    dx, dy = rx - target[0], ry - target[1]
    dist = math.hypot(dx, dy)
    needs_move = abs(plan.x - rx) > max(0.0, float(
        CONFIG.get("combat_screen_arrive_tol_px", 18.0)))
    meta["target"] = target
    meta["dist"] = dist
    meta["combat_group"] = {"coverage": plan.coverage,
                            "current": plan.current_coverage,
                            "needs_move": needs_move,
                            "interval": plan.interval}
    state["patrol_group_move"] = needs_move
    state["patrol_combat_plan"] = dict(meta["combat_group"], target=target)
    return (dx, dy, dist)


def _platform_patrol_tick(state, snap, mm, settings) -> None:
    """平台巡逻：黄菱形在平台容错圈内才攻击/寻怪；圈外一律回平台中心。"""
    state["probe_diag"] = None          # 本帧是否真的调用了 probe，由下面重新写入

    # === 安全区门控（全局门控的补充：在寻怪/走位前先冻结）===
    safe_zones = settings.get("safe_zones") if isinstance(settings, dict) else None
    now = time.monotonic()
    pull_until = state.get("safety_pull_until", 0.0)
    if safe_zones and (now < pull_until):
        _release_dir(state, "安全区拉回冷却：冻结寻怪走位")
        _z_release(state, "安全区拉回冷却")
        return

    if mm is None or mm.me is None:
        # 黄菱形丢失：沿用平台挂机的丢失处理（松键等待 / 记忆兜底）
        state["patrol_target"] = None
        state["patrol_tp_pending"] = None
        _reset_jump_state(state, "巡逻时小地图丢失")
        _platform_tick(state, snap, mm, settings)
        return

    # 1) 中心圈判断最优先：不在容错圈内时，即使攻击范围内有怪也不打，
    #    回退原平台挂机逻辑（走回平台中心）；回到圈内下一帧才开始攻击/寻怪。
    if not _me_in_platform_circle(mm, settings):
        _attack_diag(state, "circle_out", in_circle=False)
        state["patrol_tp_pending"] = None
        if state.get("patrol_target") is not None:
            state["patrol_target"] = None
            state["plat_stuck_t0"] = None
            state["platform_stuck"] = 0
        _platform_tick(state, snap, mm, settings)
        return

    # 2) 先形成聚怪站位；若当前已在最大覆盖区间的中心容差内，再交原攻击流程。
    delta, meta = _patrol_target(snap, state, mm, settings)
    delta = _combat_screen_group_delta(state, delta, meta)
    group = meta.get("combat_group") or {}
    group_move = bool(group.get("needs_move"))
    state["patrol_group_move"] = group_move
    has = False
    why = "没有识别结果"
    if snap is not None:
        has, why, mbox, rbox, _detail = _attack_probe(
            snap, state, mm, False)
    if has and not state.get("jc_suppress") and not group_move:
        _attack_diag(state, "patrol_has", in_circle=True)
        state["patrol_tp_pending"] = None
        _release_dir(state, "巡逻进入攻击范围")
        state["plat_seq"] = None
        state["plat_stuck_t0"] = None
        state["platform_stuck"] = 0
        state["converged"] = True
        _reset_jump_state(state, "巡逻进入攻击范围")
        # 巡逻→攻击站定：松方向键后随机等一下再开打，避免从走切到打太丝滑
        if CONFIG["human_enabled"]:
            pause = _rand_ms(CONFIG["human_attack_stand_ms"])
            _diag(f"[拟人化] 巡逻到站定 {pause*1000:.0f}ms 再开打")
            sleep(pause)
            # 站定已经等过一次，让 _attack_cycle 跳过「新目标反应」那一段，
            # 否则走→打会被拆成两段停顿。
            state["atk_no_reaction"] = True
        _attack_cycle(state, why, snap, mbox, rbox)
        return

    # 3) 圈内：向扫描线最大覆盖站位接近，而非只追最近一只怪。
    state["patrol_target_source"] = meta.get("source")
    state["patrol_target_dist"] = meta.get("dist")
    if delta is None:
        _attack_diag(state, "patrol_idle", in_circle=True,
                     dist=meta.get("dist"))
        state["patrol_tp_pending"] = None
        if state.get("patrol_target") is not None:
            state["patrol_target"] = None
            state["plat_stuck_t0"] = None
            state["platform_stuck"] = 0
        _reset_jump_state(state, "巡逻目标不可用")
        # 寻怪长方形内没有怪：就地待机，不回平台中心。
        _release_inputs(state, "巡逻寻怪范围内没有目标，就地待机")
        state["plat_seq"] = None
        state["converged"] = False
        _log_once_platform(
            "patrol_none",
            f"平台巡逻：realme 寻怪长方形 {meta['w']:.0f}×{meta['h']:.0f}px "
            f"内没有 monster*，就地待机（不回平台中心）")
        return
    _PLATFORM_LOGGED.discard("patrol_none")
    target = meta.get("target")
    if state.get("patrol_target") != target:
        state["patrol_target"] = target
        state["plat_stuck_t0"] = None
        state["platform_stuck"] = 0
        _reset_jump_state(state, "巡逻目标变化")
        _diag(
            f"平台巡逻：寻怪长方形 {meta['w']:.0f}×{meta['h']:.0f}px"
            f"（realme 屏幕像素），候选 {meta['candidates']} 个，"
            f"目标 {target[0]:.0f},{target[1]:.0f}，"
            f"距 realme {float(meta.get('dist') or 0.0):.0f}px，来源={meta.get('source')}")
    # 距离超过阈值时先走「方向键 + 瞬移键」接近；小于阈值/冷却中自动回落普通走位
    if _patrol_teleport_tick(state, delta, getattr(mm, "seq", None),
                             target, settings):
        return
    _platform_tick(state, snap, mm, settings, patrol_delta=delta)


_FULLMAP_LOCATOR = None
_FULLMAP_LAST_LOG = 0.0
_FULLMAP_LAST_LOG_KEY = None   # 影子日志变化门控：内容无变化不重复输出
_FULLMAP_STAT_AT = 0.0


def _fullmap_dot_saturated(mm) -> bool:
    """黄点是否贴住小地图内框边缘（宿主 locator 字段；没有该字段时为 False）。"""
    loc = getattr(mm, "locator", None) if mm is not None else None
    if not isinstance(loc, dict):
        return False
    return bool(loc.get("saturated")) and str(loc.get("edge") or "none") != "none"


def _fullmap_csv_meta(loc) -> dict:
    """伪代码 §12 的宿主定位诊断列（缺字段留空，不臆造 0）。

    主 tick 采样与走位循环补样共用，保证同一份 CSV 的列语义一致。
    """
    loc = loc if isinstance(loc, dict) else {}
    off = loc.get("world_offset") or [None, None]
    snap = loc.get("snapped_pos") or [None, None]
    return {
        "inner_box": loc.get("auto"),
        "offset_x": off[0] if len(off) > 0 else None,
        "offset_y": off[1] if len(off) > 1 else None,
        "match_score": loc.get("world_match_score"),
        "match_reason": loc.get("world_match_reason"),
        "snap_x": snap[0] if len(snap) > 0 else None,
        "snap_y": snap[1] if len(snap) > 1 else None,
        "path": "canvas>world>snap" if loc.get("world_pos") else "canvas",
    }


def _fullmap_calib_walk_tick(state, now):
    """全图巡路 · 标定步：脚本自己按方向键走一趟，采带真实方向标签的样本。

    返回本帧应按住的方向（-1 左 / 0 松键 / +1 右）。整趟只走一轮，
    走完把 state["fullmap_walk"]["done"] 置 True，之后不再按键。
    按住的键记在 state["fullmap_walk"]["key"] 里，与 dir_held/dl_dirs 无关，
    所以每帧的 _release_inputs 不会把它松掉。
    """
    plan = CONFIG.get("fullmap_calib_walk_plan") or ()
    st = state.get("fullmap_walk")
    if not isinstance(st, dict):
        st = {"i": 0, "t": now, "key": None, "done": False}
        state["fullmap_walk"] = st
        log("[全图·标定] 开始标定步：%s" % (
            " → ".join("%s%.1fs" % (d, float(s)) for d, s in plan),))

    def _release():
        key = st.get("key")
        if key:
            try:
                kb.up(key)
            except Exception as exc:      # noqa: BLE001 - 松键失败只记日志
                log(f"[全图·标定] 松开 {key} 失败：{exc}")
            st["key"] = None

    def _stage_duration():
        if st.get("duration_i") != st["i"]:
            base = max(0.0, float(plan[st["i"]][1]))
            st["duration"] = (_human_hold_s(base, sigma=0.20)
                              if CONFIG.get("human_enabled", True) else base)
            st["duration_i"] = st["i"]
        return max(0.0, float(st.get("duration") or 0.0))

    # 到点就推进阶段（可能一帧跨过多个短阶段）；每段只采样一次，避免逐帧重抽
    # 让实际时长被压成区间下限。标定仍按真实单调时钟测量，不假定固定长度。
    while st["i"] < len(plan) and now - float(st["t"]) >= _stage_duration():
        st["i"] += 1
        st["t"] = now

    if st["i"] >= len(plan):
        _release()
        st["done"] = True
        log("[全图·标定] 标定步结束，恢复影子待机（阶段2 对照继续统计）")
        return 0

    want = str(plan[st["i"]][0] or "").strip().lower()
    key = want if want in ("left", "right") else None
    if key != st.get("key"):
        old_key = st.get("key")
        if old_key and key and CONFIG.get("human_enabled", True):
            _human_turn_transition(state, key, old_key=old_key, release=_release)
        else:
            _release()
        if key:
            try:
                kb.down(key)
            except Exception as exc:      # noqa: BLE001 - 按不下就跳过本段
                log(f"[全图·标定] 按下 {key} 失败：{exc}")
                key = None
        st["key"] = key
        st["t"] = time.monotonic()      # 转身过渡不计入本段有效标定时长
        if key:
            log("[全图·标定] 按住 %s（%.2fs）" % (key, _stage_duration()))
    if key == "right":
        return 1
    if key == "left":
        return -1
    return 0


def _fullmap_walk_abort(state, reason="") -> None:
    """离开全图巡路时兜底：把标定步按住的方向键松掉，避免一直按着。"""
    st = state.get("fullmap_walk")
    if not isinstance(st, dict):
        return
    key = st.get("key")
    if key:
        try:
            kb.up(key)
        except Exception:      # noqa: BLE001 - 停机兜底，失败由宿主补发
            pass
        st["key"] = None
    if not st.get("done"):
        st["done"] = True
        log("[全图·标定] 标定步中止" + (f"（{reason}）" if reason else ""))


_FULLMAP_GRAPH_CACHE: dict = {}
_FULLMAP_FILTERED_GRAPH: dict = {}     # 拉黑过滤后的拓扑缓存（不落盘，按拉黑组合复用）
_FULLMAP_MOTION = None


class _FullmapKbDriver:
    """把脚本底层键盘 kb 适配成 MotionDriver（down/up/tap）。

    全链路拟人化（需求 8）：所有按键都按右偏对数正态采样，并在方向反转时
    插入人味过渡（旧方向收脚 → 枢轴 → 小概率反点），不再出现「松键立刻反向」
    的机械感。关闭 human_enabled 时整层退化为直通。
    """

    # walk_to_x 换向时不预先 key_up 旧方向，直接 key_down 新方向交给 _turn 做转身过渡（#17）
    handles_direction_switch = True
    # 支持 key_down(key, react=False)：占空比续按/连续脉冲跳过起步反应延迟（#11/#12）
    supports_react_kw = True

    def __init__(self):
        self._held = None
        self._human = bool(CONFIG.get("human_enabled", True))
        self._resume_until = 0.0       # arm_resume 窗口：落地续跑用短起步延迟（#1）
        # 方向按键的实际按下区间 [(t0, t1, ±1)]；_span_open 为当前未结束的段。
        # 巡路动作是阻塞执行的，tick 结束时键已松开，仅凭"采样瞬间的 _held"
        # 永远拿不到方向（实测标定 CSV 97% 是 dir=0），必须按时间段还原。
        self._dir_spans = []
        self._span_open = None
        # 物理按住中的键集合（方向/上/下/跳跃等）：_hard_release_move_keys 收尾时
        # 只补发真实按住的键，不再每帧对四个方向键无条件发空 up。
        self._down = set()

    def _sync_config(self) -> None:
        self._human = bool(CONFIG.get("human_enabled", True))

    def _min_press(self) -> float:
        return max(0.0, float(CONFIG.get("human_min_press_ms", 60))) / 1000.0

    @property
    def direction(self) -> int:
        """当前按住的方向键（+1 右 / -1 左 / 0 无），供标定 CSV 记录真实 dir。

        标定需要"起步段"的方向标签；巡路期间按键由本 driver 发出，
        `direction_from_state()` 读不到，所以必须从这里取。
        """
        if self._held == "right":
            return 1
        if self._held == "left":
            return -1
        return 0

    @staticmethod
    def _dir_of(key) -> int:
        return 1 if key == "right" else (-1 if key == "left" else 0)

    def _span_start(self, key) -> None:
        d = self._dir_of(key)
        if not d:
            return
        self._span_close()
        self._span_open = (time.monotonic(), d)

    def _span_close(self) -> None:
        if self._span_open is None:
            return
        t0, d = self._span_open
        self._span_open = None
        t1 = time.monotonic()
        if t1 <= t0:
            return
        self._dir_spans.append((t0, t1, d))
        if len(self._dir_spans) > 240:      # 只留近期区间，长跑不涨内存
            del self._dir_spans[:-120]

    def force_release(self) -> None:
        """外部强松方向键（_hard_release_move_keys）：同步跟踪态与按键区间。"""
        self._span_close()
        self._held = None

    def arm_resume(self, window_s: float = 0.8) -> None:
        """到台续跑：接下来 window_s 内从静止起步用短反应延迟（fullmap_resume_start_ms）。"""
        self._resume_until = time.monotonic() + max(0.0, float(window_s))

    def held_keys(self):
        """当前物理按住中的键列表（收尾强松只针对真实按住的键）。"""
        return list(self._down)

    def release_held(self):
        """强松全部按住中的键：逐个补发 up，返回已释放的键列表。"""
        released = []
        for key in list(self._down):
            try:
                kb.up(key)
            except Exception:
                continue            # 留在 _down 里，下次收尾再补发
            self._down.discard(key)
            released.append(key)
        self.force_release()
        return released

    def swap_direction(self, new_key) -> None:
        """跳抓起跳专用：立刻把横向方向换成 new_key，绕过 key_down 的起步延迟。

        正常走路仍走 key_down（保留 human_move_start_ms 起步反应 + 换向过渡）；
        这里只在「已运动中、需瞬时切到起跳方向」时用。三种状态都不抖键、不 sleep：
          - 已按住 new_key：保持不动（_held==new_key，_turn 的 old==new 分支本就不 sleep）
          - 按住反方向：先松旧键再按新键，避免左右同按把角色推反
          - 没按键：直接按新键，不走 _turn 在 old is None 时的 80~240ms 起步 sleep
        真人跑跳本就是按着方向起跳的，先松键再愣 0.1~0.2s 反而是机械假象（实测会
        让角色带反向惯性离地、绳在右却飞不动/反飞，抓空）。
        """
        self._sync_config()
        try:
            if new_key not in ("left", "right"):
                return
            if self._held == new_key:
                return
            if self._held in ("left", "right"):
                kb.up(self._held)
                self._down.discard(self._held)
                self._span_close()
                self._held = None
            kb.down(new_key)
            self._down.add(new_key)
            self._held = new_key
            self._span_start(new_key)
        except Exception:
            pass

    def direction_since(self, t0, t1) -> int:
        """[t0, t1] 内实际按住时长最多的方向（+1/-1/0）。

        标定要的是「这段位移是谁推出来的」，所以按区间重叠时长取多数方向；
        覆盖不足区间 15%（且不足 50ms）视为没按，避免把收尾的零星点按
        标成整段加速。
        """
        try:
            t0, t1 = float(t0), float(t1)
        except (TypeError, ValueError):
            return 0
        if t1 <= t0:
            return self.direction
        spans = list(self._dir_spans)
        if self._span_open is not None:
            spans.append((self._span_open[0], t1, self._span_open[1]))
        acc = {1: 0.0, -1: 0.0}
        for s0, s1, d in spans:
            lo, hi = max(t0, s0), min(t1, s1)
            if hi > lo:
                acc[d] += hi - lo
        best = 1 if acc[1] >= acc[-1] else -1
        held = acc[best]
        if held < max(0.05, 0.15 * (t1 - t0)):
            return 0
        return best

    def _ms(self, key, default: float) -> float:
        """按配置区间右偏采样，返回秒；拟人化关闭时用 default。"""
        pair = CONFIG.get(key)
        if not self._human or not isinstance(pair, (list, tuple)) or len(pair) != 2:
            return default
        return _rand_ms(pair)

    def _turn(self, new_key, react: bool = True) -> None:
        """方向反转的拟人过渡：惯性走一点 → 收脚 →（偶尔反点）→ 枢轴间隔。"""
        old = self._held
        if old == new_key or new_key not in ("left", "right"):
            return
        if not self._human:
            # 拟人化关闭：换向仍要先松旧方向键，不能左右同按
            if old in ("left", "right"):
                try:
                    kb.up(old)
                    self._down.discard(old)
                    self._span_close()
                finally:
                    self._held = None
            return
        if old is None:
            if not react:
                return          # #11 占空比续按/连续脉冲：跳过起步反应延迟
            # 落地/到台续跑窗口内（arm_resume）用短反应延迟；新任务起步仍用完整起步延迟
            if time.monotonic() < float(getattr(self, "_resume_until", 0.0)):
                _interruptible_sleep(self._ms("fullmap_resume_start_ms", 0.05))
            else:
                _interruptible_sleep(self._ms("human_move_start_ms", 0.16))
            return
        if old not in ("left", "right"):
            return
        try:
            _interruptible_sleep(self._ms("human_turn_follow_ms", 0.10))   # 人还在往前走
            kb.up(old)
            self._down.discard(old)
            self._held = None
            self._span_close()
            if random.random() < float(CONFIG.get("human_turn_overshoot_prob", 0.0)):
                ovs = float(CONFIG.get("human_turn_overshoot_tap_ms", 45))
                _tap_key(old, f"全图换向反按 {old.upper()}", ovs)
            _interruptible_sleep(self._ms("human_turn_windup_ms", 0.05))   # 收脚到转向的间隔
        except Exception:
            pass

    def key_down(self, key, react: bool = True):
        self._sync_config()
        try:
            self._turn(key, react=react)
            kb.down(key)
            self._down.add(key)
            if key in ("left", "right"):
                self._held = key
                self._span_start(key)
        except Exception:
            pass

    def key_up(self, key):
        try:
            kb.up(key)
            self._down.discard(key)
        finally:
            if key in ("left", "right"):
                self._span_close()
            if self._held == key:
                self._held = None

    def tap(self, key, duration):
        """按住 tap：时长右偏抖动 + 最短按住下限，方向键同样走转身过渡。"""
        self._sync_config()
        dur = max(0.0, float(duration))
        dur = _human_hold_s(
            dur, min_s=self._min_press() if self._human else 0.0)
        try:
            self._turn(key)
            kb.down(key)
            self._down.add(key)
            self._span_start(key)
            _interruptible_sleep(dur)
        finally:
            self._span_close()
            try:
                kb.up(key)
                self._down.discard(key)
            except Exception:
                pass


def _fullmap_get_graph(loc):
    """按 locator.map_id 加载 maps/<id>.json 并构建拓扑图（按 id 缓存）。"""
    mid = str((loc or {}).get("map_id") or "").strip()
    if not mid:
        return None
    if mid in _FULLMAP_GRAPH_CACHE:
        return _FULLMAP_GRAPH_CACHE[mid]
    graph = None
    try:
        import json as _json
        import fullmap_graph as _fg
        path = os.path.join(r"E:\w11\XUEXI\mxdjson\data\maps", mid + ".json")
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as fh:
                data = _json.load(fh)
            graph = _fg.PlatformGraphBuilder().build(data)
            log("[全图·拓扑] map=%s 平台=%d 边=%d" % (
                mid, len(graph.nodes), len(graph.edges)))
        else:
            log("[全图·拓扑] 未找到地图文件 %s" % path)
    except Exception as exc:
        log("[全图·拓扑] 构建失败：%s" % exc)
        graph = None
    _FULLMAP_GRAPH_CACHE[mid] = graph
    return graph


def _fullmap_selected_blacklist(mm):
    """宿主「拉黑平台」多选 → (platform_ids, ladder_ids) 两个集合；空 = 不拉黑。"""
    try:
        settings = getattr(mm, "settings", None) or {}
    except Exception:
        return set(), set()
    raw = (settings.get("fullmap_platform_blacklist")
           if isinstance(settings, dict) else None)
    pids, lids = set(), set()
    if isinstance(raw, dict):
        for key, bucket in (("platforms", pids), ("ladders", lids)):
            vals = raw.get(key)
            if not isinstance(vals, (list, tuple, set)):
                continue
            for value in vals:
                try:
                    bucket.add(int(value))
                except (TypeError, ValueError):
                    continue
    return pids, lids


def _fullmap_filtered_graph(base, blocked_lids):
    """按「拉黑绳/梯」从拓扑里剔除梯绳及引用它们的边（不改原图与落盘缓存）。

    拉黑平台不走这里：用户口径是「不把它当平台/不作为巡路目标，路过也没事」，
    由 FSM 的 get_blocked_pids 把它排除出目标池即可，拓扑节点和边都保留；
    拉黑绳/梯：从 ladders 删掉；ladder_id/target_ladder_id 引用它的边
    （CLIMB_* / JUMP_GRAB / JUMP_ROPE_*）一并删掉 → 不再抓/爬这根绳。
    空拉黑直接返回原图（零开销）；同一组合复用缓存对象，FSM 不会反复重建。
    """
    if base is None:
        return None
    if not blocked_lids:
        return base
    key = (id(base), tuple(sorted(int(v) for v in blocked_lids)))
    hit = _FULLMAP_FILTERED_GRAPH.get(key)
    if hit is not None:
        return hit
    try:
        import fullmap_graph as _fg
        nodes = dict(base.nodes)
        ladders = [ld for ld in (getattr(base, "ladders", None) or [])
                   if int(getattr(ld, "id", -1)) not in blocked_lids]
        edges = []
        for e in (getattr(base, "edges", None) or []):
            _lid = getattr(e, "ladder_id", None)
            _tlid = getattr(e, "target_ladder_id", None)
            if _lid is not None and int(_lid) in blocked_lids:
                continue
            if _tlid is not None and int(_tlid) in blocked_lids:
                continue
            edges.append(e)
        g = _fg.PlatformGraph(str(getattr(base, "map_id", "") or ""),
                              nodes, ladders, edges,
                              portals=list(getattr(base, "portals", None) or []))
    except Exception:
        return base
    _FULLMAP_FILTERED_GRAPH[key] = g
    return g


def _combat_monster_key(monster):
    track_id = getattr(monster, "track_id", None)
    if track_id is not None:
        return ("track", int(track_id))
    try:
        return ("box", tuple(round(float(v), 1) for v in monster.screen_xyxy))
    except (TypeError, ValueError, AttributeError):
        return ("unknown", id(monster))


def _combat_scale_online(state, mm, meta, fallback):
    """scale 在线校准：黄点位移（×2^mag→世界px）与 realme 屏幕位移比值的低通估计。

    只有两路位移都足够大、方向一致、时间窗 ≤1s 的样本才计入；样本数达到
    combat_scale_min_samples 后才接管，结果始终夹在 [0.3, 3.0]。
    """
    try:
        alpha = max(0.02, min(0.9, float(CONFIG.get("combat_scale_alpha", 0.10))))
        min_n = max(2, int(CONFIG.get("combat_scale_min_samples", 6)))
    except (TypeError, ValueError):
        alpha, min_n = 0.10, 6
    now = time.monotonic()
    rp = meta.get("realme")
    me = _realme_me_pos(mm)
    prev = state.get("combat_scale_prev")
    if (rp is not None and me is not None and prev is not None
            and now - float(prev[2]) <= 1.0):
        sdx = float(rp[0]) - float(prev[0])
        mdx = float(me[0]) - float(prev[1])
        if abs(sdx) >= 10.0 and abs(mdx) >= 2.0 and sdx * mdx > 0:
            loc = getattr(mm, "locator", None) or {}
            ws = loc.get("world_scale")
            k = 16.0
            try:
                if ws and float(ws[0]) > 0:
                    k = 1.0 / float(ws[0])
            except (TypeError, ValueError, IndexError):
                k = 16.0
            est = abs(mdx) * k / abs(sdx)
            est = min(3.0, max(0.3, float(est)))
            cur = min(3.0, max(0.3, float(state.get("combat_scale_est") or fallback)))
            state["combat_scale_est"] = (1.0 - alpha) * cur + alpha * est
            state["combat_scale_n"] = int(state.get("combat_scale_n", 0)) + 1
    if rp is not None and me is not None:
        state["combat_scale_prev"] = (float(rp[0]), float(me[0]), now)
    est = float(state.get("combat_scale_est") or fallback)
    if int(state.get("combat_scale_n", 0)) >= min_n:
        return min(3.0, max(0.3, est))
    return fallback


def _fullmap_combat_decide(state, snap, mm, settings, now):
    """把主视口检测换到世界系并运行 P8；本函数只决策，不直接按键。"""
    state["combat_probe_filter"] = None
    state["combat_probe_filter_key"] = None
    state["combat_world_monsters"] = []      # 本帧同平台怪（世界坐标），供 attack→engage 靠近用
    if not CONFIG.get("combat_brain_enabled", True) or snap is None or mm is None:
        return None
    loc = getattr(mm, "locator", None) or {}
    wp = loc.get("world_pos")
    graph = _fullmap_get_graph(loc)
    if not wp or graph is None:
        return None
    _delta, meta = _patrol_target(snap, state, mm, settings)
    realme = meta.get("realme")
    if realme is None:
        return None
    try:
        from fullmap_combat import CombatBrain, CombatDecision, WorldRect
        scale = float(CONFIG.get("combat_screen_to_world", 1.0))
        if not math.isfinite(scale) or scale <= 0:
            scale = 1.0
        if bool(CONFIG.get("combat_scale_online_enabled", False)):
            scale = _combat_scale_online(state, mm, meta, scale)
        # 本帧实际使用的 scale 落盘，供 _fullmap_combat_motion 的瞬移预演复用，
        # 保证决策与执行的换算口径一致。
        state["combat_scale_used"] = scale
        wx0, wy0 = float(wp[0]), float(wp[1])
        # 设计方案（视频 f36）「16px 量化区间内绝不回拉格心」：决策与走位必须用
        # 同一套连续位置。走位器 walk_to_x 用 _fine_x 判到位；若这里仍用量化
        # world_pos，两者可差到 ±24px（>站位容差 18），就会出现「走位器认为
        # 已到位、brain 仍判 engage」→ 每帧 instant walk_to_x 返回 True 却
        # 永不进攻击分支（聚怪站位后站桩不打怪）。这里统一取连续位置。
        _cur_x = wx0
        try:
            _mc = _fullmap_get_motion(mm, state)
            _fx = _mc._fine_x((wx0, wy0)) if _mc is not None else None
            if (_fx is not None and math.isfinite(float(_fx))
                    and abs(float(_fx) - wx0) <= 24.0):
                _cur_x = float(_fx)
        except Exception:
            _cur_x = wx0
        rx, ry = float(realme[0]), float(realme[1])
        pid = loc.get("platform_id")
        world_monsters = []
        for cand in meta.get("candidate_list") or []:
            mx, my = (float(cand["center"][0]), float(cand["center"][1]))
            wx, wy = wx0 + (mx - rx) * scale, wy0 + (my - ry) * scale
            nd = graph.node_at(wx, wy + 45.0, y_tol=90.0)
            if pid is not None and (nd is None or int(nd.id) != int(pid)):
                continue
            world_monsters.append({
                "x": wx, "y": wy, "track_id": cand.get("track_id"),
                "box": cand.get("box"), "screen_center": cand.get("center"),
            })
        state["combat_world_monsters"] = world_monsters
        fence_raw = settings.get("combat_fence")
        fence_configured = isinstance(fence_raw, dict) and bool(fence_raw)
        fence = WorldRect.from_dict(settings.get("combat_fence_world"))
        if fence_configured:
            allowed = set()
            if fence is not None:
                for monster in world_monsters:
                    if fence.contains(monster["x"], monster["y"]):
                        if monster.get("track_id") is not None:
                            allowed.add(("track", int(monster["track_id"])))
                        if monster.get("box") is not None:
                            allowed.add(("box", tuple(round(float(v), 1)
                                                     for v in monster["box"])))
            state["combat_probe_filter"] = lambda det: _combat_monster_key(det) in allowed
            state["combat_probe_filter_key"] = ("fence", getattr(snap, "seq", None),
                                                getattr(mm, "seq", None), len(allowed))
            lock = state.get("attack_lock") or {}
            lock_track = lock.get("track_id")
            lock_box = lock.get("box")
            lock_keys = set()
            if lock_track is not None:
                lock_keys.add(("track", int(lock_track)))
            if lock_box is not None:
                lock_keys.add(("box", tuple(round(float(v), 1) for v in lock_box)))
            if lock and not (lock_keys & allowed):
                state["attack_lock"] = None
                _schedule_z_release(state, "电子围栏排除栏外锁定目标")
        brain = state.get("combat_brain")
        if brain is None:
            brain = CombatBrain(
                radius=float(CONFIG.get("combat_skill_radius_world_px", 240.0)),
                edge_margin=float(CONFIG.get("combat_edge_margin_world_px", 25.0)),
                center_bias=float(CONFIG.get("combat_center_bias", 0.35)),
                arrive_tol=float(CONFIG.get("combat_arrive_tol_world_px", 18.0)),
                clear_confirm_s=float(CONFIG.get("combat_clear_confirm_s", 0.25)),
                camp_delay_s=float(CONFIG.get("combat_camp_delay_s", 1.0)),
                early_return_step=float(CONFIG.get("combat_early_return_step_world_px", 120.0)),
                heat_half_life_s=float(CONFIG.get("combat_heat_half_life_s", 45.0)))
            state["combat_brain"] = brain
        node = graph.nodes.get(int(pid)) if pid is not None else None
        bounds = (node.x_min, node.x_max) if node is not None else None
        # 视野盲区判据：candidate_list 为空只说明「屏幕内没有怪」，不等于
        # 「平台清场」——超出识别区视野的平台段上可能有怪（YOLO 看不到）。
        # 仅当整段平台 x 都落入识别区视野内（留 combat_visible_margin_px 余量）
        # 才允许 visible_clear=True，否则交还巡逻（P8 返回 patrol），避免误触
        # L3 折返 / L4 蹲点把角色送向盲区怪群。
        _visible_clear = not bool(meta.get("candidate_list"))
        if (_visible_clear and node is not None and wp is not None
                and bool(CONFIG.get("combat_visible_check_enabled", True))):
            try:
                _reg = getattr(snap, "region", None)
                if (_reg is not None and len(_reg) >= 4
                        and scale > 0 and math.isfinite(rx)):
                    _vm = float(CONFIG.get("combat_visible_margin_px", 20.0) or 0.0)
                    _vx0 = float(_reg[0]) + _vm
                    _vx1 = float(_reg[0]) + float(_reg[2]) - _vm
                    _slo = rx + (float(node.x_min) - wx0) / scale
                    _shi = rx + (float(node.x_max) - wx0) / scale
                    _visible_clear = _slo >= _vx0 and _shi <= _vx1
                    if not _visible_clear:
                        _log_once_platform(
                            "combat_blind_p%d" % int(node.id),
                            "[P8] 平台 P%d 超出识别区视野（屏幕 %.0f~%.0f vs "
                            "视野 %.0f~%.0f），不判清场，交还巡逻" % (
                                int(node.id), _slo, _shi, _vx0, _vx1))
                else:
                    # 视野不可知（region 缺失等）：保守按盲区处理
                    _visible_clear = False
            except (TypeError, ValueError, IndexError):
                _visible_clear = False
        decision = brain.update(
            now=float(now), seq=getattr(snap, "seq", None),
            map_id=str(loc.get("map_id") or ""), platform_id=pid,
            current_x=_cur_x, current_y=wy0, platform_bounds=bounds,
            monsters=world_monsters, fence=fence,
            fence_configured=fence_configured,
            external_hold=bool(state.get("jc_suppress") or state.get("combat_external_hold")),
            visible_clear=_visible_clear)
    except Exception as exc:
        _log_once_platform("combat_world_err", f"P8 世界战斗决策不可用：{type(exc).__name__}: {exc}")
        return None
    # 设计文档 P8（V7）：聚怪总开关 group_enemy_enabled 关闭时，「全图世界聚怪把
    # engage 降级为 attack（怪一进范围就直接打）」；开启时才走聚怪站位。
    if (decision.action == "engage"
            and not CONFIG.get("group_enemy_enabled", False)):
        decision = CombatDecision(
            "attack", decision.target_x, decision.reason + "_group_disabled",
            decision.layer, decision.coverage, decision.current_coverage,
            decision.covered)
    state["fullmap_combat_decision"] = {
        "action": decision.action, "target_x": decision.target_x,
        "reason": decision.reason, "layer": decision.layer,
        "coverage": decision.coverage, "current": decision.current_coverage,
    }
    return decision, meta


def _fullmap_combat_motion(state, snap, mm, settings, decided) -> bool:
    """执行已通过的站位/折返/蹲点；所有地面移动复用 walk_to_x 同源边界。"""
    if not decided:
        return False
    decision, meta = decided
    if decision.action == "patrol":
        return False                    # 只约束战斗：拓扑与栏外绳梯继续可用
    loc = getattr(mm, "locator", None) or {}
    wp = loc.get("world_pos")
    graph = _fullmap_get_graph(loc)
    pid = loc.get("platform_id")
    node = graph.nodes.get(int(pid)) if graph is not None and pid is not None else None
    mc = _fullmap_get_motion(mm, state)
    if decision.action == "attack" or (decision.action == "idle"
                                       and decision.layer == "combat"):
        mc.stop()
        _hard_release_move_keys(state, "P8 战斗站位保持")
        return True
    if decision.action not in ("engage", "return", "camp") or decision.target_x is None:
        return False
    if not wp or node is None:
        return False
    target_x = float(decision.target_x)
    # 与 brain 决策、walk_to_x 判到位同源：用连续位置而非 16px 量化 world_pos，
    # 否则「决策判 engage 但走位器认为已到位」会每帧空转走位、永不开打。
    current_x = float(wp[0])
    try:
        _fx = mc._fine_x((float(wp[0]), float(wp[1])))
        if (_fx is not None and math.isfinite(float(_fx))
                and abs(float(_fx) - float(wp[0])) <= 24.0):
            current_x = float(_fx)
    except Exception:
        current_x = float(wp[0])
    tolerance = max(0.0, float(CONFIG.get("combat_arrive_tol_world_px", 18.0)))
    edge_margin = float(CONFIG.get("combat_edge_margin_world_px", 25.0))
    _lo = float(node.x_min) + edge_margin
    _hi = float(node.x_max) - edge_margin
    _eff_target = min(max(target_x, _lo), _hi) if _hi > _lo else target_x
    if abs(_eff_target - current_x) <= tolerance:
        mc.stop()
        state["combat_motion_cooldown_until"] = time.monotonic() + 2.0
        return False
    if decision.action == "engage":
        try:
            from fullmap_combat import WorldRect, preview_teleport_landing
            fence = WorldRect.from_dict(settings.get("combat_fence_world"))
            max_distance = max(1.0, float(CONFIG.get(
                "combat_teleport_max_distance_world_px", 180.0)))
            rx = float((meta.get("realme") or (current_x, 0.0))[0])
            scale = max(1e-6, float(state.get("combat_scale_used")
                                    or CONFIG.get("combat_screen_to_world", 1.0)))
            stand_screen_x = rx + (target_x - current_x) / scale
            dx = rx - stand_screen_x
            delta = (dx, 0.0, abs(dx))

            def _landing_guard(_key, _dx, _dist):
                preview = preview_teleport_landing(
                    current_x, target_x, max_distance,
                    (node.x_min, node.x_max), fence=fence,
                    edge_margin=edge_margin,
                    surface_validator=lambda x: math.isfinite(float(node.surface_y_at(x))))
                state["combat_last_landing"] = {
                    "ok": preview.ok, "x": preview.x, "reason": preview.reason}
                return preview.ok

            if _patrol_teleport_tick(
                    state, delta, (getattr(snap, "seq", None), getattr(mm, "seq", None)),
                    (stand_screen_x, float((meta.get("realme") or (0.0, 0.0))[1])),
                    settings, landing_guard=_landing_guard):
                return True
        except Exception as exc:
            _log_once_platform("combat_tp_err", f"P8 瞬移预演不可用：{type(exc).__name__}: {exc}")
    old_checker = mc.priority_interrupt_checker
    # 聚怪途中不能因“第一只怪刚进攻击圈”就停车；人工/测谎/外部接管仍然最高优先级。
    mc.priority_interrupt_checker = lambda: bool(
        state.get("jc_suppress") or state.get("combat_external_hold"))
    try:
        ok = mc.walk_to_x(
            _eff_target, tolerance=tolerance,
            timeout_sec=float(CONFIG.get("combat_walk_timeout_s", 3.5)),
            platform_bounds=(node.x_min, node.x_max),
            safe_margin=edge_margin,
            speed_scale=0.5, arrive_jitter_px=3.0)
        state["combat_last_walk_ok"] = bool(ok)
    finally:
        mc.priority_interrupt_checker = old_checker
        _hard_release_move_keys(state, "P8 战斗走位收尾")
    _diag(f"[P8] {decision.action} target={_eff_target:.1f} "
          f"coverage={decision.current_coverage}/{decision.coverage} {decision.reason}")
    _end_pos = mc._pos() if hasattr(mc, "_pos") else None
    _moved_px = abs(float(_end_pos[0]) - current_x) if _end_pos is not None else 0.0
    if not ok or _moved_px < 4.0:
        state["combat_motion_cooldown_until"] = time.monotonic() + 2.0
        return False
    return True


def _fullmap_on_rope_now(state, mm) -> bool:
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
    return False


def _fullmap_priority_interrupt(state) -> bool:
    """巡路执行中是否让行：人工/测谎立即让行；战斗让行与接管同源。

    2026-12-20 审计：原实现直接调裸单帧 _attack_probe——外层还没确认接管
    （需持续命中 ≥ combat_takeover_hold_s）时，内层 walk_to_x 已被单帧命中打断，
    导致边被反复中断拉黑、每秒 PLAN→EXECUTE→攻击优先中断。现在：
    - jc_suppress / combat_external_hold（人工/测谎）→ 立即让行；
    - fullmap_combat_enabled 关闭 → 不让行（没人接手攻击，打断毫无意义）；
    - 外层本帧已确认接管（state["combat_interrupt_ok"]）→ 让行；
    - 走位阻塞期间实时确认：同一探针连续命中 ≥ combat_interrupt_hold_s 才让行，
      单帧抖动不打断走位。
    """
    if state.get("jc_suppress") or state.get("combat_external_hold"):
        return True
    if not bool(CONFIG.get("fullmap_combat_enabled", False)):
        return False
    # 2026-12-21：抓绳/爬绳/危险位移关键阶段与落地保护期内禁止「攻击优先」打断
    # （jc 抑制/人工接管已在上方立即放行；这里只挡攻击让行）。
    _blocked_fn = getattr(_FULLMAP_MOTION, "is_combat_blocked", None)
    if (bool(_blocked_fn()) if callable(_blocked_fn)
            else bool(getattr(_FULLMAP_MOTION, "rope_critical", False))):
        return False
    # 2026-12-21 用户口径：在绳子上不需要攻击（要么爬顶、要么方向键+跳）→ 不让行。
    if state.get("fullmap_on_rope"):
        return False
    if state.get("combat_interrupt_ok"):
        return True
    try:
        has = bool(_attack_probe(
            _snapshot(), state, _minimap_snapshot(), False,
            monster_filter=state.get("combat_probe_filter"),
            filter_key=state.get("combat_probe_filter_key"))[0])
    except Exception:
        return False
    now = time.monotonic()
    if not has:
        state["combat_probe_has_since"] = None
        return False
    hold_s = max(0.0, float(CONFIG.get("combat_interrupt_hold_s", 0.0)))
    if hold_s <= 0.0:
        # 2026-12-20：攻击盒命中即让行（原来要连续 0.35s，走位路过怪常常凑不满）
        state["combat_probe_has_since"] = now
        return True
    since = state.get("combat_probe_has_since")
    if since is None:
        state["combat_probe_has_since"] = now
        return False
    return (now - float(since)) >= hold_s - 1e-9


def _fullmap_air_sample(snap, direction: int, phase: str) -> None:
    """跳抓空中观测采样：独立 CSV，**不进卡尔曼、不改任何按键**。

    空中动力学从未实测过——JUMP_V_MAX/JUMP_A_PUSH 是地面走速套过来的，
    JUMP_VY0/JUMP_G 没有来源；跳跃又是阻塞动作，主 tick 一帧都采不到。
    这个文件用来补齐空中 x(t)/y(t)：pre(决策)→jump(按跳)→air(飞行)→up(按上)
    →attach(抓绳确认)，按时间间隔即可划分单次跳跃。
    """
    pos = _realme_me_pos(snap)
    if pos is None:
        return
    lx = globals().get("_FULLMAP_LOCATOR")
    base = getattr(lx, "csv_path", None) or ""
    if not base:
        return
    path = os.path.join(os.path.dirname(os.path.abspath(base)),
                        "fullmap_air_calib.csv")
    loc = getattr(snap, "locator", None) or {}
    world = loc.get("world_pos") or [None, None]

    def _n(v):
        return "" if v is None else "%.2f" % float(v)

    try:
        need_header = not os.path.exists(path)
        with open(path, "a", encoding="utf-8", newline="") as f:
            if need_header:
                f.write("phase,t,mid,cx,cy,dir,world_x,world_y,filt_x,filt_vx,sat\n")
            f.write("%s,%.3f,%s,%.3f,%.3f,%d,%s,%s,%s,%s,%d\n" % (
                phase, time.monotonic(), str(loc.get("map_id") or ""),
                float(pos[0]), float(pos[1]), int(direction),
                _n(world[0] if len(world) > 0 else None),
                _n(world[1] if len(world) > 1 else None),
                _n(getattr(lx, "x", None)), _n(getattr(lx, "vx", None)),
                1 if _fullmap_dot_saturated(snap) else 0))
    except Exception:
        pass            # 观测写盘失败绝不影响跳抓


def _fullmap_get_motion(mm, state=None):
    """延迟创建 MotionController（driver 绑 kb，位置反馈每次读最新 locator）。

    注意：不能用闭包捕获传入的 mm——那是创建时刻的快照，之后世界坐标一直
    读到同一份旧值，walk_to_x 会误判「角色没动」而卡死。必须每次重新取快照。
    """
    global _FULLMAP_MOTION
    if _FULLMAP_MOTION is None:
        import fullmap_motion as _fm

        def _wp():
            snap = _minimap_snapshot()          # 每帧重新拿最新快照
            ls = getattr(snap, "locator", None) or {}
            w = ls.get("world_pos")
            return (float(w[0]), float(w[1])) if w else None

        def _is_climbing():
            snap = _minimap_snapshot()
            ls = getattr(snap, "locator", None) or {}
            return bool(ls.get("on_rope"))

        def _platform_id():
            snap = _minimap_snapshot()
            ls = getattr(snap, "locator", None) or {}
            return ls.get("platform_id")

        def _snapped_pos():
            """宿主 locator 的 snapped_pos（归属平台面上的黄点 y）：29a V5 贴面门槛用。"""
            snap = _minimap_snapshot()
            ls = getattr(snap, "locator", None) or {}
            return ls.get("snapped_pos")

        def _blocked_pids():
            """宿主「拉黑平台」最新设置里的平台 id 集合（V5 忽略拉黑平台用）。"""
            snap = _minimap_snapshot()
            pids, _lids = _fullmap_selected_blacklist(snap)
            return pids

        def _quantum():
            """小地图量化刻度（世界px/画布px）= 1/world_scale_x；未知返回 0。"""
            snap = _minimap_snapshot()
            ls = getattr(snap, "locator", None) or {}
            sc = ls.get("world_scale")
            try:
                sx = float(sc[0]) if sc else 0.0
            except (TypeError, ValueError, IndexError):
                return 0.0
            return (1.0 / sx) if sx > 0 else 0.0

        def _fine_x():
            """方案-1：区间卡尔曼连续 x（**面板坐标**，脚本侧 ShadowLocator 才有）。

            宿主 payload 里没有 filt_x，所以必须用脚本自己跑的那份；
            拿不到时退回快照 locator.filt_x（若将来宿主补上）。
            """
            lx = globals().get("_FULLMAP_LOCATOR")
            if lx is not None:
                val = getattr(lx, "x", None)
                if val is not None:
                    return float(val)
            snap = _minimap_snapshot()
            ls = getattr(snap, "locator", None) or {}
            try:
                fx = ls.get("filt_x")
                return float(fx) if fx is not None else None
            except (TypeError, ValueError):
                return None

        def _fine_vx():
            """方案-1：区间卡尔曼的连续 vx（px/s），空中预判用。"""
            snap = _minimap_snapshot()
            ls = getattr(snap, "locator", None) or {}
            try:
                vx = ls.get("vx")
                return float(vx) if vx is not None else None
            except (TypeError, ValueError):
                return None

        def _fine_scale():
            """方案-1：面板→世界比例 (sx, sy)，把 filt_x 增量换算成世界 px。"""
            snap = _minimap_snapshot()
            ls = getattr(snap, "locator", None) or {}
            sc = ls.get("world_scale")
            try:
                return (float(sc[0]), float(sc[1])) if sc else None
            except (TypeError, ValueError, IndexError):
                return None

        _ws_last = {"walk": 0.0, "attach": 0.0}   # 补样限频时间戳（walk/attach 两路）

        def _walk_sample(direction, phase="walk"):
            """走位/空中标定补样：动作是阻塞的，主 tick 在这段时间完全采不到样。

            walk 相位：方向来自 MotionController 当前真实按住的键（含占空比松开
            时的 0），进卡尔曼与地面标定 CSV，写盘仍由 25Hz 限频兜住。
            其余相位（pre/jump/air/up/attach）：写 fullmap_air_calib.csv，并用
            calibrate=False 补喂卡尔曼（只推滤波状态、不写地面标定 CSV），
            避免跳抓阻塞期间 filt_x/filt_vx 整段冻结、空中闭环退化成开环。
            两种相位都每拍重新取快照（不能闭包捕获旧 mm），只读、不碰按键。
            2026-12-20：「walk」由 10ms 走位循环逐拍回调、「attach」由 30ms 轮询回调，
            各限到 ~30Hz / 20Hz（与小地图 12~15Hz 观测同量级），避免逐拍读盘与
            追加 CSV 把控制周期拉毛；pre/jump/air/up 是单次标记事件，不限频。
            """
            ph = str(phase)
            now_s = time.monotonic()
            if ph == "walk":
                if now_s - _ws_last["walk"] < 0.03:
                    return
                _ws_last["walk"] = now_s
            elif ph == "attach":
                if now_s - _ws_last["attach"] < 0.05:
                    return
                _ws_last["attach"] = now_s
            snap = _minimap_snapshot()
            if ph != "walk":
                _fullmap_air_sample(snap, int(direction), ph)
                # 空中刷新（2026-12-16）：跳抓是阻塞动作，主 tick 在 air/attach 全程
                # 不跑，_FULLMAP_LOCATOR 一次都不 update，实测 filt_x 在 300ms 内
                # 一字不变（87.70），空中闭环退化成开环。这里用当前帧补喂一次，
                # calibrate=False 只推滤波状态、不写地面标定 CSV。
                # coast=True + direction=0：视频 1:00~1:29 的「按键推力推演」前提是
                # 按键真的产生推力；本游戏空中按键不改变速度（起飞瞬间冻结），
                # 若照常传方向，卡尔曼会多算 31% 位移、filt_x 偏快 → 提前按 Up。
                lx = globals().get("_FULLMAP_LOCATOR")
                pos = _realme_me_pos(snap)
                if lx is not None and pos is not None:
                    try:
                        lx.update(pos[0], pos[1], 0,
                                  _fullmap_dot_saturated(snap), time.monotonic(),
                                  calibrate=False, coast=True)
                    except Exception:
                        pass
                return
            lx = globals().get("_FULLMAP_LOCATOR")
            if lx is None:
                return
            pos = _realme_me_pos(snap)
            if pos is None:
                return
            now = time.monotonic()
            lx.update(pos[0], pos[1], int(direction), _fullmap_dot_saturated(snap),
                      now, meta=_fullmap_csv_meta(getattr(snap, "locator", None)))
            if state is not None:
                # 主 tick 的 dir 区间以上一次采样点为起点，补样后同步推进，
                # 避免同一段移动被重复打标。
                state["fullmap_loc_prev_t"] = now

        _FULLMAP_MOTION = _fm.MotionController(
            _FullmapKbDriver(), _wp, log=_fullmap_log,
            sleep=_interruptible_sleep,
            jump_key=str(CONFIG.get("jump_key") or "c"),
            get_is_climbing=_is_climbing,
            humanize_hold=_human_hold_s,
            get_platform_id=_platform_id,
            get_snapped_pos=_snapped_pos,
            get_blocked_pids=_blocked_pids,
            get_quantum=_quantum,
            get_fine_x=_fine_x, get_fine_vx=_fine_vx,
            get_world_scale=_fine_scale, walk_sampler=_walk_sample)
    if state is not None:
        # 跳抓/跳参专项测试期间禁用「攻击优先中断」，否则走位/跳抓会被主视口怪打断。
        _jump_only = (bool(CONFIG.get("fullmap_jump_test", False))
                      or bool(CONFIG.get("fullmap_jump_param_test", False)))
        _FULLMAP_MOTION.priority_interrupt_checker = (
            (lambda: False) if _jump_only
            else (lambda: _fullmap_priority_interrupt(state)))
    return _FULLMAP_MOTION


# ---- 全图巡路 · 单点跳抓专项测试（fullmap_jump_test）---- #
# 目的：在一个平台上反复「找绳 → 走到起跳点 → 跳抓」，把每次成败与实位偏差
# 写进 outputs/fullmap_jump_test.csv，先把这一个动作跑通，再开其他环节。
_FULLMAP_JUMP_TEST = {"ok": 0, "fail": 0, "on_rope_n": 0, "wait_log_at": 0.0}


def _jump_test_csv_path():
    base = os.path.dirname(os.path.abspath(__file__))
    return os.path.normpath(os.path.join(base, "..", "fullmap_jump_test.csv"))


def _jump_test_record(platform, rope_x, takeoff_x, pre_x, ok, end_x, note):
    path = _jump_test_csv_path()
    try:
        need_header = not os.path.exists(path)
        with open(path, "a", encoding="utf-8", newline="") as fh:
            if need_header:
                fh.write("ts,platform,rope_x,takeoff_x,pre_x,end_x,ok,note\n")
            fh.write("%.3f,%s,%s,%s,%s,%s,%d,%s\n" % (
                time.time(), "" if platform is None else platform,
                "" if rope_x is None else "%.1f" % float(rope_x),
                "" if takeoff_x is None else "%.1f" % float(takeoff_x),
                "" if pre_x is None else "%.1f" % float(pre_x),
                "" if end_x is None else "%.1f" % float(end_x),
                1 if ok else 0,
                str(note or "").replace(",", "/")))
    except Exception:
        pass


def _jump_test_dismount(mc) -> None:
    """抓住绳后点跳脱绳；连续多次脱不掉时改按 方向+Jump 强脱（朝目标平台内侧，不是下跳）。"""
    st = _FULLMAP_JUMP_TEST
    st["on_rope_n"] = int(st.get("on_rope_n") or 0) + 1
    dkey = None
    jump_down = False
    dir_down = False
    try:
        import fullmap_motion as _fm
        if st["on_rope_n"] > 5:
            st["on_rope_n"] = 0
            dkey = _fm.KEY_RIGHT
            pos = mc._pos()
            bounds = st.get("to_bounds")
            if bounds is not None and pos is not None:
                mid = 0.5 * (float(bounds[0]) + float(bounds[1]))
                dkey = _fm.KEY_RIGHT if mid >= float(pos[0]) else _fm.KEY_LEFT
            log("⚠️ [跳抓测试] 连续在绳上脱不掉，改按 %s+Jump 强脱" % dkey)
            mc.driver.key_down(dkey)
            dir_down = True
            mc.driver.key_down(mc.jump_key)
            jump_down = True
            _interruptible_sleep(0.25)
        else:
            mc.driver.key_down(mc.jump_key)
            jump_down = True
            _interruptible_sleep(0.12)
    except Exception:
        pass
    finally:
        if jump_down:
            try:
                mc.driver.key_up(mc.jump_key)
            except Exception:
                pass
        if dir_down and dkey is not None:
            try:
                mc.driver.key_up(dkey)
            except Exception:
                pass
    _interruptible_sleep(0.9)


def _fullmap_jump_test_step(state, mm, now) -> None:
    """只测跳抓：P{当前平台} 选最近可跳抓边 → 走位 → 跳抓 → 记录 → 重试。"""
    loc = getattr(mm, "locator", None) or {}
    mid = str(loc.get("map_id") or "").strip()
    wp = loc.get("world_pos")
    if not mid or not wp:
        return
    graph = _fullmap_get_graph({"map_id": mid})
    if graph is None:
        return
    mc = _fullmap_get_motion(mm, state)
    st = _FULLMAP_JUMP_TEST

    # 仍在绳上：先脱绳，不重复计成功
    if bool(loc.get("on_rope")):
        _jump_test_dismount(mc)
        return
    st["on_rope_n"] = 0

    try:
        pid = int(loc.get("platform_id")) if loc.get("platform_id") is not None else None
    except (TypeError, ValueError):
        pid = None
    if pid is None:
        if now - float(st.get("wait_log_at") or 0.0) >= 3.0:
            st["wait_log_at"] = now
            log("[跳抓测试] 还没识别到所处平台，等黄点/平台稳定")
        return
    cands = [e for e in graph.edges
             if e.action == "JUMP_GRAB" and e.from_id == pid
             and e.trigger_x is not None]
    if not cands:
        if now - float(st.get("wait_log_at") or 0.0) >= 3.0:
            st["wait_log_at"] = now
            log("[跳抓测试] P%d 上没有悬空绳跳抓边（请站到带绳的平台）" % pid)
        return

    wx = float(wp[0])
    # 起跳点运行时才反解，这里只能按「绳轴离角色最近」挑边
    edge = min(cands, key=lambda e: abs(float(e.trigger_x) - wx))
    node = graph.nodes.get(edge.from_id)
    from_bounds = (node.x_min, node.x_max) if node is not None else None
    pre = mc._pos()
    pre_x = float(pre[0]) if pre is not None else None
    to_node = graph.nodes.get(edge.to_id)
    st["to_bounds"] = ((to_node.x_min, to_node.x_max)
                       if to_node is not None else None)
    log("[跳抓测试] P%d 绳x=%.0f 当前x=%s（起跳点运行时反解）"
        % (pid, float(edge.trigger_x or 0),
           "-" if pre_x is None else "%.0f" % pre_x))
    ok = False
    try:
        ok = bool(mc.execute_edge(edge, from_bounds=from_bounds))
    except Exception as exc:
        log("[跳抓测试] 执行异常：%s: %s" % (type(exc).__name__, exc))
    end = mc._pos()
    end_x = float(end[0]) if end is not None else None
    if ok:
        st["ok"] += 1
        st["on_rope_n"] = 0
    else:
        st["fail"] += 1
    n = st["ok"] + st["fail"]
    off = (end_x - float(edge.trigger_x)) if (
        end_x is not None and edge.trigger_x is not None) else None
    log("[跳抓测试] #%d %s 终点x=%s 距绳轴=%s | 累计 成功%d/共%d (%.0f%%)"
        % (n, "成功" if ok else "失败",
           "-" if end_x is None else "%.0f" % end_x,
           "-" if off is None else "%+.0f" % off,
           st["ok"], n, (100.0 * st["ok"] / n) if n else 0.0))
    _jump_test_record(pid, edge.trigger_x, getattr(mc, "_last_takeoff_x", None),
                      pre_x, ok, end_x, "JUMP_GRAB")
    if not ok:
        # 失败后不复位到构图期的固定起跳点（那会跨过绳轴、把角色送到另一侧，
        # 下一轮必然反向走位）。只在离绳过远时朝绳走回同侧 60px，绝不越绳。
        try:
            cur = mc._pos()
            if cur is not None and edge.trigger_x is not None:
                rope = float(edge.trigger_x)
                off = float(cur[0]) - rope
                if abs(off) > 90.0:
                    tgt = rope + (60.0 if off > 0 else -60.0)
                    mc.walk_to_x(tgt, tolerance=2.0,
                                 platform_bounds=from_bounds, safe_margin=25.0)
        except Exception:
            pass


# ---- 全图巡路 · 跳抓反解参数测试（fullmap_jump_param_test）---- #
# 反解（_solve_takeoff_live / grab_time_for）依赖 JUMP_VY0 / JUMP_G / JUMP_A_PUSH /
# JUMP_V_MAX 这些设计文档常数与按键延迟，从未真机实测。本模块只在当前平台上做
# 四类跳跃并每隔 20ms 采样（小地图 cx/cy 面板坐标），写入
# outputs/fullmap_jump_param.csv（列同 fullmap_air_calib.csv，另加 trial/mode）：
#   vertical  原地跳（只按跳）                    → 拟合 VY0 / G / 顶点 / H_max / 滞空
#   push_dir  站定后「方向+跳」同时按（方向按住到落地）→ 拟合 A_PUSH / V_MAX
#   run_dir   按住方向跑 0.8s 后起跳（方向保持）     → 测跑速是否带入空中
#   air_dir   原地起跳后 0.12s 再按方向（保持）     → 测空中按方向是否改水平速度
# 每类重复 3 次；不找绳、不抓绳（不按上键）。离线拟合见
# outputs/tools/fit_fullmap_jump_param.py。
_FULLMAP_JUMP_PARAM = {"i": 0, "ok": 0, "skip": 0, "log_at": 0.0,
                       "done_logged": False, "run_id": None, "lost_since": None}
_FULLMAP_JUMP_PARAM_MODES = ("vertical", "push_dir", "run_dir", "air_dir")
_FULLMAP_JUMP_PARAM_REPEAT = 3
# 平台可以很小（实测窄平台只有 90~200px）：不固定整段宽度门槛，改为按当前站位 +
# 发射方向需要的漂移余量自适应：
#   - vertical 无横向漂移，任何位置原地跳；
#   - 其余模式先看当前站位两侧空间，够就直接跳，不够才先挪到发射侧边缘；
#   - 漂移余量只需：air_dir≈55px / push_dir≈95px / run_dir≈170px（实测空中~50-90px
#     + 松键后按键队列刹车~30-45px）。
_JUMP_PARAM_EDGE_MARGIN = 15.0        # 起跳/落点离平台边缘的最小余量（px）
_JUMP_PARAM_WALK_OVERSHOOT = 45.0     # 走位停下后按键队列余量（刹车，约 3 面板px≈48px）
_JUMP_PARAM_NEED_PX = {"vertical": 0.0, "push_dir": 95.0,
                       "run_dir": 170.0, "air_dir": 55.0}


def _jump_param_csv_path():
    base = os.path.dirname(os.path.abspath(__file__))
    return os.path.normpath(os.path.join(base, "..", "fullmap_jump_param.csv"))


def _jump_param_archive_old():
    """新一轮测试先归档旧 CSV，避免 trial 号重复混段。"""
    path = _jump_param_csv_path()
    if not os.path.exists(path):
        return None
    base, ext = os.path.splitext(path)
    dst = "%s_%s%s" % (base, time.strftime("%Y%m%d_%H%M%S"), ext)
    try:
        os.replace(path, dst)
        return dst
    except OSError:
        return None


def _jump_param_sample(trial, mode, phase, direction):
    """写一行跳参采样（cx/cy 为面板像素，world_x/y 为宿主世界坐标）。"""
    snap = _minimap_snapshot()
    pos = _realme_me_pos(snap)
    if pos is None:
        return
    loc = getattr(snap, "locator", None) or {}
    world = loc.get("world_pos") or [None, None]
    lx = globals().get("_FULLMAP_LOCATOR")

    def _n(v):
        return "" if v is None else "%.2f" % float(v)

    try:
        path = _jump_param_csv_path()
        need_header = not os.path.exists(path)
        with open(path, "a", encoding="utf-8", newline="") as f:
            if need_header:
                f.write("run,trial,mode,phase,t,mid,cx,cy,dir,"
                        "world_x,world_y,filt_x,filt_vx,sat\n")
            f.write("%s,%d,%s,%s,%.3f,%s,%.3f,%.3f,%d,%s,%s,%s,%s,%d\n" % (
                str(_FULLMAP_JUMP_PARAM.get("run_id") or ""),
                int(trial), mode, phase, time.monotonic(),
                str(loc.get("map_id") or ""), float(pos[0]), float(pos[1]),
                int(direction),
                _n(world[0] if len(world) > 0 else None),
                _n(world[1] if len(world) > 1 else None),
                _n(getattr(lx, "x", None)), _n(getattr(lx, "vx", None)),
                1 if _fullmap_dot_saturated(snap) else 0))
    except Exception:
        pass


def _jump_param_cur_x(mc):
    """当前连续世界 x（优先 _fine_x；取不到退回量化位置）。"""
    cur = mc._pos()
    if cur is None:
        return None
    fx = mc._fine_x(cur)
    return float(fx) if fx is not None else float(cur[0])


def _jump_param_run_trial(mc, bounds, trial, mode):
    """执行一次跳跃试验；返回 True=完成 / None=跳过（空间不足或走位失败）。

    小平台自适应：不固定起点；先看当前站位两侧空间，够就直接跳，不够才挪到发射侧，
    走位目标向发射侧前移 _JUMP_PARAM_WALK_OVERSHOOT 抵消按键队列刹车余量。
    """
    import fullmap_motion as _fm
    lo, hi = float(bounds[0]), float(bounds[1])
    margin = _JUMP_PARAM_EDGE_MARGIN
    need = float(_JUMP_PARAM_NEED_PX.get(mode, 0.0))
    width = hi - lo
    if width < 2.0 * margin + 20.0:
        log("[跳参测试] 平台太窄 x[%.0f,%.0f] 宽 %.0f，跳过 %s" % (lo, hi, width, mode))
        return None
    if mode != "vertical" and (width - 2.0 * margin) < need:
        log("[跳参测试] 平台宽 %.0f 不够做 %s（需横向余量 %.0fpx），跳过"
            % (width, mode, need))
        return None
    cur_x = _jump_param_cur_x(mc)
    if cur_x is None:
        log("[跳参测试] 试验 %d 取不到当前位置，跳过" % (trial + 1))
        return None
    if mode != "vertical":
        room_r = hi - cur_x - margin
        room_l = cur_x - lo - margin
        if max(room_r, room_l) < need:
            # 先挪到发射侧边缘，给漂移留空间；目标提前 45px 抵消走位刹车余量
            if room_r >= room_l:
                target = lo + margin + _JUMP_PARAM_WALK_OVERSHOOT
            else:
                target = hi - margin - _JUMP_PARAM_WALK_OVERSHOOT
            target = min(max(target, lo + margin), hi - margin)
            if abs(target - cur_x) > 6.0:
                tmo = max(3.5, abs(target - cur_x) / 80.0 + 1.5)
                log("[跳参测试] 试验 %d 空间不足（右 %.0f/左 %.0f，需 %.0f），先走位 x=%.0f → %.0f"
                    % (trial + 1, room_r, room_l, need, cur_x, target))
                if not mc.walk_to_x(target, tolerance=2.0, timeout_sec=tmo,
                                    platform_bounds=bounds, safe_margin=12.0):
                    log("[跳参测试] 试验 %d 走位到 x=%.0f 失败，跳过 %s"
                        % (trial + 1, target, mode))
                    return None
    jump = mc.jump_key
    dkey = _fm.KEY_RIGHT
    d_sign = 0
    held_dir = False
    hold_s = float(_fm.JUMP_HOLD_S)
    try:
        mc.stop()
        # 等走位余量（按键队列里的刹车）释放：cx 在 0.42s 窗口内变化 <0.1 面板px
        # （约 1.6 世界px）才认为站定；等待期间同步采 pre 基线。
        t_wait0 = time.monotonic()
        win = []
        while time.monotonic() - t_wait0 < 2.0:
            now_s = time.monotonic()
            _jump_param_sample(trial, mode, "pre", 0)
            snap = _minimap_snapshot()
            p = _realme_me_pos(snap)
            if p is not None:
                win.append((now_s, float(p[0])))
                while win and win[0][0] < now_s - 0.42:
                    win.pop(0)
                if len(win) >= 3 and (now_s - win[0][0]) >= 0.36:
                    xs = [w[1] for w in win]
                    if max(xs) - min(xs) < 0.10:
                        break
            time.sleep(0.02)
        for _ in range(5):      # 再补 0.1s 稳定基线
            _jump_param_sample(trial, mode, "pre", 0)
            time.sleep(0.02)
        # 站定后按真实站位重新选方向/核空间
        room = 0.0
        if mode != "vertical":
            cur_x = _jump_param_cur_x(mc)
            if cur_x is None:
                log("[跳参测试] 试验 %d 站定后取不到当前位置，跳过" % (trial + 1))
                return None
            room_r = hi - cur_x - margin
            room_l = cur_x - lo - margin
            if room_r >= room_l:
                d_sign, room = 1, room_r
            else:
                d_sign, room = -1, room_l
            if room < need:
                log("[跳参测试] 试验 %d 空间不足（右 %.0f/左 %.0f，需 %.0f），跳过 %s"
                    % (trial + 1, max(0.0, room_r), max(0.0, room_l), need, mode))
                return None
            dkey = _fm.KEY_RIGHT if d_sign > 0 else _fm.KEY_LEFT
        if mode == "run_dir":
            mc.driver.swap_direction(dkey)
            held_dir = True
            # 空间小时缩短助跑：起步延迟约 0.24s，至少要跑 0.2s 才到匀速
            run_s = max(0.45, min(0.80, 0.50 + (room - need) / 125.0))
            run_until = time.monotonic() + run_s
            while time.monotonic() < run_until:
                _jump_param_sample(trial, mode, "run", d_sign)
                time.sleep(0.02)
        elif mode == "push_dir":
            mc.driver.swap_direction(dkey)
            held_dir = True
        mc.driver.key_down(jump)
        t_jump = time.monotonic()
        _jump_param_sample(trial, mode, "jump", d_sign if held_dir else 0)
        jump_up_at = t_jump + hold_s
        dir_at = t_jump + 0.12      # air_dir：起跳后再按方向
        dir_up_at = t_jump + 0.70   # 落地前后松方向，防冲出平台（三种模式统一）
        end_at = t_jump + 1.60
        released = False
        while True:
            now = time.monotonic()
            if not released and now >= jump_up_at:
                mc.driver.key_up(jump)
                released = True
            if mode == "air_dir" and not held_dir and now >= dir_at:
                mc.driver.swap_direction(dkey)
                held_dir = True
            if mode in ("run_dir", "push_dir", "air_dir") and held_dir and now >= dir_up_at:
                mc.driver.key_up(dkey)
                held_dir = False
            if now >= end_at:
                break
            _jump_param_sample(trial, mode, "air", d_sign if held_dir else 0)
            time.sleep(0.02)
        _jump_param_sample(trial, mode, "end", d_sign if held_dir else 0)
        return True
    finally:
        try:
            mc.driver.key_up(jump)
        except Exception:
            pass
        if held_dir:
            try:
                mc.driver.key_up(dkey)
            except Exception:
                pass
        try:
            mc.stop()
        except Exception:
            pass


def _fullmap_jump_param_test_step(state, mm, now) -> None:
    """只测跳抓反解参数：每 tick 跑一次试验（动作在 _jump_param_run_trial）。"""
    loc = getattr(mm, "locator", None) or {}
    mid = str(loc.get("map_id") or "").strip()
    wp = loc.get("world_pos")
    if not mid or not wp:
        return
    graph = _fullmap_get_graph({"map_id": mid})
    if graph is None:
        return
    st = _FULLMAP_JUMP_PARAM
    if st.get("run_id") is None:
        st["run_id"] = time.strftime("%m%d_%H%M%S")
        old = _jump_param_archive_old()
        if old:
            log("[跳参测试] 旧数据已归档：%s" % old)
    total = len(_FULLMAP_JUMP_PARAM_MODES) * _FULLMAP_JUMP_PARAM_REPEAT
    if st["i"] >= total:
        if not st.get("done_logged"):
            st["done_logged"] = True
            log("[跳参测试] 全部 %d 次结束（完成 %d / 跳过 %d），数据：%s"
                % (total, st["ok"], st["skip"], _jump_param_csv_path()))
        return
    try:
        pid = int(loc.get("platform_id")) if loc.get("platform_id") is not None else None
    except (TypeError, ValueError):
        pid = None
    node = graph.nodes.get(pid) if pid is not None else None
    if node is None:
        lost = st.get("lost_since")
        if lost is None:
            st["lost_since"] = now
            lost = now
        if now - float(lost) >= 2.0:
            st["aborted"] = True
            st["i"] = total
            st["done_logged"] = True
            log("[跳参测试] 平台识别丢失超过 2s，中止本轮（完成 %d / 跳过 %d），数据：%s"
                % (st["ok"], st["skip"], _jump_param_csv_path()))
        elif now - float(st.get("log_at") or 0.0) >= 3.0:
            st["log_at"] = now
            log("[跳参测试] 还没识别到所处平台，等黄点/平台稳定")
        return
    st["lost_since"] = None
    bounds = (float(node.x_min), float(node.x_max))
    mc = _fullmap_get_motion(mm, state)
    i = int(st["i"])
    mode = _FULLMAP_JUMP_PARAM_MODES[i % len(_FULLMAP_JUMP_PARAM_MODES)]
    log("[跳参测试] 试验 %d/%d 模式=%s（平台 P%d x[%.0f,%.0f]）"
        % (i + 1, total, mode, int(pid), bounds[0], bounds[1]))
    try:
        ok = _jump_param_run_trial(mc, bounds, i, mode)
    except Exception as exc:
        log("[跳参测试] 试验 %d 异常：%s: %s" % (i + 1, type(exc).__name__, exc))
        ok = None
    if ok:
        st["ok"] += 1
    else:
        st["skip"] += 1
    st["i"] = i + 1


def _fullmap_selected_platforms(mm):
    """宿主「巡路平台/绳」多选 → 允许的平台 id 列表；空 = 全图。"""
    try:
        settings = getattr(mm, "settings", None) or {}
    except Exception:
        return []
    raw = (settings.get("fullmap_platform_whitelist")
           if isinstance(settings, dict) else None)
    if not isinstance(raw, (list, tuple, set)):
        return []
    out = []
    for value in raw:
        try:
            out.append(int(value))
        except (TypeError, ValueError):
            continue
    return out


def _fullmap_selected_ladders(mm):
    """宿主「巡路平台/绳」多选 → 允许的绳/梯 id 列表；空 = 不限绳梯。"""
    try:
        settings = getattr(mm, "settings", None) or {}
    except Exception:
        return []
    raw = (settings.get("fullmap_ladder_whitelist")
           if isinstance(settings, dict) else None)
    if not isinstance(raw, (list, tuple, set)):
        return []
    out = []
    for value in raw:
        try:
            out.append(int(value))
        except (TypeError, ValueError):
            continue
    return out


def _fullmap_edge_toggles(mm):
    """读取宿主「巡路动作」三项开关：(jump_grab, rope_jump, long_drop)。"""
    try:
        settings = getattr(mm, "settings", None) or {}
    except Exception:
        settings = {}
    if not isinstance(settings, dict):
        settings = {}
    return (
        bool(settings.get("fullmap_enable_jump_grab",
                          CONFIG.get("fullmap_enable_jump_grab", True))),
        bool(settings.get("fullmap_enable_rope_jump",
                          CONFIG.get("fullmap_enable_rope_jump", True))),
        bool(settings.get("fullmap_enable_long_drop",
                          CONFIG.get("fullmap_enable_long_drop", True))),
    )


def _fullmap_filter_action_types(graph, allow_jump_grab: bool,
                                 allow_rope_jump: bool,
                                 allow_long_drop: bool):
    """按动作类型总开关过滤 PlatformGraph 的边（委派给 fullmap_p9 模块）。"""
    try:
        from fullmap_p9 import filter_action_types as _p9_filter
        return _p9_filter(graph, allow_jump_grab, allow_rope_jump, allow_long_drop)
    except Exception:
        return graph


def _publish_patrol_path(state, fsm, cur_pid) -> None:
    """把当前规划路径原子写给宿主画布面板（委派给 fullmap_p9 模块）。"""
    try:
        from fullmap_p9 import publish_patrol_path as _p9_pub
        _p9_pub(state, fsm, cur_pid, os.path.dirname(_MINIMAP_DEMAND_PATH),
                log_fn=_fullmap_log)
    except Exception:
        pass


def _fullmap_log(msg: str) -> None:
    """全图巡路分级日志：默认过滤高频子步调试日志（· [ / [全图·阶段] / [P9·状态]），
    保留到达、闭环校验、战斗接管、恢复、告警与异常；设 fullmap_verbose_log=True 可全量输出。"""
    if not msg:
        return
    if not bool(CONFIG.get("fullmap_verbose_log", False)):
        s = str(msg)
        if (s.startswith("· [")
                or s.startswith("[全图·阶段] ")
                or s.startswith("[P9·状态] ")):
            return
    log(msg)


def _fullmap_get_p9(state):
    """获取或延迟初始化 P9Coordinator（BotState + DetectionGeneration + LootPlanner）。"""
    p9 = state.get("fullmap_p9")
    if p9 is not None:
        return p9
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
        return p9
    except Exception:
        return None


def _fullmap_autopilot_step(state, mm, now):
    """P3：八阶段 PatrolPhase + V4 每帧五步流水线（支持非阻塞动作执行）。"""
    loc = getattr(mm, "locator", None) or {}
    if not loc:
        # 跨进程读 locator 偶发拿到空字典（管道抖动）。若把空 dict 当"换图"，
        # 会每几秒重置一次 FSM/visited/边失败，角色原地不动直到看门狗停机
        # （实测 14:15:31~14:17:30 冻结 120s 后被 watchdog 杀掉）。
        _log_once_platform(
            "fullmap_loc_empty",
            "[全图·定位] locator 读空（跨进程抖动），沿用上次状态不重置")
        return
    if loc.get("generation") is not None:
        try:
            state["fullmap_generation"] = int(loc.get("generation"))
        except (TypeError, ValueError):
            pass
    # 巡路平台/绳多选（宿主「巡路平台/绳」下拉）：每帧随 settings 更新，空 = 全图
    _wl_pids = _fullmap_selected_platforms(mm)
    _wl_lids = _fullmap_selected_ladders(mm)
    state["fullmap_platform_whitelist"] = _wl_pids
    state["fullmap_ladder_whitelist"] = _wl_lids
    # 拉黑平台/绳子（宿主「拉黑平台」下拉）：
    #   平台 → 只排除出巡路目标池（不删拓扑、路径仍可路过）；
    #   绳/梯 → 从拓扑剔除（不抓不爬）
    _blk_pids, _blk_lids = _fullmap_selected_blacklist(mm)
    state["fullmap_platform_blocked"] = sorted(_blk_pids)
    wp = loc.get("world_pos")
    mid = str(loc.get("map_id") or "").strip()
    if not mid:
        mid = str(state.get("fullmap_graph_mid") or "").strip()
    if not mid:
        return
    _p9 = _fullmap_get_p9(state)
    if _p9 is not None:
        state["fullmap_generation"] = _p9.sync_generation(mid, state.get("fullmap_generation"))
    _base_graph = _fullmap_get_graph({"map_id": mid})
    graph = _fullmap_filtered_graph(_base_graph, _blk_lids)
    if graph is None:
        return
    # 若勾选了特定平台或绳子，进一步构建受限子图（按所选平台与绳子严格规划）
    _wl_sig = (tuple(sorted(set(_wl_pids))), tuple(sorted(set(_wl_lids))))
    if _wl_sig[0] or _wl_sig[1]:
        _sub_key = (id(graph), _wl_sig)
        _cached_sub = state.get("_fullmap_wl_sub_cache")
        if _cached_sub and _cached_sub[0] == _sub_key:
            graph = _cached_sub[1]
        else:
            if hasattr(graph, "filter_subgraph"):
                graph = graph.filter_subgraph(_wl_sig[0], _wl_sig[1])
            state["_fullmap_wl_sub_cache"] = (_sub_key, graph)
            if hasattr(_base_graph, "check_closed_loop"):
                _loop = _base_graph.check_closed_loop(_wl_sig[0], _wl_sig[1])
                log("[全图·闭环校验] %s（平台=%s 绳=%s）" % (
                    "可以闭环" if _loop.get("ok") else str(_loop.get("reason") or "巡路无法闭环"),
                    ",".join("P%d" % p for p in _wl_sig[0]) or "全部",
                    ",".join("R%d" % l for l in _wl_sig[1]) or "全部"))
    _edge_toggles = _fullmap_edge_toggles(mm)
    if not all(_edge_toggles):
        _et_key = (id(graph), _edge_toggles)
        _cached_et = state.get("_fullmap_et_sub_cache")
        if _cached_et and _cached_et[0] == _et_key:
            graph = _cached_et[1]
        else:
            graph = _fullmap_filter_action_types(graph, *_edge_toggles)
            state["_fullmap_et_sub_cache"] = (_et_key, graph)
    _blk_sig = (tuple(sorted(_blk_lids)), _wl_sig, _edge_toggles)
    if (state.get("fullmap_graph_mid") != mid
            or state.get("fullmap_graph_blk") != _blk_sig):
        _old_fsm = state.get("fullmap_fsm")
        if _old_fsm is not None and hasattr(_old_fsm, "cancel_async"):
            _old_fsm.cancel_async()
        state["fullmap_graph_mid"] = mid
        state["fullmap_graph_blk"] = _blk_sig
        state["fullmap_fsm"] = None
        state["fullmap_visited"] = set()
        state["fullmap_edge_fail"] = {}
        state["fullmap_exec"] = None
        state["fullmap_combat_yield"] = False
        if _blk_lids:
            log("[全图·拓扑] 拉黑绳/梯=%s → 剩余平台=%d 边=%d"
                % (sorted(_blk_lids), len(graph.nodes), len(graph.edges)))
    _pids_sig = tuple(sorted(_blk_pids))
    if state.get("fullmap_blocked_pids_logged") != _pids_sig:
        state["fullmap_blocked_pids_logged"] = _pids_sig
        if _pids_sig:
            log("[全图·巡路] 拉黑平台=%s：不作为巡路目标（路径可路过）"
                % ",".join("P%d" % p for p in _pids_sig))

    mc = _fullmap_get_motion(mm, state)
    fsm = state.get("fullmap_fsm")
    if fsm is None or fsm.graph is not graph:
        try:
            mc.graph = graph      # motion 侧同步过滤后的拓扑（绳界/脱困用）
        except Exception:
            pass
        import fullmap_motion as _fm
        fsm = _fm.PlatformPatrolFSM(
            graph, mc, log=_fullmap_log,
            verify_window=float(CONFIG.get("fullmap_verify_window", 0.30)),
            verify_y_tol=float(CONFIG.get("fullmap_verify_y_tol", 60.0)),
            dwell_sampler=lambda: _rand_s(CONFIG.get("fullmap_dwell_s", (3.0, 8.0))),
            get_explicit_target=lambda: state.get("fullmap_target_pid"),
            get_target_pids=lambda: state.get("fullmap_platform_whitelist") or [],
            get_blocked_pids=lambda: state.get("fullmap_platform_blocked") or [],
            dynamic_threshold=int(CONFIG.get("fullmap_dynamic_node_threshold", 6)),
            dynamic_retry_s=float(CONFIG.get("fullmap_dynamic_retry_s", 600.0)),
            dwell_point_mode=str(CONFIG.get("fullmap_dwell_point_mode", "arrival_bias")),
            dwell_bias_forward=CONFIG.get("fullmap_dwell_bias_forward_px", (10.0, 40.0)),
            dwell_lookahead_gap=CONFIG.get("fullmap_dwell_lookahead_gap_px", (15.0, 40.0)),
            dwell_danger_radius=float(CONFIG.get("fullmap_dwell_danger_radius_px", 18.0)),
            dwell_repeat_shift=float(CONFIG.get("fullmap_dwell_repeat_shift_px", 20.0)),
            dwell_stay_prob=float(CONFIG.get("fullmap_dwell_stay_prob", 0.30)),
            roam_prob=float(CONFIG.get("fullmap_roam_prob", 0.25)),
            interrupt_observe_s=CONFIG.get("fullmap_interrupt_observe_s", (0.0, 0.0)),
            non_blocking=bool(CONFIG.get("fullmap_non_blocking_motion", True)))
        state["fullmap_fsm"] = fsm
        state["fullmap_visited"] = fsm.visited
        state["fullmap_edge_fail"] = fsm.failures
        log("[全图·五步] 黄点锁位 → 平台追踪 → 抓绳爬层 → 跳跃重算 → 特殊接管")

    # OBSERVE 允许黄点/平台暂时未知，由状态机明确进 RECOVER，而不是静默 return。
    observation = {
        "platform_id": loc.get("platform_id") if wp else None,
        "world_pos": wp,
        "snapped_pos": loc.get("snapped_pos"),
        "filt_x": loc.get("filt_x"),
        "vx": loc.get("vx"),
        "on_rope": bool(loc.get("on_rope")),
        "map_id": mid,
    }
    try:
        phase = fsm.tick(observation)
    finally:
        # 非阻塞后台动作仍在执行时不得强抬方向键；动作结束或切入 VERIFY/RECOVER 时立即松键。
        if not (hasattr(fsm, "is_executing_async") and fsm.is_executing_async()):
            _hard_release_move_keys(state, "全图巡路阶段收尾")
    _publish_patrol_path(state, fsm, observation.get("platform_id"))
    state["fullmap_phase"] = phase.value
    state["fullmap_visited"] = fsm.visited
    state["fullmap_edge_fail"] = fsm.failures
    pending = fsm.pending
    state["fullmap_exec"] = ({
        "to": pending.get("to"), "at": pending.get("verify_started"),
        "key": pending.get("key"), "execute_ok": pending.get("execute_ok"),
    } if pending else None)
