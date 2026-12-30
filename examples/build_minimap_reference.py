# -*- coding: utf-8 -*-
"""离线构建「小地图参考图」：把采集序列拼成整幅小地图美术。

为什么需要它
------------
小地图是**手绘美术**，与地图 JSON 的 foothold 几何不同源，任何用拓扑/轮廓
反推绝对位置的方案都对不上（实测吻合率 < 40%）。但「图与图」是同源的：
把小地图窗口按滚动量拼起来就是整幅美术，运行时拿当前窗口在这张图里做一次
模板匹配，就能得到**绝对**位置（不依赖起飞点、不累积漂移）。

拼接口径（已用 20261218 的 8 段真机采集验证）
--------------------------------------------
1. 二维定位：段内以上一帧采纳的位置 (x, y) 为预测，只在 ±SEARCH 内做
   「带地形掩膜的模板匹配」并**吸附到匹配位置**——每帧都是绝对定位，段内
   不累积漂移；局部失败（跟丢/剧情传送）才放开约束做一次全局定位。
   纵向不卷轴的地图（窗口高 ≈ canvas 面板高，如射手村 94 vs 94.5）参考图
   高度=窗口高，y 恒 0；纵向卷轴的地图（如蘑菇山窗口 61 vs canvas 76）参考
   画布按 canvas 面板高开，窗口可上下滚。
2. 段首：相对位置从 0 起算的说法不成立，所以段首直接放开约束全局定位，
   连续两帧给出的位置一致（±3px）才采纳。
3. 只贴地形掩膜内的像素：黄点/角色/怪物等动态标记不会残影进参考图。
4. origin_panel：参考图边界相对 canvas 面板原点的偏移（手绘美术延伸），
   运行时 canvas 坐标 = 参考图坐标 - origin_panel；不写它世界坐标会整体偏。

用法
----
    py -3 outputs/examples/build_minimap_reference.py [map_id] [日期前缀] [框尺寸]

日期前缀可选（如 20261218），只拼该次采集的段；框尺寸可选（如 210x94），
不填时按地图 minimap 的 canvas 面板高度自动匹配「同一框尺寸」分组——
不同分辨率/窗口大小的段坐标系不通用，且目录里混有误检框（如选择角色界面）。

输出
----
    outputs/assets/minimap_ref_<map_id>.png    整幅参考图（彩色，面板像素）
    outputs/assets/minimap_ref_<map_id>.json   尺寸/覆盖率/各段来源
"""

from __future__ import annotations

import glob
import json
import os
import sys

import cv2
import numpy as np

_HERE = os.path.dirname(os.path.abspath(__file__))
_APP = os.path.normpath(os.path.join(_HERE, "..", "app"))
for _p in (_APP, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import fullmap_scroll as fs          # noqa: E402

SEQ_DIR = os.path.normpath(os.path.join(_HERE, "..", "fullmap_scroll_seq"))
OUT_DIR = os.path.normpath(os.path.join(_HERE, "..", "assets"))
SEARCH = 10          # 逐帧修正的搜索半径（面板px）
SEG_MIN_SCORE = 0.90  # 段首全局定位、跟丢后全局重定位的最低得分
FRAME_MIN_SCORE = 0.80  # 段内局部定位（±SEARCH 内）的接受阈值
# 为什么局部阈值敢放到 0.80：搜索范围被锁在上一帧位置 ±10px，本身就不可能跳到
# 别处；小地图里的水/树叶是动画贴图，同一块地形帧间相似度只有 0.87 左右，卡
# 0.90 会让整段「明明没走远却一帧都定不上」，参考图停止生长后再也接不回来。
MIN_TERRAIN = 800     # 单帧有效地形像素下限（太少不参与定位）
STEP = 2              # 每 2 帧采 1 帧（10fps 采集 → 5fps 拼接，足够）


def _rows(seq_file):
    """读 seq.csv → [(idx, box_x, box_y, box_w, box_h, dot_cx, dot_cy)]。"""
    out = []
    with open(seq_file, encoding="utf-8") as fp:
        for line in fp:
            q = line.strip().split(",")
            if len(q) < 8:
                continue
            try:
                out.append((int(q[0]), int(q[2]), int(q[3]), int(q[4]),
                            int(q[5]), float(q[6]), float(q[7])))
            except ValueError:
                continue
    return out


def _read_bgr(path):
    """读 PNG：项目路径含中文，cv2.imread 会静默失败，必须 fromfile + imdecode。"""
    if not os.path.exists(path):
        return None
    return cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_COLOR)


