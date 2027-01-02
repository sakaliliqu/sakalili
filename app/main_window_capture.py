# -*- coding: utf-8 -*-
"""畫面擷取、OBS/UGP1/視窗來源、預覽顯示與 ROI 區域 Mixin。"""

from __future__ import annotations

from .main_window_shared import *  # noqa: F401,F403


class MainWindowCaptureMixin:

    def _setup_detect_thread(self) -> None:
        self.detect_thread = QThread(self)
        self.detect_worker = DetectWorker()
        self.detect_worker.moveToThread(self.detect_thread)
        self.detect_thread.started.connect(self.detect_worker.run)
        self.detect_worker.detected.connect(self._on_detected)
        self.detect_worker.failed.connect(self._on_detect_failed)
        self.detect_worker.loaded.connect(self._on_model_loaded)
        self.detect_worker.busy.connect(self._on_busy)
        self.detect_worker.warned.connect(self._log_script)
        self.detect_worker.set_device(
            str(self.capture_config.get("infer_device") or "auto"))
        self.detect_thread.start()

    # ------------------------------------------------------------------ #
    # 区域
    # ------------------------------------------------------------------ #
    def _outer_origin_screen(self) -> tuple[int, int]:
        """外层区域左上角的屏幕坐标。

        窗口抓取时 region 是客户区局部坐标，要加上客户区原点才是屏幕坐标；
        屏幕抓取时 region 本身就是屏幕坐标。
        """
        if self.region is None:
            return (0, 0)
        if self.capture_source == "window" and self._window_client is not None:
            return (int(self._window_client[0] + self.region[0]),
                    int(self._window_client[1] + self.region[1]))
        return (int(self.region[0]), int(self.region[1]))

    def _zone_origin_screen(self) -> tuple[int, int]:
        """命名子区域（self.zones / _autoframe_box）的坐标系原点。

        camera/lkvm 模式下 self.frame 是整帧且 zones/autoframe 本身就是整帧像素坐标，
        原点恒为 (0, 0)，避免叠加裁剪识别区 (rx, ry) 造成双重偏移。
        """
        if self.capture_source in ("camera", "lkvm"):
            return (0, 0)
        return self._outer_origin_screen()

    def _ensure_screen_capturer(self) -> bool:
        """按需初始化 ScreenCapturer（屏幕恢复 / 切回屏幕 / 窗口失败回退共用）。"""
        if self.capturer is not None:
            return True
        try:
            self.capturer = ScreenCapturer()
            self._screen_capturer_err_logged = False
            return True
        except Exception as exc:
            if not getattr(self, "_screen_capturer_err_logged", False):
                self._screen_capturer_err_logged = True
                self._log_script(f"[抓屏] ScreenCapturer 初始化失败：{exc}")
            return False

    def _outer_screen_rect(self) -> tuple[int, int, int, int] | None:
        """外层区域的屏幕矩形（脚本 / 抓屏 / 子区域发布统一用这个）。"""
        if self.region is None:
            return None
        ox, oy = self._outer_origin_screen()
        return (ox, oy, int(self.region[2]), int(self.region[3]))

    def _publish_region_state(self, reason: str) -> None:
        """把外层区域 + 两块命名子区域写给脚本（单一口径）。"""
        image_size = (self.region[2], self.region[3]) if self.region else None
        zones = {k: v for k, v in self.zones.items() if v}
        ratios = {k: self._zone_ratio.get(k) for k in zones if self._zone_ratio.get(k)}
        cap = self._capture_info()
        publish_region(
            self._outer_screen_rect(), reason, minimized=self.isMinimized(),
            image_size=image_size, zones=zones, zones_ratio=ratios,
            capture=cap,
        )
        mode = cap.get("mode")
        if mode and mode != getattr(self, "_last_capture_mode", None):
            self._last_capture_mode = mode
            if mode == "split":
                self._log_script(
                    "[区域] 子区域包围盒超过屏幕 60%：capture_rect 标记为 split"
                    "（兼容字段；分域检测不受影响）")
            else:
                self._log_script(
                    "[区域] 子区域包围盒（兼容字段 capture_rect）："
                    f"{cap.get('rect')}（屏幕 {cap.get('screen')}）")
        self._log_zone_infer_mode()

    def _zone_basis_wh(self) -> tuple[int, int]:
        """子区域坐标的尺寸基准：采集卡/LKVM 是全帧，屏幕/窗口是外层识别区。"""
        if (self.capture_source in ("camera", "lkvm")
                and self.frame is not None):
            fh, fw = self.frame.shape[:2]
            if fw > 0 and fh > 0:
                return int(fw), int(fh)
        if not self.region or self.region[2] <= 0 or self.region[3] <= 0:
            return (0, 0)
        return int(self.region[2]), int(self.region[3])

    # ---------------------- 命名子区域：持久化 ------------------------- #
    def _zones_config_path(self):
        return os.path.join(app_dir(), "zones.json")

    def _persist_regions(self) -> None:
        """识别区域/小地图一改动就立即落盘，避免异常退出丢掉上次选择。

        窗口抓取的 region / 子区域是客户区局部坐标，窗口大小不变时同样适用，
        因此也写进 capture_config.json，下次启动原样恢复。
        """
        if self.capture_source in ("camera", "lkvm", "window"):
            self._save_capture_config()
        else:
            self._save_zones()

    def _apply_default_zones(self) -> None:
        """按当前外层区域重算子区域（me 贴左上角）。

        只在用户画好或改选外层区域时调用：已保存/手画的子区域一律覆盖重算，
        手动微调保留到下次改选外层；启动时不调用（启动也不自动选外层区域）。
        算完立即写盘，供下次框选前参考。
        """
        if not self.region:
            return
        _, _, ow, oh = self.region
        ox, oy = self._outer_origin_screen()
        for name, rect in default_zone_rects(self.region).items():
            self._apply_zone(name, rect, save=False, publish=False)
            x, y, w, h = self.zones[name]
            dw, dh = DEFAULT_ZONE_SIZE[name]
            where = "外层区域左上角起" if name == "me" else "外层区域中心"
            label = "小地图" if name == "me" else name
            text = (f"[区域] {label} 子区域按外层区域自动计算：{where} {dw}×{dh} → "
                    f"画面内 x={x}, y={y}, {w}×{h}；屏幕 x={ox + x}, y={oy + y}")
            if zone_default_compressed(name, (x, y, w, h)):
                text += f"（外层区域 {ow}×{oh} 比默认 {dw}×{dh} 小，已按中心压缩）"
            self._log_script(text)
        # 血条/蓝条区域若已画过：外层区域变尺寸后按原比例重算，保持相对位置
        self._rescale_zones()
        self._refresh_zone_label()
        self._publish_region_state("识别区域已更新")
        self._save_zones()

    def _set_capture_mode_silent(self, mode: str) -> None:
        """只同步「抓取源」下拉框显示，不触发 _on_capture_mode_changed。"""
        index = self.capture_mode_combo.findData(mode)
        if index >= 0 and self.capture_mode_combo.currentIndex() != index:
            self.capture_mode_combo.blockSignals(True)
            self.capture_mode_combo.setCurrentIndex(index)
            self.capture_mode_combo.blockSignals(False)

    def _restore_last_session(self) -> None:
        """启动时按上次关闭的抓取源恢复区域（缺失/损坏时按默认采集卡启动）。"""
        # 离屏自检不自动抓屏，避免自检真的拉起抓取与推理
        if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            return
        self._capture_restore_failed = False
        cfg = self.capture_config
        source = str(cfg.get("source") or "").strip().lower()
        if source not in ("screen", "window", "camera", "lkvm"):
            # 旧配置没有 source：保持原有默认（先试采集卡，失败回退屏幕）
            source = "camera"
        self.capture_source = source
        self._set_capture_mode_silent(source)
        self._restoring_session = True
        try:
            if source == "camera":
                # 打不开会在内部回退屏幕并记日志
                self._start_camera_capture()
                if self.capture_source == "camera":
                    self._apply_camera_restore(cfg)
                else:
                    self._capture_restore_failed = True
                    self._log_script(
                        "[抓取源] 上次的采集卡不可用，已回退屏幕；"
                        "上次的采集卡识别区域不再适用"
                        "（设备选择仍保留，下次启动会重试）")
                    self._restore_region_from_disk()
            elif source == "lkvm":
                name = str(cfg.get("lkvm_name") or "").strip()
                if name and hasattr(self, "lkvm_name_edit"):
                    self.lkvm_name_edit.setText(name)
                self._start_lkvm_capture()
                if self.capture_source == "lkvm":
                    # 首帧之前不知道帧尺寸：先挂起，等 _tick_lkvm 拿到画面后再夹取
                    self._pending_camera_restore = cfg
                else:
                    self._capture_restore_failed = True
                    self._log_script(
                        "[抓取源] 上次的 LKVM 共享内存不可用，已回退屏幕；"
                        "上次的 LKVM 识别区域不再适用"
                        "（设备选择仍保留，下次启动会重试）")
                    self._restore_region_from_disk()
            elif source == "window":
                title = str(cfg.get("title") or "").strip()
                hwnd = int(cfg.get("hwnd") or 0)
                if title or hwnd:
                    if self._apply_window(silent=True):
                        self._log_restored_selection()
                        return
                    self._capture_restore_failed = True
                    self._log_script(
                        "[抓取源] 上次的窗口不可用，本次回退屏幕区域抓取"
                        "（窗口选择仍保留在 capture_config.json）")
                    self.capture_source = "screen"
                    self._set_capture_mode_silent("screen")
                self._restore_region_from_disk()
            else:
                self._restore_region_from_disk()
            self._log_restored_selection()
        finally:
            self._restoring_session = False

    def _apply_camera_restore(self, cfg: dict) -> None:
        """把上次的采集卡/LKVM 识别区域与子区域夹到当前帧范围后恢复。"""
        fw, fh = self._camera_frame_size()
        if fw <= 0 or fh <= 0:
            return
        source = "LKVM" if self.capture_source == "lkvm" else "采集卡"
        rect = cfg.get("camera_rect")
        if isinstance(rect, (list, tuple)) and len(rect) >= 4:
            try:
                rx, ry, rw, rh = (int(v) for v in rect[:4])
            except (TypeError, ValueError):
                rx = ry = rw = rh = None
            if None not in (rx, ry, rw, rh):
                self._apply_camera_region(rx, ry, rw, rh, sync_spins=True)
                if tuple(int(v) for v in self.region) != (rx, ry, rw, rh):
                    self._log_script(
                        f"[区域] 上次的{source}识别区域 {rx},{ry} {rw}×{rh} "
                        f"超出当前帧 {fw}×{fh}，已夹取为 "
                        f"{self.region[0]},{self.region[1]} "
                        f"{self.region[2]}×{self.region[3]}")
        zones = cfg.get("camera_zones") or {}
        restored_names = set()
        for name, vals in zones.items():
            if (name not in self.zones or not isinstance(vals, (list, tuple))
                    or len(vals) < 4):
                continue
            try:
                zx, zy, zw, zh = (int(v) for v in vals[:4])
            except (TypeError, ValueError):
                continue
            self._apply_zone(name, (zx, zy, zw, zh), save=False, publish=False)
            restored_names.add(name)
            applied = tuple(int(v) for v in self.zones[name])
            if applied != (zx, zy, zw, zh):
                label = ZONE_LABELS.get(name, name)
                self._log_script(
                    f"[区域] 上次的{label}区域 {zx},{zy} {zw}×{zh} "
                    f"超出当前识别区域，已夹取为 "
                    f"{applied[0]},{applied[1]} {applied[2]}×{applied[3]}")
        # 恢复相机/LKVM 这一套区域时，上一模式残留但相机套里没有的命名区域
        # 一律清掉，避免把屏幕坐标带进相机坐标，也避免误保存到 camera_zones。
        for name in list(self.zones.keys()):
            if name in restored_names:
                continue
            if self.zones.get(name) is not None:
                self.zones[name] = None
                self._zone_ratio[name] = None
                self.display.clear_zone(name)
                if name in ("hp_bar", "mp_bar"):
                    self._on_vital_zone_changed(name)
        self._zones_owner = "camera"
        self.display.set_sub_region_enabled(True)
        self._refresh_zone_label()
        self._publish_region_state("已恢复上次区域")
        # 夹取后的结果立即回写，避免上次记录一直保持在越界状态
        self._save_capture_config()

    def _restore_region_from_disk(self) -> None:
        """读取 zones.json 恢复外层区域与 me 子区域（屏幕绝对坐标）。"""
        try:
            with open(self._zones_config_path(), "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        try:
            x, y, w, h = (int(v) for v in data.get("outer"))
        except (TypeError, ValueError):
            return
        if w <= 0 or h <= 0:
            return
        req = (x, y, w, h)
        # 显示器拔插 / 分辨率变化后，把矩形夹回虚拟桌面内
        vx, vy, vw, vh = virtual_screen_rect()
        x = max(vx, min(x, vx + max(0, vw - 1)))
        y = max(vy, min(y, vy + max(0, vh - 1)))
        w = max(1, min(w, vx + vw - x)) if vw > 0 else w
        h = max(1, min(h, vy + vh - y)) if vh > 0 else h
        if (x, y, w, h) != req:
            self._log_script(
                f"[区域] 上次的识别区域 {req[0]},{req[1]} {req[2]}×{req[3]} "
                f"超出当前桌面 {vw}×{vh}，已夹取为 {x},{y} {w}×{h}")
        self.region = (x, y, w, h)
        self.region_label.setText(
            f"区域：x={x}, y={y}, 宽={w}, 高={h}（物理像素，已恢复上次）")
        zones_raw = data.get("zones") or {}
        for name in list(self.zones.keys()):
            try:
                sx, sy, zw, zh = (int(v) for v in zones_raw.get(name))
            except (TypeError, ValueError):
                continue
            self._apply_zone(name, (sx - x, sy - y, zw, zh),
                             save=False, publish=False)
            ax, ay, aw, ah = self.zones[name]
            if (x + ax, y + ay, aw, ah) != (sx, sy, zw, zh):
                label = ZONE_LABELS.get(name, name)
                if aw < 8 or ah < 8:
                    # 审计 E1（2026-12-19）：硬夹把子区域压成 <8px 细条时（实测
                    # 血条 115×32 被夹成 115×2），已无识别意义；丢弃并提示重新框选，
                    # 而不是保留一条废区域继续跑 OCR。
                    self.zones[name] = None
                    self._zone_ratio[name] = None
                    self.display.clear_zone(name)
                    if name in ("hp_bar", "mp_bar"):
                        self._on_vital_zone_changed(name)
                    self._log_script(
                        f"[区域] 上次的{label}区域 {sx},{sy} {zw}×{zh} "
                        f"越界后只剩 {aw}×{ah}（<8px 无识别意义），"
                        f"已丢弃，请重新框选")
                    continue
                self._log_script(
                    f"[区域] 上次的{label}区域 {sx},{sy} {zw}×{zh} "
                    f"超出当前识别区域，已夹取为 "
                    f"{x + ax},{y + ay} {aw}×{ah}")
        self._zones_owner = "screen"
        self.display.set_sub_region_enabled(True)
        self._refresh_zone_label()
        self._publish_region_state("已恢复上次区域")
        self._log_script(
            f"[区域] 已恢复上次的识别区域：x={x}, y={y}, {w}×{h}（物理像素）")
        self._ensure_screen_capturer()
        # 等主窗口显示后再抓第一帧，避免把自身界面截进去
        QTimer.singleShot(500, self._update_timer)

    # ---------------------- 命名子区域：读取 / 换算 --------------------- #
    def _zone_screen_rects(self) -> dict:
        if not self.region:
            return {}
        ox, oy = self._zone_origin_screen()
        return {name: (ox + rect[0], oy + rect[1], rect[2], rect[3])
                for name, rect in self.zones.items() if rect}

    def _capture_info(self) -> dict:
        """总抓屏区域 = 各子区域包围盒；超过屏幕 60% 退化为分别抓取。

        窗口抓取时额外带 "window" 块（句柄 / 标题 / 客户区 / 后端），
        mode 仍保留 union/split 兼容旧脚本。
        """
        scr = QApplication.primaryScreen()
        sw, sh = (scr.size().width(), scr.size().height()) if scr else (1920, 1080)
        rects = list(self._zone_screen_rects().values())
        info = {"mode": "union", "rect": None, "screen": (sw, sh), "window": None}
        if rects:
            u = union_rect(*rects)
            info["mode"] = "union" if u[2] * u[3] <= 0.60 * sw * sh else "split"
            info["rect"] = u
        if self.capture_source == "window" and self.window_capturer is not None:
            win = self.window_capturer.info()
            info["window"] = {
                "hwnd": int(win.get("hwnd") or 0),
                "title": str(win.get("title") or ""),
                "client": [int(v) for v in (win.get("client") or [0, 0, 0, 0])],
                "backend": str(win.get("backend") or ""),
            }
        return info

    def _outer_classes(self) -> tuple[str, ...]:
        """整块外层区域要跑的类别：monster 前缀 + jz 前缀 + realme 类别名 + P9 掉落物前缀。

        `monster*` / `jz*` / `drop*` 等由推理线程按模型类名展开，模型里缺失的类别
        会自动静默跳过，不影响其他类别。
        """
        prefix = str(self.monster_prefix or "monster").strip().rstrip("*")
        jz = str(self.jz_prefix or "jz").strip().rstrip("*")
        # realme 用前缀写法：模型把主角色拆成 realme_l/r/m（朝向）后依然能命中，
        # 旧模型只有 realme 时行为不变。
        realme = str(self.realme_class or "realme").strip().rstrip("*")
        out: list[str] = []
        for item in (f"{prefix}*", f"{jz}*", f"{realme}*", "drop*", "item*", "meso*"):
            if item and item not in out:
                out.append(item)
        return tuple(out)

    def _apply_imported_regions(self, raw: dict) -> bool:
        """导入文件里的「识别框 + 小地图子区域」。

        只有配置里的抓取源与当前抓取源一致时才应用（屏幕绝对坐标 / 窗口客户区
        局部坐标 / 采集卡画面像素三套语义不能混用）；不一致或没有数据就跳过，
        由调用方继续导入绳子 / 瞬移点 / 安全区。返回是否真的改了识别框。
        """
        if self._regions_locked():
            self._log_script(
                "[双层挂机] 挂机/转发中：识别框与小地图区域已锁定，"
                "本次只导入绳子/瞬移点/下跳点/安全区")
            return False
        region = raw.get("region")
        if not isinstance(region, (list, tuple)) or len(region) < 4:
            return False
        vals = [self._dual_num(v) for v in region[:4]]
        if None in vals:
            return False
        src = str(raw.get("capture_source") or "").strip().lower()
        cur = str(self.capture_source or "screen").lower()
        if src and src != cur:
            self._log_script(
                f"[双层挂机] 配置的抓取源={src}，当前={cur}，"
                "识别框/小地图区域已跳过（绳子/瞬移点/安全区照常导入）")
            return False
        x, y, w, h = (int(round(v)) for v in vals)
        if w <= 2 or h <= 2:
            return False
        if cur == "screen":
            sx, sy, sw, sh = virtual_screen_rect()
            x = max(sx, min(x, sx + sw - 2))
            y = max(sy, min(y, sy + sh - 2))
            w = max(2, min(w, sx + sw - x))
            h = max(2, min(h, sy + sh - y))
            self.region = (x, y, w, h)
            self.display.set_recognition_region(None)
            self.region_label.setText(
                f"区域：x={x}, y={y}, 宽={w}, 高={h}（物理像素）")
            publish_empty("识别区域已更新")
            self._set_capture_mode_silent("screen")
            self._save_capture_config()
        elif cur == "window":
            if self._window_client is None or self.window_capturer is None:
                self._log_script("[双层挂机] 窗口抓取未就绪，识别框已跳过")
                return False
            bx, by, bw, bh = (int(v) for v in self._window_client)
            x = max(0, min(x, max(0, bw - 1)))
            y = max(0, min(y, max(0, bh - 1)))
            w = max(1, min(w, bw - x))
            h = max(1, min(h, bh - y))
            self.region = (x, y, w, h)
            self._window_region_full = (x == 0 and y == 0 and w == bw and h == bh)
            self.region_label.setText(
                f"区域：x={x}, y={y}（窗口客户区局部坐标），宽={w}, 高={h}；"
                f"客户区 {bw}×{bh} @({bx},{by})")
            publish_empty("识别区域已更新")
        elif cur in ("camera", "lkvm"):
            fw, fh = self._camera_frame_size()
            if fw <= 0 or fh <= 0:
                self._log_script("[双层挂机] 采集画面尚未就绪，识别框已跳过")
                return False
            self._apply_camera_region(x, y, w, h, sync_spins=True)
            self._save_capture_config()
        else:
            return False

        # 子区域按新外层区域夹取；不调用 _apply_default_zones（会覆盖导入的 me）
        zones = raw.get("zones")
        if isinstance(zones, dict):
            for name, rect in zones.items():
                if not isinstance(rect, (list, tuple)) or len(rect) < 4:
                    continue
                zvals = [self._dual_num(v) for v in rect[:4]]
                if None in zvals:
                    continue
                if int(round(zvals[2])) <= 2 or int(round(zvals[3])) <= 2:
                    continue
                self._apply_zone(
                    str(name),
                    (int(round(zvals[0])), int(round(zvals[1])),
                     int(round(zvals[2])), int(round(zvals[3]))),
                    save=False, publish=False)
        self.display.set_sub_region_enabled(True)
        self._persist_regions()
        self._publish_region_state("导入配置")
        return True

    def _on_display_rope_changed(self, rope) -> None:
        """display 组件画完一根绳子后的回调：按 display 里已有的全部绳子保存。"""
        ropes = self.display.rope_lines() if hasattr(self, "display") else []
        zone = self.zones.get("me")
        if not ropes:
            self.key_config["rope_lines"] = []
            self.key_config["rope_line"] = None
        elif zone is None:
            self._log_script("[双层挂机] 先画好小地图区域，再画绳子")
            return
        else:
            zw, zh = int(zone[2]), int(zone[3])
            out = []
            for (x1, y1), (x2, y2) in ropes:
                out.append({
                    "p1": [float(x1), float(y1)],
                    "p2": [float(x2), float(y2)],
                    "zone_w": zw, "zone_h": zh,
                })
            self.key_config["rope_lines"] = out
            self.key_config["rope_line"] = dict(out[0])   # 兼容旧版
        self._save_key_config_now()
        self._publish_minimap()
        self._refresh_dual_info_label()
        self._log_script(f"[双层挂机] 绳子已更新：共 {len(ropes)} 根")

    def _on_display_safe_zones_changed(self, zones) -> None:
        """display 组件画好安全区后的回调。"""
        if not zones:
            self.key_config["safe_zones"] = None
        else:
            zone = self.zones.get("me")
            if zone is None:
                self._log_script("[双层挂机] 先画好小地图区域，再画安全区")
                return
            zw, zh = int(zone[2]), int(zone[3])
            self.key_config["safe_zones"] = [
                {"x": float(z[0]), "y": float(z[1]),
                 "w": float(z[2]), "h": float(z[3]),
                 "zone_w": zw, "zone_h": zh}
                for z in zones
            ]
        self._save_key_config_now()
        self._publish_minimap()
        self._refresh_dual_info_label()
        self._log_script(f"[双层挂机] 安全区已设置：{zones}")

    def _sync_combat_fence_overlay(self, detect_zone=None) -> None:
        zone = tuple(int(v) for v in detect_zone) if detect_zone else self._active_minimap_image_rect()
        raw = self.key_config.get("combat_fence")
        if not hasattr(self, "display"):
            return
        if not zone or not isinstance(raw, dict):
            self.display.set_combat_fence(None, bounds=zone)
            return
        try:
            lx, ly, zw, zh = zone
            old_w, old_h = int(raw.get("zone_w") or 0), int(raw.get("zone_h") or 0)
            sx = float(zw) / old_w if old_w > 0 else 1.0
            sy = float(zh) / old_h if old_h > 0 else 1.0
            rect = (lx + float(raw.get("x", 0.0)) * sx,
                    ly + float(raw.get("y", 0.0)) * sy,
                    float(raw.get("w", 0.0)) * sx,
                    float(raw.get("h", 0.0)) * sy)
            self.display.set_combat_fence(rect, bounds=zone)
        except (TypeError, ValueError):
            self.display.set_combat_fence(None, bounds=zone)

    def _sync_combat_fence_world_overlay(self, world_meta, auto, scroll_off,
                                         world_rect) -> None:
        """世界锚点反向投影到当前小地图视口，卷轴时预览随之移动。"""
        if not auto or not isinstance(world_rect, dict) or world_meta is None:
            return
        try:
            import sys as _sys
            _ex_dir = resource("examples")
            if _ex_dir and _ex_dir not in _sys.path:
                _sys.path.insert(0, _ex_dir)
            import fullmap_scroll as _fs
            meta = _fs.MinimapMeta.from_dict(world_meta)
            if meta is None:
                return
            vw, vh = max(1, int(auto[2])), max(1, int(auto[3]))
            cw, ch = meta.canvas_size
            k = self._panel_to_canvas_scale(meta)
            if k <= 0.0:
                k = 0.5 * (float(cw) / vw + float(ch) / vh)
            off = (float(scroll_off[0]) * k if scroll_off else 0.0,
                   float(scroll_off[1]) * k if scroll_off else 0.0)
            points = []
            for wx, wy in ((float(world_rect["x"]), float(world_rect["y"])),
                           (float(world_rect["x"]) + float(world_rect["w"]),
                            float(world_rect["y"]) + float(world_rect["h"]))):
                lx, ly = _fs.world_to_local(meta, wx, wy, (cw, ch), off)
                points.append((float(auto[0]) + lx / k,
                               float(auto[1]) + ly / k))
            rect = (points[0][0], points[0][1],
                    points[1][0] - points[0][0],
                    points[1][1] - points[0][1])
            self.display.set_combat_fence(rect, bounds=auto)
        except (ImportError, KeyError, TypeError, ValueError, IndexError):
            return

    def _collect_key_config(self) -> dict:
        slots = []
        for index, (enable, key_edit, hold, interval) in enumerate(
                zip(self.timed_enabled, self.timed_key_edit, self.timed_hold,
                    self.timed_interval)):
            base = self.key_config["timed_keys"][index]
            slots.append({
                "enabled": bool(enable.isChecked()),
                "key": (key_edit.text().strip().lower() or str(base["key"])),
                "hold": float(hold.value()),
                "interval": float(interval.value()),
            })
        return {
            "attack_key": (self.attack_key_edit.text().strip().lower() or "z"),
            "realme_id": (self.realme_name_edit.text().strip()
                          or str(self.key_config.get("realme_id") or "Sakalili")),
            "realme_facing_l": str(self.realme_facing_combos["l"].currentData()),
            "realme_facing_m": str(self.realme_facing_combos["m"].currentData()),
            "realme_facing_r": str(self.realme_facing_combos["r"].currentData()),
            "realme_hat_enabled": bool(self.realme_hat_check.isChecked()),
            "realme_hat_hsv": list(self._hat_hsv),
            "realme_star_enabled": bool(self.realme_star_check.isChecked()),
            "group_attack_enabled": (bool(self.group_attack_check.isChecked())
                                     if hasattr(self, "group_attack_check")
                                     else bool(self.key_config.get("group_attack_enabled", False))),
            "group_attack_key": (
                self.group_attack_key_edit.text().strip().lower() or "x"),
            "group_attack_range": (int(self.group_range_spin.value())
                                   if hasattr(self, "group_range_spin")
                                   else int(self.key_config.get("group_attack_range", 250))),
            "group_attack_direction": (
                str(self.group_attack_dir_combo.currentData() or "both")
                if hasattr(self, "group_attack_dir_combo")
                else str(self.key_config.get("group_attack_direction") or "both")),
            "group_enemy_enabled": (bool(self.group_enemy_check.isChecked())
                                    if hasattr(self, "group_enemy_check")
                                    else bool(self.key_config.get("group_enemy_enabled", False))),
            "jump_key": (self.jump_key_edit.text().strip().lower() or "c"),
            "teleport_key": (self.teleport_key_edit.text().strip().lower() or "g"),
            "loot_enabled": (
                bool(self.loot_enabled_check.isChecked())
                if hasattr(self, "loot_enabled_check")
                else bool(self.key_config.get("loot_enabled", False))),
            "loot_key": (
                (self.loot_key_edit.text().strip().lower() or "z")
                if hasattr(self, "loot_key_edit")
                else str(self.key_config.get("loot_key") or "z")),
            "potion_enabled": (
                bool(self.potion_enabled_check.isChecked())
                if hasattr(self, "potion_enabled_check")
                else bool(self.key_config.get("potion_enabled", False))),
            "heal_key": (self.heal_key_edit.text().strip().lower() or "1")
                        if hasattr(self, "heal_key_edit")
                        else str(self.key_config.get("heal_key") or "1"),
            "mana_key": (self.mana_key_edit.text().strip().lower() or "2")
                        if hasattr(self, "mana_key_edit")
                        else str(self.key_config.get("mana_key") or "2"),
            "hp_potion_pct": (
                int(self.hp_potion_spin.value())
                if hasattr(self, "hp_potion_spin")
                else int(self.key_config.get("hp_potion_pct", 0))),
            "mp_potion_pct": (
                int(self.mp_potion_spin.value())
                if hasattr(self, "mp_potion_spin")
                else int(self.key_config.get("mp_potion_pct", 0))),
            "input_backend": str(self.backend_combo.currentData() or "serial"),
            "serial_port": self._serial_port_value(),
            "manual_forward_window_hwnd": int(
                getattr(self, "forward_hwnd", 0) or 0),
            "manual_forward_window_title": str(
                getattr(self, "forward_title", "") or ""),
            "bridge_host": (self.ugp1_host_edit.text().strip()
                            if hasattr(self, "ugp1_host_edit")
                            else str(self.key_config.get("bridge_host")
                                     or BRIDGE_DEFAULT_HOST)),
            "bridge_port": (int(self.ugp1_port_spin.value())
                            if hasattr(self, "ugp1_port_spin")
                            else int(self.key_config.get("bridge_port")
                                     or BRIDGE_DEFAULT_PORT)),
            "bridge_auto_connect": (
                bool(self.ugp1_auto_connect_check.isChecked())
                if hasattr(self, "ugp1_auto_connect_check")
                else bool(self.key_config.get("bridge_auto_connect", False))),
            "lie_detect_enabled": (
                bool(self.lie_detect_enabled_check.isChecked())
                if hasattr(self, "lie_detect_enabled_check")
                else bool(self.key_config.get("lie_detect_enabled", True))),
            "lie_detect_loose": (
                bool(self.lie_detect_loose_check.isChecked())
                if hasattr(self, "lie_detect_loose_check")
                else bool(self.key_config.get("lie_detect_loose", False))),
            "lie_detect_interval_ms": (
                int(self.lie_detect_freq_combo.currentData() or 500)
                if hasattr(self, "lie_detect_freq_combo")
                else int(self.key_config.get("lie_detect_interval_ms", 500) or 500)),
            "lie_detect_action": (
                str(self.lie_detect_action_combo.currentData() or "stop")
                if hasattr(self, "lie_detect_action_combo")
                else str(self.key_config.get("lie_detect_action", "stop") or "stop")),
            "lie_detect_wechat": (
                bool(self.lie_detect_wechat_check.isChecked())
                if hasattr(self, "lie_detect_wechat_check")
                else bool(self.key_config.get("lie_detect_wechat", True))),
            "lie_detect_beep": (
                bool(self.lie_detect_beep_check.isChecked())
                if hasattr(self, "lie_detect_beep_check")
                else bool(self.key_config.get("lie_detect_beep", True))),
            # 旧 UGP1 命名管道已由脚本桥接替代，密钥原样保留、不随保存清空
            "ugp1_token_hex": str(self.key_config.get("ugp1_token_hex") or ""),
            "ugp1_mouse_gain": (float(self.ugp1_gain_spin.value())
                                if hasattr(self, "ugp1_gain_spin")
                                else float(self.key_config.get("ugp1_mouse_gain", 1.0))),
            "ugp1_mouse_output_enabled": (
                bool(self.ugp1_mouse_output_check.isChecked())
                if hasattr(self, "ugp1_mouse_output_check")
                else bool(self.key_config.get("ugp1_mouse_output_enabled", False))),
            # 无界面控件：沿用已加载/外部编辑的值，避免界面保存时被默认值覆盖
            "ugp1_prewarm_click": list(self.key_config.get("ugp1_prewarm_click")
                                       or [740, 100]),
            "grind_mode": str(self.mode_combo.currentData() or "platform_patrol"),
            "detect_fps": int(self.key_config.get("detect_fps", 12) or 12),
            "tolerance_px": int(self.tolerance_spin.value()),
            "patrol_range_w_px": int(self.patrol_range_w_spin.value()),
            "patrol_range_h_px": int(self.patrol_range_h_spin.value()),
            "patrol_teleport_enabled": bool(
                self.patrol_teleport_enable_check.isChecked()),
            "patrol_teleport_dist_px": int(self.patrol_teleport_dist_spin.value()),
            "patrol_teleport_order": str(
                self.patrol_teleport_order_combo.currentData()
                or "dir_then_key"),
            "platform_center": dict(self.platform_center or {}),
            # 三个输入框已从界面移除：沿用当前配置值（文件中已有值继续生效）
            "realme_class": (str(self.realme_class).strip() or "realme"),
            "monster_prefix": (str(self.monster_prefix).strip().rstrip("*").strip()
                               or "monster"),
            "jz_prefix": (str(self.jz_prefix).strip().rstrip("*").strip() or "jz"),
            "attack_range": {side: int(box.value())
                             for side, box in self.range_spins.items()},
            "timed_keys": slots,
            # 双层挂机配置：_collect_key_config 不含这两个字段，
            # 如果界面控件改动（mode、按键等）触发保存，会覆盖掉绳子/安全区。
            # 这里从 self.key_config 里回填，确保任何保存都不丢。
            "rope_line": dict(self.key_config.get("rope_line") or {}),
            "rope_lines": list(self.key_config.get("rope_lines") or []),
            # 全图巡路：主界面搜索框选定的地图 id，透传保证任何保存都不丢
            "fullmap_map_id": str(self.key_config.get("fullmap_map_id") or ""),
            "fullmap_map_json": str(self.key_config.get("fullmap_map_json") or ""),
            "fullmap_data_dir": (
                self.fullmap_data_dir_edit.text().strip()
                if hasattr(self, "fullmap_data_dir_edit")
                else str(self.key_config.get("fullmap_data_dir") or r"E:\w11\XUEXI\mxdjson\data")),
            "fullmap_combat_enabled": (
                bool(self.fullmap_combat_check.isChecked())
                if hasattr(self, "fullmap_combat_check")
                else bool(self.key_config.get("fullmap_combat_enabled", True))),
            "fullmap_prefer_most_mobs": (
                bool(self.fullmap_prefer_most_mobs_check.isChecked())
                if hasattr(self, "fullmap_prefer_most_mobs_check")
                else bool(self.key_config.get("fullmap_prefer_most_mobs", False))),
            "fullmap_platform_whitelist": self._platform_whitelist_map(),
            "fullmap_ladder_whitelist": self._ladder_whitelist_map(),
            "fullmap_platform_blacklist": self._blacklist_map(),
            "vital_mode": (str(self.vital_mode_combo.currentData() or "color")
                           if hasattr(self, "vital_mode_combo")
                           else str(self.key_config.get("vital_mode") or "color")),
            "fullmap_enable_jump_grab": (
                bool(self.fullmap_jump_grab_check.isChecked())
                if hasattr(self, "fullmap_jump_grab_check")
                else bool(self.key_config.get("fullmap_enable_jump_grab", True))),
            "fullmap_enable_rope_jump": (
                bool(self.fullmap_rope_jump_check.isChecked())
                if hasattr(self, "fullmap_rope_jump_check")
                else bool(self.key_config.get("fullmap_enable_rope_jump", True))),
            "fullmap_enable_long_drop": (
                bool(self.fullmap_long_drop_check.isChecked())
                if hasattr(self, "fullmap_long_drop_check")
                else bool(self.key_config.get("fullmap_enable_long_drop", True))),
            "fullmap_scroll_capture": (
                bool(self.fullmap_scroll_capture_check.isChecked())
                if hasattr(self, "fullmap_scroll_capture_check")
                else bool(self.key_config.get("fullmap_scroll_capture", False))),
            "attack_stall_warn_s": (
                float(self.attack_stall_spin.value())
                if hasattr(self, "attack_stall_spin")
                else float(self.key_config.get("attack_stall_warn_s", 60.0))),
            "away_alert_enabled": (
                bool(self.away_alert_check.isChecked())
                if hasattr(self, "away_alert_check")
                else bool(self.key_config.get("away_alert_enabled", True))),
            "away_alert_after_s": (
                float(self.away_alert_spin.value())
                if hasattr(self, "away_alert_spin")
                else float(self.key_config.get("away_alert_after_s", 300.0))),
            "jz_alert_enabled": (
                bool(self.jz_alert_check.isChecked())
                if hasattr(self, "jz_alert_check")
                else bool(self.key_config.get("jz_alert_enabled", True))),
            "jc_rec_enabled": (
                bool(self.jc_rec_enabled_check.isChecked())
                if hasattr(self, "jc_rec_enabled_check")
                else bool(self.key_config.get("jc_rec_enabled", True))),
            "jc_rec_dir": (
                self.jc_rec_dir_edit.text().strip()
                if hasattr(self, "jc_rec_dir_edit")
                else str(self.key_config.get("jc_rec_dir") or r"E:\w11\自动\测谎截图")),
            "hud_mask_enabled": (
                bool(self.hud_mask_check.isChecked())
                if hasattr(self, "hud_mask_check")
                else bool(self.key_config.get("hud_mask_enabled", True))),
            "hud_mask_bottom_px": (
                int(self.hud_bottom_spin.value())
                if hasattr(self, "hud_bottom_spin")
                else int(self.key_config.get("hud_mask_bottom_px", 0) or 0)),
            "realme_zoom_enabled": (
                bool(self.realme_zoom_check.isChecked())
                if hasattr(self, "realme_zoom_check")
                else bool(self.key_config.get("realme_zoom_enabled", True))),
            "realme_still_stop_s": (
                float(self.still_stop_spin.value())
                if hasattr(self, "still_stop_spin")
                else float(self.key_config.get("realme_still_stop_s", 120.0))),
            "attack_mouse_enabled": (
                bool(self.attack_mouse_check.isChecked())
                if hasattr(self, "attack_mouse_check")
                else bool(self.key_config.get("attack_mouse_enabled", True))),
            "normal_enable": (
                not bool(self.only_jc_mode_check.isChecked())
                if hasattr(self, "only_jc_mode_check")
                else bool(self.key_config.get("normal_enable", True))),
            "jc_alert_enabled": (
                bool(self.jc_alert_check.isChecked())
                if hasattr(self, "jc_alert_check")
                else bool(self.key_config.get("jc_alert_enabled", True))),
            "jc_result_esc_enabled": (
                bool(self.jc_esc_check.isChecked())
                if hasattr(self, "jc_esc_check")
                else bool(self.key_config.get("jc_result_esc_enabled", True))),
            "teleport_points": list(self.key_config.get("teleport_points") or []),
            "drop_points": list(self.key_config.get("drop_points") or []),
            "safe_zones": list(self.key_config.get("safe_zones") or []),
            "combat_fence": dict(self.key_config.get("combat_fence") or {}) or None,
            **{name: self.key_config.get(name, DEFAULT_KEY_CONFIG[name])
               for name in HUMAN_CFG_FIELDS},
            "human_enabled": (
                bool(self.human_enabled_check.isChecked())
                if hasattr(self, "human_enabled_check")
                else bool(self.key_config.get("human_enabled", True))),
            "human_rhythm_enabled": (
                bool(self.human_rhythm_check.isChecked())
                if hasattr(self, "human_rhythm_check")
                else bool(self.key_config.get("human_rhythm_enabled", True))),
            "human_exgauss_enabled": (
                bool(self.human_exgauss_check.isChecked())
                if hasattr(self, "human_exgauss_check")
                else bool(self.key_config.get("human_exgauss_enabled", True))),
            "human_hick_enabled": (
                bool(self.human_hick_check.isChecked())
                if hasattr(self, "human_hick_check")
                else bool(self.key_config.get("human_hick_enabled", True))),
            "human_burst_enabled": (
                bool(self.human_burst_check.isChecked())
                if hasattr(self, "human_burst_check")
                else bool(self.key_config.get("human_burst_enabled", False))),
            "bridge_esc_enabled": (
                bool(self.jc_esc_check.isChecked())
                if hasattr(self, "jc_esc_check")
                else bool(self.key_config.get("bridge_esc_enabled", True))),
            "ui_verbose_log": self._is_verbose_log_enabled(),
            **{name: self.key_config.get(name, DEFAULT_KEY_CONFIG[name])
               for name in FULLMAP_DWELL_CFG_FIELDS},
            "fullmap_dwell_point_mode": (
                str(self.fullmap_dwell_mode_combo.currentData() or "arrival_bias")
                if hasattr(self, "fullmap_dwell_mode_combo")
                else str(self.key_config.get("fullmap_dwell_point_mode", "arrival_bias"))),
            "fullmap_roam_prob": (
                float(self.fullmap_roam_prob_spin.value()) / 100.0
                if hasattr(self, "fullmap_roam_prob_spin")
                else float(self.key_config.get("fullmap_roam_prob", 0.75))),
        }

    def _on_export_key_attack_config(self) -> None:
        """把「按键」标签页当前配置导出为 JSON 文件（不含其它标签页参数）。"""
        path, _ = QFileDialog.getSaveFileName(
            self, "导出按键与攻击配置",
            os.path.join(app_dir(), "key_attack_config.json"),
            "JSON 配置 (*.json)")
        if not path:
            return
        if not path.lower().endswith(".json"):
            path += ".json"
        current = self._collect_key_config()
        payload = {name: current.get(name) for name in self.KEY_ATTACK_CFG_FIELDS}
        # 血条/蓝条区域按当前画面比例一并导出，换机/改分辨率导入时按比例还原
        vital_zones = self._vital_zone_ratios()
        payload["hp_bar_zone_ratio"] = vital_zones.get("hp_bar")
        payload["mp_bar_zone_ratio"] = vital_zones.get("mp_bar")
        try:
            self._atomic_write_json(path, payload, indent=2)
        except (OSError, TypeError, ValueError) as exc:
            self._log_script(f"[按键] 导出失败：{exc}")
            QMessageBox.warning(self, "导出失败", str(exc))
            return
        rng = payload.get("attack_range") or {}
        slots = payload.get("timed_keys") or []
        self._log_script(
            f"[按键] 已导出按键标签页配置 → {path}（攻击键="
            f"{str(payload.get('attack_key') or '').upper()}，"
            f"模式={payload.get('grind_mode')}，"
            f"攻击范围 上{rng.get('up', 0)}/下{rng.get('down', 0)}/"
            f"前方{rng.get('forward', 0)}px，"
            f"定时槽位 {len(slots)} 个，"
            f"吃药 血<{payload.get('hp_potion_pct', 0)}%/{str(payload.get('heal_key') or '').upper()}"
            f" 蓝<{payload.get('mp_potion_pct', 0)}%/{str(payload.get('mana_key') or '').upper()})")

    def _on_import_key_attack_config(self) -> None:
        """从 JSON 文件导入「按键」标签页配置：只合并按键页字段 → 落盘 → 回填界面。"""
        path, _ = QFileDialog.getOpenFileName(
            self, "导入按键与攻击配置", app_dir(), "JSON 配置 (*.json)")
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError) as exc:
            self._log_script(f"[按键] 导入失败：{exc}")
            QMessageBox.warning(self, "导入失败", f"无法读取 JSON：{exc}")
            return
        if not isinstance(raw, dict):
            self._log_script("[按键] 导入失败：JSON 顶层不是对象")
            QMessageBox.warning(self, "导入失败", "JSON 顶层必须是对象")
            return
        incoming = {name: raw[name] for name in self.KEY_ATTACK_CFG_FIELDS
                    if name in raw}
        zone_in = {name: raw[name + "_zone_ratio"]
                   for name in ("hp_bar", "mp_bar")
                   if (name + "_zone_ratio") in raw}
        if not incoming:
            self._log_script("[按键] 导入失败：文件里没有按键标签页配置字段")
            QMessageBox.warning(
                self, "导入失败",
                "文件里没有按键标签页的配置字段（攻击键、挂机模式等）")
            return
        # 放大窗口开着时先关掉，避免旧画布继续回写覆盖导入结果
        if self._zoom_dialog is not None:
            try:
                self._zoom_dialog._timer.stop()
                self._zoom_dialog.close()
                self._zoom_dialog.setParent(None)
                self._zoom_dialog.deleteLater()
            except Exception:
                pass
            self._zoom_dialog = None
        current = self._collect_key_config()
        merged = dict(current)
        for name, value in incoming.items():
            if (name in self.KEY_ATTACK_DICT_FIELDS
                    and isinstance(value, dict)
                    and isinstance(merged.get(name), dict)):
                merged[name] = {**merged[name], **value}
            else:
                merged[name] = value
        try:
            save_key_config(merged)
        except OSError as exc:
            self._log_script(f"[按键] 导入失败：{exc}")
            QMessageBox.warning(self, "导入失败", f"写入配置失败：{exc}")
            return
        data = load_key_config()
        self.key_config = data
        self._apply_key_attack_config_to_ui(data)
        # 统一走一次保存：刷新标记 / 叠加层 / 小地图发布，并二次确认落盘
        self._save_key_config_now()
        self._apply_vital_zones_from_import(zone_in)
        self._refresh_realme_name_status()
        self._refresh_realme_hat_status()
        rng = data.get("attack_range") or {}
        self._log_script(
            f"[按键] 已导入按键标签页配置 ← {path}（攻击键="
            f"{str(data.get('attack_key') or '').upper()}，"
            f"模式={data.get('grind_mode')}，"
            f"攻击范围 上{rng.get('up', 0)}/下{rng.get('down', 0)}/"
            f"前方{rng.get('forward', 0)}px，"
            f"吃药 血<{data.get('hp_potion_pct', 0)}%/"
            f"{str(data.get('heal_key') or '').upper()}"
            f" 蓝<{data.get('mp_potion_pct', 0)}%/"
            f"{str(data.get('mana_key') or '').upper()}；"
            f"运行中的脚本需重启后生效）")

    def _apply_key_attack_config_to_ui(self, data: dict) -> None:
        """把导入的配置回填到界面控件（屏蔽信号，避免逐项触发保存）。"""
        widgets = [self.attack_key_edit, self.realme_name_edit,
                   self.realme_hat_check, self.hat_color_combo,
                   self.realme_star_check,
                   self.group_attack_check, self.group_attack_key_edit,
                   self.group_range_spin, self.group_attack_dir_combo,
                   self.group_enemy_check,
                   self.jump_key_edit, self.teleport_key_edit,
                   self.loot_enabled_check, self.loot_key_edit,
                   self.potion_enabled_check,
                   self.heal_key_edit, self.mana_key_edit,
                   self.hp_potion_spin, self.mp_potion_spin,
                   self.backend_combo, self.serial_port_combo,
                   self.mode_combo, self.tolerance_spin,
                   self.patrol_range_w_spin, self.patrol_range_h_spin,
                   self.patrol_teleport_enable_check,
                   self.patrol_teleport_dist_spin,
                   self.patrol_teleport_order_combo,
                   self.vital_mode_combo]
        widgets += list(self.realme_facing_combos.values())
        widgets += list(self.range_spins.values())
        widgets += self.timed_enabled + self.timed_key_edit
        widgets += self.timed_hold + self.timed_interval
        for widget in widgets:
            widget.blockSignals(True)
        try:
            self.attack_key_edit.setText(str(data.get("attack_key") or "z"))
            self.realme_name_edit.setText(str(data.get("realme_id") or ""))
            for suffix in ("l", "m", "r"):
                combo = self.realme_facing_combos[suffix]
                idx = combo.findData(
                    str(data.get("realme_facing_" + suffix) or "none"))
                combo.setCurrentIndex(max(0, idx))
            self.realme_hat_check.setChecked(
                bool(data.get("realme_hat_enabled", True)))
            self._hat_hsv = list(data.get("realme_hat_hsv") or [])
            color_index = 0
            if self._hat_hsv:
                color_index = self.hat_color_combo.count() - 1
                for i in range(1, self.hat_color_combo.count() - 1):
                    if list(self.hat_color_combo.itemData(i)) == self._hat_hsv:
                        color_index = i
                        break
            self.hat_color_combo.setCurrentIndex(color_index)
            self.realme_star_check.setChecked(
                bool(data.get("realme_star_enabled", True)))
            self.group_attack_check.setChecked(
                bool(data.get("group_attack_enabled", False)))
            self.group_attack_key_edit.setText(
                str(data.get("group_attack_key") or "x"))
            self.group_range_spin.setValue(
                int(data.get("group_attack_range", 250)))
            _gd = str(data.get("group_attack_direction") or "both").strip().lower()
            _gd_idx = self.group_attack_dir_combo.findData(_gd)
            self.group_attack_dir_combo.setCurrentIndex(
                _gd_idx if _gd_idx >= 0 else 1)
            self.jump_key_edit.setText(str(data.get("jump_key") or "c"))
            self.teleport_key_edit.setText(str(data.get("teleport_key") or "g"))
            self.loot_enabled_check.setChecked(
                bool(data.get("loot_enabled", False)))
            self.loot_key_edit.setText(str(data.get("loot_key") or "z"))
            for _attr, _cfg_key in (
                ("fullmap_jump_grab_check", "fullmap_enable_jump_grab"),
                ("fullmap_rope_jump_check", "fullmap_enable_rope_jump"),
                ("fullmap_long_drop_check", "fullmap_enable_long_drop"),
            ):
                _chk = getattr(self, _attr, None)
                if _chk is not None:
                    _chk.blockSignals(True)
                    _chk.setChecked(bool(data.get(_cfg_key, True)))
                    _chk.blockSignals(False)
            _pmm_chk = getattr(self, "fullmap_prefer_most_mobs_check", None)
            if _pmm_chk is not None:
                _pmm_chk.blockSignals(True)
                _pmm_chk.setChecked(bool(data.get("fullmap_prefer_most_mobs", False)))
                _pmm_chk.blockSignals(False)
            self.potion_enabled_check.setChecked(
                bool(data.get("potion_enabled", False)))
            _vm_idx = self.vital_mode_combo.findData(
                str(data.get("vital_mode") or "color").strip().lower())
            self.vital_mode_combo.setCurrentIndex(_vm_idx if _vm_idx >= 0 else 0)
            self.heal_key_edit.setText(str(data.get("heal_key") or "1"))
            self.mana_key_edit.setText(str(data.get("mana_key") or "2"))
            self.hp_potion_spin.setValue(int(data.get("hp_potion_pct", 0)))
            self.mp_potion_spin.setValue(int(data.get("mp_potion_pct", 0)))
            self.backend_combo.setCurrentIndex(max(0, self.backend_combo.findData(
                str(data.get("input_backend") or "serial"))))
            port = str(data.get("serial_port") or "")
            port_idx = self.serial_port_combo.findData(port) if port else -1
            if port_idx >= 0:
                self.serial_port_combo.setCurrentIndex(port_idx)
            elif port:
                self.serial_port_combo.setEditText(port)
            self.mode_combo.setCurrentIndex(max(0, self.mode_combo.findData(
                str(data.get("grind_mode") or "platform_patrol"))))
            self.tolerance_spin.setValue(int(data.get("tolerance_px", 12)))
            self.patrol_range_w_spin.setValue(
                int(data.get("patrol_range_w_px", 600)))
            self.patrol_range_h_spin.setValue(
                int(data.get("patrol_range_h_px", 600)))
            self.patrol_teleport_enable_check.setChecked(
                bool(data.get("patrol_teleport_enabled", True)))
            self.patrol_teleport_dist_spin.setValue(
                int(data.get("patrol_teleport_dist_px", 200)))
            self.patrol_teleport_order_combo.setCurrentIndex(max(
                0, self.patrol_teleport_order_combo.findData(
                    str(data.get("patrol_teleport_order") or "dir_then_key"))))
            self.platform_center = dict(data.get("platform_center") or {})
            self.group_enemy_check.setChecked(
                bool(data.get("group_enemy_enabled", False)))
            rng = data.get("attack_range") or {}
            for side, box in self.range_spins.items():
                box.setValue(int(rng.get(side, box.value())))
            slots = data.get("timed_keys") or []
            for i in range(min(len(slots), len(self.timed_enabled))):
                slot = slots[i] if isinstance(slots[i], dict) else {}
                self.timed_enabled[i].setChecked(bool(slot.get("enabled")))
                self.timed_key_edit[i].setText(str(slot.get("key") or ""))
                self.timed_hold[i].setValue(float(slot.get("hold", 0.02)))
                self.timed_interval[i].setValue(
                    float(slot.get("interval", 1.0)))
        finally:
            for widget in widgets:
                widget.blockSignals(False)
        self._sync_patrol_teleport_enabled()
        self._refresh_dual_info_label()
        self._sync_potion_enabled_state(log=False)

    def _grab_realme_crop(self, anchor: str, title: str):
        """截取以主角色为中心的 560×400 局部画面（BGR），供名字模板/帽子弹窗。

        帧和检测框同源：优先用主窗口当前预览帧 self.frame（RGB）和帧内坐标的
        主角色框；检测结果过期/缺失时先自动补一次识别，仍无则退回画面中心并提示。
        """
        frame = self.frame
        bgr = None
        if frame is not None and getattr(frame, "size", 0):
            bgr = cv2.cvtColor(frame, cv2.COLOR_RGB2BGR)
        else:
            # 没有预览帧时兜底读 LKVM 共享内存（保持旧行为）
            got = None
            reader = None
            try:
                reader = LkvmShmReader("LocalKVM_Frame_v1")
                reader.probe()
                got = reader.read_bgr(wait_new=False, timeout=0.8)
            except Exception:
                got = None
            finally:
                if reader is not None:
                    try:
                        reader.close()
                    except Exception:
                        pass
            if got:
                bgr = got[3]
        if bgr is None or getattr(bgr, "size", 0) == 0:
            QMessageBox.warning(
                self, title, "没有可用画面：请先开始实时预览/识别再试。")
            return None
        H, W = bgr.shape[:2]
        cx, cy = W / 2.0, H / 2.0
        box = self._fresh_realme_anchor()
        anchored = False
        if box is not None:
            bx1, by1, bx2, by2 = box
            bcx, bcy = (bx1 + bx2) / 2.0, (by1 + by2) / 2.0
            # 框必须落在当前帧范围内，否则视为过期（分辨率/识别区变化等）
            if 0.0 <= bcx < W and 0.0 <= bcy < H and bx2 > 0.0 and by2 > 0.0:
                cx = bcx
                if anchor == "name":
                    cy = bcy + 0.3 * (by2 - by1)
                else:
                    cy = by1 + 0.22 * (by2 - by1)
                cy = max(0.0, min(float(H), cy))
                anchored = True
        if not anchored:
            msg = ("未取到新鲜的主角色检测框（检测结果过期或当前帧无 realme），"
                   "已按画面中心裁剪；可先点「识别当前画面」再试")
            self.statusBar().showMessage(msg)
            self._log_script("[模板] " + msg)
        cw = min(W, 560)
        ch = min(H, 400)
        x0 = int(max(0, min(W - cw, cx - cw / 2.0)))
        y0 = int(max(0, min(H - ch, cy - ch / 2.0)))
        sub = np.ascontiguousarray(bgr[y0:y0 + ch, x0:x0 + cw])
        if sub.size == 0:
            QMessageBox.warning(self, title, "截取画面失败。")
            return None
        return sub

    def _save_key_config_now(self, *_args) -> None:
        """界面任何按键 / 范围改动即时落盘，脚本启动时读取同一份文件。"""
        data = self._collect_key_config()
        try:
            save_key_config(data)
        except OSError as exc:
            self._log_script(f"[按键] 保存 key_config.json 失败：{exc}")
            return
        self.key_config = data
        # 每次保存都确认绳子/安全区是否落盘（持久化验证）
        has_rope = bool(data.get("rope_line"))
        has_safe = bool(data.get("safe_zones"))
        if has_rope or has_safe:
            self._log_script(f"[按键] 已保存（持久化验证：rope={'✓' if has_rope else '✗'} safe_zones={'✓' if has_safe else '✗'}）")
        self.realme_class = data["realme_class"]
        self.monster_prefix = data["monster_prefix"]
        self.jz_prefix = data["jz_prefix"]
        self._attack_range = dict(data["attack_range"])
        self.platform_center = dict(data.get("platform_center") or {})
        self._refresh_platform_marker()
        self._publish_minimap()
        rng = data["attack_range"]
        slots = "，".join(
            f"#{i + 1}:{'开' if s['enabled'] else '关'} {s['key']} {s['hold']:g}s"
            for i, s in enumerate(data["timed_keys"]))
        mode_txt = ("群攻开启" if data.get("group_attack_enabled")
                    else "群攻关闭（单体）")
        self._log_script(
            f"[按键] 已保存：攻击键={data['attack_key'].upper()}，"
            f"{mode_txt}，群体攻击键={data['group_attack_key'].upper()}，"
            f"群攻范围={data.get('group_attack_range', 0)}px"
            f"({'只向前方' if data.get('group_attack_direction') == 'forward' else '两边都攻击'})，"
            f"跳跃={data['jump_key'].upper()}，瞬移={data['teleport_key'].upper()}，"
            f"后端={data['input_backend']}，"
            f"模式={data['grind_mode']}，容错={data['tolerance_px']}px，"
            f"寻怪={data['patrol_range_w_px']}×{data['patrol_range_h_px']}px，"
            f"瞬移接近={'开' if data['patrol_teleport_enabled'] else '关'}"
            f"（{data['patrol_teleport_dist_px']}px/{data['patrol_teleport_order']}），"
            f"realme 类={data['realme_class']}，"
            f"monster 前缀={data['monster_prefix']}*，jz 前缀={data['jz_prefix']}*，"
            f"攻击范围 上{rng['up']}/下{rng['down']}/"
            f"前方{rng['forward']}px；定时槽位 {slots}")
        # 范围立即重画（不必等下一帧识别）
        self._refresh_attack_overlay()
        self._refresh_patrol_overlay()

    # ---------------------- 自动吃药：血条/蓝条 OCR --------------------- #
    def _vital_zone_crop(self, frame, name, *, bgr: bool = True):
        """从当前帧裁出命名区域（独立小副本）；区域未设置或越界返回 None。"""
        rect = self.zones.get(name)
        if not rect or frame is None:
            return None
        fh, fw = frame.shape[:2]
        x, y, w, h = (int(v) for v in rect)
        x1 = max(0, min(x, fw - 1))
        y1 = max(0, min(y, fh - 1))
        x2 = max(x1 + 1, min(x + w, fw))
        y2 = max(y1 + 1, min(y + h, fh))
        if x2 - x1 < 4 or y2 - y1 < 4:
            return None
        sub = frame[y1:y2, x1:x2]
        if not bgr:
            return np.array(sub, copy=True, order="C")
        # EasyOCR 按 BGR 处理：cv2 翻转并产出新数组，不拖住整帧内存
        return cv2.cvtColor(sub, cv2.COLOR_RGB2BGR)

    def _apply_zone(self, name: str, rect, save: bool = True,
                    publish: bool = True, reason: str = "子区域已更新") -> None:
        if self.region is None or rect is None:
            return
        ow, oh = self._zone_basis_wh()
        if ow <= 0 or oh <= 0:
            return
        x = max(0, min(int(rect[0]), max(0, ow - 2)))
        y = max(0, min(int(rect[1]), max(0, oh - 2)))
        w = max(2, min(int(rect[2]), ow - x))
        h = max(2, min(int(rect[3]), oh - y))
        new_rect = (x, y, w, h)
        changed = self.zones.get(name) != new_rect
        self.zones[name] = new_rect
        self._zones_owner = self._zone_group()
        self._zone_ratio[name] = self._compute_ratio(new_rect)
        self.display.set_zone(name, new_rect)
        if changed and name in ("hp_bar", "mp_bar"):
            self._on_vital_zone_changed(name)

        self._refresh_zone_label()
        if publish:
            self._publish_region_state(reason)
        if save:
            self._persist_regions()

    def _on_zone_changed(self, name: str, rect) -> None:
        """预览上拖框设置命名子区域（仅当拖框目标为 zone 通道时生效）。"""
        if self.display.draw_target() != "zone":
            return
        if rect is None or rect.isEmpty():
            self._clear_zone(name)
            return
        if self.region is None:
            return
        ox, oy = self._zone_origin_screen()
        self._apply_zone(name, (rect.x(), rect.y(), rect.width(), rect.height()))
        if name == "me":
            self._refresh_platform_marker()
            self._sync_combat_fence_overlay(self._active_minimap_image_rect())
            self._publish_minimap()
        x, y, w, h = self.zones[name]
        label = ZONE_LABELS.get(name, name)
        self.statusBar().showMessage(
            f"{label}区域：画面内 x={x}, y={y}, {w}×{h}；屏幕 x={ox + x}, y={oy + y}")

    def _apply_draw_target_to_display(self, target: str) -> None:
        """把 combo 值映射到 display：hp_bar/mp_bar 复用 zone 通道换个 zone_target。"""
        if not hasattr(self, "display"):
            return
        if target in ("hp_bar", "mp_bar"):
            self.display.set_draw_target("zone")
            self.display.set_zone_target(target)
        elif target == "zone":
            self.display.set_zone_target("me")
            self.display.set_draw_target("zone")
        else:
            self.display.set_draw_target(target)

    def _on_sub_region_changed(self, rect) -> None:
        """预览上拖框：仅当拖框目标=识别区域且是采集卡/LKVM 时改识别区域。"""
        if self.capture_source not in ("camera", "lkvm") or rect is None:
            return
        if self.display.draw_target() != "recognition":
            return
        self._apply_camera_region(int(rect.x()), int(rect.y()),
                                  int(rect.width()), int(rect.height()),
                                  sync_spins=True)
        self._refresh_zone_label()
        self._persist_regions()
        # 框选后按规则锁定预览：只显示识别区、自适应大小且不能再滚动
        self._apply_preview_region_lock()

    def _preview_lock_view_rect(self):
        """当前应锁定显示的识别区（图像像素）；None 表示不锁定。"""
        if self.frame is None or not self.region:
            return None
        fw, fh = int(self.frame.shape[1]), int(self.frame.shape[0])
        if fw <= 0 or fh <= 0:
            return None
        if self.capture_source in ("camera", "lkvm"):
            rx, ry, rw, rh = (int(v) for v in self.region)
            rx = max(0, min(rx, max(0, fw - 1)))
            ry = max(0, min(ry, max(0, fh - 1)))
            rw = max(1, min(rw, fw - rx))
            rh = max(1, min(rh, fh - ry))
            if (rx, ry, rw, rh) == (0, 0, fw, fh):
                return None       # 整帧：未缩小识别区，保持原缩放/滚动行为
            return (rx, ry, rw, rh)
        # 屏幕 / 窗口：抓到的帧本身已裁成识别区，整帧即识别区
        return (0, 0, fw, fh)

    def _apply_preview_region_lock(self) -> None:
        """规则：选取了识别区后，屏幕识别区以识别区大小自适应显示，不能再滚动。"""
        view = self._preview_lock_view_rect()
        key = (view is not None, tuple(view) if view is not None else None)
        if key == getattr(self, "_preview_lock_key", None):
            return
        self._preview_lock_key = key
        zoom_btns = (getattr(self, "btn_zoom_out", None),
                     getattr(self, "btn_zoom_in", None),
                     getattr(self, "btn_zoom_100", None),
                     getattr(self, "btn_zoom_fit", None))
        if view is None:
            self.display.set_view_rect(None)
            self.preview_scroll.setWidgetResizable(False)
            self.preview_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
            self.preview_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
            for btn in zoom_btns:
                if btn is not None:
                    btn.setEnabled(True)
            self.zoom_label.setText(
                f"{int(round(float(self.display.zoom()) * 100))}%")
            return
        self.display.set_view_rect(view)
        self.preview_scroll.setWidgetResizable(True)
        self.preview_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.preview_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.preview_scroll.horizontalScrollBar().setValue(0)
        self.preview_scroll.verticalScrollBar().setValue(0)
        for btn in zoom_btns:
            if btn is not None:
                btn.setEnabled(False)
        self.zoom_label.setText("适应识别区")

    def _fit_preview_all(self) -> None:
        """缩回整帧：刚好放进预览，并回到左上角。"""
        iw, ih = self.display._image_size()
        view = self.preview_scroll.viewport().size()
        if iw <= 0 or ih <= 0 or view.width() <= 0 or view.height() <= 0:
            return
        z = max(0.1, min(8.0, min(view.width() / iw, view.height() / ih)))
        self.display.set_zoom(z)
        self._on_preview_zoom_changed(z)
        self.preview_scroll.horizontalScrollBar().setValue(0)
        self.preview_scroll.verticalScrollBar().setValue(0)

    def _rescale_zones(self) -> None:
        """外层区域变化后，按已存比例重算子区域，保持相对位置不错位。"""
        if not self.region:
            for name in list(self.zones.keys()):
                self.zones[name] = None
                self._zone_ratio[name] = None
                self.display.clear_zone(name)
            self._refresh_zone_label()
            self._refresh_vital_label()
            return
        ow, oh = self._zone_basis_wh()
        if ow <= 0 or oh <= 0:
            return
        for name in list(self.zones.keys()):
            ratio = self._zone_ratio.get(name)
            if self.zones.get(name) is None or ratio is None:
                continue
            rx, ry, rw, rh = ratio
            nx = max(0, min(int(round(rx * ow)), max(0, ow - 2)))
            ny = max(0, min(int(round(ry * oh)), max(0, oh - 2)))
            nw = max(2, min(int(round(rw * ow)), ow - nx))
            nh = max(2, min(int(round(rh * oh)), oh - ny))
            self._apply_zone(name, (nx, ny, nw, nh), save=False, publish=False)
        self._refresh_zone_label()

    def _apply_fullscreen_region(self) -> None:
        """「全图」按钮：把识别区域扩到整块画面（屏幕/窗口/采集卡/LKVM 通用）。

        屏幕模式 = 虚拟桌面并集；窗口模式 = 整块客户区；
        采集卡/LKVM = 整块画面（等同「全帧」）。
        """
        if self._regions_locked():
            QMessageBox.information(
                self, "识别区已锁定",
                "挂机或键盘转发进行中，识别区与小地图不能修改。\n"
                "请先停止挂机 / 关闭键盘转发。")
            return
        source = self.capture_source
        if source in ("camera", "lkvm"):
            self._reset_camera_region()
            src_label = "采集卡" if source == "camera" else "LKVM"
            self._log_script(f"[区域] 「全图」→ {src_label}整帧识别区域")
            return
        if source == "window":
            if self.window_capturer is None:
                self._log_script("[区域] 「全图」需要窗口抓取已就绪（先在下拉框选窗口并点「应用窗口抓取」）")
                self.statusBar().showMessage("请先应用窗口抓取")
                return
            try:
                bounds = tuple(int(v) for v in self.window_capturer.rect())
            except WindowError as exc:
                self._log_script(f"[区域] 窗口客户区不可用，无法扩全图：{exc}")
                QMessageBox.information(
                    self, "窗口不可用",
                    f"当前窗口不可用（可能已最小化）：{exc}\n请先还原窗口再试。")
                return
            self._apply_window_subregion((0, 0, bounds[2], bounds[3]), bounds)
            self._log_script("[区域] 「全图」→ 整块窗口客户区")
            return
        # screen 模式
        self._stop_lkvm_reader()
        if self.window_capturer is not None:
            self.window_capturer.close()
            self.window_capturer = None
        if self.camera_capturer is not None:
            self.camera_capturer.close()
            self.camera_capturer = None
            self._camera_fail_at = 0.0
        self.capture_source = "screen"
        if hasattr(self, "cam_region_row"):
            self.cam_region_row.setVisible(False)
        self.display.set_recognition_region(None)
        self.window_width_spin.setEnabled(True)
        self.window_height_spin.setEnabled(True)
        index = self.capture_mode_combo.findData("screen")
        if index >= 0 and self.capture_mode_combo.currentIndex() != index:
            self.capture_mode_combo.blockSignals(True)
            self.capture_mode_combo.setCurrentIndex(index)
            self.capture_mode_combo.blockSignals(False)
        sx, sy, sw, sh = virtual_screen_rect()
        self._save_capture_config()
        self._refresh_capture_label()
        self.region = (sx, sy, sw, sh)
        publish_empty("识别区域已更新")
        self.region_label.setText(
            f"区域：x={sx}, y={sy}, 宽={sw}, 高={sh}（物理像素，整块虚拟桌面）")
        self._log_script(
            f"[区域] 「全图」→ 整块虚拟桌面：x={sx}, y={sy}, {sw}×{sh}")
        self._apply_default_zones()
        self.display.set_sub_region_enabled(True)
        self.frozen = False
        self.freeze_check.setChecked(False)
        if self.capturer is None:
            try:
                self.capturer = ScreenCapturer()
            except Exception as exc:
                QMessageBox.critical(self, "屏幕抓取不可用", f"mss 初始化失败: {exc}")
                return
        self._update_timer()
        self._on_tick()

    def _choose_region(self) -> None:
        if self._regions_locked():
            QMessageBox.information(
                self, "识别区已锁定",
                "挂机或键盘转发进行中，识别区与小地图不能修改。\n"
                "请先停止挂机 / 关闭键盘转发。")
            return
        # 窗口抓取：选区只允许落在窗口客户区内，结果记客户区局部坐标
        bounds = None
        if self.capture_source == "window" and self.window_capturer is not None:
            try:
                bounds = tuple(int(v) for v in self.window_capturer.rect())
            except WindowError as exc:
                self._log_script(f"[区域] 窗口客户区不可用，无法在窗口内选择：{exc}")
                QMessageBox.information(
                    self, "无法在窗口内选择",
                    f"当前窗口不可用（可能已最小化）：{exc}\n请先还原窗口再选区域。")
                return
        was_live = self.capture_timer.isActive()
        self.capture_timer.stop()
        self.hide()
        QApplication.processEvents()
        time.sleep(0.25)  # 等窗口真正消失，避免把自己的界面截进去
        try:
            region = select_region(None, bounds=bounds)
        finally:
            self.show()
            self.raise_()
            self.activateWindow()
        if region is None:
            if was_live:
                self._update_timer()
            return
        if bounds is not None:
            self._apply_window_subregion(region, bounds)
            return
        x, y, w, h = region
        # 手动框选屏幕 = 切回屏幕抓取（窗口抓取/LKVM 就此关闭，配置落盘给脚本用）
        self._stop_lkvm_reader()
        if self.window_capturer is not None:
            self.window_capturer.close()
            self.window_capturer = None
        if self.camera_capturer is not None:
            self.camera_capturer.close()
            self.camera_capturer = None
            self._camera_fail_at = 0.0
        self.capture_source = "screen"
        if hasattr(self, "cam_region_row"):
            self.cam_region_row.setVisible(False)
        self.display.set_recognition_region(None)
        self.window_width_spin.setEnabled(True)
        self.window_height_spin.setEnabled(True)
        index = self.capture_mode_combo.findData("screen")
        if index >= 0 and self.capture_mode_combo.currentIndex() != index:
            self.capture_mode_combo.blockSignals(True)
            self.capture_mode_combo.setCurrentIndex(index)
            self.capture_mode_combo.blockSignals(False)
        self._save_capture_config()
        self._refresh_capture_label()
        self.region = (x, y, w, h)
        publish_empty("识别区域已更新")
        self.region_label.setText(f"区域：x={x}, y={y}, 宽={w}, 高={h}（物理像素）")
        self._log_script(f"[区域] 外层区域已选定：x={x}, y={y}, {w}×{h}（物理像素，"
                         "越界已自动内移/缩小）")

        # 外层画好/改选：三块子区域按新外层区域自动重算并覆盖（写盘）
        self._apply_default_zones()
        self.display.set_sub_region_enabled(True)

        self.frozen = False
        self.freeze_check.setChecked(False)
        if self.capturer is None:
            try:
                self.capturer = ScreenCapturer()
            except Exception as exc:
                QMessageBox.critical(self, "屏幕抓取不可用", f"mss 初始化失败: {exc}")
                return
        self._update_timer()
        self._on_tick()

    def _apply_window_subregion(self, region, bounds) -> None:
        """窗口客户区内选区 → 外层区域（局部坐标）；子区域按原规则重算。"""
        bx, by, bw, bh = (int(v) for v in bounds)
        x, y, w, h = (int(v) for v in region)
        x = max(0, min(x, max(0, bw - 1)))
        y = max(0, min(y, max(0, bh - 1)))
        w = max(1, min(w, bw - x))
        h = max(1, min(h, bh - y))
        self._window_client = (bx, by, bw, bh)
        self._window_region_full = (x == 0 and y == 0 and w == bw and h == bh)
        self.region = (x, y, w, h)
        publish_empty("识别区域已更新")
        self.region_label.setText(
            f"区域：x={x}, y={y}（窗口客户区局部坐标），宽={w}, 高={h}；"
            f"客户区 {bw}×{bh} @({bx},{by})")
        self._log_script(
            f"[区域] 窗口客户区内选区：x={x}, y={y}, {w}×{h}（客户区局部坐标）；"
            f"客户区 {bw}×{bh} @({bx},{by})；后续检测只用这块区域内的像素")

        # 外层画好/改选：子区域按新外层区域自动重算（窗口模式写入 capture_config.json）
        self._apply_default_zones()
        self._persist_regions()
        self.display.set_sub_region_enabled(True)

        self.frozen = False
        self.freeze_check.setChecked(False)
        self._update_timer()
        self._tick_window()

    # ---------------------- 抓取源：屏幕区域 / 窗口 -------------------- #
    def _capture_source_text(self) -> str:
        if self.capture_source == "window":
            cfg = self.capture_config
            if int(cfg.get("hwnd") or 0):
                where = f"句柄 0x{int(cfg['hwnd']):X}"
            else:
                where = f"标题「{cfg.get('title') or ''}」"
            return (f"抓取源：窗口（{where}）。窗口被遮挡也能拿到画面；"
                    "选中窗口只定位接入、不改窗口尺寸（需要缩窗请手动点「调整窗口大小」）；"
                    "「选择屏幕区域」会在客户区内部选，越界自动夹到客户区。"
                    "最小化窗口不支持。")
        if self.capture_source == "camera":
            return ("抓取源：USB 采集卡（UVC，HDMI 输入）。画面来自采集卡，"
                    "不涉及桌面坐标；HDMI 无信号时会显示均匀纯黑。"
                    "「选择屏幕区域」等桌面框选功能对采集卡不适用。")
        if self.capture_source == "lkvm":
            return ("抓取源：LKVM v1 共享内存。按 64 字节头校验序号/尺寸/像素格式后"
                    "读取活动槽；帧尺寸与协议不符会明确报错。")
        return ("抓取源：屏幕区域（全屏裁区域）。窗口被遮挡时会抓到遮挡物；"
                "需要遮挡下取画面请切到「窗口」。")

    def _refresh_capture_label(self) -> None:
        if not hasattr(self, "capture_label"):
            return
        text = self._capture_source_text()
        if self.capture_source == "window" and self.window_capturer is not None:
            info = self.window_capturer.info()
            if info.get("error"):
                text += f"\n当前窗口不可用：{info['error']}"
            else:
                client = info.get("client") or [0, 0, 0, 0]
                text += (f"\n当前窗口：{info.get('title', '')}"
                         f"  hwnd=0x{int(info.get('hwnd') or 0):X}"
                         f"  客户区 {client[2]}×{client[3]} @({client[0]},{client[1]})"
                         f"  后端={info.get('backend') or '—'}")
        if self.capture_source == "camera" and self.camera_capturer is not None:
            info = self.camera_capturer.info()
            text += (f"\n采集卡：{info.get('width')}×{info.get('height')} "
                     f"{info.get('fourcc') or '?'}@{info.get('fps', 0):.0f}fps"
                     f"（索引 {info.get('index')}）")
        if self.capture_source == "lkvm" and getattr(self, "_lkvm_direct_name", ""):
            with self._lkvm_pub_lock:
                pst = dict(self._lkvm_pub_stats)
            text += (f"\nLKVM：{self._lkvm_direct_name}（本机发布直通） "
                     f"{pst.get('width', 0)}×{pst.get('height', 0)} BGR "
                     f"seq={pst.get('seq', 0)}")
        elif self.capture_source == "lkvm" and self._lkvm_reader is not None:
            info = getattr(self._lkvm_reader, "info", {}) or {}
            text += (f"\nLKVM：{self._lkvm_reader.name} "
                     f"{info.get('width')}×{info.get('height')} "
                     f"{info.get('fmt', '?')} seq={info.get('seq', 0)}")
        self.capture_label.setText(text)
        if hasattr(self, "btn_resize_window"):
            self.btn_resize_window.setEnabled(
                self.capture_source == "window" and self.window_capturer is not None)

    # ---------------------------- 巡图叠加层 --------------------------- #
    def _overlay_state_path(self) -> str:
        return os.path.join(app_dir(), "overlay_state.json")

    def _center_overlay_pos(self, image: QImage):
        if self.frame is not None:
            ih, iw = self.frame.shape[:2]
            return (max(0, (iw - image.width()) // 2),
                    max(0, (ih - image.height()) // 2))
        return (0, 0)

    def _choose_overlay(self) -> None:
        start = os.path.dirname(self.overlay_path) if self.overlay_path else app_dir()
        path, _ = QFileDialog.getOpenFileName(
            self, "选择巡图图层", start,
            "图片 (*.png *.webp *.jpg *.jpeg *.bmp);;所有文件 (*)")
        if not path:
            return
        image = QImage(path)
        if image.isNull():
            self._log_script(f"[巡图图层] 图片无法加载：{path}")
            QMessageBox.warning(self, "巡图图层",
                                "图片无法加载，请换一张 png / jpg / bmp。")
            return
        self.overlay_path = os.path.abspath(path)
        self.overlay_image = image
        pos = (self.display.overlay_position() if self.display.has_overlay()
               else self._center_overlay_pos(image))
        self.display.set_overlay(image, pos)
        self._save_overlay_state()
        self._refresh_overlay_label()
        self._log_script(
            f"[巡图图层] 已加载 {os.path.basename(path)}"
            f"（{image.width()}×{image.height()}，透明={image.hasAlphaChannel()}）："
            "可在预览里按住左键拖动位置")

    def _clear_overlay(self) -> None:
        self.overlay_path = ""
        self.overlay_image = None
        self.display.clear_overlay()
        try:
            os.remove(self._overlay_state_path())
        except OSError:
            pass
        self._refresh_overlay_label()
        self._log_script("[巡图图层] 已清除（位置记录一并删除）")

    def _on_overlay_moved(self, _pos) -> None:
        self._save_overlay_state()
        self._refresh_overlay_label()

    def _refresh_overlay_label(self) -> None:
        if not hasattr(self, "overlay_label"):
            return
        if self.overlay_image is None or not self.display.has_overlay():
            self.overlay_label.setText("巡图图层：未加载")
            if hasattr(self, "btn_overlay_clear"):
                self.btn_overlay_clear.setEnabled(False)
            return
        p = self.display.overlay_position()
        self.overlay_label.setText(
            f"巡图图层：{os.path.basename(self.overlay_path)}  "
            f"{self.overlay_image.width()}×{self.overlay_image.height()}  "
            f"位置 ({p.x()}, {p.y()})（图像像素；在预览里按住左键拖动）")
        if hasattr(self, "btn_overlay_clear"):
            self.btn_overlay_clear.setEnabled(True)

    def _save_overlay_state(self) -> None:
        if self.overlay_image is None or not self.overlay_path:
            return
        p = self.display.overlay_position()
        data = {"path": self.overlay_path, "x": p.x(), "y": p.y()}
        try:
            path = self._overlay_state_path()
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except OSError as exc:
            self._log_script(f"[巡图图层] 保存位置失败：{exc}")

    def _restore_overlay(self) -> None:
        """启动时恢复上次的图层与位置；任何异常只记日志，不影响主流程。"""
        try:
            with open(self._overlay_state_path(), "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            self._refresh_overlay_label()
            return
        path = str(data.get("path") or "")
        if not path or not os.path.isfile(path):
            self._log_script(
                f"[巡图图层] 上次的图层文件不存在，已跳过：{path or '（空）'}")
            self._refresh_overlay_label()
            return
        image = QImage(path)
        if image.isNull():
            self._log_script(f"[巡图图层] 上次的图层无法加载，已跳过：{path}")
            self._refresh_overlay_label()
            return
        try:
            x, y = int(data.get("x", 0)), int(data.get("y", 0))
        except (TypeError, ValueError):
            x, y = 0, 0
        self.overlay_path = path
        self.overlay_image = image
        self.display.set_overlay(image, (x, y))
        self._refresh_overlay_label()
        self._log_script(
            f"[巡图图层] 已恢复 {os.path.basename(path)}，位置 ({x}, {y})；"
            "可在预览里拖动调整")

    def _save_capture_config(self) -> None:
        if getattr(self, "_restoring_session", False):
            return
        source = (self.capture_source
                  if self.capture_source in ("screen", "window", "camera", "lkvm")
                  else "screen")
        # 跨模式保留：已持久化的 camera_rect/camera_zones/window_rect/window_zones
        # 在非对应模式下不覆盖，避免用户在 LKVM 画好区域、切 screen 再切回 LKVM
        # 时上次的选区丢失。只有当前模式下才更新该模式的区域字段。
        prev = self.capture_config or {}
        keep_camera_rect = prev.get("camera_rect")
        keep_camera_zones = prev.get("camera_zones") or {}
        keep_window_rect = prev.get("window_rect")
        keep_window_zones = prev.get("window_zones") or {}
        owner = getattr(self, "_zones_owner", None)
        cur_zones = {name: [int(v) for v in rect]
                     for name, rect in self.zones.items() if rect}
        cam_group = source in ("camera", "lkvm")
        # 只有当前 self.zones 确实属于该模式时才写回；刚切到新抓取源、还没恢复
        # 该模式区域之前，保留磁盘上已持久化的 camera_zones/window_zones，
        # 避免用空区域或上一模式的坐标把血条/蓝条/小地图区域覆盖掉。
        cam_zones_out = (cur_zones if (cam_group and owner == "camera")
                         else keep_camera_zones)
        win_zones_out = (cur_zones if (source == "window" and owner == "window")
                         else keep_window_zones)
        data = {"mode": (source if source in ("screen", "window") else "screen"),
                "title": self.window_title_edit.text().strip(),
                "hwnd": self._window_hwnd_value(),
                "infer_device": self._infer_device_value(),
                "source": source,
                "camera_rect": (
                    [int(v) for v in self.region]
                    if cam_group and self.region
                    else keep_camera_rect),
                "camera_zones": cam_zones_out,
                "window_rect": (
                    [int(v) for v in self.region]
                    if source == "window" and self.region
                    else keep_window_rect),
                "window_zones": win_zones_out,
                "lkvm_name": (self.lkvm_name_edit.text().strip()
                              if hasattr(self, "lkvm_name_edit") else ""),
                "lkvm_publish_name": (self.lkvm_pub_name_edit.text().strip()
                                      if hasattr(self, "lkvm_pub_name_edit") else ""),
                # 上次选择的模型 / 脚本，下次启动自动恢复
                "model_path": str(self.model_path or ""),
                "script_path": str(self.script_path or "")}
        try:
            self.capture_config = save_capture_config(data)
            if hasattr(self, "core"):
                self.core.set_background_target(
                    int(self.capture_config.get("hwnd") or 0),
                    str(self.capture_config.get("title") or ""))
        except OSError as exc:
            self._log_script(f"[抓取源] 保存 capture_config.json 失败：{exc}")

    def _on_capture_mode_changed(self, _index: int) -> None:
        self._capture_restore_failed = False
        mode = self.capture_mode_combo.currentData() or "screen"
        if mode == "camera":
            self._start_camera_capture()
        elif mode == "lkvm":
            self._start_lkvm_capture()
        elif mode == "screen":
            self._set_capture_source("screen")
        else:
            if hasattr(self, "cam_region_row"):
                self.cam_region_row.setVisible(False)
            self.display.set_recognition_region(None)
            self.statusBar().showMessage(
                "已选择窗口抓取：填好标题/句柄或点「选择窗口…」，再点「应用窗口抓取」")

    def _set_capture_source(self, mode: str) -> None:
        """切到屏幕抓取（关闭窗口/采集卡/LKVM 抓取）；窗口模式由「应用窗口抓取」进入。"""
        self._stop_lkvm_reader()
        was_window = self.capture_source == "window"
        self.capture_source = "window" if mode == "window" else "screen"
        self._apply_draw_target("zone", log=True)
        if self.capture_source != "window":
            # 窗口局部坐标 → 屏幕坐标，切回屏幕抓取后仍指向同一块画面
            outer = self._outer_screen_rect() if was_window else None
            if self.window_capturer is not None:
                self.window_capturer.close()
                self.window_capturer = None
            if self.camera_capturer is not None:
                self.camera_capturer.close()
                self.camera_capturer = None
                self._camera_fail_at = 0.0
            if hasattr(self, "cam_region_row"):
                self.cam_region_row.setVisible(False)
            self.display.set_recognition_region(None)
            self.window_width_spin.setEnabled(True)
            self.window_height_spin.setEnabled(True)
            self._window_client = None
            self._window_region_full = False
            if was_window and outer is not None:
                self.region = outer
                self.region_label.setText(
                    f"区域：x={outer[0]}, y={outer[1]}, 宽={outer[2]}, 高={outer[3]}"
                    "（屏幕物理像素）")
                self._publish_region_state("已切回屏幕抓取")
            self._ensure_screen_capturer()
        self._save_capture_config()
        self._refresh_capture_label()

    def _start_camera_capture(self) -> None:
        """切到 USB 采集卡：打开设备，把画面接入左侧预览（HDMI 输入）。"""
        if self._lkvm_pub_thread is not None and self._lkvm_pub_thread.is_alive():
            # 发布线程正独占采集卡：改用本机发布的 LKVM 流读取，不再二次打开设备
            name = getattr(self, "_lkvm_pub_name", "") or ""
            if name and hasattr(self, "lkvm_name_edit"):
                self.lkvm_name_edit.setText(name)
                self._set_capture_mode_silent("lkvm")
                with self._lkvm_pub_lock:
                    st = dict(self._lkvm_pub_stats)
                if st.get("state") == "running":
                    self._log_script(
                        f"[采集卡] 发布线程正占用采集卡，改用 LKVM 共享内存 {name!r} 读取")
                    self._start_lkvm_capture()
                else:
                    self._lkvm_pub_pending_attach = True
                    self._log_script(
                        "[采集卡] 发布线程正占用采集卡，等待首帧后自动接入 LKVM 共享内存")
                return
        self._stop_lkvm_reader()
        if self.window_capturer is not None:
            self.window_capturer.close()
            self.window_capturer = None
        self._window_client = None
        self._window_region_full = False
        if self.camera_capturer is None:
            try:
                self.camera_capturer = CameraCapturer()
            except Exception as exc:  # 打开失败只回退抓取源，不影响其它功能
                self._log_script(f"[采集卡] 打开失败：{exc}")
                self.statusBar().showMessage(f"采集卡打开失败：{exc}")
                self._fallback_to_screen()
                return
        try:
            frame = self.camera_capturer.grab()
        except Exception as exc:
            self._log_script(f"[采集卡] 读帧失败：{exc}")
            self.statusBar().showMessage(f"采集卡读帧失败：{exc}")
            self.camera_capturer.close()
            self.camera_capturer = None
            self._fallback_to_screen()
            return
        info = self.camera_capturer.info()
        h, w = frame.shape[:2]
        # 先快照旧配置：避免后续默认整帧写入覆盖掉用户上次保存的 camera_rect / camera_zones
        saved_cfg = dict(self.capture_config or {})
        self.capture_source = "camera"
        self._apply_draw_target("recognition", log=True)
        self._camera_fail_at = 0.0
        # 采集卡没有桌面坐标：region 用画面像素；已有子区域是画面内像素，保持不动
        self.region = (0, 0, int(w), int(h))
        self.frame = frame
        self.display.set_frame(frame)
        self.display.set_sub_region_enabled(True)
        self._display_size = (int(w), int(h))
        self.frozen = False
        self.freeze_check.setChecked(False)
        self._refresh_zone_label()
        # 采集卡没有窗口：用识别区域 X/Y/宽/高 决定识别范围，默认整帧
        if hasattr(self, "cam_region_row"):
            self.cam_region_row.setVisible(True)
        self.window_width_spin.setEnabled(False)
        self.window_height_spin.setEnabled(False)
        self._apply_camera_region(0, 0, int(w), int(h), sync_spins=True)
        self._refresh_capture_label()
        self._update_timer()
        # 运行时切换到采集卡：恢复上次的采集卡/LKVM 识别区域与子区域（夹到当前帧范围）。
        # 启动恢复流程 _restore_last_session 会在外部显式调 _apply_camera_restore，
        # 这里只处理纯运行时切换，避免重复调用把已正确恢复的区域再重置。
        if not getattr(self, "_restoring_session", False):
            prev_rect = saved_cfg.get("camera_rect")
            if isinstance(prev_rect, (list, tuple)) and len(prev_rect) >= 4:
                self._apply_camera_restore(saved_cfg)
        # 记住本次选择了采集卡（下次启动按 source 恢复）
        self._save_capture_config()
        self._log_script(
            f"[采集卡] 已接入：{w}×{h} {info['fourcc']}@{info['fps']:.0f}fps"
            f"（index={info['index']}）；HDMI 无输入时画面会是均匀纯黑。")

    def _camera_frame_size(self) -> tuple[int, int]:
        if self.frame is None:
            return (0, 0)
        return (int(self.frame.shape[1]), int(self.frame.shape[0]))

    def _reset_camera_region(self) -> None:
        """识别区域恢复整帧（默认值，不改变现有识别效果）。"""
        fw, fh = self._camera_frame_size()
        if fw <= 0 or fh <= 0:
            return
        self._apply_camera_region(0, 0, fw, fh, sync_spins=True)
        self._persist_regions()

    def _on_camera_region_changed(self, *_args) -> None:
        if self.capture_source not in ("camera", "lkvm"):
            return
        self._apply_camera_region(self.cam_x_spin.value(), self.cam_y_spin.value(),
                                  self.cam_w_spin.value(), self.cam_h_spin.value(),
                                  sync_spins=True)
        self._persist_regions()

    def _sync_cam_region_spins(self, x: int, y: int, w: int, h: int) -> None:
        """把识别区域同步到「识别区域 X/Y/宽/高」输入框（不触发回调）。"""
        if not hasattr(self, "cam_x_spin"):
            return
        for sp, val in ((self.cam_x_spin, x), (self.cam_y_spin, y),
                        (self.cam_w_spin, w), (self.cam_h_spin, h)):
            if sp.value() != val:
                sp.blockSignals(True)
                sp.setValue(val)
                sp.blockSignals(False)

    def _apply_camera_region(self, x: int, y: int, w: int, h: int,
                             sync_spins: bool = False) -> None:
        """采集卡/LKVM 识别区域：夹进帧范围，写进 region 并标到预览上。"""
        fw, fh = self._camera_frame_size()
        if fw <= 0 or fh <= 0:
            return
        x = max(0, min(int(x), max(0, fw - 16)))
        y = max(0, min(int(y), max(0, fh - 16)))
        w = max(16, min(int(w), fw - x))
        h = max(16, min(int(h), fh - y))
        self.region = (x, y, w, h)
        self.display.set_recognition_region((x, y, w, h))
        source = "LKVM" if self.capture_source == "lkvm" else "采集卡"
        self.region_label.setText(
            f"{source}识别区域：x={x}, y={y}, 宽={w}, 高={h}"
            f"（画面像素，整帧 {fw}×{fh}）")
        if sync_spins:
            self._sync_cam_region_spins(x, y, w, h)
        self._apply_preview_region_lock()

    def _apply_window_capture(self) -> None:
        """选中窗口 / 点「应用窗口抓取」：只定位并接入，不改窗口尺寸。"""
        self._apply_window()

    def _resize_target_window(self) -> None:
        """把被捕获窗口的内容区调整到输入尺寸；失败只提示并记日志。"""
        cap = self.window_capturer
        if self.capture_source != "window" or cap is None:
            QMessageBox.information(
                self, "调整窗口大小",
                "当前不是窗口抓取：请先选择窗口并点「应用窗口抓取」，再调整它的尺寸。")
            return
        width = int(self.window_width_spin.value())
        height = int(self.window_height_spin.value())
        try:
            info = resize_client(cap.resolve(), width, height)
        except WindowError as exc:
            self._log_script(f"[窗口尺寸] 调整失败：{exc}")
            QMessageBox.warning(self, "窗口尺寸调整失败", str(exc))
            return
        client = info["client"]
        self._set_window_size_fields(client)
        self._log_script(
            f"[窗口尺寸] 客户区已调整为 {client[2]}×{client[3]}（物理像素；"
            f"含边框窗口 {client[2] + info['non_client'][0]}×"
            f"{client[3] + info['non_client'][1]}）")
        # 立即走一次窗口抓取：外层区域按新客户区更新，me 按比例重算并重新发布
        if not self._tick_window():
            self._log_script(
                "[窗口尺寸] 已调整，但这一帧抓取失败；下一次预览刷新会自动同步")

    @staticmethod
    def _clamp_window_region(vals, cw: int, ch: int):
        """把上次保存的窗口识别区域（客户区局部坐标）夹到当前客户区内。"""
        if not isinstance(vals, (list, tuple)) or len(vals) < 4:
            return None
        try:
            x, y, w, h = (int(v) for v in vals[:4])
        except (TypeError, ValueError):
            return None
        if w <= 0 or h <= 0:
            return None
        x = max(0, min(x, max(0, cw - 2)))
        y = max(0, min(y, max(0, ch - 2)))
        w = max(2, min(w, cw - x))
        h = max(2, min(h, ch - y))
        return (x, y, w, h)

    def _tick_window(self) -> bool:
        """窗口模式抓一帧，只把外层区域送进识别链路；失败返回 False。"""
        cap = self.window_capturer
        if cap is None:
            return False
        try:
            client = tuple(int(v) for v in cap.rect())
            full = cap.grab()
        except WindowError as exc:
            now = time.monotonic()
            if now - self._window_fail_at > 10.0:
                self._window_fail_at = now
                self.statusBar().showMessage(f"窗口抓取失败，回退外层区域：{exc}")
                self._log_script(
                    f"[抓取源] 窗口抓取失败，回退到外层区域的全屏裁切：{exc}")
                self._refresh_capture_label()
            return False
        cw, ch = client[2], client[3]
        old = self.region
        old_client = self._window_client
        if old is None:
            local = (0, 0, cw, ch)
            is_full = True
        elif (self._window_region_full and old_client is not None
              and (old[2], old[3]) == (old_client[2], old_client[3])):
            # 之前是整块客户区：跟随新的客户区大小
            local = (0, 0, cw, ch)
            is_full = True
        else:
            rx = max(0, min(int(old[0]), max(0, cw - 2)))
            ry = max(0, min(int(old[1]), max(0, ch - 2)))
            rw = max(2, min(int(old[2]), cw - rx))
            rh = max(2, min(int(old[3]), ch - ry))
            local = (rx, ry, rw, rh)
            is_full = local == (0, 0, cw, ch)
        # 只裁外层区域：YOLO / 小地图 / 预览都不会看到区域外像素
        ih, iw = full.shape[:2]
        rx, ry, rw, rh = local
        if rx + rw > iw or ry + rh > ih:
            rx = max(0, min(rx, max(0, iw - 2)))
            ry = max(0, min(ry, max(0, ih - 2)))
            rw = max(2, min(rw, iw - rx))
            rh = max(2, min(rh, ih - ry))
            local = (rx, ry, rw, rh)
        frame = full[ry:ry + rh, rx:rx + rw]
        if frame.size == 0:
            return False
        self._window_client = client
        self._window_region_full = is_full
        resized = old is None or (old[2], old[3]) != (local[2], local[3])
        moved = old is None or (old[0], old[1]) != (local[0], local[1])
        client_changed = old_client != client
        self.region = local
        if resized:
            self._rescale_zones()
            self._sync_zones_to_display()
        if moved or resized or client_changed:
            self.region_label.setText(
                f"区域：x={local[0]}, y={local[1]}（窗口客户区局部坐标），"
                f"宽={local[2]}, 高={local[3]}；客户区 {cw}×{ch} "
                f"@({client[0]},{client[1]})")
            self._publish_region_state("窗口位置/尺寸变化")
            self._refresh_capture_label()
        self._push_frame(frame)
        return True

    def _um_shapes_active(self) -> bool:
        """UM 是否正在跑测谎小游戏（shapes）：为真时暂停本机所有识别。

        直接读 UGP1 桥接写的 um_state.json，判据与脚本一致：
        connected && running && in_minigame && game_type == "shapes"，且 3s 内更新。
        文件缺失 / 过期 / 字段异常一律按「没在测谎」处理，不影响正常识别。
        """
        now = time.monotonic()
        if now - getattr(self, "_um_pause_check_at", 0.0) < 0.5:
            return bool(getattr(self, "_um_pause_active", False))
        self._um_pause_check_at = now
        active = False
        data = None
        um_path = os.path.join(app_dir(), "um_state.json")
        shm_hit = False
        try:
            from . import shm_ipc as _shm_ipc
            got = _shm_ipc.read_channel(
                um_path, last_seq=getattr(self, "_um_gate_shm_seq", None))
            if got is not None:
                seq, got_data = got
                shm_hit = True
                if got_data is _shm_ipc.UNCHANGED:
                    data = getattr(self, "_um_gate_last", None)
                elif isinstance(got_data, dict):
                    self._um_gate_shm_seq = seq
                    self._um_gate_last = got_data
                    data = got_data
        except Exception:
            shm_hit = False
        if not shm_hit:
            try:
                with open(um_path, encoding="utf-8") as fh:
                    data = json.load(fh)
                self._um_gate_last = data
            except (OSError, ValueError, TypeError):
                # 宿主原子替换写入时文件可能被瞬时占用：沿用上一次成功读到的状态，
                # 由 ts 超时判定是否真的掉线，避免单次读失败造成暂停/恢复抖动。
                data = getattr(self, "_um_gate_last", None)
        try:
            if isinstance(data, dict):
                _ts_val = float(data.get("ts") or 0.0)
                _dt = now - _ts_val
                _wall = data.get("wall")
                _wall_ok = True
                if _wall is not None:
                    try:
                        _wall_ok = abs(time.time() - float(_wall)) <= 10.0
                    except (TypeError, ValueError):
                        _wall_ok = True
                active = (bool(data.get("connected"))
                          and bool(data.get("running"))
                          and bool(data.get("in_minigame"))
                          and str(data.get("game_type") or "").strip().lower()
                          == "shapes"
                          and -1.0 <= _dt <= 3.0
                          and _wall_ok)
        except (TypeError, ValueError):
            active = False
        if active != bool(getattr(self, "_um_pause_active", False)):
            self._log_script(
                "[识别] UM 报告测谎小游戏 → 暂停本机识别"
                "（YOLO / 小地图 CV / 光标探针），只转发 UM 鼠标"
                if active else
                "[识别] 测谎小游戏结束 → 恢复本机识别")
        self._um_pause_active = active
        return active

    def _push_frame(self, frame: np.ndarray, bgr: bool = False) -> None:
        # 尽早在入帧入口打采集时间戳，供 _request_detect 透传给快照 ts（不漏算转色与小地图 CV 耗时）
        self._frame_capture_ts = time.time()
        # 全链路统一按 RGB 存储：LKVM 共享内存给的是 BGR，这里只翻一次，
        # 小地图 CV、YOLO 送检、诊断截图/预览都走同一套 RGB 口径。
        if bgr:
            frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            bgr = False
        self.frame = frame
        # 预览重绘限到 ~30Hz（勾选省电模式时跳过预览重绘，降低长时间挂机 CPU/GPU 占用；
        # 识别/小地图/吃药仍按源帧率正常提交）。
        _preview_paused = bool(
            getattr(self, "preview_pause_check", None) is not None
            and self.preview_pause_check.isChecked())
        if not _preview_paused:
            paint_at = time.monotonic()
            if paint_at - getattr(self, "_display_paint_at", 0.0) >= 1.0 / 30.0:
                self._display_paint_at = paint_at
                self.display.set_frame(frame, bgr=bgr)
            # 识别区锁定预览：每帧按当前识别区/帧尺寸复核（内部有 key 去重，开销常数）
            self._apply_preview_region_lock()
        # UM 报告测谎小游戏进行中：本机识别全部暂停（YOLO / 小地图 CV / 光标探针），
        # 只保留预览画面与 UM 鼠标转发；小游戏结束后 _um_shapes_active 自动恢复。
        if self._um_shapes_active():
            return
        _script_running = bool(
            getattr(self, "script_runner", None) is not None
            and self.script_runner.running)
        if _script_running:
            # 小游戏期间逐帧定位真实光标（模板），供轨迹取证与首帧闭环初始化
            try:
                self._update_cursor_probe(frame)
            except Exception as exc:  # noqa: BLE001 - 取证失败不能打断预览
                if not self._cursor_probe_error_logged:
                    self._cursor_probe_error_logged = True
                    self._log_script(f"[UGP1] 画面光标定位异常（只记一次）：{exc}")
            # 自动吃药：按血条/蓝条区域裁图送后台 OCR（限频，不阻塞抓帧/识别）
            try:
                self._maybe_vital_ocr(frame)
            except Exception as exc:  # noqa: BLE001 - OCR 失败不影响预览/识别
                if not getattr(self, "_vital_submit_err_logged", False):
                    self._vital_submit_err_logged = True
                    self._log_script(f"[吃药] OCR 提交异常（忽略）：{exc}")
        elif self._potion_enabled():
            # 待机态勾选自动吃药时按 2Hz 低频刷新血蓝条预览，保证开挂前画框校准可见百分比
            now_v = time.monotonic()
            if now_v - float(getattr(self, "_idle_vital_at", 0.0)) >= 0.5:
                self._idle_vital_at = now_v
                try:
                    self._maybe_vital_ocr(frame)
                except Exception as exc:  # noqa: BLE001 - OCR 失败不影响预览/识别
                    if not getattr(self, "_vital_submit_err_logged", False):
                        self._vital_submit_err_logged = True
                        self._log_script(f"[吃药] OCR 提交异常（忽略）：{exc}")
        # 首帧到达前显示组件没有图像尺寸，set_zone 会把矩形夹成空框；
        # 图像尺寸一变就重新推一次，保证两块子区域框始终可见
        size = (frame.shape[1], frame.shape[0])
        if size != getattr(self, "_display_size", None):
            self._display_size = size
            self._sync_zones_to_display()
            self._refresh_platform_marker()
        # #8（2026-12-20）：挂机运行期任何抓取源/模式都不限制小地图帧率——来一帧就发布一次；
        # P3-H3：脚本未运行（待机预览态）时将小地图 CV 限频到 5Hz，避免纯预览空转占满 CPU。
        if _script_running:
            self._publish_minimap(frame)
        else:
            now_mm = time.monotonic()
            if now_mm - float(getattr(self, "_idle_mm_pub_at", 0.0)) >= 0.2:
                self._idle_mm_pub_at = now_mm
                self._publish_minimap(frame)
        try:
            self._maybe_lie_detect(frame)
        except Exception as exc:  # noqa: BLE001 - 测谎检测异常不影响主识别
            if not getattr(self, "_lie_submit_err_logged", False):
                self._lie_submit_err_logged = True
                self._log_script(f"[测谎检测] 提交异常（忽略）：{exc}")
        if self.detect_auto_check.isChecked():
            self._maybe_auto_detect()

    def _clear_region(self) -> None:
        """清空外层与所有子区域并删除 zones.json（完全重置）。"""
        self._stop_lkvm_reader()
        if self.window_capturer is not None:
            self.window_capturer.close()
            self.window_capturer = None
        if self.camera_capturer is not None:
            self.camera_capturer.close()
            self.camera_capturer = None
            self._camera_fail_at = 0.0
        self.capture_source = "screen"
        if hasattr(self, "cam_region_row"):
            self.cam_region_row.setVisible(False)
        self.display.set_recognition_region(None)
        self.window_width_spin.setEnabled(True)
        self.window_height_spin.setEnabled(True)
        index = self.capture_mode_combo.findData("screen")
        if index >= 0 and self.capture_mode_combo.currentIndex() != index:
            self.capture_mode_combo.blockSignals(True)
            self.capture_mode_combo.setCurrentIndex(index)
            self.capture_mode_combo.blockSignals(False)
        self._save_capture_config()
        self._refresh_capture_label()
        self._window_client = None
        self._window_region_full = False
        self.region = None
        self.capture_timer.stop()
        self.region_label.setText("区域：未设置")
        self.display.set_sub_region_enabled(False)
        for name in list(self.zones.keys()):
            self.zones[name] = None
            self._zone_ratio[name] = None
            self.display.clear_zone(name)
        self._zones_owner = None
        self._pending_camera_restore = None
        # 清除所有模式持久化的子区域（含血条/蓝条、camera_zones/window_zones），
        # 避免「清除」后重启又从配置恢复回来。
        cfg = dict(self.capture_config or {})
        cfg["camera_zones"] = {}
        cfg["window_zones"] = {}
        self.capture_config = cfg
        self._save_capture_config()
        self._reset_vital_all()
        self._refresh_zone_label()
        publish_empty("区域已清除")
        self._publish_region_state("区域已清除")
        self._minimap_seq += 1
        publish_minimap(None, None, [], self._minimap_seq, self._minimap_settings())
        self._refresh_platform_marker()
        try:
            os.remove(self._zones_config_path())
        except OSError:
            pass
        self.display.clear()
        self.frame = None
        self._apply_preview_region_lock()
        self._clear_stats()

    def _detect_fps(self) -> int:
        """识别帧率上限：key_config 的 detect_fps，clamp 5..60，默认 12。"""
        try:
            fps = int(self.key_config.get("detect_fps", 12))
        except (TypeError, ValueError):
            fps = 12
        return max(5, min(60, fps))

    def _start_lkvm_capture(self) -> None:
        """切到 LKVM 共享内存：名称可填；留空则自动扫描活跃流（本机发布流优先）。

        读取本机发布线程的同一路流时走「直通」：直接消费发布线程最新 BGR 帧，
        不启读端轮询线程、不经共享内存回读（共享内存照常写给脚本/外部程序）。
        """
        self._stop_lkvm_reader()
        name = self.lkvm_name_edit.text().strip()
        pub_alive = (self._lkvm_pub_thread is not None
                     and self._lkvm_pub_thread.is_alive())
        own_pub = getattr(self, "_lkvm_pub_name", "") if pub_alive else ""
        if not name and own_pub:
            name = own_pub
            self.lkvm_name_edit.setText(name)
            self._log_script(f"[LKVM] 自动选择本机发布流 {name}")
        if not name:
            try:
                streams = discover_shm_streams(verify_active=True)
            except Exception as exc:
                self._log_script(f"[LKVM] 自动扫描失败：{exc}")
                streams = []
            if not streams:
                self._log_script("[LKVM] 未发现活跃的 LKVM v1 写入端，回退屏幕抓取")
                self._fallback_to_screen()
                return
            streams.sort(key=lambda s: (-int(s.get("seq", 0)), s.get("name", "")))
            name = streams[0]["name"]
            self.lkvm_name_edit.setText(name)
            self._log_script(f"[LKVM] 自动选择 {name}（共 {len(streams)} 个活跃流）")
        direct = bool(pub_alive and own_pub and name == own_pub)
        reader = None
        if direct:
            with self._lkvm_pub_lock:
                pst = dict(self._lkvm_pub_stats)
            info = {"width": int(pst.get("width") or 0),
                    "height": int(pst.get("height") or 0),
                    "fmt": "BGR", "seq": int(pst.get("seq") or 0)}
            self._log_script(
                f"[LKVM] 主程序使用本机发布直通读取 {name!r}（免共享内存回读）")
        else:
            self._log_script(
                f"[LKVM] 主程序只读取共享内存 {name!r}；如需发布采集卡画面，"
                "可在「发布LKVM」页启动，或单独运行 lkvm_publisher.py（共享内存名称需一致）。")
            try:
                reader = LkvmShmReader(name)
                info = reader.probe()
            except Exception as exc:
                if reader is not None:
                    try:
                        reader.close()
                    except Exception:
                        pass
                self._log_script(f"[LKVM] 打开 {name!r} 失败：{exc}")
                self._fallback_to_screen()
                return
        if self.window_capturer is not None:
            self.window_capturer.close()
            self.window_capturer = None
        if self.camera_capturer is not None:
            self.camera_capturer.close()
            self.camera_capturer = None
            self._camera_fail_at = 0.0
        self._window_client = None
        self._window_region_full = False
        self.capture_source = "lkvm"
        self._apply_draw_target("recognition", log=True)
        self._lkvm_reader = reader
        self._lkvm_direct_name = name if direct else ""
        self._lkvm_latest = None
        self._lkvm_error = ""
        self._lkvm_error_logged = ""
        self._lkvm_black_logged = False
        self._lkvm_black_flag = False
        self._lkvm_frame_size = None
        # 每次会话独立 Event：停止后不清除，旧线程不会被重新唤醒
        stop_event = threading.Event()
        self._lkvm_stop = stop_event
        if direct:
            self._lkvm_pub_last_consumed_seq = 0
            self._lkvm_thread = None
        else:
            self._lkvm_thread = threading.Thread(
                target=self._lkvm_loop, args=(reader, stop_event), daemon=True)
            self._lkvm_thread.start()
        self.region = None
        self._lkvm_frame_size = None
        if hasattr(self, "cam_region_row"):
            # 与采集卡一致：显示识别区域输入框，可在预览里拖框缩小
            self.cam_region_row.setVisible(True)
        self.display.set_recognition_region(None)
        self.display.set_sub_region_enabled(True)
        self.region_label.setText(
            f"LKVM：{name}（{info['width']}×{info['height']} "
            f"{info['fmt']}，seq={info['seq']}）{' · 本机直通' if direct else ''}")
        self._refresh_capture_label()
        # 记住本次选择了 LKVM 与共享内存名（下次启动按 source 恢复）
        self._save_capture_config()
        # 运行时切换：挂起上次 LKVM/采集卡的识别区域，等 _tick_lkvm 拿到首帧后
        # _accept_lkvm_frame 里自动调用 _apply_camera_restore 夹取恢复。
        # 启动恢复流程（_restore_last_session）已经在外部挂了 pending，这里
        # 只处理纯运行时切换的场景（_restoring_session=True 时 cfg 会被覆盖）。
        if not getattr(self, "_restoring_session", False):
            pending_rect = (self.capture_config.get("camera_rect")
                            if isinstance(self.capture_config.get("camera_rect"),
                                          (list, tuple)) else None)
            if pending_rect:
                self._pending_camera_restore = dict(self.capture_config)
        self._log_script(
            f"[LKVM] 已接入 {name}：{info['width']}×{info['height']} "
            f"{info['fmt']} seq={info['seq']}"
            + ("；已挂起上次识别区域待首帧恢复"
               if self._pending_camera_restore else ""))
        self._update_timer()

    def _lkvm_loop(self, reader, stop_event) -> None:
        last_seq = 0
        last_change = time.monotonic()
        name = str(getattr(reader, "name", "") or "")

        def _reopen(old_reader):
            """写端重建映射/头部时重新打开共享内存（最多 8 秒）。

            2026-12-20：OBS 插件（obs-lkvm）重建共享内存的瞬间会读到全 0 头
            （magic 不符）；以前直接当致命错误 → 抓取源从 LKVM 跳回屏幕且不再
            回来。这里改为先关闭旧映射重试打开，成功返回新 reader，失败 None。
            """
            try:
                old_reader.close()
            except Exception:
                pass
            t0 = time.monotonic()
            while (not stop_event.is_set()
                   and stop_event is getattr(self, "_lkvm_stop", None)):
                new_reader = None
                try:
                    new_reader = LkvmShmReader(name)
                    info = new_reader.probe()
                    if (stop_event.is_set()
                            or stop_event is not getattr(self, "_lkvm_stop", None)):
                        new_reader.close()
                        return None
                    self._log_script(
                        f"[LKVM] 已重新接入 {name}：{info.get('width')}×"
                        f"{info.get('height')} {info.get('fmt')} "
                        f"seq={info.get('seq')}（写端重建后自动重连，"
                        f"耗时 {time.monotonic() - t0:.1f}s）")
                    return new_reader
                except Exception:
                    if new_reader is not None:
                        try:
                            new_reader.close()
                        except Exception:
                            pass
                    if time.monotonic() - t0 > 8.0:
                        return None
                    time.sleep(0.25)
            return None

        try:
            while not stop_event.is_set():
                if (getattr(self, "_minimized", False)
                        and not bool(getattr(self, "script_runner", None) is not None
                                     and self.script_runner.running)):
                    # P3-H3：窗口最小化且未跑脚本时暂停抓帧与 BGR→RGB 转换，
                    # 同步刷新 last_change 避免恢复时误判 seq 停滞重连。
                    time.sleep(0.2)
                    last_change = time.monotonic()
                    continue
                try:
                    res = reader.read_bgr(wait_new=True, timeout=0.3,
                                          last_seq=last_seq, copy_payload=True)
                except Exception as exc:
                    if (stop_event.is_set()
                            or stop_event is not getattr(self, "_lkvm_stop", None)):
                        return
                    self._log_script(
                        f"[LKVM] 读取中断：{exc} → 8 秒内自动重连"
                        "（写端可能正在重建共享内存）")
                    new_reader = _reopen(reader)
                    if new_reader is None:
                        if (not stop_event.is_set()
                                and stop_event is getattr(self, "_lkvm_stop", None)):
                            self._lkvm_error = str(exc)
                        return
                    if (stop_event.is_set()
                            or stop_event is not getattr(self, "_lkvm_stop", None)):
                        new_reader.close()
                        return
                    reader = new_reader
                    self._lkvm_reader = reader
                    last_seq = 0
                    last_change = time.monotonic()
                    continue
                if res is None:
                    # read_bgr 单次超时只有 0.3s，跨调用在这里判断 seq 是否停滞
                    if time.monotonic() - last_change > 2.0:
                        if (stop_event.is_set()
                                or stop_event is not getattr(self, "_lkvm_stop", None)):
                            return
                        self._log_script(
                            f"[LKVM] seq 停滞超过 2 秒（seq={last_seq}）→ 自动重连")
                        new_reader = _reopen(reader)
                        if new_reader is None:
                            if (not stop_event.is_set()
                                    and stop_event is getattr(self, "_lkvm_stop", None)):
                                self._lkvm_error = (
                                    f"seq 停滞超过 2 秒（seq={last_seq}，"
                                    "独立发布端可能已停止/卡住，或采集卡无信号）")
                            return
                        if (stop_event.is_set()
                                or stop_event is not getattr(self, "_lkvm_stop", None)):
                            new_reader.close()
                            return
                        reader = new_reader
                        self._lkvm_reader = reader
                        last_seq = 0
                        last_change = time.monotonic()
                    continue
                last_seq = int(res[0])
                last_change = time.monotonic()
                # 已被停止或已被新会话替换：不再写入，交给新线程
                if (stop_event.is_set()
                        or stop_event is not getattr(self, "_lkvm_stop", None)):
                    return
                # 在读取线程里一次性 BGR→RGB：主线程/识别/预览共用，
                # 避免每帧在 UI 线程做 1080p 整帧拷贝。全黑检测用 16 抽 1。
                # 用 cv2.cvtColor 整帧翻转（1080p 约 2~3ms），比 numpy 负步长
                # 切片（约 10~14ms）快 4~5 倍，且不占 GIL。
                frame = cv2.cvtColor(res[3], cv2.COLOR_BGR2RGB)
                self._lkvm_black_flag = not bool(frame[::16, ::16].any())
                with self._lkvm_lock:
                    self._lkvm_latest = frame
        finally:
            # 读取端由本线程独占：退出时自己关闭映射。
            # 这样 UI 线程既不用 join，也不会在拷贝期间卸载共享内存。
            try:
                reader.close()
            except Exception:
                pass

    def _stop_lkvm_reader(self) -> None:
        """非阻塞停止 LKVM 读取：只置位并摘引用，不 join、不 close。

        读取线程在 finally 里自己关闭映射；避免 UI 线程被 join 卡住，也避免
        旧实现在线程仍拷贝时 close() 卸载共享内存导致的卡死/崩溃。
        Event 每次启动新建，停止后不再 clear，防止旧线程被重新唤醒。
        """
        ev = getattr(self, "_lkvm_stop", None)
        if ev is not None:
            ev.set()
        self._lkvm_thread = None
        self._lkvm_reader = None
        self._lkvm_direct_name = ""
        self._lkvm_pub_last_consumed_seq = 0
        with self._lkvm_lock:
            self._lkvm_latest = None
        self._lkvm_error = ""
        self._lkvm_error_logged = ""
        self._lkvm_black_logged = False
        self._lkvm_black_flag = False
        self._lkvm_frame_size = None

    def _tick_lkvm(self) -> bool:
        if self._lkvm_direct_name:
            return self._tick_lkvm_direct()
        err = self._lkvm_error
        if err:
            if err != self._lkvm_error_logged:
                self._lkvm_error_logged = err
                self._log_script(f"[LKVM] 读取中断：{err}")
                self._stop_lkvm_reader()
                self._fallback_to_screen()
            return False
        with self._lkvm_lock:
            frame = self._lkvm_latest
            self._lkvm_latest = None
        if frame is None:
            return False
        return self._accept_lkvm_frame(frame)

    def _tick_lkvm_direct(self) -> bool:
        """本机发布直通：直接消费发布线程最新 BGR 帧，不做共享内存回读。"""
        t = self._lkvm_pub_thread
        if t is None or not t.is_alive():
            self._log_script("[LKVM] 本机发布线程已停止，回退屏幕抓取")
            self._stop_lkvm_reader()
            self._fallback_to_screen()
            return False
        latest = self._lkvm_pub_latest
        if not latest:
            return False
        seq, bgr = latest
        if seq == self._lkvm_pub_last_consumed_seq:
            return False
        self._lkvm_pub_last_consumed_seq = seq
        frame = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        self._lkvm_black_flag = not bool(frame[::16, ::16].any())
        return self._accept_lkvm_frame(frame)

    def _accept_lkvm_frame(self, frame: np.ndarray) -> bool:
        """LKVM 帧（已是 RGB）送进预览/识别链路；直通与共享内存读共用。"""
        if getattr(self, "_lkvm_black_flag", False):
            if not self._lkvm_black_logged:
                self._lkvm_black_logged = True
                seq = getattr(self._lkvm_reader, "info", {}).get("seq", "?")
                self._log_script(
                    f"[LKVM] 读到全黑帧（seq={seq}）：发布端采集卡可能无信号/全黑，"
                    "或发布端是旧实例；请检查 HDMI 信号并重启发布端")
        else:
            self._lkvm_black_logged = False
        fw, fh = int(frame.shape[1]), int(frame.shape[0])
        size = (fw, fh)
        if self.region is None or getattr(self, "_lkvm_frame_size", None) != size:
            # 首帧/分辨率变化：识别区域初始化为整帧；之后用户的选区不再被覆盖
            self._lkvm_frame_size = size
            self.region = (0, 0, fw, fh)
            self.display.set_recognition_region(self.region)
            self._sync_cam_region_spins(0, 0, fw, fh)
            self.region_label.setText(
                f"LKVM 识别区域：整帧 {fw}×{fh}（可在预览里拖框缩小）")
        else:
            # 保留用户选区，只夹进当前帧范围
            rx, ry, rw, rh = (int(v) for v in self.region)
            nx = max(0, min(rx, max(0, fw - 16)))
            ny = max(0, min(ry, max(0, fh - 16)))
            nw = max(16, min(rw, fw - nx))
            nh = max(16, min(rh, fh - ny))
            if (nx, ny, nw, nh) != (rx, ry, rw, rh):
                self.region = (nx, ny, nw, nh)
                self.display.set_recognition_region(self.region)
                self._sync_cam_region_spins(nx, ny, nw, nh)
        # 启动恢复：首帧尺寸已知后，把上次的 LKVM 识别区域/小地图夹取恢复。
        # 必须先把首帧交给 self.frame，否则 _camera_frame_size() 还是 (0,0)，
        # 恢复函数会直接 return，导致上次画好的小地图区域丢失。
        pending = self._pending_camera_restore
        if pending:
            self._pending_camera_restore = None
            self.frame = frame
            self._apply_camera_restore(pending)
            self._log_restored_selection()
        self._push_frame(frame, bgr=False)
        return True

    def _scan_lkvm_streams(self) -> None:
        try:
            streams = discover_shm_streams(verify_active=True)
        except Exception as exc:
            self._log_script(f"[LKVM] 扫描失败：{exc}")
            return
        if not streams:
            self._log_script("[LKVM] 未发现活跃的 LKVM v1 写入端")
            return
        streams.sort(key=lambda s: (-int(s.get("seq", 0)), s.get("name", "")))
        own_pub = getattr(self, "_lkvm_pub_name", "") if (
            self._lkvm_pub_thread is not None and self._lkvm_pub_thread.is_alive()) else ""
        pick = streams[0]["name"]
        if own_pub:
            for s in streams:
                if s.get("name") == own_pub:
                    pick = own_pub
                    break
        self.lkvm_name_edit.setText(pick)
        brief = "；".join(
            f"{s['name']} {s['width']}x{s['height']} {s['fmt']} seq={s['seq']}"
            for s in streams[:8])
        self._log_script(f"[LKVM] 发现 {len(streams)} 个流：{brief}")

    def _set_lkvm_pub_stats(self, st: dict) -> None:
        with self._lkvm_pub_lock:
            self._lkvm_pub_stats = dict(st)

    def _start_lkvm_publish(self) -> None:
        if self._lkvm_pub_thread is not None and self._lkvm_pub_thread.is_alive():
            return
        name = ""
        if hasattr(self, "lkvm_pub_name_edit"):
            name = self.lkvm_pub_name_edit.text().strip()
        name = name or "LocalKVM_Frame_v1"
        try:
            name = normalize_name(name)
        except LkvmError as exc:
            self._log_script(f"[LKVM发布] 启动失败：{exc}")
            self.lkvm_pub_state_label.setText(f"状态：名称无效（{exc}）")
            return
        if hasattr(self, "lkvm_pub_name_edit"):
            self.lkvm_pub_name_edit.setText(name)
        # 发布线程独占采集卡：先关闭主程序自己打开的采集卡，避免设备占用冲突
        was_device_src = self.capture_source in ("camera", "lkvm")
        if self.camera_capturer is not None:
            self.camera_capturer.close()
            self.camera_capturer = None
            self._camera_fail_at = 0.0
        self._lkvm_pub_pending_attach = bool(was_device_src)
        self._lkvm_pub_stop = threading.Event()
        self._lkvm_pub_error_logged = False
        self._lkvm_pub_last_state = ""
        self._lkvm_pub_last_note = ""
        self._lkvm_pub_name = name
        self._lkvm_pub_latest = None
        self._lkvm_pub_last_consumed_seq = 0
        self._set_lkvm_pub_stats({
            "state": "starting", "error": "", "fps": 0.0,
            "grab_ms": 0.0, "conv_ms": 0.0, "pub_ms": 0.0,
            "width": 0, "height": 0, "name": name, "seq": 0, "note": "",
            "target_fps": self._current_lkvm_pub_fps()})
        self.lkvm_pub_name_edit.setEnabled(False)
        self.btn_lkvm_pub_start.setEnabled(False)
        self.btn_lkvm_pub_stop.setEnabled(True)
        self.lkvm_pub_state_label.setText("状态：启动中…")
        self.lkvm_pub_shm_label.setText(f"共享内存：{name}")
        self.lkvm_pub_note_label.setText("")
        self._lkvm_pub_thread = threading.Thread(
            target=self._lkvm_publish_loop, args=(name, self._lkvm_pub_stop),
            name="lkvm-publisher", daemon=True)
        self._lkvm_pub_thread.start()
        self._lkvm_pub_timer.start()
        self._log_script(f"[LKVM发布] 启动发布：{name}")
        self._save_capture_config()

    def _current_lkvm_pub_fps(self) -> int:
        """当前目标发布帧率：UM 活动消息期间最高 60fps，否则默认 30fps。"""
        now = time.monotonic()
        if (getattr(self, "_um_fps_boost", False)
                and now - getattr(self, "_um_last_frame_at", 0.0)
                <= UM_FPS_BOOST_TIMEOUT_S):
            return LKVM_PUB_FPS_MAX
        return LKVM_PUB_FPS_DEFAULT

    def _open_pub_camera(self, fps: int, stop_event: threading.Event):
        """按目标帧率打开采集卡（失败短暂重试，停止时立即放弃）。"""
        last_exc: Exception | None = None
        for _ in range(3):
            if stop_event.is_set():
                raise RuntimeError("已停止")
            try:
                return CameraCapturer(fps=int(fps))
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                time.sleep(0.25)
        raise last_exc if last_exc is not None else RuntimeError("打开采集卡失败")

    def _lkvm_publish_loop(self, name: str, stop_event: threading.Event) -> None:
        self._lower_pub_thread_priority()
        cap: CameraCapturer | None = None
        writer: LkvmShmWriter | None = None
        target_fps = self._current_lkvm_pub_fps()
        st = {"state": "starting", "error": "", "fps": 0.0, "grab_ms": 0.0,
              "conv_ms": 0.0, "pub_ms": 0.0, "width": 0, "height": 0,
              "name": name, "seq": 0, "note": "", "target_fps": target_fps}
        try:
            cap = self._open_pub_camera(target_fps, stop_event)
            info = cap.info() if hasattr(cap, "info") else {}
            if info:
                st["width"] = int(info.get("width", 0) or 0)
                st["height"] = int(info.get("height", 0) or 0)
            self._set_lkvm_pub_stats(dict(st))
            frames = 0
            acc = [0.0, 0.0, 0.0]
            fps_at = time.monotonic()
            seq = 0
            zero_since = None
            reopened = False         # 全黑帧重开标记
            last_black_at = 0.0      # 全黑检测限频（约 2Hz）
            last_pub_at = 0.0        # 发布限帧
            cam_fps = target_fps     # 当前采集卡协商的帧率
            while not stop_event.is_set():
                now_mono = time.monotonic()
                target_fps = self._current_lkvm_pub_fps()
                if target_fps != cam_fps:
                    # UM 开始/结束：动态切换采集卡帧率。先尝试在线重协商，
                    # 驱动不支持或上报不符时 close 后按新帧率重开采集卡。
                    got = 0.0
                    try:
                        got = cap.set_fps(target_fps)
                    except Exception:
                        got = 0.0
                    if got <= 0 or abs(got - target_fps) > 2.5:
                        try:
                            cap.close()
                        except Exception:
                            pass
                        cap = self._open_pub_camera(target_fps, stop_event)
                    cam_fps = target_fps
                    zero_since = None
                    reopened = False
                    st["target_fps"] = target_fps
                    self._set_lkvm_pub_stats(dict(st))
                    self._log_script(
                        f"[LKVM发布] UM 帧率切换：目标 {target_fps} fps")
                    continue
                t0 = time.perf_counter()
                # 直接取原生 BGR，省掉「翻 RGB 再转回 BGR」两次全帧转换
                frame = cap.grab_bgr()
                t1 = time.perf_counter()
                if frame is None:
                    time.sleep(0.001)
                    continue
                if frame.ndim != 3 or frame.shape[2] < 3:
                    continue
                h, w = frame.shape[:2]
                now_mono = time.monotonic()
                # 全黑帧保护：约 2Hz 抽样判断即可，不必每帧扫
                if now_mono - last_black_at >= 0.5:
                    last_black_at = now_mono
                    if int(frame[::8, ::8].max()) == 0:
                        if zero_since is None:
                            zero_since = now_mono
                        dark = now_mono - zero_since
                        if dark > 1.5 and not reopened:
                            reopened = True
                            st["note"] = "采集卡连续 1.5 秒输出全黑帧，已重开采集卡一次"
                            self._set_lkvm_pub_stats(dict(st))
                            try:
                                cap.close()
                            except Exception:
                                pass
                            time.sleep(0.3)
                            if stop_event.is_set():
                                break
                            cap = self._open_pub_camera(cam_fps, stop_event)
                            zero_since = time.monotonic()
                            continue
                        if dark > 4.0:
                            st["note"] = ("采集卡仍输出全黑帧：请检查 HDMI 信号源/线缆，"
                                          "或采集卡是否被其它程序占用")
                            self._set_lkvm_pub_stats(dict(st))
                            zero_since = None
                    else:
                        zero_since = None
                        reopened = False
                        if st.get("note"):
                            st["note"] = ""
                            self._set_lkvm_pub_stats(dict(st))
                # 限帧：相机实际帧率仍高于目标帧率时，只发布目标帧率的帧
                if target_fps > 0 and last_pub_at:
                    if now_mono - last_pub_at < 0.8 / float(target_fps):
                        continue
                if writer is None:
                    writer = LkvmShmWriter(name, max(1920, int(w)),
                                           max(1080, int(h)))
                    st.update(state="running", name=writer.name)
                    self._set_lkvm_pub_stats(dict(st))
                # 帧已是原生 BGR（grab_bgr），无需再做色彩转换
                bgr = frame if frame.shape[2] == 3 else frame[:, :, :3]
                t2 = time.perf_counter()
                seq = writer.publish_bgr(bgr)
                t3 = time.perf_counter()
                last_pub_at = time.monotonic()
                # 本机直通供主程序读取（只读共享，cv2 每帧返回新数组不会被改写）
                self._lkvm_pub_latest = (seq, bgr)
                acc[0] += t1 - t0
                acc[1] += t2 - t1
                acc[2] += t3 - t2
                frames += 1
                now = time.monotonic()
                if now - fps_at >= 1.0:
                    st.update(
                        fps=frames / (now - fps_at),
                        grab_ms=acc[0] * 1000.0 / frames,
                        conv_ms=acc[1] * 1000.0 / frames,
                        pub_ms=acc[2] * 1000.0 / frames,
                        width=w, height=h, seq=seq, target_fps=target_fps)
                    self._set_lkvm_pub_stats(dict(st))
                    frames = 0
                    acc = [0.0, 0.0, 0.0]
                    fps_at = now
        except Exception as exc:
            if not stop_event.is_set():
                st.update(state="error", error=str(exc))
                self._set_lkvm_pub_stats(dict(st))
        finally:
            # 先关共享内存写入端（头里 writer_pid 置 0），再释放采集卡
            self._lkvm_pub_latest = None
            if writer is not None:
                try:
                    writer.close()
                except Exception:
                    pass
            if cap is not None:
                try:
                    cap.close()
                except Exception:
                    pass
            # 若因异常退出，保留 state="error" 供界面定时刷新记录并提示，不被 stopped 覆盖
            if st.get("state") != "error":
                st.update(state="stopped")
            self._set_lkvm_pub_stats(dict(st))

    def _refresh_lkvm_publish_status(self) -> None:
        if not hasattr(self, "lkvm_pub_state_label"):
            return
        with self._lkvm_pub_lock:
            st = dict(self._lkvm_pub_stats)
        if not st:
            return
        name = st.get("name") or getattr(self, "_lkvm_pub_name", "") or ""
        state = st.get("state")
        note = st.get("note", "")
        if note and note != self._lkvm_pub_last_note:
            self.lkvm_pub_note_label.setText(note)
            self._log_script(f"[LKVM发布] {note}")
        elif not note and self._lkvm_pub_last_note:
            self.lkvm_pub_note_label.setText("")
        self._lkvm_pub_last_note = note
        if state == "error":
            err = st.get("error") or "未知错误"
            if not self._lkvm_pub_error_logged:
                self._lkvm_pub_error_logged = True
                self._log_script(f"[LKVM发布] 发布失败：{err}")
            self._stop_lkvm_publish()
            self.lkvm_pub_state_label.setText(f"状态：已停止（错误：{err}）")
            return
        if state == "stopped":
            if self._lkvm_pub_thread is not None:
                self._stop_lkvm_publish()
            elif not self.lkvm_pub_state_label.text().startswith("状态：已停止（错误"):
                self.lkvm_pub_state_label.setText("状态：已停止")
            return
        if state == "starting":
            self.lkvm_pub_state_label.setText("状态：等待采集卡首帧…")
            return
        if state == "running":
            self.lkvm_pub_state_label.setText("状态：发布中")
            target_fps = self._current_lkvm_pub_fps()
            boost_txt = " · UM加速" if target_fps >= LKVM_PUB_FPS_MAX else ""
            self.lkvm_pub_fps_label.setText(
                f"帧率：{st.get('fps', 0.0):.1f} fps（实际发布，目标 "
                f"{target_fps} fps{boost_txt}）")
            self.lkvm_pub_size_label.setText(
                f"尺寸：{st.get('width', 0)}×{st.get('height', 0)}")
            self.lkvm_pub_cost_label.setText(
                f"耗时：取帧 {st.get('grab_ms', 0.0):.1f} ms · "
                f"转换 {st.get('conv_ms', 0.0):.2f} ms · "
                f"写共享内存 {st.get('pub_ms', 0.0):.2f} ms")
            self.lkvm_pub_shm_label.setText(
                f"共享内存：{name}（seq={st.get('seq', 0)}）")
            if self._lkvm_pub_last_state != "running":
                self._log_script(
                    f"[LKVM发布] 开始发布到 {name}"
                    f"（{st.get('width')}×{st.get('height')} BGR）")
            self._lkvm_pub_last_state = "running"
            if self._lkvm_pub_pending_attach:
                self._lkvm_pub_pending_attach = False
                self._log_script(
                    f"[LKVM发布] 主程序切到「LKVM 共享内存」{name!r} 读取自己发布的画面")
                self._set_capture_mode_silent("lkvm")
                if hasattr(self, "lkvm_name_edit"):
                    self.lkvm_name_edit.setText(name)
                self._start_lkvm_capture()

    def _stop_lkvm_publish(self, reason: str = "", closing: bool = False) -> None:
        is_closing = bool(closing or getattr(self, "_closing", False))
        self._lkvm_pub_stop.set()
        t = self._lkvm_pub_thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0 if is_closing else 0.4)
        self._lkvm_pub_latest = None
        self._lkvm_pub_pending_attach = False
        if t is not None and t.is_alive():
            if is_closing:
                if hasattr(self, "_lkvm_pub_timer"):
                    self._lkvm_pub_timer.stop()
                self._lkvm_pub_thread = None
                return
            # 采集卡阻塞尚未完全退出：先保持按钮禁用与定时器轮询，防止并发开启第二个发布端
            if hasattr(self, "btn_lkvm_pub_start"):
                self.btn_lkvm_pub_start.setEnabled(False)
                self.btn_lkvm_pub_stop.setEnabled(False)
                self.lkvm_pub_state_label.setText("状态：正在停止…")
            if hasattr(self, "_lkvm_pub_timer") and not self._lkvm_pub_timer.isActive():
                self._lkvm_pub_timer.start(300)
            return
        self._lkvm_pub_thread = None
        if hasattr(self, "_lkvm_pub_timer"):
            self._lkvm_pub_timer.stop()
        if hasattr(self, "lkvm_pub_name_edit"):
            self.lkvm_pub_name_edit.setEnabled(True)
        if hasattr(self, "btn_lkvm_pub_start"):
            self.btn_lkvm_pub_start.setEnabled(True)
            self.btn_lkvm_pub_stop.setEnabled(False)
            if not self.lkvm_pub_state_label.text().startswith("状态：已停止（错误"):
                self.lkvm_pub_state_label.setText("状态：已停止")
            self.lkvm_pub_fps_label.setText("帧率：—（实际发布速率）")
            self.lkvm_pub_size_label.setText("尺寸：—")
            self.lkvm_pub_cost_label.setText("耗时：—")
            self.lkvm_pub_shm_label.setText("共享内存：—")
            self.lkvm_pub_note_label.setText("")
        self._lkvm_pub_last_state = ""
        # 主程序正在读本机发布的这一路流（共享内存读端或本机直通）：停发后回退屏幕抓取
        reading_own = (self.capture_source == "lkvm"
                       and hasattr(self, "lkvm_name_edit")
                       and self.lkvm_name_edit.text().strip()
                       == getattr(self, "_lkvm_pub_name", "")
                       and (self._lkvm_reader is not None
                            or bool(getattr(self, "_lkvm_direct_name", ""))))
        if reading_own:
            self._fallback_to_screen()
        if reason:
            self._log_script(f"[LKVM发布] 已停止：{reason}")

    def _tick_camera(self) -> bool:
        """采集卡抓一帧推给预览；读帧失败限频记日志，不重复刷屏。"""
        cap = self.camera_capturer
        if cap is None:
            return False
        try:
            frame = cap.grab()
        except Exception as exc:
            now = time.monotonic()
            if now - self._camera_fail_at > 2.0:
                self._camera_fail_at = now
                self.statusBar().showMessage(f"采集卡读帧失败：{exc}")
                self._log_script(f"[采集卡] 读帧失败：{exc}")
            return False
        self._push_frame(frame)
        return True

    def _sync_zones_to_display(self) -> None:
        """把已算好的子区域重新推给预览组件（图像就绪后可正常夹取/绘制）。"""
        for name, rect in self.zones.items():
            if rect:
                self.display.set_zone(name, rect)

    # ------------------------------------------------------------------ #
    # 模型
    # ------------------------------------------------------------------ #
    def _preselect_model(self) -> None:
        # 优先恢复上次选择的模型；文件已被移动/删除时回退到默认候选
        saved = str(self.capture_config.get("model_path") or "")
        if saved and os.path.isfile(saved):
            self.model_path = saved
            self.model_edit.setText(saved)
            self.model_status.setText(
                f"模型：已选择 {os.path.basename(saved)}（上次使用，首次识别时加载）")
            return
        if saved:
            self._log_script(f"[模型] 上次的模型已不存在：{saved}（改用默认模型）")
        candidates = default_model_candidates()
        if candidates:
            self.model_path = candidates[0]
            self.model_edit.setText(self.model_path)
            self.model_status.setText(f"模型：已选择 {os.path.basename(self.model_path)}（首次识别时加载）")
        else:
            self.model_status.setText(
                "模型：未加载。请点「选择模型…」指定 .pt / .onnx，"
                "或将 yolov8n.pt 放到 outputs/models/ 后点「默认」。"
            )

    def _choose_model(self) -> None:
        dirs = resource_dirs("models")
        start = dirs[0] if dirs else os.getcwd()
        path, _ = QFileDialog.getOpenFileName(
            self, "选择 YOLO 模型", start,
            "模型 (*.pt *.onnx *.engine);;所有文件 (*.*)",
        )
        if not path:
            return
        self.model_path = path
        self.model_edit.setText(path)
        self.model_status.setText(f"模型：已选择 {os.path.basename(path)}（首次识别时加载）")
        self._save_capture_config()

    def _choose_default_model(self) -> None:
        candidates = default_model_candidates()
        if candidates:
            self.model_path = candidates[0]
        else:
            self.model_path = resource("models", "yolov8n.pt")
            os.makedirs(os.path.dirname(self.model_path), exist_ok=True)
        self.model_edit.setText(self.model_path)
        self.model_status.setText(
            f"模型：{os.path.basename(self.model_path)}（若文件不存在，ultralytics 会尝试联网下载）"
        )
        self._save_capture_config()

    # ------------------------------------------------------------------ #
    # 识别
    # ------------------------------------------------------------------ #
    def _detect_now(self) -> None:
        self._request_detect(manual=True)

    def _on_auto_toggled(self, checked: bool) -> None:
        """自动识别开关：开启后立刻识别一帧，之后由预览定时器持续驱动。"""
        if not checked:
            self.statusBar().showMessage("实时识别已关闭，改为按需识别")
            return
        if self.region is None:
            self.statusBar().showMessage("实时识别已开启：框选区域后会自动开始")
            return
        self.statusBar().showMessage("实时识别已开启")
        self._maybe_auto_detect()

    def _maybe_auto_detect(self) -> None:
        if not self.detect_auto_check.isChecked():
            return
        # 最小化/冻结时不做无意义的空转；还原后会由定时器自动恢复
        if self.isMinimized() or self.frozen:
            return
        if self.frame is None or self.region is None:
            return
        self._request_detect(manual=False)

    def _request_detect(self, manual: bool) -> None:
        if self.frame is None:
            if manual:
                QMessageBox.information(
                    self, "没有可识别的画面",
                    "请先在屏幕上框选识别区域。",
                )
            return
        if not self.model_path:
            if manual:
                QMessageBox.information(
                    self, "需要模型",
                    "尚未加载 YOLO 模型。\n\n"
                    "请点击「选择模型…」指定本地 .pt / .onnx 文件，\n"
                    "或把 yolov8n.pt 放到 outputs/models/ 后点击「默认」。\n\n"
                    "界面其它功能（框选、预览、脚本）不受影响。",
                )
            else:
                self.summary_label.setText("实时识别未启动：未加载模型")
            return
        if self._busy:
            return
        now = time.monotonic()
        # 采集卡/LKVM 靠 _busy 自限（推理未完成就丢帧），不再额外压到 detect_fps：
        # 实测推理 ~15ms，原本可达 ~60FPS；detect_fps 只作为屏幕/窗口节拍与下限目标。
        # 手动点按不受任何节流限制。
        self._busy = True
        self._req_id += 1
        self._latest_req = self._req_id
        frame = self.frame
        image_size = [int(frame.shape[1]), int(frame.shape[0])]
        if self.capture_source in ("camera", "lkvm"):
            # 采集卡/LKVM：只裁剪识别区域送检；outer 用整帧，让检测框偏移回整帧坐标
            outer_screen = [0, 0, image_size[0], image_size[1]]
        else:
            rect = self._outer_screen_rect()
            outer_screen = list(rect) if rect else None
        meta = {
            "source": self.capture_source if self.capture_source in ("camera", "lkvm") else "screen",
            "region": outer_screen,
            "outer": outer_screen,
            "image_size": image_size,
            "zone_rects": {},
            "reason": "",
            "generation": int(getattr(self, "_map_generation", 0)),
            "capture_ts": float(getattr(self, "_frame_capture_ts", 0.0) or time.time()),
            "realme_cv": {
                "realme_id": str(self.key_config.get("realme_id") or "Sakalili"),
                "realme_class": str(self.realme_class or "realme").lower().rstrip("*"),
                "star_enabled": bool(self.key_config.get("realme_star_enabled", True)),
                "hat_enabled": bool(self.key_config.get("realme_hat_enabled", True)),
                "hat_hsv": list(self.key_config.get("realme_hat_hsv") or []),
                "app_dir": app_dir(),
            },
        }
        jobs = self._build_zone_jobs()
        meta["zone_rects"] = {j["zone"]: list(j["rect"]) for j in jobs}
        if not jobs:
            meta["reason"] = "还没有外层画面：不做识别"
            self._log_no_zones_once()
        self._last_submit_at = now
        self.detect_worker.submit(
            self._req_id, self.model_path, jobs,
            DEFAULT_CONF, DEFAULT_IOU, meta,
        )

    def _on_model_loaded(self, path: str) -> None:
        self.model_status.setText(
            f"模型：已加载 {os.path.basename(path)} · 设备 {self._infer_device_label()}")
        # P3-B2: 若模型含 realme_l / realme_m / realme_r 朝向类，高亮提示当前后缀→朝向映射供核对
        try:
            names = [str(v).strip().lower()
                     for v in (getattr(self.detect_worker._detector, "names", None) or {}).values()]
            if any(n.endswith(("_l", "_m", "_r")) and "realme" in n for n in names):
                fl = str(self.key_config.get("realme_facing_l") or "left")
                fm = str(self.key_config.get("realme_facing_m") or "right")
                fr = str(self.key_config.get("realme_facing_r") or "middle")
                self._log_script(
                    f"[模型·朝向核对] 检测到朝向后缀类，当前映射：_l→{fl} / _m→{fm} / _r→{fr}"
                    "（如与数据集标注不同请在界面修改）")
        except Exception:
            pass

    def _final_realme_display_det(self):
        """读取挂机脚本最终采用的主角色框（优先 SHM，回退 JSON）；过期或无效时不显示。"""
        path = os.path.join(app_dir(), "realme_final_selection.json")
        data = None
        try:
            from . import shm_ipc as _shm_ipc
            got = _shm_ipc.read_channel(
                path, last_seq=getattr(self, "_final_realme_shm_seq", None))
            if got is not None:
                seq, got_data = got
                if got_data is _shm_ipc.UNCHANGED:
                    data = getattr(self, "_final_realme_shm_data", None)
                elif isinstance(got_data, dict):
                    self._final_realme_shm_seq = seq
                    self._final_realme_shm_data = got_data
                    data = got_data
                if isinstance(data, dict):
                    age = time.time() - float(data.get("ts") or 0.0)
                    if age > 0.8 or age < -2.0:
                        return None
                else:
                    return None
        except Exception:
            data = None
        try:
            if data is None:
                st = os.stat(path)
                age = time.time() - st.st_mtime
                if age > 0.8 or age < -2.0:
                    return None
                key = (st.st_mtime_ns, st.st_size)
                if key == getattr(self, "_final_realme_file_key", None):
                    data = getattr(self, "_final_realme_file_data", None)
                else:
                    with open(path, "r", encoding="utf-8") as fh:
                        data = json.load(fh)
                    self._final_realme_file_key = key
                    self._final_realme_file_data = data
            if not isinstance(data, dict):
                return None
            box = data.get("xyxy")
            if not isinstance(box, (list, tuple)) or len(box) != 4:
                return None
            x1, y1, x2, y2 = (float(v) for v in box)
            if x2 - x1 < 2.0 or y2 - y1 < 2.0:
                return None
            fac = str(data.get("facing") or "").strip().lower()
            return {
                "cls_id": -100, "name": "主角色",
                "conf": float(data.get("conf") or 0.0),
                "xyxy": (x1, y1, x2, y2), "zone": "final",
                "display_label": "主角色", "color": "#00ff88",
                # 脚本实际攻击朝向（硬件按键/朝向仲裁），预览攻击范围直接跟随
                "facing": fac if fac in ("left", "right", "middle") else None,
            }
        except (OSError, ValueError, TypeError, KeyError):
            return None

    def _on_detected(self, req_id: int, detections: list, speed: dict) -> None:
        if getattr(self, "_closing", False):
            return
        if req_id != self._latest_req:
            return
        # 区域已被清除后到达的旧结果：不要画到空白预览，也不要留在脚本通道里
        if self.region is None:
            publish_empty("区域已清除，丢弃迟到的识别结果")
            return
        payload = [
            {
                "cls_id": d.cls_id, "name": d.name, "conf": d.conf,
                # 分域结果已换算回外层预览图的局部坐标
                "xyxy": d.display_xyxy or d.xyxy,
                "zone": d.zone,
            }
            for d in detections
        ]
        now = time.monotonic()
        hold_ms = int(self.key_config.get("preview_hold_ms", 250))
        rname = str(self.key_config.get("realme_class", "realme")).lower().rstrip("*")
        final_realme = self._final_realme_display_det()
        # 脚本回显了最终主角色框时才隐藏原始 realme YOLO 框；回显缺失/过期时
        # 保留原始框，保证脚本开启的全过程都能在预览上看到主角色。
        for d in payload:
            if str(d.get("name", "")).lower().startswith(rname):
                d["hidden"] = final_realme is not None
        # realme 放大区（outer_zoom）优先：与 zoom 框高度重叠的 outer realme 框
        # 隐藏，预览只显示更高分辨率的 zoom 框（脚本侧 _outer_class_dets 同样去重）。
        zoom_reals = [d for d in payload
                      if str(d.get("zone")) == "outer_zoom"
                      and str(d.get("name", "")).lower().startswith(rname)]
        if zoom_reals:
            for d in payload:
                if (str(d.get("name", "")).lower().startswith(rname)
                        and str(d.get("zone")) != "outer_zoom"
                        and any(_rect_iou(d["xyxy"], z["xyxy"]) > 0.25
                                for z in zoom_reals)):
                    d["hidden"] = True
        # 前缀匹配：模型把主角色拆成 realme_l/r/m 后仍能统计（旧模型只有 realme）
        reals = [d for d in payload
                 if str(d.get("name", "")).lower().startswith(rname)]
        # 记录 outer 块（非放大区）最近一次 realme 高置信命中，供 zoom 跳过判定
        outer_reals = [d for d in reals
                       if str(d.get("zone") or "") != "outer_zoom"]
        if outer_reals:
            ob = max(outer_reals, key=lambda d: float(d.get("conf") or 0.0))
            self._realme_outer_last = {
                "conf": float(ob.get("conf") or 0.0), "t": now}
        self._realme_total += 1
        hold_add = None
        if reals:
            best = max(reals, key=lambda d: float(d.get("conf") or 0.0))
            self._realme_last = {"det": dict(best), "t": now}
            self._realme_seen += 1
            conf = float(best.get("conf") or 0.0)
            self._realme_conf_sum += conf
            self._realme_conf_min = min(self._realme_conf_min, conf)
            self._realme_conf_max = max(self._realme_conf_max, conf)
            if conf < 0.35:
                self._realme_low += 1
            x1, y1, x2, y2 = (float(v) for v in best["xyxy"])
            cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
            if self._realme_center is not None:
                jx, jy = self._realme_jitter
                self._realme_jitter = (
                    max(jx, abs(cx - self._realme_center[0])),
                    max(jy, abs(cy - self._realme_center[1])))
            self._realme_center = (cx, cy)
            self._realme_miss_run = 0
            # 贴边提示：识别区域裁得紧时，realme 跨边界会时有时无
            rh = float(self.region[3]) if self.region else 0.0
            if rh > 0 and (y1 <= 2.0 or y2 >= rh - 2.0):
                if now - self._realme_edge_log_at >= 5.0:
                    self._realme_edge_log_at = now
                    side = "上" if y1 <= 2.0 else "下"
                    self._log_verbose(
                        f"[预览] realme 框贴住识别区域{side}边缘"
                        f"（y1={y1:.0f}, y2={y2:.0f}, 区域高={rh:.0f}）；"
                        "如频繁丢失请扩大识别区域")
        else:
            self._realme_miss_run += 1
            self._realme_miss_max = max(self._realme_miss_max,
                                        self._realme_miss_run)
            last = self._realme_last
            if (hold_ms > 0 and last is not None
                    and (now - last["t"]) * 1000.0 <= hold_ms):
                hold_add = dict(last["det"])
                hold_add["held"] = True
                self._realme_hold_n += 1
                if now - self._realme_hold_log_at >= 2.0:
                    self._realme_hold_log_at = now
                    self._log_verbose(
                        f"[预览] realme 本帧未检出，短时保持上一次框"
                        f"（{int((now - last['t']) * 1000)}ms ≤ {hold_ms}ms）")
        show_payload = payload + [hold_add] if hold_add is not None else list(payload)
        if final_realme is not None:
            show_payload.append(final_realme)
        # _last_payload 也包含 hold_add（realme 短时保持框），
        # 这样 _refresh_patrol_overlay 在 realme 未检出的短暂窗口还能画寻怪范围
        if hold_add is not None:
            self._last_payload = list(payload) + [hold_add]
        else:
            self._last_payload = list(payload)
        self._last_show_payload = show_payload
        # 省电（暂停预览）时跳过所有检测框与范围重绘；未暂停时合并为单次 update()
        if not self._is_preview_paused():
            self.display.set_detections(show_payload, repaint=False)
            self._refresh_attack_overlay(
                final_realme=final_realme, _final_given=True, repaint=False)
            self._refresh_patrol_overlay(
                final_realme=final_realme, _final_given=True, repaint=False)
            self.display.update()
        # 10 秒统计：检出比例 / 置信度 / 中心跳幅 / 最大连续丢帧
        if now - self._realme_stat_at >= 10.0:
            total = self._realme_total
            ratio = (self._realme_seen / total * 100.0) if total else 0.0
            if self._realme_seen:
                cmin = self._realme_conf_min
                avg = self._realme_conf_sum / self._realme_seen
                cmax = self._realme_conf_max
            else:
                cmin = avg = cmax = 0.0
            self._log_verbose(
                f"[预览] realme 10s 统计：检出 {self._realme_seen}/{total}"
                f"（{ratio:.0f}%），conf min/avg/max="
                f"{cmin:.2f}/{avg:.2f}/{cmax:.2f}，"
                f"低置信(<0.35)={self._realme_low} 次，"
                f"中心最大跳幅 dx={self._realme_jitter[0]:.1f}px "
                f"dy={self._realme_jitter[1]:.1f}px，"
                f"最大连续丢帧={self._realme_miss_max}，"
                f"短时保持={self._realme_hold_n} 次（hold={hold_ms}ms）")
            self._realme_stat_at = now
            self._realme_total = 0
            self._realme_seen = 0
            self._realme_conf_sum = 0.0
            self._realme_conf_min = 1.0
            self._realme_conf_max = 0.0
            self._realme_low = 0
            self._realme_jitter = (0.0, 0.0)
            self._realme_miss_max = 0
            self._realme_hold_n = 0
        stats = summarize(detections)
        # 统计表刷新限到 ~4Hz：60FPS 下每帧重建表格会长期占用主线程。
        if now - getattr(self, "_stats_fill_at", 0.0) >= 0.25:
            self._stats_fill_at = now
            self._fill_stats(stats, len(detections), speed)
        self._record_detect_fps(speed)

    def _record_detect_fps(self, speed: dict) -> None:
        """10 秒窗口统计实际识别 FPS；每 ≥10s 输出一条瓶颈结论。"""
        now = time.monotonic()
        win = self._fps_win
        win.append(now)
        cutoff = now - 10.0
        while win and win[0] < cutoff:
            win.pop(0)
        # 启动宽限：模型懒加载 + 首帧冷启动可能占满 5~6 秒，
        # 这段窗口不参与 FPS 结论，避免误报“推理跟不上”。
        if now - self._fps_start_at < 15.0:
            return
        if now - self._fps_log_at < 10.0:
            return
        self._fps_log_at = now
        cfg = self._detect_fps()
        if len(win) >= 2 and win[-1] > win[0]:
            actual = (len(win) - 1) / (win[-1] - win[0])
        else:
            actual = 0.0
        try:
            infer = float(speed.get("infer_ms", 0.0) or 0.0)
        except (TypeError, ValueError):
            infer = 0.0
        line = (f"[识别] 实际 {actual:.1f} FPS（目标≥{cfg}，"
                f"推理 {infer:.1f}ms）")
        if actual < cfg * 0.8:
            self._log_script(line + "，推理跟不上（瓶颈=GPU/模型）")
        else:
            self._log_verbose(line)

    def _is_preview_paused(self) -> bool:
        chk = getattr(self, "preview_pause_check", None)
        return bool(chk is not None and chk.isChecked())

    def _on_preview_pause_toggled(self, checked: bool) -> None:
        """取消勾选省电模式时立即补刷一次最新画面与叠加框。"""
        if checked or not hasattr(self, "display"):
            return
        frame = getattr(self, "frame", None)
        if frame is not None:
            self._display_paint_at = time.monotonic()
            self.display.set_frame(frame, bgr=False)
            self._apply_preview_region_lock()
        last_show = getattr(self, "_last_show_payload", None)
        if last_show is not None:
            self.display.set_detections(last_show, repaint=False)
        self._refresh_attack_overlay(repaint=False)
        self._refresh_patrol_overlay(repaint=False)
        self.display.update()

    def _refresh_attack_overlay(self, final_realme=None, *, _final_given: bool = False, repaint: bool = True) -> None:
        """按 realme 框 + 实时朝向 + 上/下/前方像素，在预览图上画攻击范围。

        朝向优先取脚本回显的最终主角色框（realme_final_selection.json 的
        facing，即脚本攻击判定实际使用的朝向）；回显缺失时才退回模型类名
        后缀（realme_l/r/m）→ key_config 映射。
        群攻开启时为左右对称矩形（AOE 本身不跟随朝向）。
        """
        rng = self._attack_range
        up = float(rng.get("up", 0))
        down = float(rng.get("down", 0))
        forward = float(rng.get("forward", 0))
        behind = 40.0
        # 群攻开启时：按方向选项决定只向前方（跟随朝向）或左右对称
        grp_on = bool(getattr(self, "group_attack_check", None)
                      and self.group_attack_check.isChecked())
        grp_dir = (
            str(self.group_attack_dir_combo.currentData() or "both").strip().lower()
            if hasattr(self, "group_attack_dir_combo")
            else str(self.key_config.get("group_attack_direction") or "both").strip().lower())
        if grp_on and hasattr(self, "group_range_spin"):
            grp_range = float(self.group_range_spin.value())
            if grp_dir == "forward":
                forward = grp_range
                lateral = None
            else:
                lateral = grp_range
        else:
            lateral = None

        rects = []
        name = str(self.realme_class or "realme").lower().rstrip("*")

        def _append(cx: float, cy: float, facing: str) -> None:
            if lateral is not None:
                # 群攻 AOE：中心左右对称
                rects.append((cx - lateral, cy - up,
                              max(1.0, 2 * lateral), max(1.0, up + down)))
            elif facing == "left":
                rects.append((cx - forward, cy - up,
                              max(1.0, forward + behind),
                              max(1.0, up + down)))
            else:  # right / default
                rects.append((cx - behind, cy - up,
                              max(1.0, forward + behind),
                              max(1.0, up + down)))

        def _facing_for_det(det_name: str) -> str:
            """从 det 名字里推断朝向（'left' / 'right' / 默认朝右）。"""
            # 只认最后一个下划线后的后缀（与脚本一致，允许 l1 / r2 这类写法）
            _head, sep, tail = det_name.rpartition("_")
            if not sep or not tail or tail[0] not in ("l", "m", "r"):
                return "right"  # 无后缀或未知后缀 → 默认朝右
            cfg_key = "realme_facing_" + tail[0]
            cfg_val = str(self.key_config.get(cfg_key, "none") or "none").strip().lower()
            if cfg_val in ("left", "right"):
                return cfg_val
            # middle / none / 未知 → 默认朝右
            return "right"

        # 首选：脚本最终主角色框 + 脚本攻击朝向，保证预览与实际攻击同向
        final = final_realme if _final_given else self._final_realme_display_det()
        if final is not None:
            fx1, fy1, fx2, fy2 = (float(v) for v in final["xyxy"])
            fac = str(final.get("facing") or "")
            if fac not in ("left", "right"):
                # 脚本本帧没给出朝向：退回离最终框最近的 realme det 后缀映射
                best = None
                best_d = None
                fcx, fcy = (fx1 + fx2) / 2.0, (fy1 + fy2) / 2.0
                for det in getattr(self, "_last_payload", ()):
                    det_name = str(det.get("name", "")).lower()
                    if not det_name.startswith(name):
                        continue
                    dx1, dy1, dx2, dy2 = (float(v) for v in det.get("xyxy", (0, 0, 0, 0)))
                    d = (abs((dx1 + dx2) / 2.0 - fcx) + abs((dy1 + dy2) / 2.0 - fcy))
                    if best_d is None or d < best_d:
                        best_d = d
                        best = det_name
                fac = _facing_for_det(best) if best else "right"
            _append((fx1 + fx2) / 2.0, (fy1 + fy2) / 2.0, fac)
            self.display.set_attack_rects(rects, repaint=repaint)
            return

        for det in getattr(self, "_last_payload", ()):
            det_name = str(det.get("name", "")).lower()
            if not det_name.startswith(name):
                continue
            x1, y1, x2, y2 = det.get("xyxy", (0, 0, 0, 0))
            _append((x1 + x2) / 2.0, (y1 + y2) / 2.0, _facing_for_det(det_name))
        self.display.set_attack_rects(rects, repaint=repaint)

    def _on_detect_failed(self, message: str) -> None:
        self._clear_stats()
        first_line = message.splitlines()[0] if message else "识别失败"
        self.summary_label.setText(f"识别失败：{first_line}")
        self.statusBar().showMessage(first_line)
        # 同一错误只弹一次窗，避免自动识别时反复打扰
        if message in self._shown_errors:
            return
        self._shown_errors.add(message)
        self.detect_auto_check.setChecked(False)
        QMessageBox.warning(self, "识别不可用", message)

    def _regions_locked(self) -> bool:
        """挂机脚本运行中或键盘转发启用时，识别区与小地图不允许再改动。"""
        running = bool(getattr(self, "script_runner", None)
                       and self.script_runner.running)
        forwarding = bool(getattr(self, "forward_check", None)
                          and self.forward_check.isChecked())
        return running or forwarding

    def _update_region_edit_lock(self) -> None:
        """按 挂机运行 / 键盘转发 状态锁定或解锁识别区与小地图编辑。"""
        if not hasattr(self, "display"):
            return
        locked = self._regions_locked()
        self.display.set_region_edit_enabled(not locked)
        for name in ("btn_select", "draw_target_combo", "btn_cam_full",
                     "cam_x_spin", "cam_y_spin", "cam_w_spin", "cam_h_spin"):
            w = getattr(self, name, None)
            if w is not None:
                w.setEnabled(not locked)
        if locked and not getattr(self, "_region_lock_logged", False):
            self._region_lock_logged = True
            self._log_script("[区域] 挂机/键盘转发中：识别区与小地图已锁定，停止后才能修改")
        elif not locked and getattr(self, "_region_lock_logged", False):
            self._region_lock_logged = False
            self._log_script("[区域] 已停止挂机/转发：识别区与小地图恢复可编辑")

    # ------------------------------------------------------------------ #
    # 脚本桥接（TCP NDJSON 服务）
    # ------------------------------------------------------------------ #
    def _set_ugp1_status(self, text: str) -> None:
        self.ugp1_status_label.setText(f"状态：{text}")

    def _update_ugp1_buttons(self) -> None:
        listening = bool(self.ugp1.running)
        enabled = self._bridge_enabled()
        self.btn_ugp1_listen.setEnabled(enabled and not listening)
        self.btn_ugp1_stop.setEnabled(listening)

    def _stop_ugp1_if_active(self, reason: str) -> None:
        if self.ugp1.running or self.ugp1.state != "disconnected":
            self._ugp1_mute_notify = True     # 停止脚本 / F12 是主动停止
            try:
                self.ugp1.stop(reason)
            finally:
                self._ugp1_mute_notify = False
            self._update_ugp1_buttons()

    def _bridge_esc_region(self):
        """ESC 后点击的安全落点区：识别区 ∩ 目标窗口客户区（桌面绝对坐标）。

        与脚本侧 _ptr_region 口径一致：识别区屏幕坐标直接用，camera/lkvm 帧
        坐标按 frame_size 换算；两种候选都取不到时退回客户区内缩。
        """
        rect = self._bridge_target_rect()
        if rect is None:
            return None
        try:
            left, top, width, height = (float(v) for v in rect[:4])
            margin = float(self.key_config.get(
                "bridge_esc_click_region_margin_px", 8.0))
        except (TypeError, ValueError):
            return None
        cl, ct = left + margin, top + margin
        cr, cb = left + width - margin, top + height - margin
        if cr <= cl or cb <= ct:
            cl, ct, cr, cb = left + 1, top + 1, left + width - 1, top + height - 1
        region = [cl, ct, cr, cb]
        try:
            raw = self._outer_screen_rect()
            if raw is not None and len(raw) >= 4:
                rx, ry, rw, rh = (float(v) for v in raw[:4])
                if rw > 4 and rh > 4:
                    cands = [(rx, ry, rx + rw, ry + rh)]      # 屏幕坐标口径
                    fs = getattr(self.ugp1, "_frame_size_cache", None)
                    if fs:
                        try:
                            fw, fh = float(fs[0]), float(fs[1])
                            if fw > 1 and fh > 1:
                                # 帧坐标口径：按画面尺寸换算到客户区
                                cands.append((left + rx * width / fw,
                                              top + ry * height / fh,
                                              left + (rx + rw) * width / fw,
                                              top + (ry + rh) * height / fh))
                        except (TypeError, ValueError):
                            pass
                    for box in cands:
                        x1, y1 = max(box[0], cl), max(box[1], ct)
                        x2, y2 = min(box[2], cr), min(box[3], cb)
                        if x2 - x1 > 12 and y2 - y1 > 12:
                            region = [x1, y1, x2, y2]
                            break
        except Exception:
            pass
        return region

    def _connect_ugp1(self, *, main_forward: bool | None = None) -> None:
        if not self._bridge_enabled():
            self._log_script("[桥接] 未勾选「启用脚本桥接」，不启动监听")
            self._update_ugp1_buttons()
            return
        if self.ugp1.running:
            return
        self._save_key_config_now()
        self.ugp1.set_gain(self.ugp1_gain_spin.value(), log=False)
        host = self.ugp1_host_edit.text().strip() or BRIDGE_DEFAULT_HOST
        port = int(self.ugp1_port_spin.value())
        use_main_fwd = ((not self.script_runner.running)
                        if main_forward is None else bool(main_forward))
        self._ugp1_mute_notify = True         # 重启监听内部的 stop 不是断线
        try:
            ok = self.ugp1.start(host, port, main_forward=use_main_fwd)
        finally:
            self._ugp1_mute_notify = False
        if ok:
            self._log_script(
                f"[桥接] 开始监听 {host}:{port}；"
                "OBS 插件 Script Bridge Host/Port 指到这里即可")
        self._update_ugp1_buttons()

    def _auto_connect_ugp1(self, *, main_forward: bool | None = None) -> None:
        """运行脚本时自动开始监听：复用「启动监听」按钮的同一套逻辑。

        已在监听时跳过；任何异常只记日志，绝不阻断脚本启动。
        """
        if self.ugp1.running:
            self._log_script("[桥接] 自动监听：已在监听，跳过重复启动")
            return
        try:
            self._connect_ugp1(main_forward=main_forward)
        except Exception as exc:
            self._log_script(
                f"[桥接] 自动监听失败：{type(exc).__name__}: {exc}（不影响脚本启动）")

    def _disconnect_ugp1(self) -> None:
        self._ugp1_mute_notify = True         # 手动停止不发企业微信
        try:
            self.ugp1.stop("手动停止监听")
        finally:
            self._ugp1_mute_notify = False
        self._update_ugp1_buttons()

    def _on_ugp1_port_changed(self, _value: int) -> None:
        """端口改动立即落盘；正在监听时按新端口重启一次。"""
        self._save_key_config_now()
        if self.ugp1.running:
            self._log_script("[桥接] 端口已修改，按新端口重启监听")
            self._disconnect_ugp1()
            self._connect_ugp1()

    def _on_ugp1_gain_changed(self, value: float) -> None:
        if hasattr(self, "ugp1"):
            self.ugp1.set_gain(float(value), log=False)
        self._save_key_config_now()

    def _on_ugp1_auto_connect_changed(self, checked: bool) -> None:
        """脚本桥接总开关：未勾选时不启用；取消勾选时若正在监听则立即停止。"""
        self._save_key_config_now()
        if not checked and hasattr(self, "ugp1") and (
                self.ugp1.running or self.ugp1.state != "disconnected"):
            self._disconnect_ugp1()
            self._log_script("[桥接] 已取消勾选「启用脚本桥接」，已停止当前监听")
        else:
            self._log_script(
                "[桥接] 已启用脚本桥接（开启脚本时自动连接）"
                if checked else
                "[桥接] 已停用脚本桥接（开启脚本时不连接）")
        self._update_ugp1_buttons()

    def _on_ugp1_mouse_output_changed(self, checked: bool) -> None:
        """鼠标输出开关：立即作用于桥接（运行中生效）并落盘。"""
        if hasattr(self, "ugp1"):
            self.ugp1.set_mouse_output(bool(checked))
        self._save_key_config_now()

    def _reset_ugp1_cursor(self) -> None:
        if hasattr(self, "ugp1"):
            self.ugp1.reset_cursor_model("手动重置")

    def _on_ugp1_status(self, state: str, detail: str) -> None:
        label = {"listening": "监听中", "connecting": "握手中",
                 "connected": "已连接",
                 "disconnected": "已断开"}.get(state, state)
        self._set_ugp1_status(f"{label} — {detail}")
        # 桥接一旦开始监听/接入，就会向目标窗口注入 move/click，先停手动转发
        if (state in ("listening", "connecting", "connected")
                and getattr(self, "manual_forwarder", None) is not None
                and self.manual_forwarder.running):
            self._stop_forward("脚本桥接监听")
        self._update_script_buttons()
        if state != "connected":
            self._clear_um_cursor()   # 未连接：丢掉最近坐标并清掉预览红点
            self._set_um_fps_boost(False, "断开")   # UM 断开视为结束，回落到默认帧率
        self._update_ugp1_buttons()
        self._handle_ugp1_notify_state(state, detail)

    # ---- UGP1 断线提醒（企业微信，持续断开 2 分钟后通知） ---- #
    def _handle_ugp1_notify_state(self, state: str, detail: str) -> None:
        """已连接后若退回 listening 或 disconnected 且持续 2 分钟未恢复，发企业微信提醒。"""
        if state == "connected":
            was_alerted = self._ugp1_alert_sent
            self._ugp1_down_timer.stop()
            self._ugp1_alert_pending = False
            self._ugp1_alert_sent = False
            self._ugp1_was_connected = True
            if was_alerted:
                self._notify_ugp1_async("OBS 脚本桥接已恢复连接", "[桥接恢复]")
            return
        if state not in ("disconnected", "listening"):
            return                    # connecting：握手中，不改变上面的判定
        if self._ugp1_mute_notify:
            # 手动断开 / 停止脚本 / F12 / 关窗 / start 内部重连：主动停止，不提醒
            self._ugp1_down_timer.stop()
            self._ugp1_alert_pending = False
            self._ugp1_alert_sent = False
            self._ugp1_was_connected = False
            return
        if not self._ugp1_was_connected:
            return                    # 从未连上过：初次等待连接不提醒
        if self._ugp1_alert_pending:
            self._ugp1_down_detail = str(detail or self._ugp1_down_detail or "")
            return                    # 已在 2 分钟倒计时中，不重置计时器
        self._ugp1_was_connected = False
        self._ugp1_alert_pending = True
        self._ugp1_down_detail = str(detail or "")
        self._ugp1_down_timer.start(UGP1_DOWN_DEBOUNCE_MS)

    def _on_ugp1_down_timeout(self) -> None:
        """断开已持续 2 分钟：仍然没连上才发一条；60s 内不重复发。"""
        if not self._ugp1_alert_pending:
            return
        self._ugp1_alert_pending = False
        if self.ugp1.state == "connected":
            return
        now = time.monotonic()
        if now - self._ugp1_last_alert_at < UGP1_ALERT_COOLDOWN_S:
            self._log_script("[桥接] 断线已持续 2 分钟，但距上次提醒不足 60s，本次不重复发送")
            return
        self._ugp1_last_alert_at = now
        self._ugp1_alert_sent = True
        detail = f"（{self._ugp1_down_detail}）" if self._ugp1_down_detail else ""
        self._notify_ugp1_async(f"OBS 脚本桥接已断开超过 2 分钟{detail}", "[桥接]")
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

    def _refresh_um_cursor(self) -> None:
        """按最近一次坐标刷新红点；过期 / 未连接 / 区域外都不画。"""
        if self._is_preview_paused():
            return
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
        if self._is_preview_paused():
            return
        display = getattr(self, "display", None)
        if display is None:
            return
        path = os.path.join(app_dir(), "pointer_trail.json")
        payload = None
        shm_hit = False
        try:
            from . import shm_ipc as _shm_ipc
            got = _shm_ipc.read_channel(
                path, last_seq=getattr(self, "_ptr_trail_shm_seq", None))
            if got is not None:
                seq, got_data = got
                shm_hit = True
                if got_data is _shm_ipc.UNCHANGED:
                    return
                if isinstance(got_data, dict):
                    self._ptr_trail_shm_seq = seq
                    payload = got_data
        except Exception:
            shm_hit = False
        try:
            if not shm_hit:
                st = os.stat(path)
                fkey = (st.st_mtime_ns, st.st_size)
                if fkey == getattr(self, "_ptr_trail_file_key", None):
                    return
                with open(path, "r", encoding="utf-8") as fh:
                    payload = json.load(fh)
                self._ptr_trail_file_key = fkey
            if not isinstance(payload, dict):
                return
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
