

def _um_click_after_esc(state) -> bool:
    """按完 ESC 后：从 UM 结束时的指针位置，在识别区内随机走一段再点一次左键。

    落点不再瞄准 realme，而是「当前指针位置 → 识别区范围内随机方向+随机距离」
    的那个点，和 UM 跟随共用同一套指针平滑，保证整段移动连续、拟人化。
    拿不到 client_rect 时退回在当前光标位置点一下（旧兜底）。
    失败只记日志，不阻断收尾。
    """
    mouse = globals().get("ms")
    if mouse is None:
        log("[jc] ESC 后补左键点击跳过：运行环境未注入 ms 鼠标接口")
        return False
    um = _um_state()
    info = um.get("mouse") if isinstance(um, dict) else None
    rect = info.get("client_rect") if isinstance(info, dict) else None
    try:
        if isinstance(rect, (list, tuple)) and len(rect) >= 4:
            left, top = float(rect[0]), float(rect[1])
            width, height = float(rect[2]), float(rect[3])
            if width > 1 and height > 1:
                target = None
                dist = 0.0
                if CONFIG.get("um_esc_click_random_move", True):
                    target, dist = _ptr_esc_target(state, info)
                if target is None:
                    # 关掉随机移动时保持旧行为：点 realme（取不到则客户区中心）
                    point, source = _realme_click_point(state)
                    if point is not None:
                        cx, cy = point
                        where = f"realme 位置（来源={source}）"
                    else:
                        cx, cy = left + width / 2.0, top + height / 2.0
                        where = "屏幕中心（未取到 realme）"
                    cx = min(max(cx, left + 1), left + width - 1)
                    cy = min(max(cy, top + 1), top + height - 1)
                    target = (cx, cy)
                else:
                    where = "识别区内随机移动"
                cx, cy = target
                try:
                    sx0 = float(state.get("ptr_x"))
                    sy0 = float(state.get("ptr_y"))
                except (TypeError, ValueError):
                    sx0 = sy0 = None
                arrived = _ptr_goto(state, cx, cy, info, click=True)
                if sx0 is not None and dist > 0:
                    log(f"[jc] ESC 后从 ({sx0:.0f},{sy0:.0f}) 随机走 {dist:.0f}px "
                        f"到 ({cx:.0f},{cy:.0f}) 并点击（{where}，"
                        f"{'到位' if arrived else '超时仍点'}）")
                else:
                    log(f"[jc] ESC 后已在{where}移动并点击 ({cx:.0f},{cy:.0f})")
                return True
        mouse.click("left", **_um_click_kwargs())
        _diag("[jc] ESC 后补一次左键点击（无 client_rect，就在当前光标位置）")
        return True
    except Exception as exc:
        log(f"[jc] ESC 后补左键点击失败（不影响收尾）："
            f"{type(exc).__name__}: {exc}")
        return False
    return True


def _um_release(state, reason: str, end_round: bool = True) -> None:
    """收尾：解除抑制 + 结束录像（重复调用安全），不按 ESC。"""
    _um_set_suppress(state, False)
    if not state.get("jc_rec_stopped"):
        state["jc_rec_stopped"] = True
        _jc_rec_stop(reason)
    if end_round:
        state["um_jc_active"] = False
        state["um_jc_end_at"] = 0.0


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


def _um_finish_shapes(state, key, now: float) -> None:
    """shapes 结束（含超时强制收尾）：按一次 ESC → 在 realme 位置点一下
    → 结束录像 → 解除抑制（同局只按一次）。"""
    if key is not None and key == state.get("um_jc_esc_key"):
        _um_release(state, "shapes 已结束（本局已按过 ESC）")
        return
    state["um_jc_esc_key"] = key
    tag = f"{key[0]}/{key[1]}" if key else "未知"
    log(f"[jc] 等待结束（局 {tag}）→ 按一次 "
        f"{str(CONFIG.get('jc_result_esc_key') or 'esc').upper()}")
    if _um_press_esc():
        sleep(_rand_s((0.10, 0.20)))   # 让弹窗先关闭再点，避免点到弹窗上
        _um_click_after_esc(state)
    _um_release(state, "按完 ESC")


def _um_jc_tick(state) -> None:
    """jc 状态机：唯一输入是 UM 状态文件（见 _um_state）。

    - active = connected && in_minigame && game_type=="shapes"；
    - 由假变真（边沿）：进入 shapes（抑制 + 提醒一次 + 开录）；
    - 由真变假且 UM 在线：先等约 4.5 秒（``jc_result_esc_delay_s``）再按一次 ESC
      → 在 realme 位置补一次左键点击 → 结束录像 → 解除抑制并恢复挂机；
    - UM 断线 / 状态文件超时：不按 ESC；shapes 期间先保持抑制等重连，
      超过 ``jc_um_disconnect_grace_s`` 宽限才解除抑制并结束录像；
    - shapes 超过 jc_um_shapes_max_s（默认 30s）：按「正常结束」强制收尾
      （ESC → 点一下 → 结束录像 → 解除抑制并恢复挂机），本局不再重复抑制，
      直到 UM 报 shapes 结束或换到新一局。
    """
    um = _um_state()
    online = bool(um and um.get("_online"))
    shapes = _um_is_shapes(um)
    now = time.monotonic()
    key = _um_round_key(um) if um else None

    # 租约/shapes 结束后的 ESC 倒计时：即使期间 shapes 又恢复（OBS 很快重新
    # 开始下一段/新一局），到点仍按一次 ESC——"OBS 指令没了之后按一下 ESC"。
    _end_at = float(state.get("um_jc_end_at") or 0.0)
    if state.get("um_jc_active") and online and _end_at > 0.0:
        _delay = float(state.get("um_jc_esc_delay") or 0.0)
        if _delay > 0.0 and now - _end_at >= _delay:
            _um_finish_shapes(state, key, now)
            return

    if shapes:
        # 本局已按超时强制收尾：UM 仍报 shapes 也不再抑制/开录，保持挂机
        if (state.get("um_jc_force_hold")
                and key == state.get("um_jc_force_key")):
            if state.get("jc_suppress") or _jc_rec_busy():
                _um_release(state, "shapes 超时已强制收尾（同一局不再抑制）")
            state["um_jc_active"] = False
            state["um_jc_end_at"] = 0.0
            return
        if state.get("um_jc_force_hold") and key != state.get("um_jc_force_key"):
            # 换到新一局：清掉上一局的超时标记，按正常流程重新抑制
            state["um_jc_force_hold"] = False
            state["um_jc_force_key"] = None
        if not state.get("um_jc_active"):
            _um_enter_shapes(state, key, now)
        _um_set_suppress(state, True)
        state["um_jc_offline_at"] = None
        if float(state.get("um_jc_end_at") or 0.0) > 0.0:
            # 正在等 ESC 倒计时时 shapes 又恢复：不取消倒计时（到点仍按 ESC），
            # 但超时计时从新一段重算，避免跨段累计 30s 误触发强制收尾。
            state["um_jc_started_at"] = now
        else:
            state["um_jc_end_at"] = 0.0
        if um.get("phase") and now - float(
                state.get("um_jc_last_log") or 0.0) >= 10.0:
            state["um_jc_last_log"] = now
            _diag(f"[jc] UM shapes 进行中（phase={um.get('phase')}，局 "
                  f"{(str(key[0]) + '/' + str(key[1])) if key else '?'}）")
        limit = max(1.0, float(CONFIG.get("jc_um_shapes_max_s", 30.0)))
        started = float(state.get("um_jc_started_at") or now)
        if now - started > limit and not state.get("um_jc_timed_out"):
            # 小游戏正常 20 秒左右：超时说明 UM 的 in_minigame 没翻 false 或卡住，
            # 直接按「正常结束」强制收尾，避免挂机被无限期锁死在抑制里。
            state["um_jc_timed_out"] = True
            state["um_jc_force_hold"] = True
            state["um_jc_force_key"] = key
            log(f"[jc] shapes 已持续 {now - started:.0f}s > {limit:g}s → 强制收尾："
                f"结束录像 → 按 "
                f"{str(CONFIG.get('jc_result_esc_key') or 'esc').upper()} → 恢复挂机")
            if not state.get("jc_rec_stopped"):
                state["jc_rec_stopped"] = True
                _jc_rec_stop("shapes 超时强制收尾")
            _um_finish_shapes(state, key, now)
        return

    if state.get("um_jc_force_hold"):
        # shapes 已经真正结束：清掉超时强制标记，下一局重新按正常流程抑制
        state["um_jc_force_hold"] = False
        state["um_jc_force_key"] = None

    if state.get("um_jc_active"):
        if online:
            state["um_jc_offline_at"] = None
            # shapes 刚结束：先等约 3~6.5 秒（可配）再按 ESC；期间继续抑制挂机
            end_at = float(state.get("um_jc_end_at") or 0.0)
            if end_at <= 0.0:
                delay = max(0.0, _rand_s(CONFIG.get("jc_result_esc_delay_s", 4.5), 4.5))
                state["um_jc_end_at"] = now
                state["um_jc_esc_delay"] = delay
                tag = f"{key[0]}/{key[1]}" if key else "未知"
                log(f"[jc] shapes 结束（局 {tag}）→ 等待 {delay:g}s 后按 "
                    f"{str(CONFIG.get('jc_result_esc_key') or 'esc').upper()}")
            else:
                delay = float(state.get("um_jc_esc_delay") or 0.0)
                if delay > 0.0 and now - end_at >= delay:
                    _um_finish_shapes(state, key, now)
        else:
            # 断线不等于测谎结束：先保持抑制等重连，超过宽限才放开挂机，
            # 避免把挂机按键打进仍在进行的 shapes 里。
            grace = max(0.0, float(CONFIG.get("jc_um_disconnect_grace_s", 30.0)))
            off_at = state.get("um_jc_offline_at")
            if off_at is None:
                state["um_jc_offline_at"] = now
                log(f"[jc] shapes 期间 UM 断线/状态超时 → 保持抑制，"
                    f"最多等 {grace:g}s 重连")
            elif now - float(off_at) >= grace:
                state["um_jc_offline_at"] = None
                log("[jc] UM 断线超过宽限 → 解除抑制并结束录像（不按 ESC）")
                _um_release(state, "UM 断线/状态文件超时（宽限已过）")
        state["um_jc_timed_out"] = False
        return

    if not online and (state.get("jc_suppress") or _jc_rec_busy()):
        # 抑制/录像还在但 UM 已经掉线（例如进入 shapes 后连接断了）
        log("[jc] UM 断线/状态文件超时 → 解除抑制并结束录像（不按 ESC）")
        _um_release(state, "UM 断线/状态文件超时")


def _is_realme_name(det_name) -> bool:
    """主角色识别：类别名中只要包含 realme（realme / realme_l / realme_r / realme_m）都算。"""
    return "realme" in str(det_name).strip().lower()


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


def _class_match(det_name, spec):
    """类别名匹配：spec 以 `*` 结尾时按前缀匹配（monster* → monster / monster1…）。

    宿主把 `monster*` 展开成模型里的实际类别 id，脚本这里用同一条前缀规则再筛一次，
    两侧口径一致；换前缀只需改 key_config.json 的 monster_prefix。
    主角色（spec=realme）改为模糊匹配：包含 realme 即可，后缀只表示朝向。
    """
    name = str(det_name).strip().lower()
    spec = str(spec).strip().lower()
    if spec.endswith("*"):
        return name.startswith(spec[:-1])
    if spec == "realme" or _is_realme_name(spec):
        return _is_realme_name(name)
    return name == spec


def _outer_class_dets(snap, name, min_conf=None):
    """整块外层区域产出的某个类别（支持 monster* 前缀）的合格框。

    outer_zoom（realme 高分辨率放大区）的结果与 outer 同屏幕坐标系，一并纳入；
    zoom 分辨率更高更准，与其高度重叠（IoU>0.25）的 outer 框丢弃，避免同一
    主角两个框重复计分。monster 等类别天然不受影响（zoom 区只跑 realme 类）。
    """
    limit = MIN_CONF if min_conf is None else float(min_conf)
    out = []
    zoom = []
    for det in getattr(snap, "detections", ()) or ():
        det_zone = getattr(det, "zone", None)
        # 只认整块外层区域与 realme 放大区（旧版没有 zone 标记时也认）
        if det_zone and str(det_zone) not in ("outer", "outer_zoom"):
            continue
        if not _class_match(det.name, name):
            continue
        if det.conf < limit or not getattr(det, "screen_valid", False):
            continue
        if str(det_zone) == "outer_zoom":
            zoom.append(det)
        else:
            out.append(det)
    if not zoom:
        return out
    kept = [d for d in out
            if not any(_box_iou(d.screen_xyxy, z.screen_xyxy) > 0.25
                       for z in zoom)]
    return kept + zoom


def _tracked_monsters(snap, state):
    """03 §5~6：YOLO 检测→MOT→真实观测新鲜度硬门控，输出攻击可用框。"""
    raw = _outer_class_dets(snap, MONSTER)
    now = time.monotonic()
    seq = getattr(snap, "seq", None)
    stamp = seq if seq is not None else id(snap)
    tracker = state.get("monster_tracker")
    if tracker is None:
        from fullmap_tracking import MonsterTracker
        tracker = MonsterTracker(
            buffer_s=float(CONFIG.get("monster_tracker_buffer_ms", 120)) / 1000.0,
            assoc_px=float(CONFIG.get("monster_tracker_assoc_px", 65.0)))
        state["monster_tracker"] = tracker
    if state.get("monster_tracker_stamp") != stamp:
        detections = []
        for det in raw:
            try:
                x1, y1, x2, y2 = [float(v) for v in det.screen_xyxy]
            except (TypeError, ValueError):
                continue
            detections.append({"bbox": (x1, y1, x2 - x1, y2 - y1),
                               "score": float(getattr(det, "conf", 0.0)),
                               "name": str(getattr(det, "name", MONSTER))})
        _gen = state.get("fullmap_generation")
        state["monster_tracker_tracks"] = tracker.update(
            detections, now, generation=_gen)
        state["monster_tracker_stamp"] = stamp
    tracks = state.get("monster_tracker_tracks") or []
    max_age = float(CONFIG.get("attack_observation_max_age_ms", 500)) / 1000.0
    track_age = float(CONFIG.get("attack_track_max_age_ms", 300)) / 1000.0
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


def _webhook_alert_async(text: str, tag: str) -> None:
    """webhook 发送丢到守护线程：3s 超时也不阻塞攻击/移动主循环。

    失败只补一条可见日志（精简日志里也保留），不影响主流程。
    """
    def _run():
        try:
            ok = _jc_post_webhook(text, tag)
        except Exception as exc:
            log(f"{tag} 企业微信发送异常（只记日志，不重试）："
                f"{type(exc).__name__}: {exc}")
            return
        if not ok:
            log(f"{tag} 企业微信发送失败（不影响主流程）")

    try:
        threading.Thread(target=_run, daemon=True, name="webhook-alert").start()
    except Exception as exc:
        log(f"{tag} 提醒线程启动失败（不影响主流程）：{type(exc).__name__}: {exc}")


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


