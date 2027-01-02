# -*- coding: utf-8 -*-
"""demo_follow_me 語意模組：鎖敵、攻擊判定、技能施放與 Buff 管理。"""



def _attack_key_for_state(state):
    """按群攻开关返回本帧应使用的攻击键。

    群攻开启 + 攻击范围内 ≥2 只 monster → 群体攻击键；否则普通攻击键。
    """
    if (GROUP_ATTACK_ENABLED
            and int(state.get("attack_hit_count", 0) or 0) >= 2):
        return GROUP_ATTACK_KEY
    return ATTACK_KEY


def _ptr_random_target(state, info, dist_key: str):
    """从当前指针位置在识别区内随机走一段，返回 ((x, y), 距离)。

    取不到区域返回 (None, 0.0)；随机多次都不落在区内时退回区域中心。
    """
    region = _ptr_region(info)
    if region is None:
        return None, 0.0
    x1, y1, x2, y2 = region
    try:
        px = float(state.get("ptr_x"))
        py = float(state.get("ptr_y"))
    except (TypeError, ValueError):
        px, py = (x1 + x2) / 2.0, (y1 + y2) / 2.0
    move_px = CONFIG.get(dist_key, (30, 120))
    tries = max(1, int(CONFIG.get("um_esc_click_random_tries", 8)))
    for _ in range(tries):
        try:
            dist = _rand_s(move_px)
        except Exception:
            dist = 60.0
        angle = random.uniform(0.0, math.tau)
        nx = px + math.cos(angle) * dist
        ny = py + math.sin(angle) * dist
        if x1 <= nx <= x2 and y1 <= ny <= y2:
            return (nx, ny), dist
    return ((x1 + x2) / 2.0, (y1 + y2) / 2.0), 0.0


def _ptr_esc_target(state, info):
    """ESC 后点击的落点：识别区内、从当前指针位置随机走一段的那个点。"""
    return _ptr_random_target(state, info, "um_esc_click_move_px")


def _attack_mouse_csv_path() -> str:
    """攻击间隙鼠标日志：与 mouse_cursor_state.json 同目录（outputs/）。"""
    st_path = _ptr_state_path()
    if not st_path:
        return ""
    return os.path.join(os.path.dirname(st_path), "attack_mouse.csv")


def _attack_mouse_stat(state, dist: float, steps: int,
                       dur_ms: float, arrived: bool) -> None:
    """累计攻击期鼠标动作统计，按周期打一行（次数/距离/步数/耗时/未到位）。"""
    now = time.monotonic()
    st = state.get("atk_mouse_stat")
    if not isinstance(st, dict):
        st = {"at": now, "n": 0, "dist": 0.0, "max_dist": 0.0,
              "steps": 0, "dur": 0.0, "miss": 0}
        state["atk_mouse_stat"] = st
    st["n"] = int(st.get("n") or 0) + 1
    st["dist"] = float(st.get("dist") or 0.0) + float(dist)
    st["max_dist"] = max(float(st.get("max_dist") or 0.0), float(dist))
    st["steps"] = int(st.get("steps") or 0) + int(steps)
    st["dur"] = float(st.get("dur") or 0.0) + float(dur_ms)
    if not arrived:
        st["miss"] = int(st.get("miss") or 0) + 1
    period = max(1.0, float(CONFIG.get("attack_mouse_stat_s", 30.0)))
    if now - float(st.get("at") or now) < period:
        return
    n = max(1, int(st.get("n") or 0))
    _diag("[攻击鼠标] %.0fs：n=%d 均距=%.1fpx 最大=%.1fpx 均步数=%.1f "
        "均耗时=%.0fms 未到位=%d" % (
            period, n, float(st.get("dist") or 0.0) / n,
            float(st.get("max_dist") or 0.0),
            float(st.get("steps") or 0.0) / n,
            float(st.get("dur") or 0.0) / n, int(st.get("miss") or 0)))
    st.update({"at": now, "n": 0, "dist": 0.0, "max_dist": 0.0,
               "steps": 0, "dur": 0.0, "miss": 0})


def _attack_mouse_log(state, mm, kind: str, x0: float, y0: float,
                      x1: float, y1: float, dist: float, steps: int,
                      dur_ms: float, arrived: bool) -> None:
    """攻击期鼠标动作统计；默认不再追加写 outputs/attack_mouse.csv（设 attack_mouse_csv_enabled=True 开启）。"""
    _attack_mouse_stat(state, dist, steps, dur_ms, arrived)
    if not bool(CONFIG.get("attack_mouse_csv_enabled", False)):
        return
    path = _attack_mouse_csv_path()
    if not path:
        return
    loc = getattr(mm, "locator", {}) or {}
    pid = loc.get("platform_id")
    track = state.get("attack_probe_track_id")
    try:
        need_header = not os.path.exists(path)
        with open(path, "a", encoding="utf-8", newline="") as fh:
            if need_header:
                fh.write("ts,mono,map_id,platform_id,phase,kind,x0,y0,x1,y1,"
                         "dist,steps,dur_ms,arrived,track_id\n")
            fh.write("%.3f,%.3f,%s,%s,%s,%s,%.1f,%.1f,%.1f,%.1f,%.1f,%d,%.0f,%d,%s\n" % (
                time.time(), time.monotonic(),
                str(loc.get("map_id") or ""),
                "" if pid is None else str(pid),
                str(state.get("fullmap_phase") or ""), str(kind),
                float(x0), float(y0), float(x1), float(y1), float(dist),
                int(steps), float(dur_ms), 1 if arrived else 0,
                "" if track is None else str(track)))
    except Exception:
        return


def _attack_mouse_tick(state, snap, mm, now) -> None:
    """攻击间隙随机鼠标：一帧推进一步，不阻塞主循环。

    起点优先级：UM 最新 mouse 帧（screen_point，新鲜时作初始位置覆盖）→
    指针模型当前值 → 上次落盘落点（键鼠转发/上局落点）。
    只在没按住攻击键、没有纵向走位时推进；间隙结束立即落盘记录最终位置，
    目标保留，下一个间隙继续。
    """
    if not CONFIG.get("attack_mouse_enabled", True):
        return
    if state.get("jc_suppress") or globals().get("ms") is None:
        return

    # UM 帧：client_rect 用于屏幕换算；screen_point 只在新鲜时当初始位置
    um = _um_state()
    info = None
    fresh_seed = None
    if isinstance(um, dict) and um.get("_online"):
        mouse = um.get("mouse")
        if isinstance(mouse, dict) and _ptr_client_rect(mouse) is not None:
            info = mouse
            state["atk_mouse_info"] = mouse
            spt = mouse.get("screen_point")
            try:
                age = time.time() - float(mouse.get("ts") or 0.0)
            except (TypeError, ValueError):
                age = 1e9
            if (spt is not None
                    and age <= float(CONFIG.get("um_mouse_max_age_s", 0.5))):
                try:
                    fresh_seed = (float(spt[0]), float(spt[1]))
                except (TypeError, ValueError, IndexError):
                    fresh_seed = None
    if info is None:
        info = state.get("atk_mouse_info") or state.get("ptr_info")
    if info is None or _ptr_client_rect(info) is None:
        # UM 不在线（管道未连上）时没有 client_rect：以前这里直接跳过 → 鼠标
        # 整场没动过。屏幕抓取/本机 LKVM 都是本机桌面的绝对坐标，用主屏尺寸
        # 当兜底 client_rect，让「攻击间隙随机鼠标」照常工作。
        try:
            import ctypes
            _u = ctypes.windll.user32
            _sw, _sh = int(_u.GetSystemMetrics(0)), int(_u.GetSystemMetrics(1))
        except Exception:
            _sw = _sh = 0
        if _sw > 1 and _sh > 1:
            info = {"client_rect": [0, 0, _sw, _sh]}
            if not state.get("atk_mouse_fallback_logged"):
                state["atk_mouse_fallback_logged"] = True
                log("[攻击鼠标] UM 不在线：改用主屏 %d×%d 兜底" % (_sw, _sh))
    if info is None or _ptr_client_rect(info) is None:
        _n = time.monotonic()
        if _n - float(state.get("atk_mouse_no_rect_at") or 0.0) >= 5.0:
            state["atk_mouse_no_rect_at"] = _n
            log("[攻击鼠标] 跳过：没有 UM client_rect，无法换算屏幕坐标")
        return

    # 首次进入攻击接管：确定初始位置（UM 数据优先覆盖）
    if not state.get("atk_mouse_seeded"):
        state["atk_mouse_seeded"] = True
        seed = fresh_seed
        kind = "um_seed"
        if seed is None:
            seed = _ptr_load_seed(info)
            kind = "resume"
        old = (state.get("ptr_x"), state.get("ptr_y"))
        if seed is not None:
            state["ptr_x"], state["ptr_y"] = float(seed[0]), float(seed[1])
            state["ptr_calibrated"] = True
            state.pop("ptr_last_target", None)
            state.pop("ptr_dir", None)
            # 审计 C2（2026-12-19）：接管切换频繁时每次 seed 都重写落盘文件；
            # 距上次落盘 <5s 且位移 <20px 时跳过（指针状态已更新，落盘值仍是近值），
            # 避免每 1~2s 一次的无意义落盘与统计。
            _sv = state.get("atk_mouse_saved")
            _now2 = time.monotonic()
            _skip_save = False
            if (_sv is not None
                    and _now2 - float(_sv[0]) < 5.0
                    and math.hypot(float(seed[0]) - float(_sv[1]),
                                   float(seed[1]) - float(_sv[2])) < 20.0):
                _skip_save = True
            if not _skip_save:
                _ptr_save(state, info)
                state["atk_mouse_saved"] = (_now2, float(seed[0]), float(seed[1]))
            # 明细仅在 verbose 输出：接管频次高时（实测每 1~2s 一轮）这条会刷屏。
            if CONFIG.get("log_verbose") and not _skip_save:
                log("[攻击鼠标] 初始位置=%s (%.0f,%.0f)，原指针=%s" % (
                    "UM 上报" if kind == "um_seed" else "上次落点",
                    float(seed[0]), float(seed[1]),
                    "无" if old[0] is None else "(%.0f,%.0f)" % (
                        float(old[0]), float(old[1]))))
            if not _skip_save:
                _attack_mouse_log(state, mm, kind, float(seed[0]), float(seed[1]),
                                  float(seed[0]), float(seed[1]), 0.0, 0, 0.0, True)
        elif old[0] is None:
            log("[攻击鼠标] 无 UM 起点且无历史落点，跳过随机移动")
            return
        elif CONFIG.get("log_verbose"):
            log("[攻击鼠标] 沿用当前指针 (%.0f,%.0f)" % (
                float(old[0]), float(old[1])))

    # 攻击间隙判定：按住攻击键或纵向走位期间暂停推进（目标保留）
    target = state.get("atk_mouse_target")
    if bool(state.get("z_held")) or bool(state.get("atk_vertical_active")):
        if target is not None and not state.get("atk_mouse_paused_saved"):
            state["atk_mouse_paused_saved"] = True
            _ptr_save(state, info)      # 间隙结束也要记录最终位置
        return
    state["atk_mouse_paused_saved"] = False

    gap = CONFIG.get("attack_mouse_gap_s", (3.0, 12.0))
    try:
        gap_s = _rand_s(gap) if isinstance(gap, (list, tuple)) else float(gap)
    except Exception:
        gap_s = 1.2
    if target is None:
        if now < float(state.get("atk_mouse_due") or 0.0):
            return
        try:
            cx = float(state.get("ptr_x"))
            cy = float(state.get("ptr_y"))
        except (TypeError, ValueError):
            return
        wander = (random.random()
                  < float(CONFIG.get("attack_mouse_wander_prob", 0.15)))
        spec = (CONFIG.get("attack_mouse_wander_px", (20.0, 90.0)) if wander
                else CONFIG.get("attack_mouse_jitter_px", (1.0, 4.0)))
        try:
            dist = _rand_s(spec) if isinstance(spec, (list, tuple)) else float(spec)
        except Exception:
            dist = 2.0
        dist = max(0.5, float(dist))
        angle = random.uniform(0.0, math.tau)
        tx = cx + math.cos(angle) * dist
        ty = cy + math.sin(angle) * dist
        if CONFIG.get("attack_mouse_region_only", True):
            region = _ptr_region(info)
            if region is not None:
                x1, y1, x2, y2 = region
                tx = min(max(tx, x1), x2)
                ty = min(max(ty, y1), y2)
        state["atk_mouse_target"] = (float(tx), float(ty))
        state["atk_mouse_from"] = (cx, cy)
        state["atk_mouse_kind"] = "wander" if wander else "jitter"
        state["atk_mouse_started"] = now
        state["atk_mouse_steps"] = 0
        target = state["atk_mouse_target"]

    tx, ty = float(target[0]), float(target[1])
    steps = int(state.get("atk_mouse_steps") or 0)
    try:
        arrived = _ptr_step(state, tx, ty, info)
    except Exception as exc:
        state["atk_mouse_target"] = None
        state["atk_mouse_due"] = now + gap_s
        _log_once_platform("atk_mouse_err", "[攻击鼠标] 移动异常：%s" % exc)
        return
    state["atk_mouse_steps"] = steps + 1
    started = float(state.get("atk_mouse_started") or now)
    timeout = max(0.1, float(CONFIG.get("attack_mouse_move_timeout_s", 1.2)))
    if not arrived and (now - started) < timeout:
        return

    # 结束（到位/超时）：记录最终位置 + CSV
    try:
        fx = float(state.get("ptr_x"))
        fy = float(state.get("ptr_y"))
    except (TypeError, ValueError):
        fx, fy = tx, ty
    _ptr_save(state, info)
    _ptr_trail_add(state, fx, fy)
    from_pt = state.get("atk_mouse_from")
    if isinstance(from_pt, (list, tuple)) and len(from_pt) >= 2:
        x0, y0 = float(from_pt[0]), float(from_pt[1])
    else:
        x0, y0 = fx, fy
    _attack_mouse_log(state, mm, str(state.get("atk_mouse_kind") or "jitter"),
                      x0, y0, fx, fy, math.hypot(fx - x0, fy - y0),
                      int(state.get("atk_mouse_steps") or 0),
                      (now - started) * 1000.0, bool(arrived))
    state["atk_mouse_target"] = None
    state["atk_mouse_due"] = now + gap_s


