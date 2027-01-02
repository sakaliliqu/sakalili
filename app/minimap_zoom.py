"""小地图放大选点窗口：把选好的小地图区域放大 2~6 倍，方便点平台中心。

点击坐标严格按“图像像素 → 画布像素 = 原图 × zoom + 居中偏移”换算，
换算结果是小地图局部坐标（与平台中心、黄菱形标记同一坐标系）。
"""

from __future__ import annotations

import numpy as np
from PySide6.QtCore import QPointF, QRectF, QTimer, Qt, Signal
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)


class MinimapZoomCanvas(QWidget):
    picked = Signal(float, float)      # 小地图局部坐标（center/rest）
    ropes_changed = Signal(object)     # [(x1,y1,x2,y2), ...]
    teleports_changed = Signal(object)  # [(x,y), ...]
    drops_changed = Signal(object)      # [(x,y), ...] 下跳点
    safe_ready = Signal(float, float, float, float)   # (x,y,w,h)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._image: QImage | None = None
        self._zoom = 3
        self._center: QPointF | None = None
        self._radius = 0.0
        self._mode = "pick"       # pick / rope / safe / tp / drop
        # rope 模式
        self._rope_p1: QPointF | None = None       # 点第一个端点
        self._rope_pending: bool = False            # True = 已点第一个等第二个
        self._ropes: list[tuple[QPointF, QPointF]] = []   # 已完成的绳子（多根）
        self._rope_hover_y: float | None = None     # 画绳预览：鼠标当前 Y（绳子强制垂直）
        # tp 模式（瞬移点，小地图局部坐标，多个单点）
        self._tp_points: list[QPointF] = []
        # drop 模式（下跳点，上层→下层用，多个单点）
        self._drop_points: list[QPointF] = []
        # safe 模式
        self._safe_anchor: QPointF | None = None
        self._safe_dragging = False
        self._safe_preview: QRectF | None = None
        self._safe_list: list[QRectF] = []          # 最多两个安全区
        self.setMinimumSize(320, 320)
        self.setMouseTracking(True)
        self.setCursor(Qt.CrossCursor)

    def set_image(self, image: QImage | None) -> None:
        self._image = image
        if image is not None and not image.isNull():
            self.setMinimumSize(image.width() * self._zoom + 24,
                                image.height() * self._zoom + 24)
        self.update()

    def set_zoom(self, zoom: int) -> None:
        self._zoom = max(1, int(zoom))
        if self._image is not None and not self._image.isNull():
            self.setMinimumSize(self._image.width() * self._zoom + 24,
                                self._image.height() * self._zoom + 24)
        self.update()

    def zoom_value(self) -> int:
        return self._zoom

    def set_marker(self, center, radius: float = 0.0) -> None:
        if center is None:
            self._center = None
        elif isinstance(center, QPointF):
            self._center = QPointF(center)
        else:
            self._center = QPointF(float(center[0]), float(center[1]))
        self._radius = max(0.0, float(radius or 0.0))
        self.update()

    def set_mode(self, mode: str) -> None:
        """切换交互模式：pick / rope / safe / tp / drop。只影响鼠标交互，不影响持久数据。"""
        mode = str(mode or "pick")
        if mode not in ("pick", "rope", "safe", "tp", "drop"):
            mode = "pick"
        # 每次切模式都清交互态（pending/dragging/preview），但 **不清** 持久数据
        # _ropes / _tp_points / _safe_list 是从 key_config 恢复的
        self._mode = mode
        self._rope_p1 = None
        self._rope_pending = False
        self._rope_hover_y = None
        self._safe_anchor = None
        self._safe_dragging = False
        self._safe_preview = None
        self.update()

    def set_safe_list(self, zones) -> None:
        """加载已有的安全区到画布上显示（最多两个）。
        支持 dict（有 x/y/w/h key）和 tuple/list (x,y,w,h) 两种输入。"""
        self._safe_list.clear()
        if zones:
            for z in zones[:2]:
                try:
                    if isinstance(z, dict):
                        x, y = float(z.get("x", 0)), float(z.get("y", 0))
                        w, h = float(z.get("w", 0)), float(z.get("h", 0))
                    else:
                        # tuple / list: (x, y, w, h)
                        x, y, w, h = float(z[0]), float(z[1]), float(z[2]), float(z[3])
                    self._safe_list.append(
                        QRectF(x, y, max(1.0, w), max(1.0, h)))
                except (AttributeError, TypeError, ValueError, IndexError):
                    continue
        self.update()

    def safe_list_local(self) -> list[tuple[float, float, float, float]]:
        out = []
        for r in self._safe_list:
            out.append((r.x(), r.y(), r.width(), r.height()))
        return out

    def clear_safe_last(self) -> None:
        if self._safe_list:
            self._safe_list.pop()
            self.update()

    def set_ropes(self, ropes) -> None:
        """加载已有绳子列表（支持 dict 的 p1/p2 或 (x1,y1,x2,y2)）。"""
        self._ropes.clear()
        for r in ropes or []:
            try:
                if isinstance(r, dict):
                    p1, p2 = r.get("p1"), r.get("p2")
                    a = QPointF(float(p1[0]), float(p1[1]))
                    b = QPointF(float(p2[0]), float(p2[1]))
                else:
                    a = QPointF(float(r[0]), float(r[1]))
                    b = QPointF(float(r[2]), float(r[3]))
                self._ropes.append((a, b))
            except (TypeError, ValueError, IndexError):
                continue
        self.update()

    def ropes_local(self) -> list[tuple[float, float, float, float]]:
        return [(a.x(), a.y(), b.x(), b.y()) for a, b in self._ropes]

    def clear_rope(self) -> None:
        """清除所有绳子 + 交互态。"""
        self._ropes.clear()
        self._rope_p1 = None
        self._rope_pending = False
        self._rope_hover_y = None
        self.update()

    def set_teleports(self, points) -> None:
        """加载已有瞬移点（小地图局部坐标，(x,y) 或 dict）。"""
        self._tp_points.clear()
        for p in points or []:
            try:
                if isinstance(p, dict):
                    self._tp_points.append(
                        QPointF(float(p.get("x") or 0), float(p.get("y") or 0)))
                else:
                    self._tp_points.append(
                        QPointF(float(p[0]), float(p[1])))
            except (TypeError, ValueError, IndexError):
                continue
        self.update()

    def teleports_local(self) -> list[tuple[float, float]]:
        return [(p.x(), p.y()) for p in self._tp_points]

    def clear_teleports(self) -> None:
        self._tp_points.clear()
        self.update()

    def set_drops(self, points) -> None:
        """加载已有下跳点（小地图局部坐标，(x,y) 或 dict）。"""
        self._drop_points.clear()
        for p in points or []:
            try:
                if isinstance(p, dict):
                    self._drop_points.append(
                        QPointF(float(p.get("x") or 0), float(p.get("y") or 0)))
                else:
                    self._drop_points.append(
                        QPointF(float(p[0]), float(p[1])))
            except (TypeError, ValueError, IndexError):
                continue
        self.update()

    def drops_local(self) -> list[tuple[float, float]]:
        return [(p.x(), p.y()) for p in self._drop_points]

    def clear_drops(self) -> None:
        self._drop_points.clear()
        self.update()

    def image_origin(self) -> QPointF:
        if self._image is None:
            return QPointF()
        w = self._image.width() * self._zoom
        h = self._image.height() * self._zoom
        return QPointF((self.width() - w) / 2.0, (self.height() - h) / 2.0)

    def _widget_to_local(self, pos: QPointF) -> QPointF | None:
        """把窗口坐标换成小地图局部图像坐标（越界返回 None）。"""
        if self._image is None:
            return None
        origin = self.image_origin()
        lx = (pos.x() - origin.x()) / self._zoom
        ly = (pos.y() - origin.y()) / self._zoom
        if 0 <= lx < self._image.width() and 0 <= ly < self._image.height():
            return QPointF(lx, ly)
        return None

    def _rect_between(self, a: QPointF, b: QPointF) -> QRectF:
        x1, y1 = min(a.x(), b.x()), min(a.y(), b.y())
        x2, y2 = max(a.x(), b.x()), max(a.y(), b.y())
        return QRectF(x1, y1, max(1.0, x2 - x1), max(1.0, y2 - y1))

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(18, 18, 20))
        if self._image is None or self._image.isNull():
            painter.setPen(QColor(150, 150, 150))
            painter.drawText(self.rect(), Qt.AlignCenter, "还没有小地图画面")
            return
        origin = self.image_origin()
        target = QRectF(origin.x(), origin.y(),
                        self._image.width() * self._zoom,
                        self._image.height() * self._zoom)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, False)
        painter.drawImage(target, self._image)
        painter.setPen(QPen(QColor(70, 70, 78), 1))
        painter.setBrush(Qt.NoBrush)
        painter.drawRect(target)

        scale = self._zoom

        # --- pick 模式标记（已有平台中心/休息点）---
        if self._mode == "pick" and self._center is not None:
            cx = origin.x() + self._center.x() * scale
            cy = origin.y() + self._center.y() * scale
            pen = QPen(QColor(64, 220, 255, 235), 1)
            pen.setStyle(Qt.DashLine)
            painter.setPen(pen)
            if self._radius > 0:
                r = self._radius * scale
                painter.drawEllipse(QRectF(cx - r, cy - r, r * 2, r * 2))
            painter.setPen(QPen(QColor(64, 220, 255), 2))
            painter.drawLine(QPointF(cx - 7, cy), QPointF(cx + 7, cy))
            painter.drawLine(QPointF(cx, cy - 7), QPointF(cx, cy + 7))

        # --- 完整绳子（任何模式下都画，所有绳子 + 编号）---
        if self._ropes:
            painter.setFont(QFont("Microsoft YaHei", 9, QFont.Bold))
            for idx, (p1, p2) in enumerate(self._ropes, 1):
                cx1 = origin.x() + p1.x() * scale
                cy1 = origin.y() + p1.y() * scale
                cx2 = origin.x() + p2.x() * scale
                cy2 = origin.y() + p2.y() * scale
                pen = QPen(QColor(255, 230, 60, 240), 2)
                pen.setCapStyle(Qt.RoundCap)
                painter.setPen(pen)
                painter.setBrush(Qt.NoBrush)
                painter.drawLine(QPointF(cx1, cy1), QPointF(cx2, cy2))
                painter.setPen(QPen(QColor(255, 230, 60), 1))
                painter.setBrush(QColor(255, 230, 60, 230))
                painter.drawEllipse(QRectF(cx1 - 4, cy1 - 4, 8, 8))
                painter.drawEllipse(QRectF(cx2 - 4, cy2 - 4, 8, 8))
                painter.setPen(QPen(QColor(80, 60, 0, 230), 1))
                painter.drawText(QPointF(cx1 + 6, cy1 - 5), f"绳{idx}")

        # --- 瞬移点（任何模式下都画，所有点 + 编号）---
        if self._tp_points:
            painter.setFont(QFont("Microsoft YaHei", 9, QFont.Bold))
            for idx, p in enumerate(self._tp_points, 1):
                cx = origin.x() + p.x() * scale
                cy = origin.y() + p.y() * scale
                painter.setPen(QPen(QColor(235, 90, 255, 240), 2))
                painter.setBrush(Qt.NoBrush)
                painter.drawEllipse(QRectF(cx - 6, cy - 6, 12, 12))
                painter.drawLine(QPointF(cx - 8, cy), QPointF(cx + 8, cy))
                painter.drawLine(QPointF(cx, cy - 8), QPointF(cx, cy + 8))
                painter.setPen(QPen(QColor(120, 0, 140, 230), 1))
                painter.drawText(QPointF(cx + 8, cy - 6), f"瞬{idx}")

        # --- 下跳点（任何模式下都画，橙色向下三角 + 编号）---
        if self._drop_points:
            painter.setFont(QFont("Microsoft YaHei", 9, QFont.Bold))
            for idx, p in enumerate(self._drop_points, 1):
                cx = origin.x() + p.x() * scale
                cy = origin.y() + p.y() * scale
                painter.setPen(QPen(QColor(255, 165, 40, 240), 2))
                painter.setBrush(QColor(255, 165, 40, 70))
                painter.drawPolygon(QPolygonF([
                    QPointF(cx - 6, cy - 5), QPointF(cx + 6, cy - 5),
                    QPointF(cx, cy + 7)]))
                painter.setBrush(Qt.NoBrush)
                painter.drawLine(QPointF(cx - 7, cy - 8), QPointF(cx + 7, cy - 8))
                painter.setPen(QPen(QColor(150, 85, 0, 230), 1))
                painter.drawText(QPointF(cx + 8, cy - 5), f"跳{idx}")

        # --- 安全区完整列表（任何模式下都画，只要 canvas 里有）---
        if self._safe_list:
            colors = [QColor(60, 230, 100), QColor(60, 200, 230)]
            painter.setFont(QFont("Microsoft YaHei", 9, QFont.Bold))
            for idx, rimg in enumerate(self._safe_list):
                wr = QRectF(origin.x() + rimg.x() * scale,
                            origin.y() + rimg.y() * scale,
                            rimg.width() * scale, rimg.height() * scale)
                fill = QColor(colors[idx % len(colors)])
                fill.setAlpha(45)
                painter.fillRect(wr, fill)
                pen = QPen(colors[idx % len(colors)], 2)
                painter.setPen(pen)
                painter.setBrush(Qt.NoBrush)
                painter.drawRect(wr)

        # --- rope 模式 pending：竖直虚线预览（X 锁定第一点，只跟 Y）---
        if self._mode == "rope" and self._rope_pending and self._rope_p1 is not None:
            cx1 = origin.x() + self._rope_p1.x() * scale
            cy1 = origin.y() + self._rope_p1.y() * scale
            hy = self._rope_hover_y if self._rope_hover_y is not None else self._rope_p1.y()
            cyh = origin.y() + hy * scale
            pen_prev = QPen(QColor(255, 230, 60, 200), 1)
            pen_prev.setStyle(Qt.DashLine)
            painter.setPen(pen_prev)
            painter.setBrush(Qt.NoBrush)
            painter.drawLine(QPointF(cx1, cy1), QPointF(cx1, cyh))
            painter.setPen(QPen(QColor(255, 230, 60), 1))
            painter.setBrush(QColor(255, 230, 60, 220))
            painter.drawEllipse(QRectF(cx1 - 5, cy1 - 5, 10, 10))

        # --- safe 模式拖框预览（仅 safe 模式画）---
        if self._mode == "safe" and self._safe_preview is not None:
            rimg = self._safe_preview
            wr = QRectF(origin.x() + rimg.x() * scale,
                        origin.y() + rimg.y() * scale,
                        rimg.width() * scale, rimg.height() * scale)
            pen = QPen(QColor(60, 230, 100), 2)
            pen.setStyle(Qt.DashLine)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawRect(wr)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if self._image is None or event.button() != Qt.LeftButton:
            return
        pos = self._widget_to_local(event.position())
        if pos is None:
            return

        if self._mode == "pick":
            self.picked.emit(float(pos.x()), float(pos.y()))
            return

        if self._mode == "rope":
            if not self._rope_pending:
                self._rope_p1 = pos
                self._rope_hover_y = pos.y()
                self._rope_pending = True
                self.update()
            else:
                # 第二次点击 → 追加一条绳子。X 强制等于第一点的 X（绳子必须垂直），只取 Y
                p1 = self._rope_p1
                p2 = QPointF(p1.x(), pos.y())
                self._ropes.append((p1, p2))
                self._rope_p1 = None
                self._rope_pending = False
                self._rope_hover_y = None
                print(f"[DEBUG canvas] ropes_changed: 新增 ({p1.x():.1f},{p1.y():.1f}) → "
                      f"({p2.x():.1f},{p2.y():.1f})，共 {len(self._ropes)} 条")
                self.ropes_changed.emit(self.ropes_local())
                self.update()
            return

        if self._mode == "tp":
            self._tp_points.append(pos)
            print(f"[DEBUG canvas] teleports_changed: 新增 ({pos.x():.1f},{pos.y():.1f})，"
                  f"共 {len(self._tp_points)} 个")
            self.teleports_changed.emit(self.teleports_local())
            self.update()
            return

        if self._mode == "drop":
            self._drop_points.append(pos)
            self.drops_changed.emit(self.drops_local())
            self.update()
            return

        if self._mode == "safe":
            self._safe_anchor = pos
            self._safe_dragging = True
            self._safe_preview = QRectF(pos, pos)
            self.update()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._mode == "rope" and self._rope_pending:
            # 绳子预览：只有 Y 跟随鼠标（X 锁定第一点，线保持垂直）
            pos = self._widget_to_local(event.position())
            if pos is not None:
                self._rope_hover_y = pos.y()
                self.update()
            return
        if self._mode == "safe" and self._safe_dragging:
            pos = self._widget_to_local(event.position())
            if pos is not None and self._safe_anchor is not None:
                self._safe_preview = self._rect_between(self._safe_anchor, pos)
                self.update()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if self._mode == "safe" and self._safe_dragging:
            if event.button() != Qt.LeftButton:
                self._safe_dragging = False
                self._safe_preview = None
                self.update()
                super().mouseReleaseEvent(event)
                return
            self._safe_dragging = False
            rect = self._safe_preview
            self._safe_preview = None
            if rect is not None and rect.width() >= 2 and rect.height() >= 2:
                if len(self._safe_list) >= 2:
                    # 已经有两个了，不再追加，也不发射伪造的新安全区信号
                    print("[放大窗口] 安全区已达上限（2 个），右键清除后才能再画")
                else:
                    self._safe_list.append(rect)
                    self.safe_ready.emit(rect.x(), rect.y(),
                                         rect.width(), rect.height())
            self.update()
            return
        super().mouseReleaseEvent(event)

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        # 右键：rope 模式取消第一个端点 / 撤销上一条绳子；tp 撤销最后一个点；
        # safe 模式清除最后一个安全区
        if self._mode == "rope":
            if self._rope_pending:
                self._rope_p1 = None
                self._rope_pending = False
                self._rope_hover_y = None
            elif self._ropes:
                self._ropes.pop()
                self.ropes_changed.emit(self.ropes_local())
            self.update()
        elif self._mode == "tp":
            if self._tp_points:
                self._tp_points.pop()
                self.teleports_changed.emit(self.teleports_local())
            self.update()
        elif self._mode == "drop":
            if self._drop_points:
                self._drop_points.pop()
                self.drops_changed.emit(self.drops_local())
            self.update()
        elif self._mode == "safe":
            if self._safe_list:
                self.clear_safe_last()
                self.safe_ready.emit(0.0, 0.0, 0.0, 0.0)


