# -*- coding: utf-8 -*-
"""本地 OpenCV 测谎弹窗检测模块（低频后台线程）。

移植自 sakaliliqu/TOOL 的 dialog-validation.js 与 index.html (detectDialogs)：
1. 等比缩放画面至宽度上限 1280 并转灰度；
2. Canny(35, 100) + findContours 提取居中弹窗候选框，并对双层嵌套边框按 IoU 去重；
3. Canny(20, 60) 校验上下左右四边轮廓覆盖率 >= 70%；
4. 顶部区域 32 档多尺度模板匹配标题栏（阈值 >= 0.8）；
5. 6x8 网格纹理方差占比分类（<=0.70 为倒计时小弹框 small，>=0.75 为测谎小游戏弹框 game）；
6. 可选宽松模式：无标题命中时额外验证游戏主体宽高比与外框平滑度。
"""

from __future__ import annotations

import math
import threading
import time
from typing import Dict, Optional, Tuple

import cv2
import numpy as np
from PySide6.QtCore import QObject, Signal

ANALYSIS_MAX_WIDTH = 1280

_TITLE_W = 61
_TITLE_H = 14
_TITLE_TEMPLATE_DATA = [
    253, 254, 246, 255, 250, 254, 246, 235, 252, 247, 229, 254, 254, 254, 255, 254, 248, 255, 245, 255, 255, 253, 255, 255, 248, 255, 255, 227, 253, 255, 255, 254, 255, 236, 255, 255, 253, 248, 255, 254, 254, 255, 240, 255, 255, 255, 255, 248, 251, 255, 237, 255, 255, 254, 255, 243, 255, 255, 249, 255, 255,
    247, 252, 116, 193, 255, 211, 153, 44, 223, 168, 42, 209, 232, 254, 254, 243, 255, 244, 44, 133, 252, 255, 251, 252, 255, 255, 237, 0, 255, 170, 120, 125, 116, 133, 133, 107, 234, 255, 72, 116, 225, 141, 145, 140, 148, 251, 245, 88, 196, 255, 255, 207, 25, 224, 229, 198, 104, 255, 244, 167, 239,
    253, 249, 181, 17, 201, 58, 34, 1, 48, 29, 0, 52, 167, 213, 144, 164, 143, 161, 104, 1, 145, 144, 148, 161, 203, 255, 236, 7, 255, 93, 96, 142, 141, 143, 129, 33, 214, 255, 201, 52, 104, 59, 161, 150, 33, 168, 121, 75, 218, 246, 255, 102, 100, 105, 113, 232, 9, 206, 191, 23, 255,
    248, 254, 250, 175, 227, 247, 205, 115, 126, 176, 123, 245, 250, 199, 113, 105, 96, 103, 108, 102, 111, 117, 103, 108, 196, 157, 49, 4, 49, 124, 173, 81, 210, 106, 160, 102, 211, 254, 255, 255, 180, 105, 106, 206, 50, 160, 109, 73, 199, 255, 198, 0, 219, 167, 55, 250, 148, 148, 138, 85, 255,
    253, 206, 170, 135, 249, 67, 51, 53, 9, 28, 46, 49, 186, 254, 253, 154, 130, 109, 107, 116, 107, 102, 150, 255, 246, 231, 163, 4, 189, 236, 87, 75, 249, 230, 18, 151, 255, 202, 106, 243, 174, 105, 74, 211, 26, 170, 133, 73, 194, 246, 47, 11, 255, 223, 3, 241, 254, 247, 74, 142, 246,
    248, 165, 72, 0, 248, 224, 0, 224, 231, 238, 226, 232, 252, 253, 255, 189, 170, 159, 173, 160, 167, 172, 189, 255, 253, 255, 232, 0, 255, 137, 65, 246, 150, 210, 208, 57, 234, 227, 83, 46, 179, 108, 79, 203, 36, 169, 112, 75, 202, 107, 25, 15, 252, 255, 52, 160, 250, 233, 5, 227, 255,
    248, 254, 248, 0, 248, 247, 0, 31, 31, 29, 29, 66, 254, 251, 250, 134, 61, 73, 68, 62, 69, 66, 111, 252, 255, 248, 188, 11, 19, 192, 185, 187, 36, 134, 183, 186, 238, 255, 249, 238, 172, 99, 81, 202, 47, 163, 123, 68, 206, 194, 186, 24, 250, 255, 141, 54, 252, 135, 70, 254, 255,
    253, 247, 253, 0, 248, 252, 180, 227, 171, 235, 158, 249, 246, 254, 255, 221, 208, 199, 213, 210, 205, 211, 222, 255, 243, 151, 12, 0, 199, 129, 61, 28, 3, 4, 58, 75, 187, 253, 255, 175, 185, 120, 66, 208, 34, 166, 121, 80, 197, 255, 215, 12, 246, 255, 248, 19, 135, 1, 206, 250, 255,
    253, 254, 243, 4, 225, 225, 17, 233, 33, 233, 19, 219, 254, 253, 255, 82, 52, 39, 47, 45, 51, 42, 69, 252, 255, 237, 223, 12, 255, 245, 243, 31, 19, 20, 138, 249, 255, 254, 201, 13, 163, 105, 52, 231, 32, 169, 118, 73, 209, 252, 220, 29, 255, 255, 252, 143, 7, 107, 255, 253, 255,
    251, 254, 246, 0, 8, 173, 0, 254, 11, 223, 12, 225, 243, 254, 252, 58, 153, 220, 219, 216, 223, 157, 33, 252, 247, 254, 226, 14, 247, 233, 41, 140, 52, 164, 28, 138, 252, 254, 116, 112, 233, 203, 46, 176, 218, 239, 224, 80, 201, 255, 206, 10, 252, 255, 230, 68, 4, 39, 204, 255, 255,
    253, 249, 185, 12, 176, 148, 47, 255, 38, 218, 25, 184, 92, 249, 255, 41, 95, 144, 152, 143, 150, 110, 29, 255, 255, 251, 212, 6, 234, 21, 127, 252, 55, 178, 218, 16, 172, 240, 7, 190, 247, 87, 146, 86, 148, 249, 255, 70, 191, 255, 234, 11, 252, 155, 26, 101, 237, 80, 28, 129, 230,
    253, 254, 183, 190, 231, 43, 206, 237, 84, 236, 91, 38, 174, 254, 255, 51, 81, 129, 115, 114, 129, 74, 43, 253, 255, 222, 19, 96, 250, 223, 255, 251, 80, 178, 252, 255, 255, 216, 101, 255, 114, 130, 254, 242, 88, 224, 16, 45, 244, 255, 211, 24, 145, 60, 184, 239, 255, 255, 137, 45, 185,
    253, 251, 253, 254, 255, 255, 254, 255, 252, 254, 253, 255, 254, 252, 253, 255, 255, 244, 255, 255, 251, 255, 253, 254, 255, 252, 255, 253, 255, 251, 255, 247, 248, 255, 250, 241, 254, 255, 251, 254, 254, 255, 253, 255, 255, 252, 251, 252, 255, 255, 250, 255, 253, 255, 255, 251, 250, 255, 255, 248, 255,
    247, 253, 254, 254, 250, 253, 253, 253, 250, 253, 253, 247, 254, 254, 254, 253, 254, 253, 252, 253, 254, 249, 254, 253, 250, 253, 247, 253, 254, 253, 254, 252, 254, 246, 254, 253, 247, 253, 254, 252, 254, 252, 254, 251, 254, 253, 254, 253, 254, 251, 254, 249, 254, 251, 251, 253, 254, 249, 253, 253, 253,
]

