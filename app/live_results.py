"""检测结果的跨进程通道（主程序 → 用户脚本）。

主程序每次识别完成后，把结果原子写入一个 JSON 文件（降频到 ≤ 5Hz，避免
60fps 采集卡模式下每秒 60 次同步写盘）：

    C:\\Users\\<用户>\\AppData\\Local\\Temp\\ysd_latest_detection.json

脚本子进程里有一个后台线程每 10ms 检查该文件的修改时间，读到新内容就替换内存里的快照，
所以脚本拿到的永远是"最后一帧识别结果"，同时能查到帧序号 seq 与时间戳 ts（据此算年龄 age_ms）。

⚠ 结果可能比画面旧：先看 age_ms（建议 < 500ms 才是"当前"），或用 max_age_ms 参数过滤。
200ms 的降频滞后对 YOLO 5~12fps 推理（本身 ~200ms/帧）来说完全可忽略。
"""

from __future__ import annotations

import json
import math
import os
import tempfile
import threading
import time

from . import shm_ipc as _shm_ipc

RESULT_ENV = "YSD_RESULT_FILE"
DEFAULT_PATH = os.path.join(tempfile.gettempdir(), "ysd_latest_detection.json")


# --------------------------------------------------------------------------- #
# 共享内存主通道 + 降频写盘兜底：识别结果每帧零延迟直写 SHM，JSON 仅 1s 冷备
# --------------------------------------------------------------------------- #
_DIRTY_INTERVAL_S = 0.20
_JSON_BACKUP_INTERVAL_S = 1.0
_JSON_BACKUP_ENABLED = os.environ.get("YSD_JSON_BACKUP", "").strip().lower() in ("1", "true", "yes", "on")
_last_flush_at: dict[str, float] = {}
_pending: dict[str, dict] = {}
_WRITE_LOCK = threading.Lock()


def result_path() -> str:
    return os.environ.get(RESULT_ENV) or DEFAULT_PATH


def _reject_json_constant(const: str):
    raise ValueError(f"非法 JSON 浮点常量: {const}")


def _atomic_write(payload: dict, path: str) -> None:
    """先写进程+线程独立 .tmp 再 os.replace，保证脚本永远读不到半截 JSON（并禁止 NaN/Infinity）。"""
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"),
                      allow_nan=False)
            fh.flush()
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


def _flush_path_locked(path: str) -> None:
    payload = _pending.pop(path, None)
    if payload is None:
        return
    try:
        _atomic_write(payload, path)
    except (OSError, TypeError, ValueError):
        pass
    _last_flush_at[path] = time.monotonic()


def _flush_path(path: str) -> None:
    with _WRITE_LOCK:
        _flush_path_locked(path)


def flush_now(path: str | None = None) -> None:
    """强制把内存缓存落盘。主程序退出时调用，确保最后一帧不丢。"""
    with _WRITE_LOCK:
        if path is None:
            for p in list(_pending.keys()):
                _flush_path_locked(p)
        else:
            _flush_path_locked(path)


# --------------------------------------------------------------------------- #
# 主程序侧：写入
# --------------------------------------------------------------------------- #
def publish(payload: dict, path: str | None = None) -> None:
    """优先零延迟写入共享内存（SHM 正常时零写盘，避免高频 .tmp 触发资源管理器刷新）；
    仅 SHM 不可用或显式开启 YSD_JSON_BACKUP=1 时回退原子写盘。"""
    target = path or result_path()
    with _WRITE_LOCK:
        shm_ok = _shm_ipc.write_channel(target, payload)
        _pending[target] = payload
        if shm_ok and not _JSON_BACKUP_ENABLED:
            return
        now = time.monotonic()
        last = _last_flush_at.get(target, 0.0)
        interval = _JSON_BACKUP_INTERVAL_S if shm_ok else _DIRTY_INTERVAL_S
        if now - last >= interval:
            _flush_path_locked(target)


def publish_empty(reason: str = "", path: str | None = None) -> None:
    publish({
        "seq": -1,
        "ts": time.time(),
        "source": "none",
        "reason": reason,
        "region": None,
        "image_size": None,
        "detections": [],
    }, path)


