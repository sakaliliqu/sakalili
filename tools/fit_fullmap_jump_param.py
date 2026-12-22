# -*- coding: utf-8 -*-
"""fullmap_jump_param.csv 离线拟合：重测跳抓反解需要的动力学参数。

输入：全图巡路「跳抓反解参数测试」（CONFIG["fullmap_jump_param_test"]=True）写出的
      outputs/fullmap_jump_param.csv
      列：trial,mode,phase,t,mid,cx,cy,dir,world_x,world_y,filt_x,filt_vx,sat
输出：终端报告 + outputs/fullmap_jump_param_fit.json

拟合的量（与 fullmap_motion.py 的常数一一对应）：
  垂直：h(τ)=v0·τ−½Gτ²       → JUMP_VY0=−v0、JUMP_G=G、apex=v0/G、H_max=v0²/(2G)
  水平：push_dir d(τ)=vmax·(τ−½t_acc)（τ≥t_acc）→ JUMP_V_MAX=vmax、
        JUMP_A_PUSH=vmax/t_acc
  延迟：按键(jump) 到起跳/检测的等效时间偏移 lag（网格搜索，和其它参数一起定）
另外给出 run_dir（助跑速度是否带入空中）与 air_dir（空中按方向是否改水平速度）
的实测速度，用来决定水平模型用哪条分支。

注意：小地图 1 面板像素 = 16 世界像素，检测帧 ~9Hz、位置按面板像素台阶跳变，
所以拟合值只是带 ±16px 量级的近似，样本少或残差大（RMS 占高度比例高）时不要采信。

用法：
    py -3 outputs/tools/fit_fullmap_jump_param.py [csv路径]
"""
from __future__ import annotations

import csv
import json
import math
import os
import sys

PX = 16.0                 # 1 面板像素 = 16 世界 px
CUR_VY0 = 555.0           # 当前 fullmap_motion.py 常数（|JUMP_VY0|）
CUR_G = 2000.0
CUR_A_PUSH = 1800.0
CUR_V_MAX = 125.0


