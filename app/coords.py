"""UM 屏幕点 -> 串口绝对坐标的统一换算。

主程序转发（``ugp1_bridge``）与脚本路径（``InputCore.move_to_screen``）都调用
这里，避免两处各写一份换算导致基准不一致。

坐标口径
--------
* ``screen_point``：本机桌面绝对坐标（Moonlight 窗口内）。
* ``client_rect``：Moonlight 窗口客户区 ``[left, top, w, h]``，桌面绝对坐标。
* ``frame_size``：采集流/目标画面尺寸 ``[w, h]``，可能为空。
* 输出：串口绝对坐标 ``0~32767``，``16384`` 为画面中心。

Moonlight 按等比缩放把画面放进客户区；宽高比不一致时会留黑边，因此有
``frame_size`` 时先算画面的实际显示区域，再按该区域归一化。
"""

from __future__ import annotations

import math

ABS_MAX = 32767


def round_half_up(x: float) -> int:
    """P2-H2: 传统四舍五入 floor(x + 0.5)，消除 .5 处银行家舍入的奇偶偏移。"""
    return int(math.floor(float(x) + 0.5))


def _rect4(value) -> tuple[float, float, float, float] | None:
    """把 [left, top, w, h] 转成浮点四元组；无效返回 None。"""
    if not isinstance(value, (list, tuple)) or len(value) < 4:
        return None
    try:
        left, top, w, h = (float(value[i]) for i in range(4))
    except (TypeError, ValueError):
        return None
    if w <= 0 or h <= 0:
        return None
    return left, top, w, h


def _pair(value) -> tuple[float, float] | None:
    """把 [w, h] 转成浮点二元组；无效返回 None。"""
    if not isinstance(value, (list, tuple)) or len(value) < 2:
        return None
    try:
        w, h = float(value[0]), float(value[1])
    except (TypeError, ValueError):
        return None
    if w <= 0 or h <= 0:
        return None
    return w, h


def content_rect(client_rect, frame_size=None
                 ) -> tuple[float, float, float, float] | None:
    """画面在客户区里的实际显示区域 ``(left, top, w, h)``，处理 aspect-fit 黑边。

    ``frame_size`` 缺失/无效时退回整块客户区（与旧行为一致）。
    ``client_rect`` 无效时返回 None。
    """
    rect = _rect4(client_rect)
    if rect is None:
        return None
    left, top, w, h = rect
    frame = _pair(frame_size)
    if frame is None:
        return left, top, w, h
    fw, fh = frame
    scale = min(w / fw, h / fh)
    cw = fw * scale
    ch = fh * scale
    return left + (w - cw) / 2.0, top + (h - ch) / 2.0, cw, ch


def screen_point_to_abs(point, client_rect, frame_size=None
                        ) -> tuple[int, int] | None:
    """屏幕点 -> 串口绝对坐标（0~32767，16384 为中心），越界 clamp。

    无法可靠换算（缺客户区/尺寸无效/点非法）时返回 None，调用方不应猜。
    """
    box = content_rect(client_rect, frame_size)
    if box is None:
        return None
    left, top, w, h = box
    try:
        sx, sy = float(point[0]), float(point[1])
    except (TypeError, ValueError, IndexError):
        return None
    nx = round_half_up((sx - left) / w * ABS_MAX)
    ny = round_half_up((sy - top) / h * ABS_MAX)
    return max(0, min(ABS_MAX, nx)), max(0, min(ABS_MAX, ny))