# --------------------------------------------------------------------------- #
# 坐标约定（三套，全部是物理像素，与屏幕抓取图 1:1 对齐）：
#     xyxy / center       画面内坐标，原点 = **产出这条结果的抓屏块**左上角
#                         （分域检测时是 me / outer 各自的区域）
#     screen_xyxy         屏幕绝对坐标（该块 region 左上角 + 画面坐标）
#     screen_center       屏幕绝对坐标下的中心点，可直接喂给 ms.move_to / ms.click
#
# 分域检测：每条结果自带 zone 与自己的 region，同一个快照（同一 seq/ts）里可能混有
# 两块区域的结果，但每条的 xyxy 只相对它自己的那块区域，换算屏幕坐标时不要用快照级 region。
#
# 以下全部是脚本侧读取 API，改动只涉及主程序侧的 publish 降频，这里完全不变。
# --------------------------------------------------------------------------- #


class Detection:
    """一条检测结果。

    分域检测时每条结果自带 `zone`（"me" / "outer"）和 `region`
    （该块抓屏区域的屏幕矩形），xyxy 是相对**该块**左上角的局部像素；
    xyxy 优先用结果条目的 region，缺失才退回快照级区域（兼容旧版结果字段）。
    """

    __slots__ = ("cls_id", "name", "conf", "xyxy", "center", "screen_xyxy",
                 "screen_center", "region", "image_size", "source", "seq", "ts", "zone",
                 "cv_star", "cv_name", "cv_hat")

    def __init__(self, raw: dict, region: list | None, source: str, seq: int, ts: float,
                 image_size: tuple[int, int] | None = None) -> None:
        self.cls_id = int(raw.get("cls_id", -1))
        self.name = str(raw.get("name", self.cls_id))
        self.conf = float(raw.get("conf", 0.0))
        self.zone = str(raw.get("zone") or "") or None
        region = raw.get("region") or region
        x1, y1, x2, y2 = (float(v) for v in raw.get("xyxy", (0, 0, 0, 0)))
        self.xyxy = (x1, y1, x2, y2)
        self.center = ((x1 + x2) / 2.0, (y1 + y2) / 2.0)
        if region:
            ox, oy = float(region[0]), float(region[1])
            self.screen_xyxy = (x1 + ox, y1 + oy, x2 + ox, y2 + oy)
            self.screen_center = (self.center[0] + ox, self.center[1] + oy)
        else:
            # 没有屏幕位置时退回画面坐标（screen_valid=False）
            self.screen_xyxy = self.xyxy
            self.screen_center = self.center
        self.region = tuple(region) if region else None
        self.image_size = image_size
        self.source = source
        self.seq = seq
        self.ts = ts

        def _opt_score(val) -> float | None:
            if val is None or isinstance(val, bool):
                return None
            try:
                v = float(val)
                return v if math.isfinite(v) else None
            except (TypeError, ValueError):
                return None

        self.cv_star = _opt_score(raw.get("cv_star"))
        self.cv_name = _opt_score(raw.get("cv_name"))
        self.cv_hat = _opt_score(raw.get("cv_hat"))

    @property
    def x1(self) -> float:
        return self.xyxy[0]

    @property
    def y1(self) -> float:
        return self.xyxy[1]

    @property
    def x2(self) -> float:
        return self.xyxy[2]

    @property
    def y2(self) -> float:
        return self.xyxy[3]

    @property
    def cx(self) -> float:
        return self.center[0]

    @property
    def cy(self) -> float:
        return self.center[1]

    @property
    def screen_valid(self) -> bool:
        # 只要带抓取块 region 就有可用的屏幕坐标；source 是 screen/window/camera/lkvm
        # 都算有效，只有 "none"（无抓取）无效。旧实现写死 source=="screen"，
        # 会在 camera/lkvm 模式下把所有框判成无屏幕坐标而丢掉。
        return self.region is not None and self.source not in ("none", "")

    @property
    def age_ms(self) -> float:
        """这条结果距离现在多少毫秒（来自所在快照的识别时间戳）。"""
        return (time.time() - self.ts) * 1000.0

    @property
    def width(self) -> float:
        return self.xyxy[2] - self.xyxy[0]

    @property
    def height(self) -> float:
        return self.xyxy[3] - self.xyxy[1]

    @property
    def region_size(self) -> tuple[int, int] | None:
        """这条结果所属抓屏块的宽高，配合相对位置计算。

        分域检测时优先用自己那块的尺寸，而不是外层容器的尺寸。
        """
        if self.region:
            return int(self.region[2]), int(self.region[3])
        if self.image_size:
            return self.image_size
        return None

    @property
    def rel_center(self) -> tuple[float, float] | None:
        """中心点在画面里的相对位置（0~1）；无尺寸信息时返回 None。"""
        size = self.region_size
        if not size or size[0] <= 0 or size[1] <= 0:
            return None
        return self.cx / size[0], self.cy / size[1]

    def as_dict(self) -> dict:
        """一次性拿全坐标，方便脚本直接 json 化或打印。"""
        return {
            "cls_id": self.cls_id, "name": self.name, "conf": self.conf,
            "xyxy": self.xyxy, "center": self.center,
            "screen_xyxy": self.screen_xyxy, "screen_center": self.screen_center,
            "screen_valid": self.screen_valid,
            "width": self.width, "height": self.height,
            "region": self.region, "image_size": self.image_size,
            "region_size": self.region_size, "rel_center": self.rel_center,
            "source": self.source, "seq": self.seq, "ts": self.ts, "zone": self.zone,
            "age_ms": self.age_ms,
        }

    def __repr__(self) -> str:  # 方便脚本里直接 log(det)
        return (f"<{self.name}#{self.cls_id} conf={self.conf:.3f} "
                f"center=({self.cx:.0f},{self.cy:.0f}) screen=({self.screen_center[0]:.0f},"
                f"{self.screen_center[1]:.0f}) seq={self.seq}>")


