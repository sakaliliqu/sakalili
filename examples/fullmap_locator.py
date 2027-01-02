"""全图巡路 · 阶段1：影子定位（区间卡尔曼 + 标定采样）。

约束：本模块只做计算、日志与采样，**不参与任何按键决策**。
内部坐标域 = 小地图像素 × mm_step。当前 fullmap_mm_step_px = 1.0，
所以内部域在数值上等同于小地图像素；若将来把 mm_step 改成真实换算比
（例如 16），则内部域变成世界像素，下面所有动力学参数都必须按同一比例放大，
这也是本文件兜底默认值统一按 mm_step = 1.0 配套的原因。

做法要点：
- 黄点是量化观测：同一个小地图像素格内移动，raw 世界坐标不变；
  因此把观测当作区间 [raw - step/2, raw + step/2]，预测落在区间内就不回拉；
- 方向键作为控制输入：按下加速、松开按阻力减速；
- 创新量过大（传送/坠落）时直接重锚并清零速度；
- 黄点贴住小地图边缘（饱和）时，观测不可信，本帧跳过更新。
"""

from __future__ import annotations

import math
import os
import threading
import time

CSV_HEADER = ("t,cx,cy,dir,sat,raw_wx,filt_x,vx,flag,"
              "inner_x,inner_y,inner_w,inner_h,off_x,off_y,score,reason,"
              "snap_x,snap_y,path\n")


