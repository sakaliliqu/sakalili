#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""第一批优化补丁（CPU 降载 + 键鼠拟人化修复，零识别精度损失）：
1. 同帧小地图 prepare_terrain 去重（main_window_minimap / minimap_reference / fullmap_scroll）：
   同一帧只算一次 HSV + 连通域 + inpaint，复用于 CanvasStitcher、参考图定位与世界坐标逆解。
2. 彻底修复「省电（暂停预览）」模式与 UI 冗余重绘（main_window_capture / main_window_ui /
   main_window_patrol / fullmap_canvas_panel / display）：
   勾选省电后跳过检测框、攻击/寻怪范围、鼠标轨迹与全图画布重绘；未暂停时合并单帧 3 次 update()
   为 1 次、同帧只读 1 次 _final_realme_display_det()，并缓存 DisplayWidget 字体对象。
3. 拟人化配置漏读修复与鼠标曲线修复（demo_follow_me_config / input_api / key_config）：
   补齐 _apply_external_key_config 漏读的节奏层字段，让 _rand_ms/_tap_hold_ms 联动
   _human_rhythm_tick()；修复 move_to_screen 中 curvature_slow 循环内重抽与 ou_noise 静态侧偏；
   统一 key_config 与 input_api 的鼠标增强默认开关。