def _um_set_suppress(state, on: bool) -> None:
    """切换攻击/移动抑制；开启当帧立即停止挂机并松开所有已按住的键。

    抑制期间主循环只转发 UM 的鼠标数据；shapes 结束按完 ESC 后解除抑制，
    下一帧自动恢复挂机。
    """
    on = bool(on)
    if on == bool(state.get("jc_suppress")):
        return
    state["jc_suppress"] = on
    if on:
        log("[抑制] UM 报告测谎小游戏进行中 → 立刻停止挂机，只转发 UM 鼠标数据")
        # 用「硬释放」而不是普通 _release_inputs：四个方向键无条件补发 up，
        # 连点按/瞬移失败后没登记进 state 的残留键也一起清掉。
        _hard_release_move_keys(state, "测谎小游戏，立即停止挂机")
        # 取消所有在途挂机动作：抑制期间不发键，解除后也从干净的待机状态
        # 重新判断，不能带着旧锁定/瞬移/补跳/切层状态继续执行。
        _patrol_clear_lock(state, "测谎小游戏")
        for _key in ("patrol_tp_pending", "patrol_tp_last_seq",
                     "attack_lock", "atk_predict_xy", "plat_me",
                     "atk_mouse_target", "atk_mouse_paused_saved"):
            state[_key] = None
        state["plat_wait_after_jump"] = False
        state["atk_vertical_active"] = False
        state["atk_retreat"] = False
        state["converged"] = False
        state["dl_phase"] = "IDLE"
        state["dl_active_rope"] = None
        state["dl_tp_target"] = None
        state["dl_drop_no_rope"] = False
        state["dl_drop_shift_until"] = None
        state["dl_drop_shift_dir"] = None
        state["dl_tp_settle_until"] = None
        state["dl_tp_nudge_until"] = None
        state["dl_idle_wait_eff"] = None
        state["dl_hesitate_until"] = None
        state["rest_seq"] = None
        state["rest_wait_after_jump"] = False
        # 安全区拉回也一并取消；解除抑制后由主循环按最新位置重新判断。
        state["safety_returning"] = False
        state["safety_pull_dir"] = None
        state["safety_sync_at"] = None
        state["safety_pull_until"] = 0.0
    else:
        log("[抑制] 已解除（ESC 已按完）→ 恢复挂机")
        # 测谎结束恢复挂机：同步重置停手计时与已告警标记，防止超 60s 告警后恢复首帧
        # 立刻二次误报，同时保证后续真卡住时可重新触发告警。
        state["last_attack_at"] = None
        state["attack_stall_alerted"] = False
        # 小游戏期间走的是 UM 鼠标转发，退出后可能残留“按住”的鼠标键。
        # 在手机游戏里这等价于虚拟摇杆一直被按住，角色会自己朝一个方向走，
        # 最终走出平台边沿掉下去（日志实测：小游戏后 10 分钟起，2 小时内
        # 反复从右边缘掉到 y=57.5，且期间脚本没有任何走位指令）。
        # 恢复挂机前把左右中键都补发一次抬起，清掉残留按键。
        mouse = globals().get("ms")
        if mouse is not None:
            for _btn in ("left", "right", "middle"):
                try:
                    mouse.up(_btn)
                except Exception:
                    pass


def _realme_facing_from_name(det_name):
    """按主界面配置解析后缀朝向；默认 _l=左、_m=右、_r=中间。

    只认最后一个下划线后的后缀（允许 l / r / m，以及 l1、r2 这类带数字的写法）。
    """
    name = str(det_name).strip().lower()
    if not _is_realme_name(name):
        return None
    _head, sep, tail = name.rpartition("_")
    if not sep or not tail or tail[0] not in ("l", "m", "r"):
        return None
    facing = str(CONFIG.get("realme_facing_" + tail[0], "none")).strip().lower()
    return facing if facing in ("left", "right", "middle") else None


def _tracked_monsters(snap, state):
    """03 §5~6：YOLO 检测→MOT→真实观测新鲜度硬门控，输出攻击可用框。"""
    raw = _outer_class_dets(snap, MONSTER)
    now = time.monotonic()
    seq = getattr(snap, "seq", None)
    stamp = seq if seq is not None else id(snap)
    tracker = state.get("monster_tracker")
    if tracker is None:
        from fullmap_tracking import MonsterTracker
        _cfg_buf_s = float(CONFIG.get("monster_tracker_buffer_ms", 120)) / 1000.0
        _det_fps = max(5.0, float(CONFIG.get("detect_fps", 12) or 12))
        _eff_buf_s = min(0.50, max(_cfg_buf_s, 3.0 / _det_fps))
        tracker = MonsterTracker(
            buffer_s=_eff_buf_s,
            assoc_px=float(CONFIG.get("monster_tracker_assoc_px", 65.0)))
        state["monster_tracker"] = tracker
    _snap_gen = getattr(snap, "generation", None)
    _cur_gen = state.get("fullmap_generation")
    if _snap_gen is not None and _cur_gen is not None:
        try:
            if int(_snap_gen) < int(_cur_gen):
                # 旧图晚到的 YOLO 检测批直接忽略，绝不污染新图轨迹
                return []
        except (TypeError, ValueError):
            pass
    if state.get("monster_tracker_stamp") != stamp:
        detections = []
        for det in raw:
            try:
                x1, y1, x2, y2 = [float(v) for v in det.screen_xyxy]
            except (TypeError, ValueError):
                continue
            item = {"bbox": (x1, y1, x2 - x1, y2 - y1),
                    "score": float(getattr(det, "conf", 0.0)),
                    "name": str(getattr(det, "name", MONSTER))}
            if _snap_gen is not None:
                item["generation"] = int(_snap_gen)
            detections.append(item)
        _gen = int(_snap_gen) if _snap_gen is not None else _cur_gen
        state["monster_tracker_tracks"] = tracker.update(
            detections, now, generation=_gen)
        state["monster_tracker_stamp"] = stamp
    tracks = state.get("monster_tracker_tracks") or []
    max_age = float(CONFIG.get("attack_observation_max_age_ms", 500)) / 1000.0
    track_age = float(CONFIG.get("attack_track_max_age_ms", 420)) / 1000.0
    max_misses = int(CONFIG.get("attack_observation_max_misses", 2))
    out = []
    for track in tracks:
        if not track.is_fresh_for_attack(now, max_age, track_age, max_misses):
            continue
        x, y, w, h = track.bbox
        out.append(SimpleNamespace(
            name=track.name, conf=track.score, zone="outer", screen_valid=True,
            screen_xyxy=(x, y, x + w, y + h), screen_center=(track.cx, track.cy),
            track_id=track.track_id, last_update_ts=track.last_update_ts,
            last_track_ts=track.last_track_ts,
            consecutive_full_scan_misses=track.consecutive_full_scan_misses,
            is_fresh_for_attack=True))
    return out


def _facing_arbiter(state):
    arb = state.get("facing_arbiter")
    if arb is None:
        from fullmap_tracking import FacingArbiter
        arb = FacingArbiter()
        state["facing_arbiter"] = arb
    return arb


def _hardware_facing(state):
    """02 §4.3：本地物理方向键优先；无物理输入时使用本脚本实际按住方向。"""
    try:
        user32 = ctypes.windll.user32
        left = bool(user32.GetAsyncKeyState(0x25) & 0x8000)
        right = bool(user32.GetAsyncKeyState(0x27) & 0x8000)
        if left != right:
            return "left" if left else "right"
    except Exception:
        pass
    held = state.get("dir_held") or state.get("plat_dir")
    if held not in ("left", "right"):
        held = next((k for k in ("left", "right") if k in (state.get("dl_dirs") or ())), None)
    if held:
        return held
    # 刚下发转向命令的一小段时间，模型仍可能报旧朝向，沿用命令方向。
    if time.monotonic() - float(state.get("facing_cmd_at") or 0.0) < 0.3:
        facing = state.get("realme_facing")
        if facing in ("left", "right"):
            return facing
    return None