Rect = Tuple[int, int, int, int]  # (x, y, width, height)

KIND_LABELS = {
    "game": "测谎小游戏弹框",
    "small": "倒计时弹框",
    "popup": "测谎弹框（标题命中）",
}


def _longest_true_run(mask: np.ndarray) -> Optional[Tuple[int, int]]:
    best: Optional[Tuple[int, int]] = None
    start = 0
    n = len(mask)
    for i in range(n + 1):
        if i == n or not mask[i]:
            if i > start and (best is None or (i - start) > (best[1] - best[0])):
                best = (start, i)
            start = i + 1
    return best


def _to_gray(image: np.ndarray, color_order: str = "RGB") -> np.ndarray:
    if image.ndim == 2:
        return image
    if image.ndim == 3 and image.shape[2] == 1:
        return image[:, :, 0]
    order = str(color_order or "RGB").upper()
    if image.shape[2] == 4:
        code = cv2.COLOR_BGRA2GRAY if order == "BGR" else cv2.COLOR_RGBA2GRAY
        return cv2.cvtColor(image, code)
    code = cv2.COLOR_BGR2GRAY if order == "BGR" else cv2.COLOR_RGB2GRAY
    return cv2.cvtColor(image, code)


def _scale_rect(rect: Optional[Rect], inv_scale: float) -> Optional[Rect]:
    if rect is None or inv_scale == 1.0:
        return rect
    x, y, w, h = rect
    return (round(x * inv_scale), round(y * inv_scale),
            round(w * inv_scale), round(h * inv_scale))