def _jz_alert_scan(snap, state) -> None:
    """外层 YOLO 检出 jz*（卷轴）→ 企业微信提醒。

    规则：
    - 同一段连续出现只提醒一次（连续 2 帧看不到才算结束）；
    - 两次提醒至少间隔 jz_alert_cooldown_s（默认 30s，含重新出现的场景）；
    - 发送在线程里做，失败只记日志；精简日志保留一行触发记录。
    """
    if not CONFIG.get("jz_alert_enabled", True):
        return
    if snap is None or getattr(snap, "source", "screen") != "screen":
        return
    limit = CONFIG.get("jz_alert_min_conf", MIN_CONF)
    try:
        hits = _outer_class_dets(snap, JZ, limit)
    except Exception:
        return
    now = time.monotonic()
    if not hits:
        state["jz_absent"] = int(state.get("jz_absent", 0)) + 1
        if state["jz_absent"] >= 2:
            state["jz_active"] = False
        return
    state["jz_absent"] = 0
    if state.get("jz_active"):
        return
    state["jz_active"] = True
    last = float(state.get("jz_last_alert", 0.0))
    cool = max(0.0, float(CONFIG.get("jz_alert_cooldown_s", 30.0)))
    if last and now - last < cool:
        return
    state["jz_last_alert"] = now
    best = max(hits, key=lambda d: float(getattr(d, "conf", 0.0)))
    label = str(getattr(best, "name", JZ_PREFIX))
    conf = float(getattr(best, "conf", 0.0))
    text = str(CONFIG.get("jz_alert_text") or "出卷轴了！")
    if _jc_webhook_url():
        log(f"[卷轴] 检测到 {label}（conf {conf:.2f}）→ 触发企业微信提醒「{text}」")
        _webhook_alert_async(text, "[卷轴]")
    else:
        log(f"[卷轴] 检测到 {label}（conf {conf:.2f}）→ 未配置企业微信 webhook，本次仅记录")


def _away_alert_tick(state, mm, settings, mode, now, on_rope: bool = False) -> None:
    """离开挂机区域超过阈值 → 企业微信提醒一次（回到区域内自动重新计时）。

    离区判据：
    - 平台挂机 / 平台巡逻：黄菱形超出平台中心容错圈（没设平台中心则不判）；
    - 双层挂机：黄菱形 X 不在任何安全区内（安全区只对双层挂机生效）。
    小地图或黄菱形缺失时既不判断也不推进计时，避免识别断流造成误报。
    """
    if not CONFIG.get("away_alert_enabled", True):
        return
    me = _realme_me_pos(mm) if mm is not None else None
    # 黄菱形缺失、或宿主标记为「保持的旧位置」时不判断，也不推进/清零计时
    if me is None or bool(mm.me.get("stale")):
        return
    reason = None
    detail = ""
    if mode in ("platform", "platform_patrol"):
        pc = _platform_target(mm, settings)
        if pc is not None and not _me_in_platform_circle(mm, settings):
            reason = "容错圈"
            tol = max(1.0, float(settings.get("tolerance_px",
                                              CONFIG["tolerance_px"]) or 0.0))
            dist = math.hypot(me[0] - pc[0], me[1] - pc[1])
            detail = (f"dist={dist:.1f}px > tol={tol:.0f}px，"
                      f"me=({me[0]:.1f},{me[1]:.1f}) 中心=({pc[0]:.1f},{pc[1]:.1f})")
    elif mode in ("dual_layer", "multi_layer") and not on_rope:
        # 在绳子上时 X 由绳子决定，不算离开安全区
        zones = settings.get("safe_zones") if isinstance(settings, dict) else None
        _zmin, _zmax = _safe_zone_x_range(zones, me[1]) if zones else (None, None)
        if zones and (_zmin is None or not (_zmin <= me[0] <= _zmax)):
            reason = "安全区"
            detail = f"me_cx={me[0]:.1f} 不在任何安全区 X 区间内"
    if reason is None:
        if state.get("away_since") is None:
            state["away_inside_since"] = None
            return
        # 短暂回到区域（常见于容错圈边界抖动）不立刻清零，
        # 连续回到区域内满 away_alert_reset_s 才结束本段离开计时。
        reset_s = max(0.0, float(CONFIG.get("away_alert_reset_s", 3.0) or 0.0))
        inside_since = state.get("away_inside_since")
        if inside_since is None:
            state["away_inside_since"] = now
            return
        if now - float(inside_since) < reset_s:
            return
        state["away_since"] = None
        state["away_alerted"] = False
        state["away_inside_since"] = None
        _diag("[离区提醒] 回到挂机区域，离开计时清零")
        return
    state["away_inside_since"] = None
    delay = max(1.0, float(CONFIG.get("away_alert_after_s", 300.0) or 300.0))
    if state.get("away_since") is None:
        state["away_since"] = now
        state["away_alerted"] = False
        log(f"[离区提醒] 黄菱形离开{reason}（{detail}），"
            f"开始计时（连续超过 {delay:.0f}s 提醒）")
        return
    if state.get("away_alerted"):
        return
    elapsed = now - float(state["away_since"])
    if elapsed < delay:
        return
    state["away_alerted"] = True
    text = str(CONFIG.get("away_alert_text") or "离开挂机区域很久了！")
    if _jc_webhook_url():
        log(f"[离区提醒] 已离开{reason} {elapsed:.0f}s（{detail}）→ 企业微信「{text}」")
        _webhook_alert_async(text, "[离区]")
    else:
        log(f"[离区提醒] 已离开{reason} {elapsed:.0f}s（{detail}）→ 未配置企业微信 webhook，本次仅记录")



def _expand_box(box, rng):
    """按 上/下/左/右 像素外扩矩形（屏幕坐标）。"""
    x1, y1, x2, y2 = box
    return (x1 - float(rng.get("left", 0)), y1 - float(rng.get("up", 0)),
            x2 + float(rng.get("right", 0)), y2 + float(rng.get("down", 0)))


def _box_intersects(a, b) -> bool:
    """两个 (x1, y1, x2, y2) 矩形是否相交；边界接触（零面积重叠）也算相交。"""
    return (a[0] <= b[2] and a[2] >= b[0]
            and a[1] <= b[3] and a[3] >= b[1])


def _box_overlap_ratio(a, b) -> float:
    """a 与 b 的相交面积占 b 面积的比例（0~1）；非法输入返回 0。"""
    try:
        ax1, ay1, ax2, ay2 = (float(v) for v in a)
        bx1, by1, bx2, by2 = (float(v) for v in b)
    except (TypeError, ValueError):
        return 0.0
    inter = (max(0.0, min(ax2, bx2) - max(ax1, bx1))
             * max(0.0, min(ay2, by2) - max(ay1, by1)))
    area_b = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
    return inter / area_b if area_b > 0.0 else 0.0


def _realme_me_pos(mm):
    if mm is None or mm.me is None:
        return None
    try:
        return (float(mm.me["cx"]), float(mm.me["cy"]))
    except (KeyError, TypeError, ValueError):
        return None


# ---- realme 空间先验（脚本内部常量，不写入/不修改宿主配置） ----------------
# 相机跟随时角色屏幕位置近似固定，假框通常离这个位置很远。这里用最近可信
# realme 框做锚点，把远处框在进入攻击判定前剔除；锚点连续失效时自动重锚。
_RP_ENABLED = True
_RP_GATE_X = 100.0              # 锚点横向门限（屏幕像素）
_RP_GATE_Y = 110.0              # 锚点纵向门限（屏幕像素）
_RP_GATE_MAX_EXTRA = 70.0       # 黄菱形位移/锚点老化最多再放宽多少
_RP_MM_MOVE_GAIN = 1.5          # 黄菱形每移动 1px，门限放宽 1.5px
_RP_AGE_GAIN = 12.0             # 锚点每老化 1s，门限放宽 12px
_RP_ANCHOR_TTL_S = 12.0         # 锚点最长有效期
_RP_BOOT_FRAMES = 5             # 启动时先收 5 帧高置信样本建锚
_RP_REANCHOR_FRAMES = 10        # 远处候选连续稳定多少帧后重锚
_RP_REANCHOR_FRAMES_MM = 5      # 黄菱形明显移动时更快重锚
_RP_REANCHOR_MATCH_PX = 40.0    # 远处候选的基础跨帧匹配距离
_RP_REANCHOR_SPEED_PX_S = 260.0 # 连续轨迹按角色移动速度额外允许的位移
_RP_REANCHOR_MATCH_MAX_PX = 140.0 # 间歇漏帧时的最大匹配距离，防止无限放宽
_RP_REANCHOR_FAST_FRAMES = 5    # 单候选高置信且形成移动轨迹时的重锚帧数
_RP_REANCHOR_CONF = 0.25        # 重锚候选的最低置信度
_RP_ANCHOR_SMOOTH = 0.25        # 锚点平滑系数
_RP_SIZE_MIN = 18.0
_RP_SIZE_MAX = 240.0
_RP_ASPECT_MIN = 0.35
_RP_ASPECT_MAX = 2.8
_RP_SIZE_RATIO_MAX = 2.8

# 头顶五角星辅助信号：只加分、不扣分（fail-open），用于多个候选分不开时决胜
_RP_STAR_ENABLED = bool(CONFIG.get("realme_star_enabled", True))
_RP_STAR_WEIGHT = 0.50          # 命中星时最多把候选分数抬高 50%
_RP_STAR_MIN_CANDS = 2          # 只有 ≥2 个候选时才做星检测（单候选无需决胜）
_RP_STAR_HIT = 0.68             # 模板相关度低于此值视为“没找到星”
_RP_STAR_TPL_REL = 15.0 / 73.0  # 星宽 / 角色框宽（参考样本实测）
_RP_STAR_KERNEL = np.ones((3, 3), np.uint8) if _IMAGING_OK else None

# 名字牌辅助信号：宿主界面「学习名字模板」后启用；只加分、不扣分（fail-open）
_RP_NAME_ENABLED = True
_RP_NAME_WEIGHT = 0.50          # 命中名字时最多把候选分数抬高 50%
_RP_NAME_HIT = 0.75             # 模板相关度低于此值视为“不是我的名字”
_RP_NAME_TPL = None
_RP_NAME_TPL_LOADED = False

# 帽子局部模板 + HSV 颜色辅助：保守加分，任一特征缺失时自动降级
_RP_HAT_WEIGHT = 0.25
_RP_HAT_SHAPE_HIT = 0.45
_RP_HAT_COLOR_HIT = 0.40
_RP_HAT_TPL = None
_RP_HAT_TPL_LOADED = False


def _realme_star_make_tpl(w=15, h=11):
    """生成合成五角星二值模板（与实测星形约 15x11 一致）。"""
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


_RP_STAR_TPL = _realme_star_make_tpl()


def _realme_prior_geom(det):
    """取 realme 候选的屏幕框与几何量；框不可用返回 None。"""
    try:
        box = tuple(float(v) for v in det.screen_xyxy)
    except (TypeError, ValueError):
        return None
    x1, y1, x2, y2 = box
    w = x2 - x1
    h = y2 - y1
    if w <= 0.0 or h <= 0.0:
        return None
    return box, (x1 + x2) / 2.0, (y1 + y2) / 2.0, w, h


def _realme_prior_valid(candidates):
    """先做尺寸/长宽比硬筛，返回 [(det, box, cx, cy, w, h), ...]。"""
    out = []
    for det in candidates:
        geom = _realme_prior_geom(det)
        if geom is None:
            continue
        box, cx, cy, w, h = geom
        if w < _RP_SIZE_MIN or h < _RP_SIZE_MIN:
            continue
        if w > _RP_SIZE_MAX or h > _RP_SIZE_MAX:
            continue
        if not (_RP_ASPECT_MIN <= (w / h) <= _RP_ASPECT_MAX):
            continue
        out.append((det, box, cx, cy, w, h))
    return out


