# -*- coding: utf-8 -*-
"""小地图卷轴逆解：由黄点局部坐标换算世界坐标。

按《小地图显示不全情况的世界坐标转换伪代码》§5~§8 实现，并遵守 §11 的
全部约束：

1. `miniMap.width / height` 是大地图物理世界尺寸，绝不当 canvas 图片尺寸；
2. 有 canvas 时必须用解码后的实际像素尺寸；
3. inner_box 是「当前可视窗口」，不等于完整 canvas；
4. 发生卷轴时不能直接用 `norm * width` 当世界坐标；
5. 换算顺序固定为：
       黄点局部坐标 → + 卷轴偏移 → canvas 坐标
       → × (世界尺寸 / canvas 尺寸) → − center → 世界坐标
6. `offset == 0` 是合法的模板匹配结果，必须用独立的 `matched_x / matched_y`
   标志判断成功与否，不能用 `if offset_x`；
7. 输出 `offset_x / offset_y / score / reason` 便于复盘。

本模块只做坐标换算，不读文件、不碰按键、不依赖实机。地图元数据由调用方
通过 `MinimapMeta.from_dict()` 传入；没有元数据时本模块拒绝换算，而不是
返回一个看起来像世界坐标的错误值。
"""

from __future__ import annotations

import base64
import math

try:
    import numpy as np
except Exception:
    np = None

try:
    import cv2
except Exception:  # 缺 cv2 时只剩「无卷轴」这条不需要图像的路径
    cv2 = None


def round_half_up(x: float) -> int:
    """P2-H2: 传统四舍五入 floor(x + 0.5)，消除 Python 银行家舍入在 .5 处的奇偶偏移。"""
    return int(math.floor(float(x) + 0.5))

SCROLL_TOL_PX = 5          # 可视窗口比 canvas 小超过它才算发生卷轴（文档 §6）
MATCH_MIN_SCORE = 0.35     # 模板匹配可信门限，低于它改走几何兜底
GEOM_MID_LO = 0.45         # 几何兜底：中央区间的下界（文档 §8）
GEOM_MID_HI = 0.55         # 几何兜底：中央区间的上界
OPAQUE_ALPHA_MIN = 250     # V3：只保留近乎不透明的真实地形
# 实机 RGB 截图没有 alpha，用最常见灰度作为画布底色，保留与其有足够对比的地形。
# 文档/视频未给阈值，暂取保守值 24，列入统一实测标定。
TERRAIN_CONTRAST_MIN = 24
MIN_TERRAIN_PIXELS = 8     # 有效地形太少时不输出虚假的高置信匹配

REASON_NO_SCROLL = "no_scroll"     # 整图都可见，无需求解卷轴
REASON_TEMPLATE = "template"       # 模板匹配成功
REASON_GEOMETRIC = "geometric"     # 模板匹配不可用/不可信，几何兜底
REASON_NO_META = "no_meta"         # 缺少地图元数据
REASON_NO_CV = "no_cv"             # 缺少 OpenCV，无法匹配
REASON_STITCH = "stitch"           # 画布累积拼接给出偏移（无 canvas 图时的中间层）
REASON_CANVAS_ONLY = "canvas_only"  # 无元数据，只输出画布坐标（方案 A）


def _decode_canvas(raw) -> np.ndarray | None:
    """把 base64 PNG 或现成数组统一成 BGR/灰度 ndarray。"""
    if raw is None or np is None:
        return None
    if isinstance(raw, np.ndarray):
        img = raw
    elif isinstance(raw, (bytes, bytearray, str)):
        try:
            buf = base64.b64decode(raw) if isinstance(raw, str) else bytes(raw)
            arr = np.frombuffer(buf, np.uint8)
            img = cv2.imdecode(arr, cv2.IMREAD_UNCHANGED) if cv2 is not None else None
        except Exception:
            return None
        if img is None:
            return None
    else:
        return None
    # 保留 BGRA：V3 地形掩膜需要用 alpha 排除半透明透视地形。
    return img


