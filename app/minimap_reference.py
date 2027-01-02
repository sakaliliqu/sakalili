# -*- coding: utf-8 -*-
"""小地图参考图定位：拿当前小地图窗口在「整幅小地图美术」里做模板匹配。

背景（2026-12-18 真机结论）
--------------------------
小地图是手绘美术，与地图 JSON 的 foothold 几何不同源，用拓扑/轮廓反推绝对
位置实测吻合率 < 40%。但「图与图」同源：把窗口按滚动量拼成整幅美术后，
当前窗口一定能在这张图里精确匹配到唯一位置——这就是绝对偏移的可靠来源，
而且每帧都是全局匹配，不会像相对滚动那样累积漂移。

坐标口径
--------
参考图与窗口都是**面板像素**，参考图 (0,0) 是整幅美术的左上边界。
纵向不卷轴的地图（窗口高 ≈ canvas 面板高）参考图高度就等于窗口高，locate()
的 y 恒为 0；纵向有卷轴的地图（如蘑菇山：窗口 61 面板px vs canvas 76 面板px）
参考图是 2D 的（覆盖窗口可滚动的整块范围），locate() 同时返回 x 和 y。

注意参考图左边界比地图 canvas 左边界多出一截手绘延伸（射手村实测 58 面板px），
上边界同理（origin_panel = (58.08, 0)）。所以：

    canvas 面板坐标 = 参考图坐标 - origin_panel   （见 origin_x()/origin_y()）
    scroll_off（canvas 面板px）= (canvas_x, canvas_y)
    canvas 画布坐标 = scroll_off + 黄点局部坐标

运行时喂给 local_to_world / 世界坐标换算的必须是 canvas 坐标，不能直接拿
参考图坐标（否则整体偏 origin_panel ≈ 928 世界px，JSON 拓扑也会跟着偏）。

参考图由 outputs/examples/build_minimap_reference.py 离线生成。
"""

from __future__ import annotations

import json
import os
import sys
import time

import cv2
import numpy as np

MIN_TERRAIN = 500      # 模板里有效地形像素下限（太少不定位）
MIN_SCORE = 0.70       # 低于它视为不可用（美术相似度不足 / 换了分辨率）

_fs_mod = None


def _terrain_pair(crop_rgb):
    """prepare_terrain(crop) → (gray, mask)；与画布拼接共用同一套掩膜口径。"""
    global _fs_mod
    if _fs_mod is None:
        ex_dir = os.path.normpath(
            os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "..", "examples"))
        if ex_dir not in sys.path:
            sys.path.insert(0, ex_dir)
        import fullmap_scroll as _fs_mod  # noqa: F811
    return _fs_mod.prepare_terrain(np.ascontiguousarray(crop_rgb),
                                   color_order="RGB")


def _sub(res, x, y):
    """抛物线插值把匹配峰细化到亚像素（横向，不细化的话窗口矩形会 1px 抖）。"""
    h, w = res.shape[:2]
    if x <= 0 or x >= w - 1:
        return 0.0
    a, b, c = float(res[y, x - 1]), float(res[y, x]), float(res[y, x + 1])
    den = a - 2.0 * b + c
    if abs(den) < 1e-6:
        return 0.0
    return max(-0.5, min(0.5, 0.5 * (a - c) / den))


def _sub_y(res, x, y):
    """抛物线插值把匹配峰细化到亚像素（纵向，2D 参考图用）。"""
    h, w = res.shape[:2]
    if y <= 0 or y >= h - 1:
        return 0.0
    a, b, c = float(res[y - 1, x]), float(res[y, x]), float(res[y + 1, x])
    den = a - 2.0 * b + c
    if abs(den) < 1e-6:
        return 0.0
    return max(-0.5, min(0.5, 0.5 * (a - c) / den))


