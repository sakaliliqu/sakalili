"""全屏框选遮罩（单击定位，默认 1366×768）。

要点:
* 覆盖整个虚拟桌面 (多显示器)，半透明遮罩，预览区域挖洞露出真实桌面。
* **单击** = 以点击处为矩形左上角，直接生成 `REGION_CLICK_SIZE`（默认 1366×768）；
  靠近屏幕右/下边缘时整体内移，绝不生成越界区域；显示器本身装不下时才缩小。
* 仍保留**按住拖动**作为自定义尺寸 / 微调入口（位移超过 `CLICK_TOLERANCE_PX`
  才按拖拽处理），单击不会误判成拖拽。
* 返回的是**物理像素**矩形：点击点用 GetCursorPos、显示器边界用 MonitorFromPoint
  直接问 Windows，绕开 Qt 逻辑坐标 / 高 DPI 缩放的偏差。
"""

from __future__ import annotations

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import QApplication, QDialog, QWidget

from .input_api import cursor_pos, monitor_rect_at, virtual_screen_rect

# 单击生成的外层区域尺寸（物理像素）。要改大小只改这里。
REGION_CLICK_SIZE = (1366, 768)
# 按下到抬起的位移不超过这个值就按「单击」处理（逻辑像素，约 6px 手抖）
CLICK_TOLERANCE_PX = 6


def fit_click_region_in(bounds: tuple[int, int, int, int], x: int, y: int,
                        size: tuple[int, int] = REGION_CLICK_SIZE,
                        relative: bool = False) -> tuple[int, int, int, int]:
    """把「左上角 = 点击点」的固定尺寸矩形夹进指定屏幕矩形 bounds。

    窗口抓取时 bounds = 窗口客户区（屏幕物理像素），选区只允许落在里面：
    装不下就按 bounds 缩小，越界自动内移；relative=True 时返回相对 bounds
    左上角的局部坐标（客户区局部坐标）。
    """
    bx, by, bw, bh = (int(v) for v in bounds)
    bw = max(1, bw)
    bh = max(1, bh)
    w0, h0 = max(1, int(size[0])), max(1, int(size[1]))
    w, h = max(1, min(w0, bw)), max(1, min(h0, bh))
    left = min(max(int(x), bx), bx + bw - w)
    top = min(max(int(y), by), by + bh - h)
    if relative:
        return (left - bx, top - by, w, h)
    return (left, top, w, h)


def fit_click_region(x: int, y: int, size: tuple[int, int] = REGION_CLICK_SIZE,
                     ) -> tuple[int, int, int, int]:
    """把「左上角 = 点击点」的固定尺寸矩形夹到该点所在显示器内。

    策略：**优先整体内移、保持 1366×768**（外层尺寸稳定，子区域 150/300/400 的
    相对布局与按外层长边换算的 imgsz 才不会跳）；只有显示器本身比默认尺寸还小时
    才按可用空间缩小。返回值一定是屏幕内的物理像素 (x, y, w, h)。
    """
    w0, h0 = max(1, int(size[0])), max(1, int(size[1]))
    vx, vy, vw, vh = virtual_screen_rect()
    mx, my, mw, mh = monitor_rect_at(x, y)
    x0, y0 = max(mx, vx), max(my, vy)
    x1, y1 = max(x0 + 1, min(mx + mw, vx + vw)), max(y0 + 1, min(my + mh, vy + vh))
    w = max(1, min(w0, x1 - x0))
    h = max(1, min(h0, y1 - y0))
    left = min(max(int(x), x0), x1 - w)
    top = min(max(int(y), y0), y1 - h)
    return (left, top, w, h)