def _to_gray(img) -> np.ndarray | None:
    if img is None or cv2 is None:
        return None
    if getattr(img, "size", 0) == 0:
        return None
    ndim = getattr(img, "ndim", 0)
    if ndim == 2:
        return img
    if ndim != 3 or img.shape[2] not in (3, 4):
        return None
    if img.shape[2] == 4:
        img = img[:, :, :3]
    return cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)


def _dynamic_marker_mask(bgr: np.ndarray, valid=None) -> np.ndarray:
    """屏蔽黄点、路人红点与传送蓝圈，只接受小连通域，保留长平台线。"""
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    b, g, r = cv2.split(bgr)
    yellow = cv2.inRange(hsv, np.array((22, 80, 185), np.uint8),
                         np.array((32, 255, 255), np.uint8))
    red = ((r > 180) & (g < 75) & (b < 75))
    portal = ((b > 180) & (g > 130) & (r < 100))
    raw = ((yellow > 0) | red | portal).astype(np.uint8) * 255
    if valid is not None:
        raw[valid == 0] = 0
    n, labels, stats, _ = cv2.connectedComponentsWithStats(raw, 8)
    markers = np.zeros(raw.shape, np.uint8)
    for i in range(1, n):
        x, y, w, h, area = (int(v) for v in stats[i])
        if 2 <= area <= 120 and w <= 16 and h <= 16:
            part = markers[y:y + h, x:x + w]
            part[labels[y:y + h, x:x + w] == i] = 255
    return cv2.dilate(markers, np.ones((3, 3), np.uint8))


def _terrain_parts(img, color_order: str = "BGR"):
    """返回 (清理动态标记后的灰度图, 不透明地形掩膜, 动态标记掩膜)。"""
    if img is None or cv2 is None or np is None or getattr(img, "size", 0) == 0:
        return None, None, None
    arr = np.asarray(img)
    alpha = None
    if arr.ndim == 2:
        bgr = cv2.cvtColor(arr, cv2.COLOR_GRAY2BGR)
    elif arr.ndim == 3 and arr.shape[2] == 4:
        code = cv2.COLOR_RGBA2BGRA if color_order.upper() == "RGB" else None
        bgra = cv2.cvtColor(arr, code) if code is not None else arr
        bgr = bgra[:, :, :3]
        alpha = bgra[:, :, 3]
    elif arr.ndim == 3 and arr.shape[2] == 3:
        bgr = (cv2.cvtColor(arr, cv2.COLOR_RGB2BGR)
               if color_order.upper() == "RGB" else arr)
    else:
        return None, None, None

    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    markers = _dynamic_marker_mask(bgr, valid=alpha)
    if alpha is not None:
        opaque = alpha >= OPAQUE_ALPHA_MIN
    else:
        # 游戏画布底色通常是面积最大的平坦色块；低对比透视纹理不进入匹配。
        hist = np.bincount(gray.reshape(-1), minlength=256)
        background = int(hist.argmax())
        opaque = np.abs(gray.astype(np.int16) - background) >= TERRAIN_CONTRAST_MIN
    mask = np.where(opaque & (markers == 0), 255, 0).astype(np.uint8)
    if cv2.countNonZero(markers):
        gray = cv2.inpaint(gray, markers, 2.0, cv2.INPAINT_TELEA)
    return gray, mask, markers


def terrain_mask(img, color_order: str = "BGR") -> np.ndarray | None:
    """V3 公共入口：真实不透明地形保留为 255，其余像素为 0。"""
    _gray, mask, _markers = _terrain_parts(img, color_order)
    return mask


def prepare_terrain(img, color_order: str = "BGR"):
    """供完整 Canvas 匹配和画布拼接共用：返回 (gray, terrain_mask)。"""
    gray, mask, _markers = _terrain_parts(img, color_order)
    return gray, mask


