"""血条 / 蓝条 OCR（自动吃药）：纯本地识别 + 状态落盘。

主界面在后台线程里对「血条 / 蓝条区域」裁图做 OCR（EasyOCR），解析
``当前值/最大值``（例如 ``HP [444/444]``、``MP [113/113]``），把最新结果
原子写入程序目录下的 ``hpmp_state.json``，供挂机脚本读取并在低于设定
百分比时按加药键。依赖/模型缺失时只提示一次，不影响其它识别。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time

from PySide6.QtCore import QObject, Signal

from .paths import app_dir

VITAL_STATE_NAME = "hpmp_state.json"
OCR_UPSCALE = 2.0
OCR_ALLOWLIST = "0123456789/HPMP[]"
OCR_DIFF_THRESHOLD = 2.0
OCR_RECHECK_MAX_S = 2.5


def vital_state_path() -> str:
    """脚本读取的 OCR 状态文件路径（与 key_config.json 同目录）。"""
    return os.path.join(app_dir(), VITAL_STATE_NAME)


def _empty_bar():
    return {"ok": False, "cur": None, "max": None, "pct": None, "text": ""}


def parse_bar_text(text):
    """从 OCR 文本解析 (当前值, 最大值, 百分比)；解析失败返回 None。

    支持 ``HP [444/444]``、``MP [113/113]``、``444/444`` 等；
    兼容 OCR 常见混淆：O/o→0，数字之间的 l/I/|/\\ 当斜杠。
    """
    if not text:
        return None
    # 先统一把 O/o 归成 0，避免 "4O4/444" 被提前错配成 "4/444" 或 "444/4O4" 错配成 "444/4"
    s = str(text).strip().replace(" ", "").replace("O", "0").replace("o", "0")
    m = re.search(r"(\d{1,7})\s*/\s*(\d{1,7})", s)
    if m is None:
        s2 = re.sub(r"(?<=[0-9])[lI|\\](?=[0-9])", "/", s)
        m = re.search(r"(\d{1,7})/(\d{1,7})", s2)
    if m is None:
        return None
    try:
        cur, mx = int(m.group(1)), int(m.group(2))
    except (TypeError, ValueError):
        return None
    if mx <= 0:
        return None
    pct = max(0.0, min(100.0, cur * 100.0 / mx))
    return cur, mx, pct


def measure_color_bar(crop, kind: str = "hp", color_order: str = "RGB") -> dict:
    """像素色条极速识别（<0.2ms，零深度学习依赖，抗白字/局部特效遮挡）。

    算法：逐列判定是否含有效红/蓝像素（列内命中 ≥20% 高度即算有效，避开叠在中间的
    白色 HP/MP 数字），取最右侧有效列（带 2px 孤立噪点过滤）除以总宽度得百分比。
    """
    if crop is None:
        return _empty_bar()
    try:
        import numpy as np
        arr = np.asarray(crop)
    except Exception:
        return _empty_bar()
    if arr.ndim != 3 or arr.shape[2] < 3 or arr.shape[0] <= 0 or arr.shape[1] <= 0:
        return _empty_bar()
    h, w = int(arr.shape[0]), int(arr.shape[1])
    if color_order.upper() == "BGR":
        b = arr[:, :, 0].astype(np.int16)
        g = arr[:, :, 1].astype(np.int16)
        r = arr[:, :, 2].astype(np.int16)
    else:
        r = arr[:, :, 0].astype(np.int16)
        g = arr[:, :, 1].astype(np.int16)
        b = arr[:, :, 2].astype(np.int16)
    if str(kind).lower() == "mp":
        # 蓝条：B 明显高于 R 且亮度足够，兼容偏青蓝的蓝条，排除白字与灰底
        mask = (b >= 120) & ((b - r) >= 40) & (b >= g - 15)
    else:
        # 血条：R 明显高于 G/B，排除白字、黄字与灰黑底
        max_gb = np.maximum(g, b)
        mask = (r >= 120) & ((r - max_gb) >= 40)
    col_hits = mask.sum(axis=0)
    min_rows = max(1, int(round(h * 0.20)))
    valid = col_hits >= min_rows
    idxs = np.flatnonzero(valid)
    # 孤立 1px 远离左端的噪点（如空条右端杂点）视为无有效色条，防止空条误判为 100%
    if w >= 8 and idxs.size == 1 and int(idxs[0]) > 2:
        idxs = idxs[:0]
    if idxs.size == 0:
        # 黑屏/切图/纯色遮挡时既无血蓝条像素也无白字与边框对比度，返回 ok=False 避免 0% 误喝药；
        # 真实 0% 空条仍保留白色数字或边框亮灰轮廓，照常返回 pct=0.0。
        rgb = arr[:, :, :3]
        if int(rgb.max()) < 35 or float(rgb.std()) < 6.0:
            return _empty_bar()
        return {"ok": True, "cur": None, "max": None, "pct": 0.0,
                "text": "color:0.0%"}
    # 过滤最右端 1px 孤立杂点：最右有效列需在左侧 2px 内有邻近有效列（除非总宽很小）
    right_x = int(idxs[-1])
    if idxs.size >= 2 and w >= 8:
        for k in range(idxs.size - 1, -1, -1):
            x = int(idxs[k])
            if k > 0 and (x - int(idxs[k - 1])) <= 2:
                right_x = x
                break
        else:
            # 全部为分散孤立单列噪点时，仅保留靠近左端的有效像素，否则视为空条
            if int(idxs[0]) > 2:
                rgb = arr[:, :, :3]
                if int(rgb.max()) < 35 or float(rgb.std()) < 6.0:
                    return _empty_bar()
                return {"ok": True, "cur": None, "max": None, "pct": 0.0,
                        "text": "color:0.0%"}
            right_x = int(idxs[0])
    pct = max(0.0, min(100.0, (right_x + 1) * 100.0 / float(w)))
    return {"ok": True, "cur": None, "max": None,
            "pct": round(float(pct), 2), "text": f"color:{pct:.1f}%"}


def build_state(hp, mp, hp_zone_set: bool, mp_zone_set: bool,
                ts: float | None = None, enabled: bool = True) -> dict:
    """组装写入 hpmp_state.json 的完整状态。"""
    def _bar(v):
        base = _empty_bar()
        if isinstance(v, dict):
            base.update({k: v.get(k) for k in ("ok", "cur", "max", "pct", "text")
                         if k in v})
        return base
    return {
        "ts": float(ts if ts is not None else time.time()),
        "updated_at": time.time(),
        "enabled": bool(enabled),
        "hp": _bar(hp),
        "mp": _bar(mp),
        "hp_zone_set": bool(hp_zone_set),
        "mp_zone_set": bool(mp_zone_set),
    }


_VITAL_JSON_BACKUP_S = 1.0
_VITAL_JSON_BACKUP_ENABLED = os.environ.get("YSD_JSON_BACKUP", "").strip().lower() in ("1", "true", "yes", "on")
_VITAL_LAST_DISK_AT: dict[str, float] = {}


def write_state(payload: dict, path: str | None = None) -> None:
    """优先零延迟写入共享内存；JSON 文件按 1s 冷备（SHM 不可用时立即原子写盘）。"""
    from . import shm_ipc as _shm_ipc
    target = path or vital_state_path()
    shm_ok = _shm_ipc.write_channel(target, payload, size=32768)
    if shm_ok and not _VITAL_JSON_BACKUP_ENABLED:
        return
    now = time.monotonic()
    if shm_ok and (now - _VITAL_LAST_DISK_AT.get(target, 0.0)) < _VITAL_JSON_BACKUP_S:
        return
    tmp = target + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, allow_nan=False)
            fh.flush()
        os.replace(tmp, target)
        _VITAL_LAST_DISK_AT[target] = now
    except (OSError, TypeError, ValueError):
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


class VitalWorker(QObject):
    """后台血蓝条识别线程：默认像素色条极速模式，可选 OCR 模式（只处理最新帧）。"""

    updated = Signal(dict)
    warning = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self._pending_lock = threading.Lock()
        self._pending_ev = threading.Event()
        self._pending: dict | None = None
        self._stop = False
        self._reader = None
        self._init_failed = False
        self._warned: set[str] = set()
        self._ocr_cache: dict[str, dict] = {}

    def submit(self, payload: dict) -> None:
        with self._pending_lock:
            self._pending = payload
        self._pending_ev.set()

    def shutdown(self) -> None:
        self._stop = True
        self._pending_ev.set()

    def _warn_once(self, text: str) -> None:
        if text not in self._warned:
            self._warned.add(text)
            self.warning.emit(text)

    def _get_reader(self):
        if self._reader is not None:
            return self._reader
        if self._init_failed:
            return None
        try:
            import easyocr
        except Exception as exc:  # noqa: BLE001 - 缺依赖只提示不崩
            self._init_failed = True
            self._warn_once(
                f"[吃药] OCR 不可用：未安装 easyocr（{exc}）；自动吃药不生效")
            return None
        try:
            # P1: EasyOCR 强制走 CPU，避免与 DetectWorker 的 YOLO 争抢同一块 GPU 的 CUDA 流同步
            self._reader = easyocr.Reader(["en"], gpu=False, verbose=False)
        except Exception as exc:  # noqa: BLE001 - 模型损坏/下载失败等
            self._init_failed = True
            self._warn_once(
                f"[吃药] OCR 初始化失败：{type(exc).__name__}: {exc}；自动吃药不生效")
            return None
        return self._reader

    @staticmethod
    def _prepare(crop):
        import cv2
        import numpy as np
        if crop is None or getattr(crop, "size", 0) == 0:
            return None
        img = np.ascontiguousarray(crop)
        if img.ndim == 2:
            img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
        elif img.shape[2] >= 4:
            img = img[:, :, :3]
        return cv2.resize(img, None, fx=OCR_UPSCALE, fy=OCR_UPSCALE,
                          interpolation=cv2.INTER_CUBIC)

    @staticmethod
    def _crop_diff(prev_crop, cur_crop) -> float:
        if prev_crop is None or cur_crop is None:
            return 999.0
        if getattr(prev_crop, "shape", None) != getattr(cur_crop, "shape", None):
            return 999.0
        if getattr(prev_crop, "dtype", None) != getattr(cur_crop, "dtype", None):
            return 999.0
        try:
            import cv2
            return float(cv2.absdiff(prev_crop, cur_crop).mean())
        except Exception:
            try:
                import numpy as np
                return float(np.abs(prev_crop.astype(np.int16) - cur_crop.astype(np.int16)).mean())
            except Exception:
                return 999.0

    def _read_one_cached(self, key: str, reader, crop) -> dict:
        """血蓝条像素未变化且未到保底复检间隔时直接复用上次成功 OCR 结果。"""
        now = time.monotonic()
        entry = self._ocr_cache.get(key)
        if (entry is not None
                and isinstance(entry.get("res"), dict)
                and entry["res"].get("ok")
                and (now - float(entry.get("at") or 0.0)) < OCR_RECHECK_MAX_S
                and self._crop_diff(entry.get("crop"), crop) < OCR_DIFF_THRESHOLD):
            return dict(entry["res"])
        res = self._read_one(reader, crop)
        if res.get("ok") and crop is not None:
            try:
                self._ocr_cache[key] = {"crop": crop.copy(), "res": dict(res), "at": now}
            except Exception:
                self._ocr_cache.pop(key, None)
        else:
            self._ocr_cache.pop(key, None)
        return res

    @staticmethod
    def _extract_text(res) -> str:
        parts = []
        for item in (res or []):
            if isinstance(item, (list, tuple)):
                t = item[1] if len(item) >= 2 else (item[0] if item else "")
            else:
                t = item
            s = str(t).strip()
            if s:
                parts.append(s)
        return " ".join(parts)

    def _read_one(self, reader, crop) -> dict:
        img = self._prepare(crop)
        if img is None:
            return _empty_bar()
        text = ""
        parsed = None
        # 单行血蓝条数字区优先走 recognize（跳过最耗 CPU 的 CRAFT 文本检测网络），
        # 未解析出 cur/max 时无缝回退完整 readtext，保证零识别精度损失。
        if hasattr(reader, "recognize"):
            try:
                rec = reader.recognize(img, allowlist=OCR_ALLOWLIST, detail=1)
                text = self._extract_text(rec)
                parsed = parse_bar_text(text)
            except Exception:
                parsed = None
        if parsed is None:
            try:
                try:
                    res = reader.readtext(img, detail=1, allowlist=OCR_ALLOWLIST)
                except TypeError:
                    res = reader.readtext(img, detail=1)
            except Exception as exc:  # noqa: BLE001
                self._warn_once(f"[吃药] OCR 识别失败：{type(exc).__name__}: {exc}")
                return _empty_bar()
            text = self._extract_text(res)
            parsed = parse_bar_text(text)
        if parsed is None:
            return {"ok": False, "cur": None, "max": None, "pct": None,
                    "text": text[:64]}
        cur, mx, pct = parsed
        return {"ok": True, "cur": cur, "max": mx,
                "pct": round(float(pct), 2), "text": text[:64]}

    def run(self) -> None:
        # H8: 限制 OCR 后台线程的 OpenCV/PyTorch 线程池，避免与 GUI/YOLO 争抢 CPU
        try:
            import cv2
            cv2.setNumThreads(1)
        except Exception:
            pass
        try:
            import torch
            torch.set_num_threads(min(4, max(1, (os.cpu_count() or 4) // 2)))
        except Exception:
            pass
        while not self._stop:
            with self._pending_lock:
                payload = self._pending
                self._pending = None
                if payload is None:
                    self._pending_ev.clear()
            if payload is None:
                self._pending_ev.wait(timeout=0.05)
                continue
            hp_crop = payload.get("hp_crop")
            mp_crop = payload.get("mp_crop")
            if hp_crop is None and mp_crop is None:
                continue
            mode = str(payload.get("mode") or "color").strip().lower()
            if mode == "ocr":
                reader = self._get_reader()
                if reader is None:
                    continue
                hp = self._read_one_cached("hp", reader, hp_crop) if hp_crop is not None else None
                mp = self._read_one_cached("mp", reader, mp_crop) if mp_crop is not None else None
            else:
                color_order = str(payload.get("color_order") or "RGB")
                hp = (measure_color_bar(hp_crop, "hp", color_order)
                      if hp_crop is not None else None)
                mp = (measure_color_bar(mp_crop, "mp", color_order)
                      if mp_crop is not None else None)
            try:
                self.updated.emit({
                    "ts": time.time(),
                    "seq": payload.get("seq"),
                    "hp": hp,
                    "mp": mp,
                })
            except Exception:  # noqa: BLE001
                pass