def _realme_prior_bootstrap(state, valid, cur_me, now):
    """锚点不存在时先收集高置信样本，用中位数建锚；收齐前 fail-open。"""
    boot = state.setdefault("rp_boot", [])
    best = max(valid, key=lambda t: float(getattr(t[0], "conf", 0.0)))
    conf = float(getattr(best[0], "conf", 0.0))
    if conf >= 0.45:
        boot.append({"cx": best[2], "cy": best[3], "w": best[4],
                     "h": best[5], "box": best[1], "conf": conf})
        if len(boot) > _RP_BOOT_FRAMES:
            boot.pop(0)
    if len(boot) < _RP_BOOT_FRAMES:
        # 收齐前 fail-open：沿用原有行为，不因置信度不足把真框挡掉；
        # 只用高置信样本参与建锚，避免第一帧假框把锚点带偏。
        return [best[0]], None
    mcx = sorted(r["cx"] for r in boot)[len(boot) // 2]
    mcy = sorted(r["cy"] for r in boot)[len(boot) // 2]
    mw = sorted(r["w"] for r in boot)[len(boot) // 2]
    mh = sorted(r["h"] for r in boot)[len(boot) // 2]
    anchor = {"cx": mcx, "cy": mcy, "w": mw, "h": mh,
              "box": (mcx - mw / 2.0, mcy - mh / 2.0,
                      mcx + mw / 2.0, mcy + mh / 2.0),
              "me": cur_me, "ts": now, "conf": conf}
    state["rp_boot"] = []
    _diag(f"[realme先验] 建立锚点：中心=({mcx:.0f},{mcy:.0f}) "
        f"尺寸={mw:.0f}x{mh:.0f}")
    return None, anchor


def _realme_star_frame_ctx():
    """抓一帧识别区域画面，返回 (frame_bgr, origin_x, origin_y)；失败返回 None。

    - 画面来自宿主 screen.grab_recognized()，尺寸等于识别区域；
    - origin 用于把检测框的屏幕绝对坐标换算到帧内坐标；
    - 任何异常都 fail-open（返回 None），不影响原有流程。
    """
    if not _IMAGING_OK:
        return None
    api = globals().get("screen")
    if api is None:
        return None
    fn_rect = getattr(api, "recognized_rect", None)
    fn_grab = getattr(api, "grab_recognized", None)
    if fn_rect is None or fn_grab is None:
        return None
    try:
        rx, ry, rw, rh = (int(v) for v in fn_rect())
        frame = fn_grab()
    except Exception:
        return None
    if frame is None or getattr(frame, "size", 0) == 0:
        return None
    if rw <= 0 or rh <= 0:
        return None
    return (frame, rx, ry)


def _realme_star_score(ctx, det):
    """候选框顶部"金色五角星"得分 0~1；找不到星返回 0（不扣分）。

    星位于圣诞树装的树尖，约在框内顶部中央；技能把身体糊成绿色时它仍可见。
    做法：金色掩膜 + 开运算分开"星"与"帽上黄点" + 合成五角星模板匹配。
    """
    if _RP_STAR_TPL is None:
        return 0.0
    frame, ox, oy = ctx
    xy = getattr(det, "screen_xyxy", None)
    if not xy:
        return 0.0
    try:
        sx1, sy1, sx2, sy2 = (float(v) for v in xy)
    except Exception:
        return 0.0
    x1, y1 = sx1 - ox, sy1 - oy
    x2, y2 = sx2 - ox, sy2 - oy
    bw, bh = x2 - x1, y2 - y1
    if bw < 16.0 or bh < 20.0:
        return 0.0
    H, W = frame.shape[:2]
    # ROI：框内顶部中央；向上扩 0.18h，容忍星被框上缘切掉一部分
    rx1 = int(max(0, x1 + bw * 0.10))
    rx2 = int(min(W, x2 - bw * 0.10))
    ry1 = int(max(0, y1 - bh * 0.18))
    ry2 = int(min(H, y1 + bh * 0.34))
    if rx2 - rx1 < 12 or ry2 - ry1 < 10:
        return 0.0
    roi = frame[ry1:ry2, rx1:rx2]
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, (15, 115, 125), (42, 255, 255))
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, _RP_STAR_KERNEL)
    tw = max(6, int(round(bw * _RP_STAR_TPL_REL)))
    th = max(5, int(round(tw * float(_RP_STAR_TPL.shape[0]) / _RP_STAR_TPL.shape[1])))
    if tw >= mask.shape[1] or th >= mask.shape[0]:
        return 0.0
    tpl = cv2.resize(_RP_STAR_TPL, (tw, th), interpolation=cv2.INTER_AREA)
    res = cv2.matchTemplate(mask, tpl, cv2.TM_CCORR_NORMED)
    best = float(cv2.minMaxLoc(res)[1])
    if best < _RP_STAR_HIT:
        return 0.0
    return float(min(1.0, (best - _RP_STAR_HIT) / (1.0 - _RP_STAR_HIT)))


def _realme_name_tpl():
    """加载宿主保存的名字牌模板（二值掩膜 PNG）；没有则返回 None（不启用）。"""
    global _RP_NAME_TPL, _RP_NAME_TPL_LOADED
    if _RP_NAME_TPL_LOADED:
        return _RP_NAME_TPL
    _RP_NAME_TPL_LOADED = True
    try:
        if not _KEY_CONFIG_PATH:
            return None
        rid = str(CONFIG.get("realme_id") or "").strip() or "Sakalili"
        safe = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in rid)
        path = os.path.join(os.path.dirname(_KEY_CONFIG_PATH),
                            "realme_name_%s.png" % safe)
        if not os.path.exists(path):
            _diag("[realme名字] 未找到模板 %s，名字辅助信号不启用" % path)
            return None
        # cv2.imread 打不开含中文的路径，按字节读再解码
        tpl = cv2.imdecode(np.fromfile(path, dtype=np.uint8),
                           cv2.IMREAD_GRAYSCALE)
        if tpl is None or tpl.size == 0:
            return None
        _RP_NAME_TPL = tpl
        _diag("[realme名字] 已加载名字模板 %dx%d（%s）"
              % (tpl.shape[1], tpl.shape[0], os.path.basename(path)))
    except Exception as exc:
        _diag("[realme名字] 模板加载失败：%s" % exc)
        _RP_NAME_TPL = None
    return _RP_NAME_TPL


def _realme_name_score(ctx, det):
    """候选框正下方名字牌与模板的匹配度 0~1；不匹配返回 0（不扣分）。"""
    tpl = _realme_name_tpl()
    if tpl is None:
        return 0.0
    frame, ox, oy = ctx
    xy = getattr(det, "screen_xyxy", None)
    if not xy:
        return 0.0
    try:
        sx1, sy1, sx2, sy2 = (float(v) for v in xy)
    except Exception:
        return 0.0
    x1, y1 = sx1 - ox, sy1 - oy
    x2, y2 = sx2 - ox, sy2 - oy
    bw, bh = x2 - x1, y2 - y1
    if bw < 16.0 or bh < 20.0:
        return 0.0
    H, W = frame.shape[:2]
    cx = int((x1 + x2) / 2.0)
    # 名字牌位置不固定：在角色框上下/左右留余量后整片搜索
    by1 = int(max(0, y1 - 30))
    by2 = int(min(H, y2 + 45))
    bx1 = int(max(0, cx - 90))
    bx2 = int(min(W, cx + 90))
    if by2 - by1 < 8 or bx2 - bx1 < 20:
        return 0.0
    band = frame[by1:by2, bx1:bx2]
    gray = cv2.cvtColor(band, cv2.COLOR_BGR2GRAY)
    hsv = cv2.cvtColor(band, cv2.COLOR_BGR2HSV)
    mask = ((gray >= 190) & (hsv[:, :, 1] <= 80)).astype(np.uint8) * 255
    if tpl.shape[0] > mask.shape[0] or tpl.shape[1] > mask.shape[1]:
        return 0.0
    res = cv2.matchTemplate(mask, tpl, cv2.TM_CCORR_NORMED)
    best = float(cv2.minMaxLoc(res)[1])
    if best < _RP_NAME_HIT:
        return 0.0
    return float(min(1.0, (best - _RP_NAME_HIT) / (1.0 - _RP_NAME_HIT)))


def _realme_hat_tpl():
    """加载宿主截取的帽子局部彩色模板；未配置时返回 None。"""
    global _RP_HAT_TPL, _RP_HAT_TPL_LOADED
    if _RP_HAT_TPL_LOADED:
        return _RP_HAT_TPL
    _RP_HAT_TPL_LOADED = True
    try:
        if not _KEY_CONFIG_PATH:
            return None
        rid = str(CONFIG.get("realme_id") or "").strip() or "Sakalili"
        safe = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in rid)
        path = os.path.join(os.path.dirname(_KEY_CONFIG_PATH),
                            "realme_hat_%s.png" % safe)
        if not os.path.exists(path):
            _diag("[realme帽子] 未设置模板，按配置仅使用颜色或跳过")
            return None
        # 同上：中文路径需按字节读
        tpl = cv2.imdecode(np.fromfile(path, dtype=np.uint8),
                           cv2.IMREAD_COLOR)
        if tpl is None or tpl.size == 0:
            return None
        _RP_HAT_TPL = tpl
        _diag("[realme帽子] 已加载模板 %dx%d，HSV=%s"
              % (tpl.shape[1], tpl.shape[0], CONFIG.get("realme_hat_hsv") or "未设置"))
    except Exception as exc:
        _diag("[realme帽子] 模板加载失败：%s" % exc)
        _RP_HAT_TPL = None
    return _RP_HAT_TPL


def _realme_hat_hsv_mask(bgr, center):
    """按 HSV 中心值生成容差掩膜，色相按 0~179 环形距离处理。"""
    h, s, v = (int(x) for x in center)
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    dh = np.abs(hsv[:, :, 0].astype(np.int16) - h)
    dh = np.minimum(dh, 180 - dh)
    mask = ((dh <= 14)
            & (hsv[:, :, 1].astype(np.int16) >= max(0, s - 80))
            & (hsv[:, :, 1].astype(np.int16) <= min(255, s + 80))
            & (hsv[:, :, 2].astype(np.int16) >= max(0, v - 80))
            & (hsv[:, :, 2].astype(np.int16) <= min(255, v + 80)))
    return mask.astype(np.uint8) * 255


def _realme_hat_score(ctx, det):
    """候选头顶区域的帽子模板/颜色得分 0~1；未配置或不匹配返回 0。"""
    tpl = _realme_hat_tpl()
    hsv_center = CONFIG.get("realme_hat_hsv") or []
    if tpl is None and len(hsv_center) != 3:
        return 0.0
    frame, ox, oy = ctx
    xy = getattr(det, "screen_xyxy", None)
    if not xy:
        return 0.0
    try:
        sx1, sy1, sx2, sy2 = (float(v) for v in xy)
    except Exception:
        return 0.0
    x1, y1 = sx1 - ox, sy1 - oy
    x2, y2 = sx2 - ox, sy2 - oy
    bw, bh = x2 - x1, y2 - y1
    if bw < 16.0 or bh < 20.0:
        return 0.0
    H, W = frame.shape[:2]
    rx1 = int(max(0, x1 - bw * 0.25))
    rx2 = int(min(W, x2 + bw * 0.25))
    ry1 = int(max(0, y1 - bh * 0.30))
    ry2 = int(min(H, y1 + bh * 0.55))
    if rx2 - rx1 < 16 or ry2 - ry1 < 12:
        return 0.0
    roi = frame[ry1:ry2, rx1:rx2]
    roi_mask = None
    if len(hsv_center) == 3:
        roi_mask = _realme_hat_hsv_mask(roi, hsv_center)

    if tpl is None:
        ratio = float(cv2.countNonZero(roi_mask)) / max(1, roi_mask.size)
        return float(min(0.6, max(0.0, (ratio - 0.015) / 0.20)))

    roi_gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
    tpl_gray = cv2.cvtColor(tpl, cv2.COLOR_BGR2GRAY)
    tpl_mask = None
    if roi_mask is not None:
        tpl_mask = _realme_hat_hsv_mask(tpl, hsv_center)
        if cv2.countNonZero(tpl_mask) == 0:
            tpl_mask = None
    best_shape = -1.0
    best_color = -1.0
    for scale in (0.85, 1.0, 1.15):
        tw = max(6, int(round(tpl.shape[1] * scale)))
        th = max(4, int(round(tpl.shape[0] * scale)))
        if tw >= roi_gray.shape[1] or th >= roi_gray.shape[0]:
            continue
        gt = cv2.resize(tpl_gray, (tw, th), interpolation=cv2.INTER_AREA)
        value = float(cv2.minMaxLoc(
            cv2.matchTemplate(roi_gray, gt, cv2.TM_CCOEFF_NORMED))[1])
        if np.isfinite(value):
            best_shape = max(best_shape, value)
        if tpl_mask is not None:
            mt = cv2.resize(tpl_mask, (tw, th), interpolation=cv2.INTER_AREA)
            value = float(cv2.minMaxLoc(
                cv2.matchTemplate(roi_mask, mt, cv2.TM_CCORR_NORMED))[1])
            if np.isfinite(value):
                best_color = max(best_color, value)
    shape = min(1.0, max(0.0, (best_shape - _RP_HAT_SHAPE_HIT) / 0.45))
    if tpl_mask is None:
        return float(shape)
    color = min(1.0, max(0.0, (best_color - _RP_HAT_COLOR_HIT) / 0.50))
    return float(min(1.0, 0.70 * shape + 0.30 * color))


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
        if facing in ("left", "right", "middle"):
            state["realme_facing_model"] = facing
            state["realme_facing_model_at"] = time.monotonic()
        _update_facing_arbiter(state, dets, getattr(snap, "seq", None))
    except Exception:
        pass