class RegionSelector(QDialog):
    def __init__(self, parent: QWidget | None = None,
                 bounds: tuple[int, int, int, int] | None = None) -> None:
        """bounds=None 为原来的全屏框选；给了屏幕矩形则只允许在该矩形内选。

        给了 bounds 时（窗口抓取：窗口客户区），点击/拖动都夹到 bounds 内，
        `region_phys` 返回相对 bounds 左上角的局部坐标。
        """
        super().__init__(parent)
        self._bounds = tuple(int(v) for v in bounds) if bounds else None
        self._relative = self._bounds is not None
        self.setWindowFlags(
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool | Qt.NoDropShadowWindowHint
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setCursor(Qt.CrossCursor)
        self.setMouseTracking(True)

        self._start_phys: tuple[int, int] | None = None
        self._start_local: QPoint | None = None
        self._cur_local: QPoint | None = None
        self._hover_local: QPoint | None = None
        self.region_phys: tuple[int, int, int, int] | None = None

        screens = QApplication.screens()
        rect = QRect()
        for screen in screens:
            rect = rect.united(screen.geometry())
        self.setGeometry(rect)

    # ------------------------------------------------------------------ #
    def _clamp_screen(self, x: int, y: int) -> tuple[int, int]:
        """把屏幕物理坐标夹进 bounds（窗口客户区）；没有 bounds 时原样返回。"""
        if self._bounds is None:
            return int(x), int(y)
        bx, by, bw, bh = self._bounds
        return (min(max(int(x), bx), bx + max(0, bw - 1)),
                min(max(int(y), by), by + max(0, bh - 1)))

    def _emit(self, rect_screen: tuple[int, int, int, int] | None) -> None:
        """把屏幕坐标结果写进 region_phys；窗口内选择时换算成客户区局部坐标。"""
        if rect_screen is None:
            self.region_phys = None
            return
        x, y, w, h = rect_screen
        if self._relative:
            x -= self._bounds[0]
            y -= self._bounds[1]
        self.region_phys = (int(x), int(y), int(w), int(h))

    def _drag_phys_rect(self) -> QRect | None:
        """拖拽模式的矩形（旧行为），按虚拟桌面 / 客户区裁剪。"""
        if self._start_phys is None or self._start_local is None or self._cur_local is None:
            return None
        x1, y1 = self._start_phys
        x2, y2 = cursor_pos()
        left, right = sorted((int(x1), int(x2)))
        top, bottom = sorted((int(y1), int(y2)))
        vx, vy, vw, vh = virtual_screen_rect()
        left = max(left, vx)
        top = max(top, vy)
        right = min(right, vx + vw)
        bottom = min(bottom, vy + vh)
        if self._bounds is not None:
            bx, by, bw, bh = self._bounds
            left = max(left, bx)
            top = max(top, by)
            right = min(right, bx + bw)
            bottom = min(bottom, by + bh)
        if right - left < 4 or bottom - top < 4:
            return None
        return QRect(left, top, right - left, bottom - top)

    def _drag_local_rect(self) -> QRect | None:
        if self._start_local is None or self._cur_local is None:
            return None
        return QRect(self._start_local, self._cur_local).normalized()

    def _dragging(self) -> bool:
        return (self._start_local is not None and self._cur_local is not None
                and (self._cur_local - self._start_local).manhattanLength()
                > CLICK_TOLERANCE_PX)

    def _phys_to_local(self, rect: tuple[int, int, int, int]) -> QRect:
        """物理矩形 → 遮罩内的逻辑坐标（仅用于预览绘制，不影响最终返回值）。"""
        vx, vy, vw, vh = virtual_screen_rect()
        sx = self.width() / float(vw or 1)
        sy = self.height() / float(vh or 1)
        return QRect(int(round((rect[0] - vx) * sx)), int(round((rect[1] - vy) * sy)),
                     max(1, int(round(rect[2] * sx))), max(1, int(round(rect[3] * sy))))

    def _preview_phys(self) -> tuple[int, int, int, int]:
        """当前鼠标位置对应的「单击结果」预览（已做越界内移 / 缩小）。"""
        x, y = self._clamp_screen(*cursor_pos())
        if self._bounds is not None:
            return fit_click_region_in(self._bounds, x, y)
        return fit_click_region(x, y)

    # ------------------------------------------------------------------ #
    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self._start_phys = self._clamp_screen(*cursor_pos())
            self._start_local = event.position().toPoint()
            self._cur_local = self._start_local
            self._hover_local = None
            self.update()

    def mouseMoveEvent(self, event) -> None:
        if self._start_local is not None:
            self._cur_local = event.position().toPoint()
        else:
            self._hover_local = event.position().toPoint()
        self.update()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() != Qt.LeftButton or self._start_local is None:
            return
        self._cur_local = event.position().toPoint()
        if not self._dragging():
            # 单击：以按下瞬间的物理坐标为左上角，生成固定尺寸区域
            x, y = self._start_phys or self._clamp_screen(*cursor_pos())
            if self._bounds is not None:
                self._emit(fit_click_region_in(self._bounds, x, y))
            else:
                self._emit(fit_click_region(x, y))
            self.accept()
            return
        rect = self._drag_phys_rect()
        if rect is None:
            self._start_phys = None
            self._start_local = None
            self._cur_local = None
            self.update()
            return
        self._emit((rect.x(), rect.y(), rect.width(), rect.height()))
        self.accept()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key_Escape:
            self.region_phys = None
            self.reject()

    # ------------------------------------------------------------------ #
    def _draw_box(self, painter: QPainter, sel: QRect, label: str, dashed: bool) -> None:
        painter.setCompositionMode(QPainter.CompositionMode_Clear)
        painter.fillRect(sel, Qt.transparent)
        painter.setCompositionMode(QPainter.CompositionMode_SourceOver)

        pen = QPen(QColor(64, 199, 255), 2)
        if dashed:
            pen.setStyle(Qt.DashLine)
        painter.setPen(pen)
        painter.drawRect(sel.adjusted(0, 0, -1, -1))

        if label:
            painter.setFont(QFont("Segoe UI", 10))
            metrics = painter.fontMetrics()
            box = metrics.boundingRect(label).adjusted(-8, -4, 8, 4)
            box.moveTopLeft(sel.topLeft() + QPoint(0, -box.height() - 6))
            if box.top() < 0:
                box.moveTopLeft(sel.topLeft() + QPoint(0, 6))
            if box.right() > self.width() - 4:
                box.moveRight(self.width() - 4)
            painter.fillRect(box, QColor(10, 16, 28, 220))
            painter.setPen(QColor(220, 240, 255))
            painter.drawText(box, Qt.AlignCenter, label)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        full = self.rect()
        painter.fillRect(full, QColor(8, 12, 20, 140))

        if self._dragging():
            phys = self._drag_phys_rect()
            if self._bounds is not None and phys is not None:
                sel = self._phys_to_local((phys.x(), phys.y(), phys.width(), phys.height()))
            else:
                sel = self._drag_local_rect()
            if sel is not None and sel.width() > 1 and sel.height() > 1:
                label = f"{phys.width()} × {phys.height()}" if phys else ""
                self._draw_box(painter, sel, label, dashed=False)
        else:
            phys = self._preview_phys()
            sel = self._phys_to_local(phys)
            self._draw_box(painter, sel, f"{phys[2]} × {phys[3]}（点击确定）",
                           dashed=True)

        if self._bounds is not None:
            box = self._phys_to_local(self._bounds)
            painter.setPen(QPen(QColor(255, 196, 80), 2, Qt.DashLine))
            painter.drawRect(box.adjusted(0, 0, -1, -1))
            painter.setPen(QColor(255, 214, 120))
            painter.setFont(QFont("Segoe UI", 10))
            painter.drawText(box.adjusted(10, 8, -10, -8),
                             Qt.AlignLeft | Qt.AlignTop,
                             "窗口客户区：只允许在这里面选择")

        w0, h0 = REGION_CLICK_SIZE
        painter.setPen(QColor(210, 228, 245))
        painter.setFont(QFont("Segoe UI", 12))
        if self._bounds is not None:
            painter.drawText(
                full.adjusted(24, 20, -24, -24),
                Qt.AlignHCenter | Qt.AlignTop,
                f"在窗口客户区内点击：以点击处为左上角生成 {w0}×{h0} 子区域 · "
                "按住拖动：自定义大小 · Esc 取消",
            )
            painter.setFont(QFont("Segoe UI", 9))
            painter.drawText(
                full.adjusted(24, 48, -24, -24),
                Qt.AlignHCenter | Qt.AlignTop,
                "越界会自动夹到客户区内；客户区小于 "
                f"{w0}×{h0} 时按客户区缩小；结果按客户区局部坐标记录",
            )
        else:
            painter.drawText(
                full.adjusted(24, 20, -24, -24),
                Qt.AlignHCenter | Qt.AlignTop,
                f"点击鼠标左键：以点击处为左上角生成 {w0}×{h0} 区域 · "
                "按住拖动：自定义大小 · Esc 取消",
            )
            painter.setFont(QFont("Segoe UI", 9))
            painter.drawText(
                full.adjusted(24, 48, -24, -24),
                Qt.AlignHCenter | Qt.AlignTop,
                "靠近屏幕右/下边缘时会自动内移，不会越界；显示器小于 "
                f"{w0}×{h0} 时按屏幕可用空间缩小",
            )
        painter.end()


def select_region(parent: QWidget | None = None,
                  bounds: tuple[int, int, int, int] | None = None,
                  ) -> tuple[int, int, int, int] | None:
    """弹出遮罩：单击生成 1366×768（可拖动自定义），返回物理像素 (x, y, w, h)。

    bounds 给定时（窗口客户区，屏幕物理像素）只允许在它内部选，返回值换成
    相对 bounds 左上角的局部坐标；bounds=None 时是原来的全屏框选。
    """
    dlg = RegionSelector(parent, bounds=bounds)
    try:
        # 让遮罩真正拿到焦点，Esc 才能生效
        dlg.setWindowState(Qt.WindowActive)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()
        dlg.setFocus()
        if dlg.exec() == QDialog.Accepted:
            return dlg.region_phys
        return None
    finally:
        dlg.deleteLater()