class MinimapMeta:
    """一张地图的小地图元数据（对应地图 JSON 的 `miniMap` 段）。"""

    def __init__(self, width: float, height: float,
                 center_x: float = 0.0, center_y: float = 0.0,
                 magnification: float = 4.0, canvas=None) -> None:
        w = float(width)
        h = float(height)
        if not (math.isfinite(w) and math.isfinite(h) and w > 0 and h > 0):
            raise ValueError(f"invalid minimap size: width={width!r}, height={height!r}")
        cx = float(center_x) if center_x is not None else 0.0
        cy = float(center_y) if center_y is not None else 0.0
        self.width = w
        self.height = h
        self.center_x = cx if math.isfinite(cx) else 0.0
        self.center_y = cy if math.isfinite(cy) else 0.0
        if magnification is None:
            mag = 4.0
        else:
            mag = float(magnification)
            if not math.isfinite(mag):
                mag = 4.0
        self.magnification = min(20.0, max(0.0, mag))
        self.canvas = _decode_canvas(canvas)

    @classmethod
    def from_dict(cls, raw) -> "MinimapMeta | None":
        """从地图 JSON 的 minimap 段构造；字段缺失或非法时返回 None。

        兼容多种字段名风格：
          - centerX / centerY（文档） vs center_x / center_y（maps 目录）
          - magnification（文档） vs mag（maps 目录）
          - canvas 图片：canvas / canvas_base64（文档）
          - canvas 显式尺寸：canvas_width / canvas_height（maps 目录，优先于 width÷mag 推算）
        """
        if not isinstance(raw, dict):
            return None
        try:
            width = float(raw["width"])
            height = float(raw["height"])
        except (KeyError, TypeError, ValueError):
            return None
        if not (math.isfinite(width) and math.isfinite(height) and width > 0 and height > 0):
            return None
        try:
            raw_cx = raw.get("centerX", raw.get("center_x", 0.0))
            raw_cy = raw.get("centerY", raw.get("center_y", 0.0))
            cx = 0.0 if raw_cx is None else float(raw_cx)
            cy = 0.0 if raw_cy is None else float(raw_cy)
            if not math.isfinite(cx):
                cx = 0.0
            if not math.isfinite(cy):
                cy = 0.0
        except (TypeError, ValueError):
            cx = cy = 0.0
        try:
            raw_mag = raw.get("magnification", raw.get("mag", 4.0))
            mag = 4.0 if raw_mag is None else float(raw_mag)
            if not math.isfinite(mag):
                mag = 4.0
            mag = min(20.0, max(0.0, mag))
        except (TypeError, ValueError):
            mag = 4.0
        canvas = raw.get("canvas") or raw.get("canvas_base64")
        obj = cls(width, height, cx, cy, mag, canvas)
        # maps 目录显式给出的 canvas 尺寸优先，覆盖 width÷mag 推算
        try:
            cw = raw.get("canvas_width")
            ch = raw.get("canvas_height")
            if cw is not None and ch is not None:
                fcw, fch = float(cw), float(ch)
                if math.isfinite(fcw) and math.isfinite(fch):
                    icw, ich = int(fcw), int(fch)
                    if icw > 0 and ich > 0:
                        obj._canvas_size_override = (icw, ich)
        except Exception:
            pass
        return obj

    @property
    def canvas_size(self) -> tuple[int, int]:
        """完整 canvas 的像素尺寸：显式值 → 解码尺寸 → width/(2**mag) 推算（P2-H1）。"""
        override = getattr(self, "_canvas_size_override", None)
        if override:
            return override
        if self.canvas is not None and getattr(self.canvas, "size", 0):
            return int(self.canvas.shape[1]), int(self.canvas.shape[0])
        mag = min(20.0, max(0.0, float(self.magnification)))
        step = float(2.0 ** mag)
        return (max(1, round_half_up(self.width / step)),
                max(1, round_half_up(self.height / step)))

    def has_canvas(self) -> bool:
        return self.canvas is not None and getattr(self.canvas, "size", 0) > 0


