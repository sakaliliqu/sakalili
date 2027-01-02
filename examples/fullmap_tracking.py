"""P5：YOLO 结果的行为层补偿（朝向仲裁、MOT、新鲜度与攻击盒）。

坐标均为外层主视口屏幕像素；本模块不读配置、不注入按键，便于离线硬断言。
"""
from __future__ import annotations

import math
import time


class FacingArbiter:
    """02 §4.2 双门限；YOLO 左右类别置信度作为左右模板分数的替代证据。"""

    def __init__(self):
        self.current = None
        self.pending = None
        self.pending_count = 0
        self.lock_until = 0.0
        self.lock_value = None

    def lock(self, facing, now, duration=0.45):
        if facing in ("left", "right"):
            self.current = facing
            self.lock_value = facing
        else:
            self.lock_value = self.current
        self.pending = None
        self.pending_count = 0
        try:
            now_f = float(now)
            dur_f = max(0.0, float(duration))
        except (TypeError, ValueError):
            return
        if math.isfinite(now_f) and math.isfinite(dur_f):
            self.lock_until = max(self.lock_until, now_f + dur_f)

    def update(self, left_score=0.0, right_score=0.0, now=None, hardware=None):
        now = time.monotonic() if now is None else float(now)
        if not math.isfinite(now):
            return self.current
        if hardware in ("left", "right"):
            self.current = hardware
            self.lock_value = hardware
            self.lock_until = 0.0
            self.pending = None
            self.pending_count = 0
            return hardware
        if now < self.lock_until:
            return self.lock_value or self.current
        self.lock_value = None
        try:
            left = max(0.0, float(left_score))
            right = max(0.0, float(right_score))
        except (TypeError, ValueError):
            return self.current
        if not (math.isfinite(left) and math.isfinite(right)):
            return self.current
        best = max(left, right)
        diff = abs(left - right)
        if best < 0.60 or diff < 0.025:
            self.pending = None
            self.pending_count = 0
            return self.current
        candidate = "left" if left > right else "right"
        if best >= 0.75 and diff >= 0.10:
            self.current = candidate
            self.pending = None
            self.pending_count = 0
            return candidate
        if candidate == self.current:
            self.pending = None
            self.pending_count = 0
            return candidate
        if self.pending == candidate:
            self.pending_count += 1
        else:
            self.pending = candidate
            self.pending_count = 1
        if self.pending_count >= 2:
            self.current = candidate
            self.pending = None
            self.pending_count = 0
        return self.current


