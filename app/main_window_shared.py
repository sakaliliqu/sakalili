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
from .input_api import InputCore, PhysicalOutputLost, cursor_pos, get_monitor, virtual_screen_rect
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
FULLMAP_SCROLL_CAPTURE = False   # 卷轴自拼接采集开关：日常挂机默认关闭，避免 outputs/fullmap_scroll_seq 持续存图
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
from .notify import WEBHOOK_NAME, WeChatNotifier, resolve_webhook
from .paths import app_dir, resource, resource_dirs
from .region_state import publish_region, union_rect
from .region_selector import select_region
from .script_runner import ScriptRunner
from .vitals import (VitalWorker,
                     build_state as build_vital_state,
                     write_state as write_vital_state)
from .lie_detector import LieDetectWorker, detect_dialogs_fullframe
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
UGP1_DOWN_DEBOUNCE_MS = 120000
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



def apply_hud_mask(frame_rgb, rects, bottom_px: int = 0, fill: int = 114, *, inplace: bool = False):
    """P3-H2：对送检外层帧副本遮挡 HUD 区域（小地图/血蓝条/底部快捷栏），避免误检。

    绝不原地修改调用方持有的 frame_rgb（预览/小地图/血蓝条仍读原始帧）。
    """
    if frame_rgb is None:
        return frame_rgb
    fh, fw = frame_rgb.shape[:2]
    valid: list[tuple[int, int, int, int]] = []
    for rect in (rects or ()):
        if not rect or len(rect) < 4:
            continue
        x, y, w, h = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
        x1 = max(0, min(fw, x))
        y1 = max(0, min(fh, y))
        x2 = max(x1, min(fw, x + max(0, w)))
        y2 = max(y1, min(fh, y + max(0, h)))
        if x2 > x1 and y2 > y1:
            valid.append((x1, y1, x2, y2))
    bp = max(0, min(fh, int(bottom_px or 0)))
    if bp > 0:
        valid.append((0, fh - bp, fw, fh))
    if not valid:
        return frame_rgb
    masked = frame_rgb if inplace else frame_rgb.copy()
    for x1, y1, x2, y2 in valid:
        masked[y1:y2, x1:x2] = fill
    return masked