class MinimapReference:
    """一张地图的整幅参考小地图：加载 + 定位。"""

    def __init__(self, map_id: str = "", assets_dir: str | None = None) -> None:
        self.map_id = str(map_id or "")
        self._dir = assets_dir or os.path.normpath(
            os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "..", "assets"))
        self.gray = None       # 参考图灰度（float32，匹配用）
        self.rgb = None        # 参考图彩色（uint8，画布面板显示用）
        self.box_w = 0
        self.box_h = 0
        self.origin = (0.0, 0.0)  # 参考图 (0,0) 相对 canvas 面板原点的偏移
        self.mtime = (0.0, 0.0)       # (png_mtime, json_mtime)，任一变化重载
        self.meta = {}
        self._load()

    # ------------------------------------------------------------------ #
    def _load(self) -> None:
        if not self.map_id:
            return
        png = os.path.join(self._dir, f"minimap_ref_{self.map_id}.png")
        js = os.path.join(self._dir, f"minimap_ref_{self.map_id}.json")
        if not (os.path.isfile(png) and os.path.isfile(js)):
            return
        try:
            with open(js, encoding="utf-8") as fp:
                meta = json.load(fp) or {}
            try:
                mtime = (float(os.path.getmtime(png)), float(os.path.getmtime(js)))
            except OSError:
                mtime = (0.0, 0.0)
            # 项目路径含中文，cv2.imread 会静默失败，必须 fromfile + imdecode
            img = cv2.imdecode(np.fromfile(png, dtype=np.uint8),
                               cv2.IMREAD_COLOR)
            if img is None or not img.size:
                return
            rgb = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
            g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
            gray = g.astype(np.float32)
            box_w = int(meta.get("box_w") or 0)
            box_h = int(meta.get("box_h") or 0)
            try:
                op = meta.get("origin_panel") or (0.0, 0.0)
                origin = (float(op[0]), float(op[1]))
            except (TypeError, ValueError, IndexError):
                origin = (0.0, 0.0)
            self.meta = meta
            self.rgb = rgb
            self.gray = gray
            self.box_w = box_w
            self.box_h = box_h
            self.origin = origin
            self.mtime = mtime
        except Exception:
            self.gray = None
            self.rgb = None
            self.mtime = (0.0, 0.0)

    # ------------------------------------------------------------------ #
    def available(self) -> bool:
        return self.gray is not None and self.box_w > 0 and self.box_h > 0

    def image_rgb(self):
        """整幅参考图（RGB，面板像素）；不可用时 None。"""
        return self.rgb

    def box_size(self):
        return (self.box_w, self.box_h) if self.available() else None

    def origin_x(self) -> float:
        """参考图左边界相对 canvas 左边界的偏移（面板px）。

        canvas 面板坐标 = 参考图坐标 - origin_x()；构建脚本从地图 JSON 的
        minimap 段反推（ref_w - canvas_panel_w），缺元数据时为 0。
        """
        return float(self.origin[0])

    def origin_y(self) -> float:
        """参考图上边界相对 canvas 上边界的偏移（面板px，纵向卷轴地图才有）。"""
        return float(self.origin[1])

    # ------------------------------------------------------------------ #
    def locate(self, crop_rgb, pred_x=None, pred_y=None, search=16, prepared=None):
        """当前窗口在参考图里的位置，返回 dict；不可用/得分过低返回 None。

        返回 {"score", "x", "y", "margin"}：
          x/y     窗口左上角在参考图中的面板坐标
          margin  最优峰比次优峰（2D 邻域 ±12px 之外）高多少——小地图美术里
                  树/房子高度相似，两条几乎同分的峰必须靠这个值判成「不确定」。

        pred_x / pred_y 给定时只在预测位置 ±search 内搜索（运行时永远带预测：
        小地图每帧只滚 1~2px，锁住预测能彻底避免跳到相似地形上去）。纵向不卷轴
        的地图 pred_y 恒 0、参考图高度=窗口高度，y 搜索自动退化为整行。
        """
        if not self.available() or crop_rgb is None:
            return None
        h, w = crop_rgb.shape[:2]
        # P2-H2: 允许自动框选 ±2px 边界抖动（与 UI 画布面板 _ref_ok 容差对齐），
        # 超出参考框尺寸时取中心交集裁切，返回坐标再减回裁切偏移，避免 1px 抖动导致参考图失效。
        if abs(w - self.box_w) > 2 or abs(h - self.box_h) > 2:
            return None
        dx_crop = 0
        dy_crop = 0
        sub_rgb = crop_rgb
        if w > self.box_w or h > self.box_h:
            tw = min(w, self.box_w)
            th = min(h, self.box_h)
            dx_crop = (w - tw) // 2
            dy_crop = (h - th) // 2
            sub_rgb = crop_rgb[dy_crop:dy_crop + th, dx_crop:dx_crop + tw]
            h, w = th, tw
        try:
            if (isinstance(prepared, (tuple, list)) and len(prepared) >= 2
                    and prepared[0] is not None and prepared[1] is not None):
                pg, pm = prepared[0], prepared[1]
                if pg.shape[:2] != (h, w) or pm.shape[:2] != (h, w):
                    if (pg.shape[0] >= dy_crop + h and pg.shape[1] >= dx_crop + w
                            and pm.shape[0] >= dy_crop + h and pm.shape[1] >= dx_crop + w):
                        gray = pg[dy_crop:dy_crop + h, dx_crop:dx_crop + w]
                        mask = pm[dy_crop:dy_crop + h, dx_crop:dx_crop + w]
                    else:
                        gray, mask = _terrain_pair(sub_rgb)
                else:
                    gray, mask = pg, pm
            else:
                gray, mask = _terrain_pair(sub_rgb)
        except Exception:
            return None
        if gray is None or mask is None:
            return None
        if gray.shape[:2] != (h, w) or mask.shape[:2] != (h, w):
            return None
        m = (mask > 0).astype(np.float32)
        if float(m.sum()) < MIN_TERRAIN:
            return None
        H, W = self.gray.shape[:2]
        if h > H or w > W:
            return None
        sx0, sx1 = 0, W
        if pred_x is not None:
            p = int(round(float(pred_x))) + dx_crop
            sx0 = max(0, p - int(search))
            sx1 = min(W, p + w + int(search))
            if sx1 - sx0 < w:
                sx0, sx1 = 0, W
        sy0, sy1 = 0, H
        if pred_y is not None:
            p = int(round(float(pred_y))) + dy_crop
            a0 = max(0, p - int(search))
            a1 = min(H, p + h + int(search))
            if a1 - a0 >= h:
                sy0, sy1 = a0, a1
        res = cv2.matchTemplate(self.gray[sy0:sy1, sx0:sx1],
                                gray.astype(np.float32),
                                cv2.TM_CCORR_NORMED, mask=m)
        res = np.nan_to_num(res, nan=-1.0, posinf=-1.0, neginf=-1.0)
        _, mx, _, loc = cv2.minMaxLoc(res)
        score = float(mx)
        if score < MIN_SCORE:
            return {"score": score, "x": None, "y": None, "margin": 0.0}
        # 次优峰：排除最优峰 2D ±12px 邻域，避免「同一块地形平移几像素」被当成另一处
        probe = res.copy()
        r0 = max(0, int(loc[1]) - 12)
        r1 = min(probe.shape[0], int(loc[1]) + 13)
        c0 = max(0, int(loc[0]) - 12)
        c1 = min(probe.shape[1], int(loc[0]) + 13)
        probe[r0:r1, c0:c1] = -1.0
        second = float(probe.max()) if probe.size else -1.0
        return {"score": score,
                "x": float(sx0 + loc[0] - dx_crop) + _sub(res, loc[0], loc[1]),
                "y": float(sy0 + loc[1] - dy_crop) + _sub_y(res, loc[0], loc[1]),
                "margin": score - second}