def med(vals):
    xs = sorted(float(v) for v in vals)
    n = len(xs)
    if not n:
        return None
    return xs[n // 2] if n % 2 else 0.5 * (xs[n // 2 - 1] + xs[n // 2])


def load(path):
    rows = []
    with open(path, encoding="utf-8", newline="") as fh:
        for r in csv.DictReader(fh):
            try:
                rows.append({
                    "run": str(r.get("run") or ""),
                    "trial": int(float(r["trial"])),
                    "mode": str(r.get("mode") or ""),
                    "phase": str(r.get("phase") or ""),
                    "t": float(r["t"]),
                    "cx": float(r["cx"]),
                    "cy": float(r["cy"]),
                    "dir": int(float(r.get("dir") or 0)),
                })
            except (KeyError, TypeError, ValueError):
                continue      # 跳过坏行/重复表头
    return rows


def group_trials(rows):
    """按 trial 切块；同一个 trial 里再次出现 phase=pre（脚本重启/重跑）就拆成新块。

    真机数据里脚本重启后 trial 计数从 0 重来，CSV 追加写会让同一 trial 号下混进
    多次独立试验（实测 trial 0 混了 3 次、平台都变了），必须拆开。
    """
    blocks, cur = [], []

    def flush():
        if cur:
            blocks.append(list(cur))
            cur.clear()

    for r in rows:
        if cur:
            same = (cur[0]["trial"] == r["trial"]
                    and cur[0].get("run") == r.get("run"))
            restart = (r["phase"] == "pre"
                       and any(x["phase"] != "pre" for x in cur))
            if not same or restart:
                flush()
        cur.append(r)
    flush()
    return blocks


def dedup(samples):
    """同一检测帧会重复写多行（采样 20ms、检测 ~0.1s 一帧），只留每个新读数的首行。"""
    out, prev = [], None
    for s in samples:
        key = (round(s["cx"], 2), round(s["cy"], 2))
        if key != prev:
            out.append(s)
            prev = key
    return out


def parse_trial(samples):
    if not samples:
        return None
    mode = samples[0]["mode"]
    pre = [s for s in samples if s["phase"] == "pre"]
    jump = [s for s in samples if s["phase"] == "jump"]
    if not pre or not jump:
        return None
    t_jump = jump[0]["t"]
    cy0 = med([s["cy"] for s in pre[-15:]] + [jump[0]["cy"]])
    cx0 = med([s["cx"] for s in pre[-15:]])
    # 起跳前 0.42s 内的横漂（反映 station 是否真的站定）
    tail = [s for s in pre if s["t"] >= t_jump - 0.42]
    pre_drift = ((tail[-1]["cx"] - tail[0]["cx"]) * PX) if len(tail) >= 2 else 0.0
    air = dedup([s for s in samples
                 if s["phase"] in ("jump", "air") and s["t"] >= t_jump - 1e-6])
    if not air:
        return None
    peak = min(air, key=lambda s: s["cy"])
    t_land = None
    for s in air:
        if s["t"] > peak["t"] and s["cy"] >= cy0 - 0.35:
            t_land = s["t"]
            break
    if t_land is None:
        t_land = max(s["t"] for s in air)
    air_rows = [s for s in air if s["t"] <= t_land + 1e-9]
    run_rows = dedup([s for s in samples
                      if s["phase"] == "run" and s["t"] <= t_jump])
    nz = [s["dir"] for s in air_rows if s["dir"]]
    dir_sign = 1 if not nz else (1 if nz[0] > 0 else -1)
    return {
        "trial": samples[0]["trial"], "mode": mode,
        "t_jump": t_jump, "cy0": cy0, "cx0": cx0,
        "air_rows": air_rows, "run_rows": run_rows,
        "t_land": t_land, "dir_sign": dir_sign,
        "peak_h": (cy0 - peak["cy"]) * PX,
        "pre_drift_px": pre_drift,
    }


def fit_vertical(trials):
    """h(τ)=v0·τ−½Gτ²，网格搜延迟 lag，线性最小二乘解 v0/G。

    τ≤0 的点（按键后、离地前）预测高度 0，残差照样计入——否则延迟会被
    拖到只剩两三个点，v0/G 退化成一堆能精确过这两点的假解。
    """
    pts = []
    for d in trials:
        for s in d["air_rows"]:
            pts.append((s["t"] - d["t_jump"], (d["cy0"] - s["cy"]) * PX))
    if len(pts) < 6:
        return None
    best = None
    lag = -0.05
    while lag <= 0.4501:
        s11 = s12 = s22 = b1 = b2 = 0.0
        for tr, h in pts:
            tau = tr - lag
            if tau <= 0:
                continue
            f1, f2 = tau, -tau * tau
            s11 += f1 * f1
            s12 += f1 * f2
            s22 += f2 * f2
            b1 += f1 * h
            b2 += f2 * h
        det = s11 * s22 - s12 * s12
        if abs(det) > 1e-12:
            v0 = (b1 * s22 - b2 * s12) / det
            g2 = (s11 * b2 - s12 * b1) / det
            if v0 > 50.0 and 100.0 < g2 < 5000.0:
                se = 0.0
                for tr, h in pts:
                    tau = tr - lag
                    pred = (v0 * tau - g2 * tau * tau) if tau > 0 else 0.0
                    e = pred - h
                    se += e * e
                rms = math.sqrt(se / len(pts))
                if best is None or rms < best[0]:
                    best = (rms, lag, v0, 2.0 * g2, len(pts))
        lag += 0.01
    if best is None:
        return None
    rms, lag, v0, g, n = best
    return {"rms_px": rms, "lag_s": lag, "vy0": v0, "G": g,
            "t_apex_s": v0 / g, "H_max_px": v0 * v0 / (2.0 * g), "n": n,
            "peak_med_px": med([d["peak_h"] for d in trials])}


def fit_push(trials):
    """push_dir：d(τ)=vmax·f(τ)，f 为分段加速/匀速；网格搜 lag、t_acc，最小二乘 vmax。"""
    pts = []
    for d in trials:
        if d["mode"] != "push_dir":
            continue
        # 位移按按键方向取正（试验可能往左也可能往右，不归一会正负抵消）
        for s in d["air_rows"]:
            pts.append((s["t"] - d["t_jump"],
                        (s["cx"] - d["cx0"]) * PX * d["dir_sign"]))
    if len(pts) < 4:
        return None
    best = None
    lag = 0.0
    while lag <= 0.5001:
        t_acc = 0.01
        while t_acc <= 0.2001:
            sf = sd = 0.0
            for tr, dist in pts:
                tau = tr - lag
                if tau <= 0:
                    continue
                f = (0.5 * tau * tau / t_acc if tau < t_acc
                     else tau - 0.5 * t_acc)
                sf += f * f
                sd += f * dist
            if sf > 1e-9:
                vmax = sd / sf
                if vmax > 5.0:
                    se, n = 0.0, 0
                    for tr, dist in pts:
                        tau = tr - lag
                        f = 0.0 if tau <= 0 else (
                            0.5 * tau * tau / t_acc if tau < t_acc
                            else tau - 0.5 * t_acc)
                        e = vmax * f - dist
                        se += e * e
                        n += 1
                    rms = math.sqrt(se / max(1, n))
                    if best is None or rms < best[0]:
                        best = (rms, lag, t_acc, vmax, n)
            t_acc += 0.005
        lag += 0.01
    if best is None:
        return None
    rms, lag, t_acc, vmax, n = best
    return {"rms_px": rms, "lag_s": lag, "t_acc_s": t_acc, "v_max": vmax,
            "a_push": vmax / t_acc, "n": n}


def slope(pairs):
    """pairs=[(t, pos_world)]，最小二乘斜率（world px/s）。"""
    n = len(pairs)
    if n < 2:
        return None
    mt = sum(p[0] for p in pairs) / n
    mp = sum(p[1] for p in pairs) / n
    num = sum((p[0] - mt) * (p[1] - mp) for p in pairs)
    den = sum((p[0] - mt) ** 2 for p in pairs)
    if den <= 1e-12:
        return None
    return num / den


def main(argv):
    default = os.path.normpath(os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..",
        "fullmap_jump_param.csv"))
    path = argv[1] if len(argv) > 1 else default
    if not os.path.exists(path):
        print("找不到 CSV：%s（先在 CONFIG 开 fullmap_jump_param_test=True 跑一轮）" % path)
        return 2
    rows = load(path)
    if not rows:
        print("CSV 没有可解析的行：%s" % path)
        return 2
    all_trials = [d for d in (parse_trial(g) for g in group_trials(rows)) if d]
    for k, d in enumerate(all_trials):
        d["seg"] = k
    trials = [d for d in all_trials if d["peak_h"] >= 12.0]
    dropped = len(all_trials) - len(trials)
    modes = [d["mode"] for d in trials]
    print("CSV：%s" % path)
    print("试验段=%d（未观察到离地/无效丢弃 %d） 分布=%s" % (
        len(trials), dropped, {m: modes.count(m) for m in sorted(set(modes))}))
    for d in trials:
        print("  seg%d trial%s %-8s 峰高=%.0fpx 按键→落地读数=%.2fs 按键前横漂=%+.0fpx"
              % (d["seg"], d["trial"], d["mode"], d["peak_h"],
                 d["t_land"] - d["t_jump"], d["pre_drift_px"]))

    out = {
        "csv": path,
        "trials": len(trials),
        "modes": {m: modes.count(m) for m in sorted(set(modes))},
        "current": {"VY0": CUR_VY0, "G": CUR_G, "A_PUSH": CUR_A_PUSH,
                    "V_MAX": CUR_V_MAX},
    }

    # ---- 垂直 ----
    v = fit_vertical(trials)
    if v:
        out["vertical"] = v
        print("\n[垂直] 样本点=%d  拟合延迟=%.2fs  RMS=%.1fpx  峰值中位=%.0fpx"
              % (v["n"], v["lag_s"], v["rms_px"], v["peak_med_px"]))
        print("  拟合：JUMP_VY0=%.1f  JUMP_G=%.1f  apex=%.3fs  H_max=%.1fpx"
              % (-v["vy0"], v["G"], v["t_apex_s"], v["H_max_px"]))
        print("  当前：JUMP_VY0=%.1f  JUMP_G=%.1f  apex=%.3fs  H_max=%.1fpx"
              % (-CUR_VY0, CUR_G, CUR_VY0 / CUR_G, CUR_VY0 * CUR_VY0 / (2.0 * CUR_G)))
        if v["peak_med_px"] and v["rms_px"] > 0.25 * v["peak_med_px"]:
            print("  ⚠ 残差偏大（>25% 峰高），拟合值仅供参考，需要更多样本")
    else:
        print("\n[垂直] 拟合失败（样本点不足或参数越界）")

    # ---- 水平 push_dir ----
    p = fit_push(trials)
    if p:
        out["push_dir"] = p
        print("\n[水平 push_dir] 样本点=%d  lag=%.2fs  t_acc=%.3fs  RMS=%.1fpx"
              % (p["n"], p["lag_s"], p["t_acc_s"], p["rms_px"]))
        print("  拟合：JUMP_V_MAX=%.1f px/s  JUMP_A_PUSH=%.0f px/s²  （%.2f 面板px/s）"
              % (p["v_max"], p["a_push"], p["v_max"] / PX))
        print("  当前：JUMP_V_MAX=%.1f px/s  JUMP_A_PUSH=%.0f px/s²"
              % (CUR_V_MAX, CUR_A_PUSH))
    else:
        print("\n[水平 push_dir] 拟合失败（样本不足）")

    # ---- run_dir：助跑速度 vs 空中速度 ----
    run_g, run_a = [], []
    for d in trials:
        if d["mode"] != "run_dir" or len(d["run_rows"]) < 2:
            continue
        sg = d["dir_sign"]
        g = slope([(s["t"], s["cx"] * PX * sg) for s in d["run_rows"]
                   if s["t"] >= d["t_jump"] - 0.40])
        a = slope([(s["t"], s["cx"] * PX * sg) for s in d["air_rows"]
                   if s["t"] > d["t_jump"] + 1e-6])
        if g is not None:
            run_g.append(g)
        if a is not None:
            run_a.append(a)
        print("  run_dir seg%d：地面末段 %.0f px/s，空中 %.0f px/s"
              % (d["seg"], g if g is not None else float("nan"),
                 a if a is not None else float("nan")))
    if run_g or run_a:
        out["run_dir"] = {"ground_px_s": med(run_g), "air_px_s": med(run_a)}
        print("\n[help] run_dir 中位：地面 %.0f px/s，空中 %.0f px/s（比值 %s）"
              % (med(run_g) if run_g else float("nan"),
                 med(run_a) if run_a else float("nan"),
                 ("%.2f" % (med(run_a) / med(run_g))) if run_g and run_a
                 and med(run_g) else "-"))

    # ---- air_dir：空中按方向后是否改水平速度 ----
    air_v = []
    for d in trials:
        if d["mode"] != "air_dir":
            continue
        sg = d["dir_sign"]
        press = [s for s in d["air_rows"] if s["t"] >= d["t_jump"] + 0.12]
        before = [s for s in d["air_rows"] if s["t"] < d["t_jump"] + 0.12]
        vpr = slope([(s["t"], s["cx"] * PX * sg) for s in press])
        dx0 = ((before[-1]["cx"] - d["cx0"]) * PX * sg) if before else 0.0
        dx1 = ((d["air_rows"][-1]["cx"] - d["cx0"]) * PX * sg) if d["air_rows"] else 0.0
        if vpr is not None:
            air_v.append(vpr)
        print("  air_dir seg%d：按方向前位移 %.1fpx，之后速度 %.0f px/s，总位移 %.1fpx"
              % (d["seg"], dx0, vpr if vpr is not None else float("nan"), dx1))
    if air_v:
        out["air_dir"] = {"post_press_speed_px_s": med(air_v)}
        print("\n[help] air_dir 按方向后中位速度 %.0f px/s（≈0 说明空中按方向不改速度）"
              % med(air_v))

    fit_path = os.path.splitext(path)[0] + "_fit.json"
    try:
        with open(fit_path, "w", encoding="utf-8") as fh:
            json.dump(out, fh, ensure_ascii=False, indent=2)
        print("\n结果已写：%s" % fit_path)
    except OSError as exc:
        print("写 JSON 失败：%s" % exc)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
