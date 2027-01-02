# -*- coding: utf-8 -*-
"""demo_follow_me 語意模組：畫面擷取、YOLO 偵測、主角色（realme）識別與血藍/OCR。"""







def _fmt_box(det):
    """日志用的屏幕框格式。"""
    return _fmt_xyxy(det.screen_xyxy)


def _capture_size():
    """当前 me 推理区域的 (宽, 高)：分域检测下 me/T 只在这块上跑。

    没画 me 位置区域时返回 None —— 这时根本不跑 me/T，
    没有尺度可检查。
    """
    me = _zone_of("me")
    try:
        if me and len(me) >= 4:
            return int(me[2]), int(me[3])
    except (TypeError, ValueError):
        pass
    return None


def _realme_still_watchdog(state, mm, now) -> None:
    """小地图上 realme 长时间没移动 → 抛异常停止脚本。

    只统计“有位置”的帧：小地图丢帧（拿不到黄菱形）直接跳过，不累计时间，
    避免识别丢失被误判成“角色没动”。位置与上一次记录的基准点距离
    ≥ realme_still_move_px 就重新计时。
    """
    pos = _realme_me_pos(mm)
    if pos is None:
        return
    cx, cy = pos
    th = float(CONFIG.get("realme_still_move_px", 1.5))
    ref = state.get("realme_still_pos")
    if (ref is None
            or math.hypot(cx - float(ref[0]), cy - float(ref[1])) >= th):
        state["realme_still_pos"] = (cx, cy)
        state["realme_still_since"] = now
        state["ml_still_recover_n"] = 0
        state.pop("ml_still_deadline", None)
        return
    since = state.get("realme_still_since")
    if since is None:
        state["realme_still_since"] = now
        return
    limit = float(CONFIG.get("realme_still_stop_s", 60.0))
    mode = str(state.get("active_mode") or CONFIG.get("grind_mode") or "")
    if mode != "multi_layer":
        state.pop("ml_still_deadline", None)
    recover_s = float(CONFIG.get("multi_layer_still_recover_s", 45.0))
    recover_max = max(0, int(CONFIG.get("multi_layer_still_recover_max", 2)))
    recover_n = int(state.get("ml_still_recover_n") or 0)
    if (mode == "multi_layer" and recover_s > 0.0
            and now - float(since) >= recover_s and recover_n < recover_max):
        # 先恢复再停止：无入口、层表误判、状态残留都可能让角色静止，
        # 直接杀脚本会把本可恢复的等待变成停机。重置状态机、清黑名单并反向，
        # 给一次重新规划的机会；实际移动后 recover_n 会清零。
        # 最终停止期限只记录一次，不能被每次恢复不断向后推。
        if limit > 0 and state.get("ml_still_deadline") is None:
            state["ml_still_deadline"] = float(since) + limit
        old_dir = str(state.get("ml_dir") or "down")
        _reset_dual_layer_runtime(state, "多层挂机静止看门狗：自动恢复")
        state["ml_still_recover_n"] = recover_n + 1
        state["ml_dir"] = "up" if old_dir == "down" else "down"
        state["realme_still_pos"] = (cx, cy)
        state["realme_still_since"] = now
        log(f"[看门狗] realme 已 {now - float(since):.0f}s 没有移动"
            f"（小地图 {cx:.1f},{cy:.1f}），第 {recover_n + 1}/{recover_max} 次"
            f"自动恢复：清空换层状态与黑名单，方向改为 {state['ml_dir']}")
        return
    deadline = (state.get("ml_still_deadline") if mode == "multi_layer" else None)
    stop_at = float(deadline) if deadline is not None else float(since) + limit
    if limit > 0 and now >= stop_at:
        total_s = now - (float(deadline) - limit) if deadline is not None else now - float(since)
        log(f"[看门狗] realme 已累计 {total_s:.0f}s 没有移动"
            f"（小地图 {cx:.1f},{cy:.1f}），自动恢复后仍无效，停止脚本")
        raise RuntimeError("realme 长时间没有移动")


