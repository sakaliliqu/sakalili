"""USB UVC 采集卡（MS2130 系列）抓取：OpenCV + DirectShow。

本机实测（设备名 ``USB3 Video``，``VID_345F&PID_2130``）：

- 支持的分辨率：1920x1080、1600x1200、1360x768、1280x1024、1280x960、
  1280x720、1024x768、800x600、720x576、720x480、640x480；
- 支持的像素格式：``yuyv422`` 与 ``mjpeg``，帧率 10~60；
- 默认用 MJPG 1920x1080@60：1080p YUY2 带宽大，本机实测读出纯黑，
  MJPG 同样分辨率能正常出帧。注意 OpenCV DirectShow 实测常协商成 YUY2，
  但 1080p60 仍能稳定出帧（见下）。
- HDMI 输入没有信号时，设备仍会出帧，但画面是均匀纯黑（不是报错）。

``grab()`` 返回 **RGB** numpy 数组，与 :class:`app.capture.ScreenCapturer`
一致，可直接交给 ``DisplayWidget.set_frame``；``grab_bgr()`` 返回原生 BGR 帧，
供共享内存发布端省掉两次全帧色彩转换。
"""

from __future__ import annotations

import threading

import numpy as np

DEFAULT_INDEX = 0
DEFAULT_WIDTH = 1920
DEFAULT_HEIGHT = 1080
DEFAULT_FPS = 60
DEFAULT_FOURCC = "MJPG"

# 由 ffmpeg `-list_options` 实测枚举（两种像素格式都支持这些档位）。
SUPPORTED_RESOLUTIONS = (
    (1920, 1080), (1600, 1200), (1360, 768), (1280, 1024), (1280, 960),
    (1280, 720), (1024, 768), (800, 600), (720, 576), (720, 480), (640, 480),
)
SUPPORTED_PIXEL_FORMATS = ("MJPG", "YUY2")


class CameraError(RuntimeError):
    """采集卡打开 / 读帧失败。"""


def _fourcc_text(value) -> str:
    try:
        v = int(value)
    except (TypeError, ValueError):
        return str(value or "")
    if v <= 0:
        return ""
    try:
        return "".join(chr((v >> (8 * i)) & 0xFF) for i in range(4)).strip("\x00")
    except Exception:
        return ""


class CameraCapturer:
    """按索引打开 UVC 采集卡，返回 RGB 帧（BGR 已翻转）。"""

    def __init__(self, index: int = DEFAULT_INDEX,
                 width: int = DEFAULT_WIDTH, height: int = DEFAULT_HEIGHT,
                 fps: int = DEFAULT_FPS, fourcc: str = DEFAULT_FOURCC,
                 backend: int | None = None) -> None:
        import cv2  # 延迟导入，便于给出友好报错

        self._lock = threading.Lock()
        self._cv2 = cv2
        self.index = int(index)
        api = cv2.CAP_DSHOW if backend is None else int(backend)
        self._cap = cv2.VideoCapture(self.index, api)
        if not self._cap.isOpened():
            self._cap.release()
            raise CameraError(
                f"打不开采集卡（index={self.index}）。"
                "请确认设备已插好、没有被其它程序占用，或换一个 USB 口后重试")
        try:
            # DirectShow 下 MJPG 必须显式指定，否则默认可能协商成 YUY2
            self._cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*fourcc))
            self._cap.set(cv2.CAP_PROP_FRAME_WIDTH, int(width))
            self._cap.set(cv2.CAP_PROP_FRAME_HEIGHT, int(height))
            self._cap.set(cv2.CAP_PROP_FPS, int(fps))
            # 部分驱动首帧较慢，先丢弃几帧让格式真正生效
            for _ in range(3):
                self._cap.read()
            self._info = {
                "index": self.index,
                "width": int(self._cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0),
                "height": int(self._cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0),
                "fps": float(self._cap.get(cv2.CAP_PROP_FPS) or 0.0),
                "fourcc": _fourcc_text(self._cap.get(cv2.CAP_PROP_FOURCC)),
            }
        except Exception:
            try:
                self._cap.release()
            except Exception:
                pass
            raise

    def info(self) -> dict:
        """实际协商到的分辨率 / 帧率 / 像素格式（不是申请值）。"""
        with self._lock:
            return dict(self._info)

    def set_fps(self, fps: int) -> float:
        """运行时请求切换采集帧率（DirectShow 重新协商）；返回切换后上报的实际帧率。

        若驱动不支持在线重协商，get(CAP_PROP_FPS) 会保持旧值或返回 0，
        调用方可据此 close 后按新 fps 重开采集卡。
        """
        target = int(fps)
        with self._lock:
            if target <= 0:
                return float(self._info.get("fps") or 0.0)
            try:
                self._cap.set(self._cv2.CAP_PROP_FPS, target)
            except Exception:
                pass
            try:
                got = float(self._cap.get(self._cv2.CAP_PROP_FPS) or 0.0)
            except Exception:
                got = 0.0
            if got > 0:
                self._info["fps"] = got
            return got

    def grab(self) -> np.ndarray:
        return self._read(bgr=False)

    def grab_bgr(self) -> np.ndarray:
        """直接返回 OpenCV 原生 BGR 帧（连续），供共享内存发布端使用。

        发布端只需要 BGR，走本方法可省掉「翻成 RGB 再转回 BGR」两次全帧转换。
        """
        return self._read(bgr=True)

    def _read(self, bgr: bool) -> np.ndarray:
        with self._lock:
            ok, frame = self._cap.read()
        if not ok or frame is None or getattr(frame, "size", 0) == 0:
            raise CameraError("采集卡读帧失败（可能没有输入信号或设备被占用）")
        if bgr:
            # read() 每次返回新数组，可直接交出；仅保证内存连续
            return frame if frame.flags["C_CONTIGUOUS"] else np.ascontiguousarray(frame)
        # OpenCV 给的是 BGR，这里翻成 RGB 供 DisplayWidget / 识别链路使用；
        # 用 cv2.cvtColor 整帧转换，比 numpy 负步长切片快 4~5 倍。
        return self._cv2.cvtColor(frame, self._cv2.COLOR_BGR2RGB)

    def close(self) -> None:
        with self._lock:
            try:
                self._cap.release()
            except Exception:
                pass