def _rect_iou_xywh(a: Rect, b: Rect) -> float:
    ax1, ay1, aw, ah = a
    bx1, by1, bw, bh = b
    ax2, ay2 = ax1 + aw, ay1 + ah
    bx2, by2 = bx1 + bw, by1 + bh
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0, ix2 - ix1), max(0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    union = aw * ah + bw * bh - inter
    return float(inter) / float(union) if union > 0 else 0.0


def centered(rect: Rect, cols: int, rows: int) -> bool:
    x, y, w, h = rect
    return (abs(x + w / 2.0 - cols / 2.0) <= 0.06 * cols
            and abs(y + h / 2.0 - rows / 2.0) <= 0.15 * rows)


class DialogValidator:
    """冒险岛测谎/倒计时弹窗校验与分类器。"""

    def __init__(self) -> None:
        base = np.array(_TITLE_TEMPLATE_DATA, dtype=np.uint8).reshape((_TITLE_H, _TITLE_W))
        scales = [0.5 + 0.05 * i for i in range(31)] + [1280.0 / 1366.0]
        self.templates = []
        for s in scales:
            resized = cv2.resize(base, (0, 0), fx=s, fy=s, interpolation=cv2.INTER_LINEAR)
            blurred = cv2.GaussianBlur(resized, (3, 3), 0.7)
            self.templates.append(blurred)

    def has_title(self, gray: np.ndarray, rect: Rect) -> bool:
        return self.find_title(gray, rect) is not None

    def find_title(self, gray: np.ndarray, rect: Optional[Rect]) -> Optional[Rect]:
        if not rect:
            return None
        rows, cols = gray.shape[:2]
        x, y, w, h = rect
        x0 = max(0, x - round(0.10 * w))
        y0 = max(0, y - round(0.55 * h))
        x1 = min(cols, x + round(0.65 * w))
        y1 = min(rows, y + round(0.14 * h))
        if x1 <= x0 or y1 <= y0:
            return None
        roi = gray[y0:y1, x0:x1]
        blurred = cv2.GaussianBlur(roi, (3, 3), 0.7)
        rh, rw = blurred.shape[:2]
        for tpl in self.templates:
            th, tw = tpl.shape[:2]
            if tw > rw or th > rh:
                continue
            res = cv2.matchTemplate(blurred, tpl, cv2.TM_CCOEFF_NORMED)
            _, max_val, _, max_loc = cv2.minMaxLoc(res)
            if max_val >= 0.8:
                return (x0 + max_loc[0], y0 + max_loc[1], tw, th)
        return None

    def texture_coverage(self, gray: np.ndarray, rect: Rect) -> float:
        rows, cols = gray.shape[:2]
        x, y, w, h = rect
        x0 = max(0, x + math.floor(0.08 * w))
        y0 = max(0, y + math.floor(0.12 * h))
        x1 = min(cols, x + math.floor(0.92 * w))
        y1 = min(rows, y + math.floor(0.82 * h))
        if x1 <= x0 or y1 <= y0:
            return 0.0
        roi = gray[y0:y1, x0:x1]
        resized = cv2.resize(roi, (160, 120), interpolation=cv2.INTER_AREA)
        norm = cv2.normalize(resized, None, 0, 255, cv2.NORM_MINMAX)
        blocks = norm.astype(np.float64).reshape(6, 20, 8, 20).transpose(0, 2, 1, 3).reshape(48, 400)
        variances = np.var(blocks, axis=1)
        return float(np.sum(variances > 324.0) / 48.0)

    def has_four_sides(self, gray: np.ndarray, rect: Rect, margin_ratio: float = 0.015) -> bool:
        rows, cols = gray.shape[:2]
        x, y, w, h = rect
        q = max(4 if margin_ratio == 0.025 else 2, round(w * margin_ratio))
        x0 = max(0, x - q)
        y0 = max(0, y - q)
        x1 = min(cols, x + w + q)
        y1 = min(rows, y + h + q)
        if x1 <= x0 or y1 <= y0:
            return False
        roi = gray[y0:y1, x0:x1]
        edges = cv2.Canny(roi, 20, 60)
        eh, ew = edges.shape[:2]
        left = x - x0
        top = y - y0
        right = left + w
        bottom = top + h

        def check_side(start: int, end: int, fixed: int, horizontal: bool) -> bool:
            if end <= start:
                return False
            lo = max(0, fixed - q)
            hi = min(eh if horizontal else ew, fixed + q + 1)
            s_lo = max(0, start)
            s_hi = min(ew if horizontal else eh, end)
            if hi <= lo or s_hi <= s_lo:
                return False
            if horizontal:
                hits = np.count_nonzero(np.any(edges[lo:hi, s_lo:s_hi] > 0, axis=0))
            else:
                hits = np.count_nonzero(np.any(edges[s_lo:s_hi, lo:hi] > 0, axis=1))
            return (hits / (end - start)) >= 0.7

        return (
            check_side(left + q, right - q, top, True)
            and check_side(left + q, right - q, bottom, True)
            and check_side(top + q, bottom - q, left, False)
            and check_side(top + q, bottom - q, right, False)
        )

    def game_body_rect(self, gray: np.ndarray, rect: Rect) -> Optional[Rect]:
        x, y, w, h = rect
        if w <= 0 or h <= 0:
            return None
        roi = gray[y : y + h, x : x + w]
        if roi.size == 0:
            return None
        if w > 900:
            work = cv2.resize(roi, (750, max(1, round(750 * h / w))))
        else:
            work = roi.copy()
        work = cv2.normalize(work, None, 0, 255, cv2.NORM_MINMAX).astype(np.int16)
        wh, ww = work.shape[:2]
        col_lo = ww // 10
        col_hi = (9 * ww) // 10
        if col_hi - col_lo <= 1:
            return None
        row_diff = np.abs(np.diff(work[:, col_lo:col_hi], axis=1)) > 7
        row_active = np.mean(row_diff, axis=1) > 0.12
        row_run = _longest_true_run(row_active)
        if not row_run or row_run[1] - row_run[0] <= 1:
            return None
        col_diff = np.abs(np.diff(work[row_run[0] : row_run[1], :], axis=0)) > 7
        col_active = np.mean(col_diff, axis=0) > 0.12
        col_run = _longest_true_run(col_active)
        if not col_run:
            return None
        p = round(row_run[0] * h / wh)
        h_end = round(row_run[1] * h / wh)
        x_off = round(col_run[0] * w / ww)
        body_w = round(col_run[1] * w / ww) - x_off
        body_h = h_end - p
        if body_h <= 0:
            return None
        if body_w >= 0.97 * w and body_h >= 0.97 * h and 1.35 <= (w / h) <= 1.65:
            pad = max(1, round(w / 750))
            return (x + pad, y + pad, w - 2 * pad, h - 2 * pad)
        if body_w >= 0.85 * w and body_h >= 0.65 * h and 1.35 <= (body_w / body_h) <= 1.65:
            return (x + x_off, y + p, body_w, body_h)
        return None

    def has_panel(self, gray: np.ndarray, rect: Rect) -> bool:
        rows, cols = gray.shape[:2]
        x, y, w, h = rect
        margin = max(4, round(0.025 * w))
        if (
            x < margin
            or y < margin
            or x + w + margin > cols
            or y + h + margin > rows
            or not self.has_four_sides(gray, rect, 0.025)
        ):
            return False
        b = max(4, round(0.012 * w))
        strips = [
            (x - b, y + b, x - 1, y + h - b, False),
            (x + w + 1, y + b, x + w + b, y + h - b, False),
            (x + b, y - b, x + w - b, y - 1, True),
            (x + b, y + h + 1, x + w - b, y + h + b, True),
        ]
        smooth_count = 0
        for sx0, sy0, sx1, sy1, horizontal in strips:
            length = (sx1 - sx0) if horizontal else (sy1 - sy0)
            thickness = (sy1 - sy0) if horizontal else (sx1 - sx0)
            if length <= 0 or thickness < 2:
                return False
            if horizontal:
                patch = gray[sy0 : sy0 + thickness, sx0 : sx0 + length].astype(np.float64)
            else:
                patch = gray[sy0 : sy0 + length, sx0 : sx0 + thickness].T.astype(np.float64)
            pair_means = 0.5 * (patch[:-1, :] + patch[1:, :])
            if np.min(np.std(pair_means, axis=1)) > 6.0:
                return False
            medians = np.median(patch, axis=0)
            if np.std(medians) <= 8.0:
                smooth_count += 1
        return smooth_count >= 3

    def classify_with_verified_sides(
        self, gray: np.ndarray, rect: Rect, verify_panel: bool
    ) -> Optional[str]:
        cov = self.texture_coverage(gray, rect)
        if cov <= 0.70:
            kind = "small"
        elif cov >= 0.75:
            kind = "game"
        else:
            return None
        if not verify_panel:
            return kind
        body = self.game_body_rect(gray, rect) if kind == "game" else rect
        return kind if (body is not None and self.has_panel(gray, body)) else None


def detect_dialogs(
    image: np.ndarray,
    validator: Optional[DialogValidator] = None,
    loose_popup: bool = False,
    color_order: str = "RGB",
) -> Dict[str, Optional[Rect]]:
    if validator is None:
        validator = DialogValidator()
    gray = _to_gray(image, color_order=color_order)
    rows, cols = gray.shape[:2]
    edges = cv2.Canny(gray, 35, 100)
    contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)

    small_rect: Optional[Rect] = None
    game_rect: Optional[Rect] = None
    first_title: Optional[Rect] = None
    checked_rects: list[Rect] = []

    small_min_w = min(180, 0.08 * cols)
    small_max_w = 0.75 * cols
    small_min_h = min(160, 0.15 * rows)
    small_max_h = 0.90 * rows

    game_min_w = max(small_min_w, 0.16 * cols)
    game_max_w = 0.90 * cols
    game_min_h = min(160, 0.12 * rows)
    game_max_h = 0.90 * rows

    for cnt in contours:
        rect = cv2.boundingRect(cnt)
        x, y, w, h = rect
        if h <= 0:
            continue
        ratio = w / h
        is_small = (
            small_min_w <= w <= small_max_w
            and small_min_h <= h <= small_max_h
            and 0.90 <= ratio <= 1.65
        )
        is_game = (
            game_min_w <= w <= game_max_w
            and game_min_h <= h <= game_max_h
            and 1.05 <= ratio <= 1.65
        )
        if (not is_small and not is_game) or not centered(rect, cols, rows):
            continue
        # 重叠框合并去重：避免双层边框对同一弹窗重复跑 32 档模板匹配
        if any(_rect_iou_xywh(rect, prev) >= 0.88 for prev in checked_rects):
            continue
        checked_rects.append(rect)
        if not validator.has_four_sides(gray, rect):
            continue

        title_hit = validator.find_title(gray, rect)
        kind: Optional[str] = None
        if title_hit is not None:
            if first_title is None:
                first_title = title_hit
            cov = validator.texture_coverage(gray, rect)
            kind = "small" if cov <= 0.70 else ("game" if cov >= 0.75 else None)
        elif loose_popup:
            kind = validator.classify_with_verified_sides(gray, rect, verify_panel=True)

        if small_rect is None and is_small and kind == "small":
            small_rect = rect
        if game_rect is None and is_game and kind == "game":
            game_rect = rect
        if small_rect is not None and game_rect is not None:
            break

    return {"small": small_rect, "game": game_rect, "title": first_title}


