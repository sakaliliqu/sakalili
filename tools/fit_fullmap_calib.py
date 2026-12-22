# -*- coding: utf-8 -*-
"""fullmap_calib.csv 离线拟合工具（全图巡路·阶段2 标定）。

输入：脚本在全图巡路影子模式下写出的 outputs/fullmap_calib.csv
      列：t,cx,cy,dir,sat,raw_wx,filt_x,vx,flag
输出：终端报告（可直接抄进 CONFIG 的四个常数）+ 同名 *_fit.json

用法：
    py -3 tools/fit_fullmap_calib.py [csv路径]

为什么重写（v1 的两个根本错误）
--------------------------------
错误一：切段方式与观测形态不兼容。
v1 按「逐帧速度非零」切段并要求连续 4 帧运动。但 cx 是按 ~1px 台阶跳变的
观测，25Hz 采样下跳变帧之间必然夹着 1~3 个平台帧（速度=0），连续运动帧
最多 1 帧，于是段数恒为 0 → vmax=0、accel=0；减速门槛 0.2*vmax 随之失效，
drag 退化成一个单帧差商（490.96 就是这么来的）。

错误二：把「按键延迟」当成了「惯性滑行」。
对着真实数据看松键瞬间（cx 与 raw_wx 完全一致，filt_x 是平滑输出）：

    dir 由 -1 变 0 的帧：cx=87.60
    之后仍继续按原速移动约 4px，持续约 0.5s，然后突然完全静止
    （之后没有任何渐减速段，位置一动不动）

这不是物理惯性：键按下后同样要等约 0.40s 才开始移动（起步延迟）。
真正的模型是「指令与位移之间存在约 0.4s 的事件延迟，移动本身近乎匀速」，
所以减速度这个物理量在这里并不存在，可观测的是松键到停下的延迟。

v2 的做法
---------
1. 按 dir 标签切段（平台帧并入段内，不再断段）；
2. 整段轨迹网格拟合，联合估计「速度上限 / 起步延迟 / 松键延迟 / 加速时长」，
   用窗口内全部位置点做最小二乘，不用任何单帧差商；
3. 输出里保留原四个常数键，另加延迟与刹车距离，并明确标出哪个量是物理量、
   哪个量只是等效折算；
4. 所有门槛带绝对下限，vmax 为 0 时不会失效；
5. 附样本数与参数不确定区间，样本不足时明确提示不可直接采信。

本工具只读 CSV，不修改 CONFIG、不改采样侧代码。
"""

from __future__ import annotations

import csv
import json
import math
import os
import sys

# ---- 切段与清洗 ---------------------------------------------------------- #
SESSION_GAP_S = 30.0     # 相邻两行间隔超过它视为两次独立会话（防归档文件拼接）
MIN_SEG_S = 0.6          # 运动段最短时长（秒）
MIN_SEG_PX = 3.0         # 运动段最短位移（小地图像素）

# ---- 速度与台阶 ---------------------------------------------------------- #
JUMP_EPS = 1e-6          # 小于它的位置变化不算跳变
ABS_V_MIN = 0.5          # 速度绝对下限（px/s）
STEP_MAX = 10.0          # 超过它视为跳变/重锚，不计入台阶

# ---- 整段轨迹拟合 -------------------------------------------------------- #
FIT_PRE_S = 0.6          # 窗口向前多取，覆盖起步前的静止段
FIT_POST_S = 1.2         # 窗口向后多取，覆盖松键后的延迟段
T_ON_LO, T_ON_HI, T_ON_STEP = 0.0, 0.80, 0.04    # 起步延迟网格
T_OFF_LO, T_OFF_HI, T_OFF_STEP = 0.0, 0.80, 0.04  # 松键延迟网格
RAMP_GRID = (0.02, 0.05, 0.10, 0.20, 0.40)        # 加速时长网格（秒）
GOOD_RATIO = 1.05        # 残差在最优值 5% 以内的参数都计入不确定区间


def load(path: str) -> list[dict]:
    """读取 CSV；跳过重复表头与非数值行（归档文件里混入过重复表头）。"""
    rows = []
    with open(path, encoding="utf-8", newline="") as fh:
        for r in csv.DictReader(fh):
            try:
                rows.append({
                    "t": float(r["t"]),
                    "cx": float(r["cx"]),
                    "cy": float(r.get("cy") or 0.0),
                    "dir": int(float(r["dir"])),
                    "sat": int(float(r["sat"])),
                })
            except (KeyError, TypeError, ValueError):
                continue
    rows.sort(key=lambda x: x["t"])
    return rows


