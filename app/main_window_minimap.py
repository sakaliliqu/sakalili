# -*- coding: utf-8 -*-
"""小地圖定位、地圖庫、自動框選、縮放對齊與全圖拓撲 Mixin。"""

from __future__ import annotations

from .main_window_shared import *  # noqa: F401,F403


class MainWindowMinimapMixin:

    def _sync_patrol_teleport_enabled(self) -> None:
        """按「启用瞬移」勾选状态置灰/恢复距离与时序控件。"""
        enabled = True
        if hasattr(self, "patrol_teleport_enable_check"):
            enabled = bool(self.patrol_teleport_enable_check.isChecked())
        for name in ("patrol_teleport_dist_spin", "patrol_teleport_order_combo"):
            widget = getattr(self, name, None)
            if widget is not None:
                widget.setEnabled(enabled)

    def _on_patrol_teleport_enabled_changed(self, _checked: bool = False) -> None:
        """勾选变化：立即置灰/恢复控件并落盘，运行中的脚本下一帧生效。"""
        self._sync_patrol_teleport_enabled()
        self._save_key_config_now()
        # 小地图已改为纯 CV，不再有 me 推理开销，无需再打印三块耗时

    def _zone_group(self, source: str | None = None) -> str:
        """当前抓取源对应的区域持久化分组：采集卡/LKVM 共用 camera，其余同名。"""
        src = self.capture_source if source is None else source
        return "camera" if src in ("camera", "lkvm") else src

    # ---------------------- 平台中心 / 小地图状态 ---------------------- #
    def _platform_local_point(self):
        """平台中心换算成当前小地图区域的局部像素 (lx, ly)；未设置返回 None。"""
        center = self.platform_center or {}
        zone = self.zones.get("me")
        if not zone:
            return None
        zw, zh = int(zone[2]), int(zone[3])
        nx, ny = center.get("nx"), center.get("ny")
        if nx is not None and ny is not None:
            return float(nx) * zw, float(ny) * zh
        px, py = center.get("x"), center.get("y")
        if px is None or py is None:
            return None
        sw = int(center.get("zone_w") or zw) or zw
        sh = int(center.get("zone_h") or zh) or zh
        return float(px) * zw / sw, float(py) * zh / sh


    def _refresh_platform_marker(self) -> None:
        zone = self.zones.get("me")
        point = self._platform_local_point()
        if not zone or point is None:
            self.display.set_platform_marker(None)
            if self._zoom_dialog is not None:
                self._zoom_dialog.canvas.set_marker(None)
            if hasattr(self, "center_label"):
                self.center_label.setText("平台中心：未设置")
            return
        lx, ly = point
        radius = (float(self.tolerance_spin.value())
                  if hasattr(self, "tolerance_spin") else 0.0)
        self.display.set_platform_marker((zone[0] + lx, zone[1] + ly), radius)
        if self._zoom_dialog is not None:
            self._zoom_dialog.canvas.set_marker((lx, ly), radius)
        if hasattr(self, "center_label"):
            self.center_label.setText(
                f"平台中心：({lx:.0f}, {ly:.0f})（小地图像素）")

    def _on_pick_center_toggled(self, checked: bool) -> None:
        if checked and not self.zones.get("me"):
            self._log_script("[平台挂机] 先画好小地图区域，再点选平台中心")
            self.btn_pick_center.blockSignals(True)
            self.btn_pick_center.setChecked(False)
            self.btn_pick_center.blockSignals(False)
            return
        self.display.set_pick_mode(bool(checked))
        if checked:
            self._log_script("[平台挂机] 请在左侧预览的小地图区域内点击平台中心")

    def _on_platform_clicked(self, pos) -> None:
        zone = self.zones.get("me")
        self.btn_pick_center.blockSignals(True)
        self.btn_pick_center.setChecked(False)
        self.btn_pick_center.blockSignals(False)
        self.display.set_pick_mode(False)
        if not zone:
            self._log_script("[平台挂机] 还没有小地图区域，无法设置平台中心")
            return
        zw, zh = int(zone[2]), int(zone[3])
        lx, ly = float(pos.x()) - zone[0], float(pos.y()) - zone[1]
        if not (0 <= lx < zw and 0 <= ly < zh):
            self._log_script(
                f"[平台挂机] 点击位置 ({pos.x():.0f},{pos.y():.0f}) 不在小地图区域内，"
                "未设置平台中心")
            return
        self._set_platform_center_from_local(lx, ly, zw, zh)

    def _set_platform_center_from_local(self, lx: float, ly: float,
                                        zw: int, zh: int) -> None:
        """平台中心统一入口：小地图局部坐标 → 保存 + 画十字 + 通知脚本。"""
        zw, zh = max(1, int(zw)), max(1, int(zh))
        lx = min(max(float(lx), 0.0), max(0.0, zw - 1.0))
        ly = min(max(float(ly), 0.0), max(0.0, zh - 1.0))
        center = {"x": round(lx, 2), "y": round(ly, 2),
                  "nx": round(lx / zw, 5), "ny": round(ly / zh, 5),
                  "zone_w": zw, "zone_h": zh}
        self.platform_center = center
        self.key_config["platform_center"] = center
        self._save_key_config_now()
        self._refresh_platform_marker()
        self._publish_minimap()
        self._log_script(
            f"[平台挂机] 平台中心已设为小地图局部 ({lx:.1f},{ly:.1f})，"
            f"容错半径 {self.tolerance_spin.value()} px")


    def _on_clear_safe_zones(self) -> None:
        if hasattr(self, "display"):
            self.display.set_safe_zones(None)
        self.key_config["safe_zones"] = None
        self._save_key_config_now()
        self._publish_minimap()
        self._refresh_dual_info_label()
        self._log_script("[双层挂机] 安全区已清除")

    # ---- 小地图几何（绳子 / 瞬移点 / 安全区）导出导入 ----
    @staticmethod
    def _dual_num(value, lo=None, hi=None, default=None):
        """把任意输入收敛成有限浮点数，并按需夹在 [lo, hi]。"""
        try:
            num = float(value)
        except (TypeError, ValueError):
            return default
        if num != num or num in (float("inf"), float("-inf")):
            return default
        if lo is not None:
            num = max(lo, num)
        if hi is not None:
            num = min(hi, num)
        return num

    def _on_export_minimap_geometry(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, "导出小地图几何配置",
            os.path.join(app_dir(), "minimap_geometry.json"),
            "JSON 配置 (*.json)")
        if not path:
            return
        if not path.lower().endswith(".json"):
            path += ".json"
        payload = self._dual_geometry_payload()
        try:
            self._atomic_write_json(path, payload, indent=2)
        except (OSError, TypeError, ValueError) as exc:
            self._log_script(f"[双层挂机] 导出失败：{exc}")
            QMessageBox.warning(self, "导出失败", str(exc))
            return
        self._log_script(
            f"[双层挂机] 已导出：绳子 {len(payload['rope_lines'])} 条，"
            f"瞬移点 {len(payload['teleport_points'])} 个，"
            f"下跳点 {len(payload['drop_points'])} 个，"
            f"安全区 {len(payload['safe_zones'])} 块 → {path}")

    def _on_import_minimap_geometry(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "导入小地图几何配置", app_dir(), "JSON 配置 (*.json)")
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError) as exc:
            self._log_script(f"[双层挂机] 导入失败：{exc}")
            QMessageBox.warning(self, "导入失败", f"无法读取 JSON：{exc}")
            return
        if not isinstance(raw, dict):
            self._log_script("[双层挂机] 导入失败：JSON 顶层不是对象")
            QMessageBox.warning(self, "导入失败", "JSON 顶层必须是对象")
            return
        # 先关掉可能开着的放大窗口，避免旧画布继续写回覆盖导入结果
        if self._zoom_dialog is not None:
            try:
                self._zoom_dialog._timer.stop()
                self._zoom_dialog.close()
                self._zoom_dialog.setParent(None)
                self._zoom_dialog.deleteLater()
            except Exception:
                pass
            self._zoom_dialog = None
        # 绳子区域导入：只更新绳子 / 瞬移点 / 下跳点 / 安全区，
        # 识别框 / 小地图区域 / 挂机模式等其它参数一律不动。
        zone = self.zones.get("me")
        if zone is None:
            self._log_script("[双层挂机] 导入失败：当前和小地图区域都没有 me 子区域")
            QMessageBox.warning(self, "导入失败", "请先框选小地图区域再导入")
            return
        zw, zh = int(zone[2]), int(zone[3])
        src_w = self._dual_num(raw.get("zone_w"), default=zw) or zw
        src_h = self._dual_num(raw.get("zone_h"), default=zh) or zh
        sx = (zw / src_w) if src_w > 0 else 1.0
        sy = (zh / src_h) if src_h > 0 else 1.0

        ropes = []
        for item in raw.get("rope_lines") or []:
            if not isinstance(item, dict):
                continue
            try:
                x1, y1 = float(item["p1"][0]), float(item["p1"][1])
                x2, y2 = float(item["p2"][0]), float(item["p2"][1])
            except (KeyError, TypeError, ValueError, IndexError):
                continue
            x1 = self._dual_num(x1 * sx, 0.0, zw)
            y1 = self._dual_num(y1 * sy, 0.0, zh)
            x2 = self._dual_num(x2 * sx, 0.0, zw)
            y2 = self._dual_num(y2 * sy, 0.0, zh)
            if None in (x1, y1, x2, y2):
                continue
            if abs(x2 - x1) + abs(y2 - y1) <= 2.0:
                continue
            ropes.append({"p1": [x1, y1], "p2": [x2, y2],
                          "zone_w": zw, "zone_h": zh})

        teleports = []
        for item in raw.get("teleport_points") or []:
            if isinstance(item, dict):
                px, py = item.get("x"), item.get("y")
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                px, py = item[0], item[1]
            else:
                continue
            px = self._dual_num(px)
            py = self._dual_num(py)
            if px is None or py is None:
                continue
            px = self._dual_num(px * sx, 0.0, zw)
            py = self._dual_num(py * sy, 0.0, zh)
            if px is None or py is None:
                continue
            teleports.append({"x": px, "y": py, "zone_w": zw, "zone_h": zh})

        drops = []
        for item in raw.get("drop_points") or []:
            if isinstance(item, dict):
                px, py = item.get("x"), item.get("y")
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                px, py = item[0], item[1]
            else:
                continue
            px = self._dual_num(px)
            py = self._dual_num(py)
            if px is None or py is None:
                continue
            px = self._dual_num(px * sx, 0.0, zw)
            py = self._dual_num(py * sy, 0.0, zh)
            if px is None or py is None:
                continue
            drops.append({"x": px, "y": py, "zone_w": zw, "zone_h": zh})

        safes = []
        for item in raw.get("safe_zones") or []:
            if isinstance(item, dict):
                raw_vals = (item.get("x"), item.get("y"),
                            item.get("w"), item.get("h"))
            elif isinstance(item, (list, tuple)) and len(item) >= 4:
                raw_vals = item[:4]
            else:
                continue
            zx = self._dual_num(raw_vals[0])
            zy = self._dual_num(raw_vals[1])
            zwt = self._dual_num(raw_vals[2])
            zht = self._dual_num(raw_vals[3])
            if None in (zx, zy, zwt, zht) or zwt <= 0 or zht <= 0:
                continue
            zx = self._dual_num(zx * sx, 0.0, zw)
            zy = self._dual_num(zy * sy, 0.0, zh)
            zwt = self._dual_num(zwt * sx, 0.0, zw - zx)
            zht = self._dual_num(zht * sy, 0.0, zh - zy)
            if not zwt or not zht or zwt <= 1 or zht <= 1:
                continue
            safes.append({"x": zx, "y": zy, "w": zwt, "h": zht,
                          "zone_w": zw, "zone_h": zh})
        if len(safes) > 2:
            self._log_script(
                f"[双层挂机] 导入的安全区有 {len(safes)} 块，只保留前 2 块")
            safes = safes[:2]

        self.key_config["rope_lines"] = ropes
        self.key_config["rope_line"] = dict(ropes[0]) if ropes else None
        self.key_config["teleport_points"] = teleports
        self.key_config["drop_points"] = drops
        self.key_config["safe_zones"] = safes
        self._save_key_config_now()
        lx, ly = float(zone[0]), float(zone[1])
        if hasattr(self, "display"):
            self.display.set_rope_lines([
                ((float(r["p1"][0]) + lx, float(r["p1"][1]) + ly),
                 (float(r["p2"][0]) + lx, float(r["p2"][1]) + ly))
                for r in ropes])
            self.display.set_teleport_points(
                [(float(p["x"]) + lx, float(p["y"]) + ly) for p in teleports])
            self.display.set_drop_points(
                [(float(p["x"]) + lx, float(p["y"]) + ly) for p in drops])
            self.display.set_safe_zones(
                [(float(s["x"]) + lx, float(s["y"]) + ly,
                  float(s["w"]), float(s["h"])) for s in safes] or None)
        self._publish_minimap()
        self._refresh_dual_info_label()
        self._log_script(
            f"[双层挂机] 已导入：绳子 {len(ropes)} 条，"
            f"瞬移点 {len(teleports)} 个，下跳点 {len(drops)} 个，"
            f"安全区 {len(safes)} 块 ← {path}")

    def _open_zoom_picker(self, target: str = "center") -> None:
        target = str(target or "center")
        if target not in ("center", "rope", "safe", "tp", "drop"):
            target = "center"
        self._zoom_pick_target = target
        zone = self.zones.get("me")
        if not zone:
            hint = ("先画好小地图区域，再用放大选点" if target == "center"
                    else "先画好小地图区域，再用放大窗口画绳子/瞬移点/安全区")
            self._log_script(hint)
            return
        if self.frame is None:
            self._log_script("还没有预览画面，无法放大")
            return
        # 每次重新创建 dialog（不复用），彻底避免 canvas 残留状态干扰
        if self._zoom_dialog is not None:
            try:
                self._zoom_dialog._timer.stop()
                self._zoom_dialog.close()
                self._zoom_dialog.setParent(None)
                self._zoom_dialog.deleteLater()
            except Exception:
                pass
            self._zoom_dialog = None
        dialog = MinimapZoomDialog(self)
        dialog.picked.connect(
            lambda lx, ly: self._on_zoom_picked(lx, ly))
        dialog.ropes_changed.connect(self._on_zoom_ropes_changed)
        dialog.teleports_changed.connect(self._on_zoom_teleports_changed)
        dialog.drops_changed.connect(self._on_zoom_drops_changed)
        dialog.safe_ready.connect(self._on_zoom_safe_ready)
        dialog.refresh_requested.connect(self._refresh_zoom_source)
        self._zoom_dialog = dialog
        # ===== 不管 target 是什么，都从 key_config 恢复 ropes/瞬移点/安全区 =====
        # key_config 存的是小地图局部坐标（和 me_cx/cy 同坐标系），直接恢复
        saved_ropes = list(self.key_config.get("rope_lines") or [])
        if not saved_ropes and self.key_config.get("rope_line"):
            saved_ropes = [self.key_config.get("rope_line")]
        if saved_ropes:
            self._zoom_dialog.canvas.set_ropes(saved_ropes)
        saved_tps = self.key_config.get("teleport_points") or []
        if saved_tps:
            self._zoom_dialog.canvas.set_teleports(saved_tps)
        saved_drops = self.key_config.get("drop_points") or []
        if saved_drops:
            self._zoom_dialog.canvas.set_drops(saved_drops)
        saved_safes = self.key_config.get("safe_zones") or []
        if saved_safes:
            local_safes = [
                (float(s["x"]), float(s["y"]),
                 float(s["w"]), float(s["h"]))
                for s in saved_safes]
            self._zoom_dialog.canvas.set_safe_list(local_safes)
        # 设置交互模式（只影响鼠标行为，不影响渲染）
        self._zoom_dialog.set_mode(target)
        if target == "rope":
            self._zoom_dialog.hint.setText(
                "左键点两次画一根绳子（垂直，X 锁定第一次点击）；右键取消第一个端点/撤销上一条")
        elif target == "tp":
            self._zoom_dialog.hint.setText(
                "左键逐个添加瞬移点（下层→上层用）；右键撤销最后一个点")
        elif target == "drop":
            self._zoom_dialog.hint.setText(
                "左键逐个添加下跳点（上层→下层用，可多个）；右键撤销最后一个点")
        elif target == "safe":
            self._zoom_dialog.hint.setText(
                "左键拖框画安全区（最多两个）；右键清除最后一个")
        else:
            self._zoom_dialog.hint.setText(
                "在小地图上点一下设定平台中心；青色圈为容错半径")
        self._refresh_zoom_source()
        self._zoom_dialog.show()
        self._zoom_dialog.raise_()
        self._zoom_dialog.activateWindow()

    def _on_zoom_ropes_changed(self, ropes) -> None:
        """放大窗口绳子列表变化：元素为 (x1,y1,x2,y2) 的小地图局部坐标。"""
        zone = self.zones.get("me")
        if zone is None:
            return
        lx, ly = float(zone[0]), float(zone[1])
        zw, zh = int(zone[2]), int(zone[3])
        out = []
        for r in ropes or []:
            try:
                x1, y1, x2, y2 = (float(v) for v in r)
            except (TypeError, ValueError, IndexError):
                continue
            out.append({
                "p1": [x1, y1], "p2": [x2, y2],
                "zone_w": zw, "zone_h": zh,
            })
        if out:
            self.key_config["rope_lines"] = out
            self.key_config["rope_line"] = dict(out[0])   # 兼容旧版
        else:
            self.key_config["rope_lines"] = []
            self.key_config["rope_line"] = None
        self._save_key_config_now()
        if hasattr(self, "display"):
            self.display.set_rope_lines([
                ((float(r["p1"][0]) + lx, float(r["p1"][1]) + ly),
                 (float(r["p2"][0]) + lx, float(r["p2"][1]) + ly))
                for r in out])
        self._publish_minimap()
        self._refresh_dual_info_label()
        self._log_script(f"[双层挂机] 绳子已更新：共 {len(out)} 根")

    def _on_zoom_teleports_changed(self, points) -> None:
        """放大窗口瞬移点列表变化：元素为 (x,y) 的小地图局部坐标。"""
        zone = self.zones.get("me")
        if zone is None:
            return
        lx, ly = float(zone[0]), float(zone[1])
        zw, zh = int(zone[2]), int(zone[3])
        out = []
        for p in points or []:
            try:
                x, y = float(p[0]), float(p[1])
            except (TypeError, ValueError, IndexError):
                continue
            out.append({"x": x, "y": y, "zone_w": zw, "zone_h": zh})
        self.key_config["teleport_points"] = out
        self._save_key_config_now()
        if hasattr(self, "display"):
            self.display.set_teleport_points(
                [(p["x"] + lx, p["y"] + ly) for p in out])
        self._publish_minimap()
        self._refresh_dual_info_label()
        self._log_script(
            f"[双层挂机] 瞬移点已更新："
            + (", ".join(f"({p['x']:.1f},{p['y']:.1f})" for p in out)
               if out else "已清空"))

    def _on_zoom_drops_changed(self, points) -> None:
        """放大窗口下跳点列表变化：元素为 (x,y) 的小地图局部坐标。"""
        zone = self.zones.get("me")
        if zone is None:
            return
        lx, ly = float(zone[0]), float(zone[1])
        zw, zh = int(zone[2]), int(zone[3])
        out = []
        for p in points or []:
            try:
                x, y = float(p[0]), float(p[1])
            except (TypeError, ValueError, IndexError):
                continue
            out.append({"x": x, "y": y, "zone_w": zw, "zone_h": zh})
        self.key_config["drop_points"] = out
        self._save_key_config_now()
        if hasattr(self, "display"):
            self.display.set_drop_points(
                [(p["x"] + lx, p["y"] + ly) for p in out])
        self._publish_minimap()
        self._refresh_dual_info_label()
        self._log_script(
            f"[双层挂机] 下跳点已更新："
            + (", ".join(f"({p['x']:.1f},{p['y']:.1f})" for p in out)
               if out else "已清空"))

    def _on_zoom_safe_ready(self, x: float, y: float,
                            w: float, h: float) -> None:
        """放大窗口画完一个安全区的回调。canvas 输出小地图局部坐标，
        key_config 存局部坐标（脚本侧和 me_cx/cy 同坐标系）；
        display 同步时才加 zone 偏移。"""
        zone = self.zones.get("me")
        if zone is None or self._zoom_dialog is None:
            return
        lx, ly = float(zone[0]), float(zone[1])
        local_list = self._zoom_dialog.canvas.safe_list_local()
        # key_config 直接存局部坐标
        self.key_config["safe_zones"] = [
            {"x": float(z[0]), "y": float(z[1]),
             "w": float(z[2]), "h": float(z[3]),
             "zone_w": int(zone[2]), "zone_h": int(zone[3])}
            for z in local_list
        ]
        print(f"[DEBUG main_window] SAVED safe_zones (local) = {self.key_config['safe_zones']}")
        self._save_key_config_now()
        # display 需要图像坐标 → 加 zone 偏移
        if hasattr(self, "display"):
            self.display.set_safe_zones([
                (float(z[0]) + lx, float(z[1]) + ly,
                 float(z[2]), float(z[3]))
                for z in local_list
            ])
        self._publish_minimap()
        self._refresh_dual_info_label()
        self._log_script(f"[双层挂机] 安全区已设置：{self.key_config['safe_zones']}")

    def _on_zoom_picked(self, lx: float, ly: float) -> None:
        zone = self.zones.get("me")
        if not zone:
            return
        self._set_platform_center_from_local(lx, ly, int(zone[2]), int(zone[3]))

    def _refresh_zoom_source(self) -> None:
        dialog = self._zoom_dialog
        if dialog is None or not dialog.isVisible():
            return
        zone = self.zones.get("me")
        frame = self.frame
        if not zone or frame is None:
            dialog.set_source(None, None, 0.0)
            return
        lx, ly, zw, zh = (int(v) for v in zone)
        fh, fw = frame.shape[:2]
        lx, ly = max(0, lx), max(0, ly)
        zw, zh = min(zw, fw - lx), min(zh, fh - ly)
        crop = frame[ly:ly + zh, lx:lx + zw]
        point = self._platform_local_point()
        radius = float(self.tolerance_spin.value())
        dialog.set_source(frame_to_qimage(crop), point, radius)

    def _active_minimap_image_rect(self):
        try:
            fullmap = str(self.mode_combo.currentData() or "") == "patrol"
        except Exception:
            fullmap = False
        box = getattr(self, "_autoframe_box", None) if fullmap else self.zones.get("me")
        if not box:
            return None
        try:
            return tuple(int(v) for v in box[:4])
        except (TypeError, ValueError, IndexError):
            return None

    def _minimap_settings(self) -> dict:
        mode = (self.mode_combo.currentData()
                if hasattr(self, "mode_combo") else "platform")
        return {
            "mode": str(mode or "platform"),
            "tolerance_px": int(self.tolerance_spin.value())
            if hasattr(self, "tolerance_spin") else 0,
            "patrol_range_w_px": int(self.patrol_range_w_spin.value())
            if hasattr(self, "patrol_range_w_spin") else 0,
            "patrol_range_h_px": int(self.patrol_range_h_spin.value())
            if hasattr(self, "patrol_range_h_spin") else 0,
            "patrol_teleport_enabled": (
                bool(self.patrol_teleport_enable_check.isChecked())
                if hasattr(self, "patrol_teleport_enable_check") else True),
            "patrol_teleport_dist_px": int(self.patrol_teleport_dist_spin.value())
            if hasattr(self, "patrol_teleport_dist_spin") else 200,
            "patrol_teleport_order": (
                str(self.patrol_teleport_order_combo.currentData())
                if hasattr(self, "patrol_teleport_order_combo")
                else "dir_then_key"),
            "center": dict(self.platform_center or {}),
            "jump_key": (self.jump_key_edit.text().strip().lower()
                         if hasattr(self, "jump_key_edit") else "c"),
            "teleport_key": (self.teleport_key_edit.text().strip().lower()
                             if hasattr(self, "teleport_key_edit") else "g"),
            "loot_enabled": (bool(self.loot_enabled_check.isChecked())
                             if hasattr(self, "loot_enabled_check")
                             else bool(self.key_config.get("loot_enabled", False))),
            "loot_key": (self.loot_key_edit.text().strip().lower() or "z"
                         if hasattr(self, "loot_key_edit")
                         else str(self.key_config.get("loot_key") or "z")),
            # 双层挂机配置：绳子（直线）+ 安全区（两个矩形）
            "rope_line": dict(self.key_config.get("rope_line") or {}),
            "rope_lines": list(self.key_config.get("rope_lines") or []),
            "teleport_points": list(self.key_config.get("teleport_points") or []),
            "drop_points": list(self.key_config.get("drop_points") or []),
            "safe_zones": list(self.key_config.get("safe_zones") or []),
            "combat_fence": dict(self.key_config.get("combat_fence") or {}) or None,
            "combat_fence_world": (dict(getattr(self, "_last_combat_fence_world", None) or {})
                                   or None),
            "fullmap_map_id": (self.key_config.get("fullmap_map_id") or ""),
            "fullmap_map_json": (self.key_config.get("fullmap_map_json") or ""),
            "fullmap_data_dir": (self.key_config.get("fullmap_data_dir") or ""),
            # 巡路平台/绳梯多选：勾选后只按所选平台与绳梯规划（空 = 全图）
            "fullmap_platform_whitelist": self._current_platform_whitelist(),
            "fullmap_ladder_whitelist": self._current_ladder_whitelist(),
            # 拉黑平台/绳子（当前地图）：脚本从拓扑里剔除这些节点/梯绳及其边
            "fullmap_platform_blacklist": self._current_blacklist(),
            # 全图巡路动作类型开关：关闭后脚本规划时跳过对应高风险动作边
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
            "fullmap_prefer_most_mobs": (
                bool(self.fullmap_prefer_most_mobs_check.isChecked())
                if hasattr(self, "fullmap_prefer_most_mobs_check")
                else bool(self.key_config.get("fullmap_prefer_most_mobs", False))),
        }

    def _publish_minimap(self, frame=None) -> None:
        """每一帧把小地图标记写给脚本；全图巡路使用自动框，其他模式使用手画框。"""
        zone = self.zones.get("me")
        try:
            fullmap = str(self.mode_combo.currentData() or "") == "patrol"
        except Exception:
            fullmap = False
        if (zone is None and not fullmap) or self.region is None:
            self._minimap_tracker.reset()
            self._last_combat_fence_world = None
            self._sync_combat_fence_overlay(None)
            self._mm_lost_since = 0.0
            self.display.set_minimap_me([])
            settings = self._minimap_settings()
            sig = json.dumps(settings, ensure_ascii=False, sort_keys=True)
            if sig == self._minimap_empty_sig:
                return
            self._minimap_empty_sig = sig
            self._minimap_seq += 1
            publish_minimap(None, None, [], self._minimap_seq, settings)
            return
        frame = self.frame if frame is None else frame
        if frame is None:
            return
        ox, oy = self._zone_origin_screen()
        # 全图巡路不再退回手画框：自动框尚未算出时本帧只发布空标记，
        # 下方 _fullmap_locator 算出的框会从下一帧开始用于黄点检测。
        if fullmap:
            try:
                _fsz = (int(frame.shape[1]), int(frame.shape[0]))
            except Exception:
                _fsz = None
            if _fsz != getattr(self, "_autoframe_frame_size", None):
                # frame 尺寸变了（切抓取源 / 改分辨率）：旧自动框坐标失效
                self._autoframe_frame_size = _fsz
                self._autoframe_box = None
                self._autoframe_pending = None
                self._autoframe_miss = 0
                self._autoframe_at = 0.0
            auto_zone = getattr(self, "_autoframe_box", None)
            if auto_zone is None:
                # 首帧先算一次框：否则进入全图巡路后的头几帧会发布空标记，
                # 脚本侧会误判成"黄点丢失"。检测失败就保持 None 走空标记。
                try:
                    res = self._find_autoframe_box(frame)
                    if res.get("ok"):
                        auto_zone = [int(res["x"]), int(res["y"]),
                                     int(res["w"]), int(res["h"])]
                        self._autoframe_box = auto_zone
                        self._autoframe_reason = str(res.get("reason") or "edge")
                        self._autoframe_at = time.monotonic()
                        self._autoframe_miss = 0
                except Exception:
                    auto_zone = None
            detect_zone = (tuple(int(v) for v in auto_zone)
                           if auto_zone else None)
        else:
            detect_zone = tuple(int(v) for v in zone)
        self._sync_combat_fence_overlay(detect_zone)
        if detect_zone is None:
            result = {"markers": [], "errors": []}
            lx = ly = zw = zh = 0
        else:
            lx, ly, zw, zh = detect_zone
            # #51：小地图比窗口大（卷轴图）时，「自己」恒在视窗中心附近，
            # 把中心当先验传给跟踪器，避免锁到四周静止/其他玩家的黄点。
            center_hint = None
            _meta = None
            _k_for_bg = 0.0
            try:
                _meta = self._load_map_meta(None, 0.0, 0.0, None)
                if _meta:
                    import sys as _sys
                    _ex_dir = resource("examples")
                    if _ex_dir and _ex_dir not in _sys.path:
                        _sys.path.insert(0, _ex_dir)
                    import fullmap_scroll as _fs
                    _mm = _fs.MinimapMeta.from_dict(_meta)
                    if _mm is not None:
                        _k = self._panel_to_canvas_scale(_mm)
                        _k_for_bg = float(_k)
                        _cw, _ch = _mm.canvas_size
                        _need_sx = _k > 0.0 and _cw > float(zw) * _k + 2.0
                        # 仅明显纵向卷轴（超过 max(8px, 15% 面板高)）才计为纵卷，避免纵微卷图误禁用横向中心先验
                        _sy_margin = max(8.0, float(zh) * 0.15) * _k
                        _need_sy = _k > 0.0 and _ch > float(zh) * _k + _sy_margin
                        if _need_sx or _need_sy:
                            # P2-H4: 任一真卷轴方向触及边界时，二维点中心先验即失效，禁用 center_hint 防假黄点劫持。
                            _soff = getattr(self, "_last_scroll_off", None)
                            _clamped_x = False
                            _clamped_y = False
                            if _soff is not None and _k > 0.0:
                                _cw_panel = float(_cw) / _k
                                _ch_panel = float(_ch) / _k
                                if _need_sx:
                                    _ox = float(_soff[0])
                                    _clamped_x = (_ox <= 2.0 or _ox >= _cw_panel - float(zw) - 2.0)
                                if _need_sy:
                                    _oy = float(_soff[1])
                                    _clamped_y = (_oy <= 2.0 or _oy >= _ch_panel - float(zh) - 2.0)
                            _any_clamped = (
                                (_need_sx and _clamped_x)
                                or (_need_sy and _clamped_y)
                            )
                            if not _any_clamped:
                                center_hint = (float(zw) / 2.0, float(zh) / 2.0)
            except Exception:
                center_hint = None
            _bg_ymask = None
            if fullmap:
                try:
                    _bg_ymask = self._slice_bg_yellow_mask(
                        detect_zone, _meta, _k_for_bg,
                        getattr(self, "_last_scroll_off", None))
                except Exception:
                    _bg_ymask = None
            try:
                result = self._minimap_tracker.detect(
                    frame, detect_zone,
                    center_hint=center_hint,
                    bg_yellow_mask=_bg_ymask)
            except Exception as exc:      # 保护主线程，CV 失败不影响 YOLO
                if not self._minimap_error_logged:
                    self._minimap_error_logged = True
                    self._log_script(f"[小地图] CV 检测失败：{type(exc).__name__}: {exc}")
                return
        for err in result.get("errors", []):
            if not self._minimap_error_logged:
                self._minimap_error_logged = True
                self._log_script(f"[小地图] {err}")
        markers = result.get("markers", [])
        # 预览里的红圈标记：坐标换成画面内像素（实际检测框左上角 + 局部中心），
        # stale（丢帧沿用旧位置）也画，界面上用虚线区分。省电模式下跳过预览重绘。
        _preview_paused = bool(
            getattr(self, "preview_pause_check", None) is not None
            and self.preview_pause_check.isChecked())
        if not _preview_paused:
            self.display.set_minimap_me([
                {"x": lx + float(m.get("cx", 0.0)),
                 "y": ly + float(m.get("cy", 0.0)),
                 "w": int(m.get("w", 6)), "h": int(m.get("h", 6)),
                 "stale": bool(m.get("stale"))}
                for m in markers if m.get("kind") == "me"])
        for m in markers:
            m["screen_x"] = float(m.get("screen_x", 0.0)) + ox
            m["screen_y"] = float(m.get("screen_y", 0.0)) + oy
        diag = result.get("diag") or {}
        has_any_me = any(m.get("kind") == "me" for m in markers)
        locator = self._fullmap_locator(frame, zone, markers)
        self._minimap_seq += 1
        publish_zone = ((ox + lx, oy + ly, zw, zh)
                        if detect_zone is not None else None)
        publish_minimap(publish_zone,
                        (frame.shape[1], frame.shape[0]),
                        markers, self._minimap_seq, self._minimap_settings(),
                        diag=diag, locator=locator)
        if fullmap and has_any_me and detect_zone is not None:
            self._capture_scroll_seq(frame, detect_zone, markers)
        if fullmap and not has_any_me:
            self._log_fullmap_diag(frame, zone, locator)
        if has_any_me:
            self._mm_lost_since = 0.0
            self._mm_lost_frames = 0
            # 黄点恢复追踪：清掉诊断门控 key，下一次丢失必定重新取证
            self._fullmap_diag_key = None
        else:
            if fullmap and detect_zone is not None:
                self._mm_lost_frames = int(getattr(self, "_mm_lost_frames", 0)) + 1
                _now_mm = time.monotonic()
                if (self._mm_lost_frames >= 3
                        and _now_mm - float(getattr(self, "_autoframe_reset_at", 0.0)) >= 2.0):
                    self._autoframe_box = None
                    self._autoframe_at = 0.0
                    self._autoframe_pending = None
                    self._autoframe_miss = 0
                    self._mm_lost_frames = 0
                    self._autoframe_reset_at = _now_mm
                    self._log_script("[小地图] 连续 3 帧黄点丢失，重置自动框重新定位")
            if diag and self._mm_lost_since == 0.0 and detect_zone is not None:
                # 每次丢失只取证一次（确认丢失后 stale 帧已不再发布 me）
                self._mm_lost_since = time.monotonic()
                self._log_minimap_diag(diag, frame, detect_zone)

    def _fullmap_locator(self, frame, zone, markers):
        """全图巡路模式下的影子定位信息（自动框偏差 + 黄点饱和）。

        只在 grind_mode = patrol 时返回数据；其他模式返回 None，
        这样 minimap_state 的 payload 与改动前完全一致。
        """
        try:
            mode = str(self.mode_combo.currentData() or "")
        except Exception:
            return None
        if mode != "patrol" or frame is None:
            self._last_combat_fence_world = None
            return None
        self._last_combat_fence_world = None
        # P9-8：换图/换分辨率时清掉旧图的自动框与丢帧计数，否则旧框尺寸
        # 会继续套在新图上（01 §8.1）。同时递增 generation（03 §8.2）。
        _mid_now = str((self.key_config.get("fullmap_map_id") or "")).strip()
        if _mid_now != getattr(self, "_locator_map_id", None):
            self._locator_map_id = _mid_now
            self._map_generation = int(getattr(self, "_map_generation", 0)) + 1
            self._autoframe_box = None
            self._autoframe_miss = 0
            self._autoframe_at = 0.0
            self._autoframe_pending = None
            # 换图：平台归属迟滞、卷轴偏移、静态底图黄掩膜与黄点跟踪器全部作废
            self._platform_id_cand = None
            self._platform_id_run = 0
            self._last_platform_id = None
            self._last_scroll_off = None
            self._bg_yellow_cache = None
            if getattr(self, "_minimap_tracker", None) is not None:
                self._minimap_tracker.reset()
        has_manual = zone is not None
        if has_manual:
            zx, zy, zw, zh = (int(v) for v in zone)
        else:
            zx = zy = zw = zh = 0

        auto = None
        reason = str(getattr(self, "_autoframe_reason", "") or "")
        now = time.monotonic()
        has_me = any(str(m.get("kind") or "") == "me" for m in (markers or []))
        # 文档 01 §3：ROI 由画面比例给出（左上角），不再依赖手画框。
        # 画布框一旦锁定就沿用，连续三帧找不到黄点才清空并重新识别。
        # frame 尺寸变化（切抓取源：屏幕 1364×768 ↔ LKVM/采集卡 1920×1080）
        # 说明坐标系换了，旧自动框直接作废，立刻重新寻框。
        try:
            _fsz = (int(frame.shape[1]), int(frame.shape[0])) if frame is not None else None
        except Exception:
            _fsz = None
        if _fsz != getattr(self, "_autoframe_frame_size", None):
            self._autoframe_frame_size = _fsz
            self._autoframe_box = None
            self._autoframe_pending = None
            self._autoframe_miss = 0
            self._autoframe_at = 0.0
        box = getattr(self, "_autoframe_box", None)
        miss = 0 if has_me else int(getattr(self, "_autoframe_miss", 0) or 0) + 1
        # 周期复检：换地图/改分辨率后小地图尺寸会变，但黄点往往仍能检出，
        # 仅靠 miss 计数永远不会触发重识别，框会一直沿用旧的导致坐标整体偏移。
        # 因此每 AUTOF_RECHECK_S 秒重算一次，只有明显不同才替换（防抖动）。
        elapsed = now - float(getattr(self, "_autoframe_at", 0.0))
        recheck = elapsed >= AUTOF_RECHECK_S
        if (box is None or miss >= 3 or recheck) and elapsed >= 0.5:
            self._autoframe_at = now
            if not minimap_autoframe.available():
                reason = "cv_unavailable"
            else:
                try:
                    res = self._find_autoframe_box(frame)
                except Exception as exc:      # 保护主线程：检测失败只记原因
                    res = {"ok": False, "reason": type(exc).__name__}
                if res.get("ok"):
                    new_box = [int(res["x"]), int(res["y"]),
                               int(res["w"]), int(res["h"])]
                    reason = str(res.get("reason") or "edge")
                    miss = 0
                    if box is None:
                        box = new_box
                        self._autoframe_pending = None
                    elif not _box_shifted(box, new_box):
                        # 抖动：保留旧框不换，避免重置画布拼接偏移
                        self._autoframe_pending = None
                    else:
                        # 真变化：必须「连续一致且间隔 ≥1.5s」才换，单次误检不打断巡路
                        pending = getattr(self, "_autoframe_pending", None)
                        pending_at = float(
                            getattr(self, "_autoframe_pending_at", 0.0) or 0.0)
                        same_pending = (
                            pending is not None
                            and not _box_shifted(pending, new_box,
                                                 tol=6, ratio=0.08))
                        if same_pending and now - pending_at >= 1.5:
                            box = new_box
                            self._autoframe_pending = None
                        elif not same_pending:
                            # 只有候选变化/首次才重置计时；与待定框一致但未满 1.5s
                            # 时必须保留 pending_at，否则 miss>=3 触发的 0.5s 复检会
                            # 不断把计时刷新成 now，正确框永远攒不满 1.5s 换不掉
                            # （2026-12-19 13:25 错框 [276,303,328,122] 一直不自愈）。
                            self._autoframe_pending = new_box
                            self._autoframe_pending_at = now
                else:
                    reason = str(res.get("reason") or "no_candidate")
                    if miss >= 3:
                        box = None
                        self._autoframe_pending = None
        self._autoframe_box = box
        self._autoframe_miss = miss
        self._autoframe_reason = reason
        if box:
            auto = list(box)

        delta = None
        contains = None
        if auto and has_manual:
            delta = [auto[0] - zx, auto[1] - zy, auto[2] - zw, auto[3] - zh]
            # 手画框仅作诊断对照，不参与自动框选择或黄点检测。
            contains = (auto[0] <= zx + 2 and auto[1] <= zy + 2
                        and auto[0] + auto[2] >= zx + zw - 2
                        and auto[1] + auto[3] >= zy + zh - 2)

        # 文档 01 §3 的 inner_box 就是纯画布本身（已剥掉边框与标题栏），
        # 因此 canvas 与 panel 是同一个框，不再二次切标题。
        canvas = list(auto) if auto else None
        canvas_delta = list(delta) if delta else None

        sat = False
        edge = "none"
        thr = 2.0
        # 全图巡路的 marker 坐标相对自动框，饱和边界也必须使用自动框尺寸。
        bound_w = int(auto[2]) if auto else (zw if has_manual else 0)
        bound_h = int(auto[3]) if auto else (zh if has_manual else 0)
        for m in markers or []:
            if str(m.get("kind") or "") != "me":
                continue
            cx = float(m.get("cx", 0.0))
            cy = float(m.get("cy", 0.0))
            if bound_w > 0:
                if cx <= thr:
                    sat, edge = True, "left"
                elif cx >= bound_w - thr:
                    sat, edge = True, "right"
            if bound_h > 0:
                if cy <= thr:
                    sat, edge = True, "top"
                elif cy >= bound_h - thr:
                    sat, edge = True, "bottom"
            break

        # 画布坐标系闭环：累积滚动偏移 + 黄点局部坐标 = 画布（地图）坐标。
        # 无 miniMap 元数据时这是唯一可用的绝对坐标，供巡路目标/到位判定使用。
        canvas_pos = None
        scroll_off = None
        scroll_conf = 0.0
        world_meta = None
        world_pos = None
        world_scale = None
        world_reason = "no_meta"
        world_res = None
        platform = None
        platform_id = None
        # 01 §6 吸附结果（平台只吸 Y、梯绳锁中轴），与 world_pos 分开保存
        snapped_pos = None
        on_rope = False
        SNAP_CHAR_OFFSET = 45.0     # 身体中心相对脚底的偏移（00 §2 / 01 §6.1）
        # 判定「站在绳上」的 X 容差（世界px）。2026-12-20：10 小于 16px 量化/黄点
        # 中心偏差——实测挂绳时 world_x=665 与绳轴 687 差 22px 被判成平台未知，
        # 放宽到 32（约 2 个面板像素）覆盖量化误差（与脚本 ROPE_SNAP_X_TOL 一致）。
        SNAP_ROPE_X_TOL = 32.0
        if auto:
            try:
                # 同帧只做一次 prepare_terrain（HSV+连通域+inpaint），复用于拼接/参考图/世界逆解
                _terrain_pair = None
                try:
                    _ax0, _ay0, _aw0, _ah0 = (int(v) for v in auto)
                    _acrop = frame[_ay0:_ay0 + _ah0, _ax0:_ax0 + _aw0]
                    if getattr(_acrop, "size", 0):
                        import sys as _sys
                        _ex_dir = resource("examples")
                        if _ex_dir and _ex_dir not in _sys.path:
                            _sys.path.insert(0, _ex_dir)
                        import fullmap_scroll as _fs_prep
                        _terrain_pair = _fs_prep.prepare_terrain(
                            np.ascontiguousarray(_acrop), color_order="RGB")
                except Exception:
                    _terrain_pair = None
                stitch_off, scroll_conf = self._update_scroll_stitch(
                    frame, auto, prepared=_terrain_pair)
                scroll_off = list(stitch_off)
                # 参考图定位（首选）：整幅小地图美术里做一次模板匹配，直接给出
                # 绝对偏移——每帧都是绝对定位，不累计漂移，比贴边锚点可靠得多。
                # 预测位置 = 上次绝对位置 + 这段相对滚动量（小地图每帧只滚 1~2px）。
                _pred = None
                if self._ref_hold is not None:
                    _pred = (
                        self._ref_hold[0]
                        + (float(stitch_off[0]) - self._ref_hold[2]),
                        self._ref_hold[1]
                        + (float(stitch_off[1]) - self._ref_hold[3]),
                    )
                ref_loc = self._locate_reference(
                    frame, auto, now, pred=_pred, prepared=_terrain_pair)
                for m in markers or []:
                    if str(m.get("kind") or "") != "me":
                        continue
                    cx, cy = float(m.get("cx", 0.0)), float(m.get("cy", 0.0))
                    world_meta = self._load_map_meta(canvas, cx, cy, scroll_off)
                    if ref_loc is not None:
                        # 参考图定位口径：窗口左上角 = (canvas_x, canvas_y)，canvas 面板坐标
                        # 锚点死区（审计 B2，2026-12-19）：相位匹配的亚像素噪声让
                        # 原点每帧微调 0.8px（日志双峰间隔 1.984 常驻），<1px 的修正
                        # 不更新锚点，改用「旧锚点+滚动增量」输出，绝对锚定更稳。
                        _hold = getattr(self, "_ref_hold", None)
                        _ax = float(ref_loc[0])
                        _ay = float(ref_loc[1])
                        if (_hold is not None
                                and abs(_ax - float(_hold[0])) < 1.0
                                and abs(_ay - float(_hold[1])) < 1.0):
                            scroll_off = [
                                float(_hold[0]) + (float(stitch_off[0]) - float(_hold[2])),
                                float(_hold[1]) + (float(stitch_off[1]) - float(_hold[3])),
                            ]
                            scroll_conf = float(ref_loc[2])
                        else:
                            scroll_off = [_ax, _ay]
                            scroll_conf = float(ref_loc[2])
                            self._ref_hold = (_ax, _ay,
                                              float(stitch_off[0]), float(stitch_off[1]))
                    elif getattr(self, "_ref_hold", None) is not None:
                        # 参考图可用但本帧没定位到（遮挡/动画）：沿用上次绝对位置 +
                        # 相对滚动增量。绝不能退回相对偏移——两套坐标原点不同，
                        # 窗口矩形和黄点会整张跳一下。
                        scroll_off = [
                            self._ref_hold[0]
                            + (float(stitch_off[0]) - self._ref_hold[2]),
                            self._ref_hold[1]
                            + (float(stitch_off[1]) - self._ref_hold[3]),
                        ]
                    else:
                        # 兜底：贴边钳制绝对锚点（没有参考图的图用）
                        align = self._update_scroll_align(auto, (cx, cy),
                                                          world_meta, now)
                        if align and align.get("abs_panel") is not None:
                            scroll_off = [float(align["abs_panel"]),
                                          float(scroll_off[1]) if scroll_off else 0.0]
                            scroll_conf = max(scroll_conf,
                                              float(align.get("conf") or 0.0))
                    canvas_pos = minimap_autoframe.local_to_canvas(cx, cy, scroll_off)
                    if world_meta is not None:
                        try:
                            # fullmap_scroll 在 examples 目录，按需加载避免启动时炸
                            import sys as _sys
                            _ex_dir = resource("examples")
                            if _ex_dir and _ex_dir not in _sys.path:
                                _sys.path.insert(0, _ex_dir)
                            import fullmap_scroll as _fs  # noqa: F401
                            meta = _fs.MinimapMeta.from_dict(world_meta)
                            if meta is not None:
                                # 面板px → canvas px 用统一 k（1 面板px = 2^mag 世界px）；
                                # 长条/高图的小地图只显示局部窗口，整幅可见的 cw/vw 口径
                                # 会让 need_scroll 永远为 False（offset 恒 0、world 错位）。
                                vw = max(1, int(auto[2]))
                                vh = max(1, int(auto[3]))
                                cw, ch = meta.canvas_size
                                k = self._panel_to_canvas_scale(meta)
                                if k <= 0.0:
                                    k = 0.5 * (float(cw) / vw + float(ch) / vh)
                                # 拼接层 offset 是面板像素，换算成 canvas 像素再参与逆解
                                off_cx = float(scroll_off[0]) * k if scroll_off else 0.0
                                off_cy = float(scroll_off[1]) * k if scroll_off else 0.0
                                # 有整幅 canvas 图时才做模板匹配层（frame 是 RGB，转 BGR 并按 k 缩放到 canvas 尺度）
                                crop_bgr = None
                                _prepared_for_world = None
                                try:
                                    if meta.has_canvas() and frame is not None:
                                        if abs(k - 1.0) <= 1e-3 and _terrain_pair is not None:
                                            _prepared_for_world = _terrain_pair
                                        else:
                                            _crop = frame[int(auto[1]):int(auto[1]) + vh,
                                                          int(auto[0]):int(auto[0]) + vw]
                                            if getattr(_crop, "size", 0):
                                                crop_bgr = cv2.cvtColor(
                                                    _crop, cv2.COLOR_RGB2BGR)
                                                if abs(k - 1.0) > 1e-3:
                                                    _tw = max(1, int(round(vw * k)))
                                                    _th = max(1, int(round(vh * k)))
                                                    _interp = (cv2.INTER_LINEAR if k > 1.0
                                                               else cv2.INTER_AREA)
                                                    crop_bgr = cv2.resize(
                                                        crop_bgr, (_tw, _th),
                                                        interpolation=_interp)
                                except Exception:
                                    crop_bgr = None
                                    _prepared_for_world = None
                                res = _fs.local_to_world(
                                    meta, cx * k, cy * k,
                                    (vw * k, vh * k),
                                    crop=crop_bgr,
                                    stitched_off=(off_cx, off_cy),
                                    prepared_crop=_prepared_for_world)
                                world_res = dict(res)
                                world_reason = str(res.get("reason") or "-")
                                if res.get("ok"):
                                    world_pos = (res.get("world_x"), res.get("world_y"))
                                    # 黄点贴边（饱和）时位置钉死在小地图边缘，直接换算
                                    # 的 world_pos 会错误地停在边缘值、角色继续走就失锁。
                                    # 改用画布层位移增量（×2^mag）外推上次非饱和位置：
                                    # 画布拼接基于整幅纹理，卷轴地图贴边时 scroll_off
                                    # 仍在更新，增量可信。≤2s 内有效，超时后冻结在
                                    # 最后外推值（角色真卡在地图边时由脚本停滞探针接手）。
                                    if sat and canvas_pos is not None:
                                        try:
                                            _base = getattr(self, "_sat_extrap_base", None)
                                            _gen = int(getattr(self, "_map_generation", 0))
                                            if (_base is not None
                                                    and int(_base[2]) == _gen
                                                    and now - float(_base[3]) <= 2.0):
                                                _mag2 = float(getattr(
                                                    meta, "magnification", 4.0) or 4.0)
                                                _k2 = 2.0 ** _mag2
                                                world_pos = (
                                                    float(_base[0][0])
                                                    + (float(canvas_pos[0])
                                                       - float(_base[1][0])) * _k2,
                                                    float(_base[0][1])
                                                    + (float(canvas_pos[1])
                                                       - float(_base[1][1])) * _k2)
                                                world_reason = "saturated_extrapolate"
                                            else:
                                                world_reason = "saturated_edge_value"
                                        except Exception:
                                            world_reason = "saturated_extrapolate_failed"
                                    elif not sat and canvas_pos is not None:
                                        try:
                                            self._sat_extrap_base = (
                                                world_pos, canvas_pos,
                                                int(getattr(self, "_map_generation", 0)),
                                                now)
                                        except Exception:
                                            pass
                                    # 拓扑叠加换算比例：世界像素 → 画布（面板）像素。
                                    # 小地图 1 面板像素 = 2^mag 世界 px（mag=4 → 16 世界px）。
                                    try:
                                        _mag = float(getattr(meta, "magnification", 4.0) or 4.0)
                                        _inv = 1.0 / (2.0 ** _mag)
                                        world_scale = (_inv, _inv)
                                    except Exception:
                                        world_scale = None
                                    # 吸附到最近平台（x 覆盖 + y 最近），供脚本寻路
                                    # P2-H3: world_pos[1] 是身体中心，与下方 node_at 一致先 +SNAP_CHAR_OFFSET 还原脚底
                                    try:
                                        platform = _fs.snap_to_foothold(
                                            (world_meta or {}).get("footholds") or [],
                                            world_pos[0],
                                            world_pos[1] + SNAP_CHAR_OFFSET)
                                    except Exception:
                                        platform = None
                                    # 平台拓扑图：世界坐标 → 拓扑平台 id（寻路起点）。
                                    # 黄点/身体中心 y ≈ surface−45（00 §2，VERIFY expected_y 同语义），
                                    # 先 +45 还原平台面 y 再归属，与脚本侧 node_at(wx, wy+45, 90) 一致；
                                    # y_tol=90 覆盖平地行走黄点亚像素漂移 ×16 倍放大（约 25 世界px）。
                                    try:
                                        _pg = self._load_platform_graph()
                                        _nd = (_pg.node_at(
                                                   world_pos[0],
                                                   world_pos[1] + SNAP_CHAR_OFFSET,
                                                   y_tol=90.0)
                                               if _pg is not None else None)
                                        # 归属迟滞（审计 B1，2026-12-19）：黄点亚像素噪声
                                        # 会让平台交界处的归属每帧翻转（实测 14:05:33~35
                                        # pid P11→P13→P14 一秒一跳，脚本 FSM 反复重规划）。
                                        # 新候选需连续 2 帧一致才切换，期间保持旧归属。
                                        _cand_id = _nd.id if _nd else None
                                        _last_pid = getattr(self, "_last_platform_id", None)
                                        _pid_cand = getattr(self, "_platform_id_cand", None)
                                        _pid_run = int(getattr(self, "_platform_id_run", 0) or 0)
                                        if _cand_id == _last_pid:
                                            platform_id = _cand_id
                                            self._platform_id_cand = None
                                            self._platform_id_run = 0
                                        else:
                                            if _pid_cand == _cand_id:
                                                self._platform_id_run = _pid_run + 1
                                            else:
                                                self._platform_id_cand = _cand_id
                                                self._platform_id_run = 1
                                            platform_id = (_cand_id
                                                           if int(self._platform_id_run) >= 2
                                                           else _last_pid)
                                    except Exception:
                                        platform_id = None
                                    # 01 §6 两级吸附（给脚本直接用，避免自己再算）：
                                    #   平台：只吸 Y，身体中心 = 平台面 − 45（身高偏移），X 保持原样；
                                    #   梯绳：X 锁到中轴 ladder.x，Y 先换成脚底再夹进 [y1, y2]。
                                    # 严禁把吸附值当原始坐标参与跳跃抛物线（00 §2）。
                                    try:
                                        _sx = float(world_pos[0])
                                        _sy = (float(_nd.surface_y_at(_sx)) - SNAP_CHAR_OFFSET
                                               if _nd is not None else float(world_pos[1]))
                                        _on_rope = False
                                        # 2026-12-18 #40：绳/梯判定独立于平台归属——角色在绳中段时
                                        # _nd=None（离平台 >y_tol），以前 on_rope 永远算不出来，
                                        # 导致画布锚点 anchor_valid=False、黄点在绳上不更新位置。
                                        _feet = float(world_pos[1]) + SNAP_CHAR_OFFSET
                                        for _ld in getattr(_pg, "ladders", None) or []:
                                            if (abs(_sx - float(_ld.x)) <= SNAP_ROPE_X_TOL
                                                    and float(_ld.y1) - 4.0 <= _feet <= float(_ld.y2) + 4.0):
                                                _feet = min(max(_feet, float(_ld.y1)), float(_ld.y2))
                                                _sx = float(_ld.x)
                                                _sy = _feet - SNAP_CHAR_OFFSET
                                                _on_rope = True
                                                break
                                        if _nd is not None or _on_rope:
                                            snapped_pos = (_sx, _sy)
                                        else:
                                            snapped_pos = None
                                        on_rope = bool(_on_rope)
                                    except Exception:
                                        snapped_pos = None
                                        on_rope = False
                                else:
                                    world_reason = str(res.get("reason") or "-")
                        except Exception:
                            world_reason = "import_failed"
                    break
            except Exception:
                canvas_pos = None

        if auto and isinstance(self.key_config.get("combat_fence"), dict):
            if world_meta is None:
                try:
                    world_meta = self._load_map_meta(canvas, 0.0, 0.0, scroll_off)
                except Exception:
                    world_meta = None
            self._last_combat_fence_world = self._combat_fence_world_rect(
                world_meta, auto, scroll_off)
            self._sync_combat_fence_world_overlay(
                world_meta, auto, scroll_off, self._last_combat_fence_world)

        loc = {
            "auto": auto,
            "manual": [zx, zy, zw, zh] if has_manual else None,
            "delta": delta,
            "contains": contains,
            "canvas": canvas,
            "canvas_delta": canvas_delta,
            "canvas_pos": list(canvas_pos) if canvas_pos else None,
            "scroll_off": list(scroll_off) if scroll_off else None,
            "scroll_conf": round(float(scroll_conf), 3),
            # 当前地图 id（主界面搜索框选定，落 key_config.fullmap_map_id）
            "map_id": str((self.key_config.get("fullmap_map_id") or "")).strip(),
            "world_pos": list(world_pos) if world_pos else None,
            "world_scale": list(world_scale) if world_scale else None,
            "world_reason": world_reason,
            "world_offset": ([int(world_res.get("offset_x", 0)),
                              int(world_res.get("offset_y", 0))]
                             if world_res is not None else None),
            "world_match_score": (float(world_res.get("score", 0.0))
                                  if world_res is not None else 0.0),
            "world_match_reason": world_reason,
            "world_matched_x": bool(world_res and world_res.get("matched_x")),
            "world_matched_y": bool(world_res and world_res.get("matched_y")),
            "world_need_scroll": ([bool(world_res.get("need_scroll_x")),
                                   bool(world_res.get("need_scroll_y"))]
                                  if world_res is not None else None),
            "combat_fence_world": (dict(self._last_combat_fence_world or {})
                                   or None),
            # 01 §6 吸附坐标：[(x, y)]，平台只吸 Y、梯绳锁中轴；None 表示未吸附
            "snapped_pos": list(snapped_pos) if snapped_pos else None,
            "on_rope": bool(on_rope),
            # 当前吸附到的平台：{index, x1, x2, y, u, dy}，脚本寻路直接用
            "platform": platform,
            # 拓扑平台 id（PlatformGraph 节点号）：脚本 A* 寻路的起点
            "platform_id": platform_id,
            "saturated": bool(sat),
            "edge": edge,
            "reason": reason,
            # 检测批 generation：切图后旧图检测结果应被丢弃（03 §8.2）
            "generation": int(getattr(self, "_map_generation", 0)),
        }
        # 暂存 world 坐标供 1 秒限频日志读取（同一帧不再重算）
        try:
            self._last_world_pos = tuple(world_pos) if world_pos else None
            self._last_world_reason = str(world_reason or "")
            self._last_world_offset = ([int(world_res.get("offset_x", 0)),
                                       int(world_res.get("offset_y", 0))]
                                      if world_res is not None else None)
            self._last_world_match_score = (float(world_res.get("score", 0.0))
                                            if world_res is not None else 0.0)
            self._last_world_matched = (
                bool(world_res.get("matched_x")) and bool(world_res.get("matched_y"))
                if world_res is not None else False)
            self._last_platform = platform
            self._last_platform_id = platform_id
            self._last_scroll_off = (tuple(float(v) for v in scroll_off)
                                     if scroll_off else None)
        except Exception:
            pass
        # 画布视图：把本帧定位结果喂给面板（限频贴图+黄点显示）
        self._feed_canvas_panel(frame, loc)
        return loc

    def _load_platform_graph(self, map_id=None):
        """按 map_id 加载完整 maps JSON 并构建平台拓扑图（缓存复用）。

        注意：_load_map_meta 返回的是裁剪后的 minimap 段（无 footholds/map_id），
        不能直接喂给 PlatformGraphBuilder；这里必须重新读取完整地图文件。
        构建失败返回 None，不影响定位主流程。
        """
        cfg = {}
        try:
            cfg = getattr(self, "_minimap_settings", lambda: {})() or {}
        except Exception:
            pass
        mid = str(map_id or cfg.get("fullmap_map_id") or "").strip()
        if not mid:
            return None
        # 进程内按 map_id 缓存：命中直接返回。此前每帧都走 load_or_build_topology
        # 并打印 [全图·拓扑]，一分钟刷近 3000 行日志；脚本侧 _FULLMAP_GRAPH_CACHE
        # 同为按 mid 缓存，行为保持一致。地图/标定文件变化通过重选地图或重启生效。
        cache = getattr(self, "_platform_graph_cache", None)
        if cache is not None and cache[0] == mid:
            if cache[1] is not None:
                return cache[1]
            # 构建失败过：30s 内不再重试，避免每帧重试刷错误日志
            if time.monotonic() - float(
                    getattr(self, "_platform_graph_fail_at", 0.0)) < 30.0:
                return None
        # 定位完整 maps JSON（兼容 fullmap_data_dir + <id>.json / sakaliliqu/map 9位零填充 <id:09d>.json）
        import sys as _sys
        _ex_dir = resource("examples")
        if _ex_dir and _ex_dir not in _sys.path:
            _sys.path.insert(0, _ex_dir)
        target = None
        path = str(cfg.get("fullmap_map_json") or "").strip()
        if path and os.path.isfile(path):
            target = path
        else:
            cands = self._fullmap_map_json_candidates(mid, cfg, explicit_dir=path if os.path.isdir(path) else "")
            for p in cands:
                if p and os.path.isfile(p):
                    target = p
                    break
        graph = None
        if not target:
            self._log_script(f"[全图·拓扑] 未找到 map={mid} 的 maps JSON")
        else:
            try:
                import fullmap_graph as _fg
                calibration_path = resource("assets", "minimap_x_calibrations.json")
                if not os.path.isfile(calibration_path):
                    calibration_path = None
                graph = _fg.load_or_build_topology(
                    mid, target, resource("assets", "topology_cache"),
                    merge_short_platforms=bool(cfg.get("fullmap_merge_short_platforms", False)),
                    enable_teleport=bool(cfg.get("fullmap_enable_teleport", True)),
                    teleport_distance_px=float(
                        cfg.get("fullmap_teleport_distance_px", 150.0)),
                    calibration_path=calibration_path)
                st = graph.stats()
                _sp_tot = sum(int(getattr(n, "spawn_count", 0) or 0) for n in graph.nodes.values())
                _sp_tag = f" 刷怪点={_sp_tot}" if getattr(graph, "has_life_data", False) else ""
                self._log_script(
                    f"[全图·拓扑] map={mid} 平台={st['platforms']} "
                    f"边={st['edges']}{_sp_tag} {st['by_action']}")
            except Exception as exc:
                self._log_script(f"[全图·拓扑] 构建失败：{exc}")
                graph = None
        if graph is None:
            self._platform_graph_fail_at = time.monotonic()
        self._platform_graph_cache = (mid, graph)
        return graph

    def _load_map_meta(self, canvas, cx, cy, scroll_off) -> dict | None:
        """加载当前地图的 miniMap 段（兼容旧 mxdjson 与 sakaliliqu/map 双格式）。

        优先级（从高到低）：
          1. 内存缓存（同一地图只加载一次；fullmap_map_id 变化时清掉）
          2. CONFIG["fullmap_map_json"] 显式指定的 JSON 文件或目录
          3. CONFIG["fullmap_map_id"] 在 fullmap_data_dir 及 maps 目录查找 <id>.json / <id:09d>.json

        找不到或解析失败返回 None，locator 继续输出画布坐标。
        """
        cache = getattr(self, "_map_meta_cache", None)
        if cache is not None:
            return cache
        target = None
        cfg = {}
        try:
            cfg = getattr(self, "_minimap_settings", lambda: {})() or {}
        except Exception:
            pass
        mid = str(cfg.get("fullmap_map_id") or "").strip()
        path = str(cfg.get("fullmap_map_json") or "").strip()
        if path and os.path.isfile(path):
            target = path
        elif mid:
            # 尝试 2：按 map_id 在配置的地图目录与默认候选目录查找（含 9 位零填充命名）
            candidates = self._fullmap_map_json_candidates(
                mid, cfg, explicit_dir=path if os.path.isdir(path) else "")
            for p in candidates:
                if p and os.path.isfile(p):
                    target = p
                    break
        if not target:
            return None
        try:
            with open(target, encoding="utf-8") as fp:
                j = json.load(fp)
        except Exception:
            return None
        if not isinstance(j, dict):
            return None
        mm = j.get("miniMap") if isinstance(j.get("miniMap"), dict) else j.get("minimap")
        if not isinstance(mm, dict):
            return None
        mm = dict(mm)
        mm["_source_json_path"] = target
        if "footholds" not in mm:
            fhs = j.get("footholds") if isinstance(j.get("footholds"), list) else j.get("foothold")
            if isinstance(fhs, list):
                mm["footholds"] = fhs
        self._map_meta_cache = mm
        return mm

    def _load_static_minimap_yellow_mask(self, mid: str, meta: dict | None):
        """缓存当前地图静态底图的高饱和亮黄掩膜（仅标出底图自带的亮黄图标/灯饰）。

        返回 dict {"mask": uint8 2D, "space": "panel"|"canvas", "ox": float, "oy": float} 或 None。
        """
        if cv2 is None:
            return None
        src_path = str((meta or {}).get("_source_json_path") or "")
        png_rel = str((meta or {}).get("png_file") or "")
        cache_key = (str(mid or ""), src_path, png_rel)
        cached = getattr(self, "_bg_yellow_cache", None)
        if isinstance(cached, tuple) and len(cached) == 2 and cached[0] == cache_key:
            return cached[1]
        from . import minimap as _mm_cv
        entry = None
        # 1) 优先用参考图（已是面板像素坐标，带 origin 偏移）
        try:
            ref = minimap_reference.get_reference(mid) if mid else None
            if ref is not None and getattr(ref, "rgb", None) is not None and ref.rgb.size > 0:
                hsv = cv2.cvtColor(ref.rgb, cv2.COLOR_RGB2HSV)
                m = _mm_cv._me_core_mask(hsv)
                if cv2.countNonZero(m) > 0:
                    m = cv2.dilate(m, np.ones((3, 3), np.uint8))
                    entry = {
                        "mask": m,
                        "space": "panel",
                        "ox": float(ref.origin_x()),
                        "oy": float(ref.origin_y()),
                    }
        except Exception:
            entry = None
        # 2) 回退：读取地图 JSON 的 miniMap.png_file（如 minimaps/101030101.png，支持中文路径）
        if entry is None and png_rel:
            cand_paths = []
            if os.path.isabs(png_rel):
                cand_paths.append(png_rel)
            elif src_path:
                d1 = os.path.dirname(os.path.abspath(src_path))
                d2 = os.path.dirname(d1)
                cand_paths.append(os.path.join(d1, png_rel))
                cand_paths.append(os.path.join(d2, png_rel))
            for p in cand_paths:
                if not (p and os.path.isfile(p)):
                    continue
                try:
                    raw = cv2.imdecode(np.fromfile(p, dtype=np.uint8), cv2.IMREAD_COLOR)
                    if raw is None or raw.size == 0:
                        continue
                    rgb = cv2.cvtColor(raw, cv2.COLOR_BGR2RGB)
                    hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
                    m = _mm_cv._me_core_mask(hsv)
                    if cv2.countNonZero(m) > 0:
                        m = cv2.dilate(m, np.ones((3, 3), np.uint8))
                        entry = {
                            "mask": m,
                            "space": "canvas",
                            "ox": 0.0,
                            "oy": 0.0,
                        }
                    break
                except Exception:
                    continue
        self._bg_yellow_cache = (cache_key, entry)
        return entry

    def _slice_bg_yellow_mask(self, detect_zone, meta: dict | None,
                              k: float, scroll_off):
        """把当前地图静态亮黄底图掩膜切到 detect_zone 的局部 (zh, zw) 窗口。"""
        if cv2 is None or detect_zone is None:
            return None
        zw, zh = int(detect_zone[2]), int(detect_zone[3])
        if zw < 8 or zh < 8:
            return None
        mid = str((self.key_config.get("fullmap_map_id") or "")).strip()
        entry = self._load_static_minimap_yellow_mask(mid, meta)
        if not entry:
            return None
        full_m = entry["mask"]
        mh, mw = full_m.shape[:2]
        if entry["space"] == "panel":
            ox = float(scroll_off[0]) if scroll_off else 0.0
            oy = float(scroll_off[1]) if scroll_off else 0.0
            x0 = int(round(ox + float(entry["ox"])))
            y0 = int(round(oy + float(entry["oy"])))
            if x0 < 0 or y0 < 0 or x0 + zw > mw or y0 + zh > mh:
                return None
            return full_m[y0:y0 + zh, x0:x0 + zw]
        # canvas 空间：全图可见时直接缩放到面板尺寸；卷轴图按 scroll_off*k 裁窗口再缩放
        kk = float(k) if k and k > 0.0 else (0.5 * (mw / float(zw) + mh / float(zh)))
        win_cw = max(1, int(round(zw * kk)))
        win_ch = max(1, int(round(zh * kk)))
        if abs(mw - win_cw) <= 4 and abs(mh - win_ch) <= 4:
            sub = full_m
        elif scroll_off is not None:
            cx0 = int(round(float(scroll_off[0]) * kk))
            cy0 = int(round(float(scroll_off[1]) * kk))
            if cx0 < 0 or cy0 < 0 or cx0 + win_cw > mw or cy0 + win_ch > mh:
                return None
            sub = full_m[cy0:cy0 + win_ch, cx0:cx0 + win_cw]
        else:
            return None
        if sub.shape[0] == zh and sub.shape[1] == zw:
            return sub
        return cv2.resize(sub, (zw, zh), interpolation=cv2.INTER_NEAREST)

    def _log_minimap_diag(self, diag: dict, frame, zone) -> None:
        """黄菱形丢失时输出一次「哪条判据没过」的取证日志 + 截图（10s 限频）。"""
        now = time.monotonic()
        if now - self._mm_diag_at < 10.0:
            return
        self._mm_diag_at = now
        best = diag.get("best") or {}
        if best:
            fails = "/".join(best.get("fails") or ["无"])
            text = (f"[小地图] 黄菱形丢失诊断：黄色连通域 "
                    f"{diag.get('color_components', 0)} 个"
                    f"（严格阈值 {diag.get('strict_components', 0)} 个），最强候选 "
                    f"{best.get('w')}×{best.get('h')} area={best.get('area')} "
                    f"extent={best.get('extent')} 顶点={best.get('vertices')} "
                    f"白心={'是' if best.get('white_core') else '否'} → 未通过：{fails}")
        else:
            text = (f"[小地图] 黄菱形丢失诊断：区域 {diag.get('zone')} 内没有黄色连通域"
                    f"（面积允许 {diag.get('area_min')}~{diag.get('area_max')}）")
        self._log_script(text)
        path = self._save_minimap_diag(frame, zone)
        if path:
            self._log_script(f"[小地图] 诊断截图：{path}")

    def _save_minimap_diag(self, frame, zone) -> str | None:
        """把丢失帧的小地图区域存成 PNG，保留最近 20 张。"""
        try:
            import cv2
        except Exception:
            return None
        try:
            lx, ly, zw, zh = (int(v) for v in zone)
            crop = frame[ly:ly + zh, lx:lx + zw]
            if crop is None or getattr(crop, "size", 0) == 0:
                return None
            out_dir = os.path.join(app_dir(), "logs", "minimap_diag")
            os.makedirs(out_dir, exist_ok=True)
            path = os.path.join(out_dir,
                                time.strftime("mm_lost_%Y%m%d_%H%M%S.png"))
            if not cv2.imwrite(path, cv2.cvtColor(crop, cv2.COLOR_RGB2BGR)):
                return None
            files = sorted(f for f in os.listdir(out_dir) if f.endswith(".png"))
            for old in files[:-20]:
                try:
                    os.remove(os.path.join(out_dir, old))
                except OSError:
                    pass
            return path
        except Exception:
            return None

    def _find_autoframe_box(self, frame) -> dict:
        """P0: 先裁左上角 ROI 再转 BGR，避免 1080p 整帧转色卡主线程。"""
        roi = self._autoframe_roi()
        if frame is None or cv2 is None:
            return {"ok": False, "reason": "unavailable"}
        fh, fw = frame.shape[:2]
        if roi is None:
            rx, ry, rw, rh = 0, 0, int(fw * minimap_autoframe.ROI_W_RATIO), int(fh * minimap_autoframe.ROI_H_RATIO)
        else:
            rx, ry, rw, rh = (int(v) for v in roi)
        rx = max(0, min(rx, fw - 1))
        ry = max(0, min(ry, fh - 1))
        rw = max(1, min(rw, fw - rx))
        rh = max(1, min(rh, fh - ry))
        sub = frame[ry:ry + rh, rx:rx + rw]
        if sub.size == 0:
            return {"ok": False, "reason": "empty_roi"}
        sub_bgr = cv2.cvtColor(sub, cv2.COLOR_RGB2BGR) if getattr(sub, "ndim", 0) == 3 else sub
        res = minimap_autoframe.find_inner_box(sub_bgr, (0, 0, rw, rh))
        if res.get("ok"):
            res = dict(res)
            res["x"] = int(res["x"]) + rx
            res["y"] = int(res["y"]) + ry
        return res

    def _autoframe_roi(self):
        """寻框 ROI：识别区左上 40%×50%，坐标必须是 **frame 内坐标**。

        frame 有两种来源，不能一律拿 region 的 (x,y) 当 ROI 偏移：
        - 区域裁剪图（屏幕抓取 / 窗口抓取）：frame (0,0) 就是识别区左上角
          → ROI 从 (0,0) 开始；
        - 设备整帧（采集卡 / LKVM）：frame 是整幅画面，region 是帧内坐标
          → ROI 从 (region.x, region.y) 开始。
        以前不管哪种都按 region 偏移：屏幕模式下把 ROI 推到游戏画面中间，
        自动框框到树丛/房子（实测 auto=[642,209,141,149]），窗口尺寸与参考图
        对不上 → 参考图定位整个失效。
        """
        region = getattr(self, "region", None)
        if not region:
            return None
        try:
            rx, ry, rw, rh = (int(v) for v in region)
        except (TypeError, ValueError):
            return None
        if rw <= 0 or rh <= 0:
            return None
        ox, oy = rx, ry
        f = getattr(self, "frame", None)
        try:
            fh, fw = int(f.shape[0]), int(f.shape[1])
        except Exception:
            fh = fw = 0
        if self.capture_source == "screen" or (
                fw > 0 and fh > 0 and fw == rw and fh == rh):
            # frame 就是识别区裁剪图（0,0 = 区域左上角）
            ox = oy = 0
        return (max(0, ox), max(0, oy),
                max(1, int(rw * minimap_autoframe.ROI_W_RATIO)),
                max(1, int(rh * minimap_autoframe.ROI_H_RATIO)))

    def _update_scroll_stitch(self, frame, box, prepared=None):
        """每帧更新画布累积偏移，返回 (offset, conf)。

        画布框变化（换图/改分辨率）时重置，避免旧偏移污染新图。
        """
        x, y, w, h = (int(v) for v in box)
        if (x, y, w, h) != getattr(self, "_scroll_box", None):
            self._scroll_box = (x, y, w, h)
            if getattr(self, "_scroll_stitch", None) is not None:
                self._scroll_stitch.reset()
            if getattr(self, "_scroll_align", None) is not None:
                self._scroll_align.reset()
            self._ref_hold = None     # 相对偏移归零，参考图的「上次绝对位置」也失效
            self._ref_pending = None
            # 画布视图联动重置：旧偏移坐标系已失效
            self._reset_canvas_panel()
        if getattr(self, "_scroll_stitch", None) is None:
            self._scroll_stitch = minimap_autoframe.CanvasStitcher()
        if (isinstance(prepared, (tuple, list)) and len(prepared) >= 2
                and prepared[0] is not None and prepared[1] is not None):
            gray, terrain = prepared[0], prepared[1]
            return self._scroll_stitch.update(gray, terrain)
        crop = frame[y:y + h, x:x + w]
        if crop.size == 0:
            st = self._scroll_stitch
            return list(st.offset), st.conf
        # V3：完整 Canvas 匹配与实时拼接共用同一套不透明地形掩膜。
        # frame 是 RGB，prepare_terrain 内部统一转 BGR 后剔除动态标记。
        import sys as _sys
        _ex_dir = resource("examples")
        if _ex_dir and _ex_dir not in _sys.path:
            _sys.path.insert(0, _ex_dir)
        import fullmap_scroll as _fs
        gray, terrain = _fs.prepare_terrain(crop, color_order="RGB")
        return self._scroll_stitch.update(gray, terrain)

    def _locate_reference(self, frame, box, now, pred=None, prepared=None):
        """参考图定位：把当前小地图窗口在整幅小地图美术里搜出绝对位置。

        返回值 (canvas_x, canvas_y, score)。两者是窗口左上角在「canvas 面板坐标」
        里的位置（0 = canvas 左/上边界），可直接当 scroll_off 用；纵向不卷轴的地图
        canvas_y 恒 0。

        坐标换算：参考图边界比 canvas 边界多出手绘延伸（origin_panel，射手村
        实测横线上 58 面板px），必须减去才能喂给 local_to_world——否则世界坐标
        整体偏 ≈928 世界px，平台吸附、平台编号全跟着偏。

        pred 为预测位置 (x, y)（上一帧 canvas 坐标 + 相对滚动增量）：小地图每帧
        只滚 1~2px，有预测时只在 ±16px 内搜索，既快又不会跳到「长相相似的另一片
        树林」；没有预测/局部失败才放开约束全局搜，但全局结果要求更严（得分 +
        双峰间隔），跳变超 40px 还要连续两帧一致才采纳。
        """
        try:
            mid = str(self.key_config.get("fullmap_map_id") or "").strip()
            if not mid:
                return None
            ref = minimap_reference.get_reference(mid)
            if ref is None or frame is None or box is None:
                return None
            x, y, w, h = (int(v) for v in box)
            crop = frame[y:y + h, x:x + w]
            if crop.size == 0:
                return None
            if abs(w - int(ref.box_w)) > 2 or abs(h - int(ref.box_h)) > 2:
                # 画布框与参考图尺寸差超过 ±2px 容差（自动框锁错/换分辨率）：locate() 会静默
                # 返回 None，这里补一条变化门控日志，便于一眼看出参考图定位被跳过。
                key = (w, h)
                if key != getattr(self, "_ref_size_warn_key", None):
                    self._ref_size_warn_key = key
                    self._log_script(
                        f"[全图·参考] 画布框 {w}×{h} 与参考图 "
                        f"{int(ref.box_w)}×{int(ref.box_h)} 尺寸差 >2px，"
                        "跳过参考图定位")
                return None
            self._ref_size_warn_key = None
            origin_x = float(ref.origin_x())
            origin_y = float(ref.origin_y())
            got = None
            if prepared is None:
                try:
                    prepared = minimap_reference._terrain_pair(crop)
                except Exception:
                    prepared = None
            if pred is not None:
                # locate 的搜索中心是参考图坐标，预测值要先加回 origin
                got = ref.locate(crop,
                                 pred_x=float(pred[0]) + origin_x,
                                 pred_y=float(pred[1]) + origin_y,
                                 search=16,
                                 prepared=prepared)
                if (got and got["x"] is not None
                        and got["score"] >= 0.70 and got["margin"] >= 0.02):
                    self._ref_pending = None
                    return self._accept_reference(got, origin_x, origin_y, now)
            got = ref.locate(crop, prepared=prepared)
            if (not got or got["x"] is None
                    or got["score"] < 0.85 or got["margin"] < 0.03):
                return None
            cx_canvas = float(got["x"]) - origin_x
            cy_canvas = float(got["y"]) - origin_y
            if (pred is None
                    or abs(cx_canvas - float(pred[0])) > 40.0
                    or abs(cy_canvas - float(pred[1])) > 40.0):
                # 首次定位 / 跳变（传送、跟丢后重捕）：连续两帧给同一位置才采纳
                pend = getattr(self, "_ref_pending", None)
                if (pend is None
                        or abs(cx_canvas - float(pend[0])) > 6.0
                        or abs(cy_canvas - float(pend[1])) > 6.0):
                    self._ref_pending = (cx_canvas, cy_canvas)
                    return None
            self._ref_pending = None
            return self._accept_reference(got, origin_x, origin_y, now)
        except Exception:
            return None

    def _accept_reference(self, got, origin_x, origin_y, now):
        """采纳一次参考图定位：换算成 canvas 面板坐标，变化门控写日志。"""
        score = float(got["score"])
        ref_x = float(got["x"])
        ref_y = float(got["y"])
        lx = ref_x - float(origin_x)
        ly = ref_y - float(origin_y)
        key = (int(round(lx)), int(round(ly)), round(score, 2))
        if key != getattr(self, "_ref_log_key", None):
            self._ref_log_key = key
            if now - float(getattr(self, "_ref_log_at", 0.0)) >= 0.5:
                self._ref_log_at = now
                self._log_verbose(
                    f"[全图·参考] score={score:.3f} 双峰间隔="
                    f"{float(got.get('margin') or 0.0):.3f} "
                    f"canvas=({lx:.1f},{ly:.1f})面板px"
                    f"（参考图=({ref_x:.1f},{ref_y:.1f})"
                    f"-原点({float(origin_x):.1f},{float(origin_y):.1f})）")
        return (lx, ly, score)

    def _update_scroll_align(self, box, dot_local, world_meta, now):
        """贴边钳制绝对锚点：把相对滚动升级成绝对画布偏移。

        相对滚动只给位移量，起步没有绝对原点；小地图美术又与 foothold 几何
        不同源（实测轮廓匹配无法唯一确定横向偏移），所以绝对位置只认「窗口
        滚到画布边界后地图不再滚动、黄点继续移动」这条几何约束，并按平台层
        校验候选偏移是否真的落在可站平台上。
        """
        if not box or dot_local is None or world_meta is None:
            return None
        try:
            import sys as _sys
            _ex_dir = resource("examples")
            if _ex_dir and _ex_dir not in _sys.path:
                _sys.path.insert(0, _ex_dir)
            import fullmap_scroll as _fs
            meta = _fs.MinimapMeta.from_dict(world_meta)
        except Exception:
            return None
        if meta is None:
            return None
        try:
            cw, ch = meta.canvas_size
            vw = max(1, int(box[2]))
            vh = max(1, int(box[3]))
            k = self._panel_to_canvas_scale(meta)
            if k <= 0.0:
                k = 0.5 * (float(cw) / vw + float(ch) / vh)
            key = (str(getattr(self, "_locator_map_id", "") or ""),
                   int(cw), int(ch))
            if self._scroll_align is None or key != self._scroll_align_key:
                self._scroll_align = minimap_align.ScrollAligner()
                self._scroll_align_key = key
                self._scroll_align_layers = self._build_align_layers(meta, cw, ch)
            self._scroll_align.set_platform_layers(self._scroll_align_layers)
            res = self._scroll_align.update(
                box, dot_local, (vw * k, vh * k), (cw, ch),
                getattr(self, "_scroll_stitch", None), now)
        except Exception:
            return None
        if now - float(getattr(self, "_scroll_align_log_at", 0.0)) >= 1.0:
            src = str(res.get("src") or "rel")
            prev_src = getattr(self, "_scroll_align_src", None)
            self._scroll_align_src = src
            # 只在「锚点进入/丢失」时打日志，避免每帧刷屏
            if src != prev_src:
                self._scroll_align_log_at = now
                if src == "clamp":
                    self._log_verbose(
                        f"[全图·对齐] 贴边锚定 abs="
                        f"{float(res.get('abs') or 0.0):.1f}画布px"
                        f" edge={int(res.get('edge') or 0):+d}"
                        f" rel={float(res.get('offset', [0.0, 0.0])[0]):.1f}面板px"
                        f" 黄点=({float(dot_local[0]):.1f},"
                        f"{float(dot_local[1]):.1f})")
                else:
                    self._log_verbose(
                        f"[全图·对齐] 锚点失效，回到相对滚动"
                        f" rel={float(res.get('offset', [0.0, 0.0])[0]):.1f}面板px"
                        f" 黄点=({float(dot_local[0]):.1f},"
                        f"{float(dot_local[1]):.1f})")
        return res

    def _capture_scroll_seq(self, frame, box, markers) -> None:
        """卷轴自拼接标定采集：把画布小图逐帧落盘，供离线估计滚动偏移。

        只采「有黄点且画布已定位」的帧——没有黄点就无法把画布内容与角色位置
        对齐。每次运行写一个独立时间戳子目录，避免多次采集混在一起；
        限频约 10fps，采够素材后把 FULLMAP_SCROLL_CAPTURE 改为 False 即可停。
        """
        cap_on = (bool(self.fullmap_scroll_capture_check.isChecked())
                  if hasattr(self, "fullmap_scroll_capture_check")
                  else bool(self.key_config.get("fullmap_scroll_capture", FULLMAP_SCROLL_CAPTURE)))
        if not cap_on or frame is None or box is None:
            return
        now = time.monotonic()
        if now - float(getattr(self, "_scroll_cap_at", 0.0)) \
                < FULLMAP_SCROLL_MIN_INTERVAL:
            return
        me = next((m for m in markers if str(m.get("kind")) == "me"), None)
        if me is None:
            return
        x, y, w, h = (int(v) for v in box)
        crop = frame[y:y + h, x:x + w]
        if crop.size == 0:
            return
        self._scroll_cap_at = now
        # 画布坐标日志：偏移由 _fullmap_locator 每帧更新，这里只读不重算，
        # 避免同一帧被累积两次。
        try:
            st = getattr(self, "_scroll_stitch", None)
            if st is not None and now - float(
                    getattr(self, "_scroll_log_at", 0.0)) >= 1.0:
                self._scroll_log_at = now
                off = list(st.offset)
                dcx = float(me.get("cx", 0.0))
                dcy = float(me.get("cy", 0.0))
                wp = getattr(self, "_last_world_pos", None)
                wr = getattr(self, "_last_world_reason", "") or ""
                world_str = (f"world=({wp[0]:+.1f},{wp[1]:+.1f}) wreason={wr}"
                             if wp else "world=None")
                woff = getattr(self, "_last_world_offset", None)
                wdiag = (f" woff={woff or 'None'}"
                         f" match={int(bool(getattr(self, '_last_world_matched', False)))}"
                         f" score={float(getattr(self, '_last_world_match_score', 0.0)):.3f}")
                pf = getattr(self, "_last_platform", None)
                plat_str = (f" plat=#{int(pf['index'])} u={float(pf['u']):.2f}"
                            f" dy={float(pf['dy']):.0f}" if pf else "")
                _pid = getattr(self, "_last_platform_id", None)
                if _pid is not None:
                    plat_str += f" pid=P{int(_pid)}"
                line = (f"[全图·画布] off=({off[0]:+.2f},{off[1]:+.2f}) "
                        f"canvas=({off[0] + dcx:.1f},{off[1] + dcy:.1f}) "
                        f"conf={st.conf:.3f} dot=({dcx:.1f},{dcy:.1f}) "
                        f"{world_str}{wdiag}{plat_str}")
                # 变化门控：静止时偏移/黄点/世界坐标均不变，直接不写日志
                if line != getattr(self, "_canvas_log_last", None):
                    self._canvas_log_last = line
                    self._log_verbose(line)
        except Exception:
            pass
        try:
            out_dir = getattr(self, "_scroll_cap_dir", None)
            if not out_dir:
                out_dir = os.path.join(
                    app_dir(), FULLMAP_SCROLL_DIR,
                    time.strftime("%Y%m%d_%H%M%S"))
                os.makedirs(out_dir, exist_ok=True)
                self._scroll_cap_dir = out_dir
                self._log_verbose(f"[全图·采集] 画布序列开始落盘：{out_dir}")
            idx = int(getattr(self, "_scroll_cap_n", 0))
            self._scroll_cap_n = idx + 1
            # 用 imencode + tofile 而不是 imwrite：项目路径含中文，imwrite 会静默失败
            ok, buf = cv2.imencode(
                ".png", cv2.cvtColor(crop, cv2.COLOR_RGB2BGR))
            if ok:
                buf.tofile(os.path.join(out_dir, f"seq_{idx:06d}.png"))
            with open(os.path.join(out_dir, "seq.csv"), "a",
                      encoding="utf-8") as fp:
                fp.write(f"{idx},{now:.3f},{x},{y},{w},{h},"
                         f"{float(me.get('cx', 0.0)):.2f},"
                         f"{float(me.get('cy', 0.0)):.2f}\n")
        except Exception:
            pass

    def _log_fullmap_diag(self, frame, manual, locator) -> None:
        """全图巡路丢黄点时保存整帧对照图，10 秒限频。"""
        now = time.monotonic()
        if now - float(getattr(self, "_fullmap_diag_at", 0.0)) < 10.0:
            return
        self._fullmap_diag_at = now
        loc = locator or {}
        auto = loc.get("auto")
        reason = str(loc.get("reason") or "-")
        # 变化门控：持续丢失且手画框/自动框/原因都没变时不重复落盘与刷日志，
        # 只有丢失开始或现场变化（换框/换原因）才写一条。
        key = (reason,
               tuple(int(v) for v in manual) if manual is not None else None,
               tuple(int(v) for v in auto) if auto is not None else None)
        if key == getattr(self, "_fullmap_diag_key", None):
            return
        self._fullmap_diag_key = key
        path = self._save_fullmap_diag(frame, manual, auto)
        self._log_script(
            f"[全图·诊断] 黄菱形丢失：auto={auto or 'None'} "
            f"manual={list(manual) if manual is not None else 'None'} "
            f"reason={reason}；整帧截图={path or '保存失败'}")

    def _save_fullmap_diag(self, frame, manual, auto) -> str | None:
        """整帧画出手画框（红）与自动框（绿），保留最近 20 张。"""
        try:
            if frame is None or getattr(frame, "size", 0) == 0:
                return None
            canvas = frame.copy()
            for box, color, label in (
                    (manual, (255, 70, 70), "manual"),
                    (auto, (50, 255, 50), "auto")):
                if not box:
                    continue
                x, y, w, h = (int(v) for v in box)
                cv2.rectangle(canvas, (x, y), (x + w - 1, y + h - 1), color, 2)
                cv2.putText(canvas, label, (max(0, x), max(14, y - 5)),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.5, color, 1, cv2.LINE_AA)
            out_dir = os.path.join(app_dir(), "logs", "minimap_diag")
            os.makedirs(out_dir, exist_ok=True)
            path = os.path.join(out_dir,
                                time.strftime("fullmap_lost_%Y%m%d_%H%M%S.png"))
            # imwrite 在中文路径/写入锁下会间歇性 permission denied
            # （实测启动期偶发失败），与 _capture_scroll_seq 一致改用
            # imencode + tofile（Python Unicode API），失败重试一次。
            ok, buf = cv2.imencode(".png", cv2.cvtColor(canvas, cv2.COLOR_RGB2BGR))
            if ok:
                buf.tofile(path)
            if not os.path.isfile(path):
                time.sleep(0.05)
                if ok:
                    buf.tofile(path)
            if not os.path.isfile(path):
                return None
            files = sorted(f for f in os.listdir(out_dir)
                           if f.startswith("fullmap_lost_") and f.endswith(".png"))
            for old in files[:-20]:
                try:
                    os.remove(os.path.join(out_dir, old))
                except OSError:
                    pass
            return path
        except Exception:
            return None

    # ---------------------- 地图搜索（全图巡路） ---------------------- #
    def _fullmap_map_json_candidates(self, mid: str, cfg: dict | None = None,
                                     explicit_dir: str = "") -> list[str]:
        base = str((cfg or self.key_config).get("fullmap_data_dir") or "").strip()
        s = str(mid or "").strip()
        names: list[str] = [f"{s}.json"] if s else []
        if s.isdigit():
            for fn in (f"{int(s):09d}.json", f"{int(s)}.json"):
                if fn not in names:
                    names.append(fn)
        dirs: list[str] = []
        if explicit_dir:
            dirs.append(explicit_dir)
        if base:
            dirs.append(os.path.join(base, "maps"))
            dirs.append(base)
        dirs.extend([
            resource("..", "maps"),
            resource("maps"),
            r"E:\w11\XUEXI\mxdjson\data\maps",
        ])
        cands: list[str] = []
        for d in dirs:
            if not d:
                continue
            for fn in names:
                cands.append(os.path.join(d, fn))
        return cands

    def _fullmap_lib_candidates(self) -> list[str]:
        base = str(self.key_config.get("fullmap_data_dir") or "").strip()
        cands: list[str] = []
        if base:
            cands.append(os.path.join(base, "client", "local_maps.json"))
            cands.append(os.path.join(base, "local_maps.json"))
            cands.append(os.path.join(os.path.dirname(base), "client", "local_maps.json"))
        cands.extend(MAP_LIB_JSON_CANDIDATES)
        return cands

    def _load_map_lib(self) -> list:
        """加载地图名称库：[(map_id, 显示文本, 搜索键)]；失败返回 []。"""
        if self._map_lib is not None:
            return self._map_lib
        lib = []
        for path in self._fullmap_lib_candidates():
            if not os.path.isfile(path):
                continue
            try:
                with open(path, encoding="utf-8") as fh:
                    raw = json.load(fh)
            except Exception:
                continue
            if not isinstance(raw, list):
                continue
            for e in raw:
                mid = str(e.get("map_id") or "").strip()
                if not mid:
                    continue
                name = str(e.get("name_cn") or e.get("name_en") or "").strip()
                street = str(e.get("street") or "").strip()
                display = (f"{mid} {street}{name}").strip()
                lib.append((mid, display, f"{street}{name}".lower()))
            self._log_script(f"[地图] 名称库加载：{path} → {len(lib)} 条")
            break
        self._map_lib = lib
        return lib

    def _on_map_search_changed(self, text) -> None:
        """按搜索词模糊匹配并填充下拉框；无匹配时下拉框为空。"""
        combo = getattr(self, "map_pick_combo", None)
        if combo is None:
            return
        q = str(text or "").strip().lower()
        lib = self._load_map_lib()
        hits = [x for x in lib if q in x[2]][:50] if q else []
        # 插桩：搜索无命中时记录，定位「搜不到/下拉空」
        if q and not hits:
            self._log_verbose(
                f"[地图·插桩] 搜索「{text}」无命中（词库 {len(lib)} 条，"
                f"匹配键=街道+地图名小写子串）")
        combo.blockSignals(True)
        combo.clear()
        for mid, display, _ in hits:
            combo.addItem(display, mid)
        # 重填后显式清空选中：blockSignals 下 addItem 会把 currentIndex
        # 静默置 0，用户点击第一项时 0→0 无变化，activated/信号均不触发
        # （BUG-4 根因）。置 -1 保证任意点击都是有效变化。
        combo.setCurrentIndex(-1)
        combo.blockSignals(False)

    def _on_map_picked(self, *_args) -> None:
        """下拉选中 → 写入 key_config.fullmap_map_id 并保存。"""
        combo = getattr(self, "map_pick_combo", None)
        if combo is None:
            return
        # 插桩：无论选中项是否有效都记录一次，用于定位「选了图但没生效」
        try:
            self._log_verbose(
                f"[地图·插桩] 信号触发 index={combo.currentIndex()} "
                f"data={combo.currentData()!r} text={combo.currentText()!r}")
        except Exception:
            pass
        mid = str(combo.currentData() or "").strip()
        self.key_config["fullmap_map_id"] = mid
        self._map_meta_cache = None          # 换图后重新加载 meta
        # 换图：画布按新地图重建，避免旧图坐标系残留
        self._ref_hold = None            # 参考图/相对偏移都换坐标系了
        self._ref_pending = None
        self._ref_log_key = None
        self._canvas_ref_key = None
        self._canvas_topo_key = None
        self._reset_canvas_panel()
        # 巡路平台列表跟随地图重建（各图分别记忆勾选）
        self._refresh_platform_filter()
        if mid:
            self._log_script(f"[地图] 选定 map_id={mid}（{combo.currentText()}）")
        else:
            self._log_script("[地图] 选定内容为空，未变更 map_id")
        self._save_key_config_now()

    def _realme_anchor_xyxy(self, max_age: float = 1.0):
        """取与当前预览帧同坐标系的主角色框 (x1, y1, x2, y2)。

        坐标是 self.frame 的图像像素（与预览/识别同一坐标系）：
        1) 优先脚本回显的最终主角色框 realme_final_selection.json（文件自带 0.8s 新鲜度校验）；
        2) 其次主程序最近一次 realme 检测 self._realme_last（须在 max_age 秒内）。
        过期或缺失返回 None。
        """
        try:
            det = self._final_realme_display_det()
        except Exception:
            det = None
        if det is not None:
            try:
                x1, y1, x2, y2 = (float(v) for v in det["xyxy"])
                if x2 - x1 >= 2.0 and y2 - y1 >= 2.0:
                    return (x1, y1, x2, y2)
            except (KeyError, TypeError, ValueError):
                pass
        last = self._realme_last
        if last:
            try:
                age = time.monotonic() - float(last.get("t") or 0.0)
                det = last.get("det") or {}
                x1, y1, x2, y2 = (float(v) for v in det["xyxy"])
            except (KeyError, TypeError, ValueError):
                return None
            if age <= max_age and x2 - x1 >= 2.0 and y2 - y1 >= 2.0:
                return (x1, y1, x2, y2)
        return None

    def _fresh_realme_anchor(self, max_age: float = 1.0,
                             wait_s: float = 1.2):
        """取新鲜主角色框；过期时先自动补一次识别并短暂等待，仍无则返回 None。"""
        box = self._realme_anchor_xyxy(max_age)
        if box is not None:
            return box
        if (self.frame is None or self.region is None
                or not self.model_path or self._busy):
            return None
        prev_t = float((self._realme_last or {}).get("t") or 0.0)
        self._request_detect(manual=False)
        if not self._busy:
            return None
        deadline = time.monotonic() + max(0.1, float(wait_s))
        while time.monotonic() < deadline:
            QApplication.processEvents(QEventLoop.ExcludeUserInputEvents)
            last = self._realme_last
            if float((last or {}).get("t") or 0.0) > prev_t:
                box = self._realme_anchor_xyxy(max_age)
                if box is not None:
                    return box
            if not self._busy:
                break  # 本轮识别完成但仍无可用框
            time.sleep(0.01)
        return self._realme_anchor_xyxy(max_age)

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

    def _refresh_patrol_overlay(self, final_realme=None, *, _final_given: bool = False, repaint: bool = True) -> None:
        """以 realme 当前位置为中心画蓝色长方形（长宽=寻怪范围）。

        与攻击范围完全分开，走独立的 set_patrol_rects；
        全图巡路（patrol）模式不使用寻怪范围框，直接隐藏避免遮挡画面。
        坐标与外层预览里的 realme 框同一层（1:1 屏幕像素）。
        """
        try:
            if (hasattr(self, "mode_combo")
                    and str(self.mode_combo.currentData() or "") == "patrol"):
                self.display.set_patrol_rects([], repaint=repaint)
                return
        except Exception:
            pass
        if not hasattr(self, "patrol_range_w_spin") \
                or not hasattr(self, "patrol_range_h_spin"):
            self.display.set_patrol_rects([], repaint=repaint)
            return
        width = float(self.patrol_range_w_spin.value())
        height = float(self.patrol_range_h_spin.value())
        if width <= 0 or height <= 0:
            self.display.set_patrol_rects([], repaint=repaint)
            return
        rects = []

        def _append(cx: float, cy: float) -> None:
            rects.append((cx - width / 2.0, cy - height / 2.0, width, height))

        # 首选脚本回显的最终主角色框中心（与预览主角色框/攻击范围同源）
        final = final_realme if _final_given else self._final_realme_display_det()
        if final is not None:
            fx1, fy1, fx2, fy2 = (float(v) for v in final["xyxy"])
            _append((fx1 + fx2) / 2.0, (fy1 + fy2) / 2.0)
            self.display.set_patrol_rects(rects, repaint=repaint)
            return

        name = str(self.realme_class or "realme").lower().rstrip("*")
        for det in getattr(self, "_last_payload", ()):
            if not str(det.get("name", "")).lower().startswith(name):
                continue
            x1, y1, x2, y2 = (float(v) for v in det.get("xyxy", (0, 0, 0, 0)))
            _append((x1 + x2) / 2.0, (y1 + y2) / 2.0)
        self.display.set_patrol_rects(rects, repaint=repaint)