def _jc_rec_rect():
    """录像区域 = 当前识别区域（camera/lkvm 为 camera_rect，屏幕/窗口为外层区域）。

    尺寸/位置完全取自宿主识别用的 ROI；不再把坐标夹到主屏，避免把
    LKVM/采集卡的帧内坐标误当成屏幕坐标。不可用返回 None。
    """
    api = globals().get("screen")
    fn = getattr(api, "recognized_rect", None)
    if fn is None:
        return None
    try:
        raw = fn()
        x, y, w, h = (int(v) for v in raw)
    except Exception:
        return None
    if w <= 0 or h <= 0:
        return None
    return (x, y, w, h)


class _JcRecorder(threading.Thread):
    """shapes 进入后录识别区域，直到按完 ESC / UM 断线 / 兜底超时 / 到达上限。

    - 帧率固定 `jc_rec_fps`，不跟随识别帧（识别帧率低且有抖动，复用会像幻灯片）；
    - 编码按 avc1(mp4) → H264(mp4) → mp4v(mp4) → MJPG(avi) 依次尝试，
      哪个 `isOpened()` 成功就用哪个；Windows 10/11 自带 H.264 / MPEG-4 Part 2 /
      MJPEG 解码，不装额外解码器也能直接播放；
    - 取帧统一交给宿主的 screen.grab_recognized()：camera/LKVM 按 camera_rect
      从源帧裁剪，屏幕/窗口走原 grab；尺寸严格等于识别区域；
    - 任何异常都只记日志、本线程自行退出，主流程完全不受影响。
    """

    def __init__(self, folder, rect, base, grabber, fps, max_s, max_mb,
                 min_free_mb, on_done):
        super().__init__(daemon=True, name="jc-recorder")
        self.grabber = grabber
        self.folder = folder
        w = max(16, int(rect[2]) - int(rect[2]) % 2)   # 多数编码器要求偶数宽高
        h = max(16, int(rect[3]) - int(rect[3]) % 2)
        self.rect = (int(rect[0]), int(rect[1]), w, h)
        self.base = base
        self.fps = max(1.0, float(fps))
        self.max_s = max(1.0, float(max_s))
        self.max_mb = max(1.0, float(max_mb))
        self.max_bytes = self.max_mb * 1048576.0
        self.min_free_bytes = max(0.0, float(min_free_mb)) * 1048576.0
        self.on_done = on_done
        self.stop_event = threading.Event()
        self.reason = ""
        self.path = ""
        self.frames = 0
        self.started_at = 0.0

    def request_stop(self, reason: str) -> None:
        if not self.reason:
            self.reason = str(reason)
        self.stop_event.set()

    def _open_writer(self):
        """按兼容性从高到低试编码器；返回 (writer, path, 最后一次错误)。

        顺序按「Windows 自带、无需额外 dll」优先：mp4v → MJPG → avc1 → H264。
        avc1/H264 依赖 FFmpeg 的 libopenh264，缺 dll 时会先打印
        "Failed to load OpenH264 library"，所以放到最后，正常机器根本不会走到。
        """
        last_err = ""
        for fourcc, ext in (("mp4v", ".mp4"), ("MJPG", ".avi"),
                            ("avc1", ".mp4"), ("H264", ".mp4")):
            path = os.path.join(self.folder, self.base + ext)
            writer = None
            try:
                writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*fourcc),
                                         self.fps, (self.rect[2], self.rect[3]))
            except Exception as exc:
                last_err = f"{fourcc}: {type(exc).__name__}: {exc}"
            if writer is not None and writer.isOpened():
                _diag(f"[录像] 编码器={fourcc} 文件={os.path.basename(path)}")
                return writer, path, ""      # 成功：绝不能 release，交给录制线程
            if writer is not None:
                last_err = last_err or f"{fourcc} 打开失败"
                try:
                    writer.release()
                except Exception:
                    pass
            try:
                if os.path.exists(path) and os.path.getsize(path) == 0:
                    os.remove(path)          # 失败的编码器不留 0 字节空文件
            except OSError:
                pass
        return None, "", last_err

    def run(self) -> None:
        writer = None
        try:
            self.started_at = time.monotonic()
            writer, self.path, _err = self._open_writer()
            if writer is None:
                log("[录像] 没有可用编码器（mp4v/MJPG/avc1/H264 都打不开）→ 本次不录像"
                    + (f"：{_err}" if _err else ""))
                return
            w, h = self.rect[2], self.rect[3]
            period = 1.0 / self.fps
            next_t = time.monotonic()
            last_chk = next_t
            fails = 0
            while not self.stop_event.is_set():
                now = time.monotonic()
                if now - self.started_at >= self.max_s:
                    self.request_stop(f"到达最长录制 {self.max_s:g}s")
                    break
                try:
                    frame = self.grabber()
                    if frame is None:
                        raise RuntimeError("识别区域抓取返回空帧")
                    if frame.shape[0] < h or frame.shape[1] < w:
                        raise RuntimeError(
                            f"识别区域取帧过小：{frame.shape[1]}×{frame.shape[0]}"
                            f" < {w}×{h}")
                    if frame.shape[0] != h or frame.shape[1] != w:
                        # 编码器要求偶数宽高；识别区域是奇数时只裁掉最右/最下 1px
                        frame = np.ascontiguousarray(frame[:h, :w])
                    writer.write(frame)
                    self.frames += 1
                    fails = 0
                except Exception as exc:   # 抓取/编码偶发失败：连续 20 次才放弃
                    fails += 1
                    if fails >= 20:
                        self.request_stop(
                            f"连续抓取识别区域失败 {fails} 次"
                            f"（{type(exc).__name__}: {exc}）")
                        break
                if now - last_chk >= 1.0:   # 每秒一次磁盘占用检查
                    last_chk = now
                    try:
                        size = os.path.getsize(self.path)
                    except OSError:
                        size = 0
                    if size >= self.max_bytes:
                        self.request_stop(f"文件达到上限 {self.max_mb:g}MB")
                        break
                    try:
                        free = shutil.disk_usage(self.folder).free
                    except OSError:
                        free = self.min_free_bytes
                    if free < self.min_free_bytes:
                        self.request_stop(f"磁盘剩余不足 {self.min_free_bytes / 1048576.0:g}MB")
                        break
                next_t += period
                delay = next_t - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                else:
                    next_t = time.monotonic()      # 跟不上就丢帧，不补录
        except Exception as exc:
            self.reason = self.reason or f"异常 {type(exc).__name__}: {exc}"
            log(f"[录像] 录制异常终止（不影响主流程）：{type(exc).__name__}: {exc}")
        finally:
            try:
                if writer is not None:
                    writer.release()           # 收尾写索引，mp4/avi 才能正常播放
            except Exception:
                pass
            secs = (time.monotonic() - self.started_at) if self.started_at else 0.0
            if self.path:
                try:
                    mb = os.path.getsize(self.path) / 1048576.0
                except OSError:
                    mb = 0.0
                if self.frames == 0:
                    log("[录像] 写入 0 帧，文件可能无效（编码器未真正生效）："
                        f"{self.path}")
                _diag(f"[录像] 结束（{self.reason or '正常'}）：{self.path}，"
                    f"{secs:.1f}s，{self.frames} 帧，{mb:.1f} MB")
            try:
                if callable(self.on_done):
                    self.on_done(self)
            except Exception:
                pass