"""

from __future__ import annotations

import json
import os
import py_compile
import subprocess
import sys
import tempfile
import types
from pathlib import Path


def _detect_root() -> Path:
    here = Path(__file__).resolve().parent
    for cand in (here, here.parent, Path.cwd()):
        if ((cand / "app" / "input_api.py").is_file()
                and (cand / "examples" / "fullmap_scroll.py").is_file()):
            return cand
    return here.parent


ROOT = _detect_root()


def patch_file(rel: str, replacements: list[tuple[str, str]], *, allow_multi: bool = False) -> bool:
    path = ROOT / rel
    orig = path.read_text(encoding="utf-8")
    text = orig
    for idx, (old, new) in enumerate(replacements, 1):
        if new in text and old not in text:
            continue
        cnt = text.count(old)
        if allow_multi:
            if cnt < 1:
                raise RuntimeError(f"{rel} patch #{idx} expected count>=1, got {cnt}")
            text = text.replace(old, new)
        else:
            if cnt != 1:
                raise RuntimeError(f"{rel} patch #{idx} expected count=1, got {cnt}")
            text = text.replace(old, new, 1)
    changed = (text != orig)
    if changed:
        path.write_text(text, encoding="utf-8", newline="\n")
    py_compile.compile(str(path), doraise=True)
    print(f"[{'UPDATED' if changed else 'ALREADY_OK'}] {rel}")
    return changed


def apply_all() -> int:
    changed = 0

    # ------------------------------------------------------------------ #
    # 1. examples/fullmap_scroll.py: local_to_world 支持复用预计算 prepared_crop
    # ------------------------------------------------------------------ #
    changed += int(patch_file("examples/fullmap_scroll.py", [
        (
            "def local_to_world(meta: MinimapMeta | None,\n"
            "                   local_x: float, local_y: float,\n"
            "                   visible_wh: tuple[float, float],\n"
            "                   crop=None, stitched_off=None) -> dict:",
            "def local_to_world(meta: MinimapMeta | None,\n"
            "                   local_x: float, local_y: float,\n"
            "                   visible_wh: tuple[float, float],\n"
            "                   crop=None, stitched_off=None,\n"
            "                   prepared_crop=None) -> dict:",
        ),
        (
            "    if need_x or need_y:\n"
            "        reason = REASON_GEOMETRIC\n"
            "        gray_canvas = _to_gray(meta.canvas) if meta.has_canvas() else None\n"
            "        gray_crop, crop_mask = prepare_terrain(crop)\n"
            "        found = None",
            "    if need_x or need_y:\n"
            "        reason = REASON_GEOMETRIC\n"
            "        gray_canvas = _to_gray(meta.canvas) if meta.has_canvas() else None\n"
            "        if (isinstance(prepared_crop, (tuple, list)) and len(prepared_crop) >= 2\n"
            "                and prepared_crop[0] is not None and prepared_crop[1] is not None):\n"
            "            gray_crop, crop_mask = prepared_crop[0], prepared_crop[1]\n"
            "        else:\n"
            "            gray_crop, crop_mask = prepare_terrain(crop)\n"
            "        found = None",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 2. app/minimap_reference.py: locate 支持复用预计算 prepared=(gray, mask)
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/minimap_reference.py", [
        (
            "    def locate(self, crop_rgb, pred_x=None, pred_y=None, search=16):",
            "    def locate(self, crop_rgb, pred_x=None, pred_y=None, search=16, prepared=None):",
        ),
        (
            "        try:\n"
            "            gray, mask = _terrain_pair(sub_rgb)\n"
            "        except Exception:\n"
            "            return None",
            "        try:\n"
            "            if (isinstance(prepared, (tuple, list)) and len(prepared) >= 2\n"
            "                    and prepared[0] is not None and prepared[1] is not None):\n"
            "                pg, pm = prepared[0], prepared[1]\n"
            "                if dx_crop or dy_crop:\n"
            "                    gray = pg[dy_crop:dy_crop + h, dx_crop:dx_crop + w]\n"
            "                    mask = pm[dy_crop:dy_crop + h, dx_crop:dx_crop + w]\n"
            "                else:\n"
            "                    gray, mask = pg, pm\n"
            "            else:\n"
            "                gray, mask = _terrain_pair(sub_rgb)\n"
            "        except Exception:\n"
            "            return None",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 3. app/main_window_minimap.py: 同帧只算一次 prepare_terrain + _refresh_patrol_overlay 合并重绘
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/main_window_minimap.py", [
        (
            "        if auto:\n"
            "            try:\n"
            "                stitch_off, scroll_conf = self._update_scroll_stitch(frame, auto)\n"
            "                scroll_off = list(stitch_off)\n"
            "                # 参考图定位（首选）：整幅小地图美术里做一次模板匹配，直接给出\n"
            "                # 绝对偏移——每帧都是绝对定位，不累计漂移，比贴边锚点可靠得多。\n"
            "                # 预测位置 = 上次绝对位置 + 这段相对滚动量（小地图每帧只滚 1~2px）。\n"
            "                _pred = None\n"
            "                if self._ref_hold is not None:\n"
            "                    _pred = (\n"
            "                        self._ref_hold[0]\n"
            "                        + (float(stitch_off[0]) - self._ref_hold[2]),\n"
            "                        self._ref_hold[1]\n"
            "                        + (float(stitch_off[1]) - self._ref_hold[3]),\n"
            "                    )\n"
            "                ref_loc = self._locate_reference(frame, auto, now, pred=_pred)",
            "        if auto:\n"
            "            try:\n"
            "                # 同帧只做一次 prepare_terrain（HSV+连通域+inpaint），复用于拼接/参考图/世界逆解\n"
            "                _terrain_pair = None\n"
            "                try:\n"
            "                    _ax0, _ay0, _aw0, _ah0 = (int(v) for v in auto)\n"
            "                    _acrop = frame[_ay0:_ay0 + _ah0, _ax0:_ax0 + _aw0]\n"
            "                    if getattr(_acrop, \"size\", 0):\n"
            "                        import sys as _sys\n"
            "                        _ex_dir = resource(\"examples\")\n"
            "                        if _ex_dir and _ex_dir not in _sys.path:\n"
            "                            _sys.path.insert(0, _ex_dir)\n"
            "                        import fullmap_scroll as _fs_prep\n"
            "                        _terrain_pair = _fs_prep.prepare_terrain(\n"
            "                            np.ascontiguousarray(_acrop), color_order=\"RGB\")\n"
            "                except Exception:\n"
            "                    _terrain_pair = None\n"
            "                stitch_off, scroll_conf = self._update_scroll_stitch(\n"
            "                    frame, auto, prepared=_terrain_pair)\n"
            "                scroll_off = list(stitch_off)\n"
            "                # 参考图定位（首选）：整幅小地图美术里做一次模板匹配，直接给出\n"
            "                # 绝对偏移——每帧都是绝对定位，不累计漂移，比贴边锚点可靠得多。\n"
            "                # 预测位置 = 上次绝对位置 + 这段相对滚动量（小地图每帧只滚 1~2px）。\n"
            "                _pred = None\n"
            "                if self._ref_hold is not None:\n"
            "                    _pred = (\n"
            "                        self._ref_hold[0]\n"
            "                        + (float(stitch_off[0]) - self._ref_hold[2]),\n"
            "                        self._ref_hold[1]\n"
            "                        + (float(stitch_off[1]) - self._ref_hold[3]),\n"
            "                    )\n"
            "                ref_loc = self._locate_reference(\n"
            "                    frame, auto, now, pred=_pred, prepared=_terrain_pair)",
        ),
        (
            "                                # 有整幅 canvas 图时才做模板匹配层（frame 是 RGB，转 BGR 并按 k 缩放到 canvas 尺度）\n"
            "                                crop_bgr = None\n"
            "                                try:\n"
            "                                    if meta.has_canvas() and frame is not None:\n"
            "                                        _crop = frame[int(auto[1]):int(auto[1]) + vh,\n"
            "                                                      int(auto[0]):int(auto[0]) + vw]\n"
            "                                        if getattr(_crop, \"size\", 0):\n"
            "                                            crop_bgr = cv2.cvtColor(\n"
            "                                                _crop, cv2.COLOR_RGB2BGR)\n"
            "                                            if abs(k - 1.0) > 1e-3:\n"
            "                                                _tw = max(1, int(round(vw * k)))\n"
            "                                                _th = max(1, int(round(vh * k)))\n"
            "                                                _interp = (cv2.INTER_LINEAR if k > 1.0\n"
            "                                                           else cv2.INTER_AREA)\n"
            "                                                crop_bgr = cv2.resize(\n"
            "                                                    crop_bgr, (_tw, _th),\n"
            "                                                    interpolation=_interp)\n"
            "                                except Exception:\n"
            "                                    crop_bgr = None\n"
            "                                res = _fs.local_to_world(\n"
            "                                    meta, cx * k, cy * k,\n"
            "                                    (vw * k, vh * k),\n"
            "                                    crop=crop_bgr,\n"
            "                                    stitched_off=(off_cx, off_cy))",
            "                                # 有整幅 canvas 图时才做模板匹配层（frame 是 RGB，转 BGR 并按 k 缩放到 canvas 尺度）\n"
            "                                crop_bgr = None\n"
            "                                _prepared_for_world = None\n"
            "                                try:\n"
            "                                    if meta.has_canvas() and frame is not None:\n"
            "                                        if abs(k - 1.0) <= 1e-3 and _terrain_pair is not None:\n"
            "                                            _prepared_for_world = _terrain_pair\n"
            "                                        else:\n"
            "                                            _crop = frame[int(auto[1]):int(auto[1]) + vh,\n"
            "                                                          int(auto[0]):int(auto[0]) + vw]\n"
            "                                            if getattr(_crop, \"size\", 0):\n"
            "                                                crop_bgr = cv2.cvtColor(\n"
            "                                                    _crop, cv2.COLOR_RGB2BGR)\n"
            "                                                if abs(k - 1.0) > 1e-3:\n"
            "                                                    _tw = max(1, int(round(vw * k)))\n"
            "                                                    _th = max(1, int(round(vh * k)))\n"
            "                                                    _interp = (cv2.INTER_LINEAR if k > 1.0\n"
            "                                                               else cv2.INTER_AREA)\n"
            "                                                    crop_bgr = cv2.resize(\n"
            "                                                        crop_bgr, (_tw, _th),\n"
            "                                                        interpolation=_interp)\n"
            "                                except Exception:\n"
            "                                    crop_bgr = None\n"
            "                                    _prepared_for_world = None\n"
            "                                res = _fs.local_to_world(\n"
            "                                    meta, cx * k, cy * k,\n"
            "                                    (vw * k, vh * k),\n"
            "                                    crop=crop_bgr,\n"
            "                                    stitched_off=(off_cx, off_cy),\n"
            "                                    prepared_crop=_prepared_for_world)",
        ),
        (
            "    def _update_scroll_stitch(self, frame, box):\n"
            "        \"\"\"每帧更新画布累积偏移，返回 (offset, conf)。\n"
            "\n"
            "        画布框变化（换图/改分辨率）时重置，避免旧偏移污染新图。\n"
            "        \"\"\"\n"
            "        x, y, w, h = (int(v) for v in box)\n"
            "        if (x, y, w, h) != getattr(self, \"_scroll_box\", None):\n"
            "            self._scroll_box = (x, y, w, h)\n"
            "            if getattr(self, \"_scroll_stitch\", None) is not None:\n"
            "                self._scroll_stitch.reset()\n"
            "            if getattr(self, \"_scroll_align\", None) is not None:\n"
            "                self._scroll_align.reset()\n"
            "            self._ref_hold = None     # 相对偏移归零，参考图的「上次绝对位置」也失效\n"
            "            self._ref_pending = None\n"
            "            # 画布视图联动重置：旧偏移坐标系已失效\n"
            "            self._reset_canvas_panel()\n"
            "        if getattr(self, \"_scroll_stitch\", None) is None:\n"
            "            self._scroll_stitch = minimap_autoframe.CanvasStitcher()\n"
            "        crop = frame[y:y + h, x:x + w]\n"
            "        if crop.size == 0:\n"
            "            st = self._scroll_stitch\n"
            "            return list(st.offset), st.conf\n"
            "        # V3：完整 Canvas 匹配与实时拼接共用同一套不透明地形掩膜。\n"
            "        # frame 是 RGB，prepare_terrain 内部统一转 BGR 后剔除动态标记。\n"
            "        import sys as _sys\n"
            "        _ex_dir = resource(\"examples\")\n"
            "        if _ex_dir and _ex_dir not in _sys.path:\n"
            "            _sys.path.insert(0, _ex_dir)\n"
            "        import fullmap_scroll as _fs\n"
            "        gray, terrain = _fs.prepare_terrain(crop, color_order=\"RGB\")\n"
            "        return self._scroll_stitch.update(gray, terrain)",
            "    def _update_scroll_stitch(self, frame, box, prepared=None):\n"
            "        \"\"\"每帧更新画布累积偏移，返回 (offset, conf)。\n"
            "\n"
            "        画布框变化（换图/改分辨率）时重置，避免旧偏移污染新图。\n"
            "        \"\"\"\n"
            "        x, y, w, h = (int(v) for v in box)\n"
            "        if (x, y, w, h) != getattr(self, \"_scroll_box\", None):\n"
            "            self._scroll_box = (x, y, w, h)\n"
            "            if getattr(self, \"_scroll_stitch\", None) is not None:\n"
            "                self._scroll_stitch.reset()\n"
            "            if getattr(self, \"_scroll_align\", None) is not None:\n"
            "                self._scroll_align.reset()\n"
            "            self._ref_hold = None     # 相对偏移归零，参考图的「上次绝对位置」也失效\n"
            "            self._ref_pending = None\n"
            "            # 画布视图联动重置：旧偏移坐标系已失效\n"
            "            self._reset_canvas_panel()\n"
            "        if getattr(self, \"_scroll_stitch\", None) is None:\n"
            "            self._scroll_stitch = minimap_autoframe.CanvasStitcher()\n"
            "        if (isinstance(prepared, (tuple, list)) and len(prepared) >= 2\n"
            "                and prepared[0] is not None and prepared[1] is not None):\n"
            "            gray, terrain = prepared[0], prepared[1]\n"
            "            return self._scroll_stitch.update(gray, terrain)\n"
            "        crop = frame[y:y + h, x:x + w]\n"
            "        if crop.size == 0:\n"
            "            st = self._scroll_stitch\n"
            "            return list(st.offset), st.conf\n"
            "        # V3：完整 Canvas 匹配与实时拼接共用同一套不透明地形掩膜。\n"
            "        # frame 是 RGB，prepare_terrain 内部统一转 BGR 后剔除动态标记。\n"
            "        import sys as _sys\n"
            "        _ex_dir = resource(\"examples\")\n"
            "        if _ex_dir and _ex_dir not in _sys.path:\n"
            "            _sys.path.insert(0, _ex_dir)\n"
            "        import fullmap_scroll as _fs\n"
            "        gray, terrain = _fs.prepare_terrain(crop, color_order=\"RGB\")\n"
            "        return self._scroll_stitch.update(gray, terrain)",
        ),
        (
            "    def _locate_reference(self, frame, box, now, pred=None):",
            "    def _locate_reference(self, frame, box, now, pred=None, prepared=None):",
        ),
        (
            "            if pred is not None:\n"
            "                # locate 的搜索中心是参考图坐标，预测值要先加回 origin\n"
            "                got = ref.locate(crop,\n"
            "                                 pred_x=float(pred[0]) + origin_x,\n"
            "                                 pred_y=float(pred[1]) + origin_y,\n"
            "                                 search=16)\n"
            "                if (got and got[\"x\"] is not None\n"
            "                        and got[\"score\"] >= 0.70 and got[\"margin\"] >= 0.02):\n"
            "                    self._ref_pending = None\n"
            "                    return self._accept_reference(got, origin_x, origin_y, now)\n"
            "            got = ref.locate(crop)",
            "            if prepared is None:\n"
            "                try:\n"
            "                    prepared = minimap_reference._terrain_pair(crop)\n"
            "                except Exception:\n"
            "                    prepared = None\n"
            "            if pred is not None:\n"
            "                # locate 的搜索中心是参考图坐标，预测值要先加回 origin\n"
            "                got = ref.locate(crop,\n"
            "                                 pred_x=float(pred[0]) + origin_x,\n"
            "                                 pred_y=float(pred[1]) + origin_y,\n"
            "                                 search=16,\n"
            "                                 prepared=prepared)\n"
            "                if (got and got[\"x\"] is not None\n"
            "                        and got[\"score\"] >= 0.70 and got[\"margin\"] >= 0.02):\n"
            "                    self._ref_pending = None\n"
            "                    return self._accept_reference(got, origin_x, origin_y, now)\n"
            "            got = ref.locate(crop, prepared=prepared)",
        ),
        (
            "    def _refresh_patrol_overlay(self) -> None:",
            "    def _refresh_patrol_overlay(self, final_realme=None, *, _final_given: bool = False, repaint: bool = True) -> None:",
        ),
        (
            "        try:\n"
            "            if (hasattr(self, \"mode_combo\")\n"
            "                    and str(self.mode_combo.currentData() or \"\") == \"patrol\"):\n"
            "                self.display.set_patrol_rects([])\n"
            "                return\n"
            "        except Exception:\n"
            "            pass\n"
            "        if not hasattr(self, \"patrol_range_w_spin\") \\\n"
            "                or not hasattr(self, \"patrol_range_h_spin\"):\n"
            "            self.display.set_patrol_rects([])\n"
            "            return\n"
            "        width = float(self.patrol_range_w_spin.value())\n"
            "        height = float(self.patrol_range_h_spin.value())\n"
            "        if width <= 0 or height <= 0:\n"
            "            self.display.set_patrol_rects([])\n"
            "            return\n"
            "        rects = []\n"
            "\n"
            "        def _append(cx: float, cy: float) -> None:\n"
            "            rects.append((cx - width / 2.0, cy - height / 2.0, width, height))\n"
            "\n"
            "        # 首选脚本回显的最终主角色框中心（与预览主角色框/攻击范围同源）\n"
            "        final = self._final_realme_display_det()\n"
            "        if final is not None:\n"
            "            fx1, fy1, fx2, fy2 = (float(v) for v in final[\"xyxy\"])\n"
            "            _append((fx1 + fx2) / 2.0, (fy1 + fy2) / 2.0)\n"
            "            self.display.set_patrol_rects(rects)\n"
            "            return\n"
            "\n"
            "        name = str(self.realme_class or \"realme\").lower().rstrip(\"*\")\n"
            "        for det in getattr(self, \"_last_payload\", ()):\n"
            "            if not str(det.get(\"name\", \"\")).lower().startswith(name):\n"
            "                continue\n"
            "            x1, y1, x2, y2 = (float(v) for v in det.get(\"xyxy\", (0, 0, 0, 0)))\n"
            "            _append((x1 + x2) / 2.0, (y1 + y2) / 2.0)\n"
            "        self.display.set_patrol_rects(rects)",
            "        try:\n"
            "            if (hasattr(self, \"mode_combo\")\n"
            "                    and str(self.mode_combo.currentData() or \"\") == \"patrol\"):\n"
            "                self.display.set_patrol_rects([], repaint=repaint)\n"
            "                return\n"
            "        except Exception:\n"
            "            pass\n"
            "        if not hasattr(self, \"patrol_range_w_spin\") \\\n"
            "                or not hasattr(self, \"patrol_range_h_spin\"):\n"
            "            self.display.set_patrol_rects([], repaint=repaint)\n"
            "            return\n"
            "        width = float(self.patrol_range_w_spin.value())\n"
            "        height = float(self.patrol_range_h_spin.value())\n"
            "        if width <= 0 or height <= 0:\n"
            "            self.display.set_patrol_rects([], repaint=repaint)\n"
            "            return\n"
            "        rects = []\n"
            "\n"
            "        def _append(cx: float, cy: float) -> None:\n"
            "            rects.append((cx - width / 2.0, cy - height / 2.0, width, height))\n"
            "\n"
            "        # 首选脚本回显的最终主角色框中心（与预览主角色框/攻击范围同源）\n"
            "        final = final_realme if _final_given else self._final_realme_display_det()\n"
            "        if final is not None:\n"
            "            fx1, fy1, fx2, fy2 = (float(v) for v in final[\"xyxy\"])\n"
            "            _append((fx1 + fx2) / 2.0, (fy1 + fy2) / 2.0)\n"
            "            self.display.set_patrol_rects(rects, repaint=repaint)\n"
            "            return\n"
            "\n"
            "        name = str(self.realme_class or \"realme\").lower().rstrip(\"*\")\n"
            "        for det in getattr(self, \"_last_payload\", ()):\n"
            "            if not str(det.get(\"name\", \"\")).lower().startswith(name):\n"
            "                continue\n"
            "            x1, y1, x2, y2 = (float(v) for v in det.get(\"xyxy\", (0, 0, 0, 0)))\n"
            "            _append((x1 + x2) / 2.0, (y1 + y2) / 2.0)\n"
            "        self.display.set_patrol_rects(rects, repaint=repaint)",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 4. app/main_window_capture.py: 彻底修好省电模式 + 单帧合并重绘 + 复用 final_realme
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/main_window_capture.py", [
        (
            "        show_payload = payload + [hold_add] if hold_add is not None else list(payload)\n"
            "        if final_realme is not None:\n"
            "            show_payload.append(final_realme)\n"
            "        self.display.set_detections(show_payload)\n"
            "        # _last_payload 也包含 hold_add（realme 短时保持框），\n"
            "        # 这样 _refresh_patrol_overlay 在 realme 未检出的短暂窗口还能画寻怪范围\n"
            "        if hold_add is not None:\n"
            "            self._last_payload = list(payload) + [hold_add]\n"
            "        else:\n"
            "            self._last_payload = list(payload)\n"
            "        self._refresh_attack_overlay()\n"
            "        self._refresh_patrol_overlay()",
            "        show_payload = payload + [hold_add] if hold_add is not None else list(payload)\n"
            "        if final_realme is not None:\n"
            "            show_payload.append(final_realme)\n"
            "        # _last_payload 也包含 hold_add（realme 短时保持框），\n"
            "        # 这样 _refresh_patrol_overlay 在 realme 未检出的短暂窗口还能画寻怪范围\n"
            "        if hold_add is not None:\n"
            "            self._last_payload = list(payload) + [hold_add]\n"
            "        else:\n"
            "            self._last_payload = list(payload)\n"
            "        self._last_show_payload = show_payload\n"
            "        # 省电（暂停预览）时跳过所有检测框与范围重绘；未暂停时合并为单次 update()\n"
            "        if not self._is_preview_paused():\n"
            "            self.display.set_detections(show_payload, repaint=False)\n"
            "            self._refresh_attack_overlay(\n"
            "                final_realme=final_realme, _final_given=True, repaint=False)\n"
            "            self._refresh_patrol_overlay(\n"
            "                final_realme=final_realme, _final_given=True, repaint=False)\n"
            "            self.display.update()",
        ),
        (
            "    def _refresh_attack_overlay(self) -> None:",
            "    def _is_preview_paused(self) -> bool:\n"
            "        chk = getattr(self, \"preview_pause_check\", None)\n"
            "        return bool(chk is not None and chk.isChecked())\n"
            "\n"
            "    def _on_preview_pause_toggled(self, checked: bool) -> None:\n"
            "        \"\"\"取消勾选省电模式时立即补刷一次最新画面与叠加框。\"\"\"\n"
            "        if checked or not hasattr(self, \"display\"):\n"
            "            return\n"
            "        frame = getattr(self, \"frame\", None)\n"
            "        if frame is not None:\n"
            "            self._display_paint_at = time.monotonic()\n"
            "            self.display.set_frame(frame, bgr=False)\n"
            "            self._apply_preview_region_lock()\n"
            "        last_show = getattr(self, \"_last_show_payload\", None)\n"
            "        if last_show is not None:\n"
            "            self.display.set_detections(last_show, repaint=False)\n"
            "        self._refresh_attack_overlay(repaint=False)\n"
            "        self._refresh_patrol_overlay(repaint=False)\n"
            "        self.display.update()\n"
            "\n"
            "    def _refresh_attack_overlay(self, final_realme=None, *, _final_given: bool = False, repaint: bool = True) -> None:",
        ),
        (
            "        # 首选：脚本最终主角色框 + 脚本攻击朝向，保证预览与实际攻击同向\n"
            "        final = self._final_realme_display_det()\n"
            "        if final is not None:",
            "        # 首选：脚本最终主角色框 + 脚本攻击朝向，保证预览与实际攻击同向\n"
            "        final = final_realme if _final_given else self._final_realme_display_det()\n"
            "        if final is not None:",
        ),
        (
            "            _append((fx1 + fx2) / 2.0, (fy1 + fy2) / 2.0, fac)\n"
            "            self.display.set_attack_rects(rects)\n"
            "            return\n"
            "\n"
            "        for det in getattr(self, \"_last_payload\", ()):\n"
            "            det_name = str(det.get(\"name\", \"\")).lower()\n"
            "            if not det_name.startswith(name):\n"
            "                continue\n"
            "            x1, y1, x2, y2 = det.get(\"xyxy\", (0, 0, 0, 0))\n"
            "            _append((x1 + x2) / 2.0, (y1 + y2) / 2.0, _facing_for_det(det_name))\n"
            "        self.display.set_attack_rects(rects)",
            "            _append((fx1 + fx2) / 2.0, (fy1 + fy2) / 2.0, fac)\n"
            "            self.display.set_attack_rects(rects, repaint=repaint)\n"
            "            return\n"
            "\n"
            "        for det in getattr(self, \"_last_payload\", ()):\n"
            "            det_name = str(det.get(\"name\", \"\")).lower()\n"
            "            if not det_name.startswith(name):\n"
            "                continue\n"
            "            x1, y1, x2, y2 = det.get(\"xyxy\", (0, 0, 0, 0))\n"
            "            _append((x1 + x2) / 2.0, (y1 + y2) / 2.0, _facing_for_det(det_name))\n"
            "        self.display.set_attack_rects(rects, repaint=repaint)",
        ),
        (
            "    def _refresh_um_cursor(self) -> None:\n"
            "        \"\"\"按最近一次坐标刷新红点；过期 / 未连接 / 区域外都不画。\"\"\"\n"
            "        display = getattr(self, \"display\", None)",
            "    def _refresh_um_cursor(self) -> None:\n"
            "        \"\"\"按最近一次坐标刷新红点；过期 / 未连接 / 区域外都不画。\"\"\"\n"
            "        if self._is_preview_paused():\n"
            "            return\n"
            "        display = getattr(self, \"display\", None)",
        ),
        (
            "    def _refresh_pointer_trail(self) -> None:\n"
            "        \"\"\"把脚本实际鼠标轨迹 pointer_trail.json 画到识别区（痕迹线主来源）。\n"
            "\n"
            "        脚本每 60ms 节流写盘（屏幕坐标：从键鼠转发结束位置/上次落点起，经 OBS\n"
            "        跟随全部实际移动，直到 OBS 结束后 ESC+随机移动点击）。文件新鲜才采用；\n"
            "        转成预览图像像素后直接 set_trajectory（_traj_points 同步为该路径）；\n"
            "        文件过期（脚本停了/不动了）不清线，保留最后轨迹直到下一局重置。\n"
            "        \"\"\"\n"
            "        display = getattr(self, \"display\", None)",
            "    def _refresh_pointer_trail(self) -> None:\n"
            "        \"\"\"把脚本实际鼠标轨迹 pointer_trail.json 画到识别区（痕迹线主来源）。\n"
            "\n"
            "        脚本每 60ms 节流写盘（屏幕坐标：从键鼠转发结束位置/上次落点起，经 OBS\n"
            "        跟随全部实际移动，直到 OBS 结束后 ESC+随机移动点击）。文件新鲜才采用；\n"
            "        转成预览图像像素后直接 set_trajectory（_traj_points 同步为该路径）；\n"
            "        文件过期（脚本停了/不动了）不清线，保留最后轨迹直到下一局重置。\n"
            "        \"\"\"\n"
            "        if self._is_preview_paused():\n"
            "            return\n"
            "        display = getattr(self, \"display\", None)",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 5. app/main_window_ui.py: 取消勾选省电模式时触发立即刷新
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/main_window_ui.py", [
        (
            "        self.preview_pause_check.setToolTip(\n"
            "            \"勾选后暂停主预览画面重绘，降低长时间挂机的 CPU/GPU 占用；\\n\"\n"
            "            \"YOLO 识别、小地图定位与自动吃药仍正常全速运行。\")",
            "        self.preview_pause_check.setToolTip(\n"
            "            \"勾选后暂停主预览画面重绘，降低长时间挂机的 CPU/GPU 占用；\\n\"\n"
            "            \"YOLO 识别、小地图定位与自动吃药仍正常全速运行。\")\n"
            "        self.preview_pause_check.toggled.connect(self._on_preview_pause_toggled)",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 6. app/main_window_patrol.py & app/fullmap_canvas_panel.py: 省电或标签页不可见时跳过画布重绘
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/main_window_patrol.py", [
        (
            "    def _feed_canvas_panel(self, frame, loc) -> None:\n"
            "        \"\"\"把定位结果喂给画布面板（失败静默，不影响巡路）。\"\"\"\n"
            "        panel = getattr(self, \"_canvas_panel\", None)",
            "    def _feed_canvas_panel(self, frame, loc) -> None:\n"
            "        \"\"\"把定位结果喂给画布面板（失败静默，不影响巡路）。\"\"\"\n"
            "        if (getattr(self, \"preview_pause_check\", None) is not None\n"
            "                and self.preview_pause_check.isChecked()):\n"
            "            return\n"
            "        panel = getattr(self, \"_canvas_panel\", None)",
        ),
    ]))

    changed += int(patch_file("app/fullmap_canvas_panel.py", [
        (
            "                    # 有参考图时不再累积拼接：参考图本身就是整幅美术，再叠历史帧\n"
            "                    # 只会把重影糊上去（偏移有亚像素误差时尤其明显）。\n"
            "                    if not self._ref_ok():\n"
            "                        self._paste(crop, scroll_off, now)\n"
            "                    # 记录当前小地图窗口（canvas 坐标），作为「与底图对应」的视口\n"
            "                    self._win_rect = (float(scroll_off[0]), float(scroll_off[1]),\n"
            "                                      int(w), int(h))\n"
            "                    # 同时缓存当前窗口的原始底图（无参考图时视口直出）\n"
            "                    self._win_img = crop.copy()",
            "                    # 有参考图时不再累积拼接：参考图本身就是整幅美术，再叠历史帧\n"
            "                    # 只会把重影糊上去（偏移有亚像素误差时尤其明显）。\n"
            "                    _has_ref = self._ref_ok()\n"
            "                    if not _has_ref:\n"
            "                        self._paste(crop, scroll_off, now)\n"
            "                    # 记录当前小地图窗口（canvas 坐标），作为「与底图对应」的视口\n"
            "                    self._win_rect = (float(scroll_off[0]), float(scroll_off[1]),\n"
            "                                      int(w), int(h))\n"
            "                    # 仅无参考图且临近重绘节拍时缓存原始窗口图，省掉 60Hz 无效整块 copy\n"
            "                    if not _has_ref and (self._win_img is None or now - self._last_draw_at >= _FEED_MIN_INTERVAL):\n"
            "                        self._win_img = crop.copy()",
        ),
        (
            "        # 状态行每帧更新（轻量），重绘限频\n"
            "        self._cur_pid = platform_id\n"
            "        self._update_status(conf, world_pos, platform_id, on_rope, reason)\n"
            "        if now - self._last_draw_at >= _FEED_MIN_INTERVAL:\n"
            "            self._last_draw_at = now\n"
            "            self._redraw()",
            "        # 仅画布面板可见时刷新状态行与重绘，切到其他标签页时避免无意义 Qt 渲染\n"
            "        self._cur_pid = platform_id\n"
            "        if now - self._last_draw_at >= _FEED_MIN_INTERVAL:\n"
            "            self._last_draw_at = now\n"
            "            if self.isVisible():\n"
            "                self._update_status(conf, world_pos, platform_id, on_rope, reason)\n"
            "                self._redraw()",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 7. app/display.py: set_* 支持 repaint=False 合并重绘 + 缓存 QFont
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/display.py", [
        (
            "        self._detect_font: QFont | None = None\n"
            "        self._badge_font: QFont | None = None",
            "        self._detect_font: QFont | None = None\n"
            "        self._badge_font: QFont | None = None\n"
            "        self._yahei_bold_9: QFont | None = None\n"
            "        self._yahei_9: QFont | None = None",
        ),
        (
            "    def set_detections(self, detections: list[dict]) -> None:\n"
            "        \"\"\"detections: [{name, conf, cls_id, xyxy}]，坐标是图像像素。\"\"\"\n"
            "        self._detections = detections or []\n"
            "        legend: dict[str, tuple[str, QColor, int]] = {}\n"
            "        for det in self._detections:\n"
            "            entry = legend.setdefault(\n"
            "                det[\"name\"], (det[\"name\"], class_color(det[\"cls_id\"]), 0)\n"
            "            )\n"
            "            legend[det[\"name\"]] = (entry[0], entry[1], entry[2] + 1)\n"
            "        self._legend = sorted(legend.values(), key=lambda x: (-x[2], x[0]))\n"
            "        self.update()",
            "    def _font_yahei(self, bold: bool = True) -> QFont:\n"
            "        if bold:\n"
            "            if self._yahei_bold_9 is None:\n"
            "                self._yahei_bold_9 = QFont(\"Microsoft YaHei\", 9, QFont.Bold)\n"
            "            return self._yahei_bold_9\n"
            "        if self._yahei_9 is None:\n"
            "            self._yahei_9 = QFont(\"Microsoft YaHei\", 9)\n"
            "        return self._yahei_9\n"
            "\n"
            "    def set_detections(self, detections: list[dict], *, repaint: bool = True) -> None:\n"
            "        \"\"\"detections: [{name, conf, cls_id, xyxy}]，坐标是图像像素。\"\"\"\n"
            "        self._detections = detections or []\n"
            "        legend: dict[str, tuple[str, QColor, int]] = {}\n"
            "        for det in self._detections:\n"
            "            entry = legend.setdefault(\n"
            "                det[\"name\"], (det[\"name\"], class_color(det[\"cls_id\"]), 0)\n"
            "            )\n"
            "            legend[det[\"name\"]] = (entry[0], entry[1], entry[2] + 1)\n"
            "        self._legend = sorted(legend.values(), key=lambda x: (-x[2], x[0]))\n"
            "        if repaint:\n"
            "            self.update()",
        ),
        (
            "    def set_attack_rects(self, rects) -> None:\n"
            "        \"\"\"设置 realme 攻击范围（图像像素 (x, y, w, h) 列表），只画虚线框。\"\"\"\n"
            "        out: list[QRectF] = []\n"
            "        for rect in rects or ():\n"
            "            x, y, w, h = (float(v) for v in rect)\n"
            "            out.append(QRectF(x, y, max(1.0, w), max(1.0, h)))\n"
            "        self._attack_rects = out\n"
            "        self.update()\n"
            "\n"
            "    def set_patrol_rects(self, rects) -> None:\n"
            "        \"\"\"设置平台巡逻的寻怪范围（图像像素 (x, y, w, h) 列表），蓝色实线框。\"\"\"\n"
            "        out: list[QRectF] = []\n"
            "        for rect in rects or ():\n"
            "            x, y, w, h = (float(v) for v in rect)\n"
            "            out.append(QRectF(x, y, max(1.0, w), max(1.0, h)))\n"
            "        self._patrol_rects = out\n"
            "        self.update()",
            "    def set_attack_rects(self, rects, *, repaint: bool = True) -> None:\n"
            "        \"\"\"设置 realme 攻击范围（图像像素 (x, y, w, h) 列表），只画虚线框。\"\"\"\n"
            "        out: list[QRectF] = []\n"
            "        for rect in rects or ():\n"
            "            x, y, w, h = (float(v) for v in rect)\n"
            "            out.append(QRectF(x, y, max(1.0, w), max(1.0, h)))\n"
            "        self._attack_rects = out\n"
            "        if repaint:\n"
            "            self.update()\n"
            "\n"
            "    def set_patrol_rects(self, rects, *, repaint: bool = True) -> None:\n"
            "        \"\"\"设置平台巡逻的寻怪范围（图像像素 (x, y, w, h) 列表），蓝色实线框。\"\"\"\n"
            "        out: list[QRectF] = []\n"
            "        for rect in rects or ():\n"
            "            x, y, w, h = (float(v) for v in rect)\n"
            "            out.append(QRectF(x, y, max(1.0, w), max(1.0, h)))\n"
            "        self._patrol_rects = out\n"
            "        if repaint:\n"
            "            self.update()",
        ),
    ]))

    changed += int(patch_file("app/display.py", [
        (
            "painter.setFont(QFont(\"Microsoft YaHei\", 9, QFont.Bold))",
            "painter.setFont(self._font_yahei(True))",
        ),
        (
            "painter.setFont(QFont(\"Microsoft YaHei\", 9))",
            "painter.setFont(self._font_yahei(False))",
        ),
    ], allow_multi=True))

    # ------------------------------------------------------------------ #
    # 8. examples/demo_follow_me_config.py: 补齐节奏层配置读取 + 接入节奏漂移 + burst 右偏采样
    # ------------------------------------------------------------------ #
    changed += int(patch_file("examples/demo_follow_me_config.py", [
        (
            "    for _field, _hi in ((\"human_turn_overshoot_tap_ms\", 200.0),\n"
            "                        (\"realme_facing_ttl_s\", 10.0)):\n"
            "        try:\n"
            "            CONFIG[_field] = max(\n"
            "                0.0, min(_hi, float(data.get(_field, CONFIG[_field]))))\n"
            "        except (TypeError, ValueError):\n"
            "            pass",
            "    for _field, _hi in ((\"human_turn_overshoot_tap_ms\", 200.0),\n"
            "                        (\"human_turn_overshoot_prob\", 1.0),\n"
            "                        (\"realme_facing_ttl_s\", 10.0),\n"
            "                        (\"human_rhythm_tau_s\", 600.0),\n"
            "                        (\"human_burst_prob\", 1.0),\n"
            "                        (\"human_hick_a_s\", 2.0),\n"
            "                        (\"human_hick_b_s\", 2.0)):\n"
            "        if _field in data:\n"
            "            try:\n"
            "                _lo_v = 5.0 if _field == \"human_rhythm_tau_s\" else 0.0\n"
            "                CONFIG[_field] = max(\n"
            "                    _lo_v, min(_hi, float(data.get(_field, CONFIG[_field]))))\n"
            "            except (TypeError, ValueError):\n"
            "                pass\n"
            "    for _b_field in (\"human_rhythm_enabled\", \"human_burst_enabled\",\n"
            "                     \"human_exgauss_enabled\", \"human_hick_enabled\"):\n"
            "        if _b_field in data:\n"
            "            _bv = data.get(_b_field, CONFIG[_b_field])\n"
            "            if isinstance(_bv, str):\n"
            "                _bv = _bv.strip().lower() in (\"1\", \"true\", \"yes\", \"on\")\n"
            "            CONFIG[_b_field] = bool(_bv)\n"
            "    _pair_cfg(\"human_rhythm_range\", 0.4, 2.0)\n"
            "    _pair_cfg(\"human_burst_n\", 1.0, 100.0)\n"
            "    _pair_cfg(\"human_burst_pause_s\", 0.0, 30.0)\n"
            "    for _sp_field in (\"human_release_jitter_ms\", \"human_combo_gap_ms\"):\n"
            "        if _sp_field not in data:\n"
            "            continue\n"
            "        _raw_sp = data.get(_sp_field)\n"
            "        if isinstance(_raw_sp, (list, tuple)) and len(_raw_sp) >= 2:\n"
            "            _pair_cfg(_sp_field, 0.0, 500.0)\n"
            "        elif isinstance(_raw_sp, (int, float)) and not isinstance(_raw_sp, bool):\n"
            "            try:\n"
            "                CONFIG[_sp_field] = max(0.0, min(500.0, float(_raw_sp)))\n"
            "            except (TypeError, ValueError):\n"
            "                pass",
        ),
        (
            "    if not (CONFIG.get(\"human_enabled\", True)\n"
            "            and CONFIG.get(\"human_lognorm_enabled\", True)):\n"
            "        return random.uniform(lo, hi) / 1000.0\n"
            "    med = _lognorm_median_for_mean((lo + hi) / 2.0, sigma)\n"
            "    return _rand_lognorm_ms(med, sigma, lo, hi) / 1000.0",
            "    if not (CONFIG.get(\"human_enabled\", True)\n"
            "            and CONFIG.get(\"human_lognorm_enabled\", True)):\n"
            "        return random.uniform(lo, hi) / 1000.0\n"
            "    mean_ms = (lo + hi) / 2.0\n"
            "    if CONFIG.get(\"human_rhythm_enabled\", False):\n"
            "        mean_ms = min(hi, max(lo, mean_ms * _human_rhythm_tick()))\n"
            "    med = _lognorm_median_for_mean(mean_ms, sigma)\n"
            "    return _rand_lognorm_ms(med, sigma, lo, hi) / 1000.0",
        ),
        (
            "                _RHY[\"burst_need\"] = max(1, random.randint(max(1, _b_lo), max(1, _b_hi)))",
            "                _b_lo = max(1, _b_lo)\n"
            "                _b_hi = max(_b_lo, _b_hi)\n"
            "                if _b_hi == _b_lo:\n"
            "                    _RHY[\"burst_need\"] = _b_lo\n"
            "                else:\n"
            "                    _b_med = _lognorm_median_for_mean((_b_lo + _b_hi) / 2.0, 0.35)\n"
            "                    _RHY[\"burst_need\"] = max(_b_lo, min(_b_hi, int(round(\n"
            "                        _rand_lognorm_ms(_b_med, 0.35, float(_b_lo), float(_b_hi))))))",
        ),
        (
            "    if (CONFIG.get(\"human_enabled\")\n"
            "            and CONFIG.get(\"human_lognorm_enabled\", True) and hi > lo):\n"
            "        med = _lognorm_median_for_mean((lo + hi) / 2.0, 0.35)\n"
            "        return _rand_lognorm_ms(med, 0.35, lo, hi)",
            "    if (CONFIG.get(\"human_enabled\")\n"
            "            and CONFIG.get(\"human_lognorm_enabled\", True) and hi > lo):\n"
            "        mean_ms = (lo + hi) / 2.0\n"
            "        if CONFIG.get(\"human_rhythm_enabled\", False):\n"
            "            mean_ms = min(hi, max(lo, mean_ms * _human_rhythm_tick()))\n"
            "        med = _lognorm_median_for_mean(mean_ms, 0.35)\n"
            "        return _rand_lognorm_ms(med, 0.35, lo, hi)",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 9. app/input_api.py: 修复 curvature_slow 循环内重抽与 ou_noise 静态侧偏
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/input_api.py", [
        (
            "                # OU 低频噪声（默认关）：垂直方向微颤，均值回归 0 避免漂移\n"
            "                ou_off = 0.0\n"
            "                if bool(ou_noise):\n"
            "                    try:\n"
            "                        ou_off = float(getattr(self, \"_ou_offset\", 0.0) or 0.0)\n"
            "                    except (TypeError, ValueError):\n"
            "                        ou_off = 0.0\n"
            "                    _tau = max(0.02, float(ou_tau_s))\n"
            "                    _gain = max(0.0, float(ou_gain))\n"
            "                    _dt = max(0.004, ((float(gap_ms[0]) + float(gap_ms[1]))\n"
            "                                      / 2.0) / 1000.0)\n"
            "                    ou_off = ou_off * (1.0 - _dt / _tau)\n"
            "                    ou_off += (_gain * step_px * random.gauss(0.0, 1.0)\n"
            "                               * math.sqrt(_dt / _tau))\n"
            "                    self._ou_offset = ou_off\n"
            "                acc = 0.0\n"
            "                for i in range(n):\n"
            "                    acc += weights[i]\n"
            "                    t = acc / wsum\n"
            "                    if bez:\n"
            "                        # 曲率耦合（默认关）：贝塞尔中部曲率最大，参数点向中部聚拢\n"
            "                        if bool(curvature_slow):\n"
            "                            _kc = random.uniform(0.45, 0.75)\n"
            "                            t = t + (_kc / (2.0 * math.pi)) * math.sin(\n"
            "                                2.0 * math.pi * t)\n"
            "                            t = min(max(t, 0.0), 1.0)\n"
            "                        if ctrl is not None:\n"
            "                            _cx0, _cy0 = ctrl\n"
            "                            wx = ((1.0 - t) ** 2 * base_x\n"
            "                                  + 2.0 * (1.0 - t) * t * _cx0 + t * t * e_x)\n"
            "                            wy = ((1.0 - t) ** 2 * base_y\n"
            "                                  + 2.0 * (1.0 - t) * t * _cy0 + t * t * e_y)\n"
            "                        else:\n"
            "                            wx = base_x + e_dx * t\n"
            "                            wy = base_y + e_dy * t\n"
            "                    else:\n"
            "                        wx = base_x + e_dx * t\n"
            "                        wy = base_y + e_dy * t\n"
            "                        if arc_amp:\n"
            "                            _s = math.sin(math.pi * t)\n"
            "                            wx += (-e_dy / e_dist) * arc_amp * _s\n"
            "                            wy += (e_dx / e_dist) * arc_amp * _s\n"
            "                    if ou_off:\n"
            "                        # 微颤包络 (1−t) 在终点归零，保证落点精确\n"
            "                        _env = max(0.0, 1.0 - t)\n"
            "                        wx += (-e_dy / e_dist) * ou_off * _env\n"
            "                        wy += (e_dx / e_dist) * ou_off * _env",
            "                # OU 低频噪声：沿轨迹逐段推进均值回归过程，配合 sin(pi*t) 包络保证起终点精确\n"
            "                ou_on = bool(ou_noise)\n"
            "                ou_off = 0.0\n"
            "                _ou_decay = 1.0\n"
            "                _ou_sigma = 0.0\n"
            "                if ou_on:\n"
            "                    try:\n"
            "                        ou_off = float(getattr(self, \"_ou_offset\", 0.0) or 0.0)\n"
            "                    except (TypeError, ValueError):\n"
            "                        ou_off = 0.0\n"
            "                    _tau = max(0.02, float(ou_tau_s))\n"
            "                    _gain = max(0.0, float(ou_gain))\n"
            "                    _dt = max(0.004, ((float(gap_ms[0]) + float(gap_ms[1]))\n"
            "                                      / 2.0) / 1000.0)\n"
            "                    _ratio = min(1.0, _dt / _tau)\n"
            "                    _ou_decay = 1.0 - _ratio\n"
            "                    _ou_sigma = _gain * step_px * math.sqrt(_ratio)\n"
            "                # 曲率耦合系数每条轨迹采样一次，避免循环内重抽导致参数 t 局部抖动/倒退\n"
            "                _kc = random.uniform(0.45, 0.75) if bool(curvature_slow) else 0.0\n"
            "                acc = 0.0\n"
            "                for i in range(n):\n"
            "                    acc += weights[i]\n"
            "                    t = acc / wsum\n"
            "                    if bez:\n"
            "                        if _kc > 0.0:\n"
            "                            t = t + (_kc / (2.0 * math.pi)) * math.sin(\n"
            "                                2.0 * math.pi * t)\n"
            "                            t = min(max(t, 0.0), 1.0)\n"
            "                        if ctrl is not None:\n"
            "                            _cx0, _cy0 = ctrl\n"
            "                            wx = ((1.0 - t) ** 2 * base_x\n"
            "                                  + 2.0 * (1.0 - t) * t * _cx0 + t * t * e_x)\n"
            "                            wy = ((1.0 - t) ** 2 * base_y\n"
            "                                  + 2.0 * (1.0 - t) * t * _cy0 + t * t * e_y)\n"
            "                        else:\n"
            "                            wx = base_x + e_dx * t\n"
            "                            wy = base_y + e_dy * t\n"
            "                    else:\n"
            "                        wx = base_x + e_dx * t\n"
            "                        wy = base_y + e_dy * t\n"
            "                        if arc_amp:\n"
            "                            _s = math.sin(math.pi * t)\n"
            "                            wx += (-e_dy / e_dist) * arc_amp * _s\n"
            "                            wy += (e_dx / e_dist) * arc_amp * _s\n"
            "                    if ou_on:\n"
            "                        ou_off = ou_off * _ou_decay + _ou_sigma * random.gauss(0.0, 1.0)\n"
            "                        _env = math.sin(math.pi * t)\n"
            "                        wx += (-e_dy / e_dist) * ou_off * _env\n"
            "                        wy += (e_dx / e_dist) * ou_off * _env\n"
            "                if ou_on:\n"
            "                    self._ou_offset = ou_off",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 10. app/key_config.py: 统一鼠标增强默认开关（与 input_api 对齐）
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/key_config.py", [
        (
            "    # ---- 鼠标增强拟人化（能力层 move_to_screen；默认全部关闭）----\n"
            "    \"um_min_jerk\": False,                   # min-jerk 钟形速度剖面\n"
            "    \"um_ballistic\": False,                  # 两阶段瞄准（弹道+修正）\n"
            "    \"um_bezier\": False,                     # 贝塞尔路径\n"
            "    \"um_curvature_slow\": False,             # 曲率-速度耦合\n"
            "    \"um_ou_noise\": False,                   # OU 低频微颤\n"
            "    \"um_ou_tau_s\": 0.08,\n"
            "    \"um_ou_gain\": 0.05,\n"
            "    \"um_fitts\": False,                      # Fitts 律时长模型",
            "    # ---- 鼠标增强拟人化（能力层 move_to_screen；与默认曲线对齐）----\n"
            "    \"um_min_jerk\": True,                    # min-jerk 钟形速度剖面\n"
            "    \"um_ballistic\": False,                  # 两阶段瞄准（弹道+修正，按需开启）\n"
            "    \"um_bezier\": True,                      # 贝塞尔路径\n"
            "    \"um_curvature_slow\": False,             # 曲率-速度耦合\n"
            "    \"um_ou_noise\": True,                    # OU 低频微颤\n"
            "    \"um_ou_tau_s\": 0.08,\n"
            "    \"um_ou_gain\": 0.05,\n"
            "    \"um_fitts\": True,                       # Fitts 律时长模型",
        ),
    ]))

    return changed


def _ensure_pyside6_stub() -> None:
    try:
        import PySide6.QtCore  # noqa: F401
        return
    except ImportError:
        pass
    ps6 = types.ModuleType("PySide6")
    qtc = types.ModuleType("PySide6.QtCore")
    qtc.QObject = object
    qtc.Signal = lambda *a, **kw: None
    ps6.QtCore = qtc
    sys.modules["PySide6"] = ps6
    sys.modules["PySide6.QtCore"] = qtc


def run_verify() -> None:
    print("[VERIFY] Running examples/fullmap_motion.py ...")
    subprocess.run([sys.executable, str(ROOT / "examples" / "fullmap_motion.py")], check=True)

    sys.path.insert(0, str(ROOT))
    sys.path.insert(0, str(ROOT / "examples"))
    _ensure_pyside6_stub()

    # 1. key_config 鼠标增强默认开关验证
    from app import key_config
    coerced = key_config._coerce({})
    assert coerced["um_min_jerk"] is True
    assert coerced["um_bezier"] is True
    assert coerced["um_ou_noise"] is True
    assert coerced["um_fitts"] is True
    assert coerced["um_ballistic"] is False

    # 2. fullmap_scroll.local_to_world 签名兼容 prepared_crop
    import inspect
    import fullmap_scroll
    sig_lw = inspect.signature(fullmap_scroll.local_to_world)
    assert "prepared_crop" in sig_lw.parameters
    meta = fullmap_scroll.MinimapMeta(1600, 800, 800, 400, 4.0)
    res = fullmap_scroll.local_to_world(meta, 20.0, 10.0, (100.0, 50.0), prepared_crop=(None, None))
    assert res["ok"] is True

    # 3. demo_follow_me_config 节奏层外置配置读取验证
    cfg_code = (ROOT / "examples" / "demo_follow_me_core.py").read_text(encoding="utf-8")
    cfg_code2 = (ROOT / "examples" / "demo_follow_me_config.py").read_text(encoding="utf-8")
    # 只测 _apply_external_key_config 与节奏函数
    ns = {"__file__": str(ROOT / "examples" / "demo_follow_me_core.py"), "log": lambda *a, **k: None}
    exec(compile(cfg_code2, "demo_follow_me_config.py", "exec"), ns)
    # 补最小 CONFIG 与依赖测试 _apply_external_key_config
    import math as _math
    import random as _random
    import time as _time
    ns.update({"os": os, "sys": sys, "json": json, "math": _math, "random": _random, "time": _time})
    ns["_RHY"] = {"t0": None, "factor": 1.0, "burst_n": 0, "burst_need": 0, "pause_until": 0.0}
    ns["CONFIG"] = {
        "reconnect_enabled": False, "reconnect_login_mode": "auto",
        "reconnect_account": "", "reconnect_password_dpapi": "",
        "reconnect_template_dir": "", "reconnect_match_threshold": 0.78,
        "attack_key": "z", "group_attack_enabled": False, "group_attack_key": "x",
        "group_attack_range": 250, "group_attack_direction": "both",
        "group_enemy_enabled": False, "jump_key": "c", "teleport_key": "g",
        "loot_enabled": False, "loot_key": "z", "potion_enabled": False,
        "heal_key": "1", "mana_key": "2", "hp_potion_pct": 0, "mp_potion_pct": 0,
        "potion_cooldown_s": 1.0, "potion_state_max_age_s": 3.0,
        "grind_mode": "patrol", "tolerance_px": 12,
        "patrol_range_w_px": 600, "patrol_range_h_px": 600,
        "patrol_teleport_dist_px": 200, "patrol_teleport_order": "dir_then_key",
        "patrol_teleport_enabled": True, "patrol_teleport_min_h_ratio": 0.5,
        "patrol_teleport_pending_max_s": 0.55, "platform_center": {},
        "rest_enabled": False, "rest_point": {}, "rest_grind_s": 300.0,
        "rest_rest_s": 60.0, "rest_arrive_px": 3.0, "rest_radius_px": 6.0,
        "rest_jump_start_px": 40.0, "rest_jitter_pct": 0.30,
        "realme_name": "realme", "realme_id": "Sakalili",
        "realme_hat_enabled": True, "realme_hat_hsv": [], "realme_star_enabled": True,
        "monster_prefix": "monster", "jz_prefix": "jz",
        "human_enabled": True, "human_lognorm_enabled": True,
        "human_attack_reaction_ms": (30, 90), "human_attack_stand_ms": (30, 100),
        "human_attack_switch_ms": (40, 100), "human_turn_follow_ms": (40, 110),
        "human_turn_windup_ms": (20, 60), "human_atk_turn_windup_ms": (30, 90),
        "human_tap_hold_ms": (80, 150), "human_turn_overshoot_tap_ms": 0,
        "human_turn_overshoot_prob": 0.3, "realme_facing_ttl_s": 1.5,
        "human_rhythm_enabled": False, "human_rhythm_tau_s": 30.0,
        "human_rhythm_range": (0.80, 1.25), "human_burst_enabled": False,
        "human_burst_n": (3, 8), "human_burst_pause_s": (0.5, 3.0),
        "human_burst_prob": 0.65, "human_exgauss_enabled": False,
        "human_hick_enabled": False, "human_hick_a_s": 0.12, "human_hick_b_s": 0.06,
        "human_release_jitter_ms": 0, "human_combo_gap_ms": 0,
        "realme_facing_l": "left", "realme_facing_m": "right", "realme_facing_r": "middle",
        "attack_range_px": {"up": 140, "down": 140, "forward": 240},
        "attack_lock_hysteresis": True, "attack_predict_enabled": True,
        "attack_vertical_enabled": True, "attack_giveup_enabled": True,
        "attack_band_enabled": False, "attack_rear_box_enabled": True,
        "attack_skirmish_enabled": False, "attack_switch_margin": 0.4,
        "attack_predict_lead_s": 0.1, "attack_vertical_jump_s": 0.8,
        "attack_giveup_s": 5.0, "attack_retreat_s": 2.0, "attack_band_block_s": 0.8,
        "attack_retreat_match_px": 40.0, "attack_behind_x": 40.0,
        "attack_skirmish_distance_px": 60.0, "attack_facing_lock_s": 0.45,
        "attack_lock_hold_s": 0.15, "monster_tracker_assoc_px": 65.0,
        "attack_predict_frames": 3, "attack_dy_max_px": 45,
        "attack_keep_margin_px": 30, "attack_facing_deadband_px": 12,
        "attack_observation_max_age_ms": 500, "attack_track_max_age_ms": 300,
        "attack_observation_max_misses": 2, "monster_tracker_buffer_ms": 120,
        "detect_fps": 12, "timed_keys": [
            {"enabled": False, "key": "1", "interval": 60.0, "hold": 0.02},
            {"enabled": False, "key": "2", "interval": 60.0, "hold": 0.02},
            {"enabled": False, "key": "3", "interval": 60.0, "hold": 0.02},
            {"enabled": False, "key": "4", "interval": 60.0, "hold": 0.02},
        ],
    }
    with tempfile.TemporaryDirectory() as td:
        kpath = os.path.join(td, "key_config.json")
        with open(kpath, "w", encoding="utf-8") as fh:
            json.dump({
                "human_rhythm_enabled": True,
                "human_rhythm_tau_s": 45.0,
                "human_rhythm_range": [0.85, 1.20],
                "human_exgauss_enabled": True,
                "human_hick_enabled": True,
                "human_release_jitter_ms": [10, 28],
                "human_combo_gap_ms": 15,
            }, fh)
        old_env = os.environ.get("YSD_KEY_CONFIG")
        os.environ["YSD_KEY_CONFIG"] = kpath
        try:
            used = ns["_apply_external_key_config"]()
            assert used == kpath
            assert ns["CONFIG"]["human_rhythm_enabled"] is True
            assert ns["CONFIG"]["human_rhythm_tau_s"] == 45.0
            assert ns["CONFIG"]["human_rhythm_range"] == (0.85, 1.20)
            assert ns["CONFIG"]["human_exgauss_enabled"] is True
            assert ns["CONFIG"]["human_hick_enabled"] is True
            assert ns["CONFIG"]["human_release_jitter_ms"] == (10.0, 28.0)
            assert ns["CONFIG"]["human_combo_gap_ms"] == 15.0
            val_ms = ns["_rand_ms"]((40, 120)) * 1000.0
            assert 40.0 <= val_ms <= 120.0
            tap_v = ns["_tap_hold_ms"]()
            assert 80.0 <= tap_v <= 150.0
        finally:
            if old_env is None:
                os.environ.pop("YSD_KEY_CONFIG", None)
            else:
                os.environ["YSD_KEY_CONFIG"] = old_env

    # 4. 确认 app/input_api.py 曲线修复存在且语法完整
    api_src = (ROOT / "app" / "input_api.py").read_text(encoding="utf-8")
    assert "_env = math.sin(math.pi * t)" in api_src
    assert "_kc = random.uniform(0.45, 0.75) if bool(curvature_slow) else 0.0" in api_src

    print("[PASS] Batch 1 perf & humanization assertions passed.")


def main() -> None:
    print(f"[ROOT] {ROOT}")
    changed = apply_all()
    print(f"DONE: 10 files checked & compiled ({changed} updated).")
    if "--verify" in sys.argv:
        run_verify()


if __name__ == "__main__":
    main()