def _realme_prior_filter(state, snap, candidates, mm):
    """用最近可信 realme 的屏幕位置做空间先验，剔除远处假框。

    - 锚点由高置信真值框学习；相机跟随时角色屏幕位置近似固定。
    - `realme_diamond_infer` 打开时才用黄菱形位移平移先验（沿用现有配置）。
    - 门限随黄菱形位移/锚点老化小幅放宽；远处候选连续稳定出现后重锚。
    - 锚点不可用、小地图缺失、候选全为空时 fail-open，不阻断原有流程。
    - 本函数不读取/写入宿主配置文件，只使用脚本内部常量。
    """
    if not _RP_ENABLED or not candidates:
        return candidates
    stamp = (getattr(snap, "seq", None), getattr(mm, "seq", None),
             len(candidates))
    if state.get("rp_stamp") == stamp and state.get("rp_result") is not None:
        return state["rp_result"]

    now = time.monotonic()
    cur_me = _realme_me_pos(mm)
    valid = _realme_prior_valid(candidates)
    if not valid:
        state["rp_stamp"] = stamp
        state["rp_result"] = []
        return []

    anchor = state.get("rp_anchor")
    if anchor and now - float(anchor.get("ts", 0.0)) > _RP_ANCHOR_TTL_S:
        _diag("[realme先验] 锚点超过 TTL，重新学习")
        anchor = None
        state["rp_anchor"] = None
        state["rp_boot"] = []

    if not anchor:
        booted, anchor = _realme_prior_bootstrap(state, valid, cur_me, now)
        if anchor is None:
            state["rp_stamp"] = stamp
            state["rp_result"] = booted
            return booted
        state["rp_anchor"] = anchor

    acx = float(anchor["cx"])
    acy = float(anchor["cy"])
    aw = max(1.0, float(anchor["w"]))
    ah = max(1.0, float(anchor["h"]))
    ame = anchor.get("me")
    mm_move = 0.0
    if cur_me is not None and ame is not None:
        mm_move = math.hypot(cur_me[0] - float(ame[0]),
                             cur_me[1] - float(ame[1]))
    # 注：横版相机跟随时角色屏幕位置近似固定，不再用黄点位移平移 acx/acy，
    # 仅保留上方的 mm_move 用来放宽 gate_x / gate_y，避免锚点被推飞到屏幕外。

    age = max(0.0, now - float(anchor.get("ts", 0.0)))
    extra = min(_RP_MM_MOVE_GAIN * mm_move + _RP_AGE_GAIN * age,
                _RP_GATE_MAX_EXTRA)
    gate_x = _RP_GATE_X + extra
    gate_y = _RP_GATE_Y + extra
    # 方案 3：切层期临时放大锚点门。爬绳/瞬移/下落时角色在识别区的屏幕位置
    # 会突然跳变，默认 ±100/110px 的门会把真实主角色当成"远处框"滤掉，
    # 表现为"YOLO 明明认到了，脚本过一会才认到"。
    if state.get("dl_phase") in ("JUMP_SWITCH_DOWN", "DROP_DOWN", "ALIGN"):
        gate_x = max(gate_x, 120.0)
        gate_y = max(gate_y, 130.0)
    if state.get("fullmap_phase") in ("EXECUTE", "VERIFY", "RECOVER"):
        gate_x = max(gate_x, 180.0)
        gate_y = max(gate_y, 220.0)
    # 把当前门控椭圆（中心 + 半径，采集帧坐标）留给宿主可视化
    state["rp_gate"] = (acx, acy, gate_x, gate_y)

    star_ctx = None
    if ((_RP_STAR_ENABLED or _RP_NAME_ENABLED
         or CONFIG.get("realme_hat_enabled", False)) and _IMAGING_OK
            and len(valid) >= _RP_STAR_MIN_CANDS):
        star_ctx = _realme_star_frame_ctx()

    scored = []
    for det, box, cx, cy, w, h in valid:
        size_ratio = max(w / aw, aw / w, h / ah, ah / h)
        if size_ratio > _RP_SIZE_RATIO_MAX:
            continue
        nx = abs(cx - acx) / gate_x
        ny = abs(cy - acy) / gate_y
        d2 = nx * nx + ny * ny
        conf = float(getattr(det, "conf", 0.0))
        star = 0.0
        if star_ctx is not None and _RP_STAR_ENABLED:
            try:
                star = _realme_star_score(star_ctx, det)
            except Exception:
                star = 0.0
        nam = 0.0
        if star_ctx is not None and _RP_NAME_ENABLED:
            try:
                nam = _realme_name_score(star_ctx, det)
            except Exception:
                nam = 0.0
        hat = 0.0
        if star_ctx is not None and CONFIG.get("realme_hat_enabled", False):
            try:
                hat = _realme_hat_score(star_ctx, det)
            except Exception:
                hat = 0.0
        score = (conf / (1.0 + d2)
                 / (1.0 + 0.35 * max(0.0, size_ratio - 1.0))
                 * (1.0 + _RP_STAR_WEIGHT * star)
                 * (1.0 + _RP_NAME_WEIGHT * nam)
                 * (1.0 + _RP_HAT_WEIGHT * hat))
        scored.append((d2 <= 1.0, score, det, box, cx, cy, w, h))

    in_gate = [s for s in scored if s[0]]
    if in_gate:
        # 主角框连续性优先：门内多个 realme 候选（他人同职业/宠物贴脸）时，
        # 先在与「上一帧选中框」IoU 匹配的候选里挑最高分；匹配不到才退回全体
        # 挑，避免两个候选来回跳、把别人当成主角。
        _prev = state.get("rp_pick_box")
        if _prev is not None:
            _matched = [s for s in in_gate if _box_iou(s[3], _prev) >= 0.25]
            if _matched:
                in_gate = _matched
        best = max(in_gate, key=lambda s: s[1])
        state["rp_pick_box"] = tuple(best[3])
        a = _RP_ANCHOR_SMOOTH
        anchor["cx"] = (1.0 - a) * acx + a * best[4]
        anchor["cy"] = (1.0 - a) * acy + a * best[5]
        anchor["w"] = (1.0 - a) * aw + a * best[6]
        anchor["h"] = (1.0 - a) * ah + a * best[7]
        anchor["box"] = (anchor["cx"] - anchor["w"] / 2.0,
                         anchor["cy"] - anchor["h"] / 2.0,
                         anchor["cx"] + anchor["w"] / 2.0,
                         anchor["cy"] + anchor["h"] / 2.0)
        anchor["ts"] = now
        anchor["conf"] = float(getattr(best[2], "conf", 0.0))
        state["rp_far"] = None
        state["rp_stamp"] = stamp
        state["rp_result"] = [best[2]]
        return [best[2]]

    # 画面中仅存在 1 个合理 realme 框且 conf >= 0.25 时直接快速重锚放行，
    # 不再被旧门控误杀或苦等 10 帧重锚。
    if len(valid) == 1:
        _vdet, _vbox, _vcx, _vcy, _vw, _vh = valid[0]
        _vconf = float(getattr(_vdet, "conf", 0.0))
        if _vconf >= 0.25:
            anchor["cx"], anchor["cy"] = float(_vcx), float(_vcy)
            anchor["w"], anchor["h"] = float(_vw), float(_vh)
            anchor["box"] = tuple(float(v) for v in _vbox)
            anchor["ts"] = now
            anchor["conf"] = _vconf
            anchor["me"] = cur_me
            state["rp_pick_box"] = tuple(float(v) for v in _vbox)
            state["rp_far"] = None
            state["rp_stamp"] = stamp
            state["rp_result"] = [_vdet]
            return [_vdet]

    if valid and now - float(state.get("rp_drop_log_at") or 0.0) >= 2.0:
        state["rp_drop_log_at"] = now
        _top = max(valid, key=lambda t: float(getattr(t[0], "conf", 0.0)))
        _diag("[realme先验] 过滤真值×%d（最高conf=%.2f 距锚点 dx=%.0f dy=%.0f > 门控 %.0f×%.0f）" % (
            len(valid), float(getattr(_top[0], "conf", 0.0)),
            abs(float(_top[2]) - acx), abs(float(_top[3]) - acy),
            gate_x, gate_y))

    # 门内没有候选：可能是角色真的跟着相机走到别处。优先挑“离旧锚点最近
    # 的可信候选”，连续稳定 N 帧才重锚；否则本帧不采用真值，交给原有兜底。
    far_cands = [v for v in valid
                 if float(getattr(v[0], "conf", 0.0)) >= _RP_REANCHOR_CONF]
    if far_cands:
        far_best = min(far_cands,
                       key=lambda t: math.hypot(t[2] - acx, t[3] - acy))
        far = state.get("rp_far")
        frame_key = (getattr(snap, "seq", None), getattr(snap, "ts", None))
        dt = max(0.0, min(0.5, now - float(far.get("ts", now)))) if far else 0.0
        dist = (math.hypot(far_best[2] - float(far.get("cx", far_best[2])),
                           far_best[3] - float(far.get("cy", far_best[3])))
                if far else 0.0)
        # 移动轨迹不能用固定 40px 判定同一点：按实际帧间隔允许合理位移，
        # 同时设上限，避免长时间漏帧后把任意远处候选重新接入。
        match_px = min(_RP_REANCHOR_MATCH_MAX_PX,
                       _RP_REANCHOR_MATCH_PX + _RP_REANCHOR_SPEED_PX_S * dt)
        if far and dist <= match_px:
            # 同一识别帧可能因小地图刷新重复进入，只按新 YOLO 帧累计。
            if far.get("frame_key") != frame_key:
                far["n"] = int(far.get("n", 0)) + 1
        else:
            far = {"n": 1, "start_cx": far_best[2], "start_cy": far_best[3]}
            state["rp_far"] = far
        far.update({"cx": far_best[2], "cy": far_best[3],
                    "w": far_best[4], "h": far_best[5],
                    "box": far_best[1], "det": far_best[0],
                    "ts": now, "frame_key": frame_key,
                    "match_px": match_px})
        need = (_RP_REANCHOR_FRAMES_MM if mm_move > 30.0
                else _RP_REANCHOR_FRAMES)
        net_move = math.hypot(far_best[2] - float(far.get("start_cx", far_best[2])),
                              far_best[3] - float(far.get("start_cy", far_best[3])))
        # 只有一个高置信候选、且确实形成移动轨迹时，5 帧即可重锚；
        # 静止候选仍沿用原来的 10 帧保护，不放宽静止假框。
        if (len(valid) == 1 and net_move >= 30.0
                and float(getattr(far_best[0], "conf", 0.0)) >= 0.65):
            need = min(need, _RP_REANCHOR_FAST_FRAMES)
        if far["n"] >= need:
            # 黄点方向一致性校验（realme_diamond_infer 开启且黄点明显移动时）：
            # 候选净位移方向与黄点位移方向相反 → 大概率是别人/假框，重置累计
            # 不重锚，落到门控兜底；同向/静止才放行。
            _dir_ok = True
            if (CONFIG.get("realme_diamond_infer", False)
                    and mm_move >= 20.0 and ame is not None and cur_me is not None):
                _mdx = float(cur_me[0]) - float(ame[0])
                _mdy = float(cur_me[1]) - float(ame[1])
                _cdx = float(far.get("cx", 0.0)) - float(far.get("start_cx", 0.0))
                _cdy = float(far.get("cy", 0.0)) - float(far.get("start_cy", 0.0))
                _dir_ok = (_mdx * _cdx + _mdy * _cdy) >= 0.0
            if _dir_ok:
                state["rp_anchor"] = {
                    "cx": far["cx"], "cy": far["cy"],
                    "w": far["w"], "h": far["h"], "box": far["box"],
                    "me": cur_me, "ts": now,
                    "conf": float(getattr(far["det"], "conf", 0.0)),
                }
                state["rp_far"] = None
                log(f"[realme先验] 远处候选连续 {far['n']} 帧稳定 → 重锚 "
                    f"({far['cx']:.0f},{far['cy']:.0f}) "
                    f"conf={float(getattr(far['det'], 'conf', 0.0)):.2f}")
                state["rp_stamp"] = stamp
                state["rp_result"] = [far["det"]]
                return [far["det"]]
            far["n"] = 0
            state["rp_far"] = far
            _diag("[realme先验] 远处候选位移方向与黄点相反，不重锚（防误选他人）")
    else:
        state["rp_far"] = None

    # 门控兜底：门内无候选、远处候选也没达到重锚条件时，不再直接返回空。
    # 爬绳/切层阶段角色快速位移，锚点门控容易把真实主角色当成“远处框”滤掉，
    # 表现为后期处理“主角色未识别”；此时信任模型给出的最高分框。
    # 非切层阶段只在 conf 足够高时接受，避免误检混入。
    if valid:
        best_fb = max(valid, key=lambda v: float(getattr(v[0], "conf", 0.0)))
        _in_switch = (
            state.get("dl_phase") in ("JUMP_SWITCH_DOWN", "DROP_DOWN", "ALIGN")
            or state.get("fullmap_phase") in ("EXECUTE", "VERIFY", "RECOVER")
        )
        if (_in_switch
                or float(getattr(best_fb[0], "conf", 0.0)) >= 0.35):
            # 门控兜底放行时同步重锚 rp_anchor（含全图巡路与非切层高分框），
            # 防止旧锚点滞留在远处导致下一帧 conf 略降就再次失明。
            state["rp_anchor"] = {
                "cx": best_fb[2], "cy": best_fb[3],
                "w": best_fb[4], "h": best_fb[5], "box": best_fb[1],
                "me": cur_me, "ts": now,
                "conf": float(getattr(best_fb[0], "conf", 0.0)),
            }
            state["rp_pick_box"] = tuple(float(v) for v in best_fb[1])
            state["rp_far"] = None
            _diag(f"[realme先验] 门内无候选，接受最高分候选 "
                  f"conf={float(getattr(best_fb[0], 'conf', 0.0)):.2f}（门控兜底）")
            state["rp_stamp"] = stamp
            state["rp_result"] = [best_fb[0]]
            return [best_fb[0]]

    if now - float(state.get("rp_reject_log", 0.0)) >= 2.0:
        state["rp_reject_log"] = now
        top_conf = max((float(getattr(v[0], "conf", 0.0)) for v in valid),
                       default=0.0)
        _diag(f"[realme先验] 排除远处框：门 ±{gate_x:.0f}/±{gate_y:.0f}px，"
              f"锚点=({acx:.0f},{acy:.0f})，最高 conf {top_conf:.2f}")
    state["rp_stamp"] = stamp
    state["rp_result"] = []
    return []


def _remember_realme(state, realme, mm, at_center: bool) -> None:
    """记住最后一次真值 realme 屏幕框 + 当时的黄菱形位置 + 类别后缀朝向。"""
    try:
        box = tuple(float(v) for v in realme.screen_xyxy)
    except (TypeError, ValueError):
        return
    facing = _realme_facing_from_name(getattr(realme, "name", ""))
    # 单独记录模型给出的姿态（不被按键覆盖）：主界面把 realme 的“中间”类别
    # 配置成爬绳动作，双层爬绳直接用它做“已上绳”的判据。按键写 realme_facing
    # 会把模型值盖成 left/right，所以这里另存一份。
    if facing:
        state["realme_facing_model"] = facing
        state["realme_facing_model_at"] = time.monotonic()
    # 原始模型姿态单独供爬绳使用；攻击朝向由带双门限/攻击锁的仲裁器输出，
    # 不在这里被单帧后缀直接覆盖。
    rec = {
        "box": box,
        "ts": time.monotonic(),
        "me": _realme_me_pos(mm),
        "conf": float(getattr(realme, "conf", 0.0)),
    }
    # 先用「上一帧记忆 + 本帧真值」这一对样本标定菱形比例，再覆盖记忆。
    _update_diamond_scale(state, rec)
    state["realme_mem"] = rec
    if at_center:
        state["realme_anchor"] = dict(rec)


def _realme_diamond_scale_now(state) -> tuple[float, str]:
    """黄菱形 1px 位移对应多少屏幕像素，返回 (比例, 来源)。

    优先用真值帧在线标定值（攒满样本后才启用），其次 CONFIG 固定值，
    最后 realme_diamond_scale_fallback（默认 2^mag）。
    """
    est = state.get("realme_diamond_scale_est")
    if est and int(state.get("realme_diamond_scale_n", 0)) >= 5:
        return float(est), "测得"
    fixed = float(CONFIG.get("realme_diamond_scale", 0.0) or 0.0)
    if fixed > 0:
        return fixed, "固定"
    return float(CONFIG.get("realme_diamond_scale_fallback", 16.0) or 16.0), "默认"


def _shift_box_by_diamond(state, box, dx, dy) -> tuple[tuple, float, str]:
    """按黄菱形位移平移屏幕框：只改中心，尺寸不变。返回 (框, 比例, 来源)。"""
    scale, src = _realme_diamond_scale_now(state)
    x1, y1, x2, y2 = (float(v) for v in box)
    return ((x1 + dx * scale, y1 + dy * scale,
             x2 + dx * scale, y2 + dy * scale), scale, src)


def _update_diamond_scale(state, rec) -> None:
    """用相邻两次真值样本在线标定「菱形 px → 屏幕 px」比例。

    只在黄点位移 ≥1.5px、屏幕位移 ≥4px 时采样（过滤量化噪声），
    EMA 0.15 平滑，比例夹在 2~40；攒满 5 个样本才让 _realme_diamond_scale_now
    采用该值，避免开局几个异常样本把兜底带偏。
    """
    prev = state.get("realme_mem") or {}
    if not prev.get("me") or not rec.get("me"):
        return
    if not prev.get("box") or not rec.get("box"):
        return
    ddx = float(rec["me"][0]) - float(prev["me"][0])
    ddy = float(rec["me"][1]) - float(prev["me"][1])
    dmove = math.hypot(ddx, ddy)
    if dmove < 1.5:
        return
    pb, cb = prev["box"], rec["box"]
    dsx = ((float(cb[0]) + float(cb[2])) - (float(pb[0]) + float(pb[2]))) / 2.0
    dsy = ((float(cb[1]) + float(cb[3])) - (float(pb[1]) + float(pb[3]))) / 2.0
    smove = math.hypot(dsx, dsy)
    if smove < 4.0:
        return
    ratio = smove / dmove
    if not (2.0 <= ratio <= 40.0):
        return
    old = state.get("realme_diamond_scale_est")
    new = ratio if old is None else float(old) * 0.85 + ratio * 0.15
    state["realme_diamond_scale_est"] = max(2.0, min(40.0, new))
    state["realme_diamond_scale_n"] = int(state.get("realme_diamond_scale_n", 0)) + 1
    if state["realme_diamond_scale_n"] == 5:
        _diag(f"[attack] 菱形反推比例已标定：黄点 1px ≈ "
              f"{state['realme_diamond_scale_est']:.1f} 屏幕px"
              f"（兜底值 {CONFIG.get('realme_diamond_scale_fallback', 16.0):g}）")


