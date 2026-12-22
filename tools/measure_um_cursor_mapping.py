"""核实 UM 鼠标坐标与目标机真实光标的对应关系（测量 + 必要校准）。

两种数据来源：

1. 离线（默认）：分析 ``outputs/ugp1_traj/*.jsonl``。桥接每帧已记录
   ``screen_point``（UM 报的桌面坐标）与 ``cursor_screen``（采集画面里模板实测的
   真实光标，桌面坐标），二者同一坐标系，直接作差即可。为避免运动滞后造成假偏差，
   只取「目标静止 + 光标稳定 + 样本新鲜」的帧。
2. 在线（--live）：用串口往目标机发 ``M,nx,ny`` 定点，读采集卡画面用模板定位光标，
   计算串口换算误差。需要 COM4 + 采集流在线。

输出：``outputs/verify_serial_cursor/`` 下 summary.json / 明细 csv / 散点图 png。

用法：
  python tools/measure_um_cursor_mapping.py
  python tools/measure_um_cursor_mapping.py --traj-dir ugp1_traj --plot
  python tools/measure_um_cursor_mapping.py --live --port COM4
"""
from __future__ import annotations

import argparse
import glob
import json
import math
import os
import sys

import numpy as np

OUT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "verify_serial_cursor")
DEFAULT_TRAJ = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "ugp1_traj")
ABS_MAX = 32767.0


def _fit(xs, ys):
    """最小二乘 y = a*x + b；返回 (a, b, r2, resid_std)。"""
    xs = np.asarray(xs, dtype=np.float64)
    ys = np.asarray(ys, dtype=np.float64)
    if len(xs) < 3 or np.ptp(xs) < 1e-6:
        return 1.0, float(np.mean(ys) if len(ys) else 0.0), 0.0, 0.0
    a, b = np.polyfit(xs, ys, 1)
    pred = a * xs + b
    resid = ys - pred
    ss_res = float(np.sum(resid ** 2))
    ss_tot = float(np.sum((ys - np.mean(ys)) ** 2)) or 1e-9
    r2 = 1.0 - ss_res / ss_tot
    return float(a), float(b), r2, float(np.std(resid))


def _axis_stats(exp, act):
    exp = np.asarray(exp, dtype=np.float64)
    act = np.asarray(act, dtype=np.float64)
    gap = act - exp
    a, b, r2, rstd = _fit(exp, act)
    resid = act - (a * exp + b)
    return {
        "n": int(len(gap)),
        "gap_mean": round(float(np.mean(gap)), 2),
        "gap_median": round(float(np.median(gap)), 2),
        "gap_std": round(float(np.std(gap)), 2),
        "gap_min": round(float(np.min(gap)), 2),
        "gap_max": round(float(np.max(gap)), 2),
        "gap_absmax": round(float(np.max(np.abs(gap))), 2),
        "pos_frac": round(float(np.mean(gap > 0)), 3),
        "fit_a": round(a, 5),
        "fit_b": round(b, 2),
        "fit_r2": round(r2, 4),
        "resid_mean": round(float(np.mean(resid)), 2),
        "resid_std": round(float(np.std(resid)), 2),
        "resid_absmax": round(float(np.max(np.abs(resid))), 2),
        "exp_range": [round(float(np.min(exp)), 1), round(float(np.max(exp)), 1)],
    }


def _classify(sx, sy, client_w, client_h):
    """判断偏差类型：固定偏移 / 比例误差 / 非线性。"""
    dx = abs(sx["fit_a"] - 1.0) * (client_w or 1)
    dy = abs(sy["fit_a"] - 1.0) * (client_h or 1)
    scale_px = max(dx, dy)
    offset_px = max(abs(sx["fit_b"]), abs(sy["fit_b"]))
    resid_px = max(sx["resid_std"], sy["resid_std"])
    kinds = []
    if offset_px >= 3.0 and scale_px < 3.0:
        kinds.append("固定偏移")
    if scale_px >= 3.0:
        kinds.append("比例误差")
    if resid_px >= 5.0:
        kinds.append("随位置变化的非线性（线性校准后仍有残差）")
    if not kinds:
        kinds.append("无明显系统偏差（线性校准后残差小）")
    return "；".join(kinds)


