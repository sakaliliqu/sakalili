"""小地图标记的纯 CV 检测（黄菱形=我 / 红圆=其他玩家 / 橙圆=队友）。

不经过 YOLO：在小地图子区域的原生像素上做 HSV 阈值 + 连通域 + 形状判据。
参数来自实测（130×130 小地图）：

- 黄菱形：6×6，H 56–60°、S≈1、V 213–255，中心 2×2 偏白；填充率约 0.56–0.67；
- 红圆：5×5，H≈0°、S≈1、V 212–255，填充率约 0.84；
- 橙圆：5×5（个别 7×5），H 32–42°、S≈1、V 207–255，填充率 0.84–0.89；
- 干扰：平台高光/灯火 V 102–150；队友头顶黄色“+”只有 3×3/5px。
"""

from __future__ import annotations

import numpy as np

try:
    import cv2
except Exception:  # 打包/环境缺 cv2 时不炸主流程
    cv2 = None

# OpenCV HSV 口径（H 0–179）：黄 52–66°、红跨 0°、橙 24–46°
_HSV_RANGES = {
    # 01 §4.1：低饱和抗锯齿边缘与核心亮黄色统一按文档阈值。
    "me": (((22, 80, 185), (32, 255, 255)),),
    "other": (((0, 200, 170), (6, 255, 255)),
              ((174, 200, 170), (180, 255, 255))),
    "teammate": (((12, 200, 170), (23, 255, 255)),),
}

# ---- 黄菱形加固（只作用于 me，不影响红圆/橙圆） ----
ME_LOCAL_WINDOW_PX = 12        # 上一帧位置附近优先搜索的半窗（小地图像素）
                               # 24 太大：小地图上同时有多个黄点（其他玩家/标记），
                               # 相邻目标相距 10~20px 时会被 ±24 窗口「顺走」，
                               # 表现为黄点突然跳到别人身上、world 直接偏几千像素。
ME_ME_VEL_MAX = 4.0            # 帧间速度上限（像素/帧），用于位置预测的门控
ME_ME_GATE_MIN = 6.0           # 预测位置的最小接纳半径（像素）
ME_CENTER_TOL = 10.0           # 卷轴小地图：允许偏离视窗中心的最大像素
ME_MAX_MISSES = 3              # 连续未命中达到 3 帧才判失效
ME_WHITE_S_MAX = 170           # 白心：S 上限（OpenCV 0~255）
ME_WHITE_V_MIN = 185           # 白心：V 下限
ME_REQUIRE_WHITE_CORE = True   # 是否要求中心白心二次确认

# ---- 小目标放宽（只作用于面积/边长很小的黄菱形） ----
# 6×6 的菱形在移动时边缘会被重采样：approxPolyDP 顶点在 3~6 之间跳、
# 白心只有 1~2px（S 在 145~216 之间漂）、填充率偶尔到 0.84。固定按大目标判会
# 出现「一移动就找不到」，因此对小目标单独放宽，大目标维持原判据。
ME_SMALL_AREA = 30             # 面积 ≤ 它算小目标
ME_SMALL_SIDE = 8              # 或任一边长 ≤ 它算小目标
ME_SMALL_VERTICES = (3, 6)     # 小目标允许的顶点数（大目标仍要求正好 4）
ME_SMALL_EXTENT = (0.40, 1.00) # 小目标填充率范围（大目标 0.45~0.80）
                               # 真机 4×4 菱形会被像素对齐成实心块，extent=1.0
ME_WHITE_S_MAX_SMALL = 200     # 小目标白心 S 上限（纯黄 S≈255 仍会被挡掉）
ME_WHITE_SMALL_RADIUS = 2      # 小目标在中心 5×5 内找最白像素（抵抗亚像素抖动）

# ---- 颜色兜底（只在上帧局部窗口、形状判据全照旧时使用） ----
# 01 §4.1 已把抗锯齿低饱和边缘纳入主阈值，兜底与主路径保持一致。
ME_COLOR_RELAX_S_MIN = 80
ME_COLOR_RELAX_V_MIN = 185

# ---- 设计文档 §4.1 口径：尺寸集合 / 六项评分 / 粘连滑窗 / 掩膜模板 ----
# 只做「加严 + 重排序 + 补搜」，绝不覆盖已有结果：评分不达标就回退原路径。
ME_DOC_ENABLE = True           # 文档口径总开关（尺寸集合 + 六项评分 + 滑窗）
ME_DOC_SIDES = (4, 7)          # 连通域边长集合 (4,4)~(7,7)
ME_DOC_AREA = (5, 60)          # 面积集合 5~60 px
ME_DOC_DENSITY_MIN = 0.40      # 填充密度下限（2026-12-18 #39：原 0.28 会放过 2px 同色黄线碎块）
ME_SLIDE_SIDES = (5, 6)        # 粘连长条内部滑窗边长 5×5~6×6
ME_DOC_SCORE_MIN = 3.00        # 六项评分接受门限（满分 4.25）
ME_DOC_SCORE_FULL = 4.25       # 六项满分，仅用于把分数折算成 conf
ME_DOC_MAX_WINDOWS = 900       # 单帧滑窗评分上限（大块同色区域的耗时保护）
ME_CORE_S_MIN = 235            # CoreRatio：S ≥ 235 的像素占比
ME_STD_REF = 28.0              # (1-σ_BGR/28) 的归一化分母
ME_REF_DENSITY = 0.60          # 菱形期望填充率（实测 0.56~0.67）
ME_W_CORE = 1.35               # 六项权重：CoreRatio
ME_W_STD = 1.00                #          颜色离散度
ME_W_AREA = 0.55               #          面积贴合
ME_W_SQUARE = 0.35             #          方形贴合
ME_W_DENSITY = 0.45            #          密度贴合
ME_W_SYM = 0.55                #          镜像对称

# ---- 高饱和亮黄外圈硬校验（排除砂岩/浅棕等暗黄底图误判为玩家黄菱形）----
ME_YELLOW_CORE_S_MIN = 165     # 玩家黄菱形外圈饱和度下限（真点 S≈235~255，砂岩底图 S≈80~135）
ME_YELLOW_CORE_V_MIN = 200     # 玩家黄菱形外圈亮度下限（真点 V≈213~255）
ME_YELLOW_CORE_MIN_PX = 3      # 连通域内至少含 3 个高饱和亮黄像素

# ---- 掩膜模板动态追踪（只在已有上帧位置时启用） ----
ME_TPL_ENABLE = True           # 是否启用模板追踪
ME_TPL_SIZE = 7                # 模板边长（px）
ME_TPL_RADIUS = 20             # 只在上一帧坐标半径 20px 内匹配
ME_TPL_SCORE = 0.78            # TM_CCOEFF_NORMED 得分门限（零均值比 CCORR 严，叠加亮黄核心校验防误锁）
ME_TPL_REFRESH = 0.90          # 得分高于它时刷新模板（动态追踪）
ME_TPL_MIN_CONF = 0.50         # 只有高分确认过的黄点才写入模板

# ---- 红点（其他玩家）/ 蓝圈（传送门）：随检测结果一并返回 ----
EXTRA_MARKERS_ENABLE = True
EXTRA_RED = (180, 75, 75)      # RGB：R>180、G<75、B<75
EXTRA_RED_SIZE = (2, 60)       # 边长 2~60 px
EXTRA_BLUE = (180, 130, 100)   # RGB：B>180、G>130、R<100
EXTRA_BLUE_SIZE = (4, 120)     # 边长 4~120 px