def detect_dialogs_fullframe(
    image: np.ndarray,
    validator: Optional[DialogValidator] = None,
    loose_popup: bool = False,
    max_width: int = ANALYSIS_MAX_WIDTH,
    color_order: str = "RGB",
) -> Dict[str, object]:
    t0 = time.perf_counter()
    if image is None or getattr(image, "size", 0) == 0 or getattr(image, "ndim", 0) < 2:
        return {
            "detected": False,
            "kind": "",
            "label": KIND_LABELS.get("", "无"),
            "small": None,
            "game": None,
            "title": None,
            "title_matched": False,
            "cost_ms": 0.0,
            "analysis_size": (0, 0),
            "ts": time.time(),
        }
    h, w = image.shape[:2]
    if h <= 0 or w <= 0:
        return {
            "detected": False,
            "kind": "",
            "label": KIND_LABELS.get("", "无"),
            "small": None,
            "game": None,
            "title": None,
            "title_matched": False,
            "cost_ms": 0.0,
            "analysis_size": (0, 0),
            "ts": time.time(),
        }
    mw = int(max_width) if max_width is not None else 0
    scale = min(1.0, mw / float(w)) if (mw > 0 and w > 0) else 1.0
    if scale < 1.0:
        work_w = max(1, round(w * scale))
        work_h = max(1, round(h * scale))
        work = cv2.resize(image, (work_w, work_h), interpolation=cv2.INTER_AREA)
    else:
        work = image
        work_w, work_h = w, h

    raw = detect_dialogs(work, validator=validator, loose_popup=loose_popup,
                         color_order=color_order)
    inv = 1.0 / scale if scale > 0 else 1.0
    small_orig = _scale_rect(raw["small"], inv)
    game_orig = _scale_rect(raw["game"], inv)
    title_orig = _scale_rect(raw["title"], inv)
    if game_orig is not None:
        kind = "game"
    elif small_orig is not None:
        kind = "small"
    elif title_orig is not None:
        kind = "popup"
    else:
        kind = ""
    cost_ms = (time.perf_counter() - t0) * 1000.0
    return {
        "detected": bool(kind),
        "kind": kind,
        "label": KIND_LABELS.get(kind, "无"),
        "small": small_orig,
        "game": game_orig,
        "title": title_orig,
        "title_matched": bool(title_orig is not None),
        "cost_ms": round(float(cost_ms), 2),
        "analysis_size": (work_w, work_h),
        "ts": time.time(),
    }