def _load_rows(traj_dir):
    """读所有轨迹，返回静止、光标稳定的有效样本。"""
    rows = []
    files = sorted(glob.glob(os.path.join(traj_dir, "*.jsonl")))
    for path in files:
        try:
            lines = open(path, encoding="utf-8").read().splitlines()
        except OSError:
            continue
        if len(lines) < 2:
            continue
        try:
            header = json.loads(lines[0]) if lines[0].strip().startswith("{") else {}
        except json.JSONDecodeError:
            header = {}
        prev_sp = None
        for line in lines:
            if not line.strip().startswith("{"):
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("type") != "frame":
                continue
            sp = rec.get("screen_point")
            cs = rec.get("cursor_screen")
            if not (isinstance(sp, (list, tuple)) and len(sp) >= 2
                    and isinstance(cs, (list, tuple)) and len(cs) >= 2):
                continue
            if not rec.get("cursor_ok"):
                continue
            score = rec.get("cursor_score")
            if score is not None and float(score) < 0.6:
                continue
            age = rec.get("cursor_age_ms")
            if age is not None and float(age) > 200.0:
                continue
            static = (prev_sp is not None
                      and int(sp[0]) == int(prev_sp[0])
                      and int(sp[1]) == int(prev_sp[1]))
            prev_sp = [int(sp[0]), int(sp[1])]
            if not static and not rec.get("cursor_stable"):
                continue
            rect = rec.get("client_rect") or header.get("client_rect")
            rows.append({
                "file": os.path.basename(path),
                "sp": [float(sp[0]), float(sp[1])],
                "cursor": [float(cs[0]), float(cs[1])],
                "client_rect": rect,
                "score": score,
                "static": bool(static),
            })
    return rows


def analyze_offline(traj_dir, out_dir, plot=True):
    rows = _load_rows(traj_dir)
    if not rows:
        raise SystemExit(f"{traj_dir} 里没有可用的 cursor_ok 样本（需要静止且新鲜的光标样本）")
    sx = _axis_stats([r["sp"][0] for r in rows], [r["cursor"][0] for r in rows])
    sy = _axis_stats([r["sp"][1] for r in rows], [r["cursor"][1] for r in rows])
    rect = next((r["client_rect"] for r in rows if r["client_rect"]), None)
    cw = float(rect[2]) if rect else 1920.0
    ch = float(rect[3]) if rect else 1080.0
    kind = _classify(sx, sy, cw, ch)
    gaps = [math.hypot(r["cursor"][0] - r["sp"][0], r["cursor"][1] - r["sp"][1])
            for r in rows]
    summary = {
        "source": "ugp1_traj离线",
        "note": "离线轨迹是实战回放，含运动滞后与坐标尺度混合，仅作诊断；"
                "权威结论请用 --live 串口定点实测。",
        "samples": len(rows),
        "client_rect": rect,
        "gap_px": {
            "mean": round(float(np.mean(gaps)), 2),
            "max": round(float(np.max(gaps)), 2),
            "p95": round(float(np.percentile(gaps, 95)), 2),
            "std": round(float(np.std(gaps)), 2),
        },
        "abs_error": {
            "dx_mean": round(sx["gap_mean"] / cw * ABS_MAX, 1),
            "dy_mean": round(sy["gap_mean"] / ch * ABS_MAX, 1),
            "dx_max": round(sx["gap_absmax"] / cw * ABS_MAX, 1),
            "dy_max": round(sy["gap_absmax"] / ch * ABS_MAX, 1),
        },
        "x": sx,
        "y": sy,
        "verdict": kind,
        "calibration": {
            "x": {"scale": sx["fit_a"], "offset": sx["fit_b"]},
            "y": {"scale": sy["fit_a"], "offset": sy["fit_b"]},
            "note": "实际 ≈ scale*预期 + offset（像素，桌面坐标）；"
                    "串口绝对坐标同等应用：abs=clamp((scale*(x-left)+offset)/w*32767)",
        },
    }
    os.makedirs(out_dir, exist_ok=True)
    _write_summary(out_dir, summary, rows)
    if plot:
        _plot(out_dir, rows)
    return summary


def _write_summary(out_dir, summary, rows):
    with open(os.path.join(out_dir, "um_cursor_mapping_summary.json"), "w",
              encoding="utf-8") as fh:
        json.dump(summary, fh, ensure_ascii=False, indent=2)
    with open(os.path.join(out_dir, "um_cursor_mapping.csv"), "w",
              encoding="utf-8") as fh:
        fh.write("file,screen_x,screen_y,cursor_x,cursor_y,gap_x,gap_y,dist,static\n")
        for r in rows:
            gx = r["cursor"][0] - r["sp"][0]
            gy = r["cursor"][1] - r["sp"][1]
            fh.write(f"{r['file']},{r['sp'][0]:.0f},{r['sp'][1]:.0f},"
                     f"{r['cursor'][0]:.0f},{r['cursor'][1]:.0f},"
                     f"{gx:.1f},{gy:.1f},{math.hypot(gx, gy):.1f},{int(r['static'])}\n")


