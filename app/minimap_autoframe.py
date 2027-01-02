"""小地图深色画布（inner_box）的自适应检测。

按《01_小地图定位与世界坐标解算》§3 的自适应画布寻框实现：
1. 只在画面左上角 ROI 内做 Canny 边缘 → 找闭合矩形候选；
2. 用"位置 + 尺寸 + 宽高比 + 暗色占比 + 均值亮度"过滤，跳过上方标题文字栏；
3. 面积优先、暗色比例辅助排序；
4. 沿四边向内扫描均值亮度，剥掉 1~3px 的浅色描边与标题分割线。

与手画框完全解耦：ROI 由画面比例给出，不再依赖手画区域；
本模块只输出检测结果，不接管任何画布/按键逻辑。
"""

from __future__ import annotations

import numpy as np

try:
    import cv2
except Exception:  # 缺 cv2 时直接判定不可用，不炸主流程
    cv2 = None

# 文档 §3.1 的 ROI 是「左上角 40% 宽 × 35% 高」。取 50% 高是因为本作画布
# 位于 y≈30%，35% 会把画布底边切掉。ROI 本身即是位置先验，无需额外约束。
ROI_W_RATIO = 0.40
ROI_H_RATIO = 0.50

MIN_W = 90               # 实测本作画布 127 宽（视频逐帧测定），文档 100 偏严
MIN_H = 45               # 实测本作画布仅 70 高；文档 80 会把整类地图误判 too_small
MAX_W_RATIO = 0.85       # 画布不应超过 ROI 的 85% 宽，挡掉整块游戏场景（长条图会占满 ROI 宽）
MAX_H_RATIO = 0.80       # 同上，挡掉纵向大暗块
# 文档写 0.4~3.0，那是方图的经验值；长条小地图（纵向 0.12 的全图窗口、
# 横向 4.6 的长图窗口）会被直接判 aspect 淘汰，退而选内部小块。
ASPECT_LO = 0.22
ASPECT_HI = 6.00
DARK_VALUE = 85          # 暗色判定：B/G/R 同时低于它
DARK_RATIO_MIN = 0.40    # 文档：dark_ratio > 0.40
MEAN_MAX = 110           # 文档：mean < 110
# 0 表示允许候选贴识别区边缘：识别区本身可能已把小地图裁掉一部分，
# 此时若继续按"必须留白"淘汰，只会退而选中内部的错误子矩形。
EDGE_MARGIN = 0
EDGE_SCAN = 12           # 剥边时最多向内扫描多少像素
BRIGHT_MEAN = 90         # 边界行/列均值高于它视为浅色描边
CANVAS_MED_MAX = 160     # 画布行/列的亮度中位上限：实测面板底 177、画布 ≤155


def available() -> bool:
    return cv2 is not None


def _dark_stats(img: np.ndarray) -> tuple[float, float]:
    """返回 (暗色占比, 均值亮度)。img 为 BGR。"""
    b = img[:, :, 0]
    g = img[:, :, 1]
    r = img[:, :, 2]
    dark = ((b < DARK_VALUE) & (g < DARK_VALUE) & (r < DARK_VALUE)).mean()
    return float(dark), float(img.mean())


def _accept(patch: np.ndarray, x: int, y: int, w: int, h: int,
            roi_w: int, roi_h: int) -> tuple[bool, float, float, str]:
    """单候选判据：尺寸 → 宽高比 → ROI 完整性 → 暗色占比 → 均值亮度。"""
    if w < MIN_W or h < MIN_H:
        return False, 0.0, 0.0, "too_small"
    if w > roi_w * MAX_W_RATIO or h > roi_h * MAX_H_RATIO:
        return False, 0.0, 0.0, "too_large"
    aspect = w / float(h)
    if not (ASPECT_LO <= aspect <= ASPECT_HI):
        return False, 0.0, 0.0, "aspect"
    if (x < EDGE_MARGIN or y < EDGE_MARGIN
            or x + w > roi_w - EDGE_MARGIN or y + h > roi_h - EDGE_MARGIN):
        return False, 0.0, 0.0, "clipped_by_roi"
    if patch.size == 0:
        return False, 0.0, 0.0, "empty"
    dark, mean = _dark_stats(patch)
    if dark < DARK_RATIO_MIN:
        return False, dark, mean, "dark_ratio"
    if mean >= MEAN_MAX:
        return False, dark, mean, "too_bright"
    return True, dark, mean, "ok"


