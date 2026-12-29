# -*- coding: utf-8 -*-
"""demo_follow_me 主迴圈與啟動入口。"""



def main():
    _scr_api = globals().get("screen")
    if _scr_api is not None:
        try:
            _scr_info = _scr_api.info()
            if _scr_info.get("mode") == "window":
                _hint = (f"抓屏源=窗口（被遮挡也能抓）：{_scr_info.get('title', '')} "
                         f"hwnd=0x{int(_scr_info.get('hwnd') or 0):X} "
                         f"客户区={_scr_info.get('client')}")
            else:
                _hint = f"抓屏源=屏幕区域：{_scr_info.get('rect')}"
            if _scr_info.get("error"):
                _hint += f"；当前不可用：{_scr_info['error']}"
            _diag(_hint)
        except Exception as exc:
            log(f"抓屏源信息读取失败（按屏幕区域抓取）：{exc}")
    notify_desc = ("旧版微信提醒(notify_enabled)=开" if CONFIG["notify_enabled"]
                   else "旧版微信提醒(notify_enabled)=关")
    _me_zone0 = _zone_of("me")
    if CONFIG["normal_enable"]:
        log(f"启动：平台挂机（模式={CONFIG['grind_mode']}） 攻击键={ATTACK_KEY.upper()} "
            f"群攻={'开(群体键=' + GROUP_ATTACK_KEY.upper() + ',横向=' + str(GROUP_ATTACK_RANGE) + 'px)' if GROUP_ATTACK_ENABLED else '关(单体)'} "
            f"{REALME}→{MONSTER} 外扩 上{ATTACK_RANGE['up']}/下{ATTACK_RANGE['down']}/"
            f"前方{ATTACK_RANGE['forward']}px {notify_desc}")
        _diag(f"拟人化={'开' if CONFIG['human_enabled'] else '关'}，"
              f"平滑={CONFIG['smooth_frames']}帧，松键迟滞={CONFIG['z_release_frames']}帧（区间内随机），"
              f"按键配置={'key_config.json' if _KEY_CONFIG_PATH else '内置默认值'}")
        _diag(f"{REALME} 丢失兜底={'开' if CONFIG['realme_fallback_enabled'] else '关'}"
              f"（记忆 {CONFIG['realme_memory_ttl_s']:g}s、黄菱形位移阈值 "
              f"{CONFIG['realme_memory_max_me_px']:g}px；菱形反推="
              f"{'开' if CONFIG['realme_diamond_infer'] else '关'}"
              f"（比例{'在线标定' if not (CONFIG.get('realme_diamond_scale') or 0) else format(float(CONFIG['realme_diamond_scale']), 'g')}，"
              f"兜底 {CONFIG['realme_diamond_scale_fallback']:g}px/px）；攻击 conf≥"
              f"{CONFIG['realme_attack_min_conf']:.2f}；滞回 进入"
              f"{CONFIG['realme_switch_enter_frames']}帧/恢复"
              f"{CONFIG['realme_switch_exit_frames']}帧；跨帧续接"
              f"{CONFIG['realme_hold_frames']}帧）")
        _diag(f"{REALME} 空间先验=开（门 ±{_RP_GATE_X:.0f}/±{_RP_GATE_Y:.0f}px，"
              f"启动 {_RP_BOOT_FRAMES} 帧建锚，远处候选连续 "
              f"{_RP_REANCHOR_FRAMES} 帧重锚；不修改配置）")
        _diag("定时按键槽位：" + "；".join(
            f"#{i + 1} {'开' if s['enabled'] else '关'} {s['key']} "
            f"按住{s['hold'] * 1000:.0f}ms±{CONFIG['timed_hold_jitter_pct'] * 100:.0f}%"
            f" 每{s['interval']:g}s"
            for i, s in enumerate(CONFIG["timed_keys"])))
        _diag(
            f"[吃药] 自动吃药={'开' if CONFIG.get('potion_enabled') else '关'}；"
            f"加血键={str(CONFIG.get('heal_key') or '').upper() or '未设置'}"
            f" 血量<{CONFIG.get('hp_potion_pct', 0)}%；"
            f"加蓝键={str(CONFIG.get('mana_key') or '').upper() or '未设置'}"
            f" 蓝量<{CONFIG.get('mp_potion_pct', 0)}%（0=关闭）；"
            f"OCR 状态={_vital_state_path()}（过期 "
            f"{float(CONFIG.get('potion_state_max_age_s', 3.0)):g}s 不按）")
        if _me_zone0 is None:
            log("小地图区域=未绘制 → 平台挂机无法定位角色：请先画这块区域")
    else:
        log("启动：仅 jc（UM 驱动）+ 提醒/录像（normal_enable=False）：不攻击、不移动")
    log(f"jc：UM 驱动（in_minigame && game_type=shapes） "
        f"提醒={'开' if CONFIG['jc_alert_enabled'] else '关'} "
        f"录像={'开' if CONFIG.get('jc_rec_enabled', True) else '关'} "
        f"shapes 结束等待{CONFIG.get('jc_result_esc_delay_s', 4.5)}s后按ESC="
        f"{'开' if CONFIG.get('jc_result_esc_enabled', True) else '关'} "
        f"企业微信={'已配置' if _jc_webhook_info().get('url') else '未配置'}")
    _diag(f"卷轴提醒：{JZ} 出现 → 企业微信「{CONFIG.get('jz_alert_text', '出卷轴了！')}」，"
          f"连续出现只提醒一次，最小间隔 {CONFIG.get('jz_alert_cooldown_s', 30.0):g}s，"
          f"conf≥{CONFIG.get('jz_alert_min_conf', MIN_CONF):.2f}")
    _diag(f"UM 状态文件：{_um_state_path() or '未注入'}；超过 "
          f"{CONFIG['jc_um_max_age_s']:g}s 未更新算断线；shapes 超过 "
          f"{CONFIG['jc_um_shapes_max_s']:g}s 未结束则强制收尾（ESC → 恢复挂机）")
    _diag(f"jc 录像：目录 {CONFIG['jc_rec_dir']}，{CONFIG['jc_rec_fps']:g}fps，"
          f"按完 ESC 收尾，上限 {CONFIG['jc_rec_max_s']:g}s / "
          f"{CONFIG['jc_rec_max_mb']:g}MB")
    _diag("脚本停止通知：webhook="
          f"{'已配置' if _jc_webhook_info().get('url') else '未配置→不会发送'}")
    _diag("分域检测：小地图区域→纯 CV 黄菱形/红圆/橙圆；外层→monster*/realme；"
          "jc 状态→读 um_state.json")
    _check_region_scale()
    state = {"zone": "", "alert_at": {}, "converged": False, "next_try": 0.0,
             "lost_since": {}, "z_held": False, "vert_ok": None,
             "vert_fail": 0, "vert_last_seq": None, "dir_held": None,
             "attack_ok": None, "probe_seq": None, "probe": None,
             "hist": [], "gen": 0, "vote_seq": None, "vote_n": 0,
             "resume_logged": False,
             # realme 来源滞回：状态机 / 连续命中与丢失帧数 / 识别帧去重
             "realme_state": "truth", "realme_hit_run": 0,
             "realme_miss_run": 0, "realme_hyst_seq": None,
             # 平台连续按住：当前方向 / 本帧 seq / 上帧位置与时间 / 卡住时间窗 / 跳后等待
             "plat_dir": None, "plat_seq": None,
             "plat_me": None, "plat_me_at": 0.0,
             "plat_stuck_t0": None, "plat_stuck_dist": 0.0,
             "plat_wait_after_jump": False, "plat_jump_seq": None,
             # 平台巡逻瞬移接近：下次可触发时间 / 待验证的瞬移 / 失败退避 / g 是否按住
             "patrol_tp_next_at": 0.0, "patrol_tp_pending": None,
             "patrol_tp_block_until": 0.0, "patrol_tp_last_seq": None,
             "tp_g_held": False,
             # 巡逻目标锁定 / 切换迟滞 / 补跳放弃黑名单 / 补跳收益统计
             "patrol_lock": None, "patrol_new": None, "patrol_skip": [],
             "patrol_frame_key": None, "patrol_move_jump_next": 0.0,
             "jump_state": {},
             "mm_seq_seen": None, "mm_seq_at": 0.0,
             # 新增：锚点锁定 / 可疑帧 / 按 Z 确认 / 速度估计 / 停滞看门狗
             "anchor_ref": None, "suspect_n": 0,
             "ready_n": 0, "ready_seq": None,
             "speed_est": None,
             "last_seq": None, "last_seq_at": 0.0, "stale_logged": False,
             # jc 完全由 UnifiedMonitor 驱动：shapes 回合 + 抑制 + ESC/录像
             "um_jc_active": False, "um_jc_started_at": 0.0,
             "um_jc_round_key": None, "um_jc_alert_key": None,
             "um_jc_esc_key": None, "um_jc_timed_out": False,
             "um_jc_force_hold": False, "um_jc_force_key": None,
             "um_jc_end_at": 0.0, "um_jc_last_log": 0.0,
             "um_jc_offline_at": None,
             "jc_suppress": False,
             # UM 鼠标跟随：已处理的最新 seq / 点击 id / 本局预热 / 时延统计
             "um_mouse_seq": None, "um_mouse_click_id": 0,
             "um_mouse_round": None, "um_mouse_err_at": 0.0,
             "um_mouse_lat_n": 0, "um_mouse_lat_sum": 0.0,
             "um_mouse_lat_max": 0.0, "um_mouse_lat_log_at": 0.0,
             # jc 录像：本段开录时间 / 是否已请求收尾（ESC / UM 断线 / 超时）
             "jc_rec_started_at": 0.0, "jc_rec_stopped": False,
             # me 位置区域过滤：本帧被过滤掉的 me 个数、是否已就该状态打过日志
             "me_zone_active": False, "me_zone_missing": False,
             "me_zone_dropped": 0, "me_zone_logged": False,
             # 卷轴提醒：连续出现去重 + 最小提醒间隔
             "jz_active": False, "jz_absent": 0, "jz_last_alert": 0.0,
             # 长时间离开挂机区域提醒：离开起始时间 / 本段是否已提醒 / 回到区内起始时间
             "away_since": None, "away_alerted": False, "away_inside_since": None,
             # 停手看门狗：上次按攻击键 / 上次拿到有效识别 / 本段是否已提醒
             "last_attack_at": None, "last_snap_ok_at": None,
             "attack_stall_alerted": False}
    # 定时槽位整组关闭时，poll() 立即返回，行为和以前完全一致
    timed = _TimedKeys(CONFIG["timed_keys"], ATTACK_KEY)
    reconnect = None
    reconnect_live = {"snap": None, "mm": None}
    if CONFIG.get("reconnect_enabled"):
        try:
            from reconnect_fsm import ReconnectController

            def _reconnect_map_ready():
                snap = reconnect_live.get("snap")
                mm = reconnect_live.get("mm")
                if snap is None or mm is None or getattr(mm, "me", None) is None:
                    return False
                return any(
                    str(getattr(d, "name", "") or "").lower().startswith(REALME)
                    and float(getattr(d, "conf", 0.0) or 0.0) >= MIN_CONF
                    for d in (getattr(snap, "detections", None) or ()))

            template_dir = str(CONFIG.get("reconnect_template_dir") or "").strip()
            if not template_dir:
                base = (os.path.dirname(_KEY_CONFIG_PATH) if _KEY_CONFIG_PATH
                        else os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
                template_dir = os.path.join(base, "reconnect_templates")
            grabber = getattr(_scr_api, "grab_recognized", None) if _scr_api else None

            def _reconnect_frame_origin():
                info = _scr_api.info() if _scr_api else {}
                client = info.get("client")
                roi = _scr_api.recognized_rect() if _scr_api else None
                if info.get("mode") == "window" and client and roi:
                    return int(roi[0]) - int(client[0]), int(roi[1]) - int(client[1])
                return (0, 0)

            def _reconnect_release(reason):
                _release_inputs(state, reason)
                motion = globals().get("_FULLMAP_MOTION")
                driver = getattr(motion, "driver", None)
                if driver is not None and hasattr(driver, "_held"):
                    driver._held = None

            reconnect = ReconnectController(
                CONFIG, kb, ms, grabber or (lambda: None),
                _reconnect_release, log,
                map_ready=_reconnect_map_ready, frame_origin=_reconnect_frame_origin,
                sleep_fn=sleep)
        except Exception as exc:
            log(f"[重连] 初始化失败，本次不自动重连：{type(exc).__name__}: {exc}")
    try:
        while True:
            # 优雅停止：F12 / 停止按钮后置位，尽快跳出主循环，让 finally 释放键鼠并关 COM4
            _api = globals().get("api")
            if _api is not None and _api.stop_requested():
                raise SystemExit(0)
            # H7: 人工抢权（F10 暂停切换）同步到 combat_external_hold，立即让出控制权并松键清锁
            _ext_hold = bool(_api is not None and hasattr(_api, "is_paused")
                             and _api.is_paused())
            state["combat_external_hold"] = _ext_hold
            if _ext_hold:
                timed.release_due(state, force=True)
                _release_inputs(state, "F10 人工抢权暂停")
                _hard_release_move_keys(state, "F10 人工抢权暂停")
                _reset_transient_combat_and_motion_state(state)
                state.pop("realme_still_since", None)
                state.pop("realme_still_pos", None)
                state.pop("ml_still_deadline", None)
                if "_patrol_clear_lock" in globals():
                    try:
                        _patrol_clear_lock(state)
                    except Exception:
                        pass
                _poll_sleep()
                continue
            # S1: 物理串口正在自动重连/链路暂不可用时暂停挂机并同步清空软件侧按键持有态，
            # 防止重连成功后底层下发全零帧而软件状态仍误以为键按着。
            if _api is not None and hasattr(_api, "link_ok") and not _api.link_ok():
                _now_lk = time.monotonic()
                if _now_lk - float(state.get("_serial_link_warn_at") or 0.0) >= 3.0:
                    state["_serial_link_warn_at"] = _now_lk
                    log("⚠️ [串口] 物理输出链路重连中/暂不可用，暂停挂机并清空按键状态")
                try:
                    timed.release_due(state, force=True)
                except Exception:
                    pass
                try:
                    _release_inputs(state, "物理串口重连中暂停")
                    _hard_release_move_keys(state, "物理串口重连中暂停")
                except Exception:
                    pass
                _reset_transient_combat_and_motion_state(state)
                state.pop("realme_still_since", None)
                state.pop("realme_still_pos", None)
                state.pop("ml_still_deadline", None)
                _poll_sleep()
                continue
            # jc 完全由 UnifiedMonitor 驱动：先判测谎状态，测谎期间不抓快照、不做识别
            _um_jc_tick(state)
            # UM 鼠标目标：只取最新一帧，脚本自己用物理输出发送（桥接不发串口）
            _um_mouse_tick(state)
            # 拟人化延迟松手：目标消失/出范围后晚一点再抬攻击键
            _tick_z_release(state)
            # 定时键到点松手：放在循环最顶部，任何分支 continue 都不会漏抬
            timed.release_due(state)

            # UM 测谎中（jc_suppress）：识别与挂机全部暂停，只转发上面的 UM 鼠标数据。
            # 不抓快照、不做卷轴提醒、不跑休息点/攻击/移动/瞬移；
            # shapes 结束按完 ESC 后抑制解除，下一帧自动恢复识别与挂机。
            if state.get("jc_suppress"):
                timed.release_due(state, force=True)
                _release_inputs(state, "UM 测谎中，识别与挂机暂停")
                _reset_jump_state(state, "UM 测谎中")
                _reset_transient_combat_and_motion_state(state, reset_attack_stall=False)
                state.pop("realme_still_since", None)
                state.pop("realme_still_pos", None)
                state.pop("ml_still_deadline", None)
                # 测谎小游戏不是挂机场景，跨场景不累计离区时长
                state["away_since"] = None
                state["away_alerted"] = False
                state["away_inside_since"] = None
                # 看门狗：测谎一直不结束时也能在 1 分钟后报“卡在测谎抑制”
                _attack_stall_tick(state, None, None, state.get("active_mode"))
                _poll_sleep()
                continue

            snap = _snapshot()
            mm = _minimap_snapshot()
            _now_cap = time.monotonic()
            state["_latest_snap_mono"] = (
                (_now_cap - max(0.0, float(getattr(snap, "age_ms", 0.0) or 0.0)) / 1000.0)
                if snap is not None else None
            )
            _mm_mono = getattr(mm, "mono_ts", None) if mm is not None else None
            state["_latest_mm_mono"] = (
                float(_mm_mono) if _mm_mono is not None else (
                    (_now_cap - max(0.0, float(getattr(mm, "age_ms", 0.0) or 0.0)) / 1000.0)
                    if mm is not None else None
                )
            )
            reconnect_live["snap"] = snap
            reconnect_live["mm"] = mm
            if reconnect is not None and reconnect.tick():
                timed.release_due(state, force=True)
                _release_inputs(state, "断线重连接管：停止战斗/巡路")
                _reset_jump_state(state, "断线重连接管")
                _reset_transient_combat_and_motion_state(state)
                state.pop("realme_still_since", None)
                state.pop("realme_still_pos", None)
                state.pop("ml_still_deadline", None)
                state["away_since"] = None
                state["away_alerted"] = False
                state["away_inside_since"] = None
                _poll_sleep()
                continue
            # 卷轴提醒：外层 YOLO 的 jz* → 企业微信（连续出现只提醒一次）
            _jz_alert_scan(snap, state)

            # normal_enable=False 时只保留上面的 jc / 提醒 / 录像：
            # 首次切到关闭时立即释放全部按键并清空瞬态，避免热重载关闭后卡键。
            if not CONFIG["normal_enable"]:
                if not state.get("_normal_disabled_released"):
                    state["_normal_disabled_released"] = True
                    timed.release_due(state, force=True)
                    _release_inputs(state, "挂机总开关关闭")
                    _reset_transient_combat_and_motion_state(state)
                    try:
                        kb.release_all_keys()
                    except Exception:
                        pass
                state.pop("realme_still_since", None)
                state.pop("realme_still_pos", None)
                state.pop("ml_still_deadline", None)
                # 挂机整体关闭时不累计离区时长
                state["away_since"] = None
                state["away_alerted"] = False
                state["away_inside_since"] = None
                _poll_sleep()
                continue
            state["_normal_disabled_released"] = False

            # 自动吃药：按宿主 OCR 发布的最新血条/蓝条百分比，低于阈值按加血/加蓝键
            _potion_tick(state)

            now = time.monotonic()

            # ---- 新挂机控制器：平台挂机 / 全图巡路（me/T follow-me 已移除） ---- #
            # realme 静止看门狗：小地图上连续 60s 不动 → 停止脚本
            # 全图巡路模式：黄点贴住小地图边缘时，位移被夹住不代表角色静止，
            # 跳过累计（1C 修复，只作用于 patrol，老模式行为不变）。
            if not (str(CONFIG.get("grind_mode") or "platform") == "patrol"
                    and _fullmap_dot_saturated(mm)):
                _realme_still_watchdog(state, mm, now)
            settings = mm.settings if mm is not None else {}
            # 模式以 key_config.json 的 grind_mode 为唯一真相来源；不再读
            # minimap_state.json 的 settings.mode（它只是小地图快照里的副本，
            # 可能滞后于下拉框，导致 UI 显示 platform 而实际跑 dual_layer）。
            mode = str(CONFIG.get("grind_mode") or "platform")

            # 模式或小地图/安全区配置变化时，先释放旧输入并复位双层运行状态。
            # 绳子配置及其几何判定不在本次签名中，保持原有行为。
            previous_mode = state.get("active_mode")
            mode_changed = previous_mode is not None and previous_mode != mode
            config_changed = False
            if mm is not None:
                config_sig = (tuple(mm.zone or ()),
                              repr(settings.get("safe_zones") or []),
                              repr(settings.get("rope_lines") or []),
                              repr(settings.get("teleport_points") or []))
                previous_sig = state.get("dual_config_sig")
                config_changed = (previous_sig is not None and previous_sig != config_sig
                                  and (mode in ("dual_layer", "multi_layer")
                                       or previous_mode in ("dual_layer", "multi_layer")))
                state["dual_config_sig"] = config_sig
            if mode_changed or config_changed:
                reason = (f"挂机模式切换：{previous_mode} → {mode}" if mode_changed
                          else "小地图区域或安全区配置变化")
                _reset_dual_layer_runtime(state, reason)
                # 模式/区域变了，离区计时按新判据重新开始
                state["away_since"] = None
                state["away_alerted"] = False
                state["away_inside_since"] = None
            state["active_mode"] = mode
            # 小地图帧率需求：爬绳/切层 30Hz、走位 15Hz、站桩 10Hz、jc 2Hz
            _publish_minimap_demand(state, _minimap_demand_hz(state, mode))
            # 停手看门狗：超过阈值没攻击就日志 + 企业微信提醒（只提醒，不恢复）
            # 全图巡路阶段1 不攻击，跳过提醒避免误报。
            if mode != "patrol":
                _attack_stall_tick(state, snap, mm, mode)

            # === 全局安全区门控（仅双层挂机启用）===
            # 安全区是双层挂机的专属配置；平台挂机/巡逻/全图巡路若也套用，
            # 平台中心不在安全区里时会被一直判「越界」拉走，表现为平台巡逻出圈。
            safe_zones = settings.get("safe_zones") if isinstance(settings, dict) else None
            if mode not in ("dual_layer", "multi_layer"):
                safe_zones = None
                # 从双层挂机切过来时，解除残留的安全区拉回状态，避免方向键卡住
                if state.get("safety_returning"):
                    _release_inputs(state, "非双层挂机模式，解除安全区拉回")
                    state["safety_returning"] = False
                    state["safety_pull_dir"] = None
                    state["safety_sync_at"] = None
                state["safety_pull_until"] = 0.0
                state["safety_pull_block_dir"] = None
            # 启动诊断：第一帧打印 safe_zones 状态（只打一次）
            if not state.get("safety_logged"):
                state["safety_logged"] = True
                if safe_zones:
                    log(f"[安全区] 门控已启用：收到 {len(safe_zones)} 个安全区（mode={mode}），每帧检查黄菱形 X")
                elif mode not in ("dual_layer", "multi_layer"):
                    _diag(f"[安全区] 门控未启用：安全区仅双层/多层挂机生效（mode={mode}），不限制黄菱形位置")
                else:
                    _diag(f"[安全区] 门控未启用：safe_zones 为空或未传入（mode={mode}），不限制黄菱形位置")
            # 双层挂机：角色在绳子上时 X 由绳子决定，暂停安全区 X 门控
            # （否则一越界就松掉 up 键，角色直接从绳子上掉下去）
            _on_rope_now = False
            if mode in ("dual_layer", "multi_layer") and mm is not None and mm.me is not None:
                try:
                    _mh = float(mm.me.get("h") or 6.0)
                    _mcx = float(mm.me.get("cx"))
                    _mcy = float(mm.me.get("cy"))
                    for _r in _dl_rope_list(settings):
                        _m = _dl_rope_metrics(_r)
                        if _m is None:
                            continue
                        # 在绳子上 = Y 有重叠 + X 对齐任意一根绳子
                        if ((_mcy + _mh / 2.0 >= _m["top"])
                                and (_mcy - _mh / 2.0 <= _m["bot"])
                                and abs(_mcx - _m["x"]) <= 4.0):
                            _on_rope_now = True
                            break
                except (KeyError, TypeError, ValueError):
                    _on_rope_now = False
            # 长时间离开挂机区域（容错圈 / 安全区）→ 企业微信提醒一次，回区后重新计时
            # 全图巡路阶段1 没有平台中心/安全区概念，跳过该提醒。
            if mode != "patrol":
                _away_alert_tick(state, mm, settings, mode, now, _on_rope_now)
            # 真在爬绳 / 抓绳锁存 / 几何上压在绳上，都跳过安全区 X 门控：
            # 绳上左右键无效，硬按会被卡在绳顶或绳底。几何判定已收紧到 ±4px。
            _rope_exempt = (bool(state.get("dl_on_rope"))
                            or bool(state.get("dl_climb_latched"))
                            or _on_rope_now)
            if safe_zones and mm is not None and mm.me is not None and not _rope_exempt:
                try:
                    me_cx = float(mm.me.get("cx"))
                    me_cy = float(mm.me.get("cy"))
                    # 每 2 秒打一次位置诊断（不管越界没）
                    if not state.get("safety_diag_last") or (now - state["safety_diag_last"]) >= 2.0:
                        state["safety_diag_last"] = now
                        # 计算最近安全区的 X 范围
                        zones_info = []
                        for z in safe_zones:
                            try:
                                zx, zw = float(z.get("x", 0)), float(z.get("w", 0))
                                zones_info.append(f"[{zx:.0f}-{zx+zw:.0f}]")
                            except Exception:
                                pass
                        _zmin, _zmax = _safe_zone_x_range(safe_zones, me_cy)
                        contains = (_zmin is not None and _zmax is not None
                                    and _zmin <= me_cx <= _zmax)
                        _diag(f"[安全区] 诊断：me_cx={me_cx:.1f} me_cy={me_cy:.1f} 安全区X范围="
                              f"{' '.join(zones_info)} padding=0 包含={'是' if contains else '否'}")
                    # 按当前层的 Y 取该层安全区的 X 范围：两层地图边界不同，
                    # 取并集会让下层按上层的更宽边界多走一段、甚至走出边沿。
                    min_left, max_right = _safe_zone_x_range(safe_zones, me_cy)
                    contains = (min_left is not None and max_right is not None
                                and min_left <= me_cx <= max_right)
                    # 提前预防：还在区内、但离某条边界不足 margin px 时，也主动往内走。
                    # 只等“走出去再回”来不及——从右边沿走出去会直接掉下平台，
                    # 掉下去以后按方向键也回不来（日志实测 x=83.7/me_cy=57.5 冻结 2 小时）。
                    edge_margin = float(CONFIG.get("safe_zone_edge_margin_px", 0.0))
                    # 需要提前预防时可把 safe_zone_idle_edge_margin_px 调大：
                    # 待机时角色可能被外部输入带着持续往右漂（6px/s），留余量能提前按回来。
                    if state.get("dl_no_monster_since") is not None:
                        edge_margin = max(
                            edge_margin,
                            float(CONFIG.get("safe_zone_idle_edge_margin_px", 0.0)))
                    hysteresis = float(CONFIG.get("safe_zone_edge_hysteresis_px", 0.0))
                    direction = None
                    edge_dist = None
                    if contains:
                        edge_dir = None
                        if min_left is not None and max_right is not None:
                            d_left = me_cx - min_left
                            d_right = max_right - me_cx
                            if d_right < d_left:
                                edge_dir, edge_dist = "left", d_right
                            else:
                                edge_dir, edge_dist = "right", d_left
                        # 迟滞：进入看 margin，退出要退到 margin+4 以外，
                        # 避免在阈值上抖动时“按一下→松手→又漂出去”。
                        latch = bool(state.get("safety_edge_latch"))
                        if edge_dir is not None and edge_dist is not None:
                            if not latch and edge_margin > 0 and edge_dist < edge_margin:
                                latch = True
                            elif latch and edge_dist > edge_margin + hysteresis:
                                latch = False
                            if latch:
                                direction = edge_dir
                        state["safety_edge_latch"] = latch
                    elif min_left is not None and max_right is not None:
                        if me_cx < min_left:
                            direction, edge_dist = "right", min_left - me_cx
                        else:
                            direction, edge_dist = "left", me_cx - max_right
                    # 回区看门狗：8s 内距边界没有缩小，说明走不回去
                    # （被地形卡住 / 掉到另一层），不能无限冻结一切操作。
                    if (direction is not None
                            and now >= float(state.get("safety_giveup_until") or 0.0)):
                        _best = state.get("safety_best_edge")
                        if (_best is None
                                or float(edge_dist or 0.0) < float(_best) - 0.5):
                            state["safety_best_edge"] = float(edge_dist or 0.0)
                            state["safety_stall_since"] = now
                        elif now - float(state.get("safety_stall_since") or now) >= 8.0:
                            log(f"[安全区] 8s 内无法回到安全区（x={me_cx:.1f}，"
                                f"距边界 {float(edge_dist or 0.0):.1f}px），"
                                "放弃拉回，交回挂机逻辑")
                            state["safety_returning"] = False
                            state["safety_giveup_until"] = now + 5.0
                            state["safety_best_edge"] = None
                            state["safety_stall_since"] = None
                            state["safety_edge_latch"] = False
                            state["safety_hold_since"] = None
                            _hard_release_move_keys(state, "安全区返回 8s 无进展")
                            direction = None
                    if direction is not None:
                        # 越界 / 贴近边界：停止一切操作（攻击/跳跃/瞬移/寻怪/切层全停），
                        # 只按住朝安全区的方向走，按右偏随机间隔重新同步一次按键
                        # （中位约 0.7s；防串口空闲 10s 自动 release_all 把键放掉后不再发），
                        # 一直走到回到安全区为止。不做任何多余判断。
                        if (not state.get("safety_returning")
                                or state.get("safety_pull_dir") != direction):
                            _prev_pull = state.get("safety_pull_dir")
                            state["safety_pull_dir"] = direction
                            state["safety_returning"] = True
                            state["safety_sync_at"] = 0.0
                            state["safety_sync_gap_s"] = None
                            state["safety_hold_since"] = now
                            state["safety_best_edge"] = None
                            state["safety_stall_since"] = now
                            log(f"[安全区] {'越界' if not contains else '贴近边界'}（mode={mode}, "
                                f"x={me_cx:.1f}，距边界 {float(edge_dist or 0.0):.1f}px），"
                                f"停止其它操作，按 {direction} 走回")
                            # 首次触发 / 换向：先走统一的转身过渡（惯性→收脚→枢轴），
                            # 再按返回方向；惯性期间旧方向仍按着，收脚时才物理松键。
                            # 同向的周期性重按保持原样，不做停顿。
                            if CONFIG.get("human_enabled"):
                                _human_turn_transition(
                                    state, direction, old_key=_prev_pull or "",
                                    release=lambda: _hard_release_move_keys(
                                        state, "安全区返回：转身过渡"))
                                state["safety_sync_at"] = 0.0
                        sync_gap_s = float(state.get("safety_sync_gap_s")
                                           or _safety_sync_gap_s())
                        if now - float(state.get("safety_sync_at") or 0.0) >= sync_gap_s:
                            _hard_release_move_keys(state, "安全区返回：停止其它操作")
                            try:
                                kb.down(direction)
                            except Exception as exc:
                                log(f"[安全区] 按 {direction} 失败（忽略）：{exc}")
                            state["dir_held"] = direction
                            state["plat_dir"] = direction
                            state["safety_sync_at"] = now
                            state["safety_sync_gap_s"] = _safety_sync_gap_s()
                        # 回区路上遇到怪也打：只按攻击键，不改方向、不追、不跳。
                        # （方向键优先保证回区，攻击键与方向键互不冲突）
                        try:
                            if snap is not None:
                                _rh, _rw, _rmb, _rrb, _rd = _attack_probe(
                                    snap, state, mm, False)
                                if _rh:
                                    _attack_key_hold(state)
                                else:
                                    _z_release(state, "安全区返回途中：范围内无怪")
                        except Exception as exc:
                            log(f"[安全区] 返回途中攻击失败（忽略）：{exc}")
                        state["safety_pull_until"] = now + 1.0
                        # 拉回后只冻结“朝触发边界那一侧”的寻怪走位，反方向照常追
                        state["safety_pull_block_dir"] = (
                            "right" if direction == "left" else "left")
                        _poll_sleep()
                        continue
                    # 明确看到在安全区内（且没贴近边界）→ 释放返回键。
                    # 注意：必须放在“mm.me 可用”这个分支里——小地图丢帧时不能松开
                    # 返回键，否则频繁丢帧会把返回动作反复打断（以前会误报“回到安全区”）。
                    if state.get("safety_returning"):
                        _release_inputs(state, "安全区门控：已回到安全区")
                        # 门控期间挂机状态机没有运行：把各计时器整体后移门控时长，
                        # 否则回区瞬间会误判“无怪超时/走位超时”。
                        _gate_dur = max(0.0, now - float(
                            state.get("safety_hold_since") or now))
                        if _gate_dur > 0.0:
                            for _tk in ("dl_phase_enter_at", "dl_no_monster_since"):
                                _tv = state.get(_tk)
                                if _tv is not None:
                                    try:
                                        state[_tk] = float(_tv) + _gate_dur
                                    except (TypeError, ValueError):
                                        pass
                            _dt = state.get("dl_drop_target")
                            if isinstance(_dt, dict) and _dt.get("at") is not None:
                                try:
                                    _dt["at"] = float(_dt["at"]) + _gate_dur
                                except (TypeError, ValueError):
                                    pass
                        state["safety_returning"] = False
                        state["safety_hold_since"] = None
                        state["safety_best_edge"] = None
                        state["safety_stall_since"] = None
                        state["safety_pull_dir"] = None
                        log("[安全区] 已回到安全区，已松开方向键")
                        state["safety_returning"] = False
                        state["safety_sync_at"] = None
                        state["safety_sync_gap_s"] = None
                        state["safety_edge_latch"] = False
                except (TypeError, ValueError):
                    pass

            # 休息点状态机：启用且处于「前往/休息中」时接管本帧；
            # 关闭或仍处挂机阶段返回 False，完全走下面的原有分支。
            # 全图巡路阶段1 不接管（休息点会按键，阶段1 禁止）。
            if mode != "patrol" and _rest_tick(state, snap, mm, settings):
                timed.poll(state["z_held"], state.get("jc_suppress", False),
                           state.get("atk_key_held"), state=state)
                _poll_sleep()
                continue
            if mode != "patrol":
                # 切出全图巡路：先松掉标定步按住的方向键
                _fullmap_walk_abort(state, "已切出全图巡路")
                # 下次切回巡路时首帧再兜底释放一次输入（见 _patrol_tick 开头）
                state["patrol_inputs_cleared"] = False
            _human_stats_tick(time.monotonic())   # 拟人化：首帧摘要 + 每 30s 统计
            if mode == "patrol":
                # 全图巡路：巡路 tick 之后也跑定时按键槽位；爬绳或危险动作期间只做
                # release_due 不新触发，并传入当前按住的方向键防打断移动。
                _patrol_tick(state, snap, mm, settings)
                _fm = globals().get("_FULLMAP_MOTION")
                _fm_blocked = bool(state.get("fullmap_on_rope")) or bool(
                    _fm is not None and hasattr(_fm, "is_combat_blocked")
                    and _fm.is_combat_blocked())
                if _fm_blocked:
                    timed.release_due(state)
                else:
                    _patrol_dirs = set()
                    _fm_drv = getattr(_fm, "driver", None) if _fm is not None else None
                    if _fm_drv is not None and hasattr(_fm_drv, "held_keys"):
                        try:
                            _patrol_dirs.update(_fm_drv.held_keys())
                        except Exception:
                            pass
                    if state.get("dir_held"):
                        _patrol_dirs.add(state["dir_held"])
                    timed.poll(state["z_held"], state.get("jc_suppress", False),
                               state.get("atk_key_held"),
                               direction_keys=_patrol_dirs or None, state=state)
                _poll_sleep()
                continue
            if mode == "platform_patrol":
                _platform_patrol_tick(state, snap, mm, settings)
            elif mode in ("dual_layer", "multi_layer"):
                _dual_layer_tick(state, snap, mm, settings, mode)
            else:
                _platform_tick(state, snap, mm, settings)
            timed.poll(state["z_held"], state.get("jc_suppress", False),
                       state.get("atk_key_held"),
                       direction_keys=state.get("dl_dirs"), state=state)
            _poll_sleep()
            continue

    finally:
        # 正常退出/异常退出统一兜底：Z 与可能还按着的方向键都要抬起；
        # H2/B1: 串口已断线时释放可能再抛 PhysicalOutputLost，不能打断收尾和外层告警
        try:
            _release_inputs(state, "脚本退出")
        except BaseException:
            pass
        try:
            kb.release_all_keys()
        except BaseException:
            pass


# ==== 入口 ====
if __name__ in ("__main__", "__user_script__"):
    _PhysicalOutputLost = globals().get("PhysicalOutputLost")
    try:
        main()
    except BaseException as _exc:
        if _PhysicalOutputLost is not None and isinstance(_exc, _PhysicalOutputLost):
            log(f"⛔ 物理串口输出中断，已立即停机（禁止回退本机 SendInput）：{_exc}")
            _notify_script_stopped(f"物理输出中断：{_exc}")
            raise
        if isinstance(_exc, Exception):
            log("脚本异常终止：\n" + traceback.format_exc())
            _notify_script_stopped("未捕获异常终止")
        else:
            raise