def _plot(out_dir, rows):
    try:
        import cv2
    except Exception:
        return
    W = H = 640
    img = np.full((H, W, 3), 255, np.uint8)
    xs = np.array([r["sp"][0] for r in rows])
    ys = np.array([r["sp"][1] for r in rows])
    if np.ptp(xs) <= 0 or np.ptp(ys) <= 0:
        return
    for r in rows:
        px = int((r["sp"][0] - xs.min()) / max(1e-6, np.ptp(xs)) * (W - 40)) + 20
        py = int((r["sp"][1] - ys.min()) / max(1e-6, np.ptp(ys)) * (H - 40)) + 20
        gx = (r["cursor"][0] - r["sp"][0])
        gy = (r["cursor"][1] - r["sp"][1])
        cv2.circle(img, (px, py), 3, (0, 0, 255), -1)
        cv2.line(img, (px, py), (int(px + gx * 5), int(py + gy * 5)), (255, 0, 0), 1)
    cv2.putText(img, "UM screen_point; arrow=5x gap(cursor-target)", (10, 20),
                cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 0), 1)
    # OpenCV imwrite 在非 ASCII 路径下会失败，改用 imencode + write
    ok, buf = cv2.imencode(".png", img)
    if ok:
        with open(os.path.join(out_dir, "um_cursor_mapping.png"), "wb") as fh:
            fh.write(buf.tobytes())


# --------------------------------------------------------------------------- #
# 在线：串口定点测量（COM4 + 采集流）
# --------------------------------------------------------------------------- #
def _frame(reader, last_seq=0):
    res = reader.read_bgr(wait_new=True, timeout=0.5, last_seq=last_seq)
    if res is None:
        return None
    return int(res[0]), res[3]


def _latest(reader):
    """排空到最新一帧（避免拿到移动前的旧帧）。"""
    got = None
    for _ in range(10):
        one = _frame(reader, 0)
        if one is None:
            break
        got = one
    return got


def _build_template(cv2, frame):
    """在中心附近裁一个白色箭头模板；返回 (tpl_gray, hot)，hot 为尖端在模板内坐标。"""
    H, W = frame.shape[:2]
    cx, cy = W // 2, H // 2
    half = 170
    x0, y0 = max(0, cx - half), max(0, cy - half)
    roi = cv2.cvtColor(frame[y0:cy + half, x0:cx + half], cv2.COLOR_BGR2GRAY)
    _, mask = cv2.threshold(roi, 235, 255, cv2.THRESH_BINARY)
    cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    cands = []
    for c in cnts:
        a = cv2.contourArea(c)
        x, y, w, h = cv2.boundingRect(c)
        if not (6 <= h <= 40 and 4 <= w <= 30 and 15 <= a <= 1500):
            continue
        dist = math.hypot((x + w / 2) - half, (y + h / 2) - half)
        cands.append((dist, -a, x, y, w, h))
    if not cands:
        return None, None
    cands.sort()
    _, _, x, y, w, h = cands[0]
    pad = 3
    tx0, ty0 = max(0, x - pad), max(0, y - pad)
    tx1 = min(roi.shape[1], x + w + pad)
    ty1 = min(roi.shape[0], y + h + pad)
    return roi[ty0:ty1, tx0:tx1].copy(), (x - tx0, y - ty0)


def _locate(cv2, frame, tpl, expected, hot, halfx=260, halfy=180):
    """在预期点附近做模板匹配，返回 (尖端坐标, 分数)。"""
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    H, W = gray.shape[:2]
    th, tw = tpl.shape[:2]
    ex, ey = int(expected[0]), int(expected[1])
    x0 = max(0, ex - halfx)
    y0 = max(0, ey - halfy)
    x1 = min(W, ex + halfx + tw)
    y1 = min(H, ey + halfy + th)
    roi = gray[y0:y1, x0:x1]
    if roi.shape[0] < th or roi.shape[1] < tw:
        return None, 0.0
    res = cv2.matchTemplate(roi, tpl, cv2.TM_CCOEFF_NORMED)
    _, score, _, loc = cv2.minMaxLoc(res)
    return [x0 + loc[0] + hot[0], y0 + loc[1] + hot[1]], float(score)