class TrackedMob:
    def __init__(self, track_id, bbox, score, name, ts):
        x, y, w, h = [float(v) for v in bbox]
        self.track_id = int(track_id)
        self.cx, self.cy = x + w / 2.0, y + h / 2.0
        self._obs_cx, self._obs_cy = self.cx, self.cy
        self.w, self.h = w, h
        self.vx = self.vy = 0.0
        self.score = float(score)
        self.peak_score = float(score)
        self.peak_h = float(h)
        self.fading_streak = 0
        self.name = str(name)
        self.last_update_ts = float(ts)
        self.last_track_ts = float(ts)
        self.time_since_update_sec = 0.0
        self.consecutive_full_scan_misses = 0
        self.hits = 1

    @property
    def bbox(self):
        return (self.cx - self.w / 2.0, self.cy - self.h / 2.0, self.w, self.h)

    def predict(self, dt_sec, ts):
        predict_dt = min(0.5, max(0.0, float(dt_sec)))
        decay = max(0.2, 1.0 - predict_dt * 3.0)
        self.vx *= decay
        self.vy *= decay
        self.cx += self.vx * predict_dt * 60.0
        self.cy += self.vy * predict_dt * 60.0
        ts_f = float(ts)
        self.time_since_update_sec = max(0.0, ts_f - self.last_update_ts)
        self.last_track_ts = ts_f

    def update(self, bbox, score, name, ts):
        x, y, w, h = [float(v) for v in bbox]
        new_cx, new_cy = x + w / 2.0, y + h / 2.0
        dt = max(0.005, float(ts) - self.last_update_ts)
        # 用上一次真实观测中心算瞬时速度，避免 predict() 改写 self.cx 后速度被系统性低估
        inst_vx = (new_cx - self._obs_cx) / (dt * 60.0)
        inst_vy = (new_cy - self._obs_cy) / (dt * 60.0)
        self.vx = 0.35 * self.vx + 0.65 * inst_vx
        self.vy = 0.35 * self.vy + 0.65 * inst_vy
        self.cx = 0.75 * new_cx + 0.25 * self.cx
        self.cy = 0.75 * new_cy + 0.25 * self.cy
        self._obs_cx, self._obs_cy = new_cx, new_cy
        self.w = 0.7 * w + 0.3 * self.w
        self.h = 0.7 * h + 0.3 * self.h
        self.score = float(score)
        if self.score > self.peak_score:
            self.peak_score = self.score
        if self.h > self.peak_h:
            self.peak_h = self.h
        self.name = str(name)
        self.hits += 1
        both_drop = (self.peak_score > 0.0 and self.peak_h > 0.0
                     and self.score < self.peak_score * 0.70
                     and self.h < self.peak_h * 0.75)
        sharp_score = (self.peak_score > 0.0 and self.score < self.peak_score * 0.55)
        if self.hits >= 2 and (both_drop or sharp_score):
            self.fading_streak += 1
        else:
            self.fading_streak = 0
        self.time_since_update_sec = 0.0
        self.last_update_ts = float(ts)
        self.last_track_ts = float(ts)
        self.consecutive_full_scan_misses = 0

    def is_fading(self) -> bool:
        """P3-H2：怪物死亡淡出动画判定（置信度与高度同时下滑，或置信度骤降 <55% 连续 >=2 帧）。"""
        if self.hits < 2:
            return False
        if (self.peak_score > 0.0 and self.peak_h > 0.0
                and self.score < self.peak_score * 0.70
                and self.h < self.peak_h * 0.75):
            return True
        return self.fading_streak >= 2

    def is_fresh_for_attack(self, now, max_age=0.50, track_max_age=0.30,
                            max_misses=2):
        """真实观测新鲜度硬门控：不再被 predict() 刷新的 last_track_ts 短路绕过。"""
        if self.is_fading():
            return False
        try:
            now_f = float(now)
        except (TypeError, ValueError):
            return False
        if not (math.isfinite(now_f)
                and math.isfinite(self.cx) and math.isfinite(self.cy)
                and math.isfinite(self.w) and math.isfinite(self.h)
                and math.isfinite(self.last_update_ts)):
            return False
        age = now_f - self.last_update_ts
        if not math.isfinite(age) or age > float(max_age):
            return False
        if self.consecutive_full_scan_misses > int(max_misses):
            return False
        if self.consecutive_full_scan_misses > 0 and age > float(track_max_age):
            return False
        return True