def _update_facing_arbiter(state, dets, seq=None):
    """YOLO 左右类别分数进入 02 §4.2；同一识别 seq 绝不累计两次。"""
    now = time.monotonic()
    arb = _facing_arbiter(state)
    hardware = _hardware_facing(state)
    if seq is not None and state.get("facing_arbiter_seq") == seq and hardware is None:
        return state.get("realme_facing_stable")
    scores = {"left": 0.0, "right": 0.0}
    for det in dets or ():
        facing = _realme_facing_from_name(getattr(det, "name", ""))
        if facing in scores:
            scores[facing] = max(scores[facing], float(getattr(det, "conf", 0.0) or 0.0))
    stable = arb.update(scores["left"], scores["right"], now=now, hardware=hardware)
    if seq is not None:
        state["facing_arbiter_seq"] = seq
    if stable in ("left", "right"):
        state["realme_facing_stable"] = stable
        state["realme_facing"] = stable
        state["realme_facing_at"] = now
    return stable


def _lock_attack_facing(state):
    facing = (state.get("attack_lock") or {}).get("key")
    if facing not in ("left", "right"):
        facing = _known_facing(state)
    now = time.monotonic()
    duration = max(0.0, float(CONFIG.get("attack_facing_lock_s", 0.45)))
    if facing in ("left", "right"):
        _facing_arbiter(state).lock(facing, now, duration)
        state["realme_facing_stable"] = facing
        state["realme_facing"] = facing
        state["realme_facing_at"] = now
    state["facing_lock_value"] = facing if facing in ("left", "right") else None
    state["facing_lock_until"] = max(float(state.get("facing_lock_until") or 0.0),
                                     now + duration)

def _realme_facing_now(state):
    """最近一次真值 realme 后缀给出的朝向（TTL 内），过期或未知返回 None。"""
    facing = state.get("realme_facing")
    if facing not in ("left", "right", "middle"):
        return None
    at = float(state.get("realme_facing_at") or 0.0)
    ttl = max(0.0, float(CONFIG.get("realme_facing_ttl_s", 1.5)))
    if at <= 0.0 or time.monotonic() - at > ttl:
        return None
    return facing


def _known_facing(state):
    """硬件/实际按键优先，其次攻击保护锁与最后稳定朝向；丢帧不清空方向。"""
    hardware = _hardware_facing(state)
    if hardware in ("left", "right"):
        return hardware
    if time.monotonic() < float(state.get("facing_lock_until") or 0.0):
        locked = state.get("facing_lock_value")
        if locked in ("left", "right"):
            return locked
    stable = state.get("realme_facing_stable")
    if stable in ("left", "right"):
        return stable
    return _realme_facing_now(state)


def _attack_stall_detail(state, mm, mode) -> str:
    """给看门狗拼一句「卡在哪」：模式 + 当前阻塞原因 + 关键诊断值。"""
    mode = str(mode or state.get("active_mode") or "?")
    if state.get("jc_suppress"):
        return f"模式={mode}；测谎抑制中（等 shapes 结束）"
    parts = [f"模式={mode}"]
    if mm is None:
        parts.append("小地图无数据（宿主没在发布小地图）")
    elif getattr(mm, "me", None) is None:
        parts.append("小地图看不到角色（黄菱形）")
    last_snap = state.get("last_snap_ok_at")
    if last_snap:
        age = time.monotonic() - float(last_snap)
        if age >= float(CONFIG.get("snap_stall_warn_s", 5.0)):
            parts.append(f"识别无输出 {age:.0f}s")
    rp = str(state.get("rest_phase") or "grind")
    if rp in ("going", "resting"):
        parts.append(f"休息点={rp}")
    if mode == "patrol":
        parts.append("全图巡路未启用（空实现）")
    elif mode in ("dual_layer", "multi_layer"):
        parts.append(f"切层阶段={state.get('dl_phase') or '?'}")
        if mode == "multi_layer" and state.get("ml_level") is not None:
            parts.append(f"层号={state.get('ml_level')}"
                         f" 方向={state.get('ml_dir') or 'down'}")
        layer = state.get("dl_layer_stable")
        if layer:
            parts.append(f"当前层={layer}")
        if state.get("dl_no_monster_since") is not None:
            parts.append("同层无怪、在等切层")
    elif mode in ("platform", "platform_patrol"):
        center = None
        if mm is not None and isinstance(getattr(mm, "settings", None), dict):
            center = mm.settings.get("platform_center")
        if not center:
            center = CONFIG.get("platform_center")
        if not center:
            parts.append("未设置平台中心")
        elif state.get("converged") is False:
            parts.append("不在平台容错圈内（正在走回）")
    return "；".join(parts)


def _attack_stall_tick(state, snap, mm, mode) -> None:
    """长时间没攻击 / 识别没输出的看门狗：只写日志 + 企业微信，不恢复任何动作。"""
    now = time.monotonic()
    if state.get("last_attack_at") is None:
        state["last_attack_at"] = now
    if state.get("last_snap_ok_at") is None:
        state["last_snap_ok_at"] = now
    if now - _SCRIPT_START_AT < 10.0:
        # 启动宽限：模型/识别还没热起来，先不提醒，计时也从现在开始
        state["last_attack_at"] = now
        if snap is not None:
            state["last_snap_ok_at"] = now
        return
    jc = bool(state.get("jc_suppress"))
    if not jc and snap is not None:
        state["last_snap_ok_at"] = now
    # 长时间没攻击：超过阈值才记录（日志 + 企业微信），同一段只提醒一次
    warn_s = max(5.0, float(CONFIG.get("attack_stall_warn_s", 60.0)))
    idle = now - float(state["last_attack_at"])
    if idle < warn_s or state.get("attack_stall_alerted"):
        return
    state["attack_stall_alerted"] = True
    detail = _attack_stall_detail(state, mm, mode)
    log(f"[看门狗] 已 {idle:.0f}s 没有攻击：{detail}")
    _webhook_alert_async(
        f"【挂机提醒】已 {idle/60.0:.1f} 分钟没有攻击，可能卡住：{detail}",
        "[看门狗]")


def _update_realme_facing_model(state, snap):
    """每帧从当前识别结果刷新 realme 模型姿态（只写 realme_facing_model）。

    爬绳/切层阶段原本只有攻击/巡逻路径才会调 `_remember_realme` 刷新姿态，
    状态会停留在爬绳前的旧值；到顶判定依赖“姿态=中间”，旧值超 TTL 后永远
    判不到顶。这里让双层挂机每帧读一次模型的 realme 后缀，保持姿态实时。
    """
    if snap is None:
        return
    try:
        thr = float(CONFIG.get("realme_attack_min_conf", 0.30))
        dets = _outer_class_dets(snap, REALME, thr)
        if not dets:
            return
        best = max(dets, key=lambda d: float(getattr(d, "conf", 0.0)))
        facing = _realme_facing_from_name(getattr(best, "name", ""))
        _snap_seq = getattr(snap, "seq", None)
        if facing in ("left", "right", "middle"):
            _fm_ts = time.monotonic()
            state["realme_facing_model"] = facing
            state["realme_facing_model_at"] = _fm_ts
            state["realme_facing_model_sample"] = (facing, _fm_ts, _snap_seq)
        _update_facing_arbiter(state, dets, _snap_seq)
    except Exception:
        pass


def _prune_attack_blacklist(state) -> int:
    """清掉过期的退避黑名单；有变化就递增版本号（让 probe 缓存失效）。"""
    bl = state.get("attack_blacklist") or []
    if not bl:
        return int(state.get("attack_blacklist_ver", 0))
    now = time.monotonic()
    live = [item for item in bl if float(item[1]) > now]
    if len(live) != len(bl):
        state["attack_blacklist"] = live
        state["attack_blacklist_ver"] = int(state.get("attack_blacklist_ver", 0)) + 1
    return int(state.get("attack_blacklist_ver", 0))


def _attack_blacklist_hit(state, mbox) -> bool:
    """怪物框中心是否落在退避黑名单内（距离 < attack_retreat_match_px）。"""
    if not CONFIG.get("attack_giveup_enabled", True):
        return False
    bl = state.get("attack_blacklist") or []
    if not bl:
        return False
    match_px = float(CONFIG.get("attack_retreat_match_px", 40))
    cx, cy = _box_center(mbox)
    now = time.monotonic()
    for item in bl:
        box, until = item[0], float(item[1])
        if until <= now:
            continue
        bx, by = _box_center(box)
        if math.hypot(cx - bx, cy - by) < match_px:
            return True
    return False