def _template_offset(canvas_gray: np.ndarray,
                     crop_gray: np.ndarray,
                     crop_mask: np.ndarray | None = None) -> tuple[int, int, float] | None:
    """在完整 canvas 里找当前可视窗口的位置，只统计模板中的有效地形。"""
    ch, cw = canvas_gray.shape[:2]
    th, tw = crop_gray.shape[:2]
    if tw > cw or th > ch or tw < 2 or th < 2:
        return None
    mask = None
    if crop_mask is not None:
        if crop_mask.shape[:2] != (th, tw):
            return None
        mask = np.where(crop_mask > 0, 255, 0).astype(np.uint8)
        if cv2.countNonZero(mask) < MIN_TERRAIN_PIXELS:
            return None
    try:
        if mask is None:
            res = cv2.matchTemplate(canvas_gray, crop_gray, cv2.TM_CCOEFF_NORMED)
        else:
            res = cv2.matchTemplate(canvas_gray, crop_gray, cv2.TM_CCOEFF_NORMED,
                                    mask=mask)
    except cv2.error:
        return None
    # 纯色块会让归一化系数为 0，产生 nan；统一压成不可信分数
    res = np.nan_to_num(res, nan=-1.0, posinf=-1.0, neginf=-1.0)
    _, score, _, loc = cv2.minMaxLoc(res)
    return int(loc[0]), int(loc[1]), float(score)


def _geometric_offset(local: float, visible: float, canvas_len: int) -> int:
    """文档 §8：模板匹配不可用时，用黄点在窗口中的位置粗估卷轴偏移。

    黄点靠后 → 相机被钳在 canvas 末端；靠前 → 钳在起点；中间 10% 线性插值。
    这只是保底，精度远不如模板匹配。
    """
    if canvas_len <= visible:
        return 0
    span = canvas_len - visible
    if local >= visible * GEOM_MID_HI:
        return round_half_up(span)
    if local <= visible * GEOM_MID_LO:
        return 0
    ratio = (local - visible * GEOM_MID_LO) / max(1e-6, visible * (GEOM_MID_HI - GEOM_MID_LO))
    return round_half_up(span * ratio)