def _is_small_me(w: int, h: int, area: int) -> bool:
    return area <= ME_SMALL_AREA or max(w, h) <= ME_SMALL_SIDE


def _has_yellow_core(hsv: np.ndarray, x: int, y: int, w: int, h: int) -> bool:
    """校验连通域内存在高饱和亮黄外圈像素（排除低饱和砂岩/土黄底图）。"""
    if w <= 0 or h <= 0:
        return False
    y0, y1 = max(0, int(y)), min(hsv.shape[0], int(y + h))
    x0, x1 = max(0, int(x)), min(hsv.shape[1], int(x + w))
    patch = hsv[y0:y1, x0:x1]
    if patch.size == 0:
        return False
    (h_lo, _, _), (h_hi, _, _) = _HSV_RANGES["me"][0]
    core = (
        (patch[:, :, 0] >= h_lo) & (patch[:, :, 0] <= h_hi)
        & (patch[:, :, 1] >= ME_YELLOW_CORE_S_MIN)
        & (patch[:, :, 2] >= ME_YELLOW_CORE_V_MIN)
    )
    return int(np.count_nonzero(core)) >= ME_YELLOW_CORE_MIN_PX


def _me_criteria_ok(hsv: np.ndarray, x: int, y: int, w: int, h: int, area: int,
                    vertices: int, extent: float, aspect: float) -> bool:
    """黄菱形的硬判据（正常路径与颜色兜底共用，保证两处不漂移）。"""
    small = _is_small_me(w, h, area)
    v_lo, v_hi = ME_SMALL_VERTICES if small else (4, 4)
    e_lo, e_hi = ME_SMALL_EXTENT if small else (0.45, 0.80)
    return (v_lo <= vertices <= v_hi and e_lo <= extent <= e_hi
            and 0.65 <= aspect <= 1.55
            and _has_yellow_core(hsv, x, y, w, h)
            and _has_white_core(hsv, x, y, w, h, small))


def _me_score(hsv: np.ndarray, mask: np.ndarray, x: int, y: int, w: int,
              h: int, extent: float) -> float:
    """黄菱形连续打分：以高饱和亮黄核心占比与 S/V 为主，叠加菱形填充贴合度（0~0.99）。

    正常/放宽/颜色兜底三条路径共用；只在多候选排序时起作用，不参与硬判据。
    """
    comp = mask[y:y + h, x:x + w]
    sel = comp.astype(bool)
    if not sel.any():
        return 0.0
    patch = hsv[y:y + h, x:x + w]
    v_mean = float(patch[:, :, 2][sel].mean()) / 255.0
    s_mean = float(patch[:, :, 1][sel].mean()) / 255.0
    (h_lo, _, _), (h_hi, _, _) = _HSV_RANGES["me"][0]
    core = (
        sel
        & (patch[:, :, 0] >= h_lo) & (patch[:, :, 0] <= h_hi)
        & (patch[:, :, 1] >= ME_YELLOW_CORE_S_MIN)
        & (patch[:, :, 2] >= ME_YELLOW_CORE_V_MIN)
    )
    core_ratio = float(np.count_nonzero(core)) / float(max(1, int(sel.sum())))
    extent_fit = max(0.0, 1.0 - abs(float(extent) - ME_REF_DENSITY) / 0.50)
    return round(min(0.99, max(0.0, 0.35 * core_ratio + 0.25 * s_mean
                                + 0.20 * v_mean + 0.20 * extent_fit)), 3)


def _has_white_core(hsv: np.ndarray, x: int, y: int, w: int, h: int,
                    small: bool = False) -> bool:
    """菱形中心是否存在低饱和高亮像素（白心）。

    小目标（6×6 菱形）的白心只有 1~2px，移动时会落到相邻像素上，S 会从
    145 漂到 216；因此小目标把搜索范围放到中心 5×5、S 上限放到 200，
    纯黄色填充（S≈255）仍会被拒绝。
    """
    if not ME_REQUIRE_WHITE_CORE:
        return True
    cx = x + w // 2
    cy = y + h // 2
    if small:
        r = ME_WHITE_SMALL_RADIUS
        s_max = ME_WHITE_S_MAX_SMALL
    else:
        r = 1 if min(w, h) >= 5 else 0
        s_max = ME_WHITE_S_MAX
    y0, y1 = max(0, cy - r), min(hsv.shape[0], cy + r + 1)
    x0, x1 = max(0, cx - r), min(hsv.shape[1], cx + r + 1)
    patch = hsv[y0:y1, x0:x1]
    if patch.size == 0:
        return False
    white = (patch[:, :, 1] <= s_max) & (patch[:, :, 2] >= ME_WHITE_V_MIN)
    return int(white.sum()) >= 1


def available() -> bool:
    return cv2 is not None


def _components(mask: np.ndarray):
    if cv2 is None:
        return []
    n, labels, stats, cents = cv2.connectedComponentsWithStats(mask, 8)
    out = []
    for i in range(1, n):
        x, y, w, h, area = (int(v) for v in stats[i])
        out.append((x, y, w, h, area, float(cents[i][0]), float(cents[i][1])))
    return out


