# -*- coding: utf-8 -*-
"""MainWindow Mixin Part 3 (losslessly split from app/main_window.py)."""

from __future__ import annotations

from .main_window_shared import *  # noqa: F401,F403


class MainWindowPart3Mixin:

    def _notify_ugp1_async(self, text: str, tag: str) -> None:
        """企业微信发送丢到守护线程，HTTP 超时不阻塞界面。"""
        notifier = self.notifier

        def _run() -> None:
            try:
                notifier.send(text, timeout=8.0)
                self.ugp1_notify_log.emit(f"{tag} 企业微信已发送：{text}")
            except Exception as exc:  # noqa: BLE001 - 发送失败只记日志
                self.ugp1_notify_log.emit(
                    f"{tag} 企业微信发送失败（只记日志，不重试）：{exc}")

        threading.Thread(target=_run, daemon=True, name="ugp1-notify").start()

    def _on_ugp1_frame(self, view: dict) -> None:
        def _fmt(value):
            return "—" if value is None else str(value)
        self.ugp1_frame_label.setText(
            "最近一帧：running={} in_minigame={} game={} phase={} "
            "action={} action_id={} seq={} type=0x{:02X}".format(
                _fmt(view.get("running")), _fmt(view.get("in_minigame")),
                _fmt(view.get("game_type")), _fmt(view.get("phase")),
                _fmt(view.get("action")), _fmt(view.get("action_id")),
                _fmt(view.get("seq")), int(view.get("msg_type") or 0)))
        # UM 消息驱动的帧率提升：活动期间最高 60fps，结束回 30fps
        self._update_um_fps_boost(view)
        # 鼠标位置标红：只更新「最近一次有效坐标」，本帧没有坐标（心跳 /
        # 无目标帧）时保留旧值，由 TTL 或断线负责清除。
        self._ingest_um_screen_point(view.get("screen_point"))
        self._ingest_shapes_traj(view)

    def _set_um_fps_boost(self, active: bool, reason: str = "") -> None:
        active = bool(active)
        was = bool(getattr(self, "_um_fps_boost", False))
        if active == was:
            return
        self._um_fps_boost = active
        target = LKVM_PUB_FPS_MAX if active else LKVM_PUB_FPS_DEFAULT
        self._log_script(
            f"[LKVM发布] UM {reason or ('消息到达' if active else '结束')}："
            f"发布帧率目标 → {target} fps")

    def _update_um_fps_boost(self, view: dict) -> None:
        """收到 UM 消息：活动期（running && in_minigame 或 MOVE/CLICK）升最高帧率；
        结束时（状态帧变为非活动/断线/超时）回落到默认 30fps。"""
        self._um_last_frame_at = time.monotonic()
        action = str(view.get("action") or "").strip().upper()
        active = bool(view.get("running") and view.get("in_minigame")) \
            or action in ("MOVE", "CLICK")
        if active:
            self._set_um_fps_boost(True, "消息到达")
        else:
            self._set_um_fps_boost(False, "结束")

    def _ingest_shapes_traj(self, view: dict) -> None:
        """shapes 期间把目标点累加成预览轨迹；同局追加，新局清空重画，本局结束即清空。

        UM 的 MOVE 帧通常只带 screen_point（不带 running/in_minigame/game_type），
        所以游戏状态只从非动作帧（阶段事件、心跳）更新，动作帧沿用最近一次状态；
        否则动作帧会被判成「非 shapes」，预览一条线都画不出来。
        """
        action = str(view.get("action") or "").strip().upper()
        if action not in ("MOVE", "CLICK"):
            try:
                self._traj_live = (
                    bool(view.get("running")),
                    bool(view.get("in_minigame")),
                    str(view.get("game_type") or "").strip().lower(),
                    int(view.get("game_number") or 0),
                    int(view.get("round_id") or 0),
                )
            except (TypeError, ValueError):
                pass
        live = self._traj_live
        if live is None:
            return
        running, in_game, game_type, game_number, round_id = live
        if not (running and in_game) or game_type != "shapes":
            # OBS/OBS 信号结束：痕迹线不清（后面 ESC 后的随机移动+点击路径还要接上），
            # 只置 key=None，让下一局开始时重新初始化起点。
            if self._traj_key is not None:
                self._traj_key = None
                self._traj_logged_at = 0
            return
        display = getattr(self, "display", None)
        if display is None:
            return
        key = (game_number, round_id)
        outer = self._outer_screen_rect()
        if key != self._traj_key:
            self._traj_key = key
            self._traj_points = []
            self._traj_logged_at = 0
            # 轨迹起点 = 本轮开始前的指针模型位置（键鼠转发结束位置/上次落点），
            # 否则品红线从 OBS 第一帧目标点才开始，看起来不像从转发后的位置起步。
            try:
                start_pt = view.get("model_before")
                if start_pt is not None:
                    append_traj_point(self._traj_points, start_pt, outer)
            except Exception:
                pass
            display.set_trajectory(self._traj_points or None)
        if self._ptr_trail_fresh():
            # 脚本在跑：实际轨迹由 pointer_trail.json 驱动（_refresh_pointer_trail），
            # 不在这里混入 OBS 目标点，避免两条来源打架。
            return
        if append_traj_point(self._traj_points, view.get("screen_point"), outer):
            count = len(self._traj_points)
            display.set_trajectory(self._traj_points)
            # 现场确认用：首点 + 每 100 点写一行，避免刷屏
            if count == 1 or count - self._traj_logged_at >= 100:
                self._traj_logged_at = count
                self._log_script(
                    f"[UGP1] shapes 轨迹点数={count} 当前点={self._traj_points[-1]}")

    def _ingest_um_screen_point(self, screen_point) -> None:
        """记录最近一次有效 screen_point（桌面绝对坐标），然后刷新预览红点。"""
        if screen_point is not None:
            try:
                self._um_cursor_screen = (float(screen_point[0]),
                                          float(screen_point[1]))
                self._um_cursor_at = time.monotonic()
            except (TypeError, ValueError, IndexError):
                pass
        self._refresh_um_cursor()

    # ------------------------------------------------------------------ #
    # 画面实测光标（模板定位）：轨迹取证 + 首帧闭环初始化
    # ------------------------------------------------------------------ #
    def _cursor_template(self):
        """加载光标模板（只加载一次）；不可用时返回 None 并只提示一次。"""
        if self._cursor_tpl_loaded:
            return self._cursor_tpl
        self._cursor_tpl_loaded = True
        try:
            import base64
            import cv2

            path = resource("tools", "cursor_tpl_1480.json")
            with open(path, "r", encoding="utf-8") as fh:
                meta = json.load(fh)
            buf = base64.b64decode(meta["png_base64"])
            img = cv2.imdecode(np.frombuffer(buf, dtype=np.uint8),
                               cv2.IMREAD_GRAYSCALE)
            if img is None or img.size == 0:
                raise ValueError("模板解码失败")
            self._cursor_tpl = (img, (int(meta["hot"][0]), int(meta["hot"][1])))
        except Exception as exc:  # noqa: BLE001 - 缺失模板只影响取证，不影响控制
            self._cursor_tpl = None
            self._log_script(
                f"[UGP1] 画面光标模板不可用：{exc}（轨迹只记录空值，不冒充真实光标）")
        return self._cursor_tpl

    def _store_cursor_probe(self, probe: dict) -> None:
        with self._cursor_probe_lock:
            self._cursor_probe = probe

    def _cursor_probe_snapshot(self):
        """桥接线程读取的快照（浅拷贝，写入方每次整体替换 dict）。"""
        with self._cursor_probe_lock:
            probe = self._cursor_probe
            return dict(probe) if probe else None

    def _update_cursor_probe(self, frame: np.ndarray) -> None:
        """小游戏期间在预览帧里用模板找真实光标，记录最近一次结果。

        只在 shapes 且 running/in_minigame 时更新；匹配不到就明确标 ok=False，
        由桥接写进轨迹（cursor_ok=false + 原因），绝不用 model 冒充。
        """
        live = self._traj_live
        if not live:
            return
        running, in_game, game_type, game_number, round_id = live
        if not (running and in_game) or game_type != "shapes":
            return
        key = [int(game_number), int(round_id)]
        wall = time.time()
        outer = self._outer_screen_rect()
        tpl = self._cursor_template()
        if frame is None or outer is None or tpl is None:
            reason = ("无预览帧" if frame is None else
                      "未框选区域" if outer is None else "无光标模板")
            self._store_cursor_probe({
                "ok": False, "reason": reason, "score": None,
                "client": None, "screen": None, "wall": wall, "key": key,
                "stable": False, "outer": list(outer) if outer else None,
            })
            return

        import cv2

        img, hot = tpl
        # frame 在 _push_frame 里已经统一翻成 RGB（LKVM BGR→RGB，屏幕/窗口也是 RGB），
        # 所以这里必须用 COLOR_RGB2GRAY。之前写 COLOR_BGR2GRAY 会把 R/B 通道搞反，
        # 灰度值略偏；虽然对光标这种亮色块影响不大，但仍是硬 bug。
        gray = (frame if frame.ndim == 2
                else cv2.cvtColor(frame, cv2.COLOR_RGB2GRAY))
        h, w = gray.shape[:2]
        th, tw = img.shape[:2]
        if th > h or tw > w:
            self._store_cursor_probe({
                "ok": False, "reason": f"预览区域太小({w}×{h})", "score": None,
                "client": None, "screen": None, "wall": wall, "key": key,
                "stable": False, "outer": list(outer),
            })
            return

        with self._cursor_probe_lock:
            prev = self._cursor_probe
        roi = gray
        x0 = y0 = 0
        if (prev and prev.get("ok") and prev.get("client")
                and prev.get("key") == key):
            # 有上一帧结果：先在它附近找，避免整屏相似图形误匹配
            pcx, pcy = int(prev["client"][0]), int(prev["client"][1])
            half = 160
            x0 = max(0, min(w - tw, pcx - half))
            y0 = max(0, min(h - th, pcy - half))
            x1 = min(w, pcx + half + tw)
            y1 = min(h, pcy + half + th)
            if x1 - x0 >= tw and y1 - y0 >= th:
                roi = gray[y0:y1, x0:x1]
        res = cv2.matchTemplate(roi, img, cv2.TM_CCOEFF_NORMED)
        _, best, _, loc = cv2.minMaxLoc(res)
        bx, by = loc[0] + x0, loc[1] + y0
        if best < 0.58 and roi is not gray:
            # 附近没有：整屏再找一次（光标可能被拖到另一处）
            res = cv2.matchTemplate(gray, img, cv2.TM_CCOEFF_NORMED)
            _, best2, _, loc2 = cv2.minMaxLoc(res)
            if best2 > best:
                best, bx, by = best2, loc2[0], loc2[1]

        score = float(best)
        client = [int(bx + hot[0]), int(by + hot[1])]
        ok = score >= 0.60
        stable = bool(
            ok and prev and prev.get("ok") and prev.get("client")
            and prev.get("key") == key
            and abs(client[0] - int(prev["client"][0])) <= 3
            and abs(client[1] - int(prev["client"][1])) <= 3
            and score >= 0.65)
        self._store_cursor_probe({
            "ok": ok,
            "reason": "" if ok else f"匹配分数不足({score:.2f})",
            "score": round(score, 3),
            "client": client if ok else None,
            "screen": ([int(outer[0]) + client[0],
                        int(outer[1]) + client[1]] if ok else None),
            "wall": wall, "key": key, "stable": stable,
            "outer": list(outer),
        })

    def _refresh_um_cursor(self) -> None:
        """按最近一次坐标刷新红点；过期 / 未连接 / 区域外都不画。"""
        display = getattr(self, "display", None)
        if display is None:
            return
        point = self._um_cursor_screen
        if point is None or not self._um_cursor_at or \
                time.monotonic() - self._um_cursor_at > UM_CURSOR_TTL_S:
            display.set_um_cursor(None)
            return
        display.set_um_cursor(
            um_screen_point_to_image(point, self._outer_screen_rect()))

    def _refresh_pointer_trail(self) -> None:
        """把脚本实际鼠标轨迹 pointer_trail.json 画到识别区（痕迹线主来源）。

        脚本每 60ms 节流写盘（屏幕坐标：从键鼠转发结束位置/上次落点起，经 OBS
        跟随全部实际移动，直到 OBS 结束后 ESC+随机移动点击）。文件新鲜才采用；
        转成预览图像像素后直接 set_trajectory（_traj_points 同步为该路径）；
        文件过期（脚本停了/不动了）不清线，保留最后轨迹直到下一局重置。
        """
        display = getattr(self, "display", None)
        if display is None:
            return
        try:
            path = os.path.join(app_dir(), "pointer_trail.json")
            with open(path, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
            ts = float(payload.get("ts") or 0.0)
            raw = payload.get("points") or []
        except (OSError, ValueError, TypeError):
            return
        if time.time() - ts > 2.0 or not raw:
            return
        outer = self._outer_screen_rect()
        if outer is None:
            return
        pts = []
        for p in raw:
            try:
                img = um_screen_point_to_image((float(p[0]), float(p[1])), outer)
            except (TypeError, ValueError, IndexError):
                img = None
            if img is not None:
                pts.append((float(img[0]), float(img[1])))
        if not pts:
            return
        self._ptr_trail_seen_at = time.monotonic()
        if pts != self._traj_points:
            self._traj_points = pts
            display.set_trajectory(pts)

    def _ptr_trail_fresh(self) -> bool:
        """脚本实际轨迹是否正在刷新（新鲜期内由它主导痕迹线，不混入目标点）。"""
        return (time.monotonic()
                - float(getattr(self, "_ptr_trail_seen_at", 0.0) or 0.0)) < 1.5

    def _append_bridge_trail(self, points) -> None:
        """主程序转发模式：ESC 后随机移动+点击的路径续画到痕迹线（屏幕坐标）。"""
        display = getattr(self, "display", None)
        if display is None:
            return
        outer = self._outer_screen_rect()
        if outer is None:
            return
        added = False
        for sp in points or ():
            if append_traj_point(self._traj_points, sp, outer):
                added = True
        if added:
            display.set_trajectory(self._traj_points)

    def _clear_um_cursor(self) -> None:
        """断线：丢弃最近坐标并立即清掉预览红点（轨迹也一并清掉）。"""
        self._um_cursor_screen = None
        self._um_cursor_at = 0.0
        self._traj_key = None
        self._traj_points = []
        self._traj_live = None
        self._traj_logged_at = 0
        self._store_cursor_probe(None)
        display = getattr(self, "display", None)
        if display is not None:
            display.set_um_cursor(None)
            display.set_trajectory(None)

    def _force_release_input(self, reason: str, close_after: bool = False) -> None:
        """向串口补发一帧零状态（停止/急停/异常退出后调用）。

        脚本的按键是脚本进程自己发的，主程序并不知道脚本按过哪些键；脚本被强杀
        时来不及发释放，会留下按键卡住。这里让串口后端清空影子状态并写出一帧
        S（键/鼠标键/修饰键全 0，保留当前坐标），再按需关闭串口。
        """
        # 脚本被强杀时不执行 finally 兜底，方向键/群体攻击/定时槽位键的释放
        # 全靠这里补发。serial 后端靠全零帧实际释放，extra_keys 既用于日志核对，
        # 也覆盖按清单逐个释放的后端（moonlight/background），所以清单必须完整。
        keys = [self.key_config.get("attack_key", "z"),
                self.key_config.get("group_attack_key", "x"),
                self.key_config.get("jump_key", "c"),
                self.key_config.get("teleport_key", "g"),
                "left", "right", "up", "down"]
        for _slot in (self.key_config.get("timed_keys") or []):
            if isinstance(_slot, dict):
                _k = str(_slot.get("key") or "").strip()
                if _k and _k not in keys:
                    keys.append(_k)
        try:
            info = self.core.force_release_all(extra_keys=keys)
        except Exception as exc:  # noqa: BLE001 - 停止流程不因补发失败中断
            self._log_script(
                f"[释放] {reason}：补发释放失败：{type(exc).__name__}: {exc}")
            return
        if info:
            keys = ", ".join(info.get("keys") or []) or "无"
            btns = ", ".join(info.get("buttons") or []) or "无"
            self._log_script(
                f"[释放] {reason}：已向串口补发零状态帧"
                f"（键：{keys}；鼠标：{btns}）")
        else:
            self._log_script(f"[释放] {reason}：串口不可用，未能补发释放")
        if close_after:
            self.core.close_serial("补发释放后关闭")

    def _release_input_later(self, reason: str, close_after: bool = False,
                             delay_ms: int = 0) -> None:
        """把按键补发/关串口放到后台 daemon 线程，UI 线程立即返回。

        串口首次打开要等 1.2s 稳定、Moonlight 远端调用有 3s 超时，都不能占 UI。
        同一时间只跑一个补发任务；期间的多次请求合并（保留最新参数），
        避免停止流程里多个定时器叠加出多次串口打开。
        """
        with self._release_lock:
            delay = max(0, int(delay_ms))
            if self._release_req is None:
                self._release_req = (reason, close_after, delay)
            else:
                # 合并：关串口标记取或（不能因为后到的请求丢掉"最后要关一次"），
                # 延迟取较小值；原因用最新一次，便于日志定位。
                _, old_close, old_delay = self._release_req
                self._release_req = (reason, bool(old_close or close_after),
                                     min(old_delay, delay))
            if self._release_thread is not None and self._release_thread.is_alive():
                return
            self._release_thread = threading.Thread(
                target=self._release_loop, daemon=True, name="input-release")
            self._release_thread.start()

    def _release_loop(self) -> None:
        while True:
            close_when_done = False
            # 先把排队中的补发全部做完（期间新请求合并进来），串口只保持打开
            while True:
                with self._release_lock:
                    req = self._release_req
                    self._release_req = None
                if req is None:
                    break
                reason, close_after, delay_ms = req
                close_when_done = close_when_done or close_after
                if delay_ms > 0:
                    time.sleep(delay_ms / 1000.0)
                # 脚本停止会自己后台补发（串口/Moonlight）。等它写完再补，
                # 这样复用同一个已打开句柄，不会出现"关掉后又被它重新打开"。
                wait_idle = getattr(self.script_runner, "wait_release_idle", None)
                if wait_idle is not None:
                    try:
                        if not wait_idle(10.0):
                            self._log_script(
                                f"[释放] {reason}：等待脚本侧补发超时，继续补发")
                    except Exception:
                        pass
                try:
                    self._force_release_input(reason, close_after=False)  # 只补发
                except Exception as exc:  # noqa: BLE001 - 停止流程不因补发失败中断
                    self._log_script(
                        f"[释放] {reason}：后台补发异常：{type(exc).__name__}: {exc}")
            # 全部补发做完，最后只关一次串口（停止/急停 close_after=True）
            if close_when_done:
                try:
                    self.core.close_serial("停止流程：补发完成后关闭")
                except Exception as exc:  # noqa: BLE001
                    self._log_script(
                        f"[释放] 关闭串口失败：{type(exc).__name__}: {exc}")
            with self._release_lock:
                if self._release_req is None:
                    self._release_thread = None
                    return

    def _stop_script(self) -> None:
        if self.script_runner.running:
            t0 = time.perf_counter()
            # 非阻塞：补发键位释放 + terminate 子进程，立即返回，界面不卡
            self.script_runner.stop(wait=0)
            elapsed = (time.perf_counter() - t0) * 1000
            self._log_script(f"[脚本] 已强制终止脚本进程（stop 耗时 {elapsed:.0f} ms）")
            self.statusBar().showMessage("脚本已停止，可直接再次运行")
        # 不再断开 UM：脚本停止后把转发交回主程序（延迟一点，等子进程释放 COM4）
        QTimer.singleShot(300, self._resume_main_forward)
        self._set_auto_check(False)
        self._update_script_buttons()
        QTimer.singleShot(200, self._update_script_buttons)

    def _on_panic(self, source: str = "F12") -> None:
        """F12 急停与「停止」按钮共用的唯一停止路径。

        source 只影响日志/状态栏措辞；终止脚本、断 UGP1、补发零状态帧、
        关串口、复位勾选与按钮这些动作完全一致。
        """
        is_panic = (source == "F12")
        tag = "急停" if is_panic else "停止"
        reason = "F12 急停" if is_panic else "停止按钮（与 F12 同路径）"
        # 先置位：禁止脚本停止回调恢复 UM 转发，避免和下面的释放/关串口抢串口
        self._stop_all_active = True
        self._stop_forward(reason)
        self._stop_ugp1_if_active(reason)
        if self.script_runner.running:
            t0 = time.perf_counter()
            self.script_runner.stop(wait=0)
            elapsed = (time.perf_counter() - t0) * 1000
            self._log_script(
                f"[{tag}] {source} 触发，脚本进程已强制终止并补发键位/鼠标释放"
                f"（{elapsed:.0f} ms）")
            self.statusBar().showMessage(
                "急停已触发" if is_panic else "已停止（与 F12 同一路径）")
        else:
            self._log_script(f"[{tag}] {source} 按下（当前没有脚本在运行）")
        self._set_auto_check(False)
        # 彻底断链：禁止脚本停止回调恢复转发，并在后台补发一轮零状态并关串口
        self._release_input_later(reason, close_after=True, delay_ms=350)
        self._update_script_buttons()
        QTimer.singleShot(200, self._update_script_buttons)

    def _on_start_hotkey(self) -> None:
        """F11：全局启动脚本（与 F12 急停配对；监听挂在宿主，脚本未运行也有效）。

        已在运行时再按一次 **忽略**：本架构没有「暂停/继续」通道（脚本是独立子进程，
        只能启动或强杀），所以不做暂停语义；要停下按 F12。其余情况只在日志里写原因，
        不弹窗——热键是给游戏前台用的，任何弹窗都会打断操作。
        """
        if self.script_runner.running:
            self._log_script("[启动] F11 按下（脚本已在运行）→ 忽略；停止请按 F12")
            self._set_auto_check(True)
            return
        if self.manual_forwarder.running:
            self._log_script(
                "[启动] F11 按下（手动键鼠转发中）→ 忽略；"
                "请先取消「键鼠转发」再启动挂机")
            self._set_auto_check(False)
            return
        if not self.script_path:
            self._log_script("[启动] F11 按下（尚未加载脚本）→ 忽略")
            self._set_auto_check(False)
            return
        if not self.risk_check.isChecked():
            self._log_script("[启动] F11 按下（未勾选「我已知悉风险」）→ 不启动")
            self._set_auto_check(False)
            return
        if self.isMinimized():
            self._log_script(
                "[启动] F11 按下（程序窗口已最小化，识别已暂停）→ 不启动；"
                "请先还原程序窗口")
            self._set_auto_check(False)
            return
        self._log_script("[启动] F11 触发 → 开始运行脚本")
        self._run_script()

    def _on_script_done(self, path: str, ok: bool, message: str) -> None:
        self._log_script(f"[脚本] 结束: {message}")
        # 脚本被强杀/异常退出时它可能来不及发 KU：延迟在后台补发一轮。
        # 停止按钮/F12 已经排好"复用句柄、末尾只关一次"的补发，这里不再排，
        # 否则会在关串口之后又把它重新打开（多等 1.2s 稳定）。
        if not getattr(self, "_stop_all_active", False):
            self._release_input_later("脚本已停止/异常退出", delay_ms=300)
        # 脚本自行退出/异常退出：勾选框自动回弹，避免「勾着但已经停了」
        self._set_auto_check(False)
        # 脚本已退出 → 把转发交回主程序（若 UM 仍连接）
        self._resume_main_forward()
        self._update_script_buttons()

    def _log_script(self, text: str) -> None:
        # 可能由脚本线程调用，统一通过信号切回 GUI 线程
        self.bridge.log.emit(f"{time.strftime('%H:%M:%S')} {text}")

    @staticmethod
    def _log_module_of(line: str) -> str:
        """把日志行按行内 [标签] 归到大类（供日志框筛选与分文件落盘）。"""
        tags = re.findall(r"\[([^\[\]]{1,16})\]", line)
        for t in tags:
            if t.startswith("拟人") or t in ("攻击鼠标", "鼠标轨迹"):
                return "拟人化"
        for t in tags:
            if any(k in t for k in ("跳抓", "爬梯", "抓绳", "跳跃")):
                return "跳抓"
        for t in tags:
            if t.startswith("全图") or t in ("巡图图层", "地图", "地图·插桩", "卷轴",
                                              "巡逻", "P8·围栏"):
                return "全图巡路"
        for t in tags:
            if t.startswith(("转发", "串口", "UGP1")) or t in ("输入", "按键", "释放", "监听"):
                return "转发输入"
        for t in tags:
            if t in ("LKVM", "LKVM发布", "分域", "小地图", "区域", "识别", "DEBUG",
                     "预览", "采集卡", "双层挂机", "多层挂机", "平台挂机", "挂机",
                     "安全区", "离区提醒"):
                return "识别画面"
        return "其他"

    def _on_log_filter_changed(self, index: int) -> None:
        """切换「日志模块」下拉：清屏并按当前缓冲重放该模块的行。"""
        name = str(self.log_filter_combo.currentText() or "")
        self._log_module_filter = "" if index <= 0 or name == "全部" else name
        try:
            self.log_view.clear()
        except Exception:
            pass
        for line in list(getattr(self, "_log_buffer", ())):
            if not self._log_module_filter or self._log_module_of(line) == self._log_module_filter:
                try:
                    self.log_view.appendPlainText(line)
                except Exception:
                    pass

    def _append_log(self, line: str) -> None:
        if not hasattr(self, "log_view"):
            return
        mod = self._log_module_of(line)
        try:
            self._log_buffer.append(line)
        except Exception:
            pass
        if not getattr(self, "_log_module_filter", "") or self._log_module_filter == mod:
            try:
                self.log_view.appendPlainText(line)
            except Exception:
                pass
        # 同步落盘，便于排查（界面看不到日志框时也能取到）
        path = getattr(self, "_log_file", "")
        if path:
            try:
                with open(path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except Exception:
                pass
        # 按模块单独落盘（logs/modules/*.log）
        mpath = getattr(self, "_log_files", {}).get(mod, "")
        if mpath:
            try:
                with open(mpath, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except Exception:
                pass

    def _clear_log(self) -> None:
        """只清空界面日志框的显示内容（含筛选缓冲），不触碰磁盘上的任何日志文件。"""
        try:
            self.log_view.clear()
        except Exception:
            pass
        try:
            self._log_buffer.clear()
        except Exception:
            pass

    # ------------------------------------------------------------------ #
    # 鼠标坐标显示
    # ------------------------------------------------------------------ #
    def _update_coords(self) -> None:
        x, y = cursor_pos()
        self.coord_abs.setText(f"绝对坐标   X {x:>5}   Y {y:>5}")
        if self.region is None:
            self.coord_rel.setText("区域内     X ----   Y ----   （未设置区域）")
            return
        rx, ry = self._outer_origin_screen()
        rw, rh = self.region[2], self.region[3]
        dx, dy = x - rx, y - ry
        inside = 0 <= dx < rw and 0 <= dy < rh
        self.coord_rel.setText(
            f"区域内     X {dx:>5}   Y {dy:>5}   {'✓ 在区域内' if inside else '× 区域外'}"
        )

    # ------------------------------------------------------------------ #
    # 拖放
    # ------------------------------------------------------------------ #
    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:  # noqa: N802
        for url in event.mimeData().urls():
            path = url.toLocalFile()
            if path.lower().endswith(".py"):
                self._set_script(path)
                return
        self.statusBar().showMessage("不支持的文件类型（只支持 .py 脚本）")

    # ------------------------------------------------------------------ #
    def _refresh_status(self) -> None:
        parts = [f"设备：{self._infer_device_label()}"]
        if self.monitor.running:
            parts.append(f"键鼠监听：正常（{self.monitor.start_key.upper()} 启动 / "
                         f"{self.monitor.panic_key.upper()} 急停）")
        else:
            parts.append(f"键鼠监听：不可用（{self.monitor.error or '未知'}）"
                         " → F11/F12 热键失效")
        self.statusBar().showMessage("  |  ".join(parts))

    def changeEvent(self, event) -> None:  # noqa: N802
        # 最小化/还原时更新脚本可见状态，并停止/恢复识别，避免对不可见画面空转
        if event.type() == QEvent.WindowStateChange and hasattr(self, "display"):
            minimized = bool(self.isMinimized())
            self._minimized = minimized
            if minimized:
                self.capture_timer.stop()
                self._publish_region_state("窗口已最小化")
            else:
                self._publish_region_state("窗口已还原")
                self._update_timer()
        super().changeEvent(event)

    def _save_all_state(self) -> None:
        """关闭窗口时统一落盘，避免“改过界面但没触发保存”的遗漏。"""
        try:
            self._save_key_config_now()
        except Exception as exc:  # noqa: BLE001 - 退出流程不能因此中断
            self._log_script(f"[保存] key_config.json 失败：{exc}")
        if not getattr(self, "_capture_restore_failed", False):
            try:
                self._save_capture_config()
            except Exception as exc:  # noqa: BLE001
                self._log_script(f"[保存] capture_config.json 失败：{exc}")
        try:
            self._save_zones()
        except Exception as exc:  # noqa: BLE001
            self._log_script(f"[保存] zones.json 失败：{exc}")
        try:
            self._save_overlay_state()
        except Exception as exc:  # noqa: BLE001
            self._log_script(f"[保存] overlay_state.json 失败：{exc}")

    def closeEvent(self, event) -> None:  # noqa: N802
        # 先按当前界面状态统一落盘，再停止抓取/脚本
        self._save_all_state()
        self._stop_forward("程序退出")
        self.forward_timer.stop()
        self._stop_lkvm_reader()
        self._stop_lkvm_publish()
        self.capture_timer.stop()
        self.coord_timer.stop()
        self._ugp1_mute_notify = True      # 关窗是主动停止，不发断线提醒
        self._ugp1_alert_pending = False
        self._ugp1_down_timer.stop()
        if self._zoom_dialog is not None:
            try:
                self._zoom_dialog.close()
            except Exception:
                pass
        publish_empty("程序已退出")
        publish_region(None, "程序已退出", minimized=False, sub=None, sub_ratio=None)
        try:
            self.ugp1.stop("程序退出")
        except Exception:
            pass
        try:
            # 关窗：无论脚本是否还在跑，勾选框都先回弹
            self._set_auto_check(False)
            if self.script_runner.running:
                # 退出时阻塞等一小会儿，确保子进程已被回收
                self.script_runner.stop(wait=2.0)
            self.core.release_all()
            self.core.close()
        except Exception:
            pass
        try:
            self.monitor.stop()
        except Exception:
            pass
        if self.capturer is not None:
            self.capturer.close()
        if self.camera_capturer is not None:
            self.camera_capturer.close()
        if self.window_capturer is not None:
            self.window_capturer.close()
        try:
            self.detect_worker.shutdown()
            self.detect_thread.quit()
            self.detect_thread.wait(2000)
        except Exception:
            pass
        try:
            self.vital_worker.shutdown()
            self.vital_thread.quit()
            self.vital_thread.wait(1000)
        except Exception:
            pass
        # 退出前把内存缓存强制落盘，避免最后 200ms 的降频窗口里的状态丢失
        try:
            _flush_results()
        except Exception:
            pass
        try:
            _flush_minimap()
        except Exception:
            pass
        super().closeEvent(event)
