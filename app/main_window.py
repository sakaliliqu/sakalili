"""主窗口：区域框选 / 彩色标注 / 脚本管理。"""

from __future__ import annotations

import os
import json
import queue
import re
import threading
import time
from collections import deque

import numpy as np
import cv2
from PySide6.QtCore import (QEvent, QEventLoop, QObject, QPointF, QRectF,
                            QSizeF, QThread, QTimer, Qt, Signal)
from PySide6.QtGui import (QColor, QFont, QImage, QPainter, QPen, QPixmap,
                          QStandardItem, QStandardItemModel)
from PySide6.QtWidgets import (
    QAbstractScrollArea,
    QAbstractSpinBox,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QSlider,
    QSpinBox,
    QTabBar,
    QTabWidget,
    QGroupBox,
    QHBoxLayout,
    QDockWidget,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .capture import ScreenCapturer
from .camera_capture import CameraCapturer
from .detector import DetectorUnavailable, YoloDetector, default_model_candidates, summarize
from .display import DisplayWidget, class_color
from .dpapi import protect_password
from .input_api import InputCore, cursor_pos, get_monitor, virtual_screen_rect
from .serial_input import available_ports as serial_available_ports
from .serial_input import pick_port as pick_serial_port
from .obs_bridge import DEFAULT_HOST as BRIDGE_DEFAULT_HOST
from .obs_bridge import DEFAULT_PORT as BRIDGE_DEFAULT_PORT
from .obs_bridge import ObsBridge
from .key_config import (DEFAULT_KEY_CONFIG, FULLMAP_DWELL_CFG_FIELDS,
                         HUMAN_CFG_FIELDS, load_key_config, save_key_config)
from .lkvm_shm import (LkvmError, LkvmShmReader, LkvmShmWriter, discover_shm_streams,
                       normalize_name)
from .live_results import publish, publish_empty, result_path, flush_now as _flush_results
from .manual_forward import ManualForwarder
from .minimap import MinimapTracker, available as minimap_cv_available
from . import minimap_autoframe
from . import minimap_align
from . import minimap_reference

AUTOF_RECHECK_S = 10.0   # 自动框周期复检间隔（换地图/改分辨率后需要重识别）
AUTOF_LOCK_SHIFT = 12    # 已有框时，位置偏移不超过它视为检测抖动，不换框
AUTOF_LOCK_RATIO = 0.12  # 已有框时，尺寸变化不超过它视为抖动，不换框
FULLMAP_SCROLL_CAPTURE = True    # 卷轴自拼接采集开关：采够素材后改 False
FULLMAP_SCROLL_DIR = "fullmap_scroll_seq"   # 画布序列落盘目录（outputs 下）
FULLMAP_SCROLL_MIN_INTERVAL = 0.1          # 采集限频（秒），约 10fps

# 日志按模块单独管理：按行内 [标签] 归到大类，供日志框下拉筛选与分文件落盘
LOG_MODULE_NAMES = ("全图巡路", "跳抓", "拟人化", "转发输入", "识别画面", "其他")
LOG_MODULE_FILES = {
    "全图巡路": "fullmap.log",
    "跳抓": "jump_grab.log",
    "拟人化": "human.log",
    "转发输入": "io.log",
    "识别画面": "vision.log",
    "其他": "other.log",
}

# 地图名称库：主界面"地图搜索"下拉据此模糊匹配，选中后 map_id 落进 fullmap_map_id
MAP_LIB_JSON_CANDIDATES = [
    r"E:\w11\XUEXI\mxdjson\data\client\local_maps.json",
]

# LKVM 发布/采集帧率策略：默认 30fps；收到 UM 活动消息期间升到最高 60fps，
# 小游戏结束/UM 断线/超过 UM_FPS_BOOST_TIMEOUT_S 没新消息则回落到 30fps。
LKVM_PUB_FPS_DEFAULT = 30
LKVM_PUB_FPS_MAX = 60
UM_FPS_BOOST_TIMEOUT_S = 2.0


class _CheckableComboBox(QComboBox):
    """多选下拉框：点一项只切勾选、弹层保持展开，便于连续勾选多个平台。

    模型与勾选状态由外部维护（QStandardItemModel，第 0 行留作「全选 / 全不选」）；
    这里只负责吞掉列表的鼠标释放事件，避免 QComboBox 默认的「选中即收起」。
    """

    rowToggled = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setEditable(True)
        self.setInsertPolicy(QComboBox.NoInsert)
        self.lineEdit().setReadOnly(True)
        self.lineEdit().setFocusPolicy(Qt.NoFocus)
        self.setModel(QStandardItemModel(self))
        self.view().setMinimumHeight(260)
        self.view().viewport().installEventFilter(self)
        # 只读行编辑框自身不弹列表，这里补一次点击展开，点标题也能打开
        self.lineEdit().installEventFilter(self)

    def eventFilter(self, obj, event):
        if obj is self.lineEdit() and event.type() == QEvent.MouseButtonRelease:
            self.showPopup()
            return True
        if obj is self.view().viewport() and event.type() == QEvent.MouseButtonRelease:
            index = self.view().indexAt(event.position().toPoint())
            if index.isValid():
                self.rowToggled.emit(index.row())
                return True
        return super().eventFilter(obj, event)


def _box_moved(old, new) -> bool:
    """新框与旧框是否明显不同；阈值大于检测本身的像素抖动，避免来回跳。"""
    if old is None or new is None:
        return True
    return (abs(int(new[0]) - int(old[0])) > 2
            or abs(int(new[1]) - int(old[1])) > 2
            or abs(int(new[2]) - int(old[2])) > 3
            or abs(int(new[3]) - int(old[3])) > 3)


def _box_shifted(old, new, tol=AUTOF_LOCK_SHIFT,
                 ratio=AUTOF_LOCK_RATIO) -> bool:
    """框是否发生「真变化」（换图/改分辨率），而不是检测抖动。

    已有框时不能按 ±3px 换框：每 10s 复检一次的细微抖动会被当成新框，
    进而重置画布拼接偏移，world/拓扑整张跟着跳（实测框在 210×94 与
    94×50、129×76 之间乱跳，拓扑图完全对不上）。
    """
    if old is None or new is None:
        return True
    if (abs(int(new[0]) - int(old[0])) > tol
            or abs(int(new[1]) - int(old[1])) > tol):
        return True
    for i in (2, 3):
        base = max(1, int(old[i]))
        if abs(int(new[i]) - base) > max(3, int(base * ratio)):
            return True
    return False

from .minimap_state import (publish as publish_minimap,
                            flush_now as _flush_minimap,
                            read_minimap_hz as _read_minimap_hz,
                            read_realme_gate as _read_realme_gate)
from .minimap_zoom import MinimapZoomDialog, frame_to_qimage
from .notify import WeChatNotifier
from .paths import app_dir, resource, resource_dirs
from .region_state import publish_region, union_rect
from .region_selector import select_region
from .script_runner import ScriptRunner
from .vitals import (VitalWorker,
                     build_state as build_vital_state,
                     write_state as write_vital_state)
from .window_capture import (
    WindowCapturer,
    WindowError,
    list_windows,
    load_capture_config,
    resize_client,
    save_capture_config,
    window_client_rect,
    window_title,
)

# 界面已移除的三个输入项：控件不再显示，内部固定沿用原默认值（行为不变）。
# 刷新频率 5 帧/秒；置信度阈值 0.25；IoU 阈值 0.45。
DEFAULT_FPS = 5
DEFAULT_CONF = 0.25
DEFAULT_IOU = 0.45

# 「调整窗口大小」按钮的默认目标尺寸（物理像素）。
# 选中窗口不再自动改尺寸；缩窗口必须手动点该按钮。
DEFAULT_WINDOW_CLIENT = (1366, 768)

# 左键拖框目标显示名（combo 里 hp_bar / mp_bar 仍复用 zone 通道绘制）
DRAW_TARGET_LABELS = {
    "recognition": "识别区域",
    "zone": "小地图区域",
    "hp_bar": "血条",
    "mp_bar": "蓝条区域",
    "combat_fence": "战斗电子围栏",
}
ZONE_LABELS = {"me": "小地图", "hp_bar": "血条", "mp_bar": "蓝条区域"}

# UGP1 鼠标红点：UM 只在带坐标的帧里给 screen_point，0x11 心跳帧与无目标帧
# 的 screen_point 为 None。所以不能「本帧没有就清」，而是记住最近一次有效
# 坐标持续显示；超过这个秒数没有新坐标才清除。
UM_CURSOR_TTL_S = 10.0

# UGP1 桥接断线提醒：断开后要持续这么久仍未恢复才算「真断」，避免自动重连
# 的短暂抖动反复发消息；两次断线提醒之间至少间隔这么久。
UGP1_DOWN_DEBOUNCE_MS = 3000
UGP1_ALERT_COOLDOWN_S = 60.0

# 分域检测：整块外层区域跑 monster / realme（攻击判定用）。
# 小地图区域改由 app/minimap.py 做纯 CV 标记识别，不再跑 YOLO。
#
# outer 的推理窗口（实测，mydata5）：
# - outer：整块外层区域。imgsz 仍按训练尺度换算（640 × 长边 / 1024），
#   否则小窗口被放大到 640 后目标比训练时大 1.5~2.5 倍，置信度会崩：
#   验证集 20 张里紧贴裁剪 @640 只有 4 张能出框、conf 中位 0.28；
#   按尺度换算后 20/20 出框、conf 中位 0.56~0.60，≥0.5 的 18/20。
ZONE_INFER = {
    "outer": {"pad": 0.0, "ref": (1024, 574), "min_imgsz": 192, "scale_match": True,
              "desc": "整块外层区域，按训练尺度换算"},
}


def zone_imgsz(name: str, w: int, h: int) -> int:
    """分域推理的输入尺寸：outer 跟着窗口大小按训练尺度换算
    （640 × 长边 / 1024），否则小窗口被强行放大，置信度会掉到 0.3 以下。"""
    cfg = ZONE_INFER.get(name, ZONE_INFER["outer"])
    long_side = max(int(w), int(h))
    if cfg["scale_match"]:
        ref = max(cfg["ref"])
        raw = 640.0 * long_side / float(ref)
        return max(cfg["min_imgsz"], min(640, int(round(raw / 32)) * 32))
    return max(cfg["min_imgsz"], min(640, ((long_side + 31) // 32) * 32))


def _rect_iou(a, b) -> float:
    """两个 (x1, y1, x2, y2) 矩形的 IoU（0~1）；非法输入返回 0。"""
    try:
        ax1, ay1, ax2, ay2 = (float(v) for v in a)
        bx1, by1, bx2, by2 = (float(v) for v in b)
    except (TypeError, ValueError):
        return 0.0
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0.0:
        return 0.0
    area_a = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1)
    area_b = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
    union = area_a + area_b - inter
    return inter / union if union > 0.0 else 0.0


# 缺省子区域尺寸：只在用户画好/改选外层区域后，按外层区域自动计算并写盘；
# 启动时不会自动生成（没画外层就什么子区域都没有）。
DEFAULT_ZONE_SIZE = {"me": (150, 150)}


def default_zone_rects(outer) -> dict:
    """按外层区域算两块子区域的默认矩形（相对外层左上角的画面内坐标）。"""
    _, _, ow, oh = (int(v) for v in outer)
    out = {}
    for name, (dw, dh) in DEFAULT_ZONE_SIZE.items():
        w, h = min(dw, ow), min(dh, oh)
        x = 0 if name == "me" else max(0, (ow - w) // 2)
        y = 0 if name == "me" else max(0, (oh - h) // 2)
        out[name] = (x, y, max(2, w), max(2, h))
    return out


def um_screen_point_to_image(screen_point, outer_rect) -> tuple[float, float] | None:
    """把 UGP1 报的 screen_point（桌面绝对坐标）换算成外层预览的图像像素。

    预览帧就是外层区域的裁图，图像像素 (0,0) 对应 outer_rect 左上角。
    没有坐标、区域无效或点不在该矩形内时返回 None（预览不画）。
    """
    if not screen_point or not outer_rect:
        return None
    try:
        sx = float(screen_point[0])
        sy = float(screen_point[1])
    except (TypeError, ValueError, IndexError):
        return None
    x, y, w, h = (float(v) for v in outer_rect[:4])
    if w <= 0 or h <= 0:
        return None
    ix, iy = sx - x, sy - y
    if ix < 0 or iy < 0 or ix >= w or iy >= h:
        return None
    return (ix, iy)


def append_traj_point(points, screen_point, outer_rect,
                      limit: int = 4000) -> bool:
    """把 screen_point 换算成预览图像像素并追加到轨迹（去抖 + 限长）。

    返回是否真的追加了新点；points 是 [(x, y)] 的可变列表。
    """
    pt = um_screen_point_to_image(screen_point, outer_rect)
    if pt is None:
        return False
    if points:
        lx, ly = points[-1]
        if abs(pt[0] - lx) < 0.5 and abs(pt[1] - ly) < 0.5:
            return False
    points.append((float(pt[0]), float(pt[1])))
    if len(points) > limit:
        del points[:len(points) - limit]
    return True


def zone_default_compressed(name: str, rect) -> bool:
    """该块是否因外层区域比默认尺寸小而被压缩过。"""
    dw, dh = DEFAULT_ZONE_SIZE[name]
    return int(rect[2]) < dw or int(rect[3]) < dh



# --------------------------------------------------------------------------- #
# 后台识别线程
# --------------------------------------------------------------------------- #
class DetectWorker(QObject):
    loaded = Signal(str)
    detected = Signal(int, list, dict)
    failed = Signal(str)
    busy = Signal(bool)
    warned = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self._queue: queue.Queue = queue.Queue()
        self._detector = YoloDetector()
        self._device: str | None = "cpu"
        self._loaded_path = ""
        self._seq = 0
        self._result_path = result_path()
        self._warned: set[str] = set()

    def submit(self, req_id: int, path: str, jobs: list, conf: float, iou: float,
               meta: dict | None = None) -> None:
        """jobs: [{"zone", "frame", "rect", "classes", "imgsz"}]，一次提交同一帧的
        多块裁图（屏幕模式 1~3 块）。"""
        self._queue.put(("detect", req_id, path, jobs, conf, iou, meta or {}))

    def shutdown(self) -> None:
        self._queue.put(("quit",))

    def set_device(self, device) -> None:
        """切换推理设备；字符串 "auto" / 空 = 交给 ultralytics 自动选择。"""
        value = str(device or "").strip().lower()
        self._device = None if value in ("", "auto") else value

    def run(self) -> None:
        while True:
            item = self._queue.get()
            if item[0] == "quit":
                return
            _, req_id, path, jobs, conf, iou, meta = item
            try:
                # 在检测线程里同步设备（含 CUDA 快路径重建/关闭），避免 UI 线程
                # 与正在进行的推理并发改模型状态
                self._detector.set_device(self._device)
                if path != self._loaded_path or not self._detector.loaded:
                    self.busy.emit(True)
                    self._detector.load(path, self._device)
                    self._loaded_path = path
                    self._warned.clear()
                    self.loaded.emit(path)
                    # 预热：把 CUDA/cudnn 首次初始化的数秒耗时挪进“加载模型”阶段，
                    # 否则第一帧会被统计成 3~5 秒的“推理慢”。
                    warm_imgsz = None
                    for _job in jobs:
                        try:
                            if _job.get("imgsz"):
                                warm_imgsz = int(_job["imgsz"])
                                break
                        except (TypeError, ValueError):
                            continue
                    self._detector.warmup(warm_imgsz)
                note = self._detector.pop_note()
                if note:
                    self.warned.emit(note)
                detections, speed = self._infer_jobs(jobs, conf, iou, meta)
                seq = self._publish(detections, speed, meta)
                speed = dict(speed, seq=seq, zones=len(jobs))
                self.detected.emit(req_id, detections, speed)
            except DetectorUnavailable as exc:
                self.failed.emit(str(exc))
            except Exception as exc:  # 保护线程，任何异常只上报
                self.failed.emit(f"识别失败: {type(exc).__name__}: {exc}")
            finally:
                self.busy.emit(False)

    def _warn_once(self, text: str) -> None:
        if text not in self._warned:
            self._warned.add(text)
            self.warned.emit(text)

    def _class_ids(self, wanted) -> list[int]:
        """把类名映射成模型里的 id（大小写不敏感）。

        支持以 `*` 结尾的前缀写法：`monster*` 会匹配模型里所有以 monster 开头的
        类（monster、monster1、monster2…），模型新增 monster3 时无需改代码。
        模型没有的类只提示一次。
        """
        # 用列表保留全部 id：模型里可能存在同名类别（多份 monster / realme），
        # 用字典会互相覆盖，导致只命中最后一个同名类，其余类别全被跳过。
        items = [(str(n).lower(), int(i)) for i, n in (self._detector.names or {}).items()]
        ids: list[int] = []
        missing = []
        for name in wanted:
            raw = str(name).strip()
            if raw.endswith("*"):
                prefix = raw[:-1].strip().lower()
                matched = [cid for lname, cid in items
                           if lname.startswith(prefix)]
                if matched:
                    ids.extend(matched)
                else:
                    missing.append(raw)
                continue
            matched = [cid for lname, cid in items if lname == raw.lower()]
            if not matched:
                missing.append(raw)
            else:
                ids.extend(matched)
        # 去重但保持顺序（同一类别子集重复传入时不会重复推理）
        ids = list(dict.fromkeys(ids))
        if missing:
            self._warn_once(f"[分域] 模型里没有类别 {'/'.join(missing)}，对应的区域跳过检测")
        return ids

    def _infer_jobs(self, jobs: list, conf: float, iou: float,
                    meta: dict) -> tuple[list, dict]:
        """逐块推理；每条结果只映射回自己那一块，坐标不串块、不重复计数。"""
        detections: list = []
        total_ms = 0.0
        outer = meta.get("outer")
        for job in jobs:
            image = job.get("frame")
            if image is None or getattr(image, "size", 0) == 0:
                continue
            classes = job.get("classes")
            ids = self._class_ids(classes) if classes else None
            if classes and not ids:
                continue
            # predict_rgb：640 输入且 CUDA 快路径可用时直接吃 RGB（免通道翻转），
            # 否则内部转 BGR 回退 ultralytics 原 predict
            found, speed = self._detector.predict_rgb(
                image, conf, iou, imgsz=job.get("imgsz"), classes=ids)
            note = self._detector.pop_note()
            if note:
                self.warned.emit(note)
            total_ms += float(speed.get("infer_ms", 0.0))
            rect = job.get("rect")
            dx = dy = 0.0
            if rect and outer:
                dx = float(rect[0]) - float(outer[0])
                dy = float(rect[1]) - float(outer[1])
            for d in found:
                x1, y1, x2, y2 = d.xyxy
                detections.append(type(d)(
                    cls_id=d.cls_id, name=d.name, conf=d.conf,
                    xyxy=(x1, y1, x2, y2),
                    zone=job.get("zone"),
                    region=tuple(int(v) for v in rect) if rect else None,
                    display_xyxy=(x1 + dx, y1 + dy, x2 + dx, y2 + dy),
                ))
        return detections, {"infer_ms": total_ms, "total_ms": total_ms}

    def _publish(self, detections: list, speed: dict, meta: dict) -> int:
        """把本帧结果写给脚本子进程（每个识别帧一次，带序号与时间戳）。

        分域检测时每条结果带自己的 zone + region；同一个 seq 内的结果来自同一帧裁图，
        脚本按屏幕坐标配对不会出现跨帧/跨块误差。
        """
        self._seq += 1
        publish({
            "seq": self._seq,
            "ts": time.time(),
            "source": meta.get("source", "screen"),
            "reason": meta.get("reason", ""),
            "region": meta.get("region"),
            "image_size": meta.get("image_size"),
            "zone_rects": meta.get("zone_rects") or {},
            "infer_ms": float(speed.get("infer_ms", 0.0)),
            "detections": [
                {"cls_id": d.cls_id, "name": d.name, "conf": d.conf,
                 "xyxy": list(d.xyxy), "zone": d.zone,
                 "region": list(d.region) if d.region else None}
                for d in detections
            ],
        }, self._result_path)
        return self._seq


class _Bridge(QObject):
    panic = Signal()
    start_script = Signal()
    script_done = Signal(str, bool, str)
    log = Signal(str)
    # 手动转发故障（串口断开等）：工作线程只发信号，界面线程负责停转发
    forward_failed = Signal(str)


class _WheelSafeFilter(QObject):
    """滚轮不改变控件取值，把滚动交给最近的可滚动容器。

    QSpinBox / QDoubleSpinBox / QComboBox 默认响应滚轮，鼠标划过时容易误改数值。
    这里在控件上装事件过滤器，滚轮事件一律吞掉并转发给最近的 QAbstractScrollArea
    （右侧面板在 QScrollArea 里），因此「划过数值框滚页面」仍然正常，键盘输入、
    点击上下箭头、下拉选择都不受影响。
    """

    def eventFilter(self, obj, event):
        if (event.type() == QEvent.Wheel
                and isinstance(obj, (QComboBox, QAbstractSpinBox, QSlider, QTabBar))):
            # 事件可能来自全局过滤器：只拦会改值的控件，表格/文本/滚动条照常滚
            parent = obj.parent() if isinstance(obj, QWidget) else None
            while parent is not None and not isinstance(parent, QAbstractScrollArea):
                parent = parent.parent()
            if isinstance(parent, QAbstractScrollArea):
                QApplication.sendEvent(parent.viewport(), event)
            return True
        return super().eventFilter(obj, event)


# --------------------------------------------------------------------------- #
# 主窗口
# --------------------------------------------------------------------------- #
class _PickView(QWidget):
    """放大显示截图；支持单击取点、拖动框选和滚轮缩放。"""

    clicked = Signal(QPointF)
    selected = Signal(QRectF)
    zoom_changed = Signal(float)

    def __init__(self, image: QImage, parent=None):
        super().__init__(parent)
        self._img = image
        self._scale = 3.0
        self._hl = None
        self._drag_start = None
        self._drag_rect = None
        self.setMouseTracking(True)
        self._apply_size()

    def _apply_size(self):
        self.setFixedSize(max(1, int(round(self._img.width() * self._scale))),
                          max(1, int(round(self._img.height() * self._scale))))

    def set_scale(self, value):
        self._scale = max(0.5, min(10.0, float(value)))
        self._apply_size()
        self.update()

    def set_highlight(self, rect):
        self._hl = rect
        self.update()

    def _to_img(self, pos):
        return QPointF(pos.x() / self._scale, pos.y() / self._scale)

    def _draw_rect(self, painter, rect, width=2):
        if rect is None:
            return
        r = QRectF(rect.x() * self._scale, rect.y() * self._scale,
                   rect.width() * self._scale, rect.height() * self._scale)
        painter.setPen(QPen(QColor("#00e5ff"), width))
        painter.setBrush(Qt.NoBrush)
        painter.drawRect(r)

    def paintEvent(self, _event):
        p = QPainter(self)
        p.drawImage(QRectF(0, 0, self.width(), self.height()), self._img)
        self._draw_rect(p, self._hl)
        self._draw_rect(p, self._drag_rect, 1)

    def mousePressEvent(self, event):
        if event.button() != Qt.LeftButton:
            return
        # 新的选择一开始就清掉旧高亮，避免新选择无效时旧框残留误导
        self._hl = None
        self._drag_start = event.position()
        self._drag_rect = QRectF(self._to_img(self._drag_start), QSizeF(1, 1))
        self.update()

    def mouseMoveEvent(self, event):
        if self._drag_start is None or not (event.buttons() & Qt.LeftButton):
            return
        self._drag_rect = QRectF(self._to_img(self._drag_start),
                                 self._to_img(event.position())).normalized()
        self.update()

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.LeftButton or self._drag_start is None:
            return
        rect = self._drag_rect
        point = self._to_img(event.position())
        self._drag_start = None
        self._drag_rect = None
        self.update()
        if rect is not None and rect.width() >= 4 and rect.height() >= 4:
            self.selected.emit(rect)
        else:
            self.clicked.emit(point)

    def wheelEvent(self, event):
        step = 0.5 if event.angleDelta().y() > 0 else -0.5
        self.set_scale(self._scale + step)
        self.zoom_changed.emit(self._scale)


class _NameTemplateDialog(QDialog):
    """放大截图，单击角色位置后自动提取白色名字文字。"""

    def __init__(self, image: QImage, bgr: np.ndarray, parent=None):
        super().__init__(parent)
        self._bgr = bgr
        self._word = None
        self.setWindowTitle("选择角色位置（单击自动提取名字）")
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel(
            "在角色身上单击一次即可，会自动提取附近的白色名字文字；滚轮缩放。"))
        self.view = _PickView(image)
        self.scroll = QScrollArea()
        self.scroll.setWidget(self.view)
        self.scroll.setWidgetResizable(False)
        lay.addWidget(self.scroll, 1)
        row = QHBoxLayout()
        row.addWidget(QLabel("缩放"))
        self.slider = QSlider(Qt.Horizontal)
        self.slider.setRange(50, 800)
        self.slider.setValue(300)
        row.addWidget(self.slider, 1)
        lay.addLayout(row)
        self.slider.valueChanged.connect(lambda v: self.view.set_scale(v / 100.0))
        self.view.zoom_changed.connect(
            lambda s: self.slider.setValue(int(round(s * 100))))
        self.preview = QLabel("尚未选择")
        self.preview.setMinimumHeight(70)
        self.preview.setStyleSheet("background:#202020;color:#dddddd;")
        lay.addWidget(self.preview)
        btns = QHBoxLayout()
        self.btn_ok = QPushButton("确定")
        self.btn_cancel = QPushButton("取消")
        self.btn_ok.clicked.connect(self._on_ok)
        self.btn_cancel.clicked.connect(self.reject)
        btns.addStretch(1)
        btns.addWidget(self.btn_ok)
        btns.addWidget(self.btn_cancel)
        lay.addLayout(btns)
        self.resize(1000, 760)
        self.view.clicked.connect(self._on_pick)
        # 鼠标微移会被 _PickView 判成拖框（发 selected）；名字模板按拖框中心点处理
        self.view.selected.connect(lambda rect: self._on_pick(rect.center()))

    def _on_pick(self, pos):
        word, rect = self._extract(pos.x(), pos.y())
        if word is None:
            self._word = None
            self.view.set_highlight(None)
            self.preview.setText("没找到白色文字，请点在角色/名字附近再试")
            return
        self._word = word
        self.view.set_highlight(rect)
        prev = cv2.resize(word, None, fx=6, fy=6, interpolation=cv2.INTER_NEAREST)
        img = QImage(prev.data, prev.shape[1], prev.shape[0], prev.strides[0],
                     QImage.Format_Grayscale8).copy()
        self.preview.setPixmap(QPixmap.fromImage(img))

    def _extract(self, px, py):
        bgr = self._bgr
        H, W = bgr.shape[:2]
        x0 = int(max(0, px - 140))
        x1 = int(min(W, px + 140))
        y0 = int(max(0, py - 80))
        y1 = int(min(H, py + 120))
        crop = bgr[y0:y1, x0:x1]
        if crop.size == 0:
            return None, None
        g = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
        mask = ((g >= 190) & (hsv[:, :, 1] <= 80)).astype(np.uint8) * 255
        cnt, _lab, st, _ct = cv2.connectedComponentsWithStats(mask, 8)
        comps = []
        for i in range(1, cnt):
            x = int(st[i, 0]); y = int(st[i, 1])
            w = int(st[i, 2]); h = int(st[i, 3]); a = int(st[i, 4])
            if 6 <= h <= 18 and 1 <= w <= 30 and 6 <= a <= 400:
                comps.append((x, y, w, h))
        if not comps:
            return None, None
        groups = []
        for c in sorted(comps, key=lambda t: t[1]):
            for gr in groups:
                if abs((c[1] + c[3] / 2.0)
                       - (gr[0][1] + gr[0][3] / 2.0)) <= 6:
                    gr.append(c)
                    break
            else:
                groups.append([c])
        rel_x, rel_y = px - x0, py - y0
        best = None
        for gr in groups:
            gr.sort(key=lambda t: t[0])
            words = [[gr[0]]]
            for c in gr[1:]:
                last = words[-1][-1]
                if c[0] - (last[0] + last[2]) >= 6:
                    words.append([c])
                else:
                    words[-1].append(c)
            for wd in words:
                bx1 = wd[0][0]
                bx2 = max(c[0] + c[2] for c in wd)
                by1 = min(c[1] for c in wd)
                by2 = max(c[1] + c[3] for c in wd)
                ww = bx2 - bx1
                hh = by2 - by1
                if not (20 <= ww <= 110 and 6 <= hh <= 18):
                    continue
                d = ((bx1 + bx2) / 2.0 - rel_x) ** 2 \
                    + ((by1 + by2) / 2.0 - rel_y) ** 2
                if best is None or d < best[0]:
                    best = (d, bx1, by1, bx2, by2)
        if best is None:
            return None, None
        word = mask[best[2]:best[4], best[1]:best[3]].copy()
        rect = QRectF(x0 + best[1], y0 + best[2],
                      best[3] - best[1], best[4] - best[2])
        return word, rect

    def _on_ok(self):
        if self._word is None:
            QMessageBox.warning(self, "学习名字", "还没有提取到名字，请先单击角色位置。")
            return
        self.accept()

    def word(self):
        return self._word


class _HatCaptureDialog(QDialog):
    """帽子局部模板框选或 HSV 画面取色。"""

    def __init__(self, image: QImage, bgr: np.ndarray, mode: str, parent=None):
        super().__init__(parent)
        self._bgr = bgr
        self._mode = mode
        self._result = None
        self.setWindowTitle("截取帽子模板" if mode == "template" else "帽子画面取色")
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel(
            "在帽子局部拖动框选，尽量只包含帽子；滚轮可缩放。"
            if mode == "template" else
            "在帽子颜色最稳定的位置单击，自动取附近 7×7 像素的中位颜色。"))
        self.view = _PickView(image)
        self.scroll = QScrollArea()
        self.scroll.setWidget(self.view)
        self.scroll.setWidgetResizable(False)
        lay.addWidget(self.scroll, 1)
        row = QHBoxLayout()
        row.addWidget(QLabel("缩放"))
        self.slider = QSlider(Qt.Horizontal)
        self.slider.setRange(50, 800)
        self.slider.setValue(300)
        row.addWidget(self.slider, 1)
        lay.addLayout(row)
        self.slider.valueChanged.connect(lambda v: self.view.set_scale(v / 100.0))
        self.view.zoom_changed.connect(
            lambda s: self.slider.setValue(int(round(s * 100))))
        self.preview = QLabel("尚未选择")
        self.preview.setMinimumHeight(90)
        self.preview.setAlignment(Qt.AlignCenter)
        self.preview.setStyleSheet("background:#202020;color:#dddddd;")
        lay.addWidget(self.preview)
        btns = QHBoxLayout()
        ok = QPushButton("确定")
        cancel = QPushButton("取消")
        ok.clicked.connect(self._on_ok)
        cancel.clicked.connect(self.reject)
        btns.addStretch(1)
        btns.addWidget(ok)
        btns.addWidget(cancel)
        lay.addLayout(btns)
        self.resize(1000, 760)
        self.view.selected.connect(self._on_select)
        self.view.clicked.connect(self._on_click)

    def _on_select(self, rect):
        if self._mode != "template":
            # 取色模式：拖框也按框中心取色，避免鼠标微移被判成拖框后静默无反应
            self._on_click(rect.center())
            return
        H, W = self._bgr.shape[:2]
        x1 = max(0, min(W - 1, int(rect.x())))
        y1 = max(0, min(H - 1, int(rect.y())))
        x2 = max(x1 + 1, min(W, int(rect.x() + rect.width())))
        y2 = max(y1 + 1, min(H, int(rect.y() + rect.height())))
        crop = self._bgr[y1:y2, x1:x2].copy()
        if crop.shape[0] < 6 or crop.shape[1] < 8:
            # 失败的第二次框选要清掉上一次的结果与高亮，避免“确定”仍用旧模板
            self._result = None
            self.view.set_highlight(None)
            self.preview.setText("模板太小，请框选帽子的一整块局部区域")
            return
        self._result = crop
        self.view.set_highlight(rect)
        rgb = cv2.cvtColor(crop, cv2.COLOR_BGR2RGB)
        pix = QPixmap.fromImage(frame_to_qimage(rgb))
        self.preview.setPixmap(pix.scaled(360, 140, Qt.KeepAspectRatio,
                                          Qt.SmoothTransformation))

    def _on_click(self, pos):
        if self._mode != "color":
            # 模板模式必须拖框；单击时清掉旧选择并给明确提示
            self._result = None
            self.view.set_highlight(None)
            self.preview.setText("请按住左键拖动框选帽子区域（单击不会选中）")
            return
        H, W = self._bgr.shape[:2]
        x = max(0, min(W - 1, int(pos.x())))
        y = max(0, min(H - 1, int(pos.y())))
        patch = self._bgr[max(0, y - 3):min(H, y + 4),
                          max(0, x - 3):min(W, x + 4)]
        hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV).reshape(-1, 3)
        med = np.median(hsv, axis=0).astype(int)
        bgr = np.median(patch.reshape(-1, 3), axis=0).astype(int)
        self._result = [int(med[0]), int(med[1]), int(med[2])]
        self.view.set_highlight(QRectF(x - 3, y - 3, 7, 7))
        self.preview.setText("HSV = (%d, %d, %d)" % tuple(self._result))
        self.preview.setStyleSheet(
            "background:rgb(%d,%d,%d);color:%s;padding:12px;"
            % (int(bgr[2]), int(bgr[1]), int(bgr[0]),
               "#000000" if int(bgr.mean()) > 140 else "#ffffff"))

    def _on_ok(self):
        if self._result is None:
            QMessageBox.warning(
                self, "帽子辅助",
                "请先框选帽子模板" if self._mode == "template" else "请先在帽子上取色")
            return
        self.accept()

    def result(self):
        return self._result


class MainWindow(QMainWindow):
    # 企业微信发送线程 → 主线程写日志（跨线程只发信号，不直接碰控件）
    ugp1_notify_log = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("YOLO 屏幕区域识别 + 键鼠自动化原型")
        # 启动最大化由入口 main.py 的 showMaximized() 负责。
        # 不要在这里提前 setWindowState(WindowMaximized)：窗口未显示时设置只会
        # 留下状态标志，之后 showMaximized() 误以为已最大化而不调整几何。
        self.resize(1100, 760)  # 非最大化场景（如脚本 show()）的兜底尺寸
        self.setAcceptDrops(True)

        self.capturer: ScreenCapturer | None = None
        # 抓取源：screen = 全屏裁区域；window = 按窗口抓；camera = USB 采集卡
        self.capture_config = load_capture_config()
        # 启动默认用采集卡；打不开时由 _start_camera_capture 回退屏幕并记日志。
        # 采集卡不落盘，因此不再按上次的 screen/window 当默认。
        self.capture_source = "camera"
        self.camera_capturer: CameraCapturer | None = None
        self._camera_fail_at = 0.0
        self._camera_minimap_at = 0.0
        # LKVM v1 共享内存读取（后台线程）与发布（当前采集卡画面）
        self._lkvm_reader = None
        self._lkvm_thread = None
        self._lkvm_stop = threading.Event()
        self._lkvm_lock = threading.Lock()
        # LKVM 发布端（采集卡 → 共享内存，后台线程；默认关闭，在「发布LKVM」标签页启动）
        self._lkvm_pub_thread: threading.Thread | None = None
        self._lkvm_pub_stop = threading.Event()
        self._lkvm_pub_lock = threading.Lock()
        self._lkvm_pub_stats: dict = {}
        self._lkvm_pub_name = ""
        self._lkvm_pub_error_logged = False
        self._lkvm_pub_last_state = ""
        self._lkvm_pub_last_note = ""
        self._lkvm_pub_pending_attach = False
        # 本机发布直通：最新一帧 (seq, BGR) 原子引用，供主程序读取时跳过共享内存回读
        self._lkvm_pub_latest = None
        self._lkvm_pub_last_consumed_seq = 0
        self._lkvm_direct_name = ""
        # 停止后的按键补发（串口首次打开 1.2s、Moonlight 远端最长 3s/键）统一走
        # 后台线程；这里只保存"最新的补发请求"，避免多个定时器叠加开串口。
        self._release_lock = threading.Lock()
        self._release_req = None
        self._release_thread = None
        self._lkvm_latest = None
        self._lkvm_error = ""
        self._lkvm_error_logged = ""
        self._lkvm_black_logged = False
        self._capture_restore_failed = False
        # 启动恢复期间不落盘：设备打不开回退屏幕时，保留上次的设备选择供下次重试
        self._restoring_session = False
        # LKVM 首帧尺寸未知：上次的识别区域/小地图先挂起，拿到首帧后再夹取恢复
        self._pending_camera_restore: dict | None = None
        self.window_capturer: WindowCapturer | None = None
        self._window_fail_at = 0.0
        # 窗口抓取时 region 是「客户区局部坐标」，这里保存客户区的屏幕矩形，
        # 用于换算屏幕坐标 / 子区域发布 / 窗口抓取失败时回退全屏裁切。
        self._window_client: tuple[int, int, int, int] | None = None
        self._window_region_full = False   # 当前 region 是否正好是整块客户区
        self.region: tuple[int, int, int, int] | None = None
        # 命名子区域：画面内像素，相对外层区域左上角
        # hp_bar / mp_bar：自动吃药 OCR 的血条/蓝条数字区域（未设置不影响其它功能）
        self.zones: dict[str, tuple[int, int, int, int] | None] = {
            "me": None, "hp_bar": None, "mp_bar": None}
        self._zone_ratio: dict[str, tuple[float, float, float, float] | None] = {
            "me": None, "hp_bar": None, "mp_bar": None}
        # 当前 self.zones 属于哪一套抓取源（screen/camera/window）：
        # 切换抓取源但还没恢复新区前，防止 _save_capture_config 用空/旧坐标
        # 覆盖已持久化的 camera_zones / window_zones（血条/蓝条/小地图丢失）。
        self._zones_owner: str | None = None
        # 自动吃药 OCR 最新结果：{"hp": {...} | None, "mp": {...} | None, "ts": ...}
        self._vital_result: dict = {"hp": None, "mp": None, "ts": 0.0}
        self._vital_ocr_at = 0.0
        self._vital_seq = 0
        self._vital_log_at: dict[str, float] = {}
        # 脚本按键 / 攻击范围配置（界面编辑，落 key_config.json 供脚本读取）
        self.key_config = load_key_config()
        self.platform_center = dict(self.key_config.get("platform_center") or {})
        self.rest_point = dict(self.key_config.get("rest_point") or {})
        self._minimap_seq = 0
        self._minimap_error_logged = False
        self._minimap_empty_sig = None
        self._mm_diag_at = 0.0          # 黄菱形丢失诊断日志 / 截图限频（10s）
        self._mm_lost_since = 0.0       # 本次丢失的起始时刻（0 = 当前正常）
        self._minimap_tracker = MinimapTracker()
        self._scroll_align = None        # 小地图卷轴对齐（相对滚动+贴边锚点）
        self._scroll_align_key = None    # 对齐器绑定的 (map_id, 画布尺寸)
        self._scroll_align_layers = []   # 平台层缓存（画布坐标）
        self._scroll_align_log_at = 0.0  # [全图·对齐] 日志限频
        self._scroll_align_src = None    # 上一次对齐来源（clamp/rel）
        self._ref_hold = None            # 参考图定位上次结果 (abs_x, abs_y, rel_x, rel_y)
        self._zoom_dialog: MinimapZoomDialog | None = None
        self._zoom_pick_target = "center"   # 放大选点目标：center / rest
        self.realme_class = str(self.key_config["realme_class"])
        self.monster_prefix = str(self.key_config["monster_prefix"])
        self.jz_prefix = str(self.key_config["jz_prefix"])
        self._attack_range = dict(self.key_config["attack_range"])
        # 双层挂机：绳子/安全区只在 zone("me") 第一次设置好后恢复一次
        self._dual_overlays_restored = False
        # 识别帧率：屏幕/窗口抓图节拍 + 采集卡/LKVM 的提交时间闸（key_config.detect_fps）
        self._fps_win: list[float] = []
        self._fps_log_at = time.monotonic()
        self._fps_start_at = time.monotonic()
        self._last_submit_at = 0.0
        self.frame: np.ndarray | None = None
        self.frozen = False
        self.model_path = ""
        self.script_path = ""
        self._req_id = 0
        self._latest_req = -1
        # 预览层 realme 短时保持 + 10s 统计（只影响显示，不改识别/脚本）
        self._realme_last = None
        # outer 块（非放大区）最近一次高置信检出 realme 的时间/置信度；
        # 用于 outer 已稳定检出时跳过 outer_zoom 二次推理
        self._realme_outer_last = None
        self._realme_stat_at = time.monotonic()
        self._realme_total = 0
        self._realme_seen = 0
        self._realme_conf_sum = 0.0
        self._realme_conf_min = 1.0
        self._realme_conf_max = 0.0
        self._realme_low = 0
        self._realme_center = None
        self._realme_jitter = (0.0, 0.0)
        self._realme_miss_run = 0
        self._realme_miss_max = 0
        self._realme_hold_n = 0
        self._realme_hold_log_at = 0.0
        self._realme_edge_log_at = 0.0
        self._busy = False
        self._pending_auto = False
        self._shown_errors: set[str] = set()
        self._wheel_filter = _WheelSafeFilter(self)
        # 全局安装：本轮之后新建的下拉/数值框也自动生效（只拦滚轮改值，
        # 表格、文本框、右侧 QScrollArea 的滚动不受影响）
        _app = QApplication.instance()
        if _app is not None:
            _app.installEventFilter(self._wheel_filter)
        # 巡图叠加层（只影响预览绘制，不参与识别）
        self.overlay_path = ""
        self.overlay_image: QImage | None = None

        # —— 地图搜索（全图巡路用）——
        # 地图库缓存：元素为 (map_id, 下拉显示文本, 搜索键)；搜索框按搜索键模糊匹配
        self._map_lib: list[tuple[str, str, str]] | None = None
        # _load_map_meta 的缓存；fullmap_map_id 变化时清掉
        self._map_meta_cache: dict | None = None
        # 平台拓扑图缓存：(map_id, PlatformGraph)；换图时按 map_id 自动重建
        self._platform_graph_cache = None

        self.bridge = _Bridge()
        self.bridge.panic.connect(self._on_panic)
        self.bridge.start_script.connect(self._on_start_hotkey)
        self.bridge.script_done.connect(self._on_script_done)
        self.core = InputCore(log_fn=self._log_script,
                              serial_port=str(self.key_config.get("serial_port") or ""),
                              background_hwnd=int(self.capture_config.get("hwnd") or 0),
                              background_title=str(self.capture_config.get("title") or ""))
        self.core.set_backend(
            str(self.key_config.get("input_backend") or "serial"), log=False)
        # 手动键鼠转发：只在勾选且脚本/UGP1 未占用时运行
        self._forward_sync = False
        self.forward_hwnd = int(
            self.key_config.get("manual_forward_window_hwnd") or 0)
        self.forward_title = str(
            self.key_config.get("manual_forward_window_title") or "")
        self.manual_forwarder = ManualForwarder(
            self.core, log_fn=self._log_script,
            on_fault=lambda msg: self.bridge.forward_failed.emit(str(msg)))
        self.bridge.forward_failed.connect(self._on_forward_failed)
        self.monitor = get_monitor()
        self.script_runner = ScriptRunner(self.core, self.monitor, self._log_script)
        self.script_runner.on_finished = lambda p, ok, m: self.bridge.script_done.emit(p, ok, m)

        # 「开始挂机」勾选框的自动回弹保护：程序化 setChecked 不再触发启停
        self._auto_sync = False
        self._build_ui()
        if str(self.key_config.get("input_backend") or "serial") == "serial":
            self.core.set_backend("serial", log=False,
                                  serial_port=self._serial_port_value())
        self.ugp1 = ObsBridge(self.core, self)
        self.ugp1.set_gain(self.ugp1_gain_spin.value(), log=False)
        self.ugp1.set_prewarm_click(
            self.key_config.get("ugp1_prewarm_click"), log=False)
        self.ugp1.set_mouse_output(
            self.ugp1_mouse_output_check.isChecked(), log=False)
        self.ugp1.status_changed.connect(self._on_ugp1_status)
        self.ugp1.frame_received.connect(self._on_ugp1_frame)
        self.ugp1.log.connect(self._log_script)
        self.ugp1.set_cursor_probe(self._cursor_probe_snapshot)
        self.ugp1.set_target_rect_provider(self._bridge_target_rect)
        self.ugp1.set_esc_region_provider(self._bridge_esc_region)
        self.ugp1.esc_trail.connect(self._append_bridge_trail)
        self._update_ugp1_buttons()
        # 断线提醒：沿用宿主同一条企业微信通道（webhook / 界面模拟）
        self.notifier = WeChatNotifier(self.core)
        self.ugp1_notify_log.connect(self._log_script)
        self._ugp1_was_connected = False
        self._ugp1_mute_notify = False
        self._ugp1_alert_pending = False
        self._ugp1_alert_sent = False
        self._ugp1_last_alert_at = 0.0
        self._ugp1_down_detail = ""
        self._ugp1_down_timer = QTimer(self)
        self._ugp1_down_timer.setSingleShot(True)
        self._ugp1_down_timer.timeout.connect(self._on_ugp1_down_timeout)
        self.bridge.log.connect(self._append_log)
        # 界面日志同步写到 outputs/logs/ui.log（超 2MB 自动滚一份 .old），
        # 便于手动转发这类问题离线排查。
        self._log_file = ""
        try:
            _log_dir = os.path.join(app_dir(), "logs")
            os.makedirs(_log_dir, exist_ok=True)
            _log_path = os.path.join(_log_dir, "ui.log")
            if os.path.isfile(_log_path) and os.path.getsize(_log_path) > 2 * 1024 * 1024:
                os.replace(_log_path, _log_path + ".old")
            self._log_file = _log_path
        except Exception:
            self._log_file = ""
        # 日志按模块单独管理：UI 可按模块筛选显示；各模块独立落盘到 logs/modules/
        self._log_module_filter = ""
        self._log_buffer = deque(maxlen=3000)
        self._log_files: dict[str, str] = {}
        if self._log_file:
            try:
                _mod_dir = os.path.join(os.path.dirname(self._log_file), "modules")
                os.makedirs(_mod_dir, exist_ok=True)
                for _m, _f in LOG_MODULE_FILES.items():
                    _mp = os.path.join(_mod_dir, _f)
                    if os.path.isfile(_mp) and os.path.getsize(_mp) > 2 * 1024 * 1024:
                        os.replace(_mp, _mp + ".old")
                    self._log_files[_m] = _mp
            except Exception:
                self._log_files = {}
        self._setup_detect_thread()
        self._setup_vital_thread()
        self._setup_monitor()

        self.capture_timer = QTimer(self)
        # 精确节拍：LKVM/采集卡按 60fps 预览，默认 CoarseTimer 会被系统合并到 ~15.6ms，
        # 实际只有 ~40~50fps；PreciseTimer 才能稳定跑满 60fps 且不额外空转。
        self.capture_timer.setTimerType(Qt.PreciseTimer)
        self.capture_timer.timeout.connect(self._on_tick)

        # 鼠标坐标轮询：直接调 GetCursorPos，开销极小，30ms 一次（约 33Hz）
        self.coord_timer = QTimer(self)
        self.coord_timer.timeout.connect(self._update_coords)
        self.coord_timer.start(30)

        # 手动转发状态：500ms 刷新目标窗口客户区与状态文案
        self.forward_timer = QTimer(self)
        self.forward_timer.timeout.connect(self._refresh_forward_status)
        self.forward_timer.start(500)

        # UGP1 鼠标红点：最近一次有效 screen_point（桌面绝对坐标）+ 接收时间。
        # 心跳/无动作帧不带坐标，这里只在有新坐标时更新，过期或断开才清除。
        self._um_cursor_screen: tuple[float, float] | None = None
        self._um_cursor_at = 0.0
        # UM 消息触发的帧率提升：收到 UM 活动消息期间为 True（默认 False → 30fps）
        self._um_fps_boost = False
        self._um_last_frame_at = 0.0
        # 画面实测光标（模板定位）：只用于轨迹取证和首帧闭环初始化。
        # 没有分数够高的匹配就明确置空，绝不用模型值冒充真实光标。
        self._cursor_tpl = None
        self._cursor_tpl_loaded = False
        self._cursor_probe: dict | None = None
        self._cursor_probe_lock = threading.Lock()
        self._cursor_probe_error_logged = False
        # shapes 轨迹（预览图像像素）：退出小游戏后保留，下一局开始时清空
        self._traj_key: tuple[int, int] | None = None
        self._traj_points: list[tuple[float, float]] = []
        # 脚本实际鼠标轨迹（预览图像像素）：从 outputs/pointer_trail.json 读
        self._ptr_trail_session = None
        self._ptr_trail_read_at = 0.0
        self._ptr_trail_seen_at = 0.0
        # 最近一次「状态帧」（阶段事件/心跳）里的游戏状态：
        # (running, in_minigame, game_type, game_number, round_id)。
        # UM 的 MOVE 帧只带 screen_point，不带这些字段，必须沿用最近状态，
        # 否则整段会被判成「非 shapes」，一条轨迹都画不出来。
        self._traj_live: tuple[bool, bool, str, int, int] | None = None
        self._traj_logged_at = 0
        self.um_cursor_timer = QTimer(self)
        self.um_cursor_timer.timeout.connect(self._refresh_um_cursor)
        self.um_cursor_timer.start(500)
        # 脚本鼠标轨迹预览：100ms 刷新一次（只读小文件，不参与识别）
        self.ptr_trail_timer = QTimer(self)
        self.ptr_trail_timer.timeout.connect(self._refresh_pointer_trail)
        self.ptr_trail_timer.start(100)

        self._preselect_model()
        # 恢复上次选择的脚本（文件不存在则忽略并提示，避免启动即报错）
        saved_script = str(self.capture_config.get("script_path") or "")
        if saved_script:
            if os.path.isfile(saved_script):
                self._set_script(saved_script, persist=False)
            else:
                self._log_script(
                    f"[脚本] 上次的脚本已不存在：{saved_script}（请重新选择）")
        self._refresh_status()
        # 启动不自动选定屏幕区域：必须由用户手动框选外层区域后才开始抓屏 / 识别。
        # 之前的 zones.json 只作为「上次画过」的记录，不自动套用到本次启动。
        mode_hint = (
            "窗口抓取：只在窗口客户区内单击/拖动（越界自动夹到客户区），"
            "结果按客户区局部坐标记录"
            if self.capture_source == "window" else
            "屏幕抓取：单击处即外层区域左上角，默认生成 1366×768")
        self._log_script(
            f"[区域] 启动未选定识别区域：请点「选择区域」——{mode_hint}；"
            "框好后 me 子区域会自动算出并以框显示在预览图上")
        if self.capture_source == "window":
            cfg = self.capture_config
            self._log_script(
                "[抓取源] 上次使用窗口抓取"
                f"（标题「{cfg.get('title') or ''}」"
                f" / 句柄 0x{int(cfg.get('hwnd') or 0):X}）："
                "点「应用窗口抓取」即可恢复；窗口被遮挡也能拿到画面，最小化不支持")
        self._restore_overlay()
        self._restore_last_session()
        self._refresh_platform_marker()
        self._refresh_rest_marker()
        self._log_script(
            "[输入] 当前输入后端="
            f"{self._backend_label(str(self.key_config.get('input_backend') or 'serial'))}"
            "（脚本启动时读取 key_config.json）")

    # ================================================================== #
    # UI
    # ================================================================== #
    def _build_ui(self) -> None:
        self.setStyleSheet(QSS)
        central = QWidget()
        outer = QHBoxLayout(central)
        outer.setContentsMargins(12, 12, 12, 12)
        outer.setSpacing(12)

        splitter = QSplitter(Qt.Horizontal)

        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(8)

        title = QLabel("屏幕区域识别")
        title.setObjectName("Title")
        subtitle = QLabel("点「选择区域」：屏幕模式在整个桌面选，窗口模式只允许在窗口客户区内选"
                          "（点击处为左上角，默认生成 1366×768）。"
                          "检测结果以彩色框 + 类别图例叠加显示。")
        subtitle.setObjectName("Subtitle")
        subtitle.setWordWrap(True)
        left_layout.addWidget(title)
        left_layout.addWidget(subtitle)

        self.display = DisplayWidget()
        self.display.zone_changed.connect(self._on_zone_changed)
        self.display.sub_region_changed.connect(self._on_sub_region_changed)
        self.display.overlay_moved.connect(self._on_overlay_moved)
        self.display.image_clicked.connect(self._on_platform_clicked)
        self.display.rope_changed.connect(self._on_display_rope_changed)
        self.display.safe_zones_changed.connect(self._on_display_safe_zones_changed)
        self.display.combat_fence_changed.connect(self._on_combat_fence_changed)

        # 预览缩放：默认 100%（1:1 像素），可放大/缩小；Ctrl+滚轮也可缩放
        zoom_row = QHBoxLayout()
        zoom_row.setSpacing(6)
        self.btn_zoom_out = QPushButton("−")
        self.btn_zoom_out.setFixedWidth(34)
        self.btn_zoom_out.setToolTip("缩小预览（Ctrl+滚轮也可以）")
        self.btn_zoom_in = QPushButton("+")
        self.btn_zoom_in.setFixedWidth(34)
        self.btn_zoom_in.setToolTip("放大预览（Ctrl+滚轮也可以）")
        self.btn_zoom_100 = QPushButton("100%")
        self.btn_zoom_100.setToolTip("按 1:1 像素显示，并回到左上角")
        self.btn_zoom_fit = QPushButton("全图")
        self.btn_zoom_fit.setToolTip("缩放到整帧刚好放进预览，并回到左上角")
        self.zoom_label = QLabel("70%")
        self.zoom_label.setObjectName("Coord")
        self.btn_zoom_out.clicked.connect(
            lambda: self.display.set_zoom(self.display.zoom() / 1.25))
        self.btn_zoom_in.clicked.connect(
            lambda: self.display.set_zoom(self.display.zoom() * 1.25))
        self.btn_zoom_100.clicked.connect(self._reset_preview_zoom)
        self.btn_zoom_fit.clicked.connect(self._fit_preview_all)
        self.display.zoom_changed.connect(self._on_preview_zoom_changed)
        zoom_row.addWidget(QLabel("缩放"))
        zoom_row.addWidget(self.btn_zoom_out)
        zoom_row.addWidget(self.zoom_label)
        zoom_row.addWidget(self.btn_zoom_in)
        zoom_row.addWidget(self.btn_zoom_100)
        zoom_row.addWidget(self.btn_zoom_fit)
        zoom_row.addStretch(1)
        left_layout.addLayout(zoom_row)

        # 1:1/放大时画面可能大于可视区，用滚动区承载，滚动条查看其余部分
        self.preview_scroll = QScrollArea()
        self.preview_scroll.setWidget(self.display)
        self.preview_scroll.setWidgetResizable(False)
        self.preview_scroll.setAlignment(Qt.AlignCenter)
        self.preview_scroll.setFrameShape(QScrollArea.NoFrame)
        left_layout.addWidget(self.preview_scroll, 1)

        # 固定位置的鼠标坐标实时显示
        coord_row = QHBoxLayout()
        coord_row.setSpacing(18)
        self.coord_abs = QLabel("绝对坐标   X ----   Y ----")
        self.coord_abs.setObjectName("Coord")
        self.coord_abs.setFont(QFont("Consolas", 11))
        self.coord_rel = QLabel("区域内     X ----   Y ----   （未设置区域）")
        self.coord_rel.setObjectName("Coord")
        self.coord_rel.setFont(QFont("Consolas", 11))
        coord_row.addWidget(self.coord_abs)
        coord_row.addWidget(self.coord_rel)
        coord_row.addStretch(1)
        left_layout.addLayout(coord_row)

        self.summary_label = QLabel("等待图像…")
        self.summary_label.setObjectName("Summary")
        left_layout.addWidget(self.summary_label)

        splitter.addWidget(left)

        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(10)

        # 右侧按功能分标签页：每个标签页内部各自纵向滚动
        def _make_tab_page():
            page = QWidget()
            page_lay = QVBoxLayout(page)
            page_lay.setContentsMargins(4, 6, 4, 4)
            page_lay.setSpacing(10)
            area = QScrollArea()
            area.setWidgetResizable(True)
            area.setWidget(page)
            area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            area.setFrameShape(QScrollArea.NoFrame)
            return area, page, page_lay

        tab_screen, page_screen, lay_screen = _make_tab_page()
        tab_canvas, page_canvas, lay_canvas = _make_tab_page()
        tab_keys, page_keys, lay_keys = _make_tab_page()
        tab_auto, page_auto, lay_auto = _make_tab_page()
        tab_pub, page_pub, lay_pub = _make_tab_page()

        # 画布视图标签页内的分组（控件在下方按键组构建时逐一放入这些布局）
        # 最上方放「画布视图」显示开关，其余分组在下面
        canvas_top_form = QFormLayout()
        lay_canvas.addLayout(canvas_top_form)
        self._canvas_page_layout = lay_canvas
        g_canvas_map = QGroupBox("画布与地图")
        canvas_form = QFormLayout(g_canvas_map)
        lay_canvas.addWidget(g_canvas_map)
        g_canvas_center = QGroupBox("平台中心")
        v_canvas_center = QVBoxLayout(g_canvas_center)
        lay_canvas.addWidget(g_canvas_center)
        g_canvas_rope = QGroupBox("绳子 / 安全区 / 瞬移点 / 下跳点")
        v_canvas_rope = QVBoxLayout(g_canvas_rope)
        lay_canvas.addWidget(g_canvas_rope)
        g_canvas_rest = QGroupBox("休息区")
        v_canvas_rest = QVBoxLayout(g_canvas_rest)
        lay_canvas.addWidget(g_canvas_rest)

        # ---------------- 屏幕区域 ----------------
        g_region = QGroupBox("1 · 屏幕区域")
        v = QVBoxLayout(g_region)
        row = QHBoxLayout()
        self.btn_select = QPushButton("选择屏幕区域")
        self.btn_select.setToolTip(
            "单击：点击处为左上角，直接生成 1366×768；靠近边缘会自动内移。\n"
            "按住拖动：自定义大小（微调入口）。Esc 取消。\n"
            "窗口抓取时只能在窗口客户区内选，越界自动夹到客户区，结果记客户区局部坐标。")
        self.btn_select.clicked.connect(self._choose_region)
        self.btn_fullscreen = QPushButton("全图")
        self.btn_fullscreen.setToolTip(
            "一键把识别区域扩到整块画面：\n"
            "- 屏幕抓取：整块虚拟桌面（多显示器的并集）；\n"
            "- 窗口抓取：整块窗口客户区；\n"
            "- 采集卡 / LKVM：整块画面（等同「全帧」按钮）。\n"
            "改完后 me 子区域按新外层自动重算。")
        self.btn_fullscreen.clicked.connect(self._apply_fullscreen_region)
        self.btn_clear_region = QPushButton("清除")
        self.btn_clear_region.clicked.connect(self._clear_region)
        row.addWidget(self.btn_select, 1)
        row.addWidget(self.btn_fullscreen)
        row.addWidget(self.btn_clear_region)
        v.addLayout(row)

        # 抓取源：屏幕区域（默认，回退方案）/ 按窗口抓取（窗口被遮挡也能拿到画面）
        src_row = QHBoxLayout()
        self.capture_mode_combo = QComboBox()
        self.capture_mode_combo.addItem("屏幕区域（全屏裁区域）", "screen")
        self.capture_mode_combo.addItem("窗口（被遮挡也能抓）", "window")
        self.capture_mode_combo.addItem("采集卡（USB 视频）", "camera")
        self.capture_mode_combo.addItem("LKVM 共享内存", "lkvm")
        self.capture_mode_combo.setCurrentIndex(
            max(0, self.capture_mode_combo.findData(self.capture_source)))
        self.capture_mode_combo.currentIndexChanged.connect(self._on_capture_mode_changed)
        self._wheel_safe(self.capture_mode_combo)
        src_row.addWidget(QLabel("抓取源"))
        src_row.addWidget(self.capture_mode_combo, 1)
        v.addLayout(src_row)

        win_row = QHBoxLayout()
        self.window_title_edit = QLineEdit(str(self.capture_config.get("title") or ""))
        self.window_title_edit.setPlaceholderText("窗口标题关键词（子串匹配）")
        self.window_title_edit.setToolTip(
            "按标题定位窗口，大小写不敏感、子串匹配；留空则只用句柄。")
        self.window_title_edit.editingFinished.connect(self._on_window_fields_changed)
        self.window_hwnd_edit = QLineEdit(
            f"0x{int(self.capture_config.get('hwnd') or 0):X}"
            if int(self.capture_config.get("hwnd") or 0) else "")
        self.window_hwnd_edit.setPlaceholderText("句柄（可空）")
        self.window_hwnd_edit.setFixedWidth(96)
        self.window_hwnd_edit.setToolTip(
            "十六进制（0x1234）或十进制；填写时优先用句柄，失效后按标题重新查找。")
        self.window_hwnd_edit.editingFinished.connect(self._on_window_fields_changed)
        win_row.addWidget(self.window_title_edit, 1)
        win_row.addWidget(QLabel("句柄"))
        win_row.addWidget(self.window_hwnd_edit)
        v.addLayout(win_row)

        win_btn_row = QHBoxLayout()
        self.btn_pick_window = QPushButton("选择窗口…")
        self.btn_pick_window.clicked.connect(self._pick_window)
        self.btn_apply_window = QPushButton("应用窗口抓取")
        self.btn_apply_window.clicked.connect(self._apply_window_capture)
        win_btn_row.addWidget(self.btn_pick_window, 1)
        win_btn_row.addWidget(self.btn_apply_window, 1)
        v.addLayout(win_btn_row)

        # 调整被捕获窗口本身的内容区尺寸（物理像素，已扣掉边框/标题栏）
        size_row = QHBoxLayout()
        self.window_width_spin = QSpinBox()
        self.window_width_spin.setRange(64, 8192)
        self.window_width_spin.setSingleStep(10)
        self.window_width_spin.setSuffix(" px")
        self.window_width_spin.setFixedWidth(64)
        self.window_width_spin.setValue(DEFAULT_WINDOW_CLIENT[0])
        self.window_width_spin.setToolTip("被捕获窗口的内容区（客户区）宽度，物理像素")
        self.window_height_spin = QSpinBox()
        self.window_height_spin.setRange(64, 8192)
        self.window_height_spin.setSingleStep(10)
        self.window_height_spin.setSuffix(" px")
        self.window_height_spin.setFixedWidth(64)
        self.window_height_spin.setValue(DEFAULT_WINDOW_CLIENT[1])
        self.window_height_spin.setToolTip("被捕获窗口的内容区（客户区）高度，物理像素")
        self.btn_resize_window = QPushButton("调整窗口大小")
        self.btn_resize_window.setEnabled(False)
        self.btn_resize_window.setToolTip(
            "按上面的内容区尺寸调整被捕获的窗口本身（不是抓取区域）。\n"
            "按物理像素、自动扣除边框与标题栏；成功后外层区域与 me 子区域同步重算。")
        self.btn_resize_window.clicked.connect(self._resize_target_window)
        size_row.addWidget(QLabel("窗口内容"))
        size_row.addWidget(self.window_width_spin)
        size_row.addWidget(QLabel("×"))
        size_row.addWidget(self.window_height_spin)
        size_row.addStretch(1)
        self._wheel_safe(self.window_width_spin, self.window_height_spin)
        v.addLayout(size_row)
        v.addWidget(self.btn_resize_window)

        # 采集卡识别区域：采集卡没有“窗口”，用画面内的 X/Y/宽/高 决定识别范围；
        # 默认整帧，切到采集卡时自动填满。只在采集卡模式显示。
        self.cam_region_row = QWidget()
        cr = QHBoxLayout(self.cam_region_row)
        cr.setContentsMargins(0, 0, 0, 0)

        def _cam_spin(lo, hi, val, tip):
            sp = QSpinBox()
            sp.setRange(lo, hi)
            sp.setSingleStep(10)
            sp.setFixedWidth(64)
            sp.setValue(val)
            sp.setToolTip(tip)
            sp.valueChanged.connect(self._on_camera_region_changed)
            self._wheel_safe(sp)
            return sp

        self.cam_x_spin = _cam_spin(0, 8192, 0, "识别区域左上角 X（画面像素）")
        self.cam_y_spin = _cam_spin(0, 8192, 0, "识别区域左上角 Y（画面像素）")
        self.cam_w_spin = _cam_spin(16, 8192, 1920, "识别区域宽度（画面像素）")
        self.cam_h_spin = _cam_spin(16, 8192, 1080, "识别区域高度（画面像素）")
        self.btn_cam_full = QPushButton("全帧")
        self.btn_cam_full.setToolTip("把识别区域恢复成整帧（默认值）")
        self.btn_cam_full.clicked.connect(self._reset_camera_region)
        cr.addWidget(QLabel("识别区域 X"))
        cr.addWidget(self.cam_x_spin)
        cr.addWidget(QLabel("Y"))
        cr.addWidget(self.cam_y_spin)
        cr.addWidget(QLabel("宽"))
        cr.addWidget(self.cam_w_spin)
        cr.addWidget(QLabel("高"))
        cr.addWidget(self.cam_h_spin)
        cr.addWidget(self.btn_cam_full)
        cr.addStretch(1)
        v.addWidget(self.cam_region_row)
        self.cam_region_row.setVisible(False)

        # 左键拖框目标：识别区域 / 小地图区域（一次只改一个，互不覆盖）
        target_row = QHBoxLayout()
        target_row.addWidget(QLabel("拖框目标"))
        self.draw_target_combo = QComboBox()
        self.draw_target_combo.addItem("识别区域", "recognition")
        self.draw_target_combo.addItem("小地图区域", "zone")
        self.draw_target_combo.addItem("血条", "hp_bar")
        self.draw_target_combo.addItem("蓝条区域", "mp_bar")
        self.draw_target_combo.addItem("战斗电子围栏", "combat_fence")
        self.draw_target_combo.setToolTip(
            "左键拖框只设置所选目标；右键只清除所选目标，互不覆盖。\n"
            "识别区域：采集卡/LKVM 送检裁剪范围；小地图区域：小地图识别范围；\n"
            "血条 / 蓝条区域：自动吃药 OCR 识别 HP/MP 数字的框选范围；\n"
            "战斗电子围栏：在小地图内拖框，只限制战斗，不限制巡路和绳梯。")
        self.draw_target_combo.currentIndexChanged.connect(self._on_draw_target_changed)
        target_row.addWidget(self.draw_target_combo)
        self.draw_target_hint = QLabel("当前：小地图区域")
        self.draw_target_hint.setObjectName("Hint")
        target_row.addWidget(self.draw_target_hint)
        target_row.addStretch(1)
        v.addLayout(target_row)
        self._apply_draw_target("zone")   # 初始默认：小地图区域（与 display 默认一致）

        # LKVM 共享内存读取：名称可填，留空时按“扫描/自动选择”找活跃流
        lkvm_row = QHBoxLayout()
        self.lkvm_name_edit = QLineEdit()
        self.lkvm_name_edit.setPlaceholderText("留空自动扫描；如 LocalKVM_Frame_v1")
        self.btn_lkvm_scan = QPushButton("扫描")
        self.btn_lkvm_scan.setToolTip("扫描当前桌面会话里活跃的 LKVM v1 共享内存")
        self.btn_lkvm_scan.clicked.connect(self._scan_lkvm_streams)
        lkvm_row.addWidget(QLabel("LKVM 名称"))
        lkvm_row.addWidget(self.lkvm_name_edit, 1)
        lkvm_row.addWidget(self.btn_lkvm_scan)
        v.addLayout(lkvm_row)

        self.capture_label = QLabel(self._capture_source_text())
        self.capture_label.setObjectName("Hint")
        self.capture_label.setWordWrap(True)
        v.addWidget(self.capture_label)

        # 巡图叠加层：只影响预览绘制，不参与识别；位置随上次启动恢复
        ov_row = QHBoxLayout()
        self.btn_overlay_load = QPushButton("上传巡图图层")
        self.btn_overlay_load.setToolTip(
            "选择一张图片（推荐带透明通道的 PNG），叠加显示在预览画面上。\n"
            "在预览里按住鼠标左键可拖动位置；位置会保存，下次启动自动恢复。\n"
            "图层只影响显示，不参与识别、不改动检测框。")
        self.btn_overlay_load.clicked.connect(self._choose_overlay)
        self.btn_overlay_clear = QPushButton("清除图层")
        self.btn_overlay_clear.clicked.connect(self._clear_overlay)
        ov_row.addWidget(self.btn_overlay_load, 1)
        ov_row.addWidget(self.btn_overlay_clear)
        v.addLayout(ov_row)
        self.overlay_label = QLabel("巡图图层：未加载")
        self.overlay_label.setObjectName("Hint")
        self.overlay_label.setWordWrap(True)
        v.addWidget(self.overlay_label)

        form = QFormLayout()
        self.live_check = QCheckBox("实时刷新预览")
        self.live_check.setChecked(True)
        self.live_check.toggled.connect(self._update_timer)
        form.addRow(self.live_check)

        self.freeze_check = QCheckBox("冻结当前画面（停止刷新，用这一帧做识别）")
        self.freeze_check.toggled.connect(self._toggle_freeze)
        form.addRow(self.freeze_check)
        v.addLayout(form)

        self.region_label = QLabel("区域：未设置")
        self.region_label.setObjectName("Hint")
        self.region_label.setWordWrap(True)
        v.addWidget(self.region_label)

        self.sub_label = QLabel("子区域：未绘制（在左侧预览图上按住左键拖拽绘制，右键清除）")
        self.sub_label.setObjectName("Hint")
        self.sub_label.setWordWrap(True)
        v.addWidget(self.sub_label)
        lay_screen.addWidget(g_region)

        # ---------------- 模型与识别 ----------------
        g_model = QGroupBox("2 · 模型与识别")
        v = QVBoxLayout(g_model)
        row = QHBoxLayout()
        self.btn_model = QPushButton("选择模型…")
        self.btn_model.clicked.connect(self._choose_model)
        self.btn_default_model = QPushButton("默认")
        self.btn_default_model.setToolTip("使用程序目录下的 yolov8n.pt（需自行下载或联网自动下载）")
        self.btn_default_model.clicked.connect(self._choose_default_model)
        row.addWidget(self.btn_model, 1)
        row.addWidget(self.btn_default_model)
        v.addLayout(row)

        self.model_edit = QLineEdit()
        self.model_edit.setReadOnly(True)
        self.model_edit.setPlaceholderText("未加载模型（.pt / .onnx），识别功能不可用")
        v.addWidget(self.model_edit)

        row = QHBoxLayout()
        self.btn_detect = QPushButton("识别当前画面")
        self.btn_detect.setObjectName("Primary")
        self.btn_detect.clicked.connect(self._detect_now)
        self.detect_auto_check = QCheckBox("自动识别（实时）")
        self.detect_auto_check.setChecked(True)
        self.detect_auto_check.setToolTip(
            "框选区域后自动持续识别，无需再点按钮。\n"
            "取消勾选即停止自动识别，回到按需识别（点「识别当前画面」）。"
        )
        self.detect_auto_check.toggled.connect(self._on_auto_toggled)
        self.preview_pause_check = QCheckBox("省电（暂停预览）")
        self.preview_pause_check.setChecked(False)
        self.preview_pause_check.setToolTip(
            "勾选后暂停主预览画面重绘，降低长时间挂机的 CPU/GPU 占用；\n"
            "YOLO 识别、小地图定位与自动吃药仍正常全速运行。")
        row.addWidget(self.btn_detect, 1)
        row.addWidget(self.detect_auto_check)
        row.addWidget(self.preview_pause_check)
        v.addLayout(row)

        dev_row = QHBoxLayout()
        dev_row.addWidget(QLabel("推理设备"))
        self.infer_device = QComboBox()
        self.infer_device.addItem("自动（有 GPU 用 GPU）", "auto")
        self.infer_device.addItem("CPU", "cpu")
        self.infer_device.addItem("GPU 0", "0")
        self.infer_device.setToolTip(
            "只影响 YOLO 模型推理，不影响抓屏/小地图 CV。\n"
            "CPU 兼容性最好；GPU 需要 CUDA 版 torch 与可用的 NVIDIA 显卡。\n"
            "切换后下一帧识别即生效，无需重新加载模型。")
        idx = self.infer_device.findData(
            str(self.capture_config.get("infer_device") or "cpu"))
        self.infer_device.setCurrentIndex(idx if idx >= 0 else 1)
        self.infer_device.currentIndexChanged.connect(self._on_infer_device_changed)
        dev_row.addWidget(self.infer_device, 1)
        v.addLayout(dev_row)

        self.model_status = QLabel("模型：未加载")
        self.model_status.setObjectName("Hint")
        self.model_status.setWordWrap(True)
        v.addWidget(self.model_status)
        lay_screen.addWidget(g_model)

        # ---------------- 统计 ----------------
        g_stats = QGroupBox("3 · 检测统计")
        v = QVBoxLayout(g_stats)
        self.stats_table = QTableWidget(0, 3)
        self.stats_table.setHorizontalHeaderLabels(["类别", "数量", "最高置信度"])
        self.stats_table.verticalHeader().setVisible(False)
        self.stats_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.stats_table.setSelectionMode(QTableWidget.NoSelection)
        self.stats_table.horizontalHeader().setStretchLastSection(True)
        self.stats_table.setMinimumHeight(130)
        v.addWidget(self.stats_table)

        lay_screen.addWidget(g_stats)

        # ---------------- 按键与攻击 ----------------
        g_keys = QGroupBox("4 · 按键与攻击（脚本）")
        v = QVBoxLayout(g_keys)
        key_form = QFormLayout()
        # 角色ID / 名字模板 / 帽子辅助 / 帽子颜色 / 帽子状态 → 归入「屏幕与识别」标签页
        g_realme = QGroupBox("角色识别辅助（名字模板 / 帽子）")
        realme_form = QFormLayout(g_realme)
        self.attack_key_edit = QLineEdit(str(self.key_config["attack_key"]))
        self.attack_key_edit.setMaxLength(16)
        self.attack_key_edit.setToolTip("脚本持续攻击用的按键名，例如 z / x / space")
        self.attack_key_edit.editingFinished.connect(self._save_key_config_now)
        key_form.addRow("攻击键", self.attack_key_edit)

        self.realme_name_edit = QLineEdit(
            str(self.key_config.get("realme_id") or "Sakalili"))
        self.realme_name_edit.setMaxLength(32)
        self.realme_name_edit.setToolTip(
            "角色名字（如 Sakalili），用于名字牌模板匹配辅助识别 realme")
        self.realme_name_edit.editingFinished.connect(self._save_key_config_now)
        # 角色ID 放在「屏幕与识别」标签页的名字模板上方
        realme_form.addRow("角色ID", self.realme_name_edit)

        self.realme_facing_combos = {}
        facing_row = QHBoxLayout()
        for suffix, default in (("l", "left"), ("m", "right"), ("r", "middle")):
            facing_row.addWidget(QLabel("realme_" + suffix))
            combo = QComboBox()
            for label, value in (("朝左", "left"), ("朝右", "right"),
                                 ("中间", "middle"), ("不提供朝向", "none")):
                combo.addItem(label, value)
            combo.setCurrentIndex(max(0, combo.findData(str(
                self.key_config.get("realme_facing_" + suffix, default)))))
            combo.setToolTip("只配置朝向；realme_l/m/r 都始终参与主角色锁定")
            combo.currentIndexChanged.connect(self._save_key_config_now)
            self.realme_facing_combos[suffix] = combo
            facing_row.addWidget(combo)
        facing_row.addStretch(1)
        key_form.addRow("类别朝向", facing_row)

        self.realme_name_status = QLabel("")
        self.realme_name_status.setStyleSheet("color:#8a8a8a;")
        self.realme_name_btn = QPushButton("学习名字模板")
        self.realme_name_btn.setToolTip(
            "点击后在画面上框选角色的名字文字，预览确认后保存为模板")
        self.realme_name_btn.clicked.connect(self._on_learn_realme_name)
        name_row = QHBoxLayout()
        name_row.addWidget(self.realme_name_status, 1)
        name_row.addWidget(self.realme_name_btn)
        realme_form.addRow("名字模板", name_row)
        self._refresh_realme_name_status()

        self.realme_hat_check = QCheckBox("启用帽子辅助（保守加成，最多 +25%）")
        self.realme_hat_check.setChecked(
            bool(self.key_config.get("realme_hat_enabled", True)))
        self.realme_hat_check.toggled.connect(self._save_key_config_now)
        self.realme_hat_tpl_btn = QPushButton("截取帽子模板")
        self.realme_hat_tpl_btn.clicked.connect(self._on_hat_template)
        hat_tpl_row = QHBoxLayout()
        hat_tpl_row.addWidget(self.realme_hat_check, 1)
        hat_tpl_row.addWidget(self.realme_hat_tpl_btn)
        realme_form.addRow("帽子辅助", hat_tpl_row)

        self._hat_hsv = list(self.key_config.get("realme_hat_hsv") or [])
        self.hat_color_combo = QComboBox()
        for label, hsv in (("未设置", []), ("绿色", [60, 150, 150]),
                           ("黄色", [30, 160, 160]), ("红色", [0, 170, 150]),
                           ("蓝色", [110, 150, 150]), ("紫色", [140, 140, 140]),
                           ("自定义 / 画面取色", None)):
            self.hat_color_combo.addItem(label, hsv)
        color_index = 0
        if self._hat_hsv:
            color_index = self.hat_color_combo.count() - 1
            for i in range(1, self.hat_color_combo.count() - 1):
                if list(self.hat_color_combo.itemData(i)) == self._hat_hsv:
                    color_index = i
                    break
        self.hat_color_combo.setCurrentIndex(color_index)
        self.hat_color_combo.currentIndexChanged.connect(self._on_hat_color_preset)
        self.hat_color_btn = QPushButton("画面取色")
        self.hat_color_btn.clicked.connect(self._on_hat_pick_color)
        hat_color_row = QHBoxLayout()
        hat_color_row.addWidget(self.hat_color_combo, 1)
        hat_color_row.addWidget(self.hat_color_btn)
        realme_form.addRow("帽子颜色", hat_color_row)
        self.realme_hat_status = QLabel("")
        self.realme_hat_status.setStyleSheet("color:#8a8a8a;")
        realme_form.addRow("帽子状态", self.realme_hat_status)
        self._refresh_realme_hat_status()
        # 五角星辅助：头顶金色五角星，只加分不扣分，默认开（保持原有行为）
        self.realme_star_check = QCheckBox(
            "启用五角星辅助（头顶金色五角星，只加分，最多 +50%）")
        self.realme_star_check.setToolTip(
            "勾选后：多个 realme 候选分不开时，用头顶金色五角星模板匹配决胜；\n"
            "找不到星不扣分。取消勾选关闭该辅助。修改后脚本下次启动生效。")
        self.realme_star_check.setChecked(
            bool(self.key_config.get("realme_star_enabled", True)))
        self.realme_star_check.toggled.connect(self._save_key_config_now)
        realme_form.addRow("五角星辅助", self.realme_star_check)
        lay_screen.addWidget(g_realme)

        self.group_attack_check = QCheckBox("启用群体攻击（范围内 ≥2 只怪用群攻键）")
        self.group_attack_check.setChecked(
            bool(self.key_config.get("group_attack_enabled", False)))
        self.group_attack_check.setToolTip(
            "勾选后：攻击范围内若同时有 2 只及以上 monster，就按「群体攻击键」；\n"
            "只有 1 只时仍按普通攻击键。不勾选则永远用普通攻击键。\n"
            "修改后脚本下次启动生效。")
        self.group_attack_check.toggled.connect(self._save_key_config_now)
        key_form.addRow("", self.group_attack_check)

        self.group_attack_key_edit = QLineEdit(
            str(self.key_config.get("group_attack_key", "x")))
        self.group_attack_key_edit.setMaxLength(16)
        self.group_attack_key_edit.setToolTip(
            "群体攻击键（例如范围技能键）。仅在勾选「启用群体攻击」且\n"
            "攻击范围内有 2 只及以上 monster 时使用。")
        self.group_attack_key_edit.editingFinished.connect(self._save_key_config_now)
        key_form.addRow("群体攻击键", self.group_attack_key_edit)

        self.group_enemy_check = QCheckBox("启用聚怪站位")
        self.group_enemy_check.setChecked(
            bool(self.key_config.get("group_enemy_enabled", False)))
        self.group_enemy_check.setToolTip(
            "勾选后：所有挂机模式（平台巡逻/双层/多层/全图巡路）都会先把角色移到\n"
            "「能同时覆盖最多怪物」的站位再开打；\n"
            "不勾选：怪物一进攻击范围就直接攻击，不做聚怪走位。\n"
            "修改后脚本下次启动生效。")
        self.group_enemy_check.toggled.connect(self._save_key_config_now)
        key_form.addRow("", self.group_enemy_check)

        self.jump_key_edit = QLineEdit(str(self.key_config.get("jump_key", "c")))
        self.jump_key_edit.setMaxLength(16)
        self.jump_key_edit.setToolTip("平台/巡路卡住时按一下的跳跃键，例如 c / space")
        self.jump_key_edit.editingFinished.connect(self._save_key_config_now)
        key_form.addRow("跳跃键", self.jump_key_edit)

        self.teleport_key_edit = QLineEdit(str(self.key_config.get("teleport_key", "g")))
        self.teleport_key_edit.setMaxLength(16)
        self.teleport_key_edit.setToolTip("瞬移/回城键（全图巡路阶段使用）")
        self.teleport_key_edit.editingFinished.connect(self._save_key_config_now)
        key_form.addRow("瞬移键", self.teleport_key_edit)

        # 自动吃药：总开关（勾选才启用 OCR 与脚本按键）+ 加血/加蓝键 + 吃药比例
        self.potion_enabled_check = QCheckBox(
            "启用自动吃药（OCR 实时识别血条/蓝条，低于比例按加血/加蓝键）")
        self.potion_enabled_check.setChecked(
            bool(self.key_config.get("potion_enabled", False)))
        self.potion_enabled_check.setToolTip(
            "勾选后才启用：后台 OCR 实时识别「血条」「蓝条区域」数字，\n"
            "并把结果写给挂机脚本；血量/蓝量低于设定比例时按对应药键。\n"
            "不勾选 = 完全关闭（不做 OCR、脚本不按药键），默认不勾选。")
        self.potion_enabled_check.toggled.connect(self._on_potion_enabled_toggled)
        key_form.addRow("", self.potion_enabled_check)

        self.heal_key_edit = QLineEdit(str(self.key_config.get("heal_key", "1")))
        self.heal_key_edit.setMaxLength(16)
        self.heal_key_edit.setToolTip(
            "自动吃药：血量低于设定比例时按一下的按键（如 1 / q / pageup）。\n"
            "只在脚本挂机时生效，修改后需重启脚本。")
        self.heal_key_edit.editingFinished.connect(self._save_key_config_now)
        key_form.addRow("加血键", self.heal_key_edit)

        self.mana_key_edit = QLineEdit(str(self.key_config.get("mana_key", "2")))
        self.mana_key_edit.setMaxLength(16)
        self.mana_key_edit.setToolTip(
            "自动吃药：蓝量低于设定比例时按一下的按键（如 2 / e / pagedown）。\n"
            "只在脚本挂机时生效，修改后需重启脚本。")
        self.mana_key_edit.editingFinished.connect(self._save_key_config_now)
        key_form.addRow("加蓝键", self.mana_key_edit)

        potion_row = QHBoxLayout()
        potion_row.setSpacing(6)
        self.hp_potion_spin = QSpinBox()
        self.hp_potion_spin.setRange(0, 100)
        self.hp_potion_spin.setSingleStep(5)
        self.hp_potion_spin.setSuffix(" %")
        self.hp_potion_spin.setFixedWidth(72)
        self.hp_potion_spin.setValue(int(self.key_config.get("hp_potion_pct", 0)))
        self.hp_potion_spin.setToolTip(
            "血量低于该百分比时按「加血键」；0 = 关闭。\n"
            "百分比由「血条」区域 OCR 识别出的 当前值/最大值 自动计算。")
        self.hp_potion_spin.valueChanged.connect(self._save_key_config_now)
        self.mp_potion_spin = QSpinBox()
        self.mp_potion_spin.setRange(0, 100)
        self.mp_potion_spin.setSingleStep(5)
        self.mp_potion_spin.setSuffix(" %")
        self.mp_potion_spin.setFixedWidth(72)
        self.mp_potion_spin.setValue(int(self.key_config.get("mp_potion_pct", 0)))
        self.mp_potion_spin.setToolTip(
            "蓝量低于该百分比时按「加蓝键」；0 = 关闭。\n"
            "百分比由「蓝条区域」OCR 识别出的 当前值/最大值 自动计算。")
        self.mp_potion_spin.valueChanged.connect(self._save_key_config_now)
        potion_row.addWidget(QLabel("血<"))
        potion_row.addWidget(self.hp_potion_spin)
        potion_row.addWidget(QLabel("蓝<"))
        potion_row.addWidget(self.mp_potion_spin)
        potion_row.addStretch(1)
        key_form.addRow("吃药比例", potion_row)
        self._wheel_safe(self.hp_potion_spin, self.mp_potion_spin)
        self.vital_ocr_label = QLabel("")
        self.vital_ocr_label.setObjectName("Hint")
        self.vital_ocr_label.setWordWrap(True)
        self.vital_ocr_label.setToolTip(
            "血条 / 蓝条区域在「屏幕与识别」标签页的「拖框目标」里选择：\n"
            "选「血条」或「蓝条区域」后在左侧预览图上按住左键拖框，右键可清除当前目标。\n"
            "区域随识别区自动持久化，并随「导出按键配置」一起导出 / 导入。")
        key_form.addRow("OCR 状态", self.vital_ocr_label)
        self._refresh_vital_label()

        self.backend_combo = QComboBox()
        self.backend_combo.addItem("物理输出（串口 ESP32-S3，默认）", "serial")
        self.backend_combo.addItem("前台 SendInput", "foreground")
        self.backend_combo.addItem("窗口后台 PostMessage（失焦可用）", "background")
        self.backend_combo.addItem("Moonlight 后台注入（失焦可用）", "moonlight")
        idx = self.backend_combo.findData(
            str(self.key_config.get("input_backend", "serial")))
        self.backend_combo.setCurrentIndex(max(0, idx))
        self.backend_combo.setToolTip(
            "物理输出（默认）：键鼠指令经串口发给 ESP32-S3（115200 8N1）。\n"
            "前台：按键/鼠标发给当前前台窗口。\n"
            "窗口后台：PostMessage 发给「窗口抓取」当前选定的窗口，支持客户区点击、"
            "滚轮与 Unicode 文本；请先应用窗口抓取。\n"
            "Moonlight 后台：把 SDL 键盘/鼠标事件投进 Moonlight 进程，"
            "串流窗口失焦也能操作远端（相对鼠标）。\n"
            "串口打不开时会记日志并回退前台；改动在下次启动脚本时生效。")
        self.backend_combo.currentIndexChanged.connect(self._on_backend_changed)
        self._wheel_safe(self.backend_combo)
        key_form.addRow("输入后端", self.backend_combo)

        port_row = QHBoxLayout()
        self.serial_port_combo = QComboBox()
        self.serial_port_combo.setEditable(True)
        self.serial_port_combo.setMinimumWidth(170)
        self.serial_port_combo.setToolTip(
            "ESP32-S3 所在串口（如 COM4）。留空自动选择 USB 串口；"
            "插拔后点「刷新串口」")
        self.btn_serial_refresh = QPushButton("刷新串口")
        self.btn_serial_refresh.clicked.connect(self._refresh_serial_ports)
        port_row.addWidget(self.serial_port_combo, 1)
        port_row.addWidget(self.btn_serial_refresh)
        key_form.addRow("串口", port_row)
        self._refresh_serial_ports(initial=True)
        self.serial_port_combo.currentIndexChanged.connect(self._on_serial_port_changed)
        if self.serial_port_combo.lineEdit() is not None:
            self.serial_port_combo.lineEdit().editingFinished.connect(
                self._on_serial_port_changed)

        self.mode_combo = QComboBox()
        self.mode_combo.addItem("平台巡逻", "platform_patrol")
        self.mode_combo.addItem("双层挂机", "dual_layer")
        self.mode_combo.addItem("多层挂机", "multi_layer")
        self.mode_combo.addItem("全图巡路", "patrol")
        idx = self.mode_combo.findData(str(self.key_config.get("grind_mode", "platform_patrol")))
        self.mode_combo.setCurrentIndex(max(0, idx))
        self.mode_combo.setToolTip(
            "平台巡逻：黄菱形在容错圈内时，追 realme 寻怪范围内最近的怪，"
            "进攻击范围后开打，不在圈内先回平台中心；"
            "双层挂机：在小地图上画一条绳子（直线）和两个安全区；无怪时走向绳子附近，"
            "根据角色在线上/下方执行跳跃切换层；越出安全区边界会触发保护；"
            "多层挂机：双层挂机的升级版，支持多层地图与自动跳跃；"
            "全图巡路：自动识别当前地图 + 寻路 + 寻怪 + 聚怪的一体化方案")
        self.mode_combo.currentIndexChanged.connect(self._save_key_config_now)
        self.mode_combo.currentIndexChanged.connect(self._refresh_patrol_overlay)
        key_form.addRow("挂机模式", self.mode_combo)

        # 全图巡路：地图搜索（模糊匹配名称库）→ 下拉选择 → 写入 fullmap_map_id
        self.map_search_edit = QLineEdit()
        self.map_search_edit.setPlaceholderText("输入地图名搜索，如：磨菇村 / 南港")
        self.map_search_edit.setToolTip(
            "按「街道+地图名」模糊匹配地图库；输入后在下拉框选择目标地图")
        self.map_search_edit.textChanged.connect(self._on_map_search_changed)
        canvas_form.addRow("地图搜索", self.map_search_edit)

        self.map_pick_combo = QComboBox()
        self.map_pick_combo.setToolTip(
            "匹配到的地图；选中即写入配置，全图巡路用该 map_id 加载平台/传送门")
        # BUG-4：currentIndexChanged 在「点击与静默选中同项」时不触发——
        # 搜索重填后 currentIndex 被 blockSignals 静默置 0，点击第一项
        # 0→0 无变化 → 信号丢失。改用 activated（用户点击必触发，
        # 程序化回显不触发，语义恰好）。
        self.map_pick_combo.activated.connect(self._on_map_picked)
        canvas_form.addRow("地图选择", self.map_pick_combo)

        # 全图巡路：巡路平台与绳子多选（不勾=全图；勾选后仅按所选平台与绳子规划并校验闭环）
        self.platform_filter_combo = _CheckableComboBox()
        self.platform_filter_combo.setToolTip(
            "全图巡路的巡路平台 / 绳子（可多选）：\n"
            "- 勾选后只按所选平台（P）与绳/梯（R/L）规划巡路路径；\n"
            "- 选完自动检测是否能构成闭环并提示「可以闭环」或「巡路无法闭环」；\n"
            "- 全部不勾 = 全图巡路；按地图分别保存，换图自动切换。")
        self.platform_filter_combo.rowToggled.connect(self._on_platform_filter_row)
        canvas_form.addRow("巡路平台/绳", self.platform_filter_combo)

        self.patrol_loop_status_label = QLabel("全图巡路（未限制）")
        self.patrol_loop_status_label.setStyleSheet("color: #8b949e; font-size: 12px;")
        canvas_form.addRow("闭环校验", self.patrol_loop_status_label)

        # 全图巡路：拉黑平台/绳子多选（勾上的平台/绳在脚本侧从拓扑里剔除，不再当平台/绳子用）
        self.blacklist_filter_combo = _CheckableComboBox()
        self.blacklist_filter_combo.setToolTip(
            "全图巡路的拉黑平台 / 绳子（可多选）：\n"
            "- 拉黑的平台不作为巡路目标（不把它当平台处理，路径仍可路过）；\n"
            "- 拉黑的绳子/梯子不再用于爬绳、跳抓等动作；\n"
            "- 按地图分别保存，换图自动切换；全不勾 = 不拉黑。")
        self.blacklist_filter_combo.rowToggled.connect(self._on_blacklist_filter_row)
        canvas_form.addRow("拉黑平台", self.blacklist_filter_combo)

        # 全图巡路动作类型总开关（勾选启用，取消后规划路径时跳过该类高风险动作边）
        edge_row = QHBoxLayout()
        edge_row.setContentsMargins(0, 0, 0, 0)
        edge_row.setSpacing(8)
        self.fullmap_jump_grab_check = QCheckBox("跳抓")
        self.fullmap_jump_grab_check.setChecked(
            bool(self.key_config.get("fullmap_enable_jump_grab", True)))
        self.fullmap_jump_grab_check.setToolTip("允许全图巡路使用「跳抓绳/梯」边")
        self.fullmap_jump_grab_check.toggled.connect(self._on_fullmap_edge_toggle)
        self.fullmap_rope_jump_check = QCheckBox("绳跳")
        self.fullmap_rope_jump_check.setChecked(
            bool(self.key_config.get("fullmap_enable_rope_jump", True)))
        self.fullmap_rope_jump_check.setToolTip("允许全图巡路使用「绳上左右跳」边")
        self.fullmap_rope_jump_check.toggled.connect(self._on_fullmap_edge_toggle)
        self.fullmap_long_drop_check = QCheckBox("长落")
        self.fullmap_long_drop_check.setChecked(
            bool(self.key_config.get("fullmap_enable_long_drop", True)))
        self.fullmap_long_drop_check.setToolTip("允许全图巡路使用「远跳长落」边")
        self.fullmap_long_drop_check.toggled.connect(self._on_fullmap_edge_toggle)
        edge_row.addWidget(self.fullmap_jump_grab_check)
        edge_row.addWidget(self.fullmap_rope_jump_check)
        edge_row.addWidget(self.fullmap_long_drop_check)
        edge_row.addStretch(1)
        canvas_form.addRow("巡路动作", edge_row)

        self._init_map_selection()
        # 延后到事件循环：拓扑构建可能耗时，不阻塞界面搭建
        QTimer.singleShot(0, self._refresh_platform_filter)

        # 画布视图：全图巡路自动拼接的小地图 + 黄点实时位置（内嵌在画布视图标签页顶部）
        self.btn_canvas_view = QPushButton("显示画布视图")
        self.btn_canvas_view.setCheckable(True)
        self.btn_canvas_view.setToolTip(
            "在「画布视图」标签页顶部内嵌显示全图巡路按滚动偏移累积拼接的小地图，\n"
            "黄点为当前画布坐标位置；换图自动重置。")
        self.btn_canvas_view.setChecked(True)
        self.btn_canvas_view.toggled.connect(self._toggle_canvas_dock)
        # 画布视图开关放在画布视图标签页最上方（独立于「画布与地图」分组）
        canvas_top_form.addRow("画布视图", self.btn_canvas_view)
        self._init_canvas_dock()

        self.tolerance_spin = QSpinBox()
        self.tolerance_spin.setRange(0, 5000)
        self.tolerance_spin.setSingleStep(2)
        self.tolerance_spin.setSuffix(" px")
        self.tolerance_spin.setValue(int(self.key_config.get("tolerance_px", 12)))
        self.tolerance_spin.setToolTip("平台挂机的容错半径（小地图上的像素）")
        self.tolerance_spin.valueChanged.connect(self._save_key_config_now)
        self._wheel_safe(self.tolerance_spin)
        key_form.addRow("容错半径", self.tolerance_spin)

        self.patrol_range_w_spin = QSpinBox()
        self.patrol_range_w_spin.setRange(0, 5000)
        self.patrol_range_w_spin.setSingleStep(10)
        self.patrol_range_w_spin.setSuffix(" px")
        self.patrol_range_w_spin.setValue(
            int(self.key_config.get("patrol_range_w_px", 600)))
        self.patrol_range_w_spin.setToolTip(
            "平台巡逻寻怪长方形的水平总宽（屏幕像素，左右方向）。\n"
            "以 realme 当前位置为中心，左右各占一半；与容错半径、攻击范围互相独立。")
        self.patrol_range_w_spin.valueChanged.connect(self._save_key_config_now)
        self._wheel_safe(self.patrol_range_w_spin)
        key_form.addRow("寻怪长度(左右)", self.patrol_range_w_spin)

        self.patrol_range_h_spin = QSpinBox()
        self.patrol_range_h_spin.setRange(0, 5000)
        self.patrol_range_h_spin.setSingleStep(10)
        self.patrol_range_h_spin.setSuffix(" px")
        self.patrol_range_h_spin.setValue(
            int(self.key_config.get("patrol_range_h_px", 600)))
        self.patrol_range_h_spin.setToolTip(
            "平台巡逻寻怪长方形的垂直总高（屏幕像素，上下方向）。\n"
            "以 realme 当前位置为中心，上下各占一半。")
        self.patrol_range_h_spin.valueChanged.connect(self._save_key_config_now)
        self._wheel_safe(self.patrol_range_h_spin)
        key_form.addRow("寻怪宽度(上下)", self.patrol_range_h_spin)

        # 平台巡逻瞬移接近：距离超过阈值时用「方向键 + 瞬移键」靠近，
        # 进入阈值内恢复普通走位；与寻怪长宽、容错半径互相独立。
        # 「启用瞬移」总开关：不勾选时距离/时序置灰，脚本也完全不套用瞬移逻辑。
        self.patrol_teleport_enable_check = QCheckBox("启用瞬移")
        self.patrol_teleport_enable_check.setChecked(
            bool(self.key_config.get("patrol_teleport_enabled", True)))
        self.patrol_teleport_enable_check.setToolTip(
            "勾选后才启用「方向键 + 瞬移键」接近；不勾选时平台巡逻完全\n"
            "退回原来的普通走位，瞬移距离/时序也不生效。")
        self.patrol_teleport_enable_check.toggled.connect(
            self._on_patrol_teleport_enabled_changed)
        key_form.addRow("", self.patrol_teleport_enable_check)

        self.patrol_teleport_dist_spin = QSpinBox()
        self.patrol_teleport_dist_spin.setRange(0, 5000)
        self.patrol_teleport_dist_spin.setSingleStep(10)
        self.patrol_teleport_dist_spin.setSuffix(" px")
        self.patrol_teleport_dist_spin.setValue(
            int(self.key_config.get("patrol_teleport_dist_px", 200)))
        self.patrol_teleport_dist_spin.setToolTip(
            "平台巡逻：目标 monster 与 realme 的距离超过该值（屏幕像素）时，\n"
            "改用「方向键 + 瞬移键」接近；进入该距离内恢复原有走位逻辑。\n"
            "0 = 关闭瞬移接近；与寻怪长宽、容错半径互相独立。")
        self.patrol_teleport_dist_spin.valueChanged.connect(self._save_key_config_now)
        self._wheel_safe(self.patrol_teleport_dist_spin)
        key_form.addRow("瞬移距离", self.patrol_teleport_dist_spin)

        self.patrol_teleport_order_combo = QComboBox()
        self.patrol_teleport_order_combo.addItem("按住方向→按瞬移键", "dir_then_key")
        self.patrol_teleport_order_combo.addItem("先按瞬移键→给方向", "key_then_dir")
        order = str(self.key_config.get("patrol_teleport_order") or "dir_then_key")
        order_idx = self.patrol_teleport_order_combo.findData(order)
        self.patrol_teleport_order_combo.setCurrentIndex(max(0, order_idx))
        self.patrol_teleport_order_combo.setToolTip(
            "瞬移接近时两个键的先后顺序；中间会留一段短间隔，避免同帧冲突。\n"
            "按游戏实际机制选择，不确定时两种都试。")
        self.patrol_teleport_order_combo.currentIndexChanged.connect(
            self._save_key_config_now)
        self._wheel_safe(self.patrol_teleport_order_combo)
        key_form.addRow("瞬移时序", self.patrol_teleport_order_combo)
        self._sync_patrol_teleport_enabled()

        center_row = QHBoxLayout()
        self.btn_pick_center = QPushButton("点选平台中心")
        self.btn_pick_center.setCheckable(True)
        self.btn_pick_center.setToolTip(
            "按下后在左侧预览的小地图区域里点一下，设定平台中心；\n"
            "预览会显示十字和容错圈，坐标保存到 key_config.json")
        self.btn_pick_center.toggled.connect(self._on_pick_center_toggled)
        self.btn_zoom_pick = QPushButton("放大选点…")
        self.btn_zoom_pick.setToolTip(
            "把小地图区域放大 2–6 倍再点平台中心；\n"
            "点击位置会精确换算回小地图局部坐标保存。")
        self.btn_zoom_pick.clicked.connect(
            lambda: self._open_zoom_picker("center"))
        self.center_label = QLabel("平台中心：未设置")
        self.center_label.setObjectName("Hint")
        self.center_label.setWordWrap(True)
        center_row.addWidget(self.btn_pick_center)
        center_row.addWidget(self.btn_zoom_pick)
        v_canvas_center.addLayout(center_row)
        v_canvas_center.addWidget(self.center_label)

        # ---- 双层挂机：绳子 + 安全区 ----
        dual_row = QHBoxLayout()
        self.btn_draw_rope = QPushButton("画绳子")
        self.btn_draw_rope.setToolTip(
            "打开放大窗口画绳子：在放大的小地图上左键点两次定一条**垂直线**；\n"
            "X 锁定第一次点击的位置，第二次只需点绳子上下位置；\n"
            "右键可取消已点的第一个端点。")
        self.btn_draw_rope.clicked.connect(lambda: self._open_zoom_picker("rope"))
        self.btn_pick_rope = QPushButton("取绳点：开始")
        self.btn_pick_rope.setToolTip(
            "把角色站在绳子上，点一下记录起点（取当前黄菱形中心）；\n"
            "再移动到绳子另一端，点第二下记录终点（同样取黄菱形中心）；\n"
            "两点强制垂直、X 取平均，绳子和黄菱形的 X 完全一致，不用手动点准。")
        self.btn_pick_rope.clicked.connect(self._on_pick_rope_point)
        self.btn_clear_rope = QPushButton("清除绳子")
        self.btn_clear_rope.setToolTip("清除已画的绳子")
        self.btn_clear_rope.clicked.connect(self._on_clear_rope)
        self.btn_straighten_rope = QPushButton("拉直绳子")
        self.btn_straighten_rope.setToolTip(
            "把已保存的倾斜绳子全部改成垂直线（X 取原绳子中心，不改变脚本判定的 X）；\n"
            "老配置建议先用这个拉直，之后重画的绳子本身就会锁定垂直。")
        self.btn_straighten_rope.clicked.connect(self._on_straighten_ropes)
        self.btn_draw_safe = QPushButton("画安全区")
        self.btn_draw_safe.setToolTip(
            "打开放大窗口画安全区：在放大的小地图上左键拖框画矩形（最多两个）；\n"
            "右键清除最后一个。")
        self.btn_draw_safe.clicked.connect(lambda: self._open_zoom_picker("safe"))
        self.btn_clear_safe = QPushButton("清除安全区")
        self.btn_clear_safe.setToolTip("清除所有安全区")
        self.btn_clear_safe.clicked.connect(self._on_clear_safe_zones)
        self.btn_draw_tp = QPushButton("点瞬移点")
        self.btn_draw_tp.setToolTip(
            "打开放大窗口点瞬移点：左键逐个添加（下层→上层用），右键撤销最后一个；\n"
            "脚本在下层长时间无怪时会走到最近的瞬移点，按 上+瞬移键 切到上层。")
        self.btn_draw_tp.clicked.connect(lambda: self._open_zoom_picker("tp"))
        self.btn_clear_tp = QPushButton("清除瞬移点")
        self.btn_clear_tp.setToolTip("清除所有瞬移点")
        self.btn_clear_tp.clicked.connect(self._on_clear_teleports)
        dual_row.addWidget(self.btn_draw_rope)
        dual_row.addWidget(self.btn_pick_rope)
        dual_row.addWidget(self.btn_clear_rope)
        dual_row.addWidget(self.btn_draw_tp)
        dual_row.addWidget(self.btn_clear_tp)
        dual_row.addWidget(self.btn_draw_safe)
        dual_row.addWidget(self.btn_clear_safe)
        v_canvas_rope.addLayout(dual_row)
        # 下跳点：上层→下层用，可多个；没有下跳点时脚本原地 下+跳
        drop_row = QHBoxLayout()
        self.btn_draw_drop = QPushButton("点下跳点")
        self.btn_draw_drop.setToolTip(
            "打开放大窗口点下跳点（上层→下层用）：左键逐个添加，右键撤销最后一个。\n"
            "上层无怪切下层时，脚本会走到最近的下跳点再 下+跳；没有下跳点则原地跳。")
        self.btn_draw_drop.clicked.connect(lambda: self._open_zoom_picker("drop"))
        self.btn_clear_drop = QPushButton("清除下跳点")
        self.btn_clear_drop.setToolTip("清除所有下跳点")
        self.btn_clear_drop.clicked.connect(self._on_clear_drop_points)
        drop_row.addWidget(self.btn_draw_drop)
        drop_row.addWidget(self.btn_clear_drop)
        drop_row.addStretch(1)
        v_canvas_rope.addLayout(drop_row)
        # 绳子 / 瞬移点 / 下跳点 / 安全区 可导出成 JSON，换机或重装时一键导入
        dual_io_row = QHBoxLayout()
        self.btn_export_map = QPushButton("导出配置…")
        self.btn_export_map.setToolTip(
            "把当前的绳子 / 瞬移点 / 下跳点 / 安全区导出成 JSON 文件，便于备份或换机导入")
        self.btn_export_map.clicked.connect(self._on_export_minimap_geometry)
        self.btn_import_map = QPushButton("导入配置…")
        self.btn_import_map.setToolTip(
            "从 JSON 文件导入绳子 / 瞬移点 / 下跳点 / 安全区；\n"
            "坐标按小地图实际尺寸自动缩放，导入后立即保存并生效")
        self.btn_import_map.clicked.connect(self._on_import_minimap_geometry)
        dual_io_row.addWidget(self.btn_export_map)
        dual_io_row.addWidget(self.btn_import_map)
        dual_io_row.addWidget(self.btn_straighten_rope)
        dual_io_row.addStretch(1)
        v_canvas_rope.addLayout(dual_io_row)
        self.dual_info_label = QLabel("绳子：未设置 | 瞬移点：未设置 | 安全区：未设置")
        self.dual_info_label.setObjectName("Hint")
        self.dual_info_label.setWordWrap(True)
        v_canvas_rope.addWidget(self.dual_info_label)

        # 休息点：挂机时长到 → 走到休息点 X → 按一次跳跃 → 休息倒计时 → 回到挂机；
        # 关闭即完全恢复原纯挂机，不影响原有巡逻 / 攻击逻辑。
        rest_row = QHBoxLayout()
        self.rest_enabled_check = QCheckBox("启用休息点")
        self.rest_enabled_check.setChecked(
            bool(self.key_config.get("rest_enabled", False)))
        self.rest_enabled_check.setToolTip(
            "开启后：挂机时长到了先普通走位接近，进入「跳跃起点」距离后持续跳跃"
            "到休息点范围内，休息一段时间后返回，如此循环。\n"
            "关闭 = 完全恢复原来的纯挂机。")
        self.rest_enabled_check.toggled.connect(self._on_rest_enabled_toggled)
        self.btn_zoom_pick_rest = QPushButton("放大选休息点…")
        self.btn_zoom_pick_rest.setToolTip(
            "把小地图区域放大后点一下设定休息点；允许选在平台容错圈之外。\n"
            "坐标保存到 key_config.json，供脚本前往/返回。")
        self.btn_zoom_pick_rest.clicked.connect(
            lambda: self._open_zoom_picker("rest"))
        rest_row.addWidget(self.rest_enabled_check)
        rest_row.addWidget(self.btn_zoom_pick_rest)
        v_canvas_rest.addLayout(rest_row)

        rest_time_row = QHBoxLayout()
        self.rest_grind_spin = QSpinBox()
        self.rest_grind_spin.setRange(1, 86400)
        self.rest_grind_spin.setSuffix(" s")
        self.rest_grind_spin.setValue(
            int(self.key_config.get("rest_grind_s", 300)))
        self.rest_grind_spin.setToolTip(
            "每次挂机多久去休息一次（基准值，脚本每次按 ±15% 随机）。")
        self.rest_grind_spin.valueChanged.connect(self._save_key_config_now)
        self.rest_rest_spin = QSpinBox()
        self.rest_rest_spin.setRange(1, 86400)
        self.rest_rest_spin.setSuffix(" s")
        self.rest_rest_spin.setValue(
            int(self.key_config.get("rest_rest_s", 60)))
        self.rest_rest_spin.setToolTip(
            "每次休息多久（基准值，脚本每次按 ±15% 随机）。")
        self.rest_rest_spin.valueChanged.connect(self._save_key_config_now)
        self._wheel_safe(self.rest_grind_spin, self.rest_rest_spin)
        rest_time_row.addWidget(QLabel("挂机时长"))
        rest_time_row.addWidget(self.rest_grind_spin, 1)
        rest_time_row.addWidget(QLabel("休息时长"))
        rest_time_row.addWidget(self.rest_rest_spin, 1)
        v_canvas_rest.addLayout(rest_time_row)

        rest_area_row = QHBoxLayout()
        self.rest_radius_spin = QDoubleSpinBox()
        self.rest_radius_spin.setRange(0.5, 50.0)
        self.rest_radius_spin.setSingleStep(0.5)
        self.rest_radius_spin.setDecimals(1)
        self.rest_radius_spin.setSuffix(" px")
        self.rest_radius_spin.setValue(
            float(self.key_config.get("rest_radius_px", 6.0)))
        self.rest_radius_spin.setToolTip(
            "休息点范围半径（小地图像素）：dx²+dy² 在圆内才算到达；"
            "休息期间离开会自动走回。默认 6px。")
        self.rest_radius_spin.valueChanged.connect(self._save_key_config_now)
        self._wheel_safe(self.rest_radius_spin)
        rest_area_row.addWidget(QLabel("范围半径"))
        rest_area_row.addWidget(self.rest_radius_spin, 1)
        self.rest_jump_spin = QDoubleSpinBox()
        self.rest_jump_spin.setRange(0.0, 500.0)
        self.rest_jump_spin.setSingleStep(5.0)
        self.rest_jump_spin.setDecimals(0)
        self.rest_jump_spin.setSuffix(" px")
        self.rest_jump_spin.setValue(
            float(self.key_config.get("rest_jump_start_px", 40.0)))
        self.rest_jump_spin.setToolTip(
            "水平距离小于它才进入「持续跳跃靠近」；之前只普通走位。默认 40px。")
        self.rest_jump_spin.valueChanged.connect(self._save_key_config_now)
        self._wheel_safe(self.rest_jump_spin)
        rest_area_row.addWidget(QLabel("跳跃起点"))
        rest_area_row.addWidget(self.rest_jump_spin, 1)
        v_canvas_rest.addLayout(rest_area_row)

        self.rest_label = QLabel("休息点：未设置")
        self.rest_label.setObjectName("Hint")
        self.rest_label.setWordWrap(True)
        v_canvas_rest.addWidget(self.rest_label)

        v.addLayout(key_form)

        self.range_spins: dict[str, QSpinBox] = {}
        rng_row1 = QHBoxLayout()
        rng_row2 = QHBoxLayout()
        for side, label, row, tip in (
                ("up", "上", rng_row1, "以 realme 框为基准向上外扩的像素"),
                ("down", "下", rng_row1, "以 realme 框为基准向下外扩的像素"),
                ("forward", "前方", rng_row2,
                 "角色朝向前方的攻击距离（单方向，攻击矩形随朝向旋转）")):
            box = QSpinBox()
            box.setRange(0, 3000)
            box.setSingleStep(5)
            box.setSuffix(" px")
            box.setFixedWidth(76)
            box.setValue(int(self._attack_range.get(side, 0)))
            box.setToolTip(tip)
            box.valueChanged.connect(self._save_key_config_now)
            self.range_spins[side] = box
            row.addWidget(QLabel(label))
            row.addWidget(box, 1)
        v.addLayout(rng_row1)
        v.addLayout(rng_row2)

        # 群攻范围（横向，左右各一个方向；仅勾选群攻时生效）
        rng_row3 = QHBoxLayout()
        rng_row3.addWidget(QLabel("群攻横向(左右)"))
        self.group_range_spin = QSpinBox()
        self.group_range_spin.setRange(0, 3000)
        self.group_range_spin.setSingleStep(5)
        self.group_range_spin.setSuffix(" px")
        self.group_range_spin.setFixedWidth(76)
        self.group_range_spin.setValue(int(
            self.key_config.get("group_attack_range", 250)))
        self.group_range_spin.setToolTip(
            "启用群体攻击时的横向范围：角色左右各方向的像素，"
            "形成以角色为中心的对称矩形；上下仍沿用上面的上/下值。")
        self.group_range_spin.valueChanged.connect(self._save_key_config_now)
        rng_row3.addWidget(self.group_range_spin, 1)
        v.addLayout(rng_row3)

        self._wheel_safe(*self.range_spins.values(), self.group_range_spin)
        key_hint = QLabel(
            "攻击判定：realme 框按「上/下/前方」像素外扩后得到朝向前方的攻击矩形，"
            "范围内出现 monster*（monster、monster1…）→ 按住攻击键；"
            "启用群体攻击时：范围内 ≥2 只怪改用群攻键，且横向范围改用「群攻横向」值。"
            "脚本桥接报告 shapes 小游戏进行中时禁止攻击。"
            "这里的改动保存为 key_config.json，"
            "重新启动脚本后生效（运行中的脚本不热更新）。")
        key_hint.setObjectName("Hint")
        key_hint.setWordWrap(True)
        v.addWidget(key_hint)

        # 4 个定时按键：按键名 / 按住时长 / 间隔都可改；间隔是固定基准，
        # 实际按住时长由脚本按 ±15% 随机（下限 60ms）
        self.timed_enabled: list[QCheckBox] = []
        self.timed_key_edit: list[QLineEdit] = []
        self.timed_hold: list[QDoubleSpinBox] = []
        self.timed_interval: list[QDoubleSpinBox] = []
        for index, slot in enumerate(self.key_config["timed_keys"]):
            row1 = QHBoxLayout()
            enable = QCheckBox(f"定时 {index + 1}")
            enable.setChecked(bool(slot["enabled"]))
            enable.toggled.connect(self._save_key_config_now)
            key_edit = QLineEdit(str(slot["key"]))
            key_edit.setMaxLength(16)
            key_edit.setFixedWidth(48)
            key_edit.setToolTip("游戏里的按键名，例如 1 / f / space")
            key_edit.editingFinished.connect(self._save_key_config_now)
            hold = QDoubleSpinBox()
            hold.setRange(0.01, 10.0)
            hold.setDecimals(2)
            hold.setSingleStep(0.05)
            hold.setSuffix(" s")
            hold.setFixedWidth(70)
            hold.setValue(float(slot["hold"]))
            hold.setToolTip("单次按住时长基准（秒）；每次按下按 ±15% 随机，不低于 60ms")
            hold.valueChanged.connect(self._save_key_config_now)
            interval = QDoubleSpinBox()
            interval.setRange(1.0, 86400.0)
            interval.setDecimals(1)
            interval.setSingleStep(10.0)
            interval.setSuffix(" s")
            interval.setFixedWidth(82)
            interval.setValue(max(1.0, float(slot.get("interval", 1.0))))
            interval.setToolTip("距上次实际触发的秒数（固定基准，不做随机）")
            interval.valueChanged.connect(self._save_key_config_now)
            row1.addWidget(enable)
            row1.addWidget(key_edit, 1)
            row2 = QHBoxLayout()
            row2.setSpacing(6)
            row2.addWidget(QLabel("按住"))
            row2.addWidget(hold)
            row2.addWidget(QLabel("每"))
            row2.addWidget(interval)
            row2.addStretch(1)
            v.addLayout(row1)
            v.addLayout(row2)
            self.timed_enabled.append(enable)
            self.timed_key_edit.append(key_edit)
            self.timed_hold.append(hold)
            self.timed_interval.append(interval)
        self._wheel_safe(*self.timed_hold, *self.timed_interval)

        # 按键标签页配置导入 / 导出（JSON）：只处理「按键」标签页自己的参数，
        # 不碰角色识别辅助 / 画布 / 屏幕与识别 / 自动化等其它标签页的配置。
        key_io_row = QHBoxLayout()
        self.btn_export_key_cfg = QPushButton("导出按键配置…")
        self.btn_export_key_cfg.setToolTip(
            "只导出「按键」标签页当前配置（按键 / 攻击 / 挂机模式 / 巡逻与瞬移 / "
            "攻击范围 / 定时按键 / 自动吃药与血条蓝条区域比例）成 JSON 文件；"
            "不含其它标签页的参数")
        self.btn_export_key_cfg.clicked.connect(self._on_export_key_attack_config)
        self.btn_import_key_cfg = QPushButton("导入按键配置…")
        self.btn_import_key_cfg.setToolTip(
            "从 JSON 文件导入「按键」标签页配置：只覆盖文件里出现的按键页字段，\n"
            "血条/蓝条区域按比例还原；其它标签页参数保持不变；\n"
            "导入后立即保存并刷新界面；运行中的脚本需重启后生效")
        self.btn_import_key_cfg.clicked.connect(self._on_import_key_attack_config)
        key_io_row.addWidget(self.btn_export_key_cfg)
        key_io_row.addWidget(self.btn_import_key_cfg)
        key_io_row.addStretch(1)
        v.addLayout(key_io_row)
        lay_keys.addWidget(g_keys)

        # ---------------- 脚本 ----------------
        g_script = QGroupBox("5 · 键鼠自动化脚本")
        v = QVBoxLayout(g_script)
        self.btn_load_script = QPushButton("加载 .py 脚本…")
        self.btn_load_script.clicked.connect(self._load_script)
        v.addWidget(self.btn_load_script)

        self.script_label = QLabel("脚本：未加载")
        self.script_label.setObjectName("Hint")
        self.script_label.setWordWrap(True)
        v.addWidget(self.script_label)

        warn = QLabel(
            "⚠ 风险提示：脚本会以当前用户权限真实操作键盘和鼠标（移动、点击、输入）。"
            "请只加载你信任的脚本；加载后不会自动执行，必须手动点击「运行」。"
        )
        warn.setObjectName("Warn")
        warn.setWordWrap(True)
        v.addWidget(warn)

        self.risk_check = QCheckBox("我已知悉风险，运行后果由我承担")
        self.risk_check.toggled.connect(self._update_script_buttons)
        v.addWidget(self.risk_check)

        # 与「运行/停止」共用同一条启停链路：勾选=运行，取消=停止；
        # 热键/按钮/异常退出/急停/关窗都会把勾选状态同步回来。
        self.auto_check = QCheckBox("开始挂机")
        self.auto_check.setToolTip(
            "勾选：按当前选择的模式启动脚本（等同「运行」）。\n"
            "取消：停止脚本（等同「停止」）。\n"
            "F11 启动、F12 急停、脚本自行退出、关窗都会自动同步这个勾选框。")
        self.auto_check.toggled.connect(self._on_auto_toggle)
        v.addWidget(self.auto_check)

        self.reconnect_check = QCheckBox("断线后自动重连（仅挂机脚本运行时）")
        self.reconnect_check.setChecked(bool(self.key_config.get("reconnect_enabled", False)))
        self.reconnect_check.setToolTip(
            "参考图连续两个新鲜帧确认后才接管；先释放全部按键并停止战斗，"
            "地图就绪两帧后恢复。F12/停止始终优先。参考图目录可在 key_config.json 配置。")
        self.reconnect_check.toggled.connect(self._save_key_config_now)
        v.addWidget(self.reconnect_check)
        reconnect_form = QFormLayout()
        self.reconnect_mode_combo = QComboBox()
        self.reconnect_mode_combo.addItem("自动识别官方/经典登录页", "auto")
        self.reconnect_mode_combo.addItem("官方登录页", "official")
        self.reconnect_mode_combo.addItem("经典登录页", "classic")
        idx = self.reconnect_mode_combo.findData(
            str(self.key_config.get("reconnect_login_mode", "auto")))
        self.reconnect_mode_combo.setCurrentIndex(max(0, idx))
        self.reconnect_mode_combo.currentIndexChanged.connect(self._save_key_config_now)
        self._wheel_safe(self.reconnect_mode_combo)
        reconnect_form.addRow("登录页", self.reconnect_mode_combo)
        self.reconnect_account_edit = QLineEdit(
            str(self.key_config.get("reconnect_account", "")))
        self.reconnect_account_edit.setMaxLength(256)
        self.reconnect_account_edit.editingFinished.connect(self._save_key_config_now)
        reconnect_form.addRow("账号", self.reconnect_account_edit)
        self.reconnect_password_edit = QLineEdit()
        self.reconnect_password_edit.setEchoMode(QLineEdit.Password)
        self.reconnect_password_edit.setMaxLength(512)
        self.reconnect_password_edit.setPlaceholderText(
            "已保存 DPAPI 密文；留空保持不变"
            if self.key_config.get("reconnect_password_dpapi") else
            "输入后仅保存当前 Windows 用户的 DPAPI 密文")
        self.reconnect_password_edit.editingFinished.connect(self._save_key_config_now)
        reconnect_form.addRow("密码", self.reconnect_password_edit)
        v.addLayout(reconnect_form)

        row = QHBoxLayout()
        self.btn_run = QPushButton("运行")
        self.btn_run.setObjectName("Primary")
        self.btn_run.setToolTip(
            "只做链路准备：启动脚本桥接监听，由主程序执行插件 move_px/click；\n"
            "不启动挂机脚本、不触发识别。勾选「开始挂机」才真正挂机。")
        self.btn_run.clicked.connect(self._run_link)
        self.btn_stop = QPushButton("停止")
        self.btn_stop.setObjectName("Danger")
        self.btn_stop.setToolTip(
            "与 F12 急停完全同一条路径：立即终止挂机脚本、断开 UGP1，\n"
            "补发全零状态帧并关闭串口，然后复位待机状态。\n"
            "（实时预览/识别不受影响，需要停请取消「实时预览」。）")
        self.btn_stop.clicked.connect(lambda: self._on_panic("停止按钮"))
        row.addWidget(self.btn_run)
        row.addWidget(self.btn_stop)
        v.addLayout(row)

        self.stop_hint = QLabel(
            "全局热键：F11 启动脚本 / F12 急停（立即中断脚本并补发所有按键释放）")
        self.stop_hint.setObjectName("Hint")
        self.stop_hint.setWordWrap(True)
        v.addWidget(self.stop_hint)

        log_bar = QHBoxLayout()
        log_title = QLabel("脚本日志")
        log_title.setObjectName("Hint")
        log_bar.addWidget(log_title)
        log_bar.addStretch(1)
        self.log_filter_combo = QComboBox()
        self.log_filter_combo.addItem("全部")
        for _m in LOG_MODULE_NAMES:
            self.log_filter_combo.addItem(_m)
        self.log_filter_combo.setToolTip(
            "日志按模块筛选显示：选中某模块后上方日志框只显示该模块的行；\n"
            "磁盘 ui.log 仍记录全量，各模块同时单独落盘到 outputs/logs/modules/")
        self.log_filter_combo.currentIndexChanged.connect(self._on_log_filter_changed)
        log_bar.addWidget(self.log_filter_combo)
        self.btn_clear_log = QPushButton("清除日志")
        self.btn_clear_log.setToolTip("只清空上方日志框的显示内容，不会删除磁盘上的日志文件")
        self.btn_clear_log.clicked.connect(self._clear_log)
        log_bar.addWidget(self.btn_clear_log)
        v.addLayout(log_bar)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMinimumHeight(120)
        self.log_view.setPlaceholderText("脚本日志输出…")
        v.addWidget(self.log_view)
        lay_auto.addWidget(g_script)

        # ---------------- 手动键鼠转发 ----------------
        g_forward = QGroupBox("6 · 手动键鼠转发（串口 HID 桥）")
        v = QVBoxLayout(g_forward)
        self.forward_check = QCheckBox(
            "启用键鼠转发到目标机（仅目标窗口前台时）")
        self.forward_check.setToolTip(
            "勾选后：本机键鼠状态按 60Hz 经物理输出串口发给 ESP32-S3 HID 桥。\n"
            "只读转发，不拦截本机键鼠；只有目标窗口处于前台时才发送，\n"
            "切走/最小化会立即补一帧全零状态。\n"
            "脚本运行、脚本桥接监听、F12 急停、关窗都会自动停止转发。")
        self.forward_check.toggled.connect(self._on_forward_toggled)
        v.addWidget(self.forward_check)

        forward_row = QHBoxLayout()
        self.forward_window_label = QLabel("目标窗口：未选择")
        self.forward_window_label.setObjectName("Hint")
        self.forward_window_label.setWordWrap(True)
        forward_row.addWidget(self.forward_window_label, 1)
        self.btn_forward_pick = QPushButton("选择…")
        self.btn_forward_pick.setToolTip(
            "选择接收键鼠的目标窗口（通常是 Moonlight 串流窗口）。\n"
            "未选择时启用转发会依次尝试：上次的窗口、窗口抓取句柄、Moonlight 窗口。")
        self.btn_forward_pick.clicked.connect(self._pick_forward_window)
        forward_row.addWidget(self.btn_forward_pick)
        v.addLayout(forward_row)

        self.forward_status = QLabel("状态：未启用")
        self.forward_status.setObjectName("Hint")
        self.forward_status.setWordWrap(True)
        v.addWidget(self.forward_status)

        forward_hint = QLabel(
            "只读转发：本机键鼠不被拦截；目标窗口不在前台时自动暂停并补发零状态。\n"
            "脚本运行或脚本桥接监听期间不可用；转发时 F11 启动脚本会被忽略。")
        forward_hint.setObjectName("Hint")
        forward_hint.setWordWrap(True)
        v.addWidget(forward_hint)
        self._refresh_forward_window_label()
        lay_auto.addWidget(g_forward)

        # ---------------- 脚本桥接（TCP NDJSON 服务） ----------------
        g_ugp1 = QGroupBox("7 · 脚本桥接（TCP NDJSON 服务）")
        v = QVBoxLayout(g_ugp1)
        ugp1_form = QFormLayout()
        self.ugp1_host_edit = QLineEdit(
            str(self.key_config.get("bridge_host") or BRIDGE_DEFAULT_HOST))
        self.ugp1_host_edit.setMaxLength(64)
        self.ugp1_host_edit.setPlaceholderText("127.0.0.1")
        self.ugp1_host_edit.setToolTip(
            "监听地址，默认只监听本机回环 127.0.0.1。\n"
            "OBS 插件「Script Bridge Host」填同一个地址。")
        self.ugp1_host_edit.editingFinished.connect(self._save_key_config_now)
        ugp1_form.addRow("监听地址", self.ugp1_host_edit)

        self.ugp1_port_spin = QSpinBox()
        self.ugp1_port_spin.setRange(1, 65535)
        self.ugp1_port_spin.setValue(
            int(self.key_config.get("bridge_port") or BRIDGE_DEFAULT_PORT))
        self.ugp1_port_spin.setToolTip(
            "监听端口，默认 24910（插件默认值）。\n"
            "OBS 插件「Script Bridge Port」要填同一个端口。")
        self.ugp1_port_spin.valueChanged.connect(self._on_ugp1_port_changed)
        self._wheel_safe(self.ugp1_port_spin)
        ugp1_form.addRow("监听端口", self.ugp1_port_spin)

        self.ugp1_gain_spin = QDoubleSpinBox()
        self.ugp1_gain_spin.setRange(0.20, 5.00)
        self.ugp1_gain_spin.setSingleStep(0.05)
        self.ugp1_gain_spin.setDecimals(2)
        self.ugp1_gain_spin.setValue(
            float(self.key_config.get("ugp1_mouse_gain", 1.0) or 1.0))
        self.ugp1_gain_spin.setToolTip(
            "Moonlight 远端指针加速补偿：增益 = 远端实际位移 / 发送位移。\n"
            "例如发 100px 实际走 130px，填 1.30；程序发送 delta/增益。\n"
            "前台 SendInput 不使用该值。")
        self.ugp1_gain_spin.valueChanged.connect(self._on_ugp1_gain_changed)
        self._wheel_safe(self.ugp1_gain_spin)
        ugp1_form.addRow("远端增益", self.ugp1_gain_spin)

        # 鼠标输出总开关：默认不勾选 = 停发（只收状态/提示/预览）
        self.ugp1_mouse_output_check = QCheckBox("鼠标输出(move/点击/预热)")
        self.ugp1_mouse_output_check.setChecked(
            bool(self.key_config.get("ugp1_mouse_output_enabled", False)))
        self.ugp1_mouse_output_check.setToolTip(
            "勾选后才把插件的 move_px/click 和进入小游戏的预热点击发给目标窗口。\n"
            "不勾选时只停发鼠标注入；监听、状态提示、企业微信提醒、\n"
            "预览绿圈与品红轨迹都照常。切换立即生效并保存。")
        self.ugp1_mouse_output_check.toggled.connect(
            self._on_ugp1_mouse_output_changed)
        ugp1_form.addRow("鼠标输出", self.ugp1_mouse_output_check)
        v.addLayout(ugp1_form)

        ugp1_btns = QHBoxLayout()
        self.btn_ugp1_listen = QPushButton("启动监听")
        self.btn_ugp1_listen.setObjectName("Primary")
        self.btn_ugp1_listen.setToolTip(
            "在本机监听 TCP 端口，等 OBS 插件连上来；\n"
            "插件 Ping 能看到 HID/接管状态才算真正通。")
        self.btn_ugp1_listen.clicked.connect(self._connect_ugp1)
        self.btn_ugp1_stop = QPushButton("停止监听")
        self.btn_ugp1_stop.setObjectName("Danger")
        self.btn_ugp1_stop.clicked.connect(self._disconnect_ugp1)
        self.btn_ugp1_reset = QPushButton("重置光标模型")
        self.btn_ugp1_reset.setToolTip(
            "清空 Moonlight 远端光标模型；下一帧 MOVE/CLICK 视作已对齐。\n"
            "手动把远端光标放到目标附近、换局或换后端后可用。")
        self.btn_ugp1_reset.clicked.connect(self._reset_ugp1_cursor)
        ugp1_btns.addWidget(self.btn_ugp1_listen)
        ugp1_btns.addWidget(self.btn_ugp1_stop)
        ugp1_btns.addWidget(self.btn_ugp1_reset)
        v.addLayout(ugp1_btns)

        self.ugp1_status_label = QLabel("状态：未监听")
        self.ugp1_status_label.setObjectName("Hint")
        self.ugp1_status_label.setWordWrap(True)
        v.addWidget(self.ugp1_status_label)

        self.ugp1_frame_label = QLabel("最近一帧：—")
        self.ugp1_frame_label.setObjectName("Hint")
        self.ugp1_frame_label.setWordWrap(True)
        v.addWidget(self.ugp1_frame_label)

        ugp1_hint = QLabel(
            "OBS 插件「Script Bridge TCP NDJSON」把 Host/Port 指到本机后，"
            "插件负责识别与 60Hz 拟人轨迹，本程序负责把 move_px/click 落到目标窗口。\n"
            "协议与 obs-lkvm 本地网关一致：start/heartbeat/end 为接管租约，"
            "超时未续期会自动释放全部按键。")
        ugp1_hint.setObjectName("Hint")
        ugp1_hint.setWordWrap(True)
        v.addWidget(ugp1_hint)
        lay_auto.addWidget(g_ugp1)

        # ---------------- 发布 LKVM（原独立 lkvm_publisher.py 集成进主程序） ----------------
        g_pub = QGroupBox("发布 LKVM（采集卡 → 共享内存）")
        v_pub = QVBoxLayout(g_pub)
        pub_form = QFormLayout()
        self.lkvm_pub_name_edit = QLineEdit(
            str(self.capture_config.get("lkvm_publish_name") or "LocalKVM_Frame_v1"))
        self.lkvm_pub_name_edit.setToolTip("发布到该共享内存名称；不要加 Global\\ 前缀")
        pub_form.addRow("共享内存名称", self.lkvm_pub_name_edit)
        v_pub.addLayout(pub_form)
        pub_btns = QHBoxLayout()
        self.btn_lkvm_pub_start = QPushButton("启动发布")
        self.btn_lkvm_pub_start.setObjectName("Primary")
        self.btn_lkvm_pub_start.setToolTip("打开采集卡并在后台线程把画面写入共享内存")
        self.btn_lkvm_pub_start.clicked.connect(self._start_lkvm_publish)
        self.btn_lkvm_pub_stop = QPushButton("停止发布")
        self.btn_lkvm_pub_stop.setEnabled(False)
        self.btn_lkvm_pub_stop.clicked.connect(self._stop_lkvm_publish)
        pub_btns.addWidget(self.btn_lkvm_pub_start)
        pub_btns.addWidget(self.btn_lkvm_pub_stop)
        pub_btns.addStretch(1)
        v_pub.addLayout(pub_btns)
        self.lkvm_pub_state_label = QLabel("状态：已停止")
        self.lkvm_pub_fps_label = QLabel("帧率：—（实际发布速率）")
        self.lkvm_pub_size_label = QLabel("尺寸：—")
        self.lkvm_pub_cost_label = QLabel("耗时：—")
        self.lkvm_pub_shm_label = QLabel("共享内存：—")
        self.lkvm_pub_note_label = QLabel("")
        for _lb in (self.lkvm_pub_state_label, self.lkvm_pub_fps_label,
                    self.lkvm_pub_size_label, self.lkvm_pub_cost_label,
                    self.lkvm_pub_shm_label, self.lkvm_pub_note_label):
            _lb.setObjectName("Hint")
            _lb.setWordWrap(True)
            v_pub.addWidget(_lb)
        pub_hint = QLabel(
            "发布线程独占采集卡：启动后若当前抓取源是采集卡/LKVM，主程序会自动切到"
            "「LKVM 共享内存」读取自己发布的同一路流（预览/识别/脚本共用）；"
            "也可在「屏幕与识别」页把抓取源设为「LKVM 共享内存」并填同名。\n"
            f"帧率策略：默认 {LKVM_PUB_FPS_DEFAULT}fps；收到 UM 消息期间自动升到最高 "
            f"{LKVM_PUB_FPS_MAX}fps，UM 结束时回到 {LKVM_PUB_FPS_DEFAULT}fps。\n"
            "默认不自动启动；停止或退出时会先把共享内存写入端标记退出，再释放采集卡。")
        pub_hint.setObjectName("Hint")
        pub_hint.setWordWrap(True)
        v_pub.addWidget(pub_hint)
        lay_pub.addWidget(g_pub)

        for _lay in (lay_screen, lay_canvas, lay_keys, lay_auto, lay_pub):
            _lay.addStretch(1)
        self.right_tabs = QTabWidget()
        self.right_tabs.addTab(tab_screen, "屏幕与识别")
        self.right_tabs.addTab(tab_canvas, "画布视图")
        self.right_tabs.addTab(tab_keys, "按键")
        self.right_tabs.addTab(tab_auto, "自动化")
        self.right_tabs.addTab(tab_pub, "发布LKVM")
        right_layout.addWidget(self.right_tabs)

        # 发布状态刷新定时器（500ms，同独立发布端）
        self._lkvm_pub_timer = QTimer(self)
        self._lkvm_pub_timer.setInterval(500)
        self._lkvm_pub_timer.timeout.connect(self._refresh_lkvm_publish_status)

        # 右侧控件栏：宽度按各标签页内容的最大宽度一次定死，
        # 保证所有控件完整显示、不需要横向滚动；固定下来避免按钮文字变化
        # （如"识别中…"）导致整栏宽度抖动。每个标签页内部各自纵向滚动。
        _pages = (page_screen, page_canvas, page_keys, page_auto, page_pub)
        bar_w = max(max(p.sizeHint().width(), p.minimumSizeHint().width())
                    for p in _pages)
        bar_w += tab_screen.verticalScrollBar().sizeHint().width()
        bar_w += tab_screen.frameWidth() * 2 + 20
        panel_w = max(360, int(bar_w))
        right.setFixedWidth(panel_w)
        splitter.addWidget(right)
        # 左右并排：预览占主体宽度，右侧一栏放全部分组
        splitter.setChildrenCollapsible(False)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 0)
        splitter.setSizes([max(200, 1840 - panel_w), panel_w])

        outer.addWidget(splitter)
        self.setCentralWidget(central)
        self.statusBar().showMessage("就绪")

        self._update_script_buttons()

        # 双层挂机：绳子和安全区的恢复移到 _apply_zone("me", ...) 之后做
        # （因为 setupUi 里 zones["me"] 还是 None，没偏移就画错位置）

        # 启动即发布一次区域状态，脚本侧能明确区分"未框选"和"程序没在跑"
        self._publish_region_state("尚未框选区域")

    # ================================================================== #
    # 基础设施
    # ================================================================== #
    def _wheel_safe(self, *widgets) -> None:
        """数值输入框 / 下拉框：滚轮不改值，滚动交给最近的滚动面板。"""
        for widget in widgets:
            widget.installEventFilter(self._wheel_filter)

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

    def _setup_detect_thread(self) -> None:
        self.detect_thread = QThread(self)
        self.detect_worker = DetectWorker()
        self.detect_worker.moveToThread(self.detect_thread)
        self.detect_thread.started.connect(self.detect_worker.run)
        self.detect_worker.detected.connect(self._on_detected)
        self.detect_worker.failed.connect(self._on_detect_failed)
        self.detect_worker.loaded.connect(self._on_model_loaded)
        self.detect_worker.busy.connect(self._on_busy)
        self.detect_worker.warned.connect(self._log_script)
        self.detect_worker.set_device(
            str(self.capture_config.get("infer_device") or "cpu"))
        self.detect_thread.start()

    def _setup_monitor(self) -> None:
        ok = self.monitor.start()
        if ok:
            self.monitor.on_panic(lambda: self.bridge.panic.emit())
            self.monitor.on_start(lambda: self.bridge.start_script.emit())
            self._log_script(
                f"[监听] 全局热键已就绪：{self.monitor.start_key.upper()} 启动脚本、"
                f"{self.monitor.panic_key.upper()} 急停（只监听不拦截，"
                "两个键仍会传给前台游戏）")
        else:
            self._log_script(
                f"[监听] 键鼠全局监听启动失败: {self.monitor.error} → "
                "F11 启动 / F12 急停热键都不可用，只能用界面上的「运行」「停止」按钮")

    # ------------------------------------------------------------------ #
    # 区域
    # ------------------------------------------------------------------ #
    def _outer_origin_screen(self) -> tuple[int, int]:
        """外层区域左上角的屏幕坐标。

        窗口抓取时 region 是客户区局部坐标，要加上客户区原点才是屏幕坐标；
        屏幕抓取时 region 本身就是屏幕坐标。
        """
        if self.region is None:
            return (0, 0)
        if self.capture_source == "window" and self._window_client is not None:
            return (int(self._window_client[0] + self.region[0]),
                    int(self._window_client[1] + self.region[1]))
        return (int(self.region[0]), int(self.region[1]))

    def _outer_screen_rect(self) -> tuple[int, int, int, int] | None:
        """外层区域的屏幕矩形（脚本 / 抓屏 / 子区域发布统一用这个）。"""
        if self.region is None:
            return None
        ox, oy = self._outer_origin_screen()
        return (ox, oy, int(self.region[2]), int(self.region[3]))

    def _publish_region_state(self, reason: str) -> None:
        """把外层区域 + 两块命名子区域写给脚本（单一口径）。"""
        image_size = (self.region[2], self.region[3]) if self.region else None
        zones = {k: v for k, v in self.zones.items() if v}
        ratios = {k: self._zone_ratio.get(k) for k in zones if self._zone_ratio.get(k)}
        cap = self._capture_info()
        publish_region(
            self._outer_screen_rect(), reason, minimized=self.isMinimized(),
            image_size=image_size, zones=zones, zones_ratio=ratios,
            capture=cap,
        )
        mode = cap.get("mode")
        if mode and mode != getattr(self, "_last_capture_mode", None):
            self._last_capture_mode = mode
            if mode == "split":
                self._log_script(
                    "[区域] 子区域包围盒超过屏幕 60%：capture_rect 标记为 split"
                    "（兼容字段；分域检测不受影响）")
            else:
                self._log_script(
                    "[区域] 子区域包围盒（兼容字段 capture_rect）："
                    f"{cap.get('rect')}（屏幕 {cap.get('screen')}）")
        self._log_zone_infer_mode()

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
        # 小地图已改为纯 CV，不再有 me 推理开销，无需再打印三块耗时

    def _zone_group(self, source: str | None = None) -> str:
        """当前抓取源对应的区域持久化分组：采集卡/LKVM 共用 camera，其余同名。"""
        src = self.capture_source if source is None else source
        return "camera" if src in ("camera", "lkvm") else src

    def _zone_basis_wh(self) -> tuple[int, int]:
        """子区域坐标的尺寸基准：采集卡/LKVM 是全帧，屏幕/窗口是外层识别区。"""
        if (self.capture_source in ("camera", "lkvm")
                and self.frame is not None):
            fh, fw = self.frame.shape[:2]
            if fw > 0 and fh > 0:
                return int(fw), int(fh)
        if not self.region or self.region[2] <= 0 or self.region[3] <= 0:
            return (0, 0)
        return int(self.region[2]), int(self.region[3])

    def _compute_ratio(self, rect: tuple[int, int, int, int]):
        ow, oh = self._zone_basis_wh()
        if ow <= 0 or oh <= 0:
            return None
        x, y, w, h = rect
        return (x / ow, y / oh, w / ow, h / oh)

    # ---------------------- 命名子区域：持久化 ------------------------- #
    def _zones_config_path(self):
        return os.path.join(app_dir(), "zones.json")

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
            import json
            with open(self._zones_config_path(), "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
        except OSError:
            pass

    def _persist_regions(self) -> None:
        """识别区域/小地图一改动就立即落盘，避免异常退出丢掉上次选择。

        窗口抓取的 region / 子区域是客户区局部坐标，窗口大小不变时同样适用，
        因此也写进 capture_config.json，下次启动原样恢复。
        """
        if self.capture_source in ("camera", "lkvm", "window"):
            self._save_capture_config()
        else:
            self._save_zones()

    def _apply_default_zones(self) -> None:
        """按当前外层区域重算子区域（me 贴左上角）。

        只在用户画好或改选外层区域时调用：已保存/手画的子区域一律覆盖重算，
        手动微调保留到下次改选外层；启动时不调用（启动也不自动选外层区域）。
        算完立即写盘，供下次框选前参考。
        """
        if not self.region:
            return
        _, _, ow, oh = self.region
        ox, oy = self._outer_origin_screen()
        for name, rect in default_zone_rects(self.region).items():
            self._apply_zone(name, rect, save=False, publish=False)
            x, y, w, h = self.zones[name]
            dw, dh = DEFAULT_ZONE_SIZE[name]
            where = "外层区域左上角起" if name == "me" else "外层区域中心"
            label = "小地图" if name == "me" else name
            text = (f"[区域] {label} 子区域按外层区域自动计算：{where} {dw}×{dh} → "
                    f"画面内 x={x}, y={y}, {w}×{h}；屏幕 x={ox + x}, y={oy + y}")
            if zone_default_compressed(name, (x, y, w, h)):
                text += f"（外层区域 {ow}×{oh} 比默认 {dw}×{dh} 小，已按中心压缩）"
            self._log_script(text)
        # 血条/蓝条区域若已画过：外层区域变尺寸后按原比例重算，保持相对位置
        self._rescale_zones()
        self._refresh_zone_label()
        self._publish_region_state("识别区域已更新")
        self._save_zones()

    def _set_capture_mode_silent(self, mode: str) -> None:
        """只同步「抓取源」下拉框显示，不触发 _on_capture_mode_changed。"""
        index = self.capture_mode_combo.findData(mode)
        if index >= 0 and self.capture_mode_combo.currentIndex() != index:
            self.capture_mode_combo.blockSignals(True)
            self.capture_mode_combo.setCurrentIndex(index)
            self.capture_mode_combo.blockSignals(False)

    def _restore_last_session(self) -> None:
        """启动时按上次关闭的抓取源恢复区域（缺失/损坏时按默认采集卡启动）。"""
        # 离屏自检不自动抓屏，避免自检真的拉起抓取与推理
        if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            return
        self._capture_restore_failed = False
        cfg = self.capture_config
        source = str(cfg.get("source") or "").strip().lower()
        if source not in ("screen", "window", "camera", "lkvm"):
            # 旧配置没有 source：保持原有默认（先试采集卡，失败回退屏幕）
            source = "camera"
        self.capture_source = source
        self._set_capture_mode_silent(source)
        self._restoring_session = True
        try:
            if source == "camera":
                # 打不开会在内部回退屏幕并记日志
                self._start_camera_capture()
                if self.capture_source == "camera":
                    self._apply_camera_restore(cfg)
                else:
                    self._capture_restore_failed = True
                    self._log_script(
                        "[抓取源] 上次的采集卡不可用，已回退屏幕；"
                        "上次的采集卡识别区域不再适用"
                        "（设备选择仍保留，下次启动会重试）")
                    self._restore_region_from_disk()
            elif source == "lkvm":
                name = str(cfg.get("lkvm_name") or "").strip()
                if name and hasattr(self, "lkvm_name_edit"):
                    self.lkvm_name_edit.setText(name)
                self._start_lkvm_capture()
                if self.capture_source == "lkvm":
                    # 首帧之前不知道帧尺寸：先挂起，等 _tick_lkvm 拿到画面后再夹取
                    self._pending_camera_restore = cfg
                else:
                    self._capture_restore_failed = True
                    self._log_script(
                        "[抓取源] 上次的 LKVM 共享内存不可用，已回退屏幕；"
                        "上次的 LKVM 识别区域不再适用"
                        "（设备选择仍保留，下次启动会重试）")
                    self._restore_region_from_disk()
            elif source == "window":
                title = str(cfg.get("title") or "").strip()
                hwnd = int(cfg.get("hwnd") or 0)
                if title or hwnd:
                    if self._apply_window(silent=True):
                        self._log_restored_selection()
                        return
                    self._capture_restore_failed = True
                    self._log_script(
                        "[抓取源] 上次的窗口不可用，本次回退屏幕区域抓取"
                        "（窗口选择仍保留在 capture_config.json）")
                    self.capture_source = "screen"
                    self._set_capture_mode_silent("screen")
                self._restore_region_from_disk()
            else:
                self._restore_region_from_disk()
            self._log_restored_selection()
        finally:
            self._restoring_session = False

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
        """整块外层区域要跑的类别：monster 前缀 + jz 前缀 + realme 类别名。

        `monster*` / `jz*` 由推理线程按模型类名展开，因此模型里新增 monster3、
        jz11 都不用改代码。模型暂时没有 jz 类别时只会提示一次，不影响其他类别。
        """
        prefix = str(self.monster_prefix or "monster").strip().rstrip("*")
        jz = str(self.jz_prefix or "jz").strip().rstrip("*")
        # realme 用前缀写法：模型把主角色拆成 realme_l/r/m（朝向）后依然能命中，
        # 旧模型只有 realme 时行为不变。
        realme = str(self.realme_class or "realme").strip().rstrip("*")
        return (f"{prefix}*", f"{jz}*", f"{realme}*")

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
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
        except OSError as exc:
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
                        if (_k > 0.0
                                and (_cw > float(zw) * _k + 2.0
                                     or _ch > float(zh) * _k + 2.0)):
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
            # 换图：平台归属迟滞状态作废（旧图 pid 编号不可沿用）
            self._platform_id_cand = None
            self._platform_id_run = 0
            self._last_platform_id = None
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
                                    try:
                                        platform = _fs.snap_to_foothold(
                                            (world_meta or {}).get("footholds") or [],
                                            world_pos[0], world_pos[1])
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
            if (w, h) != (int(ref.box_w), int(ref.box_h)):
                # 画布框与参考图尺寸不符（自动框锁错/换分辨率）：locate() 会静默
                # 返回 None，这里补一条变化门控日志，便于一眼看出参考图定位被跳过。
                key = (w, h)
                if key != getattr(self, "_ref_size_warn_key", None):
                    self._ref_size_warn_key = key
                    self._log_script(
                        f"[全图·参考] 画布框 {w}×{h} 与参考图 "
                        f"{int(ref.box_w)}×{int(ref.box_h)} 尺寸不符，"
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
        """限频读取脚本写入的 patrol_path.json，把当前规划路径叠加到画布面板。"""
        panel = getattr(self, "_canvas_panel", None)
        if panel is None or not hasattr(panel, "set_patrol_path"):
            return
        now = time.monotonic()
        if now - float(getattr(self, "_patrol_path_poll_at", 0.0)) < 0.40:
            return
        self._patrol_path_poll_at = now
        try:
            path_file = os.path.join(app_dir(), "patrol_path.json")
            if not os.path.isfile(path_file):
                return
            with open(path_file, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                return
            # 超过 5 秒未更新视为已停止/过期，清空叠加线
            if time.time() - float(data.get("ts") or 0.0) > 5.0:
                panel.set_patrol_path([], None, "")
                return
            panel.set_patrol_path(
                data.get("path") or [],
                data.get("target_pid"),
                str(data.get("action") or ""))
        except Exception:
            pass

    def _on_fullmap_edge_toggle(self, _checked: bool = True) -> None:
        """全图巡路动作类型（跳抓/绳跳/长落）开关变化：保存配置并立即同步小地图设置。"""
        self._save_key_config()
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
        self._canvas_ref_key = key
        try:
            panel.set_reference(
                None if ref is None else ref.image_rgb(),
                None if ref is None else ref.box_size(),
                None if ref is None else ref.origin)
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
                self._canvas_topo_key = key
                try:
                    panel.set_topology(None)
                except Exception:
                    pass
            return
        meta = self._load_map_meta(None, 0.0, 0.0, None)
        key = (mid, id(graph), id(meta))
        if key == getattr(self, "_canvas_topo_key", None):
            return
        self._canvas_topo_key = key
        try:
            panel.set_topology(self._canvas_topology_payload(graph, meta))
        except Exception:
            pass

    @staticmethod
    def _canvas_topology_payload(graph, meta=None) -> dict:
        """PlatformGraph → 画布面板叠加用的平台线（canvas 面板坐标）。"""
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
            mag = float(getattr(mm, "magnification", 4.0) or 4.0)
            cx = float(getattr(mm, "center_x", 0.0) or 0.0)
            cy = float(getattr(mm, "center_y", 0.0) or 0.0)
        except (TypeError, ValueError):
            mag, cx, cy = 4.0, 0.0, 0.0
        k = 2.0 ** mag
        if k <= 0:
            k = 16.0

        def conv(x, y):
            return ((float(x) + cx) / k, (float(y) + cy) / k)

        nodes = []
        for nd in getattr(graph, "nodes", {}).values():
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
            nodes.append({"id": int(nd.id), "x_min": x1, "x_max": x2,
                          "y": y1, "lines": lines})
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
        return {"map_id": str(getattr(graph, "map_id", "")),
                "nodes": nodes, "ladders": ladders}

    def _reset_canvas_panel(self) -> None:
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
        pids = sorted(int(p) for p in graph.nodes) if graph is not None else []
        for pid in pids:
            node = graph.nodes[pid]
            item = QStandardItem("P%d   x%d~%d   y%d" % (
                pid, int(node.x_min), int(node.x_max), int(node.y)))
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
        try:
            res = graph.check_closed_loop(picked_p, picked_l)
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
        sig = (mid, tuple(picked_p), tuple(picked_l), bool(res.get("ok")))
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
        pids = sorted(int(p) for p in graph.nodes) if graph is not None else []
        for pid in pids:
            node = graph.nodes[pid]
            item = QStandardItem("P%d   x%d~%d   y%d" % (
                pid, int(node.x_min), int(node.x_max), int(node.y)))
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

    # ---------------------- 按键 / 攻击范围配置 ------------------------ #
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

    # 「按键」标签页配置字段：导入 / 导出只处理这些项，
    # 不碰角色识别辅助、画布（地图 / 平台中心 / 绳子 / 休息区）、屏幕与识别、
    # 自动化等其它标签页的配置。
    KEY_ATTACK_CFG_FIELDS = (
        "attack_key",
        "realme_facing_l", "realme_facing_m", "realme_facing_r",
        "group_attack_enabled", "group_attack_key", "group_attack_range",
        "group_enemy_enabled",
        "jump_key", "teleport_key",
        "potion_enabled",
        "heal_key", "mana_key", "hp_potion_pct", "mp_potion_pct",
        "input_backend", "serial_port", "grind_mode",
        "tolerance_px", "patrol_range_w_px", "patrol_range_h_px",
        "patrol_teleport_enabled", "patrol_teleport_dist_px",
        "patrol_teleport_order",
        "attack_range", "timed_keys",
    )
    # 字典字段导入时按子键合并，缺的子键保留当前值（不整份重置）
    KEY_ATTACK_DICT_FIELDS = ("attack_range",)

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
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
        except OSError as exc:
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

    def _open_hat_dialog(self, mode: str):
        sub = self._grab_hat_sub()
        if sub is None:
            return None
        rgb = cv2.cvtColor(sub, cv2.COLOR_BGR2RGB)
        dlg = _HatCaptureDialog(frame_to_qimage(rgb), sub, mode, self)
        if dlg.exec() != QDialog.Accepted:
            return None
        return dlg.result()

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

    def _save_key_config_now(self, *_args) -> None:
        """界面任何按键 / 范围改动即时落盘，脚本启动时读取同一份文件。"""
        data = self._collect_key_config()
        try:
            save_key_config(data)
        except OSError as exc:
            self._log_script(f"[按键] 保存 key_config.json 失败：{exc}")
            return
        self.key_config = data
        if hasattr(self, "reconnect_password_edit"):
            self.reconnect_password_edit.clear()
            self.reconnect_password_edit.setPlaceholderText(
                "已保存 DPAPI 密文；留空保持不变"
                if data.get("reconnect_password_dpapi") else
                "输入后仅保存当前 Windows 用户的 DPAPI 密文")
        # 每次保存都确认绳子/安全区是否落盘（持久化验证）
        has_rope = bool(data.get("rope_line"))
        has_safe = bool(data.get("safe_zones"))
        if has_rope or has_safe:
            self._log_script(f"[按键] 已保存（持久化验证：rope={'✓' if has_rope else '✗'} safe_zones={'✓' if has_safe else '✗'}）")
        self.realme_class = data["realme_class"]
        self.monster_prefix = data["monster_prefix"]
        self.jz_prefix = data["jz_prefix"]
        self._attack_range = dict(data["attack_range"])
        self.platform_center = dict(data.get("platform_center") or {})
        self.rest_point = dict(data.get("rest_point") or {})
        self._refresh_platform_marker()
        self._refresh_rest_marker()
        self._publish_minimap()
        rng = data["attack_range"]
        slots = "，".join(
            f"#{i + 1}:{'开' if s['enabled'] else '关'} {s['key']} {s['hold']:g}s"
            for i, s in enumerate(data["timed_keys"]))
        mode_txt = ("群攻开启" if data.get("group_attack_enabled")
                    else "群攻关闭（单体）")
        self._log_script(
            f"[按键] 已保存：攻击键={data['attack_key'].upper()}，"
            f"{mode_txt}，群体攻击键={data['group_attack_key'].upper()}，"
            f"群攻横向={data.get('group_attack_range', 0)}px，"
            f"跳跃={data['jump_key'].upper()}，瞬移={data['teleport_key'].upper()}，"
            f"后端={data['input_backend']}，"
            f"模式={data['grind_mode']}，容错={data['tolerance_px']}px，"
            f"寻怪={data['patrol_range_w_px']}×{data['patrol_range_h_px']}px，"
            f"瞬移接近={'开' if data['patrol_teleport_enabled'] else '关'}"
            f"（{data['patrol_teleport_dist_px']}px/{data['patrol_teleport_order']}），"
            f"realme 类={data['realme_class']}，"
            f"monster 前缀={data['monster_prefix']}*，jz 前缀={data['jz_prefix']}*，"
            f"攻击范围 上{rng['up']}/下{rng['down']}/"
            f"前方{rng['forward']}px；定时槽位 {slots}")
        # 范围立即重画（不必等下一帧识别）
        self._refresh_attack_overlay()
        self._refresh_patrol_overlay()

    # ---------------------- 自动吃药：血条/蓝条 OCR --------------------- #
    def _vital_zone_crop(self, frame, name):
        """从当前帧裁出命名区域（BGR 副本）；区域未设置或越界返回 None。"""
        rect = self.zones.get(name)
        if not rect or frame is None:
            return None
        fh, fw = frame.shape[:2]
        x, y, w, h = (int(v) for v in rect)
        x1 = max(0, min(x, fw - 1))
        y1 = max(0, min(y, fh - 1))
        x2 = max(x1 + 1, min(x + w, fw))
        y2 = max(y1 + 1, min(y + h, fh))
        if x2 - x1 < 4 or y2 - y1 < 4:
            return None
        # 帧是 RGB，EasyOCR 按 BGR 处理：cv2 翻转并产出新数组，不拖住整帧内存
        return cv2.cvtColor(frame[y1:y2, x1:x2], cv2.COLOR_RGB2BGR)

    def _potion_enabled(self) -> bool:
        """自动吃药总开关：界面勾选框优先，缺控件时读配置文件值。"""
        chk = getattr(self, "potion_enabled_check", None)
        if chk is not None:
            return bool(chk.isChecked())
        return bool(self.key_config.get("potion_enabled", False))

    def _on_potion_enabled_toggled(self, checked: bool = False) -> None:
        self._save_key_config_now()
        self._sync_potion_enabled_state(log=True)

    def _sync_potion_enabled_state(self, log: bool = False) -> None:
        """总开关切换/导入后：清空旧 OCR 值并重写状态文件，立即刷新界面。"""
        enabled = self._potion_enabled()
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
        worker.submit({
            "seq": self._vital_seq,
            "mode": mode,
            "color_order": "RGB",
            "hp_crop": self._vital_zone_crop(frame, "hp_bar"),
            "mp_crop": self._vital_zone_crop(frame, "mp_bar"),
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

    def _on_vital_ocr_updated(self, result) -> None:
        if not isinstance(result, dict):
            return
        if not self._potion_enabled():
            return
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
                if (old.get("ok") and old.get("cur") == new.get("cur")
                        and old.get("max") == new.get("max")):
                    continue
                if now - float(stamps.get(key, 0.0)) < 2.0:
                    continue
                stamps[key] = now
                self._log_script(
                    f"[吃药] {title} OCR：{new.get('cur')}/{new.get('max')} → "
                    f"{float(new.get('pct') or 0.0):.0f}%（原文「{new.get('text')}」）")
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
            label.setText("未启用（勾选「启用自动吃药」后开始实时 OCR）")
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
            parts.append(
                f"{title}：{val.get('cur')}/{val.get('max')}"
                f"（{float(val.get('pct') or 0.0):.0f}%）")
        label.setText("｜".join(parts))

    def _on_vital_zone_changed(self, name: str) -> None:
        """血条/蓝条区域被拖框设置或清除：清空旧 OCR 值并立即发布状态。"""
        if name not in ("hp_bar", "mp_bar"):
            return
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
        self._vital_result = {"hp": None, "mp": None, "ts": 0.0}
        self._publish_vital_state()
        self._refresh_vital_label()

    def _apply_zone(self, name: str, rect, save: bool = True,
                    publish: bool = True, reason: str = "子区域已更新") -> None:
        if self.region is None or rect is None:
            return
        ow, oh = self._zone_basis_wh()
        if ow <= 0 or oh <= 0:
            return
        x = max(0, min(int(rect[0]), max(0, ow - 2)))
        y = max(0, min(int(rect[1]), max(0, oh - 2)))
        w = max(2, min(int(rect[2]), ow - x))
        h = max(2, min(int(rect[3]), oh - y))
        new_rect = (x, y, w, h)
        changed = self.zones.get(name) != new_rect
        self.zones[name] = new_rect
        self._zones_owner = self._zone_group()
        self._zone_ratio[name] = self._compute_ratio(new_rect)
        self.display.set_zone(name, new_rect)
        if changed and name in ("hp_bar", "mp_bar"):
            self._on_vital_zone_changed(name)

        self._refresh_zone_label()
        if publish:
            self._publish_region_state(reason)
        if save:
            self._persist_regions()

    def _on_zone_changed(self, name: str, rect) -> None:
        """预览上拖框设置命名子区域（仅当拖框目标为 zone 通道时生效）。"""
        if self.display.draw_target() != "zone":
            return
        if rect is None or rect.isEmpty():
            self._clear_zone(name)
            return
        if self.region is None:
            return
        ox, oy = self._outer_origin_screen()
        self._apply_zone(name, (rect.x(), rect.y(), rect.width(), rect.height()))
        if name == "me":
            self._refresh_platform_marker()
            self._sync_combat_fence_overlay(self._active_minimap_image_rect())
            self._publish_minimap()
        x, y, w, h = self.zones[name]
        label = ZONE_LABELS.get(name, name)
        self.statusBar().showMessage(
            f"{label}区域：画面内 x={x}, y={y}, {w}×{h}；屏幕 x={ox + x}, y={oy + y}")

    def _apply_draw_target_to_display(self, target: str) -> None:
        """把 combo 值映射到 display：hp_bar/mp_bar 复用 zone 通道换个 zone_target。"""
        if not hasattr(self, "display"):
            return
        if target in ("hp_bar", "mp_bar"):
            self.display.set_draw_target("zone")
            self.display.set_zone_target(target)
        elif target == "zone":
            self.display.set_zone_target("me")
            self.display.set_draw_target("zone")
        else:
            self.display.set_draw_target(target)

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

    def _on_sub_region_changed(self, rect) -> None:
        """预览上拖框：仅当拖框目标=识别区域且是采集卡/LKVM 时改识别区域。"""
        if self.capture_source not in ("camera", "lkvm") or rect is None:
            return
        if self.display.draw_target() != "recognition":
            return
        self._apply_camera_region(int(rect.x()), int(rect.y()),
                                  int(rect.width()), int(rect.height()),
                                  sync_spins=True)
        self._refresh_zone_label()
        self._persist_regions()
        # 框选后按规则锁定预览：只显示识别区、自适应大小且不能再滚动
        self._apply_preview_region_lock()

    def _preview_lock_view_rect(self):
        """当前应锁定显示的识别区（图像像素）；None 表示不锁定。"""
        if self.frame is None or not self.region:
            return None
        fw, fh = int(self.frame.shape[1]), int(self.frame.shape[0])
        if fw <= 0 or fh <= 0:
            return None
        if self.capture_source in ("camera", "lkvm"):
            rx, ry, rw, rh = (int(v) for v in self.region)
            rx = max(0, min(rx, max(0, fw - 1)))
            ry = max(0, min(ry, max(0, fh - 1)))
            rw = max(1, min(rw, fw - rx))
            rh = max(1, min(rh, fh - ry))
            if (rx, ry, rw, rh) == (0, 0, fw, fh):
                return None       # 整帧：未缩小识别区，保持原缩放/滚动行为
            return (rx, ry, rw, rh)
        # 屏幕 / 窗口：抓到的帧本身已裁成识别区，整帧即识别区
        return (0, 0, fw, fh)

    def _apply_preview_region_lock(self) -> None:
        """规则：选取了识别区后，屏幕识别区以识别区大小自适应显示，不能再滚动。"""
        view = self._preview_lock_view_rect()
        key = (view is not None, tuple(view) if view is not None else None)
        if key == getattr(self, "_preview_lock_key", None):
            return
        self._preview_lock_key = key
        zoom_btns = (getattr(self, "btn_zoom_out", None),
                     getattr(self, "btn_zoom_in", None),
                     getattr(self, "btn_zoom_100", None),
                     getattr(self, "btn_zoom_fit", None))
        if view is None:
            self.display.set_view_rect(None)
            self.preview_scroll.setWidgetResizable(False)
            self.preview_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
            self.preview_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
            for btn in zoom_btns:
                if btn is not None:
                    btn.setEnabled(True)
            self.zoom_label.setText(
                f"{int(round(float(self.display.zoom()) * 100))}%")
            return
        self.display.set_view_rect(view)
        self.preview_scroll.setWidgetResizable(True)
        self.preview_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.preview_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.preview_scroll.horizontalScrollBar().setValue(0)
        self.preview_scroll.verticalScrollBar().setValue(0)
        for btn in zoom_btns:
            if btn is not None:
                btn.setEnabled(False)
        self.zoom_label.setText("适应识别区")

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

    def _fit_preview_all(self) -> None:
        """缩回整帧：刚好放进预览，并回到左上角。"""
        iw, ih = self.display._image_size()
        view = self.preview_scroll.viewport().size()
        if iw <= 0 or ih <= 0 or view.width() <= 0 or view.height() <= 0:
            return
        z = max(0.1, min(8.0, min(view.width() / iw, view.height() / ih)))
        self.display.set_zoom(z)
        self._on_preview_zoom_changed(z)
        self.preview_scroll.horizontalScrollBar().setValue(0)
        self.preview_scroll.verticalScrollBar().setValue(0)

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

    def _rescale_zones(self) -> None:
        """外层区域变化后，按已存比例重算子区域，保持相对位置不错位。"""
        if not self.region:
            for name in list(self.zones.keys()):
                self.zones[name] = None
                self._zone_ratio[name] = None
                self.display.clear_zone(name)
            self._refresh_zone_label()
            self._refresh_vital_label()
            return
        ow, oh = self._zone_basis_wh()
        if ow <= 0 or oh <= 0:
            return
        for name in list(self.zones.keys()):
            ratio = self._zone_ratio.get(name)
            if self.zones.get(name) is None or ratio is None:
                continue
            rx, ry, rw, rh = ratio
            nx = max(0, min(int(round(rx * ow)), max(0, ow - 2)))
            ny = max(0, min(int(round(ry * oh)), max(0, oh - 2)))
            nw = max(2, min(int(round(rw * ow)), ow - nx))
            nh = max(2, min(int(round(rh * oh)), oh - ny))
            self._apply_zone(name, (nx, ny, nw, nh), save=False, publish=False)
        self._refresh_zone_label()

    def _apply_fullscreen_region(self) -> None:
        """「全图」按钮：把识别区域扩到整块画面（屏幕/窗口/采集卡/LKVM 通用）。

        屏幕模式 = 虚拟桌面并集；窗口模式 = 整块客户区；
        采集卡/LKVM = 整块画面（等同「全帧」）。
        """
        if self._regions_locked():
            QMessageBox.information(
                self, "识别区已锁定",
                "挂机或键盘转发进行中，识别区与小地图不能修改。\n"
                "请先停止挂机 / 关闭键盘转发。")
            return
        source = self.capture_source
        if source in ("camera", "lkvm"):
            self._reset_camera_region()
            src_label = "采集卡" if source == "camera" else "LKVM"
            self._log_script(f"[区域] 「全图」→ {src_label}整帧识别区域")
            return
        if source == "window":
            if self.window_capturer is None:
                self._log_script("[区域] 「全图」需要窗口抓取已就绪（先在下拉框选窗口并点「应用窗口抓取」）")
                self.statusBar().showMessage("请先应用窗口抓取")
                return
            try:
                bounds = tuple(int(v) for v in self.window_capturer.rect())
            except WindowError as exc:
                self._log_script(f"[区域] 窗口客户区不可用，无法扩全图：{exc}")
                QMessageBox.information(
                    self, "窗口不可用",
                    f"当前窗口不可用（可能已最小化）：{exc}\n请先还原窗口再试。")
                return
            self._apply_window_subregion(bounds, bounds)
            self._log_script("[区域] 「全图」→ 整块窗口客户区")
            return
        # screen 模式
        if self.window_capturer is not None:
            self.window_capturer.close()
            self.window_capturer = None
        if self.camera_capturer is not None:
            self.camera_capturer.close()
            self.camera_capturer = None
            self._camera_fail_at = 0.0
        self.capture_source = "screen"
        if hasattr(self, "cam_region_row"):
            self.cam_region_row.setVisible(False)
        self.display.set_recognition_region(None)
        self.window_width_spin.setEnabled(True)
        self.window_height_spin.setEnabled(True)
        index = self.capture_mode_combo.findData("screen")
        if index >= 0 and self.capture_mode_combo.currentIndex() != index:
            self.capture_mode_combo.blockSignals(True)
            self.capture_mode_combo.setCurrentIndex(index)
            self.capture_mode_combo.blockSignals(False)
        sx, sy, sw, sh = virtual_screen_rect()
        self._save_capture_config()
        self._refresh_capture_label()
        self.region = (sx, sy, sw, sh)
        publish_empty("识别区域已更新")
        self.region_label.setText(
            f"区域：x={sx}, y={sy}, 宽={sw}, 高={sh}（物理像素，整块虚拟桌面）")
        self._log_script(
            f"[区域] 「全图」→ 整块虚拟桌面：x={sx}, y={sy}, {sw}×{sh}")
        self._apply_default_zones()
        self.display.set_sub_region_enabled(True)
        self.frozen = False
        self.freeze_check.setChecked(False)
        if self.capturer is None:
            try:
                self.capturer = ScreenCapturer()
            except Exception as exc:
                QMessageBox.critical(self, "屏幕抓取不可用", f"mss 初始化失败: {exc}")
                return
        self._update_timer()
        self._on_tick()

    def _choose_region(self) -> None:
        if self._regions_locked():
            QMessageBox.information(
                self, "识别区已锁定",
                "挂机或键盘转发进行中，识别区与小地图不能修改。\n"
                "请先停止挂机 / 关闭键盘转发。")
            return
        # 窗口抓取：选区只允许落在窗口客户区内，结果记客户区局部坐标
        bounds = None
        if self.capture_source == "window" and self.window_capturer is not None:
            try:
                bounds = tuple(int(v) for v in self.window_capturer.rect())
            except WindowError as exc:
                self._log_script(f"[区域] 窗口客户区不可用，无法在窗口内选择：{exc}")
                QMessageBox.information(
                    self, "无法在窗口内选择",
                    f"当前窗口不可用（可能已最小化）：{exc}\n请先还原窗口再选区域。")
                return
        was_live = self.capture_timer.isActive()
        self.capture_timer.stop()
        self.hide()
        QApplication.processEvents()
        time.sleep(0.25)  # 等窗口真正消失，避免把自己的界面截进去
        try:
            region = select_region(None, bounds=bounds)
        finally:
            self.show()
            self.raise_()
            self.activateWindow()
        if region is None:
            if was_live:
                self._update_timer()
            return
        if bounds is not None:
            self._apply_window_subregion(region, bounds)
            return
        x, y, w, h = region
        # 手动框选屏幕 = 切回屏幕抓取（窗口抓取就此关闭，配置落盘给脚本用）
        if self.window_capturer is not None:
            self.window_capturer.close()
            self.window_capturer = None
        if self.camera_capturer is not None:
            self.camera_capturer.close()
            self.camera_capturer = None
            self._camera_fail_at = 0.0
        self.capture_source = "screen"
        if hasattr(self, "cam_region_row"):
            self.cam_region_row.setVisible(False)
        self.display.set_recognition_region(None)
        self.window_width_spin.setEnabled(True)
        self.window_height_spin.setEnabled(True)
        index = self.capture_mode_combo.findData("screen")
        if index >= 0 and self.capture_mode_combo.currentIndex() != index:
            self.capture_mode_combo.blockSignals(True)
            self.capture_mode_combo.setCurrentIndex(index)
            self.capture_mode_combo.blockSignals(False)
        self._save_capture_config()
        self._refresh_capture_label()
        self.region = (x, y, w, h)
        publish_empty("识别区域已更新")
        self.region_label.setText(f"区域：x={x}, y={y}, 宽={w}, 高={h}（物理像素）")
        self._log_script(f"[区域] 外层区域已选定：x={x}, y={y}, {w}×{h}（物理像素，"
                         "越界已自动内移/缩小）")

        # 外层画好/改选：三块子区域按新外层区域自动重算并覆盖（写盘）
        self._apply_default_zones()
        self.display.set_sub_region_enabled(True)

        self.frozen = False
        self.freeze_check.setChecked(False)
        if self.capturer is None:
            try:
                self.capturer = ScreenCapturer()
            except Exception as exc:
                QMessageBox.critical(self, "屏幕抓取不可用", f"mss 初始化失败: {exc}")
                return
        self._update_timer()
        self._on_tick()

    def _apply_window_subregion(self, region, bounds) -> None:
        """窗口客户区内选区 → 外层区域（局部坐标）；子区域按原规则重算。"""
        bx, by, bw, bh = (int(v) for v in bounds)
        x, y, w, h = (int(v) for v in region)
        x = max(0, min(x, max(0, bw - 1)))
        y = max(0, min(y, max(0, bh - 1)))
        w = max(1, min(w, bw - x))
        h = max(1, min(h, bh - y))
        self._window_client = (bx, by, bw, bh)
        self._window_region_full = (x == 0 and y == 0 and w == bw and h == bh)
        self.region = (x, y, w, h)
        publish_empty("识别区域已更新")
        self.region_label.setText(
            f"区域：x={x}, y={y}（窗口客户区局部坐标），宽={w}, 高={h}；"
            f"客户区 {bw}×{bh} @({bx},{by})")
        self._log_script(
            f"[区域] 窗口客户区内选区：x={x}, y={y}, {w}×{h}（客户区局部坐标）；"
            f"客户区 {bw}×{bh} @({bx},{by})；后续检测只用这块区域内的像素")

        # 外层画好/改选：子区域按新外层区域自动重算（窗口模式写入 capture_config.json）
        self._apply_default_zones()
        self._persist_regions()
        self.display.set_sub_region_enabled(True)

        self.frozen = False
        self.freeze_check.setChecked(False)
        self._update_timer()
        self._tick_window()

    # ---------------------- 抓取源：屏幕区域 / 窗口 -------------------- #
    def _capture_source_text(self) -> str:
        if self.capture_source == "window":
            cfg = self.capture_config
            if int(cfg.get("hwnd") or 0):
                where = f"句柄 0x{int(cfg['hwnd']):X}"
            else:
                where = f"标题「{cfg.get('title') or ''}」"
            return (f"抓取源：窗口（{where}）。窗口被遮挡也能拿到画面；"
                    "选中窗口只定位接入、不改窗口尺寸（需要缩窗请手动点「调整窗口大小」）；"
                    "「选择屏幕区域」会在客户区内部选，越界自动夹到客户区。"
                    "最小化窗口不支持。")
        if self.capture_source == "camera":
            return ("抓取源：USB 采集卡（UVC，HDMI 输入）。画面来自采集卡，"
                    "不涉及桌面坐标；HDMI 无信号时会显示均匀纯黑。"
                    "「选择屏幕区域」等桌面框选功能对采集卡不适用。")
        if self.capture_source == "lkvm":
            return ("抓取源：LKVM v1 共享内存。按 64 字节头校验序号/尺寸/像素格式后"
                    "读取活动槽；帧尺寸与协议不符会明确报错。")
        return ("抓取源：屏幕区域（全屏裁区域）。窗口被遮挡时会抓到遮挡物；"
                "需要遮挡下取画面请切到「窗口」。")

    def _refresh_capture_label(self) -> None:
        if not hasattr(self, "capture_label"):
            return
        text = self._capture_source_text()
        if self.capture_source == "window" and self.window_capturer is not None:
            info = self.window_capturer.info()
            if info.get("error"):
                text += f"\n当前窗口不可用：{info['error']}"
            else:
                client = info.get("client") or [0, 0, 0, 0]
                text += (f"\n当前窗口：{info.get('title', '')}"
                         f"  hwnd=0x{int(info.get('hwnd') or 0):X}"
                         f"  客户区 {client[2]}×{client[3]} @({client[0]},{client[1]})"
                         f"  后端={info.get('backend') or '—'}")
        if self.capture_source == "camera" and self.camera_capturer is not None:
            info = self.camera_capturer.info()
            text += (f"\n采集卡：{info.get('width')}×{info.get('height')} "
                     f"{info.get('fourcc') or '?'}@{info.get('fps', 0):.0f}fps"
                     f"（索引 {info.get('index')}）")
        if self.capture_source == "lkvm" and getattr(self, "_lkvm_direct_name", ""):
            with self._lkvm_pub_lock:
                pst = dict(self._lkvm_pub_stats)
            text += (f"\nLKVM：{self._lkvm_direct_name}（本机发布直通） "
                     f"{pst.get('width', 0)}×{pst.get('height', 0)} BGR "
                     f"seq={pst.get('seq', 0)}")
        elif self.capture_source == "lkvm" and self._lkvm_reader is not None:
            info = getattr(self._lkvm_reader, "info", {}) or {}
            text += (f"\nLKVM：{self._lkvm_reader.name} "
                     f"{info.get('width')}×{info.get('height')} "
                     f"{info.get('fmt', '?')} seq={info.get('seq', 0)}")
        self.capture_label.setText(text)
        if hasattr(self, "btn_resize_window"):
            self.btn_resize_window.setEnabled(
                self.capture_source == "window" and self.window_capturer is not None)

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

    # ---------------------------- 巡图叠加层 --------------------------- #
    def _overlay_state_path(self) -> str:
        return os.path.join(app_dir(), "overlay_state.json")

    def _center_overlay_pos(self, image: QImage):
        if self.frame is not None:
            ih, iw = self.frame.shape[:2]
            return (max(0, (iw - image.width()) // 2),
                    max(0, (ih - image.height()) // 2))
        return (0, 0)

    def _choose_overlay(self) -> None:
        start = os.path.dirname(self.overlay_path) if self.overlay_path else app_dir()
        path, _ = QFileDialog.getOpenFileName(
            self, "选择巡图图层", start,
            "图片 (*.png *.webp *.jpg *.jpeg *.bmp);;所有文件 (*)")
        if not path:
            return
        image = QImage(path)
        if image.isNull():
            self._log_script(f"[巡图图层] 图片无法加载：{path}")
            QMessageBox.warning(self, "巡图图层",
                                "图片无法加载，请换一张 png / jpg / bmp。")
            return
        self.overlay_path = os.path.abspath(path)
        self.overlay_image = image
        pos = (self.display.overlay_position() if self.display.has_overlay()
               else self._center_overlay_pos(image))
        self.display.set_overlay(image, pos)
        self._save_overlay_state()
        self._refresh_overlay_label()
        self._log_script(
            f"[巡图图层] 已加载 {os.path.basename(path)}"
            f"（{image.width()}×{image.height()}，透明={image.hasAlphaChannel()}）："
            "可在预览里按住左键拖动位置")

    def _clear_overlay(self) -> None:
        self.overlay_path = ""
        self.overlay_image = None
        self.display.clear_overlay()
        try:
            os.remove(self._overlay_state_path())
        except OSError:
            pass
        self._refresh_overlay_label()
        self._log_script("[巡图图层] 已清除（位置记录一并删除）")

    def _on_overlay_moved(self, _pos) -> None:
        self._save_overlay_state()
        self._refresh_overlay_label()

    def _refresh_overlay_label(self) -> None:
        if not hasattr(self, "overlay_label"):
            return
        if self.overlay_image is None or not self.display.has_overlay():
            self.overlay_label.setText("巡图图层：未加载")
            if hasattr(self, "btn_overlay_clear"):
                self.btn_overlay_clear.setEnabled(False)
            return
        p = self.display.overlay_position()
        self.overlay_label.setText(
            f"巡图图层：{os.path.basename(self.overlay_path)}  "
            f"{self.overlay_image.width()}×{self.overlay_image.height()}  "
            f"位置 ({p.x()}, {p.y()})（图像像素；在预览里按住左键拖动）")
        if hasattr(self, "btn_overlay_clear"):
            self.btn_overlay_clear.setEnabled(True)

    def _save_overlay_state(self) -> None:
        if self.overlay_image is None or not self.overlay_path:
            return
        p = self.display.overlay_position()
        data = {"path": self.overlay_path, "x": p.x(), "y": p.y()}
        try:
            path = self._overlay_state_path()
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except OSError as exc:
            self._log_script(f"[巡图图层] 保存位置失败：{exc}")

    def _restore_overlay(self) -> None:
        """启动时恢复上次的图层与位置；任何异常只记日志，不影响主流程。"""
        try:
            with open(self._overlay_state_path(), "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            self._refresh_overlay_label()
            return
        path = str(data.get("path") or "")
        if not path or not os.path.isfile(path):
            self._log_script(
                f"[巡图图层] 上次的图层文件不存在，已跳过：{path or '（空）'}")
            self._refresh_overlay_label()
            return
        image = QImage(path)
        if image.isNull():
            self._log_script(f"[巡图图层] 上次的图层无法加载，已跳过：{path}")
            self._refresh_overlay_label()
            return
        try:
            x, y = int(data.get("x", 0)), int(data.get("y", 0))
        except (TypeError, ValueError):
            x, y = 0, 0
        self.overlay_path = path
        self.overlay_image = image
        self.display.set_overlay(image, (x, y))
        self._refresh_overlay_label()
        self._log_script(
            f"[巡图图层] 已恢复 {os.path.basename(path)}，位置 ({x}, {y})；"
            "可在预览里拖动调整")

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
            return str(self.infer_device.currentData() or "cpu")
        except AttributeError:
            return str(self.capture_config.get("infer_device") or "cpu")

    def _infer_device_label(self) -> str:
        try:
            return self.infer_device.currentText()
        except AttributeError:
            return str(self.capture_config.get("infer_device") or "cpu")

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

    def _save_capture_config(self) -> None:
        if getattr(self, "_restoring_session", False):
            return
        source = (self.capture_source
                  if self.capture_source in ("screen", "window", "camera", "lkvm")
                  else "screen")
        # 跨模式保留：已持久化的 camera_rect/camera_zones/window_rect/window_zones
        # 在非对应模式下不覆盖，避免用户在 LKVM 画好区域、切 screen 再切回 LKVM
        # 时上次的选区丢失。只有当前模式下才更新该模式的区域字段。
        prev = self.capture_config or {}
        keep_camera_rect = prev.get("camera_rect")
        keep_camera_zones = prev.get("camera_zones") or {}
        keep_window_rect = prev.get("window_rect")
        keep_window_zones = prev.get("window_zones") or {}
        owner = getattr(self, "_zones_owner", None)
        cur_zones = {name: [int(v) for v in rect]
                     for name, rect in self.zones.items() if rect}
        cam_group = source in ("camera", "lkvm")
        # 只有当前 self.zones 确实属于该模式时才写回；刚切到新抓取源、还没恢复
        # 该模式区域之前，保留磁盘上已持久化的 camera_zones/window_zones，
        # 避免用空区域或上一模式的坐标把血条/蓝条/小地图区域覆盖掉。
        cam_zones_out = (cur_zones if (cam_group and owner == "camera")
                         else keep_camera_zones)
        win_zones_out = (cur_zones if (source == "window" and owner == "window")
                         else keep_window_zones)
        data = {"mode": (source if source in ("screen", "window") else "screen"),
                "title": self.window_title_edit.text().strip(),
                "hwnd": self._window_hwnd_value(),
                "infer_device": self._infer_device_value(),
                "source": source,
                "camera_rect": (
                    [int(v) for v in self.region]
                    if cam_group and self.region
                    else keep_camera_rect),
                "camera_zones": cam_zones_out,
                "window_rect": (
                    [int(v) for v in self.region]
                    if source == "window" and self.region
                    else keep_window_rect),
                "window_zones": win_zones_out,
                "lkvm_name": (self.lkvm_name_edit.text().strip()
                              if hasattr(self, "lkvm_name_edit") else ""),
                "lkvm_publish_name": (self.lkvm_pub_name_edit.text().strip()
                                      if hasattr(self, "lkvm_pub_name_edit") else ""),
                # 上次选择的模型 / 脚本，下次启动自动恢复
                "model_path": str(self.model_path or ""),
                "script_path": str(self.script_path or "")}
        try:
            self.capture_config = save_capture_config(data)
            if hasattr(self, "core"):
                self.core.set_background_target(
                    int(self.capture_config.get("hwnd") or 0),
                    str(self.capture_config.get("title") or ""))
        except OSError as exc:
            self._log_script(f"[抓取源] 保存 capture_config.json 失败：{exc}")

    def _on_capture_mode_changed(self, _index: int) -> None:
        self._capture_restore_failed = False
        mode = self.capture_mode_combo.currentData() or "screen"
        if mode == "camera":
            self._start_camera_capture()
        elif mode == "lkvm":
            self._start_lkvm_capture()
        elif mode == "screen":
            self._set_capture_source("screen")
        else:
            if hasattr(self, "cam_region_row"):
                self.cam_region_row.setVisible(False)
            self.display.set_recognition_region(None)
            self.statusBar().showMessage(
                "已选择窗口抓取：填好标题/句柄或点「选择窗口…」，再点「应用窗口抓取」")

    def _set_capture_source(self, mode: str) -> None:
        """切到屏幕抓取（关闭窗口/采集卡/LKVM 抓取）；窗口模式由「应用窗口抓取」进入。"""
        self._stop_lkvm_reader()
        was_window = self.capture_source == "window"
        self.capture_source = "window" if mode == "window" else "screen"
        self._apply_draw_target("zone", log=True)
        if self.capture_source != "window":
            # 窗口局部坐标 → 屏幕坐标，切回屏幕抓取后仍指向同一块画面
            outer = self._outer_screen_rect() if was_window else None
            if self.window_capturer is not None:
                self.window_capturer.close()
                self.window_capturer = None
            if self.camera_capturer is not None:
                self.camera_capturer.close()
                self.camera_capturer = None
                self._camera_fail_at = 0.0
            if hasattr(self, "cam_region_row"):
                self.cam_region_row.setVisible(False)
            self.display.set_recognition_region(None)
            self.window_width_spin.setEnabled(True)
            self.window_height_spin.setEnabled(True)
            self._window_client = None
            self._window_region_full = False
            if was_window and outer is not None:
                self.region = outer
                self.region_label.setText(
                    f"区域：x={outer[0]}, y={outer[1]}, 宽={outer[2]}, 高={outer[3]}"
                    "（屏幕物理像素）")
                self._publish_region_state("已切回屏幕抓取")
        self._save_capture_config()
        self._refresh_capture_label()

    def _start_camera_capture(self) -> None:
        """切到 USB 采集卡：打开设备，把画面接入左侧预览（HDMI 输入）。"""
        if self._lkvm_pub_thread is not None and self._lkvm_pub_thread.is_alive():
            # 发布线程正独占采集卡：改用本机发布的 LKVM 流读取，不再二次打开设备
            name = getattr(self, "_lkvm_pub_name", "") or ""
            if name and hasattr(self, "lkvm_name_edit"):
                self.lkvm_name_edit.setText(name)
                self._set_capture_mode_silent("lkvm")
                with self._lkvm_pub_lock:
                    st = dict(self._lkvm_pub_stats)
                if st.get("state") == "running":
                    self._log_script(
                        f"[采集卡] 发布线程正占用采集卡，改用 LKVM 共享内存 {name!r} 读取")
                    self._start_lkvm_capture()
                else:
                    self._lkvm_pub_pending_attach = True
                    self._log_script(
                        "[采集卡] 发布线程正占用采集卡，等待首帧后自动接入 LKVM 共享内存")
                return
        self._stop_lkvm_reader()
        if self.window_capturer is not None:
            self.window_capturer.close()
            self.window_capturer = None
        self._window_client = None
        self._window_region_full = False
        if self.camera_capturer is None:
            try:
                self.camera_capturer = CameraCapturer()
            except Exception as exc:  # 打开失败只回退抓取源，不影响其它功能
                self._log_script(f"[采集卡] 打开失败：{exc}")
                self.statusBar().showMessage(f"采集卡打开失败：{exc}")
                self._fallback_to_screen()
                return
        try:
            frame = self.camera_capturer.grab()
        except Exception as exc:
            self._log_script(f"[采集卡] 读帧失败：{exc}")
            self.statusBar().showMessage(f"采集卡读帧失败：{exc}")
            self.camera_capturer.close()
            self.camera_capturer = None
            self._fallback_to_screen()
            return
        info = self.camera_capturer.info()
        h, w = frame.shape[:2]
        self.capture_source = "camera"
        self._apply_draw_target("recognition", log=True)
        self._camera_fail_at = 0.0
        # 采集卡没有桌面坐标：region 用画面像素；已有子区域是画面内像素，保持不动
        self.region = (0, 0, int(w), int(h))
        self.frame = frame
        self.display.set_frame(frame)
        self.display.set_sub_region_enabled(True)
        self._display_size = (int(w), int(h))
        self.frozen = False
        self.freeze_check.setChecked(False)
        self._refresh_zone_label()
        # 采集卡没有窗口：用识别区域 X/Y/宽/高 决定识别范围，默认整帧
        if hasattr(self, "cam_region_row"):
            self.cam_region_row.setVisible(True)
        self.window_width_spin.setEnabled(False)
        self.window_height_spin.setEnabled(False)
        self._reset_camera_region()
        self._refresh_capture_label()
        self._update_timer()
        # 运行时切换到采集卡：恢复上次的采集卡/LKVM 识别区域与子区域（夹到当前帧范围）。
        # 启动恢复流程 _restore_last_session 会在外部显式调 _apply_camera_restore，
        # 这里只处理纯运行时切换，避免重复调用把已正确恢复的区域再重置。
        if not getattr(self, "_restoring_session", False):
            prev_rect = self.capture_config.get("camera_rect")
            if isinstance(prev_rect, (list, tuple)) and len(prev_rect) >= 4:
                self._apply_camera_restore(self.capture_config)
        # 记住本次选择了采集卡（下次启动按 source 恢复）
        self._save_capture_config()
        self._log_script(
            f"[采集卡] 已接入：{w}×{h} {info['fourcc']}@{info['fps']:.0f}fps"
            f"（index={info['index']}）；HDMI 无输入时画面会是均匀纯黑。")

    def _fallback_to_screen(self) -> None:
        """采集卡不可用：把下拉框与抓取源切回屏幕，避免卡在失败状态。"""
        index = self.capture_mode_combo.findData("screen")
        if index >= 0 and self.capture_mode_combo.currentIndex() != index:
            self.capture_mode_combo.blockSignals(True)
            self.capture_mode_combo.setCurrentIndex(index)
            self.capture_mode_combo.blockSignals(False)
        self._set_capture_source("screen")

    def _camera_frame_size(self) -> tuple[int, int]:
        if self.frame is None:
            return (0, 0)
        return (int(self.frame.shape[1]), int(self.frame.shape[0]))

    def _reset_camera_region(self) -> None:
        """识别区域恢复整帧（默认值，不改变现有识别效果）。"""
        fw, fh = self._camera_frame_size()
        if fw <= 0 or fh <= 0:
            return
        self._apply_camera_region(0, 0, fw, fh, sync_spins=True)
        self._persist_regions()

    def _on_camera_region_changed(self, *_args) -> None:
        if self.capture_source not in ("camera", "lkvm"):
            return
        self._apply_camera_region(self.cam_x_spin.value(), self.cam_y_spin.value(),
                                  self.cam_w_spin.value(), self.cam_h_spin.value(),
                                  sync_spins=True)
        self._persist_regions()

    def _sync_cam_region_spins(self, x: int, y: int, w: int, h: int) -> None:
        """把识别区域同步到「识别区域 X/Y/宽/高」输入框（不触发回调）。"""
        if not hasattr(self, "cam_x_spin"):
            return
        for sp, val in ((self.cam_x_spin, x), (self.cam_y_spin, y),
                        (self.cam_w_spin, w), (self.cam_h_spin, h)):
            if sp.value() != val:
                sp.blockSignals(True)
                sp.setValue(val)
                sp.blockSignals(False)

    def _apply_camera_region(self, x: int, y: int, w: int, h: int,
                             sync_spins: bool = False) -> None:
        """采集卡/LKVM 识别区域：夹进帧范围，写进 region 并标到预览上。"""
        fw, fh = self._camera_frame_size()
        if fw <= 0 or fh <= 0:
            return
        x = max(0, min(int(x), max(0, fw - 16)))
        y = max(0, min(int(y), max(0, fh - 16)))
        w = max(16, min(int(w), fw - x))
        h = max(16, min(int(h), fh - y))
        self.region = (x, y, w, h)
        self.display.set_recognition_region((x, y, w, h))
        source = "LKVM" if self.capture_source == "lkvm" else "采集卡"
        self.region_label.setText(
            f"{source}识别区域：x={x}, y={y}, 宽={w}, 高={h}"
            f"（画面像素，整帧 {fw}×{fh}）")
        if sync_spins:
            self._sync_cam_region_spins(x, y, w, h)
        self._apply_preview_region_lock()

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

    def _apply_window_capture(self) -> None:
        """选中窗口 / 点「应用窗口抓取」：只定位并接入，不改窗口尺寸。"""
        self._apply_window()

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

    def _resize_target_window(self) -> None:
        """把被捕获窗口的内容区调整到输入尺寸；失败只提示并记日志。"""
        cap = self.window_capturer
        if self.capture_source != "window" or cap is None:
            QMessageBox.information(
                self, "调整窗口大小",
                "当前不是窗口抓取：请先选择窗口并点「应用窗口抓取」，再调整它的尺寸。")
            return
        width = int(self.window_width_spin.value())
        height = int(self.window_height_spin.value())
        try:
            info = resize_client(cap.resolve(), width, height)
        except WindowError as exc:
            self._log_script(f"[窗口尺寸] 调整失败：{exc}")
            QMessageBox.warning(self, "窗口尺寸调整失败", str(exc))
            return
        client = info["client"]
        self._set_window_size_fields(client)
        self._log_script(
            f"[窗口尺寸] 客户区已调整为 {client[2]}×{client[3]}（物理像素；"
            f"含边框窗口 {client[2] + info['non_client'][0]}×"
            f"{client[3] + info['non_client'][1]}）")
        # 立即走一次窗口抓取：外层区域按新客户区更新，me 按比例重算并重新发布
        if not self._tick_window():
            self._log_script(
                "[窗口尺寸] 已调整，但这一帧抓取失败；下一次预览刷新会自动同步")

    @staticmethod
    def _clamp_window_region(vals, cw: int, ch: int):
        """把上次保存的窗口识别区域（客户区局部坐标）夹到当前客户区内。"""
        if not isinstance(vals, (list, tuple)) or len(vals) < 4:
            return None
        try:
            x, y, w, h = (int(v) for v in vals[:4])
        except (TypeError, ValueError):
            return None
        if w <= 0 or h <= 0:
            return None
        x = max(0, min(x, max(0, cw - 2)))
        y = max(0, min(y, max(0, ch - 2)))
        w = max(2, min(w, cw - x))
        h = max(2, min(h, ch - y))
        return (x, y, w, h)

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

    def _tick_window(self) -> bool:
        """窗口模式抓一帧，只把外层区域送进识别链路；失败返回 False。"""
        cap = self.window_capturer
        if cap is None:
            return False
        try:
            client = tuple(int(v) for v in cap.rect())
            full = cap.grab()
        except WindowError as exc:
            now = time.monotonic()
            if now - self._window_fail_at > 10.0:
                self._window_fail_at = now
                self.statusBar().showMessage(f"窗口抓取失败，回退外层区域：{exc}")
                self._log_script(
                    f"[抓取源] 窗口抓取失败，回退到外层区域的全屏裁切：{exc}")
                self._refresh_capture_label()
            return False
        cw, ch = client[2], client[3]
        old = self.region
        old_client = self._window_client
        if old is None:
            local = (0, 0, cw, ch)
            is_full = True
        elif (self._window_region_full and old_client is not None
              and (old[2], old[3]) == (old_client[2], old_client[3])):
            # 之前是整块客户区：跟随新的客户区大小
            local = (0, 0, cw, ch)
            is_full = True
        else:
            rx = max(0, min(int(old[0]), max(0, cw - 2)))
            ry = max(0, min(int(old[1]), max(0, ch - 2)))
            rw = max(2, min(int(old[2]), cw - rx))
            rh = max(2, min(int(old[3]), ch - ry))
            local = (rx, ry, rw, rh)
            is_full = local == (0, 0, cw, ch)
        # 只裁外层区域：YOLO / 小地图 / 预览都不会看到区域外像素
        ih, iw = full.shape[:2]
        rx, ry, rw, rh = local
        if rx + rw > iw or ry + rh > ih:
            rx = max(0, min(rx, max(0, iw - 2)))
            ry = max(0, min(ry, max(0, ih - 2)))
            rw = max(2, min(rw, iw - rx))
            rh = max(2, min(rh, ih - ry))
            local = (rx, ry, rw, rh)
        frame = full[ry:ry + rh, rx:rx + rw]
        if frame.size == 0:
            return False
        self._window_client = client
        self._window_region_full = is_full
        resized = old is None or (old[2], old[3]) != (local[2], local[3])
        moved = old is None or (old[0], old[1]) != (local[0], local[1])
        client_changed = old_client != client
        self.region = local
        if resized:
            self._rescale_zones()
            self._sync_zones_to_display()
        if moved or resized or client_changed:
            self.region_label.setText(
                f"区域：x={local[0]}, y={local[1]}（窗口客户区局部坐标），"
                f"宽={local[2]}, 高={local[3]}；客户区 {cw}×{ch} "
                f"@({client[0]},{client[1]})")
            self._publish_region_state("窗口位置/尺寸变化")
            self._refresh_capture_label()
        self._push_frame(frame)
        return True

    def _um_shapes_active(self) -> bool:
        """UM 是否正在跑测谎小游戏（shapes）：为真时暂停本机所有识别。

        直接读 UGP1 桥接写的 um_state.json，判据与脚本一致：
        connected && running && in_minigame && game_type == "shapes"，且 3s 内更新。
        文件缺失 / 过期 / 字段异常一律按「没在测谎」处理，不影响正常识别。
        """
        now = time.monotonic()
        if now - getattr(self, "_um_pause_check_at", 0.0) < 0.5:
            return bool(getattr(self, "_um_pause_active", False))
        self._um_pause_check_at = now
        active = False
        data = None
        try:
            with open(os.path.join(app_dir(), "um_state.json"),
                      encoding="utf-8") as fh:
                data = json.load(fh)
            self._um_gate_last = data
        except (OSError, ValueError, TypeError):
            # 宿主原子替换写入时文件可能被瞬时占用：沿用上一次成功读到的状态，
            # 由 ts 超时判定是否真的掉线，避免单次读失败造成暂停/恢复抖动。
            data = getattr(self, "_um_gate_last", None)
        try:
            if isinstance(data, dict):
                active = (bool(data.get("connected"))
                          and bool(data.get("running"))
                          and bool(data.get("in_minigame"))
                          and str(data.get("game_type") or "").strip().lower()
                          == "shapes"
                          and now - float(data.get("ts") or 0.0) <= 3.0)
        except (TypeError, ValueError):
            active = False
        if active != bool(getattr(self, "_um_pause_active", False)):
            self._log_script(
                "[识别] UM 报告测谎小游戏 → 暂停本机识别"
                "（YOLO / 小地图 CV / 光标探针），只转发 UM 鼠标"
                if active else
                "[识别] 测谎小游戏结束 → 恢复本机识别")
        self._um_pause_active = active
        return active

    def _push_frame(self, frame: np.ndarray, bgr: bool = False) -> None:
        # 全链路统一按 RGB 存储：LKVM 共享内存给的是 BGR，这里只翻一次，
        # 小地图 CV、YOLO 送检、诊断截图/预览都走同一套 RGB 口径。
        if bgr:
            frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            bgr = False
        self.frame = frame
        # 预览重绘限到 ~30Hz（勾选省电模式时跳过预览重绘，降低长时间挂机 CPU/GPU 占用；
        # 识别/小地图/吃药仍按源帧率正常提交）。
        _preview_paused = bool(
            getattr(self, "preview_pause_check", None) is not None
            and self.preview_pause_check.isChecked())
        if not _preview_paused:
            paint_at = time.monotonic()
            if paint_at - getattr(self, "_display_paint_at", 0.0) >= 1.0 / 30.0:
                self._display_paint_at = paint_at
                self.display.set_frame(frame, bgr=bgr)
            # 识别区锁定预览：每帧按当前识别区/帧尺寸复核（内部有 key 去重，开销常数）
            self._apply_preview_region_lock()
        # UM 报告测谎小游戏进行中：本机识别全部暂停（YOLO / 小地图 CV / 光标探针），
        # 只保留预览画面与 UM 鼠标转发；小游戏结束后 _um_shapes_active 自动恢复。
        if self._um_shapes_active():
            return
        # 小游戏期间逐帧定位真实光标（模板），供轨迹取证与首帧闭环初始化
        try:
            self._update_cursor_probe(frame)
        except Exception as exc:  # noqa: BLE001 - 取证失败不能打断预览
            if not self._cursor_probe_error_logged:
                self._cursor_probe_error_logged = True
                self._log_script(f"[UGP1] 画面光标定位异常（只记一次）：{exc}")
        # 自动吃药：按血条/蓝条区域裁图送后台 OCR（限频，不阻塞抓帧/识别）
        try:
            self._maybe_vital_ocr(frame)
        except Exception as exc:  # noqa: BLE001 - OCR 失败不影响预览/识别
            if not getattr(self, "_vital_submit_err_logged", False):
                self._vital_submit_err_logged = True
                self._log_script(f"[吃药] OCR 提交异常（忽略）：{exc}")
        # 首帧到达前显示组件没有图像尺寸，set_zone 会把矩形夹成空框；
        # 图像尺寸一变就重新推一次，保证两块子区域框始终可见
        size = (frame.shape[1], frame.shape[0])
        if size != getattr(self, "_display_size", None):
            self._display_size = size
            self._sync_zones_to_display()
            self._refresh_platform_marker()
        # #8（2026-12-20）：任何抓取源/模式都不再限制小地图帧率——来一帧就发布一次，
        # 不再按 runtime_demand 的 15/10/2Hz 动态节拍降频（巡路走位/跳抓曾因此只有
        # 12~15Hz 观测，滞后被拉长）。runtime_demand.json 仍继续写，仅作兼容保留。
        self._publish_minimap(frame)
        if self.detect_auto_check.isChecked():
            self._maybe_auto_detect()

    def _clear_region(self) -> None:
        """清空外层与所有子区域并删除 zones.json（完全重置）。"""
        if self.window_capturer is not None:
            self.window_capturer.close()
            self.window_capturer = None
        if self.camera_capturer is not None:
            self.camera_capturer.close()
            self.camera_capturer = None
            self._camera_fail_at = 0.0
        self.capture_source = "screen"
        if hasattr(self, "cam_region_row"):
            self.cam_region_row.setVisible(False)
        self.display.set_recognition_region(None)
        self.window_width_spin.setEnabled(True)
        self.window_height_spin.setEnabled(True)
        index = self.capture_mode_combo.findData("screen")
        if index >= 0 and self.capture_mode_combo.currentIndex() != index:
            self.capture_mode_combo.blockSignals(True)
            self.capture_mode_combo.setCurrentIndex(index)
            self.capture_mode_combo.blockSignals(False)
        self._save_capture_config()
        self._refresh_capture_label()
        self._window_client = None
        self._window_region_full = False
        self.region = None
        self.capture_timer.stop()
        self.region_label.setText("区域：未设置")
        self.display.set_sub_region_enabled(False)
        for name in list(self.zones.keys()):
            self.zones[name] = None
            self._zone_ratio[name] = None
            self.display.clear_zone(name)
        self._zones_owner = None
        self._pending_camera_restore = None
        # 清除所有模式持久化的子区域（含血条/蓝条、camera_zones/window_zones），
        # 避免「清除」后重启又从配置恢复回来。
        cfg = dict(self.capture_config or {})
        cfg["camera_zones"] = {}
        cfg["window_zones"] = {}
        self.capture_config = cfg
        self._save_capture_config()
        self._reset_vital_all()
        self._refresh_zone_label()
        publish_empty("区域已清除")
        self._publish_region_state("区域已清除")
        self._minimap_seq += 1
        publish_minimap(None, None, [], self._minimap_seq, self._minimap_settings())
        self._refresh_platform_marker()
        try:
            os.remove(self._zones_config_path())
        except OSError:
            pass
        self.display.clear()
        self.frame = None
        self._apply_preview_region_lock()
        self._clear_stats()

    def _toggle_freeze(self, checked: bool) -> None:
        self.frozen = checked
        if checked:
            self.capture_timer.stop()
            self.display.set_badge("已冻结")
        else:
            self.display.set_badge("")
            self._update_timer()

    def _detect_fps(self) -> int:
        """识别帧率上限：key_config 的 detect_fps，clamp 5..60，默认 12。"""
        try:
            fps = int(self.key_config.get("detect_fps", 12))
        except (TypeError, ValueError):
            fps = 12
        return max(5, min(60, fps))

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

    def _start_lkvm_capture(self) -> None:
        """切到 LKVM 共享内存：名称可填；留空则自动扫描活跃流（本机发布流优先）。

        读取本机发布线程的同一路流时走「直通」：直接消费发布线程最新 BGR 帧，
        不启读端轮询线程、不经共享内存回读（共享内存照常写给脚本/外部程序）。
        """
        self._stop_lkvm_reader()
        name = self.lkvm_name_edit.text().strip()
        pub_alive = (self._lkvm_pub_thread is not None
                     and self._lkvm_pub_thread.is_alive())
        own_pub = getattr(self, "_lkvm_pub_name", "") if pub_alive else ""
        if not name and own_pub:
            name = own_pub
            self.lkvm_name_edit.setText(name)
            self._log_script(f"[LKVM] 自动选择本机发布流 {name}")
        if not name:
            try:
                streams = discover_shm_streams(verify_active=True)
            except Exception as exc:
                self._log_script(f"[LKVM] 自动扫描失败：{exc}")
                streams = []
            if not streams:
                self._log_script("[LKVM] 未发现活跃的 LKVM v1 写入端，回退屏幕抓取")
                self._fallback_to_screen()
                return
            streams.sort(key=lambda s: (-int(s.get("seq", 0)), s.get("name", "")))
            name = streams[0]["name"]
            self.lkvm_name_edit.setText(name)
            self._log_script(f"[LKVM] 自动选择 {name}（共 {len(streams)} 个活跃流）")
        direct = bool(pub_alive and own_pub and name == own_pub)
        reader = None
        if direct:
            with self._lkvm_pub_lock:
                pst = dict(self._lkvm_pub_stats)
            info = {"width": int(pst.get("width") or 0),
                    "height": int(pst.get("height") or 0),
                    "fmt": "BGR", "seq": int(pst.get("seq") or 0)}
            self._log_script(
                f"[LKVM] 主程序使用本机发布直通读取 {name!r}（免共享内存回读）")
        else:
            self._log_script(
                f"[LKVM] 主程序只读取共享内存 {name!r}；如需发布采集卡画面，"
                "可在「发布LKVM」页启动，或单独运行 lkvm_publisher.py（共享内存名称需一致）。")
            try:
                reader = LkvmShmReader(name)
                info = reader.probe()
            except Exception as exc:
                self._log_script(f"[LKVM] 打开 {name!r} 失败：{exc}")
                self._fallback_to_screen()
                return
        if self.window_capturer is not None:
            self.window_capturer.close()
            self.window_capturer = None
        if self.camera_capturer is not None:
            self.camera_capturer.close()
            self.camera_capturer = None
            self._camera_fail_at = 0.0
        self._window_client = None
        self._window_region_full = False
        self.capture_source = "lkvm"
        self._apply_draw_target("recognition", log=True)
        self._lkvm_reader = reader
        self._lkvm_direct_name = name if direct else ""
        self._lkvm_latest = None
        self._lkvm_error = ""
        self._lkvm_error_logged = ""
        self._lkvm_black_logged = False
        self._lkvm_black_flag = False
        self._lkvm_frame_size = None
        # 每次会话独立 Event：停止后不清除，旧线程不会被重新唤醒
        stop_event = threading.Event()
        self._lkvm_stop = stop_event
        if direct:
            self._lkvm_pub_last_consumed_seq = 0
            self._lkvm_thread = None
        else:
            self._lkvm_thread = threading.Thread(
                target=self._lkvm_loop, args=(reader, stop_event), daemon=True)
            self._lkvm_thread.start()
        self.region = None
        self._lkvm_frame_size = None
        if hasattr(self, "cam_region_row"):
            # 与采集卡一致：显示识别区域输入框，可在预览里拖框缩小
            self.cam_region_row.setVisible(True)
        self.display.set_recognition_region(None)
        self.display.set_sub_region_enabled(True)
        self.region_label.setText(
            f"LKVM：{name}（{info['width']}×{info['height']} "
            f"{info['fmt']}，seq={info['seq']}）{' · 本机直通' if direct else ''}")
        self._refresh_capture_label()
        # 记住本次选择了 LKVM 与共享内存名（下次启动按 source 恢复）
        self._save_capture_config()
        # 运行时切换：挂起上次 LKVM/采集卡的识别区域，等 _tick_lkvm 拿到首帧后
        # _accept_lkvm_frame 里自动调用 _apply_camera_restore 夹取恢复。
        # 启动恢复流程（_restore_last_session）已经在外部挂了 pending，这里
        # 只处理纯运行时切换的场景（_restoring_session=True 时 cfg 会被覆盖）。
        if not getattr(self, "_restoring_session", False):
            pending_rect = (self.capture_config.get("camera_rect")
                            if isinstance(self.capture_config.get("camera_rect"),
                                          (list, tuple)) else None)
            if pending_rect:
                self._pending_camera_restore = dict(self.capture_config)
        self._log_script(
            f"[LKVM] 已接入 {name}：{info['width']}×{info['height']} "
            f"{info['fmt']} seq={info['seq']}"
            + ("；已挂起上次识别区域待首帧恢复"
               if self._pending_camera_restore else ""))
        self._update_timer()

    def _lkvm_loop(self, reader, stop_event) -> None:
        last_seq = 0
        last_change = time.monotonic()
        name = str(getattr(reader, "name", "") or "")

        def _reopen(old_reader):
            """写端重建映射/头部时重新打开共享内存（最多 8 秒）。

            2026-12-20：OBS 插件（obs-lkvm）重建共享内存的瞬间会读到全 0 头
            （magic 不符）；以前直接当致命错误 → 抓取源从 LKVM 跳回屏幕且不再
            回来。这里改为先关闭旧映射重试打开，成功返回新 reader，失败 None。
            """
            try:
                old_reader.close()
            except Exception:
                pass
            t0 = time.monotonic()
            while (not stop_event.is_set()
                   and stop_event is getattr(self, "_lkvm_stop", None)):
                try:
                    new_reader = LkvmShmReader(name)
                    info = new_reader.probe()
                    self._log_script(
                        f"[LKVM] 已重新接入 {name}：{info.get('width')}×"
                        f"{info.get('height')} {info.get('fmt')} "
                        f"seq={info.get('seq')}（写端重建后自动重连，"
                        f"耗时 {time.monotonic() - t0:.1f}s）")
                    return new_reader
                except Exception:
                    if time.monotonic() - t0 > 8.0:
                        return None
                    time.sleep(0.25)
            return None

        try:
            while not stop_event.is_set():
                try:
                    res = reader.read_bgr(wait_new=True, timeout=0.3,
                                          last_seq=last_seq, copy_payload=False)
                except Exception as exc:
                    if (stop_event.is_set()
                            or stop_event is not getattr(self, "_lkvm_stop", None)):
                        return
                    self._log_script(
                        f"[LKVM] 读取中断：{exc} → 8 秒内自动重连"
                        "（写端可能正在重建共享内存）")
                    new_reader = _reopen(reader)
                    if new_reader is None:
                        if (not stop_event.is_set()
                                and stop_event is getattr(self, "_lkvm_stop", None)):
                            self._lkvm_error = str(exc)
                        return
                    reader = new_reader
                    self._lkvm_reader = reader
                    last_seq = 0
                    last_change = time.monotonic()
                    continue
                if res is None:
                    # read_bgr 单次超时只有 0.3s，跨调用在这里判断 seq 是否停滞
                    if time.monotonic() - last_change > 2.0:
                        if (stop_event.is_set()
                                or stop_event is not getattr(self, "_lkvm_stop", None)):
                            return
                        self._log_script(
                            f"[LKVM] seq 停滞超过 2 秒（seq={last_seq}）→ 自动重连")
                        new_reader = _reopen(reader)
                        if new_reader is None:
                            if (not stop_event.is_set()
                                    and stop_event is getattr(self, "_lkvm_stop", None)):
                                self._lkvm_error = (
                                    f"seq 停滞超过 2 秒（seq={last_seq}，"
                                    "独立发布端可能已停止/卡住，或采集卡无信号）")
                            return
                        reader = new_reader
                        self._lkvm_reader = reader
                        last_seq = 0
                        last_change = time.monotonic()
                    continue
                last_seq = int(res[0])
                last_change = time.monotonic()
                # 已被停止或已被新会话替换：不再写入，交给新线程
                if (stop_event.is_set()
                        or stop_event is not getattr(self, "_lkvm_stop", None)):
                    return
                # 在读取线程里一次性 BGR→RGB：主线程/识别/预览共用，
                # 避免每帧在 UI 线程做 1080p 整帧拷贝。全黑检测用 16 抽 1。
                # 用 cv2.cvtColor 整帧翻转（1080p 约 2~3ms），比 numpy 负步长
                # 切片（约 10~14ms）快 4~5 倍，且不占 GIL。
                frame = cv2.cvtColor(res[3], cv2.COLOR_BGR2RGB)
                self._lkvm_black_flag = not bool(frame[::16, ::16].any())
                with self._lkvm_lock:
                    self._lkvm_latest = frame
        finally:
            # 读取端由本线程独占：退出时自己关闭映射。
            # 这样 UI 线程既不用 join，也不会在拷贝期间卸载共享内存。
            try:
                reader.close()
            except Exception:
                pass

    def _stop_lkvm_reader(self) -> None:
        """非阻塞停止 LKVM 读取：只置位并摘引用，不 join、不 close。

        读取线程在 finally 里自己关闭映射；避免 UI 线程被 join 卡住，也避免
        旧实现在线程仍拷贝时 close() 卸载共享内存导致的卡死/崩溃。
        Event 每次启动新建，停止后不再 clear，防止旧线程被重新唤醒。
        """
        ev = getattr(self, "_lkvm_stop", None)
        if ev is not None:
            ev.set()
        self._lkvm_thread = None
        self._lkvm_reader = None
        self._lkvm_direct_name = ""
        self._lkvm_pub_last_consumed_seq = 0
        with self._lkvm_lock:
            self._lkvm_latest = None
        self._lkvm_error = ""
        self._lkvm_error_logged = ""
        self._lkvm_black_logged = False
        self._lkvm_black_flag = False
        self._lkvm_frame_size = None

    def _tick_lkvm(self) -> bool:
        if self._lkvm_direct_name:
            return self._tick_lkvm_direct()
        err = self._lkvm_error
        if err:
            if err != self._lkvm_error_logged:
                self._lkvm_error_logged = err
                self._log_script(f"[LKVM] 读取中断：{err}")
                self._stop_lkvm_reader()
                self._fallback_to_screen()
            return False
        with self._lkvm_lock:
            frame = self._lkvm_latest
            self._lkvm_latest = None
        if frame is None:
            return False
        return self._accept_lkvm_frame(frame)

    def _tick_lkvm_direct(self) -> bool:
        """本机发布直通：直接消费发布线程最新 BGR 帧，不做共享内存回读。"""
        t = self._lkvm_pub_thread
        if t is None or not t.is_alive():
            self._log_script("[LKVM] 本机发布线程已停止，回退屏幕抓取")
            self._stop_lkvm_reader()
            self._fallback_to_screen()
            return False
        latest = self._lkvm_pub_latest
        if not latest:
            return False
        seq, bgr = latest
        if seq == self._lkvm_pub_last_consumed_seq:
            return False
        self._lkvm_pub_last_consumed_seq = seq
        frame = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        self._lkvm_black_flag = not bool(frame[::16, ::16].any())
        return self._accept_lkvm_frame(frame)

    def _accept_lkvm_frame(self, frame: np.ndarray) -> bool:
        """LKVM 帧（已是 RGB）送进预览/识别链路；直通与共享内存读共用。"""
        if getattr(self, "_lkvm_black_flag", False):
            if not self._lkvm_black_logged:
                self._lkvm_black_logged = True
                seq = getattr(self._lkvm_reader, "info", {}).get("seq", "?")
                self._log_script(
                    f"[LKVM] 读到全黑帧（seq={seq}）：发布端采集卡可能无信号/全黑，"
                    "或发布端是旧实例；请检查 HDMI 信号并重启发布端")
        else:
            self._lkvm_black_logged = False
        fw, fh = int(frame.shape[1]), int(frame.shape[0])
        size = (fw, fh)
        if self.region is None or getattr(self, "_lkvm_frame_size", None) != size:
            # 首帧/分辨率变化：识别区域初始化为整帧；之后用户的选区不再被覆盖
            self._lkvm_frame_size = size
            self.region = (0, 0, fw, fh)
            self.display.set_recognition_region(self.region)
            self._sync_cam_region_spins(0, 0, fw, fh)
            self.region_label.setText(
                f"LKVM 识别区域：整帧 {fw}×{fh}（可在预览里拖框缩小）")
        else:
            # 保留用户选区，只夹进当前帧范围
            rx, ry, rw, rh = (int(v) for v in self.region)
            nx = max(0, min(rx, max(0, fw - 16)))
            ny = max(0, min(ry, max(0, fh - 16)))
            nw = max(16, min(rw, fw - nx))
            nh = max(16, min(rh, fh - ny))
            if (nx, ny, nw, nh) != (rx, ry, rw, rh):
                self.region = (nx, ny, nw, nh)
                self.display.set_recognition_region(self.region)
                self._sync_cam_region_spins(nx, ny, nw, nh)
        # 启动恢复：首帧尺寸已知后，把上次的 LKVM 识别区域/小地图夹取恢复。
        # 必须先把首帧交给 self.frame，否则 _camera_frame_size() 还是 (0,0)，
        # 恢复函数会直接 return，导致上次画好的小地图区域丢失。
        pending = self._pending_camera_restore
        if pending:
            self._pending_camera_restore = None
            self.frame = frame
            self._apply_camera_restore(pending)
            self._log_restored_selection()
        self._push_frame(frame, bgr=False)
        return True

    def _scan_lkvm_streams(self) -> None:
        try:
            streams = discover_shm_streams(verify_active=True)
        except Exception as exc:
            self._log_script(f"[LKVM] 扫描失败：{exc}")
            return
        if not streams:
            self._log_script("[LKVM] 未发现活跃的 LKVM v1 写入端")
            return
        streams.sort(key=lambda s: (-int(s.get("seq", 0)), s.get("name", "")))
        own_pub = getattr(self, "_lkvm_pub_name", "") if (
            self._lkvm_pub_thread is not None and self._lkvm_pub_thread.is_alive()) else ""
        pick = streams[0]["name"]
        if own_pub:
            for s in streams:
                if s.get("name") == own_pub:
                    pick = own_pub
                    break
        self.lkvm_name_edit.setText(pick)
        brief = "；".join(
            f"{s['name']} {s['width']}x{s['height']} {s['fmt']} seq={s['seq']}"
            for s in streams[:8])
        self._log_script(f"[LKVM] 发现 {len(streams)} 个流：{brief}")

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

    def _set_lkvm_pub_stats(self, st: dict) -> None:
        with self._lkvm_pub_lock:
            self._lkvm_pub_stats = dict(st)

    def _start_lkvm_publish(self) -> None:
        if self._lkvm_pub_thread is not None and self._lkvm_pub_thread.is_alive():
            return
        name = ""
        if hasattr(self, "lkvm_pub_name_edit"):
            name = self.lkvm_pub_name_edit.text().strip()
        name = name or "LocalKVM_Frame_v1"
        try:
            name = normalize_name(name)
        except LkvmError as exc:
            self._log_script(f"[LKVM发布] 启动失败：{exc}")
            self.lkvm_pub_state_label.setText(f"状态：名称无效（{exc}）")
            return
        if hasattr(self, "lkvm_pub_name_edit"):
            self.lkvm_pub_name_edit.setText(name)
        # 发布线程独占采集卡：先关闭主程序自己打开的采集卡，避免设备占用冲突
        was_device_src = self.capture_source in ("camera", "lkvm")
        if self.camera_capturer is not None:
            self.camera_capturer.close()
            self.camera_capturer = None
            self._camera_fail_at = 0.0
        self._lkvm_pub_pending_attach = bool(was_device_src)
        self._lkvm_pub_stop = threading.Event()
        self._lkvm_pub_error_logged = False
        self._lkvm_pub_last_state = ""
        self._lkvm_pub_last_note = ""
        self._lkvm_pub_name = name
        self._lkvm_pub_latest = None
        self._lkvm_pub_last_consumed_seq = 0
        self._set_lkvm_pub_stats({
            "state": "starting", "error": "", "fps": 0.0,
            "grab_ms": 0.0, "conv_ms": 0.0, "pub_ms": 0.0,
            "width": 0, "height": 0, "name": name, "seq": 0, "note": "",
            "target_fps": self._current_lkvm_pub_fps()})
        self.lkvm_pub_name_edit.setEnabled(False)
        self.btn_lkvm_pub_start.setEnabled(False)
        self.btn_lkvm_pub_stop.setEnabled(True)
        self.lkvm_pub_state_label.setText("状态：启动中…")
        self.lkvm_pub_shm_label.setText(f"共享内存：{name}")
        self.lkvm_pub_note_label.setText("")
        self._lkvm_pub_thread = threading.Thread(
            target=self._lkvm_publish_loop, args=(name, self._lkvm_pub_stop),
            name="lkvm-publisher", daemon=True)
        self._lkvm_pub_thread.start()
        self._lkvm_pub_timer.start()
        self._log_script(f"[LKVM发布] 启动发布：{name}")
        self._save_capture_config()

    def _current_lkvm_pub_fps(self) -> int:
        """当前目标发布帧率：UM 活动消息期间最高 60fps，否则默认 30fps。"""
        now = time.monotonic()
        if (getattr(self, "_um_fps_boost", False)
                and now - getattr(self, "_um_last_frame_at", 0.0)
                <= UM_FPS_BOOST_TIMEOUT_S):
            return LKVM_PUB_FPS_MAX
        return LKVM_PUB_FPS_DEFAULT

    def _open_pub_camera(self, fps: int, stop_event: threading.Event):
        """按目标帧率打开采集卡（失败短暂重试，停止时立即放弃）。"""
        last_exc: Exception | None = None
        for _ in range(3):
            if stop_event.is_set():
                raise RuntimeError("已停止")
            try:
                return CameraCapturer(fps=int(fps))
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                time.sleep(0.25)
        raise last_exc if last_exc is not None else RuntimeError("打开采集卡失败")

    def _lkvm_publish_loop(self, name: str, stop_event: threading.Event) -> None:
        self._lower_pub_thread_priority()
        cap: CameraCapturer | None = None
        writer: LkvmShmWriter | None = None
        target_fps = self._current_lkvm_pub_fps()
        st = {"state": "starting", "error": "", "fps": 0.0, "grab_ms": 0.0,
              "conv_ms": 0.0, "pub_ms": 0.0, "width": 0, "height": 0,
              "name": name, "seq": 0, "note": "", "target_fps": target_fps}
        try:
            cap = self._open_pub_camera(target_fps, stop_event)
            info = cap.info() if hasattr(cap, "info") else {}
            if info:
                st["width"] = int(info.get("width", 0) or 0)
                st["height"] = int(info.get("height", 0) or 0)
            self._set_lkvm_pub_stats(dict(st))
            frames = 0
            acc = [0.0, 0.0, 0.0]
            fps_at = time.monotonic()
            seq = 0
            zero_since = None
            reopened = False         # 全黑帧重开标记
            last_black_at = 0.0      # 全黑检测限频（约 2Hz）
            last_pub_at = 0.0        # 发布限帧
            cam_fps = target_fps     # 当前采集卡协商的帧率
            while not stop_event.is_set():
                now_mono = time.monotonic()
                target_fps = self._current_lkvm_pub_fps()
                if target_fps != cam_fps:
                    # UM 开始/结束：动态切换采集卡帧率。先尝试在线重协商，
                    # 驱动不支持或上报不符时 close 后按新帧率重开采集卡。
                    got = 0.0
                    try:
                        got = cap.set_fps(target_fps)
                    except Exception:
                        got = 0.0
                    if got <= 0 or abs(got - target_fps) > 2.5:
                        try:
                            cap.close()
                        except Exception:
                            pass
                        cap = self._open_pub_camera(target_fps, stop_event)
                    cam_fps = target_fps
                    zero_since = None
                    reopened = False
                    st["target_fps"] = target_fps
                    self._set_lkvm_pub_stats(dict(st))
                    self._log_script(
                        f"[LKVM发布] UM 帧率切换：目标 {target_fps} fps")
                    continue
                t0 = time.perf_counter()
                # 直接取原生 BGR，省掉「翻 RGB 再转回 BGR」两次全帧转换
                frame = cap.grab_bgr()
                t1 = time.perf_counter()
                if frame is None:
                    time.sleep(0.001)
                    continue
                if frame.ndim != 3 or frame.shape[2] < 3:
                    continue
                h, w = frame.shape[:2]
                now_mono = time.monotonic()
                # 全黑帧保护：约 2Hz 抽样判断即可，不必每帧扫
                if now_mono - last_black_at >= 0.5:
                    last_black_at = now_mono
                    if int(frame[::8, ::8].max()) == 0:
                        if zero_since is None:
                            zero_since = now_mono
                        dark = now_mono - zero_since
                        if dark > 1.5 and not reopened:
                            reopened = True
                            st["note"] = "采集卡连续 1.5 秒输出全黑帧，已重开采集卡一次"
                            self._set_lkvm_pub_stats(dict(st))
                            try:
                                cap.close()
                            except Exception:
                                pass
                            time.sleep(0.3)
                            if stop_event.is_set():
                                break
                            cap = self._open_pub_camera(cam_fps, stop_event)
                            zero_since = time.monotonic()
                            continue
                        if dark > 4.0:
                            st["note"] = ("采集卡仍输出全黑帧：请检查 HDMI 信号源/线缆，"
                                          "或采集卡是否被其它程序占用")
                            self._set_lkvm_pub_stats(dict(st))
                            zero_since = None
                    elif st.get("note"):
                        st["note"] = ""
                        self._set_lkvm_pub_stats(dict(st))
                        zero_since = None
                        reopened = False
                # 限帧：相机实际帧率仍高于目标帧率时，只发布目标帧率的帧
                if target_fps > 0 and last_pub_at:
                    if now_mono - last_pub_at < 0.8 / float(target_fps):
                        continue
                if writer is None:
                    writer = LkvmShmWriter(name, max(1920, int(w)),
                                           max(1080, int(h)))
                    st.update(state="running", name=writer.name)
                    self._set_lkvm_pub_stats(dict(st))
                # 帧已是原生 BGR（grab_bgr），无需再做色彩转换
                bgr = frame if frame.shape[2] == 3 else frame[:, :, :3]
                t2 = time.perf_counter()
                seq = writer.publish_bgr(bgr)
                t3 = time.perf_counter()
                last_pub_at = time.monotonic()
                # 本机直通供主程序读取（只读共享，cv2 每帧返回新数组不会被改写）
                self._lkvm_pub_latest = (seq, bgr)
                acc[0] += t1 - t0
                acc[1] += t2 - t1
                acc[2] += t3 - t2
                frames += 1
                now = time.monotonic()
                if now - fps_at >= 1.0:
                    st.update(
                        fps=frames / (now - fps_at),
                        grab_ms=acc[0] * 1000.0 / frames,
                        conv_ms=acc[1] * 1000.0 / frames,
                        pub_ms=acc[2] * 1000.0 / frames,
                        width=w, height=h, seq=seq, target_fps=target_fps)
                    self._set_lkvm_pub_stats(dict(st))
                    frames = 0
                    acc = [0.0, 0.0, 0.0]
                    fps_at = now
        except Exception as exc:
            if not stop_event.is_set():
                st.update(state="error", error=str(exc))
                self._set_lkvm_pub_stats(dict(st))
        finally:
            # 先关共享内存写入端（头里 writer_pid 置 0），再释放采集卡
            self._lkvm_pub_latest = None
            if writer is not None:
                try:
                    writer.close()
                except Exception:
                    pass
            if cap is not None:
                try:
                    cap.close()
                except Exception:
                    pass
            st.update(state="stopped")
            self._set_lkvm_pub_stats(dict(st))

    def _refresh_lkvm_publish_status(self) -> None:
        if not hasattr(self, "lkvm_pub_state_label"):
            return
        with self._lkvm_pub_lock:
            st = dict(self._lkvm_pub_stats)
        if not st:
            return
        name = st.get("name") or getattr(self, "_lkvm_pub_name", "") or ""
        state = st.get("state")
        note = st.get("note", "")
        if note and note != self._lkvm_pub_last_note:
            self.lkvm_pub_note_label.setText(note)
            self._log_script(f"[LKVM发布] {note}")
        elif not note and self._lkvm_pub_last_note:
            self.lkvm_pub_note_label.setText("")
        self._lkvm_pub_last_note = note
        if state == "error":
            err = st.get("error") or "未知错误"
            if not self._lkvm_pub_error_logged:
                self._lkvm_pub_error_logged = True
                self._log_script(f"[LKVM发布] 发布失败：{err}")
            self._stop_lkvm_publish()
            self.lkvm_pub_state_label.setText(f"状态：已停止（错误：{err}）")
            return
        if state == "stopped":
            if self._lkvm_pub_thread is not None:
                self._stop_lkvm_publish()
            elif not self.lkvm_pub_state_label.text().startswith("状态：已停止（错误"):
                self.lkvm_pub_state_label.setText("状态：已停止")
            return
        if state == "starting":
            self.lkvm_pub_state_label.setText("状态：等待采集卡首帧…")
            return
        if state == "running":
            self.lkvm_pub_state_label.setText("状态：发布中")
            target_fps = self._current_lkvm_pub_fps()
            boost_txt = " · UM加速" if target_fps >= LKVM_PUB_FPS_MAX else ""
            self.lkvm_pub_fps_label.setText(
                f"帧率：{st.get('fps', 0.0):.1f} fps（实际发布，目标 "
                f"{target_fps} fps{boost_txt}）")
            self.lkvm_pub_size_label.setText(
                f"尺寸：{st.get('width', 0)}×{st.get('height', 0)}")
            self.lkvm_pub_cost_label.setText(
                f"耗时：取帧 {st.get('grab_ms', 0.0):.1f} ms · "
                f"转换 {st.get('conv_ms', 0.0):.2f} ms · "
                f"写共享内存 {st.get('pub_ms', 0.0):.2f} ms")
            self.lkvm_pub_shm_label.setText(
                f"共享内存：{name}（seq={st.get('seq', 0)}）")
            if self._lkvm_pub_last_state != "running":
                self._log_script(
                    f"[LKVM发布] 开始发布到 {name}"
                    f"（{st.get('width')}×{st.get('height')} BGR）")
            self._lkvm_pub_last_state = "running"
            if self._lkvm_pub_pending_attach:
                self._lkvm_pub_pending_attach = False
                self._log_script(
                    f"[LKVM发布] 主程序切到「LKVM 共享内存」{name!r} 读取自己发布的画面")
                self._set_capture_mode_silent("lkvm")
                if hasattr(self, "lkvm_name_edit"):
                    self.lkvm_name_edit.setText(name)
                self._start_lkvm_capture()

    def _stop_lkvm_publish(self, reason: str = "") -> None:
        self._lkvm_pub_stop.set()
        t = self._lkvm_pub_thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)
        self._lkvm_pub_thread = None
        self._lkvm_pub_latest = None
        self._lkvm_pub_pending_attach = False
        if hasattr(self, "_lkvm_pub_timer"):
            self._lkvm_pub_timer.stop()
        if hasattr(self, "lkvm_pub_name_edit"):
            self.lkvm_pub_name_edit.setEnabled(True)
        if hasattr(self, "btn_lkvm_pub_start"):
            self.btn_lkvm_pub_start.setEnabled(True)
            self.btn_lkvm_pub_stop.setEnabled(False)
            if not self.lkvm_pub_state_label.text().startswith("状态：已停止（错误"):
                self.lkvm_pub_state_label.setText("状态：已停止")
            self.lkvm_pub_fps_label.setText("帧率：—（实际发布速率）")
            self.lkvm_pub_size_label.setText("尺寸：—")
            self.lkvm_pub_cost_label.setText("耗时：—")
            self.lkvm_pub_shm_label.setText("共享内存：—")
            self.lkvm_pub_note_label.setText("")
        self._lkvm_pub_last_state = ""
        # 主程序正在读本机发布的这一路流（共享内存读端或本机直通）：停发后回退屏幕抓取
        reading_own = (self.capture_source == "lkvm"
                       and hasattr(self, "lkvm_name_edit")
                       and self.lkvm_name_edit.text().strip()
                       == getattr(self, "_lkvm_pub_name", "")
                       and (self._lkvm_reader is not None
                            or bool(getattr(self, "_lkvm_direct_name", ""))))
        if reading_own:
            self._fallback_to_screen()
        if reason:
            self._log_script(f"[LKVM发布] 已停止：{reason}")

    def _tick_camera(self) -> bool:
        """采集卡抓一帧推给预览；读帧失败限频记日志，不重复刷屏。"""
        cap = self.camera_capturer
        if cap is None:
            return False
        try:
            frame = cap.grab()
        except Exception as exc:
            now = time.monotonic()
            if now - self._camera_fail_at > 2.0:
                self._camera_fail_at = now
                self.statusBar().showMessage(f"采集卡读帧失败：{exc}")
                self._log_script(f"[采集卡] 读帧失败：{exc}")
            return False
        self._push_frame(frame)
        return True

    def _on_tick(self) -> None:
        # LKVM 读取端：后台线程已在取帧，这里只把最新帧送进现有预览/识别流程
        if self.capture_source == "lkvm":
            self._tick_lkvm()
        elif self.capture_source == "camera":
            self._tick_camera()
        elif self.capture_source == "window":
            if self.window_capturer is not None and self._tick_window():
                pass
            elif self._window_client is not None:
                pass
            else:
                return
        else:
            if self.region is None or self.capturer is None:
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

    def _sync_zones_to_display(self) -> None:
        """把已算好的子区域重新推给预览组件（图像就绪后可正常夹取/绘制）。"""
        for name, rect in self.zones.items():
            if rect:
                self.display.set_zone(name, rect)

    # ------------------------------------------------------------------ #
    # 模型
    # ------------------------------------------------------------------ #
    def _preselect_model(self) -> None:
        # 优先恢复上次选择的模型；文件已被移动/删除时回退到默认候选
        saved = str(self.capture_config.get("model_path") or "")
        if saved and os.path.isfile(saved):
            self.model_path = saved
            self.model_edit.setText(saved)
            self.model_status.setText(
                f"模型：已选择 {os.path.basename(saved)}（上次使用，首次识别时加载）")
            return
        if saved:
            self._log_script(f"[模型] 上次的模型已不存在：{saved}（改用默认模型）")
        candidates = default_model_candidates()
        if candidates:
            self.model_path = candidates[0]
            self.model_edit.setText(self.model_path)
            self.model_status.setText(f"模型：已选择 {os.path.basename(self.model_path)}（首次识别时加载）")
        else:
            self.model_status.setText(
                "模型：未加载。请点「选择模型…」指定 .pt / .onnx，"
                "或将 yolov8n.pt 放到 outputs/models/ 后点「默认」。"
            )

    def _choose_model(self) -> None:
        dirs = resource_dirs("models")
        start = dirs[0] if dirs else os.getcwd()
        path, _ = QFileDialog.getOpenFileName(
            self, "选择 YOLO 模型", start,
            "模型 (*.pt *.onnx *.engine);;所有文件 (*.*)",
        )
        if not path:
            return
        self.model_path = path
        self.model_edit.setText(path)
        self.model_status.setText(f"模型：已选择 {os.path.basename(path)}（首次识别时加载）")
        self._save_capture_config()

    def _choose_default_model(self) -> None:
        candidates = default_model_candidates()
        if candidates:
            self.model_path = candidates[0]
        else:
            self.model_path = resource("models", "yolov8n.pt")
            os.makedirs(os.path.dirname(self.model_path), exist_ok=True)
        self.model_edit.setText(self.model_path)
        self.model_status.setText(
            f"模型：{os.path.basename(self.model_path)}（若文件不存在，ultralytics 会尝试联网下载）"
        )
        self._save_capture_config()

    # ------------------------------------------------------------------ #
    # 识别
    # ------------------------------------------------------------------ #
    def _detect_now(self) -> None:
        self._request_detect(manual=True)

    def _on_auto_toggled(self, checked: bool) -> None:
        """自动识别开关：开启后立刻识别一帧，之后由预览定时器持续驱动。"""
        if not checked:
            self.statusBar().showMessage("实时识别已关闭，改为按需识别")
            return
        if self.region is None:
            self.statusBar().showMessage("实时识别已开启：框选区域后会自动开始")
            return
        self.statusBar().showMessage("实时识别已开启")
        self._maybe_auto_detect()

    def _maybe_auto_detect(self) -> None:
        if not self.detect_auto_check.isChecked():
            return
        # 最小化/冻结时不做无意义的空转；还原后会由定时器自动恢复
        if self.isMinimized() or self.frozen:
            return
        if self.frame is None or self.region is None:
            return
        self._request_detect(manual=False)

    def _request_detect(self, manual: bool) -> None:
        if self.frame is None:
            if manual:
                QMessageBox.information(
                    self, "没有可识别的画面",
                    "请先在屏幕上框选识别区域。",
                )
            return
        if not self.model_path:
            if manual:
                QMessageBox.information(
                    self, "需要模型",
                    "尚未加载 YOLO 模型。\n\n"
                    "请点击「选择模型…」指定本地 .pt / .onnx 文件，\n"
                    "或把 yolov8n.pt 放到 outputs/models/ 后点击「默认」。\n\n"
                    "界面其它功能（框选、预览、脚本）不受影响。",
                )
            else:
                self.summary_label.setText("实时识别未启动：未加载模型")
            return
        if self._busy:
            return
        now = time.monotonic()
        # 采集卡/LKVM 靠 _busy 自限（推理未完成就丢帧），不再额外压到 detect_fps：
        # 实测推理 ~15ms，原本可达 ~60FPS；detect_fps 只作为屏幕/窗口节拍与下限目标。
        # 手动点按不受任何节流限制。
        self._busy = True
        self._req_id += 1
        self._latest_req = self._req_id
        frame = self.frame
        image_size = [int(frame.shape[1]), int(frame.shape[0])]
        if self.capture_source in ("camera", "lkvm"):
            # 采集卡/LKVM：只裁剪识别区域送检；outer 用整帧，让检测框偏移回整帧坐标
            outer_screen = [0, 0, image_size[0], image_size[1]]
        else:
            rect = self._outer_screen_rect()
            outer_screen = list(rect) if rect else None
        meta = {
            "source": self.capture_source if self.capture_source in ("camera", "lkvm") else "screen",
            "region": outer_screen,
            "outer": outer_screen,
            "image_size": image_size,
            "zone_rects": {},
            "reason": "",
        }
        jobs = self._build_zone_jobs()
        meta["zone_rects"] = {j["zone"]: list(j["rect"]) for j in jobs}
        if not jobs:
            meta["reason"] = "还没有外层画面：不做识别"
            self._log_no_zones_once()
        self._last_submit_at = now
        self.detect_worker.submit(
            self._req_id, self.model_path, jobs,
            DEFAULT_CONF, DEFAULT_IOU, meta,
        )

    def _build_zone_jobs(self) -> list:
        """从当前预览帧里构建分域推理任务。

        - outer：**整块外层区域**送检，同时跑 monster*（前缀匹配）与界面配置的 realme 类别
          （模型里没有 realme 时自动跳过该类，不报错）；
        - outer_zoom：围绕上一帧主角色位置裁剪的 realme 高分辨率放大区（可选），
          只跑 realme 类别，坐标映射回外层画面，脚本侧按 zone 去重；
        - 小地图不再进这里：由 minimap.py 做纯 CV；
        - 任务取自**同一帧** self.frame（同一 tick 抓的外层画面），天然同一时序。
        """
        if self.frame is None or self.region is None:
            return []
        fh, fw = self.frame.shape[:2]
        if self.capture_source in ("camera", "lkvm"):
            # 采集卡/LKVM：只裁剪识别区域送检（默认整帧时与原来完全一致）
            rx, ry, rw, rh = (int(v) for v in self.region)
            rx = max(0, min(rx, max(0, fw - 1)))
            ry = max(0, min(ry, max(0, fh - 1)))
            rw = max(1, min(rw, fw - rx))
            rh = max(1, min(rh, fh - ry))
            crop = np.ascontiguousarray(self.frame[ry:ry + rh, rx:rx + rw])
            jobs = [{
                "zone": "outer",
                "frame": crop,
                "rect": (rx, ry, rw, rh),
                "classes": self._outer_classes(),
                "imgsz": zone_imgsz("outer", rw, rh),
            }]
            zoom = self._build_realme_zoom_job(fh, fw, 0, 0)
        else:
            ox, oy = self._outer_origin_screen()
            jobs = [{
                # outer：整块外层区域推理；imgsz 仍按训练尺度换算（640 × 长边 / 1024）
                "zone": "outer",
                "frame": self.frame,
                "rect": (ox, oy, fw, fh),
                "classes": self._outer_classes(),
                "imgsz": zone_imgsz("outer", fw, fh),
            }]
            zoom = self._build_realme_zoom_job(fh, fw, int(ox), int(oy))
        if zoom is not None:
            jobs.append(zoom)
        return jobs

    def _build_realme_zoom_job(self, fh: int, fw: int, ox: int, oy: int):
        """realme 高分辨率放大区：围绕上一帧主角色框中心裁剪小块单独送检。

        outer 整块送检时主角在整图占比小，低分辨率下容易漏检/置信度低。
        放大区只跑 realme 类别，按接近原生分辨率送检（不按 1024 训练基准缩），
        rect 用屏幕坐标（与 outer 同口径），_infer_jobs 会把结果映射回外层画面。
        上一帧 realme 位置缺失/超过 1s 时不生成（恢复期只有 outer 一块）。
        """
        if not bool(self.key_config.get("realme_zoom_enabled", True)):
            return None
        try:
            scale = float(self.key_config.get("realme_zoom_scale", 3.0) or 3.0)
        except (TypeError, ValueError):
            scale = 3.0
        if scale <= 1.0:
            return None
        # outer 块刚以高置信度稳定检出 realme 时跳过放大区二次推理（每帧少跑
        # 一次完整 model.predict）；outer 漏检/低置信超过宽限期后才启用 zoom 兜底。
        try:
            skip_conf = float(self.key_config.get("realme_zoom_skip_conf", 0.55))
            skip_age = float(self.key_config.get("realme_zoom_skip_age_s", 0.30))
        except (TypeError, ValueError):
            skip_conf, skip_age = 0.55, 0.30
        if skip_conf > 0:
            outer_last = getattr(self, "_realme_outer_last", None)
            if isinstance(outer_last, dict):
                age = time.monotonic() - float(outer_last.get("t") or 0.0)
                if (age <= skip_age
                        and float(outer_last.get("conf") or 0.0) >= skip_conf):
                    return None
        last = getattr(self, "_realme_last", None)
        if not isinstance(last, dict):
            return None
        det = last.get("det")
        if not isinstance(det, dict):
            return None
        if time.monotonic() - float(last.get("t") or 0.0) > 1.0:
            return None
        try:
            x1, y1, x2, y2 = (float(v) for v in det.get("xyxy") or ())
        except (TypeError, ValueError):
            return None
        bw, bh = max(1.0, x2 - x1), max(1.0, y2 - y1)
        side = min(480.0, max(96.0, max(bw, bh) * scale))
        cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
        rx = min(max(cx - side / 2.0, 0.0), max(0.0, fw - side))
        ry = min(max(cy - side / 2.0, 0.0), max(0.0, fh - side))
        rx, ry = int(rx), int(ry)
        rw = min(int(side), fw - rx)
        rh = min(int(side), fh - ry)
        if rw < 16 or rh < 16 or rx < 0 or ry < 0:
            return None
        crop = np.ascontiguousarray(self.frame[ry:ry + rh, rx:rx + rw])
        realme = str(self.realme_class or "realme").strip().rstrip("*")
        # 放大区按接近原生分辨率送检，放大才有意义；上限 640 与模型训练一致
        imgsz = max(96, min(640, ((max(rw, rh) + 31) // 32) * 32))
        return {
            "zone": "outer_zoom",
            "frame": crop,
            "rect": (ox + rx, oy + ry, rw, rh),
            "classes": (f"{realme}*",),
            "imgsz": imgsz,
        }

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

    def _on_model_loaded(self, path: str) -> None:
        self.model_status.setText(
            f"模型：已加载 {os.path.basename(path)} · 设备 {self._infer_device_label()}")

    def _final_realme_display_det(self):
        """读取挂机脚本最终采用的主角色框；过期或无效时不显示。"""
        path = os.path.join(app_dir(), "realme_final_selection.json")
        try:
            age = time.time() - os.path.getmtime(path)
            if age > 0.8 or age < -2.0:
                return None
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            box = data.get("xyxy")
            if not isinstance(box, (list, tuple)) or len(box) != 4:
                return None
            x1, y1, x2, y2 = (float(v) for v in box)
            if x2 - x1 < 2.0 or y2 - y1 < 2.0:
                return None
            fac = str(data.get("facing") or "").strip().lower()
            return {
                "cls_id": -100, "name": "主角色",
                "conf": float(data.get("conf") or 0.0),
                "xyxy": (x1, y1, x2, y2), "zone": "final",
                "display_label": "主角色", "color": "#00ff88",
                # 脚本实际攻击朝向（硬件按键/朝向仲裁），预览攻击范围直接跟随
                "facing": fac if fac in ("left", "right", "middle") else None,
            }
        except (OSError, ValueError, TypeError, KeyError):
            return None

    def _on_detected(self, req_id: int, detections: list, speed: dict) -> None:
        if req_id != self._latest_req:
            return
        # 区域已被清除后到达的旧结果：不要画到空白预览，也不要留在脚本通道里
        if self.region is None:
            publish_empty("区域已清除，丢弃迟到的识别结果")
            return
        payload = [
            {
                "cls_id": d.cls_id, "name": d.name, "conf": d.conf,
                # 分域结果已换算回外层预览图的局部坐标
                "xyxy": d.display_xyxy or d.xyxy,
                "zone": d.zone,
            }
            for d in detections
        ]
        now = time.monotonic()
        hold_ms = int(self.key_config.get("preview_hold_ms", 250))
        rname = str(self.key_config.get("realme_class", "realme")).lower().rstrip("*")
        final_realme = self._final_realme_display_det()
        # 脚本回显了最终主角色框时才隐藏原始 realme YOLO 框；回显缺失/过期时
        # 保留原始框，保证脚本开启的全过程都能在预览上看到主角色。
        for d in payload:
            if str(d.get("name", "")).lower().startswith(rname):
                d["hidden"] = final_realme is not None
        # realme 放大区（outer_zoom）优先：与 zoom 框高度重叠的 outer realme 框
        # 隐藏，预览只显示更高分辨率的 zoom 框（脚本侧 _outer_class_dets 同样去重）。
        zoom_reals = [d for d in payload
                      if str(d.get("zone")) == "outer_zoom"
                      and str(d.get("name", "")).lower().startswith(rname)]
        if zoom_reals:
            for d in payload:
                if (str(d.get("name", "")).lower().startswith(rname)
                        and str(d.get("zone")) != "outer_zoom"
                        and any(_rect_iou(d["xyxy"], z["xyxy"]) > 0.25
                                for z in zoom_reals)):
                    d["hidden"] = True
        # 前缀匹配：模型把主角色拆成 realme_l/r/m 后仍能统计（旧模型只有 realme）
        reals = [d for d in payload
                 if str(d.get("name", "")).lower().startswith(rname)]
        # 记录 outer 块（非放大区）最近一次 realme 高置信命中，供 zoom 跳过判定
        outer_reals = [d for d in reals
                       if str(d.get("zone") or "") != "outer_zoom"]
        if outer_reals:
            ob = max(outer_reals, key=lambda d: float(d.get("conf") or 0.0))
            self._realme_outer_last = {
                "conf": float(ob.get("conf") or 0.0), "t": now}
        self._realme_total += 1
        hold_add = None
        if reals:
            best = max(reals, key=lambda d: float(d.get("conf") or 0.0))
            self._realme_last = {"det": dict(best), "t": now}
            self._realme_seen += 1
            conf = float(best.get("conf") or 0.0)
            self._realme_conf_sum += conf
            self._realme_conf_min = min(self._realme_conf_min, conf)
            self._realme_conf_max = max(self._realme_conf_max, conf)
            if conf < 0.35:
                self._realme_low += 1
            x1, y1, x2, y2 = (float(v) for v in best["xyxy"])
            cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
            if self._realme_center is not None:
                jx, jy = self._realme_jitter
                self._realme_jitter = (
                    max(jx, abs(cx - self._realme_center[0])),
                    max(jy, abs(cy - self._realme_center[1])))
            self._realme_center = (cx, cy)
            self._realme_miss_run = 0
            # 贴边提示：识别区域裁得紧时，realme 跨边界会时有时无
            rh = float(self.region[3]) if self.region else 0.0
            if rh > 0 and (y1 <= 2.0 or y2 >= rh - 2.0):
                if now - self._realme_edge_log_at >= 5.0:
                    self._realme_edge_log_at = now
                    side = "上" if y1 <= 2.0 else "下"
                    self._log_script(
                        f"[预览] realme 框贴住识别区域{side}边缘"
                        f"（y1={y1:.0f}, y2={y2:.0f}, 区域高={rh:.0f}）；"
                        "如频繁丢失请扩大识别区域")
        else:
            self._realme_miss_run += 1
            self._realme_miss_max = max(self._realme_miss_max,
                                        self._realme_miss_run)
            last = self._realme_last
            if (hold_ms > 0 and last is not None
                    and (now - last["t"]) * 1000.0 <= hold_ms):
                hold_add = dict(last["det"])
                hold_add["held"] = True
                self._realme_hold_n += 1
                if now - self._realme_hold_log_at >= 2.0:
                    self._realme_hold_log_at = now
                    self._log_script(
                        f"[预览] realme 本帧未检出，短时保持上一次框"
                        f"（{int((now - last['t']) * 1000)}ms ≤ {hold_ms}ms）")
        show_payload = payload + [hold_add] if hold_add is not None else list(payload)
        if final_realme is not None:
            show_payload.append(final_realme)
        self.display.set_detections(show_payload)
        # _last_payload 也包含 hold_add（realme 短时保持框），
        # 这样 _refresh_patrol_overlay 在 realme 未检出的短暂窗口还能画寻怪范围
        if hold_add is not None:
            self._last_payload = list(payload) + [hold_add]
        else:
            self._last_payload = list(payload)
        self._refresh_attack_overlay()
        self._refresh_patrol_overlay()
        # 10 秒统计：检出比例 / 置信度 / 中心跳幅 / 最大连续丢帧
        if now - self._realme_stat_at >= 10.0:
            total = self._realme_total
            ratio = (self._realme_seen / total * 100.0) if total else 0.0
            if self._realme_seen:
                cmin = self._realme_conf_min
                avg = self._realme_conf_sum / self._realme_seen
                cmax = self._realme_conf_max
            else:
                cmin = avg = cmax = 0.0
            self._log_script(
                f"[预览] realme 10s 统计：检出 {self._realme_seen}/{total}"
                f"（{ratio:.0f}%），conf min/avg/max="
                f"{cmin:.2f}/{avg:.2f}/{cmax:.2f}，"
                f"低置信(<0.35)={self._realme_low} 次，"
                f"中心最大跳幅 dx={self._realme_jitter[0]:.1f}px "
                f"dy={self._realme_jitter[1]:.1f}px，"
                f"最大连续丢帧={self._realme_miss_max}，"
                f"短时保持={self._realme_hold_n} 次（hold={hold_ms}ms）")
            self._realme_stat_at = now
            self._realme_total = 0
            self._realme_seen = 0
            self._realme_conf_sum = 0.0
            self._realme_conf_min = 1.0
            self._realme_conf_max = 0.0
            self._realme_low = 0
            self._realme_jitter = (0.0, 0.0)
            self._realme_miss_max = 0
            self._realme_hold_n = 0
        stats = summarize(detections)
        # 统计表刷新限到 ~4Hz：60FPS 下每帧重建表格会长期占用主线程。
        if now - getattr(self, "_stats_fill_at", 0.0) >= 0.25:
            self._stats_fill_at = now
            self._fill_stats(stats, len(detections), speed)
        self._record_detect_fps(speed)

    def _record_detect_fps(self, speed: dict) -> None:
        """10 秒窗口统计实际识别 FPS；每 ≥10s 输出一条瓶颈结论。"""
        now = time.monotonic()
        win = self._fps_win
        win.append(now)
        cutoff = now - 10.0
        while win and win[0] < cutoff:
            win.pop(0)
        # 启动宽限：模型懒加载 + 首帧冷启动可能占满 5~6 秒，
        # 这段窗口不参与 FPS 结论，避免误报“推理跟不上”。
        if now - self._fps_start_at < 15.0:
            return
        if now - self._fps_log_at < 10.0:
            return
        self._fps_log_at = now
        cfg = self._detect_fps()
        if len(win) >= 2 and win[-1] > win[0]:
            actual = (len(win) - 1) / (win[-1] - win[0])
        else:
            actual = 0.0
        try:
            infer = float(speed.get("infer_ms", 0.0) or 0.0)
        except (TypeError, ValueError):
            infer = 0.0
        line = (f"[识别] 实际 {actual:.1f} FPS（目标≥{cfg}，"
                f"推理 {infer:.1f}ms）")
        if actual < cfg * 0.8:
            line += "，推理跟不上（瓶颈=GPU/模型）"
        self._log_script(line)

    def _refresh_attack_overlay(self) -> None:
        """按 realme 框 + 实时朝向 + 上/下/前方像素，在预览图上画攻击范围。

        朝向优先取脚本回显的最终主角色框（realme_final_selection.json 的
        facing，即脚本攻击判定实际使用的朝向）；回显缺失时才退回模型类名
        后缀（realme_l/r/m）→ key_config 映射。
        群攻开启时为左右对称矩形（AOE 本身不跟随朝向）。
        """
        rng = self._attack_range
        up = float(rng.get("up", 0))
        down = float(rng.get("down", 0))
        forward = float(rng.get("forward", 0))
        behind = 40.0
        # 群攻开启时：横向对称覆盖
        grp_on = bool(getattr(self, "group_attack_check", None)
                      and self.group_attack_check.isChecked())
        if grp_on and hasattr(self, "group_range_spin"):
            lateral = float(self.group_range_spin.value())
        else:
            lateral = None

        rects = []
        name = str(self.realme_class or "realme").lower().rstrip("*")

        def _append(cx: float, cy: float, facing: str) -> None:
            if lateral is not None:
                # 群攻 AOE：中心左右对称
                rects.append((cx - lateral, cy - up,
                              max(1.0, 2 * lateral), max(1.0, up + down)))
            elif facing == "left":
                rects.append((cx - forward, cy - up,
                              max(1.0, forward + behind),
                              max(1.0, up + down)))
            else:  # right / default
                rects.append((cx - behind, cy - up,
                              max(1.0, forward + behind),
                              max(1.0, up + down)))

        def _facing_for_det(det_name: str) -> str:
            """从 det 名字里推断朝向（'left' / 'right' / 默认朝右）。"""
            # 只认最后一个下划线后的后缀（与脚本一致，允许 l1 / r2 这类写法）
            _head, sep, tail = det_name.rpartition("_")
            if not sep or not tail or tail[0] not in ("l", "m", "r"):
                return "right"  # 无后缀或未知后缀 → 默认朝右
            cfg_key = "realme_facing_" + tail[0]
            cfg_val = str(self.key_config.get(cfg_key, "none") or "none").strip().lower()
            if cfg_val in ("left", "right"):
                return cfg_val
            # middle / none / 未知 → 默认朝右
            return "right"

        # 首选：脚本最终主角色框 + 脚本攻击朝向，保证预览与实际攻击同向
        final = self._final_realme_display_det()
        if final is not None:
            fx1, fy1, fx2, fy2 = (float(v) for v in final["xyxy"])
            fac = str(final.get("facing") or "")
            if fac not in ("left", "right"):
                # 脚本本帧没给出朝向：退回离最终框最近的 realme det 后缀映射
                best = None
                best_d = None
                fcx, fcy = (fx1 + fx2) / 2.0, (fy1 + fy2) / 2.0
                for det in getattr(self, "_last_payload", ()):
                    det_name = str(det.get("name", "")).lower()
                    if not det_name.startswith(name):
                        continue
                    dx1, dy1, dx2, dy2 = (float(v) for v in det.get("xyxy", (0, 0, 0, 0)))
                    d = (abs((dx1 + dx2) / 2.0 - fcx) + abs((dy1 + dy2) / 2.0 - fcy))
                    if best_d is None or d < best_d:
                        best_d = d
                        best = det_name
                fac = _facing_for_det(best) if best else "right"
            _append((fx1 + fx2) / 2.0, (fy1 + fy2) / 2.0, fac)
            self.display.set_attack_rects(rects)
            return

        for det in getattr(self, "_last_payload", ()):
            det_name = str(det.get("name", "")).lower()
            if not det_name.startswith(name):
                continue
            x1, y1, x2, y2 = det.get("xyxy", (0, 0, 0, 0))
            _append((x1 + x2) / 2.0, (y1 + y2) / 2.0, _facing_for_det(det_name))
        self.display.set_attack_rects(rects)

    def _refresh_patrol_overlay(self) -> None:
        """以 realme 当前位置为中心画蓝色长方形（长宽=寻怪范围）。

        与攻击范围完全分开，走独立的 set_patrol_rects；
        全图巡路（patrol）模式不使用寻怪范围框，直接隐藏避免遮挡画面。
        坐标与外层预览里的 realme 框同一层（1:1 屏幕像素）。
        """
        try:
            if (hasattr(self, "mode_combo")
                    and str(self.mode_combo.currentData() or "") == "patrol"):
                self.display.set_patrol_rects([])
                return
        except Exception:
            pass
        if not hasattr(self, "patrol_range_w_spin") \
                or not hasattr(self, "patrol_range_h_spin"):
            self.display.set_patrol_rects([])
            return
        width = float(self.patrol_range_w_spin.value())
        height = float(self.patrol_range_h_spin.value())
        if width <= 0 or height <= 0:
            self.display.set_patrol_rects([])
            return
        rects = []

        def _append(cx: float, cy: float) -> None:
            rects.append((cx - width / 2.0, cy - height / 2.0, width, height))

        # 首选脚本回显的最终主角色框中心（与预览主角色框/攻击范围同源）
        final = self._final_realme_display_det()
        if final is not None:
            fx1, fy1, fx2, fy2 = (float(v) for v in final["xyxy"])
            _append((fx1 + fx2) / 2.0, (fy1 + fy2) / 2.0)
            self.display.set_patrol_rects(rects)
            return

        name = str(self.realme_class or "realme").lower().rstrip("*")
        for det in getattr(self, "_last_payload", ()):
            if not str(det.get("name", "")).lower().startswith(name):
                continue
            x1, y1, x2, y2 = (float(v) for v in det.get("xyxy", (0, 0, 0, 0)))
            _append((x1 + x2) / 2.0, (y1 + y2) / 2.0)
        self.display.set_patrol_rects(rects)

    def _on_detect_failed(self, message: str) -> None:
        self._clear_stats()
        first_line = message.splitlines()[0] if message else "识别失败"
        self.summary_label.setText(f"识别失败：{first_line}")
        self.statusBar().showMessage(first_line)
        # 同一错误只弹一次窗，避免自动识别时反复打扰
        if message in self._shown_errors:
            return
        self._shown_errors.add(message)
        self.detect_auto_check.setChecked(False)
        QMessageBox.warning(self, "识别不可用", message)

    def _fill_stats(self, stats: list, total: int, speed: dict) -> None:
        self.stats_table.setRowCount(len(stats))
        for row, item in enumerate(stats):
            color = class_color(item["cls_id"])
            name_item = QTableWidgetItem(item["name"])
            name_item.setForeground(color)
            font = QFont()
            font.setBold(True)
            name_item.setFont(font)
            self.stats_table.setItem(row, 0, name_item)
            self.stats_table.setItem(row, 1, QTableWidgetItem(str(item["count"])))
            self.stats_table.setItem(row, 2, QTableWidgetItem(f"{item['max_conf']:.3f}"))
        self.stats_table.resizeColumnsToContents()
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
        self.stats_table.setRowCount(0)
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

    def _regions_locked(self) -> bool:
        """挂机脚本运行中或键盘转发启用时，识别区与小地图不允许再改动。"""
        running = bool(getattr(self, "script_runner", None)
                       and self.script_runner.running)
        forwarding = bool(getattr(self, "forward_check", None)
                          and self.forward_check.isChecked())
        return running or forwarding

    def _update_region_edit_lock(self) -> None:
        """按 挂机运行 / 键盘转发 状态锁定或解锁识别区与小地图编辑。"""
        if not hasattr(self, "display"):
            return
        locked = self._regions_locked()
        self.display.set_region_edit_enabled(not locked)
        for name in ("btn_select", "draw_target_combo", "btn_cam_full",
                     "cam_x_spin", "cam_y_spin", "cam_w_spin", "cam_h_spin"):
            w = getattr(self, name, None)
            if w is not None:
                w.setEnabled(not locked)
        if locked and not getattr(self, "_region_lock_logged", False):
            self._region_lock_logged = True
            self._log_script("[区域] 挂机/键盘转发中：识别区与小地图已锁定，停止后才能修改")
        elif not locked and getattr(self, "_region_lock_logged", False):
            self._region_lock_logged = False
            self._log_script("[区域] 已停止挂机/转发：识别区与小地图恢复可编辑")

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

    def _set_auto_check(self, checked: bool) -> None:
        """程序化同步「开始挂机」勾选，不反向触发启停。"""
        if not hasattr(self, "auto_check"):
            return
        self._auto_sync = True
        try:
            self.auto_check.setChecked(bool(checked))
        finally:
            self._auto_sync = False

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

    def _prepare_link(self) -> None:
        """「运行」= 只做链路准备：启动桥接监听 + 主程序执行插件指令。

        不启动挂机脚本、不触发识别；串口只在真正收到 move_px/click 时才懒打开。
        转发归属切到主程序，脚本运行时会再切回脚本。
        """
        self._stop_all_active = False     # 用户重新开始：允许转发回调恢复
        # 转发前提：鼠标输出总开关必须开启；未勾选时自动勾上并记录
        if hasattr(self, "ugp1_mouse_output_check") \
                and not self.ugp1_mouse_output_check.isChecked():
            self.ugp1_mouse_output_check.setChecked(True)
            self._log_script("[链路] 已自动勾选「鼠标输出」以执行插件指令")
        self._auto_connect_ugp1()
        if hasattr(self, "ugp1"):
            self.ugp1.set_mouse_forward(True)
        self._log_script(
            "[链路] 已准备：桥接监听中，插件 move_px/click 由主程序执行（脚本未运行）")

    def _run_link(self) -> None:
        """点「运行」：只准备链路，不启动脚本、不做识别。"""
        self._prepare_link()
        self.statusBar().showMessage(
            "链路已准备：插件指令由主程序执行；勾选「开始挂机」才启动脚本")

    def _resume_main_forward(self) -> None:
        """脚本停止/退出后：把转发交回主程序（若桥接仍在监听/连接）。

        「停止」按钮与 F12 共用同一条彻底停止路径，都会把 _stop_all_active 置位，
        此时不恢复转发。
        """
        if getattr(self, "_stop_all_active", False):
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

    def _forward_client_rect(self, hwnd: int):
        if not hwnd:
            return None
        try:
            return window_client_rect(int(hwnd))
        except Exception:
            return None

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
        self._prepare_link()
        # 转发交给脚本：先关主程序转发，再主动释放串口，避免与脚本抢 COM 口
        if hasattr(self, "ugp1"):
            self.ugp1.set_mouse_forward(False)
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
    # 脚本桥接（TCP NDJSON 服务）
    # ------------------------------------------------------------------ #
    def _set_ugp1_status(self, text: str) -> None:
        self.ugp1_status_label.setText(f"状态：{text}")

    def _update_ugp1_buttons(self) -> None:
        listening = bool(self.ugp1.running)
        self.btn_ugp1_listen.setEnabled(not listening)
        self.btn_ugp1_stop.setEnabled(listening)

    def _stop_ugp1_if_active(self, reason: str) -> None:
        if self.ugp1.running or self.ugp1.state != "disconnected":
            self._ugp1_mute_notify = True     # 停止脚本 / F12 是主动停止
            try:
                self.ugp1.stop(reason)
            finally:
                self._ugp1_mute_notify = False
            self._update_ugp1_buttons()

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

    def _bridge_esc_region(self):
        """ESC 后点击的安全落点区：识别区 ∩ 目标窗口客户区（桌面绝对坐标）。

        与脚本侧 _ptr_region 口径一致：识别区屏幕坐标直接用，camera/lkvm 帧
        坐标按 frame_size 换算；两种候选都取不到时退回客户区内缩。
        """
        rect = self._bridge_target_rect()
        if rect is None:
            return None
        try:
            left, top, width, height = (float(v) for v in rect[:4])
            margin = float(self.key_config.get(
                "bridge_esc_click_region_margin_px", 8.0))
        except (TypeError, ValueError):
            return None
        cl, ct = left + margin, top + margin
        cr, cb = left + width - margin, top + height - margin
        if cr <= cl or cb <= ct:
            cl, ct, cr, cb = left + 1, top + 1, left + width - 1, top + height - 1
        region = [cl, ct, cr, cb]
        try:
            raw = self._outer_screen_rect()
            if raw is not None and len(raw) >= 4:
                rx, ry, rw, rh = (float(v) for v in raw[:4])
                if rw > 4 and rh > 4:
                    cands = [(rx, ry, rx + rw, ry + rh)]      # 屏幕坐标口径
                    fs = getattr(self.ugp1, "_frame_size_cache", None)
                    if fs:
                        try:
                            fw, fh = float(fs[0]), float(fs[1])
                            if fw > 1 and fh > 1:
                                # 帧坐标口径：按画面尺寸换算到客户区
                                cands.append((left + rx * width / fw,
                                              top + ry * height / fh,
                                              left + (rx + rw) * width / fw,
                                              top + (ry + rh) * height / fh))
                        except (TypeError, ValueError):
                            pass
                    for box in cands:
                        x1, y1 = max(box[0], cl), max(box[1], ct)
                        x2, y2 = min(box[2], cr), min(box[3], cb)
                        if x2 - x1 > 12 and y2 - y1 > 12:
                            region = [x1, y1, x2, y2]
                            break
        except Exception:
            pass
        return region

    def _connect_ugp1(self) -> None:
        if self.ugp1.running:
            return
        self._save_key_config_now()
        self.ugp1.set_gain(self.ugp1_gain_spin.value(), log=False)
        host = self.ugp1_host_edit.text().strip() or BRIDGE_DEFAULT_HOST
        port = int(self.ugp1_port_spin.value())
        self._ugp1_mute_notify = True         # 重启监听内部的 stop 不是断线
        try:
            ok = self.ugp1.start(host, port)
        finally:
            self._ugp1_mute_notify = False
        if ok:
            self._log_script(
                f"[桥接] 开始监听 {host}:{port}；"
                "OBS 插件 Script Bridge Host/Port 指到这里即可")
        self._update_ugp1_buttons()

    def _auto_connect_ugp1(self) -> None:
        """运行脚本时自动开始监听：复用「启动监听」按钮的同一套逻辑。

        已在监听时跳过；任何异常只记日志，绝不阻断脚本启动。
        """
        if self.ugp1.running:
            self._log_script("[桥接] 自动监听：已在监听，跳过重复启动")
            return
        try:
            self._connect_ugp1()
        except Exception as exc:
            self._log_script(
                f"[桥接] 自动监听失败：{type(exc).__name__}: {exc}（不影响脚本启动）")

    def _disconnect_ugp1(self) -> None:
        self._ugp1_mute_notify = True         # 手动停止不发企业微信
        try:
            self.ugp1.stop("手动停止监听")
        finally:
            self._ugp1_mute_notify = False
        self._update_ugp1_buttons()

    def _on_ugp1_port_changed(self, _value: int) -> None:
        """端口改动立即落盘；正在监听时按新端口重启一次。"""
        self._save_key_config_now()
        if self.ugp1.running:
            self._log_script("[桥接] 端口已修改，按新端口重启监听")
            self._disconnect_ugp1()
            self._connect_ugp1()

    def _on_ugp1_gain_changed(self, value: float) -> None:
        if hasattr(self, "ugp1"):
            self.ugp1.set_gain(float(value), log=False)
        self._save_key_config_now()

    def _on_ugp1_mouse_output_changed(self, checked: bool) -> None:
        """鼠标输出开关：立即作用于桥接（运行中生效）并落盘。"""
        if hasattr(self, "ugp1"):
            self.ugp1.set_mouse_output(bool(checked))
        self._save_key_config_now()

    def _reset_ugp1_cursor(self) -> None:
        if hasattr(self, "ugp1"):
            self.ugp1.reset_cursor_model("手动重置")

    def _on_ugp1_status(self, state: str, detail: str) -> None:
        label = {"listening": "监听中", "connecting": "握手中",
                 "connected": "已连接",
                 "disconnected": "已断开"}.get(state, state)
        self._set_ugp1_status(f"{label} — {detail}")
        # 桥接一旦开始监听/接入，就会向目标窗口注入 move/click，先停手动转发
        if (state in ("listening", "connecting", "connected")
                and getattr(self, "manual_forwarder", None) is not None
                and self.manual_forwarder.running):
            self._stop_forward("脚本桥接监听")
        self._update_script_buttons()
        if state != "connected":
            self._clear_um_cursor()   # 未连接：丢掉最近坐标并清掉预览红点
            self._set_um_fps_boost(False, "断开")   # UM 断开视为结束，回落到默认帧率
        self._update_ugp1_buttons()
        self._handle_ugp1_notify_state(state, detail)

    # ---- UGP1 断线提醒（企业微信） ---- #
    def _handle_ugp1_notify_state(self, state: str, detail: str) -> None:
        """只在“连过之后又断开且持续 3s 未恢复”时提醒，避免自动重连抖动刷屏。"""
        if state == "connected":
            was_alerted = self._ugp1_alert_sent
            self._ugp1_down_timer.stop()
            self._ugp1_alert_pending = False
            self._ugp1_alert_sent = False
            self._ugp1_was_connected = True
            if was_alerted:
                self._notify_ugp1_async("OBS 脚本桥接已恢复", "[桥接恢复]")
            return
        if state != "disconnected":
            return                    # connecting：重连中，不改变上面的判定
        if self._ugp1_mute_notify:
            # 手动断开 / 停止脚本 / F12 / 关窗 / start 内部重连：主动停止，不提醒
            self._ugp1_down_timer.stop()
            self._ugp1_alert_pending = False
            self._ugp1_alert_sent = False
            self._ugp1_was_connected = False
            return
        if not self._ugp1_was_connected:
            return                    # 从未连上过：初次连接失败不提醒
        self._ugp1_was_connected = False
        self._ugp1_alert_pending = True
        self._ugp1_down_detail = str(detail or "")
        self._ugp1_down_timer.start(UGP1_DOWN_DEBOUNCE_MS)

    def _on_ugp1_down_timeout(self) -> None:
        """断开已持续 3s：仍然没连上才发一条；60s 内不重复发。"""
        if not self._ugp1_alert_pending:
            return
        self._ugp1_alert_pending = False
        if self.ugp1.state == "connected":
            return
        now = time.monotonic()
        if now - self._ugp1_last_alert_at < UGP1_ALERT_COOLDOWN_S:
            self._log_script("[UGP1] 断线已持续 3s，但距上次提醒不足 60s，本次不重复发送")
            return
        self._ugp1_last_alert_at = now
        self._ugp1_alert_sent = True
        detail = f"（{self._ugp1_down_detail}）" if self._ugp1_down_detail else ""
        self._notify_ugp1_async(f"OBS 脚本桥接已断开{detail}", "[桥接]")

    def _notify_ugp1_async(self, text: str, tag: str) -> None:
        """企业微信发送丢到守护线程，HTTP 超时不阻塞界面。"""
        notifier = self.notifier

        def _run() -> None:
            try:
                notifier.send(text, timeout=8.0)
                self.ugp1_notify_log.emit(f"{tag} 企业微信已发送：{text}")
            except Exception as exc:  # noqa: BLE001 - 发送失败只记日志
                self.ugp1_notify_log.emit(
                    f"{tag} 企业微信发送失败（只记日志，不重试）：{exc}")

        threading.Thread(target=_run, daemon=True, name="ugp1-notify").start()

    def _on_ugp1_frame(self, view: dict) -> None:
        def _fmt(value):
            return "—" if value is None else str(value)
        self.ugp1_frame_label.setText(
            "最近一帧：running={} in_minigame={} game={} phase={} "
            "action={} action_id={} seq={} type=0x{:02X}".format(
                _fmt(view.get("running")), _fmt(view.get("in_minigame")),
                _fmt(view.get("game_type")), _fmt(view.get("phase")),
                _fmt(view.get("action")), _fmt(view.get("action_id")),
                _fmt(view.get("seq")), int(view.get("msg_type") or 0)))
        # UM 消息驱动的帧率提升：活动期间最高 60fps，结束回 30fps
        self._update_um_fps_boost(view)
        # 鼠标位置标红：只更新「最近一次有效坐标」，本帧没有坐标（心跳 /
        # 无目标帧）时保留旧值，由 TTL 或断线负责清除。
        self._ingest_um_screen_point(view.get("screen_point"))
        self._ingest_shapes_traj(view)

    def _set_um_fps_boost(self, active: bool, reason: str = "") -> None:
        active = bool(active)
        was = bool(getattr(self, "_um_fps_boost", False))
        if active == was:
            return
        self._um_fps_boost = active
        target = LKVM_PUB_FPS_MAX if active else LKVM_PUB_FPS_DEFAULT
        self._log_script(
            f"[LKVM发布] UM {reason or ('消息到达' if active else '结束')}："
            f"发布帧率目标 → {target} fps")

    def _update_um_fps_boost(self, view: dict) -> None:
        """收到 UM 消息：活动期（running && in_minigame 或 MOVE/CLICK）升最高帧率；
        结束时（状态帧变为非活动/断线/超时）回落到默认 30fps。"""
        self._um_last_frame_at = time.monotonic()
        action = str(view.get("action") or "").strip().upper()
        active = bool(view.get("running") and view.get("in_minigame")) \
            or action in ("MOVE", "CLICK")
        if active:
            self._set_um_fps_boost(True, "消息到达")
        else:
            self._set_um_fps_boost(False, "结束")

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

    def _refresh_um_cursor(self) -> None:
        """按最近一次坐标刷新红点；过期 / 未连接 / 区域外都不画。"""
        display = getattr(self, "display", None)
        if display is None:
            return
        point = self._um_cursor_screen
        if point is None or not self._um_cursor_at or \
                time.monotonic() - self._um_cursor_at > UM_CURSOR_TTL_S:
            display.set_um_cursor(None)
            return
        display.set_um_cursor(
            um_screen_point_to_image(point, self._outer_screen_rect()))

    def _refresh_pointer_trail(self) -> None:
        """把脚本实际鼠标轨迹 pointer_trail.json 画到识别区（痕迹线主来源）。

        脚本每 60ms 节流写盘（屏幕坐标：从键鼠转发结束位置/上次落点起，经 OBS
        跟随全部实际移动，直到 OBS 结束后 ESC+随机移动点击）。文件新鲜才采用；
        转成预览图像像素后直接 set_trajectory（_traj_points 同步为该路径）；
        文件过期（脚本停了/不动了）不清线，保留最后轨迹直到下一局重置。
        """
        display = getattr(self, "display", None)
        if display is None:
            return
        try:
            path = os.path.join(app_dir(), "pointer_trail.json")
            with open(path, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
            ts = float(payload.get("ts") or 0.0)
            raw = payload.get("points") or []
        except (OSError, ValueError, TypeError):
            return
        if time.time() - ts > 2.0 or not raw:
            return
        outer = self._outer_screen_rect()
        if outer is None:
            return
        pts = []
        for p in raw:
            try:
                img = um_screen_point_to_image((float(p[0]), float(p[1])), outer)
            except (TypeError, ValueError, IndexError):
                img = None
            if img is not None:
                pts.append((float(img[0]), float(img[1])))
        if not pts:
            return
        self._ptr_trail_seen_at = time.monotonic()
        if pts != self._traj_points:
            self._traj_points = pts
            display.set_trajectory(pts)

    def _ptr_trail_fresh(self) -> bool:
        """脚本实际轨迹是否正在刷新（新鲜期内由它主导痕迹线，不混入目标点）。"""
        return (time.monotonic()
                - float(getattr(self, "_ptr_trail_seen_at", 0.0) or 0.0)) < 1.5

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
        except Exception as exc:  # noqa: BLE001 - 停止流程不因补发失败中断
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
                try:
                    self._force_release_input(reason, close_after=False)  # 只补发
                except Exception as exc:  # noqa: BLE001 - 停止流程不因补发失败中断
                    self._log_script(
                        f"[释放] {reason}：后台补发异常：{type(exc).__name__}: {exc}")
            # 全部补发做完，最后只关一次串口（停止/急停 close_after=True）
            if close_when_done:
                try:
                    self.core.close_serial("停止流程：补发完成后关闭")
                except Exception as exc:  # noqa: BLE001
                    self._log_script(
                        f"[释放] 关闭串口失败：{type(exc).__name__}: {exc}")
            with self._release_lock:
                if self._release_req is None:
                    self._release_thread = None
                    return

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

    def _on_panic(self, source: str = "F12") -> None:
        """F12 急停与「停止」按钮共用的唯一停止路径。

        source 只影响日志/状态栏措辞；终止脚本、断 UGP1、补发零状态帧、
        关串口、复位勾选与按钮这些动作完全一致。
        """
        is_panic = (source == "F12")
        tag = "急停" if is_panic else "停止"
        reason = "F12 急停" if is_panic else "停止按钮（与 F12 同路径）"
        # 先置位：禁止脚本停止回调恢复 UM 转发，避免和下面的释放/关串口抢串口
        self._stop_all_active = True
        self._stop_forward(reason)
        self._stop_ugp1_if_active(reason)
        if self.script_runner.running:
            t0 = time.perf_counter()
            self.script_runner.stop(wait=0)
            elapsed = (time.perf_counter() - t0) * 1000
            self._log_script(
                f"[{tag}] {source} 触发，脚本进程已强制终止并补发键位/鼠标释放"
                f"（{elapsed:.0f} ms）")
            self.statusBar().showMessage(
                "急停已触发" if is_panic else "已停止（与 F12 同一路径）")
        else:
            self._log_script(f"[{tag}] {source} 按下（当前没有脚本在运行）")
        self._set_auto_check(False)
        # 彻底断链：禁止脚本停止回调恢复转发，并在后台补发一轮零状态并关串口
        self._release_input_later(reason, close_after=True, delay_ms=350)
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
                     "安全区", "离区提醒"):
                return "识别画面"
        return "其他"

    def _on_log_filter_changed(self, index: int) -> None:
        """切换「日志模块」下拉：清屏并按当前缓冲重放该模块的行。"""
        name = str(self.log_filter_combo.currentText() or "")
        self._log_module_filter = "" if index <= 0 or name == "全部" else name
        try:
            self.log_view.clear()
        except Exception:
            pass
        for line in list(getattr(self, "_log_buffer", ())):
            if not self._log_module_filter or self._log_module_of(line) == self._log_module_filter:
                try:
                    self.log_view.appendPlainText(line)
                except Exception:
                    pass

    def _append_log(self, line: str) -> None:
        if not hasattr(self, "log_view"):
            return
        mod = self._log_module_of(line)
        try:
            self._log_buffer.append(line)
        except Exception:
            pass
        if not getattr(self, "_log_module_filter", "") or self._log_module_filter == mod:
            try:
                self.log_view.appendPlainText(line)
            except Exception:
                pass
        # 同步落盘，便于排查（界面看不到日志框时也能取到）
        path = getattr(self, "_log_file", "")
        if path:
            try:
                with open(path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except Exception:
                pass
        # 按模块单独落盘（logs/modules/*.log）
        mpath = getattr(self, "_log_files", {}).get(mod, "")
        if mpath:
            try:
                with open(mpath, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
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

    def dropEvent(self, event) -> None:  # noqa: N802
        for url in event.mimeData().urls():
            path = url.toLocalFile()
            if path.lower().endswith(".py"):
                self._set_script(path)
                return
        self.statusBar().showMessage("不支持的文件类型（只支持 .py 脚本）")

    # ------------------------------------------------------------------ #
    def _refresh_status(self) -> None:
        parts = ["设备：CPU"]
        if self.monitor.running:
            parts.append(f"键鼠监听：正常（{self.monitor.start_key.upper()} 启动 / "
                         f"{self.monitor.panic_key.upper()} 急停）")
        else:
            parts.append(f"键鼠监听：不可用（{self.monitor.error or '未知'}）"
                         " → F11/F12 热键失效")
        self.statusBar().showMessage("  |  ".join(parts))

    def changeEvent(self, event) -> None:  # noqa: N802
        # 最小化/还原时更新脚本可见状态，并停止/恢复识别，避免对不可见画面空转
        if event.type() == QEvent.WindowStateChange and hasattr(self, "display"):
            if self.isMinimized():
                self.capture_timer.stop()
                self._publish_region_state("窗口已最小化")
            else:
                self._publish_region_state("窗口已还原")
                self._update_timer()
        super().changeEvent(event)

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
        # 先按当前界面状态统一落盘，再停止抓取/脚本
        self._save_all_state()
        self._stop_forward("程序退出")
        self.forward_timer.stop()
        self._stop_lkvm_reader()
        self._stop_lkvm_publish()
        self.capture_timer.stop()
        self.coord_timer.stop()
        self._ugp1_mute_notify = True      # 关窗是主动停止，不发断线提醒
        self._ugp1_alert_pending = False
        self._ugp1_down_timer.stop()
        if self._zoom_dialog is not None:
            try:
                self._zoom_dialog.close()
            except Exception:
                pass
        publish_empty("程序已退出")
        publish_region(None, "程序已退出", minimized=False, sub=None, sub_ratio=None)
        try:
            self.ugp1.stop("程序退出")
        except Exception:
            pass
        try:
            # 关窗：无论脚本是否还在跑，勾选框都先回弹
            self._set_auto_check(False)
            if self.script_runner.running:
                # 退出时阻塞等一小会儿，确保子进程已被回收
                self.script_runner.stop(wait=2.0)
            self.core.release_all()
            self.core.close()
        except Exception:
            pass
        try:
            self.monitor.stop()
        except Exception:
            pass
        if self.capturer is not None:
            self.capturer.close()
        if self.camera_capturer is not None:
            self.camera_capturer.close()
        if self.window_capturer is not None:
            self.window_capturer.close()
        try:
            self.detect_worker.shutdown()
            self.detect_thread.quit()
            self.detect_thread.wait(2000)
        except Exception:
            pass
        try:
            self.vital_worker.shutdown()
            self.vital_thread.quit()
            self.vital_thread.wait(1000)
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
        super().closeEvent(event)


QSS = """
QWidget { background:#111722; color:#dbe6f3; font-family:"Microsoft YaHei","Segoe UI"; font-size:12px; }
QMainWindow { background:#0d121b; }
QLabel#Title { font-size:18px; font-weight:700; color:#eaf3ff; }
QLabel#Subtitle { color:#8ea3bd; }
QLabel#Hint { color:#8ea3bd; font-size:11px; }
QLabel#Warn { color:#ffb86b; background:#2a1e12; border:1px solid #5c3f1d; border-radius:6px; padding:8px; }
QLabel#Summary { color:#9fd2ff; font-size:12px; }
QLabel#Coord { color:#7ee0b0; background:#0e141d; border:1px solid #253247; border-radius:5px; padding:4px 10px; }
QGroupBox { border:1px solid #253247; border-radius:8px; margin-top:16px; padding:10px 10px 8px 10px; background:#151d2a; }
QGroupBox::title { subcontrol-origin:margin; left:10px; padding:0 4px; color:#9db4d0; font-weight:600; }
QPushButton { background:#22314a; border:1px solid #33465f; border-radius:6px; padding:6px 10px; }
QPushButton:hover { background:#2b3d59; }
QPushButton:disabled { color:#5d6b7d; background:#1a2230; border-color:#242f3f; }
QPushButton#Primary { background:#1f6feb; border-color:#2f81f7; color:#ffffff; font-weight:600; }
QPushButton#Primary:hover { background:#2a7bf5; }
QPushButton#Danger { background:#7a2a2a; border-color:#a13a3a; color:#ffdede; }
QPushButton#Danger:hover { background:#8f3333; }
QLineEdit, QPlainTextEdit, QSpinBox, QDoubleSpinBox { background:#0e141d; border:1px solid #2a3a50; border-radius:5px; padding:4px 6px; }
QTableWidget { background:#0e141d; border:1px solid #2a3a50; gridline-color:#223042; }
QHeaderView::section { background:#18212e; color:#9db4d0; border:0px; padding:4px; }
QCheckBox { spacing:8px; }
QScrollArea { background:transparent; }
QTabWidget::pane { border:1px solid #253247; border-radius:8px; background:#151d2a; }
QTabBar::tab { background:#162131; color:#9db4d0; border:1px solid #253247; border-top-left-radius:6px; border-top-right-radius:6px; padding:6px 14px; margin-right:2px; }
QTabBar::tab:selected { background:#22314a; color:#eaf3ff; font-weight:600; }
QTabBar::tab:hover { background:#1d2b40; }
QScrollBar:vertical { background:#0e141d; width:10px; }
QScrollBar::handle:vertical { background:#2c3d54; border-radius:5px; }
QStatusBar { color:#8ea3bd; }
"""
