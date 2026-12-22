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
import time

from PySide6.QtCore import QObject, Signal

from .paths import app_dir

VITAL_STATE_NAME = "hpmp_state.json"
OCR_UPSCALE = 2.0


def vital_state_path() -> str:
    """脚本读取的 OCR 状态文件路径（与 key_config.json 同目录）。"""
    return os.path.join(app_dir(), VITAL_STATE_NAME)


def _empty_bar():
    return {"ok": False, "cur": None, "max": None, "pct": None, "text": ""}


def parse_bar_text(text):
    """从 OCR 文本解析 (当前值, 最大值, 百分比)；解析失败返回 None。

    支持 ``HP [444/444]``、``MP [113/113]``、``444/444`` 等；
    兼容 OCR 常见混淆：O/o→0，数字之间的 l/I/| 当斜杠。
    """
    if not text:
        return None
    s = str(text).strip().replace(" ", "")
    m = re.search(r"(\d{1,7})\s*/\s*(\d{1,7})", s)
    if m is None:
        s2 = s.replace("O", "0").replace("o", "0")
        s2 = re.sub(r"(?<=[0-9])[lI|](?=[0-9])", "/", s2)
        s2 = re.sub(r"(?<=[0-9])\\\\(?=[0-9])", "/", s2)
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


def write_state(payload: dict, path: str | None = None) -> None:
    """原子写入状态文件；失败只抛 OSError，由调用方决定是否记日志。"""
    target = path or vital_state_path()
    tmp = target + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False)
        fh.flush()
    os.replace(tmp, target)


class VitalWorker(QObject):
    """后台 OCR 线程：只处理最新一次提交（旧帧直接丢弃，不排队积压）。"""

    updated = Signal(dict)
    warning = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self._pending: dict | None = None
        self._stop = False
        self._reader = None
        self._init_failed = False
        self._warned: set[str] = set()

    def submit(self, payload: dict) -> None:
        self._pending = payload

    def shutdown(self) -> None:
        self._stop = True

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
            import torch
            use_gpu = bool(torch.cuda.is_available())
            self._reader = easyocr.Reader(["en"], gpu=use_gpu, verbose=False)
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

    def _read_one(self, reader, crop) -> dict:
        img = self._prepare(crop)
        if img is None:
            return _empty_bar()
        try:
            res = reader.readtext(img, detail=1)
        except Exception as exc:  # noqa: BLE001
            self._warn_once(f"[吃药] OCR 识别失败：{type(exc).__name__}: {exc}")
            return _empty_bar()
        text = " ".join(str(t).strip() for _, t, _ in (res or [])
                        if str(t).strip())
        parsed = parse_bar_text(text)
        if parsed is None:
            return {"ok": False, "cur": None, "max": None, "pct": None,
                    "text": text[:64]}
        cur, mx, pct = parsed
        return {"ok": True, "cur": cur, "max": mx,
                "pct": round(float(pct), 2), "text": text[:64]}

    def run(self) -> None:
        while not self._stop:
            payload = self._pending
            self._pending = None
            if payload is None:
                time.sleep(0.03)
                continue
            hp_crop = payload.get("hp_crop")
            mp_crop = payload.get("mp_crop")
            if hp_crop is None and mp_crop is None:
                continue
            reader = self._get_reader()
            if reader is None:
                continue
            hp = self._read_one(reader, hp_crop) if hp_crop is not None else None
            mp = self._read_one(reader, mp_crop) if mp_crop is not None else None
            try:
                self.updated.emit({
                    "ts": time.time(),
                    "seq": payload.get("seq"),
                    "hp": hp,
                    "mp": mp,
                })
            except Exception:  # noqa: BLE001
                pass