def _refine(bgr: np.ndarray, box: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    """沿四边向内剥掉浅色描边/分割线；坐标相对 bgr 左上角（文档 §3.3）。"""
    x, y, w, h = box
    crop = bgr[y:y + h, x:x + w]
    if crop.size == 0:
        return box
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    sh, sw = gray.shape

    edge_y = int(min(EDGE_SCAN, max(2, sh // 10)))
    top_in = 0
    while top_in < edge_y and float(gray[top_in, :].mean()) >= BRIGHT_MEAN:
        top_in += 1
    bot_in = 0
    while bot_in < edge_y and float(gray[sh - 1 - bot_in, :].mean()) >= BRIGHT_MEAN:
        bot_in += 1

    rows = gray[top_in:max(top_in + 5, sh - bot_in), :]
    edge_x = int(min(EDGE_SCAN, max(2, sw // 15)))
    left_in = 0
    while left_in < edge_x and float(rows[:, left_in].mean()) >= BRIGHT_MEAN:
        left_in += 1
    right_in = 0
    while right_in < edge_x and float(rows[:, sw - 1 - right_in].mean()) >= BRIGHT_MEAN:
        right_in += 1

    return (x + left_in,
            y + top_in,
            max(10, w - left_in - right_in),
            max(10, h - top_in - bot_in))


def _longest_run(flags: np.ndarray, max_gap: int) -> tuple[int, int] | None:
    """在布尔序列里找最长连续段，允许中间断不超过 max_gap 个 False。"""
    best = None
    start = last = None
    for i, v in enumerate(flags):
        if v:
            if start is None:
                start = i
            last = i
        else:
            if start is not None and i - last > max_gap:
                if best is None or last - start > best[1] - best[0]:
                    best = (start, last)
                start = last = None
    if start is not None:
        if best is None or last - start > best[1] - best[0]:
            best = (start, last)
    return best


def _first_run(flags: np.ndarray, max_gap: int,
               min_len: int) -> tuple[int, int] | None:
    """从上往下找第一个长度 >= min_len 的连续段（小地图总在左上角最上方）。"""
    start = last = None
    for i, v in enumerate(flags):
        if v:
            if start is None:
                start = i
            last = i
        else:
            if start is not None and i - last > max_gap:
                if last - start + 1 >= min_len:
                    return (start, last)
                start = last = None
    if start is not None and last - start + 1 >= min_len:
        return (start, last)
    return None


def _projection_box(sub: np.ndarray) -> tuple[int, int, int, int] | None:
    """暗占比投影定位画布：先纵向找「深色带」，再在其内横向找左右边界。

    本作小地图是「深色画布 + 周围浅蓝面板」的结构，画布内部可能是
    深色天空叠浅色地面（如 127×70 的遗迹之星2），单一暗色阈值切不出整块，
    Canny 又会被内部地形纹理打散。按行/列暗占比投影则不受内部纹理影响：
    面板背景几乎不含暗像素，画布每一行都有明显暗占比。

    纵向只在 ROI 上部 60% 内搜索并取「第一个够高的段」：ROI 下半部分是
    游戏场景，暗色地形会把「最长段」选到画面下方去。
    """
    sh, sw = sub.shape[:2]
    band_w = max(60, int(sw * 0.30))        # 只看左侧窄带，避开右侧游戏世界
    # 纵向搜索窗从 42% 放宽到 60%：长条/高图的小地图窗口本身就很长，
    # 42% 会在窗口中部截断，段高不足 → 被判 too_large/clipped 后选错框。
    y_limit = max(MIN_H * 2, int(sh * 0.60))
    # 整高都算中位：段搜索只在 y_limit 内，但下边界需要向下扩展出该范围
    left = sub[:, :band_w]
    gray = cv2.cvtColor(left, cv2.COLOR_BGR2GRAY)

    # 用「亮度中位」而不是暗占比：面板底色（实测 177）与画布（≤155）能干净分开，
    # 暗占比会把面板的深色细边框和阴影算进来，导致左右各多出 5~12px。
    rows_med = np.median(gray, axis=1)
    # 间隙容忍设得很小（2 行）：地图名与画布之间只隔几行亮边，
    # 容忍过大会把上方孤立的暗行（文字底边/分隔线）连进画布。
    # 先在上部找（正常布局小地图贴左上）；找不到再全高兜底——识别区位置随
    # 游戏窗口大小/位置变化，画布可能整体落在上部之外。
    seg = _first_run(rows_med[:y_limit] < CANVAS_MED_MAX,
                     max_gap=2, min_len=MIN_H)
    if seg is None:
        seg = _first_run(rows_med < CANVAS_MED_MAX, max_gap=2, min_len=MIN_H)
    if seg is None:
        return None
    y0, y1 = seg

    # 向下扩展：本作画布上半是深色天空、下半是浅色地面（实测 115~202），
    # 只按深色段截断会把地面切掉，而黄点常落在地面区（实测 cy≈画布 57%）。
    # 沿"非纯白面板色"延伸到面板底边，最多扩到核心高度的 1.6 倍防跑飞。
    max_bottom = min(sh - 1, y0 + int((y1 - y0 + 1) * 1.6))
    while y1 < max_bottom and rows_med[y1 + 1] <= 240:
        y1 += 1

    # 横向在整行宽度上取「最左侧足够长的暗列段」：小地图总贴左边，
    # 且不能用窄带截断（小画幅下窄带会把画布右侧切掉）。
    full_gray = cv2.cvtColor(sub[y0:y1 + 1], cv2.COLOR_BGR2GRAY)
    cols_med = np.median(full_gray, axis=0)
    # 间隙容忍 1 列：面板左右各有一条 1px 深色描边（实测 x=1 亮度 44、
    # x=5 才是画布边框 13），容忍稍大就会把描边和画布连成一片、框宽虚增 12px。
    seg2 = _first_run(cols_med < CANVAS_MED_MAX, max_gap=1, min_len=MIN_W)
    if seg2 is None:
        return None
    x0, x1 = seg2
    if x1 - x0 + 1 < MIN_W:
        return None
    return (int(x0), int(y0), int(x1 - x0 + 1), int(y1 - y0 + 1))


def _finish(sub: np.ndarray, best: tuple, rx: int, ry: int,
            rw: int, rh: int) -> dict:
    """剥边 + 复检 + 组装返回值（(x,y,w,h) 为 ROI 内坐标）。"""
    score, (bx, by, bw, bh), dark, mean, src = best
    ix, iy, iw, ih = _refine(sub, (bx, by, bw, bh))
    ok2, _d2, _m2, _why2 = _accept(sub[iy:iy + ih, ix:ix + iw],
                                   ix, iy, iw, ih, rw, rh)
    if not ok2:
        ix, iy, iw, ih = bx, by, bw, bh
    return {
        "ok": True,
        "x": rx + ix,
        "y": ry + iy,
        "w": iw,
        "h": ih,
        "score": round(score, 1),
        "dark": round(dark, 3),
        "mean": round(mean, 1),
        "reason": src,
    }


def find_canvas(frame: np.ndarray, panel: tuple[int, int, int, int]) -> dict:
    """兼容旧调用：文档版 find_inner_box 直接返回的就是画布，无需再切标题。"""
    if frame is None:
        return {"ok": False, "x": 0, "y": 0, "w": 0, "h": 0, "title_h": 0}
    x, y, w, h = (int(v) for v in panel)
    return {"ok": True, "x": x, "y": y, "w": w, "h": h, "title_h": 0}


def find_inner_box(frame: np.ndarray,
                   roi: tuple[int, int, int, int] | None = None) -> dict:
    """检测小地图深色画布（文档 §3.1 流水线）。

    参数 frame: BGR 整帧；roi: 可选 (x, y, w, h)，缺省取左上角比例区域。
    返回 dict：ok / x / y / w / h（相对整帧坐标）/ score / dark / mean / reason。
    reason 取值：edge / mask / no_candidate / unavailable / empty_roi。
    """
    empty = {"ok": False, "x": 0, "y": 0, "w": 0, "h": 0,
             "score": 0.0, "dark": 0.0, "mean": 0.0, "reason": "unavailable"}
    if cv2 is None or frame is None:
        return empty
    if getattr(frame, "ndim", 0) != 3 or frame.shape[2] not in (3, 4):
        return empty
    if frame.shape[2] == 4:
        frame = frame[:, :, :3]
    fh, fw = frame.shape[:2]
    if fh <= 0 or fw <= 0:
        return {**empty, "reason": "empty_roi"}
    if roi is None:
        roi = (0, 0, int(fw * ROI_W_RATIO), int(fh * ROI_H_RATIO))
    rx, ry, rw, rh = (int(v) for v in roi)
    rx = max(0, min(rx, fw - 1))
    ry = max(0, min(ry, fh - 1))
    rw = max(1, min(rw, fw - rx))
    rh = max(1, min(rh, fh - ry))
    sub = frame[ry:ry + rh, rx:rx + rw]
    if sub.size == 0:
        return {**empty, "reason": "empty_roi"}

    gray = cv2.cvtColor(sub, cv2.COLOR_BGR2GRAY)

    # 主路径：暗占比投影。对「深色画布 + 浅色面板」最稳，不受内部地形纹理干扰。
    proj = _projection_box(sub)
    if proj is not None:
        px, py, pw, ph = proj
        ok, dark, mean, _why = _accept(sub[py:py + ph, px:px + pw],
                                       px, py, pw, ph, rw, rh)
        if ok:
            score = float(pw * ph) * (0.5 + dark)
            return _finish(sub, (score, proj, dark, mean, "projection"),
                           rx, ry, rw, rh)

    edges = cv2.Canny(gray, 30, 100)
    contours, _ = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    best = None
    for cnt in contours:
        x, y, w, h = cv2.boundingRect(cnt)
        if w * h < 0.02 * rw * rh:      # 过小的候选直接跳过
            continue
        patch = sub[y:y + h, x:x + w]
        ok, dark, mean, _why = _accept(patch, x, y, w, h, rw, rh)
        if not ok:
            continue
        score = float(w * h) * (0.5 + dark)   # 面积优先，暗色比例辅助
        if best is None or score > best[0]:
            best = (score, (x, y, w, h), dark, mean, "edge")

    if best is None:
        # 备选分支：纯深色掩码 + 形态学闭运算，找最大暗色块
        mask = ((sub[:, :, 0] < DARK_VALUE)
                & (sub[:, :, 1] < DARK_VALUE)
                & (sub[:, :, 2] < DARK_VALUE)).astype(np.uint8) * 255
        kernel = np.ones((5, 5), np.uint8)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for cnt in contours:
            x, y, w, h = cv2.boundingRect(cnt)
            patch = sub[y:y + h, x:x + w]
            ok, dark, mean, _why = _accept(patch, x, y, w, h, rw, rh)
            if not ok:
                continue
            score = float(w * h) * (0.5 + dark)
            if best is None or score > best[0]:
                best = (score, (x, y, w, h), dark, mean, "mask")
        if best is None:
            return {**empty, "reason": "no_candidate"}

    score, (bx, by, bw, bh), dark, mean, src = best
    return _finish(sub, (score, (bx, by, bw, bh), dark, mean, src),
                   rx, ry, rw, rh)


def local_to_canvas(local_x, local_y, offset):
    """黄点局部坐标 + 画布累积偏移 → 画布（地图）坐标。

    没有地图 miniMap 元数据（width/height/centerX）时，这是唯一可用的
    绝对坐标系：以巡路起点为原点，随画布滚动累积平移。巡路、跳台对齐、
    卡死恢复都在这套坐标里闭环，不依赖世界像素。
    """
    try:
        ox = float(offset[0]) if offset else 0.0
        oy = float(offset[1]) if offset else 0.0
    except (TypeError, ValueError, IndexError):
        ox = oy = 0.0
    return (ox + float(local_x), oy + float(local_y))


class CanvasStitcher:
    """画布自拼接：累积小地图滚动偏移，作为卷轴逆解的 offset 来源。

    大地图的小地图只显示局部窗口，角色离开边界后窗口跟随滚动、黄点保持居中，
    因此画布内容的帧间平移量就是地图 offset 的变化量。累积后与黄点局部坐标
    合成稳定的地图坐标：

        地图坐标 = offset + 黄点局部坐标

    模板取画布左上区域（避开中心黄点与下方地面动画），且只在模板附近搜索，
    避免匹配到画面里其它相似的深色地形。
    """

    def __init__(self, tpl=(10, 55, 90, 55), search=40, min_conf=0.85,
                 max_step=5.0):
        self.tpl = tpl
        self.search = search
        self.min_conf = min_conf
        self.anchor = None            # 锚定帧（绝对比较，杜绝逐帧噪声累积）
        self.anchor_mask = None       # V3：只让锚定帧的不透明地形参与匹配
        self.anchor_off = [0.0, 0.0]  # 锚定帧相对起点的偏移
        self.offset = [0.0, 0.0]
        self.conf = 0.0
        self.frames = 0
        self.max_step = max_step

    def reset(self):
        self.anchor = None
        self.anchor_mask = None
        self.anchor_off = [0.0, 0.0]
        self.offset = [0.0, 0.0]
        self.conf = 0.0
        self.frames = 0

    def _template_rect(self, h: int, w: int) -> tuple[int, int, int, int]:
        """按当前画布尺寸取拼接模板。

        长条小地图高度可能只有 ~90px，固定模板 (10,55,90,55) 需要 110px 高，
        放不下时 `update()` 会整层跳过（off 恒 0、conf 0，卷轴逆解直接失效）；
        这里改为「固定模板放得下就用，放不下按比例缩到上半区」。
        """
        if self.tpl:
            tx, ty, tw, th = (int(v) for v in self.tpl)
            if tw >= 16 and th >= 10 and tx + tw <= w and ty + th <= h:
                return tx, ty, tw, th
        tw = max(16, min(int(round(w * 0.45)), max(16, w - 2)))
        th = max(10, min(int(round(h * 0.30)), max(10, h - 2)))
        tx = max(0, min(int(round(w * 0.05)), max(0, w - tw)))
        ty = max(0, min(int(round(h * 0.55)), max(0, h - th)))
        return tx, ty, tw, th

    def _match(self, anchor, gray, terrain_mask=None, tpl_rect=None):
        """在 gray 中定位 anchor 的模板，返回 (dx, dy, conf, edge)。"""
        h, w = gray.shape[:2]
        if anchor is None or anchor.shape[:2] != (h, w):
            return 0.0, 0.0, 0.0, True
        tx, ty, tw, th = (tpl_rect if tpl_rect is not None
                          else self._template_rect(h, w))
        tpl = anchor[ty:ty + th, tx:tx + tw]
        if tpl.shape[:2] != (th, tw):
            return 0.0, 0.0, 0.0, True
        mask = None
        if terrain_mask is not None:
            mask = terrain_mask[ty:ty + th, tx:tx + tw]
            if mask.shape != tpl.shape or cv2.countNonZero(mask) < 8:
                return 0.0, 0.0, 0.0, True
        sx0, sy0 = max(0, tx - self.search), max(0, ty - self.search)
        sx1 = min(w, tx + tw + self.search)
        sy1 = min(h, ty + th + self.search)
        win = gray[sy0:sy1, sx0:sx1]
        if win.shape[0] < th or win.shape[1] < tw:
            return 0.0, 0.0, 0.0, True
        if mask is None:
            res = cv2.matchTemplate(win, tpl, cv2.TM_CCOEFF_NORMED)
        else:
            res = cv2.matchTemplate(win, tpl, cv2.TM_CCOEFF_NORMED, mask=mask)
        res = np.nan_to_num(res, nan=-1.0, posinf=-1.0, neginf=-1.0)
        _mn, mx, _ml, loc = cv2.minMaxLoc(res)
        bx, by = int(loc[0]), int(loc[1])
        if np.array_equal(win[by:by + th, bx:bx + tw], tpl):
            dx = float(bx + sx0 - tx)
            dy = float(by + sy0 - ty)
        else:
            dx = float(bx + sx0 - tx) + self._sub(res, bx, by, 0)
            dy = float(by + sy0 - ty) + self._sub(res, bx, by, 1)
        rh, rw = res.shape[:2]
        edge = (loc[0] <= 0 or loc[1] <= 0
                or loc[0] >= rw - 1 or loc[1] >= rh - 1)
        return dx, dy, float(mx), edge

    def update(self, gray, terrain_mask=None):
        """输入画布灰度图及可选地形掩膜，返回 (offset, conf)。

        与锚定帧做绝对匹配：静止画面下位移恒为 0，offset 不会漂；
        位移接近搜索半径（或匹配置信不足、贴边）时把当前帧设为新锚定，
        把已测到的位移固化进 anchor_off 后继续累积。
        """
        if cv2 is None or gray is None:
            return list(self.offset), self.conf
        if getattr(gray, "ndim", 0) == 3:
            gray = cv2.cvtColor(gray, cv2.COLOR_RGB2GRAY)
        mask = None
        if terrain_mask is not None:
            if terrain_mask.shape[:2] != gray.shape[:2]:
                self.conf = 0.0
                return list(self.offset), self.conf
            mask = np.where(terrain_mask > 0, 255, 0).astype(np.uint8)
        h, w = gray.shape[:2]
        tpl_rect = self._template_rect(h, w)
        tx, ty, tw, th = tpl_rect
        if tw < 8 or th < 6 or tx + tw > w or ty + th > h:
            return list(self.offset), self.conf

        def _mask_usable() -> bool:
            if mask is None:
                return True
            sub_m = mask[ty:ty + th, tx:tx + tw]
            return sub_m.shape[:2] == (th, tw) and cv2.countNonZero(sub_m) >= 8

        if self.anchor is None or self.anchor.shape[:2] != (h, w):
            if _mask_usable():
                self.anchor = gray.copy()
                self.anchor_mask = None if mask is None else mask.copy()
                self.anchor_off = list(self.offset)
            else:
                self.conf = 0.0
            return list(self.offset), self.conf
        dx, dy, conf, edge = self._match(self.anchor, gray, self.anchor_mask,
                                         tpl_rect=tpl_rect)
        self.conf = conf
        # 低置信度或单帧位移越限：不写入不可信位移，仅在当前帧地形掩膜有效时重锚
        if (conf < self.min_conf
                or abs(dx) > self.max_step or abs(dy) > self.max_step):
            if _mask_usable():
                self.anchor = gray.copy()
                self.anchor_mask = None if mask is None else mask.copy()
                self.anchor_off = list(self.offset)
            self.frames += 1
            return list(self.offset), self.conf
        self.offset[0] = self.anchor_off[0] - dx
        self.offset[1] = self.anchor_off[1] - dy
        # 贴搜索窗边缘 / 位移已接近单帧上限：固化本次位移后重锚。
        # 贴近上限必须先固化再重锚，否则下一次匹配的 dx 会超过 max_step，
        # 被当成「突跳」直接丢弃 —— 帧间位移会按比例漏计（实测 3px/帧时只累计一半）。
        if (edge
                or abs(dx) > self.max_step * 0.5
                or abs(dy) > self.max_step * 0.5):
            if _mask_usable():
                self.anchor = gray.copy()
                self.anchor_mask = None if mask is None else mask.copy()
                self.anchor_off = list(self.offset)
        self.frames += 1
        return list(self.offset), self.conf


    @staticmethod
    def _sub(res, x, y, axis):
        """抛物线插值细化到亚像素，避免逐帧取整累积漂移。"""
        h, w = res.shape[:2]
        if axis == 0:
            if x <= 0 or x >= w - 1:
                return 0.0
            a, b, c = res[y, x - 1], res[y, x], res[y, x + 1]
        else:
            if y <= 0 or y >= h - 1:
                return 0.0
            a, b, c = res[y - 1, x], res[y, x], res[y + 1, x]
        den = float(a) - 2.0 * float(b) + float(c)
        if abs(den) < 1e-6:
            return 0.0
        return float(0.5 * (float(a) - float(c)) / den)