def _realme_fallback(state, mm, at_center: bool):
    """realme 丢失时的兜底，返回 (box, source, reason)。

    第一层：平台中心锚点 / 最后检出位置记忆（TTL 内，且黄菱形位移未超限）。
    第二层（默认开启）：用黄菱形位移平移锚点/记忆框（比例由真值帧在线标定）。
    """
    if not CONFIG.get("realme_fallback_enabled", True):
        return None, "无", "兜底已关闭"
    now = time.monotonic()
    ttl = max(0.0, float(CONFIG["realme_memory_ttl_s"]))
    max_move = max(0.0, float(CONFIG["realme_memory_max_me_px"]))
    cur_me = _realme_me_pos(mm)
    if cur_me is None:
        return None, "无", "小地图黄菱形不可用，锚点/记忆无法交叉校验"

    mem = state.get("realme_mem")
    anchor = state.get("realme_anchor")
    order = ([("锚点", anchor), ("记忆", mem)] if at_center
             else [("记忆", mem), ("锚点", anchor)])
    for name, rec in order:
        if not rec or not rec.get("me"):
            continue
        if now - float(rec.get("ts", 0.0)) > ttl:
            continue
        dx = cur_me[0] - float(rec["me"][0])
        dy = cur_me[1] - float(rec["me"][1])
        moved = math.hypot(dx, dy)
        if moved <= max_move:
            if CONFIG.get("realme_diamond_infer", False) and moved >= 0.5:
                shifted, scale, src = _shift_box_by_diamond(
                    state, rec["box"], dx, dy)
                return (shifted, name,
                        f"黄菱形位移 {moved:.1f}px≤{max_move:g}px，"
                        f"按 {scale:g}px/px（{src}）平移")
            return tuple(rec["box"]), name, f"黄菱形位移 {moved:.1f}px≤{max_move:g}px"

    if CONFIG.get("realme_diamond_infer", False):
        refs = [r for r in (mem, anchor) if r and r.get("me")
                and now - float(r.get("ts", 0.0)) <= ttl]
        if refs:
            ref = max(refs, key=lambda r: float(r.get("ts", 0.0)))
            dx = cur_me[0] - float(ref["me"][0])
            dy = cur_me[1] - float(ref["me"][1])
            ref_box, scale, src = _shift_box_by_diamond(state, ref["box"], dx, dy)
            return ref_box, "菱形反推", (f"菱形位移 ({dx:+.1f},{dy:+.1f})px × "
                                         f"{scale:g}（{src}）")

    return None, "无", f"锚点/记忆超过 {ttl:g}s 或黄菱形已走开"


def _realme_diag_text(snap, thr: float) -> str:
    """切换状态时附带的证据：阈值抖动、框丢失，还是框存在但不可用。

    旧实现只看「最高 conf」，conf 够高时一律写「框缺少屏幕坐标」，
    于是会出现「0 帧无合格框 + 高置信度框」的自相矛盾输出。
    这里按真实过滤链逐级判定，结论与原因一一对应。
    """
    hits = []
    for det in getattr(snap, "detections", ()) or ():
        if not _class_match(det.name, REALME):
            continue
        hits.append(det)
    if not hits:
        return "本帧没有任何 realme 框（框时有时无）"
    best = max(hits, key=lambda d: float(getattr(d, "conf", 0.0)))
    bconf = float(getattr(best, "conf", 0.0))
    if bconf < thr:
        return (f"本帧 realme 最高 conf {bconf:.2f} < 阈值 {thr:g}"
                "（置信度卡在阈值附近抖动）")
    strong = [d for d in hits if float(getattr(d, "conf", 0.0)) >= thr]
    no_region = [d for d in strong if getattr(d, "region", None) is None]
    if no_region:
        return (f"本帧 realme 最高 conf {bconf:.2f}（该框 region 为空 → 没有屏幕坐标；"
                "一般是抓取源/外层区域瞬时不可用）")
    bad_src = [d for d in strong
               if str(getattr(d, "source", "screen")) in ("none", "")]
    if bad_src:
        return (f"本帧 realme 最高 conf {bconf:.2f}（快照 source="
                f"{getattr(bad_src[0], 'source', '?')}，无抓取来源）")
    other_zone = [d for d in strong
                  if str(getattr(d, "zone", "") or "") not in ("", "outer", "outer_zoom")]
    if other_zone:
        return (f"本帧 realme 最高 conf {bconf:.2f}（来自 {other_zone[0].zone} 块，"
                "realme 只认 outer / outer_zoom 块）")
    return f"本帧 realme 最高 conf {bconf:.2f}（合格框本帧存在，但本帧未采用）"


def _held_realme_box(state, mm):
    """真值状态下短暂丢帧的续接框：TTL 内且黄菱形位移 ≤ 上限才有效。"""
    mem = state.get("realme_mem") or {}
    box = mem.get("box")
    rec_me = mem.get("me")
    if not box or not rec_me:
        return None
    ttl = max(0.0, float(CONFIG["realme_memory_ttl_s"]))
    if time.monotonic() - float(mem.get("ts", 0.0)) > ttl:
        return None
    cur_me = _realme_me_pos(mm)
    if cur_me is None:
        return None
    dx = cur_me[0] - float(rec_me[0])
    dy = cur_me[1] - float(rec_me[1])
    moved = math.hypot(dx, dy)
    if moved > max(0.0, float(CONFIG["realme_memory_max_me_px"])):
        return None
    # 菱形反推开启时，续接框跟着黄点平移，不再“钉死”在最后真值位置。
    if CONFIG.get("realme_diamond_infer", False) and moved >= 0.5:
        shifted, _scale, _src = _shift_box_by_diamond(state, box, dx, dy)
        return shifted
    return tuple(float(v) for v in box)


def _realme_resolve_impl(state, snap, truth, thr: float, mm, at_center: bool):
    """realme 来源状态机（滞回 + 跨帧续接），返回 (source, box, reason, used_truth)。

    - 真值状态下的空档最多续接 `realme_hold_frames` 个识别帧（默认 5≈1s）：
      继续用上一次真值框（菱形反推开启时按黄点位移平移），不切来源、不打日志；
      黄菱形位移超过 `realme_memory_max_me_px` 或超 TTL 立即失效；
    - 没有可续接的位置时，连续 `realme_switch_enter_frames` 帧无合格框才切兜底；
    - 兜底期间连续 `realme_switch_exit_frames` 帧都合格才恢复真值；
    - 只按识别帧（snap.seq）推进计数，小地图帧刷新不重复计数；
    - 状态切换只写一条日志（附本帧最高 conf 的诊断），不逐帧刷屏。
    """
    enter_n = max(1, int(CONFIG.get("realme_switch_enter_frames", 3)))
    exit_n = max(1, int(CONFIG.get("realme_switch_exit_frames", 2)))
    hold_n = max(enter_n, int(CONFIG.get("realme_hold_frames", 5)))
    seq = getattr(snap, "seq", None)
    has_truth = bool(truth)

    # 计数键用 (seq, ts)：宿主有两路发布者（YOLO 分域 / jc-only），
    # 各自的 seq 会撞号；只比 seq 会把新快照当成旧帧，出现「连续 0 帧」。
    stamp = (seq, getattr(snap, "ts", None))
    if state.get("realme_hyst_seq") != stamp:
        state["realme_hyst_seq"] = stamp
        if has_truth:
            state["realme_hit_run"] = int(state.get("realme_hit_run", 0)) + 1
            state["realme_miss_run"] = 0
        else:
            state["realme_miss_run"] = int(state.get("realme_miss_run", 0)) + 1
            state["realme_hit_run"] = 0

    hit_run = int(state.get("realme_hit_run", 0))
    miss_run = int(state.get("realme_miss_run", 0))
    cur = str(state.get("realme_state") or "truth")

    # 1) 真值可用：本来就是真值就直接用；兜底中则要连续命中够帧数才恢复
    if has_truth and (cur == "truth" or hit_run >= exit_n):
        best = max(truth, key=lambda d: float(getattr(d, "conf", 0.0)))
        box = tuple(float(v) for v in best.screen_xyxy)
        if cur != "truth":
            state["realme_state"] = "truth"
            _diag(f"[attack] {REALME} 来源=真值（连续 {hit_run} 帧检出，"
                f"conf {float(getattr(best, 'conf', 0.0)):.2f}）")
        return "真值", box, "", True

    # 2) 真值状态下的短暂丢帧：续接上一次真值位置（不切状态、不打日志）。
    #    这是「整帧 realme 消失」时避免反复刷屏的主要手段。
    if cur == "truth" and miss_run < hold_n:
        box = _held_realme_box(state, mm)
        if box is not None:
            return ("真值", box,
                    f"短暂丢帧，沿用上一次真值位置（连续 {miss_run} 帧）", False)

    # 3) 进入 / 维持兜底
    box, name, reason = _realme_fallback(state, mm, at_center)
    shown_miss = max(1, miss_run)      # 切兜底必然至少错过本帧，不写 0
    if box is not None:
        if cur != "fallback":
            state["realme_state"] = "fallback"
            _diag(f"[attack] {REALME} 丢失，改用{name}位置兜底（{reason}；"
                f"连续 {shown_miss} 帧无合格框，seq={seq}，"
                f"{_realme_diag_text(snap, thr)}）")
        return name, box, reason, False

    # 4) 兜底也不可用
    if cur != "none":
        state["realme_state"] = "none"
        _diag(f"[attack] {REALME} 不可用（{reason}；连续 {shown_miss} 帧无合格框，"
            f"seq={seq}，{_realme_diag_text(snap, thr)}）")
    return "无", None, reason, False


def _publish_realme_final(snap, source, box, truth, facing=None) -> None:
    """把状态机最终采用的主角色框回显给宿主；失败不影响识别。

    facing 一并回显：宿主预览的攻击范围直接用它，保证与脚本实际攻击同向。
    """
    try:
        if not _KEY_CONFIG_PATH:
            return
        xyxy = None
        if box is not None:
            reg = getattr(snap, "region", None)
            ox, oy = (float(reg[0]), float(reg[1])) if reg else (0.0, 0.0)
            xyxy = [float(box[0]) - ox, float(box[1]) - oy,
                    float(box[2]) - ox, float(box[3]) - oy]
        conf = 0.0
        if truth:
            conf = max(float(getattr(d, "conf", 0.0)) for d in truth)
        payload = {"ts": time.time(), "source": str(source),
                   "conf": conf, "xyxy": xyxy,
                   "facing": (facing if facing in ("left", "right", "middle")
                              else None)}
        path = os.path.join(os.path.dirname(_KEY_CONFIG_PATH),
                            "realme_final_selection.json")
        tmp = "%s.%d.tmp" % (path, os.getpid())
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        pass


