# -*- coding: utf-8 -*-
"""demo_follow_me 語意模組：角色移動、跳躍、爬繩梯、全圖巡路與卡點脫困。"""



def _um_state_path() -> str:
    """UM 状态文件路径：优先宿主注入的 um_state_path，兜底脚本上一级（outputs/）。"""
    injected = globals().get("um_state_path")
    if injected:
        return str(injected)
    script_file = str(globals().get("__file__") or "")
    if script_file:
        return os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(script_file))), UM_STATE_NAME)
    return ""


def _um_move_kwargs_direct() -> dict:
    """直达（指令级）移动的拟人化参数：校准等一次性跳变路径用。

    这类路径没有指针平滑层推进，拟人化由 InputCore 全权负责
    （换向惯性/枢轴 + 右偏分段 + 落点过冲）。
    """
    human, lognorm = _um_mouse_human_on()
    if not human:
        return {"human": False, "lognorm": False}
    return {
        "human": True, "lognorm": lognorm,
        "step_px": float(CONFIG.get("um_mouse_step_px", 30.0)),
        "step_sigma": float(CONFIG.get("um_mouse_step_sigma", 0.45)),
        "gap_ms": CONFIG.get("um_mouse_gap_ms", (5, 15)),
        "turn_follow_px": CONFIG.get("um_mouse_turn_follow_px", (3, 10)),
        "turn_windup_ms": CONFIG.get("um_mouse_turn_windup_ms", (20, 60)),
        "overshoot_px": CONFIG.get("um_mouse_overshoot_px", (2, 8)),
        "overshoot_prob": float(CONFIG.get("um_mouse_overshoot_prob", 0.3)),
        "max_steps": int(CONFIG.get("um_mouse_max_steps", 10)),
    }


def _um_move_kwargs() -> dict:
    """指针平滑层内层参数：平滑开启时内层直通，避免双层拟人化叠加。

    轨迹拟人化（连续微步+弧线+比例减速+微抖+换向枢轴/微停顿/自然过冲）
    由平滑层全权负责；平滑关闭时才退回 InputCore 指令级拟人化兜底。
    human 总开关关闭时两种情况都直接走瞬时跳转。
    """
    if (CONFIG.get("human_enabled", True)
            and CONFIG.get("pointer_smooth_enabled", True)):
        return {"human": False, "lognorm": False}
    return _um_move_kwargs_direct()


def _ptr_trail_path() -> str:
    """鼠标轨迹文件：与 um_state.json 同目录（outputs/）。"""
    um_path = _um_state_path()
    if um_path:
        folder = os.path.dirname(os.path.abspath(um_path))
    else:
        script_file = str(globals().get("__file__") or "")
        if not script_file:
            return ""
        folder = os.path.dirname(os.path.dirname(os.path.abspath(script_file)))
    return os.path.join(folder, "pointer_trail.json")


def _ptr_state_path() -> str:
    """指针落点记忆文件：与 um_state.json 同目录（outputs/）。"""
    um_path = _um_state_path()
    if um_path:
        folder = os.path.dirname(os.path.abspath(um_path))
    else:
        script_file = str(globals().get("__file__") or "")
        if not script_file:
            return ""
        folder = os.path.dirname(os.path.dirname(os.path.abspath(script_file)))
    return os.path.join(folder, "mouse_cursor_state.json")


def _ptr_step(state, tx: float, ty: float, info) -> bool:
    """朝屏幕目标推进一步（≤pointer_step_max_px），返回 True=已到达。

    关闭 pointer_smooth_enabled 时退化为旧行为（一次性到位）。
    """
    mouse = globals().get("ms")
    if mouse is None:
        return False
    rect = _ptr_client_rect(info)
    if rect is None:
        return False
    frame = info.get("frame_size") if isinstance(info, dict) else None
    if not CONFIG.get("pointer_smooth_enabled", True):
        ok = bool(mouse.move_to_screen(int(round(tx)), int(round(ty)), rect,
                                      frame, **_um_move_kwargs()))
        if ok:
            state["ptr_x"], state["ptr_y"] = float(tx), float(ty)
            _ptr_save(state, info)
            _ptr_trail_add(state, tx, ty)
        return ok
    if not _ptr_ensure(state, tx, ty, info):
        return False
    # 手部微停顿：推进中偶尔短暂停一下（右偏时长），避免匀速连滑
    _pnow = time.monotonic()
    if _pnow < float(state.get("ptr_pause_until") or 0.0):
        return False
    cx = float(state.get("ptr_x"))
    cy = float(state.get("ptr_y"))
    tx, ty = float(tx), float(ty)
    dx, dy = tx - cx, ty - cy
    dist = math.hypot(dx, dy)
    # 目标跳动较大时重抽弧线方向与到点阈值；小幅更新沿用同一条轨迹参数
    last = state.get("ptr_last_target")
    retarget = max(1.0, float(CONFIG.get("pointer_curve_retarget_px", 40.0)))
    if (not isinstance(last, (list, tuple)) or len(last) < 2
            or math.hypot(tx - float(last[0]), ty - float(last[1])) > retarget):
        state["ptr_last_target"] = (tx, ty)
        # 大幅换向枢轴（自 InputCore 转身结构吸收）：新方向与上一步移动方向
        # 相反且剩余距离大时，先停一拍再转向，不出现"丝滑折返"。
        # 先更新 last_target 再 return，保证枢轴只停一次，不会每帧重复触发。
        prev_dir = state.get("ptr_dir")
        if (CONFIG.get("human_enabled", True)
                and isinstance(prev_dir, (list, tuple)) and len(prev_dir) == 2
                and dist > float(CONFIG.get("pointer_turn_min_dist_px", 40.0))
                and (float(prev_dir[0]) * dx + float(prev_dir[1]) * dy) < 0.0):
            state["ptr_pause_until"] = _pnow + _rand_ms(
                CONFIG.get("pointer_turn_windup_ms", (20, 60)))
            return False
        curve_max = max(0.0, float(CONFIG.get("pointer_curve_px", 14.0)))
        state["ptr_curve"] = random.uniform(-curve_max, curve_max)
        # 到点阈值也随机化（真人每次"停手"的精确度并不一致）
        arrive_base = max(0.5, float(CONFIG.get("pointer_arrive_px", 2.0)))
        arrive_jit = max(0.0, float(CONFIG.get("pointer_arrive_jitter_px", 1.0)))
        if arrive_jit > 0:
            arrive_base = min(4.0, max(0.5,
                                arrive_base + random.uniform(-arrive_jit, arrive_jit)))
        state["ptr_arrive_px"] = arrive_base
    arrive_px = float(state.get("ptr_arrive_px") or 0.0)
    if arrive_px <= 0:
        arrive_px = max(0.5, float(CONFIG.get("pointer_arrive_px", 2.0)))
    if dist <= arrive_px:
        # 已到位：静止微抖，避免光标完全钉死（幅度不超过到点阈值一半）
        _ptr_jitter(state, cx, cy, rect, frame, arrive_px)
        _ptr_save(state, info)
        return True
    # 速度模型：比例控制 + 远距离加速 + ±15% 随机
    step_max = max(1.0, float(CONFIG.get("pointer_step_max_px", 40.0)))
    if dist > float(CONFIG.get("pointer_boost_px", 240.0)):
        step_max = max(step_max, float(CONFIG.get("pointer_boost_step_px", 80.0)))
    step_min = max(1.0, float(CONFIG.get("pointer_speed_min_px", 6.0)))
    step = min(step_max, max(step_min, dist * 0.35))
    if CONFIG.get("human_enabled", True) and CONFIG.get("human_lognorm_enabled", True):
        step_factor = max(0.70, _human_hold_s(1.0, sigma=0.15, max_s=1.60))
    else:
        step_factor = random.uniform(0.85, 1.15)
    # 高速自然过冲（自 InputCore 落点过冲吸收）：快速接近时偶尔"刹车不及"
    # 越过目标 10~40%，下一帧由比例控制自然拉回，不做显式回拉动作。
    prev_step = float(state.get("ptr_last_step_px") or 0.0)
    _ov_p = (float(CONFIG.get("pointer_fast_overshoot_prob", 0.12))
             if (CONFIG.get("human_enabled", True)
                 and CONFIG.get("human_lognorm_enabled", True)) else 0.0)
    if (_ov_p > 0 and dist > 12.0 and prev_step >= 25.0
            and random.random() < _ov_p):
        step = dist * random.uniform(1.10, 1.40)
    else:
        step = min(dist, step * step_factor)
    state["ptr_last_step_px"] = step
    ux, uy = dx / dist, dy / dist
    # 轨迹弧线：朝向随机偏转，偏转角随剩余距离收敛（近目标回到直线）
    curve = float(state.get("ptr_curve") or 0.0)
    if curve:
        ang = math.atan2(curve * min(1.0, dist / 160.0), 160.0)
        ca, sa = math.cos(ang), math.sin(ang)
        ux, uy = ux * ca - uy * sa, ux * sa + uy * ca
    nx = cx + ux * step
    ny = cy + uy * step
    if not mouse.move_to_screen(int(round(nx)), int(round(ny)), rect, frame,
                                **_um_move_kwargs()):
        return False
    state["ptr_x"], state["ptr_y"] = nx, ny
    state["ptr_dir"] = (ux, uy)      # 方向历史：供大幅换向枢轴判定
    _ptr_trail_add(state, nx, ny)
    # 推进中低频"手部微停顿"：右偏时长，节奏不再是匀速连滑
    if (CONFIG.get("human_enabled", True)
            and random.random() < float(CONFIG.get("pointer_micro_pause_prob", 0.08))):
        state["ptr_pause_until"] = time.monotonic() + _rand_ms(
            CONFIG.get("pointer_micro_pause_ms", (30, 80)))
    if math.hypot(float(tx) - nx, float(ty) - ny) <= arrive_px:
        _ptr_save(state, info)
        return True
    return False


