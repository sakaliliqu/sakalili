# -*- coding: utf-8 -*-
"""小地图卷轴对齐：相对滚动累计 + 贴边钳制绝对锚点。

2026-12-18 真机取证结论（地图 100000000 射手村，canvas 1748×378，k=4）：

1. 面板像素 → 画布像素 k = 2^mag / (width/canvas_w) = 4；纵向窗口几乎等于
   整幅画布高度，因此 oy≈0，黄点 cy 直接给出角色的画布 y（与平台层吻合）。
2. 帧间滚动量可以可靠累计：用面板整幅/上半区做模板匹配，实测与独立全图
   对照差 <0.1 面板px（地面亮带是动画贴图，不能当模板）。
3. 小地图美术是手绘插图，与 foothold 几何不同源——放开纵横比例、垂直偏移
   后地面轮廓仍对不上（容差内列占比最高 37%），所以**不用美术做绝对定位**。
4. 唯一可靠的绝对锚点是「贴边钳制」：窗口滚到画布左/右边界后，角色继续
   移动时地图不再滚动，表现为「黄点在动、地图静止」。此时
   abs = 0（贴左）或 abs = canvas_w − 窗口宽（贴右），单位画布px；
   锚定后 abs 随相对滚动平移，越界即失效重锚。

本模块只做计算：不读文件、不碰按键、不依赖小地图美术。
"""

from __future__ import annotations

import math

CLAMP_DOT_PX = 2.5        # 黄点在窗口内的位移超过它才算「在动」（面板px）
CLAMP_DOT_SPEED_MAX = 12.0  # 黄点位移速度上限（面板px/s）：超过说明是换目标
CLAMP_MAP_PX = 0.6        # 地图帧间位移不超过它才算「静止」（面板px）
CLAMP_SPAN_S = 0.5        # 判定贴边需要的最短观察跨度（秒）
CLAMP_DOT_JUMP_PX = 14.0  # 单帧黄点跳变超过它视为换目标，不作贴边证据
ANCHOR_TOL_CANVAS = 4.0   # 锚点越界容差（画布px）
LEVEL_TOL_CANVAS = 14.0   # 黄点 y 与平台层的最大距离（画布px）
EDGE_X_TOL_CANVAS = 18.0  # 贴边锚点时黄点 x 与平台水平范围的容差（画布px）


