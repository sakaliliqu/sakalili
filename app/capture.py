"""屏幕区域抓取 (mss)。"""

from __future__ import annotations

import numpy as np


class ScreenCapturer:
    """抓取物理像素区域，返回 RGB numpy 数组。"""

    def __init__(self) -> None:
        import mss  # 延迟导入，便于给出友好报错

        self._mss_mod = mss
        self._sct = mss.mss()
        self._closed = False

    def __enter__(self) -> "ScreenCapturer":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _recreate_sct(self) -> None:
        old = self._sct
        self._sct = None
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        self._sct = self._mss_mod.mss()

    def grab(self, region: dict) -> np.ndarray:
        """region: {"left", "top", "width", "height"}，物理像素。"""
        if self._closed or self._sct is None:
            raise RuntimeError("ScreenCapturer 已关闭")
        if not isinstance(region, dict):
            raise ValueError("region 必须为 dict")
        w = int(region.get("width", 0))
        h = int(region.get("height", 0))
        if w <= 0 or h <= 0:
            raise ValueError(f"抓取区域尺寸无效: width={w}, height={h}")
        try:
            shot = self._sct.grab(region)
        except Exception:
            # UAC/锁屏/分辨率切换可能导致 Win32 GDI DC 句柄失效，重建 mss 实例重试一次
            self._recreate_sct()
            shot = self._sct.grab(region)
        frame = np.asarray(shot, dtype=np.uint8)  # BGRA
        return frame[:, :, [2, 1, 0]]  # -> RGB

    def close(self) -> None:
        self._closed = True
        sct = self._sct
        self._sct = None
        if sct is not None:
            try:
                sct.close()
            except Exception:
                pass