_DEVICE_UNSET = object()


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
        self._stop = threading.Event()
        self._detector = YoloDetector()
        self._device: str | None = None
        self._loaded_device: object = _DEVICE_UNSET
        self._loaded_path = ""
        self._seq = 0
        self._result_path = result_path()
        self._warned: set[str] = set()
        self._realme_cv_cache: dict = {}

    def submit(self, req_id: int, path: str, jobs: list, conf: float, iou: float,
               meta: dict | None = None) -> None:
        """jobs: [{"zone", "frame", "rect", "classes", "imgsz"}]，一次提交同一帧的
        多块裁图（屏幕模式 1~3 块）。"""
        if self._stop.is_set():
            return
        self._queue.put(("detect", req_id, path, jobs, conf, iou, meta or {}))

    def shutdown(self) -> None:
        self._stop.set()
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
        self._queue.put(("quit",))

    def set_device(self, device) -> None:
        """切换推理设备；字符串 "auto" / 空 = 交给 ultralytics 自动选择。"""
        value = str(device or "").strip().lower()
        self._device = None if value in ("", "auto") else value

    def run(self) -> None:
        # H8: 识别子线程内限制 OpenCV 与 PyTorch 线程数，避免与 GUI/小地图/OCR 争抢 CPU
        try:
            cv2.setNumThreads(1)
        except Exception:
            pass
        try:
            import torch
            torch.set_num_threads(min(4, max(1, (os.cpu_count() or 4) // 2)))
        except Exception:
            pass
        while not self._stop.is_set():
            item = self._queue.get()
            if item[0] == "quit" or self._stop.is_set():
                return
            _, req_id, path, jobs, conf, iou, meta = item
            try:
                # 在检测线程里同步设备（含 CUDA/DirectML 快路径重建/关闭），避免 UI 线程
                # 与正在进行的推理并发改模型状态
                self._detector.set_device(self._device)
                need_load = path != self._loaded_path or not self._detector.loaded
                device_changed = (not need_load and self._device != self._loaded_device)
                warm_imgsz = None
                if need_load or device_changed:
                    for _job in jobs:
                        try:
                            if _job.get("imgsz"):
                                warm_imgsz = int(_job["imgsz"])
                                break
                        except (TypeError, ValueError):
                            continue
                if need_load:
                    self.busy.emit(True)
                    self._detector.load(path, self._device)
                    self._loaded_path = path
                    self._loaded_device = self._device
                    self._warned.clear()
                    # 预热：把 CUDA/cudnn 首次初始化的数秒耗时挪进“加载模型”阶段，
                    # 否则第一帧会被统计成 3~5 秒的“推理慢”；同时确保直载 .onnx 在
                    # loaded 信号发出前已回填类别名 self.names。
                    self._detector.warmup(warm_imgsz)
                    self.loaded.emit(path)
                elif device_changed:
                    # P3-H1：运行中切换推理设备（如 CPU→GPU/Auto）后同步预热，避免首帧卡顿 3~5s
                    self.busy.emit(True)
                    self._loaded_device = self._device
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

    _OPTIONAL_CLASS_PATTERNS = frozenset({"drop*", "item*", "meso*"})

    def _class_ids(self, wanted) -> list[int]:
        """把类名映射成模型里的 id（大小写不敏感）。

        支持以 `*` 结尾的前缀写法：`monster*` 会匹配模型里所有以 monster 开头的
        类（monster、monster1、monster2…），模型新增 monster3 时无需改代码。
        模型没有的类只提示一次（可选掉落物前缀静默跳过）。
        """
        # 用列表保留全部 id：模型里可能存在同名类别（多份 monster / realme），
        # 用字典会互相覆盖，导致只命中最后一个同名类，其余类别全被跳过。
        items = [(str(n).lower(), int(i)) for i, n in (self._detector.names or {}).items()]
        ids: list[int] = []
        missing = []
        for name in wanted:
            raw = str(name).strip()
            low_raw = raw.lower()
            if raw.endswith("*"):
                prefix = low_raw[:-1].strip()
                matched = [cid for lname, cid in items
                           if lname.startswith(prefix)]
                if matched:
                    ids.extend(matched)
                elif low_raw not in self._OPTIONAL_CLASS_PATTERNS:
                    missing.append(raw)
                continue
            matched = [cid for lname, cid in items if lname == low_raw]
            if not matched:
                if low_raw not in self._OPTIONAL_CLASS_PATTERNS:
                    missing.append(raw)
            else:
                ids.extend(matched)
        # 去重但保持顺序（同一类别子集重复传入时不会重复推理）
        ids = list(dict.fromkeys(ids))
        if missing:
            self._warn_once(f"[分域] 模型里没有类别 {'/'.join(missing)}，对应的区域跳过检测")
        return ids

    def _load_realme_tpl(self, path: str, flags: int):
        """按 (path, mtime_ns) 缓存读取模板图（支持中文路径）；缺失返回 None。"""
        cache = self._realme_cv_cache
        key = (path, int(flags))
        try:
            st = os.stat(path)
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            cache.pop(key, None)
            return None
        hit = cache.get(key)
        if hit is not None and hit[0] == sig:
            return hit[1]
        try:
            tpl = cv2.imdecode(np.fromfile(path, dtype=np.uint8), flags)
            if tpl is None or getattr(tpl, "size", 0) == 0:
                tpl = None
        except Exception:
            tpl = None
        cache[key] = (sig, tpl)
        return tpl

    def _get_star_tpl(self):
        cache = self._realme_cv_cache
        tpl = cache.get("_star_tpl")
        if tpl is not None:
            return tpl, cache["_star_kernel"]
        w, h, s = 15, 11, 8
        canvas = np.zeros((h * s, w * s), np.uint8)
        cx, cy = w * s / 2.0, h * s / 2.0
        rad_out = min(w, h) * s * 0.5
        rad_in = rad_out * 0.45
        pts = []
        for i in range(10):
            ang = -np.pi / 2 + i * np.pi / 5
            rad = rad_out if i % 2 == 0 else rad_in
            pts.append((cx + rad * np.cos(ang), cy + rad * np.sin(ang)))
        cv2.fillPoly(canvas, [np.array(pts, np.int32)], 255)
        tpl = cv2.resize(canvas, (w, h), interpolation=cv2.INTER_AREA)
        kernel = np.ones((3, 3), np.uint8)
        cache["_star_tpl"] = tpl
        cache["_star_kernel"] = kernel
        return tpl, kernel

    @staticmethod
    def _hat_hsv_mask_from_hsv(hsv_img, center):
        h, s, v = (int(x) for x in center)
        dh = np.abs(hsv_img[:, :, 0].astype(np.int16) - h)
        dh = np.minimum(dh, 180 - dh)
        mask = ((dh <= 14)
                & (hsv_img[:, :, 1].astype(np.int16) >= max(0, s - 80))
                & (hsv_img[:, :, 1].astype(np.int16) <= min(255, s + 80))
                & (hsv_img[:, :, 2].astype(np.int16) >= max(0, v - 80))
                & (hsv_img[:, :, 2].astype(np.int16) <= min(255, v + 80)))
        return mask.astype(np.uint8) * 255

    def _score_realme_cv(self, frame_rgb, xyxy: tuple[float, float, float, float],
                         cv_cfg: dict) -> tuple[float | None, float | None, float | None]:
        """在推理同一帧的局部 ROI 上计算五角星/名字/帽子得分（只转小 ROI，不整帧转色）。"""
        if frame_rgb is None or getattr(frame_rgb, "ndim", 0) != 3:
            return None, None, None
        H, W = int(frame_rgb.shape[0]), int(frame_rgb.shape[1])
        if H <= 0 or W <= 0:
            return None, None, None
        x1, y1, x2, y2 = (float(v) for v in xyxy)
        bw, bh = x2 - x1, y2 - y1
        star_on = bool(cv_cfg.get("star_enabled", True))
        hat_on = bool(cv_cfg.get("hat_enabled", True))
        rid = str(cv_cfg.get("realme_id") or "").strip() or "Sakalili"
        safe = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in rid)
        app_d = str(cv_cfg.get("app_dir") or "").strip()

        cv_star: float | None = 0.0 if star_on else None
        cv_name: float | None = 0.0
        cv_hat: float | None = 0.0 if hat_on else None

        if bw < 16.0 or bh < 20.0:
            return cv_star, cv_name, cv_hat

        # 1) 金色五角星（与 demo_follow_me_vision._realme_star_score 同算法）
        if star_on:
            try:
                star_tpl, kernel = self._get_star_tpl()
                rx1 = int(max(0, x1 + bw * 0.10))
                rx2 = int(min(W, x2 - bw * 0.10))
                ry1 = int(max(0, y1 - bh * 0.18))
                ry2 = int(min(H, y1 + bh * 0.34))
                if rx2 - rx1 >= 12 and ry2 - ry1 >= 10:
                    roi = frame_rgb[ry1:ry2, rx1:rx2]
                    hsv = cv2.cvtColor(roi, cv2.COLOR_RGB2HSV)
                    mask = cv2.inRange(hsv, (15, 115, 125), (42, 255, 255))
                    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)
                    tw = max(6, int(round(bw * (15.0 / 73.0))))
                    th = max(5, int(round(tw * float(star_tpl.shape[0]) / star_tpl.shape[1])))
                    if tw < mask.shape[1] and th < mask.shape[0]:
                        tpl_r = cv2.resize(star_tpl, (tw, th), interpolation=cv2.INTER_AREA)
                        best = float(cv2.minMaxLoc(
                            cv2.matchTemplate(mask, tpl_r, cv2.TM_CCORR_NORMED))[1])
                        if np.isfinite(best) and best >= 0.68:
                            cv_star = round(float(min(1.0, (best - 0.68) / 0.32)), 4)
            except Exception:
                cv_star = 0.0

        # 2) 名字牌模板（与 demo_follow_me_vision._realme_name_score 同算法）
        if app_d:
            try:
                name_tpl = self._load_realme_tpl(
                    os.path.join(app_d, "realme_name_%s.png" % safe),
                    cv2.IMREAD_GRAYSCALE)
                if name_tpl is not None:
                    cx = int((x1 + x2) / 2.0)
                    by1 = int(max(0, y1 - 30))
                    by2 = int(min(H, y2 + 45))
                    bx1 = int(max(0, cx - 90))
                    bx2 = int(min(W, cx + 90))
                    if by2 - by1 >= 8 and bx2 - bx1 >= 20:
                        band = frame_rgb[by1:by2, bx1:bx2]
                        gray = cv2.cvtColor(band, cv2.COLOR_RGB2GRAY)
                        hsv = cv2.cvtColor(band, cv2.COLOR_RGB2HSV)
                        mask = ((gray >= 190) & (hsv[:, :, 1] <= 80)).astype(np.uint8) * 255
                        if name_tpl.shape[0] <= mask.shape[0] and name_tpl.shape[1] <= mask.shape[1]:
                            best = float(cv2.minMaxLoc(
                                cv2.matchTemplate(mask, name_tpl, cv2.TM_CCORR_NORMED))[1])
                            if np.isfinite(best) and best >= 0.75:
                                cv_name = round(float(min(1.0, (best - 0.75) / 0.25)), 4)
            except Exception:
                cv_name = 0.0

        # 3) 帽子模板/颜色（与 demo_follow_me_vision._realme_hat_score 同算法）
        if hat_on:
            try:
                hsv_center = cv_cfg.get("hat_hsv") or []
                hat_tpl = (self._load_realme_tpl(
                    os.path.join(app_d, "realme_hat_%s.png" % safe),
                    cv2.IMREAD_COLOR) if app_d else None)
                if hat_tpl is not None or len(hsv_center) == 3:
                    rx1 = int(max(0, x1 - bw * 0.25))
                    rx2 = int(min(W, x2 + bw * 0.25))
                    ry1 = int(max(0, y1 - bh * 0.30))
                    ry2 = int(min(H, y1 + bh * 0.55))
                    if rx2 - rx1 >= 16 and ry2 - ry1 >= 12:
                        roi = frame_rgb[ry1:ry2, rx1:rx2]
                        roi_mask = None
                        if len(hsv_center) == 3:
                            roi_hsv = cv2.cvtColor(roi, cv2.COLOR_RGB2HSV)
                            roi_mask = self._hat_hsv_mask_from_hsv(roi_hsv, hsv_center)
                        if hat_tpl is None:
                            ratio = float(cv2.countNonZero(roi_mask)) / max(1, roi_mask.size)
                            cv_hat = round(float(min(0.6, max(0.0, (ratio - 0.015) / 0.20))), 4)
                        else:
                            roi_gray = cv2.cvtColor(roi, cv2.COLOR_RGB2GRAY)
                            tpl_gray = cv2.cvtColor(hat_tpl, cv2.COLOR_BGR2GRAY)
                            tpl_mask = None
                            if roi_mask is not None:
                                tpl_hsv = cv2.cvtColor(hat_tpl, cv2.COLOR_BGR2HSV)
                                tpl_mask = self._hat_hsv_mask_from_hsv(tpl_hsv, hsv_center)
                                if cv2.countNonZero(tpl_mask) == 0:
                                    tpl_mask = None
                            best_shape = -1.0
                            best_color = -1.0
                            for scale in (0.85, 1.0, 1.15):
                                tw = max(6, int(round(hat_tpl.shape[1] * scale)))
                                th = max(4, int(round(hat_tpl.shape[0] * scale)))
                                if tw >= roi_gray.shape[1] or th >= roi_gray.shape[0]:
                                    continue
                                gt = cv2.resize(tpl_gray, (tw, th), interpolation=cv2.INTER_AREA)
                                val = float(cv2.minMaxLoc(
                                    cv2.matchTemplate(roi_gray, gt, cv2.TM_CCOEFF_NORMED))[1])
                                if np.isfinite(val):
                                    best_shape = max(best_shape, val)
                                if tpl_mask is not None:
                                    mt = cv2.resize(tpl_mask, (tw, th), interpolation=cv2.INTER_AREA)
                                    val = float(cv2.minMaxLoc(
                                        cv2.matchTemplate(roi_mask, mt, cv2.TM_CCORR_NORMED))[1])
                                    if np.isfinite(val):
                                        best_color = max(best_color, val)
                            shape = min(1.0, max(0.0, (best_shape - 0.45) / 0.45))
                            if tpl_mask is None:
                                cv_hat = round(float(shape), 4)
                            else:
                                color = min(1.0, max(0.0, (best_color - 0.40) / 0.50))
                                cv_hat = round(float(min(1.0, 0.70 * shape + 0.30 * color)), 4)
            except Exception:
                cv_hat = 0.0

        return cv_star, cv_name, cv_hat

    def _infer_jobs(self, jobs: list, conf: float, iou: float,
                    meta: dict) -> tuple[list, dict]:
        """逐块推理；每条结果只映射回自己那一块，坐标不串块、不重复计数。"""
        detections: list = []
        total_ms = 0.0
        outer = meta.get("outer")
        cv_cfg = meta.get("realme_cv") if isinstance(meta.get("realme_cv"), dict) else None
        rc_pref = str((cv_cfg or {}).get("realme_class") or "realme").strip().lower().rstrip("*")
        outer_job_frame = None
        outer_job_rect = None
        for _j in jobs:
            if _j.get("zone") == "outer" and _j.get("frame") is not None:
                outer_job_frame = _j.get("frame")
                outer_job_rect = _j.get("rect")
                break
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
            zone = job.get("zone")
            dx = dy = 0.0
            if rect and outer:
                dx = float(rect[0]) - float(outer[0])
                dy = float(rect[1]) - float(outer[1])
            for d in found:
                x1, y1, x2, y2 = d.xyxy
                cv_star = cv_name = cv_hat = None
                if cv_cfg is not None and zone in ("outer", "outer_zoom") and rc_pref:
                    dlow = str(d.name or "").strip().lower()
                    if dlow == rc_pref or dlow.startswith(rc_pref + "_"):
                        if (zone == "outer_zoom" and outer_job_frame is not None
                                and rect and outer_job_rect):
                            ox_off = float(rect[0]) - float(outer_job_rect[0])
                            oy_off = float(rect[1]) - float(outer_job_rect[1])
                            cv_star, cv_name, cv_hat = self._score_realme_cv(
                                outer_job_frame,
                                (x1 + ox_off, y1 + oy_off, x2 + ox_off, y2 + oy_off),
                                cv_cfg)
                        else:
                            cv_star, cv_name, cv_hat = self._score_realme_cv(
                                image, (x1, y1, x2, y2), cv_cfg)
                detections.append(type(d)(
                    cls_id=d.cls_id, name=d.name, conf=d.conf,
                    xyxy=(x1, y1, x2, y2),
                    zone=zone,
                    region=tuple(int(v) for v in rect) if rect else None,
                    display_xyxy=(x1 + dx, y1 + dy, x2 + dx, y2 + dy),
                    cv_star=cv_star, cv_name=cv_name, cv_hat=cv_hat,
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
            "ts": float(meta.get("capture_ts") or time.time()),
            "generation": meta.get("generation"),
            "source": meta.get("source", "screen"),
            "reason": meta.get("reason", ""),
            "region": meta.get("region"),
            "image_size": meta.get("image_size"),
            "zone_rects": meta.get("zone_rects") or {},
            "infer_ms": float(speed.get("infer_ms", 0.0)),
            "detections": [
                {"cls_id": d.cls_id, "name": d.name, "conf": d.conf,
                 "xyxy": list(d.xyxy), "zone": d.zone,
                 "region": list(d.region) if d.region else None,
                 **({"cv_star": d.cv_star} if getattr(d, "cv_star", None) is not None else {}),
                 **({"cv_name": d.cv_name} if getattr(d, "cv_name", None) is not None else {}),
                 **({"cv_hat": d.cv_hat} if getattr(d, "cv_hat", None) is not None else {})}
                for d in detections
            ],
        }, self._result_path)
        return self._seq


class _Bridge(QObject):
    panic = Signal()
    start_script = Signal()
    toggle_pause = Signal()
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


from .main_window_patrol import FullmapPatrolMixin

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

__all__ = [k for k in globals() if not (k.startswith("__") and k.endswith("__"))]