class MonsterTracker:
    def __init__(self, buffer_s=0.120, assoc_px=65.0):
        self.buffer_s = max(0.0, float(buffer_s))
        self.assoc_px = max(0.0, float(assoc_px))
        self.tracks = []
        self.next_id = 1
        self.last_ts = None
        # 03 §8.2：切图/换分辨率递增 generation，旧图晚到的检测批直接丢弃。
        self.generation = 0

    def bump_generation(self, generation=None):
        """切图时调用：旧轨迹不得跨图继承，last_ts 也一并清空。"""
        self.generation = (self.generation + 1
                           if generation is None else int(generation))
        self.tracks = []
        self.last_ts = None
        return self.generation

    def update(self, detections, ts, generation=None):
        try:
            ts = float(ts)
        except (TypeError, ValueError):
            return list(self.tracks)
        if not math.isfinite(ts):
            return list(self.tracks)
        if generation is not None:
            try:
                gen_i = int(generation)
            except (TypeError, ValueError):
                return list(self.tracks)
            if gen_i < self.generation:
                # 晚到的旧图批次直接丢弃：既不回退 generation，也不推进 misses 误删新图轨迹
                return list(self.tracks)
            if gen_i > self.generation:
                self.bump_generation(gen_i)
        raw_dets = list(detections or [])
        gen_filtered = []
        for d in raw_dets:
            if not isinstance(d, dict):
                continue
            dg = d.get("generation")
            if dg is not None:
                try:
                    if int(dg) != self.generation:
                        continue
                except (TypeError, ValueError):
                    continue
            gen_filtered.append(d)
        if raw_dets and not gen_filtered:
            # 整批均属旧代次残留：直接跳过，不当作"当前帧无怪"累加漏检
            return list(self.tracks)
        valid_dets = []
        for d in gen_filtered:
            bb = d.get("bbox")
            if not isinstance(bb, (tuple, list)) or len(bb) < 4:
                continue
            try:
                x, y, w, h = float(bb[0]), float(bb[1]), float(bb[2]), float(bb[3])
                sc = float(d.get("score", 0.0) or 0.0)
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(x) and math.isfinite(y)
                    and math.isfinite(w) and math.isfinite(h)
                    and w > 0.0 and h > 0.0 and math.isfinite(sc)):
                continue
            valid_dets.append({
                "bbox": (x, y, w, h),
                "score": sc,
                "name": d.get("name", "monster"),
            })
        if self.last_ts is not None and ts < self.last_ts:
            return list(self.tracks)
        raw_dt = 0.0 if self.last_ts is None else max(0.0, ts - self.last_ts)
        predict_dt = min(0.5, raw_dt)
        for track in self.tracks:
            track.predict(predict_dt, ts)
        pairs = []
        for ti, track in enumerate(self.tracks):
            for di, det in enumerate(valid_dets):
                x, y, w, h = det["bbox"]
                dist = math.hypot(track.cx - (x + w / 2.0), track.cy - (y + h / 2.0))
                if dist < self.assoc_px:
                    pairs.append((dist, ti, di))
        pairs.sort(key=lambda item: (item[0], self.tracks[item[1]].track_id, item[2]))
        used_t, used_d = set(), set()
        for _dist, ti, di in pairs:
            if ti in used_t or di in used_d:
                continue
            det = valid_dets[di]
            self.tracks[ti].update(det["bbox"], det["score"], det["name"], ts)
            used_t.add(ti)
            used_d.add(di)
        for ti, track in enumerate(self.tracks):
            if ti not in used_t:
                track.consecutive_full_scan_misses += 1
        for di, det in enumerate(valid_dets):
            if di in used_d:
                continue
            self.tracks.append(TrackedMob(self.next_id, det["bbox"],
                                          det["score"], det["name"], ts))
            self.next_id += 1
        self.tracks = [t for t in self.tracks
                       if max(0.0, ts - t.last_update_ts) <= self.buffer_s
                       and t.consecutive_full_scan_misses < 3]
        self.last_ts = ts
        return list(self.tracks)


def directional_attack_box(rbox, facing, reach, behind_x=40.0, rear=False, lateral=None):
    """返回 xyxy；rear=True 生成反方向回身盒；lateral 非 None 时为群攻对称模式。

    reach 字段要求：``up``、``down``、``forward``（前方统一值，替代旧 left/right 分离）。
    如果 reach 里只有旧的 left/right（无 forward），会自动取 max(left,right) 作为 forward。
    """
    x1, y1, x2, y2 = [float(v) for v in rbox]
    cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
    direction = facing if facing in ("left", "right") else "right"
    if rear:
        direction = "right" if direction == "left" else "left"
    reach = reach if isinstance(reach, dict) else {}

    def _reach_num(key: str, default: float) -> float:
        raw = reach.get(key)
        if raw is None:
            return float(default)
        try:
            v = float(raw)
            return max(0.0, v) if math.isfinite(v) else float(default)
        except (TypeError, ValueError):
            return float(default)

    up = _reach_num("up", 140.0)
    down = _reach_num("down", 140.0)
    # forward：新字段优先；旧字段 fallback
    if "forward" in reach and reach.get("forward") is not None:
        forward = _reach_num("forward", 240.0)
    elif "left" in reach or "right" in reach:
        forward = max(_reach_num("left", 0.0), _reach_num("right", 0.0)) or 240.0
    else:
        forward = 240.0
    behind = max(0.0, float(behind_x))

    if lateral is not None:
        # 群攻对称模式：左右各扩展 lateral
        lat = max(0.0, float(lateral))
        left, right = cx - lat, cx + lat
    elif direction == "right":
        left, right = cx - behind, cx + forward
    else:
        left, right = cx - forward, cx + behind
    return left, cy - up, right, cy + down