def local_to_world(meta: MinimapMeta | None,
                   local_x: float, local_y: float,
                   visible_wh: tuple[float, float],
                   crop=None, stitched_off=None,
                   prepared_crop=None) -> dict:
    """把黄点在可视窗口内的局部坐标换成世界坐标。"""
    out = {
        "ok": False, "world_x": None, "world_y": None,
        "canvas_x": None, "canvas_y": None,
        "offset_x": 0, "offset_y": 0,
        "matched_x": False, "matched_y": False,
        "score": 0.0, "reason": REASON_NO_META,
        "canvas_w": 0, "canvas_h": 0,
        "visible_w": 0, "visible_h": 0,
        "need_scroll_x": False, "need_scroll_y": False,
    }
    try:
        lx = float(local_x)
        ly = float(local_y)
        vis_w_raw = float(visible_wh[0])
        vis_h_raw = float(visible_wh[1])
    except (TypeError, ValueError, IndexError):
        return out
    if not (math.isfinite(lx) and math.isfinite(ly)
            and math.isfinite(vis_w_raw) and math.isfinite(vis_h_raw)):
        return out
    if meta is None:
        # 方案 A：没有地图元数据时退化为纯画布坐标，供巡路闭环使用
        if stitched_off is not None:
            try:
                ox = float(stitched_off[0])
                oy = float(stitched_off[1])
            except (TypeError, ValueError, IndexError):
                return out
            if not (math.isfinite(ox) and math.isfinite(oy)):
                return out
            out.update(ok=True, canvas_x=ox + lx,
                       canvas_y=oy + ly,
                       offset_x=round_half_up(ox), offset_y=round_half_up(oy),
                       matched_x=True, matched_y=True,
                       visible_w=vis_w_raw,
                       visible_h=vis_h_raw,
                       reason=REASON_CANVAS_ONLY)
        return out

    cw, ch = meta.canvas_size
    vw = max(1.0, min(vis_w_raw, float(cw)))
    vh = max(1.0, min(vis_h_raw, float(ch)))
    need_x = cw > vw + SCROLL_TOL_PX
    need_y = ch > vh + SCROLL_TOL_PX
    out.update(canvas_w=cw, canvas_h=ch, visible_w=vw, visible_h=vh,
               need_scroll_x=need_x, need_scroll_y=need_y)

    local_x = min(max(0.0, lx), vw)
    local_y = min(max(0.0, ly), vh)

    offset_x = 0.0
    offset_y = 0.0
    matched_x = matched_y = True
    score = 0.0
    reason = REASON_NO_SCROLL

    if need_x or need_y:
        reason = REASON_GEOMETRIC
        gray_canvas = _to_gray(meta.canvas) if meta.has_canvas() else None
        if (isinstance(prepared_crop, (tuple, list)) and len(prepared_crop) >= 2
                and prepared_crop[0] is not None and prepared_crop[1] is not None):
            gray_crop, crop_mask = prepared_crop[0], prepared_crop[1]
        else:
            gray_crop, crop_mask = prepare_terrain(crop)
        found = None
        if gray_canvas is not None and gray_crop is not None:
            found = _template_offset(gray_canvas, gray_crop, crop_mask)
        if found is not None and found[2] >= MATCH_MIN_SCORE:
            offset_x = float(found[0]) if need_x else 0.0
            offset_y = float(found[1]) if need_y else 0.0
            score = found[2]
            reason = REASON_TEMPLATE
        elif stitched_off is not None:
            # P2-H2: 保留亚像素浮点卷轴偏移，避免先取整再乘 16 产生 ±8 世界px 台阶跳变；
            # 非卷轴轴若带 <=2.5px 的参考图框选抖动校正量也一并保留，防止负向缩框引发 ±16px 跳变。
            try:
                _sox = float(stitched_off[0])
                _soy = float(stitched_off[1])
                if not (math.isfinite(_sox) and math.isfinite(_soy)):
                    raise ValueError("non-finite stitched_off")
                offset_x = _sox if (need_x or abs(_sox) <= 2.5) else 0.0
                offset_y = _soy if (need_y or abs(_soy) <= 2.5) else 0.0
                reason = REASON_STITCH
                matched_x = matched_y = True
            except (TypeError, ValueError, IndexError):
                offset_x = float(_geometric_offset(local_x, vw, cw)) if need_x else 0.0
                offset_y = float(_geometric_offset(local_y, vh, ch)) if need_y else 0.0
                matched_x = not need_x
                matched_y = not need_y
        else:
            # 模板不可用或分数太低：按文档 §8 用黄点位置兜底
            offset_x = float(_geometric_offset(local_x, vw, cw)) if need_x else 0.0
            offset_y = float(_geometric_offset(local_y, vh, ch)) if need_y else 0.0
            if found is not None:
                score = found[2]
            matched_x = not need_x
            matched_y = not need_y
            if cv2 is None:
                reason = REASON_NO_CV
        if reason == REASON_TEMPLATE:
            matched_x = matched_y = True
    elif stitched_off is not None:
        # 非卷轴小地图出现 ±1~2px 自动框缩边抖动时，保留 <=2.5px 的参考图校正偏移
        try:
            _sox = float(stitched_off[0])
            _soy = float(stitched_off[1])
            if math.isfinite(_sox) and abs(_sox) <= 2.5:
                offset_x = _sox
            if math.isfinite(_soy) and abs(_soy) <= 2.5:
                offset_y = _soy
        except (TypeError, ValueError, IndexError):
            pass

    canvas_x = offset_x + local_x
    canvas_y = offset_y + local_y
    scale_x = meta.width / float(cw)
    scale_y = meta.height / float(ch)
    # P2-H2: 0 基像素中心 +0.5 格补偿 + round_half_up，消除 -8 世界px 系统左偏与奇偶舍入偏
    world_x = round_half_up((canvas_x + 0.5) * scale_x - meta.center_x)
    world_y = round_half_up((canvas_y + 0.5) * scale_y - meta.center_y)

    out.update(ok=True, world_x=world_x, world_y=world_y,
               canvas_x=canvas_x, canvas_y=canvas_y,
               offset_x=round_half_up(offset_x), offset_y=round_half_up(offset_y),
               matched_x=bool(matched_x), matched_y=bool(matched_y),
               score=round(float(score), 4), reason=reason)
    return out


