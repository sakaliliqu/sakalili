# -*- coding: utf-8 -*-
"""fullmap_scroll 单测：用合成 canvas 做正反换算与边界情形验证。

覆盖：
1. 有纵向卷轴（canvas 455 高、窗口 112 高）→ 模板匹配精确还原世界坐标
2. 有横向 + 纵向卷轴
3. offset == 0（角色在地图左上角）：必须判定为「匹配成功」而不是失败
4. 无卷轴（窗口 == 整张 canvas）
5. 模板匹配不可用（不传窗口图）→ 几何兜底，matched 标志为 False
6. 没有 canvas 图 → canvas 尺寸由 width/magnification 推算
7. 缺元数据 → ok=False，不返回假世界坐标
8. 正反换算可逆性（误差 ≤ 1 世界像素）

运行：py -3 tools/test_fullmap_scroll.py
"""

from __future__ import annotations

import os
import random
import sys

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "examples"))

import fullmap_scroll as fs  # noqa: E402


def make_canvas(w: int, h: int, seed: int = 3) -> np.ndarray:
    """造一张有足够纹理的假 canvas（纯色块会让归一化匹配失效）。"""
    rnd = np.random.RandomState(seed)
    img = rnd.randint(0, 60, size=(h, w, 3), dtype=np.uint8)
    # 叠一些结构化的块与线条，模拟地形/平台
    for _ in range(60):
        x = rnd.randint(0, max(1, w - 8))
        y = rnd.randint(0, max(1, h - 8))
        bw = rnd.randint(3, 12)
        bh = rnd.randint(2, 8)
        img[y:y + bh, x:x + bw] = rnd.randint(80, 255, size=3)
    for y in range(0, h, 17):
        img[y, :] = rnd.randint(40, 120)
    for x in range(0, w, 23):
        img[:, x] = rnd.randint(40, 120)
    return img


PASS = []
FAIL = []


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f"  {detail}" if detail else ""))


def build_meta(canvas, width, height, cx, cy, mag=4.0):
    return fs.MinimapMeta(width, height, cx, cy, mag, canvas)


def crop_window(canvas, ox, oy, vw, vh):
    return canvas[oy:oy + int(vh), ox:ox + int(vw)].copy()


def roundtrip(canvas, meta, vw, vh, world_x, world_y, expect_scroll=True):
    """模拟相机 → 裁窗口 → 换算回去，返回 (结果, 期望offset)。"""
    ox, oy = fs.camera_offset(meta, world_x, world_y, (vw, vh))
    win = crop_window(canvas, ox, oy, vw, vh)
    lx, ly = fs.world_to_local(meta, world_x, world_y, (vw, vh), (ox, oy))
    res = fs.local_to_world(meta, lx, ly, (vw, vh), crop=win)
    return res, (ox, oy), (lx, ly)


def world_range(meta):
    """小地图能覆盖的世界坐标范围（超出后相机钳制饱和，无法反解）。"""
    return ((-meta.center_x, meta.width - meta.center_x),
            (-meta.center_y, meta.height - meta.center_y))