class MinimapZoomDialog(QDialog):
    picked = Signal(float, float)
    ropes_changed = Signal(object)
    teleports_changed = Signal(object)
    drops_changed = Signal(object)
    safe_ready = Signal(float, float, float, float)
    refresh_requested = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("小地图放大选点")
        self.setWindowFlag(Qt.WindowStaysOnTopHint, True)
        self.setModal(False)
        self.resize(640, 760)

        self.canvas = MinimapZoomCanvas(self)
        self.canvas.picked.connect(self._on_picked)
        self.canvas.ropes_changed.connect(self.ropes_changed.emit)
        self.canvas.teleports_changed.connect(self.teleports_changed.emit)
        self.canvas.drops_changed.connect(self.drops_changed.emit)
        self.canvas.safe_ready.connect(self.safe_ready.emit)
        self.zoom_spin = QSpinBox()
        self.zoom_spin.setRange(2, 6)
        self.zoom_spin.setValue(3)
        self.zoom_spin.setSuffix("×")
        self.zoom_spin.valueChanged.connect(self._on_zoom)
        self.hint = QLabel("在小地图上点一下设定平台中心；青色圈为容错半径")
        self.hint.setObjectName("Hint")
        self.hint.setWordWrap(True)
        self.coord = QLabel("局部坐标：-")
        self.coord.setObjectName("Hint")
        self.btn_refresh = QPushButton("刷新画面")
        self.btn_refresh.clicked.connect(self.refresh_requested.emit)

        row = QHBoxLayout()
        row.addWidget(QLabel("放大倍数"))
        row.addWidget(self.zoom_spin)
        row.addWidget(self.btn_refresh)
        row.addStretch(1)
        row.addWidget(self.coord)

        layout = QVBoxLayout(self)
        layout.addWidget(self.canvas, 1)
        layout.addLayout(row)
        layout.addWidget(self.hint)

        self._timer = QTimer(self)
        self._timer.setInterval(700)
        self._timer.timeout.connect(self.refresh_requested.emit)

    def _on_zoom(self, value: int) -> None:
        self.canvas.set_zoom(value)
        self.adjustSize()

    def _on_picked(self, lx: float, ly: float) -> None:
        self.coord.setText(f"局部坐标：({lx:.1f}, {ly:.1f})")
        self.picked.emit(lx, ly)

    def set_mode(self, mode: str) -> None:
        """设置交互模式并刷新提示文字。"""
        self.canvas.set_mode(mode)
        if mode == "rope":
            self.setWindowTitle("小地图放大 · 画绳子（可画多根）")
            self.hint.setText(
                "左键点两次：两个点连成一条绳子；可连续画多根；"
                "右键取消已点的第一个端点 / 撤销上一条")
        elif mode == "tp":
            self.setWindowTitle("小地图放大 · 点瞬移点")
            self.hint.setText(
                "左键逐点添加瞬移点（下层→上层用）；右键撤销最后一个点")
        elif mode == "drop":
            self.setWindowTitle("小地图放大 · 点下跳点")
            self.hint.setText(
                "左键逐点添加下跳点（上层→下层用，可多个）；右键撤销最后一个点")
        elif mode == "safe":
            self.setWindowTitle("小地图放大 · 画安全区（拖框）")
            self.hint.setText(
                "左键拖框画矩形安全区（最多两个，画满自动停止）；右键清除最后一个")
        else:
            self.setWindowTitle("小地图放大选点")
            self.hint.setText("在小地图上点一下设定平台中心；青色圈为容错半径")

    def set_source(self, image: QImage | None, center, radius: float) -> None:
        self.canvas.set_image(image)
        self.canvas.set_marker(center, radius)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._timer.start()
        self.refresh_requested.emit()

    def hideEvent(self, event) -> None:  # noqa: N802
        super().hideEvent(event)
        self._timer.stop()


def frame_to_qimage(frame: np.ndarray | None) -> QImage | None:
    """numpy RGB 帧 → QImage（复制，避免缓冲区被回收）。"""
    if frame is None:
        return None
    if getattr(frame, "ndim", 0) != 3 or frame.shape[2] != 3:
        return None
    h, w = frame.shape[:2]
    if h <= 0 or w <= 0:
        return None
    data = np.ascontiguousarray(frame, dtype=np.uint8)
    return QImage(data.data, w, h, 3 * w, QImage.Format_RGB888).copy()
