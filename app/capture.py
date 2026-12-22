"""屏幕区域抓取 (mss)。"""

from __future__ import annotations

import numpy as np


class ScreenCapturer:
    """抓取物理像素区域，返回 RGB numpy 数组。"""

    def __init__(self) -> None:
        import mss  # 延迟导入，便于给出友好报错

        self._sct = mss.mss()

    def grab(self, region: dict) -> np.ndarray:
        """region: {"left", "top", "width", "height"}，物理像素。"""
        shot = self._sct.grab(region)
        frame = np.asarray(shot, dtype=np.uint8)  # BGRA
        return frame[:, :, [2, 1, 0]]  # -> RGB

    def close(self) -> None:
        try:
            self._sct.close()
        except Exception:
            pass
