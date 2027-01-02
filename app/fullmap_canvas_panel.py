# -*- coding: utf-8 -*-
"""全图巡路 · 画布视图面板（参考底图 + 当前窗口 + 黄点）。

有参考图（整幅小地图美术，离线拼好的）时：画参考图当底图，蓝框标出当前
小地图窗口正在看的那一段，黄点是角色在整张图上的位置——底图是同一手绘
美术，窗口/黄点与它一一对应。

没有参考图时退回累积缓冲：把自动框（画布小图）按 CanvasStitcher 的累积
偏移贴到一张大缓冲上，形成随探索逐渐扩展的拼接图。

要点：
- 贴图使用 fullmap_scroll.prepare_terrain 的不透明地形掩膜，
  动态标记（黄点/角色图标/怪物）不会残影进累积画布。
- 黄点只画在显示层（QPainter），从不写入 numpy 缓冲。
- 换图/画布框变化由宿主调用 reset() 清空重建。
- feed() 由宿主在定位主流程（UI 线程）每帧调用，内部 5Hz 限频重绘。
- 不再绘制地图 JSON 拓扑（手绘美术与 foothold 几何不同源，位置对不上）。
"""

import math
import os
import sys
import time

import cv2
import numpy as np

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QCheckBox, QLabel, QSizePolicy, QVBoxLayout, QWidget

# 缓冲初始尺寸与画布坐标原点（canvas (0,0) 对应缓冲中心）
_BUF_INIT = 1600
_PAD_STEP = 512          # 越界时单次扩张的像素
_FEED_MIN_INTERVAL = 0.2  # 贴图/重绘限频（5Hz）
_VIEW_W = 440             # 显示层目标宽度
_VIEW_H = 340

_fs_mod = None

# 平台拓扑叠加层配色：平台线/P编号、当前所在平台、无怪平台、梯子、绳、刷怪点、实时怪
_COL_PLATFORM = QColor(126, 231, 135)
_COL_PLATFORM_EMPTY = QColor(110, 118, 129)
_COL_PLATFORM_CUR = QColor(255, 255, 255)
_COL_LADDER = QColor(88, 166, 255)
_COL_ROPE = QColor(210, 168, 255)
_COL_SPAWN_DOT = QColor(185, 130, 255, 195)
_COL_LIVE_MOB = QColor(255, 72, 72)


def _terrain_pair(crop_rgb):
    """prepare_terrain(crop) → (gray, mask)；mask=不透明地形掩膜。"""
    global _fs_mod
    if _fs_mod is None:
        ex_dir = os.path.normpath(
            os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "..", "examples"))
        if ex_dir not in sys.path:
            sys.path.insert(0, ex_dir)
        import fullmap_scroll as _fs_mod  # noqa: F811
    return _fs_mod.prepare_terrain(np.ascontiguousarray(crop_rgb),
                                   color_order="RGB")


