# -*- coding: utf-8 -*-
"""demo_follow_me 語意模組：測謊小遊戲、異常守護、斷線重連與企業微信通知。"""



# -------------------- jc 提醒（只读 UM 状态，不碰画面） -------------------- #
def _jc_webhook_candidates() -> list[str]:
    """wechat_webhook.txt 的候选路径（脚本侧兜底，已去重）。

    宿主旧版在打包后只找 exe 同目录 / _internal；配置文件常放在上层 outputs/，
    于是读不到并静默跳过。这里按「exe 同目录 → 上层的 outputs/ → _MEIPASS →
    脚本目录及其上一级」再找一遍，找不到时把尝试过的路径打进日志。
    """
    bases: list[str] = []
    exe = getattr(sys, "executable", "") or ""
    if exe:
        base = os.path.dirname(os.path.abspath(exe))
        bases.append(base)
        cur = base
        for _ in range(3):
            parent = os.path.dirname(cur)
            if not parent or parent == cur:
                break
            cur = parent
            if os.path.basename(cur).lower() == "outputs":
                bases.append(cur)
                break
    meipass = getattr(sys, "_MEIPASS", "")
    if meipass:
        bases.append(meipass)
    script_file = str(globals().get("__file__") or "")
    if script_file:
        script_dir = os.path.dirname(os.path.abspath(script_file))
        bases.append(script_dir)
        bases.append(os.path.dirname(script_dir))
    seen: set[str] = set()
    out: list[str] = []
    for base in bases:
        path = os.path.join(base, "wechat_webhook.txt")
        key = os.path.normcase(os.path.abspath(path))
        if key not in seen:
            seen.add(key)
            out.append(path)
    return out


def _jc_webhook_info() -> dict:
    """当前 webhook 的解析结果：url / source / path / candidates。

    先问宿主注入的 wechat（新版会返回来源与候选路径），再读环境变量，
    最后脚本自己按候选路径读文件。candidates 用于日志里说清跳过原因。
    """
    api = globals().get("wechat")
    if api is not None:
        info = getattr(api, "webhook_info", None)
        if callable(info):
            try:
                data = info()
                if isinstance(data, dict) and str(data.get("url") or "").strip():
                    return {"url": str(data["url"]).strip(),
                            "source": str(data.get("source") or "api"),
                            "path": str(data.get("path") or ""),
                            "candidates": list(data.get("candidates") or [])}
            except Exception:
                pass
        try:
            url = str(api.webhook_configured() or "").strip()
            if url:
                return {"url": url, "source": "api", "path": "", "candidates": []}
        except Exception:
            pass
    env = os.environ.get("YSD_WECHAT_WEBHOOK", "").strip()
    candidates = _jc_webhook_candidates()
    if env:
        return {"url": env, "source": "env", "path": "", "candidates": candidates}
    # 源码运行时宿主能按 outputs/ 正确解析，不再用脚本兜底覆盖宿主的结论；
    # 只有打包形态（旧宿主只看 exe 同目录 / _internal）或没有宿主注入时才自己找文件。
    if api is not None and not getattr(sys, "frozen", False):
        return {"url": "", "source": "", "path": "", "candidates": candidates}
    for path in candidates:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if line and not line.startswith("#"):
                        return {"url": line, "source": "file", "path": path,
                                "candidates": candidates}
        except OSError:
            continue
    return {"url": "", "source": "", "path": "", "candidates": candidates}


def _jc_webhook_url() -> str:
    """当前可用的 webhook 地址；没有配置返回空串（调用方负责把原因打出来）。"""
    return str(_jc_webhook_info().get("url") or "").strip()


def _jc_webhook_desc(info: dict) -> str:
    """一句话说明 webhook 状态：命中的路径，或尝试过的全部路径。"""
    if info.get("url"):
        if info.get("source") == "env":
            return "已配置（环境变量 YSD_WECHAT_WEBHOOK）"
        return f"已配置（{info.get('path')}）"
    tried = "、".join(info.get("candidates") or []) or "（无候选路径）"
    return f"未配置（已尝试：{tried}；也可设置环境变量 YSD_WECHAT_WEBHOOK）"


def _jc_post_webhook(text: str, tag: str = "[提醒]") -> bool:
    """向企业微信 webhook POST 一条文本；没有配置时记一次原因并返回 False。

    标准库 urllib、超时 3 秒、失败只记日志不重试（提醒是提示性质，不能拖住主循环）。
    无论成功、失败还是没配置，都写一条日志（含 HTTP 状态 / errcode / 尝试路径）。
    `tag` 只影响日志前缀（jc 提醒用 [提醒]，脚本停止用 [停止]），通道完全相同。
    """
    info = _jc_webhook_info()
    url = str(info.get("url") or "").strip()
    if not url:
        # 每次提醒都必须留下「为什么没发」，不能用诊断开关吞掉
        log(f"{tag} 企业微信未发送：{_jc_webhook_desc(info)}")
        return False
    try:
        import json
        import urllib.request

        body = json.dumps({"msgtype": "text", "text": {"content": text}},
                          ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url, data=body, method="POST",
            headers={"Content-Type": "application/json; charset=utf-8"})
        with urllib.request.urlopen(req, timeout=3) as resp:
            status = getattr(resp, "status", None)
            raw = resp.read(512)
        try:
            data = json.loads(raw.decode("utf-8", "replace") or "{}")
        except ValueError:
            data = {}
        if data.get("errcode", 0) not in (0, None):
            log(f"{tag} 企业微信发送失败：HTTP {status} "
                f"errcode={data.get('errcode')} errmsg={data.get('errmsg')}（不重试）")
            return False
        log(f"{tag} 企业微信已发送（HTTP {status}，errcode={data.get('errcode', 0)}，"
            f"errmsg={data.get('errmsg', '')}）")
        return True
    except Exception as exc:
        log(f"{tag} 企业微信发送失败（只记日志，不重试）："
            f"{type(exc).__name__}: {exc}")
        return False