def clean(rows: list[dict]) -> list[dict]:
    """去饱和帧、去同一时刻重复采样、标记会话。

    与 v1 的关键差别：保留速度为 0 的平台帧——它们是量化观测的正常形态，
    正是 v1 把它们当断段依据才导致段数恒为 0。
    """
    keep = []
    for r in rows:
        if r["sat"]:
            continue
        if keep and abs(r["t"] - keep[-1]["t"]) < 1e-4:
            continue
        keep.append(dict(r))
    for i, r in enumerate(keep):
        if i == 0:
            r["dt"] = 0.0
            r["session"] = 0
            continue
        dt = max(0.0, r["t"] - keep[i - 1]["t"])
        r["dt"] = dt
        r["session"] = int(keep[i - 1]["session"]) + (1 if dt > SESSION_GAP_S else 0)
    return keep


def sessions(rows: list[dict]) -> list[list[dict]]:
    """按 clean() 标好的 session 号切分会话。"""
    out: list[list[dict]] = []
    for r in rows:
        if not out or out[-1][0]["session"] != r["session"]:
            out.append([r])
        else:
            out[-1].append(r)
    return out


def segments(rows: list[dict]) -> list[dict]:
    """按 dir 标签切运动段：同一非零方向连续按住视为一段。

    段内保留首末索引（i0/i1），供整段轨迹拟合向前后取窗口使用。
    平台帧（速度为 0）属于同一段，不再断段——这是 v1 段数恒为 0 的根因。
    """
    segs: list[dict] = []
    start = None

    def flush(i1: int) -> None:
        if start is None:
            return
        part = rows[start:i1 + 1]
        if not part:
            return
        dur = part[-1]["t"] - part[0]["t"]
        dist = part[-1]["cx"] - part[0]["cx"]
        if dur >= MIN_SEG_S and abs(dist) >= MIN_SEG_PX:
            segs.append({
                "dir": part[0]["dir"],
                "i0": start,
                "i1": i1,
                "t_on": part[0]["t"],
                "t1": part[-1]["t"],
                "x0": part[0]["cx"],
                "x1": part[-1]["cx"],
                "dur": dur,
                "dist": dist,
                "session": part[0]["session"],
            })

    for i, r in enumerate(rows):
        if r["dir"] == 0:
            if start is not None:
                flush(i - 1)
                start = None
            continue
        if start is not None and rows[start]["dir"] != r["dir"]:
            flush(i - 1)
            start = i
        elif start is None:
            start = i
    if start is not None:
        flush(len(rows) - 1)
    return segs