def _jc_rec_start(state, key=None) -> None:
    """进入 shapes 时开录（失败只记日志，绝不影响提醒与主流程）。

    - 区域 = 外层识别区域；没框选 / 区域无效 → 不录，只记一条原因；
    - 同一时间只允许一路：已有录制在进行时只记日志，不开第二个文件；
    - 开录前检查磁盘余量；文件名带毫秒时间戳 + 本局 game_number/round_id。
    """
    global _JC_REC
    if not CONFIG.get("jc_rec_enabled", True):
        return
    try:
        folder = str(CONFIG.get("jc_rec_dir") or "").strip()
        if not folder:
            return
        with _JC_REC_LOCK:
            cur = _JC_REC
            if cur is not None and cur.is_alive():
                _diag("[录像] 已有一路录制在进行 → 本次触发不再开第二个文件")
                return
        if not _IMAGING_OK:
            log("[录像] 缺少 cv2/numpy，跳过录制")
            return
        screen_api = globals().get("screen")
        grabber = getattr(screen_api, "grab_recognized", None)
        if grabber is None:
            log("[录像] 宿主未提供识别区域抓取接口 → 本次不录像")
            return
        rect = _jc_rec_rect()
        if rect is None:
            log("[录像] 没有可用的识别区域（camera_rect/ROI 未配置或无效）→ 本次不录像")
            return
        os.makedirs(folder, exist_ok=True)
        min_free = float(CONFIG.get("jc_rec_min_free_mb", 512.0))
        free_mb = shutil.disk_usage(folder).free / 1048576.0
        if free_mb < min_free:
            log(f"[录像] 磁盘剩余 {free_mb:.0f}MB < {min_free:.0f}MB → 本次不录像")
            return
        stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime())
        ms = int(time.time() * 1000) % 1000
        if key:
            base = f"jc_{stamp}_{ms:03d}_shapes_{key[0]}-{key[1]}"
        else:
            base = f"jc_{stamp}_{ms:03d}_shapes"
        rec = _JcRecorder(
            folder, rect, base, grabber,
            fps=CONFIG.get("jc_rec_fps", 10),
            max_s=CONFIG.get("jc_rec_max_s", 300.0),
            max_mb=CONFIG.get("jc_rec_max_mb", 2048.0),
            min_free_mb=min_free,
            on_done=_jc_rec_done)
        with _JC_REC_LOCK:
            _JC_REC = rec
        state["jc_rec_started_at"] = time.monotonic()
        state["jc_rec_stopped"] = False
        rec.start()
        log(f"[录像] shapes 进入 → 开始录识别区域 {rect[2]}×{rect[3]} @ "
            f"{float(CONFIG.get('jc_rec_fps', 10)):g}fps："
            f"{os.path.join(folder, base)}.mp4|.avi")
    except Exception as exc:
        log(f"[录像] 启动失败（不影响主流程）：{type(exc).__name__}: {exc}")