def _notify_script_stopped(reason: str) -> None:
    """脚本自行结束的唯一出口：同一个 webhook 发一条「脚本停止了」。

    覆盖脚本自己能执行到最后的停机路径：垂直判定停机、缺屏幕坐标、
    未捕获异常终止。只发一次（后面的路径直接返回），发送失败只记日志。

    做不到的情况：宿主「停止」按钮 / F12 急停是进程级强杀（TerminateProcess），
    本函数不会被执行——强杀不给 Python 任何收尾机会，`finally` 也不会跑；
    那种情况只能由宿主在 terminate 前先发通知（当前宿主没有这个时序）。
    """
    global _script_stop_notified
    if _script_stop_notified:
        return
    _script_stop_notified = True
    log(f"脚本停止（{reason}）→ 企业微信发送「{STOP_TEXT}」")
    try:
        _jc_rec_stop_all(f"脚本停止（{reason}）")   # 先把录像收尾（写完索引）再发通知
    except Exception:
        pass
    _jc_post_webhook(STOP_TEXT, tag="[停止]")


def _jc_rec_stop(reason: str) -> None:
    """请求结束当前那一路录制，并只记一条可见日志（重复调用安全）。"""
    rec = _JC_REC
    if rec is None or not rec.is_alive():
        return
    rec.request_stop(reason)
    log(f"[录像] {reason} → 结束本段录像")


def _ptr_client_rect(info):
    """取 UM 客户区 (left, top, width, height)；无效返回 None。"""
    rect = info.get("client_rect") if isinstance(info, dict) else None
    if not (isinstance(rect, (list, tuple)) and len(rect) >= 4):
        return None
    try:
        left, top = float(rect[0]), float(rect[1])
        width, height = float(rect[2]), float(rect[3])
    except (TypeError, ValueError, IndexError):
        return None
    if not all(math.isfinite(v) for v in (left, top, width, height)):
        return None
    if width <= 1 or height <= 1:
        return None
    return left, top, width, height


def _um_release(state, reason: str, end_round: bool = True) -> None:
    """收尾：解除抑制 + 结束录像（重复调用安全），不按 ESC。"""
    _um_set_suppress(state, False)
    if not state.get("jc_rec_stopped"):
        state["jc_rec_stopped"] = True
        _jc_rec_stop(reason)
    if end_round:
        state["um_jc_active"] = False
        state["um_jc_end_at"] = 0.0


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


def _jz_alert_scan(snap, state) -> None:
    """外层 YOLO 检出 jz*（卷轴）→ 企业微信提醒。

    规则：
    - 同一段连续出现只提醒一次（连续 2 帧看不到才算结束）；
    - 两次提醒至少间隔 jz_alert_cooldown_s（默认 30s，含重新出现的场景）；
    - 发送在线程里做，失败只记日志；精简日志保留一行触发记录。
    """
    if not CONFIG.get("jz_alert_enabled", True):
        return
    if snap is None or str(getattr(snap, "source", "screen") or "").strip().lower() in ("", "none"):
        return
    limit = CONFIG.get("jz_alert_min_conf", MIN_CONF)
    try:
        hits = _outer_class_dets(snap, JZ, limit)
    except Exception:
        return
    now = time.monotonic()
    snap_seq = getattr(snap, "seq", None)
    if not hits:
        if snap_seq is not None and snap_seq == state.get("jz_absent_seq"):
            return
        state["jz_absent_seq"] = snap_seq
        state["jz_absent"] = int(state.get("jz_absent", 0)) + 1
        if state["jz_absent"] >= 2:
            state["jz_active"] = False
        return
    state["jz_absent_seq"] = None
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
    if mode in ("dual_layer", "multi_layer") and on_rope:
        # 在绳子上时 X 由绳子决定：暂停离区判断（既不推进也不清零 away_since）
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
    elif mode in ("dual_layer", "multi_layer"):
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


def _safety_sync_gap_s() -> float:
    """安全区回拉重同步间隔：中位 0.70s 右偏；关闭时退回旧固定 0.8s。"""
    if not (CONFIG["human_enabled"] and CONFIG.get("human_lognorm_enabled", True)):
        return 0.8
    return _rand_lognorm_s(0.70, 0.30, 0.40, 1.3)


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
    # 异步寻路工作线程不直接调 _attack_probe / 改写共享 state 与 MonsterTracker；
    # 主线程每帧已更新 state["combat_interrupt_ok"]，避免多线程无锁竞态。
    if threading.current_thread().name == "fullmap-motion-exec":
        return False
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