def world_to_local(meta: MinimapMeta, world_x: float, world_y: float,
                   visible_wh: tuple[float, float],
                   offset_xy: tuple[int, int]) -> tuple[float, float]:
    """反向换算（供测试与画面对齐用）：世界坐标 → 可视窗口局部坐标（与 +0.5 补偿严格可逆）。"""
    cw, ch = meta.canvas_size
    scale_x = meta.width / float(cw)
    scale_y = meta.height / float(ch)
    canvas_x = (float(world_x) + meta.center_x) / scale_x - 0.5
    canvas_y = (float(world_y) + meta.center_y) / scale_y - 0.5
    return (canvas_x - float(offset_xy[0]), canvas_y - float(offset_xy[1]))


def camera_offset(meta: MinimapMeta, world_x: float, world_y: float,
                  visible_wh: tuple[float, float]) -> tuple[int, int]:
    """按「相机居中 + 边界钳制」规则推算小地图应有的卷轴偏移。"""
    cw, ch = meta.canvas_size
    vw = max(1.0, min(float(visible_wh[0]), float(cw)))
    vh = max(1.0, min(float(visible_wh[1]), float(ch)))
    scale_x = meta.width / float(cw)
    scale_y = meta.height / float(ch)
    cx = (float(world_x) + meta.center_x) / scale_x - 0.5
    cy = (float(world_y) + meta.center_y) / scale_y - 0.5
    ox = round_half_up(min(max(cx - vw / 2.0, 0.0), max(0.0, cw - vw)))
    oy = round_half_up(min(max(cy - vh / 2.0, 0.0), max(0.0, ch - vh)))
    return ox, oy


def snap_to_foothold(footholds, wx, wy, y_tol=140.0):
    """把世界坐标吸附到最近的 foothold 平台。

    footholds 每条是线段 {x1,y1,x2,y2}（maps/*.json 的平台数据）。
    竖直线段（x1==x2，墙/梯）不可站立，跳过。

    规则：x 在平台水平范围内（左右各容 2px）+ 该处平台高度与 wy 最接近。
    y_tol：垂直容差；超过视为不在任何平台上（跳跃/下落中），返回 None。

    返回 {index, x1, x2, y, u, dy}：
      u  = 平台水平范围内的归一化位置（0=左端, 1=右端）
      dy = 与平台的实际垂直距离（含「黄点标记 vs 脚底」的固定偏移）
    找不到返回 None。
    """
    try:
        wx = float(wx)
        wy = float(wy)
        y_tol = float(y_tol)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(wx) and math.isfinite(wy) and math.isfinite(y_tol)) or y_tol < 0:
        return None
    best = None
    best_d = None
    for i, f in enumerate(footholds or []):
        try:
            x1 = float(f["x1"]); y1 = float(f["y1"])
            x2 = float(f["x2"]); y2 = float(f["y2"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (math.isfinite(x1) and math.isfinite(y1)
                and math.isfinite(x2) and math.isfinite(y2)):
            continue
        lo, hi = (x1, x2) if x1 <= x2 else (x2, x1)
        if hi - lo < 1.0:
            continue                       # 竖直线段：墙/梯，不是可站平台
        if wx < lo - 2.0 or wx > hi + 2.0:
            continue
        t = (wx - x1) / (x2 - x1) if abs(x2 - x1) > 1e-6 else 0.0
        y_at = y1 + (y2 - y1) * t          # 斜线段按 wx 插值出该处高度
        d = abs(y_at - wy)
        if best_d is None or d < best_d:
            best_d = d
            u = (wx - lo) / (hi - lo) if (hi - lo) > 1e-6 else 0.0
            best = {
                "index": i,
                "x1": round(lo, 1), "x2": round(hi, 1),
                "y": round(y_at, 1),
                "u": round(min(1.0, max(0.0, u)), 3),
                "dy": round(d, 1),
            }
    if best is None or best_d > y_tol:
        return None
    return best