def _ptr_region(info):
    """可用于落点的屏幕矩形 (x1, y1, x2, y2)：识别区 ∩ 客户区，按 margin 内缩。

    识别区取宿主 recognized_rect：屏幕源直接用，camera/lkvm 源按
    client_rect+frame_size 换算到屏幕。取不到识别区时退回客户区内缩。
    """
    rect = _ptr_client_rect(info)
    if rect is None:
        return None
    left, top, width, height = rect
    margin = float(CONFIG.get("um_esc_click_region_margin_px", 8.0))
    # 客户区内缩后作为最终兜底边界
    cl, ct = left + margin, top + margin
    cr, cb = left + width - margin, top + height - margin
    if cr <= cl or cb <= ct:
        cl, ct, cr, cb = left + 1, top + 1, left + width - 1, top + height - 1
    region = (cl, ct, cr, cb)
    api = globals().get("screen")
    fn = getattr(api, "recognized_rect", None)
    if fn is not None:
        try:
            rx, ry, rw, rh = (float(v) for v in fn())
            if rw > 4 and rh > 4:
                cands = [(rx, ry, rx + rw, ry + rh)]      # 视为屏幕坐标
                frame = info.get("frame_size") if isinstance(info, dict) else None
                try:
                    fw, fh = float(frame[0]), float(frame[1])
                except (TypeError, ValueError, IndexError):
                    fw = fh = 0.0
                if fw > 1 and fh > 1:
                    sx = left + rx * width / fw           # 视为帧坐标 → 换算
                    sy = top + ry * height / fh
                    cands.append((sx, sy, sx + rw * width / fw,
                                  sy + rh * height / fh))
                for box in cands:
                    x1, y1 = max(box[0], cl), max(box[1], ct)
                    x2, y2 = min(box[2], cr), min(box[3], cb)
                    if x2 - x1 > 12 and y2 - y1 > 12:
                        region = (x1, y1, x2, y2)
                        break
        except Exception:
            pass
    return region


def _realme_click_point(state):
    """取 realme 的屏幕绝对坐标（点击用）：返回 ((x, y), 来源) 或 (None, '无')。

    优先用本局抑制前最后一次真值 realme（小游戏期间角色不会移动，位置不漂）；
    没有记忆时才读最新识别结果，避免拿小游戏里的误检去点。
    """
    mem = state.get("realme_mem") or {}
    try:
        box = mem.get("box")
        if box:
            return ((float(box[0]) + float(box[2])) / 2.0,
                    (float(box[1]) + float(box[3])) / 2.0), "记忆"
    except (TypeError, ValueError, IndexError):
        pass
    snap = _snapshot()
    if snap is not None:
        thr = float(CONFIG.get("realme_attack_min_conf", 0.30))
        dets = _outer_class_dets(snap, REALME, thr)
        if dets:
            best = max(dets, key=lambda d: float(getattr(d, "conf", 0.0) or 0.0))
            try:
                cx, cy = best.screen_center
                return (float(cx), float(cy)), "实时"
            except (TypeError, ValueError, IndexError):
                pass
    return None, "无"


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
        if _delay >= 0.0 and now - _end_at >= _delay:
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
                if delay <= 0.0:
                    _um_finish_shapes(state, key, now)
            else:
                delay = float(state.get("um_jc_esc_delay") or 0.0)
                if delay >= 0.0 and now - end_at >= delay:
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