def _dl_layer(me_cy, safe_zones, ropes):
    """按安全区 Y 判定当前层：离哪个安全区的 Y 区间最近就算哪层。

    安全区按 Y 中点从上到下排序，上半数=upper、下半数=lower；
    只有 1 个安全区时用它自己的 Y 中点分上下；没有安全区时退回绳子几何。
    """
    try:
        me_cy = float(me_cy)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(me_cy):
        return None
    zones = []
    for z in safe_zones or []:
        if not isinstance(z, dict):
            continue
        try:
            y = float(z.get("y") or 0)
            h = float(z.get("h") or 0)
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(y) and math.isfinite(h)) or h <= 0:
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
        mid_cut = 0.5 * (zones[0][2] + zones[-1][2])
        return "upper" if zones[idx][2] <= mid_cut else "lower"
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


def _reset_dual_layer_runtime(state, reason):
    """模式或小地图/安全区配置变化时，释放输入并清除旧阶段。"""
    _release_inputs(state, reason)
    _patrol_clear_lock(state, reason)
    for key in (
            "patrol_group_move", "patrol_combat_plan",
            "dl_phase_enter_at", "dl_no_monster_since", "dl_rm_missing_since",
            "dl_prepare_first_y", "dl_prepare_jumps", "dl_prepare_down_at",
            "dl_y_stable_start", "dl_last_rm_y", "dl_align_samples",
            "dl_landed_at", "dl_jump_cooldown_until", "dl_stuck_first_y",
            "dl_stuck_first_at", "dl_stuck_last_warn", "dl_last_cross_dir",
            "dl_x_align_count", "dl_x_align_seq", "dl_x_wait_log_at",
            "dl_grab_fail_since", "dl_grab_start_y",
            "dl_climb_latched", "dl_climb_off_since", "dl_on_rope",
            "dl_climb_confirm", "dl_climb_last_seq",
            "dl_tp_target", "dl_active_rope", "dl_tp_blocked",
            "dl_drop_no_rope", "dl_drop_target", "dl_drop_used", "dl_drop_chain",
            "dl_drop_shift_until", "dl_drop_shift_dir",
            "dl_rope_still_since", "dl_rope_still_y",
            "dl_drop_from_layer", "dl_leave_rope_until", "dl_blocked_hang_log_at",
            "dl_outer_mid_since", "dl_align_mid_clear", "dl_align_mid_seq",
            "dl_climb_saw_mid", "dl_mid_off_since", "dl_climb_diag_at",
            "dl_climb_seen_x", "dl_dismount_done",
            "dl_far_stall_since", "dl_far_stall_x", "dl_far_stall_y",
            "dl_rope_above_key", "dl_rope_above_since",
            "dl_cx_hist",
            "ml_level", "ml_level_pending", "ml_level_since", "ml_dir",
            "ml_switch_n", "ml_switch_at", "ml_pause_until", "ml_levels_logged",
            "dl_tp_settle_until", "dl_tp_nudge_until",
            "dl_idle_wait_eff", "dl_hesitate_until",
            "dl_layer_stable", "dl_layer_pending_raw",
            "dl_layer_confirm", "dl_layer_last_seq",
            "dl_rope_blocked", "dl_drop_blocked", "dl_move_token",
            "dl_move_first_x", "dl_move_first_at", "dl_no_route_since",
            "dl_no_route_log_at", "dl_rope_stall_recover_n",
            "dl_extra_until", "dl_no_monster_tick_at", "dl_landed_until",
            "dl_no_monster_freeze_since",
            "dl_rm_acc_tick", "dl_rm_acc_window", "dl_rm_acc",
            "dl_grab_dir", "dl_transition_dir",
            "dl_sweet_zone", "dl_sweet_hold_since", "dl_force_brake_at",
            "dl_outside_sweet_since",
            "dl_chase_cx", "dl_chase_at",
            "dl_grab_cycle", "dl_grab_backoff_count", "dl_grab_backoff_until",
            "dl_grab_rope_key", "dl_grab_rose_confirm", "dl_grab_rose_last_seq",
            "dl_grab_diag_seq", "dl_grab_diag_at",
            "dl_last_jump_at", "dl_jump_from_y", "dl_jump_log_at", "dl_jump_up_until",
            "dl_switch_from_y", "dl_drop_nowhere_n", "dl_rope_still_log_at",
            "dl_top_reach_since",
            "dl_dbg_mm_seq", "dl_dbg_mm_frames", "dl_dbg_mm_t0",
            "dl_mm_seq_at", "dl_mm_fps",
            "dl_dbg_jump_until", "dl_dbg_jump_log_at", "dl_dbg_jump_y0", "dl_dbg_jump_t0",
            "safety_pull_until", "safety_pull_block_dir",
            "dl_warned_no_zone"):
        state.pop(key, None)
    state["dl_phase"] = "IDLE"
    state["dl_y_stable_count"] = 0