def run_live(port, shm_name, settle_s, out_dir):
    """串口定点：发 M,nx,ny → 读目标机画面定位光标 → 统计偏差与线性校准。"""
    import time
    import cv2
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from app.lkvm_shm import LkvmShmReader
    from app.serial_input import SerialHidBackend

    reader = LkvmShmReader(shm_name)
    ser = SerialHidBackend(port)
    os.makedirs(out_dir, exist_ok=True)
    samples = _default_samples()
    results = []
    W = H = 0
    try:
        # 回中心建模板（光标应在中心附近，±170 内找白色箭头）
        ser.move_abs(16384, 16384)
        time.sleep(max(0.8, settle_s))
        got = _latest(reader)
        if got is None:
            raise SystemExit("读不到采集卡画面")
        frame = got[1]
        H, W = frame.shape[:2]
        tpl, hot = _build_template(cv2, frame)
        if tpl is None:
            raise SystemExit("中心附近找不到白色光标箭头：目标机光标可能不可见，"
                             "或不是标准箭头，无法自动定位")
        print(f"frame={W}x{H} template={tpl.shape} hot={hot}")

        for frac in samples:
            nx = int(round(frac[0] * ABS_MAX))
            ny = int(round(frac[1] * ABS_MAX))
            ser.move_abs(nx, ny)
            time.sleep(settle_s)
            got = _latest(reader)
            if got is None:
                continue
            frame = got[1]
            exp = ((W - 1) * frac[0], (H - 1) * frac[1])
            tip, score = _locate(cv2, frame, tpl, exp, hot)
            rec = {"abs": [nx, ny], "frac": list(frac),
                   "expected_px": [round(exp[0], 1), round(exp[1], 1)],
                   "actual_px": tip, "score": round(score, 3)}
            if tip:
                rec["gap"] = [round(tip[0] - exp[0], 1),
                              round(tip[1] - exp[1], 1)]
            results.append(rec)
            print(rec)
    finally:
        try:
            ser.release_all()
            ser.close()
        except Exception:
            pass
        try:
            reader.close()
        except Exception:
            pass

    good = [r for r in results if r.get("actual_px") and r.get("score", 0) >= 0.5]
    summary = {"source": "serial-live", "port": port, "shm": shm_name,
               "frame": [W, H], "samples": len(results), "good": len(good)}
    if len(good) >= 3:
        sx = _axis_stats([r["expected_px"][0] for r in good],
                         [r["actual_px"][0] for r in good])
        sy = _axis_stats([r["expected_px"][1] for r in good],
                         [r["actual_px"][1] for r in good])
        summary.update({
            "x": sx, "y": sy,
            "verdict": _classify(sx, sy, W, H),
            "calibration": {
                "x": {"scale": sx["fit_a"], "offset": sx["fit_b"]},
                "y": {"scale": sy["fit_a"], "offset": sy["fit_b"]},
                "note": "实际 ≈ scale*预期 + offset（目标机像素）；"
                        "串口换算同用：abs=clamp(scale*frac*32767 + offset/(W|H)*32767)",
            },
        })
    with open(os.path.join(out_dir, "serial_mapping_live.json"), "w",
              encoding="utf-8") as fh:
        json.dump(results, fh, ensure_ascii=False, indent=2)
    with open(os.path.join(out_dir, "serial_mapping_live_summary.json"), "w",
              encoding="utf-8") as fh:
        json.dump(summary, fh, ensure_ascii=False, indent=2)
    return summary


def _default_samples():
    pts = [0.5, 0.1, 0.9, 0.25, 0.75]
    return [[fx, fy] for fy in pts for fx in pts]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--traj-dir", default=DEFAULT_TRAJ)
    ap.add_argument("--out", default=OUT_DIR)
    ap.add_argument("--plot", action="store_true", default=True)
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--offline", action="store_true",
                    help="分析历史轨迹（仅诊断，权威结论用 --live）")
    ap.add_argument("--port", default="COM4")
    ap.add_argument("--shm", default="LocalKVM_Frame_v1")
    ap.add_argument("--settle", type=float, default=1.2)
    args = ap.parse_args()

    if args.live:
        summary = run_live(args.port, args.shm, args.settle, args.out)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return
    if not args.offline:
        print("请指定 --live（串口定点实测，推荐）或 --offline（历史轨迹诊断）")
        return

    summary = analyze_offline(args.traj_dir, args.out, plot=args.plot)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