def _realme_resolve(state, snap, truth, thr: float, mm, at_center: bool):
    result = _realme_resolve_impl(state, snap, truth, thr, mm, at_center)
    source, box, _reason, used_truth = result
    _publish_realme_final(snap, source, box, truth if used_truth else None,
                          facing=_known_facing(state))
    return result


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
    from fullmap_tracking import directional_attack_box, skirmish_box
    facing = _known_facing(state)
    behind_x = float(CONFIG.get("attack_behind_x", 40.0))
    # 群攻开启时：横向对称范围替代 forward
    attack_lateral = GROUP_ATTACK_RANGE if GROUP_ATTACK_ENABLED else None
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
                realme.screen_xyxy, facing, ATTACK_RANGE, behind_x,
                lateral=attack_lateral)
            rear = (directional_attack_box(
                realme.screen_xyxy, facing, ATTACK_RANGE, behind_x,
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


def _record(state, snap, me, anchor):
    """把一帧的检测结果压入平滑窗口；同一 seq 只入窗一次。

    返回 True 表示本帧是新数据且已入窗，False 表示重复帧 / 跳变帧被丢弃。
    """
    if snap is None or me is None or anchor is None:
        return False
    hist = state.setdefault("hist", [])
    seq = getattr(snap, "seq", None)
    if hist and hist[-1]["seq"] == seq:
        return False
    if _is_suspect(state, snap, me, anchor):
        return False
    has, _why, mbox, rbox, _fails = _attack_probe(snap, state)
    hist.append({
        "seq": seq,
        "gen": state.get("gen", 0),
        "me_x": me.screen_center[0],
        "t_x": anchor.screen_center[0],
        "t_box": tuple(anchor.screen_xyxy),
        "attack": has,
        "monster_box": mbox,
        "realme_box": rbox,
    })
    window = max(1, int(CONFIG["smooth_frames"]))
    if len(hist) > window:
        del hist[:-window]
    return True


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
    med = _lognorm_median_for_mean((lo + hi) / 2.0, sigma)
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

    用于“每帧拿阈值去比较已流逝时间”的判定：如果每帧重新随机，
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


# ------------------ 拟人化日志（分类：拟人化 / logs/modules/human.log） ------------------ #
# 宿主的 _log_module_of 按行内 [拟人化] 标签归到「拟人化」分类。事件明细仍走
# _diag（log_verbose 开时才打）；这里始终输出：启动配置摘要一次 + 每 30s 统计一行。
_HST = {"t0": None, "cfg_logged": False, "cnt": {}, "ms": {}}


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
            log(_human_summary_text())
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


# ------------------ 键盘节奏层（默认关闭；不叠加采样链路，只做调制/选型） ------------------ #
# 1/f 节奏慢漂移：全局节奏因子缓慢起伏（OU 过程），乘在已采样时长上；
# burst-pause：连续多次快速操作后，在自然停顿点插入一次长停顿；
# 两者都只调制 _human_hold_s 与迟疑点，时长采样仍是单次右偏对数正态。
_RHY = {"t0": None, "factor": 1.0, "burst_n": 0, "burst_need": 0,
        "pause_until": 0.0}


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
            _RHY["burst_need"] = max(1, int(_rand_ms(
                CONFIG.get("human_burst_n", (3, 8)))))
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
    """反应时 ex-Gaussian：高斯主体 + 指数长尾（偶尔走神），均值保持区间中点。

    tau = mean·tau_frac 给指数尾，mu = mean − tau（tau_frac<1 保证 mu>0）；
    截断到 spec 的 [lo, hi]（8 次重试后夹取）。
    """
    try:
        lo, hi = float(spec[0]), float(spec[1])
    except (TypeError, ValueError, IndexError):
        return float(_rand_ms(spec))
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
    """反应时采样：默认右偏对数正态；human_exgauss_enabled 时走 ex-Gaussian。"""
    if CONFIG.get("human_exgauss_enabled", False):
        try:
            return _rand_exgauss_ms(spec)
        except Exception:
            pass
    return _rand_ms(spec)


def _human_switch_s(spec, n_targets=0) -> float:
    """换目标犹豫：Hick 律（决策时长随候选目标数对数增长）+ ex-Gaussian 兜底。"""
    if (CONFIG.get("human_hick_enabled", False) and n_targets
            and int(n_targets) > 0):
        try:
            a = float(CONFIG.get("human_hick_a_s", 0.12))
            b = float(CONFIG.get("human_hick_b_s", 0.06))
            delay = a + b * math.log2(float(n_targets) + 1.0)
            lo, hi = float(spec[0]), float(spec[1])
            return min(max(delay, min(lo, hi)), max(lo, hi))
        except (TypeError, ValueError, IndexError):
            pass
    return _human_reaction_s(spec)


def _human_release_jitter_s() -> float:
    """松键时点固有抖动（手指离开的随意性）；human_release_jitter_ms=0 关闭。"""
    if not CONFIG.get("human_enabled", True):
        return 0.0
    spec = CONFIG.get("human_release_jitter_ms", 0)
    if not spec:
        return 0.0
    try:
        if isinstance(spec, (list, tuple)):
            return _rand_ms(spec)
        return max(0.0, float(spec))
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


def _interruptible_sleep(seconds: float) -> None:
    """S2: 可中断睡眠——优先走 api.sleep（10ms 粒度），停止标志置位后立刻返回。"""
    _api = globals().get("api")
    if _api is not None and hasattr(_api, "sleep"):
        _api.sleep(seconds)
        return
    time.sleep(max(0.0, float(seconds)))


def _poll_sleep():
    """主循环节拍：围绕 poll_interval 右偏抖动，打散固定网格（可被停止信号打断）。"""
    base = max(0.02, float(CONFIG.get("poll_interval", 0.08)))
    _interruptible_sleep(_rand_lognorm_ms(base * 1000.0, 0.10,
                                          base * 700.0, base * 1400.0) / 1000.0)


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


def _safety_sync_gap_s() -> float:
    """安全区回拉重同步间隔：中位 0.70s 右偏；关闭时退回旧固定 0.8s。"""
    if not (CONFIG["human_enabled"] and CONFIG.get("human_lognorm_enabled", True)):
        return 0.8
    return _rand_lognorm_s(0.70, 0.30, 0.40, 1.3)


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
        med = _lognorm_median_for_mean((lo + hi) / 2.0, 0.35)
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
        # 区间在本次调用内一次采样；调用方若传已采样值会叠加两层右偏（方差相乘）
        ms = max(_rand_ms(hold_ms), min_s * 1000.0)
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


def _human_move_dx(state, dx, now):
    """拟人化落点抖动：每 0.8~1.5s 重抽一次 ±(0.8~2)px 偏移。

    只改“往哪走/何时停”的目标，不改变闭环本身；抖动幅度远小于死区，
    不会造成左右来回点。
    """
    if not CONFIG["human_enabled"]:
        return dx
    until = float(state.get("human_move_jit_until") or 0.0)
    if now >= until:
        amp = _rand_uniform(CONFIG.get("human_move_target_jitter_px", (0.8, 2.0)))
        state["human_move_jit_x"] = random.uniform(-amp, amp)
        state["human_move_jit_until"] = now + _rand_s((0.8, 1.5))
        _human_stat("jit", 0.0)
    return dx + float(state.get("human_move_jit_x") or 0.0)


def _idle_micro(state, err=None):
    """静止时极低频的微调：25~60s 一次，按住 60~80ms，**朝目标方向**轻推。

    只在没有按住方向键、jc 未抑制时触发。方向按误差符号取，按住时长再夹到
    「不超过剩余误差的 90%」，所以推完只会更接近中心，不会把自己推出死区；
    折算位移约 1.2~1.6px，远小于 jump_limit_px(24px)，不参与误差计算，
    不会被判成跳变帧。上一版 2.5~7s 一次、12~35ms，实机有瞬移感，已放缓。
    """
    if not CONFIG["human_enabled"] or not CONFIG["human_idle_micro"]:
        return
    if state.get("dir_held") or state.get("jc_suppress"):
        return
    if err is None or abs(err) < 0.8:
        return          # 剩余误差太小 → 任何动作都会 <60ms，按规则直接放弃
    now = time.monotonic()
    if now < state.get("next_idle_micro", 0.0):
        return
    key = "right" if err > 0 else "left"
    if CONFIG.get("human_enabled", True):
        _human_turn_transition(state, key, old_key="")
    spd = _clamp(float(state.get("speed_est") or CONFIG["speed_px_per_sec"]), 5.0, 120.0)
    ms = _rand_ms(CONFIG["human_idle_hold_ms"]) * 1000.0
    ms = min(ms, abs(err) * 0.9 / spd * 1000.0)      # 不超过剩余误差的 90%
    ms = max(ms, CONFIG["human_min_press_ms"])       # 但绝不发 <60ms 的按键
    _iv_lo, _iv_hi = CONFIG["human_idle_interval_s"]
    state["next_idle_micro"] = now + _rand_ms(
        (float(_iv_lo) * 1000.0, float(_iv_hi) * 1000.0), 0.45)
    state["dir_held"] = key
    try:
        kb.down(key)
        sleep(ms / 1000.0)
    except Exception as exc:
        log(f"静止微调按 {key} 失败（忽略）：{exc}")
    finally:
        try:
            kb.up(key)
        except Exception as exc:
            log(f"静止微调松开 {key} 失败（停止时会兜底释放）：{exc}")
        state["dir_held"] = None
    _diag(f"[拟人化] 静止微调：朝目标点一下 {key} {ms:.0f}ms（误差 {err:+.1f}px）")
    _human_stat("idle", ms)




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


def _human_turn_transition(state, new_key, old_key=None, release=None,
                           tap_key=None, pivot_pair=None):
    """水平换向的统一拟人化过渡：惯性跟随 → 收脚 → 枢轴 → 可选过冲反按。

    平台挂机 / 平台巡逻 / 休息点走位、双层与多层挂机、安全区回拉、瞬移微调
    全部走这一套，保证「全链路」换向的节奏一致，不会某条路径还是即松即按。

    只有真的换向（旧键与新键相反，或模型朝向与目标相反）才产生停顿；
    同向补按 / 首次起步直接返回 False，由调用方按需叠加起步反应延迟。

    old_key    旧方向键；None = 从 state 推断，"" = 明确没有旧键
    release    松旧键的回调（双层挂机传自己的实现）；None = _release_dir
    tap_key    过冲反按的方向；None = 旧键或模型朝向
    pivot_pair 枢轴间隔（毫秒区间）；None = human_turn_windup_ms
    返回 True 表示真的执行了一次转身过渡。
    """
    if old_key is None:
        old_key = state.get("dir_held") or state.get("plat_dir")
    facing = _known_facing(state)
    reverse = bool(old_key and old_key != new_key)
    # 没有按住旧键、但模型朝向与目标相反：同样算一次真实转身
    facing_reverse = (not reverse and facing in ("left", "right")
                      and facing != new_key)
    if not (CONFIG.get("human_enabled", False) and (reverse or facing_reverse)):
        return False
    _hms = 0.0          # 本次转身总耗时（ms），供「拟人化」统计
    if reverse:
        # 1) 惯性跟随：旧方向还在走，不是松键后原地等识别节拍
        follow = _rand_ms(CONFIG.get("human_turn_follow_ms", (0, 0)))
        if follow > 0:
            _hms += follow * 1000.0
            _diag(f"[拟人化] 转身惯性 {follow*1000:.0f}ms"
                  f"（{old_key.upper()}→{new_key.upper()}）")
            sleep(follow)
    # 2) 收脚 + 极短枢轴间隔（只留收脚/转向时间，不叠按帧计的站立等待）
    if release is None:
        _release_dir(state, "转身" if reverse else "朝向修正")
    else:
        try:
            release()
        except Exception:
            pass
    pivot = pivot_pair or CONFIG.get("human_turn_windup_ms") or (0, 0)
    gap = _rand_ms(pivot)
    if gap > 0:
        _hms += gap * 1000.0
        _diag(f"[拟人化] 转身枢轴 {gap*1000:.0f}ms（→{new_key.upper()}）")
        sleep(gap)
    # 3) 可选过冲反按：朝旧方向轻轻碰一下再转向（默认关）
    ovs = float(CONFIG.get("human_turn_overshoot_tap_ms", 0) or 0)
    back = tap_key or old_key or facing
    if (ovs > 0 and back in ("left", "right")
            and random.random() < float(
                CONFIG.get("human_turn_overshoot_prob", 0.3))):
        try:
            _tap_key(back, f"换向反按 {back.upper()}", ovs)
            _hms += ovs
        except Exception as exc:
            log(f"换向反按 {back.upper()} 失败（忽略）：{exc}")
    _human_stat("turn", _hms)
    return True


def _press_dir(state, key, reason=""):
    """连续按住方向键：只在方向切换时重新 down，中间不松键。

    全链路拟人化转身（human_enabled）统一交给 _human_turn_transition：
    - 需要反向时，先让旧方向继续走一小段 human_turn_follow_ms（人还在移动，
      不是松键后站着等识别帧），再收脚；
    - 松旧键后只留 human_turn_windup_ms 的极短枢轴间隔就按新键，动作连续；
    - 朝向已知且与目标一致时不做额外转身停顿，直接按住；
    - 可选过冲反按（human_turn_overshoot_tap_ms，默认关）。
    逐帧维持按住时不走这里，不会给持续纠偏叠加迟滞。
    """
    if state.get("jc_suppress"):
        return
    if state.get("dir_held") == key and state.get("plat_dir") == key:
        return
    old_key = state.get("dir_held") or state.get("plat_dir")
    if CONFIG["human_enabled"]:
        if not _human_turn_transition(state, key, old_key=old_key):
            # 非转身（首次起步 / 同向补按）才加一次反应延迟；拟人化转身已经
            # 等过惯性 + 枢轴，再叠一层只会变成「转身后站着不动」的卡顿。
            sleep(_rand_ms(CONFIG["platform_press_reaction_ms"]))
    else:
        _release_dir(state, "切换方向" if old_key else "")
        if old_key:
            sleep(_rand_ms(CONFIG["platform_turn_gap_ms"]))
        sleep(_rand_ms(CONFIG["platform_press_reaction_ms"]))
    try:
        kb.down(key)
        state["dir_held"] = key
        state["plat_dir"] = key
        # 按下方向键后角色会立刻转向该侧：同步朝向，供攻击/后续转身判断使用；
        # 下一帧 realme 后缀会再校正。
        state["realme_facing"] = key
        state["realme_facing_at"] = time.monotonic()
        state["facing_cmd_at"] = time.monotonic()
        _diag(f"平台连续移动：按住 {key}" + (f"（{reason}）" if reason else ""))
    except Exception as exc:
        state["dir_held"] = None
        state["plat_dir"] = None
        log(f"按住方向键 {key} 失败（忽略）：{exc}")


def _release_dir(state, reason="", immediate=False):
    """松开当前按住的方向键（连续按住版）；重复调用安全。"""
    key = state.get("dir_held") or state.get("plat_dir")
    state["plat_dir"] = None
    if not key:
        state["dir_held"] = None
        return
    # 记下最后一次真正松开的方向，供「移动→攻击」判断是否已经朝向目标，
    # 刚松开同方向时不再补一次 100~200ms 的方向点按。
    state["last_dir_released"] = key
    state["last_dir_released_at"] = time.monotonic()
    if not immediate:
        _rj = _human_release_jitter_s()
        if _rj > 0.0:
            sleep(_rj)
    try:
        kb.up(key)
        _diag(f"已松开方向键 {key}" + (f"（{reason}）" if reason else ""))
    except Exception as exc:
        # 被强杀时由脚本宿主 release_all 兜底
        log(f"松开方向键 {key} 失败（停止时会兜底释放）：{exc}")
    finally:
        state["dir_held"] = None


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


def _release_inputs(state, reason=""):
    """停机/接管兜底（T7 零拟人延迟）：先取消非阻塞后台巡路线程，再立即释放全图驱动键、攻击/方向/跳跃/瞬移/定时/吃药键。"""
    _fsm = state.get("fullmap_fsm") if isinstance(state, dict) else None
    if _fsm is not None and hasattr(_fsm, "cancel_async"):
        try:
            _fsm.cancel_async()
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
    # P1-B3: 同步释放全图 MotionDriver 持键及跳跃键，防止全图巡路期间被接管/退出漏松键
    _motion = globals().get("_FULLMAP_MOTION")
    _driver = getattr(_motion, "driver", None)
    if _driver is not None and hasattr(_driver, "release_held"):
        try:
            _driver.release_held()
        except Exception:
            pass
    _jkey = str(getattr(_motion, "jump_key", None)
                or CONFIG.get("jump_key") or "alt").strip().lower()
    if _jkey:
        try:
            kb.up(_jkey)
        except Exception:
            pass


def _reset_transient_combat_and_motion_state(state) -> None:
    """P1-H5: 暂停/重连接管时清空追怪锁、瞬移待判、旧速度估计与追踪缓存，防止恢复首帧被旧状态拉扯。"""
    if not isinstance(state, dict):
        return
    for _k in ("patrol_lock", "patrol_new", "patrol_tp_pending",
               "speed_est", "plat_seq", "plat_me"):
        state[_k] = None
    _hist = state.get("dl_cx_hist")
    if isinstance(_hist, list):
        _hist.clear()
    elif hasattr(_hist, "clear"):
        try:
            _hist.clear()
        except Exception:
            pass
    _reset_after_teleport(state)


def _hard_release_move_keys(state, reason=""):
    """安全区返回/巡路动作收尾专用：物理松开全部仍按着的方向键并清空跟踪状态。

    _tap_dir_once / 瞬移等路径直接 kb.down 后若 up 失败，按键会卡在游戏里、
    且不在 dir_held/dl_dirs 里，普通 _release_inputs 松不掉 → 残留的 right
    与安全区返回的 left 互相抵消，角色原地不动甚至继续往外走。
    现在全图 MotionDriver 自己追踪物理按住的键（held_keys/release_held），
    只对真实按住的键补发 up；不再每帧无条件对四个方向键发空 up（25Hz×4 条输入帧）。
    """
    _z_release(state, reason, immediate=True)
    try:
        _release_rest_jump(state, reason)
    except Exception:
        pass
    try:
        _release_teleport_key(state, reason)
    except Exception:
        pass
    # state 里登记的方向键（其它模式/裸 kb.down 路径）先收集，清空后拿不到
    _state_held = set()
    for _sk in ("dir_held", "plat_dir"):
        _sv = state.get(_sk)
        if _sv in _DL_HOLD_KEYS:
            _state_held.add(_sv)
    for _sv in (state.get("dl_dirs") or ()):
        if _sv in _DL_HOLD_KEYS:
            _state_held.add(_sv)
    state["dir_held"] = None
    state["plat_dir"] = None
    state.setdefault("dl_dirs", set()).clear()
    motion = globals().get("_FULLMAP_MOTION")
    driver = getattr(motion, "driver", None)
    if driver is not None and hasattr(driver, "release_held"):
        # driver 追踪的键 + state 登记的键取并集释放；同时收尾方向区间，
        # 否则下一帧会把已松开的旧方向误当成仍在惯性移动，标定的 dir 也会失真。
        try:
            _released = set(driver.release_held() or ())
        except Exception:
            _released = set()
        for key in sorted(_state_held - _released):
            try:
                kb.up(key)
            except Exception:
                pass
        return
    # 兜底（驱动不支持按键追踪 / 尚未创建）：维持旧行为四个方向全补发
    for key in _DL_HOLD_KEYS:
        try:
            kb.up(key)
        except Exception:
            pass
    if driver is not None and hasattr(driver, "force_release"):
        driver.force_release()
    elif driver is not None and hasattr(driver, "_held"):
        driver._held = None


_MM_SNAPSHOT_CACHE = {"at": 0.0, "snap": None}
_MM_SNAPSHOT_TTL_S = 0.025      # 同一控制循环内复用 25ms：走位 10ms 循环每圈最多读一次盘


def _minimap_snapshot():
    """读取宿主发布的小地图状态（黄菱形/红圆/橙圆）；没有就返回 None。

    走位等阻塞循环每 10ms 会调多个 getter（pos/platform/snapped/scale…），
    每个 getter 都走这里；MinimapAPI.latest 每次都是 open+json.load 读盘，
    不做缓存时约 800+ 次/秒。这里按 25ms 复用同一快照，把读盘降到 ≤40 次/秒。
    """
    api = globals().get("minimap")
    if api is None:
        return None
    now = time.monotonic()
    if now - float(_MM_SNAPSHOT_CACHE.get("at") or 0.0) < _MM_SNAPSHOT_TTL_S:
        return _MM_SNAPSHOT_CACHE.get("snap")
    try:
        snap = api.latest(CONFIG["max_age_ms"])
    except Exception as exc:
        _log_once_platform("minimap_error", f"读取小地图状态失败（忽略）：{exc}")
        snap = None
    _MM_SNAPSHOT_CACHE["at"] = now
    _MM_SNAPSHOT_CACHE["snap"] = snap
    return snap


def _log_once_platform(key, text):
    if key in _PLATFORM_LOGGED:
        return
    _PLATFORM_LOGGED.add(key)
    log(text)


# ---- 小地图帧率需求（脚本 → 宿主，单向） ---- #
# 宿主读取 app/runtime_demand.json 后动态调整小地图 CV 节拍。
# 爬绳/切层需要高帧率（跳跃滞空只有约 0.5s），走位/站桩可以降频省 CPU。
# 宿主源码运行时 app_dir() = outputs/（与 minimap_state.json 同目录），
# 脚本在 outputs/examples，所以需求文件写到上一级 outputs/。
_MINIMAP_DEMAND_PATH = os.path.normpath(os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "runtime_demand.json"))


def _minimap_demand_hz(state, mode) -> float:
    """小地图帧率需求（Hz）：#8 起任何状态/模式都不再降频，固定给上限 30。

    旧逻辑按 jc 2Hz / 攻击 10Hz / 走位 15Hz / 爬绳 30Hz 分档降频，巡路走位与跳抓
    实际只拿到 12~15Hz 观测，滞后被拉长；现在宿主也不再按此限帧，来帧就算。
    """
    return 30.0


def _publish_minimap_demand(state, hz: float) -> None:
    """把帧率需求 + realme 锚点门控椭圆原子写盘（0.1s 节流）。"""
    now = time.monotonic()
    hz = float(hz)
    prev = float(state.get("mm_demand_hz") or 0.0)
    gate = state.get("rp_gate")
    gatev = ([round(float(v), 1) for v in gate]
             if gate is not None and len(gate) == 4 else None)
    if (abs(prev - hz) < 0.1
            and gatev == (state.get("mm_demand_gate") or None)
            and now - float(state.get("mm_demand_at") or 0.0) < 0.1):
        return
    state["mm_demand_hz"] = hz
    state["mm_demand_gate"] = gatev
    state["mm_demand_at"] = now
    try:
        tmp = _MINIMAP_DEMAND_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"minimap_hz": hz, "realme_gate": gatev,
                       "updated_at": time.time()}, fh)
        os.replace(tmp, _MINIMAP_DEMAND_PATH)
    except OSError:
        return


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