def _expand_box(box, rng):
    """按 上/下/左/右（兼容仅含 forward 的新结构）像素外扩矩形（屏幕坐标）。"""
    x1, y1, x2, y2 = box
    fwd = float(rng.get("forward", 0) or 0)
    left = float(rng.get("left", fwd) or 0)
    right = float(rng.get("right", fwd) or 0)
    return (x1 - left, y1 - float(rng.get("up", 0) or 0),
            x2 + right, y2 + float(rng.get("down", 0) or 0))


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

    _hat_on = bool(CONFIG.get("realme_hat_enabled", False))
    _need_ctx = any(
        (_RP_STAR_ENABLED and getattr(d, "cv_star", None) is None)
        or (_RP_NAME_ENABLED and getattr(d, "cv_name", None) is None)
        or (_hat_on and getattr(d, "cv_hat", None) is None)
        for d, *_ in valid
    )
    star_ctx = None
    if (_need_ctx and (_RP_STAR_ENABLED or _RP_NAME_ENABLED or _hat_on)
            and _IMAGING_OK and len(valid) >= _RP_STAR_MIN_CANDS):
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
        _pre_star = getattr(det, "cv_star", None)
        if _pre_star is not None and _RP_STAR_ENABLED:
            star = float(_pre_star)
        elif star_ctx is not None and _RP_STAR_ENABLED:
            try:
                star = _realme_star_score(star_ctx, det)
            except Exception:
                star = 0.0
        else:
            star = 0.0
        _pre_nam = getattr(det, "cv_name", None)
        if _pre_nam is not None and _RP_NAME_ENABLED:
            nam = float(_pre_nam)
        elif star_ctx is not None and _RP_NAME_ENABLED:
            try:
                nam = _realme_name_score(star_ctx, det)
            except Exception:
                nam = 0.0
        else:
            nam = 0.0
        _pre_hat = getattr(det, "cv_hat", None)
        if _pre_hat is not None and _hat_on:
            hat = float(_pre_hat)
        elif star_ctx is not None and _hat_on:
            try:
                hat = _realme_hat_score(star_ctx, det)
            except Exception:
                hat = 0.0
        else:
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
        if cur_me is not None:
            anchor["me"] = cur_me
        state["rp_far"] = None
        state["rp_stamp"] = stamp
        state["rp_result"] = [best[2]]
        return [best[2]]

    _in_switch = (
        state.get("dl_phase") in ("JUMP_SWITCH_DOWN", "DROP_DOWN", "ALIGN")
        or state.get("fullmap_phase") in ("EXECUTE", "VERIFY", "RECOVER")
    )
    _anchor_age = now - float(anchor.get("ts") or 0.0)

    # 画面中仅存在 1 个合理 realme 框：仅在切层/锚点已失联或身份 CV 确认时允许单帧快速重锚，
    # 避免真主角被遮挡 1 帧时被他处低分误检框瞬间劫持锚点（其余走下方多帧稳定+方向校验）。
    if len(valid) == 1:
        _vdet, _vbox, _vcx, _vcy, _vw, _vh = valid[0]
        _vconf = float(getattr(_vdet, "conf", 0.0))
        _cv_confirmed = False
        if _RP_STAR_ENABLED or _RP_NAME_ENABLED or _hat_on:
            _ps1 = getattr(_vdet, "cv_star", None) if _RP_STAR_ENABLED else 0.0
            _pn1 = getattr(_vdet, "cv_name", None) if _RP_NAME_ENABLED else 0.0
            _ph1 = getattr(_vdet, "cv_hat", None) if _hat_on else 0.0
            _sc1 = None
            if (_ps1 is None or _pn1 is None or _ph1 is None) and _IMAGING_OK:
                _sc1 = star_ctx if star_ctx is not None else _realme_star_frame_ctx()
            try:
                _s1 = (float(_ps1) if _ps1 is not None
                       else (_realme_star_score(_sc1, _vdet) if _sc1 is not None else 0.0))
                _n1 = (float(_pn1) if _pn1 is not None
                       else (_realme_name_score(_sc1, _vdet) if _sc1 is not None else 0.0))
                _h1 = (float(_ph1) if _ph1 is not None
                       else (_realme_hat_score(_sc1, _vdet) if _sc1 is not None else 0.0))
                _cv_confirmed = (_s1 > 0.0 or _n1 > 0.0 or _h1 > 0.0)
            except Exception:
                _cv_confirmed = False
        if (_vconf >= 0.25 and (_in_switch or _cv_confirmed
                                or (_anchor_age >= 0.6 and _vconf >= 0.50))):
            anchor["cx"], anchor["cy"] = float(_vcx), float(_vcy)
            anchor["w"], anchor["h"] = float(_vw), float(_vh)
            anchor["box"] = tuple(float(v) for v in _vbox)
            anchor["ts"] = now
            anchor["conf"] = _vconf
            if cur_me is not None:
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
    _dir_rejected = False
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
            # 且禁止落入下方门控兜底覆写锚点；同向/静止才放行。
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
                state["rp_pick_box"] = tuple(float(v) for v in far["box"])
                state["rp_far"] = None
                log(f"[realme先验] 远处候选连续 {far['n']} 帧稳定 → 重锚 "
                    f"({far['cx']:.0f},{far['cy']:.0f}) "
                    f"conf={float(getattr(far['det'], 'conf', 0.0)):.2f}")
                state["rp_stamp"] = stamp
                state["rp_result"] = [far["det"]]
                return [far["det"]]
            _dir_rejected = True
            far["n"] = 0
            state["rp_far"] = far
            _diag("[realme先验] 远处候选位移方向与黄点相反，不重锚（防误选他人）")
    else:
        state["rp_far"] = None

    # 门控兜底：仅当未被方向校验明确拒绝，且处于切层阶段或锚点已持续失联（>=0.6s）且高置信时才接管，
    # 防止单帧遮挡立刻被远处伪目标推翻门控/CV/方向校验。
    if valid and not _dir_rejected:
        best_fb = max(valid, key=lambda v: float(getattr(v[0], "conf", 0.0)))
        if (_in_switch
                or (_anchor_age >= 0.6
                    and float(getattr(best_fb[0], "conf", 0.0)) >= 0.55)):
            # 门控兜底放行时同步重锚 rp_anchor（含全图巡路与失联后的高分框），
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
        _fm_ts = time.monotonic()
        state["realme_facing_model"] = facing
        state["realme_facing_model_at"] = _fm_ts
        state["realme_facing_model_sample"] = (facing, _fm_ts, None)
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
        shm_ok = False
        try:
            from app import shm_ipc as _shm_ipc
            shm_ok = bool(_shm_ipc.write_channel(path, payload, size=8192))
        except Exception:
            shm_ok = False
        if shm_ok:
            return
        now_d = time.monotonic()
        if now_d - float(getattr(_publish_realme_final, "_disk_at", 0.0)) < 0.25:
            return
        _publish_realme_final._disk_at = now_d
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


def _reset_after_teleport(state) -> None:
    """P2-H7: 瞬移后立刻清空旧视口追踪、主角色融合缓存与定位速度外推缓存，避免旧帧反向拉回。"""
    state["realme_last_box"] = None
    state["realme_last_at"] = 0.0
    for _k in ("rp_anchor", "rp_pick_box", "rp_far", "rp_stamp", "rp_result",
               "realme_mem", "realme_anchor", "probe_key", "probe", "attack_lock"):
        state.pop(_k, None)
    state["monster_tracker_tracks"] = []
    state["monster_tracker_stamp"] = None
    for _tr_key in ("monster_tracker", "fullmap_tracker"):
        _tr = state.get(_tr_key)
        if _tr is None:
            continue
        try:
            # 仅清空旧轨迹与时间基线，不单独推进 generation（避免与宿主 _map_generation 脱节导致拒收新帧）
            if hasattr(_tr, "tracks") and isinstance(_tr.tracks, list):
                _tr.tracks = []
                if hasattr(_tr, "last_ts"):
                    _tr.last_ts = None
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