class Snapshot:
    """某一帧的识别结果快照。"""

    def __init__(self, raw: dict) -> None:
        self.seq = int(raw.get("seq", -1))
        self.ts = float(raw.get("ts", 0.0))
        _gen = raw.get("generation")
        try:
            self.generation = int(_gen) if _gen is not None else None
        except (TypeError, ValueError):
            self.generation = None
        self.source = str(raw.get("source", "none"))
        self.reason = str(raw.get("reason", ""))
        region = raw.get("region")
        self.region = tuple(float(v) for v in region) if region else None
        size = raw.get("image_size")
        self.image_size = tuple(int(v) for v in size) if size else None
        self.infer_ms = float(raw.get("infer_ms", 0.0))
        self.detections = [
            Detection(d, region, self.source, self.seq, self.ts, self.image_size)
            for d in (raw.get("detections") or [])
        ]

    @property
    def age_ms(self) -> float:
        """该结果距离现在多少毫秒（负数说明写快照的时钟比本机慢）。"""
        return (time.time() - self.ts) * 1000.0

    @property
    def width(self) -> int:
        return self.image_size[0] if self.image_size else 0

    @property
    def height(self) -> int:
        return self.image_size[1] if self.image_size else 0

    def __repr__(self) -> str:
        return (f"<Snapshot seq={self.seq} source={self.source} "
                f"{len(self.detections)} dets age={self.age_ms:.0f}ms>")


class LiveResults:
    """脚本侧：后台轮询快照文件，始终保留最新一份。"""

    def __init__(self, path: str | None = None, poll: float = 0.01) -> None:
        self.path = path or result_path()
        self._poll = poll
        self._lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._raw: dict = {}
        self._mtime = -1
        self._size = -1
        self._shm_seq: int | None = None
        self._stop = False
        self._thread = threading.Thread(target=self._loop, daemon=True, name="detect-snapshot")
        self._thread.start()

    @staticmethod
    def _payload_ts(raw: dict | None) -> float:
        if not isinstance(raw, dict):
            return -1.0
        try:
            return float(raw.get("ts") or raw.get("updated_at") or 0.0)
        except (TypeError, ValueError):
            return -1.0

    def _loop(self) -> None:
        while not self._stop:
            try:
                self._refresh()
            except Exception:
                pass
            time.sleep(self._poll)

    def _refresh(self) -> None:
        with self._refresh_lock:
            got = _shm_ipc.read_channel(self.path, last_seq=self._shm_seq)
            if got is not None:
                seq, data = got
                if data is _shm_ipc.UNCHANGED:
                    return
                if isinstance(data, dict):
                    with self._lock:
                        self._raw = data
                        self._shm_seq = seq
                    return
            try:
                st = os.stat(self.path)
            except OSError:
                return
            if st.st_mtime_ns == self._mtime and st.st_size == self._size:
                return
            try:
                with open(self.path, "r", encoding="utf-8") as fh:
                    raw = json.load(fh, parse_constant=_reject_json_constant)
            except (OSError, ValueError):
                return  # 正在替换的瞬间读失败或含非法浮点常量，下次轮询再来
            if not isinstance(raw, dict):
                return
            with self._lock:
                # 若已通过 SHM 读到过更新的快照，瞬时撞写绝不用更旧的磁盘冷备覆盖
                if self._shm_seq is not None and self._raw:
                    if self._payload_ts(raw) <= self._payload_ts(self._raw):
                        self._mtime = st.st_mtime_ns
                        self._size = st.st_size
                        return
                self._raw = raw
                self._mtime = st.st_mtime_ns
                self._size = st.st_size

    def snapshot(self) -> Snapshot | None:
        with self._lock:
            raw = self._raw
        if not raw:
            self._refresh()
            with self._lock:
                raw = self._raw
        return Snapshot(raw) if raw else None

    def stop(self) -> None:
        self._stop = True