_ATK_DIAG_INTERVAL_S = 2.0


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


def _point_to_mm_px(mm, point):
    """把 {nx,ny} 或 {x,y,zone_w,zone_h} 换成当前小地图局部像素；无效返回 None。"""
    if not isinstance(point, dict):
        return None
    size = getattr(mm, "size", None) or (0, 0)
    zw, zh = int(size[0]), int(size[1])
    if zw <= 0 or zh <= 0:
        return None
    nx, ny = point.get("nx"), point.get("ny")
    if nx is not None and ny is not None:
        return float(nx) * zw, float(ny) * zh
    px, py = point.get("x"), point.get("y")
    if px is None or py is None:
        return None
    sw = int(point.get("zone_w") or zw) or zw
    sh = int(point.get("zone_h") or zh) or zh
    return float(px) * zw / sw, float(py) * zh / sh


def _platform_target(mm, settings):
    """平台中心换算成当前小地图局部像素；未设置返回 None。"""
    center = settings.get("center") or CONFIG["platform_center"] or {}
    return _point_to_mm_px(mm, center)


def _tap_jump(reason: str, state=None) -> bool:
    """补跳一次；启动缓冲期/已挂绳时直接跳过，返回是否真的跳了。"""
    if state is not None and state.get("dl_on_rope"):
        _diag(f"已挂在绳子上，取消补跳：{reason}")
        return False
    try:
        grace = float(CONFIG.get("jump_startup_grace_s", 2.0) or 0.0)
    except (TypeError, ValueError):
        grace = 0.0
    if grace > 0.0 and time.monotonic() - _SCRIPT_START_AT < grace:
        _diag(f"启动 {grace:.1f}s 内不补跳：{reason}")
        return False
    key = str(CONFIG["jump_key"] or "c")
    try:
        # 区间直传，由 _tap_key 内一次采样（此前先 _jump_hold_ms 采样再
        # 经 _tap_key 二次右偏，方差叠加导致按住时长过散）
        _tap_key(key, f"补跳 {key.upper()}",
                 CONFIG.get("platform_jump_hold_ms") or (100.0, 200.0))
        _diag(f"平台移动卡住（{reason}），补跳 {key.upper()}")
        return True
    except Exception as exc:
        log(f"补跳 {key.upper()} 失败（忽略）：{exc}")
        return False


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


def _do_platform_jump(state, dist, dy, seq, reason, *, patrol,
                      keep_dir=False, wait_for_mm=True, mode="move") -> bool:
    """执行一次补跳。

    - keep_dir=True：巡逻边走边跳，不松方向键、不进入“等下一帧评估”的阻塞；
    - wait_for_mm=True：补跳后等到新的小地图帧再继续决策（平台/巡逻走位）；
    - mode 用于区分“走位补跳”和“平台中心垂直补跳”，避免互相评估。
    """
    st = _jump_state(state)
    now = time.monotonic()
    if state.get("dl_on_rope"):
        return False           # 在绳子上：任何补跳都等于主动下绳
    if keep_dir:
        if not CONFIG.get("jump_budget_enabled", True):
            return _tap_jump(reason, state)
        if now < float(st.get("skip_until") or 0.0):
            _diag(f"补跳暂停中，跳过低优先级补跳：{reason}")
            return False
        if not _tap_jump(reason, state):
            return False
        st["count"] = int(st.get("count", 0)) + 1
        return True
    if now < float(st.get("skip_until") or 0.0):
        _diag(f"补跳暂停中，跳过：{reason}")
        return False
    _release_dir(state, "补跳前松开方向键")
    if not _tap_jump(reason, state):
        return False
    st.update({"pending": True, "mode": mode, "pre_dist": float(dist),
               "pre_dy": float(dy), "pre_seq": seq, "at": now})
    st["count"] = int(st.get("count", 0)) + 1
    if wait_for_mm:
        state["plat_wait_after_jump"] = True
        state["plat_jump_seq"] = seq
    return True


def _eval_platform_jump(state, dist, seq, *, patrol, mode="move") -> None:
    """新识别帧到达后评估上次补跳有没有缩短距离；连续无效则暂停/放弃。"""
    st = _jump_state(state)
    if not CONFIG.get("jump_budget_enabled", True):
        st["pending"] = False
        return
    if not st.get("pending") or st.get("mode") != mode:
        return
    if seq is None or seq == st.get("pre_seq"):
        return
    st["pending"] = False
    try:
        gain = float(st.get("pre_dist") or 0.0) - float(dist)
    except (TypeError, ValueError):
        gain = 0.0
    key = "patrol_jump_min_gain_px" if patrol else "platform_jump_min_gain_px"
    min_gain = max(0.0, float(CONFIG.get(key, 1.0)))
    if gain >= min_gain:
        st["no_gain"] = 0
        st["last_gain"] = gain
        _diag(f"补跳有效：距离缩短 {gain:.1f}px（阈值 {min_gain:g}px）")
        return
    st["no_gain"] = int(st.get("no_gain", 0)) + 1
    limit = max(1, int(CONFIG.get("platform_jump_no_gain_limit", 3)))
    _diag(f"补跳未见效：{st['no_gain']}/{limit}（收益 {gain:+.1f}px）")
    if st["no_gain"] < limit:
        return
    st["no_gain"] = 0
    if patrol:
        skip_s = max(0.0, float(CONFIG.get("patrol_jump_skip_s", 8.0)))
        lock = state.get("patrol_lock") or {}
        if lock.get("box") is not None:
            _patrol_skip_add(state, lock["box"], skip_s)
            _diag(f"[巡逻] 连续 {limit} 次补跳没有缩短距离，"
                f"放弃该目标 {skip_s:.0f}s")
        _patrol_clear_lock(state, "补跳无收益")
    else:
        wait_s = max(0.0, float(CONFIG.get("platform_jump_abandon_s", 8.0)))
        st["skip_until"] = time.monotonic() + wait_s
        log(f"[补跳] 连续 {limit} 次没有缩短距离，暂停补跳 {wait_s:.0f}s")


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
        reach = max(float(ATTACK_RANGE.get("left", 0.0)),
                    float(ATTACK_RANGE.get("right", 0.0)))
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


def _maybe_center_vertical_jump(state, snap, mm, now) -> None:
    """平台中心：攻击 probe 没命中时，按纵向差补跳对位（带收益评估）。"""
    st = _jump_state(state)
    dy = _nearest_monster_dy(snap, state, mm)
    if st.get("pending") and st.get("mode") == "center":
        if dy is not None:
            _eval_platform_jump(state, abs(dy), getattr(snap, "seq", None),
                                patrol=False, mode="center")
    if not CONFIG.get("jump_budget_enabled", True):
        return
    if dy is None or st.get("pending"):
        return
    try:
        threshold = max(0.0, float(CONFIG.get("platform_center_jump_dy_px", 12.0)))
    except (TypeError, ValueError):
        threshold = 12.0
    if threshold <= 0.0 or abs(dy) <= threshold:
        return
    if now < float(state.get("platform_next_jump", 0.0)):
        return
    state["platform_next_jump"] = now + _rand_s(
        CONFIG["platform_jump_cooldown_s"])
    _do_platform_jump(state, abs(dy), dy, getattr(snap, "seq", None),
                      f"平台中心纵向偏差 {dy:+.0f}px", patrol=False,
                      wait_for_mm=False, mode="center")


def _rest_jump_key() -> str:
    return str(CONFIG["jump_key"] or "c")


def _hold_rest_jump(state) -> None:
    """前往休息点期间持续按住跳跃键（只 down 一次，重复调用安全）。"""
    if state.get("rest_jump_held"):
        return
    key = _rest_jump_key()
    if CONFIG.get("human_enabled", True):
        sleep(_rand_ms(CONFIG.get("human_move_start_ms", (80, 240))))
    try:
        kb.down(key)
        state["rest_jump_held"] = True
        _diag(f"前往休息点：持续按住跳跃键 {key.upper()}")
    except Exception as exc:
        state["rest_jump_held"] = False
        log(f"按住跳跃键 {key.upper()} 失败（忽略）：{exc}")


def _release_rest_jump(state, reason: str = "") -> None:
    """松开前往休息点时按住的跳跃键；重复调用安全。

    离开前往阶段、到达、关闭休息点、停止/异常退出都必须调用，保证不卡键。
    """
    if not state.get("rest_jump_held"):
        state["rest_jump_held"] = False
        return
    key = _rest_jump_key()
    try:
        kb.up(key)
        _diag(f"已松开跳跃键 {key}" + (f"（{reason}）" if reason else ""))
    except Exception as exc:
        log(f"松开跳跃键 {key} 失败（停止时会兜底释放）：{exc}")
    finally:
        state["rest_jump_held"] = False


def _repress_rest_jump(state, reason: str) -> None:
    """持续按住期间卡住：短暂松开再按下触发下一跳，最终仍可被正常释放。"""
    key = _rest_jump_key()
    try:
        if state.get("rest_jump_held"):
            kb.up(key)
        sleep(_human_hold_s(0.03, sigma=0.25))
        kb.down(key)
        state["rest_jump_held"] = True
        _diag(f"前往休息点卡住（{reason}）：重按跳跃键 {key.upper()}")
    except Exception as exc:
        state["rest_jump_held"] = False
        log(f"重按跳跃键 {key.upper()} 失败（忽略）：{exc}")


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


_REST_LOG_INTERVAL_S = 5.0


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


def _rest_travel(state, mm, tx: float, ty: float, radius: float, now: float):
    """同时修正 X/Y 走向休息点范围；返回 (是否在范围内, dx, dy)。

    X：沿用平台连续按住的 seq 决策 / 速度在线估计 / blind 提前量。
    跳跃：先「接近」阶段只普通走位；水平距离进入 rest_jump_start_px 后才
       切到「跳跃靠近」持续按跳（目标在下方时松开下落）。返回同规则。
    休息点按半径 radius 的圆当范围。
    """
    me = mm.me
    dx = float(me["cx"]) - float(tx)
    dy = float(me["cy"]) - float(ty)
    radius = max(1.0, float(radius))
    if dx * dx + dy * dy <= radius * radius:
        _release_dir(state, "已进入休息点范围")
        state["rest_seq"] = None
        state["rest_stuck_t0"] = None
        state["rest_stuck_n"] = 0
        state["rest_wait_after_jump"] = False
        state["rest_detour_until"] = 0.0
        return True, dx, dy

    # 需要下落却卡住时，短时反向走一小段找落脚点
    detour_until = float(state.get("rest_detour_until") or 0.0)
    if detour_until > now:
        _release_rest_jump(state, "绕行找下落点")
        return False, dx, dy
    if detour_until:
        state["rest_detour_until"] = 0.0
        _release_dir(state, "绕行结束")

    seq = getattr(mm, "seq", None)
    # 补跳后等一帧新识别结果，避免用旧位置立刻继续按
    if state.get("rest_wait_after_jump"):
        if seq is None or seq == state.get("rest_jump_seq"):
            return False, dx, dy
        state["rest_wait_after_jump"] = False
    # 同一识别帧只维持按键状态，不重复决策
    if seq is not None and seq == state.get("rest_seq"):
        return False, dx, dy
    if seq is not None:
        state["rest_seq"] = seq

    enter_px = float(CONFIG["platform_hold_enter_px"])
    dir_dead = max(1.0, min(enter_px, radius * 0.6))
    y_dead = max(1.0, radius * 0.5)
    need_up = dy > y_dead          # y 向下：角色比目标更靠下 → 需要上跳
    need_down = dy < -y_dead       # 角色比目标更靠上 → 需要下落

    # 水平速度在线估计（与平台挂机同一套）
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
    release_band = max(float(CONFIG["platform_hold_release_px"]),
                       float(CONFIG["platform_deadband_px"]), blind)
    release_band = min(release_band, max(1.0, radius * 0.5))
    start_dir = ("left" if dx > 0 else "right") if abs(dx) > dir_dead else None
    if held is not None:
        same_dir = ((dx > 0 and held == "left") or (dx < 0 and held == "right"))
        if abs(dx) <= release_band or (not same_dir and start_dir is None):
            _release_dir(state, "水平到位" if same_dir else "回到死区")
            held = None
        elif not same_dir:
            # 需要转身：不提前松键，交给 _press_dir 做「惯性跟随→收脚→转向」
            # 的连续过渡，避免松键后原地等识别节拍。
            held = None
    if held is None and start_dir is not None:
        _press_dir(state, start_dir,
                   f"距休息点 dx={dx:+.1f} dy={dy:+.1f}")
        held = start_dir

    # 阶段：先普通走位接近；水平进入 jump_start_px 后才持续跳跃靠近
    jump_start = float(CONFIG.get("rest_jump_start_px", 40.0))
    near = abs(dx) <= max(1.0, jump_start)
    state["rest_move_phase"] = "跳跃靠近" if near else "接近"
    if near:
        if need_down:
            _release_rest_jump(state, "目标在下方，先下落")
        else:
            _hold_rest_jump(state)
    else:
        # 接近阶段不按跳跃，避免一路跳过去
        _release_rest_jump(state, "接近阶段不跳")

    # 卡住：窗内 |dx|+|dy| 没有缩短就处理
    moving = held is not None or need_up or need_down
    if moving:
        if state.get("rest_stuck_t0") is None:
            state["rest_stuck_t0"] = now
            state["rest_stuck_dist"] = abs(dx) + abs(dy)
        elif now - float(state["rest_stuck_t0"]) >= CONFIG["platform_stuck_window_s"]:
            progressed = float(state.get("rest_stuck_dist",
                                         abs(dx) + abs(dy))) - (abs(dx) + abs(dy))
            if progressed < 1.0:
                state["rest_stuck_n"] = int(state.get("rest_stuck_n", 0)) + 1
            else:
                state["rest_stuck_n"] = 0
            state["rest_stuck_t0"] = now
            state["rest_stuck_dist"] = abs(dx) + abs(dy)
            if state["rest_stuck_n"] >= CONFIG["platform_stuck_attempts"]:
                state["rest_stuck_n"] = 0
                state["rest_stuck_t0"] = None
                if need_down:
                    # 目标在下方但踩不到：反向走一段找下落点
                    _release_rest_jump(state, "卡住，反向找下落点")
                    reverse = "left" if dx >= 0 else "right"
                    _press_dir(state, reverse, "卡住反向找下落点")
                    state["rest_detour_until"] = now + _rest_detour_s()
                elif near:
                    _repress_rest_jump(state, "跳跃靠近连续没有进展")
                    state["rest_wait_after_jump"] = True
                    state["rest_jump_seq"] = seq
                else:
                    # 接近阶段卡住：只补跳一次，不进入持续跳跃
                    _tap_jump("接近阶段卡住，补跳一次", state)
                    state["rest_wait_after_jump"] = True
                    state["rest_jump_seq"] = seq
    else:
        state["rest_stuck_t0"] = None
        state["rest_stuck_n"] = 0
    return False, dx, dy