def _attack_probe(snap, state, mm=None, at_center: bool = False,
                  monster_filter=None, filter_key=None):
    """同一帧内的攻击判定（不跨帧）；同一 seq+小地图帧+黑名单版本复用缓存。

    规则：realme 框按 `attack_range_px` 向上/下/左/右外扩得到攻击范围，
    任意 monster 框与该范围**相交**就算「该按攻击键」（不再看怪物框中心）。
    边界接触（零面积重叠）也算命中，见 `_box_intersects`。
    realme 丢失时按「平台中心锚点 → 最后检出位置记忆 → 可选菱形反推」兜底。
    退避黑名单内的怪物位置会被跳过（不参与选中）。
    """
    bl_ver = _prune_attack_blacklist(state)
    seq = getattr(snap, "seq", None)
    mm_seq = getattr(mm, "seq", None)
    thr = float(CONFIG.get("realme_attack_min_conf", 0.30))
    key = (seq, mm_seq, bl_ver, filter_key)
    if seq is not None and state.get("probe_key") == key:
        cached = state["probe"]
        if cached[0]:
            max_age = float(CONFIG.get("attack_observation_max_age_ms", 500)) / 1000.0
            if time.monotonic() - float(state.get("probe_at") or 0.0) > max_age:
                cached = (False, "真实攻击观测已超过 500ms", None, cached[3], [])
                state["probe"] = cached
                state["attack_box_kind"] = None
                state["attack_probe_track_id"] = None
        state["probe_diag"] = {
            "seq": seq, "source": state.get("probe_source") or "",
            "has": bool(cached[0]), "why": cached[1],
            "mbox": cached[2], "rbox": cached[3],
            "realme_diag": _realme_diag_text(snap, thr),
        }
        return cached

    monsters = _tracked_monsters(snap, state)
    truth = _outer_class_dets(snap, REALME, thr)
    truth = _realme_prior_filter(state, snap, truth, mm)
    _update_facing_arbiter(state, truth, seq)
    source, box, reason, used_truth = _realme_resolve(
        state, snap, truth, thr, mm, at_center)
    realmes = list(truth) if used_truth else []
    if box is not None and not used_truth:
        cx = (box[0] + box[2]) / 2.0
        cy = (box[1] + box[3]) / 2.0
        realmes = [SimpleNamespace(
            name=REALME, conf=0.0, zone="outer", screen_valid=True,
            screen_xyxy=box, screen_center=(cx, cy))]

    chosen, why = None, ""
    chosen_rank = None
    chosen_box_kind = None
    hit_count = 0                      # 攻击范围内命中的 monster 数量（群体攻击判据）
    front_hit_count = 0                # 只向前方群攻时：当前朝向正前方命中的怪数
    rear_hit_count = 0                 # 只向前方群攻时：转身朝后方命中的怪数
    from fullmap_tracking import directional_attack_box, skirmish_box
    facing = _known_facing(state)
    behind_x = float(CONFIG.get("attack_behind_x", 40.0))
    # 群攻开启时：按 group_attack_direction 决定范围形态
    # - forward（只向前方）：跟随 realme 朝向，只向前方延伸 GROUP_ATTACK_RANGE
    # - both（两边都攻击）：左右对称各延伸 GROUP_ATTACK_RANGE
    grp_forward_only = bool(
        GROUP_ATTACK_ENABLED and GROUP_ATTACK_DIRECTION == "forward")
    if grp_forward_only:
        attack_reach = dict(ATTACK_RANGE, forward=GROUP_ATTACK_RANGE)
        attack_lateral = None
    elif GROUP_ATTACK_ENABLED:
        attack_reach = ATTACK_RANGE
        attack_lateral = GROUP_ATTACK_RANGE
    else:
        attack_reach = ATTACK_RANGE
        attack_lateral = None
    for monster in monsters:
        try:
            mbox = tuple(float(v) for v in monster.screen_xyxy)
        except (TypeError, ValueError):
            continue                   # 没有可用屏幕框的怪物不参与判定
        if _attack_blacklist_hit(state, mbox):
            continue                   # 退避黑名单内的位置本帧不选中
        if monster_filter is not None and not monster_filter(monster):
            continue                   # P8：栏外怪只被战斗层忽略，不影响拓扑巡路
        for realme in realmes:
            front = directional_attack_box(
                realme.screen_xyxy, facing, attack_reach, behind_x,
                lateral=attack_lateral)
            rear = (directional_attack_box(
                realme.screen_xyxy, facing, attack_reach, behind_x,
                rear=True, lateral=attack_lateral)
                    if CONFIG.get("attack_rear_box_enabled", True) else None)
            # 面积门槛：怪框与攻击盒的相交面积须 ≥ 怪框面积的 attack_hit_min_overlap
            # 才算命中（0=旧行为：边界擦碰即命中）。默认 0.10 只滤掉“贴边擦一下”
            # 的极端情况，减少空挥。
            _min_ov = max(0.0, min(1.0, float(
                CONFIG.get("attack_hit_min_overlap", 0.0) or 0.0)))
            _front_hit = (_box_intersects(mbox, front)
                          and _box_overlap_ratio(front, mbox) >= _min_ov)
            _rear_hit = (rear is not None and _box_intersects(mbox, rear)
                         and _box_overlap_ratio(rear, mbox) >= _min_ov)
            box_kind = "front" if _front_hit else (
                "rear" if _rear_hit else None)
            if box_kind is None:
                continue
            hit_count += 1             # 每只怪物只计一次
            if _front_hit:
                front_hit_count += 1
            if _rear_hit:
                rear_hit_count += 1
            rx0 = (realme.screen_xyxy[0] + realme.screen_xyxy[2]) / 2.0
            ry0 = (realme.screen_xyxy[1] + realme.screen_xyxy[3]) / 2.0
            mx0, my0 = _box_center(mbox)
            d = _dist((mx0, my0), (rx0, ry0))
            side = "left" if mx0 < rx0 else "right"
            facing_rank = 1 if facing in ("left", "right") and side != facing else 0
            rank = (facing_rank, 0 if box_kind == "front" else 1, d,
                    int(getattr(monster, "track_id", 0) or 0))
            if chosen_rank is None or rank < chosen_rank:
                chosen_rank = rank
                chosen_box_kind = box_kind
                chosen = (monster, realme)
                state["attack_box"] = front if box_kind == "front" else rear
            break
    if grp_forward_only:
        state["attack_hit_count"] = (
            front_hit_count if chosen_box_kind == "front"
            else (rear_hit_count if chosen_box_kind == "rear" else 0))
    else:
        state["attack_hit_count"] = hit_count
    state["attack_box_kind"] = chosen_box_kind
    state["attack_probe_track_id"] = (getattr(chosen[0], "track_id", None)
                                      if chosen is not None else None)
    if chosen is not None and CONFIG.get("attack_skirmish_enabled", False):
        state["attack_skirmish_box"] = skirmish_box(
            chosen[1].screen_xyxy, CONFIG.get("attack_skirmish_distance_px", 60.0))
    else:
        state["attack_skirmish_box"] = None

    # 真值 realme 才更新记忆/锚点；兜底位置、短暂丢帧沿用值都不能续期
    if used_truth and truth:
        best = chosen[1] if chosen is not None else max(
            realmes, key=lambda d: float(getattr(d, "conf", 0.0)))
        _remember_realme(state, best, mm, at_center)

    if chosen is not None:
        monster, realme = chosen
        rx = (realme.screen_xyxy[0] + realme.screen_xyxy[2]) / 2.0
        ry = (realme.screen_xyxy[1] + realme.screen_xyxy[3]) / 2.0
        dist = _dist(monster.screen_center, (rx, ry))
        conf_txt = (f"{monster.conf:.2f}" if source == "真值"
                    else f"兜底 {source}")
        why = (f"{REALME} {chosen_box_kind} 攻击盒与 {MONSTER} 框相交（track="
               f"{getattr(monster, 'track_id', None)}，{MONSTER} conf "
               f"{conf_txt}，距 {REALME} 中心 {dist:.0f}px，来源={source}）")
    elif not realmes:
        why = f"本帧没有 {REALME} 框，且兜底不可用（{reason}）"
    elif not monsters:
        why = (f"{REALME} 攻击范围内没有 {MONSTER}（本帧没有 {MONSTER} 框，"
               f"来源={source}）")
    else:
        why = (f"{len(monsters)} 个 {MONSTER} 的框都不与 {REALME} 攻击范围相交"
               f"（来源={source}）")

    try:
        _log_attack_frame(state, monsters, realmes, chosen, seq, source)
    except Exception:
        pass          # 诊断日志失败绝不能影响攻击判定（2026-12-20：rng['left'] KeyError 教训）
    result = (chosen is not None, why,
              tuple(chosen[0].screen_xyxy) if chosen else None,
              tuple(chosen[1].screen_xyxy) if chosen else None, [])
    state["probe_seq"] = seq
    state["probe_at"] = time.monotonic()
    state["probe_key"] = key
    state["probe_source"] = source
    state["probe"] = result
    state["probe_diag"] = {
        "seq": seq, "source": source, "has": result[0], "why": result[1],
        "mbox": result[2], "rbox": result[3],
        "realme_diag": _realme_diag_text(snap, thr),
    }
    return result


def _log_attack_frame(state, monsters, realmes, chosen, seq, source="真值"):
    """攻击判定诊断日志（限频 1 秒）：框数、最高 conf、命中数、结论。"""
    now = time.monotonic()
    if now - float(state.get("attack_log_ts", 0.0)) < 1.0:
        return
    state["attack_log_ts"] = now
    top_m = max((d.conf for d in monsters), default=None)
    top_r = max((d.conf for d in realmes), default=None)
    rng = ATTACK_RANGE
    if top_m is None and top_r is None:
        verdict = f"本帧没有 {REALME}/{MONSTER} 框"
    elif top_r is None:
        verdict = f"没有 {REALME} 框（攻击范围无法确定）"
    elif top_m is None:
        verdict = f"没有 {MONSTER} 框"
    elif chosen is not None:
        r_conf = (f"conf {chosen[1].conf:.2f}" if source == "真值"
                  else f"兜底 {source}")
        verdict = (f"命中（{MONSTER} conf {chosen[0].conf:.2f} / "
                   f"{REALME} {r_conf}）")
    else:
        verdict = f"{MONSTER} 框都不与外扩范围相交"
    r_top_txt = ("无" if top_r is None else
                 (f"{top_r:.2f}" if source == "真值" else f"兜底{source}"))
    hit_n = int(state.get("attack_hit_count", 0) or 0)
    atk_key = _attack_key_for_state(state)
    # 2026-12-20：attack_range_px 只有 up/down/forward（没有 left/right），原来直接
    # rng['left'] 每次打日志都抛 KeyError，把 _attack_probe 整帧作废；改成按实际键拼接。
    _rng_names = (("up", "上"), ("down", "下"), ("forward", "前"),
                  ("left", "左"), ("right", "右"))
    _rng_txt = "/".join(f"{cn}{rng[k]}" for k, cn in _rng_names if k in rng) or str(rng)
    _diag(f"[attack] seq={seq} 来源={source}：{REALME} 框 {len(realmes)} 个（最高 conf "
        f"{r_top_txt}），{MONSTER} 框 {len(monsters)} 个"
        f"（最高 conf {'无' if top_m is None else f'{top_m:.2f}'}），外扩 "
        f"{_rng_txt}px，"
        f"范围内 {hit_n} 只 → "
        f"结论：{verdict}，{'允许' if chosen else '不按'} {atk_key.upper()}")


def _jump_px(prev, me, anchor):
    """相对上一入窗帧的最大位移（x 方向看双方，y 方向看锚点）。"""
    t_cy = (prev["t_box"][1] + prev["t_box"][3]) / 2.0
    return max(
        abs(me.screen_center[0] - prev["me_x"]),
        abs(anchor.screen_center[0] - prev["t_x"]),
        abs(anchor.screen_center[1] - t_cy),
    )


def _is_suspect(state, snap, me, anchor):
    """本帧是否「跳变可疑」：相对上一帧位移超过 jump_limit_px。

    可疑帧不参与平滑、不触发垂直停机、不改攻击键状态——单帧误判不能推动任何动作。
    结果按 seq 缓存：主循环 12.5Hz 轮询同一帧时不会重复判定/重复计数。
    """
    seq = getattr(snap, "seq", None)
    if state.get("suspect_seq") == seq:
        return bool(state.get("suspect_result"))
    hist = state.get("hist") or []
    result = False
    if hist and me is not None and anchor is not None and hist[-1].get("seq") != seq:
        result = _jump_px(hist[-1], me, anchor) > CONFIG["jump_limit_px"]
    state["suspect_seq"] = seq
    state["suspect_result"] = result
    return result


def _effective(state):
    """按平滑窗口给出 (水平误差, 是否可攻击, 说明, T 框, monster 框)。

    窗口内过半帧命中才算「可攻击」，monster / realme 框取这些帧的中位数再复核一次
    几何条件（防止平滑后位置漂出范围）；帧数不足时按已有帧算。
    """
    hist = state.get("hist") or []
    if not hist:
        return (None, False, "没有可用帧", None, None)
    # 误差只用"本次按键之后"的帧：按住方向键移动时用旧帧取中位数会产生滞后，
    # 导致过冲；攻击判定仍用完整窗口（它是位置无关的存在性判定）。
    gen = state.get("gen", 0)
    fresh = [h for h in hist if h.get("gen") == gen] or hist
    err = _median([h["t_x"] for h in fresh]) - _median([h["me_x"] for h in fresh])
    tbox = tuple(_median([h["t_box"][i] for h in hist]) for i in range(4))

    flags = [h["attack"] for h in hist]
    if sum(1 for flag in flags if flag) * 2 < len(flags):
        _has, why, _mbox, _rbox, _fails = state.get("probe") or (
            False, f"{REALME} 攻击范围内没有 {MONSTER}", None, None, [])
        return (err, False,
                f"{why}（平滑窗口 {len(flags)} 帧里多数没有命中）",
                tbox, None)

    boxes = [h["monster_box"] for h in hist if h["monster_box"]]
    rboxes = [h["realme_box"] for h in hist if h["realme_box"]]
    if not boxes or not rboxes:
        return err, False, f"{REALME} 攻击范围内没有 {MONSTER}", tbox, None
    mbox = tuple(_median([b[i] for b in boxes]) for i in range(4))
    rbox = tuple(_median([b[i] for b in rboxes]) for i in range(4))
    zone = _expand_box(rbox, ATTACK_RANGE)
    cx = (mbox[0] + mbox[2]) / 2.0
    cy = (mbox[1] + mbox[3]) / 2.0
    if not (zone[0] <= cx <= zone[2] and zone[1] <= cy <= zone[3]):
        return (err, False,
                f"{REALME} 攻击范围内没有 {MONSTER}"
                f"（平滑后中心 ({cx:.0f},{cy:.0f}) 不在外扩范围内）",
                tbox, mbox)
    rx = (rbox[0] + rbox[2]) / 2.0
    ry = (rbox[1] + rbox[3]) / 2.0
    return (err, True,
            f"{REALME} 攻击范围内有 {MONSTER}"
            f"（距 {REALME} 中心 {_dist((cx, cy), (rx, ry)):.0f}px）",
            tbox, mbox)