def percentile(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    k = max(0, min(len(s) - 1, int(round((p / 100.0) * (len(s) - 1)))))
    return s[k]


def estimate_step(rows: list[dict]) -> tuple[float, float]:
    """观测量化台阶：(中位, p90)。只统计 0 < |dx| <= STEP_MAX 的相邻变化。"""
    steps = []
    for i in range(1, len(rows)):
        dx = abs(rows[i]["cx"] - rows[i - 1]["cx"])
        if JUMP_EPS < dx <= STEP_MAX:
            steps.append(dx)
    if not steps:
        return 1.0, 1.0
    return percentile(steps, 50), percentile(steps, 90)


def _window(rows: list[dict], seg: dict) -> list[dict]:
    """取该段前后各留余量的拟合窗口行。"""
    t_lo = seg["t_on"] - FIT_PRE_S
    t_hi = seg["t1"] + FIT_POST_S
    return [r for r in rows[seg["i0"]:]
            if r["session"] == seg["session"] and r["t"] <= t_hi
            and r["t"] >= t_lo]


def _travel_time(t: float, seg: dict, t_on: float, t_off: float) -> float:
    """给定延迟后，t 时刻已「有效移动」的时长（秒），含加速斜坡折算。

    移动区间 = [t_on + t_on_delay, t_off + t_off_delay]，两端各用斜坡平滑：
    斜坡内按 vmax*t²/(2*ramp) 计位移，之后按匀速计。
    """
    a = seg["t_on"] + t_on
    b = seg["t1"] + t_off
    if t <= a:
        return 0.0
    te = t - a
    ramp = seg["_ramp"]
    if te >= ramp:
        te -= ramp / 2.0
    else:
        te = te * te / (2.0 * ramp)
    # 到达停止时刻后不再增加位移，把斜坡折算补回去再截断
    span = (b - a) - ramp / 2.0
    return min(te, span)


def _fit_vmax(rows: list[dict], segs: list[dict],
              t_on: float, t_off: float, ramp: float) -> tuple[float, float]:
    """固定延迟与斜坡，对 (vmax, 各段 x0) 做最小二乘。

    返回 (vmax, rmse)。vmax 用段内去均值的标准线性回归解，
    这样每段的截距 x0 被消掉，只需共享一个 vmax。
    """
    for seg in segs:
        seg["_ramp"] = ramp
    num = 0.0
    den = 0.0
    windows = []
    for seg in segs:
        win = _window(rows, seg)
        if len(win) < 5:
            continue
        sign = 1.0 if seg["dist"] > 0 else -1.0
        g = [_travel_time(r["t"], seg, t_on, t_off) for r in win]
        x = [r["cx"] * sign for r in win]
        n = len(g)
        gm = sum(g) / n
        xm = sum(x) / n
        gc = [v - gm for v in g]
        xc = [v - xm for v in x]
        num += sum(a * b for a, b in zip(gc, xc))
        den += sum(a * a for a in gc)
        windows.append((gc, xc))
    if den <= 1e-9:
        return 0.0, float("inf")
    vmax = num / den
    if vmax <= 0:
        return 0.0, float("inf")
    sse = 0.0
    cnt = 0
    for gc, xc in windows:
        for a, b in zip(gc, xc):
            d = b - vmax * a
            sse += d * d
        cnt += len(gc)
    return vmax, math.sqrt(sse / max(1, cnt))


def fit_motion(rows: list[dict], segs: list[dict]) -> dict:
    """整段轨迹网格拟合：(起步延迟, 松键延迟, 加速时长) → 速度/加速度/延迟。

    用窗口内全部位置点做最小二乘，因此对 1px 台阶量化不敏感；
    vmax 由 4 段共享，延迟与斜坡在网格上搜索。
    """
    best = None
    good = []
    n_on = int(round((T_ON_HI - T_ON_LO) / T_ON_STEP)) + 1
    n_off = int(round((T_OFF_HI - T_OFF_LO) / T_OFF_STEP)) + 1
    for i in range(n_on):
        t_on = T_ON_LO + i * T_ON_STEP
        for j in range(n_off):
            t_off = T_OFF_LO + j * T_OFF_STEP
            for ramp in RAMP_GRID:
                vmax, rmse = _fit_vmax(rows, segs, t_on, t_off, ramp)
                if vmax <= 0:
                    continue
                cand = (rmse, vmax, t_on, t_off, ramp)
                good.append(cand)
                if best is None or rmse < best[0]:
                    best = cand
    if best is None:
        return {"vmax": 0.0, "accel": 0.0, "t_on": 0.0, "t_off": 0.0,
                "ramp": 0.0, "rmse": 0.0, "vmax_range": [0.0, 0.0], "n": 0}
    rmse, vmax, t_on, t_off, ramp = best
    tol = rmse * GOOD_RATIO + 1e-6
    near = [c for c in good if c[0] <= tol]
    v_lo = min(c[1] for c in near)
    v_hi = max(c[1] for c in near)
    return {
        "vmax": vmax,
        "accel": vmax / ramp if ramp > 0 else 0.0,
        "t_on": t_on,
        "t_off": t_off,
        "ramp": ramp,
        "rmse": rmse,
        "vmax_range": [v_lo, v_hi],
        "n": len(segs),
    }


def analyze(rows: list[dict]) -> dict:
    """主分析入口：rows 为 clean() 之后的样本。"""
    segs = segments(rows)
    step_px, step_p90 = estimate_step(rows)
    motion = fit_motion(rows, segs)

    vmax = motion["vmax"]
    vmax_eff = max(vmax, ABS_V_MIN)
    t_off = motion["t_off"]
    # 等效停止减速度：把「松键延迟内继续按原速前进」折算成匀减速强度，
    # 供规划端计算刹车距离用；它不是游戏里真实存在的物理减速度。
    drag_eff = vmax_eff / t_off if t_off > 1e-6 else 0.0
    brake_px = vmax_eff * t_off

    seg_avg = [abs(s["dist"]) / s["dur"] for s in segs if s["dur"] > 0]
    dts = [r["dt"] for r in rows if 1e-4 < r["dt"] < SESSION_GAP_S]
    return {
        "rows": len(rows),
        "sessions": len(sessions(rows)),
        "segments": len(segs),
        "median_dt_s": round(percentile(dts, 50), 4) if dts else 0.0,
        "mm_vmax_px_s": round(vmax, 3),
        "mm_vmax_range": [round(v, 3) for v in motion["vmax_range"]],
        "seg_speed_median_px_s": round(percentile(seg_avg, 50), 3) if seg_avg else 0.0,
        "mm_accel_px_s2": round(motion["accel"], 2),
        "ramp_s": round(motion["ramp"], 3),
        "mm_key_on_delay_s": round(motion["t_on"], 3),
        "mm_key_off_delay_s": round(t_off, 3),
        "mm_drag_px_s2": round(drag_eff, 2),
        "brake_distance_px": round(brake_px, 2),
        "fit_rmse_px": round(motion["rmse"], 3),
        "samples_accel": motion["n"],
        "samples_drag": motion["n"],
        "mm_step_px": round(step_px, 3),
        "mm_step_p90": round(step_p90, 3),
    }


def main() -> int:
    path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "fullmap_calib.csv")
    path = os.path.normpath(path)
    if not os.path.exists(path):
        print(f"找不到标定文件：{path}")
        print("先在全图巡路模式下按住方向键走几段直线，脚本会自动生成。")
        return 1

    rows = clean(load(path))
    if len(rows) < 30:
        print(f"样本太少（{len(rows)} 行），建议至少走 3 段、每段 2 秒以上。")
        return 1

    rep = analyze(rows)
    print("=" * 64)
    print("全图巡路 · 标定报告（v2：整段轨迹拟合 + 按键延迟模型）")
    print("=" * 64)
    print(f"样本 {rep['rows']} 行 / {rep['sessions']} 次会话 / 运动段 {rep['segments']} 段")
    print(f"速度上限            : {rep['mm_vmax_px_s']:.2f} px/s"
          f"（不确定区间 {rep['mm_vmax_range'][0]:.2f}~{rep['mm_vmax_range'][1]:.2f}）")
    print(f"  段平均速度(含延迟) : {rep['seg_speed_median_px_s']:.2f} px/s")
    print(f"起步延迟            : {rep['mm_key_on_delay_s']:.2f} s"
          f"（按下方向键到开始移动）")
    print(f"松键延迟            : {rep['mm_key_off_delay_s']:.2f} s"
          f"（松开方向键到停止移动）")
    print(f"加速时长            : {rep['ramp_s']:.2f} s"
          f" → 等效加速度 {rep['mm_accel_px_s2']:.1f} px/s^2")
    print(f"等效停止减速度      : {rep['mm_drag_px_s2']:.1f} px/s^2"
          f"（= vmax / 松键延迟，非物理惯性）")
    print(f"刹车距离            : {rep['brake_distance_px']:.1f} px"
          f"（松键后仍会前进的距离，规划端必须预留）")
    print(f"量化步长            : {rep['mm_step_px']:.2f} px（p90 {rep['mm_step_p90']:.2f}）")
    print(f"整体拟合残差        : {rep['fit_rmse_px']:.2f} px"
          f"（采样间隔 {rep['median_dt_s']:.3f}s/帧）")
    print("-" * 64)
    print("CONFIG 建议值（未自动写入，请人工确认后回填）：")
    print(f'  "fullmap_mm_step_px": {rep["mm_step_px"]:.1f},')
    print(f'  "fullmap_vmax_px_s": {rep["mm_vmax_px_s"]:.1f},')
    print(f'  "fullmap_push_accel": {rep["mm_accel_px_s2"]:.1f},')
    print(f'  "fullmap_drag_accel": {rep["mm_drag_px_s2"]:.1f},')
    print(f'  # 新增建议：刹车距离 {rep["brake_distance_px"]:.1f}px、'
          f'起步延迟 {rep["mm_key_on_delay_s"]:.2f}s')

    warn = []
    if rep["segments"] < 3:
        warn.append(f"运动段只有 {rep['segments']} 段，至少要 3 段才谈得上可信")
    if rep["mm_vmax_px_s"] <= 0:
        warn.append("没有检测到有效移动，检查是否真的在走路（或全程饱和）")
    lo, hi = rep["mm_vmax_range"]
    if lo > 0 and hi / lo > 1.3:
        warn.append(f"速度不确定区间偏宽（{lo:.1f}~{hi:.1f}），建议平地多走几段")
    if rep["mm_key_off_delay_s"] >= 0.2 and rep["ramp_s"] <= 0.06:
        warn.append("松键后是「延迟内匀速前进」而非渐减速："
                    "规划端请用刹车距离，不要用减速度公式")
    if rep["median_dt_s"] > 0 and rep["ramp_s"] <= 2.2 * rep["median_dt_s"]:
        warn.append(f"加速时长 {rep['ramp_s']:.2f}s 已接近采样分辨率 "
                    f"{rep['median_dt_s']:.3f}s/帧，加速度不可辨识，"
                    f"规划端只用「vmax + 起步/松键延迟」，不要依赖加速度")
    print("-" * 64)
    if warn:
        print("提示：")
        for w in warn:
            print("  - " + w)
    else:
        print("样本充足，可直接写入配置。")

    out = os.path.splitext(path)[0] + "_fit.json"
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(rep, fh, ensure_ascii=False, indent=2)
    print(f"\n详细结果：{out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