def _shape_of(mask: np.ndarray, x: int, y: int, w: int, h: int) -> tuple[int, float]:
    """返回 (approxPolyDP 顶点数, 圆度)。只裁局部 bbox + 1px 黑边，与整图拓扑等价且免整幅分配。"""
    if w <= 0 or h <= 0:
        return 0, 0.0
    sub = np.zeros((h + 2, w + 2), dtype=mask.dtype)
    sub[1:h + 1, 1:w + 1] = mask[y:y + h, x:x + w]
    contours, _ = cv2.findContours(sub, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return 0, 0.0
    c = max(contours, key=cv2.contourArea)
    peri = cv2.arcLength(c, True) or 1.0
    approx = cv2.approxPolyDP(c, 0.06 * peri, True)
    area = max(cv2.contourArea(c), 1.0)
    circularity = 4.0 * np.pi * area / (peri * peri)
    return int(len(approx)), float(min(1.5, circularity))


def _mask_symmetry(sel: np.ndarray) -> float:
    """上下镜像与左右镜像的一致度均值（0~1），对应文档的 Symmetry 项。"""
    h, w = sel.shape
    if h < 2 or w < 2:
        return 0.0
    ud = float(np.mean(sel == sel[::-1, :]))
    lr = float(np.mean(sel == sel[:, ::-1]))
    return 0.5 * (ud + lr)


def _doc_score(rgb: np.ndarray, hsv: np.ndarray, raw: np.ndarray,
               x: int, y: int, w: int, h: int) -> dict:
    """设计文档六项评分 S（满分 4.25）。只用于排序/加严，不做硬判据。

    S = 1.35*CoreRatio + 1.00*(1-σ_BGR/28) + 0.55*AreaFit
        + 0.35*SquareFit + 0.45*DensityFit + 0.55*Symmetry

    raw 是整幅原始黄色掩膜（不含闭运算）。统计只落在原始黄色像素上：
    闭运算补出来的过渡像素 RGB 其实还是背景，算进去会把 σ 和填充率一起带偏。
    """
    sel = raw[y:y + h, x:x + w] > 0
    cnt = int(sel.sum())
    total = float(max(1, w * h))
    zero = {"score": 0.0, "core": 0.0, "std": 0.0, "area": 0.0,
            "square": 0.0, "density": 0.0, "sym": 0.0, "count": 0}
    if cnt <= 0:
        return zero
    # CoreRatio：黄掩膜内 S≥235 的核心像素占整窗比例（排除非黄色高饱和红/蓝点与抗锯齿边缘）
    s_win = hsv[y:y + h, x:x + w, 1]
    core_sel = sel & (s_win >= ME_CORE_S_MIN)
    core = float(np.count_nonzero(core_sel)) / total
    # 颜色离散度：优先在 S≥235 的核心像素（菱形本体）上算；没有核心像素时
    # 退到全部黄色像素。否则白心/粘连的平台线会把 σ 顶穿，反而不如纯线块稳。
    use = core_sel if int(core_sel.sum()) >= 3 else sel
    px = rgb[y:y + h, x:x + w][use].astype(np.float32).reshape(-1, 3)
    sigma = float(px.std(axis=0).mean())
    std_fit = float(np.clip(1.0 - sigma / ME_STD_REF, 0.0, 1.0))
    density = cnt / total
    ref_area = ME_REF_DENSITY * total
    area_fit = max(0.0, 1.0 - abs(cnt - ref_area) / max(1.0, ref_area))
    square_fit = 1.0 - abs(w - h) / float(max(w, h))
    density_fit = max(0.0, 1.0 - abs(density - ME_REF_DENSITY) / ME_REF_DENSITY)
    sym = _mask_symmetry(sel)
    score = (ME_W_CORE * core + ME_W_STD * std_fit + ME_W_AREA * area_fit
             + ME_W_SQUARE * square_fit + ME_W_DENSITY * density_fit
             + ME_W_SYM * sym)
    return {"score": round(float(score), 3), "core": round(core, 3),
            "std": round(std_fit, 3), "area": round(area_fit, 3),
            "square": round(square_fit, 3), "density": round(density_fit, 3),
            "sym": round(sym, 3), "count": cnt}


def _doc_window_ok(mask: np.ndarray, x: int, y: int, w: int, h: int) -> bool:
    """文档尺寸集合：边长 4~7、面积 5~60、填充密度 ≥0.28。

    尺寸按「窗口内自身连通域的 bbox」判：平台线碎块在 5×5 窗口里只有 5×3，
    密度刚好 0.6、对称性满分，不加这条会把它当成黄点。
    """
    lo, hi = ME_DOC_SIDES
    if not (lo <= w <= hi and lo <= h <= hi):
        return False
    sub = mask[y:y + h, x:x + w] > 0
    cnt = int(sub.sum())
    if cnt < ME_DOC_AREA[0] or cnt > ME_DOC_AREA[1]:
        return False
    if cnt / float(max(1, w * h)) < ME_DOC_DENSITY_MIN:
        return False
    rows = np.flatnonzero(sub.any(axis=1))
    cols = np.flatnonzero(sub.any(axis=0))
    bw = int(cols[-1] - cols[0] + 1)
    bh = int(rows[-1] - rows[0] + 1)
    return lo <= bw <= hi and lo <= bh <= hi


def _doc_windows(x: int, y: int, w: int, h: int):
    """连通域内部可切出的候选块。

    尺寸本身合规（4×4~7×7）就直接把 bbox 当一块；与平台线粘成长条时，
    在 bbox 内部滑 5×5~6×6 的窗口，逐块交给六项评分。
    """
    lo, hi = ME_DOC_SIDES
    if lo <= w <= hi and lo <= h <= hi:
        yield x, y, w, h
        return
    s_lo, s_hi = ME_SLIDE_SIDES
    for size in range(s_lo, s_hi + 1):
        if size > w or size > h:
            continue
        for wy in range(y, y + h - size + 1):
            for wx in range(x, x + w - size + 1):
                yield wx, wy, size, size


def _doc_marker(det: dict, x: int, y: int, w: int, h: int) -> dict:
    """把六项评分结果包成 me marker（坐标取候选块中心）。"""
    cx = x + (w - 1) / 2.0
    cy = y + (h - 1) / 2.0
    return {
        "kind": "me",
        "cx": float(cx), "cy": float(cy),
        "screen_x": float(cx), "screen_y": float(cy),
        "w": int(w), "h": int(h), "area": int(det.get("count", 0)),
        "conf": round(min(0.99, float(det["score"]) / ME_DOC_SCORE_FULL), 3),
        "vertices": 0,
        "extent": round(float(det.get("count", 0)) / float(max(1, w * h)), 3),
        "relaxed": True, "stuck": True,
        "doc_score": float(det["score"]),
        "stale": False, "misses": 0,
    }


def _detect_me_stuck(rgb: np.ndarray, hsv: np.ndarray,
                     mask: np.ndarray) -> dict | None:
    """黄点与同色平台线粘连时的补搜：滑窗切块 + 六项评分取最优。

    只在常规判据一个 me 都没找到时调用（fail-open）；只处理超出文档尺寸
    （边长 >7 或高 >7）的连通域，避免动到正常尺寸的菱形。
    """
    if cv2 is None:
        return None
    lo, hi = _HSV_RANGES["me"][0]
    raw = cv2.inRange(hsv, np.array(lo, np.uint8), np.array(hi, np.uint8)) > 0
    best = None
    best_score = 0.0
    budget = ME_DOC_MAX_WINDOWS
    for (x, y, w, h, _area, _cx, _cy) in _components(mask):
        if w <= ME_DOC_SIDES[1] and h <= ME_DOC_SIDES[1]:
            continue
        for (wx, wy, ww, wh) in _doc_windows(x, y, w, h):
            budget -= 1
            if budget < 0:
                return best        # 预算保护：大块同色区域不至于拖慢每帧
            if not _doc_window_ok(mask, wx, wy, ww, wh):
                continue
            # 2026-12-18 #39：必须有白心（真黄菱形中心白、纯黄线/边框没有），
            # 否则大图小地图缩小时同色黄线滑窗会被误认成黄点（30000 实测）。
            if not _has_yellow_core(hsv, wx, wy, ww, wh):
                continue
            if not _has_white_core(hsv, wx, wy, ww, wh, small=True):
                continue
            det = _doc_score(rgb, hsv, raw, wx, wy, ww, wh)
            if det["score"] < ME_DOC_SCORE_MIN or det["score"] <= best_score:
                continue
            best_score = det["score"]
            best = _doc_marker(det, wx, wy, ww, wh)
    return best


def _rgb_blobs(crop: np.ndarray, kind: str) -> list:
    """红点（其他玩家）/ 蓝圈（传送门）：按 RGB 通道阈值直接判色。"""
    if cv2 is None or crop is None or crop.size == 0:
        return []
    r = crop[:, :, 0].astype(np.int16)
    g = crop[:, :, 1].astype(np.int16)
    b = crop[:, :, 2].astype(np.int16)
    if kind == "red":
        m = (r > EXTRA_RED[0]) & (g < EXTRA_RED[1]) & (b < EXTRA_RED[2])
        size_lo, size_hi = EXTRA_RED_SIZE
    else:
        m = (b > EXTRA_BLUE[0]) & (g > EXTRA_BLUE[1]) & (r < EXTRA_BLUE[2])
        size_lo, size_hi = EXTRA_BLUE_SIZE
    blobs = []
    for (x, y, w, h, area, cx, cy) in _components(m.astype(np.uint8) * 255):
        if max(w, h) < size_lo or max(w, h) > size_hi or area < size_lo:
            continue
        blobs.append({"cx": float(cx), "cy": float(cy),
                      "w": int(w), "h": int(h), "area": int(area)})
    return blobs


def detect(frame: np.ndarray, zone) -> dict:
    """在 frame（RGB）的 zone=(x,y,w,h) 内检测三类标记。

    返回 {"markers": [...], "errors": [...]}；marker 的 cx/cy 是 zone 内局部坐标，
    screen_x/screen_y 是屏幕绝对坐标。任何异常都只记录在 errors 里，不抛出。

    新增返回（不影响既有字段）：other_players=[红点]、portals=[蓝圈]。
    """
    out = {"markers": [], "errors": [], "other_players": [], "portals": []}
    if cv2 is None:
        out["errors"].append("未安装 opencv（cv2）")
        return out
    if frame is None or zone is None:
        return out
    fh, fw = frame.shape[:2]
    zx, zy, zw, zh = (int(v) for v in zone)
    zx, zy = max(0, zx), max(0, zy)
    zw, zh = min(zw, fw - zx), min(zh, fh - zy)
    if zw < 8 or zh < 8:
        out["errors"].append(f"小地图区域过小：{zw}×{zh}")
        return out
    crop = frame[zy:zy + zh, zx:zx + zw]
    hsv = cv2.cvtColor(crop, cv2.COLOR_RGB2HSV)
    zone_area = float(zw * zh)
    area_min = max(8, int(round(zone_area * 0.00045)))
    area_max = max(60, int(round(zone_area * 0.004)))

    me_mask = None
    me_found = False
    me_had_oversized = False
    for kind, ranges in _HSV_RANGES.items():
        mask = np.zeros(hsv.shape[:2], dtype=np.uint8)
        for lo, hi in ranges:
            mask |= cv2.inRange(hsv, np.array(lo, np.uint8), np.array(hi, np.uint8))
        # 闭运算补上菱形中心 2×2 的浅色（S≈0.47）；不做开运算，避免 5px 圆被腐蚀
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
        if kind == "me":
            me_mask = mask
        for (x, y, w, h, area, cx, cy) in _components(mask):
            if area > area_max:
                if kind == "me":
                    me_had_oversized = True
                continue
            if area < area_min:
                continue
            if w < 3 or h < 3:
                continue
            extent = area / float(max(1, w * h))
            aspect = w / float(max(1, h))
            vertices, circularity = _shape_of(mask, x, y, w, h)
            ok = False
            score = 0.0
            if kind == "me":
                # 菱形：硬判据见 _me_criteria_ok（大目标 4 顶点 / 小目标 3~6，
                # 加填充率、长宽比、亮黄外圈、白心）；分数用连续打分，供多候选排序
                if _me_criteria_ok(hsv, x, y, w, h, area,
                                   vertices, extent, aspect):
                    ok = True
                    score = _me_score(hsv, mask, x, y, w, h, extent)
                    me_found = True
            else:
                # 圆：填充率 ≥0.70、圆度较高、近似圆/椭圆
                if (extent >= 0.68 and 0.55 <= aspect <= 1.85
                        and (vertices >= 5 or circularity >= 0.55)):
                    ok = True
                    score = 0.70 + 0.30 * min(1.0, circularity)
            if not ok:
                continue
            out["markers"].append({
                "kind": kind,
                "cx": float(cx), "cy": float(cy),
                "screen_x": float(zx + cx), "screen_y": float(zy + cy),
                "w": int(w), "h": int(h), "area": int(area),
                "conf": round(float(min(0.99, score)), 3),
                "vertices": int(vertices),
                "extent": round(float(extent), 3),
            })
    # 高饱和核心剥离：黄点落在浅黄/砂岩底图上时，S≥80 掩膜会把黄点与砂岩粘成超大连通域；
    # 用 S≥165/V≥200 剥离低饱和底图后重跑一次常规判据，可干净分离出独立黄菱形。
    if (not me_found) or me_had_oversized:
        core_mask = _me_core_mask(hsv)
        existing_me = [(float(m["cx"]), float(m["cy"]))
                       for m in out["markers"] if m.get("kind") == "me"]
        for (x, y, w, h, area, cx, cy) in _components(core_mask):
            if area < area_min or area > area_max or w < 3 or h < 3:
                continue
            if any(abs(cx - ex) <= 3.0 and abs(cy - ey) <= 3.0
                   for ex, ey in existing_me):
                continue
            extent = area / float(max(1, w * h))
            aspect = w / float(max(1, h))
            vertices, _circ = _shape_of(core_mask, x, y, w, h)
            if _me_criteria_ok(hsv, x, y, w, h, area, vertices, extent, aspect):
                score = _me_score(hsv, core_mask, x, y, w, h, extent)
                me_found = True
                existing_me.append((float(cx), float(cy)))
                out["markers"].append({
                    "kind": "me",
                    "cx": float(cx), "cy": float(cy),
                    "screen_x": float(zx + cx), "screen_y": float(zy + cy),
                    "w": int(w), "h": int(h), "area": int(area),
                    "conf": round(float(min(0.99, score)), 3),
                    "vertices": int(vertices),
                    "extent": round(float(extent), 3),
                })
    # 文档 §4.1 粘连滑窗：黄点被同色平台线粘成长条时，常规判据必然不过
    # （面积/长宽比爆表）。仅在常规判据一个 me 都没找到时补搜，不覆盖已有结果。
    if ME_DOC_ENABLE and not me_found and me_mask is not None:
        stuck = _detect_me_stuck(crop, hsv, me_mask)
        if stuck is not None:
            stuck["screen_x"] = float(zx + stuck["cx"])
            stuck["screen_y"] = float(zy + stuck["cy"])
            out["markers"].append(stuck)
    if EXTRA_MARKERS_ENABLE:
        out["other_players"] = _rgb_blobs(crop, "red")
        out["portals"] = _rgb_blobs(crop, "blue")
        for key in ("other_players", "portals"):
            for blob in out[key]:
                blob["screen_x"] = float(zx + blob["cx"])
                blob["screen_y"] = float(zy + blob["cy"])
    out["markers"].sort(key=lambda m: m["conf"], reverse=True)
    return out


def _relaxed_me_best(hsv: np.ndarray, mask: np.ndarray, area_min: int,
                     area_max: int, off_x: int = 0, off_y: int = 0,
                     prefer=None) -> dict | None:
    """在给定掩码里放宽条件找黄菱形（局部/全局补搜共用）。

    prefer 给定时优先离它最近的候选（局部补搜）；为 None 时取分数/面积最大
    的候选（冷启动全局补搜）。
    """
    rmin = max(6, int(round(area_min * 0.5)))
    rmax = max(rmin + 1, int(round(area_max * 1.5)))
    best = None
    best_key = None
    for (x, y, w, h, area, cx, cy) in _components(mask):
        if area < rmin or area > rmax or w < 2 or h < 2:
            continue
        extent = area / float(max(1, w * h))
        aspect = w / float(max(1, h))
        vertices, _circ = _shape_of(mask, x, y, w, h)
        if not (3 <= vertices <= 6 and 0.35 <= extent <= 1.00
                and 0.50 <= aspect <= 2.00
                and _has_yellow_core(hsv, x, y, w, h)
                and _has_white_core(hsv, x, y, w, h, small=True)):
            continue
        gx, gy = off_x + cx, off_y + cy
        score = _me_score(hsv, mask, x, y, w, h, extent)
        if prefer is None:
            key = (-score, -area)
        else:
            dist = ((gx - prefer[0]) ** 2 + (gy - prefer[1]) ** 2) ** 0.5
            key = (dist, -score)
        if best_key is None or key < best_key:
            best_key = key
            best = {
                "kind": "me",
                "cx": float(gx), "cy": float(gy),
                "screen_x": float(gx), "screen_y": float(gy),
                "w": int(w), "h": int(h), "area": int(area),
                "conf": round(float(min(0.99, score)), 3),
                "vertices": int(vertices),
                "extent": round(float(extent), 3),
                "relaxed": True, "stale": False, "misses": 0,
            }
    return best


def _me_mask(hsv: np.ndarray) -> np.ndarray:
    lo, hi = _HSV_RANGES["me"][0]
    mask = cv2.inRange(hsv, np.array(lo, np.uint8), np.array(hi, np.uint8))
    return cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))