def _log_attack(state, has, why, tbox, mbox, seq):
    """只在「可攻击 / 不可攻击」状态切换时各打一条日志。"""
    if has:
        if state.get("attack_ok") is not True:
            state["attack_ok"] = True
            log(f"{REALME} 攻击范围内有 {MONSTER}，允许 "
                f"{_attack_key_for_state(state).upper()}：{why}，"
                f"{MONSTER} 框={_fmt_xyxy(mbox)}，目标框={_fmt_xyxy(tbox)}，"
                f"帧 seq={seq}")
    elif state.get("attack_ok") is not False:
        state["attack_ok"] = False
        log(f"{REALME} 攻击范围内无 {MONSTER}，不按 {ATTACK_KEY.upper()}：{why}；"
            f"目标框={_fmt_xyxy(tbox)}，帧 seq={seq}")


def _attack_tap_gap_s() -> float:
    """攻击换向的最小间隔：中位 0.42s 右偏；关闭时退回旧固定 0.3s。"""
    if not (CONFIG["human_enabled"] and CONFIG.get("human_lognorm_enabled", True)):
        return 0.3
    return _rand_lognorm_s(0.42, 0.35, 0.22, 1.0)


def _attack_vertical_jump_gap_s() -> float:
    """纵向补跳间隔：中位 0.85s 右偏；关闭时退回 attack_vertical_jump_s 固定值。"""
    if not (CONFIG["human_enabled"] and CONFIG.get("human_lognorm_enabled", True)):
        return float(CONFIG.get("attack_vertical_jump_s", 0.8))
    return _rand_lognorm_s(0.85, 0.45, 0.30, 2.6)


def _z_release(state, reason="", immediate=False):
    """松开当前按住的攻击键，并释放当前锁定的 monster（目标消失/切换/攻击结束）。"""
    state.pop("z_release_due", None)
    state.pop("z_release_reason", None)
    lock = state.pop("attack_lock", None)
    if lock is not None:
        state["atk_key"] = None
        _diag(f"[攻击] 释放锁定 {MONSTER}（{reason or '攻击结束'}）："
            f"方向={str(lock.get('key') or '-').upper()}，"
            f"框={_fmt_xyxy(lock.get('box'))}")
    if not state.get("z_held"):
        state["atk_key_held"] = None
        return
    key = str(state.get("atk_key_held") or ATTACK_KEY).strip().lower() or ATTACK_KEY
    if not immediate:
        _rj = _human_release_jitter_s()
        if _rj > 0.0:
            sleep(_rj)
    try:
        kb.up(key)
        _diag(f"已松开 {key.upper()}（{reason}）" if reason else f"已松开 {key.upper()}")
    except Exception as exc:
        # 主程序停止脚本时会统一 release_all，这里失败不会导致键位永久卡住
        log(f"松开 {key.upper()} 失败（停止时会兜底释放）：{exc}")
    finally:
        state["z_held"] = False
        state["atk_key_held"] = None
        # 松开后要重新攒确认帧才能再按，防止“抬了立刻又按”在阈值边缘抖动
        state["ready_n"] = 0
        state["ready_seq"] = None


def _reset_transient_combat_and_motion_state(state, *, reset_attack_stall: bool = True) -> None:
    """P1-H5: 暂停/重连接管时清空追怪锁、瞬移待判、旧速度估计与追踪缓存，防止恢复首帧被旧状态拉扯。"""
    if not isinstance(state, dict):
        return
    keys = ["patrol_lock", "patrol_new", "patrol_tp_pending",
            "speed_est", "plat_seq", "plat_me"]
    if reset_attack_stall:
        keys.append("last_attack_at")
        state["attack_stall_alerted"] = False
    for _k in keys:
        state[_k] = None
    for _k in ("attack_cadence", "combat_brain", "atk_break_at", "atk_break_until"):
        state.pop(_k, None)
    _hist = state.get("dl_cx_hist")
    if isinstance(_hist, list):
        _hist.clear()
    elif hasattr(_hist, "clear"):
        try:
            _hist.clear()
        except Exception:
            pass
    _mm_cache = globals().get("_MM_SNAPSHOT_CACHE")
    if isinstance(_mm_cache, dict):
        _mm_cache["entry"] = (0.0, None)
        _mm_cache["at"] = 0.0
        _mm_cache["snap"] = None
    _v_cache = globals().get("_VITAL_CACHE")
    if isinstance(_v_cache, dict):
        _v_cache["key"] = None
        _v_cache["data"] = None
        _v_cache.pop("shm_seq", None)
    _reset_after_teleport(state)


def _attack_diag(state, branch: str, *, in_circle=None, dist=None) -> None:
    """平台路径的节流诊断：每 2 秒最多一行，只读状态，不影响任何判定。

    内容：最终分支、probe 结果与 realme 来源、选中怪物距离、me 是否在容错圈、
    jc 抑制、Z 当前是否按住、寻怪用的 realme 来源。
    """
    now = time.monotonic()
    if now - float(state.get("atk_diag_at") or 0.0) < _ATK_DIAG_INTERVAL_S:
        return
    state["atk_diag_at"] = now
    probe = state.get("probe_diag") or {}
    if probe:
        probe_txt = (f"{'命中' if probe.get('has') else '未命中'}"
                     f"(seq {probe.get('seq')})")
        if probe.get("why"):
            probe_txt += f" {probe.get('why')}"
    else:
        probe_txt = "本帧未调用"
    if dist is None and probe.get("mbox") and probe.get("rbox"):
        mb, rb = probe["mbox"], probe["rbox"]
        dist = math.hypot((mb[0] + mb[2]) / 2.0 - (rb[0] + rb[2]) / 2.0,
                          (mb[1] + mb[3]) / 2.0 - (rb[1] + rb[3]) / 2.0)
    lock = state.get("attack_lock") or {}
    lock_box = lock.get("box")
    if lock_box:
        lcx, lcy = _box_center(lock_box)
        lock_txt = f"({lcx:.0f},{lcy:.0f})"
    else:
        lock_txt = "-"
    pred = state.get("atk_predict_xy")
    pred_txt = "-" if not pred else f"({float(pred[0]):.0f},{float(pred[1]):.0f})"
    ady = state.get("atk_dy")
    ady_txt = "-" if ady is None else f"{float(ady):.0f}px"
    _diag(f"[攻击诊断] 分支={branch}"
        f"｜realme来源(probe)={probe.get('source') or '-'}"
        f"｜probe={probe_txt}"
        f"｜选中怪物距离={'-' if dist is None else f'{float(dist):.0f}px'}"
        f"｜圈内={'-' if in_circle is None else ('是' if in_circle else '否')}"
        f"｜jc_suppress={'是' if state.get('jc_suppress') else '否'}"
        f"｜z_held={'是' if state.get('z_held') else '否'}"
        f"｜攻击键={_attack_key_for_state(state).upper()}"
        f"({'按住' if state.get('z_held') else '未按'})"
        f"｜范围内怪数={int(state.get('attack_hit_count', 0) or 0)}"
        f"｜锁定方向={(state.get('attack_lock') or {}).get('key') or '-'}"
        f"｜锁定={lock_txt}"
        f"｜换目标原因={state.get('atk_switch_reason') or '-'}"
        f"｜预测={pred_txt}"
        f"｜纵向差={ady_txt}"
        f"｜退避={'是' if state.get('atk_retreat') else '否'}"
        f"｜锁定次数={int(state.get('atk_count', 0))}"
        f"｜realme诊断={probe.get('realme_diag') or '-'}"
        f"｜寻怪realme来源={state.get('patrol_target_source') or '-'}")


def _platform_target(mm, settings):
    """平台中心换算成当前小地图局部像素；未设置返回 None。"""
    center = settings.get("center") or CONFIG["platform_center"] or {}
    return _point_to_mm_px(mm, center)


def _jump_state(state) -> dict:
    st = state.get("jump_state")
    if not isinstance(st, dict):
        st = {}
        state["jump_state"] = st
    return st


def _reset_jump_state(state, reason: str = "") -> None:
    """清掉补跳等待/收益统计；skip_until（暂停补跳）保留。"""
    st = _jump_state(state)
    st.update({"pending": False, "mode": None, "pre_dist": None, "pre_dy": None,
               "pre_seq": None, "at": 0.0, "count": 0, "no_gain": 0,
               "last_gain": None})
    if reason:
        _diag(f"补跳状态已重置（{reason}）")


def _nearest_monster_dy(snap, state, mm):
    """平台中心用：找水平方向在攻击范围内、纵向最近的 monster，返回其 dy。

    dy = monster.y - realme.y（屏幕像素，负数表示怪物在角色上方）。没有合格目标
    或 realme 不可用时返回 None。
    """
    if snap is None:
        return None
    thr = float(CONFIG.get("realme_attack_min_conf", 0.30))
    truth = _outer_class_dets(snap, REALME, thr)
    truth = _realme_prior_filter(state, snap, truth, mm)
    _source, box, _reason, _used = _realme_resolve(
        state, snap, truth, thr, mm, True)
    if box is None:
        return None
    rx, ry = _box_center(box)
    try:
        _fwd_dy = float(ATTACK_RANGE.get("forward", 0.0) or 0.0)
        reach = max(float(ATTACK_RANGE.get("left", _fwd_dy) or 0.0),
                    float(ATTACK_RANGE.get("right", _fwd_dy) or 0.0))
    except (TypeError, ValueError):
        reach = 0.0
    reach = max(1.0, reach)
    rh = max(0.0, float(box[3]) - float(box[1]))
    try:
        max_gap = float(CONFIG.get("platform_center_jump_max_gap_px", 40.0) or 0.0)
    except (TypeError, ValueError):
        max_gap = 40.0
    best = None
    for monster in _outer_class_dets(snap, MONSTER):
        try:
            mb = tuple(float(v) for v in monster.screen_xyxy)
        except (TypeError, ValueError):
            continue
        if _attack_blacklist_hit(state, mb):
            continue
        mx, my = _box_center(mb)
        if abs(mx - rx) > reach:
            continue
        dy = my - ry
        if max_gap > 0.0:
            # 只对“跳一下可能够到”的怪补跳：按框边缘算纵向间隙，
            # 另一层/远处的怪间隙很大，跳也够不到，不要触发补跳。
            mh = max(0.0, mb[3] - mb[1])
            gap = max(0.0, abs(dy) - (rh + mh) / 2.0)
            if gap > max_gap:
                continue
        if best is None or abs(dy) < abs(best):
            best = dy
    return best