def _um_mouse_prewarm(state, info: dict) -> None:
    """shapes 每局第一次进入：点一下窗口正中心，抢远端窗口焦点。

    点击点固定取 UM 客户区的几何中心（宽高各一半），换算成屏幕坐标后
    经指针平滑走到位再点（与 UM 跟随共用同一套连续移动）；client_rect 缺失
    或无效时本局跳过，不猜屏幕坐标。预热失败只记日志，不影响本局跟随。
    """
    rect = info.get("client_rect")
    if not (isinstance(rect, (list, tuple)) and len(rect) >= 4):
        return          # 没有客户区就不猜屏幕坐标，本局跳过预热
    try:
        left, top = float(rect[0]), float(rect[1])
        width, height = float(rect[2]), float(rect[3])
        if width <= 1 or height <= 1:
            return
    except (TypeError, ValueError, IndexError):
        return
    try:
        if globals().get("ms") is None:
            return
        target = None
        dist = 0.0
        if CONFIG.get("um_prewarm_random", True):
            target, dist = _ptr_random_target(state, info, "um_prewarm_move_px")
        if target is None:
            # 关掉随机时保持旧行为：点客户区正中心
            cx, cy = width / 2.0, height / 2.0
            px = min(max(left + cx, left + 1), left + width - 1)
            py = min(max(top + cy, top + 1), top + height - 1)
            target = (px, py)
            where = "客户区中心"
        else:
            where = "识别区内随机移动"
        px, py = target
        _ptr_goto(state, px, py, info, click=True)
        log(f"[UM 鼠标] 预热点击={where} → screen=({px:.0f},{py:.0f})"
            + (f"（随机走 {dist:.0f}px）" if dist > 0 else ""))
    except Exception as exc:
        log(f"[UM 鼠标] 预热点击失败（不影响跟随）：{type(exc).__name__}: {exc}")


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


def _hard_release_move_keys(state, reason=""):
    """安全区返回/巡路动作收尾专用：物理松开全部仍按着的方向键并清空跟踪状态。

    _tap_dir_once / 瞬移等路径直接 kb.down 后若 up 失败，按键会卡在游戏里、
    且不在 dir_held/dl_dirs 里，普通 _release_inputs 松不掉 → 残留的 right
    与安全区返回的 left 互相抵消，角色原地不动甚至继续往外走。
    现在全图 MotionDriver 自己追踪物理按住的键（held_keys/release_held），
    只对真实按住的键补发 up；不再每帧无条件对四个方向键发空 up（25Hz×4 条输入帧）。
    """
    _fsm_hr = state.get("fullmap_fsm") if isinstance(state, dict) else None
    if (_fsm_hr is not None and hasattr(_fsm_hr, "cancel_async")
            and threading.current_thread().name != "fullmap-motion-exec"):
        try:
            _fsm_hr.cancel_async(timeout_s=0.3)
        except Exception:
            pass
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


def _log_once_platform(key, text):
    if key in _PLATFORM_LOGGED:
        return
    _PLATFORM_LOGGED.add(key)
    log(text)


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
    _pressed = False
    try:
        kb.down(key)
        _pressed = True
        sleep(ms / 1000.0)
        state["dir_tap"] = key
        # 方向点按后角色已转向该侧：先记下朝向，下一帧模型后缀会再校正。
        state["realme_facing"] = key
        state["realme_facing_at"] = time.monotonic()
        state["facing_cmd_at"] = time.monotonic()
    except Exception as exc:
        log(f"按方向键 {key.upper()} 失败（忽略）：{exc}")
    finally:
        if _pressed:
            try:
                kb.up(key)
            except Exception as exc:
                log(f"松开方向键 {key.upper()} 失败（忽略）：{exc}")
    return ms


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
                        else max(0.0, float(_combo)) / 1000.0)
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


def _patrol_teleport_tick(state, delta, seq, target, settings,
                          landing_guard=None,
                          ignore_probe_hit: bool = False) -> bool:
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
    if not ignore_probe_hit and probe and probe[0] and not state.get("jc_suppress"):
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
                             target, settings,
                             ignore_probe_hit=group_move):
        return
    _platform_tick(state, snap, mm, settings, patrol_delta=delta)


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


