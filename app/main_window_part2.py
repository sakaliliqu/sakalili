# -*- coding: utf-8 -*-
"""MainWindow Mixin Part 2 (losslessly split from app/main_window.py)."""

from __future__ import annotations

from .main_window_shared import *  # noqa: F401,F403


class MainWindowPart2Mixin:

    def _on_learn_realme_name(self) -> None:
        """在画面上框选名字牌，自动提取白字并保存为模板。"""
        sub = self._grab_realme_crop("name", "学习名字")
        if sub is None:
            return
        rgb = cv2.cvtColor(sub, cv2.COLOR_BGR2RGB)
        sel_dlg = _NameTemplateDialog(frame_to_qimage(rgb), sub, self)
        if sel_dlg.exec() != QDialog.Accepted:
            return
        word = sel_dlg.word()
        if word is None:
            return
        prev = cv2.resize(word, None, fx=8, fy=8, interpolation=cv2.INTER_NEAREST)
        prev = cv2.cvtColor(prev, cv2.COLOR_GRAY2BGR)
        img = QImage(prev.data, prev.shape[1], prev.shape[0], prev.strides[0],
                     QImage.Format_BGR888).copy()
        dlg = QDialog(self)
        dlg.setWindowTitle("学习名字模板 - 预览确认")
        lay = QVBoxLayout(dlg)
        lay.addWidget(QLabel(
            "确认框选的是「%s」的名字文字："
            % (self.realme_name_edit.text().strip() or "realme")))
        pic = QLabel()
        pic.setPixmap(QPixmap.fromImage(img))
        lay.addWidget(pic)
        btns = QHBoxLayout()
        btn_ok = QPushButton("保存")
        btn_cancel = QPushButton("取消")
        btn_ok.clicked.connect(dlg.accept)
        btn_cancel.clicked.connect(dlg.reject)
        btns.addStretch(1)
        btns.addWidget(btn_ok)
        btns.addWidget(btn_cancel)
        lay.addLayout(btns)
        if dlg.exec() != QDialog.Accepted:
            return
        path = self._realme_name_tpl_path()
        try:
            ok, buf = cv2.imencode(".png", word)
            buf.tofile(path)
        except OSError as exc:
            QMessageBox.warning(self, "学习名字", "保存失败：%s" % exc)
            return
        self._save_key_config_now()
        self._refresh_realme_name_status()
        QMessageBox.information(self, "学习名字", "模板已保存：\n%s" % path)

    def _realme_hat_tpl_path(self) -> str:
        safe = "".join(
            ch if (ch.isalnum() or ch in "-_") else "_"
            for ch in str(self.realme_name_edit.text().strip() or "realme"))
        return os.path.join(app_dir(), "realme_hat_%s.png" % safe)

    def _refresh_realme_hat_status(self) -> None:
        if not hasattr(self, "realme_hat_status"):
            return
        items = []
        path = self._realme_hat_tpl_path()
        items.append("模板已截取" if os.path.exists(path) else "模板未设置")
        items.append("HSV=%s" % (self._hat_hsv,) if self._hat_hsv else "颜色未设置")
        self.realme_hat_status.setText("；".join(items))

    def _grab_hat_sub(self):
        """抓取以角色头部为中心的局部画面，用于帽子模板/取色。"""
        return self._grab_realme_crop("hat", "帽子辅助")

    def _open_hat_dialog(self, mode: str):
        sub = self._grab_hat_sub()
        if sub is None:
            return None
        rgb = cv2.cvtColor(sub, cv2.COLOR_BGR2RGB)
        dlg = _HatCaptureDialog(frame_to_qimage(rgb), sub, mode, self)
        if dlg.exec() != QDialog.Accepted:
            return None
        return dlg.result()

    def _on_hat_template(self) -> None:
        crop = self._open_hat_dialog("template")
        if crop is None:
            return
        path = self._realme_hat_tpl_path()
        try:
            ok, buf = cv2.imencode(".png", crop)
            buf.tofile(path)
        except OSError as exc:
            QMessageBox.warning(self, "帽子辅助", "保存模板失败：%s" % exc)
            return
        self._refresh_realme_hat_status()
        QMessageBox.information(self, "帽子辅助", "帽子模板已保存：\n%s" % path)

    def _on_hat_pick_color(self) -> None:
        hsv = self._open_hat_dialog("color")
        if hsv is None:
            return
        self._hat_hsv = list(hsv)
        self.hat_color_combo.blockSignals(True)
        self.hat_color_combo.setCurrentIndex(self.hat_color_combo.count() - 1)
        self.hat_color_combo.blockSignals(False)
        self._save_key_config_now()
        self._refresh_realme_hat_status()

    def _on_hat_color_preset(self, index: int) -> None:
        data = self.hat_color_combo.itemData(index)
        if data is None:
            return
        self._hat_hsv = list(data or [])
        self._save_key_config_now()
        self._refresh_realme_hat_status()

    def _save_key_config_now(self, *_args) -> None:
        """界面任何按键 / 范围改动即时落盘，脚本启动时读取同一份文件。"""
        data = self._collect_key_config()
        try:
            save_key_config(data)
        except OSError as exc:
            self._log_script(f"[按键] 保存 key_config.json 失败：{exc}")
            return
        self.key_config = data
        if hasattr(self, "reconnect_password_edit"):
            self.reconnect_password_edit.clear()
            self.reconnect_password_edit.setPlaceholderText(
                "已保存 DPAPI 密文；留空保持不变"
                if data.get("reconnect_password_dpapi") else
                "输入后仅保存当前 Windows 用户的 DPAPI 密文")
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
        self.rest_point = dict(data.get("rest_point") or {})
        self._refresh_platform_marker()
        self._refresh_rest_marker()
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
            f"群攻横向={data.get('group_attack_range', 0)}px，"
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
    def _vital_zone_crop(self, frame, name):
        """从当前帧裁出命名区域（BGR 副本）；区域未设置或越界返回 None。"""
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
        # 帧是 RGB，EasyOCR 按 BGR 处理：cv2 翻转并产出新数组，不拖住整帧内存
        return cv2.cvtColor(frame[y1:y2, x1:x2], cv2.COLOR_RGB2BGR)

    def _potion_enabled(self) -> bool:
        """自动吃药总开关：界面勾选框优先，缺控件时读配置文件值。"""
        chk = getattr(self, "potion_enabled_check", None)
        if chk is not None:
            return bool(chk.isChecked())
        return bool(self.key_config.get("potion_enabled", False))

    def _on_potion_enabled_toggled(self, checked: bool = False) -> None:
        self._save_key_config_now()
        self._sync_potion_enabled_state(log=True)

    def _sync_potion_enabled_state(self, log: bool = False) -> None:
        """总开关切换/导入后：清空旧 OCR 值并重写状态文件，立即刷新界面。"""
        enabled = self._potion_enabled()
        self._vital_result = {"hp": None, "mp": None, "ts": 0.0}
        self._vital_ocr_at = 0.0
        self._publish_vital_state()
        self._refresh_vital_label()
        if log:
            self._log_script(
                "[吃药] 自动吃药已启用：OCR 实时识别血条/蓝条，低于比例时脚本按键"
                if enabled else
                "[吃药] 自动吃药已关闭：OCR 暂停，脚本不按药键")

    def _maybe_vital_ocr(self, frame) -> None:
        """按固定节拍提交血条/蓝条裁图给后台 OCR（只保留最新一帧，不排队）。"""
        worker = getattr(self, "vital_worker", None)
        if worker is None or frame is None:
            return
        # 总开关未勾选：完全不做 OCR
        if not self._potion_enabled():
            return
        if self.zones.get("hp_bar") is None and self.zones.get("mp_bar") is None:
            return
        now = time.monotonic()
        mode = str(self.key_config.get("vital_mode") or "color").strip().lower()
        if mode not in ("color", "ocr"):
            mode = "color"
        min_interval = 0.08 if mode == "color" else 0.30
        if now - float(getattr(self, "_vital_ocr_at", 0.0)) < min_interval:
            return
        self._vital_ocr_at = now
        self._vital_seq = int(getattr(self, "_vital_seq", 0)) + 1
        worker.submit({
            "seq": self._vital_seq,
            "mode": mode,
            "color_order": "BGR",
            "hp_crop": self._vital_zone_crop(frame, "hp_bar"),
            "mp_crop": self._vital_zone_crop(frame, "mp_bar"),
        })

    def _setup_vital_thread(self) -> None:
        self.vital_thread = QThread(self)
        self.vital_worker = VitalWorker()
        self.vital_worker.moveToThread(self.vital_thread)
        self.vital_thread.started.connect(self.vital_worker.run)
        self.vital_worker.updated.connect(self._on_vital_ocr_updated)
        self.vital_worker.warning.connect(self._log_script)
        self.vital_thread.start()
        # 启动即发布一次（enabled/区域状态），避免脚本读到上一次运行残留的旧状态
        self._publish_vital_state()

    def _on_vital_ocr_updated(self, result) -> None:
        if not isinstance(result, dict):
            return
        if not self._potion_enabled():
            return
        prev = (self._vital_result
                if isinstance(getattr(self, "_vital_result", None), dict) else {})
        hp = result.get("hp") if self.zones.get("hp_bar") is not None else None
        mp = result.get("mp") if self.zones.get("mp_bar") is not None else None
        self._vital_result = {"hp": hp, "mp": mp,
                              "ts": float(result.get("ts") or time.time())}
        self._publish_vital_state()
        self._refresh_vital_label()
        self._log_vital_result_changes(prev, self._vital_result)

    def _log_vital_result_changes(self, prev, cur) -> None:
        now = time.monotonic()
        stamps = getattr(self, "_vital_log_at", None)
        if not isinstance(stamps, dict):
            stamps = self._vital_log_at = {}
        for key, title in (("hp", "血条"), ("mp", "蓝条区域")):
            new = cur.get(key) if isinstance(cur.get(key), dict) else {}
            old = prev.get(key) if isinstance(prev.get(key), dict) else {}
            if new.get("ok"):
                new_cur, new_max = new.get("cur"), new.get("max")
                new_pct = float(new.get("pct") or 0.0)
                if new_cur is not None and new_max is not None:
                    if (old.get("ok") and old.get("cur") == new_cur
                            and old.get("max") == new_max):
                        continue
                else:
                    old_pct = float(old.get("pct") or 0.0) if old.get("ok") else -1.0
                    if old.get("ok") and abs(new_pct - old_pct) < 2.0:
                        continue
                if now - float(stamps.get(key, 0.0)) < 2.0:
                    continue
                stamps[key] = now
                if new_cur is not None and new_max is not None:
                    self._log_script(
                        f"[吃药] {title} OCR：{new_cur}/{new_max} → "
                        f"{new_pct:.0f}%（原文「{new.get('text')}」）")
                else:
                    self._log_script(f"[吃药] {title} 色条：{new_pct:.0f}%")
            elif new.get("text") and new.get("text") != old.get("text"):
                if now - float(stamps.get(key + "_fail", 0.0)) < 5.0:
                    continue
                stamps[key + "_fail"] = now
                self._log_script(
                    f"[吃药] {title} OCR 未解析出「当前/最大」："
                    f"原文「{new.get('text')}」")

    def _publish_vital_state(self) -> None:
        res = getattr(self, "_vital_result", None) or {}
        enabled = self._potion_enabled()
        payload = build_vital_state(
            (res.get("hp")
             if enabled and self.zones.get("hp_bar") is not None else None),
            (res.get("mp")
             if enabled and self.zones.get("mp_bar") is not None else None),
            self.zones.get("hp_bar") is not None,
            self.zones.get("mp_bar") is not None,
            ts=float(res.get("ts") or 0.0) if enabled else 0.0,
            enabled=enabled)
        try:
            write_vital_state(payload)
        except OSError as exc:
            if not getattr(self, "_vital_write_err_logged", False):
                self._vital_write_err_logged = True
                self._log_script(f"[吃药] OCR 状态写入失败：{exc}")

    def _refresh_vital_label(self) -> None:
        label = getattr(self, "vital_ocr_label", None)
        if label is None:
            return
        if not self._potion_enabled():
            label.setText("未启用（勾选「启用自动吃药」后开始实时识别）")
            return
        res = getattr(self, "_vital_result", None) or {}
        parts = []
        for key, zname, title in (("hp", "hp_bar", "血条"),
                                  ("mp", "mp_bar", "蓝条区域")):
            if self.zones.get(zname) is None:
                parts.append(f"{title}：未设置区域")
                continue
            val = res.get(key) if isinstance(res.get(key), dict) else {}
            if not val.get("ok"):
                txt = str(val.get("text") or "").strip()
                if txt:
                    parts.append(f"{title}：OCR 未解析（原文「{txt}」）")
                else:
                    parts.append(f"{title}：等待识别…")
                continue
            pct = float(val.get("pct") or 0.0)
            if val.get("cur") is not None and val.get("max") is not None:
                parts.append(f"{title}：{val.get('cur')}/{val.get('max')}（{pct:.0f}%）")
            else:
                parts.append(f"{title}：{pct:.0f}%（色条）")
        label.setText("｜".join(parts))

    def _on_vital_zone_changed(self, name: str) -> None:
        """血条/蓝条区域被拖框设置或清除：清空旧 OCR 值并立即发布状态。"""
        if name not in ("hp_bar", "mp_bar"):
            return
        key = "hp" if name == "hp_bar" else "mp"
        res = getattr(self, "_vital_result", None)
        if not isinstance(res, dict):
            res = self._vital_result = {"hp": None, "mp": None, "ts": 0.0}
        res[key] = None
        res["ts"] = time.time()
        stamps = getattr(self, "_vital_log_at", None)
        if isinstance(stamps, dict):
            stamps.pop(key, None)
            stamps.pop(key + "_fail", None)
        self._publish_vital_state()
        self._refresh_vital_label()
        title = "血条" if name == "hp_bar" else "蓝条区域"
        rect = self.zones.get(name)
        if rect:
            state_txt = ("OCR 自动识别中" if self._potion_enabled()
                         else "自动吃药未启用")
            self._log_script(
                f"[吃药] {title}区域已设置：画面内 x={rect[0]}, y={rect[1]}, "
                f"{rect[2]}×{rect[3]}；{state_txt}")
        else:
            self._log_script(f"[吃药] {title}区域已清除")

    def _reset_vital_all(self) -> None:
        self._vital_result = {"hp": None, "mp": None, "ts": 0.0}
        self._publish_vital_state()
        self._refresh_vital_label()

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
        ox, oy = self._outer_origin_screen()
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

    def _on_draw_target_changed(self, index=None) -> None:
        """用户切换「拖框目标」：左键拖框只作用于所选目标。"""
        target = "zone"
        if hasattr(self, "draw_target_combo"):
            target = self.draw_target_combo.currentData() or "zone"
        self._apply_draw_target_to_display(target)
        text = DRAW_TARGET_LABELS.get(target, "小地图区域")
        if hasattr(self, "draw_target_hint"):
            self.draw_target_hint.setText(f"当前：{text}")
        self.statusBar().showMessage(f"左键拖框目标：{text}（右键清除该项）")
        self._log_script(f"[框选] 左键拖框目标切换为：{text}（右键清除该项）")

    def _apply_draw_target(self, target: str, log: bool = False) -> None:
        """按输入源设置默认拖框目标（不触发切换日志，除非 log=True）。"""
        if hasattr(self, "draw_target_combo"):
            idx = self.draw_target_combo.findData(target)
            if idx >= 0:
                self.draw_target_combo.blockSignals(True)
                self.draw_target_combo.setCurrentIndex(idx)
                self.draw_target_combo.blockSignals(False)
        self._apply_draw_target_to_display(target)
        text = DRAW_TARGET_LABELS.get(target, "小地图区域")
        if hasattr(self, "draw_target_hint"):
            self.draw_target_hint.setText(f"当前：{text}")
        if log:
            self._log_script(f"[框选] 输入源已切换 → 左键拖框目标默认改为：{text}")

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

    def _on_preview_zoom_changed(self, zoom: float) -> None:
        self.zoom_label.setText(f"{int(round(float(zoom) * 100))}%")

    def _reset_preview_zoom(self) -> None:
        self.display.set_zoom(1.0)
        self._on_preview_zoom_changed(1.0)
        self.preview_scroll.horizontalScrollBar().setValue(0)
        self.preview_scroll.verticalScrollBar().setValue(0)

    def _zoom_preview_to_region(self, x: int, y: int, w: int, h: int) -> None:
        """采集卡框选后：放大到该区域正好铺满预览，并滚动到区域位置。"""
        view = self.preview_scroll.viewport().size()
        if w <= 0 or h <= 0 or view.width() <= 0 or view.height() <= 0:
            return
        z = min(view.width() / float(w), view.height() / float(h)) * 0.98
        z = max(0.1, min(8.0, z))
        self.display.set_zoom(z)
        self._on_preview_zoom_changed(z)
        self.preview_scroll.horizontalScrollBar().setValue(
            int(x * z - (view.width() - w * z) / 2))
        self.preview_scroll.verticalScrollBar().setValue(
            int(y * z - (view.height() - h * z) / 2))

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

    def _clear_zone(self, name: str) -> None:
        self.zones[name] = None
        self._zones_owner = self._zone_group()
        self._zone_ratio[name] = None
        self.display.clear_zone(name)
        if name == "me":
            self.display.set_minimap_me([])
        if name in ("hp_bar", "mp_bar"):
            self._on_vital_zone_changed(name)
        self._refresh_zone_label()
        self._publish_region_state(f"{name} 子区域已清除")
        self._persist_regions()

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
            self._apply_window_subregion(bounds, bounds)
            self._log_script("[区域] 「全图」→ 整块窗口客户区")
            return
        # screen 模式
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
        # 手动框选屏幕 = 切回屏幕抓取（窗口抓取就此关闭，配置落盘给脚本用）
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

    def _set_window_size_fields(self, size) -> None:
        """把尺寸填进「窗口内容」输入框；size 可为 (宽, 高) 或 (x, y, 宽, 高)。"""
        if not hasattr(self, "window_width_spin"):
            return
        width, height = ((size[0], size[1]) if len(size) == 2
                         else (size[2], size[3]))
        self.window_width_spin.setValue(
            max(int(self.window_width_spin.minimum()), int(width)))
        self.window_height_spin.setValue(
            max(int(self.window_height_spin.minimum()), int(height)))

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

    def _window_hwnd_value(self) -> int:
        text = self.window_hwnd_edit.text().strip().lower()
        if not text:
            return 0
        try:
            return int(text, 16) if text.startswith("0x") else int(text, 10)
        except ValueError:
            return 0

    def _infer_device_value(self) -> str:
        try:
            return str(self.infer_device.currentData() or "auto")
        except AttributeError:
            return str(self.capture_config.get("infer_device") or "auto")

    def _infer_device_label(self) -> str:
        try:
            return self.infer_device.currentText()
        except AttributeError:
            return str(self.capture_config.get("infer_device") or "auto")

    def _on_infer_device_changed(self, _index: int = -1) -> None:
        device = self._infer_device_value()
        if hasattr(self, "detect_worker"):
            self.detect_worker.set_device(device)
        self._save_capture_config()
        label = self.infer_device.currentText()
        self._log_script(f"[模型] 推理设备={label}（下一帧识别生效）")
        if (hasattr(self, "detect_worker")
                and self.detect_worker._detector.loaded
                and self.model_path):
            self.model_status.setText(
                f"模型：已加载 {os.path.basename(self.model_path)} · 设备 {label}")
        self._refresh_status()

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
        self._reset_camera_region()
        self._refresh_capture_label()
        self._update_timer()
        # 运行时切换到采集卡：恢复上次的采集卡/LKVM 识别区域与子区域（夹到当前帧范围）。
        # 启动恢复流程 _restore_last_session 会在外部显式调 _apply_camera_restore，
        # 这里只处理纯运行时切换，避免重复调用把已正确恢复的区域再重置。
        if not getattr(self, "_restoring_session", False):
            prev_rect = self.capture_config.get("camera_rect")
            if isinstance(prev_rect, (list, tuple)) and len(prev_rect) >= 4:
                self._apply_camera_restore(self.capture_config)
        # 记住本次选择了采集卡（下次启动按 source 恢复）
        self._save_capture_config()
        self._log_script(
            f"[采集卡] 已接入：{w}×{h} {info['fourcc']}@{info['fps']:.0f}fps"
            f"（index={info['index']}）；HDMI 无输入时画面会是均匀纯黑。")

    def _fallback_to_screen(self) -> None:
        """采集卡不可用：把下拉框与抓取源切回屏幕，避免卡在失败状态。"""
        index = self.capture_mode_combo.findData("screen")
        if index >= 0 and self.capture_mode_combo.currentIndex() != index:
            self.capture_mode_combo.blockSignals(True)
            self.capture_mode_combo.setCurrentIndex(index)
            self.capture_mode_combo.blockSignals(False)
        self._set_capture_source("screen")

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

    def _on_window_fields_changed(self) -> None:
        self._capture_restore_failed = False
        if self.capture_source != "window":
            self._save_capture_config()
            return
        # 只改标题/句柄时重新定位，不触发「缩到默认尺寸」，避免误操作
        self._reapply_window()

    def _pick_window(self) -> None:
        wins = list_windows()
        if not wins:
            QMessageBox.information(self, "选择窗口", "没有找到带标题的可见窗口。")
            return
        labels = [f"{w['title']}    (0x{w['hwnd']:X})" for w in wins]
        label, ok = QInputDialog.getItem(
            self, "选择窗口", "可见窗口（Z 序，最上层在前）：", labels, 0, False)
        if not ok or not label:
            return
        try:
            win = wins[labels.index(label)]
        except ValueError:
            return
        self.window_title_edit.setText(win["title"])
        self.window_hwnd_edit.setText(f"0x{win['hwnd']:X}")
        self._apply_window_capture()

    def _apply_window_capture(self) -> None:
        """选中窗口 / 点「应用窗口抓取」：只定位并接入，不改窗口尺寸。"""
        self._apply_window()

    def _reapply_window(self) -> None:
        """字段改动后的重新定位：只换窗口，不改尺寸。"""
        self._apply_window()

    def _apply_window(self, silent: bool = False) -> bool:
        """解析窗口 → 试抓一帧 → 以客户区接入识别链路（不改窗口尺寸）。

        需要缩小/放大窗口时，由用户手动点「调整窗口大小」。
        silent=True 用于启动时恢复上次窗口：失败只记日志、不弹窗、不写回配置。
        """
        title = self.window_title_edit.text().strip()
        hwnd = self._window_hwnd_value()
        if not title and not hwnd:
            detail = "请先填写窗口标题或句柄，或点「选择窗口…」。"
            self._log_script(f"[抓取源] 窗口抓取不可用：{detail}")
            if not silent:
                QMessageBox.information(self, "窗口抓取", detail)
            return False
        try:
            cap = WindowCapturer(hwnd=hwnd, title=title or None)
            cap.rect()          # 先确认窗口存在且未最小化
        except WindowError as exc:
            self._log_script(f"[抓取源] 窗口抓取不可用：{exc}")
            if not silent:
                QMessageBox.warning(self, "窗口抓取不可用", str(exc))
            return False
        try:
            rect = cap.rect()
            frame = cap.grab()
        except WindowError as exc:
            self._log_script(f"[抓取源] 窗口抓取不可用：{exc}")
            if not silent:
                QMessageBox.warning(self, "窗口抓取不可用", str(exc))
            return False
        if self.window_capturer is not None:
            self.window_capturer.close()
        if self.camera_capturer is not None:
            self.camera_capturer.close()
            self.camera_capturer = None
            self._camera_fail_at = 0.0
        self.window_capturer = cap
        self.capture_source = "window"
        self._apply_draw_target("zone", log=True)
        self._window_fail_at = 0.0
        info = cap.info()
        self.window_title_edit.setText(info.get("title") or title)
        self.window_hwnd_edit.setText(f"0x{int(info.get('hwnd') or cap.hwnd):X}")
        index = self.capture_mode_combo.findData("window")
        if index >= 0 and self.capture_mode_combo.currentIndex() != index:
            self.capture_mode_combo.blockSignals(True)
            self.capture_mode_combo.setCurrentIndex(index)
            self.capture_mode_combo.blockSignals(False)
        self._capture_restore_failed = False
        # 启动恢复（silent）：按上次保存的识别区域 / 小地图区域还原
        self._adopt_outer(rect, frame, "窗口抓取已启用",
                          restore=(self.capture_config if silent else None))
        if not silent:
            # 接入/改选窗口后立刻落盘（识别区域+小地图都在这一刻确定）
            self._save_capture_config()
        self._set_window_size_fields((rect[2], rect[3]))
        self._log_script(
            f"[抓取源] 已切到窗口抓取：{info.get('title', '')}"
            f"（hwnd=0x{int(info.get('hwnd') or cap.hwnd):X}，后端={cap.backend}），"
            f"客户区 {rect[2]}×{rect[3]} @({rect[0]},{rect[1]})；"
            "窗口被遮挡时仍取窗口自身画面；窗口尺寸保持不变"
            "（需要调整请点「调整窗口大小」）")
        return True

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

    def _adopt_outer(self, client_rect, frame: np.ndarray, reason: str,
                     restore: dict | None = None) -> None:
        """接入新窗口：外层区域默认=整块客户区，region 记录客户区局部坐标。

        restore 给定时（启动恢复）按上次保存的识别区域 / 小地图区域还原；
        窗口客户区尺寸变化时自动夹取，不越界。
        """
        cx, cy, cw, ch = (int(v) for v in client_rect)
        self._window_client = (cx, cy, cw, ch)
        saved = self._clamp_window_region(
            (restore or {}).get("window_rect"), cw, ch)
        if saved is not None:
            self.region = saved
            self._window_region_full = saved == (0, 0, cw, ch)
            self.region_label.setText(
                f"区域：x={saved[0]}, y={saved[1]}, 宽={saved[2]}, 高={saved[3]}"
                f"（窗口客户区局部坐标，已恢复上次；客户区 {cw}×{ch}）")
        else:
            self._window_region_full = True
            self.region = (0, 0, cw, ch)
            self.region_label.setText(
                f"区域：x=0, y=0, 宽={cw}, 高={ch}"
                "（窗口客户区局部坐标；默认整块客户区）")
        publish_empty(reason)
        restored_zone = False
        for name, vals in ((restore or {}).get("window_zones") or {}).items():
            if name not in self.zones:
                continue
            try:
                rect = tuple(int(v) for v in vals[:4])
            except (TypeError, ValueError):
                continue
            self._apply_zone(name, rect, save=False, publish=False)
            restored_zone = True
        if restored_zone:
            self._refresh_zone_label()
        elif any(self.zones.values()):
            self._rescale_zones()
        else:
            self._apply_default_zones()
        self._zones_owner = "window"
        self.display.set_sub_region_enabled(True)
        self.frozen = False
        self.freeze_check.setChecked(False)
        self.frame = frame
        self.display.set_frame(frame)
        self._display_size = (frame.shape[1], frame.shape[0])
        self._apply_preview_region_lock()
        self._sync_zones_to_display()
        self._refresh_capture_label()
        self._publish_region_state(reason)
        self._update_timer()
        if self.detect_auto_check.isChecked():
            self._maybe_auto_detect()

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
        try:
            with open(os.path.join(app_dir(), "um_state.json"),
                      encoding="utf-8") as fh:
                data = json.load(fh)
            self._um_gate_last = data
        except (OSError, ValueError, TypeError):
            # 宿主原子替换写入时文件可能被瞬时占用：沿用上一次成功读到的状态，
            # 由 ts 超时判定是否真的掉线，避免单次读失败造成暂停/恢复抖动。
            data = getattr(self, "_um_gate_last", None)
        try:
            if isinstance(data, dict):
                active = (bool(data.get("connected"))
                          and bool(data.get("running"))
                          and bool(data.get("in_minigame"))
                          and str(data.get("game_type") or "").strip().lower()
                          == "shapes"
                          and now - float(data.get("ts") or 0.0) <= 3.0)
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
        if self.detect_auto_check.isChecked():
            self._maybe_auto_detect()

    def _clear_region(self) -> None:
        """清空外层与所有子区域并删除 zones.json（完全重置）。"""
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

    def _toggle_freeze(self, checked: bool) -> None:
        self.frozen = checked
        if checked:
            self.capture_timer.stop()
            self.display.set_badge("已冻结")
        else:
            self.display.set_badge("")
            self._update_timer()

    def _detect_fps(self) -> int:
        """识别帧率上限：key_config 的 detect_fps，clamp 5..60，默认 12。"""
        try:
            fps = int(self.key_config.get("detect_fps", 12))
        except (TypeError, ValueError):
            fps = 12
        return max(5, min(60, fps))

    def _update_timer(self) -> None:
        if self.frozen or not self.live_check.isChecked():
            self.capture_timer.stop()
            if hasattr(self, "btn_stop"):
                self._update_script_buttons()
            return
        # 采集卡不依赖桌面区域；屏幕/窗口模式仍要求已框选区域
        if self.region is None and self.capture_source not in ("camera", "lkvm"):
            self.capture_timer.stop()
            if hasattr(self, "btn_stop"):
                self._update_script_buttons()
            return
        # #8：任何抓取源都不再限制帧率——采集卡/LKVM 与屏幕/窗口统一按 ~60fps 节拍，
        # 不再把屏幕/窗口压到 detect_fps（默认 12）。识别提交仍由 _busy 自限，
        # detect_fps 仅保留给 _record_detect_fps 的日志阈值使用。
        interval = max(8, int(1000 / 60))
        self.capture_timer.start(interval)
        if hasattr(self, "btn_stop"):
            self._update_script_buttons()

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
                try:
                    new_reader = LkvmShmReader(name)
                    info = new_reader.probe()
                    self._log_script(
                        f"[LKVM] 已重新接入 {name}：{info.get('width')}×"
                        f"{info.get('height')} {info.get('fmt')} "
                        f"seq={info.get('seq')}（写端重建后自动重连，"
                        f"耗时 {time.monotonic() - t0:.1f}s）")
                    return new_reader
                except Exception:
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
                                          last_seq=last_seq, copy_payload=False)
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

    # ------------------------------------------------------------------ #
    # LKVM 发布端：采集卡 → 共享内存（原独立 lkvm_publisher.py 集成到主程序）
    # ------------------------------------------------------------------ #
    @staticmethod
    def _lower_pub_thread_priority() -> None:
        """发布线程降到 BELOW_NORMAL，避免和界面/识别抢 CPU。"""
        try:
            import ctypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.GetCurrentThread.restype = ctypes.c_void_p
            k32.SetThreadPriority.argtypes = (ctypes.c_void_p, ctypes.c_int)
            k32.SetThreadPriority.restype = ctypes.c_int
            k32.SetThreadPriority(k32.GetCurrentThread(), -1)
        except Exception:
            pass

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
                    elif st.get("note"):
                        st["note"] = ""
                        self._set_lkvm_pub_stats(dict(st))
                        zero_since = None
                        reopened = False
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

    def _stop_lkvm_publish(self, reason: str = "") -> None:
        self._lkvm_pub_stop.set()
        t = self._lkvm_pub_thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)
        self._lkvm_pub_thread = None
        self._lkvm_pub_latest = None
        self._lkvm_pub_pending_attach = False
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

    def _on_tick(self) -> None:
        # LKVM 读取端：后台线程已在取帧，这里只把最新帧送进现有预览/识别流程
        if self.capture_source == "lkvm":
            self._tick_lkvm()
        elif self.capture_source == "camera":
            self._tick_camera()
        elif self.capture_source == "window":
            if self.window_capturer is not None and self._tick_window():
                pass
            elif self._window_client is not None:
                pass
            else:
                return
        else:
            if self.region is None or self.capturer is None:
                return
            outer = self._outer_screen_rect()
            if outer is None:
                return
            try:
                x, y, w, h = outer
                frame = self.capturer.grab({"left": x, "top": y, "width": w, "height": h})
            except Exception as exc:
                self.capture_timer.stop()
                self.statusBar().showMessage(f"抓取失败: {exc}")
                return
            self._push_frame(frame)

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

    def _build_zone_jobs(self) -> list:
        """从当前预览帧里构建分域推理任务。

        - outer：**整块外层区域**送检，同时跑 monster*（前缀匹配）与界面配置的 realme 类别
          （模型里没有 realme 时自动跳过该类，不报错）；
        - outer_zoom：围绕上一帧主角色位置裁剪的 realme 高分辨率放大区（可选），
          只跑 realme 类别，坐标映射回外层画面，脚本侧按 zone 去重；
        - 小地图不再进这里：由 minimap.py 做纯 CV；
        - 任务取自**同一帧** self.frame（同一 tick 抓的外层画面），天然同一时序。
        """
        if self.frame is None or self.region is None:
            return []
        fh, fw = self.frame.shape[:2]
        hud_mask_on = bool(self.key_config.get("hud_mask_enabled", True))
        try:
            hud_bottom_px = max(0, int(self.key_config.get("hud_mask_bottom_px", 0) or 0))
        except (TypeError, ValueError):
            hud_bottom_px = 0

        def _hud_rects_in_crop(off_x: int, off_y: int) -> list[tuple[int, int, int, int]]:
            rects = []
            for key in ("me", "hp_bar", "mp_bar"):
                z = self.zones.get(key)
                if z is None and key == "me":
                    z = getattr(self, "_autoframe_box", None)
                if z and len(z) >= 4:
                    rects.append((int(z[0]) - off_x, int(z[1]) - off_y, int(z[2]), int(z[3])))
            return rects

        if self.capture_source in ("camera", "lkvm"):
            # 采集卡/LKVM：只裁剪识别区域送检（默认整帧时与原来完全一致）
            rx, ry, rw, rh = (int(v) for v in self.region)
            rx = max(0, min(rx, max(0, fw - 1)))
            ry = max(0, min(ry, max(0, fh - 1)))
            rw = max(1, min(rw, fw - rx))
            rh = max(1, min(rh, fh - ry))
            crop = np.ascontiguousarray(self.frame[ry:ry + rh, rx:rx + rw])
            if hud_mask_on:
                crop = apply_hud_mask(crop, _hud_rects_in_crop(rx, ry), bottom_px=hud_bottom_px)
            jobs = [{
                "zone": "outer",
                "frame": crop,
                "rect": (rx, ry, rw, rh),
                "classes": self._outer_classes(),
                "imgsz": zone_imgsz("outer", rw, rh),
            }]
            zoom = self._build_realme_zoom_job(fh, fw, 0, 0)
        else:
            ox, oy = self._outer_origin_screen()
            outer_frame = self.frame
            if hud_mask_on:
                outer_frame = apply_hud_mask(
                    outer_frame, _hud_rects_in_crop(0, 0), bottom_px=hud_bottom_px)
            jobs = [{
                # outer：整块外层区域推理；imgsz 仍按训练尺度换算（640 × 长边 / 1024）
                "zone": "outer",
                "frame": outer_frame,
                "rect": (ox, oy, fw, fh),
                "classes": self._outer_classes(),
                "imgsz": zone_imgsz("outer", fw, fh),
            }]
            zoom = self._build_realme_zoom_job(fh, fw, int(ox), int(oy))
        if zoom is not None:
            jobs.append(zoom)
        return jobs

    def _build_realme_zoom_job(self, fh: int, fw: int, ox: int, oy: int):
        """realme 高分辨率放大区：围绕上一帧主角色框中心裁剪小块单独送检。

        outer 整块送检时主角在整图占比小，低分辨率下容易漏检/置信度低。
        放大区只跑 realme 类别，按接近原生分辨率送检（不按 1024 训练基准缩），
        rect 用屏幕坐标（与 outer 同口径），_infer_jobs 会把结果映射回外层画面。
        上一帧 realme 位置缺失/超过 1s 时不生成（恢复期只有 outer 一块）。
        """
        if not bool(self.key_config.get("realme_zoom_enabled", True)):
            return None
        try:
            scale = float(self.key_config.get("realme_zoom_scale", 3.0) or 3.0)
        except (TypeError, ValueError):
            scale = 3.0
        if scale <= 1.0:
            return None
        # outer 块刚以高置信度稳定检出 realme 时跳过放大区二次推理（每帧少跑
        # 一次完整 model.predict）；outer 漏检/低置信超过宽限期后才启用 zoom 兜底。
        try:
            skip_conf = float(self.key_config.get("realme_zoom_skip_conf", 0.55))
            skip_age = float(self.key_config.get("realme_zoom_skip_age_s", 0.30))
        except (TypeError, ValueError):
            skip_conf, skip_age = 0.55, 0.30
        if skip_conf > 0:
            outer_last = getattr(self, "_realme_outer_last", None)
            if isinstance(outer_last, dict):
                age = time.monotonic() - float(outer_last.get("t") or 0.0)
                if (age <= skip_age
                        and float(outer_last.get("conf") or 0.0) >= skip_conf):
                    return None
        last = getattr(self, "_realme_last", None)
        if not isinstance(last, dict):
            return None
        det = last.get("det")
        if not isinstance(det, dict):
            return None
        if time.monotonic() - float(last.get("t") or 0.0) > 1.0:
            return None
        try:
            x1, y1, x2, y2 = (float(v) for v in det.get("xyxy") or ())
        except (TypeError, ValueError):
            return None
        bw, bh = max(1.0, x2 - x1), max(1.0, y2 - y1)
        side = min(480.0, max(96.0, max(bw, bh) * scale))
        cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
        rx = min(max(cx - side / 2.0, 0.0), max(0.0, fw - side))
        ry = min(max(cy - side / 2.0, 0.0), max(0.0, fh - side))
        rx, ry = int(rx), int(ry)
        rw = min(int(side), fw - rx)
        rh = min(int(side), fh - ry)
        if rw < 16 or rh < 16 or rx < 0 or ry < 0:
            return None
        crop = np.ascontiguousarray(self.frame[ry:ry + rh, rx:rx + rw])
        realme = str(self.realme_class or "realme").strip().rstrip("*")
        # 放大区按接近原生分辨率送检，放大才有意义；上限 640 与模型训练一致
        imgsz = max(96, min(640, ((max(rw, rh) + 31) // 32) * 32))
        return {
            "zone": "outer_zoom",
            "frame": crop,
            "rect": (ox + rx, oy + ry, rw, rh),
            "classes": (f"{realme}*",),
            "imgsz": imgsz,
        }

    def _log_no_zones_once(self) -> None:
        if getattr(self, "_no_zone_logged", False):
            return
        self._no_zone_logged = True
        self._log_script(
            "[分域] 还没有可用的外层画面 → 本轮不做识别；请先框选屏幕区域")

    def _on_busy(self, busy: bool) -> None:
        self._busy = bool(busy)
        if busy:
            self.btn_detect.setEnabled(False)
            self.btn_detect.setText("识别中…")
        else:
            self.btn_detect.setEnabled(True)
            self.btn_detect.setText("识别当前画面")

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
        """读取挂机脚本最终采用的主角色框；过期或无效时不显示。"""
        path = os.path.join(app_dir(), "realme_final_selection.json")
        try:
            age = time.time() - os.path.getmtime(path)
            if age > 0.8 or age < -2.0:
                return None
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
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
                    self._log_script(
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
                    self._log_script(
                        f"[预览] realme 本帧未检出，短时保持上一次框"
                        f"（{int((now - last['t']) * 1000)}ms ≤ {hold_ms}ms）")
        show_payload = payload + [hold_add] if hold_add is not None else list(payload)
        if final_realme is not None:
            show_payload.append(final_realme)
        self.display.set_detections(show_payload)
        # _last_payload 也包含 hold_add（realme 短时保持框），
        # 这样 _refresh_patrol_overlay 在 realme 未检出的短暂窗口还能画寻怪范围
        if hold_add is not None:
            self._last_payload = list(payload) + [hold_add]
        else:
            self._last_payload = list(payload)
        self._refresh_attack_overlay()
        self._refresh_patrol_overlay()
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
            self._log_script(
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
            line += "，推理跟不上（瓶颈=GPU/模型）"
        self._log_script(line)

    def _refresh_attack_overlay(self) -> None:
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
        # 群攻开启时：横向对称覆盖
        grp_on = bool(getattr(self, "group_attack_check", None)
                      and self.group_attack_check.isChecked())
        if grp_on and hasattr(self, "group_range_spin"):
            lateral = float(self.group_range_spin.value())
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
        final = self._final_realme_display_det()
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
            self.display.set_attack_rects(rects)
            return

        for det in getattr(self, "_last_payload", ()):
            det_name = str(det.get("name", "")).lower()
            if not det_name.startswith(name):
                continue
            x1, y1, x2, y2 = det.get("xyxy", (0, 0, 0, 0))
            _append((x1 + x2) / 2.0, (y1 + y2) / 2.0, _facing_for_det(det_name))
        self.display.set_attack_rects(rects)

    def _refresh_patrol_overlay(self) -> None:
        """以 realme 当前位置为中心画蓝色长方形（长宽=寻怪范围）。

        与攻击范围完全分开，走独立的 set_patrol_rects；
        全图巡路（patrol）模式不使用寻怪范围框，直接隐藏避免遮挡画面。
        坐标与外层预览里的 realme 框同一层（1:1 屏幕像素）。
        """
        try:
            if (hasattr(self, "mode_combo")
                    and str(self.mode_combo.currentData() or "") == "patrol"):
                self.display.set_patrol_rects([])
                return
        except Exception:
            pass
        if not hasattr(self, "patrol_range_w_spin") \
                or not hasattr(self, "patrol_range_h_spin"):
            self.display.set_patrol_rects([])
            return
        width = float(self.patrol_range_w_spin.value())
        height = float(self.patrol_range_h_spin.value())
        if width <= 0 or height <= 0:
            self.display.set_patrol_rects([])
            return
        rects = []

        def _append(cx: float, cy: float) -> None:
            rects.append((cx - width / 2.0, cy - height / 2.0, width, height))

        # 首选脚本回显的最终主角色框中心（与预览主角色框/攻击范围同源）
        final = self._final_realme_display_det()
        if final is not None:
            fx1, fy1, fx2, fy2 = (float(v) for v in final["xyxy"])
            _append((fx1 + fx2) / 2.0, (fy1 + fy2) / 2.0)
            self.display.set_patrol_rects(rects)
            return

        name = str(self.realme_class or "realme").lower().rstrip("*")
        for det in getattr(self, "_last_payload", ()):
            if not str(det.get("name", "")).lower().startswith(name):
                continue
            x1, y1, x2, y2 = (float(v) for v in det.get("xyxy", (0, 0, 0, 0)))
            _append((x1 + x2) / 2.0, (y1 + y2) / 2.0)
        self.display.set_patrol_rects(rects)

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

    def _fill_stats(self, stats: list, total: int, speed: dict) -> None:
        self.stats_table.setRowCount(len(stats))
        for row, item in enumerate(stats):
            color = class_color(item["cls_id"])
            name_item = QTableWidgetItem(item["name"])
            name_item.setForeground(color)
            font = QFont()
            font.setBold(True)
            name_item.setFont(font)
            self.stats_table.setItem(row, 0, name_item)
            self.stats_table.setItem(row, 1, QTableWidgetItem(str(item["count"])))
            self.stats_table.setItem(row, 2, QTableWidgetItem(f"{item['max_conf']:.3f}"))
        self.stats_table.resizeColumnsToContents()
        infer = speed.get("infer_ms", 0.0)
        live = self.detect_auto_check.isChecked()
        tail = f" · {'实时' if live else '按需'} · CPU 推理 {infer:.1f} ms"
        zones = speed.get("zones")
        if zones:
            tail += f" · 分域 {zones} 块"
        if speed.get("seq") is not None:
            tail += f" · 第 {speed['seq']} 帧"
        if total == 0:
            text = "未检测到目标" + tail
            if self.region is not None and not zones:
                text = "未检测到目标（未绘制任何子区域，未做识别）" + tail
            self.summary_label.setText(text)
        else:
            names = "、".join(f"{item['name']}×{item['count']}" for item in stats[:6])
            if len(stats) > 6:
                names += " 等"
            self.summary_label.setText(f"检测到 {total} 个目标：{names}" + tail)

    def _clear_stats(self) -> None:
        self.stats_table.setRowCount(0)
        self.display.clear_detections()
        self.summary_label.setText("等待图像…")
        # 预览短时保持/统计复位，停止后重新开始不沿用旧框
        self._realme_last = None
        self._realme_outer_last = None
        self._realme_center = None
        self._realme_miss_run = 0
        self._realme_stat_at = time.monotonic()
        self._realme_total = 0
        self._realme_seen = 0
        self._realme_conf_sum = 0.0
        self._realme_conf_min = 1.0
        self._realme_conf_max = 0.0
        self._realme_low = 0
        self._realme_jitter = (0.0, 0.0)
        self._realme_miss_max = 0
        self._realme_hold_n = 0

    # ------------------------------------------------------------------ #
    # 脚本
    # ------------------------------------------------------------------ #
    def _load_script(self) -> None:
        start = resource("examples")
        if not os.path.isdir(start):
            start = os.getcwd()
        path, _ = QFileDialog.getOpenFileName(
            self, "选择 Python 脚本", start, "Python 脚本 (*.py);;所有文件 (*.*)"
        )
        if path:
            self._set_script(path)

    def _set_script(self, path: str, persist: bool = True) -> None:
        self.script_path = path
        self.script_label.setText(f"脚本：{os.path.basename(path)}\n{path}")
        self._log_script(f"[脚本] 已加载 {path}（尚未运行，请确认风险后点击「运行」）")
        self._update_script_buttons()
        if persist:
            self._save_capture_config()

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

    def _update_script_buttons(self) -> None:
        # 初始化早期（控件尚未建好）由 _update_timer 触发时安全跳过
        if not (hasattr(self, "btn_run") and hasattr(self, "btn_stop")
                and hasattr(self, "risk_check") and hasattr(self, "script_runner")):
            return
        running = self.script_runner.running
        can_run = bool(self.script_path) and self.risk_check.isChecked() and not running
        self.btn_run.setEnabled(can_run)
        # 「停止」与 F12 同一条路径：只处理脚本/UGP1；
        # 预览/识别由「实时预览」开关控制，不归停止按钮管。
        ugp1_busy = hasattr(self, "ugp1") and (
            self.ugp1.running or self.ugp1.state != "disconnected")
        self.btn_stop.setEnabled(running or ugp1_busy)
        self.btn_load_script.setEnabled(not running)
        self.risk_check.setEnabled(not running)
        # 手动转发：脚本/桥接占用输出期间不可勾选；已勾选则强制停止
        if hasattr(self, "forward_check"):
            busy = running or ugp1_busy
            self.forward_check.setEnabled(not busy)
            if hasattr(self, "btn_forward_pick"):
                self.btn_forward_pick.setEnabled(not busy)
            if busy and self.forward_check.isChecked():
                self._stop_forward(
                    "脚本运行中" if running else "脚本桥接监听中")
        self._update_region_edit_lock()

    def _set_auto_check(self, checked: bool) -> None:
        """程序化同步「开始挂机」勾选，不反向触发启停。"""
        if not hasattr(self, "auto_check"):
            return
        self._auto_sync = True
        try:
            self.auto_check.setChecked(bool(checked))
        finally:
            self._auto_sync = False

    def _auto_block_reason(self) -> str:
        """勾选「开始挂机」前的启动条件（与按钮/F11 一致）。"""
        if self.script_runner.running:
            return ""
        if not self.script_path:
            return "尚未加载脚本，请先「加载 .py 脚本…」"
        if not self.risk_check.isChecked():
            return "未勾选「我已知悉风险，运行后果由我承担」"
        if self.isMinimized():
            return "程序窗口已最小化（识别已暂停），请先还原窗口"
        return ""

    def _on_auto_toggle(self, checked: bool) -> None:
        """「开始挂机」：勾选=走同一套启动入口，取消=走同一套停止入口。"""
        if self._auto_sync:
            return
        if not checked:
            if self.script_runner.running:
                self._log_script("[挂机] 取消勾选 → 停止脚本")
                self._stop_script()
            else:
                self._log_script("[挂机] 取消勾选（当前没有脚本在运行）")
            self._set_auto_check(False)
            return
        if self.script_runner.running:
            self._set_auto_check(True)
            return
        reason = self._auto_block_reason()
        if reason:
            self._log_script(f"[挂机] 未启动：{reason}")
            self.statusBar().showMessage(f"未启动：{reason}")
            self._set_auto_check(False)
            self._update_script_buttons()
            return
        self._log_script("[挂机] 勾选「开始挂机」→ 启动脚本")
        self._run_script()
        if not self.script_runner.running:
            self._log_script("[挂机] 启动失败，已自动取消勾选")
            self.statusBar().showMessage("脚本启动失败，已取消「开始挂机」")
            self._set_auto_check(False)
            self._update_script_buttons()

    def _prepare_link(self) -> None:
        """「运行」= 只做链路准备：启动桥接监听 + 主程序执行插件指令。

        不启动挂机脚本、不触发识别；串口只在真正收到 move_px/click 时才懒打开。
        转发归属切到主程序，脚本运行时会再切回脚本。
        """
        self._stop_all_active = False     # 用户重新开始：允许转发回调恢复
        # 转发前提：鼠标输出总开关必须开启；未勾选时自动勾上并记录
        if hasattr(self, "ugp1_mouse_output_check") \
                and not self.ugp1_mouse_output_check.isChecked():
            self.ugp1_mouse_output_check.setChecked(True)
            self._log_script("[链路] 已自动勾选「鼠标输出」以执行插件指令")
        self._auto_connect_ugp1()
        if hasattr(self, "ugp1"):
            self.ugp1.set_mouse_forward(True)
        self._log_script(
            "[链路] 已准备：桥接监听中，插件 move_px/click 由主程序执行（脚本未运行）")

    def _run_link(self) -> None:
        """点「运行」：只准备链路，不启动脚本、不做识别。"""
        self._prepare_link()
        self.statusBar().showMessage(
            "链路已准备：插件指令由主程序执行；勾选「开始挂机」才启动脚本")

    def _resume_main_forward(self) -> None:
        """脚本停止/退出后：把转发交回主程序（若桥接仍在监听/连接）。

        「停止」按钮与 F12 共用同一条彻底停止路径，都会把 _stop_all_active 置位，
        此时不恢复转发。
        """
        if getattr(self, "_stop_all_active", False):
            return
        if not hasattr(self, "ugp1"):
            return
        if self.ugp1.state in ("connected", "listening"):
            self.ugp1.set_mouse_forward(True)
            self._log_script("[转发] 脚本已停止 → 转发交回主程序（串口按需重新打开）")
        else:
            self._log_script("[转发] 脚本已停止（桥接未监听，不恢复主程序转发）")

    # ------------------------------------------------------------------ #
    # 手动键鼠转发
    # ------------------------------------------------------------------ #
    def _forward_block_reason(self) -> str:
        if self.script_runner.running:
            return "脚本运行中"
        if hasattr(self, "ugp1") and (self.ugp1.running
                                      or self.ugp1.state != "disconnected"):
            return "脚本桥接监听中（自动输入占用输出）"
        return ""

    def _forward_client_rect(self, hwnd: int):
        if not hwnd:
            return None
        try:
            return window_client_rect(int(hwnd))
        except Exception:
            return None

    def _resolve_forward_hwnd(self) -> int:
        """目标窗口：记住的句柄 → 记住的标题 → 窗口抓取句柄 → Moonlight 窗口。"""
        hwnd = int(getattr(self, "forward_hwnd", 0) or 0)
        if hwnd and self._forward_client_rect(hwnd) is not None:
            return hwnd
        # 句柄失效（程序重启后窗口句柄会变）：用记住的标题重新定位
        title = str(getattr(self, "forward_title", "") or "").strip()
        if title:
            try:
                for win in list_windows():
                    if str(win.get("title") or "") == title:
                        return int(win["hwnd"])
            except Exception:
                pass
        if self.capture_source == "window":
            cap_hwnd = int(self.capture_config.get("hwnd") or 0)
            if cap_hwnd and self._forward_client_rect(cap_hwnd) is not None:
                if not self.forward_title:
                    try:
                        self.forward_title = window_title(cap_hwnd)
                    except Exception:
                        pass
                return cap_hwnd
        try:
            for win in list_windows():
                if "moonlight" in str(win.get("title") or "").lower():
                    self.forward_title = str(win.get("title") or "")
                    return int(win["hwnd"])
        except Exception:
            pass
        return 0

    def _refresh_forward_window_label(self) -> None:
        label = getattr(self, "forward_window_label", None)
        if label is None:
            return
        hwnd = int(getattr(self, "forward_hwnd", 0) or 0)
        title = str(getattr(self, "forward_title", "") or "")
        if hwnd:
            label.setText(f"目标窗口：{title or '未命名'}（0x{hwnd:X}）")
        else:
            label.setText("目标窗口：未选择（启用时自动尝试 Moonlight 窗口）")

    def _pick_forward_window(self) -> None:
        wins = list_windows()
        if not wins:
            QMessageBox.information(self, "选择目标窗口",
                                    "没有找到带标题的可见窗口。")
            return
        # 把 Moonlight 串流窗口排到最前并默认选中，避免用户误选成自己的
        # 程序窗口——选成自己窗口后，一切到 Moonlight 操作门控就会暂停。
        def _moonlight_rank(w):
            return 0 if "moonlight" in str(w.get("title") or "").lower() else 1
        wins = sorted(wins, key=_moonlight_rank)
        labels = []
        for w in wins:
            tag = "★ 推荐（Moonlight）" if _moonlight_rank(w) == 0 else ""
            labels.append(f"{w['title']}    (0x{w['hwnd']:X})  {tag}".rstrip())
        default = 0
        for i, w in enumerate(wins):
            if _moonlight_rank(w) == 0:
                default = i
                break
        label, ok = QInputDialog.getItem(
            self, "选择目标窗口",
            "接收键鼠的目标窗口（只有该窗口在前台时才转发）：",
            labels, default, False)
        if not ok or not label:
            return
        try:
            win = wins[labels.index(label)]
        except ValueError:
            return
        self.forward_hwnd = int(win["hwnd"])
        self.forward_title = str(win.get("title") or "")
        self._refresh_forward_window_label()
        self._save_key_config_now()
        if self.manual_forwarder.running:
            rect = self._forward_client_rect(self.forward_hwnd)
            if rect is not None:
                self.manual_forwarder.set_target(self.forward_hwnd, rect)
        self._log_script(
            f"[转发] 目标窗口已设为 {self.forward_title}"
            f"（0x{self.forward_hwnd:X}）")

    def _on_forward_toggled(self, checked: bool) -> None:
        if getattr(self, "_forward_sync", False):
            return
        if not checked:
            self._stop_forward("用户取消")
            return
        reason = self._forward_block_reason()
        if reason:
            self._log_script(f"[转发] 无法启用：{reason}")
            self._stop_forward(reason)
            return
        hwnd = self._resolve_forward_hwnd()
        if not hwnd:
            self._log_script(
                "[转发] 无法启用：没有可用目标窗口，请先点「选择…」")
            self._stop_forward("没有目标窗口")
            return
        rect = self._forward_client_rect(hwnd)
        if rect is None:
            self._log_script(
                f"[转发] 无法启用：目标窗口 0x{hwnd:X} 客户区无效或已最小化")
            self._stop_forward("目标窗口不可用")
            return
        self.forward_hwnd = int(hwnd)
        if not self.forward_title:
            try:
                self.forward_title = window_title(hwnd)
            except Exception:
                pass
        self._refresh_forward_window_label()
        self.forward_status.setText("状态：正在连接串口…")
        ok, msg = self.manual_forwarder.start(hwnd, rect)
        if not ok:
            self._log_script(f"[转发] 启用失败：{msg}")
            self._stop_forward("启用失败")
            return
        self._log_script(
            f"[转发] 已启用：目标窗口 {self.forward_title or '未命名'}"
            f"（0x{hwnd:X}），物理输出串口；仅该窗口前台时转发")
        self._update_forward_status_label()
        self._update_region_edit_lock()

    def _stop_forward(self, reason: str) -> None:
        forwarder = getattr(self, "manual_forwarder", None)
        if forwarder is not None and forwarder.running:
            try:
                forwarder.stop(reason)
            except Exception as exc:  # noqa: BLE001 - 停止流程不中断
                self._log_script(
                    f"[转发] 停止异常：{type(exc).__name__}: {exc}")
        # 键鼠转发结束后交接光标落点：OBS/UM 下一次拟人化移动从转发最后位置起步
        # 用归一化 (u,v) + 内容区换算（与脚本指针模型同口径，避免横向 ~50px 偏差）。
        if forwarder is not None:
            try:
                norm = forwarder.last_cursor_norm()
            except Exception:
                norm = None
            if norm is not None:
                ugp1 = getattr(self, "ugp1", None)
                note = (getattr(ugp1, "note_remote_norm", None)
                        if ugp1 is not None else None)
                if callable(note):
                    try:
                        note(norm[0], norm[1])
                    except Exception:
                        pass
        self._forward_sync = True
        try:
            if (hasattr(self, "forward_check")
                    and self.forward_check.isChecked()):
                self.forward_check.setChecked(False)
        finally:
            self._forward_sync = False
        self._update_forward_status_label()
        self._update_region_edit_lock()

    def _refresh_forward_status(self) -> None:
        forwarder = getattr(self, "manual_forwarder", None)
        if forwarder is None or not forwarder.running:
            self._update_forward_status_label()
            return
        hwnd = int(getattr(self, "forward_hwnd", 0) or 0)
        rect = self._forward_client_rect(hwnd)
        # 客户区一时取不到（被遮挡/最小化/API 抖动）时不要把目标清零：
        # 清零会让门控误判成「未选择目标窗口」并补零帧，点击就丢了。
        if rect is not None:
            forwarder.set_target(hwnd, rect)
        self._update_forward_status_label()

    def _update_forward_status_label(self) -> None:
        label = getattr(self, "forward_status", None)
        if label is None:
            return
        forwarder = getattr(self, "manual_forwarder", None)
        if forwarder is None or not forwarder.running:
            label.setText("状态：未启用")
            return
        label.setText(f"状态：{forwarder.status_text}")

    def _on_forward_failed(self, message: str) -> None:
        self._log_script(f"[转发] 已自动停止：{message}")
        self._stop_forward("转发故障")

    def _run_script(self) -> None:
        """「开始挂机」/F11：准备链路后启动挂机脚本，并把转发交给脚本。"""
        if not self.script_path:
            return
        if self.script_runner.running:
            return
        self._log_script(
            "[输入] 本次脚本输入后端="
            f"{self._backend_label(str(self.key_config.get('input_backend') or 'serial'))}")
        # 手动转发必须先停：同一根串口只能有一个整帧写者
        self._stop_forward("脚本启动")
        self._prepare_link()
        # 转发交给脚本：先关主程序转发，再主动释放串口，避免与脚本抢 COM 口
        if hasattr(self, "ugp1"):
            self.ugp1.set_mouse_forward(False)
        try:
            self.core.close_serial("转发交给脚本")
        except Exception as exc:  # noqa: BLE001 - 释放失败不阻断启动，只记录
            self._log_script(f"[转发] 释放串口失败（继续启动脚本）：{exc}")
        self._log_script(
            "[转发] 脚本启动 → 转发交给脚本；主程序已停止串口鼠标发送")
        try:
            self.script_runner.start(self.script_path)
        except Exception as exc:
            QMessageBox.critical(self, "脚本启动失败", f"{type(exc).__name__}: {exc}")
            self._log_script(f"[脚本] 启动失败: {exc}")
            self._set_auto_check(False)
            self._update_script_buttons()
            return
        self._set_auto_check(True)
        self._update_script_buttons()
        self.statusBar().showMessage("脚本运行中，按 F12 或「停止」可中断")

    # ------------------------------------------------------------------ #
    # 脚本桥接（TCP NDJSON 服务）
    # ------------------------------------------------------------------ #
    def _set_ugp1_status(self, text: str) -> None:
        self.ugp1_status_label.setText(f"状态：{text}")

    def _update_ugp1_buttons(self) -> None:
        listening = bool(self.ugp1.running)
        self.btn_ugp1_listen.setEnabled(not listening)
        self.btn_ugp1_stop.setEnabled(listening)

    def _stop_ugp1_if_active(self, reason: str) -> None:
        if self.ugp1.running or self.ugp1.state != "disconnected":
            self._ugp1_mute_notify = True     # 停止脚本 / F12 是主动停止
            try:
                self.ugp1.stop(reason)
            finally:
                self._ugp1_mute_notify = False
            self._update_ugp1_buttons()

    def _bridge_target_rect(self):
        """桥接坐标映射基准：目标窗口客户区（桌面绝对坐标）。

        优先用「手动键鼠转发」选定的目标窗口；没有配置时退回当前识别区，
        保证插件发来的画面像素坐标始终能换成一个屏幕点。
        """
        hwnd = self._resolve_forward_hwnd()
        rect = self._forward_client_rect(hwnd) if hwnd else None
        if rect is not None:
            return rect
        return self._outer_screen_rect()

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

    def _connect_ugp1(self) -> None:
        if self.ugp1.running:
            return
        self._save_key_config_now()
        self.ugp1.set_gain(self.ugp1_gain_spin.value(), log=False)
        host = self.ugp1_host_edit.text().strip() or BRIDGE_DEFAULT_HOST
        port = int(self.ugp1_port_spin.value())
        self._ugp1_mute_notify = True         # 重启监听内部的 stop 不是断线
        try:
            ok = self.ugp1.start(host, port)
        finally:
            self._ugp1_mute_notify = False
        if ok:
            self._log_script(
                f"[桥接] 开始监听 {host}:{port}；"
                "OBS 插件 Script Bridge Host/Port 指到这里即可")
        self._update_ugp1_buttons()

    def _auto_connect_ugp1(self) -> None:
        """运行脚本时自动开始监听：复用「启动监听」按钮的同一套逻辑。

        已在监听时跳过；任何异常只记日志，绝不阻断脚本启动。
        """
        if self.ugp1.running:
            self._log_script("[桥接] 自动监听：已在监听，跳过重复启动")
            return
        try:
            self._connect_ugp1()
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

    # ---- UGP1 断线提醒（企业微信） ---- #
    def _handle_ugp1_notify_state(self, state: str, detail: str) -> None:
        """只在“连过之后又断开且持续 3s 未恢复”时提醒，避免自动重连抖动刷屏。"""
        if state == "connected":
            was_alerted = self._ugp1_alert_sent
            self._ugp1_down_timer.stop()
            self._ugp1_alert_pending = False
            self._ugp1_alert_sent = False
            self._ugp1_was_connected = True
            if was_alerted:
                self._notify_ugp1_async("OBS 脚本桥接已恢复", "[桥接恢复]")
            return
        if state != "disconnected":
            return                    # connecting：重连中，不改变上面的判定
        if self._ugp1_mute_notify:
            # 手动断开 / 停止脚本 / F12 / 关窗 / start 内部重连：主动停止，不提醒
            self._ugp1_down_timer.stop()
            self._ugp1_alert_pending = False
            self._ugp1_alert_sent = False
            self._ugp1_was_connected = False
            return
        if not self._ugp1_was_connected:
            return                    # 从未连上过：初次连接失败不提醒
        self._ugp1_was_connected = False
        self._ugp1_alert_pending = True
        self._ugp1_down_detail = str(detail or "")
        self._ugp1_down_timer.start(UGP1_DOWN_DEBOUNCE_MS)

    def _on_ugp1_down_timeout(self) -> None:
        """断开已持续 3s：仍然没连上才发一条；60s 内不重复发。"""
        if not self._ugp1_alert_pending:
            return
        self._ugp1_alert_pending = False
        if self.ugp1.state == "connected":
            return
        now = time.monotonic()
        if now - self._ugp1_last_alert_at < UGP1_ALERT_COOLDOWN_S:
            self._log_script("[UGP1] 断线已持续 3s，但距上次提醒不足 60s，本次不重复发送")
            return
        self._ugp1_last_alert_at = now
        self._ugp1_alert_sent = True
        detail = f"（{self._ugp1_down_detail}）" if self._ugp1_down_detail else ""
        self._notify_ugp1_async(f"OBS 脚本桥接已断开{detail}", "[桥接]")