class DetectAPI:
    """脚本里的 `detect` 对象。

    detect.latest(max_age_ms=300)           -> Snapshot | None
    detect.best('cup', min_conf=0.4)        -> Detection | None
    detect.best()                           -> 全类别里置信度最高的一框
    detect.all('me', min_conf=0.4)          -> list[Detection]（该类别的全部目标）
    detect.wait_for('cup', timeout=10)      -> 阻塞等待，超时返回 None
    detect.filter(snap, cls='cup')          -> list[Detection]
    """

    def __init__(self) -> None:
        self._live = LiveResults()

    # ---- 过滤 ---- #
    @staticmethod
    def _match(det: Detection, cls) -> bool:
        if cls is None:
            return True
        wanted = cls if isinstance(cls, (list, tuple, set)) else [cls]
        for item in wanted:
            if isinstance(item, int) and det.cls_id == item:
                return True
            if isinstance(item, str) and det.name.lower() == item.lower():
                return True
            if isinstance(item, str) and item.isdigit() and det.cls_id == int(item):
                return True
        return False

    def filter(self, snap: Snapshot | None, cls=None, min_conf: float = 0.0) -> list[Detection]:
        if not snap:
            return []
        return [d for d in snap.detections if d.conf >= min_conf and self._match(d, cls)]

    # ---- 取数 ---- #
    def latest(self, max_age_ms: float | None = None) -> Snapshot | None:
        """取最新快照；max_age_ms 用于丢弃过期结果。

        只保留屏幕/窗口抓取，结果会随时间变旧，需要用 max_age_ms 判断
        "这帧是不是当前的"。
        """
        snap = self._live.snapshot()
        if snap is None:
            return None
        if max_age_ms is not None and snap.age_ms > max_age_ms:
            return None
        return snap

    def best(self, cls=None, min_conf: float = 0.0,
             max_age_ms: float | None = 2000) -> Detection | None:
        snap = self.latest(max_age_ms)
        if not snap:
            return None
        dets = self.filter(snap, cls, min_conf)
        return max(dets, key=lambda d: d.conf) if dets else None

    def all(self, cls=None, min_conf: float = 0.0,
            max_age_ms: float | None = 2000) -> list[Detection]:
        """一次拿到某类别的全部目标，按置信度降序。

        返回 [] 表示"这一帧里没有目标"；如果连快照都没有（程序没在识别，
        或结果已过期），同样返回 []。想区分这两种情况用：
            snap = detect.latest(max_age_ms=300)
            if snap is None: ...      # 没有可用结果
            elif not snap.detections: # 明确"未检测到目标"
        """
        snap = self.latest(max_age_ms)
        dets = self.filter(snap, cls, min_conf)
        return sorted(dets, key=lambda d: d.conf, reverse=True)

    def wait_for(self, cls=None, min_conf: float = 0.0, timeout: float = 10.0,
                 max_age_ms: float = 2000, poll: float = 0.02) -> Detection | None:
        """阻塞直到出现匹配类别的最新结果；超时返回 None。

        只认 age_ms <= max_age_ms 的快照，因此不会把很久以前的识别结果当成当前画面。
        停止/急停会直接终止本进程，所以这里用普通 sleep 也不会卡住停止。
        """
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            det = self.best(cls, min_conf, max_age_ms)
            if det is not None:
                return det
            if time.monotonic() >= deadline:
                return None
            time.sleep(max(0.005, poll))