def _rest_jump_key() -> str:
    return str(CONFIG["jump_key"] or "c")


def _same_monster(box, mb, max_center_px: float = 120.0) -> bool:
    """两个框是否是同一只怪：IoU 足够或中心足够近（无稳定 ID 时的近似跟踪）。

    阈值放宽到 120px：5FPS 下快速移动的怪在两帧间位移可能较大，太紧会误判成
    “换目标”从而反复按方向键；IoU 与中心距离任一命中即认为是同一只。
    """
    if box is None or mb is None:
        return False
    if _box_iou(box, mb) >= 0.25:
        return True
    ax, ay = _box_center(box)
    bx, by = _box_center(mb)
    return math.hypot(ax - bx, ay - by) <= max_center_px


def _find_locked_monster(snap, box, rbox, band_margin=None, state=None, track_id=None):
    """在当前新鲜轨迹里找锁定怪；要求仍在 realme 攻击范围内。

    band_margin=None：按配置启用范围缓冲带（四周内缩 attack_keep_margin_px）；
    band_margin=0：强制用完整 ATTACK_RANGE（用于区分“小框超界”与“真的消失”）。
    攻击执行层与 probe 共用 MOT，短暂漏检不会再被原始空帧误判成目标消失。
    """
    if snap is None or box is None:
        return None
    rng = ATTACK_RANGE
    margin = band_margin
    if margin is None and CONFIG.get("attack_band_enabled", False):
        margin = max(0.0, float(CONFIG.get("attack_keep_margin_px", 30)))
    if margin:
        _fwd = float(ATTACK_RANGE.get("forward", 0) or 0)
        rng = {
            "up": max(0.0, float(ATTACK_RANGE.get("up", 0) or 0) - float(margin)),
            "down": max(0.0, float(ATTACK_RANGE.get("down", 0) or 0) - float(margin)),
            "left": max(0.0, float(ATTACK_RANGE.get("left", _fwd) or 0) - float(margin)),
            "right": max(0.0, float(ATTACK_RANGE.get("right", _fwd) or 0) - float(margin)),
        }
    zone = _expand_box(rbox, rng) if rbox is not None else None
    best, best_d = None, None
    monsters = (_tracked_monsters(snap, state) if state is not None
                else _outer_class_dets(snap, MONSTER))
    for m in monsters:
        try:
            mb = tuple(float(v) for v in m.screen_xyxy)
        except (TypeError, ValueError):
            continue
        same_track = (track_id is not None
                      and getattr(m, "track_id", None) == track_id)
        if not same_track and not _same_monster(box, mb):
            continue
        if zone is not None:
            cx, cy = _box_center(mb)
            if not (zone[0] <= cx <= zone[2] and zone[1] <= cy <= zone[3]):
                continue
        d = _dist(_box_center(mb), _box_center(box))
        if best_d is None or d < best_d:
            best_d, best = d, mb
    return best


def _get_attack_cadence(state):
    """P2-H8: 获取/延迟初始化 AttackCadence 技能后摇门控（attack_cast_lock_ms=0 时关闭）。"""
    lock_ms = float(CONFIG.get("attack_cast_lock_ms", 180.0) or 0.0)
    if lock_ms <= 0.0:
        return None
    cad = state.get("attack_cadence")
    tier = max(0.1, float(CONFIG.get("attack_speed_tier", 1.0) or 1.0))
    delay_s = lock_ms / 1000.0
    if cad is None:
        try:
            from fullmap_combat import AttackCadence
            cad = AttackCadence(attack_delay_sec=delay_s, speed_tier=tier,
                                min_cooldown_s=min(0.10, delay_s))
            state["attack_cadence"] = cad
        except Exception:
            return None
    else:
        cad.attack_delay_sec = delay_s
        cad.speed_tier = tier
    return cad


def _attack_key_hold(state) -> None:
    """按住当前打怪模式对应的攻击键（只 down 一次）。

    群体攻击：范围内 ≥2 只 monster 用群体攻击键；只有 1 只时用普通攻击键。
    按键需要切换时先松开旧键再按新键，避免两个键同时按住。
    """
    if state.get("jc_suppress"):
        return
    # 拟人化：攻击间隙偶尔“歇口气”（默认每 12~35s 抽一次，50% 概率停 0.15~0.45s）
    if CONFIG["human_enabled"] and CONFIG.get("human_attack_break_enabled", True):
        _bnow = time.monotonic()
        if _bnow < float(state.get("atk_break_until") or 0.0):
            _z_release(state, "拟人化：攻击间隙休息")
            return
        _bnxt = state.get("atk_break_at")
        if _bnxt is None:
            state["atk_break_at"] = _bnow + _rand_s(
                CONFIG.get("human_attack_break_interval_s", (12.0, 35.0)), 20.0)
        elif _bnow >= float(_bnxt):
            if random.random() < float(CONFIG.get("human_attack_break_prob", 0.5)):
                _bd = _rand_s(CONFIG.get("human_attack_break_s", (0.15, 0.45)), 0.30)
                state["atk_break_until"] = _bnow + _bd
                state["atk_break_at"] = _bnow + _bd + _rand_s(
                    CONFIG.get("human_attack_break_interval_s", (12.0, 35.0)), 20.0)
                _z_release(state, f"拟人化：攻击休息 {_bd:.2f}s")
                return
            state["atk_break_at"] = _bnow + _rand_s(
                CONFIG.get("human_attack_break_interval_s", (12.0, 35.0)), 20.0)
    _lock_attack_facing(state)
    state["last_attack_at"] = time.monotonic()
    if state.get("attack_stall_alerted"):
        state["attack_stall_alerted"] = False
        log("[看门狗] 攻击已恢复")
    key = _attack_key_for_state(state)
    held = state.get("atk_key_held") if state.get("z_held") else None
    if state.get("z_held") and held == key:
        # 继续按住：取消之前排队的延迟松手（目标又回来了就接着打）
        state.pop("z_release_due", None)
        state.pop("z_release_reason", None)
        return
    if state.get("z_held") and held:
        try:
            kb.up(held)
            _diag(f"切换攻击键：松开 {held.upper()}")
        except Exception as exc:
            log(f"松开 {held.upper()} 失败（忽略）：{exc}")
        state["z_held"] = False
        state["atk_key_held"] = None
        # 换键手部空隙：不是同一帧抬旧键按新键
        if CONFIG["human_enabled"] and CONFIG.get("human_lognorm_enabled", True):
            gap = _rand_lognorm_s(0.045, 0.45, 0.020, 0.090)
            _diag(f"[拟人化] 换攻击键枢轴 {gap*1000:.0f}ms")
            sleep(gap)
    state.pop("z_release_due", None)
    state.pop("z_release_reason", None)
    try:
        kb.down(key)
        state["z_held"] = True
        state["atk_key_held"] = key
        # P2-H8: 记录技能施放硬直起点，硬直窗口内暂缓一次性转向 tap
        _cad = _get_attack_cadence(state)
        if _cad is not None:
            _cad.mark(time.monotonic())
        extra = (f"（群体攻击，范围内 {int(state.get('attack_hit_count', 0) or 0)} 只）"
                 if key != ATTACK_KEY else "")
        _diag(f"已锁定 {MONSTER}，按住 {key.upper()} 持续攻击{extra}")
    except Exception as exc:
        state["z_held"] = False
        state["atk_key_held"] = None
        log(f"按住 {key.upper()} 失败（忽略）：{exc}")


def _predict_attack_point(lock, mb, seq, now):
    """锁定目标的速度预测：hist 只在新的 snap.seq 追加，用首尾估速。

    返回 (px, py, vx, vy)；关闭预测或历史不足时返回当前中心、速度 0。
    """
    cx, cy = _box_center(mb)
    if not CONFIG.get("attack_predict_enabled", True):
        lock["hist"] = []
        return cx, cy, 0.0, 0.0
    frames = max(1, int(CONFIG.get("attack_predict_frames", 3)))
    hist = lock.get("hist")
    if not isinstance(hist, list):
        hist = []
        lock["hist"] = hist
    if not hist or hist[-1][0] != seq:
        hist.append((seq, now, cx, cy))
        while len(hist) > frames:
            hist.pop(0)
    vx = vy = 0.0
    if len(hist) >= 2:
        t0, x0, y0 = hist[0][1], hist[0][2], hist[0][3]
        t1, x1, y1 = hist[-1][1], hist[-1][2], hist[-1][3]
        dt = t1 - t0
        if dt > 0:
            vx = max(-600.0, min(600.0, (x1 - x0) / dt))
            vy = max(-600.0, min(600.0, (y1 - y0) / dt))
    # 提前量每次锁定只抽一次：不是永远精确的 0.12s，也不是永远完美预判
    if "lead_s" not in lock:
        raw = CONFIG.get("attack_predict_lead_s", (0.06, 0.16))
        if isinstance(raw, (tuple, list)):
            lock["lead_s"] = 0.0 if random.random() < 0.15 else _rand_s(raw, 0.10)
        else:
            lock["lead_s"] = max(0.0, float(raw))
    lead = max(0.0, min(0.30, float(lock.get("lead_s") or 0.0)))
    return cx + vx * lead, cy + vy * lead, vx, vy


def _attack_skirmish_retreat(state, mbox, rbox) -> bool:
    """02 §6.2 远程贴脸拉扯；默认关闭，P8 会再给后退方向叠加悬崖护栏。"""
    if not CONFIG.get("attack_skirmish_enabled", False) or mbox is None or rbox is None:
        return False
    mx, my = _box_center(mbox)
    rx, ry = _box_center(rbox)
    if _dist((mx, my), (rx, ry)) >= float(CONFIG.get("attack_skirmish_distance_px", 60.0)):
        return False
    monster_side = "left" if mx < rx else "right"
    retreat = "right" if monster_side == "left" else "left"
    state["attack_retreat"] = True
    _z_release(state, "远程游击盒：目标贴脸，后退一步再攻击")
    _tap_dir_once(state, retreat)
    return True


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
                            sleep(_human_hold_s(0.028, sigma=0.35, min_s=0.015, max_s=0.060))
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
    _jump_down = False
    _dir_pressed = False
    try:
        # 先按住方向键走一小段，再在方向键保持按下的状态下按跳；
        # 跳起后方向键继续按住，落地后再松，避免半空松键跳不上平台。
        _press_dir(state, dir_key, "向上补跳")
        _dir_pressed = True
        sleep(_rand_ms(CONFIG.get("upjump_dir_hold_ms", (80, 160))))
        kb.down(jump_key)
        _jump_down = True
        sleep(_rand_ms(CONFIG["platform_jump_hold_ms"]))
        kb.up(jump_key)
        _jump_down = False
        sleep(_rand_ms(CONFIG.get("upjump_dir_keep_ms", (220, 380))))
        _release_dir(state, "向上补跳收尾")
        _dir_pressed = False
    except Exception:
        return False
    finally:
        if _jump_down:
            try:
                kb.up(jump_key)
            except Exception:
                pass
        if _dir_pressed:
            try:
                _release_dir(state, "向上补跳异常收尾")
            except Exception:
                pass
    state["upjump_tries"] = tries + 1
    state["upjump_last_at"] = time.monotonic()
    state["upjump_cooldown_until"] = (time.monotonic()
                                      + _rand_s(CONFIG.get("upjump_cooldown_s", 2.0), 2.0))
    log(f"[挂机] 目标在上方且黄点 X {now - last_at:.1f}s 未移动，"
        f"朝{dir_key}+跳跃接近（第 {tries + 1}/{max_tries} 次，"
        f"dx={dx:+.0f} dy={dy:+.0f}px）")
    return True