def skirmish_box(rbox, distance=60.0):
    x1, y1, x2, y2 = [float(v) for v in rbox]
    cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
    d = max(0.0, float(distance))
    return cx - d, cy - d, cx + d, cy + d


def _selftest():
    arb = FacingArbiter()
    assert arb.update(0.80, 0.10, now=0.0) == "left"       # 强置信立即翻转
    assert arb.update(0.60, 0.65, now=0.01) == "left"      # 普通候选第 1 帧
    assert arb.update(0.60, 0.65, now=0.02) == "right"     # 连续第 2 帧
    arb.lock("right", now=0.03, duration=0.45)
    assert arb.update(0.90, 0.00, now=0.20) == "right"     # 攻击锁禁止伪翻转
    assert arb.update(0.90, 0.00, now=0.50) == "left"
    assert arb.update(0.0, 0.0, now=0.51, hardware="right") == "right"

    tracker = MonsterTracker()
    tracks = tracker.update([{"bbox": (0, 0, 20, 20), "score": 0.9, "name": "monster"}], 0.0)
    assert len(tracks) == 1 and tracks[0].track_id == 1
    tracks = tracker.update([{"bbox": (6, 0, 20, 20), "score": 0.8, "name": "monster"}], 0.1)
    assert len(tracks) == 1 and tracks[0].hits == 2 and tracks[0].vx > 0
    tracks = tracker.update([], 0.2)
    assert len(tracks) == 1 and tracks[0].consecutive_full_scan_misses == 1
    assert tracks[0].is_fresh_for_attack(0.2)
    assert len(tracker.update([], 0.21)) == 1                # misses=2 仍保留
    assert not tracker.update([], 0.22)                      # misses=3 回收
    tracks = tracker.update([{"bbox": (500, 0, 20, 20), "score": 0.9}], 1.0)
    assert tracks and not tracks[0].is_fresh_for_attack(1.51)

    # 03 §8.2 generation：切图丢旧轨迹，旧图晚到批不得污染新图。
    gen_tracker = MonsterTracker()
    gen_tracker.update([{"bbox": (0, 0, 20, 20), "score": 0.9}], 0.0, generation=1)
    assert len(gen_tracker.tracks) == 1 and gen_tracker.generation == 1
    kept = gen_tracker.update([{"bbox": (0, 0, 20, 20), "score": 0.9,
                                "generation": 0}], 0.1, generation=1)
    assert kept and kept[0].hits == 1, "旧 generation 批次不应更新轨迹"
    fresh = gen_tracker.update([{"bbox": (0, 0, 20, 20), "score": 0.9,
                                 "generation": 2}], 0.2, generation=2)
    assert fresh and gen_tracker.generation == 2, "新 generation 应被采纳"
    assert len(gen_tracker.tracks) == 1 and gen_tracker.tracks[0].hits == 1, \
        "切图后轨迹应从新图重新计数"

    rbox = (90, 90, 110, 150)
    reach = {"up": 140, "down": 140, "forward": 240}
    # 朝右前方 + 身后 40，中心 (100,120)
    assert directional_attack_box(rbox, "right", reach) == (60, -20, 340, 260)
    assert directional_attack_box(rbox, "left", reach) == (-140, -20, 140, 260)
    assert directional_attack_box(rbox, "right", reach, rear=True) == (-140, -20, 140, 260)
    # 群攻对称模式：lateral=200 → 中心左右各 200
    assert directional_attack_box(rbox, "right", reach, lateral=200) == (-100, -20, 300, 260)
    assert skirmish_box(rbox) == (40, 60, 160, 180)
    print("[self-test] P5 朝向双门限/450ms锁/硬件介入/MOT/新鲜度/后盒/游击盒全绿")


if __name__ == "__main__":
    _selftest()
