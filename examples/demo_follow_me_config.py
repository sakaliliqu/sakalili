# -*- coding: utf-8 -*-
"""demo_follow_me 語意模組：設定載入、參數解析、狀態管理與日誌輔助。"""


def _realme_star_make_tpl(w=15, h=11):
    """生成合成五角星二值模板（與實測星形約 15x11 一致）。"""
    if not _IMAGING_OK:
        return None
    S = 8
    canvas = np.zeros((h * S, w * S), np.uint8)
    cx, cy = w * S / 2.0, h * S / 2.0
    rad_out = min(w, h) * S * 0.5
    rad_in = rad_out * 0.45
    pts = []
    for i in range(10):
        ang = -np.pi / 2 + i * np.pi / 5
        rad = rad_out if i % 2 == 0 else rad_in
        pts.append((cx + rad * np.cos(ang), cy + rad * np.sin(ang)))
    cv2.fillPoly(canvas, [np.array(pts, np.int32)], 255)
    return cv2.resize(canvas, (w, h), interpolation=cv2.INTER_AREA)


def _apply_external_key_config():
    """读取宿主界面写入的 key_config.json，覆盖 CONFIG 里的按键 / 攻击范围。

    宿主把「攻击键、realme 类别、四向攻击范围、4 个定时槽位」写到程序目录
    （打包后是 exe 同目录，源码运行是 outputs/）。这里按
    环境变量 → 脚本同目录 → 脚本上一层 → exe 同目录 → _MEIPASS 的顺序找。
    文件缺失或损坏时保持内置默认值，不报错。
    """
    paths = []
    env = os.environ.get("YSD_KEY_CONFIG")
    if env:
        paths.append(env)
    here = os.path.dirname(os.path.abspath(__file__))
    paths.append(os.path.join(here, "key_config.json"))
    paths.append(os.path.join(os.path.dirname(here), "key_config.json"))
    if getattr(sys, "frozen", False):
        paths.append(os.path.join(os.path.dirname(sys.executable), "key_config.json"))
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        paths.append(os.path.join(meipass, "key_config.json"))

    data = None
    used = None
    for path in paths:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            used = path
            break
        except (OSError, ValueError):
            continue
    if not isinstance(data, dict):
        return None

    # 全图巡路：阶段3 开关 / 地图 id / VERIFY 参数（key_config 可覆盖）
    if "fullmap_autopilot" in data:
        CONFIG["fullmap_autopilot"] = bool(data.get("fullmap_autopilot"))
    if "fullmap_map_id" in data:
        CONFIG["fullmap_map_id"] = str(data.get("fullmap_map_id") or "").strip()
    if "fullmap_jump_test" in data:
        CONFIG["fullmap_jump_test"] = bool(data.get("fullmap_jump_test"))
    if "fullmap_jump_param_test" in data:
        CONFIG["fullmap_jump_param_test"] = bool(data.get("fullmap_jump_param_test"))
    for _name in ("fullmap_verify_window", "fullmap_verify_y_tol"):
        if _name in data:
            try:
                CONFIG[_name] = float(data.get(_name))
            except (TypeError, ValueError):
                pass
    # 驻留点拟人化（A+B）：key_config.json 可覆盖，非法值忽略保持默认。
    _dwell_mode = str(data.get("fullmap_dwell_point_mode") or "").strip().lower()
    if _dwell_mode in ("center", "arrival_bias"):
        CONFIG["fullmap_dwell_point_mode"] = _dwell_mode
    for _name in ("fullmap_dwell_bias_forward_px", "fullmap_dwell_lookahead_gap_px"):
        _val = data.get(_name)
        if isinstance(_val, (list, tuple)) and len(_val) >= 2:
            try:
                CONFIG[_name] = (float(_val[0]), float(_val[1]))
            except (TypeError, ValueError):
                pass
    for _name in ("fullmap_dwell_danger_radius_px", "fullmap_dwell_repeat_shift_px"):
        if _name in data:
            try:
                CONFIG[_name] = float(data.get(_name))
            except (TypeError, ValueError):
                pass
    if "fullmap_dwell_stay_prob" in data:
        try:
            CONFIG["fullmap_dwell_stay_prob"] = min(
                1.0, max(0.0, float(data.get("fullmap_dwell_stay_prob"))))
        except (TypeError, ValueError):
            pass
    if "fullmap_roam_prob" in data:
        try:
            CONFIG["fullmap_roam_prob"] = min(
                1.0, max(0.0, float(data.get("fullmap_roam_prob"))))
        except (TypeError, ValueError):
            pass
    if "ui_verbose_log" in data:
        _v = data.get("ui_verbose_log")
        if isinstance(_v, str):
            _v = _v.strip().lower() in ("1", "true", "yes", "on")
        _v = bool(_v)
        CONFIG["fullmap_verbose_log"] = _v
        CONFIG["log_verbose"] = _v
    if "fullmap_verbose_log" in data:
        _v = data.get("fullmap_verbose_log")
        if isinstance(_v, str):
            _v = _v.strip().lower() in ("1", "true", "yes", "on")
        CONFIG["fullmap_verbose_log"] = bool(_v)
    if "fullmap_calib_record" in data:
        _v = data.get("fullmap_calib_record")
        if isinstance(_v, str):
            _v = _v.strip().lower() in ("1", "true", "yes", "on")
        CONFIG["fullmap_calib_record"] = bool(_v)
    # 2026-12-20：战斗接管结束后的观察停顿已按用户要求彻底去掉（CONFIG 恒为 (0,0)）。
    # 不再从 key_config.json 读 fullmap_interrupt_observe_s：主程序未重启时内存旧值
    # (0.25,0.7) 会被重新写回文件，脚本一启动又被覆盖回「观察 0.35~1.2s」。
    # （要恢复观察停顿时改上面 CONFIG 默认值即可。）

    key = str(data.get("attack_key") or "").strip()
    if key:
        CONFIG["attack_key"] = key.lower()
    # 群攻开关：新字段 group_attack_enabled；旧字段 attack_mode=group 自动迁移
    grp_en = data.get("group_attack_enabled", None)
    if grp_en is None:
        old_mode = str(data.get("attack_mode") or "").strip().lower()
        grp_en = old_mode == "group"
    if isinstance(grp_en, str):
        grp_en = grp_en.strip().lower() in ("1", "true", "yes", "on")
    CONFIG["group_attack_enabled"] = bool(grp_en)
    group_key = str(data.get("group_attack_key") or "").strip()
    if group_key:
        CONFIG["group_attack_key"] = group_key.lower()
    try:
        CONFIG["group_attack_range"] = max(
            0, min(3000, int(data.get("group_attack_range",
                                      CONFIG["group_attack_range"]))))
    except (TypeError, ValueError):
        pass
    grp_dir = str(data.get("group_attack_direction") or "").strip().lower()
    if grp_dir in ("forward", "both"):
        CONFIG["group_attack_direction"] = grp_dir
    group_enemy_on = data.get("group_enemy_enabled", CONFIG["group_enemy_enabled"])
    if isinstance(group_enemy_on, str):
        group_enemy_on = group_enemy_on.strip().lower() in ("1", "true", "yes", "on")
    CONFIG["group_enemy_enabled"] = bool(group_enemy_on)
    # realme 后缀朝向映射（宿主「类别朝向」）：l/m/r → left/right/middle/none。
    # 之前只写进 key_config.json、脚本没读，导致界面把「中间」配在 realme_m 时
    # 脚本仍按 realme_r=中间 解析，爬绳到顶判定依赖的 saw_mid 起不来。
    for suffix in ("l", "m", "r"):
        facing = str(data.get("realme_facing_" + suffix) or "").strip().lower()
        if facing in ("left", "right", "middle", "none"):
            CONFIG["realme_facing_" + suffix] = facing
    for field in ("jump_key", "teleport_key", "loot_key", "heal_key", "mana_key"):
        val = str(data.get(field) or "").strip()
        if val:
            CONFIG[field] = val.lower()
    loot_on = data.get("loot_enabled", CONFIG.get("loot_enabled", False))
    if isinstance(loot_on, str):
        loot_on = loot_on.strip().lower() in ("1", "true", "yes", "on")
    CONFIG["loot_enabled"] = bool(loot_on)
    # 自动吃药：总开关；不勾选时脚本不按任何药键
    potion_on = data.get("potion_enabled", CONFIG["potion_enabled"])
    if isinstance(potion_on, str):
        potion_on = potion_on.strip().lower() in ("1", "true", "yes", "on")
    CONFIG["potion_enabled"] = bool(potion_on)
    # 自动吃药：血量/蓝量阈值百分比（0=关闭），非法值保持默认
    for field in ("hp_potion_pct", "mp_potion_pct"):
        try:
            CONFIG[field] = max(0, min(100, int(float(data.get(field, CONFIG[field])))))
        except (TypeError, ValueError):
            pass
    for field, lo, hi in (("potion_cooldown_s", 0.3, 60.0),
                          ("potion_state_max_age_s", 0.5, 30.0)):
        try:
            CONFIG[field] = max(lo, min(hi, float(data.get(field, CONFIG[field]))))
        except (TypeError, ValueError):
            pass
    # 旧版本默认值 space/t（两个都未改过）→ 迁移到新默认 c/g
    if CONFIG["jump_key"] == "space" and CONFIG["teleport_key"] == "t":
        CONFIG["jump_key"] = "c"
        CONFIG["teleport_key"] = "g"
    mode = str(data.get("grind_mode") or "").strip().lower()
    if mode in ("platform", "patrol", "platform_patrol", "dual_layer", "multi_layer"):
        CONFIG["grind_mode"] = mode
    try:
        CONFIG["tolerance_px"] = max(0, min(5000, int(data.get("tolerance_px",
                                                             CONFIG["tolerance_px"]))))
    except (TypeError, ValueError):
        pass
    for field in ("patrol_range_w_px", "patrol_range_h_px"):
        try:
            CONFIG[field] = max(
                0, min(5000, int(data.get(field, CONFIG[field]))))
        except (TypeError, ValueError):
            pass
    try:
        CONFIG["patrol_teleport_dist_px"] = max(
            0, min(5000, int(data.get("patrol_teleport_dist_px",
                                      CONFIG["patrol_teleport_dist_px"]))))
    except (TypeError, ValueError):
        pass
    tp_order = str(data.get("patrol_teleport_order") or "").strip().lower()
    if tp_order in ("dir_then_key", "key_then_dir"):
        CONFIG["patrol_teleport_order"] = tp_order
    tp_enabled = data.get("patrol_teleport_enabled",
                          CONFIG["patrol_teleport_enabled"])
    if isinstance(tp_enabled, str):
        tp_enabled = tp_enabled.strip().lower() in ("1", "true", "yes", "on")
    CONFIG["patrol_teleport_enabled"] = bool(tp_enabled)
    for _name, _lo, _hi in (
            ("patrol_teleport_min_h_ratio", 0.0, 1.0),
            ("patrol_teleport_pending_max_s", 0.05, 5.0)):
        try:
            CONFIG[_name] = max(
                _lo, min(_hi, float(data.get(_name, CONFIG[_name]))))
        except (TypeError, ValueError):
            pass
    center = data.get("platform_center")
    if isinstance(center, dict):
        def _num(name):
            try:
                val = center.get(name)
                return None if val is None else float(val)
            except (TypeError, ValueError):
                return None
        CONFIG["platform_center"] = {
            "x": _num("x"), "y": _num("y"), "nx": _num("nx"), "ny": _num("ny"),
            "zone_w": int(center.get("zone_w") or 0),
            "zone_h": int(center.get("zone_h") or 0),
        }
    # 告警开关与阈值 + 测谎录像配置（主界面可配）
    for _af, _lo, _hi in (("attack_stall_warn_s", 5.0, 3600.0),
                          ("away_alert_after_s", 5.0, 86400.0)):
        if _af in data:
            try:
                CONFIG[_af] = max(_lo, min(_hi, float(data.get(_af))))
            except (TypeError, ValueError):
                pass
    for _abf in ("away_alert_enabled", "jz_alert_enabled", "jc_rec_enabled"):
        if _abf in data:
            _abv = data.get(_abf)
            if isinstance(_abv, str):
                _abv = _abv.strip().lower() in ("1", "true", "yes", "on")
            CONFIG[_abf] = bool(_abv)
    _jdir = str(data.get("jc_rec_dir") or "").strip()
    if _jdir:
        CONFIG["jc_rec_dir"] = _jdir
    _fdir = str(data.get("fullmap_data_dir") or "").strip()
    if _fdir:
        CONFIG["fullmap_data_dir"] = _fdir
    _fjson = str(data.get("fullmap_map_json") or "").strip()
    if _fjson:
        CONFIG["fullmap_map_json"] = _fjson
    if "realme_still_stop_s" in data:
        try:
            CONFIG["realme_still_stop_s"] = max(0.0, min(86400.0, float(data.get("realme_still_stop_s"))))
        except (TypeError, ValueError):
            pass
    for _b4f in ("fullmap_combat_enabled", "fullmap_prefer_most_mobs", "attack_mouse_enabled",
                 "fullmap_enable_jump_grab", "fullmap_enable_rope_jump", "fullmap_enable_long_drop",
                 "normal_enable", "jc_alert_enabled", "jc_result_esc_enabled"):
        if _b4f in data:
            _b4v = data.get(_b4f)
            if isinstance(_b4v, str):
                _b4v = _b4v.strip().lower() in ("1", "true", "yes", "on")
            CONFIG[_b4f] = bool(_b4v)
    name = str(data.get("realme_class") or "").strip()
    if name:
        CONFIG["realme_name"] = name
    rid = str(data.get("realme_id") or "").strip()
    if rid:
        CONFIG["realme_id"] = rid[:32]
    hat_on = data.get("realme_hat_enabled", CONFIG["realme_hat_enabled"])
    if isinstance(hat_on, str):
        hat_on = hat_on.strip().lower() in ("1", "true", "yes", "on")
    CONFIG["realme_hat_enabled"] = bool(hat_on)
    hat_hsv = data.get("realme_hat_hsv")
    if isinstance(hat_hsv, (list, tuple)) and len(hat_hsv) == 3:
        try:
            h, s, v = (int(float(x)) for x in hat_hsv)
            CONFIG["realme_hat_hsv"] = [max(0, min(179, h)),
                                        max(0, min(255, s)),
                                        max(0, min(255, v))]
        except (TypeError, ValueError):
            pass
    star_on = data.get("realme_star_enabled", CONFIG["realme_star_enabled"])
    if isinstance(star_on, str):
        star_on = star_on.strip().lower() in ("1", "true", "yes", "on")
    CONFIG["realme_star_enabled"] = bool(star_on)
    # monster 前缀：兼容旧字段 monster_name；允许写成 "monster*"
    prefix = str(data.get("monster_prefix") or data.get("monster_name") or "").strip()
    if prefix:
        CONFIG["monster_prefix"] = prefix.rstrip("*").strip() or "monster"
    jz = str(data.get("jz_prefix") or "").strip()
    if jz:
        CONFIG["jz_prefix"] = jz.rstrip("*").strip() or "jz"
    # 拟人化：开关 / 毫秒区间（[lo, hi] 或单个数字）/ 标量时长
    human_on = data.get("human_enabled", CONFIG["human_enabled"])
    if isinstance(human_on, str):
        human_on = human_on.strip().lower() in ("1", "true", "yes", "on")
    CONFIG["human_enabled"] = bool(human_on)
    # 右偏对数正态时长开关（关闭即退回均匀分布与固定节拍）
    lognorm_on = data.get("human_lognorm_enabled",
                          CONFIG.get("human_lognorm_enabled", True))
    if isinstance(lognorm_on, str):
        lognorm_on = lognorm_on.strip().lower() in ("1", "true", "yes", "on")
    CONFIG["human_lognorm_enabled"] = bool(lognorm_on)

    def _pair_cfg(field, lo, hi):
        raw = data.get(field)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            raw = [raw, raw]
        if not isinstance(raw, (list, tuple)) or len(raw) < 2:
            return
        try:
            a, b = float(raw[0]), float(raw[1])
        except (TypeError, ValueError):
            return
        a = max(lo, min(hi, a))
        b = max(lo, min(hi, b))
        if b < a:
            a, b = b, a
        CONFIG[field] = (a, b)

    for _field in ("human_attack_reaction_ms", "human_attack_stand_ms",
                   "human_attack_switch_ms", "human_turn_follow_ms",
                   "human_turn_windup_ms", "human_atk_turn_windup_ms",
                   "human_tap_hold_ms"):
        _pair_cfg(_field, 0.0, 2000.0)
    _pair_cfg("jc_result_esc_hold_ms", 10.0, 1000.0)
    for _field, _hi in (("human_turn_overshoot_tap_ms", 200.0),
                        ("human_turn_overshoot_prob", 1.0),
                        ("realme_facing_ttl_s", 10.0),
                        ("human_rhythm_tau_s", 600.0),
                        ("human_burst_prob", 1.0),
                        ("human_hick_a_s", 2.0),
                        ("human_hick_b_s", 2.0)):
        if _field in data:
            try:
                _lo_v = 5.0 if _field == "human_rhythm_tau_s" else 0.0
                CONFIG[_field] = max(
                    _lo_v, min(_hi, float(data.get(_field, CONFIG[_field]))))
            except (TypeError, ValueError):
                pass
    for _b_field in ("human_rhythm_enabled", "human_burst_enabled",
                     "human_exgauss_enabled", "human_hick_enabled"):
        if _b_field in data:
            _bv = data.get(_b_field, CONFIG[_b_field])
            if isinstance(_bv, str):
                _bv = _bv.strip().lower() in ("1", "true", "yes", "on")
            CONFIG[_b_field] = bool(_bv)
    _pair_cfg("human_rhythm_range", 0.4, 2.0)
    _pair_cfg("human_burst_n", 1.0, 100.0)
    _pair_cfg("human_burst_pause_s", 0.0, 30.0)
    for _sp_field in ("human_release_jitter_ms", "human_combo_gap_ms"):
        if _sp_field not in data:
            continue
        _raw_sp = data.get(_sp_field)
        if isinstance(_raw_sp, (list, tuple)) and len(_raw_sp) >= 2:
            _pair_cfg(_sp_field, 0.0, 500.0)
        elif isinstance(_raw_sp, (int, float)) and not isinstance(_raw_sp, bool):
            try:
                CONFIG[_sp_field] = max(0.0, min(500.0, float(_raw_sp)))
            except (TypeError, ValueError):
                pass
    for _suffix in ("l", "m", "r"):
        _field = "realme_facing_" + _suffix
        _facing = str(data.get(_field, CONFIG[_field]) or "none").strip().lower()
        if _facing in ("left", "right", "middle", "none"):
            CONFIG[_field] = _facing
    rng = data.get("attack_range")
    if isinstance(rng, dict):
        # 旧版兼容：有 left/right 但无 forward → 取 max 作为 forward
        if "forward" not in rng and ("left" in rng or "right" in rng):
            try:
                CONFIG["attack_range_px"]["forward"] = max(
                    int(rng.get("left", 0) or 0),
                    int(rng.get("right", 0) or 0))
            except (TypeError, ValueError):
                pass
        for side in ("up", "down", "forward"):
            try:
                CONFIG["attack_range_px"][side] = max(
                    0, min(3000, int(rng.get(side, CONFIG["attack_range_px"][side]))))
            except (TypeError, ValueError):
                pass
    # 寻怪优化：缺字段不影响，类型不对就保持默认
    def _bool_cfg(name):
        val = data.get(name, CONFIG[name])
        if isinstance(val, str):
            val = val.strip().lower() in ("1", "true", "yes", "on")
        return bool(val)

    for _name in ("attack_lock_hysteresis", "attack_predict_enabled",
                  "attack_vertical_enabled", "attack_giveup_enabled",
                  "attack_band_enabled", "attack_rear_box_enabled",
                  "attack_skirmish_enabled"):
        CONFIG[_name] = _bool_cfg(_name)
    for _name, _lo, _hi in (
            ("attack_switch_margin", 0.0, 0.9),
            ("attack_predict_lead_s", 0.0, 1.0),
            ("attack_vertical_jump_s", 0.1, 10.0),
            ("attack_giveup_s", 1.0, 120.0),
            ("attack_retreat_s", 0.5, 60.0),
            ("attack_band_block_s", 0.0, 10.0),
            ("attack_retreat_match_px", 0.0, 2000.0),
            ("attack_behind_x", 0.0, 500.0),
            ("attack_skirmish_distance_px", 0.0, 500.0),
            ("attack_facing_lock_s", 0.0, 2.0),
            ("attack_lock_hold_s", 0.0, 1.0),
            ("monster_tracker_assoc_px", 1.0, 500.0)):
        try:
            CONFIG[_name] = max(
                _lo, min(_hi, float(data.get(_name, CONFIG[_name]))))
        except (TypeError, ValueError):
            pass
    for _name, _lo, _hi in (
            ("attack_predict_frames", 1, 10),
            ("attack_dy_max_px", 0, 2000),
            ("attack_keep_margin_px", 0, 500),
            ("attack_facing_deadband_px", 0, 500),
            ("attack_observation_max_age_ms", 50, 2000),
            ("attack_track_max_age_ms", 50, 1000),
            ("attack_observation_max_misses", 0, 100),
            ("monster_tracker_buffer_ms", 0, 1000)):
        try:
            CONFIG[_name] = max(
                _lo, min(_hi, int(data.get(_name, CONFIG[_name]))))
        except (TypeError, ValueError):
            pass
    try:
        CONFIG["detect_fps"] = max(5, min(60, int(data.get("detect_fps", CONFIG.get("detect_fps", 12)) or 12)))
    except (TypeError, ValueError):
        CONFIG["detect_fps"] = 12
    slots = data.get("timed_keys")
    if isinstance(slots, list):
        merged = []
        for index in range(4):
            base = dict(CONFIG["timed_keys"][index])
            raw = slots[index] if index < len(slots) and isinstance(slots[index], dict) else {}
            base["enabled"] = bool(raw.get("enabled", base["enabled"]))
            base["key"] = str(raw.get("key", base["key"]) or base["key"]).strip().lower()
            try:
                base["hold"] = max(0.0, float(raw.get("hold", base["hold"])))
            except (TypeError, ValueError):
                pass
            try:
                base["interval"] = max(0.01, float(raw.get("interval", base["interval"])))
            except (TypeError, ValueError):
                pass
            merged.append(base)
        CONFIG["timed_keys"] = merged
    return used