def _fullmap_visual_on_rope_sample(state, mm, *, max_age_s: float = 0.35,
                                   rope_x_tol: float = 48.0,
                                   rope_y_pad: float = 48.0):
    """视觉优先爬绳采样，返回 (verdict, ts, seq)：

    - 新鲜（<=max_age_s）且为 left/right → (False, ts, seq)，消除绳口假挂绳；
    - 新鲜且为 middle → 必须同时命中某根梯绳的 X 容差（±rope_x_tol）与
      Y 高度区间（[min(y1,y2)-rope_y_pad, max(y1,y2)+rope_y_pad]，按脚底 y+45），
      防止多层地图远层平地误判；无位置/无梯绳时返回 (None, ts, seq) 退回几何兜底；
    - 过期或缺失（漏检/遮挡）→ 返回 (None, None, None)。
    """
    if not isinstance(state, dict):
        return (None, None, None)
    import time as _time
    sample = state.get("realme_facing_model_sample")
    if isinstance(sample, tuple) and len(sample) >= 2:
        facing = sample[0]
        ts = sample[1]
        seq = sample[2] if len(sample) >= 3 else None
    else:
        facing = state.get("realme_facing_model")
        ts = state.get("realme_facing_model_at")
        seq = None
    if not facing or ts is None:
        return (None, None, None)
    try:
        ts_f = float(ts)
        age = _time.monotonic() - ts_f
    except (TypeError, ValueError):
        return (None, None, None)
    if age < -0.5 or age > float(max_age_s):
        return (None, None, None)
    f = str(facing).strip().lower()
    if f in ("left", "right"):
        return (False, ts_f, seq)
    if f != "middle":
        return (None, ts_f, seq)
    loc = getattr(mm, "locator", None) or {}
    if loc.get("on_rope"):
        return (True, ts_f, seq)
    wp = loc.get("world_pos") or loc.get("snapped_pos")
    fsm = state.get("fullmap_fsm")
    ladders = getattr(getattr(fsm, "graph", None), "ladders", None) if fsm is not None else None
    if not (wp and len(wp) >= 2 and ladders):
        return (None, ts_f, seq)
    try:
        wx = float(wp[0])
        foot_y = float(wp[1]) + 45.0
    except (TypeError, ValueError):
        return (None, ts_f, seq)
    ladder_items = tuple(ladders.values()) if isinstance(ladders, dict) else tuple(ladders)
    matched = False
    for ld in ladder_items:
        try:
            lx = float(ld.x)
            y1 = float(ld.y1)
            y2 = float(ld.y2)
        except (TypeError, ValueError, AttributeError):
            continue
        ylo, yhi = (y1, y2) if y1 <= y2 else (y2, y1)
        if (abs(wx - lx) <= float(rope_x_tol)
                and (ylo - float(rope_y_pad)) <= foot_y <= (yhi + float(rope_y_pad))):
            matched = True
            break
    return (matched, ts_f, seq)