class LieDetectWorker(QObject):
    """低频后台测谎弹窗检测线程：只处理最新帧，不堆积、不阻塞主线程。"""

    updated = Signal(dict)
    warning = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._pending: Optional[dict] = None
        self._event = threading.Event()
        self._stop = False
        self._validator: Optional[DialogValidator] = None
        self._loose_streak = 0
        self._gen = 0

    def submit(self, frame: np.ndarray, *, loose_popup: bool = False,
               manual: bool = False, color_order: str = "RGB") -> None:
        with self._lock:
            if self._stop:
                return
            self._pending = {
                "frame": frame,
                "loose_popup": bool(loose_popup),
                "manual": bool(manual),
                "color_order": str(color_order or "RGB"),
            }
        self._event.set()

    def reset_streak(self) -> None:
        with self._lock:
            self._gen += 1
            self._loose_streak = 0
            self._pending = None

    def shutdown(self) -> None:
        with self._lock:
            self._stop = True
            self._gen += 1
            self._pending = None
        self._event.set()

    def run(self) -> None:
        try:
            cv2.setNumThreads(1)
        except Exception:
            pass
        while not self._stop:
            self._event.wait(0.2)
            self._event.clear()
            if self._stop:
                return
            with self._lock:
                task = self._pending
                self._pending = None
                gen = self._gen
            if task is None:
                continue
            frame = task.get("frame")
            if frame is None or getattr(frame, "size", 0) == 0:
                continue
            try:
                if self._validator is None:
                    self._validator = DialogValidator()
                res = detect_dialogs_fullframe(
                    frame,
                    validator=self._validator,
                    loose_popup=bool(task.get("loose_popup", False)),
                    color_order=str(task.get("color_order") or "RGB"),
                )
                manual = bool(task.get("manual", False))
                with self._lock:
                    if self._stop or gen != self._gen:
                        continue
                    # 防抖确认：标题模板命中置信度高，1 帧即确认；
                    # 宽松模式无标题命中需连续 2 帧确认，避免普通大窗瞬间误停机。
                    if res["detected"]:
                        if res["title_matched"] or manual:
                            confirmed = True
                            self._loose_streak = 2
                        else:
                            self._loose_streak += 1
                            confirmed = self._loose_streak >= 2
                    else:
                        self._loose_streak = 0
                        confirmed = False
                res["confirmed"] = confirmed
                res["manual"] = manual
                self.updated.emit(res)
            except Exception as exc:  # noqa: BLE001 - 后台线程异常不崩界面
                try:
                    self.warning.emit(f"[测谎检测] 识别异常：{type(exc).__name__}: {exc}")
                except Exception:
                    pass
