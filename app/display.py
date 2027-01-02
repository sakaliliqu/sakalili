"""检测结果展示控件：图像 + 彩色框 + 标签 + 颜色图例 + 可拖拽子区域 + 巡图叠加层。

子区域坐标一律是**图像像素**（相对图像左上角），对外通过
`sub_region_changed(QRect | None)` 发出；显示时再按 `_image_rect()` 的
缩放比例映射到控件坐标，因此窗口缩放不会影响子区域数值。

巡图叠加层同样是**图像像素坐标**（左上角）：只参与绘制（画在检测框下面），
不参与识别，也不改动 `set_frame` 拿到的原始帧。
"""

from __future__ import annotations

import numpy as np
from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QImage, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import QSizePolicy, QWidget


def class_color(cls_id: int) -> QColor:
    """按类别 id 生成稳定颜色 (黄金分割色相散列)，同一类别每次运行颜色一致。"""
    hue = (int(cls_id) * 0.618033988749895) % 1.0
    sat = 0.72 + ((int(cls_id) * 7) % 3) * 0.09
    val = 0.98
    color = QColor.fromHsvF(hue, min(sat, 0.95), val)
    return color


def _rectf(value) -> QRectF:
    if isinstance(value, (QRect, QRectF)):
        return QRectF(value)
    x, y, w, h = value
    return QRectF(float(x), float(y), float(w), float(h))


