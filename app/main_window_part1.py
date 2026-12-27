# -*- coding: utf-8 -*-
"""MainWindow Mixin Part 1 (losslessly split from app/main_window.py)."""

from __future__ import annotations

from .main_window_shared import *  # noqa: F401,F403


class MainWindowPart1Mixin:

    def _log_restored_selection(self) -> None:
        """恢复完成后打一条汇总，说明本次沿用了上次哪些选择。"""
        dbg = lambda msg: self._log_script(f"[DEBUG] {msg}")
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
        # 等主窗口显示后再抓第一帧，避免把自身界面截进去
        QTimer.singleShot(500, self._update_timer)

    # ---------------------- 命名子区域：读取 / 换算 --------------------- #
    def _zone_screen_rects(self) -> dict:
        if not self.region:
            return {}
        ox, oy = self._outer_origin_screen()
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

    def _refresh_sub_label(self) -> None:
        """兼容旧方法名。"""
        self._refresh_zone_label()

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

    def _rest_local_point(self):
        """休息点换算成当前小地图区域的局部像素 (lx, ly)；未设置返回 None。"""
        point = self.rest_point or {}
        zone = self.zones.get("me")
        if not zone:
            return None
        zw, zh = int(zone[2]), int(zone[3])
        nx, ny = point.get("nx"), point.get("ny")
        if nx is not None and ny is not None:
            return float(nx) * zw, float(ny) * zh
        px, py = point.get("x"), point.get("y")
        if px is None or py is None:
            return None
        sw = int(point.get("zone_w") or zw) or zw
        sh = int(point.get("zone_h") or zh) or zh
        return float(px) * zw / sw, float(py) * zh / sh

    def _refresh_rest_label(self) -> None:
        if not hasattr(self, "rest_label"):
            return
        point = self._rest_local_point()
        if point is None:
            self.rest_label.setText("休息点：未设置")
            return
        self.rest_label.setText(
            f"休息点：({point[0]:.0f}, {point[1]:.0f})（小地图像素）")

    def _refresh_rest_marker(self) -> None:
        """刷新休息点文字；放大窗口正在选休息点时同时画十字（radius=0）。"""
        self._refresh_rest_label()
        dialog = self._zoom_dialog
        if (dialog is not None
                and getattr(self, "_zoom_pick_target", "center") == "rest"):
            dialog.canvas.set_marker(self._rest_local_point(), 0.0)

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

    def _set_rest_point_from_local(self, lx: float, ly: float,
                                   zw: int, zh: int) -> None:
        """休息点统一入口：允许在平台容错圈外，只按小地图边界裁剪。"""
        zw, zh = max(1, int(zw)), max(1, int(zh))
        lx = min(max(float(lx), 0.0), max(0.0, zw - 1.0))
        ly = min(max(float(ly), 0.0), max(0.0, zh - 1.0))
        point = {"x": round(lx, 2), "y": round(ly, 2),
                 "nx": round(lx / zw, 5), "ny": round(ly / zh, 5),
                 "zone_w": zw, "zone_h": zh}
        self.rest_point = point
        self.key_config["rest_point"] = point
        self._save_key_config_now()
        self._refresh_rest_marker()
        self._publish_minimap()
        self._log_script(
            f"[休息] 休息点已设为小地图局部 ({lx:.1f},{ly:.1f})"
            "（允许在平台容错圈外）")

    def _on_rest_enabled_toggled(self, checked: bool) -> None:
        self.key_config["rest_enabled"] = bool(checked)
        self._save_key_config_now()
        self._publish_minimap()
        self._log_script(f"[休息] 休息点{'已启用' if checked else '已关闭'}")

    # ======================== 双层挂机：绳子 / 瞬移点 / 安全区 ========================
    def _on_pick_rope_point(self) -> None:
        """用当前黄菱形中心当绳子端点：第一次点=起点，第二次点=终点。

        这样绳子的 X 与脚本判定用的黄菱形 X 完全同源，不存在手点误差；
        两次点的 X 取平均后强制垂直，Y 用两次实际高度。
        """
        zone = self.zones.get("me")
        if zone is None:
            self._log_script("[双层挂机] 先画好小地图区域，再取绳点")
            return
        marks = []
        if hasattr(self, "display"):
            # stale = 丢帧沿用的旧位置，不能拿来画绳子
            marks = [m for m in self.display.minimap_me()
                     if not bool(m.get("stale")) and "x" in m and "y" in m]
        if not marks:
            self._log_script("[双层挂机] 当前没检测到黄菱形，等角色出现在小地图上再点")
            return
        lx, ly = float(zone[0]), float(zone[1])
        p1 = getattr(self, "_rope_pick_p1", None)
        if p1 is not None:
            # 多个黄菱形时，取离起点最近的那个，保证两次点的是同一个目标
            m = min(marks, key=lambda d: (float(d["x"]) - lx - p1[0]) ** 2
                                         + (float(d["y"]) - ly - p1[1]) ** 2)
        else:
            # 起点：取面积最大的（主角色），避免误取杂点
            m = max(marks, key=lambda d: float(d.get("w", 0)) * float(d.get("h", 0)))
        cx = float(m["x"]) - lx
        cy = float(m["y"]) - ly
        if p1 is None:
            self._rope_pick_p1 = (cx, cy)
            self.btn_pick_rope.setText("取绳点：结束")
            self._log_script(
                f"[双层挂机] 绳子起点（黄菱形中心）：({cx:.1f}, {cy:.1f})；"
                f"角色走到绳子另一端后再点一次")
            return
        # 第二次点击
        self._rope_pick_p1 = None
        self.btn_pick_rope.setText("取绳点：开始")
        if abs(cy - p1[1]) < 2.0:
            self._log_script(
                "[双层挂机] 两次高度几乎一样，已取消；请站在绳子两端各点一次")
            return
        x = (p1[0] + cx) / 2.0          # 垂直：X 取两点平均
        ropes = [dict(r) for r in (self.key_config.get("rope_lines") or [])]
        if not ropes and self.key_config.get("rope_line"):
            ropes = [dict(self.key_config.get("rope_line"))]
        ropes.append({
            "p1": [x, p1[1]], "p2": [x, cy],
            "zone_w": int(zone[2]), "zone_h": int(zone[3]),
        })
        self.key_config["rope_lines"] = ropes
        self.key_config["rope_line"] = dict(ropes[0])   # 兼容旧版
        self._save_key_config_now()
        if hasattr(self, "display"):
            self.display.set_rope_lines([
                ((float(r["p1"][0]) + lx, float(r["p1"][1]) + ly),
                 (float(r["p2"][0]) + lx, float(r["p2"][1]) + ly))
                for r in ropes])
        self._publish_minimap()
        self._refresh_dual_info_label()
        self._log_script(
            f"[双层挂机] 取绳点完成：X={x:.1f} "
            f"Y={min(p1[1], cy):.1f}~{max(p1[1], cy):.1f}，共 {len(ropes)} 根")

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

    def _on_straighten_ropes(self) -> None:
        """把已保存的倾斜绳子全部改成垂直线。

        X 取原线段两端的中点（与脚本当前 `(x1+x2)/2` 完全一致），
        所以拉直只改显示形态，不改变脚本使用的绳子 X。
        """
        ropes = [dict(r) for r in (self.key_config.get("rope_lines") or [])]
        if not ropes and self.key_config.get("rope_line"):
            ropes = [dict(self.key_config.get("rope_line"))]
        if not ropes:
            self._log_script("[双层挂机] 还没有绳子可拉直")
            return
        zone = self.zones.get("me")
        zw = int(zone[2]) if zone else 0
        zh = int(zone[3]) if zone else 0
        out = []
        for r in ropes:
            p1, p2 = r.get("p1"), r.get("p2")
            if not p1 or not p2:
                continue
            try:
                x = (float(p1[0]) + float(p2[0])) / 2.0
                out.append({
                    "p1": [x, float(p1[1])],
                    "p2": [x, float(p2[1])],
                    "zone_w": int(r.get("zone_w") or zw),
                    "zone_h": int(r.get("zone_h") or zh),
                })
            except (TypeError, ValueError, IndexError):
                continue
        if not out:
            self._log_script("[双层挂机] 绳子数据无效，无法拉直")
            return
        self.key_config["rope_lines"] = out
        self.key_config["rope_line"] = dict(out[0])   # 兼容旧版
        self._save_key_config_now()
        if hasattr(self, "display") and zone:
            lx, ly = float(zone[0]), float(zone[1])
            self.display.set_rope_lines([
                ((r["p1"][0] + lx, r["p1"][1] + ly),
                 (r["p2"][0] + lx, r["p2"][1] + ly))
                for r in out])
        self._publish_minimap()
        self._refresh_dual_info_label()
        self._log_script(f"[双层挂机] 绳子已拉直（垂直）：共 {len(out)} 根")

    def _on_clear_teleports(self) -> None:
        if hasattr(self, "display"):
            self.display.set_teleport_points([])
        self.key_config["teleport_points"] = []
        self._save_key_config_now()
        self._publish_minimap()
        self._refresh_dual_info_label()
        self._log_script("[双层挂机] 所有瞬移点已清除")

    def _on_clear_drop_points(self) -> None:
        if hasattr(self, "display"):
            self.display.set_drop_points([])
        self.key_config["drop_points"] = []
        self._save_key_config_now()
        self._publish_minimap()
        self._refresh_dual_info_label()
        self._log_script("[双层挂机] 所有下跳点已清除")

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

    def _open_zoom_picker(self, target: str = "center") -> None:
        target = str(target or "center")
        if target not in ("center", "rest", "rope", "safe", "tp", "drop"):
            target = "center"
        self._zoom_pick_target = target
        zone = self.zones.get("me")
        if not zone:
            hint = ("先画好小地图区域，再用放大选点" if target in ("center", "rest")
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
        if target == "rest":
            self._zoom_dialog.hint.setText(
                "在小地图上点一下设定休息点（不含容错圈）")
        elif target == "rope":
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
        if getattr(self, "_zoom_pick_target", "center") == "rest":
            self._set_rest_point_from_local(lx, ly,
                                            int(zone[2]), int(zone[3]))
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
        if getattr(self, "_zoom_pick_target", "center") == "rest":
            point = self._rest_local_point()
            radius = 0.0
        else:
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

    def _on_combat_fence_changed(self, rect) -> None:
        if self.display.draw_target() != "combat_fence":
            return
        if rect is None:
            self.key_config["combat_fence"] = None
            self._combat_fence_world_anchor = None
            self._combat_fence_anchor_signature = None
            self.display.set_combat_fence(None)
            self._save_key_config_now()
            self.statusBar().showMessage("战斗电子围栏已清除；巡路与绳梯不受影响")
            return
        zone = self._active_minimap_image_rect()
        if zone is None:
            self.statusBar().showMessage("请先设置小地图区域，或等待全图自动框识别完成")
            return
        lx, ly, zw, zh = zone
        x = min(max(float(rect.x()) - lx, 0.0), max(0.0, zw - 2.0))
        y = min(max(float(rect.y()) - ly, 0.0), max(0.0, zh - 2.0))
        w = min(max(2.0, float(rect.width())), zw - x)
        h = min(max(2.0, float(rect.height())), zh - y)
        self.key_config["combat_fence"] = {
            "x": x, "y": y, "w": w, "h": h,
            "zone_w": int(zw), "zone_h": int(zh),
            "map_id": str(self.key_config.get("fullmap_map_id") or ""),
        }
        self._combat_fence_world_anchor = None
        self._combat_fence_anchor_signature = None
        self._save_key_config_now()
        # 第一次保存会触发世界锚点计算；若元数据可用，再把锚点本身立即落盘，
        # 避免重启后只剩局部矩形、丢失原世界位置。
        try:
            saved = self._collect_key_config()
            if (saved.get("combat_fence") or {}).get("world_x") is not None:
                save_key_config(saved)
                self.key_config = saved
        except OSError as exc:
            self._log_script(f"[P8·围栏] 世界锚点保存失败：{exc}")
        self._sync_combat_fence_overlay(zone)
        self._log_script(
            f"[P8·围栏] 小地图局部=({x:.1f},{y:.1f},{w:.1f},{h:.1f})；"
            "只约束战斗，栏外绳梯与拓扑巡路保持可用")

    @staticmethod
    def _panel_to_canvas_scale(meta) -> float:
        """面板像素 → 画布像素比例（canvas px / panel px）。

        1 面板px = 2^mag 世界px（实测口径），canvas px = world / (width/cw)，
        所以 k = 2^mag / (world_per_canvas_px)。长条/高图的小地图只显示局部窗口，
        不能用 cw/vw——那等于假设整幅画布都塞进面板，永远判不出卷轴。
        """
        try:
            cw, ch = meta.canvas_size
            cw = max(1.0, float(cw))
            ch = max(1.0, float(ch))
            mag = float(getattr(meta, "magnification", 0.0) or 0.0)
            if mag <= 0.0:
                return 0.0
            wpc = 0.5 * (float(meta.width) / cw + float(meta.height) / ch)
            if wpc <= 1e-6:
                return 0.0
            return float((2.0 ** mag) / wpc)
        except (AttributeError, TypeError, ValueError, ZeroDivisionError):
            return 0.0

    def _combat_fence_world_rect(self, world_meta, auto, scroll_off):
        raw = self.key_config.get("combat_fence")
        if not isinstance(raw, dict) or not auto or world_meta is None:
            return None
        current_mid = str(self.key_config.get("fullmap_map_id") or "")
        raw_mid = str(raw.get("map_id") or "")
        if raw_mid and current_mid and raw_mid != current_mid:
            self._combat_fence_world_anchor = None
            return None
        try:
            signature = (float(raw["x"]), float(raw["y"]),
                         float(raw["w"]), float(raw["h"]),
                         int(raw.get("zone_w") or 0), int(raw.get("zone_h") or 0),
                         current_mid)
        except (KeyError, TypeError, ValueError):
            return None
        if getattr(self, "_combat_fence_anchor_signature", None) != signature:
            self._combat_fence_world_anchor = None
            self._combat_fence_anchor_signature = signature
        try:
            import sys as _sys
            _ex_dir = resource("examples")
            if _ex_dir and _ex_dir not in _sys.path:
                _sys.path.insert(0, _ex_dir)
            import fullmap_scroll as _fs
            meta = _fs.MinimapMeta.from_dict(world_meta)
            if meta is None:
                return None
            vw, vh = max(1, int(auto[2])), max(1, int(auto[3]))
            cw, ch = meta.canvas_size
            off_x = float(scroll_off[0]) if scroll_off else 0.0
            off_y = float(scroll_off[1]) if scroll_off else 0.0
            anchor = getattr(self, "_combat_fence_world_anchor", None)
            if anchor is None:
                try:
                    if all(raw.get(k) is not None for k in
                           ("world_x", "world_y", "world_w", "world_h")):
                        saved_mid = str(raw.get("world_map_id") or current_mid)
                        if not current_mid or saved_mid == current_mid:
                            anchor = {"x": float(raw["world_x"]),
                                      "y": float(raw["world_y"]),
                                      "w": float(raw["world_w"]),
                                      "h": float(raw["world_h"]),
                                      "map_id": current_mid}
                except (TypeError, ValueError):
                    anchor = None
            if anchor is None:
                old_w = int(raw.get("zone_w") or 0)
                old_h = int(raw.get("zone_h") or 0)
                sx = float(vw) / old_w if old_w > 0 else 1.0
                sy = float(vh) / old_h if old_h > 0 else 1.0
                # 首次画框：局部 → 视口缩放/卷轴 → 世界；之后锚点固定，不随卷轴漂移。
                # 面板px → 画布px 用统一的 k（长图只显示局部窗口，不能用 cw/vw）。
                k = self._panel_to_canvas_scale(meta)
                if k <= 0.0:
                    k = 0.5 * (float(cw) / vw + float(ch) / vh)
                points = []
                for px, py in ((float(raw["x"]), float(raw["y"])),
                               (float(raw["x"]) + float(raw["w"]),
                                float(raw["y"]) + float(raw["h"]))):
                    got = _fs.local_to_world(
                        meta, px * sx * k, py * sy * k,
                        (vw * k, vh * k),
                        stitched_off=(off_x * k, off_y * k))
                    if not got.get("ok"):
                        return None
                    points.append((float(got["world_x"]), float(got["world_y"])))
                x1, x2 = sorted((points[0][0], points[1][0]))
                y1, y2 = sorted((points[0][1], points[1][1]))
                if x2 - x1 < 1e-6 or y2 - y1 < 1e-6:
                    return None
                anchor = {"x": x1, "y": y1, "w": x2 - x1, "h": y2 - y1,
                          "map_id": current_mid}
                # 世界锚点随配置对象透传；下次任意配置保存/退出保存时可持久化。
                raw.update(world_x=x1, world_y=y1, world_w=x2 - x1,
                           world_h=y2 - y1, world_map_id=current_mid)
            self._combat_fence_world_anchor = dict(anchor)
            return dict(anchor, scroll_off=[off_x, off_y],
                        viewport=[vw, vh], canvas=[cw, ch])
        except (ImportError, KeyError, TypeError, ValueError, IndexError):
            return None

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
            "rest_enabled": (bool(self.rest_enabled_check.isChecked())
                             if hasattr(self, "rest_enabled_check")
                             else bool(self.key_config.get("rest_enabled", False))),
            "rest_point": dict(self.rest_point or {}),
            "rest_grind_s": (int(self.rest_grind_spin.value())
                             if hasattr(self, "rest_grind_spin")
                             else int(self.key_config.get("rest_grind_s", 300))),
            "rest_rest_s": (int(self.rest_rest_spin.value())
                            if hasattr(self, "rest_rest_spin")
                            else int(self.key_config.get("rest_rest_s", 60))),
            "rest_radius_px": (
                float(self.rest_radius_spin.value())
                if hasattr(self, "rest_radius_spin")
                else float(self.key_config.get("rest_radius_px", 6.0))),
            "rest_jump_start_px": (
                float(self.rest_jump_spin.value())
                if hasattr(self, "rest_jump_spin")
                else float(self.key_config.get("rest_jump_start_px", 40.0))),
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
        ox, oy = self._outer_origin_screen()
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
                    res = minimap_autoframe.find_inner_box(
                        frame, self._autoframe_roi())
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
            try:
                result = self._minimap_tracker.detect(frame, detect_zone,
                                                      center_hint=center_hint)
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
            # 换图：平台归属迟滞与卷轴偏移缓存作废（旧图 pid / scroll_off 不可沿用）
            self._platform_id_cand = None
            self._platform_id_run = 0
            self._last_platform_id = None
            self._last_scroll_off = None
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
                    res = minimap_autoframe.find_inner_box(
                        frame, self._autoframe_roi())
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
                stitch_off, scroll_conf = self._update_scroll_stitch(frame, auto)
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
                ref_loc = self._locate_reference(frame, auto, now, pred=_pred)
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
                                # 有整幅 canvas 图时才做模板匹配层（frame 是 RGB，转 BGR）
                                crop_bgr = None
                                try:
                                    if meta.has_canvas() and frame is not None:
                                        _crop = frame[int(auto[1]):int(auto[1]) + vh,
                                                      int(auto[0]):int(auto[0]) + vw]
                                        if getattr(_crop, "size", 0):
                                            crop_bgr = cv2.cvtColor(
                                                _crop, cv2.COLOR_RGB2BGR)
                                except Exception:
                                    crop_bgr = None
                                res = _fs.local_to_world(
                                    meta, cx * k, cy * k,
                                    (vw * k, vh * k),
                                    crop=crop_bgr,
                                    stitched_off=(off_cx, off_cy))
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
        # 定位完整 maps JSON
        target = None
        path = str(cfg.get("fullmap_map_json") or "").strip()
        if path and os.path.isfile(path):
            target = path
        else:
            for p in (resource("..", "maps", f"{mid}.json"),
                      resource("maps", f"{mid}.json"),
                      r"E:\w11\XUEXI\mxdjson\data\maps" + os.sep + f"{mid}.json"):
                if p and os.path.isfile(p):
                    target = p
                    break
        graph = None
        if not target:
            self._log_script(f"[全图·拓扑] 未找到 map={mid} 的 maps JSON")
        else:
            try:
                import sys as _sys
                _ex_dir = resource("examples")
                if _ex_dir and _ex_dir not in _sys.path:
                    _sys.path.insert(0, _ex_dir)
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
                self._log_script(
                    f"[全图·拓扑] map={mid} 平台={st['platforms']} "
                    f"边={st['edges']} {st['by_action']}")
            except Exception as exc:
                self._log_script(f"[全图·拓扑] 构建失败：{exc}")
                graph = None
        if graph is None:
            self._platform_graph_fail_at = time.monotonic()
        self._platform_graph_cache = (mid, graph)
        return graph

    def _load_map_meta(self, canvas, cx, cy, scroll_off) -> dict | None:
        """加载当前地图的 miniMap 段（maps 目录格式）。

        优先级（从高到低）：
          1. 内存缓存（同一地图只加载一次；fullmap_map_id 变化时清掉）
          2. CONFIG["fullmap_map_json"] 显式指定的 JSON 文件
          3. CONFIG["fullmap_map_id"] 在 maps 目录查找 <id>.json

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
        # 尝试 1：显式 JSON 路径
        path = str(cfg.get("fullmap_map_json") or "").strip()
        if path and os.path.isfile(path):
            target = path
        elif mid:
            # 尝试 2：按 map_id 在 maps 目录查找（依次候选）
            candidates = [
                resource("..", "maps", f"{mid}.json"),          # outputs/maps/
                resource("maps", f"{mid}.json"),                # outputs/app/maps/
                r"E:\w11\XUEXI\mxdjson\data\maps" + os.sep + f"{mid}.json",
            ]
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
        mm = j.get("minimap") if isinstance(j, dict) else None
        if not isinstance(mm, dict):
            return None
        self._map_meta_cache = mm
        return mm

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

    def _update_scroll_stitch(self, frame, box):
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

    def _build_align_layers(self, meta, cw, ch):
        """平台层（画布坐标）：[(y_canvas, [(x1, x2), ...])]。

        贴边锚点只给出一个候选绝对偏移（0 或 canvas−窗口），必须靠平台数据
        印证——小地图美术里的黄色装饰也会「黄点在动+地图静止」，光看运动
        特征会把锚点定死。
        """
        pg = self._load_platform_graph()
        if pg is None:
            return []
        try:
            mx = float(meta.center_x)
            my = float(meta.center_y)
            sx = float(cw) / float(meta.width)
            sy = float(ch) / float(meta.height)
        except (AttributeError, TypeError, ValueError, ZeroDivisionError):
            return []
        out = []
        for nd in getattr(pg, "nodes", {}).values():
            try:
                if float(nd.length) < 30.0:      # 太窄的碎平台站不住
                    continue
                y = (float(nd.y) + my) * sy
                a = (float(nd.x_min) + mx) * sx
                b = (float(nd.x_max) + mx) * sx
            except (AttributeError, TypeError, ValueError):
                continue
            out.append((y, [(a, b)]))
        return out

    def _locate_reference(self, frame, box, now, pred=None):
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
            if pred is not None:
                # locate 的搜索中心是参考图坐标，预测值要先加回 origin
                got = ref.locate(crop,
                                 pred_x=float(pred[0]) + origin_x,
                                 pred_y=float(pred[1]) + origin_y,
                                 search=16)
                if (got and got["x"] is not None
                        and got["score"] >= 0.70 and got["margin"] >= 0.02):
                    self._ref_pending = None
                    return self._accept_reference(got, origin_x, origin_y, now)
            got = ref.locate(crop)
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
                self._log_script(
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
                    self._log_script(
                        f"[全图·对齐] 贴边锚定 abs="
                        f"{float(res.get('abs') or 0.0):.1f}画布px"
                        f" edge={int(res.get('edge') or 0):+d}"
                        f" rel={float(res.get('offset', [0.0, 0.0])[0]):.1f}面板px"
                        f" 黄点=({float(dot_local[0]):.1f},"
                        f"{float(dot_local[1]):.1f})")
                else:
                    self._log_script(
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
        if not FULLMAP_SCROLL_CAPTURE or frame is None or box is None:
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
                    self._log_script(line)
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
                self._log_script(f"[全图·采集] 画布序列开始落盘：{out_dir}")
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
    def _load_map_lib(self) -> list:
        """加载地图名称库：[(map_id, 显示文本, 搜索键)]；失败返回 []。"""
        if self._map_lib is not None:
            return self._map_lib
        lib = []
        for path in MAP_LIB_JSON_CANDIDATES:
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
            self._log_script(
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
            self._log_script(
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

    # —— 画布视图（全图巡路累积小地图 + 黄点，内嵌在「画布视图」标签页顶部） —— #
    # 全图巡路画布面板、平台/绳多选、闭环校验与拉黑方法已拆至 app/main_window_patrol.py (FullmapPatrolMixin)

    def _reconnect_password_token(self) -> str:
        old = str(self.key_config.get("reconnect_password_dpapi") or "")
        edit = getattr(self, "reconnect_password_edit", None)
        raw = edit.text() if edit is not None else ""
        if not raw:
            return old
        try:
            return protect_password(raw)
        except OSError as exc:
            self._log_script(f"[重连] DPAPI 加密失败，保留旧密文：{exc}")
            return old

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
            "reconnect_enabled": (bool(self.reconnect_check.isChecked())
                                  if hasattr(self, "reconnect_check")
                                  else bool(self.key_config.get("reconnect_enabled", False))),
            "reconnect_login_mode": (str(self.reconnect_mode_combo.currentData() or "auto")
                                     if hasattr(self, "reconnect_mode_combo")
                                     else str(self.key_config.get("reconnect_login_mode", "auto"))),
            "reconnect_account": (self.reconnect_account_edit.text().strip()
                                  if hasattr(self, "reconnect_account_edit")
                                  else str(self.key_config.get("reconnect_account", ""))),
            "reconnect_password_dpapi": self._reconnect_password_token(),
            "reconnect_template_dir": str(
                self.key_config.get("reconnect_template_dir") or ""),
            "reconnect_match_threshold": float(
                self.key_config.get("reconnect_match_threshold", 0.78)),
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
            "rest_enabled": (bool(self.rest_enabled_check.isChecked())
                             if hasattr(self, "rest_enabled_check")
                             else bool(self.key_config.get("rest_enabled", False))),
            "rest_point": dict(self.rest_point or {}),
            "rest_grind_s": (int(self.rest_grind_spin.value())
                             if hasattr(self, "rest_grind_spin")
                             else int(self.key_config.get("rest_grind_s", 300))),
            "rest_rest_s": (int(self.rest_rest_spin.value())
                            if hasattr(self, "rest_rest_spin")
                            else int(self.key_config.get("rest_rest_s", 60))),
            "rest_radius_px": (
                float(self.rest_radius_spin.value())
                if hasattr(self, "rest_radius_spin")
                else float(self.key_config.get("rest_radius_px", 6.0))),
            "rest_jump_start_px": (
                float(self.rest_jump_spin.value())
                if hasattr(self, "rest_jump_spin")
                else float(self.key_config.get("rest_jump_start_px", 40.0))),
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
            "fullmap_platform_whitelist": self._platform_whitelist_map(),
            "fullmap_ladder_whitelist": self._ladder_whitelist_map(),
            "fullmap_platform_blacklist": self._blacklist_map(),
            "vital_mode": str(self.key_config.get("vital_mode") or "color"),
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
            "hud_mask_enabled": bool(self.key_config.get("hud_mask_enabled", True)),
            "hud_mask_bottom_px": int(self.key_config.get("hud_mask_bottom_px", 0) or 0),
            "teleport_points": list(self.key_config.get("teleport_points") or []),
            "drop_points": list(self.key_config.get("drop_points") or []),
            "safe_zones": list(self.key_config.get("safe_zones") or []),
            "combat_fence": dict(self.key_config.get("combat_fence") or {}) or None,
            # 拟人化参数：界面暂无控件，按字段透传已加载/外部编辑的值，
            # 避免界面上改个按键就把这些参数重置成默认值。
            **{name: self.key_config.get(name, DEFAULT_KEY_CONFIG[name])
               for name in HUMAN_CFG_FIELDS},
            # 全图巡路驻留点拟人化（A+B）：同样透传，避免界面保存把外部改值重置
            **{name: self.key_config.get(name, DEFAULT_KEY_CONFIG[name])
               for name in FULLMAP_DWELL_CFG_FIELDS},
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

    def _vital_zone_ratios(self) -> dict:
        """血条/蓝条区域相对当前画面尺寸的比例；未设置返回 None。"""
        ow, oh = self._zone_basis_wh()
        out = {"hp_bar": None, "mp_bar": None}
        if ow <= 0 or oh <= 0:
            return out
        for name in ("hp_bar", "mp_bar"):
            rect = self.zones.get(name)
            if not rect:
                continue
            out[name] = [round(rect[0] / ow, 6), round(rect[1] / oh, 6),
                         round(rect[2] / ow, 6), round(rect[3] / oh, 6)]
        return out

    def _apply_vital_zones_from_import(self, zone_in: dict) -> None:
        """导入时按比例还原血条/蓝条区域（没有识别区时跳过并提示）。"""
        if not zone_in:
            return
        ow, oh = self._zone_basis_wh()
        for name in ("hp_bar", "mp_bar"):
            if name not in zone_in:
                continue
            title = "血条" if name == "hp_bar" else "蓝条区域"
            ratio = zone_in.get(name)
            if ratio is None:
                if self.zones.get(name) is not None:
                    self._clear_zone(name)
                continue
            if not isinstance(ratio, (list, tuple)) or len(ratio) < 4:
                continue
            if self.region is None or ow <= 0 or oh <= 0:
                self._log_script(
                    f"[按键] 导入的{title}区域比例无法套用：当前没有识别区域")
                continue
            try:
                rx, ry, rw, rh = (float(v) for v in ratio[:4])
            except (TypeError, ValueError):
                continue
            x = int(round(max(0.0, min(1.0, rx)) * ow))
            y = int(round(max(0.0, min(1.0, ry)) * oh))
            w = max(2, int(round(max(0.0, min(1.0, rw)) * ow)))
            h = max(2, int(round(max(0.0, min(1.0, rh)) * oh)))
            self._apply_zone(name, (x, y, w, h))
            self._log_script(
                f"[按键] 已按比例还原{title}区域：画面内 x={x}, y={y}, {w}×{h}")

    def _apply_key_attack_config_to_ui(self, data: dict) -> None:
        """把导入的配置回填到界面控件（屏蔽信号，避免逐项触发保存）。"""
        widgets = [self.attack_key_edit, self.realme_name_edit,
                   self.realme_hat_check, self.hat_color_combo,
                   self.realme_star_check,
                   self.group_attack_check, self.group_attack_key_edit,
                   self.group_range_spin, self.group_enemy_check,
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
                   self.rest_enabled_check, self.rest_grind_spin,
                   self.rest_rest_spin, self.rest_radius_spin,
                   self.rest_jump_spin]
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
            self.potion_enabled_check.setChecked(
                bool(data.get("potion_enabled", False)))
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
            self.rest_point = dict(data.get("rest_point") or {})
            self.rest_enabled_check.setChecked(
                bool(data.get("rest_enabled", False)))
            self.group_enemy_check.setChecked(
                bool(data.get("group_enemy_enabled", False)))
            self.rest_grind_spin.setValue(int(data.get("rest_grind_s", 300)))
            self.rest_rest_spin.setValue(int(data.get("rest_rest_s", 60)))
            self.rest_radius_spin.setValue(float(data.get("rest_radius_px", 6.0)))
            self.rest_jump_spin.setValue(
                float(data.get("rest_jump_start_px", 40.0)))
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
        self._refresh_rest_marker()
        self._refresh_dual_info_label()
        self._sync_potion_enabled_state(log=False)

    @staticmethod
    def _backend_label(value: str) -> str:
        v = str(value).strip().lower()
        if v == "serial":
            return "物理输出（串口 ESP32-S3）"
        if v == "background":
            return "窗口后台 PostMessage"
        if v == "moonlight":
            return "Moonlight 后台注入（SDL_PushEvent）"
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
            try:
                reader = LkvmShmReader("LocalKVM_Frame_v1")
                reader.probe()
                got = reader.read_bgr(wait_new=False, timeout=0.8)
                reader.close()
            except Exception:
                got = None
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