def _load_map_minimap(map_id: str):
    """读地图 JSON 的 miniMap/minimap 段（与主程序 _load_map_meta 同一组候选路径，兼容 9 位文件名）。"""
    dirs = [
        os.path.normpath(os.path.join(_HERE, "..", "maps")),
        os.path.normpath(os.path.join(_HERE, "..", "app", "maps")),
        os.path.normpath(os.path.join(_HERE, "..", "..", "maps")),
        r"E:\w11\XUEXI\mxdjson\data\maps",
    ]
    s = str(map_id or "").strip()
    names = [f"{s}.json"] if s else []
    if s.isdigit():
        for cand in (f"{int(s):09d}.json", f"{int(s)}.json"):
            if cand not in names:
                names.append(cand)
    for d in dirs:
        for fn in names:
            p = os.path.join(d, fn)
            if not os.path.isfile(p):
                continue
            try:
                with open(p, encoding="utf-8") as fp:
                    j = json.load(fp)
            except Exception:
                continue
            if not isinstance(j, dict):
                continue
            mm = j.get("miniMap") if isinstance(j.get("miniMap"), dict) else j.get("minimap")
            if isinstance(mm, dict):
                return mm
    return None


def _canvas_panel_wh(mm):
    """整幅 canvas 换算成面板像素 (w, h)：cw/k、ch/k（k 与主程序
    _panel_to_canvas_scale 同式）。失败返回 (0.0, 0.0)。"""
    try:
        cw = float(mm.get("canvas_width") or 0)
        ch = float(mm.get("canvas_height") or 0)
        width = float(mm.get("width") or 0)
        height = float(mm.get("height") or 0)
        mag = float(mm.get("mag", mm.get("magnification", 4.0)) or 4.0)
        if cw <= 0 or ch <= 0:
            if width <= 0 or height <= 0:
                return 0.0, 0.0
            cw = width / (2.0 ** mag)
            ch = height / (2.0 ** mag)
        wpc = 0.5 * (width / cw + height / ch)
        if wpc <= 1e-6:
            return 0.0, 0.0
        k = (2.0 ** mag) / wpc
        return float(cw) / k, float(ch) / k
    except (TypeError, ValueError, ZeroDivisionError):
        return 0.0, 0.0


def _locate(ref, cnt, gray, mask, pred=None, search=None):
    """在参考图里定位窗口（支持纵向卷轴的 2D 匹配），返回 (score, x, y)。

    pred=(x, y) 给定时只在预测位置 ±search 内搜索；None 为全图搜索。
    纵向不卷轴的地图参考图高度=窗口高，y 搜索退化为单行（y 恒 0）。
    """
    h, w = gray.shape[:2]
    H, W = ref.shape[:2]
    if h > H or w > W:
        return None
    if pred is None:
        sx0, sy0, sx1, sy1 = 0, 0, W, H
    else:
        px = int(round(float(pred[0])))
        py = int(round(float(pred[1])))
        sx0 = max(0, px - int(search))
        sx1 = min(W, px + w + int(search))
        sy0 = max(0, py - int(search))
        sy1 = min(H, py + h + int(search))
        if sx1 - sx0 < w:
            sx0, sx1 = 0, W
        if sy1 - sy0 < h:
            sy0, sy1 = 0, H
    if not (cnt[sy0:sy1, sx0:sx1] > 0).any():
        return None
    m = (mask > 0).astype(np.float32)
    if m.sum() < MIN_TERRAIN:
        return None
    res = cv2.matchTemplate(ref[sy0:sy1, sx0:sx1].astype(np.float32),
                            gray.astype(np.float32),
                            cv2.TM_CCORR_NORMED, mask=m)
    res = np.nan_to_num(res, nan=-1.0, posinf=-1.0, neginf=-1.0)
    _, mx, _, loc = cv2.minMaxLoc(res)
    return float(mx), sx0 + int(loc[0]), sy0 + int(loc[1])


def _paste(sum_gray, sum_rgb, cnt, gray, rgb, mask, x, y=0):
    """按像素累加（均值合成）：同一像素被多次观测时取平均，动画贴图（水/树叶）
    与偶然的遮挡因此被抹平，参考图比「后写的覆盖前写的」干净得多。"""
    h, w = gray.shape[:2]
    H, W = sum_gray.shape[:2]
    x = int(x)
    y = int(y)
    if x < 0 or y < 0 or x + w > W or y + h > H:
        return
    m = mask > 0
    sum_gray[y:y + h, x:x + w][m] += gray[m].astype(np.float32)
    sum_rgb[y:y + h, x:x + w][m] += rgb[m].astype(np.float32)
    cnt[y:y + h, x:x + w][m] += 1.0