def _me_core_mask(hsv: np.ndarray) -> np.ndarray:
    """高饱和亮黄掩膜 + 3×3 闭运算：剥离浅黄/砂岩底图，保留玩家黄菱形本体。"""
    (h_lo, _, _), (h_hi, _, _) = _HSV_RANGES["me"][0]
    mask = cv2.inRange(
        hsv,
        np.array((h_lo, ME_YELLOW_CORE_S_MIN, ME_YELLOW_CORE_V_MIN), np.uint8),
        np.array((h_hi, 255, 255), np.uint8))
    return cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))


def _zone_crop(frame: np.ndarray, zone):
    """zone 内的 RGB 裁剪；区域过小时返回 None。"""
    if frame is None or zone is None:
        return None
    fh, fw = frame.shape[:2]
    zx, zy, zw, zh = (int(v) for v in zone)
    zx, zy = max(0, zx), max(0, zy)
    zw, zh = min(zw, fw - zx), min(zh, fh - zy)
    if zw < 8 or zh < 8:
        return None
    return frame[zy:zy + zh, zx:zx + zw]


def _make_me_template(crop: np.ndarray, cx: float, cy: float) -> dict | None:
    """高分确认后缓存黄点切片 + 掩膜（掩膜模板动态追踪用）。"""
    if cv2 is None or crop is None:
        return None
    h, w = crop.shape[:2]
    r = ME_TPL_SIZE // 2
    x0 = int(round(cx)) - r
    y0 = int(round(cy)) - r
    if x0 < 0 or y0 < 0 or x0 + ME_TPL_SIZE > w or y0 + ME_TPL_SIZE > h:
        return None
    patch = crop[y0:y0 + ME_TPL_SIZE, x0:x0 + ME_TPL_SIZE]
    patch_hsv = cv2.cvtColor(patch, cv2.COLOR_RGB2HSV)
    if not _has_yellow_core(patch_hsv, 0, 0, ME_TPL_SIZE, ME_TPL_SIZE):
        return None
    m = _me_mask(patch_hsv)
    if int(np.count_nonzero(m)) < 4:
        return None
    mask = cv2.dilate(m, np.ones((3, 3), np.uint8))
    _, mask = cv2.threshold(mask, 1, 255, cv2.THRESH_BINARY)
    return {"tpl": cv2.cvtColor(patch, cv2.COLOR_RGB2GRAY), "mask": mask}