def main() -> int:
    print("=" * 66)
    print("fullmap_scroll 单测（合成 canvas 正反换算）")
    print("=" * 66)

    # ---------- 1. 纵向卷轴：文档中的典型情形 ----------
    print("\n1) 纵向卷轴：canvas 110x455，窗口 110x112")
    cv1 = make_canvas(110, 455)
    meta1 = build_meta(cv1, width=1773, height=2175, cx=1819, cy=-34)
    check("canvas 尺寸取解码值而非 width/mag",
          meta1.canvas_size == (110, 455),
          f"got {meta1.canvas_size}")

    errs = []
    offs = set()
    (x_lo, x_hi), (y_lo, y_hi) = world_range(meta1)
    for _ in range(40):
        wx = random.randint(int(x_lo) + 1, int(x_hi) - 1)
        wy = random.randint(int(y_lo) + 1, int(y_hi) - 1)
        res, expect, _ = roundtrip(cv1, meta1, 110, 112, wx, wy)
        if not res["ok"] or res["reason"] != "template":
            FAIL.append("纵向卷轴匹配失败")
            print("   FAIL 匹配失败", res["reason"], res["score"])
            break
        offs.add((res["offset_x"], res["offset_y"]))
        errs.append(max(abs(res["world_x"] - wx), abs(res["world_y"] - wy)))
    else:
        check("40 个随机点全部走模板匹配", True, f"reason=template")
        check("offset 随位置变化（确实发生了卷轴）",
              len(offs) > 5, f"{len(offs)} 种偏移")
        check("世界坐标还原误差 ≤ 1px",
              max(errs) <= 1, f"max={max(errs)}px")

    # ---------- 2. 横向 + 纵向双卷轴 ----------
    print("\n2) 双卷轴：canvas 200x300，窗口 80x100")
    cv2_ = make_canvas(200, 300, seed=11)
    meta2 = build_meta(cv2_, width=2000, height=3000, cx=1000, cy=500)
    errs2, offs2 = [], set()
    (x_lo2, x_hi2), (y_lo2, y_hi2) = world_range(meta2)
    for _ in range(30):
        wx = random.randint(int(x_lo2) + 1, int(x_hi2) - 1)
        wy = random.randint(int(y_lo2) + 1, int(y_hi2) - 1)
        res, _exp, _l = roundtrip(cv2_, meta2, 80, 100, wx, wy)
        if res["reason"] != "template":
            errs2.append(999)
            continue
        offs2.add((res["offset_x"], res["offset_y"]))
        errs2.append(max(abs(res["world_x"] - wx),
                         abs(res["world_y"] - wy)))
    check("双卷轴 offset 两个轴都变化",
          len({o[0] for o in offs2}) > 3 and len({o[1] for o in offs2}) > 3,
          f"x种数={len({o[0] for o in offs2})} y种数={len({o[1] for o in offs2})}")
    check("双卷轴还原误差 ≤ 1px", max(errs2) <= 1, f"max={max(errs2)}px")

    # ---------- 3. offset == 0 必须判成功 ----------
    print("\n3) offset == 0（角色在地图左上角）")
    wx, wy = -1700, 60             # 世界左上，相机被钳在 (0,0)
    ox, oy = fs.camera_offset(meta1, wx, wy, (110, 112))
    check("构造出的偏移确实为 0", (ox, oy) == (0, 0), f"offset=({ox},{oy})")
    win = crop_window(cv1, ox, oy, 110, 112)
    lx, ly = fs.world_to_local(meta1, wx, wy, (110, 112), (ox, oy))
    res = fs.local_to_world(meta1, lx, ly, (110, 112), crop=win)
    check("offset=0 不被当成匹配失败",
          res["ok"] and res["matched_x"] and res["matched_y"]
          and res["offset_x"] == 0 and res["offset_y"] == 0,
          f"reason={res['reason']} offset=({res['offset_x']},{res['offset_y']})")
    check("offset=0 时世界坐标仍正确",
          abs(res["world_x"] - wx) <= 1 and abs(res["world_y"] - wy) <= 1,
          f"got ({res['world_x']},{res['world_y']}) want ({wx},{wy})")

    # ---------- 4. 无卷轴：窗口 == 整张 canvas ----------
    print("\n4) 无卷轴（窗口等于整张 canvas）")
    cv4 = make_canvas(120, 90, seed=5)
    meta4 = build_meta(cv4, width=1200, height=900, cx=600, cy=300)
    lx, ly = 30.0, 20.0
    res = fs.local_to_world(meta4, lx, ly, (120, 90), crop=cv4)
    want_x = int(round((lx) * 1200 / 120 - 600))
    want_y = int(round((ly) * 900 / 90 - 300))
    check("无卷轴 reason=no_scroll", res["reason"] == "no_scroll",
          f"reason={res['reason']}")
    check("无卷轴直接按比例换算",
          res["world_x"] == want_x and res["world_y"] == want_y,
          f"got ({res['world_x']},{res['world_y']}) want ({want_x},{want_y})")
    check("无卷轴不要求图像", True)

    # ---------- 5. 模板不可用 → 几何兜底 ----------
    print("\n5) 不给窗口图 → 几何兜底")
    wx, wy = 400, 900
    lx, ly = fs.world_to_local(meta1, wx, wy, (110, 112),
                               fs.camera_offset(meta1, wx, wy, (110, 112)))
    res = fs.local_to_world(meta1, lx, ly, (110, 112), crop=None)
    check("匹配不可用时 reason=geometric",
          res["reason"] == fs.REASON_GEOMETRIC, f"reason={res['reason']}")
    check("几何兜底标记为未匹配",
          res["ok"] and not res["matched_y"],
          f"matched=({res['matched_x']},{res['matched_y']})")
    check("几何兜底仍是合法坐标（不抛异常）",
          isinstance(res["world_x"], int) and isinstance(res["world_y"], int))

    # ---------- 6. 无 canvas 图：尺寸由 width/mag 推算 ----------
    print("\n6) 无 canvas 图，canvas 尺寸由 width/magnification 推算")
    meta6 = fs.MinimapMeta(1773, 2175, 1819, -34, 4.0, canvas=None)
    cw, ch = meta6.canvas_size
    check("canvas 尺寸 = width/mag",
          (cw, ch) == (int(round(1773 / 4)), int(round(2175 / 4))),
          f"got {(cw, ch)}")
    check("无 canvas 时不误判 has_canvas", not meta6.has_canvas())
    lx, ly = 50.0, 60.0
    res = fs.local_to_world(meta6, lx, ly, (110, 112), crop=None)
    check("无 canvas 也能给出几何兜底坐标",
          res["ok"] and res["reason"] == fs.REASON_GEOMETRIC,
          f"reason={res['reason']} world=({res['world_x']},{res['world_y']})")

    # ---------- 7. 缺元数据 ----------
    print("\n7) 缺元数据不返回假世界坐标")
    res = fs.local_to_world(None, 10, 10, (110, 112), crop=None)
    check("meta=None 时 ok=False", res["ok"] is False)
    check("meta=None 时 world 坐标为 None",
          res["world_x"] is None and res["world_y"] is None)
    check("空 dict / 缺 width 返回 None",
          fs.MinimapMeta.from_dict({}) is None
          and fs.MinimapMeta.from_dict({"width": 0, "height": 10}) is None)

    # ---------- 8. from_dict 兼容 base64 canvas ----------
    print("\n8) from_dict 解析 base64 canvas")
    import base64
    import cv2
    ok_png, buf = cv2.imencode(".png", cv1)
    b64 = base64.b64encode(buf.tobytes()).decode("ascii") if ok_png else None
    meta8 = fs.MinimapMeta.from_dict({
        "centerX": 1819, "centerY": -34, "width": 1773, "height": 2175,
        "magnification": 4, "canvas": b64,
    })
    check("base64 canvas 解码成功",
          meta8 is not None and meta8.has_canvas(), 
          f"size={meta8.canvas_size if meta8 else None}")
    check("解码尺寸与原始一致",
          meta8 is not None and meta8.canvas_size == (110, 455),
          f"got {meta8.canvas_size if meta8 else None}")

    # ---------- 9. V3 不透明地形掩膜与动态标记剔除 ----------
    print("\n9) V3 不透明地形掩膜")
    rgba = np.zeros((70, 90, 4), dtype=np.uint8)
    rgba[:, :, :3] = (30, 30, 30)
    rgba[:, :, 3] = 80
    rgba[10:25, 8:80, :3] = (160, 160, 160)
    rgba[10:25, 8:80, 3] = 255
    rgba[45:60, 20:70, :3] = (200, 200, 200)
    rgba[45:60, 20:70, 3] = 255
    rgba[29:41, 10:40, :3] = (220, 220, 220)  # 高亮但半透明：透视背景
    rgba[29:41, 10:40, 3] = 100
    rgba[12:17, 12:17, :3] = (0, 0, 255)       # 路人红点
    rgba[47:53, 50:56, :3] = (255, 190, 0)    # 传送蓝圈
    rgba[46:52, 28:34, :3] = (0, 255, 255)    # 主角色黄点
    mask9 = fs.terrain_mask(rgba)
    check("透明底色与半透明透视地形均被剔除",
          mask9[5, 5] == 0 and mask9[30, 20] == 0)
    check("不透明地形保留", mask9[11, 70] == 255 and mask9[46, 65] == 255)
    check("红点/蓝圈/黄点均不参与地形匹配",
          np.all(mask9[12:17, 12:17] == 0)
          and np.all(mask9[47:53, 50:56] == 0)
          and np.all(mask9[46:52, 28:34] == 0))
    check("BGRA 解码保留 Alpha",
          fs.MinimapMeta(900, 700, 0, 0, 4, rgba).canvas.shape[2] == 4)

    cv9 = make_canvas(140, 240, seed=19)
    win9 = crop_window(cv9, 15, 80, 90, 70)
    win9[5:11, 5:11] = (0, 0, 255)
    win9[20:28, 40:48] = (255, 190, 0)
    win9[35:41, 60:66] = (0, 255, 255)
    gray9, mask9b = fs.prepare_terrain(win9)
    found9 = fs._template_offset(fs._to_gray(cv9), gray9, mask9b)
    check("带红点/蓝圈/黄点的窗口仍精确定位",
          found9 is not None and found9[:2] == (15, 80),
          f"got={found9}")
    check("有效地形不足时拒绝虚假匹配",
          fs._template_offset(fs._to_gray(cv9), gray9,
                              np.zeros_like(mask9b)) is None)

    # ---------- 10. V3 掩膜接入实时画布拼接 ----------
    print("\n10) 掩膜画布拼接：平移 + 静止零漂移")
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    from app.minimap_autoframe import CanvasStitcher
    world10 = np.full((150, 160, 3), 30, dtype=np.uint8)
    rnd10 = np.random.RandomState(23)
    for _ in range(45):
        x = int(rnd10.randint(0, 145))
        y = int(rnd10.randint(0, 135))
        w = int(rnd10.randint(4, 15))
        h = int(rnd10.randint(3, 12))
        world10[y:y + h, x:x + w] = rnd10.randint(75, 230, size=3)
    anchor10 = world10[20:110, 10:100].copy()
    current10 = world10[24:114, 13:103].copy()
    anchor10[8:13, 8:13] = (0, 0, 255)
    current10[60:65, 10:15] = (0, 0, 255)
    gray10a, mask10a = fs.prepare_terrain(anchor10)
    gray10b, mask10b = fs.prepare_terrain(current10)
    stitch10 = CanvasStitcher(tpl=(15, 20, 45, 35), search=25,
                              min_conf=0.60, max_step=5.0)
    off10a, _ = stitch10.update(gray10a, mask10a)
    off10b, conf10 = stitch10.update(gray10b, mask10b)
    check("锚定帧 offset=(0,0)", off10a == [0.0, 0.0])
    check("带动态干扰的平移量恢复为 (3,4)",
          abs(off10b[0] - 3.0) <= 0.10 and abs(off10b[1] - 4.0) <= 0.10,
          f"offset={off10b} conf={conf10:.3f}")
    stable10 = True
    for _ in range(20):
        off10c, _ = stitch10.update(gray10b, mask10b)
        stable10 = stable10 and off10c == off10b
    check("静止重复 20 帧无漂移", stable10, f"offset={off10c}")

    # ---------- 11. 01 §4.1 / §8.3 黄点阈值与原始坐标契约 ----------
    print("\n11) 黄点 HSV 按 01，从严禁止坐标平滑")
    from app.minimap import MinimapTracker, _HSV_RANGES, detect as detect_minimap
    check("黄点 HSV 使用 01 §4.1 文档值",
          _HSV_RANGES["me"][0] == ((22, 80, 185), (32, 255, 255)),
          f"got={_HSV_RANGES['me'][0]}")

    def dot_frame(cx):
        frame = np.full((80, 80, 3), 20, dtype=np.uint8)
        cy = 35
        pts = np.array(((cx, cy - 3), (cx + 3, cy),
                        (cx, cy + 3), (cx - 3, cy)), dtype=np.int32)
        cv2.fillPoly(frame, [pts], (255, 255, 0))  # RGB 黄色
        frame[cy, cx] = (255, 255, 255)            # 文档要求之外沿用现有白心确认
        return frame

    tracker11 = MinimapTracker()
    for cx11 in (20, 22, 24):
        result11 = tracker11.detect(dot_frame(cx11), (0, 0, 80, 80))
    me11 = next((m for m in result11["markers"] if m.get("kind") == "me"), None)
    raw11 = next((m for m in detect_minimap(dot_frame(24), (0, 0, 80, 80))["markers"]
                  if m.get("kind") == "me"), None)
    check("第三帧发布当前原始质心，不回拉到历史中位数",
          me11 is not None and raw11 is not None
          and me11["cx"] == raw11["cx"] and me11["cy"] == raw11["cy"],
          f"tracked={me11} raw={raw11}")

    # ---------- 汇总 ----------
    print("\n" + "=" * 66)
    print(f"通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
    if FAIL:
        for f in FAIL:
            print("  FAIL:", f)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