def _patrol_skip_hit(state, box) -> bool:
    """补跳放弃黑名单：中心/框接近就跳过该目标。"""
    for bl_box, _until in state.get("patrol_skip") or []:
        if _patrol_boxes_match(bl_box, box):
            return True
    return False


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
    meta["realme_box"] = tuple(float(v) for v in box)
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
        if GROUP_ATTACK_ENABLED:
            radius = max(1.0, float(_effective_attack_reach_px()))
        else:
            _fwd_r = float(ATTACK_RANGE.get("forward", 240) or 240)
            radius = max(1.0, min(float(ATTACK_RANGE.get("left", _fwd_r) or _fwd_r),
                                  float(ATTACK_RANGE.get("right", _fwd_r) or _fwd_r)))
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
    _screen_tol = max(0.0, float(
        CONFIG.get("combat_screen_arrive_tol_px", 18.0)))
    needs_move = (
        abs(plan.x - rx) > _screen_tol
        and (plan.current_coverage == 0 or plan.coverage > plan.current_coverage)
    )
    meta["target"] = target
    meta["dist"] = dist
    meta["combat_group"] = {"coverage": plan.coverage,
                            "current": plan.current_coverage,
                            "needs_move": needs_move,
                            "interval": plan.interval}
    state["patrol_group_move"] = needs_move
    state["patrol_combat_plan"] = dict(meta["combat_group"], target=target)
    return (dx, dy, dist)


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


def _match_monster_platform(graph, wx: float, wy_foot: float, y_tol: float = 65.0):
    """按重力方向把怪物脚底归属到承重平台：平台须在脚底下方或齐平（允许 ≤18px 框底误差）。

    解决多层近距平台（如 P12 在 P16 上方 67px）上，下层怪起跳 35px 时对称 node_at
    误把怪吸到头顶平台的问题。
    """
    best, best_score = None, None
    for nd in graph.nodes.values():
        if not nd.contains_x(wx, pad=6.0):
            continue
        sy = float(nd.surface_y_at(wx))
        dy = sy - float(wy_foot)  # >=0 平台在怪脚下方（站立/起跳），<0 平台在怪脚上方
        if dy < -18.0 or dy > float(y_tol):
            continue
        score = dy if dy >= 0.0 else (-dy * 2.5)
        if best_score is None or score < best_score:
            best, best_score = nd, score
    return best


def _map_viewport_monsters_to_world(state, snap, mm, graph, loc,
                                    rx: float, ry: float, rbox,
                                    cur_x: float, wy0: float,
                                    scale: float, now: float):
    """把本帧全部 YOLO 追踪怪换算到世界坐标（脚底对齐当前平台面），供画布与 FSM 使用。

    - 遍历全部 `_tracked_monsters(snap, state)`，不受 `_patrol_target` 的纵向 120px/寻怪矩形裁剪，
      使上下层平台（如 P7/P22）上的实时怪都能准确显示在拓扑图上并实时加权 FSM 宏层收益；
    - 纵向改用「脚底差 (mb[3] - rbox[3])」而非「框中心差 (my - ry)」，消除角色与小怪框高差偏移；
    - 角色站在已知平台且非绳上时，脚底世界 Y 直接锚定 `cur_node.surface_y_at(cur_x)`，
      避免小地图黄点身体中心与固定 +45px 偏移差导致红点下垂到平台线下方。
    """
    pid = loc.get("platform_id") if isinstance(loc, dict) else None
    cur_node = (graph.nodes.get(int(pid))
                if (pid is not None and graph is not None) else None)
    on_rope = bool(loc.get("on_rope")) if isinstance(loc, dict) else False
    if cur_node is not None and not on_rope:
        cur_foot_y = float(cur_node.surface_y_at(float(cur_x)))
    else:
        cur_foot_y = float(wy0) + 40.0
    r_foot_y = None
    if rbox is not None:
        try:
            if len(rbox) >= 4:
                r_foot_y = float(rbox[3])
        except (TypeError, ValueError):
            r_foot_y = None

    all_world_mobs = []          # [[wx, draw_y, pid]] 供画布实时红点叠加
    live_mobs_by_pid = {}        # {pid: count} 供宏观 FSM 动态收益比加权
    mapped_items = []
    for monster in _tracked_monsters(snap, state):
        try:
            mb = tuple(float(v) for v in monster.screen_xyxy)
            sc = getattr(monster, "screen_center", None)
            if sc is not None and len(sc) >= 2:
                mx, my = float(sc[0]), float(sc[1])
            else:
                mx, my = (mb[0] + mb[2]) * 0.5, (mb[1] + mb[3]) * 0.5
        except (TypeError, ValueError, AttributeError):
            continue
        wx = float(cur_x) + (mx - float(rx)) * float(scale)
        if r_foot_y is not None:
            wy_foot = cur_foot_y + (float(mb[3]) - r_foot_y) * float(scale)
        else:
            wy_foot = cur_foot_y + (my - float(ry)) * float(scale)
        wy_center = float(wy0) + (my - float(ry)) * float(scale)
        nd = _match_monster_platform(graph, wx, wy_foot, y_tol=65.0)
        nd_id = int(nd.id) if nd is not None else None
        if nd is not None and abs(wy_foot - float(nd.surface_y_at(wx))) <= 28.0:
            draw_y = float(nd.surface_y_at(wx))
        else:
            draw_y = wy_foot
        all_world_mobs.append([round(wx, 1), round(draw_y, 1), nd_id])
        if nd_id is not None:
            live_mobs_by_pid[nd_id] = live_mobs_by_pid.get(nd_id, 0) + 1
        same_plat = False
        if pid is None:
            same_plat = True
        elif nd_id is not None and nd_id == int(pid):
            same_plat = True
        elif (cur_node is not None
              and cur_node.contains_x(wx, pad=36.0)
              and -18.0 <= (float(cur_node.surface_y_at(wx)) - wy_foot) <= 48.0):
            # 同台怪在边界微偏或起跳时保持同台归属，避免半空被 combat_probe_filter 误踢出
            same_plat = True
        mapped_items.append({
            "x": wx,
            "y": wy_center,
            "y_foot": wy_foot,
            "nd_id": nd_id,
            "same_plat": same_plat,
            "track_id": getattr(monster, "track_id", None),
            "box": mb,
            "screen_center": (mx, my),
        })

    state["combat_all_world_mobs"] = all_world_mobs
    state["combat_live_mobs_by_pid"] = live_mobs_by_pid
    state["combat_live_mobs_at"] = float(now)
    _fsm_live = state.get("fullmap_fsm")
    if _fsm_live is not None and hasattr(_fsm_live, "note_live_mobs"):
        try:
            _fsm_live.note_live_mobs(live_mobs_by_pid, now=float(now))
        except Exception:
            pass
    return all_world_mobs, live_mobs_by_pid, mapped_items


def _refresh_live_mobs_only(state, snap, mm, now) -> None:
    """在绳上或关闭战斗接管时，仍轻量把视野内全部 YOLO 怪映射到拓扑画布与 FSM。"""
    if snap is None or mm is None:
        return
    loc = getattr(mm, "locator", None) or {}
    wp = loc.get("world_pos")
    graph = _fullmap_get_graph(loc)
    if not wp or graph is None:
        return
    try:
        thr = float(CONFIG.get("realme_attack_min_conf", 0.30))
        truth = _outer_class_dets(snap, REALME, thr)
        truth = _realme_prior_filter(state, snap, truth, mm)
        _src, rbox, _why, _used = _realme_resolve(state, snap, truth, thr, mm, False)
        if rbox is None:
            return
        rx, ry = _box_center(rbox)
        scale = float(state.get("combat_scale_used")
                      or CONFIG.get("combat_screen_to_world", 1.0))
        if not math.isfinite(scale) or scale <= 0:
            scale = 1.0
        wx0, wy0 = float(wp[0]), float(wp[1])
        _cur_x = wx0
        try:
            _mc = _fullmap_get_motion(mm, state)
            _fx = _mc._fine_x((wx0, wy0)) if _mc is not None else None
            if (_fx is not None and math.isfinite(float(_fx))
                    and abs(float(_fx) - wx0) <= 24.0):
                _cur_x = float(_fx)
        except Exception:
            _cur_x = wx0
        _map_viewport_monsters_to_world(
            state, snap, mm, graph, loc, rx, ry, rbox, _cur_x, wy0, scale, now)
    except Exception:
        pass


def _effective_attack_reach_px() -> float:
    """读取当前生效的真实水平攻击前向距离（屏幕像素）。"""
    if GROUP_ATTACK_ENABLED:
        return max(10.0, float(GROUP_ATTACK_RANGE or 240.0))
    fwd = float(ATTACK_RANGE.get("forward", 0.0) or 0.0)
    if fwd > 0.0:
        return fwd
    lr = max(float(ATTACK_RANGE.get("left", 0.0) or 0.0),
             float(ATTACK_RANGE.get("right", 0.0) or 0.0))
    return lr if lr > 0.0 else 240.0