def _match_me_template(frame: np.ndarray, zone, prev, tpl) -> dict | None:
    """掩膜模板匹配：上一帧坐标 ±20px 内做零均值 TM_CCOEFF_NORMED，并校验亮黄核心。

    颜色判据在形变/半遮挡帧会整条挂掉，零均值模板只看相对亮度轮廓（天然拒绝纯色平底），
    叠加匹配块内至少 3 个高饱和亮黄像素校验，避免无黄点帧锁死在灰底、砂岩或红/蓝图标上。
    """
    if cv2 is None or tpl is None or prev is None:
        return None
    crop = _zone_crop(frame, zone)
    if crop is None:
        return None
    gray = cv2.cvtColor(crop, cv2.COLOR_RGB2GRAY)
    r = ME_TPL_RADIUS
    px, py = int(round(prev[0])), int(round(prev[1]))
    x0, y0 = max(0, px - r), max(0, py - r)
    x1 = min(gray.shape[1], px + r + 1)
    y1 = min(gray.shape[0], py + r + 1)
    search = gray[y0:y1, x0:x1]
    th, tw = tpl["tpl"].shape[:2]
    if search.shape[0] < th or search.shape[1] < tw:
        return None
    res = cv2.matchTemplate(search, tpl["tpl"], cv2.TM_CCOEFF_NORMED,
                            mask=tpl["mask"])
    res = np.nan_to_num(res, nan=0.0, posinf=0.0, neginf=0.0)
    _, max_val, _, max_loc = cv2.minMaxLoc(res)
    score = float(max_val)
    if not np.isfinite(score) or score < ME_TPL_SCORE:
        return None
    mx = x0 + int(max_loc[0])
    my = y0 + int(max_loc[1])
    hit_patch = crop[my:my + th, mx:mx + tw]
    if hit_patch.shape[0] != th or hit_patch.shape[1] != tw:
        return None
    hit_yellow = _me_mask(cv2.cvtColor(hit_patch, cv2.COLOR_RGB2HSV))
    if int(np.count_nonzero(hit_yellow)) < 3:
        return None
    if not _has_yellow_core(cv2.cvtColor(hit_patch, cv2.COLOR_RGB2HSV), 0, 0, tw, th):
        return None
    cx = mx + (tw - 1) / 2.0
    cy = my + (th - 1) / 2.0
    return {
        "kind": "me",
        "cx": float(cx), "cy": float(cy),
        "screen_x": float(cx), "screen_y": float(cy),
        "w": int(tw), "h": int(th),
        "area": int(np.count_nonzero(tpl["mask"])),
        "conf": round(min(0.99, score), 3),
        "vertices": 0, "extent": round(1.0, 3),
        "relaxed": True, "template": True, "tpl_score": round(score, 3),
        "stale": False, "misses": 0,
    }


def _local_me_crop(frame: np.ndarray, zone, prev):
    """上帧位置 ±24px 的局部裁剪；返回 (crop, x0, y0)，不可用时 None。"""
    if prev is None:
        return None
    fh, fw = frame.shape[:2]
    zx, zy, zw, zh = (int(v) for v in zone)
    zx, zy = max(0, zx), max(0, zy)
    zw, zh = min(zw, fw - zx), min(zh, fh - zy)
    if zw < 8 or zh < 8:
        return None
    px, py = float(prev[0]), float(prev[1])
    x0 = max(0, int(px) - ME_LOCAL_WINDOW_PX)
    y0 = max(0, int(py) - ME_LOCAL_WINDOW_PX)
    x1 = min(zw, int(px) + ME_LOCAL_WINDOW_PX + 1)
    y1 = min(zh, int(py) + ME_LOCAL_WINDOW_PX + 1)
    if x1 - x0 < 4 or y1 - y0 < 4:
        return None
    return frame[zy + y0:zy + y1, zx + x0:zx + x1], x0, y0


def _detect_me_relaxed(frame: np.ndarray, zone, prev, area_min: int,
                       area_max: int) -> dict | None:
    """在上帧位置附近的局部窗口里放宽形状条件找黄菱形（正常检测失败时调用）。"""
    got = _local_me_crop(frame, zone, prev)
    if got is None:
        return None
    crop, x0, y0 = got
    hsv = cv2.cvtColor(crop, cv2.COLOR_RGB2HSV)
    prefer = (float(prev[0]), float(prev[1]))
    res = _relaxed_me_best(hsv, _me_mask(hsv), area_min, area_max,
                           off_x=x0, off_y=y0, prefer=prefer)
    if res is not None:
        return res
    return _relaxed_me_best(hsv, _me_core_mask(hsv), area_min, area_max,
                            off_x=x0, off_y=y0, prefer=prefer)


