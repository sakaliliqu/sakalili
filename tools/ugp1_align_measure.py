"""UGP1 绿圈 vs 远端真实光标：同刻偏差测量（只读，不发任何输入）。

原理：
- 绿圈位置 = UM 最近一帧的 last_follow.screen_point（换算到 Moonlight 客户区像素）。
- 真实光标位置 = WGC 抓 Moonlight 窗口帧，用光标模板定位尖端，再减去客户区原点。
- 两者在同一轮采样里紧邻取（先抓帧、立刻取 /api/status），记录时间差；
  目标静止的样本不受流延迟影响，是判断“残余固定偏移/增益误差”的关键。

用法：
  python ugp1_align_measure.py --wait 240 --duration 15
  python ugp1_align_measure.py --wait 0 --duration 15 --out C:\tmp\a.jsonl

依赖：outputs/tools/cursor_tpl_1480.json（先用 ugp1_cursor_tpl_build.py 生成）。
"""
from __future__ import annotations

import argparse
import base64
import ctypes
import json
import math
import os
import sys
import time
import urllib.request
from ctypes import wintypes

import cv2
import numpy as np

sys.path.insert(0, r"E:\w11\自动\2026-11-16\yolo-screen-detector\outputs")

from app.window_capture import list_windows, window_client_rect

TOOLS_DIR = r"E:\w11\自动\2026-11-16\yolo-screen-detector\outputs\tools"
TMP_DIR = r"C:\Users\admin\AppData\Local\Temp\ugp1_align"
STATUS_URL = "http://127.0.0.1:8126/api/status"

_user32 = ctypes.WinDLL("user32", use_last_error=True)


class _RECT(ctypes.Structure):
    _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG),
                ("right", wintypes.LONG), ("bottom", wintypes.LONG)]


_user32.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(_RECT))
_user32.GetWindowRect.restype = wintypes.BOOL


def load_template(path: str) -> tuple[np.ndarray, tuple[int, int]]:
    meta = json.load(open(path, encoding="utf-8"))
    tpl = cv2.imdecode(np.frombuffer(base64.b64decode(meta["png_base64"]), np.uint8),
                       cv2.IMREAD_COLOR)
    if tpl is None:
        raise SystemExit(f"模板解码失败: {path}")
    return tpl, (int(meta["hot"][0]), int(meta["hot"][1]))


def fetch_status(timeout: float = 1.0) -> dict:
    with urllib.request.urlopen(STATUS_URL, timeout=timeout) as fh:
        return json.loads(fh.read().decode("utf-8"))


def active_follow(st: dict):
    """返回 (是否 ACTIVE 且正在跟随, last_follow dict 或 None)。"""
    rec = st.get("record") or {}
    ic = rec.get("input_control") or {}
    lf = ic.get("last_follow")
    ok = (str(rec.get("phase") or "").upper() == "ACTIVE"
          and bool(lf and lf.get("sends_game_input")))
    return ok, lf