class DisplayWidget(QWidget):
    #: 用户画/改/清子区域后发出；参数为图像像素的 QRect，清除时为 None
    sub_region_changed = Signal(object)
    #: 命名子区域（me）变化：参数 (name, QRect | None)
    zone_changed = Signal(str, object)
    #: 巡图叠加层拖动结束：参数为 QPoint（图像像素的左上角）
    overlay_moved = Signal(object)
    #: 平台中心点选：参数为 QPointF（图像像素坐标）
    image_clicked = Signal(object)
    zoom_changed = Signal(float)
    #: 绳子（双层挂机）：参数为 ((x1,y1), (x2,y2)) 或 None（清除），图像像素
    rope_changed = Signal(object)
    #: 安全区（双层挂机）：参数为 [QRectF, QRectF] 或 None（清除），图像像素
    safe_zones_changed = Signal(object)
    #: P8 战斗电子围栏：参数为图像像素 QRect，清除时为 None
    combat_fence_changed = Signal(object)

    ZONE_COLORS = {
        "me": QColor(255, 176, 64),
        "hp_bar": QColor(255, 82, 82),
        "mp_bar": QColor(70, 160, 255),
    }
    ZONE_NAMES = ("me", "hp_bar", "mp_bar")
    ZONE_LABELS = {"me": "me", "hp_bar": "血条", "mp_bar": "蓝条区域"}

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumSize(480, 320)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setStyleSheet("background:#0b0f16;")
        self._image: QImage | None = None
        # 持有 QImage 背后的 numpy 缓冲，避免 QImage 构造后再复制一整帧
        self._image_buf = None
        self._detections: list[dict] = []
        self._legend: list[tuple[str, QColor, int]] = []
        self._badge = ""
        self._zones: dict[str, QRectF] = {}      # 命名子区域，图像像素坐标
        self._zone_target = "me"                 # 当前绘制/编辑的是哪一个
        self._attack_rects: list[QRectF] = []    # realme 攻击范围（图像像素）
        self._patrol_rects: list[QRectF] = []    # 平台巡逻寻怪范围（图像像素）
        self._sub_enabled = False
        # 挂机运行/键盘转发时锁定：不允许在预览上拖框或右键清除识别区/小地图
        self._region_edit_enabled = True
        self._drag_mode: str | None = None     # new / move / resize
        self._drag_anchor = QPointF()
        self._drag_offset = QPointF()
        self._drag_rect: QRectF | None = None            # resize 起点矩形（图像像素）
        self._resize_edges = (False, False, False, False)  # 抓取的是 左/右/上/下 边
        self._drag_preview: QRectF | None = None
        # 巡图叠加层：QImage（支持透明 PNG）+ 图像像素坐标的左上角
        self._overlay: QImage | None = None
        self._overlay_pos = QPointF(0.0, 0.0)
        self._overlay_drag = False
        self._overlay_drag_offset = QPointF()
        # 平台中心（图像像素）+ 容错半径（同一坐标系）；点选模式下左键落点
        self._pick_mode = False
        self._platform_center: QPointF | None = None
        self._platform_radius = 0.0
        # 小地图黄菱形（me）：图像像素的圆心/尺寸，用红圈实时标记
        self._minimap_me: list[dict] = []
        # UGP1 / UnifiedMonitor 报上来的鼠标位置（图像像素）；None = 不画
        self._um_cursor: QPointF | None = None
        # shapes 小游戏轨迹（图像像素折线）；画在检测框下面
        self._traj_points: list[QPointF] = []
        # 脚本实际鼠标指针轨迹（图像像素折线）；None/空 = 不画
        self._ptr_trail: list[QPointF] = []
        # 采集卡模式的识别区域（图像像素）；None = 不标
        self._recog_rect: QRectF | None = None
        # 左键拖框作用于哪个目标："recognition"=识别区域，"zone"=小地图区域。
        # 两者完全分开：一次拖框只改其中一个，互不覆盖。
        self._draw_target = "zone"
        # 预览缩放：0.7 = 默认按 70% 显示；1.0 = 1:1 像素
        self._zoom: float = 0.7
        # 识别区锁定预览：非 None 时只等比自适应显示该图像区域（图像像素），
        # 忽略 _zoom、不响应缩放/滚动；None = 解除锁定，恢复原有缩放/滚动
        self._view_rect: QRectF | None = None
        self._min_size = (480, 320)
        # paintEvent 成员变量缓存：避免每帧 new QFont / QPen / QFontMetrics。
        # Qt 对象创建在 Windows 下有固定开销（~5μs/个），15fps 下每帧少创建
        # 2 个 QFont + 多次 QPen 就已经能省 ~0.2ms/帧。
        self._detect_font: QFont | None = None
        self._badge_font: QFont | None = None
        self._yahei_bold_9: QFont | None = None
        self._yahei_9: QFont | None = None
        # ---- 双层挂机：绳子（多根直线，图像像素）----
        self._rope_p1: QPointF | None = None
        self._rope_p2: QPointF | None = None
        self._rope_lines: list[tuple[QPointF, QPointF]] = []
        self._rope_draw_pending: bool = False   # True 时已点了第一个端点等第二个
        self._rope_mode: bool = False            # 进入画绳子模式时 True
        self._rope_hover_y: float | None = None   # 画绳预览：鼠标当前 Y（绳子强制垂直）
        # ---- 双层挂机：瞬移点（多个单点，图像像素）----
        self._tp_points: list[QPointF] = []
        self._drop_points: list[QPointF] = []   # 下跳点（上层→下层用）
        # ---- 双层挂机：安全区（两个矩形，图像像素）----
        self._safe_zones: list[QRectF] = []      # 最多两个
        self._safe_zone_mode: bool = False       # 进入画安全区模式时 True
        self._safe_zone_dragging: bool = False
        self._safe_zone_preview: QRectF | None = None
        # P8 电子围栏与当前小地图边界都是图像像素；只约束战斗，不是物理安全区。
        self._combat_fence_rect: QRectF | None = None
        self._combat_fence_bounds: QRectF | None = None
        self.setMouseTracking(True)
        self.setCursor(Qt.ArrowCursor)

    # `_sub_rect` 是「当前拖框目标」的别名：识别区域或小地图区域，按 _draw_target 路由
    @property
    def _sub_rect(self) -> QRectF | None:
        if self._draw_target == "recognition":
            return self._recog_rect
        if self._draw_target == "combat_fence":
            return self._combat_fence_rect
        return self._zones.get(self._zone_target)

    @_sub_rect.setter
    def _sub_rect(self, rect: QRectF | None) -> None:
        if self._draw_target == "recognition":
            if rect is None:
                self._recog_rect = None
            else:
                r = rect if isinstance(rect, QRectF) else QRectF(rect)
                self._recog_rect = self._clamp_rect(r)
            self.update()
        elif self._draw_target == "combat_fence":
            self._combat_fence_rect = (None if rect is None else
                                       self._clamp_draw_rect(_rectf(rect)))
        else:
            if rect is None:
                self._zones.pop(self._zone_target, None)
            else:
                self._zones[self._zone_target] = (
                    rect if isinstance(rect, QRectF) else QRectF(rect))

    def set_draw_target(self, target: str) -> None:
        """左键拖框的目标：识别区域、小地图区域或 P8 战斗电子围栏。"""
        if target not in ("recognition", "zone", "combat_fence"):
            raise ValueError(f"未知拖框目标: {target}")
        self._draw_target = target
        self._drag_preview = None
        self._drag_mode = None
        self.update()

    def draw_target(self) -> str:
        return self._draw_target

    # ------------------------------------------------------------------ #
    def set_frame(self, frame: np.ndarray | None, bgr: bool = False) -> None:
        if frame is None:
            self._image = None
            self._image_buf = None
            self.update()
            return
        if getattr(frame, "ndim", 0) != 3 or frame.shape[2] != 3:
            return
        h, w = frame.shape[:2]
        if h <= 0 or w <= 0:
            return
        data = np.ascontiguousarray(frame, dtype=np.uint8)
        # 先构造新 QImage 再切换 _image 与 _image_buf，避免旧 QImage 指向已被 GC 释放的缓冲。
        # bgr=True 时用 BGR888 直接显示，省掉一次 BGR→RGB 转换（LKVM 纯预览路径）。
        fmt = QImage.Format_BGR888 if bgr else QImage.Format_RGB888
        img = QImage(data.data, w, h, 3 * w, fmt)
        self._image = img
        self._image_buf = data
        if self._recog_rect is not None:
            self._recog_rect = self._clamp_rect(self._recog_rect)
        for name, rect in list(self._zones.items()):
            self._zones[name] = self._clamp_rect(rect)
        if self._combat_fence_rect is not None:
            self._combat_fence_rect = self._clamp_draw_rect(self._combat_fence_rect)
        self._clamp_overlay()       # 帧尺寸变化后把叠加层夹回画面内
        self._apply_zoom_size()     # 1:1/缩放：控件尺寸跟着图像尺寸走（外层滚动区）
        self.update()

    def _font_yahei(self, bold: bool = True) -> QFont:
        if bold:
            if self._yahei_bold_9 is None:
                self._yahei_bold_9 = QFont("Microsoft YaHei", 9, QFont.Bold)
            return self._yahei_bold_9
        if self._yahei_9 is None:
            self._yahei_9 = QFont("Microsoft YaHei", 9)
        return self._yahei_9

    def set_detections(self, detections: list[dict], *, repaint: bool = True) -> None:
        """detections: [{name, conf, cls_id, xyxy}]，坐标是图像像素。"""
        self._detections = detections or []
        legend: dict[str, tuple[str, QColor, int]] = {}
        for det in self._detections:
            entry = legend.setdefault(
                det["name"], (det["name"], class_color(det["cls_id"]), 0)
            )
            legend[det["name"]] = (entry[0], entry[1], entry[2] + 1)
        self._legend = sorted(legend.values(), key=lambda x: (-x[2], x[0]))
        if repaint:
            self.update()

    def clear_detections(self) -> None:
        self._detections = []
        self._legend = []
        self._attack_rects = []
        self._patrol_rects = []
        self.update()

    def set_attack_rects(self, rects, *, repaint: bool = True) -> None:
        """设置 realme 攻击范围（图像像素 (x, y, w, h) 列表），只画虚线框。"""
        out: list[QRectF] = []
        for rect in rects or ():
            x, y, w, h = (float(v) for v in rect)
            out.append(QRectF(x, y, max(1.0, w), max(1.0, h)))
        self._attack_rects = out
        if repaint:
            self.update()

    def set_patrol_rects(self, rects, *, repaint: bool = True) -> None:
        """设置平台巡逻的寻怪范围（图像像素 (x, y, w, h) 列表），蓝色实线框。"""
        out: list[QRectF] = []
        for rect in rects or ():
            x, y, w, h = (float(v) for v in rect)
            out.append(QRectF(x, y, max(1.0, w), max(1.0, h)))
        self._patrol_rects = out
        if repaint:
            self.update()

    def set_badge(self, text: str) -> None:
        self._badge = text or ""
        self.update()

    def clear(self) -> None:
        self._image = None
        self._image_buf = None
        self._detections = []
        self._legend = []
        self._zones.clear()
        self._attack_rects = []
        self._patrol_rects = []
        self._minimap_me = []
        self._um_cursor = None
        self._recog_rect = None
        self._combat_fence_rect = None
        self._combat_fence_bounds = None
        self._drag_mode = None
        self._drag_preview = None
        self._safe_zone_dragging = False
        self._safe_zone_preview = None
        self.update()

    # ------------------------- 双层挂机：绳子 ------------------------- #
    def set_rope_line(self, rope) -> None:
        """设置单根绳子（兼容旧调用）。rope 为 ((x1,y1),(x2,y2)) 或 None。"""
        self.set_rope_lines([rope] if rope else [])

    def set_rope_lines(self, ropes) -> None:
        """设置多根绳子（图像像素）。ropes 为 [((x1,y1),(x2,y2)), ...] 或 None。"""
        self._rope_lines.clear()
        self._rope_p1 = None
        self._rope_p2 = None
        self._rope_hover_y = None
        for rope in ropes or []:
            try:
                p1, p2 = rope
                self._rope_lines.append((
                    QPointF(float(p1[0]), float(p1[1])),
                    QPointF(float(p2[0]), float(p2[1]))))
            except (TypeError, ValueError, IndexError):
                continue
        self.update()

    def rope_line(self) -> tuple[tuple[float, float], tuple[float, float]] | None:
        if not self._rope_lines:
            return None
        p1, p2 = self._rope_lines[0]
        return ((p1.x(), p1.y()), (p2.x(), p2.y()))

    def rope_lines(self) -> list[tuple[tuple[float, float], tuple[float, float]]]:
        return [((p1.x(), p1.y()), (p2.x(), p2.y()))
                for p1, p2 in self._rope_lines]

    def set_teleport_points(self, points) -> None:
        """设置瞬移点（图像像素），points 为 [(x,y), ...] 或 None。"""
        self._tp_points.clear()
        for p in points or []:
            try:
                self._tp_points.append(QPointF(float(p[0]), float(p[1])))
            except (TypeError, ValueError, IndexError):
                continue
        self.update()

    def set_drop_points(self, points) -> None:
        """设置下跳点（图像像素），points 为 [(x,y), ...] 或 None。"""
        self._drop_points.clear()
        for p in points or []:
            try:
                self._drop_points.append(QPointF(float(p[0]), float(p[1])))
            except (TypeError, ValueError, IndexError):
                continue
        self.update()

    def set_rope_mode(self, enabled: bool) -> None:
        """进入/退出画绳子模式。开启后左键点两次定线（绳子强制垂直）。"""
        self._rope_mode = bool(enabled)
        self._rope_draw_pending = False
        self._rope_hover_y = None
        if enabled:
            self.setCursor(Qt.CrossCursor)
        else:
            self.setCursor(Qt.ArrowCursor)
        self.update()

    # ----------------------- 双层挂机：安全区 ------------------------ #
    def set_safe_zones(self, zones) -> None:
        """设置安全区列表（最多两个矩形）。zones 为 [(x,y,w,h), ...] 或 None。"""
        self._safe_zones.clear()
        if zones:
            for z in zones[:2]:
                try:
                    x, y, w, h = (float(v) for v in z)
                    self._safe_zones.append(
                        QRectF(x, y, max(1.0, w), max(1.0, h)))
                except (TypeError, ValueError):
                    continue
        self.update()

    def safe_zones(self) -> list[tuple[float, float, float, float]]:
        out = []
        for z in self._safe_zones:
            out.append((z.x(), z.y(), z.width(), z.height()))
        return out

    def set_safe_zone_mode(self, enabled: bool) -> None:
        """进入/退出画安全区模式。开启后左键拖框画安全区（最多两个）。"""
        self._safe_zone_mode = bool(enabled)
        self._safe_zone_dragging = False
        self._safe_zone_preview = None
        if enabled:
            self.setCursor(Qt.CrossCursor)
        else:
            self.setCursor(Qt.ArrowCursor)
        self.update()

    # ------------------------- P8 战斗电子围栏 ------------------------- #
    def set_combat_fence(self, rect, bounds=None) -> None:
        """恢复/更新围栏；bounds 是当前小地图的图像像素矩形。"""
        self._combat_fence_bounds = _rectf(bounds) if bounds is not None else None
        if rect is None:
            self._combat_fence_rect = None
        else:
            self._combat_fence_rect = self._clamp_draw_rect(_rectf(rect))
        self.update()

    def set_combat_fence_bounds(self, bounds) -> None:
        self._combat_fence_bounds = _rectf(bounds) if bounds is not None else None
        if self._combat_fence_rect is not None:
            self._combat_fence_rect = self._clamp_draw_rect(self._combat_fence_rect)
        self.update()

    def combat_fence(self) -> QRect | None:
        rect = self._combat_fence_rect
        if rect is None or rect.isEmpty():
            return None
        return QRect(int(round(rect.x())), int(round(rect.y())),
                     int(round(rect.width())), int(round(rect.height())))

    def _clamp_draw_rect(self, rect: QRectF) -> QRectF:
        out = self._clamp_rect(rect)
        if self._combat_fence_bounds is None or out.isEmpty():
            return out
        bound = self._combat_fence_bounds
        x1 = min(max(out.left(), bound.left()), bound.right())
        y1 = min(max(out.top(), bound.top()), bound.bottom())
        x2 = min(max(out.right(), bound.left()), bound.right())
        y2 = min(max(out.bottom(), bound.top()), bound.bottom())
        return QRectF(x1, y1, max(0.0, x2 - x1), max(0.0, y2 - y1))

    def _paint_combat_fence(self, painter: QPainter, target: QRectF) -> None:
        rect = self._combat_fence_rect
        if self._draw_target == "combat_fence" and self._drag_preview is not None:
            rect = self._drag_preview
        if rect is None or rect.isEmpty() or target.isEmpty():
            return
        iw, _ = self._image_size()
        if iw <= 0:
            return
        scale = target.width() / iw
        wr = QRectF(target.x() + rect.x() * scale,
                    target.y() + rect.y() * scale,
                    rect.width() * scale, rect.height() * scale)
        color = QColor(80, 235, 255, 245)
        fill = QColor(color)
        fill.setAlpha(28)
        painter.fillRect(wr, fill)
        pen = QPen(color, 2)
        pen.setStyle(Qt.DashLine)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        painter.drawRect(wr)
        painter.setFont(self._font_yahei(True))
        label = "战斗围栏（不限制巡路/绳梯）"
        metrics = painter.fontMetrics()
        box = QRectF(wr.left(), max(target.top(), wr.top() - metrics.height() - 8),
                     metrics.horizontalAdvance(label) + 12, metrics.height() + 6)
        painter.fillRect(box, QColor(20, 150, 175, 230))
        painter.setPen(QColor(3, 20, 26))
        painter.drawText(box.adjusted(5, 0, -5, 0),
                         Qt.AlignVCenter | Qt.AlignLeft, label)

    # --------------------------- 巡图叠加层 ---------------------------- #
    def set_overlay(self, image: QImage | None, pos=None) -> None:
        """设置巡图叠加层（支持透明 PNG），pos 为图像像素坐标的左上角。

        只改绘制状态：不写入 `_image`，因此检测/识别拿到的帧不受影响。
        """
        if image is None or image.isNull():
            self.clear_overlay()
            return
        self._overlay = image
        if pos is not None:
            if isinstance(pos, QPoint):
                self._overlay_pos = QPointF(pos.x(), pos.y())
            elif isinstance(pos, QPointF):
                self._overlay_pos = QPointF(pos)
            else:
                self._overlay_pos = QPointF(float(pos[0]), float(pos[1]))
        self._clamp_overlay()
        self.update()

    def clear_overlay(self) -> None:
        self._overlay = None
        self._overlay_drag = False
        self.update()

    def has_overlay(self) -> bool:
        return self._overlay is not None and not self._overlay.isNull()

    def overlay_position(self) -> QPoint:
        """叠加层左上角（图像像素坐标）。"""
        return QPoint(int(round(self._overlay_pos.x())),
                      int(round(self._overlay_pos.y())))

    def _clamp_overlay(self) -> None:
        if self._overlay is None:
            return
        iw, ih = self._image_size()
        ow, oh = self._overlay.width(), self._overlay.height()
        x, y = self._overlay_pos.x(), self._overlay_pos.y()
        x = min(max(x, 0.0), max(0.0, iw - ow)) if iw > 0 else max(x, 0.0)
        y = min(max(y, 0.0), max(0.0, ih - oh)) if ih > 0 else max(y, 0.0)
        self._overlay_pos = QPointF(x, y)

    def _overlay_widget_rect(self) -> QRectF:
        if self._overlay is None:
            return QRectF()
        iw, _ = self._image_size()
        target = self._image_rect()
        if iw <= 0 or target.isEmpty():
            return QRectF()
        scale = target.width() / iw
        return QRectF(target.x() + self._overlay_pos.x() * scale,
                      target.y() + self._overlay_pos.y() * scale,
                      self._overlay.width() * scale,
                      self._overlay.height() * scale)

    def _paint_overlay(self, painter: QPainter, target: QRectF) -> None:
        """画在帧之上、检测框/子区域之下，保证框线始终压在最上层。"""
        if self._overlay is None or self._overlay.isNull():
            return
        iw, _ = self._image_size()
        if iw <= 0:
            return
        scale = target.width() / iw
        rect = QRectF(target.x() + self._overlay_pos.x() * scale,
                      target.y() + self._overlay_pos.y() * scale,
                      self._overlay.width() * scale,
                      self._overlay.height() * scale)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
        painter.drawImage(rect, self._overlay)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, False)
        if self._overlay_drag:
            pen = QPen(QColor(96, 200, 255, 230), 1)
            pen.setStyle(Qt.DashLine)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawRect(rect)

    # ------------------------- 平台中心 / 点选 -------------------------- #
    def set_pick_mode(self, enabled: bool) -> None:
        """点选平台中心：开启后下一次左键按下发 image_clicked 并自动关闭。"""
        self._pick_mode = bool(enabled)
        self.setCursor(Qt.CrossCursor if self._pick_mode else Qt.ArrowCursor)
        self.update()

    def pick_mode(self) -> bool:
        return self._pick_mode

    def set_platform_marker(self, center, radius: float = 0.0) -> None:
        """center 为图像像素坐标（None 表示不画）；radius 同一坐标系。"""
        if center is None:
            self._platform_center = None
        elif isinstance(center, QPointF):
            self._platform_center = QPointF(center)
        else:
            self._platform_center = QPointF(float(center[0]), float(center[1]))
        self._platform_radius = max(0.0, float(radius or 0.0))
        self.update()

    def platform_center(self) -> QPoint | None:
        if self._platform_center is None:
            return None
        return QPoint(int(round(self._platform_center.x())),
                      int(round(self._platform_center.y())))

    def set_um_cursor(self, pos) -> None:
        """UGP1 报上来的鼠标位置（**图像像素**）；None 表示不画。

        只影响绘制，不参与识别；主进程先把 screen_point 减去外层区域左上角
        换算成图像像素，再传进来。
        """
        if pos is None:
            new = None
        else:
            try:
                new = QPointF(float(pos[0]), float(pos[1]))
            except (TypeError, ValueError, IndexError):
                new = None
        if new == self._um_cursor:
            return
        self._um_cursor = new
        self.update()

    def set_trajectory(self, points) -> None:
        """shapes 小游戏轨迹折线（**图像像素**）；None/空表示不画。

        只参与绘制；由主进程把 screen_point 换算成图像像素后传入。
        """
        new: list[QPointF] = []
        for p in points or ():
            try:
                new.append(QPointF(float(p[0]), float(p[1])))
            except (TypeError, ValueError, IndexError):
                continue
        if new == self._traj_points:
            return
        self._traj_points = new
        self.update()

    def set_pointer_trail(self, points) -> None:
        """脚本实际鼠标指针轨迹（**图像像素**）；None/空表示不画。"""
        new: list[QPointF] = []
        for p in points or ():
            try:
                new.append(QPointF(float(p[0]), float(p[1])))
            except (TypeError, ValueError, IndexError):
                continue
        if new == self._ptr_trail:
            return
        self._ptr_trail = new
        self.update()

    def _paint_pointer_trail(self, painter: QPainter, target: QRectF) -> None:
        """脚本开启时的鼠标轨迹：青色连续折线 + 最新点圆点。"""
        if not self._ptr_trail:
            return
        iw, _ = self._image_size()
        if iw <= 0 or target.isEmpty():
            return
        scale = target.width() / iw
        pts = [QPointF(target.x() + p.x() * scale,
                       target.y() + p.y() * scale) for p in self._ptr_trail]
        color = QColor(0, 230, 255, 220)       # 青色：与品红 UM 轨迹区分
        if len(pts) >= 2:
            pen = QPen(color, 2)
            pen.setJoinStyle(Qt.RoundJoin)
            pen.setCapStyle(Qt.RoundCap)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawPolyline(QPolygonF(pts))
        cur = pts[-1]
        painter.setPen(QPen(QColor(255, 255, 255, 235), 1))
        painter.setBrush(QBrush(color))
        painter.drawEllipse(QRectF(cur.x() - 3.5, cur.y() - 3.5, 7, 7))
        # 复位画刷：实心圆只给当前点用，不能把填充色留给后面的矩形
        painter.setBrush(Qt.NoBrush)

    def set_recognition_region(self, rect) -> None:
        """采集卡模式的识别区域（图像像素，左上角+宽高）；None 表示不标。"""
        if rect is None:
            self._recog_rect = None
        else:
            try:
                x, y, w, h = (float(v) for v in rect)
            except (TypeError, ValueError):
                return
            self._recog_rect = QRectF(x, y, max(1.0, w), max(1.0, h))
        self.update()

    def set_minimap_me(self, markers) -> None:
        """小地图黄菱形标记：图像像素 {x, y, w, h, stale} 列表，用红圈实时显示。"""
        self._minimap_me = [dict(m) for m in (markers or ()) if isinstance(m, dict)]
        self.update()

    def minimap_me(self) -> list[dict]:
        return [dict(m) for m in self._minimap_me]

    def _paint_minimap_me(self, painter: QPainter, target: QRectF) -> None:
        """红圈标出识别到的黄菱形；stale（丢帧沿用旧位置）用虚线淡显。"""
        if not self._minimap_me:
            return
        iw, _ = self._image_size()
        if iw <= 0:
            return
        scale = target.width() / iw
        painter.setBrush(Qt.NoBrush)
        for m in self._minimap_me:
            cx = target.x() + float(m.get("x", 0.0)) * scale
            cy = target.y() + float(m.get("y", 0.0)) * scale
            side = max(float(m.get("w", 6)), float(m.get("h", 6)))
            r = max(5.0, side * 0.75 + 3.0) * scale
            stale = bool(m.get("stale"))
            color = QColor(255, 64, 64, 150 if stale else 235)
            pen = QPen(color, 2)
            pen.setStyle(Qt.DashLine if stale else Qt.SolidLine)
            painter.setPen(pen)
            painter.drawEllipse(QRectF(cx - r, cy - r, r * 2, r * 2))

    def _paint_trajectory(self, painter: QPainter, target: QRectF) -> None:
        """shapes 轨迹：品红折线 + 当前点；画在检测框/攻击范围/UM 光标下面。"""
        if not self._traj_points:
            return
        iw, _ = self._image_size()
        if iw <= 0 or target.isEmpty():
            return
        scale = target.width() / iw
        pts = [QPointF(target.x() + p.x() * scale,
                       target.y() + p.y() * scale) for p in self._traj_points]
        color = QColor(224, 64, 251, 205)      # 品红：与检测框/绿圈/红圈区分
        if len(pts) >= 2:
            pen = QPen(color, 2)
            pen.setJoinStyle(Qt.RoundJoin)
            pen.setCapStyle(Qt.RoundCap)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawPolyline(QPolygonF(pts))
        # 当前点：白色描边的小实心圆，便于一眼看到最新位置
        cur = pts[-1]
        painter.setPen(QPen(QColor(255, 255, 255, 220), 1))
        painter.setBrush(QBrush(color))
        painter.drawEllipse(QRectF(cur.x() - 4, cur.y() - 4, 8, 8))
        # 复位画刷：这里用的品红实心刷若不复位，后面的检测框/范围框/区域框
        # drawRect 会全部被填成品红（2026-12-20「所有框内变粉红」的根因）
        painter.setBrush(Qt.NoBrush)

    def _paint_recognition_region(self, painter: QPainter, target: QRectF) -> None:
        """采集卡识别区域：青色虚线框 + 尺寸标签，方便确认范围。"""
        r = self._recog_rect
        if self._draw_target == "recognition" and self._drag_preview is not None:
            r = self._drag_preview
        if r is None or r.isEmpty() or target.isEmpty():
            return
        iw, _ = self._image_size()
        if iw <= 0:
            return
        scale = target.width() / iw
        wr = QRectF(target.x() + r.x() * scale, target.y() + r.y() * scale,
                    r.width() * scale, r.height() * scale)
        pen = QPen(QColor(0, 230, 255, 235), 2)
        pen.setStyle(Qt.DashLine)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        painter.drawRect(wr)
        label = f"识别区域 {int(round(r.width()))}×{int(round(r.height()))}"
        painter.setFont(self._font_yahei(True))
        metrics = painter.fontMetrics()
        tw = metrics.horizontalAdvance(label) + 12
        th = metrics.height() + 6
        box = QRectF(wr.left(), max(target.top(), wr.top() - th - 2), tw, th)
        painter.fillRect(box, QColor(0, 190, 220, 225))
        painter.setPen(QColor(4, 16, 22))
        painter.drawText(box.adjusted(5, 0, -5, 0),
                         Qt.AlignVCenter | Qt.AlignLeft, label)

    def _paint_um_cursor(self, painter: QPainter, target: QRectF) -> None:
        """绿色圆环标出 UGP1 报上来的鼠标位置（图像像素 → 控件坐标）。"""
        if self._um_cursor is None:
            return
        iw, _ = self._image_size()
        if iw <= 0 or target.isEmpty():
            return
        scale = target.width() / iw
        cx = target.x() + self._um_cursor.x() * scale
        cy = target.y() + self._um_cursor.y() * scale
        if not target.contains(QPointF(cx, cy)):
            return                     # 缩放后已不在画面内（例如刚改过区域）
        # 半径取 15px：原红圈半径 9px 的 1.67 倍，落在 1.5~2 倍区间；
        # 只画圆环，不画十字线和中心点。
        r = 15.0
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(QColor(40, 230, 90, 240), 2))
        painter.drawEllipse(QRectF(cx - r, cy - r, r * 2, r * 2))

    def _paint_platform(self, painter: QPainter, target: QRectF) -> None:
        if self._platform_center is None:
            return
        iw, _ = self._image_size()
        if iw <= 0:
            return
        scale = target.width() / iw
        cx = target.x() + self._platform_center.x() * scale
        cy = target.y() + self._platform_center.y() * scale
        color = QColor(64, 220, 255, 235)
        pen = QPen(color, 1)
        pen.setStyle(Qt.DashLine)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        if self._platform_radius > 0:
            r = self._platform_radius * scale
            painter.drawEllipse(QRectF(cx - r, cy - r, r * 2, r * 2))
        painter.setPen(QPen(color, 2))
        painter.drawLine(QPointF(cx - 8, cy), QPointF(cx + 8, cy))
        painter.drawLine(QPointF(cx, cy - 8), QPointF(cx, cy + 8))

    # ---------------------------- 子区域 ------------------------------- #
    def set_sub_region_enabled(self, enabled: bool) -> None:
        """只有预览的是屏幕区域时才允许画子区域。"""
        self._sub_enabled = bool(enabled)
        self.setCursor(Qt.CrossCursor if enabled else Qt.ArrowCursor)

    def set_region_edit_enabled(self, enabled: bool) -> None:
        """挂机/转发期间锁定识别区、小地图与电子围栏拖框；绳子/安全区模式不受影响。"""
        self._region_edit_enabled = bool(enabled)
        if not enabled:
            self._drag_mode = None
            self._drag_preview = None

    def set_sub_region(self, rect) -> None:
        """外部设置子区域（图像像素坐标），不触发信号。接受 QRect/QRectF/(x,y,w,h)/None。"""
        if rect is None:
            self._sub_rect = None
        else:
            if isinstance(rect, QRect):
                r = QRectF(rect)
            elif isinstance(rect, QRectF):
                r = rect
            else:
                x, y, w, h = rect
                r = QRectF(int(x), int(y), int(w), int(h))
            self._sub_rect = self._clamp_rect(r)
        self.update()

    def sub_region(self) -> QRect | None:
        """当前目标子区域（图像像素的整数 QRect），未绘制时为 None。"""
        if self._sub_rect is None or self._sub_rect.isEmpty():
            return None
        r = self._sub_rect
        return QRect(int(round(r.x())), int(round(r.y())),
                     int(round(r.width())), int(round(r.height())))

    # ------------------------ 命名子区域 me ------------------------- #
    def zone_target(self) -> str:
        """当前鼠标绘制/编辑的是哪个区域。"""
        return self._zone_target

    def set_zone_target(self, name: str) -> None:
        """切换绘制目标（当前只有 "me"）。不会影响已画好的其他区域。"""
        if name not in self.ZONE_NAMES:
            raise ValueError(f"未知子区域: {name}")
        self._zone_target = name
        self.update()

    def set_zone(self, name: str, rect) -> None:
        """外部设置某个命名子区域（图像像素），不触发信号。"""
        if name not in self.ZONE_NAMES:
            raise ValueError(f"未知子区域: {name}")
        if rect is None:
            self._zones.pop(name, None)
        else:
            if isinstance(rect, QRect):
                r = QRectF(rect)
            elif isinstance(rect, QRectF):
                r = rect
            else:
                x, y, w, h = rect
                r = QRectF(int(x), int(y), int(w), int(h))
            self._zones[name] = self._clamp_rect(r)
        self.update()

    def zone(self, name: str) -> QRect | None:
        """某个命名子区域（图像像素的整数 QRect），未绘制时为 None。"""
        r = self._zones.get(name)
        if r is None or r.isEmpty():
            return None
        return QRect(int(round(r.x())), int(round(r.y())),
                     int(round(r.width())), int(round(r.height())))

    def zones(self) -> dict:
        """{"me": QRect | None}。"""
        return {name: self.zone(name) for name in self.ZONE_NAMES}

    def clear_zone(self, name: str) -> None:
        """清除某个命名子区域（不触发信号，供外部恢复配置时使用）。"""
        self._zones.pop(name, None)
        self.update()

    # ------------------------- 坐标换算工具 ---------------------------- #
    def _image_size(self) -> tuple[int, int]:
        if self._image is None:
            return 0, 0
        return self._image.width(), self._image.height()

    def _image_to_widget(self, rect: QRectF) -> QRectF:
        target = self._image_rect()
        iw, _ = self._image_size()
        if target.isEmpty() or iw <= 0:
            return QRectF()
        scale = target.width() / iw
        return QRectF(target.x() + rect.x() * scale, target.y() + rect.y() * scale,
                      rect.width() * scale, rect.height() * scale)

    def _widget_to_image(self, pos: QPointF, clamp: bool = True) -> QPointF:
        target = self._image_rect()
        iw, ih = self._image_size()
        if target.isEmpty() or iw <= 0:
            return QPointF()
        scale = target.width() / iw
        p = QPointF((pos.x() - target.x()) / scale, (pos.y() - target.y()) / scale)
        if clamp:
            p.setX(min(max(p.x(), 0.0), float(iw)))
            p.setY(min(max(p.y(), 0.0), float(ih)))
        return p

    def _clamp_rect(self, r: QRectF) -> QRectF:
        if r.isNull():
            return QRectF()
        iw, ih = self._image_size()
        if iw <= 0 or ih <= 0:
            nr = r.normalized()
            x1 = max(0.0, nr.left())
            y1 = max(0.0, nr.top())
            x2 = max(x1, nr.right())
            y2 = max(y1, nr.bottom())
            return QRectF(x1, y1, x2 - x1, y2 - y1)
        x1 = min(max(min(r.left(), r.right()), 0.0), float(iw))
        x2 = min(max(max(r.left(), r.right()), 0.0), float(iw))
        y1 = min(max(min(r.top(), r.bottom()), 0.0), float(ih))
        y2 = min(max(max(r.top(), r.bottom()), 0.0), float(ih))
        return QRectF(x1, y1, x2 - x1, y2 - y1)

    @staticmethod
    def _rect_between(a: QPointF, b: QPointF) -> QRectF:
        return QRectF(min(a.x(), b.x()), min(a.y(), b.y()),
                      abs(a.x() - b.x()), abs(a.y() - b.y()))

    # ---------------------------- 鼠标交互 ----------------------------- #
    def mousePressEvent(self, event) -> None:  # noqa: N802
        if (self._pick_mode and self._image is not None
                and event.button() == Qt.LeftButton):
            p = self._widget_to_image(event.position())
            self._pick_mode = False
            self.setCursor(Qt.ArrowCursor)
            self.image_clicked.emit(p)
            return
        # ---- 双层挂机：画绳子模式 ----
        if self._rope_mode and self._image is not None:
            if event.button() == Qt.RightButton:
                # 右键取消绳子绘制
                self._rope_draw_pending = False
                self._rope_p1 = None
                self._rope_hover_y = None
                self.setCursor(Qt.CrossCursor)
                self.update()
                return
            if event.button() == Qt.LeftButton:
                p = self._widget_to_image(event.position())
                if not self._rope_draw_pending:
                    self._rope_p1 = p
                    self._rope_hover_y = p.y()
                    self._rope_draw_pending = True
                    self.update()
                else:
                    # 第二次点击：完成绳子。X 强制等于第一点的 X（绳子必须垂直），只取 Y
                    self._rope_p2 = QPointF(self._rope_p1.x(), p.y())
                    self._rope_draw_pending = False
                    self._rope_hover_y = None
                    self._rope_mode = False
                    self.setCursor(Qt.ArrowCursor)
                    self._rope_lines.append((self._rope_p1, self._rope_p2))
                    completed = (self._rope_p1, self._rope_p2)
                    self._rope_p1 = None
                    self._rope_p2 = None
                    self.rope_changed.emit(
                        ((completed[0].x(), completed[0].y()),
                         (completed[1].x(), completed[1].y())))
                    self.update()
                return
        # ---- 双层挂机：画安全区模式 ----
        if self._safe_zone_mode and self._image is not None:
            if event.button() == Qt.RightButton:
                # 右键清除最后一个安全区
                if self._safe_zones:
                    self._safe_zones.pop()
                    self.safe_zones_changed.emit(self.safe_zones() or None)
                self.update()
                return
            if event.button() == Qt.LeftButton:
                p = self._widget_to_image(event.position())
                self._safe_zone_drag_anchor = p
                self._safe_zone_dragging = True
                self._safe_zone_preview = QRectF(p, p)
                self.update()
                return
        # 叠加层拖动优先：按在图层上就是移动图层（右键仍可清子区域）
        if (self._image is not None and self.has_overlay()
                and event.button() == Qt.LeftButton
                and self._overlay_widget_rect().contains(event.position())):
            p = self._widget_to_image(event.position())
            self._overlay_drag = True
            self._overlay_drag_offset = QPointF(
                p.x() - self._overlay_pos.x(), p.y() - self._overlay_pos.y())
            self.setCursor(Qt.ClosedHandCursor)
            self.update()
            return
        if not self._sub_enabled or self._image is None:
            super().mousePressEvent(event)
            return
        if not self._region_edit_enabled:
            # 挂机/转发中：识别区与小地图禁止拖动、缩放、右键清除
            return
        if event.button() == Qt.RightButton:
            # 右键只清除「当前拖框目标」，另一侧保持不变
            if self._sub_rect is not None:
                if self._draw_target == "recognition":
                    self._recog_rect = None
                    self.update()
                    self.sub_region_changed.emit(None)
                elif self._draw_target == "combat_fence":
                    self._combat_fence_rect = None
                    self.update()
                    self.combat_fence_changed.emit(None)
                else:
                    name = self._zone_target
                    self._zones.pop(name, None)
                    self.update()
                    self.zone_changed.emit(name, None)
            return
        if event.button() != Qt.LeftButton:
            super().mousePressEvent(event)
            return

        pos = event.position()
        p = self._widget_to_image(pos)
        if (self._draw_target == "combat_fence"
                and self._combat_fence_bounds is not None
                and self._sub_rect is None
                and not self._combat_fence_bounds.contains(p)):
            return
        mode = "new"
        if self._sub_rect is not None and not self._sub_rect.isEmpty():
            inner = self._image_to_widget(self._sub_rect)
            tol_x = min(8.0, inner.width() / 4.0)
            tol_y = min(8.0, inner.height() / 4.0)
            if inner.adjusted(-tol_x, -tol_y, tol_x, tol_y).contains(pos):
                dl = abs(pos.x() - inner.left())
                dr = abs(pos.x() - inner.right())
                dt = abs(pos.y() - inner.top())
                db = abs(pos.y() - inner.bottom())
                near_l = dl <= tol_x and dl <= dr
                near_r = dr <= tol_x and dr < dl
                near_t = dt <= tol_y and dt <= db
                near_b = db <= tol_y and db < dt
                if near_l or near_r or near_t or near_b:
                    # 只移动被抓住的那条（几条）边，其余边保持不动
                    mode = "resize"
                    self._resize_edges = (near_l, near_r, near_t, near_b)
                    self._drag_rect = QRectF(self._sub_rect)
                else:
                    mode = "move"
                    self._drag_offset = QPointF(p.x() - self._sub_rect.x(),
                                                p.y() - self._sub_rect.y())

        self._drag_mode = mode
        if mode == "new":
            self._drag_anchor = p
            self._drag_preview = QRectF(p, p)
        else:
            self._drag_preview = QRectF(self._sub_rect)
        self.update()

    def _preview_for(self, mode: str, p: QPointF) -> QRectF:
        if mode == "new":
            rect = self._rect_between(self._drag_anchor, p)
            return (self._clamp_draw_rect(rect)
                    if self._draw_target == "combat_fence" else self._clamp_rect(rect))
        if mode == "resize" and self._drag_rect is not None:
            r = QRectF(self._drag_rect)
            near_l, near_r, near_t, near_b = self._resize_edges
            x1, x2 = r.left(), r.right()
            y1, y2 = r.top(), r.bottom()
            if near_l:
                x1 = p.x()
            if near_r:
                x2 = p.x()
            if near_t:
                y1 = p.y()
            if near_b:
                y2 = p.y()
            out = self._rect_between(QPointF(x1, y1), QPointF(x2, y2))
            # 防止拖过头后宽度/高度为 0，至少保留 2px 以便继续操作
            if out.width() < 2:
                out.setWidth(2)
            if out.height() < 2:
                out.setHeight(2)
            return (self._clamp_draw_rect(out)
                    if self._draw_target == "combat_fence" else self._clamp_rect(out))
        if mode == "move" and self._sub_rect is not None:
            iw, ih = self._image_size()
            if self._draw_target == "combat_fence" and self._combat_fence_bounds is not None:
                iw = self._combat_fence_bounds.right()
                ih = self._combat_fence_bounds.bottom()
            w, h = self._sub_rect.width(), self._sub_rect.height()
            min_x = (self._combat_fence_bounds.left()
                     if self._draw_target == "combat_fence"
                     and self._combat_fence_bounds is not None else 0.0)
            min_y = (self._combat_fence_bounds.top()
                     if self._draw_target == "combat_fence"
                     and self._combat_fence_bounds is not None else 0.0)
            x = min(max(p.x() - self._drag_offset.x(), min_x), max(min_x, iw - w))
            y = min(max(p.y() - self._drag_offset.y(), min_y), max(min_y, ih - h))
            return QRectF(x, y, w, h)
        return QRectF(self._sub_rect) if self._sub_rect is not None else QRectF()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        # ---- 画绳子预览：只有 Y 跟随鼠标（X 锁定第一点，保证线是垂直的）----
        if self._rope_mode and self._rope_draw_pending and self._image is not None:
            p = self._widget_to_image(event.position())
            self._rope_hover_y = p.y()
            self.update()
            return
        # ---- 安全区拖框预览 ----
        if getattr(self, "_safe_zone_dragging", False) and self._image is not None:
            p = self._widget_to_image(event.position())
            anchor = getattr(self, "_safe_zone_drag_anchor", p)
            self._safe_zone_preview = self._clamp_rect(
                self._rect_between(anchor, p))
            self.update()
            return
        if self._overlay_drag and self._image is not None and self.has_overlay():
            p = self._widget_to_image(event.position(), clamp=False)
            self._overlay_pos = QPointF(
                p.x() - self._overlay_drag_offset.x(),
                p.y() - self._overlay_drag_offset.y())
            self._clamp_overlay()
            self.update()
            return
        if self._drag_mode is not None and self._image is not None:
            p = self._widget_to_image(event.position())
            self._drag_preview = self._preview_for(self._drag_mode, p)
            self.update()
            return
        self._update_hover_cursor(event.position())
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        # ---- 安全区拖框完成 ----
        if getattr(self, "_safe_zone_dragging", False):
            if event.button() != Qt.LeftButton:
                self._safe_zone_dragging = False
                self._safe_zone_preview = None
                super().mouseReleaseEvent(event)
                return
            self._safe_zone_dragging = False
            rect = self._safe_zone_preview
            self._safe_zone_preview = None
            if rect is not None:
                r = self._clamp_rect(rect)
                if r.width() >= 2 and r.height() >= 2:
                    # 最多保留两个安全区
                    if len(self._safe_zones) >= 2:
                        self._safe_zones.clear()
                    self._safe_zones.append(r)
                    # 画满两个后自动退出模式
                    if len(self._safe_zones) >= 2:
                        self._safe_zone_mode = False
                        self.setCursor(Qt.ArrowCursor)
                    self.safe_zones_changed.emit(self.safe_zones() or None)
            self.update()
            return
        if self._overlay_drag:
            self._overlay_drag = False
            self._clamp_overlay()
            self.update()
            self.overlay_moved.emit(self.overlay_position())
            self._update_hover_cursor(event.position())
            return
        if self._drag_mode is None or event.button() != Qt.LeftButton:
            super().mouseReleaseEvent(event)
            return
        mode = self._drag_mode
        rect = self._preview_for(mode, self._widget_to_image(event.position()))
        self._drag_mode = None
        self._drag_rect = None
        self._drag_preview = None
        if rect is None:
            self.update()
            return
        r = (self._clamp_draw_rect(rect) if self._draw_target == "combat_fence"
             else self._clamp_rect(rect))
        qr = QRect(int(round(r.x())), int(round(r.y())),
                   int(round(r.width())), int(round(r.height())))
        if qr.width() < 2 or qr.height() < 2:
            # 只是点了一下（没拖出面积），保持原状
            self.update()
            return
        self._sub_rect = QRectF(qr)
        self.update()
        # 一次拖框只发一种信号：识别区域 或 小地图区域，互不覆盖
        if self._draw_target == "recognition":
            self.sub_region_changed.emit(qr)
        elif self._draw_target == "combat_fence":
            self.combat_fence_changed.emit(qr)
        else:
            self.zone_changed.emit(self._zone_target, qr)

    def _update_hover_cursor(self, pos: QPointF) -> None:
        if self._pick_mode:
            self.setCursor(Qt.CrossCursor)
            return
        if (self._image is not None and self.has_overlay()
                and self._overlay_widget_rect().contains(pos)):
            self.setCursor(Qt.OpenHandCursor)
            return
        if not self._sub_enabled:
            self.setCursor(Qt.ArrowCursor)
            return
        if self._sub_rect is None or self._image is None:
            self.setCursor(Qt.CrossCursor)
            return
        inner = self._image_to_widget(self._sub_rect)
        tol_x = min(8.0, inner.width() / 4.0)
        tol_y = min(8.0, inner.height() / 4.0)
        if inner.adjusted(-tol_x, -tol_y, tol_x, tol_y).contains(pos):
            if (abs(pos.x() - inner.left()) <= tol_x or abs(pos.x() - inner.right()) <= tol_x
                    or abs(pos.y() - inner.top()) <= tol_y or abs(pos.y() - inner.bottom()) <= tol_y):
                self.setCursor(Qt.SizeFDiagCursor)
            elif inner.contains(pos):
                self.setCursor(Qt.SizeAllCursor)
            else:
                self.setCursor(Qt.CrossCursor)
        else:
            self.setCursor(Qt.CrossCursor)

    # ------------------------------------------------------------------ #
    def zoom(self) -> float:
        return self._zoom

    def view_rect(self) -> QRectF | None:
        """当前锁定的视图区域（图像像素）；None 表示未锁定。"""
        return self._view_rect

    def set_view_rect(self, rect) -> None:
        """锁定/解除预览视图：rect 为图像像素 (x, y, w, h)，None 解除锁定。

        锁定后只等比自适应显示该区域（识别区），控件随可视区伸缩，不可缩放/滚动。
        """
        if rect is None:
            self._view_rect = None
            self.setMinimumSize(*self._min_size)
            self.setMaximumSize(16777215, 16777215)
            self._apply_zoom_size()
            self.update()
            return
        try:
            x, y, w, h = (float(v) for v in rect)
        except (TypeError, ValueError):
            return
        self._view_rect = QRectF(x, y, max(1.0, w), max(1.0, h))
        # 解除 setFixedSize 的最小/最大约束，让外层滚动区按可视区铺满控件
        self.setMinimumSize(0, 0)
        self.setMaximumSize(16777215, 16777215)
        self.update()

    def set_zoom(self, zoom: float) -> None:
        """设置预览缩放；1.0 表示按图像 1:1 像素显示。"""
        if self._view_rect is not None:
            return
        try:
            z = max(0.1, min(8.0, float(zoom)))
        except (TypeError, ValueError):
            return
        if abs(z - self._zoom) < 1e-6:
            return
        self._zoom = z
        self._apply_zoom_size()
        self.zoom_changed.emit(z)
        self.update()

    def _apply_zoom_size(self) -> None:
        """控件尺寸 = 图像尺寸 × 缩放，外层滚动区负责滚动查看。"""
        if self._view_rect is not None:
            return
        if self._image is None:
            return
        iw, ih = self._image.width(), self._image.height()
        if iw <= 0 or ih <= 0:
            return
        w = max(1, int(round(iw * self._zoom)))
        h = max(1, int(round(ih * self._zoom)))
        if self.width() != w or self.height() != h:
            self.setFixedSize(w, h)

    def wheelEvent(self, event) -> None:  # noqa: N802
        if self._view_rect is not None:
            # 识别区锁定: 不缩放、不向外层滚动区传递滚动
            event.accept()
            return
        # Ctrl + 滚轮缩放；不按 Ctrl 时交给外层滚动区滚动
        if event.modifiers() & Qt.ControlModifier:
            delta = event.angleDelta().y()
            if delta:
                self.set_zoom(self._zoom * (1.25 if delta > 0 else 0.8))
                event.accept()
                return
        super().wheelEvent(event)

    def _image_rect(self) -> QRectF:
        if self._image is None:
            return QRectF()
        iw, ih = self._image.width(), self._image.height()
        if iw <= 0 or ih <= 0:
            return QRectF()
        if self._view_rect is not None:
            # 锁定视图：把识别区等比自适应到控件内，整帧目标按同一比例/偏移摆放；
            # 各绘制函数继续以 target + scale 换算，超出可视区的部分由 Qt 自动裁剪
            vr = self._view_rect
            vw, vh = max(1.0, vr.width()), max(1.0, vr.height())
            cw, ch = float(self.width()), float(self.height())
            s = min(cw / vw, ch / vh)
            ox = (cw - vw * s) / 2.0
            oy = (ch - vh * s) / 2.0
            return QRectF(ox - vr.x() * s, oy - vr.y() * s, iw * s, ih * s)
        w, h = iw * self._zoom, ih * self._zoom
        # 控件尺寸跟随图像；仅在图像小于控件时居中
        x = max(0.0, (self.width() - w) / 2.0)
        y = max(0.0, (self.height() - h) / 2.0)
        return QRectF(x, y, w, h)

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.Antialiasing, True)
            painter.fillRect(self.rect(), QColor(11, 15, 22))

            if self._image is None:
                painter.setPen(QColor(110, 128, 150))
                painter.setFont(QFont("Microsoft YaHei", 11))
                painter.drawText(
                    self.rect(),
                    Qt.AlignCenter,
                    "点击「选择屏幕区域」开始\n"
                    "支持屏幕抓取与窗口抓取",
                )
                return

            target = self._image_rect()
            vis = target.intersected(QRectF(self.rect()))
            if vis.isEmpty():
                vis = target
            # zoom == 1 时目标尺寸与原图一致，没有缩放，平滑缩放器无意义且白吃 CPU。
            # zoom != 1 时开平滑，否则锯齿/发虚；实测只多约 1ms/帧。
            scale = target.width() / max(1, self._image.width())
            smooth = abs(scale - 1.0) > 0.001
            if smooth:
                painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
            painter.drawImage(target, self._image)
            if smooth:
                painter.setRenderHint(QPainter.SmoothPixmapTransform, False)

            # 采集卡识别区域：画在画面之上、检测框之下
            self._paint_recognition_region(painter, target)
            # 巡图叠加层画在帧之上、检测框/子区域之下（不参与识别）
            self._paint_overlay(painter, target)
            # shapes 轨迹也画在检测框/攻击范围/UM 光标下面，避免挡住关键信息
            self._paint_trajectory(painter, target)

            # —— 成员变量缓存，避免每帧 new QFont / QFontMetrics ——
            if self._detect_font is None:
                self._detect_font = QFont("Segoe UI", 9)
                self._detect_font.setBold(True)
                self._detect_font_metrics = None   # painter.fontMetrics() 是按 painter 当前 font 算的
            if self._badge_font is None:
                self._badge_font = QFont("Microsoft YaHei", 9, QFont.Bold)

            painter.setFont(self._detect_font)
            metrics = painter.fontMetrics()
            # 检测框只描边不填充：显式复位画刷，防止上层（轨迹等）遗留实心刷
            painter.setBrush(Qt.NoBrush)

            for det in self._detections:
                if det.get("hidden"):
                    continue
                color = QColor(det["color"]) if det.get("color") else class_color(det["cls_id"])
                x1, y1, x2, y2 = det["xyxy"]
                rect = QRectF(
                    target.x() + x1 * scale, target.y() + y1 * scale,
                    max(2.0, (x2 - x1) * scale), max(2.0, (y2 - y1) * scale),
                )
                painter.setPen(QPen(color, 2))
                if det.get("ellipse"):
                    painter.drawEllipse(rect)
                else:
                    painter.drawRect(rect)

                label = det.get("display_label") or f"{det['name']} {det['conf']:.2f}"
                tw = metrics.horizontalAdvance(label) + 14
                th = metrics.height() + 6
                top = rect.top() - th - 2
                if top < target.top():
                    top = rect.top() + 2
                label_rect = QRectF(rect.left(), top, tw, th)
                bg = QColor(color)
                bg.setAlpha(225)
                painter.fillRect(label_rect, bg)
                painter.setPen(QColor(10, 12, 16))
                painter.drawText(label_rect.adjusted(5, 0, -5, 0), Qt.AlignVCenter | Qt.AlignLeft, label)

            self._paint_patrol_rects(painter, target)
            self._paint_attack_rects(painter, target)
            self._paint_sub_region(painter, target)
            self._paint_combat_fence(painter, target)
            self._paint_platform(painter, target)
            self._paint_minimap_me(painter, target)
            self._paint_pointer_trail(painter, target)
            self._paint_um_cursor(painter, target)
            self._paint_legend(painter, vis)
            # 双层挂机：安全区（画在检测框之上、绳子之下）
            self._paint_safe_zones(painter, target)
            # 双层挂机：绳子（最上层，黄色粗实线）+ 瞬移点（紫色）
            self._paint_rope(painter, target)
            self._paint_teleport_points(painter, target)
            self._paint_drop_points(painter, target)

            if self._badge:
                painter.setFont(self._badge_font)
                metrics = painter.fontMetrics()
                w = metrics.horizontalAdvance(self._badge) + 18
                h = metrics.height() + 8
                box = QRectF(vis.right() - w - 8, vis.top() + 8, w, h)
                painter.fillRect(box, QColor(232, 168, 62, 235))
                painter.setPen(QColor(25, 20, 8))
                painter.drawText(box, Qt.AlignCenter, self._badge)
        finally:
            painter.end()

    def _paint_sub_region(self, painter: QPainter, target: QRectF) -> None:
        iw, _ = self._image_size()
        if iw <= 0:
            return
        scale = target.width() / iw
        for name in self.ZONE_NAMES:
            rect_img = self._zones.get(name)
            if (self._draw_target == "zone" and name == self._zone_target
                    and self._drag_preview is not None):
                rect_img = self._drag_preview
            if rect_img is None or rect_img.isEmpty():
                continue
            self._paint_one_zone(painter, target, rect_img, name, scale)

    def _paint_attack_rects(self, painter: QPainter, target: QRectF) -> None:
        """realme 攻击范围：橙色虚线框 + 标签（不填充，避免遮挡检测框）。"""
        if not self._attack_rects:
            return
        iw, _ = self._image_size()
        if iw <= 0:
            return
        scale = target.width() / iw
        pen = QPen(QColor(255, 140, 40), 2)
        pen.setStyle(Qt.DashLine)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        painter.setFont(self._font_yahei(True))
        metrics = painter.fontMetrics()
        for rect_img in self._attack_rects:
            wr = QRectF(target.x() + rect_img.x() * scale,
                        target.y() + rect_img.y() * scale,
                        rect_img.width() * scale, rect_img.height() * scale)
            painter.drawRect(wr)
            label = "攻击范围"
            tw = metrics.horizontalAdvance(label) + 12
            th = metrics.height() + 4
            box = QRectF(wr.left(), max(target.top(), wr.top() - th - 2), tw, th)
            painter.fillRect(box, QColor(255, 140, 40, 220))
            painter.setPen(QColor(30, 18, 6))
            painter.drawText(box.adjusted(5, 0, -5, 0), Qt.AlignVCenter | Qt.AlignLeft, label)
            pen = QPen(QColor(255, 140, 40), 2)
            pen.setStyle(Qt.DashLine)
            painter.setPen(pen)

    def _paint_patrol_rects(self, painter: QPainter, target: QRectF) -> None:
        """平台巡逻寻怪范围：蓝色实线方框 + 标签（与橙色攻击范围分开画）。"""
        if not self._patrol_rects:
            return
        iw, _ = self._image_size()
        if iw <= 0:
            return
        scale = target.width() / iw
        painter.setFont(self._font_yahei(True))
        metrics = painter.fontMetrics()
        painter.setBrush(Qt.NoBrush)
        for rect_img in self._patrol_rects:
            wr = QRectF(target.x() + rect_img.x() * scale,
                        target.y() + rect_img.y() * scale,
                        rect_img.width() * scale, rect_img.height() * scale)
            painter.setPen(QPen(QColor(70, 170, 255), 2))
            painter.drawRect(wr)
            label = "寻怪范围"
            tw = metrics.horizontalAdvance(label) + 12
            th = metrics.height() + 4
            box = QRectF(wr.left(), max(target.top(), wr.top() - th - 2), tw, th)
            painter.fillRect(box, QColor(70, 170, 255, 220))
            painter.setPen(QColor(6, 20, 32))
            painter.drawText(box.adjusted(5, 0, -5, 0), Qt.AlignVCenter | Qt.AlignLeft, label)

    def _paint_one_zone(self, painter: QPainter, target: QRectF, rect_img: QRectF,
                        name: str, scale: float) -> None:
        wr = QRectF(target.x() + rect_img.x() * scale, target.y() + rect_img.y() * scale,
                    rect_img.width() * scale, rect_img.height() * scale)
        color = QColor(self.ZONE_COLORS.get(name, QColor(64, 224, 208)))
        active = name == self._zone_target
        fill = QColor(color)
        fill.setAlpha(42 if active else 26)
        painter.fillRect(wr, fill)

        pen = QPen(color, 2)
        pen.setStyle(Qt.SolidLine if active else Qt.DashLine)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        painter.drawRect(wr)

        if active:
            # 四角手柄提示可拖拽调整（只有当前编辑的区域显示）
            painter.setPen(QPen(color, 1))
            painter.setBrush(color)
            hs = 5.0
            for cx, cy in ((wr.left(), wr.top()), (wr.right(), wr.top()),
                           (wr.left(), wr.bottom()), (wr.right(), wr.bottom())):
                painter.drawRect(QRectF(cx - hs / 2, cy - hs / 2, hs, hs))
            painter.setBrush(Qt.NoBrush)

        # 中心十字：脚本点击子区域中心时落在这里
        cx, cy = wr.center().x(), wr.center().y()
        painter.setPen(QPen(color, 1))
        painter.drawLine(QPointF(cx - 7, cy), QPointF(cx + 7, cy))
        painter.drawLine(QPointF(cx, cy - 7), QPointF(cx, cy + 7))

        # 尺寸标签：直接带上区域名，两个框一眼区分
        painter.setFont(self._font_yahei(True))
        metrics = painter.fontMetrics()
        label = (f"{self.ZONE_LABELS.get(name, name)} "
                 f"{int(round(rect_img.width()))}×{int(round(rect_img.height()))}")
        tw = metrics.horizontalAdvance(label) + 14
        th = metrics.height() + 6
        top = wr.top() - th - 2
        if top < target.top():
            top = wr.top() + 2
        label_rect = QRectF(wr.left(), top, tw, th)
        bg = QColor(color)
        bg.setAlpha(232)
        painter.fillRect(label_rect, bg)
        painter.setPen(QColor(6, 18, 22))
        painter.drawText(label_rect.adjusted(5, 0, -5, 0),
                         Qt.AlignVCenter | Qt.AlignLeft, label)

    def _paint_legend(self, painter: QPainter, target: QRectF) -> None:
        if not self._legend:
            return
        painter.setFont(self._font_yahei(False))
        metrics = painter.fontMetrics()
        row_h = metrics.height() + 6
        width = max(
            metrics.horizontalAdvance(f"{name}  ×{count}") for name, _, count in self._legend
        ) + 46
        height = row_h * (len(self._legend) + 1) + 10
        panel = QRectF(target.left() + 10, target.bottom() - height - 10, width, height)
        painter.fillRect(panel, QColor(8, 12, 18, 210))
        painter.setPen(QPen(QColor(70, 90, 115), 1))
        painter.drawRect(panel)

        painter.setFont(self._font_yahei(True))
        painter.setPen(QColor(196, 214, 235))
        painter.drawText(
            QRectF(panel.left() + 8, panel.top() + 5, panel.width() - 16, row_h - 4),
            Qt.AlignVCenter | Qt.AlignLeft,
            "类别图例",
        )
        painter.setFont(self._font_yahei(False))
        y = panel.top() + 5 + row_h
        for name, color, count in self._legend:
            swatch = QRectF(panel.left() + 9, y + 3, 12, 12)
            painter.fillRect(swatch, color)
            painter.setPen(QColor(226, 238, 250))
            painter.drawText(
                QRectF(panel.left() + 27, y, panel.width() - 35, row_h - 4),
                Qt.AlignVCenter | Qt.AlignLeft,
                f"{name}  ×{count}",
            )
            y += row_h

    # 供主窗口换算
    def image_display_rect(self) -> QRect:
        r = self._image_rect()
        return QRect(int(r.x()), int(r.y()), int(r.width()), int(r.height()))

    # ---------------- 双层挂机：绳子 / 安全区绘制 ----------------- #
    def _paint_rope(self, painter: QPainter, target: QRectF) -> None:
        """绳子：黄色实线 + 端点标记 + 编号（支持多根）。"""
        iw, _ = self._image_size()
        if iw <= 0 or target.isEmpty():
            return
        scale = target.width() / iw
        painter.setFont(self._font_yahei(True))
        ropes = list(self._rope_lines)
        if self._rope_p1 is not None and self._rope_p2 is not None:
            ropes.append((self._rope_p1, self._rope_p2))
        for idx, (p1, p2) in enumerate(ropes, 1):
            cx1 = target.x() + p1.x() * scale
            cy1 = target.y() + p1.y() * scale
            cx2 = target.x() + p2.x() * scale
            cy2 = target.y() + p2.y() * scale
            pen = QPen(QColor(255, 230, 60, 255), 2)
            pen.setCapStyle(Qt.RoundCap)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawLine(QPointF(cx1, cy1), QPointF(cx2, cy2))
            pen2 = QPen(QColor(255, 255, 255, 160), 1)
            painter.setPen(pen2)
            painter.drawLine(QPointF(cx1, cy1), QPointF(cx2, cy2))
            painter.setPen(QPen(QColor(255, 230, 60), 1))
            painter.setBrush(QColor(255, 230, 60, 240))
            for cx, cy in ((cx1, cy1), (cx2, cy2)):
                painter.drawEllipse(QRectF(cx - 5, cy - 5, 10, 10))
            painter.setPen(QPen(QColor(80, 60, 0, 220), 1))
            painter.drawText(QPointF(cx1 + 6, cy1 - 6), f"绳{idx}")
        # 画绳子模式中已点了第一个端点：竖直虚线预览（X 锁定，只跟 Y）
        if self._rope_draw_pending and self._rope_p1 is not None:
            cx = target.x() + self._rope_p1.x() * scale
            cy = target.y() + self._rope_p1.y() * scale
            hy = self._rope_hover_y if self._rope_hover_y is not None else self._rope_p1.y()
            cyh = target.y() + hy * scale
            pen_prev = QPen(QColor(255, 220, 80, 200), 1)
            pen_prev.setStyle(Qt.DashLine)
            painter.setPen(pen_prev)
            painter.setBrush(Qt.NoBrush)
            painter.drawLine(QPointF(cx, cy), QPointF(cx, cyh))
            painter.setPen(QPen(QColor(255, 220, 80, 220), 2))
            painter.setBrush(QColor(255, 220, 80, 220))
            painter.drawEllipse(QRectF(cx - 4, cy - 4, 8, 8))

    def _paint_teleport_points(self, painter: QPainter, target: QRectF) -> None:
        """瞬移点：紫色十字圆环 + 编号。"""
        if not self._tp_points:
            return
        iw, _ = self._image_size()
        if iw <= 0 or target.isEmpty():
            return
        scale = target.width() / iw
        painter.setFont(self._font_yahei(True))
        for idx, p in enumerate(self._tp_points, 1):
            cx = target.x() + p.x() * scale
            cy = target.y() + p.y() * scale
            painter.setPen(QPen(QColor(235, 90, 255, 245), 2))
            painter.setBrush(Qt.NoBrush)
            painter.drawEllipse(QRectF(cx - 6, cy - 6, 12, 12))
            painter.drawLine(QPointF(cx - 8, cy), QPointF(cx + 8, cy))
            painter.drawLine(QPointF(cx, cy - 8), QPointF(cx, cy + 8))
            painter.setPen(QPen(QColor(120, 0, 140, 230), 1))
            painter.drawText(QPointF(cx + 8, cy - 7), f"瞬{idx}")

    def _paint_drop_points(self, painter: QPainter, target: QRectF) -> None:
        """下跳点：橙色向下三角 + 编号。"""
        if not self._drop_points:
            return
        iw, _ = self._image_size()
        if iw <= 0 or target.isEmpty():
            return
        scale = target.width() / iw
        painter.setFont(self._font_yahei(True))
        for idx, p in enumerate(self._drop_points, 1):
            cx = target.x() + p.x() * scale
            cy = target.y() + p.y() * scale
            painter.setPen(QPen(QColor(255, 165, 40, 245), 2))
            painter.setBrush(QColor(255, 165, 40, 70))
            painter.drawPolygon(QPolygonF([
                QPointF(cx - 6, cy - 5), QPointF(cx + 6, cy - 5),
                QPointF(cx, cy + 7)]))
            painter.setBrush(Qt.NoBrush)
            painter.drawLine(QPointF(cx - 7, cy - 8), QPointF(cx + 7, cy - 8))
            painter.setPen(QPen(QColor(150, 85, 0, 230), 1))
            painter.drawText(QPointF(cx + 8, cy - 5), f"跳{idx}")

    def _paint_safe_zones(self, painter: QPainter, target: QRectF) -> None:
        """安全区：绿色半透明填充 + 实线边框 + 标签（两个）。"""
        if not self._safe_zones and self._safe_zone_preview is None:
            return
        iw, _ = self._image_size()
        if iw <= 0 or target.isEmpty():
            return
        scale = target.width() / iw
        painter.setFont(self._font_yahei(True))
        metrics = painter.fontMetrics()
        colors = [QColor(60, 230, 100), QColor(60, 200, 230)]
        idx = 0
        for rect_img in self._safe_zones:
            color = colors[idx % len(colors)]
            wr = QRectF(target.x() + rect_img.x() * scale,
                        target.y() + rect_img.y() * scale,
                        rect_img.width() * scale, rect_img.height() * scale)
            fill = QColor(color)
            fill.setAlpha(50)
            painter.fillRect(wr, fill)
            pen = QPen(color, 2)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawRect(wr)
            idx += 1
        # 正在拖框的预览安全区
        if self._safe_zone_preview is not None:
            rect_img = self._safe_zone_preview
            color = colors[len(self._safe_zones) % len(colors)]
            wr = QRectF(target.x() + rect_img.x() * scale,
                        target.y() + rect_img.y() * scale,
                        rect_img.width() * scale, rect_img.height() * scale)
            pen = QPen(color, 2)
            pen.setStyle(Qt.DashLine)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawRect(wr)