def build(map_id: str, prefix: str = "", seq_dirs=None, width=1200, origin=300,
          box=None):
    dirs = seq_dirs
    if dirs is None:
        dirs = []
        for d in sorted(glob.glob(os.path.join(SEQ_DIR, "2026*"))):
            if prefix and not os.path.basename(d).startswith(prefix):
                continue
            seq = os.path.join(d, "seq.csv")
            if os.path.isfile(seq):
                rows = _rows(seq)
                if rows:
                    dirs.append((os.path.basename(d), d, rows))
    if not dirs:
        raise SystemExit("没有可用的采集序列（outputs/fullmap_scroll_seq/*/seq.csv）")
    # 只拼同一个自动框尺寸的段：不同分辨率/窗口大小的段坐标系不通用。
    # 采集目录里混着很多历史图/误检（比如「选择角色」界面）的框，不能只看
    # 「最新」或「帧数最多」：按地图 minimap 的 canvas 面板高度匹配——
    # 纵向不卷轴的小地图窗口高 ≈ canvas 面板高（实测射手村 94 vs 94.48）。
    groups = {}
    for n, d, r in dirs:
        groups.setdefault((r[0][3], r[0][4]), []).append((n, d, r))
    mm = _load_map_minimap(map_id)
    cpw, cph = _canvas_panel_wh(mm) if mm is not None else (0.0, 0.0)
    if box:
        size = tuple(int(v) for v in box)
        if size not in groups:
            raise SystemExit(
                f"采集序列里没有 {size[0]}×{size[1]} 的框尺寸组，现有："
                + "，".join(f"{k[0]}×{k[1]}" for k in sorted(groups)))
    elif cph > 0.0:
        cands = [k for k in groups if abs(k[1] - cph) <= 1.0]
        if not cands:
            raise SystemExit(
                f"没有与地图 {map_id} 匹配的采集序列：canvas 面板高 {cph:.2f}px"
                f"（宽 {cpw:.2f}px），现有框尺寸组："
                + "，".join(f"{k[0]}×{k[1]}"
                           for k in sorted(groups, key=lambda r: r[1]))
                + "；请在游戏内跑一段（识别到小地图+黄点才会采集）后再构建，"
                  "或显式传 box 参数")
        size = max(cands, key=lambda k: sum(len(x[2]) for x in groups[k]))
    else:
        size = max(groups, key=lambda k: sum(len(x[2]) for x in groups[k]))
        print("[参考图] 警告：找不到地图 minimap 元数据，按帧数最多选组")
    keep = groups[size]
    print("[参考图] 框尺寸分组：" + "，".join(
        f"{k[0]}×{k[1]}={sum(len(x[2]) for x in v)}帧"
        for k, v in sorted(groups.items(),
                           key=lambda kv: (kv[0][1], kv[0][0])))
        + f" → 采用 {size[0]}×{size[1]}"
        + (f"（canvas 面板 {cpw:.1f}×{cph:.1f}）" if cph > 0 else ""))
    w0, h0 = size
    # 画布留足余量：origin 在中间偏右，左右都留出空间，否则窗口如果落在种子帧
    # 左边/右边就会被 _paste 静默丢掉（实测右边界那两段就是这么丢的）。
    # 高度：纵向不卷轴（cph≈h0）时就是窗口高；纵向卷轴（窗口比 canvas 面板矮）
    # 时按 canvas 面板高开画布，允许窗口上下滚动。
    W = max(int(width), int(w0) * 4, int(origin) + int(w0) * 2)
    H = max(int(h0), int(round(float(cph))) if cph > 0 else int(h0))
    if H > h0:
        print(f"[参考图] 纵向卷轴：窗口高 {h0}px < canvas 面板高 {cph:.1f}px，"
              f"参考画布高 {H}px")
    sum_gray = np.zeros((H, W), np.float32)
    sum_rgb = np.zeros((H, W, 3), np.float32)
    cnt = np.zeros((H, W), np.float32)
    ref = sum_gray          # 匹配用的均值图（每帧重算，见下）
    segments = []
    bg = None

    def refresh():
        """按累计均值刷新匹配图（只在地形覆盖处有值）。"""
        nonlocal ref
        ref = np.zeros_like(sum_gray)
        ok = cnt > 0
        ref[ok] = sum_gray[ok] / cnt[ok]

    for si, (name, d, rows) in enumerate(keep):
        last = None         # 上一帧采纳的窗口位置 (x, y)（下一帧的预测）
        cands = []          # 段首两次一致才落地，防单帧误匹配
        placed = missed = 0
        for i, (idx, _bx, _by, _bw, _bh, _dcx, _dcy) in enumerate(rows):
            im = _read_bgr(os.path.join(d, f"seq_{idx:06d}.png"))
            if im is None:
                continue
            rgb = cv2.cvtColor(im, cv2.COLOR_BGR2RGB)
            gray, terr = fs.prepare_terrain(rgb, color_order="RGB")
            if i % STEP or int((terr > 0).sum()) < MIN_TERRAIN:
                continue
            if bg is None:
                bg = np.median(rgb[terr == 0].reshape(-1, 3), axis=0) \
                    if (terr == 0).any() else np.array([24, 24, 24])
            if not (cnt > 0).any():
                # 空参考图：第一帧落在 origin，作为参考坐标系原点
                _paste(sum_gray, sum_rgb, cnt, gray, rgb, terr, int(origin), 0)
                refresh()
                last = (float(origin), 0.0)
                continue
            if i % 6 == 0:
                refresh()       # 均值图每 6 个采样刷新一次，省掉每帧除法
            if last is None:
                # 段首：放开约束全局定位，连续两帧一致才采纳
                got = _locate(ref, cnt, gray, terr)
                if not got or got[0] < SEG_MIN_SCORE:
                    continue
                cands.append((got[1], got[2]))
                if (len(cands) < 2
                        or abs(cands[-1][0] - cands[-2][0]) > 3.0
                        or abs(cands[-1][1] - cands[-2][1]) > 3.0):
                    continue
                x, y = got[1], got[2]
            else:
                # 段内：以上一帧为预测做 ±SEARCH 局部定位（吸附到像素级，
                # 不累积漂移）；局部失败（跟丢/传送）再放开约束找一次。
                got = _locate(ref, cnt, gray, terr, pred=last, search=SEARCH)
                if got and got[0] >= FRAME_MIN_SCORE:
                    x, y = got[1], got[2]
                else:
                    got = _locate(ref, cnt, gray, terr)
                    if got and got[0] >= SEG_MIN_SCORE:
                        x, y = got[1], got[2]
                    else:
                        # 彻底定不上（动画贴图/地形还没覆盖到）：按上一帧位置贴，
                        # 至少把当前帧美术刷进参考图，下一帧还能接着匹配。
                        missed += 1
                        x, y = int(round(last[0])), int(round(last[1]))
            placed += 1
            last = (float(x), float(y))
            _paste(sum_gray, sum_rgb, cnt, gray, rgb, terr, x, y)
        segments.append({"dir": name, "frames": len(rows),
                         "placed": placed, "missed": missed,
                         "last": last})
        print(f"[参考图] {name} 帧={len(rows)} 定位={placed} 回退={missed} "
              f"末位={segments[-1]['last']}")

    refresh()
    filled = cnt > 0
    cols = np.where(filled.any(axis=0))[0]
    rows_f = np.where(filled.any(axis=1))[0]
    if not cols.size:
        raise SystemExit("拼接失败：参考图中没有任何有效地形")
    x0, x1 = int(cols.min()), int(cols.max())
    y0, y1 = int(rows_f.min()), int(rows_f.max())
    # 裁掉两侧空白，参考图 (0,0) 即整幅美术的左/上边界
    h_ref = y1 - y0 + 1
    w_ref = x1 - x0 + 1
    mask_c = filled[y0:y1 + 1, x0:x1 + 1]
    ref = np.zeros((h_ref, w_ref), np.float32)
    ref[mask_c] = (sum_gray[y0:y1 + 1, x0:x1 + 1][mask_c]
                   / cnt[y0:y1 + 1, x0:x1 + 1][mask_c])
    ref_rgb = np.zeros((h_ref, w_ref, 3), np.uint8)
    safe = np.maximum(cnt[y0:y1 + 1, x0:x1 + 1], 1.0)
    mean_rgb = sum_rgb[y0:y1 + 1, x0:x1 + 1] / safe[..., None]
    ref_rgb[mask_c] = np.clip(mean_rgb[mask_c], 0, 255).astype(np.uint8)
    # 未覆盖的像素填地图底色：黑块在面板上看着像「洞」，实际只是没走到
    if bg is not None:
        ref_rgb[~mask_c] = np.clip(bg, 0, 255).astype(np.uint8)
    for seg in segments:
        # 段末窗口位置（裁边后的参考图坐标），换图后用来核对「各段是否拼在一起」
        last = seg.pop("last", None)
        if last is not None:
            seg["last_panel"] = [round(float(last[0]) - x0, 1),
                                 round(float(last[1]) - y0, 1)]
    width_px = int(ref.shape[1])
    height_px = int(ref.shape[0])
    # 参考图左边界 ≠ canvas 左边界：小地图手绘美术会延伸到地图范围之外
    # （实测射手村参考图 495 面板px，canvas 宽 1748/4 ≈ 436.9 面板px，左侧多出 58）。
    # 运行时 scroll_off / world 坐标都以 canvas 左边界为 0，所以必须把两者原点差
    # 写进 origin_panel：canvas_x = ref_x - origin_panel[0]，由运行时换算，
    # 否则喂给 local_to_world 的偏移会整体偏（≈58 面板px ≈ 928 世界px），
    # 平台吸附、世界坐标全跟着偏。
    if cpw > 0 and width_px + 2.0 >= cpw:
        # 采集已覆盖到最右（窗口最大位置 = ref_w - box_w = canvas 最大偏移），
        # 参考图右边界与 canvas 右边界对齐 → 原点差 = ref_w - canvas_panel_w
        origin_x = float(width_px) - float(cpw)
        print(f"[参考图] canvas 面板宽={cpw:.2f}px，参考图宽={width_px}px → "
              f"origin_x={origin_x:.2f}px")
    else:
        origin_x = 0.0
        print("[参考图] 警告：地图 JSON 缺 minimap 或参考图未覆盖到右边界，"
              "origin_x 只能记 0；运行时世界坐标可能偏移")
    # 纵向：窗口高 ≈ canvas 面板高 → 纵向不卷轴，参考图顶=canvas 顶；
    # 纵向卷轴（窗口比 canvas 面板矮）且采集覆盖到最底 → 底边对齐算原点。
    if cph <= 0 or cph <= h0 + 1.0:
        origin_y = 0.0
    elif height_px + 2.0 >= cph:
        origin_y = float(height_px) - float(cph)
        print(f"[参考图] canvas 面板高={cph:.2f}px，参考图高={height_px}px → "
              f"origin_y={origin_y:.2f}px")
    else:
        origin_y = 0.0
        print("[参考图] 警告：纵向卷轴地图的参考图未覆盖全高，origin_y 记 0；"
              "world y 可能偏移")
    meta = {
        "map_id": str(map_id),
        "prefix": str(prefix or ""),
        "box_w": int(w0), "box_h": int(h0),
        "ref_w": width_px, "ref_h": height_px,
        "canvas_panel_w": round(float(cpw), 2),
        "canvas_panel_h": round(float(cph), 2),
        # 参考图 (0,0) 相对 canvas 面板坐标原点的偏移（面板px）
        "origin_panel": [round(float(origin_x), 2), round(float(origin_y), 2)],
        "segments": segments,
        "note": ("窗口左上角在参考图中的坐标=(loc_x, loc_y)，canvas 面板坐标="
                 "loc - origin_panel；纵向不卷轴的地图 loc_y 恒 0"),
    }
    os.makedirs(OUT_DIR, exist_ok=True)
    png = os.path.join(OUT_DIR, f"minimap_ref_{map_id}.png")
    js = os.path.join(OUT_DIR, f"minimap_ref_{map_id}.json")
    ok, buf = cv2.imencode(".png", cv2.cvtColor(ref_rgb, cv2.COLOR_RGB2BGR))
    if not ok:
        raise SystemExit("参考图编码失败")
    buf.tofile(png)
    tmp_js = js + ".tmp"
    with open(tmp_js, "w", encoding="utf-8") as fp:
        json.dump(meta, fp, ensure_ascii=False, indent=2, allow_nan=False)
        fp.flush()
        os.fsync(fp.fileno())
    os.replace(tmp_js, js)
    print(f"[参考图] 输出 {png}（{width_px}×{ref.shape[0]} 面板px）")
    print(f"[参考图] 元数据 {js}")
    return meta


def main(argv):
    map_id = str(argv[1]) if len(argv) > 1 else "100000000"
    prefix = str(argv[2]) if len(argv) > 2 else ""
    box = None
    if len(argv) > 3 and argv[3]:
        parts = str(argv[3]).lower().replace("×", "x").split("x")
        if len(parts) == 2:
            try:
                box = (int(parts[0]), int(parts[1]))
            except ValueError:
                box = None
    meta = build(map_id, prefix=prefix, box=box)
    print(json.dumps(meta, ensure_ascii=False, indent=2)[:600])


if __name__ == "__main__":
    main(sys.argv)