def _clamp(value, low, high):
    return max(low, min(high, value))


def _dist(a, b):
    """两点欧氏距离。"""
    return ((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2) ** 0.5


def _plausible(det):
    """框的形状合理性检查：过小的噪声框、几乎铺满区域的误框都直接丢弃。"""
    if det.conf < MIN_CONF:
        return False
    w, h = det.width, det.height
    if w < CONFIG["min_box_px"] or h < CONFIG["min_box_px"]:
        return False
    size = det.region_size
    if size and size[0] > 0 and size[1] > 0:
        if w * h > CONFIG["max_box_ratio"] * size[0] * size[1]:
            return False
    return True


def _inside_sub(info, x, y):
    """点 (x,y) 是否在子区域内（四周按 sub_margin_px 内缩）。"""
    m = CONFIG["sub_margin_px"]
    return (info.x + m <= x < info.x + info.w - m
            and info.y + m <= y < info.y + info.h - m)


def _snapshot():
    """取最新一帧快照；me 和 T 都必须从这一帧里挑，保证 seq 相同。"""
    global _SNAP_ERR_AT
    try:
        return detect.latest(max_age_ms=MAX_AGE_MS)
    except Exception as exc:
        now = time.monotonic()
        if now - _SNAP_ERR_AT >= 10.0:      # 读取失败限频，避免逐帧刷屏
            _SNAP_ERR_AT = now
            log(f"读取识别结果失败（忽略本帧，10s 内不再重复）：{exc}")
        return None


def _fmt_xyxy(box):
    if not box:
        return "未知"
    x1, y1, x2, y2 = box
    return f"({x1:.0f},{y1:.0f},{x2:.0f},{y2:.0f})"


def _median(values):
    """中位数；空列表返回 None。偶数个取中间两个的平均。"""
    xs = sorted(v for v in values if v is not None)
    if not xs:
        return None
    mid = len(xs) // 2
    if len(xs) % 2:
        return float(xs[mid])
    return (xs[mid - 1] + xs[mid]) / 2.0


def _zone_of(name: str):
    """命名子区域的屏幕绝对 rect (x, y, w, h)；未绘制返回 None。

    优先走 `region` API 动态读取（脚本运行中重画区域也能拿到新值），读不到时退回
    启动时注入的快照 `me_region`。
    """
    api = globals().get("region")
    if api is not None:
        try:
            info = api.zone(name)
            rect = getattr(info, "screen_rect", None)
            if rect:
                return tuple(int(v) for v in rect)
        except Exception:
            pass
    snap = globals().get({"me": "me_region"}.get(name, ""))
    try:
        return tuple(int(v) for v in snap) if snap else None
    except (TypeError, ValueError):
        return None


def _model_tag() -> str:
    """尽力拿模型文件名（宿主没注入就返回空串）。"""
    cands = [
        globals().get("model_path"),
        globals().get("model"),
        getattr(globals().get("api"), "model_path", None),
        getattr(globals().get("region"), "model_path", None),
    ]
    for val in cands:
        if isinstance(val, str) and val:
            return val.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return ""


def _jc_beep() -> None:
    """本地提示音；没有任何声音设备 / 模块缺失都不能影响主循环。

    MessageBeep 是异步的（立即返回，不拖慢按键判定）；不可用时才在线程里
    Beep 一声，避免 200ms 的阻塞卡住 Z 的松开。
    """
    try:
        import winsound
    except Exception:
        return
    try:
        winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        return
    except Exception:
        pass

    def _beep():
        try:
            winsound.Beep(880, 180)
        except Exception:
            pass

    try:
        threading.Thread(target=_beep, daemon=True, name="jc-alert-beep").start()
    except Exception:
        pass


def _jc_rec_done(rec) -> None:
    """录制线程收尾后清掉全局引用，允许下一局再开新文件。"""
    global _JC_REC
    with _JC_REC_LOCK:
        if _JC_REC is rec:
            _JC_REC = None


def _jc_rec_busy() -> bool:
    """当前是否还有一路录制在跑（不会创建、不会启动）。"""
    rec = _JC_REC
    return bool(rec is not None and rec.is_alive())


def _jc_rec_stop_all(reason: str = "脚本结束") -> None:
    """脚本退出前停录并等文件写完索引（atexit 调用）。"""
    rec = _JC_REC
    if rec is None:
        return
    rec.request_stop(reason)
    try:
        rec.join(2.0)
    except Exception:
        pass


def _diag(text: str) -> None:
    """诊断日志：默认静默（CONFIG["log_verbose"]=False），排障时才输出。"""
    if CONFIG.get("log_verbose"):
        log(text)


def _um_state():
    """读 UnifiedMonitor 状态文件；返回 dict（含 _age/_online），不可读返回 None。

    断线判定：文件不存在 / 读取失败 / connected=False / ts 超过
    jc_um_max_age_s 未更新（长时间收不到帧）。ts 是宿主进程写的
    time.monotonic()，Windows 上 monotonic 以系统启动为基准、跨进程一致。

    读取瞬时失败（宿主原子替换写入时文件被占用 / 半截 JSON）时沿用上一次
    成功的内容，由 ts 超时决定是否真的掉线，避免单次读失败误判断线。
    """
    path = _um_state_path()
    if not path:
        return None
    global _UM_LAST_GOOD
    data = None
    shm_hit = False
    try:
        from app import shm_ipc as _shm_ipc
        got = _shm_ipc.read_channel(
            path, last_seq=getattr(_um_state, "_shm_seq", None))
        if got is not None:
            seq, got_data = got
            shm_hit = True
            if got_data is _shm_ipc.UNCHANGED:
                data = _UM_LAST_GOOD
            elif isinstance(got_data, dict):
                _um_state._shm_seq = seq
                data = got_data
    except Exception:
        shm_hit = False
    if not shm_hit:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            data = _UM_LAST_GOOD
    if not isinstance(data, dict):
        return None
    _UM_LAST_GOOD = data
    data = dict(data)
    try:
        ts = float(data.get("ts") or 0.0)
    except (TypeError, ValueError):
        ts = 0.0
    age = (time.monotonic() - ts) if ts else 1e9
    max_age = max(0.0, float(CONFIG.get("jc_um_max_age_s", 2.0)))
    data["_age"] = age
    data["_online"] = bool(data.get("connected")) and ts > 0 and age <= max_age
    return data


def _um_round_key(um):
    """(game_number, round_id) 作为「一局」的去重键；两者都是 0 时返回 None。"""
    if not um:
        return None
    try:
        game = int(um.get("game_number") or 0)
        rnd = int(um.get("round_id") or 0)
    except (TypeError, ValueError):
        return None
    return (game, rnd) if (game or rnd) else None


def _um_is_shapes(um) -> bool:
    """唯一判据：UM 在线，且 in_minigame=True、game_type == shapes。"""
    if not um or not um.get("_online"):
        return False
    if not um.get("in_minigame"):
        return False
    return str(um.get("game_type") or "").strip().lower() == "shapes"


def _um_mouse_latency(state, latency_ms: float) -> None:
    """累计「UM 帧到达 → 串口发出」时延，按周期打一行 n/均值/最大值。"""
    state["um_mouse_lat_n"] = int(state.get("um_mouse_lat_n") or 0) + 1
    state["um_mouse_lat_sum"] = float(state.get("um_mouse_lat_sum") or 0.0) + latency_ms
    state["um_mouse_lat_max"] = max(
        float(state.get("um_mouse_lat_max") or 0.0), latency_ms)
    period = max(0.5, float(CONFIG.get("um_mouse_lat_log_s", 5.0)))
    now = time.monotonic()
    if now - float(state.get("um_mouse_lat_log_at") or 0.0) < period:
        return
    n = int(state.get("um_mouse_lat_n") or 0)
    if n <= 0:
        state["um_mouse_lat_log_at"] = now
        return
    avg = float(state.get("um_mouse_lat_sum") or 0.0) / n
    _diag(f"[UM 鼠标] 时延（UM 帧到达→串口发出）{period:g}s：n={n} "
          f"均值={avg:.1f}ms 最大={float(state.get('um_mouse_lat_max') or 0.0):.1f}ms"
          "（只消费最新帧，不排队）")
    state["um_mouse_lat_n"] = 0
    state["um_mouse_lat_sum"] = 0.0
    state["um_mouse_lat_max"] = 0.0
    state["um_mouse_lat_log_at"] = now


def _um_mouse_human_on() -> tuple[bool, bool]:
    """UM 鼠标拟人化开关：(human, lognorm)，与总开关/对数正态开关联动。"""
    human = bool(CONFIG.get("um_mouse_human_enabled", True)
                 and CONFIG.get("human_enabled", True))
    return human, bool(human and CONFIG.get("human_lognorm_enabled", True))


def _um_click_kwargs() -> dict:
    """组装 ms.click 的拟人化参数（反应延迟 + 按住时长）。"""
    human, lognorm = _um_mouse_human_on()
    if not human:
        return {"human": False, "lognorm": False}
    return {
        "human": True, "lognorm": lognorm,
        "reaction_ms": CONFIG.get("um_mouse_click_reaction_ms", (60, 180)),
        "hold_ms": CONFIG.get("um_mouse_click_hold_ms", (50, 120)),
    }


def _ptr_trail_flush(state, force: bool = False) -> None:
    """把指针轨迹写盘（节流）；主程序预览按这个文件画青色折线。"""
    now = time.monotonic()
    period = max(0.02, float(CONFIG.get("pointer_trail_flush_ms", 60)) / 1000.0)
    if not force and now - float(state.get("ptr_trail_flush_at") or 0.0) < period:
        return
    state["ptr_trail_flush_at"] = now
    trail = state.get("ptr_trail")
    if not isinstance(trail, list) or not trail:
        return
    path = _ptr_trail_path()
    if not path:
        return
    if not state.get("ptr_trail_session"):
        state["ptr_trail_session"] = time.time()
    payload = {"session": float(state.get("ptr_trail_session") or 0.0),
               "ts": time.time(), "points": trail}
    shm_ok = False
    try:
        from app import shm_ipc as _shm_ipc
        shm_ok = bool(_shm_ipc.write_channel(path, payload, size=65536))
    except Exception:
        shm_ok = False
    if shm_ok:
        return
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(tmp, path)
    except Exception:
        pass


def _ptr_trail_add(state, x: float, y: float) -> None:
    """记录一个实际指针点（屏幕坐标），用于预览轨迹线。"""
    if not CONFIG.get("pointer_trail_enabled", True):
        return
    try:
        fx, fy = float(x), float(y)
    except (TypeError, ValueError):
        return
    trail = state.get("ptr_trail")
    if not isinstance(trail, list):
        trail = []
        state["ptr_trail"] = trail
    if trail:
        try:
            lx, ly = trail[-1]
            if abs(fx - float(lx)) < 1.0 and abs(fy - float(ly)) < 1.0:
                return
        except (TypeError, ValueError):
            pass
    trail.append((round(fx, 1), round(fy, 1)))
    limit = max(20, int(CONFIG.get("pointer_trail_max_points", 400)))
    if len(trail) > limit:
        del trail[:len(trail) - limit]
    _ptr_trail_flush(state)


def _ptr_load_seed(info):
    """读上次远端落点（优先键鼠转发写入的归一化 u,v）；不可用返回 None。

    manual_forward 落盘的是归一化比例（u,v），跨窗口尺寸/分辨率都能用；
    脚本自己落盘的是屏幕像素（x,y）。两者都按当前 client_rect 换回屏幕点。
    """
    if not CONFIG.get("pointer_cursor_state_persist", True):
        return None
    path = _ptr_state_path()
    if not path:
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    try:
        ts = float(data.get("ts") or 0.0)
    except (TypeError, ValueError):
        ts = 0.0
    ttl = float(CONFIG.get("pointer_cursor_state_ttl_s", 1800.0))
    if ts and ttl > 0 and (time.time() - ts) > ttl:
        return None
    rect = _ptr_client_rect(info)
    try:
        if "u" in data and "v" in data and rect is not None:
            left, top, width, height = rect
            u = min(max(float(data["u"]), 0.0), 1.0)
            v = min(max(float(data["v"]), 0.0), 1.0)
            return (left + u * (width - 1), top + v * (height - 1))
        return (float(data["x"]), float(data["y"]))
    except (TypeError, ValueError, KeyError):
        return None


def _ptr_save(state, info=None, force: bool = False) -> None:
    """记录当前指针模型落点，供下次启动续接（带 2s + 8px 去重节流，防高频写盘）。

    有 client_rect 时同时写归一化 u,v（推荐，跨窗口尺寸可复用）。
    """
    if not CONFIG.get("pointer_cursor_state_persist", True):
        return
    try:
        x = float(state.get("ptr_x"))
        y = float(state.get("ptr_y"))
    except (TypeError, ValueError):
        return
    now_s = time.monotonic()
    prev_sv = state.get("_ptr_save_last")
    if (not force and isinstance(prev_sv, tuple) and len(prev_sv) == 3
            and (now_s - prev_sv[0]) < 2.0
            and math.hypot(x - prev_sv[1], y - prev_sv[2]) < 8.0):
        return
    path = _ptr_state_path()
    if not path:
        return
    state["_ptr_save_last"] = (now_s, x, y)
    payload = {"x": round(x, 2), "y": round(y, 2), "ts": time.time()}
    rect = _ptr_client_rect(info)
    if rect is not None:
        left, top, width, height = rect
        if width > 1 and height > 1:
            payload["u"] = round(min(max((x - left) / (width - 1), 0.0), 1.0), 6)
            payload["v"] = round(min(max((y - top) / (height - 1), 0.0), 1.0), 6)
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(tmp, path)
    except Exception:
        pass


def _ptr_ensure(state, tx: float, ty: float, info) -> bool:
    """确保存在指针模型位置；首次建立时做「续接/滑入」，绝不整屏瞬移。"""
    if state.get("ptr_x") is not None and state.get("ptr_y") is not None:
        return True
    rect = _ptr_client_rect(info)
    if rect is None:
        return False
    left, top, width, height = rect
    seed = _ptr_load_seed(info)
    if seed is not None:
        state["ptr_x"], state["ptr_y"] = seed
        state["ptr_calibrated"] = True
        log(f"[指针] 首次移动：续接上次落点 ({seed[0]:.0f},{seed[1]:.0f})")
        return True
    near = CONFIG.get("pointer_first_move_near_px", (60, 150))
    try:
        dist = _rand_s(near)
    except Exception:
        dist = 100.0
    angle = random.uniform(0.0, math.tau)
    sx = tx + math.cos(angle) * dist
    sy = ty + math.sin(angle) * dist
    sx = min(max(sx, left + 2), left + width - 2)
    sy = min(max(sy, top + 2), top + height - 2)
    state["ptr_x"], state["ptr_y"] = float(sx), float(sy)
    log(f"[指针] 首次移动：无历史落点 → 从 ({sx:.0f},{sy:.0f}) 附近滑入"
        f"（偏置 {dist:.0f}px）")
    return True


def _ptr_jitter(state, cx: float, cy: float, rect, frame, arrive_px: float) -> None:
    """到位后的静止微抖：幅度不超过到点阈值一半，避免来回震荡。"""
    amp = float(CONFIG.get("pointer_jitter_px", 1.0))
    if amp <= 0:
        return
    amp = min(amp, max(0.2, arrive_px * 0.5))
    # 抖动周期右偏（区间配置；旧标量仍兼容），刷新节奏不再是固定网格
    _jspec = CONFIG.get("pointer_jitter_ms", (90, 160))
    if isinstance(_jspec, (list, tuple)) and len(_jspec) >= 2:
        period = max(0.03, _rand_ms(_jspec))
    else:
        period = max(0.03, float(_jspec) / 1000.0)
    now = time.monotonic()
    # 静止休眠段：连续微抖 1~3 次后自然停手 1.5~5.0s，避免每 100ms 持续机械抖动
    if now < float(state.get("ptr_jitter_rest_until") or 0.0):
        return
    if now - float(state.get("ptr_jitter_at") or 0.0) < period:
        return
    state["ptr_jitter_at"] = now
    mouse = globals().get("ms")
    if mouse is None:
        return
    jx = cx + random.uniform(-amp, amp)
    jy = cy + random.uniform(-amp, amp)
    try:
        if mouse.move_to_screen(int(round(jx)), int(round(jy)), rect, frame,
                                **_um_move_kwargs()):
            state["ptr_x"], state["ptr_y"] = jx, jy
            _rem = int(state.get("ptr_jitter_burst_rem") or 0)
            if _rem <= 0:
                _rem = random.randint(1, 3)
            _rem -= 1
            state["ptr_jitter_burst_rem"] = _rem
            if _rem <= 0:
                state["ptr_jitter_rest_until"] = now + _rand_s((1.5, 5.0), 2.5)
    except Exception:
        pass


def _ptr_click_nudge(state, info) -> None:
    """点击前随机微移 1~3px，模拟真人按下时指位的轻微变化。"""
    mouse = globals().get("ms")
    if mouse is None:
        return
    if float(CONFIG.get("pointer_jitter_px", 1.0)) <= 0:
        return
    rect = _ptr_client_rect(info)
    if rect is None:
        return
    try:
        cx = float(state.get("ptr_x"))
        cy = float(state.get("ptr_y"))
    except (TypeError, ValueError):
        return
    move_px = CONFIG.get("pointer_click_move_px", (1.0, 3.0))
    try:
        dist = _rand_s(move_px)
    except Exception:
        dist = 2.0
    angle = random.uniform(0.0, math.tau)
    nx = cx + math.cos(angle) * dist
    ny = cy + math.sin(angle) * dist
    left, top, width, height = rect
    nx = min(max(nx, left + 1), left + width - 2)
    ny = min(max(ny, top + 1), top + height - 2)
    frame = info.get("frame_size") if isinstance(info, dict) else None
    try:
        if mouse.move_to_screen(int(round(nx)), int(round(ny)), rect, frame,
                                **_um_move_kwargs()):
            state["ptr_x"], state["ptr_y"] = nx, ny
            _ptr_trail_add(state, nx, ny)
    except Exception:
        pass


def _ptr_goto(state, tx: float, ty: float, info, *, click: bool = False,
              timeout_s: float | None = None) -> bool:
    """阻塞推进到目标（ESC 后点击/预热用）；到位后按拟人化点击。"""
    if timeout_s is None:
        timeout_s = float(CONFIG.get("pointer_click_timeout_s", 0.6))
        tj = max(0.0, float(CONFIG.get("pointer_click_timeout_jitter_s", 0.2)))
        if tj > 0:
            timeout_s = max(0.15, timeout_s + random.uniform(-tj, tj))
    deadline = time.monotonic() + max(0.05, float(timeout_s))
    arrived = False
    while True:
        arrived = _ptr_step(state, tx, ty, info)
        if arrived or time.monotonic() >= deadline:
            break
        time.sleep(0.008)
    if click:
        mouse = globals().get("ms")
        if mouse is None:
            return False
        _ptr_click_nudge(state, info)
        mouse.click("left", **_um_click_kwargs())
    if not arrived:
        log(f"[指针] 未在 {timeout_s:.2f}s 内到位（目标 ({tx:.0f},{ty:.0f})），仍继续")
    return arrived


def _ptr_cursor_pos():
    """读系统光标当前位置（脚本与光标同机，注入会驱动系统光标）。

    返回 (x, y) 桌面绝对坐标；读不到/异常返回 (None, None)。
    串口协议本身只写不读，这里走的是 Windows 系统光标这一个旁路。
    """
    try:
        # POINT { long x; long y; } 用两个 c_long 数组承载，ctypes 自动按指针传
        buf = (ctypes.c_long * 2)()
        if ctypes.windll.user32.GetCursorPos(buf):
            return float(buf[0]), float(buf[1])
    except Exception:
        pass
    return None, None


def _ptr_calibrate_once(state, info) -> bool:
    """脚本启动即校准：把一个"可确定的点"设为远端光标起点。

    串口协议本身只写不读，但脚本与光标同机，系统光标位置 GetCursorPos
    可读（注入的绝对移动会驱动系统光标），所以默认从真实位置**平滑滑入**
    校准点，不再瞬移直达；GetCursorPos 不可用（异常/拿不到坐标）时才退回
    旧的一次性直达。绝对定位保证起点只影响轨迹形状、不影响最终落点。
    没有 client_rect 时返回 False，下个 tick 再试。
    """
    if not CONFIG.get("pointer_calib_on_start", True):
        return False
    if state.get("ptr_calibrated"):
        return False
    rect = _ptr_client_rect(info)
    if rect is None:
        return False
    # 已有可信起点（键鼠转发刚落盘的位置 / 上次落点）→ 直接续接，不再瞬移校准
    seed = _ptr_load_seed(info)
    if seed is not None:
        state["ptr_x"], state["ptr_y"] = seed
        state["ptr_calibrated"] = True
        _ptr_save(state, info)
        _ptr_trail_add(state, seed[0], seed[1])
        log(f"[指针] 启动续接：沿用键鼠转发/上次落点 ({seed[0]:.0f},{seed[1]:.0f})，"
            "跳过校准瞬移")
        return True
    region = _ptr_region(info)
    if region is None:
        return False
    mouse = globals().get("ms")
    if mouse is None:
        return False
    x1, y1, x2, y2 = region
    margin = max(0.0, float(CONFIG.get("pointer_calib_region_margin_px", 12.0)))
    bx1, by1 = min(x1 + margin, (x1 + x2) / 2.0), min(y1 + margin, (y1 + y2) / 2.0)
    bx2, by2 = max(x2 - margin, (x1 + x2) / 2.0), max(y2 - margin, (y1 + y2) / 2.0)
    cx = random.uniform(bx1, bx2)
    cy = random.uniform(by1, by2)
    # 首选：读系统光标真实位置作为滑入起点 → 走指针平滑层滑到校准点，
    # 与 UM 跟随同一套拟人轨迹（微步+弧线+减速），不再瞬移直达。
    _sx, _sy = _ptr_cursor_pos()
    if _sx is not None:
        state["ptr_x"], state["ptr_y"] = _sx, _sy
        state.pop("ptr_last_target", None)     # 新轨迹
        log(f"[指针] 启动校准：从系统光标位置 ({_sx:.0f},{_sy:.0f}) "
            f"平滑滑入 ({cx:.0f},{cy:.0f})")
        _ptr_goto(state, cx, cy, info, click=False)
        state["ptr_calibrated"] = True
        _ptr_save(state, info)
        _ptr_trail_add(state, cx, cy)
        if CONFIG.get("pointer_calib_click", False):
            try:
                mouse.click("left", **_um_click_kwargs())
            except Exception:
                pass
        return True
    # 兜底：读不到系统光标 → 退回旧的一次性直达（指令级拟人化）
    try:
        ok = mouse.move_to_screen(int(round(cx)), int(round(cy)), rect,
                                  info.get("frame_size"),
                                  **_um_move_kwargs_direct())
    except Exception as exc:
        log(f"[指针] 启动校准失败（下个 tick 重试）：{type(exc).__name__}: {exc}")
        return False
    if not ok:
        return False
    state["ptr_calibrated"] = True
    state["ptr_x"], state["ptr_y"] = float(int(round(cx))), float(int(round(cy)))
    _ptr_save(state, info)
    _ptr_trail_add(state, cx, cy)
    if CONFIG.get("pointer_calib_click", False):
        try:
            mouse.click("left", **_um_click_kwargs())
        except Exception:
            pass
    log(f"[指针] 启动校准（直达兜底）：识别区内随机点 ({cx:.0f},{cy:.0f}) "
        "已设为远端光标起点（只移动不点击）")
    return True


def _um_mouse_tick(state) -> None:
    """消费 UM 最新一帧鼠标目标，用现有键鼠接口（物理输出）发送。

    - 每个 tick 只读文件里的最新一帧，旧帧直接丢弃、不排队、不补发；
    - 同一 seq 不重复发送；CLICK 用 action_id 去重；
    - MOVE：移动到 screen_point；CLICK：先移动到目标再左键单击，落点一致；
    - 进入新一局 shapes 时先做一次预热点击（也在脚本里发）。
    """
    if not CONFIG.get("um_mouse_enabled", True):
        return
    if globals().get("ms") is None:
        return
    um = _um_state()
    if not um or not um.get("_online"):
        return
    info = um.get("mouse")
    if not isinstance(info, dict) or not info.get("enabled", True):
        return
    # 脚本启动即校准：只移动不点击，把远端光标起点确定下来（需要 client_rect）。
    # 校准失败（UM 还没给客户区）时下个 tick 自动重试。
    _ptr_calibrate_once(state, info)
    if not um.get("running") or not um.get("in_minigame"):
        return
    # 超时强制收尾后的同一局：UM 可能还在报 shapes，不再转发它的鼠标，
    # 避免恢复挂机后远程光标/点击干扰走位。
    if (state.get("um_jc_force_hold")
            and _um_round_key(um) == state.get("um_jc_force_key")):
        return
    action = str(info.get("action") or "").upper()
    if action not in ("MOVE", "CLICK"):
        return
    try:
        seq = int(info.get("seq") or 0)
    except (TypeError, ValueError):
        seq = 0
    try:
        age = time.time() - float(info.get("ts") or 0.0)
    except (TypeError, ValueError):
        age = 1e9
    if age > float(CONFIG.get("um_mouse_max_age_s", 0.5)):
        return
    spt = info.get("screen_point")
    try:
        sx = int(round(float(spt[0])))
        sy = int(round(float(spt[1])))
    except (TypeError, ValueError, IndexError):
        return
    rect = info.get("client_rect")
    frame_size = info.get("frame_size")
    if not (isinstance(rect, (list, tuple)) and len(rect) >= 4):
        now = time.monotonic()
        if now - float(state.get("um_mouse_rect_err_at") or 0.0) >= 5.0:
            state["um_mouse_rect_err_at"] = now
            log("[UM 鼠标] 跳过：UM 未提供 client_rect，无法换算到目标机")
        return

    # 进入新一局 shapes：先点一下空白处抢焦点（每局一次）
    round_key = _um_round_key(um)
    if round_key is not None and round_key != state.get("um_mouse_round"):
        state["um_mouse_round"] = round_key
        state["um_mouse_click_id"] = 0
        state["um_mouse_target"] = None
        state["ptr_click_pending"] = None
        if CONFIG.get("um_mouse_prewarm_enabled", True):
            _um_mouse_prewarm(state, info)

    if action == "CLICK":
        try:
            action_id = int(info.get("action_id") or 0)
        except (TypeError, ValueError):
            action_id = 0
        if action_id and action_id == state.get("um_mouse_click_id"):
            state["um_mouse_seq"] = seq
            return
        state["um_mouse_click_id"] = action_id

    # 目标覆盖：新帧只更新目的地，由指针平滑分多帧推进；不排队、不补发。
    # seq=0 表示 UM 未提供序号，此时每帧都按新目标处理（与旧行为一致）。
    seq_new = (not seq) or seq != state.get("um_mouse_seq")
    if seq_new:
        state["ptr_info"] = info
        state["um_mouse_target"] = (float(sx), float(sy))
        if action == "CLICK":
            state["ptr_click_pending"] = time.monotonic()
        state["um_mouse_seq"] = seq
        _um_mouse_latency(state, max(0.0, age * 1000.0))
    target = state.get("um_mouse_target")
    if target is None:
        # 空闲（已到位且没有新目标）：让光标保持轻微微抖，不是完全钉死
        rect_idle = _ptr_client_rect(state.get("ptr_info") or info)
        if rect_idle is not None and state.get("ptr_x") is not None:
            idle_info = state.get("ptr_info") or info
            idle_arrive = float(state.get("ptr_arrive_px") or 0.0)
            if idle_arrive <= 0:
                idle_arrive = max(0.5, float(CONFIG.get("pointer_arrive_px", 2.0)))
            _ptr_jitter(state, float(state.get("ptr_x")),
                        float(state.get("ptr_y")), rect_idle,
                        idle_info.get("frame_size"), idle_arrive)
        return

    use_info = state.get("ptr_info") or info
    try:
        arrived = _ptr_step(state, float(target[0]), float(target[1]), use_info)
    except Exception as exc:
        now = time.monotonic()
        if now - float(state.get("um_mouse_err_at") or 0.0) >= 5.0:
            state["um_mouse_err_at"] = now
            log(f"[UM 鼠标] {action} ({sx},{sy}) 发送失败（不影响主循环）："
                f"{type(exc).__name__}: {exc}")
        return

    pending_at = state.get("ptr_click_pending")
    if arrived:
        state["um_mouse_target"] = None
        if pending_at is not None:
            state["ptr_click_pending"] = None
            try:
                ms.click("left", **_um_click_kwargs())
            except Exception as exc:
                now = time.monotonic()
                if now - float(state.get("um_mouse_err_at") or 0.0) >= 5.0:
                    state["um_mouse_err_at"] = now
                    log(f"[UM 鼠标] 点击失败（不影响主循环）："
                        f"{type(exc).__name__}: {exc}")
    elif pending_at is not None and (
            time.monotonic() - float(pending_at)
            >= float(CONFIG.get("pointer_click_timeout_s", 0.6))):
        # 点击不因走位卡住而丢：超时仍在当前落点点一下（与旧行为一致）
        state["um_mouse_target"] = None
        state["ptr_click_pending"] = None
        try:
            ms.click("left", **_um_click_kwargs())
        except Exception:
            pass


def _um_press_esc() -> bool:
    """按一次 ESC（优先按配置 jc_result_esc_hold_ms 随机时长）；失败只记日志，由调用方继续收尾。"""
    if not CONFIG.get("jc_result_esc_enabled", True):
        return False
    key = str(CONFIG.get("jc_result_esc_key") or "esc")
    esc_hold = CONFIG.get("jc_result_esc_hold_ms")
    if esc_hold is not None:
        try:
            hold_ms = max(10.0, float(_rand_ms(esc_hold)) * 1000.0)
        except Exception:
            hold_ms = _tap_hold_ms()
    else:
        hold_ms = _tap_hold_ms()
    try:
        kb.down(key)
        try:
            sleep(hold_ms / 1000.0)
        finally:
            kb.up(key)
        _diag(f"[拟人化] ESC 按住 {hold_ms:.0f}ms（随机）")
    except Exception as exc:
        try:
            kb.up(key)
        except Exception:
            pass
        log(f"[jc] shapes 结束，按 {key.upper()} 失败（仍继续解除抑制）："
            f"{type(exc).__name__}: {exc}")
        return False
    _diag(f"[jc] 已按 {key.upper()} 一次（按住 {hold_ms:.0f}ms）")
    return True


def _um_enter_shapes(state, key, now: float) -> None:
    """进入 shapes：建立抑制；同一局（game_number/round_id）只提醒+开录一次。"""
    state["um_jc_active"] = True
    state["um_jc_started_at"] = now
    state["um_jc_round_key"] = key
    state["um_jc_timed_out"] = False
    state["um_jc_end_at"] = 0.0
    state["um_jc_esc_delay"] = 0.0
    state["um_jc_offline_at"] = None
    _um_set_suppress(state, True)
    if key is not None and key == state.get("um_jc_alert_key"):
        # 断线重连 / 状态文件重复：同一局已经提醒并开过录，只恢复抑制
        _diag(f"[jc] 同一局 {key} 重新进入 shapes → 不重复提醒/录像，仅恢复抑制")
        return
    state["um_jc_alert_key"] = key
    # 新一局：重置实际鼠标轨迹（从当前指针位置起），供主窗口识别区痕迹线
    # 从键鼠转发结束位置一路画到 OBS 结束后 ESC+随机移动点击路径。
    state["ptr_trail"] = []
    state["ptr_trail_flush_at"] = 0.0
    state["ptr_trail_session"] = time.time()
    try:
        if state.get("ptr_x") is not None and state.get("ptr_y") is not None:
            _ptr_trail_add(state, float(state["ptr_x"]), float(state["ptr_y"]))
    except Exception:
        pass
    if not CONFIG.get("jc_alert_enabled", True):
        return
    tag = f"{key[0]}/{key[1]}" if key else "未知"
    log(f"[提醒] UM 报告进入测谎小游戏（shapes，局 {tag}）→ 本局只提醒一次")
    _jc_rec_start(state, key)
    if CONFIG.get("jc_alert_sound", False):
        _jc_beep()
    if CONFIG.get("jc_alert_webhook", True):
        _jc_post_webhook(JC_ALERT_TEXT)


def _rand_ms(pair, sigma=0.40) -> float:
    """从配置的 (lo, hi) 毫秒区间取随机时长，返回秒；区间写反也能用。

    拟人化开启时按右偏对数正态采样：以区间中值作为均值反推中位数，
    均值保持不变（平均节奏/DPS 不变），分布右偏（多数快、偶尔慢）。
    关闭 human_lognorm_enabled 时退回原来的均匀分布。
    """
    lo, hi = float(pair[0]), float(pair[1])
    if hi < lo:
        lo, hi = hi, lo
    if hi <= lo:
        return lo / 1000.0
    if not (CONFIG.get("human_enabled", True)
            and CONFIG.get("human_lognorm_enabled", True)):
        return random.uniform(lo, hi) / 1000.0
    mean_ms = (lo + hi) / 2.0
    if CONFIG.get("human_rhythm_enabled", False):
        mean_ms = min(hi, max(lo, mean_ms * _human_rhythm_tick()))
    med = _lognorm_median_for_mean(mean_ms, sigma)
    return _rand_lognorm_ms(med, sigma, lo, hi) / 1000.0


def _rand_s(spec, default=0.0) -> float:
    """秒制时长取值：数值原样返回；(lo, hi) 秒区间随机（复用 _rand_ms 的拟人化分布）。"""
    if spec is None:
        spec = default
    if isinstance(spec, (list, tuple)) and len(spec) >= 2:
        try:
            lo, hi = float(spec[0]), float(spec[1])
        except (TypeError, ValueError):
            return float(default)
        if hi < lo:
            lo, hi = hi, lo
        if hi <= lo:
            return lo
        return _rand_ms((lo * 1000.0, hi * 1000.0))
    try:
        return float(spec)
    except (TypeError, ValueError):
        return float(default)


def _jit_s(state, key, spec, default=0.0, seed=None) -> float:
    """同一 seed（默认当前阶段起点）内只采样一次的秒制时长。

    用于"每帧拿阈值去比较已流逝时间"的判定：如果每帧重新随机，
    实际触发时间会偏向区间最小值，所以按窗口缓存一次采样结果。
    """
    if not isinstance(spec, (list, tuple)) or len(spec) < 2:
        try:
            return float(spec)
        except (TypeError, ValueError):
            return float(default)
    token = seed if seed is not None else float(state.get("dl_phase_enter_at") or 0.0)
    sk = "jit_" + str(key)
    if state.get(sk + "_token") != token:
        state[sk + "_token"] = token
        state[sk] = _rand_s(spec, default)
    try:
        return float(state.get(sk))
    except (TypeError, ValueError):
        return float(default)


def _lognorm_median_for_mean(mean_ms: float, sigma: float) -> float:
    """均匀分布均值 → 对数正态中位数（换成右偏分布但保持均值不变）。

    供 _rand_ms 之类的时长采样把「均匀分布的均值」换算成对数正态中位数，
    避免「换了分布、平均 DPS 也跟着变」。
    """
    s = max(0.01, float(sigma))
    return float(mean_ms) / math.exp(s * s / 2.0)


def _rand_lognorm_ms(median_ms, sigma, lo_ms=None, hi_ms=None) -> float:
    """右偏对数正态采样（毫秒）：median 是 50 分位，sigma 控制右尾长度。

    人类操作时长右偏（大量快动作 + 少量慢动作），均匀分布偏度≈0，容易被统计识别。
    默认按 ±2.33σ 做分位数软截断（约 P1~P99）：越界重抽 8 次，仍越界才夹紧，
    避免硬截断在上下界堆积成尖峰。
    """
    med = max(1.0, float(median_ms))
    s = max(0.01, float(sigma))
    lo = med * math.exp(-2.33 * s) if lo_ms is None else float(lo_ms)
    hi = med * math.exp(2.33 * s) if hi_ms is None else float(hi_ms)
    if hi < lo:
        lo, hi = hi, lo
    lo = max(1.0, lo)
    hi = max(lo, hi)
    value = med
    for _ in range(8):
        value = med * random.lognormvariate(0.0, s)
        if lo <= value <= hi:
            return value
    return min(hi, max(lo, value))


def _rand_lognorm_s(median_s, sigma, lo_s=None, hi_s=None) -> float:
    """右偏对数正态采样（秒）：参数含义同 _rand_lognorm_ms。"""
    lo_ms = None if lo_s is None else max(1.0, float(lo_s) * 1000.0)
    hi_ms = None if hi_s is None else max(1.0, float(hi_s) * 1000.0)
    return _rand_lognorm_ms(float(median_s) * 1000.0, sigma, lo_ms, hi_ms) / 1000.0


def _human_stat(kind, ms=0.0):
    """拟人化埋点：累加某类动作的次数与耗时（毫秒），由 _human_stats_tick 汇总。"""
    try:
        _HST["cnt"][kind] = _HST["cnt"].get(kind, 0) + 1
        _HST["ms"][kind] = _HST["ms"].get(kind, 0.0) + float(ms or 0.0)
    except Exception:
        pass


def _human_cfg_text(key, default):
    v = CONFIG.get(key, default)
    try:
        if isinstance(v, (list, tuple)) and len(v) >= 2:
            return "%g~%g" % (float(v[0]), float(v[1]))
        return "%g" % float(v)
    except Exception:
        return str(v)


def _human_summary_text() -> str:
    """拟人化启动摘要（只打一次）：开关/分布 + 各动作时长区间，方便对照日志。"""
    return ("[拟人化] 配置：开关=%s 对数正态=%s 最小按键=%sms 点按=%sms "
            "转身惯性=%sms 枢轴=%sms 过冲反按=%sms×%d%% 松Z延迟=%sms "
            "迟疑=12%%(40~100ms) 静止微调=%s(%sms) 落点抖动=±%spx 攻击鼠标=%s"
            % ("开" if CONFIG.get("human_enabled", True) else "关",
               "开" if CONFIG.get("human_lognorm_enabled", True) else "关",
               _human_cfg_text("human_min_press_ms", 60),
               _human_cfg_text("human_tap_hold_ms", (80, 150)),
               _human_cfg_text("human_turn_follow_ms", (60, 80)),
               _human_cfg_text("human_turn_windup_ms", (30, 50)),
               _human_cfg_text("human_turn_overshoot_tap_ms", 45),
               int(float(CONFIG.get("human_turn_overshoot_prob", 0.3)) * 100),
               _human_cfg_text("human_attack_release_ms", (80, 220)),
               "开" if CONFIG.get("human_idle_micro") else "关",
               _human_cfg_text("human_idle_hold_ms", (60, 80)),
               _human_cfg_text("human_move_target_jitter_px", (0.8, 2.0)),
               "开" if CONFIG.get("attack_mouse_enabled", True) else "关"))


def _human_stats_tick(now=None) -> None:
    """首次调用打启动摘要，之后每 30s 打一行「拟人化 30s 统计」。"""
    now = time.monotonic() if now is None else float(now)
    if _HST["t0"] is None:
        _HST["t0"] = now
        if not _HST["cfg_logged"]:
            _HST["cfg_logged"] = True
            _diag(_human_summary_text())
        return
    if now - float(_HST["t0"]) < 30.0:
        return
    _HST["t0"] = now
    cn, ms = _HST["cnt"], _HST["ms"]
    if not cn:
        return
    labels = (("tap", "点按"), ("turn", "转身"), ("hes", "迟疑"),
              ("zrel", "延迟松手"), ("idle", "静止微调"), ("jit", "落点抖动"))
    parts = []
    for k, name in labels:
        n = cn.get(k, 0)
        if n:
            parts.append("%s×%d(均%.0fms)" % (name, n, ms.get(k, 0.0) / n))
    _diag("[拟人化] 30s：" + (" ".join(parts) if parts else "无动作"))
    _HST["cnt"] = {}
    _HST["ms"] = {}


def _human_rhythm_tick(now=None) -> float:
    """1/f 节奏慢漂移：返回当前节奏因子（乘在时长均值上，1.0=不变）。"""
    if not CONFIG.get("human_rhythm_enabled", False):
        return 1.0
    now = time.monotonic() if now is None else float(now)
    if _RHY["t0"] is None:
        _RHY["t0"] = now
        _RHY["factor"] = 1.0
        return 1.0
    try:
        tau = max(5.0, float(CONFIG.get("human_rhythm_tau_s", 30.0)))
        lo, hi = (float(CONFIG.get("human_rhythm_range", (0.80, 1.25))[0]),
                  float(CONFIG.get("human_rhythm_range", (0.80, 1.25))[1]))
        if hi < lo:
            lo, hi = hi, lo
    except (TypeError, ValueError, IndexError):
        return 1.0
    dt = max(0.01, now - float(_RHY["t0"]))
    _RHY["t0"] = now
    half = 0.5 * (hi - lo)
    f = float(_RHY["factor"])
    # OU：向 1.0 均值回归 + 与时间常数匹配的噪声，再夹回 [lo, hi]
    f += -(f - 1.0) * dt / tau
    f += half * 0.35 * random.gauss(0.0, 1.0) * math.sqrt(dt / tau)
    _RHY["factor"] = min(max(f, lo), hi)
    return float(_RHY["factor"])


def _human_burst_pause(now=None) -> float:
    """爆发-停顿：处于长停顿期返回剩余秒数；否则累计操作数，到阈值按概率
    触发一次长停顿（0.5~3s 右偏）。只应在自然停顿点（迟疑/换目标/到站）调用。"""
    if not CONFIG.get("human_burst_enabled", False):
        return 0.0
    now = time.monotonic() if now is None else float(now)
    pause_until = float(_RHY.get("pause_until") or 0.0)
    if now < pause_until:
        return pause_until - now
    if float(_RHY.get("burst_need") or 0.0) <= 0.0:
        try:
            _bn = CONFIG.get("human_burst_n", (3, 8))
            if isinstance(_bn, (list, tuple)) and len(_bn) >= 2:
                _b_lo, _b_hi = int(_bn[0]), int(_bn[1])
                if _b_hi < _b_lo:
                    _b_lo, _b_hi = _b_hi, _b_lo
                _b_lo = max(1, _b_lo)
                _b_hi = max(_b_lo, _b_hi)
                if _b_hi == _b_lo:
                    _RHY["burst_need"] = _b_lo
                else:
                    _b_med = _lognorm_median_for_mean((_b_lo + _b_hi) / 2.0, 0.35)
                    _RHY["burst_need"] = max(_b_lo, min(_b_hi, int(round(
                        _rand_lognorm_ms(_b_med, 0.35, float(_b_lo), float(_b_hi))))))
            else:
                _RHY["burst_need"] = max(1, int(_bn))
        except Exception:
            _RHY["burst_need"] = 5
    _RHY["burst_n"] = int(_RHY.get("burst_n") or 0) + 1
    if int(_RHY["burst_n"]) < int(_RHY["burst_need"]):
        return 0.0
    _RHY["burst_n"] = 0
    _RHY["burst_need"] = 0
    if random.random() >= float(CONFIG.get("human_burst_prob", 0.65)):
        return 0.0
    try:
        pause = _rand_s(CONFIG.get("human_burst_pause_s", (0.5, 3.0)))
    except Exception:
        pause = 1.0
    _RHY["pause_until"] = now + max(0.0, pause)
    return max(0.0, pause)


def _rand_exgauss_ms(spec, tau_frac=0.45, sigma_frac=0.18) -> float:
    """反应时 ex-Gaussian（返回毫秒）：高斯主体 + 指数长尾（偶尔走神），均值保持区间中点。

    tau = mean·tau_frac 给指数尾，mu = mean − tau（tau_frac<1 保证 mu>0）；
    截断到 spec 的 [lo, hi]（8 次重试后夹取）。
    """
    try:
        lo, hi = float(spec[0]), float(spec[1])
    except (TypeError, ValueError, IndexError):
        return float(_rand_ms(spec)) * 1000.0
    if hi < lo:
        lo, hi = hi, lo
    mean = 0.5 * (lo + hi)
    tau = mean * float(tau_frac)
    mu = max(1e-4, mean - tau)
    sigma = mean * float(sigma_frac)
    for _ in range(8):
        v = random.gauss(mu, sigma) + random.expovariate(1.0 / tau)
        if lo - 1e-9 <= v <= hi + 1e-9:
            return v
    v = random.gauss(mu, sigma) + random.expovariate(1.0 / tau)
    return min(max(v, lo), hi)


def _human_reaction_s(spec) -> float:
    """反应时采样（返回秒）：默认右偏对数正态；human_exgauss_enabled 时走 ex-Gaussian。"""
    if CONFIG.get("human_exgauss_enabled", False):
        try:
            return _rand_exgauss_ms(spec) / 1000.0
        except Exception:
            pass
    return _rand_ms(spec)


def _human_switch_s(spec, n_targets=0) -> float:
    """换目标犹豫（返回秒）：Hick 律（决策时长随候选目标数对数增长）+ ex-Gaussian 兜底。"""
    if (CONFIG.get("human_hick_enabled", False) and n_targets
            and int(n_targets) > 0):
        try:
            a = float(CONFIG.get("human_hick_a_s", 0.12))
            b = float(CONFIG.get("human_hick_b_s", 0.06))
            delay = a + b * math.log2(float(n_targets) + 1.0)
            lo_s, hi_s = float(spec[0]) / 1000.0, float(spec[1]) / 1000.0
            return min(max(delay, min(lo_s, hi_s)), max(lo_s, hi_s))
        except (TypeError, ValueError, IndexError):
            pass
    return _human_reaction_s(spec)


def _human_release_jitter_s() -> float:
    """松键时点固有抖动（手指离开的随意性，返回秒）；human_release_jitter_ms=0 关闭。"""
    if not CONFIG.get("human_enabled", True):
        return 0.0
    spec = CONFIG.get("human_release_jitter_ms", 0)
    if not spec:
        return 0.0
    try:
        if isinstance(spec, (list, tuple)):
            return _rand_ms(spec)
        return max(0.0, float(spec)) / 1000.0
    except (TypeError, ValueError):
        return 0.0


def _human_hold_s(seconds, sigma=0.35, min_s=0.0, max_s=None) -> float:
    """把任意键鼠按住/间隔时长统一成人味时长，保持原均值的右偏分布。

    标量配置也走这里，避免「配置了固定 30/45ms 就绕开对数正态」；有物理安全
    上限的调用方传 max_s，随机化后仍会夹回安全范围。
    """
    base = max(0.0, float(seconds))
    # 1/f 节奏慢漂移（默认关）：只调制均值，采样仍是单次右偏对数正态
    if CONFIG.get("human_rhythm_enabled", False):
        base *= _human_rhythm_tick()
    floor = max(0.0, float(min_s))
    ceiling = None if max_s is None else max(floor, float(max_s))
    if base <= 0.0:
        return floor
    if not CONFIG.get("human_enabled", True):
        value = base
    elif CONFIG.get("human_lognorm_enabled", True):
        sigma = max(0.01, float(sigma))
        median = max(0.001, base) / math.exp(sigma * sigma / 2.0)
        value = _rand_lognorm_s(median, sigma)
    else:
        value = base * random.uniform(0.85, 1.15)
    value = max(floor, value)
    return value if ceiling is None else min(ceiling, value)


def _interruptible_sleep(seconds: float, abort_on_pause: bool = False) -> None:
    """S2: 可中断睡眠——优先走 api.sleep（10ms 粒度），停止标志置位后立刻返回；
    abort_on_pause=True（动作驱动专用）额外监听 F10 暂停与 motion 取消标志。"""
    dur = max(0.0, float(seconds))
    _api = globals().get("api")
    if abort_on_pause:
        end = time.monotonic() + dur
        while True:
            if _api is not None:
                if hasattr(_api, "stop_requested") and _api.stop_requested():
                    return
                if hasattr(_api, "is_paused") and _api.is_paused():
                    return
            _m = globals().get("_FULLMAP_MOTION")
            if _m is not None and callable(getattr(_m, "is_canceled", None)) and _m.is_canceled():
                return
            left = end - time.monotonic()
            if left <= 0.0:
                return
            time.sleep(min(left, 0.01))
    if _api is not None and hasattr(_api, "sleep"):
        _api.sleep(dur)
        return
    time.sleep(dur)


def _poll_sleep():
    """主循环节拍：围绕 poll_interval 右偏抖动，打散固定网格（可被停止信号打断）。"""
    base = max(0.02, float(CONFIG.get("poll_interval", 0.08)))
    _interruptible_sleep(_rand_lognorm_ms(base * 1000.0, 0.10,
                                          base * 700.0, base * 1400.0) / 1000.0)


def _rest_detour_s() -> float:
    """休息点卡住反向找下落点的时长：中位 0.50s 右偏；关闭时退回旧固定 0.45s。"""
    if not (CONFIG["human_enabled"] and CONFIG.get("human_lognorm_enabled", True)):
        return 0.45
    return _rand_lognorm_s(0.50, 0.35, 0.25, 1.0)


def _tap_hold_ms() -> float:
    """拟人化点按：每次按下重新取随机时长，绝不固定成一个数。

    拟人化开启时用 human_tap_hold_ms（默认 80~150ms，衔接更顺）；
    关闭拟人化时退回旧的固定 100~200ms，行为与旧版一致。
    """
    pair = (CONFIG.get("human_tap_hold_ms") if CONFIG.get("human_enabled")
            else (100.0, 200.0))
    try:
        lo, hi = float(pair[0]), float(pair[1])
    except (TypeError, ValueError, IndexError):
        lo, hi = 100.0, 200.0
    if hi < lo:
        lo, hi = hi, lo
    lo, hi = max(1.0, lo), max(1.0, hi)
    if (CONFIG.get("human_enabled")
            and CONFIG.get("human_lognorm_enabled", True) and hi > lo):
        mean_ms = (lo + hi) / 2.0
        if CONFIG.get("human_rhythm_enabled", False):
            mean_ms = min(hi, max(lo, mean_ms * _human_rhythm_tick()))
        med = _lognorm_median_for_mean(mean_ms, 0.35)
        return _rand_lognorm_ms(med, 0.35, lo, hi)
    return random.uniform(lo, hi)


def _tap_key(key: str, label: str = "", hold_ms: float | None = None) -> float:
    """单次点按：down → 随机按住 → up；写日志带上本次按住毫秒数。

    hold_ms=None 时沿用 100~200ms；补跳等场景可传配置里的固定随机区间。
    """
    min_s = (float(CONFIG.get("human_min_press_ms", 60)) / 1000.0
             if CONFIG.get("human_enabled", True) else 0.0)
    if hold_ms is None:
        ms = max(_tap_hold_ms(), min_s * 1000.0)
    elif isinstance(hold_ms, (list, tuple)):
        # 区间在本次调用内一次采样；_rand_ms 返回秒，需 ×1000 统一成毫秒
        if len(hold_ms) == 1:
            ms = _human_hold_s(float(hold_ms[0]) / 1000.0, min_s=min_s) * 1000.0
        else:
            ms = max(_rand_ms(hold_ms) * 1000.0, min_s * 1000.0)
    else:
        ms = _human_hold_s(float(hold_ms) / 1000.0, min_s=min_s) * 1000.0
    try:
        kb.down(key)
        sleep(ms / 1000.0)
    finally:
        try:
            kb.up(key)
        except Exception as exc:
            log(f"松开 {key.upper()} 失败（停止时会兜底释放）：{exc}")
    _diag(f"[拟人化] {label or key.upper()} 按住 {ms:.0f}ms（随机）")
    _human_stat("tap", ms)
    return ms




def _schedule_z_release(state, reason):
    """拟人化松手：目标消失/出范围时晚 80~220ms 再松，期间重新锁定则取消。"""
    if not (CONFIG["human_enabled"] and CONFIG.get("human_lognorm_enabled", True)):
        _z_release(state, reason)
        return
    if not state.get("z_held"):
        _z_release(state, reason)
        return
    if state.get("z_release_due"):
        return                            # 已经在排队，别每帧把到期时间往后推
    delay = _rand_ms(CONFIG.get("human_attack_release_ms", (80, 220)))
    state["z_release_due"] = time.monotonic() + delay
    state["z_release_reason"] = reason
    _diag(f"[拟人化] 延迟松手 {delay*1000:.0f}ms（{reason}）")
    _human_stat("zrel", delay * 1000.0)


def _tick_z_release(state):
    """执行到期的拟人化松手；主循环每轮调用一次。"""
    due = state.get("z_release_due")
    if not due:
        return
    if time.monotonic() < float(due):
        return
    state["z_release_due"] = None
    reason = state.pop("z_release_reason", "")
    _z_release(state, reason)


def _tap_hesitation(label="") -> float:
    """点按方向键后偶尔慢半拍再出手；返回额外等待秒数。

    键盘节奏层（默认关）开启时，优先由 burst-pause 决定：爆发期结束会在
    这里插入一次 0.5~3s 的长停顿（人类连打一阵后会停下看一眼）。
    """
    if not CONFIG["human_enabled"]:
        return 0.0
    burst = _human_burst_pause()
    if burst > 0.0:
        _diag(f"[拟人化] 爆发后长停顿 {burst*1000:.0f}ms"
              + (f"（{label}）" if label else ""))
        _human_stat("hes", burst * 1000.0)
        sleep(burst)
        return burst
    if random.random() >= 0.12:
        return 0.0
    delay = _rand_ms((40, 100))
    _diag(f"[拟人化] 点按后迟疑 {delay*1000:.0f}ms"
          + (f"（{label}）" if label else ""))
    _human_stat("hes", delay * 1000.0)
    sleep(delay)
    return delay


def _release_teleport_key(state, reason=""):
    """松开可能还按着的瞬移键；只在实际按住时发 up，重复调用安全。

    瞬移是单次点按，正常流程在 _do_patrol_teleport 的 finally 里已抬起；
    这里兜底急停/异常时不会把 g 永久留在按下状态。
    """
    if not state.get("tp_g_held"):
        return
    key = str(CONFIG["teleport_key"] or "g")
    try:
        kb.up(key)
        _diag(f"已松开瞬移键 {key}" + (f"（{reason}）" if reason else ""))
    except Exception as exc:
        log(f"松开瞬移键 {key} 失败（停止时会兜底释放）：{exc}")
    finally:
        state["tp_g_held"] = False


def _release_inputs(state, reason="", force_jump: bool = False):
    """停机/接管兜底（T7 零拟人延迟）：先取消非阻塞后台巡路线程，再立即释放全图驱动键、攻击/方向/跳跃/瞬移/定时/吃药键。"""
    _fsm = state.get("fullmap_fsm") if isinstance(state, dict) else None
    if _fsm is not None and hasattr(_fsm, "cancel_async"):
        try:
            _fsm.cancel_async()
        except Exception:
            pass
    _tk_mgr = state.get("_timed_keys") if isinstance(state, dict) else None
    if _tk_mgr is not None and hasattr(_tk_mgr, "release_due"):
        try:
            _tk_mgr.release_due(state, force=True)
        except Exception:
            pass
    for _tk in list((state.get("timed_held") or {}).keys()):
        try:
            kb.up(_tk)
        except Exception:
            pass
    state["timed_held"] = {}
    _z_release(state, reason, immediate=True)
    _dl_release_dirs(state)
    _release_dir(state, reason, immediate=True)
    _release_rest_jump(state, reason)
    _release_teleport_key(state, reason)
    _release_potion(state, reason)
    # P1-B3: 同步释放全图 MotionDriver 持键；跳跃键仅在已知被按住或显式强松（停机/首次接管）时补发 up，
    # 避免待机/F10 暂停/测谎抑制期间按 12~25Hz 持续空发 kb.up(jump_key) 干扰人工操作。
    _motion = globals().get("_FULLMAP_MOTION")
    _driver = getattr(_motion, "driver", None)
    _jkey = str(getattr(_motion, "jump_key", None)
                or CONFIG.get("jump_key") or "alt").strip().lower()
    _jkey_in_driver = False
    if _driver is not None and hasattr(_driver, "held_keys"):
        try:
            _jkey_in_driver = _jkey in {str(k).strip().lower() for k in _driver.held_keys()}
        except Exception:
            _jkey_in_driver = False
    _released_driver = []
    if _driver is not None and hasattr(_driver, "release_held"):
        try:
            _released_driver = _driver.release_held() or []
        except Exception:
            pass
    _jkey_already_up = _jkey in {str(k).strip().lower() for k in _released_driver}
    if _jkey and (force_jump or (_jkey_in_driver and not _jkey_already_up)):
        try:
            kb.up(_jkey)
        except Exception:
            pass


def _mm_diag_text(mm) -> str:
    """把宿主发布的黄菱形丢失诊断（哪条判据没过）拼进同一条日志。"""
    diag = getattr(mm, "diag", None) or {}
    if not diag:
        return ""
    best = diag.get("best") or {}
    if best:
        return (f"；诊断：黄斑 {diag.get('color_components', 0)} 个，最强候选 "
                f"{best.get('w')}×{best.get('h')} area={best.get('area')} "
                f"extent={best.get('extent')} 顶点={best.get('vertices')} "
                f"白心={'是' if best.get('white_core') else '否'}，未通过="
                f"{'/'.join(best.get('fails') or ['无'])}")
    return (f"；诊断：区域 {diag.get('zone')} 内没有黄色连通域"
            f"（面积允许 {diag.get('area_min')}~{diag.get('area_max')}）")


def _jitter_duration(base_s: float, pct: float = 0.15) -> float:
    """基准时长 ±pct 的随机实际时长（秒），最小 1s；每次调用重新随机。

    拟人化开启时按右偏对数正态采样，且**中位数=基准**（不是均值）：多数时候
    略短于基准、偶尔明显拖长，和人类「歇一会儿」的时长分布一致；关闭时均匀。
    """
    base = max(1.0, float(base_s))
    pct = max(0.0, min(0.9, float(pct)))
    lo, hi = base * (1.0 - pct), base * (1.0 + pct)
    if hi <= lo:
        return base
    if not (CONFIG.get("human_enabled", True)
            and CONFIG.get("human_lognorm_enabled", True)):
        return max(1.0, random.uniform(lo, hi))
    return max(1.0, _rand_lognorm_s(base, 0.35, lo, hi))


def _rest_conf(settings):
    """休息点配置：界面设置优先，回落到 CONFIG。"""
    enabled = settings.get("rest_enabled", CONFIG["rest_enabled"])
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() in ("1", "true", "yes", "on")
    point = settings.get("rest_point")
    if not isinstance(point, dict):
        point = CONFIG["rest_point"]

    def _num(key, lo, hi):
        try:
            return max(lo, min(hi, float(settings.get(key, CONFIG[key]))))
        except (TypeError, ValueError):
            return float(CONFIG[key])

    return (bool(enabled), point,
            _num("rest_grind_s", 1.0, 86400.0),
            _num("rest_rest_s", 1.0, 86400.0),
            _num("rest_arrive_px", 0.5, 200.0),
            _num("rest_radius_px", 0.5, 100.0),
            _num("rest_jump_start_px", 0.0, 1000.0),
            _num("rest_jitter_pct", 0.0, 0.9))


def _rest_offsets(mm, target):
    """当前角色相对休息点的误差 (dx, dy)；坐标/角色不可用时返回 None。"""
    if mm is None or getattr(mm, "me", None) is None or target is None:
        return None
    me = mm.me
    return (float(me["cx"]) - float(target[0]),
            float(me["cy"]) - float(target[1]))


def _log_keep_lock(state, near_pct, margin) -> None:
    """锁定迟滞的限频日志：每 2 秒最多一条。"""
    now = time.monotonic()
    if now - float(state.get("atk_keep_log_at", 0.0)) < 2.0:
        return
    state["atk_keep_log_at"] = now
    _diag(f"[攻击] 保持锁定（新目标仅近 {near_pct:.0f}%，"
        f"阈值 {margin * 100:.0f}%）")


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
        import threading as _th
        self._lock = _th.RLock()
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

    @staticmethod
    def _should_abort_input() -> bool:
        _api = globals().get("api")
        if _api is not None:
            if hasattr(_api, "stop_requested") and _api.stop_requested():
                return True
            if hasattr(_api, "is_paused") and _api.is_paused():
                return True
        _m = globals().get("_FULLMAP_MOTION")
        if _m is not None and callable(getattr(_m, "is_canceled", None)) and _m.is_canceled():
            return True
        return False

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
        with self._lock:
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
        with self._lock:
            self._span_close()
            self._span_open = (time.monotonic(), d)

    def _span_close(self) -> None:
        with self._lock:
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
        with self._lock:
            self._span_close()
            self._held = None

    def arm_resume(self, window_s: float = 0.8) -> None:
        """到台续跑：接下来 window_s 内从静止起步用短反应延迟（fullmap_resume_start_ms）。"""
        self._resume_until = time.monotonic() + max(0.0, float(window_s))

    def held_keys(self):
        """当前物理按住中的键列表（收尾强松只针对真实按住的键）。"""
        with self._lock:
            return list(self._down)

    def release_held(self):
        """强松全部按住中的键：逐个补发 up，返回已释放的键列表。"""
        released = []
        with self._lock:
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
            with self._lock:
                if self._should_abort_input():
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
        with self._lock:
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

    def _turn(self, new_key, react: bool = True) -> bool:
        """方向反转的拟人过渡：惯性走一点 → 收脚 →（偶尔反点）→ 枢轴间隔。

        返回 True 表示可以安全按下 new_key；若旧方向释放失败或被中断则返回 False，
        防止新旧方向键同时按下。
        """
        with self._lock:
            old = self._held
        if old == new_key or new_key not in ("left", "right"):
            return True
        if self._should_abort_input():
            return False
        if not self._human:
            # 拟人化关闭：换向仍要先松旧方向键，不能左右同按
            if old in ("left", "right"):
                with self._lock:
                    if self._held == old or old in self._down:
                        try:
                            kb.up(old)
                        except Exception:
                            return False
                        self._down.discard(old)
                        self._span_close()
                        if self._held == old:
                            self._held = None
            return not self._should_abort_input()
        if old is None:
            if not react:
                return True          # #11 占空比续按/连续脉冲：跳过起步反应延迟
            # 落地/到台续跑窗口内（arm_resume）用短反应延迟；新任务起步仍用完整起步延迟
            if time.monotonic() < float(getattr(self, "_resume_until", 0.0)):
                _interruptible_sleep(self._ms("fullmap_resume_start_ms", 0.05), abort_on_pause=True)
            else:
                _interruptible_sleep(self._ms("human_move_start_ms", 0.16), abort_on_pause=True)
            return not self._should_abort_input()
        if old not in ("left", "right"):
            return True
        try:
            _interruptible_sleep(self._ms("human_turn_follow_ms", 0.10), abort_on_pause=True)   # 人还在往前走
            with self._lock:
                if self._held == old or old in self._down:
                    kb.up(old)
                    self._down.discard(old)
                    if self._held == old:
                        self._held = None
                    self._span_close()
            if self._should_abort_input():
                return False
            if random.random() < float(CONFIG.get("human_turn_overshoot_prob", 0.0)):
                ovs_s = max(0.0, float(CONFIG.get("human_turn_overshoot_tap_ms", 45)) / 1000.0)
                if ovs_s > 0.0 and not self._should_abort_input():
                    _ovs_down = False
                    try:
                        with self._lock:
                            if not self._should_abort_input():
                                kb.down(old)
                                self._down.add(old)
                                _ovs_down = True
                        if _ovs_down:
                            _interruptible_sleep(ovs_s, abort_on_pause=True)
                    finally:
                        if _ovs_down:
                            with self._lock:
                                try:
                                    kb.up(old)
                                finally:
                                    self._down.discard(old)
            if self._should_abort_input():
                return False
            _interruptible_sleep(self._ms("human_turn_windup_ms", 0.05), abort_on_pause=True)   # 收脚到转向的间隔
            return not self._should_abort_input()
        except Exception:
            return False

    def key_down(self, key, react: bool = True):
        self._sync_config()
        if self._should_abort_input():
            return
        try:
            if not self._turn(key, react=react):
                return
            with self._lock:
                if self._should_abort_input():
                    return
                kb.down(key)
                self._down.add(key)
                if key in ("left", "right"):
                    self._held = key
                    self._span_start(key)
        except Exception:
            pass

    def key_up(self, key):
        with self._lock:
            try:
                kb.up(key)
            except Exception:
                pass
            finally:
                self._down.discard(key)
                if key in ("left", "right"):
                    self._span_close()
                if self._held == key:
                    self._held = None

    def tap(self, key, duration):
        """按住 tap：时长右偏抖动 + 最短按住下限，方向键同样走转身过渡。"""
        self._sync_config()
        if self._should_abort_input():
            return
        dur = max(0.0, float(duration))
        dur = _human_hold_s(
            dur, min_s=self._min_press() if self._human else 0.0)
        pressed = False
        try:
            if not self._turn(key):
                return
            with self._lock:
                if self._should_abort_input():
                    return
                kb.down(key)
                self._down.add(key)
                if key in ("left", "right"):
                    self._held = key
                    self._span_start(key)
                pressed = True
            _interruptible_sleep(dur, abort_on_pause=True)
        finally:
            if pressed:
                with self._lock:
                    if key in ("left", "right"):
                        self._span_close()
                    if self._held == key:
                        self._held = None
                    try:
                        kb.up(key)
                    except Exception:
                        pass
                    finally:
                        self._down.discard(key)


def _fullmap_filter_action_types(graph, allow_jump_grab: bool,
                                 allow_rope_jump: bool,
                                 allow_long_drop: bool):
    """按动作类型总开关过滤 PlatformGraph 的边（委派给 fullmap_p9 模块）。"""
    try:
        from fullmap_p9 import filter_action_types as _p9_filter
        return _p9_filter(graph, allow_jump_grab, allow_rope_jump, allow_long_drop)
    except Exception:
        return graph


def _fullmap_log(msg: str) -> None:
    """全图巡路分级日志：默认只保留关键信息（告警/异常/失败/三级恢复/闭环/遍历完成），
    过滤常规巡路刷屏明细；界面勾选「详细日志」或设 fullmap_verbose_log=True 时全量输出。"""
    if not msg:
        return
    if not bool(CONFIG.get("fullmap_verbose_log", False)):
        s = str(msg)
        if (s.startswith("· [")
                or s.startswith("[全图·阶段] ")
                or s.startswith("[P9·状态] ")
                or s.startswith("▶ 执行 ")
                or s.startswith("[全图·路径] ")
                or s.startswith("[全图·巡路] ✔ 到达 ")
                or s.startswith("⚔️ [攻击优先中断]")
                or s.startswith("[全图·恢复] 第一级")
                or s.startswith("[全图·恢复] 第二级")):
            return
    log(msg)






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




def _log_once(state, key, text):
    """同一类提示只在状态变化时打印一次，避免刷屏。"""
    if state.get(key) == text:
        return
    state[key] = text
    log(text)


def _dl_idle_wait_eff(base_s):
    """无怪切层阈值：拟人化开启时按右偏对数正态浮动，避免每次都卡在 5.000s。"""
    if not CONFIG.get("human_enabled", False):
        return float(base_s)
    return float(base_s) * _rand_s(
        CONFIG.get("dual_layer_idle_jitter", (0.8, 1.2)), 1.0)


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


def _ml_level_of(me_cy, levels):
    for lv in levels or []:
        if float(lv["y_min"]) <= me_cy < float(lv["y_max"]):
            return int(lv["id"])
    return None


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


def _rand_uniform(range_pair):
    """返回 [a, b] 之间的随机浮点数。

    只用于**位置抖动（±px）/ 概率 / 相位**这类本来就该均匀的量；
    任何「时长」都不要用它，改用 _rand_s（右偏对数正态）。
    """
    try:
        a, b = float(range_pair[0]), float(range_pair[1])
        return random.uniform(min(a, b), max(a, b))
    except (TypeError, IndexError, ValueError):
        return 0.5