class FullmapCanvasPanel(QWidget):
    """「画布视图」停靠面板：参考底图（或累积拼接）+ 窗口框 + 黄点 + 拓扑/怪物叠加。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._buf = np.zeros((_BUF_INIT, _BUF_INIT, 3), dtype=np.uint8)
        self._origin = (_BUF_INIT // 2, _BUF_INIT // 2)   # canvas(0,0)→buf(x,y)
        self._used = None        # [minx, miny, maxx, maxy]（buf 坐标）
        self._win_rect = None    # 当前小地图窗口（canvas 坐标，x/y/w/h）
        self._win_img = None     # 当前窗口的原始底图（无参考图时视口直出）
        self._ref_img = None     # 整幅参考小地图美术（RGB，面板像素）
        self._ref_box = None     # 构建参考图时的小地图框尺寸 (w, h)
        self._ref_origin = (0.0, 0.0)  # 参考图(0,0) 相对 canvas 面板原点的偏移
        self._last_draw_at = 0.0
        self._last_paste_at = 0.0
        self._status = "等待全图巡路定位…"
        self._dot_canvas = None  # 黄点画布坐标 (x, y) 或 None
        self._map_visible = True     # 底图开关：默认画参考底图/拼接底图
        # 平台拓扑叠加（canvas 面板坐标，由宿主从 PlatformGraph 世界坐标换算）：
        # 画平台线 + P 编号，当前所在平台高亮
        self._topo = None
        self._topo_visible = True
        self._mobs_visible = True      # 静态刷怪点 + 实时 YOLO 怪点叠加开关
        self._cur_pid = None
        self._patrol_path = []         # 当前规划路径的平台 id 序列
        self._patrol_target_pid = None # 当前巡路目标平台 id
        self._patrol_action = ""       # 当前动作说明（可选）
        self._live_mobs = []           # 实时 YOLO 怪点 [(wx, wy, pid), ...]（世界坐标）

        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(4)
        # 参考底图开关：默认开（参考图就是整幅小地图美术，画的是真图不是拼接马赛克）
        self.map_check = QCheckBox("参考底图（默认开）")
        self.map_check.setChecked(True)
        self.map_check.setStyleSheet("QCheckBox{color:#c9d1d9;}")
        self.map_check.toggled.connect(self._on_map_toggled)
        lay.addWidget(self.map_check)
        # 平台 P 编号叠加开关：默认开（在图上画出每个平台的位置 + P编号）
        self.topo_check = QCheckBox("平台 P 编号（默认开）")
        self.topo_check.setChecked(True)
        self.topo_check.setStyleSheet("QCheckBox{color:#c9d1d9;}")
        self.topo_check.toggled.connect(self._on_topo_toggled)
        lay.addWidget(self.topo_check)
        # 怪物/刷怪点叠加开关：默认开（浅紫空心圈=静态刷怪点，红点=实时 YOLO 识别怪）
        self.mobs_check = QCheckBox("怪物/刷怪点（默认开）")
        self.mobs_check.setChecked(True)
        self.mobs_check.setStyleSheet("QCheckBox{color:#c9d1d9;}")
        self.mobs_check.toggled.connect(self._on_mobs_toggled)
        lay.addWidget(self.mobs_check)
        self.view_label = QLabel("画布尚未开始累积（进入全图巡路后自动构建）")
        self.view_label.setAlignment(Qt.AlignCenter)
        self.view_label.setMinimumSize(320, 220)
        self.view_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.view_label.setStyleSheet(
            "QLabel{background:#101010;color:#666;}")
        lay.addWidget(self.view_label, 1)
        self.info_label = QLabel(self._status)
        self.info_label.setStyleSheet(
            "QLabel{color:#8ab4f8;font-family:Consolas;}")
        lay.addWidget(self.info_label)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._redraw()

    # ------------------------------------------------------------------ #
    def reset(self) -> None:
        """换图/画布框变化：清空累积缓冲。"""
        self._buf = np.zeros((_BUF_INIT, _BUF_INIT, 3), dtype=np.uint8)
        self._origin = (_BUF_INIT // 2, _BUF_INIT // 2)
        self._used = None
        self._win_rect = None    # 当前小地图窗口在 canvas 坐标里的矩形
        self._win_img = None
        self._dot_canvas = None
        self._cur_pid = None
        self._patrol_path = []
        self._patrol_target_pid = None
        self._patrol_action = ""
        self._live_mobs = []
        self._status = "画布已重置（换图/框变化）"
        self.info_label.setText(self._status)
        self.view_label.setPixmap(QPixmap())
        self.view_label.setText("画布尚未开始累积（进入全图巡路后自动构建）")

    # ------------------------------------------------------------------ #
    def _on_map_toggled(self, checked) -> None:
        """底图开关：关闭时只画窗口矩形 + 黄点，背景用纯色。"""
        self._map_visible = bool(checked)
        self._redraw()

    def _on_topo_toggled(self, checked) -> None:
        """平台 P 编号叠加开关。"""
        self._topo_visible = bool(checked)
        self._redraw()

    def _on_mobs_toggled(self, checked) -> None:
        """静态刷怪点与实时 YOLO 怪物叠加开关。"""
        self._mobs_visible = bool(checked)
        self._redraw()

    def set_topology(self, payload) -> None:
        """宿主注入平台拓扑（坐标已是 canvas 面板坐标）；None 表示清空。

        payload 结构：
            {"map_id": str,
             "has_life_data": bool,
             "coord_meta": {"cx", "cy", "k"},
             "nodes": [{"id", "x_min", "x_max", "y", "lines", "spawn_count", "spawn_points"}],
             "ladders": [{"x", "y1", "y2", "is_ladder"}]}
        """
        self._topo = payload or None
        self._redraw()

    def set_patrol_path(self, path_pids=None, target_pid=None,
                        action: str = "", live_mobs=None) -> None:
        """宿主注入当前规划的巡路路径（平台 id 序列）、目标平台 id 及实时 YOLO 世界怪点。"""
        new_path = []
        for pid in (path_pids or ()):
            try:
                new_path.append(int(pid))
            except (TypeError, ValueError):
                continue
        try:
            new_target = None if target_pid is None else int(target_pid)
        except (TypeError, ValueError):
            new_target = None
        new_action = str(action or "")
        new_mobs = self._live_mobs if live_mobs is None else []
        if live_mobs is not None:
            for item in (live_mobs or ())[:40]:
                try:
                    wx = round(float(item[0]), 1)
                    wy = round(float(item[1]), 1)
                    mpid = int(item[2]) if len(item) >= 3 and item[2] is not None else None
                    new_mobs.append((wx, wy, mpid))
                except (TypeError, ValueError, IndexError):
                    continue
        if (new_path == self._patrol_path
                and new_target == self._patrol_target_pid
                and new_action == self._patrol_action
                and new_mobs == self._live_mobs):
            return
        self._patrol_path = new_path
        self._patrol_target_pid = new_target
        self._patrol_action = new_action
        self._live_mobs = new_mobs
        self._redraw()

    def set_reference(self, img_rgb, box_size=None, origin=None) -> None:
        """宿主注入整幅参考小地图美术（RGB，面板像素）；None 表示回到累积缓冲。

        坐标口径：窗口矩形与黄点都是 **canvas 面板坐标**（0 = canvas 左边界），
        参考图左边界比 canvas 左边界多出手绘延伸，所以绘制时统一加上
        origin（参考图 (0,0) 相对 canvas 原点的偏移）换算成参考图坐标。
        box_size 是构建参考图时的小地图框尺寸，与实际框对不上（改过分辨率）
        时参考图作废，退回累积缓冲。
        """
        self._ref_img = (None if img_rgb is None
                         else np.ascontiguousarray(img_rgb))
        try:
            self._ref_box = (None if not box_size
                             else (int(box_size[0]), int(box_size[1])))
        except (TypeError, ValueError, IndexError):
            self._ref_box = None
        if origin is not None:
            try:
                self._ref_origin = (float(origin[0]), float(origin[1]))
            except (TypeError, ValueError, IndexError):
                self._ref_origin = (0.0, 0.0)
        else:
            self._ref_origin = (0.0, 0.0)
        self._redraw()

    def _ref_ok(self) -> bool:
        """参考图是否可用于当前帧（宽高都要对得上，否则窗口矩形会错位）。"""
        if self._ref_img is None:
            return False
        if self._ref_box is None or self._win_rect is None:
            return True
        return (abs(float(self._win_rect[2]) - float(self._ref_box[0])) <= 2.0
                and abs(float(self._win_rect[3]) - float(self._ref_box[1])) <= 2.0)

    # ------------------------------------------------------------------ #
    def feed(self, frame, box, scroll_off, canvas_pos, conf,
             world_pos=None, platform_id=None, on_rope=False,
             reason="") -> None:
        """宿主每帧注入：box=自动框(x,y,w,h)，scroll_off=窗口绝对偏移（canvas 面板坐标），
        canvas_pos=黄点在 canvas 面板坐标里的位置。

        frame 为 RGB；box 为 None 表示当前无自动框（只更新黄点显示）。
        world_pos/platform_id/on_rope/reason 只用于底部状态行显示。
        """
        now = time.monotonic()
        if box is not None and scroll_off is not None and frame is not None:
            try:
                x, y, w, h = (int(v) for v in box)
                sox, soy = float(scroll_off[0]), float(scroll_off[1])
                fh, fw = frame.shape[:2]
                if math.isfinite(sox) and math.isfinite(soy) and w > 0 and h > 0 and fw > 0 and fh > 0:
                    cx0 = max(0, min(x, fw))
                    cy0 = max(0, min(y, fh))
                    cx1 = max(cx0, min(x + w, fw))
                    cy1 = max(cy0, min(y + h, fh))
                    crop = frame[cy0:cy1, cx0:cx1]
                    cw_c, ch_c = cx1 - cx0, cy1 - cy0
                    if crop.size and cw_c > 0 and ch_c > 0:
                        # 先记录当前小地图窗口尺寸，再用 _ref_ok() 判定参考图是否匹配
                        self._win_rect = (sox, soy, int(cw_c), int(ch_c))
                        # 有参考图时不再累积拼接：参考图本身就是整幅美术，再叠历史帧
                        # 只会把重影糊上去（偏移有亚像素误差时尤其明显）。
                        _has_ref = self._ref_ok()
                        if not _has_ref:
                            self._paste(crop, (sox, soy), now)
                        # 仅无参考图且临近重绘节拍时缓存原始窗口图，省掉 60Hz 无效整块 copy
                        if not _has_ref and (self._win_img is None or now - self._last_draw_at >= _FEED_MIN_INTERVAL):
                            self._win_img = crop.copy()
            except Exception:
                pass
        _new_dot = None
        if canvas_pos:
            try:
                dx, dy = float(canvas_pos[0]), float(canvas_pos[1])
                if math.isfinite(dx) and math.isfinite(dy):
                    _new_dot = (dx, dy)
            except (TypeError, ValueError, IndexError):
                _new_dot = None
        self._dot_canvas = _new_dot
        # 仅画布面板可见时刷新状态行与重绘，切到其他标签页时避免无意义 Qt 渲染
        self._cur_pid = platform_id
        if now - self._last_draw_at >= _FEED_MIN_INTERVAL:
            self._last_draw_at = now
            if self.isVisible():
                self._update_status(conf, world_pos, platform_id, on_rope, reason)
                self._redraw()

    # ------------------------------------------------------------------ #
    def _paste(self, crop_rgb, scroll_off, now) -> None:
        """把当前视口贴进累积缓冲（掩膜混合，动态标记不残影）。"""
        if now - self._last_paste_at < _FEED_MIN_INTERVAL:
            return
        self._last_paste_at = now
        try:
            _, mask = _terrain_pair(crop_rgb)
        except Exception:
            mask = None
        h, w = crop_rgb.shape[:2]
        px = self._origin[0] + int(round(float(scroll_off[0])))
        py = self._origin[1] + int(round(float(scroll_off[1])))
        if not self._ensure_room(px, py, w, h):
            return
        # 扩张后 origin 平移，必须用新 origin 重算贴图位置
        px = self._origin[0] + int(round(float(scroll_off[0])))
        py = self._origin[1] + int(round(float(scroll_off[1])))
        region = self._buf[py:py + h, px:px + w]
        if mask is not None:
            m3 = (mask.astype(np.float32) / 255.0)[..., None]
            blended = crop_rgb.astype(np.float32) * m3 \
                + region.astype(np.float32) * (1.0 - m3)
            self._buf[py:py + h, px:px + w] = blended.astype(np.uint8)
        else:
            self._buf[py:py + h, px:px + w] = crop_rgb
        self._grow_used(px, py, w, h)

    def _ensure_room(self, px, py, w, h) -> bool:
        """缓冲不够时向四周扩张；返回贴图是否最终可行。"""
        need = False
        pad_l = pad_t = pad_r = pad_b = 0
        if px < 0:
            pad_l = -px + _PAD_STEP
        if py < 0:
            pad_t = -py + _PAD_STEP
        if px + w > self._buf.shape[1]:
            pad_r = px + w - self._buf.shape[1] + _PAD_STEP
        if py + h > self._buf.shape[0]:
            pad_b = py + h - self._buf.shape[0] + _PAD_STEP
        if pad_l or pad_t or pad_r or pad_b:
            need = True
        if not need:
            return True
        oh, ow = self._buf.shape[:2]
        nw, nh = ow + pad_l + pad_r, oh + pad_t + pad_b
        if nw * nh * 3 > 64 * 1024 * 1024:   # 64MB 上限，防异常跑飞
            return False
        nb = np.zeros((nh, nw, 3), dtype=np.uint8)
        nb[pad_t:pad_t + oh, pad_l:pad_l + ow] = self._buf
        self._buf = nb
        self._origin = (self._origin[0] + pad_l, self._origin[1] + pad_t)
        if self._used is not None:
            self._used = [self._used[0] + pad_l, self._used[1] + pad_t,
                          self._used[2] + pad_l, self._used[3] + pad_t]
        return True

    def _grow_used(self, px, py, w, h) -> None:
        if self._used is None:
            self._used = [px, py, px + w, py + h]
        else:
            u = self._used
            u[0] = min(u[0], px)
            u[1] = min(u[1], py)
            u[2] = max(u[2], px + w)
            u[3] = max(u[3], py + h)

    # ------------------------------------------------------------------ #
    def _update_status(self, conf, world_pos, platform_id, on_rope, reason):
        parts = []
        if self._dot_canvas is not None:
            parts.append(f"canvas=({self._dot_canvas[0]:.1f},"
                         f"{self._dot_canvas[1]:.1f})")
        else:
            parts.append(f"canvas=丢失({reason or '-'})")
        if world_pos:
            parts.append(f"world=({world_pos[0]:.0f},{world_pos[1]:.0f})")
        if platform_id is not None:
            parts.append(f"plat=P{platform_id}")
        if on_rope:
            parts.append("绳上")
        parts.append(f"conf={conf:.2f}")
        self.info_label.setText("  ".join(parts))

    def _redraw(self) -> None:
        """显示层：底图缩放到面板尺寸 → 以视图坐标画窗口矩形与黄点。

        有参考图（整幅小地图美术）时视口就是整幅图：窗口矩形标出「当前小地图
        看的是哪一段」，黄点落在窗口里的正确位置——小地图不动时画面完全不动，
        小地图滚动时窗口矩形跟着平移。没有参考图才退回旧的累积缓冲视口。
        """
        ref = self._ref_img if self._ref_ok() else None
        has_topo_overlay = bool(self._topo) and (
            self._topo_visible
            or self._mobs_visible
            or bool(self._patrol_path)
            or self._patrol_target_pid is not None
        )
        if (ref is None and self._used is None and self._dot_canvas is None
                and self._win_img is None
                and not has_topo_overlay):
            return
        if ref is not None:
            bh, bw = ref.shape[:2]
            x0, y0, x1, y1 = 0, 0, int(bw), int(bh)
            # 参考图视口：canvas 坐标 → 参考图坐标要加上 origin 偏移（bx/by）
            bx, by = self._ref_origin
            win = None
        else:
            # 视口：以「当前小地图窗口」为视口；还没有窗口（未进入巡路）
            # 才退回已用区域或拓扑边界。
            win = None
            if self._win_rect is not None:
                wr = self._win_rect
                win = (self._origin[0] + int(round(wr[0])),
                       self._origin[1] + int(round(wr[1])),
                       int(wr[2]), int(wr[3]))
            if win is not None and self._win_img is not None:
                # 直接渲染 _win_img 时不再按 _buf.shape 裁切视口，避免偏移越界丢帧
                x0, y0 = win[0], win[1]
                x1, y1 = win[0] + win[2], win[1] + win[3]
            else:
                if win is not None:
                    pts = [win[0], win[1], win[0] + win[2], win[1] + win[3]]
                    margin = 0
                else:
                    margin = 24
                    pts = []
                    if self._used is not None:
                        pts += [self._used[0], self._used[1],
                                self._used[2], self._used[3]]
                    if self._dot_canvas is not None:
                        pts += [self._origin[0] + self._dot_canvas[0],
                                self._origin[1] + self._dot_canvas[1]]
                    if not pts and self._topo:
                        for nd in self._topo.get("nodes") or ():
                            try:
                                pts += [self._origin[0] + float(nd["x_min"]),
                                        self._origin[1] + float(nd["y"]),
                                        self._origin[0] + float(nd["x_max"]),
                                        self._origin[1] + float(nd["y"])]
                            except (KeyError, TypeError, ValueError):
                                continue
                if not pts:
                    return
                x0 = max(0, int(min(pts[0::2]) - margin))
                y0 = max(0, int(min(pts[1::2]) - margin))
                x1 = min(self._buf.shape[1], int(max(pts[0::2]) + margin))
                y1 = min(self._buf.shape[0], int(max(pts[1::2]) + margin))
            bx, by = self._origin
        if x1 <= x0 or y1 <= y0:
            return
        bw, bh = x1 - x0, y1 - y0
        # 等比适配（#46）：硬拉满会把长条图纵向放大数倍（树变竖条纹、
        # 平台竖堆成塔）。统一用同一个 scale，居中显示，四周留深色边。
        vw = max(64, int(self.view_label.width()))
        vh = max(64, int(self.view_label.height()))
        scale = min(vw / float(max(1, bw)), vh / float(max(1, bh)))
        dw = max(1, int(round(bw * scale)))
        dh = max(1, int(round(bh * scale)))
        off_x = (vw - dw) // 2
        off_y = (vh - dh) // 2
        view = QImage(vw, vh, QImage.Format_RGB888)
        view.fill(QColor(18, 18, 18))
        p = QPainter(view)
        try:
            p.setRenderHint(QPainter.SmoothPixmapTransform)
            p.setRenderHint(QPainter.Antialiasing)
            if self._map_visible:
                if ref is not None:
                    roi = np.ascontiguousarray(ref)
                elif win is not None and self._win_img is not None:
                    roi = np.ascontiguousarray(self._win_img)
                else:
                    roi = np.ascontiguousarray(self._buf[y0:y1, x0:x1])
                if roi.ndim == 3 and roi.shape[2] == 3 and roi.shape[0] > 0 and roi.shape[1] > 0:
                    img = QImage(roi.data, roi.shape[1], roi.shape[0],
                                 roi.shape[1] * 3, QImage.Format_RGB888).copy()
                    p.drawImage(QRectF(off_x, off_y, dw, dh), img)
            if ref is not None and self._win_rect is not None:
                # 当前小地图窗口：整幅参考图上「正在看的那一段」
                # wr 是 canvas 面板坐标，要加上 origin 才落到参考图坐标上
                wr = self._win_rect
                rx = (float(wr[0]) + bx - x0) * scale + off_x
                ry = (float(wr[1]) + by - y0) * scale + off_y
                rw = max(1.0, float(wr[2]) * scale)
                rh = max(1.0, float(wr[3]) * scale)
                p.setPen(QPen(QColor(90, 200, 255), 1.4))
                p.setBrush(QColor(90, 200, 255, 26))
                p.drawRect(QRectF(rx, ry, rw, rh))
            if has_topo_overlay:
                self._draw_topology(p, x0, y0, scale, off_x, off_y, bx, by)
            if self._dot_canvas is not None:
                dx = (bx + self._dot_canvas[0] - x0) * scale + off_x
                dy = (by + self._dot_canvas[1] - y0) * scale + off_y
                r = max(3.0, 1.8 * scale)
                p.setPen(QPen(QColor(255, 255, 255), 1))
                p.setBrush(QColor(255, 225, 0))
                p.drawEllipse(QPointF(dx, dy), r, r)
                p.setPen(QPen(QColor(255, 225, 0, 180), 1))
                p.setBrush(Qt.NoBrush)
                p.drawEllipse(QPointF(dx, dy), r + 4.0, r + 4.0)
        finally:
            p.end()
        self.view_label.setPixmap(QPixmap.fromImage(view))

    # ------------------------------------------------------------------ #
    def _draw_topology(self, p: QPainter, ox: int, oy: int,
                       scale: float, off_x: int = 0, off_y: int = 0,
                       bx: float = 0.0, by: float = 0.0) -> None:
        """画平台线 + P 编号（payload 坐标是 canvas 面板坐标，+bx/by 落到显示坐标）。

        ox/oy 是视口左上角（参考图视口为 0，缓冲视口为缓冲原点偏移后的裁剪起点）；
        bx/by 是「canvas 面板坐标 → 显示坐标」的平移：参考图模式 = origin，
        缓冲模式 = 缓冲原点。当前所在平台用白色粗线和白字高亮。
        """
        topo = self._topo
        font = QFont("Consolas")
        font.setPixelSize(11)
        p.setFont(font)
        cur_pid = self._cur_pid

        def to_view(x, y):
            return QPointF((float(x) + bx - ox) * scale + off_x,
                           (float(y) + by - oy) * scale + off_y)

        has_life = bool(topo.get("has_life_data", False))
        if self._topo_visible:
            # 1) 梯 / 绳（细竖线，放底层）+ 编号：绳 R<id>（紫）、梯 L<id>（蓝）
            for idx, ld in enumerate(topo.get("ladders") or ()):
                is_lad = bool(ld.get("is_ladder"))
                col = _COL_LADDER if is_lad else _COL_ROPE
                p.setPen(QPen(col, 1.6))
                a = to_view(ld["x"], ld["y1"])
                b = to_view(ld["x"], ld["y2"])
                p.drawLine(a, b)
                try:
                    lid = int(ld.get("id", idx + 1))
                except (TypeError, ValueError):
                    lid = idx + 1
                mid = QPointF(a.x() + 3, (a.y() + b.y()) * 0.5 + 3)
                p.drawText(mid, ("L%d" if is_lad else "R%d") % lid)

            # 2) 平台线（有 foothold 原始折线画折线，否则画水平段；无刷怪点平台灰化显示）
            for nd in topo.get("nodes") or ():
                is_cur = (cur_pid is not None and int(nd["id"]) == int(cur_pid))
                sp_cnt = int(nd.get("spawn_count", 0) or 0)
                is_empty = has_life and sp_cnt <= 0
                if is_cur:
                    pen_col, pen_w = _COL_PLATFORM_CUR, 3.0
                elif is_empty:
                    pen_col, pen_w = _COL_PLATFORM_EMPTY, 1.2
                else:
                    pen_col, pen_w = _COL_PLATFORM, 1.6
                p.setPen(QPen(pen_col, pen_w))
                lines = nd.get("lines") or []
                if lines:
                    for (lx1, ly1, lx2, ly2) in lines:
                        p.drawLine(to_view(lx1, ly1), to_view(lx2, ly2))
                else:
                    p.drawLine(to_view(nd["x_min"], nd["y"]),
                               to_view(nd["x_max"], nd["y"]))

        # 2.5) 静态刷怪点（浅紫空心圈，来自 sakaliliqu/map 的 life.mobs）
        if self._mobs_visible:
            p.setPen(QPen(_COL_SPAWN_DOT, 1.2))
            p.setBrush(Qt.NoBrush)
            for nd in topo.get("nodes") or ():
                for pt in nd.get("spawn_points") or ():
                    try:
                        p.drawEllipse(to_view(pt[0], pt[1]), 2.6, 2.6)
                    except (TypeError, ValueError, IndexError):
                        continue

        # 3) 规划巡路路径叠加（橙色虚线连结途经平台中点 + 目标平台高亮环）
        if self._patrol_path or self._patrol_target_pid is not None:
            node_mid = {}
            for nd in topo.get("nodes") or ():
                try:
                    node_mid[int(nd["id"])] = to_view(
                        0.5 * (nd["x_min"] + nd["x_max"]), nd["y"])
                except (KeyError, TypeError, ValueError):
                    continue
            pts = [node_mid[pid] for pid in self._patrol_path if pid in node_mid]
            if len(pts) >= 2:
                pen_path = QPen(QColor(255, 166, 0, 220), 2.2, Qt.DashLine)
                p.setPen(pen_path)
                for i in range(len(pts) - 1):
                    p.drawLine(pts[i], pts[i + 1])
                p.setBrush(QColor(255, 166, 0, 200))
                for pt in pts[1:-1]:
                    p.drawEllipse(pt, 2.5, 2.5)
            tgt = self._patrol_target_pid
            if tgt is not None and tgt in node_mid:
                tpt = node_mid[tgt]
                p.setPen(QPen(QColor(255, 120, 40), 2.0))
                p.setBrush(Qt.NoBrush)
                p.drawEllipse(tpt, 6.0, 6.0)

        # 3.5) 实时 YOLO 识别怪（鲜红实心圆点 + 细白边，经 SHM patrol_path 通道实时回传）
        if self._mobs_visible and self._live_mobs:
            cm = topo.get("coord_meta") if isinstance(topo.get("coord_meta"), dict) else None
            if cm is not None:
                try:
                    _cx = float(cm.get("cx", 0.0) or 0.0)
                    _cy = float(cm.get("cy", 0.0) or 0.0)
                    _k = float(cm.get("k", 16.0) or 16.0)
                    if _k <= 0:
                        _k = 16.0
                except (TypeError, ValueError):
                    _cx, _cy, _k = 0.0, 0.0, 16.0
                p.setPen(QPen(QColor(255, 255, 255, 220), 0.9))
                p.setBrush(_COL_LIVE_MOB)
                for item in self._live_mobs:
                    try:
                        mx = (float(item[0]) + _cx) / _k
                        my = (float(item[1]) + _cy) / _k
                        pt = to_view(mx, my)
                        p.drawEllipse(QPointF(pt.x(), pt.y() - 2.0), 3.2, 3.2)
                    except (TypeError, ValueError, IndexError):
                        continue

        # 4) P 编号（最后画，压在线上层；含静态刷怪数据时附带怪数 P16·5）
        if self._topo_visible:
            for nd in topo.get("nodes") or ():
                is_cur = (cur_pid is not None and int(nd["id"]) == int(cur_pid))
                sp_cnt = int(nd.get("spawn_count", 0) or 0)
                is_empty = has_life and sp_cnt <= 0
                mid = to_view(0.5 * (nd["x_min"] + nd["x_max"]), nd["y"])
                if is_cur:
                    txt_col = _COL_PLATFORM_CUR
                elif is_empty:
                    txt_col = QColor(150, 158, 168)
                else:
                    txt_col = QColor(255, 240, 150)
                p.setPen(QPen(txt_col))
                lbl = ("P%d·%d" % (int(nd["id"]), sp_cnt)) if (has_life and sp_cnt > 0) else ("P%d" % int(nd["id"]))
                p.drawText(mid + QPointF(-8, -3), lbl)