def _me_mask_color(hsv: np.ndarray) -> np.ndarray:
    """颜色兜底掩码：与 01 §4.1 的主阈值一致，避免两套颜色契约漂移。"""
    (h_lo, _, _), (h_hi, _, _) = _HSV_RANGES["me"][0]
    mask = cv2.inRange(
        hsv,
        np.array((h_lo, ME_COLOR_RELAX_S_MIN, ME_COLOR_RELAX_V_MIN), np.uint8),
        np.array((h_hi, 255, 255), np.uint8))
    return cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))


def _detect_me_color_relaxed(frame: np.ndarray, zone, prev, area_min: int,
                             area_max: int) -> dict | None:
    """上帧 ±24px 内用低饱和掩码再找一次；白心/extent/aspect/顶点判据全照旧。"""
    got = _local_me_crop(frame, zone, prev)
    if got is None:
        return None
    crop, x0, y0 = got
    hsv = cv2.cvtColor(crop, cv2.COLOR_RGB2HSV)
    mask = _me_mask_color(hsv)
    px, py = float(prev[0]), float(prev[1])
    best = None
    best_key = None
    for (x, y, w, h, area, cx, cy) in _components(mask):
        if area < area_min or area > area_max or w < 3 or h < 3:
            continue
        extent = area / float(max(1, w * h))
        aspect = w / float(max(1, h))
        vertices, _circ = _shape_of(mask, x, y, w, h)
        if not _me_criteria_ok(hsv, x, y, w, h, area,
                               vertices, extent, aspect):
            continue
        gx, gy = x0 + cx, y0 + cy
        score = _me_score(hsv, mask, x, y, w, h, extent)
        dist = ((gx - px) ** 2 + (gy - py) ** 2) ** 0.5
        key = (dist, -score)
        if best_key is None or key < best_key:
            best_key = key
            best = {
                "kind": "me",
                "cx": float(gx), "cy": float(gy),
                "screen_x": float(gx), "screen_y": float(gy),
                "w": int(w), "h": int(h), "area": int(area),
                "conf": round(float(score), 3),
                "vertices": int(vertices),
                "extent": round(float(extent), 3),
                "relaxed": True, "color_relaxed": True,
                "stale": False, "misses": 0,
            }
    return best


def _detect_me_global_relaxed(frame: np.ndarray, zone, area_min: int,
                              area_max: int, prefer=None) -> dict | None:
    """整块小地图范围内放宽条件找黄菱形（冷启动 / 上帧位置丢失时兜底）。

    prefer 给定时优先离它最近的候选（丢失后重捕获，避免跳去远处同色块）。
    """
    if cv2 is None:
        return None
    fh, fw = frame.shape[:2]
    zx, zy, zw, zh = (int(v) for v in zone)
    zx, zy = max(0, zx), max(0, zy)
    zw, zh = min(zw, fw - zx), min(zh, fh - zy)
    if zw < 8 or zh < 8:
        return None
    crop = frame[zy:zy + zh, zx:zx + zw]
    hsv = cv2.cvtColor(crop, cv2.COLOR_RGB2HSV)
    res = _relaxed_me_best(hsv, _me_mask(hsv), area_min, area_max, prefer=prefer)
    if res is not None:
        return res
    return _relaxed_me_best(hsv, _me_core_mask(hsv), area_min, area_max, prefer=prefer)


def diagnose(frame: np.ndarray, zone, area_min: int,
             area_max: int, limit: int = 3) -> dict:
    """黄菱形丢失时的取证快照：逐条判据说明候选为什么没过。

    使用 01 §4.1 的低饱和掩码找候选；每个候选给出面积、填充率、顶点、
    白心以及未通过的判据列表，供真机日志判断是面积/白心/顶点哪一条挂掉。
    """
    if cv2 is None or frame is None or zone is None:
        return {}
    fh, fw = frame.shape[:2]
    zx, zy, zw, zh = (int(v) for v in zone)
    zx, zy = max(0, zx), max(0, zy)
    zw, zh = min(zw, fw - zx), min(zh, fh - zy)
    if zw < 8 or zh < 8:
        return {}
    crop = frame[zy:zy + zh, zx:zx + zw]
    hsv = cv2.cvtColor(crop, cv2.COLOR_RGB2HSV)
    strict = _me_mask(hsv)
    relax = _me_mask_color(hsv)
    comps = _components(relax)
    cands = []
    min_area = max(4, int(round(area_min * 0.4)))
    for (x, y, w, h, area, cx, cy) in comps:
        if area < min_area:
            continue
        extent = area / float(max(1, w * h))
        aspect = w / float(max(1, h))
        vertices, _circ = _shape_of(relax, x, y, w, h)
        small = _is_small_me(w, h, area)
        yellow = _has_yellow_core(hsv, x, y, w, h)
        white = _has_white_core(hsv, x, y, w, h, small)
        v_lo, v_hi = ME_SMALL_VERTICES if small else (4, 4)
        e_lo, e_hi = ME_SMALL_EXTENT if small else (0.45, 0.80)
        fails = []
        if area < area_min:
            fails.append(f"面积{area}<{area_min}")
        if area > area_max:
            fails.append(f"面积{area}>{area_max}")
        if not (v_lo <= vertices <= v_hi):
            fails.append(f"顶点{vertices}∉{v_lo}~{v_hi}")
        if not (e_lo <= extent <= e_hi):
            fails.append(f"填充率{extent:.2f}∉{e_lo:g}~{e_hi:g}")
        if not (0.65 <= aspect <= 1.55):
            fails.append(f"长宽比{aspect:.2f}")
        if not yellow:
            fails.append("无亮黄核心")
        if not white:
            fails.append("无白心")
        cands.append({
            "x": int(x), "y": int(y), "w": int(w), "h": int(h),
            "area": int(area), "extent": round(float(extent), 3),
            "aspect": round(float(aspect), 3), "vertices": int(vertices),
            "yellow_core": bool(yellow),
            "white_core": bool(white), "small": bool(small),
            "fails": fails,
        })
    cands.sort(key=lambda c: -c["area"])
    return {
        "zone": [int(zw), int(zh)],
        "area_min": int(area_min), "area_max": int(area_max),
        "strict_components": len(_components(strict)),
        "color_components": len(comps),
        "candidates": cands[:max(1, int(limit))],
        "best": cands[0] if cands else None,
    }


