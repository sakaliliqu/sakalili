# -*- coding: utf-8 -*-
"""串口/ESP32、鍵鼠輸入轉發、設定持久化與系統生命週期 Mixin。"""

from __future__ import annotations

from .main_window_shared import *  # noqa: F401,F403


class MainWindowIOMixin:

    # ================================================================== #
    # 基础设施
    # ================================================================== #
    def _wheel_safe(self, *widgets) -> None:
        """数值输入框 / 下拉框：滚轮不改值，滚动交给最近的滚动面板。"""
        for widget in widgets:
            widget.installEventFilter(self._wheel_filter)

    def _setup_monitor(self) -> None:
        ok = self.monitor.start()
        if ok:
            self.monitor.on_panic(lambda: self.bridge.panic.emit())
            self.monitor.on_start(lambda: self.bridge.start_script.emit())
            # H7: 主进程异步发信号切出 WH_KEYBOARD_LL 钩子线程再写子进程 stdin 管道，
            # 避免钩子内抢锁/阻塞超 300ms 被系统静默卸载（子进程侧带 200ms 防抖）
            self.monitor.on_pause(lambda: self.bridge.toggle_pause.emit())
            self._log_script(
                f"[监听] 全局热键已就绪：{self.monitor.start_key.upper()} 启动脚本、"
                f"{self.monitor.pause_key.upper()} 人工抢权暂停、"
                f"{self.monitor.panic_key.upper()} 急停（只监听不拦截，"
                "按键仍会传给前台游戏）")
        else:
            self._log_script(
                f"[监听] 键鼠全局监听启动失败: {self.monitor.error} → "
                "F11 启动 / F10 暂停 / F12 急停热键都不可用，只能用界面上的「运行」「停止」按钮")

    def _log_zone_infer_mode(self) -> None:
        """分域检测的格局只在变化时打一条，避免每次拖动都刷屏。"""
        parts, sig = [], []
        # 整块外层区域同时跑 monster / realme（攻击判定用）；子区域不再参与裁图
        if self.region is not None:
            if self.frame is not None:
                fh, fw = self.frame.shape[:2]
            else:
                fw, fh = int(self.region[2]), int(self.region[3])
            minsz = zone_imgsz("outer", fw, fh)
            parts.append(f"outer→{'/'.join(self._outer_classes())}"
                         f"（整块外层区域 {fw}×{fh} @imgsz={minsz}，按训练尺度换算）")
            sig.append(("outer", "full", fw, fh, minsz))
        for name in ("me",):
            rect = self.zones.get(name)
            if not rect:
                continue
            w, h = int(rect[2]), int(rect[3])
            parts.append(f"小地图→纯CV（黄菱形/红圆/橙圆，{w}×{h}）")
            sig.append(("me", w, h, 0, 0.0))
        if tuple(sig) == getattr(self, "_zone_infer_sig", None):
            return
        self._zone_infer_sig = tuple(sig)
        if not parts:
            self._log_script("[分域] 还没有外层区域 → 不做识别：请先框选屏幕区域")
            return
        self._no_zone_logged = False
        self._log_script(
            "[分域] 整块外层区域推理 monster*/realme；小地图只做纯 CV："
            + "，".join(parts)
            + "；未绘制的小地图对应功能不启用")

    @staticmethod
    def _atomic_write_json(path: str, payload, indent: int = 2) -> None:
        """P2-H10: 原子 JSON 落盘（.tmp + allow_nan=False + flush + fsync + replace）。"""
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=indent, allow_nan=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)

    def _save_zones(self) -> None:
        """把屏幕模式的外层 + 子区域（屏幕绝对坐标）写入 zones.json。

        窗口抓取时外层是窗口客户区、屏幕坐标随窗口移动而变，写进 zones.json
        只会在下次屏幕框选时误导，因此窗口模式不落盘。
        采集卡/LKVM 的识别区域与子区域是画面像素，改存 capture_config.json，
        这里不写，避免两套坐标语义混在同一个文件里。
        """
        if not self.region or self.capture_source != "screen":
            return
        ox, oy = self.region[0], self.region[1]
        data = {"outer": [int(v) for v in self.region], "zones": {}}
        for name, rect in self.zones.items():
            if rect:
                data["zones"][name] = [ox + int(rect[0]), oy + int(rect[1]),
                                       int(rect[2]), int(rect[3])]
        try:
            self._atomic_write_json(self._zones_config_path(), data, indent=2)
        except (OSError, TypeError, ValueError):
            pass
    def _log_restored_selection(self) -> None:
        """恢复完成后打一条汇总，说明本次沿用了上次哪些选择。"""
        dbg = lambda msg: self._log_verbose(f"[DEBUG] {msg}")
        dbg(f"_log_restored_selection 被调用, region={bool(self.region)}")
        if not self.region:
            return
        label = {"screen": "屏幕区域", "window": "窗口",
                 "camera": "采集卡", "lkvm": "LKVM"}.get(
                     self.capture_source, self.capture_source)
        x, y, w, h = (int(v) for v in self.region)
        zone = self.zones.get("me")
        ropes_cfg = list(self.key_config.get("rope_lines") or [])
        if not ropes_cfg and self.key_config.get("rope_line"):
            ropes_cfg = [self.key_config.get("rope_line")]
        has_rope = bool(ropes_cfg)
        has_tp = bool(self.key_config.get("teleport_points"))
        has_safe = bool(self.key_config.get("safe_zones"))
        dbg(f"zone(me)={zone} ropes={len(ropes_cfg)} tp={has_tp} safe={has_safe}")
        zone_text = (f"小地图 x={zone[0]}, y={zone[1]}, {zone[2]}×{zone[3]}"
                     if zone else "小地图未设置")
        self._log_script(
            f"[启动恢复] 已恢复上次选择：抓取源={label}，"
            f"识别区域 x={x}, y={y}, {w}×{h}（{zone_text}）")

        # === 双层挂机：恢复绳子和安全区到 display ===
        # key_config 存小地图局部坐标，display 要加 zone(lx,ly) 图像偏移
        restored_flag = getattr(self, "_dual_overlays_restored", False)
        dbg(f"恢复检查: zone={zone is not None} restored_flag={restored_flag}")
        if zone and not restored_flag:
            lx, ly = float(zone[0]), float(zone[1])
            restored_count = 0
            rope_list = []
            for rope in ropes_cfg:
                try:
                    p1, p2 = rope.get("p1"), rope.get("p2")
                    if p1 and p2:
                        rope_list.append((
                            (float(p1[0]) + lx, float(p1[1]) + ly),
                            (float(p2[0]) + lx, float(p2[1]) + ly)))
                except (TypeError, ValueError, IndexError) as e:
                    dbg(f"rope 恢复异常: {e}")
            if rope_list:
                self.display.set_rope_lines(rope_list)
                restored_count += 1
                self._log_script(
                    f"[双层挂机] 已恢复 {len(rope_list)} 根绳子")
            tp_list = []
            for tp in self.key_config.get("teleport_points") or []:
                try:
                    tp_list.append((float(tp.get("x", 0)) + lx,
                                    float(tp.get("y", 0)) + ly))
                except (TypeError, ValueError) as e:
                    dbg(f"tp 恢复异常: {e}")
            if tp_list:
                self.display.set_teleport_points(tp_list)
                restored_count += 1
                self._log_script(
                    f"[双层挂机] 已恢复 {len(tp_list)} 个瞬移点")
            dp_list = []
            for dp in self.key_config.get("drop_points") or []:
                try:
                    dp_list.append((float(dp.get("x", 0)) + lx,
                                    float(dp.get("y", 0)) + ly))
                except (TypeError, ValueError) as e:
                    dbg(f"drop 恢复异常: {e}")
            if dp_list:
                self.display.set_drop_points(dp_list)
                restored_count += 1
                self._log_script(
                    f"[双层挂机] 已恢复 {len(dp_list)} 个下跳点")
            safes = self.key_config.get("safe_zones") or []
            if safes:
                try:
                    safe_list = [
                        (float(s.get("x", 0)) + lx, float(s.get("y", 0)) + ly,
                         float(s.get("w", 0)), float(s.get("h", 0)))
                        for s in safes if isinstance(s, dict)
                    ]
                    dbg(f"恢复 safe_zones: {safe_list}")
                    if safe_list:
                        self.display.set_safe_zones(safe_list)
                        restored_count += 1
                        self._log_script(
                            f"[双层挂机] 已恢复 {len(safe_list)} 个安全区")
                except (TypeError, ValueError) as e:
                    dbg(f"safe 恢复异常: {e}")
            self._sync_combat_fence_overlay(zone)
            self._dual_overlays_restored = True
            dbg(f"恢复完成, restored_count={restored_count}")
        else:
            dbg(f"恢复被跳过: zone={zone is not None} flag={restored_flag}")

    def _refresh_zone_label(self) -> None:
        lines = []
        for name in list(self.zones.keys()):
            rect = self.zones.get(name)
            label = ZONE_LABELS.get(name, name)
            if rect is None:
                lines.append(f"{label}：未绘制")
                continue
            x, y, w, h = rect
            if self.region:
                ox, oy = self._outer_origin_screen()
                lines.append(
                    f"{label}：画面内 x={x}, y={y}, {w}×{h}；"
                    f"屏幕 x={ox + x}, y={oy + y}")
            else:
                lines.append(f"{label}：x={x}, y={y}, {w}×{h}（没有外层区域）")
        lines.append("在左侧预览图上拖拽绘制；拖动内部可移动，拖边角可缩放，右键清除当前目标。")
        self.sub_label.setText("\n".join(lines))

    def _refresh_sub_label(self) -> None:
        """兼容旧方法名。"""
        self._refresh_zone_label()


    def _on_clear_rope(self) -> None:
        self._rope_pick_p1 = None
        if hasattr(self, "btn_pick_rope"):
            self.btn_pick_rope.setText("取绳点：开始")
        if hasattr(self, "display"):
            self.display.set_rope_lines([])
        self.key_config["rope_line"] = None
        self.key_config["rope_lines"] = []
        self._save_key_config_now()
        self._publish_minimap()
        self._refresh_dual_info_label()
        self._log_script("[双层挂机] 所有绳子已清除")

    def _on_clear_teleports(self) -> None:
        if hasattr(self, "display"):
            self.display.set_teleport_points([])
        self.key_config["teleport_points"] = []
        self._save_key_config_now()
        self._publish_minimap()
        self._refresh_dual_info_label()
        self._log_script("[双层挂机] 所有瞬移点已清除")

    def _dual_geometry_payload(self) -> dict:
        """绳子区域的导出内容：只含绳子 / 瞬移点 / 下跳点 / 安全区。

        这些点都是小地图局部坐标（0..zone_w / 0..zone_h），因此附带
        zone_w / zone_h 供导入时按当前小地图尺寸等比缩放；
        不包含识别框 / 小地图区域 / 挂机模式等其它标签页的参数。
        """
        zone = self.zones.get("me")
        zw = int(zone[2]) if zone is not None else 0
        zh = int(zone[3]) if zone is not None else 0
        ropes = [dict(r) for r in (self.key_config.get("rope_lines") or [])]
        if not ropes and self.key_config.get("rope_line"):
            ropes = [dict(self.key_config.get("rope_line"))]
        return {
            "type": "minimap_geometry",
            "version": 3,
            "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "zone_w": zw,
            "zone_h": zh,
            "rope_lines": ropes,
            "teleport_points": [
                dict(p) for p in (self.key_config.get("teleport_points") or [])],
            "drop_points": [
                dict(p) for p in (self.key_config.get("drop_points") or [])],
            "safe_zones": [
                dict(s) for s in (self.key_config.get("safe_zones") or [])],
        }

    def _refresh_dual_info_label(self) -> None:
        """刷新绳子 / 瞬移点 / 安全区状态标签。"""
        ropes = self.key_config.get("rope_lines") or []
        if not ropes and self.key_config.get("rope_line"):
            ropes = [self.key_config.get("rope_line")]
        tps = self.key_config.get("teleport_points") or []
        dps = self.key_config.get("drop_points") or []
        safes = self.key_config.get("safe_zones") or []
        rope_text = f"{len(ropes)} 根" if ropes else "未设置"
        tp_text = f"{len(tps)} 个" if tps else "未设置"
        dp_text = f"{len(dps)} 个" if dps else "未设置"
        safe_text = f"{len(safes)} 个" if safes else "未设置"
        self.dual_info_label.setText(
            f"绳子：{rope_text} | 瞬移点：{tp_text} | "
            f"下跳点：{dp_text} | 安全区：{safe_text}")

    @staticmethod
    def _backend_label(value: str) -> str:
        v = str(value).strip().lower()
        if v == "serial":
            return "物理输出（串口 ESP32-S3）"
        if v == "background":
            return "窗口后台 PostMessage"
        return "前台 SendInput"

    def _serial_port_value(self) -> str:
        combo = getattr(self, "serial_port_combo", None)
        if combo is None:
            return str(self.key_config.get("serial_port") or "")
        data = combo.currentData()
        if data:
            return str(data).strip()
        text = combo.currentText().strip()
        return text.split()[0] if text else ""

    def _refresh_serial_ports(self, *_args, initial: bool = False) -> None:
        """重新列出可用串口；保留当前选择，没选时自动挑 USB 串口。"""
        combo = getattr(self, "serial_port_combo", None)
        if combo is None:
            return
        ports = serial_available_ports()
        current = "" if initial else self._serial_port_value()
        if not current:
            current = str(self.key_config.get("serial_port") or "")
        combo.blockSignals(True)
        combo.clear()
        for p in ports:
            desc = str(p.get("description") or "")
            combo.addItem(f"{p['device']}  {desc}".strip(), p["device"])
        target = current
        if not target and ports:
            target = pick_serial_port("")
        if target:
            idx = combo.findData(target)
            if idx >= 0:
                combo.setCurrentIndex(idx)
            else:
                combo.setEditText(target)
        combo.blockSignals(False)
        if not initial:
            self._on_serial_port_changed()

    def _on_serial_port_changed(self, *_args) -> None:
        if not hasattr(self, "core") or not hasattr(self, "backend_combo"):
            return
        if str(self.backend_combo.currentData() or "") == "serial":
            port = self._serial_port_value()
            self.core.set_backend("serial", log=False, serial_port=port)
            info = self.core.backend_info()
            self._log_script(
                f"[输入] 物理输出串口：{port or '自动'}（{info.get('label')}）")
            if info.get("fallback_reason"):
                self._log_script(
                    f"[输入] 串口不可用：{info['fallback_reason']}；"
                    "脚本实际走前台 SendInput")
        self._save_key_config_now()

    def _on_backend_changed(self, _index: int = -1) -> None:
        """输入后端选择：切换时先写一条明确日志，再落盘。"""
        # 切换后端会关闭物理串口句柄，手动转发必须先停
        self._stop_forward("输入后端切换")
        value = str(self.backend_combo.currentData() or "serial")
        old = str(self.key_config.get("input_backend") or "serial")
        port = self._serial_port_value() if value == "serial" else None
        if value != old:
            self._log_script(
                f"[输入] 输入后端切换：{self._backend_label(old)} → "
                f"{self._backend_label(value)}"
                "（脚本下次启动生效；UGP1 桥接立即生效）")
            if hasattr(self, "ugp1"):
                self.ugp1.reset_cursor_model("输入后端切换")
        self.core.set_backend(value, log=False, serial_port=port)
        if value == "serial":
            info = self.core.backend_info()
            self._log_script(
                f"[输入] 物理输出串口：{port or '自动'}（{info.get('label')}）")
            if info.get("fallback_reason"):
                self._log_script(
                    f"[输入] 串口不可用：{info['fallback_reason']}；"
                    "脚本实际走前台 SendInput")
        self._save_key_config_now()

    def _realme_name_tpl_path(self) -> str:
        safe = "".join(
            ch if (ch.isalnum() or ch in "-_") else "_"
            for ch in str(self.realme_name_edit.text().strip() or "realme"))
        return os.path.join(app_dir(), "realme_name_%s.png" % safe)

    def _refresh_realme_name_status(self) -> None:
        if not hasattr(self, "realme_name_status"):
            return
        path = self._realme_name_tpl_path()
        if os.path.exists(path):
            self.realme_name_status.setText("已学习：%s" % os.path.basename(path))
        else:
            self.realme_name_status.setText("未学习（不影响识别，仅少一个加分信号）")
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

    def _on_potion_enabled_toggled(self, checked: bool = False) -> None:
        self._save_key_config_now()
        self._sync_potion_enabled_state(log=True)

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

    def _fallback_to_screen(self) -> None:
        """采集卡不可用：把下拉框与抓取源切回屏幕，避免卡在失败状态。"""
        index = self.capture_mode_combo.findData("screen")
        if index >= 0 and self.capture_mode_combo.currentIndex() != index:
            self.capture_mode_combo.blockSignals(True)
            self.capture_mode_combo.setCurrentIndex(index)
            self.capture_mode_combo.blockSignals(False)
        self._set_capture_source("screen")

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
        self._stop_lkvm_reader()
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

    def _toggle_freeze(self, checked: bool) -> None:
        self.frozen = checked
        if checked:
            self.capture_timer.stop()
            self.display.set_badge("已冻结")
        else:
            self.display.set_badge("")
            self._update_timer()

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

    def _on_tick(self) -> None:
        # LKVM 读取端：后台线程已在取帧，这里只把最新帧送进现有预览/识别流程
        if self.capture_source == "lkvm":
            self._tick_lkvm()
        elif self.capture_source == "camera":
            self._tick_camera()
        elif self.capture_source == "window":
            if self.window_capturer is not None and self._tick_window():
                return
            if self._window_client is None:
                return
            # 窗口抓取失败且已知上次客户区坐标：真正回退到外层区域的全屏裁切
            if self.region is None or not self._ensure_screen_capturer():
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
        else:
            if self.region is None or not self._ensure_screen_capturer():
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

    def _fill_stats(self, stats: list, total: int, speed: dict) -> None:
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

    def _set_auto_check(self, checked: bool) -> None:
        """程序化同步「开始挂机」勾选，不反向触发启停。"""
        if not hasattr(self, "auto_check"):
            return
        self._auto_sync = True
        try:
            self.auto_check.setChecked(bool(checked))
        finally:
            self._auto_sync = False

    def _resume_main_forward(self) -> None:
        """脚本停止/退出后：把转发交回主程序（若桥接仍在监听/连接）。

        「停止」按钮与 F12 共用同一条彻底停止路径，都会把 _stop_all_active 置位，
        此时不恢复转发。若脚本仍在运行或后台清键线程尚未退出，严禁宿主抢回 COM4。
        """
        if getattr(self, "_closing", False) or getattr(self, "_stop_all_active", False):
            return
        if self.script_runner.running:
            return
        wait_idle = getattr(self.script_runner, "wait_release_idle", None)
        if (callable(wait_idle) and not wait_idle(0.0)) or self._is_release_active():
            QTimer.singleShot(200, self._resume_main_forward)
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
        except (Exception, PhysicalOutputLost) as exc:  # noqa: BLE001 - 停止流程不因补发失败中断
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

    def _is_release_active(self) -> bool:
        with self._release_lock:
            t = self._release_thread
            return bool(self._release_req is not None or (t is not None and t.is_alive()))

    def _wait_release_done(self, timeout: float = 3.0, cancel_pending: bool = False) -> bool:
        """等待脚本侧与宿主侧后台补发线程全部退出，避免重启脚本时与旧释放线程抢 COM4。"""
        deadline = time.monotonic() + max(0.0, float(timeout))
        if cancel_pending:
            with self._release_lock:
                self._release_req = None
        wait_idle = getattr(self.script_runner, "wait_release_idle", None)
        ok = True
        if callable(wait_idle):
            rem = max(0.0, deadline - time.monotonic())
            try:
                ok = bool(wait_idle(rem)) and ok
            except Exception:
                pass
        with self._release_lock:
            t = self._release_thread
        if t is not None and t is not threading.current_thread() and t.is_alive():
            rem = max(0.0, deadline - time.monotonic())
            t.join(timeout=rem)
            if t.is_alive():
                ok = False
        return ok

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
                if self.script_runner.running:
                    close_when_done = False
                    break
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
                if self.script_runner.running:
                    close_when_done = False
                    break
                try:
                    self._force_release_input(reason, close_after=False)  # 只补发
                except (Exception, PhysicalOutputLost) as exc:  # noqa: BLE001 - 停止流程不因补发失败中断
                    self._log_script(
                        f"[释放] {reason}：后台补发异常：{type(exc).__name__}: {exc}")
            # 全部补发做完，最后只关一次串口（停止/急停 close_after=True）
            if close_when_done and not self.script_runner.running:
                try:
                    self.core.close_serial("停止流程：补发完成后关闭")
                except (Exception, PhysicalOutputLost) as exc:  # noqa: BLE001
                    self._log_script(
                        f"[释放] 关闭串口失败：{type(exc).__name__}: {exc}")
            with self._release_lock:
                if self._release_req is None:
                    self._release_thread = None
                    return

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
                     "安全区", "离区提醒", "测谎检测", "测谎"):
                return "识别画面"
        return "其他"

    def _is_verbose_log_enabled(self) -> bool:
        """跨线程安全读取详细日志开关：只读纯布尔属性，不直接访问 Qt 控件。"""
        v = getattr(self, "_ui_verbose_log", None)
        if v is not None:
            return bool(v)
        return bool(getattr(self, "key_config", {}).get("ui_verbose_log", False))

    @staticmethod
    def _is_noisy_log_line(line: str) -> bool:
        """非关键/刷屏日志判定：未勾选「详细日志」时从界面隐藏。"""
        s = str(line or "")
        body = (s[9:] if len(s) >= 9 and s[2:3] == ":" and s[5:6] == ":" and s[8:9] == " "
                else s)
        noisy_prefixes = (
            "[全图·画布]",
            "[全图·参考]",
            "[全图·对齐]",
            "[全图·采集]",
            "[全图·影子]",
            "[全图·对照]",
            "[全图·阶段]",
            "[全图·路径]",
            "[P9·状态]",
            "[预览]",
            "[DEBUG]",
            "[地图·插桩]",
            "· [",
            "▶ 执行 ",
        )
        if body.startswith(noisy_prefixes):
            return True
        if body.startswith("[识别] 实际 ") and "推理跟不上" not in body:
            return True
        return False

    def _on_log_verbose_toggled(self, checked: bool) -> None:
        """切换「详细日志」开关：更新线程安全缓存、持久化并按新设置重放缓冲。"""
        self._ui_verbose_log = bool(checked)
        self.key_config["ui_verbose_log"] = bool(checked)
        try:
            save_key_config(self._collect_key_config())
        except Exception:
            pass
        self._replay_log_view()

    def _replay_log_view(self) -> None:
        if not hasattr(self, "log_view"):
            return
        verbose = self._is_verbose_log_enabled()
        mod_filter = getattr(self, "_log_module_filter", "")
        try:
            self.log_view.clear()
        except Exception:
            pass
        for line in list(getattr(self, "_log_buffer", ())):
            if not verbose and self._is_noisy_log_line(line):
                continue
            if not mod_filter or self._log_module_of(line) == mod_filter:
                try:
                    self.log_view.appendPlainText(line)
                except Exception:
                    pass

    def _on_log_filter_changed(self, index: int) -> None:
        """切换「日志模块」下拉：清屏并按当前缓冲重放该模块的行。"""
        name = str(self.log_filter_combo.currentText() or "")
        self._log_module_filter = "" if index <= 0 or name == "全部" else name
        self._replay_log_view()

    def _append_log(self, line: str) -> None:
        if not hasattr(self, "log_view"):
            return
        mod = self._log_module_of(line)
        try:
            self._log_buffer.append(line)
        except Exception:
            pass
        if self._is_verbose_log_enabled() or not self._is_noisy_log_line(line):
            if not getattr(self, "_log_module_filter", "") or self._log_module_filter == mod:
                try:
                    self.log_view.appendPlainText(line)
                except Exception:
                    pass
        # 仅在开启「详细日志」或非刷屏行时入队批次落盘（每 2s 或满 64 行统一写一次，
        # 不再每行 open/close 两次磁盘文件）
        if self._is_verbose_log_enabled() or not self._is_noisy_log_line(line):
            pending = getattr(self, "_log_disk_pending", None)
            if pending is None:
                pending = self._log_disk_pending = {}
            path = getattr(self, "_log_file", "")
            if path:
                pending.setdefault(path, []).append(line)
            mpath = getattr(self, "_log_files", {}).get(mod, "")
            if mpath:
                pending.setdefault(mpath, []).append(line)
            self._log_disk_lines = int(getattr(self, "_log_disk_lines", 0)) + 1
            if self._log_disk_lines >= 64:
                self._flush_log_files()

    def _flush_log_files(self) -> None:
        """把内存日志队列按文件一次性追加落盘，并附带运行期 2MB 自动轮替。"""
        pending = getattr(self, "_log_disk_pending", None)
        if not pending:
            self._log_disk_lines = 0
            return
        items = list(pending.items())
        pending.clear()
        self._log_disk_lines = 0
        for fpath, lines in items:
            if not fpath or not lines:
                continue
            try:
                if os.path.isfile(fpath) and os.path.getsize(fpath) > 2 * 1024 * 1024:
                    os.replace(fpath, fpath + ".old")
                with open(fpath, "a", encoding="utf-8") as fh:
                    fh.write("\n".join(lines) + "\n")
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
        origin = self._outer_origin_screen() if self.region is not None else None
        key = (x, y, self.region, origin)
        if key == getattr(self, "_coord_last_key", None):
            return
        self._coord_last_key = key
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
        if getattr(self, "_closing", False):
            super().closeEvent(event)
            return
        self._closing = True
        self._stop_all_active = True
        # 先按当前界面状态统一落盘，再停止抓取/脚本
        try:
            self._save_all_state()
        except Exception:
            pass
        try:
            self._stop_forward("程序退出")
        except Exception:
            pass
        for _timer_name in (
            "forward_timer", "capture_timer", "coord_timer",
            "_ugp1_down_timer", "um_cursor_timer", "ptr_trail_timer",
            "_lkvm_pub_timer", "_log_flush_timer",
        ):
            _tmr = getattr(self, _timer_name, None)
            if _tmr is not None:
                try:
                    _tmr.stop()
                except Exception:
                    pass
        try:
            _app = QApplication.instance()
            _wf = getattr(self, "_wheel_filter", None)
            if _app is not None and _wf is not None:
                _app.removeEventFilter(_wf)
        except Exception:
            pass
        try:
            self._stop_lkvm_reader()
        except Exception:
            pass
        try:
            self._stop_lkvm_publish("程序退出", closing=True)
        except Exception:
            pass
        self._ugp1_mute_notify = True      # 关窗是主动停止，不发断线提醒
        self._ugp1_alert_pending = False
        if getattr(self, "_zoom_dialog", None) is not None:
            try:
                self._zoom_dialog.close()
            except Exception:
                pass
        try:
            self.ugp1.stop("程序退出")
        except Exception:
            pass
        try:
            # 关窗：无论脚本是否还在跑，勾选框都先回弹
            self._set_auto_check(False)
        except Exception:
            pass
        try:
            if self.script_runner.running:
                # 退出时阻塞等一小会儿，确保子进程已被回收
                self.script_runner.stop(wait=2.0)
        except Exception:
            pass
        try:
            if hasattr(self, "_wait_release_done"):
                self._wait_release_done(timeout=2.0, cancel_pending=True)
        except Exception:
            pass
        try:
            self.core.release_all()
        except (Exception, PhysicalOutputLost):
            pass
        try:
            self.core.close()
        except (Exception, PhysicalOutputLost):
            pass
        try:
            self.monitor.stop()
        except Exception:
            pass
        for _cap_name in ("capturer", "camera_capturer", "window_capturer"):
            _cap = getattr(self, _cap_name, None)
            if _cap is not None:
                try:
                    _cap.close()
                except Exception:
                    pass
        # 先停掉所有后台识别/OCR/测谎工作线程，再清空并落盘共享状态文件，
        # 防止迟到结果覆盖“程序已退出”标记。
        for _w_name, _t_name, _wait_ms in (
            ("detect_worker", "detect_thread", 2000),
            ("vital_worker", "vital_thread", 1000),
            ("lie_worker", "lie_thread", 1000),
        ):
            try:
                _w = getattr(self, _w_name, None)
                if _w is not None and hasattr(_w, "shutdown"):
                    _w.shutdown()
            except Exception:
                pass
            try:
                _t = getattr(self, _t_name, None)
                if _t is not None:
                    _t.quit()
                    if not _t.wait(_wait_ms):
                        # 防止 QThread 仍在运行而被父 QObject 析构触发 Qt abort
                        _t.setParent(None)
            except Exception:
                pass
        try:
            publish_empty("程序已退出")
        except Exception:
            pass
        try:
            publish_region(None, "程序已退出", minimized=False, sub=None, sub_ratio=None)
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
        try:
            self._flush_log_files()
        except Exception:
            pass
        super().closeEvent(event)
