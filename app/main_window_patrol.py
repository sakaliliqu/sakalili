# -*- coding: utf-8 -*-
"""主窗口全图巡路画布面板、平台/绳多选、闭环校验与拉黑管理 Mixin。

从 app/main_window.py 拆分出的独立内聚模块，由 MainWindow 通过多重继承混入，
保持所有 self.* 属性与 Qt 信号槽接口完全不变。
"""

from __future__ import annotations

import json
import math
import os
import time

from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush, QColor, QStandardItem
from PySide6.QtWidgets import QGroupBox, QVBoxLayout

from . import minimap_reference
from .paths import app_dir, resource


class FullmapPatrolMixin:
    """全图巡路画布视图、平台/绳白名单、闭环校验、动作边开关与拉黑面板逻辑。"""

    def _init_canvas_dock(self) -> None:
        """创建画布视图面板：内嵌在「画布视图」标签页开关行下方最上方，默认显示。"""
        try:
            from .fullmap_canvas_panel import FullmapCanvasPanel
            self._canvas_panel = FullmapCanvasPanel()
            self._canvas_box = QGroupBox("全图画布（自动拼接）")
            box_lay = QVBoxLayout(self._canvas_box)
            box_lay.setContentsMargins(4, 4, 4, 4)
            box_lay.addWidget(self._canvas_panel)
            page_lay = getattr(self, "_canvas_page_layout", None)
            if page_lay is not None:
                # lay_canvas 第 0 项是画布视图开关，画布内嵌在其下方最上面
                page_lay.insertWidget(1, self._canvas_box)
            self._canvas_box.setVisible(True)
            self.btn_canvas_view.blockSignals(True)
            self.btn_canvas_view.setChecked(True)
            self.btn_canvas_view.blockSignals(False)
        except Exception as e:
            self._canvas_panel = None
            self._canvas_box = None
            try:
                self._log_script(f"[画布视图] 初始化失败：{e}")
            except Exception:
                pass

    def _toggle_canvas_dock(self, checked) -> None:
        box = getattr(self, "_canvas_box", None)
        if box is None:
            return
        box.setVisible(bool(checked))

    def _sync_canvas_btn(self, visible) -> None:
        btn = getattr(self, "btn_canvas_view", None)
        if btn is None:
            return
        btn.blockSignals(True)
        btn.setChecked(bool(visible))
        btn.blockSignals(False)

    def _feed_canvas_panel(self, frame, loc) -> None:
        """把定位结果喂给画布面板（失败静默，不影响巡路）。"""
        if (getattr(self, "preview_pause_check", None) is not None
                and self.preview_pause_check.isChecked()):
            return
        panel = getattr(self, "_canvas_panel", None)
        if panel is None or not isinstance(loc, dict):
            return
        try:
            panel.feed(frame,
                       loc.get("auto"),
                       loc.get("scroll_off"),
                       loc.get("canvas_pos"),
                       float(loc.get("scroll_conf") or 0.0),
                       world_pos=loc.get("world_pos"),
                       platform_id=loc.get("platform_id"),
                       on_rope=bool(loc.get("on_rope")),
                       reason=str(loc.get("reason") or ""))
        except Exception:
            pass
        self._sync_canvas_reference()
        self._sync_canvas_topology()
        self._sync_canvas_patrol_path()

    def _sync_canvas_patrol_path(self) -> None:
        """限频读取脚本发布的巡路规划路径（优先 SHM，回退 patrol_path.json）并叠加到画布面板。"""
        panel = getattr(self, "_canvas_panel", None)
        if panel is None or not hasattr(panel, "set_patrol_path"):
            return
        now = time.monotonic()
        if now - float(getattr(self, "_patrol_path_poll_at", 0.0)) < 0.20:
            return
        self._patrol_path_poll_at = now
        try:
            path_file = os.path.join(app_dir(), "patrol_path.json")
            data = None
            try:
                from . import shm_ipc as _shm_ipc
                got = _shm_ipc.read_channel(
                    path_file, last_seq=getattr(self, "_patrol_path_shm_seq", None))
                if got is not None:
                    seq, got_data = got
                    if got_data is _shm_ipc.UNCHANGED:
                        data = getattr(self, "_patrol_path_last_data", None)
                        if data is None:
                            return
                    elif isinstance(got_data, dict):
                        self._patrol_path_shm_seq = seq
                        self._patrol_path_last_data = got_data
                        data = got_data
            except Exception:
                data = None
            if data is None and os.path.isfile(path_file):
                with open(path_file, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
            if not isinstance(data, dict):
                return
            # 超过 5 秒未更新视为已停止/过期，清空叠加线与实时怪点
            if time.time() - float(data.get("ts") or 0.0) > 5.0:
                panel.set_patrol_path([], None, "", live_mobs=[])
                return
            panel.set_patrol_path(
                data.get("path") or [],
                data.get("target_pid"),
                str(data.get("action") or ""),
                live_mobs=data.get("live_mobs") or [])
        except Exception:
            pass

    def _on_fullmap_edge_toggle(self, _checked: bool = True) -> None:
        """全图巡路动作类型（跳抓/绳跳/长落）开关变化：保存配置、重检闭环并同步小地图设置。"""
        self._save_key_config_now()
        try:
            self._update_patrol_loop_status()
        except Exception:
            pass
        try:
            self._publish_minimap()
        except Exception:
            pass

    def _sync_canvas_reference(self) -> None:
        """把整幅参考小地图美术推给画布面板（换图/参考图重建时推一次）。"""
        panel = getattr(self, "_canvas_panel", None)
        if panel is None:
            return
        try:
            mid = str(self.key_config.get("fullmap_map_id") or "").strip()
        except Exception:
            mid = ""
        ref = minimap_reference.get_reference(mid) if mid else None
        key = (mid, id(ref), None if ref is None else ref.mtime)
        if key == getattr(self, "_canvas_ref_key", None):
            return
        try:
            panel.set_reference(
                None if ref is None else ref.image_rgb(),
                None if ref is None else ref.box_size(),
                None if ref is None else ref.origin)
            self._canvas_ref_key = key
        except Exception:
            pass

    def _sync_canvas_topology(self) -> None:
        """把当前地图的平台拓扑按 canvas 面板坐标推给画布面板（画 P 线 + P 编号）。

        坐标换算用地图 minimap 元数据（世界→面板 = (w + center) / 2^mag），
        面板绘制时再加参考图 origin 落到显示坐标。和以前不同之处：不再用
        「黄点世界/画布锚点」实时投影（那个会受锚点误差影响整体偏移），
        世界→面板 是静态换算，画出来的 P 线是稳定的。
        """
        panel = getattr(self, "_canvas_panel", None)
        if panel is None:
            return
        try:
            graph = self._load_platform_graph()
        except Exception:
            graph = None
        mid = str(self._current_map_id() or "")
        if graph is None:
            key = (mid, None, None)
            if key != getattr(self, "_canvas_topo_key", None):
                try:
                    panel.set_topology(None)
                    self._canvas_topo_key = key
                except Exception:
                    pass
            return
        meta = self._load_map_meta(None, 0.0, 0.0, None)
        key = (mid, id(graph), id(meta))
        if key == getattr(self, "_canvas_topo_key", None):
            return
        try:
            panel.set_topology(self._canvas_topology_payload(graph, meta))
            self._canvas_topo_key = key
        except Exception:
            pass

    @staticmethod
    def _canvas_topology_payload(graph, meta=None) -> dict:
        """PlatformGraph → 画布面板叠加用的平台线与静态刷怪点（canvas 面板坐标）。"""
        try:
            import sys as _sys
            _ex_dir = resource("examples")
            if _ex_dir and _ex_dir not in _sys.path:
                _sys.path.insert(0, _ex_dir)
            import fullmap_scroll as _fs
            mm = _fs.MinimapMeta.from_dict(meta) if isinstance(meta, dict) else meta
        except Exception:
            mm = None
        try:
            raw_mag = getattr(mm, "magnification", 4.0)
            mag = 4.0 if raw_mag is None else float(raw_mag)
            cx = float(getattr(mm, "center_x", 0.0) or 0.0)
            cy = float(getattr(mm, "center_y", 0.0) or 0.0)
            if not (math.isfinite(mag) and math.isfinite(cx) and math.isfinite(cy)):
                mag, cx, cy = 4.0, 0.0, 0.0
        except (TypeError, ValueError):
            mag, cx, cy = 4.0, 0.0, 0.0
        mag = min(max(0.0, mag), 16.0)
        k = 2.0 ** mag
        if not math.isfinite(k) or k <= 0:
            k = 16.0

        def conv(x, y):
            return ((float(x) + cx) / k, (float(y) + cy) / k)

        has_life = bool(getattr(graph, "has_life_data", False))
        nodes = []
        for nd in (getattr(graph, "nodes", None) or {}).values():
            lines = []
            for ln in getattr(nd, "raw_lines", None) or ():
                try:
                    x1, y1 = conv(ln["x1"], ln["y1"])
                    x2, y2 = conv(ln["x2"], ln["y2"])
                except Exception:
                    continue
                lines.append((x1, y1, x2, y2))
            x1, y1 = conv(nd.x_min, nd.y)
            x2, _ = conv(nd.x_max, nd.y)
            sp_pts = []
            for pt in getattr(nd, "spawn_points", None) or ():
                try:
                    sp_pts.append(conv(pt[0], pt[1]))
                except Exception:
                    continue
            nodes.append({
                "id": int(nd.id), "x_min": x1, "x_max": x2,
                "y": y1, "lines": lines,
                "spawn_count": int(getattr(nd, "spawn_count", 0) or 0),
                "spawn_points": sp_pts,
            })
        ladders = []
        for i, ld in enumerate(getattr(graph, "ladders", None) or ()):
            ax, ay1 = conv(ld.x, ld.y1)
            _, ay2 = conv(ld.x, ld.y2)
            try:
                lid = int(getattr(ld, "id", i + 1))
            except (TypeError, ValueError):
                lid = i + 1
            ladders.append({"id": lid, "x": ax, "y1": ay1, "y2": ay2,
                            "is_ladder": bool(getattr(ld, "is_ladder", False))})
        return {
            "map_id": str(getattr(graph, "map_id", "")),
            "has_life_data": has_life,
            "coord_meta": {"cx": cx, "cy": cy, "k": k},
            "nodes": nodes,
            "ladders": ladders,
        }

    def _reset_canvas_panel(self) -> None:
        self._patrol_path_last_data = None
        self._patrol_path_shm_seq = None
        panel = getattr(self, "_canvas_panel", None)
        if panel is not None:
            try:
                panel.reset()
            except Exception:
                pass

    def _init_map_selection(self) -> None:
        """启动时回显已保存的地图选择（失败不影响界面构建）。"""
        try:
            mid = str(self.key_config.get("fullmap_map_id") or "").strip()
            combo = getattr(self, "map_pick_combo", None)
            if not mid or combo is None:
                return
            display = mid
            for m, d, _ in self._load_map_lib():
                if m == mid:
                    display = d
                    break
            combo.blockSignals(True)
            combo.clear()
            combo.addItem(display, mid)
            combo.blockSignals(False)
        except Exception:
            pass

    # ---------------------- 巡路平台 / 绳子多选（全图巡路） ---------------------- #
    def _platform_whitelist_map(self) -> dict:
        """读取 {map_id: [pid...]} 勾选表；非法值按空处理。"""
        raw = self.key_config.get("fullmap_platform_whitelist")
        return dict(raw) if isinstance(raw, dict) else {}

    def _ladder_whitelist_map(self) -> dict:
        """读取 {map_id: [lid...]} 勾选绳梯表；非法值按空处理。"""
        raw = self.key_config.get("fullmap_ladder_whitelist")
        return dict(raw) if isinstance(raw, dict) else {}

    def _current_map_id(self) -> str:
        return str(self.key_config.get("fullmap_map_id") or "").strip()

    def _current_platform_whitelist(self) -> list:
        """当前地图被勾选的平台 pid 列表；空 = 全图巡路。"""
        mid = self._current_map_id()
        if not mid:
            return []
        out = []
        for value in (self._platform_whitelist_map().get(mid) or []):
            try:
                out.append(int(value))
            except (TypeError, ValueError):
                continue
        return out

    def _current_ladder_whitelist(self) -> list:
        """当前地图被勾选的绳/梯 lid 列表；空 = 不限绳梯。"""
        mid = self._current_map_id()
        if not mid:
            return []
        out = []
        for value in (self._ladder_whitelist_map().get(mid) or []):
            try:
                out.append(int(value))
            except (TypeError, ValueError):
                continue
        return out

    def _refresh_platform_filter(self) -> None:
        """按当前地图重建「巡路平台/绳」列表（平台 P + 绳 R / 梯 L），恢复勾选并校验闭环。"""
        self._refresh_blacklist_filter()
        combo = getattr(self, "platform_filter_combo", None)
        if combo is None:
            return
        mid = self._current_map_id()
        graph = self._load_platform_graph(mid) if mid else None
        saved_p = set(self._current_platform_whitelist())
        saved_l = set(self._current_ladder_whitelist())
        model = combo.model()
        combo.blockSignals(True)
        model.clear()
        head = QStandardItem("全选 / 全不选")
        head.setData(-1, Qt.UserRole)
        head.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
        head.setCheckState(Qt.Unchecked)
        model.appendRow(head)
        has_life = bool(getattr(graph, "has_life_data", False)) if graph is not None else False
        pids = sorted(int(p) for p in graph.nodes) if graph is not None else []
        for pid in pids:
            node = graph.nodes[pid]
            if has_life:
                sc = int(getattr(node, "spawn_count", 0) or 0)
                sp_tag = (" [有怪×%d]" % sc) if sc > 0 else " [无怪]"
            else:
                sc = -1
                sp_tag = " [未知]"
            item = QStandardItem("P%d%s   x%d~%d   y%d" % (
                pid, sp_tag, int(node.x_min), int(node.x_max), int(node.y)))
            if sc > 0:
                item.setForeground(QBrush(QColor("#3fb950")))
            elif sc == 0:
                item.setForeground(QBrush(QColor("#8b949e")))
            item.setData("platform:%d" % pid, Qt.UserRole)
            item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if pid in saved_p else Qt.Unchecked)
            model.appendRow(item)
        ladders = []
        if graph is not None:
            ladders = sorted(getattr(graph, "ladders", None) or [],
                             key=lambda ld: int(getattr(ld, "id", 0) or 0))
        for ld in ladders:
            try:
                lid = int(getattr(ld, "id", 0) or 0)
                lx = int(round(float(getattr(ld, "x", 0.0))))
                ly1 = int(round(float(getattr(ld, "y1", 0.0))))
                ly2 = int(round(float(getattr(ld, "y2", 0.0))))
            except (TypeError, ValueError):
                continue
            is_lad = bool(getattr(ld, "is_ladder", False))
            item = QStandardItem("%s%d   %s x%d y%d~%d" % (
                "L" if is_lad else "R", lid, "梯" if is_lad else "绳", lx, ly1, ly2))
            item.setData("ladder:%d" % lid, Qt.UserRole)
            item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if lid in saved_l else Qt.Unchecked)
            model.appendRow(item)
        combo.setCurrentIndex(-1)
        combo.blockSignals(False)
        self._sync_platform_filter_head()
        self._update_platform_filter_text()
        self._update_patrol_loop_status(graph)

    def _sync_platform_filter_head(self) -> None:
        """首行「全选 / 全不选」勾选态跟随下方平台/绳项（部分勾选=半选）。"""
        combo = getattr(self, "platform_filter_combo", None)
        if combo is None:
            return
        model = combo.model()
        total, checked = self._platform_filter_counts()
        head = model.item(0)
        if head is None:
            return
        head.setCheckState(
            Qt.Checked if total and checked >= total
            else Qt.PartiallyChecked if checked
            else Qt.Unchecked)

    def _platform_filter_counts(self) -> tuple:
        combo = getattr(self, "platform_filter_combo", None)
        if combo is None:
            return 0, 0
        model = combo.model()
        total = max(0, model.rowCount() - 1)
        checked = sum(1 for r in range(1, model.rowCount())
                      if model.item(r) is not None
                      and model.item(r).checkState() == Qt.Checked)
        return total, checked

    def _platform_filter_split_counts(self) -> tuple:
        """返回 (总平台, 已选平台, 总绳梯, 已选绳梯)。"""
        combo = getattr(self, "platform_filter_combo", None)
        if combo is None:
            return 0, 0, 0, 0
        model = combo.model()
        tp = cp = tl = cl = 0
        for r in range(1, model.rowCount()):
            item = model.item(r)
            if item is None:
                continue
            tag = str(item.data(Qt.UserRole) or "")
            is_chk = item.checkState() == Qt.Checked
            if tag.startswith("ladder:"):
                tl += 1
                if is_chk:
                    cl += 1
            else:
                tp += 1
                if is_chk:
                    cp += 1
        return tp, cp, tl, cl

    def _update_platform_filter_text(self) -> None:
        combo = getattr(self, "platform_filter_combo", None)
        if combo is None:
            return
        tp, cp, tl, cl = self._platform_filter_split_counts()
        total = tp + tl
        checked = cp + cl
        if total <= 0:
            text = "无平台（先选地图）"
        elif checked <= 0:
            text = "全图（%d 平台 / %d 绳）" % (tp, tl)
        elif checked >= total:
            text = "全部（%d 平台 / %d 绳）" % (tp, tl)
        else:
            parts = []
            if cp:
                parts.append("%d 平台" % cp)
            if cl:
                parts.append("%d 绳" % cl)
            text = "已选 " + " + ".join(parts)
        combo.lineEdit().setText(text)

    def _update_patrol_loop_status(self, graph=None) -> None:
        """校验当前勾选的平台与绳子是否可走通闭环，并在界面提示。"""
        label = getattr(self, "patrol_loop_status_label", None)
        if label is None:
            return
        mid = self._current_map_id()
        if not mid:
            label.setText("未选地图")
            label.setStyleSheet("color: #8b949e; font-size: 12px;")
            return
        if graph is None:
            graph = self._load_platform_graph(mid)
        if graph is None:
            label.setText("拓扑未加载")
            label.setStyleSheet("color: #8b949e; font-size: 12px;")
            return
        picked_p = self._current_platform_whitelist()
        picked_l = self._current_ladder_whitelist()
        if not picked_p and not picked_l:
            label.setText("全图巡路（未限制）")
            label.setToolTip("未勾选特定平台或绳子，默认按全图拓扑巡路。")
            label.setStyleSheet("color: #8b949e; font-size: 12px;")
            return
        allow_jg = (bool(self.fullmap_jump_grab_check.isChecked())
                    if hasattr(self, "fullmap_jump_grab_check")
                    else bool(self.key_config.get("fullmap_enable_jump_grab", True)))
        allow_rj = (bool(self.fullmap_rope_jump_check.isChecked())
                    if hasattr(self, "fullmap_rope_jump_check")
                    else bool(self.key_config.get("fullmap_enable_rope_jump", True)))
        allow_ld = (bool(self.fullmap_long_drop_check.isChecked())
                    if hasattr(self, "fullmap_long_drop_check")
                    else bool(self.key_config.get("fullmap_enable_long_drop", True)))
        blk = self._current_blacklist()
        blk_lids = sorted({int(v) for v in (blk.get("ladders") or ())})
        eff_graph = graph
        try:
            disallowed = set()
            if not allow_jg:
                disallowed.add("JUMP_GRAB")
            if not allow_rj:
                disallowed.update(("JUMP_ROPE_LEFT", "JUMP_ROPE_RIGHT"))
            if not allow_ld:
                disallowed.update(("JUMP_LEFT_LONG_DROP", "JUMP_RIGHT_LONG_DROP"))
            if disallowed or blk_lids:
                blk_set = set(blk_lids)
                new_edges = [
                    e for e in getattr(graph, "edges", ())
                    if str(getattr(e, "action", "")) not in disallowed
                    and (getattr(e, "ladder_id", None) is None
                         or int(getattr(e, "ladder_id")) not in blk_set)
                    and (getattr(e, "target_ladder_id", None) is None
                         or int(getattr(e, "target_ladder_id")) not in blk_set)
                ]
                new_ladders = [
                    ld for ld in getattr(graph, "ladders", ())
                    if int(getattr(ld, "id", -1)) not in blk_set
                ]
                eff_graph = type(graph)(
                    str(getattr(graph, "map_id", "") or ""),
                    dict(graph.nodes),
                    new_ladders,
                    new_edges,
                    portals=list(getattr(graph, "portals", ())),
                )
        except Exception:
            eff_graph = graph
        try:
            res = eff_graph.check_closed_loop(picked_p, picked_l)
        except Exception as exc:
            label.setText("闭环校验失败")
            label.setToolTip(str(exc))
            label.setStyleSheet("color: #d29922; font-size: 12px;")
            return
        if res.get("ok"):
            label.setText("可以闭环")
            label.setToolTip("所选平台与绳子互通，可构成闭环巡路。")
            label.setStyleSheet("color: #3fb950; font-weight: bold; font-size: 12px;")
        else:
            reason = str(res.get("reason") or "巡路无法闭环")
            label.setText("巡路无法闭环")
            label.setToolTip(reason)
            label.setStyleSheet("color: #f85149; font-weight: bold; font-size: 12px;")
        sig = (mid, tuple(picked_p), tuple(picked_l), tuple(blk_lids),
               (allow_jg, allow_rj, allow_ld), bool(res.get("ok")))
        if sig != getattr(self, "_patrol_loop_logged_sig", None):
            self._patrol_loop_logged_sig = sig
            self._log_script("[全图·闭环校验] %s（平台=%s 绳=%s）" % (
                "可以闭环" if res.get("ok") else str(res.get("reason") or "巡路无法闭环"),
                ",".join("P%d" % p for p in picked_p) or "全部",
                ",".join("R%d" % l for l in picked_l) or "全部"))

    def _on_platform_filter_row(self, row: int) -> None:
        """列表点选一行：切勾选（第 0 行是全选 / 全不选），并即时落盘与校验闭环。"""
        combo = getattr(self, "platform_filter_combo", None)
        if combo is None:
            return
        model = combo.model()
        item = model.item(row)
        if item is None:
            return
        if row == 0:
            total, checked = self._platform_filter_counts()
            want = (Qt.Unchecked if total and checked >= total else Qt.Checked)
            for r in range(1, model.rowCount()):
                if model.item(r) is not None:
                    model.item(r).setCheckState(want)
        else:
            item.setCheckState(Qt.Unchecked
                               if item.checkState() == Qt.Checked
                               else Qt.Checked)
        self._sync_platform_filter_head()
        self._update_platform_filter_text()
        self._save_platform_whitelist()
        self._update_patrol_loop_status()

    def _save_platform_whitelist(self) -> None:
        """把当前勾选的平台与绳梯写进 key_config（全选/全不勾都按全图处理）。"""
        combo = getattr(self, "platform_filter_combo", None)
        mid = self._current_map_id()
        if combo is None or not mid:
            return
        model = combo.model()
        tp, _cp, tl, _cl = self._platform_filter_split_counts()
        if tp + tl <= 0:
            return
        picked_p = []
        picked_l = []
        for r in range(1, model.rowCount()):
            item = model.item(r)
            if item is None or item.checkState() != Qt.Checked:
                continue
            tag = str(item.data(Qt.UserRole) or "")
            try:
                if tag.startswith("ladder:"):
                    picked_l.append(int(tag.split(":", 1)[1]))
                elif tag.startswith("platform:"):
                    picked_p.append(int(tag.split(":", 1)[1]))
                else:
                    picked_p.append(int(item.data(Qt.UserRole)))
            except (TypeError, ValueError):
                continue
        wl_p = self._platform_whitelist_map()
        wl_l = self._ladder_whitelist_map()
        if 0 < len(picked_p) < tp:
            wl_p[mid] = sorted(set(picked_p))
        else:
            wl_p.pop(mid, None)
        if 0 < len(picked_l) < tl:
            wl_l[mid] = sorted(set(picked_l))
        else:
            wl_l.pop(mid, None)
        self.key_config["fullmap_platform_whitelist"] = wl_p
        self.key_config["fullmap_ladder_whitelist"] = wl_l
        self._save_key_config_now()

    # ---------------------- 拉黑平台 / 绳子（全图巡路） ---------------------- #
    def _blacklist_map(self) -> dict:
        """读取 {map_id: {"platforms": [...], "ladders": [...]}} 拉黑表；非法值按空处理。"""
        raw = self.key_config.get("fullmap_platform_blacklist")
        return dict(raw) if isinstance(raw, dict) else {}

    def _current_blacklist(self) -> dict:
        """当前地图拉黑项 {"platforms": [...], "ladders": [...]}；空列表 = 不拉黑。"""
        mid = self._current_map_id()
        ent = (self._blacklist_map().get(mid) if mid else None) or {}
        out = {"platforms": [], "ladders": []}
        if isinstance(ent, dict):
            for key in ("platforms", "ladders"):
                for value in (ent.get(key) or []):
                    try:
                        out[key].append(int(value))
                    except (TypeError, ValueError):
                        continue
        out["platforms"] = sorted(set(out["platforms"]))
        out["ladders"] = sorted(set(out["ladders"]))
        return out

    def _refresh_blacklist_filter(self) -> None:
        """按当前地图重建「拉黑平台」列表（平台 P 编号 + 绳 R / 梯 L 编号），恢复已勾选。"""
        combo = getattr(self, "blacklist_filter_combo", None)
        if combo is None:
            return
        mid = self._current_map_id()
        graph = self._load_platform_graph(mid) if mid else None
        saved = self._current_blacklist()
        saved_p = set(saved["platforms"])
        saved_l = set(saved["ladders"])
        model = combo.model()
        combo.blockSignals(True)
        model.clear()
        head = QStandardItem("全选 / 全不选")
        head.setData(-1, Qt.UserRole)
        head.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
        head.setCheckState(Qt.Unchecked)
        model.appendRow(head)
        has_life = bool(getattr(graph, "has_life_data", False)) if graph is not None else False
        pids = sorted(int(p) for p in graph.nodes) if graph is not None else []
        for pid in pids:
            node = graph.nodes[pid]
            if has_life:
                sc = int(getattr(node, "spawn_count", 0) or 0)
                sp_tag = (" [有怪×%d]" % sc) if sc > 0 else " [无怪]"
            else:
                sc = -1
                sp_tag = " [未知]"
            item = QStandardItem("P%d%s   x%d~%d   y%d" % (
                pid, sp_tag, int(node.x_min), int(node.x_max), int(node.y)))
            if sc > 0:
                item.setForeground(QBrush(QColor("#3fb950")))
            elif sc == 0:
                item.setForeground(QBrush(QColor("#8b949e")))
            item.setData("platform:%d" % pid, Qt.UserRole)
            item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if pid in saved_p else Qt.Unchecked)
            model.appendRow(item)
        ladders = []
        if graph is not None:
            ladders = sorted(getattr(graph, "ladders", None) or [],
                             key=lambda ld: int(getattr(ld, "id", 0) or 0))
        for ld in ladders:
            try:
                lid = int(getattr(ld, "id", 0) or 0)
                lx = int(round(float(getattr(ld, "x", 0.0))))
                ly1 = int(round(float(getattr(ld, "y1", 0.0))))
                ly2 = int(round(float(getattr(ld, "y2", 0.0))))
            except (TypeError, ValueError):
                continue
            is_lad = bool(getattr(ld, "is_ladder", False))
            item = QStandardItem("%s%d   %s x%d y%d~%d" % (
                "L" if is_lad else "R", lid, "梯" if is_lad else "绳", lx, ly1, ly2))
            item.setData("ladder:%d" % lid, Qt.UserRole)
            item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if lid in saved_l else Qt.Unchecked)
            model.appendRow(item)
        combo.setCurrentIndex(-1)
        combo.blockSignals(False)
        self._sync_blacklist_head()
        self._update_blacklist_filter_text()

    def _sync_blacklist_head(self) -> None:
        """首行「全选 / 全不选」勾选态跟随下方项（部分勾选=半选）。"""
        combo = getattr(self, "blacklist_filter_combo", None)
        if combo is None:
            return
        model = combo.model()
        total, checked = self._blacklist_filter_counts()
        head = model.item(0)
        if head is None:
            return
        head.setCheckState(
            Qt.Checked if total and checked >= total
            else Qt.PartiallyChecked if checked
            else Qt.Unchecked)

    def _blacklist_filter_counts(self) -> tuple:
        combo = getattr(self, "blacklist_filter_combo", None)
        if combo is None:
            return 0, 0
        model = combo.model()
        total = max(0, model.rowCount() - 1)
        checked = sum(1 for r in range(1, model.rowCount())
                      if model.item(r) is not None
                      and model.item(r).checkState() == Qt.Checked)
        return total, checked

    def _update_blacklist_filter_text(self) -> None:
        combo = getattr(self, "blacklist_filter_combo", None)
        if combo is None:
            return
        total, checked = self._blacklist_filter_counts()
        if total <= 0:
            text = "无平台/绳子（先选地图）"
        elif checked <= 0:
            text = "未拉黑（全部可用）"
        else:
            text = "已拉黑 %d/%d 项" % (checked, total)
        combo.lineEdit().setText(text)

    def _on_blacklist_filter_row(self, row: int) -> None:
        """列表点选一行：切勾选（第 0 行是全选 / 全不选），并即时落盘。"""
        combo = getattr(self, "blacklist_filter_combo", None)
        if combo is None:
            return
        model = combo.model()
        item = model.item(row)
        if item is None:
            return
        if row == 0:
            total, checked = self._blacklist_filter_counts()
            want = (Qt.Unchecked if total and checked >= total else Qt.Checked)
            for r in range(1, model.rowCount()):
                if model.item(r) is not None:
                    model.item(r).setCheckState(want)
        else:
            item.setCheckState(Qt.Unchecked
                               if item.checkState() == Qt.Checked
                               else Qt.Checked)
        self._sync_blacklist_head()
        self._update_blacklist_filter_text()
        self._save_blacklist()

    def _save_blacklist(self) -> None:
        """把当前拉黑勾选写进 key_config（空则移除该图条目）。"""
        combo = getattr(self, "blacklist_filter_combo", None)
        mid = self._current_map_id()
        if combo is None or not mid:
            return
        model = combo.model()
        total, _checked = self._blacklist_filter_counts()
        if total <= 0:
            return
        pids, lids = [], []
        for r in range(1, model.rowCount()):
            item = model.item(r)
            if item is None or item.checkState() != Qt.Checked:
                continue
            tag = str(item.data(Qt.UserRole) or "")
            kind, _, sid = tag.partition(":")
            if kind == "platform":
                try:
                    pids.append(int(sid))
                except (TypeError, ValueError):
                    continue
            elif kind == "ladder":
                try:
                    lids.append(int(sid))
                except (TypeError, ValueError):
                    continue
        table = self._blacklist_map()
        if pids or lids:
            table[mid] = {"platforms": sorted(set(pids)),
                          "ladders": sorted(set(lids))}
        else:
            table.pop(mid, None)
        self.key_config["fullmap_platform_blacklist"] = table
        self._save_key_config_now()
        try:
            self._update_patrol_loop_status()
        except Exception:
            pass

    # ---------------------- 按键 / 攻击范围配置 ------------------------ #