def _rest_tick(state, snap, mm, settings) -> bool:
    """休息点状态机；返回 True 表示本帧由休息接管，调用方不要再跑平台/巡逻。

    阶段：grind（按当前模式挂机）→ going（水平走到休息点 X）→ resting（休息）。
    两个时长每次都按基准 ±rest_jitter_pct 重新随机，日志带本次实际时长。
    """
    state.setdefault("rest_phase", "grind")
    state.setdefault("rest_since", 0.0)
    state.setdefault("rest_dur", 0.0)
    state.setdefault("rest_jumped", False)
    state.setdefault("rest_log_at", 0.0)
    state.setdefault("rest_seq", None)
    state.setdefault("rest_point_px", None)

    (enabled, point, grind_s, rest_s,
     arrive_px, radius_px, jump_start_px, jitter_pct) = _rest_conf(settings)
    phase = str(state.get("rest_phase") or "grind")
    if not enabled:
        if phase in ("going", "resting"):
            _release_inputs(state, "休息点已关闭")
            log("[休息] 已关闭：恢复纯挂机")
        else:
            # 兜底：挂机阶段若还残留跳跃按住状态也要松开
            _release_rest_jump(state, "休息点已关闭")
        state["rest_phase"] = "grind"
        state["rest_since"] = 0.0
        state["rest_dur"] = 0.0
        state["rest_jumped"] = False
        state["rest_returning"] = False
        state["rest_pause_at"] = 0.0
        state["rest_log_at"] = 0.0
        state["rest_point_px"] = None
        return False

    now = time.monotonic()
    target = _point_to_mm_px(mm, point) if mm is not None else None
    if target is not None:
        state["rest_point_px"] = (float(target[0]), float(target[1]))

    if phase == "grind":
        if float(state.get("rest_dur") or 0.0) <= 0.0:
            dur = _jitter_duration(grind_s, jitter_pct)
            state["rest_dur"] = dur
            state["rest_since"] = now
            state["rest_log_at"] = now
            state["rest_jumped"] = False
            state["rest_seq"] = None
            state["rest_returning"] = False
            state["rest_pause_at"] = 0.0
            _release_rest_jump(state, "挂机阶段")
            log(f"[休息] 阶段=挂机 本次随机={dur:.0f}s"
                f"（基准 {grind_s:.0f}s ±{jitter_pct * 100:.0f}%）")
            if target is None and not state.get("rest_warned"):
                state["rest_warned"] = True
                log("[休息] 休息点未设置：保持纯挂机"
                    "（请在界面「放大选休息点…」设置坐标）")
            elif target is not None:
                state["rest_warned"] = False
        remaining = float(state["rest_dur"]) - (
            now - float(state.get("rest_since") or now))
        if now - float(state.get("rest_log_at") or 0.0) >= _REST_LOG_INTERVAL_S:
            state["rest_log_at"] = now
            log(f"[休息] 阶段=挂机 剩余 {max(0.0, remaining):.0f}s")
        if remaining > 0.0:
            return False
        if target is None:
            state["rest_dur"] = 0.0     # 没有休息点：下帧重新随机挂机时长
            return False
        _release_inputs(state, "挂机时间到，前往休息点")
        state["rest_phase"] = "going"
        state["rest_jumped"] = False
        state["rest_since"] = now
        state["rest_log_at"] = now
        state["rest_seq"] = None
        state["rest_wait_after_jump"] = False
        state["rest_stuck_t0"] = None
        state["rest_stuck_n"] = 0
        state["rest_detour_until"] = 0.0
        state["rest_returning"] = False
        state["rest_pause_at"] = 0.0
        state["rest_move_phase"] = "接近"
        state["plat_seq"] = None
        state["plat_wait_after_jump"] = False
        _reset_jump_state(state, "休息前往")
        log(f"[休息] 阶段=前往休息点/接近 目标=({target[0]:.0f},{target[1]:.0f}) "
            f"半径 {radius_px:.1f}px，水平进入 {jump_start_px:.0f}px 后才跳跃"
            "（小地图像素）")
        return True

    if phase == "going":
        if mm is None or mm.me is None:
            _release_inputs(state, "前往休息点：小地图看不到角色")
            if now - float(state.get("rest_log_at") or 0.0) >= _REST_LOG_INTERVAL_S:
                state["rest_log_at"] = now
                log("[休息] 阶段=前往休息点：小地图看不到角色，等待"
                    + _mm_diag_text(mm))
            return True
        if target is None:
            log("[休息] 前往休息点失败：休息点坐标无效，回到挂机")
            _release_inputs(state, "休息点坐标无效")
            state["rest_phase"] = "grind"
            state["rest_dur"] = 0.0
            return False
        if state.get("jc_suppress"):
            _release_inputs(state, "jc 抑制")
            return True
        # 前往途中按需要持续跳跃，X/Y 两个方向一起修正
        in_range, dx, dy = _rest_travel(
            state, mm, target[0], target[1], radius_px, now)
        if in_range:
            _release_inputs(state, "到达休息点，松开跳跃键")
            key = _rest_jump_key()
            state["rest_jumped"] = True
            state["rest_returning"] = False
            state["rest_pause_at"] = 0.0
            log(f"[休息] 到达休息点 目标=({target[0]:.0f},{target[1]:.0f}) "
                f"dx={dx:+.1f} dy={dy:+.1f} 在范围内=是（半径 {radius_px:.1f}px），"
                f"已松开跳跃键 {key.upper()}，开始休息")
            dur = _jitter_duration(rest_s, jitter_pct)
            state["rest_phase"] = "resting"
            state["rest_since"] = time.monotonic()
            state["rest_dur"] = dur
            state["rest_log_at"] = time.monotonic()
            log(f"[休息] 阶段=休息中 本次随机={dur:.0f}s"
                f"（基准 {rest_s:.0f}s ±{jitter_pct * 100:.0f}%）")
            return True
        if now - float(state.get("rest_log_at") or 0.0) >= _REST_LOG_INTERVAL_S:
            state["rest_log_at"] = now
            log(f"[休息] 阶段=前往休息点/{state.get('rest_move_phase') or '接近'} "
                f"目标=({target[0]:.0f},{target[1]:.0f}) "
                f"dx={dx:+.1f} dy={dy:+.1f} 在范围内=否（半径 {radius_px:.1f}px），"
                f"按住={state.get('plat_dir') or '无'}")
        return True

    # resting：先确认仍在休息点范围内；离开则自动回位（倒计时暂停）
    offs = _rest_offsets(mm, target)
    in_range_txt = "未知"
    if offs is not None:
        dx, dy = offs
        if dx * dx + dy * dy > radius_px * radius_px:
            in_range_txt = "否"
            if not state.get("rest_returning"):
                state["rest_returning"] = True
                state["rest_pause_at"] = now
                log(f"[休息] 离开休息点范围 目标=({target[0]:.0f},{target[1]:.0f}) "
                    f"dx={dx:+.1f} dy={dy:+.1f} 在范围内=否"
                    f"（半径 {radius_px:.1f}px） → 回位（先接近，"
                    f"{jump_start_px:.0f}px 内再跳跃），倒计时暂停")
            _rest_travel(state, mm, target[0], target[1], radius_px, now)
            if now - float(state.get("rest_log_at") or 0.0) >= _REST_LOG_INTERVAL_S:
                state["rest_log_at"] = now
                log(f"[休息] 回位/{state.get('rest_move_phase') or '接近'} "
                    f"目标=({target[0]:.0f},{target[1]:.0f}) "
                    f"dx={dx:+.1f} dy={dy:+.1f} 在范围内=否"
                    f"（半径 {radius_px:.1f}px），按住={state.get('plat_dir') or '无'}")
            return True
        in_range_txt = "是"
        if state.get("rest_returning"):
            pause = now - float(state.get("rest_pause_at") or now)
            state["rest_since"] = float(state.get("rest_since") or now) + pause
            state["rest_returning"] = False
            state["rest_pause_at"] = 0.0
            _release_inputs(state, "已回到休息点范围")
            log(f"[休息] 回到范围 dx={dx:+.1f} dy={dy:+.1f} "
                f"在范围内=是（半径 {radius_px:.1f}px），继续倒计时")
    else:
        # 看不到角色：无法回位，释放按键但继续倒计时
        _release_inputs(state, "休息中：小地图看不到角色")
    _release_rest_jump(state, "休息中")
    remaining = float(state.get("rest_dur") or 0.0) - (
        now - float(state.get("rest_since") or now))
    if now - float(state.get("rest_log_at") or 0.0) >= _REST_LOG_INTERVAL_S:
        state["rest_log_at"] = now
        log(f"[休息] 阶段=休息中 剩余 {max(0.0, remaining):.0f}s "
            f"在范围内={in_range_txt}（半径 {radius_px:.1f}px）")
    if remaining > 0.0:
        return True
    state["rest_phase"] = "grind"
    state["rest_dur"] = 0.0
    state["rest_since"] = now
    state["rest_log_at"] = 0.0
    state["rest_jumped"] = False
    state["rest_seq"] = None
    state["rest_returning"] = False
    state["rest_pause_at"] = 0.0
    state["plat_seq"] = None
    log("[休息] 休息结束 → 回到挂机")
    return False


def _box_center(b):
    return ((float(b[0]) + float(b[2])) / 2.0,
            (float(b[1]) + float(b[3])) / 2.0)


def _box_iou(a, b) -> float:
    if not a or not b:
        return 0.0
    x1, y1 = max(a[0], b[0]), max(a[1], b[1])
    x2, y2 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    aa = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    bb = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    union = aa + bb - inter
    return inter / union if union > 0 else 0.0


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
        rng = {side: max(0.0, float(ATTACK_RANGE.get(side, 0)) - float(margin))
               for side in ("up", "down", "left", "right")}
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


def _tap_dir_once(state, key: str, hold_ms: float | None = None,
                  max_hold_ms: float | None = None) -> float:
    """锁定目标时只按一次方向键（拟人化随机按住），锁定期内不再重复按。

    保护：反方向键还按着时先松开——_tap_dir_once 自己不释放反方向键，
    若残留 right 再点 left，游戏里会左右同时按住、角色原地抽搐。
    """
    min_s = (float(CONFIG.get("human_min_press_ms", 60)) / 1000.0
             if CONFIG.get("human_enabled", True) else 0.0)
    if hold_ms is None:
        ms = max(_tap_hold_ms(), min_s * 1000.0)
    else:
        ms = _human_hold_s(
            float(hold_ms) / 1000.0, min_s=min_s,
            max_s=None if max_hold_ms is None else float(max_hold_ms) / 1000.0,
        ) * 1000.0
    opposite = "right" if key == "left" else ("left" if key == "right" else None)
    if opposite:
        def _release_reverse():
            if (state.get("dir_held") == opposite
                    or state.get("plat_dir") == opposite):
                _release_dir(state, "点按反方向前先收脚")
            if opposite in (state.get("dl_dirs") or ()):
                _dl_dir_up(state, opposite)

        reverse_held = bool(
            state.get("dir_held") == opposite
            or state.get("plat_dir") == opposite
            or opposite in (state.get("dl_dirs") or ()))
        if CONFIG.get("human_enabled", True):
            _human_turn_transition(
                state, key, old_key=opposite if reverse_held else "",
                release=_release_reverse)
        else:
            _release_reverse()
    try:
        kb.down(key)
        sleep(ms / 1000.0)
        kb.up(key)
        state["dir_tap"] = key
        # 方向点按后角色已转向该侧：先记下朝向，下一帧模型后缀会再校正。
        state["realme_facing"] = key
        state["realme_facing_at"] = time.monotonic()
        state["facing_cmd_at"] = time.monotonic()
    except Exception as exc:
        log(f"按方向键 {key.upper()} 失败（忽略）：{exc}")
    return ms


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
            state["atk_break_at"] = _bnow + _rand_ms(
                CONFIG.get("human_attack_break_interval_s", (12.0, 35.0)))
        elif _bnow >= float(_bnxt):
            if random.random() < float(CONFIG.get("human_attack_break_prob", 0.5)):
                _bd = _rand_ms(CONFIG.get("human_attack_break_s", (0.15, 0.45)))
                state["atk_break_until"] = _bnow + _bd
                state["atk_break_at"] = _bnow + _bd + _rand_ms(
                    CONFIG.get("human_attack_break_interval_s", (12.0, 35.0)))
                _z_release(state, f"拟人化：攻击休息 {_bd:.2f}s")
                return
            state["atk_break_at"] = _bnow + _rand_ms(
                CONFIG.get("human_attack_break_interval_s", (12.0, 35.0)))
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
    else:
        hist[-1] = (seq, now, cx, cy)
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
            lock["lead_s"] = 0.0 if random.random() < 0.15 else _rand_ms(raw)
        else:
            lock["lead_s"] = max(0.0, float(raw))
    lead = max(0.0, min(0.30, float(lock.get("lead_s") or 0.0)))
    return cx + vx * lead, cy + vy * lead, vx, vy


def _log_keep_lock(state, near_pct, margin) -> None:
    """锁定迟滞的限频日志：每 2 秒最多一条。"""
    now = time.monotonic()
    if now - float(state.get("atk_keep_log_at", 0.0)) < 2.0:
        return
    state["atk_keep_log_at"] = now
    _diag(f"[攻击] 保持锁定（新目标仅近 {near_pct:.0f}%，"
        f"阈值 {margin * 100:.0f}%）")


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