class MinimapTracker:
    """黄菱形的帧间跟踪：局部优先、白心确认、原始坐标输出、3 帧丢帧容忍。

    只影响 me（黄菱形）；红圆/橙圆仍由 detect() 逐帧独立给出。
    """

    def __init__(self) -> None:
        self._zone = None
        self._prev = None
        self._vel = (0.0, 0.0)   # 帧间速度（像素/帧），用于黄点位置预测门控
        self._last_me: dict | None = None
        self._misses = 0
        self._tpl: dict | None = None
        self._static_decoy_hits: dict[tuple[int, int], int] = {}

    def reset(self) -> None:
        self._zone = None
        self._prev = None
        self._vel = (0.0, 0.0)
        self._last_me = None
        self._misses = 0
        self._tpl = None
        self._static_decoy_hits = {}

    def detect(self, frame: np.ndarray, zone, center_hint=None,
               bg_yellow_mask=None) -> dict:
        """center_hint=(cx,cy)：卷轴小地图里「自己」在非触边时画在视窗中心附近。

        宿主管线在「地图比窗口大、小地图会滚动且未触边」时传入面板中心；
        静止标记/其他玩家分布在四周，靠它与静态诱饵抑制区分开。
        """
        z = tuple(int(v) for v in zone) if zone is not None else None
        if z != self._zone:
            self._zone = z
            self._prev = None
            self._last_me = None
            self._misses = 0
            self._tpl = None
            self._static_decoy_hits = {}
        self._center_hint = (tuple(float(v) for v in center_hint)
                             if center_hint else None)

        base = detect(frame, zone)
        errors = list(base.get("errors", []))
        if z is None or cv2 is None:
            self.reset()
            return {"markers": [], "errors": errors}
        if frame is None or getattr(frame, "size", 0) == 0:
            self.reset()
            return {"markers": [], "errors": errors + ["没有画面"]}

        markers = [dict(m) for m in base.get("markers", [])]
        me_candidates = [m for m in markers if m.get("kind") == "me"]
        # 面积门限按小地图实际可见区域算一次，各条补搜路径共用
        fh, fw = frame.shape[:2]
        zx, zy, zw, zh = z
        zw, zh = min(zw, fw - max(0, zx)), min(zh, fh - max(0, zy))
        def _on_bg(m: dict | None) -> bool:
            if m is None or bg_yellow_mask is None:
                return False
            try:
                mh, mw = bg_yellow_mask.shape[:2]
                lx = int(round(float(m.get("cx", 0.0))))
                ly = int(round(float(m.get("cy", 0.0))))
                return 0 <= lx < mw and 0 <= ly < mh and bool(bg_yellow_mask[ly, lx])
            except Exception:
                return False

        # P2-H4: 若提供底图静态黄色掩膜（来自 MinimapReference / canvas 对齐窗口），
        # 先滤除落在静态黄色地形/装饰上的假黄点候选（若全被滤掉则保留原列表作兜底）。
        _has_non_bg_cand = False
        if bg_yellow_mask is not None and me_candidates:
            filtered = [m for m in me_candidates if not _on_bg(m)]
            if filtered:
                me_candidates = filtered
                _has_non_bg_cand = True
        area_min = max(8, int(round(zw * zh * 0.00045)))
        area_max = max(60, int(round(zw * zh * 0.004)))
        me = None
        # P2-H4: 若上一帧已稳定跟踪到面板边缘 25% 区域（卷轴触边时真黄点自然离开面板中心），
        # 禁用中心先验与中心纠偏，防止把边缘真黄点强行拉回中央的静止黄灯泡/黄砖。
        _prev_near_edge = False
        if self._prev is not None and zw > 0 and zh > 0:
            _px0 = float(self._prev[0])
            _py0 = float(self._prev[1])
            _prev_near_edge = (
                _px0 <= zw * 0.25 or _px0 >= zw * 0.75
                or _py0 <= zh * 0.25 or _py0 >= zh * 0.75
            )
        _eff_center_hint = None if _prev_near_edge else self._center_hint
        # 位置预测（#50）：用上一帧速度外推，再按收紧后的窗口门控。
        # P2-H4: 已建立连续跟踪时优先匹配 local（局部连续性），避免卷轴触边、真黄点
        # 刚离开中心区时被中心静止黄灯泡抢锁；仅在冷启动或局部丢锁时才使用 center_hint。
        pred = None
        if self._prev is not None:
            pred = (float(self._prev[0]) + float(self._vel[0]),
                    float(self._prev[1]) + float(self._vel[1]))
        local = []
        if pred is not None:
            local = [m for m in me_candidates
                     if abs(float(m.get("cx", 0)) - pred[0]) <= ME_LOCAL_WINDOW_PX
                     and abs(float(m.get("cy", 0)) - pred[1]) <= ME_LOCAL_WINDOW_PX]
        if local:
            me = min(local, key=lambda m: (
                ((float(m["cx"]) - pred[0]) ** 2
                 + (float(m["cy"]) - pred[1]) ** 2) ** 0.5,
                -float(m.get("conf", 0.0))))
        elif _eff_center_hint is not None and me_candidates:
            # 过滤长期静止在原地的已知诱饵（出现 ≥90 帧且非本帧唯一候选）
            _non_decoy = [
                m for m in me_candidates
                if self._static_decoy_hits.get(
                    (int(round(float(m.get("cx", 0)))),
                     int(round(float(m.get("cy", 0))))), 0) < 90
            ] or me_candidates
            _near = min(_non_decoy, key=lambda m: (
                (float(m.get("cx", 0)) - _eff_center_hint[0]) ** 2
                + (float(m.get("cy", 0)) - _eff_center_hint[1]) ** 2))
            _d = ((float(_near.get("cx", 0)) - _eff_center_hint[0]) ** 2
                  + (float(_near.get("cy", 0)) - _eff_center_hint[1]) ** 2) ** 0.5
            # 冷启动（还没有跟踪历史）直接取离中心最近的候选，不受容差限制；
            # 已有历史时只接受中心附近的（±ME_CENTER_TOL），否则交给模板/放宽补搜。
            if _d <= (ME_CENTER_TOL if self._prev is not None else 1e9):
                me = _near

        if me is None and pred is not None:
            # 掩膜模板动态追踪：预测位置附近匹配，≥ME_TPL_SCORE 才锁定。
            # 形变/半遮挡帧由它接住，颜色判据继续作为下一层兜底。
            me = None
            if ME_TPL_ENABLE:
                cand_tpl = _match_me_template(frame, z, pred, self._tpl)
                if cand_tpl is not None and not (_has_non_bg_cand and _on_bg(cand_tpl)):
                    me = cand_tpl
            # 局部优先：正常阈值找不到时，先在上帧附近放宽条件找；
            # 仍找不到才接受全图正常结果，避免被远处同色块带偏。
            if me is None:
                cand_rx = _detect_me_relaxed(frame, z, pred, area_min, area_max)
                if cand_rx is not None and not (_has_non_bg_cand and _on_bg(cand_rx)):
                    me = cand_rx
            if me is None:
                # 颜色兜底与主路径共用 01 §4.1 阈值；形状/白心判据不放宽。
                cand_crx = _detect_me_color_relaxed(frame, z, pred,
                                                    area_min, area_max)
                if cand_crx is not None and not (_has_non_bg_cand and _on_bg(cand_crx)):
                    me = cand_crx
            if me is None and self._misses >= ME_MAX_MISSES:
                # 已确认丢失（上帧位置不可靠）：整块小地图放宽条件重捕获。
                cand_grx = _detect_me_global_relaxed(frame, z, area_min, area_max,
                                                     prefer=pred)
                if cand_grx is not None and not (_has_non_bg_cand and _on_bg(cand_grx)):
                    me = cand_grx
            if me is None and me_candidates:
                _non_decoy = [
                    m for m in me_candidates
                    if self._static_decoy_hits.get(
                        (int(round(float(m.get("cx", 0)))),
                         int(round(float(m.get("cy", 0))))), 0) < 90
                ] or me_candidates
                me = max(_non_decoy, key=lambda m: float(m.get("conf", 0.0)))
        elif me is None and me_candidates:
            _non_decoy = [
                m for m in me_candidates
                if self._static_decoy_hits.get(
                    (int(round(float(m.get("cx", 0)))),
                     int(round(float(m.get("cy", 0))))), 0) < 90
            ] or me_candidates
            if _eff_center_hint is not None:
                me = min(_non_decoy, key=lambda m: (
                    (float(m.get("cx", 0)) - _eff_center_hint[0]) ** 2
                    + (float(m.get("cy", 0)) - _eff_center_hint[1]) ** 2))
            else:
                me = max(_non_decoy, key=lambda m: float(m.get("conf", 0.0)))

        if me is None and self._prev is None:
            # 冷启动补搜：还没有任何历史位置时，正常判据失败（菱形刚移动/被
            # 抗锯齿改写）就整块小地图放宽找一次；命中后写入 _prev/_last_me，
            # 后续帧自动回到局部优先跟踪。卷轴图优先取离视窗中心最近的候选。
            me = _detect_me_global_relaxed(frame, z, area_min, area_max,
                                           prefer=_eff_center_hint)

        # 中心纠偏（#51）：仅在非触边且当前结果未处于连续局部跟踪时生效（P2-H4）。
        if _eff_center_hint is not None and me is not None and not local:
            _cx = float(me.get("cx", 0.0)) - _eff_center_hint[0]
            _cy = float(me.get("cy", 0.0)) - _eff_center_hint[1]
            if (_cx * _cx + _cy * _cy) ** 0.5 > ME_CENTER_TOL:
                _cand = _detect_me_global_relaxed(frame, z, area_min, area_max,
                                                  prefer=_eff_center_hint)
                if _cand is not None:
                    _dx = float(_cand.get("cx", 0.0)) - _eff_center_hint[0]
                    _dy = float(_cand.get("cy", 0.0)) - _eff_center_hint[1]
                    if (_dx * _dx + _dy * _dy) ** 0.5 <= ME_CENTER_TOL:
                        me = _cand

        # P2-H4: 更新静止诱饵计数器：
        # 1) 立即清除当前选中 me 周围 ±4px 的旧诱饵记录，防止角色从边缘回到中心时反噬真角色；
        # 2) 无论本帧候选数量多少，每帧对未再次出现的旧诱饵做衰减清理。
        _seen_decoys = set()
        if me is not None:
            _sel_x, _sel_y = float(me.get("cx", 0.0)), float(me.get("cy", 0.0))
            # 仅当局部连续跟踪命中且相对上帧位移 <=12px（真实平滑走回）时才直接清零诱饵；
            # 若是 1 帧丢锁跳变误选到静止黄灯泡，只做加速衰减(-30)防止单帧洗白。
            _smooth_local = (
                bool(local)
                and self._prev is not None
                and ((_sel_x - float(self._prev[0])) ** 2
                     + (_sel_y - float(self._prev[1])) ** 2) ** 0.5 <= 12.0
            )
            for _k in list(self._static_decoy_hits.keys()):
                if abs(_k[0] - _sel_x) <= 4.0 and abs(_k[1] - _sel_y) <= 4.0:
                    if _smooth_local:
                        self._static_decoy_hits.pop(_k, None)
                    else:
                        _nv_hit = self._static_decoy_hits[_k] - 30
                        if _nv_hit <= 0:
                            self._static_decoy_hits.pop(_k, None)
                        else:
                            self._static_decoy_hits[_k] = _nv_hit
                        _seen_decoys.add(_k)  # 已做 -30 衰减，本帧不再重复 -2
            if len(me_candidates) > 1:
                for _m in me_candidates:
                    _mx, _my = float(_m.get("cx", 0.0)), float(_m.get("cy", 0.0))
                    if abs(_mx - _sel_x) <= 4.0 and abs(_my - _sel_y) <= 4.0:
                        continue
                    _k = (int(round(_mx)), int(round(_my)))
                    _seen_decoys.add(_k)
                    self._static_decoy_hits[_k] = min(
                        600, self._static_decoy_hits.get(_k, 0) + 1)
        for _k in list(self._static_decoy_hits.keys()):
            if _k not in _seen_decoys:
                _nv = self._static_decoy_hits[_k] - 2
                if _nv <= 0:
                    self._static_decoy_hits.pop(_k, None)
                else:
                    self._static_decoy_hits[_k] = _nv

        # 粘连保护（#51）：两个黄点被 3×3 闭运算粘成一团时，质心会被拉向另一个点，
        # 表现为黄点「慢慢飘到别人身上」。和模板尺寸差太多时宁可沿用上帧位置。
        if me is not None and self._tpl is not None:
            _mw = int(me.get("w", 0) or 0)
            _mh = int(me.get("h", 0) or 0)
            if _mw > ME_TPL_SIZE + 4 or _mh > ME_TPL_SIZE + 4:
                me = None
                markers = [m for m in markers if m.get("kind") != "me"]

        if me is not None:
            # 01 §8.3：世界换算必须消费当前帧原始亚像素坐标，不做 EMA/中位数平滑。
            markers = [m for m in markers if m.get("kind") != "me"]
            me["screen_x"] = float(z[0]) + float(me["cx"])
            me["screen_y"] = float(z[1]) + float(me["cy"])
            me["stale"] = False
            me["misses"] = 0
            _pv = self._prev
            self._prev = (me["cx"], me["cy"])
            if _pv is not None:
                _cap = ME_ME_VEL_MAX
                _vx = float(me["cx"]) - float(_pv[0])
                _vy = float(me["cy"]) - float(_pv[1])
                self._vel = (max(-_cap, min(_cap, _vx)),
                             max(-_cap, min(_cap, _vy)))
            else:
                self._vel = (0.0, 0.0)
            self._last_me = dict(me)
            self._misses = 0
            markers.append(me)
            # 模板动态追踪：首次高分确认后缓存切片+掩膜；后续高分命中刷新模板
            if (ME_TPL_ENABLE and float(me.get("conf", 0.0)) >= ME_TPL_MIN_CONF
                    and (self._tpl is None
                         or float(me.get("tpl_score", 1.0)) >= ME_TPL_REFRESH)):
                crop = _zone_crop(frame, z)
                tpl = _make_me_template(crop, me["cx"], me["cy"]) if crop is not None else None
                if tpl is not None:
                    self._tpl = tpl
        else:
            self._misses += 1
            # 丢失期间速度衰减，避免预测把搜索中心越推越远
            self._vel = (self._vel[0] * 0.5, self._vel[1] * 0.5)
            if self._last_me is not None and self._misses < ME_MAX_MISSES:
                stale = dict(self._last_me)
                stale["conf"] = round(min(float(stale.get("conf", 0.75)), 0.35), 3)
                stale["stale"] = True
                stale["misses"] = int(self._misses)
                stale["relaxed"] = False
                markers.append(stale)
            elif self._misses >= ME_MAX_MISSES:
                # 连续 3 帧未命中：正式判失效（不再发布 me），但保留上一帧位置
                # 作为局部搜索中心，方便菱形缩小/遮挡后重新捕获。
                self._last_me = None
        markers.sort(key=lambda m: float(m.get("conf", 0.0)), reverse=True)
        result = {"markers": markers, "errors": errors}
        if me is None:
            # 丢失取证：带上候选连通域与逐条判据的通过情况，供真机日志定位
            try:
                result["diag"] = diagnose(frame, z, area_min, area_max)
            except Exception:
                result["diag"] = {}
        return result