def _fullmap_combat_decide(state, snap, mm, settings, now):
    """把主视口检测换到世界系并运行 P8；本函数只决策，不直接按键。"""
    state["combat_probe_filter"] = None
    state["combat_probe_filter_key"] = None
    state["combat_world_monsters"] = []      # 本帧同平台怪（世界坐标），供 attack→engage 靠近用
    state["combat_world_monsters_pid"] = None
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
    rbox = meta.get("realme_box")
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
        state["combat_cur_x"] = _cur_x
        rx, ry = float(realme[0]), float(realme[1])
        pid = loc.get("platform_id")
        _all_mobs, _live_by_pid, mapped_items = _map_viewport_monsters_to_world(
            state, snap, mm, graph, loc, rx, ry, rbox, _cur_x, wy0, scale, now)
        world_monsters = []
        probe_candidates = []
        for item in mapped_items:
            if not item["same_plat"]:
                continue
            mb = item["box"]
            probe_candidates.append(item)
            if _attack_blacklist_hit(state, mb) or _patrol_skip_hit(state, mb):
                continue
            world_monsters.append({
                "x": item["x"], "y": item["y"], "y_foot": item["y_foot"],
                "track_id": item["track_id"], "box": mb,
                "screen_center": item["screen_center"],
            })
        state["combat_world_monsters"] = world_monsters
        state["combat_world_monsters_pid"] = int(pid) if pid is not None else None
        fence_raw = settings.get("combat_fence")
        fence_configured = isinstance(fence_raw, dict) and bool(fence_raw)
        fence = WorldRect.from_dict(settings.get("combat_fence_world"))
        if fence_configured or pid is not None:
            allowed = set()
            for monster in probe_candidates:
                if fence_configured and (fence is None or not fence.contains(monster["x"], monster["y"])):
                    continue
                if monster.get("track_id") is not None:
                    allowed.add(("track", int(monster["track_id"])))
                if monster.get("box") is not None:
                    allowed.add(("box", tuple(round(float(v), 1)
                                             for v in monster["box"])))
            state["combat_probe_filter"] = lambda det: _combat_monster_key(det) in allowed
            state["combat_probe_filter_key"] = (
                "fence" if fence_configured else "same_plat",
                getattr(snap, "seq", None), getattr(mm, "seq", None), pid, len(allowed))
            if fence_configured:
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
        # 动态同步真实攻击范围到 CombatBrain（留 10% 余量防 scale 误差，不再硬夹 ≥80px）
        _eff_px = _effective_attack_reach_px()
        _eff_world_r = (
            min(600.0, max(24.0, _eff_px * float(scale) * 0.90))
            if (scale and float(scale) > 0)
            else float(CONFIG.get("combat_skill_radius_world_px", 240.0))
        )
        state["combat_eff_world_r"] = _eff_world_r
        brain = state.get("combat_brain")
        if brain is None:
            brain = CombatBrain(
                radius=_eff_world_r,
                edge_margin=float(CONFIG.get("combat_edge_margin_world_px", 25.0)),
                center_bias=float(CONFIG.get("combat_center_bias", 0.35)),
                arrive_tol=float(CONFIG.get("combat_arrive_tol_world_px", 18.0)),
                clear_confirm_s=float(CONFIG.get("combat_clear_confirm_s", 0.25)),
                camp_delay_s=float(CONFIG.get("combat_camp_delay_s", 1.0)),
                early_return_step=float(CONFIG.get("combat_early_return_step_world_px", 120.0)),
                heat_half_life_s=float(CONFIG.get("combat_heat_half_life_s", 45.0)))
            state["combat_brain"] = brain
        else:
            brain.radius = _eff_world_r
            for _hm in brain.heatmaps.values():
                _hm.radius = _eff_world_r
        node = graph.nodes.get(int(pid)) if pid is not None else None
        bounds = (node.x_min, node.x_max) if node is not None else None
        # 视野盲区判据：同平台怪为空只说明「当前视野内本台无怪」，不等于「整台清场」——
        # 仅当整段平台 x 都落入识别区视野内（留 combat_visible_margin_px 余量）才允许 visible_clear=True。
        _visible_clear = not bool(world_monsters)
        if (_visible_clear and node is not None and wp is not None
                and bool(CONFIG.get("combat_visible_check_enabled", True))):
            try:
                _reg = getattr(snap, "region", None)
                if (_reg is not None and len(_reg) >= 4
                        and scale > 0 and math.isfinite(rx)):
                    _vm = float(CONFIG.get("combat_visible_margin_px", 20.0) or 0.0)
                    _vx0 = float(_reg[0]) + _vm
                    _vx1 = float(_reg[0]) + float(_reg[2]) - _vm
                    _slo = rx + (float(node.x_min) - _cur_x) / scale
                    _shi = rx + (float(node.x_max) - _cur_x) / scale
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
        # 单体/非聚怪模式（group_enemy_enabled=False）：
        # 直接按「最近同台怪 + 适度攻击站距（不贴脸撞怪）」靠近开打，
        # 不为了远处两只怪跳过眼前近怪，也不站在怪正中心吃碰撞伤害。
        if (not CONFIG.get("group_enemy_enabled", False)
                and decision.layer == "combat"
                and decision.action in ("engage", "attack")
                and decision.reason != "cliff_or_fence_pullback"
                and world_monsters
                and bounds is not None):
            from fullmap_combat import legal_x_bounds
            _lbounds = legal_x_bounds(
                bounds, fence, float(CONFIG.get("combat_edge_margin_world_px", 25.0)))
            _elig_m = [
                m for m in world_monsters
                if (not fence_configured) or (fence is not None and fence.contains(m["x"], m["y"]))
            ]
            if _elig_m and _lbounds is not None:
                _fac = _known_facing(state)
                def _single_cost(m):
                    dx = float(m["x"]) - _cur_x
                    turn_pen = 20.0 if (_fac == "left" and dx > 12.0) or (_fac == "right" and dx < -12.0) else 0.0
                    return abs(dx) + turn_pen
                _nearest = min(_elig_m, key=_single_cost)
                _mx_n = float(_nearest["x"])
                _dx_n = _mx_n - _cur_x
                _standoff = min(max(18.0, _eff_world_r * 0.60), max(18.0, _eff_world_r - 10.0))
                if abs(_dx_n) > _eff_world_r:
                    _tgt_n = (_mx_n - _standoff) if _dx_n > 0.0 else (_mx_n + _standoff)
                    _tgt_n = min(max(_tgt_n, _lbounds[0]), _lbounds[1])
                    decision = CombatDecision(
                        "engage", _tgt_n, "single_nearest_approach", "combat",
                        1, 0, ())
                else:
                    decision = CombatDecision(
                        "attack", _cur_x, "single_in_range", "combat",
                        1, 1, ())
    except Exception as exc:
        _log_once_platform("combat_world_err", f"P8 世界战斗决策不可用：{type(exc).__name__}: {exc}")
        return None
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

            _tp_ignore_probe = bool(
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
                return True
        except Exception as exc:
            _log_once_platform("combat_tp_err", f"P8 瞬移预演不可用：{type(exc).__name__}: {exc}")
    _fsm_cm = state.get("fullmap_fsm") if isinstance(state, dict) else None
    if (_fsm_cm is not None and hasattr(_fsm_cm, "is_executing_async")
            and _fsm_cm.is_executing_async()):
        return False
    if hasattr(mc, "clear_cancel"):
        mc.clear_cancel()
    old_checker = mc.priority_interrupt_checker
    # 单体追怪或仅覆盖 1 只怪时：一旦怪物进入真实攻击盒立即停步开打，不再继续往前走撞怪；
    # 只有开启群攻聚怪且确实在奔向多怪覆盖点（coverage > 1）时才屏蔽中途早停。
    _allow_hit_interrupt = (
        decision.action == "engage"
        and getattr(decision, "reason", "") != "cliff_or_fence_pullback"
        and not (bool(CONFIG.get("group_enemy_enabled", False))
                 and int(getattr(decision, "coverage", 0) or 0) > 1)
    )
    _fence_raw_cm = settings.get("combat_fence") if isinstance(settings, dict) else None
    _fence_on_cm = isinstance(_fence_raw_cm, dict) and bool(_fence_raw_cm)
    _hit_interrupted = [False]

    _scale_cm = max(1e-6, float(state.get("combat_scale_used")
                                or CONFIG.get("combat_screen_to_world", 1.0)))

    _svc_last = [0.0]

    def _combat_walk_interrupt():
        _api_cm = globals().get("api")
        if _api_cm is not None and callable(getattr(_api_cm, "is_paused", None)):
            try:
                if _api_cm.is_paused():
                    return True
            except Exception:
                pass
        _now_cm = time.monotonic()
        if _now_cm - _svc_last[0] >= 0.05:
            _svc_last[0] = _now_cm
            try:
                _tk_cm = state.get("_timed_keys")
                if _tk_cm is not None:
                    _tk_cm.release_due(state)
            except Exception:
                pass
            try:
                _um_jc_fn = globals().get("_um_jc_tick")
                if callable(_um_jc_fn):
                    _um_jc_fn(state, _now_cm)
            except Exception:
                pass
            try:
                _pot_fn = globals().get("_potion_tick")
                if callable(_pot_fn):
                    _pot_fn(state, _now_cm)
            except Exception:
                pass
        if state.get("jc_suppress") or state.get("combat_external_hold"):
            return True
        if not _allow_hit_interrupt:
            return False
        try:
            _s_live = _snapshot()
            _m_live = _minimap_snapshot()
            if _s_live is None:
                return False
            if _fence_on_cm:
                _flt = state.get("combat_probe_filter")
                _fk = state.get("combat_probe_filter_key")
            else:
                _rthr_cm = float(CONFIG.get("realme_attack_min_conf", 0.30))
                _rtruth_cm = _outer_class_dets(_s_live, REALME, _rthr_cm)
                _rtruth_cm = _realme_prior_filter(state, _s_live, _rtruth_cm, _m_live)
                _, _rbox_cm, _, _ = _realme_resolve(
                    state, _s_live, _rtruth_cm, _rthr_cm, _m_live, False)
                if _rbox_cm is not None and len(_rbox_cm) >= 4:
                    _rfy = float(_rbox_cm[3])
                    def _same_foot_flt(det):
                        try:
                            return abs(float(det.screen_xyxy[3]) - _rfy) * _scale_cm <= 52.0
                        except (TypeError, ValueError, AttributeError, IndexError):
                            return False
                    _flt = _same_foot_flt
                    _fk = ("engage_live_foot", getattr(_s_live, "seq", None))
                else:
                    _flt = None
                    _fk = ("engage_live", getattr(_s_live, "seq", None))
            if _attack_probe(_s_live, state, _m_live, False,
                             monster_filter=_flt, filter_key=_fk)[0]:
                _hit_interrupted[0] = True
                return True
        except Exception:
            return False
        return False

    mc.priority_interrupt_checker = _combat_walk_interrupt
    _dist_walk = abs(_eff_target - current_x)
    # 距离 > 40px 用正常连续步速（避免 <=0.5 占空比小碎步追不上跳动的怪），近距微调才降速对齐
    _walk_speed_scale = 1.0 if _dist_walk > 40.0 else 0.5
    try:
        ok = mc.walk_to_x(
            _eff_target, tolerance=tolerance,
            timeout_sec=float(CONFIG.get("combat_walk_timeout_s", 3.5)),
            platform_bounds=(node.x_min, node.x_max),
            safe_margin=edge_margin,
            speed_scale=_walk_speed_scale, arrive_jitter_px=3.0)
        state["combat_last_walk_ok"] = bool(ok)
    finally:
        mc.priority_interrupt_checker = old_checker
        _hard_release_move_keys(state, "P8 战斗走位收尾")
    _diag(f"[P8] {decision.action} target={_eff_target:.1f} "
          f"coverage={decision.current_coverage}/{decision.coverage} {decision.reason}")
    if _hit_interrupted[0]:
        # 怪已进真实攻击盒触发早停：不进 2s 走位冷却，立即把控制权交给下一帧 _attack_cycle 开打
        return True
    _end_pos = mc._pos() if hasattr(mc, "_pos") else None
    _moved_px = abs(float(_end_pos[0]) - current_x) if _end_pos is not None else 0.0
    if not ok or _moved_px < 4.0:
        state["combat_motion_cooldown_until"] = time.monotonic() + 2.0
        return False
    return True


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
    _fsm_jt = state.get("fullmap_fsm") if isinstance(state, dict) else None
    if (_fsm_jt is not None and hasattr(_fsm_jt, "is_executing_async")
            and _fsm_jt.is_executing_async()):
        if hasattr(_fsm_jt, "cancel_async"):
            _fsm_jt.cancel_async(timeout_s=0.3)
        if _fsm_jt.is_executing_async():
            return
    if hasattr(mc, "clear_cancel"):
        mc.clear_cancel()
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
    _fsm_jp = state.get("fullmap_fsm") if isinstance(state, dict) else None
    if (_fsm_jp is not None and hasattr(_fsm_jp, "is_executing_async")
            and _fsm_jp.is_executing_async()):
        if hasattr(_fsm_jp, "cancel_async"):
            _fsm_jp.cancel_async(timeout_s=0.3)
        if _fsm_jp.is_executing_async():
            return
    if hasattr(mc, "clear_cancel"):
        mc.clear_cancel()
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
    hold_s = _rand_ms((60, 120))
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