class ShadowLocator:
    """一维 [x, vx] 区间卡尔曼，仅供观测与标定。"""

    def __init__(self, cfg: dict | None = None, csv_path: str | None = None) -> None:
        cfg = cfg or {}
        self._lock = threading.RLock()
        self.enabled = bool(cfg.get("fullmap_shadow", True))
        # 兜底默认值统一按 mm_step = 1.0（小地图口径）配套，与 CONFIG 现值一致；
        # 旧默认 16 / 125 / 1500 / 900 / 520 / 4.0 是"世界像素口径"的配套值，
        # 一旦 mm_step 与它们不匹配，卡尔曼就会按错量级运行。
        self.mm_step = max(1.0, float(cfg.get("fullmap_mm_step_px", 1.0)))
        self.speed_pct = max(1.0, float(cfg.get("fullmap_speed_pct", 100.0)))
        # vmax 可由实测直接覆盖；否则按移速百分比推算（7.8 = mm_step=1 时的实测值）
        self.vmax_px_s = float(cfg.get("fullmap_vmax_px_s", 0.0) or 0.0)
        # 01 §7.1 文档值：push_accel=1500、drag_accel=900（世界 px/s²）。
        # 量纲提醒：加速度按长度**平方**缩放，面板口径应是 1500/16²≈5.86、
        # 900/256≈3.52，早期注释写「1500/16=93.75」是错的（线性当平方用）。
        # 但 2026-12-15 用 23:07 那轮「真实方向标签 + 原始量化位置 cx」回放拟合
        # （目标 = 预测落到观测区间外的 clamp 率，不用 filt/vx 以免自指）：
        #   push=5.79 / drag=3.48 / noise=5  → clamp 61.9%（最差）
        #   push=93.75 / drag=56.25 / noise=32.5 → clamp 30.9%（最优）
        # 原因是真实响应里还含 fullmap_on_delay_s=0.24s 的按键延迟与 1px 量化，
        # 需要更大的**等效**加速度才跟得上观测。所以保持 CONFIG 现值，
        # 不要再按物理换算值往下调；这里的兜底默认与 CONFIG 对齐，防止缺键时
        # 悄悄掉到回放已证明更差的组合。
        self.push_accel = max(1.0, float(cfg.get("fullmap_push_accel", 93.75)))
        self.drag_accel = max(1.0, float(cfg.get("fullmap_drag_accel", 56.25)))
        self.accel_noise = max(0.0, float(cfg.get("fullmap_accel_noise", 32.5)))
        self.meas_floor = max(0.01, float(cfg.get("fullmap_meas_noise", 0.25)))
        self.csv_path = csv_path
        self._csv_ready = False
        # 标定 CSV 安全体积上限（默认 20MB，0=不限），防止开启采样后忘记关闭撑爆磁盘
        try:
            self.max_csv_bytes = max(
                0, int(cfg.get("fullmap_calib_max_bytes", 20 * 1024 * 1024) or 0))
        except (TypeError, ValueError):
            self.max_csv_bytes = 20 * 1024 * 1024
        self._csv_capped = False
        self._air_csv_capped = False
        # 换图时宿主可挂一个回调，用于清旧图 inner_box 与黄点模板缓存
        # （01 §8.1；定位器本身不持有这些缓存，只负责在正确时机通知）。
        self.cache_reset_fn = None
        self._last_csv_at = 0.0
        self._last_ts: float | None = None
        self._last_raw: float | None = None
        self._raw_stable_since: float | None = None
        self.x: float | None = None
        self.vx = 0.0
        self._reset_covariance()
        self._last_flag = "init"
        # ---- 阶段2：只读对照统计（固定内存，长时间跑也不会涨） ----
        # 误差直方图按 mm_step 派生：粒度 1/64 格、覆盖 1 格。
        # 原 0.25px / 16px 是世界像素口径，与 mm_step=16 配套；
        # 现改为按格派生，mm_step 变化时直方图量纲不会错位。
        self.ERR_BIN = max(1e-4, self.mm_step / 64.0)
        self.ERR_BINS = 65      # 覆盖 1 格，最后一格是溢出
        self._reset_stats()

    def _reset_stats(self) -> None:
        self._n = 0
        self._t0: float | None = None
        self._err_hist = [0] * self.ERR_BINS
        self._err_max = 0.0
        self._flag_n: dict[str, int] = {}
        self._sat_n = 0
        self._hold_x: float | None = None
        self._overshoot = 0.0

    def _record(self, raw: float, x: float, flag: str, saturated: bool,
                direction: int, now: float) -> None:
        self._n += 1
        if self._t0 is None:
            self._t0 = now
        err = abs(float(x) - float(raw))
        idx = int(err / self.ERR_BIN)
        self._err_hist[min(self.ERR_BINS - 1, idx)] += 1
        if err > self._err_max:
            self._err_max = err
        self._flag_n[flag] = self._flag_n.get(flag, 0) + 1
        if saturated:
            self._sat_n += 1
        # 松键后滤波值还在前进多少（过冲）；松键瞬间记下起点
        if direction == 0:
            if self._hold_x is None:
                self._hold_x = float(x)
            else:
                over = abs(float(x) - self._hold_x)
                if over > self._overshoot:
                    self._overshoot = over
        else:
            self._hold_x = None

    def _pct(self, frac: float) -> float:
        total = sum(self._err_hist)
        if total <= 0:
            return 0.0
        need = frac * total
        acc = 0
        for i, c in enumerate(self._err_hist):
            acc += c
            if acc >= need:
                return i * self.ERR_BIN
        return (self.ERR_BINS - 1) * self.ERR_BIN

    def stats(self) -> dict:
        """阶段2 对照指标：|filt-raw| 分位、各 flag 占比、贴边帧、松键过冲。"""
        with self._lock:
            n = self._n
            dur = 0.0 if self._t0 is None or self._last_ts is None else \
                float(self._last_ts) - self._t0
            return {
                "n": n,
                "dur": dur,
                "hz": (n / dur) if dur > 0 else 0.0,
                "p50": self._pct(0.50),
                "p90": self._pct(0.90),
                "p99": self._pct(0.99),
                "max": self._err_max,
                "sat": self._sat_n,
                "reanchor": int(self._flag_n.get("reanchor", 0)),
                "clamp": int(self._flag_n.get("clamp_lo", 0) + self._flag_n.get("clamp_hi", 0)),
                "in_interval": int(self._flag_n.get("in_interval", 0)),
                "overshoot": self._overshoot,
                "flags": dict(self._flag_n),
            }

    @property
    def vmax(self) -> float:
        if self.vmax_px_s > 0:
            return self.vmax_px_s
        # 7.8 = 实测基础移速（mm_step = 1 时的小地图口径）
        return 7.8 * self.speed_pct / 100.0

    def _reset_covariance(self) -> None:
        self.p_xx = float(self.meas_floor)
        self.p_xv = 0.0
        self.p_vv = float(self.vmax) ** 2

    def reset(self) -> None:
        with self._lock:
            self.x = None
            self.vx = 0.0
            self._reset_covariance()
            self._last_ts = None
            self._last_raw = None
            self._raw_stable_since = None
            self._last_flag = "reset"

    def reset_map_calibration(self) -> None:
        """换图时同时丢弃旧图状态与误差统计，保留 CSV 文件连续记录。"""
        with self._lock:
            self.reset()
            self._reset_stats()
            self._last_csv_at = 0.0
            fn = self.cache_reset_fn
        if callable(fn):
            try:
                fn()
            except Exception:
                pass            # 缓存清理失败不能影响换图主流程

    def update(self, cx: float, cy: float, direction: int,
               saturated: bool = False, now: float | None = None,
               meta: dict | None = None, calibrate: bool = True,
               coast: bool = False) -> dict:
        """喂一帧黄点；返回本帧的影子结果。direction ∈ {-1, 0, +1}。

        calibrate=False：只推进滤波状态，不写地面标定 CSV。跳抓是阻塞动作，
        主 tick 在空中不跑，若不在这里补喂，filt_x/filt_vx 会整段冻结；而空中
        动力学又不能污染 push/drag 地面标定，所以用这个开关区分两种喂法。

        coast=True：本帧不施加任何水平加速度（无推力、无阻力），只按当前 vx
        匀速推进。视频 1:00~1:29 的「按键推力推演」前提是按键真的产生推力；
        本游戏空中按方向键不改变速度（起飞瞬间冻结），因此空中必须 coast，
        否则卡尔曼会凭空加速（实测多算 31% 位移 → filt_x 偏快 → 提前按 Up）。
        """
        with self._lock:
            now = time.monotonic() if now is None else float(now)
            raw = float(cx) * self.mm_step
            flag = "ok"

            if self.x is None:
                self.x = raw
                self.vx = 0.0
                self._last_ts = now
                self._last_raw = raw
                self._raw_stable_since = now
                self._reset_covariance()
                self._last_flag = "init"
                self._record(raw, self.x, "init", saturated, direction, now)
                return self._result(cx, cy, direction, saturated, raw, "init", now)

            previous_ts = self._last_ts if self._last_ts is not None else now
            dt = max(0.0, min(0.25, now - previous_ts))
            self._last_ts = now

            # ---- 预测：方向键作控制输入；加速度噪声进入 [x,vx] 协方差 ----
            if coast:
                accel = 0.0     # 无推力阶段（空中）：速度冻结，只匀速推进
            elif direction != 0:
                accel = self.push_accel * (1.0 if direction > 0 else -1.0)
            else:
                accel = -self.drag_accel * (1.0 if self.vx > 0 else (-1.0 if self.vx < 0 else 0.0))
            v = self.vx + accel * dt
            if not coast and direction == 0 and self.vx * v < 0.0:
                # 阻力只能减速到 0，禁止越零反向造成正负震荡
                v = 0.0
            v = max(-self.vmax, min(self.vmax, v))
            x = float(self.x) + v * dt
            p00, p01, p11 = self.p_xx, self.p_xv, self.p_vv
            q = float(self.accel_noise) ** 2
            self.p_xx = max(0.0, p00 + dt * (2.0 * p01 + dt * p11)
                            + 0.25 * q * dt ** 4)
            self.p_xv = p01 + dt * p11 + 0.5 * q * dt ** 3
            self.p_vv = max(0.0, p11 + q * dt ** 2)

            # ---- 观测：量化区间 ----
            lo = raw - self.mm_step / 2.0
            hi = raw + self.mm_step / 2.0
            # 世界口径 max(60, 16×2.25)=60px；换算到内部域即 step×3.75。
            reanchor_gate = self.mm_step * 3.75

            if saturated:
                # 贴边时观测被夹住，不可信：只保留预测，不校正
                flag = "saturated"
            elif abs(raw - x) > reanchor_gate:
                # 传送 / 坠落 / 强制位移：直接以观测重锚，速度清零
                x = raw
                v = 0.0
                self._reset_covariance()
                flag = "reanchor"
            elif x < lo or x > hi:
                # 量化观测落在区间外时，以最近边界做一次标量 Kalman 校正。
                # 区间内不回拉格心；测量噪声取量化方差与文档 floor 的较大值。
                below = x < lo
                bound = lo if below else hi
                p00, p01, p11 = self.p_xx, self.p_xv, self.p_vv
                r = max(float(self.meas_floor), float(self.mm_step) ** 2 / 12.0)
                innovation_var = max(1e-9, p00 + r)
                kx = p00 / innovation_var
                kv = p01 / innovation_var
                innovation = bound - x
                x += kx * innovation
                v += kv * innovation
                self.p_xx = max(0.0, (1.0 - kx) * p00)
                self.p_xv = (1.0 - kx) * p01
                self.p_vv = max(0.0, p11 - kv * p01)
                flag = "clamp_lo" if below else "clamp_hi"
            else:
                # 落在同一量化格内：保持连续预测，绝不回拉格心
                flag = "in_interval"

            # ---- 松键且观测稳定：速度收敛到 0 ----
            prev_raw = self._last_raw
            self._last_raw = raw
            if prev_raw is None or abs(raw - prev_raw) > 1e-6:
                self._raw_stable_since = now
            if direction == 0 and self._raw_stable_since is not None \
                    and now - self._raw_stable_since >= 0.15:
                v = 0.0

            self.x = x
            self.vx = v
            self._last_flag = flag
            self._record(raw, x, flag, saturated, direction, now)
            if calibrate:
                self._append_csv(now, cx, cy, direction, saturated, raw, x, v, flag, meta)
            return self._result(cx, cy, direction, saturated, raw, flag, now)

    def _result(self, cx, cy, direction, saturated, raw, flag, now) -> dict:
        return {
            "raw_wx": raw,
            "filt_x": float(self.x if self.x is not None else raw),
            "vx": self.vx,
            "flag": flag,
            "sat": bool(saturated),
            "dir": int(direction),
            "cx": float(cx),
            "cy": float(cy),
            "t": now,
        }

    def _append_csv(self, now, cx, cy, direction, saturated, raw, x, v, flag,
                    meta=None) -> None:
        """按伪代码 §12 落 12 类诊断列；缺字段留空，不臆造 0。"""
        if not self.csv_path or self._csv_capped:
            return
        if now - self._last_csv_at < 0.04:      # 最多 25Hz，避免写盘过密
            return
        if self.max_csv_bytes > 0:
            try:
                if (os.path.exists(self.csv_path)
                        and os.path.getsize(self.csv_path) >= self.max_csv_bytes):
                    self._csv_capped = True
                    return
            except OSError:
                pass
        self._last_csv_at = now
        meta = meta or {}
        try:
            inner = list(meta.get("inner_box") or [])[:4]
        except TypeError:
            inner = []
        inner = inner + [None] * (4 - len(inner))

        def _i(val):
            return "" if val is None else "%d" % int(round(float(val)))

        def _f(val):
            return "" if val is None else "%.2f" % float(val)

        def _s(val):
            return "" if val is None else str(val).replace(",", "/")

        snap_x = meta.get("snap_x", meta.get("snapped_x"))
        snap_y = meta.get("snap_y", meta.get("snapped_y"))
        row = ",".join([
            "%.3f" % now, "%.2f" % cx, "%.2f" % cy, "%d" % direction,
            "1" if saturated else "0", "%.2f" % raw, "%.2f" % x, "%.2f" % v,
            _s(flag), _i(inner[0]), _i(inner[1]), _i(inner[2]), _i(inner[3]),
            _i(meta.get("offset_x")), _i(meta.get("offset_y")),
            _f(meta.get("match_score")), _s(meta.get("match_reason")),
            _f(snap_x), _f(snap_y), _s(meta.get("path")),
        ])
        try:
            need_header = not (self._csv_ready and os.path.exists(self.csv_path))
            if need_header and os.path.exists(self.csv_path):
                # 旧 9 列 CSV 不能与新 20 列混写：首次写入前把旧文件改名备份，
                # 避免下游分析脚本把两种列数当成同一份数据。
                with open(self.csv_path, "r", encoding="utf-8",
                          errors="ignore") as rf:
                    first = rf.readline()
                if first.strip() != CSV_HEADER.strip():
                    legacy = self.csv_path + ".legacy"
                    if os.path.exists(legacy):
                        with open(self.csv_path, "w", encoding="utf-8"):
                            pass
                    else:
                        os.replace(self.csv_path, legacy)
            with open(self.csv_path, "a", encoding="utf-8", newline="") as fh:
                if need_header:
                    fh.write(CSV_HEADER)
                fh.write(row + "\n")
            self._csv_ready = True
        except Exception:
            self._csv_ready = False


def direction_from_state(state: dict) -> int:
    """从脚本状态推断当前水平方向输入（-1/0/+1），兼容 dict 与 set/list/tuple（P2-S1）。"""
    left = False
    right = False
    for key in ("dl_dirs", "dir_keys", "held_dirs"):
        val = state.get(key)
        if isinstance(val, dict):
            left = left or bool(val.get("left") or val.get("-1"))
            right = right or bool(val.get("right") or val.get("1"))
        elif isinstance(val, (set, frozenset, list, tuple)):
            left = left or ("left" in val or "-1" in val or -1 in val)
            right = right or ("right" in val or "1" in val or 1 in val)
    if left and not right:
        return -1
    if right and not left:
        return 1
    return 0