# ---------------------------------------------------------------------- #
_CACHE = {"key": None, "obj": None, "checked_at": 0.0}
_MTIME_CHECK_INTERVAL_S = 2.0


def get_reference(map_id: str):
    """按 map_id 取（并缓存）参考图；换图或参考图重建后自动重新加载（mtime 2s 限频）。"""
    key = str(map_id or "")
    if not key:
        _CACHE["key"] = None
        _CACHE["obj"] = None
        _CACHE["checked_at"] = 0.0
        return None
    now = time.monotonic()
    if _CACHE["key"] != key:
        _CACHE["key"] = key
        _CACHE["obj"] = MinimapReference(key)
        _CACHE["checked_at"] = now
    obj = _CACHE["obj"]
    # 参考图被离线重建（同 map_id，文件 mtime 变化）时自动重载；
    # 2s 限频避免 60fps 下每帧都对磁盘做 stat。
    if obj is not None and (now - float(_CACHE.get("checked_at") or 0.0)) >= _MTIME_CHECK_INTERVAL_S:
        _CACHE["checked_at"] = now
        try:
            png = os.path.join(obj._dir, f"minimap_ref_{key}.png")
            js = os.path.join(obj._dir, f"minimap_ref_{key}.json")
            m = (
                float(os.path.getmtime(png)) if os.path.isfile(png) else 0.0,
                float(os.path.getmtime(js)) if os.path.isfile(js) else 0.0,
            )
        except OSError:
            m = (0.0, 0.0)
        if m != obj.mtime:
            obj = MinimapReference(key)
            _CACHE["obj"] = obj
    if obj is None or not obj.available():
        return None
    return obj
