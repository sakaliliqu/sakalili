# -*- coding: utf-8 -*-
"""腳本執行、按鍵技能配置、血藍/OCR、測謊/重連與通知 Mixin。"""

from __future__ import annotations

from .main_window_shared import *  # noqa: F401,F403


class MainWindowScriptMixin:

    def _compute_ratio(self, rect: tuple[int, int, int, int]):
        ow, oh = self._zone_basis_wh()
        if ow <= 0 or oh <= 0:
            return None
        x, y, w, h = rect
        return (x / ow, y / oh, w / ow, h / oh)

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

    def _on_clear_drop_points(self) -> None:
        if hasattr(self, "display"):
            self.display.set_drop_points([])
        self.key_config["drop_points"] = []
        self._save_key_config_now()
        self._publish_minimap()
        self._refresh_dual_info_label()
        self._log_script("[双层挂机] 所有下跳点已清除")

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

    # —— 画布视图（全图巡路累积小地图 + 黄点，内嵌在「画布视图」标签页顶部） —— #
    # 全图巡路画布面板、平台/绳多选、闭环校验与拉黑方法已拆至 app/main_window_patrol.py (FullmapPatrolMixin)

    def _bump_vital_min_seq(self) -> None:
        self._vital_min_seq = int(getattr(self, "_vital_seq", 0)) + 1

    def _on_vital_mode_changed(self, _index: int = -1) -> None:
        self._save_key_config_now()
        self._bump_vital_min_seq()
        self._vital_result = {"hp": None, "mp": None, "ts": 0.0}
        self._vital_ocr_at = 0.0
        self._refresh_vital_label()
        mode = str(self.key_config.get("vital_mode") or "color")
        self._log_script(f"[吃药] 血蓝条识别模式切换为：{mode}（立即生效）")

    def _save_wechat_webhook(self) -> None:
        url = (self.wechat_webhook_edit.text().strip()
               if hasattr(self, "wechat_webhook_edit") else "")
        path = os.path.join(app_dir(), WEBHOOK_NAME)
        try:
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write((url + "\n") if url else "")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
            self._log_script(
                f"[通知] 企业微信 Webhook 已保存到 {path}"
                if url else f"[通知] 企业微信 Webhook 已清空（{path}）")
        except OSError as exc:
            self._log_script(f"[通知] 保存企业微信 Webhook 失败：{exc}")
            QMessageBox.warning(self, "保存失败", str(exc))

    def _test_wechat_webhook(self) -> None:
        self._save_wechat_webhook()
        url = (self.wechat_webhook_edit.text().strip()
               if hasattr(self, "wechat_webhook_edit") else "")
        if not url:
            QMessageBox.information(self, "测试通知", "请先填写企业微信 Webhook 链接。")
            return
        self._notify_ugp1_async("【测试】sakalili 企业微信通知通道正常", "[通知测试]")

    def _browse_jc_rec_dir(self) -> None:
        cur = (self.jc_rec_dir_edit.text().strip()
               if hasattr(self, "jc_rec_dir_edit") else "") or app_dir()
        picked = QFileDialog.getExistingDirectory(self, "选择测谎录像保存目录", cur)
        if picked and hasattr(self, "jc_rec_dir_edit"):
            self.jc_rec_dir_edit.setText(picked)
            self._save_key_config_now()

    def _browse_fullmap_data_dir(self) -> None:
        cur = (self.fullmap_data_dir_edit.text().strip()
               if hasattr(self, "fullmap_data_dir_edit") else "") or app_dir()
        picked = QFileDialog.getExistingDirectory(self, "选择地图数据目录（data 或 maps）", cur)
        if picked and hasattr(self, "fullmap_data_dir_edit"):
            self.fullmap_data_dir_edit.setText(picked)
            self._on_fullmap_data_dir_changed()

    def _on_fullmap_data_dir_changed(self) -> None:
        self._map_lib = None
        self._map_meta_cache = None
        self._platform_graph_cache = None
        self._save_key_config_now()
        if hasattr(self, "map_search_edit") and self.map_search_edit.text().strip():
            self._on_map_search_changed(self.map_search_edit.text())
        if hasattr(self, "_refresh_platform_filter"):
            self._refresh_platform_filter()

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

    def _sync_potion_enabled_state(self, log: bool = False) -> None:
        """总开关切换/导入后：清空旧 OCR 值并重写状态文件，立即刷新界面。"""
        enabled = self._potion_enabled()
        self._bump_vital_min_seq()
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
        need_bgr = (mode == "ocr")
        worker.submit({
            "seq": self._vital_seq,
            "mode": mode,
            "color_order": "BGR" if need_bgr else "RGB",
            "hp_crop": self._vital_zone_crop(frame, "hp_bar", bgr=need_bgr),
            "mp_crop": self._vital_zone_crop(frame, "mp_bar", bgr=need_bgr),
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

    # ---------------------- 测谎弹窗检测（本地 OpenCV） --------------------- #
    def _setup_lie_thread(self) -> None:
        self.lie_thread = QThread(self)
        self.lie_worker = LieDetectWorker()
        self.lie_worker.moveToThread(self.lie_thread)
        self.lie_thread.started.connect(self.lie_worker.run)
        self.lie_worker.updated.connect(self._on_lie_detected)
        self.lie_worker.warning.connect(self._log_script)
        self.lie_thread.start()
        self._refresh_lie_status_idle()

    def _lie_detect_enabled(self) -> bool:
        chk = getattr(self, "lie_detect_enabled_check", None)
        if chk is not None:
            return bool(chk.isChecked())
        return bool(self.key_config.get("lie_detect_enabled", True))

    def _lie_detect_interval_s(self) -> float:
        combo = getattr(self, "lie_detect_freq_combo", None)
        if combo is not None:
            ms = int(combo.currentData() or 500)
        else:
            ms = int(self.key_config.get("lie_detect_interval_ms", 500) or 500)
        return max(0.1, min(5.0, ms / 1000.0))

    def _lie_detect_frame_crop(self, frame):
        if frame is None or getattr(frame, "size", 0) == 0:
            return None
        if self.capture_source in ("camera", "lkvm") and self.region:
            fh, fw = int(frame.shape[0]), int(frame.shape[1])
            rx, ry, rw, rh = (int(v) for v in self.region[:4])
            rx = max(0, min(rx, max(0, fw - 1)))
            ry = max(0, min(ry, max(0, fh - 1)))
            rw = max(1, min(rw, fw - rx))
            rh = max(1, min(rh, fh - ry))
            if (rx, ry, rw, rh) != (0, 0, fw, fh) and rw >= 64 and rh >= 64:
                return frame[ry:ry + rh, rx:rx + rw]
        return frame

    def _maybe_lie_detect(self, frame, *, manual: bool = False) -> None:
        worker = getattr(self, "lie_worker", None)
        if worker is None or frame is None:
            return
        if not manual and not self._lie_detect_enabled():
            return
        now = time.monotonic()
        if not manual:
            if now - float(getattr(self, "_lie_last_submit_at", 0.0)) < self._lie_detect_interval_s():
                return
        self._lie_last_submit_at = now
        crop = self._lie_detect_frame_crop(frame)
        if crop is None:
            return
        loose = bool(
            self.lie_detect_loose_check.isChecked()
            if hasattr(self, "lie_detect_loose_check")
            else self.key_config.get("lie_detect_loose", False))
        worker.submit(crop, loose_popup=loose, manual=manual, color_order="RGB")

    def _on_lie_test_now(self) -> None:
        if self.frame is None:
            self._log_script("[测谎检测] 当前没有可用画面，请先启动预览或选择抓取源")
            if hasattr(self, "lie_detect_status_label"):
                self.lie_detect_status_label.setText("状态：无可用画面")
            return
        self._maybe_lie_detect(self.frame, manual=True)

    def _refresh_lie_status_idle(self) -> None:
        lbl = getattr(self, "lie_detect_status_label", None)
        if lbl is None:
            return
        if not self._lie_detect_enabled():
            lbl.setText("状态：未启用（勾选上方开关开启后台低频检测）")
        else:
            lbl.setText("状态：监控中（等待画面…）")

    def _on_lie_settings_changed(self, *_args) -> None:
        self._save_key_config_now()
        worker = getattr(self, "lie_worker", None)
        if worker is not None:
            worker.reset_streak()
        self._lie_active = False
        self._refresh_lie_status_idle()

    def _play_lie_beep(self) -> None:
        def _run() -> None:
            try:
                import winsound
                for _ in range(2):
                    winsound.Beep(1180, 220)
                    time.sleep(0.08)
                return
            except Exception:
                pass
            try:
                QApplication.beep()
            except Exception:
                pass
        threading.Thread(target=_run, daemon=True, name="lie-beep").start()

    def _on_lie_detected(self, res: dict) -> None:
        if getattr(self, "_closing", False) or not isinstance(res, dict):
            return
        self._lie_last_result = res
        cost_ms = float(res.get("cost_ms", 0.0) or 0.0)
        win = getattr(self, "_lie_cost_win", None)
        if win is not None:
            win.append(cost_ms)
            avg_ms = sum(win) / len(win)
        else:
            avg_ms = cost_ms
        sz = res.get("analysis_size") or (0, 0)
        if hasattr(self, "lie_detect_perf_label"):
            hz = 1.0 / max(0.1, self._lie_detect_interval_s())
            self.lie_detect_perf_label.setText(
                f"耗时：本次 {cost_ms:.1f} ms · 近 {len(win) if win else 1} 次均 {avg_ms:.1f} ms"
                f"（分析 {sz[0]}×{sz[1]} @ {hz:.0f} 次/秒）")
        manual = bool(res.get("manual", False))
        detected = bool(res.get("detected", False))
        confirmed = bool(res.get("confirmed", False))
        label = str(res.get("label") or "无")
        now_str = time.strftime("%H:%M:%S")
        if hasattr(self, "lie_detect_status_label"):
            if detected:
                tag = "测试命中" if manual else ("已确认告警" if confirmed else "待确认")
                self.lie_detect_status_label.setText(f"状态：⚠ {label}（{tag} · {now_str}）")
            elif manual:
                self.lie_detect_status_label.setText(f"状态：测试未发现测谎弹窗（{now_str}）")
            elif self._lie_detect_enabled():
                self.lie_detect_status_label.setText(f"状态：监控中 · 正常（{now_str}）")
            else:
                self.lie_detect_status_label.setText("状态：未启用")
        if manual:
            self._log_script(
                f"[测谎检测] 手动检测结果：{label if detected else '未命中'}"
                f"（耗时 {cost_ms:.1f} ms，测试模式不触发停机/推送）")
            return
        if not self._lie_detect_enabled():
            return
        if confirmed:
            was_active = bool(getattr(self, "_lie_active", False))
            self._lie_active = True
            self._handle_lie_confirmed(res, first_edge=not was_active)
        else:
            if getattr(self, "_lie_active", False):
                self._lie_active = False
                self._log_script("[测谎检测] 测谎弹窗已消失，恢复正常监控")

    def _handle_lie_confirmed(self, res: dict, first_edge: bool = True) -> None:
        now = time.monotonic()
        label = str(res.get("label") or "测谎弹窗")
        action = (str(self.lie_detect_action_combo.currentData() or "stop")
                  if hasattr(self, "lie_detect_action_combo")
                  else str(self.key_config.get("lie_detect_action", "stop") or "stop"))
        if first_edge:
            self._log_script(f"[测谎检测] ⚠ 确认命中：{label}（耗时 {res.get('cost_ms', 0):.1f} ms）")
        # 自动停止或暂停挂机脚本（带 3s 冷却防止连续帧重复动作）
        if self.script_runner.running and (now - float(getattr(self, "_lie_last_action_at", 0.0)) >= 3.0):
            if action == "stop":
                self._lie_last_action_at = now
                self._log_script(f"[测谎检测] 命中 {label} → 自动停止挂机脚本")
                self._stop_script()
            elif action == "pause":
                self._lie_last_action_at = now
                ok = self.script_runner.set_paused(True)
                self._log_script(
                    f"[测谎检测] 命中 {label} → 已自动暂停挂机脚本（按 F10 恢复）"
                    if ok else
                    f"[测谎检测] 命中 {label} → 暂停指令发送失败，改用停止脚本")
                if not ok:
                    self._stop_script()
        # 本地提示音（5s 冷却）
        beep_on = bool(
            self.lie_detect_beep_check.isChecked()
            if hasattr(self, "lie_detect_beep_check")
            else self.key_config.get("lie_detect_beep", True))
        if beep_on and (now - float(getattr(self, "_lie_last_beep_at", 0.0)) >= 5.0):
            self._lie_last_beep_at = now
            self._play_lie_beep()
        # 企业微信提醒（30s 冷却，复用异步通道不卡 UI）
        wx_on = bool(
            self.lie_detect_wechat_check.isChecked()
            if hasattr(self, "lie_detect_wechat_check")
            else self.key_config.get("lie_detect_wechat", True))
        if wx_on and (now - float(getattr(self, "_lie_last_wechat_at", 0.0)) >= 30.0):
            self._lie_last_wechat_at = now
            act_txt = {"stop": "已自动停止挂机脚本", "pause": "已自动暂停挂机脚本"}.get(action, "仅告警")
            self._notify_ugp1_async(f"⚠ 检测到{label}（{act_txt}）", "[测谎检测]")

    def _on_vital_ocr_updated(self, result) -> None:
        if getattr(self, "_closing", False) or not isinstance(result, dict):
            return
        if not self._potion_enabled():
            return
        min_seq = int(getattr(self, "_vital_min_seq", 0))
        res_seq = result.get("seq")
        if res_seq is not None:
            try:
                if int(res_seq) < min_seq:
                    return
            except (TypeError, ValueError):
                pass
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
                    self._log_verbose(
                        f"[吃药] {title} OCR：{new_cur}/{new_max} → "
                        f"{new_pct:.0f}%（原文「{new.get('text')}」）")
                else:
                    self._log_verbose(f"[吃药] {title} 色条：{new_pct:.0f}%")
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
        self._bump_vital_min_seq()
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
        self._bump_vital_min_seq()
        self._vital_result = {"hp": None, "mp": None, "ts": 0.0}
        self._publish_vital_state()
        self._refresh_vital_label()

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

    def _bridge_enabled(self) -> bool:
        """脚本桥接总开关：未勾选时不启用、开启脚本也不自动连接。"""
        chk = getattr(self, "ugp1_auto_connect_check", None)
        if chk is not None:
            return bool(chk.isChecked())
        return bool(self.key_config.get("bridge_auto_connect", False))

    def _prepare_link(self, *, main_forward: bool = True) -> bool:
        """「运行」= 只做链路准备：启动桥接监听 + 按归属决定由主程序或脚本执行插件指令。

        不启动挂机脚本、不触发识别；串口只在真正收到 move_px/click 时才懒打开。
        脚本启动时直接传 main_forward=False，杜绝启动瞬间短暂抢占主程序转发窗口。
        """
        self._stop_all_active = False     # 用户重新开始：允许转发回调恢复
        if not self._bridge_enabled():
            self._log_script("[桥接] 未勾选「启用脚本桥接」，不启用桥接监听")
            return False
        # 转发前提：鼠标输出总开关必须开启；未勾选时自动勾上并记录
        if hasattr(self, "ugp1_mouse_output_check") \
                and not self.ugp1_mouse_output_check.isChecked():
            self.ugp1_mouse_output_check.setChecked(True)
            self._log_script("[链路] 已自动勾选「鼠标输出」以执行插件指令")
        self._auto_connect_ugp1(main_forward=main_forward)
        if hasattr(self, "ugp1"):
            self.ugp1.set_mouse_forward(bool(main_forward))
        if main_forward:
            self._log_script(
                "[链路] 已准备：桥接监听中，插件 move_px/click 由主程序执行（脚本未运行）")
        return True

    def _run_link(self) -> None:
        """点「运行」：只准备链路，不启动脚本、不做识别。"""
        if self._prepare_link():
            self.statusBar().showMessage(
                "链路已准备：插件指令由主程序执行；勾选「开始挂机」才启动脚本")
        else:
            self.statusBar().showMessage(
                "未勾选「启用脚本桥接」（可在「测谎页面」勾选），桥接未启动")

    def _forward_client_rect(self, hwnd: int):
        if not hwnd:
            return None
        try:
            return window_client_rect(int(hwnd))
        except Exception:
            return None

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
        # 先撤销主程序转发并等在途 OBS/ESC 动作收尾，避免 close_serial 后主进程反向懒打开 COM 口
        if hasattr(self, "ugp1"):
            self.ugp1.set_mouse_forward(False)
            wait_bridge = getattr(self.ugp1, "wait_input_idle", None)
            if callable(wait_bridge):
                wait_bridge(timeout=2.0)
        self._prepare_link(main_forward=False)
        if hasattr(self, "ugp1"):
            self.ugp1.set_mouse_forward(False)
            wait_bridge = getattr(self.ugp1, "wait_input_idle", None)
            if callable(wait_bridge):
                wait_bridge(timeout=1.0)
        if hasattr(self, "_wait_release_done"):
            self._wait_release_done(timeout=3.0, cancel_pending=True)
        elif hasattr(self.script_runner, "wait_release_idle"):
            self.script_runner.wait_release_idle(2.5)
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

    def _ptr_trail_fresh(self) -> bool:
        """脚本实际轨迹是否正在刷新（新鲜期内由它主导痕迹线，不混入目标点）。"""
        return (time.monotonic()
                - float(getattr(self, "_ptr_trail_seen_at", 0.0) or 0.0)) < 1.5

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
        if getattr(self, "_closing", False):
            return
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

    def _log_verbose(self, text: str) -> None:
        # 刷屏/调试日志：默认静默，勾选界面「详细日志」后才输出（跨线程安全）
        if self._is_verbose_log_enabled():
            self._log_script(text)

    def dropEvent(self, event) -> None:  # noqa: N802
        for url in event.mimeData().urls():
            path = url.toLocalFile()
            if path.lower().endswith(".py"):
                self._set_script(path)
                return
        self.statusBar().showMessage("不支持的文件类型（只支持 .py 脚本）")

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