def load_template_or_exit(args) -> tuple[np.ndarray, tuple[int, int]]:
    path = args.template or os.path.join(TOOLS_DIR, "cursor_tpl_1480.json")
    if not os.path.exists(path):
        raise SystemExit(f"缺少光标模板：{path}\n"
                         "先运行 tools/ugp1_cursor_tpl_build.py --tip X Y")
    return load_template(path)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--wait", type=float, default=240.0, help="等 ACTIVE 的最长秒数")
    ap.add_argument("--duration", type=float, default=15.0, help="ACTIVE 后采样秒数")
    ap.add_argument("--hz", type=float, default=8.0, help="采样频率")
    ap.add_argument("--min-score", type=float, default=0.55)
    ap.add_argument("--save-frames", type=int, default=4,
                    help="最多保存多少张诊断帧（未匹配/周期样本）")
    ap.add_argument("--template", default="")
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    tpl, hot = load_template_or_exit(args)
    print(f"模板 {tpl.shape} hot={hot}")

    wins = [w for w in list_windows() if "moonlight" in w["title"].lower()]
    if not wins:
        raise SystemExit("未找到 Moonlight 窗口")
    hwnd = int(wins[0]["hwnd"])
    win_rect = _RECT()
    if not _user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(win_rect)):
        raise SystemExit("GetWindowRect 失败")
    client = window_client_rect(hwnd)          # (left, top, w, h) 屏幕绝对
    print(f"窗口 {win_rect.left},{win_rect.top} {win_rect.right - win_rect.left}x"
          f"{win_rect.bottom - win_rect.top}；客户区 {client}")

    from windows_capture import WindowsCapture

    latest, seq = {}, {"n": 0}
    cap = WindowsCapture(cursor_capture=False, window_hwnd=hwnd)

    @cap.event
    def on_frame_arrived(frame, control):
        latest["img"] = frame.frame_buffer.copy()
        seq["n"] += 1

    @cap.event
    def on_closed():
        pass

    ctrl = cap.start_free_threaded()
    t0 = time.time()
    while seq["n"] < 2 and time.time() - t0 < 5:
        time.sleep(0.02)
    if not latest:
        raise SystemExit("WGC 没有收到帧")
    frame_shape = latest["img"].shape[:2]
    # WGC 帧 = 左右各 1px 边框 + 客户区；顶部是完整非客户区（标题栏），
    # 不能直接用 GetWindowRect 的左边界（WGC 把 8px 可调边框裁掉了）。
    offset = ((frame_shape[1] - client[2]) // 2, client[1] - win_rect.top)
    if not (0 <= offset[0] <= 8 and 15 <= offset[1] <= 80):
        raise SystemExit(f"内容偏移异常: {offset}（WGC {frame_shape} 客户区 {client}）")
    print("WGC 帧", frame_shape, "seq", seq["n"], "内容偏移", offset)

    os.makedirs(TMP_DIR, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    out = args.out or os.path.join(TMP_DIR, f"align_{ts}.jsonl")
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)

    # ---- 等 ACTIVE ----
    print(f"等待 ACTIVE（最长 {args.wait:.0f}s）…")
    waited = 0.0
    while waited < args.wait:
        try:
            st = fetch_status(0.8)
            ok, lf = active_follow(st)
        except Exception as exc:  # noqa: BLE001
            print("状态查询失败:", exc)
            ok = False
        if ok:
            break
        time.sleep(0.15)
        waited += 0.15
    else:
        print("未等到 ACTIVE。请在小游戏进行中重跑本脚本。")
        ctrl.stop()
        ctrl.wait()
        return

    # ---- 采样 ----
    samples = []
    misses = 0
    last_tip = None
    prev = None
    deadline = time.time() + args.duration
    interval = 1.0 / max(1.0, args.hz)
    saved_miss = 0
    shots = 0
    print("开始采样…")
    while time.time() < deadline:
        s0 = seq["n"]
        t_wait = time.time()
        while seq["n"] == s0 and time.time() - t_wait < 0.5:
            time.sleep(0.004)
        try:
            st = fetch_status(0.8)
        except Exception:
            continue
        ok, lf = active_follow(st)
        if not ok:
            print("离开 ACTIVE，提前结束")
            break
        img = latest["img"][:, :, :3]
        t_frame = time.time()
        sp = lf.get("screen_point")
        fp = lf.get("frame_point")
        if not sp or not fp:
            continue

        # 只在绿圈目标附近找光标：远端残余就是几十像素，远处相似图形都是误检。
        cx = int(fp[0]) + offset[0]
        cy = int(fp[1]) + offset[1]
        h, w = img.shape[:2]

        def search(half: int):
            x0 = max(0, cx - half)
            y0 = max(0, cy - half)
            x1 = min(w, cx + half)
            y1 = min(h, cy + half)
            roi = img[y0:y1, x0:x1]
            if roi.shape[0] < tpl.shape[0] or roi.shape[1] < tpl.shape[1]:
                return 0.0, None
            res = cv2.matchTemplate(roi, tpl, cv2.TM_CCOEFF_NORMED)
            _, mx, _, ml = cv2.minMaxLoc(res)
            return float(mx), (ml[0] + x0 + hot[0], ml[1] + y0 + hot[1])

        score, tip = search(220)
        if tip is None or score < args.min_score:
            score2, tip2 = search(400)
            if tip2 is not None and score2 > score:
                score, tip = score2, tip2
        if tip is None or score < args.min_score:
            misses += 1
            if saved_miss < args.save_frames:
                saved_miss += 1
                p = os.path.join(TMP_DIR, f"miss_{ts}_{saved_miss}.jpg")
                mark = img.copy()
                cv2.circle(mark, (cx, cy), 60, (0, 255, 0), 2)
                cv2.imwrite(p, mark)
                print(f"  光标未匹配 score={score:.2f}，已存帧 {p}")
            time.sleep(interval)
            continue
        if shots < args.save_frames and len(samples) % 20 == 0:
            shots += 1
            mark = img.copy()
            cv2.circle(mark, (cx, cy), 60, (0, 255, 0), 2)
            cv2.drawMarker(mark, (int(tip[0]), int(tip[1])), (0, 0, 255),
                           cv2.MARKER_CROSS, 18, 2)
            p = os.path.join(TMP_DIR, f"shot_{ts}_{shots}.jpg")
            cv2.imwrite(p, mark)
            print(f"  样本帧 {p} score={score:.2f}")
        last_tip = tip
        tip_c = (tip[0] - offset[0], tip[1] - offset[1])
        gx = tip_c[0] - int(fp[0])
        gy = tip_c[1] - int(fp[1])
        dist = math.hypot(gx, gy)
        dt_ms = (time.time() - t_frame) * 1000.0
        speed = 0.0
        same_target = False
        if prev is not None:
            dxs = int(sp[0]) - prev[0]
            dys = int(sp[1]) - prev[1]
            dts = max(1e-3, time.time() - prev[2])
            speed = math.hypot(dxs, dys) / dts
            same_target = (int(sp[0]), int(sp[1])) == (prev[0], prev[1])
        prev = (int(sp[0]), int(sp[1]), time.time())
        rec = {"t": round(time.time() - t0, 3), "phase": st.get("record", {}).get("phase"),
               "game": st.get("record", {}).get("game_number"),
               "screen_point": [int(sp[0]), int(sp[1])],
               "frame_point": [int(fp[0]), int(fp[1])],
               "cursor_tip": [int(tip_c[0]), int(tip_c[1])],
               "gap": [int(gx), int(gy)], "dist": round(dist, 2),
               "score": round(score, 3), "speed": round(speed, 1),
               "same_target": bool(same_target), "pair_dt_ms": round(dt_ms, 1)}
        samples.append(rec)
        if len(samples) % 5 == 0 or same_target:
            print(f"  sp={rec['screen_point']} cursor={rec['cursor_tip']} "
                  f"gap=({gx:+d},{gy:+d}) |{dist:.1f}| score={score:.2f} "
                  f"speed={speed:.0f} same={int(same_target)}")
        time.sleep(interval)

    ctrl.stop()
    ctrl.wait()

    # ---- 统计 ----
    def stats(rows):
        if not rows:
            return None
        n = len(rows)
        dxs = [r["gap"][0] for r in rows]
        dys = [r["gap"][1] for r in rows]
        ds = [r["dist"] for r in rows]
        return {"n": n,
                "mean_dx": round(sum(dxs) / n, 1), "mean_dy": round(sum(dys) / n, 1),
                "mean_dist": round(sum(ds) / n, 1),
                "max_dist": round(max(ds), 1),
                "p95_dist": round(sorted(ds)[int(0.95 * (n - 1))], 1),
                "gt10": sum(1 for d in ds if d > 10),
                "gt20": sum(1 for d in ds if d > 20),
                "gt50": sum(1 for d in ds if d > 50),
                "sign_dx": round(sum(1 for v in dxs if v > 0) / n, 2),
                "sign_dy": round(sum(1 for v in dys if v > 0) / n, 2)}

    static_rows = [r for r in samples if r["same_target"]]
    moving_rows = [r for r in samples if not r["same_target"]]
    # 连续静止 ≥3 个样本的段
    settled = []
    run = 0
    for i, r in enumerate(samples):
        if r["same_target"]:
            run += 1
        else:
            run = 0
        if run >= 3:
            settled.append(r)

    summary = {"frames": len(samples), "misses": misses,
               "all": stats(samples),
               "static": stats(static_rows),
               "settled": stats(settled),
               "moving": stats(moving_rows)}
    if moving_rows:
        sp = [r["speed"] for r in moving_rows]
        ds = [r["dist"] for r in moving_rows]
        try:
            corr = float(np.corrcoef(sp, ds)[0, 1])
        except Exception:
            corr = float("nan")
        summary["moving"]["corr_speed_dist"] = round(corr, 3)

    with open(out, "w", encoding="utf-8") as fh:
        for r in samples:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    sum_path = out.replace(".jsonl", "_summary.json")
    with open(sum_path, "w", encoding="utf-8") as fh:
        json.dump(summary, fh, ensure_ascii=False, indent=2)

    print("\n===== 汇总 =====")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print("样本", out)
    print("汇总", sum_path)
    if not samples:
        print("没采到有效样本：检查 ACTIVE 状态、模板匹配（miss 帧已保存）。")


if __name__ == "__main__":
    main()