class ScrollAligner:
    """把「相对滚动 + 贴边钳制」合成可直接喂给 local_to_world 的偏移。"""

    def __init__(self) -> None:
        self.reset()

    # ------------------------------------------------------------------ #
    def reset(self) -> None:
        self.offset = [0.0, 0.0]   # 相对滚动（面板px；正=窗口向右/下滚）
        self.abs_off = None        # 绝对偏移（画布px）；None=未锚定
        self.src = "rel"
        self.conf = 0.0
        self.edge = 0              # -1 贴左 / +1 贴右 / 0 未判定
        self._k = 0.0              # 面板px → 画布px
        self._canvas_w = 0.0       # 画布总宽（画布px）
        self._win_w = 0.0          # 窗口画布宽（画布px）
        self._box = None
        self._samples = []         # [(t, dot_cx, off_x)]
        self._last_dot = None
        self._anchor = None        # {"abs": 画布px, "off": 面板px}
        self._anchor_at = 0.0
        self._layers = []          # [(画布y, [(x1,x2), ...])] 平台层

    # ------------------------------------------------------------------ #
    def set_platform_layers(self, layers) -> None:
        """登记平台层（画布坐标），用于校验贴边锚点是否落在可站平台上。

        layers: [(y_canvas, [(x1_canvas, x2_canvas), ...]), ...]
        贴边给出的 abs 只有一个候选值（0 或 canvas-窗口），必须能被平台数据
        印证才采信——否则小地图美术里的黄色装饰会让锚点定到错误位置。
        """
        out = []
        for item in layers or []:
            try:
                y = float(item[0])
                xs = [(float(a), float(b)) for a, b in item[1]]
            except (TypeError, ValueError, IndexError):
                continue
            if xs:
                out.append((y, xs))
        out.sort(key=lambda r: r[0])
        self._layers = out

    def _on_platform(self, canvas_x: float, canvas_y: float) -> bool:
        """(canvas_x, canvas_y) 是否落在某个平台层的水平范围内。"""
        if not self._layers:
            return False
        for y, xs in self._layers:
            if abs(y - canvas_y) > LEVEL_TOL_CANVAS:
                continue
            for a, b in xs:
                if a - EDGE_X_TOL_CANVAS <= canvas_x <= b + EDGE_X_TOL_CANVAS:
                    return True
        return False

    # ------------------------------------------------------------------ #
    def update(self, box, dot_local, window_canvas_wh, canvas_wh,
               stitch, now) -> dict:
        """喂入一帧；返回可直接使用的偏移字典。

        box              面板框 (x, y, w, h)
        dot_local        「自己」黄点在面板内的局部坐标 (cx, cy) 或 None
        window_canvas_wh 窗口画布尺寸 (w*k, h*k)
        canvas_wh        整幅画布尺寸 (cw, ch)
        stitch           CanvasStitcher（提供 offset/conf），可为 None
        now              monotonic 时间戳（秒）
        """
        try:
            win_w = float(window_canvas_wh[0])
            win_h = float(window_canvas_wh[1])
            canvas_w = float(canvas_wh[0])
            now_f = float(now)
        except (TypeError, ValueError, IndexError):
            return self.result()
        if not (math.isfinite(win_w) and math.isfinite(win_h)
                and math.isfinite(canvas_w) and math.isfinite(now_f)):
            return self.result()
        self._win_w = win_w
        self._win_h = win_h
        self._canvas_w = canvas_w
        if box is None:
            return self.result()
        try:
            w, h = int(box[2]), int(box[3])
        except (TypeError, ValueError, IndexError):
            return self.result()
        if w <= 0 or h <= 0:
            return self.result()
        if (w, h) != self._box:
            # 换框/换图：相对滚动与锚点坐标系都失效
            self._box = (w, h)
            self._samples.clear()
            self._last_dot = None
            self._anchor = None
            self.abs_off = None
            self.src = "rel"
            self.edge = 0
        self._k = self._win_w / float(w) if self._win_w > 0 else 0.0
        if stitch is not None:
            try:
                ox = float(stitch.offset[0])
                oy = float(stitch.offset[1])
                cf = float(stitch.conf)
                if math.isfinite(ox) and math.isfinite(oy) and math.isfinite(cf):
                    self.offset = [ox, oy]
                    self.conf = cf
            except (AttributeError, TypeError, ValueError, IndexError):
                pass
        if dot_local is None:
            self._last_dot = None
            self._samples.clear()
            self._advance()
            return self.result()
        try:
            cx = float(dot_local[0])
            cy = float(dot_local[1])
        except (TypeError, ValueError, IndexError):
            self._last_dot = None
            self._samples.clear()
            self._advance()
            return self.result()
        if not (math.isfinite(cx) and math.isfinite(cy)):
            self._last_dot = None
            self._samples.clear()
            self._advance()
            return self.result()
        if self._last_dot is not None:
            if (abs(cx - self._last_dot[0]) > CLAMP_DOT_JUMP_PX
                    or abs(cy - self._last_dot[1]) > CLAMP_DOT_JUMP_PX):
                self._samples.clear()     # 换目标：旧样本不作贴边证据
        self._last_dot = (cx, cy)
        self._samples.append((now_f, cx, self.offset[0]))
        if len(self._samples) > 80:
            del self._samples[:len(self._samples) - 80]
        self._check_clamp(now_f, cx, cy, w)
        self._advance()
        return self.result()

    # ------------------------------------------------------------------ #
    def _check_clamp(self, now: float, cx1: float, cy1: float,
                     panel_w: int) -> None:
        """贴边判定：跨度内地图静止、黄点明显横向位移。"""
        if self._k <= 0.0 or len(self._samples) < 4:
            return
        if self._anchor is not None and now - self._anchor_at < 1.0:
            return                       # 刚锚定，留 1s 冷却，避免抖动反复重锚
        t1, cx1, ox1 = self._samples[-1]
        ref = None
        ref_idx = -1
        for idx in range(len(self._samples) - 2, -1, -1):
            t0, cx0, ox0 = self._samples[idx]
            if t1 - t0 >= CLAMP_SPAN_S:
                ref = (t0, cx0, ox0)
                ref_idx = idx
                break
        if ref is None:
            return
        _t0, cx0, ox0 = ref
        win_ox = [s[2] for s in self._samples[ref_idx:]]
        map_drift = max(win_ox) - min(win_ox) if win_ox else abs(ox1 - ox0)
        d_dot = cx1 - cx0
        span = max(1e-3, t1 - _t0)
        if abs(d_dot) < CLAMP_DOT_PX or map_drift > CLAMP_MAP_PX:
            self.edge = 0
            return
        # 换目标（诱饵/装饰）时黄点会「瞬移」：真实走动速度 ≤ 7.8 面板px/s，
        # 再加余量。超过上限说明不是角色在走，是检测跳点，不能当贴边证据。
        if abs(d_dot) > CLAMP_DOT_SPEED_MAX * span:
            self.edge = 0
            return
        half = panel_w * 0.5
        edge = -1 if cx1 < half else 1
        if self._canvas_w <= self._win_w + 1.0:
            abs_off = 0.0                # 整幅可见，没有横向卷轴
        elif edge < 0:
            abs_off = 0.0
        else:
            abs_off = self._canvas_w - self._win_w
        # 贴边锚点必须能被平台数据印证：小地图美术里的黄色装饰同样会「在动 +
        # 地图静止」，光靠运动特征会把锚点定到错误位置。
        if not self._on_platform(abs_off + cx1 * self._k, cy1 * self._k):
            self.edge = 0
            return
        self._anchor = {"abs": abs_off, "off": ox1}
        self._anchor_at = float(now)
        self.abs_off = abs_off
        self.src = "clamp"
        self.edge = edge

    def _advance(self) -> None:
        """锚定后按相对滚动平移；越界说明滚动累计失真，丢弃重锚。"""
        if self._anchor is None or self._k <= 0.0:
            return
        abs_now = self._anchor["abs"] + (self.offset[0] - self._anchor["off"]) * self._k
        if self._canvas_w <= self._win_w + 1.0:
            self.abs_off = 0.0
            self.src = "clamp"
            return
        limit = self._canvas_w - self._win_w
        if abs_now < -ANCHOR_TOL_CANVAS or abs_now > limit + ANCHOR_TOL_CANVAS:
            self._anchor = None
            self.abs_off = None
            self.src = "rel"
            self.edge = 0
            return
        self.abs_off = min(max(0.0, abs_now), limit)
        self.src = "clamp"

    # ------------------------------------------------------------------ #
    def result(self) -> dict:
        """offset=面板px相对滚动；abs=画布px绝对偏移；abs_panel=面板px。"""
        abs_panel = (None if self.abs_off is None or self._k <= 0.0
                     else float(self.abs_off) / self._k)
        return {
            "offset": list(self.offset),
            "abs": None if self.abs_off is None else float(self.abs_off),
            "abs_panel": abs_panel,
            "src": str(self.src),
            "conf": float(self.conf),
            "edge": int(self.edge),
        }