def _fullmap_visual_on_rope(state, mm, *, max_age_s: float = 0.35,
                            rope_x_tol: float = 48.0,
                            rope_y_pad: float = 48.0):
    """视觉优先爬绳判定（基于 realme_facing_model + 绳轴 X/Y 范围校验）。"""
    return _fullmap_visual_on_rope_sample(
        state, mm, max_age_s=max_age_s,
        rope_x_tol=rope_x_tol, rope_y_pad=rope_y_pad)[0]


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
    return False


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
    if not base or getattr(lx, "_air_csv_capped", False):
        return
    path = os.path.join(os.path.dirname(os.path.abspath(base)),
                        "fullmap_air_calib.csv")
    max_bytes = int(getattr(lx, "max_csv_bytes", 20 * 1024 * 1024) or 0)
    if max_bytes > 0:
        try:
            if os.path.exists(path) and os.path.getsize(path) >= max_bytes:
                lx._air_csv_capped = True
                return
        except OSError:
            pass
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
            _st = getattr(_FULLMAP_MOTION, "_host_state", None)
            if _st is not None:
                _vis = _fullmap_visual_on_rope(_st, snap)
                if _vis is not None:
                    return bool(_vis)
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
            _hs = getattr(_FULLMAP_MOTION, "_host_state", state)
            if isinstance(_hs, dict):
                # 主 tick 的 dir 区间以上一次采样点为起点，补样后同步推进，
                # 避免同一段移动被重复打标。
                _hs["fullmap_loc_prev_t"] = now

        _FULLMAP_MOTION = _fm.MotionController(
            _FullmapKbDriver(), _wp, log=_fullmap_log,
            sleep=lambda s: _interruptible_sleep(s, abort_on_pause=True),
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
        _FULLMAP_MOTION._host_state = state
        _FULLMAP_MOTION.get_visual_climbing = (
            lambda: _fullmap_visual_on_rope_sample(
                getattr(_FULLMAP_MOTION, "_host_state", None),
                _minimap_snapshot()))
        # 跳抓/跳参专项测试期间禁用「攻击优先中断」，否则走位/跳抓会被主视口怪打断。
        _jump_only = (bool(CONFIG.get("fullmap_jump_test", False))
                      or bool(CONFIG.get("fullmap_jump_param_test", False)))
        _FULLMAP_MOTION.priority_interrupt_checker = (
            (lambda: False) if _jump_only
            else (lambda: _fullmap_priority_interrupt(
                getattr(_FULLMAP_MOTION, "_host_state", state))))
    return _FULLMAP_MOTION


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


def _fullmap_prefer_most_mobs(mm) -> bool:
    """读取宿主「视野怪多优先」热开关（默认关闭，切换无需重启脚本）。"""
    try:
        settings = getattr(mm, "settings", None) or {}
    except Exception:
        settings = {}
    if not isinstance(settings, dict):
        settings = {}
    val = settings.get("fullmap_prefer_most_mobs",
                       CONFIG.get("fullmap_prefer_most_mobs", False))
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    return bool(val)


def _publish_patrol_path(state, fsm, cur_pid) -> None:
    """把当前规划路径与实时 YOLO 世界怪点原子写给宿主画布面板（委派给 fullmap_p9 模块）。"""
    try:
        from fullmap_p9 import publish_patrol_path as _p9_pub
        _now = time.monotonic()
        _mobs = (state.get("combat_all_world_mobs") or []) if (
            _now - float(state.get("combat_live_mobs_at") or 0.0) <= 1.8
        ) else []
        _p9_pub(state, fsm, cur_pid, os.path.dirname(_MINIMAP_DEMAND_PATH),
                log_fn=_fullmap_log, live_mobs=_mobs)
    except Exception:
        pass


def _fullmap_efficiency_tick(state, mm, now: float,
                             combat_takeover: bool,
                             loot_takeover: bool) -> None:
    """轻量 60s 效率汇总日志：统计攻击占比、跑图/漫游/恢复耗时、跨台耗时、空台率与 VERIFY 失败率。"""
    now_f = float(now)
    fsm = state.get("fullmap_fsm")
    loc = getattr(mm, "locator", None) or {}
    cur_mid = str(loc.get("map_id") or state.get("fullmap_graph_mid") or "").strip()
    cur_fsm_id = id(fsm) if fsm is not None else None
    cur_arr_n = int(getattr(fsm, "_arrived_count", 0) or 0) if fsm is not None else 0
    cur_atk_n = int(state.get("atk_count", 0) or 0)
    m = state.get("_eff_metrics")
    if (not isinstance(m, dict)
            or (cur_mid and m.get("map_id") and m.get("map_id") != cur_mid)):
        m = {
            "win_start": now_f, "last_t": now_f,
            "map_id": cur_mid, "fsm_id": cur_fsm_id,
            "atk_s": 0.0, "travel_s": 0.0, "roam_s": 0.0,
            "recover_s": 0.0, "loot_s": 0.0,
            "legs": 0, "leg_sec_sum": 0.0, "leg_start": None,
            "verify_total": 0, "verify_fail": 0,
            "last_phase": None, "last_arrived_count": cur_arr_n,
            "last_pid": None, "pid_max_seen": 0,
            "pid_enter_t": now_f, "pid_obs_frames": 0,
            "plat_visits": 0, "empty_visits": 0,
            "attacks": 0, "last_atk_count": cur_atk_n,
        }
        state["_eff_metrics"] = m
        return
    if m.get("fsm_id") != cur_fsm_id:
        # FSM 重建（拉黑/白名单/拓扑切换）：清空平台与跨台残留，防旧台写进新 FSM
        m["fsm_id"] = cur_fsm_id
        m["last_arrived_count"] = cur_arr_n
        m["last_pid"] = None
        m["pid_max_seen"] = 0
        m["pid_enter_t"] = now_f
        m["pid_obs_frames"] = 0
        m["leg_start"] = None
        m["last_phase"] = None
    if cur_mid and not m.get("map_id"):
        m["map_id"] = cur_mid
    dt = min(1.0, max(0.0, now_f - float(m["last_t"])))
    m["last_t"] = now_f
    ph = str(state.get("fullmap_phase") or "")
    if combat_takeover:
        m["atk_s"] += dt
    elif loot_takeover:
        m["loot_s"] += dt
    elif ph == "RECOVER":
        m["recover_s"] += dt
    elif ph == "POSITIONING":
        m["roam_s"] += dt
    else:
        m["travel_s"] += dt

    # 攻击次数按真实目标锁定增量统计（避免每帧 +1 失真）
    prev_atk_n = int(m.get("last_atk_count", cur_atk_n))
    if cur_atk_n > prev_atk_n:
        m["attacks"] += (cur_atk_n - prev_atk_n)
    m["last_atk_count"] = cur_atk_n

    # 追踪单次跨台耗时 & VERIFY 成败（用 _arrived_count 区分真正到达与战斗干扰重置）
    prev_ph = m.get("last_phase")
    prev_arr_n = int(m.get("last_arrived_count", cur_arr_n))
    arrived_delta = max(0, cur_arr_n - prev_arr_n)
    m["last_arrived_count"] = cur_arr_n
    if arrived_delta > 0:
        if prev_ph == "VERIFY" or m.get("leg_start") is not None:
            m["verify_total"] += arrived_delta
        if m.get("leg_start") is not None:
            m["legs"] += 1
            m["leg_sec_sum"] += max(0.0, now_f - float(m["leg_start"]))
        m["leg_start"] = now_f if ph in ("PLAN", "EXECUTE") else None
    elif ph != prev_ph:
        if prev_ph == "VERIFY":
            if ph == "RECOVER":
                m["verify_total"] += 1
                m["verify_fail"] += 1
            # 无论 RECOVER 还是战斗干扰重置（VERIFY→OBSERVE），均清空本次 leg_start
            m["leg_start"] = None
        elif ph == "RECOVER":
            m["leg_start"] = None
        elif ph in ("PLAN", "EXECUTE") and m.get("leg_start") is None:
            m["leg_start"] = now_f
    if ph != prev_ph:
        m["last_phase"] = ph

    # 追踪当前平台观测怪数并在切台时回写给 FSM（仅战斗开启、非绳上/落地保护且有有效观测时）
    cur_pid = loc.get("platform_id")
    combat_on = bool(CONFIG.get("fullmap_combat_enabled", False))
    rope_or_grab = bool(state.get("fullmap_rope_or_grabbing", False))
    seen_now = len(state.get("combat_world_monsters") or ())
    prev_pid = m.get("last_pid")
    if cur_pid is not None:
        try:
            cur_pid_i = int(cur_pid)
        except (TypeError, ValueError):
            cur_pid_i = None
    else:
        cur_pid_i = None
    valid_obs_now = bool(
        combat_on
        and not rope_or_grab
        and cur_pid_i is not None
        and state.get("combat_world_monsters_pid") == cur_pid_i
    )
    if cur_pid_i is not None:
        if prev_pid is None:
            m["last_pid"] = cur_pid_i
            m["pid_enter_t"] = now_f
            m["pid_max_seen"] = seen_now if valid_obs_now else 0
            m["pid_obs_frames"] = 1 if valid_obs_now else 0
        elif cur_pid_i == prev_pid:
            if valid_obs_now:
                m["pid_obs_frames"] = int(m.get("pid_obs_frames", 0)) + 1
                if seen_now > int(m.get("pid_max_seen", 0)):
                    m["pid_max_seen"] = seen_now
        else:
            prev_seen = int(m.get("pid_max_seen", 0))
            prev_obs = int(m.get("pid_obs_frames", 0))
            prev_dwell = max(0.0, now_f - float(m.get("pid_enter_t", now_f)))
            # 仅在有效战斗观测且非瞬时飞越（见到怪，或停留 >=0.4s 且观测 >=2 帧）时计入并回写
            if combat_on and prev_obs > 0 and (
                    prev_seen > 0 or (prev_obs >= 2 and prev_dwell >= 0.4)):
                m["plat_visits"] += 1
                if prev_seen <= 0:
                    m["empty_visits"] += 1
                if fsm is not None and hasattr(fsm, "note_platform_mobs"):
                    try:
                        fsm.note_platform_mobs(prev_pid, prev_seen,
                                               visited_complete=True, now=now_f)
                    except Exception:
                        pass
            m["last_pid"] = cur_pid_i
            m["pid_enter_t"] = now_f
            m["pid_max_seen"] = seen_now if valid_obs_now else 0
            m["pid_obs_frames"] = 1 if valid_obs_now else 0

    win_s = now_f - float(m["win_start"])
    if win_s >= 60.0:
        tot = max(1e-3, m["atk_s"] + m["travel_s"] + m["roam_s"] + m["recover_s"] + m["loot_s"])
        avg_leg = (m["leg_sec_sum"] / m["legs"]) if m["legs"] > 0 else 0.0
        empty_pct = (100.0 * m["empty_visits"] / m["plat_visits"]) if m["plat_visits"] > 0 else 0.0
        vfail_pct = (100.0 * m["verify_fail"] / m["verify_total"]) if m["verify_total"] > 0 else 0.0
        log("[全图·效率] %.0fs | 攻击=%.0f%% 跑图=%.0f%% 漫游=%.0f%% 恢复=%.0f%% | "
            "跨台=%d次(均%.2fs) 空台率=%.0f%%(%d/%d) VERIFY失败=%.0f%%(%d/%d) 攻击=%d次" % (
                win_s,
                100.0 * m["atk_s"] / tot,
                100.0 * m["travel_s"] / tot,
                100.0 * m["roam_s"] / tot,
                100.0 * m["recover_s"] / tot,
                m["legs"], avg_leg,
                empty_pct, m["empty_visits"], m["plat_visits"],
                vfail_pct, m["verify_fail"], m["verify_total"],
                m["attacks"]))
        m["win_start"] = now_f
        m["atk_s"] = m["travel_s"] = m["roam_s"] = m["recover_s"] = m["loot_s"] = 0.0
        m["legs"] = 0
        m["leg_sec_sum"] = 0.0
        m["verify_total"] = m["verify_fail"] = 0
        m["plat_visits"] = m["empty_visits"] = m["attacks"] = 0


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
    _prefer_most_mobs = _fullmap_prefer_most_mobs(mm)
    if state.get("fullmap_prefer_most_mobs") != _prefer_most_mobs:
        state["fullmap_prefer_most_mobs"] = _prefer_most_mobs
        log("[全图·巡路] 视野怪多优先：%s" % (
            "已开启（脚下先清 → 视野怪最多优先 → 全空退回全图）"
            if _prefer_most_mobs else "已关闭（恢复默认全图巡路打分）"))
    wp = loc.get("world_pos")
    mid = str(loc.get("map_id") or "").strip()
    if not mid:
        mid = str(state.get("fullmap_graph_mid") or "").strip()
    if not mid:
        return
    _p9 = _fullmap_get_p9(state)
    if _p9 is not None:
        state["fullmap_generation"] = _p9.sync_generation(mid, loc.get("generation"))
    _base_graph = _fullmap_get_graph({"map_id": mid})
    _filt_graph = _fullmap_filtered_graph(_base_graph, _blk_lids)
    graph = _filt_graph
    if graph is None:
        return
    _edge_toggles = _fullmap_edge_toggles(mm)
    # 若勾选了特定平台或绳子，进一步构建受限子图（按所选平台与绳子严格规划）
    _wl_sig = (tuple(sorted(set(_wl_pids))), tuple(sorted(set(_wl_lids))))
    if _wl_sig[0] or _wl_sig[1]:
        _sub_key = (id(graph), _wl_sig, _edge_toggles)
        _cached_sub = state.get("_fullmap_wl_sub_cache")
        if _cached_sub and _cached_sub[0] == _sub_key:
            graph = _cached_sub[1]
        else:
            _loop_graph = (_fullmap_filter_action_types(_filt_graph, *_edge_toggles)
                           if not all(_edge_toggles) else _filt_graph)
            if hasattr(graph, "filter_subgraph"):
                graph = graph.filter_subgraph(_wl_sig[0], _wl_sig[1])
            state["_fullmap_wl_sub_cache"] = (_sub_key, graph)
            if hasattr(_loop_graph, "check_closed_loop"):
                _loop = _loop_graph.check_closed_loop(_wl_sig[0], _wl_sig[1])
                log("[全图·闭环校验] %s（平台=%s 绳=%s）" % (
                    "可以闭环" if _loop.get("ok") else str(_loop.get("reason") or "巡路无法闭环"),
                    ",".join("P%d" % p for p in _wl_sig[0]) or "全部",
                    ",".join("R%d" % l for l in _wl_sig[1]) or "全部"))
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
            _old_fsm.cancel_async(timeout_s=0.30)
            if (hasattr(_old_fsm, "is_executing_async")
                    and _old_fsm.is_executing_async()):
                # 旧后台动作线程尚未彻底退出：本拍先返回等待下一拍再切换 FSM，
                # 绝不创建第二个 AsyncMotionRunner 与旧线程并发抢 _FULLMAP_MOTION / 键盘！
                return
        state["fullmap_graph_mid"] = mid
        state["fullmap_graph_blk"] = _blk_sig
        state["fullmap_fsm"] = None
        state["fullmap_visited"] = set()
        state["fullmap_edge_fail"] = {}
        state["fullmap_exec"] = None
        state["fullmap_combat_yield"] = False
        state.pop("_eff_metrics", None)
        state["combat_transit_skip_pid"] = None
        state["combat_transit_skip_until"] = 0.0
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
        if fsm is not None and hasattr(fsm, "cancel_async"):
            fsm.cancel_async(timeout_s=0.30)
            if (hasattr(fsm, "is_executing_async")
                    and fsm.is_executing_async()):
                return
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
            roam_prob=float(CONFIG.get("fullmap_roam_prob", 0.30)),
            interrupt_observe_s=CONFIG.get("fullmap_interrupt_observe_s", (0.0, 0.0)),
            non_blocking=bool(CONFIG.get("fullmap_non_blocking_motion", True)),
            get_live_mobs=lambda: (
                (state.get("combat_live_mobs_by_pid") or {})
                if (time.monotonic() - float(state.get("combat_live_mobs_at") or 0.0) <= 1.8)
                else {}
            ),
            get_prefer_most_mobs=lambda: bool(state.get("fullmap_prefer_most_mobs", False)))
        state["fullmap_fsm"] = fsm
        state["fullmap_visited"] = fsm.visited
        state["fullmap_edge_fail"] = fsm.failures
        _diag("[全图·五步] 黄点锁位 → 平台追踪 → 抓绳爬层 → 跳跃重算 → 特殊接管")

    # OBSERVE 允许黄点/平台暂时未知，由状态机明确进 RECOVER，而不是静默 return。
    observation = {
        "platform_id": loc.get("platform_id") if wp else None,
        "world_pos": wp,
        "snapped_pos": loc.get("snapped_pos"),
        "filt_x": loc.get("filt_x"),
        "vx": loc.get("vx"),
        "on_rope": _fullmap_on_rope_now(state, mm),
        "visual_on_rope": _fullmap_visual_on_rope(state, mm),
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
    # 优先在 _patrol_tick 顶部同步宿主 generation 与 P9 代次（早于定位器更新与战斗探测）：
    # 1) 切图首帧立刻淘汰旧图晚到 YOLO 检测批并清掉旧锚点/旧追踪缓存；
    # 2) 避免战斗接管跳过 _fullmap_autopilot_step 时漏同步代次。
    _loc_gen = loc.get("generation") if isinstance(loc, dict) else None
    _old_gen = state.get("fullmap_generation")
    _synced_gen = None
    if _loc_gen is not None:
        try:
            _synced_gen = int(_loc_gen)
        except (TypeError, ValueError):
            _synced_gen = None
    _p9_top = _fullmap_get_p9(state)
    if _p9_top is not None and (mid or _synced_gen is not None):
        _synced_gen = _p9_top.sync_generation(mid, _synced_gen)
    if _synced_gen is not None:
        if _old_gen is not None and _synced_gen > int(_old_gen):
            _reset_after_teleport(state)
        state["fullmap_generation"] = _synced_gen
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
        _diag("[全图·标定] 已跳过标定步（沿用已有标定数据 %s）"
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
        _calib_write = bool(
            CONFIG.get("fullmap_calib_record", False)
            or CONFIG.get("fullmap_calib_walk", False)
        )
        name = str(CONFIG.get("fullmap_calib_csv") or "").strip()
        if _calib_write and name:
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
    _mc_air = globals().get("_FULLMAP_MOTION")
    _fsm_air = state.get("fullmap_fsm")
    _air_async = bool(
        _mc_air is not None
        and getattr(_mc_air, "rope_critical", False)
        and _fsm_air is not None
        and hasattr(_fsm_air, "is_executing_async")
        and _fsm_air.is_executing_async())
    if _air_async:
        res = _FULLMAP_LOCATOR.update(
            pos[0], pos[1], 0, sat, now, meta=_meta, calibrate=False, coast=True)
    else:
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
        # 无论是否开启巡路战斗，每帧均先刷新 realme 模型姿态，确保视觉优先爬绳
        # 与快速吸附通道在纯巡路/无战斗模式下依然有效且时间新鲜。
        if snap is not None:
            _update_realme_facing_model(state, snap)
        # 2026-12-21 用户口径：在绳子上或跳抓/抓绳关键期不需要攻击——
        # 绳上与跳抓期间不接管战斗；正在战斗接管中则立刻松攻击键并交还巡路。
        _rope_now = _fullmap_on_rope_now(state, mm)
        _blocked_fn = getattr(_FULLMAP_MOTION, "is_combat_blocked", None)
        _rope_critical_now = (
            bool(_blocked_fn()) if callable(_blocked_fn)
            else bool(getattr(_FULLMAP_MOTION, "rope_critical", False)))
        _rope_or_grabbing = bool(_rope_now or _rope_critical_now)
        state["fullmap_on_rope"] = bool(_rope_now)
        state["fullmap_rope_or_grabbing"] = bool(_rope_or_grabbing)
        # 战斗接管默认关闭（fullmap_combat_enabled=False）：只推进拓扑巡路。
        if bool(CONFIG.get("fullmap_combat_enabled", False)):
            state["combat_interrupt_ok"] = False
            try:
                if _rope_or_grabbing:
                    # 绳上/跳抓/落地保护期不跑战斗决策：先清旧台残留怪表，防串台污染新台观测与 EMA
                    state["combat_world_monsters"] = []
                    state["combat_world_monsters_pid"] = None
                    state["combat_all_world_mobs"] = []
                    state["combat_live_mobs_by_pid"] = {}
                    state["combat_live_mobs_at"] = 0.0
                    _fsm_rc = state.get("fullmap_fsm")
                    if _fsm_rc is not None and hasattr(_fsm_rc, "note_live_mobs"):
                        try:
                            _fsm_rc.note_live_mobs({}, now=float(now))
                        except Exception:
                            pass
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
                        _refresh_live_mobs_only(state, snap, mm, now)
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
                    _meta_dec = {}
                    _stale_realme_blocked = False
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
                # 兜底防死锁：当 CombatBrain 返回 attack（1D 估计已在范围内）但真实 2D 攻击盒
                # _attack_probe 返回 not has、且同平台确实仍有可见怪时，绝不能判 _idle_no_target
                # 放弃交还巡路——自动转为 engage 靠近最近同台怪（或 target_x），进真实攻击盒即刻开打。
                _world_mobs_now = state.get("combat_world_monsters") or []
                _no_world_mobs = not bool(_world_mobs_now)
                if (decision is not None and decision.action == "attack"
                        and not has and not _stale_realme_blocked
                        and not _no_world_mobs):
                    try:
                        from fullmap_combat import CombatDecision as _CombatDecision
                        _wp_fb = (getattr(mm, "locator", None) or {}).get("world_pos")
                        _cx_fb = state.get("combat_cur_x")
                        if _cx_fb is None and _wp_fb and len(_wp_fb) >= 1:
                            _cx_fb = float(_wp_fb[0])
                        if _cx_fb is not None:
                            _cx_fb = float(_cx_fb)
                            _nm = min(_world_mobs_now,
                                      key=lambda m: abs(float(m["x"]) - _cx_fb))
                            _tol_fb = max(6.0, float(CONFIG.get(
                                "combat_arrive_tol_world_px", 18.0)))
                            _cand_tx = float(_nm["x"])
                            if (decision.target_x is not None
                                    and abs(float(decision.target_x) - _cx_fb) > _tol_fb
                                    and abs(_cand_tx - _cx_fb) <= _tol_fb):
                                _cand_tx = float(decision.target_x)
                            if abs(_cand_tx - _cx_fb) > _tol_fb:
                                decision = _CombatDecision(
                                    "engage", _cand_tx,
                                    decision.reason + "_approach_miss", decision.layer,
                                    decision.coverage, decision.current_coverage, decision.covered)
                                decided = (decision, _meta_dec)
                    except Exception:
                        pass
                # 无目标时：attack / idle(combat) / 无怪的 camp、return 都不算战斗接管，直接交还巡路。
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
                # 真正的中途过路台清怪限流：仅当处于多跳路径的中间过路台（len(saved_path) >= 2
                # 且当前台不是最终目标），并且当前台是无怪/窄落脚台或刚刚清过（<8s），才限流；
                # 绝不能把「刚起跑的 1 跳出发台（如 P16→P9）」误判为过路台而拒打眼前的怪！
                _fsm_tr = state.get("fullmap_fsm")
                _loc_tr = getattr(mm, "locator", None) or {}
                _loc_pid_tr = _loc_tr.get("platform_id")
                _sp_tr = list(getattr(_fsm_tr, "saved_path", None) or ()) if _fsm_tr is not None else []
                _is_multi_hop_mid = bool(
                    _fsm_tr is not None
                    and len(_sp_tr) >= 2
                    and getattr(_fsm_tr, "saved_target_pid", None) is not None
                    and _loc_pid_tr is not None
                    and int(_loc_pid_tr) != int(_fsm_tr.saved_target_pid)
                )
                _is_transit_plat = False
                if _is_multi_hop_mid:
                    _g_tr = getattr(_fsm_tr, "graph", None)
                    _nd_tr = (_g_tr.nodes.get(int(_loc_pid_tr))
                              if _g_tr is not None else None)
                    _empty_or_narrow = False
                    if _nd_tr is not None:
                        if getattr(_g_tr, "has_life_data", False):
                            _empty_or_narrow = int(getattr(_nd_tr, "spawn_count", 0) or 0) <= 0
                        else:
                            _min_w_tr = float(getattr(_fsm_tr, "min_platform_width_px", 120.0) or 0.0)
                            _empty_or_narrow = (float(_nd_tr.x_max) - float(_nd_tr.x_min)) < _min_w_tr
                    _last_v_tr = (getattr(_fsm_tr, "last_visit_at", None) or {}).get(int(_loc_pid_tr), -1e9)
                    _recent_visit_tr = (
                        int(_loc_pid_tr) in (getattr(_fsm_tr, "visited", None) or ())
                        and (float(now) - float(_last_v_tr)) < 8.0
                    )
                    _is_transit_plat = bool(_empty_or_narrow or _recent_visit_tr)
                _skip_pid_tr = state.get("combat_transit_skip_pid")
                if _skip_pid_tr is not None and (
                        not _is_transit_plat
                        or _loc_pid_tr is None
                        or int(_loc_pid_tr) != int(_skip_pid_tr)
                        or float(now) >= float(state.get("combat_transit_skip_until") or 0.0)):
                    state["combat_transit_skip_pid"] = None
                    state["combat_transit_skip_until"] = 0.0
                    _skip_pid_tr = None
                _transit_engage_blocked = False
                if _is_transit_plat:
                    _tr_max = max(1.0, float(CONFIG.get("combat_transit_max_s", 6.0)))
                    _yield_max = min(_yield_max, _tr_max)
                    if (_skip_pid_tr is not None
                            and not (decision is not None and decision.layer == "external")):
                        # 该途经台刚触发限流交还：短暂屏蔽同台重入战斗，确保巡路离开该台
                        _transit_engage_blocked = True
                        has = False
                        _has_ready = False
                        state["combat_has_since"] = None
                        _clear_for = _clear_s
                    elif (decision is not None and decision.action == "engage"
                            and decision.target_x is not None):
                        _wp_tr = _loc_tr.get("world_pos")
                        # 按当前平台匹配出边，避免 _arrived() 尚未推进时误取 saved_path[0] 旧边
                        _e0 = next(
                            (e for e in _sp_tr
                             if int(getattr(e, "from_id", -1)) == int(_loc_pid_tr)),
                            None)
                        if _e0 is not None and _wp_tr and len(_wp_tr) >= 1:
                            _cx = float(_wp_tr[0])
                            _rng0 = getattr(_e0, "trigger_x_range", None)
                            if (getattr(_e0, "action", "") in ("DOWN_JUMP", "JUMP_UP")
                                    and _rng0):
                                _rlo = min(float(_rng0[0]), float(_rng0[1]))
                                _rhi = max(float(_rng0[0]), float(_rng0[1]))
                                if _rlo <= _cx <= _rhi:
                                    _nx = None  # 垂直动作当前已可触发，不强加水平方向偏置
                                else:
                                    _nx = _rlo if _cx < _rlo else _rhi
                            else:
                                _nx = getattr(_e0, "takeoff_x", None)
                                if _nx is None:
                                    _nx = getattr(_e0, "trigger_x", None)
                            if _nx is not None:
                                _dx_next = float(_nx) - _cx
                                _dx_mob = float(decision.target_x) - _cx
                                # 仅拦住「真正过路台上反向且很远（>300px）」的怪，近处顺手怪绝不放过
                                if _dx_next * _dx_mob < 0.0 and abs(_dx_mob) > 300.0:
                                    _transit_engage_blocked = True
                _yield_timeout = bool(
                    bool(state.get("fullmap_combat_yield"))
                    and _yield_since is not None
                    and float(now) - float(_yield_since) >= _yield_max
                    and (_is_transit_plat or not has)
                    and not (decision is not None and decision.layer == "external")
                )
                if _yield_timeout:
                    log("[全图·五步] 战斗接管超过 %.1fs %s，强制交还巡路"
                        % (_yield_max, "（途经台限流）" if _is_transit_plat else "仍无攻击目标"))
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
                    if _is_transit_plat and _loc_pid_tr is not None:
                        state["combat_transit_skip_pid"] = int(_loc_pid_tr)
                        state["combat_transit_skip_until"] = float(now) + 4.0
                    state["atk_mouse_seeded"] = False
                    state["atk_mouse_target"] = None
                    state["combat_has_since"] = None
                    state["combat_clear_since"] = float(now)
                    has = False
                    _has_ready = False
                    _transit_engage_blocked = True
                    decided = None
                    decision = None
                state["combat_interrupt_ok"] = bool(_has_ready)
                # 仅当战斗走位未处冷却，且「悬崖/围栏安全拉回」或「开启聚怪正奔向更高多怪覆盖点」时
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
                )
                if decision is not None and decision.layer == "external":
                    _fsm_ext = state.get("fullmap_fsm")
                    if _fsm_ext is not None and hasattr(_fsm_ext, "cancel_async"):
                        _fsm_ext.cancel_async(timeout_s=0.3)
                    mc = _fullmap_get_motion(mm, state)
                    mc.stop()
                    _release_inputs(state, "P8 人工/外部接管优先")
                    _combat_takeover = True
                elif _has_ready and (decision is None or decision.action != "engage" or _transit_engage_blocked or not _defer_for_aoe):
                    mc = _fullmap_get_motion(mm, state)
                    # TOCTOU 复检：决策计算耗时期间后台线程可能刚进入跳抓/挂绳/落地保护关键期
                    _blocked_now_fn = getattr(mc, "is_combat_blocked", None)
                    _still_blocked = bool(
                        (callable(_blocked_now_fn) and _blocked_now_fn())
                        or _fullmap_on_rope_now(state, mm))
                    if _still_blocked:
                        _z_release(state, "复检命中绳上/跳抓关键期")
                    else:
                        _fsm_atk = state.get("fullmap_fsm")
                        _atk_async_alive = False
                        if _fsm_atk is not None and hasattr(_fsm_atk, "cancel_async"):
                            _fsm_atk.cancel_async(timeout_s=0.3)
                            _atk_async_alive = bool(
                                hasattr(_fsm_atk, "is_executing_async")
                                and _fsm_atk.is_executing_async())
                        if _atk_async_alive:
                            # 后台巡路线程尚未彻底退出：本拍先让出，绝不与巡路线程并发抢键
                            _combat_takeover = True
                        else:
                            _drv = getattr(mc, "driver", None)
                            _held_mv = (_drv.held_keys() if hasattr(_drv, "held_keys") else None)
                            if (not state.get("fullmap_combat_yield")) or _held_mv:
                                if hasattr(_drv, "release_held"):
                                    _drv.release_held()
                                else:
                                    mc.stop()
                            if not state.get("fullmap_combat_yield"):
                                _diag("[全图·五步] 特殊接管：攻击优先，暂停巡路")
                                state["combat_yield_since"] = float(now)
                                try:
                                    if _fsm_atk is not None:
                                        _fsm_atk.note_combat_start()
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
                      and not _transit_engage_blocked
                      and float(now) >= float(state.get("combat_motion_cooldown_until") or 0.0)):
                    mc = _fullmap_get_motion(mm, state)
                    _blocked_now_fn = getattr(mc, "is_combat_blocked", None)
                    _still_blocked = bool(
                        (callable(_blocked_now_fn) and _blocked_now_fn())
                        or _fullmap_on_rope_now(state, mm))
                    if _still_blocked:
                        _z_release(state, "战斗走位前复检命中绳上/跳抓关键期")
                    else:
                        _z_release(state, "战斗走位先松攻击键")
                        _fsm_pre = state.get("fullmap_fsm")
                        _async_still_alive = False
                        if _fsm_pre is not None and hasattr(_fsm_pre, "cancel_async"):
                            _fsm_pre.cancel_async(timeout_s=0.3)
                            _async_still_alive = bool(
                                hasattr(_fsm_pre, "is_executing_async")
                                and _fsm_pre.is_executing_async())
                        if _async_still_alive:
                            _combat_takeover = True
                        elif _fullmap_combat_motion(state, snap, mm, settings, decided):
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
        else:
            _refresh_live_mobs_only(state, snap, mm, now)
        # P9 全局状态仲裁（BotStateMachine + LootPlanner）
        _p9 = _fullmap_get_p9(state)
        _loot_takeover = False
        if _p9 is not None:
            try:
                _dets_p9 = getattr(snap, "detections", None) if snap else None
                # 与 extract_drops 统一使用屏幕绝对坐标（screen_center），避免 outer_zoom 与 outer 局部坐标混算
                _px_p9 = None
                _py_p9 = None
                _rc_pref = str(CONFIG.get("realme_name") or REALME or "realme").strip().lower()
                _best_r_conf = -1.0
                for _d in (_dets_p9 or ()):
                    _dn = str(getattr(_d, "name", "") or "").strip().lower()
                    if _dn == _rc_pref or _dn.startswith(_rc_pref + "_"):
                        _sc = getattr(_d, "screen_center", None)
                        _sv = getattr(_d, "screen_valid", False)
                        _dz = str(getattr(_d, "zone", "") or "").strip().lower()
                        if _sc is not None and _sv and len(_sc) >= 2:
                            _rx_cand, _ry_cand = float(_sc[0]), float(_sc[1])
                        elif _dz != "outer_zoom" and getattr(_d, "cx", None) is not None:
                            _rx_cand = float(getattr(_d, "cx", 0.0))
                            _dcy = getattr(_d, "cy", None)
                            _ry_cand = float(_dcy) if _dcy is not None else None
                        else:
                            continue
                        _cf = float(getattr(_d, "conf", 0.0) or 0.0)
                        if _cf > _best_r_conf:
                            _best_r_conf = _cf
                            _px_p9 = _rx_cand
                            _py_p9 = _ry_cand
                if _px_p9 is None:
                    _rmem = state.get("realme_mem")
                    if isinstance(_rmem, dict) and _rmem.get("box") is not None:
                        _ra = float(_rmem.get("at") or _rmem.get("ts") or 0.0)
                        if (float(now) - _ra) <= 0.5:
                            _lb = _rmem["box"]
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
                # 战斗清场滞后期内（_combat_takeover 且非贴脸）保持 ATTACKING 而非提前跳 APPROACHING，
                # 待滞后结束那一拍再允许 ATTACKING→LOOTING 真正执行拾取。
                _in_combat_hysteresis = bool(_combat_takeover and not state.get("combat_interrupt_ok"))
                _p9_res = _p9.arbitrate(
                    stuck=(state.get("fullmap_phase") == "RECOVER"),
                    patrol_enabled=bool(CONFIG.get("fullmap_autopilot", False)),
                    fresh_in_box=bool(_combat_takeover and (state.get("combat_interrupt_ok") or _in_combat_hysteresis)),
                    approach_target=False,
                    drops=_drops_p9,
                    player_x=_px_p9,
                    loot_enabled=bool(_loot_on and not _combat_takeover),
                    now=now,
                )
                state["fullmap_bot_state"] = _p9_res["state_name"]
                _mc_loot = globals().get("_FULLMAP_MOTION")
                _loot_blocked = bool(
                    _rope_or_grabbing
                    or _fullmap_on_rope_now(state, mm)
                    or (callable(getattr(_mc_loot, "is_combat_blocked", None))
                        and _mc_loot.is_combat_blocked()))
                if (not _combat_takeover and not _loot_blocked and _loot_on
                        and _p9_res["state_name"] == "拾取物品"):
                    _lp = _p9_res["loot_plan"]
                    if _lp["action"] in ("pickup", "walk"):
                        _fsm_loot = state.get("fullmap_fsm")
                        if _fsm_loot is not None and hasattr(_fsm_loot, "cancel_async"):
                            _fsm_loot.cancel_async(timeout_s=0.3)
                            if (hasattr(_fsm_loot, "is_executing_async")
                                    and _fsm_loot.is_executing_async()):
                                _loot_takeover = True
                    if not _loot_takeover and _lp["action"] == "pickup" and _lp["press"] is not None:
                        _lkey = str(
                            (settings.get("loot_key") if isinstance(settings, dict) else None)
                            or CONFIG.get("loot_key")
                            or CONFIG.get("fullmap_loot_key")
                            or "z"
                        ).strip().lower()
                        _tap_key(_lkey, "P9 拾取", _human_hold_s(0.05, sigma=0.22, min_s=0.03) * 1000.0)
                        _p9.note_loot_attempt(_lp["press"], now=now)
                        _loot_takeover = True
                    elif (not _loot_takeover and _lp["action"] == "walk"
                          and _lp["walk_to"] is not None
                          and _px_p9 is not None):
                        _wdir = "right" if float(_lp["walk_to"]) > _px_p9 else "left"
                        _tap_key(_wdir, "P9 拾取走位", _human_hold_s(0.08, sigma=0.22, min_s=0.04) * 1000.0)
                        _loot_takeover = True
            except Exception as _p9_exc:
                _log_once_platform("fullmap_p9_err", f"[P9·拾取] 异常：{type(_p9_exc).__name__}: {_p9_exc}")
        if not _combat_takeover and not _loot_takeover:
            try:
                _fullmap_autopilot_step(state, mm, now)
            except Exception as exc:
                import traceback as _tb
                _log_once_platform(
                    "fullmap_auto_err",
                    "全图巡路异常：%s\n%s" % (exc, _tb.format_exc().rstrip()))
        else:
            # 战斗/拾取接管期间仍刷新实时 YOLO 怪点到画布通道（内部有 0.2s 限频）
            _fsm_pub = state.get("fullmap_fsm")
            if _fsm_pub is not None:
                _publish_patrol_path(
                    state, _fsm_pub,
                    (getattr(mm, "locator", None) or {}).get("platform_id"))
            # 战斗接管期间在攻击间隙随机动鼠标（按住攻击键时函数内部会暂停）
            try:
                _attack_mouse_tick(state, snap, mm, now)
            except Exception as exc:
                _log_once_platform("atk_mouse_err", "[攻击鼠标] 异常：%s" % exc)
        # 60s 轻量刷怪效率汇总 & 平台怪数 EMA 回写
        try:
            _fullmap_efficiency_tick(state, mm, now, _combat_takeover, _loot_takeover)
        except Exception:
            pass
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
    _pressed = False
    try:
        kb.down(key)
        _pressed = True
        # _rand_ms 已返回秒，不能再除 1000（否则跳键按住时长≈0）
        sleep(_rand_ms(CONFIG["platform_jump_hold_ms"]))
    except Exception:
        pass
    finally:
        if _pressed:
            try:
                kb.up(key)
            except Exception:
                pass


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
